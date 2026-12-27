"""BLF 形式の読み書き。"""
import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import numpy as np

from ..errors import ConversionError
from ..frames import BRS, ERR, ESI, EXT, FD, RTR, TX, Batch
from .base import LogReader, LogWriter, datetime_to_ns, ns_to_datetime

_BASE = struct.Struct("<4sHHII")
_LOBJ = struct.unpack("<I", b"LOBJ")[0]
_HEAD = np.dtype([("sig", "S4"), ("hsize", "<u2"), ("hver", "<u2"), ("size", "<u4"),
                  ("type", "<u4"), ("tflag", "<u4"), ("client", "<u2"), ("over", "<u2"),
                  ("ts", "<u8")])
_CAN = np.dtype([("ch", "<u2"), ("flags", "u1"), ("dlc", "u1"), ("id", "<u4")])
_FD100 = np.dtype([("ch", "<u2"), ("flags", "u1"), ("dlc", "u1"), ("id", "<u4"), ("flen", "<u4"),
                   ("bits", "u1"), ("fd", "u1"), ("valid", "u1"), ("pad", "V5")])
_FD101 = np.dtype([("ch", "u1"), ("dlc", "u1"), ("valid", "u1"), ("tx", "u1"), ("id", "<u4"),
                   ("flen", "<u4"), ("fd", "<u4"), ("misc", "V16"), ("bits", "<u2"),
                   ("dir", "u1"), ("ext", "u1"), ("crc", "<u4")])
_ERR73 = np.dtype([("ch", "<u2"), ("len", "<u2"), ("flags", "<u4"), ("ecc", "u1"), ("pos", "u1"),
                   ("dlc", "u1"), ("p1", "u1"), ("flen", "<u4"), ("id", "<u4"), ("fext", "<u2"),
                   ("p2", "<u2")])
_BROKEN_HINT = "記録が正常に終了したログか確認し、元のファイルをコピーし直してください。"


class BlfReader(LogReader):
    GROUP = 96  # まとめて展開するコンテナ数 (約 12 MB)

    def __init__(self, path):
        super().__init__(path)
        with open(path, "rb") as f:
            head = f.read(72)
        if len(head) < 72 or head[:4] != b"LOGG":
            raise ConversionError("BLF 形式のファイルではありません。",
                                  "拡張子と中身が合っているか確認してください。", path)
        self.header_size = struct.unpack_from("<I", head, 4)[0]
        self.object_count = struct.unpack_from("<I", head, 32)[0]
        y, mo, _, d, h, mi, s, ms = struct.unpack_from("<8H", head, 40)
        try:
            self.start_ns = datetime_to_ns(datetime(y, mo, d, h, mi, s, ms * 1000))
        except ValueError:
            self.start_ns = None

    def estimate_frames(self):
        return self.object_count or self.size // 12

    def _containers(self, f):
        """(圧縮方式, 中身) を順に返す。"""
        while True:
            head = f.read(32)
            if not head.strip(b"\0"):
                return
            if len(head) < 32 or head[:4] != b"LOBJ":
                raise ConversionError("ログが途中で壊れています。", _BROKEN_HINT, self.path)
            _, _, _, size, kind = _BASE.unpack_from(head)
            body = f.read(max(0, size - 32))
            if len(body) < size - 32:
                raise ConversionError("ログが途中で切れています。", _BROKEN_HINT, self.path)
            padding = f.read(size % 4)
            if kind == 10:
                method = struct.unpack_from("<H", head, 16)[0]
                if method not in (0, 2):
                    raise ConversionError(f"未対応の圧縮方式 ({method}) です。", target=self.path)
                yield method, body
            else:  # コンテナに入っていないオブジェクト
                yield 0, head + body + padding

    def batches(self, with_data=True):
        self.skipped.clear()
        self.warnings.clear()

        def inflate(item):
            return zlib.decompress(item[1]) if item[0] == 2 else item[1]

        tail = b""
        with open(self.path, "rb") as f, ThreadPoolExecutor(4) as pool:
            f.seek(self.header_size)
            source = self._containers(f)
            while True:
                group = [c for _, c in zip(range(self.GROUP), source)]
                if not group:
                    break
                try:
                    buf = b"".join([tail, *pool.map(inflate, group)])
                except zlib.error:
                    raise ConversionError("圧縮データが壊れています。", _BROKEN_HINT,
                                          self.path) from None
                offsets, used = self._offsets(buf)
                tail = buf[used:]
                self.fraction = f.tell() / self.size
                if len(offsets):
                    batch = self._parse(buf, offsets, with_data)
                    if len(batch):
                        yield batch
        if tail.strip(b"\0"):
            self.warnings.append("ログの末尾の記録が途中で切れているため、最後の 1 件を除外しました。")

    def _offsets(self, buf):
        """完全なオブジェクトの先頭位置と、処理し終えた長さを返す。"""
        n = len(buf)
        words = np.frombuffer(buf, "<u4", n // 4)
        c = np.flatnonzero(words == _LOBJ) * 4
        cut = len(c) and c[-1] + 16 > n
        limit = int(c[-1]) if cut else None
        if cut:
            c = c[:-1]
        if len(c) and c[0] < 8:
            end = c + words[c // 4 + 2].astype(np.int64)
            gap = c[1:] - end[:-1]
            # 候補がすき間なく連なれば、データ中の偶然の一致はない
            if ((gap >= 0) & (gap < 8)).all():
                if end[-1] > n:
                    return c[:-1], int(c[-1])
                if limit is None or 0 <= limit - end[-1] < 8:
                    return c, int(end[-1])
        # 整列していない、または偶然の一致がある場合は 1 つずつたどる
        result, pos = [], 0
        while True:
            at = buf.find(b"LOBJ", pos, pos + 8)
            if at < 0:
                if pos + 8 <= n:
                    raise ConversionError("ログの記録が壊れています。", _BROKEN_HINT, self.path)
                break
            if at + 16 > n:
                break
            size = struct.unpack_from("<I", buf, at + 8)[0]
            if at + size > n:
                break
            if size < 16:
                raise ConversionError("ログの記録が壊れています。", _BROKEN_HINT, self.path)
            result.append(at)
            pos = at + size
        return np.array(result, np.int64), pos

    def _parse(self, buf, offs, with_data):
        raw = np.frombuffer(buf + b"\0" * 160, np.uint8)

        def gather(at, size):
            return np.lib.stride_tricks.sliding_window_view(raw, size)[at]

        head = gather(offs, _HEAD.itemsize).view(_HEAD).ravel()
        kind, n = head["type"], len(offs)
        body = offs + head["hsize"]
        ts = head["ts"].astype(np.int64)
        out = Batch(np.where(head["tflag"] == 1, ts * 10_000, ts), np.zeros(n, np.uint16),
                    np.zeros(n, np.uint32), np.zeros(n, np.uint8), np.zeros(n, np.uint8),
                    np.zeros(n, np.uint8))
        kinds = {int(k) for k in np.unique(kind)}
        if with_data:
            out.data = np.zeros((n, 64 if kinds & {100, 101} else 8), np.uint8)
        known = np.zeros(n, bool)

        def put(sel, rec, flags, dlc, length, data_at, width):
            known[sel] = True
            out.ch[sel] = rec["ch"]
            out.id[sel] = rec["id"] & 0x1FFFFFFF
            out.flags[sel] = flags | np.where(rec["id"] >> 31, EXT, 0)
            out.dlc[sel] = dlc
            out.length[sel] = length
            if with_data:
                data = gather(data_at, width).copy()
                data[np.arange(width) >= length[:, None]] = 0
                out.data[sel, :width] = data

        for k in kinds:
            sel = np.flatnonzero(kind == k)
            at = body[sel]
            if k in (1, 86):
                r = gather(at, _CAN.itemsize).view(_CAN).ravel()
                rtr = r["flags"] & 0x80 != 0
                put(sel, r, np.where(r["flags"] & 1, TX, 0) | np.where(rtr, RTR, 0), r["dlc"] & 15,
                    np.where(rtr, 0, np.minimum(r["dlc"] & 15, 8)), at + 8, 8)
            elif k == 100:
                r = gather(at, _FD100.itemsize).view(_FD100).ravel()
                f = r["fd"]
                put(sel, r, np.where(r["flags"] & 1, TX, 0) | np.where(r["flags"] & 0x80, RTR, 0)
                    | np.where(f & 1, FD, 0) | np.where(f & 2, BRS, 0) | np.where(f & 4, ESI, 0),
                    r["dlc"] & 15, np.minimum(r["valid"], 64), at + 20, 64)
            elif k == 101:
                r = gather(at, _FD101.itemsize).view(_FD101).ravel()
                f = r["fd"]
                rtr = f & 0x10 != 0
                put(sel, r, np.where(r["dir"], TX, 0) | np.where(rtr, RTR, 0)
                    | np.where(f & 0x1000, FD, 0) | np.where(f & 0x2000, BRS, 0)
                    | np.where(f & 0x4000, ESI, 0),
                    r["dlc"] & 15, np.where(rtr, 0, np.minimum(r["valid"], 64)), at + 40, 64)
            elif k == 73:
                r = gather(at, _ERR73.itemsize).view(_ERR73).ravel()
                put(sel, r, np.full(len(sel), ERR), r["dlc"] & 15,
                    np.minimum(r["dlc"] & 15, 8), at + 24, 8)
            elif k in (2, 104):  # CAN_ERROR / CAN_FD_ERROR_64: チャンネルだけを使う
                known[sel] = True
                width = 2 if k == 2 else 1
                out.ch[sel] = gather(at, 2)[:, :width].astype(np.uint16) @ [1, 256][:width]
                out.flags[sel] = ERR
            else:
                self.skipped[f"BLF オブジェクト {k}"] += len(sel)
        return out if known.all() else out.take(known)


class BlfWriter(LogWriter):
    CONTAINER = 128 * 1024
    BYTES_PER_FRAME = 25

    def __init__(self, path, start_ns):
        self.f = open(path, "wb+")
        self.start_ns = start_ns
        self.shift = 0
        if start_ns is not None:  # ヘッダーは ms 単位なので、端数は各時刻に加える
            self.shift = start_ns % 1_000_000
        self.f.write(b"\0" * 144)
        self.buffer = b""
        self.count, self.uncompressed, self.last = 0, 144, 0
        self.pool = ThreadPoolExecutor(4)

    def write(self, b):
        fl = b.flags
        err = fl & ERR != 0
        fd = (fl & FD != 0) & ~err
        size = np.where(err, 64, np.where(fd, 116, 48))
        at = np.concatenate(([0], np.cumsum(size)))
        out = np.zeros(at[-1], np.uint8)
        ident = b.id | np.where(fl & EXT, 0x80000000, 0).astype(np.uint32)
        direction = np.where(fl & TX, 1, 0) | np.where(fl & RTR, 0x80, 0)

        def put(sel, kind, total, dtype, width, **values):
            if not len(sel):
                return
            head = np.zeros(len(sel), _HEAD)
            head["sig"], head["hsize"], head["hver"] = b"LOBJ", 32, 1
            head["size"], head["type"], head["tflag"] = total, kind, 2
            head["ts"] = np.maximum(b.t[sel] + self.shift, 0)
            body = np.zeros(len(sel), dtype)
            body["ch"], body["id"], body["dlc"] = np.maximum(b.ch[sel], 1), ident[sel], b.dlc[sel]
            for key, value in values.items():
                body[key] = value[sel]
            data = np.zeros((len(sel), total - 32 - dtype.itemsize), np.uint8)
            w = min(width, b.data.shape[1])
            data[:, :w] = b.data[sel, :w]
            rows = np.hstack([head.view(np.uint8).reshape(len(sel), -1),
                              body.view(np.uint8).reshape(len(sel), -1), data])
            out[at[sel][:, None] + np.arange(total)] = rows

        put(np.flatnonzero(~err & ~fd), 1, 48, _CAN, 8, flags=direction)
        put(np.flatnonzero(fd), 100, 116, _FD100, 64, flags=direction, valid=b.length,
            fd=np.where(fl & FD, 1, 0) | np.where(fl & BRS, 2, 0) | np.where(fl & ESI, 4, 0))
        put(np.flatnonzero(err), 73, 64, _ERR73, 8)
        self.count += len(b)
        self.last = max(self.last, int(b.t.max()))
        self.buffer += out.tobytes()
        full = len(self.buffer) // self.CONTAINER * self.CONTAINER
        self._flush(full)

    def _flush(self, size):
        view = memoryview(self.buffer)[:size]
        chunks = [view[i:i + self.CONTAINER] for i in range(0, size, self.CONTAINER)]
        for chunk, packed in zip(chunks, self.pool.map(lambda c: zlib.compress(c, 4), chunks)):
            total = 32 + len(packed)
            self.f.write(struct.pack("<IHHIIH6xI4x", _LOBJ, 16, 1, total, 10, 2, len(chunk)))
            self.f.write(packed)
            self.f.write(b"\0" * (total % 4))
            self.uncompressed += 32 + len(chunk)
        chunks = view = None
        self.buffer = self.buffer[size:]

    def close(self, _report=None):
        self._flush(len(self.buffer))
        size = self.f.tell()
        times = [(0,) * 8] * 2
        if self.start_ns is not None:
            times = []
            for ns in (self.start_ns, self.start_ns + self.last):
                d = ns_to_datetime(ns)
                times.append((d.year, d.month, d.isoweekday() % 7, d.day, d.hour, d.minute,
                              d.second, d.microsecond // 1000))
        self.f.seek(0)
        self.f.write(struct.pack("<4sIBBBBBBBBQQII8H8H", b"LOGG", 144, 5, 0, 0, 0, 2, 6, 8, 1, size,
                                 self.uncompressed, min(self.count, 0xFFFFFFFF), 0,
                                 *times[0], *times[1]))
        self.abort()

    def abort(self):
        self.pool.shutdown()
        self.f.close()
