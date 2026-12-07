"""D-43の許可項目だけで作る運用ログと問い合わせ用レポート。"""

from dataclasses import asdict, dataclass, replace
from enum import StrEnum
import json
import os
from pathlib import Path
from threading import Lock
from typing import BinaryIO
import sys

from . import __version__
from .app_data import app_data_directory
from .contracts import InputSnapshot
from .ports import SaveOutcome
from .saving import SaveTemporaryExists, prepare_save


_LOG_BYTES = 1024 * 1024
_LOG_GENERATIONS = 5
_LOG_LOCK = Lock()
OUTPUT_VALIDATION_FAILURE = "出力検証を完了できませんでした"


class Stage(StrEnum):
    STARTUP = "startup"
    RECOVERY = "recovery"
    ACQUISITION = "acquisition"
    PREVIEW = "preview"
    CONFIRMATION = "confirmation"
    VALIDATION = "validation"
    AGGREGATION = "aggregation"
    OUTPUT_VALIDATION = "output_validation"
    SAVE = "save"
    SETTINGS = "settings"


class OutputValidationError(StrEnum):
    INVALID_RESPONSE = "invalid_response"
    VALIDATOR_EXCEPTION = "validator_exception"


class Result(StrEnum):
    STARTED = "処理を開始しました。"
    SUCCEEDED = "処理が完了しました。"
    CANCELLED = "処理を取り消しました。"
    SKIPPED = "処理は実施されませんでした。"
    FAILED = "処理を完了できませんでした。"
    INVALID = "入力、条件、または処理結果の検査に失敗しました。"
    INVALID_CELL = "データの型または空欄の検査に失敗しました。"
    IO = "ファイルまたはデータフォルダーの操作に失敗しました。"
    CONFLICT = "保存先に同名のファイルがあります。"
    CLEANUP = "一時ファイルまたは回復記録を解除できませんでした。"
    UNSAFE_RECOVERY = "回復の対象を安全に確認できませんでした。"
    LOCK = "単一インスタンス用のロックを準備できませんでした。"


_ERRORS = {
    Result.FAILED, Result.INVALID, Result.INVALID_CELL, Result.IO, Result.CONFLICT, Result.CLEANUP,
    Result.UNSAFE_RECOVERY, Result.LOCK,
}


@dataclass(frozen=True, slots=True)
class _Entry:
    app_version: str
    stage: str
    error_type: str | None
    message: str

    def json_line(self) -> bytes:
        return (json.dumps(asdict(self), ensure_ascii=False) + "\n").encode("utf-8")


def _write_log(*entries: _Entry) -> None:
    try:
        with _LOG_LOCK:
            for entry in entries:
                _append_log(entry.json_line())
    except Exception:
        # ログ基盤の失敗は処理結果や診断レポートに影響させない。
        pass


def log_output_validation_error(error: OutputValidationError) -> None:
    if type(error) is not OutputValidationError:
        raise TypeError("出力検証エラーには定義済みの値を指定してください")
    _write_log(_Entry(__version__, Stage.OUTPUT_VALIDATION.value, error.value, OUTPUT_VALIDATION_FAILURE))


class DiagnosticsSession:
    """GUIの所有スレッドで、段階ごとの直近の結果を保持する。"""

    def __init__(self, *, write_log: bool = False) -> None:
        self._write_log = write_log
        self._latest: dict[Stage, dict[Result, _Entry]] = {}

    def record(self, stage: Stage, result: Result, *additional: Result) -> None:
        # ファイル名、Issue、例外、任意の文字列を受け付けない。
        results = (result, *additional)
        if type(stage) is not Stage or any(type(item) is not Result for item in results):
            raise TypeError("診断の段階と結果には定義済みの値を指定してください")
        entries = {
            item: _Entry(__version__, stage.value, item.name.lower() if item in _ERRORS else None, item.value)
            for item in results
        }
        self._latest[stage] = entries
        if self._write_log:
            _write_log(*entries.values())

    def save_report(self, target: Path, inputs: tuple[InputSnapshot, ...] = ()) -> SaveOutcome:
        from .save_recovery import SaveRecoveryRecord

        summaries = []
        diagnostics = []
        for stage, entries in self._latest.items():
            result = next(iter(entries))
            summaries.append({"stage": stage.value, "result": result.name.lower()})
            diagnostics.extend(asdict(entry) for entry in entries.values() if entry.error_type)
        report = {
            "app_version": __version__,
            "os": sys.platform,
            "stages": summaries,
            "diagnostics": diagnostics,
        }
        payload = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        def write_and_verify(stream: BinaryIO) -> None:
            stream.write(payload)
            stream.seek(0)
            if stream.read() != payload:
                raise OSError("診断レポートの内容を確認できませんでした。")

        recovery = SaveRecoveryRecord()
        collision = False
        cleanup_failed = False
        try:
            prepared = prepare_save(
                target, inputs, _NeverCancelled(), write_and_verify, register_temporary=recovery.register,
            )
            outcome = prepared.commit()
        except SaveTemporaryExists:
            collision = True
            raise
        finally:
            try:
                if collision:
                    recovery.clear()
                else:
                    recovery.clear_if_removed()
            except OSError:
                cleanup_failed = True
        if cleanup_failed and not outcome.cleanup_warning:
            outcome = replace(outcome, cleanup_warning=Result.CLEANUP.value)
        return outcome


class _NeverCancelled:
    is_cancelled = False


def _append_log(line: bytes) -> None:
    directory = app_data_directory() / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    paths = [directory / "application.log"]
    paths.extend(directory / f"application.log.{index}" for index in range(1, _LOG_GENERATIONS))
    active = paths[0]
    try:
        size = active.stat().st_size
    except FileNotFoundError:
        size = 0
    if size + len(line) > _LOG_BYTES:
        for index in range(len(paths) - 1, 0, -1):
            try:
                paths[index - 1].replace(paths[index])
            except FileNotFoundError:
                pass
    with active.open("ab") as stream:
        stream.write(line)
