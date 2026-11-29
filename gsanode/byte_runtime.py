"""T4-T6 byte-sharded local execution runtime.

The runtime deliberately accepts a business callback.  The source/credit/
ledger path is production code; Apple/network policy remains owned by the
existing worker and can be adapted without weakening byte-offset recovery.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import queue
import shutil
import threading
import time
from typing import Callable

from .byte_range_source import (ByteRangeAccountSource, ByteShard,
                                ByteShardPlan, LineKind, PhysicalLine,
                                SourceIdentity)
from .local_ledger import ByteResultLedger
from .stream_credit import CreditCancelled, OwnedByteQueue, RetirementWindow


class CapacityPaused(RuntimeError):
    """The task stopped admitting work before its disk safety reserve."""


@dataclass(frozen=True)
class ByteRuntimeConfig:
    max_line_bytes: int = 64 * 1024
    retirement_records: int = 20_000
    retirement_bytes: int = 16 * 1024 * 1024
    result_records: int = 2_048
    result_bytes: int = 32 * 1024 * 1024
    batch_rows: int = 1_000
    batch_bytes: int = 1024 * 1024
    reserve_bytes: int = 256 * 1024 * 1024
    task_disk_quota: int = 0
    durability: str = 'process'

    def __post_init__(self):
        positive = ('max_line_bytes', 'retirement_records', 'retirement_bytes',
                    'result_records', 'result_bytes', 'batch_rows', 'batch_bytes')
        if any(int(getattr(self, key)) < 1 for key in positive):
            raise ValueError('runtime budgets must be positive')
        if self.reserve_bytes < 0 or self.task_disk_quota < 0:
            raise ValueError('capacity budgets cannot be negative')
        if self.durability not in ('process', 'power_loss'):
            raise ValueError('unsupported durability')


def _line_charge(line: PhysicalLine) -> int:
    return max(256, min(256 * 1024,
                        line.content_bytes + len(line.account.encode('utf-8'))
                        + len(line.password.encode('utf-8')) + 384))


def _result_charge(config: ByteRuntimeConfig) -> int:
    # ByteResultLedger enforces 128 KiB per encoded result.  Reserve additional
    # Python/container scratch so dequeue cannot silently release ownership.
    return min(config.result_bytes, ByteResultLedger.MAX_RESULT_BYTES + 4096)


def _row_for(line: PhysicalLine, result=None):
    row = dict(line_start_offset=line.line_start_offset,
               next_line_start=line.next_line_start, kind=line.kind,
               content_bytes=line.content_bytes, preview=line.preview,
               detail=line.detail)
    if line.kind is LineKind.VALID:
        row['result'] = result or {'email': line.account,
                                   'status': 'replayed_existing'}
    return row


class ByteShardRuntime:
    """Execute one fixed logical shard with a single durable writer."""

    def __init__(self, plan: ByteShardPlan, shard: ByteShard, root,
                 handler: Callable[[str, str, PhysicalLine], dict], *,
                 route='full', limit=0, config=None, stop=None):
        self.plan, self.shard = plan, shard
        self.root = Path(root)
        self.handler = handler
        self.route, self.limit = str(route), int(limit)
        self.config = config or ByteRuntimeConfig()
        self.stop = stop or threading.Event()
        if self.route not in ('full', 'prefix'):
            raise ValueError('unsupported route')
        if self.route == 'full' and self.limit != 0:
            raise ValueError('full route has no limit')
        if self.route == 'prefix' and (self.limit < 1 or shard.shard_id != 0 or shard.range_start != 0):
            raise ValueError('prefix route needs one source-order shard and a positive limit')
        self.root.mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.root / f'shard-{shard.shard_id}.sqlite3'
        self.jsonl_path = self.root / f'shard-{shard.shard_id}.jsonl'
        self.checkpoint_path = self.root / f'shard-{shard.shard_id}.checkpoint.json'
        self._phase = 'recovering' if self.ledger_path.exists() else 'running'
        self._runtime = dict(reader_buffered=0, input_queued=0, inflight=0,
                             result_pending_commit=0, actual_io_bytes=0)
        self._runtime_lock = threading.Lock()

    def _manifest(self, aligned_start):
        return dict(task_id=self.root.name,
                    source_generation_id=self.plan.source.generation_id,
                    fixed_plan_id=self.plan.fixed_plan_id,
                    logical_shard_id=self.shard.shard_id,
                    range_start=self.shard.range_start,
                    range_end=self.shard.range_end,
                    aligned_start=int(aligned_start), route=self.route,
                    limit=self.limit, durability=self.config.durability,
                    parser_version=self.plan.parser_version,
                    boundary_rule_version=self.plan.boundary_rule_version,
                    max_line_bytes=self.config.max_line_bytes,
                    result_schema=1)

    def _initial_aligned_start(self):
        probe = ByteRangeAccountSource(
            self.plan.source.path, self.shard.range_start, self.shard.range_end,
            max_line_bytes=self.config.max_line_bytes,
            expected_identity=self.plan.source)
        iterator = probe.iter_lines()
        try:
            first = next(iterator)
        except StopIteration:
            return probe.aligned_start
        finally:
            iterator.close()
        return first.line_start_offset

    def _check_capacity(self):
        usage = shutil.disk_usage(self.root)
        used = sum(p.stat().st_size for p in self.root.glob('shard-*') if p.is_file())
        if usage.free < self.config.reserve_bytes:
            raise CapacityPaused('free space is below reserve_bytes')
        if self.config.task_disk_quota and used >= self.config.task_disk_quota:
            raise CapacityPaused('task disk quota reached')

    def snapshot(self, ledger=None, window=None, drain=None):
        persistent = ledger.checkpoint() if ledger is not None else {}
        with self._runtime_lock:
            active = dict(self._runtime)
        return dict(phase=self._phase, shard_id=self.shard.shard_id,
                    source_size=self.plan.source.size,
                    range_start=self.shard.range_start,
                    range_end=self.shard.range_end,
                    runtime=active, persistent=persistent,
                    retirement=window.snapshot() if window else {},
                    result_queue=drain.snapshot() if drain else {})

    def run(self):
        self.plan.source.verify()
        aligned = self._initial_aligned_start()
        manifest = self._manifest(aligned)
        ledger = ByteResultLedger(self.ledger_path, jsonl_path=self.jsonl_path,
                                  manifest=manifest)
        checkpoint = ledger.checkpoint()
        if checkpoint['shard_done']:
            self._phase = 'completed'
            answer = self.snapshot(ledger=ledger)
            ledger.close()
            return answer
        try:
            self._check_capacity()
        except CapacityPaused:
            self._phase = 'paused_capacity'
            ledger.close()
            raise
        safe = checkpoint['next_safe_offset']
        window = RetirementWindow(
            safe, max_records=self.config.retirement_records,
            max_bytes=self.config.retirement_bytes)
        drain = OwnedByteQueue(max_records=self.config.result_records,
                               max_bytes=self.config.result_bytes)
        work = queue.Queue(maxsize=max(1, self.shard.threads * 2))
        reader_done = threading.Event()
        workers_done = threading.Event()
        errors = queue.Queue()
        read_end = {'reason': None, 'offset': safe, 'selection': False}
        result_charge = _result_charge(self.config)

        def worker():
            while True:
                item = work.get()
                if item is None:
                    work.task_done(); return
                token, line = item
                with self._runtime_lock:
                    self._runtime['input_queued'] -= 1
                    self._runtime['inflight'] += 1
                try:
                    result = self.handler(line.account, line.password, line)
                    if not isinstance(result, dict):
                        raise TypeError('business handler must return a dict')
                    result = dict(result)
                    result.setdefault('email', line.account)
                    result.setdefault('status', 'unknown')
                    drain.publish(token, _row_for(line, result))
                    with self._runtime_lock:
                        self._runtime['result_pending_commit'] += 1
                except BaseException as exc:  # business failure is a terminal fact
                    result = {'email': line.account, 'status': 'runtime_error',
                              'error': type(exc).__name__, 'detail': str(exc)}
                    drain.publish(token, _row_for(line, result))
                    with self._runtime_lock:
                        self._runtime['result_pending_commit'] += 1
                finally:
                    with self._runtime_lock:
                        self._runtime['inflight'] -= 1
                    work.task_done()

        workers = [threading.Thread(target=worker, name=f'byte-worker-{i}', daemon=True)
                   for i in range(self.shard.threads)]
        for thread in workers:
            thread.start()

        def reader():
            try:
                source = ByteRangeAccountSource(
                    self.plan.source.path, safe, self.shard.range_end,
                    max_line_bytes=self.config.max_line_bytes,
                    expected_identity=self.plan.source)
                selected = int(checkpoint['retired_prefix_valid'])
                for line in source.iter_lines():
                    if self.stop.is_set():
                        break
                    charge = _line_charge(line)
                    window.admit(line.line_start_offset, line.next_line_start,
                                 charge, stop=self.stop)
                    token = drain.reserve(result_charge, stop=self.stop)
                    with self._runtime_lock:
                        self._runtime['reader_buffered'] += 1
                    if line.kind is LineKind.VALID:
                        selected += 1
                    if ledger.has_terminal(line.line_start_offset):
                        drain.publish(token, _row_for(line))
                        with self._runtime_lock:
                            self._runtime['result_pending_commit'] += 1
                    elif line.kind is LineKind.VALID:
                        with self._runtime_lock:
                            self._runtime['input_queued'] += 1
                        work.put((token, line))
                    else:
                        drain.publish(token, _row_for(line))
                        with self._runtime_lock:
                            self._runtime['result_pending_commit'] += 1
                    with self._runtime_lock:
                        self._runtime['reader_buffered'] -= 1
                    read_end['offset'] = line.next_line_start
                    if self.route == 'prefix' and selected >= self.limit:
                        read_end.update(reason='limit_reached', selection=True)
                        break
                else:
                    read_end['reason'] = source.stop_reason or 'file_eof'
                    read_end['offset'] = max(read_end['offset'], source.aligned_start)
                with self._runtime_lock:
                    self._runtime['actual_io_bytes'] = source.actual_io_bytes
            except CreditCancelled:
                pass
            except BaseException as exc:
                errors.put(exc); self.stop.set()
            finally:
                reader_done.set()
                for _ in workers:
                    work.put(None)

        reader_thread = threading.Thread(target=reader, name='byte-reader', daemon=True)
        reader_thread.start()
        try:
            while True:
                batch = []
                try:
                    batch.append(drain.get(timeout=0.05))
                    charged = 0
                    while len(batch) < self.config.batch_rows:
                        token, row = batch[-1]
                        charged += len(json.dumps(row, ensure_ascii=False).encode('utf-8'))
                        if charged >= self.config.batch_bytes:
                            break
                        try:
                            batch.append(drain.get(timeout=0))
                        except queue.Empty:
                            break
                except queue.Empty:
                    pass
                if batch:
                    self._check_capacity()
                    state = ledger.commit_batch([row for _, row in batch])
                    window.retire(state['next_safe_offset'])
                    for token, _ in batch:
                        drain.ack(token)
                    with self._runtime_lock:
                        self._runtime['result_pending_commit'] -= len(batch)
                if not errors.empty():
                    raise errors.get()
                if (reader_done.is_set() and work.unfinished_tasks == 0 and
                        drain.snapshot()['owned'] == 0):
                    break
            reader_thread.join()
            for thread in workers:
                thread.join()
            if self.stop.is_set() and read_end['reason'] is None:
                self._phase = 'cancelled'
            else:
                event = dict(reader_exhausted=True,
                             stop_reason=read_end['reason'] or 'range_end',
                             actual_next_line_offset=read_end['offset'])
                if self.route == 'prefix':
                    event.update(selection_complete=True,
                                 selection_end_offset=read_end['offset'])
                state = ledger.commit_batch(event=event)
                window.retire(state['next_safe_offset'])
                self._phase = 'completed' if state['shard_done'] else 'running'
                ledger.write_checkpoint(self.checkpoint_path)
            return self.snapshot(ledger=ledger, window=window, drain=drain)
        except CapacityPaused:
            self.stop.set(); self._phase = 'paused_capacity'; raise
        finally:
            self.stop.set()
            reader_thread.join(timeout=2)
            for thread in workers:
                thread.join(timeout=2)
            ledger.close()


def prefix_plan(path, total_concurrency):
    source = SourceIdentity.capture(path)
    shard = ByteShard(0, 0, source.size, int(total_concurrency)) if source.size else ByteShard(0, 0, 0, 1)
    return ByteShardPlan(source, max(1, int(total_concurrency)), (shard,))
