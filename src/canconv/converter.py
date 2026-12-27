"""変換機能の窓口。"""
import errno
import time
from contextlib import contextmanager

from .dbc import load_dbcs, suggest
from .errors import Cancelled, ConversionError
from .formats import WRITERS
from .frames import split_key
from .id_list import read_id_list
from .listener import Listener, Progress
from .options import Options
from .output import OutputTarget
from .pipelines import DecodePipeline, TranscodePipeline
from .result import Result
from .source import Source
from .tables import TABLES


class Converter:
    """設定を 1 つ持ち、ログを何本でも変換する。

    converter = Converter(Options(dbc_files=["a.dbc"]))
    result = converter.convert("drive.blf", "drive.csv")
    print(result.summary())
    """

    def __init__(self, options=None):
        self.options = options or Options()

    def convert(self, input_path, output_path, listener=None):
        """変換して Result を返す。変換の種類は、出力の拡張子で決まる。

        失敗時は ConversionError、中止時は Cancelled を送出する。
        """
        began = time.perf_counter()
        input_path = str(input_path)
        listener = listener or Listener()
        progress = Progress(listener)
        target = OutputTarget(output_path, self.options.on_exists)
        pipeline_class = self._pipeline_class(target)
        with _readable_errors(input_path, target.folder):
            ids = read_id_list(self.options.id_list) if self.options.id_list else None
            with Source(input_path) as source:
                target.refuse_inputs([input_path, *source.files])
                result = Result(input_path, start=source.describe_start())
                with target:
                    names = pipeline_class(source, target, self.options, ids, listener, progress,
                                           result).run()
                    progress.check()
                    result.outputs = target.publish(names)
                result.add_source_report(source)
        result.seconds = time.perf_counter() - began
        progress.complete()
        return result

    def suggest_assignment(self, input_path, listener=None, frames=2_000_000):
        """ログの先頭を調べ、{チャンネル: (DBC のパス, ID の一致率)} を提案する。"""
        progress, dbcs = Progress(listener or Listener()), load_dbcs(self.options.dbc_files)
        with Source(str(input_path)) as source:
            counts = source.sample_counts(frames, progress.check)
        found = suggest(counts, dbcs)
        return {ch: (found[ch][0].path, found[ch][1]) if ch in found else (None, 0.0)
                for ch in sorted({split_key(k)[0] for k in counts})}

    @staticmethod
    def _pipeline_class(target):
        if target.ext in TABLES:
            return DecodePipeline
        if target.ext in WRITERS:
            return TranscodePipeline
        raise ConversionError(f"出力できない形式です ({target.ext or '拡張子なし'})。",
                              "CSV、MAT、ASC、BLF、MF4 から選んでください。", target.path)


@contextmanager
def _readable_errors(input_path, folder):
    """想定外の例外を、原因と対処が分かる ConversionError に直す。"""
    try:
        yield
    except (ConversionError, Cancelled):
        raise
    except MemoryError as e:
        raise ConversionError("メモリが不足しました。", "ID を絞り込むか、周期を長くしてください。",
                              input_path) from e
    except OSError as e:
        if e.errno == errno.ENOSPC or getattr(e, "winerror", None) in (39, 112):
            raise ConversionError("出力先の空き容量がなくなりました。",
                                  "空き容量を増やすか、別のドライブを指定してください。",
                                  folder) from e
        if isinstance(e, PermissionError):
            raise ConversionError(f"ファイルにアクセスできません ({e.filename or ''})。",
                                  "ほかのソフトで開いていないか、書き込めるフォルダーか確認してください。",
                                  input_path) from e
        raise ConversionError(f"ファイルの読み書きに失敗しました ({e})。", target=input_path) from e
    except Exception as e:
        raise ConversionError(f"予期しない問題が起きました ({type(e).__name__}: {e})。",
                              "ログと DBC の内容を確認してください。", input_path) from e
