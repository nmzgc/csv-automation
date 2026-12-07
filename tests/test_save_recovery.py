from pathlib import Path
import stat
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from csv_automation.diagnostics import Result
from csv_automation.save_recovery import SaveRecoveryRecord, _is_link, recover_startup


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return tmp_path / "CsvAutomation" / "save-recovery"


@pytest.fixture
def temporary(tmp_path):
    return tmp_path.resolve() / (".csv-automation-" + "a" * 32 + ".tmp")


@pytest.mark.parametrize("approved", [True, False])
def test_startup_confirms_once_and_cleans_record(recovery, temporary, approved):
    SaveRecoveryRecord().register(temporary)
    temporary.touch()
    confirm, notify = Mock(return_value=approved), Mock()

    recover_startup(confirm, notify)
    recover_startup(confirm, notify)

    confirm.assert_called_once_with(temporary)
    notify.assert_not_called()
    assert temporary.exists() is not approved
    assert list(recovery.iterdir()) == []


def test_missing_records_and_targets_are_silent(recovery, temporary):
    confirm, notify = Mock(), Mock()
    recover_startup(confirm, notify)
    SaveRecoveryRecord().register(temporary)
    pending = recovery / "incomplete.pending"
    pending.write_text(str(temporary), encoding="utf-8")

    recover_startup(confirm, notify)

    confirm.assert_not_called()
    notify.assert_not_called()
    assert list(recovery.iterdir()) == [pending]


@pytest.mark.parametrize("data", [b"\xff", b"relative.tmp", b""])
def test_corrupt_record_does_not_interrupt_recovery(recovery, temporary, data):
    SaveRecoveryRecord().register(temporary)
    temporary.touch()
    (recovery / ("0" * 32 + ".path")).write_bytes(data)
    confirm, notify = Mock(return_value=True), Mock()

    recover_startup(confirm, notify)

    confirm.assert_called_once_with(temporary)
    notify.assert_called_once()
    assert not temporary.exists()
    assert list(recovery.iterdir()) == []


@pytest.mark.parametrize("kind", ["wrong_name", "directory", "link", "linked_parent"])
def test_unsafe_target_is_kept_and_record_removed(recovery, temporary, kind):
    original = temporary.parent / "original.csv"
    original.touch()
    if kind == "wrong_name":
        temporary = original
    elif kind == "directory":
        temporary.mkdir()
    else:
        try:
            if kind == "link":
                temporary.symlink_to(original)
            else:
                real_parent = temporary.parent / "real"
                real_parent.mkdir()
                (real_parent / temporary.name).touch()
                alias = temporary.parent / "alias"
                alias.symlink_to(real_parent, target_is_directory=True)
                temporary = alias / temporary.name
        except OSError as error:
            pytest.skip(f"シンボリックリンクを作成できません ({error})")
    SaveRecoveryRecord().register(temporary)
    confirm, notify = Mock(), Mock()

    recover_startup(confirm, notify)

    confirm.assert_not_called()
    notify.assert_called_once()
    assert str(temporary) in notify.call_args.args[0]
    assert temporary.exists()
    assert original.exists()
    assert list(recovery.iterdir()) == []


def test_replacement_during_confirmation_is_kept(recovery, temporary):
    SaveRecoveryRecord().register(temporary)
    temporary.touch()
    notify = Mock()

    def replace_and_confirm(path):
        path.rename(path.with_suffix(".old"))
        path.write_text("replacement", encoding="utf-8")
        return True

    recover_startup(replace_and_confirm, notify)

    notify.assert_called_once()
    assert temporary.read_text(encoding="utf-8") == "replacement"
    assert list(recovery.iterdir()) == []


def test_read_failure_allows_other_records_to_be_processed(recovery, temporary, monkeypatch):
    SaveRecoveryRecord().register(temporary)
    temporary.touch()
    unreadable = recovery / ("0" * 32 + ".path")
    unreadable.touch()
    read_bytes = Path.read_bytes

    def read(path):
        if path == unreadable:
            raise PermissionError
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    confirm, notify = Mock(return_value=True), Mock()

    recover_startup(confirm, notify)

    notify.assert_called_once()
    confirm.assert_called_once_with(temporary)
    assert not temporary.exists()
    assert list(recovery.iterdir()) == [unreadable]


def test_failed_delete_retains_record_for_retry(recovery, temporary, monkeypatch):
    SaveRecoveryRecord().register(temporary)
    temporary.touch()
    unlink = Path.unlink

    def deny_delete(path, *args, **kwargs):
        if path == temporary:
            raise PermissionError
        return unlink(path, *args, **kwargs)

    confirm, notify = Mock(return_value=True), Mock()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny_delete)
        recover_startup(confirm, notify)

    notify.assert_called_once()
    assert str(temporary) in notify.call_args.args[0]
    assert temporary.exists()
    assert len(list(recovery.glob("*.path"))) == 1

    recover_startup(confirm, notify)

    assert confirm.call_count == 2
    assert not temporary.exists()
    assert list(recovery.iterdir()) == []


@pytest.mark.parametrize(("tag", "is_link"), [
    (0xA000000C, True),  # IO_REPARSE_TAG_SYMLINK
    (0xA0000003, True),  # IO_REPARSE_TAG_MOUNT_POINT
    (0x9000001A, False),  # IO_REPARSE_TAG_CLOUD
])
def test_windows_link_detection_uses_reparse_tag(tag, is_link):
    info = SimpleNamespace(
        st_mode=stat.S_IFDIR,
        st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
        st_reparse_tag=tag,
    )
    assert _is_link(info) is is_link


def test_failed_record_deletion_notifies_with_record_path(recovery, temporary, monkeypatch):
    SaveRecoveryRecord().register(temporary)
    record, = recovery.glob("*.path")
    unlink = Path.unlink

    def fail_record(path, *args, **kwargs):
        if path == record:
            raise PermissionError("private exception")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_record)
    notify = Mock()
    results = recover_startup(Mock(), notify)

    notify.assert_called_once()
    assert str(record) in notify.call_args.args[0]
    assert record.exists()
    assert Result.CLEANUP in results
