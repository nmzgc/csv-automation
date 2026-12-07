from dataclasses import replace
import json
import sys
from unittest.mock import Mock
from uuid import UUID

import pytest

from csv_automation import __version__, diagnostics, input_delivery, saving
from csv_automation.contracts import ColumnBinding, CommonColumn, Conditions, DataType, Metric, MetricKind
from csv_automation.diagnostics import DiagnosticsSession, Result, Stage
from csv_automation.input_delivery import InputDelivery
from csv_automation.reading import InputReadError
from csv_automation.state import Controller, State
from test_input_delivery import add_file, drain_until
from test_mapping_delivery import prepare
from test_run_delivery import configure, finish
from test_spec_aggregation_acceptance import FIXTURES, STORE
from tools.p2_fixtures import ab_conditions


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    return tmp_path / "local" / "CsvAutomation" / "logs"


@pytest.mark.parametrize("fail_logging", [False, True])
def test_normal_delivery_with_or_without_log_access(tmp_path, logs, fail_logging):
    if fail_logging:
        logs.parent.mkdir(parents=True)
        logs.touch()  # A directory cannot be created here.
    delivery = InputDelivery(Controller(), diagnostics=DiagnosticsSession(write_log=True))
    delivery.add((FIXTURES / "a.csv", FIXTURES / "b.csv"))
    drain_until(delivery, lambda: delivery.controller.view.state is State.UNVALIDATED)
    base = ab_conditions()
    ids = dict(zip(("A", "B"), (item.source_id for item in delivery.controller.view.inputs), strict=True))
    delivery.controller.set_conditions(replace(
        base, bindings=tuple(replace(binding, source_id=ids[binding.source_id])
                             for binding in base.bindings), groups=("店舗",), metrics=STORE,
    ))
    prepare(delivery)
    delivery.confirm_mapping()
    delivery.start_validation()
    assert finish(delivery).can_save
    target = tmp_path / "result.xlsx"
    delivery.start_save(target)
    drain_until(delivery, lambda: delivery.save_stage is None)
    assert delivery.controller.view.notice == f"保存成功：{target}"
    assert target.is_file()
    assert list(tmp_path.glob("*.json")) == []

    expected = {"acquisition", "confirmation", "validation", "aggregation", "output_validation", "save"}
    if not fail_logging:
        entries = [json.loads(line) for line in (logs / "application.log").read_bytes().splitlines()]
        assert expected <= {entry["stage"] for entry in entries if entry["message"] == Result.SUCCEEDED}
    report = tmp_path / "diagnostics.json"
    assert delivery.diagnostics.save_report(report).committed
    summary = json.loads(report.read_bytes())
    assert expected <= {item["stage"] for item in summary["stages"] if item["result"] == "succeeded"}
    assert summary["diagnostics"] == []


def test_only_fixed_fields_reach_log_and_explicit_report(logs, tmp_path, monkeypatch):
    target = tmp_path / "private-input.csv"
    target.touch()
    secrets = ("明細値789", "private-credential", str(target), "raw exception phrase")
    private_text = " ".join(secrets)

    def fail(*args, **kwargs):
        raise InputReadError("private-source", target, "io", private_text)

    monkeypatch.setattr(input_delivery.SnapshotAcquirer, "acquire", fail)
    delivery = InputDelivery(Controller(), diagnostics=DiagnosticsSession(write_log=True))
    delivery.add((target,))
    drain_until(delivery, lambda: delivery.stage is None)
    assert private_text in delivery.controller.view.diagnostics.errors[0].message
    report = tmp_path / "report.json"
    assert not report.exists()
    assert delivery.diagnostics.save_report(report).committed

    log_text = (logs / "application.log").read_text(encoding="utf-8")
    report_text = report.read_text(encoding="utf-8")
    assert all(secret not in log_text and secret not in report_text for secret in (*secrets, "private-source"))
    entries = [json.loads(line) for line in log_text.splitlines()]
    entry = {"app_version": __version__, "stage": "acquisition", "error_type": "io", "message": Result.IO}
    assert entries == [dict(entry, error_type=None, message=Result.STARTED), entry]
    assert json.loads(report_text) == {
        "app_version": __version__, "os": sys.platform,
        "stages": [{"stage": "acquisition", "result": "io"}], "diagnostics": [entry],
    }
    with pytest.raises(TypeError):
        delivery.diagnostics.record(Stage.ACQUISITION, private_text)


def test_invalid_date_is_reported_without_input_details(logs, tmp_path):
    delivery = InputDelivery(Controller(), diagnostics=DiagnosticsSession(write_log=True))
    source = tmp_path / "private-orders.csv"
    invalid_date = "2024-13-40"
    snapshot = add_file(delivery, source, f"日付ヘッダー\n2024-12-01\n{invalid_date}\n".encode())
    delivery.controller.set_conditions(Conditions(
        (CommonColumn("注文日", DataType.DATE),),
        (ColumnBinding(snapshot.source_id, "日付ヘッダー", 0, "注文日", "YYYY-MM-DD"),),
        ("注文日",), (Metric(MetricKind.ROW_COUNT, "行数"),),
    ))
    prepare(delivery)
    delivery.confirm_mapping()
    delivery.start_validation()

    view = finish(delivery)
    issue, = view.diagnostics.errors
    assert issue.code == "invalid_cell"
    assert issue.source.record == 2
    assert not view.can_save

    report = tmp_path / "report.json"
    assert delivery.diagnostics.save_report(report, view.inputs).committed
    report_text = report.read_text(encoding="utf-8")
    saved = json.loads(report_text)
    stages = {item["stage"]: item["result"] for item in saved["stages"]}
    assert stages["validation"] == "invalid_cell"
    assert stages["aggregation"] == stages["output_validation"] == "skipped"
    assert saved["diagnostics"] == [{
        "app_version": __version__, "stage": "validation",
        "error_type": "invalid_cell", "message": Result.INVALID_CELL,
    }]
    log_text = (logs / "application.log").read_text(encoding="utf-8")
    for private in (invalid_date, str(source), source.name, "日付ヘッダー", "注文日"):
        assert private not in report_text and private not in log_text


def test_empty_input_reports_aggregation_failure_after_successful_validation(logs, tmp_path):
    delivery = InputDelivery(Controller())
    configure(delivery, tmp_path, b"value\n")
    delivery.start_validation()

    view = finish(delivery)
    issue, = view.diagnostics.errors
    assert issue.code == "aggregation_empty_input"
    assert not view.can_save

    report = tmp_path / "report.json"
    assert delivery.diagnostics.save_report(report, view.inputs).committed
    saved = json.loads(report.read_bytes())
    stages = {item["stage"]: item["result"] for item in saved["stages"]}
    assert stages["validation"] == "succeeded"
    assert stages["aggregation"] == "failed"
    assert stages["output_validation"] == "skipped"
    assert saved["diagnostics"] == [{
        "app_version": __version__, "stage": "aggregation",
        "error_type": "failed", "message": Result.FAILED,
    }]


def test_rotation_keeps_active_file_and_four_generations(logs):
    session = DiagnosticsSession(write_log=True)
    session.record(Stage.RECOVERY, Result.SUCCEEDED)
    active = logs / "application.log"
    line = active.read_bytes()
    assert diagnostics._LOG_BYTES == 1_048_576
    # Fill each generation to the real byte limit before triggering rollover.
    for stage in (Stage.STARTUP, Stage.ACQUISITION, Stage.PREVIEW,
                  Stage.CONFIRMATION, Stage.VALIDATION, Stage.SAVE):
        count, remainder = divmod(1_048_576 - active.stat().st_size, len(line))
        with active.open("ab") as stream:
            stream.write(line * count + b" " * remainder)
        session.record(stage, Result.SUCCEEDED)

    paths = [active, *(logs / f"application.log.{index}" for index in range(1, 5))]
    assert set(logs.iterdir()) == set(paths)
    assert [json.loads(path.read_bytes().splitlines()[0])["stage"] for path in paths] == [
        "save", "validation", "confirmation", "preview", "acquisition",
    ]
    assert all(path.stat().st_size == 1_048_576 for path in paths[1:])
    assert 0 < active.stat().st_size < 1_048_576


@pytest.mark.parametrize("at_commit", [False, True])
def test_report_never_replaces_existing_file(logs, tmp_path, monkeypatch, at_commit):
    target = tmp_path / "report.json"
    if at_commit:
        commit = saving.NonReplacingSave.commit

        def collide(prepared):
            target.write_bytes(b"original")
            return commit(prepared)

        monkeypatch.setattr(saving.NonReplacingSave, "commit", collide)
        assert not DiagnosticsSession().save_report(target).committed
    else:
        target.write_bytes(b"original")
        with pytest.raises(FileExistsError):
            DiagnosticsSession().save_report(target)
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".csv-automation-*.tmp"))
    assert not list((logs.parent / "save-recovery").glob("*.path"))


def test_gui_report_action_requires_selected_destination(logs, tmp_path, monkeypatch):
    pytest.importorskip("tkinter")
    from csv_automation import gui

    app = gui.Application.__new__(gui.Application)
    app.root = Mock()
    app.controller = Controller()
    app.delivery = InputDelivery(app.controller)
    app._dialog_open = False
    app._editor = None
    target = tmp_path / "requested.json"
    choose = Mock(side_effect=["", str(target)])
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", choose)
    monkeypatch.setattr(gui.messagebox, "showinfo", Mock())
    notify_error = Mock()
    monkeypatch.setattr(gui.messagebox, "showerror", notify_error)

    app._save_diagnostics()
    assert not target.exists()
    app._save_diagnostics()
    assert target.is_file()
    assert choose.call_args.kwargs["confirmoverwrite"] is False
    gui.messagebox.showinfo.assert_called_once()

    choose.side_effect = None
    choose.return_value = str(target)
    app._save_diagnostics()
    retry = "別の名前または保存先を選んでください。"
    notify_error.assert_called_once_with(
        "診断レポート", "保存先に同名のファイルがあります。" + retry, parent=app.root,
    )

    notify_error.reset_mock()
    target.unlink()
    forced_id = UUID(int=0)
    monkeypatch.setattr(saving, "uuid4", lambda: forced_id)
    temporary = tmp_path / f".csv-automation-{forced_id.hex}.tmp"
    temporary.write_bytes(b"original")
    app._save_diagnostics()
    notify_error.assert_called_once_with(
        "診断レポート", "診断レポートの一時ファイルを作成できませんでした。" + retry, parent=app.root,
    )
    assert temporary.read_bytes() == b"original"
    assert not target.exists()
    assert not list((logs.parent / "save-recovery").glob("*.path"))
