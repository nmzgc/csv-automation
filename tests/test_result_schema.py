from dataclasses import replace

import pytest

from csv_automation.contracts import (
    AggregateResult, CommonColumn, Conditions, DataType, Generation, Metric, MetricKind, Period,
)
from csv_automation.result_schema import expected_result_headers


@pytest.fixture
def conditions():
    return Conditions(
        (CommonColumn("地域", DataType.TEXT), CommonColumn("区分", DataType.TEXT),
         CommonColumn("日", DataType.DATE), CommonColumn("年", DataType.TEXT),
         CommonColumn("年月", DataType.TEXT)),
        (), ("区分", "地域"), (Metric(MetricKind.ROW_COUNT, "行数"),),
    )


@pytest.mark.parametrize(("period", "expected"), [(Period.YEAR, "年"), (Period.MONTH, "年月")])
def test_period_header_follows_normal_keys(conditions, period, expected):
    selected = replace(conditions, period_column="日", period=period)
    assert expected_result_headers(selected) == ("区分", "地域", expected, "行数")
    assert expected_result_headers(replace(selected, groups=())) == (expected, "行数")


def test_no_period_header_without_period_setting(conditions):
    assert expected_result_headers(replace(conditions, groups=("年",))) == ("年", "行数")


@pytest.mark.parametrize(("period", "header"), [(Period.YEAR, "年"), (Period.MONTH, "年月")])
@pytest.mark.parametrize("collision", ["group", "metric"])
def test_conditions_reject_duplicate_period_output_header(conditions, period, header, collision):
    if collision == "group":
        conditions = replace(conditions, groups=(header,))
    else:
        conditions = replace(conditions, metrics=(Metric(MetricKind.ROW_COUNT, header),))
    with pytest.raises(ValueError, match=header):
        replace(conditions, period_column="日", period=period)


def test_only_selected_period_header_is_reserved(conditions):
    selected = replace(
        conditions, groups=("年月",), period_column="日", period=Period.YEAR,
    )
    assert expected_result_headers(selected) == ("年月", "年", "行数")


@pytest.mark.parametrize(
    ("groups", "group_values"),
    [((), ()), (("区分", "地域"), ("試験区分", "架空地域"))],
    ids=["no-normal-keys", "normal-keys"],
)
@pytest.mark.parametrize(
    ("period", "period_headers", "period_values"),
    [
        (None, (), ()),
        (Period.YEAR, ("年",), ("2025",)),
        (Period.MONTH, ("年月",), ("2025-02",)),
    ],
    ids=["no-period", "year", "month"],
)
def test_aggregate_result_requires_exact_headers(
    conditions, groups, group_values, period, period_headers, period_values,
):
    configured = replace(
        conditions, groups=groups, period=period,
        period_column="日" if period is not None else None,
        metrics=(Metric(MetricKind.ROW_COUNT, "行数"),
                 Metric(MetricKind.VALID_COUNT, "有効値数", "区分")),
    )
    headers = groups + period_headers + ("行数", "有効値数")
    values = group_values + period_values + (1, 1)
    generation = Generation(1, 1)
    AggregateResult(generation, headers, (values,), 1, 1).validate_for(configured)

    renamed_index = len(groups)
    renamed = headers[:renamed_index] + ("誤った列名",) + headers[renamed_index + 1:]
    invalid_cases = [
        (renamed, values),
        (headers[::-1], values[::-1]),
        (headers[:-1], values[:-1]),
        (headers + ("余分な列",), values + (1,)),
    ]
    if groups:
        invalid_cases.append((("誤った区分",) + headers[1:], values))

    for invalid_headers, row in invalid_cases:
        result = AggregateResult(generation, invalid_headers, (row,), 1, 1)
        with pytest.raises(ValueError, match="結果の列名・順序が集計条件と一致しません"):
            result.validate_for(configured)
