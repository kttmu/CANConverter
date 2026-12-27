"""デコードと表の出力 (ACC, OUT, FMT.3)。"""
import gc
import os
import struct
import threading
import tracemalloc
import weakref

import can
import numpy as np
import openpyxl
import pandas as pd
import pytest
from conftest import START, convert, make_messages, write_blf, zone_shift
from scipy.io import loadmat

from canconv import (Cancelled, ConversionError, Converter, DbcConflictError, Options, layouts, output,
                     tables)
from canconv.formats import BlfReader, BlfWriter, open_log


def read(path):
    return pd.read_csv(path)


def expected_engine(data):
    """DBC の定義から手計算した値。変換本体のコードは使わない。"""
    bits = int.from_bytes(data, "big")
    torque = bits >> (64 - 24 - 12 - 8 + 8) & 0xFFF  # 31|12@0: バイト 3 の最上位から 12 ビット
    return {
        "Speed": int.from_bytes(data[:2], "little") * 0.01,
        "Temp": struct.unpack("b", data[2:3])[0] - 40,
        "Torque": (torque - 4096 if torque & 0x800 else torque) * 0.5 + 10,
        "Engine.Status": data[6],
    }


def test_every_frame_matches_hand_calculation(tmp_path, log, dbc, messages):
    r = convert(log, tmp_path / "o.csv", Options([dbc], axis="all"))
    df = read(tmp_path / "o" / "Engine.csv")
    frames = [m for m in messages if m.arbitration_id == 256 and not m.is_extended_id]
    assert len(df) == len(frames) == 80
    for row, m in zip(df.to_dict("records"), frames):
        e = expected_engine(bytes(m.data))
        assert row["time"] == pytest.approx(m.timestamp - START, abs=1e-5)
        for name, value in e.items():
            assert row[name.split(".")[-1]] == pytest.approx(value, rel=1e-9)
    assert r.written_frames == r.total_frames == 400 and r.status == "成功"


def test_matches_asammdf(tmp_path, log, dbc):
    """別の実装 (asammdf と canmatrix) と突き合わせる。"""
    from asammdf import MDF
    mf4 = convert(log, tmp_path / "o.mf4").outputs[0]
    convert(log, tmp_path / "o.csv", Options([dbc], axis="all"))
    mine = {}
    for file in (tmp_path / "o").iterdir():
        df = read(file)
        for name in df.columns[1:]:
            mine.setdefault(name, []).append(df[["time", name]].dropna())
    checked = set()
    with MDF(mf4) as mdf:
        ref = mdf.extract_bus_logging({"CAN": [(dbc, 0)]})
        for name, places in ref.channels_db.items():
            if name not in mine or len(mine[name]) > 1:
                continue
            sig = ref.get(name, *places[0])
            if sig.samples.ndim > 1:  # asammdf は 9 バイトにまたがる信号を数値にできない
                assert name == "Long"
                continue
            np.testing.assert_allclose(mine[name][0]["time"], sig.timestamps, atol=1e-9)
            np.testing.assert_allclose(mine[name][0][name], sig.samples.astype(float), rtol=1e-6)
            checked.add(name)
        ref.close()
    assert checked >= {"Speed", "Temp", "Torque", "Pressure", "Real", "Mode", "InA", "InB",
                       "ExtValue", "Tail"}


def test_multiplexed_signals(tmp_path, log, dbc, messages):
    convert(log, tmp_path / "o.csv", Options([dbc], axis="all"))
    df = read(tmp_path / "o" / "Mux.csv")
    for row, m in zip(df.itertuples(), [m for m in messages if m.arbitration_id == 258]):
        d = bytes(m.data)
        if d[0] == 0:
            assert row.InA == int.from_bytes(d[1:3], "little") and np.isnan(row.InB)
        else:
            assert row.InB == 2 * int.from_bytes(d[1:3], "little", signed=True)
            assert np.isnan(row.InA)


def test_signal_over_nine_bytes(tmp_path, log, dbc, messages):
    convert(log, tmp_path / "o.csv", Options([dbc], axis="all"))
    df = read(tmp_path / "o" / "Wide.csv")
    for row, m in zip(df.itertuples(), [m for m in messages if m.arbitration_id == 512]):
        value = int.from_bytes(m.data, "little") >> 4 & (1 << 64) - 1
        assert row.Long == pytest.approx(float(value)) and row.Tail == m.data[63]


@pytest.mark.parametrize("ext", ("asc", "blf", "mf4"))
@pytest.mark.parametrize("cells", (4_000_000, 60))
def test_periodic_holds_last_value(tmp_path, log, dbc, messages, ext, cells, monkeypatch):
    """各時刻に、その時刻までに受信した最後の値が入る。末尾の値も残る。"""
    monkeypatch.setattr(layouts, "CELL_LIMIT", cells)
    source = log if ext == "blf" else convert(log, tmp_path / f"s.{ext}").outputs[0]
    r = convert(source, tmp_path / "o.csv", Options([dbc], period_ms=7))
    df = read(r.outputs[0])
    assert list(df.columns).count("time") == 1 and df.columns[0] == "time"
    assert df.columns.is_unique
    np.testing.assert_allclose(df.time, np.arange(len(df)) * 0.007, atol=1e-12)
    reader = open_log(source)
    times = np.concatenate([b.t for b in reader.batches()])
    reader.close()
    # 最後のフレームを含む、最初の格子点で終わる
    assert round(df.time.iloc[-2] * 1e9) < times[-1] <= round(df.time.iloc[-1] * 1e9)
    engine = [(at, expected_engine(bytes(m.data))) for at, m in zip(times, messages)
              if m.arbitration_id == 256 and not m.is_extended_id]
    for t, speed, status in zip(df.time, df["Speed"], df["Engine.Status"]):
        last = [e for at, e in engine if at <= round(t * 1e9)][-1]
        assert speed == pytest.approx(last["Speed"]) and status == last["Engine.Status"]
    # 最初の受信 (0.01 秒の Brake) より前は空欄
    assert np.isnan(df["Pressure"].iloc[0]) and not np.isnan(df["Pressure"].iloc[2])


@pytest.mark.parametrize("hold", (True, False))
def test_merged_all_times(tmp_path, log, dbc, hold, monkeypatch):
    monkeypatch.setattr(layouts, "CELL_LIMIT", 300)
    r = convert(log, tmp_path / "o.csv", Options([dbc], axis="all", layout="merged", hold=hold))
    df = read(r.outputs[0])
    assert len(df) == 400
    assert df["Speed"].notna().sum() == (400 if hold else 80)
    assert df["Pressure"].notna().sum() == (399 if hold else 80)


@pytest.mark.parametrize("count", (1, 3))
def test_very_short_log(tmp_path, dbc, count):
    path = write_blf(tmp_path / "s.blf", make_messages(count, step=0.001))
    df = read(convert(path, tmp_path / "o.csv", Options([dbc])).outputs[0])
    assert len(df) >= 1 and df["Speed"].notna().iloc[-1]


def test_standard_and_extended_ids_are_separate(tmp_path, log, dbc, messages):
    convert(log, tmp_path / "o.csv", Options([dbc], axis="all"))
    df = read(tmp_path / "o" / "ExtEngine.csv")
    want = [int.from_bytes(m.data[:4], "little") for m in messages if m.is_extended_id]
    assert df["ExtValue"].tolist() == want


def two_channels(tmp_path):
    """CH1 は main、CH2 は other の定義に従うログ。"""
    ms = []
    for i in range(40):
        ms.append(can.Message(timestamp=START + i * .01, channel=i % 2, arbitration_id=256,
                              is_extended_id=False, data=[i, 0, 0, 0, 0, 0, 0, 0]))
    ms.append(can.Message(timestamp=START + 1, channel=1, arbitration_id=700,
                          is_extended_id=False, data=[9] + [0] * 7))
    ms.append(can.Message(timestamp=START + 1, channel=0, arbitration_id=257,
                          is_extended_id=False, data=[0] * 8))
    return write_blf(tmp_path / "two.blf", ms)


def test_conflicting_dbcs_need_an_assignment(tmp_path, dbc, other_dbc):
    path = two_channels(tmp_path)
    with pytest.raises(DbcConflictError) as e:
        convert(path, tmp_path / "o.csv", Options([dbc, other_dbc]))
    assert "0x100" in str(e.value) and "main.dbc" in str(e.value) and "other.dbc" in str(e.value)
    assert not (tmp_path / "o.csv").exists()
    assert {c: p for c, (p, _) in Converter(Options([dbc, other_dbc]))
            .suggest_assignment(path).items()} == \
        {1: dbc, 2: other_dbc}
    for options, assign in ((Options([dbc, other_dbc], {1: [dbc], 2: [other_dbc]}), False),
                              (Options([dbc, other_dbc]), True)):
        r = convert(path, tmp_path / "o.csv", options, assign=assign)
        df = read(r.outputs[0])
        assert df["Speed"].iloc[-1] == pytest.approx(0.38) and df["Angle"].iloc[-1] == 39
        assert r.coverage == {1: (2, 2), 2: (2, 2)}


def test_same_message_on_two_channels(tmp_path, dbc):
    df = read(convert(two_channels(tmp_path), tmp_path / "o.csv", Options([dbc])).outputs[0])
    assert df["CH1.Engine.Speed"].iloc[-1] == pytest.approx(0.38)
    assert df["CH2.Engine.Speed"].iloc[-1] == pytest.approx(0.39)


def test_frame_accounting(tmp_path, dbc):
    path = write_blf(tmp_path / "a.blf", make_messages(50) + [
        can.Message(timestamp=START + 1, channel=0, arbitration_id=0x7AB, is_extended_id=False),
        can.Message(timestamp=START + 1, channel=0, arbitration_id=257, is_extended_id=False,
                    data=[1, 2]),
        can.Message(timestamp=START + 1, channel=0, is_error_frame=True),
        can.Message(timestamp=START + 1, channel=0, arbitration_id=5, is_remote_frame=True)])
    for options in (Options([dbc]), Options([dbc], axis="all")):
        r = convert(path, tmp_path / "o.csv", options)
        assert (r.total_frames, r.written_frames, r.undefined_frames, r.decode_failures,
                r.error_frames, r.remote_frames) == (54, 50, 1, 1, 1, 1)
        assert r.undefined_ids == {(1, 0x7AB): 1} and r.status == "警告あり"
        assert "0x7AB" in r.summary() and "2/2" not in r.summary()


def id_list(path, values, header="ID"):
    book = openpyxl.Workbook()
    for v in [header, *values]:
        book.active.append([v])
    book.save(path)
    return str(path)


def test_id_filter(tmp_path, log, dbc):
    xlsx = id_list(tmp_path / "ids.xlsx", ["0x101", None, 258])
    r = convert(log, tmp_path / "o.csv", Options([dbc], id_list=xlsx))
    assert list(read(r.outputs[0]).columns) == \
        ["time", "Pressure", "Real", "Brake.Status", "InA", "InB", "Mode"]
    assert (r.written_frames, r.excluded_frames) == (160, 240)
    r = convert(log, tmp_path / "small.asc", Options(id_list=xlsx))
    assert r.written_frames == 160
    bad = id_list(tmp_path / "bad.xlsx", [1, "0xZZ", "abc", 1.5])
    with pytest.raises(ConversionError) as e:
        convert(log, tmp_path / "x.csv", Options([dbc], id_list=bad))
    for text in ("3 行目: 0xZZ", "4 行目: abc", "5 行目: 1.5"):
        assert text in str(e.value)


def test_mat(tmp_path, log, dbc, monkeypatch):
    csv = read(convert(log, tmp_path / "o.csv", Options([dbc])).outputs[0])
    for name, size in (("mem", 128 << 20), ("disk", 64)):
        real = tables.MatTable.__init__

        def small(self, *a, _s=size, _real=real, **k):
            k["buffer_bytes"] = _s
            _real(self, *a, **k)
        with monkeypatch.context() as m:
            m.setattr(tables.MatTable, "__init__", small)
            mat = loadmat(convert(log, tmp_path / f"{name}.mat", Options([dbc])).outputs[0])
        names = {str(b[0]): str(a[0]) for a, b in mat["signal_names"]}
        assert names["Engine.Status"] == "Engine_Status" and len(names) == len(csv.columns) - 1
        np.testing.assert_allclose(mat["time"].ravel(), csv.time)
        for signal, variable in names.items():
            np.testing.assert_allclose(mat[variable].ravel(), csv[signal], rtol=1e-12)
    assert np.isnan(mat["Pressure"][0, 0])


def test_mat_is_split_below_the_format_limit(tmp_path, log, dbc, monkeypatch):
    monkeypatch.setattr(tables.MatTable, "ROW_LIMIT", 15)
    r = convert(log, tmp_path / "o.mat", Options([dbc]))
    assert len(r.outputs) == 3 and any("分割" in n for n in r.notes)
    assert np.concatenate([loadmat(p)["time"] for p in r.outputs]).size == 41


def test_csv_split(tmp_path, log, dbc):
    r = convert(log, tmp_path / "o.csv", Options([dbc], max_rows=20))
    assert [os.path.basename(p) for p in r.outputs] == \
        ["o_part1.csv", "o_part2.csv", "o_part3.csv"]
    assert [len(read(p)) for p in r.outputs] == [20, 20, 1]


def test_bom_and_existing_files(tmp_path, log, dbc):
    first = convert(log, tmp_path / "o.csv", Options([dbc])).outputs[0]
    assert open(first, "rb").read(3) == b"\xef\xbb\xbf"
    second = convert(log, tmp_path / "o.csv", Options([dbc])).outputs[0]
    assert os.path.basename(second) == "o (2).csv"
    again = convert(log, tmp_path / "o.csv", Options([dbc], on_exists="overwrite")).outputs[0]
    assert again == first
    with pytest.raises(ConversionError, match="同じ名前"):
        convert(log, tmp_path / "o.csv", Options([dbc], on_exists="abort"))


def test_input_is_never_overwritten(tmp_path, log):
    before = open(log, "rb").read()
    with pytest.raises(ConversionError, match="入力ファイルと同じ"):
        convert(log, log, Options(on_exists="overwrite"))
    assert open(log, "rb").read() == before


def test_errors_and_cancel_leave_nothing(tmp_path, log, dbc, monkeypatch):
    broken = tmp_path / "broken.dbc"
    broken.write_text("BO_ this is not a dbc")
    with pytest.raises(ConversionError, match="broken.dbc"):
        convert(log, tmp_path / "o.csv", Options([str(broken)]))
    with pytest.raises(ConversionError, match="DBC が指定"):
        convert(log, tmp_path / "o.csv")
    before = sorted(p.name for p in tmp_path.iterdir())
    for name in ("o.csv", "o.mat", "o.asc", "o.mf4"):
        stop = threading.Event()

        def progress(f):
            if f > 0.2:
                stop.set()
        with pytest.raises(Cancelled):
            convert(log, tmp_path / name, Options([dbc]), progress=progress, stop=stop)

    def full(self, block):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(tables.CsvTable, "write", full)
    with pytest.raises(ConversionError, match="空き容量がなくなりました"):
        convert(log, tmp_path / "o.csv", Options([dbc]))
    assert sorted(p.name for p in tmp_path.iterdir()) == before


@pytest.mark.parametrize("ext", ("mf4", "mat"))
def test_cancel_while_finishing(tmp_path, log, dbc, ext):
    """最後の保存の途中でも中止でき、作業ファイルが残らない。"""
    before = sorted(p.name for p in tmp_path.iterdir())
    stop, seen = threading.Event(), []

    def progress(f):
        seen.append(f)
        if f > 0.82:
            stop.set()
    with pytest.raises(Cancelled):
        convert(log, tmp_path / f"o.{ext}", Options([dbc]), progress=progress, stop=stop)
    assert seen[-1] < 1 and sorted(p.name for p in tmp_path.iterdir()) == before


def test_decode_releases_memory_immediately(dbc):
    """循環参照があると、長いログでメモリが増え続ける。"""
    from canconv.dbc import DbcFile
    decoder = DbcFile(dbc).messages[258, False]
    data = np.zeros((10, 8), np.uint8)
    alive = weakref.ref(data)
    gc.disable()
    try:
        decoder.decode(data, np.full(10, 8))
        del data
        assert alive() is None
    finally:
        gc.enable()


def test_fill_forward_does_not_leak():
    values = np.random.default_rng(0).random((40, 50))
    values[::3] = np.nan
    layouts._fill_forward(values, values[1])
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for _ in range(300):
            layouts._fill_forward(values, values[1])
        assert tracemalloc.get_traced_memory()[0] - before < 500_000
    finally:
        tracemalloc.stop()


def test_low_space_warning(tmp_path, log, dbc, monkeypatch):
    monkeypatch.setattr(output.shutil, "disk_usage", lambda p: type("U", (), {"free": 10}))
    r = convert(log, tmp_path / "o.csv", Options([dbc]))
    assert any("空き容量" in w for w in r.warnings)
    with pytest.raises(Cancelled):
        convert(log, tmp_path / "p.csv", Options([dbc]), space=False)


@pytest.mark.parametrize("period", (0.5, 10_001))
def test_period_range(tmp_path, log, dbc, period):
    with pytest.raises(ConversionError, match="周期"):
        convert(log, tmp_path / "o.csv", Options([dbc], period_ms=period))


# ---------------------------------------------------------------- リストファイル
def write_list(path, lines, encoding="utf-8"):
    path.write_bytes("\r\n".join(lines).encode(encoding))
    return str(path)


@pytest.mark.parametrize("options", ({}, {"axis": "all"}, {"axis": "all", "layout": "merged"}))
@pytest.mark.parametrize("dated", (True, False))
def test_joined_equals_whole(tmp_path, dbc, options, dated):
    """分割したログの結合結果が、分割前の変換結果と一致する (つなぎ方 1 と 2)。"""
    folder = tmp_path / "日本語 フォルダー"
    folder.mkdir()
    whole = str(folder / "whole.blf")
    batch = next(BlfReader(write_blf(tmp_path / "s.blf", make_messages(400))).batches())
    start = round(START * 1000) * 1_000_000 if dated else None

    def save(path, part):
        piece = batch.take(part)
        w = BlfWriter(path, start and start + int(piece.t[0]))
        if dated:  # 各ファイルの時刻は、それぞれの記録開始から数える
            piece.t = piece.t - piece.t[0]
        w.write(piece)
        w.close()
    save(whole, slice(None))
    save(folder / "p 1.blf", slice(0, 130))
    save(folder / "p2.blf", slice(130, None))
    listing = write_list(folder / "走行.txt", ["# 走行", "", '"p 1.blf"', str(folder / "p2.blf")],
                         "cp932" if dated else "utf-8-sig")
    a = convert(whole, tmp_path / "a" / "x.csv", Options([dbc], **options))
    b = convert(listing, tmp_path / "b" / "x.csv", Options([dbc], **options))
    assert len(a.outputs) == len(b.outputs) and b.total_frames == 400
    for p, q in zip(a.outputs, b.outputs):
        x, y = read(p), read(q)
        assert list(x.columns) == list(y.columns)
        np.testing.assert_allclose(x, y, rtol=1e-12, atol=1e-9)
    assert b.joins[1][2] == ("記録開始日時の差でつなぐ" if dated else "ファイル内の時刻をそのまま使う")


def test_unknown_gap_is_appended_with_warning(tmp_path, dbc):
    write_blf(tmp_path / "p1.blf", make_messages(100, start=0.0))
    write_blf(tmp_path / "p2.blf", make_messages(100, start=0.0))
    listing = write_list(tmp_path / "l.txt", ["p1.blf", "p2.blf"])
    r = convert(listing, tmp_path / "o.csv", Options([dbc]))
    assert any("空白時間は不明" in w for w in r.warnings) and r.joins[1][3] is None
    df = read(r.outputs[0])
    assert df.time.is_monotonic_increasing and df.time.iloc[-1] == pytest.approx(2.0)


def test_long_gap_is_not_held(tmp_path, dbc):
    write_blf(tmp_path / "p1.blf", make_messages(100))
    write_blf(tmp_path / "p2.blf", make_messages(100, start=START + 5))
    listing = write_list(tmp_path / "l.txt", ["p1.blf", "p2.blf"])
    df = read(convert(listing, tmp_path / "o.csv", Options([dbc])).outputs[0])
    inside = df[(df.time > 1.0) & (df.time < 5.0)]
    assert len(inside) >= 39 and inside.drop(columns="time").isna().all().all()
    assert df[df.time >= 5.1]["Speed"].notna().all()
    back = write_list(tmp_path / "back.txt", ["p2.blf", "p1.blf"])
    with pytest.raises(ConversionError, match="順序が逆"):
        convert(back, tmp_path / "o.csv", Options([dbc]))


def test_list_errors_show_line_numbers(tmp_path, log):
    listing = write_list(tmp_path / "l.txt", ["drive.blf", "#x", "none.blf", "a.csv", "DRIVE.BLF"
                                              if os.name == "nt" else "drive.blf"])
    with pytest.raises(ConversionError) as e:
        convert(listing, tmp_path / "o.asc")
    for text in ("3 行目: ファイルが見つかりません", "4 行目: 対応していない形式",
                 "5 行目: 1 行目と同じ"):
        assert text in str(e.value)


def test_list_to_one_log(tmp_path):
    ms = make_messages(100)
    write_blf(tmp_path / "p1.blf", ms[:50])
    write_blf(tmp_path / "p2.blf", ms[50:])
    listing = write_list(tmp_path / "l.txt", ["p1.blf", "p2.blf"])
    out = convert(listing, tmp_path / "o.asc").outputs[0]
    back = list(can.ASCReader(out, relative_timestamp=False))
    shift = zone_shift(ms[0].timestamp, back[0].timestamp)
    assert [round(m.timestamp - shift, 2) for m in back] == [round(m.timestamp, 2) for m in ms]


def test_no_network(tmp_path, log, dbc, monkeypatch):
    import socket

    def refuse(*a, **k):
        raise AssertionError("外部へ通信しようとした")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    converter = Converter(Options([dbc]))
    assert converter.convert(log, tmp_path / "o.csv").total_frames == 400
