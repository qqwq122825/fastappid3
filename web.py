#!/usr/bin/env python3
"""GSA 极简模型 · 控制台

    python3 web.py                 # 打开 http://127.0.0.1:8777

功能：上传账号文件 → 设线程数 → 开始/停止 → 实时看速度与 CPU。
"""
from __future__ import annotations

import argparse
import array
import collections
import hashlib
import ipaddress
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from upload_store import (MAX_UPLOAD_BYTES, UPLOAD_CHUNK_BYTES, UPLOAD_PART_BYTES,
                          UploadError, append_session, claim_finalize,
                          create_session, finalize_session, save_text,
                          session_record, session_status, source_counts, stream_text,
                          update_session)
from gsanode import PreparationService, TaskRunner, TaskSpec
from gsanode.local_ledger import (OTHER_RESULT_STATUSES, OTHER_STATUS_SQL,
                                  email_query_sql)
from platform_runtime import (IS_WINDOWS, atomic_json_replace,
                              stop_windows_process_tree,
                              task_popen_kwargs, utf8_child_environment,
                              venv_python, windows_pid_start_token,
                              windows_process_alive,
                              windows_process_tree_cpu_seconds)
from successful_accounts import compact_successful_accounts

HERE = os.path.dirname(os.path.abspath(__file__))
LIVE = os.path.join(HERE, 'data', 'live.json')
DIAGNOSTIC_FLAG = os.path.join(HERE, 'data', 'diagnostic.enabled')
DEBUG_FLAG = os.path.join(HERE, 'data', 'debug.enabled')
DIAGNOSTIC_LOG = os.path.join(HERE, 'data', 'live-diagnostics.jsonl')
DIAGNOSTIC_RESULT = os.path.join(HERE, 'data', 'diagnostic-result.json')
DIAGNOSTIC_DURATION_SECONDS = 60
UPLOAD_DIR = os.path.join(HERE, 'data', 'uploads')
DEFAULT_ACCOUNTS = os.path.join(HERE, 'data', 'accounts.txt')
ACCOUNT_STATE = os.path.join(HERE, 'data', 'current-accounts.json')
SOURCE_INDEX_DIR = os.path.join(HERE, 'data', 'source-indexes')
TASK_STATE = os.path.join(HERE, 'data', 'task-process.json')
TASK_HISTORY_DIR = os.path.join(HERE, 'data', 'task-history')
TASK_RUNS_DIR = os.path.join(HERE, 'data', 'tasks')
DEVICE_ROOT = os.path.join(HERE, 'data', 'devices-macos14-4-1-macosx')
DEVICE_ORIGIN = 'https://new.ani.sidestore.io'
APP_VERSION = '2026.12.03.8.30.7'
LOCAL_FILE_ACCESS = os.environ.get('GSA_LOCAL_FILE_ACCESS', '').strip().lower() in (
    '1', 'true', 'yes', 'on')
MAX_UPLOAD_GB = MAX_UPLOAD_BYTES // (1024 * 1024 * 1024)
MAX_JSON_BYTES = 64 * 1024 * 1024
INLINE_PREPARATION_BYTES = 8 * 1024 * 1024
BYTE_STREAM_THRESHOLD_BYTES = MAX_UPLOAD_BYTES + 1


NUM_RE = re.compile(r'([?&]num=)\d+')
EXPORT_STATUS_LABELS = {
    'all': '全部', 'valid': '密码正确',
    'wrong_password': '密码错误', 'locked': '已锁定',
    'security_lock': '安全锁定', 'not_active': '未激活',
    'suspicious': '可疑',
    'need_2fa': '双重验证', 'not_found': '不存在',
    'timeout': '超时', 'other': '其他',
    'duplicate_skipped': '同邮箱已跳过',
    'undetermined': '未判定', 'error': '错误', 'need_mac': '需MAC',
}
# 导出用的稳定分类顺序：先业务结论，再异常，最后未判定。
EXPORT_STATUS_ORDER = (
    'valid', 'wrong_password', 'locked', 'security_lock', 'not_active', 'suspicious',
    'need_2fa', 'need_mac', 'not_found', 'timeout', 'duplicate_skipped',
    'undetermined', 'error',
)
# 明细 CSV 只保留四列，便于直接贴表或再加工。
EXPORT_DETAIL_FIELDS = ('账号', '密码', '分类', '说明')


def export_filenames(want, fmt, exported_at):
    """Return a safe header fallback and a Chinese browser download name."""
    safe_status = re.sub(r'[^a-zA-Z0-9_-]', '_', want or 'all')[:80]
    extension = 'csv' if fmt == 'csv' else ('zip' if fmt == 'zip' else 'txt')
    kind_ascii = 'details' if fmt == 'csv' else 'accounts'
    ascii_name = f'export-{kind_ascii}-{safe_status}-{exported_at}.{extension}'
    label = EXPORT_STATUS_LABELS.get(str(want or 'all'), str(want or 'all'))
    label = re.sub(r'[\\/:*?"<>|\r\n]+', '_', label)[:40] or '全部'
    stamp = exported_at
    if re.fullmatch(r'\d{8}-\d{6}', exported_at):
        stamp = (f'{exported_at[0:4]}-{exported_at[4:6]}-{exported_at[6:8]}_'
                 f'{exported_at[9:11]}-{exported_at[11:13]}-{exported_at[13:15]}')
    kind = '明细' if fmt == 'csv' else '账号'
    return ascii_name, f'{stamp}_{label}_{kind}.{extension}'


def _export_status_label(status):
    value = str(status or '')
    return EXPORT_STATUS_LABELS.get(value, value or '未分类')


def _iter_ledger_export_rows(descriptor, want):
    """流式读取一个结果账本，并保留私有的 password 列。

    只有显式导出接口走这里；分页与 JSONL 视图继续屏蔽 password。
    两种账本都只用 mode=ro 的独立连接，不取得 writer 所有权。
    """
    import sqlite3
    from pathlib import Path
    kind, ledger_path = descriptor
    status_sql, params = _status_sql(want)
    reader = sqlite3.connect(
        Path(ledger_path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
    try:
        if kind == 'byte':
            cursor = reader.execute(
                "SELECT status,payload FROM byte_terminal WHERE kind='valid'" +
                status_sql + ' ORDER BY line_start', list(params))
            for status, payload in cursor:
                try:
                    row = json.loads(payload)
                except (ValueError, TypeError):
                    continue
                row.setdefault('status', status)
                yield row
        else:
            cursor = reader.execute(
                'SELECT payload FROM results WHERE 1=1' + status_sql +
                ' ORDER BY row_id', list(params))
            for (payload,) in cursor:
                try:
                    row = json.loads(payload)
                except (ValueError, TypeError):
                    continue
                yield row
    finally:
        reader.close()


def _iter_ledger_export_accounts(descriptor, want):
    """Read only email/password in SQLite instead of decoding the full payload.

    Result payloads contain diagnostic/device traces and can be many times larger
    than the original account file.  SQLite JSON1 extracts the one private field
    in native code; old runtimes without JSON1 retain the compatible row path.
    """
    import sqlite3
    from pathlib import Path
    kind, ledger_path = descriptor
    status_sql, params = _status_sql(want)
    reader = sqlite3.connect(
        Path(ledger_path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
    try:
        try:
            reader.execute("SELECT json_extract('{\"p\":\"ok\"}','$.p')").fetchone()
        except sqlite3.DatabaseError:
            reader.close()
            for row in _iter_ledger_export_rows(descriptor, want):
                yield (str(row.get('email') or ''),
                       str(row.get('password') or ''))
            return
        if kind == 'byte':
            sql = (
                "SELECT email,CASE WHEN json_valid(payload) "
                "THEN json_extract(payload,'$.password') END "
                "FROM byte_terminal WHERE kind='valid'" + status_sql +
                ' ORDER BY line_start')
        else:
            sql = (
                "SELECT CASE WHEN json_valid(payload) "
                "THEN json_extract(payload,'$.email') END,"
                "CASE WHEN json_valid(payload) "
                "THEN json_extract(payload,'$.password') END "
                "FROM results WHERE 1=1" + status_sql + ' ORDER BY row_id')
        for email, password in reader.execute(sql, list(params)):
            yield (str(email or ''), str(password or ''))
    finally:
        try:
            reader.close()
        except sqlite3.Error:
            pass


def _ledger_status_names(descriptor):
    """返回一个账本里实际存在的分类集合。"""
    import sqlite3
    from pathlib import Path
    kind, ledger_path = descriptor
    try:
        reader = sqlite3.connect(
            Path(ledger_path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
    except sqlite3.DatabaseError:
        return set()
    try:
        if kind == 'byte':
            cursor = reader.execute(
                "SELECT DISTINCT status FROM byte_terminal WHERE kind='valid'")
        else:
            cursor = reader.execute('SELECT DISTINCT status FROM results')
        return {str(value) for (value,) in cursor if value}
    except sqlite3.DatabaseError:
        return set()
    finally:
        reader.close()


def _export_categories(descriptors, want):
    """需要导出的具体分类，顺序稳定。"""
    want = str(want or 'all')
    if want != 'all':
        return [want]
    found = set()
    for descriptor in descriptors:
        found |= _ledger_status_names(descriptor)
    ordered = [status for status in EXPORT_STATUS_ORDER if status in found]
    ordered.extend(sorted(found - set(ordered)))
    return ordered


def _export_account_line(row):
    """一行 账号----密码；缺账号或缺密码的行不出现在账号导出里。"""
    return _export_account_values(row.get('email'), row.get('password'))


def _export_account_values(email, password):
    email = str(email or '').strip()
    password = str(password or '')
    if not email or not password:
        return None
    return email + '----' + password + '\n'


def _export_detail_cells(row):
    detail = row.get('detail') or row.get('error') or row.get('message') or ''
    text = ' '.join(str(detail).split())
    return (str(row.get('email') or ''), str(row.get('password') or ''),
            _export_status_label(row.get('status')), text[:120])


def _export_part_name(status, rows):
    label = re.sub(r'[\\/:*?"<>|\r\n]+', '_', _export_status_label(status))
    label = (label or '未分类')[:40]
    return f'{label}({rows}).txt'


def _read_text(path):
    try:
        with open(path, encoding='utf-8') as handle:
            return handle.read().strip()
    except OSError:
        return ''


def runtime_environment():
    """Return stable interpreter/CPU facts needed for local/remote A/B tests."""
    affinity = None
    try:
        affinity = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        pass
    cpu_model = ''
    cpuinfo = _read_text('/proc/cpuinfo')
    if cpuinfo:
        match = re.search(r'(?im)^(?:model name|hardware)\s*:\s*(.+)$', cpuinfo)
        if match:
            cpu_model = match.group(1).strip()
    cpu_max = _read_text('/sys/fs/cgroup/cpu.max')
    quota_cores = None
    if cpu_max:
        quota, _, period = cpu_max.partition(' ')
        try:
            if quota != 'max':
                quota_cores = round(int(quota) / int(period), 3)
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    try:
        import gmpy2
        gmp_version = gmpy2.version()
    except (ImportError, AttributeError):
        gmp_version = None
    try:
        from fastcheck.protocols.srp_auth import SRP_MATH_BACKEND
    except ImportError:
        SRP_MATH_BACKEND = None
    return {
        'python': platform.python_version(),
        'implementation': platform.python_implementation(),
        'machine': platform.machine(),
        'platform': platform.platform(),
        'cpu_model': cpu_model or platform.processor(),
        'logical_cpus': os.cpu_count(),
        'affinity_cpus': affinity,
        'cgroup_cpu_max': cpu_max or None,
        'quota_cores': quota_cores,
        'gmpy2': gmp_version,
        'srp_backend': SRP_MATH_BACKEND,
        'gil_enabled': (sys._is_gil_enabled()
                        if hasattr(sys, '_is_gil_enabled') else None),
    }


def runtime_benchmark(thread_count=1000, lock_loops=100, srp_loops=100):
    """Synthetic CPU/lock benchmark; it never reads accounts or uses network."""
    thread_count = max(1, min(int(thread_count), 1000))
    lock_loops = max(1, min(int(lock_loops), 1000))

    def lock_trial(factory):
        mutex = factory()
        gate = threading.Event()
        counter = [0]

        def worker():
            gate.wait()
            for _ in range(lock_loops):
                with mutex:
                    counter[0] += 1

        cohort = [threading.Thread(target=worker, daemon=True)
                  for _ in range(thread_count)]
        for thread in cohort:
            thread.start()
        started = time.perf_counter()
        gate.set()
        for thread in cohort:
            thread.join()
        elapsed = max(time.perf_counter() - started, 1e-9)
        return {'operations': counter[0], 'seconds': round(elapsed, 6),
                'operations_per_second': round(counter[0] / elapsed)}

    from fastcheck.protocols.srp_auth import (GrandSlamSRPClient, N, g, i2b,
                                               mod_pow)
    server_public = i2b(mod_pow(g, 123456789, N))
    srp_started = time.perf_counter()
    srp_loops = max(1, min(int(srp_loops), 500))
    for index in range(srp_loops):
        client = GrandSlamSRPClient(f'benchmark-{index}@example.invalid',
                                   'benchmark-password')
        client.process_challenge(b'\x01' * 16, server_public, 1000, 's2k')
    srp_elapsed = max(time.perf_counter() - srp_started, 1e-9)
    return {
        'threading_lock': lock_trial(threading.Lock),
        'semaphore_1': lock_trial(lambda: threading.Semaphore(1)),
        'srp': {'operations': srp_loops, 'seconds': round(srp_elapsed, 6),
                'operations_per_second': round(srp_loops / srp_elapsed, 2),
                'milliseconds_per_operation': round(srp_elapsed * 1000 /
                                                    srp_loops, 3)},
    }


def normalize_api(url):
    """把用户粘贴的接口地址统一成带 {num} 占位符的形式。

    ...&num=1&...          → ...&num={num}&...
    ...&num={num}&...      → 原样
    ...（没有 num 参数）   → 自动补 &num={num}
    """
    url = (url or '').strip()
    if not url:
        return ''
    if '{num}' in url:
        return url
    if NUM_RE.search(url):
        return NUM_RE.sub(r'\1{num}', url)
    return url + ('&' if '?' in url else '?') + 'num={num}'


def mask_api(url):
    """页面展示用：遮掉 password / token 的值。"""
    if not url:
        return ''
    masked = re.sub(r'(?i)(://[^:/@\s]+:)[^@\s]+@', r'\1***@', str(url))
    return re.sub(r'(?i)((?:password|passwd|pwd|token|key)=)[^&\s]+',
                  r'\1***', masked)


def _proxy_config_paths():
    """Return durable proxy config paths, global first and legacy last.

    Windows offline directories are routinely replaced during upgrades, so
    the credential must not live only beside ``web.py``.  ProgramData is the
    machine-global location; LocalAppData is a writable fallback for a
    non-administrator account.  GSA_CONFIG_DIR remains an explicit deployment
    override.  Non-Windows development keeps the historical local path.
    """
    roots = []
    override = os.environ.get('GSA_CONFIG_DIR', '').strip()
    if override:
        roots.append(os.path.abspath(os.path.expandvars(os.path.expanduser(override))))
    if IS_WINDOWS:
        roots.append(os.path.join(
            os.environ.get('PROGRAMDATA') or r'C:\ProgramData', 'IDChecker'))
        local = os.environ.get('LOCALAPPDATA', '').strip()
        if local:
            roots.append(os.path.join(local, 'IDChecker'))
    else:
        roots.append(HERE)
    paths = []
    for root in roots:
        path = os.path.abspath(os.path.join(root, 'secrets.json'))
        if path not in paths:
            paths.append(path)
    legacy = os.path.abspath(os.path.join(HERE, 'secrets.json'))
    if legacy not in paths:
        paths.append(legacy)
    return paths


def _write_global_config(path, updates):
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except FileNotFoundError:
        data = {}
    except json.JSONDecodeError as exc:
        raise ValueError(
            f'secrets.json 格式错误（第 {exc.lineno} 行第 {exc.colno} 列），原文件未修改') from exc
    if not isinstance(data, dict):
        raise ValueError('secrets.json 顶层必须是 JSON 对象，原文件未修改')
    data.update(dict(updates or {}))
    tmp = path + '.tmp'
    descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return path


def _write_proxy_api(path, url):
    return _write_global_config(path, {'proxy_api': url})


def _save_global_config(updates):
    errors = []
    for path in _proxy_config_paths():
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            return _write_global_config(path, updates)
        except ValueError:
            raise
        except OSError as exc:
            errors.append(exc)
    if errors:
        raise errors[-1]
    raise OSError('没有可写的全局配置目录')


def save_api(url):
    """Save the proxy API outside a replaceable Windows package directory."""
    return _save_global_config({'proxy_api': url})


GLOBAL_TASK_DEFAULTS = {
    'total_concurrency': 800, 'core_count': 8,
    'per_ip': 6, 'ip_ttl': 50, 'otp_reuse': 15, 'retry': 2,
    'timeout': 20, 'device_max_uses': 100,
    'verify_web': False, 'anisette_proxy': False, 'debug_mode': False,
}
GLOBAL_TASK_RANGES = {
    'total_concurrency': (1, 16000), 'core_count': (1, 64),
    'per_ip': (1, 50), 'ip_ttl': (10, 600), 'otp_reuse': (0, 50),
    'retry': (0, 5), 'timeout': (3, 120),
    'device_max_uses': (0, 100000),
}


def _normalize_global_task_settings(value):
    value = value if isinstance(value, dict) else {}
    result = dict(GLOBAL_TASK_DEFAULTS)
    for key, (low, high) in GLOBAL_TASK_RANGES.items():
        try:
            number = int(value.get(key, result[key]))
        except (TypeError, ValueError):
            number = result[key]
        result[key] = max(low, min(high, number))
    for key in ('verify_web', 'anisette_proxy', 'debug_mode'):
        raw = value.get(key, result[key])
        result[key] = raw if isinstance(raw, bool) else str(raw).lower() in (
            '1', 'true', 'yes', 'on')
    return result


def global_task_settings(with_path=False):
    paths = _proxy_config_paths()
    for path in paths:
        try:
            with open(path, encoding='utf-8') as handle:
                value = json.load(handle).get('task_defaults')
            if isinstance(value, dict):
                settings = _normalize_global_task_settings(value)
                storage = path
                if IS_WINDOWS and path != paths[0]:
                    try:
                        storage = _save_global_config({'task_defaults': settings})
                    except (OSError, ValueError):
                        storage = path
                return (settings, storage) if with_path else settings
        except (OSError, ValueError, AttributeError):
            continue
    settings = dict(GLOBAL_TASK_DEFAULTS)
    return (settings, paths[0]) if with_path else settings


def save_global_task_settings(value):
    settings = _normalize_global_task_settings(value)
    storage = _save_global_config({'task_defaults': settings})
    return settings, storage


def validate_proxy_api(url, timeout=8.0):
    """Reject supplier error pages before replacing the working credential."""
    target = str(url).replace('{num}', '1')
    try:
        with urllib.request.urlopen(target, timeout=float(timeout)) as response:
            body = response.read(4096).decode('utf-8', 'replace').strip()
    except Exception as exc:                                      # noqa: BLE001
        raise ValueError(f'接口无法访问：{type(exc).__name__}') from exc
    if not re.search(r'(?<!\d)(?:\d{1,3}\.){3}\d{1,3}:\d+(?!\d)', body):
        reason = re.sub(r'(?i)(password|passwd|pwd|token|key)=[^&\s]+',
                        r'\1=***', body[:120])
        raise ValueError(f'供应商未返回代理：{reason or "空响应"}')
    return True


def command_for_log(cmd):
    """Return a shell-readable command with credential-bearing values removed."""
    safe = []
    redact_next = False
    for value in cmd:
        text = str(value)
        if redact_next:
            safe.append('<proxy-api-redacted>')
            redact_next = False
            continue
        safe.append(text)
        if text == '--api':
            redact_next = True
    return shlex.join(safe)


def proxy_api(with_path=False):
    """凭据不进源码：环境变量优先，其次全局和旧版配置文件。"""
    import os as _os
    env = _os.environ.get('GSA_PROXY_API')
    if env:
        return (env, '环境变量 GSA_PROXY_API') if with_path else env
    paths = _proxy_config_paths()
    legacy_conf = _os.path.abspath(_os.path.join(HERE, 'conf.json'))
    if legacy_conf not in paths:
        paths.append(legacy_conf)
    for path in paths:
        try:
            with open(path, encoding='utf-8') as handle:
                value = json.load(handle).get('proxy_api')
            if isinstance(value, str) and '{num}' in value:
                storage = path
                if IS_WINDOWS and path != paths[0]:
                    # One successful read of an old package-local credential
                    # promotes it before that replaceable directory is deleted.
                    try:
                        storage = save_api(value)
                    except (OSError, ValueError):
                        storage = path
                return (value, storage) if with_path else value
        except (OSError, ValueError):
            continue
    empty_path = _proxy_config_paths()[0]
    return ('', empty_path) if with_path else ''
PYTHON = venv_python(HERE)
MAX_THREADS = 2000

STATE = {
    'accounts': DEFAULT_ACCOUNTS,
    'proc': None,
    'threads': 0,
    'limit': 0,
    'started': None,
    'log': os.path.join(HERE, 'data', 'run.log'),
    'pending_accounts': None,
    'take_pending': False,
    'run_out': '',          # 本轮结果文件（每次任务独立，避免和历史混在一起）
    'started_at': 0.0,      # 本轮开始的 epoch 秒
    'total': 0,             # 本轮预期总数，live.json 尚未生成时也可用
    'processes': 1,
    'success_registry': '',
    'cleanup_success': False,
    'detected_stop_reason': '',
    'last_process_exit_code': None,
}
_ACCOUNT_CACHE = {}
_SOURCE_PREPARATION = PreparationService(SOURCE_INDEX_DIR)
_SOURCE_PREP_WORKERS = set()
_SOURCE_PREP_CANCEL = {}
_SOURCE_PREP_WORKERS_LOCK = threading.Lock()
_LOCK = threading.Lock()
PASSWORD = 'mtx123'          # 默认密码，--password 或 GSA_PASSWORD 可改


def _persistent_account_path(path):
    """接受管理上传；本地模式还可直接引用本机 txt。"""
    if not path:
        return None
    real = os.path.realpath(str(path))
    uploads = os.path.realpath(UPLOAD_DIR)
    try:
        in_uploads = os.path.commonpath((real, uploads)) == uploads
    except ValueError:
        in_uploads = False
    if real == os.path.realpath(DEFAULT_ACCOUNTS) or in_uploads:
        return real
    if LOCAL_FILE_ACCESS and os.path.splitext(real)[1].lower() == '.txt':
        return real
    return None


def _use_byte_stream(path):
    """Start immediately when a TXT sparse index is not published yet."""
    if (not path or not os.path.isfile(path)
            or os.path.splitext(str(path))[1].lower() != '.txt'):
        return False
    return _SOURCE_PREPARATION.lookup(path) is None


def _byte_stream_info(path):
    stat = os.stat(path)
    info = {
        'path': os.path.realpath(path), 'name': os.path.basename(path),
        'size': int(stat.st_size), 'total': 0, 'valid_total': 0,
        'format_error': 0, 'source_state': 'ready', 'byte_stream': True,
        'summary': '文件已就绪；点击开始后边读取边验证',
    }
    return info


def _remember_accounts(path):
    """记住最后一次上传，web 服务重启后仍能找到。"""
    path = _persistent_account_path(path)
    if not path or not os.path.isfile(path):
        return
    os.makedirs(os.path.dirname(ACCOUNT_STATE), exist_ok=True)
    tmp = ACCOUNT_STATE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump({'accounts': path}, handle, ensure_ascii=False)
    os.replace(tmp, ACCOUNT_STATE)


def _startup_accounts():
    """优先恢复记住的文件，其次选 uploads 里最新的文件。"""
    try:
        with open(ACCOUNT_STATE, encoding='utf-8') as handle:
            saved = json.load(handle).get('accounts')
        saved = _persistent_account_path(saved)
        if saved and os.path.isfile(saved):
            return saved
    except (OSError, ValueError, AttributeError):
        pass
    try:
        files = [os.path.join(UPLOAD_DIR, name) for name in os.listdir(UPLOAD_DIR)]
        files = [path for path in files if os.path.isfile(path)]
        if files:
            return max(files, key=os.path.getmtime)
    except OSError:
        pass
    return DEFAULT_ACCOUNTS


def _account_file_id(path):
    """Return the opaque browser-facing identifier for a stored account file."""
    real = _persistent_account_path(path)
    if not real:
        return None
    if real == os.path.realpath(DEFAULT_ACCOUNTS):
        return '__default__'
    uploads = os.path.realpath(UPLOAD_DIR)
    try:
        if os.path.commonpath((real, uploads)) != uploads:
            return '__local__'
    except ValueError:
        return '__local__'
    return os.path.basename(real)


def _resolve_account_file_id(file_id):
    """Resolve a history selection without accepting a client-supplied path."""
    file_id = str(file_id or '')
    if file_id == '__default__':
        candidate = os.path.realpath(DEFAULT_ACCOUNTS)
    elif file_id == '__local__' and LOCAL_FILE_ACCESS:
        candidate = (STATE.get('pending_accounts') if STATE.get('take_pending')
                     else STATE.get('accounts'))
        candidate = os.path.realpath(candidate) if candidate else ''
    elif file_id and file_id == os.path.basename(file_id):
        candidate = os.path.realpath(os.path.join(UPLOAD_DIR, file_id))
    else:
        return None
    return candidate if _persistent_account_path(candidate) and os.path.isfile(candidate) else None


def account_file_history():
    """List cached server uploads newest-first without exposing server paths."""
    paths = []
    if os.path.isfile(DEFAULT_ACCOUNTS):
        paths.append(os.path.realpath(DEFAULT_ACCOUNTS))
    try:
        paths.extend(os.path.realpath(os.path.join(UPLOAD_DIR, name))
                     for name in os.listdir(UPLOAD_DIR))
    except OSError:
        pass
    selected = (STATE.get('pending_accounts') if STATE.get('take_pending')
                else STATE.get('accounts'))
    selected = os.path.realpath(selected) if selected else ''
    if (LOCAL_FILE_ACCESS and selected and os.path.isfile(selected)
            and selected not in paths):
        paths.append(selected)
    files = []
    for path in paths:
        if not _persistent_account_path(path) or not os.path.isfile(path):
            continue
        try:
            stat = os.stat(path)
        except OSError:
            continue
        stored_name = os.path.basename(path)
        display_name = re.sub(r'^\d{9,}-', '', stored_name) or stored_name
        file_id = _account_file_id(path)
        files.append({'id': file_id, 'name': display_name,
                      'stored_name': stored_name, 'size': stat.st_size,
                      'uploaded_at': time.strftime('%Y-%m-%d %H:%M:%S',
                                                   time.localtime(stat.st_mtime)),
                      'selected': path == selected,
                      'deletable': file_id not in ('__default__', '__local__')})
    files.sort(key=lambda row: row['uploaded_at'], reverse=True)
    return {'files': files, 'selected': _account_file_id(selected),
            'running': is_running()}


def select_account_file(file_id):
    """Select one cached upload for the next run and persist that choice."""
    if is_running():
        return {'error': '任务运行中，请停止后再切换账号文件'}
    archived_task_id = _archive_current_task_before_source_switch()
    path = _resolve_account_file_id(file_id)
    if not path:
        return {'error': '历史账号文件不存在或已被移除'}
    STATE['accounts'] = path
    STATE['pending_accounts'] = None
    STATE['take_pending'] = False
    _remember_accounts(path)
    info = dict(analyse_accounts(path, wait=False))
    info.update(selected=True, file_id=_account_file_id(path),
                reset_task_view=True, archived_task_id=archived_task_id)
    return info


def select_local_account_path(path):
    """本地 Windows 模式直接引用 txt，不上传、不复制。"""
    if not LOCAL_FILE_ACCESS:
        return {'error': '只有 127.0.0.1 本地启动模式支持直接读取路径'}
    if is_running():
        return {'error': '任务运行中，请停止后再切换账号文件'}
    raw = os.path.expandvars(os.path.expanduser(str(path or '').strip().strip('"')))
    real = os.path.realpath(raw) if raw else ''
    if not real or os.path.splitext(real)[1].lower() != '.txt':
        return {'error': '请输入本机 .txt 账号文件的完整路径'}
    if not os.path.isfile(real):
        return {'error': f'本地文件不存在: {real}'}
    if os.path.getsize(real) > MAX_UPLOAD_BYTES:
        return {'error': f'本地文件过大（上限 {MAX_UPLOAD_GB}GB）'}
    archived_task_id = _archive_current_task_before_source_switch()
    STATE['accounts'] = real
    STATE['pending_accounts'] = None
    STATE['take_pending'] = False
    _remember_accounts(real)
    info = dict(analyse_accounts(real, wait=False))
    info['summary'] = ('文件已就绪；点击开始后边读取边验证'
                       if info.get('preparing') else
                       '文件已就绪；原文件未复制')
    info.update(selected=True, file_id='__local__', local_path=True,
                reset_task_view=True, archived_task_id=archived_task_id)
    return info


def delete_account_files(file_ids):
    """Delete cached uploads as one validated batch and select a fallback once."""
    if is_running():
        return {'error': '任务运行中，请停止后再删除历史文件'}
    if not isinstance(file_ids, (list, tuple)):
        return {'error': '请选择要删除的历史文件'}
    unique_ids = list(dict.fromkeys(str(item or '') for item in file_ids))
    if not unique_ids:
        return {'error': '请选择要删除的历史文件'}

    uploads = os.path.realpath(UPLOAD_DIR)
    paths = []
    for file_id in unique_ids:
        path = _resolve_account_file_id(file_id)
        if not path:
            return {'error': '历史账号文件不存在或已被移除'}
        try:
            is_upload = os.path.commonpath((path, uploads)) == uploads
        except ValueError:
            is_upload = False
        if not is_upload or path == os.path.realpath(DEFAULT_ACCOUNTS):
            return {'error': '系统默认账号文件不能删除'}
        paths.append(path)

    deleted_names = []
    for path in paths:
        try:
            os.remove(path)
        except OSError as exc:
            return {'error': f'删除失败: {exc}'}
        deleted_names.append(re.sub(r'^\d{9,}-', '', os.path.basename(path)))

    selected = (STATE.get('pending_accounts') if STATE.get('take_pending')
                else STATE.get('accounts'))
    if selected and os.path.realpath(selected) in paths:
        try:
            remaining = [os.path.realpath(os.path.join(UPLOAD_DIR, name))
                         for name in os.listdir(UPLOAD_DIR)]
            remaining = [item for item in remaining
                         if _persistent_account_path(item) and os.path.isfile(item)]
        except OSError:
            remaining = []
        fallback = (max(remaining, key=os.path.getmtime) if remaining
                    else os.path.realpath(DEFAULT_ACCOUNTS))
        STATE['accounts'] = fallback
        STATE['pending_accounts'] = None
        STATE['take_pending'] = False
        if os.path.isfile(fallback):
            _remember_accounts(fallback)
        else:
            try:
                os.remove(ACCOUNT_STATE)
            except FileNotFoundError:
                pass

    current = (STATE.get('pending_accounts') if STATE.get('take_pending')
               else STATE.get('accounts')) or DEFAULT_ACCOUNTS
    info = (dict(analyse_accounts(current, wait=False)) if os.path.isfile(current)
            else {'name': '', 'total': 0})
    return {'ok': True, 'deleted': deleted_names, 'deleted_count': len(deleted_names),
            'selected': _account_file_id(current), 'accounts': info}


def delete_account_file(file_id):
    """Compatibility wrapper for deleting one cached upload."""
    result = delete_account_files([file_id])
    if result.get('ok'):
        result['deleted'] = result['deleted'][0]
    return result


def _cookie_token():
    import hashlib
    return hashlib.sha256(('gsa|' + PASSWORD).encode()).hexdigest()[:32]


# ---------------------------------------------------------------- 账号解析
def _analysis_from_prepared(prepared):
    """Translate one bounded source index into the legacy page shape."""
    meta = prepared.metadata
    valid = int(meta.get('total_valid') or 0)
    bad = int(meta.get('format_errors') or 0)
    total = valid + bad
    pw_eq = int(meta.get('password_equals_account') or 0)
    return {
        'path': prepared.source_path,
        'name': os.path.basename(prepared.source_path),
        'total': total,
        'valid_total': valid,
        'format_error': bad,
        'empty_lines': int(meta.get('empty_lines') or 0),
        'oversized_lines': int(meta.get('oversized_lines') or 0),
        'top_domains': list(meta.get('top_domains') or []),
        'password_equals_account': pw_eq,
        'password_equals_ratio': round(pw_eq / total * 100, 1) if total else 0,
        'length_top': list(meta.get('password_lengths') or []),
        'size': int(meta.get('source_size') or 0),
        'source_state': 'ready',
        'stats_approximate': bool(meta.get('stats_approximate')),
        'index_format_version': int(meta.get('index_format_version') or 0),
    }


from gsanode.preparation import PreparationCancelled as _PreparationCancelled


def _source_preparation_worker(path, cancel_event):
    def progress(_done, _total):
        if cancel_event.is_set():
            raise _PreparationCancelled('verification switched to byte streaming')

    try:
        _SOURCE_PREPARATION.prepare(path, progress=progress)
    except Exception:  # durable progress records cancellation separately from failure
        pass
    finally:
        with _SOURCE_PREP_WORKERS_LOCK:
            real = os.path.realpath(path)
            _SOURCE_PREP_WORKERS.discard(real)
            if _SOURCE_PREP_CANCEL.get(real) is cancel_event:
                _SOURCE_PREP_CANCEL.pop(real, None)


def _ensure_source_preparation(path):
    """Schedule at most one in-process worker; the service also locks cross-process."""
    real = os.path.realpath(path)
    if _SOURCE_PREPARATION.lookup(real) is not None:
        return False
    with _SOURCE_PREP_WORKERS_LOCK:
        if real in _SOURCE_PREP_WORKERS:
            return False
        cancel_event = threading.Event()
        _SOURCE_PREP_WORKERS.add(real)
        _SOURCE_PREP_CANCEL[real] = cancel_event
    threading.Thread(target=_source_preparation_worker,
                     args=(real, cancel_event),
                     daemon=True, name='source-preparation').start()
    return True


def _cancel_source_preparation(path):
    """Stop the redundant full scan when validation takes ownership."""
    real = os.path.realpath(path)
    with _SOURCE_PREP_WORKERS_LOCK:
        event = _SOURCE_PREP_CANCEL.get(real)
    if event is None:
        return False
    event.set()
    return True


def analyse_accounts(path, progress=None, wait=True):
    """Reuse a published index, but never start a scan for nonblocking UI reads."""
    if not path or not os.path.exists(path):
        return {'error': f'文件不存在: {path}', 'path': path}
    real = os.path.realpath(path)
    try:
        prepared = _SOURCE_PREPARATION.lookup(real)
        # Nonblocking callers must never inherit a size-dependent full scan.
        # Uploaded files are usable while the background index is still building.
        if prepared is None and wait:
            prepared = _SOURCE_PREPARATION.prepare(real, progress=progress)
        if prepared is not None:
            cache_key = prepared.index_path
            if _ACCOUNT_CACHE.get('index_path') == cache_key:
                return _ACCOUNT_CACHE['data']
            data = _analysis_from_prepared(prepared)
            _ACCOUNT_CACHE.update(index_path=cache_key, data=data)
            return data
        running_byte_stream = (
            is_running() and os.path.realpath(STATE.get('accounts') or '') == real
            and bool(STATE.get('byte_stream')))
        if not running_byte_stream:
            # Upload/selection only makes the source ready.  Full-file reading
            # starts with validation, where each worker process owns a bounded
            # 10k record queue.  This avoids a second reader before Start.
            return _byte_stream_info(real)
        state = _SOURCE_PREPARATION.progress(real) or {}
        partial_valid = int(state.get('valid_total') or 0)
        partial_bad = int(state.get('format_errors') or 0)
        return {
            'path': real, 'name': os.path.basename(real),
            'total': partial_valid + partial_bad,
            'valid_total': partial_valid, 'format_error': partial_bad,
            'physical_lines': int(state.get('physical_lines') or 0),
            'empty_lines': int(state.get('empty_lines') or 0),
            'size': os.path.getsize(real),
            'source_state': 'streaming' if running_byte_stream else 'preparing',
            'preparing': not running_byte_stream,
            'processed': int(state.get('bytes_done') or 0),
            'process_total': int(state.get('bytes_total') or os.path.getsize(real)),
            'preparation_previous_state': state.get('state') or 'queued',
        }
    except OSError as exc:
        return {'error': f'无法读取: {exc}', 'path': real}


def read_live():
    """Return the same resilient state used by the controller internals.

    The browser polls ``/api/live``.  Keeping a second implementation here
    bypassed the stale-live JSONL fallback and made the page look empty while
    the task was still producing results.
    """
    live = live_state()
    try:
        _sync_task_history(live)
    except (OSError, TypeError, ValueError):
        # 历史索引失败不能影响实时进度；下一次轮询会再次尝试。
        pass
    # Workers and the multiprocess parent retain the full histogram to compute
    # exact p50/p90.  The browser only consumes those derived values; sending
    # every latency bucket once per second can grow the poll payload to tens of
    # kilobytes and make a busy dashboard appear frozen.
    live.pop('latency_hist', None)
    return live


def _path_allowed(path):
    """只允许访问当前任务使用的文件，或 data/uploads 下的上传文件。"""
    try:
        real = os.path.realpath(path)
    except OSError:
        return False
    if real == os.path.realpath(STATE['accounts']):
        return True
    uploads = os.path.realpath(UPLOAD_DIR)
    return real.startswith(uploads + os.sep) or real == uploads


def is_running():
    return _active_task_record() is not None


def set_debug_mode(enabled):
    """Toggle full per-result durable detail independently of diagnostics."""
    os.makedirs(os.path.dirname(DEBUG_FLAG), exist_ok=True)
    if bool(enabled):
        temp = DEBUG_FLAG + '.tmp'
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump({'enabled': True, 'enabled_at': time.time()}, handle)
        os.replace(temp, DEBUG_FLAG)
    else:
        try:
            os.remove(DEBUG_FLAG)
        except FileNotFoundError:
            pass
    return {'debug_mode': os.path.isfile(DEBUG_FLAG)}


def diagnostic_capture_state():
    """Return capture/countdown/download state without exposing credentials."""
    running = is_running(); request = {}
    try:
        with open(DIAGNOSTIC_FLAG, encoding='utf-8') as handle:
            request = json.load(handle)
    except (OSError, ValueError, TypeError):
        pass
    deadline = float(request.get('deadline') or 0)
    enabled = running and os.path.isfile(DIAGNOSTIC_FLAG)
    try:
        size = os.path.getsize(DIAGNOSTIC_LOG)
        updated_at = os.path.getmtime(DIAGNOSTIC_LOG)
    except OSError:
        size = 0; updated_at = None
    ready = os.path.isfile(DIAGNOSTIC_RESULT) and size > 0
    return {
        'enabled': enabled, 'running': running, 'ready': ready,
        'duration_seconds': DIAGNOSTIC_DURATION_SECONDS,
        'remaining_seconds': max(0, int(deadline - time.time() + .999)) if enabled else 0,
        'log': 'data/live-diagnostics.jsonl',
        'bytes': size, 'updated_at': updated_at,
    }


def set_diagnostic_capture(enabled, require_running=True):
    """Atomically toggle the parent sampler; disabled is the safe default."""
    enabled = bool(enabled)
    if enabled and require_running and not is_running():
        return {'error': '请先开始验证任务，出现卡顿时再开始诊断',
                **diagnostic_capture_state()}
    os.makedirs(os.path.dirname(DIAGNOSTIC_FLAG), exist_ok=True)
    if enabled:
        for stale in (DIAGNOSTIC_RESULT,):
            try:
                os.remove(stale)
            except FileNotFoundError:
                pass
        now = time.time(); temp = DIAGNOSTIC_FLAG + '.tmp'
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump({'enabled_at': now,
                       'deadline': now + DIAGNOSTIC_DURATION_SECONDS}, handle)
        os.replace(temp, DIAGNOSTIC_FLAG)
    else:
        try:
            os.remove(DIAGNOSTIC_FLAG)
        except FileNotFoundError:
            pass
    return {'ok': True, **diagnostic_capture_state()}


def _pid_start_token(pid):
    """PID identity token; prevents killing an unrelated reused PID."""
    if IS_WINDOWS:
        return windows_pid_start_token(pid)
    try:
        raw = open(f'/proc/{int(pid)}/stat', encoding='utf-8').read()
        return raw.rsplit(') ', 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def _group_alive(pgid):
    if IS_WINDOWS:
        # On Windows the persisted group identifier is the root PID.  psutil
        # provides restart-safe process inspection where killpg is unavailable.
        return windows_process_alive(pgid)
    try:
        os.killpg(int(pgid), 0)
    except (OSError, ValueError):
        return False
    # killpg(..., 0) also succeeds while the group only contains zombies.
    # A persisted task has no Popen handle after the web controller restarts,
    # so waiting for init to reap those zombies made Stop block for the whole
    # grace period.  Linux /proc lets us distinguish a live member from Z.
    if os.path.isdir('/proc'):
        return _linux_group_has_live_member(pgid)
    return True


def _linux_group_has_live_member(pgid, proc_root='/proc'):
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return True
    for name in entries:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, name, 'stat'),
                      encoding='utf-8') as handle:
                raw = handle.read()
            fields = raw.rsplit(') ', 1)[1].split()
            state, group = fields[0], int(fields[2])
        except (OSError, ValueError, IndexError):
            continue
        if group == int(pgid) and state != 'Z':
            return True
    return False


def _read_task_record():
    try:
        with open(TASK_STATE, encoding='utf-8') as handle:
            record = json.load(handle)
        return record if isinstance(record, dict) else None
    except (OSError, ValueError):
        return None


def _write_task_record(record):
    os.makedirs(os.path.dirname(TASK_STATE), exist_ok=True)
    tmp = TASK_STATE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(record, handle, ensure_ascii=False)
    os.replace(tmp, TASK_STATE)


def _clear_task_record():
    try:
        os.remove(TASK_STATE)
    except OSError:
        pass


def _active_task_record():
    """Return the live task even after this web controller was restarted."""
    proc = STATE.get('proc')
    if proc is not None:
        exit_code = proc.poll()
        if exit_code is None:
            record = _read_task_record() or {'pid': proc.pid, 'pgid': proc.pid}
            return record
        STATE['last_process_exit_code'] = int(exit_code)
        if int(exit_code) != 0:
            STATE['detected_stop_reason'] = 'child_exit'
    record = _read_task_record()
    if not record:
        return None
    try:
        pid, pgid = int(record['pid']), int(record['pgid'])
    except (KeyError, TypeError, ValueError):
        _clear_task_record()
        return None
    # Hydrate cleanup provenance before testing liveness.  A controller that
    # restarts after workers exit still needs the exact source/registry pair.
    for key in ('accounts', 'threads', 'limit', 'total', 'processes',
                'started', 'started_at', 'run_out', 'success_registry',
                'cleanup_success'):
        if key in record:
            STATE[key] = record[key]
    if pid <= 1 or pgid <= 1 or not _group_alive(pgid):
        if not STATE.get('detected_stop_reason'):
            # No in-memory Popen means the controller restarted and found only
            # a stale task record.  Do not invent an exit code or blame load.
            STATE['detected_stop_reason'] = (
                'previous_run_interrupted' if proc is None else 'process_exited')
        _mark_task_resumable(record, STATE['detected_stop_reason'])
        _clear_task_record()
        return None
    expected = record.get('pid_start')
    actual = _pid_start_token(pid)
    if expected and actual and expected != actual:
        STATE['detected_stop_reason'] = 'previous_run_interrupted'
        _mark_task_resumable(record, STATE['detected_stop_reason'])
        _clear_task_record()
        return None
    return record


def _running_pid():
    record = _active_task_record()
    return int(record['pid']) if record else None


_PROCESS_CPU = {'pid': None, 'at': None, 'seconds': None, 'cores': None}
_PROCESS_CPU_LOCK = threading.Lock()


def _parse_cpu_time(value):
    """Parse ``ps -o time=`` (MM:SS.xx or HH:MM:SS.xx) into seconds."""
    parts = str(value or '').strip().split(':')
    try:
        if len(parts) == 2:
            return float(parts[0]) * 60 + float(parts[1])
        if len(parts) == 3:
            return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
    except ValueError:
        pass
    return None


def _process_cpu_seconds(pid):
    """Read cumulative CPU time for another process without extra packages."""
    pid = int(pid)
    if os.path.isdir('/proc'):
        try:
            raw = open(f'/proc/{pid}/stat', encoding='utf-8').read()
            fields = raw.rsplit(') ', 1)[1].split()
            ticks = float(os.sysconf('SC_CLK_TCK'))
            return (float(fields[11]) + float(fields[12])) / ticks
        except (OSError, ValueError, IndexError):
            return None
    if os.name == 'posix':
        try:
            result = subprocess.run(
                ['ps', '-p', str(pid), '-o', 'time='], capture_output=True,
                text=True, timeout=0.5, check=False)
            return _parse_cpu_time(result.stdout) if result.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None
    return None


def _process_group_cpu_seconds(pgid):
    """Sum CPU time for every live member of the task process tree/group."""
    if IS_WINDOWS:
        return windows_process_tree_cpu_seconds(pgid)
    if not os.path.isdir('/proc'):
        return None
    ticks = float(os.sysconf('SC_CLK_TCK'))
    total = 0.0
    found = False
    try:
        entries = os.listdir('/proc')
    except OSError:
        return None
    for name in entries:
        if not name.isdigit():
            continue
        try:
            raw = open(f'/proc/{name}/stat', encoding='utf-8').read()
            fields = raw.rsplit(') ', 1)[1].split()
            if int(fields[2]) != int(pgid):
                continue
            total += (float(fields[11]) + float(fields[12])) / ticks
            found = True
        except (OSError, ValueError, IndexError):
            continue
    return total if found else None


def _process_cpu_now(pid, pgid=None):
    """Return rolling cores for the whole task process group when available."""
    now = time.monotonic()
    identity = int(pgid or pid)
    with _PROCESS_CPU_LOCK:
        if _PROCESS_CPU['pid'] == identity and _PROCESS_CPU['at'] is not None \
                and now - _PROCESS_CPU['at'] < 0.75:
            return _PROCESS_CPU['cores']
        seconds = (_process_group_cpu_seconds(pgid) if pgid is not None
                   else _process_cpu_seconds(pid))
        if seconds is None and pgid is not None:
            seconds = _process_cpu_seconds(pid)
        if seconds is None:
            return None
        cores = None
        if (_PROCESS_CPU['pid'] == identity and _PROCESS_CPU['at'] is not None
                and now > _PROCESS_CPU['at'] and seconds >= _PROCESS_CPU['seconds']):
            cores = (seconds - _PROCESS_CPU['seconds']) / (now - _PROCESS_CPU['at'])
        _PROCESS_CPU.update(pid=identity, at=now, seconds=seconds, cores=cores)
        return cores


_LIVE_CACHE = {'at': 0.0, 'data': None}
_LIVE_STATE_LOCK = threading.Lock()
_RESULT_PROGRESS = {}
_RESULT_PROGRESS_LOCK = threading.Lock()
_RESULT_RECENT_LIMIT = 500
_OTHER_RESULT_STATUSES = frozenset(OTHER_RESULT_STATUSES)
_RESULT_QUERY_CACHE = collections.OrderedDict()
_RESULT_QUERY_LOCK = threading.Lock()
_RESULT_QUERY_CACHE_LIMIT = 4
_RESULT_PREVIEW_ROWS = 100
_RESULT_PREVIEW_TIMEOUT = 2.0
_RESULT_PREVIEW_VM_STEPS = 200_000
_RESULT_PREVIEW_SLOTS = threading.BoundedSemaphore(4)


def _ledger_path(result_path):
    return str(result_path) + '.ledger.sqlite3'


def _byte_ledger_path(result_path):
    return str(result_path) + '.byte-ledger.sqlite3'


def _resolve_result_ledger(result_path):
    """Return one unambiguous durable result source without opening a writer."""
    dense = _ledger_path(result_path)
    byte = _byte_ledger_path(result_path)
    found = [('dense', dense)] if os.path.isfile(dense) else []
    if os.path.isfile(byte):
        found.append(('byte', byte))
    if len(found) > 1:
        raise RuntimeError('结果索引冲突：同时存在 dense 和 byte ledger')
    return found[0] if found else None


def _status_sql(want):
    want = str(want or 'all')
    if want == 'all':
        return '', []
    if want == 'other':
        return ' AND ' + OTHER_STATUS_SQL, list(OTHER_RESULT_STATUSES)
    return ' AND status=?', [want]


def _ledger_revision(path):
    """WAL appends can change visible results without touching the main file."""
    parts = []
    for name in (str(path), str(path) + '-wal'):
        try:
            item = os.stat(name)
            parts.append(f'{item.st_dev}:{item.st_ino}:{item.st_mtime_ns}:'
                         f'{item.st_ctime_ns}:{item.st_size}')
        except FileNotFoundError:
            parts.append('missing')
    return ':'.join(parts)


def _byte_summary_total(db, want):
    """Use the writer's transactionally maintained counters, never a UI cache."""
    import sqlite3
    try:
        meta = dict(db.execute(
            "SELECT key,value FROM byte_meta WHERE key IN ('schema','state')"))
        if meta.get('schema') != '3':
            return None
        state = json.loads(meta['state'])
        total = state['durable_valid_terminal']
        counts = state['status_counts']
        if (type(total) is not int or total < 0 or not isinstance(counts, dict)
                or len(counts) > 64
                or any(type(value) is not int or value < 0 for value in counts.values())
                or sum(counts.values()) != total):
            return None
        if want in ('', 'all'):
            return total
        if want == 'other':
            return sum(counts.get(status, 0) for status in OTHER_RESULT_STATUSES)
        return counts.get(want, 0)
    except (sqlite3.DatabaseError, KeyError, TypeError, ValueError):
        # Old/missing metadata must not silently become an empty result set.
        return None


def _byte_result_page_existing(path, want, query, limit, skip, known_total=None):
    """Short read-only transaction; no table count for ordinary status polling."""
    import sqlite3
    from pathlib import Path
    limit, skip = max(0, min(500, int(limit))), max(0, int(skip))
    status_sql, params = _status_sql(want)
    query = str(query or '').strip()
    query_sql = ''
    if query:
        email_sql, email_params, _ = email_query_sql(query)
        query_sql = ' AND ' + email_sql
        params.extend(email_params)
    where = " WHERE kind='valid'" + status_sql + query_sql
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro',
                         uri=True, timeout=1)
    try:
        db.execute('BEGIN')
        total = known_total
        if total is None and not query:
            total = _byte_summary_total(db, want)
        if total is None:
            total = db.execute('SELECT COUNT(*) FROM byte_terminal' + where,
                               params).fetchone()[0]
        rows = (db.execute(
            'SELECT line_start,status,email,payload FROM byte_terminal' + where +
            ' ORDER BY line_start DESC LIMIT ? OFFSET ?',
            (*params, limit, skip)).fetchall() if limit else [])
        revision = 'byte:' + _ledger_revision(path)
    finally:
        db.close()
    public = []
    for offset, status, email, payload in rows:
        value = json.loads(payload)
        value.setdefault('line_start_offset', offset)
        value.setdefault('status', status)
        value.setdefault('email', email)
        public.append(value)
    return {'total': int(total), 'rows': public, 'skip': skip, 'limit': limit,
            'revision': revision}


def _dense_result_page_existing(path, want, query, limit, skip, known_total=None):
    """Read a dense ledger through a genuinely read-only SQLite connection."""
    import sqlite3
    from pathlib import Path
    status_sql, params = _status_sql(want)
    query = str(query or '').strip()
    query_sql = ''
    if query:
        email_sql, email_params, _ = email_query_sql(query)
        query_sql = ' AND ' + email_sql
        params.extend(email_params)
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro',
                         uri=True, timeout=1)
    try:
        db.execute('BEGIN')
        total = known_total
        if total is None:
            total = db.execute(
                'SELECT COUNT(*) FROM results WHERE 1=1' + status_sql + query_sql,
                params).fetchone()[0]
        rows = db.execute(
            'SELECT row_id,status,email,payload FROM results WHERE 1=1' +
            status_sql + query_sql +
            ' ORDER BY row_id DESC LIMIT ? OFFSET ?',
            (*params, int(limit), int(skip))).fetchall()
    finally:
        db.close()
    public = []
    for row_id, status, email, payload in rows:
        value = json.loads(payload)
        # 列表要能直接核对 账号----密码，因此保留私有 password 列。
        value.setdefault('source_row_id', row_id)
        value.setdefault('status', status)
        value.setdefault('email', email)
        public.append(value)
    return {'total': int(total), 'rows': public,
            'revision': 'dense:' + _ledger_revision(path)}


def _result_ledger_page(descriptor, want, query, limit, skip, known_total=None):
    kind, path = descriptor
    reader = (_dense_result_page_existing if kind == 'dense'
              else _byte_result_page_existing)
    return reader(path, want, query, limit, skip, known_total=known_total)


def _ledger_result_page(paths, want, query, limit, page):
    """Page dense and byte ledgers through bounded read-only projections."""
    descriptors = [_resolve_result_ledger(path) for path in paths]
    if any(item is None for item in descriptors):
        raise RuntimeError('结果索引未就绪')
    snapshots = [_result_ledger_page(item, want, query, 0, 0)
                 for item in descriptors]
    counts = [snapshot['total'] for snapshot in snapshots]
    total = sum(counts)
    pages = max(1, (total + limit - 1) // limit)
    page = min(max(1, int(page)), pages)
    skip = (page - 1) * limit
    rows = []
    for descriptor, count in zip(descriptors, counts):
        if skip >= count:
            skip -= count
            continue
        take = min(limit - len(rows), count - skip)
        if take > 0:
            rows.extend(_result_ledger_page(
                descriptor, want, query, take, skip, known_total=count)['rows'])
        skip = 0
        if len(rows) >= limit:
            break
    return {
        'total': total, 'rows': rows, 'status': want, 'query': query,
        'revision': '|'.join(item['revision'] for item in snapshots),
        'incremental': True, 'page': page, 'pages': pages,
        'has_prev': page > 1, 'has_next': page < pages, 'ledger': True,
    }


def _read_result_preview(descriptor, want, query, take, budget):
    """Read at most take rows; required indexes fail closed instead of scanning."""
    import sqlite3
    from pathlib import Path
    kind, path = descriptor
    byte = kind == 'byte'
    table, key = ('byte_terminal', 'line_start') if byte else ('results', 'row_id')
    base = f'SELECT {key},status,email,payload FROM {table}'
    queries = []
    if query:
        # This is a schema contract, not an optional optimizer hint: an old
        # database missing this index must be rebuilt offline, never scanned here.
        index = 'byte_terminal_email' if byte else 'results_email_nocase'
        where = "kind='valid' AND " if byte else ''
        status_sql, params = _status_sql(want)
        sql = (base + f' INDEXED BY {index} WHERE ' + where +
               'email=? COLLATE NOCASE' + status_sql +
               f' ORDER BY {key} DESC LIMIT ?')
        queries.append((sql, [query, *params, take]))
    elif want in ('', 'all'):
        if byte:
            # The existing partial index contains only JSONL-producing rows.
            # Invalid/empty physical lines cannot force an unbounded tail scan.
            sql = (base + ' INDEXED BY byte_terminal_location '
                   'WHERE json_start IS NOT NULL ORDER BY json_start DESC LIMIT ?')
        else:
            sql = base + ' ORDER BY row_id DESC LIMIT ?'
        queries.append((sql, [take]))
    else:
        # Separate indexed top-K queries avoid sorting all members of an IN group.
        statuses = OTHER_RESULT_STATUSES if want == 'other' else (want,)
        index = 'byte_terminal_status' if byte else 'results_status_row'
        where = "kind='valid' AND " if byte else ''
        for status in statuses:
            queries.append((base + f' INDEXED BY {index} WHERE ' + where +
                            f'status=? ORDER BY {key} DESC LIMIT ?', [status, take]))
    remaining = budget['deadline'] - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('结果查询已达到时间上限，请缩小查询范围')
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro',
                         uri=True, timeout=min(0.25, remaining))
    def progress():
        budget['steps'] -= 1000
        return int(budget['steps'] <= 0 or time.monotonic() >= budget['deadline'])
    try:
        db.set_progress_handler(progress, 1000)
        db.execute('BEGIN')
        rows = []
        for sql, params in queries:
            rows.extend(db.execute(sql, params).fetchall())
        if len(queries) > 1:
            rows.sort(key=lambda row: row[0], reverse=True)
        rows = rows[:take]
        revision = kind + ':' + _ledger_revision(path)
    finally:
        db.close()
    public = []
    for row_id, status, email, payload in rows:
        value = json.loads(payload)
        value.setdefault('line_start_offset' if byte else 'source_row_id', row_id)
        value.setdefault('status', status)
        value.setdefault('email', email)
        public.append(value)
    return public, revision


def _bounded_result_preview(paths, want, query, limit=100):
    """Bound browser work independently of result count; never COUNT or OFFSET."""
    import sqlite3
    limit = max(1, min(_RESULT_PREVIEW_ROWS, int(limit)))
    response = {'preview': True, 'total': None, 'shown': 0, 'rows': [],
                'status': want, 'query': query, 'page': 1, 'pages': 1,
                'has_prev': False, 'has_next': False, 'has_more': False,
                'limit': limit, 'revision': 'empty', 'incremental': True}
    if query and (len(query) > 254 or not email_query_sql(query)[2]):
        return dict(response, error='请输入完整邮箱；大结果查询不支持模糊扫描',
                    error_code='exact_email_required')
    if not _RESULT_PREVIEW_SLOTS.acquire(blocking=False):
        return dict(response, error='结果查询繁忙，请稍后重试', error_code='query_busy')
    try:
        budget = {'deadline': time.monotonic() + _RESULT_PREVIEW_TIMEOUT,
                  'steps': _RESULT_PREVIEW_VM_STEPS}
        rows, revisions = [], []
        for path in paths:
            descriptor = _resolve_result_ledger(path)
            if descriptor is None:
                return dict(response, error='结果索引未就绪；不会扫描原始结果文件',
                            error_code='index_required')
            values, revision = _read_result_preview(
                descriptor, want, query, limit + 1 - len(rows), budget)
            rows.extend(values)
            revisions.append(revision)
            if len(rows) > limit:
                break
        response.update(rows=rows[:limit], shown=min(limit, len(rows)),
                        has_more=len(rows) > limit, revision='|'.join(revisions))
        return response
    except TimeoutError as exc:
        return dict(response, error=str(exc), error_code='query_budget')
    except sqlite3.DatabaseError as exc:
        missing = 'no such' in str(exc).lower() or 'no query solution' in str(exc).lower()
        message = ('结果查询索引缺失或尚未就绪，请离线检查索引' if missing else
                   '结果查询暂不可用或超过资源上限，请缩小筛选范围后重试')
        return dict(response, error=message,
                    error_code='index_required' if missing else 'query_budget')
    except RuntimeError as exc:
        return dict(response, error=str(exc), error_code='index_conflict')
    finally:
        _RESULT_PREVIEW_SLOTS.release()


def _result_progress(path, *, build_index=True):
    """增量统计 JSONL，并保留状态分布与最近结果。

    高并发工作线程可能让 live writer 长时间抢不到状态锁；结果文件
    仍在持续追加。这里只读上次 offset 之后的字节，避免每次刷新都重扫
    整个大文件。实时面板只需要统计与最近 12 条；仅旧版 JSONL 的显式
    分页/搜索才建立完整偏移索引，避免每条结果都增加常驻面板内存。
    """
    if not path:
        return {'done': 0, 'by_status': {}, 'recent': []}
    try:
        stat = os.stat(path)
        key = (os.path.realpath(path), stat.st_dev, stat.st_ino)
    except OSError:
        return {'done': 0, 'by_status': {}, 'recent': []}
    cache_key = os.path.realpath(path)
    with _RESULT_PROGRESS_LOCK:
        state = _RESULT_PROGRESS.get(cache_key)
        if (state is None or state['key'] != key or stat.st_size < state['offset']
                or (build_index and not state.get('indexed', True))):
            state = {'key': key, 'offset': 0, 'done': 0, 'tail': b'',
                     'indexed': bool(build_index),
                     'by_status': {}, 'recent': collections.deque(maxlen=12),
                     'offsets': array.array('Q'), 'offsets_by_status': {},
                     'offsets_other': array.array('Q'),
                     'recent_all': collections.deque(
                         maxlen=_RESULT_RECENT_LIMIT if build_index else 0),
                     'recent_by_status': {},
                     'recent_other': collections.deque(
                         maxlen=_RESULT_RECENT_LIMIT if build_index else 0)}
            _RESULT_PROGRESS[cache_key] = state
        try:
            with open(path, 'rb') as handle:
                handle.seek(state['offset'])
                data = state['tail']
                cursor = state['offset'] - len(state['tail'])
                # Stop at the observed EOF even if writers keep appending.
                remaining = max(0, stat.st_size - state['offset'])
                while remaining:
                    chunk = handle.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    data += chunk
                    lines = data.split(b'\n')
                    data = lines.pop()
                    for raw in lines:
                        row_offset = cursor
                        cursor += len(raw) + 1
                        if not raw.strip():
                            continue
                        try:
                            row = json.loads(raw.decode('utf-8', 'replace'))
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(row, dict):
                            continue
                        state['done'] += 1
                        status = str(row.get('status') or 'unknown')
                        by_status = state['by_status']
                        by_status[status] = by_status.get(status, 0) + 1
                        state['recent'].append(row)
                        if state['indexed']:
                            state['offsets'].append(row_offset)
                            status_offsets = state['offsets_by_status'].setdefault(
                                status, array.array('Q'))
                            status_offsets.append(row_offset)
                            state['recent_all'].append(row)
                            status_rows = state['recent_by_status'].setdefault(
                                status, collections.deque(maxlen=_RESULT_RECENT_LIMIT))
                            status_rows.append(row)
                            if status in _OTHER_RESULT_STATUSES:
                                state['recent_other'].append(row)
                                state['offsets_other'].append(row_offset)
                state['offset'] = handle.tell()
                state['tail'] = data
        except OSError:
            pass
        return {'done': state['done'],
                'by_status': dict(state['by_status']),
                'recent': list(state['recent'])}


def _indexed_result_snapshot(path, want, limit, skip=0):
    """Return an O(appended-bytes) status snapshot for one JSONL file.

    ``_result_progress`` advances the cached byte offset.  This function then
    reads only bounded deques, so refreshing a status filter costs the same for
    a ten-thousand-row task and a multi-million-row task when no new rows were
    appended.
    """
    _result_progress(path)
    cache_key = os.path.realpath(path)
    with _RESULT_PROGRESS_LOCK:
        state = _RESULT_PROGRESS.get(cache_key)
        if state is None:
            return {'total': 0, 'rows': [], 'revision': 'missing'}
        if want in ('', 'all'):
            total = state['done']
            rows = state['recent_all']
            offsets = state['offsets']
        elif want == 'other':
            total = sum(state['by_status'].get(status, 0)
                        for status in _OTHER_RESULT_STATUSES)
            rows = state['recent_other']
            offsets = state['offsets_other']
        else:
            total = state['by_status'].get(want, 0)
            rows = state['recent_by_status'].get(want, ())
            offsets = state['offsets_by_status'].get(want, ())
        key = state['key']
        revision = f'{key[1]}:{key[2]}:{state["offset"]}:{state["done"]}'
        if skip or limit > _RESULT_RECENT_LIMIT:
            end = max(0, len(offsets) - max(0, int(skip)))
            begin = max(0, end - max(0, int(limit)))
            selected = list(reversed(offsets[begin:end]))
        elif limit:
            selected = None
            cached_rows = list(reversed(list(rows)[-limit:]))
        else:
            selected, cached_rows = [], []
    if selected is not None:
        cached_rows = []
        try:
            with open(path, 'rb') as handle:
                for position in selected:
                    handle.seek(position)
                    raw = handle.readline()
                    try:
                        row = json.loads(raw.decode('utf-8', 'replace'))
                    except (ValueError, TypeError):
                        continue
                    if isinstance(row, dict):
                        cached_rows.append(row)
        except OSError:
            cached_rows = []
    return {'total': int(total), 'rows': cached_rows, 'revision': revision}


def _query_result_snapshot(path, want, query, limit, skip=0):
    """Index one explicit account query and return a bounded result page.

    Account searches are user-triggered rather than polled.  The first search
    scans the file once and stores only matching 64-bit byte offsets.  Page
    switches then seek at most ``limit`` rows, while a later repeat scans only
    offsets appended since the previous search.  The small LRU prevents broad
    searches across million-row files from growing memory without bound.
    """
    _result_progress(path)
    cache_path = os.path.realpath(path)
    with _RESULT_PROGRESS_LOCK:
        progress = _RESULT_PROGRESS.get(cache_path)
        if progress is None:
            return {'total': 0, 'rows': [], 'revision': 'missing'}
        generation = progress['key']
        indexed_total = len(progress['offsets'])
        revision = (f'{generation[1]}:{generation[2]}:'
                    f'{progress["offset"]}:{progress["done"]}')

    cache_key = (cache_path, str(want or 'all'), str(query or '').casefold())
    with _RESULT_QUERY_LOCK:
        cached = _RESULT_QUERY_CACHE.pop(cache_key, None)
        if (cached is None or cached['generation'] != generation or
                cached['indexed'] > indexed_total):
            cached = {'generation': generation, 'indexed': 0,
                      'offsets': array.array('Q')}

        start = cached['indexed']
        if start < indexed_total:
            with _RESULT_PROGRESS_LOCK:
                progress = _RESULT_PROGRESS.get(cache_path)
                positions = (array.array('Q', progress['offsets'][start:indexed_total])
                             if progress is not None else array.array('Q'))
            try:
                with open(path, 'rb') as handle:
                    for position in positions:
                        handle.seek(position)
                        raw = handle.readline()
                        try:
                            row = json.loads(raw.decode('utf-8', 'replace'))
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(row, dict):
                            continue
                        status = str(row.get('status') or '')
                        email = str(row.get('email') or '')
                        if cache_key[2] not in email.casefold():
                            continue
                        if want == 'other':
                            if status not in _OTHER_RESULT_STATUSES:
                                continue
                        elif want not in ('', 'all') and status != want:
                            continue
                        cached['offsets'].append(position)
            except OSError:
                pass
            cached['indexed'] = indexed_total

        _RESULT_QUERY_CACHE[cache_key] = cached
        _RESULT_QUERY_CACHE.move_to_end(cache_key)
        while len(_RESULT_QUERY_CACHE) > _RESULT_QUERY_CACHE_LIMIT:
            _RESULT_QUERY_CACHE.popitem(last=False)
        total = len(cached['offsets'])
        end = max(0, total - max(0, int(skip)))
        begin = max(0, end - max(0, int(limit)))
        selected = list(reversed(cached['offsets'][begin:end]))

    rows = []
    try:
        with open(path, 'rb') as handle:
            for position in selected:
                handle.seek(position)
                raw = handle.readline()
                try:
                    row = json.loads(raw.decode('utf-8', 'replace'))
                except (ValueError, TypeError):
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        rows = []
    return {'total': total, 'rows': rows,
            'revision': f'{revision}:q{cached["indexed"]}:{total}'}


def _validated_result_paths(values):
    """Return existing JSONL files below data/, preserving input order."""
    data_root = os.path.realpath(os.path.join(HERE, 'data'))
    out = []
    for value in values or ():
        path = os.path.realpath(str(value or ''))
        if (not path.endswith('.jsonl') or
                not path.startswith(data_root + os.sep) or
                not os.path.isfile(path) or path in out):
            continue
        out.append(path)
    return out


_TASK_ID_RE = re.compile(r'^run-(\d+)$')
_TASK_HISTORY_LOCK = threading.Lock()
_TASK_HISTORY_CACHE = {'task_id': '', 'signature': None, 'written_at': 0.0}


def _task_id_from_output(path):
    """Return the opaque run id used by the browser, never a filesystem path."""
    name = os.path.basename(str(path or ''))
    match = re.fullmatch(r'(run-\d+)(?:-p\d+)?\.jsonl', name)
    return match.group(1) if match else ''


def _task_history_path(task_id):
    task_id = str(task_id or '')
    if not _TASK_ID_RE.fullmatch(task_id):
        return None
    return os.path.join(TASK_HISTORY_DIR, task_id + '.json')


def _task_run_dir(task_id):
    """Return the owned directory for one validated task id."""
    task_id = str(task_id or '')
    if not _TASK_ID_RE.fullmatch(task_id):
        return None
    return os.path.join(TASK_RUNS_DIR, task_id)


def _resume_manifest_path(task_id):
    directory = _task_run_dir(task_id)
    return os.path.join(directory, 'resume-manifest.json') if directory else None


def _source_identity(path):
    """Small immutable-source identity used before reopening durable ledgers."""
    real = os.path.realpath(str(path or ''))
    stat = os.stat(real)
    return {'path': real, 'size': int(stat.st_size),
            'mtime_ns': int(stat.st_mtime_ns)}


def _write_resume_manifest(record):
    task_id = str((record or {}).get('id') or '')
    path = _resume_manifest_path(task_id)
    if not path:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    value = dict(record or {}, schema_version=1, updated_at=time.time())
    temporary = path + f'.tmp-{os.getpid()}-{threading.get_ident()}'
    with open(temporary, 'w', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, separators=(',', ':'))
    os.replace(temporary, path)
    return True


def _resume_runtime_summary(record):
    """Read bounded per-process stop facts; SQLite remains the source of truth."""
    processes = max(1, int((record or {}).get('processes') or 1))
    rows, unknown = [], 0
    for index in range(processes):
        # Every resumable byte-stream task is launched through run_mp, even
        # with one shard.  Its durable checkpoint lives in live-p0.json;
        # live.json is only the merged dashboard and omits that checkpoint.
        path = os.path.join(HERE, 'data', f'live-p{index}.json')
        try:
            with open(path, encoding='utf-8') as handle:
                payload = json.load(handle)
        except (OSError, ValueError, TypeError):
            payload = {}
        checkpoint = dict(payload.get('checkpoint') or {})
        scheduler = dict(payload.get('scheduler') or {})
        admitted = max(0, int(scheduler.get('admitted') or 0))
        unknown += admitted
        rows.append({
            'process': index, 'next_safe_offset': int(
                checkpoint.get('next_safe_offset') or 0),
            'durable_valid_terminal': int(
                checkpoint.get('durable_valid_terminal') or 0),
            'durable_skipped_terminal': int(
                checkpoint.get('durable_skipped_terminal') or 0),
            'shard_done': bool(checkpoint.get('shard_done')),
            'unknown_inflight': admitted,
        })
    return {'unknown_inflight': unknown, 'checkpoints': rows}


def _task_can_resume(record):
    if not isinstance(record, dict) or not record.get('byte_stream'):
        return False, '只有字节流任务支持继续运行'
    if str(record.get('status') or '') == 'complete':
        return False, '任务已经完成'
    accounts = str(record.get('accounts') or '')
    try:
        current = _source_identity(accounts)
    except OSError:
        return False, '源文件不存在'
    expected = record.get('source_identity') or {}
    if any(current.get(key) != expected.get(key)
           for key in ('path', 'size', 'mtime_ns')):
        return False, '源文件已变化，不能继续旧任务'
    run_out = str(record.get('run_out') or '')
    plan = str(record.get('byte_plan') or (run_out[:-6] + '.byte-plan.json'
               if run_out.endswith('.jsonl') else ''))
    if not run_out or not plan:
        return False, '恢复计划路径缺失'
    # An immediate stop can happen before run_mp publishes the plan.  The
    # planner is deterministic for the verified source identity and original
    # settings, so run_mp --resume safely recreates a missing plan.  Existing
    # ledgers still validate the regenerated fixed_plan_id on open.
    if os.path.exists(plan) and not os.path.isfile(plan):
        return False, '恢复计划路径无效'
    return True, ''


def _mark_task_resumable(task_record, reason='process_exited', *, forced=False):
    run_out = str((task_record or {}).get('run_out') or STATE.get('run_out') or '')
    task_id = _task_id_from_output(run_out)
    if not task_id:
        return None
    history = _read_task_history_record(task_id) or {}
    history.update({key: value for key, value in dict(task_record or {}).items()
                    if key not in ('pid', 'pgid', 'pid_start')})
    history.setdefault('id', task_id)
    history.setdefault('run_out', run_out)
    try:
        with open(LIVE, encoding='utf-8') as handle:
            final_live = json.load(handle)
    except (OSError, ValueError, TypeError):
        final_live = {}
    if (final_live.get('finished') and
            str(final_live.get('status') or '') == 'complete'):
        history.update(updated_at=time.time(), status='complete', resumable=False,
                       done=int(final_live.get('done') or history.get('done') or 0),
                       total=int(final_live.get('total') or history.get('total') or 0),
                       stop_reason='completed', stop_message='任务正常完成',
                       unknown_inflight=0)
        _write_task_history_record(history)
        _write_resume_manifest(history)
        return history
    resumable, blocked = _task_can_resume(history)
    summary = _resume_runtime_summary(history)
    paused = str(reason or '') == 'paused'
    history.update(
        updated_at=time.time(), stopped_at=time.time(),
        status=('paused' if paused and resumable else
                'resumable' if resumable else 'blocked_source_changed'),
        resumable=resumable, resume_blocked_reason=blocked,
        stop_reason='forced_kill' if forced else str(reason or 'process_exited'),
        stop_message=stop_reason_message(reason, forced=forced),
        unknown_inflight=summary['unknown_inflight'],
        checkpoints=summary['checkpoints'])
    _write_task_history_record(history)
    _write_resume_manifest(history)
    return history


def _allocate_task_output():
    """Create one collision-free task directory and return its JSONL output."""
    os.makedirs(TASK_RUNS_DIR, exist_ok=True)
    stamp = int(time.time() * 1000)
    while True:
        task_id = f'run-{stamp}'
        task_dir = _task_run_dir(task_id)
        try:
            os.mkdir(task_dir)
            return os.path.join(task_dir, task_id + '.jsonl')
        except FileExistsError:
            stamp += 1


def _task_result_sources(task_id):
    """Resolve new directory-based and legacy flat results for one task."""
    import glob
    task_id = str(task_id or '')
    if not _TASK_ID_RE.fullmatch(task_id):
        return []
    data_dir = os.path.join(HERE, 'data')
    values = []
    for directory in (_task_run_dir(task_id), data_dir):
        if not directory:
            continue
        exact = os.path.join(directory, task_id + '.jsonl')
        if os.path.isfile(exact):
            values.append(exact)
        children = []
        for value in glob.glob(os.path.join(directory, task_id + '-p*.jsonl')):
            match = re.search(r'-p(\d+)\.jsonl$', value)
            if match:
                children.append((int(match.group(1)), value))
        values.extend(value for _, value in sorted(children))
    return _validated_result_paths(values)


def _read_task_history_record(task_id):
    path = _task_history_path(task_id)
    if not path:
        return None
    try:
        with open(path, encoding='utf-8') as handle:
            record = json.load(handle)
        return record if isinstance(record, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _write_task_history_record(record):
    """Atomically persist one compact task summary; result rows remain JSONL."""
    task_id = str(record.get('id') or '')
    path = _task_history_path(task_id)
    if not path:
        return False
    os.makedirs(TASK_HISTORY_DIR, exist_ok=True)
    tmp = path + f'.tmp-{os.getpid()}-{threading.get_ident()}'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(record, handle, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)
    return True


def _new_task_history_record(accounts, total, processes, threads, run_out,
                             started_at=None, *, byte_stream=False, settings=None,
                             source_identity=None, success_registry=''):
    task_id = _task_id_from_output(run_out)
    account_name = re.sub(r'^\d{9,}-', '', os.path.basename(str(accounts or '')))
    return {
        'id': task_id, 'started_at': float(started_at or time.time()),
        'updated_at': time.time(), 'account_name': account_name or '账号文件',
        'accounts': _persistent_account_path(accounts) or '',
        'total': int(total or 0), 'done': 0, 'processes': int(processes or 1),
        'threads': int(threads or 1),
        'total_threads': min(int(total or 0), int(processes or 1) * int(threads or 1)),
        'status': 'running', 'elapsed': 0, 'by_status': {},
        'run_out': run_out, 'byte_stream': bool(byte_stream),
        'byte_plan': run_out[:-6] + '.byte-plan.json'
                     if byte_stream and str(run_out).endswith('.jsonl') else '',
        'source_identity': dict(source_identity or {}),
        'settings': dict(settings or {}),
        'success_registry': str(success_registry or ''),
        'attempt_no': 1, 'attempts': [{
            'attempt': 1, 'started_at': float(started_at or time.time())}],
        'resumable': False, 'unknown_inflight': 0,
        'version': APP_VERSION,
    }


def _sync_task_history(live):
    """Persist the current task summary at most once per second and on change."""
    live = live if isinstance(live, dict) else {}
    task_id = _task_id_from_output(STATE.get('run_out'))
    if not task_id:
        return
    existing = _read_task_history_record(task_id) or _new_task_history_record(
        STATE.get('accounts'), STATE.get('total'), STATE.get('processes'),
        STATE.get('threads'), STATE.get('run_out'), STATE.get('started_at'))
    running = bool(live.get('running'))
    finished = bool(live.get('finished'))
    status = ('running' if running else
              'complete' if finished and str(live.get('status') or '') == 'complete' else
              'resumable' if existing.get('resumable') else
              'stopped' if str(live.get('status') or '') == 'stopped' else
              'incomplete' if finished or int(live.get('done') or 0) else 'stopped')
    existing.update(
        updated_at=time.time(), total=int(live.get('total') or existing.get('total') or 0),
        done=int(live.get('done') or 0), elapsed=round(float(live.get('elapsed') or 0), 1),
        rate=round(float(live.get('rate') or 0), 2), status=status,
        by_status=dict(live.get('by_status') or {}),
        processes=int(live.get('processes') or existing.get('processes') or 1),
        threads=int(live.get('threads') or existing.get('threads') or 1),
        total_threads=int(live.get('total_threads') or existing.get('total_threads') or 0),
        stop_reason=str(live.get('stop_reason') or ''),
        stop_message=str(live.get('stop_message') or ''),
        stop_error=str(live.get('stop_error') or ''),
        stop_exit_codes=list(live.get('stop_exit_codes') or []),
        successful_cleanup=dict(live.get('successful_cleanup') or {}),
        version=str(live.get('version') or existing.get('version') or APP_VERSION))
    signature = json.dumps({key: existing.get(key) for key in (
        'total', 'done', 'elapsed', 'status', 'stop_reason', 'by_status',
        'processes', 'threads')},
        sort_keys=True, ensure_ascii=False)
    now = time.monotonic()
    with _TASK_HISTORY_LOCK:
        if (_TASK_HISTORY_CACHE['task_id'] == task_id and
                _TASK_HISTORY_CACHE['signature'] == signature and
                now - _TASK_HISTORY_CACHE['written_at'] < 5):
            return
        _write_task_history_record(existing)
        _TASK_HISTORY_CACHE.update(task_id=task_id, signature=signature, written_at=now)


def _archive_current_task_before_source_switch():
    """Flush the stopped task to history before a new source owns the page."""
    if is_running():
        return ''
    task_id = _task_id_from_output(STATE.get('run_out'))
    if not task_id:
        return ''
    try:
        _sync_task_history(_live_state_uncached())
    except (OSError, TypeError, ValueError):
        # The source selection itself remains usable.  The ordinary live poll
        # retries history synchronization, so a transient metadata error does
        # not block the operator from choosing the next input file.
        return ''
    return task_id


def _source_waiting_for_new_task():
    """Whether the selected source differs from the last archived task."""
    if is_running():
        return False
    task_id = _task_id_from_output(STATE.get('run_out'))
    record = _read_task_history_record(task_id) if task_id else None
    previous = _persistent_account_path((record or {}).get('accounts'))
    selected = _persistent_account_path(STATE.get('accounts'))
    return bool(previous and selected and
                os.path.realpath(previous) != os.path.realpath(selected))


def task_history(page=1, limit=20, query=''):
    """List compact task records; legacy run files are discovered without scanning rows."""
    import glob
    page = max(1, int(page or 1))
    limit = max(1, min(100, int(limit or 20)))
    query = str(query or '').strip()[:128].casefold()
    records = {}
    try:
        names = os.listdir(TASK_HISTORY_DIR)
    except OSError:
        names = []
    for name in names:
        if not name.endswith('.json'):
            continue
        record = _read_task_history_record(name[:-5])
        if record and _TASK_ID_RE.fullmatch(str(record.get('id') or '')):
            records[record['id']] = record
    groups = {}
    legacy = glob.glob(os.path.join(HERE, 'data', 'run-*.jsonl'))
    directory_results = []
    try:
        entries = list(os.scandir(TASK_RUNS_DIR))
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_dir(follow_symlinks=False) and _TASK_ID_RE.fullmatch(entry.name):
            directory_results.extend(glob.glob(
                os.path.join(entry.path, entry.name + '*.jsonl')))
    for path in legacy + directory_results:
        task_id = _task_id_from_output(path)
        if task_id:
            groups.setdefault(task_id, []).append(path)
    for task_id, paths in groups.items():
        if task_id in records:
            continue
        raw_stamp = int(_TASK_ID_RE.fullmatch(task_id).group(1))
        stamp = raw_stamp / 1000 if raw_stamp > 10_000_000_000 else raw_stamp
        records[task_id] = {
            'id': task_id, 'started_at': stamp, 'updated_at': max(
                (os.path.getmtime(path) for path in paths), default=stamp),
            'account_name': '历史任务', 'total': None, 'done': None,
            'processes': len(paths) if len(paths) > 1 else 1, 'threads': None,
            'total_threads': None, 'status': 'archived', 'elapsed': None,
            'by_status': {}, 'version': '',
        }
    current_id = _task_id_from_output(STATE.get('run_out'))
    rows = []
    for record in records.values():
        paths = _task_result_sources(record.get('id'))
        item = {key: record.get(key) for key in (
            'id', 'started_at', 'updated_at', 'account_name', 'total', 'done',
            'processes', 'threads', 'total_threads', 'status', 'elapsed',
            'by_status', 'stop_reason', 'stop_message', 'stop_error',
            'stop_exit_codes', 'successful_cleanup', 'resumable',
            'resume_blocked_reason', 'unknown_inflight', 'attempt_no',
            'version', 'settings')}
        item['file_count'] = len(paths)
        item['bytes'] = sum(os.path.getsize(path) for path in paths)
        item['current'] = record.get('id') == current_id
        # Historical records are immutable result snapshots.  Restarting is a
        # new task: the operator reselects the source and supplies a start
        # position, so no account path or resume capability is exposed here.
        item['allowed_actions'] = ['view', 'export']
        item['can_resume'] = False
        if item.get('status') == 'running' and not item['current']:
            can_resume, blocked = _task_can_resume(record)
            item['status'] = 'resumable' if can_resume else 'blocked_source_changed'
            item['resumable'] = can_resume
            item['resume_blocked_reason'] = blocked
        haystack = f"{item.get('id','')} {item.get('account_name','')} {item.get('status','')}".casefold()
        if not query or query in haystack:
            rows.append(item)
    rows.sort(key=lambda item: float(item.get('started_at') or 0), reverse=True)
    total = len(rows)
    pages = max(1, (total + limit - 1) // limit)
    page = min(page, pages)
    start = (page - 1) * limit
    return {'total': total, 'rows': rows[start:start + limit], 'page': page,
            'pages': pages, 'has_prev': page > 1, 'has_next': page < pages,
            'query': query}


def delete_task_history(task_id):
    """Delete one idle historical task and its result files."""
    import glob
    task_id = str(task_id or '')
    if not _TASK_ID_RE.fullmatch(task_id):
        return {'error': '历史任务标识无效'}
    current = _task_id_from_output(STATE.get('run_out'))
    if task_id == current and is_running():
        return {'error': '当前任务正在运行，不能删除'}
    paths = _task_result_sources(task_id)
    meta = _task_history_path(task_id)
    run_dir = _task_run_dir(task_id)
    removed = 0
    data_dir = os.path.join(HERE, 'data')
    artifacts = set(paths)
    # Include orphaned byte/dense ledgers in both the new task directory and
    # the legacy flat data directory. The validated id contains no separators.
    directories = [data_dir]
    if run_dir:
        directories.insert(0, run_dir)
    for directory in directories:
        for pattern in (
                task_id + '.jsonl*', task_id + '-p*.jsonl*',
                task_id + '-successful-accounts.sqlite3*'):
            artifacts.update(glob.glob(os.path.join(directory, pattern)))
    for path in paths:
        for ledger in (_ledger_path(path), _byte_ledger_path(path)):
            artifacts.update((ledger, ledger + '-wal', ledger + '-shm',
                              ledger + '.writer.lock'))
        artifacts.add(path + '.writer.lock')
    if meta:
        artifacts.add(meta)
    for path in sorted(artifacts):
        try:
            os.remove(path)
            removed += 1
        except FileNotFoundError:
            pass
        except OSError as exc:
            return {'error': f'删除失败：{type(exc).__name__}'}
    with _RESULT_PROGRESS_LOCK:
        for path in paths:
            _RESULT_PROGRESS.pop(path, None)
    with _RESULT_QUERY_LOCK:
        for key in list(_RESULT_QUERY_CACHE):
            if key and key[0] in paths:
                _RESULT_QUERY_CACHE.pop(key, None)
    if run_dir and os.path.isdir(run_dir) and not os.path.islink(run_dir):
        try:
            for _, _, files in os.walk(run_dir):
                removed += len(files)
            shutil.rmtree(run_dir)
            removed += 1
        except OSError as exc:
            return {'error': f'任务目录清理失败：{type(exc).__name__}'}
    return {'ok': True, 'removed': removed, 'id': task_id}


def delete_task_histories(task_ids):
    """Delete a validated batch of idle historical tasks."""
    if not isinstance(task_ids, list):
        return {'error': '请选择要删除的历史任务'}
    task_ids = list(dict.fromkeys(str(item or '') for item in task_ids))
    if not task_ids:
        return {'error': '请选择要删除的历史任务'}
    if len(task_ids) > 200:
        return {'error': '单次最多删除 200 个历史任务'}
    deleted, removed, errors = [], 0, []
    for task_id in task_ids:
        result = delete_task_history(task_id)
        if result.get('ok'):
            deleted.append(task_id)
            removed += int(result.get('removed') or 0)
        else:
            errors.append({'id': task_id, 'error': result.get('error') or '删除失败'})
    return {'ok': not errors, 'deleted': deleted, 'removed': removed, 'errors': errors}


def _result_sources(completed_live=None):
    """Resolve only result files belonging to the current/latest task."""
    import glob
    completed_live = completed_live if isinstance(completed_live, dict) else {}
    own = str(STATE.get('run_out') or '')
    if own and os.path.isfile(own):
        # STATE.run_out is created by this controller and is already trusted.
        # Keeping this direct also makes isolated result-index tests possible.
        return [os.path.realpath(own)]
    processes = int(completed_live.get('processes') or
                    STATE.get('processes') or 1)
    if own:
        stem = own[:-6] if own.endswith('.jsonl') else own
        current = _validated_result_paths(sorted(glob.glob(stem + '-p*.jsonl')))
        if current:
            return current
    published = _validated_result_paths(completed_live.get('result_paths') or ())
    if published:
        return published
    if processes > 1 or own:
        legacy = _validated_result_paths(sorted(glob.glob(
            os.path.join(HERE, 'data', 'mp-p*.jsonl'))))
        if legacy:
            return legacy
    # Compatibility for finished snapshots created before result_paths was
    # published.  Never use this fallback while a new task is running.
    if not STATE.get('started_at') and completed_live:
        exact = [path for path in glob.glob(
            os.path.join(HERE, 'data', 'run-*.jsonl'))
            if re.fullmatch(r'run-\d+\.jsonl', os.path.basename(path))]
        if exact:
            return _validated_result_paths([max(exact, key=os.path.getmtime)])
    return []


def _multiprocess_result_progress(processes, data_dir=None):
    """Incrementally merge current mp-p*.jsonl files for a live fallback."""
    directory = data_dir or os.path.join(HERE, 'data')
    done, by_status, recent = 0, {}, []
    for index in range(max(1, int(processes or 1))):
        child = _result_progress(
            os.path.join(directory, f'mp-p{index}.jsonl'), build_index=False)
        done += int(child['done'])
        for key, value in child['by_status'].items():
            by_status[key] = by_status.get(key, 0) + int(value)
        recent.extend(child['recent'][-4:])
    return {'done': done, 'by_status': by_status, 'recent': recent[-12:]}


def _expected_total(record):
    total = int(record.get('total') or STATE.get('total') or 0)
    if total:
        return total
    if record.get('byte_stream') or STATE.get('byte_stream'):
        # Full byte-stream totals are unknown until every shard reaches its
        # durable read end.  Never trigger a fallback source scan here.
        return int(record.get('limit') or STATE.get('limit') or 0)
    accounts = record.get('accounts') or STATE.get('accounts')
    analysed = analyse_accounts(accounts, wait=False)
    available = (max(0, int(analysed.get('valid_total') or 0))
                 if isinstance(analysed, dict) else 0)
    limit = int(record.get('limit') or STATE.get('limit') or 0)
    return min(limit, available) if limit else available


def live_state():
    """Collapse concurrent dashboard polls into one disk snapshot.

    ThreadingHTTPServer can receive the same one-second poll from several open
    tabs at once.  Rechecking the cache under one lock prevents those requests
    from serially rescanning the growing result files and timing each other out.
    """
    now = time.monotonic()
    if _LIVE_CACHE['data'] is not None and now - _LIVE_CACHE['at'] < 1.0:
        return _LIVE_CACHE['data']
    with _LIVE_STATE_LOCK:
        now = time.monotonic()
        if _LIVE_CACHE['data'] is not None and now - _LIVE_CACHE['at'] < 1.0:
            return _LIVE_CACHE['data']
        data = _live_state_uncached()
        _LIVE_CACHE.update(at=time.monotonic(), data=data)
        return data


def _multiprocess_ip_pool(live, data_dir=None):
    """为旧版 run_mp 汇总补齐每个子进程的 IP 池快照。"""
    live = dict(live) if isinstance(live, dict) else {}
    processes = max(1, int(live.get('processes') or 1))
    if processes <= 1:
        return live
    pool = dict(live.get('ip_pool') or {})
    rows = pool.get('by_process')
    if not isinstance(rows, list) or len(rows) < processes:
        rows = []
        directory = data_dir or os.path.join(HERE, 'data')
        for index in range(processes):
            try:
                with open(os.path.join(directory, f'live-p{index}.json'),
                          encoding='utf-8') as handle:
                    payload = json.load(handle)
                child = payload.get('ip_pool') or {}
            except (OSError, ValueError, AttributeError):
                child = {}
            rows.append({
                'process': index + 1,
                'available': child.get('available'),
                'low_water': child.get('low_water'),
                'high_water': child.get('high_water'),
                'supplier_alive': child.get('supplier_alive'),
                'api_calls': child.get('api_calls') or 0,
                'fetched': child.get('fetched') or 0,
                'blocked': child.get('blocked') or 0,
            })
    for key in ('available', 'low_water', 'high_water'):
        values = [int(row[key]) for row in rows if row.get(key) is not None]
        pool[key] = sum(values) if values else None
    states = [bool(row['supplier_alive']) for row in rows
              if row.get('supplier_alive') is not None]
    pool['supplier_alive'] = all(states) if states else None
    pool['processes'] = processes
    pool['by_process'] = rows
    live['ip_pool'] = pool
    return live


def stop_reason_message(reason, forced=False, exit_code=None, error=None):
    """Translate a machine stop reason into the exact user-facing cause."""
    reason = str(reason or '').strip()
    if forced or reason == 'forced_kill':
        return '用户手动停止；超时未退出，已强制结束'
    if reason == 'user_manual_stop':
        return '用户手动停止'
    if reason == 'paused':
        return '任务已暂停；已领取线程已完成，可继续运行'
    if reason == 'completed':
        return '任务正常完成'
    if reason == 'worker_incomplete':
        return '工作进程提前退出，数据未全部处理'
    if reason == 'child_exit':
        suffix = f'，退出码 {exit_code}' if exit_code is not None else ''
        return f'子进程异常退出{suffix}'
    if reason == 'caught_error':
        return f'捕获到错误：{str(error or "未知错误")[:500]}'
    if reason == 'previous_run_interrupted':
        return '上次运行中断，原因未知'
    if reason.startswith('termination_signal:'):
        return f'收到终止信号 {reason.split(":", 1)[1]}'
    if reason == 'process_exited':
        return '任务进程已退出，未收到完整结束状态'
    return reason or '未知原因'


def _finalize_success_cleanup(record=None):
    """Compact only after the process group is gone; the registry is idempotent."""
    record = record if isinstance(record, dict) else {}
    accounts = record.get('accounts') or STATE.get('accounts')
    registry = record.get('success_registry') or STATE.get('success_registry')
    enabled = record.get('cleanup_success', STATE.get('cleanup_success', False))
    if not enabled or not accounts or not registry:
        return None
    if not os.path.isfile(accounts) or not os.path.isfile(registry):
        return None
    try:
        return compact_successful_accounts(accounts, registry)
    except Exception as exc:                                      # noqa: BLE001
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}',
                'source_path': os.path.realpath(accounts)}


def _write_stop_outcome(reason, *, forced=False, cleanup=None):
    """Persist one authoritative terminal reason for API, UI, and history."""
    payload = {}
    try:
        with open(LIVE, encoding='utf-8') as handle:
            value = json.load(handle)
        if isinstance(value, dict):
            payload = value
    except (OSError, ValueError, TypeError):
        pass
    effective = 'forced_kill' if forced else str(reason or 'process_exited')
    message = stop_reason_message(effective, forced=forced)
    payload.update(running=False, finished=False, status='stopped',
                   stop_reason=effective, stop_message=message,
                   stop_at=time.time())
    payload['startup'] = dict(payload.get('startup') or {}, phase='stopped',
                              message=message)
    if cleanup is not None:
        payload['successful_cleanup'] = cleanup
    atomic_json_replace(LIVE, payload, replace_attempts=100)
    _LIVE_CACHE.update(at=0.0, data=None)
    return {'stop_reason': effective, 'stop_message': message,
            'successful_cleanup': cleanup}


def _live_state_uncached():
    record = _active_task_record()
    running = record is not None
    try:
        with open(LIVE, encoding='utf-8') as handle:
            live = json.load(handle)
    except (OSError, ValueError):
        live = {}
    live = dict(live) if isinstance(live, dict) else {}
    # live writer 被大量工作线程饿饿时，用已落盘结果补齐进度。
    # 不修改工作进程，也不读取账号内容。
    try:
        stale = time.time() - os.path.getmtime(LIVE) > 3.0
    except OSError:
        stale = True
    processes = int((record or {}).get('processes') or STATE.get('processes') or 1)
    if running and processes > 1:
        progress = _multiprocess_result_progress(processes)
    else:
        progress = (_result_progress(
            record.get('run_out') or STATE.get('run_out'), build_index=False)
                    if running else None)
    if running and stale:
        live_done = int(live.get('done') or 0)
        done = max(live_done, int(progress['done']))
        started_at = float(record.get('started_at') or STATE.get('started_at')
                           or time.time())
        elapsed = max(float(live.get('elapsed') or 0),
                      time.time() - started_at, 0.001)
        rate = done / elapsed
        live.update(done=done, elapsed=round(elapsed, 1),
                    rate=round(rate, 2), per_hour=round(rate * 3600),
                    live_fallback=True)
        if int(progress['done']) >= live_done:
            live['by_status'] = progress['by_status']
            live['recent'] = progress['recent']
        total = max(int(live.get('total') or 0), _expected_total(record), done)
        live.update(total=total,
                    threads=int(record.get('threads') or STATE.get('threads') or 0),
                    processes=int(record.get('processes') or STATE.get('processes') or 1),
                    started=time.strftime('%H:%M:%S', time.localtime(started_at)),
                    engine=live.get('engine') or 'threading')
        if not live.get('backend'):
            try:
                from fastcheck.protocols.srp_auth import SRP_MATH_BACKEND
                live['backend'] = SRP_MATH_BACKEND
            except ImportError:
                pass
        if total and done:
            live['eta'] = round(max(0, total - done) / rate, 0)
    # Even while live.json is fresh, never let it move the browser behind rows
    # already persisted in the current result file.  A starved live writer can
    # resume with an older snapshot after the fallback has advanced farther.
    if running and int(progress['done']) > int(live.get('done') or 0):
        done = int(progress['done'])
        started_at = float(record.get('started_at') or STATE.get('started_at')
                           or time.time())
        elapsed = max(float(live.get('elapsed') or 0),
                      time.time() - started_at, 0.001)
        rate = done / elapsed
        live.update(done=done, elapsed=round(elapsed, 1),
                    rate=round(rate, 2), per_hour=round(rate * 3600),
                    eta=round(max(0, _expected_total(record) - done) / rate, 0),
                    live_fallback=True)
        live['by_status'] = progress['by_status']
        live['recent'] = progress['recent']
        live['total'] = max(int(live.get('total') or 0),
                            _expected_total(record), done)
    if not running and int(live.get('processes') or 1) > 1:
        # run_mp 或子进程若被外部终止，最后一张 live.json 可能仍是 0，
        # 但四个结果文件已经持久化了数万条。空闲页也应恢复这些已确认结果，
        # 而不是把真实进度重新显示成 0。
        archived = _multiprocess_result_progress(int(live.get('processes') or 1))
        if int(archived['done']) > int(live.get('done') or 0):
            done = int(archived['done'])
            total = max(int(live.get('total') or 0), done)
            elapsed = max(float(live.get('elapsed') or 0), 0.001)
            rate = done / elapsed
            live.update(done=done, total=total,
                        by_status=archived['by_status'], recent=archived['recent'],
                        rate=round(rate, 2), per_hour=round(rate * 3600),
                        incomplete=max(0, total - done), finished=True,
                        status='complete' if done >= total else 'incomplete',
                        live_fallback=True)
    # Keep the same task's known count through fresh zero startup frames too.
    if running and not live.get('finished'):
        live['total'] = max(int(live.get('total') or 0), _expected_total(record),
                            int(live.get('done') or 0))
        live['total_is_estimate'] = bool(
            record.get('byte_stream') and not int(record.get('limit') or 0))
        live['task_id'] = record.get('task_id') or ''
    live = _multiprocess_ip_pool(live)
    live['running'] = running
    live['pid'] = int(record['pid']) if running else None
    if running and record.get('pause_file'):
        live['pause_requested'] = os.path.isfile(str(record['pause_file']))
    live['version'] = APP_VERSION
    if not running:
        cleanup = _finalize_success_cleanup()
        if cleanup is not None:
            live['successful_cleanup'] = cleanup
        if not live.get('stop_reason'):
            reason = ('completed' if live.get('finished') and
                      str(live.get('status') or '') == 'complete'
                      else STATE.get('detected_stop_reason') or 'process_exited')
            live['stop_reason'] = reason
            exit_code = STATE.get('last_process_exit_code')
            live['stop_message'] = stop_reason_message(
                reason, exit_code=exit_code, error=live.get('stop_error'))
            if exit_code is not None:
                live.setdefault('stop_exit_codes', [{
                    'process': 0, 'pid': None, 'exit_code': int(exit_code)}])
        # live.json 是上一轮的快照，停机时应以磁盘上的持久设备池为准。
        # 只数本项目设备目录，不导入工作进程依赖，页面首次打开也能立即显示。
        idle_devices = _count_device_slots()
        live.update(device_total=idle_devices,
                    device_registered=idle_devices, device_ready=idle_devices,
                    device_in_use=0, device_registering=0)
    if running:
        current_cores = _process_cpu_now(record['pid'], record.get('pgid'))
        if current_cores is not None:
            live['proc_cpu_now'] = round(current_cores, 2)
    live['accounts'] = STATE['accounts']
    if not live.get('total') and not running:
        # Unknown stream totals may still be zero when a worker fails. Keep
        # terminal evidence visible; the generic error makes tick() return
        # before updating the stopped state and hides the actual exception.
        has_terminal_evidence = bool(
            live.get('stop_error') or live.get('stop_exit_codes')
            or live.get('status') in ('complete', 'incomplete', 'stopped', 'paused')
            or STATE.get('last_process_exit_code') is not None)
        if has_terminal_evidence:
            live.pop('error', None)
        else:
            live.setdefault('error', 'live.json 还没生成，先点「开始」')
    return live


# ---------------------------------------------------------------- 任务控制
def start_job(accounts, threads, limit, processes=1, verify_web=False,
              per_ip=6, ip_ttl=50.0, timeout=20.0, anisette_workers=0,
              no_register=False, retry=2, item_timeout=None, anisette_proxy=False,
              device_max_uses=100, anisette_timeout=20.0, otp_reuse=15,
              total_concurrency=None, debug_mode=False, resume_task_id='',
              start_line=1):
    if is_running():
        return {'error': '已有任务在跑，先停止'}
    resume_record = None
    resume_task_id = str(resume_task_id or '')
    if resume_task_id:
        if not _TASK_ID_RE.fullmatch(resume_task_id):
            return {'error': '历史任务标识无效'}
        resume_record = _read_task_history_record(resume_task_id)
        if not resume_record:
            return {'error': '历史任务不存在'}
        allowed, reason = _task_can_resume(resume_record)
        if not allowed:
            return {'error': reason}
        settings = dict(resume_record.get('settings') or {})
        accounts = resume_record.get('accounts')
        threads = resume_record.get('threads') or threads
        processes = resume_record.get('processes') or processes
        limit = settings.get('limit', resume_record.get('limit', limit))
        verify_web = bool(settings.get('verify_web', verify_web))
        per_ip = settings.get('per_ip', per_ip)
        ip_ttl = settings.get('ip_ttl', ip_ttl)
        timeout = settings.get('timeout', timeout)
        anisette_workers = settings.get('anisette_workers', anisette_workers)
        no_register = bool(settings.get('no_register', no_register))
        retry = settings.get('retry', retry)
        anisette_proxy = bool(settings.get('anisette_proxy', anisette_proxy))
        device_max_uses = settings.get('device_max_uses', device_max_uses)
        otp_reuse = settings.get('otp_reuse', otp_reuse)
        total_concurrency = settings.get('total_concurrency', total_concurrency)
        debug_mode = bool(settings.get('debug_mode', debug_mode))
        start_line = int(settings.get('start_line', start_line) or 1)
    # Default off: enable only when the operator observes a slowdown.
    set_diagnostic_capture(False, require_running=False)
    set_debug_mode(debug_mode)
    if not resume_record and STATE.get('take_pending') and STATE.get('pending_accounts'):
        accounts = STATE['pending_accounts']           # 点"开始"才切换到新文件
        STATE['take_pending'] = False
    if not os.path.exists(accounts):
        return {'error': f'账号文件不存在: {accounts}'}
    threads = max(1, min(int(threads or 0), MAX_THREADS))
    # 页面只暴露一个流程超时：注册设备、公共头、每次账号验证和
    # Web 复核分别使用同一数值；不再叠加“整条账号总预算”。
    # item_timeout 仅保留为旧调用方兼容形参，不再传给工作进程。
    flow_timeout = max(1.0, float(timeout or 20.0))
    anisette_timeout = flow_timeout
    limit = max(0, int(limit or 0))
    start_line = max(1, int(start_line or 1))
    # The UI start_line is a physical line, never a valid-record ordinal.
    # Non-first-line starts use the same byte path even if an index is ready.
    if (resume_record and not resume_record.get('byte_stream') and start_line > 1):
        return {'error': '旧索引任务的起始行语义不同，请按物理行新建任务'}
    # A resumed task must keep the immutable reader/ledger mode selected when
    # it was created. A sparse index may finish while the task is paused; that
    # must not silently turn a byte-ledger resume into a new indexed run.
    byte_stream = (bool(resume_record.get('byte_stream')) if resume_record
                   else (_use_byte_stream(accounts) or start_line > 1))
    prepared = None
    if byte_stream:
        # Once validation starts, byte shards discover the exact total while
        # reading.  Stop the redundant full-file pre-scan so Windows startup
        # is not competing with a second reader for the same large file.
        account_total = 0
        _cancel_source_preparation(accounts)
    else:
        account_info = analyse_accounts(accounts, wait=False)
        if account_info.get('error'):
            return account_info
        prepared = _SOURCE_PREPARATION.lookup(accounts)
        if prepared is None:
            return {'error': '账号文件准备结果未就绪'}
        account_total = max(0, int(account_info.get('valid_total') or 0))
    os.makedirs(os.path.dirname(LIVE), exist_ok=True)
    processes = max(1, min(int(processes or 1), 64))
    requested_total = max(1, min(
        int(total_concurrency or (threads * processes)), 16000))
    settings_snapshot = {
        'limit': limit, 'verify_web': bool(verify_web), 'per_ip': int(per_ip),
        'ip_ttl': float(ip_ttl), 'timeout': flow_timeout,
        'anisette_workers': int(anisette_workers or 0),
        'no_register': bool(no_register), 'retry': int(retry or 0),
        'anisette_proxy': bool(anisette_proxy),
        'device_max_uses': int(device_max_uses or 0),
        'otp_reuse': int(otp_reuse or 0),
        'total_concurrency': requested_total, 'debug_mode': bool(debug_mode),
        'start_line': start_line, 'start_line_basis': 'physical',
    }
    task_spec = TaskSpec.from_stream_local(
        accounts, processes=processes, total_concurrency=requested_total,
        limit=limit, offset=0 if byte_stream else start_line - 1, timeout=flow_timeout,
        retry=max(0, int(retry or 0)),
        settings={
            'verify_web': bool(verify_web),
            'per_ip': int(per_ip),
            'otp_reuse': max(0, min(50, int(otp_reuse or 0))),
            'anisette_proxy': bool(anisette_proxy),
            'device_max_uses': max(0, int(device_max_uses or 0)),
        })
    if byte_stream:
        # No pre-count is allowed on a direct local file.  The immutable byte
        # planner assigns exact ranges and exact thread totals in run_mp.
        actual_total_threads = requested_total
        processes = (1 if limit else
                     min(processes, actual_total_threads,
                         max(1, os.path.getsize(accounts))))
        threads = ((actual_total_threads + processes - 1) // processes)
        total = limit or account_total
    else:
        run_plan = TaskRunner(task_spec).plan_web_start(account_total)
        total = run_plan.effective_total
        processes = run_plan.process_count
        threads = run_plan.per_process_threads
        actual_total_threads = run_plan.total_threads
        if total <= 0 or processes <= 0 or actual_total_threads <= 0:
            return {'error': '账号文件没有可执行记录'}
    _reset_run_artifacts(processes)
    run_out = (str(resume_record.get('run_out')) if resume_record
               else _allocate_task_output())
    pause_file = run_out[:-6] + '.pause-request'
    try:
        os.remove(pause_file)
    except FileNotFoundError:
        pass
    STATE['run_out'] = run_out
    success_registry = (str(resume_record.get('success_registry') or '')
                        if resume_record else '') or \
        run_out[:-6] + '-successful-accounts.sqlite3'
    STATE['success_registry'] = success_registry
    # Source rewriting is paused until winner-order boundary cases are proven.
    STATE['cleanup_success'] = False
    STATE['detected_stop_reason'] = ''
    STATE['last_process_exit_code'] = None
    STATE['started_at'] = time.time()
    # Publish a synchronous first frame before spawning Python workers.  The
    # browser polls immediately after the Start response, so it must never sit
    # on an empty/stale live.json while imports, account slicing or process
    # creation are still happening.
    discovered_devices = _count_device_slots()
    initial_live = {
        'started': time.strftime('%H:%M:%S'), 'elapsed': 0,
        'total': int((resume_record or {}).get('total') or total),
        'done': int((resume_record or {}).get('done') or 0),
        'rate': 0, 'per_hour': 0,
        'threads': threads, 'processes': processes,
        'total_threads': actual_total_threads,
        'by_status': {}, 'recent': [], 'finished': False,
        'startup': {
            'phase': 'device_scan',
            'message': ('已接收本地文件，字节分片后立即边读边校验'
                        if byte_stream else '已接收任务，正在读取设备池'),
            'process_ready': 0, 'process_total': processes,
            'device_discovered': discovered_devices,
            'device_loaded': 0, 'device_ready': 0,
            'device_target': actual_total_threads,
            'device_registering': 0,
            'proxy_target': 0, 'proxy_fetched': 0,
            'proxy_available': 0, 'proxy_api_calls': 0,
            'public_header_retries': 0,
        },
    }
    atomic_json_replace(LIVE, initial_live, replace_attempts=100)
    if byte_stream:
        cmd = [PYTHON, os.path.join(HERE, 'run_mp.py'),
               '--accounts', accounts, '--processes', str(processes),
               '--threads', str(threads), '--result-prefix', run_out[:-6],
               '--total-concurrency', str(actual_total_threads),
               '--byte-stream', '--byte-task-id', os.path.basename(run_out[:-6]),
               '--pause-file', pause_file,
               '--start-line', str(start_line),
               '--limit', str(limit),
               '--success-registry', success_registry]
        api = proxy_api()
        if not api:
            return {'error': '没有代理接口：请在页面保存接口，或设置环境变量 GSA_PROXY_API'}
        cmd += ['--api', api]
        if verify_web:
            cmd.append('--verify-web')
        cmd += ['--per-ip', str(per_ip), '--ip-ttl', str(ip_ttl),
                '--otp-reuse', str(max(0, min(50, int(otp_reuse or 0)))),
                '--timeout', str(flow_timeout), '--retry', str(retry),
                '--anisette-timeout', str(flow_timeout),
                '--register-timeout', str(flow_timeout),
                '--web-timeout', str(flow_timeout),
                '--device-max-uses', str(max(0, int(device_max_uses or 0)))]
        if resume_record:
            cmd += ['--resume', '--byte-plan', str(resume_record['byte_plan'])]
        if anisette_workers:
            cmd += ['--anisette-workers', str(anisette_workers)]
        if no_register:
            cmd.append('--no-register')
        if anisette_proxy:
            cmd.append('--anisette-proxy')
    elif processes > 1:
        # 多进程分配账号与设备槽位；每个子进程内使用简单线程。
        cmd = [PYTHON, os.path.join(HERE, 'run_mp.py'),
               '--accounts', accounts, '--processes', str(processes),
               '--threads', str(threads), '--result-prefix', run_out[:-6],
               '--source-index', prepared.index_path,
               '--offset', str(start_line - 1),
               '--total-concurrency', str(actual_total_threads),
               '--success-registry', success_registry]
        cmd += ['--limit', str(limit)]
        api = proxy_api()
        if not api:
            return {'error': '没有代理接口：请在页面保存接口，或设置环境变量 GSA_PROXY_API'}
        cmd += ['--api', api]
        if verify_web:
            cmd.append('--verify-web')
        cmd += ['--per-ip', str(per_ip), '--ip-ttl', str(ip_ttl),
                '--otp-reuse', str(max(0, min(50, int(otp_reuse or 0)))),
                '--timeout', str(flow_timeout), '--retry', str(retry),
                '--anisette-timeout', str(flow_timeout),
                '--register-timeout', str(flow_timeout),
                '--web-timeout', str(flow_timeout),
                '--device-max-uses', str(max(0, int(device_max_uses or 0)))]
        # run_mp 不接受 --out，子进程文件名由它自己生成（mp-p*.jsonl）
        if anisette_workers:
            cmd += ['--anisette-workers', str(anisette_workers)]
        if no_register:
            cmd.append('--no-register')
        if anisette_proxy:
            cmd.append('--anisette-proxy')
    else:
        cmd = [PYTHON, os.path.join(HERE, 'simple.py'),
               '--accounts', accounts, '--threads', str(threads),
               '--source-index', prepared.index_path,
               '--offset', str(start_line - 1),
               '--live', LIVE, '--limit', str(limit),
               '--out', run_out,
               '--per-ip', str(per_ip), '--ip-ttl', str(ip_ttl),
               '--otp-reuse', str(max(0, min(50, int(otp_reuse or 0)))),
               '--timeout', str(flow_timeout), '--retry', str(retry),
               '--anisette-timeout', str(flow_timeout),
               '--register-timeout', str(flow_timeout),
               '--web-timeout', str(flow_timeout),
               '--success-registry', success_registry,
               '--device-max-uses', str(max(0, int(device_max_uses or 0)))]
        if verify_web:
            cmd.append('--verify-web')
        if anisette_workers:
            cmd += ['--anisette-workers', str(anisette_workers)]
        if no_register:
            cmd.append('--no-register')
        if anisette_proxy:
            cmd.append('--anisette-proxy')
    # 追加而不是覆盖：否则上一次的报错会被这次清空，排查时看不到
    log = open(STATE['log'], 'a', encoding='utf-8')
    log.write(f'\n===== 启动 {time.strftime("%F %T")} =====\n')
    log.write(command_for_log(cmd) + '\n')
    log.flush()
    # One task owns one process group.  run_mp.py and every simple.py child
    # inherit it, so Stop can terminate the whole tree with one signal.
    try:
        proc = subprocess.Popen(
            cmd, cwd=HERE, stdout=log, stderr=subprocess.STDOUT,
            env=utf8_child_environment(), **task_popen_kwargs(windows=IS_WINDOWS))
    finally:
        # Popen duplicates the descriptor for the child.  Keeping the parent
        # TextIOWrapper alive leaks one run.log handle per start (and is most
        # visible in long-lived Web processes and the full test suite).
        log.close()
    STATE.update(proc=proc, accounts=accounts, threads=threads, limit=limit,
                 total=total, processes=processes, started=time.time(),
                 pending_accounts=None, byte_stream=byte_stream,
                 success_registry=success_registry, cleanup_success=False)
    if IS_WINDOWS:
        pgid = proc.pid
    else:
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid
    attempt_no = (int((resume_record or {}).get('attempt_no') or 1) + 1
                  if resume_record else 1)
    _write_task_record({
        'pid': proc.pid, 'pgid': pgid, 'pid_start': _pid_start_token(proc.pid),
        'platform': sys.platform,
        'accounts': accounts, 'threads': threads, 'limit': limit, 'total': total,
        'processes': processes, 'started': STATE['started'],
        'byte_stream': byte_stream,
        'started_at': STATE['started_at'], 'run_out': STATE['run_out'],
        'success_registry': success_registry, 'cleanup_success': False,
        'task_id': _task_id_from_output(run_out),
        'pause_file': pause_file,
        'byte_plan': (run_out[:-6] + '.byte-plan.json') if byte_stream else '',
        'source_identity': _source_identity(accounts),
        'settings': settings_snapshot,
        'attempt_no': attempt_no,
    })
    try:
        if resume_record:
            history = dict(resume_record)
            attempt = attempt_no
            attempts = list(history.get('attempts') or [])
            attempts.append({'attempt': attempt, 'started_at': STATE['started_at']})
            history.update(
                updated_at=time.time(), status='running', resumable=False,
                resume_blocked_reason='', stopped_at=None,
                stop_reason='', stop_message='', stop_error='',
                attempt_no=attempt, attempts=attempts,
                settings=settings_snapshot, threads=threads, processes=processes,
                total_threads=actual_total_threads, version=APP_VERSION)
        else:
            history = _new_task_history_record(
                accounts, total, processes, threads, run_out, STATE['started_at'],
                byte_stream=byte_stream, settings=settings_snapshot,
                source_identity=_source_identity(accounts),
                success_registry=success_registry)
            history['total_threads'] = actual_total_threads
        history['pause_file'] = pause_file
        _write_task_history_record(history)
        _write_resume_manifest(history)
    except (OSError, TypeError, ValueError):
        # 工作进程已经启动；摘要写入失败不能把成功的启动伪装成失败。
        pass
    _TASK_HISTORY_CACHE.update(task_id='', signature=None, written_at=0.0)
    return {'ok': True, 'pid': proc.pid, 'threads': threads, 'processes': processes,
            'limit': limit, 'total': total, 'byte_stream': byte_stream,
            'total_threads': actual_total_threads,
            'task_id': _task_id_from_output(run_out),
            'resumed': bool(resume_record),
            'attempt_no': attempt_no}


def _count_device_slots():
    """Return the current persistent device count without worker imports."""
    device_key = hashlib.sha256(DEVICE_ORIGIN.encode()).hexdigest()[:24]
    device_dir = os.path.join(DEVICE_ROOT, device_key, 'devices')
    try:
        return sum(1 for item in os.scandir(device_dir) if item.is_dir())
    except OSError:
        return 0


def _reset_run_artifacts(processes):
    """Synchronously remove the previous run before a new worker can be polled."""
    import glob
    paths = [LIVE]
    if int(processes) > 1:
        paths.extend(glob.glob(os.path.join(HERE, 'data', 'live-p*.json')))
        paths.extend(glob.glob(os.path.join(HERE, 'data', 'mp-p*.jsonl')))
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass
    _LIVE_CACHE.update(at=0.0, data=None)
    with _RESULT_PROGRESS_LOCK:
        _RESULT_PROGRESS.clear()
    with _RESULT_QUERY_LOCK:
        _RESULT_QUERY_CACHE.clear()


def clear_devices():
    """Remove only this project's persistent device pool while it is idle."""
    if is_running():
        return {'error': '任务运行中，请先停止任务再清空设备'}
    root = os.path.realpath(DEVICE_ROOT)
    data_root = os.path.realpath(os.path.join(HERE, 'data'))
    if root == data_root or not root.startswith(data_root + os.sep):
        return {'error': '设备目录不安全，已拒绝清空'}
    if os.path.islink(DEVICE_ROOT):
        return {'error': '设备目录是符号链接，已拒绝清空'}
    if not os.path.exists(root):
        cleared = 0
        _clear_live_device_counts()
        return {'ok': True, 'cleared': cleared}
    # Keep this maintenance endpoint independent from worker-only packages:
    # the web interpreter may not have portalocker installed.  Counting slot
    # directories is sufficient because the whole project-owned pool is
    # removed immediately afterwards.
    key = hashlib.sha256(DEVICE_ORIGIN.encode()).hexdigest()[:24]
    devices = os.path.join(root, key, 'devices')
    try:
        cleared = sum(1 for entry in os.scandir(devices) if entry.is_dir())
    except OSError:
        cleared = 0
    tombstone = f'{root}.clearing-{os.getpid()}-{time.time_ns()}'
    os.replace(root, tombstone)
    try:
        shutil.rmtree(tombstone)
    except OSError as exc:
        return {'error': f'设备目录已移出，但清理失败：{type(exc).__name__}'}
    _clear_live_device_counts()
    return {'ok': True, 'cleared': cleared}


def _clear_live_device_counts():
    """Keep an idle dashboard consistent with the pool removed on disk."""
    try:
        with open(LIVE, encoding='utf-8') as handle:
            live = json.load(handle)
        if isinstance(live, dict):
            live.update(device_registered=0, device_ready=0,
                        device_in_use=0, device_registering=0)
            atomic_json_replace(LIVE, live)
    except (OSError, ValueError, TypeError):
        pass
    _LIVE_CACHE.update(at=0.0, data=None)


def stop_job():
    record = _active_task_record()
    if not record:
        return {'error': '没有正在跑的任务'}
    pid, pgid = int(record['pid']), int(record['pgid'])
    if IS_WINDOWS:
        forced, stopped = stop_windows_process_tree(pid, timeout=2.0)
        proc = STATE.get('proc')
        if proc is not None:
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        if stopped:
            _clear_task_record()
            STATE['proc'] = None
            cleanup = _finalize_success_cleanup(record)
            outcome = _write_stop_outcome(
                'user_manual_stop', forced=forced, cleanup=cleanup)
            resumed = _mark_task_resumable(
                record, 'user_manual_stop', forced=forced)
            if resumed:
                outcome.update(resumable=bool(resumed.get('resumable')),
                               unknown_inflight=int(resumed.get('unknown_inflight') or 0),
                               task_id=resumed.get('id'))
        else:
            outcome = {'stop_reason': 'stop_failed',
                       'stop_message': 'Windows 任务进程树仍未退出'}
        _LIVE_CACHE.update(at=0.0, data=None)
        return {'ok': stopped, 'pid': pid, 'pgid': pgid, 'forced': forced,
                **outcome,
                **({} if stopped else {'error': 'Windows 任务进程树仍未退出'})}
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    proc = STATE.get('proc')
    # SIGTERM normally ends the worker immediately.  Two seconds is enough for
    # buffers/final state, while keeping the Stop request responsive.
    deadline = time.monotonic() + 2.0
    while _group_alive(pgid) and time.monotonic() < deadline:
        if proc is not None:
            proc.poll()  # reap the direct child so a zombie cannot keep the group "alive"
        time.sleep(0.05)
    forced = _group_alive(pgid)
    if forced:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc is not None:
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
    stopped = not _group_alive(pgid)
    if stopped:
        _clear_task_record()
        STATE['proc'] = None
        cleanup = _finalize_success_cleanup(record)
        outcome = _write_stop_outcome(
            'user_manual_stop', forced=forced, cleanup=cleanup)
        resumed = _mark_task_resumable(
            record, 'user_manual_stop', forced=forced)
        if resumed:
            outcome.update(resumable=bool(resumed.get('resumable')),
                           unknown_inflight=int(resumed.get('unknown_inflight') or 0),
                           task_id=resumed.get('id'))
    else:
        outcome = {'stop_reason': 'stop_failed',
                   'stop_message': '任务进程组仍未退出'}
    _LIVE_CACHE.update(at=0.0, data=None)
    return {'ok': stopped, 'pid': pid, 'pgid': pgid, 'forced': forced,
            **outcome,
            **({} if stopped else {'error': '任务进程组仍未退出'})}


def pause_job():
    """Request a cooperative pause without cancelling inflight accounts."""
    record = _active_task_record()
    if not record:
        return {'error': '没有正在跑的任务'}
    if not record.get('byte_stream'):
        return {'error': '只有 V8.18 字节流任务支持安全暂停'}
    pause_file = str(record.get('pause_file') or
                     (str(record.get('run_out') or '')[:-6] + '.pause-request'))
    if not pause_file:
        return {'error': '暂停请求路径无效'}
    os.makedirs(os.path.dirname(pause_file), exist_ok=True)
    atomic_json_replace(pause_file, {
        'requested_at': time.time(), 'task_id': record.get('task_id'),
        'mode': 'drain_inflight',
    })
    STATE['detected_stop_reason'] = 'paused'
    try:
        with open(LIVE, encoding='utf-8') as handle:
            live = json.load(handle)
        if isinstance(live, dict):
            live.update(pause_requested=True, status='pausing')
            live['startup'] = dict(live.get('startup') or {}, phase='pausing',
                                   message='正在暂停：等待已领取线程完成')
            atomic_json_replace(LIVE, live)
    except (OSError, ValueError, TypeError):
        pass
    task_id = str(record.get('task_id') or '')
    history = _read_task_history_record(task_id) if task_id else None
    if history:
        history.update(status='pausing', pause_requested_at=time.time(),
                       pause_file=pause_file, updated_at=time.time())
        _write_task_history_record(history)
    _LIVE_CACHE.update(at=0.0, data=None)
    return {'ok': True, 'pausing': True, 'task_id': task_id,
            'message': '暂停请求已发送；正在等待已领取线程完成'}


def resume_task(task_id):
    """Resume one byte-stream history item with its immutable original settings."""
    return start_job('', 1, 0, resume_task_id=str(task_id or ''))


# ----------------------------------------------------------- upload finalize
_UPLOAD_WORKERS = set()
_UPLOAD_WORKERS_LOCK = threading.Lock()


def _finish_uploaded_path(path, progress=None):
    """Select a safe completed upload and schedule its reusable index asynchronously."""
    archived_task_id = ''
    reset_task_view = False
    with _LOCK:
        if is_running():
            STATE['pending_accounts'] = path
            STATE['take_pending'] = True
        else:
            archived_task_id = _archive_current_task_before_source_switch()
            STATE['accounts'] = path
            STATE['pending_accounts'] = None
            STATE['take_pending'] = False
            reset_task_view = True
        _remember_accounts(path)
        _ACCOUNT_CACHE.clear()
    info = dict(analyse_accounts(path, progress=progress, wait=False))
    counts = source_counts(path)
    if counts:
        info['upload_counts'] = counts
    info.update(uploaded=True, reset_task_view=reset_task_view,
                archived_task_id=archived_task_id)
    return info


def _process_upload_session(upload_id):
    """Background finalize/extract/analyse worker for a resumable upload."""
    try:
        current = session_record(UPLOAD_DIR, upload_id)
        path = str(current.get('final_path') or '')
        if not path or not os.path.exists(path):
            path = finalize_session(UPLOAD_DIR, upload_id)
            update_session(UPLOAD_DIR, upload_id, final_path=path)
        current = session_record(UPLOAD_DIR, upload_id)
        size = os.path.getsize(path)
        stage_reads = dict(current.get('stage_reads') or {})
        stream_ready = _use_byte_stream(path)
        update_session(UPLOAD_DIR, upload_id, phase='preparing', processed=0,
                       process_total=size,
                       message=('正在发布超大文件任务源' if stream_ready
                                else '正在解析总数并生成稀疏下标索引'),
                       stage_reads=stage_reads)

        def progress(done, total):
            stage_reads['preparation'] = done
            update_session(UPLOAD_DIR, upload_id, phase='preparing',
                           processed=done, process_total=total,
                           message=('正在发布超大文件任务源' if stream_ready
                                    else '正在解析总数并生成稀疏下标索引'),
                           stage_reads=dict(stage_reads))

        result = _finish_uploaded_path(path, progress=progress)
        result['stage_reads'] = dict(stage_reads)
        update_session(UPLOAD_DIR, upload_id, phase='done', processed=size,
                       process_total=size, message='处理完成', result=result,
                       stage_reads=dict(stage_reads), error='')
    except Exception as exc:                                      # noqa: BLE001
        message = str(exc) if isinstance(exc, UploadError) \
            else f'{type(exc).__name__}: {exc}'
        try:
            update_session(UPLOAD_DIR, upload_id, phase='error', error=message,
                           message='处理失败')
        except UploadError:
            pass
    finally:
        with _UPLOAD_WORKERS_LOCK:
            _UPLOAD_WORKERS.discard(upload_id)


def _ensure_upload_worker(upload_id):
    """Start at most one processor per session; restart survives web reloads."""
    with _UPLOAD_WORKERS_LOCK:
        if upload_id in _UPLOAD_WORKERS:
            return False
        _UPLOAD_WORKERS.add(upload_id)
    threading.Thread(target=_process_upload_session, args=(upload_id,),
                     daemon=True).start()
    return True


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def _send(self, body: bytes, ctype='application/json; charset=utf-8'):
        # The Tencent public path occasionally leaves a reused HTTP/1.1
        # connection half-open while the 29 KiB inline page is being sent.
        # Compress the document and close only that response; API polling can
        # keep using persistent connections normally.
        is_page = ctype.lower().startswith('text/html')
        encoded = is_page and 'gzip' in (self.headers.get('Accept-Encoding') or '').lower()
        if encoded:
            import gzip
            body = gzip.compress(body, compresslevel=6)
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        if encoded:
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        if is_page:
            self.close_connection = True
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value):
        self._send(json.dumps(value, ensure_ascii=False).encode('utf-8'))

    def _local_file_request_allowed(self):
        """Only the loopback UI may ask the service to read a machine path."""
        if not LOCAL_FILE_ACCESS:
            return False
        client = str((getattr(self, 'client_address', None) or ('',))[0])
        host = (self.headers.get('Host') or '').strip()
        try:
            client_loopback = ipaddress.ip_address(client).is_loopback
        except ValueError:
            client_loopback = False
        try:
            from urllib.parse import urlsplit
            host_name = urlsplit('//' + host).hostname or ''
            host_loopback = (host_name == 'localhost'
                             or ipaddress.ip_address(host_name).is_loopback)
        except ValueError:
            host_loopback = False
        return client_loopback and host_loopback

    def do_GET(self):
        try:
            return self._do_get()
        except Exception as exc:                                   # noqa: BLE001
            import traceback
            err = traceback.format_exc()
            log_path = os.path.join(HERE, 'data', 'web-error.log')
            try:
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                with open(log_path, 'a', encoding='utf-8') as handle:
                    handle.write(f'--- {time.strftime("%F %T")} GET {self.path}\n{err}\n')
            except OSError:
                pass
            try:
                return self._json({'error': f'后端异常：{type(exc).__name__}: {exc}'})
            except Exception:
                pass

    def _do_get(self):
        if self.path.startswith('/api/') and not self._authorized():
            return self._json({'error': '请先输入密码', 'need_login': True})
        if self.path.startswith('/api/upload-status'):
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            upload_id = (query.get('id') or [''])[0]
            try:
                status = session_status(UPLOAD_DIR, upload_id)
                # Polling also revives processing after a web-service restart;
                # the in-memory worker registry is deliberately not durable.
                if status.get('phase') in ('queued', 'validating', 'extracting',
                                           'analyzing', 'preparing'):
                    _ensure_upload_worker(upload_id)
                return self._json(status)
            except UploadError as exc:
                return self._json({'error': str(exc)})
        if self.path.startswith('/api/task-history'):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            # 先固化最新一帧，再列出历史；只写摘要，不扫描结果正文。
            try:
                _sync_task_history(live_state())
            except (OSError, TypeError, ValueError):
                pass
            return self._json(task_history(
                int((q.get('page') or ['1'])[0] or 1),
                int((q.get('limit') or ['20'])[0] or 20),
                (q.get('query') or [''])[0]))
        if self.path.split('?', 1)[0] == '/au':
            if not self._authorized():
                return self._json({'error': '请先在主页登录，再打开 AU 查看页', 'need_login': True})
            from au_view import AU_PAGE
            return self._send(AU_PAGE.encode('utf-8'), 'text/html; charset=utf-8')
        if self.path.startswith('/api/au-results'):
            from urllib.parse import urlparse, parse_qs
            from au_view import public_au_page
            q = parse_qs(urlparse(self.path).query)
            result = self._results('all', min(100, max(1, int((q.get('limit') or ['100'])[0]))),
                (q.get('query') or [''])[0], int((q.get('page') or ['1'])[0]),
                (q.get('task_id') or [''])[0])
            return self._json(public_au_page(result))
        if self.path.startswith('/api/results'):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            return self._json(self._results(
                (q.get('status') or ['all'])[0],
                int((q.get('limit') or ['60'])[0] or 60),
                (q.get('query') or [''])[0],
                int((q.get('page') or ['1'])[0] or 1),
                (q.get('task_id') or [''])[0],
                preview=(q.get('preview') or ['1'])[0] != '0'))
        if self.path.startswith('/api/export'):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            want = (q.get('status') or [''])[0].strip()
            fmt = (q.get('fmt') or ['txt'])[0]
            return self._export(want, fmt, (q.get('task_id') or [''])[0])
        if self.path.startswith('/api/api-config'):
            current, storage = proxy_api(with_path=True)
            defaults, defaults_storage = global_task_settings(with_path=True)
            return self._json({'api': mask_api(current),
                               'has_num': '{num}' in (current or ''),
                               'configured': bool(current),
                               'storage': storage,
                               'task_defaults': defaults,
                               'task_defaults_storage': defaults_storage})
        if self.path.startswith('/api/live'):
            return self._json(read_live())
        if self.path.startswith('/api/diagnostics/download'):
            return self._download_diagnostics()
        if self.path.startswith('/api/diagnostics'):
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            result = {'runtime': runtime_environment(),
                      **diagnostic_capture_state()}
            if (query.get('benchmark') or ['0'])[0] in ('1', 'true', 'yes'):
                if result['running']:
                    result['benchmark_error'] = '任务运行中，不执行 CPU 基准以免干扰'
                else:
                    result['benchmark'] = runtime_benchmark()
            return self._json(result)
        if self.path.startswith('/api/accounts'):
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            default = STATE['accounts']
            target = (query.get('path') or [default])[0] or default
            if not target:
                return self._json({
                    'name': '', 'path': '', 'total': 0, 'valid_total': 0,
                    'format_error': 0, 'size': 0, 'empty_selection': True,
                    'source_state': 'empty',
                })
            if not _path_allowed(target):
                return self._json({'error': '只允许读取当前任务文件或 uploads 目录下的文件'})
            info = dict(analyse_accounts(target, wait=False))
            if (os.path.realpath(target) == os.path.realpath(STATE['accounts'])
                    and _source_waiting_for_new_task()):
                info['reset_task_view'] = True
            return self._json(info)
        if self.path.startswith('/api/account-files'):
            return self._json(account_file_history())
        if self.path.startswith('/api/local-file-capability'):
            return self._json({'enabled': self._local_file_request_allowed()})
        if self.path.split('?', 1)[0] == '/api/device-profile-templates':
            from fastcheck.device_profiles import PROFILE_TEMPLATE_POOL
            return self._json(PROFILE_TEMPLATE_POOL.describe())
        if self.path.startswith('/api/state'):
            return self._json({'running': is_running(),
                               'accounts': STATE['accounts'],
                               'threads': STATE['threads'], 'limit': STATE['limit'],
                               'pid': _running_pid(),
                               'log_tail': tail_log()})
        self._send(PAGE.encode('utf-8'), 'text/html; charset=utf-8')

    def _results(self, want, limit=60, query='', page=1, task_id='', preview=False):
        """按状态分页查询当前任务或一个安全的历史任务标识。

        jsonl 是追加写的，历史批次都堆在同一个文件里；如果不过滤，
        页面筛出 2 万条超时、而顶部只有 3 条，因为顶部只统计当前任务。
        这里用 STATE['started'] 做下界：只保留本轮开始后写入的行。
        """
        limit = max(1, min(500, int(limit)))
        page = max(1, int(page or 1))
        want = (want or 'all').strip()
        query = str(query or '').strip().casefold()
        if not preview:
            query = query[:128]
        task_id = str(task_id or '').strip()
        if task_id and not _TASK_ID_RE.fullmatch(task_id):
            return {'error': '历史任务标识无效', 'total': 0, 'rows': [],
                    'status': want, 'query': query, 'page': 1, 'pages': 1,
                    'has_prev': False, 'has_next': False}
        # Hydrate STATE from task-process.json after a controller restart while
        # workers are still alive.  Finished tasks no longer have that process
        # record, so fall back to live.json below.
        _active_task_record()
        cutoff = 0
        own = ''
        completed_live = {}
        if task_id:
            paths = _task_result_sources(task_id)
            scoped = bool(paths)
        else:
            cutoff = STATE.get('started_at') or 0
            own = STATE.get('run_out') or ''
            if not cutoff and not (own and os.path.exists(own)):
                try:
                    with open(LIVE, encoding='utf-8') as handle:
                        value = json.load(handle)
                    if isinstance(value, dict):
                        completed_live = value
                except (OSError, ValueError, TypeError):
                    pass
            paths = _result_sources(completed_live)
            live_scoped = bool(completed_live and paths and
                               (completed_live.get('done') is not None or
                                completed_live.get('total') is not None))
            scoped = (bool(own and os.path.exists(own)) or bool(cutoff) or
                      live_scoped)
        eligible_paths = []
        for path in paths:
            try:
                if cutoff and os.path.getmtime(path) < cutoff - 5:
                    continue
            except OSError:
                continue
            eligible_paths.append(path)
        paths = eligible_paths
        if preview:
            response = _bounded_result_preview(paths if scoped else [], want, query, limit)
            response.update(scoped=scoped, task_id=task_id)
            return response
        try:
            descriptors = [_resolve_result_ledger(path) for path in paths]
        except RuntimeError as exc:
            return {'error': str(exc), 'total': 0, 'rows': [],
                    'status': want, 'query': query, 'scoped': scoped,
                    'task_id': task_id, 'page': 1, 'pages': 1,
                    'has_prev': False, 'has_next': False}
        if paths and all(descriptors):
            response = _ledger_result_page(paths, want, query, limit, page)
            response.update(scoped=scoped, task_id=task_id)
            if not scoped:
                response.update(total=0, rows=[])
            return response
        # Status-only filters are refreshed every second by the page.  Advance
        # each file's cached byte offset and combine bounded recent deques;
        # never rescan millions of completed rows merely to notice an append.
        if not query:
            snapshots = []
            for path in paths:
                try:
                    if cutoff and os.path.getmtime(path) < cutoff - 5:
                        continue
                except OSError:
                    continue
                snapshots.append((path, _indexed_result_snapshot(path, want, 0)))
            total = sum(snapshot['total'] for _, snapshot in snapshots)
            pages = max(1, (total + limit - 1) // limit)
            page = min(page, pages)
            skip = (page - 1) * limit
            rows = []
            for path, snapshot in snapshots:
                if skip >= snapshot['total']:
                    skip -= snapshot['total']
                    continue
                take = min(limit - len(rows), snapshot['total'] - skip)
                if take > 0:
                    rows.extend(_indexed_result_snapshot(
                        path, want, take, skip=skip)['rows'])
                skip = 0
                if len(rows) >= limit:
                    break
            revision = '|'.join(snapshot['revision']
                                for _, snapshot in snapshots)
            return {'total': total if scoped else 0,
                    'rows': rows if scoped else [],
                    'status': want, 'query': query, 'scoped': scoped,
                    'revision': revision, 'incremental': True,
                    'task_id': task_id,
                    'page': page, 'pages': pages,
                    'has_prev': page > 1, 'has_next': page < pages}

        # Arbitrary account searches are explicit operations.  Their matching
        # offsets are cached, so page changes never rescan a multi-million-row
        # file and the browser still receives only one bounded page.
        snapshots = []
        for path in paths:
            try:
                if cutoff and os.path.getmtime(path) < cutoff - 5:
                    continue
            except OSError:
                continue
            snapshots.append((path, _query_result_snapshot(
                path, want, query, 0)))
        total = sum(snapshot['total'] for _, snapshot in snapshots)
        pages = max(1, (total + limit - 1) // limit)
        page = min(page, pages)
        skip = (page - 1) * limit
        rows = []
        for path, snapshot in snapshots:
            if skip >= snapshot['total']:
                skip -= snapshot['total']
                continue
            take = min(limit - len(rows), snapshot['total'] - skip)
            if take > 0:
                rows.extend(_query_result_snapshot(
                    path, want, query, take, skip=skip)['rows'])
            skip = 0
            if len(rows) >= limit:
                break
        revision = '|'.join(snapshot['revision']
                            for _, snapshot in snapshots)
        return {'total': total if scoped else 0,
                'rows': rows if scoped else [],
                'status': want, 'query': query, 'scoped': scoped,
                'revision': revision, 'incremental': True,
                'task_id': task_id,
                'page': page, 'pages': pages,
                'has_prev': page > 1, 'has_next': page < pages}

    def _export(self, want, fmt, task_id=''):
        """导出结果：账号导出是 账号----密码，明细导出是四列 CSV。

        want='all' 时账号导出按分类打包（每类一个 txt），明细导出是一条 CSV。
        同样按 STATE['started'] 限定在本轮任务范围内。
        """
        want = str(want or 'all').strip() or 'all'
        fmt = 'csv' if str(fmt or '').strip() == 'csv' else 'txt'
        task_id = str(task_id or '').strip()
        if task_id and not _TASK_ID_RE.fullmatch(task_id):
            return self._json({'error': '历史任务标识无效'})
        _active_task_record()
        completed_live = {}
        if not task_id and not STATE.get('started_at'):
            try:
                with open(LIVE, encoding='utf-8') as handle:
                    value = json.load(handle)
                if isinstance(value, dict):
                    completed_live = value
            except (OSError, ValueError, TypeError):
                pass
        paths = (_task_result_sources(task_id) if task_id
                 else _result_sources(completed_live))
        cutoff = 0 if task_id else (STATE.get('started_at') or 0)
        eligible_paths = []
        for path in paths:
            try:
                if cutoff and os.path.getmtime(path) < cutoff - 5:
                    continue
            except OSError:
                continue
            eligible_paths.append(path)
        paths = eligible_paths
        try:
            descriptors = [_resolve_result_ledger(path) for path in paths]
        except RuntimeError as exc:
            return self._json({'error': str(exc)})
        if paths and all(descriptors):
            return self._export_ledgers(paths, want, fmt, descriptors)
        return self._json({
            'error': ('结果索引未就绪，已拒绝扫描源账号文件；'
                      '请等待当前分片建立索引，历史任务需先迁移；'
                      '旧任务没有耐久索引，已禁用大文件无界导出')})

    def _export_ledgers(self, paths, want, fmt, descriptors=None):
        """写出简化后的本地导出：分类账号----密码，或四列明细 CSV。"""
        import csv as _csv
        import shutil as _shutil
        import tempfile as _tempfile
        import zipfile as _zipfile
        from datetime import datetime, timedelta, timezone
        exported_at = datetime.now(timezone(timedelta(hours=8))).strftime(
            '%Y%m%d-%H%M%S')
        export_dir = os.path.join(HERE, 'data')
        os.makedirs(export_dir, exist_ok=True)
        descriptors = [item for item in
                       (descriptors or [_resolve_result_ledger(path)
                                        for path in paths]) if item]
        spool = []

        def _spool(suffix):
            handle, path = _tempfile.mkstemp(
                prefix='.export-', suffix=suffix, dir=export_dir)
            os.close(handle)
            spool.append(path)
            return path

        def _rows(status):
            for item in descriptors:
                yield from _iter_ledger_export_rows(item, status)

        def _account_rows(status):
            for item in descriptors:
                yield from _iter_ledger_export_accounts(item, status)

        body = None
        payload_kind = 'txt'
        label_status = want
        written = 0
        skipped = 0
        try:
            if fmt == 'csv':
                body = _spool('.csv')
                payload_kind = 'csv'
                with open(body, 'w', encoding='utf-8', newline='') as output:
                    writer = _csv.writer(output)
                    writer.writerow(EXPORT_DETAIL_FIELDS)
                    for row in _rows(want):
                        writer.writerow(_export_detail_cells(row))
                        written += 1
            else:
                parts = []
                for status in _export_categories(descriptors, want):
                    part = _spool('.txt')
                    lines = 0
                    with open(part, 'w', encoding='utf-8', newline='') as output:
                        for email, password in _account_rows(status):
                            line = _export_account_values(email, password)
                            if line is None:
                                skipped += 1
                                continue
                            output.write(line)
                            lines += 1
                    written += lines
                    if lines:
                        parts.append((status, part, lines))
                if len(parts) > 1:
                    body = _spool('.zip')
                    # These files are already compact account/password text.
                    # ZIP_STORED avoids a long CPU-bound compression pass and
                    # still provides one convenient multi-category download.
                    with _zipfile.ZipFile(body, 'w',
                                          _zipfile.ZIP_STORED) as bundle:
                        for status, part, lines in parts:
                            bundle.write(
                                part, arcname=_export_part_name(status, lines))
                    payload_kind = 'zip'
                elif parts:
                    body = parts[0][1]
                    label_status = parts[0][0]
                else:
                    body = _spool('.txt')
            size = os.path.getsize(body)
            ctype = {'csv': 'text/csv; charset=utf-8',
                     'txt': 'text/plain; charset=utf-8',
                     'zip': 'application/zip'}[payload_kind]
            name, display_name = export_filenames(
                label_status, payload_kind, exported_at)
            from urllib.parse import quote as _quote
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header(
                'Content-Disposition', f'attachment; filename="{name}"')
            self.send_header('X-Export-Filename', _quote(display_name, safe=''))
            self.send_header('X-Export-Count', str(written))
            self.send_header('X-Export-Skipped', str(skipped))
            self.send_header('Content-Length', str(size))
            self.end_headers()
            with open(body, 'rb') as source:
                _shutil.copyfileobj(source, self.wfile, length=1024 * 1024)
        finally:
            for path in spool:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def _authorized(self):
        """只接受名称和值均完整匹配的登录 Cookie。"""
        import hmac
        from http.cookies import CookieError, SimpleCookie
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get('Cookie') or '')
        except CookieError:
            return False
        token = cookies.get('gsa_auth')
        return token is not None and hmac.compare_digest(
            token.value.encode('utf-8'), _cookie_token().encode('ascii'))

    def do_POST(self):
        try:
            return self._do_post()
        except Exception as exc:                                   # noqa: BLE001
            import traceback
            err = traceback.format_exc()
            log_path = os.path.join(HERE, 'data', 'web-error.log')
            try:
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                with open(log_path, 'a', encoding='utf-8') as handle:
                    handle.write(f'--- {time.strftime("%F %T")} POST {self.path}\n{err}\n')
            except OSError:
                pass
            try:
                return self._json({'error': f'后端异常：{type(exc).__name__}: {exc}',
                                   'trace': err.splitlines()[-3:]})
            except Exception:
                pass

    def _do_post(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if length < 0:
                raise ValueError('negative Content-Length')
        except ValueError:
            self.close_connection = True
            return self._json({'error': 'Content-Length 必须是非负整数'})
        content_type = (self.headers.get('Content-Type') or '').lower()
        is_upload_chunk = (self.path.startswith('/api/upload/chunk') and
                           'application/octet-stream' in content_type)
        if is_upload_chunk:
            if not self._authorized():
                self.close_connection = True
                return self._json({'error': '请先输入密码', 'need_login': True})
            if length <= 0 or length > UPLOAD_PART_BYTES:
                self.close_connection = True
                return self._json({'error': '上传分片大小无效'})
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            try:
                result = append_session(
                    self.rfile, UPLOAD_DIR, (query.get('id') or [''])[0],
                    int((query.get('offset') or ['-1'])[0]), length)
            except (UploadError, ValueError) as exc:
                self.close_connection = True
                return self._json({'error': str(exc)})
            return self._json(result)
        is_stream_upload = (self.path.startswith('/api/upload') and
                            'application/octet-stream' in content_type)
        if is_stream_upload:
            # 大文件在读取请求体前完成鉴权和大小校验。拒绝时关闭连接，
            # 避免未读字节污染后续 HTTP 请求。
            if not self._authorized():
                self.close_connection = True
                return self._json({'error': '请先输入密码', 'need_login': True})
            if length > MAX_UPLOAD_BYTES:
                self.close_connection = True
                return self._json({'error': f'文件过大（上限 {MAX_UPLOAD_GB}GB）'})
            if self.headers.get('Content-Encoding'):
                self.close_connection = True
                return self._json({'error': '新版上传不再压缩，请刷新页面后重试'})
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            name = (query.get('name') or ['accounts.txt'])[0]
            return self._json(self._upload_stream(name, length))
        if length > MAX_JSON_BYTES:
            self.close_connection = True
            return self._json({'error': '请求内容过大（上限 64MB）'})
        # POST /api/stop has no request body.  Keep the transport body empty
        # while validating Content-Length; substituting ``{}`` before this
        # check made a valid zero-byte request look like an interrupted upload
        # (expected 0 bytes, received 2 bytes).
        raw = self.rfile.read(length) if length else b''
        if len(raw) != length:
            return self._json({'error':
                f'上传中断：应收到 {length} 字节，实际收到 {len(raw)} 字节，请重试'})

        try:
            payload = json.loads((raw or b'{}').decode('utf-8'))
        except ValueError:
            return self._json({'error': '请求体不是合法 JSON'})
        if not isinstance(payload, dict):
            return self._json({'error': '请求体必须是 JSON 对象'})
        if not self.path.startswith('/api/login') and not self._authorized():
            return self._json({'error': '请先输入密码', 'need_login': True})

        if self.path.startswith('/api/set-api'):
            raw = str(payload.get('api') or '')
            if not raw.strip():
                return self._json({'error': '接口地址不能为空'})
            if re.search(r'(?i)(?:password|passwd|pwd|token|key)=\*{3}(?:&|$)', raw):
                return self._json({'error': '这是页面隐藏后的地址，不会覆盖真实密码；'
                                          '请粘贴供应商给的完整接口'})
            fixed = normalize_api(raw)
            if '{num}' not in fixed:
                return self._json({'error': '无法识别 num 参数，请确认地址里有 num=数字'})
            try:
                validate_proxy_api(fixed)
                storage = save_api(fixed)
            except (OSError, ValueError) as exc:
                return self._json({'error': f'保存接口失败: {exc}'})
            return self._json({'ok': True, 'api': mask_api(fixed),
                               'storage': storage})
        if self.path.startswith('/api/set-global-task-settings'):
            try:
                settings, storage = save_global_task_settings(payload)
            except (OSError, ValueError) as exc:
                return self._json({'error': f'保存全局参数失败: {exc}'})
            return self._json({'ok': True, 'task_defaults': settings,
                               'storage': storage})
        if self.path.startswith('/api/login'):
            if str(payload.get('password') or '') != PASSWORD:
                return self._json({'error': '密码不对'})
            body = json.dumps({'ok': True}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Set-Cookie',
                             f'gsa_auth={_cookie_token()}; Path=/; Max-Age=604800; HttpOnly')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if not self._authorized():
            return self._json({'error': '请先输入密码', 'need_login': True})
        if self.path.startswith('/api/upload/init'):
            try:
                return self._json(create_session(
                    UPLOAD_DIR, payload.get('name'), payload.get('size'),
                    payload.get('resume_id') or ''))
            except (UploadError, TypeError, ValueError) as exc:
                return self._json({'error': str(exc)})
        if self.path.startswith('/api/upload/finish'):
            try:
                claimed, status = claim_finalize(UPLOAD_DIR, payload.get('id'))
            except UploadError as exc:
                return self._json({'error': str(exc)})
            if status.get('phase') not in ('done', 'error'):
                _ensure_upload_worker(payload.get('id'))
            return self._json(status)
        if self.path.startswith('/api/upload'):
            return self._json(self._upload(payload))
        if self.path.startswith('/api/delete-account-files'):
            with _LOCK:
                return self._json(delete_account_files(payload.get('ids')))
        if self.path.startswith('/api/delete-account-file'):
            with _LOCK:
                return self._json(delete_account_file(payload.get('id')))
        if self.path.startswith('/api/delete-task-history'):
            return self._json({
                'error': '历史任务只允许查看结果和导出；'
                         '如需继续，请重新拖入原文件并设置起始位置'})
        if self.path.startswith('/api/select-account-file'):
            return self._json(select_account_file(payload.get('id')))
        if self.path.startswith('/api/select-local-file'):
            if not self._local_file_request_allowed():
                return self._json({'error': '本地路径功能仅允许从 127.0.0.1 页面使用'})
            return self._json(select_local_account_path(payload.get('path')))
        if self.path.startswith('/api/diagnostics'):
            with _LOCK:
                return self._json(set_diagnostic_capture(
                    bool(payload.get('enabled')), require_running=True))
        if self.path.startswith('/api/resume-task'):
            with _LOCK:
                return self._json(resume_task(payload.get('id')))
        if self.path.startswith('/api/pause'):
            with _LOCK:
                return self._json(pause_job())
        if self.path.startswith('/api/start'):
            with _LOCK:
                result = start_job(payload.get('accounts') or STATE['accounts'],
                                   payload.get('threads') or 100,
                                   payload.get('limit') or 0,
                                   payload.get('processes') or 1,
                                   bool(payload.get('verify_web')),
                                   int(payload.get('per_ip') or 6),
                                   float(payload.get('ip_ttl') or 50),
                                   float(payload.get('timeout') or 20),
                                   int(payload.get('anisette_workers') or 0),
                                   bool(payload.get('no_register')),
                                   int(payload.get('retry') if payload.get('retry') is not None else 2),
                                   float(payload.get('timeout') or 20),
                                   bool(payload.get('anisette_proxy')),
                                   int(payload.get('device_max_uses')
                                       if payload.get('device_max_uses') is not None else 100),
                                   float(payload.get('timeout') or 20),
                                   int(payload.get('otp_reuse')
                                       if payload.get('otp_reuse') is not None else 15),
                                   int(payload.get('total_concurrency') or 0) or None,
                                   bool(payload.get('debug_mode')), '',
                                   int(payload.get('start_line') or 1))
            return self._json(result)
        if self.path.startswith('/api/stop'):
            with _LOCK:
                return self._json(stop_job())
        if self.path.startswith('/api/clear-devices'):
            with _LOCK:
                return self._json(clear_devices())
        return self._json({'error': 'unknown endpoint'})

    def _download_diagnostics(self):
        if not os.path.isfile(DIAGNOSTIC_RESULT) or not os.path.isfile(DIAGNOSTIC_LOG):
            return self._json({'error': '诊断数据尚未完成'})
        size = os.path.getsize(DIAGNOSTIC_LOG)
        filename = time.strftime('diagnostics-%Y%m%d-%H%M%S.jsonl')
        self.send_response(200)
        self.send_header('Content-Type', 'application/x-ndjson; charset=utf-8')
        self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.send_header('Content-Length', str(size))
        self.end_headers()
        with open(DIAGNOSTIC_LOG, 'rb') as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
        try:
            os.remove(DIAGNOSTIC_RESULT)
        except FileNotFoundError:
            pass

    def _upload(self, payload):
        try:
            path = save_text(UPLOAD_DIR, payload.get('name'), payload.get('content'))
        except UploadError as exc:
            return {'error': str(exc)}
        return self._finish_uploaded_path(path)

    def _upload_stream(self, name, length):
        """Delegate bounded-memory transport to the upload storage module."""
        try:
            path = stream_text(self.rfile, UPLOAD_DIR, name, length,
                               chunk_size=UPLOAD_CHUNK_BYTES)
        except UploadError as exc:
            return {'error': str(exc)}
        return self._finish_uploaded_path(path)

    def _finish_uploaded_path(self, path):
        """Compatibility wrapper for legacy direct uploads."""
        return _finish_uploaded_path(path)

    def log_message(self, *args):
        pass


def tail_log(lines=4, window=65536):
    """只读文件末尾一段，不整文件扫描（16 MiB 日志全扫一次约 32ms）。"""
    try:
        with open(STATE['log'], 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - window))
            chunk = handle.read().decode('utf-8', errors='replace')
    except OSError:
        return []
    rows = [r.rstrip() for r in chunk.splitlines()
            if r.strip() and 'Warning' not in r and 'warnings.warn' not in r]
    return rows[-lines:] if size > window else rows[-lines:]


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ID 校验</title>
<style>
:root{--bg:#f5f7fa;--card:#fff;--line:#e5e7eb;--fg:#111827;--dim:#6b7280;
--blue:#2563eb;--green:#16a34a;--amber:#d97706;--red:#dc2626;--gray:#9ca3af}
*{box-sizing:border-box}
html,body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",
"Hiragino Sans GB","Microsoft YaHei",Arial,sans-serif}
body{margin:0;background:var(--bg);color:var(--fg);
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",
"Hiragino Sans GB","Microsoft YaHei",Arial,sans-serif;
font-size:14px;line-height:1.55;
-webkit-font-smoothing:antialiased;-moz-osx-font-smoothing:grayscale}
a{color:var(--blue);text-decoration:none}
.top{background:#fff;border-bottom:1px solid var(--line);padding:14px 24px;
display:flex;align-items:center;gap:12px;position:sticky;top:0;z-index:20;flex-wrap:wrap}
.top h1{font-size:17px;margin:0;font-weight:700}
.tag{background:#eef2ff;color:#4338ca;font-size:11px;padding:2px 8px;border-radius:6px}
.top .right{margin-left:auto;display:flex;align-items:center;gap:14px;font-size:12px;
color:var(--dim);min-width:0;flex-wrap:wrap}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:5px;vertical-align:middle}

.layout{display:grid;grid-template-columns:minmax(280px,330px) minmax(0,1fr);
gap:16px;padding:16px 24px;align-items:start;width:100%;max-width:100vw}
.layout>*{min-width:0}.layout{overflow:hidden}
@media(max-width:1080px){.layout{grid-template-columns:1fr}}

.panel{background:var(--card);border:1px solid var(--line);border-radius:10px;
min-width:0;overflow:hidden}
.panel>.hd{padding:14px 16px;border-bottom:1px solid var(--line);display:flex;
align-items:center;justify-content:space-between;min-width:0;gap:10px;flex-wrap:wrap}
.panel>.hd>span{min-width:0;max-width:100%;display:flex;gap:8px;flex-wrap:wrap}
.panel>.hd b{font-size:14px}
.panel>.bd{padding:16px;min-width:0}

.field{margin-bottom:14px}
.field>label{display:block;font-size:12px;color:var(--dim);margin-bottom:6px}
.field>label b{color:var(--fg);font-weight:600}
input[type=number],input[type=password],input[type=text],input[type=search],select{font-family:inherit;
width:100%;border:1px solid var(--line);border-radius:8px;padding:8px 10px;
font-size:13px;background:#fff;color:var(--fg);font-variant-numeric:tabular-nums}
input:focus,select:focus{outline:2px solid #bfdbfe;border-color:var(--blue)}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.account-history{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;
align-items:center;margin-bottom:8px}
.account-history select{min-width:0}
.account-history .btn{padding:8px 10px}
.history-modal{position:fixed;inset:0;z-index:90;background:rgba(17,24,39,.45);
display:none;align-items:center;justify-content:center;padding:18px;backdrop-filter:blur(2px)}
.history-modal.show{display:flex}
.history-dialog{width:min(680px,100%);max-height:min(720px,88vh);background:#fff;
border:1px solid var(--line);border-radius:12px;box-shadow:0 20px 55px rgba(15,23,42,.22);
display:flex;flex-direction:column;overflow:hidden}
.history-head,.history-foot{padding:13px 16px;display:flex;align-items:center;
justify-content:space-between;gap:12px}
.history-head{border-bottom:1px solid var(--line)}
.history-head b{font-size:14px}.history-head .hint{margin:0}
.history-toolbar{padding:10px 16px;border-bottom:1px solid var(--line);background:#fafbfc;
display:flex;align-items:center;justify-content:space-between;gap:12px}
.history-toolbar label{display:flex;align-items:center;gap:8px;font-size:12px;font-weight:600}
.history-list{overflow:auto;min-height:120px;padding:4px 0}
.history-item{display:grid;grid-template-columns:20px minmax(0,1fr) auto;gap:10px;
align-items:center;padding:10px 16px;border-bottom:1px solid #f3f4f6;cursor:pointer}
.history-item:last-child{border-bottom:0}.history-item:hover{background:#f8fafc}
.history-item .name{font-size:12.5px;font-weight:600;overflow:hidden;text-overflow:ellipsis;
white-space:nowrap}.history-item .meta{font-size:11px;color:var(--dim);margin-top:2px}
.history-item .state{font-size:10.5px;color:var(--blue);white-space:nowrap}
.history-empty{padding:34px 18px;text-align:center;color:var(--dim);font-size:12px}
.history-foot{border-top:1px solid var(--line);justify-content:flex-end}
.history-foot .btn{padding:8px 14px}
.task-history-dialog{width:min(820px,100%)}
.task-history-search{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;
width:min(420px,100%)}
.task-history-search input{padding:7px 10px;font-size:12px}
.task-history-selectbar{padding:8px 16px;border-bottom:1px solid var(--line);background:#fff;
display:flex;align-items:center;gap:12px}.task-history-selectbar label{display:flex;align-items:center;
gap:7px;font-size:12px;font-weight:600}.task-history-selectbar .hint{margin-right:auto}
.task-history-list{overflow:auto;min-height:180px;max-height:520px}
.task-history-item{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;
align-items:center;padding:13px 16px;border-bottom:1px solid #f0f2f5}
.task-history-item:hover{background:#fafbfc}.task-history-item:last-child{border-bottom:0}
.task-history-main{min-width:0}.task-history-title{display:flex;align-items:center;gap:8px;
font-size:12.5px;font-weight:700;min-width:0}
.task-history-title .file{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.task-history-meta{display:flex;gap:12px;flex-wrap:wrap;margin-top:5px;color:var(--dim);
font-size:11px;font-variant-numeric:tabular-nums}
.task-history-actions{display:flex;gap:7px;align-items:center}
.task-history-actions .btn{padding:6px 10px;font-size:11.5px}
.task-history-status{display:inline-flex;padding:2px 7px;border-radius:999px;background:#eef2ff;
color:#4338ca;font-size:10px;white-space:nowrap}
.task-history-status.running{background:#dbeafe;color:#1d4ed8}
.task-history-status.complete{background:#dcfce7;color:#166534}
.task-history-status.incomplete,.task-history-status.stopped{background:#fef3c7;color:#92400e}
.task-history-pager{display:flex;align-items:center;gap:8px;margin-right:auto;color:var(--dim);
font-size:11.5px}.task-history-pager .btn{padding:5px 10px;font-size:11.5px}
.result-context{display:none;align-items:center;gap:8px;color:#4338ca;font-size:11px}
.result-context.show{display:flex}.result-context .btn{padding:4px 9px;font-size:11px}
@media(max-width:640px){.task-history-item{grid-template-columns:minmax(0,1fr)}
.task-history-actions{grid-column:1;justify-content:flex-end}.task-history-selectbar{flex-wrap:wrap}}
.timeout-detail-cell{display:flex;align-items:center;gap:8px;min-width:210px}
.timeout-detail-cell .summary{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.timeout-detail-btn{flex:none;border:1px solid #bfdbfe;background:#eff6ff;color:#1d4ed8;
border-radius:6px;padding:4px 9px;font-family:inherit;font-size:11px;font-weight:600;cursor:pointer}
.timeout-detail-btn:hover{background:#dbeafe;border-color:#93c5fd}
.timeout-dialog{width:min(760px,100%)}
.timeout-body{padding:16px;overflow:auto;display:grid;gap:14px}
.timeout-account{font-size:13px;font-weight:700;overflow-wrap:anywhere}
.timeout-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.timeout-stat{border:1px solid var(--line);border-radius:8px;padding:10px;background:#fafbfc}
.timeout-stat .k{font-size:10.5px;color:var(--dim);margin-bottom:4px}
.timeout-stat .v{font-size:12px;font-weight:600;overflow-wrap:anywhere}
.timeout-route-title{font-size:12px;font-weight:700;margin-bottom:7px}
.timeout-route{margin:0;padding:0;list-style:none;display:grid;gap:7px}
.timeout-route li{display:grid;grid-template-columns:24px minmax(0,1fr);gap:8px;align-items:start;
font-size:11.5px;padding:8px 10px;border-radius:7px;background:#f8fafc;border:1px solid #eef2f7}
.timeout-route .step{width:22px;height:22px;border-radius:50%;display:grid;place-items:center;
background:#dbeafe;color:#1d4ed8;font-size:10px;font-weight:700}
@media(max-width:640px){.timeout-grid{grid-template-columns:1fr}}
.drop{border:1.5px dashed var(--line);border-radius:8px;padding:16px;text-align:center;
color:var(--dim);font-size:12px;cursor:pointer;transition:.15s}
.drop:hover,.drop.on{border-color:var(--blue);background:#f8fbff;color:var(--blue)}
.btn{border:0;border-radius:8px;padding:10px 18px;font-size:13px;font-weight:600;
cursor:pointer;transition:.15s}
.btn.primary{background:var(--green);color:#fff}
.btn.primary:hover{background:#15803d}
.btn.danger{background:var(--red);color:#fff}
.btn.danger:hover{background:#b91c1c}
.btn.ghost{background:#fff;border:1px solid var(--line);color:var(--fg)}
.btn.danger-outline{background:#fff;border:1px solid #fecaca;color:#b91c1c;
padding:6px 10px;font-size:11.5px;white-space:nowrap}
.btn.danger-outline:hover{background:#fef2f2;border-color:#fca5a5}
.btn:disabled{opacity:.45;cursor:not-allowed}
.task-actions{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.task-actions .btn{padding:10px 12px;white-space:nowrap}
.device-maintenance{margin-top:10px;padding:8px 10px;border:1px solid var(--line);
border-radius:8px;background:#fafbfc;display:flex;align-items:center;
justify-content:space-between;gap:10px}
.device-maintenance .title{font-size:11.5px;font-weight:600;color:#374151}
.device-maintenance .desc{font-size:10.5px;color:var(--dim);margin-left:6px}
.chk{display:flex;align-items:center;gap:7px;font-size:13px;color:var(--fg)}
.hint{font-size:11px;color:var(--dim);line-height:1.5;margin-top:5px}

.stats{display:grid;grid-template-columns:repeat(11,minmax(0,1fr));gap:0;
background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
@media(max-width:1500px){.stats{grid-template-columns:repeat(6,minmax(0,1fr))}}
@media(max-width:760px){.stats{grid-template-columns:repeat(2,minmax(0,1fr))}}
.stat{padding:12px 14px;border-right:1px solid var(--line)}
.stat:last-child{border-right:0}
.stat .k{font-size:11px;color:var(--dim);margin-bottom:4px;white-space:nowrap}
.stat .v{font-size:23px;font-weight:700;letter-spacing:-.3px;
font-family:inherit;font-variant-numeric:tabular-nums;
font-feature-settings:"tnum" 1,"lnum" 1}
.stat .v.sm{font-size:17px}
.v-green{color:var(--green)}.v-red{color:var(--red)}.v-amber{color:var(--amber)}
.v-blue{color:var(--blue)}.v-gray{color:var(--gray)}

.prog{margin-top:12px}
.prog .bar{height:8px;background:#eef1f5;border-radius:6px;overflow:hidden}
.prog .bar>i{display:block;height:100%;width:0;background:var(--blue);transition:width .4s}
.prog .meta{display:flex;justify-content:space-between;font-size:12px;color:var(--dim);
margin-top:7px;font-family:inherit;font-variant-numeric:tabular-nums}
.prog .meta{gap:8px;align-items:flex-start;flex-wrap:wrap}
.progress-right{display:flex;flex-direction:column;align-items:flex-end;gap:3px;
margin-left:auto;max-width:100%;min-width:0;text-align:right;overflow-wrap:anywhere}
.skipped-count{font-size:11px;color:var(--dim)}
.upload-prog{display:none;margin-top:8px}.upload-prog.show{display:block}
.upload-prog .track{height:8px;background:#eef1f5;border-radius:6px;overflow:hidden}
.upload-prog .track>i{display:block;width:0;height:100%;background:var(--blue);
transition:width .15s}.upload-prog.error .track>i{background:var(--red)}
.upload-prog.done .track>i{background:var(--green)}
.upload-prog .meta{display:flex;justify-content:space-between;gap:10px;margin-top:5px;
font-size:11px;color:var(--dim);font-variant-numeric:tabular-nums}
.upload-counts{font-size:12px;line-height:1.65;margin-top:7px;white-space:pre-line;
overflow-wrap:anywhere;font-variant-numeric:tabular-nums;color:var(--dim)}
.upload-prog .meta{flex-wrap:wrap}.upload-prog .meta>span{min-width:0;overflow-wrap:anywhere}
.upload-prog .cancel-row{display:flex;justify-content:flex-end;margin-top:7px}
.upload-prog .cancel-upload{width:auto;padding:6px 12px;border-color:#fecaca;
color:var(--red);font-size:12px;background:#fff}
.upload-prog .cancel-upload:hover{background:#fef2f2}
.pool-meta{display:grid;grid-template-columns:minmax(170px,.7fr) minmax(0,2fr)
minmax(230px,1fr);column-gap:24px;row-gap:8px;align-items:start;
padding:12px 0 6px;border-top:1px solid var(--line);font-size:12px;
line-height:1.75;color:var(--dim)}
.pool-meta>span{min-width:0;overflow-wrap:anywhere}
@media(max-width:1200px){.pool-meta{grid-template-columns:1fr 1fr}
.pool-meta #mIpPool{grid-column:1/-1;grid-row:2}}
@media(max-width:760px){.pool-meta{grid-template-columns:1fr}
.pool-meta #mIpPool{grid-column:auto;grid-row:auto}}
.startup{display:none;margin-bottom:12px;padding:10px 12px;border:1px solid #bfdbfe;
background:#eff6ff;border-radius:8px;color:#1e3a8a;font-size:12px;line-height:1.7}
.startup.show{display:block}.startup b{font-size:13px}.startup .items{display:flex;
gap:18px;flex-wrap:wrap;color:#475569;margin-top:3px}

.tbl{width:100%;border-collapse:collapse;font-size:12.5px}
.tbl th{text-align:left;padding:9px 12px;color:var(--dim);font-weight:500;
font-size:11.5px;border-bottom:1px solid var(--line);background:#fafbfc;white-space:nowrap}
.tbl td{padding:9px 12px;border-bottom:1px solid #f3f4f6;white-space:nowrap;
font-family:inherit;font-variant-numeric:tabular-nums;
font-feature-settings:"tnum" 1,"lnum" 1}
.tbl tr:hover td{background:#fafbfc}
.badge{display:inline-block;padding:1.5px 8px;border-radius:5px;font-size:11px;font-weight:600}
.b-green{background:#dcfce7;color:#166534}
.b-red{background:#fee2e2;color:#991b1b}
.b-amber{background:#fef3c7;color:#92400e}
.b-gray{background:#f3f4f6;color:#4b5563}
.b-blue{background:#dbeafe;color:#1e40af}
.scroll{max-height:520px;max-width:100%;overflow:auto}
.result-tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
.tbl td.pass{font-size:12px;user-select:all;max-width:170px;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap;color:#334155}
.export-progress{display:none;align-items:center;gap:7px;min-width:190px;color:var(--dim);
font-size:11px}.export-progress.show{display:flex}.export-progress .track{position:relative;
width:92px;height:6px;border-radius:999px;background:#e5e7eb;overflow:hidden}
.export-progress .track>i{position:absolute;inset:0 auto 0 -38%;width:38%;border-radius:999px;
background:var(--blue);animation:export-pulse 1.1s ease-in-out infinite}
.export-progress.done .track>i{left:0;width:100%;animation:none;background:var(--green)}
.export-progress.error .track>i{left:0;width:100%;animation:none;background:var(--red)}
@keyframes export-pulse{0%{left:-38%}100%{left:100%}}
.result-pager{display:flex;justify-content:flex-end;align-items:center;gap:8px;
padding:10px 14px;border-top:1px solid var(--line);font-size:12px;color:var(--dim)}
.result-pager .btn{padding:5px 11px;font-size:12px}
.mono,.stat .v,.tbl td,.tbl th{font-family:inherit;
font-variant-numeric:tabular-nums;font-feature-settings:"tnum" 1,"lnum" 1}
#gate{position:fixed;inset:0;background:rgba(17,24,39,.55);z-index:99;display:none;
align-items:center;justify-content:center;backdrop-filter:blur(2px)}
#gate .panel{width:330px}
</style></head><body>

<div class="top">
  <h1>ID 校验</h1>
  <span class="tag">py模型</span>
  <span class="tag" id="versionTag">v__APP_VERSION__</span>
  <div class="right">
    <span id="stateTag"><span class="dot" style="background:#9ca3af"></span>未开始</span>
    <span><span id="runtimeLabel">已运行</span> <b id="runtime">--:--:--</b></span>
    <span>SRP <b id="backend">--</b></span>
    <a href="#" id="logout">换个密码</a>
  </div>
</div>

<div class="layout">
  <!-- 左：任务设置 -->
  <div class="panel">
    <div class="hd"><b>任务设置</b></div>
    <div class="bd">
      <div class="field">
        <label>代理接口 <b id="apiState">未配置</b></label>
        <input type="text" id="api" placeholder="粘贴接口地址，num=1 会自动变成 {num}">
        <div style="display:flex;gap:8px;margin-top:6px">
          <button class="btn ghost" id="saveApi" style="flex:1">保存接口</button>
        </div>
        <div class="hint" id="apiHint"></div>
      </div>

      <div class="field">
        <label>账号文件 <b id="accName">未选择</b></label>
        <div class="account-history">
          <select id="accountHistory">
            <option value="">选择服务器历史文件</option>
          </select>
          <button class="btn ghost" id="manageAccountFiles" type="button">管理历史</button>
        </div>
        <div id="localFileRow" class="account-history" style="display:none;margin-top:8px">
          <input type="text" id="localFilePath"
            placeholder="D:\\data\\accounts.txt（直接读取，不上传）">
          <button class="btn ghost" id="useLocalFile" type="button">直接读取</button>
        </div>
        <div class="drop" id="drop">点击或拖入 .txt / .zip（本地快速复制到安全缓存，远程支持断点续传）</div>
        <input type="file" id="file" accept=".txt,.zip" style="display:none">
        <div class="hint" id="accInfo"></div>
        <div class="upload-counts" id="uploadCounts" aria-live="polite"></div>
        <div class="upload-prog" id="uploadProgress">
          <div class="track"><i id="uploadBar"></i></div>
          <div class="meta"><span id="uploadPercent">0%</span><span id="uploadDetail">--</span></div>
          <div class="cancel-row"><button class="btn ghost cancel-upload" id="cancelUpload"
            type="button" hidden>取消上传</button></div>
        </div>
      </div>

      <div class="field">
        <label>并发分配</label>
        <div class="row2">
          <div><input type="number" id="totalConcurrency" value="800" min="1" max="16000" placeholder="例如 1000">
            <div class="hint">线程数（总并发）</div></div>
          <div><input type="number" id="coreCount" value="8" min="1" max="64" placeholder="例如 8">
            <div class="hint">核心数（进程数）</div></div>
        </div>
        <input type="hidden" id="processes" value="8">
        <input type="hidden" id="threads" value="100">
        <div class="hint" id="concurrencySplit">800 ÷ 8 = 每进程 100 线程</div>
      </div>

      <div class="field">
        <label>起始物理行</label>
        <input type="number" id="startLine" value="1" min="1" max="2147483647"
          placeholder="例如 450000">
        <div class="hint">空行和错误行也计入行号；填 1 从开头，填 450000 从第 450,000 物理行开始</div>
      </div>

      <div class="field">
        <label>代理参数</label>
        <div class="row2" style="margin-bottom:10px">
          <div><input type="number" id="perip" value="6" min="1" max="50">
            <div class="hint">每 IP 条数</div></div>
          <div><input type="number" id="ttl" value="50" min="10" max="600" step="5">
            <div class="hint">IP 有效期/秒</div></div>
        </div>
        <div class="row2">
          <div><input type="number" id="otpreuse" value="15" min="0" max="50">
            <div class="hint">公共头复用次数</div></div>
          <div><input type="number" id="retry" value="2" min="0" max="5">
            <div class="hint">重试次数</div></div>
        </div>
        <div style="margin-top:10px">
          <div><input type="number" id="timeout" value="20" min="3" max="120" step="1">
            <div class="hint">统一超时/秒（各流程分别计时）</div></div>
        </div>
        <div style="margin-top:10px">
          <input type="number" id="deviceMaxUses" value="100" min="0" max="100000">
          <div class="hint">设备使用上限（完成指定条数后自动销毁并换新；0 = 不限）</div>
        </div>
      </div>

      <div class="field">
        <label class="chk"><input type="checkbox" id="vweb"> 默认按 SPD 判断；勾选后 secondaryAuth / au=repair 做 Web 复核，以 Web 结果为准</label>
        <label class="chk" style="margin-top:8px"><input type="checkbox" id="asproxy"> 公共头走代理 <span style="color:var(--amber);font-size:11px">（机房 IP 直连 sidestore 超时时勾）</span></label>
        <label class="chk" style="margin-top:8px"><input type="checkbox" id="debugMode"> 调试模式 <span style="color:var(--amber);font-size:11px">（完整业务明细落库，正常任务不要勾）</span></label>
        <div class="hint" id="globalSettingsHint" style="margin-top:8px">全局参数正在读取…</div>
      </div>

      <div class="task-actions">
        <button class="btn primary" id="start">开始</button>
        <button class="btn ghost" id="pause" disabled>暂停</button>
        <button class="btn danger" id="stop" disabled>停止</button>
        <button class="btn ghost" id="diagnosticToggle">开始诊断</button>
      </div>
      <div class="hint" id="diagnosticHint" style="margin-top:8px">
        诊断默认关闭；看到速度变慢时点击，只从当时开始记录
      </div>
      <details id="profileTemplatePanel" style="margin-top:14px;border:1px solid #dde3ee;border-radius:10px;padding:10px">
        <summary style="cursor:pointer">画像模板池（型号 / 版本 / build / UA 成套）</summary>
        <p class="hint">模板可重复抽取、不消耗。只有新设备注册前抽一次并固定；已注册设备池继续按现有租约复用，旧画像不改。</p>
        <button class="btn ghost" id="loadProfileTemplates" type="button">查看画像模板池</button>
        <div id="profileTemplateSummary" class="hint" style="margin-top:8px"></div>
        <div class="scroll"><table class="tbl"><thead><tr><th>设备型号</th><th>系统</th><th>build</th><th>CFNetwork / Darwin</th><th>UA</th></tr></thead><tbody id="profileTemplateRows"></tbody></table></div>
      </details>
      <div class="device-maintenance">
        <span><span class="title">已注册设备池维护</span><span class="desc" id="devicePoolCount" aria-live="polite">当前设备：读取中…</span></span>
        <button class="btn danger-outline" id="clearDevices">清空设备</button>
      </div>
      <div class="hint" id="hint" style="margin-top:10px"></div>
    </div>
  </div>

  <!-- 右：进度与结果 -->
  <div>
    <div class="panel" style="margin-bottom:16px">
      <div class="hd"><b>进度与结果</b><span class="hint" id="modeHint">本地执行</span></div>
      <div class="bd" style="padding-bottom:0">
        <div class="startup" id="startupPanel">
          <b id="mStartupPhase">正在初始化</b>
          <div class="items">
            <span id="mStartupProxy">代理 IP：等待拉取</span>
            <span id="mStartupDevices">设备：等待读取</span>
            <span id="mStartupHeaders">公共头：等待工作线程</span>
            <span id="mStartupProcesses">进程：等待启动</span>
          </div>
        </div>
        <div class="stats">
          <div class="stat"><div class="k">总数</div><div class="v" id="sTotal">0</div></div>
          <div class="stat"><div class="k">完成</div><div class="v v-blue" id="sDone">0</div></div>
          <div class="stat"><div class="k">剩余</div><div class="v" id="sLeft">0</div></div>
          <div class="stat"><div class="k">当前速度</div><div class="v v-green" id="sRate">0</div></div>
          <div class="stat"><div class="k">密码正确</div><div class="v v-green" id="sValid">0</div></div>
          <div class="stat"><div class="k">密码错误</div><div class="v v-red" id="sWrong">0</div></div>
          <div class="stat"><div class="k">锁定</div><div class="v v-amber" id="sLock">0</div></div>
          <div class="stat"><div class="k">未激活</div><div class="v v-amber" id="sInactive">0</div></div>
          <div class="stat"><div class="k">可疑</div><div class="v v-amber" id="sSuspicious">0</div></div>
          <div class="stat"><div class="k">双重验证</div><div class="v" id="s2fa">0</div></div>
          <div class="stat"><div class="k">不存在</div><div class="v" id="sNF">0</div></div>
          <div class="stat"><div class="k">超时</div><div class="v v-gray" id="sTO">0</div></div>
          <div class="stat"><div class="k">其他</div><div class="v v-gray" id="sOther">0</div></div>
        </div>

        <div class="prog">
          <div class="bar"><i id="bar"></i></div>
          <div class="meta">
            <span><b id="pText">0 / 0</b> <span id="pPct">0%</span></span>
            <div class="progress-right">
              <span id="pSpeed">-- 条/小时</span>
              <span class="skipped-count" id="pSkipped" aria-live="polite">已跳过：0 次</span>
            </div>
          </div>
        </div>

        <div class="meta" style="display:flex;justify-content:space-between;
             padding:12px 0;border-top:1px solid var(--line);margin-top:12px;font-size:12px;color:var(--dim)">
          <span id="mThreads">-- 线程</span>
          <span id="mCpu">CPU -- 核</span>
          <span id="mP50">p50 -- ms</span>
          <span id="mOtp">公共头 命中 -- / 拉取 --</span>
          <span id="mRetry">重试 --</span>
          <span id="mEta">--</span>
        </div>
        <div class="pool-meta">
          <span id="mDevices">已注册设备池 已就绪 -- / 使用中 -- / 注册中 --</span>
          <span id="mIpPool">IP池 库存 -- / 低水位 -- / 目标 --</span>
          <span id="mRegErr">注册换代理 --</span>
        </div>
        <div class="meta" style="padding:10px 0 2px;border-top:1px solid var(--line);font-size:12px;color:var(--dim)">
          <span id="mStages">线程阶段 --</span>
        </div>
      </div>
    </div>

    <div class="panel">
      <div class="hd"><div><b id="resultTitle">最近结果</b>
        <span class="result-context" id="resultContext">
          <span id="resultContextText"></span>
          <button class="btn ghost" id="currentResults" type="button">返回当前任务</button>
        </span></div>
        <span class="result-tools">
          <input id="resultSearch" type="search" placeholder="输入完整邮箱查询（最多100条）" maxlength="254"
            autocomplete="off" style="width:180px;padding:5px 9px;font-size:12px">
          <button class="btn ghost" id="resultSearchBtn" type="button"
            style="padding:5px 12px;font-size:12px">查询</button>
          <select id="filter" style="width:auto;padding:5px 9px;font-size:12px">
            <option value="all">全部结果</option>
            <option value="valid">密码正确</option>
            <option value="wrong_password">密码错误</option>
            <option value="locked">锁定</option>
            <option value="not_active">未激活</option>
            <option value="suspicious">可疑</option>
            <option value="need_2fa">双重验证</option>
            <option value="not_found">不存在</option>
            <option value="timeout">超时</option>
            <option value="other">其他（未判定 / 错误 / 需MAC）</option>
            <option value="duplicate_skipped">同邮箱已成功，自动跳过</option>
          </select>
          <button class="btn ghost" id="expTxt" style="padding:5px 12px;font-size:12px"
            title="直接导出 账号----密码；选「全部结果」时按分类打包成一个 ZIP，每类一个 txt">导出账号</button>
          <span id="exportHint" class="muted" style="font-size:12px"></span>
          <span id="exportProgress" class="export-progress" role="status" aria-live="polite">
            <span class="track"><i></i></span><span id="exportProgressText">准备导出</span>
          </span>
          <button class="btn ghost" id="auView" type="button"
            style="padding:5px 12px;font-size:12px">AU查看</button>
          <button class="btn ghost" id="taskHistory" type="button"
            style="padding:5px 12px;font-size:12px">历史任务</button>
          <span class="hint" id="tblHint">实时刷新</span>
        </span>
      </div>
      <div class="scroll">
        <table class="tbl">
          <thead><tr>
            <th style="width:52px">#</th><th>账号</th>
            <th style="width:170px">密码</th><th style="width:110px">状态</th>
            <th style="width:80px">耗时（秒）</th>
            <th style="width:60px">设备</th><th style="width:155px">设备型号</th>
            <th style="width:90px">系统版本</th><th style="width:82px">设备ID</th>
            <th style="width:72px">使用</th><th style="width:90px">阶段</th><th style="width:220px">AU</th><th style="width:70px">HTTP</th>
            <th style="width:80px">业务码</th><th style="width:190px">Web复核</th>
            <th>原因（编号/诊断原文）</th><th style="width:110px">详情</th>
          </tr></thead>
          <tbody id="rows"><tr><td colspan="17" style="text-align:center;color:#9ca3af;padding:24px">
            还没有结果</td></tr></tbody>
        </table>
      </div>
      <div class="result-pager">
        <button class="btn ghost" id="resultPrev" type="button" hidden disabled>上一页</button>
        <span id="resultPageInfo">仅显示前100条；更多结果请查询完整邮箱</span>
        <button class="btn ghost" id="resultNext" type="button" hidden disabled>下一页</button>
      </div>
    </div>
  </div>
</div>

<div class="history-modal" id="historyModal" aria-hidden="true">
  <div class="history-dialog" role="dialog" aria-modal="true" aria-labelledby="historyTitle">
    <div class="history-head">
      <div><b id="historyTitle">历史账号文件</b><div class="hint">可多选后一次删除</div></div>
      <button class="btn ghost" id="closeHistory" type="button">关闭</button>
    </div>
    <div class="history-toolbar">
      <label><input type="checkbox" id="selectAllHistory"> <span id="selectAllText">全选</span></label>
      <span class="hint" id="historySelection">0 个已选</span>
    </div>
    <div class="history-list" id="historyList"></div>
    <div class="history-foot">
      <button class="btn ghost" id="cancelHistory" type="button">取消</button>
      <button class="btn danger" id="deleteAccountFiles" type="button" disabled>删除已选</button>
    </div>
  </div>
</div>

<div class="history-modal" id="taskHistoryModal" aria-hidden="true">
  <div class="history-dialog task-history-dialog" role="dialog" aria-modal="true"
       aria-labelledby="taskHistoryTitle">
    <div class="history-head">
      <div><b id="taskHistoryTitle">历史任务</b>
        <div class="hint">仅查看和导出；需继续时请重新拖入原文件并设置起始位置</div></div>
      <button class="btn ghost" id="closeTaskHistory" type="button">关闭</button>
    </div>
    <div class="history-toolbar">
      <div class="task-history-search">
        <input id="taskHistorySearch" type="search" placeholder="搜索文件名或任务编号"
          autocomplete="off">
        <button class="btn ghost" id="taskHistorySearchBtn" type="button">查询</button>
      </div>
      <span class="hint" id="taskHistoryCount">--</span>
    </div>
    <div class="task-history-list" id="taskHistoryList">
      <div class="history-empty">正在读取历史任务…</div>
    </div>
    <div class="history-foot">
      <div class="task-history-pager">
        <button class="btn ghost" id="taskHistoryPrev" type="button">上一页</button>
        <span id="taskHistoryPage">第 1 / 1 页</span>
        <button class="btn ghost" id="taskHistoryNext" type="button">下一页</button>
      </div>
      <button class="btn ghost" id="dismissTaskHistory" type="button">关闭</button>
    </div>
  </div>
</div>

<div class="history-modal" id="timeoutModal" aria-hidden="true">
  <div class="history-dialog timeout-dialog" role="dialog" aria-modal="true"
       aria-labelledby="timeoutTitle">
    <div class="history-head">
      <div><b id="timeoutTitle">请求详情</b><div class="hint">逐次显示 GSA 阶段、EC、HSC、AU、超时和换 IP 原因</div></div>
      <button class="btn ghost" id="closeTimeoutDetail" type="button">关闭</button>
    </div>
    <div class="timeout-body">
      <div class="timeout-account" id="timeoutAccount">--</div>
      <div class="timeout-grid">
        <div class="timeout-stat"><div class="k">结果</div><div class="v" id="timeoutResult">--</div></div>
        <div class="timeout-stat"><div class="k">最终阶段</div><div class="v" id="timeoutStage">--</div></div>
        <div class="timeout-stat"><div class="k">EC / HSC</div><div class="v" id="timeoutCodes">--</div></div>
        <div class="timeout-stat"><div class="k">AU</div><div class="v" id="timeoutAu">--</div></div>
        <div class="timeout-stat"><div class="k">重试原因</div><div class="v" id="timeoutReason">--</div></div>
        <div class="timeout-stat"><div class="k">入口变化</div><div class="v" id="timeoutChange">--</div></div>
        <div class="timeout-stat"><div class="k">重试次数</div><div class="v" id="timeoutAttempts">--</div></div>
        <div class="timeout-stat"><div class="k">取入口耗时</div><div class="v" id="timeoutWaits">--</div></div>
        <div class="timeout-stat"><div class="k">最终原因</div><div class="v" id="timeoutMessage">--</div></div>
      </div>
      <div>
        <div class="timeout-route-title">逐次 GSA 请求</div>
        <ol class="timeout-route" id="timeoutAttemptTrace"></ol>
      </div>
      <div>
        <div class="timeout-route-title">代理入口链</div>
        <ol class="timeout-route" id="timeoutRoute"></ol>
      </div>
    </div>
    <div class="history-foot">
      <button class="btn ghost" id="dismissTimeoutDetail" type="button">关闭</button>
    </div>
  </div>
</div>

<div id="gate"><div class="panel">
  <div class="hd"><b>输入控制台密码</b></div>
  <div class="bd">
    <input type="password" id="pwd" placeholder="密码">
    <button class="btn primary" id="login" style="width:100%;margin-top:10px">进入</button>
    <div class="hint" id="pwerr" style="color:var(--red)"></div>
  </div>
</div></div>

<script>
const $ = id => document.getElementById(id);
const num = n => (n ?? 0).toLocaleString();
// Compact only summary cards; exact values remain in tooltips, rows and exports.
const compactNumberFormatter = new Intl.NumberFormat('zh-CN', {
  notation: 'compact', maximumFractionDigits: 1
});
const shortNum = n => Math.abs(n) >= 10000 ? compactNumberFormatter.format(n) : num(n);
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
}[ch]));
const OTHER_RESULT_STATUSES = __OTHER_RESULT_STATUSES__;
const cls = s => !s ? 'b-gray'
  : ['valid'].includes(s) ? 'b-green'
  : ['wrong_password','not_found'].includes(s) ? 'b-red'
  : ['locked','security_lock','not_active','suspicious','need_2fa','need_mac'].includes(s) ? 'b-amber'
  : ['timeout'].includes(s) ? 'b-gray' : 'b-blue';
const statusLabel = s => ({valid:'密码正确',not_active:'未激活',suspicious:'可疑',
  duplicate_skipped:'同邮箱已成功，自动跳过'})[s] || s;
const webStatusLabel = s => ({
  valid:'密码正确',
  security_lock:'锁定', wrong_password:'密码错误', not_found:'不存在',
  not_active:'未激活',
  need_2fa:'双重验证', needs_setup:'安全设置',
  web_unavailable:'复核不可用', web_timeout:'复核超时', web_error:'复核异常'
})[s] || s;
const webMethodLabel = s => ({
  verification_code:'验证码', security_repair:'安全修复',
  repair_unspecified:'仍无法细分'
})[s] || s;

function webReviewHtml(r){
  if(r.web_status){
    const parts = [webStatusLabel(r.web_status)];
    if(r.web_method) parts.push(webMethodLabel(r.web_method));
    if(r.web_auth_type) parts.push(`authType=${r.web_auth_type}`);
    if(Number(r.web_proxy_rotations||0)>0) parts.push(`换IP ${r.web_proxy_rotations}`);
    if(r.web_rotation_exhausted) parts.push('无可用新IP');
    if(r.web_ec != null) parts.push(`EC ${r.web_ec}`);
    if(r.web_ms) parts.push(`${(Number(r.web_ms)/1000).toFixed(2)}s`);
    const detail = String(r.web_detail||'');
    return `<span class="badge ${cls(r.web_status)}" title="${esc(detail)}">${esc(parts.join(' · '))}</span>`;
  }
  if((r.status||'') === 'need_2fa'){
    return `<span style="color:#9ca3af" title="仅 au=repair 需要 Web 复核">无需复核</span>`;
  }
  return '<span style="color:#d1d5db">--</span>';
}

let shownAccounts = null;

/* ---- 登录 ---- */
async function login(){
  const res = await (await fetch('/api/login',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({password:$('pwd').value})})).json();
  if(res.error){ $('pwerr').textContent = res.error; return; }
  $('gate').style.display='none'; loadAccounts(); tick();
}
$('login').onclick = login;
$('pwd').addEventListener('keydown', e => { if(e.key==='Enter') login(); });
$('logout').onclick = e => { e.preventDefault(); document.cookie='gsa_auth=; Max-Age=0; path=/'; location.reload(); };

/* ---- 代理接口 ---- */
function applyGlobalTaskDefaults(settings){
  if(!settings || typeof settings !== 'object') return;
  const numbers = {
    total_concurrency:'totalConcurrency', core_count:'coreCount',
    per_ip:'perip', ip_ttl:'ttl', otp_reuse:'otpreuse', retry:'retry',
    timeout:'timeout', device_max_uses:'deviceMaxUses'
  };
  for(const [key,id] of Object.entries(numbers)){
    if(settings[key] != null) $(id).value = String(settings[key]);
  }
  const checks = {verify_web:'vweb', anisette_proxy:'asproxy', debug_mode:'debugMode'};
  for(const [key,id] of Object.entries(checks)){
    if(settings[key] != null) $(id).checked = Boolean(settings[key]);
  }
  syncConcurrency();
}
async function loadApi(){
  try{
    const r = await (await fetch('/api/api-config')).json();
    // The masked URL is display-only.  Never put password=*** back into the
    // editable value because a second Save would destroy the real credential.
    $('api').value = '';
    if(r.api) $('api').placeholder = '已配置：' + r.api + '（要更换请粘贴完整新接口）';
    $('apiState').textContent = r.configured ? '已配置' : '未配置';
    $('apiState').style.color = r.configured ? 'var(--green)' : 'var(--red)';
    $('apiHint').textContent = r.storage ? '全局配置：' + r.storage : '';
    $('apiHint').style.color = 'var(--dim)';
    applyGlobalTaskDefaults(r.task_defaults);
    $('globalSettingsHint').textContent = '全局参数：'
      + (r.task_defaults_storage || r.storage || '未保存');
    $('globalSettingsHint').style.color = 'var(--dim)';
  }catch(e){}
}
async function saveApiFn(){
  const url = $('api').value.trim();
  if(!url){ $('apiHint').textContent='先粘贴接口地址'; return; }
  const r = await (await fetch('/api/set-api',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({api:url})})).json();
  if(r.error){ $('apiHint').textContent = r.error; $('apiHint').style.color='var(--red)'; }
  else { $('apiHint').textContent = '已全局保存：' + r.api
           + (r.storage ? ' · ' + r.storage : '');
         $('apiHint').style.color='var(--green)';
         $('api').value = '';
         $('api').placeholder = '已配置：' + r.api + '（要更换请粘贴完整新接口）';
         $('apiState').textContent='已配置';
         $('apiState').style.color='var(--green)'; }
}
$('saveApi').onclick = saveApiFn;
loadApi();

/* ---- 上传 ---- */
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024;
const MAX_UPLOAD_GB = MAX_UPLOAD_BYTES / 1024 / 1024 / 1024;
const UPLOAD_PART_BYTES = 64 * 1024 * 1024;
const fileInput = $('file');
const cancelUploadBtn = $('cancelUpload');
let activeUploadXhr = null;
let uploadCancelRequested = false;
let uploadSelectionPending = false;
let taskStartPending = false;
function syncStartButton(running = Boolean(LAST && LAST.running)){
  // Preparing a selected file is not a reason to disable Start.
  $('start').disabled = uploadSelectionPending || taskStartPending || running;
}
cancelUploadBtn.onclick = () => {
  uploadCancelRequested = true;
  cancelUploadBtn.disabled = true;
  cancelUploadBtn.textContent = '正在取消…';
  if(activeUploadXhr) activeUploadXhr.abort();
};
$('drop').onclick = () => {
  // 先清空，否则重复选同一个文件时浏览器不会再触发 change。
  fileInput.value = '';
  fileInput.click();
};
fileInput.addEventListener('change', async e => {
  const file = e.target.files && e.target.files[0];
  if(!file) return;
  await upload(file);
  // 上传完继续清空，下次仍可选同名文件。
  e.target.value = '';
});
['dragenter','dragover'].forEach(k=>$('drop').addEventListener(k,e=>{
  e.preventDefault(); $('drop').classList.add('on');}));
['dragleave','drop'].forEach(k=>$('drop').addEventListener(k,e=>{
  e.preventDefault(); $('drop').classList.remove('on');}));
$('drop').addEventListener('drop', e => {
  if(e.dataTransfer.files[0]) upload(e.dataTransfer.files[0]); });

function renderUploadCounts(counts, kind='txt'){
  const target = $('uploadCounts');
  if(!counts || !counts.available){
    target.textContent = kind === 'zip'
      ? 'ZIP 上传完成后安全解压；点击开始后边读取边验证'
      : '上传完成后不预解析；点击开始后边读取边验证';
    return;
  }
  target.textContent = `总行数：${num(Number(counts.physical_lines || 0))} 行 · 空行：${num(Number(counts.empty_lines || 0))} 行\n` +
    `格式异常：${num(Number(counts.format_errors || 0))} 行` +
    (counts.complete ? ' · 统计完成' : ' · 以服务器已接收完整行计数');
}

function formatRemainingSeconds(value){
  const seconds = Math.max(0, Math.ceil(Number(value)||0));
  if(seconds >= 3600){
    const hours = Math.floor(seconds/3600);
    const minutes = Math.floor((seconds%3600)/60);
    return hours+'小时'+minutes+'分'+(seconds%60)+'秒';
  }
  if(seconds >= 60) return Math.floor(seconds/60)+'分'+(seconds%60)+'秒';
  return seconds+'秒';
}

async function upload(file){
  if(uploadSelectionPending) return;
  const status = $('accInfo');
  const progress = $('uploadProgress');
  const bar = $('uploadBar');
  const percentLabel = $('uploadPercent');
  const detail = $('uploadDetail');
  uploadCancelRequested = false;
  renderUploadCounts(null, file.name.toLowerCase().endsWith('.zip') ? 'zip' : 'txt');
  cancelUploadBtn.hidden = false;
  cancelUploadBtn.disabled = false;
  cancelUploadBtn.textContent = '取消上传';
  $('accName').textContent = file.name;
  if(file.size > MAX_UPLOAD_BYTES){
    const msg = `文件过大（上限 ${MAX_UPLOAD_GB}GB）`;
    status.textContent = `上传失败：${msg}`;
    status.style.color = 'var(--red)';
    $('hint').textContent = status.textContent;
    $('hint').style.color = 'var(--red)';
    return;
  }
  uploadSelectionPending = true;
  syncStartButton();
  progress.className = 'upload-prog show';
  bar.style.width = '0%';
  percentLabel.textContent = '0%';
  detail.textContent = `0 / ${(file.size/1073741824).toFixed(2)} GB`;
  status.textContent = `正在建立上传会话 ${file.name}…`;
  status.style.color = 'var(--dim)';
  try{
    const started = performance.now();
    const resumeKey = `gsa-upload:${file.name}:${file.size}:${file.lastModified}`;
    let resumeId = '';
    try{ resumeId = localStorage.getItem(resumeKey) || ''; }catch(e){}
    const initResponse = await fetch('/api/upload/init',{
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({name:file.name,size:file.size,resume_id:resumeId})});
    const session = await initResponse.json();
    if(!initResponse.ok || session.error) throw new Error(session.error || `HTTP ${initResponse.status}`);
    try{ localStorage.setItem(resumeKey, session.id); }catch(e){}
    renderUploadCounts(session.line_counts, session.kind);
    if(uploadCancelRequested) throw new Error('上传已取消');

    let offset = Number(session.received || 0);
    while(offset < file.size){
      const end = Math.min(file.size, offset + UPLOAD_PART_BYTES);
      const part = file.slice(offset, end);
      let lastError = null;
      for(let attempt=0; attempt<3; attempt++){
        try{
          const sent = await uploadPart(session.id, offset, part, loaded => {
            const overall = offset + loaded;
            const pct = Math.min(100, overall/file.size*100);
            const seconds = Math.max(.001,(performance.now()-started)/1000);
            const speed = overall/1048576/seconds;
            const eta = speed>0 ? Math.max(0,(file.size-overall)/1048576/speed) : 0;
            bar.style.width = `${pct.toFixed(1)}%`;
            percentLabel.textContent = `${pct.toFixed(1)}%`;
            detail.textContent = `${(overall/1073741824).toFixed(2)} / ${(file.size/1073741824).toFixed(2)} GB · ${speed.toFixed(1)} MB/s · 剩 ${formatRemainingSeconds(eta)}`;
            status.textContent = `正在上传 ${file.name}（可断点续传）…`;
          });
          offset = Number(sent.received);
          renderUploadCounts(sent.line_counts, session.kind);
          lastError = null;
          break;
        }catch(e){
          lastError = e;
          if(uploadCancelRequested) break;
          if(attempt<2) await new Promise(resolve=>setTimeout(resolve,1000*(attempt+1)));
        }
      }
      if(lastError) throw lastError;
    }

    cancelUploadBtn.hidden = true;
    const finishResponse = await fetch('/api/upload/finish',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({id:session.id})});
    let state = await finishResponse.json();
    if(!finishResponse.ok || state.error) throw new Error(state.error || `HTTP ${finishResponse.status}`);
    renderUploadCounts(state.line_counts, session.kind);
    while(state.phase !== 'done'){
      if(state.phase === 'error') throw new Error(state.error || '服务器处理失败');
      const done = Number(state.processed || 0), total = Number(state.process_total || 0);
      const pct = total > 0 ? Math.min(100,done/total*100) : 0;
      bar.style.width = `${pct.toFixed(1)}%`;
      percentLabel.textContent = `${pct.toFixed(1)}%`;
      detail.textContent = `${state.message || '服务器处理中'} · ${(done/1073741824).toFixed(2)} / ${(total/1073741824).toFixed(2)} GB`;
      status.textContent = state.message || '服务器处理中…';
      await new Promise(resolve=>setTimeout(resolve,1000));
      const poll = await fetch('/api/upload-status?id='+encodeURIComponent(session.id)+'&t='+Date.now());
      state = await poll.json();
      renderUploadCounts(state.line_counts, session.kind);
      if(!poll.ok || state.error) throw new Error(state.error || `HTTP ${poll.status}`);
    }
    const res = state.result;
    if(!res || res.error) throw new Error((res&&res.error)||'账号分析没有返回结果');
    try{ localStorage.removeItem(resumeKey); }catch(e){}
    shownAccounts = res.path || shownAccounts;
    renderAccounts(res, true);
    // Refreshing the history list must not hold the ready file's Start button.
    loadAccountHistory().catch(()=>{});
    progress.classList.add('done');
    bar.style.width = '100%';
    percentLabel.textContent = '100%';
    detail.textContent = `已完成 · ${(file.size/1073741824).toFixed(2)} GB`;
    status.style.color = 'var(--green)';
    $('hint').textContent = `已上传 ${res.name}：未预解析，可开始验证`;
    $('hint').style.color = 'var(--green)';
  }catch(e){
    const msg = e.message || e;
    if(uploadCancelRequested || msg === '分片上传已取消' || msg === '上传已取消'){
      progress.className = 'upload-prog show';
      status.textContent = `上传已取消，重新选择 ${file.name} 可断点续传`;
      status.style.color = 'var(--dim)';
    }else{
      progress.classList.add('error');
      status.textContent = `上传失败：${msg}`;
      status.style.color = 'var(--red)';
    }
    $('hint').textContent = status.textContent;
    $('hint').style.color = status.style.color;
  }finally{
    activeUploadXhr = null;
    uploadSelectionPending = false;
    syncStartButton();
    cancelUploadBtn.hidden = true;
    cancelUploadBtn.disabled = false;
    cancelUploadBtn.textContent = '取消上传';
  }
}

function uploadPart(uploadId, offset, blob, onProgress){
  return new Promise((resolve,reject)=>{
    const xhr = new XMLHttpRequest();
    activeUploadXhr = xhr;
    const clearActive = () => { if(activeUploadXhr === xhr) activeUploadXhr = null; };
    xhr.open('POST','/api/upload/chunk?id='+encodeURIComponent(uploadId)
      +'&offset='+encodeURIComponent(offset));
    xhr.setRequestHeader('Content-Type','application/octet-stream');
    xhr.timeout = 30 * 60 * 1000;
    xhr.upload.onprogress = event => { if(event.lengthComputable) onProgress(event.loaded); };
    xhr.onload = () => {
      clearActive();
      let value;
      try{ value=JSON.parse(xhr.responseText); }
      catch(e){ reject(new Error(`分片响应异常：HTTP ${xhr.status}`)); return; }
      if(xhr.status<200 || xhr.status>=300 || value.error) reject(new Error(value.error||`HTTP ${xhr.status}`));
      else resolve(value);
    };
    xhr.onerror = () => { clearActive(); reject(new Error('分片网络中断')); };
    xhr.ontimeout = () => { clearActive(); reject(new Error('分片上传超时')); };
    xhr.onabort = () => { clearActive(); reject(new Error('分片上传已取消')); };
    xhr.send(blob);
  });
}

let accountPreparationActive = false;
let accountLoadRunning = false;
let accountParsedTotal = 0;
let showAccountTotal = false;
let preferAccountTotal = false;
let selectedSourcePending = false;
let queuedSourcePending = false;
function hasTaskEvidence(d){
  if(!d) return false;
  return Boolean(d.running || d.task_id || d.finished || d.stop_reason ||
    Number(d.done||0) || Number(d.total||0) || Number(d.incomplete||0));
}
function dashboardTotal(d, done){
  const incomplete = Math.max(0, Number(d.incomplete) || 0);
  const sameRunningTask = d.running && LAST && LAST.running &&
    String(d.task_id || '') === String(LAST.task_id || '');
  const liveTotal = Math.max(Number(d.total) || 0, done + incomplete, done,
    sameRunningTask ? Number(LAST.total)||0 : 0);
  return (!d.running && showAccountTotal &&
          (preferAccountTotal || !hasTaskEvidence(d)))
    ? accountParsedTotal : liveTotal;
}
function resetSelectedSourceView(a){
  // A newly selected input is a new, not-yet-started task context.  Never mix
  // its growing parse total with the previous task's done/rate/categories.
  selectedSourcePending = true;
  queuedSourcePending = false;
  showAccountTotal = true;
  preferAccountTotal = true;
  HIST = null;
  RESULT_TASK_ID = '';
  RESULT_TASK_LABEL = '';
  RESULT_QUERY = '';
  RESULT_PAGE = 1;
  $('filter').value = 'all';
  $('resultSearch').value = '';
  updateResultContext();
  LAST = {running:false, finished:false, selected_source:true,
          total:accountParsedTotal, done:0, by_status:{}, recent:[]};
  setStat('sTotal', accountParsedTotal);
  for(const id of ['sDone','sLeft','sValid','sWrong','sLock','sInactive',
                    's2fa','sNF','sTO','sOther']) setStat(id, id === 'sLeft' ? accountParsedTotal : 0);
  $('sRate').textContent = '0.0';
  renderSkippedCount(0);
  $('bar').style.width = '0%';
  $('pText').textContent = a && a.preparing
    ? `0 / 已发现 ${num(accountParsedTotal)}` : `0 / ${num(accountParsedTotal)}`;
  $('pPct').textContent = a && a.preparing ? '读取中' : '0.0%';
  $('pSpeed').textContent = '0 条/小时';
  $('runtimeLabel').textContent = '等待开始';
  $('runtime').textContent = '00:00:00';
  $('stateTag').innerHTML = '<span class="dot" style="background:var(--blue)"></span>新文件已选择 · 等待开始';
  $('modeHint').textContent = '旧任务已归档；当前面板属于新文件';
  renderRows();
}
function renderAccounts(a, explicitSelection=false){
  if(!a || a.error){ $('accInfo').textContent = a ? a.error : ''; return; }
  if(explicitSelection) preferAccountTotal = true;
  accountPreparationActive = Boolean(a.preparing);
  if(a.empty_selection){
    accountParsedTotal = 0;
    showAccountTotal = false;
    $('accName').textContent = '未选择';
    $('accInfo').textContent = '请上传账号文件，或从服务器历史文件中选择';
    setStat('sTotal', 0);
    renderUploadCounts(null);
    return;
  }
  $('accName').textContent = a.name || '';
  renderUploadCounts(a.upload_counts);
  accountParsedTotal = Math.max(0, Number(a.valid_total ?? a.total)||0);
  if(explicitSelection && !a.reset_task_view) queuedSourcePending = true;
  if(a.reset_task_view && !selectedSourcePending) resetSelectedSourceView(a);
  const preserveTaskTotal = !preferAccountTotal && hasTaskEvidence(LAST);
  showAccountTotal = !preserveTaskTotal;
  $('accInfo').textContent = '';
  if(showAccountTotal && !(LAST && LAST.running)) setStat('sTotal', accountParsedTotal);
}

let accountHistoryFiles = [];

function selectedHistoryIds(){
  return [...document.querySelectorAll('.history-check:checked')].map(input => input.value);
}

function syncHistorySelection(){
  const boxes = [...document.querySelectorAll('.history-check:not(:disabled)')];
  const selected = boxes.filter(box => box.checked).length;
  $('historySelection').textContent = `${selected} 个已选`;
  $('deleteAccountFiles').disabled = selected === 0;
  $('selectAllHistory').checked = boxes.length > 0 && selected === boxes.length;
  $('selectAllHistory').indeterminate = selected > 0 && selected < boxes.length;
  $('selectAllHistory').disabled = boxes.length === 0;
  $('selectAllText').textContent = $('selectAllHistory').checked ? '取消全选' : '全选';
}

function renderHistoryManager(){
  const rows = accountHistoryFiles.map(file => {
    const system = file.deletable === false;
    const mb = (Number(file.size||0)/1048576).toFixed(1);
    const state = file.id === '__local__' ? '本地直读，不复制'
      : (system ? '系统默认，不可删除' : (file.selected ? '当前使用' : ''));
    return `<label class="history-item">
      <input class="history-check" type="checkbox" value="${esc(file.id)}" ${system?'disabled':''}>
      <span><span class="name" title="${esc(file.name)}">${esc(file.name)}</span>
        <span class="meta">${esc(file.uploaded_at)} · ${mb} MB</span></span>
      <span class="state">${esc(state)}</span>
    </label>`;
  });
  $('historyList').innerHTML = rows.length ? rows.join('')
    : '<div class="history-empty">暂无可管理的历史文件</div>';
  document.querySelectorAll('.history-check').forEach(input =>
    input.addEventListener('change', syncHistorySelection));
  syncHistorySelection();
}

function setHistoryModal(open){
  $('historyModal').classList.toggle('show', open);
  $('historyModal').setAttribute('aria-hidden', open ? 'false' : 'true');
  if(open) renderHistoryManager();
}

async function loadAccountHistory(){
  try{
    const data = await (await fetch('/api/account-files?t='+Date.now())).json();
    const select = $('accountHistory');
    const options = ['<option value="">选择服务器历史文件</option>'];
    for(const file of (data.files||[])){
      const mb = (Number(file.size||0)/1048576).toFixed(1);
      const label = `${file.name} · ${file.uploaded_at} · ${mb} MB`;
      options.push(`<option value="${esc(file.id)}">${esc(label)}</option>`);
    }
    select.innerHTML = options.join('');
    select.value = data.selected || '';
    select.disabled = Boolean(data.running);
    select.dataset.running = data.running ? '1' : '0';
    accountHistoryFiles = data.files || [];
    $('manageAccountFiles').disabled = Boolean(data.running);
    if($('historyModal').classList.contains('show')) renderHistoryManager();
  }catch(e){}
}

async function loadLocalFileCapability(){
  try{
    const data = await (await fetch('/api/local-file-capability?t='+Date.now())).json();
    $('localFileRow').style.display = data.enabled ? 'flex' : 'none';
    if(data.enabled){
      $('drop').textContent = '上传到本地缓存（也可在上方直接读取本机 .txt）';
    }
  }catch(e){}
}

$('useLocalFile').addEventListener('click', async () => {
  const path = $('localFilePath').value.trim();
  if(!path){ $('accInfo').textContent='请先输入本机 .txt 的完整路径'; return; }
  const result = await post('/api/select-local-file', {path});
  if(result.error){
    $('accInfo').textContent=result.error; $('accInfo').style.color='var(--red)'; return;
  }
  shownAccounts = result.path || path;
  renderAccounts(result, true);
  $('accInfo').style.color='var(--green)';
  $('hint').textContent='已直接使用本地文件：未上传、未复制、未建立全量索引';
  $('hint').style.color='var(--green)';
  await loadAccountHistory();
});

$('accountHistory').addEventListener('change', async e => {
  const id = e.target.value;
  if(!id) return;
  const result = await post('/api/select-account-file', {id});
  if(result.error){
    $('accInfo').textContent = result.error;
    $('accInfo').style.color = 'var(--red)';
    await loadAccountHistory();
    return;
  }
  shownAccounts = result.path || shownAccounts;
  renderAccounts(result, true);
  $('accInfo').style.color = 'var(--green)';
  $('hint').textContent = `已选择服务器文件：${result.name}`;
  $('hint').style.color = 'var(--green)';
});

$('manageAccountFiles').addEventListener('click', () => setHistoryModal(true));
$('closeHistory').addEventListener('click', () => setHistoryModal(false));
$('cancelHistory').addEventListener('click', () => setHistoryModal(false));
$('historyModal').addEventListener('click', e => {
  if(e.target === $('historyModal')) setHistoryModal(false);
});
$('selectAllHistory').addEventListener('change', e => {
  document.querySelectorAll('.history-check:not(:disabled)').forEach(box => {
    box.checked = e.target.checked;
  });
  syncHistorySelection();
});

$('deleteAccountFiles').addEventListener('click', async () => {
  const ids = selectedHistoryIds();
  if(!ids.length) return;
  if(!confirm(`确定删除选中的 ${ids.length} 个服务器历史文件？\n\n已产生的校验结果不会被删除。`)) return;
  $('deleteAccountFiles').disabled = true;
  const result = await post('/api/delete-account-files', {ids});
  if(result.error){
    $('accInfo').textContent = result.error;
    $('accInfo').style.color = 'var(--red)';
    await loadAccountHistory();
    return;
  }
  if(result.accounts) renderAccounts(result.accounts, true);
  shownAccounts = result.accounts?.path || shownAccounts;
  $('accInfo').style.color = 'var(--green)';
  $('hint').textContent = `已删除 ${result.deleted_count} 个历史文件`;
  $('hint').style.color = 'var(--green)';
  await loadAccountHistory();
  setHistoryModal(false);
});

/* ---- 启停 ---- */
async function post(url, body){
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 30000);
  try{
    const r = await fetch(url, {method:'POST', signal:ctl.signal,
      headers:{'Content-Type':'application/json'},
      body: body ? JSON.stringify(body) : undefined});
    const text = await r.text();
    if(!r.ok){
      if(r.status === 401 || r.status === 403) return {error:'请重新输入密码'};
      return {error:`服务返回 HTTP ${r.status}：${text.slice(0,160)}`};
    }
    try{ return JSON.parse(text); }
    catch(e){ return {error:`返回不是 JSON：${text.slice(0,160)}`}; }
  }catch(e){
    return {error: e.name === 'AbortError'
      ? '请求超时 30 秒（服务器没响应）'
      : `请求失败：${e.message}`};
  }finally{ clearTimeout(timer); }
}

let DIAGNOSTIC_ENABLED = false;
let DIAGNOSTIC_DOWNLOADING = false;
function applyDiagnosticState(state){
  DIAGNOSTIC_ENABLED = Boolean(state && state.enabled);
  const button = $('diagnosticToggle');
  const seconds = Number(state && state.remaining_seconds) || 0;
  button.disabled = DIAGNOSTIC_ENABLED;
  button.textContent = DIAGNOSTIC_ENABLED
    ? `诊断中 ${seconds}秒（任务继续）` : '开始诊断';
  button.className = DIAGNOSTIC_ENABLED ? 'btn danger-outline' : 'btn ghost';
  $('diagnosticHint').textContent = DIAGNOSTIC_ENABLED
    ? `自动采集60秒CPU、线程、扫描、验证、队列和I/O状态并判断瓶颈；完成后自动下载 · ${state.log || 'data/live-diagnostics.jsonl'}`
    : '诊断默认关闭；看到速度变慢时点击，任务继续运行，完成后自动下载';
  $('diagnosticHint').style.color = DIAGNOSTIC_ENABLED ? 'var(--amber)' : 'var(--dim)';
}
async function loadDiagnosticState(){
  try{
    const state = await (await fetch('/api/diagnostics?t='+Date.now())).json();
    if(state.error) return;
    applyDiagnosticState(state);
    if(state.ready && !DIAGNOSTIC_DOWNLOADING){
      DIAGNOSTIC_DOWNLOADING = true;
      $('diagnosticHint').textContent = '诊断完成，正在自动下载诊断数据…';
      window.location.href = '/api/diagnostics/download?t='+Date.now();
      setTimeout(()=>{
        DIAGNOSTIC_DOWNLOADING = false;
        $('diagnosticHint').textContent = '诊断完成，数据已自动下载；验证任务继续运行';
        $('diagnosticHint').style.color = 'var(--green)';
      }, 1200);
    }
  }catch(e){}
}
async function toggleDiagnostics(){
  const button = $('diagnosticToggle');
  button.disabled = true;
  const state = await post('/api/diagnostics', {enabled:true});
  if(state.error){
    button.disabled = false;
    $('diagnosticHint').textContent = '✕ ' + state.error;
    $('diagnosticHint').style.color = 'var(--red)';
    return;
  }
  applyDiagnosticState(state);
}

const TASK_NUMBER_FIELDS = {
  totalConcurrency:[1,16000], coreCount:[1,64], perip:[1,50], ttl:[10,600],
  otpreuse:[0,50], retry:[0,5], timeout:[3,120], deviceMaxUses:[0,100000],
  startLine:[1,2147483647]
};
const TASK_CHECK_FIELDS = ['vweb','asproxy','debugMode'];
const GLOBAL_TASK_NUMBER_FIELDS = ['totalConcurrency','coreCount','perip','ttl',
  'otpreuse','retry','timeout','deviceMaxUses'];
const GLOBAL_TASK_CHECK_FIELDS = ['vweb','asproxy','debugMode'];
function clampSetting(id, raw){
  const [low, high] = TASK_NUMBER_FIELDS[id];
  const fallback = Number.parseInt($(id).defaultValue, 10) || low;
  return Math.max(low, Math.min(high, Number.parseInt(raw, 10) || (low === 0 ? 0 : fallback)));
}
function clearLegacyTaskSettings(){
  // Task inputs are per-page values, not global defaults.  Remove values left
  // by older builds so a previous start line (for example 2,500,000) cannot
  // return after an upgrade.  Upload resume keys remain separate and intact.
  try{
    localStorage.removeItem('gsa.task_settings.v1');
    localStorage.removeItem('gsa.device_max_uses');
  }catch(e){}
}
function currentTaskSettings(){
  const current = {};
  for(const id of Object.keys(TASK_NUMBER_FIELDS)){
    current[id] = clampSetting(id, $(id).value);
    $(id).value = String(current[id]);
  }
  for(const id of TASK_CHECK_FIELDS) current[id] = $(id).checked;
  syncConcurrency();
  return current;
}
function globalTaskSettingsPayload(){
  return {
    total_concurrency:clampSetting('totalConcurrency',$('totalConcurrency').value),
    core_count:clampSetting('coreCount',$('coreCount').value),
    per_ip:clampSetting('perip',$('perip').value),
    ip_ttl:clampSetting('ttl',$('ttl').value),
    otp_reuse:clampSetting('otpreuse',$('otpreuse').value),
    retry:clampSetting('retry',$('retry').value),
    timeout:clampSetting('timeout',$('timeout').value),
    device_max_uses:clampSetting('deviceMaxUses',$('deviceMaxUses').value),
    verify_web:$('vweb').checked,
    anisette_proxy:$('asproxy').checked,
    debug_mode:$('debugMode').checked
  };
}
let globalSettingsSaveTimer = null;
function scheduleGlobalTaskSettingsSave(){
  clearTimeout(globalSettingsSaveTimer);
  $('globalSettingsHint').textContent = '全局参数待保存…';
  globalSettingsSaveTimer = setTimeout(saveGlobalTaskSettings, 250);
}
async function saveGlobalTaskSettings(){
  try{
    const response = await fetch('/api/set-global-task-settings',{
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify(globalTaskSettingsPayload())});
    const result = await response.json();
    if(!response.ok || result.error) throw new Error(result.error || `HTTP ${response.status}`);
    applyGlobalTaskDefaults(result.task_defaults);
    $('globalSettingsHint').textContent = '全局参数已保存：' + result.storage;
    $('globalSettingsHint').style.color = 'var(--green)';
  }catch(e){
    $('globalSettingsHint').textContent = '全局参数保存失败：' + (e.message || e);
    $('globalSettingsHint').style.color = 'var(--red)';
  }
}
for(const id of [...GLOBAL_TASK_NUMBER_FIELDS,...GLOBAL_TASK_CHECK_FIELDS]){
  $(id).addEventListener('change', scheduleGlobalTaskSettingsSave);
}

async function start(){
  if(uploadSelectionPending || taskStartPending || (LAST && LAST.running)) return;
  const settings = currentTaskSettings();
  const body = {threads:+$('threads').value, limit:0,
    total_concurrency:settings.totalConcurrency,
    processes:+$('processes').value, verify_web:$('vweb').checked,
    per_ip:+$('perip').value, ip_ttl:+$('ttl').value,
    otp_reuse:+$('otpreuse').value,
    timeout:+$('timeout').value,
    retry:+$('retry').value,
    anisette_proxy:$('asproxy').checked,
    device_max_uses:settings.deviceMaxUses,
    start_line:settings.startLine,
    debug_mode:$('debugMode').checked};
  taskStartPending = true;
  syncStartButton();
  $('hint').textContent='启动中…';
  $('hint').style.color = 'var(--dim)';
  try{
    const res = await post('/api/start', body);
    if(res.error){
      $('hint').textContent = '✕ ' + res.error;
      $('hint').style.color = 'var(--red)';
      $('start').disabled = false;
    }else{
      resetResultsForNewTask(res.total, res.task_id);
      applyDiagnosticState({enabled:false});
      $('hint').textContent = '';
    }
  }finally{
    taskStartPending = false;
    syncStartButton();
  }
}
function resetResultsForNewTask(total, taskId = ''){
  selectedSourcePending = false;
  queuedSourcePending = false;
  HIST = null;
  RESULT_TASK_ID = '';
  RESULT_TASK_LABEL = '';
  RESULT_QUERY = '';
  RESULT_PAGE = 1;
  $('filter').value = 'all';
  $('resultSearch').value = '';
  $('tblHint').textContent = '实时刷新';
  $('resultPageInfo').textContent = '仅显示前100条';
  $('resultPrev').disabled = true;
  $('resultNext').disabled = true;
  showAccountTotal = false;
  preferAccountTotal = false;
  accountPreparationActive = false;
  updateResultContext();
  const known = Number($('startLine').value || 1) === 1 ? accountParsedTotal : 0;
  LAST = {running:true, finished:false, total:Math.max(Number(total)||0, known),
          task_id:taskId || '', done:0, recent:[]};
  renderRows();
}
async function stop(){
  $('stop').disabled = true;
  $('hint').textContent = '正在停止…';
  $('hint').style.color = 'var(--dim)';
  const res = await post('/api/stop');
  $('hint').textContent = res.error ? ('✕ ' + res.error)
    : ('已停止：' + (res.stop_message || '用户手动停止'));
  $('hint').style.color = res.error ? 'var(--red)' : 'var(--dim)';
  await tick();
}
async function pause(){
  if(!window.confirm('暂停后不再领取新账号，已领取线程会完成并落库。确认暂停？')) return;
  $('pause').disabled = true;
  $('hint').textContent = '正在暂停：等待已领取线程完成…';
  $('hint').style.color = 'var(--amber)';
  const res = await post('/api/pause');
  $('hint').textContent = res.error ? ('✕ ' + res.error)
    : (res.message || '暂停请求已发送');
  $('hint').style.color = res.error ? 'var(--red)' : 'var(--amber)';
  await tick();
}
async function clearDevices(){
  if(!window.confirm('确定清空所有已注册设备？清空后下次任务需要重新注册。')) return;
  const button = $('clearDevices');
  button.disabled = true;
  $('hint').textContent = '正在清空设备…';
  $('hint').style.color = 'var(--dim)';
  const res = await post('/api/clear-devices');
  if(res.error){
    $('hint').textContent = '✕ ' + res.error;
    $('hint').style.color = 'var(--red)';
  }else{
    $('hint').textContent = `已清空 ${num(res.cleared)} 个已注册设备`;
    $('hint').style.color = 'var(--green)';
  }
  button.disabled = false;
  await tick();
}
$('start').onclick = start;
$('pause').onclick = pause;
$('stop').onclick = stop;
$('diagnosticToggle').onclick = toggleDiagnostics;
$('clearDevices').onclick = clearDevices;
$('loadProfileTemplates').onclick = async () => {
  try{
    const data = await (await fetch('/api/device-profile-templates')).json();
    if(data.error) throw Error(data.error);
    $('profileTemplateSummary').textContent = `${data.template_count} 套模板；版本 ${data.versions.join(' / ')}。注册前抽一次，之后固定。`;
    $('profileTemplateRows').innerHTML = data.templates.map(p=>`<tr><td class="mono">${esc(p.model)}</td><td>${esc(p.os_version)}</td><td>${esc(p.os_build)}</td><td class="mono">${esc(p.cfnetwork)} / ${esc(p.darwin)}</td><td class="mono" style="font-size:11px">${esc(p.user_agent)}</td></tr>`).join('');
  }catch(e){ $('profileTemplateSummary').textContent = '读取失败：'+e.message; }
};


/* ---- 总并发按用户填写的核心数（进程数）均分 ---- */
function syncConcurrency(){
  const p=Math.max(1, Math.min(64, Number.parseInt($('coreCount').value,10)||1));
  const requested=Math.max(1, Math.min(16000,
    Number.parseInt($('totalConcurrency').value,10)||1));
  const t=Math.max(1, Math.ceil(requested/p));
  $('processes').value=String(p);
  $('threads').value=String(t);
  const exact = requested % p === 0 ? '=' : '≈';
  $('concurrencySplit').textContent = `${requested} ÷ ${p} ${exact} 每进程 ${t} 线程` +
    (exact === '≈' ? '（向上取整，最后进程自动收尾）' : '');
}
$('totalConcurrency').addEventListener('input', syncConcurrency);
$('coreCount').addEventListener('input', syncConcurrency);
syncConcurrency();

/* ---- 导出 ---- */
let EXPORT_TIMER = null;
let EXPORT_HIDE_TIMER = null;
let EXPORT_STARTED_AT = 0;
function setExportBusy(busy){
  for(const id of ['expTxt', 'expCsv']){
    const button = $(id);
    if(button) button.disabled = busy;
  }
}
function startExportProgress(){
  clearTimeout(EXPORT_HIDE_TIMER);
  clearInterval(EXPORT_TIMER);
  EXPORT_STARTED_AT = Date.now();
  const box = $('exportProgress');
  box.className = 'export-progress show';
  $('exportProgressText').textContent = '正在准备 · 0秒';
  setExportBusy(true);
  EXPORT_TIMER = setInterval(()=>{
    const elapsed = Math.max(0, Math.floor((Date.now()-EXPORT_STARTED_AT)/1000));
    $('exportProgressText').textContent = `正在准备 · ${elapsed}秒`;
  }, 1000);
}
function finishExportProgress(kind, message){
  clearInterval(EXPORT_TIMER); EXPORT_TIMER = null;
  const box = $('exportProgress');
  box.className = `export-progress show ${kind}`;
  $('exportProgressText').textContent = message;
  setExportBusy(false);
  EXPORT_HIDE_TIMER = setTimeout(()=>{ box.className='export-progress'; }, 5000);
}
async function exportAs(fmt){
  if(EXPORT_TIMER) return;
  const st = $('filter').value;
  const task = RESULT_TASK_ID ? `&task_id=${encodeURIComponent(RESULT_TASK_ID)}` : '';
  const url = `/api/export?status=${encodeURIComponent(st)}&fmt=${fmt}${task}`;
  $('exportHint').textContent = '正在生成导出文件…';
  startExportProgress();
  try{
    const response = await fetch(url);
    const contentType = String(response.headers.get('Content-Type') || '').toLowerCase();
    if(!response.ok || contentType.includes('application/json')){
      let detail = `HTTP ${response.status}`;
      try{ const body = await response.json(); detail = body.error || detail; }catch(e){}
      throw new Error(detail);
    }
    const blob = await response.blob();
    let filename = response.headers.get('X-Export-Filename') || '';
    try{ filename = decodeURIComponent(filename); }catch(e){}
    const isZip = /\.zip$/i.test(filename) ||
      String(response.headers.get('Content-Type') || '').includes('zip');
    const count = Number(response.headers.get('X-Export-Count') || 0) || 0;
    const skipped = Number(response.headers.get('X-Export-Skipped') || 0) || 0;
    if(!filename) filename = `账号导出-${Date.now()}.${fmt==='csv'?'csv':(isZip?'zip':'txt')}`;
    const objectUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = objectUrl; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(()=>URL.revokeObjectURL(objectUrl), 1000);
    const skippedText = skipped ? `，跳过无密码 ${num(skipped)} 条` : '';
    $('exportHint').textContent = `已导出：${filename}（${num(count)} 条${skippedText}）`;
    finishExportProgress('done', `导出完成 · ${num(count)} 条`);
    setTimeout(()=>{ $('exportHint').textContent = ''; }, 4000);
  }catch(error){
    $('exportHint').textContent = `导出失败：${error.message || error}`;
    finishExportProgress('error', '导出失败');
  }
}
$('expTxt').onclick = () => exportAs('txt');
$('filter').onchange = () => {
  const want = $('filter').value;
  RESULT_PAGE = 1;
  loadHistory(want || 'all');
};
function submitResultSearch(){
  RESULT_QUERY = $('resultSearch').value.trim().toLowerCase();
  RESULT_PAGE = 1;
  loadHistory($('filter').value || 'all');
}
$('resultSearchBtn').onclick = submitResultSearch;
$('resultSearch').onkeydown = e => {
  if(e.key === 'Enter'){ e.preventDefault(); submitResultSearch(); }
};
$('resultPrev').onclick = () => {
  if(RESULT_PAGE <= 1) return;
  RESULT_PAGE -= 1; loadHistory($('filter').value || 'all');
};
$('resultNext').onclick = () => {
  if(!HIST || !HIST.has_next) return;
  RESULT_PAGE += 1; loadHistory($('filter').value || 'all');
};

/* ---- 历史任务：摘要分页，结果仍复用主表的服务端分页 ---- */
let TASK_HISTORY_PAGE = 1;
let TASK_HISTORY_DATA = null;
function updateResultContext(){
  const active = Boolean(RESULT_TASK_ID);
  $('resultTitle').textContent = active ? '历史结果' : '最近结果';
  if(active) $('resultContext').classList.add('show');
  else $('resultContext').classList.remove('show');
  $('resultContextText').textContent = active ? (RESULT_TASK_LABEL || RESULT_TASK_ID) : '';
}
function taskStatusLabel(status){
  return ({running:'运行中',complete:'已完成',incomplete:'未完成',stopped:'已停止',
           resumable:'已停止，可继续',paused:'已暂停，可继续',pausing:'正在暂停',
           resuming:'恢复中',stopping:'停止中',
           blocked_source_changed:'源已变化',failed_nonresumable:'不可恢复',
           archived:'历史结果'})[status] || status || '历史结果';
}
function taskTime(value){
  const stamp = Number(value||0) * 1000;
  if(!stamp) return '--';
  return new Date(stamp).toLocaleString('zh-CN', {hour12:false});
}
function taskHistoryRow(item){
  const done = item.done == null ? '--' : num(item.done);
  const total = item.total == null ? '--' : num(item.total);
  const concurrency = item.threads == null ? '--' :
    `${num(item.processes||1)} 进程 × ${num(item.threads)} 线程`;
  const elapsed = item.elapsed == null ? '--' : `${Number(item.elapsed).toFixed(1)} 秒`;
  const size = `${(Number(item.bytes||0)/1048576).toFixed(1)} MB`;
  const busy = ['running','pausing','resuming','stopping'].includes(String(item.status||''));
  const startLine = Number((item.settings||{}).start_line || 1);
  return `<div class="task-history-item" data-task-id="${esc(item.id)}">
    <div class="task-history-main">
      <div class="task-history-title">
        <span class="file">${esc(item.account_name||'历史任务')}</span>
        <span class="task-history-status ${esc(item.status||'')}">${esc(taskStatusLabel(item.status))}</span>
        ${item.current ? '<span class="task-history-status">当前</span>' : ''}
      </div>
      <div class="task-history-meta">
        <span>${esc(taskTime(item.started_at))}</span><span>${esc(item.id)}</span>
        <span>已完成 ${done} / 总数 ${total}</span><span>${esc(concurrency)}</span>
        <span>${esc(elapsed)}</span><span>${esc(size)}</span>
        <span>起始行 ${num(startLine)}</span>
        <span>第 ${num(item.attempt_no||1)} 次运行</span>
        ${Number(item.unknown_inflight||0) ? `<span>停止时未知 ${num(item.unknown_inflight)} 条，将重新验证</span>` : ''}
        ${item.stop_message ? `<span>停止原因：${esc(item.stop_message)}</span>` : ''}
        ${item.resume_blocked_reason ? `<span>不可继续：${esc(item.resume_blocked_reason)}</span>` : ''}
      </div>
    </div>
    <div class="task-history-actions">
      <button class="btn ghost" type="button" data-open-task="${esc(item.id)}">查看结果</button>
      <button class="btn ghost" type="button" data-export-task="${esc(item.id)}">导出全部</button>
    </div>
  </div>`;
}
function setTaskHistoryModal(open){
  $('taskHistoryModal').classList.toggle('show', open);
  $('taskHistoryModal').setAttribute('aria-hidden', open ? 'false' : 'true');
}
async function loadTaskHistory(page=TASK_HISTORY_PAGE){
  TASK_HISTORY_PAGE = Math.max(1, Number(page)||1);
  $('taskHistoryList').innerHTML = '<div class="history-empty">正在读取历史任务…</div>';
  const query = $('taskHistorySearch').value.trim();
  try{
    const data = await (await fetch(`/api/task-history?page=${TASK_HISTORY_PAGE}&limit=20&query=${encodeURIComponent(query)}`)).json();
    if(data.error) throw new Error(data.error);
    TASK_HISTORY_DATA = data;
    TASK_HISTORY_PAGE = Number(data.page||1);
    $('taskHistoryList').innerHTML = data.rows && data.rows.length
      ? data.rows.map(taskHistoryRow).join('')
      : '<div class="history-empty">没有找到历史任务</div>';
    $('taskHistoryCount').textContent = `共 ${num(data.total)} 个任务`;
    $('taskHistoryPage').textContent = `第 ${num(data.page||1)} / ${num(data.pages||1)} 页`;
    $('taskHistoryPrev').disabled = !data.has_prev;
    $('taskHistoryNext').disabled = !data.has_next;
  }catch(error){
    $('taskHistoryList').innerHTML = `<div class="history-empty">读取失败：${esc(error.message||error)}</div>`;
  }
}
function openTaskResult(item){
  RESULT_TASK_ID = String(item.id||'');
  RESULT_TASK_LABEL = `${item.account_name||'历史任务'} · ${taskTime(item.started_at)}`;
  RESULT_QUERY = '';
  RESULT_PAGE = 1;
  HIST = null;
  $('resultSearch').value = '';
  $('filter').value = 'all';
  updateResultContext();
  setTaskHistoryModal(false);
  loadHistory('all');
}
$('auView').onclick = () => {
  const q = new URLSearchParams();
  if(RESULT_TASK_ID) q.set('task_id', RESULT_TASK_ID);
  if(RESULT_QUERY) q.set('query', RESULT_QUERY);
  window.open('/au?'+q.toString(), '_blank', 'noopener');
};
async function exportTaskResult(item){
  RESULT_TASK_ID = String(item.id||'');
  RESULT_TASK_LABEL = `${item.account_name||'历史任务'} · ${taskTime(item.started_at)}`;
  RESULT_QUERY = '';
  RESULT_PAGE = 1;
  HIST = null;
  $('resultSearch').value = '';
  $('filter').value = 'all';
  updateResultContext();
  setTaskHistoryModal(false);
  await exportAs('txt');
}
$('taskHistory').onclick = () => {
  setTaskHistoryModal(true);
  loadTaskHistory(1);
};
$('closeTaskHistory').onclick = $('dismissTaskHistory').onclick = () => setTaskHistoryModal(false);
$('taskHistoryModal').addEventListener('click', e => {
  if(e.target === $('taskHistoryModal')) setTaskHistoryModal(false);
});
$('taskHistorySearchBtn').onclick = () => loadTaskHistory(1);
$('taskHistorySearch').onkeydown = e => {
  if(e.key === 'Enter'){ e.preventDefault(); loadTaskHistory(1); }
};
$('taskHistoryPrev').onclick = () => loadTaskHistory(TASK_HISTORY_PAGE-1);
$('taskHistoryNext').onclick = () => loadTaskHistory(TASK_HISTORY_PAGE+1);
$('taskHistoryList').addEventListener('click', async e => {
  const openButton = e.target.closest && e.target.closest('[data-open-task]');
  const exportButton = e.target.closest && e.target.closest('[data-export-task]');
  if(openButton){
    const item = (TASK_HISTORY_DATA.rows||[]).find(row=>row.id===openButton.dataset.openTask);
    if(item) openTaskResult(item);
    return;
  }
  if(exportButton){
    const item = (TASK_HISTORY_DATA.rows||[]).find(row=>row.id===exportButton.dataset.exportTask);
    if(item) await exportTaskResult(item);
  }
});
$('currentResults').onclick = () => {
  RESULT_TASK_ID = ''; RESULT_TASK_LABEL = ''; RESULT_QUERY = ''; RESULT_PAGE = 1; HIST = null;
  $('resultSearch').value = ''; updateResultContext();
  loadHistory($('filter').value || 'all');
};

/* ---- 主循环 ---- */
function setStat(id, v){
  const el = $(id);
  const raw = Number(v ?? 0);
  const value = Number.isFinite(raw) ? raw : 0;
  el.textContent = shortNum(value);
  el.title = `精确值：${num(value)}`;
  el.setAttribute?.('aria-label', el.title);
}
function renderSkippedCount(v){
  const el = $('pSkipped');
  const raw = Number(v ?? 0);
  const count = Number.isFinite(raw) ? Math.max(0, Math.floor(raw)) : 0;
  el.textContent = `已跳过：${shortNum(count)} 次`;
  el.title = `同邮箱已有成功标记，跳过 ${num(count)} 次；按记录次数统计，不是去重账号数`;
  el.setAttribute?.('aria-label', `已跳过 ${num(count)} 次`);
}
function renderDevicePool(d){
  if(d.need_login || !['device_total','device_registered','device_ready'].some(key => d[key] != null)) return;
  const count = d.running ? (d.device_registered ?? d.device_ready)
    : (d.device_total ?? d.device_registered ?? d.device_ready);
  $('devicePoolCount').textContent = `${d.running ? '已注册设备' : '当前设备'}：${num(count)} 台 · ${d.running ? '运行中不可清空' : '任务停止后可清空'}`;
  $('mDevices').textContent = d.running
    ? `已注册设备池 已就绪 ${num(d.device_registered ?? d.device_ready)} / 使用中 ${num(d.device_in_use)} / 注册中 ${num(d.device_registering)}`
    : `已注册设备池 总设备 ${num(d.device_total ?? d.device_registered ?? d.device_ready)} / 当前空闲`;
}
let LIVE_READ_FAILURES = 0;
let LAST_LIVE_SUCCESS_AT = 0;

async function tick(){
  if(TICK_RUNNING) return;
  TICK_RUNNING = true;
  const controller = new AbortController();
  // 高并发或首次建立结果索引时允许服务端完成读取；超时只重连，不停止任务。
  const timeout = setTimeout(()=>controller.abort(), 30000);
  let d;
  try{
    const response = await fetch('/api/live?t='+Date.now(), {signal:controller.signal});
    if(typeof response.ok === 'boolean' && !response.ok)
      throw new Error(`HTTP ${response.status}`);
    d = await response.json();
    LIVE_READ_FAILURES = 0;
    LAST_LIVE_SUCCESS_AT = Date.now();
  }
  catch(e){
    LIVE_READ_FAILURES += 1;
    const cause = e && e.name === 'AbortError'
      ? '状态读取超时（30秒）'
      : `状态读取失败：${e && e.message ? e.message : e}`;
    $('stateTag').innerHTML = '<span class="dot" style="background:#f59e0b"></span>'
      + '监控重连中（后台任务继续）';
    $('modeHint').textContent = `${cause}；只影响页面刷新，不会发送停止命令，后台任务继续运行，正在重试（第 ${LIVE_READ_FAILURES} 次）`;
    $('stateTag').title = LAST_LIVE_SUCCESS_AT
      ? `上次成功读取：${new Date(LAST_LIVE_SUCCESS_AT).toLocaleTimeString('zh-CN',{hour12:false})}`
      : '尚未成功读取状态';
    return;
  }
  finally{ clearTimeout(timeout); TICK_RUNNING = false; }
  if(queuedSourcePending && !d.running) resetSelectedSourceView({preparing:true});
  if(selectedSourcePending && !d.running){
    // /api/live still represents the just-finished historical task until the
    // next Start.  Present a clean source-preview frame instead of combining
    // that task's counters with the new file's asynchronously discovered total.
    d = {...d, error:null, running:false, finished:false, selected_source:true,
         status:'ready', stop_reason:'', stop_message:'', total:accountParsedTotal,
         done:0, incomplete:0, rate:0, per_hour:0, eta:null, elapsed:0,
         by_status:{}, by_retry:{}, recent:[], retried:0, retry_waiting:0,
         worker_stages:{current:{}, wall_seconds:{}}};
  }
  // 准备页没有 live.json 时仍先显示设备数，不能被提示分支提前截断。
  renderDevicePool(d);
  if(d.error){
    if(d.need_login){ $('gate').style.display='flex'; $('pwd').focus(); return; }
    $('stateTag').innerHTML='<span class="dot" style="background:#9ca3af"></span>'+esc(d.error);
    return;
  }
  const by = d.by_status || {};
  const done = Number(d.done) || 0;
  const total = dashboardTotal(d, done);
  if(d.running) d.total = total;
  setStat('sTotal', total); setStat('sDone', done);
  $('sTotal').title = d.total_is_estimate
    ? '流式任务：当前为验证字节流已发现数量，最终总数以读取完成为准' : '';
  setStat('sLeft', Math.max(0, total-done));
  $('sRate').textContent = (d.rate||0).toFixed(1);
  setStat('sValid', by.valid);
  setStat('sWrong', by.wrong_password); setStat('sLock', by.locked);
  setStat('sInactive', by.not_active);
  setStat('sSuspicious', by.suspicious);
  setStat('s2fa', by.need_2fa); setStat('sNF', by.not_found);
  setStat('sTO', by.timeout);
  setStat('sOther', OTHER_RESULT_STATUSES.reduce(
    (count, status) => count + Number(by[status] || 0), 0));
  renderSkippedCount(by.duplicate_skipped);

  const estimatedTotal = Boolean(d.running && d.total_is_estimate);
  const pct = (!estimatedTotal && total) ? Math.min(100, done/total*100) : 0;
  $('bar').style.width = estimatedTotal ? '0%' : pct.toFixed(1)+'%';
  $('pText').textContent = estimatedTotal
    ? `${num(done)} / 已发现 ${num(total)}` : `${num(done)} / ${num(total)}`;
  $('pPct').textContent = estimatedTotal ? '读取中' : pct.toFixed(1)+'%';
  $('pSpeed').textContent = `${num(d.per_hour)} 条/小时`;

  const elapsed = Math.max(0, Math.floor(Number(d.elapsed)||0));
  const hh = String(Math.floor(elapsed/3600)).padStart(2,'0');
  const mm = String(Math.floor(elapsed%3600/60)).padStart(2,'0');
  const ss = String(elapsed%60).padStart(2,'0');
  $('runtimeLabel').textContent = d.selected_source ? '等待开始'
    : d.running ? '已运行' : (d.finished ? '本次用时' : '已运行');
  $('runtime').textContent = `${hh}:${mm}:${ss}`;
  $('runtime').title = d.started ? `启动 ${d.started}` : '';
  $('backend').textContent = [d.backend, d.engine].filter(Boolean).join('·') || '--';
  $('backend').style.color = d.backend==='gmpy2' ? 'var(--green)' : 'var(--red)';
  const threads = Number(d.threads) || Number($('threads').value) || 0;
  const processes = Number(d.processes) || Number($('processes').value) || 1;
  const totalThreads = Number(d.total_threads) || threads * processes;
  $('mThreads').textContent = processes>1
    ? (totalThreads === threads * processes
      ? `${threads} 线程 × ${processes} 进程`
      : `总 ${totalThreads} 线程 · ${processes} 进程`)
    : `${threads} 线程`;
  const procCores = d.proc_cpu_cores ?? d.cpu_cores ?? 0;
  const nowCores = d.proc_cpu_now;
  $('mCpu').textContent = nowCores == null
    ? `CPU 平均 ${procCores.toFixed(2)} 核`
    : `CPU 当前 ${Number(nowCores).toFixed(2)} 核 · 平均 ${procCores.toFixed(2)} 核`
    + (d.cpu_per_account ? ` · ${d.cpu_per_account.toFixed(1)} ms/条` : '');
  $('mP50').textContent = `p50 ${d.p50 ?? '--'} ms · p90 ${d.p90 ?? '--'} ms`;
  $('mOtp').textContent = `公共头 命中 ${num(d.otp_hit)} / 拉取 ${num(d.otp_fetch)}`;
  const rk = d.by_retry || {};
  const rkText = Object.keys(rk).length
    ? ' · ' + Object.entries(rk).map(([k,v]) => `${k}:${v}`).join(' ') : '';
  $('mRetry').textContent = `重试 ${num(d.retried)}`
    + (Number(d.retry_waiting) > 0
      ? ` · 等待 ${num(d.retry_waiting)}（${Number(d.retry_delay_seconds||3).toFixed(0)}秒延迟队列）`
      : '') + rkText;
  const stages = d.worker_stages || {};
  const sc = stages.current || {};
  const stageOther = ['startup_gate','device_info','header_cache','account_queue','result_write','idle']
    .reduce((sum,key)=>sum+Number(sc[key]||0),0);
  $('mStages').textContent = `线程阶段 校验 ${num(sc.apple_check)} · 公共头 ${num(sc.header_fetch)} · 代理 ${num(sc.proxy_acquire)} · 重试换IP ${num(sc.retry_ip)} · 退避 ${num(sc.retry_backoff)} · 设备 ${num(sc.device)} · 其他 ${num(stageOther)} · 完成 ${num(sc.done)}`;
  $('mStages').title = JSON.stringify({累计秒:stages.wall_seconds||{}, 当前最久毫秒:stages.current_oldest_ms||{}});
  const pool = d.ip_pool || {};
  const startup = d.startup || {};
  const startupLabels = {
    device_scan:'扫描设备', device_load:'读取设备', spawning:'启动进程',
    proxy_fetch:'拉取代理', device_register:'注册设备', public_header:'获取公共头', ready:'准备就绪',
    running:'业务校验', pausing:'正在暂停', paused:'已暂停',
    complete:'任务完成', stopped:'任务停止'
  };
  const startupActive = Boolean(d.running && done === 0 && startup.phase);
  $('startupPanel').classList.toggle('show', startupActive);
  $('mStartupPhase').textContent = `${startupLabels[startup.phase] || '正在初始化'} · ${startup.message || ''}`;
  $('mStartupProxy').textContent = `代理 IP：已拉取 ${num(startup.proxy_fetched)} / 目标 ${num(startup.proxy_target)} · 库存 ${num(startup.proxy_available)} · API ${num(startup.proxy_api_calls)} 次`;
  $('mStartupDevices').textContent = `设备：发现 ${num(startup.device_discovered)} · 读取 ${num(startup.device_loaded)} · 可用 ${num(startup.device_ready)} / 目标 ${num(startup.device_target)} · 注册中 ${num(startup.device_registering)}`;
  $('mStartupHeaders').textContent = `线程：已创建 ${num(startup.threads_created)} / ${num(threads*processes)} · 已占设备 ${num(startup.workers_started)} · 公共头等待 ${num(startup.public_header_waiting)} · 就绪 ${num(startup.public_header_ready)} · 业务请求中 ${num(startup.business_inflight)} · 超时重取 ${num(startup.public_header_retries)} · 并发上限 ${num(startup.public_header_limit)}`;
  $('mStartupProcesses').textContent = `进程：已就绪 ${num(startup.process_ready)} / ${num(startup.process_total)}`;
  const poolAvailable = pool.available == null ? null : Number(pool.available);
  const poolLow = pool.low_water == null ? null : Number(pool.low_water);
  const poolHigh = pool.high_water == null ? null : Number(pool.high_water);
  const poolStateFor = p => !d.running
    ? (d.finished ? '任务结束' : '待启动')
    : p.supplier_alive === false
      ? '供应中断'
      : p.available != null && p.low_water != null && Number(p.available) < Number(p.low_water)
        ? '补货中' : p.available == null ? '等待' : '正常';
  const poolState = poolStateFor(pool);
  const processPools = Array.isArray(pool.by_process) ? pool.by_process : [];
  if(processPools.length > 1){
    const perProcess = processPools.map(p => `P${p.process} `
      + `${p.available == null ? '--' : num(p.available)}`
      + `/${p.low_water == null ? '--' : num(p.low_water)}`
      + `/${p.high_water == null ? '--' : num(p.high_water)} ${poolStateFor(p)}`).join(' · ');
    $('mIpPool').textContent = `IP池 ${perProcess} · 合计 `
      + `${poolAvailable == null ? '--' : num(poolAvailable)}`
      + `/${poolLow == null ? '--' : num(poolLow)}`
      + `/${poolHigh == null ? '--' : num(poolHigh)}`;
  }else{
    $('mIpPool').textContent = `IP池 库存 ${poolAvailable == null ? '--' : num(poolAvailable)}`
      + ` / 低水位 ${poolLow == null ? '--' : num(poolLow)}`
      + ` / 目标 ${poolHigh == null ? '--' : num(poolHigh)} · ${poolState}`;
  }
  $('mIpPool').style.color = poolState === '供应中断' ? 'var(--red)'
    : poolState === '补货中' ? 'var(--amber)'
    : poolState === '正常' ? 'var(--green)' : 'var(--dim)';
  const re = d.register_error_types || {};
  const reTop = Object.entries(re).sort((a,b)=>b[1]-a[1]).slice(0,2)
    .map(([k,v])=>`${k} ${num(v)}`).join(' · ');
  $('mRegErr').textContent = `注册换代理 ${num(d.register_errors)}`
    + (reTop ? ` · ${reTop}` : '');
  $('mEta').textContent = d.eta == null ? '--' : `剩 ${formatRemainingSeconds(d.eta)}`;

  const stoppedReason = d.stop_message || '未知原因';
  $('stateTag').innerHTML = d.running
    ? d.pause_requested
      ? `<span class="dot" style="background:var(--amber)"></span>正在暂停 · 等待已领取线程完成`
      : `<span class="dot" style="background:var(--blue)"></span>${startupActive ? '启动中 · '+(startupLabels[startup.phase] || '初始化') : '运行中'}`
    : d.selected_source
      ? `<span class="dot" style="background:var(--blue)"></span>新文件已选择 · 等待开始`
    : d.finished
      ? `<span class="dot" style="background:var(--green)"></span>${d.status==='complete'?'已完成':'部分完成'}`
      : `<span class="dot" style="background:#9ca3af"></span>已停止 · ${esc(stoppedReason)}`;
  // 只有确认状态后才改按钮；fetch 失败时保持原样，避免永久 disabled
  if(typeof d.running === 'boolean'){
    syncStartButton(d.running);
    $('pause').disabled = !d.running || Boolean(d.pause_requested);
    $('stop').disabled = !d.running;
    $('accountHistory').disabled = d.running;
    $('accountHistory').dataset.running = d.running ? '1' : '0';
    $('manageAccountFiles').disabled = d.running;
    // Start/stop responses own the capture button state.  A live.json frame
    // may be up to five seconds old and must never undo a recent click.
    if(!d.running) applyDiagnosticState({enabled:false});
  }
  const cleanup = d.successful_cleanup || {};
  $('modeHint').textContent = startupActive
    ? (startup.message || '正在初始化')
    : d.selected_source
      ? '旧任务已归档；当前面板属于新文件'
    : cleanup.removed_lines
      ? `已自动删除 ${num(cleanup.removed_lines)} 条同邮箱冗余数据`
      : d.incomplete ? `⚠ 缺 ${num(d.incomplete)} 条` : '本地执行';

  LAST = d;
  const want = $('filter').value;
  if(!selectedSourcePending && !RESULT_TASK_ID && !RESULT_QUERY) loadHistory(want || 'all', true);
  else if(!HIST) renderRows();

  if(d.running && !uploadSelectionPending && !showAccountTotal &&
     d.accounts && d.accounts !== shownAccounts){
    shownAccounts = d.accounts;
    loadAccounts(d.accounts);
  }
}

let LAST = null;
let HIST = null;          // 筛选时从 /api/results 拿的历史结果
let TICK_RUNNING = false; // 慢请求时不叠加轮询，避免页面突然卡顿
let HIST_SEQ = 0;
let HIST_LOADING = false;
let HIST_PENDING = null;
let HIST_ABORT = null;
let RESULT_PAGE = 1;
let RESULT_QUERY = '';
let RESULT_TASK_ID = '';
let RESULT_TASK_LABEL = '';

function auLabel(state, value){
  const labels = {missing:'（字段缺失）', blank:'（空白值）', null:'（null）',
    non_string:'（非字符串）', no_response:'（无该阶段响应）'};
  return state === 'present' ? String(value ?? '') : (labels[state] || '（旧记录未采集）');
}
function auHtml(r){
  const text = auLabel(r.gsa_au_state, r.gsa_au);
  const events = Array.isArray(r.gsa_au_events) ? r.gsa_au_events : [];
  const trace = events.map(e=>`${e.stage}: ${auLabel(e.state,e.au)}; ec=${e.ec ?? '--'}; hsc=${e.hsc ?? '--'}`).join(' → ');
  return `<span class="mono" title="${esc(trace || text)}">${esc(text)}</span>`;
}

function stageHtml(r){
  const stages = {init:'init', http_init:'init', complete:'complete', http_complete:'complete', comp:'complete'};
  const stage = stages[String(r.stage || '').toLowerCase()] || '--';
  const raw = Number(r.attempts || 1);
  const attempts = Number.isFinite(raw) ? Math.max(1, Math.floor(raw)) : 1;
  const wraw = Number(r.web_attempts || 0);
  const web = Number.isFinite(wraw) ? Math.max(0, Math.floor(wraw)) : 0;
  const title = stage === '--' ? '此记录未保存 GSA 阶段，不推测历史数据'
    : `GSA 最后一次：${stage}；共 ${attempts} 次，重试 ${attempts-1} 次；Web ${web} 次（不覆盖 GSA 阶段）`;
  return `<span class="mono" title="${esc(title)}">${esc(stage)}</span>`;
}

function rowHtml(r, idx){
  const st = r.status || 'unknown';
  const att = (r.attempts && r.attempts > 1)
    ? ` <span class="badge b-blue" style="font-size:10px">×${esc(r.attempts)}</span>` : '';
  const seconds = r.ms == null ? '--' : (Number(r.ms) / 1000).toFixed(2);
  const deviceUses = Number(r.device_uses);
  const deviceLimit = Number(r.device_limit);
  const deviceOver = deviceLimit > 0 && deviceUses > deviceLimit;
  const deviceUseText = Number.isFinite(deviceUses) && deviceUses > 0
    ? `${deviceUses}${deviceLimit > 0 ? '/'+deviceLimit : ''}` : '--';
  const secret = r.password == null || r.password === ''
    ? '<span style="color:#cbd5e1">--</span>'
    : `<span title="点一下复制" style="font-family:ui-monospace,Menlo,monospace">${esc(r.password)}</span>`;
  return `<tr>
    <td class="mono">${esc(idx)}</td>
    <td>${esc(String(r.email||'').slice(0,32)||'--')}</td>
    <td class="pass">${secret}</td>
    <td><span class="badge ${cls(st)}">${esc(statusLabel(st))}</span>${att}</td>
    <td class="mono">${seconds}</td>
    <td class="mono">${esc(r.slot ?? '--')}</td>
    <td class="mono">${esc(r.device_model || '--')}</td>
    <td class="mono">${esc(r.device_os_version || '--')}</td>
    <td class="mono">${esc(r.device_id || '--')}</td>
    <td class="mono" style="${deviceOver?'color:var(--red);font-weight:700':''}">
      ${deviceOver?'⚠ ':''}${esc(deviceUseText)}</td>
    <td>${stageHtml(r)}</td>
    <td style="font-size:11px">${auHtml(r)}</td>
    <td class="mono">${esc(r.http ?? '--')}</td>
    <td class="mono">${esc(r.ec ?? '--')}</td>
    <td style="font-size:11px">${webReviewHtml(r)}</td>
    <td style="color:#6b7280;font-size:11.5px;max-width:340px;overflow:hidden;
        text-overflow:ellipsis" title="${esc(r.detail||'')}">
      ${esc(String(r.detail||'--').slice(0,64))}</td>
    <td><button type="button" class="timeout-detail-btn"
      data-timeout-detail="${esc(encodeURIComponent(JSON.stringify(timeoutDetailPayload(r))))}">详情</button></td>
  </tr>`;
}

function timeoutDetailPayload(r){
  return {
    email:String(r.email||''), status:String(r.status||''),
    stage:String(r.stage||''), http:r.http ?? null, ec:r.ec ?? null,
    gsa_au_state:String(r.gsa_au_state||''), gsa_au:r.gsa_au ?? null,
    gsa_au_events:Array.isArray(r.gsa_au_events) ? r.gsa_au_events : [],
    attempt_details:Array.isArray(r.attempt_details) ? r.attempt_details : [],
    attempts:Number(r.attempts||1),
    retry_reason:String(r.retry_reason||''), detail:String(r.detail||''),
    proxy_changed:Boolean(r.proxy_changed),
    proxy_change_count:Number(r.proxy_change_count||0),
    proxy_entries:Array.isArray(r.proxy_entries) ? r.proxy_entries.map(String).filter(Boolean) : [],
    retry_ip_ms:Array.isArray(r.retry_ip_ms) ? r.retry_ip_ms.map(v=>Number(v)||0) : [],
    ip_wait_none:Boolean(r.ip_wait_none)
  };
}

function timeoutDetailText(r, full){
  const details = Array.isArray(r.attempt_details) ? r.attempt_details : [];
  const timeoutCount = details.filter(item=>item && item.timeout_like).length;
  const entries = Array.isArray(r.proxy_entries)
    ? r.proxy_entries.map(String).filter(Boolean) : [];
  const retries = Math.max(0, Number(r.attempts || 1) - 1);
  const changeCount = Number(r.proxy_change_count || 0);
  const acquired = Math.max(0, entries.length - 1);
  const waits = Array.isArray(r.retry_ip_ms) ? r.retry_ip_ms : [];
  const parts = [];
  if(timeoutCount) parts.push(`超时/换IP ${timeoutCount} 次`);
  if(changeCount > 0 || r.proxy_changed){
    parts.push(`已换入口 ${changeCount || 1} 次`);
  }else if(acquired > 0){
    parts.push(`已重取入口 ${acquired} 次，但入口未变`);
  }else if(r.ip_wait_none){
    parts.push('未取到新入口');
  }else{
    parts.push('未触发换入口');
  }
  parts.push(`重试 ${retries} 次`);
  if(waits.length) parts.push(`取入口 ${waits.map(v=>Math.round(Number(v)||0)+'ms').join('/')}`);
  if(full && entries.length) parts.push(`入口 ${entries.join(' → ')}`);
  return parts.join(' · ');
}

function setTimeoutDetailModal(open){
  $('timeoutModal').classList.toggle('show', open);
  $('timeoutModal').setAttribute('aria-hidden', open ? 'false' : 'true');
}

function openTimeoutDetail(r){
  const entries = Array.isArray(r.proxy_entries) ? r.proxy_entries : [];
  const waits = Array.isArray(r.retry_ip_ms) ? r.retry_ip_ms : [];
  const retries = Math.max(0, Number(r.attempts||1)-1);
  const events = Array.isArray(r.gsa_au_events) ? r.gsa_au_events : [];
  const details = Array.isArray(r.attempt_details) ? r.attempt_details : [];
  const stage = String(r.stage||'');
  const finalEvent = [...events].reverse().find(item=>item && item.stage===stage)
    || [...events].reverse().find(item=>item) || {};
  const ec = r.ec ?? finalEvent.ec ?? null;
  const hsc = finalEvent.hsc ?? null;
  const auState = String(r.gsa_au_state || finalEvent.state || '');
  const auValue = r.gsa_au ?? finalEvent.au ?? null;
  const timeoutCount = details.filter(item=>item && item.timeout_like).length;
  const timeoutCountText = details.length ? String(timeoutCount)
    : (r.status === 'timeout' ? '旧记录未保存' : '0');
  $('timeoutAccount').textContent = r.email || '--';
  $('timeoutResult').textContent = `HTTP ${r.http ?? '--'} · ${r.status || 'timeout'}`;
  $('timeoutStage').textContent = stage || '--';
  $('timeoutCodes').textContent = `EC ${ec ?? '--'} / HSC ${hsc ?? '--'}`;
  $('timeoutAu').textContent = auLabel(auState, auValue);
  $('timeoutReason').textContent = r.retry_reason || '--';
  $('timeoutChange').textContent = r.proxy_change_count > 0 || r.proxy_changed
    ? `已换入口 ${r.proxy_change_count || 1} 次`
    : entries.length > 1 ? `已重取 ${entries.length-1} 次，入口未变`
    : r.ip_wait_none ? '未取到新入口' : '未触发换入口';
  $('timeoutAttempts').textContent = `${retries} 次（共 ${r.attempts || 1} 次请求；超时/换IP ${timeoutCountText}）`;
  $('timeoutWaits').textContent = waits.length
    ? waits.map(v=>Math.round(Number(v)||0)+'ms').join(' / ') : '--';
  $('timeoutMessage').textContent = r.detail || '--';
  const trace = details.length ? details : [{
    attempt:Number(r.attempts||1), stage, status:r.status,
    http:r.http, ec, hsc, au_state:auState, au:auValue,
    retry_reason:r.retry_reason, timeout_like:(r.status==='timeout')
  }];
  $('timeoutAttemptTrace').innerHTML = trace.map((item,index)=>{
    const label = Number(item.attempt||index+1);
    const au = auLabel(String(item.au_state||''), item.au);
    const bits = [
      item.stage||'--', `HTTP ${item.http ?? '--'}`,
      `EC ${item.ec ?? '--'}`, `HSC ${item.hsc ?? '--'}`,
      `AU ${au}`, item.status||'--'
    ];
    if(item.timeout_like) bits.push('超时/换IP');
    if(item.retry_reason) bits.push(String(item.retry_reason));
    if(item.elapsed_ms != null) bits.push(`${Math.round(Number(item.elapsed_ms)||0)}ms`);
    return `<li><span class="step">${esc(label)}</span><span>${esc(bits.join(' · '))}</span></li>`;
  }).join('');
  $('timeoutRoute').innerHTML = entries.length
    ? entries.map((entry,index)=>`<li><span class="step">${index+1}</span><span>${esc(entry)}</span></li>`).join('')
    : '<li><span class="step">–</span><span>没有记录到代理入口</span></li>';
  setTimeoutDetailModal(true);
}

$('rows').addEventListener('click', e => {
  const button = e.target.closest && e.target.closest('.timeout-detail-btn');
  if(!button) return;
  try{
    openTimeoutDetail(JSON.parse(decodeURIComponent(button.dataset.timeoutDetail||'')));
  }catch(error){
    openTimeoutDetail({status:'timeout', detail:'详情数据解析失败'});
  }
});
$('closeTimeoutDetail').addEventListener('click', () => setTimeoutDetailModal(false));
$('dismissTimeoutDetail').addEventListener('click', () => setTimeoutDetailModal(false));
$('timeoutModal').addEventListener('click', e => {
  if(e.target === $('timeoutModal')) setTimeoutDetailModal(false);
});

async function loadHistory(want, quiet=false, requestedPage=RESULT_PAGE, requestedQuery=RESULT_QUERY){
  const page = 1;
  const query = String(requestedQuery||'').trim().toLowerCase();
  if(requestedQuery === RESULT_QUERY) RESULT_QUERY = query;
  RESULT_PAGE = 1;
  const taskId = RESULT_TASK_ID;
  if(query && (query.length > 254 || !/^[^@\s]+@[^@\s]+$/.test(query))){
    HIST = {preview:true, rows:[], shown:0, status:want, query, task_id:taskId, page:1};
    $('tblHint').textContent = '请输入完整邮箱；不对海量结果做模糊扫描';
    renderRows();
    return;
  }
  if(HIST_LOADING){ HIST_PENDING = [want, quiet, page, query];
    if(!quiet && HIST_ABORT) HIST_ABORT.abort();
    return;
  }
  HIST_LOADING = true;
  const seq = ++HIST_SEQ;
  const controller = new AbortController();
  HIST_ABORT = controller;
  const timeout = setTimeout(()=>controller.abort(), 10000);
  if(!quiet) $('tblHint').textContent = query ? '正在按邮箱索引查询…' : '正在读取前100条…';
  try{
    const task = taskId ? `&task_id=${encodeURIComponent(taskId)}` : '';
    const response = await fetch(`/api/results?preview=1&status=${encodeURIComponent(want)}&limit=100&page=1&query=${encodeURIComponent(query)}${task}`, {signal:controller.signal});
    const r = await response.json();
    if(response.ok === false || r.error) throw new Error(r.error || '结果查询失败');
    if(seq !== HIST_SEQ) return;
    const stillCurrent = want === ($('filter').value || 'all') &&
      query === RESULT_QUERY && page === RESULT_PAGE &&
      String(r.task_id||'') === RESULT_TASK_ID;
    if(!stillCurrent) return;
    r.rows = Array.isArray(r.rows) ? r.rows.slice(0, 100) : [];
    r.shown = r.rows.length;
    r.preview = true; r.page = 1; r.has_prev = false; r.has_next = false;
    const changed = !HIST || HIST.revision !== r.revision ||
      HIST.query !== r.query || HIST.status !== r.status ||
      HIST.shown !== r.shown || HIST.has_more !== r.has_more;
    HIST = r;
    $('tblHint').textContent = query
      ? `邮箱匹配：显示 ${num(r.shown)} 条${r.has_more ? '（还有更多，仅展示前100条）' : ''}`
      : `仅显示前 ${num(r.shown)} 条；更多结果请输入完整邮箱查询`;
    $('resultPageInfo').textContent = '预览上限100条，不进行全量翻页';
    $('resultPrev').disabled = !r.has_prev;
    $('resultNext').disabled = !r.has_next;
    if(changed) renderRows();
  }catch(e){
    if(seq === HIST_SEQ && query === RESULT_QUERY && taskId === RESULT_TASK_ID){
      $('tblHint').textContent = e.name === 'AbortError' ? '查询已取消或超时，请重试' : e.message;
      if(!quiet){
        HIST = {preview:true, rows:[], shown:0, status:want, query, task_id:taskId, page:1};
        renderRows();
      }
    }
  }finally{
    clearTimeout(timeout);
    if(HIST_ABORT === controller) HIST_ABORT = null;
    HIST_LOADING = false;
    if(HIST_PENDING){
      const pending = HIST_PENDING; HIST_PENDING = null;
      loadHistory(pending[0], pending[1], pending[2], pending[3]);
    }
  }
}

function renderRows(){
  const want = $('filter').value;
  const query = RESULT_QUERY;
  const useHist = Boolean(HIST && HIST.status === (want || 'all') &&
                          HIST.query === query && Number(HIST.page||1) === RESULT_PAGE &&
                          String(HIST.task_id||'') === RESULT_TASK_ID);
  const rec = useHist ? ((HIST && HIST.rows) || [])
                      : ((LAST && LAST.recent) || []).slice().reverse();
  const base = useHist ? Math.max(0, Number(HIST.total||0) - (RESULT_PAGE-1)*100)
                       : ((LAST && LAST.done) || 0);
  $('rows').innerHTML = rec.length ? rec.map((r,i)=>rowHtml(r, useHist && HIST.preview ? i + 1 : base - i)).join('')
    : `<tr><td colspan="17" style="text-align:center;color:#9ca3af;padding:24px">
        ${useHist ? '这个分类下还没有记录' : '还没有结果'}</td></tr>`;
}

async function loadAccounts(path){
  if(accountLoadRunning) return;
  accountLoadRunning = true;
  const q = path ? ('&path='+encodeURIComponent(path)) : '';
  try{
    const a = await (await fetch('/api/accounts?t='+Date.now()+q)).json();
    renderAccounts(a);
  }finally{ accountLoadRunning = false; }
}
clearLegacyTaskSettings(); loadAccounts(); loadAccountHistory(); loadLocalFileCapability();
setInterval(()=>{ if(accountPreparationActive) loadAccounts(); }, 1000);
loadDiagnosticState();
tick(); setInterval(tick, 1000);
setInterval(loadDiagnosticState, 1000);
</script></body></html>"""
PAGE = PAGE.replace('__OTHER_RESULT_STATUSES__', json.dumps(OTHER_RESULT_STATUSES))
PAGE = PAGE.replace('__APP_VERSION__', APP_VERSION)


def main():
    global PYTHON
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8777)
    ap.add_argument('--host', default='0.0.0.0', help='监听地址，默认对外')
    ap.add_argument('--password', default=os.environ.get('GSA_PASSWORD', 'mtx123'),
                    help='控制台密码，默认 mtx123')
    ap.add_argument('--accounts', default=None,
                    help='账号文件；不传时自动恢复最后一次上传')
    ap.add_argument('--browser-select', action='store_true',
                    help='启动时不预选账号文件，由浏览器上传或选择历史文件')
    ap.add_argument('--python', default=PYTHON)
    args = ap.parse_args()
    STATE['accounts'] = ('' if args.browser_select
                         else args.accounts or _startup_accounts())
    PYTHON = args.python
    if not os.path.exists(PYTHON):
        print(f'警告: 找不到解释器 {PYTHON}')
    global PASSWORD
    PASSWORD = args.password or 'mtx123'
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f'控制台: http://{args.host}:{args.port}   密码: {PASSWORD}')
    print(f'账号文件: {STATE["accounts"] or "未选择（请在浏览器上传或选择）"}')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop_job()
        server.shutdown()


if __name__ == '__main__':
    main()
