from dataclasses import replace
import json
from threading import Event

import pytest

from csv_automation.confirmation import prepare_confirmation
from csv_automation.contracts import Diagnostics, Encoding, Metric, MetricKind, Period
from csv_automation.reading import SnapshotAcquirer
from csv_automation.settings import (
    MAX_BYTES, SettingsError, SettingsJson, load_settings, prepare_settings_application,
    save_settings,
)
from csv_automation.state import Cancellation, Controller, InputRequest, TransitionError
from tools.p2_fixtures import ab_conditions, generate_ab


def acquire(controller, requests):
    operation = controller.begin_acquisition(requests)
    acquired = SnapshotAcquirer().acquire(requests, operation.cancel)
    assert acquired.diagnostics == Diagnostics()
    assert controller.finish_acquisition(operation, acquired.snapshots, acquired.diagnostics)


def preview(controller):
    request = controller.begin_confirmation()
    result = prepare_confirmation(request)
    assert controller.finish_confirmation(request, result)
    return result


@pytest.fixture
def saved(tmp_path):
    a, b = generate_ab(tmp_path)
    requests = (InputRequest("A", a.path), InputRequest("B", b.path))
    controller = Controller()
    acquire(controller, requests)
    controller.set_conditions(replace(
        ab_conditions(), groups=("店舗",), period_column="注文日", period=Period.MONTH,
        metrics=(Metric(MetricKind.ROW_COUNT, "件数"), Metric(MetricKind.AVERAGE, "平均売上", "売上金額")),
        average_places=4,
    ))
    assert controller.confirm_mapping(preview(controller))
    target = tmp_path / "settings.json"
    outcome = save_settings(target, controller.mapping_confirmation, Cancellation(Event()))
    assert outcome.committed
    return target, requests, controller


def test_ab_disk_round_trip_requires_fresh_confirmation(saved, tmp_path):
    target, requests, original = saved
    settings = load_settings(target)
    assert tuple(s.encoding for s in settings.sources) == (Encoding.UTF8_BOM, Encoding.CP932)
    assert SettingsJson().encode(settings) == target.read_bytes()
    new_requests = []
    for request in reversed(requests):
        path = tmp_path / f"new-{request.source_id}.csv"
        path.write_bytes(request.path.read_bytes())
        new_requests.append(InputRequest(request.source_id, path))
    controller = Controller()
    acquire(controller, tuple(new_requests))
    application = prepare_settings_application(settings, controller.view.inputs, Cancellation(Event()))
    assert controller.apply_settings(application) == Diagnostics()
    assert controller.view.conditions == original.view.conditions
    assert controller.mapping_confirmation is None
    with pytest.raises(TransitionError):
        controller.begin_validation()
    refreshed = preview(controller)
    assert tuple(f.mapping for f in refreshed.files) == tuple(
        f.mapping for f in original.mapping_confirmation.files
    )
    assert tuple(f.encoding for f in refreshed.files) == tuple(s.encoding for s in settings.sources)
    assert controller.confirm_mapping(refreshed)
    assert controller.begin_validation().confirmation.request.conditions == original.view.conditions


@pytest.mark.parametrize(("location", "key", "value", "code"), [
    ((), "extra", True, "settings_unknown_key"),
    (("sources", 0), "input_path", "/secret/input.csv", "settings_unknown_key"),
    ((), "output_path", "output.xlsx", "settings_unknown_key"),
    ((), "credentials", {"password": "secret"}, "settings_unknown_key"),
    (("sources", 0), "source_id", "folder/input.csv", "settings_path"),
    ((), "rows", [["private-detail"]], "settings_unknown_key"),
    ((), "schema_version", 2, "settings_version"),
    ((), "schema_version", True, "settings_version"),
    (("sources", 0), "encoding", "auto", "settings_encoding"),
    ((), "rounding", "TBD", "settings_rounding"),
    ((), "average_places", 2.0, "settings_value"),
    (("columns", 0), "nullable", 1, "settings_value"),
    (("bindings", 0), "source_index", 99, "header_index"),
    (("bindings", 0), "source_id", "C", "settings_value"),
])
def test_rejects_invalid_documents(saved, location, key, value, code):
    document = json.loads(saved[0].read_bytes())
    node = document
    for part in location:
        node = node[part]
    node[key] = value
    with pytest.raises(SettingsError) as caught:
        SettingsJson().decode(json.dumps(document).encode())
    assert caught.value.diagnostics.errors[0].code == code


@pytest.mark.parametrize(("data", "code"), [
    (b'{"schema_version":1,"schema_version":1}', "settings_duplicate_key"),
    (b'[' * 11 + b']' * 11, "settings_depth"),
    (b' ' * (MAX_BYTES + 1), "settings_size"),
    (b'{"[[[[[[[[[[[":1}', "settings_unknown_key"),
    (b'{}', "settings_missing_key"),
], ids=["duplicate-key", "depth", "size", "unknown-key", "missing-key"])
def test_json_guards(data, code):
    with pytest.raises(SettingsError) as caught:
        SettingsJson().decode(data)
    assert caught.value.diagnostics.errors[0].code == code


def test_mismatch_leaves_current_state_unchanged(saved, tmp_path):
    target, (a, b), _ = saved
    changed = tmp_path / "changed.csv"
    changed.write_bytes(b.path.read_bytes().replace("店舗".encode("cp932"), b"branch", 1))
    controller = Controller()
    acquire(controller, (a, InputRequest("B", changed)))
    controller.set_conditions(ab_conditions())
    before = controller.view
    settings = load_settings(target)
    with pytest.raises(SettingsError) as caught:
        prepare_settings_application(settings, before.inputs, Cancellation(Event()))
    assert any(issue.code in {"header_mismatch", "missing_column"}
               for issue in caught.value.diagnostics.errors)
    assert controller.view == before
    with pytest.raises(SettingsError) as caught:
        prepare_settings_application(settings, before.inputs[:1], Cancellation(Event()))
    assert caught.value.diagnostics.errors[0].code == "settings_assignment"
    assert controller.view == before


def test_stale_application_does_not_apply(saved):
    target, _, controller = saved
    application = prepare_settings_application(load_settings(target), controller.view.inputs, Cancellation(Event()))
    controller.remove_inputs(("B",))
    before = controller.view
    diagnostics = controller.apply_settings(application)
    assert diagnostics.errors[0].code == "settings_stale"
    assert controller.view == before


def test_save_uses_allowlist_and_protects_existing_files(saved, tmp_path):
    target, requests, controller = saved
    data = target.read_bytes()
    assert b"0001" not in data
    assert all(str(r.path).encode() not in data for r in requests)
    confirmed = controller.mapping_confirmation
    assert not save_settings(target, confirmed, Cancellation(Event())).committed
    assert target.read_bytes() == data
    original = requests[0].path.read_bytes()
    assert not save_settings(requests[0].path, confirmed, Cancellation(Event())).committed
    assert requests[0].path.read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [target.name, *(r.path.name for r in requests)]
    )


def test_path_in_identifier_cannot_be_written(tmp_path):
    a, _ = generate_ab(tmp_path)
    controller = Controller()
    source_id = "folder/input.csv"
    acquire(controller, (InputRequest(source_id, a.path),))
    conditions = ab_conditions()
    controller.set_conditions(replace(conditions, bindings=tuple(
        replace(binding, source_id=source_id) for binding in conditions.bindings if binding.source_id == "A"
    )))
    assert controller.confirm_mapping(preview(controller))
    target = tmp_path / "rejected.json"
    outcome = save_settings(target, controller.mapping_confirmation, Cancellation(Event()))
    assert not outcome.committed
    assert outcome.diagnostics.errors[0].code == "settings_path"
    assert not target.exists()


def test_cp932_yen_sign_header_round_trip(tmp_path):
    _, b = generate_ab(tmp_path)
    # CP932 の 0x5C は円記号として表示されても Python ではバックスラッシュになる。
    header = "金額\\"
    b.path.write_bytes(b.path.read_bytes().replace("金額円".encode("cp932"), header.encode("cp932"), 1))
    requests = (InputRequest("B", b.path),)
    controller = Controller()
    acquire(controller, requests)
    conditions = ab_conditions()
    conditions = replace(conditions, bindings=tuple(
        replace(binding, source_name=header) if binding.common_name == "売上金額" else binding
        for binding in conditions.bindings if binding.source_id == "B"
    ))
    controller.set_conditions(conditions)
    assert controller.confirm_mapping(preview(controller))
    target = tmp_path / "yen-settings.json"
    outcome = save_settings(target, controller.mapping_confirmation, Cancellation(Event()))
    assert outcome.committed, outcome.diagnostics

    settings = load_settings(target)
    assert settings.sources[0].encoding is Encoding.CP932
    assert settings.sources[0].headers[-1] == header
    assert settings.conditions == conditions

    restored = Controller()
    acquire(restored, requests)
    application = prepare_settings_application(settings, restored.view.inputs, Cancellation(Event()))
    assert restored.apply_settings(application) == Diagnostics()
    assert restored.view.conditions == conditions
    assert restored.confirm_mapping(preview(restored))


@pytest.mark.parametrize(("source_id", "change", "code"), [
    ("A", "remove_bom", "settings_encoding"),
    ("A", "to_cp932", "decode"),
    ("B", "to_utf8", "decode"),
    ("A", "extra_column", "settings_headers"),
    ("A", "swap_columns", "header_mismatch"),
    ("A", "cancel", "settings_cancelled"),
])
def test_reapply_rejection_preserves_state(saved, tmp_path, source_id, change, code):
    target, requests, _ = saved
    request = next(request for request in requests if request.source_id == source_id)
    data = request.path.read_bytes()
    cancelled = Event()
    if change == "remove_bom":
        data = data.decode("utf-8-sig").encode("utf-8")
    elif change == "to_cp932":
        data = data.decode("utf-8-sig").encode("cp932")
    elif change == "to_utf8":
        data = data.decode("cp932").encode("utf-8")
    elif change == "extra_column":
        data = b"".join(line + b",extra\r\n" for line in data.splitlines())
    elif change == "swap_columns":
        rows = data.decode("utf-8-sig").splitlines()
        swapped = []
        for row in rows:
            first, second, rest = row.split(",", 2)
            swapped.append(",".join((second, first, rest)))
        data = ("\r\n".join(swapped) + "\r\n").encode("utf-8-sig")
    else:
        cancelled.set()
    changed = tmp_path / "candidate.csv"
    changed.write_bytes(data)
    controller = Controller()
    acquire(controller, tuple(replace(r, path=changed) if r == request else r for r in requests))
    controller.set_conditions(ab_conditions())
    before = controller.view

    with pytest.raises(SettingsError) as caught:
        prepare_settings_application(load_settings(target), before.inputs, Cancellation(cancelled))

    assert caught.value.diagnostics.errors[0].code == code
    assert controller.view == before


def test_load_fixed_ab_settings(tmp_path):
    document = """{
      "schema_version": 1,
      "sources": [
        {"source_id": "A", "headers": ["注文日", "注文番号", "商品コード", "商品名", "数量", "単価", "売上金額", "店舗"], "encoding": "utf-8-sig"},
        {"source_id": "B", "headers": ["店舗", "受注日", "注文ID", "品番", "品名", "個数", "単価円", "金額円"], "encoding": "cp932"}
      ],
      "columns": [
        {"name": "注文日", "dtype": "date", "nullable": false},
        {"name": "注文番号", "dtype": "text", "nullable": false},
        {"name": "商品コード", "dtype": "text", "nullable": false},
        {"name": "商品名", "dtype": "text", "nullable": false},
        {"name": "数量", "dtype": "number", "nullable": false},
        {"name": "単価", "dtype": "number", "nullable": false},
        {"name": "売上金額", "dtype": "number", "nullable": true},
        {"name": "店舗", "dtype": "text", "nullable": false}
      ],
      "bindings": [
        {"source_id": "A", "source_name": "注文日", "source_index": 0, "common_name": "注文日", "date_format": "YYYY-MM-DD"},
        {"source_id": "A", "source_name": "注文番号", "source_index": 1, "common_name": "注文番号", "date_format": null},
        {"source_id": "A", "source_name": "商品コード", "source_index": 2, "common_name": "商品コード", "date_format": null},
        {"source_id": "A", "source_name": "商品名", "source_index": 3, "common_name": "商品名", "date_format": null},
        {"source_id": "A", "source_name": "数量", "source_index": 4, "common_name": "数量", "date_format": null},
        {"source_id": "A", "source_name": "単価", "source_index": 5, "common_name": "単価", "date_format": null},
        {"source_id": "A", "source_name": "売上金額", "source_index": 6, "common_name": "売上金額", "date_format": null},
        {"source_id": "A", "source_name": "店舗", "source_index": 7, "common_name": "店舗", "date_format": null},
        {"source_id": "B", "source_name": "店舗", "source_index": 0, "common_name": "店舗", "date_format": null},
        {"source_id": "B", "source_name": "受注日", "source_index": 1, "common_name": "注文日", "date_format": "YYYY/MM/DD"},
        {"source_id": "B", "source_name": "注文ID", "source_index": 2, "common_name": "注文番号", "date_format": null},
        {"source_id": "B", "source_name": "品番", "source_index": 3, "common_name": "商品コード", "date_format": null},
        {"source_id": "B", "source_name": "品名", "source_index": 4, "common_name": "商品名", "date_format": null},
        {"source_id": "B", "source_name": "個数", "source_index": 5, "common_name": "数量", "date_format": null},
        {"source_id": "B", "source_name": "単価円", "source_index": 6, "common_name": "単価", "date_format": null},
        {"source_id": "B", "source_name": "金額円", "source_index": 7, "common_name": "売上金額", "date_format": null}
      ],
      "groups": [],
      "metrics": [{"kind": "row_count", "output_name": "件数", "column": null}],
      "period": null,
      "period_column": null,
      "average_places": 2,
      "rounding": "ROUND_HALF_UP"
    }"""
    target = tmp_path / "fixed-ab.json"
    target.write_text(document, encoding="utf-8")

    settings = load_settings(target)

    assert settings.conditions == ab_conditions()
    assert json.loads(SettingsJson().encode(settings)) == json.loads(document)
