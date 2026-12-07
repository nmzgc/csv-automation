"""実ヘッダー照合。確認状態やCSV本文の型検証は対象外。"""

from dataclasses import FrozenInstanceError, replace
import unittest
from unittest.mock import patch

from csv_automation.contracts import ColumnBinding, CommonColumn, Conditions, DataType, Metric, MetricKind
from csv_automation.mapping import match_headers


def candidate(bindings=None, columns=None, **changes):
    return Conditions(
        columns or (CommonColumn("商品", DataType.TEXT), CommonColumn("備考", DataType.TEXT, True)),
        bindings if bindings is not None else (ColumnBinding("a", "品名", 0, "商品"),),
        changes.pop("groups", ()), changes.pop("metrics", (Metric(MetricKind.ROW_COUNT, "行数"),)),
        **changes,
    )


class MappingTests(unittest.TestCase):
    def test_exact_match_reports_unmapped_and_nullable_missing(self):
        settings = candidate()
        result = match_headers("a", ("品名", "余分"), settings)
        self.assertEqual(result.matched_bindings, settings.bindings)
        self.assertEqual([(c.source_name, c.source_index) for c in result.unmapped_columns], [("余分", 1)])
        self.assertEqual(result.missing_columns, (settings.columns[1],))
        self.assertEqual(result.diagnostics.total_errors, 0)
        self.assertEqual(result.headers, ("品名", "余分"))

    def test_reorder_requires_explicit_rebinding(self):
        settings = candidate((ColumnBinding("a", "品名", 0, "商品"), ColumnBinding("a", "メモ", 1, "備考")))
        result = match_headers("a", ("メモ", "品名"), settings)
        self.assertEqual(result.matched_bindings, ())
        self.assertEqual(len(result.unmapped_columns), 2)
        self.assertIn("header_mismatch", [e.code for e in result.diagnostics.errors])
        rebound = replace(settings, bindings=(ColumnBinding("a", "品名", 1, "商品"),
                                              ColumnBinding("a", "メモ", 0, "備考")))
        self.assertEqual(match_headers("a", ("メモ", "品名"), rebound).diagnostics.total_errors, 0)

    def test_added_column_is_listed_and_shifted_column_is_not_auto_matched(self):
        self.assertEqual(len(match_headers("a", ("品名", "追加"), candidate()).unmapped_columns), 1)
        shifted = match_headers("a", ("追加", "品名"), candidate())
        self.assertEqual(shifted.matched_bindings, ())
        self.assertGreater(shifted.diagnostics.total_errors, 0)

    def test_removed_bound_column_is_out_of_range(self):
        settings = candidate((ColumnBinding("a", "品名", 1, "商品"),))
        result = match_headers("a", ("メモ",), settings)
        self.assertEqual(result.diagnostics.errors[0].code, "header_index")
        self.assertEqual(result.matched_bindings, ())

    def test_removed_unmapped_column_does_not_invent_header_history(self):
        first = match_headers("a", ("品名", "未使用"), candidate())
        second = match_headers("a", ("品名",), candidate())
        self.assertEqual(len(first.unmapped_columns), 1)
        self.assertEqual(second.unmapped_columns, ())
        self.assertEqual(second.diagnostics.total_errors, 0)

    def test_names_are_exact_without_space_case_width_or_unicode_normalization(self):
        for header in ("品名 ", " 品名", "品名\t", "品名\u3000", "\ufeff品名"):
            with self.subTest(header=header):
                self.assertEqual(match_headers("a", (header,), candidate()).matched_bindings, ())
        for expected, actual in (("Code", "code"), ("Ａ", "A"), ("é", "e\u0301")):
            settings = candidate((ColumnBinding("a", expected, 0, "商品"),))
            self.assertEqual(match_headers("a", (actual,), settings).matched_bindings, ())
        settings = candidate((ColumnBinding("a", " 品名 ", 0, "商品"),))
        self.assertEqual(match_headers("a", (" 品名 ",), settings).diagnostics.total_errors, 0)

    def test_index_zero_last_and_outside_actual_header(self):
        headers = tuple("列" + str(i) for i in range(100))
        settings = candidate((ColumnBinding("a", "列99", 99, "商品"),))
        self.assertEqual(match_headers("a", headers, settings).diagnostics.total_errors, 0)
        self.assertEqual(match_headers("a", headers[:99], settings).diagnostics.errors[0].code, "header_index")
        self.assertEqual(match_headers("a", ("品名",), candidate()).matched_bindings[0].source_index, 0)

    def test_split_and_merge_still_rejected_by_conditions_contract(self):
        pairs = ((ColumnBinding("a", "品名", 0, "商品"), ColumnBinding("a", "品名", 0, "備考")),
                 (ColumnBinding("a", "品名", 0, "商品"), ColumnBinding("a", "別名", 1, "商品")))
        for bindings in pairs:
            with self.subTest(bindings=bindings), self.assertRaises(ValueError):
                match_headers("a", ("品名", "別名"), candidate(bindings))

    def test_multiple_sources_and_pending_saved_bindings_are_preserved(self):
        settings = candidate((ColumnBinding("a", "品名", 0, "商品"),
                              ColumnBinding("b", "名称", 1, "商品"),
                              ColumnBinding("pending", "将来列", 2, "商品")))
        original = settings.bindings
        self.assertEqual(match_headers("a", ("品名",), settings).matched_bindings, (original[0],))
        self.assertEqual(match_headers("b", ("補足", "名称"), settings).matched_bindings, (original[1],))
        self.assertIs(settings.bindings, original)
        self.assertEqual(len(settings.bindings), 3)

    def test_required_missing_column_is_reported_without_fabricated_record(self):
        result = match_headers("a", ("別列",), candidate(()))
        self.assertEqual(result.missing_columns[0].name, "商品")
        issue = result.diagnostics.errors[0]
        self.assertEqual((issue.code, issue.column, issue.source), ("missing_column", "商品", None))
        self.assertIn("a", issue.message)

    def test_used_nullable_column_is_not_allowed_to_be_missing(self):
        cols = (CommonColumn("値", DataType.NUMBER, True),)
        for changes in ({"groups": ("値",)}, {"metrics": (Metric(MetricKind.SUM, "合計", "値"),)},
                        {"metrics": (Metric(MetricKind.VALID_COUNT, "有効件数", "値"),)}):
            with self.subTest(changes=changes):
                result = match_headers("a", ("元列",), candidate((), cols, **changes))
                self.assertEqual(result.diagnostics.errors[0].code, "missing_column")

    def test_period_date_column_is_required_even_if_nullable(self):
        from csv_automation.contracts import Period
        cols = (CommonColumn("日", DataType.DATE, True),)
        settings = candidate((), cols, period_column="日", period=Period.MONTH)
        self.assertEqual(match_headers("a", ("元列",), settings).diagnostics.errors[0].code, "missing_column")

    def test_unused_nullable_missing_is_allowed_but_still_listed(self):
        cols = (CommonColumn("任意", DataType.TEXT, True),)
        result = match_headers("a", ("元列",), candidate((), cols))
        self.assertEqual(result.missing_columns, cols)
        self.assertEqual(result.diagnostics.total_errors, 0)
        self.assertEqual(len(result.unmapped_columns), 1)

    def test_bad_binding_does_not_hide_missing_required_common_column(self):
        result = match_headers("a", ("別名",), candidate())
        self.assertEqual([e.code for e in result.diagnostics.errors], ["header_mismatch", "missing_column"])
        self.assertEqual([c.name for c in result.missing_columns], ["商品", "備考"])

    def test_invalid_headers_or_argument_types_are_rejected(self):
        for headers in ([], (), ("",), (" \t",), ("x", "x"), (1,), ("x\x00",),
                        ("x" * 32768,), tuple(str(i) for i in range(101))):
            with self.subTest(headers_type=type(headers)), self.assertRaises(ValueError):
                match_headers("a", headers, candidate())
        for source in ("", " ", 1):
            with self.assertRaises(ValueError):
                match_headers(source, ("品名",), candidate())
        with self.assertRaises(ValueError):
            match_headers("a", ("品名",), None)

    def test_result_is_immutable_and_has_no_confirmation_or_result_authority(self):
        result = match_headers("a", ("品名",), candidate())
        with self.assertRaises(FrozenInstanceError):
            result.headers = ("変更",)
        self.assertFalse(hasattr(result, "confirmed"))
        self.assertFalse(hasattr(result, "verified"))
        with self.assertRaises(FrozenInstanceError):
            match_headers("a", ("品名", "余分"), candidate()).unmapped_columns[0].source_index = 0

    def test_pure_function_does_not_read_files_or_mutate_candidates(self):
        settings = candidate()
        headers = ("品名", "備考用")
        with patch("builtins.open", side_effect=AssertionError("file access")), \
             patch("pathlib.Path.open", side_effect=AssertionError("file access")):
            first = match_headers("a", headers, settings)
            second = match_headers("a", headers, settings)
        self.assertEqual(first, second)
        self.assertIs(first.headers, headers)
        self.assertEqual(settings, candidate())

    def test_reader_header_integration_and_zero_record_file(self):
        from pathlib import Path
        from csv_automation.contracts import InputSnapshot
        from csv_automation.reading import CsvReader
        class Cancel:
            is_cancelled = False
        for codec, prefix in (("utf-8", b"\xef\xbb\xbf"), ("cp932", b"")):
            snapshot = InputSnapshot("a", Path.cwd() / "not-opened.csv", prefix + "品名,備考用\r\n".encode(codec))
            with CsvReader().stream(snapshot, Cancel()) as records:
                result = match_headers(snapshot.source_id, records.headers, candidate())
                self.assertEqual(result.diagnostics.total_errors, 0)
                self.assertEqual(records.record_count, 0)
                self.assertEqual(tuple(records), ())
