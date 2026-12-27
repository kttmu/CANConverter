"""デコード結果の表を CSV / MAT に書き出す。1 列目は常に time。"""
import csv
import os
import re
from abc import ABC, abstractmethod

import numpy as np
import pandas as pd

from .errors import ConversionError


def part_names(stem, ext, rows, max_rows):
    parts = max(1, -(-rows // max_rows))
    return [f"{stem}{ext}"] if parts == 1 else [f"{stem}_part{i + 1}{ext}" for i in range(parts)]


class Table(ABC):
    """1 つの表。行数が上限を超える場合は、複数のファイル (names) に分ける。"""

    ROW_LIMIT = 2**62  # 形式としての上限。なければ十分に大きい値
    BYTES_PER_CELL = 0  # 一時ファイルを含む出力サイズの目安
    WRITE_SHARE = 0.95  # 全体の時間のうち、close を呼ぶまでが占める割合

    @abstractmethod
    def __init__(self, folder, stem, columns, rows, max_rows, check, buffer_bytes=0):
        """rows は書き込む総行数。check は書き込みの合間に呼ぶ関数で、中止なら例外を送出する。"""

    @abstractmethod
    def write(self, block):
        """1 列目が時刻の行列を追記する。"""

    @abstractmethod
    def close(self, report=None):
        """書き終える。時間がかかる場合は report(割合) で進み具合を伝える。"""

    @abstractmethod
    def abort(self):
        """ファイルを閉じ、一時ファイルを消す。書き終えた後に呼んでもよい。"""


class CsvTable(Table):
    BYTES_PER_CELL = 6
    CELLS = 200_000  # 1 回に書く量。中止と画面の応答のために小さく区切る

    def __init__(self, folder, stem, columns, rows, max_rows, check, buffer_bytes=0):
        self.folder, self.columns, self.check = folder, columns, check
        self.max_rows = max_rows
        self.names = part_names(stem, ".csv", rows, max_rows)
        self.rows, self.f = 0, None

    def write(self, block):
        step = max(1, self.CELLS // block.shape[1])
        at = 0
        while at < len(block):
            used = self.rows % self.max_rows
            if used == 0:
                self._open(self.rows // self.max_rows)
            n = min(step, len(block) - at, self.max_rows - used)
            pd.DataFrame(block[at:at + n]).to_csv(self.f, header=False, index=False,
                                                  lineterminator="\n")
            at += n
            self.rows += n
            self.check()

    def _open(self, part):
        self.abort()
        self.f = open(os.path.join(self.folder, self.names[part]), "w", encoding="utf-8-sig",
                      newline="", buffering=1 << 16)
        csv.writer(self.f, lineterminator="\n").writerow(["time", *self.columns])

    def close(self, _report=None):
        if self.f is None:
            self._open(0)
        self.abort()

    def abort(self):
        if self.f:
            self.f.close()
            self.f = None


def matlab_names(columns):
    """MATLAB の変数名に使える、重複しない名前にする。"""
    used, result = {"time", "signal_names"}, []
    for c in columns:
        base = re.sub(r"[^A-Za-z0-9_]", "_", c)
        if not base[0].isalpha():
            base = "x" + base
        name, n = base[:63], 1
        while name in used:
            n += 1
            name = f"{base[:63 - len(str(n)) - 1]}_{n}"
        used.add(name)
        result.append(name)
    return result


class MatTable(Table):
    """列ごとの一時ファイルにためてから、1 変数ずつ MAT に書く。"""

    ROW_LIMIT = (2**31 - 8) // 8  # MATLAB の MAT (v5-v7) は 1 変数 2 GB まで
    BYTES_PER_CELL = 11
    WRITE_SHARE = 0.7  # 最後の書き出しにも時間がかかる

    def __init__(self, folder, stem, columns, rows, max_rows, check, buffer_bytes=128 << 20):
        self.folder, self.columns, self.check = folder, columns, check
        self.total, self.width = rows, len(columns) + 1
        self.max_rows = max_rows
        self.names = part_names(stem, ".mat", rows, max_rows)
        self.temp = os.path.join(folder, f"{stem}.columns.tmp")
        self.f = None
        self.rows, self.pending, self.held = 0, [], 0
        self.capacity = max(1, buffer_bytes // (self.width * 8))

    def write(self, block):
        self.pending.append(np.array(block))
        self.held += len(block)
        if self.held >= self.capacity:
            self._spill()

    def _spill(self):
        if not self.pending:
            return
        if self.f is None:
            self.f = open(self.temp, "wb+")
        block = np.concatenate(self.pending).T.copy()
        self.pending, self.held = [], 0
        for c in range(self.width):
            self.f.seek((c * self.total + self.rows) * 8)
            self.f.write(block[c].data)
            if c % 256 == 0:
                self.check()
        self.rows += block.shape[1]

    def close(self, report=lambda fraction: None):
        from scipy.io import savemat
        if self.f is None:  # すべてメモリにある
            block = np.concatenate(self.pending) if self.pending else np.empty((0, self.width))
            self.rows, self.pending = len(block), []

            def column(c, start, count):
                return block[start:start + count, c]
        else:
            self._spill()

            def column(c, start, count):
                self.f.seek((c * self.total + start) * 8)
                return np.frombuffer(self.f.read(count * 8))
        if self.rows != self.total:
            raise ConversionError(f"行数が一致しません ({self.rows} / {self.total})。")
        names = matlab_names(self.columns)
        table = np.empty((len(names), 2), object)
        for i, pair in enumerate(zip(names, self.columns)):
            table[i] = pair

        for part, file in enumerate(self.names):
            start = part * self.max_rows
            count = min(self.max_rows, self.total - start)

            class Variables:
                @staticmethod
                def items():
                    for c, name in enumerate(["time", *names]):
                        report((part + c / self.width) / len(self.names))
                        yield name, column(c, start, count)
                    yield "signal_names", table

            savemat(os.path.join(self.folder, file), Variables(), do_compression=True,
                    oned_as="column", long_field_names=True)
        self.abort()

    def abort(self):
        self.pending = []
        if self.f:
            self.f.close()
            self.f = None
            os.remove(self.temp)


TABLES = {".csv": CsvTable, ".mat": MatTable}
