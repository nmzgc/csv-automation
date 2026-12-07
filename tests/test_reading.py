"""仕様に基づく取得・読み込み受け入れ試験。作業用ファイルだけを生成する。"""

import codecs
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from csv_automation.contracts import Encoding, InputSnapshot
from csv_automation.state import AcquisitionMode, Controller, InputRequest, State
from csv_automation.reading import (
    CsvReader, DecodedInput, InputLimits, InputReadError, ReadCancelled, SnapshotAcquirer, StrictDecoder,
)


class Flag:
    is_cancelled = False


class ReadingTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cancel = Flag()

    def file(self, source_id="a", content=b"h\r\n001\r\n"):
        path = self.root / f"{source_id}.csv"
        path.write_bytes(content)
        return InputRequest(source_id, path)

    def snap(self, content=b"h\n001", encoding=Encoding.AUTO, source_id="a"):
        return InputSnapshot(source_id, self.root / f"{source_id}.csv", content, encoding)

    def test_default_limits_and_invalid_limits(self):
        limits = InputLimits()
        self.assertEqual((limits.max_files, limits.max_bytes, limits.max_records,
                          limits.max_columns, limits.max_field_chars),
                         (100, 100_000_000, 500_000, 100, 32_767))
        for field, value in (("max_files", 101), ("max_bytes", 100_000_001),
                             ("max_records", 500_001), ("max_columns", 101),
                             ("max_field_chars", 32_768), ("max_bytes", True),
                             ("max_files", 0)):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                replace(limits, **{field: value})

    def test_acquisition_preserves_original_and_fixed_bytes(self):
        request = self.file()
        original = request.path.read_bytes()
        outcome = SnapshotAcquirer().acquire((request,), self.cancel)
        self.assertEqual(outcome.diagnostics.total_errors, 0)
        self.assertEqual(outcome.snapshots[0].content, original)
        self.assertEqual(request.path.read_bytes(), original)
        self.assertEqual(outcome.snapshots[0].path, request.path)
        # 以後は固定bytesを利用するため原本を変更しても読み込み結果は不変。
        request.path.write_bytes(b"changed test fixture")
        self.assertEqual(CsvReader().read(outcome.snapshots[0], self.cancel).records[0].values,
                         ("001",))

    def test_missing_second_file_returns_no_partial_snapshots(self):
        request = self.file()
        missing = InputRequest("b", self.root / "missing.csv")
        outcome = SnapshotAcquirer().acquire((request, missing), self.cancel)
        self.assertEqual(outcome.snapshots, ())
        self.assertEqual(outcome.diagnostics.total_errors, 1)
        issue = outcome.diagnostics.errors[0]
        self.assertIsNone(issue.source)
        self.assertIn("b", issue.message)
        self.assertIn(str(missing.path), issue.message)

    def test_exact_byte_limit_and_one_over_are_checked_before_open(self):
        request = self.file(content=b"12345")
        reader = SnapshotAcquirer(limits=InputLimits(max_bytes=5))
        self.assertEqual(reader.acquire((request,), self.cancel).snapshots[0].content, b"12345")
        request.path.write_bytes(b"123456")
        with patch("csv_automation.reading._open_readonly") as opened:
            outcome = reader.acquire((request,), self.cancel)
        opened.assert_not_called()
        self.assertEqual(outcome.snapshots, ())
        self.assertEqual(outcome.diagnostics.errors[0].code, "byte_limit")

    def test_all_file_sizes_are_checked_before_reading_any_file(self):
        requests = (self.file("a", b"123"), self.file("b", b"456"))
        with patch("csv_automation.reading._open_readonly") as opened:
            outcome = SnapshotAcquirer(limits=InputLimits(max_bytes=5)).acquire(requests, self.cancel)
        opened.assert_not_called()
        self.assertEqual(outcome.snapshots, ())

    def test_file_count_boundary_and_duplicate_requests(self):
        requests = tuple(self.file(str(i), b"") for i in range(100))
        self.assertEqual(len(SnapshotAcquirer().acquire(requests, self.cancel).snapshots), 100)
        too_many = requests + (InputRequest("extra", self.root / "extra.csv"),)
        with patch("csv_automation.reading._open_readonly") as opened:
            result = SnapshotAcquirer().acquire(too_many, self.cancel)
        opened.assert_not_called()
        self.assertEqual(result.diagnostics.errors[0].code, "file_limit")
        for pair in ((requests[0], requests[0]),
                     (requests[0], InputRequest("other", requests[0].path))):
            with self.subTest(pair=pair):
                self.assertEqual(SnapshotAcquirer().acquire(pair, self.cancel).snapshots, ())

    def test_mode_budget_counts_only_retained_inputs(self):
        old = self.snap(b"1234")
        b = self.file("b", b"12")
        limits = InputLimits(max_bytes=5)
        added = SnapshotAcquirer((old,), limits=limits).acquire((b,), self.cancel)
        self.assertEqual(added.diagnostics.errors[0].code, "byte_limit")
        a = self.file("a", b"12345")
        reloaded = SnapshotAcquirer((old,), AcquisitionMode.RELOAD, limits).acquire((a,), self.cancel)
        self.assertEqual(reloaded.snapshots[0].content, b"12345")
        replaced = SnapshotAcquirer((old,), AcquisitionMode.REPLACE_ALL, limits).acquire((b,), self.cancel)
        self.assertEqual(len(replaced.snapshots), 1)
        self.assertEqual(old.content, b"1234")

    def test_reload_requires_existing_identity_and_path(self):
        old = self.snap()
        b = self.file("b")
        result = SnapshotAcquirer((old,), AcquisitionMode.RELOAD).acquire((b,), self.cancel)
        self.assertEqual(result.snapshots, ())
        self.assertEqual(result.diagnostics.errors[0].code, "request")

    def test_empty_requests_and_directory_are_errors(self):
        for requests in ((), (InputRequest("a", self.root),)):
            with self.subTest(requests=requests):
                result = SnapshotAcquirer().acquire(requests, self.cancel)
                self.assertEqual(result.snapshots, ())
                self.assertEqual(result.diagnostics.total_errors, 1)

    def test_unresolved_symlink_does_not_silently_change_request_path(self):
        request = self.file()
        link = self.root / "link.csv"
        try:
            link.symlink_to(request.path)
        except OSError:
            self.skipTest("symlink creation unavailable")
        result = SnapshotAcquirer().acquire((InputRequest("a", link),), self.cancel)
        self.assertEqual(result.diagnostics.errors[0].code, "path_not_resolved")

    def test_cancel_before_acquisition_opens_nothing(self):
        request = self.file()
        self.cancel.is_cancelled = True
        with patch("csv_automation.reading._open_readonly") as opened:
            with self.assertRaises(ReadCancelled):
                SnapshotAcquirer().acquire((request,), self.cancel)
        opened.assert_not_called()

    def test_read_is_bounded_and_cancel_mid_read_returns_no_success(self):
        import csv_automation.reading as reading
        request = self.file(content=b"123456")
        original_open = reading._open_readonly
        sizes = []
        class Wrapper:
            def __init__(inner):
                inner.stream = original_open(request.path)
            def __enter__(inner):
                return inner
            def __exit__(inner, *args):
                inner.stream.close()
            def fileno(inner):
                return inner.stream.fileno()
            def read(inner, size):
                sizes.append(size)
                data = inner.stream.read(size)
                self.cancel.is_cancelled = True
                return data
        with patch("csv_automation.reading._open_readonly", side_effect=lambda path: Wrapper()), \
             patch("csv_automation.reading._CHUNK_SIZE", 2):
            with self.assertRaises(ReadCancelled):
                SnapshotAcquirer().acquire((request,), self.cancel)
        self.assertEqual(sizes, [2])

    def test_growth_after_preflight_reads_at_most_budget_plus_one(self):
        import csv_automation.reading as reading
        request = self.file(content=b"12345")
        original_open = reading._open_readonly
        sizes = []
        class Growing:
            def __init__(inner):
                inner.stream = original_open(request.path)
            def __enter__(inner):
                return inner
            def __exit__(inner, *args):
                inner.stream.close()
            def fileno(inner):
                return inner.stream.fileno()
            def read(inner, size):
                sizes.append(size)
                # 読込中に原本が増大する外部操作を作業用ファイルで再現。
                with request.path.open("ab") as f:
                    f.write(b"x" * 20)
                return inner.stream.read(size)
        with patch("csv_automation.reading._open_readonly", side_effect=lambda path: Growing()):
            result = SnapshotAcquirer(limits=InputLimits(max_bytes=5)).acquire((request,), self.cancel)
        self.assertEqual(sizes, [6])
        self.assertEqual(result.snapshots, ())
        self.assertEqual(result.diagnostics.errors[0].code, "byte_limit")

    def test_change_after_read_is_rejected_even_at_same_size(self):
        import csv_automation.reading as reading
        request = self.file()
        original_fingerprint = reading._fingerprint
        calls = 0
        def changed(info):
            nonlocal calls
            calls += 1
            value = original_fingerprint(info)
            return value if calls < 3 else value[:-1] + (value[-1] + 1,)
        with patch("csv_automation.reading._fingerprint", side_effect=changed):
            result = SnapshotAcquirer().acquire((request,), self.cancel)
        self.assertEqual(result.snapshots, ())
        self.assertEqual(result.diagnostics.errors[0].code, "changed")

    def test_permission_failure_is_diagnostic_and_controller_recovers(self):
        request = self.file()
        c = Controller()
        token = c.begin_acquisition((request,))
        with patch("csv_automation.reading._open_readonly", side_effect=PermissionError()):
            outcome = SnapshotAcquirer().acquire((request,), token.cancel)
        c.finish_acquisition(token, outcome.snapshots, outcome.diagnostics)
        self.assertEqual(c.view.state, State.EMPTY)
        self.assertTrue(c.request_close())

    def test_decoder_bom_and_manual_encoding_matrix(self):
        decoder = StrictDecoder()
        for bom in (b"", codecs.BOM_UTF8):
            for encoding in (Encoding.AUTO, Encoding.UTF8, Encoding.UTF8_BOM):
                with self.subTest(bom=bom, encoding=encoding):
                    snap = self.snap(bom + "列\n001".encode(), encoding)
                    decoded = decoder.decode_detailed(snap, self.cancel)
                    self.assertEqual(decoded.text, "列\n001")
                    self.assertIs(decoded.snapshot, snap)
                    self.assertEqual(decoder.decode(snap, self.cancel), decoded.text)
                    self.assertEqual(decoded.encoding, Encoding.UTF8_BOM if bom else Encoding.UTF8)
                    with self.assertRaises(FrozenInstanceError):
                        decoded.text = "changed"
        for encoding in (Encoding.AUTO, Encoding.CP932):
            self.assertEqual(decoder.decode(self.snap("列\n日本語".encode("cp932"), encoding),
                                            self.cancel), "列\n日本語")

    def test_unsupported_boms_and_cp932_conflict_are_rejected(self):
        for bom in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE,
                    codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE):
            for encoding in Encoding:
                with self.subTest(bom=bom, encoding=encoding), self.assertRaises(InputReadError):
                    StrictDecoder().decode(self.snap(bom + b"x", encoding), self.cancel)
        with self.assertRaises(InputReadError) as error:
            StrictDecoder().decode(self.snap(codecs.BOM_UTF8 + b"a", Encoding.CP932), self.cancel)
        self.assertEqual(error.exception.code, "encoding_conflict")

    def test_manual_failure_does_not_fallback_and_bad_tail_is_seen(self):
        content = b"h\n" + b"a" * 100 + "日".encode("cp932")
        with self.assertRaises(InputReadError):
            StrictDecoder().decode(self.snap(content, Encoding.UTF8), self.cancel)
        with self.assertRaises(InputReadError):
            StrictDecoder().decode(self.snap(b"h\n\x81"), self.cancel)

    def test_nul_is_full_file_error_and_internal_bom_is_preserved(self):
        for content in (b"h\x00\na", b'h\n"a\x00"', b"h,unused\nx,\x00"):
            with self.subTest(content=content), self.assertRaises(InputReadError) as error:
                StrictDecoder().decode(self.snap(content), self.cancel)
            self.assertEqual(error.exception.code, "nul")
        text = "h\n\ufeffvalue"
        self.assertEqual(StrictDecoder().decode(self.snap(codecs.BOM_UTF8 + text.encode()), self.cancel), text)

    def test_decode_checks_cancel_during_blocks_and_at_completion(self):
        class Cancels:
            calls = 0
            @property
            def is_cancelled(inner):
                inner.calls += 1
                return inner.calls >= 3
        with patch("csv_automation.reading._CHUNK_SIZE", 2), self.assertRaises(ReadCancelled):
            StrictDecoder().decode(self.snap(b"h\nabcdef"), Cancels())

    def test_csv_valid_quotes_newlines_and_record_provenance(self):
        text = 'code,note\r\n001,"a,b\r\nc"\r\n002,"a""b"'
        result = CsvReader().read(self.snap(text.encode()), self.cancel)
        self.assertEqual(result.headers, ("code", "note"))
        self.assertEqual(result.records[0].values, ("001", "a,b\r\nc"))
        self.assertEqual(result.records[1].values, ("002", 'a"b'))
        self.assertEqual(result.records[0].source.record, 1)
        self.assertEqual(result.records[0].source.physical_lines, (2, 3))
        self.assertEqual(result.records[1].source.physical_lines, (4, 4))

    def test_csv_rejects_invalid_structure(self):
        for text in ('h\na"b', 'h\n"a" ', 'h\n"a"x', 'h\n"unclosed',
                     'h\ra', 'h\n\n', 'h\na,b', 'h,j\na', ',h\na,b',
                     'h,h\na,b', ' \na', ''):
            with self.subTest(text=text), self.assertRaises(InputReadError):
                CsvReader().read(self.snap(text.encode()), self.cancel)

    def test_csv_field_column_and_record_limits(self):
        for text, limits in (("h\n12345", InputLimits(max_field_chars=5)),
                             ("h,j\na,b", InputLimits(max_columns=2)),
                             ("h\na\nb", InputLimits(max_records=2))):
            self.assertTrue(CsvReader(limits).read(self.snap(text.encode()), self.cancel).records)
        for text, limits in (("h\n123456", InputLimits(max_field_chars=5)),
                             ("h,j,k\na,b,c", InputLimits(max_columns=2)),
                             ("h\na\nb\nc", InputLimits(max_records=2))):
            with self.subTest(text=text), self.assertRaises(InputReadError):
                CsvReader(limits).read(self.snap(text.encode()), self.cancel)

    def test_csv_real_field_limit_includes_escaped_quotes(self):
        for value in ("x" * 32_767, '"' * 32_767):
            quoted = '"' + value.replace('"', '""') + '"'
            self.assertEqual(CsvReader().read(self.snap(("h\n" + quoted).encode()), self.cancel)
                             .records[0].values, (value,))
        with self.assertRaises(InputReadError):
            CsvReader().read(self.snap(b"h\n" + b"x" * 32_768), self.cancel)

    def test_header_only_is_zero_and_final_newline_is_not_empty_record(self):
        for text in ("h", "h\n", "h\r\n"):
            self.assertEqual(CsvReader().read(self.snap(text.encode()), self.cancel).records, ())
        self.assertEqual(len(CsvReader().read(self.snap(b"h\nx\n"), self.cancel).records), 1)

    def test_batch_total_record_limit_and_no_partial_return(self):
        reader = CsvReader(InputLimits(max_records=2))
        snapshots = (self.snap(b"h\na"), self.snap(b"h\nb", source_id="b"))
        self.assertEqual(sum(len(r.records) for r in reader.read_many(snapshots, self.cancel)), 2)
        with self.assertRaises(InputReadError) as error:
            reader.read_many((snapshots[0], self.snap(b"h\nb\nc", source_id="b")), self.cancel)
        self.assertEqual(error.exception.source_id, "b")

    def test_cancel_during_structure_scan(self):
        class Cancels:
            calls = 0
            @property
            def is_cancelled(inner):
                inner.calls += 1
                return inner.calls > 3
        snap = self.snap(b"h\nabcdef")
        with patch.object(StrictDecoder, "decode_detailed", return_value=DecodedInput(
                snap, "h\nabcdef", Encoding.UTF8)), \
             patch("csv_automation.reading._CHECK_INTERVAL", 2), self.assertRaises(ReadCancelled):
            CsvReader().read(snap, Cancels())

    def test_error_has_file_identity_without_fabricated_row_or_csv_value(self):
        snap = self.snap(b"secret-value\x00")
        with self.assertRaises(InputReadError) as caught:
            StrictDecoder().decode(snap, self.cancel)
        error = caught.exception
        self.assertEqual((error.source_id, error.path), (snap.source_id, snap.path))
        self.assertIsNone(error.record)
        self.assertIsNone(error.diagnostics.errors[0].source)
        self.assertNotIn("secret-value", str(error))


    def test_multibyte_characters_survive_one_byte_decode_blocks(self):
        text = "列\r\n日本語"
        with patch("csv_automation.reading._CHUNK_SIZE", 1):
            for codec in ("utf-8", "cp932"):
                with self.subTest(codec=codec):
                    self.assertEqual(StrictDecoder().decode(self.snap(text.encode(codec)), self.cancel), text)

    def test_utf8_bom_prevents_fallback_when_body_is_cp932(self):
        with self.assertRaises(InputReadError) as caught:
            StrictDecoder().decode(self.snap(codecs.BOM_UTF8 + "日".encode("cp932")), self.cancel)
        self.assertEqual(caught.exception.code, "decode")

    def test_failure_after_first_file_was_read_discards_entire_operation(self):
        import csv_automation.reading as reading
        a, b = self.file("a"), self.file("b")
        original_open = reading._open_readonly
        def open_or_fail(path):
            if path == b.path:
                raise PermissionError()
            return original_open(path)
        with patch("csv_automation.reading._open_readonly", side_effect=open_or_fail):
            result = SnapshotAcquirer().acquire((a, b), self.cancel)
        self.assertEqual(result.snapshots, ())
        self.assertEqual(result.diagnostics.total_errors, 1)
        self.assertIn(str(b.path), result.diagnostics.errors[0].message)

    def test_unexpected_worker_exception_is_not_misreported_as_input_error(self):
        request = self.file()
        with patch("csv_automation.reading._open_readonly", side_effect=RuntimeError("worker")):
            with self.assertRaises(RuntimeError):
                SnapshotAcquirer().acquire((request,), self.cancel)

    def test_cancelled_acquisition_releases_controller_and_preserves_old_input(self):
        c = Controller()
        a = self.file("a")
        token = c.begin_acquisition((a,))
        result = SnapshotAcquirer().acquire((a,), token.cancel)
        c.finish_acquisition(token, result.snapshots)
        before = c.view.inputs
        b = self.file("b")
        token = c.begin_acquisition((b,))
        c.request_close()
        with self.assertRaises(ReadCancelled):
            SnapshotAcquirer(before).acquire((b,), token.cancel)
        c.finish_acquisition(token)
        self.assertTrue(c.view.closed)
        self.assertEqual(c.view.inputs, before)

    def test_read_many_rejects_duplicate_identity_and_total_bytes_before_decode(self):
        a = self.snap(b"h\na")
        with self.assertRaises(ValueError):
            CsvReader().read_many((a, a), self.cancel)
        with patch.object(StrictDecoder, "decode_detailed") as decode:
            with self.assertRaises(InputReadError):
                CsvReader(InputLimits(max_bytes=5)).read_many((a, self.snap(b"h\nb", source_id="b")),
                                                            self.cancel)
        decode.assert_not_called()

    def test_blank_values_and_spaces_are_preserved_for_later_type_validation(self):
        parsed = CsvReader().read(self.snap(b'code,n\n001,""\n 002 , \n'), self.cancel)
        self.assertEqual(tuple(r.values for r in parsed.records), (("001", ""), (" 002 ", " ")))

    def test_column_boundary_and_quoted_standalone_cr(self):
        headers = ",".join(f"c{i}" for i in range(100))
        row = ",".join("x" for _ in range(100))
        self.assertEqual(len(CsvReader().read(self.snap((headers + "\n" + row).encode()),
                                             self.cancel).headers), 100)
        with self.assertRaises(InputReadError):
            CsvReader().read(self.snap((headers + ",extra\n" + row + ",x").encode()), self.cancel)
        self.assertEqual(CsvReader().read(self.snap(b'h\n"a\rb"'), self.cancel)
                         .records[0].values, ("a\rb",))
