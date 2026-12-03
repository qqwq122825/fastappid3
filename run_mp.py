#!/usr/bin/env python3
"""多进程调度：切分账号并共享持久设备池，起 N 个线程进程，汇总 live.json。

每个子进程使用简单线程处理网络请求和 SRP/PBKDF2 计算。

    python3 run_mp.py --processes 4 --threads 500 --limit 0
    python3 run_mp.py --processes 4 --threads 500 --limit 20000 --per-ip 6

子进程各写自己的 data/live-p{i}.json，主进程每秒合并成 data/live.json，页面照旧读它。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
if os.path.isdir(os.path.join(HERE, 'fastcheck')):
    sys.path.insert(0, HERE)
from simple import (histogram_median, histogram_value_at, proxy_api_default,
                    write_startup_live)     # noqa: E402  凭据统一从 secrets/env 读
from fastcheck.devices import registered_device_slots  # noqa: E402
from gsanode import (PreparationService, TaskRunner, TaskSpec,
                     line_start_offset, plan_byte_shards, prefix_plan)  # noqa: E402
from platform_runtime import (atomic_json_replace, utf8_child_environment,
                              venv_python)  # noqa: E402
from successful_accounts import (SuccessfulAccountRegistry,
                                 compact_successful_accounts)  # noqa: E402
PYTHON = venv_python(HERE)
DATA = os.path.join(HERE, 'data')
LIVE = os.path.join(DATA, 'live.json')
DIAGNOSTIC_FLAG = os.path.join(DATA, 'diagnostic.enabled')
DIAGNOSTIC_RESULT = os.path.join(DATA, 'diagnostic-result.json')
WORKER = os.path.join(HERE, 'simple.py')
_LIVE_PUBLISH_WARNING_AT = 0.0


def publish_live(payload, *, final=False):
    """Publish controller state without killing work on a transient WinError 5."""
    global _LIVE_PUBLISH_WARNING_AT
    try:
        atomic_json_replace(LIVE, payload,
                            replace_attempts=100 if final else 40)
        return True
    except PermissionError as exc:
        now = time.monotonic()
        if final or now - _LIVE_PUBLISH_WARNING_AT >= 30:
            print(f'警告：实时状态文件暂时被占用，本次状态发布已跳过：{exc}',
                  flush=True)
            _LIVE_PUBLISH_WARNING_AT = now
        return False


def count_accounts(path, source_index=''):
    if source_index:
        return PreparationService.load_index(source_index, path).total
    n = 0
    with open(path, encoding='utf-8', errors='replace') as handle:
        for line in handle:
            if line.strip() and '----' in line:
                n += 1
    return n


def build_jobs(args, total):
    # Task 1 routes range planning through the shared TaskRunner while keeping
    # every legacy CLI semantic unchanged.  Task 2 replaces only the source.
    processes = int(args.processes or 0)
    threads = int(args.threads or 0)
    limit = int(args.limit or 0)
    offset = int(args.offset or 0)
    total_concurrency = int(getattr(args, 'total_concurrency', 0) or 0)
    if processes < 1 or threads < 1:
        raise ValueError('processes and threads must be >= 1')
    if limit < 0 or offset < 0 or total_concurrency < 0:
        raise ValueError('limit, offset and total_concurrency must be >= 0')
    common = {
        'processes': processes, 'limit': limit, 'offset': offset,
    }
    if total_concurrency:
        spec = TaskSpec.from_stream_local(
            getattr(args, 'accounts', None) or '<stream-accounts>',
            total_concurrency=total_concurrency, **common)
    else:
        spec = TaskSpec.from_legacy_local(
            getattr(args, 'accounts', None) or '<legacy-accounts>',
            per_process_threads=threads, **common)
    plan = TaskRunner(spec).plan_worker_ranges(total)
    jobs = []
    slot_cursor = int(args.slot_base)
    for item in plan.ranges:
        index = item.index
        result_prefix = str(getattr(args, 'result_prefix', '') or '').strip()
        result_path = (f'{result_prefix}-p{index}.jsonl' if result_prefix else
                       os.path.join(DATA, f'mp-p{index}.jsonl'))
        jobs.append({
            'index': index,
            'offset': item.row_start,
            'limit': item.row_count,
            'threads': item.threads,
            'slot_base': slot_cursor,
            'out': result_path,
            'live': os.path.join(DATA, f'live-p{index}.json'),
        })
        slot_cursor += item.threads
    return jobs


def build_byte_jobs(args, plan, plan_path):
    """Map one immutable byte plan to process jobs without a source scan."""
    jobs = []
    slot_cursor = int(args.slot_base)
    result_prefix = str(getattr(args, 'result_prefix', '') or '').strip()
    for shard in plan.shards:
        result_path = (f'{result_prefix}-p{shard.shard_id}.jsonl'
                       if result_prefix else
                       os.path.join(DATA, f'mp-p{shard.shard_id}.jsonl'))
        jobs.append({
            'index': shard.shard_id,
            'offset': 0,
            'limit': int(args.limit or 0),
            'threads': shard.threads,
            'slot_base': slot_cursor,
            'out': result_path,
            'live': os.path.join(DATA, f'live-p{shard.shard_id}.json'),
            'byte_plan': plan_path,
            'byte_shard': shard.shard_id,
        })
        slot_cursor += shard.threads
    return jobs


def assign_device_slots(jobs, persisted_slots, slot_base=0):
    """Evenly assign persisted devices and disjoint new-slot sequences."""
    slots = sorted({int(slot) for slot in persisted_slots if int(slot) > 0})
    owner_count = max(1, len(jobs))
    first_new_slot = max(slots or [int(slot_base or 0)]) + 1
    for owner, job in enumerate(jobs):
        job['device_slots'] = slots[owner::owner_count]
        job['new_slot_start'] = first_new_slot + owner
        job['new_slot_step'] = owner_count
    return jobs


def spawn(args, jobs, *, append_logs=False):
    procs = []
    for job in jobs:
        cmd = [PYTHON, '-X', 'faulthandler', WORKER,
               '--accounts', args.accounts,
               '--threads', str(job['threads']),
               '--offset', str(job['offset']),
               '--limit', str(job['limit']),
               '--slot-base', str(job['slot_base']),
               '--device-root', args.device_root,
               '--device-slots', (','.join(map(str, job['device_slots'])) or '-'),
               '--new-slot-start', str(job['new_slot_start']),
               '--new-slot-step', str(job['new_slot_step']),
               '--per-ip', str(args.per_ip),
               '--otp-reuse', str(args.otp_reuse),
               '--retry', str(args.retry),
               '--ip-ttl', str(args.ip_ttl),
               '--out', job['out'],
               '--live', job['live'],
               '--timeout', str(args.timeout),
               '--register-timeout', str(args.register_timeout),
               '--web-timeout', str(args.web_timeout),
               '--device-max-uses', str(args.device_max_uses),
               '--api', args.api]
        if args.success_registry:
            cmd += ['--success-registry', args.success_registry]
        if args.pause_file:
            cmd += ['--pause-file', args.pause_file]
        if job.get('byte_plan'):
            cmd += ['--byte-plan', job['byte_plan'],
                    '--byte-shard', str(job['byte_shard']),
                    '--byte-task-id', str(args.byte_task_id or
                                          os.path.basename(args.result_prefix or 'byte-task')),
                    '--max-line-bytes', str(args.max_line_bytes)]
        else:
            cmd += ['--source-index', str(args.source_index or '')]
        if args.anisette_proxy:
            cmd.append('--anisette-proxy')
        cmd += ['--anisette-timeout', str(args.anisette_timeout)]
        if args.no_register:
            cmd.append('--no-register')
        if args.verify_web:
            cmd.append('--verify-web')
        if args.anisette_workers:
            cmd += ['--anisette-workers', str(args.anisette_workers)]
        log_path = os.path.join(DATA, f'mp-p{job["index"]}.log')
        log = open(log_path, 'a' if append_logs else 'w', encoding='utf-8')
        try:
            if append_logs:
                log.write('\n===== 子进程自动恢复启动 '
                          f'{time.strftime("%Y-%m-%d %H:%M:%S")} =====\n')
                log.flush()
            child_env = utf8_child_environment()
            # Preserve a Python stack when Windows reports a native access
            # violation before buffered output reaches the child log.
            child_env.setdefault('PYTHONUNBUFFERED', '1')
            child_env.setdefault('PYTHONFAULTHANDLER', '1')
            proc = subprocess.Popen(
                cmd, cwd=HERE, stdout=log, stderr=subprocess.STDOUT,
                env=child_env)
        finally:
            # The child owns its duplicated stdout descriptor after Popen.
            # Close the parent wrapper so repeated runs do not leak log FDs.
            log.close()
        job['proc'] = proc
        job['log'] = log_path
        procs.append(job)
        range_label = (f'byte-shard={job["byte_shard"]}'
                       if job.get('byte_plan') else
                       f'offset={job["offset"]} 条数={job["limit"]}')
        print(f'  进程 {job["index"]}: {range_label} '
              f'加载设备={len(job["device_slots"])} 新槽位={job["new_slot_start"]}'
              f'+{job["new_slot_step"]} pid={proc.pid}')
    return procs


def restart_crashed_workers(args, jobs, max_restarts=1):
    """Restart native-crashed workers from their durable ledger once."""
    retry = []
    for job in jobs:
        proc = job.get('proc')
        code = proc.poll() if proc is not None else None
        restarts = int(job.get('restart_count') or 0)
        if code in (None, 0) or restarts >= max(0, int(max_restarts)):
            continue
        job['restart_count'] = restarts + 1
        job['last_crash_exit_code'] = int(code)
        retry.append(job)
    if not retry:
        return []
    detail = '、'.join(
        f'P{int(job["index"])+1}={job["last_crash_exit_code"]}' for job in retry)
    print(f'检测到子进程异常退出，自动从耐久检查点恢复（第 1 次）：{detail}',
          flush=True)
    return spawn(args, retry, append_logs=True)


def read_live(path):
    try:
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def read_log_tail(path, max_bytes=16 * 1024, max_lines=24):
    """Return a bounded UTF-8 tail so exit code 1 has an actionable reason."""
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max(1, int(max_bytes))))
            data = handle.read()
    except OSError:
        return ''
    lines = data.decode('utf-8', 'replace').splitlines()
    return '\n'.join(lines[-max(1, int(max_lines)):]).strip()


def terminal_outcome(complete, jobs, termination_signal=None, child_stops=None):
    """Build one stable, repair-friendly terminal reason with exit evidence."""
    child_stops = list(child_stops or [])
    exit_codes = []
    for job in jobs:
        proc = job.get('proc')
        code = proc.poll() if proc is not None else None
        exit_codes.append({'process': int(job.get('index') or 0) + 1,
                           'pid': int(getattr(proc, 'pid', 0) or 0),
                           'exit_code': code})
    if complete:
        return {'stop_reason': 'completed', 'stop_message': '任务正常完成',
                'stop_exit_codes': exit_codes}
    if termination_signal:
        return {
            'stop_reason': f'termination_signal:{termination_signal}',
            'stop_message': f'收到终止信号 {termination_signal}',
            'stop_exit_codes': exit_codes,
        }
    paused = next((item for item in child_stops
                   if item.get('stop_reason') == 'paused'), None)
    if paused is not None:
        return {'stop_reason': 'paused',
                'stop_message': '任务已暂停；已领取线程已完成，可继续运行',
                'stop_exit_codes': exit_codes, 'child_stops': child_stops}
    caught = next((item for item in child_stops
                   if item.get('stop_reason') == 'caught_error'), None)
    if caught is not None:
        detail = str(caught.get('stop_error') or caught.get('stop_message') or
                     '未知错误')[:500]
        return {'stop_reason': 'caught_error',
                'stop_message': f'捕获到错误：{detail}',
                'stop_error': detail, 'stop_exit_codes': exit_codes,
                'child_stops': child_stops}
    abnormal = [item for item in exit_codes
                if item['exit_code'] not in (None, 0)]
    if abnormal:
        detail = '、'.join(
            f"P{item['process']}={item['exit_code']}" for item in abnormal)
        tails = []
        primary_detail = ''
        by_process = {int(job.get('index') or 0) + 1: job for job in jobs}
        for item in abnormal:
            job = by_process.get(item['process']) or {}
            tail = read_log_tail(job.get('log') or '')
            if tail:
                if not primary_detail:
                    primary_detail = next((line.strip() for line in reversed(
                        tail.splitlines()) if line.strip()), '')
                tails.append(f"P{item['process']} 日志末尾:\n{tail}")
        error = '\n\n'.join(tails)[:4000]
        # Select the error before truncating aggregate logs. Otherwise a
        # partial line from a later process (e.g. its startup banner) wins.
        suffix = f'；{primary_detail[:240]}' if primary_detail else ''
        return {'stop_reason': 'child_exit',
                'stop_message': f'子进程异常退出：{detail}{suffix}',
                'stop_error': error,
                'stop_exit_codes': exit_codes, 'child_stops': child_stops}
    return {'stop_reason': 'worker_incomplete',
            'stop_message': '工作进程提前退出，数据未全部处理',
            'stop_exit_codes': exit_codes, 'child_stops': child_stops}


def merge(jobs, started, expected_total=0, wall_started=None):
    if not jobs:
        return {'started': time.strftime('%H:%M:%S'), 'elapsed': 0, 'total': 0,
                'done': 0, 'rate': 0, 'per_hour': 0, 'eta': None, 'threads': 0,
                'backend': 'gmpy2', 'cpu_seconds': 0, 'cpu_cores': 0,
                'cpu_per_account': 0, 'ip_fail': 0, 'ip_pool': {},
                'by_status': {}, 'p50': None, 'p90': None, 'recent': [],
                'accounts': '', 'finished': True, 'status': 'complete',
                'incomplete': 0, 'processes': 0, 'otp_hit': 0, 'otp_fetch': 0,
                'device_ready': 0, 'device_registered': 0, 'device_in_use': 0,
                'device_registering': 0, 'register_errors': 0,
                'register_error_types': {}, 'retried': 0,
                'retry_waiting': 0, 'retry_delay_seconds': 3.0,
                'by_retry': {}, 'budget_hit': 0,
                'startup': {'phase': 'complete', 'message': '没有待处理账号',
                            'process_ready': 0, 'process_total': 0}}
    done = total = 0
    observed_total = 0
    cpu = 0.0
    proc_cpu = 0.0
    incomplete = 0
    by_status = {}
    recent = []
    p50s, p90s = [], []
    ip_calls = fetched = blocked = 0
    pool_processes = []
    pool_available_values, pool_low_values, pool_high_values = [], [], []
    pool_supplier_states = []
    latency_hist = {}
    otp_hit = otp_fetch = 0
    retried = retry_waiting = budget_hit = 0
    retry_delay_seconds = 3.0
    by_retry = {}
    device_ready = device_in_use = device_registering = register_errors = 0
    register_error_types = {}
    worker_stage_current = {}
    worker_stage_wall = {}
    worker_stage_oldest = {}
    worker_stage_p50 = {}
    startup_rows = []
    child_stops = []
    finished = True
    finished_flag = True
    for job in jobs:
        payload = read_live(job['live'])
        if payload is None:
            finished_flag = False
            pool_processes.append({
                'process': int(job.get('index') or 0) + 1,
                'available': None, 'low_water': None, 'high_water': None,
                'supplier_alive': None,
            })
            continue
        startup_rows.append(payload.get('startup') or {})
        if payload.get('stop_reason') and payload.get('stop_reason') != 'completed':
            child_stops.append({
                'process': int(job.get('index') or 0) + 1,
                'stop_reason': str(payload.get('stop_reason')),
                'stop_message': str(payload.get('stop_message') or ''),
                'stop_error': str(payload.get('stop_error') or ''),
            })
        done += payload.get('done') or 0
        observed_total += payload.get('total') or 0
        cpu += payload.get('cpu_seconds') or 0
        proc_cpu += payload.get('proc_cpu_seconds') or 0
        incomplete += payload.get('incomplete') or 0
        for key, value in (payload.get('by_status') or {}).items():
            by_status[key] = by_status.get(key, 0) + value
        for row in (payload.get('recent') or [])[-4:]:
            recent.append(row)
        weight = payload.get('done') or 0
        if payload.get('p50') and weight:
            p50s.append((payload['p50'], weight))
        if payload.get('p90') and weight:
            p90s.append((payload['p90'], weight))
        pool = payload.get('ip_pool') or {}
        process_pool = {
            'process': int(job.get('index') or 0) + 1,
            'available': pool.get('available'),
            'low_water': pool.get('low_water'),
            'high_water': pool.get('high_water'),
            'supplier_alive': pool.get('supplier_alive'),
            'api_calls': pool.get('api_calls') or 0,
            'fetched': pool.get('fetched') or 0,
            'blocked': pool.get('blocked') or 0,
        }
        pool_processes.append(process_pool)
        if pool.get('available') is not None:
            pool_available_values.append(int(pool['available']))
        if pool.get('low_water') is not None:
            pool_low_values.append(int(pool['low_water']))
        if pool.get('high_water') is not None:
            pool_high_values.append(int(pool['high_water']))
        if pool.get('supplier_alive') is not None:
            pool_supplier_states.append(bool(pool['supplier_alive']))
        for value, count in (payload.get('latency_hist') or {}).items():
            bucket = int(value)
            latency_hist[bucket] = latency_hist.get(bucket, 0) + int(count)
        otp_hit += payload.get('otp_hit') or 0
        otp_fetch += payload.get('otp_fetch') or 0
        retried += payload.get('retried') or 0
        retry_waiting += payload.get('retry_waiting') or 0
        retry_delay_seconds = float(
            payload.get('retry_delay_seconds') or retry_delay_seconds)
        budget_hit += payload.get('budget_hit') or 0
        for key, value in (payload.get('by_retry') or {}).items():
            by_retry[key] = by_retry.get(key, 0) + value
        child_device_ready = payload.get(
            'device_registered', payload.get('device_ready') or 0) or 0
        if payload.get('device_registered_scope') == 'process':
            # 新版子进程只报告自己的不相交设备分区，汇总时应求和。
            device_ready += child_device_ready
        else:
            # 兼容旧版：每个子进程都扫描并报告同一个全局总数。
            device_ready = max(device_ready, child_device_ready)
        device_in_use += payload.get('device_in_use') or 0
        device_registering += payload.get('device_registering') or 0
        register_errors += payload.get('register_errors') or 0
        for key, value in (payload.get('register_error_types') or {}).items():
            register_error_types[key] = register_error_types.get(key, 0) + value
        stages = payload.get('worker_stages') or {}
        for key, value in (stages.get('current') or {}).items():
            worker_stage_current[key] = worker_stage_current.get(key, 0) + int(value)
        for key, value in (stages.get('wall_seconds') or {}).items():
            worker_stage_wall[key] = worker_stage_wall.get(key, 0.0) + float(value)
        for key, value in (stages.get('current_oldest_ms') or {}).items():
            worker_stage_oldest[key] = max(worker_stage_oldest.get(key, 0.0),
                                           float(value))
        for key, value in (stages.get('current_p50_ms') or {}).items():
            worker_stage_p50[key] = max(worker_stage_p50.get(key, 0.0),
                                        float(value))
        ip_calls += pool.get('api_calls') or 0
        fetched += pool.get('fetched') or 0
        blocked += pool.get('blocked') or 0
        if not payload.get('finished'):
            finished = False
    wall_started = wall_started or time.time()
    elapsed = time.monotonic() - started
    total = (expected_total or observed_total or
             sum(j.get('limit') or 0 for j in jobs))
    recent.sort(key=lambda r: r.get('t') or 0)
    phase_priority = {
        'device_scan': 0, 'device_load': 1, 'spawning': 2,
        'proxy_fetch': 3, 'device_register': 4, 'ready': 5,
        'running': 6, 'complete': 7, 'stopped': 7,
    }
    phases = [str(row.get('phase') or 'spawning') for row in startup_rows]
    startup_phase = ('running' if done else
                     min(phases, key=lambda value: phase_priority.get(value, 2))
                     if phases else 'spawning')
    startup_messages = [str(row.get('message') or '') for row in startup_rows
                        if row.get('message')]
    startup = {
        'phase': startup_phase,
        'message': ('业务校验已开始' if done else
                    startup_messages[0] if startup_messages else '正在启动子进程'),
        'process_ready': len(startup_rows),
        'process_total': len(jobs),
    }
    for key in ('device_discovered', 'device_loaded', 'device_ready',
                'device_target', 'device_registering', 'device_in_use',
                'proxy_target', 'proxy_fetched', 'proxy_available',
                'proxy_api_calls', 'workers_started',
                'threads_created', 'accounts_claimed', 'business_inflight',
                'public_header_waiting', 'public_header_ready',
                'public_header_retries'):
        startup[key] = sum(int(row.get(key) or 0) for row in startup_rows)
    startup['public_header_limit'] = sum(
        int(row.get('public_header_limit') or 0) for row in startup_rows)
    return {
        'started': time.strftime('%H:%M:%S', time.localtime(wall_started)),
        'elapsed': round(elapsed, 1),
        'total': total, 'done': done,
        'rate': round(done / elapsed, 2) if elapsed else 0,
        'per_hour': round(done / elapsed * 3600) if elapsed else 0,
        'eta': round((total - done) / (done / elapsed), 0) if done and elapsed else None,
        # 均匀分片时继续显示“每进程线程 × 进程数”；尾批不足时页面
        # 使用 total_threads 显示真实总线程数，避免 51×2 被误报成 102。
        'threads': max((job.get('threads', 0) for job in jobs), default=0),
        'total_threads': sum(job.get('threads', 0) for job in jobs),
        'backend': 'gmpy2', 'engine': 'threading',
        'cpu_seconds': round(cpu, 2),
        'cpu_cores': round(cpu / elapsed, 3) if elapsed else 0,
        'cpu_per_account': round(cpu / done * 1000, 1) if done else 0,
        'ip_fail': 0,
        'ip_pool': {
            'api_calls': ip_calls, 'fetched': fetched, 'blocked': blocked,
            'processes': len(jobs),
            'available': (sum(pool_available_values)
                          if pool_available_values else None),
            'low_water': (sum(pool_low_values) if pool_low_values else None),
            'high_water': (sum(pool_high_values) if pool_high_values else None),
            'supplier_alive': (all(pool_supplier_states)
                               if pool_supplier_states else None),
            'by_process': pool_processes,
        },
        'by_status': by_status,
        'p50': (round(histogram_median(latency_hist)) if latency_hist
                else round(sum(v * w for v, w in p50s) / sum(w for _, w in p50s))
                if p50s else None),
        'p90': (histogram_value_at(latency_hist, int(sum(latency_hist.values()) * .9))
                if latency_hist
                else round(sum(v * w for v, w in p90s) / sum(w for _, w in p90s))
                if p90s else None),
        'latency_hist': latency_hist,
        'p50_note': ('各进程延迟直方图合并后的总体分位数' if latency_hist
                     else '兼容旧子进程：各进程分位数按完成数加权'),
        'proc_cpu_seconds': round(proc_cpu, 2),
        'proc_cpu_cores': round(proc_cpu / elapsed, 3) if elapsed else 0,
        'incomplete': incomplete,
        'otp_hit': otp_hit, 'otp_fetch': otp_fetch,
        'retried': retried, 'retry_waiting': retry_waiting,
        'retry_delay_seconds': retry_delay_seconds,
        'by_retry': by_retry, 'budget_hit': budget_hit,
        'device_ready': device_ready,
        'device_registered': device_ready,
        'device_in_use': device_in_use,
        'device_registering': device_registering,
        'register_errors': register_errors,
        'register_error_types': register_error_types,
        'worker_stages': {
            'current': worker_stage_current,
            'wall_seconds': {key: round(value, 3)
                             for key, value in worker_stage_wall.items()},
            'current_p50_ms': worker_stage_p50,
            'current_oldest_ms': worker_stage_oldest,
        },
        'recent': recent[-12:],
        'result_paths': [job['out'] for job in jobs if job.get('out')],
        'accounts': os.path.join(DATA, 'accounts-placeholder'),
        'finished': finished and finished_flag,
        'processes': len(jobs),
        'child_stops': child_stops,
        'startup': startup,
    }


DIAGNOSTIC_LOG_MAX_BYTES = 64 * 1024 * 1024


def diagnostic_capture_enabled(path=DIAGNOSTIC_FLAG, result_path=DIAGNOSTIC_RESULT,
                               now=None):
    """Honor the 60-second request and publish a ready marker at completion."""
    if not os.path.isfile(path):
        return False
    try:
        with open(path, encoding='utf-8') as handle:
            request = json.load(handle)
        deadline = float(request.get('deadline') or 0)
    except (OSError, ValueError, TypeError):
        deadline = 0
    if deadline > (time.time() if now is None else float(now)):
        return True
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    try:
        atomic_json_replace(result_path, {
            'ready_at': time.time(), 'log': 'data/live-diagnostics.jsonl'})
    except OSError:
        pass
    return False


def build_diagnostic_snapshot(jobs, payload, previous=None, now=None):
    """Aggregate child supply/validation queues and classify the current bottleneck."""
    now = time.monotonic() if now is None else float(now)
    children = [value for value in (read_live(job['live']) for job in jobs) if value]
    discovered = source_offset = source_size = 0
    scheduler = {key: 0 for key in ('ready', 'delayed', 'inflight', 'admitted',
                                     'admitted_bytes', 'completed')}
    result_size = result_max = producer_done = 0
    for child in children:
        source = child.get('source_read') or {}
        discovered += int(source.get('discovered_valid') or child.get('total') or 0)
        start = int(source.get('range_start') or 0)
        end = int(source.get('range_end') or start)
        offset = int(source.get('actual_next_line_offset') or start)
        source_offset += max(0, offset - start)
        source_size += max(0, end - start)
        queue = child.get('scheduler') or {}
        for key in scheduler:
            scheduler[key] += int(queue.get(key) or 0)
        producer_done += bool(queue.get('producer_done'))
        result = child.get('result_queue') or {}
        result_size += int(result.get('size') or 0)
        result_max += int(result.get('max') or 0)
    done = int(payload.get('done') or 0); total = int(payload.get('total') or 0)
    elapsed = float(payload.get('elapsed') or 0); previous = previous or {}
    seconds = max(.001, now - float(previous.get('at') or now))
    verify_window = max(0, done - int(previous.get('done') or done)) / seconds
    scan_window = max(0, discovered - int(previous.get('discovered') or discovered)) / seconds
    byte_window = max(0, source_offset - int(previous.get('source_offset') or source_offset)) / seconds / 1048576
    stages = dict(((payload.get('worker_stages') or {}).get('current') or {}))
    apple = int(stages.get('apple_check') or 0); devices = int(stages.get('device') or 0)
    headers = int(stages.get('header_fetch') or 0); writers = int(stages.get('result_write') or 0)
    retries = int(stages.get('retry_ip') or 0) + int(stages.get('retry_backoff') or 0)
    total_threads = max(1, int(payload.get('total_threads') or payload.get('threads') or 1))
    lead = max(0, discovered - done); remaining = max(0, total - done)
    scan_caught = bool(producer_done < len(children) and lead <= max(1024, total_threads * 2))
    result_util = result_size / result_max if result_max else 0.0
    if result_util >= .8 or writers >= max(2, total_threads // 10):
        bottleneck = 'result_writer_backpressure'
    elif devices >= max(2, apple):
        bottleneck = 'device_registration'
    elif headers >= max(2, apple):
        bottleneck = 'public_header'
    elif retries >= max(2, apple):
        bottleneck = 'retry_backoff'
    elif scan_caught and scheduler['ready'] == 0:
        bottleneck = 'source_scan_supply'
    elif apple and int(payload.get('p90') or 0) >= 10000:
        bottleneck = 'apple_latency'
    elif children and producer_done == len(children) and remaining:
        bottleneck = 'tail_drain'
    else:
        bottleneck = 'balanced'
    reasons = []
    if scan_caught: reasons.append('discovered_total_is_close_to_done')
    if scheduler['ready'] == 0 and producer_done < len(children): reasons.append('ready_queue_empty_before_scan_finished')
    if devices: reasons.append(f'device_threads={devices}')
    if headers: reasons.append(f'header_threads={headers}')
    if retries: reasons.append(f'retry_threads={retries}')
    if result_util >= .8: reasons.append(f'result_queue_utilization={result_util:.2f}')
    diagnostic = {
        'at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'elapsed': elapsed,
        'total': total, 'done': done, 'remaining': remaining,
        'discovered_valid': discovered, 'undiscovered': max(0, total - discovered),
        'discovery_lead': lead, 'scan_caught_by_validation': scan_caught,
        'window_seconds': round(seconds, 3),
        'validation_rows_s': round(verify_window, 2),
        'scan_rows_s': round(scan_window, 2), 'scan_mib_s': round(byte_window, 2),
        'cumulative_rows_s': payload.get('rate'), 'cpu_cores': payload.get('cpu_cores'),
        'p50_ms': payload.get('p50'), 'p90_ms': payload.get('p90'),
        'scheduler': scheduler,
        'source': {'scanned_bytes': source_offset, 'planned_bytes': source_size,
                   'producer_done': producer_done, 'processes_reporting': len(children)},
        'result_queue': {'size': result_size, 'max': result_max,
                         'utilization': round(result_util, 3)},
        'worker_stages': stages,
        'devices': {'ready': payload.get('device_ready'), 'in_use': payload.get('device_in_use'),
                    'registering': payload.get('device_registering'),
                    'register_errors': payload.get('register_errors')},
        'retries': {'completed_rows_retried': payload.get('retried'),
                    'waiting': payload.get('retry_waiting'), 'by_reason': payload.get('by_retry') or {}},
        'bottleneck': bottleneck, 'reasons': reasons,
    }
    state = {'at': now, 'done': done, 'discovered': discovered, 'source_offset': source_offset}
    return diagnostic, state


def append_diagnostic_log(path, diagnostic):
    """Append one bounded JSONL frame; rotate once at 64 MiB."""
    path = os.path.realpath(path); os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    try:
        if os.path.getsize(path) >= DIAGNOSTIC_LOG_MAX_BYTES:
            os.replace(path, path + '.1')
    except FileNotFoundError:
        pass
    with open(path, 'a', encoding='utf-8') as handle:
        handle.write(json.dumps(diagnostic, ensure_ascii=False, separators=(',', ':')) + '\n')


def main():
    ap = argparse.ArgumentParser(description='多进程 GSA 校验（4 核机器用 4 进程吃满）')
    ap.add_argument('--accounts', default='/Users/xxx/Downloads/2026-11-23_全部结果.txt')
    ap.add_argument('--api', default=proxy_api_default(), help='代理接口，含 {num} 占位符')
    ap.add_argument('--processes', type=int, default=4)
    ap.add_argument('--threads', type=int, default=500, help='每进程并发线程数')
    ap.add_argument('--total-concurrency', type=int, default=0,
                    dest='total_concurrency',
                    help='新范围路径的节点总并发；0=保持旧的每进程语义')
    ap.add_argument('--limit', type=int, default=0, help='总条数，0=全部')
    ap.add_argument('--offset', type=int, default=0)
    ap.add_argument('--start-line', type=int, default=1, dest='start_line',
                    help='1-based physical line; reads from this line to EOF')
    ap.add_argument('--result-prefix', default='', dest='result_prefix',
                    help='Per-process JSONL prefix for this task')
    ap.add_argument('--pause-file', default='', dest='pause_file',
                    help='存在时让子进程停止领取新账号并安全退出')
    ap.add_argument('--source-index', default='', dest='source_index',
                    help='Published source metadata; avoids a second full count scan')
    ap.add_argument('--byte-stream', action='store_true', dest='byte_stream',
                    help='直接按固定字节分片执行；不计数、不建全量索引')
    ap.add_argument('--byte-plan', default='', dest='byte_plan')
    ap.add_argument('--byte-task-id', default='', dest='byte_task_id')
    ap.add_argument('--max-line-bytes', type=int, default=64 * 1024,
                    dest='max_line_bytes')
    ap.add_argument('--resume', action='store_true',
                    help='复用同一 result-prefix 的耐久账本继续未完范围')
    ap.add_argument('--success-registry', default='', dest='success_registry',
                    help='所有子进程共享的成功邮箱 SQLite 登记库')
    ap.add_argument('--cleanup-success', action='store_true', dest='cleanup_success',
                    help='子进程全部退出后原子清理成功邮箱的其他文本行')
    ap.add_argument('--slot-base', type=int, default=0, dest='slot_base')
    ap.add_argument('--device-root', default='./data/devices-macos14-4-1-macosx', dest='device_root')
    ap.add_argument('--per-ip', type=int, default=1, dest='per_ip',
                    help='一条 IP 跑多少条账号（1=每个任务换新 IP，走 IP 池 rotate）')
    ap.add_argument('--otp-reuse', type=int, default=15, dest='otp_reuse',
                    help='一个公共头验多少条账号（0=每条都换）')
    ap.add_argument('--ip-ttl', type=float, default=50.0, dest='ip_ttl')
    ap.add_argument('--timeout', type=float, default=20.0,
                    help='统一流程超时：注册设备、公共头、每次账号验证和 Web 复核各自独立')
    ap.add_argument('--item-timeout', type=float, default=None, dest='item_timeout',
                    help=argparse.SUPPRESS)  # 旧命令兼容；不再传给工作进程
    ap.add_argument('--retry', type=int, default=2,
                    help='外层重试：http=0 / 5xx / -22421 时换环境重来')
    ap.add_argument('--anisette-proxy', action='store_true', dest='anisette_proxy',
                    help='公共头走代理（机房 IP 直连 sidestore 被墙时必须开）')
    ap.add_argument('--anisette-timeout', type=float, default=20.0, dest='anisette_timeout')
    ap.add_argument('--register-timeout', type=float, default=20.0, dest='register_timeout',
                    help='设备初始化总超时，耗尽后剩余账号记为超时')
    ap.add_argument('--web-timeout', type=float, default=20.0, dest='web_timeout')
    ap.add_argument('--device-max-uses', type=int, default=100, dest='device_max_uses',
                    help='每台设备完成账号数上限，达到后销毁并注册新设备；0=不限')
    ap.add_argument('--no-register', action='store_true', dest='no_register')
    ap.add_argument('--anisette-workers', type=int, default=0, dest='anisette_workers',
                    help='并发请求公共头上限，0=不限')
    ap.add_argument('--verify-web', action='store_true', dest='verify_web',
                    help='GSA 判 au=repair 时用 web 协议细化（透传给子进程）')
    args = ap.parse_args()
    flow_timeout = max(1.0, float(args.timeout or 20.0))
    args.timeout = flow_timeout
    args.anisette_timeout = flow_timeout
    args.register_timeout = flow_timeout
    args.web_timeout = flow_timeout

    if not args.api or '{num}' not in args.api:
        raise SystemExit('没有代理接口：设置 GSA_PROXY_API 环境变量，或写 secrets.json')
    os.makedirs(DATA, exist_ok=True)
    if not args.resume:
        for pattern in ('live-p*.json', 'mp-p*.jsonl',
                        'mp-p*.jsonl.ledger.sqlite3*'):
            for path in glob.glob(os.path.join(DATA, pattern)):
                try:
                    os.remove(path)
                except OSError:
                    pass

    if args.byte_stream:
        total_concurrency = int(args.total_concurrency or
                                (args.processes * args.threads))
        start_byte = line_start_offset(args.accounts, max(1, args.start_line))
        # A limited run is the prefix of the selected physical-line range,
        # not a prefix starting at byte zero. One owner preserves exact limit.
        plan = plan_byte_shards(
            args.accounts, processes=1 if args.limit else args.processes,
            total_concurrency=total_concurrency, range_start=start_byte)
        plan_path = (args.byte_plan or
                     (str(args.result_prefix or os.path.join(DATA, 'mp'))
                      + '.byte-plan.json'))
        if args.resume and os.path.exists(plan_path):
            from gsanode import ByteShardPlan
            existing = ByteShardPlan.load(plan_path)
            if existing.fixed_plan_id != plan.fixed_plan_id:
                raise SystemExit('源文件或字节分片计划已变化，不能继续旧任务')
            plan = existing
        else:
            plan.save(plan_path)
        total = int(args.limit or 0)
        jobs = build_byte_jobs(args, plan, plan_path)
    else:
        total = count_accounts(args.accounts, args.source_index)
        jobs = build_jobs(args, total)
    startup_started = time.monotonic()
    write_startup_live(
        LIVE, {
            'phase': 'device_scan', 'message': '正在扫描持久化设备',
            'process_ready': 0, 'process_total': len(jobs),
            'device_discovered': 0, 'device_loaded': 0,
            'device_ready': 0,
            'device_target': sum(job['threads'] for job in jobs),
            'proxy_target': 0, 'proxy_fetched': 0, 'proxy_available': 0,
        }, total=total, total_threads=sum(job['threads'] for job in jobs),
        threads=max((job['threads'] for job in jobs), default=0),
        processes=len(jobs),
        elapsed=round(time.monotonic() - startup_started, 1))
    persisted_slots = registered_device_slots(
        args.device_root, 'https://new.ani.sidestore.io')
    # Stable disjoint ownership for this run: process 0 gets slots 0,N,2N...;
    # process 1 gets 1,N+1...  No device crosses processes.
    assign_device_slots(jobs, persisted_slots, args.slot_base)
    write_startup_live(
        LIVE, {
            'phase': 'spawning', 'message': '设备读取完成，正在启动工作进程',
            'process_ready': 0, 'process_total': len(jobs),
            'device_discovered': len(persisted_slots),
            'device_loaded': len(persisted_slots),
            'device_ready': len(persisted_slots),
            'device_target': sum(job['threads'] for job in jobs),
            'proxy_target': 0, 'proxy_fetched': 0, 'proxy_available': 0,
        }, total=total, total_threads=sum(job['threads'] for job in jobs),
        threads=max((job['threads'] for job in jobs), default=0),
        processes=len(jobs),
        elapsed=round(time.monotonic() - startup_started, 1))
    total_threads = sum(job['threads'] for job in jobs)
    need_slots = max((job['slot_base'] + job['threads'] for job in jobs),
                     default=args.slot_base)
    print(f'账号总数 {total}，按需启动 {len(jobs)} 个进程 / {total_threads} 个线程，'
          f'设备池容量按需扩展（参考槽位 1-{need_slots}）')
    print(f'设备分组：磁盘已注册 {len(persisted_slots)} 台，平均加载到 {len(jobs)} 个进程；'
          '进程之间不共享设备')
    print('线程模式：优先租用本进程内使用次数最少的空闲设备；全部占用才注册新设备；任务结束即归还')
    if not jobs:
        raise SystemExit(f'没有可处理的账号：文件 {args.accounts} 在 offset={args.offset} '
                         f'之后没有记录（共 {total} 条）')
    if args.success_registry:
        # Create the schema and switch to WAL once in the parent.  Without this
        # preflight, 12 Windows workers can all wait on the same first-open
        # SQLite transition before any child publishes its startup frame.
        registry = SuccessfulAccountRegistry(args.success_registry)
        registry.close()
    expected_total = (total if args.byte_stream else
                      sum(job['limit'] for job in jobs))
    procs = spawn(args, jobs)

    started = time.monotonic()
    wall_started = time.time()
    stop = False
    termination_signal = None

    def handler(signum, frame):
        nonlocal stop, termination_signal
        stop = True
        termination_signal = signal.Signals(signum).name
        for job in procs:
            try:
                job['proc'].terminate()
            except OSError:
                pass

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)

    diagnostic_path = os.path.splitext(LIVE)[0] + '-diagnostics.jsonl'
    diagnostic_previous = None
    diagnostic_active = False
    diagnostic_started = False

    try:
        while not stop:
            restart_crashed_workers(args, procs)
            alive = [job for job in procs if job['proc'].poll() is None]
            payload = merge(procs, started, expected_total, wall_started)
            diagnostic_enabled = diagnostic_capture_enabled()
            if diagnostic_enabled:
                if not diagnostic_active:
                    diagnostic_previous = None
                    if not diagnostic_started:
                        try:
                            with open(diagnostic_path, 'w', encoding='utf-8'):
                                pass
                        except OSError:
                            pass
                        diagnostic_started = True
                diagnostic, diagnostic_previous = build_diagnostic_snapshot(
                    procs, payload, diagnostic_previous)
                diagnostic.update(enabled=True,
                                  log='data/live-diagnostics.jsonl')
                payload['diagnostic'] = diagnostic
                try:
                    append_diagnostic_log(diagnostic_path, diagnostic)
                except OSError:
                    pass
            else:
                diagnostic_previous = None
                payload['diagnostic'] = {
                    'enabled': False, 'bottleneck': 'disabled',
                    'log': 'data/live-diagnostics.jsonl'}
            diagnostic_active = diagnostic_enabled
            publish_live(payload)
            if not alive:
                # 不能只看"进程都退了"就标完成，还要 done == total
                complete = bool(payload.get('finished')) and \
                    payload['done'] == payload['total']
                payload['finished'] = complete
                paused = any(item.get('stop_reason') == 'paused'
                             for item in payload.get('child_stops') or [])
                payload['status'] = ('complete' if complete else
                                     'paused' if paused else 'incomplete')
                payload.update(terminal_outcome(
                    complete, procs, termination_signal,
                    payload.get('child_stops')))
                payload['incomplete'] = max(0, payload['total'] - payload['done'])
                payload['startup'] = dict(
                    payload.get('startup') or {},
                    phase='complete' if complete else 'paused' if paused else 'stopped',
                    message=('任务已完成' if complete else
                             '任务已安全暂停，可继续运行' if paused else '任务未完整完成'))
                publish_live(payload, final=True)
                break
            print(f'  {payload["done"]:>6}/{payload["total"]:<6} '
                  f'{payload["rate"]:6.2f} 条/秒 = {payload["per_hour"]/10000:5.1f} 万/小时 '
                  f'CPU {payload["cpu_cores"]:.2f} 核 {payload["cpu_per_account"]:.1f} ms/条 '
                  f'活跃进程 {len(alive)}/{len(procs)}')
            time.sleep(5)
    finally:
        if diagnostic_started:
            try:
                atomic_json_replace(DIAGNOSTIC_RESULT, {
                    'ready_at': time.time(), 'log': 'data/live-diagnostics.jsonl'})
            except OSError:
                pass
        try:
            os.remove(DIAGNOSTIC_FLAG)
        except FileNotFoundError:
            pass
        # The web controller gives this parent eight seconds to stop.  Waiting
        # five seconds *per child* could exceed that window, after which the
        # parent was killed and later children became PPID-1 orphans.  Use one
        # shared deadline, then reap every remaining worker in a second pass.
        for job in procs:
            if job['proc'].poll() is None:
                job['proc'].terminate()
        deadline = time.monotonic() + 4.0
        for job in procs:
            try:
                remaining = max(0.05, deadline - time.monotonic())
                job['proc'].wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                pass
        for job in procs:
            if job['proc'].poll() is None:
                job['proc'].kill()
        for job in procs:
            try:
                job['proc'].wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass

    payload = merge(procs, started, expected_total, wall_started)   # 结束时重新汇总
    complete = bool(payload.get('finished')) and \
        payload['done'] == payload['total']
    payload['finished'] = complete
    paused = any(item.get('stop_reason') == 'paused'
                 for item in payload.get('child_stops') or [])
    payload['status'] = ('complete' if complete else
                         'paused' if paused else 'incomplete')
    payload.update(terminal_outcome(
        complete, procs, termination_signal, payload.get('child_stops')))
    payload['incomplete'] = max(0, payload['total'] - payload['done'])
    payload['startup'] = dict(
        payload.get('startup') or {},
        phase='complete' if complete else 'paused' if paused else 'stopped',
        message=('任务已完成' if complete else
                 '任务已安全暂停，可继续运行' if paused else '任务未完整完成'))
    if args.cleanup_success and args.success_registry:
        try:
            payload['successful_cleanup'] = compact_successful_accounts(
                args.accounts, args.success_registry)
        except Exception as exc:                                  # noqa: BLE001
            payload['successful_cleanup'] = {
                'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    publish_live(payload, final=True)
    outcome_label = '完成' if complete else '暂停' if paused else '未完成'
    print(f'\n{outcome_label} {payload["done"]}/{payload["total"]}  '
          f'{payload["elapsed"]}s  {payload["rate"]} 条/秒 = '
          f'{payload["per_hour"]/10000:.1f} 万/小时  CPU {payload["cpu_cores"]} 核 '
          f'{payload["cpu_per_account"]} ms/条')
    print(f'整进程 CPU {payload.get("proc_cpu_cores")} 核（各进程独立统计）')
    if payload.get('incomplete'):
        print(f'⚠ 未完成 {payload["incomplete"]} 条（不是完整批次）')
    print('结束原因:', payload.get('stop_message') or payload.get('stop_reason') or '未知')
    print('状态:', payload['by_status'])


if __name__ == '__main__':
    main()
