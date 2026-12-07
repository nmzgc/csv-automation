"""所有スレッドと保存ワーカーの受け渡し契約。実ファイルI/Oは行わない。"""

from queue import Queue
from threading import Thread, get_ident
import unittest

from csv_automation.ports import SaveOutcome
from csv_automation.state import Controller, InputRequest, TransitionError
from test_contracts import conditions, snapshot
from test_state import confirm_current_mapping, validate_current_result


class SaveHandoffTests(unittest.TestCase):
    def setUp(self):
        self.owner = get_ident()
        self.c = Controller()
        item = snapshot()
        acquisition = self.c.begin_acquisition((InputRequest(item.source_id, item.path),))
        self.c.finish_acquisition(acquisition, (item,))
        self.c.set_conditions(conditions())
        confirm_current_mapping(self, self.c)
        validate_current_result(self, self.c)

    def prepared_worker(self, token):
        # 各ワーカー専用の返信経路。所有スレッドから同じtokenの許可だけを送る。
        notifications, commands = Queue(), Queue()
        calls = []

        def worker():
            try:
                calls.append(("prepare", get_ident()))
                notifications.put(("prepared", token))
                command, permitted_token = commands.get(timeout=3)
                if command == "commit" and permitted_token is token:
                    calls.append(("commit", get_ident()))
                    outcome = SaveOutcome(True)
                else:
                    calls.append(("discard", get_ident()))
                    outcome = SaveOutcome(False)
                notifications.put(("finished", token, outcome))
            except Exception as exc:
                notifications.put(("error", exc))

        thread = Thread(target=worker, daemon=True)
        thread.start()

        def cleanup():
            commands.put(("discard", token))
            thread.join(timeout=4)
        self.addCleanup(cleanup)
        self.assertEqual(notifications.get(timeout=4), ("prepared", token))
        self.assertEqual([name for name, _ in calls], ["prepare"])
        return notifications, commands, calls, thread

    def finish_worker(self, worker):
        notifications, _, calls, thread = worker
        event = notifications.get(timeout=4)
        self.assertEqual(event[0], "finished", event)
        _, token, outcome = event
        thread.join(timeout=4)
        self.assertFalse(thread.is_alive())
        self.assertTrue(all(thread_id != self.owner for _, thread_id in calls))
        self.assertTrue(self.c.finish_save(token, committed=outcome.committed,
                                          diagnostics=outcome.diagnostics,
                                          cleanup_warning=outcome.cleanup_warning))
        return outcome

    def test_prepare_owner_permission_worker_commit_owner_finish(self):
        token = self.c.begin_save()
        worker = self.prepared_worker(token)
        self.assertTrue(self.c.begin_commit(token))
        # 許可送信前でもここから確定区間。ワーカーのcommit実行中も同じ扱い。
        self.assertFalse(self.c.request_cancel())
        self.assertFalse(token.cancel.is_cancelled)
        with self.assertRaises(TransitionError):
            self.c.begin_commit(token)  # 同じ準備通知の重複で二重許可しない。
        worker[1].put(("commit", token))
        self.assertTrue(self.finish_worker(worker).committed)
        self.assertEqual([name for name, _ in worker[2]], ["prepare", "commit"])
        self.assertEqual(self.c.view.notice, "保存成功")

    def test_cancel_before_permission_discards_without_commit(self):
        token = self.c.begin_save()
        worker = self.prepared_worker(token)
        self.assertTrue(self.c.request_cancel())
        self.assertTrue(token.cancel.is_cancelled)
        with self.assertRaises(TransitionError):
            self.c.begin_commit(token)
        worker[1].put(("discard", token))
        self.assertFalse(self.finish_worker(worker).committed)
        self.assertEqual([name for name, _ in worker[2]], ["prepare", "discard"])
        self.assertTrue(self.c.view.can_save)

    def test_delayed_old_prepared_event_cannot_authorize_current_worker(self):
        old = self.c.begin_save()
        old_worker = self.prepared_worker(old)
        old_worker[1].put(("discard", old))
        self.finish_worker(old_worker)
        current = self.c.begin_save()
        worker = self.prepared_worker(current)
        self.assertEqual(old.generation, current.generation)
        before = self.c.view
        self.assertFalse(self.c.begin_commit(old))
        self.assertEqual(self.c.view, before)
        self.assertTrue(self.c.begin_commit(current))
        worker[1].put(("commit", current))
        self.assertTrue(self.finish_worker(worker).committed)
        self.assertNotIn("commit", [name for name, _ in old_worker[2]])

    def test_close_after_permission_waits_for_worker_result(self):
        token = self.c.begin_save()
        worker = self.prepared_worker(token)
        self.assertTrue(self.c.begin_commit(token))
        self.assertFalse(self.c.request_close())
        self.assertFalse(token.cancel.is_cancelled)
        worker[1].put(("commit", token))
        self.finish_worker(worker)
        self.assertTrue(self.c.view.closed)

    def test_worker_cannot_call_owner_commit_or_finish_apis(self):
        token = self.c.begin_save()
        errors = Queue()

        def worker():
            for action in (lambda: self.c.begin_commit(token),
                           lambda: self.c.finish_save(token, committed=False)):
                try:
                    action()
                except Exception as exc:
                    errors.put(exc)

        thread = Thread(target=worker)
        thread.start()
        thread.join(timeout=4)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(errors.get(timeout=1), TransitionError)
        self.assertIsInstance(errors.get(timeout=1), TransitionError)
        self.assertFalse(self.c.view.committing)
        self.c.finish_save(token, committed=False)
