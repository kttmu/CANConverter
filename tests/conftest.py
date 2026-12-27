import random
import struct
import sys
from datetime import datetime
from pathlib import Path

import can
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from canconv import Converter, Listener  # noqa: E402

START = datetime(2025, 3, 4, 5, 6, 7, 5000).timestamp()  # ミリ秒が 005 の日時

HEAD = 'VERSION ""\n\nNS_ :\n\nBS_:\n\nBU_: E\n\n'
MAIN = HEAD + '''BO_ 256 Engine: 8 E
 SG_ Speed : 0|16@1+ (0.01,0) [0|0] "km/h" E
 SG_ Temp : 16|8@1- (1,-40) [0|0] "" E
 SG_ Torque : 31|12@0- (0.5,10) [0|0] "" E
 SG_ Status : 48|8@1+ (1,0) [0|0] "" E

BO_ 257 Brake: 8 E
 SG_ Pressure : 7|16@0+ (0.1,0) [0|0] "" E
 SG_ Status : 16|8@1+ (1,0) [0|0] "" E
 SG_ Real : 32|32@1- (1,0) [0|0] "" E

BO_ 258 Mux: 8 E
 SG_ Mode M : 0|8@1+ (1,0) [0|0] "" E
 SG_ InA m0 : 8|16@1+ (1,0) [0|0] "" E
 SG_ InB m1 : 8|16@1- (2,0) [0|0] "" E

BO_ 2147483904 ExtEngine: 8 E
 SG_ ExtValue : 0|32@1+ (1,0) [0|0] "" E

BO_ 512 Wide: 64 E
 SG_ Long : 4|64@1+ (1,0) [0|0] "" E
 SG_ Tail : 504|8@1+ (1,0) [0|0] "" E

SIG_VALTYPE_ 257 Real : 1;
'''
# 同じ ID 256 を、別の意味で定義した DBC
OTHER = HEAD + '''BO_ 256 Door: 8 E
 SG_ Angle : 0|8@1+ (1,0) [0|0] "" E

BO_ 700 OnlyOther: 8 E
 SG_ Lamp : 0|8@1+ (1,0) [0|0] "" E
'''


def make_messages(n=400, start=START, step=0.01):
    """決まった乱数で、すべての種類のメッセージを順に作る。"""
    rnd = random.Random(1)
    out = []
    for i in range(n):
        kind, t = i % 5, start + i * step
        base = dict(timestamp=t, channel=0, is_extended_id=False)
        if kind == 0:
            m = can.Message(arbitration_id=256, data=rnd.randbytes(8), **base)
        elif kind == 1:
            m = can.Message(arbitration_id=257, is_rx=False, data=rnd.randbytes(4)
                            + struct.pack("<f", rnd.uniform(-9, 9)), **base)
        elif kind == 2:
            m = can.Message(arbitration_id=258, data=bytes([i // 5 % 2]) + rnd.randbytes(7), **base)
        elif kind == 3:
            base["is_extended_id"] = True
            m = can.Message(arbitration_id=256, data=rnd.randbytes(8), **base)
        else:
            m = can.Message(arbitration_id=512, is_fd=True, bitrate_switch=True,
                            error_state_indicator=i % 2 == 0, data=rnd.randbytes(64), **base)
        out.append(m)
    return out


def zone_shift(a, b):
    """時差の分のずれ。python-can は版によって BLF の日時を現地時刻とも UTC とも扱う。"""
    return round((b - a) / 900) * 900


class StubListener(Listener):
    """中止と確認の答えを、テストから指定できる Listener。"""

    def __init__(self, progress=None, stop=None, space=True, assign=False):
        self.progress, self.stop, self.space, self.assign = progress, stop, space, assign

    def on_progress(self, fraction):
        if self.progress:
            self.progress(fraction)

    def is_cancelled(self):
        return self.stop is not None and self.stop.is_set()

    def confirm_space(self, need, free):
        return self.space

    def confirm_assignment(self, proposal):
        return self.assign


def convert(source, target, options=None, **listener):
    return Converter(options).convert(source, target, StubListener(**listener))


def write_blf(path, messages):
    with can.BLFWriter(str(path)) as w:
        for m in messages:
            w.on_message_received(m)
    return str(path)


@pytest.fixture
def dbc(tmp_path):
    p = tmp_path / "main.dbc"
    p.write_text(MAIN)
    return str(p)


@pytest.fixture
def other_dbc(tmp_path):
    p = tmp_path / "other.dbc"
    p.write_text(OTHER)
    return str(p)


@pytest.fixture
def messages():
    return make_messages()


@pytest.fixture
def log(tmp_path, messages):
    return write_blf(tmp_path / "drive.blf", messages)
