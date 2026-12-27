"""DBC の読み込み、チャンネルへの割り当て、まとめてのデコード。"""
import os
from collections import Counter, defaultdict

import numpy as np

from .errors import ConversionError, DbcConflictError
from .frames import split_key


class DbcFile:
    def __init__(self, path):
        try:
            import cantools
        except Exception as e:
            raise ConversionError(
                f"cantools を読み込めません ({type(e).__name__}: {e})。",
                "別のパッケージ can が python-can を壊している可能性があります。"
                "README の「起動や変換ができないとき」を参照してください。") from e
        self.path, self.name = path, os.path.basename(path)
        self.warnings = []
        if not os.path.isfile(path):
            raise ConversionError("DBC が見つかりません。", "場所と名前を確認してください。", path)
        for strict in (True, False):
            db = cantools.database.Database(strict=strict)
            try:
                db.add_dbc_file(path)
                break
            except Exception as e:
                if not strict:
                    raise ConversionError(f"DBC を読み込めません ({str(e)[:200]})。",
                                          "DBC の内容を確認してください。", path) from e
                reason = str(e)[:200]
        if not strict:
            self.warnings.append(f"DBC {self.name} の定義に矛盾があります ({reason})。")
        self.messages = {(m.frame_id, m.is_extended_frame): MessageDecoder(m) for m in db.messages}


class MessageDecoder:
    """1 メッセージ分のデコード。結果は (フレーム数, 信号数) の物理値で、値がなければ NaN。"""

    def __init__(self, message):
        self.name = message.name
        self.signals = sorted(message.signals, key=lambda s: s.name)
        self.names = [s.name for s in self.signals]
        index = {s.name: i for i, s in enumerate(self.signals)}
        self.layout = [self._layout(s) for s in self.signals]
        self.need = [max(by) + 1 for by, _ in self.layout]
        self.parent = [index.get(s.multiplexer_signal) if s.multiplexer_ids else None
                       for s in self.signals]
        self.has_mux = any(p is not None for p in self.parent)
        self.max_need = max(self.need, default=0)
        self.signature = tuple(
            (s.name, s.start, s.length, s.byte_order, s.is_signed, s.is_float,
             float(s.scale), float(s.offset), tuple(s.multiplexer_ids or ()), s.multiplexer_signal)
            for s in self.signals)

    @staticmethod
    def _layout(s):
        """値を作るバイトの並び (上位から) と、右にずらすビット数。"""
        if s.byte_order == "little_endian":
            last = s.start + s.length - 1
            return list(range(last // 8, s.start // 8 - 1, -1)), s.start % 8
        first = s.start // 8 * 8 + 7 - s.start % 8
        last = first + s.length - 1
        return list(range(first // 8, last // 8 + 1)), 7 - last % 8

    def _raw(self, i, data):
        s, (order, shift) = self.signals[i], self.layout[i]
        n = s.length
        if len(order) > 8:  # 9 バイト以上にまたがる信号
            bits = np.unpackbits(data[:, order], axis=1)
            stop = bits.shape[1] - shift
            bits = bits[:, stop - n:stop]
            if n > 64:
                value = bits @ (2.0 ** np.arange(n - 1, -1, -1))
                return value - bits[:, 0] * 2.0 ** n if s.is_signed else value
            value = np.zeros(len(data), np.uint64)
            for k in range(n):
                value = value << np.uint64(1) | bits[:, k]
        else:
            value = np.zeros(len(data), np.uint64)
            for b in order:
                value = value << np.uint64(8) | data[:, b]
            value >>= np.uint64(shift)
            if n < 64:
                value &= np.uint64((1 << n) - 1)
        if s.is_float:
            return value.astype(f"<u{n // 8}").view(f"<f{n // 8}")
        if s.is_signed:
            value = value.astype(np.int64)
            if n < 64:
                value = np.where(value >= 1 << (n - 1), value - (1 << n), value)
        return value

    def decode(self, data, length):
        """物理値の行列と、データ長が足りず読めない信号があるフレームの印を返す。"""
        if data.shape[1] < self.max_need:
            data = np.pad(data, ((0, 0), (0, self.max_need - data.shape[1])))
        out = np.empty((len(data), len(self.signals)))
        raws = {}
        failed = np.zeros(len(data), bool)

        def raw(i):
            if i not in raws:
                raws[i] = self._raw(i, data)
            return raws[i]

        def is_active(i):
            """マルチプレクサの値から、この信号が載っているフレームを求める。

            内部関数を再帰させると循環参照になり、大きな配列がすぐに解放されない。
            """
            mask = None
            while self.parent[i] is not None:
                p = self.parent[i]
                hit = np.isin(raw(p).astype(np.int64), list(self.signals[i].multiplexer_ids))
                mask, i = hit if mask is None else mask & hit, p
            return mask

        shortest = int(length.min()) if len(length) else 0
        for i, s in enumerate(self.signals):
            out[:, i] = raw(i) * float(s.scale) + float(s.offset)
            mask = is_active(i)
            if shortest < self.need[i]:
                short = length < self.need[i]
                failed |= short if mask is None else short & mask
                out[short, i] = np.nan
            if mask is not None:
                out[~mask, i] = np.nan
        return out, failed


def load_dbcs(paths):
    return [DbcFile(p) for p in dict.fromkeys(paths)]


def suggest(counts, dbcs):
    """受信した ID との一致率が最も高い DBC をチャンネルごとに選ぶ。

    {チャンネル: (DbcFile, ID の一致率, フレーム数の一致率)} を返す。
    """
    channels = defaultdict(dict)
    for key, n in counts.items():
        ch, can_id, ext = split_key(key)
        channels[ch][can_id, ext] = n
    result = {}
    for ch, ids in sorted(channels.items()):
        total = sum(ids.values())
        scored = [(sum(i in d.messages for i in ids) / len(ids),
                   sum(n for i, n in ids.items() if i in d.messages) / total, d) for d in dbcs]
        if scored:
            by_id, by_frame, best = max(scored, key=lambda s: s[:2])
            if by_id > 0:
                result[ch] = (best, by_id, by_frame)
    return result


class Resolver:
    """受信した (チャンネル, ID) に使う定義と、出力する列名を決める。"""

    def __init__(self, dbcs, assignment, counts):
        by_path = {os.path.normcase(os.path.abspath(d.path)): d for d in dbcs}
        self.table, conflicts = {}, []
        channels = sorted({split_key(k)[0] for k in counts})
        self.explicit = assignment is not None
        self.by_channel = {}
        for ch in channels:
            if assignment is None:
                self.by_channel[ch] = dbcs
            else:
                self.by_channel[ch] = [by_path[os.path.normcase(os.path.abspath(p))]
                                       for p in assignment.get(ch, [])]
        for key in counts:
            ch, can_id, ext = split_key(key)
            found = {}
            for d in self.by_channel[ch]:
                m = d.messages.get((can_id, ext))
                if m:
                    found.setdefault(m.signature, (m, []))[1].append(d.name)
            if len(found) > 1:
                conflicts.append((ch, can_id, [names[0] for _, names in found.values()]))
            elif found:
                self.table[key] = next(iter(found.values()))[0]
        if conflicts:
            lines = [f"  CH{ch} ID 0x{i:X}: {' / '.join(names)}" for ch, i, names in conflicts[:10]]
            if len(conflicts) > 10:
                lines.append(f"  ほか {len(conflicts) - 10} 件")
            raise DbcConflictError(
                "同じ ID の定義が DBC によって異なります。\n" + "\n".join(lines),
                "チャンネルごとに使う DBC を割り当ててください。",
                proposal={ch: s for ch, s in suggest(counts, dbcs).items()})

        # 列名は、割り当てが明示されていれば DBC だけから決め、ログによって変わらないようにする
        universe = set()
        if self.explicit:
            for ch, files in self.by_channel.items():
                for d in files:
                    universe |= {(ch, i, m) for i, m in d.messages.items()}
        else:
            universe = {(k >> 32, split_key(k)[1:], m) for k, m in self.table.items()}
        messages = {(ch, m.name) for ch, _, m in universe}
        self.repeated = {n for n, c in Counter(n for _, n in messages).items() if c > 1}
        owners = defaultdict(set)
        for ch, ident, m in universe:
            for s in m.names:
                owners[s].add((ch, ident))
        self.shared = {s for s, o in owners.items() if len(o) > 1}

    def used_dbcs(self, counts):
        """{チャンネル: [受信した ID の定義がある DBC の名前]}。"""
        received = defaultdict(set)
        for key in counts:
            ch, can_id, ext = split_key(key)
            received[ch].add((can_id, ext))
        return {ch: [d.name for d in files if any(i in d.messages for i in received[ch])]
                for ch, files in self.by_channel.items()}

    def message_label(self, key):
        m = self.table[key]
        return f"CH{split_key(key)[0]}.{m.name}" if m.name in self.repeated else m.name

    def column_names(self, key):
        label = self.message_label(key)
        return [f"{label}.{s}" if s in self.shared or s == "time" else s
                for s in self.table[key].names]
