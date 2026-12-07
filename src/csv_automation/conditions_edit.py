"""編集画面の作業コピー。確定時に既存の条件契約で検査する。"""

from dataclasses import replace

from .contracts import ColumnBinding, CommonColumn, Conditions, Issue, Metric
from .output_validation import OutputIssue
from .state import Controller

DATE_FORMATS = ("YYYY-MM-DD", "YYYY/MM/DD", "YYYYMMDD")


class ConditionsDraft:
    def __init__(self, controller: Controller) -> None:
        controller.begin_conditions_edit()
        self._controller = controller
        current = controller.view.conditions
        self.columns = list(current.columns if current else ())
        self.bindings = list(current.bindings if current else ())
        self.groups = list(current.groups if current else ())
        self.metrics = list(current.metrics if current else ())
        self.period_column = current.period_column if current else None
        self.period = current.period if current else None
        self.average_places = current.average_places if current else 2

    def set_column(self, column: CommonColumn, old_name: str | None = None) -> None:
        if any(c.name == column.name and c.name != old_name for c in self.columns):
            raise ValueError("共通列名が重複しています")
        if old_name is None:
            self.columns.append(column)
            return
        old = next(c for c in self.columns if c.name == old_name)
        self.columns[self.columns.index(old)] = column
        self.groups = [column.name if group == old_name else group for group in self.groups]
        self.metrics = [replace(m, column=column.name) if m.column == old_name else m
                        for m in self.metrics]
        if self.period_column == old_name:
            self.period_column = column.name
        for index, binding in enumerate(self.bindings):
            if binding.common_name == old_name:
                date_format = binding.date_format if column.dtype is old.dtype else None
                self.bindings[index] = replace(binding, common_name=column.name, date_format=date_format)

    def remove_column(self, name: str) -> None:
        self.columns = [c for c in self.columns if c.name != name]
        self.bindings = [b for b in self.bindings if b.common_name != name]
        self.groups = [group for group in self.groups if group != name]
        self.metrics = [m for m in self.metrics if m.column != name]
        if self.period_column == name:
            self.period_column = self.period = None

    def set_binding(self, source_id: str, headers: tuple[str, ...], index: int,
                    target: str, date_format: str | None = None) -> None:
        if any(b.source_id == source_id and b.common_name == target and b.source_index != index
               for b in self.bindings):
            raise ValueError("このファイルでは同じ共通列に複数の元列を対応させられません")
        binding = ColumnBinding(source_id, headers[index], index, target, date_format)
        self.clear_binding(source_id, index)
        self.bindings.append(binding)

    def clear_binding(self, source_id: str, index: int) -> None:
        self.bindings = [b for b in self.bindings if (b.source_id, b.source_index) != (source_id, index)]

    def conditions(self) -> Conditions:
        return Conditions(tuple(self.columns), tuple(self.bindings), tuple(self.groups),
                          tuple(self.metrics), self.average_places, self.period_column, self.period)

    def source_bindings(self, source_id: str) -> dict[int, ColumnBinding]:
        return {b.source_index: b for b in self.bindings if b.source_id == source_id}

    def missing_columns(self, source_id: str, headers: tuple[str, ...]) -> tuple[CommonColumn, ...]:
        matched = {b.common_name for index, b in self.source_bindings(source_id).items()
                   if index < len(headers) and headers[index] == b.source_name}
        return tuple(column for column in self.columns if column.name not in matched)

    def apply(self) -> None:
        self._controller.set_conditions(self.conditions())


def issue_location(issue: Issue, source_id: str | None = None, filename: str | None = None) -> str:
    if isinstance(issue, OutputIssue):
        return f"{issue.sheet}!{issue.coordinate}"
    parts = []
    if issue.source:
        source = issue.source
        parts.extend((source.source_id, f"データレコード {source.record}"))
        if source.physical_lines:
            first, last = source.physical_lines
            parts.append(f"物理行 {first}" if first == last else f"物理行 {first}–{last}")
    elif source_id:
        parts.append(source_id)
    if filename and parts:
        parts[0] = f"{parts[0]}（{filename}）"
    if issue.column:
        parts.append(f"列 {issue.column}")
    return " / ".join(parts) or "—"
