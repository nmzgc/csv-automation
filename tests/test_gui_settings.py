from dataclasses import replace
from importlib.util import find_spec
import json

import pytest

from csv_automation import settings, settings_delivery
from csv_automation.contracts import ColumnBinding, CommonColumn, Conditions, DataType, Encoding, Metric, MetricKind
from csv_automation.input_delivery import InputDelivery, SettingsReady
from csv_automation.state import Controller, State, TransitionError
from test_input_delivery import add_file, drain_until

HAS_TKINTER = find_spec("tkinter") is not None
pytestmark = pytest.mark.skipif(not HAS_TKINTER, reason="Tkinterが必要です")
if HAS_TKINTER:
    from csv_automation import gui


def application():
    app = gui.Application.__new__(gui.Application)
    app.root = object()
    app.controller = Controller()
    app.delivery = InputDelivery(app.controller)
    app._dialog_open = False
    app._editor = None
    app.refresh = lambda: None
    return app


def wait_settings(app):
    drain_until(app.delivery, lambda: not app.delivery.settings_status)
    return app.delivery.settings_message


def confirm_and_validate(app):
    app.delivery.start_confirmation()
    drain_until(app.delivery, lambda: not app.delivery.preparing_confirmation)
    app.delivery.confirm_mapping()
    app.delivery.start_validation()
    drain_until(app.delivery, lambda: app.controller.view.can_save)


@pytest.fixture
def configured_app(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    app = application()
    csv = tmp_path / "source.csv"
    snapshot = add_file(app.delivery, csv, b"label\nfirst\n")
    app.controller.set_conditions(Conditions(
        (CommonColumn("label", DataType.TEXT),),
        (ColumnBinding(snapshot.source_id, "label", 0, "label"),),
        ("label",), (Metric(MetricKind.ROW_COUNT, "count"),),
    ))
    confirm_and_validate(app)
    return app, csv


def save(app, target, monkeypatch):
    def choose(**options):
        assert options["confirmoverwrite"] is False
        assert options["defaultextension"] == ".json"
        return str(target)
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", choose)
    app._save_settings()
    return wait_settings(app)


def choose_input(path, monkeypatch):
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **_: str(path))


def test_gui_round_trip_and_reapply_invalidates_result(configured_app, tmp_path, monkeypatch):
    original, csv = configured_app
    target = tmp_path / "settings.json"
    assert list(tmp_path.iterdir()) == [csv]
    assert "保存しました" in save(original, target, monkeypatch)
    saved = target.read_bytes()
    assert original.controller.view.can_save
    assert "別の名前または保存先" in save(original, target, monkeypatch)
    assert target.read_bytes() == saved

    restored = application()
    choose_input(target, monkeypatch)
    with monkeypatch.context() as guard:
        def unexpected_acquisition(*args, **kwargs):
            pytest.fail("JSONの読み込みだけでCSVを取得しました")
        guard.setattr("csv_automation.settings_delivery.SnapshotAcquirer.acquire", unexpected_acquisition)
        restored._load_settings()
        assert "読み込みました" in wait_settings(restored)
    assert restored.controller.view.state is State.EMPTY
    choose_input(csv, monkeypatch)
    restored._apply_settings()
    assert "再適用しました" in wait_settings(restored)
    assert restored.controller.view.conditions == original.controller.view.conditions
    assert restored.controller.view.inputs[0].encoding is Encoding.UTF8
    assert restored.controller.mapping_confirmation is None
    with pytest.raises(TransitionError):
        restored.delivery.start_validation()
    confirm_and_validate(restored)
    assert restored.delivery.settings_message == ""
    before = restored.controller.view
    evidence = restored.controller.validation_evidence
    assert evidence is not None
    csv.write_bytes(b"label\nsecond\n")
    restored._apply_settings()
    assert "再適用しました" in wait_settings(restored)
    after = restored.controller.view
    assert after.state is State.UNVALIDATED
    assert after.inputs[0].content == b"label\nsecond\n"
    assert after.generation.inputs > before.generation.inputs
    assert after.generation.conditions > before.generation.conditions
    assert after.result is after.validated_output is restored.controller.validation_evidence is None
    assert restored.controller.mapping_confirmation is restored.controller.confirmation_preview is None
    assert not after.can_save
    assert target.read_bytes() == saved
    assert list(tmp_path.glob("*.json")) == [target]


@pytest.mark.parametrize(("change", "expected"), [
    ("syntax", "JSONの構文が不正です"),
    ("version", "対応する schema_version は整数の1です"),
    ("value", "設定値の型、範囲、または参照が不正です"),
    ("binding", "設定内の列対応とヘッダーが一致しません"),
])
def test_gui_reports_fixed_json_rejections(configured_app, tmp_path, monkeypatch, change, expected):
    app, _ = configured_app
    target = tmp_path / "settings.json"
    assert "保存しました" in save(app, target, monkeypatch)
    before = app.controller.view
    choose_input(target, monkeypatch)
    app._load_settings()
    assert "読み込みました" in wait_settings(app)
    previous = app.delivery.loaded_settings
    assert previous is not None
    document = json.loads(target.read_bytes())
    if change == "version":
        document["schema_version"] = 2
    elif change == "value":
        def bad_value(*args):
            raise ValueError("PRIVATE Python exception")
        monkeypatch.setattr(settings, "_from_document", bad_value)
    elif change == "binding":
        document["bindings"][0]["source_index"] = 99
    target.write_text("{" if change == "syntax" else json.dumps(document), encoding="utf-8")
    choose_input(target, monkeypatch)
    app._load_settings()
    assert wait_settings(app) == f"設定を使用できませんでした。{expected}"
    assert app.delivery.loaded_settings is previous
    assert app.controller.view == before


@pytest.mark.parametrize(("content", "expected"), [
    (b"changed\nfirst\n", "現在の入力と設定の列対応が一致しません"),
    (b"label,extra\nfirst,second\n", "ヘッダー構成が設定と一致しません"),
    (b"label\n\xff\n", "割り当てたCSVを設定の文字コードで読み込めませんでした"),
])
def test_gui_rejects_changed_csv_atomically(configured_app, tmp_path, monkeypatch, content, expected):
    app, csv = configured_app
    target = tmp_path / "settings.json"
    assert "保存しました" in save(app, target, monkeypatch)
    source_id = "CSV\n\t" + "x" * 120
    label = "CSV␊⇥" + "x" * 115 + "…"
    document = json.loads(target.read_bytes())
    document["sources"][0]["source_id"] = source_id
    document["bindings"][0]["source_id"] = source_id
    target.write_text(json.dumps(document), encoding="utf-8")
    before = app.controller.view
    confirm = app.controller.mapping_confirmation
    choose_input(target, monkeypatch)
    app._load_settings()
    assert "読み込みました" in wait_settings(app)
    def choose_csv(**options):
        assert options["title"].endswith(label)
        return str(csv)

    monkeypatch.setattr(gui.filedialog, "askopenfilename", choose_csv)
    csv.write_bytes(content)
    app._apply_settings()
    message = wait_settings(app)
    assert expected in message
    if expected.startswith("ヘッダー"):
        assert f"[{label}]" in message
    assert app.controller.view == before
    assert app.controller.mapping_confirmation is confirm


def test_gui_save_cancel_before_commit(configured_app, tmp_path, monkeypatch):
    app, _ = configured_app
    target = tmp_path / "cancelled.json"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **_: str(target))
    app._save_settings()
    ready = app.delivery.events.get(timeout=5)
    assert isinstance(ready, SettingsReady)
    assert app.delivery.cancel()
    app.delivery.events.put(ready)
    assert "中断" in wait_settings(app)
    assert app.controller.view.can_save
    assert not target.exists()
    assert not list(tmp_path.glob(".csv-automation-*.tmp"))
    assert not list((tmp_path / "local").rglob("*.path"))


@pytest.mark.parametrize("action", ["input", "conditions", "confirmation", "validation"])
def test_gui_clears_failed_settings_load_message(configured_app, tmp_path, monkeypatch, action):
    app, _ = configured_app
    choose_input(tmp_path / "missing.json", monkeypatch)
    app._load_settings()
    assert "設定ファイルを読み込めませんでした" in wait_settings(app)

    if action == "input":
        app.controller.remove_inputs((app.controller.view.inputs[0].source_id,))
    elif action == "conditions":
        app.controller.set_conditions(replace(
            app.controller.view.conditions, metrics=(Metric(MetricKind.ROW_COUNT, "new_count"),),
        ))
    elif action == "confirmation":
        app.delivery.start_confirmation()
        drain_until(app.delivery, lambda: not app.delivery.preparing_confirmation)
    else:
        app.delivery.start_validation()
        drain_until(app.delivery, lambda: app.controller.view.can_save)
    assert app.delivery.settings_message == ""


def test_gui_reports_settings_recovery_record_failure(configured_app, tmp_path, monkeypatch):
    app, _ = configured_app
    blocked = tmp_path / "blocked"
    blocked.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(blocked))
    target = tmp_path / "settings.json"
    assert save(app, target, monkeypatch) == (
        "回復用の一時ファイルの場所を記録できませんでした。"
        "アプリのデータフォルダーへの書き込み権限を確認してください。"
    )
    assert not target.exists()
    assert not list(tmp_path.glob(".csv-automation-*.tmp"))


def test_gui_reports_unknown_settings_commit_result(configured_app, tmp_path, monkeypatch):
    app, _ = configured_app
    original = settings_delivery.prepare_settings_save

    def prepare(*args, **kwargs):
        prepared = original(*args, **kwargs)
        commit = prepared.commit

        def commit_then_raise():
            assert commit().committed
            raise RuntimeError("PRIVATE Python exception")

        monkeypatch.setattr(prepared, "commit", commit_then_raise)
        return prepared

    monkeypatch.setattr(settings_delivery, "prepare_settings_save", prepare)
    target = tmp_path / "settings.json"
    assert save(app, target, monkeypatch) == "設定ファイルの確定結果が不明です。保存先を確認してください。"
    assert target.exists()
    assert not list((tmp_path / "local").rglob("*.path"))
