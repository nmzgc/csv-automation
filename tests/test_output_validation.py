"""集計後の出力検証と所有スレッドの受理条件を検査する。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from csv_automation.aggregation import StreamingAggregator
from csv_automation.contracts import Diagnostics, Issue
from csv_automation.reading import ReadCancelled
from csv_automation.state import State, TransitionError, failure
from csv_automation.validation import (
    ConsumedRows, OutputValidationEvidence, StreamingValidator, ValidationNotice, ValidationOutcome,
)
from csv_automation.validation_pipeline import StreamingValidationPipeline
from test_validation import confirm
from test_validation_pipeline import controller_with_rows


ERRORS = Diagnostics((Issue("output_test", "出力検証失敗", "条件を確認してください"),), 1)


class RecordingValidator:
    def __init__(self, reply=lambda: Diagnostics()):
        self.reply = reply
        self.calls = []

    def validate(self, result, cancel):
        self.calls.append((result, cancel))
        return self.reply()


def assert_unvalidated(controller):
    assert controller.view.state is State.UNVALIDATED
    assert controller.view.result is None
    assert not controller.view.can_save
    assert controller.validation_evidence is controller.validation_handoff is None
    assert controller.validated_output is None
    with pytest.raises(TransitionError):
        controller.begin_save()


def test_success_checks_exact_result_and_token_on_worker():
    controller = controller_with_rows()
    request = controller.begin_validation()
    validator = RecordingValidator()
    pipeline = StreamingValidationPipeline(validator)

    with ThreadPoolExecutor(max_workers=1) as worker:
        outcome = worker.submit(pipeline.run_aggregation, request).result()

    assert controller.view.state is State.RUNNING
    assert not controller.view.can_save
    assert isinstance(outcome.evidence, OutputValidationEvidence)
    result, cancel = validator.calls[0]
    assert len(validator.calls) == 1
    assert result is outcome.consumed.value
    assert cancel is request.operation.cancel
    assert result.counts is not None
    assert controller.finish_validation(request, outcome)
    assert controller.view.state is State.VALID
    assert controller.view.result is result
    assert controller.validated_output is None
    assert not controller.view.can_save
    with pytest.raises(TransitionError):
        controller.begin_save()


@pytest.mark.parametrize("mode, code", [
    ("unconnected", None),
    ("diagnostics", "output_test"),
    ("exception", "output_validation_failed"),
    ("invalid_reply", "output_validation_failed"),
])
def test_output_failure_discards_candidate_and_evidence(mode, code):
    def reply():
        if mode == "exception":
            raise RuntimeError("出力検証器の例外")
        return ERRORS if mode == "diagnostics" else None

    controller = controller_with_rows()
    request = controller.begin_validation()
    validator = None if mode == "unconnected" else RecordingValidator(reply)
    outcome = StreamingValidationPipeline(validator).run_aggregation(request)

    assert outcome.evidence is outcome.consumed is None
    assert [issue.code for issue in outcome.diagnostics.errors] == ([code] if code else [])
    if validator is None:
        assert outcome.notice is ValidationNotice.OUTPUT_NOT_PERFORMED
    if validator is not None:
        assert len(validator.calls) == 1
    if mode == "diagnostics":
        assert outcome.diagnostics is ERRORS
    assert controller.finish_validation(request, outcome)
    if validator is None:
        assert controller.view.diagnostics == Diagnostics()
        assert controller.view.notice == outcome.notice.value
    else:
        assert controller.view.diagnostics is outcome.diagnostics
    assert_unvalidated(controller)


@pytest.mark.parametrize("when", ["before_call", "during_call", "before_handoff"])
def test_cancellation_leaves_no_output(when):
    controller = controller_with_rows()
    request = controller.begin_validation()
    started, release = Event(), Event()

    def reply():
        started.set()
        assert release.wait(5)
        return Diagnostics()

    validator = RecordingValidator(reply if when == "during_call" else Diagnostics)
    pipeline = StreamingValidationPipeline(validator)
    if when == "before_call":
        assert controller.request_cancel()
        with pytest.raises(ReadCancelled):
            pipeline.run_aggregation(request)
        assert validator.calls == []
        assert controller.finish_validation(request)
    elif when == "during_call":
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(pipeline.run_aggregation, request)
            try:
                assert started.wait(5)
                assert controller.request_cancel()
            finally:
                release.set()
            with pytest.raises(ReadCancelled):
                pending.result()
        assert controller.finish_validation(request)
    else:
        outcome = pipeline.run_aggregation(request)
        assert controller.request_cancel()
        assert controller.finish_validation(request, outcome)

    assert_unvalidated(controller)


@pytest.mark.parametrize("mismatch", ["operation", "generation", "result"])
def test_mismatched_worker_evidence_prevents_output_call(monkeypatch, mismatch):
    controller = controller_with_rows()
    first = controller.begin_validation()
    previous = StreamingValidationPipeline(RecordingValidator()).run_aggregation(first)
    if mismatch == "result":
        request = first
    else:
        assert controller.finish_validation(first, previous)
        if mismatch == "generation":
            controller.set_conditions(controller.view.conditions)
            confirm(controller)
        request = controller.begin_validation()
    original = StreamingValidator._validate

    def substitute(self, request, **kwargs):
        outcome = original(self, request, **kwargs)
        if mismatch == "result":
            return replace(outcome, consumed=ConsumedRows(replace(outcome.consumed.value)))
        return previous

    monkeypatch.setattr(StreamingValidator, "_validate", substitute)
    validator = RecordingValidator()
    outcome = StreamingValidationPipeline(validator).run_aggregation(request)
    assert validator.calls == []
    assert outcome.evidence is outcome.consumed is None
    assert outcome.diagnostics.errors[0].code == "output_validation_context"
    assert controller.finish_validation(request, outcome)
    assert_unvalidated(controller)


@pytest.mark.parametrize("change", ["counts", "generation", "headers"])
def test_inconsistent_candidate_never_reaches_output_validator(monkeypatch, change):
    controller = controller_with_rows()
    request = controller.begin_validation()
    generation = request.operation.generation
    run = StreamingAggregator().start(
        request.confirmation.request.conditions, generation, request.operation.cancel)
    finish = run.finish

    def inconsistent():
        result = finish()
        if change == "counts":
            return replace(result, counts=None)
        if change == "generation":
            return replace(result, generation=replace(generation, conditions=generation.conditions + 1))
        return replace(result, headers=("別の指標",))

    monkeypatch.setattr(run, "finish", inconsistent)
    validator = RecordingValidator()
    with pytest.raises(ValueError) as error:
        StreamingValidationPipeline(validator).run(request, run)
    assert validator.calls == []
    assert controller.fail_operation(request.operation, failure("validation", str(error.value)))
    assert_unvalidated(controller)


def test_settled_request_cannot_invoke_output_validator_again():
    controller = controller_with_rows()
    request = controller.begin_validation()
    validator = RecordingValidator()
    pipeline = StreamingValidationPipeline(validator)
    outcome = pipeline.run_aggregation(request)
    assert controller.finish_validation(request, outcome)
    view = controller.view

    with pytest.raises(ReadCancelled):
        pipeline.run_aggregation(request)
    assert len(validator.calls) == 1
    assert not controller.finish_validation(request, outcome)
    assert controller.view == view


def test_type_evidence_alone_cannot_open_aggregate_gate():
    controller = controller_with_rows()
    request = controller.begin_validation()
    run = StreamingAggregator().start(
        request.confirmation.request.conditions, request.operation.generation, request.operation.cancel)
    outcome = StreamingValidator()._validate(request, on_row=run.consume, complete=run.finish)
    run.discard()

    assert controller.finish_validation(request, outcome)
    assert controller.view.diagnostics.errors[0].code == "output_validation_evidence"
    assert_unvalidated(controller)


@pytest.mark.parametrize("change", ["counts", "generation"])
def test_owner_rejects_inconsistent_candidate_with_output_evidence(change):
    controller = controller_with_rows()
    request = controller.begin_validation()
    pipeline = StreamingValidationPipeline(RecordingValidator())

    with ThreadPoolExecutor(max_workers=1) as worker:
        outcome = worker.submit(pipeline.run_aggregation, request).result()

    assert isinstance(outcome.evidence, OutputValidationEvidence)
    result = outcome.consumed.value
    assert result.counts is not None
    assert result.generation == request.operation.generation
    # 証跡が参照する候補の同一性を保ったまま、受理直前に不整合を作る。
    if change == "counts":
        object.__setattr__(result, "counts", None)
    else:
        generation = replace(result.generation, conditions=result.generation.conditions + 1)
        object.__setattr__(result, "generation", generation)

    assert controller.finish_validation(request, outcome)
    assert controller.view.diagnostics.errors[0].code == "output_validation_evidence"
    assert_unvalidated(controller)
