"""取得・検証・集計・保存の境界。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Protocol

from .contracts import (
    AggregateResult, Conditions, Diagnostics, Generation, InputSnapshot, TypedRow,
)
from .state import InputRequest, RunOutcome, RunVerifier
from .validation import ValidationOutcome, ValidationRequest


if TYPE_CHECKING:
    from .settings import Settings


class CancelToken(Protocol):
    """ワーカーは安全な区切りで照会する。Controller/Tkへはアクセスしない。"""

    @property
    def is_cancelled(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class AcquisitionOutcome:
    snapshots: tuple[InputSnapshot, ...] = ()
    diagnostics: Diagnostics = Diagnostics()

    def __post_init__(self) -> None:
        if (type(self.snapshots) is not tuple
                or any(not isinstance(s, InputSnapshot) for s in self.snapshots)
                or not isinstance(self.diagnostics, Diagnostics)):
            raise ValueError("取得結果が不正です")
        if self.diagnostics.total_errors and self.snapshots:
            raise ValueError("取得失敗時は部分成功を返しません")


class Acquirer(Protocol):
    def acquire(self, requests: tuple[InputRequest, ...], cancel: CancelToken
                ) -> AcquisitionOutcome: ...


class Decoder(Protocol):
    def decode(self, snapshot: InputSnapshot, cancel: CancelToken) -> str: ...


class Validator(Protocol):
    """行を逐次供給する。証跡の受理まではコールバックの処理成果も暫定。"""

    def validate(self, request: ValidationRequest, *,
                 on_row: Callable[[TypedRow], None] | None = None) -> ValidationOutcome: ...


class ValidationConsumer(Protocol):
    """1実行専用。行を逐次処理し、一時状態を外部へ公開しない。"""

    def consume(self, row: TypedRow) -> None: ...
    def finish(self) -> object:
        """破棄処理から独立した、不変かつ非Noneの成果を返す。"""
        ...
    def discard(self) -> None:
        """常に一時状態と一時資源を解放する。処理中の例外を優先する。"""
        ...


class ValidationPipeline(Protocol):
    """Controller発行要求を処理し、成功時だけ証跡と消費成果の組を返す。"""

    def run(self, request: ValidationRequest, consumer: ValidationConsumer
            ) -> ValidationOutcome: ...


class AggregationRun(ValidationConsumer, Protocol):
    """同じワーカーで1行ずつ処理する実行単位。失敗時は例外で終了する。"""

    def finish(self) -> AggregateResult:
        """破棄から独立した不変の集計候補を返し、実行を終了する。"""
        ...


class Aggregator(Protocol):
    def start(self, conditions: Conditions, generation: Generation,
              cancel: CancelToken) -> AggregationRun: ...


class OutputValidator(Protocol):
    """ワーカーで整合検査済みの候補を検証する。失敗は診断または例外で通知する。

    エラー0件の診断を成功とし、中断時は成功証跡を発行しない。
    候補の公開・状態更新・保存は呼び出し側の責務とする。
    """

    def validate(self, result: AggregateResult, cancel: CancelToken) -> Diagnostics: ...


class Pipeline(Protocol):
    def run(self, inputs: tuple[InputSnapshot, ...], conditions: Conditions,
            generation: Generation, cancel: CancelToken) -> RunOutcome: ...


class ConfigCodec(Protocol):
    def decode(self, data: bytes) -> Settings: ...
    def encode(self, settings: Settings) -> bytes: ...


@dataclass(frozen=True, slots=True)
class SaveOutcome:
    committed: bool
    diagnostics: Diagnostics = Diagnostics()
    cleanup_warning: str = ""

    def __post_init__(self) -> None:
        if (type(self.committed) is not bool or not isinstance(self.diagnostics, Diagnostics)
                or type(self.cleanup_warning) is not str
                or (self.committed and self.diagnostics.total_errors)
                or (self.cleanup_warning and not self.committed)):
            raise ValueError("保存結果が不正です")


class PreparedSave(Protocol):
    """prepare成功後の自前一時ファイルを所有。既存ファイルを変更しない。

    commitはController.begin_commit成功後だけ呼び、中断不可。
    確定後の後始末失敗はcommitted=Trueと警告で返す。
    discardは自前一時ファイルだけを片付け、確定済み最終名を削除しない。
    """

    def commit(self) -> SaveOutcome: ...
    def discard(self) -> None: ...


class ExcelWriter(Protocol):
    """内容検証・flush/fsync・close済みの同一ディレクトリ一時ファイルを準備。

    targetと入力の実体一致を拒否。既存targetを上書きせず、確定は非置換操作。
    準備失敗/中断では自前一時ファイルを後始末して例外を通知する。
    """

    def prepare(self, result: AggregateResult, target: Path,
                inputs: tuple[InputSnapshot, ...], cancel: CancelToken) -> PreparedSave: ...
