import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import unittest


class EntryTests(unittest.TestCase):
    def run_module(self, *args):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        return subprocess.run([sys.executable, "-m", "csv_automation", *args],
                              env=env, capture_output=True, text=True, timeout=15)

    def test_version_and_help_work_without_importing_tkinter(self):
        result = self.run_module("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "0.1.0")
        self.assertEqual(self.run_module("--help").returncode, 0)

    def test_unknown_argument_is_rejected(self):
        self.assertEqual(self.run_module("--unknown").returncode, 2)

    def test_core_does_not_import_gui(self):
        script = "import sys; import csv_automation.state; import csv_automation.ports; assert 'tkinter' not in sys.modules"
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(importlib.util.find_spec("tkinter") is None, "Tkinter欠如環境でのみ実行")
    def test_missing_tkinter_has_actionable_message(self):
        result = self.run_module("--smoke")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Tkinterを利用できません", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    @unittest.skipUnless(os.environ.get("CSV_AUTOMATION_GUI_TESTS") == "1",
                         "GUI実機テストは表示環境で明示的に有効化する")
    def test_real_gui_opens_and_exits(self):
        result = self.run_module("--smoke")
        self.assertEqual(result.returncode, 0, result.stderr)
