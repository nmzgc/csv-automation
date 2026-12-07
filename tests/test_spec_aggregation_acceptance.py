"""SPEC §12.2 の固定CSVを取得から出力検証まで検査する。"""

from codecs import BOM_UTF8
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from csv_automation.confirmation import prepare_confirmation
from csv_automation.contracts import Diagnostics, Encoding, Metric, MetricKind, Period
from csv_automation.reading import SnapshotAcquirer
from csv_automation.output_model import build_output_model
from csv_automation.output_validation import validate_output_model
from csv_automation.state import Controller, InputRequest, State
from csv_automation.validation import ValidationNotice
from csv_automation.validation_pipeline import StreamingValidationPipeline
from test_output_validation import assert_unvalidated
from tools.p2_fixtures import ab_conditions


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "spec_12_2"
SALES = "売上金額"
ROWS = Metric(MetricKind.ROW_COUNT, "行数")
VALID = Metric(MetricKind.VALID_COUNT, "有効値数", SALES)
SUM = Metric(MetricKind.SUM, "合計", SALES)
AVG = Metric(MetricKind.AVERAGE, "平均", SALES)
MIN = Metric(MetricKind.MIN, "最小", SALES)
MAX = Metric(MetricKind.MAX, "最大", SALES)
QUANTITY_SUM = Metric(MetricKind.SUM, "数量合計", "数量")
QUANTITY_VALID = Metric(MetricKind.VALID_COUNT, "数量有効値数", "数量")
MONTHLY = (ROWS, VALID, SUM, AVG)
STORE = MONTHLY + (MIN, MAX)
STORE_EXPECTED = (("東", 4, 3, "200", "66.67", "-100", "200"),
                  ("西", 2, 2, "750", "375.00", "0", "750"))


def run_aggregation(conditions, requests, pipeline):
    controller = Controller()
    with ThreadPoolExecutor(max_workers=1) as worker:
        operation = controller.begin_acquisition(requests)
        acquired = worker.submit(SnapshotAcquirer().acquire, requests, operation.cancel).result()
        assert acquired.diagnostics == Diagnostics()
        assert controller.finish_acquisition(operation, acquired.snapshots, acquired.diagnostics)
        controller.set_conditions(conditions)
        operation = controller.begin_confirmation()
        preview = worker.submit(prepare_confirmation, operation).result()
        encodings = {"A": Encoding.UTF8_BOM, "B": Encoding.CP932, "C": Encoding.UTF8_BOM}
        assert [file.encoding for file in preview.files] == [encodings[item.source_id] for item in requests]
        assert controller.finish_confirmation(operation, preview)
        assert controller.confirm_mapping(preview)
        request = controller.begin_validation()
        outcome = worker.submit(pipeline.run_aggregation, request).result()
    assert controller.finish_validation(request, outcome)
    return controller, outcome


def aggregate_files(conditions, requests):
    controller, outcome = run_aggregation(conditions, requests, StreamingValidationPipeline())
    assert outcome.diagnostics == Diagnostics()
    assert controller.validation_handoff is outcome
    assert controller.validation_evidence is outcome.evidence
    assert controller.view.state is State.VALID
    assert controller.validated_output is not None
    assert controller.view.can_save
    assert controller.view.result is outcome.consumed.value
    return outcome.consumed.value


@pytest.fixture
def ab():
    a, b = (FIXTURES / "a.csv").read_bytes(), (FIXTURES / "b.csv").read_bytes()
    assert a.startswith(BOM_UTF8)
    assert a.count(b"\r\n") == a.count(b"\n") == 4
    assert not b.startswith(BOM_UTF8)
    assert b.count(b"\n") == 4 and b"\r" not in b
    return (InputRequest("A", FIXTURES / "a.csv"), InputRequest("B", FIXTURES / "b.csv"))


def test_spec_12_2_aggregation_without_output_validator(ab):
    conditions = replace(ab_conditions(), groups=("店舗",), metrics=STORE)
    controller, outcome = run_aggregation(conditions, ab, StreamingValidationPipeline(None))

    assert outcome.diagnostics == Diagnostics()
    assert outcome.notice is ValidationNotice.OUTPUT_NOT_PERFORMED
    assert controller.view.notice == "出力検証は未実施です"
    assert_unvalidated(controller)


def test_spec_12_2_default_pipeline_validates_output_for_saving(ab):
    conditions = replace(ab_conditions(), groups=("店舗",), metrics=STORE)
    controller, outcome = run_aggregation(conditions, ab, StreamingValidationPipeline())

    assert outcome.diagnostics == Diagnostics()
    assert outcome.notice is None
    assert controller.view.state is State.VALID
    assert controller.view.can_save
    result = controller.view.result
    assert result is outcome.consumed.value
    assert display_rows(result) == STORE_EXPECTED

    output = controller.validated_output
    assert output is outcome.evidence.output
    assert output.context.confirmation is outcome.evidence.request.confirmation
    assert output.context.files is outcome.evidence.files
    save = controller.begin_save()
    try:
        assert controller.validated_output is output
        assert controller.validated_output.context is output.context
        model = build_output_model(result, output.context, save.cancel)
        assert model == output.model
        summary = {label.value: value.value for label, value in model.summary.rows}
        assert summary["実行日時"] == output.context.executed_at.isoformat(timespec="seconds")
        assert validate_output_model(model, save.cancel) == Diagnostics()
    finally:
        assert controller.finish_save(save, committed=False)
    assert controller.validated_output is output
    controller.set_conditions(conditions)
    assert controller.validated_output is None


@pytest.mark.parametrize(("groups", "period", "metrics", "keys", "expected"), [
    (("店舗",), None, STORE, ("店舗",), STORE_EXPECTED),
    ((), None, STORE + (QUANTITY_SUM, QUANTITY_VALID), (),
     ((6, 5, "950", "190.00", "-100", "750", "6", 6),)),
    ((), Period.MONTH, MONTHLY, ("年月",),
     (("2024-01", 4, 3, "200", "66.67"), ("2024-02", 1, 1, "0", "0.00"),
      ("2025-01", 1, 1, "750", "750.00"))),
    ((), Period.YEAR, (SUM, AVG, VALID), ("年",),
     (("2024", "200", "50.00", 4), ("2025", "750", "750.00", 1))),
    (("店舗",), Period.MONTH, MONTHLY, ("店舗", "年月"),
     (("東", "2024-01", 4, 3, "200", "66.67"), ("西", "2024-02", 1, 1, "0", "0.00"),
      ("西", "2025-01", 1, 1, "750", "750.00"))),
], ids=["store", "total", "month", "year", "store-month"])
def test_spec_12_2_aggregation(ab, groups, period, metrics, keys, expected):
    conditions = replace(ab_conditions(), groups=groups, metrics=metrics, period=period,
                         period_column="注文日" if period else None)
    result = aggregate_files(conditions, ab)
    assert result.headers == keys + tuple(metric.output_name for metric in metrics)
    assert result.input_rows == 6
    # 文字列化してDecimalの平均表示桁も照合する。
    assert display_rows(result) == expected
    assert result.counts.totals.row_count == 6
    for metric, counts in zip(metrics, result.counts.totals.metrics, strict=True):
        assert (counts.valid, counts.missing) == ((5, 1) if metric.column == SALES else (6, 0))


def display_rows(result):
    return tuple(tuple(str(value) if isinstance(value, Decimal) else value for value in row)
                 for row in result.rows)


def test_spec_12_2_duplicate_first_record_in_separate_file(ab, tmp_path):
    path = tmp_path / "c.csv"
    header, first, *_ = ab[0].path.read_bytes().splitlines(keepends=True)
    path.write_bytes(header + first)
    base = ab_conditions()
    bindings = base.bindings + tuple(replace(binding, source_id="C") for binding in base.bindings
                                     if binding.source_id == "A")
    result = aggregate_files(replace(base, bindings=bindings, metrics=MONTHLY),
                             ab + (InputRequest("C", path),))
    assert result.input_rows == 7
    assert display_rows(result) == ((7, 6, "1150", "191.67"),)


def test_spec_12_2_reordered_inputs_preserve_values_and_result_order(ab, tmp_path):
    reversed_rows = []
    for request in reversed(ab):
        header, *rows = request.path.read_bytes().splitlines(keepends=True)
        reordered = tmp_path / request.path.name
        reordered.write_bytes(header + b"".join(reversed(rows)))
        reversed_rows.append(InputRequest(request.source_id, reordered))
    conditions = replace(ab_conditions(), groups=("店舗",), metrics=MONTHLY,
                         period=Period.MONTH, period_column="注文日")
    original = aggregate_files(conditions, ab)
    reordered = aggregate_files(conditions, tuple(reversed_rows))
    assert original.headers == reordered.headers
    assert original.rows == reordered.rows
    assert original.counts == reordered.counts
    assert display_rows(reordered) == (
        ("東", "2024-01", 4, 3, "200", "66.67"), ("西", "2024-02", 1, 1, "0", "0.00"),
        ("西", "2025-01", 1, 1, "750", "750.00"),
    )


@pytest.mark.parametrize("order", ["files-only", "rows-only"])
def test_spec_12_2_store_results_preserve_order_and_values(ab, tmp_path, order):
    if order == "files-only":
        requests = tuple(reversed(ab))
    else:
        reordered_files = []
        for request in ab:
            header, *rows = request.path.read_bytes().splitlines(keepends=True)
            path = tmp_path / request.path.name
            path.write_bytes(header + b"".join(reversed(rows)))
            reordered_files.append(InputRequest(request.source_id, path))
        requests = tuple(reordered_files)

    conditions = replace(ab_conditions(), groups=("店舗",), metrics=STORE)
    result = aggregate_files(conditions, requests)
    assert result.headers == ("店舗",) + tuple(metric.output_name for metric in STORE)
    assert display_rows(result) == STORE_EXPECTED
