"""メイン画面。"""
import os
import queue
import time
import tkinter as tk
from tkinter import messagebox, ttk

from tkinterdnd2 import TkinterDnD

from canconv import Options

from .assignment_dialog import AssignmentDialog
from .file_list import FileList
from .output_panel import OutputPanel
from .worker import Worker

LOG_TYPES = (".asc", ".blf", ".mf4", ".txt")


class App:
    def __init__(self, root=None):
        self.root = TkinterDnD.Tk() if root is None else root
        self.root.title("CAN Format Converter")
        self.root.geometry("760x680")
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.worker = Worker()
        self.assignment = None  # {チャンネル: [DBC のパス]}。None なら未指定
        self.progress, self.began, self.running = 0.0, 0.0, ""
        body = tk.Frame(self.root, padx=10, pady=8)
        body.pack(fill=tk.BOTH, expand=True)
        self._build_inputs(body)
        self.output = OutputPanel(body, self.refresh)
        self.output.pack(fill=tk.X, pady=4)
        self._build_run(body)
        self.refresh()
        self.poll()

    def run(self):
        self.root.mainloop()

    # ------------------------------------------------------------ 画面の部品
    def _build_inputs(self, body):
        self.inputs = FileList(body, "CAN ログ(ASC / BLF / MF4)、または分割ログのリスト(TXT)",
                               LOG_TYPES, self.refresh)
        self.inputs.pack(fill=tk.BOTH, expand=True)
        self.dbcs = FileList(body, "DBC(CSV / MAT に変換するとき)", (".dbc",), self._dbc_changed)
        self.dbcs.pack(fill=tk.BOTH, expand=True, pady=4)
        row = tk.Frame(body)
        row.pack(fill=tk.X)
        self.assign_button = tk.Button(row, text="チャンネルごとの DBC...", command=self.edit_assignment)
        self.assign_button.pack(side=tk.LEFT)
        self.assign_text = tk.StringVar()
        tk.Label(row, textvariable=self.assign_text, anchor="w").pack(side=tk.LEFT, padx=6)
        self.ids = FileList(body, "ID リスト(XLSX、任意)", (".xlsx",), self._ids_changed, 1, True)
        self.ids.pack(fill=tk.X, pady=4)
        self.use_ids = tk.BooleanVar(value=False)
        tk.Checkbutton(body, text="ID リストにある ID だけを変換する", variable=self.use_ids,
                       command=self.refresh).pack(anchor="w")

    def _build_run(self, body):
        row = tk.Frame(body)
        row.pack(fill=tk.X)
        self.start_button = tk.Button(row, text="変換", width=12, command=self.start)
        self.start_button.pack(side=tk.LEFT)
        self.cancel_button = tk.Button(row, text="中止", width=8, command=self.stop,
                                       state=tk.DISABLED)
        self.cancel_button.pack(side=tk.LEFT, padx=5)
        self.state_text = tk.StringVar()
        tk.Label(row, textvariable=self.state_text, anchor="w", justify="left").pack(side=tk.LEFT)
        self.bar = ttk.Progressbar(body, maximum=1.0)
        self.bar.pack(fill=tk.X, pady=4)
        self.log = tk.Text(body, height=8, state=tk.DISABLED, wrap="none")
        self.log.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------ 入力の状態
    def _dbc_changed(self):
        self.assignment = None
        self.refresh()

    def _ids_changed(self):
        self.use_ids.set(bool(self.ids.files()))
        self.refresh()

    def missing(self):
        """変換に足りないものの説明。そろっていれば空。"""
        if not self.inputs.files():
            return "CAN ログを追加してください。"
        if self.output.is_table and not self.dbcs.files():
            return "CSV / MAT への変換には DBC が必要です。"
        if self.use_ids.get() and not self.ids.files():
            return "ID リストを追加してください。"
        return self.output.problem()

    def refresh(self):
        """入力と設定に合わせて、ボタンと表示を更新する。"""
        busy = self.worker.busy
        self.output.refresh()
        ready = self.inputs.files() and self.dbcs.files() and not busy
        self.assign_button.configure(state=tk.NORMAL if ready else tk.DISABLED)
        if self.assignment is None:
            self.assign_text.set("未指定(ID の定義が衝突するときは、割り当てを提案します)")
        else:
            self.assign_text.set(" / ".join(
                f"CH{ch}: {', '.join(map(os.path.basename, p)) or 'なし'}"
                for ch, p in sorted(self.assignment.items())))
        if not busy:
            problem = self.missing()
            self.start_button.configure(state=tk.DISABLED if problem else tk.NORMAL)
            self.state_text.set(problem or "変換できます。")

    # ------------------------------------------------------------ 操作
    def edit_assignment(self):
        self._begin("ログを調べています...")
        self.worker.suggest(self.inputs.files()[0], Options(dbc_files=self.dbcs.files()))

    def start(self):
        if self.worker.busy or self.missing():
            return
        options = Options(
            dbc_files=self.dbcs.files(), assignment=self.assignment,
            id_list=self.ids.files()[0] if self.use_ids.get() else None, **self.output.options())
        self._begin("準備しています...")
        self.worker.convert([(f, self.output.path_for(f)) for f in self.inputs.files()], options)

    def _begin(self, text):
        self.start_button.configure(state=tk.DISABLED)
        self.assign_button.configure(state=tk.DISABLED)
        self.cancel_button.configure(state=tk.NORMAL)
        self.bar["value"] = 0
        self.progress, self.began, self.running = 0.0, time.monotonic(), text

    def stop(self):
        if self.worker.busy:
            self.worker.cancel()
            self.running = "中止しています..."
            self.cancel_button.configure(state=tk.DISABLED)

    def quit(self):
        if self.worker.busy:
            if not messagebox.askyesno("終了", "変換を中止して終了しますか?"):
                return
            self.worker.cancel()
        self._quit_when_idle()

    def _quit_when_idle(self):
        """作業ファイルの片づけを待ってから終了する。"""
        if self.worker.busy:
            self.root.after(200, self._quit_when_idle)
        else:
            self.root.destroy()

    # ------------------------------------------------------------ 変換スレッドからの連絡
    def poll(self):
        """届いた連絡を、種類ごとに on_種類 で処理する。"""
        try:
            for _ in range(200):
                kind, *values = self.worker.events.get_nowait()
                getattr(self, "on_" + kind)(*values)
        except queue.Empty:
            pass
        if self.worker.busy:
            self._show_progress()
        self.timer = self.root.after(200, self.poll)

    def _show_progress(self):
        spent, text = time.monotonic() - self.began, f"{self.running} {self.progress:.0%}"
        if self.progress > 0.02 and spent > 2:
            left = int(spent / self.progress - spent)
            text += f" 残り約 {left // 60} 分 {left % 60:02d} 秒"
        self.state_text.set(text)
        self.bar["value"] = self.progress

    def on_file(self, text):
        if not self.worker.cancelled:
            self.running = text

    def on_progress(self, value):
        self.progress = value

    def on_text(self, text):
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def on_error(self, text):
        messagebox.showerror("エラー", text)

    def on_assignment(self, found):
        def accepted(chosen):
            self.assignment = chosen
            self.refresh()
        AssignmentDialog(self.root, found, self.dbcs.files(), self.assignment, accepted)

    def on_idle(self):
        self.worker.release()
        self.bar["value"] = 0
        self.cancel_button.configure(state=tk.DISABLED)
        self.refresh()

    def on_space(self, answer, need, free):
        answer(messagebox.askyesno(
            "空き容量の不足", f"出力の目安は {need / 1e9:.1f} GB ですが、空き容量は {free / 1e9:.1f} GB です。\n"
                              "このまま変換しますか?", icon="warning"))

    def on_conflict(self, answer, proposal):
        lines = [f"CH{ch}: {d.name}(ID の一致率 {rate:.0%})"
                 for ch, (d, rate, _) in sorted(proposal.items())]
        answer(messagebox.askyesno(
            "DBC の割り当て", "同じ ID の定義が DBC によって異なります。\n"
                              "ログの ID と最も一致する、次の割り当てで変換しますか?\n\n"
                              + "\n".join(lines)))

    def on_finished(self, done, cancelled):
        text = "、".join(f"{k} {n} 件" for k, n in done.items())
        if cancelled:
            messagebox.showinfo("中止しました", f"変換を中止しました。\n{text}")
        elif done["失敗"]:
            messagebox.showerror("失敗があります", f"{text}\n\n原因と対処は、画面下の欄を確認してください。")
        elif done["警告あり"]:
            messagebox.showwarning("警告があります", f"{text}\n\n内容は、画面下の欄を確認してください。")
        else:
            messagebox.showinfo("完了", text)
