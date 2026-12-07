"""Excelを開かずに、製品の全出力セルを検証する。"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import re

from .contracts import AggregateResult, Conditions, Diagnostics, Issue
from .excel_numbers import decimal_text_length, numeric_candidate
from .excel_text import MAX_CELL_TEXT, exceeds_cell_text_limit
from .output_model import (
    RESULT_SHEET, SUMMARY_SHEET, CellKind, NumericTextReason, OutputCell, OutputContext,
    OutputModel, ValidatedOutput, auxiliary_header_names, build_output_model, check_output_cancel,
)
from .ports import CancelToken
from .result_schema import expected_result_headers
from .validation import ValidationEvidence

MAX_ROWS = 1_048_576
MAX_COLUMNS = 16_384
MAX_DETAILS = 1_000
_FORBIDDEN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _coordinate(row: int, column: int) -> str:
    letters = ""
    while column:
        column, digit = divmod(column - 1, 26)
        letters = chr(ord("A") + digit) + letters
    return f"{letters}{row}"


@dataclass(frozen=True, slots=True)
class OutputIssue(Issue):
    sheet: str = ""
    row: int = 1
    cell_column: int = 1

    @property
    def coordinate(self) -> str:
        return _coordinate(self.row, self.cell_column)


def _cell_error(cell: OutputCell) -> str | None:
    value = cell.value
    original = cell.original_number
    if original is not None:
        if type(original) is not Decimal or not original.is_finite():
            return "output_numeric_mismatch"
        candidate = numeric_candidate(original)
        if cell.kind is CellKind.NUMBER:
            if (type(value) is not float or candidate is None or value != candidate
                    or cell.text_reason is not None):
                return "output_numeric_mismatch"
            return None
        if cell.kind is not CellKind.TEXT:
            return "output_numeric_mismatch"
        reason = (NumericTextReason.CANDIDATE_LIMIT if candidate is None
                  else NumericTextReason.SAVE_ROUNDTRIP)
        if cell.text_reason is not reason:
            return "output_numeric_mismatch"
        if decimal_text_length(original) > MAX_CELL_TEXT:
            return "output_text_length"
    elif cell.text_reason is not None or cell.kind is CellKind.NUMBER:
        return "output_numeric_mismatch"

    if cell.kind is CellKind.TEXT:
        if type(value) is not str:
            return "output_cell_type"
        if exceeds_cell_text_limit(value):
            return "output_text_length"
        if _FORBIDDEN.search(value):
            return "output_forbidden_character"
        if original is not None and value != format(original, "f"):
            return "output_numeric_mismatch"
    elif cell.kind is CellKind.BOOLEAN:
        if type(value) is not bool:
            return "output_cell_type"
    elif cell.kind is not CellKind.BLANK or value is not None:
        return "output_cell_type"
    return None


_MESSAGES = {
    "output_sheet_name": "シート名が固定の出力名と一致しません",
    "output_row_limit": "シートの行数がExcelの上限を超えています",
    "output_column_limit": "シートの列数がExcelの上限を超えています",
    "output_row_width": "行の列数がヘッダーと一致しません",
    "output_header": "ヘッダーには空でない文字列が必要です",
    "output_duplicate_header": "出力列名が重複しています",
    "output_auxiliary_collision": "欠損キーの補助列名が出力列名と重複しています",
    "output_auxiliary_cell": "欠損キーの補助セルが不正です",
    "output_cell_type": "Excelのセル型と値が一致しません",
    "output_text_length": "文字列がExcelの上限（UTF-16コードユニット32,767個）を超えています",
    "output_forbidden_character": "Excelのセルに書けない文字が含まれています",
    "output_numeric_mismatch": "元の十進値と数値候補または文字列化が一致しません",
}


def _issue(code: str, sheet: str, row: int, column: int) -> OutputIssue:
    address = f"{sheet}!{_coordinate(row, column)}"
    return OutputIssue(
        code, f"{address} {_MESSAGES[code]}", "入力と集計条件を確認してください",
        column=address, sheet=sheet, row=row, cell_column=column,
    )


def validate_auxiliary_headers(conditions: Conditions) -> Diagnostics:
    """集計開始前に、生成予定の補助ヘッダーと出力列の衝突を確認する。"""
    headers = expected_result_headers(conditions)
    seen = set(headers)
    issues = []
    for column, name in enumerate(auxiliary_header_names(conditions), len(headers) + 1):
        if name in seen:
            issues.append(_issue("output_auxiliary_collision", RESULT_SHEET, 1, column))
        seen.add(name)
    return Diagnostics(tuple(issues), len(issues))


def validate_output_model(model: OutputModel, cancel: CancelToken) -> Diagnostics:
    """結果有効化前と保存直前に同じモデル検査を実行する。"""
    details = []
    total = 0

    def report(code: str, sheet: str, row: int, column: int) -> None:
        nonlocal total
        total += 1
        if len(details) < MAX_DETAILS:
            details.append(_issue(code, sheet, row, column))

    for sheet, expected in zip(model.sheets, (RESULT_SHEET, SUMMARY_SHEET), strict=True):
        check_output_cancel(cancel)
        if sheet.name != expected:
            report("output_sheet_name", expected, 1, 1)
        if sheet.row_count > MAX_ROWS:
            report("output_row_limit", expected, MAX_ROWS + 1, 1)
        column_limit_reported = False
        if not sheet.headers:
            report("output_header", expected, 1, 1)
        auxiliary = dict((column, key) for key, column in sheet.auxiliary_keys)
        seen_headers = set()
        for row_index, row in enumerate(sheet.iter_rows(), 1):
            check_output_cancel(cancel)
            if len(row) > MAX_COLUMNS and not column_limit_reported:
                report("output_column_limit", expected, row_index, MAX_COLUMNS + 1)
                column_limit_reported = True
            if len(row) != sheet.column_count:
                report("output_row_width", expected, row_index,
                       min(len(row), sheet.column_count) + 1)
            for column, cell in enumerate(row, 1):
                if column % 256 == 0:
                    check_output_cancel(cancel)
                error = _cell_error(cell)
                if row_index == 1 and error is None:
                    if cell.kind is not CellKind.TEXT or not cell.value.strip():
                        error = "output_header"
                    elif cell.value in seen_headers:
                        error = ("output_auxiliary_collision" if column in auxiliary
                                 else "output_duplicate_header")
                    seen_headers.add(cell.value)
                if row_index > 1 and column in auxiliary and error is None:
                    key = auxiliary[column]
                    if (cell.kind is not CellKind.BOOLEAN or not 1 <= key < column
                            or cell.value is True and row[key - 1].value != "(空欄)"):
                        error = "output_auxiliary_cell"
                if error is not None:
                    report(error, expected, row_index, column)

    check_output_cancel(cancel)
    return Diagnostics(tuple(details), total)


class ExcelOutputValidator:
    """既存OutputValidatorポート用の実行単位アダプター。"""

    def __init__(self, context: OutputContext) -> None:
        self._context = context

    @classmethod
    def from_evidence(cls, evidence: ValidationEvidence) -> "ExcelOutputValidator":
        return cls(OutputContext(
            evidence.request.confirmation, evidence.files, datetime.now().astimezone()))

    def validate(self, result: AggregateResult, cancel: CancelToken) -> Diagnostics:
        return self.validate_with_output(result, cancel)[0]

    def validate_with_output(
        self, result: AggregateResult, cancel: CancelToken,
    ) -> tuple[Diagnostics, ValidatedOutput | None]:
        model = build_output_model(result, self._context, cancel)
        diagnostics = validate_output_model(model, cancel)
        output = None if diagnostics.total_errors else ValidatedOutput(self._context, model)
        return diagnostics, output
