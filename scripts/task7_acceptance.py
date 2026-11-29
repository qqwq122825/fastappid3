#!/usr/bin/env python3
"""Task 7 local-node acceptance harness.

The harness deliberately performs no third-party requests.  It exercises the
production upload, immutable preparation, indexed range reader, bounded
scheduler and durable result ledger with deterministic synthetic accounts.

The default profile is the formal Linux gate: a physically written 10 GiB
source, 12 process-owned ranges and a total thread budget of 2,000.  Use the
small profile in tests or while developing the harness itself.
"""
from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import queue
import resource
import shutil
import statistics
import subprocess
import sys
import threading
import time
import traceback
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gsanode import (IndexedLocalFileSource, LocalResultLedger,  # noqa: E402
                     PreparationService, TaskRunner, TaskSpec)
from simple import DelayedRetryQueue  # noqa: E402
from upload_store import (UPLOAD_PART_BYTES, append_session, claim_finalize,  # noqa: E402
                          create_session, finalize_session, session_status)


GIB = 1024 ** 3
MIB = 1024 ** 2
DEFAULT_BUDGET_PATH = ROOT / 'tests' / 'fixtures' / 'task0_test_budget.json'


def _load_frozen_budget(path: str | Path) -> dict:
    with Path(path).open(encoding='utf-8') as handle:
        value = json.load(handle)
    required = (
        'memory_budget_bytes', 'outbox_budget_bytes',
        'stop_deadline_seconds', 'ui_p95_limit_ms',
        'rate_limit_requests_per_second', 'ready_queue_max_records',
        'pipeline_max_records', 'pipeline_max_bytes',
    )
    if value.get('schema_version') != 1 or value.get('synthetic_only') is not True:
        raise RuntimeError('Task 0 synthetic budget is invalid')
    if any(not isinstance(value.get(key), int) or value[key] <= 0
           for key in required):
        raise RuntimeError('Task 0 synthetic budget has invalid limits')
    return value


def _partition(total: int, index: int, count: int) -> int:
    base, extra = divmod(max(0, int(total)), max(1, int(count)))
    return base + (1 if int(index) < extra else 0)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    with temporary.open('w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _rss_bytes() -> int:
    value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    # Linux reports KiB; macOS reports bytes.
    return value * 1024 if sys.platform.startswith('linux') else value


def generate_source(path: Path, requested_bytes: int, line_bytes: int) -> dict:
    """Physically write deterministic, valid, fixed-width account records."""
    line_bytes = max(128, int(line_bytes))
    requested_bytes = max(line_bytes, int(requested_bytes))
    records = int(math.ceil(requested_bytes / line_bytes))
    actual_bytes = records * line_bytes
    free = shutil.disk_usage(path.parent).free
    # Upload creates a second physical copy and SQLite/export need headroom.
    # Source + uploaded immutable copy + SQLite facts + streamed export.  This
    # is deliberately conservative and refuses before creating a partial
    # formal fixture when the target volume cannot hold the whole gate.
    required = actual_bytes * 4 + 2 * GIB
    if free < required:
        raise RuntimeError(
            f'insufficient disk: need {required} bytes, have {free} bytes')
    digest = hashlib.sha256()
    started = time.monotonic()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('wb', buffering=8 * MIB) as handle:
        for row_id in range(records):
            prefix = (f'u{row_id:012d}@example.test----p{row_id:012d}'
                      .encode('ascii'))
            if len(prefix) + 1 > line_bytes:
                raise RuntimeError('line width is too small for the fixture')
            line = prefix + b'x' * (line_bytes - len(prefix) - 1) + b'\n'
            handle.write(line)
            digest.update(line)
        handle.flush()
        os.fsync(handle.fileno())
    stat = path.stat()
    if stat.st_size != actual_bytes:
        raise AssertionError('physical fixture size mismatch')
    return {
        'path': str(path), 'requested_bytes': requested_bytes,
        'actual_bytes': actual_bytes, 'records': records,
        'line_bytes': line_bytes, 'sha256': digest.hexdigest(),
        'wall_seconds': time.monotonic() - started,
    }


def upload_with_resume(source: Path, upload_dir: Path) -> tuple[Path, dict]:
    """Use production upload sessions, including restart and replay semantics."""
    started = time.monotonic()
    size = source.stat().st_size
    meta = create_session(str(upload_dir), source.name, size)
    upload_id = meta['id']
    parts = 0
    replayed = False
    with source.open('rb') as handle:
        while int(meta['received']) < size:
            offset = int(meta['received'])
            length = min(UPLOAD_PART_BYTES, size - offset)
            handle.seek(offset)
            meta = append_session(handle, str(upload_dir), upload_id,
                                  offset, length)
            parts += 1
            if not replayed:
                # Simulate a lost HTTP acknowledgement: reopen durable status,
                # then replay the already committed first part.
                durable = session_status(str(upload_dir), upload_id)
                handle.seek(offset)
                replay = append_session(handle, str(upload_dir), upload_id,
                                        offset, length)
                if int(replay['received']) != int(durable['received']):
                    raise AssertionError('replayed part changed durable offset')
                meta = durable
                replayed = True
    claimed, meta = claim_finalize(str(upload_dir), upload_id)
    if not claimed:
        raise AssertionError('complete upload was not claimed for finalization')
    final_path = Path(finalize_session(str(upload_dir), upload_id))
    if final_path.stat().st_size != size:
        raise AssertionError('finalized upload size mismatch')
    return final_path, {
        'session_id': upload_id, 'parts': parts, 'replayed_part': replayed,
        'received': int(meta.get('received') or size),
        'final_bytes': final_path.stat().st_size,
        'wall_seconds': time.monotonic() - started,
    }


class _PeakMonitor:
    """Best-effort process-group RSS sampler without an extra dependency."""

    def __init__(self, processes):
        self.processes = processes
        self.peak_bytes = 0
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(3)

    def _run(self):
        while not self._stop.is_set():
            pids = [os.getpid()] + [item.pid for item in self.processes
                                    if item.pid and item.is_alive()]
            try:
                output = subprocess.check_output(
                    ['ps', '-o', 'rss=', '-p', ','.join(map(str, pids))],
                    text=True, stderr=subprocess.DEVNULL)
                total = sum(int(value.strip()) for value in output.splitlines()
                            if value.strip()) * 1024
                self.peak_bytes = max(self.peak_bytes, total)
                self.samples += 1
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
            self._stop.wait(0.2)


def _result_row(task, network_url: str = '') -> tuple[dict, float | None]:
    row_id, account, password = task
    network_ms = None
    if network_url:
        before = time.perf_counter()
        request = urllib.request.Request(
            f'{network_url}?row={int(row_id)}',
            headers={'X-Task7-Fixture': '1'})
        with urllib.request.urlopen(request, timeout=5) as response:
            if response.status != 200 or response.read() != b'fixture-ok':
                raise RuntimeError('loopback fixture returned an invalid response')
        network_ms = (time.perf_counter() - before) * 1000
    # Deterministic local fixture result; no network or credential validation.
    return {
        'source_row_id': int(row_id), 'email': str(account),
        'password': str(password), 'status': 'fixture_ok', 'http': 0,
        'fixture': True, 'network_probe_ms': network_ms,
    }, network_ms


class _LoopbackFixture:
    def __init__(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler contract
                if self.headers.get('X-Task7-Fixture') != '1':
                    self.send_error(403); return
                with owner._lock:
                    owner.requests += 1
                body = b'fixture-ok'
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers(); self.wfile.write(body)

            def log_message(self, _format, *_args):
                return

        self._lock = threading.Lock()
        self.requests = 0
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, name='task7-loopback', daemon=True)

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server.server_port}/fixture'

    def start(self):
        self.thread.start()

    def close(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(3)


def _execute_range(payload: dict, reports) -> None:
    """Process-owned indexed reader + scheduler + ledger acceptance worker."""
    try:
        started = time.monotonic()
        prepared = PreparationService.load_index(
            payload['index_path'], payload['source_path'])
        source = IndexedLocalFileSource(prepared)
        ledger = LocalResultLedger(
            payload['ledger_path'], source_identity=payload['source_identity'],
            row_start=payload['row_start'], row_count=payload['row_count'])
        rows = ((record.row_id, record.account, record.password)
                for record in source.iter_range(
                    payload['row_start'], payload['row_count']))
        rows = ledger.filter_uncommitted(rows)
        scheduler = DelayedRetryQueue(
            rows, ready_max=payload['ready_max'],
            max_records=payload['scheduler_records'],
            max_bytes=payload['scheduler_bytes'])
        results = queue.Queue(maxsize=payload['result_queue'])
        workers_done = threading.Event()
        stop = threading.Event()
        queue_peak = 0
        queue_peak_lock = threading.Lock()
        persisted = 0
        persisted_lock = threading.Lock()
        stop_after = int(payload.get('stop_after') or 0)
        stop_claimed = 0
        stop_claim_lock = threading.Lock()
        network_remaining = int(payload.get('network_probes') or 0)
        network_lock = threading.Lock()
        network_latencies = []
        worker_errors = []
        synthetic_delay_seconds = max(
            0.0, float(payload.get('synthetic_delay_seconds') or 0.0))
        worker_lifecycle_lock = threading.Lock()
        workers_started = 0
        active_workers = 0
        peak_active_workers = 0
        sampler_stop = threading.Event()
        scheduler_peaks = {
            'ready': 0, 'delayed': 0, 'inflight': 0,
            'admitted': 0, 'admitted_bytes': 0,
        }

        def sample_queues():
            nonlocal queue_peak
            while not sampler_stop.is_set():
                snapshot = scheduler.snapshot()
                for key in scheduler_peaks:
                    scheduler_peaks[key] = max(
                        scheduler_peaks[key], int(snapshot.get(key) or 0))
                try:
                    depth = results.qsize()
                except (NotImplementedError, OSError):
                    depth = 0
                with queue_peak_lock:
                    queue_peak = max(queue_peak, depth)
                sampler_stop.wait(0.002)

        def merge_results():
            nonlocal persisted
            batch = []
            tickets = []

            def flush_batch():
                nonlocal persisted
                if not batch:
                    return
                ledger.commit_batch(batch)
                scheduler.complete_tickets(tickets)
                with persisted_lock:
                    persisted += len(batch)
                    should_stop = stop_after and persisted >= stop_after
                batch.clear(); tickets.clear()
                if should_stop:
                    stop.set(); scheduler.stop()

            while not workers_done.is_set() or not results.empty():
                try:
                    ticket, row = results.get(timeout=0.05)
                except queue.Empty:
                    # A partial tail cannot wait for workers_done: workers keep
                    # waiting while its scheduler tickets are still inflight.
                    # Persist the tail at the idle boundary to break that
                    # dependency and make final progress durable.
                    flush_batch()
                    continue
                batch.append(row); tickets.append(ticket)
                if len(batch) >= payload['commit_batch'] or (
                        workers_done.is_set() and results.empty()):
                    flush_batch()
            flush_batch()

        merger = threading.Thread(target=merge_results,
                                  name='fixture-result-merger', daemon=True)
        merger.start()
        sampler = threading.Thread(target=sample_queues,
                                   name='fixture-queue-sampler', daemon=True)
        sampler.start()

        def run_worker():
            nonlocal queue_peak, network_remaining, stop_claimed
            nonlocal workers_started, active_workers, peak_active_workers
            with worker_lifecycle_lock:
                workers_started += 1
                active_workers += 1
                peak_active_workers = max(peak_active_workers, active_workers)
            try:
                while not stop.is_set():
                    # Serialize only the admission decision so STOP has a hard
                    # upper bound. Network/result work remains fully concurrent.
                    with stop_claim_lock:
                        if stop_after and stop_claimed >= stop_after:
                            stop.set(); scheduler.stop(); break
                        task, _, _ = scheduler.take()
                        if task is not None and stop_after:
                            stop_claimed += 1
                            if stop_claimed >= stop_after:
                                stop.set(); scheduler.stop()
                    if task is None:
                        wait = scheduler.ready_wait()
                        if wait is None:
                            break
                        time.sleep(min(0.01, max(0.001, wait)))
                        continue
                    ticket = scheduler.terminal_ticket()
                    with network_lock:
                        probe = network_remaining > 0
                        if probe:
                            network_remaining -= 1
                    try:
                        row, network_ms = _result_row(
                            task, payload.get('loopback_url', '') if probe else '')
                    except BaseException:  # keep the ticket releasable
                        with network_lock:
                            worker_errors.append(traceback.format_exc())
                        row, network_ms = _result_row(task)
                    if network_ms is not None:
                        with network_lock:
                            network_latencies.append(network_ms)
                    # Acceptance-only latency makes every configured worker
                    # observable without contacting a third-party service.
                    if synthetic_delay_seconds:
                        time.sleep(synthetic_delay_seconds)
                    results.put((ticket, row))
                    try:
                        depth = results.qsize()
                    except (NotImplementedError, OSError):
                        depth = 0
                    with queue_peak_lock:
                        queue_peak = max(queue_peak, depth)
            finally:
                with worker_lifecycle_lock:
                    active_workers -= 1

        threads = [threading.Thread(target=run_worker,
                                    name=f'fixture-{index}', daemon=True)
                   for index in range(payload['threads'])]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        scheduler.stop()
        workers_done.set()
        merger.join()
        sampler_stop.set(); sampler.join(2)
        if worker_errors:
            raise RuntimeError('loopback worker failed: ' + worker_errors[0])
        producer_error = scheduler.producer_error()
        if producer_error:
            raise producer_error
        checkpoint = ledger.checkpoint()
        snapshot = scheduler.snapshot()
        ledger.close()
        reports.put({
            'ok': True, 'index': payload['index'], 'phase': payload['phase'],
            'threads': payload['threads'], 'row_start': payload['row_start'],
            'row_count': payload['row_count'], 'persisted_this_phase': persisted,
            'stop_claimed': stop_claimed,
            'checkpoint': checkpoint, 'scheduler': snapshot,
            'scheduler_peaks': scheduler_peaks,
            'result_queue_peak': queue_peak,
            'worker_threads_started': workers_started,
            'worker_threads_peak_alive': peak_active_workers,
            'synthetic_delay_ms': synthetic_delay_seconds * 1000.0,
            'source_read_bytes': source.last_read_bytes,
            'source_seek_offset': source.last_seek_offset,
            'source_end_offset': source.last_end_offset,
            'peak_rss_bytes': _rss_bytes(),
            'network_probe_count': len(network_latencies),
            'network_probe_p50_ms': (
                statistics.median(network_latencies) if network_latencies else 0),
            'network_probe_p95_ms': _percentile(network_latencies, 0.95),
            'network_probe_max_ms': max(network_latencies, default=0),
            'wall_seconds': time.monotonic() - started,
        })
    except BaseException as exc:  # noqa: BLE001 - child must report all faults
        reports.put({
            'ok': False, 'index': payload.get('index'),
            'phase': payload.get('phase'), 'error': repr(exc),
            'traceback': traceback.format_exc(),
        })


def _run_phase(jobs: list[dict], common: dict, phase: str,
               stop_records: int = 0) -> dict:
    context = mp.get_context('spawn')
    reports = context.Queue()
    processes = []
    for job in jobs:
        payload = dict(common, index=job['index'], phase=phase,
                       row_start=job['offset'], row_count=job['limit'],
                       threads=job['threads'],
                       ledger_path=job['ledger_path'],
                       ready_max=job['ready_max'],
                       scheduler_records=job['scheduler_records'],
                       scheduler_bytes=job['scheduler_bytes'],
                       result_queue=job['result_queue'])
        if phase != 'stop':
            payload['network_probes'] = 0
        if stop_records:
            payload['stop_after'] = max(
                1, min(int(stop_records), max(1, job['limit'] // 4)))
        process = context.Process(target=_execute_range,
                                  args=(payload, reports),
                                  name=f'task7-{phase}-p{job["index"]}')
        process.start(); processes.append(process)
    monitor = _PeakMonitor(processes); monitor.start()
    rows = []
    deadline = time.monotonic() + float(common['phase_timeout'])
    while len(rows) < len(processes):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            for process in processes:
                if process.is_alive():
                    process.terminate()
            raise TimeoutError(f'{phase} exceeded phase timeout')
        try:
            rows.append(reports.get(timeout=min(1.0, remaining)))
        except queue.Empty:
            if all(not process.is_alive() for process in processes):
                break
    for process in processes:
        process.join(10)
        if process.is_alive():
            process.terminate(); process.join(5)
    monitor.stop()
    if monitor.samples == 0:
        raise RuntimeError('process-group RSS could not be sampled')
    exitcodes = [process.exitcode for process in processes]
    if len(rows) != len(processes) or any(code != 0 for code in exitcodes):
        raise RuntimeError(
            f'{phase} child failure: reports={len(rows)}/{len(processes)} '
            f'exitcodes={exitcodes} details={rows}')
    failures = [row for row in rows if not row.get('ok')]
    if failures:
        raise RuntimeError(f'{phase} worker failure: {failures}')
    rows.sort(key=lambda item: item['index'])
    return {
        'phase': phase, 'workers': rows, 'exitcodes': exitcodes,
        'process_group_peak_rss_bytes': monitor.peak_bytes,
        'rss_samples': monitor.samples,
        'persisted_this_phase': sum(
            item['persisted_this_phase'] for item in rows),
        'source_read_bytes': sum(item['source_read_bytes'] for item in rows),
        'result_queue_peak_sum': sum(
            item['result_queue_peak'] for item in rows),
        'worker_threads_started_sum': sum(
            item['worker_threads_started'] for item in rows),
        'worker_threads_peak_alive_sum': sum(
            item['worker_threads_peak_alive'] for item in rows),
        'scheduler_peak_ready_sum': sum(
            item['scheduler_peaks']['ready'] for item in rows),
        'scheduler_peak_admitted_sum': sum(
            item['scheduler_peaks']['admitted'] for item in rows),
        'scheduler_peak_bytes_sum': sum(
            item['scheduler_peaks']['admitted_bytes'] for item in rows),
        'network_probe_count': sum(
            item['network_probe_count'] for item in rows),
        'network_probe_p95_ms': max(
            (item['network_probe_p95_ms'] for item in rows), default=0),
        'network_probe_max_ms': max(
            (item['network_probe_max_ms'] for item in rows), default=0),
        'wall_seconds': max((item['wall_seconds'] for item in rows), default=0),
    }


def _verify_ledgers(jobs: list[dict], expected_total: int,
                    expected_start: int = 0) -> dict:
    started = time.monotonic()
    seen = 0
    page_latencies = []
    statuses = {}
    for job in jobs:
        ledger = LocalResultLedger.open_existing(job['ledger_path'])
        checkpoint = ledger.checkpoint()
        if not checkpoint['complete']:
            raise AssertionError(f'incomplete ledger: {job["ledger_path"]}')
        expected = int(job['offset'])
        for row_id in ledger.iter_committed_ids():
            if row_id != expected:
                raise AssertionError(
                    f'non-exact coverage in p{job["index"]}: '
                    f'expected {expected}, got {row_id}')
            expected += 1; seen += 1
        if expected != job['offset'] + job['limit']:
            raise AssertionError('ledger range ended early')
        for key, value in ledger.status_counts().items():
            statuses[key] = statuses.get(key, 0) + value
        for skip in (0, max(0, job['limit'] // 2),
                     max(0, job['limit'] - 60)):
            before = time.perf_counter()
            page = ledger.page('all', '', 60, skip)
            page_latencies.append((time.perf_counter() - before) * 1000)
            if page['total'] != job['limit']:
                raise AssertionError('page total differs from ledger range')
        ledger.close()
    if seen != expected_total:
        raise AssertionError(f'exact coverage mismatch: {seen} != {expected_total}')
    ordered = sorted(jobs, key=lambda item: item['offset'])
    cursor = int(expected_start)
    for job in ordered:
        if job['offset'] != cursor:
            raise AssertionError('planned ranges have a gap or overlap')
        cursor += job['limit']
    if cursor != expected_start + expected_total:
        raise AssertionError('planned range union differs from source')
    return {
        'exact_rows': seen, 'statuses': statuses,
        'page_calls': len(page_latencies),
        'page_p95_ms': _percentile(page_latencies, 0.95),
        'page_max_ms': max(page_latencies, default=0),
        'wall_seconds': time.monotonic() - started,
    }


def _stream_export(jobs: list[dict], output: Path) -> dict:
    started = time.monotonic()
    digest = hashlib.sha256(); rows = 0; written = 0
    with output.open('wb', buffering=8 * MIB) as handle:
        for job in jobs:
            ledger = LocalResultLedger.open_existing(job['ledger_path'])
            for row in ledger.iter_rows('all'):
                line = (f'{row["email"]}----{row["password"]}\n'
                        .encode('utf-8'))
                handle.write(line); digest.update(line)
                rows += 1; written += len(line)
            ledger.close()
        handle.flush(); os.fsync(handle.fileno())
    return {
        'path': str(output), 'rows': rows, 'bytes': written,
        'sha256': digest.hexdigest(),
        'wall_seconds': time.monotonic() - started,
    }


def _percentile(values, fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    index = max(0, min(len(ordered) - 1,
                       math.ceil(len(ordered) * fraction) - 1))
    return ordered[index]


def run_acceptance(args) -> dict:
    started = time.monotonic()
    frozen_budget = _load_frozen_budget(args.budget_file)
    configured = {
        'memory_budget_bytes': args.rss_budget_mib * MIB,
        'stop_deadline_seconds': args.stop_deadline_seconds,
        'ui_p95_limit_ms': args.ui_p95_limit_ms,
        'ready_queue_max_records': args.ready_max,
        'pipeline_max_records': args.scheduler_records,
        'pipeline_max_bytes': args.scheduler_mib * MIB,
    }
    for key, value in configured.items():
        if value > frozen_budget[key]:
            raise RuntimeError(
                f'configured {key}={value} exceeds frozen Task 0 budget '
                f'{frozen_budget[key]}')
    work = Path(args.work_dir).expanduser().resolve()
    work.mkdir(parents=True, exist_ok=True)
    report_path = work / 'task7-report.json'
    stages = {}

    if args.source:
        source = Path(args.source).expanduser().resolve()
        if not source.is_file():
            raise FileNotFoundError(source)
        generation = {
            'path': str(source), 'actual_bytes': source.stat().st_size,
            'records': None, 'provided': True,
        }
    else:
        source = work / 'task7-source.txt'
        generation = generate_source(
            source, int(args.size_gib * GIB), args.line_bytes)
    stages['generation'] = generation

    uploaded, upload = upload_with_resume(source, work / 'uploads')
    stages['upload'] = upload
    preparation = PreparationService(
        work / 'indexes', checkpoint_every=args.checkpoint_every,
        checkpoint_bytes=args.checkpoint_bytes)
    prep_started = time.monotonic()
    prepared = preparation.prepare(uploaded)
    reused = preparation.prepare(uploaded)
    if reused.index_path != prepared.index_path or preparation.scan_count != 1:
        raise AssertionError('prepared generation was scanned more than once')
    stages['preparation'] = {
        'index_path': prepared.index_path,
        'source_sha256': prepared.metadata['source_sha256'],
        'source_bytes': prepared.metadata['source_size'],
        'total_valid': prepared.total,
        'physical_lines': prepared.metadata['physical_lines'],
        'format_errors': prepared.metadata['format_errors'],
        'scan_count': preparation.scan_count,
        'reuse_without_scan': True,
        'wall_seconds': time.monotonic() - prep_started,
    }
    if generation.get('records') is not None and prepared.total != generation['records']:
        raise AssertionError('prepared row count differs from generated truth')

    spec = TaskSpec.from_stream_local(
        str(uploaded), processes=args.processes,
        total_concurrency=args.total_concurrency,
        limit=args.limit, offset=args.offset)
    plan = TaskRunner(spec).plan_worker_ranges(prepared.total)
    expected_execution_total = min(
        max(0, prepared.total - args.offset),
        args.limit or max(0, prepared.total - args.offset))
    if plan.effective_total != expected_execution_total:
        raise AssertionError('planned execution total differs from requested scope')
    if plan.total_threads != min(expected_execution_total,
                                 args.total_concurrency):
        raise AssertionError('total concurrency budget was not preserved')
    ledgers = work / 'ledgers'; ledgers.mkdir(exist_ok=True)
    jobs = []
    for item in plan.ranges:
        index = item.index
        jobs.append({
            'index': index, 'offset': item.row_start,
            'limit': item.row_count, 'threads': item.threads,
            'ledger_path': str(ledgers / f'p{index}.sqlite3'),
            # Task 0 freezes process-group budgets. Partition them instead of
            # silently multiplying each limit by the process count.
            'ready_max': max(1, _partition(
                args.ready_max, index, plan.process_count)),
            'scheduler_records': max(1, _partition(
                args.scheduler_records, index, plan.process_count)),
            'scheduler_bytes': max(1024, _partition(
                args.scheduler_mib * MIB, index, plan.process_count)),
            'result_queue': max(1, _partition(
                args.result_queue, index, plan.process_count)),
        })
    stages['plan'] = {
        'processes': plan.process_count, 'total_threads': plan.total_threads,
        'ranges': jobs,
    }
    common = {
        'source_path': str(uploaded), 'index_path': prepared.index_path,
        'source_identity': prepared.metadata['source_sha256'],
        'commit_batch': args.commit_batch,
        'phase_timeout': args.phase_timeout,
        'network_probes': args.network_probes_per_process,
        'synthetic_delay_seconds': args.synthetic_delay_ms / 1000.0,
    }
    loopback = _LoopbackFixture(); loopback.start()
    common['loopback_url'] = loopback.url
    try:
        stopped = _run_phase(jobs, common, 'stop', args.stop_records)
    finally:
        loopback.close()
    expected_probes = plan.process_count * args.network_probes_per_process
    if stopped['network_probe_count'] != expected_probes:
        raise AssertionError(
            f'network probe count mismatch: '
            f'{stopped["network_probe_count"]} != {expected_probes}')
    if loopback.requests != expected_probes:
        raise AssertionError(
            f'loopback receive count mismatch: {loopback.requests} != {expected_probes}')
    stages['loopback'] = {
        'kind': 'controlled_localhost_http',
        'third_party': False, 'requests_received': loopback.requests,
        'requests_completed': stopped['network_probe_count'],
        'requests_per_second': (
            stopped['network_probe_count'] / max(stopped['wall_seconds'], 1e-9)),
        'p95_ms': stopped['network_probe_p95_ms'],
        'max_ms': stopped['network_probe_max_ms'],
    }
    if (stages['loopback']['requests_per_second']
            > frozen_budget['rate_limit_requests_per_second']):
        raise AssertionError('loopback rate exceeded frozen Task 0 limit')
    committed_after_stop = sum(
        item['checkpoint']['committed'] for item in stopped['workers'])
    if not 0 < committed_after_stop < expected_execution_total:
        raise AssertionError('STOP phase did not leave resumable work')
    if stopped['wall_seconds'] > args.stop_deadline_seconds:
        raise AssertionError(
            f'STOP deadline exceeded: {stopped["wall_seconds"]:.3f}s > '
            f'{args.stop_deadline_seconds:.3f}s')
    stages['stop'] = stopped
    resumed = _run_phase(jobs, common, 'resume')
    stages['resume'] = resumed
    for phase in (stopped, resumed):
        if phase['worker_threads_started_sum'] != plan.total_threads:
            raise AssertionError(
                f'{phase["phase"]} did not start every configured worker: '
                f'{phase["worker_threads_started_sum"]} != '
                f'{plan.total_threads}')
        observed_limits = {
            'ready records': (
                phase['scheduler_peak_ready_sum'], args.ready_max),
            'admitted records': (
                phase['scheduler_peak_admitted_sum'], args.scheduler_records),
            'admitted bytes': (
                phase['scheduler_peak_bytes_sum'], args.scheduler_mib * MIB),
            'result records': (
                phase['result_queue_peak_sum'], args.result_queue),
        }
        for label, (observed, limit) in observed_limits.items():
            if observed > limit:
                raise AssertionError(
                    f'{phase["phase"]} {label} budget exceeded: '
                    f'{observed} > {limit}')
    verification = _verify_ledgers(
        jobs, expected_execution_total, expected_start=args.offset)
    stages['verification'] = verification
    export = _stream_export(jobs, work / 'export-all.txt')
    if export['rows'] != expected_execution_total:
        raise AssertionError('stream export row count mismatch')
    stages['export'] = export

    peak_rss = max(stopped['process_group_peak_rss_bytes'],
                   resumed['process_group_peak_rss_bytes'])
    if peak_rss > args.rss_budget_mib * MIB:
        raise AssertionError(
            f'RSS budget exceeded: {peak_rss} > {args.rss_budget_mib * MIB}')
    read_bytes = stopped['source_read_bytes'] + resumed['source_read_bytes']
    read_amplification = read_bytes / max(1, prepared.metadata['source_size'])
    if read_amplification > args.max_read_amplification:
        raise AssertionError(
            f'execution read amplification exceeded: {read_amplification:.3f}')
    result = {
        'accepted': True,
        'profile': {
            'platform': sys.platform, 'python': sys.version,
            'processes': args.processes,
            'total_concurrency': args.total_concurrency,
            'offset': args.offset, 'limit': args.limit,
            'full_source_execution': (
                args.offset == 0 and expected_execution_total == prepared.total),
            'third_party_network': False,
            'physical_source_required': not bool(args.source),
        },
        'budgets': {
            'budget_file': str(Path(args.budget_file).resolve()),
            'rss_budget_bytes': args.rss_budget_mib * MIB,
            'peak_process_group_rss_bytes': peak_rss,
            'outbox_budget_bytes': frozen_budget['outbox_budget_bytes'],
            'observed_managed_outbox_bytes': 0,
            'stop_deadline_seconds': args.stop_deadline_seconds,
            'observed_stop_seconds': stopped['wall_seconds'],
            'ui_p95_limit_ms': args.ui_p95_limit_ms,
            'ready_max_process_group': sum(
                item['ready_max'] for item in jobs),
            'scheduler_records_process_group': sum(
                item['scheduler_records'] for item in jobs),
            'scheduler_bytes_process_group': sum(
                item['scheduler_bytes'] for item in jobs),
            'result_queue_process_group': sum(
                item['result_queue'] for item in jobs),
            'max_read_amplification': args.max_read_amplification,
            'observed_read_amplification': read_amplification,
        },
        'stages': stages,
        'wall_seconds': time.monotonic() - started,
        'report_path': str(report_path),
    }
    _write_json(report_path, result)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work-dir', required=True)
    parser.add_argument('--budget-file', default=str(DEFAULT_BUDGET_PATH))
    parser.add_argument('--source', default='',
                        help='existing UTF-8 fixture; generation is skipped')
    parser.add_argument('--size-gib', type=float, default=10.0)
    parser.add_argument('--line-bytes', type=int, default=4096)
    parser.add_argument('--processes', type=int, default=12)
    parser.add_argument('--total-concurrency', type=int, default=2000)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--limit', type=int, default=0,
                        help='0 executes every prepared record')
    parser.add_argument('--stop-records', type=int, default=2000,
                        help='durable rows per process before graceful STOP')
    parser.add_argument('--checkpoint-every', type=int, default=10000)
    parser.add_argument('--checkpoint-bytes', type=int, default=4 * MIB)
    parser.add_argument('--ready-max', type=int, default=8192,
                        help='process-group ready-record budget')
    parser.add_argument('--scheduler-records', type=int, default=16384,
                        help='process-group admitted-record budget')
    parser.add_argument('--scheduler-mib', type=int, default=64)
    parser.add_argument('--result-queue', type=int, default=8192,
                        help='process-group result queue budget')
    parser.add_argument('--commit-batch', type=int, default=256)
    parser.add_argument('--network-probes-per-process', type=int, default=4)
    parser.add_argument(
        '--synthetic-delay-ms', type=float, default=0.0,
        help='acceptance-only per-record delay; never calls a third party')
    parser.add_argument('--rss-budget-mib', type=int, default=1024)
    parser.add_argument('--stop-deadline-seconds', type=float, default=10.0)
    parser.add_argument('--ui-p95-limit-ms', type=float, default=500.0)
    parser.add_argument('--max-read-amplification', type=float, default=1.35)
    parser.add_argument('--phase-timeout', type=float, default=7200)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        result = run_acceptance(args)
    except BaseException as exc:  # noqa: BLE001 - CLI must persist failure
        failure = {
            'accepted': False, 'error': repr(exc),
            'traceback': traceback.format_exc(),
        }
        path = Path(args.work_dir).expanduser().resolve() / 'task7-report.json'
        _write_json(path, failure)
        print(json.dumps(failure, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps({
        'accepted': True,
        'report_path': result['report_path'],
        'rows': result['stages']['verification']['exact_rows'],
        'peak_rss_bytes': result['budgets']['peak_process_group_rss_bytes'],
        'read_amplification': result['budgets']['observed_read_amplification'],
        'wall_seconds': result['wall_seconds'],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
