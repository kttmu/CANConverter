"""変換の入力。1 本のログ、またはリストファイルに書かれた分割ログ。"""
import os
from collections import Counter

import numpy as np

from .errors import ConversionError
from .formats import READERS, open_log
from .formats.base import ns_to_datetime
from .frames import ERR, RTR, keys_of

JOIN_LABELS = {
    "first": "先頭",
    "date": "記録開始日時の差でつなぐ",
    "continue": "ファイル内の時刻をそのまま使う",
    "append": "前のファイルの直後に続ける",
}


def read_list_file(path):
    """リストファイルから、結合するログの絶対パスを順に返す。"""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise ConversionError("リストファイルを開けません。", "場所と名前を確認してください。",
                              path) from e
    for encoding in ("utf-8-sig", "cp932"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ConversionError("リストファイルの文字コードを判別できません。",
                              "UTF-8 または Shift_JIS で保存してください。", path)
    folder = os.path.dirname(os.path.abspath(path))
    result, problems, seen = [], [], {}
    for number, line in enumerate(text.splitlines(), 1):
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        item = item.strip('"').strip()
        full = os.path.normpath(os.path.join(folder, item))
        same = os.path.normcase(full)
        if os.path.splitext(full)[1].lower() not in READERS:
            problems.append(f"  {number} 行目: 対応していない形式です: {item}")
        elif not os.path.isfile(full):
            problems.append(f"  {number} 行目: ファイルが見つかりません: {item}")
        elif same in seen:
            problems.append(f"  {number} 行目: {seen[same]} 行目と同じファイルです: {item}")
        else:
            seen[same] = number
            result.append(full)
    if problems:
        raise ConversionError("リストファイルに問題があります。\n" + "\n".join(problems),
                              "該当する行を直してください。", path)
    if not result:
        raise ConversionError("リストファイルにログが書かれていません。",
                              "1 行に 1 つずつ、ログのパスを書いてください。", path)
    return result


class Scan:
    """1 ファイルの事前調査。ID ごとの件数と、最初と最後の時刻。"""

    def __init__(self, reader, tick):
        self.counts, self.total, self.errors, self.remotes = Counter(), 0, 0, 0
        self.first = self.last = None
        for b in reader.batches(with_data=False):
            err = b.flags & ERR != 0
            rtr = (b.flags & RTR != 0) & ~err
            self.total += len(b)
            self.errors += int(err.sum())
            self.remotes += int(rtr.sum())
            keys, counts = np.unique(keys_of(b)[~(err | rtr)], return_counts=True)
            for k, n in zip(keys.tolist(), counts.tolist()):
                self.counts[k] += n
            low, high = int(b.t.min()), int(b.t.max())
            self.first = low if self.first is None else min(self.first, low)
            self.last = high if self.last is None else max(self.last, high)
            tick(reader.fraction)


class Segment:
    def __init__(self, reader, scan=None):
        self.reader, self.scan = reader, scan
        self.offset, self.mode, self.gap = 0, "first", 0

    @property
    def first(self):
        return self.scan.first + self.offset

    @property
    def last(self):
        return self.scan.last + self.offset


class Source:
    """1 回の走行。1 本のログ、またはリストファイルに書かれた複数のログ。"""

    def __init__(self, path):
        self.path = path
        self.is_list = os.path.splitext(path)[1].lower() == ".txt"
        self.files = read_list_file(path) if self.is_list else [path]
        self.segments = []
        try:
            for p in self.files:
                self.segments.append(Segment(open_log(p)))
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @property
    def start_ns(self):
        return self.segments[0].reader.start_ns

    def describe_start(self):
        """記録開始日時の表示。"""
        if self.start_ns is None:
            return "記録なし"
        return f"{ns_to_datetime(self.start_ns):%Y-%m-%d %H:%M:%S.%f}"[:-3]

    def close(self):
        for s in self.segments:
            s.reader.close()

    def estimate_frames(self):
        return sum(s.scan.total if s.scan else s.reader.estimate_frames() for s in self.segments)

    def _fraction(self, index, inner):
        total = sum(s.reader.size for s in self.segments)
        done = sum(s.reader.size for s in self.segments[:index])
        return (done + self.segments[index].reader.size * inner) / total

    def sample_counts(self, frames, check):
        """最初のファイルの先頭から約 frames 件を読み、ID ごとの件数を返す。"""
        counts, seen = Counter(), 0
        for b in self.segments[0].reader.batches(with_data=False):
            check()
            keys, n = np.unique(keys_of(b)[b.flags & (ERR | RTR) == 0], return_counts=True)
            counts.update(dict(zip(keys.tolist(), n.tolist())))
            seen += len(b)
            if seen >= frames:
                break
        return counts

    def scan(self, tick):
        for i, s in enumerate(self.segments):
            s.scan = Scan(s.reader, lambda f, i=i: tick(self._fraction(i, f)))
        empty = [s for s in self.segments if not s.scan.total]
        if empty:
            raise ConversionError("ログに CAN フレームがありません。", "記録内容を確認してください。",
                                  empty[0].reader.path)
        self.counts = sum((s.scan.counts for s in self.segments), Counter())
        self._join()

    def _join(self):
        starts = [s.reader.start_ns for s in self.segments]
        for prev, cur in zip(self.segments, self.segments[1:]):
            if None not in starts:
                cur.mode, cur.offset = "date", cur.reader.start_ns - starts[0]
                if cur.first < prev.last:
                    raise ConversionError(
                        "前後のファイルの時刻が重なっているか、順序が逆です。\n"
                        f"  前: {prev.reader.path}\n  後: {cur.reader.path}",
                        "リストの記載順と、同じ走行のログかどうかを確認してください。", self.path)
            elif cur.scan.first > prev.scan.last:
                cur.mode, cur.offset = "continue", prev.offset
            else:
                cur.mode, cur.offset = "append", prev.last - cur.scan.first + 1000
            cur.gap = cur.first - prev.last

    def join_report(self):
        """(ファイル名, 開始位置 [s], つなぎ方, 空白時間 [s] または None) を返す。"""
        return [(os.path.basename(s.reader.path), s.first / 1e9, JOIN_LABELS[s.mode],
                 None if s.mode == "append" else s.gap / 1e9) for s in self.segments]

    def batches(self, tick):
        """(区間, Batch) を返す。時刻は走行全体で通しにする。"""
        for i, s in enumerate(self.segments):
            for b in s.reader.batches():
                b = b.sorted()
                if s.offset:
                    b.t = b.t + s.offset
                yield s, b
                tick(self._fraction(i, s.reader.fraction))

    def warnings(self):
        out = []
        for s in self.segments:
            name = os.path.basename(s.reader.path)
            out += [f"{name}: {w}" for w in s.reader.warnings]
            if s.mode == "append":
                out.append(f"{name}: 記録開始日時がないため、前のファイルの直後に続けました。"
                           "実際の空白時間は不明です。")
        return out

    def skipped(self):
        return sum((s.reader.skipped for s in self.segments), Counter())
