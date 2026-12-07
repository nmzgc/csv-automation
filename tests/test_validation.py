"""合成CSVだけで固定スナップショットの型検証と証跡を検査する。"""

from copy import copy
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext
import csv
import io
import unittest

from csv_automation.confirmation import prepare_confirmation
from csv_automation.contracts import (
    ColumnBinding, CommonColumn, Conditions, DataType, Encoding, Metric, MetricKind,
    SourceRef,
)
from csv_automation.reading import InputReadError, RawRecord, ReadCancelled
from csv_automation.state import Controller, InputRequest, State, TransitionError, failure
from csv_automation.validation import (
    StreamingValidator, ValidationOutcome, _typed_rows, evidence_for,
)
from test_confirmation import item


def fixture(source_id, rows):
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(("name", "amount", "date", "ignored"))
    writer.writerows(rows)
    return item(source_id, text.getvalue())


def setup(*snapshots, nullable=False):
    columns = (CommonColumn("品名", DataType.TEXT, nullable),
               CommonColumn("額", DataType.NUMBER, nullable),
               CommonColumn("日", DataType.DATE, nullable),
               CommonColumn("未対応", DataType.TEXT, True))
    formats = {"a": "YYYY-MM-DD", "b": "YYYY/MM/DD", "c": "YYYYMMDD"}
    bindings = tuple(binding for snapshot in snapshots for binding in (
        ColumnBinding(snapshot.source_id, "name", 0, "品名"),
        ColumnBinding(snapshot.source_id, "amount", 1, "額"),
        ColumnBinding(snapshot.source_id, "date", 2, "日", formats[snapshot.source_id]),
    ))
    controller = Controller()
    operation = controller.begin_acquisition(
        tuple(InputRequest(s.source_id, s.path) for s in snapshots))
    controller.finish_acquisition(operation, snapshots)
    controller.set_conditions(Conditions(columns, bindings, (), (Metric(MetricKind.ROW_COUNT, "件数"),)))
    return controller


def confirm(controller):
    request = controller.begin_confirmation()
    preview = prepare_confirmation(request)
    assert controller.finish_confirmation(request, preview)
    assert controller.confirm_mapping(preview)


class ValidationTests(unittest.TestCase):
    def test_decimal_dates_and_missing_summary_across_files(self):
        a = fixture("a", [(" 001 ", " \t+999999999999999.123456\t", " 0001-01-01 ", "NaN"),
                          (" ", "-0.000001", "2024-02-29", ""), ("", "0", "", "")])
        b = fixture("b", [("NULL", "000000000000001", "9999/12/31", "")])
        c = fixture("c", [])
        controller = setup(a, b, c, nullable=True)
        confirm(controller)
        request = controller.begin_validation()
        rows = []
        with localcontext() as context:
            context.prec = 3
            outcome = StreamingValidator().validate(request, on_row=rows.append)
        self.assertEqual([row.values for row in rows], [
            (" 001 ", Decimal("999999999999999.123456"), date(1, 1, 1), None),
            (" ", Decimal("-0.000001"), date(2024, 2, 29), None),
            (None, Decimal("0"), None, None),
            ("NULL", Decimal("1"), date(9999, 12, 31), None),
        ])
        self.assertEqual([(f.source_id, f.record_count, f.missing_counts, f.unmapped_common_columns)
                          for f in outcome.evidence.files], [
            ("a", 3, (1, 0, 1, 3), ("未対応",)),
            ("b", 1, (0, 0, 0, 1), ("未対応",)),
            ("c", 0, (0, 0, 0, 0), ("未対応",)),
        ])
        self.assertTrue(controller.finish_validation(request, outcome))
        self.assertIs(controller.validation_evidence, outcome.evidence)
        self.assertEqual(controller.view.state, State.UNVALIDATED)
        self.assertFalse(controller.view.can_save)

    def test_invalid_numeric_and_date_forms_in_unused_columns(self):
        numbers = ("1,000", "￥100", "10%", "1e3", "１", "NaN", "Infinity", "0000000000000000",
                   "0.1234567", ".1", "1.", "1 2", "1\t2", "\u00a0", "\u3000", "\r\n",
                   "NULL", "NA", "-")
        dates = ("20230229", "00000101", "20241301", "20240230", "2024-02-29",
                 "2024029", "２０２４０２２９", "\u00a0", "\n")
        a = fixture("a", [("x", number, "2024-02-29", "") for number in numbers])
        c = fixture("c", [("x", "1", day, "") for day in dates] + [("x", "1", "20240229", "")])
        controller = setup(a, c, nullable=True)
        confirm(controller)
        request = controller.begin_validation()
        rows = []
        outcome = StreamingValidator().validate(request, on_row=rows.append)
        self.assertIsNone(outcome.evidence)
        self.assertEqual(outcome.diagnostics.total_errors, len(numbers) + len(dates))
        self.assertEqual([(e.source.source_id, e.source.record, e.column)
                          for e in outcome.diagnostics.errors],
                         [("a", i, "額") for i in range(1, len(numbers) + 1)]
                         + [("c", i, "日") for i in range(1, len(dates) + 1)])
        multiline = outcome.diagnostics.errors[numbers.index("\r\n")]
        self.assertEqual(multiline.source.physical_lines, (17, 18))
        self.assertIn("a.csv", multiline.message)
        self.assertEqual([row.values[2] for row in rows], [date(2024, 2, 29)])
        self.assertTrue(controller.finish_validation(request, outcome))
        self.assertIsNone(controller.validation_evidence)
        self.assertEqual(controller.view.diagnostics, outcome.diagnostics)
        self.assertFalse(controller.view.can_save)

    def test_required_blanks_are_counted_even_after_details_cap(self):
        controller = setup(fixture("a", [("", " \t", "\t ", "")] * 335))
        confirm(controller)
        request = controller.begin_validation()
        outcome = StreamingValidator().validate(request)
        self.assertEqual(outcome.diagnostics.total_errors, 1005)
        self.assertEqual(len(outcome.diagnostics.errors), 1000)
        self.assertEqual([e.column for e in outcome.diagnostics.errors[:3]], ["品名", "額", "日"])
        self.assertIsNone(outcome.evidence)

    def test_nullable_mapped_blanks_strip_only_space_and_tab(self):
        controller = setup(fixture("a", [("", " \t", "\t ", "")]), nullable=True)
        confirm(controller)
        rows = []
        outcome = StreamingValidator().validate(controller.begin_validation(), on_row=rows.append)
        self.assertEqual(rows[0].values, (None, None, None, None))
        self.assertEqual(outcome.evidence.files[0].missing_counts, (1, 1, 1, 1))

    def test_short_row_rejected_before_mapping_can_be_confirmed(self):
        controller = setup(fixture("a", [("x", "1", "2024-02-29")]), nullable=True)
        request = controller.begin_confirmation()
        with self.assertRaises(InputReadError) as raised:
            prepare_confirmation(request)
        issue = raised.exception.diagnostics.errors[0]
        self.assertEqual(issue.code, "row_width")
        self.assertEqual(issue.source, SourceRef("a", 1, (2, 2)))
        controller.finish_confirmation(request, diagnostics=raised.exception.diagnostics)
        with self.assertRaises(TransitionError):
            controller.begin_validation()

    def test_rows_are_converted_without_consuming_the_rest_of_iterator(self):
        column = CommonColumn("額", DataType.NUMBER)
        binding = ColumnBinding("a", "amount", 0, "額")

        def records():
            yield RawRecord(SourceRef("a", 1), ("1",))
            self.fail("最初の型付き行を返す前に次の行を読みました")

        typed = _typed_rows(records(), "a.csv", (column,), {"額": binding}, [0], self.fail)
        self.assertEqual(next(typed).values, (Decimal("1"),))

    def test_copies_and_old_operation_evidence_are_rejected(self):
        for duplicate in (copy, replace):
            with self.subTest(duplicate=duplicate):
                controller = setup(fixture("a", [("x", "1", "2024-02-29", "")]))
                confirm(controller)
                first = controller.begin_validation()
                outcome = StreamingValidator().validate(first)
                self.assertTrue(controller.finish_validation(
                    first, ValidationOutcome(duplicate(outcome.evidence))))
                self.assertIsNone(controller.validation_evidence)
                self.assertEqual(controller.view.diagnostics.errors[0].message, "型検証証跡が一致しません")
                second = controller.begin_validation()
                self.assertFalse(controller.finish_validation(first, outcome))
                self.assertTrue(controller.finish_validation(second, outcome))
                self.assertIsNone(controller.validation_evidence)

    def test_accepted_evidence_expires_on_conditions_or_input_change(self):
        for change in ("conditions", "encoding", "close"):
            with self.subTest(change=change):
                controller = setup(fixture("a", [("x", "1", "2024-02-29", "")]))
                confirm(controller)
                request = controller.begin_validation()
                outcome = StreamingValidator().validate(request)
                self.assertTrue(controller.finish_validation(request, outcome))
                generation = controller.view.generation
                self.assertEqual(request.confirmation.request.generation, generation)
                if change == "conditions":
                    controller.set_conditions(replace(controller.view.conditions, average_places=4))
                    self.assertEqual(controller.view.generation.conditions, generation.conditions + 1)
                elif change == "encoding":
                    conditions = controller.view.conditions
                    controller.set_encoding("a", Encoding.UTF8)
                    self.assertEqual(controller.view.generation.inputs, generation.inputs + 1)
                    self.assertFalse(evidence_for(outcome.evidence, request))
                    controller.set_conditions(conditions)
                else:
                    controller.request_close()
                self.assertIsNone(controller.validation_evidence)
                self.assertFalse(evidence_for(outcome.evidence, request))
                with self.assertRaises(TransitionError):
                    controller.begin_validation()

    def test_cancel_after_provisional_row_prevents_evidence(self):
        controller = setup(fixture("a", [("x", "1", "2024-02-29", "")]))
        confirm(controller)
        request = controller.begin_validation()
        with self.assertRaises(ReadCancelled):
            StreamingValidator().validate(request, on_row=lambda _: controller.request_cancel())
        self.assertTrue(controller.finish_validation(request))
        self.assertIsNone(controller.validation_evidence)
        self.assertFalse(controller.view.can_save)

    def test_copied_request_cannot_issue_evidence(self):
        controller = setup(fixture("a", [("x", "1", "2024-02-29", "")]))
        confirm(controller)
        request = controller.begin_validation()
        for duplicate in (copy, replace):
            with self.subTest(duplicate=duplicate), self.assertRaises(ValueError):
                StreamingValidator().validate(duplicate(request))

    def test_consumer_failure_never_completes_validation(self):
        controller = setup(fixture("a", [("x", "1", "2024-02-29", "")]))
        confirm(controller)
        request = controller.begin_validation()

        def broken_consumer(_):
            raise RuntimeError("処理失敗")

        with self.assertRaisesRegex(RuntimeError, "処理失敗") as raised:
            StreamingValidator().validate(request, on_row=broken_consumer)
        diagnostic = failure("worker", str(raised.exception))
        self.assertTrue(controller.fail_operation(request.operation, diagnostic))
        self.assertEqual(controller.view.diagnostics, diagnostic)
        self.assertEqual(controller.view.state, State.UNVALIDATED)
        self.assertIsNone(controller.validation_evidence)
        self.assertFalse(controller.view.can_save)

        retry = controller.begin_validation()
        self.assertFalse(controller.fail_operation(request.operation, diagnostic))
        self.assertTrue(controller.finish_validation(retry))
        self.assertEqual(controller.view.diagnostics.errors[0].message, "型検証の完了結果がありません")
        self.assertIsNone(controller.validation_evidence)
