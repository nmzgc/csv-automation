"""stat/fstatの時刻差と、各API内の変更検出をOS非依存に再現する。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import csv_automation.reading as reading
from csv_automation.state import InputRequest


class Cancel:
    is_cancelled = False


class AcquisitionMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def request(self, name="a", content=b"h\nx\n"):
        path = self.root / (name + ".csv")
        with path.open("xb") as stream:
            stream.write(content)
        return InputRequest(name, path)

    def metadata(self, info, **changes):
        names = ("st_mode", "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        values = {name: getattr(info, name) for name in names}
        values.update(changes)
        return SimpleNamespace(**values)

    def test_unchanged_file_accepts_stat_fstat_ctime_difference(self):
        request = self.request()
        before = request.path.read_bytes()
        original_fstat = reading.os.fstat
        # 利用者のWindows実機で観測された差（1,005,400ns）を固定注入する。
        fd_ctime = request.path.stat().st_ctime_ns + 1_005_400
        def different_ctime(fd):
            return self.metadata(original_fstat(fd), st_ctime_ns=fd_ctime)
        with patch.object(reading.os, "fstat", side_effect=different_ctime) as calls:
            outcome = reading.SnapshotAcquirer().acquire((request,), Cancel())
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(outcome.diagnostics.total_errors, 0)
        self.assertEqual(outcome.snapshots[0].content, before)
        self.assertEqual(request.path.read_bytes(), before)

    def test_growth_budget_is_reached_despite_cross_api_ctime_difference(self):
        request = self.request(content=b"12345")
        original_open, original_fstat = reading._open_readonly, reading.os.fstat
        fd_ctime = request.path.stat().st_ctime_ns + 1_005_400
        sizes = []
        class GrownRead:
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
                # 実ファイルを変更せず、増大後の読込結果だけを注入する。
                return b"1" * size
        with patch.object(reading, "_open_readonly", side_effect=lambda path: GrownRead()), \
             patch.object(reading.os, "fstat", side_effect=lambda fd: self.metadata(
                 original_fstat(fd), st_ctime_ns=fd_ctime)):
            outcome = reading.SnapshotAcquirer(limits=reading.InputLimits(max_bytes=5)).acquire(
                (request,), Cancel())
        self.assertEqual(sizes, [6])
        self.assertEqual(outcome.snapshots, ())
        self.assertEqual(outcome.diagnostics.errors[0].code, "byte_limit")
        self.assertEqual(request.path.read_bytes(), b"12345")

    def test_cross_api_identity_size_and_mtime_mismatch_still_rejected(self):
        request = self.request()
        original_fstat = reading.os.fstat
        for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns"):
            def changed(fd):
                info = original_fstat(fd)
                return self.metadata(info, **{field: getattr(info, field) + 1})
            with self.subTest(field=field), patch.object(reading.os, "fstat", side_effect=changed) as calls:
                outcome = reading.SnapshotAcquirer().acquire((request,), Cancel())
            self.assertEqual(calls.call_count, 1)  # 読込前に拒否。
            self.assertEqual(outcome.snapshots, ())
            self.assertEqual(outcome.diagnostics.errors[0].code, "changed")

    def test_fstat_before_after_detects_each_field_including_ctime(self):
        request = self.request()
        original_fstat = reading.os.fstat
        fd_ctime = request.path.stat().st_ctime_ns + 1_005_400
        for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns"):
            count = 0
            def changed_after(fd):
                nonlocal count
                count += 1
                info = self.metadata(original_fstat(fd), st_ctime_ns=fd_ctime)
                return self.metadata(info, **{field: getattr(info, field) + 1}) if count == 2 else info
            with self.subTest(field=field), patch.object(reading.os, "fstat", side_effect=changed_after):
                outcome = reading.SnapshotAcquirer().acquire((request,), Cancel())
            self.assertEqual(count, 2)  # 横断ctime差ではなく、読込後の差で拒否。
            self.assertEqual(outcome.snapshots, ())
            self.assertEqual(outcome.diagnostics.errors[0].code, "changed")

    def test_path_stat_ctime_changes_after_read_or_at_batch_end_still_rejected(self):
        request = self.request()
        original_fingerprint = reading._fingerprint
        # 1:path事前、2:fd事前、3:fd事後、4:path事後、5:バッチ末尾path。
        for changed_call in (4, 5):
            count = 0
            def changed(info):
                nonlocal count
                count += 1
                value = original_fingerprint(info)
                return value[:-1] + (value[-1] + 1,) if count == changed_call else value
            with self.subTest(changed_call=changed_call), \
                 patch.object(reading, "_fingerprint", side_effect=changed):
                outcome = reading.SnapshotAcquirer().acquire((request,), Cancel())
            self.assertEqual(count, changed_call)
            self.assertEqual(outcome.snapshots, ())
            self.assertEqual(outcome.diagnostics.errors[0].code, "changed")

    def test_second_file_fstat_change_discards_whole_batch(self):
        requests = (self.request(), self.request("b"))
        original_fstat = reading.os.fstat
        count = 0
        def changed(fd):
            nonlocal count
            count += 1
            info = original_fstat(fd)
            return self.metadata(info, st_ctime_ns=info.st_ctime_ns + 1) if count == 4 else info
        with patch.object(reading.os, "fstat", side_effect=changed):
            outcome = reading.SnapshotAcquirer().acquire(requests, Cancel())
        self.assertEqual(count, 4)
        self.assertEqual(outcome.snapshots, ())
        self.assertEqual(outcome.diagnostics.errors[0].code, "changed")
        self.assertIn(str(requests[1].path), outcome.diagnostics.errors[0].message)
