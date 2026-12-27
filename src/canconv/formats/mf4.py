"""MF4 形式 (ASAM のバスログ) の読み書き。asammdf は読み込みが遅いため、使うときに import する。"""
import io
import os
from datetime import datetime, timezone

import numpy as np

from ..errors import ConversionError
from ..frames import BRS, ERR, ESI, EXT, FD, RTR, TX, Batch
from .base import BATCH_ROWS, LogReader, LogWriter, datetime_to_ns, ns_to_datetime


class Mf4Reader(LogReader):
    KINDS = {"CAN_DataFrame": 0, "CAN_ErrorFrame": ERR, "CAN_RemoteFrame": RTR}

    def __init__(self, path):
        super().__init__(path)
        from asammdf import MDF
        try:
            self.mdf = MDF(path)
        except Exception as e:
            raise ConversionError(f"MF4 を開けません ({type(e).__name__})。",
                                  "拡張子と中身が合っているか確認してください。", path) from e
        start = self.mdf.header.start_time
        if start is not None:
            if start.tzinfo:
                start = start.astimezone().replace(tzinfo=None)
            self.start_ns = datetime_to_ns(start)
        self.groups = []
        for index, group in enumerate(self.mdf.groups):
            names = {c.name for c in group.channels}
            for name, flag in self.KINDS.items():
                if name in names and group.channel_group.cycles_nr:
                    self.groups.append((index, name, flag, group.channel_group.cycles_nr))
        if not self.groups:
            self.close()
            raise ConversionError("MF4 に CAN の生ログが含まれていません。",
                                  "計測済みの信号だけの MF4 には対応していません。", path)
        # 0 から数えるツール (python-can など) の出力は、1 から数える番号に直す
        self.channel_shift = 0
        for index, name, _, _ in self.groups:
            if f"{name}.BusChannel" in {c.name for c in self.mdf.groups[index].channels}:
                values = self.mdf.get(f"{name}.BusChannel", index).samples
                if len(values) and values.min() == 0:
                    self.channel_shift = 1

    def close(self):
        self.mdf.close()

    def estimate_frames(self):
        return sum(g[3] for g in self.groups)

    def batches(self, with_data=True):
        total = max(1, self.estimate_frames())
        streams = [self._stream(*g, with_data) for g in self.groups]
        done = 0
        for batch in merge_streams(streams):
            done += len(batch)
            self.fraction = done / total
            yield batch

    def _stream(self, index, name, flag, count, with_data):
        for offset in range(0, count, BATCH_ROWS):
            sig = self.mdf.get(name, index, record_offset=offset, record_count=BATCH_ROWS)
            rec, n = sig.samples, len(sig.timestamps)
            names = {f.rsplit(".", 1)[-1]: f for f in rec.dtype.names}

            def col(key, default=0):
                return rec[names[key]] if key in names else np.full(n, default)

            raw_id = col("ID").astype(np.int64)
            flags = np.full(n, flag, np.uint8)
            for key, bit in (("IDE", EXT), ("EDL", FD), ("BRS", BRS), ("ESI", ESI), ("Dir", TX)):
                value = col(key)
                on = value == b"Tx" if value.dtype.kind == "S" else value.astype(np.int64) != 0
                flags |= np.where(on, bit, 0).astype(np.uint8)
            flags |= np.where(raw_id >> 31 & 1, EXT, 0).astype(np.uint8)
            length = np.minimum(col("DataLength").astype(np.int64), 64).astype(np.uint8)
            dlc = col("DLC").astype(np.int64)
            if flag & RTR:
                length[:] = 0
            data = None
            if with_data:
                data = np.zeros((n, 64 if n and length.max() > 8 else 8), np.uint8)
                if "DataBytes" in names:
                    source = rec[names["DataBytes"]]
                    source = source.reshape(n, -1)[:, :data.shape[1]]
                    data[:, :source.shape[1]] = source
                    data[np.arange(data.shape[1]) >= length[:, None]] = 0
            yield Batch(np.round(sig.timestamps * 1e9).astype(np.int64),
                        (col("BusChannel", 1).astype(np.int64) + self.channel_shift)
                        .astype(np.uint16),
                        (raw_id & 0x1FFFFFFF).astype(np.uint32), flags,
                        np.clip(dlc, 0, 15).astype(np.uint8), length, data)


def merge_streams(streams):
    """時刻順の複数の Batch 列を、時刻順の 1 本にまとめる。"""
    if len(streams) == 1:
        yield from streams[0]
        return
    heads = [(s, next(s, None)) for s in map(iter, streams)]
    heads = [(s, b.sorted()) for s, b in heads if b is not None]
    while heads:
        limit = min(b.t[-1] for _, b in heads)
        ready, rest = [], []
        for s, b in heads:
            cut = int(np.searchsorted(b.t, limit, "right"))
            if cut:
                ready.append(b.take(slice(0, cut)))
            b = b.take(slice(cut, None)) if cut < len(b) else next(s, None)
            if b is not None:
                rest.append((s, b.sorted()))
        yield Batch.concat(ready).sorted()
        heads = rest


class Mf4Writer(LogWriter):
    """ASAM のバスログ形式で書き出す。チャンネル番号は 1 から数える。"""

    KINDS = ("CAN_DataFrame", "CAN_ErrorFrame", "CAN_RemoteFrame")
    BYTES_PER_FRAME = 120
    WRITE_SHARE = 0.8  # 最後の保存にも時間がかかる

    def __init__(self, path, start_ns):
        from asammdf import MDF, Signal
        from asammdf.blocks.v4_blocks import SourceInformation
        from asammdf.blocks import v4_constants as v4c
        self.path = path
        self.mdf = MDF(version="4.10", temporary_folder=os.path.dirname(path))
        self.mdf.header.start_time = (ns_to_datetime(start_ns).astimezone() if start_ns is not None
                                      else datetime(1970, 1, 1, tzinfo=timezone.utc))
        self.shift = (start_ns or 0) % 1000
        self.out, self.count = None, 0
        self.dtypes = []
        for name in self.KINDS:
            columns = [("BusChannel", "<u1"), ("ID", "<u4"), ("IDE", "<u1"), ("DLC", "<u1"),
                       ("DataLength", "<u1")]
            if name != "CAN_RemoteFrame":
                columns.append(("DataBytes", "(64,)u1"))
            columns.append(("Dir", "<u1"))
            if name != "CAN_RemoteFrame":
                columns += [("EDL", "<u1"), ("BRS", "<u1"), ("ESI", "<u1")]
            dtype = np.dtype([(f"{name}.{c}", t) for c, t in columns])
            self.dtypes.append(dtype)
            self.mdf.append(Signal(
                name=name, samples=np.array([], dtype), timestamps=np.array([], "<f8"),
                source=SourceInformation(source_type=v4c.SOURCE_BUS, bus_type=v4c.BUS_TYPE_CAN)))

    def write(self, b):
        fl = b.flags
        self.count += len(b)
        groups = np.where(fl & ERR, 1, np.where(fl & RTR, 2, 0))
        for index, name in enumerate(self.KINDS):
            sel = np.flatnonzero(groups == index)
            if not len(sel):
                continue
            rec = np.zeros(len(sel), self.dtypes[index])
            values = {"BusChannel": b.ch, "ID": b.id, "IDE": fl & EXT, "DLC": b.dlc,
                      "DataLength": b.length, "Dir": (fl & TX) // TX, "EDL": (fl & FD) // FD,
                      "BRS": (fl & BRS) // BRS, "ESI": (fl & ESI) // ESI}
            for key, value in values.items():
                if f"{name}.{key}" in rec.dtype.names:
                    rec[f"{name}.{key}"] = value[sel]
            if f"{name}.DataBytes" in rec.dtype.names:
                rec[f"{name}.DataBytes"][:, :b.data.shape[1]] = b.data[sel]
            self.mdf.extend(index, [((b.t[sel] + self.shift) / 1e9, None), (rec, None)])

    def close(self, report=None):
        # 保存には時間がかかるため、書き込みのたびに進捗を伝え、中止できるようにする
        self.out = _ReportingFile(self.path, report, self.count * 20 + 1)
        self.mdf.save(self.out, compression=1)
        self.abort()

    def abort(self):
        if self.out:
            self.out.close()
        self.mdf.close()


class _ReportingFile(io.FileIO):
    def __init__(self, path, report, expected):
        super().__init__(path, "wb+")
        self.report, self.expected, self.written = report, expected, 0

    def write(self, data):
        self.written += len(data)
        if self.report:
            self.report(min(0.99, self.written / self.expected))
        return super().write(data)
