"""Tkを起動せず、画面と同じ配送と表示データを検査する。"""

from dataclasses import replace
import json
from threading import Event, get_ident

import pytest

from csv_automation.contracts import ColumnBinding, CommonColumn, Conditions, DataType, Metric, MetricKind
from csv_automation.input_delivery import InputDelivery, ValidationFinished, ValidationProgress
from csv_automation.output_validation import ExcelOutputValidator
from csv_automation.run_display import diagnostic_row, result_preview, run_failure_status, save_status
from csv_automation.state import Controller, State, TransitionError
from csv_automation.validation_pipeline import StreamingValidationPipeline, ValidationStage
from test_input_delivery import add_file, drain_until
from test_mapping_delivery import prepare
from test_spec_aggregation_acceptance import FIXTURES, STORE, STORE_EXPECTED
from tools.p2_fixtures import ab_conditions


def configure(delivery, tmp_path, content, *, dtype=DataType.TEXT):
    snapshot = add_file(delivery, tmp_path / "values.csv", content)
    delivery.controller.set_conditions(Conditions(
        (CommonColumn("項目", dtype),), (ColumnBinding(snapshot.source_id, "value", 0, "項目"),),
        ("項目",), (Metric(MetricKind.ROW_COUNT, "行数"),),
    ))
    prepare(delivery)
    delivery.confirm_mapping()
    return snapshot


def finish(delivery):
    drain_until(delivery, lambda: delivery.validation_stage is None)
    return delivery.controller.view


def test_ab_uses_gui_delivery_and_displays_fixed_expected_values():
    delivery = InputDelivery(Controller())
    controller = delivery.controller
    delivery.add((FIXTURES / "a.csv", FIXTURES / "b.csv"))
    drain_until(delivery, lambda: controller.view.state is State.UNVALIDATED)
    source_ids = dict(zip(("A", "B"), (item.source_id for item in controller.view.inputs), strict=True))
    base = ab_conditions()
    controller.set_conditions(replace(
        base, bindings=tuple(replace(binding, source_id=source_ids[binding.source_id])
                             for binding in base.bindings), groups=("店舗",), metrics=STORE,
    ))
    prepare(delivery)
    with pytest.raises(TransitionError, match="列対応を確認"):
        delivery.start_validation()
    delivery.confirm_mapping()
    delivery.start_validation()

    view = finish(delivery)
    preview = result_preview(view)
    assert preview.headers == ("店舗", "行数", "有効値数", "合計", "平均", "最小", "最大")
    assert preview.rows == tuple(tuple(map(str, row)) for row in STORE_EXPECTED)
    assert preview.summary == "採用 6 行 ｜ 集計結果 2 / 2 行を表示"
    assert preview.metrics == (("行数", 6, 0), ("有効値数", 5, 1), ("合計", 5, 1),
                               ("平均", 5, 1), ("最小", 5, 1), ("最大", 5, 1))
    assert view.diagnostics.total_errors == 0
    assert view.can_save
    assert save_status(view, run_failure_status(view)) == "Excel保存可"


@pytest.mark.parametrize(("content", "dtype", "location", "reason"), [
    (b"value\ninvalid\n", DataType.NUMBER, "CSV 1（values.csv） / データレコード 1 / 物理行 2 / 列 項目",
     "型エラーがあります"),
    (b"value\na\x0bb\n", DataType.TEXT, "集計結果!A2", "出力制限違反があります"),
])
def test_run_diagnostics_are_distinct(tmp_path, content, dtype, location, reason):
    delivery = InputDelivery(Controller())
    snapshot = configure(delivery, tmp_path, content, dtype=dtype)
    delivery.start_validation()
    view = finish(delivery)
    issue, = view.diagnostics.errors
    row = diagnostic_row(issue, snapshot.source_id, snapshot.path.name)
    assert row[0] == location
    assert location not in row[1]
    assert run_failure_status(view) == reason
    assert save_status(view, reason) == f"Excel保存不可（{reason}）"
    assert result_preview(view) is None and not view.can_save


def test_output_not_performed_is_a_notice(tmp_path):
    delivery = InputDelivery(Controller(), pipeline=StreamingValidationPipeline(None))
    configure(delivery, tmp_path, b"value\na\n")
    delivery.start_validation()
    view = finish(delivery)
    assert view.diagnostics.total_errors == 0
    assert run_failure_status(view) == "出力検証は未実施です"
    assert save_status(view, run_failure_status(view)) == "Excel保存不可（出力検証は未実施です）"
    assert result_preview(view) is None and not view.can_save


@pytest.mark.parametrize("close", [False, True])
def test_cancel_or_close_while_output_validation_runs(tmp_path, monkeypatch, close):
    entered, release = Event(), Event()
    calls = []
    original = ExcelOutputValidator.validate_with_output

    def wait_for_release(self, result, cancel):
        calls.append(get_ident())
        entered.set()
        assert release.wait(5)
        return original(self, result, cancel)

    monkeypatch.setattr(ExcelOutputValidator, "validate_with_output", wait_for_release)
    delivery = InputDelivery(Controller())
    configure(delivery, tmp_path, b"value\na\n")
    delivery.start_validation()
    try:
        drain_until(delivery, lambda: entered.is_set() and
                    delivery.validation_stage is ValidationStage.CHECKING_OUTPUT)
        assert calls and calls[0] != get_ident()
        if close:
            delivery.request_close(lambda: False)
            assert not delivery.controller.view.close_requested
            delivery.request_close(lambda: True)
            assert not delivery.ready_to_close
        else:
            assert delivery.cancel()
        assert delivery.controller.view.cancel_requested
        assert delivery.controller.view.state is State.RUNNING
    finally:
        release.set()
    view = finish(delivery)
    assert delivery.ready_to_close is close
    assert run_failure_status(view) == "検証・集計を中断しました"
    assert view.diagnostics.total_errors == 0
    assert result_preview(view) is None and not view.can_save


def test_old_completion_cannot_enable_saving_for_new_generation(tmp_path, monkeypatch):
    delivery = InputDelivery(Controller())
    configure(delivery, tmp_path, b"value\na\n")
    controller = delivery.controller
    delivery.start_validation()
    while not isinstance(event := delivery.events.get(timeout=5), ValidationFinished):
        assert isinstance(event, ValidationProgress)
    assert not controller.view.can_save
    delivery.events.put(event)
    assert finish(delivery).can_save
    controller.set_conditions(controller.view.conditions)
    prepare(delivery)
    delivery.confirm_mapping()
    entered, release = Event(), Event()
    original = StreamingValidationPipeline.run_aggregation

    def blocked(self, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(StreamingValidationPipeline, "run_aggregation", blocked)
    delivery.start_validation()
    try:
        assert entered.wait(5)
        delivery.events.put(ValidationProgress(event.request, ValidationStage.CHECKING_OUTPUT))
        delivery.events.put(event)
        assert not delivery.drain()
        assert controller.view.state is State.RUNNING
        assert delivery.validation_stage is ValidationStage.AGGREGATING
        assert result_preview(controller.view) is None and not controller.view.can_save
    finally:
        release.set()
    view = finish(delivery)
    assert view.can_save and view.result.generation == view.generation


def test_unexpected_exception_uses_fixed_diagnostic(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("内部例外の詳細")

    delivery = InputDelivery(Controller())
    configure(delivery, tmp_path, b"value\na\n")
    monkeypatch.setattr(StreamingValidationPipeline, "run_aggregation", fail)
    delivery.start_validation()
    view = finish(delivery)
    issue, = view.diagnostics.errors
    assert (issue.code, issue.message) == ("validation_worker", "検証・集計を完了できませんでした")
    assert not view.can_save


def test_result_preview_is_limited_to_1000_rows(tmp_path):
    delivery = InputDelivery(Controller())
    content = "value\n" + "".join(f"{i:04}\n" for i in range(1001))
    configure(delivery, tmp_path, content.encode())
    delivery.start_validation()
    view = finish(delivery)
    preview = result_preview(view)
    assert view.can_save and view.result.group_rows == 1001
    assert len(preview.rows) == 1000
    assert preview.rows[0] == ("0000", "1")
    assert preview.rows[-1] == ("0999", "1")
    assert preview.summary == "採用 1001 行 ｜ 集計結果 1000 / 1001 行を表示"


def test_cancel_while_aggregating(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    from csv_automation.aggregation import _StreamingRun

    entered, release = Event(), Event()
    consume = _StreamingRun.consume

    def blocked(self, row):
        consume(self, row)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(_StreamingRun, "consume", blocked)
    delivery = InputDelivery(Controller())
    configure(delivery, tmp_path, b"value\na\nb\n")
    delivery.start_validation()
    try:
        assert entered.wait(5)
        assert delivery.validation_stage is ValidationStage.AGGREGATING
        assert delivery.cancel()
        assert delivery.controller.view.state is State.RUNNING
    finally:
        release.set()
    view = finish(delivery)
    assert view.notice == "検証・集計を中断しました"
    assert view.diagnostics.total_errors == 0
    assert view.result is None and not view.can_save
    report = tmp_path / "cancelled.json"
    assert delivery.diagnostics.save_report(report, view.inputs).committed
    saved = json.loads(report.read_bytes())
    stages = {item["stage"]: item["result"] for item in saved["stages"]}
    assert stages["validation"] == stages["aggregation"] == "cancelled"
    assert stages["output_validation"] == "skipped"
    assert saved["diagnostics"] == []


def test_rejected_validation_completion_clears_delivery_job(tmp_path, monkeypatch):
    delivery = InputDelivery(Controller())
    configure(delivery, tmp_path, b"value\na\n")
    monkeypatch.setattr(delivery.controller, "finish_validation", lambda *_: False)
    delivery.start_validation()
    finish(delivery)
    assert delivery._validation_job is None
