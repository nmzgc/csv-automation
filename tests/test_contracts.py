import unittest
from dataclasses import FrozenInstanceError
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from csv_automation.contracts import (
    AggregateResult, ColumnBinding, CommonColumn, Conditions, DataType, Diagnostics,
    Encoding, Generation, InputSnapshot, Issue, Metric, MetricKind, Period, SourceRef, TypedRow,
)


def conditions(*, places=2, groups=(), metrics=None):
    return Conditions(
        (CommonColumn("数量", DataType.NUMBER, True),),
        (ColumnBinding("a", "個数", 0, "数量"),),
        groups, metrics or (Metric(MetricKind.SUM, "合計", "数量"),), places,
    )


def snapshot(source_id="a", content="個数\n1".encode(), path=None):
    return InputSnapshot(source_id, path or (Path.cwd() / f"{source_id}.csv"), content)


class ContractTests(unittest.TestCase):
    def test_defaults_and_frozen_contracts(self):
        item = CommonColumn("商品コード", DataType.TEXT)
        self.assertFalse(item.nullable)
        with self.assertRaises(FrozenInstanceError):
            item.name = "変更"
        self.assertEqual(conditions().average_places, 2)

    def test_invalid_column_definitions(self):
        for args in [("", DataType.TEXT), (" \t", DataType.TEXT), ("列", "number"), ("列", DataType.TEXT, 1)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                CommonColumn(*args)

    def test_average_places_boundary(self):
        for value in (0, 2, 6):
            self.assertEqual(conditions(places=value).average_places, value)
        for value in (-1, 7, True, 2.5, "2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                conditions(places=value)

    def test_reference_separates_records_from_physical_lines(self):
        ref = SourceRef("a", 2, (3, 5))
        self.assertEqual(ref.record, 2)
        self.assertEqual(ref.physical_lines, (3, 5))
        for record, lines in [(0, None), (True, None), (1, (5, 3)), (1, [1, 2])]:
            with self.subTest(record=record, lines=lines), self.assertRaises(ValueError):
                SourceRef("a", record, lines)

    def test_snapshot_requires_bytes_absolute_path_encoding(self):
        self.assertEqual(snapshot().content, "個数\n1".encode())
        for path, content, encoding in [(Path("a.csv"), b"", Encoding.AUTO),
                                         ((Path.cwd() / "a.csv"), bytearray(), Encoding.AUTO),
                                         ((Path.cwd() / "a.csv"), b"", "utf-8")]:
            with self.subTest(path=path, content=content), self.assertRaises(ValueError):
                InputSnapshot("a", path, content, encoding)

    def test_typed_values_preserve_codes_and_missing_zero(self):
        cols = (CommonColumn("code", DataType.TEXT), CommonColumn("n", DataType.NUMBER, True))
        for number in (None, Decimal(0), Decimal("-1.25")):
            row = TypedRow(SourceRef("a", 1), ("001", number))
            row.validate(cols)
            self.assertEqual(row.values[0], "001")
        self.assertNotEqual(None, Decimal(0))

    def test_typed_row_rejects_float_nan_bool_empty_and_wrong_width(self):
        cols = conditions().columns
        for values in [(1.1,), (True,), (Decimal("NaN"),), (Decimal("Infinity"),), (), ("",)]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                TypedRow(SourceRef("a", 1), values).validate(cols)
        with self.assertRaises(ValueError):
            TypedRow(SourceRef("a", 1), (None,)).validate((CommonColumn("x", DataType.TEXT),))

    def test_datetime_is_not_accepted_as_date(self):
        cols = (CommonColumn("日付", DataType.DATE),)
        TypedRow(SourceRef("a", 1), (date(1, 1, 1),)).validate(cols)
        with self.assertRaises(ValueError):
            TypedRow(SourceRef("a", 1), (datetime(2024, 1, 1),)).validate(cols)

    def test_duplicate_unknown_groups_and_output_name(self):
        for groups in [("数量", "数量"), ("不存在",)]:
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                conditions(groups=groups)
        with self.assertRaises(ValueError):
            conditions(groups=("数量",), metrics=(Metric(MetricKind.SUM, "数量", "数量"),))

    def test_duplicate_metrics_and_missing_target(self):
        for metrics in [(Metric(MetricKind.SUM, "a", "数量"), Metric(MetricKind.SUM, "b", "数量")),
                        (Metric(MetricKind.MAX, "a", "不存在"),)]:
            with self.subTest(metrics=metrics), self.assertRaises(ValueError):
                conditions(metrics=metrics)
        with self.assertRaises(ValueError):
            Metric(MetricKind.ROW_COUNT, "行数", "数量")
        with self.assertRaises(ValueError):
            Metric(MetricKind.AVERAGE, "平均")

    def test_numeric_metric_rejects_text_but_count_accepts_text(self):
        cols = (CommonColumn("code", DataType.TEXT),)
        Conditions(cols, (), (), (Metric(MetricKind.VALID_COUNT, "有効値数", "code"),))
        with self.assertRaises(ValueError):
            Conditions(cols, (), (), (Metric(MetricKind.SUM, "合計", "code"),))

    def test_period_needs_date_column_and_format(self):
        cols = (CommonColumn("日", DataType.DATE),)
        binding = (ColumnBinding("a", "日", 0, "日", "YYYY-MM-DD"),)
        Conditions(cols, binding, (), (Metric(MetricKind.ROW_COUNT, "行数"),), period_column="日", period=Period.MONTH)
        for col, period in [("日", None), (None, Period.YEAR), ("無", Period.MONTH)]:
            with self.subTest(col=col), self.assertRaises(ValueError):
                Conditions(cols, binding, (), (Metric(MetricKind.ROW_COUNT, "行数"),), period_column=col, period=period)
        with self.assertRaises(ValueError):
            Conditions(cols, (ColumnBinding("a", "日", 0, "日"),), (), (Metric(MetricKind.ROW_COUNT, "行数"),))

    def test_binding_rejects_split_and_merge(self):
        cols = (CommonColumn("a", DataType.TEXT), CommonColumn("b", DataType.TEXT))
        for bindings in [
            (ColumnBinding("f", "x", 0, "a"), ColumnBinding("f", "x", 0, "b")),
            (ColumnBinding("f", "x", 0, "a"), ColumnBinding("f", "y", 1, "a")),
        ]:
            with self.subTest(bindings=bindings), self.assertRaises(ValueError):
                Conditions(cols, bindings, (), (Metric(MetricKind.ROW_COUNT, "行数"),))

    def test_missing_used_column_is_error_even_nullable(self):
        c = Conditions(conditions().columns, (), (), conditions().metrics)
        with self.assertRaises(ValueError):
            c.validate_inputs((snapshot(),))

    def test_missing_unused_nullable_column_allowed(self):
        c = Conditions(conditions().columns, (), (), (Metric(MetricKind.ROW_COUNT, "行数"),))
        c.validate_inputs((snapshot(),))
        with self.assertRaises(ValueError):
            conditions().validate_inputs((snapshot("b"),))

    def test_mutable_conditions_rejected(self):
        with self.assertRaises(ValueError):
            Conditions(list(conditions().columns), (), (), conditions().metrics)

    def test_diagnostic_limit_does_not_mean_success(self):
        issue = Issue("invalid", "不正", "入力を修正")
        d = Diagnostics((issue,) * 1000, 1500)
        self.assertEqual(d.total_errors - len(d.errors), 500)
        for errors, total in [((issue,), 0), ((), 1), ((issue,) * 1001, 1001), ((issue,), True)]:
            with self.subTest(total=total), self.assertRaises(ValueError):
                Diagnostics(errors, total)

    def test_generation_and_result_validation(self):
        for args in [(-1, 0), (True, 0)]:
            with self.assertRaises(ValueError):
                Generation(*args)
        for rows, count in [(((1,),), 2), (((1.5,),), 1), (((Decimal("NaN"),),), 1), (((),), 1)]:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                AggregateResult(Generation(1, 1), ("x",), rows, 1, count)

    def test_result_schema_follows_conditions(self):
        AggregateResult(Generation(1, 1), ("合計",), ((Decimal(1),),), 1, 1).validate_for(conditions())
        for headers, rows in ((("wrong",), ((Decimal(1),),)),
                              (("合計",), ((True,),)), (("合計",), ((1,),))):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                AggregateResult(Generation(1, 1), headers, rows, 1, 1).validate_for(conditions())

    def test_row_count_conservation_and_count_boundaries(self):
        configured = conditions(metrics=(Metric(MetricKind.ROW_COUNT, "行数"),))
        AggregateResult(Generation(1, 1), ("行数",), ((2,),), 2, 1).validate_for(configured)
        for count in (True, 0, -1, 1, 3, Decimal(2)):
            with self.subTest(count=count), self.assertRaises(ValueError):
                AggregateResult(Generation(1, 1), ("行数",), ((count,),), 2, 1).validate_for(configured)

    def test_ungrouped_results_have_exactly_one_row(self):
        with self.assertRaises(ValueError):
            AggregateResult(Generation(1, 1), ("合計",),
                            ((Decimal(1),), (Decimal(2),)), 2, 2).validate_for(conditions())

    def test_group_key_type_and_group_count_are_checked(self):
        configured = conditions(groups=("数量",))
        for rows, input_rows in (((("wrong", Decimal(1)),), 1),
                                  (((Decimal(1), Decimal(1)), (Decimal(2), Decimal(2))), 1)):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                AggregateResult(Generation(1, 1), ("数量", "合計"), rows,
                                input_rows, len(rows)).validate_for(configured)
