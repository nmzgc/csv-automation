"""D-13の非置換保存。準備と確定は同じ保存ワーカーが担当する。"""

import os
from pathlib import Path
from typing import BinaryIO, Callable
from uuid import uuid4

from .contracts import Diagnostics, InputSnapshot, Issue
from .ports import CancelToken, SaveOutcome


SAVE_TEMPORARY_PREFIX = ".csv-automation-"
SAVE_TEMPORARY_SUFFIX = ".tmp"


class SaveTargetError(ValueError):
    """保存先が入力または保存形式の制約を満たさない。"""


class SaveCancelled(Exception):
    """確定前に中断された。"""


class SaveTemporaryExists(FileExistsError):
    """排他作成に失敗し、一時ファイルを所有していない。"""


def check_cancel(cancel: CancelToken) -> None:
    if cancel.is_cancelled:
        raise SaveCancelled("保存を中断しました")


def _check_target(target: Path, inputs: tuple[InputSnapshot, ...]) -> None:
    target_path = target.resolve()
    for snapshot in inputs:
        if target_path == snapshot.path.resolve():
            raise SaveTargetError("入力と出力先が同じ実体を参照しています")
        try:
            same_file = target.samefile(snapshot.path)
        except FileNotFoundError:
            continue
        if same_file:
            raise SaveTargetError("入力と出力先が同じ実体を参照しています")

    # lstat sees dangling links as existing directory entries as well.
    try:
        target.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError(f"同名の保存先が既に存在します: {target}")


class NonReplacingSave:
    def __init__(self, temporary: Path, target: Path, identity: os.stat_result):
        self._temporary = temporary
        self._target = target
        self._identity = identity
        self._pending = True

    def _check_temporary(self) -> None:
        if not os.path.samestat(self._identity, self._temporary.lstat()):
            raise OSError("一時ファイルの実体が変わりました")

    def discard(self) -> None:
        if not self._pending:
            return
        self._pending = False
        try:
            self._check_temporary()
            self._temporary.unlink()
        except FileNotFoundError:
            pass

    def commit(self) -> SaveOutcome:
        if not self._pending:
            raise RuntimeError("準備済みの保存は既に処理されました")
        try:
            self._check_temporary()
            if os.name == "nt":
                os.rename(self._temporary, self._target)
            else:
                os.link(self._temporary, self._target)
        except OSError as error:
            code = "save_commit"
            if isinstance(error, FileExistsError):
                code = "save_conflict"
                message = "保存先に同名のファイルがあります"
            elif isinstance(error, PermissionError):
                message = "保存先への書き込みが許可されていません"
            else:
                message = "保存先にファイルを確定できませんでした"
            issue = Issue(code, message, "別の名前または保存先を指定してください")
            issues = (issue,)
            try:
                self.discard()
            except OSError:
                issues += (Issue("save_cleanup", "一時ファイルを解除できませんでした",
                                 "一時ファイルの状態を確認してください"),)
            return SaveOutcome(False, Diagnostics(issues, len(issues)))

        if os.name == "nt":
            self._pending = False
        else:
            try:
                self.discard()
            except OSError:
                return SaveOutcome(
                    True, cleanup_warning=f"一時ファイルを解除できませんでした: {self._temporary}"
                )
        return SaveOutcome(True)


def prepare_save(
    target: Path, inputs: tuple[InputSnapshot, ...], cancel: CancelToken,
    write_and_verify: Callable[[BinaryIO], None], *,
    register_temporary: Callable[[Path], None] | None = None,
) -> NonReplacingSave:
    """排他的に作成したファイルで内容検証まで行ってから、確定権を返す。"""
    check_cancel(cancel)
    target = target.parent.resolve(strict=True) / target.name
    _check_target(target, inputs)
    path = target.parent / f"{SAVE_TEMPORARY_PREFIX}{uuid4().hex}{SAVE_TEMPORARY_SUFFIX}"
    if register_temporary is not None:
        register_temporary(path)
    check_cancel(cancel)
    try:
        temporary = open(path, "x+b", opener=lambda name, flags: os.open(name, flags, 0o600))
    except FileExistsError as error:
        raise SaveTemporaryExists(error.errno, error.strerror, error.filename) from error

    prepared = None
    try:
        with temporary:
            prepared = NonReplacingSave(path, target, os.fstat(temporary.fileno()))
            write_and_verify(temporary)
            check_cancel(cancel)
            temporary.flush()
            os.fsync(temporary.fileno())
        check_cancel(cancel)
        return prepared
    except BaseException as error:
        try:
            if prepared is not None:
                prepared.discard()
            # If fstat failed, prefer retaining the name to deleting an
            # entry whose ownership could not be confirmed.
        except OSError:
            error.add_note("一時ファイルを解除できませんでした")
        raise
