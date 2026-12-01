#!/usr/bin/env python3
"""Create one approximate remaining-account suffix from V7 SQLite ledgers.

The default count policy skips N physical source lines, where N is the number
of unique durable V7 terminal records (or the summed live-pN ``done`` fallback).
The optional first-hole policy starts at the earliest parser-valid account
without a durable terminal result.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile


DB_SUFFIXES = ('.sqlite3', '.sqlite', '.db')
COPY_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 64 * 1024


class SliceError(RuntimeError):
    pass


def _console_utf8():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, OSError):
            pass


def _discover_databases(values):
    found = []
    for raw in values:
        path = Path(raw).expanduser().resolve()
        if path.is_file() and path.suffix.lower() in DB_SUFFIXES:
            found.append(path)
        elif path.is_dir():
            for child in path.rglob('*'):
                if (child.is_file() and child.suffix.lower() in DB_SUFFIXES
                        and not child.name.endswith(('-wal', '-shm'))):
                    found.append(child.resolve())
        elif path.is_file() and path.suffix.lower() in ('.json', '.jsonl'):
            continue
        else:
            raise SliceError(f'数据库路径不存在或格式不支持: {path}')
    return sorted(dict.fromkeys(found), key=lambda p: str(p).casefold())


def _discover_live_progress(values):
    """Fallback for V7 data folders that only retain live-pN.json snapshots."""
    candidates = []
    pattern = re.compile(r'^live-p(\d+)\.json$', re.IGNORECASE)
    for raw in values:
        path = Path(raw).expanduser().resolve()
        if path.is_dir():
            candidates.extend(child for child in path.rglob('live-p*.json')
                              if child.is_file())
        elif path.is_file() and pattern.match(path.name):
            candidates.append(path)
    latest = {}
    for path in candidates:
        match = pattern.match(path.name)
        if not match:
            continue
        process = int(match.group(1))
        if process not in latest or path.stat().st_mtime_ns > latest[process].stat().st_mtime_ns:
            latest[process] = path
    rows = []
    for process, path in sorted(latest.items()):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
            done = max(0, int(payload.get('done') or 0))
        except (OSError, ValueError, TypeError):
            continue
        rows.append({'process': process, 'path': path, 'done': done,
                     'updated_at': path.stat().st_mtime_ns})
    return rows


def _sqlite_snapshot(path, directory):
    """Copy DB and WAL sidecars, then open only the private snapshot."""
    target = Path(directory) / path.name
    counter = 1
    while target.exists():
        target = Path(directory) / f'{path.stem}-{counter}{path.suffix}'
        counter += 1
    shutil.copy2(path, target)
    for suffix in ('-wal', '-shm'):
        sidecar = Path(str(path) + suffix)
        if sidecar.is_file():
            shutil.copy2(sidecar, Path(str(target) + suffix))
    db = sqlite3.connect(str(target), timeout=30)
    check = db.execute('PRAGMA quick_check').fetchone()
    if not check or str(check[0]).lower() != 'ok':
        db.close()
        raise SliceError(f'SQLite 快速检查失败: {path}')
    return db


def _tables(db):
    return {str(row[0]) for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(db, table):
    return {str(row[1]) for row in db.execute(f'PRAGMA table_info("{table}")')}


def _read_meta(db, table='meta'):
    try:
        return {str(k): str(v) for k, v in db.execute(
            f'SELECT key,value FROM "{table}"')}
    except sqlite3.DatabaseError:
        return {}


def _inspect_database(path, snapshot_dir):
    db = _sqlite_snapshot(path, snapshot_dir)
    try:
        tables = _tables(db)
        if 'byte_terminal' in tables and 'byte_meta' in tables:
            meta = _read_meta(db, 'byte_meta')
            try:
                manifest = json.loads(meta.get('manifest') or '{}')
            except (ValueError, TypeError):
                manifest = {}
            task_id = str(manifest.get('task_id') or path.stem)
            plan_id = str(manifest.get('fixed_plan_id') or 'unknown-plan')
            group = 'byte:' + task_id + ':' + plan_id
            count = int(db.execute(
                "SELECT COUNT(*) FROM byte_terminal WHERE kind='valid'").fetchone()[0])
            return {'path': path, 'kind': 'byte', 'group': group,
                    'count': count, 'manifest': manifest,
                    'updated_at': path.stat().st_mtime_ns}
        if 'results' in tables:
            columns = _columns(db, 'results')
            row_column = ('row_id' if 'row_id' in columns else
                          'source_row_id' if 'source_row_id' in columns else '')
            if row_column:
                meta = _read_meta(db)
                identity = meta.get('source_identity') or 'unknown-source'
                group = 'dense:' + hashlib.sha256(
                    identity.encode('utf-8')).hexdigest()[:16]
                count = int(db.execute(
                    f'SELECT COUNT(*) FROM results WHERE "{row_column}" IS NOT NULL').fetchone()[0])
                return {'path': path, 'kind': 'dense', 'group': group,
                        'count': count, 'row_column': row_column,
                        'source_identity': identity,
                        'updated_at': path.stat().st_mtime_ns}
        if 'winners' in tables:
            return {'path': path, 'kind': 'registry', 'group': '', 'count': 0}
        return {'path': path, 'kind': 'unsupported', 'group': '', 'count': 0}
    finally:
        db.close()


def inspect_groups(databases, snapshot_dir):
    records = [_inspect_database(path, snapshot_dir) for path in databases]
    groups = {}
    for record in records:
        if record['kind'] in ('byte', 'dense'):
            groups.setdefault(record['group'], []).append(record)
    return records, groups


def _choose_group(groups, requested=''):
    if not groups:
        raise SliceError(
            '没有找到 V7 结果账本；winners 成功库不能代表全部已跑账号')
    if requested:
        if requested not in groups:
            raise SliceError('指定的 --group 不存在: ' + requested)
        return requested
    if len(groups) == 1:
        return next(iter(groups))
    # A V7 data directory can contain old history plus 12 current process
    # ledgers.  All process ledgers of one run share one group.  Select the
    # group whose database was updated most recently; --group remains an
    # explicit override when the operator wants an older run.
    return max(groups, key=lambda name: (
        max(int(item.get('updated_at') or 0) for item in groups[name]),
        sum(int(item.get('count') or 0) for item in groups[name]), name))


def _build_processed_index(items, snapshot_dir, index_path):
    index = sqlite3.connect(str(index_path))
    index.execute('PRAGMA journal_mode=OFF')
    index.execute('PRAGMA synchronous=OFF')
    kind = items[0]['kind']
    table = 'processed_offsets' if kind == 'byte' else 'processed_rows'
    key = 'offset' if kind == 'byte' else 'row_id'
    index.execute(f'CREATE TABLE {table}({key} INTEGER PRIMARY KEY) WITHOUT ROWID')
    for item in items:
        db = _sqlite_snapshot(item['path'], snapshot_dir)
        try:
            if kind == 'byte':
                rows = db.execute(
                    "SELECT line_start FROM byte_terminal WHERE kind='valid' ORDER BY line_start")
            else:
                column = item['row_column']
                rows = db.execute(
                    f'SELECT "{column}" FROM results WHERE "{column}" IS NOT NULL ORDER BY "{column}"')
            while True:
                batch = rows.fetchmany(10_000)
                if not batch:
                    break
                index.executemany(
                    f'INSERT OR IGNORE INTO {table}({key}) VALUES(?)',
                    ((int(value[0]),) for value in batch))
                index.commit()
        finally:
            db.close()
    count = int(index.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
    return index, kind, count


def _source_generation_id(source):
    stat = source.stat()
    value = (f'{source.resolve()}\0{stat.st_size}\0{stat.st_mtime_ns}\0'
             f'{getattr(stat, "st_dev", 0)}\0{getattr(stat, "st_ino", 0)}')
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        while True:
            block = handle.read(COPY_BYTES)
            if not block:
                return digest.hexdigest()
            digest.update(block)


def _validate_group_source(source, items, allow_mismatch=False):
    """Use V7's stored identity when present; unknown old fixtures stay usable."""
    mismatches = []
    if items[0]['kind'] == 'byte':
        expected = {str(item.get('manifest', {}).get('source_generation_id') or '')
                    for item in items}
        expected.discard('')
        if len(expected) > 1:
            raise SliceError('同组字节账本的源文件代标识不一致')
        if expected and _source_generation_id(source) not in expected:
            mismatches.append('source_generation_id')
        maximum = max(int(item.get('manifest', {}).get('range_end') or 0)
                      for item in items)
        if maximum > source.stat().st_size:
            mismatches.append('source_size_smaller_than_ledger_range')
    else:
        identities = {str(item.get('source_identity') or '') for item in items}
        identities.discard('')
        if len(identities) > 1:
            raise SliceError('同组行号账本的源文件标识不一致')
        identity = next(iter(identities), '')
        if re.fullmatch(r'[0-9a-fA-F]{64}', identity):
            if _sha256_file(source).lower() != identity.lower():
                mismatches.append('source_sha256')
        else:
            match = re.match(r'^(.*):(\d+):(\d+)$', identity)
            if match:
                expected_path, size, mtime = match.groups()
                if (os.path.normcase(os.path.realpath(expected_path)) !=
                        os.path.normcase(os.path.realpath(source))):
                    mismatches.append('source_path')
                if int(size) != source.stat().st_size:
                    mismatches.append('source_size')
                if int(mtime) != source.stat().st_mtime_ns:
                    mismatches.append('source_mtime_ns')
    if mismatches and not allow_mismatch:
        raise SliceError(
            '原始 TXT 与 V7 账本记录的源文件不一致: '
            + ','.join(mismatches)
            + '；确认只是复制/移动同一文件时可加 --allow-source-mismatch')
    return mismatches


def _iter_physical_lines(handle, size, chunk_size=COPY_BYTES, start_offset=0):
    """Yield (start,end,payload) with CR/LF/CRLF matching V7 parser v1."""
    start = max(0, int(start_offset))
    pending = b''
    absolute = start
    oversized = False
    while True:
        chunk = handle.read(chunk_size)
        if not chunk:
            break
        chunk_start = absolute
        absolute += len(chunk)
        data = chunk if oversized else pending + chunk
        data_start = chunk_start if oversized else start
        pending = b''
        cursor = 0
        while cursor < len(data):
            lf, cr = data.find(b'\n', cursor), data.find(b'\r', cursor)
            marker = cr if lf < 0 else lf if cr < 0 else min(lf, cr)
            if marker < 0 or (data[marker] == 13 and marker + 1 == len(data)):
                break
            delimiter_end = marker + 2 if data[marker:marker + 2] == b'\r\n' else marker + 1
            end = data_start + delimiter_end
            payload = None if oversized else data[cursor:marker]
            if payload is not None and len(payload) > MAX_LINE_BYTES:
                payload, oversized = None, True
            yield start, end, payload
            start, oversized, cursor = end, False, delimiter_end
        tail = data[cursor:]
        if oversized or len(tail) > MAX_LINE_BYTES:
            oversized, pending = True, b''
        else:
            pending = tail
    if pending.endswith(b'\r'):
        payload = pending[:-1]
        yield start, absolute, payload if len(payload) <= MAX_LINE_BYTES else None
        start, pending, oversized = absolute, b'', False
    if pending or oversized or start < absolute:
        yield start, absolute, None if oversized else pending


def _valid_account(payload, first_line=False):
    if payload is None:
        return False
    text = payload.decode('utf-8', errors='replace')
    if first_line:
        text = text.lstrip('\ufeff')
    text = text.strip()
    return bool(text and '----' in text)


def _first_missing_offset(source, index, kind):
    if kind == 'byte':
        committed = iter(index.execute(
            'SELECT offset FROM processed_offsets ORDER BY offset'))
    else:
        committed = iter(index.execute(
            'SELECT row_id FROM processed_rows ORDER BY row_id'))
    current = next(committed, (None,))[0]
    valid_row = 0
    with source.open('rb') as handle:
        for start, _end, payload in _iter_physical_lines(handle, source.stat().st_size):
            if not _valid_account(payload, first_line=(start == 0)):
                continue
            identity = start if kind == 'byte' else valid_row
            while current is not None and int(current) < identity:
                current = next(committed, (None,))[0]
            if current is None or int(current) != identity:
                return start, valid_row
            current = next(committed, (None,))[0]
            valid_row += 1
    return source.stat().st_size, valid_row


def _offset_after_physical_line_count(source, count, start_offset=0,
                                      initial_rows=0):
    """Return the byte offset immediately after ``count`` physical lines."""
    target = max(0, int(count))
    start_offset = max(0, int(start_offset))
    physical_row = max(0, int(initial_rows))
    if target <= physical_row:
        return start_offset, physical_row
    with source.open('rb') as handle:
        handle.seek(start_offset)
        for _start, end, _payload in _iter_physical_lines(
                handle, source.stat().st_size, start_offset=start_offset):
            physical_row += 1
            if physical_row >= target:
                return end, physical_row
    return source.stat().st_size, physical_row


def _source_index_hint(values, source, target):
    """Return a safe all-valid sparse checkpoint for a copied V7 source."""
    candidates = []
    size = source.stat().st_size
    for raw in values:
        root = Path(raw).expanduser().resolve()
        paths = root.rglob('*.fidx') if root.is_dir() else ()
        for path in paths:
            try:
                metadata = json.loads(path.read_text(encoding='utf-8'))
                total = int(metadata.get('total_valid') or 0)
                physical = int(metadata.get('physical_lines') or 0)
                if (int(metadata.get('source_size') or -1) != size
                        or total != physical
                        or int(metadata.get('format_errors') or 0)
                        or int(metadata.get('empty_lines') or 0)
                        or int(metadata.get('oversized_lines') or 0)):
                    continue
                checkpoints = [(int(row), int(offset))
                               for row, offset in metadata.get('checkpoints', [])
                               if int(row) <= target and int(offset) <= size]
                if not checkpoints:
                    continue
                row, offset = max(checkpoints)
                candidates.append((float(metadata.get('prepared_at') or 0),
                                   row, offset, path.resolve()))
            except (OSError, ValueError, TypeError):
                continue
    if not candidates:
        return None
    _prepared, row, offset, path = max(candidates)
    return {'path': str(path), 'row': row, 'offset': offset}


def _copy_suffix(source, output, offset):
    required = max(0, source.stat().st_size - int(offset))
    output.parent.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(output.parent)
    if usage.free < required + 64 * 1024 * 1024:
        raise SliceError(
            f'输出盘空间不足：至少需要 {required / 1073741824:.2f} GiB')
    temporary = output.with_name(f'.{output.name}.{os.getpid()}.tmp')
    written = 0
    try:
        with source.open('rb') as reader, temporary.open('xb') as writer:
            reader.seek(offset)
            while True:
                block = reader.read(COPY_BYTES)
                if not block:
                    break
                writer.write(block)
                written += len(block)
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(temporary, output)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return written


def prepare_remaining(source, database_paths, output, group='',
                      allow_source_mismatch=False, cut_policy='count',
                      overlap_lines=0, progress=None,
                      prefer_live_count=False, prefer_source_index=False):
    source = Path(source).expanduser().resolve()
    output = Path(output).expanduser().resolve()
    if not source.is_file():
        raise SliceError('原始账号文件不存在: ' + str(source))
    if source == output:
        raise SliceError('输出文件不能覆盖原始文件')
    before = source.stat()
    databases = _discover_databases(database_paths)
    live_progress = _discover_live_progress(database_paths)
    with tempfile.TemporaryDirectory(prefix='v7-remaining-') as temporary:
        snapshot_dir = Path(temporary) / 'snapshots'
        snapshot_dir.mkdir()
        # The drag launcher only needs an approximate completed count.  When
        # bounded live-pN snapshots exist, do not copy/quick-check/scan large
        # SQLite ledgers merely to rediscover the same dashboard count.
        if prefer_live_count and live_progress:
            records, groups = [], {}
        else:
            records, groups = inspect_groups(databases, snapshot_dir)
        group_summaries = {name: {
            'kind': values[0]['kind'], 'database_files': len(values),
            'raw_terminal_rows': sum(int(item['count']) for item in values),
            'latest_mtime_ns': max(int(item.get('updated_at') or 0)
                                   for item in values),
        } for name, values in groups.items()}
        index = None
        if groups:
            selected = _choose_group(groups, group)
            items = groups[selected]
            if len({item['kind'] for item in items}) != 1:
                raise SliceError('同一任务混用了两种账本，已拒绝推测')
            identity_warnings = _validate_group_source(
                source, items, allow_mismatch=allow_source_mismatch)
            index, kind, processed = _build_processed_index(
                items, snapshot_dir, Path(temporary) / 'processed.sqlite3')
            database_count, progress_count = len(items), len(live_progress)
            selection = ('explicit' if group else 'only_group' if len(groups) == 1
                         else 'auto_latest_database_mtime')
        elif live_progress:
            if cut_policy != 'count':
                raise SliceError('live-pN.json 只能用 count 大概计数模式')
            selected, kind = 'live-progress:all-processes', 'live-count'
            processed = sum(int(item['done']) for item in live_progress)
            items, database_count, progress_count = [], 0, len(live_progress)
            identity_warnings = ['live_progress_has_no_source_identity']
            selection = 'all_live_process_snapshots'
            group_summaries[selected] = {
                'kind': kind, 'database_files': 0,
                'progress_files': progress_count,
                'raw_terminal_rows': processed,
                'latest_mtime_ns': max(item['updated_at'] for item in live_progress),
            }
        else:
            raise SliceError(
                '没有找到 V7 结果 SQLite 或 live-pN.json 进度文件；'
                'winners 成功库不能代表全部已完成账号')
        if progress:
            progress(f'[1/3] 识别完成：V7 大约已完成 {processed:,} 条')
        try:
            source_hint = None
            if cut_policy == 'count':
                requested_cut = max(0, processed - max(0, int(overlap_lines)))
                if prefer_source_index:
                    source_hint = _source_index_hint(
                        database_paths, source, requested_cut)
                if source_hint:
                    if progress:
                        progress(f'[2/3] 已读取 V7 行索引，直接跳到第 '
                                 f'{source_hint["row"] + 1:,} 行附近...')
                    offset, cut_rows = _offset_after_physical_line_count(
                        source, requested_cut,
                        start_offset=source_hint['offset'],
                        initial_rows=source_hint['row'])
                else:
                    if progress:
                        progress(f'[2/3] 无可用 V7 行索引，正在定位原文件第 '
                                 f'{requested_cut + 1:,} 行...')
                    offset, cut_rows = _offset_after_physical_line_count(
                        source, requested_cut)
            elif cut_policy == 'first-hole':
                requested_cut = None
                offset, cut_rows = _first_missing_offset(source, index, kind)
            else:
                raise SliceError('不支持的切片策略: ' + str(cut_policy))
        finally:
            if index is not None:
                index.close()
        if progress:
            progress('[3/3] 已定位，正在复制剩余内容到新文件...')
        written = _copy_suffix(source, output, offset)
    after = source.stat()
    identity_before = (before.st_size, before.st_mtime_ns,
                       getattr(before, 'st_ino', 0))
    identity_after = (after.st_size, after.st_mtime_ns,
                      getattr(after, 'st_ino', 0))
    if identity_after != identity_before:
        try:
            output.unlink()
        except FileNotFoundError:
            pass
        raise SliceError('生成期间原始文件发生变化，已删除输出')
    ignored = [str(item['path']) for item in records
               if item['kind'] in ('registry', 'unsupported')]
    summary = {
        'ok': True, 'mode': kind, 'group': selected,
        'group_selection': selection,
        'candidate_groups': group_summaries,
        'source': str(source), 'source_bytes': int(before.st_size),
        'source_unchanged': True, 'database_files': database_count,
        'progress_files': progress_count,
        'durable_processed_records': processed,
        'cut_policy': cut_policy,
        'overlap_lines': max(0, int(overlap_lines)),
        'cut_after_physical_lines': cut_rows,
        # Compatibility aliases for older callers.  In count mode these now
        # carry the requested physical-line boundary, not parser-valid rows.
        'cut_after_valid_rows': cut_rows,
        'first_unprocessed_valid_row': cut_rows,
        'requested_cut_after_rows': requested_cut,
        'source_index': source_hint['path'] if source_hint else '',
        'source_index_checkpoint_row': source_hint['row'] if source_hint else 0,
        'slice_start_byte': int(offset), 'slice_bytes': int(written),
        'output': str(output), 'ignored_databases': ignored,
        'source_identity_warnings': identity_warnings,
        'policy': ('durable_count_minus_overlap_physical_lines_to_eof'
                   if cut_policy == 'count'
                   else 'first_hole_to_eof'),
    }
    summary_path = Path(str(output) + '.summary.json')
    summary_path.write_text(json.dumps(
        summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return summary


def build_parser():
    parser = argparse.ArgumentParser(
        description='V7 数据库 + 原始 TXT -> 按已验证数量切出剩余范围')
    parser.add_argument('source', help='原始账号 TXT（可以约 2GB）')
    parser.add_argument('database', nargs='+', help='V7 SQLite 文件或包含它们的 data 目录')
    parser.add_argument('-o', '--output', default='', help='输出 TXT')
    parser.add_argument('--group', default='', help='多任务时指定脚本列出的组标识')
    parser.add_argument('--allow-source-mismatch', action='store_true',
                        help='只在确认原始 TXT 仅被复制或移动时允许路径/时间不同')
    parser.add_argument('--cut-policy', choices=('count', 'first-hole'),
                        default='count',
                        help='count=按已持久化条数估算；first-hole=从第一个空洞开始')
    parser.add_argument('--overlap-lines', type=int, default=0,
                        help='计数模式向前重复多少条，默认 0')
    parser.add_argument('--prefer-live-count', action='store_true',
                        help='有 live-pN.json 时直接汇总 done，跳过大型 SQLite 扫描')
    parser.add_argument('--prefer-source-index', action='store_true',
                        help='优先用 data/source-indexes 跳到最近行检查点')
    parser.add_argument('--list-groups', action='store_true', help='只列出数据库中的任务组')
    return parser


def main(argv=None):
    _console_utf8()
    args = build_parser().parse_args(argv)
    source = Path(args.source).expanduser().resolve()
    output = (Path(args.output).expanduser().resolve() if args.output else
              source.with_name(source.stem + '-V7剩余范围.txt'))
    try:
        if args.list_groups:
            databases = _discover_databases(args.database)
            with tempfile.TemporaryDirectory(prefix='v7-list-') as temporary:
                records, groups = inspect_groups(databases, Path(temporary))
            print(json.dumps({name: {
                'kind': items[0]['kind'],
                'records': sum(item['count'] for item in items),
                'databases': [str(item['path']) for item in items]}
                for name, items in groups.items()}, ensure_ascii=False, indent=2))
            return 0
        result = prepare_remaining(
            source, args.database, output, args.group,
            allow_source_mismatch=args.allow_source_mismatch,
            cut_policy=args.cut_policy, overlap_lines=args.overlap_lines,
            progress=lambda message: print(message, flush=True),
            prefer_live_count=args.prefer_live_count,
            prefer_source_index=args.prefer_source_index)
    except (OSError, sqlite3.DatabaseError, SliceError, ValueError) as exc:
        print('错误: ' + str(exc), file=sys.stderr)
        return 2
    print('生成完成')
    print(f'  账本类型: {result["mode"]}')
    print(f'  自动选择任务组: {result["group"]}')
    print(f'  合并数据库文件: {result["database_files"]}')
    if result['progress_files']:
        print(f'  读取进程快照文件: {result["progress_files"]}')
    print(f'  已持久化记录: {result["durable_processed_records"]:,}')
    if result['source_identity_warnings']:
        print('  源身份提示: '
              + ','.join(result['source_identity_warnings'])
              + '（已按大概计数继续）')
    print(f'  切片策略: {result["cut_policy"]}')
    print(f'  跳过原文件物理行: {result["cut_after_physical_lines"]:,}')
    print(f'  切片起点字节: {result["slice_start_byte"]:,}')
    print(f'  切片大小: {result["slice_bytes"] / 1073741824:.3f} GiB')
    print(f'  输出: {result["output"]}')
    if result['cut_policy'] == 'count':
        print('  说明: 已完成 N 条时跳过原文件前 N 行，复制到文件末尾')
    else:
        print('  说明: 从第一个并发空洞开始，可能包含更多重复账号')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
