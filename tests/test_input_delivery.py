from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep

import pytest

from csv_automation import reading
from csv_automation.contracts import Encoding
from csv_automation.input_delivery import (
    AcquisitionFinished, AcquisitionProgress, InputDelivery, PREVIEW_CELL_CHARS, PREVIEW_ROWS,
)
from csv_automation.ports import AcquisitionOutcome
from csv_automation.reading import AcquisitionStage
from csv_automation.state import Controller, State, TransitionError


def drain_until(delivery, condition):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        delivery.drain()
        if condition():
            return
        sleep(0.005)
    pytest.fail("入力処理の通知が届きませんでした")


def add_file(delivery, path, content=b"header\nold\n"):
    path.write_bytes(content)
    delivery.add((path,))
    drain_until(delivery, lambda: delivery.controller.view.state is State.UNVALIDATED)
    return delivery.controller.view.inputs[-1]


@pytest.fixture
def delivery():
    return InputDelivery(Controller())


@pytest.fixture
def blocked_read(monkeypatch):
    entered, release = Event(), Event()
    real_open = reading._open_readonly

    def wait_before_open(path):
        entered.set()
        assert release.wait(5)
        return real_open(path)

    monkeypatch.setattr(reading, "_open_readonly", wait_before_open)
    try:
        yield entered, release
    finally:
        release.set()


def test_owner_can_dispatch_progress_while_file_read_is_blocked(delivery, blocked_read, tmp_path):
    entered, release = blocked_read
    path = tmp_path / "data.csv"
    path.write_bytes(b"a\n1\n")
    delivery.add((path,))
    assert delivery.stage is AcquisitionStage.RESOLVING
    drain_until(delivery, lambda: entered.is_set() and delivery.stage is AcquisitionStage.READING)
    assert delivery.controller.view.state is State.ACQUIRING
    assert delivery.controller.view.inputs == ()
    with pytest.raises(TransitionError):
        delivery.add((path,))
    with pytest.raises(TransitionError):
        delivery.controller.clear_inputs()
    release.set()
    drain_until(delivery, lambda: delivery.controller.view.state is State.UNVALIDATED)
    assert delivery.controller.view.inputs[0].path == path.resolve()


def test_old_forged_and_duplicate_notifications_do_not_settle_current_operation(
    delivery, blocked_read, tmp_path,
):
    entered, release = blocked_read
    path = tmp_path / "data.csv"
    path.write_bytes(b"a\n1\n")
    delivery.add((path,))
    drain_until(delivery, entered.is_set)
    old = delivery._operation
    release.set()
    drain_until(delivery, lambda: delivery.controller.view.state is State.UNVALIDATED)

    entered.clear()
    release.clear()
    saved = delivery.controller.view.inputs[0]
    delivery.reload((saved.source_id,))
    drain_until(delivery, lambda: entered.is_set() and delivery.stage is AcquisitionStage.READING)
    current = delivery._operation
    for token in (old, replace(current)):
        delivery.events.put(AcquisitionProgress(token, AcquisitionStage.VERIFYING))
        delivery.events.put(AcquisitionFinished(token, AcquisitionOutcome((saved,))))
    delivery.events.put(AcquisitionProgress(current, AcquisitionStage.CHECKING))
    assert not delivery.drain()
    assert delivery.stage is AcquisitionStage.READING
    assert delivery.controller.view.state is State.ACQUIRING
    release.set()
    drain_until(delivery, lambda: delivery.controller.view.state is State.UNVALIDATED)
    settled = delivery.controller.view
    delivery.events.put(AcquisitionFinished(current, AcquisitionOutcome((saved,))))
    assert not delivery.drain()
    assert delivery.controller.view.inputs is settled.inputs
    assert delivery.controller.view.generation == settled.generation


def test_cancel_discards_even_success_already_waiting_in_queue(delivery, tmp_path):
    path = tmp_path / "data.csv"
    path.write_bytes(b"a\n1\n")
    delivery.add((path,))
    resolved = delivery.events.get(timeout=5)
    delivery.events.put(resolved)
    delivery.drain()
    while True:
        event = delivery.events.get(timeout=5)
        if isinstance(event, AcquisitionFinished):
            break
    assert event.outcome.snapshots
    delivery.events.put(event)
    assert delivery.cancel()
    assert not delivery.cancel()
    assert delivery.controller.view.state is State.ACQUIRING
    delivery.drain()
    assert delivery.controller.view.state is State.EMPTY
    assert "中断" in delivery.acquisition_message
    assert "一括不採用" in delivery.acquisition_message
    assert delivery.controller.view.diagnostics.total_errors == 0


def test_cancel_during_read_keeps_old_snapshot(delivery, blocked_read, tmp_path):
    entered, release = blocked_read
    release.set()
    old = add_file(delivery, tmp_path / "old.csv")
    entered.clear()
    release.clear()
    path = tmp_path / "new.csv"
    path.write_bytes(b"a\nnew\n")

    delivery.add((path,))
    drain_until(delivery, entered.is_set)
    assert delivery.cancel()
    assert delivery.controller.view.state is State.ACQUIRING
    release.set()
    drain_until(delivery, lambda: delivery.controller.view.state is State.UNVALIDATED)

    view = delivery.controller.view
    assert view.inputs == (old,)
    assert view.inputs[0] is old
    assert view.diagnostics.total_errors == 0
    assert "中断" in delivery.acquisition_message
    assert "再検証" in delivery.acquisition_message


def test_cancel_during_path_resolution_does_not_start_read(delivery, monkeypatch, tmp_path):
    entered, release = Event(), Event()
    path = tmp_path / "data.csv"
    path.write_bytes(b"a\n1\n")
    real_resolve = Path.resolve
    acquired = Event()

    def blocked_resolve(candidate, *, strict=False):
        if candidate == path and strict:
            entered.set()
            assert release.wait(5)
        return real_resolve(candidate, strict=strict)

    real_acquire = reading.SnapshotAcquirer.acquire

    def track_acquire(acquirer, *args, **kwargs):
        acquired.set()
        return real_acquire(acquirer, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", blocked_resolve)
    monkeypatch.setattr(reading.SnapshotAcquirer, "acquire", track_acquire)
    delivery.add((path,))
    try:
        assert entered.wait(5)
        assert delivery.stage is AcquisitionStage.RESOLVING
        assert delivery.cancel()
        assert delivery.controller.view.state is State.ACQUIRING
    finally:
        release.set()
    drain_until(delivery, lambda: delivery.controller.view.state is State.EMPTY)

    assert not acquired.is_set()
    assert delivery.controller.view.inputs == ()
    assert delivery.controller.view.diagnostics.total_errors == 0
    assert "中断" in delivery.acquisition_message


def test_duplicate_path_addition_keeps_old_snapshot(delivery, tmp_path):
    path = tmp_path / "data.csv"
    old = add_file(delivery, path)
    path.write_bytes(b"a\nnew\n")

    delivery.add((path,))
    drain_until(delivery, lambda: delivery.controller.view.state is State.UNVALIDATED)

    view = delivery.controller.view
    assert view.inputs == (old,)
    assert view.inputs[0] is old
    assert view.diagnostics.errors[0].code == "acquisition_request"
    assert "重複入力" in view.diagnostics.errors[0].message


def test_progress_arriving_after_cancel_is_ignored(delivery, blocked_read, tmp_path):
    entered, release = blocked_read
    path = tmp_path / "data.csv"
    path.write_bytes(b"a\n1\n")
    delivery.add((path,))
    drain_until(delivery, lambda: entered.is_set() and delivery.stage is AcquisitionStage.READING)

    assert delivery.cancel()
    delivery.events.put(AcquisitionProgress(delivery._operation, AcquisitionStage.VERIFYING))
    assert not delivery.drain()
    assert delivery.stage is AcquisitionStage.READING
    assert delivery.controller.view.state is State.ACQUIRING
    assert delivery.controller.view.cancel_requested
    release.set()
    drain_until(delivery, lambda: delivery.controller.view.state is State.EMPTY)


def test_close_decline_continues_and_confirm_waits_for_worker(delivery, blocked_read, tmp_path):
    entered, release = blocked_read
    path = tmp_path / "data.csv"
    path.write_bytes(b"a\n1\n")
    delivery.add((path,))
    drain_until(delivery, entered.is_set)

    delivery.request_close(lambda: False)
    assert not delivery.controller.view.close_requested
    assert not delivery.controller.view.cancel_requested
    delivery.request_close(lambda: True)
    assert delivery.controller.view.close_requested
    assert delivery.controller.view.cancel_requested
    assert not delivery.ready_to_close
    delivery.request_close(lambda: pytest.fail("終了確認を繰り返しました"))
    release.set()
    drain_until(delivery, lambda: delivery.ready_to_close)
    assert delivery.controller.view.inputs == ()


def test_partial_acquisition_failure_keeps_only_old_snapshot(delivery, monkeypatch, tmp_path):
    old = add_file(delivery, tmp_path / "old.csv")
    first, second = tmp_path / "first.csv", tmp_path / "second.csv"
    first.write_bytes(b"a\nfirst\n")
    second.write_bytes(b"a\nsecond\n")
    real_open = reading._open_readonly
    opened = []

    def fail_second(path):
        opened.append(path.name)
        if path.name == second.name:
            raise OSError
        return real_open(path)

    monkeypatch.setattr(reading, "_open_readonly", fail_second)
    delivery.add((first, second))
    drain_until(delivery, lambda: delivery.controller.view.state is State.UNVALIDATED)
    assert opened == [first.name, second.name]
    view = delivery.controller.view
    assert len(view.inputs) == 1 and view.inputs[0] is old
    assert view.diagnostics.errors[0].code == "io"
    assert "一括不採用" in delivery.acquisition_message
    assert "再検証" in delivery.acquisition_message


def test_preview_from_snapshot_with_limit_encoding_change_and_reload(delivery, tmp_path):
    path = tmp_path / "data.csv"
    long_field = "長" * (PREVIEW_CELL_CHARS + 1)
    old = add_file(delivery, path, ("列\n" + (long_field + "\n") * 102).encode("cp932"))
    path.write_bytes("列\n新しい内容\n".encode("cp932"))
    delivery.select_preview(old.source_id)
    drain_until(delivery, lambda: delivery.preview is not None)
    preview = delivery.preview.preview
    assert preview.encoding is Encoding.CP932
    assert preview.record_count == 102
    assert len(preview.rows) == PREVIEW_ROWS
    assert preview.rows[0] == (long_field[:PREVIEW_CELL_CHARS] + "…",)

    delivery.controller.set_encoding(old.source_id, Encoding.UTF8)
    delivery.select_preview(old.source_id)
    drain_until(delivery, lambda: delivery.preview is not None)
    assert delivery.preview.preview is None
    assert delivery.preview.diagnostics.total_errors == 1
    delivery.controller.set_encoding(old.source_id, Encoding.CP932)

    delivery.reload((old.source_id,))
    drain_until(delivery, lambda: delivery.controller.view.state is State.UNVALIDATED)
    assert delivery.controller.view.inputs[0].encoding is Encoding.CP932
    delivery.select_preview(old.source_id)
    drain_until(delivery, lambda: delivery.preview is not None)
    assert delivery.preview.preview.rows == (("新しい内容",),)
    delivery.controller.remove_inputs((old.source_id,))
    delivery.select_preview(None)
    assert delivery.preview is None
    assert delivery.controller.view.state is State.EMPTY
    assert path.read_bytes() == "列\n新しい内容\n".encode("cp932")


def test_preview_selection_change_drops_old_job_and_keeps_new_one(delivery, monkeypatch, tmp_path):
    first = add_file(delivery, tmp_path / "first.csv", b"a\nfirst\n")
    second = add_file(delivery, tmp_path / "second.csv", b"a\nsecond\n")
    entered, release = Event(), Event()
    stream = reading.CsvReader.stream

    def block_first(reader, snapshot, cancel):
        if snapshot is first:
            entered.set()
            assert release.wait(5)
        return stream(reader, snapshot, cancel)

    monkeypatch.setattr(reading.CsvReader, "stream", block_first)
    delivery.select_preview(first.source_id)
    try:
        assert entered.wait(5)
        delivery.select_preview(second.source_id)
        assert delivery.preview is None
    finally:
        release.set()
    drain_until(delivery, lambda: delivery.preview is not None)
    assert delivery.preview.request.snapshot is second
    assert delivery.preview.preview.rows == (("second",),)


def test_delivery_cannot_drain_from_worker(delivery):
    errors = []

    def drain_from_worker():
        try:
            delivery.drain()
        except TransitionError as error:
            errors.append(error)

    thread = Thread(target=drain_from_worker)
    thread.start()
    thread.join(timeout=5)
    assert len(errors) == 1
