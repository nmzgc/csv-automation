"""Tkを起動せず、画面と同じ作業コピーとワーカー配送でE2を検証する。"""

from dataclasses import replace
from threading import Event, get_ident

import pytest

from csv_automation import input_delivery
from csv_automation.conditions_edit import ConditionsDraft, issue_location
from csv_automation.contracts import CommonColumn, DataType, Encoding, Metric, MetricKind, MissingBindings, Period
from csv_automation.input_delivery import ConfirmationFinished, InputDelivery
from csv_automation.state import Controller, State, TransitionError
from csv_automation.validation_pipeline import StreamingValidationPipeline
from test_input_delivery import add_file, drain_until
from tools.p2_fixtures import ab_conditions, generate_ab


def prepare(delivery):
    delivery.start_confirmation()
    assert delivery.preparing_confirmation
    drain_until(delivery, lambda: not delivery.preparing_confirmation)
    return delivery.controller.confirmation_preview


def edit_ab(delivery, tmp_path):
    controller = delivery.controller
    a, b = generate_ab(tmp_path)
    delivery.add((a.path, b.path))
    drain_until(delivery, lambda: controller.view.state is State.UNVALIDATED)
    draft = ConditionsDraft(controller)
    expected = ab_conditions()
    for column in expected.columns:
        draft.set_column(column)
    for snapshot, key in zip(controller.view.inputs, ("A", "B"), strict=True):
        delivery.select_preview(snapshot.source_id)
        drain_until(delivery, lambda: delivery.preview is not None)
        preview = delivery.preview.preview
        assert preview is not None
        bindings = [binding for binding in expected.bindings if binding.source_id == key]
        for binding in bindings:
            assert preview.actual_headers[binding.source_index] == binding.source_name
            draft.set_binding(snapshot.source_id, preview.actual_headers, binding.source_index,
                              binding.common_name, binding.date_format)
        assert not draft.missing_columns(snapshot.source_id, preview.actual_headers)
    draft.groups.append("店舗")
    draft.period_column, draft.period = "注文日", Period.MONTH
    draft.metrics.append(Metric(MetricKind.AVERAGE, "平均売上", "売上金額"))
    draft.average_places = 3
    draft.apply()
    return controller


def test_spec_ab_edits_prepare_then_requires_explicit_confirmation(tmp_path, monkeypatch):
    delivery = InputDelivery(Controller())
    controller = edit_ab(delivery, tmp_path)
    calls = []
    real_prepare = input_delivery.prepare_confirmation

    def record_worker(request):
        calls.append(get_ident())
        return real_prepare(request)

    monkeypatch.setattr(input_delivery, "prepare_confirmation", record_worker)
    preview = prepare(delivery)
    assert len(calls) == 1 and calls[0] != get_ident()
    assert controller.mapping_confirmation is None
    assert delivery.can_confirm_mapping
    with pytest.raises(TransitionError, match="列対応を確認"):
        controller.begin_run()

    a, b = preview.files
    assert (a.encoding, b.encoding) == (Encoding.UTF8_BOM, Encoding.CP932)
    assert (a.record_count, b.record_count) == (3, 3)
    assert b.mapping.headers[:2] == ("店舗", "受注日")
    assert b.mapping.matched_bindings[1].common_name == "注文日"
    assert b.mapping.matched_bindings[1].date_format == "YYYY/MM/DD"
    assert b.sample[:2] == ("東", "2024/01/03")
    conditions = preview.request.conditions
    assert (conditions.groups, conditions.period, conditions.average_places) == (("店舗",), Period.MONTH, 3)
    assert conditions.metrics == (Metric(MetricKind.AVERAGE, "平均売上", "売上金額"),)
    delivery.confirm_mapping()
    assert controller.mapping_confirmation is preview
    assert not delivery.can_confirm_mapping
    assert not controller.view.can_save
    controller.begin_validation()


@pytest.mark.parametrize("apply", [False, True])
def test_opening_editor_immediately_disallows_saving_a_real_result(tmp_path, apply):
    delivery = InputDelivery(Controller())
    controller = edit_ab(delivery, tmp_path)
    prepare(delivery)
    delivery.confirm_mapping()
    request = controller.begin_validation()
    assert controller.finish_validation(request, StreamingValidationPipeline().run_aggregation(request))
    before = controller.view
    assert before.can_save

    draft = ConditionsDraft(controller)
    assert controller.view.conditions is before.conditions
    assert controller.view.generation.conditions == before.generation.conditions + 1
    assert controller.mapping_confirmation is None
    assert controller.validated_output is None
    assert not controller.view.can_save
    with pytest.raises(TransitionError):
        controller.begin_save()

    # 完成していない編集も、確定するまでは旧条件を書き換えない。
    draft.metrics.clear()
    with pytest.raises(ValueError):
        draft.apply()
    assert controller.view.conditions is before.conditions
    assert not controller.view.can_save
    if apply:
        draft.metrics.extend(before.conditions.metrics)
        draft.average_places = 4
        draft.apply()
        assert controller.view.conditions.average_places == 4
    else:
        # 編集画面を閉じると、反映していない作業コピーは破棄される。
        del draft
        assert controller.view.conditions is before.conditions
        assert controller.mapping_confirmation is None
        with pytest.raises(TransitionError, match="列対応を確認"):
            controller.begin_run()
    assert not controller.view.can_save


def test_missing_unmapped_header_mismatch_and_locations(tmp_path):
    delivery = InputDelivery(Controller())
    controller = delivery.controller
    snapshot = add_file(delivery, tmp_path / "input.csv", b"actual,extra\n1,2\n")
    draft = ConditionsDraft(controller)
    draft.set_column(CommonColumn("商品", DataType.TEXT))
    draft.set_column(CommonColumn("任意", DataType.TEXT, True))
    draft.metrics.append(Metric(MetricKind.ROW_COUNT, "行数"))
    assert [c.name for c in draft.missing_columns(snapshot.source_id, ("actual", "extra"))] == ["商品", "任意"]
    draft.apply()
    with pytest.raises(MissingBindings) as error:
        delivery.start_confirmation()
    assert delivery.incomplete_mapping.locations == error.value.locations == ((snapshot.source_id, "商品"),)

    draft = ConditionsDraft(controller)
    assert delivery.incomplete_mapping is None
    draft.set_binding(snapshot.source_id, ("old", "extra"), 0, "商品")
    assert [c.name for c in draft.missing_columns(snapshot.source_id, ("actual", "extra"))] == ["商品", "任意"]
    draft.apply()
    preview = prepare(delivery)
    mapping = preview.files[0].mapping
    assert [(c.source_name, c.source_index) for c in mapping.unmapped_columns] == [("actual", 0), ("extra", 1)]
    assert [c.name for c in mapping.missing_columns] == ["商品", "任意"]
    assert [i.code for i in mapping.diagnostics.errors] == ["header_mismatch", "missing_column"]
    issue = mapping.diagnostics.errors[0]
    assert "元列位置1の" in issue.message
    assert issue_location(issue, snapshot.source_id, snapshot.path.name) == f"{snapshot.source_id}（input.csv） / 列 商品"
    assert controller.view.conditions.bindings[0].source_index == 0
    assert not delivery.can_confirm_mapping
    with pytest.raises(ValueError, match="照合エラー"):
        delivery.confirm_mapping()
    with pytest.raises(TransitionError, match="照合エラー"):
        controller.begin_run()

    draft = ConditionsDraft(controller)
    draft.set_binding(snapshot.source_id, ("actual", "extra"), 0, "商品")
    assert [c.name for c in draft.missing_columns(snapshot.source_id, ("actual", "extra"))] == ["任意"]
    draft.apply()
    mapping = prepare(delivery).files[0].mapping
    assert [(c.source_name, c.source_index) for c in mapping.unmapped_columns] == [("extra", 1)]
    assert [c.name for c in mapping.missing_columns] == ["任意"]
    assert delivery.can_confirm_mapping


def test_input_change_expires_pending_and_confirmed_review(tmp_path):
    delivery = InputDelivery(Controller())
    controller = edit_ab(delivery, tmp_path)
    pending = prepare(delivery)
    controller.set_conditions(replace(controller.view.conditions, average_places=0))
    assert not delivery.can_confirm_mapping
    assert not controller.confirm_mapping(pending)
    confirmed = prepare(delivery)
    delivery.confirm_mapping()

    delivery.reload((controller.view.inputs[1].source_id,))
    assert controller.mapping_confirmation is None
    assert not controller.confirm_mapping(confirmed)
    assert not controller.view.can_save
    drain_until(delivery, lambda: controller.view.state is State.UNVALIDATED)
    with pytest.raises(MissingBindings):
        delivery.start_confirmation()


def test_confirmation_read_error_shows_file_and_record(tmp_path):
    delivery = InputDelivery(Controller())
    snapshot = add_file(delivery, tmp_path / "invalid.csv", b"actual\n1\n2,extra\n")
    draft = ConditionsDraft(delivery.controller)
    draft.set_column(CommonColumn("商品", DataType.TEXT))
    draft.metrics.append(Metric(MetricKind.ROW_COUNT, "行数"))
    draft.set_binding(snapshot.source_id, ("actual",), 0, "商品")
    draft.apply()
    assert prepare(delivery) is None
    issue = delivery.controller.view.diagnostics.errors[0]
    assert delivery.confirmation_failure_source == snapshot.source_id
    assert issue_location(issue) == f"{snapshot.source_id} / データレコード 2 / 物理行 3"


def test_cancel_waits_for_confirmation_worker_and_leaves_mapping_unconfirmed(tmp_path, monkeypatch):
    delivery = InputDelivery(Controller())
    controller = edit_ab(delivery, tmp_path)
    prepare(delivery)
    delivery.confirm_mapping()
    real_prepare = input_delivery.prepare_confirmation
    entered, release = Event(), Event()

    def wait(request):
        entered.set()
        assert release.wait(5)
        return real_prepare(request)

    monkeypatch.setattr(input_delivery, "prepare_confirmation", wait)
    try:
        delivery.start_confirmation()
        assert entered.wait(5)
        assert delivery.cancel()
        assert controller.view.cancel_requested
        assert controller.view.state is State.RUNNING
        assert delivery.preparing_confirmation
    finally:
        release.set()
    drain_until(delivery, lambda: not delivery.preparing_confirmation)
    assert controller.view.state is State.UNVALIDATED
    assert not controller.view.cancel_requested
    assert not controller.view.close_requested
    assert controller.confirmation_preview is None
    assert controller.mapping_confirmation is None
    assert not delivery.can_confirm_mapping
    with pytest.raises(TransitionError, match="列対応を確認"):
        controller.begin_run()
    assert prepare(delivery) is not None
    assert delivery.can_confirm_mapping


def test_close_waits_for_confirmation_worker_and_rejects_old_notifications(tmp_path, monkeypatch):
    delivery = InputDelivery(Controller())
    controller = edit_ab(delivery, tmp_path)
    old = prepare(delivery)
    real_prepare = input_delivery.prepare_confirmation
    entered, release = Event(), Event()

    def wait(request):
        entered.set()
        assert release.wait(5)
        return real_prepare(request)

    monkeypatch.setattr(input_delivery, "prepare_confirmation", wait)
    try:
        delivery.start_confirmation()
        assert entered.wait(5)
        delivery.events.put(ConfirmationFinished(old.request, old))
        delivery.drain()
        assert delivery.preparing_confirmation
        assert controller.view.state is State.RUNNING
        delivery.request_close(lambda: True)
        assert not delivery.ready_to_close
        assert controller.view.cancel_requested
    finally:
        release.set()
    drain_until(delivery, lambda: delivery.ready_to_close)
    assert controller.confirmation_preview is None
    assert not delivery.can_confirm_mapping


def test_mapping_uses_exact_header_even_when_preview_shortens_it(tmp_path):
    delivery = InputDelivery(Controller())
    header = "先頭" * 70 + "\n末尾"
    snapshot = add_file(delivery, tmp_path / "quoted.csv", f'"{header}"\r\nvalue\r\n'.encode())
    draft = ConditionsDraft(delivery.controller)
    delivery.select_preview(snapshot.source_id)
    drain_until(delivery, lambda: delivery.preview is not None)
    preview = delivery.preview.preview
    assert preview.headers[0].endswith("…")
    assert preview.actual_headers == (header,)
    draft.set_column(CommonColumn("項目", DataType.TEXT))
    draft.metrics.append(Metric(MetricKind.ROW_COUNT, "行数"))
    draft.set_binding(snapshot.source_id, preview.actual_headers, 0, "項目")
    draft.apply()
    assert prepare(delivery).files[0].mapping.matched_bindings[0].source_name == header
    assert delivery.can_confirm_mapping
