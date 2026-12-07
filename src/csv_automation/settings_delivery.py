"""設定の読込・取得・保存を担当するGUIワーカー。"""

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

from .confirmation import ConfirmationPreview
from .contracts import InputSnapshot
from .diagnostics import Result
from .reading import ReadCancelled, SnapshotAcquirer
from .save_recovery import RecoveryRecordError, SaveRecoveryRecord
from .saving import SaveCancelled, SaveTargetError, SaveTemporaryExists
from .settings import (
    Settings, SettingsApplication, SettingsError, load_settings, prepare_settings_application,
    prepare_settings_save,
)
from .state import InputRequest, SettingsOperation


@dataclass(frozen=True, slots=True)
class SettingsReady:
    operation: SettingsOperation


@dataclass(frozen=True, slots=True)
class SettingsFinished:
    operation: SettingsOperation
    message: str
    settings: Settings | None = None
    application: SettingsApplication | None = None
    acquired: tuple[InputSnapshot, ...] = ()
    result: Result = Result.SUCCEEDED
    warnings: tuple[Result, ...] = ()


def read_settings(operation: SettingsOperation, path: Path) -> SettingsFinished:
    settings = load_settings(path)
    return SettingsFinished(operation, "設定を読み込みました。CSVを割り当てて再適用してください。",
                            settings=settings)


def acquire_settings(
    operation: SettingsOperation, settings: Settings, paths: tuple[Path, ...],
) -> SettingsFinished:
    try:
        requests = tuple(InputRequest(source.source_id, path.resolve(strict=True))
                         for source, path in zip(settings.sources, paths, strict=True))
    except (OSError, RuntimeError, ValueError) as error:
        raise SettingsError("settings_input", "割り当てた入力のパスを確認できませんでした") from error
    if len({request.path for request in requests}) != len(requests):
        raise SettingsError("settings_assignment", "同じCSVを複数の識別子に割り当てることはできません")
    outcome = SnapshotAcquirer().acquire(requests, operation.cancel)
    if outcome.diagnostics.total_errors:
        raise SettingsError("settings_input", "割り当てた入力を取得できませんでした")
    application = prepare_settings_application(settings, outcome.snapshots, operation.cancel)
    return SettingsFinished(operation, "設定を再適用しました。列対応の確認を準備してください。",
                            application=application, acquired=outcome.snapshots)


def write_settings(
    operation: SettingsOperation, path: Path, confirmation: ConfirmationPreview,
    ready: Callable[[SettingsReady], None], permission: Future[bool],
) -> SettingsFinished:
    recovery = SaveRecoveryRecord()
    prepared = None
    authorized = False
    temporary_collision = False
    result = Result.FAILED
    warnings = ()
    retry_target = "別の名前または保存先を選んでください。"
    try:
        prepared = prepare_settings_save(path, confirmation, operation.cancel,
                                         register_temporary=recovery.register)
        ready(SettingsReady(operation))
        authorized = permission.result()
        if not authorized:
            raise SaveCancelled()
        outcome = prepared.commit()
        if outcome.committed:
            result = Result.SUCCEEDED
            message = f"設定を保存しました。 {path}"
            if outcome.cleanup_warning:
                warnings = (Result.CLEANUP,)
                message += f"\n{outcome.cleanup_warning}"
        else:
            codes = {issue.code for issue in outcome.diagnostics.errors}
            result = Result.CONFLICT if "save_conflict" in codes else Result.IO
            if "save_cleanup" in codes:
                warnings = (Result.CLEANUP,)
            message = "\n".join(f"{issue.message}。{issue.remedy}" for issue in outcome.diagnostics.errors)
    except Exception as error:
        if authorized:
            message = "設定ファイルの確定結果が不明です。保存先を確認してください。"
        elif isinstance(error, SaveTemporaryExists):
            result = Result.IO
            temporary_collision = True
            message = "設定の一時ファイルを作成できませんでした。" + retry_target
        elif isinstance(error, FileExistsError):
            result = Result.CONFLICT
            message = "保存先に同名のファイルがあります。" + retry_target
        elif isinstance(error, RecoveryRecordError):
            result = Result.IO
            message = ("回復用の一時ファイルの場所を記録できませんでした。"
                       "アプリのデータフォルダーへの書き込み権限を確認してください。")
        elif isinstance(error, SaveTargetError):
            result = Result.INVALID
            message = "入力とは異なる設定の保存先を選んでください。" + retry_target
        elif isinstance(error, (SaveCancelled, ReadCancelled)):
            result = Result.CANCELLED
            message = "設定の保存を中断しました。"
        elif isinstance(error, SettingsError):
            result = Result.INVALID
            message = f"設定を保存できませんでした。{error}"
        elif isinstance(error, OSError):
            result = Result.IO
            message = "設定の一時ファイルを書き込めませんでした。" + retry_target
        elif isinstance(error, ValueError):
            result = Result.INVALID
            message = "一時ファイルの設定内容を確認できませんでした。" + retry_target
        else:
            message = "設定の一時ファイルを準備できませんでした。" + retry_target

    try:
        if prepared is not None:
            prepared.discard()
        if temporary_collision:
            recovery.clear()
        else:
            recovery.clear_if_removed()
    except OSError:
        warnings = (Result.CLEANUP,)
        message += "\n一時ファイルまたは回復記録を解除できませんでした。"
    return SettingsFinished(operation, message, result=result, warnings=warnings)


def run_settings(
    send: Callable[[SettingsFinished], None], operation: SettingsOperation, work: Callable, *args,
) -> None:
    try:
        result = work(operation, *args)
    except ReadCancelled:
        result = SettingsFinished(operation, "設定の処理を中断しました。", result=Result.CANCELLED)
    except SettingsError as error:
        result = SettingsFinished(operation, f"設定を使用できませんでした。{error}", result=Result.INVALID)
    except Exception:
        result = SettingsFinished(operation, "設定の処理に失敗しました。", result=Result.FAILED)
    send(result)
