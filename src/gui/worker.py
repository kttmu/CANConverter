"""変換を別スレッドで動かし、画面と連絡を取る。"""
import os
import queue
import threading

from canconv import Cancelled, ConversionError, Converter, Listener


class Worker:
    """変換スレッド。連絡は events に (種類, 値...) として入れ、画面側が順に取り出す。

    最後に必ず idle を送る。画面側は、それを受け取ったら release を呼ぶ。
    """

    def __init__(self):
        self.events = queue.Queue()
        self._stop = None

    @property
    def busy(self):
        return self._stop is not None

    @property
    def cancelled(self):
        return self._stop is None or self._stop.is_set()

    def cancel(self):
        if self._stop is not None:
            self._stop.set()

    def release(self):
        self._stop = None

    def convert(self, jobs, options):
        """jobs は (入力, 出力) の並び。"""
        self._start(self._convert_all, jobs, Converter(options))

    def suggest(self, path, options):
        self._start(self._suggest, path, Converter(options))

    def send(self, kind, *values):
        self.events.put((kind, *values))

    def ask(self, kind, *values):
        """画面に確認し、答えを待つ。"""
        answer = queue.Queue()
        self.send(kind, answer.put, *values)
        while True:
            try:
                return answer.get(timeout=0.2)
            except queue.Empty:
                if self.cancelled:
                    raise Cancelled() from None

    def _start(self, work, *args):
        self._stop = threading.Event()
        threading.Thread(target=work, args=args, daemon=True).start()

    def _suggest(self, path, converter):
        try:
            self.send("assignment", converter.suggest_assignment(path, _FileListener(self)))
        except Cancelled:
            pass
        except Exception as e:
            self.send("error", str(e))
        finally:
            self.send("idle")

    def _convert_all(self, jobs, converter):
        done, stopped = {"成功": 0, "警告あり": 0, "失敗": 0}, False
        try:
            for i, (source, target) in enumerate(jobs):
                self.send("file", f"{os.path.basename(source)} ({i + 1}/{len(jobs)})")
                try:
                    result = converter.convert(source, target, _FileListener(self, i, len(jobs)))
                    done[result.status] += 1
                    self.send("text", result.summary())
                except Cancelled:
                    stopped = True
                    break
                except Exception as e:  # 1 件の失敗で残りを止めない
                    done["失敗"] += 1
                    text = e if isinstance(e, ConversionError) else f"予期しない問題: {e}"
                    self.send("text", f"[失敗] {source}\n{text}")
        finally:
            self.send("idle")
            self.send("finished", done, stopped)


class _FileListener(Listener):
    """count 件のうち index 番目のファイルの変換を、画面に伝える。"""

    def __init__(self, worker, index=0, count=1):
        self.worker, self.index, self.count = worker, index, count

    def on_progress(self, fraction):
        self.worker.send("progress", (self.index + fraction) / self.count)

    def is_cancelled(self):
        return self.worker.cancelled

    def confirm_space(self, need, free):
        return self.worker.ask("space", need, free)

    def confirm_assignment(self, proposal):
        return self.worker.ask("conflict", proposal)
