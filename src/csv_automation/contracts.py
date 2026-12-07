"""層間で渡す不変データ。CSV/JSONの外部表現は後工程で別途検証する。"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum
from pathlib import Path
import os
from typing import TypeAlias

MAX_INPUT_ROWS = 500_000


class DataType(Enum):
    TEXT = "text"
    NUMBER = "number"
    DATE = "date"


class Encoding(Enum):
    AUTO = "auto"
    UTF8 = "utf-8"
    UTF8_BOM = "utf-8-sig"
    CP932 = "cp932"


class MetricKind(Enum):
    SUM = "sum"
    AVERAGE = "average"
    ROW_COUNT = "row_count"
    VALID_COUNT = "valid_count"
    MAX = "max"
    MIN = "min"


class Period(Enum):
    YEAR = "year"
    MONTH = "month"

    @property
    def output_header(self) -> str:
        return {Period.YEAR: "年", Period.MONTH: "年月"}[self]


CellValue: TypeAlias = str | Decimal | date | None


def name(value: str) -> None:
    if type(value) is not str or not value.strip():
        raise ValueError("空でない名前が必要です")


def integer(value: int, minimum: int, maximum: int) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("整数の範囲が不正です")


def unique(values: tuple[str, ...]) -> None:
    if len(values) != len(set(values)):
        raise ValueError("名前が重複しています")


@dataclass(frozen=True, slots=True)
class CommonColumn:
    name: str
    dtype: DataType
    nullable: bool = False

    def __post_init__(self) -> None:
        name(self.name)
        if not isinstance(self.dtype, DataType) or type(self.nullable) is not bool:
            raise ValueError("列型・空欄設定が不正です")


@dataclass(frozen=True, slots=True)
class SourceRef:
    source_id: str
    record: int  # ヘッダーを除くCSVレコード番号。物理行とは別。
    physical_lines: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        name(self.source_id)
        integer(self.record, 1, 500_000)
        if self.physical_lines is not None:
            if type(self.physical_lines) is not tuple or len(self.physical_lines) != 2:
                raise ValueError("物理行範囲が不正です")
            start, end = self.physical_lines
            integer(start, 1, 2**63 - 1)
            integer(end, start, 2**63 - 1)


@dataclass(frozen=True, slots=True)
class InputSnapshot:
    source_id: str
    path: Path
    content: bytes
    encoding: Encoding = Encoding.AUTO

    def __post_init__(self) -> None:
        name(self.source_id)
        if (not isinstance(self.path, Path) or not self.path.is_absolute()
                or self.path != Path(os.path.normpath(self.path))):
            raise ValueError("解決済み絶対パスが必要です")
        if type(self.content) is not bytes or not isinstance(self.encoding, Encoding):
            raise ValueError("固定バイト列と文字コード指定が必要です")


@dataclass(frozen=True, slots=True)
class ColumnBinding:
    source_id: str
    source_name: str
    source_index: int  # 0-based
    common_name: str
    date_format: str | None = None

    def __post_init__(self) -> None:
        for value in (self.source_id, self.source_name, self.common_name):
            name(value)
        integer(self.source_index, 0, 99)
        if self.date_format not in (None, "YYYY-MM-DD", "YYYY/MM/DD", "YYYYMMDD"):
            raise ValueError("日付形式が不正です")


@dataclass(frozen=True, slots=True)
class TypedRow:
    source: SourceRef  # 利用者列名の辞書に追跡情報を挿入しない。
    values: tuple[CellValue, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.source, SourceRef) or type(self.values) is not tuple:
            raise ValueError("行の構造が不正です")
        for value in self.values:
            if value is not None and type(value) not in (str, Decimal, date):
                raise ValueError("型付き値が不正です")
            if isinstance(value, Decimal) and not value.is_finite():
                raise ValueError("非有限数は許可されません")

    def validate(self, columns: tuple[CommonColumn, ...]) -> None:
        if len(columns) != len(self.values):
            raise ValueError("共通列と値の数が一致しません")
        expected = {DataType.TEXT: str, DataType.NUMBER: Decimal, DataType.DATE: date}
        for column, value in zip(columns, self.values, strict=True):
            if value is None:
                if not column.nullable:
                    raise ValueError("空欄不許可です")
            elif type(value) is not expected[column.dtype]:
                raise ValueError("型付き値の型が不正です")
            elif isinstance(value, Decimal) and not value.is_finite():
                raise ValueError("非有限数は許可されません")
            elif value == "":
                raise ValueError("欠損はNoneで表現します")


@dataclass(frozen=True, slots=True)
class Issue:
    code: str
    message: str
    remedy: str
    source: SourceRef | None = None
    column: str | None = None

    def __post_init__(self) -> None:
        for value in (self.code, self.message, self.remedy):
            name(value)
        if self.source is not None and not isinstance(self.source, SourceRef):
            raise ValueError("入力元参照が不正です")
        if self.column is not None:
            name(self.column)


@dataclass(frozen=True, slots=True)
class Diagnostics:
    errors: tuple[Issue, ...] = ()
    total_errors: int = 0

    def __post_init__(self) -> None:
        integer(self.total_errors, 0, 2**63 - 1)
        if (type(self.errors) is not tuple or len(self.errors) > 1000
                or any(not isinstance(e, Issue) for e in self.errors)
                or len(self.errors) > self.total_errors):
            raise ValueError("エラー一覧・総件数が不正です")
        if self.total_errors and not self.errors:
            raise ValueError("エラー理由が必要です")


@dataclass(frozen=True, slots=True)
class Metric:
    kind: MetricKind
    output_name: str
    column: str | None = None

    def __post_init__(self) -> None:
        name(self.output_name)
        if not isinstance(self.kind, MetricKind):
            raise ValueError("指標が不正です")
        if self.kind is MetricKind.ROW_COUNT:
            if self.column is not None:
                raise ValueError("行数には対象列を指定しません")
        else:
            name(self.column)


def required_column_names(
    columns: Sequence[CommonColumn],
    groups: Sequence[str],
    metrics: Sequence[Metric],
    period_column: str | None,
) -> tuple[str, ...]:
    used = set(groups) | {metric.column for metric in metrics if metric.column is not None}
    if period_column is not None:
        used.add(period_column)
    return tuple(column.name for column in columns if column.name in used or not column.nullable)


class MissingBindings(ValueError):
    def __init__(self, locations: tuple[tuple[str, str], ...]) -> None:
        super().__init__("使用列または空欄不許可列の対応が不足しています")
        self.locations = locations


@dataclass(frozen=True, slots=True)
class Conditions:
    columns: tuple[CommonColumn, ...]
    bindings: tuple[ColumnBinding, ...]
    groups: tuple[str, ...]
    metrics: tuple[Metric, ...]
    average_places: int = 2
    period_column: str | None = None
    period: Period | None = None

    def __post_init__(self) -> None:
        integer(self.average_places, 0, 6)
        for field in (self.columns, self.bindings, self.groups, self.metrics):
            if type(field) is not tuple:
                raise ValueError("条件は不変のtupleで指定します")
        integer(len(self.columns), 1, 100)
        integer(len(self.metrics), 1, 100)
        if any(not isinstance(c, CommonColumn) for c in self.columns):
            raise ValueError("共通列定義が不正です")
        if any(not isinstance(m, Metric) for m in self.metrics):
            raise ValueError("集計指標が不正です")
        if any(not isinstance(b, ColumnBinding) for b in self.bindings):
            raise ValueError("列対応が不正です")
        by_name = {c.name: c for c in self.columns}
        unique(tuple(c.name for c in self.columns))
        for group in self.groups:
            name(group)
        unique(self.groups)
        output_names = self.groups + tuple(m.output_name for m in self.metrics)
        unique(output_names)
        for group in self.groups:
            name(group)
            if group not in by_name:
                raise ValueError("グループ列がありません")
        seen_metrics = set()
        for metric in self.metrics:
            identity = (metric.kind, metric.column)
            if identity in seen_metrics:
                raise ValueError("指標が重複しています")
            seen_metrics.add(identity)
            if metric.column is not None:
                if metric.column not in by_name:
                    raise ValueError("指標の対象列がありません")
                if (metric.kind is not MetricKind.VALID_COUNT
                        and by_name[metric.column].dtype is not DataType.NUMBER):
                    raise ValueError("数値指標に数値列が必要です")
        if (self.period is None) != (self.period_column is None):
            raise ValueError("期間列と粒度は同時に指定します")
        if self.period is not None:
            if (not isinstance(self.period, Period) or self.period_column not in by_name
                    or by_name[self.period_column].dtype is not DataType.DATE):
                raise ValueError("期間設定が不正です")
            period_header = self.period.output_header
            if period_header in output_names:
                raise ValueError(f"期間キー列名 {period_header!r} がグループ列または指標列と重複しています")
        targets, sources = set(), set()
        for binding in self.bindings:
            if binding.common_name not in by_name:
                raise ValueError("対応先の共通列がありません")
            column = by_name[binding.common_name]
            if (column.dtype is DataType.DATE) != (binding.date_format is not None):
                raise ValueError("日付列だけに日付形式が必要です")
            target = (binding.source_id, binding.common_name)
            source = (binding.source_id, binding.source_index)
            if target in targets or source in sources:
                raise ValueError("列の合成・分配はできません")
            targets.add(target)
            sources.add(source)

    def validate_inputs(self, inputs: tuple[InputSnapshot, ...]) -> None:
        ids = {item.source_id for item in inputs}
        if any(b.source_id not in ids for b in self.bindings):
            raise ValueError("対応元ファイルがありません")
        mapped = {source.source_id: set() for source in inputs}
        for binding in self.bindings:
            mapped[binding.source_id].add(binding.common_name)
        required = required_column_names(self.columns, self.groups, self.metrics, self.period_column)
        missing = tuple((source.source_id, column) for source in inputs for column in required
                        if column not in mapped[source.source_id])
        if missing:
            raise MissingBindings(missing)


@dataclass(frozen=True, slots=True)
class Generation:
    inputs: int
    conditions: int

    def __post_init__(self) -> None:
        integer(self.inputs, 0, 2**63 - 1)
        integer(self.conditions, 0, 2**63 - 1)


@dataclass(frozen=True, slots=True)
class MetricCounts:
    valid: int
    missing: int

    def __post_init__(self) -> None:
        integer(self.valid, 0, MAX_INPUT_ROWS)
        integer(self.missing, 0, MAX_INPUT_ROWS)


@dataclass(frozen=True, slots=True)
class GroupCounts:
    row_count: int
    metrics: tuple[MetricCounts, ...]

    def __post_init__(self) -> None:
        integer(self.row_count, 1, 500_000)
        if type(self.metrics) is not tuple or any(
            type(counts) is not MetricCounts for counts in self.metrics
        ):
            raise ValueError("指標別件数は不変のtupleで指定します")
        if any(counts.valid + counts.missing != self.row_count for counts in self.metrics):
            raise ValueError("指標別件数とグループ行数が一致しません")


@dataclass(frozen=True, slots=True)
class AggregationCounts:
    groups: tuple[GroupCounts, ...]  # AggregateResult.rowsと同順
    totals: GroupCounts  # metricsはConditions.metricsと同順

    def __post_init__(self) -> None:
        if (type(self.groups) is not tuple or type(self.totals) is not GroupCounts
                or any(type(group) is not GroupCounts for group in self.groups)):
            raise ValueError("集計件数の構造が不正です")
        if any(len(group.metrics) != len(self.totals.metrics) for group in self.groups):
            raise ValueError("グループと全入力の指標数が一致しません")
        if sum(group.row_count for group in self.groups) != self.totals.row_count:
            raise ValueError("グループ別行数の合計が入力行数と一致しません")


@dataclass(frozen=True, slots=True)
class AggregateResult:
    generation: Generation
    headers: tuple[str, ...]
    rows: tuple[tuple[CellValue | int | bool, ...], ...]
    input_rows: int
    group_rows: int
    counts: AggregationCounts | None = None  # 既存の結果生成元との互換性

    def __post_init__(self) -> None:
        if not isinstance(self.generation, Generation):
            raise ValueError("世代が不正です")
        if type(self.headers) is not tuple or type(self.rows) is not tuple:
            raise ValueError("結果は不変のtupleで指定します")
        for header in self.headers:
            name(header)
        unique(self.headers)
        integer(len(self.headers), 1, 16_384)
        integer(self.input_rows, 1, 500_000)
        integer(self.group_rows, 1, 100_000)
        if self.group_rows != len(self.rows):
            raise ValueError("グループ件数が不一致です")
        if self.counts is not None:
            if (type(self.counts) is not AggregationCounts
                    or len(self.counts.groups) != self.group_rows
                    or self.counts.totals.row_count != self.input_rows):
                raise ValueError("集計件数と結果の行数が一致しません")
        for row in self.rows:
            if type(row) is not tuple or len(row) != len(self.headers):
                raise ValueError("出力行の構造が不正です")
            for value in row:
                if value is not None and type(value) not in (str, Decimal, date, int, bool):
                    raise ValueError("結果セル型が不正です")
                if isinstance(value, Decimal) and not value.is_finite():
                    raise ValueError("非有限数は許可されません")

    def validate_for(self, conditions: Conditions) -> None:
        """条件との構造整合を確認する。実集計の正当性は検証層が保証する。"""
        # 循環 import を避けるため、関数内で import する。
        from .result_schema import expected_result_headers

        if self.headers != expected_result_headers(conditions):
            raise ValueError("結果の列名・順序が集計条件と一致しません")
        if self.counts is not None and len(self.counts.totals.metrics) != len(conditions.metrics):
            raise ValueError("集計件数の指標数が集計条件と一致しません")
        by_name = {c.name: c for c in conditions.columns}
        types = [(by_name[group].dtype, by_name[group].nullable) for group in conditions.groups]
        if conditions.period is not None:
            types.append((DataType.TEXT, by_name[conditions.period_column].nullable))
        if self.group_rows > self.input_rows:
            raise ValueError("グループ数が入力行数を超えています")
        if not conditions.groups and conditions.period is None and self.group_rows != 1:
            raise ValueError("グループ指定なしの結果は1行です")
        expected = {DataType.TEXT: str, DataType.NUMBER: Decimal, DataType.DATE: date}
        keys = set()
        for row in self.rows:
            key = row[:len(types)]
            for value, (dtype, nullable) in zip(key, types, strict=True):
                if value is None and not nullable:
                    raise ValueError("空欄不許可のグループキーです")
                if value is not None and type(value) is not expected[dtype]:
                    raise ValueError("グループキーの型が不正です")
            # Decimalの等値・ハッシュは桁表現や符号付きゼロに依存しない。
            if key in keys:
                raise ValueError("正規化後のグループキーが重複しています")
            keys.add(key)
            for metric, value in zip(conditions.metrics, row[len(types):], strict=True):
                if metric.kind in (MetricKind.ROW_COUNT, MetricKind.VALID_COUNT):
                    minimum = 1 if metric.kind is MetricKind.ROW_COUNT else 0
                    integer(value, minimum, self.input_rows)
                elif value is not None and type(value) is not Decimal:
                    raise ValueError("数値指標はDecimalまたは欠損が必要です")
        if self.counts is not None:
            self._validate_counts(self.counts, conditions.metrics, len(types))
            return
        # 内部件数を持たない従来の結果に対する照合。
        for index, metric in enumerate(conditions.metrics, len(types)):
            if metric.kind is MetricKind.ROW_COUNT:
                if sum(row[index] for row in self.rows) != self.input_rows:
                    raise ValueError("グループ別行数の合計が入力行数と一致しません")

    def _validate_counts(self, counts: AggregationCounts, metrics: tuple[Metric, ...],
                         key_count: int) -> None:
        if sum(group.row_count for group in counts.groups) != self.input_rows:
            raise ValueError("グループ別行数の合計が入力行数と一致しません")
        valid_totals = [0] * len(metrics)
        missing_totals = [0] * len(metrics)
        for row, group in zip(self.rows, counts.groups, strict=True):
            for index, (metric, tally) in enumerate(zip(metrics, group.metrics, strict=True)):
                if tally.valid > group.row_count:
                    raise ValueError("有効値数がグループ行数を超えています")
                if metric.kind is MetricKind.ROW_COUNT:
                    if tally.valid != group.row_count or tally.missing != 0:
                        raise ValueError("行数指標の内部件数がグループ行数と一致しません")
                    if row[key_count + index] != group.row_count:
                        raise ValueError("結果の行数が内部件数と一致しません")
                elif metric.kind is MetricKind.VALID_COUNT:
                    if row[key_count + index] != tally.valid:
                        raise ValueError("結果の有効値数が内部件数と一致しません")
                valid_totals[index] += tally.valid
                missing_totals[index] += tally.missing
        for index, tally in enumerate(counts.totals.metrics):
            if (tally.valid, tally.missing) != (valid_totals[index], missing_totals[index]):
                raise ValueError("全入力の指標別件数がグループ別件数の合計と一致しません")
