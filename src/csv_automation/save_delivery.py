"""検証済みの製品Excelをワーカーで保存先に確定する。"""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

from .contracts import Diagnostics, Issue
from .output_model import NumericTextNotice
from .ports import SaveOutcome
from .product_excel import ProductExcelWriter
from .reading import ReadCancelled
from .save_recovery import RecoveryRecordError, SaveRecoveryRecord
from .saving import SaveCancelled, SaveTargetError, SaveTemporaryExists
from .state import Controller, SaveOperation, TransitionError


@dataclass(frozen=True, slots=True)
class ProductSaveOutcome(SaveOutcome):
    numeric_text_notices: tuple[NumericTextNotice, ...] = ()


def _save_on_worker(
    operation: SaveOperation, target: Path, ready: Future[None], permission: Future[bool],
) -> ProductSaveOutcome:
    try:
        prepared = ProductExcelWriter(operation.output).prepare(
            operation.result, target, operation.cancel,
        )
    except BaseException as error:
        ready.set_exception(error)
        raise

    try:
        ready.set_result(None)
        if not permission.result():
            raise SaveCancelled()
        outcome = prepared.commit()
        return ProductSaveOutcome(
            outcome.committed, outcome.diagnostics, outcome.cleanup_warning,
            prepared.numeric_text_notices if outcome.committed else (),
        )
    finally:
        prepared.discard()


def _failed_save(code: str, message: str, remedy: str) -> ProductSaveOutcome:
    return ProductSaveOutcome(False, Diagnostics((Issue(code, message, remedy),), 1))


def save_product_excel(controller: Controller, target: Path) -> ProductSaveOutcome:
    """所有スレッドから呼ぶ同期ヘッドレス入口。保存ワーカーの終了まで待つ。"""
    operation = controller.begin_save()
    ready: Future[None] = Future()
    permission: Future[bool] = Future()
    authorized = False
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            finished = None
            try:
                finished = executor.submit(_save_on_worker, operation, target, ready, permission)
                ready.result()
                authorized = controller.begin_commit(operation)
            except KeyboardInterrupt:
                controller.request_cancel()
            except TransitionError:
                if not operation.cancel.is_cancelled:
                    raise
            finally:
                permission.set_result(authorized)
            if finished is None:
                raise SaveCancelled()
            try:
                outcome = finished.result()
            except KeyboardInterrupt:
                # A commit already authorized must finish before reporting its result.
                outcome = finished.result()
    except (SaveCancelled, ReadCancelled):
        outcome = _failed_save("save_cancelled", "保存を中断しました", "必要に応じて再試行してください")
    except FileExistsError:
        outcome = _failed_save("save_conflict", "保存先が既に存在します",
                               "別の名前または保存先を指定してください")
    except Exception:
        if authorized:
            outcome = _failed_save("save_commit", "保存の確定結果を確認できませんでした",
                                   "保存先を確認してください")
            controller.fail_operation(operation, outcome.diagnostics)
            return outcome
        outcome = _failed_save("save_prepare", "保存を準備できませんでした",
                               "保存内容を確認するか、別の保存先を指定してください")

    controller.finish_save(operation, committed=outcome.committed, diagnostics=outcome.diagnostics,
                           cleanup_warning=outcome.cleanup_warning, target=target)
    return outcome


class SaveStage(Enum):
    PREPARING = "一時ブックを作成・検証中"
    COMMITTING = "保存先に確定中"


@dataclass(frozen=True, slots=True)
class SaveReady:
    operation: SaveOperation


@dataclass(frozen=True, slots=True)
class SaveFinished:
    operation: SaveOperation
    outcome: SaveOutcome
    uncertain: bool = False


_RETRY_TARGET = "別の名前または保存先を選んでください"


def run_save(
    send: Callable[[SaveReady | SaveFinished], None], operation: SaveOperation,
    target: Path, permission: Future[bool],
) -> None:
    """準備から後始末まで同じワーカーが担当し、確定判断だけを所有スレッドに委ねる。"""
    recovery = SaveRecoveryRecord()
    prepared = None
    authorized = False
    uncertain = False
    temporary_collision = False
    try:
        prepared = ProductExcelWriter(operation.output).prepare(
            operation.result, target, operation.cancel, register_temporary=recovery.register,
        )
        send(SaveReady(operation))
        authorized = permission.result()
        if not authorized:
            raise SaveCancelled()
        committed = prepared.commit()
        outcome = ProductSaveOutcome(
            committed.committed, committed.diagnostics, committed.cleanup_warning,
            prepared.numeric_text_notices if committed.committed else (),
        )
    except (SaveCancelled, ReadCancelled):
        outcome = _failed_save("save_cancelled", "保存を中断しました", "必要に応じて再試行してください")
    except SaveTemporaryExists:
        temporary_collision = True
        outcome = _failed_save("save_write", "保存先に一時ブックを作成できませんでした", _RETRY_TARGET)
    except FileExistsError:
        outcome = _failed_save("save_conflict", "保存先に同名のファイルがあります", _RETRY_TARGET)
    except RecoveryRecordError:
        outcome = _failed_save("save_recovery", "回復用の一時ファイルの場所を記録できませんでした",
                               "アプリのデータフォルダーへの書き込み権限を確認してください。"
                               + _RETRY_TARGET)
    except SaveTargetError:
        outcome = _failed_save("save_target", "入力とは異なる .xlsx の保存先を指定してください",
                               _RETRY_TARGET)
    except Exception as error:
        if authorized:
            uncertain = True
            outcome = _failed_save("save_commit", "保存の確定結果を確認できませんでした",
                                   "保存先を確認してから、" + _RETRY_TARGET)
        elif isinstance(error, OSError):
            outcome = _failed_save("save_write", "保存先に一時ブックを書き込めませんでした",
                                   _RETRY_TARGET)
        elif isinstance(error, ValueError):
            outcome = _failed_save("save_mismatch", "一時ブックと検証済み出力の一致を確認できませんでした",
                                   "検証・集計をやり直すか、" + _RETRY_TARGET)
        else:
            outcome = _failed_save("save_prepare", "一時ブックを準備できませんでした", _RETRY_TARGET)

    try:
        if prepared is not None:
            prepared.discard()
        if temporary_collision:
            recovery.clear()
        else:
            recovery.clear_if_removed()
    except OSError:
        message = "一時ブックまたは回復記録を解除できませんでした"
        if outcome.committed:
            outcome = replace(outcome, cleanup_warning=outcome.cleanup_warning or message)
        else:
            diagnostics = outcome.diagnostics
            issue = Issue("save_cleanup", message, "一時ファイルの状態を確認してください")
            outcome = SaveOutcome(False, Diagnostics(diagnostics.errors + (issue,),
                                                     diagnostics.total_errors + 1))
    send(SaveFinished(operation, outcome, uncertain))
