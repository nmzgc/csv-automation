"""検証済みの製品Excelを確定前の一時ファイルに準備する。"""

from copy import copy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import re
from shutil import copyfileobj
from tempfile import TemporaryFile
from typing import BinaryIO, Callable
from xml.etree import ElementTree
from zipfile import ZIP64_LIMIT, ZipFile

from openpyxl import LXML, Workbook, load_workbook
from openpyxl.cell.rich_text import CellRichText
from openpyxl.utils import get_column_letter

from .contracts import AggregateResult
from .excel_text import MAX_CELL_TEXT
from .output_model import (
    CellKind, NumericTextNotice, OutputCell, OutputModel, OutputSheet, ValidatedOutput,
    build_output_model,
)
from .output_validation import validate_output_model
from .ports import CancelToken, PreparedSave, SaveOutcome
from .saving import SaveTargetError, check_cancel, prepare_save

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XSTRING_SUFFIX = r"x[0-9A-Fa-f]{4}_"
_XSTRING_LITERAL = re.compile(rf"_(?={_XSTRING_SUFFIX})")
_XSTRING_ESCAPES = re.compile(rf"(?:_{_XSTRING_SUFFIX})+")
Coordinate = tuple[int, int]


def _decode_xstring(value: str) -> str:
    # Decode each run once, including any UTF-16 surrogate pairs in the run.
    def decode_run(match: re.Match[str]) -> str:
        run = match[0]
        units = b"".join(
            bytes.fromhex(run[start + 2:start + 6]) for start in range(0, len(run), 7)
        )
        return units.decode("utf-16-be", errors="surrogatepass")

    return _XSTRING_ESCAPES.sub(decode_run, value)


@dataclass(frozen=True, slots=True)
class PreparedProductExcel:
    _save: PreparedSave
    numeric_text_notices: tuple[NumericTextNotice, ...]

    def commit(self) -> SaveOutcome:
        return self._save.commit()

    def discard(self) -> None:
        self._save.discard()


def _filter_range(sheet: OutputSheet) -> str | None:
    if sheet.filter_table:
        return f"A1:{get_column_letter(sheet.column_count)}{sheet.row_count}"
    return None


def _save_with_literal_cr(workbook: Workbook, stream: BinaryIO, cancel: CancelToken) -> None:
    # 標準のXMLバックエンドは生のCRを書き、再読込でLFへ正規化される。
    # XML文字参照で保存し、元のセル値をそのまま再読込できるようにする。
    # et_xmlfile opens openpyxl's worksheet path in text mode and expands LF on Windows.
    translated_newlines = not LXML and os.linesep == "\r\n"
    with TemporaryFile(dir=Path(stream.name).parent) as raw:
        workbook.save(raw)
        with ZipFile(raw) as source, ZipFile(stream, "w") as target:
            for entry in source.infolist():
                check_cancel(cancel)
                worksheet = (entry.filename.startswith("xl/worksheets/")
                             and entry.filename.endswith(".xml"))
                maximum_size = entry.file_size * (len(b"&#13;") if worksheet else 1)
                with source.open(entry) as reader, target.open(
                    copy(entry), "w", force_zip64=maximum_size > ZIP64_LIMIT
                ) as writer:
                    if worksheet:
                        pending_cr = b""
                        while chunk := reader.read(64 * 1024):
                            check_cancel(cancel)
                            if translated_newlines:
                                chunk = pending_cr + chunk
                                # A translated CRLF can straddle two reads.
                                pending_cr = chunk[-1:] if chunk.endswith(b"\r") else b""
                                if pending_cr:
                                    chunk = chunk[:-1]
                                chunk = chunk.replace(b"\r\n", b"\n")
                            writer.write(chunk.replace(b"\r", b"&#13;"))
                        if pending_cr:
                            writer.write(b"&#13;")
                    else:
                        copyfileobj(reader, writer)


def _write(stream: BinaryIO, model: OutputModel, cancel: CancelToken) -> None:
    stream.seek(0)
    stream.truncate()
    workbook = Workbook()
    workbook.remove(workbook.active)
    has_cr = False
    try:
        for output in model.sheets:
            sheet = workbook.create_sheet(output.name)
            if output.freeze_first_row:
                sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = _filter_range(output)
            for column, width in enumerate(output.column_widths, 1):
                sheet.column_dimensions[get_column_letter(column)].width = width
            for row, cells in enumerate(output.iter_rows(), 1):
                check_cancel(cancel)
                for column, expected in enumerate(cells, 1):
                    if column % 256 == 0:
                        check_cancel(cancel)
                    value = expected.value
                    if expected.kind is CellKind.TEXT:
                        has_cr |= "\r" in value
                        value = _XSTRING_LITERAL.sub("_x005F_", value)
                        if not value or len(value) > MAX_CELL_TEXT:
                            # Preserve empty payloads and avoid truncating expanded text.
                            value = CellRichText([value])
                    cell = sheet.cell(row, column, value)
                    cell.number_format = expected.number_format
                    if expected.kind is CellKind.TEXT:
                        cell.data_type = "s"
        check_cancel(cancel)
        if has_cr:
            _save_with_literal_cr(workbook, stream, cancel)
        else:
            workbook.save(stream)
    finally:
        workbook.close()


def _decimal_matches(value: object, expected: OutputCell) -> bool:
    try:
        return Decimal(str(value)) == expected.original_number
    except InvalidOperation:
        return False


def _mismatch(sheet: OutputSheet, address: str, source: str) -> ValueError:
    return ValueError(f"{sheet.name}!{address} {source}が出力モデルと一致しません")


def _verify_xml_row(element: ElementTree.Element, row: int, cells: tuple[OutputCell, ...],
                    sheet: OutputSheet, cancel: CancelToken) -> set[Coordinate]:
    mismatches = set()
    actual = {}
    for cell in element:
        address = cell.get("r")
        if cell.tag != _NS + "c" or address in actual or cell.find(_NS + "f") is not None:
            raise _mismatch(sheet, str(address), "XMLセル構造")
        actual[address] = cell
    for column, expected in enumerate(cells, 1):
        if column % 256 == 0:
            check_cancel(cancel)
        address = f"{get_column_letter(column)}{row}"
        cell = actual.pop(address, None)
        kind = cell.get("t", "n") if cell is not None else None
        children = [child.tag for child in cell] if cell is not None else []
        if expected.kind is CellKind.NUMBER:
            if (kind != "n" or children != [_NS + "v"]
                    or not _decimal_matches(cell.findtext(_NS + "v"), expected)):
                mismatches.add((row, column))
            continue
        if expected.kind is CellKind.TEXT:
            valid = (kind == "inlineStr" and children == [_NS + "is"]
                     and _decode_xstring("".join(node.text or "" for node in cell.iter(_NS + "t")))
                     == expected.value)
        elif expected.kind is CellKind.BOOLEAN:
            valid = (kind == "b" and children == [_NS + "v"]
                     and cell.findtext(_NS + "v") == str(int(expected.value)))
        else:
            valid = cell is None or kind == "n" and not children
        if not valid:
            raise _mismatch(sheet, address, "XMLセル値または型")
    if actual:
        raise _mismatch(sheet, str(next(iter(actual))), "XML列範囲")
    return mismatches


def _verify_xml(xml: BinaryIO, sheet: OutputSheet, cancel: CancelToken) -> set[Coordinate]:
    rows = iter(sheet.iter_rows())
    row = 0
    mismatches = set()
    widths = []
    panes = []
    filters = []
    sheet_data = None
    for event, element in ElementTree.iterparse(xml, events=("start", "end")):
        if event == "start":
            if element.tag == _NS + "sheetData":
                sheet_data = element
            continue
        if element.tag == _NS + "row":
            check_cancel(cancel)
            row += 1
            expected = next(rows, None)
            if expected is None or element.get("r") != str(row):
                raise _mismatch(sheet, f"A{row}", "XML行範囲")
            mismatches.update(_verify_xml_row(element, row, expected, sheet, cancel))
            sheet_data.remove(element)
        elif element.tag == _NS + "col":
            widths.append((element.get("min"), element.get("max"), element.get("width")))
        elif element.tag == _NS + "pane":
            panes.append((element.get("topLeftCell"), element.get("state"),
                          element.get("ySplit"), element.get("xSplit")))
        elif element.tag == _NS + "autoFilter":
            if len(element):
                raise _mismatch(sheet, "A1", "XMLフィルター条件")
            filters.append(element.get("ref"))
        elif element.tag in (_NS + "f", _NS + "hyperlink", _NS + "tablePart"):
            raise _mismatch(sheet, "A1", "XMLシート構成")
    if row != sheet.row_count:
        raise _mismatch(sheet, f"A{row + 1}", "XML行範囲")
    expected_widths = [(str(i), str(i), str(width))
                       for i, width in enumerate(sheet.column_widths, 1)]
    expected_panes = [("A2", "frozen", "1", None)] if sheet.freeze_first_row else []
    filter_range = _filter_range(sheet)
    if (widths != expected_widths or panes != expected_panes
            or filters != ([filter_range] if filter_range else [])):
        raise _mismatch(sheet, "A1", "XML列幅・見出し固定・フィルター")
    return mismatches


def _verify_reload(stream: BinaryIO, model: OutputModel, cancel: CancelToken,
                   mismatches: dict[str, set[Coordinate]]) -> None:
    stream.seek(0)
    workbook = load_workbook(stream, read_only=True, keep_links=False, data_only=False)
    try:
        if workbook.sheetnames != [sheet.name for sheet in model.sheets]:
            raise ValueError("シート構成が出力モデルと一致しません")
        for output in model.sheets:
            sheet = workbook[output.name]
            if (sheet.max_row, sheet.max_column) != (output.row_count, output.column_count):
                raise _mismatch(output, "A1", "再読込した行列数")
            for row, (actual, expected) in enumerate(
                zip(sheet.iter_rows(), output.iter_rows(), strict=True), 1
            ):
                check_cancel(cancel)
                for column, (cell, wanted) in enumerate(zip(actual, expected, strict=True), 1):
                    if column % 256 == 0:
                        check_cancel(cancel)
                    address = f"{get_column_letter(column)}{row}"
                    if cell.number_format != wanted.number_format and not (
                        wanted.kind is CellKind.BLANK and cell.number_format is None
                        and wanted.number_format == "General"
                    ):
                        raise _mismatch(output, address, "再読込した書式")
                    if wanted.kind is CellKind.NUMBER:
                        if cell.data_type != "n" or not _decimal_matches(cell.value, wanted):
                            mismatches[output.name].add((row, column))
                        continue
                    data_type = {CellKind.TEXT: "s", CellKind.BOOLEAN: "b", CellKind.BLANK: "n"}
                    value = cell.value
                    if wanted.kind is CellKind.TEXT and isinstance(value, str):
                        # openpyxl returns inline strings with their escapes intact.
                        value = _decode_xstring(value)
                    if (cell.data_type != data_type[wanted.kind]
                            or type(value) is not type(wanted.value)
                            or value != wanted.value):
                        raise _mismatch(output, address, "再読込したセル値または型")
    finally:
        workbook.close()


def _verify(stream: BinaryIO, model: OutputModel,
            cancel: CancelToken) -> dict[str, set[Coordinate]]:
    mismatches = {}
    with ZipFile(stream) as archive:
        if any(name.startswith("xl/externalLinks/") or name.endswith("vbaProject.bin")
               for name in archive.namelist()):
            raise ValueError("外部リンクまたはマクロが含まれています")
        for index, sheet in enumerate(model.sheets, 1):
            with archive.open(f"xl/worksheets/sheet{index}.xml") as xml:
                mismatches[sheet.name] = _verify_xml(xml, sheet, cancel)
    _verify_reload(stream, model, cancel, mismatches)
    return mismatches


class ProductExcelWriter:
    """検証済みモデルと一致する集計結果から一時ブックを作成する。"""

    def __init__(self, output: ValidatedOutput) -> None:
        self._output = output

    def prepare(self, result: AggregateResult, target: Path,
                cancel: CancelToken, *,
                register_temporary: Callable[[Path], None] | None = None) -> PreparedProductExcel:
        if target.suffix.lower() != ".xlsx":
            raise SaveTargetError("保存先の拡張子には.xlsxを指定してください")
        context = self._output.context
        request = context.confirmation.request
        if result.generation != request.generation:
            raise ValueError("集計結果と出力コンテキストの世代が一致しません")
        notices = ()

        def write_and_verify(stream: BinaryIO) -> None:
            nonlocal notices
            result.validate_for(request.conditions)
            model = build_output_model(result, context, cancel)
            if model != self._output.model:
                raise ValueError("保存時の出力モデルが検証済みモデルと一致しません")
            for attempt in range(2):
                diagnostics = validate_output_model(model, cancel)
                if diagnostics.total_errors:
                    raise ValueError(diagnostics.errors[0].message)
                _write(stream, model, cancel)
                mismatches = _verify(stream, model, cancel)
                if not any(mismatches.values()):
                    notices = model.numeric_text_notices
                    return
                if attempt:
                    name = next(name for name, cells in mismatches.items() if cells)
                    row, column = min(mismatches[name])
                    address = f"{name}!{get_column_letter(column)}{row}"
                    raise ValueError(f"{address} 十進値の再検証に失敗しました")
                model = build_output_model(
                    result, context, cancel,
                    roundtrip_text=frozenset(mismatches[model.result.name]),
                    summary_roundtrip_text=frozenset(mismatches[model.summary.name]),
                )

        prepared = prepare_save(target, request.inputs, cancel, write_and_verify,
                                register_temporary=register_temporary)
        return PreparedProductExcel(prepared, notices)
