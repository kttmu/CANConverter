"""ファイルの一覧。"""
import os
import tkinter as tk
from tkinter import filedialog, messagebox

from tkinterdnd2 import DND_FILES


class FileList(tk.LabelFrame):
    """ファイルのドロップと選択を受け付ける一覧。"""

    def __init__(self, parent, title, types, changed, height=4, single=False):
        super().__init__(parent, text=title, padx=5, pady=3)
        self.types, self.changed, self.single = types, changed, single
        self.box = tk.Listbox(self, selectmode=tk.EXTENDED, height=height)
        self.box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.box.drop_target_register(DND_FILES)
        self.box.dnd_bind("<<Drop>>", lambda e: self.add(self.tk.splitlist(e.data)))
        side = tk.Frame(self)
        side.pack(side=tk.RIGHT, padx=(5, 0), anchor="n")
        tk.Button(side, text="追加...", width=8, command=self._browse).pack()
        tk.Button(side, text="外す", width=8, command=self._remove).pack(pady=2)

    def _browse(self):
        pattern = " ".join("*" + t for t in self.types)
        self.add(filedialog.askopenfilenames(filetypes=[("対応ファイル", pattern)]))

    def add(self, files):
        rejected = []
        for f in files:
            if not f.lower().endswith(tuple(self.types)):
                rejected.append(os.path.basename(f))
            elif f not in self.files():
                if self.single:
                    self.box.delete(0, tk.END)
                self.box.insert(tk.END, f)
        if rejected:
            messagebox.showwarning("対応していないファイル", "\n".join(rejected)
                                   + f"\n\n対応形式: {', '.join(self.types)}")
        self.changed()

    def _remove(self):
        chosen = self.box.curselection() or range(self.box.size())
        for i in reversed(list(chosen)):
            self.box.delete(i)
        self.changed()

    def files(self):
        return list(self.box.get(0, tk.END))
