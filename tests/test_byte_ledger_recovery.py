"""Offline ledger tests: deterministic local data, no business network calls."""
import errno
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import patch

import pytest

from gsanode.local_ledger import (
    ByteResultLedger, LedgerCorruptionError, LedgerIdentityError, LedgerOwnershipError,
)


def manifest(**changes):
    return dict(task_id='fixture', source_generation_id='source-v1', fixed_plan_id='plan-v1',
                logical_shard_id=0, range_start=0, range_end=100, aligned_start=0,
                route='full', limit=0, durability='process', parser_version=1,
                max_line_bytes=65536, **changes)


def row(start, end, kind='valid', status='ok', **updates):
    result = dict(email='same@example.test', password='fixture', status=status)
    result.update(updates)
    return dict(line_start_offset=start, next_line_start=end, kind=kind, result=result)


def open_ledger(root, m=None, hook=None):
    return ByteResultLedger(Path(root) / 'result.sqlite3', jsonl_path=Path(root) / 'result.jsonl',
                            manifest=m or manifest(), fault_hook=hook)


def test_stable_offsets_first_terminal_skip_chain_and_restart(tmp_path):
    with open_ledger(tmp_path) as ledger:
        b = row(10, 20)
        state = ledger.commit_batch([b, row(20, 30, 'empty')])
        assert state['next_safe_offset'] == 0
        assert state['retired_prefix_valid'] == 0
        assert state['durable_valid_terminal'] == 1
        assert state['durable_skipped_terminal'] == 1
        assert ledger.stable_id(10) == ('fixture', 'source-v1', 'plan-v1', 0, 10)
        assert ledger.commit_batch([row(10, 20, status='different')]) == state
    with open_ledger(tmp_path) as ledger:
        state = ledger.commit_batch([row(0, 10), row(30, 40, 'invalid'), row(40, 101, 'oversized')],
                                   event=dict(reader_exhausted=True, stop_reason='range_end', actual_next_line_offset=101))
        assert state['next_safe_offset'] == 101  # may cross the theoretical end
        assert state['retired_prefix_physical'] == 5
        assert state['retired_prefix_valid'] == state['durable_valid_terminal'] == 2
        assert state['shard_done'] is True
        assert state['status_counts'] == {'ok': 2}
        assert state['skipped_counts'] == dict(empty=1, invalid=1, oversized=1)
        assert len(list(ledger.iter_terminals())) == 5
    lines = [json.loads(line) for line in (tmp_path / 'result.jsonl').read_text().splitlines()]
    assert [r['line_start_offset'] for r in lines] == [10, 0]
    assert all('password' not in r for r in lines)
    assert lines[0]['status'] == 'ok'


@pytest.mark.parametrize('durability,point', [
    (mode, point) for mode in ('process', 'power_loss')
    for point in ('before_append', 'partial_append', 'after_append', 'after_flush',
                  'before_begin', 'before_commit', 'after_commit')
] + [('power_loss', 'after_fsync')])
def test_f1_kill_matrix(tmp_path, durability, point):
    m = manifest(); m['durability'] = durability
    with open_ledger(tmp_path, m) as ledger:
        ledger.commit_batch([row(0, 10)])
    script = '''
import json, os, sys
from gsanode.local_ledger import ByteResultLedger
root, point, raw = sys.argv[1:]
def crash(p):
    if p == point: os._exit(73)
with ByteResultLedger(root+'/result.sqlite3', jsonl_path=root+'/result.jsonl', manifest=json.loads(raw), fault_hook=crash) as ledger:
    ledger.commit_batch([dict(line_start_offset=10,next_line_start=20,kind='valid',result=dict(email='b',status='ok'))])
'''
    proc = subprocess.run([sys.executable, '-c', script, str(tmp_path), point, json.dumps(m)],
                          capture_output=True, text=True, timeout=10)
    assert proc.returncode == 73, (proc.stdout, proc.stderr)
    with open_ledger(tmp_path, m) as ledger:
        state = ledger.checkpoint()
        assert state['durable_valid_terminal'] == (2 if point == 'after_commit' else 1)
        assert (tmp_path / 'result.jsonl').stat().st_size == state['committed_jsonl_length']
        ledger.commit_batch([row(10, 20)])
        assert ledger.checkpoint()['next_safe_offset'] == 20
        assert ledger.checkpoint()['durable_valid_terminal'] == 2
    assert len((tmp_path / 'result.jsonl').read_text().splitlines()) == 2


@pytest.mark.parametrize('kind', ['orphan', 'half_line', 'short', 'checksum', 'missing'])
def test_projection_reconciliation(tmp_path, kind):
    path = tmp_path / 'result.jsonl'
    with open_ledger(tmp_path) as ledger:
        state = ledger.commit_batch([row(0, 10)])
    raw = path.read_bytes()
    if kind in ('orphan', 'half_line'):
        path.write_bytes(raw + (b'{"orphan":true}\n' if kind == 'orphan' else b'{"half'))
        with open_ledger(tmp_path) as ledger:
            assert ledger.checkpoint() == state
        assert path.read_bytes() == raw
    else:
        if kind == 'short':
            path.write_bytes(raw[:-1])
        elif kind == 'checksum':
            path.write_bytes(raw.replace(b'same@', b'xxxx@'))
        else:
            path.unlink()
        with pytest.raises(LedgerCorruptionError):
            open_ledger(tmp_path)


@pytest.mark.parametrize('point', ['partial_append', 'after_append', 'after_flush', 'before_begin', 'before_commit'])
@pytest.mark.parametrize('error_code', [errno.ENOSPC, errno.EIO, errno.EACCES, errno.EROFS])
def test_same_process_io_failure_reconciles_before_retry(tmp_path, point, error_code):
    fired = []
    def hook(p):
        if p == point and not fired:
            fired.append(p)
            raise OSError(error_code, 'injected write failure')
    with open_ledger(tmp_path, hook=hook) as ledger:
        with pytest.raises(OSError) as failure:
            ledger.commit_batch([row(0, 10)])
        assert failure.value.errno == error_code
        assert ledger.checkpoint()['next_safe_offset'] == 0
        assert ledger.checkpoint()['durable_valid_terminal'] == 0
        assert (tmp_path / 'result.jsonl').read_bytes() == b''
        ledger.commit_batch([row(0, 10)])
        assert ledger.checkpoint()['next_safe_offset'] == 10
    assert len((tmp_path / 'result.jsonl').read_text().splitlines()) == 1


def test_actual_fsync_error_does_not_acknowledge(tmp_path):
    m = manifest(); m['durability'] = 'power_loss'
    with open_ledger(tmp_path, m) as ledger:
        real = os.fsync
        calls = []
        def fail_once(fd):
            if not calls:
                calls.append(fd)
                raise OSError(errno.ENOSPC, 'fsync failed')
            return real(fd)
        with patch('os.fsync', side_effect=fail_once):
            with pytest.raises(OSError):
                ledger.commit_batch([row(0, 10)])
        assert ledger.checkpoint()['durable_valid_terminal'] == 0
        ledger.commit_batch([row(0, 10)])
        assert ledger.checkpoint()['next_safe_offset'] == 10


def test_uncertain_sqlite_commit_reopens_and_queries_original_commit_id(tmp_path):
    with open_ledger(tmp_path) as ledger:
        real = ledger._db
        class Uncertain:
            def __getattr__(self, key):
                return getattr(real, key)
            def commit(self):
                real.commit()
                raise sqlite3.OperationalError('simulated lost commit acknowledgement')
        ledger._db = Uncertain()
        state = ledger.commit_batch([row(0, 10)])
        assert state['durable_valid_terminal'] == 1
        assert state['next_safe_offset'] == 10
        ledger.commit_batch([row(0, 10, status='conflict')])
    assert len((tmp_path / 'result.jsonl').read_text().splitlines()) == 1


def test_sqlite_lock_conflict_truncates_uncommitted_append(tmp_path):
    with open_ledger(tmp_path) as ledger:
        db = sqlite3.connect(ledger.path)
        db.execute('BEGIN IMMEDIATE')
        try:
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                ledger.commit_batch([row(0, 10)])
            assert (tmp_path / 'result.jsonl').stat().st_size == 0
        finally:
            db.rollback(); db.close()
        ledger.commit_batch([row(0, 10)])
        assert ledger.checkpoint()['durable_valid_terminal'] == 1


def test_exclusive_ownership_covers_jsonl_alias_and_other_process(tmp_path):
    with open_ledger(tmp_path) as ledger:
        with pytest.raises(LedgerOwnershipError):
            open_ledger(tmp_path)
        with pytest.raises(LedgerOwnershipError):
            ByteResultLedger(tmp_path / 'other.sqlite3', jsonl_path=ledger.jsonl_path, manifest=manifest())
        alias = tmp_path / 'alias.jsonl'
        alias.symlink_to(ledger.jsonl_path)
        with pytest.raises(LedgerOwnershipError):
            ByteResultLedger(tmp_path / 'other.sqlite3', jsonl_path=alias, manifest=manifest())
        script = '''
import json,sys
from gsanode.local_ledger import ByteResultLedger,LedgerOwnershipError
try:
    ByteResultLedger(sys.argv[1],jsonl_path=sys.argv[2],manifest=json.loads(sys.argv[3]))
except LedgerOwnershipError:
    print('writer_blocked');sys.exit(0)
sys.exit(1)
'''
        proc = subprocess.run([sys.executable, '-c', script, ledger.path, ledger.jsonl_path, json.dumps(manifest())],
                              capture_output=True, text=True, timeout=10)
        assert proc.returncode == 0 and proc.stdout == 'writer_blocked\n'
    with open_ledger(tmp_path):
        pass


@pytest.mark.parametrize('key,value', [('source_generation_id', 'new'), ('fixed_plan_id', 'new'),
                                       ('parser_version', 2), ('max_line_bytes', 100),
                                       ('durability', 'power_loss'), ('task_id', 'other')])
def test_manifest_mismatch_rejected_without_truncation(tmp_path, key, value):
    with open_ledger(tmp_path) as ledger:
        ledger.commit_batch([row(0, 10)])
    raw = (tmp_path / 'result.jsonl').read_bytes()
    m = manifest(); m[key] = value
    with pytest.raises((LedgerIdentityError, ValueError)):
        open_ledger(tmp_path, m)
    assert (tmp_path / 'result.jsonl').read_bytes() == raw


def test_cache_failure_and_stale_cache_never_override_facts(tmp_path):
    cp = tmp_path / 'checkpoint.json'
    fired = []
    def hook(point):
        if point == 'before_checkpoint_replace' and not fired:
            fired.append(True)
            raise OSError(errno.EACCES, 'replace denied')
    with open_ledger(tmp_path, hook=hook) as ledger:
        ledger.commit_batch([row(0, 10)])
        with pytest.raises(OSError):
            ledger.write_checkpoint(cp)
        assert not list(tmp_path.glob('*.tmp'))
        cp.write_text('{"next_safe_offset":99}')
    with open_ledger(tmp_path) as ledger:
        assert ledger.checkpoint()['next_safe_offset'] == 10
        ledger.write_checkpoint(cp)
        assert json.loads(cp.read_text())['next_safe_offset'] == 10


def test_empty_aligned_shard_completion_and_prefix_non_eof_completion(tmp_path):
    empty = tmp_path / 'empty'; empty.mkdir()
    m = manifest(); m.update(range_start=20, range_end=25, aligned_start=30)
    with open_ledger(empty, m) as ledger:
        state = ledger.commit_batch(event=dict(reader_exhausted=True, stop_reason='range_end', actual_next_line_offset=30))
        assert state['shard_done'] and state['durable_valid_terminal'] == 0
    prefix = tmp_path / 'prefix'; prefix.mkdir()
    m = manifest(); m.update(route='prefix', limit=1)
    with open_ledger(prefix, m) as ledger:
        state = ledger.commit_batch([row(0, 10)])
        assert state['retired_prefix_valid'] == 1 and not state['shard_done']
    # Nth terminal committed but selection event lost: fix the event without
    # reading N+1. Source-order selection itself belongs to T4 integration.
    with open_ledger(prefix, m) as ledger:
        end = ledger.checkpoint()['next_safe_offset']
        state = ledger.commit_batch(event=dict(reader_exhausted=True, stop_reason='limit_reached',
                                    actual_next_line_offset=end, selection_complete=True, selection_end_offset=end))
        assert state['shard_done'] and state['next_safe_offset'] == 10


def test_bounds_conflicting_chains_and_oversized_detail(tmp_path):
    with open_ledger(tmp_path) as ledger:
        with pytest.raises(ValueError, match='row limit'):
            ledger.commit_batch(row(0, 10) for _ in range(1001))
        assert ledger.checkpoint()['durable_valid_terminal'] == 0
        with pytest.raises(ValueError, match='max_result_bytes'):
            ledger.commit_batch([row(0, 10, email='x' * 200000)])
        ledger.commit_batch([row(10, 20)])
        with pytest.raises(LedgerIdentityError):
            ledger.commit_batch([row(0, 11)])
        assert ledger.checkpoint()['next_safe_offset'] == 0
        with pytest.raises(LedgerIdentityError):
            ledger.commit_batch([row(10, 21)])
        ledger.commit_batch([row(0, 10, detail='中' * 20000)])
        assert ledger.checkpoint()['next_safe_offset'] == 20
        result = next(ledger.iter_terminals())['result']
        assert result['detail_truncated'] and len(result['detail'].encode()) <= 16384
    public = [json.loads(line) for line in (tmp_path / 'result.jsonl').read_text().splitlines()]
    assert len(public) == 2


def test_legacy_and_byte_schemas_do_not_silently_mix(tmp_path):
    from gsanode.local_ledger import LocalResultLedger
    db = tmp_path / 'result.sqlite3'
    legacy = LocalResultLedger(db, source_identity='old', row_start=0, row_count=1)
    legacy.close()
    with pytest.raises(LedgerCorruptionError):
        open_ledger(tmp_path)


def test_manifest_copy_cannot_change_live_writer_identity(tmp_path):
    m = manifest()
    with open_ledger(tmp_path, m) as ledger:
        m['task_id'] = 'changed'
        view = ledger.manifest; view['task_id'] = 'also-changed'
        ledger.commit_batch([row(0, 10)])
        assert ledger.stable_id(0)[0] == 'fixture'
        assert ledger.checkpoint()['task_id'] == 'fixture'


def test_hardlink_result_alias_explicitly_rejected(tmp_path):
    with open_ledger(tmp_path) as ledger:
        os.link(ledger.jsonl_path, tmp_path / 'alias.jsonl')
        with pytest.raises(LedgerOwnershipError, match='hard-linked'):
            ByteResultLedger(tmp_path / 'other.sqlite3', jsonl_path=tmp_path / 'alias.jsonl', manifest=manifest())


def test_skip_metadata_survives_recovery_and_history_queries_use_indexes(tmp_path):
    with open_ledger(tmp_path) as ledger:
        r = row(0, 10, 'invalid'); r.update(preview='bad', content_bytes=9, detail='invalid UTF-8')
        ledger.commit_batch([r])
        ledger.commit_batch([row(10, 20)])
        # A skip-only tail must not conceal the last appended checksum.
        ledger.commit_batch([row(20, 30, 'empty')])
        queries = [
            'SELECT old_length,new_length,append_sha FROM byte_commits WHERE new_length>old_length ORDER BY seq DESC LIMIT 1',
            'SELECT json_start,json_length,json_sha FROM byte_terminal WHERE json_start>=0 AND json_start<1000 ORDER BY json_start',
        ]
        for query in queries:
            plan = ' '.join(str(item) for item in ledger._db.execute('EXPLAIN QUERY PLAN ' + query))
            assert 'USING INDEX' in plan and 'TEMP B-TREE' not in plan
    with open_ledger(tmp_path) as ledger:
        first = next(ledger.iter_terminals())
        assert first['result'] == dict(preview='bad', content_bytes=9, detail='invalid UTF-8')
        assert ledger.checkpoint()['retired_prefix_physical'] == 3


def test_batch_byte_limit_checked_before_append_and_dup_semantics_fail(tmp_path):
    with open_ledger(tmp_path) as ledger:
        with pytest.raises(ValueError, match='byte limit'):
            ledger.commit_batch(row(i, i+1, padding='x' * 100000) for i in range(12))
        assert (tmp_path / 'result.jsonl').read_bytes() == b''
        with pytest.raises(LedgerIdentityError):
            ledger.commit_batch([row(0, 10), row(0, 11)])
        assert ledger.checkpoint()['durable_valid_terminal'] == 0
