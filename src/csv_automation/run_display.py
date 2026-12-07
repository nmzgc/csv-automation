"""Tkに依存しない集計結果と診断の表示データ。"""

from dataclasses import dataclass

from .conditions_edit import issue_location
from .contracts import Issue
from .output_validation import OutputIssue
from .state import View

RESULT_PREVIEW_ROWS = 1000


@dataclass(frozen=True, slots=True)
class ResultPreview:
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    summary: str
    metrics: tuple[tuple[str, int, int], ...]


def result_preview(view: View) -> ResultPreview | None:
    result = view.result
    if result is None or result.generation != view.generation or result.counts is None:
        return None
    rows = tuple(tuple("" if value is None else str(value) for value in row)
                 for row in result.rows[:RESULT_PREVIEW_ROWS])
    totals = result.counts.totals
    metrics = tuple((metric.output_name, counts.valid, counts.missing)
                    for metric, counts in zip(view.conditions.metrics, totals.metrics, strict=True))
    summary = (f"採用 {totals.row_count} 行 ｜ 集計結果 {len(rows)} / {result.group_rows} 行を表示")
    return ResultPreview(result.headers, rows, summary, metrics)


def diagnostic_row(
    issue: Issue, source_id: str | None = None, filename: str | None = None,
) -> tuple[str, str, str]:
    location = issue_location(issue, source_id, filename)
    message = issue.message
    if isinstance(issue, OutputIssue):
        message = message.removeprefix(f"{location} ")
    return location, message, issue.remedy


def run_failure_status(view: View, *, include_notice: bool = True) -> str:
    issues = view.diagnostics.errors
    messages = []
    if any(issue.code == "invalid_cell" for issue in issues):
        messages.append("型エラーがあります")
    if any(isinstance(issue, OutputIssue) for issue in issues):
        messages.append("出力制限違反があります")
    if include_notice and view.notice:
        messages.append(view.notice)
    return " ｜ ".join(messages)


def save_status(view: View, reason: str) -> str:
    if view.can_save:
        return "Excel保存可"
    return f"Excel保存不可（{reason or '出力検証済みの結果が必要です'}）"
