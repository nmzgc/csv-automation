"""製品ブックの固定期待値と保存準備の再検証。"""

from dataclasses import replace
from decimal import Decimal
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from et_xmlfile import incremental_tree, xmlfile
from openpyxl import load_workbook
from openpyxl.worksheet import _writer as worksheet_writer

from csv_automation import product_excel
from csv_automation.contracts import Metric, MetricKind, Period
from csv_automation.output_model import NumericTextReason, ValidatedOutput, build_output_model
from csv_automation.product_excel import ProductExcelWriter
from csv_automation.validation_pipeline import StreamingValidationPipeline
from test_output_model import ACTIVE, STAMP, run, sample_model
from test_spec_aggregation_acceptance import STORE, ab, run_aggregation
from test_validation import confirm, fixture, setup
from tools.p2_fixtures import ab_conditions


def prepare(tmp_path, result, output):
    target = tmp_path / "report.xlsx"
    prepared = ProductExcelWriter(output).prepare(result, target, ACTIVE)
    assert not target.exists()
    try:
        temporary, = tmp_path.glob(".csv-automation-*.tmp")
        with temporary.open("rb") as stream:
            return load_workbook(stream), prepared.numeric_text_notices
    finally:
        prepared.discard()
        assert list(tmp_path.iterdir()) == []


def assert_sheet(sheet, expected, formats=None):
    assert (sheet.max_row, sheet.max_column) == (len(expected), len(expected[0]))
    for row_index, (row, values) in enumerate(zip(sheet.rows, expected, strict=True)):
        for col_index, (cell, value) in enumerate(zip(row, values, strict=True)):
            kind, fmt = {str: ("s", "@"), int: ("n", "General"), float: ("n", "General"),
                         bool: ("b", "General"), type(None): ("n", "General")}[type(value)]
            if formats and row_index and kind == "n" and value is not None:
                fmt = formats.get(col_index, fmt)
            assert (cell.value, cell.data_type, cell.number_format) == (value, kind, fmt)


def ab_summary():
    yield "項目", "値"
    yield "実行日時", "2026-11-22T00:00:00+00:00"
    yield "アプリバージョン", "0.1.0"
    yield "設定バージョン", 1
    yield "総行数", 6
    yield "グループ数", 2
    yield "平均の小数桁数（ROUND_HALF_UP）", 2
    common = ("注文日", "注文番号", "商品コード", "商品名", "数量", "単価", "売上金額", "店舗")
    for i, (name, kind) in enumerate(zip(
        common, ("date", "text", "text", "text", "number", "number", "number", "text"),
        strict=True,
    ), 1):
        yield f"共通列 {i} 名前", name
        yield f"共通列 {i} 型", kind
        yield f"共通列 {i} 空欄", "許可" if i == 7 else "不許可"
    yield "グループ列 1", "店舗"
    for i, (name, kind) in enumerate(
        (("行数", "row_count"), ("有効値数", "valid_count"), ("合計", "sum"),
         ("平均", "average"), ("最小", "min"), ("最大", "max")), 1
    ):
        yield f"指標 {i} 出力列", name
        yield f"指標 {i} 種類", kind
        if i > 1:
            yield f"指標 {i} 対象列", "売上金額"
        yield f"指標 {i} 欠損件数", int(i > 1)
    b_headers = ("店舗", "受注日", "注文ID", "品番", "品名", "個数", "単価円", "金額円")
    for i, filename, encoding, source, matched, date_index, date_format in (
        (1, "a.csv", "utf-8-sig", common, common, 1, "YYYY-MM-DD"),
        (2, "b.csv", "cp932", b_headers, common[-1:] + common[:-1], 2, "YYYY/MM/DD"),
    ):
        prefix = f"入力 {i}"
        yield f"{prefix} ファイル名", filename
        yield f"{prefix} 文字コード", encoding
        yield f"{prefix} 件数", 3
        for j, (name, match) in enumerate(zip(source, matched, strict=True), 1):
            yield f"{prefix} 対応 元列 {j} 名前", name
            yield f"{prefix} 対応 元列 {j} 共通列", match
            if j == date_index:
                yield f"{prefix} 対応 元列 {j} 日付形式", date_format
        for j in range(1, 9):
            yield f"{prefix} 共通列 {j} 欠損件数", int(i == 2 and j == 7)


def test_spec_12_2_workbook(ab, tmp_path):
    conditions = replace(ab_conditions(), groups=("店舗",), metrics=STORE)
    from csv_automation.output_validation import ExcelOutputValidator
    from csv_automation.output_model import OutputContext

    def validator(evidence):
        return ExcelOutputValidator(OutputContext(evidence.request.confirmation, evidence.files, STAMP))

    controller, _ = run_aggregation(
        conditions, ab, StreamingValidationPipeline(output_validator_factory=validator),
    )
    output = controller.validated_output
    assert output is not None
    workbook, notices = prepare(tmp_path, controller.view.result, output)
    assert workbook.sheetnames == ["集計結果", "実行概要"]
    result, summary = workbook.worksheets
    assert_sheet(result, (
        ("店舗", "行数", "有効値数", "合計", "平均", "最小", "最大"),
        ("東", 4, 3, 200, 66.67, -100, 200),
        ("西", 2, 2, 750, 375, 0, 750),
    ), {4: "0.00"})
    assert_sheet(summary, tuple(ab_summary()))
    assert result.freeze_panes == "A2" and result.auto_filter.ref == "A1:G3"
    assert summary.freeze_panes is None and summary.auto_filter.ref is None
    assert [dim.width for dim in result.column_dimensions.values()] == [18] * 7
    assert [dim.width for dim in summary.column_dimensions.values()] == [40, 60]
    assert len(result.tables) == 0 and not notices


@pytest.mark.parametrize(("places", "avg", "fmt"), [
    (0, -1, "0"), (2, -1.01, "0.00"), (6, -1.005, "0.000000"),
])
def test_text_dates_and_average_formats(tmp_path, places, avg, fmt):
    rows = [
        ("=1+1", "-1.005", "0001-01-01", ""), ("+2", "0.000001", "9999-12-31", ""),
        ("-3", "0", "9999-12-31", ""), ("@abc", "", "9999-12-31", ""),
        ("0001", "999999999999999", "9999-12-31", ""), ("(空欄)", "0", "", ""),
        ("", "", "", ""), ("#N/A", "0", "9999-12-31", ""),
        ("quoted\r\nline", "0", "9999-12-31", ""),
    ]
    controller = setup(fixture("a", rows), nullable=True)
    controller.set_conditions(replace(
        controller.view.conditions, groups=("品名", "日"),
        metrics=(Metric(MetricKind.SUM, "Total", "額"),
                 Metric(MetricKind.AVERAGE, "total", "額")),
        average_places=places, period=Period.YEAR, period_column="日",
    ))
    confirm(controller)
    outcome, context = run(controller)
    workbook, _ = prepare(tmp_path, outcome.consumed.value, outcome.evidence.output)
    result = workbook["集計結果"]
    assert result.auto_filter.ref == "A1:H10"
    assert [cell.value for cell in result[1]] == [
        "品名", "日", "年", "Total", "total", "品名__欠損", "日__欠損", "年__欠損",
    ]
    values = {row[0].value: row for row in result.iter_rows(min_row=2, max_row=9)}
    for key in ("=1+1", "+2", "-3", "@abc", "0001", "#N/A", "quoted\r\nline"):
        assert (values[key][0].data_type, values[key][0].number_format) == ("s", "@")
    assert [(c.value, c.data_type) for c in values["=1+1"][1:4]] == [
        ("0001-01-01", "s"), ("0001", "s"), (-1.005, "n"),
    ]
    assert [(c.value, c.data_type) for c in values["+2"][1:4]] == [
        ("9999-12-31", "s"), ("9999", "s"), (0.000001, "n"),
    ]
    assert (values["=1+1"][4].value, values["=1+1"][4].number_format) == (avg, fmt)
    assert [c.value for c in values["@abc"][3:5]] == [None, None]
    assert [c.value for c in values["(空欄)"][-3:]] == [False, True, True]
    assert [c.value for c in result[10]] == ["(空欄)", "(空欄)", "(空欄)", None, None,
                                            True, True, True]


def test_excel_text_roundtrip_with_windows_xml_newlines(tmp_path, monkeypatch):
    # Exercise et_xmlfile's text-mode filename writer with Windows LF translation.
    monkeypatch.setattr(incremental_tree, "open", partial(open, newline="\r\n"), raising=False)
    monkeypatch.setattr(worksheet_writer, "xmlfile", xmlfile)
    monkeypatch.setattr(product_excel, "LXML", False)
    monkeypatch.setattr(product_excel, "os", SimpleNamespace(linesep="\r\n"))
    _, result, context = sample_model()
    first, second = result.rows
    value = "CR\rLF\nCRLF\r\n"
    result = replace(result, rows=((value, *first[1:]), second))
    output = ValidatedOutput(context, build_output_model(result, context, ACTIVE))

    workbook, _ = prepare(tmp_path, result, output)
    cell = workbook["集計結果"]["A2"]
    assert (cell.value, cell.data_type, cell.number_format) == (value, "s", "@")


@pytest.mark.parametrize(("number", "value", "kind"), [
    ("-0", 0, "n"), ("-0.000001", -0.000001, "n"),
    ("0.000000999999", "0.000000999999", "s"),
    ("999999999999999", 999999999999999, "n"), ("-999999999999999", -999999999999999, "n"),
    ("1000000000000000", "1000000000000000", "s"),
    ("1234567890.12345", 1234567890.12345, "n"),
    ("1234567890.123456", "1234567890.123456", "s"),
    ("499999999999999999999.500000", "499999999999999999999.500000", "s"),
])
def test_numeric_boundaries(tmp_path, number, value, kind):
    _, result, context = sample_model()
    first, second = result.rows
    result = replace(result, rows=(first[:3] + (Decimal(number),) + first[4:], second))
    output = ValidatedOutput(context, build_output_model(result, context, ACTIVE))
    workbook, notices = prepare(tmp_path, result, output)
    cell = workbook["集計結果"]["D2"]
    assert (cell.value, cell.data_type, cell.number_format) == (
        value, kind, "@" if kind == "s" else "General")
    assert any(n.column == "合計" for n in notices) == (kind == "s")


def corrupt_xml(stream, sheet_no, address, replacement):
    stream.seek(0)
    original = BytesIO(stream.read())
    stream.seek(0)
    stream.truncate()
    xml_path = f"xl/worksheets/sheet{sheet_no}.xml"
    with ZipFile(original) as source, ZipFile(stream, "w") as target:
        for entry in source.infolist():
            data = source.read(entry)
            if entry.filename == xml_path:
                root = ET.fromstring(data)
                cell = root.find(f".//{product_excel._NS}c[@r='{address}']")
                payload, = cell.iterfind(f".//{product_excel._NS}{replacement[0]}")
                payload.text = replacement[1]
                data = ET.tostring(root)
            target.writestr(entry, data)


def test_literal_xstring_sequences_roundtrip(tmp_path):
    values = {
        "_x0041_": "_x005F_x0041_",
        "_x005F_": "_x005F_x005F_",
        "A_x0042_B": "A_x005F_x0042_B",
        "_x004a_x004B_": "_x005F_x004a_x005F_x004B_",
        "A" * 32760 + "_x0041_": "A" * 32760 + "_x005F_x0041_",
    }
    snapshot = fixture("a", [(value, "1", "2024-01-01", "") for value in values])
    snapshot = replace(snapshot, path=snapshot.path.with_name("_x0043_.csv"))
    controller = setup(snapshot)
    controller.set_conditions(replace(
        controller.view.conditions, groups=("品名",),
        metrics=(Metric(MetricKind.ROW_COUNT, "件数_x0044_"),),
    ))
    confirm(controller)
    outcome, context = run(controller)
    prepared = ProductExcelWriter(outcome.evidence.output).prepare(
        outcome.consumed.value, tmp_path / "report.xlsx", ACTIVE,
    )
    try:
        temporary, = tmp_path.glob(".csv-automation-*.tmp")
        with ZipFile(temporary) as archive:
            for sheet_no, expected in (
                (1, {*values.values(), "件数_x005F_x0044_"}),
                (2, {"_x005F_x0043_.csv", "件数_x005F_x0044_"}),
            ):
                root = ET.fromstring(archive.read(f"xl/worksheets/sheet{sheet_no}.xml"))
                assert expected <= {node.text for node in root.iter(product_excel._NS + "t")}
        with temporary.open("rb") as stream:
            workbook = load_workbook(stream, read_only=True)
            try:
                decode = product_excel._decode_xstring
                result, summary = workbook.worksheets
                assert decode(result["B1"].value) == "件数_x0044_"
                assert {decode(row[0]) for row in result.values if row[0] != "品名"} == values.keys()
                info = dict(summary.values)
                assert decode(info["入力 1 ファイル名"]) == "_x0043_.csv"
                assert decode(info["指標 1 出力列"]) == "件数_x0044_"
            finally:
                workbook.close()
    finally:
        prepared.discard()


def test_unescaped_xstring_tampering_fails_both_checks():
    model, _, _ = sample_model()
    sheet = model.result
    first = sheet.rows[0]
    model = replace(model, result=replace(
        sheet, rows=((replace(first[0], value="_x0041_"), *first[1:]), *sheet.rows[1:]),
    ))
    stream = BytesIO()
    product_excel._write(stream, model, ACTIVE)
    corrupt_xml(stream, 1, "A2", ("t", "_x0041_"))
    with pytest.raises(ValueError, match="集計結果!A2 XMLセル値"):
        product_excel._verify(stream, model, ACTIVE)
    with pytest.raises(ValueError, match="集計結果!A2 再読込したセル値"):
        product_excel._verify_reload(stream, model, ACTIVE, {s.name: set() for s in model.sheets})


@pytest.mark.parametrize("failure", [None, "numeric", "summary", "revalidation"])
def test_xml_roundtrip_retry_and_cleanup(tmp_path, monkeypatch, failure):
    initial, result, context = sample_model()
    output = ValidatedOutput(context, initial)
    write = product_excel._write
    build = product_excel.build_output_model
    attempts = []
    context_calls = []

    def build_model(result, actual_context, cancel, **kwargs):
        context_calls.append(actual_context)
        model = build(result, actual_context, cancel, **kwargs)
        if failure == "revalidation" and kwargs:
            summary = model.summary
            last = summary.rows[-1]
            model = replace(model, summary=replace(
                summary, rows=summary.rows[:-1] + ((last[0], replace(last[1], value="bad\x01")),),
            ))
        return model

    def write_corrupted(stream, model, cancel):
        attempts.append(model)
        write(stream, model, cancel)
        if len(attempts) == 1:
            corrupt_xml(stream, 1, "E3", ("v", "0.01"))
            corrupt_xml(stream, 2, "B5", ("v", "3"))
        elif failure == "numeric":
            corrupt_xml(stream, 1, "D3", ("v", "0.000002"))
        elif failure == "summary":
            corrupt_xml(stream, 2, "B2", ("t", "別の日時"))

    monkeypatch.setattr(product_excel, "_write", write_corrupted)
    monkeypatch.setattr(product_excel, "build_output_model", build_model)
    if failure:
        match = {"numeric": "集計結果!D3 十進値の再検証", "summary": "実行概要!B2 XML",
                 "revalidation": "実行概要!B.*Excelのセルに書けない"}[failure]
        with pytest.raises(ValueError, match=match):
            ProductExcelWriter(output).prepare(result, tmp_path / "failed.xlsx", ACTIVE)
        assert list(tmp_path.iterdir()) == []
        assert len(attempts) == (1 if failure == "revalidation" else 2)
    else:
        workbook, notices = prepare(tmp_path, result, output)
        assert len(attempts) == 2
        assert notices[:2] == initial.numeric_text_notices
        assert [(n.sheet, n.column, n.count, n.reason) for n in notices[2:]] == [
            ("集計結果", "平均", 1, NumericTextReason.SAVE_ROUNDTRIP),
            ("実行概要", "総行数", 1, NumericTextReason.SAVE_ROUNDTRIP),
        ]
        assert (workbook["集計結果"]["E3"].value, workbook["集計結果"]["E3"].data_type) == (
            "0.00", "s")
        summary = workbook["実行概要"]
        assert (summary["B5"].value, summary["B5"].data_type) == ("2", "s")
        assert tuple(summary.values)[-6:] == (
            ("数値の文字列化 3 列", "平均"), ("数値の文字列化 3 件数", 1),
            ("数値の文字列化 3 理由", "保存時の往復検証で十進値が不一致"),
            ("数値の文字列化 4 列", "実行概要 値（総行数）"),
            ("数値の文字列化 4 件数", 1),
            ("数値の文字列化 4 理由", "保存時の往復検証で十進値が不一致"),
        )
    assert len(context_calls) == 2 and all(c is context for c in context_calls)


def test_summary_only_fallback_creates_notice_and_preserves_empty_text(tmp_path, monkeypatch):
    _, result, context = sample_model()
    first, second = result.rows
    result = replace(result, rows=(("",) + first[1:3] + (Decimal(1), Decimal("1.00")), second))
    write = product_excel._write
    attempts = 0

    def write_corrupted(stream, model, cancel):
        nonlocal attempts
        attempts += 1
        write(stream, model, cancel)
        if attempts == 1:
            corrupt_xml(stream, 2, "B5", ("v", "3"))

    monkeypatch.setattr(product_excel, "_write", write_corrupted)
    output = ValidatedOutput(context, build_output_model(result, context, ACTIVE))
    workbook, (notice,) = prepare(tmp_path, result, output)
    assert attempts == 2
    cell = workbook["集計結果"]["A2"]
    assert (cell.value, cell.data_type, cell.number_format) == ("", "s", "@")
    assert (notice.sheet, notice.column, notice.count, notice.reason) == (
        "実行概要", "総行数", 1, NumericTextReason.SAVE_ROUNDTRIP)
    assert tuple(workbook["実行概要"].values)[-4:] == (
        ("数値の文字列化", "文字列セルはExcelの数値計算の対象になりません"),
        ("数値の文字列化 1 列", "実行概要 値（総行数）"),
        ("数値の文字列化 1 件数", 1),
        ("数値の文字列化 1 理由", "保存時の往復検証で十進値が不一致"),
    )
