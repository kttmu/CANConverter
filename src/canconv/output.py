"""変換の出力先。"""
import os
import shutil
import tempfile

from .errors import Cancelled, ConversionError


class OutputTarget:
    """作業フォルダー (work) に書き、完成してから出力先へ移す。

    with を抜けると作業フォルダーを消すため、失敗や中止のときに書きかけが残らない。
    """

    def __init__(self, path, on_exists):
        self.path = os.path.abspath(path)
        self.folder, name = os.path.split(self.path)
        self.stem, ext = os.path.splitext(name)
        self.ext = ext.lower()
        self.on_exists, self.work = on_exists, None

    def __enter__(self):
        os.makedirs(self.folder, exist_ok=True)
        self.work = tempfile.mkdtemp(prefix=".canconv_", dir=self.folder)
        return self

    def __exit__(self, *_):
        shutil.rmtree(self.work, ignore_errors=True)

    def refuse_inputs(self, paths):
        """入力ファイルを上書きしないようにする。"""
        for path in paths:
            if os.path.normcase(os.path.abspath(path)) == os.path.normcase(self.path):
                raise ConversionError("出力先が入力ファイルと同じです。",
                                      "別の名前か、別のフォルダーを指定してください。", self.path)

    def check_exists(self, names):
        """「中止」の設定で同名の出力があれば、変換を始めない。"""
        found = self._existing(_tops(names))
        if found and self.on_exists == "abort":
            raise ConversionError(f"同じ名前の出力があります ({', '.join(sorted(found)[:3])})。",
                                  "既存のファイルを移すか、「別名で保存」か「上書き」を選んでください。",
                                  self.folder)

    def check_space(self, need, confirm):
        """空き容量が足りない見込みなら確認し、続ける場合は警告文を返す。"""
        free = shutil.disk_usage(self.folder).free
        if need <= free:
            return []
        if not confirm(need, free):
            raise Cancelled()
        return [f"空き容量が足りない見込みです (目安 {need / 1e9:.1f} GB、空き {free / 1e9:.1f} GB)。"]

    def publish(self, names):
        """完成した出力を出力先へ移し、そのパスを返す。"""
        self.check_exists(names)
        targets, result = self._targets(_tops(names)), []
        for name in names:
            top, *rest = name.split(os.sep)
            target = os.path.join(self.folder, targets[top], *rest)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.replace(os.path.join(self.work, name), target)
            result.append(target)
        return result

    def _existing(self, tops):
        return [t for t in tops if os.path.lexists(os.path.join(self.folder, t))]

    def _targets(self, tops):
        """{作業フォルダーでの名前: 出力先での名前}。"""
        targets, number = {t: t for t in tops}, 1
        while self.on_exists == "rename" and self._existing(targets.values()):
            number += 1
            targets = {t: self._numbered(t, number) for t in tops}
        return targets

    def _numbered(self, top, number):
        if os.path.isdir(os.path.join(self.work, top)):
            return f"{top} ({number})"
        base, ext = os.path.splitext(top)
        return f"{base} ({number}){ext}"


def _tops(names):
    """出力先の直下に置くファイルとフォルダーの名前。"""
    return {n.split(os.sep)[0] for n in names}
