"""確認済みの固定入力を対象とする逐次型検証。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum
import re
from threading import Event
from typing import TYPE_CHECKING, Callable, Iterator
from weakref import ReferenceType, ref

from .confirmation import ConfirmationPreview, prepared_for
from .contracts import (
    CellValue, ColumnBinding, CommonColumn, DataType, Diagnostics, Issue, TypedRow,
)

if TYPE_CHECKING:
    from .output_model import ValidatedOutput
    from .reading import RawRecord
    from .state import Operation


_NUMBER = re.compile(r"[+-]?[0-9]{1,15}(?:\.[0-9]{1,6})?")
_DATES = {
    "YYYY-MM-DD": re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})"),
    "YYYY/MM/DD": re.compile(r"([0-9]{4})/([0-9]{2})/([0-9]{2})"),
    "YYYYMMDD": re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})"),
}


@dataclass(frozen=True, slots=True, weakref_slot=True, eq=False)
class ValidationRequest:
    confirmation: ConfirmationPreview
    operation: Operation
    # 所有スレッドの完了後は新規の検証を止め、受理済み証跡の参照は許す。
    _settled: Event = field(default_factory=Event, init=False, repr=False)
    _issued: ReferenceType[ValidationRequest] | None = field(default=None, init=False, repr=False)


def _issue_request(confirmation: ConfirmationPreview, operation: Operation) -> ValidationRequest:
    request = ValidationRequest(confirmation, operation)
    object.__setattr__(request, "_issued", ref(request))
    return request


@dataclass(frozen=True, slots=True)
class FileValidation:
    source_id: str
    record_count: int
    missing_counts: tuple[int, ...]  # 共通列定義順。未対応の共通列も含む。
    unmapped_common_columns: tuple[str, ...]


@dataclass(frozen=True, slots=True, eq=False)
class ConsumedRows:
    """1回の逐次消費の成果。同じ値を返した別実行とは同一視しない。"""

    value: object


@dataclass(frozen=True, slots=True, weakref_slot=True, eq=False)
class ValidationEvidence:
    request: ValidationRequest
    files: tuple[FileValidation, ...]
    consumed: ConsumedRows | None = None
    _issued: tuple[ReferenceType[ValidationEvidence], ValidationRequest,
                   tuple[FileValidation, ...], ConsumedRows | None, ValidatedOutput | None] | None = field(
        default=None, init=False, repr=False)


@dataclass(frozen=True, slots=True, eq=False)
class OutputValidationEvidence(ValidationEvidence):
    """型検証・集計整合・出力検証を完了した同一の成果の証跡。"""

    output: ValidatedOutput | None = None


def _issue_evidence(evidence: ValidationEvidence) -> ValidationEvidence:
    object.__setattr__(evidence, "_issued",
                       (ref(evidence), evidence.request, evidence.files, evidence.consumed,
                        getattr(evidence, "output", None)))
    return evidence


class ValidationNotice(Enum):
    OUTPUT_NOT_PERFORMED = "出力検証は未実施です"


@dataclass(frozen=True, slots=True)
class ValidationOutcome:
    evidence: ValidationEvidence | None = None
    diagnostics: Diagnostics = Diagnostics()
    consumed: ConsumedRows | None = None
    notice: ValidationNotice | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.diagnostics, Diagnostics):
            raise ValueError("型検証の診断が不正です")
        if self.notice is not None and (
            not isinstance(self.notice, ValidationNotice) or self.evidence is not None
            or self.diagnostics.total_errors
        ):
            raise ValueError("型検証の状態通知が不正です")
        if self.evidence is not None and (
            type(self.evidence) not in (ValidationEvidence, OutputValidationEvidence) or self.diagnostics.total_errors
        ):
            raise ValueError("型検証結果が不正です")
        if self.consumed is not None and (
            type(self.consumed) is not ConsumedRows or self.evidence is None
        ):
            raise ValueError("消費成果には型検証証跡が必要です")


def evidence_for(evidence: ValidationEvidence | None, request: ValidationRequest,
                 consumed: ConsumedRows | None = None) -> bool:
    if type(evidence) not in (ValidationEvidence, OutputValidationEvidence) or evidence.request is not request:
        return False
    issued = evidence._issued
    return (issued is not None and issued[0]() is evidence and issued[1] is request
            and issued[2] is evidence.files and issued[3] is evidence.consumed is consumed
            and issued[4] is getattr(evidence, "output", None)
            and not request.operation.cancel.is_cancelled)


class _CellError(ValueError):
    """利用者に表示する定型の型変換診断。"""


def _convert(raw: str, column: CommonColumn, binding: ColumnBinding) -> CellValue:
    value = raw if column.dtype is DataType.TEXT else raw.strip(" \t")
    if value == "":
        if column.nullable:
            return None
        raise _CellError("空欄は許可されていません")
    if column.dtype is DataType.TEXT:
        return value
    if column.dtype is DataType.NUMBER:
        if _NUMBER.fullmatch(value) is None:
            raise _CellError("数値は半角数字で整数部1〜15桁、小数部1〜6桁です（符号・小数部は任意）")
        return Decimal(value)
    matched = _DATES[binding.date_format].fullmatch(value)
    if matched is None:
        raise _CellError(f"指定の日付形式 {binding.date_format} に一致しません")
    year, month, day = map(int, matched.groups())
    try:
        return date(year, month, day)
    except ValueError:
        raise _CellError("実在する日付（年0001〜9999）を指定してください") from None


def _typed_rows(
    records: Iterator[RawRecord],
    filename: str,
    columns: tuple[CommonColumn, ...],
    bindings: dict[str, ColumnBinding],
    missing: list[int],
    report: Callable[[Issue], None],
) -> Iterator[TypedRow]:
    for record in records:
        values = []
        row_valid = True
        for index, column in enumerate(columns):
            binding = bindings.get(column.name)
            value = None
            if binding is not None:
                try:
                    value = _convert(record.values[binding.source_index], column, binding)
                except _CellError as exc:
                    row_valid = False
                    report(Issue(
                        "invalid_cell",
                        f"{filename} の元列 {binding.source_name!r}（{binding.source_index + 1}列目）で{exc}",
                        "元CSVの値、列型または空欄設定を確認して再実行してください",
                        record.source, column.name,
                    ))
                    continue
            if value is None:
                missing[index] += 1
            values.append(value)
        if row_valid:
            yield TypedRow(record.source, tuple(values))


def _check_active_request(request: ValidationRequest) -> None:
    from .reading import ReadCancelled

    if (type(request) is not ValidationRequest or request._issued is None
            or request._issued() is not request):
        raise ValueError("Controllerが発行した型検証要求が必要です")
    if request._settled.is_set():
        raise ReadCancelled("型検証操作は完了済みです")


class StreamingValidator:
    def validate(self, request: ValidationRequest, *,
                 on_row: Callable[[TypedRow], None] | None = None) -> ValidationOutcome:
        """行は暫定供給。成功証跡を受領するまで利用側の成果を確定しない。"""
        return self._validate(request, on_row=on_row)

    def _validate(self, request: ValidationRequest, *,
                  on_row: Callable[[TypedRow], None] | None,
                  complete: Callable[[], object] | None = None) -> ValidationOutcome:
        from .reading import CsvReader, InputReadError, ReadCancelled

        _check_active_request(request)
        confirmation = request.confirmation
        context = confirmation.request
        cancel = request.operation.cancel
        if (context.generation != request.operation.generation
                or context.cancel.is_cancelled or not prepared_for(confirmation, context)
                or any(file.mapping.diagnostics.total_errors for file in confirmation.files)):
            raise ValueError("現行の列対応確認が必要です")

        errors = []
        total_errors = 0
        files = []

        def report(issue: Issue) -> None:
            nonlocal total_errors
            total_errors += 1
            if len(errors) < 1000:
                errors.append(issue)

        try:
            with CsvReader().stream_many(context.inputs, cancel) as streams:
                for records, review in zip(streams, confirmation.files, strict=True):
                    mapping = review.mapping
                    if (records.snapshot is not review.snapshot or records.encoding != review.encoding
                            or records.headers != mapping.headers
                            or records.record_count != review.record_count):
                        raise ValueError("固定入力が列対応確認と一致しません")
                    bindings = {b.common_name: b for b in mapping.matched_bindings}
                    columns = context.conditions.columns
                    missing = [0] * len(columns)
                    for row in _typed_rows(records, records.snapshot.path.name, columns,
                                           bindings, missing, report):
                        if on_row is not None:
                            on_row(row)
                    if not records.completed:
                        raise ValueError("固定入力の全件消費が完了していません")
                    files.append(FileValidation(mapping.source_id, review.record_count, tuple(missing),
                                                tuple(c.name for c in mapping.missing_columns)))
        except InputReadError as exc:
            return ValidationOutcome(diagnostics=exc.diagnostics)
        if cancel.is_cancelled:
            raise ReadCancelled("型検証を中断しました")
        if total_errors:
            return ValidationOutcome(diagnostics=Diagnostics(tuple(errors), total_errors))
        consumed = None
        if complete is not None:
            value = complete()
            if cancel.is_cancelled:
                raise ReadCancelled("型検証を中断しました")
            if value is None:
                raise ValueError("消費成果がありません")
            consumed = ConsumedRows(value)
        evidence = _issue_evidence(ValidationEvidence(request, tuple(files), consumed))
        return ValidationOutcome(evidence, consumed=consumed)
