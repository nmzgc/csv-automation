import unittest
from dataclasses import replace
from pathlib import Path
from decimal import Decimal
from threading import Thread

from csv_automation.confirmation import prepare_confirmation
from csv_automation.contracts import AggregateResult, Diagnostics, Encoding, Generation
from csv_automation.state import (
    AcquisitionMode, Controller, InputRequest, Operation, OperationKind, RunOutcome, State, TransitionError, failure,
)
from test_contracts import conditions, snapshot


class AcceptingVerifier:
    """状態遷移テスト用。実データ検証の代替として製品には接続しない。"""

    def verify(self, inputs, conditions, result):
        return Diagnostics()


def confirm_current_mapping(test, controller):
    request = controller.begin_confirmation()
    preview = prepare_confirmation(request)
    test.assertTrue(controller.finish_confirmation(request, preview))
    test.assertTrue(controller.confirm_mapping(preview))


def validate_current_result(test, controller):
    from csv_automation.validation_pipeline import StreamingValidationPipeline

    request = controller.begin_validation()
    outcome = StreamingValidationPipeline().run_aggregation(request)
    test.assertTrue(controller.finish_validation(request, outcome))
    test.assertTrue(controller.view.can_save)
    return request.operation


class StateTests(unittest.TestCase):
    def setUp(self):
        self.c = Controller(AcceptingVerifier())

    def acquire(self, source_id="a", *, replace_all=False):
        item = snapshot(source_id)
        token = self.c.begin_acquisition((InputRequest(item.source_id, item.path),), replace=replace_all)
        self.assertTrue(self.c.finish_acquisition(token, (item,)))
        return token

    def configured(self):
        self.acquire()
        self.c.set_conditions(conditions())
        confirm_current_mapping(self, self.c)

    def outcome(self, token):
        return RunOutcome(AggregateResult(token.generation, ("合計",), ((Decimal(1),),), 1, 1))

    def valid(self):
        self.configured()
        return validate_current_result(self, self.c)

    def test_initial_state(self):
        self.assertEqual(self.c.view.state, State.EMPTY)
        self.assertFalse(self.c.view.can_save)
        for method in (self.c.begin_run, self.c.begin_save):
            with self.assertRaises(TransitionError):
                method()

    def test_acquisition_success_is_unvalidated_and_fixed(self):
        self.acquire()
        self.assertEqual(self.c.view.state, State.UNVALIDATED)
        self.assertEqual(self.c.view.inputs[0].content, "個数\n1".encode())
        self.assertEqual(self.c.view.generation.inputs, 1)
        self.assertFalse(self.c.view.can_save)

    def test_accept_input_selection_rejects_old_token(self):
        old = self.c.begin_input_selection()
        self.assertTrue(self.c.request_cancel())
        self.assertTrue(self.c.finish_acquisition(old))
        current = self.c.begin_input_selection()
        item = snapshot()
        requests = (InputRequest(item.source_id, item.path),)

        self.assertFalse(self.c.accept_input_selection(old, requests))
        self.assertEqual(self.c.view.state, State.ACQUIRING)
        self.assertTrue(self.c.accept_input_selection(current, requests))
        self.assertTrue(self.c.finish_acquisition(current, (item,)))
        self.assertEqual(self.c.view.inputs, (item,))

    def test_accept_input_selection_rejects_second_registration(self):
        token = self.c.begin_input_selection()
        item = snapshot()
        other = snapshot("b")
        self.assertTrue(self.c.accept_input_selection(token, (InputRequest(item.source_id, item.path),)))

        self.assertFalse(self.c.accept_input_selection(token, (InputRequest(other.source_id, other.path),)))
        self.assertTrue(self.c.finish_acquisition(token, (item,)))
        self.assertEqual(self.c.view.inputs, (item,))

    def test_first_failed_acquisition_keeps_no_partial_data(self):
        token = self.c.begin_acquisition((InputRequest("a", (Path.cwd() / "a.csv")), InputRequest("b", (Path.cwd() / "b.csv"))))
        self.c.finish_acquisition(token, (snapshot(),), failure("read", "bの取得失敗"))
        self.assertEqual(self.c.view.inputs, ())
        self.assertEqual(self.c.view.state, State.EMPTY)
        self.assertEqual(self.c.view.diagnostics.total_errors, 1)

    def test_failed_addition_retains_only_old_snapshot_and_invalidates_old_result(self):
        self.valid()
        before = self.c.view.inputs
        token = self.c.begin_acquisition((InputRequest("b", (Path.cwd() / "b.csv")),))
        self.c.finish_acquisition(token, (snapshot("b"),), failure("read", "失敗"))
        self.assertEqual(self.c.view.inputs, before)
        self.assertEqual(self.c.view.state, State.UNVALIDATED)
        self.assertIsNone(self.c.view.result)
        self.assertFalse(self.c.view.can_save)

    def test_cancelled_reload_keeps_old_bytes(self):
        self.acquire()
        token = self.c.begin_acquisition((InputRequest("a", (Path.cwd() / "a.csv")),), replace=True)
        self.assertTrue(self.c.request_cancel())
        self.c.finish_acquisition(token, (snapshot(content=b"new"),))
        self.assertEqual(self.c.view.inputs[0].content, "個数\n1".encode())

    def test_successful_reload_replaces_bytes(self):
        self.acquire()
        token = self.c.begin_acquisition((InputRequest("a", (Path.cwd() / "a.csv")),), replace=True)
        self.c.finish_acquisition(token, (snapshot(content=b"new"),))
        self.assertEqual(self.c.view.inputs[0].content, b"new")

    def test_partial_success_without_error_is_rejected_atomically(self):
        token = self.c.begin_acquisition((InputRequest("a", (Path.cwd() / "a.csv")), InputRequest("b", (Path.cwd() / "b.csv"))))
        self.assertTrue(self.c.finish_acquisition(token, (snapshot(),)))
        self.assertEqual(self.c.view.state, State.EMPTY)
        self.assertEqual(self.c.view.diagnostics.total_errors, 1)
        self.assertFalse(self.c.finish_acquisition(token, diagnostics=failure("protocol", "取得不完全")))
        self.assertEqual(self.c.view.inputs, ())

    def test_duplicate_paths_or_ids_rejected_without_mutation(self):
        self.acquire()
        before = self.c.view
        for request in (InputRequest("a", (Path.cwd() / "other.csv")), InputRequest("b", (Path.cwd() / "a.csv"))):
            with self.subTest(request=request), self.assertRaises(ValueError):
                self.c.begin_acquisition((request,))
            self.assertEqual(self.c.view, before)

    def test_all_busy_states_disallow_edit_and_double_execution(self):
        for phase in ("acquire", "run", "save"):
            self.c = Controller(AcceptingVerifier())
            if phase == "acquire":
                self.c.begin_acquisition((InputRequest("a", (Path.cwd() / "a.csv")),))
            elif phase == "run":
                self.configured()
                self.c.begin_run()
            else:
                self.valid()
                self.c.begin_save()
            for operation in (lambda: self.c.set_conditions(conditions()), self.c.clear_inputs,
                              self.c.begin_run, self.c.begin_save,
                              lambda: self.c.begin_acquisition((InputRequest("b", (Path.cwd() / "b.csv")),))):
                with self.subTest(phase=phase), self.assertRaises(TransitionError):
                    operation()
            self.assertFalse(self.c.view.can_save)

    def test_result_requires_independent_verifier(self):
        self.c = Controller()
        self.configured()
        token = self.c.begin_run()
        self.c.finish_run(token, self.outcome(token))
        self.assertFalse(self.c.view.can_save)
        self.assertEqual(self.c.view.diagnostics.total_errors, 1)

    def test_data_errors_preserved_even_with_candidate_result(self):
        self.configured()
        token = self.c.begin_run()
        self.c.finish_run(token, replace(self.outcome(token), diagnostics=failure("type", "型エラー")))
        self.assertEqual(self.c.view.state, State.UNVALIDATED)
        self.assertEqual(self.c.view.diagnostics.errors[0].code, "type")
        self.assertFalse(self.c.view.can_save)

    def test_empty_outcome_cannot_validate(self):
        self.configured()
        token = self.c.begin_run()
        self.c.finish_run(token, RunOutcome())
        self.assertFalse(self.c.view.can_save)

    def test_cancellation_overrides_success(self):
        self.configured()
        token = self.c.begin_run()
        self.c.request_cancel()
        self.assertEqual(self.c.view.state, State.RUNNING)
        self.c.finish_run(token, self.outcome(token))
        self.assertEqual(self.c.view.state, State.UNVALIDATED)

    def test_edit_and_clear_invalidate_result_and_increment_generations(self):
        self.valid()
        before = self.c.view.generation
        self.c.set_conditions(conditions(places=6))
        self.assertFalse(self.c.view.can_save)
        self.assertEqual(self.c.view.generation.conditions, before.conditions + 1)
        self.assertEqual(self.c.view.generation.inputs, before.inputs)
        self.c.clear_inputs()
        self.assertEqual(self.c.view.state, State.EMPTY)
        self.assertEqual(self.c.view.generation.inputs, before.inputs + 1)

    def test_stale_operation_from_cancelled_run_cannot_finish_retry(self):
        self.configured()
        old = self.c.begin_run()
        self.c.request_cancel()
        self.c.finish_run(old, RunOutcome())
        current = self.c.begin_run()
        before = self.c.view
        self.assertEqual(old.generation, current.generation)
        self.assertFalse(self.c.finish_run(old, self.outcome(old)))
        self.assertEqual(self.c.view, before)
        self.assertTrue(self.c.finish_run(current, self.outcome(current)))
        self.assertEqual(self.c.view.state, State.VALID)
        self.assertIs(self.c.view.result.generation, current.generation)
        self.assertIsNone(self.c.validated_output)
        self.assertFalse(self.c.view.can_save)
        with self.assertRaises(TransitionError):
            self.c.begin_save()

    def test_current_token_wrong_generation_fails_and_releases_run(self):
        self.configured()
        token = self.c.begin_run()
        bad_result = replace(self.outcome(token).result, generation=Generation(0, 0))
        self.assertTrue(self.c.finish_run(token, replace(self.outcome(token), result=bad_result)))
        self.assertEqual(self.c.view.state, State.UNVALIDATED)
        self.assertEqual(self.c.view.diagnostics.total_errors, 1)
        self.assertFalse(self.c.finish_run(token, self.outcome(token)))
        self.c.begin_run()

    def test_duplicate_callback_and_forged_token_ignored(self):
        self.configured()
        token = self.c.begin_run()
        fake = Operation(OperationKind.RUN, token.generation)
        before = self.c.view
        self.assertFalse(self.c.finish_run(fake, self.outcome(token)))
        self.assertFalse(self.c.finish_run(None, self.outcome(token)))
        self.assertEqual(self.c.view, before)
        self.c.finish_run(token, self.outcome(token))
        before = self.c.view
        self.assertFalse(self.c.finish_run(token, RunOutcome()))
        self.assertEqual(self.c.view, before)

    def test_other_controller_token_and_wrong_operation_ignored(self):
        self.configured()
        token = self.c.begin_run()
        other = Controller(AcceptingVerifier())
        self.assertFalse(other.finish_run(token, self.outcome(token)))
        self.assertFalse(self.c.finish_acquisition(token, (snapshot(),)))
        self.assertFalse(self.c.finish_save(token, committed=False))

    def test_invalid_payload_settles_operation_as_failure(self):
        self.configured()
        token = self.c.begin_run()
        self.assertTrue(self.c.finish_run(token, {"validation_ok": True}))
        self.assertEqual(self.c.view.state, State.UNVALIDATED)
        self.assertEqual(self.c.view.diagnostics.total_errors, 1)
        self.c.begin_run()

    def test_save_failure_preserves_result_and_allows_retry(self):
        self.valid()
        result = self.c.view.result
        token = self.c.begin_save()
        self.c.finish_save(token, committed=False, diagnostics=failure("save", "権限エラー"))
        self.assertIs(self.c.view.result, result)
        self.assertTrue(self.c.view.can_save)
        current = self.c.begin_save()
        self.assertFalse(self.c.finish_save(token, committed=False))
        self.c.begin_commit(current)
        self.c.finish_save(current, committed=True)
        self.assertEqual(self.c.view.notice, "保存成功")

    def test_success_requires_commit_boundary(self):
        self.valid()
        token = self.c.begin_save()
        self.c.finish_save(token, committed=True)
        self.assertEqual(self.c.view.diagnostics.total_errors, 1)
        current = self.c.begin_save()
        self.c.request_cancel()
        with self.assertRaises(TransitionError):
            self.c.begin_commit(current)

    def test_cancel_disallowed_in_commit_cleanup_warning_is_success(self):
        self.valid()
        token = self.c.begin_save()
        self.c.begin_commit(token)
        self.assertFalse(self.c.request_cancel())
        self.c.finish_save(token, committed=True, cleanup_warning="一時名が残存")
        self.assertIn("保存成功・後始末警告", self.c.view.notice)
        self.assertTrue(self.c.view.can_save)

    def test_shutdown_idle_is_idempotent_and_blocks_edits(self):
        self.assertTrue(self.c.request_close())
        self.assertTrue(self.c.request_close())
        with self.assertRaises(TransitionError):
            self.c.clear_inputs()
        self.assertFalse(self.c.finish_run(None, RunOutcome()))

    def test_shutdown_waits_for_safe_acquisition_and_run_completion(self):
        for phase in ("acquire", "run"):
            self.c = Controller(AcceptingVerifier())
            if phase == "acquire":
                token = self.c.begin_acquisition((InputRequest("a", (Path.cwd() / "a.csv")),))
            else:
                self.configured()
                token = self.c.begin_run()
            self.assertFalse(self.c.request_close())
            self.assertTrue(self.c.view.cancel_requested)
            if phase == "acquire":
                self.c.finish_acquisition(token, (snapshot(),))
            else:
                self.c.finish_run(token, self.outcome(token))
            self.assertTrue(self.c.view.closed)
            self.assertIsNone(self.c.view.result)

    def test_shutdown_waits_for_save_commit_without_cancelling(self):
        self.valid()
        token = self.c.begin_save()
        self.c.begin_commit(token)
        self.assertFalse(self.c.request_close())
        self.assertFalse(self.c.view.cancel_requested)
        self.c.finish_save(token, committed=True)
        self.assertTrue(self.c.view.closed)
        self.assertFalse(self.c.view.can_save)

    def test_worker_thread_cannot_change_or_read_state(self):
        errors = []
        def worker():
            for action in (self.c.clear_inputs, lambda: self.c.view):
                try:
                    action()
                except TransitionError as exc:
                    errors.append(exc)
        thread = Thread(target=worker)
        thread.start()
        thread.join()
        self.assertEqual(len(errors), 2)
        self.assertEqual(self.c.view.state, State.EMPTY)

    def test_acquisition_file_count_limit_and_duplicate_callbacks(self):
        requests = tuple(InputRequest(str(i), (Path.cwd() / f"{i}.csv")) for i in range(100))
        token = self.c.begin_acquisition(requests)
        self.c.finish_acquisition(token, tuple(snapshot(str(i)) for i in range(100)))
        before = self.c.view
        self.assertFalse(self.c.finish_acquisition(token, ()))
        self.assertEqual(self.c.view, before)
        with self.assertRaises(ValueError):
            self.c.begin_acquisition((InputRequest("extra", (Path.cwd() / "extra.csv")),))
        self.assertEqual(self.c.view, before)

    def test_old_run_after_input_generation_changes_cannot_revive_result(self):
        old = self.valid()
        self.c.clear_inputs()
        self.acquire()
        self.c.set_conditions(conditions())
        confirm_current_mapping(self, self.c)
        current = self.c.begin_run()
        before = self.c.view
        self.assertFalse(self.c.finish_run(old, self.outcome(old)))
        self.assertEqual(self.c.view, before)
        self.assertTrue(self.c.finish_run(current, self.outcome(current)))

    def test_malformed_operation_payloads_are_not_success(self):
        with self.assertRaises(TypeError):
            RunOutcome(validation_ok=True, aggregation_ok=True, output_ok=True)
        with self.assertRaises(ValueError):
            self.c.set_conditions({"columns": []})
        self.assertEqual(self.c.view.state, State.EMPTY)

    def test_unknown_acquisition_path_is_rejected(self):
        token = self.c.begin_acquisition((InputRequest("a", Path.cwd() / "a.csv"),))
        self.c.finish_acquisition(token, (snapshot(path=Path.cwd() / "other.csv"),))
        self.assertEqual(self.c.view.state, State.EMPTY)
        self.assertEqual(self.c.view.diagnostics.total_errors, 1)

    def test_partial_reload_retains_unrequested_input_and_resets_only_target_binding(self):
        from csv_automation.contracts import ColumnBinding
        self.acquire()
        self.acquire("b")
        self.c.set_conditions(replace(conditions(), bindings=conditions().bindings +
                                     (ColumnBinding("b", "個数", 0, "数量"),)))
        old_b = self.c.view.inputs[1]
        before = self.c.view.generation
        token = self.c.begin_acquisition((InputRequest("a", snapshot().path),), replace=True)
        self.c.finish_acquisition(token, (snapshot(content=b"new header\n2"),))
        self.assertEqual(self.c.view.inputs[0].content, b"new header\n2")
        self.assertIs(self.c.view.inputs[1], old_b)
        self.assertEqual(tuple(b.source_id for b in self.c.view.conditions.bindings), ("b",))
        self.assertEqual(self.c.view.generation.conditions, before.conditions + 1)
        with self.assertRaises(ValueError):
            self.c.begin_run()

    def test_explicit_replace_all_removes_old_inputs_and_bindings(self):
        self.configured()
        self.acquire("b")
        token = self.c.begin_acquisition((InputRequest("c", snapshot("c").path),),
                                         mode=AcquisitionMode.REPLACE_ALL)
        self.c.finish_acquisition(token, (snapshot("c"),))
        self.assertEqual(tuple(s.source_id for s in self.c.view.inputs), ("c",))
        self.assertEqual(self.c.view.conditions.bindings, ())

    def test_reload_cannot_change_identity_or_path(self):
        self.acquire()
        before = self.c.view
        for request in (InputRequest("b", snapshot("b").path),
                        InputRequest("a", snapshot("b").path)):
            with self.assertRaises(ValueError):
                self.c.begin_acquisition((request,), replace=True)
            self.assertEqual(self.c.view, before)

    def test_failed_reload_preserves_conditions_and_all_inputs(self):
        self.configured()
        self.acquire("b")
        before = self.c.view
        token = self.c.begin_acquisition((InputRequest("a", snapshot().path),),
                                         mode=AcquisitionMode.RELOAD)
        self.c.finish_acquisition(token, (), failure("read", "取得失敗"))
        self.assertEqual(self.c.view.inputs, before.inputs)
        self.assertEqual(self.c.view.conditions, before.conditions)

    def test_malformed_acquisition_closes_pending_shutdown(self):
        for snapshots, diagnostic in (([], Diagnostics()), ((object(),), Diagnostics()),
                                      ((snapshot(), snapshot()), Diagnostics()), ((), None)):
            self.c = Controller()
            token = self.c.begin_acquisition((InputRequest("a", snapshot().path),))
            self.c.request_close()
            # キャンセル済みなら内容の採用をせずに安全な完了を優先する。
            self.assertTrue(self.c.finish_acquisition(token, snapshots, diagnostic))
            self.assertTrue(self.c.view.closed)
            self.assertEqual(self.c.view.inputs, ())

    def test_wrong_generation_and_invalid_run_payload_close_pending_shutdown(self):
        for bad in (None, "wrong generation"):
            self.c = Controller(AcceptingVerifier())
            self.configured()
            token = self.c.begin_run()
            outcome = (None if bad is None else
                       RunOutcome(replace(self.outcome(token).result, generation=Generation(0, 0))))
            self.c.request_close()
            self.assertTrue(self.c.finish_run(token, outcome))
            self.assertTrue(self.c.view.closed)
            self.assertFalse(self.c.view.can_save)

    def test_size_boundary_and_overflow_settle_without_losing_old_input(self):
        # 暫定100MBをちょうど許可し、1バイト超過は今回分一括不採用。
        large = snapshot(content=b"x" * 100_000_000)
        token = self.c.begin_acquisition((InputRequest("a", large.path),))
        self.c.finish_acquisition(token, (large,))
        self.assertEqual(self.c.view.inputs, (large,))
        token = self.c.begin_acquisition((InputRequest("b", snapshot("b").path),))
        self.c.finish_acquisition(token, (snapshot("b", content=b"x"),))
        self.assertEqual(self.c.view.inputs, (large,))
        self.assertEqual(self.c.view.diagnostics.total_errors, 1)
        self.assertEqual(self.c.view.state, State.UNVALIDATED)
        self.assertTrue(self.c.request_close())

    def test_worker_exception_failure_releases_acquire_run_and_save(self):
        for phase in ("acquire", "run", "save"):
            self.c = Controller(AcceptingVerifier())
            if phase == "acquire":
                token = self.c.begin_acquisition((InputRequest("a", snapshot().path),))
            elif phase == "run":
                self.configured()
                token = self.c.begin_run()
            else:
                self.valid()
                token = self.c.begin_save()
            self.c.request_close()
            self.assertTrue(self.c.fail_operation(token, failure("worker", "予期しない例外")))
            self.assertTrue(self.c.view.closed)
            self.assertFalse(self.c.fail_operation(token, failure("worker", "重複")))

    def test_stale_failure_never_settles_current_operation_or_shutdown(self):
        self.configured()
        old = self.c.begin_run()
        self.c.fail_operation(old, failure("worker", "失敗"))
        current = self.c.begin_run()
        self.c.request_close()
        before = self.c.view
        for stale in (old, Operation(OperationKind.RUN, current.generation), None):
            self.assertFalse(self.c.fail_operation(stale, failure("worker", "古い失敗")))
            self.assertEqual(self.c.view, before)
        self.assertTrue(self.c.fail_operation(current, failure("worker", "現在の失敗")))
        self.assertTrue(self.c.view.closed)

    def test_bad_failure_diagnostic_cannot_strand_operation(self):
        self.configured()
        token = self.c.begin_run()
        self.assertTrue(self.c.fail_operation(token, None))
        self.assertEqual(self.c.view.diagnostics.total_errors, 1)
        self.c.begin_run()

    def test_verifier_rejects_result_and_receives_current_context(self):
        calls = []
        class RejectingVerifier:
            def verify(inner, inputs, configured, result):
                calls.append((inputs, configured, result))
                return failure("output", "出力不適合")
        self.c = Controller(RejectingVerifier())
        self.configured()
        token = self.c.begin_run()
        outcome = self.outcome(token)
        self.c.finish_run(token, outcome)
        self.assertEqual(calls, [(self.c.view.inputs, self.c.view.conditions, outcome.result)])
        self.assertFalse(self.c.view.can_save)
        self.assertEqual(self.c.view.diagnostics.errors[0].code, "output")

    def test_verifier_exception_or_bad_response_is_operation_failure(self):
        for value in (True, None, RuntimeError("検証器例外")):
            class BadVerifier:
                def verify(inner, *args):
                    if isinstance(value, Exception):
                        raise value
                    return value
            self.c = Controller(BadVerifier())
            self.configured()
            token = self.c.begin_run()
            self.c.finish_run(token, self.outcome(token))
            self.assertFalse(self.c.view.can_save)
            self.assertEqual(self.c.view.diagnostics.total_errors, 1)
            self.c.begin_run()

    def test_cancelled_result_does_not_call_verifier(self):
        class UnexpectedVerifier:
            def verify(inner, *args):
                self.fail("キャンセル済み結果の検証器を呼んではいけません")
        self.c = Controller(UnexpectedVerifier())
        self.configured()
        token = self.c.begin_run()
        self.c.request_cancel()
        self.c.finish_run(token, self.outcome(token))
        self.assertEqual(self.c.view.diagnostics.total_errors, 0)
        self.assertFalse(self.c.view.can_save)

    def test_remove_input_preserves_other_bytes_and_removes_only_its_binding(self):
        self.valid()
        self.acquire("b")
        before = self.c.view
        self.c.remove_inputs(("a",))
        self.assertIs(self.c.view.inputs[0], before.inputs[1])
        self.assertEqual(self.c.view.conditions.bindings, ())
        self.assertEqual(self.c.view.generation.inputs, before.generation.inputs + 1)
        self.assertFalse(self.c.view.can_save)
        self.c.remove_inputs(("b",))
        self.assertEqual(self.c.view.state, State.EMPTY)

    def test_encoding_change_preserves_bytes_invalidates_result_and_binding(self):
        self.valid()
        before = self.c.view
        self.c.set_encoding("a", Encoding.CP932)
        self.assertIs(self.c.view.inputs[0].content, before.inputs[0].content)
        self.assertEqual(self.c.view.inputs[0].encoding, Encoding.CP932)
        self.assertEqual(self.c.view.generation.inputs, before.generation.inputs + 1)
        self.assertEqual(self.c.view.conditions.bindings, ())
        self.assertFalse(self.c.view.can_save)
        unchanged = self.c.view
        self.c.set_encoding("a", Encoding.CP932)
        self.assertEqual(self.c.view, unchanged)

    def test_invalid_remove_and_encoding_are_atomic(self):
        self.configured()
        before = self.c.view
        for action in (lambda: self.c.remove_inputs(("missing",)),
                       lambda: self.c.remove_inputs(("a", "a")),
                       lambda: self.c.remove_inputs(["a"]),
                       lambda: self.c.set_encoding("missing", Encoding.UTF8),
                       lambda: self.c.set_encoding("a", "utf-8")):
            with self.assertRaises(ValueError):
                action()
            self.assertEqual(self.c.view, before)

    def test_busy_state_blocks_remove_and_encoding(self):
        self.configured()
        token = self.c.begin_run()
        for action in (lambda: self.c.remove_inputs(("a",)),
                       lambda: self.c.set_encoding("a", Encoding.UTF8)):
            with self.assertRaises(TransitionError):
                action()
        self.c.fail_operation(token, failure("worker", "失敗"))
        self.c.set_encoding("a", Encoding.UTF8)

    def test_cancel_token_can_be_read_from_worker_and_is_operation_specific(self):
        self.configured()
        token = self.c.begin_run()
        self.assertFalse(token.cancel.is_cancelled)
        self.c.request_cancel()
        values = []
        thread = Thread(target=lambda: values.append(token.cancel.is_cancelled))
        thread.start()
        thread.join()
        self.assertEqual(values, [True])
        self.c.finish_run(token, RunOutcome())
        current = self.c.begin_run()
        self.assertFalse(current.cancel.is_cancelled)
        self.assertTrue(token.cancel.is_cancelled)

    def test_commit_unknown_failure_is_not_claimed_success_or_rolled_back(self):
        self.valid()
        token = self.c.begin_save()
        self.c.begin_commit(token)
        self.assertFalse(token.cancel.is_cancelled)
        self.c.fail_operation(token, failure("commit", "確定通知前に例外"))
        self.assertIn("結果が不明", self.c.view.notice)
        self.assertTrue(self.c.view.can_save)

    def test_malformed_save_notification_releases_pending_shutdown(self):
        self.valid()
        token = self.c.begin_save()
        self.c.begin_commit(token)
        self.c.request_close()
        self.c.finish_save(token, committed=True, diagnostics=None)
        self.assertTrue(self.c.view.closed)
        self.assertIn("結果が不明", self.c.view.notice)

    def test_mismatched_result_schema_cannot_be_valid_even_with_accepting_verifier(self):
        for headers, rows in ((("別の指標",), ((Decimal(1),),)),
                              (("合計",), ((True,),)), (("合計",), ((1,),))):
            self.c = Controller(AcceptingVerifier())
            self.configured()
            token = self.c.begin_run()
            result = AggregateResult(token.generation, headers, rows, 1, 1)
            self.c.finish_run(token, RunOutcome(result))
            self.assertFalse(self.c.view.can_save)
            self.assertEqual(self.c.view.diagnostics.total_errors, 1)


    def test_reload_keeps_selected_encoding(self):
        self.acquire()
        self.c.set_encoding("a", Encoding.CP932)
        token = self.c.begin_acquisition((InputRequest("a", snapshot().path),),
                                         mode=AcquisitionMode.RELOAD)
        self.c.finish_acquisition(token, (snapshot(content=b"new"),))
        self.assertEqual(self.c.view.inputs[0].encoding, Encoding.CP932)
        self.assertEqual(self.c.view.inputs[0].content, b"new")

    def test_add_keeps_reused_config_bindings_before_inputs_are_acquired(self):
        from csv_automation.contracts import ColumnBinding
        # JSONから復元した条件を先に設定する利用順。実JSON解析は後工程。
        reused = replace(conditions(), bindings=tuple(
            ColumnBinding(source_id, "個数", 0, "数量") for source_id in ("a", "b", "c")))
        self.c.set_conditions(reused)
        before = self.c.view.generation
        for index, source_id in enumerate(("a", "b", "c"), 1):
            token = self.c.begin_acquisition((InputRequest(source_id, snapshot(source_id).path),))
            self.assertEqual(token.generation, Generation(before.inputs + index, before.conditions))
            self.assertTrue(self.c.finish_acquisition(token, (snapshot(source_id),)))
            self.assertIs(self.c.view.conditions, reused)
            self.assertEqual(self.c.view.generation, token.generation)
            self.assertEqual(self.c.view.state, State.UNVALIDATED)
            self.assertFalse(self.c.view.can_save)
        # 全入力が揃った後に事前設定の列対応を確認できる。
        confirm_current_mapping(self, self.c)
        self.c.begin_run()

    def test_add_batch_keeps_bindings_for_existing_new_and_pending_inputs(self):
        from csv_automation.contracts import ColumnBinding
        self.acquire()
        reused = replace(conditions(), bindings=tuple(
            ColumnBinding(source_id, "個数", 0, "数量") for source_id in ("a", "b", "c", "d")))
        self.c.set_conditions(reused)
        before = self.c.view
        items = (snapshot("b"), snapshot("c"))
        token = self.c.begin_acquisition(tuple(InputRequest(s.source_id, s.path) for s in items))
        self.assertTrue(self.c.finish_acquisition(token, items))
        self.assertEqual(self.c.view.inputs, before.inputs + items)
        self.assertIs(self.c.view.conditions, reused)
        self.assertEqual(self.c.view.generation,
                         Generation(before.generation.inputs + 1, before.generation.conditions))

    def test_reload_and_replace_all_keep_their_binding_invalidation_and_generations(self):
        from csv_automation.contracts import ColumnBinding
        for mode, target, retained in ((AcquisitionMode.RELOAD, "a", ("b", "c")),
                                       (AcquisitionMode.REPLACE_ALL, "b", ("c",))):
            with self.subTest(mode=mode):
                self.c = Controller(AcceptingVerifier())
                self.acquire()
                self.c.set_conditions(replace(conditions(), bindings=tuple(
                    ColumnBinding(i, "個数", 0, "数量") for i in ("a", "b", "c"))))
                before = self.c.view.generation
                token = self.c.begin_acquisition((InputRequest(target, snapshot(target).path),), mode=mode)
                self.c.finish_acquisition(token, (snapshot(target, content=b"new"),))
                self.assertEqual(tuple(b.source_id for b in self.c.view.conditions.bindings), retained)
                self.assertEqual(self.c.view.generation,
                                 Generation(before.inputs + 1, before.conditions + 1))
