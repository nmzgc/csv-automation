"""型検証と暫定行の消費を同一ワーカー操作で実行する。"""

from collections.abc import Callable
from contextlib import suppress
from enum import IntEnum

from .aggregation import AggregationError, AggregationFailure, StreamingAggregator
from .contracts import AggregateResult, Diagnostics, Issue, TypedRow
from .diagnostics import OUTPUT_VALIDATION_FAILURE, OutputValidationError, log_output_validation_error
from .output_model import OutputContext, OutputModel, ValidatedOutput
from .output_validation import ExcelOutputValidator, validate_auxiliary_headers
from .ports import OutputValidator, ValidationConsumer
from .reading import ReadCancelled
from .state import failure
from .validation import (
    OutputValidationEvidence, StreamingValidator, ValidationEvidence, ValidationOutcome, ValidationRequest,
    ValidationNotice, _check_active_request, _issue_evidence, evidence_for,
)


_OUTPUT_CANCELLED = "出力検証を中断しました"


class ValidationStage(IntEnum):
    AGGREGATING = 1
    CHECKING_OUTPUT = 2


class _DefaultValidator:
    pass


_DEFAULT_VALIDATOR = _DefaultValidator()


class StreamingValidationPipeline:
    def __init__(
        self, output_validator: OutputValidator | None | _DefaultValidator = _DEFAULT_VALIDATOR, *,
        output_validator_factory: Callable[[ValidationEvidence], OutputValidator] | None = None,
    ) -> None:
        if isinstance(output_validator, _DefaultValidator):
            self._output_validator = None
            if output_validator_factory is None:
                output_validator_factory = ExcelOutputValidator.from_evidence
        else:
            if output_validator is not None and output_validator_factory is not None:
                raise ValueError("出力検証器または実行単位の生成関数を指定してください")
            self._output_validator = output_validator
        self._output_validator_factory = output_validator_factory

    def run_aggregation(
        self, request: ValidationRequest, *, progress: Callable[[ValidationStage], None] | None = None,
    ) -> ValidationOutcome:
        """確認済み条件と現行操作で集計を開始し、証跡とともに候補を返す。"""
        _check_active_request(request)
        operation = request.operation
        if operation.cancel.is_cancelled:
            raise ReadCancelled("集計を中断しました")
        if progress is not None:
            progress(ValidationStage.AGGREGATING)
        conditions = request.confirmation.request.conditions
        diagnostics = validate_auxiliary_headers(conditions)
        if operation.cancel.is_cancelled or request._settled.is_set():
            raise ReadCancelled("集計を中断しました")
        if diagnostics.total_errors:
            return ValidationOutcome(diagnostics=diagnostics)
        consumer = StreamingAggregator().start(conditions, operation.generation, operation.cancel)
        return self.run(request, consumer, progress=progress)

    def run(
        self, request: ValidationRequest, consumer: ValidationConsumer, *,
        progress: Callable[[ValidationStage], None] | None = None,
    ) -> ValidationOutcome:
        aggregation_error = None
        aggregate_result = None

        def recoverable(error: AggregationError) -> AggregationError:
            if error.reason is AggregationFailure.CANCELLED:
                raise ReadCancelled(str(error)) from error
            if error.reason is AggregationFailure.CLOSED:
                raise error
            return error

        def consume(row: TypedRow) -> None:
            nonlocal aggregation_error
            if aggregation_error is None:
                try:
                    consumer.consume(row)
                except AggregationError as error:
                    aggregation_error = recoverable(error)

        def finish() -> object:
            nonlocal aggregate_result
            # 型検証が成功しても、集計が途中で失敗した実行には証跡を発行しない。
            if aggregation_error is not None:
                raise aggregation_error
            value = consumer.finish()
            if isinstance(value, AggregateResult):
                confirmation = request.confirmation
                if value.counts is None:
                    raise ValueError("集計候補の内部件数がありません")
                if (value.generation != request.operation.generation
                        or value.input_rows != sum(file.record_count for file in confirmation.files)):
                    raise ValueError("集計候補の世代または件数が確認済み入力と一致しません")
                value.validate_for(confirmation.request.conditions)
                aggregate_result = value
            return value

        try:
            try:
                outcome = StreamingValidator()._validate(
                    request, on_row=consume, complete=finish)
            except AggregationError as error:
                aggregation_error = recoverable(error)
                outcome = ValidationOutcome()
            if request.operation.cancel.is_cancelled:
                raise ReadCancelled("型検証を中断しました")
        except BaseException:
            with suppress(BaseException):
                consumer.discard()
            raise
        consumer.discard()
        if request.operation.cancel.is_cancelled:
            raise ReadCancelled("型検証を中断しました")
        if aggregation_error is not None:
            issue = Issue(
                f"aggregation_{aggregation_error.reason.name.lower()}", str(aggregation_error),
                "入力と集計条件を確認して再実行してください",
            )
            diagnostics = outcome.diagnostics
            return ValidationOutcome(diagnostics=Diagnostics(
                diagnostics.errors[:999] + (issue,), diagnostics.total_errors + 1))
        if aggregate_result is not None:
            if progress is not None:
                progress(ValidationStage.CHECKING_OUTPUT)
            return self._validate_output(request, outcome, aggregate_result)
        return outcome

    def _validate_output(self, request: ValidationRequest, outcome: ValidationOutcome,
                         result: AggregateResult) -> ValidationOutcome:
        cancel = request.operation.cancel
        if cancel.is_cancelled or request._settled.is_set():
            raise ReadCancelled(_OUTPUT_CANCELLED)
        evidence, consumed = outcome.evidence, outcome.consumed
        if (consumed is None or consumed.value is not result
                or not evidence_for(evidence, request, consumed)):
            return ValidationOutcome(diagnostics=failure(
                "output_validation_context", "出力検証の対象が現在の実行と一致しません"))
        if self._output_validator is None and self._output_validator_factory is None:
            return ValidationOutcome(notice=ValidationNotice.OUTPUT_NOT_PERFORMED)

        output = None
        error_kind = None
        try:
            validator = self._output_validator
            if self._output_validator_factory is not None:
                validator = self._output_validator_factory(evidence)
            if cancel.is_cancelled or request._settled.is_set():
                raise ReadCancelled(_OUTPUT_CANCELLED)
            excel_validator = isinstance(validator, ExcelOutputValidator)
            if excel_validator:
                reply = validator.validate_with_output(result, cancel)
                if type(reply) is tuple and len(reply) == 2:
                    diagnostics, output = reply
                else:
                    diagnostics = None
            else:
                validate = getattr(validator, "validate", None)
                diagnostics = validate(result, cancel) if callable(validate) else None
            if not isinstance(diagnostics, Diagnostics):
                error_kind = OutputValidationError.INVALID_RESPONSE
            elif excel_validator and not diagnostics.total_errors:
                if (not isinstance(output, ValidatedOutput) or not isinstance(output.model, OutputModel)
                        or not isinstance(output.context, OutputContext)
                        or output.context.confirmation is not request.confirmation
                        or output.context.files is not evidence.files):
                    error_kind = OutputValidationError.INVALID_RESPONSE
        except Exception:
            error_kind = OutputValidationError.VALIDATOR_EXCEPTION

        if cancel.is_cancelled or request._settled.is_set():
            raise ReadCancelled(_OUTPUT_CANCELLED)
        if error_kind is not None:
            log_output_validation_error(error_kind)
            issue = Issue("output_validation_failed", OUTPUT_VALIDATION_FAILURE, "再実行してください")
            return ValidationOutcome(diagnostics=Diagnostics((issue,), 1))
        if diagnostics.total_errors:
            return ValidationOutcome(diagnostics=diagnostics)

        checked = _issue_evidence(OutputValidationEvidence(request, evidence.files, consumed, output))
        return ValidationOutcome(checked, consumed=consumed)
