"""利用者確認の発行元・入力・条件・世代・中断を検証する。"""

from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from queue import Queue
from threading import Thread
import unittest

from csv_automation.confirmation import ConfirmationPreview, prepare_confirmation
from csv_automation.contracts import ColumnBinding, CommonColumn, Conditions, DataType, Encoding, Generation, InputSnapshot, Metric, MetricKind
from csv_automation.reading import InputReadError, ReadCancelled
from csv_automation.state import AcquisitionMode, Controller, InputRequest, OperationKind, RunOutcome, State, TransitionError


def settings(ids=("a",)):
    return Conditions((CommonColumn("商品", DataType.TEXT), CommonColumn("任意", DataType.TEXT, True)),
                      tuple(ColumnBinding(i, "品名", 0, "商品") for i in ids), (),
                      (Metric(MetricKind.ROW_COUNT, "行数"),))


def item(source_id="a", content="品名,余分\n商品,メモ\n", encoding=Encoding.AUTO):
    return InputSnapshot(source_id, Path.cwd() / (source_id + ".csv"), content.encode("utf-8"), encoding)


class ConfirmationTests(unittest.TestCase):
    def controller(self, items=None):
        c = Controller()
        snapshots = items or (item(),)
        token = c.begin_acquisition(tuple(InputRequest(s.source_id, s.path) for s in snapshots))
        c.finish_acquisition(token, snapshots)
        c.set_conditions(settings(tuple(s.source_id for s in snapshots)))
        return c

    def accept(self, c):
        request = c.begin_confirmation()
        preview = prepare_confirmation(request)
        self.assertTrue(c.finish_confirmation(request, preview))
        self.assertIsNone(c.mapping_confirmation)
        self.assertIs(c.confirmation_preview, preview)
        self.assertTrue(c.confirm_mapping(preview))
        self.assertIs(c.mapping_confirmation, preview)
        self.assertIsNone(c.confirmation_preview)
        return request, preview

    def test_saved_candidates_need_explicit_confirmation_and_are_not_valid_results(self):
        c = self.controller()
        before = c.view
        request, preview = self.accept(c)
        self.assertIs(preview.request.conditions, before.conditions)
        self.assertIs(preview.files[0].snapshot, before.inputs[0])
        self.assertEqual(preview.files[0].mapping.source_id, "a")
        self.assertEqual(preview.files[0].encoding, Encoding.UTF8)
        self.assertEqual(preview.files[0].record_count, 1)
        self.assertEqual(preview.files[0].mapping.unmapped_columns[0].source_name, "余分")
        self.assertEqual(preview.files[0].mapping.missing_columns[0].name, "任意")
        self.assertEqual(c.view, before)
        self.assertEqual(c.view.state, State.UNVALIDATED)
        self.assertFalse(c.view.can_save)
        with self.assertRaises(TransitionError):
            c.begin_save()
        self.assertFalse(c.confirm_mapping(preview))  # 一度受理した通知を再利用しない。

    def test_copied_or_manufactured_preview_is_rejected(self):
        c = self.controller()
        request = c.begin_confirmation()
        preview = prepare_confirmation(request)
        self.assertTrue(c.finish_confirmation(request, replace(preview)))
        self.assertEqual(c.view.diagnostics.errors[0].code, "confirmation")
        self.assertIsNone(c.confirmation_preview)
        self.assertFalse(c.confirm_mapping(preview))
        handmade_request = c.begin_confirmation()
        handmade = ConfirmationPreview(handmade_request, preview.files)
        self.assertTrue(c.finish_confirmation(handmade_request, handmade))
        self.assertIsNone(c.mapping_confirmation)
        self.assertIsNone(c.mapping_confirmation)
        fresh = c.begin_confirmation()
        prepared = prepare_confirmation(fresh)
        self.assertTrue(c.finish_confirmation(fresh, prepared))
        self.assertFalse(c.confirm_mapping(replace(prepared)))
        self.assertTrue(c.confirm_mapping(prepared))

    def test_preview_before_delivery_and_cross_controller_cannot_confirm(self):
        first, second = self.controller(), self.controller()
        request = first.begin_confirmation()
        preview = prepare_confirmation(request)
        second_request = second.begin_confirmation()
        self.assertFalse(first.confirm_mapping(preview))
        self.assertFalse(second.finish_confirmation(request, preview))
        self.assertTrue(second.finish_confirmation(second_request, preview))
        self.assertFalse(second.confirm_mapping(preview))
        self.assertTrue(first.finish_confirmation(request, preview))
        self.assertTrue(first.confirm_mapping(preview))
        self.assertFalse(second.confirm_mapping(preview))

    def test_changed_source_snapshot_conditions_or_generation_are_rejected(self):
        for field, value in (("inputs", (item("b"),)), ("inputs", (item(),)),
                             ("conditions", settings()), ("generation", Generation(999, 999))):
            c = self.controller()
            request = c.begin_confirmation()
            foreign = replace(request, **{field: value})
            if field == "inputs" and value[0].source_id == "b":
                foreign = replace(foreign, conditions=settings(("b",)))
            preview = prepare_confirmation(foreign)
            self.assertFalse(c.finish_confirmation(foreign, preview))
            self.assertTrue(c.finish_confirmation(request, preview))
            self.assertFalse(c.confirm_mapping(preview))
            self.assertIsNone(c.mapping_confirmation)

    def test_same_generation_old_delivery_does_not_end_current_review(self):
        c = self.controller()
        old = c.begin_confirmation()
        old_preview = prepare_confirmation(old)
        self.assertTrue(c.finish_confirmation(old, old_preview))
        current = c.begin_confirmation()
        self.assertEqual(old.generation, current.generation)
        self.assertTrue(old.cancel.is_cancelled)
        self.assertFalse(c.finish_confirmation(old, old_preview))
        self.assertFalse(c.confirm_mapping(old_preview))
        preview = prepare_confirmation(current)
        self.assertTrue(c.finish_confirmation(current, preview))
        self.assertFalse(c.finish_confirmation(current, preview))
        self.assertTrue(c.confirm_mapping(preview))

    def test_cancel_before_prepare_and_cancel_after_delivery(self):
        c = self.controller()
        request = c.begin_confirmation()
        self.assertTrue(c.request_cancel())
        self.assertTrue(request.cancel.is_cancelled)
        with self.assertRaises(ReadCancelled):
            prepare_confirmation(request)
        self.assertTrue(c.finish_confirmation(request))
        self.assertFalse(c.request_cancel())
        current = c.begin_confirmation()
        preview = prepare_confirmation(current)
        self.assertTrue(c.finish_confirmation(current, preview))
        self.assertFalse(c.cancel_confirmation(request))
        self.assertTrue(c.cancel_confirmation(current))
        self.assertFalse(c.confirm_mapping(preview))
        self.assertFalse(c.finish_confirmation(current, preview))

    def test_cancel_during_worker_preparation_never_issues_confirmation(self):
        from unittest.mock import patch
        import csv_automation.confirmation as confirmation
        c = self.controller()
        request = c.begin_confirmation()
        original = confirmation.match_headers
        def cancel_after_matching(*args):
            result = original(*args)
            c.request_cancel()
            return result
        with patch.object(confirmation, "match_headers", cancel_after_matching), self.assertRaises(ReadCancelled):
            prepare_confirmation(request)
        self.assertTrue(c.finish_confirmation(request))
        self.assertIsNone(c.mapping_confirmation)

    def test_conditions_binding_dtype_and_metric_changes_expire_confirmation(self):
        for update in (lambda old: old,
                       lambda old: replace(old, bindings=()),
                       lambda old: replace(old, columns=(CommonColumn("商品", DataType.NUMBER), old.columns[1])),
                       lambda old: replace(old, metrics=(Metric(MetricKind.VALID_COUNT, "有効", "商品"),))):
            c = self.controller()
            _, preview = self.accept(c)
            c.set_conditions(update(c.view.conditions))
            self.assertIsNone(c.mapping_confirmation)
            self.assertFalse(c.confirm_mapping(preview))

    def test_add_expires_confirmation_but_keeps_existing_and_pending_bindings(self):
        c = self.controller()
        c.set_conditions(settings(("a", "b")))
        # 未取得IDを含む候補は実入力確認前のvalidate_inputsで拒否。
        with self.assertRaises(ValueError):
            c.begin_confirmation()
        c.set_conditions(settings())
        _, preview = self.accept(c)
        added = item("b")
        token = c.begin_acquisition((InputRequest(added.source_id, added.path),))
        self.assertIsNone(c.mapping_confirmation)
        self.assertFalse(c.confirm_mapping(preview))
        c.finish_acquisition(token, (added,))
        self.assertEqual(c.view.conditions.bindings, settings().bindings)

    def test_reload_same_bytes_and_replace_all_expire_confirmation(self):
        for mode in (AcquisitionMode.RELOAD, AcquisitionMode.REPLACE_ALL):
            c = self.controller()
            _, preview = self.accept(c)
            old = c.view.inputs[0]
            token = c.begin_acquisition((InputRequest(old.source_id, old.path),), mode=mode)
            c.finish_acquisition(token, (replace(old),))
            self.assertIsNone(c.mapping_confirmation)
            self.assertFalse(c.confirm_mapping(preview))
            self.assertEqual(c.view.conditions.bindings, ())

    def test_failed_or_cancelled_acquisition_does_not_restore_old_confirmation(self):
        for cancel in (False, True):
            c = self.controller()
            _, preview = self.accept(c)
            old = c.view.inputs[0]
            token = c.begin_acquisition((InputRequest(old.source_id, old.path),), mode=AcquisitionMode.RELOAD)
            if cancel:
                c.request_cancel()
                c.finish_acquisition(token)
            else:
                from csv_automation.state import failure
                c.fail_operation(token, failure("io", "取得失敗"))
            self.assertIs(c.view.inputs[0], old)
            self.assertIsNone(c.mapping_confirmation)
            self.assertFalse(c.confirm_mapping(preview))

    def test_encoding_change_and_remove_expire_but_noops_do_not(self):
        c = self.controller()
        _, preview = self.accept(c)
        c.set_encoding("a", Encoding.AUTO)
        c.remove_inputs(())
        self.assertIs(c.mapping_confirmation, preview)
        c.set_encoding("a", Encoding.CP932)
        self.assertIsNone(c.mapping_confirmation)
        self.assertEqual(c.view.conditions.bindings, ())
        c = self.controller()
        self.accept(c)
        c.remove_inputs(("a",))
        self.assertIsNone(c.mapping_confirmation)

    def test_multiple_inputs_are_bound_and_bad_mapping_cannot_be_confirmed(self):
        c = self.controller((item(), item("b")))
        _, preview = self.accept(c)
        self.assertEqual(tuple(f.snapshot.source_id for f in preview.files), ("a", "b"))
        self.assertEqual(sum(f.record_count for f in preview.files), 2)
        c.set_conditions(replace(c.view.conditions, bindings=(ColumnBinding("a", "間違い", 0, "商品"),
                                                             ColumnBinding("b", "品名", 0, "商品"))))
        request = c.begin_confirmation()
        bad = prepare_confirmation(request)
        self.assertTrue(c.finish_confirmation(request, bad))
        self.assertFalse(c.confirm_mapping(bad))
        self.assertIsNone(c.mapping_confirmation)

    def test_late_structural_error_exposes_no_preview(self):
        c = self.controller((item(), item("b", "品名\n正しい\n列,過剰")))
        request = c.begin_confirmation()
        with self.assertRaises(InputReadError) as error:
            prepare_confirmation(request)
        self.assertTrue(c.finish_confirmation(request, diagnostics=error.exception.diagnostics))
        self.assertIsNone(c.mapping_confirmation)

    def test_worker_prepares_but_cannot_deliver_or_confirm_on_owner_state(self):
        c = self.controller()
        request = c.begin_confirmation()
        replies = Queue()
        def worker():
            preview = prepare_confirmation(request)
            replies.put(preview)
            for action in (lambda: c.finish_confirmation(request, preview),
                           lambda: c.confirm_mapping(preview), lambda: c.mapping_confirmation,
                           lambda: c.confirmation_preview):
                try:
                    action()
                except Exception as error:
                    replies.put(error)
        thread = Thread(target=worker)
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        preview = replies.get(timeout=1)
        for _ in range(4):
            self.assertIsInstance(replies.get(timeout=1), TransitionError)
        self.assertTrue(c.finish_confirmation(request, preview))
        self.assertTrue(c.confirm_mapping(preview))

    def assert_run_rejected(self, c, reason="列対応を確認"):
        before = c.view
        with self.assertRaisesRegex(TransitionError, reason):
            c.begin_run()
        self.assertEqual(c.view, before)

    def test_begin_run_requires_explicit_confirmation(self):
        c = self.controller()
        self.assert_run_rejected(c)
        request = c.begin_confirmation()
        preview = prepare_confirmation(request)
        self.assertTrue(c.finish_confirmation(request, preview))
        self.assert_run_rejected(c)
        self.assertIs(c.confirmation_preview, preview)

    def test_begin_run_accepts_current_confirmation(self):
        c = self.controller()
        request, preview = self.accept(c)
        run = c.begin_run()
        self.assertIs(run.kind, OperationKind.RUN)
        self.assertEqual(run.generation, request.generation)
        self.assertEqual(c.view.state, State.RUNNING)
        self.assertIs(c.mapping_confirmation, preview)

    def test_begin_run_rejects_after_input_or_conditions_change(self):
        for change in ("input", "conditions"):
            with self.subTest(change=change):
                c = self.controller()
                self.accept(c)
                old = c.view.inputs[0]
                if change == "input":
                    token = c.begin_acquisition((InputRequest(old.source_id, old.path),),
                                                mode=AcquisitionMode.RELOAD)
                    self.assertTrue(c.finish_acquisition(token, (replace(old),)))
                    self.assertIsNone(c.mapping_confirmation)
                    c.set_conditions(settings())
                else:
                    c.set_conditions(replace(c.view.conditions, average_places=3))
                self.assert_run_rejected(c)
                self.accept(c)
                self.assertIs(c.begin_run().kind, OperationKind.RUN)

    def test_begin_run_rejects_confirmation_from_old_generation(self):
        from unittest.mock import patch

        c = self.controller()
        request, preview = self.accept(c)
        c.set_conditions(c.view.conditions)
        self.assertNotEqual(c.view.generation, request.generation)
        self.assertIs(c.view.conditions, request.conditions)
        self.assertIs(c.view.inputs, request.inputs)
        self.assertFalse(c.confirm_mapping(preview))
        # 失効済み確認が残っても、世代比較だけで開始を拒否する。
        with patch.object(c, "_mapping_confirmation", preview):
            self.assert_run_rejected(c)

    def test_begin_run_rejects_wrong_name_mapping(self):
        c = self.controller((item(content="WRONG_NAME,余分\n商品,メモ\n"),))
        c.view.conditions.validate_inputs(c.view.inputs)
        self.assert_run_rejected(c)
        request = c.begin_confirmation()
        preview = prepare_confirmation(request)
        self.assertTrue(c.finish_confirmation(request, preview))
        self.assertEqual(preview.files[0].mapping.diagnostics.errors[0].code, "header_mismatch")
        self.assertFalse(c.confirm_mapping(preview))
        self.assert_run_rejected(c, "列対応の照合エラー")
        self.assertIs(c.confirmation_preview, preview)

    def test_existing_operation_cancels_pending_review_and_rejects_late_reply(self):
        c = self.controller()
        request = c.begin_confirmation()
        preview = prepare_confirmation(request)
        with self.assertRaises(TransitionError):
            c.begin_run()
        self.assertTrue(c.finish_confirmation(request, preview))
        snapshot = c.view.inputs[0]
        acquisition = c.begin_acquisition((InputRequest(snapshot.source_id, snapshot.path),),
                                          mode=AcquisitionMode.RELOAD)
        self.assertTrue(request.cancel.is_cancelled)
        self.assertFalse(c.finish_confirmation(request, preview))
        self.assertFalse(c.confirm_mapping(preview))
        with self.assertRaises(TransitionError):
            c.begin_confirmation()
        c.finish_acquisition(acquisition, (snapshot,))
        self.assertFalse(c.view.can_save)

    def test_close_expires_pending_and_confirmed_reviews(self):
        c = self.controller()
        request = c.begin_confirmation()
        preview = prepare_confirmation(request)
        self.assertFalse(c.request_close())
        self.assertTrue(request.cancel.is_cancelled)
        self.assertFalse(c.view.closed)
        self.assertTrue(c.finish_confirmation(request, preview))
        self.assertTrue(c.view.closed)
        self.assertFalse(c.confirm_mapping(preview))
        c = self.controller()
        self.accept(c)
        c.request_close()
        self.assertIsNone(c.mapping_confirmation)

    def test_empty_or_missing_conditions_cannot_begin_confirmation(self):
        with self.assertRaises(TransitionError):
            Controller().begin_confirmation()
        c = Controller()
        snap = item()
        token = c.begin_acquisition((InputRequest(snap.source_id, snap.path),))
        c.finish_acquisition(token, (snap,))
        with self.assertRaises(TransitionError):
            c.begin_confirmation()

    def test_requests_and_previews_are_immutable(self):
        c = self.controller()
        request = c.begin_confirmation()
        preview = prepare_confirmation(request)
        with self.assertRaises(FrozenInstanceError):
            request.generation = Generation(0, 0)
        with self.assertRaises(FrozenInstanceError):
            preview.files = ()

    def test_cancelled_old_reply_cannot_release_new_same_generation_operation(self):
        c = self.controller()
        old = c.begin_confirmation()
        stale = prepare_confirmation(old)
        self.assertTrue(c.cancel_confirmation(old))
        self.assertEqual(c.view.state, State.RUNNING)
        with self.assertRaises(TransitionError):
            c.set_conditions(settings())
        self.assertTrue(c.finish_confirmation(old, stale))  # 中断完了だけを受理。
        current = c.begin_confirmation()
        self.assertEqual(current.generation, old.generation)
        self.assertFalse(c.finish_confirmation(old, stale))
        self.assertEqual(c.view.state, State.RUNNING)
        self.assertFalse(c.cancel_confirmation(old))
        preview = prepare_confirmation(current)
        self.assertTrue(c.finish_confirmation(current, preview))
        self.assertTrue(c.confirm_mapping(preview))

    def test_malformed_stop_notification_settles_even_during_close(self):
        c = self.controller()
        request = c.begin_confirmation()
        self.assertFalse(c.request_close())
        self.assertTrue(c.finish_confirmation(request, diagnostics=None))
        self.assertTrue(c.view.closed)
        self.assertEqual(c.view.diagnostics.errors[0].code, "confirmation")
        self.assertFalse(c.confirm_mapping(None))

    def test_unexpected_worker_failure_uses_existing_operation_failure_api(self):
        from csv_automation.state import failure
        c = self.controller()
        request = c.begin_confirmation()
        self.assertTrue(c.fail_operation(request.operation, failure("worker", "準備例外")))
        self.assertEqual(c.view.state, State.UNVALIDATED)
        self.assertIsNone(c.mapping_confirmation)
        fresh = c.begin_confirmation()
        self.assertFalse(c.fail_operation(request.operation, failure("worker", "旧例外")))
        preview = prepare_confirmation(fresh)
        self.assertTrue(c.finish_confirmation(fresh, preview))
        self.assertTrue(c.confirm_mapping(preview))

    def test_confirmed_mapping_does_not_replace_result_verification(self):
        c = self.controller()
        _, preview = self.accept(c)
        run = c.begin_run()
        self.assertIs(c.mapping_confirmation, preview)
        self.assertTrue(c.finish_run(run, RunOutcome()))
        self.assertEqual(c.view.state, State.UNVALIDATED)
        self.assertFalse(c.view.can_save)

    def test_utf8_bom_and_cp932_adoption_and_header_only_count(self):
        for encoding, content in ((Encoding.AUTO, b"\xef\xbb\xbf" + "品名\n".encode()),
                                  (Encoding.CP932, "品名\n".encode("cp932"))):
            snapshot = InputSnapshot("a", Path.cwd() / "a.csv", content, encoding)
            c = self.controller((snapshot,))
            _, preview = self.accept(c)
            self.assertEqual(preview.files[0].record_count, 0)
            self.assertEqual(preview.files[0].encoding,
                             Encoding.UTF8_BOM if encoding is Encoding.AUTO else Encoding.CP932)
            self.assertFalse(c.view.can_save)
