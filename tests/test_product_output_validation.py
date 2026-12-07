"""既定の実行経路で出力検証と引き渡しの失敗を検査する。"""

from dataclasses import replace
import json

import pytest

from csv_automation import __version__, output_validation
from csv_automation.contracts import Diagnostics
from csv_automation.reading import ReadCancelled
from csv_automation.validation_pipeline import StreamingValidationPipeline
from test_output_model import sample_controller
from test_output_validation import assert_unvalidated
from test_validation import confirm


def test_default_validator_reports_real_output_violation(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    controller = sample_controller("列\x0b名")
    request = controller.begin_validation()
    outcome = StreamingValidationPipeline().run_aggregation(request)

    assert outcome.diagnostics.total_errors == 3
    assert [(issue.code, issue.sheet, issue.coordinate) for issue in outcome.diagnostics.errors] == [
        ("output_forbidden_character", "集計結果", "D1"),
        ("output_forbidden_character", "実行概要", "B24"),
        ("output_forbidden_character", "実行概要", "B66"),
    ]
    assert outcome.evidence is outcome.consumed is outcome.notice is None
    assert controller.finish_validation(request, outcome)
    assert controller.view.diagnostics is outcome.diagnostics
    assert not (tmp_path / "CsvAutomation" / "logs" / "application.log").exists()
    assert_unvalidated(controller)


@pytest.mark.parametrize("stage", ["factory", "validator"])
def test_validator_exception_logs_only_fixed_fields(tmp_path, monkeypatch, stage):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    controller = sample_controller()
    request = controller.begin_validation()
    secrets = ("CSV明細_98765", "password=secret-token", "/private/account/orders.csv")

    def crash(*args):
        raise RuntimeError(" ".join(secrets))

    if stage == "factory":
        monkeypatch.setattr(output_validation.ExcelOutputValidator, "from_evidence", crash)
    else:
        monkeypatch.setattr(output_validation, "validate_output_model", crash)
    outcome = StreamingValidationPipeline().run_aggregation(request)

    assert outcome.evidence is outcome.consumed is outcome.notice is None
    assert outcome.diagnostics.total_errors == 1
    issue, = outcome.diagnostics.errors
    assert (issue.code, issue.message, issue.remedy, issue.source, issue.column) == (
        "output_validation_failed", "出力検証を完了できませんでした", "再実行してください", None, None)
    log = (tmp_path / "CsvAutomation" / "logs" / "application.log").read_text(encoding="utf-8")
    assert json.loads(log) == {
        "app_version": __version__, "stage": "output_validation",
        "error_type": "validator_exception", "message": issue.message,
    }
    assert all(secret not in log and secret not in repr(outcome) for secret in secrets)
    assert controller.finish_validation(request, outcome)
    assert_unvalidated(controller)


@pytest.mark.parametrize("reply", [None, (Diagnostics(), None)], ids=["wrong-type", "missing-output"])
def test_default_validator_rejects_invalid_reply(tmp_path, monkeypatch, reply):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    controller = sample_controller()
    request = controller.begin_validation()
    monkeypatch.setattr(output_validation.ExcelOutputValidator, "validate_with_output",
                        lambda *args: reply)
    outcome = StreamingValidationPipeline().run_aggregation(request)

    issue, = outcome.diagnostics.errors
    assert issue.code == "output_validation_failed"
    assert outcome.evidence is outcome.consumed is None
    log = (tmp_path / "CsvAutomation" / "logs" / "application.log").read_text(encoding="utf-8")
    assert json.loads(log) == {
        "app_version": __version__, "stage": "output_validation",
        "error_type": "invalid_response", "message": issue.message,
    }
    assert controller.finish_validation(request, outcome)
    assert_unvalidated(controller)


@pytest.mark.parametrize("when", ["before_call", "during_call", "before_handoff"])
def test_default_validator_cancellation_discards_output(tmp_path, monkeypatch, when):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    controller = sample_controller()
    request = controller.begin_validation()
    validated_cells = []
    original = output_validation._cell_error

    def check(cell):
        if when == "during_call" and not validated_cells:
            assert controller.request_cancel()
        validated_cells.append(cell)
        return original(cell)

    monkeypatch.setattr(output_validation, "_cell_error", check)
    pipeline = StreamingValidationPipeline()
    if when == "before_handoff":
        outcome = pipeline.run_aggregation(request)
        assert outcome.evidence.output is not None
        assert controller.request_cancel()
        assert controller.finish_validation(request, outcome)
    else:
        if when == "before_call":
            assert controller.request_cancel()
        with pytest.raises(ReadCancelled):
            pipeline.run_aggregation(request)
        assert bool(validated_cells) == (when == "during_call")
        assert controller.finish_validation(request)
    assert controller.view.notice == "検証・集計を中断しました"
    assert controller.view.diagnostics == Diagnostics()
    assert not (tmp_path / "CsvAutomation" / "logs" / "application.log").exists()
    assert_unvalidated(controller)


@pytest.mark.parametrize("mismatch", ["generation", "operation", "result"])
def test_controller_rejects_mismatched_product_evidence(mismatch):
    controller = sample_controller()
    pipeline = StreamingValidationPipeline()
    request = controller.begin_validation()
    previous = pipeline.run_aggregation(request)
    assert previous.evidence.output is not None
    if mismatch == "result":
        current = pipeline.run_aggregation(request)
        assert current.consumed.value == previous.consumed.value
        assert current.consumed.value is not previous.consumed.value
        wrong = replace(previous, consumed=current.consumed)
    else:
        old_request = request
        assert controller.finish_validation(old_request, previous)
        if mismatch == "generation":
            controller.set_conditions(controller.view.conditions)
            confirm(controller)
        request = controller.begin_validation()
        assert old_request.operation is not request.operation
        assert (old_request.operation.generation == request.operation.generation) == (mismatch == "operation")
        assert not controller.finish_validation(old_request, previous)
        wrong = previous
    assert controller.finish_validation(request, wrong)
    assert controller.view.diagnostics.errors[0].message == "型検証証跡が一致しません"
    assert_unvalidated(controller)
