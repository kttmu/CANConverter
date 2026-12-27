"""チャンネルごとの DBC を選ぶ画面。"""
import os
import tkinter as tk


class AssignmentDialog(tk.Toplevel):
    """found は {チャンネル: (提案する DBC, 一致率)}、current は現在の割り当てか None。

    決定すると、accepted({チャンネル: [DBC]}) を呼ぶ。
    """

    def __init__(self, parent, found, dbcs, current, accepted):
        super().__init__(parent)
        self.dbcs, self.accepted, self.boxes = dbcs, accepted, {}
        self.title("チャンネルごとの DBC")
        self.transient(parent)
        self.grab_set()
        tk.Label(self, text="ログの ID と最も一致する DBC を選んであります。\n"
                            "1 つのチャンネルに複数を割り当てるときは、Ctrl キーを押しながら選びます。",
                 justify="left").pack(anchor="w", padx=10, pady=6)
        grid = tk.Frame(self, padx=10)
        grid.pack(fill=tk.BOTH, expand=True)
        for i, (ch, (path, rate)) in enumerate(sorted(found.items())):
            frame = tk.LabelFrame(grid, text=f"CH{ch}(提案した DBC の一致率 {rate:.0%})")
            frame.grid(row=i // 2, column=i % 2, sticky="nsew", padx=4, pady=4)
            self.boxes[ch] = self._list(frame, current.get(ch, []) if current else [path])
        buttons = tk.Frame(self, pady=8)
        buttons.pack()
        tk.Button(buttons, text="決定", width=10, command=self.accept).pack(side=tk.LEFT, padx=4)
        tk.Button(buttons, text="キャンセル", width=10, command=self.destroy).pack(side=tk.LEFT)

    def _list(self, frame, selected):
        box = tk.Listbox(frame, selectmode=tk.EXTENDED, exportselection=False, width=46,
                         height=min(8, len(self.dbcs)))
        box.pack(fill=tk.BOTH, expand=True)
        for i, path in enumerate(self.dbcs):
            box.insert(tk.END, os.path.basename(path))
            if path in selected:
                box.selection_set(i)
                box.see(i)
        return box

    def accept(self):
        chosen = {ch: [self.dbcs[i] for i in box.curselection()] for ch, box in self.boxes.items()}
        self.destroy()
        self.accepted(chosen)
