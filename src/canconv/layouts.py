"""表の作り方。時刻の並べ方と、表の分け方を決める。"""
import os
import re
from abc import ABC, abstractmethod

import numpy as np

from .frames import split_key

CELL_LIMIT = 4_000_000  # 一度にメモリに置く表のセル数


def _groups(keys):
    """同じキーの行番号を、時刻順のまままとめて返す。"""
    order = np.argsort(keys, kind="stable")
    ordered = keys[order]
    cuts = np.flatnonzero(ordered[1:] != ordered[:-1]) + 1
    for rows in np.split(order, cuts):
        yield int(keys[rows[0]]), rows


def _fill_forward(values, first):
    """NaN を直前の値で埋める。先頭より前の値は first。"""
    missing = np.isnan(values)
    if not missing.any():
        return values
    at = np.where(missing, -1, np.arange(len(values))[:, None])
    at = np.maximum.accumulate(at, axis=0)  # out= を使うと numpy 2.3.0 でメモリが解放されない
    filled = np.take_along_axis(values, np.maximum(at, 0), axis=0)
    return np.where(at >= 0, filled, first)


class TableLayout(ABC):
    """デコードした値を表 (tables) に書く。plan、push、finish の順に呼ぶ。"""

    def __init__(self, source, resolver, keys, options):
        self.source, self.keys, self.options = source, keys, options
        self.decoders = {k: resolver.table[k] for k in keys}
        self.resolver = resolver
        self.failures = 0
        self.tables = []

    @abstractmethod
    def plan(self, stem):
        """作る表の (拡張子を除いたパス, 列名, 行数) を返す。"""

    @abstractmethod
    def push(self, b, keys):
        """時刻順のフレームを受け取り、表に書く。"""

    def _all_columns(self):
        """全メッセージを横に並べた列名と、メッセージごとの列位置。"""
        columns, self.at = [], {}
        for k in self.keys:
            names = self.resolver.column_names(k)
            self.at[k] = slice(len(columns), len(columns) + len(names))
            columns += names
        self.last = np.full(len(columns), np.nan)
        return columns

    def _decode(self, key, b, rows):
        values, failed = self.decoders[key].decode(b.data[rows], b.length[rows])
        return values, int(failed.sum())

    def gap(self, last_time):
        """1 秒を超える空白時間。前回値を捨てる。"""

    def finish(self):
        pass


class PeriodicLayout(TableLayout):
    """一定周期の時刻に、直前に受信した値を入れた 1 つの表。"""

    def plan(self, stem):
        columns = self._all_columns()
        self.period = round(self.options.period_ms * 1e6)
        segments = self.source.segments
        self.next = -(-segments[0].first // self.period)
        self.end = -(-max(s.last for s in segments) // self.period)
        self.step = max(1, CELL_LIMIT // (len(columns) + 1))
        return [(stem, columns, self.end - self.next + 1)]

    def push(self, b, keys):
        stop, done = max(self.next, -(-int(b.t[-1]) // self.period)), 0
        while self.next < stop:
            until = min(self.next + self.step, stop)
            cut = int(np.searchsorted(b.t, (until - 1) * self.period, "right"))
            self._rows(b, keys, slice(done, cut), until)
            done = cut
        self._rows(b, keys, slice(done, len(b)), self.next)

    def _rows(self, b, keys, part, until):
        """格子点 [next, until) の行を出力し、part のフレームを前回値に反映する。"""
        grid = np.arange(self.next, until, dtype=np.int64) * self.period
        out = np.empty((len(grid), len(self.last) + 1))
        out[:, 0] = grid / 1e9
        out[:, 1:] = self.last
        times, keys = b.t[part], keys[part]
        if len(times):
            for key, rows in _groups(keys):
                decoder, at = self.decoders[key], self.at[key]
                index = np.searchsorted(times[rows], grid, "right") - 1
                pick = rows + part.start
                if not decoder.has_mux and int(b.length[pick].min()) >= decoder.max_need:
                    # 出力に使うフレームだけをデコードする
                    need = np.unique(np.append(index[index >= 0], len(rows) - 1))
                    values, _ = self._decode(key, b, pick[need])
                    index = np.where(index >= 0, np.searchsorted(need, index), -1)
                else:
                    values, failed = self._decode(key, b, pick)
                    self.failures += failed
                    values = _fill_forward(values, self.last[at])
                valid = index >= 0
                if len(grid):
                    out[valid, at.start + 1:at.stop + 1] = values[index[valid]]
                self.last[at] = values[-1]
        if len(grid):
            self.tables[0].write(out)
        self.next = until

    def _hold_until(self, until):
        while self.next < until:
            grid = np.arange(self.next, min(self.next + self.step, until), dtype=np.int64)
            out = np.empty((len(grid), len(self.last) + 1))
            out[:, 0], out[:, 1:] = grid * self.period / 1e9, self.last
            self.tables[0].write(out)
            self.next += len(grid)

    def gap(self, last_time):
        self._hold_until(last_time // self.period + 1)
        self.last[:] = np.nan

    def finish(self):
        self._hold_until(self.end + 1)


class PerMessageLayout(TableLayout):
    """全受信時刻を、メッセージごとの表に分ける。"""

    def plan(self, stem):
        self.index, plans = {}, []
        labels = [self.resolver.message_label(k) for k in self.keys]
        used = set()
        for k, label in zip(self.keys, labels):
            name = re.sub(r'[\\/:*?"<>|]', "_", label)
            if name.lower() in used:
                name += f"_0x{split_key(k)[1]:X}"
            used.add(name.lower())
            self.index[k] = len(plans)
            plans.append((os.path.join(stem, name), self.decoders[k].names, self.source.counts[k]))
        return plans

    def push(self, b, keys):
        for key, rows in _groups(keys):
            values, failed = self._decode(key, b, rows)
            self.failures += failed
            self.tables[self.index[key]].write(np.column_stack([b.t[rows] / 1e9, values]))


class MergedLayout(TableLayout):
    """全受信時刻を、1 フレーム 1 行の 1 つの表にする。"""

    def plan(self, stem):
        columns = self._all_columns()
        self.step = max(1, CELL_LIMIT // (len(columns) + 1))
        return [(stem, columns, sum(self.source.counts[k] for k in self.keys))]

    def push(self, b, keys):
        for start in range(0, len(b), self.step):
            part = slice(start, min(start + self.step, len(b)))
            out = np.full((part.stop - start, len(self.last) + 1), np.nan)
            out[:, 0] = b.t[part] / 1e9
            for key, rows in _groups(keys[part]):
                values, failed = self._decode(key, b, rows + start)
                self.failures += failed
                at = self.at[key]
                out[rows, at.start + 1:at.stop + 1] = values
            if self.options.hold:
                out[:, 1:] = _fill_forward(out[:, 1:], self.last)
                self.last = out[-1, 1:].copy()
            self.tables[0].write(out)

    def gap(self, last_time):
        self.last[:] = np.nan


def create_layout(source, resolver, keys, options):
    if options.axis == "periodic":
        layout = PeriodicLayout
    else:
        layout = {"per_message": PerMessageLayout, "merged": MergedLayout}[options.layout]
    return layout(source, resolver, keys, options)
