import json
import threading

import pytest

from gsanode import (ByteResultLedger, ByteRuntimeConfig, ByteShardRuntime,
                     CapacityPaused, LineKind, plan_byte_shards, prefix_plan)


def handler(email, password, line):
    return {'email': email, 'password': password, 'status': 'ok',
            'source_offset': line.line_start_offset}


def test_full_route_shards_cover_once_and_page_without_source_scan(tmp_path):
    source = tmp_path / 'accounts.txt'
    source.write_bytes(b'a----1\r\n\ninvalid\rc----3\nd----4')
    plan = plan_byte_shards(source, processes=3, total_concurrency=5)
    offsets = []
    statuses = {}
    for shard in plan.shards:
        root = tmp_path / 'task' / f'p{shard.shard_id}'
        snapshot = ByteShardRuntime(plan, shard, root, handler).run()
        assert snapshot['phase'] == 'completed'
        assert snapshot['persistent']['shard_done']
        with ByteResultLedger.open_existing(
                root / f'shard-{shard.shard_id}.sqlite3',
                jsonl_path=root / f'shard-{shard.shard_id}.jsonl') as ledger:
            page = ledger.page(limit=2)
            assert len(page['rows']) <= 2
            for row in ledger.iter_results():
                assert 'password' not in row
                offsets.append(row['line_start_offset'])
            for key, value in ledger.checkpoint()['skipped_counts'].items():
                statuses[key] = statuses.get(key, 0) + value
    assert len(offsets) == len(set(offsets)) == 3
    assert statuses == {'empty': 1, 'invalid': 1}
    assert sum(s.threads for s in plan.shards) == 5


def test_prefix_route_selects_first_n_valid_and_does_not_read_n_plus_one(tmp_path):
    source = tmp_path / 'accounts.txt'
    source.write_text('\nA----1\ninvalid\nB----2\nC----3\n', encoding='utf-8')
    plan = prefix_plan(source, total_concurrency=3)
    root = tmp_path / 'prefix'
    calls = []
    def record(email, password, line):
        calls.append(email)
        return handler(email, password, line)
    snapshot = ByteShardRuntime(plan, plan.shards[0], root, record,
                                route='prefix', limit=2).run()
    assert calls == ['A', 'B']
    state = snapshot['persistent']
    assert state['shard_done'] and state['selection_complete']
    assert state['stop_reason'] == 'limit_reached'
    assert state['durable_valid_terminal'] == 2
    assert state['skipped_counts'] == {'empty': 1, 'invalid': 1}
    assert state['actual_next_line_offset'] < source.stat().st_size


def test_resume_skips_existing_terminal_without_repeating_business_call(tmp_path):
    source = tmp_path / 'accounts.txt'
    source.write_text('A----1\nB----2\nC----3\n', encoding='utf-8')
    plan = plan_byte_shards(source, processes=1, total_concurrency=2)
    shard = plan.shards[0]
    root = tmp_path / 'resume'
    runtime = ByteShardRuntime(plan, shard, root, handler)
    aligned = runtime._initial_aligned_start()
    manifest = runtime._manifest(aligned)
    first_end = len(b'A----1\n')
    with ByteResultLedger(runtime.ledger_path, jsonl_path=runtime.jsonl_path,
                          manifest=manifest) as ledger:
        ledger.commit_batch([dict(line_start_offset=0, next_line_start=first_end,
                                  kind=LineKind.VALID,
                                  result={'email': 'A', 'password': '1', 'status': 'ok'})])
    calls = []
    def record(email, password, line):
        calls.append(email)
        return handler(email, password, line)
    snapshot = ByteShardRuntime(plan, shard, root, record).run()
    assert calls == ['B', 'C']
    assert snapshot['persistent']['durable_valid_terminal'] == 3
    assert snapshot['persistent']['retired_prefix_valid'] == 3
    assert len(runtime.jsonl_path.read_text().splitlines()) == 3


def test_cancelled_task_is_resumable_and_not_marked_complete(tmp_path):
    source = tmp_path / 'accounts.txt'
    source.write_text(''.join(f'u{i}----p\n' for i in range(100)), encoding='utf-8')
    plan = plan_byte_shards(source, processes=1, total_concurrency=2)
    stop = threading.Event(); stop.set()
    root = tmp_path / 'cancel'
    first = ByteShardRuntime(plan, plan.shards[0], root, handler, stop=stop).run()
    assert first['phase'] == 'cancelled'
    assert not first['persistent']['shard_done']
    resumed = ByteShardRuntime(plan, plan.shards[0], root, handler).run()
    assert resumed['phase'] == 'completed'
    assert resumed['persistent']['durable_valid_terminal'] == 100


def test_capacity_preflight_pauses_before_discovery(tmp_path):
    source = tmp_path / 'accounts.txt'; source.write_text('A----1\n')
    plan = plan_byte_shards(source, processes=1, total_concurrency=1)
    config = ByteRuntimeConfig(reserve_bytes=10**30)
    runtime = ByteShardRuntime(plan, plan.shards[0], tmp_path / 'capacity',
                               handler, config=config)
    with pytest.raises(CapacityPaused):
        runtime.run()
    with ByteResultLedger(runtime.ledger_path, jsonl_path=runtime.jsonl_path,
                          manifest=runtime._manifest(runtime._initial_aligned_start())) as ledger:
        assert ledger.checkpoint()['durable_valid_terminal'] == 0


def test_bounded_public_page_filters_status_and_query(tmp_path):
    source = tmp_path / 'accounts.txt'
    source.write_text('A----1\nB----2\nC----3\n')
    plan = plan_byte_shards(source, processes=1, total_concurrency=1)
    root = tmp_path / 'page'
    def classify(email, password, line):
        return {'email': email, 'password': password,
                'status': 'locked' if email == 'B' else 'ok'}
    snapshot = ByteShardRuntime(plan, plan.shards[0], root, classify).run()
    with ByteResultLedger.open_existing(root / 'shard-0.sqlite3',
                                        jsonl_path=root / 'shard-0.jsonl') as ledger:
        page = ledger.page(status='locked', query='B', limit=1)
        assert page['total'] == 1 and page['rows'][0]['email'] == 'B'
        assert 'password' not in page['rows'][0]
        assert [row['email'] for row in ledger.iter_results('ok')] == ['A', 'C']
    live_page = ByteResultLedger.page_existing(root / 'shard-0.sqlite3',
                                                status='locked', limit=1)
    assert live_page['total'] == 1 and 'password' not in live_page['rows'][0]
    assert [row['email'] for row in ByteResultLedger.iter_results_existing(
        root / 'shard-0.sqlite3', 'ok')] == ['A', 'C']
