#!/usr/bin/env python3
"""Measure the native node console without exposing its test password.

Only Task 0-approved loopback hosts are accepted.  Set TASK7_UI_PASSWORD in
the environment; it is used once for /api/login and never written to output.
"""
from __future__ import annotations

import argparse
from http.cookiejar import CookieJar
import json
import math
import os
from pathlib import Path
import statistics
import sys
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import (HTTPCookieProcessor, Request, build_opener)


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUDGET = ROOT / 'tests' / 'fixtures' / 'task0_test_budget.json'


def percentile(values, fraction):
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return 0.0
    index = max(0, min(len(ordered) - 1,
                       math.ceil(len(ordered) * float(fraction)) - 1))
    return ordered[index]


def _budget(path):
    with Path(path).open(encoding='utf-8') as handle:
        value = json.load(handle)
    if value.get('schema_version') != 1 or value.get('synthetic_only') is not True:
        raise RuntimeError('invalid Task 0 synthetic budget')
    return value


def _assert_loopback(base_url, allowed):
    parsed = urlsplit(base_url)
    if parsed.scheme != 'http' or parsed.hostname not in set(allowed):
        raise ValueError('native UI probe only permits approved loopback HTTP hosts')


def probe(base_url: str, password: str, *, samples: int, budget_file: str) -> dict:
    budget = _budget(budget_file)
    _assert_loopback(base_url, budget['allowed_test_hosts'])
    if not password:
        raise ValueError('TASK7_UI_PASSWORD is required')
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    login_body = json.dumps({'password': password}).encode('utf-8')
    login = Request(
        urljoin(base_url.rstrip('/') + '/', 'api/login'),
        data=login_body, method='POST',
        headers={'Content-Type': 'application/json'})
    with opener.open(login, timeout=5) as response:
        payload = json.loads(response.read())
    if payload.get('ok') is not True:
        raise RuntimeError('native UI login failed')
    latencies = []
    sizes = []
    statuses = []
    for index in range(max(1, int(samples))):
        request = Request(urljoin(
            base_url.rstrip('/') + '/', f'api/live?task7={index}'))
        before = time.perf_counter()
        with opener.open(request, timeout=5) as response:
            body = response.read()
        latencies.append((time.perf_counter() - before) * 1000)
        sizes.append(len(body))
        value = json.loads(body)
        if value.get('need_login') or value.get('error'):
            raise RuntimeError('native live endpoint returned an error')
        if 'latency_hist' in value:
            raise RuntimeError('native live payload still exposes latency_hist')
        statuses.append(str(value.get('status') or ''))
    result = {
        'accepted': percentile(latencies, 0.95) <= budget['ui_p95_limit_ms'],
        'base_host': urlsplit(base_url).hostname,
        'samples': len(latencies),
        'p50_ms': statistics.median(latencies),
        'p95_ms': percentile(latencies, 0.95),
        'max_ms': max(latencies),
        'max_response_bytes': max(sizes),
        'ui_p95_limit_ms': budget['ui_p95_limit_ms'],
        'latency_hist_absent': True,
        'statuses_seen': sorted(set(statuses)),
        'password_recorded': False,
    }
    if not result['accepted']:
        raise RuntimeError(
            f'native UI p95 exceeded: {result["p95_ms"]:.3f}ms > '
            f'{result["ui_p95_limit_ms"]}ms')
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--samples', type=int, default=30)
    parser.add_argument('--budget-file', default=str(DEFAULT_BUDGET))
    parser.add_argument('--output', default='')
    args = parser.parse_args()
    try:
        result = probe(
            args.base_url, os.environ.get('TASK7_UI_PASSWORD', ''),
            samples=args.samples, budget_file=args.budget_file)
    except BaseException as exc:  # noqa: BLE001 - CLI gate reports all faults
        print(json.dumps({'accepted': False, 'error': str(exc)},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    encoded = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    if args.output:
        Path(args.output).write_text(encoded, encoding='utf-8')
    print(encoded, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
