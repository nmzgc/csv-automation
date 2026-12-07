"""Tkの所有スレッドで入力操作とワーカー通知を画面に反映する。"""

from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import __version__
from .app_data import instance_lock
from .contracts import InputSnapshot, Issue
from .conditions_edit import ConditionsDraft
from .diagnostics import DiagnosticsSession, Result, Stage
from .gui_conditions import (
    ConditionsEditor, _HEADER_INDEX, _HEADER_MISMATCH, _MISSING_ALLOWED, _MISSING_ERROR, _NULLABLE, _TYPES,
)
from .gui_widgets import ENCODING_LABELS, labeled_table, replace_rows, table
from .input_delivery import InputDelivery, PREVIEW_ROWS
from .preview_text import PREVIEW_CELL_CHARS, display_cell
from .reading import AcquisitionStage
from .run_display import diagnostic_row, result_preview, run_failure_status, save_status
from .save_delivery import SaveStage
from .save_recovery import recover_startup
from .saving import SaveTemporaryExists
from .state import Controller, State, TransitionError, View
from .validation import ValidationNotice
from .validation_pipeline import ValidationStage

_STAGE_LABELS = {
    AcquisitionStage.RESOLVING: "選択したファイルのパスを確認中",
    AcquisitionStage.CHECKING: "ファイルの種類と容量を確認中",
    AcquisitionStage.READING: "ファイルを読み取り中",
    AcquisitionStage.VERIFYING: "取得したファイルの変更有無を確認中",
}
_VALIDATION_LABELS = {
    ValidationStage.AGGREGATING: "型検証・集計中",
    ValidationStage.CHECKING_OUTPUT: "出力を検証中",
}


class Application:
    def __init__(
        self, root: tk.Tk, controller: Controller | None = None, *,
        diagnostics: DiagnosticsSession | None = None,
    ) -> None:
        self._require_main_thread()
        self.root = root
        self.controller = controller or Controller()
        self.delivery = InputDelivery(self.controller, diagnostics=diagnostics)
        self._destroyed = False
        self._dialog_open = False
        self._poll_id: str | None = None
        self._shown_inputs = None
        self._shown_preview = None
        self._action_error = ""
        self._editor: ConditionsEditor | None = None
        self._shown_review = None
        self._shown_review_full = None
        self._shown_diagnostics = None
        self._shown_result = None

        root.title(f"汎用CSV集計ツール {__version__}")
        frame = ttk.Frame(root, padding=16)
        frame.pack(fill="both", expand=True)

        self.notebook = ttk.Notebook(frame)
        input_panel = ttk.Frame(self.notebook, padding=6)
        self.review_panel = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(input_panel, text="入力とプレビュー")
        self.notebook.add(self.review_panel, text="列対応の確認・診断")

        inputs = ttk.LabelFrame(input_panel, text="入力 CSV", padding=8)
        inputs.pack(fill="x")
        actions = ttk.Frame(inputs)
        actions.pack(fill="x", pady=(0, 6))
        self.add_button = ttk.Button(actions, text="CSVを追加", command=self._add)
        self.remove_button = ttk.Button(actions, text="選択を解除", command=self._remove)
        self.reload_button = ttk.Button(actions, text="選択を再読込", command=self._reload)
        for button in (self.add_button, self.remove_button, self.reload_button):
            button.pack(side="left", padx=(0, 6))
        settings_actions = ttk.Frame(inputs)
        settings_actions.pack(fill="x", pady=(0, 6))
        self.settings_load_button = ttk.Button(
            settings_actions, text="設定JSONを読み込む", command=self._load_settings,
        )
        self.settings_apply_button = ttk.Button(
            settings_actions, text="CSVを割り当てて設定を再適用", command=self._apply_settings,
        )
        self.settings_save_button = ttk.Button(
            settings_actions, text="設定JSONを保存", command=self._save_settings,
        )
        for button in (self.settings_load_button, self.settings_apply_button, self.settings_save_button):
            button.pack(side="left", padx=(0, 6))
        self.input_table = table(
            inputs, columns=("path", "encoding", "rows", "status"), height=5, selectmode="extended",
        )
        self.input_table.heading("path", text="ファイル")
        self.input_table.heading("encoding", text="文字コード指定")
        self.input_table.heading("rows", text="データ行数")
        self.input_table.heading("status", text="プレビュー")
        self.input_table.column("path", width=490)
        self.input_table.column("encoding", width=125, stretch=False)
        self.input_table.column("rows", width=100, stretch=False, anchor="e")
        self.input_table.column("status", width=100, stretch=False)
        self.input_table.bind("<<TreeviewSelect>>", self._selection_changed)
        ttk.Label(inputs, text="原本の変更は取得済みの入力に反映されません。最新の内容を使うには再読込してください。").pack(anchor="w", pady=(5, 0))

        preview = ttk.LabelFrame(input_panel, text="プレビュー", padding=8)
        preview.pack(fill="both", expand=True, pady=8)
        controls = ttk.Frame(preview)
        controls.pack(fill="x")
        ttk.Label(controls, text="文字コード指定").pack(side="left")
        self.encoding = ttk.Combobox(controls, values=tuple(ENCODING_LABELS.values()), width=16)
        self.encoding.pack(side="left", padx=8)
        self.encoding.bind("<<ComboboxSelected>>", self._set_encoding)
        ttk.Label(preview, text=f"先頭{PREVIEW_ROWS}データ行まで表示。"
                  f"{PREVIEW_CELL_CHARS}文字を超える項目は省略表示します。").pack(anchor="w", pady=(5, 0))
        self.preview_status = tk.StringVar(master=root)
        ttk.Label(preview, textvariable=self.preview_status, wraplength=620).pack(anchor="w", pady=4)
        self.preview_table = table(preview, height=8)

        review = ttk.LabelFrame(self.review_panel, text="ファイル別の照合結果", padding=6)
        review.pack(fill="both", expand=True)
        ttk.Label(review, text=f"サンプルは各ファイルの先頭1データ行（各項目{PREVIEW_CELL_CHARS}文字まで）").pack(anchor="w")
        self.review_summary = tk.StringVar(master=root)
        ttk.Label(review, textvariable=self.review_summary).pack(anchor="w")
        self.review_files = ttk.Combobox(review, state="disabled")
        self.review_files.pack(fill="x", pady=(4, 0))
        self.review_files.bind("<<ComboboxSelected>>", lambda _event: self._show_review_file())
        self.review_status = tk.StringVar(master=root)
        ttk.Label(review, textvariable=self.review_status).pack(anchor="w")
        self.review_table = labeled_table(review, (
            ("元の位置", 65), ("実ヘッダー", 140), ("共通列", 120), ("型", 65), ("空欄", 55),
            ("日付形式", 100), ("状態", 120), ("サンプル値", 150),
        ), height=8)
        diagnostics = ttk.LabelFrame(self.review_panel, text="診断", padding=6)
        diagnostics.pack(fill="both", expand=True, pady=(6, 0))
        self.diagnostics_save_button = ttk.Button(
            diagnostics, text="診断レポートを保存", command=self._save_diagnostics,
        )
        self.diagnostics_save_button.pack(anchor="w")
        self.diagnostics_status = tk.StringVar(master=root)
        ttk.Label(diagnostics, textvariable=self.diagnostics_status).pack(anchor="w")
        self.diagnostics_table = labeled_table(diagnostics, (
            ("場所", 220), ("理由", 460), ("対処", 460),
        ), height=4)

        self.result_panel = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(self.result_panel, text="集計結果")
        self.result_summary = tk.StringVar(master=root, value="集計結果はありません。")
        ttk.Label(self.result_panel, textvariable=self.result_summary).pack(anchor="w", pady=(0, 4))
        self.result_table = table(self.result_panel, height=10)
        metrics = ttk.LabelFrame(self.result_panel, text="指標別件数", padding=6)
        metrics.pack(fill="both", expand=True, pady=(6, 0))
        self.metrics_table = labeled_table(metrics, (
            ("指標", 250), ("有効件数", 100), ("欠損件数", 100),
        ), height=5)

        footer = ttk.Frame(frame)
        footer.pack(side="bottom", fill="x")
        self.notebook.pack(fill="both", expand=True)
        self.status = tk.StringVar(master=root)
        ttk.Label(footer, textvariable=self.status, wraplength=620).pack(anchor="w")
        self.notice = tk.StringVar(master=root)
        ttk.Label(footer, textvariable=self.notice, wraplength=620).pack(anchor="w")
        self.save_availability = tk.StringVar(master=root)
        ttk.Label(footer, textvariable=self.save_availability, wraplength=620).pack(anchor="w")
        self.save_progress = ttk.Progressbar(footer, mode="indeterminate")
        buttons = ttk.Frame(footer)
        buttons.pack(fill="x", pady=(8, 0))
        self.cancel_button = ttk.Button(buttons, text="処理を取消", command=self._cancel)
        self.cancel_button.pack(side="left")
        self.edit_button = ttk.Button(buttons, text="列対応・条件を編集", command=self._edit_conditions)
        self.prepare_button = ttk.Button(buttons, text="確認を準備", command=self._prepare_confirmation)
        self.confirm_button = ttk.Button(buttons, text="この列対応を確認", command=self._confirm_mapping)
        self.run_button = ttk.Button(buttons, text="検証・集計を実行", command=self._run_validation)
        for button in (self.edit_button, self.prepare_button, self.confirm_button, self.run_button):
            button.pack(side="left", padx=(6, 0))
        self.save_button = ttk.Button(self.result_panel, text="Excelを保存", command=self._save)
        self.save_button.pack(anchor="w", pady=(6, 0))
        self.numeric_text_status = tk.StringVar(master=root)
        ttk.Label(self.result_panel, textvariable=self.numeric_text_status, wraplength=620).pack(anchor="w")
        self.close_button = ttk.Button(buttons, text="終了", command=self.close)
        self.close_button.pack(side="right")
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()
        root.update_idletasks()
        min_width = max(800, buttons.winfo_reqwidth() + 32)
        # フレームの要求高さにはフッター、最も高いタブ、周囲の余白が含まれる。
        min_height = max(600, frame.winfo_reqheight())
        root.minsize(min_width, min_height)
        root.geometry(f"{max(1024, min_width)}x{max(720, min_height)}")
        self._poll_id = root.after(30, self._poll)

    @staticmethod
    def _require_main_thread() -> None:
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("Tkの操作はメインスレッドに限定します")

    def _act(self, action: Callable[[], None]) -> None:
        self._action_error = ""
        try:
            action()
        except (ValueError, TransitionError) as error:
            self._action_error = str(error)
        self.refresh()

    def _add(self) -> None:
        if self._dialog_open:
            return
        self._dialog_open = True
        try:
            paths = filedialog.askopenfilenames(
                parent=self.root, title="CSVファイルを選択", filetypes=(("CSV", "*.csv"),),
            )
        finally:
            self._dialog_open = False
        if paths:
            self._act(lambda: self.delivery.add(tuple(map(Path, paths))))

    def _remove(self) -> None:
        self._act(lambda: self.controller.remove_inputs(self.input_table.selection()))

    def _reload(self) -> None:
        self._act(lambda: self.delivery.reload(self.input_table.selection()))

    def _set_encoding(self, _event: tk.Event) -> None:
        selected = self.input_table.selection()
        if len(selected) == 1:
            encoding = next(e for e, label in ENCODING_LABELS.items() if label == self.encoding.get())
            self._act(lambda: self.controller.set_encoding(selected[0], encoding))

    def _edit_conditions(self) -> None:
        def open_editor():
            notice = self.notice.get()
            draft = ConditionsDraft(self.controller)
            selected = self.input_table.selection()
            self._editor = ConditionsEditor(
                self.root, draft, self.controller.view.inputs, selected[0] if selected else None,
                self.delivery.select_preview, self._close_editor, notice=notice,
            )
        self._act(open_editor)

    def _close_editor(self) -> None:
        self._editor = None
        self.refresh()

    def _prepare_confirmation(self) -> None:
        self.notebook.select(self.review_panel)
        self._act(self.delivery.start_confirmation)

    def _confirm_mapping(self) -> None:
        self.notebook.select(self.review_panel)
        self._act(self.delivery.confirm_mapping)

    def _run_validation(self) -> None:
        self.notebook.select(self.result_panel)
        self._act(self.delivery.start_validation)

    def _save(self) -> None:
        if self._dialog_open or self._editor is not None or not self.controller.view.can_save:
            return
        self._dialog_open = True
        try:
            path = filedialog.asksaveasfilename(
                parent=self.root, title="Excelの保存先を選択", defaultextension=".xlsx",
                filetypes=(("Excel", "*.xlsx"),), confirmoverwrite=False,
            )
        finally:
            self._dialog_open = False
        if path:
            self._act(lambda: self.delivery.start_save(Path(path)))

    def _settings_dialog_allowed(self) -> bool:
        view = self.controller.view
        return (not self._dialog_open and self._editor is None and not view.close_requested
                and view.state not in (State.ACQUIRING, State.RUNNING, State.SAVING))

    def _load_settings(self) -> None:
        if not self._settings_dialog_allowed():
            return
        self._dialog_open = True
        try:
            path = filedialog.askopenfilename(
                parent=self.root, title="設定JSONを選択", filetypes=(("設定JSON", "*.json"),),
            )
        finally:
            self._dialog_open = False
        if path:
            self._act(lambda: self.delivery.start_settings_load(Path(path)))

    def _apply_settings(self) -> None:
        settings = self.delivery.loaded_settings
        if not self._settings_dialog_allowed() or settings is None:
            return
        paths = []
        self._dialog_open = True
        try:
            for index, source in enumerate(settings.sources, 1):
                label = display_cell(source.source_id)
                path = filedialog.askopenfilename(
                    parent=self.root, title=f"CSVの割り当て ({index}/{len(settings.sources)})  {label}",
                    filetypes=(("CSV", "*.csv"),),
                )
                if not path:
                    return
                paths.append(Path(path))
        finally:
            self._dialog_open = False
        self._act(lambda: self.delivery.start_settings_apply(tuple(paths)))

    def _save_settings(self) -> None:
        if not self._settings_dialog_allowed() or self.controller.mapping_confirmation is None:
            return
        self._dialog_open = True
        try:
            path = filedialog.asksaveasfilename(
                parent=self.root, title="設定JSONの保存先を選択", defaultextension=".json",
                filetypes=(("設定JSON", "*.json"),), confirmoverwrite=False,
            )
        finally:
            self._dialog_open = False
        if path:
            self._act(lambda: self.delivery.start_settings_save(Path(path)))

    def _save_diagnostics(self) -> None:
        if not self._settings_dialog_allowed():
            return
        self._dialog_open = True
        try:
            path = filedialog.asksaveasfilename(
                parent=self.root, title="診断レポートの保存先を選択", defaultextension=".json",
                filetypes=(("診断レポート", "*.json"),), confirmoverwrite=False,
            )
            if not path:
                return
            try:
                outcome = self.delivery.diagnostics.save_report(Path(path), self.controller.view.inputs)
            except SaveTemporaryExists:
                message = "診断レポートの一時ファイルを作成できませんでした。"
            except FileExistsError:
                message = "保存先に同名のファイルがあります。"
            except (OSError, ValueError, RuntimeError):
                message = "診断レポートを書き込めませんでした。"
            else:
                if outcome.committed:
                    message = f"診断レポートを保存しました。\n\n{path}"
                    if outcome.cleanup_warning:
                        messagebox.showwarning("診断レポート", f"{message}\n\n{outcome.cleanup_warning}",
                                               parent=self.root)
                    else:
                        messagebox.showinfo("診断レポート", message, parent=self.root)
                    return
                message = "。".join(issue.message for issue in outcome.diagnostics.errors) + "。"
                if outcome.cleanup_warning:
                    message += outcome.cleanup_warning
            messagebox.showerror("診断レポート", message + "別の名前または保存先を選んでください。",
                                 parent=self.root)
        finally:
            self._dialog_open = False

    def _selection_changed(self, _event: tk.Event) -> None:
        self.refresh()

    def _cancel(self) -> None:
        self.delivery.cancel()
        self.refresh()

    def _poll(self) -> None:
        self._poll_id = None
        changed = self.delivery.drain()
        if self.delivery.ready_to_close:
            self._destroy()
        else:
            if changed:
                errors = self.controller.view.diagnostics.errors
                if (errors and not errors[0].code.startswith("save_")
                        and self.notebook.select() == str(self.result_panel)):
                    self.notebook.select(self.review_panel)
                self.refresh()
            self._poll_id = self.root.after(30, self._poll)

    def refresh(self) -> None:
        self._require_main_thread()
        view = self.controller.view
        self._refresh_inputs(view.inputs)
        selected = self.input_table.selection()
        busy = view.state in (State.ACQUIRING, State.RUNNING, State.SAVING) or view.close_requested
        can_edit_inputs = not busy and self._editor is None
        self.diagnostics_save_button.configure(state="normal" if can_edit_inputs else "disabled")
        self.add_button.configure(state="normal" if can_edit_inputs else "disabled")
        for button in (self.remove_button, self.reload_button):
            button.configure(state="normal" if selected and can_edit_inputs else "disabled")
        self.encoding.configure(state="readonly" if len(selected) == 1 and can_edit_inputs else "disabled")
        cancellable = (view.state is State.ACQUIRING or self.delivery.preparing_confirmation
                       or self.delivery.validation_stage is not None
                       or self.delivery.save_stage is SaveStage.PREPARING
                       or bool(self.delivery.settings_status and not view.committing))
        self.cancel_button.configure(
            state="normal" if cancellable and not view.cancel_requested and not view.close_requested else "disabled",
        )
        self.edit_button.configure(state="normal" if not busy and self._editor is None else "disabled")
        self.prepare_button.configure(
            state="normal" if not busy and self._editor is None and view.inputs and view.conditions else "disabled",
        )
        self.confirm_button.configure(
            state="normal" if can_edit_inputs and self.delivery.can_confirm_mapping else "disabled",
        )
        confirmed = self.controller.mapping_confirmation
        self.settings_load_button.configure(state="normal" if can_edit_inputs else "disabled")
        self.settings_apply_button.configure(
            state="normal" if can_edit_inputs and self.delivery.loaded_settings else "disabled",
        )
        self.settings_save_button.configure(
            state="normal" if can_edit_inputs and confirmed is not None else "disabled",
        )
        self.run_button.configure(state="normal" if can_edit_inputs and confirmed is not None else "disabled")
        self.save_button.configure(state="normal" if view.can_save and can_edit_inputs else "disabled")
        if self.delivery.save_stage is not None and not self.save_progress.winfo_manager():
            self.save_progress.pack(fill="x", before=self.cancel_button.master)
            self.save_progress.start()
        elif self.delivery.save_stage is None and self.save_progress.winfo_manager():
            self.save_progress.stop()
            self.save_progress.pack_forget()
        self.close_button.configure(state="disabled" if view.close_requested else "normal")

        source_id = selected[0] if len(selected) == 1 else None
        snapshot = next((s for s in view.inputs if s.source_id == source_id), None)
        self.encoding.set(ENCODING_LABELS[snapshot.encoding] if snapshot else "")
        if self._editor is not None:
            self._editor.show_preview(self.delivery.preview)
        else:
            self.delivery.select_preview(source_id if not busy else None)
            self._refresh_preview(snapshot is not None, busy)
        review = self.controller.confirmation_preview or confirmed
        self._refresh_review(review)
        self._refresh_diagnostics(view.diagnostics, review)
        self._refresh_result(view)
        failure_status = run_failure_status(view, include_notice=False)

        status = [f"{view.state.value} ｜ 入力 {len(view.inputs)} 件"]
        if view.close_requested:
            status.append("保存の確定を待って終了します。" if view.committing
                          else "処理の停止を待って終了します。")
        elif view.cancel_requested:
            status.append("取消を受け付けました。処理の停止を待っています。")
        elif self.delivery.settings_status:
            status.append(self.delivery.settings_status)
        elif self.delivery.preparing_confirmation:
            status.append("列対応の確認を準備中")
        elif self.delivery.validation_stage is not None:
            status.append(_VALIDATION_LABELS[self.delivery.validation_stage])
        elif self.delivery.save_stage is not None:
            status.append(self.delivery.save_stage.value)
        elif confirmed is not None:
            status.append("列対応を確認済み")
        elif review is not None:
            status.append("照合エラーを修正してください。" if not self.delivery.can_confirm_mapping
                          else "照合結果を確認し、「この列対応を確認」を押してください。")
        elif self.delivery.stage is not None:
            status.append(_STAGE_LABELS[self.delivery.stage])
        notice = (self.delivery.acquisition_message if not confirmed else "") or view.notice
        if view.diagnostics.errors:
            issue = view.diagnostics.errors[0]
            if issue.code.startswith("save_"):
                notice = "\n".join(filter(None, (notice, issue.message, issue.remedy)))
            elif not failure_status and not confirmed:
                notice = "\n".join(filter(None, (notice, issue.message)))
        self.notice.set("\n".join(filter(None, (self.delivery.settings_message, notice))))
        if self._action_error:
            status.append(self._action_error)
        reason = failure_status
        if not reason and view.notice == ValidationNotice.OUTPUT_NOT_PERFORMED.value:
            reason = view.notice
        if not reason and not view.can_save and confirmed and view.diagnostics.errors:
            reason = diagnostic_row(view.diagnostics.errors[0])[1]
        if busy:
            reason = "処理中"
        self.save_availability.set(save_status(view, reason))
        numeric_text = self.delivery.numeric_text_notices
        if numeric_text:
            details = " ｜ ".join(
                f"{item.sheet}・{item.column} {item.count} セル（{item.reason.label}）"
                for item in numeric_text
            )
            self.numeric_text_status.set("Excelの数値計算対象外となる文字列セルがあります。 " + details)
        else:
            self.numeric_text_status.set("")
        self.status.set("\n".join(status))

    def _refresh_result(self, view: View) -> None:
        if view.result is self._shown_result:
            return
        self._shown_result = view.result
        preview = result_preview(view)
        self.result_summary.set(preview.summary if preview else "集計結果はありません。")
        headers = preview.headers if preview else ()
        columns = tuple(f"c{i}" for i in range(len(headers)))
        self.result_table.configure(columns=columns)
        for column, header in zip(columns, headers, strict=True):
            self.result_table.heading(column, text=header)
            self.result_table.column(column, width=145, stretch=False)
        replace_rows(self.result_table, preview.rows if preview else ())
        replace_rows(self.metrics_table, preview.metrics if preview else ())

    def _refresh_review(self, preview) -> None:
        if preview is self._shown_review_full:
            return
        selected = self.review_files.current()
        self._shown_review_full = preview
        files = preview.files if preview else ()
        self.review_summary.set(
            f"入力 {len(files)} ファイル ｜ 総データ行数 {sum(file.record_count for file in files)} 件\n"
            "重複行は検出・削除せず、すべての行を集計します。" if files else ""
        )
        self.review_files.configure(
            values=tuple(f"{file.snapshot.source_id} ｜ {file.snapshot.path}" for file in files),
            state="readonly" if files else "disabled",
        )
        if files:
            self.review_files.current(min(max(selected, 0), len(files) - 1))
        else:
            self.review_files.set("")
        self._show_review_file()

    def _show_review_file(self) -> None:
        preview = self._shown_review_full
        selected = self.review_files.current()
        file = preview.files[selected] if preview and selected >= 0 else None
        if file is self._shown_review:
            return
        self._shown_review = file
        rows = []
        if file:
            self.review_status.set(
                f"採用文字コード {ENCODING_LABELS[file.encoding]} ｜ {file.record_count} データ行"
            )
            columns = {c.name: c for c in preview.request.conditions.columns}
            bindings = {b.source_index: b for b in preview.request.conditions.bindings
                        if b.source_id == file.snapshot.source_id}
            for index, header in enumerate(file.mapping.headers):
                binding = bindings.get(index)
                status = "未対応（取込外）"
                if binding:
                    status = "対応" if binding.source_name == header else _HEADER_MISMATCH
                sample = file.sample[index] if file.sample else ""
                column = columns[binding.common_name] if binding else None
                rows.append((index + 1, header, column.name if column else "",
                             _TYPES[column.dtype] if column else "", _NULLABLE[column.nullable] if column else "",
                             (binding.date_format or "") if binding else "", status, sample))
            for index, binding in sorted(bindings.items()):
                if index >= len(file.mapping.headers):
                    column = columns[binding.common_name]
                    rows.append((index + 1, "", column.name, _TYPES[column.dtype], _NULLABLE[column.nullable],
                                 binding.date_format or "", _HEADER_INDEX, ""))
            missing_errors = {issue.column for issue in file.mapping.diagnostics.errors
                              if issue.code == "missing_column"}
            rows.extend(("", "", c.name, _TYPES[c.dtype], _NULLABLE[c.nullable], "",
                         _MISSING_ERROR if c.name in missing_errors else _MISSING_ALLOWED, "")
                        for c in file.mapping.missing_columns)
        else:
            self.review_status.set("")
        replace_rows(self.review_table, rows)

    def _refresh_diagnostics(self, diagnostics, preview) -> None:
        input_preview = self.delivery.preview if self._editor is None else None
        missing = self.delivery.incomplete_mapping
        inputs = self.controller.view.inputs
        failure_source = self.delivery.confirmation_failure_source
        key = (diagnostics, preview, input_preview, missing, inputs, failure_source)
        if key == self._shown_diagnostics:
            return
        filenames = {snapshot.source_id: snapshot.path.name for snapshot in inputs}
        sources = [(diagnostics, failure_source)]
        if preview:
            sources.extend((f.mapping.diagnostics, f.snapshot.source_id) for f in preview.files)
        if input_preview and input_preview.diagnostics != diagnostics:
            sources.append((input_preview.diagnostics, input_preview.request.snapshot.source_id))
        rows = []
        total = 0
        for errors, source_id in sources:
            total += errors.total_errors
            for issue in errors.errors[:max(0, 1000 - len(rows))]:
                location_id = issue.source.source_id if issue.source else source_id
                location, message, remedy = diagnostic_row(issue, location_id, filenames.get(location_id))
                if issue.code == "missing_column":
                    message = f"{_MISSING_ERROR} ｜ {message}"
                rows.append((location, message, remedy))
        if missing:
            total += len(missing.locations)
            remedy = "ファイル別の列対応を設定してください"
            for source_id, column in missing.locations[:max(0, 1000 - len(rows))]:
                issue = Issue("missing_column", str(missing), remedy, column=column)
                location, message, remedy = diagnostic_row(issue, source_id, filenames.get(source_id))
                rows.append((location, f"{_MISSING_ERROR} ｜ {message}", remedy))
        allowed = 0
        if preview:
            for file in preview.files:
                error_columns = {issue.column for issue in file.mapping.diagnostics.errors
                                 if issue.code == "missing_column"}
                for column in file.mapping.missing_columns:
                    if column.name in error_columns:
                        continue
                    allowed += 1
                    if len(rows) < 1000:
                        source_id = file.snapshot.source_id
                        issue = Issue("missing_allowed", f"{_MISSING_ALLOWED} ｜ 未使用かつ空欄可",
                                      "空欄として扱います", column=column.name)
                        rows.append(diagnostic_row(issue, source_id, file.snapshot.path.name))
        replace_rows(self.diagnostics_table, rows)
        self.diagnostics_status.set(f"エラー {total} 件 ｜ 許可された欠損 {allowed} 件 ｜ 表示 {len(rows)} / {total + allowed} 件")
        self._shown_diagnostics = key

    def _refresh_inputs(self, snapshots: tuple[InputSnapshot, ...]) -> None:
        if snapshots is self._shown_inputs:
            return
        selected = set(self.input_table.selection())
        previous = {s.source_id: s for s in self._shown_inputs or ()}
        counts = {
            s.source_id: self.input_table.item(s.source_id, "values")[2:]
            for s in snapshots if previous.get(s.source_id) is s
        }
        self.input_table.delete(*self.input_table.get_children())
        for snapshot in snapshots:
            self.input_table.insert("", "end", iid=snapshot.source_id, values=(
                f"{snapshot.source_id} ｜ {snapshot.path}", ENCODING_LABELS[snapshot.encoding],
                *counts.get(snapshot.source_id, ("—", "未確認")),
            ))
        remaining = tuple(s.source_id for s in snapshots if s.source_id in selected)
        if snapshots:
            self.input_table.selection_set(remaining or (snapshots[0].source_id,))
        self._shown_inputs = snapshots

    def _refresh_preview(self, selected: bool, busy: bool) -> None:
        result = self.delivery.preview
        if result is not self._shown_preview:
            self.preview_table.delete(*self.preview_table.get_children())
            preview = result.preview if result else None
            headers = preview.headers if preview else ()
            columns = tuple(f"column{i}" for i in range(len(headers)))
            self.preview_table.configure(columns=columns)
            for column, header in zip(columns, headers, strict=True):
                self.preview_table.heading(column, text=header)
                self.preview_table.column(column, width=145, stretch=False)
            if preview:
                for row in preview.rows:
                    self.preview_table.insert("", "end", values=row)
            if result is not None:
                source_id = result.request.snapshot.source_id
                self.input_table.set(source_id, "rows", preview.record_count if preview else "—")
                self.input_table.set(source_id, "status", "表示可" if preview else "読込エラー")
            self._shown_preview = result
        if result and result.preview:
            preview = result.preview
            message = (f"採用候補 {ENCODING_LABELS[preview.encoding]} ｜ "
                       f"表示 {len(preview.rows)} / {preview.record_count} データ行")
        elif result and result.diagnostics.errors:
            message = result.diagnostics.errors[0].message
        elif busy:
            message = "処理の完了を待っています。"
        elif selected:
            message = "固定スナップショットからプレビューを準備中"
        else:
            message = "プレビューする入力を1件選択してください。"
        self.preview_status.set(message)

    def close(self) -> None:
        self._require_main_thread()
        if self._destroyed or self._dialog_open or self._editor is not None:
            return
        self._dialog_open = True
        try:
            self.delivery.request_close(lambda: messagebox.askyesno(
                "終了確認",
                "保存の確定を待って終了しますか？" if self.controller.view.committing
                else "実行中の処理を中断して終了しますか？ 保存の確定が始まった場合は完了を待ちます。",
                parent=self.root,
            ))
        finally:
            self._dialog_open = False
        if self.delivery.ready_to_close:
            self._destroy()
        else:
            self.refresh()

    def _destroy(self) -> None:
        self._destroyed = True
        if self._poll_id is not None:
            self.root.after_cancel(self._poll_id)
            self._poll_id = None
        self.root.destroy()


def run(*, smoke: bool = False) -> int:
    Application._require_main_thread()
    diagnostics = DiagnosticsSession(write_log=True)
    with ExitStack() as stack:
        try:
            acquired = stack.enter_context(instance_lock())
        except (OSError, ValueError, RuntimeError):
            diagnostics.record(Stage.STARTUP, Result.LOCK)
            message = "アプリを起動できません。起動ロックを準備できないため、データフォルダーの設定と書き込み権限を確認してください。"
            try:
                messagebox.showerror("CSV Automation", message)
            except tk.TclError:
                print(message, file=sys.stderr)
            return 2
        if not acquired:
            messagebox.showinfo("CSV Automation", "既に起動しています。")
            return 0
        diagnostics.record(Stage.STARTUP, Result.SUCCEEDED)
        _run_application(smoke=smoke, diagnostics=diagnostics)
    return 0


def _run_application(*, smoke: bool, diagnostics: DiagnosticsSession) -> None:
    root = tk.Tk()
    app = Application(root, diagnostics=diagnostics)

    def recover() -> None:
        diagnostics.record(Stage.RECOVERY, Result.STARTED)
        results = recover_startup(
            lambda path: messagebox.askyesno(
                "一時ファイルの回復",
                f"前回の保存で残った一時ファイルがあります。削除しますか？\n\n{path}",
                default=messagebox.NO,
                parent=root,
            ),
            lambda message: messagebox.showwarning("一時ファイルの回復", message, parent=root),
        )
        diagnostics.record(Stage.RECOVERY, *results)

    if smoke:
        root.after(150, app.close)
    else:
        root.after_idle(recover)
    root.mainloop()
