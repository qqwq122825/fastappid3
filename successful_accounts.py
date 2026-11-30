#!/usr/bin/env python3
"""Cross-process successful-account registry and safe source compaction.

Workers only register/consult successful e-mail addresses while a task is
running.  The source is compacted atomically *after* every worker has exited,
so byte offsets and prepared indexes can never change underneath readers.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import threading
import time
from pathlib import Path


def normalize_email(value):
    return str(value or '').strip().casefold()


def credential_fingerprint(email, password):
    payload = (normalize_email(email) + '\0' + str(password or '')).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def _parse_account_line(raw):
    body = raw.rstrip(b'\r\n')
    if b'----' not in body:
        return None
    email, password = body.split(b'----', 1)
    email = email.decode('utf-8-sig', errors='replace').strip()
    password = password.decode('utf-8', errors='replace').strip()
    if not email:
        return None
    return normalize_email(email), credential_fingerprint(email, password)


class SuccessfulAccountRegistry:
    """SQLite fact store shared by every thread and worker process."""

    def __init__(self, path):
        self.path = os.path.realpath(str(path))
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        self._lock = threading.Lock()
        setup = self._connect()
        try:
            db = setup
            db.execute('''CREATE TABLE IF NOT EXISTS winners(
                email TEXT PRIMARY KEY,
                source_row_id TEXT NOT NULL,
                credential_sha256 TEXT NOT NULL,
                confirmed_at REAL NOT NULL
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS metadata(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS claims(
                email TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                expires_at REAL NOT NULL
            )''')
            db.commit()
        finally:
            setup.close()
        # One registry object is shared by every thread in this process.  A
        # single queued connection avoids thousands of SQLite handles at high
        # concurrency; indexed winner lookups are short and WAL readers in the
        # other worker processes remain concurrent.
        self._connection = self._connect(check_same_thread=False)

    def _connect(self, check_same_thread=True):
        db = sqlite3.connect(self.path, timeout=30,
                             check_same_thread=check_same_thread)
        db.execute('PRAGMA busy_timeout=30000')
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=FULL')
        return db

    def _db(self):
        return self._connection

    def winner(self, email):
        key = normalize_email(email)
        if not key:
            return None
        with self._lock:
            row = self._db().execute(
                'SELECT source_row_id,credential_sha256,confirmed_at '
                'FROM winners WHERE email=?', (key,)).fetchone()
        if row is None:
            return None
        return {'email': key, 'source_row_id': row[0],
                'credential_sha256': row[1], 'confirmed_at': row[2]}

    def claim(self, email, owner, lease_seconds=300):
        """Skip only work that had not started when success became visible.

        Multiple passwords for the same e-mail may already be in flight.  They
        are deliberately allowed to continue in parallel; serializing them
        here collapses high-concurrency merged files to one request per e-mail.
        """
        key, owner = normalize_email(email), str(owner)
        if not key or not owner:
            return {'state': 'acquired', 'owner': owner}
        with self._lock:
            winner = self._db().execute(
                'SELECT source_row_id,credential_sha256,confirmed_at '
                'FROM winners WHERE email=?', (key,)).fetchone()
        if winner is not None:
            return {'state': 'successful', 'email': key,
                    'source_row_id': winner[0],
                    'credential_sha256': winner[1],
                    'confirmed_at': winner[2]}
        return {'state': 'acquired', 'owner': owner}

    def release(self, email, owner):
        # Parallel in-flight passwords do not create claims.  Wrong passwords
        # therefore require no shared-database write at all.
        return None

    def mark_success(self, email, source_row_id, password, owner=None):
        """Keep the first confirmed password; never persist plaintext secrets."""
        key = normalize_email(email)
        if not key:
            return False
        fingerprint = credential_fingerprint(key, password)
        with self._lock:
            db = self._db()
            db.execute('BEGIN IMMEDIATE')
            try:
                inserted = db.execute(
                    'INSERT OR IGNORE INTO winners VALUES(?,?,?,?)',
                    (key, str(source_row_id), fingerprint,
                     time.time())).rowcount == 1
                # Clear claims left by older builds; the parallel model does
                # not create them, and a winner is the cross-process signal.
                db.execute('DELETE FROM claims WHERE email=?', (key,))
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return inserted

    def winners(self):
        with self._lock:
            rows = self._db().execute(
                'SELECT email,source_row_id,credential_sha256,confirmed_at '
                'FROM winners ORDER BY email').fetchall()
        return {row[0]: {'email': row[0], 'source_row_id': row[1],
                         'credential_sha256': row[2], 'confirmed_at': row[3]}
                for row in rows}

    def metadata(self, key):
        with self._lock:
            row = self._db().execute(
                'SELECT value FROM metadata WHERE key=?', (str(key),)).fetchone()
        return json.loads(row[0]) if row else None

    def set_metadata(self, key, value):
        with self._lock:
            db = self._db()
            db.execute('INSERT OR REPLACE INTO metadata VALUES(?,?)',
                       (str(key), json.dumps(value, ensure_ascii=False,
                                             separators=(',', ':'))))
            db.commit()


def _source_identity(path):
    value = os.stat(path)
    return {'path': os.path.realpath(path), 'size': int(value.st_size),
            'mtime_ns': int(value.st_mtime_ns)}


def compact_successful_accounts(source_path, registry_path):
    """Retain the winning line and atomically remove later same-email lines.

    A two-pass check proves the registered winning credential still exists in
    the current file.  If it does not, that e-mail is left untouched rather
    than risking deletion from a changed source.
    """
    source = os.path.realpath(str(source_path))
    registry = SuccessfulAccountRegistry(registry_path)
    winners = registry.winners()
    winner_version = hashlib.sha256(json.dumps(
        [(key, value['credential_sha256']) for key, value in winners.items()],
        ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
    before = _source_identity(source)
    cached = registry.metadata('last_cleanup')
    if (cached and cached.get('source_after') == before
            and cached.get('winner_version') == winner_version):
        return dict(cached.get('summary') or {}, cached=True)
    if not winners:
        summary = {'ok': True, 'removed_lines': 0, 'successful_emails': 0,
                   'reason': 'no_successful_accounts'}
        registry.set_metadata('last_cleanup',
                              {'source_after': before, 'summary': summary,
                               'winner_version': winner_version})
        return summary

    found = set()
    with open(source, 'rb') as handle:
        for raw in handle:
            parsed = _parse_account_line(raw)
            if not parsed:
                continue
            email, fingerprint = parsed
            winner = winners.get(email)
            if winner and fingerprint == winner['credential_sha256']:
                found.add(email)
    eligible = found
    source_mode = stat.S_IMODE(os.stat(source).st_mode)
    parent = os.path.dirname(source) or '.'
    descriptor, temporary = tempfile.mkstemp(
        prefix='.' + os.path.basename(source) + '.success-cleanup-', dir=parent)
    removed = kept_winners = total = 0
    kept = set()
    try:
        with os.fdopen(descriptor, 'wb') as output, open(source, 'rb') as input_file:
            for raw in input_file:
                total += 1
                parsed = _parse_account_line(raw)
                if not parsed or parsed[0] not in eligible:
                    output.write(raw)
                    continue
                email, fingerprint = parsed
                winner = winners[email]
                if email not in kept:
                    output.write(raw)
                    if fingerprint == winner['credential_sha256']:
                        kept.add(email)
                        kept_winners += 1
                else:
                    removed += 1
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, source_mode)
        # Refuse to replace a file changed during either pass.
        if _source_identity(source) != before:
            raise RuntimeError('source changed during successful-account cleanup')
        os.replace(temporary, source)
        try:
            directory_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            # Windows cannot fsync directory handles; os.replace is still
            # atomic on the same volume.
            pass
    finally:
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass
    after = _source_identity(source)
    summary = {'ok': True, 'removed_lines': removed,
               'successful_emails': len(eligible),
               'winning_lines_kept': kept_winners,
               'total_lines_before': total,
               'source_path': source}
    registry.set_metadata('last_cleanup',
                          {'source_after': after, 'summary': summary,
                           'winner_version': winner_version})
    return summary
