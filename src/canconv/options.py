"""変換の設定。"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class Options:
    dbc_files: List[str] = field(default_factory=list)
    #: {チャンネル番号: [DBC のパス]}。None なら全 DBC を全チャンネルの候補にする
    assignment: Optional[Dict[int, List[str]]] = None
    id_list: Optional[str] = None  # 絞り込む ID を書いた XLSX
    axis: str = "periodic"  # "periodic" (一定周期) / "all" (全受信時刻)
    period_ms: float = 100
    layout: str = "per_message"  # 全受信時刻のとき: "per_message" / "merged"
    hold: bool = True  # merged で、受信していない信号を前回値保持にするか
    on_exists: str = "rename"  # "rename" / "overwrite" / "abort"
    max_rows: int = 1_000_000  # 1 ファイルの最大行数 (Excel の上限以内)

    def describe_axis(self):
        if self.axis == "periodic":
            return f"一定周期 {self.period_ms:g} ms (前回値保持)"
        if self.layout == "per_message":
            return "全受信時刻 (メッセージごとに別ファイル)"
        return f"全受信時刻 (1 つの表、{'前回値保持' if self.hold else '受信していない信号は空欄'})"
