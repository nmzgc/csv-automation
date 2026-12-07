"""設定の再利用とSPEC §12.2のCSVを、実ファイルの非置換確定まで検査する。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import get_ident
from unittest.mock import Mock

import pytest
from openpyxl import load_workbook

from csv_automation import output_validation, product_excel, saving
from csv_automation.contracts import Diagnostics
from csv_automation.output_model import NumericTextReason
from csv_automation.save_delivery import save_product_excel
from csv_automation.settings import load_settings, prepare_settings_application, save_settings
from csv_automation.state import Controller, State, TransitionError
from csv_automation.validation_pipeline import StreamingValidationPipeline
from test_output_model import ACTIVE, STAMP
from test_output_validation import RecordingValidator
from test_product_excel import ab_summary, assert_sheet, corrupt_xml
from test_settings import acquire, preview
from test_spec_aggregation_acceptance import STORE, ab, run_aggregation
from tools.p2_fixtures import ab_conditions


AB_RESULT_ROWS = (
    ("店舗", "行数", "有効値数", "合計", "平均", "最小", "最大"),
    ("東", 4, 3, 200, 66.67, -100, 200),
    ("西", 2, 2, 750, 375, 0, 750),
)


@pytest.fixture
def validated(ab):
    conditions = replace(ab_conditions(), groups=("店舗",), metrics=STORE)
    controller, _ = run_aggregation(conditions, ab, StreamingValidationPipeline())
    assert controller.view.can_save
    return controller


def test_spec_ab_reapplies_settings_and_reads_committed_workbook(ab, tmp_path, monkeypatch):
    clock = Mock()
    clock.now.return_value.astimezone.return_value = STAMP
    monkeypatch.setattr(output_validation, "datetime", clock)
    inputs_before = [item.path.read_bytes() for item in ab]
    configured = Controller()
    acquire(configured, ab)
    configured.set_conditions(replace(ab_conditions(), groups=("店舗",), metrics=STORE))
    assert configured.confirm_mapping(preview(configured))
    settings_path = tmp_path / "settings.json"
    assert save_settings(settings_path, configured.mapping_confirmation, ACTIVE).committed
    settings_before = settings_path.read_bytes()

    controller = Controller()
    acquire(controller, ab)
    application = prepare_settings_application(load_settings(settings_path), controller.view.inputs, ACTIVE)
    assert controller.apply_settings(application) == Diagnostics()
    with pytest.raises(TransitionError):
        controller.begin_validation()
    assert controller.confirm_mapping(preview(controller))
    request = controller.begin_validation()
    with ThreadPoolExecutor(max_workers=1) as worker:
        validated = worker.submit(StreamingValidationPipeline().run_aggregation, request).result()
    assert controller.finish_validation(request, validated)
    assert controller.view.can_save

    path = tmp_path / "report.xlsx"
    outcome = save_product_excel(controller, path)
    assert outcome.committed and outcome.diagnostics == Diagnostics()
    assert controller.view.notice == f"保存成功：{path}"
    clock.now.assert_called_once_with()
    workbook = load_workbook(path)
    try:
        assert workbook.sheetnames == ["集計結果", "実行概要"]
        result, summary = workbook.worksheets
        assert_sheet(result, AB_RESULT_ROWS, {4: "0.00"})
        assert_sheet(summary, tuple(ab_summary()))
        assert result.freeze_panes == "A2"
        assert result.auto_filter.ref == "A1:G3"
    finally:
        workbook.close()

    assert set(tmp_path.iterdir()) == {path, settings_path}
    assert settings_path.read_bytes() == settings_before
    assert [item.path.read_bytes() for item in ab] == inputs_before


@pytest.mark.parametrize("kind", ["excel", "settings"])
@pytest.mark.parametrize("collision", ["existing", "at_commit"])
def test_both_formats_keep_same_name_file(kind, collision, validated, tmp_path, monkeypatch):
    target = tmp_path / ("report.xlsx" if kind == "excel" else "settings.json")
    existing = b"existing file contents"
    commit = saving.NonReplacingSave.commit
    calls = []

    def collide(prepared):
        calls.append(prepared)
        assert not target.exists()
        target.write_bytes(existing)
        return commit(prepared)

    if collision == "existing":
        target.write_bytes(existing)
    else:
        monkeypatch.setattr(saving.NonReplacingSave, "commit", collide)

    if kind == "excel":
        outcome = save_product_excel(validated, target)
        assert validated.view.can_save
    else:
        outcome = save_settings(target, validated.mapping_confirmation, ACTIVE)

    assert not outcome.committed
    assert outcome.diagnostics.errors[0].code == "save_conflict"
    assert target.read_bytes() == existing
    assert list(tmp_path.iterdir()) == [target]
    assert len(calls) == (collision == "at_commit")


def test_headless_save_never_starts_without_validated_output(ab, tmp_path, monkeypatch):
    conditions = replace(ab_conditions(), groups=("店舗",), metrics=STORE)
    controller, _ = run_aggregation(conditions, ab, StreamingValidationPipeline(RecordingValidator()))
    assert controller.view.state is State.VALID and controller.validated_output is None
    before = controller.view

    def unexpected_writer(*args):
        pytest.fail("検証済み出力なしでwriterを呼び出しました")

    monkeypatch.setattr(product_excel.ProductExcelWriter, "prepare", unexpected_writer)
    with pytest.raises(TransitionError):
        save_product_excel(controller, tmp_path / "report.xlsx")
    assert controller.view == before
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("failure", [
    "write", "model", "commit", "unexpected_commit", "cancel_write", "interrupt", "cancel", "close",
])
def test_incomplete_save_cleans_its_temporary_file(failure, validated, tmp_path, monkeypatch):
    owner = get_ident()
    target = tmp_path / "report.xlsx"
    original_output = validated.validated_output
    sentinel = tmp_path / ".csv-automation-existing.tmp"
    sentinel.write_bytes(b"unrelated")
    begin_commit = validated.begin_commit
    model = validated.validated_output.model
    calls = []

    def partial_write(stream, actual, cancel):
        assert get_ident() != owner
        calls.append("write")
        stream.write(b"partial workbook")
        stream.flush()
        if failure == "cancel_write":
            raise saving.SaveCancelled()
        raise OSError("injected write failure")

    def altered_model(*args, **kwargs):
        return replace(model, numeric_text_notices=model.numeric_text_notices + (None,))

    def before_commit(operation):
        assert get_ident() == owner
        assert operation.output is original_output
        assert len(list(tmp_path.iterdir())) == 2
        assert not target.exists()
        calls.append("prepared")
        if failure == "interrupt":
            raise KeyboardInterrupt()
        if failure == "close":
            assert not validated.request_close()
            assert validated.validated_output is None
            assert operation.output is original_output
        else:
            assert validated.request_cancel()
        return begin_commit(operation)

    def fail_commit(*args):
        assert get_ident() != owner
        calls.append("commit")
        raise PermissionError("injected commit failure")

    def unexpected_commit(prepared):
        assert get_ident() != owner
        assert len(list(tmp_path.iterdir())) == 2
        assert not target.exists()
        calls.append("commit")
        raise RuntimeError("injected unexpected commit failure")

    if failure in ("write", "cancel_write"):
        monkeypatch.setattr(product_excel, "_write", partial_write)
    elif failure == "model":
        monkeypatch.setattr(product_excel, "build_output_model", altered_model)
        monkeypatch.setattr(product_excel, "_write", partial_write)
    elif failure == "commit":
        monkeypatch.setattr(saving.os, "rename" if saving.os.name == "nt" else "link", fail_commit)
    elif failure == "unexpected_commit":
        monkeypatch.setattr(saving.NonReplacingSave, "commit", unexpected_commit)
        fail_operation = Mock(wraps=validated.fail_operation)
        monkeypatch.setattr(validated, "fail_operation", fail_operation)
    else:
        monkeypatch.setattr(validated, "begin_commit", before_commit)
        monkeypatch.setattr(saving.NonReplacingSave, "commit", lambda self: pytest.fail("確定を呼び出しました"))

    outcome = save_product_excel(validated, target)
    expected = {"write": ("save_prepare", ["write"]), "model": ("save_prepare", []),
                "commit": ("save_commit", ["commit"]), "unexpected_commit": ("save_commit", ["commit"]),
                "cancel_write": ("save_cancelled", ["write"]), "interrupt": ("save_cancelled", ["prepared"]),
                "cancel": ("save_cancelled", ["prepared"]),
                "close": ("save_cancelled", ["prepared"])}
    code, expected_calls = expected[failure]
    assert not outcome.committed and outcome.diagnostics.errors[0].code == code
    assert calls == expected_calls
    assert list(tmp_path.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"unrelated"
    if failure == "unexpected_commit":
        fail_operation.assert_called_once()
        assert fail_operation.call_args.args[1] == outcome.diagnostics
    if failure == "close":
        assert validated.view.closed
    else:
        assert validated.view.state is State.VALID
        assert validated.view.can_save
        assert validated.validated_output is original_output
        monkeypatch.undo()
        assert save_product_excel(validated, target).committed


def test_close_after_commit_permission_keeps_the_prepared_save(validated, tmp_path, monkeypatch):
    begin_commit = validated.begin_commit
    executed_at = validated.validated_output.context.executed_at

    def authorize_and_close(operation):
        assert begin_commit(operation)
        assert not validated.request_close()
        assert validated.validated_output is None
        assert not operation.cancel.is_cancelled
        return True

    monkeypatch.setattr(validated, "begin_commit", authorize_and_close)
    target = tmp_path / "report.xlsx"
    assert save_product_excel(validated, target).committed
    assert validated.view.closed
    assert list(tmp_path.iterdir()) == [target]
    workbook = load_workbook(target)
    try:
        assert workbook.sheetnames == ["集計結果", "実行概要"]
        result, summary = workbook.worksheets
        assert_sheet(result, AB_RESULT_ROWS, {4: "0.00"})
        expected_summary = list(ab_summary())
        expected_summary[1] = ("実行日時", executed_at.isoformat(timespec="seconds"))
        assert_sheet(summary, expected_summary)
    finally:
        workbook.close()


def test_success_reports_save_time_numeric_text(validated, tmp_path, monkeypatch):
    write = product_excel._write
    first = True

    def corrupt_first_write(stream, model, cancel):
        nonlocal first
        write(stream, model, cancel)
        if first:
            first = False
            corrupt_xml(stream, 1, "E2", ("v", "66.68"))

    monkeypatch.setattr(product_excel, "_write", corrupt_first_write)
    target = tmp_path / "report.xlsx"
    outcome = save_product_excel(validated, target)
    assert outcome.committed
    notice, = outcome.numeric_text_notices
    assert (notice.sheet, notice.column, notice.count, notice.reason) == (
        "集計結果", "平均", 1, NumericTextReason.SAVE_ROUNDTRIP,
    )
    workbook = load_workbook(target)
    try:
        cell = workbook["集計結果"]["E2"]
        assert (cell.value, cell.data_type) == ("66.67", "s")
        summary = dict(workbook["実行概要"].values)
        assert notice.reason.label in summary.values()
    finally:
        workbook.close()
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.skipif(saving.os.name != "posix", reason="POSIXの確定後に一時名を解除する")
def test_post_commit_cleanup_warning_keeps_complete_workbook(validated, tmp_path, monkeypatch):
    target = tmp_path / "report.xlsx"
    unlink = type(target).unlink

    def refuse_temporary_unlink(path, *args, **kwargs):
        if path.parent == tmp_path and path.name.startswith(".csv-automation-"):
            raise PermissionError("injected cleanup failure")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(target), "unlink", refuse_temporary_unlink)
        outcome = save_product_excel(validated, target)

    assert outcome.committed
    temporary, = tmp_path.glob(".csv-automation-*.tmp")
    assert str(temporary) in outcome.cleanup_warning
    assert outcome.cleanup_warning in validated.view.notice
    assert temporary.samefile(target)
    temporary.unlink()
    workbook = load_workbook(target)
    try:
        assert workbook["集計結果"]["A2"].value == "東"
    finally:
        workbook.close()
