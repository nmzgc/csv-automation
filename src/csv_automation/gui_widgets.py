"""入力・条件・確認画面で共用する部品。"""

from tkinter import ttk

from .contracts import Encoding

ENCODING_LABELS = {
    Encoding.AUTO: "自動",
    Encoding.UTF8: "UTF-8",
    Encoding.UTF8_BOM: "UTF-8 BOM付き",
    Encoding.CP932: "CP932",
}


def table(parent: ttk.Frame, **options) -> ttk.Treeview:
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    table = ttk.Treeview(frame, show="headings", **options)
    vertical = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
    horizontal = ttk.Scrollbar(frame, orient="horizontal", command=table.xview)
    table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    table.grid(row=0, column=0, sticky="nsew")
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")
    return table


def labeled_table(parent, headings, **options):
    rows = table(parent, columns=tuple(f"c{i}" for i in range(len(headings))), **options)
    for key, (label, width) in zip(rows["columns"], headings, strict=True):
        rows.heading(key, text=label)
        rows.column(key, width=width, stretch=False)
    return rows


def replace_rows(table, rows):
    children = table.get_children()
    selected = table.selection()
    index = table.index(selected[0]) if selected else None
    table.delete(*children)
    for values in rows:
        table.insert("", "end", values=values)
    children = table.get_children()
    if index is not None and index < len(children):
        table.selection_set(children[index])
