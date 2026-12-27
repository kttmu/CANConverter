"""ID リスト (XLSX) の読み込み。"""
from .errors import ConversionError


def read_id_list(path):
    """Excel の ID 列を整数の集合にする。"""
    import openpyxl
    try:
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as e:
        raise ConversionError(f"ID リストを開けません ({type(e).__name__})。",
                              "XLSX 形式のファイルか確認してください。", path) from e
    try:
        rows = book.worksheets[0].iter_rows(values_only=True)
        header = [str(v).strip() if v is not None else "" for v in next(rows, ())]
        if "ID" not in header:
            raise ConversionError("1 行目に ID という見出しの列がありません。",
                                  "見出しを ID にしてください。", path)
        column, ids, problems = header.index("ID"), set(), []
        for number, row in enumerate(rows, 2):
            value = row[column] if column < len(row) else None
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            parsed = None
            if isinstance(value, str) and value.strip().lower().startswith("0x"):
                try:
                    parsed = int(value.strip(), 16)
                except ValueError:
                    pass
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                parsed = int(value) if value == int(value) else None
            if parsed is None or not 0 <= parsed <= 0x1FFFFFFF:
                problems.append(f"  {number} 行目: {value}")
            else:
                ids.add(parsed)
    finally:
        book.close()
    if problems:
        raise ConversionError("ID として解釈できない値があります。\n" + "\n".join(problems[:20]),
                              "10 進数の数値か、0x で始まる 16 進数にしてください。", path)
    if not ids:
        raise ConversionError("ID リストに ID がありません。", "ID 列に値を入れてください。", path)
    return ids
