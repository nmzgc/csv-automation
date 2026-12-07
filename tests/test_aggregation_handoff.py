"""型検証と集計の引き渡しを架空入力で検査する。"""

from copy import copy
from dataclasses import replace
from decimal import Context, Inexact

import pytest

from csv_automation import aggregation
from csv_automation.aggregation import AggregationError, AggregationFailure
from csv_automation.contracts import Diagnostics, Metric, MetricKind
from csv_automation.reading import ReadCancelled
from csv_automation.validation_pipeline import StreamingValidationPipeline
from test_validation import confirm, fixture, setup
from test_validation_pipeline import controller_with_rows


class AcceptOutput:
    def validate(self, result, cancel):
        return Diagnostics()


@pytest.mark.parametrize("failure_kind", [None, "input_limit", "group_limit", "arithmetic"])
def test_late_type_errors_prevent_handoff_after_aggregation_failure(monkeypatch, failure_kind):
    controller = setup(fixture("a", [
        ("x", "1", "2024-02-29", ""),
        ("y", "22", "2024-02-29", ""),
        ("z", "bad", "2024-02-29", ""),
        ("z", "3", "2024-02-30", ""),
    ]))
    config = controller.view.conditions
    if failure_kind == "input_limit":
        monkeypatch.setattr(aggregation, "MAX_INPUT_ROWS", 1)
    elif failure_kind == "group_limit":
        monkeypatch.setattr(aggregation, "MAX_GROUPS", 1)
        config = replace(config, groups=("品名",))
    elif failure_kind == "arithmetic":
        monkeypatch.setattr(aggregation, "_context", lambda: Context(prec=1, traps=[Inexact]))
        config = replace(config, metrics=(Metric(MetricKind.SUM, "合計", "額"),))
    controller.set_conditions(config)
    confirm(controller)
    request = controller.begin_validation()
    outcome = StreamingValidationPipeline().run_aggregation(request)
    expected = ["invalid_cell", "invalid_cell"]
    if failure_kind:
        expected.append(f"aggregation_{failure_kind}")
    assert [issue.code for issue in outcome.diagnostics.errors] == expected
    assert outcome.diagnostics.total_errors == len(expected)
    assert [issue.source.record for issue in outcome.diagnostics.errors[:2]] == [3, 4]
    assert outcome.evidence is outcome.consumed is None
    assert controller.finish_validation(request, outcome)
    assert controller.view.diagnostics == outcome.diagnostics
    assert controller.validation_handoff is None
    assert not controller.view.can_save


def test_aggregation_failure_reserves_last_diagnostic_at_display_limit(monkeypatch):
    monkeypatch.setattr(aggregation, "MAX_INPUT_ROWS", 1)
    type_errors = 1001
    rows = [("x", "1", "2024-02-29", "")] * 2
    rows += [("x", "bad", "2024-02-29", "")] * type_errors
    controller = setup(fixture("a", rows))
    confirm(controller)

    outcome = StreamingValidationPipeline().run_aggregation(controller.begin_validation())

    assert len(outcome.diagnostics.errors) == 1000
    assert [issue.code for issue in outcome.diagnostics.errors[:-1]] == ["invalid_cell"] * 999
    assert outcome.diagnostics.errors[-1].code == "aggregation_input_limit"
    assert outcome.diagnostics.total_errors == type_errors + 1


def test_aggregation_failure_alone_prevents_handoff(monkeypatch):
    monkeypatch.setattr(aggregation, "MAX_INPUT_ROWS", 1)
    controller = controller_with_rows()
    outcome = StreamingValidationPipeline().run_aggregation(controller.begin_validation())
    assert outcome.evidence is outcome.consumed is None
    assert outcome.diagnostics.total_errors == 1
    assert outcome.diagnostics.errors[0].code == "aggregation_input_limit"


def test_all_inputs_empty_is_distinguished():
    controller = setup(fixture("a", []), fixture("b", []))
    confirm(controller)
    request = controller.begin_validation()
    outcome = StreamingValidationPipeline().run_aggregation(request)
    assert outcome.evidence is outcome.consumed is None
    assert outcome.diagnostics.total_errors == 1
    assert outcome.diagnostics.errors[0].code == "aggregation_empty_input"
    assert controller.finish_validation(request, outcome)
    assert controller.validation_handoff is None
    assert not controller.view.can_save


@pytest.mark.parametrize("when", ["consume", "finish"])
def test_aggregation_cancel_is_read_cancel_and_closes_run(monkeypatch, when):
    controller = controller_with_rows()
    request = controller.begin_validation()
    run = aggregation.StreamingAggregator().start(
        request.confirmation.request.conditions, request.operation.generation, request.operation.cancel)
    original = getattr(run, when)
    calls = 0

    def cancel_inside_aggregation(*args):
        nonlocal calls
        calls += 1
        if when == "finish" or calls == 2:
            assert controller.request_cancel()
        return original(*args)

    monkeypatch.setattr(run, when, cancel_inside_aggregation)
    with pytest.raises(ReadCancelled) as caught:
        StreamingValidationPipeline().run(request, run)
    assert isinstance(caught.value.__cause__, AggregationError)
    assert caught.value.__cause__.reason is AggregationFailure.CANCELLED
    with pytest.raises(AggregationError) as closed:
        type(run).finish(run)
    assert closed.value.reason is AggregationFailure.CLOSED
    assert controller.finish_validation(request)
    assert controller.validation_handoff is None
    assert not controller.view.can_save


@pytest.mark.parametrize("mismatch", ["operation", "generation", "conditions", "input", "copy", "candidate"])
def test_aggregation_handoff_rejects_stale_or_mismatched_evidence(mismatch):
    controller = controller_with_rows()
    config = replace(controller.view.conditions, metrics=(Metric(MetricKind.AVERAGE, "平均", "額"),))
    controller.set_conditions(config)
    confirm(controller)
    pipeline = StreamingValidationPipeline(AcceptOutput())
    request = controller.begin_validation()
    outcome = pipeline.run_aggregation(request)
    assert str(outcome.consumed.value.rows[0][0]) == "1.50"
    other_request = request
    wrong = outcome
    if mismatch == "copy":
        wrong = replace(outcome, evidence=copy(outcome.evidence))
    elif mismatch == "candidate":
        another = pipeline.run_aggregation(request)
        assert another.consumed.value == outcome.consumed.value
        wrong = replace(outcome, consumed=another.consumed)
    elif mismatch == "input":
        other = controller_with_rows("3")
        other.set_conditions(config)
        confirm(other)
        wrong = pipeline.run_aggregation(other.begin_validation())
    else:
        assert controller.finish_validation(request, outcome)
        assert controller.validation_handoff is outcome
        if mismatch != "operation":
            controller.set_conditions(replace(config, average_places=4) if mismatch == "conditions" else config)
            confirm(controller)
        other_request = controller.begin_validation()
        assert request.operation is not other_request.operation
        assert (request.operation.generation == other_request.operation.generation) == (mismatch == "operation")
        assert not controller.finish_validation(request, outcome)
    assert controller.finish_validation(other_request, wrong)
    assert controller.validation_handoff is None
    assert controller.validation_evidence is None
    assert controller.view.diagnostics.errors[0].message == "型検証証跡が一致しません"
