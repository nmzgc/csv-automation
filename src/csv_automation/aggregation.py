"""SPEC §5の逐次集計。実行中はキーごとの集計状態だけを保持する。"""

from dataclasses import dataclass
from decimal import (
    Context, Decimal, DecimalException, DivisionByZero, Inexact, InvalidOperation,
    Overflow, ROUND_HALF_UP, Rounded, Underflow, localcontext,
)
from enum import Enum

from .contracts import (
    AggregateResult, AggregationCounts, CellValue, Conditions, Generation, GroupCounts,
    MAX_INPUT_ROWS, MetricCounts, MetricKind, Period, TypedRow,
)
from .ports import AggregationRun, CancelToken
from .result_schema import expected_result_headers

MAX_GROUPS = 100_000
_DECIMAL_EMAX = 999


class AggregationFailure(Enum):
    CANCELLED = "集計が中断されました"
    EMPTY_INPUT = "入力が0行のため集計を実行しません"
    INPUT_LIMIT = "集計の入力行数が上限を超えました"
    GROUP_LIMIT = "グループ数が上限を超えました"
    ARITHMETIC = "集計の十進演算に失敗しました"
    CLOSED = "集計実行は終了しています"


class AggregationError(RuntimeError):
    def __init__(self, reason: AggregationFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


def _context() -> Context:
    return Context(
        prec=15 + 6 + len(str(MAX_INPUT_ROWS)), rounding=ROUND_HALF_UP,
        Emin=-999, Emax=_DECIMAL_EMAX, capitals=1, clamp=0, flags=[],
        traps=[Inexact, Rounded, InvalidOperation, Overflow, Underflow, DivisionByZero],
    )


def _fixed_number(value: Decimal) -> Decimal:
    if value.is_zero():
        return Decimal(0)
    sign, digits, exponent = value.as_tuple()
    while exponent < 0 and digits[-1] == 0:
        digits = digits[:-1]
        exponent += 1
    if exponent > 0:
        if value.adjusted() > _DECIMAL_EMAX:
            raise Overflow("固定小数点表現の範囲外です")
        digits += (0,) * exponent
        exponent = 0
    return Decimal((sign, digits, exponent))


def _average(total: Decimal, count: int, places: int) -> Decimal:
    sign, digits, exponent = total.as_tuple()
    coefficient = 0
    for digit in digits:
        coefficient = coefficient * 10 + digit
    shift = exponent + places
    if shift >= 0:
        coefficient *= 10 ** shift
    else:
        count *= 10 ** -shift
    quotient, remainder = divmod(coefficient, count)
    if 2 * remainder >= count:
        quotient += 1
    return Decimal((sign if quotient else 0, Decimal(quotient).as_tuple().digits, -places))


@dataclass(slots=True)
class _MetricState:
    valid: int = 0
    value: Decimal | None = None

    def consume(self, kind: MetricKind, value: Decimal, context: Context) -> None:
        self.valid += 1
        if kind in (MetricKind.SUM, MetricKind.AVERAGE):
            if self.value is None:
                self.value = context.create_decimal(value)
            else:
                self.value += value
        elif self.value is None or (
            kind is MetricKind.MAX and value > self.value
        ) or (kind is MetricKind.MIN and value < self.value):
            self.value = value

    def result(self, kind: MetricKind, places: int) -> Decimal | int | None:
        if kind in (MetricKind.ROW_COUNT, MetricKind.VALID_COUNT):
            return self.valid
        if self.value is None:
            return None
        if kind is MetricKind.AVERAGE:
            return _average(self.value, self.valid, places)
        return _fixed_number(self.value)


@dataclass(slots=True)
class _GroupState:
    metrics: tuple[_MetricState, ...]
    rows: int = 0


class StreamingAggregator:
    """条件と世代を固定し、共通列順に変換された型付き行を受け取る。"""

    def start(self, conditions: Conditions, generation: Generation,
              cancel: CancelToken) -> AggregationRun:
        return _StreamingRun(conditions, generation, cancel)


class _StreamingRun:
    def __init__(self, conditions: Conditions, generation: Generation,
                 cancel: CancelToken) -> None:
        self._conditions = conditions
        self._generation = generation
        self._cancel = cancel
        indices = {column.name: index for index, column in enumerate(conditions.columns)}
        self._keys = tuple(indices[name] for name in conditions.groups)
        self._period_index = indices.get(conditions.period_column)
        self._metrics = tuple((metric.kind, indices.get(metric.column))
                              for metric in conditions.metrics)
        self._context = _context()
        self._groups: dict[tuple[CellValue, ...], _GroupState] = {}
        self._input_rows = 0
        self._closed = False

    def _check_cancel(self) -> None:
        if self._cancel.is_cancelled:
            raise AggregationError(AggregationFailure.CANCELLED)

    def _check_active(self) -> None:
        if self._closed:
            raise AggregationError(AggregationFailure.CLOSED)
        self._check_cancel()

    def _key(self, values: tuple[CellValue, ...]) -> tuple[CellValue, ...]:
        key = tuple(values[index] for index in self._keys)
        if self._period_index is None:
            return key
        day = values[self._period_index]
        if day is None:
            return key + (None,)
        period = f"{day.year:04d}"
        if self._conditions.period is Period.MONTH:
            period += f"-{day.month:02d}"
        return key + (period,)

    def consume(self, row: TypedRow) -> None:
        try:
            self._check_active()
            if self._input_rows == MAX_INPUT_ROWS:
                raise AggregationError(AggregationFailure.INPUT_LIMIT)
            key = self._key(row.values)
            group = self._groups.get(key)
            if group is None:
                if len(self._groups) == MAX_GROUPS:
                    raise AggregationError(AggregationFailure.GROUP_LIMIT)
                group = self._groups[key] = _GroupState(
                    tuple(_MetricState() for _ in self._metrics))
            with localcontext(self._context) as context:
                for state, (kind, index) in zip(group.metrics, self._metrics, strict=True):
                    if index is None:
                        state.valid += 1
                    elif (value := row.values[index]) is not None:
                        if kind is MetricKind.VALID_COUNT:
                            state.valid += 1
                        else:
                            state.consume(kind, value, context)
            group.rows += 1
            self._input_rows += 1
        except DecimalException as exc:
            self.discard()
            raise AggregationError(AggregationFailure.ARITHMETIC) from exc
        except Exception:
            self.discard()
            raise

    def finish(self) -> AggregateResult:
        try:
            self._check_active()
            if self._input_rows == 0:
                raise AggregationError(AggregationFailure.EMPTY_INPUT)
            result = self._candidate()
            self._check_cancel()
            return result
        except DecimalException as exc:
            raise AggregationError(AggregationFailure.ARITHMETIC) from exc
        finally:
            self.discard()

    def _candidate(self) -> AggregateResult:
        rows = []
        group_counts = []
        total_valid = [0] * len(self._metrics)
        keys = sorted(self._groups, key=lambda key: tuple((value is None, value) for value in key))
        places = self._conditions.average_places
        for key in keys:
            self._check_cancel()
            group = self._groups.pop(key)
            display_key = tuple(_fixed_number(value) if isinstance(value, Decimal) else value
                                for value in key)
            values = []
            counts = []
            for index, (state, (kind, _)) in enumerate(
                zip(group.metrics, self._metrics, strict=True)
            ):
                values.append(state.result(kind, places))
                counts.append(MetricCounts(state.valid, group.rows - state.valid))
                total_valid[index] += state.valid
            rows.append(display_key + tuple(values))
            group_counts.append(GroupCounts(group.rows, tuple(counts)))

        totals = GroupCounts(self._input_rows, tuple(
            MetricCounts(valid, self._input_rows - valid) for valid in total_valid
        ))
        return AggregateResult(
            self._generation, expected_result_headers(self._conditions), tuple(rows),
            self._input_rows, len(rows), AggregationCounts(tuple(group_counts), totals),
        )

    def discard(self) -> None:
        self._closed = True
        self._groups.clear()
        self._input_rows = 0
