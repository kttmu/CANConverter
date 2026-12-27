"""利用者に見せるエラー。"""


class ConversionError(Exception):
    """変換を続けられない問題。原因 (message)、対処 (hint)、対象 (target) を持つ。"""

    def __init__(self, message, hint="", target=""):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.target = str(target)

    def __str__(self):
        parts = []
        if self.target:
            parts.append(f"対象: {self.target}")
        parts.append(f"原因: {self.message}")
        if self.hint:
            parts.append(f"対処: {self.hint}")
        return "\n".join(parts)


class DbcConflictError(ConversionError):
    """同じチャンネルに、同じ ID で定義が異なる DBC が割り当てられている。"""

    def __init__(self, message, hint="", target="", proposal=None):
        super().__init__(message, hint, target)
        self.proposal = proposal or {}


class Cancelled(Exception):
    """利用者が変換を中止した。"""
