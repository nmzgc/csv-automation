"""GUIのワーカー配送。状態の更新と通知の受理は所有スレッドで行う。"""

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from itertools import count, islice
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread

from .aggregation import AggregationFailure
from .confirmation import ConfirmationPreview, ConfirmationRequest, prepare_confirmation
from .preview_text import PREVIEW_CELL_CHARS, display_cell
from .contracts import Diagnostics, Encoding, Generation, InputSnapshot, MissingBindings
from .diagnostics import DiagnosticsSession, Result, Stage
from .output_model import NumericTextNotice
from .ports import AcquisitionOutcome, SaveOutcome
from .save_delivery import ProductSaveOutcome, SaveFinished, SaveReady, SaveStage, run_save
from .reading import AcquisitionStage, CsvReader, InputReadError, ReadCancelled, SnapshotAcquirer
from .settings import Settings
from .settings_delivery import (
    SettingsFinished, SettingsReady, acquire_settings, read_settings, run_settings, write_settings,
)
from .state import (
    AcquisitionMode, Cancellation, Controller, InputRequest, Operation, SaveOperation, SettingsOperation,
    TransitionError, failure,
)
from .validation import ValidationOutcome, ValidationRequest
from .validation_pipeline import StreamingValidationPipeline, ValidationStage

PREVIEW_ROWS = 100


@dataclass(frozen=True, slots=True)
class AcquisitionProgress:
    operation: Operation
    stage: AcquisitionStage


@dataclass(frozen=True, slots=True)
class SelectionResolved:
    operation: Operation
    requests: tuple[InputRequest, ...]


@dataclass(frozen=True, slots=True)
class AcquisitionFinished:
    operation: Operation
    outcome: AcquisitionOutcome


@dataclass(frozen=True, slots=True)
class Preview:
    encoding: Encoding
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    record_count: int
    actual_headers: tuple[str, ...]


@dataclass(frozen=True, slots=True, eq=False)
class PreviewRequest:
    generation: Generation
    snapshot: InputSnapshot


@dataclass(frozen=True, slots=True)
class PreviewFinished:
    request: PreviewRequest
    preview: Preview | None = None
    diagnostics: Diagnostics = Diagnostics()


@dataclass(frozen=True, slots=True)
class ConfirmationFinished:
    request: ConfirmationRequest
    preview: ConfirmationPreview | None = None
    diagnostics: Diagnostics = Diagnostics()
    source_id: str | None = None
    failed: bool = False


@dataclass(frozen=True, slots=True)
class ValidationProgress:
    request: ValidationRequest
    stage: ValidationStage


@dataclass(frozen=True, slots=True)
class ValidationFinished:
    request: ValidationRequest
    outcome: ValidationOutcome = ValidationOutcome()


InputEvent = (
    AcquisitionProgress | SelectionResolved | AcquisitionFinished | PreviewFinished | ConfirmationFinished
    | ValidationProgress | ValidationFinished | SaveReady | SaveFinished | SettingsReady | SettingsFinished
)


def _resolve_selection(
    _send: Callable[[InputEvent], None], operation: Operation,
    selection: tuple[tuple[str, Path], ...],
) -> InputEvent:
    requests = []
    for source_id, path in selection:
        if operation.cancel.is_cancelled:
            raise ReadCancelled()
        try:
            requests.append(InputRequest(source_id, path.resolve(strict=True)))
        except (OSError, RuntimeError, ValueError):
            raise InputReadError(source_id, path, "io", "ファイルのパスを解決できません") from None
    return SelectionResolved(operation, tuple(requests))


def _acquire(
    send: Callable[[InputEvent], None], operation: Operation,
    acquirer: SnapshotAcquirer, requests: tuple[InputRequest, ...],
) -> AcquisitionFinished:
    return AcquisitionFinished(operation, acquirer.acquire(
        requests, operation.cancel, progress=lambda stage: send(AcquisitionProgress(operation, stage)),
    ))


def _run_acquisition(
    send: Callable[[InputEvent], None], operation: Operation, work: Callable, *args,
) -> None:
    try:
        event = work(send, operation, *args)
    except ReadCancelled:
        event = AcquisitionFinished(operation, AcquisitionOutcome())
    except InputReadError as error:
        event = AcquisitionFinished(operation, AcquisitionOutcome(diagnostics=error.diagnostics))
    except Exception:
        event = AcquisitionFinished(operation, AcquisitionOutcome(
            diagnostics=failure("acquisition_worker", "ファイルの取得処理に失敗しました"),
        ))
    send(event)


def _prepare_confirmation(send: Callable[[InputEvent], None], request: ConfirmationRequest) -> None:
    try:
        event = ConfirmationFinished(request, prepare_confirmation(request))
    except ReadCancelled:
        event = ConfirmationFinished(request)
    except InputReadError as error:
        event = ConfirmationFinished(request, diagnostics=error.diagnostics, source_id=error.source_id)
    except Exception:
        event = ConfirmationFinished(
            request, diagnostics=failure("confirmation_worker", "列対応の確認を準備できませんでした"),
            failed=True,
        )
    send(event)


def _prepare_preview(
    send: Callable[[InputEvent], None], request: PreviewRequest, cancel: Cancellation,
) -> None:
    try:
        with CsvReader().stream(request.snapshot, cancel) as records:
            preview = Preview(records.encoding, tuple(map(display_cell, records.headers)),
                              tuple(tuple(map(display_cell, row.values))
                                    for row in islice(records, PREVIEW_ROWS)),
                              records.record_count, records.headers)
        event = PreviewFinished(request, preview)
    except ReadCancelled:
        event = PreviewFinished(request)
    except InputReadError as error:
        event = PreviewFinished(request, diagnostics=error.diagnostics)
    except Exception:
        event = PreviewFinished(
            request, diagnostics=failure("preview_worker", "プレビューを準備できませんでした"),
        )
    send(event)


def _run_validation(
    send: Callable[[InputEvent], None], request: ValidationRequest, pipeline: StreamingValidationPipeline,
) -> None:
    try:
        outcome = pipeline.run_aggregation(
            request, progress=lambda stage: send(ValidationProgress(request, stage)),
        )
    except ReadCancelled:
        outcome = ValidationOutcome()
    except Exception:
        outcome = ValidationOutcome(diagnostics=failure(
            "validation_worker", "検証・集計を完了できませんでした",
        ))
    send(ValidationFinished(request, outcome))


class InputDelivery:
    def __init__(
        self, controller: Controller, *, pipeline: StreamingValidationPipeline | None = None,
        diagnostics: DiagnosticsSession | None = None,
    ) -> None:
        self.controller = controller
        self.diagnostics = diagnostics if diagnostics is not None else DiagnosticsSession()
        self._pipeline = pipeline if pipeline is not None else StreamingValidationPipeline()
        self._validation_job: ValidationRequest | None = None
        self.validation_stage: ValidationStage | None = None
        self._save_job: SaveOperation | None = None
        self._settings_job: SettingsOperation | None = None
        self._settings_permission: Future[bool] | None = None
        self.loaded_settings: Settings | None = None
        self.settings_status = ""
        self.settings_message = ""
        self._save_target: Path | None = None
        self._save_permission: Future[bool] | None = None
        self.save_stage: SaveStage | None = None
        self._save_notices: tuple[Generation, tuple[NumericTextNotice, ...]] | None = None
        self.events: Queue[InputEvent] = Queue()
        self.stage: AcquisitionStage | None = None
        self._acquisition_message = ""
        self._message_generation: Generation | None = None
        self.preview: PreviewFinished | None = None
        self._operation: Operation | None = None
        self._confirmation_job: ConfirmationRequest | None = None
        self._confirmation_failure: tuple[Diagnostics, str] | None = None
        self._incomplete_mapping: tuple[Generation, MissingBindings] | None = None
        self._source_ids = count(1)
        self._selected: PreviewRequest | None = None
        self._preview_job: PreviewRequest | None = None
        self._preview_cancel = Event()

    @property
    def settings_message(self) -> str:
        if self.controller.view.generation == self._settings_message_generation:
            return self._settings_message
        return ""

    @settings_message.setter
    def settings_message(self, message: str) -> None:
        self._settings_message = message
        self._settings_message_generation = self.controller.view.generation

    @property
    def preparing_confirmation(self) -> bool:
        return self._confirmation_job is not None

    @property
    def confirmation_failure_source(self) -> str | None:
        if self._confirmation_failure and self.controller.view.diagnostics is self._confirmation_failure[0]:
            return self._confirmation_failure[1]
        return None

    @property
    def incomplete_mapping(self) -> MissingBindings | None:
        if self._incomplete_mapping and self._incomplete_mapping[0] == self.controller.view.generation:
            return self._incomplete_mapping[1]
        return None

    def start_confirmation(self) -> None:
        self.settings_message = ""
        self._incomplete_mapping = None
        try:
            request = self.controller.begin_confirmation()
        except MissingBindings as error:
            self.diagnostics.record(Stage.CONFIRMATION, Result.INVALID)
            self._incomplete_mapping = (self.controller.view.generation, MissingBindings(error.locations))
            raise
        self.diagnostics.record(Stage.CONFIRMATION, Result.STARTED)
        self._confirmation_job = request
        self._acquisition_message = ""
        self._confirmation_failure = None
        self.select_preview(None)
        try:
            Thread(target=_prepare_confirmation, args=(self.events.put, request)).start()
        except RuntimeError:
            self.events.put(ConfirmationFinished(
                request, diagnostics=failure("confirmation_worker", "確認準備を開始できませんでした"),
                failed=True,
            ))

    @property
    def can_confirm_mapping(self) -> bool:
        preview = self.controller.confirmation_preview
        return preview is not None and all(not f.mapping.diagnostics.total_errors for f in preview.files)

    def confirm_mapping(self) -> None:
        preview = self.controller.confirmation_preview
        if preview is None or not self.controller.confirm_mapping(preview):
            raise ValueError("確認対象の列対応を準備し、照合エラーを解消してください")

        self.diagnostics.record(Stage.CONFIRMATION, Result.SUCCEEDED)

    def start_validation(self) -> None:
        request = self.controller.begin_validation()
        self.diagnostics.record(Stage.VALIDATION, Result.STARTED)
        self.diagnostics.record(Stage.AGGREGATION, Result.STARTED)
        self.settings_message = ""
        self._save_notices = None
        self._validation_job = request
        self.validation_stage = ValidationStage.AGGREGATING
        self.select_preview(None)
        try:
            Thread(target=_run_validation, args=(self.events.put, request, self._pipeline)).start()
        except RuntimeError:
            self.events.put(ValidationFinished(request, ValidationOutcome(diagnostics=failure(
                "validation_worker", "検証・集計を開始できませんでした",
            ))))

    @property
    def numeric_text_notices(self) -> tuple[NumericTextNotice, ...]:
        view = self.controller.view
        output = view.validated_output
        if output is not None and self._save_notices and view.generation == self._save_notices[0]:
            return self._save_notices[1]
        return output.model.numeric_text_notices if output is not None else ()

    def start_save(self, target: Path) -> None:
        operation = self.controller.begin_save()
        self.diagnostics.record(Stage.SAVE, Result.STARTED)
        permission: Future[bool] = Future()
        self._save_job, self._save_target, self._save_permission = operation, target, permission
        self.save_stage = SaveStage.PREPARING
        self.select_preview(None)
        try:
            Thread(target=run_save, args=(self.events.put, operation, target, permission)).start()
        except RuntimeError:
            self.events.put(SaveFinished(operation, SaveOutcome(
                False, diagnostics=failure("save_worker", "保存処理を開始できませんでした"),
            )))

    def start_settings_load(self, path: Path) -> None:
        operation = self.controller.begin_settings()
        self._start_settings(operation, "設定JSONを読み込み中", read_settings, path)

    def start_settings_apply(self, paths: tuple[Path, ...]) -> None:
        settings = self.loaded_settings
        if settings is None or len(paths) != len(settings.sources):
            raise ValueError("各設定識別子にCSVを一つずつ割り当ててください")
        operation = self.controller.begin_settings()
        self._start_settings(operation, "CSVを再取得し設定と照合中", acquire_settings, settings, paths)

    def start_settings_save(self, path: Path) -> None:
        confirmation = self.controller.mapping_confirmation
        operation = self.controller.begin_settings(saving=True)
        permission: Future[bool] = Future()
        self._settings_permission = permission
        self._start_settings(operation, "設定JSONを作成・検証中", write_settings,
                             path, confirmation, self.events.put, permission)

    def _start_settings(self, operation: SettingsOperation, status: str, work: Callable, *args) -> None:
        self.diagnostics.record(Stage.SETTINGS, Result.STARTED)
        self._settings_job = operation
        self.settings_status = status
        self.settings_message = ""
        self.select_preview(None)
        try:
            Thread(target=run_settings, args=(self.events.put, operation, work, *args)).start()
        except RuntimeError:
            self.events.put(SettingsFinished(operation, "設定の処理を開始できませんでした。",
                                             result=Result.FAILED))

    def _receive_settings(self, event: SettingsReady | SettingsFinished, view) -> bool:
        if event.operation is not self._settings_job:
            return False
        if isinstance(event, SettingsReady):
            permission = self._settings_permission
            if permission is None or permission.done():
                return False
            authorized = False
            try:
                authorized = not view.cancel_requested and self.controller.begin_commit(event.operation)
            finally:
                permission.set_result(authorized)
            if authorized:
                self.settings_status = "設定JSONを保存先に確定中"
            return authorized
        applied = self.controller.finish_settings(event.operation, event.application, event.acquired)
        self._settings_job = self._settings_permission = None
        self.settings_status = ""
        if view.cancel_requested:
            self.settings_message = "設定の処理を中断しました。"
        elif event.application is not None and not applied:
            self.settings_message = "設定の照合結果を反映できませんでした。"
        else:
            self.settings_message = event.message
            if event.settings is not None:
                self.loaded_settings = event.settings
        result = event.result
        if view.cancel_requested:
            result = Result.CANCELLED
        elif event.application is not None and not applied:
            result = Result.INVALID
        self.diagnostics.record(Stage.SETTINGS, result, *event.warnings)
        return True

    def add(self, paths: tuple[Path, ...]) -> None:
        view = self.controller.view
        if not paths:
            return
        if len(view.inputs) + len(paths) > 100:
            raise ValueError("保持分を含むファイル数の上限は100件です")
        used_ids = {snapshot.source_id for snapshot in view.inputs}
        selection = []
        for path in paths:
            source_id = f"CSV {next(self._source_ids)}"
            while source_id in used_ids:
                source_id = f"CSV {next(self._source_ids)}"
            selection.append((source_id, path))
        operation = self.controller.begin_input_selection()
        self._start(operation, AcquisitionStage.RESOLVING, _resolve_selection, tuple(selection))

    def reload(self, source_ids: tuple[str, ...]) -> None:
        view = self.controller.view
        requests = tuple(InputRequest(s.source_id, s.path)
                         for s in view.inputs if s.source_id in source_ids)
        if requests:
            acquirer = SnapshotAcquirer(view.inputs, AcquisitionMode.RELOAD)
            operation = self.controller.begin_acquisition(requests, mode=AcquisitionMode.RELOAD)
            self._start(operation, AcquisitionStage.CHECKING, _acquire, acquirer, requests)

    def _start(self, operation: Operation, stage: AcquisitionStage, work: Callable, *args) -> None:
        self.diagnostics.record(Stage.ACQUISITION, Result.STARTED)
        self._operation, self.stage = operation, stage
        self._acquisition_message = ""
        self.select_preview(None)
        self._launch(operation, work, *args)

    def _launch(self, operation: Operation, work: Callable, *args) -> None:
        try:
            Thread(target=_run_acquisition, args=(self.events.put, operation, work, *args)).start()
        except RuntimeError:
            self.events.put(AcquisitionFinished(operation, AcquisitionOutcome(
                diagnostics=failure("acquisition_worker", "取得処理を開始できませんでした"),
            )))

    @property
    def acquisition_message(self) -> str:
        if self.controller.view.generation == self._message_generation:
            return self._acquisition_message
        return ""

    def cancel(self) -> bool:
        view = self.controller.view
        return not view.cancel_requested and self.controller.request_cancel()

    def request_close(self, confirm: Callable[[], bool]) -> None:
        view = self.controller.view
        if view.close_requested:
            return
        busy = (self._operation or self._preview_job or self._confirmation_job
                or self._validation_job or self._save_job or self._settings_job)
        if busy and not confirm():
            return
        self.controller.request_close()
        self.select_preview(None)

    @property
    def ready_to_close(self) -> bool:
        return self.controller.view.closed and self._preview_job is None

    def select_preview(self, source_id: str | None) -> None:
        view = self.controller.view
        snapshot = next((s for s in view.inputs if s.source_id == source_id), None)
        current = self._selected
        if (snapshot is not None and self._operation is None and not self.preparing_confirmation
                and self._validation_job is None and self._save_job is None and not view.close_requested):
            if current is not None and current.snapshot is snapshot and current.generation == view.generation:
                return
            self._selected = PreviewRequest(view.generation, snapshot)
        else:
            self._selected = None
        self.preview = None
        self._preview_cancel.set()
        self._launch_preview()

    def _launch_preview(self) -> None:
        if self._preview_job is not None or self._selected is None:
            return
        self._preview_job = self._selected
        self._preview_cancel = Event()
        try:
            Thread(target=_prepare_preview, args=(
                self.events.put, self._preview_job, Cancellation(self._preview_cancel),
            )).start()
        except RuntimeError:
            self.events.put(PreviewFinished(
                self._preview_job, diagnostics=failure("preview_worker", "プレビューを開始できませんでした"),
            ))

    def drain(self) -> bool:
        """afterから呼ぶ。受理した通知で表示が変わった場合にTrueを返す。"""
        self.controller.view  # 空のQueueでも所有スレッド契約を確認する。
        changed = False
        for _ in range(16):
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            if self._receive(event):
                changed = True
        return changed

    def _receive(self, event: InputEvent) -> bool:
        view = self.controller.view
        if isinstance(event, (SettingsReady, SettingsFinished)):
            return self._receive_settings(event, view)
        if isinstance(event, (SaveReady, SaveFinished)):
            if event.operation is not self._save_job:
                return False
            if isinstance(event, SaveReady):
                if self._save_permission.done():
                    return False
                authorized = False
                try:
                    authorized = not view.cancel_requested and self.controller.begin_commit(event.operation)
                except Exception:
                    self.diagnostics.record(Stage.SAVE, Result.FAILED)
                finally:
                    self._save_permission.set_result(authorized)
                if authorized:
                    self.save_stage = SaveStage.COMMITTING
                return authorized
            target = self._save_target
            self._save_job = self._save_target = self._save_permission = self.save_stage = None
            outcome = event.outcome
            if event.uncertain:
                accepted = self.controller.fail_operation(event.operation, outcome.diagnostics)
                if accepted:
                    self.diagnostics.record(Stage.SAVE, Result.FAILED)
                return accepted
            accepted = self.controller.finish_save(
                event.operation, committed=outcome.committed, diagnostics=outcome.diagnostics,
                cleanup_warning=outcome.cleanup_warning, target=target,
            )
            if accepted:
                codes = {issue.code for issue in outcome.diagnostics.errors}
                if outcome.committed:
                    result = Result.SUCCEEDED
                    if isinstance(outcome, ProductSaveOutcome):
                        self._save_notices = (event.operation.generation, outcome.numeric_text_notices)
                elif view.cancel_requested:
                    result = Result.CANCELLED
                elif "save_conflict" in codes:
                    result = Result.CONFLICT
                elif codes & {"save_write", "save_recovery", "save_commit"}:
                    result = Result.IO
                elif codes & {"save_target", "save_mismatch"}:
                    result = Result.INVALID
                else:
                    result = Result.FAILED
                warnings = (Result.CLEANUP,) if outcome.cleanup_warning or "save_cleanup" in codes else ()
                self.diagnostics.record(Stage.SAVE, result, *warnings)
            return accepted
        if isinstance(event, (ValidationProgress, ValidationFinished)):
            if (event.request is not self._validation_job
                    or event.request.operation.generation != view.generation):
                return False
            if isinstance(event, ValidationProgress):
                if view.cancel_requested or event.stage <= self.validation_stage:
                    return False
                self.validation_stage = event.stage
                if event.stage is ValidationStage.CHECKING_OUTPUT:
                    self.diagnostics.record(Stage.VALIDATION, Result.SUCCEEDED)
                    self.diagnostics.record(Stage.AGGREGATION, Result.SUCCEEDED)
                    self.diagnostics.record(Stage.OUTPUT_VALIDATION, Result.STARTED)
                return True
            output_started = self.validation_stage is ValidationStage.CHECKING_OUTPUT
            self._validation_job = self.validation_stage = None
            # 完了処理自体も内部トークンを停止するため、取消要求は完了前の状態を使う。
            accepted = self.controller.finish_validation(event.request, event.outcome)
            if accepted:
                self._record_validation(event, output_started, view.cancel_requested)
            return accepted
        if isinstance(event, ConfirmationFinished):
            if event.request is not self._confirmation_job:
                return False
            self._confirmation_job = None
            if event.failed and not event.request.cancel.is_cancelled:
                accepted = self.controller.fail_operation(event.request.operation, event.diagnostics)
            else:
                accepted = self.controller.finish_confirmation(
                    event.request, event.preview, event.diagnostics,
                )
            if accepted:
                diagnostics = self.controller.view.diagnostics
                if diagnostics is event.diagnostics and event.source_id:
                    self._confirmation_failure = (event.diagnostics, event.source_id)
                if view.cancel_requested:
                    result = Result.CANCELLED
                elif diagnostics.total_errors:
                    result = _diagnostic_result(diagnostics)
                elif event.preview and any(file.mapping.diagnostics.total_errors for file in event.preview.files):
                    result = Result.INVALID
                else:
                    result = Result.SUCCEEDED
                self.diagnostics.record(Stage.CONFIRMATION, result)
            return accepted
        if isinstance(event, PreviewFinished):
            if event.request is not self._preview_job:
                return False
            self._preview_job = None
            if event.request is self._selected and event.request.generation == view.generation:
                self.preview = event
                result = (Result.SUCCEEDED if event.preview is not None else
                          _diagnostic_result(event.diagnostics) if event.diagnostics.total_errors else
                          Result.CANCELLED)
                self.diagnostics.record(Stage.PREVIEW, result)
            elif self._selected is not event.request:
                self._launch_preview()
            return True
        operation = event.operation
        if operation is not self._operation or operation.generation != view.generation:
            return False
        if isinstance(event, AcquisitionProgress):
            if view.cancel_requested or event.stage <= self.stage:
                return False
            self.stage = event.stage
            return True
        if isinstance(event, SelectionResolved):
            if self.stage != AcquisitionStage.RESOLVING:
                return False
            try:
                if self.controller.accept_input_selection(operation, event.requests):
                    self.stage = AcquisitionStage.CHECKING
                    self._launch(operation, _acquire, SnapshotAcquirer(view.inputs), event.requests)
                    return True
                outcome = AcquisitionOutcome()
            except ValueError as error:
                outcome = AcquisitionOutcome(diagnostics=failure("acquisition_request", str(error)))
        else:
            outcome = event.outcome
        if not self.controller.finish_acquisition(operation, outcome.snapshots, outcome.diagnostics):
            return False
        self._operation = self.stage = None
        after = self.controller.view
        if view.cancel_requested or after.diagnostics.total_errors:
            result = "取得を中断しました。" if view.cancel_requested else "取得に失敗しました。"
            retained = ("操作前の固定スナップショットを保持しています。再検証が必要です。"
                        if after.inputs else "保持する入力はありません。")
            self._acquisition_message = result + "今回分は一括不採用です。" + retained
        else:
            self._acquisition_message = "取得が完了しました。"
        self._message_generation = after.generation
        result = (Result.CANCELLED if view.cancel_requested else
                  _diagnostic_result(after.diagnostics) if after.diagnostics.total_errors else
                  Result.SUCCEEDED)
        self.diagnostics.record(Stage.ACQUISITION, result)
        return True

    def _record_validation(
        self, event: ValidationFinished, output_started: bool, cancelled: bool,
    ) -> None:
        diagnostics = self.controller.view.diagnostics
        if output_started:
            if cancelled:
                result = Result.CANCELLED
            elif diagnostics.total_errors:
                result = _diagnostic_result(diagnostics)
            elif event.outcome.notice is not None:
                result = Result.SKIPPED
            else:
                result = Result.SUCCEEDED
            self.diagnostics.record(Stage.OUTPUT_VALIDATION, result)
            return

        self.diagnostics.record(Stage.OUTPUT_VALIDATION, Result.SKIPPED)
        if cancelled:
            self.diagnostics.record(Stage.VALIDATION, Result.CANCELLED)
            self.diagnostics.record(Stage.AGGREGATION, Result.CANCELLED)
        else:
            aggregation_codes = {f"aggregation_{reason.name.lower()}" for reason in AggregationFailure}
            codes = {issue.code for issue in diagnostics.errors}
            if codes & aggregation_codes:
                result = _diagnostic_result(diagnostics) if codes - aggregation_codes else Result.SUCCEEDED
                self.diagnostics.record(Stage.AGGREGATION, Result.FAILED)
            else:
                result = _diagnostic_result(diagnostics) if diagnostics.total_errors else Result.SUCCEEDED
                self.diagnostics.record(Stage.AGGREGATION, Result.SKIPPED)
            self.diagnostics.record(Stage.VALIDATION, result)


def _diagnostic_result(diagnostics: Diagnostics) -> Result:
    codes = {issue.code for issue in diagnostics.errors}
    if "io" in codes:
        return Result.IO
    if codes & {"acquisition_worker", "confirmation_worker", "preview_worker",
                "validation_worker", "output_validation_failed"}:
        return Result.FAILED
    if "invalid_cell" in codes:
        return Result.INVALID_CELL
    return Result.INVALID
