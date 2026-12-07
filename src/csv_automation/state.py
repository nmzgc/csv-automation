"""所有スレッドでのみ更新する状態機械。ワーカーは不変イベントだけを返す。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
import os
from threading import Event, get_ident
from typing import TYPE_CHECKING, Protocol

from .contracts import (
    AggregateResult, Conditions, Diagnostics, Encoding, Generation, InputSnapshot, Issue, name,
)
from .confirmation import ConfirmationPreview, ConfirmationRequest, prepared_for
from .validation import (
    OutputValidationEvidence, ValidationEvidence, ValidationOutcome, ValidationRequest,
    _issue_request, evidence_for,
)


if TYPE_CHECKING:
    from .output_model import ValidatedOutput
    from .settings import SettingsApplication


class State(Enum):
    EMPTY = "入力なし"
    ACQUIRING = "取得中"
    UNVALIDATED = "未検証"
    RUNNING = "検証・集計中"
    VALID = "結果有効"
    SAVING = "保存中"


class OperationKind(Enum):
    ACQUIRE = "acquire"
    RUN = "run"
    SAVE = "save"
    CONFIRM = "confirm"
    SETTINGS = "settings"
    SETTINGS_SAVE = "settings_save"


class AcquisitionMode(Enum):
    ADD = "add"
    RELOAD = "reload"
    REPLACE_ALL = "replace_all"


class TransitionError(RuntimeError):
    """現在の状態では許可されない操作。"""


class Cancellation:
    """Eventによるスレッド間の照会専用ハンドル。要求はControllerが所有する。"""

    def __init__(self, event: Event) -> None:
        self._event = event

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()


@dataclass(frozen=True, slots=True, eq=False)
class Operation:
    kind: OperationKind
    generation: Generation
    cancel: Cancellation = field(default_factory=lambda: Cancellation(Event()))
    # identityで照合する。値が同じ別インスタンスは権限を持たない。


@dataclass(frozen=True, slots=True, eq=False, kw_only=True)
class SettingsOperation(Operation):
    previous_state: State


@dataclass(frozen=True, slots=True, eq=False, kw_only=True)
class SaveOperation(Operation):
    result: AggregateResult
    output: ValidatedOutput


@dataclass(frozen=True, slots=True)
class InputRequest:
    source_id: str
    path: Path

    def __post_init__(self) -> None:
        name(self.source_id)
        if (not isinstance(self.path, Path) or not self.path.is_absolute()
                or self.path != Path(os.path.normpath(self.path))):
            raise ValueError("解決済み絶対パスが必要です")


@dataclass(frozen=True, slots=True)
class RunOutcome:
    result: AggregateResult | None = None
    diagnostics: Diagnostics = Diagnostics()

    def __post_init__(self) -> None:
        if not isinstance(self.diagnostics, Diagnostics):
            raise ValueError("診断が不正です")
        if self.result is not None and not isinstance(self.result, AggregateResult):
            raise ValueError("結果が不正です")


class RunVerifier(Protocol):
    """信頼する検証層。全件検証・集計整合・全出力セルの証跡を照合する。

    失敗は診断、例外は操作失敗。自己申告フラグを検証に代用しない。
    証跡は入力スナップショット・条件・結果の同一性に結び付ける。
    重い検証はワーカーで済ませ、verifyは所有スレッドで証跡を短時間で照合する。
    P1は実検証器を提供せず、未接続なら結果を有効にしない。
    """

    def verify(self, inputs: tuple[InputSnapshot, ...], conditions: Conditions,
               result: AggregateResult) -> Diagnostics: ...


@dataclass(frozen=True, slots=True)
class View:
    state: State
    generation: Generation
    inputs: tuple[InputSnapshot, ...]
    conditions: Conditions | None
    result: AggregateResult | None
    diagnostics: Diagnostics
    cancel_requested: bool
    close_requested: bool
    closed: bool
    committing: bool
    notice: str
    validated_output: ValidatedOutput | None = None

    @property
    def can_save(self) -> bool:
        return (self.state is State.VALID and self.result is not None
                and self.validated_output is not None
                and self.result.generation == self.generation
                and not self.close_requested and not self.closed)


class Controller:
    def __init__(self, verifier: RunVerifier | None = None) -> None:
        self._verifier = verifier
        self._owner = get_ident()
        self._state = State.EMPTY
        self._generation = Generation(0, 0)
        self._inputs: tuple[InputSnapshot, ...] = ()
        self._conditions: Conditions | None = None
        self._result: AggregateResult | None = None
        self._validated_output: ValidatedOutput | None = None
        self._diagnostics = Diagnostics()
        self._active: Operation | None = None
        self._requests: tuple[InputRequest, ...] = ()
        self._mode = AcquisitionMode.ADD
        self._cancel = False
        self._closing = False
        self._closed = False
        self._committing = False
        self._notice = ""
        self._confirmation_request: ConfirmationRequest | None = None
        self._confirmation_preview: ConfirmationPreview | None = None
        self._mapping_confirmation: ConfirmationPreview | None = None
        self._validation_request: ValidationRequest | None = None
        self._validation_outcome: ValidationOutcome | None = None

    def _assert_owner(self) -> None:
        if get_ident() != self._owner:
            raise TransitionError("状態の更新・参照は所有スレッドだけで行います")

    @property
    def view(self) -> View:
        self._assert_owner()
        return View(self._state, self._generation, self._inputs, self._conditions,
                    self._result, self._diagnostics, self._cancel, self._closing,
                    self._closed, self._committing, self._notice, self._validated_output)

    def _idle(self) -> None:
        self._assert_owner()
        if self._active is not None or self._closing or self._closed:
            raise TransitionError("処理中または終了待ちです")

    def _confirmation_context(self, request: ConfirmationRequest) -> bool:
        return (not self._closing and not self._closed and not request.cancel.is_cancelled
                and request.generation == self._generation
                and request.inputs is self._inputs and request.conditions is self._conditions)

    def _clear_confirmation(self, *, clear_confirmed: bool = True) -> None:
        if self._confirmation_request is not None:
            self._confirmation_request.cancel._event.set()
        self._confirmation_request = None
        self._confirmation_preview = None
        if clear_confirmed:
            self._mapping_confirmation = None

    @property
    def mapping_confirmation(self) -> ConfirmationPreview | None:
        self._assert_owner()
        confirmed = self._mapping_confirmation
        return confirmed if confirmed is not None and self._confirmation_context(confirmed.request) else None

    @property
    def confirmation_preview(self) -> ConfirmationPreview | None:
        self._assert_owner()
        request = self._confirmation_request
        return (self._confirmation_preview if request is not None
                and self._confirmation_context(request) else None)

    def begin_confirmation(self) -> ConfirmationRequest:
        self._idle()
        if not self._inputs or self._conditions is None:
            raise TransitionError("確認対象の入力と条件が必要です")
        self._conditions.validate_inputs(self._inputs)
        self._clear_confirmation()
        self._invalidate()
        operation = Operation(OperationKind.CONFIRM, self._generation)
        self._begin(operation, State.RUNNING)
        request = ConfirmationRequest(self._inputs, self._conditions, self._generation,
                                      operation.cancel, operation)
        self._confirmation_request = request
        return request

    def finish_confirmation(self, request: ConfirmationRequest, preview: ConfirmationPreview | None = None,
                            diagnostics: Diagnostics = Diagnostics()) -> bool:
        """停止済みワーカーの通知。中断/失敗もここで確定し、旧操作は解放しない。"""
        self._assert_owner()
        if (request is not self._confirmation_request or request is None
                or not self._matches(request.operation, OperationKind.CONFIRM)):
            return False
        try:
            if not isinstance(diagnostics, Diagnostics):
                raise ValueError("確認準備の診断が不正です")
            self._invalidate()
            self._diagnostics = diagnostics
            if self._cancel or diagnostics.total_errors:
                self._clear_confirmation()
                self._notice = ("確認準備を中断しました" if self._cancel
                                else "確認準備に失敗しました")
            else:
                if not self._confirmation_context(request) or not prepared_for(preview, request):
                    raise ValueError("確認要求と準備結果が一致しません")
                self._confirmation_preview = preview
        except Exception as exc:
            return self.fail_operation(request.operation, failure("confirmation", str(exc)))
        self._settle()
        return True

    def confirm_mapping(self, preview: ConfirmationPreview) -> bool:
        """利用者の明示確認。結果の検証・保存権限は発行しない。"""
        self._assert_owner()
        request = self._confirmation_request
        if (request is None or self._active is not None or preview is not self._confirmation_preview
                or not self._confirmation_context(request)
                or any(review.mapping.diagnostics.total_errors for review in preview.files)):
            return False
        self._mapping_confirmation = preview
        self._confirmation_request = None
        self._confirmation_preview = None
        return True

    def cancel_confirmation(self, request: ConfirmationRequest) -> bool:
        self._assert_owner()
        if request is None or request is not self._confirmation_request:
            return False
        if self._active is request.operation:
            return self.request_cancel()
        self._clear_confirmation()
        return True

    def _clear_validation_evidence(self) -> None:
        if self._validation_outcome is not None:
            self._validation_outcome.evidence.request.operation.cancel._event.set()
        self._validation_outcome = None

    def _invalidate(self) -> None:
        self._clear_validation_evidence()
        self._result = None
        self._validated_output = None
        self._diagnostics = Diagnostics()
        self._notice = ""
        self._state = State.UNVALIDATED if self._inputs else State.EMPTY

    def _begin(self, token: Operation, state: State) -> None:
        self._clear_validation_evidence()
        self._clear_confirmation(clear_confirmed=False)
        self._active = token
        self._cancel = False
        self._committing = False
        self._state = state

    def _matches(self, token: Operation, kind: OperationKind) -> bool:
        self._assert_owner()
        return (not self._closed and self._active is not None
                and isinstance(token, Operation) and token is self._active and token.kind is kind
                and token.generation == self._generation)

    def _settle(self) -> None:
        if (self._active is not None and self._active.kind is OperationKind.CONFIRM
                and self._confirmation_preview is None):
            self._clear_confirmation()
        self._active = None
        if self._validation_request is not None:
            self._validation_request._settled.set()
            if self._validation_outcome is None:
                self._validation_request.operation.cancel._event.set()
        self._validation_request = None
        self._requests = ()
        self._cancel = False
        self._committing = False
        if self._closing:
            self._clear_confirmation()
            self._closed = True

    def begin_conditions_edit(self) -> None:
        """未完成の編集値を受け取る前に、結果と確認を失効させる。"""
        self._idle()
        self._conditions_changed()

    def _conditions_changed(self) -> None:
        self._clear_confirmation()
        self._generation = Generation(self._generation.inputs, self._generation.conditions + 1)
        self._invalidate()

    def set_conditions(self, conditions: Conditions) -> None:
        self._idle()
        if not isinstance(conditions, Conditions):
            raise ValueError("検証済み条件オブジェクトが必要です")
        self._conditions = conditions
        self._conditions_changed()

    def begin_settings(self, *, saving: bool = False) -> SettingsOperation:
        self._idle()
        if saving and self.mapping_confirmation is None:
            raise TransitionError("設定の保存には列対応の明示確認が必要です")
        token = SettingsOperation(
            OperationKind.SETTINGS_SAVE if saving else OperationKind.SETTINGS,
            self._generation, previous_state=self._state,
        )
        self._active = token
        self._state = State.SAVING if saving else State.ACQUIRING
        return token

    def finish_settings(self, token: SettingsOperation, application: SettingsApplication | None = None,
                        acquired: tuple[InputSnapshot, ...] = ()) -> bool:
        if not isinstance(token, SettingsOperation) or not self._matches(token, token.kind):
            return False
        from .settings import SettingsApplication

        applied = (token.kind is OperationKind.SETTINGS and type(application) is SettingsApplication
                   and not self._cancel and application.applies_to(acquired, cancel=token.cancel))
        self._state = token.previous_state
        if applied:
            self._install_settings(application)
        self._settle()
        return applied

    def apply_settings(self, application: SettingsApplication) -> Diagnostics:
        """ワーカーが照合した設定を一括反映し、列対応とプレビューの再確認を求める。"""
        from .settings import SettingsApplication

        self._idle()
        if type(application) is not SettingsApplication or not application.applies_to(self._inputs):
            return failure("settings_stale", "設定の照合後に入力が変わったか、照合結果が不正です")
        self._install_settings(application)
        return Diagnostics()

    def _install_settings(self, application: SettingsApplication) -> None:
        generation = Generation(self._generation.inputs + 1, self._generation.conditions + 1)
        self._clear_confirmation()
        self._inputs = application.inputs
        self._conditions = application.conditions
        self._generation = generation
        self._invalidate()

    def _change_inputs(self, inputs: tuple[InputSnapshot, ...],
                       reset_ids: set[str]) -> None:
        self._clear_confirmation()
        self._inputs = inputs
        if self._conditions is not None:
            bindings = tuple(b for b in self._conditions.bindings if b.source_id not in reset_ids)
            if bindings != self._conditions.bindings:
                self._conditions = replace(self._conditions, bindings=bindings)
                self._generation = Generation(self._generation.inputs,
                                              self._generation.conditions + 1)
        self._invalidate()

    def clear_inputs(self) -> None:
        self._idle()
        self.remove_inputs(tuple(s.source_id for s in self._inputs))

    def remove_inputs(self, source_ids: tuple[str, ...]) -> None:
        self._idle()
        if (type(source_ids) is not tuple or any(type(i) is not str for i in source_ids)
                or len(set(source_ids)) != len(source_ids)
                or not set(source_ids) <= {s.source_id for s in self._inputs}):
            raise ValueError("選択解除する入力が不正です")
        if not source_ids:
            return
        self._generation = Generation(self._generation.inputs + 1, self._generation.conditions)
        self._change_inputs(tuple(s for s in self._inputs if s.source_id not in source_ids),
                            set(source_ids))

    def set_encoding(self, source_id: str, encoding: Encoding) -> None:
        self._idle()
        if not isinstance(encoding, Encoding) or source_id not in {s.source_id for s in self._inputs}:
            raise ValueError("入力または文字コードが不正です")
        if next(s for s in self._inputs if s.source_id == source_id).encoding is encoding:
            return
        self._generation = Generation(self._generation.inputs + 1, self._generation.conditions)
        self._change_inputs(tuple(replace(s, encoding=encoding) if s.source_id == source_id else s
                                  for s in self._inputs), {source_id})

    def begin_acquisition(self, requests: tuple[InputRequest, ...], *,
                          mode: AcquisitionMode = AcquisitionMode.ADD,
                          replace: bool = False) -> Operation:
        self._idle()
        if type(replace) is not bool or not isinstance(mode, AcquisitionMode):
            raise ValueError("取得要求が不正です")
        # 旧replace=Trueは同ID/同パスの再読込だけに限定。全置換は明示必須。
        if replace:
            if mode is not AcquisitionMode.ADD:
                raise ValueError("replaceとmodeは併用できません")
            mode = AcquisitionMode.RELOAD
        self._validate_acquisition_requests(requests, mode)
        self._requests = requests
        return self._start_acquisition(mode)

    def begin_input_selection(self) -> Operation:
        """ファイル選択後、ワーカーによるパス解決を含めて取得中にする。"""
        self._idle()
        return self._start_acquisition(AcquisitionMode.ADD)

    def accept_input_selection(self, token: Operation, requests: tuple[InputRequest, ...]) -> bool:
        """同じ操作の解決済みパスを一度だけ登録する。"""
        if not self._matches(token, OperationKind.ACQUIRE) or self._cancel or self._requests:
            return False
        self._validate_acquisition_requests(requests, self._mode)
        self._requests = requests
        return True

    def _validate_acquisition_requests(self, requests: tuple[InputRequest, ...],
                                       mode: AcquisitionMode) -> None:
        if (type(requests) is not tuple or not 1 <= len(requests) <= 100
                or any(not isinstance(r, InputRequest) for r in requests)):
            raise ValueError("取得要求が不正です")
        ids = [r.source_id for r in requests]
        paths = [r.path for r in requests]
        if mode is AcquisitionMode.RELOAD:
            old = {s.source_id: s.path for s in self._inputs}
            if any(old.get(r.source_id) != r.path for r in requests):
                raise ValueError("再読込は既存の同ID・同パスだけを要求します")
        retained = (() if mode is AcquisitionMode.REPLACE_ALL else
                    tuple(s for s in self._inputs if mode is not AcquisitionMode.RELOAD
                          or s.source_id not in ids))
        if (len(set(ids)) != len(ids) or len(set(paths)) != len(paths)
                or set(ids) & {s.source_id for s in retained}
                or set(paths) & {s.path for s in retained}
                or len(retained) + len(requests) > 100):
            raise ValueError("重複入力またはファイル数超過です")

    def _start_acquisition(self, mode: AcquisitionMode) -> Operation:
        self._mode = mode
        self._clear_confirmation()
        self._generation = Generation(self._generation.inputs + 1, self._generation.conditions)
        self._invalidate()
        token = Operation(OperationKind.ACQUIRE, self._generation)
        self._begin(token, State.ACQUIRING)
        return token

    def fail_operation(self, token: Operation, diagnostics: Diagnostics) -> bool:
        """ワーカー停止後に所有スレッドで呼ぶ。旧通知は現操作を解放しない。"""
        self._assert_owner()
        if self._closed or token is not self._active or self._active is None:
            return False
        if not isinstance(diagnostics, Diagnostics) or not diagnostics.total_errors:
            diagnostics = failure("protocol", "操作失敗通知の診断が不正です")
        if token.kind is OperationKind.SAVE:
            self._state = State.VALID
            self._notice = ("保存確定結果が不明：保存先を確認してください" if self._committing
                            else "保存未完了：同世代の結果から再試行できます")
        else:
            self._invalidate()
        self._diagnostics = diagnostics
        self._settle()
        return True

    def finish_acquisition(self, token: Operation, snapshots: tuple[InputSnapshot, ...] = (),
                           diagnostics: Diagnostics = Diagnostics()) -> bool:
        if not self._matches(token, OperationKind.ACQUIRE):
            return False
        try:
            if not isinstance(diagnostics, Diagnostics) or type(snapshots) is not tuple:
                raise ValueError("取得結果が不正です")
            if self._cancel or diagnostics.total_errors:
                self._invalidate()
                self._diagnostics = diagnostics
                self._notice = "取得中断/失敗：今回分は一括不採用、操作前の入力のみ保持"
            else:
                if any(not isinstance(s, InputSnapshot) for s in snapshots):
                    raise ValueError("固定スナップショットが必要です")
                expected = {(r.source_id, r.path) for r in self._requests}
                received = {(s.source_id, s.path) for s in snapshots}
                if not expected or received != expected or len(snapshots) != len(expected):
                    raise ValueError("取得要求の全ファイルが揃っていません")
                by_id = {s.source_id: s for s in snapshots}
                if self._mode is AcquisitionMode.REPLACE_ALL:
                    combined = snapshots
                elif self._mode is AcquisitionMode.RELOAD:
                    combined = tuple(replace(by_id[s.source_id], encoding=s.encoding)
                                     if s.source_id in by_id else s for s in self._inputs)
                else:
                    combined = self._inputs + snapshots
                if sum(len(s.content) for s in combined) > 100_000_000:
                    raise ValueError("合計100MBを超えています")
                if self._mode is AcquisitionMode.REPLACE_ALL:
                    reset = {s.source_id for s in self._inputs} | set(by_id)
                elif self._mode is AcquisitionMode.RELOAD:
                    reset = set(by_id)
                else:
                    # 設定再利用で未取得IDの列対応が先に登録されていても保持する。
                    reset = set()
                self._change_inputs(combined, reset)
        except Exception as exc:
            return self.fail_operation(token, failure("acquisition", str(exc) or "取得完了通知が不正です"))
        self._settle()
        return True

    def begin_run(self) -> Operation:
        self._idle()
        if not self._inputs or self._conditions is None:
            raise TransitionError("入力と条件が必要です")
        self._conditions.validate_inputs(self._inputs)
        if self.mapping_confirmation is None:
            preview = self.confirmation_preview
            if preview is not None and any(review.mapping.diagnostics.total_errors
                                           for review in preview.files):
                raise TransitionError("列対応の照合エラーを修正し、確認してください")
            raise TransitionError("現在の入力と条件の列対応を確認してください")
        self._invalidate()
        token = Operation(OperationKind.RUN, self._generation)
        self._begin(token, State.RUNNING)
        return token

    @property
    def validation_evidence(self) -> ValidationEvidence | None:
        outcome = self._current_validation()
        return outcome.evidence if outcome is not None else None

    @property
    def validation_handoff(self) -> ValidationOutcome | None:
        """現行確認に対して受理済みの証跡と消費成果を参照する。"""
        outcome = self._current_validation()
        return outcome if outcome is not None and outcome.consumed is not None else None

    def _current_validation(self) -> ValidationOutcome | None:
        self._assert_owner()
        outcome = self._validation_outcome
        if outcome is not None:
            request = outcome.evidence.request
            if (self.mapping_confirmation is request.confirmation
                    and evidence_for(outcome.evidence, request, outcome.consumed)):
                return outcome
        return None

    @property
    def validated_output(self) -> ValidatedOutput | None:
        """現在の結果に対応する出力。保存開始後も同じコンテキストを参照できる。"""
        self._assert_owner()
        return self._validated_output

    def begin_validation(self) -> ValidationRequest:
        token = self.begin_run()
        request = _issue_request(self._mapping_confirmation, token)
        self._validation_request = request
        return request

    def finish_validation(self, request: ValidationRequest,
                          outcome: ValidationOutcome = ValidationOutcome()) -> bool:
        """型検証ワーカーの停止通知。中断時は結果を省略できる。

        予期しない例外は停止後に所有スレッドでfail_operationへ通知する。
        集計結果は同一操作の出力検証証跡がある場合だけ有効にする。
        """
        self._assert_owner()
        if (request is None or request is not self._validation_request
                or not self._matches(request.operation, OperationKind.RUN)):
            return False
        self._invalidate()
        if request.operation.cancel.is_cancelled:
            self._notice = "検証・集計を中断しました"
        elif not isinstance(outcome, ValidationOutcome):
            return self.fail_operation(request.operation, failure("validation", "型検証結果が不正です"))
        elif outcome.diagnostics.total_errors:
            self._diagnostics = outcome.diagnostics
        elif outcome.notice is not None:
            self._notice = outcome.notice.value
        elif outcome.evidence is None:
            return self.fail_operation(request.operation, failure("validation", "型検証の完了結果がありません"))
        elif (self.mapping_confirmation is request.confirmation
              and evidence_for(outcome.evidence, request, outcome.consumed)):
            result = outcome.consumed.value if outcome.consumed is not None else None
            if isinstance(result, AggregateResult):
                if (type(outcome.evidence) is not OutputValidationEvidence
                        or result.counts is None or result.generation != self._generation):
                    return self.fail_operation(request.operation, failure(
                        "output_validation_evidence", "集計結果に対応する出力検証証跡がありません"))
                self._result = result
                self._validated_output = outcome.evidence.output
                self._state = State.VALID
            self._validation_outcome = outcome
        else:
            return self.fail_operation(request.operation, failure("validation", "型検証証跡が一致しません"))
        self._settle()
        return True

    # 検証スタブ用の旧経路。製品GUIはfinish_validationで完了通知を受理する。
    def finish_run(self, token: Operation, outcome: RunOutcome) -> bool:
        if not self._matches(token, OperationKind.RUN) or self._validation_request is not None:
            return False
        try:
            if not isinstance(outcome, RunOutcome):
                raise ValueError("処理結果が不正です")
            if outcome.result is not None and outcome.result.generation != self._generation:
                raise ValueError("現在の操作から異なる世代の結果が届きました")
            self._invalidate()
            self._diagnostics = outcome.diagnostics
            if not self._cancel and not outcome.diagnostics.total_errors and outcome.result is not None:
                if self._verifier is None:
                    raise ValueError("結果検証器が未接続です")
                outcome.result.validate_for(self._conditions)
                checked = self._verifier.verify(self._inputs, self._conditions, outcome.result)
                if not isinstance(checked, Diagnostics):
                    raise ValueError("結果検証器の応答が不正です")
                self._diagnostics = checked
                if not checked.total_errors:
                    self._result = outcome.result
                    self._state = State.VALID
            elif not outcome.diagnostics.total_errors:
                self._notice = "処理中断、または検証・集計が未完了"
        except Exception as exc:
            return self.fail_operation(token, failure("run", str(exc) or "処理完了通知が不正です"))
        self._settle()
        return True

    def begin_save(self) -> SaveOperation:
        self._idle()
        view = self.view
        if not view.can_save or view.result is None or view.validated_output is None:
            raise TransitionError("同世代の検証済み出力が必要です")
        token = SaveOperation(OperationKind.SAVE, self._generation,
                              result=view.result, output=view.validated_output)
        self._notice = ""
        self._begin(token, State.SAVING)
        return token

    def begin_commit(self, token: Operation) -> bool:
        if not (self._matches(token, OperationKind.SAVE)
                or self._matches(token, OperationKind.SETTINGS_SAVE)):
            return False
        if self._cancel or self._committing:
            raise TransitionError("中断済み、または確定区間中です")
        self._committing = True
        return True

    def finish_save(self, token: Operation, *, committed: bool,
                    diagnostics: Diagnostics = Diagnostics(), cleanup_warning: str = "",
                    target: Path | None = None) -> bool:
        if not self._matches(token, OperationKind.SAVE):
            return False
        try:
            if type(committed) is not bool or not isinstance(diagnostics, Diagnostics):
                raise ValueError("保存結果が不正です")
            if type(cleanup_warning) is not str:
                raise ValueError("警告が不正です")
            if committed and (not self._committing or diagnostics.total_errors):
                raise TransitionError("確定区間の成功だけを保存成功として通知します")
            if cleanup_warning and not committed:
                raise ValueError("後始末警告は確定後のみです")
        except Exception as exc:
            return self.fail_operation(token, failure("save", str(exc)))
        self._diagnostics = diagnostics
        self._notice = ("保存成功" + ("・後始末警告：" + cleanup_warning if cleanup_warning else "")
                        if committed else "保存未完了：同世代の結果から再試行できます")
        if committed and target is not None:
            self._notice += f"：{target}"
        self._state = State.VALID
        self._settle()
        return True

    def request_cancel(self) -> bool:
        self._assert_owner()
        if self._active is None and self._confirmation_request is not None:
            return self.cancel_confirmation(self._confirmation_request)
        if self._closed or self._active is None or self._committing:
            return False
        self._cancel = True
        self._active.cancel._event.set()
        return True  # 安全な区切りでの完了イベントまでactiveを維持する。

    def request_close(self) -> bool:
        self._assert_owner()
        self._validated_output = None
        self._clear_validation_evidence()
        if self._active is None:
            self._clear_confirmation()
        else:
            self._mapping_confirmation = None
        self._closing = True
        if self._active is None:
            self._closed = True
        else:
            self.request_cancel()
        return self._closed


def failure(code: str, message: str) -> Diagnostics:
    return Diagnostics((Issue(code, message, "条件を確認して再試行してください"),), 1)
