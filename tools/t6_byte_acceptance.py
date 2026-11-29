#!/usr/bin/env python3
"""Cross-platform T6 byte-runtime acceptance and offline execution tool.

This command never calls Apple or a proxy.  It validates the large-file
source, bounded execution, durable ledger, recovery-compatible paging and
multi-process shard ownership before the same runtime is adapted to a business
handler.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
from pathlib import Path
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gsanode import (ByteResultLedger, ByteRuntimeConfig, ByteShardPlan,
                     ByteShardRuntime, plan_byte_shards, prefix_plan)


def deterministic_handler(email, password, line):
    return {'email': email, 'status': 'stub_ok',
            'input_bytes': line.content_bytes}


def run_shard(plan_path, shard_id, output, route, limit, config, report_path):
    try:
        plan = ByteShardPlan.load(plan_path)
        shard = next(item for item in plan.shards if item.shard_id == shard_id)
        snapshot = ByteShardRuntime(
            plan, shard, Path(output) / f'p{shard_id}', deterministic_handler,
            route=route, limit=limit, config=ByteRuntimeConfig(**config)).run()
        Path(report_path).write_text(json.dumps(snapshot, ensure_ascii=False,
                                                sort_keys=True), encoding='utf-8')
    except BaseException:  # subprocess must leave a durable diagnostic
        Path(report_path).write_text(json.dumps(
            {'phase': 'failed', 'traceback': traceback.format_exc()},
            ensure_ascii=False), encoding='utf-8')
        raise


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='T6 字节分片离线验收')
    parser.add_argument('source')
    parser.add_argument('--output', required=True)
    parser.add_argument('--processes', type=int, default=8)
    parser.add_argument('--concurrency', type=int, default=2000)
    parser.add_argument('--limit', type=int, default=0,
                        help='0=full；正数=严格源顺序 prefix')
    parser.add_argument('--durability', choices=('process', 'power_loss'),
                        default='process')
    parser.add_argument('--reserve-bytes', type=int, default=256 * 1024 * 1024)
    parser.add_argument('--task-disk-quota', type=int, default=0)
    parser.add_argument('--report', default='')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    source = str(Path(args.source).resolve())
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    route = 'prefix' if args.limit else 'full'
    plan = (prefix_plan(source, args.concurrency) if route == 'prefix' else
            plan_byte_shards(source, processes=args.processes,
                             total_concurrency=args.concurrency))
    plan_path = output / 'byte-plan.json'
    plan.save(plan_path)
    started = time.monotonic()
    config = dict(durability=args.durability, reserve_bytes=args.reserve_bytes,
                  task_disk_quota=args.task_disk_quota)
    ctx = multiprocessing.get_context('spawn')
    processes = []
    for shard in plan.shards:
        report = output / f'shard-{shard.shard_id}.report.json'
        process = ctx.Process(
            target=run_shard,
            args=(str(plan_path), shard.shard_id, str(output), route,
                  args.limit, config, str(report)),
            name=f'byte-shard-{shard.shard_id}')
        process.start(); processes.append((process, report, shard))
    failures, snapshots = [], []
    for process, report, shard in processes:
        process.join()
        payload = (json.loads(report.read_text(encoding='utf-8'))
                   if report.exists() else {'phase': 'failed', 'traceback': 'missing report'})
        snapshots.append(payload)
        if process.exitcode != 0 or payload.get('phase') != 'completed':
            failures.append({'shard_id': shard.shard_id,
                             'exitcode': process.exitcode,
                             'detail': payload.get('traceback', payload.get('phase'))})
    elapsed = time.monotonic() - started
    totals = dict(valid=0, skipped=0, physical=0, jsonl_bytes=0,
                  actual_io_bytes=0)
    for payload in snapshots:
        state = payload.get('persistent') or {}
        totals['valid'] += int(state.get('durable_valid_terminal') or 0)
        totals['skipped'] += int(state.get('durable_skipped_terminal') or 0)
        totals['physical'] += (int(state.get('durable_valid_terminal') or 0) +
                               int(state.get('durable_skipped_terminal') or 0))
        totals['actual_io_bytes'] += int((payload.get('runtime') or {}).get('actual_io_bytes') or 0)
        shard_id = payload.get('shard_id')
        if shard_id is not None:
            path = output / f'p{shard_id}' / f'shard-{shard_id}.jsonl'
            totals['jsonl_bytes'] += path.stat().st_size if path.exists() else 0
    result = {
        'schema': 1, 'route': route, 'source': source,
        'source_bytes': plan.source.size, 'fixed_plan_id': plan.fixed_plan_id,
        'processes': len(plan.shards),
        'business_concurrency': sum(item.threads for item in plan.shards),
        'elapsed_seconds': round(elapsed, 3), 'totals': totals,
        'read_amplification': (round(totals['actual_io_bytes'] / plan.source.size, 6)
                               if plan.source.size else 0),
        'failures': failures,
        'status': 'passed' if not failures else 'failed',
        'scope': 'offline deterministic handler; no third-party network requests',
    }
    report_path = Path(args.report).resolve() if args.report else output / 't6-report.json'
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2,
                                      sort_keys=True), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 1 if failures else 0


if __name__ == '__main__':
    multiprocessing.freeze_support()
    raise SystemExit(main())
