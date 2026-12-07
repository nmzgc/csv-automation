"""合成CSVと件数だけを保持するコンシューマで引き渡しを検査する。"""

from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import replace

import pytest

from csv_automation.reading import CsvRecordStream, InputReadError, ReadCancelled
from csv_automation.state import AcquisitionMode, InputRequest, State, TransitionError, failure
from csv_automation.validation import ValidationEvidence, ValidationOutcome, evidence_for
from csv_automation.validation_pipeline import StreamingValidationPipeline
from test_validation import confirm, fixture, setup


class CountingConsumer:
    def __init__(self, on_row=None, on_finish=None):
        self.count = 0
        self.on_row = on_row
        self.on_finish = on_finish
        self.discarded_count = None
        self.finished = False

    def consume(self, row):
        self.count += 1
        assert row.source.record == self.count
        if self.on_row is not None:
            self.on_row()

    def finish(self):
        self.finished = True
        if self.on_finish is not None:
            self.on_finish()
        return self.count

    def discard(self):
        self.discarded_count = self.count
        self.count = 0


def controller_with_rows(amount="2"):
    controller = setup(fixture("a", [("x", "1", "2024-02-29", ""),
                                     ("y", amount, "2024-03-01", "")]))
    confirm(controller)
    return controller


def test_success_binds_consumed_result_before_owner_handoff():
    controller = controller_with_rows()
    request = controller.begin_validation()
    consumer = CountingConsumer()
    outcome = StreamingValidationPipeline().run(request, consumer)
    assert consumer.finished
    assert consumer.discarded_count == 2
    assert consumer.count == 0
    assert outcome.consumed.value == 2
    assert outcome.evidence.files[0].record_count == 2
    assert outcome.evidence.consumed is outcome.consumed
    assert controller.validation_handoff is None
    assert controller.finish_validation(request, outcome)
    assert controller.validation_handoff is outcome
    assert controller.view.state is State.UNVALIDATED
    assert not controller.view.can_save

    with ThreadPoolExecutor(max_workers=1) as worker:
        fetched = worker.submit(lambda: controller.validation_handoff)
        with pytest.raises(TransitionError):
            fetched.result()

    controller.begin_run()
    assert controller.validation_handoff is None
    assert not evidence_for(outcome.evidence, request, outcome.consumed)


@pytest.mark.parametrize("mismatch", ["copy", "unissued", "other_result", "missing_result",
                                      "other_input", "other_conditions", "other_generation"])
def test_rejects_mismatched_handoff(mismatch):
    controller = controller_with_rows()
    request = controller.begin_validation()
    pipeline = StreamingValidationPipeline()
    outcome = pipeline.run(request, CountingConsumer())
    if mismatch == "copy":
        wrong = replace(outcome, evidence=copy(outcome.evidence))
    elif mismatch == "unissued":
        evidence = ValidationEvidence(request, outcome.evidence.files, outcome.consumed)
        wrong = replace(outcome, evidence=evidence)
    elif mismatch == "other_result":
        other = pipeline.run(request, CountingConsumer())
        assert other.consumed.value == outcome.consumed.value
        wrong = replace(outcome, consumed=other.consumed)
    elif mismatch == "missing_result":
        wrong = replace(outcome, consumed=None)
    else:
        if mismatch == "other_input":
            other = controller_with_rows("3")
            wrong = pipeline.run(other.begin_validation(), CountingConsumer())
        else:
            assert controller.finish_validation(request, outcome)
            conditions = controller.view.conditions
            if mismatch == "other_conditions":
                conditions = replace(conditions, average_places=4)
            controller.set_conditions(conditions)
            confirm(controller)
            request = controller.begin_validation()
            assert not controller.finish_validation(outcome.evidence.request, outcome)
            wrong = outcome
    assert controller.finish_validation(request, wrong)
    assert controller.validation_evidence is None
    assert controller.validation_handoff is None
    assert controller.view.diagnostics.errors[0].message == "型検証証跡が一致しません"


@pytest.mark.parametrize("when", ["consume", "finish", "before_handoff"])
def test_cancel_discards_partial_consumption(when):
    controller = controller_with_rows()
    request = controller.begin_validation()
    consumer = CountingConsumer(
        on_row=controller.request_cancel if when == "consume" else None,
        on_finish=controller.request_cancel if when == "finish" else None,
    )
    pipeline = StreamingValidationPipeline()
    if when == "before_handoff":
        outcome = pipeline.run(request, consumer)
        assert controller.request_cancel()
        assert not evidence_for(outcome.evidence, request, outcome.consumed)
    else:
        with pytest.raises(ReadCancelled):
            pipeline.run(request, consumer)
        outcome = ValidationOutcome()
    assert consumer.discarded_count == (1 if when == "consume" else 2)
    assert consumer.count == 0
    assert controller.finish_validation(request, outcome)
    assert controller.validation_evidence is None
    assert controller.validation_handoff is None


@pytest.mark.parametrize("when", ["consume", "finish"])
def test_consumer_exception_discards_partial_consumption(when):
    controller = controller_with_rows()
    request = controller.begin_validation()

    def fail():
        raise RuntimeError("処理失敗")

    consumer = CountingConsumer(on_row=fail if when == "consume" else None,
                                on_finish=fail if when == "finish" else None)
    with pytest.raises(RuntimeError, match="処理失敗"):
        StreamingValidationPipeline().run(request, consumer)
    assert consumer.discarded_count == (1 if when == "consume" else 2)
    assert consumer.count == 0
    assert controller.fail_operation(request.operation, failure("worker", "処理失敗"))
    assert controller.validation_evidence is None
    assert controller.validation_handoff is None


def test_invalid_csv_discards_provisional_rows_without_finishing_consumer():
    controller = controller_with_rows("invalid")
    request = controller.begin_validation()
    consumer = CountingConsumer()
    outcome = StreamingValidationPipeline().run(request, consumer)
    assert not consumer.finished
    assert consumer.discarded_count == 1
    assert consumer.count == 0
    assert outcome.evidence is None
    assert outcome.consumed is None
    assert outcome.diagnostics.total_errors == 1
    assert controller.finish_validation(request, outcome)
    assert controller.validation_handoff is None


def test_discard_failure_preserves_original_exception(monkeypatch):
    controller = controller_with_rows()
    request = controller.begin_validation()
    original = RuntimeError("処理失敗")

    def fail():
        raise original

    consumer = CountingConsumer(on_row=fail)
    discard = consumer.discard

    def fail_discard():
        discard()
        raise OSError("破棄失敗")

    monkeypatch.setattr(consumer, "discard", fail_discard)
    with pytest.raises(RuntimeError) as raised:
        StreamingValidationPipeline().run(request, consumer)
    assert raised.value is original
    assert consumer.discarded_count == 1
    assert consumer.count == 0


def test_structural_read_error_discards_partial_consumption(monkeypatch):
    controller = controller_with_rows()
    request = controller.begin_validation()
    consumer = CountingConsumer()
    snapshot = controller.view.inputs[0]
    error = InputReadError(snapshot.source_id, snapshot.path, "row_width", "列数が不正です",
                           record=2, physical_lines=(3, 3))
    read_next = CsvRecordStream.__next__

    def fail_after_first_consumed_row(records):
        # 事前検査を通過し、型検証で1行を消費した後の読み取りだけを失敗させる。
        if consumer.count == 1:
            raise error
        return read_next(records)

    monkeypatch.setattr(CsvRecordStream, "__next__", fail_after_first_consumed_row)
    outcome = StreamingValidationPipeline().run(request, consumer)
    assert consumer.discarded_count == 1
    assert consumer.count == 0
    assert not consumer.finished
    assert outcome.diagnostics is error.diagnostics
    assert outcome.evidence is None
    assert outcome.consumed is None
    assert controller.finish_validation(request, outcome)
    assert controller.validation_evidence is None
    assert controller.validation_handoff is None


def test_input_reload_expires_accepted_handoff():
    controller = controller_with_rows()
    request = controller.begin_validation()
    outcome = StreamingValidationPipeline().run(request, CountingConsumer())
    assert controller.finish_validation(request, outcome)
    assert controller.validation_handoff is outcome

    generation = controller.view.generation
    replacement = fixture("a", [("x", "3", "2024-02-29", "")])
    reload_operation = controller.begin_acquisition(
        (InputRequest(replacement.source_id, replacement.path),), mode=AcquisitionMode.RELOAD)
    assert controller.view.generation.inputs == generation.inputs + 1
    assert controller.view.generation.conditions == generation.conditions
    assert controller.validation_handoff is None
    assert controller.validation_evidence is None
    assert not evidence_for(outcome.evidence, request, outcome.consumed)

    assert controller.finish_acquisition(reload_operation, (replacement,))
    assert controller.view.inputs == (replacement,)
    assert controller.validation_handoff is None
    assert not controller.finish_validation(request, outcome)


def test_close_expires_accepted_handoff():
    controller = controller_with_rows()
    request = controller.begin_validation()
    outcome = StreamingValidationPipeline().run(request, CountingConsumer())
    assert controller.finish_validation(request, outcome)
    assert controller.validation_handoff is outcome

    assert controller.request_close()
    assert controller.view.closed
    assert controller.validation_handoff is None
    assert controller.validation_evidence is None
    assert not evidence_for(outcome.evidence, request, outcome.consumed)
