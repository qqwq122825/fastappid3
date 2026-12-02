import asyncio
import json
import os
import plistlib
import tempfile
import threading
import time
import unittest

from fastcheck.protocols import gsa_async
from fastcheck.status import result_bucket
from gsafast.ippool import IpPool
from simple_async import _attempt_slice
from simple import (DELAYED_RETRY_SECONDS, DelayedRetryQueue,
                    anisette_concurrency_limit, startup_worker_batches,
                    _new_state_lock, _proxy_host, _shared_device_info,
                    proxy_entry_metrics,
                    finalize_retry_exhausted, retry_kind)


class AsyncEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_transport_reuses_event_loop_socket(self):
        async def handler(reader, writer):
            headers = await reader.readuntil(b'\r\n\r\n')
            length = 0
            for line in headers.split(b'\r\n'):
                if line.lower().startswith(b'content-length:'):
                    length = int(line.split(b':', 1)[1])
            if length:
                await reader.readexactly(length)
            body = plistlib.dumps({'Response': {'Status': {'ec': 0}}})
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/x-xml-plist\r\n'
                         + f'Content-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n'.encode()
                         + body)
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handler, '127.0.0.1', 0)
        old = gsa_async.GSA_URL
        gsa_async.GSA_URL = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/gsa'
        try:
            async with gsa_async.AsyncGsaSession(None) as session:
                outcome = await session.post(b'x', {}, 2, client_info='test')
        finally:
            gsa_async.GSA_URL = old
            server.close()
            await server.wait_closed()
        self.assertEqual(200, outcome.http_status)
        self.assertEqual(0, outcome.payload['Response']['Status']['ec'])

    async def test_mock_check_yields_without_network(self):
        old = os.environ.get('FASTCHECK_MOCK')
        os.environ['FASTCHECK_MOCK'] = '1'
        try:
            before = time.perf_counter()
            results = await asyncio.gather(*(
                gsa_async.check(f'user{i}@example.com', 'x', None, identity={})
                for i in range(100)
            ))
        finally:
            if old is None:
                os.environ.pop('FASTCHECK_MOCK', None)
            else:
                os.environ['FASTCHECK_MOCK'] = old
        self.assertEqual(100, len(results))
        self.assertLess(time.perf_counter() - before, 0.5)
        self.assertTrue(all('status' in row for row in results))

    def test_ip_pool_nowait_does_not_count_starvation(self):
        pool = IpPool('http://invalid/{num}', threads=1)
        before = pool.stats['blocked']
        self.assertEqual((None, 0.0), pool.acquire_nowait(0))
        self.assertEqual(before, pool.stats['blocked'])

    def test_public_header_concurrency_is_not_implicitly_capped(self):
        self.assertEqual(1000, anisette_concurrency_limit(1000, proxied=True))
        self.assertEqual(1000, anisette_concurrency_limit(1000, proxied=False))
        self.assertEqual(64, anisette_concurrency_limit(
            1000, configured=64, proxied=True))
        self.assertEqual(80, anisette_concurrency_limit(80, proxied=True))

    def test_worker_ramp_reaches_full_concurrency_without_dropping_threads(self):
        batches = startup_worker_batches(1000)
        self.assertEqual([256, 256, 256, 232], [len(batch) for batch in batches])
        self.assertEqual(list(range(1000)), [i for batch in batches for i in batch])

    def test_worker_launch_has_no_first_header_gate(self):
        from pathlib import Path
        import simple
        source = Path(simple.__file__).read_text(encoding='utf-8')
        launch = source[source.index('batches = startup_worker_batches(active_workers)'):
                        source.index('for thread in threads:', source.index(
                            'batches = startup_worker_batches(active_workers)'))]
        self.assertNotIn('first_public_header.wait', launch)
        self.assertIn('worker_start_gate.set()', launch)
        self.assertLess(launch.index('threads[index].start()'),
                        launch.index('worker_start_gate.set()'))

    def test_public_header_has_independent_timeout_and_thread_retry(self):
        from pathlib import Path
        import simple
        source = Path(simple.__file__).read_text(encoding='utf-8')
        self.assertIn("default=20.0,\n                    dest='anisette_timeout'", source)
        self.assertIn('max(1.0, args.anisette_timeout), registered=True', source)
        self.assertIn("results['public_header_retries'] += 1", source)
        self.assertLess(source.index('identity = fetch_otp()'),
                        source.index('task, retry_context, was_retry = take_task()'))

    def test_web_exposes_one_shared_flow_timeout(self):
        from pathlib import Path
        import simple
        import web
        self.assertIn('id="timeout" value="20"', web.PAGE)
        self.assertIn('统一超时/秒（各流程分别计时）', web.PAGE)
        self.assertNotIn('id="anito"', web.PAGE)
        self.assertNotIn('id="itemto"', web.PAGE)
        self.assertNotIn("anisette_timeout:+$('anito').value", web.PAGE)
        self.assertNotIn("item_timeout:+$('itemto').value", web.PAGE)
        self.assertNotIn('单条预算', Path(simple.__file__).read_text(encoding='utf-8'))
        self.assertIn('startup.public_header_retries', web.PAGE)

    def test_page_grid_cannot_expand_past_the_viewport(self):
        import web
        self.assertIn('minmax(280px,330px) minmax(0,1fr)', web.PAGE)
        self.assertIn('.layout>*{min-width:0}', web.PAGE)
        self.assertIn('.scroll{max-height:520px;max-width:100%;overflow:auto}', web.PAGE)
        self.assertIn('min-width:0;overflow:hidden', web.PAGE)
        self.assertIn('.panel>.hd>span{min-width:0;max-width:100%', web.PAGE)

    def test_ip_pool_refill_scales_with_concurrency(self):
        large = IpPool('http://invalid/{num}', threads=1000)
        self.assertEqual(1000, large.refill_batch)
        self.assertEqual(500, large.low_water)
        self.assertEqual(1000, large.high_water)
        small = IpPool('http://invalid/{num}', threads=100)
        self.assertEqual(200, small.refill_batch)
        self.assertEqual(50, small.low_water)

    def test_ip_pool_warm_reports_live_progress(self):
        pool = IpPool('http://invalid/{num}', threads=2, initial_max=4,
                      batch=2)
        calls = []
        next_port = iter((9001, 9002, 9003, 9004))
        pool._fetch = lambda count: [
            f'socks5h://127.0.0.1:{next(next_port)}'
            for _ in range(count)
        ]
        warmed = pool.warm(extra=1, progress=calls.append)
        self.assertEqual(4, warmed)
        self.assertEqual('start', calls[0]['stage'])
        self.assertEqual('complete', calls[-1]['stage'])
        self.assertEqual([0, 2, 4, 4], [row['fetched'] for row in calls])
        self.assertTrue(all(row['target'] == 4 for row in calls))

    def test_supplier_wakeup_does_not_bypass_refill_interval(self):
        pool = IpPool('http://invalid/{num}', threads=1,
                      refill_interval=.5)
        calls = []
        pool._fetch = lambda num: calls.append(time.monotonic()) or []
        pool.start()
        until = time.monotonic() + .15
        while time.monotonic() < until:
            pool._refill_wakeup.set()
            time.sleep(.001)
        pool.stop()
        self.assertLessEqual(len(calls), 1)

    def test_bad_proxy_is_discarded_without_quarantine(self):
        pool = IpPool('http://invalid/{num}', threads=1)
        now = time.monotonic()
        proxy = 'socks5h://127.0.0.1:9000'
        first = pool._accept([proxy], now=now)
        self.assertEqual(1, len(first))
        self.assertEqual('discarded', pool.release(
            0, first[0][0], first[0][1], healthy=False))
        self.assertEqual(1, len(pool._accept([proxy], now=now + 0.1)))
        self.assertEqual(1, pool.stats['discarded'])
        self.assertNotIn('quarantined', pool.stats)

    def test_bad_proxy_discard_only_removes_exact_host_and_port(self):
        pool = IpPool('http://invalid/{num}', threads=1)
        now = time.monotonic()
        bad = 'socks5h://147.182.194.69:8563'
        sibling = 'socks5h://147.182.194.69:8573'
        accepted = pool._accept([bad, sibling], now=now)
        pool.release(0, accepted[0][0], accepted[0][1], healthy=False)
        self.assertNotIn(bad, pool._seen)
        self.assertIn(sibling, pool._seen)

    def test_live_state_lock_uses_waiter_queue(self):
        gate = _new_state_lock()
        self.assertIsInstance(gate, threading.Semaphore)
        self.assertTrue(gate.acquire(blocking=False))
        self.assertFalse(gate.acquire(blocking=False))
        gate.release()
        self.assertTrue(gate.acquire(blocking=False))
        gate.release()

    def test_device_info_avoids_file_lock_stampede(self):
        from unittest.mock import Mock
        gate = threading.Lock()
        pool = Mock()
        profile = {'client_info': 'fixture-client', 'user_agent': 'fixture-agent'}
        self.assertEqual(profile, _shared_device_info(
            pool, profile, {}, gate, 20, provider_direct=True))
        pool.info.assert_not_called()

        pool.info.return_value = dict(profile)
        cache = {}
        first = _shared_device_info(pool, None, cache, gate, 20,
                                    provider_direct=True)
        second = _shared_device_info(pool, None, cache, gate, 20,
                                     provider_direct=True)
        self.assertEqual(first, second)
        pool.info.assert_called_once_with(20, proxy=None, provider_direct=True)

    def test_multi_process_uses_thread_worker(self):
        import run_mp
        self.assertTrue(run_mp.WORKER.endswith('simple.py'))

    def test_single_process_starts_immediately_while_index_builds(self):
        from pathlib import Path
        from unittest.mock import Mock, patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'data').mkdir()
            accounts = root / 'accounts.txt'
            accounts.write_text('fixture@example.invalid----fixture\n')
            state = dict(web.STATE, proc=None, take_pending=False,
                         log=str(root / 'data' / 'run.log'))
            with patch.object(web, 'HERE', directory), \
                 patch.object(web, 'LIVE', str(root / 'data' / 'live.json')), \
                 patch.object(web, 'TASK_STATE', str(root / 'data' / 'task-process.json')), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, 'is_running', return_value=False), \
                 patch.object(web, 'proxy_api', return_value='http://fixture.invalid/{num}'), \
                 patch.object(web.subprocess, 'Popen', return_value=Mock(pid=123)) as launch:
                result = web.start_job(str(accounts), 2, 1)
            self.assertTrue(result['ok'])
            command = launch.call_args.args[0]
            self.assertEqual('run_mp.py', Path(command[1]).name)
            self.assertIn('--byte-stream', command)
            self.assertEqual('1', command[command.index('--start-line') + 1])
            self.assertNotIn('--source-index', command)
            for flag in ('--timeout', '--anisette-timeout',
                         '--register-timeout', '--web-timeout'):
                self.assertEqual('20.0', command[command.index(flag) + 1])
            self.assertNotIn('--item-timeout', command)
            self.assertTrue(launch.call_args.kwargs['start_new_session'])
            task = json.loads((root / 'data' / 'task-process.json').read_text())
            self.assertEqual(123, task['pid'])

    def test_live_polling_does_not_overlap(self):
        import web
        self.assertIn('if(TICK_RUNNING) return', web.PAGE)
        self.assertIn('controller.abort(), 30000', web.PAGE)
        self.assertNotIn('fetch(\'/api/live?t=\'+Date.now())).json()', web.PAGE)

    def test_missing_proxy_is_safe_to_record(self):
        self.assertEqual('', _proxy_host(None))
        self.assertEqual('127.0.0.1:8080',
                         _proxy_host('http://user:secret@127.0.0.1:8080'))

    def test_proxy_entry_metrics_distinguish_reissue_from_real_entry_change(self):
        self.assertEqual((['gate:1000', 'gate:1000'], False, 0),
                         proxy_entry_metrics(['gate:1000', 'gate:1000']))
        self.assertEqual((['gate:1000', 'gate:1001'], True, 1),
                         proxy_entry_metrics(['gate:1000', 'gate:1001']))

    def test_delayed_retry_does_not_block_the_next_normal_account(self):
        now = [100.0]
        queue = DelayedRetryQueue(
            [('first', 'pw1'), ('second', 'pw2')], clock=lambda: now[0])
        first, context, was_retry = queue.take()
        self.assertEqual(('first', 'pw1'), first)
        self.assertIsNone(context)
        self.assertFalse(was_retry)
        queue.defer(first, {'attempts': 1}, DELAYED_RETRY_SECONDS)
        second, context, was_retry = queue.take()
        self.assertEqual(('second', 'pw2'), second)
        self.assertIsNone(context)
        self.assertFalse(was_retry)
        queue.complete()
        self.assertAlmostEqual(3.0, queue.ready_wait())
        self.assertEqual((None, None, False), queue.take())
        now[0] += 3.0
        retried, context, was_retry = queue.take()
        self.assertEqual(first, retried)
        self.assertEqual({'attempts': 1}, context)
        self.assertTrue(was_retry)
        queue.complete()
        self.assertEqual(0, queue.pending())

    def test_scheduler_releases_exact_byte_budget_after_persistence(self):
        rows = [('a' * 20, 'x'), ('b' * 20, 'y')]
        queue = DelayedRetryQueue(
            rows, ready_max=1, max_records=1, max_bytes=80,
            record_size=lambda task: len(task[0]))
        first, _, _ = queue.take()
        self.assertEqual(rows[0], first)
        ticket = queue.terminal_ticket()
        before = queue.snapshot()
        self.assertEqual(20, before['admitted_bytes'])
        queue.complete_tickets([ticket])
        deadline = time.monotonic() + 1
        while queue.snapshot()['completed'] < 1 or queue.ready_wait() != 0:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        second, _, _ = queue.take()
        self.assertEqual(rows[1], second)
        ticket = queue.terminal_ticket()
        queue.complete_tickets([ticket])
        self.assertEqual(0, queue.snapshot()['admitted_bytes'])

    def test_scheduler_reports_oversized_record_without_false_completion(self):
        queue = DelayedRetryQueue(
            [('oversized', 'row')], ready_max=1, max_records=1,
            max_bytes=1024, record_size=lambda task: 1025)
        deadline = time.monotonic() + 1
        while queue.producer_error() is None:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        self.assertIsInstance(queue.producer_error(), ValueError)
        self.assertFalse(queue.finished())

    def test_scheduler_stop_unblocks_a_full_producer(self):
        queue = DelayedRetryQueue(
            ((str(index), 'pw') for index in range(1000)),
            ready_max=1, max_records=1, max_bytes=1024)
        deadline = time.monotonic() + 1
        while queue.snapshot()['admitted'] != 1:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        queue.stop()
        deadline = time.monotonic() + 1
        while not queue.snapshot()['producer_done']:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        self.assertTrue(queue.snapshot()['stopped'])

    def test_unpersisted_results_backpressure_source_admission(self):
        queue = DelayedRetryQueue(
            ((str(index), 'pw') for index in range(100)),
            ready_max=2, max_records=3, max_bytes=4096)
        tickets = []
        deadline = time.monotonic() + 1
        while len(tickets) < 3:
            task, _, _ = queue.take()
            if task is None:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
                continue
            tickets.append(queue.terminal_ticket())
        time.sleep(.03)
        snapshot = queue.snapshot()
        self.assertEqual(3, snapshot['admitted'])
        self.assertFalse(snapshot['producer_done'])
        queue.complete_tickets(tickets)
        queue.stop()

    def test_all_long_backoffs_remain_bounded_and_not_finished(self):
        now = [10.0]
        queue = DelayedRetryQueue(
            ((str(index), 'pw') for index in range(10)),
            clock=lambda: now[0], ready_max=2, max_records=2,
            max_bytes=4096)
        deadline = time.monotonic() + 1
        deferred = 0
        while deferred < 2:
            task, _, _ = queue.take()
            if task is None:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
                continue
            queue.defer(task, {'retry': 1}, delay=60)
            deferred += 1
        snapshot = queue.snapshot()
        self.assertEqual(2, snapshot['admitted'])
        self.assertEqual(2, snapshot['delayed'])
        self.assertFalse(queue.finished())
        self.assertAlmostEqual(60.0, queue.ready_wait())
        queue.stop()

    def test_retry_waiting_is_visible_in_progress_panel(self):
        import web
        self.assertIn('d.retry_waiting', web.PAGE)
        self.assertIn('秒延迟队列', web.PAGE)

    def test_cpu_display_distinguishes_current_from_average(self):
        import web
        self.assertEqual(3153.82, web._parse_cpu_time('52:33.82'))
        self.assertEqual(3723.5, web._parse_cpu_time('1:02:03.5'))
        self.assertIsNone(web._parse_cpu_time('not-a-time'))
        self.assertIn('CPU 当前 ${Number(nowCores).toFixed(2)} 核', web.PAGE)
        self.assertIn('· 平均 ${procCores.toFixed(2)} 核', web.PAGE)

    def test_stop_uses_persisted_process_group_after_web_restart(self):
        from unittest.mock import patch
        import web
        record = {'pid': 321, 'pgid': 654, 'pid_start': 'token'}
        state = dict(web.STATE, proc=None)
        alive = iter((True, True, False, False, False))
        with patch.object(web, 'STATE', state), \
             patch.object(web, '_active_task_record', return_value=record), \
             patch.object(web, '_group_alive', side_effect=lambda pgid: next(alive)), \
             patch.object(web.os, 'killpg') as killpg, \
             patch.object(web, '_clear_task_record') as clear, \
             patch.object(web.time, 'sleep'):
            result = web.stop_job()
        self.assertTrue(result['ok'])
        killpg.assert_called_once_with(654, web.signal.SIGTERM)
        clear.assert_called_once_with()

    def test_linux_group_check_ignores_zombies(self):
        from pathlib import Path
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            zombie = root / '101'
            live = root / '102'
            zombie.mkdir()
            live.mkdir()
            zombie.joinpath('stat').write_text('101 (worker) Z 1 654 0 0')
            live.joinpath('stat').write_text('102 (worker) S 1 654 0 0')
            self.assertTrue(web._linux_group_has_live_member(654, directory))
            live.joinpath('stat').unlink()
            self.assertFalse(web._linux_group_has_live_member(654, directory))

    def test_result_filter_scans_beyond_old_four_megabyte_tail(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / 'run.jsonl'
            with result_file.open('w', encoding='utf-8') as handle:
                handle.write(json.dumps({
                    'email': 'first@example.invalid',
                    'status': 'undetermined',
                    'detail': 'fixture'}) + '\n')
                for index in range(50000):
                    handle.write(json.dumps({
                        'email': f'user{index}@example.invalid',
                        'status': 'wrong_password',
                        'detail': 'x' * 100}) + '\n')
            self.assertGreater(result_file.stat().st_size, 4 * 1024 * 1024)
            state = dict(web.STATE, run_out=str(result_file), started_at=1)
            with patch.object(web, 'STATE', state):
                web._RESULT_PROGRESS.clear()
                result = object.__new__(web.Handler)._results('other', 100)
            self.assertEqual(1, result['total'])
            self.assertEqual('first@example.invalid', result['rows'][0]['email'])
            self.assertTrue(result['incremental'])

    def test_result_filter_incrementally_refreshes_appended_rows(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / 'run.jsonl'
            result_file.write_text(json.dumps({
                'email': 'first@example.invalid', 'status': 'timeout'}) + '\n',
                encoding='utf-8')
            state = dict(web.STATE, run_out=str(result_file), started_at=1)
            with patch.object(web, 'STATE', state):
                web._RESULT_PROGRESS.clear()
                first = object.__new__(web.Handler)._results('timeout', 100)
                with result_file.open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps({
                        'email': 'second@example.invalid',
                        'status': 'timeout'}) + '\n')
                second = object.__new__(web.Handler)._results('timeout', 100)
            self.assertEqual(1, first['total'])
            self.assertEqual(2, second['total'])
            self.assertNotEqual(first['revision'], second['revision'])
            self.assertEqual('second@example.invalid', second['rows'][0]['email'])

    def test_result_filter_cache_is_bounded_for_multi_million_shape(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / 'run.jsonl'
            result_file.write_text(''.join(json.dumps({
                'email': f'user{index}@example.invalid', 'status': 'timeout'}) + '\n'
                for index in range(1200)), encoding='utf-8')
            state = dict(web.STATE, run_out=str(result_file), started_at=1)
            with patch.object(web, 'STATE', state):
                web._RESULT_PROGRESS.clear()
                result = object.__new__(web.Handler)._results('timeout', 100)
                cached = web._RESULT_PROGRESS[str(result_file.resolve())]
            self.assertEqual(1200, result['total'])
            self.assertEqual(100, len(result['rows']))
            self.assertEqual(web._RESULT_RECENT_LIMIT,
                             len(cached['recent_by_status']['timeout']))
            self.assertLessEqual(len(cached['recent']), web._RESULT_RECENT_LIMIT)
            self.assertEqual(web._RESULT_RECENT_LIMIT, len(cached['recent_all']))

    def test_multiprocess_filtered_rows_are_server_paginated(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            for process in range(2):
                (data / f'mp-p{process}.jsonl').write_text(''.join(
                    json.dumps({
                        'email': f'p{process}-{index}@example.invalid',
                        'status': 'timeout'}) + '\n'
                    for index in range(3)), encoding='utf-8')
            state = dict(web.STATE, run_out=str(root / 'missing.jsonl'),
                         started_at=1)
            with patch.object(web, 'HERE', str(root)), \
                 patch.object(web, 'STATE', state):
                web._RESULT_PROGRESS.clear()
                result = object.__new__(web.Handler)._results('timeout', 4)
            self.assertEqual(6, result['total'])
            self.assertEqual([
                'p0-2@example.invalid', 'p0-1@example.invalid',
                'p0-0@example.invalid', 'p1-2@example.invalid',
            ], [row['email'] for row in result['rows']])

    def test_result_pages_use_compact_offsets_and_refresh_after_append(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / 'run.jsonl'
            result_file.write_text(''.join(json.dumps({
                'email': f'user{index}@example.invalid', 'status': 'timeout'}) + '\n'
                for index in range(250)), encoding='utf-8')
            state = dict(web.STATE, run_out=str(result_file), started_at=1)
            with patch.object(web, 'STATE', state):
                web._RESULT_PROGRESS.clear()
                page2 = object.__new__(web.Handler)._results(
                    'timeout', 100, page=2)
                with result_file.open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps({
                        'email': 'appended@example.invalid',
                        'status': 'timeout'}) + '\n')
                page1 = object.__new__(web.Handler)._results(
                    'timeout', 100, page=1)
                cached = web._RESULT_PROGRESS[str(result_file.resolve())]
            self.assertEqual(3, page2['pages'])
            self.assertTrue(page2['has_prev'])
            self.assertTrue(page2['has_next'])
            self.assertEqual('user149@example.invalid', page2['rows'][0]['email'])
            self.assertEqual(251, page1['total'])
            self.assertEqual('appended@example.invalid', page1['rows'][0]['email'])
            self.assertEqual(251, len(cached['offsets']))

    def test_finished_multiprocess_filter_survives_web_restart(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            live_file = data / 'live.json'
            live_file.write_text(json.dumps({
                'done': 3, 'total': 3, 'processes': 2,
                'finished': True, 'by_status': {'timeout': 2}}),
                encoding='utf-8')
            (data / 'mp-p0.jsonl').write_text(json.dumps({
                'email': 'p0@example.invalid', 'status': 'timeout'}) + '\n',
                encoding='utf-8')
            (data / 'mp-p1.jsonl').write_text(''.join((
                json.dumps({'email': 'p1@example.invalid', 'status': 'timeout'}) + '\n',
                json.dumps({'email': 'ok@example.invalid', 'status': 'locked'}) + '\n')),
                encoding='utf-8')
            state = dict(web.STATE, run_out='', started_at=0, processes=1)
            with patch.object(web, 'HERE', str(root)), \
                 patch.object(web, 'LIVE', str(live_file)), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, '_active_task_record', return_value=None):
                web._RESULT_PROGRESS.clear()
                result = object.__new__(web.Handler)._results('timeout', 100)
            self.assertTrue(result['scoped'])
            self.assertEqual(2, result['total'])
            self.assertEqual({'p0@example.invalid', 'p1@example.invalid'},
                             {row['email'] for row in result['rows']})

    def test_finished_multiprocess_uses_published_unique_result_paths(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            first = data / 'run-123-p0.jsonl'
            second = data / 'run-123-p1.jsonl'
            first.write_text(json.dumps({
                'email': 'first@example.invalid', 'status': 'timeout'}) + '\n',
                encoding='utf-8')
            second.write_text(json.dumps({
                'email': 'second@example.invalid', 'status': 'locked'}) + '\n',
                encoding='utf-8')
            live_file = data / 'live.json'
            live_file.write_text(json.dumps({
                'done': 2, 'total': 2, 'processes': 2, 'finished': True,
                'result_paths': [str(first), str(second)]}), encoding='utf-8')
            state = dict(web.STATE, run_out='', started_at=0, processes=1)
            with patch.object(web, 'HERE', str(root)), \
                 patch.object(web, 'LIVE', str(live_file)), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, '_active_task_record', return_value=None):
                web._RESULT_PROGRESS.clear()
                result = object.__new__(web.Handler)._results('all', 100)
            self.assertTrue(result['scoped'])
            self.assertEqual(2, result['total'])
            self.assertEqual({'first@example.invalid', 'second@example.invalid'},
                             {row['email'] for row in result['rows']})

    def test_finished_single_process_filter_uses_latest_run_after_restart(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            live_file = data / 'live.json'
            live_file.write_text(json.dumps({
                'done': 1, 'total': 1, 'processes': 1, 'finished': True}),
                encoding='utf-8')
            old = data / 'run-1.jsonl'
            old.write_text(json.dumps({
                'email': 'old@example.invalid', 'status': 'timeout'}) + '\n',
                encoding='utf-8')
            current = data / 'run-2.jsonl'
            current.write_text(json.dumps({
                'email': 'current@example.invalid', 'status': 'timeout'}) + '\n',
                encoding='utf-8')
            os.utime(old, (1, 1))
            os.utime(current, (2, 2))
            state = dict(web.STATE, run_out='', started_at=0, processes=1)
            with patch.object(web, 'HERE', str(root)), \
                 patch.object(web, 'LIVE', str(live_file)), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, '_active_task_record', return_value=None):
                web._RESULT_PROGRESS.clear()
                result = object.__new__(web.Handler)._results('timeout', 100)
            self.assertTrue(result['scoped'])
            self.assertEqual(1, result['total'])
            self.assertEqual('current@example.invalid', result['rows'][0]['email'])

    def test_need_mac_is_grouped_into_other_results(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / 'run.jsonl'
            result_file.write_text(json.dumps({
                'email': 'device@example.invalid',
                'status': 'need_mac',
                'detail': 'fixture'}) + '\n', encoding='utf-8')
            state = dict(web.STATE, run_out=str(result_file), started_at=1)
            with patch.object(web, 'STATE', state):
                result = object.__new__(web.Handler)._results('other', 100)
            self.assertEqual(1, result['total'])
            self.assertEqual('need_mac', result['rows'][0]['status'])

    def test_filtered_results_preserve_web_review_fields(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / 'run.jsonl'
            result_file.write_text(json.dumps({
                'email': 'repair@example.invalid', 'status': 'need_2fa',
                'detail': 'au=repair', 'web_status': 'web_timeout',
                'web_ec': None, 'web_detail': 'fixture review',
                'web_method': 'repair_unspecified', 'web_auth_type': 'hsa2',
                'web_attempts': 2, 'web_proxy_rotations': 1,
                'web_rotation_exhausted': False, 'web_ms': 1234.5}) + '\n',
                encoding='utf-8')
            state = dict(web.STATE, run_out=str(result_file), started_at=1)
            with patch.object(web, 'STATE', state):
                result = object.__new__(web.Handler)._results('need_2fa', 100)
            row = result['rows'][0]
            self.assertEqual('web_timeout', row['web_status'])
            self.assertEqual('fixture review', row['web_detail'])
            self.assertEqual('repair_unspecified', row['web_method'])
            self.assertEqual('hsa2', row['web_auth_type'])
            self.assertEqual(2, row['web_attempts'])
            self.assertEqual(1, row['web_proxy_rotations'])
            self.assertEqual(1234.5, row['web_ms'])

    def test_filtered_timeout_results_preserve_proxy_retry_trace(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / 'run.jsonl'
            result_file.write_text(json.dumps({
                'email': 'timeout@example.invalid', 'status': 'timeout',
                'http': 503, 'attempts': 5, 'retry_reason': 'http=503',
                'proxy_changed': True, 'proxy_change_count': 4,
                'proxy_entries': ['gate:1000', 'gate:1001', 'gate:1002'],
                'retry_ip_ms': [8.1, 9.2], 'ip_wait_none': False}) + '\n',
                encoding='utf-8')
            state = dict(web.STATE, run_out=str(result_file), started_at=1)
            with patch.object(web, 'STATE', state):
                result = object.__new__(web.Handler)._results('timeout', 100)
            row = result['rows'][0]
            self.assertEqual('http=503', row['retry_reason'])
            self.assertTrue(row['proxy_changed'])
            self.assertEqual(4, row['proxy_change_count'])
            self.assertEqual(['gate:1000', 'gate:1001', 'gate:1002'],
                             row['proxy_entries'])
            self.assertEqual([8.1, 9.2], row['retry_ip_ms'])
            self.assertFalse(row['ip_wait_none'])

    def test_result_search_scans_current_run_by_account(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / 'run.jsonl'
            result_file.write_text('\n'.join((
                json.dumps({'email':'alpha@example.com','status':'locked'}),
                json.dumps({'email':'Needle.User@example.com','status':'wrong_password'}),
            )) + '\n', encoding='utf-8')
            state = dict(web.STATE, run_out=str(result_file), started_at=1)
            with patch.object(web, 'STATE', state):
                result = object.__new__(web.Handler)._results('all', 100, 'needle.user')
            self.assertEqual(1, result['total'])
            self.assertEqual('Needle.User@example.com', result['rows'][0]['email'])
            self.assertEqual('needle.user', result['query'])

    def test_result_search_pages_reuse_compact_match_offsets(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / 'run.jsonl'
            result_file.write_text(''.join(json.dumps({
                'email': f'needle{index}@example.invalid',
                'status': 'timeout'}) + '\n' for index in range(250)),
                encoding='utf-8')
            state = dict(web.STATE, run_out=str(result_file), started_at=1)
            with patch.object(web, 'STATE', state):
                web._RESULT_PROGRESS.clear()
                web._RESULT_QUERY_CACHE.clear()
                page2 = object.__new__(web.Handler)._results(
                    'timeout', 100, 'needle', page=2)
                cached = next(iter(web._RESULT_QUERY_CACHE.values()))
                page1 = object.__new__(web.Handler)._results(
                    'timeout', 100, 'needle', page=1)
            self.assertEqual(250, page2['total'])
            self.assertEqual(3, page2['pages'])
            self.assertTrue(page2['has_prev'])
            self.assertTrue(page2['has_next'])
            self.assertEqual('needle149@example.invalid',
                             page2['rows'][0]['email'])
            self.assertEqual('needle249@example.invalid',
                             page1['rows'][0]['email'])
            self.assertEqual(250, len(cached['offsets']))

    def test_stale_live_state_uses_incremental_result_progress(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            live_file = root / 'live.json'
            result_file = root / 'run.jsonl'
            accounts = root / 'accounts.txt'
            accounts.write_text(''.join(
                f'user{i}@example.invalid----fixture\n' for i in range(10)))
            live_file.write_text(json.dumps({'done': 0}))
            os.utime(live_file, (1, 1))
            result_file.write_text(''.join(json.dumps({
                'email': f'user{i}@example.invalid',
                'status': 'wrong_password' if i < 2 else 'locked'}) + '\n'
                for i in range(3)))
            # An indexed task has a persisted exact total; live polling must
            # not synchronously prepare the source to reconstruct that value.
            record = {'pid': 123, 'started_at': 1, 'threads': 2,
                      'processes': 1, 'limit': 0, 'total': 10,
                      'accounts': str(accounts), 'run_out': str(result_file)}
            state = dict(web.STATE, accounts=str(accounts), total=0)
            with patch.object(web, 'LIVE', str(live_file)), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, '_active_task_record', return_value=record), \
                 patch.object(web.time, 'time', return_value=11):
                result = web._live_state_uncached()
            self.assertEqual(3, result['done'])
            self.assertEqual(0.3, result['rate'])
            self.assertEqual(1080, result['per_hour'])
            self.assertEqual(10, result['total'])
            self.assertEqual(2, result['threads'])
            self.assertEqual(1, result['processes'])
            self.assertEqual({'wrong_password': 2, 'locked': 1},
                             result['by_status'])
            self.assertEqual(3, len(result['recent']))
            self.assertTrue(result['live_fallback'])
            self.assertTrue(result['running'])
            self.assertEqual(123, result['pid'])

    def test_multiprocess_result_files_recover_fresh_but_frozen_live_state(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            live_file = root / 'live.json'
            accounts = root / 'accounts.txt'
            accounts.write_text(''.join(
                f'user{i}@example.invalid----fixture\n' for i in range(5)))
            live_file.write_text(json.dumps({'done': 0, 'elapsed': 1,
                                             'total': 5, 'processes': 2}))
            (data / 'mp-p0.jsonl').write_text(''.join(json.dumps({
                'email': f'a{i}@example.invalid', 'status': 'wrong_password'}) + '\n'
                for i in range(2)))
            (data / 'mp-p1.jsonl').write_text(''.join(json.dumps({
                'email': f'b{i}@example.invalid', 'status': 'locked'}) + '\n'
                for i in range(3)))
            record = {'pid': 123, 'pgid': 123, 'started_at': 1,
                      'threads': 2, 'processes': 2, 'total': 5,
                      'accounts': str(accounts), 'run_out': str(root / 'unused.jsonl')}
            state = dict(web.STATE, accounts=str(accounts), total=5, processes=2)
            with patch.object(web, 'HERE', directory), \
                 patch.object(web, 'LIVE', str(live_file)), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, '_active_task_record', return_value=record), \
                 patch.object(web, '_process_cpu_now', return_value=None), \
                 patch.object(web.time, 'time', return_value=11):
                web._RESULT_PROGRESS.clear()
                result = web._live_state_uncached()
            self.assertEqual(5, result['done'])
            self.assertEqual({'wrong_password': 2, 'locked': 3},
                             result['by_status'])
            self.assertTrue(result['live_fallback'])
            self.assertEqual(1800, result['per_hour'])

    def test_finished_multiprocess_page_recovers_persisted_partial_results(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            live_file = root / 'live.json'
            live_file.write_text(json.dumps({
                'done': 0, 'elapsed': 10, 'total': 10, 'processes': 2,
                'finished': False}))
            (data / 'mp-p0.jsonl').write_text(
                json.dumps({'status': 'wrong_password'}) + '\n')
            (data / 'mp-p1.jsonl').write_text(''.join(
                json.dumps({'status': 'locked'}) + '\n' for _ in range(2)))
            with patch.object(web, 'HERE', directory), \
                 patch.object(web, 'LIVE', str(live_file)), \
                 patch.object(web, '_active_task_record', return_value=None):
                web._RESULT_PROGRESS.clear()
                result = web._live_state_uncached()
            self.assertEqual(3, result['done'])
            self.assertEqual(7, result['incomplete'])
            self.assertEqual('incomplete', result['status'])
            self.assertTrue(result['finished'])
            self.assertTrue(result['live_fallback'])

    def test_browser_live_endpoint_uses_resilient_state(self):
        from unittest.mock import patch
        import web
        expected = {'running': True, 'done': 7, 'live_fallback': True}
        with patch.object(web, 'live_state', return_value=expected) as state:
            self.assertIs(expected, web.read_live())
        state.assert_called_once_with()

    def test_fresh_live_state_never_regresses_behind_result_file(self):
        from pathlib import Path
        from unittest.mock import patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            live_file = root / 'live.json'
            result_file = root / 'run.jsonl'
            accounts = root / 'accounts.txt'
            accounts.write_text(''.join(
                f'user{i}@example.invalid----fixture\n' for i in range(3)))
            live_file.write_text(json.dumps({
                'done': 1, 'total': 3,
                'by_status': {'wrong_password': 1}}))
            result_file.write_text(''.join(json.dumps({
                'email': f'user{i}@example.invalid',
                'status': 'wrong_password'}) + '\n' for i in range(3)))
            record = {'pid': 123, 'started_at': time.time(), 'threads': 2,
                      'processes': 1, 'total': 3, 'accounts': str(accounts),
                      'run_out': str(result_file)}
            state = dict(web.STATE, accounts=str(accounts), total=3)
            with patch.object(web, 'LIVE', str(live_file)), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, '_active_task_record', return_value=record), \
                 patch.object(web, '_process_cpu_now', return_value=None):
                result = web._live_state_uncached()
            self.assertEqual(3, result['done'])
            self.assertEqual({'wrong_password': 3}, result['by_status'])
            self.assertTrue(result['live_fallback'])

    def test_result_table_formats_duration_as_seconds(self):
        import web
        self.assertIn('耗时（秒）', web.PAGE)

    def test_ip_pool_inventory_is_visible_in_progress_panel(self):
        import web
        self.assertIn('id="mIpPool"', web.PAGE)
        self.assertIn('IP池 库存', web.PAGE)
        self.assertIn("pool.available", web.PAGE)
        self.assertIn('pool.by_process', web.PAGE)
        self.assertIn('`P${p.process} `', web.PAGE)
        self.assertIn('· 合计 ', web.PAGE)
        self.assertIn("'补货中'", web.PAGE)
        self.assertEqual(1, web.PAGE.count(
            "const seconds = r.ms == null ? '--' : (Number(r.ms) / 1000).toFixed(2);"))
        self.assertEqual(1, web.PAGE.count('${seconds}</td>'))

    def test_startup_progress_is_visible_before_first_result(self):
        import web
        for marker in ('id="startupPanel"', 'id="mStartupPhase"',
                       'id="mStartupProxy"', 'id="mStartupDevices"',
                       'id="mStartupHeaders"', 'id="mStartupProcesses"'):
            self.assertIn(marker, web.PAGE)
        self.assertIn("device_scan:'扫描设备'", web.PAGE)
        self.assertIn("proxy_fetch:'拉取代理'", web.PAGE)
        self.assertIn("device_register:'注册设备'", web.PAGE)
        self.assertIn("public_header:'获取公共头'", web.PAGE)
        self.assertIn('startup.proxy_fetched', web.PAGE)
        self.assertIn('startup.device_loaded', web.PAGE)
        self.assertIn('startup.public_header_waiting', web.PAGE)
        self.assertIn('startup.threads_created', web.PAGE)
        self.assertIn('startup.business_inflight', web.PAGE)
        self.assertIn('id="versionTag">v2026.12.03.8.30', web.PAGE)
        self.assertIn('function formatRemainingSeconds', web.PAGE)
        self.assertIn('const MAX_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024;', web.PAGE)
        self.assertIn('if(file.size > MAX_UPLOAD_BYTES)', web.PAGE)
        self.assertIn('const UPLOAD_PART_BYTES = 64 * 1024 * 1024;', web.PAGE)
        self.assertIn("fetch('/api/upload/init'", web.PAGE)
        self.assertIn("fetch('/api/upload/finish'", web.PAGE)
        self.assertIn("fetch('/api/upload-status?id='", web.PAGE)
        self.assertIn('file.slice(offset, end)', web.PAGE)
        self.assertIn('new XMLHttpRequest()', web.PAGE)
        self.assertIn('xhr.upload.onprogress', web.PAGE)
        self.assertIn('id="uploadProgress"', web.PAGE)
        self.assertIn('id="cancelUpload"', web.PAGE)
        self.assertIn("if(activeUploadXhr) activeUploadXhr.abort()", web.PAGE)
        self.assertIn('上传已取消，重新选择 ${file.name} 可断点续传', web.PAGE)
        self.assertNotIn('CompressionStream', web.PAGE)
        self.assertIn('<div class="v v-green" id="sRate">0</div>', web.PAGE)
        self.assertNotIn('<div class="v sm v-green" id="sRate">0</div>', web.PAGE)
        self.assertNotIn('程序会按需要的数量自动替换 num', web.PAGE)
        self.assertNotIn('线程已并发启动，设备、代理、公共头进展实时显示', web.PAGE)
        self.assertNotIn('res.warmup_hint', web.PAGE)
        self.assertIn('<span class="tag">py模型</span>', web.PAGE)
        self.assertNotIn('极简模型', web.PAGE)
        self.assertIn('id="mStages">线程阶段 --', web.PAGE)
        self.assertIn('<div class="pool-meta">', web.PAGE)
        self.assertIn('grid-template-columns:minmax(170px,.7fr) minmax(0,2fr)', web.PAGE)
        self.assertNotIn('id="noreg"', web.PAGE)
        self.assertNotIn("no_register:$('noreg').checked", web.PAGE)
        self.assertIn("localStorage.setItem(TASK_SETTINGS_KEY", web.PAGE)
        self.assertIn('restoreTaskSettings(); loadAccounts()', web.PAGE)
        self.assertIn('otp_reuse:+$(\'otpreuse\').value', web.PAGE)
        self.assertIn('id="totalConcurrency" value="800"', web.PAGE)
        self.assertIn('id="coreCount" value="8"', web.PAGE)
        self.assertIn('type="hidden" id="processes" value="8"', web.PAGE)
        self.assertIn("Math.ceil(requested/p)", web.PAGE)
        self.assertIn("$('processes').value=String(p)", web.PAGE)
        self.assertIn("$('coreCount').addEventListener('input', syncConcurrency)", web.PAGE)
        self.assertNotIn('id="modeTag"', web.PAGE)
        self.assertNotIn('id="limit"', web.PAGE)
        self.assertIn('<title>ID 校验</title>', web.PAGE)
        self.assertIn('<h1>ID 校验</h1>', web.PAGE)
        self.assertIn('id="accountHistory"', web.PAGE)
        self.assertIn("fetch('/api/account-files?t='", web.PAGE)
        self.assertIn("post('/api/select-account-file', {id})", web.PAGE)
        self.assertIn('id="manageAccountFiles"', web.PAGE)
        self.assertIn('id="selectAllHistory"', web.PAGE)
        self.assertIn('id="deleteAccountFiles"', web.PAGE)
        self.assertIn("post('/api/delete-account-files', {ids})", web.PAGE)
        self.assertIn('limit:0', web.PAGE)
        self.assertNotIn('a.top_domains?.[0]?.[0]', web.PAGE)
        self.assertNotIn('密码=用户名 ${a.password_equals_ratio}', web.PAGE)

    def test_start_publishes_device_scan_before_worker_spawn(self):
        from pathlib import Path
        from unittest.mock import Mock, patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accounts = root / 'accounts.txt'
            accounts.write_text('user@example.invalid----password\n', encoding='utf-8')
            live = root / 'live.json'
            device_root = root / 'devices-simple'
            device_key = __import__('hashlib').sha256(
                web.DEVICE_ORIGIN.encode()).hexdigest()[:24]
            (device_root / device_key / 'devices' / '1').mkdir(parents=True)
            proc = Mock(pid=os.getpid())
            state = dict(web.STATE, log=str(root / 'run.log'), proc=None)
            with patch.object(web, 'STATE', state), \
                 patch.object(web, 'LIVE', str(live)), \
                 patch.object(web, 'DEVICE_ROOT', str(device_root)), \
                 patch.object(web, 'PYTHON', '/fake/python'), \
                 patch.object(web, 'proxy_api', return_value='http://proxy/{num}'), \
                 patch.object(web, '_write_task_record'), \
                 patch.object(web, 'is_running', return_value=False), \
                 patch.object(web.subprocess, 'Popen', return_value=proc) as popen:
                result = web.start_job(str(accounts), 10, 0, processes=2)
                first = json.loads(live.read_text(encoding='utf-8'))
            self.assertTrue(result['ok'])
            self.assertEqual('device_scan', first['startup']['phase'])
            self.assertEqual(1, first['startup']['device_discovered'])
            self.assertEqual(2, first['startup']['process_total'])
            self.assertEqual(10, first['threads'])
            self.assertEqual(20, first['total_threads'])
            self.assertEqual(0, first['startup']['proxy_fetched'])
            popen.assert_called_once()
            command = popen.call_args.args[0]
            for flag in ('--timeout', '--anisette-timeout',
                         '--register-timeout', '--web-timeout'):
                self.assertEqual('20.0', command[command.index(flag) + 1])
            self.assertNotIn('--item-timeout', command)

    def test_configured_sixteen_cores_are_not_capped_to_eight(self):
        from pathlib import Path
        from unittest.mock import Mock, patch
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'data').mkdir()
            accounts = root / 'accounts.txt'
            accounts.write_text(''.join(
                f'user{index}@example.invalid----password\n' for index in range(1000)),
                encoding='utf-8')
            live = root / 'data' / 'live.json'
            proc = Mock(pid=os.getpid())
            state = dict(web.STATE, log=str(root / 'data' / 'run.log'), proc=None,
                         take_pending=False)
            with patch.object(web, 'HERE', directory), \
                 patch.object(web, 'LIVE', str(live)), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, 'proxy_api', return_value='http://proxy/{num}'), \
                 patch.object(web, '_count_device_slots', return_value=0), \
                 patch.object(web, '_write_task_record'), \
                 patch.object(web, '_write_task_history_record'), \
                 patch.object(web, 'is_running', return_value=False), \
                 patch.object(web.subprocess, 'Popen', return_value=proc) as popen:
                result = web.start_job(
                    str(accounts), 63, 0, processes=16,
                    total_concurrency=1000)
                first = json.loads(live.read_text(encoding='utf-8'))
            self.assertTrue(result['ok'])
            self.assertEqual(16, result['processes'])
            self.assertEqual(1000, result['total_threads'])
            self.assertEqual(16, first['startup']['process_total'])
            command = popen.call_args.args[0]
            self.assertEqual('16', command[command.index('--processes') + 1])
            self.assertEqual(
                '1000', command[command.index('--total-concurrency') + 1])
            self.assertIn('--byte-stream', command)
            self.assertEqual('1', command[command.index('--start-line') + 1])
            self.assertNotIn('--source-index', command)

    def test_small_account_batches_shrink_processes_and_child_threads(self):
        from argparse import Namespace
        from run_mp import build_jobs

        args = Namespace(offset=0, limit=0, processes=8, result_prefix='',
                         slot_base=0, threads=100)
        ten = build_jobs(args, 10)
        self.assertEqual(1, len(ten))
        self.assertEqual([10], [job['limit'] for job in ten])
        self.assertEqual([10], [job['threads'] for job in ten])

        uneven = build_jobs(args, 101)
        self.assertEqual(2, len(uneven))
        self.assertEqual([51, 50], [job['limit'] for job in uneven])
        self.assertEqual([51, 50], [job['threads'] for job in uneven])

        full = build_jobs(args, 800)
        self.assertEqual(8, len(full))
        self.assertEqual([100] * 8, [job['limit'] for job in full])
        self.assertEqual([100] * 8, [job['threads'] for job in full])

    def test_result_search_control_queries_backend(self):
        import web
        self.assertIn('id="resultSearch"', web.PAGE)
        self.assertIn('id="resultSearchBtn"', web.PAGE)
        self.assertIn('placeholder="输入完整邮箱查询（最多100条）"', web.PAGE)
        self.assertIn('&query=${encodeURIComponent(query)}', web.PAGE)
        self.assertIn('submitResultSearch', web.PAGE)
        self.assertIn('loadHistory(want || \'all\', true)', web.PAGE)
        self.assertIn('if(HIST_LOADING){ HIST_PENDING', web.PAGE)
        self.assertIn('requestedPage=RESULT_PAGE', web.PAGE)
        self.assertIn('page === RESULT_PAGE', web.PAGE)
        self.assertIn('loadHistory(pending[0], pending[1], pending[2], pending[3])', web.PAGE)
        self.assertIn("$('resultNext').disabled = !r.has_next;", web.PAGE)
        self.assertIn('HIST.revision !== r.revision', web.PAGE)
        self.assertIn('id="resultPrev"', web.PAGE)
        self.assertIn('id="resultNext"', web.PAGE)

    def test_web_fills_old_multiprocess_ip_pool_from_child_live_files(self):
        from pathlib import Path
        import web
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index, available in enumerate((500, 480)):
                (root / f'live-p{index}.json').write_text(json.dumps({
                    'ip_pool': {'available': available, 'low_water': 250,
                                'high_water': 750, 'supplier_alive': True},
                }), encoding='utf-8')
            value = web._multiprocess_ip_pool(
                {'processes': 2, 'ip_pool': {'processes': 2}}, directory)
            self.assertEqual(980, value['ip_pool']['available'])
            self.assertEqual(500, value['ip_pool']['low_water'])
            self.assertEqual(1500, value['ip_pool']['high_water'])
            self.assertEqual([500, 480], [
                row['available'] for row in value['ip_pool']['by_process']])

    def test_transport_http_zero_is_classified_as_timeout(self):
        row = gsa_async._result(
            'error', 'init timeout', time.time(), kind='network', http=0)
        self.assertEqual(0, row['http'])
        self.assertEqual('timeout', result_bucket(row))

    def test_http_503_is_retried_and_remains_timeout_when_exhausted(self):
        row = {'status': 'error', 'kind': 'server', 'http': 503,
               'detail': 'HTTP 503; Content-Type=text/html'}
        bucket = result_bucket(row)
        self.assertEqual('timeout', bucket)
        self.assertEqual(('5xx', 'http=503'), retry_kind(row, bucket))
        finalize_retry_exhausted(row)
        self.assertEqual('timeout', result_bucket(row))

    def test_retry_attempts_share_item_budget_evenly(self):
        self.assertAlmostEqual(20 / 3, _attempt_slice(20, 2, 1), places=4)
        self.assertAlmostEqual(20 / 3, _attempt_slice(40 / 3, 2, 2), places=4)
        self.assertAlmostEqual(20 / 3, _attempt_slice(20 / 3, 2, 3), places=4)


if __name__ == '__main__':
    unittest.main()
