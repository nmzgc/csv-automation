"""全入力の件数予算と、行供給前の構造検査の回帰。"""

from pathlib import Path
import unittest
from unittest.mock import patch

from csv_automation.contracts import InputSnapshot
from csv_automation.reading import CsvReader, CsvRecordStream, InputLimits, InputReadError, ReadCancelled


class Cancel:
    is_cancelled = False


class ReadingPreflightTests(unittest.TestCase):
    def snap(self, content=b"h\na\nb", name="a"):
        return InputSnapshot(name, Path.cwd() / (name + ".csv"), content)

    def test_remaining_budget_exact_and_zero_header_only(self):
        reader = CsvReader(InputLimits(max_records=3))
        for content, remaining, count in ((b"h\na\nb", 2, 2), (b"h", 0, 0)):
            with reader.stream(self.snap(content), Cancel(), remaining_records=remaining) as rows:
                self.assertEqual(rows.record_count, count)
                self.assertEqual(len(tuple(rows)), count)

    def test_remaining_budget_rejects_invalid_and_bypass_values(self):
        reader = CsvReader(InputLimits(max_records=3))
        for value in (-1, 4, True, 1.5, "2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                with reader.stream(self.snap(), Cancel(), remaining_records=value):
                    self.fail("invalid budget entered")

    def test_remaining_excess_is_rejected_before_context_entry(self):
        for remaining in (0, 1):
            with self.assertRaises(InputReadError) as error:
                with CsvReader().stream(self.snap(), Cancel(), remaining_records=remaining):
                    self.fail("over budget entered")
            self.assertEqual(error.exception.code, "record_limit")

    def test_manual_remaining_handoff_counts_validated_rows_even_if_not_consumed(self):
        reader = CsvReader(InputLimits(max_records=3))
        remaining = 3
        with reader.stream(self.snap(), Cancel(), remaining_records=remaining) as rows:
            remaining -= rows.record_count
            next(rows)  # 早期終了でも入力全体の2件を予算に含める。
        with self.assertRaises(InputReadError):
            with reader.stream(self.snap(name="b"), Cancel(), remaining_records=remaining):
                self.fail("budget must not reset")

    def test_batch_exact_limit_headers_and_quoted_newlines_not_counted(self):
        snaps = (self.snap(b'h\n"a\nb"\nc'), self.snap(b"other\nd", "b"),
                 self.snap(b"header", "c"))
        with CsvReader(InputLimits(max_records=3)).stream_many(snaps, Cancel()) as streams:
            self.assertEqual([s.record_count for s in streams], [2, 1, 0])
            self.assertEqual([r.values for s in streams for r in s], [("a\nb",), ("c",), ("d",)])
            self.assertTrue(all(s.completed for s in streams))

    def test_batch_excess_rejected_before_any_stream_is_exposed(self):
        snaps = (self.snap(), self.snap(name="b"))
        with self.assertRaises(InputReadError) as error:
            with CsvReader(InputLimits(max_records=3)).stream_many(snaps, Cancel()):
                self.fail("batch exposed before total budget validation")
        self.assertEqual((error.exception.code, error.exception.source_id), ("record_limit", "b"))
        self.assertEqual(error.exception.record, 2)

    def test_actual_500000_total_boundary_and_one_over(self):
        reader = CsvReader()
        first = self.snap(b"h\n" + b"x\n" * 250_000)
        for extra in (0, 1):
            second = self.snap(b"h\n" + b"x\n" * (250_000 + extra), "b")
            if extra:
                with self.assertRaises(InputReadError):
                    with reader.stream_many((first, second), Cancel()):
                        self.fail("500001 accepted")
            else:
                with reader.stream_many((first, second), Cancel()) as streams:
                    self.assertEqual(sum(s.record_count for s in streams), 500_000)

    def test_late_width_blank_and_record_limit_fail_before_first_row(self):
        for content, code in ((b"h\na\nb,c", "row_width"), (b"h\na\n\n", "row_width"),
                              (b"h\na\nb\nc", "record_limit")):
            with self.subTest(content=content), self.assertRaises(InputReadError) as error:
                with CsvReader(InputLimits(max_records=2)).stream(self.snap(content), Cancel()):
                    self.fail("structure failure must precede first row")
            self.assertEqual(error.exception.code, code)

    def test_batch_late_file_structure_error_exposes_no_valid_prefix(self):
        for bad in (b"h\nx,y", b"h\nx\n\n", b'h\nx\n"open'):
            with self.subTest(bad=bad), self.assertRaises(InputReadError):
                with CsvReader().stream_many((self.snap(), self.snap(bad, "b")), Cancel()):
                    self.fail("first valid file was exposed")

    def test_cancel_during_preflight_exposes_no_rows(self):
        cancel = Cancel()
        original = CsvRecordStream.__next__
        def cancelling(rows):
            result = original(rows)
            cancel.is_cancelled = True
            return result
        with patch.object(CsvRecordStream, "__next__", cancelling), self.assertRaises(ReadCancelled):
            with CsvReader().stream(self.snap(), cancel):
                self.fail("cancelled preflight entered")

    def test_batch_cancel_between_files_exposes_no_streams(self):
        cancel = Cancel()
        original = CsvRecordStream.__next__
        def cancelling(rows):
            result = original(rows)
            if rows.snapshot.source_id == "b":
                cancel.is_cancelled = True
            return result
        with patch.object(CsvRecordStream, "__next__", cancelling), self.assertRaises(ReadCancelled):
            with CsvReader().stream_many((self.snap(), self.snap(name="b")), cancel):
                self.fail("cancelled batch entered")

    def test_cancel_during_batch_consumption_and_cleanup(self):
        cancel = Cancel()
        with CsvReader().stream_many((self.snap(), self.snap(name="b")), cancel) as streams:
            next(streams[0])
            cancel.is_cancelled = True
            with self.assertRaises(ReadCancelled):
                next(streams[1])
            self.assertFalse(any(s.completed for s in streams))
        for stream in streams:
            with self.assertRaises(ValueError):
                next(stream)

    def test_cancel_before_batch_and_budget_reusable_after_failure(self):
        reader = CsvReader(InputLimits(max_records=2))
        cancel = Cancel()
        cancel.is_cancelled = True
        with self.assertRaises(ReadCancelled):
            with reader.stream_many((self.snap(),), cancel):
                self.fail("cancelled")
        with self.assertRaises(InputReadError):
            with reader.stream_many((self.snap(), self.snap(name="b")), Cancel()):
                self.fail("excess")
        with reader.stream_many((self.snap(),), Cancel()) as streams:
            self.assertEqual(len(tuple(streams[0])), 2)

    def test_batch_identity_count_and_size_guards(self):
        for snaps, limits in (((), InputLimits()),
                              ((self.snap(), self.snap()), InputLimits()),
                              ((self.snap(), self.snap(name="b")), InputLimits(max_files=1)),
                              ((self.snap(), self.snap(name="b")), InputLimits(max_bytes=8))):
            with self.subTest(snaps=snaps), self.assertRaises(ValueError):
                with CsvReader(limits).stream_many(snaps, Cancel()):
                    self.fail("invalid batch")

    def test_preflight_retains_no_records_or_full_text(self):
        snap = self.snap(b"h\n" + b"x\n" * 10_000)
        with patch("csv_automation.reading.StrictDecoder.decode_detailed", side_effect=AssertionError), \
             patch("csv_automation.reading.io.StringIO", side_effect=AssertionError), \
             patch("pathlib.Path.open", side_effect=AssertionError):
            with CsvReader().stream_many((snap,), Cancel()) as streams:
                self.assertEqual(streams[0].record_count, 10_000)
                self.assertEqual(sum(1 for _ in streams[0]), 10_000)

    def test_diagnostic_stage_and_record_order(self):
        cases = ((b'h\nx,y\n"bad', "csv_structure"),
                 (b"h,h\na,b\nc", "header"),
                 (b"h\nx,y\nz", "row_width"),
                 (b"h\nx\ny,z", "record_limit"),
                 (b"h\nx,y\n\x00", "nul"))
        for content, expected in cases:
            with self.subTest(content=content), self.assertRaises(InputReadError) as error:
                with CsvReader(InputLimits(max_records=1)).stream(self.snap(content), Cancel()):
                    self.fail("error expected")
            self.assertEqual(error.exception.code, expected)

    def test_diagnostic_file_order_precedes_later_files_encoding_error(self):
        snaps = (self.snap(b"h\nx,y"), self.snap(b"h\n\x81", "b"))
        with self.assertRaises(InputReadError) as error:
            with CsvReader().stream_many(snaps, Cancel()):
                self.fail("bad batch entered")
        self.assertEqual((error.exception.source_id, error.exception.code), ("a", "row_width"))

    def test_failed_batch_preflight_closes_all_created_buffers(self):
        import csv_automation.reading as reading
        original = reading._SnapshotBytes
        buffers = []
        def tracked(*args):
            raw = original(*args)
            buffers.append(raw)
            return raw
        with patch.object(reading, "_SnapshotBytes", tracked), self.assertRaises(InputReadError):
            with CsvReader().stream_many((self.snap(), self.snap(b"h\nx,y", "b")), Cancel()):
                self.fail("bad batch entered")
        self.assertEqual(len(buffers), 2)
        self.assertTrue(all(raw.closed for raw in buffers))
