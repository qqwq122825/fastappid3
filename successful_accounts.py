#!/usr/bin/env python3
"""Cross-process successful-account marks; source account files are immutable.

Workers register/consult successful e-mail addresses in SQLite. Legacy cleanup
callers receive a mark-only summary and never delete or rewrite source rows.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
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
        self._initialize_schema()
        # One registry object is shared by every thread in this process.  A
        # single queued connection avoids thousands of SQLite handles at high
        # concurrency; indexed winner lookups are short and WAL readers in the
        # other worker processes remain concurrent.
        self._connection = self._connect(check_same_thread=False)

    @staticmethod
    def _locked(exc):
        return isinstance(exc, sqlite3.OperationalError) and (
            'locked' in str(exc).casefold() or 'busy' in str(exc).casefold())

    def _connect(self, check_same_thread=True):
        deadline = time.monotonic() + 60.0
        delay = 0.02
        while True:
            db = sqlite3.connect(self.path, timeout=60,
                                 check_same_thread=check_same_thread)
            db.execute('PRAGMA busy_timeout=60000')
            try:
                current = str(db.execute('PRAGMA journal_mode').fetchone()[0]).lower()
                if current != 'wal':
                    db.execute('PRAGMA journal_mode=WAL')
                db.execute('PRAGMA synchronous=FULL')
                return db
            except sqlite3.OperationalError as exc:
                db.close()
                if not self._locked(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(0.5, delay * 1.7)

    def _initialize_schema(self):
        deadline = time.monotonic() + 60.0
        delay = 0.02
        while True:
            setup = self._connect()
            try:
                existing = {row[0] for row in setup.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND "
                    "name IN ('winners','metadata','claims')")}
                if existing == {'winners', 'metadata', 'claims'}:
                    return
                setup.executescript("""
                  CREATE TABLE IF NOT EXISTS winners(
                    email TEXT PRIMARY KEY, source_row_id TEXT NOT NULL,
                    credential_sha256 TEXT NOT NULL, confirmed_at REAL NOT NULL);
                  CREATE TABLE IF NOT EXISTS metadata(
                    key TEXT PRIMARY KEY, value TEXT NOT NULL);
                  CREATE TABLE IF NOT EXISTS claims(
                    email TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    expires_at REAL NOT NULL);
                """)
                setup.commit()
                return
            except sqlite3.OperationalError as exc:
                setup.rollback()
                if not self._locked(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(0.5, delay * 1.7)
            finally:
                setup.close()

    def close(self):
        """Close the process-local connection after parent preflight or tests."""
        with self._lock:
            connection = self._connection
            self._connection = None
        if connection is not None:
            connection.close()

    def _db(self):
        if self._connection is None:
            raise RuntimeError('successful-account registry is closed')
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
            deadline = time.monotonic() + 60.0
            delay = 0.02
            while True:
                try:
                    db.execute('BEGIN IMMEDIATE')
                    inserted = db.execute(
                        'INSERT OR IGNORE INTO winners VALUES(?,?,?,?)',
                        (key, str(source_row_id), fingerprint,
                         time.time())).rowcount == 1
                    db.execute('DELETE FROM claims WHERE email=?', (key,))
                    db.commit()
                    return inserted
                except sqlite3.OperationalError as exc:
                    db.rollback()
                    if not self._locked(exc) or time.monotonic() >= deadline:
                        raise
                    time.sleep(delay)
                    delay = min(0.5, delay * 1.7)
                except BaseException:
                    db.rollback()
                    raise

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
    """Legacy finalization hook: report success marks, never rewrite the source.

    Kept for older callers using --cleanup-success or persisted cleanup flags.
    The registry is the only success signal; account files and their byte
    offsets must remain unchanged, including same-email alternative rows.
    Never reuse last_cleanup: older versions cached destructive summaries.
    """
    source = os.path.realpath(str(source_path))
    registry_file = os.path.realpath(str(registry_path))
    if (source == registry_file or
            (os.path.exists(source) and os.path.exists(registry_file)
             and os.path.samefile(source, registry_file))):
        raise ValueError('success registry must not alias the source account file')
    registry = SuccessfulAccountRegistry(registry_file)
    try:
        successful_emails = len(registry.winners())
    finally:
        registry._connection.close()
    return {'ok': True, 'removed_lines': 0,
            'successful_emails': successful_emails,
            'source_path': source, 'source_unchanged': True,
            'mode': 'mark_only', 'reason': 'source_preserved'}
