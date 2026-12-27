"""出力の設定欄。"""
import os
import tkinter as tk
from tkinter import filedialog, ttk

FORMATS = ("csv", "mat", "asc", "blf", "mf4")
TABLE_FORMATS = ("csv", "mat")
AXES = {
    "一定周期": ("periodic", "per_message", True),
    "全受信時刻(メッセージごとに別ファイル)": ("all", "per_message", True),
    "全受信時刻(1 つの表、前回値保持)": ("all", "merged", True),
    "全受信時刻(1 つの表、未受信は空欄)": ("all", "merged", False),
}
EXISTS = {"別名で保存": "rename", "上書き": "overwrite", "中止": "abort"}


class OutputPanel(tk.LabelFrame):
    def __init__(self, parent, changed):
        super().__init__(parent, text="出力", padx=5, pady=3)
        self.changed, self.folder = changed, ""
        self.columnconfigure(1, weight=1)
        self.format = self._combo(0, "形式", FORMATS)
        self.axis = self._combo(1, "時間軸", list(AXES))
        self.period = tk.StringVar(value="100")
        self.period.trace_add("write", lambda *_: self.changed())
        tk.Label(self, text="周期 [ms]").grid(row=2, column=0, sticky="w")
        self.period_entry = tk.Entry(self, textvariable=self.period, width=10)
        self.period_entry.grid(row=2, column=1, sticky="w", pady=2)
        self.exists = self._combo(3, "同名ファイル", list(EXISTS))
        tk.Label(self, text="出力先").grid(row=4, column=0, sticky="w")
        place = tk.Frame(self)
        place.grid(row=4, column=1, sticky="we", pady=2)
        self.place_text = tk.StringVar(value="入力と同じフォルダー")
        tk.Label(place, textvariable=self.place_text, anchor="w").pack(side=tk.LEFT)
        tk.Button(place, text="変更...", command=self._choose_folder).pack(side=tk.RIGHT)

    def _combo(self, row, label, values):
        tk.Label(self, text=label).grid(row=row, column=0, sticky="w")
        box = ttk.Combobox(self, values=list(values), state="readonly", width=44)
        box.current(0)
        box.grid(row=row, column=1, sticky="w", pady=2)
        box.bind("<<ComboboxSelected>>", lambda e: self.changed())
        return box

    def _choose_folder(self):
        chosen = filedialog.askdirectory(title="出力先フォルダー")
        if chosen:
            self.folder = chosen
            self.place_text.set(chosen)

    @property
    def is_table(self):
        return self.format.get() in TABLE_FORMATS

    @property
    def is_periodic(self):
        return self.is_table and AXES[self.axis.get()][0] == "periodic"

    def problem(self):
        """設定の誤りの説明。なければ空。"""
        if self.is_periodic:
            try:
                if not 1 <= float(self.period.get()) <= 10_000:
                    raise ValueError
            except ValueError:
                return "周期は 1 から 10,000 ms の数値にしてください。"
        return ""

    def refresh(self):
        """使わない設定を選べないようにする。"""
        self.axis.configure(state="readonly" if self.is_table else tk.DISABLED)
        self.period_entry.configure(state=tk.NORMAL if self.is_periodic else tk.DISABLED)

    def options(self):
        """この欄で決まる、Options の引数。"""
        axis, layout, hold = AXES[self.axis.get()]
        return {"axis": axis, "layout": layout, "hold": hold,
                "period_ms": float(self.period.get()) if self.is_periodic else 100,
                "on_exists": EXISTS[self.exists.get()]}

    def path_for(self, source):
        """入力 source に対する出力のパス。"""
        folder = self.folder or os.path.dirname(os.path.abspath(source))
        stem = os.path.splitext(os.path.basename(source))[0]
        return os.path.join(folder, f"{stem}.{self.format.get()}")
