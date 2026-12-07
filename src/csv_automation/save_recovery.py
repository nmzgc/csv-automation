"""異常終了後に残った出力一時ファイルを識別するためのパス記録。"""

from collections.abc import Callable
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from .app_data import app_data_directory
from .diagnostics import Result
from .saving import SAVE_TEMPORARY_PREFIX, SAVE_TEMPORARY_SUFFIX


_TEMPORARY_NAME = re.compile(
    re.escape(SAVE_TEMPORARY_PREFIX) + r"[0-9a-f]{32}" + re.escape(SAVE_TEMPORARY_SUFFIX)
)


# Windows SDK values are also needed when testing away from Windows.
_IO_REPARSE_TAG_SYMLINK = 0xA000000C
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


class RecoveryRecordError(OSError):
    """回復用のパスを記録できなかった。"""


class SaveRecoveryRecord:
    def __init__(self) -> None:
        self._temporary: Path | None = None
        self._record: Path | None = None

    def register(self, temporary: Path) -> None:
        try:
            directory = _recovery_directory()
        except OSError as error:
            raise RecoveryRecordError() from error
        key = uuid4().hex
        staging = directory / f"{key}.pending"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with staging.open("x", encoding="utf-8") as stream:
                stream.write(str(temporary))
                stream.flush()
                os.fsync(stream.fileno())
            record = directory / f"{key}.path"
            staging.rename(record)
        except (OSError, UnicodeError) as error:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass
            raise RecoveryRecordError() from error
        self._temporary, self._record = temporary, record

    def clear(self) -> None:
        if self._record is not None:
            self._record.unlink(missing_ok=True)

    def clear_if_removed(self) -> None:
        if self._record is not None and self._temporary is not None:
            try:
                self._temporary.lstat()
            except FileNotFoundError:
                self.clear()


def _recovery_directory() -> Path:
    return app_data_directory() / "save-recovery"


class _UnsafeRecoveryTarget(ValueError):
    pass


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in (
        _IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT,
    )


def _inspect_temporary(path: Path) -> os.stat_result:
    for parent in reversed(path.parents):
        info = parent.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise _UnsafeRecoveryTarget()
    info = path.lstat()
    if not _TEMPORARY_NAME.fullmatch(path.name) or not stat.S_ISREG(info.st_mode) or _is_link(info):
        raise _UnsafeRecoveryTarget()
    return info


def _recover_record(
    record: Path, confirm_delete: Callable[[Path], bool], notify: Callable[[str], None]
) -> tuple[Result, ...]:
    results = []
    notice_path = record
    try:
        info = record.lstat()
        if _is_link(info) or not stat.S_ISREG(info.st_mode):
            raise _UnsafeRecoveryTarget()
        raw = record.read_bytes().decode("utf-8")
        path = Path(raw)
        if not path.is_absolute() or ".." in path.parts or "\0" in raw:
            raise _UnsafeRecoveryTarget()
        notice_path = path
        identity = _inspect_temporary(path)
        if confirm_delete(path):
            current = _inspect_temporary(path)
            if not os.path.samestat(identity, current):
                raise _UnsafeRecoveryTarget()
            path.unlink()
        else:
            results.append(Result.SKIPPED)
    except FileNotFoundError:
        pass
    except (UnicodeError, _UnsafeRecoveryTarget):
        results.append(Result.UNSAFE_RECOVERY)
        notify(
            "回復記録の内容または対象ファイルを安全に確認できなかったため、削除しませんでした。"
            f"\n\n{notice_path}"
        )
    except OSError:
        notify(f"一時ファイルの回復処理を完了できませんでした。次回起動時に再確認します。\n\n{notice_path}")
        return (Result.IO,)

    try:
        record.unlink(missing_ok=True)
    except OSError:
        results.append(Result.CLEANUP)
        notify(f"回復記録を削除できませんでした。次回起動時に再確認します。\n\n{record}")

    return tuple(results)


def recover_startup(
    confirm_delete: Callable[[Path], bool], notify: Callable[[str], None]
) -> tuple[Result, ...]:
    """公開済みの回復記録を処理し、確認と通知だけを呼び出し元に委ねる。"""
    try:
        records = sorted(record for record in _recovery_directory().iterdir() if record.suffix == ".path")
    except FileNotFoundError:
        return (Result.SUCCEEDED,)
    except OSError:
        notify("回復記録を読み取れませんでした。")
        return (Result.FAILED, Result.IO)

    results = dict.fromkeys(result for record in records
                            for result in _recover_record(record, confirm_delete, notify))
    if results.keys() - {Result.SKIPPED}:
        return (Result.FAILED, *results)
    return (Result.SKIPPED,) if results else (Result.SUCCEEDED,)
