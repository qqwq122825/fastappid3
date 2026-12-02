"""Versioned SQLite fact ledger for resumable local result execution."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import sqlite3
import threading
from typing import Iterable, Iterator


LOCAL_RESULT_VERSION = 1
CHECKPOINT_VERSION = 1
# Shared by the cards, read-only pages, searches and export filters.
OTHER_RESULT_STATUSES = ('undetermined', 'error', 'need_mac')
OTHER_STATUS_SQL = 'status IN (' + ','.join('?' for _ in OTHER_RESULT_STATUSES) + ')'
_EXACT_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+$')


def email_query_sql(query):
    """Use an indexable equality for complete emails; fragments stay fuzzy."""
    value = str(query or '').strip()
    if not value:
        return '', [], False
    if _EXACT_EMAIL_RE.fullmatch(value):
        return 'email=? COLLATE NOCASE', [value], True
    return 'email LIKE ? COLLATE NOCASE', ['%' + value + '%'], False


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
        self._db = sqlite3.connect(self.path, timeout=60, check_same_thread=False)
        self._db.execute('PRAGMA busy_timeout=60000')
        self._db.execute('PRAGMA journal_mode=WAL')
        self._db.execute('PRAGMA synchronous=FULL')
        self._db.execute('PRAGMA temp_store=FILE')
        self._db.execute('PRAGMA cache_size=-8192')
        try:
            self._create_or_validate()
        except BaseException:
            self._db.close()
            raise

    @classmethod
    def open_existing(cls, path: str | Path) -> "LocalResultLedger":
        probe = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=30)
        try:
            if probe.execute("SELECT 1 FROM sqlite_master WHERE name='byte_meta'").fetchone():
                raise LedgerIdentityError('byte ledger requires ByteResultLedger')
            meta = dict(probe.execute('SELECT key,value FROM meta'))
        finally:
            probe.close()
        return cls(
            path, source_identity=meta['source_identity'],
            row_start=int(meta['row_start']), row_count=int(meta['row_count']))

    def _create_or_validate(self):
        if self._db.execute("SELECT 1 FROM sqlite_master WHERE name='byte_meta'").fetchone():
            raise LedgerIdentityError('cannot mix dense row IDs with byte-offset ledger')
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
          CREATE INDEX IF NOT EXISTS results_email_nocase
            ON results(email COLLATE NOCASE);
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
            clauses.append(OTHER_STATUS_SQL)
            params.extend(OTHER_RESULT_STATUSES)
        elif status not in ('', 'all'):
            clauses.append('status=?'); params.append(status)
        if query:
            email_sql, email_params, _ = email_query_sql(query)
            clauses.append(email_sql); params.extend(email_params)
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
            clauses = ' WHERE ' + OTHER_STATUS_SQL
            params = OTHER_RESULT_STATUSES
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


class LedgerOwnershipError(RuntimeError):
    """A live writer still owns either the ledger or its JSONL projection."""


class LedgerCorruptionError(RuntimeError):
    """Committed storage cannot be reconciled without losing confirmed facts."""


class ByteResultLedger:
    """Schema-3 byte-line fact ledger, deliberately separate from dense IDs.

    Holds cross-process ownership throughout recovery and append. Only valid
    terminals enter JSONL; all physical line kinds enter SQLite. A successful
    SQLite commit is the sole acknowledgement. The optional fault hook is for
    offline F1 injection, NOT evidence of system-crash/power-loss durability.
    """

    SCHEMA = 3
    MAX_BATCH_ROWS = 1000
    MAX_BATCH_BYTES = 1024 * 1024
    MAX_RESULT_BYTES = 128 * 1024
    MAX_DETAIL_BYTES = 16 * 1024

    @classmethod
    def open_existing(cls, path, *, jsonl_path):
        """Open a byte ledger using its immutable stored manifest."""
        resolved = Path(path).resolve()
        probe = sqlite3.connect(resolved.as_uri() + '?mode=ro', uri=True, timeout=1)
        try:
            row = probe.execute(
                "SELECT value FROM byte_meta WHERE key='manifest'").fetchone()
            if row is None:
                raise LedgerIdentityError('byte ledger manifest is missing')
            manifest = json.loads(row[0])
        except sqlite3.DatabaseError as exc:
            raise LedgerCorruptionError('invalid byte ledger metadata') from exc
        finally:
            probe.close()
        return cls(resolved, jsonl_path=jsonl_path, manifest=manifest)

    def __init__(self, path, *, jsonl_path, manifest, fault_hook=None):
        import portalocker
        self.path = os.path.normcase(str(Path(path).resolve()))
        self.jsonl_path = os.path.normcase(str(Path(jsonl_path).resolve()))
        if self.path == self.jsonl_path:
            raise ValueError('ledger and JSONL paths must differ')
        self._manifest = json.loads(self._json(manifest))
        self._validate_manifest()
        self._mutex = threading.RLock()
        self._fault_hook = fault_hook or (lambda point: None)
        self._ownership = []
        self._db = None
        self._closed = False
        self._broken = False
        try:
            for name in sorted((self.path, self.jsonl_path)):
                Path(name).parent.mkdir(parents=True, exist_ok=True)
                if Path(name).exists() and os.stat(name).st_nlink > 1:
                    raise LedgerOwnershipError('hard-linked result storage is unsupported')
                handle = open(name + '.writer.lock', 'a+b')
                try:
                    portalocker.lock(handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
                except portalocker.exceptions.LockException as exc:
                    handle.close()
                    raise LedgerOwnershipError('result set already has a writer') from exc
                except BaseException:
                    handle.close()
                    raise
                self._ownership.append(handle)
            exists = Path(self.path).exists()
            if not exists and Path(self.jsonl_path).exists() and Path(self.jsonl_path).stat().st_size:
                raise LedgerCorruptionError('nonempty JSONL has no authoritative ledger')
            self._connect()
            if exists:
                self._load_existing()
            else:
                self._create()
            self._reconcile()
        except BaseException:
            self.close()
            raise

    @property
    def manifest(self):
        # Do not let callers mutate the identity of a live writer.
        return json.loads(self._json(self._manifest))

    @staticmethod
    def _json(value):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'),
                          sort_keys=True, allow_nan=False)

    def _validate_manifest(self):
        m = self._manifest
        required = ('task_id', 'source_generation_id', 'fixed_plan_id',
                    'logical_shard_id', 'range_start', 'range_end', 'aligned_start',
                    'route', 'limit', 'durability', 'parser_version', 'max_line_bytes')
        if set(m) - set(required) - {'source_identity', 'boundary_rule_version', 'result_schema', 'business_policy'}:
            raise ValueError('unsupported manifest field')
        if any(key not in m for key in required):
            raise ValueError('incomplete byte ledger manifest')
        if any(not isinstance(m[k], str) or not m[k] for k in
               ('task_id', 'source_generation_id', 'fixed_plan_id')):
            raise ValueError('stable identity components must be nonempty strings')
        if m['route'] not in ('full', 'prefix') or m['durability'] not in ('process', 'power_loss'):
            raise ValueError('unsupported route or durability')
        for key in ('logical_shard_id', 'range_start', 'range_end', 'aligned_start',
                    'limit', 'parser_version', 'max_line_bytes'):
            if type(m[key]) is not int or m[key] < 0:
                raise ValueError('invalid manifest integer: ' + key)
        if m['range_end'] < m['range_start'] or m['aligned_start'] < m['range_start']:
            raise ValueError('invalid byte range or aligned start')
        if m['parser_version'] != 1 or m['max_line_bytes'] < 1:
            raise ValueError('unsupported parser configuration')
        if (m['route'] == 'full' and m['limit'] != 0) or (m['route'] == 'prefix' and m['limit'] < 1):
            raise ValueError('route/limit mismatch')
        if m['route'] == 'prefix' and (m['logical_shard_id'] != 0 or m['range_start'] != 0):
            raise ValueError('prefix must have one source-order logical owner')

    def _connect(self):
        self._db = sqlite3.connect(self.path, timeout=60, check_same_thread=False)
        self._db.execute('PRAGMA busy_timeout=60000')
        current = str(self._db.execute('PRAGMA journal_mode').fetchone()[0]).lower()
        mode = current if current == 'wal' else self._db.execute('PRAGMA journal_mode=WAL').fetchone()[0]
        sync = 2 if self._manifest['durability'] == 'power_loss' else 1
        self._db.execute(f'PRAGMA synchronous={sync}')
        self._db.execute('PRAGMA temp_store=FILE')
        self._db.execute('PRAGMA cache_size=-8192')
        if mode.lower() != 'wal' or self._db.execute('PRAGMA synchronous').fetchone()[0] != sync:
            raise RuntimeError('SQLite durability configuration not applied')

    def _create(self):
        # Not an implicit migration: legacy ledgers are never accepted here.
        self._db.executescript('''
          CREATE TABLE byte_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE byte_terminal(
            line_start INTEGER PRIMARY KEY, next_start INTEGER NOT NULL,
            kind TEXT NOT NULL, status TEXT NOT NULL, email TEXT NOT NULL,
            payload TEXT, json_start INTEGER, json_length INTEGER, json_sha TEXT
          );
          CREATE INDEX byte_terminal_status ON byte_terminal(status,line_start);
          CREATE INDEX byte_terminal_email
            ON byte_terminal(email COLLATE NOCASE,kind,line_start DESC);
          CREATE INDEX byte_terminal_location ON byte_terminal(json_start) WHERE json_start IS NOT NULL;
          CREATE TABLE byte_commits(
            seq INTEGER PRIMARY KEY, commit_id TEXT UNIQUE NOT NULL,
            old_length INTEGER NOT NULL, new_length INTEGER NOT NULL,
            append_sha TEXT NOT NULL, terminal_count INTEGER NOT NULL
          );
          CREATE INDEX byte_commits_nonempty ON byte_commits(seq) WHERE new_length>old_length;
        ''')
        state = dict(next_safe_offset=self._manifest['aligned_start'],
                     retired_prefix_physical=0, retired_prefix_valid=0,
                     durable_valid_terminal=0, durable_skipped_terminal=0,
                     committed_jsonl_length=0, ledger_commit=None, commit_seq=0,
                     reader_exhausted=False, stop_reason=None,
                     actual_next_line_offset=None, selection_complete=False,
                     selection_end_offset=None, shard_done=False,
                     status_counts={}, skipped_counts={}, max_terminal_end=None)
        with self._db:
            self._db.executemany('INSERT INTO byte_meta VALUES(?,?)', [
                ('schema', str(self.SCHEMA)), ('manifest', self._json(self._manifest)),
                ('state', self._json(state))])
        self._sync_parent(self.path)

    def _load_existing(self):
        try:
            meta = dict(self._db.execute('SELECT key,value FROM byte_meta'))
            if int(meta['schema']) != self.SCHEMA or json.loads(meta['manifest']) != self._manifest:
                raise LedgerIdentityError('byte ledger manifest mismatch; no implicit migration')
            json.loads(meta['state'])
        except (sqlite3.DatabaseError, KeyError, ValueError) as exc:
            raise LedgerCorruptionError('invalid byte ledger metadata') from exc

    def _state(self):
        return json.loads(self._db.execute(
            "SELECT value FROM byte_meta WHERE key='state'").fetchone()[0])

    def _sync(self, handle):
        handle.flush()
        self._fault_hook('after_flush')
        if self._manifest['durability'] == 'power_loss':
            os.fsync(handle.fileno())
            self._fault_hook('after_fsync')

    def _sync_parent(self, path):
        # Windows directory durability still requires target-host acceptance.
        if self._manifest['durability'] == 'power_loss' and os.name != 'nt':
            fd = os.open(str(Path(path).parent), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _reconcile(self):
        """No historical JSONL rescan: verify only the last nonempty append."""
        import hashlib
        state = self._state()
        length = state['committed_jsonl_length']
        exists = Path(self.jsonl_path).exists()
        if not exists and length:
            raise LedgerCorruptionError('committed JSONL is missing')
        with open(self.jsonl_path, 'r+b' if exists else 'w+b') as handle:
            actual = os.fstat(handle.fileno()).st_size
            if actual < length:
                raise LedgerCorruptionError('JSONL shorter than committed length')
            commit = self._db.execute(
                'SELECT old_length,new_length,append_sha FROM byte_commits '
                'WHERE new_length>old_length ORDER BY seq DESC LIMIT 1').fetchone()
            if commit:
                start, end, digest = commit
                if not 0 <= start < end <= length or end - start > self.MAX_BATCH_BYTES:
                    raise LedgerCorruptionError('invalid committed append boundaries')
                handle.seek(start)
                raw = handle.read(end - start)
                if not raw.endswith(b'\n') or hashlib.sha256(raw).hexdigest() != digest:
                    raise LedgerCorruptionError('last committed append checksum mismatch')
                positions = self._db.execute(
                    'SELECT json_start,json_length,json_sha FROM byte_terminal '
                    'WHERE json_start>=? AND json_start<? ORDER BY json_start',
                    (start, end))
                cursor = start
                for offset, size, row_digest in positions:
                    piece = raw[offset - start:offset - start + size]
                    if (offset != cursor or size <= 0 or len(piece) != size or
                            not piece.endswith(b'\n') or hashlib.sha256(piece).hexdigest() != row_digest):
                        raise LedgerCorruptionError('terminal result location mismatch')
                    cursor += size
                if cursor != end:
                    raise LedgerCorruptionError('incomplete committed result locations')
            elif length:
                raise LedgerCorruptionError('missing commit metadata')
            if actual > length:
                handle.truncate(length)
                self._sync(handle)
        if not exists:
            self._sync_parent(self.jsonl_path)

    def stable_id(self, offset):
        m = self._manifest
        return (m['task_id'], m['source_generation_id'], m['fixed_plan_id'],
                m['logical_shard_id'], int(offset))

    def _encode_row(self, row):
        import hashlib
        offset, end = row['line_start_offset'], row['next_line_start']
        kind = str(row['kind'])
        if hasattr(row['kind'], 'value'):
            kind = row['kind'].value
        if type(offset) is not int or type(end) is not int:
            raise ValueError('line offsets must be integers')
        m = self._manifest
        if (not m['aligned_start'] <= offset < m['range_end'] or end <= offset or
                kind not in ('valid', 'empty', 'invalid', 'oversized')):
            raise ValueError('terminal outside owned range or invalid physical line')
        if kind != 'valid':
            metadata = {key: row[key] for key in ('content_bytes', 'preview', 'detail') if key in row}
            encoded = self._json(metadata)
            if len(encoded.encode('utf-8')) > self.MAX_DETAIL_BYTES:
                raise ValueError('skip metadata exceeds bounded detail budget')
            return (offset, end, kind, 'skipped', '', encoded, None)
        payload = dict(row['result'])
        # Details may be shortened, but never truncate account/password fields.
        for key in ('detail', 'error', 'message'):
            if key in payload and isinstance(payload[key], str):
                raw = payload[key].encode('utf-8')
                if len(raw) > self.MAX_DETAIL_BYTES:
                    payload[key] = raw[:self.MAX_DETAIL_BYTES].decode('utf-8', errors='ignore')
                    payload[key + '_truncated'] = True
                    payload[key + '_sha256'] = hashlib.sha256(raw).hexdigest()
        payload.update(source_line_id=list(self.stable_id(offset)),
                       line_start_offset=offset, next_line_start=end)
        status = payload.get('status') or 'unknown'
        if not isinstance(status, str) or len(status.encode('utf-8')) > 128:
            raise ValueError('status must be a bounded classification label')
        encoded = self._json(payload)
        public = dict(payload)
        public.pop('password', None)
        output = (self._json(public) + '\n').encode('utf-8')
        if len(encoded.encode('utf-8')) > self.MAX_RESULT_BYTES or len(output) > self.MAX_RESULT_BYTES:
            raise ValueError('result exceeds max_result_bytes; account fields not truncated')
        return (offset, end, kind, str(payload.get('status') or 'unknown'),
                str(payload.get('email') or ''), encoded, output)

    def _advance(self, state):
        while True:
            item = self._db.execute(
                'SELECT next_start,kind FROM byte_terminal WHERE line_start=?',
                (state['next_safe_offset'],)).fetchone()
            if item is None:
                break
            state['next_safe_offset'] = item[0]
            state['retired_prefix_physical'] += 1
            state['retired_prefix_valid'] += item[1] == 'valid'
        if self._manifest['route'] == 'prefix' and state['retired_prefix_valid'] > self._manifest['limit']:
            raise ValueError('retired prefix exceeds selected limit')

    def _apply_event(self, state, event):
        if not event:
            return
        allowed = {'reader_exhausted', 'stop_reason', 'actual_next_line_offset',
                   'selection_complete', 'selection_end_offset'}
        if set(event) - allowed:
            raise ValueError('unsupported ledger event')
        for key in ('reader_exhausted', 'selection_complete'):
            if key in event and type(event[key]) is not bool:
                raise ValueError('event flag must be boolean')
        if state['reader_exhausted']:
            if any(event.get(k, state[k]) != state[k] for k in allowed):
                raise ValueError('cannot change persisted read-end event')
        state.update(event)
        if state['reader_exhausted']:
            end, reason = state['actual_next_line_offset'], state['stop_reason']
            if type(end) is not int or end < self._manifest['aligned_start']:
                raise ValueError('read-end needs a physical end offset')
            if reason not in ('range_end', 'file_eof', 'limit_reached'):
                raise ValueError('invalid read-end reason')
            if state['next_safe_offset'] > end:
                raise ValueError('read-end precedes durable prefix')
            # No committed out-of-order row may lie beyond the selected end.
            maximum = state['max_terminal_end']
            if maximum is not None and maximum > end:
                raise ValueError('read-end precedes committed physical line')
        if state['selection_complete']:
            if self._manifest['route'] != 'prefix' or not state['reader_exhausted']:
                raise ValueError('selection event requires a prefix read-end')
            if state['selection_end_offset'] != state['actual_next_line_offset']:
                raise ValueError('selection end mismatch')

    def _maybe_done(self, state):
        if not state['reader_exhausted']:
            return
        if state['next_safe_offset'] != state['actual_next_line_offset']:
            return
        # Caller can persist read-end before in-flight terminals complete. Once
        # every physical line is durable, there is no ledger hole left.
        if state['durable_valid_terminal'] + state['durable_skipped_terminal'] != state['retired_prefix_physical']:
            raise LedgerCorruptionError('terminal chain extends beyond read-end')
        if self._manifest['route'] == 'prefix':
            if not state['selection_complete']:
                return
            if state['stop_reason'] == 'limit_reached' and state['retired_prefix_valid'] != self._manifest['limit']:
                raise ValueError('limit completion without exactly N valid lines')
        state['shard_done'] = True

    def commit_batch(self, rows=(), *, event=None):
        """Append-before-SQLite, first terminal wins; bounded all-or-nothing batch.

        On an uncertain commit the connection is reopened and the commit ID is
        queried before reconciling. If not committed the error is re-raised;
        callers may replay the same bounded batch, never blindly append again.
        """
        import hashlib
        import uuid
        with self._mutex:
            if self._closed or self._broken:
                raise RuntimeError('byte ledger is closed or requires recovery')
            self._reconcile()
            values, seen, batch_bytes = [], set(), 0
            for index, row in enumerate(rows):
                if index >= self.MAX_BATCH_ROWS:
                    raise ValueError('commit batch exceeds row limit')
                value = self._encode_row(row)
                offset, end, kind, status, email, payload, output = value
                if offset in seen:
                    first = next(v for v in values if v[0] == offset) if any(v[0] == offset for v in values) else None
                    if first is not None and first[1:3] != (end, kind):
                        raise LedgerIdentityError('batch duplicate has conflicting line semantics')
                    continue
                seen.add(offset)
                old = self._db.execute('SELECT next_start,kind FROM byte_terminal WHERE line_start=?',
                                       (offset,)).fetchone()
                if old:
                    if old != (end, kind):
                        raise LedgerIdentityError('same stable ID has different physical-line semantics')
                    continue
                size = len(payload.encode('utf-8')) if payload else 128
                batch_bytes += size
                if batch_bytes > self.MAX_BATCH_BYTES:
                    raise ValueError('commit batch exceeds byte limit')
                values.append(value)
            if not values and not event:
                return self.checkpoint()
            state = self._state()
            if state['shard_done'] and values:
                raise ValueError('cannot append new terminal to a completed shard')
            old_length = state['committed_jsonl_length']
            append = b''.join(v[6] for v in values if v[6] is not None)
            # Private payload can be shorter than the public JSON if a password
            # key is absent; enforce the actual append bound independently.
            if len(append) > self.MAX_BATCH_BYTES:
                raise ValueError('encoded append exceeds byte limit')
            commit_id = uuid.uuid4().hex
            committed = False
            try:
                self._fault_hook('before_append')
                with open(self.jsonl_path, 'r+b') as handle:
                    handle.seek(old_length)
                    # Splitting enables deterministic partial-write F1 tests.
                    cut = len(append) // 2
                    if cut:
                        if handle.write(append[:cut]) != cut:
                            raise OSError('short JSONL write')
                    self._fault_hook('partial_append')
                    if handle.write(append[cut:]) != len(append) - cut:
                        raise OSError('short JSONL write')
                    self._fault_hook('after_append')
                    self._sync(handle)
                self._fault_hook('before_begin')
                self._db.execute('BEGIN IMMEDIATE')
                position = old_length
                for offset, end, kind, status, email, payload, output in values:
                    previous = self._db.execute(
                        'SELECT next_start FROM byte_terminal WHERE line_start<? ORDER BY line_start DESC LIMIT 1',
                        (offset,)).fetchone()
                    following = self._db.execute(
                        'SELECT line_start FROM byte_terminal WHERE line_start>? ORDER BY line_start LIMIT 1',
                        (offset,)).fetchone()
                    if ((previous and previous[0] > offset) or (following and following[0] < end)):
                        raise LedgerIdentityError('overlapping physical line chain')
                    size = len(output) if output is not None else None
                    self._db.execute('INSERT INTO byte_terminal VALUES(?,?,?,?,?,?,?,?,?)',
                        (offset, end, kind, status, email, payload,
                         position if output is not None else None, size,
                         hashlib.sha256(output).hexdigest() if output is not None else None))
                    if output is not None:
                        position += size
                        state['durable_valid_terminal'] += 1
                        counts = state['status_counts']
                        if status not in counts and len(counts) >= 64:
                            raise ValueError('status classification exceeds bounded bucket count')
                        counts[status] = counts.get(status, 0) + 1
                    else:
                        state['durable_skipped_terminal'] += 1
                        counts = state['skipped_counts']
                        counts[kind] = counts.get(kind, 0) + 1
                if values:
                    state['max_terminal_end'] = max(state['max_terminal_end'] or 0, max(v[1] for v in values))
                if (self._manifest['route'] == 'prefix' and
                        state['durable_valid_terminal'] > self._manifest['limit']):
                    raise ValueError('unique selected terminals exceed prefix limit')
                self._advance(state)
                self._apply_event(state, event)
                self._maybe_done(state)
                state.update(committed_jsonl_length=position, ledger_commit=commit_id,
                             commit_seq=state['commit_seq'] + 1)
                self._db.execute('INSERT INTO byte_commits VALUES(?,?,?,?,?,?)',
                    (state['commit_seq'], commit_id, old_length, position,
                     hashlib.sha256(append).hexdigest(), len(values)))
                self._db.execute("UPDATE byte_meta SET value=? WHERE key='state'", (self._json(state),))
                self._fault_hook('before_commit')
                self._db.commit()
                committed = True
                self._fault_hook('after_commit')
            except BaseException:
                try:
                    # Closing rolls back any incomplete transaction. Reopen and
                    # inspect the original commit_id even if commit() raised.
                    self._db.close()
                    self._connect()
                    committed = self._db.execute('SELECT 1 FROM byte_commits WHERE commit_id=?',
                                                 (commit_id,)).fetchone() is not None
                    self._reconcile()
                except BaseException:
                    self._broken = True
                    raise
                if not committed:
                    raise
            return self.checkpoint()

    def checkpoint(self):
        with self._mutex:
            state = self._state()
            return dict(state, schema=self.SCHEMA, **self.manifest)

    def has_terminal(self, offset):
        with self._mutex:
            return self._db.execute('SELECT 1 FROM byte_terminal WHERE line_start=?',
                                    (int(offset),)).fetchone() is not None

    def iter_terminals(self):
        # Separate disk cursor; never load the historical ID set into RAM.
        reader = sqlite3.connect(self.path, timeout=1)
        try:
            for offset, end, kind, payload in reader.execute(
                    'SELECT line_start,next_start,kind,payload FROM byte_terminal ORDER BY line_start'):
                yield dict(line_start_offset=offset, next_line_start=end, kind=kind,
                           result=json.loads(payload) if payload else None)
        finally:
            reader.close()

    def page(self, status='all', query='', limit=60, skip=0, with_password=False):
        """Return one bounded page without scanning JSONL or the source.

        ``byte_terminal`` is the fact index.  Passwords stay in the private
        payload used for recovery; ``with_password=True`` is only for the local
        console list and the explicit export, where 账号----密码 must line up.
        """
        limit, skip = int(limit), int(skip)
        if not 1 <= limit <= 500 or skip < 0:
            raise ValueError('invalid page bounds')
        status, query = str(status or 'all'), str(query or '').strip()
        where, params = ["kind='valid'"], []
        if status == 'other':
            where.append(OTHER_STATUS_SQL)
            params.extend(OTHER_RESULT_STATUSES)
        elif status != 'all':
            where.append('status=?'); params.append(status)
        if query:
            email_sql, email_params, _ = email_query_sql(query)
            where.append(email_sql); params.extend(email_params)
        clause = ' AND '.join(where)
        with self._mutex:
            total = self._db.execute(
                f'SELECT COUNT(*) FROM byte_terminal WHERE {clause}', params).fetchone()[0]
            rows = self._db.execute(
                f'SELECT line_start,status,email,payload FROM byte_terminal '
                f'WHERE {clause} ORDER BY line_start DESC LIMIT ? OFFSET ?',
                (*params, limit, skip)).fetchall()
        public = []
        for offset, row_status, email, payload in rows:
            value = json.loads(payload)
            if not with_password:
                value.pop('password', None)
            value.setdefault('email', email)
            value.setdefault('status', row_status)
            value.setdefault('line_start_offset', offset)
            public.append(value)
        return {'total': int(total), 'skip': skip, 'limit': limit, 'rows': public}

    @classmethod
    def page_existing(cls, path, status='all', query='', limit=60, skip=0,
                      with_password=False):
        """Read a live ledger page without acquiring its single-writer lock."""
        limit, skip = int(limit), int(skip)
        if not 1 <= limit <= 500 or skip < 0:
            raise ValueError('invalid page bounds')
        status, query = str(status or 'all'), str(query or '').strip()
        where, params = ["kind='valid'"], []
        if status == 'other':
            where.append(OTHER_STATUS_SQL)
            params.extend(OTHER_RESULT_STATUSES)
        elif status != 'all':
            where.append('status=?'); params.append(status)
        if query:
            email_sql, email_params, _ = email_query_sql(query)
            where.append(email_sql); params.extend(email_params)
        clause = ' AND '.join(where)
        db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro',
                             uri=True, timeout=1)
        try:
            total = db.execute(
                f'SELECT COUNT(*) FROM byte_terminal WHERE {clause}', params).fetchone()[0]
            rows = db.execute(
                f'SELECT line_start,status,email,payload FROM byte_terminal '
                f'WHERE {clause} ORDER BY line_start DESC LIMIT ? OFFSET ?',
                (*params, limit, skip)).fetchall()
        finally:
            db.close()
        public = []
        for offset, row_status, email, payload in rows:
            value = json.loads(payload)
            if not with_password:
                value.pop('password', None)
            value.setdefault('email', email)
            value.setdefault('status', row_status)
            value.setdefault('line_start_offset', offset)
            public.append(value)
        return {'total': int(total), 'skip': skip, 'limit': limit, 'rows': public}

    def iter_results(self, status='all'):
        """Stream bounded public rows from SQLite; never materialize all rows."""
        status = str(status or 'all')
        reader = sqlite3.connect(self.path, timeout=1)
        try:
            if status == 'all':
                cursor = reader.execute(
                    "SELECT payload FROM byte_terminal WHERE kind='valid' ORDER BY line_start")
            elif status == 'other':
                cursor = reader.execute(
                    "SELECT payload FROM byte_terminal WHERE kind='valid' "
                    "AND " + OTHER_STATUS_SQL + " ORDER BY line_start",
                    OTHER_RESULT_STATUSES)
            else:
                cursor = reader.execute(
                    "SELECT payload FROM byte_terminal WHERE kind='valid' AND status=? "
                    "ORDER BY line_start", (status,))
            for (payload,) in cursor:
                value = json.loads(payload)
                value.pop('password', None)
                yield value
        finally:
            reader.close()

    @classmethod
    def iter_results_existing(cls, path, status='all'):
        """Stream a live ledger projection through a separate read-only cursor."""
        status = str(status or 'all')
        reader = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro',
                                 uri=True, timeout=1)
        try:
            if status == 'all':
                cursor = reader.execute(
                    "SELECT payload FROM byte_terminal WHERE kind='valid' ORDER BY line_start")
            elif status == 'other':
                cursor = reader.execute(
                    "SELECT payload FROM byte_terminal WHERE kind='valid' "
                    "AND " + OTHER_STATUS_SQL + " ORDER BY line_start",
                    OTHER_RESULT_STATUSES)
            else:
                cursor = reader.execute(
                    "SELECT payload FROM byte_terminal WHERE kind='valid' AND status=? "
                    "ORDER BY line_start", (status,))
            for (payload,) in cursor:
                value = json.loads(payload); value.pop('password', None)
                yield value
        finally:
            reader.close()

    def write_checkpoint(self, path):
        """Rebuildable cache only; failure does not undo a committed transaction."""
        import uuid
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name('.' + target.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            with temporary.open('w', encoding='utf-8') as handle:
                handle.write(self._json(self.checkpoint()))
                self._sync(handle)
            self._fault_hook('before_checkpoint_replace')
            os.replace(temporary, target)
            self._sync_parent(target)
        finally:
            temporary.unlink(missing_ok=True)

    def close(self):
        import portalocker
        with self._mutex:
            if self._db is not None:
                self._db.close()
                self._db = None
            for handle in reversed(self._ownership):
                try:
                    portalocker.unlock(handle)
                finally:
                    handle.close()
            self._ownership.clear()
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
