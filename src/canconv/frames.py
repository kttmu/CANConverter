"""CAN フレームを列ごとの numpy 配列でまとめて扱う。"""
from dataclasses import dataclass, fields
from typing import Optional

import numpy as np

EXT, FD, BRS, ESI, RTR, ERR, TX = 1, 2, 4, 8, 16, 32, 64

DLC_TO_LEN = np.array([0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64], np.uint8)


@dataclass
class Batch:
    t: np.ndarray  # int64: 記録開始からの経過時間 [ns]
    ch: np.ndarray  # uint16: 1 から始まるチャンネル番号
    id: np.ndarray  # uint32: 拡張フラグを含まない ID
    flags: np.ndarray  # uint8: EXT などの組み合わせ
    dlc: np.ndarray  # uint8: DLC の符号 (0-15)
    length: np.ndarray  # uint8: データの実バイト数
    data: Optional[np.ndarray] = None  # uint8 (n, 8 または 64)。余りは 0

    def __len__(self):
        return len(self.t)

    def take(self, index):
        return Batch(*(None if v is None else v[index] for v in self._columns()))

    def _columns(self):
        return [getattr(self, f.name) for f in fields(self)]

    def sorted(self):
        if len(self) < 2 or (self.t[1:] >= self.t[:-1]).all():
            return self
        return self.take(np.argsort(self.t, kind="stable"))

    @staticmethod
    def concat(batches):
        if len(batches) == 1:
            return batches[0]
        columns = list(zip(*(b._columns() for b in batches)))
        if columns[-1][0] is not None:
            width = max(d.shape[1] for d in columns[-1])
            columns[-1] = [d if d.shape[1] == width
                           else np.pad(d, ((0, 0), (0, width - d.shape[1]))) for d in columns[-1]]
            return Batch(*(np.concatenate(c) for c in columns))
        return Batch(*(np.concatenate(c) for c in columns[:-1]))


def keys_of(batch):
    """チャンネル、標準 / 拡張の別、ID を 1 つの整数にまとめる。"""
    return ((batch.ch.astype(np.int64) << 32)
            | ((batch.flags & EXT).astype(np.int64) << 31)
            | batch.id.astype(np.int64))


def split_key(key):
    """keys_of の逆変換。(チャンネル, ID, 拡張か) を返す。"""
    key = int(key)
    return key >> 32, key & 0x1FFFFFFF, bool(key >> 31 & 1)
