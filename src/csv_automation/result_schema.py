"""集計条件から決まる出力列のスキーマ（D-45）。"""

from .contracts import Conditions


def expected_result_headers(conditions: Conditions) -> tuple[str, ...]:
    """グループ列、期間キー、指標の順で出力列名を返す。"""
    groups = conditions.groups
    metrics = tuple(metric.output_name for metric in conditions.metrics)
    if conditions.period is not None:
        groups += (conditions.period.output_header,)
    return groups + metrics
