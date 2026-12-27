"""ログ形式の一覧。形式を増やすときは、ここに登録する。"""
import os

from ..errors import ConversionError
from .asc import AscReader, AscWriter
from .blf import BlfReader, BlfWriter
from .mf4 import Mf4Reader, Mf4Writer

READERS = {".blf": BlfReader, ".asc": AscReader, ".mf4": Mf4Reader}
WRITERS = {".blf": BlfWriter, ".asc": AscWriter, ".mf4": Mf4Writer}


def open_log(path):
    ext = os.path.splitext(path)[1].lower()
    if ext not in READERS:
        raise ConversionError(f"入力できない形式です ({ext or '拡張子なし'})。",
                              "ASC、BLF、MF4、またはリストファイル (TXT) を指定してください。", path)
    if not os.path.isfile(path):
        raise ConversionError("ファイルが見つかりません。", "場所と名前を確認してください。", path)
    if os.path.getsize(path) == 0:
        raise ConversionError("ファイルが空 (0 バイト) です。", "元のログを確認してください。", path)
    return READERS[ext](path)
