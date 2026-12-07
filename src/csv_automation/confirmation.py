"""列対応の明示確認用データ。型検証・結果VALIDの証跡とは別に扱う。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .contracts import Conditions, Encoding, Generation, InputSnapshot, integer
from .preview_text import display_cell
from .mapping import HeaderMatch, match_headers

if TYPE_CHECKING:
    from .ports import CancelToken
    from .state import Operation


@dataclass(frozen=True, slots=True, eq=False)
class ConfirmationRequest:
    inputs: tuple[InputSnapshot, ...]
    conditions: Conditions
    generation: Generation
    cancel: CancelToken
    operation: Operation


@dataclass(frozen=True, slots=True)
class FileReview:
    snapshot: InputSnapshot
    encoding: Encoding
    mapping: HeaderMatch
    record_count: int
    sample: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, eq=False)
class ConfirmationPreview:
    request: ConfirmationRequest
    files: tuple[FileReview, ...]
    # factoryが発行したrequest/filesの同一性を保持。replaceによる複製では復元しない。
    _issued: tuple[ConfirmationRequest, tuple[FileReview, ...]] | None = field(
        default=None, init=False, repr=False, compare=False)


def prepare_confirmation(request: ConfirmationRequest) -> ConfirmationPreview:
    """ワーカー向け。全入力構造検査後に照合情報を作り、確認済みにはしない。"""
    # reading→stateの依存があるため、所有スレッド用stateの初期化とは分離する。
    from .reading import CsvReader, ReadCancelled

    if not isinstance(request, ConfirmationRequest):
        raise ValueError("発行された確認要求が必要です")
    if request.cancel.is_cancelled:
        raise ReadCancelled("確認準備を中断しました")
    request.conditions.validate_inputs(request.inputs)
    files = []
    with CsvReader().stream_many(request.inputs, request.cancel) as streams:
        for records in streams:
            if request.cancel.is_cancelled:
                raise ReadCancelled("確認準備を中断しました")
            row = next(iter(records), None)
            sample = tuple(map(display_cell, row.values)) if row is not None else ()
            files.append(FileReview(records.snapshot, records.encoding,
                                    match_headers(records.snapshot.source_id, records.headers,
                                                  request.conditions), records.record_count, sample))
    if request.cancel.is_cancelled:
        raise ReadCancelled("確認準備を中断しました")
    preview = ConfirmationPreview(request, tuple(files))
    object.__setattr__(preview, "_issued", (request, preview.files))
    return preview


def prepared_for(preview: ConfirmationPreview, request: ConfirmationRequest) -> bool:
    """所有スレッドの短い受領検査。本文の解析は繰り返さない。"""
    if (type(preview) is not ConfirmationPreview or preview.request is not request
            or preview._issued is None or preview._issued[0] is not request
            or preview._issued[1] is not preview.files
            or type(preview.files) is not tuple or len(preview.files) != len(request.inputs)):
        return False
    total = 0
    for review, snapshot in zip(preview.files, request.inputs, strict=True):
        if (type(review) is not FileReview or review.snapshot is not snapshot
                or not isinstance(review.encoding, Encoding) or review.encoding is Encoding.AUTO
                or not isinstance(review.mapping, HeaderMatch)
                or review.mapping.source_id != snapshot.source_id):
            return False
        try:
            integer(review.record_count, 0, 500_000)
            if review.mapping != match_headers(snapshot.source_id, review.mapping.headers,
                                               request.conditions):
                return False
        except ValueError:
            return False
        total += review.record_count
    return total <= 500_000
