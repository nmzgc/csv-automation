"""実ヘッダーと列対応候補の純粋な照合。確認・型検証・結果確定は行わない。"""

from dataclasses import dataclass

from .contracts import ColumnBinding, CommonColumn, Conditions, Diagnostics, Issue, name, required_column_names


@dataclass(frozen=True, slots=True)
class SourceColumn:
    source_name: str
    source_index: int  # 0-based。未対応列も元の位置を保持する。


@dataclass(frozen=True, slots=True)
class HeaderMatch:
    """照合情報だけを保持する。利用者確認や全件検証の証跡ではない。"""

    source_id: str
    headers: tuple[str, ...]
    matched_bindings: tuple[ColumnBinding, ...]
    unmapped_columns: tuple[SourceColumn, ...]
    missing_columns: tuple[CommonColumn, ...]
    diagnostics: Diagnostics


def match_headers(source_id: str, headers: tuple[str, ...], conditions: Conditions) -> HeaderMatch:
    """1入力を照合する。他入力/未取得IDの候補は変更せず、照合対象から除外する。

    headersは読み込み層が返すBOM除去済みの実ヘッダーを渡す。CSV全体の構造検査や
    全入力IDの存在検査は代行しない。条件の合成/分配制約は既存Conditionsが保証する。
    """
    name(source_id)
    if not isinstance(conditions, Conditions):
        raise ValueError("列対応候補にはConditionsが必要です")
    if (type(headers) is not tuple or not 1 <= len(headers) <= 100
            or any(type(h) is not str or not h.strip() or "\x00" in h or len(h) > 32_767
                   for h in headers)):
        raise ValueError("有効な実ヘッダーのtupleが必要です")
    if len(set(headers)) != len(headers):
        raise ValueError("実ヘッダーが重複しています")

    errors = []
    matched = []
    candidates = sorted((b for b in conditions.bindings if b.source_id == source_id),
                        key=lambda b: b.source_index)
    for binding in candidates:
        if binding.source_index >= len(headers):
            errors.append(Issue(
                "header_index", f"[{source_id}] 元列位置{binding.source_index + 1}が実ヘッダーの範囲外です",
                "実ヘッダーの列名と位置を確認し、対応を設定し直してください", column=binding.common_name,
            ))
        elif headers[binding.source_index] != binding.source_name:
            errors.append(Issue(
                "header_mismatch",
                f"[{source_id}] 元列位置{binding.source_index + 1}の実列名が候補{binding.source_name!r}と一致しません",
                "列順・列名を確認し、対応を明示的に設定し直してください", column=binding.common_name,
            ))
        else:
            matched.append(binding)

    required = required_column_names(conditions.columns, conditions.groups, conditions.metrics,
                                     conditions.period_column)
    mapped_names = {b.common_name for b in matched}
    missing = tuple(c for c in conditions.columns if c.name not in mapped_names)
    for column in missing:
        if column.name in required:
            errors.append(Issue(
                "missing_column", f"[{source_id}] 使用列または空欄不許可列{column.name!r}の対応がありません",
                "実ヘッダーと対応を確認してください。使用列や空欄不許可列の欠損は許可されません",
                column=column.name,
            ))
    mapped_indices = {b.source_index for b in matched}
    unmapped = tuple(SourceColumn(header, index) for index, header in enumerate(headers)
                     if index not in mapped_indices)
    return HeaderMatch(source_id, headers, tuple(matched), unmapped, missing,
                       Diagnostics(tuple(errors), len(errors)))
