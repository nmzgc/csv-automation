"""製品出力モデルのセル、境界、結果有効化を検査する。"""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from csv_automation.contracts import Metric, MetricKind, Period
from csv_automation.output_model import (
    CellKind, NumericTextReason, OutputCell, OutputContext, OutputModel, OutputSheet,
    build_output_model,
)
from csv_automation.output_validation import ExcelOutputValidator, validate_output_model
from csv_automation.reading import ReadCancelled
from csv_automation.validation_pipeline import StreamingValidationPipeline
from test_confirmation import item
from test_validation import confirm, fixture, setup

ACTIVE = SimpleNamespace(is_cancelled=False)
STAMP = datetime(2026, 11, 22, 0, 0, tzinfo=timezone.utc)
TEXT = OutputCell(CellKind.TEXT, "正常", "@")
BLANK = OutputCell(CellKind.BLANK, None)


def run(controller):
    request = controller.begin_validation()
    contexts = []

    def validator(evidence):
        context = OutputContext(request.confirmation, evidence.files, STAMP)
        contexts.append(context)
        return ExcelOutputValidator(context)

    outcome = StreamingValidationPipeline(output_validator_factory=validator).run_aggregation(request)
    assert controller.finish_validation(request, outcome)
    return outcome, contexts[0]


def sample_controller(header="合計"):
    first = fixture("a", [
        ("(空欄)", "999999999999999.999999", "0001-01-01", ""),
        ("", "0.000001", "", ""),
    ])
    controller = setup(first, fixture("b", []), nullable=True)
    controller.set_conditions(replace(
        controller.view.conditions, groups=("品名", "日"),
        metrics=(Metric(MetricKind.SUM, header, "額"), Metric(MetricKind.AVERAGE, "平均", "額")),
        period=Period.MONTH, period_column="日",
    ))
    confirm(controller)
    return controller


def sample_model():
    outcome, context = run(sample_controller())
    result = outcome.consumed.value
    return build_output_model(result, context, ACTIVE), result, context


def test_model_contains_layout_missing_keys_metadata_and_independent_notices():
    model, _, _ = sample_model()
    result, summary = model.sheets
    assert result.freeze_first_row and result.filter_table
    assert result.column_count == 8 and result.row_count == 3
    assert result.auxiliary_keys == ((1, 6), (2, 7), (3, 8))
    assert [cell.value for cell in result.rows[0][:3]] == ["(空欄)", "0001-01-01", "0001-01"]
    assert result.rows[0][0] == result.rows[1][0]
    assert [cell.value for cell in result.rows[0][-3:]] == [False, False, False]
    assert [cell.value for cell in result.rows[1][-3:]] == [True, True, True]
    assert result.rows[0][3].value == "999999999999999.999999"
    assert result.rows[0][4].value == "1000000000000000.00"
    assert result.rows[1][4].number_format == "0.00"
    assert [(notice.column, notice.count, notice.reason) for notice in model.numeric_text_notices] == [
        ("合計", 1, NumericTextReason.CANDIDATE_LIMIT),
        ("平均", 1, NumericTextReason.CANDIDATE_LIMIT),
    ]
    info = {label.value: value.value for label, value in summary.rows}
    assert info["実行日時"] == "2026-11-22T00:00:00+00:00"
    assert info["設定バージョン"] == 1.0
    assert info["入力 1 件数"] == 2.0
    assert info["入力 1 対応 元列 3 日付形式"] == "YYYY-MM-DD"
    assert info["入力 1 共通列 1 欠損件数"] == 1.0
    assert info["入力 1 警告 未使用元列 4"] == "ignored"
    assert info["入力 1 警告 未対応共通列"] == "未対応"
    assert info["入力 2 警告"] == "データ行がありません"
    assert info["数値の文字列化 1 件数"] == 1.0
    with pytest.raises(FrozenInstanceError):
        result.rows[0][0].value = "置換"


def test_summary_only_violation_discards_candidate_and_evidence():
    controller = setup(item("a", "name,amount,date,igno\x01red\nx,1,2024-01-01,none\n"))
    confirm(controller)
    outcome, _ = run(controller)
    assert outcome.consumed is outcome.evidence is None
    assert controller.view.result is None and not controller.view.can_save
    assert outcome.diagnostics.total_errors == 1
    issue, = outcome.diagnostics.errors
    assert (issue.sheet, issue.coordinate, issue.code) == (
        "実行概要", "B37", "output_forbidden_character")


def test_auxiliary_collision_is_rejected_with_the_generated_header_address():
    controller = sample_controller("品名__欠損")
    request = controller.begin_validation()

    def unexpected_validator(_evidence):
        pytest.fail("補助列の衝突があるまま集計を開始しました")

    pipeline = StreamingValidationPipeline(output_validator_factory=unexpected_validator)
    outcome = pipeline.run_aggregation(request)
    assert controller.finish_validation(request, outcome)
    issue, = outcome.diagnostics.errors
    assert (issue.sheet, issue.coordinate, issue.code) == (
        "集計結果", "F1", "output_auxiliary_collision")
    assert outcome.consumed is outcome.evidence is None
    assert not controller.view.can_save


@pytest.mark.parametrize(("target", "value", "code", "address"), [
    pytest.param("header", "X" * 32_768, "output_text_length", "D1", id="header-too-long"),
    ("header", "x\x0by", "output_forbidden_character", "D1"),
    pytest.param(
        "auxiliary", "X" * 32_768, "output_text_length", "F1", id="auxiliary-too-long"
    ),
    ("numeric", "=1+1\x00", "output_forbidden_character", "D2"),
    ("numeric", "999999999999999.999998", "output_numeric_mismatch", "D2"),
])
def test_revalidation_checks_header_auxiliary_and_numeric_text(target, value, code, address):
    model, _, _ = sample_model()
    sheet = model.result
    if target == "numeric":
        first, *rest = sheet.rows
        sheet = replace(sheet, rows=(first[:3] + (replace(first[3], value=value),) + first[4:],
                                     *rest))
    else:
        index = 3 if target == "header" else 5
        headers = list(sheet.headers)
        headers[index] = replace(headers[index], value=value)
        sheet = replace(sheet, headers=tuple(headers))
    issue, = validate_output_model(replace(model, result=sheet), ACTIVE).errors
    assert (issue.sheet, issue.coordinate, issue.code) == ("集計結果", address, code)


@pytest.mark.parametrize(("number", "kind"), [
    ("-0", CellKind.NUMBER), ("0.000001", CellKind.NUMBER),
    ("-0.000001", CellKind.NUMBER), ("0.000000999999", CellKind.TEXT),
    ("-0.000000999999", CellKind.TEXT), ("999999999999999", CellKind.NUMBER),
    ("1000000000000000", CellKind.TEXT), ("-1000000000000000", CellKind.TEXT),
    ("1234567890.12345", CellKind.NUMBER), ("1234567890.123456", CellKind.TEXT),
    ("1E+32766", CellKind.TEXT), ("1E+32767", CellKind.TEXT),
    ("-1E-32764", CellKind.TEXT), ("-1E-32765", CellKind.TEXT),
])
def test_decimal_boundaries(number, kind):
    _, result, context = sample_model()
    original = Decimal(number)
    first, second = result.rows
    result = replace(result, rows=(first[:3] + (original,) + first[4:], second))
    model = build_output_model(result, context, ACTIVE)
    cell = model.result.rows[0][3]
    assert cell.kind is kind
    outcome = validate_output_model(model, ACTIVE)
    if number in ("1E+32767", "-1E-32765"):
        issue, = outcome.errors
        assert (issue.code, issue.coordinate) == ("output_text_length", "D2")
    else:
        assert not outcome.errors
        if kind is CellKind.TEXT:
            assert cell.value == format(original, "f")


def test_roundtrip_failure_can_rebuild_with_fixed_average_text_and_notice():
    _, result, context = sample_model()
    model = build_output_model(result, context, ACTIVE, roundtrip_text=frozenset({(3, 5)}))
    cell = model.result.rows[1][4]
    assert (cell.kind, cell.value, cell.text_reason) == (
        CellKind.TEXT, "0.00", NumericTextReason.SAVE_ROUNDTRIP)
    assert not validate_output_model(model, ACTIVE).errors


@pytest.mark.parametrize("sheet_name", ["集計結果", "実行概要"])
@pytest.mark.parametrize(("axis", "limit", "code", "address"), [
    ("row", 1_048_576, "output_row_limit", "A1048577"),
    ("column", 16_384, "output_column_limit", "XFE1"),
])
def test_sheet_limits_include_headers(sheet_name, axis, limit, code, address):
    def make_sheet(size):
        if axis == "row":
            return OutputSheet(sheet_name, (TEXT,), ((BLANK,),) * (size - 1))
        return OutputSheet(sheet_name, tuple(replace(TEXT, value=str(i)) for i in range(size)), ())

    def workbook(sheet):
        if sheet_name == "集計結果":
            return OutputModel(sheet, OutputSheet("実行概要", (TEXT,), ()), ())
        return OutputModel(OutputSheet("集計結果", (TEXT,), ()), sheet, ())

    assert not validate_output_model(workbook(make_sheet(limit)), ACTIVE).errors
    issue, = validate_output_model(workbook(make_sheet(limit + 1)), ACTIVE).errors
    assert (issue.sheet, issue.coordinate, issue.code) == (sheet_name, address, code)


@pytest.mark.parametrize("char", ["\0", "\x0c", "\x1f", "\ud800", "\ufffe", "\uffff"])
def test_forbidden_xml_characters_and_allowed_whitespace(char):
    model = OutputModel(
        OutputSheet("集計結果", (TEXT,), ((replace(TEXT, value="=1+1\t\r\n😀"),),)),
        OutputSheet("実行概要", (TEXT,), ((replace(TEXT, value=char),),)),
        (),
    )
    issue, = validate_output_model(model, ACTIVE).errors
    assert (issue.sheet, issue.coordinate, issue.code) == (
        "実行概要", "A2", "output_forbidden_character")


@pytest.mark.parametrize(("value", "over_limit"), [
    ("😀" * 32_767, True),
    ("😀" * 16_383 + "a", False),
    ("😀" * 16_383 + "ab", True),
    ("界" * 32_767, False),
    ("界" * 32_768, True),
    ("a1" * 16_383 + "a", False),
    ("a1" * 16_384, True),
], ids=[
    "astral-over", "astral-exact", "astral-plus-one", "bmp-exact", "bmp-plus-one",
    "ascii-exact", "ascii-plus-one",
])
def test_text_limit_in_utf16_code_units(value, over_limit):
    model = OutputModel(
        OutputSheet("集計結果", (TEXT,), ((replace(TEXT, value=value),),)),
        OutputSheet("実行概要", (TEXT,), ()),
        (),
    )
    diagnostics = validate_output_model(model, ACTIVE)
    if over_limit:
        issue, = diagnostics.errors
        assert (issue.sheet, issue.coordinate, issue.code) == (
            "集計結果", "A2", "output_text_length")
    else:
        assert not diagnostics.errors


def test_text_character_limit_and_diagnostic_detail_limit():
    exact = replace(TEXT, value="界" * 32_767)
    oversized = replace(exact, value=exact.value + "界")
    malformed = OutputCell(CellKind.BOOLEAN, "True")
    summary = OutputSheet("実行概要", (TEXT,), ((exact,),) + ((oversized,),) * 1_005 + ((malformed,),))
    model = OutputModel(OutputSheet("集計結果", (TEXT,), ()), summary, ())
    diagnostics = validate_output_model(model, ACTIVE)
    assert diagnostics.total_errors == 1_006
    assert len(diagnostics.errors) == 1_000
    assert (diagnostics.errors[0].coordinate, diagnostics.errors[-1].coordinate) == ("A3", "A1002")
    issue, = validate_output_model(replace(model, summary=replace(summary, rows=((malformed,),))),
                                   ACTIVE).errors
    assert issue.code == "output_cell_type"


def test_real_pipeline_cancellation_during_output_validation(monkeypatch):
    from csv_automation import output_validation

    controller = sample_controller()
    request = controller.begin_validation()
    original = output_validation._cell_error

    def cancel_after_first_cell(cell):
        assert controller.request_cancel()
        monkeypatch.setattr(output_validation, "_cell_error", original)
        return original(cell)

    monkeypatch.setattr(output_validation, "_cell_error", cancel_after_first_cell)
    pipeline = StreamingValidationPipeline(output_validator_factory=ExcelOutputValidator.from_evidence)
    with pytest.raises(ReadCancelled):
        pipeline.run_aggregation(request)
    assert controller.finish_validation(request)
    assert controller.validation_evidence is controller.validation_handoff is None
    assert controller.view.result is None and not controller.view.can_save
