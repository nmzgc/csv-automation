"""Tkを起動せず、GUIと同じ配送でExcelの非置換保存を確認する。"""

from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, get_ident

from openpyxl import load_workbook
import pytest

from csv_automation import product_excel, saving
from csv_automation.diagnostics import DiagnosticsSession
from csv_automation.input_delivery import InputDelivery
from csv_automation.save_delivery import SaveFinished, SaveReady, SaveStage
from csv_automation.save_recovery import SaveRecoveryRecord
from csv_automation.state import Controller, State, TransitionError
from test_input_delivery import drain_until
from test_mapping_delivery import prepare
from test_run_delivery import finish
from test_spec_aggregation_acceptance import FIXTURES, STORE
from tools.p2_fixtures import ab_conditions


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    delivery = InputDelivery(Controller())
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
    with pytest.raises(TransitionError):
        delivery.start_save(tmp_path / "early.xlsx")
    delivery.start_validation()
    assert finish(delivery).can_save
    return delivery


def records(tmp_path):
    return list((tmp_path / "local" / "CsvAutomation" / "save-recovery").glob("*.path"))


def finish_save(delivery):
    drain_until(delivery, lambda: delivery.save_stage is None)
    return delivery.controller.view


def test_ab_save_matches_validated_model_and_clears_recovery_record(delivery, tmp_path, monkeypatch):
    target = tmp_path / "集計.xlsx"
    model = delivery.controller.view.validated_output.model
    owner = get_ident()
    write = product_excel._write

    def recorded_write(stream, *args):
        assert get_ident() != owner
        record, = records(tmp_path)
        assert record.read_bytes() == str(Path(stream.name)).encode("utf-8")
        write(stream, *args)

    monkeypatch.setattr(product_excel, "_write", recorded_write)
    delivery.start_save(target)
    assert delivery.save_stage is SaveStage.PREPARING
    with pytest.raises(TransitionError):
        delivery.start_save(target)
    assert finish_save(delivery).notice == f"保存成功：{target}"
    assert not records(tmp_path)
    assert not list(tmp_path.glob(".csv-automation-*.tmp"))
    workbook = load_workbook(target)
    try:
        assert workbook.sheetnames == [sheet.name for sheet in model.sheets]
        for sheet in model.sheets:
            actual = workbook[sheet.name]
            assert (actual.max_row, actual.max_column) == (sheet.row_count, sheet.column_count)
            for cells, expected in zip(actual.rows, sheet.iter_rows(), strict=True):
                for cell, wanted in zip(cells, expected, strict=True):
                    assert (cell.value, cell.data_type, cell.number_format) == (
                        wanted.value, {"text": "s", "number": "n", "boolean": "b", "blank": "n"}[wanted.kind.value],
                        wanted.number_format,
                    )
    finally:
        workbook.close()


@pytest.mark.parametrize("at_commit", [False, True])
def test_collision_never_overwrites_and_offers_another_target(delivery, tmp_path, monkeypatch, at_commit):
    target = tmp_path / "report.xlsx"
    original = b"existing"
    if at_commit:
        commit = saving.NonReplacingSave.commit

        def collide(prepared):
            target.write_bytes(original)
            return commit(prepared)

        monkeypatch.setattr(saving.NonReplacingSave, "commit", collide)
    else:
        target.write_bytes(original)
    delivery.start_save(target)
    view = finish_save(delivery)
    issue, = view.diagnostics.errors
    assert issue.code == "save_conflict"
    assert "同名" in issue.message
    assert "別の名前または保存先" in issue.remedy
    assert target.read_bytes() == original
    assert view.can_save and not records(tmp_path)


@pytest.mark.parametrize("code", ["save_write", "save_mismatch"])
def test_prepare_failure_has_fixed_diagnostic(delivery, tmp_path, monkeypatch, code):
    def refuse_write(*_):
        raise PermissionError("生の例外")

    if code == "save_write":
        monkeypatch.setattr(product_excel, "_write", refuse_write)
    else:
        model = delivery.controller.validated_output.model
        monkeypatch.setattr(product_excel, "build_output_model",
                            lambda *_: replace(model, numeric_text_notices=(None,)))
    target = tmp_path / "report.xlsx"
    delivery.start_save(target)
    view = finish_save(delivery)
    issue, = view.diagnostics.errors
    assert issue.code == code
    assert "生の例外" not in issue.message
    assert "別の名前または保存先" in issue.remedy
    assert view.can_save and not target.exists() and not records(tmp_path)


def test_cancel_before_owner_authorizes_commit(delivery, tmp_path):
    target = tmp_path / "report.xlsx"
    delivery.start_save(target)
    ready = delivery.events.get(timeout=5)
    try:
        assert isinstance(ready, SaveReady)
        assert records(tmp_path) and not target.exists()
        assert delivery.cancel()
        assert not delivery.cancel()
    finally:
        delivery.events.put(ready)
    view = finish_save(delivery)
    assert view.diagnostics.errors[0].code == "save_cancelled"
    assert view.can_save and not records(tmp_path) and not target.exists()
    assert not list(tmp_path.glob(".csv-automation-*.tmp"))


def test_old_save_completion_is_ignored_during_next_save(delivery, tmp_path):
    first = tmp_path / "first.xlsx"
    delivery.start_save(first)
    ready = delivery.events.get(timeout=5)
    assert isinstance(ready, SaveReady)
    assert delivery._receive(ready)
    finished = delivery.events.get(timeout=5)
    assert isinstance(finished, SaveFinished) and finished.outcome.committed
    assert delivery._receive(finished)

    second = tmp_path / "second.xlsx"
    delivery.start_save(second)
    try:
        assert delivery.controller.view.generation == finished.operation.generation
        assert not delivery._receive(finished)
        assert delivery.save_stage is SaveStage.PREPARING
        assert delivery.controller.view.state is State.SAVING
        assert not second.exists()
    finally:
        view = finish_save(delivery)
    assert view.notice == f"保存成功：{second}"
    assert not records(tmp_path)


@pytest.mark.parametrize("during_write", [False, True])
def test_close_during_prepare_removes_temporary_and_record(
    delivery, tmp_path, monkeypatch, during_write,
):
    target = tmp_path / "report.xlsx"
    entered, release = Event(), Event()
    register = SaveRecoveryRecord.register

    def pause_after_register(recovery, path):
        register(recovery, path)
        entered.set()
        assert release.wait(5)

    def pause_during_write(stream, _model, cancel):
        stream.write(b"incomplete workbook")
        stream.flush()
        entered.set()
        assert release.wait(5)
        saving.check_cancel(cancel)

    if during_write:
        monkeypatch.setattr(product_excel, "_write", pause_during_write)
    else:
        monkeypatch.setattr(SaveRecoveryRecord, "register", pause_after_register)

    delivery.start_save(target)
    try:
        assert entered.wait(5)
        record, = records(tmp_path)
        temporary = Path(record.read_text(encoding="utf-8"))
        if during_write:
            assert temporary.read_bytes() == b"incomplete workbook"
        else:
            assert not temporary.exists()
        delivery.request_close(lambda: True)
        assert not delivery.ready_to_close
        assert not target.exists()
    finally:
        release.set()
    view = finish_save(delivery)
    assert view.closed and delivery.ready_to_close
    assert view.diagnostics.errors[0].code == "save_cancelled"
    assert not target.exists()
    assert not records(tmp_path)
    assert not list(tmp_path.glob(".csv-automation-*.tmp"))


def test_begin_commit_exception_denies_permission_and_finishes(delivery, tmp_path, monkeypatch, caplog):
    delivery.diagnostics = DiagnosticsSession(write_log=True)
    secret = f"raw error with password and path {tmp_path}"

    def fail_begin_commit(_operation):
        raise RuntimeError(secret)

    monkeypatch.setattr(delivery.controller, "begin_commit", fail_begin_commit)
    target = tmp_path / "report.xlsx"
    delivery.start_save(target)
    ready = delivery.events.get(timeout=5)
    assert isinstance(ready, SaveReady)
    permission = delivery._save_permission
    try:
        assert not delivery._receive(ready)
        assert permission.result(timeout=0) is False
    finally:
        if not permission.done():
            permission.set_result(False)
    view = finish_save(delivery)
    assert view.can_save
    assert not target.exists()
    assert not records(tmp_path)
    assert not list(tmp_path.glob(".csv-automation-*.tmp"))
    log = (tmp_path / "local" / "CsvAutomation" / "logs" / "application.log").read_text(encoding="utf-8")
    assert secret not in log and str(tmp_path) not in log
    assert '"error_type": "failed"' in log
    assert secret not in caplog.text


def test_unknown_commit_result_is_an_operation_failure(delivery, tmp_path, monkeypatch):
    commit = saving.NonReplacingSave.commit

    def lose_result(prepared):
        assert commit(prepared).committed
        raise RuntimeError("commit result lost")

    monkeypatch.setattr(saving.NonReplacingSave, "commit", lose_result)
    target = tmp_path / "report.xlsx"
    delivery.start_save(target)
    view = finish_save(delivery)
    assert view.notice == "保存確定結果が不明：保存先を確認してください"
    assert view.diagnostics.errors[0].code == "save_commit"
    assert view.can_save and target.exists()
    assert not records(tmp_path)
    assert not list(tmp_path.glob(".csv-automation-*.tmp"))


def test_exclusive_temporary_collision_keeps_existing_file(delivery, tmp_path, monkeypatch):
    register = SaveRecoveryRecord.register

    def collide_after_register(recovery, path):
        register(recovery, path)
        path.write_bytes(b"existing")

    monkeypatch.setattr(SaveRecoveryRecord, "register", collide_after_register)
    target = tmp_path / "report.xlsx"
    delivery.start_save(target)
    view = finish_save(delivery)
    assert view.diagnostics.errors[0].code == "save_write"
    temporary, = tmp_path.glob(".csv-automation-*.tmp")
    assert temporary.read_bytes() == b"existing"
    assert not target.exists() and not records(tmp_path)


def test_repeated_cancel_and_close_wait_for_commit(delivery, tmp_path, monkeypatch):
    target = tmp_path / "report.xlsx"
    entered, release = Event(), Event()
    commit = saving.NonReplacingSave.commit

    def blocked(prepared):
        entered.set()
        assert release.wait(5)
        return commit(prepared)

    monkeypatch.setattr(saving.NonReplacingSave, "commit", blocked)
    delivery.start_save(target)
    prompts = []

    def confirm():
        prompts.append(True)
        return True

    try:
        drain_until(delivery, entered.is_set)
        assert delivery.save_stage is SaveStage.COMMITTING
        for _ in range(3):
            assert not delivery.cancel()
            delivery.request_close(confirm)
            assert not delivery.ready_to_close
            assert not delivery.controller.view.cancel_requested
        assert len(prompts) == 1
        assert not target.exists() and records(tmp_path)
    finally:
        release.set()
    assert finish_save(delivery).notice == f"保存成功：{target}"
    assert delivery.ready_to_close and not records(tmp_path)
    workbook = load_workbook(target)
    try:
        assert workbook["集計結果"]["A2"].value == "東"
    finally:
        workbook.close()


def test_abrupt_process_exit_leaves_path_only_record(tmp_path):
    script = """
import os
from pathlib import Path
import sys
from threading import Event
from csv_automation.save_recovery import SaveRecoveryRecord
from csv_automation.saving import prepare_save
from csv_automation.state import Cancellation

def crash(stream):
    stream.write(b"partial workbook")
    stream.flush()
    os._exit(17)

prepare_save(Path(sys.argv[1]), (), Cancellation(Event()), crash,
             register_temporary=SaveRecoveryRecord().register)
"""
    target = tmp_path / "report.xlsx"
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path / "local"),
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    result = subprocess.run([sys.executable, "-c", script, str(target)], env=env, timeout=10)
    assert result.returncode == 17
    record, = records(tmp_path)
    temporary, = tmp_path.glob(".csv-automation-*.tmp")
    assert record.read_bytes() == str(temporary).encode("utf-8")
    assert temporary.read_bytes() == b"partial workbook"
    assert not target.exists()


def test_save_time_numeric_text_notice_reaches_delivery(delivery, tmp_path, monkeypatch):
    from csv_automation.output_model import NumericTextReason
    from test_product_excel import corrupt_xml

    original = product_excel._write
    first = True

    def write(stream, model, cancel):
        nonlocal first
        original(stream, model, cancel)
        if first:
            first = False
            corrupt_xml(stream, 1, "E2", ("v", "66.68"))

    monkeypatch.setattr(product_excel, "_write", write)
    target = tmp_path / "report.xlsx"
    assert not delivery.numeric_text_notices
    delivery.start_save(target)
    assert finish_save(delivery).notice == f"保存成功：{target}"
    notice, = delivery.numeric_text_notices
    assert (notice.column, notice.count, notice.reason) == ("平均", 1, NumericTextReason.SAVE_ROUNDTRIP)
