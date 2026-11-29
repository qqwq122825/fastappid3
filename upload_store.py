"""Bounded-memory storage for large account-file uploads.

This module owns the file transport boundary: filename sanitising,
incremental UTF-8 validation, partial-file cleanup and atomic publication.
Account selection and analysis remain in ``web.py``.
"""
from __future__ import annotations

import codecs
import os
import threading
import time


MAX_UPLOAD_BYTES = 8 * 1024 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024


class UploadError(Exception):
    """A user-facing upload failure."""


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
                chunk_size: int = UPLOAD_CHUNK_BYTES) -> str:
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
                text = decoder.decode(chunk, final=False)
                if not has_content and text.strip():
                    has_content = True
                handle.write(text)
            tail = decoder.decode(b'', final=True)
            if not has_content and tail.strip():
                has_content = True
            handle.write(tail)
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
