import unittest

from csv_automation.contracts import Diagnostics
from csv_automation.ports import AcquisitionOutcome, SaveOutcome
from csv_automation.state import failure
from test_contracts import snapshot


class PortContractTests(unittest.TestCase):
    def test_acquisition_failure_contains_no_partial_snapshots(self):
        diagnostic = failure("read", "取得失敗")
        self.assertEqual(AcquisitionOutcome(diagnostics=diagnostic).diagnostics, diagnostic)
        with self.assertRaises(ValueError):
            AcquisitionOutcome((snapshot(),), diagnostic)

    def test_acquisition_success_uses_immutable_snapshots(self):
        self.assertEqual(AcquisitionOutcome((snapshot(),)).snapshots, (snapshot(),))
        for snapshots, diagnostic in (([snapshot()], Diagnostics()),
                                      ((object(),), Diagnostics()), ((), None)):
            with self.subTest(snapshots=snapshots), self.assertRaises(ValueError):
                AcquisitionOutcome(snapshots, diagnostic)

    def test_save_success_can_have_post_commit_cleanup_warning(self):
        result = SaveOutcome(True, cleanup_warning="自前一時名の解除失敗")
        self.assertTrue(result.committed)
        self.assertEqual(result.diagnostics.total_errors, 0)

    def test_save_failure_is_separate_from_post_commit_cleanup(self):
        diagnostic = failure("save", "保存失敗")
        self.assertFalse(SaveOutcome(False, diagnostic).committed)
        for committed, errors, warning in ((True, diagnostic, ""),
                                           (False, Diagnostics(), "後始末警告"),
                                           (1, Diagnostics(), ""),
                                           (False, None, ""),
                                           (True, Diagnostics(), None)):
            with self.subTest(committed=committed), self.assertRaises(ValueError):
                SaveOutcome(committed, errors, warning)
