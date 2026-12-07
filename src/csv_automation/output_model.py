"""検証器と製品Excel writerが共有する、書き込み予定の2シート。"""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from itertools import chain
from typing import Iterator

from . import __version__
from .confirmation import ConfirmationPreview
from .contracts import AggregateResult, Conditions, DataType, MetricKind
from .excel_numbers import decimal_text_length, numeric_candidate
from .excel_text import MAX_CELL_TEXT
from .ports import CancelToken
from .reading import ReadCancelled
from .result_schema import expected_result_headers
from .validation import FileValidation

RESULT_SHEET = "集計結果"
SUMMARY_SHEET = "実行概要"
SETTINGS_VERSION = 1


class CellKind(Enum):
    TEXT = "text"
    NUMBER = "number"
    BOOLEAN = "boolean"
    BLANK = "blank"


class NumericTextReason(Enum):
    CANDIDATE_LIMIT = "numeric_candidate_limit"
    SAVE_ROUNDTRIP = "numeric_save_roundtrip"

    @property
    def label(self) -> str:
        return {
            self.CANDIDATE_LIMIT: "数値セルの範囲または精度の条件外",
            self.SAVE_ROUNDTRIP: "保存時の往復検証で十進値が不一致",
        }[self]


@dataclass(frozen=True, slots=True)
class OutputCell:
    kind: CellKind
    value: str | float | bool | None
    number_format: str = "General"
    original_number: Decimal | None = None
    text_reason: NumericTextReason | None = None


OutputRow = tuple[OutputCell, ...]


@dataclass(frozen=True, slots=True)
class OutputSheet:
    name: str
    headers: OutputRow
    rows: tuple[OutputRow, ...]
    freeze_first_row: bool = False
    filter_table: bool = False
    auxiliary_keys: tuple[tuple[int, int], ...] = ()  # 1-based (key, indicator)
    column_widths: tuple[int, ...] = ()

    @property
    def row_count(self) -> int:
        return len(self.rows) + 1

    @property
    def column_count(self) -> int:
        return len(self.headers)

    def iter_rows(self) -> Iterator[OutputRow]:
        yield self.headers
        yield from self.rows


@dataclass(frozen=True, slots=True)
class NumericTextNotice:
    sheet: str
    column: str
    count: int
    reason: NumericTextReason


@dataclass(frozen=True, slots=True)
class OutputModel:
    result: OutputSheet
    summary: OutputSheet
    numeric_text_notices: tuple[NumericTextNotice, ...]

    @property
    def sheets(self) -> tuple[OutputSheet, OutputSheet]:
        return self.result, self.summary


@dataclass(frozen=True, slots=True)
class OutputContext:
    confirmation: ConfirmationPreview
    files: tuple[FileValidation, ...]
    executed_at: datetime


@dataclass(frozen=True, slots=True)
class ValidatedOutput:
    context: OutputContext
    model: OutputModel


def check_output_cancel(cancel: CancelToken) -> None:
    if cancel.is_cancelled:
        raise ReadCancelled("出力検証を中断しました")


def _text(value: str) -> OutputCell:
    return OutputCell(CellKind.TEXT, value, "@")


def _cell(value: str | date | Decimal | int | None, number_format: str = "General",
          force_text: bool = False) -> OutputCell:
    if value is None:
        return OutputCell(CellKind.BLANK, None)
    if type(value) is str:
        return _text(value)
    if type(value) is date:
        return _text(value.isoformat())
    original = Decimal(value)
    candidate = numeric_candidate(original)
    if candidate is not None and not force_text:
        return OutputCell(CellKind.NUMBER, candidate, number_format, original)
    reason = (NumericTextReason.CANDIDATE_LIMIT if candidate is None
              else NumericTextReason.SAVE_ROUNDTRIP)
    # 過大な指数を展開せず、モデルに残した元の値から検証器が長さ違反を報告する。
    text = format(original, "f") if decimal_text_length(original) <= MAX_CELL_TEXT else None
    return OutputCell(CellKind.TEXT, text, "@", original, reason)


def _key_columns(conditions: Conditions) -> tuple[tuple[str, ...], tuple[int, ...], tuple[str, ...]]:
    columns = {column.name: column for column in conditions.columns}
    names = conditions.groups
    key_types = tuple(columns[name] for name in names)
    formats = tuple("0.######" if column.dtype is DataType.NUMBER else "General"
                    for column in key_types)
    nullable = tuple(index for index, column in enumerate(key_types) if column.nullable)
    if conditions.period is not None:
        if columns[conditions.period_column].nullable:
            nullable += (len(names),)
        names += (conditions.period.output_header,)
        formats += ("General",)
    return names, nullable, formats


def auxiliary_header_names(conditions: Conditions) -> tuple[str, ...]:
    names, nullable, _ = _key_columns(conditions)
    return tuple(f"{names[index]}__欠損" for index in nullable)


def _summary_rows(context: OutputContext, conditions: Conditions,
                  result: AggregateResult) -> Iterator[tuple[str, str | int]]:
    yield "実行日時", context.executed_at.isoformat(timespec="seconds")
    yield "アプリバージョン", __version__
    yield "設定バージョン", SETTINGS_VERSION
    yield "総行数", result.input_rows
    yield "グループ数", result.group_rows
    yield "平均の小数桁数（ROUND_HALF_UP）", conditions.average_places

    for number, column in enumerate(conditions.columns, 1):
        yield f"共通列 {number} 名前", column.name
        yield f"共通列 {number} 型", column.dtype.value
        yield f"共通列 {number} 空欄", "許可" if column.nullable else "不許可"
    for number, group in enumerate(conditions.groups, 1):
        yield f"グループ列 {number}", group
    if conditions.period is not None:
        yield "期間の対象列", conditions.period_column
        yield "期間の粒度", conditions.period.value
    for number, metric in enumerate(conditions.metrics, 1):
        yield f"指標 {number} 出力列", metric.output_name
        yield f"指標 {number} 種類", metric.kind.value
        if metric.column is not None:
            yield f"指標 {number} 対象列", metric.column
        if result.counts is not None:
            counts = result.counts.totals.metrics[number - 1]
            yield f"指標 {number} 欠損件数", counts.missing

    for number, (review, counts) in enumerate(
        zip(context.confirmation.files, context.files, strict=True), 1
    ):
        if (review.snapshot.source_id != counts.source_id
                or review.record_count != counts.record_count):
            raise ValueError("確認済み入力と型検証件数が一致しません")
        prefix = f"入力 {number}"
        yield f"{prefix} ファイル名", review.snapshot.path.name
        yield f"{prefix} 文字コード", review.encoding.value
        yield f"{prefix} 件数", counts.record_count
        for binding in review.mapping.matched_bindings:
            label = f"{prefix} 対応 元列 {binding.source_index + 1}"
            yield f"{label} 名前", binding.source_name
            yield f"{label} 共通列", binding.common_name
            if binding.date_format is not None:
                yield f"{label} 日付形式", binding.date_format
        for index, count in enumerate(counts.missing_counts, 1):
            yield f"{prefix} 共通列 {index} 欠損件数", count
        if counts.record_count == 0:
            yield f"{prefix} 警告", "データ行がありません"
        for column in review.mapping.unmapped_columns:
            yield f"{prefix} 警告 未使用元列 {column.source_index + 1}", column.source_name
        for column in counts.unmapped_common_columns:
            yield f"{prefix} 警告 未対応共通列", column


def _notice_rows(notices: tuple[NumericTextNotice, ...], start: int = 1,
                 ) -> Iterator[tuple[str, str | int]]:
    if start == 1 and notices:
        yield "数値の文字列化", "文字列セルはExcelの数値計算の対象になりません"
    for index, notice in enumerate(notices, start):
        label = f"数値の文字列化 {index}"
        column = notice.column
        if notice.sheet == SUMMARY_SHEET:
            column = f"{SUMMARY_SHEET} 値（{column}）"
        yield f"{label} 列", column
        yield f"{label} 件数", notice.count
        yield f"{label} 理由", notice.reason.label


def build_output_model(result: AggregateResult, context: OutputContext, cancel: CancelToken,
                       *, roundtrip_text: frozenset[tuple[int, int]] = frozenset(),
                       summary_roundtrip_text: frozenset[tuple[int, int]] = frozenset(),
                       ) -> OutputModel:
    """現行実行の結果と確認・型検証情報からセル型・表示・通知を確定する。

    roundtrip_text は保存時に往復検証で不一致だった集計結果の1-based座標。
    summary_roundtrip_text は同じ検査で不一致だった実行概要の座標。
    """
    check_output_cancel(cancel)
    conditions = context.confirmation.request.conditions
    if result.headers != expected_result_headers(conditions):
        raise ValueError("結果の列名・順序が集計条件と一致しません")
    _, nullable, formats = _key_columns(conditions)
    nullable_set = frozenset(nullable)
    average_format = "0" + ("." + "0" * conditions.average_places
                            if conditions.average_places else "")
    formats += tuple(average_format if metric.kind is MetricKind.AVERAGE else "General"
                     for metric in conditions.metrics)
    auxiliary = tuple((key + 1, len(result.headers) + offset)
                      for offset, key in enumerate(nullable, 1))
    names = result.headers + auxiliary_header_names(conditions)
    headers = tuple(map(_text, names))
    notices: Counter[tuple[int, NumericTextReason]] = Counter()
    rows = []
    for row_number, row in enumerate(result.rows, 2):
        check_output_cancel(cancel)
        cells = []
        for column, (value, fmt) in enumerate(zip(row, formats, strict=True), 1):
            if column - 1 in nullable_set and value is None:
                value = "(空欄)"
            cell = _cell(value, fmt, (row_number, column) in roundtrip_text)
            if cell.text_reason is not None:
                notices[column, cell.text_reason] += 1
            cells.append(cell)
        cells.extend(OutputCell(CellKind.BOOLEAN, row[key] is None) for key in nullable)
        rows.append(tuple(cells))
    # 既存通知を先に置き、再構築後も初回の概要の行番号を維持する。
    numeric_notices = tuple(
        NumericTextNotice(RESULT_SHEET, names[column - 1], count, reason)
        for reason in (NumericTextReason.CANDIDATE_LIMIT, NumericTextReason.SAVE_ROUNDTRIP)
        for (column, kind), count in notices.items() if kind is reason
    )
    summary_rows = []
    summary_notices = []
    for row, (label, value) in enumerate(
        chain(_summary_rows(context, conditions, result), _notice_rows(numeric_notices)), 2
    ):
        check_output_cancel(cancel)
        cell = _cell(value, force_text=(row, 2) in summary_roundtrip_text)
        if cell.text_reason is not None:
            summary_notices.append(NumericTextNotice(SUMMARY_SHEET, label, 1, cell.text_reason))
        summary_rows.append((_text(label), cell))
    if summary_notices:
        extra_notices = tuple(summary_notices)
        # 追加通知の件数は常に1。既存行を保持したまま通知欄の末尾に足す。
        for label, value in _notice_rows(extra_notices, len(numeric_notices) + 1):
            check_output_cancel(cancel)
            summary_rows.append((_text(label), _cell(value)))
        numeric_notices += extra_notices
    check_output_cancel(cancel)
    return OutputModel(
        OutputSheet(
            RESULT_SHEET, headers, tuple(rows), freeze_first_row=True, filter_table=True,
            auxiliary_keys=auxiliary,
            column_widths=tuple(min(48, max(18, 2 * len(name) + 2)) for name in names),
        ),
        OutputSheet(
            SUMMARY_SHEET, (_text("項目"), _text("値")), tuple(summary_rows),
            column_widths=(40, 60),
        ),
        numeric_notices,
    )
