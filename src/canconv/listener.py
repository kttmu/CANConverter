"""変換中のやり取り。"""
from .errors import Cancelled


class Listener:
    """変換の進み具合を受け取り、確認に答える。必要なメソッドだけを上書きして使う。"""

    def on_progress(self, fraction):
        """進み具合 (0-1) が変わった。"""

    def is_cancelled(self):
        """True を返すと、変換を中止する。"""
        return False

    def confirm_space(self, need, free):
        """空き容量が足りない見込みのときに呼ばれる。True なら続ける。"""
        return True

    def confirm_assignment(self, proposal):
        """DBC の定義が衝突したときに呼ばれる。True なら提案どおりに割り当てて続ける。

        proposal は {チャンネル: (DbcFile, ID の一致率, フレーム数の一致率)}。
        """
        return False


class Progress:
    """処理の段階ごとの進み具合を、全体の割合に直して Listener に伝える。"""

    def __init__(self, listener):
        self.listener, self.reached = listener, 0.0

    def check(self):
        """中止の指示があれば Cancelled を送出する。"""
        if self.listener.is_cancelled():
            raise Cancelled()

    def stage(self, low, high):
        """この段階の割合 (0-1) を受け取り、全体の low から high に当てはめる関数を返す。"""
        def report(fraction):
            self.check()
            value = low + (high - low) * min(1.0, fraction)
            if value > self.reached:
                self.reached = value
                self.listener.on_progress(value)
        return report

    def complete(self):
        self.listener.on_progress(1.0)
