"""P2レビュー：互換APIとストリームの同値性・寿命・メモリ構造を検証する。"""

import codecs
from pathlib import Path
import unittest
from unittest.mock import patch

from csv_automation.contracts import Encoding, InputSnapshot
from csv_automation.reading import CsvReader, InputLimits, InputReadError, ReadCancelled, StrictDecoder


class Cancel:
    is_cancelled = False


class ReadingReviewTests(unittest.TestCase):
    def snapshot(self, content, encoding=Encoding.AUTO):
        return InputSnapshot("a", Path.cwd() / "unused.csv", content, encoding)

    def test_stream_matches_materialized_values_and_tracking(self):
        text = 'a,b\r\n001,"x,y\r\nz"\n002,"a""b"\r\n003,"c\rd"'
        for codec in ("utf-8", "cp932"):
            snap = self.snapshot(text.encode(codec))
            expected = CsvReader().read(snap, Cancel())
            with CsvReader().stream(snap, Cancel()) as stream:
                self.assertEqual(stream.headers, expected.headers)
                self.assertEqual(stream.encoding, expected.decoded.encoding)
                self.assertIs(stream.snapshot, snap)
                self.assertFalse(stream.completed)
                self.assertEqual(tuple(stream), expected.records)
                self.assertTrue(stream.completed)

    def test_no_full_text_decode_or_stringio_in_stream(self):
        snap = self.snapshot(b"a\n01\n02\n")
        with patch.object(StrictDecoder, "decode_detailed", side_effect=AssertionError("full text")), \
             patch("csv_automation.reading.io.StringIO", side_effect=AssertionError("copy")):
            with CsvReader().stream(snap, Cancel()) as stream:
                self.assertEqual(tuple(r.values for r in stream), (("01",), ("02",)))

    def test_legacy_api_retains_decoded_text_without_stringio(self):
        snap = self.snapshot(b"a\r\n01\r\n")
        with patch("csv_automation.reading.io.StringIO", side_effect=AssertionError("copy")):
            result = CsvReader().read(snap, Cancel())
        self.assertEqual(result.decoded.text, "a\r\n01\r\n")
        self.assertIs(type(result.records), tuple)

    def test_early_close_is_not_completion_and_closes_iterator(self):
        with CsvReader().stream(self.snapshot(b"a\n01\n02"), Cancel()) as stream:
            self.assertEqual(next(stream).values, ("01",))
        self.assertFalse(stream.completed)
        with self.assertRaises(ValueError):
            next(stream)

    def test_error_in_late_record_never_completes_stream(self):
        # N-2で検出時点を強化：正常な先頭行も利用側へ供給しない。
        with self.assertRaises(InputReadError) as error:
            with CsvReader().stream(self.snapshot(b"a\n01\n02,03"), Cancel()):
                self.fail("後半の構造不正はコンテキスト開始前に拒否する")
        self.assertEqual(error.exception.code, "row_width")
        self.assertEqual((error.exception.record, error.exception.physical_lines), (2, (3, 3)))

    def test_nul_and_late_bad_bytes_rejected_before_first_record(self):
        for content in (b"a\n01\n\x00", b"a\n01\n\x81"):
            with self.subTest(content=content), self.assertRaises(InputReadError):
                with CsvReader().stream(self.snapshot(content), Cancel()):
                    self.fail("invalid whole file must not enter stream")

    def test_auto_chooses_full_file_encoding_before_yielding(self):
        snap = self.snapshot(b"a\n01\n" + "日".encode("cp932"))
        with CsvReader().stream(snap, Cancel()) as stream:
            self.assertEqual(stream.encoding, Encoding.CP932)
            self.assertEqual(tuple(r.values for r in stream), (("01",), ("日",)))

    def test_cancel_during_consumption_never_completes(self):
        cancel = Cancel()
        with CsvReader().stream(self.snapshot(b"a\n01\n02"), cancel) as stream:
            next(stream)
            cancel.is_cancelled = True
            with self.assertRaises(ReadCancelled):
                next(stream)
            self.assertFalse(stream.completed)

    def test_chunk_edges_for_crlf_quotes_and_multibyte(self):
        text = '列,説明\r\n001,"日\r\n本"\r\n002,"a""b"'
        for size in (1, 2, 3, 7):
            for codec in ("utf-8", "cp932"):
                with self.subTest(size=size, codec=codec), \
                     patch("csv_automation.reading._CHUNK_SIZE", size):
                    snap = self.snapshot(text.encode(codec))
                    expected = CsvReader().read(snap, Cancel())
                    with CsvReader().stream(snap, Cancel()) as stream:
                        self.assertEqual(tuple(stream), expected.records)

    def test_stream_enforces_same_limits(self):
        for content, limits in ((b"h\na\nb", InputLimits(max_records=1)),
                                (b"h\n123456", InputLimits(max_field_chars=5)),
                                (b"h,j\na,b", InputLimits(max_columns=1)),
                                (b"h\na", InputLimits(max_bytes=2))):
            with self.subTest(content=content), self.assertRaises(InputReadError):
                with CsvReader(limits).stream(self.snapshot(content), Cancel()) as stream:
                    tuple(stream)

    def test_empty_header_only_and_final_newline(self):
        with self.assertRaises(InputReadError):
            with CsvReader().stream(self.snapshot(b""), Cancel()):
                pass
        for content in (b"h", b"h\n", b"h\r\n"):
            with CsvReader().stream(self.snapshot(content), Cancel()) as stream:
                self.assertEqual(tuple(stream), ())
                self.assertTrue(stream.completed)

    def test_stream_replays_fixed_bytes_without_opening_source_file(self):
        snap = self.snapshot(b"h\n01\n")
        with patch("pathlib.Path.open", side_effect=AssertionError("reread")):
            for _ in range(2):
                with CsvReader().stream(snap, Cancel()) as stream:
                    self.assertEqual(next(stream).values, ("01",))

    def test_cp932_special_bytes_are_explicit_windows_compatibility_mappings(self):
        expected = {0x80: "\u0080", 0xA0: "\uf8f0", 0xFD: "\uf8f1", 0xFE: "\uf8f2", 0xFF: "\uf8f3"}
        for byte, char in expected.items():
            self.assertEqual(bytes([byte]).decode("cp932", errors="strict"), char)
            for encoding in (Encoding.AUTO, Encoding.CP932):
                snap = self.snapshot(b"h\n" + bytes([byte]), encoding)
                self.assertEqual(StrictDecoder().decode(snap, Cancel()), "h\n" + char)
                with CsvReader().stream(snap, Cancel()) as stream:
                    self.assertEqual(next(stream).values, (char,))

    def test_cp932_user_defined_and_vendor_characters_are_preserved(self):
        text = "日本語ｶﾅ①髙﨑\ue000\ue757"
        content = text.encode("cp932", errors="strict")
        for encoding in (Encoding.AUTO, Encoding.CP932):
            snap = self.snapshot(b"h\n" + content, encoding)
            self.assertEqual(StrictDecoder().decode(snap, Cancel()), "h\n" + text)
            with CsvReader().stream(snap, Cancel()) as stream:
                self.assertEqual(next(stream).values, (text,))

    def test_cp932_rejects_undefined_incomplete_and_nul_in_both_modes(self):
        for content in (b"\x81", b"\x81\x7f", b"\x85\x40", b"\x00"):
            for encoding in (Encoding.AUTO, Encoding.CP932):
                snap = self.snapshot(b"h\n" + content, encoding)
                with self.subTest(content=content, encoding=encoding), self.assertRaises(InputReadError):
                    StrictDecoder().decode(snap, Cancel())
                with self.assertRaises(InputReadError):
                    with CsvReader().stream(snap, Cancel()):
                        pass

    def test_special_byte_as_valid_trail_is_not_rejected(self):
        for pair in (b"\x81\x80", b"\x81\xa0", b"\xf0\x80", b"\xf9\xfc"):
            for encoding in (Encoding.AUTO, Encoding.CP932):
                text = pair.decode("cp932", errors="strict")
                self.assertEqual(StrictDecoder().decode(self.snapshot(pair, encoding), Cancel()), text)

    def test_all_cp932_user_defined_positions_are_preserved(self):
        decoder = StrictDecoder()
        count = 0
        for lead in range(0xF0, 0xFA):
            for trail in range(0x40, 0xFD):
                if trail == 0x7F:
                    continue
                pair = bytes((lead, trail))
                expected = pair.decode("cp932", errors="strict")
                self.assertTrue(0xE000 <= ord(expected) <= 0xE757)
                for encoding in (Encoding.AUTO, Encoding.CP932):
                    snap = self.snapshot(pair, encoding)
                    self.assertEqual(decoder.decode(snap, Cancel()), expected)
                    self.assertEqual(decoder.inspect(snap, Cancel()), Encoding.CP932)
                count += 1
        self.assertEqual(count, 1880)

    def test_bom_matrix_stream_matches_existing_decoder(self):
        for bom in (b"", codecs.BOM_UTF8):
            for encoding in (Encoding.AUTO, Encoding.UTF8, Encoding.UTF8_BOM):
                snap = self.snapshot(bom + "列\n値".encode(), encoding)
                with CsvReader().stream(snap, Cancel()) as stream:
                    self.assertEqual(stream.headers, ("列",))
                    self.assertEqual(tuple(r.values for r in stream), (("値",),))
        for encoding in Encoding:
            for bom in (codecs.BOM_UTF16_LE, codecs.BOM_UTF32_BE):
                with self.assertRaises(InputReadError):
                    with CsvReader().stream(self.snapshot(bom + b"x", encoding), Cancel()):
                        pass
        with self.assertRaises(InputReadError):
            with CsvReader().stream(self.snapshot(codecs.BOM_UTF8 + b"h\nx", Encoding.CP932), Cancel()):
                pass
