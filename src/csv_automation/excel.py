"""P2の早期保存検証用ExcelWriter。固定名の1シートを出力する。"""

from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import chain
from pathlib import Path
from typing import BinaryIO
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.cell import coordinate_to_tuple

from .contracts import AggregateResult, InputSnapshot
from .excel_numbers import decimal_text as _decimal_text, numeric_candidate as _numeric_candidate
from .excel_text import exceeds_cell_text_limit
from .ports import CancelToken, PreparedSave, SaveOutcome
from .saving import check_cancel, prepare_save

_SHEET = "集計結果"
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XML_SHEET = "xl/worksheets/sheet1.xml"


@dataclass(frozen=True, slots=True)
class NumericTextNotice:
    column: str
    count: int
    reason: str


@dataclass(frozen=True, slots=True)
class VerifiedExcelSave:
    _save: PreparedSave
    numeric_text_notices: tuple[NumericTextNotice, ...]

    def commit(self) -> SaveOutcome:
        return self._save.commit()

    def discard(self) -> None:
        self._save.discard()


def _check_text(value: str) -> None:
    if exceeds_cell_text_limit(value) or any(
        not (char in "\t\n\r" or 0x20 <= ord(char) <= 0xD7FF
             or 0xE000 <= ord(char) <= 0xFFFD or ord(char) >= 0x10000)
        for char in value
    ):
        raise ValueError("Excelの文字列長または使用可能な文字の制限に違反しています")


def _write(
    stream: BinaryIO, result: AggregateResult, forced_text: set[tuple[int, int]],
    cancel: CancelToken,
) -> tuple[dict[tuple[int, int], Decimal], Counter[tuple[int, str]]]:
    stream.seek(0)
    stream.truncate()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = _SHEET
    numbers = {}
    notices = Counter()
    try:
        for row_index, row in enumerate(chain((result.headers,), result.rows), 1):
            check_cancel(cancel)
            for column, original in enumerate(row, 1):
                value = original
                if type(value) in (int, Decimal):
                    decimal_value = Decimal(value)
                    position = (row_index, column)
                    candidate = _numeric_candidate(decimal_value)
                    if position in forced_text:
                        value = _decimal_text(decimal_value)
                        notices[column, "保存時の往復検証で十進値が不一致"] += 1
                    elif candidate is None:
                        value = _decimal_text(decimal_value)
                        notices[column, "数値セルの範囲または精度の条件外"] += 1
                    else:
                        value = candidate
                        numbers[position] = decimal_value
                elif isinstance(value, date):
                    value = value.isoformat()

                if isinstance(value, str):
                    _check_text(value)
                cell = sheet.cell(row_index, column, value)
                if isinstance(value, str):
                    cell.data_type = "s"
        workbook.save(stream)
    finally:
        workbook.close()
    return numbers, notices


def _decimal_matches(value: object, expected: Decimal) -> bool:
    if value is None:
        return False
    try:
        return Decimal(str(value)) == expected
    except InvalidOperation:
        return False


def _verify(
    stream: BinaryIO, result: AggregateResult, numbers: dict[tuple[int, int], Decimal],
    cancel: CancelToken,
) -> set[tuple[int, int]]:
    mismatches = set(numbers)
    with ZipFile(stream) as archive:
        if any(name.startswith("xl/externalLinks/") or name.endswith("vbaProject.bin")
               for name in archive.namelist()):
            raise ValueError("外部リンクまたはマクロが含まれています")
        with archive.open(_XML_SHEET) as xml:
            for _, element in ElementTree.iterparse(xml, events=("end",)):
                if element.tag == _NS + "c":
                    if element.find(_NS + "f") is not None:
                        raise ValueError("数式セルが含まれています")
                    position = coordinate_to_tuple(element.attrib["r"])
                    if position in numbers and element.get("t", "n") == "n":
                        if _decimal_matches(element.findtext(_NS + "v"), numbers[position]):
                            mismatches.discard(position)
                    element.clear()
                elif element.tag == _NS + "row":
                    check_cancel(cancel)
                    element.clear()

    stream.seek(0)
    workbook = load_workbook(stream, read_only=True, keep_links=False)
    try:
        if workbook.sheetnames != [_SHEET]:
            raise ValueError("シート構成が一致しません")
        sheet = workbook[_SHEET]
        if sheet.max_row != len(result.rows) + 1 or sheet.max_column != len(result.headers):
            raise ValueError("出力行列数が一致しません")
        for row_index, (cells, originals) in enumerate(
            zip(sheet.iter_rows(), chain((result.headers,), result.rows), strict=True), 1
        ):
            check_cancel(cancel)
            for column, (cell, original) in enumerate(zip(cells, originals, strict=True), 1):
                position = (row_index, column)
                if position in numbers:
                    if cell.data_type != "n" or not _decimal_matches(cell.value, numbers[position]):
                        mismatches.add(position)
                    continue
                expected = original
                if isinstance(original, date):
                    expected = original.isoformat()
                elif type(original) in (int, Decimal):
                    expected = _decimal_text(Decimal(original))
                if (cell.value != expected or type(cell.value) is not type(expected)
                        or isinstance(expected, str) and cell.data_type != "s"):
                    raise ValueError("再読込したセルの値または型が一致しません")
    finally:
        workbook.close()
    return mismatches


class OpenpyxlExcelWriter:
    def prepare(
        self, result: AggregateResult, target: Path, inputs: tuple[InputSnapshot, ...],
        cancel: CancelToken,
    ) -> VerifiedExcelSave:
        if target.suffix.lower() != ".xlsx":
            raise ValueError("保存先の拡張子には.xlsxを指定してください")

        notices: Counter[tuple[int, str]] = Counter()

        def write_and_verify(stream: BinaryIO) -> None:
            nonlocal notices
            numbers, notices = _write(stream, result, set(), cancel)
            mismatches = _verify(stream, result, numbers, cancel)
            if mismatches:
                numbers, notices = _write(stream, result, mismatches, cancel)
                if _verify(stream, result, numbers, cancel):
                    raise ValueError("十進値の再検証に失敗しました")

        prepared = prepare_save(target, inputs, cancel, write_and_verify)
        return VerifiedExcelSave(prepared, tuple(
            NumericTextNotice(result.headers[column - 1], count, reason)
            for (column, reason), count in notices.items()
        ))
