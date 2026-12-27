"""変換の結果。"""
from dataclasses import dataclass, field
from typing import Dict, List


@dataclass
class Result:
    """変換結果。

    デコードでは、total = written + decode_failures + undefined + excluded + error + remote になる。
    """

    input: str
    outputs: List[str] = field(default_factory=list)
    total_frames: int = 0
    written_frames: int = 0
    excluded_frames: int = 0  # ID の絞り込みで除いた数
    undefined_frames: int = 0  # DBC に定義がない ID のフレーム数
    undefined_ids: Dict = field(default_factory=dict)  # {(チャンネル, ID): 件数}
    decode_failures: int = 0  # データ長が足りず、読めない信号があったフレーム数
    error_frames: int = 0
    remote_frames: int = 0
    coverage: Dict = field(default_factory=dict)  # {チャンネル: (定義がある ID 数, 全 ID 数)}
    assignment: Dict = field(default_factory=dict)  # {チャンネル: [DBC 名]}
    rows: int = 0
    signals: int = 0
    axis: str = ""
    start: str = ""
    joins: List = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)  # 問題ではないが知らせること
    seconds: float = 0.0

    @property
    def status(self):
        return "警告あり" if self.warnings else "成功"

    def add_source_report(self, source):
        """読み終えた入力から、つなぎ方と警告を写す。"""
        self.joins = source.join_report() if source.is_list else []
        self.warnings += source.warnings()
        for kind, n in source.skipped().items():
            self.warnings.append(f"CAN フレーム以外、または未対応の記録を {n:,} 件読み飛ばしました ({kind})。")

    def summary(self):
        lines = [f"[{self.status}] {self.input}"]
        lines += [f"  出力: {p}" for p in self.outputs[:5]]
        if len(self.outputs) > 5:
            lines.append(f"  ほか {len(self.outputs) - 5} ファイル")
        lines.append(f"  フレーム: 総数 {self.total_frames:,} / 出力 {self.written_frames:,} / "
                     f"ID 絞り込みで除外 {self.excluded_frames:,} / DBC に定義なし "
                     f"{self.undefined_frames:,} / デコード失敗 {self.decode_failures:,} / "
                     f"エラーフレーム {self.error_frames:,} / リモートフレーム {self.remote_frames:,}")
        if self.axis:
            lines.append(f"  表: {self.rows:,} 行、{self.signals:,} 信号、時間軸 {self.axis}")
        for ch, (known, count) in self.coverage.items():
            names = ", ".join(self.assignment.get(ch, [])) or "割り当てなし"
            lines.append(f"  CH{ch}: DBC に定義がある ID {known}/{count} "
                         f"({known / count:.0%}) [{names}]")
        for (ch, i), n in list(self.undefined_ids.items())[:20]:
            lines.append(f"  定義なし: CH{ch} ID 0x{i:X} {n:,} 件")
        if len(self.undefined_ids) > 20:
            lines.append(f"  定義なし: ほか {len(self.undefined_ids) - 20} ID")
        if len(self.joins) > 1:
            for name, start, how, gap in self.joins:
                gap = "不明" if gap is None else f"{gap:.3f} 秒"
                lines.append(f"  結合: {name} 開始位置 {start:.3f} 秒、{how}、空白時間 {gap}")
        lines.append(f"  記録開始日時: {self.start} / 処理時間 {self.seconds:.1f} 秒")
        lines += [f"  補足: {n}" for n in self.notes]
        lines += [f"  警告: {w}" for w in self.warnings]
        return "\n".join(lines)
