from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import date
from decimal import Decimal, Inexact, Overflow, Rounded, localcontext

import pytest

from csv_automation.aggregation import AggregationError, AggregationFailure, StreamingAggregator
from csv_automation.contracts import (
    AggregationCounts, CommonColumn, Conditions, DataType, Generation, GroupCounts,
    Metric, MetricCounts, MetricKind, Period, SourceRef, TypedRow,
)
from csv_automation.ports import Aggregator

D = Decimal
GENERATION = Generation(3, 7)
ROW_COUNT = Metric(MetricKind.ROW_COUNT, "行数")
SUM = Metric(MetricKind.SUM, "合計", "金額")
AVERAGE = Metric(MetricKind.AVERAGE, "平均", "金額")
COLUMNS = (
    CommonColumn("店舗", DataType.TEXT, True),
    CommonColumn("番号", DataType.NUMBER, True),
    CommonColumn("日付", DataType.DATE, True),
    CommonColumn("金額", DataType.NUMBER, True),
)
SOURCE = SourceRef("架空", 1)


@dataclass
class Cancel:
    is_cancelled: bool = False


def conditions(*groups, metrics=(ROW_COUNT,), period=None, places=2):
    return Conditions(COLUMNS, (), groups, metrics, places,
                      "日付" if period is not None else None, period)


def start(config, cancel=None):
    engine: Aggregator = StreamingAggregator()
    return engine.start(config, GENERATION, cancel if cancel is not None else Cancel())


def aggregate(config, batches):
    run = start(config)
    for source, batch in enumerate(batches, 1):
        for record, values in enumerate(batch, 1):
            run.consume(TypedRow(SourceRef(f"架空{source}", record), values))
    result = run.finish()
    run.discard()
    result.validate_for(config)
    assert result.generation == GENERATION
    return result


def test_multi_key_normalization_and_order_across_generator_batches():
    config = conditions("番号", "店舗", metrics=(SUM, ROW_COUNT))
    values = [
        ("A", D("1"), None, D("2")),
        ("A", D("1.0"), None, D("3")),
        ("A", D("+01.00"), None, D("5")),
        ("a", D("1"), None, D("7")),
        ("Ａ", D("1"), None, D("11")),
        (" A", D("1"), None, D("13")),
        ("A ", D("1"), None, D("17")),
        ("(空欄)", D("1"), None, D("19")),
        (None, D("1"), None, D("23")),
        ("A", D("-0"), None, D("29")),
        ("A", D("0.00"), None, D("31")),
        ("A", D("10.0"), None, D("37")),
        ("A", D("2.500000"), None, D("41")),
        ("A", None, None, D("43")),
    ]
    expected = (
        (D("0"), "A", D("60"), 2),
        (D("1"), " A", D("13"), 1),
        (D("1"), "(空欄)", D("19"), 1),
        (D("1"), "A", D("10"), 3),
        (D("1"), "A ", D("17"), 1),
        (D("1"), "a", D("7"), 1),
        (D("1"), "Ａ", D("11"), 1),
        (D("1"), None, D("23"), 1),
        (D("2.5"), "A", D("41"), 1),
        (D("10"), "A", D("37"), 1),
        (None, "A", D("43"), 1),
    )
    forward = aggregate(config, (item for item in (iter(values),)))
    backward = aggregate(config, (reversed(values[7:]), reversed(values[:7])))
    assert forward.headers == ("番号", "店舗", "合計", "行数")
    assert forward.rows == backward.rows == expected
    assert forward.counts == backward.counts
    display_keys = ("0", "1", "1", "1", "1", "1", "1", "1", "2.5", "10", "None")
    for result in (forward, backward):
        assert tuple(str(row[0]) for row in result.rows) == display_keys


@pytest.mark.parametrize(("groups", "period", "headers", "expected"), [
    ((), Period.YEAR, ("年", "行数"), (("0001", 1), ("2024", 2), ("2025", 1), (None, 1))),
    ((), Period.MONTH, ("年月", "行数"),
     (("0001-02", 1), ("2024-02", 2), ("2025-02", 1), (None, 1))),
    (("店舗",), Period.MONTH, ("店舗", "年月", "行数"),
     (("A店", "2024-02", 1), ("A店", "2025-02", 1), ("A店", None, 1),
      ("B店", "0001-02", 1), ("B店", "2024-02", 1))),
    (("日付",), None, ("日付", "行数"),
     ((date(1, 2, 1), 1), (date(2024, 2, 1), 1), (date(2024, 2, 29), 1),
      (date(2025, 2, 1), 1), (None, 1))),
])
def test_period_and_date_keys(groups, period, headers, expected):
    data = [
        ("A店", None, date(2025, 2, 1), None),
        ("A店", None, date(2024, 2, 29), None),
        ("B店", None, date(2024, 2, 1), None),
        ("A店", None, None, None),
        ("B店", None, date(1, 2, 1), None),
    ]
    result = aggregate(conditions(*groups, period=period), (data,))
    assert result.headers == headers
    assert result.rows == expected


def test_all_metrics_and_immutable_counts_include_missing_rows_and_duplicates():
    config = conditions("店舗", metrics=(
        SUM, AVERAGE, ROW_COUNT,
        Metric(MetricKind.VALID_COUNT, "金額有効値数", "金額"),
        Metric(MetricKind.MAX, "最大", "金額"),
        Metric(MetricKind.MIN, "最小", "金額"),
        Metric(MetricKind.VALID_COUNT, "日付有効値数", "日付"),
        Metric(MetricKind.VALID_COUNT, "店舗有効値数", "店舗"),
    ))
    duplicate = ("A店", None, date(2024, 2, 29), D("2.5"))
    data = [
        ("A店", None, None, D("-5")),
        ("A店", None, None, None),
        duplicate, duplicate,
        ("B店", None, None, None),
    ]
    result = aggregate(config, (data,))
    assert result.rows == (
        ("A店", D("0"), D("0.00"), 4, 3, D("2.5"), D("-5"), 2, 4),
        ("B店", None, None, 1, 0, None, None, 0, 1),
    )
    assert result.counts == AggregationCounts((
        GroupCounts(4, (MetricCounts(3, 1), MetricCounts(3, 1), MetricCounts(4, 0),
                        MetricCounts(3, 1), MetricCounts(3, 1), MetricCounts(3, 1),
                        MetricCounts(2, 2), MetricCounts(4, 0))),
        GroupCounts(1, (MetricCounts(0, 1), MetricCounts(0, 1), MetricCounts(1, 0),
                        MetricCounts(0, 1), MetricCounts(0, 1), MetricCounts(0, 1),
                        MetricCounts(0, 1), MetricCounts(1, 0))),
    ), GroupCounts(5, (MetricCounts(3, 2), MetricCounts(3, 2), MetricCounts(5, 0),
                      MetricCounts(3, 2), MetricCounts(3, 2), MetricCounts(3, 2),
                      MetricCounts(2, 3), MetricCounts(5, 0))))
    with pytest.raises(FrozenInstanceError):
        result.counts.groups[0].metrics[0].valid = 0
    with pytest.raises(ValueError, match="列名・順序"):
        replace(result, headers=("別店舗",) + result.headers[1:]).validate_for(config)


@pytest.mark.parametrize(("places", "amounts", "expected"), [
    (2, ("1.00", "1.01"), "1.01"),
    (2, ("-1.00", "-1.01"), "-1.01"),
    (2, ("1.004999", "1.005000"), "1.00"),
    (0, ("2", "3"), "3"),
    (0, ("-2", "-3"), "-3"),
    (6, ("0.000001", "0.000002"), "0.000002"),
    (6, ("-0.000001", "-0.000002"), "-0.000002"),
])
def test_average_rounds_exact_total_once(places, amounts, expected):
    batch = ((None, None, None, D(amount)) for amount in amounts)
    result = aggregate(conditions(metrics=(AVERAGE,), places=places), (batch,))
    assert str(result.rows[0][0]) == expected


def test_global_average_across_files_uses_valid_values_and_all_input_counts():
    config = conditions(metrics=(AVERAGE,))
    result = aggregate(config, (
        ((None, None, None, D("100")) for _ in range(3)),
        ((None, None, None, D("200")),),
        ((None, None, None, None),),
    ))
    assert result.headers == ("平均",)
    assert result.rows == ((D("125.00"),),)
    assert result.input_rows == 5
    assert result.counts == AggregationCounts(
        (GroupCounts(5, (MetricCounts(4, 1),)),), GroupCounts(5, (MetricCounts(4, 1),)),
    )


def test_decimal_sum_exceeds_input_precision_and_ignores_caller_context():
    with localcontext() as caller:
        caller.prec = 2
        caller.Emax = 3
        caller.clear_flags()
        result = aggregate(conditions(metrics=(SUM,)), ([
            (None, None, None, D("999999999999999.999999")),
            (None, None, None, D("999999999999999.999999")),
            (None, None, None, D("0.000001")),
        ],))
        assert caller.prec == 2
        assert caller.Emax == 3
        assert not any(caller.flags.values())
    assert result.rows == ((D("1999999999999999.999999"),),)


def assert_failure(reason, action):
    with pytest.raises(AggregationError) as caught:
        action()
    assert caught.value.reason is reason
    return caught.value


@pytest.mark.parametrize("extra", [False, True])
def test_group_limit(extra):
    run = start(conditions("番号"))
    for index in range(100_000):
        run.consume(TypedRow(SOURCE, (None, D(index), None, None)))
    if extra:
        assert_failure(AggregationFailure.GROUP_LIMIT, lambda: run.consume(
            TypedRow(SOURCE, (None, D("100000"), None, None))))
        assert_failure(AggregationFailure.CLOSED, run.finish)
    else:
        result = run.finish()
        assert result.group_rows == result.input_rows == 100_000
        assert result.rows[0] == (D("0"), 1)
        assert result.rows[-1] == (D("99999"), 1)


@pytest.mark.parametrize("extra", [False, True])
def test_input_limit(extra):
    run = start(conditions())
    row = TypedRow(SOURCE, (None, None, None, None))
    for _ in range(500_000):
        run.consume(row)
    if extra:
        assert_failure(AggregationFailure.INPUT_LIMIT, lambda: run.consume(row))
        assert_failure(AggregationFailure.CLOSED, run.finish)
    else:
        assert run.finish().rows == ((500_000,),)


@pytest.mark.parametrize("during_consume", [False, True])
def test_cancelled_run_never_returns_candidate(during_consume):
    cancel = Cancel()
    run = start(conditions(), cancel)
    row = TypedRow(SOURCE, (None, None, None, None))
    run.consume(row)
    cancel.is_cancelled = True
    action = (lambda: run.consume(row)) if during_consume else run.finish
    assert_failure(AggregationFailure.CANCELLED, action)
    assert_failure(AggregationFailure.CLOSED, run.finish)


@pytest.mark.parametrize(("amount", "signal"), [
    ("1E+1000", Overflow),
    ("1.0000000000000000000000000000", Rounded),
    ("1.0000000000000000000000000001", Inexact),
])
def test_decimal_failure_closes_run_without_candidate(amount, signal):
    run = start(conditions(metrics=(SUM,)))
    run.consume(TypedRow(SOURCE, (None, None, None, D("1"))))
    error = assert_failure(AggregationFailure.ARITHMETIC, lambda: run.consume(
        TypedRow(SOURCE, (None, None, None, D(amount)))))
    assert isinstance(error.__cause__, signal)
    assert_failure(AggregationFailure.CLOSED, run.finish)


def test_empty_input_and_discard_close_run():
    run = start(conditions())
    assert_failure(AggregationFailure.EMPTY_INPUT, run.finish)
    assert_failure(AggregationFailure.CLOSED, run.finish)

    run = start(conditions())
    run.consume(TypedRow(SOURCE, (None, None, None, None)))
    run.discard()
    run.discard()
    assert_failure(AggregationFailure.CLOSED, run.finish)


@pytest.mark.parametrize("keys", [("1", "+01.00"), ("-0", "0.00")])
def test_validate_rejects_duplicate_numeric_keys(keys):
    config = conditions("番号")
    result = aggregate(config, ([(None, D("1"), None, None), (None, D("2"), None, None)],))
    with pytest.raises(ValueError, match="正規化後のグループキーが重複"):
        replace(result, rows=tuple((D(key), 1) for key in keys)).validate_for(config)


def test_group_counts_reject_more_valid_values_than_rows():
    # GroupCounts のコンストラクタが有効値数 + 欠損数 = 行数を保証する。
    with pytest.raises(ValueError, match="指標別件数とグループ行数"):
        GroupCounts(1, (MetricCounts(2, 0),))


@pytest.mark.parametrize("mismatch", ["row_metric", "totals", "valid_cell", "row_cells"])
def test_validate_rejects_inconsistent_result_counts(mismatch):
    valid_count = Metric(MetricKind.VALID_COUNT, "金額有効値数", "金額")
    config = conditions("店舗", metrics=(ROW_COUNT, valid_count))
    result = aggregate(config, ([
        ("A", None, None, D("10")), ("A", None, None, None), ("B", None, None, D("20")),
    ],))
    a, b = result.counts.groups
    totals = result.counts.totals
    rows = result.rows
    if mismatch == "row_metric":
        # 有効値数が行数と同じで欠損数が非ゼロの組み合わせは GroupCounts の
        # コンストラクタで拒否される。ここでは有効値数を減らして生成時の制約を
        # 満たし、行数指標の欠損数がゼロという validate_for の制約を検査する。
        a = GroupCounts(2, (MetricCounts(1, 1), a.metrics[1]))
        totals = GroupCounts(3, (MetricCounts(2, 1), totals.metrics[1]))
        message = "行数指標の内部件数"
    elif mismatch == "totals":
        totals = GroupCounts(3, (totals.metrics[0], MetricCounts(3, 0)))
        message = "全入力の指標別件数"
    elif mismatch == "valid_cell":
        rows = (("A", 2, 2), rows[1])
        message = "結果の有効値数"
    else:
        # 表示上の行数合計は一致するが、各グループの内部件数と異なる。
        rows = (("A", 1, 1), ("B", 2, 1))
        message = "結果の行数"
    with pytest.raises(ValueError, match=message):
        replace(result, rows=rows, counts=AggregationCounts((a, b), totals)).validate_for(config)


def test_counts_reconcile_input_rows_without_row_count_metric():
    config = conditions("店舗", metrics=(SUM,))
    result = aggregate(config, ([("A", None, None, D("1")), ("B", None, None, None)],))
    # AggregateResult のコンストラクタが全入力件数と結果の入力行数の一致を保証する。
    with pytest.raises(ValueError, match="集計件数と結果の行数"):
        replace(result, input_rows=3).validate_for(config)
    # AggregationCounts のコンストラクタがグループ別行数の合計と全入力件数の一致を保証する。
    with pytest.raises(ValueError, match="グループ別行数の合計"):
        replace(result, counts=replace(result.counts, totals=GroupCounts(3, (MetricCounts(1, 2),))))
