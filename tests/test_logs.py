"""ログ形式どうしの変換 (FMT.1, FMT.2)。"""
import itertools
import os
import struct

import can
import numpy as np
import pytest
from conftest import START, convert, make_messages, write_blf, zone_shift

from canconv import ConversionError
from canconv.frames import Batch, keys_of
from canconv.formats import BlfReader, open_log

EXTS = ("asc", "blf", "mf4")


def everything():
    ms = make_messages(60)
    t = ms[-1].timestamp
    return ms + [
        can.Message(timestamp=t + .1, channel=3, arbitration_id=0x55, is_extended_id=False,
                    is_remote_frame=True, dlc=4),
        can.Message(timestamp=t + .2, channel=1, is_error_frame=True, is_extended_id=False),
        can.Message(timestamp=t + .3, channel=1, arbitration_id=0x1ABCDEF, data=b"", is_fd=True),
        can.Message(timestamp=t + .4, channel=1, arbitration_id=1, is_extended_id=False, data=b""),
    ]


def load(path):
    r = open_log(str(path))
    try:
        return r.start_ns, Batch.concat(list(r.batches())).sorted()
    finally:
        r.close()


def assert_same(a, b):
    (start_a, x), (start_b, y) = a, b
    assert abs((start_a + x.t[0]) - (start_b + y.t[0])) <= 1_000_000
    assert np.abs((x.t - x.t[0]) - (y.t - y.t[0])).max() <= 10_000
    for name in ("ch", "id", "flags", "dlc", "length"):
        np.testing.assert_array_equal(getattr(x, name), getattr(y, name), name)
    width = max(x.data.shape[1], y.data.shape[1])
    np.testing.assert_array_equal(*(np.pad(d, ((0, 0), (0, width - d.shape[1])))
                                    for d in (x.data, y.data)))


@pytest.mark.parametrize("src,dst", list(itertools.permutations(EXTS, 2)))
def test_round_trip(tmp_path, src, dst):
    blf = write_blf(tmp_path / "a.blf", everything())
    first = blf
    if src != "blf":
        first = convert(blf, tmp_path / f"b.{src}").outputs[0]
    result = convert(first, tmp_path / f"c.{dst}")
    assert result.written_frames == result.total_frames == 64
    assert_same(load(blf), load(result.outputs[0]))


@pytest.mark.parametrize("ext", ("asc", "blf"))
def test_python_can_reads_our_output(tmp_path, ext):
    source = everything()
    first = convert(write_blf(tmp_path / "a.blf", source), tmp_path / "a.mf4").outputs[0]
    out = convert(first, tmp_path / f"b.{ext}").outputs[0]
    kwargs = {"relative_timestamp": False} if ext == "asc" else {}
    back = list(can.LogReader(out, **kwargs))
    assert len(back) == len(source)
    shift = zone_shift(source[0].timestamp, back[0].timestamp)
    for m, n in zip(source, back):
        assert abs(m.timestamp + shift - n.timestamp) < 0.001
        assert (m.channel, m.is_rx, m.is_fd, m.is_error_frame) == \
            (n.channel, n.is_rx, n.is_fd, n.is_error_frame)
        if not m.is_error_frame and len(m.data):
            assert m.arbitration_id == n.arbitration_id and bytes(m.data) == bytes(n.data)


@pytest.mark.parametrize("ext", EXTS)
def test_we_read_python_can_output(tmp_path, ext):
    source = everything()
    path = str(tmp_path / f"a.{ext}")
    with can.Logger(path) as w:
        for m in source:
            w.on_message_received(m)
    _, batch = load(path)
    assert batch.ch.tolist() == [m.channel + 1 for m in source]
    good = [i for i, m in enumerate(source) if not m.is_error_frame]
    assert batch.id[good].tolist() == [source[i].arbitration_id for i in good]
    assert [bytes(batch.data[i, :batch.length[i]]) for i in good] == \
        [bytes(source[i].data) for i in good]


def test_uppercase_extension(tmp_path, log):
    asc = convert(log, tmp_path / "x.asc").outputs[0]
    upper = tmp_path / "UP.ASC"
    os.rename(asc, upper)
    assert convert(str(upper), tmp_path / "y.BLF").total_frames == 400


def test_unknown_start_stays_unknown(tmp_path):
    blf = write_blf(tmp_path / "a.blf", make_messages(50, start=0.0))
    path = blf
    for ext in ("asc", "mf4", "blf"):
        path = convert(path, tmp_path / f"b.{ext}").outputs[0]
        start, batch = load(path)
        assert start is None and batch.t[0] == 0


def test_fd64_object_and_unaligned_records(tmp_path):
    """Vector 製の記録で使われる種類 101 と、4 の倍数でない長さの記録を読む。"""
    def obj(kind, body, ts):
        size = 32 + len(body)
        return struct.pack("<4sHHIIIHHQ", b"LOBJ", 32, 1, size, kind, 2, 0, 0, ts) + body

    def fd(ts, n):
        head = struct.pack("<BBBBIIIIIIIHBBI", 2, 9, n, 0, 0x123, 0, 0x7000, 0, 0, 0, 0, 0, 1, 0, 0)
        return obj(101, head + bytes(range(n)), ts)
    body = fd(10, 5) + obj(115, b"LOBJ", 15) + fd(20, 11) + fd(30, 12)
    path = tmp_path / "v.blf"
    box = struct.pack("<4sHHIIH6xI4x", b"LOBJ", 16, 1, 32 + len(body), 10, 0, len(body)) + body
    path.write_bytes(struct.pack("<4sI", b"LOGG", 144).ljust(144, b"\0") + box)
    reader = BlfReader(str(path))
    batch = Batch.concat(list(reader.batches()))
    assert batch.t.tolist() == [10, 20, 30] and batch.length.tolist() == [5, 11, 12]
    assert bytes(batch.data[1, :11]) == bytes(range(11)) and not batch.data[1, 11:].any()
    assert batch.flags.tolist() == [2 | 4 | 8 | 64] * 3 and set(batch.ch) == {2}
    assert reader.skipped == {"BLF オブジェクト 115": 1}


def test_objects_across_containers(tmp_path):
    many = make_messages(9000, step=0.001)
    path = write_blf(tmp_path / "big.blf", many)
    BlfReader.GROUP, old = 1, BlfReader.GROUP
    try:
        _, batch = load(path)
    finally:
        BlfReader.GROUP = old
    assert len(batch) == 9000
    assert [bytes(batch.data[i, :batch.length[i]]) for i in range(9000)] == \
        [bytes(m.data) for m in many]


def test_vector_style_asc(tmp_path):
    p = tmp_path / "v.asc"
    p.write_text("""date Tue Mar 4 05:06:07.250 pm 2025
base hex  timestamps absolute
internal events logged
// version 9.0.0
Begin Triggerblock Tue Mar 4 05:06:07.250 pm 2025
   0.000000 Start of measurement
   0.010000 1  100             Rx   d 2 0A FF  Length = 0 BitCount = 0
   0.020000 CANFD   2 Tx        200  Name                             1 0 9 12 00 01 02 03 04 05 06 07 08 09 0A 0B   0    0   303000        0
   0.030000 1  Statistic: D 0 R 0
   0.040000 2  ErrorFrame	ECC: 10100010
   0.050000 1  18FF0001x       Rx   r
""")
    reader = open_log(str(p))
    batch = Batch.concat(list(reader.batches()))
    assert batch.t.tolist() == [10_000_000, 20_000_000, 40_000_000, 50_000_000]
    assert batch.id.tolist() == [0x100, 0x200, 0, 0x18FF0001]
    assert batch.flags.tolist() == [0, 2 | 4 | 64, 32, 1 | 16]
    assert batch.length.tolist() == [2, 12, 0, 0]
    assert reader.start_ns % 86400_000_000_000 == ((17 * 60 + 6) * 60 + 7) * 10**9 + 250_000_000


def test_wrong_content_and_broken_logs(tmp_path, log):
    bad = tmp_path / "bad.blf"
    bad.write_bytes(b"not a blf" * 20)
    with pytest.raises(ConversionError, match="BLF 形式"):
        convert(str(bad), tmp_path / "o.asc")
    whole = open(log, "rb").read()
    bad.write_bytes(whole[:-50])
    with pytest.raises(ConversionError, match="途中で切れて"):
        convert(str(bad), tmp_path / "o.asc")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bad.blf", "drive.blf"]


def test_same_format_needs_a_reason(tmp_path, log):
    with pytest.raises(ConversionError, match="同じ形式"):
        convert(log, tmp_path / "o.blf")


def test_split_key_matches():
    from canconv.frames import split_key
    b = Batch(np.zeros(2, np.int64), np.array([3, 1], np.uint16), np.array([256, 256], np.uint32),
              np.array([1, 0], np.uint8), np.zeros(2, np.uint8), np.zeros(2, np.uint8))
    assert [split_key(k) for k in keys_of(b)] == [(3, 256, True), (1, 256, False)]
    assert START
