"""条件の作業コピーを編集するモーダル画面。"""

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from .conditions_edit import ConditionsDraft, DATE_FORMATS, issue_location
from .contracts import CommonColumn, DataType, Metric, MetricKind, Period, required_column_names
from .gui_widgets import ENCODING_LABELS, labeled_table, replace_rows

_TYPES = {DataType.TEXT: "文字列", DataType.NUMBER: "数値", DataType.DATE: "日付"}
_METRICS = {
    MetricKind.SUM: "合計", MetricKind.AVERAGE: "平均", MetricKind.ROW_COUNT: "行数",
    MetricKind.VALID_COUNT: "有効値数", MetricKind.MAX: "最大", MetricKind.MIN: "最小",
}
_PERIODS = {None: "なし", Period.YEAR: "年", Period.MONTH: "月"}
_NULLABLE = {False: "不可", True: "可"}
_HEADER_MISMATCH = "実ヘッダー不一致"
_HEADER_INDEX = "元の位置が範囲外"
_MISSING_ERROR = "欠損（エラー）"
_MISSING_ALLOWED = "欠損（許可）"


class _Form(simpledialog.Dialog):
    def __init__(self, parent, title, fields, save):
        self.fields = fields
        self.save = save
        self.variables = {}
        super().__init__(parent, title)

    def body(self, frame):
        first = None
        for row, (label, value, choices) in enumerate(self.fields):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=6, pady=4)
            var = tk.StringVar(master=self, value=value)
            self.variables[label] = var
            if choices is None:
                field = ttk.Entry(frame, textvariable=var, width=30)
            else:
                field = ttk.Combobox(frame, textvariable=var, values=choices, state="readonly", width=28)
            field.grid(row=row, column=1, sticky="ew", padx=6, pady=4)
            if first is None:
                first = field
        return first

    def buttonbox(self):
        frame = ttk.Frame(self, padding=6)
        ttk.Button(frame, text="反映", command=self.ok).pack(side="left", padx=4)
        ttk.Button(frame, text="取消", command=self.cancel).pack(side="left", padx=4)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)
        frame.pack()

    def validate(self):
        try:
            self.save(*(var.get() for var in self.variables.values()))
        except ValueError as error:
            messagebox.showerror("設定エラー", str(error), parent=self)
            return False
        self.result = True
        return True

    def cancel(self, event=None):
        super().cancel(event)
        self.parent.grab_set()


def _choice(labels, label):
    return next(value for value, text in labels.items() if text == label)


def _selected(table):
    selection = table.selection()
    return table.index(selection[0]) if selection else None


def _buttons(parent, *actions):
    bar = ttk.Frame(parent)
    bar.pack(fill="x", pady=(0, 6))
    for label, action in actions:
        ttk.Button(bar, text=label, command=action).pack(side="left", padx=(0, 6))


class ConditionsEditor(tk.Toplevel):
    def __init__(self, parent, draft: ConditionsDraft, inputs, source_id, select_preview, done, *, notice: str = ""):
        super().__init__(parent)
        self.draft = draft
        self.inputs = inputs
        self.select_preview = select_preview
        self.done = done
        self._preview = None
        self._mapping_indices = ()
        self._selected_source = next((i for i, s in enumerate(inputs) if s.source_id == source_id), 0)
        self.title("列対応・集計条件の編集")
        self.transient(parent)
        self.geometry("860x600")
        self.minsize(600, 450)
        self.protocol("WM_DELETE_WINDOW", self.close)
        frame = ttk.Frame(self, padding=10)
        frame.pack(fill="both", expand=True)
        if notice:
            ttk.Label(frame, text=notice, wraplength=620).pack(anchor="w")
        notebook = ttk.Notebook(frame)
        notebook.pack(fill="both", expand=True)
        columns, mapping, aggregation = (ttk.Frame(notebook, padding=8) for _ in range(3))
        for panel, title in ((columns, "共通列と型"), (mapping, "ファイル別の列対応"), (aggregation, "集計条件")):
            notebook.add(panel, text=title)

        _buttons(columns, ("追加", lambda: self._column(None)),
                 ("選択列を編集", lambda: self._edit_selected(self.column_table, self._column)),
                 ("選択列を削除", self._delete_column))
        self.column_table = labeled_table(columns, (("共通列", 300), ("型", 100), ("空欄", 80)),
                                          selectmode="browse")

        self.files = ttk.Combobox(mapping, state="readonly",
                                  values=tuple(f"{s.source_id} ｜ {s.path}" for s in inputs))
        self.files.pack(fill="x", pady=(0, 4))
        if inputs:
            self.files.current(self._selected_source)
        self.files.bind("<<ComboboxSelected>>", self._switch_file)
        self.file_status = tk.StringVar(master=self)
        ttk.Label(mapping, textvariable=self.file_status).pack(anchor="w")
        _buttons(mapping, ("選択行の対応・日付形式を編集", self._binding), ("選択行の対応を解除", self._clear_binding))
        self.mapping_table = labeled_table(mapping, (
            ("元の位置", 68), ("実ヘッダー", 220), ("共通列", 170), ("日付形式", 110), ("状態", 135),
        ), selectmode="browse")

        groups = ttk.LabelFrame(aggregation, text="グループ列（上から出力順）", padding=5)
        groups.pack(fill="both", expand=True)
        _buttons(groups, ("追加", lambda: self._group(None)),
                 ("選択列を編集", lambda: self._edit_selected(self.group_table, self._group)),
                 ("選択列を削除", lambda: self._delete(self.group_table, self.draft.groups)))
        self.group_table = labeled_table(groups, (("共通列", 320),), height=3, selectmode="browse")
        metrics = ttk.LabelFrame(aggregation, text="指標（上から出力順）", padding=5)
        metrics.pack(fill="both", expand=True, pady=4)
        _buttons(metrics, ("追加", lambda: self._metric(None)),
                 ("選択指標を編集", lambda: self._edit_selected(self.metric_table, self._metric)),
                 ("選択指標を削除", lambda: self._delete(self.metric_table, self.draft.metrics)))
        self.metric_table = labeled_table(metrics, (("指標", 100), ("対象列", 180), ("出力列名", 230)),
                                          height=4, selectmode="browse")
        self.aggregation_status = tk.StringVar(master=self)
        ttk.Label(aggregation, textvariable=self.aggregation_status).pack(anchor="w")
        _buttons(aggregation, ("期間・平均の設定", self._aggregation))

        footer = ttk.Frame(frame)
        footer.pack(fill="x", pady=(8, 0))
        ttk.Button(footer, text="条件を反映", command=self._apply).pack(side="left")
        ttk.Button(footer, text="編集を破棄", command=self.close).pack(side="right")
        self._refresh()
        self._switch_file()
        self.grab_set()

    @property
    def source_id(self):
        return self.inputs[self._selected_source].source_id if self.inputs else None

    def _switch_file(self, _event=None):
        selected = self.files.current()
        if selected != self._selected_source:
            self._selected_source = selected
            self._preview = None
            self._refresh_mapping()
        self.select_preview(self.source_id)

    def show_preview(self, event):
        if event is not self._preview:
            self._preview = event
            self._refresh_mapping()

    def _refresh(self):
        replace_rows(self.column_table, ((c.name, _TYPES[c.dtype], _NULLABLE[c.nullable])
                                         for c in self.draft.columns))
        replace_rows(self.group_table, ((group,) for group in self.draft.groups))
        replace_rows(self.metric_table, ((_METRICS[m.kind], m.column or "", m.output_name)
                                         for m in self.draft.metrics))
        period = _PERIODS[self.draft.period]
        if self.draft.period_column:
            period += f"（{self.draft.period_column}）"
        self.aggregation_status.set(
            f"期間 {period} ｜ 平均 小数 {self.draft.average_places} 桁・四捨五入（ROUND_HALF_UP）"
        )
        self._refresh_mapping()

    def _refresh_mapping(self):
        event = self._preview
        preview = event.preview if event and event.request.snapshot.source_id == self.source_id else None
        rows = []
        indices = []
        if preview:
            self.file_status.set(f"採用文字コード {ENCODING_LABELS[preview.encoding]}")
            bindings = self.draft.source_bindings(self.source_id)
            for index, header in enumerate(preview.actual_headers):
                b = bindings.get(index)
                status = "未対応（取込外）" if b is None else "対応"
                if b is not None and b.source_name != header:
                    status = _HEADER_MISMATCH
                rows.append((index + 1, header, b.common_name if b else "",
                             (b.date_format or "") if b else "", status))
                indices.append(index)
            for index, b in sorted(bindings.items()):
                if index >= len(preview.actual_headers):
                    rows.append((index + 1, "", b.common_name, b.date_format or "", _HEADER_INDEX))
                    indices.append(index)
            required = required_column_names(self.draft.columns, self.draft.groups,
                                             self.draft.metrics, self.draft.period_column)
            for column in self.draft.missing_columns(self.source_id, preview.actual_headers):
                status = _MISSING_ERROR if column.name in required else _MISSING_ALLOWED
                rows.append(("", "", column.name, "", status))
                indices.append(None)
        elif event and event.request.snapshot.source_id == self.source_id and event.diagnostics.errors:
            issue = event.diagnostics.errors[0]
            location = issue_location(issue, self.source_id, event.request.snapshot.path.name)
            self.file_status.set(f"{location} ｜ {issue.message}")
        else:
            self.file_status.set("固定スナップショットからヘッダーを準備中" if self.inputs else "入力 CSV がありません。")
        replace_rows(self.mapping_table, rows)
        self._mapping_indices = tuple(indices)

    def _form(self, title, fields, save):
        dialog = _Form(self, title, fields, save)
        if dialog.result:
            self._refresh()

    def _edit_selected(self, table, edit):
        index = _selected(table)
        if index is not None:
            edit(index)

    def _delete(self, table, items):
        index = _selected(table)
        if index is not None:
            del items[index]
            self._refresh()

    def _column(self, index):
        old = self.draft.columns[index] if index is not None else None
        self._form("共通列と型", (
            ("共通列名", old.name if old else "", None),
            ("型", _TYPES[old.dtype] if old else _TYPES[DataType.TEXT], tuple(_TYPES.values())),
            ("空欄", _NULLABLE[old.nullable] if old else _NULLABLE[False], tuple(_NULLABLE.values())),
        ), lambda name, dtype, nullable: self.draft.set_column(
            CommonColumn(name, _choice(_TYPES, dtype), _choice(_NULLABLE, nullable)),
            old.name if old else None,
        ))

    def _delete_column(self):
        index = _selected(self.column_table)
        if index is None:
            return
        column = self.draft.columns[index]
        if messagebox.askyesno("共通列の削除", f"「{column.name}」と、この列を使う対応・条件を削除しますか？", parent=self):
            self.draft.remove_column(column.name)
            self._refresh()

    def _binding(self):
        row = _selected(self.mapping_table)
        if row is None or not self.draft.columns:
            return
        index = self._mapping_indices[row]
        headers = self._preview.preview.actual_headers
        if index is None or index >= len(headers):
            return
        old = self.draft.source_bindings(self.source_id).get(index)
        columns = {c.name: c for c in self.draft.columns}

        def save(target, date_format):
            if not target:
                raise ValueError("対応先の共通列を選んでください")
            if columns[target].dtype is DataType.DATE and not date_format:
                raise ValueError("日付列の形式を選んでください")
            if columns[target].dtype is not DataType.DATE and date_format:
                raise ValueError("日付形式を指定できるのは日付列です")
            self.draft.set_binding(self.source_id, headers, index, target, date_format or None)

        self._form("元の列と共通列の対応", (
            ("共通列", old.common_name if old else "", tuple(columns)),
            ("日付形式（日付列のみ）", (old.date_format or "") if old else "", ("", *DATE_FORMATS)),
        ), save)

    def _clear_binding(self):
        row = _selected(self.mapping_table)
        if row is not None and self._mapping_indices[row] is not None:
            self.draft.clear_binding(self.source_id, self._mapping_indices[row])
            self._refresh_mapping()

    def _group(self, index):
        groups = self.draft.groups
        old = groups[index] if index is not None else ""

        def save(group):
            if not group:
                raise ValueError("グループ列を選んでください")
            if group != old and group in groups:
                raise ValueError("グループ列が重複しています")
            if index is None:
                groups.append(group)
            else:
                groups[index] = group

        self._form("グループ列", (("共通列", old, tuple(c.name for c in self.draft.columns)),), save)

    def _metric(self, index):
        metrics = self.draft.metrics
        old = metrics[index] if index is not None else None

        def save(kind, column, output_name):
            metric = Metric(_choice(_METRICS, kind), output_name, column or None)
            if index is None:
                metrics.append(metric)
            else:
                metrics[index] = metric

        self._form("集計指標", (
            ("指標", _METRICS[old.kind] if old else _METRICS[MetricKind.ROW_COUNT], tuple(_METRICS.values())),
            ("対象列（行数は空欄）", (old.column or "") if old else "", ("", *(c.name for c in self.draft.columns))),
            ("出力列名", old.output_name if old else "", None),
        ), save)

    def _aggregation(self):
        def save(period, column, places):
            selected_period = _choice(_PERIODS, period)
            if bool(selected_period) != bool(column):
                raise ValueError("期間の粒度と日付列は同時に指定してください")
            self.draft.period = selected_period
            self.draft.period_column = column or None
            self.draft.average_places = int(places)

        self._form("期間・平均の設定", (
            ("期間", _PERIODS[self.draft.period], tuple(_PERIODS.values())),
            ("日付列", self.draft.period_column or "",
             ("", *(c.name for c in self.draft.columns if c.dtype is DataType.DATE))),
            ("平均の小数桁（ROUND_HALF_UP）", str(self.draft.average_places), tuple(map(str, range(7)))),
        ), save)

    def _apply(self):
        try:
            self.draft.apply()
        except ValueError as error:
            messagebox.showerror("条件を反映できません", str(error), parent=self)
            return
        self.close()

    def close(self):
        self.destroy()
        self.done()
