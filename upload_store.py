"""Bounded-memory storage for large account-file uploads.

This module owns the file transport boundary: filename sanitising,
incremental UTF-8 validation, partial-file cleanup and atomic publication.
Account selection and analysis remain in ``web.py``.
"""
from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
import zipfile


MAX_UPLOAD_BYTES = 40 * 1024 * 1024 * 1024
MAX_EXPANDED_BYTES = 120 * 1024 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
UPLOAD_PART_BYTES = 64 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024
SESSION_TTL_SECONDS = 48 * 60 * 60
_SESSION_ID_RE = re.compile(r'^[0-9a-f]{32}$')
_SESSION_LOCKS = {}
_SESSION_LOCKS_GUARD = threading.Lock()


class UploadError(Exception):
    """A user-facing upload failure."""


_LINE_BREAKS = re.compile(r'\r\n|\r|\n')
MAX_COUNT_LINE_BYTES = 64 * 1024


class UploadLineCounter:
    """Constant-size resumable state: no account/password lines are retained."""

    def __init__(self, state=None):
        state = dict(state or {})
        self.state = dict(physical_lines=0, accounts=0, empty_lines=0,
                          format_errors=0, oversized_lines=0, bytes_counted=0,
                          complete=False, has_content=False, pending_cr=False,
                          line_bytes=0, nonempty=False, account=False,
                          password=False, separator=False, dashes=0)
        self.state.update(state)
        self.decoder = codecs.getincrementaldecoder('utf-8-sig')('strict')
        if 'decoder_flag' in state:
            self.decoder.setstate((bytes.fromhex(state.get('decoder_buffer', '')),
                                   int(state['decoder_flag'])))

    def snapshot(self):
        value = dict(self.state)
        buffer, flag = self.decoder.getstate()
        value.update(decoder_buffer=buffer.hex(), decoder_flag=flag)
        return value

    def public(self):
        keys = ('physical_lines', 'accounts', 'empty_lines', 'format_errors',
                'oversized_lines', 'bytes_counted', 'complete')
        return dict({k: self.state[k] for k in keys}, available=True)

    def _fragment(self, text):
        if not text:
            return
        s = self.state
        s['line_bytes'] += len(text.encode('utf-8'))
        nonempty = bool(text.strip())
        s['nonempty'] |= nonempty
        s['has_content'] |= nonempty
        if s['separator']:
            s['password'] |= nonempty
            return
        probe = '-' * s['dashes'] + text
        account, separator, password = probe.partition('----')
        if separator:
            s['account'] |= bool(account.strip())
            s['separator'], s['password'], s['dashes'] = True, bool(password.strip()), 0
        else:
            trailing = min(3, len(probe) - len(probe.rstrip('-')))
            s['account'] |= bool((probe[:-trailing] if trailing else probe).strip())
            s['dashes'] = trailing

    def _end_line(self, text=''):
        s = self.state
        s['physical_lines'] += 1
        if not s['line_bytes']:
            # Fast path: the whole physical line is in this bounded read.
            stripped = text.strip()
            s['has_content'] |= bool(stripped)
            oversized = (len(text) > MAX_COUNT_LINE_BYTES // 4 and
                         len(text.encode('utf-8')) > MAX_COUNT_LINE_BYTES)
            account, separator, password = stripped.partition('----')
            nonempty = bool(stripped)
            valid = bool(separator and account.strip() and password.strip())
        else:
            self._fragment(text)
            nonempty = s['nonempty']
            oversized = s['line_bytes'] > MAX_COUNT_LINE_BYTES
            valid = s['separator'] and s['account'] and s['password']
        if oversized:
            s['oversized_lines'] += 1
            s['format_errors'] += 1
        elif not nonempty:
            s['empty_lines'] += 1
        elif valid:
            s['accounts'] += 1
        else:
            s['format_errors'] += 1
        s.update(line_bytes=0, nonempty=False, account=False, password=False,
                 separator=False, dashes=0)

    def feed(self, raw, final=False):
        s = self.state
        if s['complete']:
            if raw:
                raise ValueError('counter already finalized')
            return
        text = self.decoder.decode(raw, final=final)
        s['bytes_counted'] += len(raw)
        if text:
            if s['pending_cr'] and text.startswith('\n'):
                text = text[1:]
            s['pending_cr'] = False
            start = 0
            for match in _LINE_BREAKS.finditer(text):
                self._end_line(text[start:match.start()])
                start = match.end()
                s['pending_cr'] = match.group() == '\r' and start == len(text)
            self._fragment(text[start:])
        if final:
            if s['line_bytes']:
                self._end_line()
            s['complete'] = True


def _counts_path(path):
    real = os.path.realpath(path)
    key = hashlib.sha256(os.path.basename(real).encode('utf-8')).hexdigest()
    return os.path.join(os.path.dirname(real), '.upload-counts', key + '.json')


def store_source_counts(path, counts):
    stat = os.stat(path)
    record = dict(path=os.path.realpath(path), size=stat.st_size,
                  mtime_ns=stat.st_mtime_ns, counts=dict(counts))
    target = _counts_path(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    temporary = target + '.tmp'
    with open(temporary, 'w', encoding='utf-8') as handle:
        json.dump(record, handle, separators=(',', ':'))
    os.replace(temporary, target)


def source_counts(path):
    """Read only the tiny identity-bound sidecar; never scan an account file."""
    try:
        stat = os.stat(path)
        with open(_counts_path(path), encoding='utf-8') as handle:
            record = json.load(handle)
        if (record['path'], record['size'], record['mtime_ns']) == (
                os.path.realpath(path), stat.st_size, stat.st_mtime_ns):
            counts = record['counts']
            if counts.get('complete') and counts.get('available'):
                return counts
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def safe_filename(name: str) -> str:
    """Return a flat, portable filename for an untrusted browser name."""
    name = os.path.basename(str(name or 'accounts.txt'))
    return ''.join(c for c in name if c.isalnum() or c in '._-') or 'accounts.txt'


def save_text(upload_dir: str, name: str, content: str) -> str:
    """Persist a legacy in-memory text upload and return its final path."""
    if not isinstance(content, str) or not content.strip():
        raise UploadError('文件内容为空')
    os.makedirs(upload_dir, exist_ok=True)
    path = os.path.join(upload_dir, f'{int(time.time())}-{safe_filename(name)}')
    try:
        with open(path, 'w', encoding='utf-8', newline='') as handle:
            handle.write(content)
    except OSError as exc:
        raise UploadError(str(exc)) from exc
    return path


def stream_text(reader, upload_dir: str, name: str, length: int,
                chunk_size: int = UPLOAD_CHUNK_BYTES, progress=None, counter=None) -> str:
    """Stream a UTF-8/UTF-8-BOM upload to disk and atomically publish it."""
    length = int(length)
    chunk_size = max(1, int(chunk_size))
    if length <= 0:
        raise UploadError('文件内容为空')

    os.makedirs(upload_dir, exist_ok=True)
    partial_dir = os.path.join(upload_dir, '.partial')
    os.makedirs(partial_dir, exist_ok=True)
    nonce = time.time_ns()
    final_path = os.path.join(upload_dir, f'{nonce}-{safe_filename(name)}')
    temporary = os.path.join(
        partial_dir, f'{nonce}-{os.getpid()}-{threading.get_ident()}.part')
    decoder = codecs.getincrementaldecoder('utf-8-sig')('strict')
    remaining = length
    has_content = False

    try:
        with open(temporary, 'w', encoding='utf-8', newline='') as handle:
            while remaining:
                chunk = reader.read(min(chunk_size, remaining))
                if not chunk:
                    raise UploadError(f'上传中断：还差 {remaining} 字节，请重试')
                remaining -= len(chunk)
                if counter is not None:
                    counter.feed(chunk)
                text = decoder.decode(chunk, final=False)
                if not has_content and text.strip():
                    has_content = True
                handle.write(text)
                if progress:
                    progress(length - remaining, length)
            if counter is not None:
                counter.feed(b'', final=True)
            tail = decoder.decode(b'', final=True)
            if not has_content and tail.strip():
                has_content = True
            handle.write(tail)
            if progress:
                progress(length, length)
        if not has_content:
            raise UploadError('文件内容为空')
        os.replace(temporary, final_path)
        return final_path
    except UnicodeDecodeError as exc:
        raise UploadError('文件不是 UTF-8 文本，请转换编码后重试') from exc
    except OSError as exc:
        raise UploadError(str(exc)) from exc
    finally:
        try:
            os.remove(temporary)
        except OSError:
            pass


def _session_root(upload_dir):
    return os.path.join(upload_dir, '.upload-sessions')


def _session_lock(upload_id):
    with _SESSION_LOCKS_GUARD:
        return _SESSION_LOCKS.setdefault(upload_id, threading.Lock())


def _validate_session_id(upload_id):
    upload_id = str(upload_id or '')
    if not _SESSION_ID_RE.fullmatch(upload_id):
        raise UploadError('上传会话无效')
    return upload_id


def _metadata_path(upload_dir, upload_id):
    return os.path.join(_session_root(upload_dir), f'{upload_id}.json')


def _payload_path(upload_dir, upload_id):
    return os.path.join(_session_root(upload_dir), f'{upload_id}.upload')


def _read_metadata(upload_dir, upload_id):
    upload_id = _validate_session_id(upload_id)
    try:
        with open(_metadata_path(upload_dir, upload_id), encoding='utf-8') as handle:
            value = json.load(handle)
    except (OSError, ValueError, TypeError) as exc:
        raise UploadError('上传会话不存在或已过期') from exc
    if not isinstance(value, dict) or value.get('id') != upload_id:
        raise UploadError('上传会话数据损坏')
    return value


def _write_metadata(upload_dir, meta):
    root = _session_root(upload_dir)
    os.makedirs(root, exist_ok=True)
    path = _metadata_path(upload_dir, meta['id'])
    temp = path + '.tmp'
    meta['updated_at'] = time.time()
    with open(temp, 'w', encoding='utf-8') as handle:
        json.dump(meta, handle, ensure_ascii=False, separators=(',', ':'))
    os.replace(temp, path)


def _public_metadata(meta):
    fields = ('id', 'name', 'kind', 'size', 'received', 'phase', 'processed',
              'process_total', 'message', 'error', 'result', 'created_at',
              'updated_at', 'stage_reads', 'line_counts')
    return {key: meta.get(key) for key in fields if key in meta}


def cleanup_sessions(upload_dir, max_age=SESSION_TTL_SECONDS):
    """Remove abandoned session metadata and payloads older than max_age."""
    root = _session_root(upload_dir)
    try:
        names = os.listdir(root)
    except OSError:
        return
    cutoff = time.time() - max_age
    for name in names:
        path = os.path.join(root, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                stem = os.path.basename(path).split('.', 1)[0]
                if _SESSION_ID_RE.fullmatch(stem):
                    with _SESSION_LOCKS_GUARD:
                        _SESSION_LOCKS.pop(stem, None)
        except OSError:
            pass


def create_session(upload_dir, name, size, resume_id=''):
    """Create or resume one persistent, sequential upload session."""
    size = int(size)
    if size <= 0:
        raise UploadError('文件内容为空')
    if size > MAX_UPLOAD_BYTES:
        raise UploadError(f'文件过大（上限 {MAX_UPLOAD_BYTES // 1024**3}GB）')
    name = safe_filename(name)
    suffix = os.path.splitext(name)[1].lower()
    if suffix not in ('.txt', '.zip'):
        raise UploadError('只支持 .txt 或 .zip 文件')
    cleanup_sessions(upload_dir)
    os.makedirs(_session_root(upload_dir), exist_ok=True)
    if resume_id:
        try:
            meta = _read_metadata(upload_dir, resume_id)
            if (meta.get('name'), meta.get('size')) == (name, size) and \
                    meta.get('phase') != 'error':
                return _public_metadata(meta)
        except UploadError:
            pass
    free = shutil.disk_usage(upload_dir).free
    if free < size + 512 * 1024 * 1024:
        raise UploadError('服务器磁盘空间不足，无法接收该文件')
    upload_id = secrets.token_hex(16)
    meta = {'id': upload_id, 'name': name, 'kind': suffix[1:], 'size': size,
            'received': 0, 'phase': 'uploading', 'processed': 0,
            'process_total': size, 'message': '等待上传', 'error': '',
            'stage_reads': {'upload': 0, 'verification': 0,
                            'extraction': 0, 'preparation': 0},
            'created_at': time.time(), 'updated_at': time.time()}
    with open(_payload_path(upload_dir, upload_id), 'xb'):
        pass
    _write_metadata(upload_dir, meta)
    return _public_metadata(meta)


def append_session(reader, upload_dir, upload_id, offset, length,
                   chunk_size=UPLOAD_CHUNK_BYTES):
    """Append one bounded part. Parts are sequential and safe to retry."""
    upload_id = _validate_session_id(upload_id)
    offset, length = int(offset), int(length)
    if length <= 0 or length > UPLOAD_PART_BYTES:
        raise UploadError(f'分片大小必须在 1 到 {UPLOAD_PART_BYTES // 1024**2}MB')
    lock = _session_lock(upload_id)
    with lock:
        meta = _read_metadata(upload_dir, upload_id)
        if meta.get('phase') != 'uploading':
            raise UploadError('上传会话已结束，不能继续写入')
        received = int(meta.get('received') or 0)
        if offset < received and offset + length <= received:
            # The server may have committed a part whose HTTP response was
            # lost. Drain the retried body and acknowledge the persisted
            # offset without appending duplicate bytes.
            remaining = length
            while remaining:
                chunk = reader.read(min(int(chunk_size), remaining))
                if not chunk:
                    raise UploadError(f'重复分片上传中断：还差 {remaining} 字节')
                remaining -= len(chunk)
            return _public_metadata(meta)
        if offset != received:
            raise UploadError(f'分片偏移不匹配，应从 {meta.get("received", 0)} 继续')
        if offset + length > int(meta['size']):
            raise UploadError('分片超过声明的文件大小')
        remaining = length
        path = _payload_path(upload_dir, upload_id)
        try:
            with open(path, 'r+b') as handle:
                handle.seek(offset)
                while remaining:
                    chunk = reader.read(min(int(chunk_size), remaining))
                    if not chunk:
                        handle.truncate(offset)
                        raise UploadError(f'分片上传中断：还差 {remaining} 字节')
                    handle.write(chunk)
                    remaining -= len(chunk)
                handle.truncate(offset + length)
                handle.flush()
                # Metadata must never advertise bytes that are still only in
                # the process cache: one fsync per 64MB part keeps resume
                # offsets valid after a service or machine restart.
                os.fsync(handle.fileno())
        except OSError as exc:
            with open(path, 'r+b') as handle:
                handle.truncate(offset)
            raise UploadError(str(exc)) from exc
        meta['received'] = offset + length
        meta['processed'] = meta['received']
        stage_reads = dict(meta.get('stage_reads') or {})
        stage_reads['upload'] = meta['received']
        meta['stage_reads'] = stage_reads
        meta['message'] = '正在上传'
        _write_metadata(upload_dir, meta)
        return _public_metadata(meta)


def session_status(upload_dir, upload_id):
    with _session_lock(str(upload_id or '')):
        return _public_metadata(_read_metadata(upload_dir, upload_id))


def session_record(upload_dir, upload_id):
    """Return private server metadata; never send this object to clients."""
    with _session_lock(str(upload_id or '')):
        return dict(_read_metadata(upload_dir, upload_id))


def claim_finalize(upload_dir, upload_id):
    """Atomically transition a complete upload into the processing queue."""
    upload_id = _validate_session_id(upload_id)
    with _session_lock(upload_id):
        meta = _read_metadata(upload_dir, upload_id)
        if meta.get('phase') in ('queued', 'validating', 'extracting', 'analyzing',
                                 'preparing',
                                 'done', 'error'):
            return False, _public_metadata(meta)
        if int(meta.get('received') or 0) != int(meta.get('size') or 0):
            raise UploadError('文件尚未上传完成')
        meta.update(phase='queued', processed=0, process_total=meta['size'],
                    message='已上传，等待服务器处理')
        _write_metadata(upload_dir, meta)
        return True, _public_metadata(meta)


def update_session(upload_dir, upload_id, **changes):
    upload_id = _validate_session_id(upload_id)
    with _session_lock(upload_id):
        meta = _read_metadata(upload_dir, upload_id)
        meta.update(changes)
        _write_metadata(upload_dir, meta)
        return _public_metadata(meta)


def _zip_member(archive):
    files = [item for item in archive.infolist() if not item.is_dir()]
    if len(files) != 1:
        raise UploadError('ZIP 必须且只能包含一个 TXT 文件')
    item = files[0]
    normalized = item.filename.replace('\\', '/')
    if normalized.startswith('/') or '..' in normalized.split('/'):
        raise UploadError('ZIP 内文件路径不安全')
    if not normalized.lower().endswith('.txt'):
        raise UploadError('ZIP 内唯一文件必须是 TXT')
    if item.flag_bits & 1:
        raise UploadError('不支持加密 ZIP')
    if ((item.external_attr >> 16) & 0o170000) == 0o120000:
        raise UploadError('ZIP 内不能包含符号链接')
    if item.file_size > MAX_EXPANDED_BYTES:
        raise UploadError(f'解压后文件超过 {MAX_EXPANDED_BYTES // 1024**3}GB 上限')
    ratio = item.file_size / max(1, item.compress_size)
    if ratio > MAX_COMPRESSION_RATIO:
        raise UploadError(f'ZIP 压缩比超过 {MAX_COMPRESSION_RATIO} 倍安全上限')
    return item


def _validate_text_file(path, progress=None, chunk_size=UPLOAD_CHUNK_BYTES, counter=None):
    """Validate a disk file as non-empty UTF-8 without making another copy."""
    size = os.path.getsize(path)
    decoder = codecs.getincrementaldecoder('utf-8-sig')('strict')
    done = 0
    has_content = False
    try:
        with open(path, 'rb') as source:
            has_bom = source.read(3) == codecs.BOM_UTF8
            source.seek(0)
            while True:
                chunk = source.read(chunk_size)
                if not chunk:
                    break
                done += len(chunk)
                if counter is not None:
                    counter.feed(chunk)
                text = decoder.decode(chunk, final=False)
                if not has_content and text.strip():
                    has_content = True
                if progress:
                    progress(done, size)
            if counter is not None:
                counter.feed(b'', final=True)
            tail = decoder.decode(b'', final=True)
            if not has_content and tail.strip():
                has_content = True
    except UnicodeDecodeError as exc:
        raise UploadError('文件不是 UTF-8 文本，请转换编码后重试') from exc
    if not has_content:
        raise UploadError('文件内容为空')
    return has_bom


def count_text_source(path, progress=None, chunk_size=UPLOAD_CHUNK_BYTES):
    """Count one UTF-8 TXT in a single bounded-memory pass and cache totals."""
    cached = source_counts(path)
    if cached:
        if progress:
            size = os.path.getsize(path)
            progress(size, size)
        return cached
    size = os.path.getsize(path)
    counter = UploadLineCounter()
    done = 0
    try:
        with open(path, 'rb') as source:
            while True:
                chunk = source.read(max(1, int(chunk_size)))
                if not chunk:
                    break
                counter.feed(chunk)
                done += len(chunk)
                if progress:
                    progress(done, size)
        counter.feed(b'', final=True)
    except UnicodeDecodeError as exc:
        raise UploadError('文件不是 UTF-8 文本，请转换编码后重试') from exc
    if not counter.state.get('has_content'):
        raise UploadError('文件内容为空')
    counts = counter.public()
    store_source_counts(path, counts)
    return counts


def finalize_session(upload_dir, upload_id):
    """Validate TXT or safely stream one TXT member out of a ZIP archive."""
    upload_id = _validate_session_id(upload_id)
    meta = _read_metadata(upload_dir, upload_id)
    if meta.get('phase') not in ('queued', 'validating', 'extracting'):
        raise UploadError('上传会话尚未进入处理队列')
    payload = _payload_path(upload_dir, upload_id)
    counter = None

    def progress(done, total):
        # Persist at roughly 64MB intervals; callers may poll once per second.
        previous = int(meta.get('processed') or 0)
        if done == total or done - previous >= UPLOAD_PART_BYTES:
            meta['processed'], meta['process_total'] = done, total
            stage_reads = dict(meta.get('stage_reads') or {})
            if meta.get('phase') == 'extracting':
                stage_reads['extraction'] = done
            elif meta.get('phase') == 'validating':
                stage_reads['verification'] = done
            meta['stage_reads'] = stage_reads
            _write_metadata(upload_dir, meta)

    try:
        if meta['kind'] == 'zip':
            meta.update(phase='extracting', message='正在安全解压 ZIP', processed=0)
            _write_metadata(upload_dir, meta)
            try:
                archive = zipfile.ZipFile(payload)
            except (OSError, zipfile.BadZipFile) as exc:
                raise UploadError('ZIP 文件损坏或格式不受支持') from exc
            with archive:
                item = _zip_member(archive)
                free = shutil.disk_usage(upload_dir).free
                if free < item.file_size + 512 * 1024 * 1024:
                    raise UploadError('服务器磁盘空间不足，无法解压该文件')
                meta['process_total'] = item.file_size
                output_name = os.path.splitext(meta['name'])[0] + '.txt'
                with archive.open(item, 'r') as source:
                    final_path = stream_text(source, upload_dir, output_name,
                                             item.file_size, progress=progress)
        else:
            meta.update(phase='validating', message='正在校验 TXT', processed=0,
                        process_total=meta['size'])
            _write_metadata(upload_dir, meta)
            if os.path.getsize(payload) != int(meta['size']):
                raise UploadError('上传文件大小与会话不符，请重新上传')
            has_bom = _validate_text_file(payload, progress=progress)
            if has_bom:
                free = shutil.disk_usage(upload_dir).free
                if free < meta['size'] + 512 * 1024 * 1024:
                    raise UploadError('服务器磁盘空间不足，无法规范化 BOM 文本')
                with open(payload, 'rb') as source:
                    final_path = stream_text(source, upload_dir, meta['name'],
                                             meta['size'], progress=progress)
            else:
                final_path = os.path.join(
                    upload_dir, f'{time.time_ns()}-{safe_filename(meta["name"])}')
                os.replace(payload, final_path)
        try:
            os.remove(payload)
        except OSError:
            pass
        # Persist the published file before returning so a web-process restart
        # can resume analysis without extracting/copying the payload again.
        meta['final_path'] = final_path
        _write_metadata(upload_dir, meta)
        return final_path
    except Exception as exc:
        if isinstance(exc, UploadError):
            raise
        raise UploadError(str(exc)) from exc
