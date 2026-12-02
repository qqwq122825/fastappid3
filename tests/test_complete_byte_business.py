import argparse
import os
from pathlib import Path
from unittest import mock

from gsanode import ByteShardPlan, plan_byte_shards
from simple import open_byte_account_rows
import run_mp
import web


def test_simple_byte_adapter_commits_every_physical_line_without_index(tmp_path):
    source = tmp_path / 'accounts.txt'
    source.write_bytes(b'A----1\n\ninvalid\rB----2')
    plan = plan_byte_shards(source, processes=2, total_concurrency=3)
    plan_path = tmp_path / 'plan.json'
    plan.save(plan_path)
    valid = skipped = 0
    for shard in plan.shards:
        output = tmp_path / f'p{shard.shard_id}.jsonl'
        rows, ledger, _, state, threads = open_byte_account_rows(
            source, plan_path, shard.shard_id, output, task_id='fixture')
        assert threads == shard.threads
        batch = []
        for _, email, password, meta in rows:
            row = {key: meta[key] for key in (
                'line_start_offset', 'next_line_start', 'kind',
                'content_bytes', 'preview', 'detail')}
            if meta['kind'] == 'valid':
                row['result'] = {'email': email, 'password': password,
                                 'status': 'fixture'}
            batch.append(row)
        ledger.commit_batch(batch)
        checkpoint = ledger.commit_batch(event={
            'reader_exhausted': True,
            'stop_reason': state['stop_reason'],
            'actual_next_line_offset': state['actual_next_line_offset'],
        })
        valid += checkpoint['durable_valid_terminal']
        skipped += checkpoint['durable_skipped_terminal']
        assert checkpoint['shard_done']
        ledger.close()
    assert (valid, skipped) == (2, 2)
    assert not list(tmp_path.glob('*.source-index*'))


def test_run_mp_byte_jobs_preserve_exact_threads_and_plan(tmp_path):
    source = tmp_path / 'accounts.txt'
    source.write_text('A----1\nB----2\n', encoding='utf-8')
    plan = plan_byte_shards(source, processes=8, total_concurrency=3)
    plan_path = tmp_path / 'plan.json'; plan.save(plan_path)
    args = argparse.Namespace(slot_base=0, result_prefix=str(tmp_path / 'run'),
                              limit=0)
    jobs = run_mp.build_byte_jobs(args, plan, str(plan_path))
    assert len(jobs) == 3
    assert sum(job['threads'] for job in jobs) == 3
    assert {job['byte_shard'] for job in jobs} == {0, 1, 2}
    assert ByteShardPlan.load(plan_path).fixed_plan_id == plan.fixed_plan_id


def test_local_file_selection_starts_nonblocking_preparation(tmp_path):
    source = tmp_path / 'ten-gib.txt'
    source.write_text('A----1\n', encoding='utf-8')
    state = dict(web.STATE, accounts=web.DEFAULT_ACCOUNTS,
                 pending_accounts=None, take_pending=False)
    with mock.patch.object(web, 'LOCAL_FILE_ACCESS', True), \
         mock.patch.object(web, 'ACCOUNT_STATE', str(tmp_path / 'selected.json')), \
         mock.patch.object(web, 'STATE', state), \
         mock.patch.object(web, 'is_running', return_value=False), \
         mock.patch.object(web, 'analyse_accounts', return_value={
             'path': str(source), 'name': source.name, 'size': source.stat().st_size,
             'total': 0, 'valid_total': 0, 'format_error': 0,
             'source_state': 'preparing', 'preparing': True,
             'processed': 0, 'process_total': source.stat().st_size,
         }) as analyse:
        result = web.select_local_account_path(str(source))
    analyse.assert_called_once_with(os.path.realpath(source), wait=False)
    assert result['preparing'] is True
    assert result['source_state'] == 'preparing'
    assert result['valid_total'] == 0
    assert os.path.realpath(source) == state['accounts']


def test_web_starts_local_file_with_byte_stream_and_without_source_index(tmp_path):
    source = tmp_path / 'accounts.txt'
    source.write_text('A----1\nB----2\n', encoding='utf-8')
    data = tmp_path / 'data'; data.mkdir()
    process = mock.Mock(pid=os.getpid())
    state = dict(web.STATE, accounts=str(source), proc=None,
                 take_pending=False, pending_accounts=None,
                 log=str(data / 'run.log'))
    with mock.patch.object(web, 'LOCAL_FILE_ACCESS', True), \
         mock.patch.object(web, 'UPLOAD_DIR', str(data / 'uploads')), \
         mock.patch.object(web, 'HERE', str(tmp_path)), \
         mock.patch.object(web, 'LIVE', str(data / 'live.json')), \
         mock.patch.object(web, 'STATE', state), \
         mock.patch.object(web, 'is_running', return_value=False), \
         mock.patch.object(web, 'proxy_api', return_value='http://proxy/{num}'), \
         mock.patch.object(web, '_write_task_record'), \
         mock.patch.object(web, '_write_task_history_record'), \
         mock.patch.object(web.subprocess, 'Popen', return_value=process) as launch, \
         mock.patch.object(web, 'analyse_accounts',
                           side_effect=AssertionError('must not index')):
        result = web.start_job(str(source), 100, 0, processes=2,
                               total_concurrency=200)
    command = launch.call_args.args[0]
    launch.call_args.kwargs['stdout'].close()
    assert result['ok'] and result['byte_stream'] is True
    assert '--byte-stream' in command
    assert '--source-index' not in command
    assert command[command.index('--total-concurrency') + 1] == '200'
