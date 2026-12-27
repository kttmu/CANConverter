"""変換の流れ。ログ形式どうしの変換と、DBC によるデコードの 2 種類がある。"""
import os
from abc import ABC, abstractmethod

import numpy as np

from .dbc import Resolver, load_dbcs
from .errors import ConversionError, DbcConflictError
from .formats import WRITERS
from .frames import ERR, RTR, keys_of, split_key
from .layouts import create_layout
from .tables import TABLES, part_names

GAP_LIMIT = 10**9  # これを超える空白時間では前回値保持をしない [ns]


class Pipeline(ABC):
    """1 回の変換。作業フォルダーに書いたファイル名を返し、件数と警告を result に残す。"""

    def __init__(self, source, target, options, ids, listener, progress, result):
        self.source, self.target, self.options, self.ids = source, target, options, ids
        self.listener, self.progress, self.result = listener, progress, result
        self._opened = []  # 失敗や中止のときに閉じるもの

    def run(self):
        try:
            return self._run()
        finally:
            for item in self._opened:
                try:
                    item.abort()
                except Exception:
                    pass

    @abstractmethod
    def _run(self):
        ...

    def _prepare_output(self, names, size):
        """書き始める前に、同名の出力と空き容量を確かめる。"""
        self.target.check_exists(names)
        self.result.warnings += self.target.check_space(size, self.listener.confirm_space)


class TranscodePipeline(Pipeline):
    """ログ形式どうしの変換。"""

    def _run(self):
        source, result, ext = self.source, self.result, self.target.ext
        same = not source.is_list and os.path.splitext(source.path)[1].lower() == ext
        if same and self.ids is None:
            raise ConversionError("入力と出力が同じ形式です。",
                                  "別の形式を選ぶか、ID の絞り込みを指定してください。", source.path)
        name, writer_class, scanned = self.target.stem + ext, WRITERS[ext], 0.0
        self.target.check_exists([name])
        if source.is_list:  # つなぎ方を決めるために、先に全体を調べる
            scanned = 0.3
            source.scan(self.progress.stage(0.0, scanned))
        self._prepare_output([name], writer_class.BYTES_PER_FRAME * source.estimate_frames())
        writer = writer_class(os.path.join(self.target.work, name), source.start_ns)
        self._opened.append(writer)
        wanted = None if self.ids is None else np.array(sorted(self.ids), np.uint32)
        for _, b in source.batches(self.progress.stage(scanned, writer.WRITE_SHARE)):
            result.total_frames += len(b)
            if wanted is not None:
                b = b.take(np.isin(b.id, wanted) & (b.flags & ERR == 0))
            if len(b):
                result.written_frames += len(b)
                writer.write(b)
        if not result.total_frames:
            raise ConversionError("ログに CAN フレームがありません。", "記録内容を確認してください。",
                                  source.path)
        result.excluded_frames = result.total_frames - result.written_frames
        if not result.written_frames:
            raise ConversionError("ID の絞り込みに合うフレームがありません。", "ID リストを確認してください。",
                                  source.path)
        writer.close(self.progress.stage(writer.WRITE_SHARE, 1.0))
        return [name]


class DecodePipeline(Pipeline):
    """DBC でデコードして、表にする。"""

    SCAN_SHARE = 0.25  # 全体の時間のうち、事前調査が占める割合
    BUFFER = 256 << 20  # 表の書き込みに使うメモリの合計

    def _run(self):
        self._check_options()
        dbcs = load_dbcs(self.options.dbc_files)
        for d in dbcs:
            self.result.warnings += d.warnings
        self.source.scan(self.progress.stage(0.0, self.SCAN_SHARE))
        resolver = self._resolve(dbcs)
        keys = self._select(resolver)
        layout = create_layout(self.source, resolver, keys, self.options)
        tables = self._open_tables(layout)
        self._fill(layout, keys)
        self._finish(layout, tables)
        return [n for t in tables for n in t.names]

    def _check_options(self):
        options = self.options
        if options.axis == "periodic" and not 1 <= options.period_ms <= 10_000:
            raise ConversionError(f"周期 {options.period_ms:g} ms は指定できません。",
                                  "1 ms から 10,000 ms の範囲にしてください。")
        if not options.dbc_files:
            raise ConversionError("DBC が指定されていません。", "CSV / MAT への変換には DBC が必要です。",
                                  self.source.path)

    def _resolve(self, dbcs):
        """チャンネルごとの DBC を決める。定義が衝突するときは、提案した割り当てを確認する。"""
        try:
            return Resolver(dbcs, self.options.assignment, self.source.counts)
        except DbcConflictError as e:
            if not (e.proposal and self.listener.confirm_assignment(e.proposal)):
                e.target = self.source.path
                raise
            chosen = {ch: [d.path] for ch, (d, _, _) in e.proposal.items()}
            return Resolver(dbcs, chosen, self.source.counts)

    def _select(self, resolver):
        """出力するメッセージを選び、フレーム数の内訳を result に残す。"""
        source, result, ids, keys = self.source, self.result, self.ids, []
        scans = [s.scan for s in source.segments]
        result.total_frames = sum(s.total for s in scans)
        result.error_frames = sum(s.errors for s in scans)
        result.remote_frames = sum(s.remotes for s in scans)
        for key in sorted(source.counts):
            n = source.counts[key]
            ch, can_id, _ = split_key(key)
            known, count = result.coverage.get(ch, (0, 0))
            result.coverage[ch] = (known + (key in resolver.table), count + 1)
            if ids is not None and can_id not in ids:
                result.excluded_frames += n
            elif key not in resolver.table:
                result.undefined_frames += n
                result.undefined_ids[ch, can_id] = result.undefined_ids.get((ch, can_id), 0) + n
            else:
                result.written_frames += n
                if resolver.table[key].signals:
                    keys.append(key)
        result.assignment = resolver.used_dbcs(source.counts)
        if result.undefined_ids:
            result.warnings.append(f"DBC に定義がない ID が {len(result.undefined_ids)} 個あります。")
        if ids is not None:
            self._check_missing_ids()
        if not keys:
            raise ConversionError("出力できる信号がありません。",
                                  "DBC の割り当てと ID の絞り込みを確認してください。", source.path)
        result.signals = sum(len(resolver.table[k].signals) for k in keys)
        return keys

    def _check_missing_ids(self):
        missing = self.ids - {split_key(k)[1] for k in self.source.counts}
        if not missing:
            return
        shown = ", ".join(f"0x{i:X}" for i in sorted(missing)[:10])
        if len(missing) == len(self.ids):
            raise ConversionError(f"ID リストの ID が 1 つもログにありません ({shown})。",
                                  "ID リストを見直すか、絞り込みを無効にしてください。", self.source.path)
        self.result.warnings.append(f"ID リストのうち {len(missing)} 個はログにありません ({shown})。")

    def _open_tables(self, layout):
        """出力名と行数は、書き始める前に決まる。"""
        table_class, ext = TABLES[self.target.ext], self.target.ext
        plans = layout.plan(self.target.stem)
        limit = min(self.options.max_rows, table_class.ROW_LIMIT)
        names = [n for path, _, rows in plans for n in part_names(path, ext, rows, limit)]
        if len(names) > len(plans):
            self.result.notes.append(f"1 ファイルの上限 ({limit:,} 行) を超えるため、出力を分割しました。")
        cells = sum((len(columns) + 1) * rows for _, columns, rows in plans)
        self._prepare_output(names, cells * table_class.BYTES_PER_CELL)
        self.result.axis = self.options.describe_axis()
        self.result.rows = sum(rows for _, _, rows in plans)
        self.advance = self.progress.stage(self.SCAN_SHARE, table_class.WRITE_SHARE)

        def wrote():
            self.advance(sum(t.rows for t in layout.tables) / self.result.rows)
        budget = max(1 << 20, self.BUFFER // len(plans))
        for path, columns, rows in plans:
            os.makedirs(os.path.dirname(os.path.join(self.target.work, path)), exist_ok=True)
            table = table_class(self.target.work, path, columns, rows, limit, wrote,
                                buffer_bytes=budget)
            layout.tables.append(table)
            self._opened.append(table)
        return layout.tables

    def _fill(self, layout, keys):
        """ログを先頭から読み、デコードした値を表に書く。"""
        wanted, segment = np.array(keys, np.int64), None
        for s, b in self.source.batches(self.advance):
            if segment is not None and s is not segment and s.gap > GAP_LIMIT:
                layout.gap(segment.last)
            segment = s
            key = keys_of(b)
            use = np.flatnonzero((b.flags & (ERR | RTR) == 0) & np.isin(key, wanted))
            if len(use):
                layout.push(b.take(use), key[use])
            self.progress.check()
        layout.finish()

    def _finish(self, layout, tables):
        report = self.progress.stage(tables[0].WRITE_SHARE, 1.0)
        for i, table in enumerate(tables):
            table.close(lambda f, i=i: report((i + f) / len(tables)))
            report((i + 1) / len(tables))
        if layout.failures:
            self.result.decode_failures = layout.failures
            self.result.written_frames -= layout.failures
            self.result.warnings.append("データ長が DBC の定義より短く、一部の信号を読めないフレームが "
                                        f"{layout.failures:,} 件あります。")
