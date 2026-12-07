"""読み取り専用の取得と生CSV解析。型検証・利用者確認・結果確定は行わない。"""

import codecs
import csv
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import io
import os
import re
from pathlib import Path
import stat
from collections.abc import Callable
from enum import IntEnum
from typing import BinaryIO

from .contracts import Diagnostics, Encoding, InputSnapshot, Issue, SourceRef, integer
from .ports import AcquisitionOutcome, CancelToken
from .state import AcquisitionMode, InputRequest

_CHUNK_SIZE = 65_536
_CHECK_INTERVAL = 4096


@dataclass(frozen=True, slots=True)
class InputLimits:
    """製品側既定の暫定上限。試験等では小さい保護値だけを指定可能。"""

    max_files: int = 100
    max_bytes: int = 100_000_000
    max_records: int = 500_000
    max_columns: int = 100
    max_field_chars: int = 32_767

    def __post_init__(self) -> None:
        for value, maximum in ((self.max_files, 100), (self.max_bytes, 100_000_000),
                               (self.max_records, 500_000), (self.max_columns, 100),
                               (self.max_field_chars, 32_767)):
            integer(value, 1, maximum)


class ReadCancelled(Exception):
    """安全な区切りで停止した。部分結果やデータ不正の診断ではない。"""


def _check(cancel: CancelToken) -> None:
    if cancel.is_cancelled:
        raise ReadCancelled("読み込みを中断しました")


class InputReadError(ValueError):
    """本文値を含まないファイル/構造の診断。未知のレコード番号を捏造しない。"""

    def __init__(self, source_id: str | None, path: Path | None, code: str,
                 message: str, *, record: int | None = None,
                 physical_lines: tuple[int, int] | None = None) -> None:
        self.source_id, self.path, self.code = source_id, path, code
        self.record, self.physical_lines = record, physical_lines
        label = f"[{source_id}] {path}: " if source_id is not None else ""
        ref = (SourceRef(source_id, record, physical_lines)
               if source_id is not None and record is not None and 1 <= record <= 500_000
               else None)
        self.diagnostics = Diagnostics((Issue(
            code, label + message, "入力ファイルと指定内容を確認して再実行してください", ref,
        ),), 1)
        super().__init__(label + message)


def _problem(item: InputRequest | InputSnapshot, code: str, message: str,
             **location) -> InputReadError:
    return InputReadError(item.source_id, item.path, code, message, **location)


def _fingerprint(info: os.stat_result) -> tuple[int, ...]:
    # 先頭4項目はstat/fstat共通。ctimeは同じAPIの前後比較にのみ使う。
    # Windows Python 3.12ではstatの作成時刻とfstatの変更時刻が異なり得る。
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _open_readonly(path: Path) -> BinaryIO:
    # 非通常ファイルへの差し替え時にも、POSIXではFIFOのopen待ちを避ける。
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise


class AcquisitionStage(IntEnum):
    RESOLVING = 0
    CHECKING = 1
    READING = 2
    VERIFYING = 3


class SnapshotAcquirer:
    """既存Acquirerを実装。操作前の不変入力/モードは所有スレッドで取得して渡す。"""

    def __init__(self, existing: tuple[InputSnapshot, ...] = (),
                 mode: AcquisitionMode = AcquisitionMode.ADD,
                 limits: InputLimits = InputLimits()) -> None:
        if (type(existing) is not tuple or any(not isinstance(s, InputSnapshot) for s in existing)
                or not isinstance(mode, AcquisitionMode) or not isinstance(limits, InputLimits)):
            raise ValueError("取得コンテキストが不正です")
        if (len({s.source_id for s in existing}) != len(existing)
                or len({s.path for s in existing}) != len(existing)):
            raise ValueError("操作前入力が重複しています")
        self._existing, self._mode, self._limits = existing, mode, limits

    def acquire(self, requests: tuple[InputRequest, ...], cancel: CancelToken, *,
                progress: Callable[[AcquisitionStage], None] | None = None
                ) -> AcquisitionOutcome:
        _check(cancel)
        current = None
        try:
            if type(requests) is not tuple or any(not isinstance(r, InputRequest) for r in requests):
                raise InputReadError(None, None, "request", "取得要求はInputRequestのtupleが必要です")
            if not 1 <= len(requests) <= self._limits.max_files:
                raise InputReadError(None, None, "file_limit", "取得要求のファイル数が範囲外です")
            ids, paths = {r.source_id for r in requests}, {r.path for r in requests}
            if len(ids) != len(requests) or len(paths) != len(requests):
                raise InputReadError(None, None, "request", "IDまたは解決済みパスが重複しています")
            old = {s.source_id: s for s in self._existing}
            if self._mode is AcquisitionMode.RELOAD:
                for r in requests:
                    if r.source_id not in old or old[r.source_id].path != r.path:
                        raise _problem(r, "request", "再読込対象のID/パスが操作前入力と一致しません")
            retained = (() if self._mode is AcquisitionMode.REPLACE_ALL else tuple(
                s for s in self._existing if self._mode is not AcquisitionMode.RELOAD
                or s.source_id not in ids))
            if len(retained) + len(requests) > self._limits.max_files:
                raise InputReadError(None, None, "file_limit", "保持分を含むファイル数が上限を超えています")
            if ids & {s.source_id for s in retained} or paths & {s.path for s in retained}:
                raise InputReadError(None, None, "request", "保持入力と取得要求が重複しています")
            remaining = self._limits.max_bytes - sum(len(s.content) for s in retained)
            planned = 0
            metadata = []
            if progress is not None:
                progress(AcquisitionStage.CHECKING)
            # バッチ全件の容量を検査するまで本文を一切開かない。
            for current in requests:
                _check(cancel)
                try:
                    resolved = current.path.resolve(strict=True)
                except RuntimeError:
                    raise _problem(current, "path_not_resolved", "パスの実体を解決できません") from None
                if resolved != current.path:
                    raise _problem(current, "path_not_resolved", "開始前にパスの実体を解決してください")
                info = current.path.stat()
                if not stat.S_ISREG(info.st_mode):
                    raise _problem(current, "file_type", "通常ファイルだけを取得できます")
                planned += info.st_size
                if planned > remaining:
                    raise _problem(current, "byte_limit", "保持分を含む合計バイト数が上限を超えています")
                metadata.append(_fingerprint(info))
            if progress is not None:
                progress(AcquisitionStage.READING)
            snapshots = []
            for current, expected in zip(requests, metadata, strict=True):
                _check(cancel)
                with _open_readonly(current.path) as stream:
                    opened = os.fstat(stream.fileno())
                    opened_fingerprint = _fingerprint(opened)
                    if not stat.S_ISREG(opened.st_mode) or opened_fingerprint[:4] != expected[:4]:
                        raise _problem(current, "changed", "開く前後でファイルが変化しました")
                    blocks = []
                    size = 0
                    while True:
                        _check(cancel)
                        block = stream.read(min(_CHUNK_SIZE, remaining - size + 1))
                        _check(cancel)
                        if not block:
                            break
                        size += len(block)
                        if size > remaining:
                            raise _problem(current, "byte_limit", "読込中に合計バイト数の上限を超えました")
                        blocks.append(block)
                    if (_fingerprint(os.fstat(stream.fileno())) != opened_fingerprint
                            or size != expected[2]):
                        raise _problem(current, "changed", "読込中にファイルが変化しました")
                if _fingerprint(current.path.stat()) != expected:
                    raise _problem(current, "changed", "読込後にパスの実体が変化しました")
                encoding = (old[current.source_id].encoding
                            if self._mode is AcquisitionMode.RELOAD else Encoding.AUTO)
                snapshots.append(InputSnapshot(current.source_id, current.path, b"".join(blocks), encoding))
                remaining -= size
            if progress is not None:
                progress(AcquisitionStage.VERIFYING)
            for current, expected in zip(requests, metadata, strict=True):
                _check(cancel)
                if _fingerprint(current.path.stat()) != expected:
                    raise _problem(current, "changed", "取得完了前にファイルが変化しました")
            _check(cancel)
            return AcquisitionOutcome(tuple(snapshots))
        except InputReadError as error:
            _check(cancel)
            return AcquisitionOutcome(diagnostics=error.diagnostics)
        except OSError:
            # 予期しないワーカー例外の一般捕捉は呼出側の責務。
            _check(cancel)
            diagnostic = (InputReadError(current.source_id, current.path, "io", "ファイルを取得できません")
                          if current is not None else
                          InputReadError(None, None, "io", "ファイルを取得できません"))
            return AcquisitionOutcome(diagnostics=diagnostic.diagnostics)


@dataclass(frozen=True, slots=True)
class DecodedInput:
    snapshot: InputSnapshot
    text: str
    encoding: Encoding  # AUTOではなく実際に採用した方式。利用者の確認済みを意味しない。


class StrictDecoder:
    def _candidates(self, snapshot: InputSnapshot, cancel: CancelToken) -> tuple[Encoding, ...]:
        if not isinstance(snapshot, InputSnapshot):
            raise ValueError("固定スナップショットが必要です")
        _check(cancel)
        content = snapshot.content
        if content.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE,
                               codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            raise _problem(snapshot, "unsupported_bom", "UTF-16/32のBOMは非対応です")
        bom = content.startswith(codecs.BOM_UTF8)
        if bom and snapshot.encoding is Encoding.CP932:
            raise _problem(snapshot, "encoding_conflict", "UTF-8 BOMとCP932指定が矛盾しています")
        if bom:
            return (Encoding.UTF8_BOM,)
        if snapshot.encoding is Encoding.AUTO:
            return (Encoding.UTF8, Encoding.CP932)
        return (Encoding.CP932,) if snapshot.encoding is Encoding.CP932 else (Encoding.UTF8,)

    def _chunks(self, snapshot: InputSnapshot, encoding: Encoding, cancel: CancelToken):
        codec = "cp932" if encoding is Encoding.CP932 else "utf-8"
        decoder = codecs.getincrementaldecoder(codec)(errors="strict")
        data = memoryview(snapshot.content)[3 if encoding is Encoding.UTF8_BOM else 0:]
        for offset in range(0, len(data), _CHUNK_SIZE):
            _check(cancel)
            text = decoder.decode(data[offset:offset + _CHUNK_SIZE])
            if "\x00" in text:
                raise _problem(snapshot, "nul", "デコードした全文にNULが含まれています")
            yield text
        _check(cancel)
        text = decoder.decode(b"", final=True)
        if "\x00" in text:
            raise _problem(snapshot, "nul", "デコードした全文にNULが含まれています")
        yield text
        _check(cancel)

    def inspect(self, snapshot: InputSnapshot, cancel: CancelToken) -> Encoding:
        """全文を確認し採用方式だけ返す。デコードした全文は保持しない。"""
        for encoding in self._candidates(snapshot, cancel):
            try:
                for _ in self._chunks(snapshot, encoding, cancel):
                    pass
            except UnicodeDecodeError:
                _check(cancel)
                continue
            return encoding
        raise _problem(snapshot, "decode", "指定方式または対応候補で全文を厳密デコードできません")

    def decode(self, snapshot: InputSnapshot, cancel: CancelToken) -> str:
        return self.decode_detailed(snapshot, cancel).text

    def decode_detailed(self, snapshot: InputSnapshot, cancel: CancelToken) -> DecodedInput:
        for encoding in self._candidates(snapshot, cancel):
            try:
                text = "".join(self._chunks(snapshot, encoding, cancel))
            except UnicodeDecodeError:
                _check(cancel)
                continue
            _check(cancel)
            return DecodedInput(snapshot, text, encoding)
        raise _problem(snapshot, "decode", "指定方式または対応候補で全文を厳密デコードできません")


@dataclass(frozen=True, slots=True)
class RawRecord:
    source: SourceRef
    values: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RawCsv:
    decoded: DecodedInput
    headers: tuple[str, ...]
    records: tuple[RawRecord, ...]


class CsvReader:
    def __init__(self, limits: InputLimits = InputLimits()) -> None:
        if not isinstance(limits, InputLimits):
            raise ValueError("入力上限が必要です")
        self._limits = limits
        self._decoder = StrictDecoder()

    def _structure(self, text: str, snapshot: InputSnapshot, cancel: CancelToken) -> None:
        self._structure_chunks((text[i:i + _CHUNK_SIZE] for i in range(0, len(text), _CHUNK_SIZE)),
                               snapshot, cancel)

    def _structure_chunks(self, chunks, snapshot: InputSnapshot, cancel: CancelToken) -> None:
        state, field_chars, columns, position = "start", 0, 1, 0
        pending_cr = False
        for chunk in chunks:
            _check(cancel)
            for char in chunk:
                if position % _CHECK_INTERVAL == 0:
                    _check(cancel)
                position += 1
                if pending_cr:
                    if char != "\n":
                        raise _problem(snapshot, "csv_structure", "引用外の単独CRは許可されません")
                    pending_cr = False
                    continue
                if state == "quoted":
                    if char == '"':
                        state = "after_quote"
                    else:
                        field_chars += 1
                elif state == "after_quote" and char == '"':
                    state = "quoted"
                    field_chars += 1
                elif char == ',' or char in '\r\n':
                    if char == ',':
                        columns += 1
                        if columns > self._limits.max_columns:
                            raise _problem(snapshot, "column_limit", "列数の上限を超えています")
                    else:
                        columns = 1
                        pending_cr = char == "\r"
                    state, field_chars = "start", 0
                elif state == "after_quote":
                    raise _problem(snapshot, "csv_structure", "閉じ引用符の後に不正な文字があります")
                elif char == '"':
                    if state != "start":
                        raise _problem(snapshot, "csv_structure", "非引用フィールド中の引用符です")
                    state = "quoted"
                else:
                    state = "unquoted"
                    field_chars += 1
                if field_chars > self._limits.max_field_chars:
                    raise _problem(snapshot, "field_limit", "1フィールドの文字数上限を超えています")
        _check(cancel)
        if pending_cr:
            raise _problem(snapshot, "csv_structure", "引用外の単独CRは許可されません")
        if state == "quoted":
            raise _problem(snapshot, "csv_structure", "引用符が閉じていません")

    def _remaining(self, remaining_records: int | None) -> int:
        remaining = self._limits.max_records if remaining_records is None else remaining_records
        integer(remaining, 0, self._limits.max_records)
        return remaining

    def _prepare(self, snapshot: InputSnapshot, cancel: CancelToken,
                 remaining: int) -> tuple[Encoding, int]:
        _check(cancel)
        if not isinstance(snapshot, InputSnapshot):
            raise ValueError("固定スナップショットが必要です")
        if len(snapshot.content) > self._limits.max_bytes:
            raise _problem(snapshot, "byte_limit", "入力バイト数が上限を超えています")
        encoding = self._decoder.inspect(snapshot, cancel)
        self._structure_chunks(self._decoder._chunks(snapshot, encoding, cancel), snapshot, cancel)
        # 同じ固定bytesの全レコードを検査する。行は蓄積せず、件数だけを保持する。
        with self._records(snapshot, encoding, cancel, remaining) as records:
            count = sum(1 for _ in records)
        _check(cancel)
        return encoding, count

    @contextmanager
    def _records(self, snapshot: InputSnapshot, encoding: Encoding, cancel: CancelToken,
                 remaining: int, count: int | None = None):
        codec = "cp932" if encoding is Encoding.CP932 else "utf-8"
        raw = _SnapshotBytes(snapshot.content, 3 if encoding is Encoding.UTF8_BOM else 0, cancel)
        with io.TextIOWrapper(io.BufferedReader(raw, buffer_size=_CHUNK_SIZE),
                              encoding=codec, errors="strict", newline="") as text:
            records = CsvRecordStream(csv.reader(text, strict=True), snapshot, encoding,
                                      cancel, remaining, self._limits.max_columns)
            records._validated_record_count = count
            try:
                _check(cancel)
                yield records
            finally:
                records.close()

    @contextmanager
    def stream(self, snapshot: InputSnapshot, cancel: CancelToken, *,
               remaining_records: int | None = None):
        """全構造検査後に逐次供給。手動の複数入力処理では残りの総件数を渡す。"""
        _check(cancel)
        remaining = self._remaining(remaining_records)
        encoding, count = self._prepare(snapshot, cancel, remaining)
        with self._records(snapshot, encoding, cancel, remaining, count) as records:
            yield records

    @contextmanager
    def stream_many(self, snapshots: tuple[InputSnapshot, ...], cancel: CancelToken):
        """全入力の構造/合計上限を検査後、入力順のstreamのtupleを供給する。"""
        _check(cancel)
        self._validate_many(snapshots)
        remaining = self._limits.max_records
        prepared = []
        for snapshot in snapshots:
            encoding, count = self._prepare(snapshot, cancel, remaining)
            prepared.append((snapshot, encoding, remaining, count))
            remaining -= count
        with ExitStack() as stack:
            streams = tuple(stack.enter_context(self._records(snapshot, encoding, cancel, budget, count))
                            for snapshot, encoding, budget, count in prepared)
            _check(cancel)
            yield streams

    def read(self, snapshot: InputSnapshot, cancel: CancelToken) -> RawCsv:
        _check(cancel)
        if not isinstance(snapshot, InputSnapshot):
            raise ValueError("固定スナップショットが必要です")
        if len(snapshot.content) > self._limits.max_bytes:
            raise _problem(snapshot, "byte_limit", "入力バイト数が上限を超えています")
        return self._read(snapshot, cancel, self._limits.max_records)

    def _read(self, snapshot: InputSnapshot, cancel: CancelToken, remaining: int) -> RawCsv:
        decoded = self._decoder.decode_detailed(snapshot, cancel)
        self._structure(decoded.text, snapshot, cancel)
        # StringIOは作らず、既存の全文から物理行のスライスだけを渡す。
        records = CsvRecordStream(csv.reader(_physical_lines(decoded.text), strict=True),
                                  snapshot, decoded.encoding, cancel, remaining,
                                  self._limits.max_columns)
        try:
            return RawCsv(decoded, records.headers, tuple(records))
        finally:
            records.close()

    def _validate_many(self, snapshots: tuple[InputSnapshot, ...]) -> None:
        if (type(snapshots) is not tuple or not 1 <= len(snapshots) <= self._limits.max_files
                or any(not isinstance(s, InputSnapshot) for s in snapshots)):
            raise ValueError("入力スナップショットのtupleと許容件数が必要です")
        if (len({s.source_id for s in snapshots}) != len(snapshots)
                or len({s.path for s in snapshots}) != len(snapshots)):
            raise ValueError("入力が重複しています")
        if sum(len(s.content) for s in snapshots) > self._limits.max_bytes:
            raise InputReadError(None, None, "byte_limit", "合計バイト数が上限を超えています")

    def read_many(self, snapshots: tuple[InputSnapshot, ...], cancel: CancelToken) -> tuple[RawCsv, ...]:
        _check(cancel)
        self._validate_many(snapshots)
        results = []
        remaining = self._limits.max_records
        for snapshot in snapshots:
            parsed = self._read(snapshot, cancel, remaining)
            results.append(parsed)
            remaining -= len(parsed.records)
        _check(cancel)
        return tuple(results)


_LINE_ENDING = re.compile(r"\r\n|\r|\n")


def _physical_lines(text: str):
    start = 0
    for match in _LINE_ENDING.finditer(text):
        yield text[start:match.end()]
        start = match.end()
    if start < len(text):
        yield text[start:]


class _SnapshotBytes(io.RawIOBase):
    """bytes全体を複製しないreadintoアダプタ。OSファイルは開かない。"""

    def __init__(self, content: bytes, offset: int, cancel: CancelToken) -> None:
        super().__init__()
        self._data = memoryview(content)
        self._offset, self._cancel = offset, cancel

    def readable(self):
        return not self.closed

    def readinto(self, buffer):
        if self.closed:
            raise ValueError("ストリームは閉じています")
        _check(self._cancel)
        size = min(len(buffer), len(self._data) - self._offset)
        buffer[:size] = self._data[self._offset:self._offset + size]
        self._offset += size
        _check(self._cancel)
        return size

    def close(self):
        if not self.closed:
            self._data.release()
        super().close()


class CsvRecordStream:
    """コンテキスト内でのみ消費する単回iterator。completedはEOF到達だけを示す。"""

    def __init__(self, reader, snapshot: InputSnapshot, encoding: Encoding,
                 cancel: CancelToken, remaining: int, max_columns: int) -> None:
        self.snapshot, self.encoding = snapshot, encoding
        self._reader, self._cancel, self._remaining = reader, cancel, remaining
        self._completed, self._closed, self._number = False, False, 0
        self._validated_record_count = None
        try:
            _check(cancel)
            headers = next(reader, None)
        except csv.Error:
            raise _problem(snapshot, "csv_structure", "標準CSV解析器が構造を拒否しました") from None
        if headers is None:
            raise _problem(snapshot, "empty", "空ファイルです")
        if not headers or any(not h.strip() for h in headers) or len(set(headers)) != len(headers):
            raise _problem(snapshot, "header", "空または重複した列名があります")
        if len(headers) > max_columns:
            raise _problem(snapshot, "column_limit", "列数の上限を超えています")
        self.headers = tuple(headers)
        self._previous_line = reader.line_num

    @property
    def completed(self):
        return self._completed

    @property
    def record_count(self):
        """stream/stream_manyが事前検査したデータ件数。検証証跡ではない。"""
        return self._validated_record_count

    def __iter__(self):
        return self

    def __next__(self):
        if self._closed:
            raise ValueError("ストリームは閉じているか、直前の処理で失敗しています")
        if self._completed:
            raise StopIteration
        try:
            _check(self._cancel)
            try:
                values = next(self._reader)
            except StopIteration:
                _check(self._cancel)
                self._completed = True
                raise
            except csv.Error:
                raise _problem(self.snapshot, "csv_structure", "標準CSV解析器が構造を拒否しました") from None
            self._number += 1
            lines = (self._previous_line + 1, self._reader.line_num)
            if self._number > self._remaining:
                raise _problem(self.snapshot, "record_limit", "総データレコード数が上限を超えています",
                               record=self._number, physical_lines=lines)
            if len(values) != len(self.headers):
                raise _problem(self.snapshot, "row_width", "空レコードまたはヘッダーと異なる列数です",
                               record=self._number, physical_lines=lines)
            self._previous_line = self._reader.line_num
            return RawRecord(SourceRef(self.snapshot.source_id, self._number, lines), tuple(values))
        except StopIteration:
            raise
        except Exception:
            self.close()
            raise

    def close(self):
        self._closed = True
        self._reader = None
