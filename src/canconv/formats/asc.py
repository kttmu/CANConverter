"""ASC 形式の読み書き。"""
import re
from datetime import datetime

import numpy as np

from ..errors import ConversionError
from ..frames import BRS, ERR, ESI, EXT, FD, RTR, TX, Batch
from .base import BATCH_ROWS, LogReader, LogWriter, datetime_to_ns, ns_to_datetime

_MONTHS = {m: i for names in ("jan feb mar apr may jun jul aug sep oct nov dec",
                              "jan feb mär apr mai jun jul aug sep okt nov dez")
           for i, m in enumerate(names.split(), 1)}


def parse_asc_date(text):
    """`Fri Dec 5 10:11:12.123 am 2025` のような日時を読む。読めなければ None。"""
    m = re.search(r"(\w+)\.?\s+(\d+)\s+(\d+):(\d+):(\d+)(?:\.(\d+))?\s*(am|pm)?\s+(\d{4})",
                  text, re.IGNORECASE)
    if not m or m[1].lower()[:3] not in _MONTHS:
        numeric = re.search(r"(\d{4})[/-](\d+)[/-](\d+)\s+(\d+):(\d+):(\d+)(?:\.(\d+))?", text)
        if not numeric:
            return None
        y, mo, d, h, mi, s = (int(numeric[i]) for i in range(1, 7))
        fraction, half = numeric[7], None
    else:
        y, mo, d = int(m[8]), _MONTHS[m[1].lower()[:3]], int(m[2])
        h, mi, s, fraction, half = int(m[3]), int(m[4]), int(m[5]), m[6], m[7]
    if half:
        h = h % 12 + (12 if half.lower() == "pm" else 0)
    try:
        return datetime(y, mo, d, h, mi, s, int((fraction or "0").ljust(6, "0")[:6]))
    except ValueError:
        return None


class AscReader(LogReader):
    def __init__(self, path):
        super().__init__(path)
        self.base, self.relative = 16, False
        with open(path, "rb") as f:
            head = f.read(65536)
        if b"\0" in head:
            raise ConversionError("ASC 形式のファイルではありません。",
                                  "拡張子と中身が合っているか確認してください。", path)
        found = False
        for line in head.decode("cp932", "replace").splitlines():
            low = line.strip().lower()
            if low.startswith("date "):
                found = True
                self.start_ns = datetime_to_ns(parse_asc_date(line))
            elif low.startswith("base "):
                found = True
                self.base = 10 if low.split()[1] == "dec" else 16
                self.relative = "relative" in low
            elif low.startswith("begin triggerblock"):
                self.start_ns = datetime_to_ns(parse_asc_date(line)) or self.start_ns
                break
        if not found:
            raise ConversionError("ASC 形式のヘッダー (date / base) がありません。",
                                  "拡張子と中身が合っているか確認してください。", path)

    def estimate_frames(self):
        return self.size // 60

    def batches(self, with_data=True):
        self.skipped.clear()
        self.warnings.clear()
        rows, offset, clock, done = [], 0, 0, 0
        with open(self.path, "rb") as f:
            for line in f:
                done += len(line)
                p = line.split()
                if not p:
                    continue
                if not 48 <= p[0][0] <= 57:
                    if p[0].lower() == b"begin" and len(p) > 2:
                        # 日時つきの区切りごとに時刻が 0 に戻る
                        begin = datetime_to_ns(parse_asc_date(line.decode("cp932", "replace")))
                        if begin is not None and self.start_ns is not None:
                            offset = begin - self.start_ns
                    continue
                try:
                    t = round(float(p[0]) * 1e9)
                except ValueError:
                    continue
                if self.relative:
                    clock += t
                    t = clock
                try:
                    row = self._frame(p)
                except (ValueError, IndexError):
                    self.skipped["解釈できない ASC の行"] += 1
                    continue
                if row is None:
                    continue
                rows.append((t + offset, *row))
                if len(rows) >= BATCH_ROWS:
                    self.fraction = done / self.size
                    yield self._batch(rows, with_data)
                    rows = []
        self.fraction = 1.0
        if rows:
            yield self._batch(rows, with_data)

    def _id(self, text):
        if text[-1:] in b"xX":
            return int(text[:-1], self.base), EXT
        return int(text, self.base), 0

    def _bytes(self, tokens):
        if self.base == 16:
            return bytes.fromhex(b" ".join(tokens).decode())
        return bytes(map(int, tokens))

    def _frame(self, p):
        """1 行を (ch, id, flags, dlc, length, data) にする。CAN フレーム以外は None。"""
        if p[1].isdigit():
            if len(p) < 3:
                return None
            ch = int(p[1])
            if p[2].lower() == b"errorframe":
                return ch, 0, ERR, 0, 0, b""
            if len(p) < 5 or p[3] not in (b"Rx", b"Tx", b"TxRq"):
                return None
            can_id, flags = self._id(p[2])
            if p[3] != b"Rx":
                flags |= TX
            if p[4] in (b"r", b"R"):
                dlc = int(p[5], 16) if len(p) > 5 and len(p[5]) == 1 else 0
                return ch, can_id, flags | RTR, dlc & 15, 0, b""
            dlc = int(p[5], self.base)
            size = min(dlc, 8)
            data = self._bytes(p[6:6 + size])
            if len(data) != size:
                raise ValueError
            return ch, can_id, flags, dlc, size, data
        if p[1] != b"CANFD":
            return None
        ch = int(p[2])
        if p[4].lower() == b"errorframe" or p[3].lower() == b"errorframe":
            return ch, 0, ERR, 0, 0, b""
        can_id, flags = self._id(p[4])
        if p[3] != b"Rx":
            flags |= TX
        # ID の後には、メッセージ名が入る場合と入らない場合がある
        i = 5 if p[5] in (b"0", b"1") and p[6] in (b"0", b"1") and len(p[7]) == 1 else 6
        if p[i] == b"1":
            flags |= BRS
        if p[i + 1] == b"1":
            flags |= ESI
        dlc, size = int(p[i + 2], 16), int(p[i + 3])
        data = self._bytes(p[i + 4:i + 4 + size])
        if len(data) != size or size > 64:
            raise ValueError
        rest = p[i + 4 + size:]
        bits = int(rest[2], 16) if len(rest) > 2 else 0x1000
        flags |= (FD if bits & 0x1000 else 0) | (RTR if bits & 0x10 else 0)
        return ch, can_id, flags, dlc & 15, size, data

    @staticmethod
    def _batch(rows, with_data):
        t, ch, can_id, flags, dlc, length, data = zip(*rows)
        width = 64 if max(length) > 8 else 8
        return Batch(np.array(t, np.int64), np.array(ch, np.uint16), np.array(can_id, np.uint32),
                     np.array(flags, np.uint8), np.array(dlc, np.uint8), np.array(length, np.uint8),
                     np.frombuffer(b"".join(d.ljust(width, b"\0") for d in data), np.uint8)
                     .reshape(-1, width) if with_data else None)


_DAYS = "Mon Tue Wed Thu Fri Sat Sun".split()
_MON = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


class AscWriter(LogWriter):
    BYTES_PER_FRAME = 85

    def __init__(self, path, start_ns):
        self.f = open(path, "w", encoding="ascii", newline="\r\n", buffering=1 << 20)
        # 開始日時が不明なときは 1970 年とし、読み込み側で「記録なし」と判別できるようにする
        d = ns_to_datetime(start_ns) if start_ns is not None else datetime(1970, 1, 1)
        self.shift = (start_ns or 0) % 1_000_000
        date = (f"{_DAYS[d.weekday()]} {_MON[d.month - 1]} {d.day:02d} {d:%H:%M:%S}."
                f"{d.microsecond // 1000:03d} {d.year}")
        self.f.write(f"date {date}\nbase hex  timestamps absolute\ninternal events logged\n"
                     f"Begin Triggerblock {date}\n 0.000000 Start of measurement\n")

    def write(self, b):
        width, raw = b.data.shape[1], b.data.tobytes()
        seconds = ((b.t + self.shift) / 1e9).tolist()
        lines, at = [], 0
        for t, ch, i, fl, dlc, size in zip(seconds, b.ch.tolist(), b.id.tolist(),
                                           b.flags.tolist(), b.dlc.tolist(), b.length.tolist()):
            if fl & ERR:
                lines.append(f"{t: 9.6f} {ch}  ErrorFrame\n")
            else:
                name = f"{i:X}x" if fl & EXT else f"{i:X}"
                way = "Tx  " if fl & TX else "Rx  "
                if fl & FD:
                    bits = 0x1000 | (0x2000 if fl & BRS else 0) | (0x4000 if fl & ESI else 0)
                    data = raw[at:at + size].hex(" ").upper()
                    lines.append(
                        f"{t: 9.6f} CANFD {ch:>3} {way} {name:>8}  {'':>32} {fl >> 2 & 1} "
                        f"{fl >> 3 & 1} {dlc:x} {size:>2} {data} {0:>8} {0:>4} {bits:>8X} "
                        f"{0:>8} {0:>8} {0:>8} {0:>8} {0:>8}\n")
                elif fl & RTR:
                    lines.append(f"{t: 9.6f} {ch}  {name:<15} {way} r {dlc:x}\n")
                else:
                    data = raw[at:at + size].hex(" ").upper()
                    lines.append(f"{t: 9.6f} {ch}  {name:<15} {way} d {dlc:x} {data}\n")
            at += width
        self.f.write("".join(lines))

    def close(self, _report=None):
        self.f.write("End TriggerBlock\n")
        self.f.close()

    def abort(self):
        self.f.close()
