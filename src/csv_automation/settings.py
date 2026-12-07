"""SPEC §7 のアプリ内設定 v1。スナップショットや確認の証跡は永続化しない。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, BinaryIO, Callable

from .confirmation import ConfirmationPreview, prepared_for
from .contracts import (
    ColumnBinding, CommonColumn, Conditions, DataType, Diagnostics, Encoding,
    InputSnapshot, Issue, Metric, MetricKind, Period, name,
)
from .mapping import match_headers
from .preview_text import display_cell

if TYPE_CHECKING:
    from .ports import CancelToken, SaveOutcome
    from .saving import NonReplacingSave

MAX_BYTES = 1_000_000
MAX_DEPTH = 10
MAX_FILES = 100


class SettingsError(ValueError):
    def __init__(self, code: str, message: str, diagnostics: Diagnostics | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics or Diagnostics((
            Issue(code, message, "設定内容と割り当てた入力を確認してください"),
        ), 1)


@dataclass(frozen=True, slots=True)
class SourceSettings:
    source_id: str
    headers: tuple[str, ...]
    encoding: Encoding


@dataclass(frozen=True, slots=True)
class Settings:
    conditions: Conditions
    sources: tuple[SourceSettings, ...]


def _object(value, *keys):
    if type(value) is not dict:
        raise ValueError("設定項目にはJSONオブジェクトが必要です")
    if value.keys() - set(keys):
        raise SettingsError("settings_unknown_key", "許可されていない設定キーがあります")
    if set(keys) - value.keys():
        raise SettingsError("settings_missing_key", "必須の設定キーがありません")
    return value


def _pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SettingsError("settings_duplicate_key", "JSONキーが重複しています")
    return result


def _array(value, minimum, maximum):
    if type(value) is not list or not minimum <= len(value) <= maximum:
        raise ValueError("設定配列の型または件数が不正です")
    return value


def _name(value):
    name(value)
    value.encode("utf-8")  # JSONエスケープされた孤立サロゲートを拒否
    if "\x00" in value:
        raise ValueError("名前にNULは指定できません")
    return value


def _label(value, *, identifier=False):
    _name(value)
    candidate = value.strip()
    if (PureWindowsPath(candidate).drive or candidate.startswith(("/", "\\", "./", "../"))
            or "\\" in candidate or "://" in candidate
            or (identifier and "/" in candidate)):
        raise SettingsError("settings_path", "名前や識別子にパスは指定できません")
    return value


def _choice(enum, value, field_name):
    if type(value) is not str or value not in {member.value for member in enum}:
        raise ValueError(f"{field_name}の指定が不正です")
    return enum(value)


def _optional_label(value):
    return None if value is None else _label(value)


def _check_depth(text):
    depth = 0
    quoted = escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise SettingsError("settings_depth", "JSONの入れ子が上限を超えています")
        elif char in "]}":
            depth -= 1
            if depth < 0:
                raise ValueError("JSONの構造が不正です")


def _from_document(document):
    root = _object(document, "schema_version", "sources", "columns", "bindings", "groups",
                   "metrics", "period", "period_column", "average_places", "rounding")
    if type(root["schema_version"]) is not int or root["schema_version"] != 1:
        raise SettingsError("settings_version", "対応する schema_version は整数の1です")
    if root["rounding"] != "ROUND_HALF_UP":
        raise SettingsError("settings_rounding", "丸め方式は確定済みの ROUND_HALF_UP が必要です")
    sources = []
    for item in _array(root["sources"], 1, MAX_FILES):
        source = _object(item, "source_id", "headers", "encoding")
        encoding = _choice(Encoding, source["encoding"], "文字コード")
        if encoding is Encoding.AUTO:
            raise SettingsError("settings_encoding", "文字コードには確定した採用方式が必要です")
        sources.append(SourceSettings(
            _label(source["source_id"], identifier=True),
            tuple(_name(h) for h in _array(source["headers"], 1, 100)),
            encoding,
        ))

    columns = []
    for item in _array(root["columns"], 1, 100):
        column = _object(item, "name", "dtype", "nullable")
        columns.append(CommonColumn(_label(column["name"]), _choice(DataType, column["dtype"], "列型"), column["nullable"]))
    bindings = []
    for item in _array(root["bindings"], 0, MAX_FILES * 100):
        binding = _object(item, "source_id", "source_name", "source_index", "common_name", "date_format")
        bindings.append(ColumnBinding(
            _label(binding["source_id"], identifier=True), _name(binding["source_name"]),
            binding["source_index"], _label(binding["common_name"]), binding["date_format"],
        ))
    metrics = []
    for item in _array(root["metrics"], 1, 100):
        metric = _object(item, "kind", "output_name", "column")
        metrics.append(Metric(_choice(MetricKind, metric["kind"], "指標種別"), _label(metric["output_name"]),
                              _optional_label(metric["column"])))
    conditions = Conditions(
        tuple(columns), tuple(bindings), tuple(_label(g) for g in _array(root["groups"], 0, 100)),
        tuple(metrics), root["average_places"], _optional_label(root["period_column"]),
        None if root["period"] is None else _choice(Period, root["period"], "期間粒度"),
    )
    ids = {source.source_id for source in sources}
    if len(ids) != len(sources):
        raise ValueError("入力識別子が重複しています")
    if any(binding.source_id not in ids for binding in bindings):
        raise ValueError("列対応が未定義の入力を参照しています")
    for source in sources:
        match = match_headers(source.source_id, source.headers, conditions)
        if match.diagnostics.total_errors:
            raise SettingsError("settings_binding", "設定内の列対応とヘッダーが一致しません",
                                match.diagnostics)
    return Settings(conditions, tuple(sources))


class SettingsJson:
    def decode(self, data: bytes) -> Settings:
        if type(data) is not bytes:
            raise SettingsError("settings_type", "設定にはJSONのバイト列が必要です")
        if len(data) > MAX_BYTES:
            raise SettingsError("settings_size", "設定JSONのサイズが上限を超えています")
        try:
            text = data.decode("utf-8")
            _check_depth(text)
            return _from_document(json.loads(text, object_pairs_hook=_pairs, parse_constant=_reject_constant))
        except SettingsError:
            raise
        except json.JSONDecodeError as exc:
            raise SettingsError("settings_json", "JSONの構文が不正です") from exc
        except UnicodeError as exc:
            raise SettingsError("settings_unicode", "設定JSONには正常なUTF-8文字が必要です") from exc
        except ValueError as exc:
            raise SettingsError("settings_value", "設定値の型、範囲、または参照が不正です") from exc

    def encode(self, settings: Settings) -> bytes:
        conditions = settings.conditions
        document = {
            "schema_version": 1,
            "sources": [{"source_id": s.source_id, "headers": list(s.headers),
                         "encoding": s.encoding.value} for s in settings.sources],
            "columns": [{"name": c.name, "dtype": c.dtype.value, "nullable": c.nullable}
                        for c in conditions.columns],
            "bindings": [{"source_id": b.source_id, "source_name": b.source_name,
                          "source_index": b.source_index, "common_name": b.common_name,
                          "date_format": b.date_format} for b in conditions.bindings],
            "groups": list(conditions.groups),
            "metrics": [{"kind": m.kind.value, "output_name": m.output_name, "column": m.column}
                        for m in conditions.metrics],
            "period": conditions.period.value if conditions.period is not None else None,
            "period_column": conditions.period_column,
            "average_places": conditions.average_places,
            "rounding": "ROUND_HALF_UP",
        }
        try:
            data = json.dumps(document, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise SettingsError("settings_value", "JSONに保存できない設定値です") from exc
        self.decode(data)
        return data


def _reject_constant(_):
    raise ValueError("非有限の数値は指定できません")


def load_settings(path: Path) -> Settings:
    """明示的に指定した設定ファイルだけを読む。"""
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
    except OSError as exc:
        raise SettingsError("settings_read", "設定ファイルを読み込めませんでした") from exc
    return SettingsJson().decode(data)


def prepare_settings_save(
    path: Path, confirmation: ConfirmationPreview, cancel: CancelToken, *,
    register_temporary: Callable[[Path], None] | None = None,
) -> NonReplacingSave:
    from .saving import prepare_save

    if (not isinstance(confirmation, ConfirmationPreview)
            or not prepared_for(confirmation, confirmation.request)
            or any(review.mapping.diagnostics.total_errors for review in confirmation.files)):
        raise SettingsError("settings_confirmation", "保存には有効な列対応とプレビューが必要です")

    def write_and_verify(stream: BinaryIO) -> None:
        stream.write(data)
        stream.seek(0)
        if stream.read(MAX_BYTES + 1) != data:
            raise OSError("設定の書き込み検証に失敗しました")

    settings = Settings(confirmation.request.conditions, tuple(
        SourceSettings(review.snapshot.source_id, review.mapping.headers, review.encoding)
        for review in confirmation.files
    ))
    data = SettingsJson().encode(settings)
    return prepare_save(path, confirmation.request.inputs, cancel, write_and_verify,
                        register_temporary=register_temporary)


def save_settings(path: Path, confirmation: ConfirmationPreview, cancel: CancelToken) -> SaveOutcome:
    """利用者が指定した保存先へ、確認された入力構成と条件だけを保存する。"""
    from .ports import SaveOutcome
    from .saving import SaveCancelled

    try:
        prepared = prepare_settings_save(path, confirmation, cancel)
        if cancel.is_cancelled:
            prepared.discard()
            raise SaveCancelled()
    except SettingsError as exc:
        return SaveOutcome(False, exc.diagnostics)
    except FileExistsError:
        error = SettingsError("save_conflict", "同名の保存先が既に存在します")
    except SaveCancelled:
        error = SettingsError("save_cancelled", "設定の保存を中断しました")
    except (OSError, ValueError, RuntimeError):
        error = SettingsError("settings_write", "設定を保存できませんでした。保存先を確認してください")
    else:
        return prepared.commit()
    return SaveOutcome(False, error.diagnostics)


@dataclass(frozen=True, slots=True)
class SettingsApplication:
    conditions: Conditions
    inputs: tuple[InputSnapshot, ...]
    _issued: tuple[tuple[InputSnapshot, ...], tuple[InputSnapshot, ...], Conditions, CancelToken] | None = field(
        default=None, init=False, repr=False, compare=False,
    )

    def applies_to(self, original: tuple[InputSnapshot, ...], *, cancel: CancelToken | None = None) -> bool:
        return (self._issued is not None and self._issued[0] is original
                and self._issued[1] is self.inputs and self._issued[2] is self.conditions
                and (cancel is None or self._issued[3] is cancel)
                and not self._issued[3].is_cancelled)


def prepare_settings_application(
    settings: Settings, inputs: tuple[InputSnapshot, ...], cancel: CancelToken,
) -> SettingsApplication:
    """割り当て済みスナップショットで照合する。所有スレッドの状態は変更しない。"""
    from .reading import CsvReader, InputReadError, ReadCancelled

    by_id = {snapshot.source_id: snapshot for snapshot in inputs}
    ids = {source.source_id for source in settings.sources}
    if not ids or len(ids) != len(settings.sources) or len(by_id) != len(inputs) or by_id.keys() != ids:
        raise SettingsError("settings_assignment", "現在の入力を各設定識別子に一つずつ割り当ててください")
    candidates = tuple(replace(by_id[source.source_id], encoding=source.encoding)
                       for source in settings.sources)
    try:
        settings.conditions.validate_inputs(candidates)
        with CsvReader().stream_many(candidates, cancel) as streams:
            for source, stream in zip(settings.sources, streams, strict=True):
                if stream.encoding is not source.encoding:
                    raise SettingsError("settings_encoding",
                                        f"[{display_cell(source.source_id)}] 文字コードが設定と一致しません")
                match = match_headers(source.source_id, stream.headers, settings.conditions)
                if match.diagnostics.total_errors:
                    raise SettingsError("settings_binding", "現在の入力と設定の列対応が一致しません",
                                        match.diagnostics)
                if stream.headers != source.headers:
                    raise SettingsError("settings_headers",
                                        f"[{display_cell(source.source_id)}] ヘッダー構成が設定と一致しません")
    except InputReadError as exc:
        message = ("割り当てたCSVを設定の文字コードで読み込めませんでした" if exc.code == "decode"
                   else "割り当てたCSVの形式を読み込めませんでした")
        raise SettingsError("settings_input", message, exc.diagnostics) from exc
    except ReadCancelled as exc:
        raise SettingsError("settings_cancelled", "設定の再適用を中断しました") from exc
    except SettingsError:
        raise
    except ValueError as exc:
        raise SettingsError("settings_value", "設定値の型、範囲、または参照が不正です") from exc
    if cancel.is_cancelled:
        raise SettingsError("settings_cancelled", "設定の再適用を中断しました")
    result = SettingsApplication(settings.conditions, candidates)
    object.__setattr__(result, "_issued", (inputs, candidates, settings.conditions, cancel))
    return result
