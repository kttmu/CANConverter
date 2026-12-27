"""ログ形式に共通の土台。形式を増やすときは LogReader と LogWriter を実装する。"""
import os
from abc import ABC, abstractmethod
from collections import Counter
from datetime import datetime, timedelta

EPOCH = datetime(1970, 1, 1)
OLDEST_YEAR = 1990  # これより古い日時は「記録なし」とみなす
BATCH_ROWS = 200_000


def datetime_to_ns(value):
    """現地時刻の datetime を ns にする。日時の記録がなければ None。"""
    if value is None or value.year < OLDEST_YEAR:
        return None
    delta = value - EPOCH
    return (delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000


def ns_to_datetime(ns):
    return EPOCH + timedelta(microseconds=ns // 1000)


class LogReader(ABC):
    """1 つのログファイル。start_ns は記録開始日時 (不明なら None)。"""

    def __init__(self, path):
        self.path = path
        self.size = os.path.getsize(path)
        self.start_ns = None
        self.fraction = 0.0  # 読み込みの進み具合 (0-1)
        self.skipped = Counter()  # 読み飛ばした記録の種類と件数
        self.warnings = []

    @abstractmethod
    def batches(self, with_data=True):
        """Batch を順に返す。何度でも呼べる。"""

    @abstractmethod
    def estimate_frames(self):
        """読み込む前に分かる、フレーム数の目安。"""

    def close(self):
        pass


class LogWriter(ABC):
    """1 つのログファイルへの書き込み。start_ns は記録開始日時 (不明なら None)。"""

    BYTES_PER_FRAME = 0  # 出力サイズの目安
    WRITE_SHARE = 0.97  # 全体の時間のうち、close を呼ぶまでが占める割合

    @abstractmethod
    def __init__(self, path, start_ns):
        ...

    @abstractmethod
    def write(self, batch):
        ...

    @abstractmethod
    def close(self, report=None):
        """書き終える。時間がかかる場合は report(割合) で進み具合を伝える。"""

    @abstractmethod
    def abort(self):
        """ファイルを閉じる。書き終えた後に呼んでもよい。"""
