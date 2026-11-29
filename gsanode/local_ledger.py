"""Versioned SQLite fact ledger for resumable local result execution."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Iterable, Iterator


LOCAL_RESULT_VERSION = 1
CHECKPOINT_VERSION = 1


class LedgerIdentityError(RuntimeError):
    pass


class LocalResultLedger:
    """One process-owned durable result ledger.

    SQLite is the fact source. JSONL is a compatibility projection that can be
    rebuilt after a torn write; a row is resumable only after its SQLite
    transaction commits.
    """

    def __init__(self, path: str | Path, *, source_identity: str,
                 row_start: int, row_count: int):
        self.path = str(Path(path).resolve())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.source_identity = str(source_identity)
        self.row_start = int(row_start)
        self.row_count = int(row_count)
        self.row_stop = self.row_start + self.row_count
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self._db.execute('PRAGMA journal_mode=WAL')
        self._db.execute('PRAGMA synchronous=FULL')
        self._db.execute('PRAGMA temp_store=FILE')
        self._db.execute('PRAGMA cache_size=-8192')
        self._create_or_validate()

    @classmethod
    def open_existing(cls, path: str | Path) -> "LocalResultLedger":
        probe = sqlite3.connect(str(path), timeout=30)
        try:
            meta = dict(probe.execute('SELECT key,value FROM meta'))
        finally:
            probe.close()
        return cls(
            path, source_identity=meta['source_identity'],
            row_start=int(meta['row_start']), row_count=int(meta['row_count']))

    def _create_or_validate(self):
        self._db.executescript('''
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS results(
            row_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL,
            email TEXT NOT NULL,
            payload TEXT NOT NULL,
            committed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
          );
          CREATE INDEX IF NOT EXISTS results_status_row
            ON results(status, row_id DESC);
          CREATE INDEX IF NOT EXISTS results_email
            ON results(email);
        ''')
        expected = {
            'local_result_version': str(LOCAL_RESULT_VERSION),
            'checkpoint_version': str(CHECKPOINT_VERSION),
            'source_identity': self.source_identity,
            'row_start': str(self.row_start),
            'row_count': str(self.row_count),
        }
        existing = dict(self._db.execute('SELECT key,value FROM meta'))
        if existing:
            mismatch = [key for key, value in expected.items()
                        if existing.get(key) != value]
            if mismatch:
                raise LedgerIdentityError(
                    'ledger identity mismatch: ' + ','.join(mismatch))
        else:
            self._db.executemany(
                'INSERT INTO meta(key,value) VALUES(?,?)', expected.items())
            self._db.execute(
                'INSERT INTO meta(key,value) VALUES(?,?)',
                ('committed_prefix', str(self.row_start)))
            self._db.commit()

    @property
    def committed_prefix(self) -> int:
        row = self._db.execute(
            "SELECT value FROM meta WHERE key='committed_prefix'").fetchone()
        return int(row[0]) if row else self.row_start

    def _advance_prefix(self, cursor) -> int:
        prefix = self.committed_prefix
        while prefix < self.row_stop:
            rows = cursor.execute(
                'SELECT row_id FROM results WHERE row_id>=? AND row_id<? '
                'ORDER BY row_id LIMIT 8192', (prefix, self.row_stop)).fetchall()
            if not rows:
                break
            before = prefix
            for (row_id,) in rows:
                if row_id != prefix:
                    break
                prefix += 1
            if prefix == before or len(rows) < 8192:
                break
        cursor.execute(
            "INSERT INTO meta(key,value) VALUES('committed_prefix',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(prefix),))
        return prefix

    def commit_batch(self, rows: Iterable[dict]) -> dict:
        values = []
        for row in rows:
            row_id = int(row['source_row_id'])
            if not self.row_start <= row_id < self.row_stop:
                raise ValueError('result row_id is outside ledger range')
            payload = json.dumps(row, ensure_ascii=False, separators=(',', ':'))
            values.append((row_id, str(row.get('status') or 'unknown'),
                           str(row.get('email') or ''), payload))
        if not values:
            return self.checkpoint()
        with self._lock, self._db:
            self._db.executemany(
                'INSERT INTO results(row_id,status,email,payload) VALUES(?,?,?,?) '
                'ON CONFLICT(row_id) DO NOTHING', values)
            prefix = self._advance_prefix(self._db)
        state = self.checkpoint()
        state['committed_prefix'] = prefix
        return state

    def checkpoint(self) -> dict:
        with self._lock:
            count = int(self._db.execute('SELECT COUNT(*) FROM results').fetchone()[0])
            prefix = self.committed_prefix
        return {
            'checkpoint_version': CHECKPOINT_VERSION,
            'local_result_version': LOCAL_RESULT_VERSION,
            'row_start': self.row_start, 'row_count': self.row_count,
            'committed': count, 'committed_prefix': prefix,
            'out_of_order': max(0, count - (prefix - self.row_start)),
            'complete': count == self.row_count,
        }

    def status_counts(self) -> dict[str, int]:
        with self._lock:
            return {str(status): int(count) for status, count in
                    self._db.execute(
                        'SELECT status,COUNT(*) FROM results GROUP BY status')}

    def iter_committed_ids(self) -> Iterator[int]:
        reader = sqlite3.connect(self.path, timeout=30)
        try:
            cursor = reader.execute('SELECT row_id FROM results ORDER BY row_id')
            for (row_id,) in cursor:
                yield int(row_id)
        finally:
            reader.close()

    def filter_uncommitted(self, rows):
        """Merge a sorted source range with sorted committed IDs in O(1) memory."""
        committed = iter(self.iter_committed_ids())
        current = next(committed, None)
        for row in rows:
            row_id = int(row[0])
            while current is not None and current < row_id:
                current = next(committed, None)
            if current == row_id:
                current = next(committed, None)
                continue
            yield row

    def page(self, status='all', query='', limit=60, skip=0) -> dict:
        clauses = []
        params = []
        if status == 'other':
            clauses.append("status IN ('undetermined','error','need_mac')")
        elif status not in ('', 'all'):
            clauses.append('status=?'); params.append(status)
        if query:
            clauses.append('LOWER(email) LIKE ?')
            params.append('%' + str(query).casefold() + '%')
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        with self._lock:
            total = int(self._db.execute(
                'SELECT COUNT(*) FROM results' + where, params).fetchone()[0])
            payloads = self._db.execute(
                'SELECT payload FROM results' + where +
                ' ORDER BY row_id DESC LIMIT ? OFFSET ?',
                (*params, max(0, int(limit)), max(0, int(skip)))).fetchall()
            maximum = self._db.execute('SELECT MAX(row_id) FROM results').fetchone()[0]
        rows = [json.loads(payload) for (payload,) in payloads]
        return {'total': total, 'rows': rows,
                'revision': f'{total}:{maximum if maximum is not None else -1}'}

    def iter_rows(self, status='all') -> Iterator[dict]:
        clauses = ''
        params = ()
        if status == 'other':
            clauses = " WHERE status IN ('undetermined','error','need_mac')"
        elif status not in ('', 'all'):
            clauses = ' WHERE status=?'; params = (status,)
        cursor = self._db.execute(
            'SELECT payload FROM results' + clauses + ' ORDER BY row_id', params)
        for (payload,) in cursor:
            yield json.loads(payload)

    def rebuild_jsonl(self, path: str | Path) -> None:
        target = Path(path)
        temp = target.with_name(f'.{target.name}.{os.getpid()}.rebuild')
        with temp.open('w', encoding='utf-8') as handle:
            for row in self.iter_rows('all'):
                public = dict(row)
                public.pop('password', None)
                handle.write(json.dumps(public, ensure_ascii=False) + '\n')
            handle.flush(); os.fsync(handle.fileno())
        os.replace(temp, target)

    def close(self):
        with self._lock:
            self._db.close()
