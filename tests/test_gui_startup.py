from pathlib import Path
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from csv_automation.app_data import instance_lock
from csv_automation.diagnostics import Result


def test_second_instance_notifies_and_exits_before_recovery(tmp_path, monkeypatch):
    pytest.importorskip("tkinter")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    script = """
from unittest.mock import patch
from csv_automation import gui
from csv_automation.__main__ import main

with (
    patch.object(gui.messagebox, "showinfo") as notify,
    patch.object(gui, "Application") as application,
    patch.object(gui, "recover_startup") as recover,
):
    assert main() == 0
    notify.assert_called_once_with("CSV Automation", "既に起動しています。")
    application.assert_not_called()
    recover.assert_not_called()
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    with instance_lock() as acquired:
        assert acquired
        result = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15,
        )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "CsvAutomation" / "instance.lock").exists()
    with instance_lock() as acquired:
        assert acquired


def test_recovery_delete_confirmation_defaults_to_no(tmp_path, monkeypatch):
    pytest.importorskip("tkinter")
    from csv_automation import gui

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    root = Mock()
    monkeypatch.setattr(gui.tk, "Tk", Mock(return_value=root))
    monkeypatch.setattr(gui, "Application", Mock())
    confirm = Mock(return_value=False)
    monkeypatch.setattr(gui.messagebox, "askyesno", confirm)
    target = tmp_path / "leftover.tmp"
    def recover_with_confirmation(ask, notify):
        ask(target)
        return (Result.SKIPPED,)

    recover = Mock(side_effect=recover_with_confirmation)
    monkeypatch.setattr(gui, "recover_startup", recover)

    root.mainloop.side_effect = lambda: root.after_idle.call_args.args[0]()
    gui.run()

    recover.assert_called_once()
    confirm.assert_called_once()
    assert confirm.call_args.kwargs["default"] == gui.messagebox.NO


def test_lock_preparation_failure_explains_problem_without_console(tmp_path, monkeypatch):
    pytest.importorskip("tkinter")
    from csv_automation import gui
    from csv_automation.__main__ import main

    blocked = tmp_path / "private-local-data"
    blocked.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(blocked))
    monkeypatch.setattr(sys, "argv", ["csv-automation"])
    monkeypatch.setattr(sys, "stderr", None)
    notify = Mock()
    run_application = Mock()
    monkeypatch.setattr(gui.messagebox, "showerror", notify)
    monkeypatch.setattr(gui, "_run_application", run_application)

    assert main() == 2
    notify.assert_called_once()
    message = notify.call_args.args[1]
    assert "起動ロック" in message
    assert "書き込み権限" in message
    assert str(blocked) not in message
    assert "Traceback" not in message
    run_application.assert_not_called()


def test_lock_preparation_failure_falls_back_to_stderr(tmp_path, monkeypatch, capsys):
    pytest.importorskip("tkinter")
    from csv_automation import gui
    from csv_automation.__main__ import main

    blocked = tmp_path / "private-local-data"
    blocked.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(blocked))
    monkeypatch.setattr(sys, "argv", ["csv-automation"])
    notify = Mock(side_effect=gui.tk.TclError("display unavailable"))
    run_application = Mock()
    monkeypatch.setattr(gui.messagebox, "showerror", notify)
    monkeypatch.setattr(gui, "_run_application", run_application)

    assert main() == 2
    notify.assert_called_once()
    assert capsys.readouterr().err == (
        "アプリを起動できません。起動ロックを準備できないため、"
        "データフォルダーの設定と書き込み権限を確認してください。\n"
    )
    run_application.assert_not_called()


def test_tabs_and_buttons_fit_at_startup_and_minimum_size():
    tk = pytest.importorskip("tkinter")
    from csv_automation.gui import Application

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")
    try:
        app = Application(root)
        footer_buttons = (app.cancel_button, app.edit_button, app.prepare_button,
                          app.confirm_button, app.run_button, app.close_button)
        tab_buttons = {
            str(app.review_panel): (app.diagnostics_save_button,),
            str(app.result_panel): (app.save_button,),
        }
        for geometry in (None, "%dx%d" % root.minsize()):
            if geometry is not None:
                root.geometry(geometry)
            for panel in app.notebook.tabs():
                app.notebook.select(panel)
                root.update()
                tab = root.nametowidget(panel)
                for button in (*footer_buttons, *tab_buttons.get(panel, ())):
                    assert button.winfo_ismapped()
                    x = button.winfo_rootx() - root.winfo_rootx()
                    y = button.winfo_rooty() - root.winfo_rooty()
                    assert 0 <= x <= root.winfo_width() - button.winfo_reqwidth()
                    assert 0 <= y <= root.winfo_height() - button.winfo_reqheight()
                    assert button.winfo_width() >= button.winfo_reqwidth()
                    assert button.winfo_height() >= button.winfo_reqheight()
                assert tab.winfo_height() >= tab.winfo_reqheight(), panel
    finally:
        root.destroy()
