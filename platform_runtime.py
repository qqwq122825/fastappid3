"""Small cross-platform runtime helpers shared by the Web controller/workers.

Linux keeps its process-group implementation in :mod:`web`.  Windows uses
``psutil`` because Win32 process groups don't provide a reliable equivalent of
``killpg`` for a detached controller that may have been restarted.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time


IS_WINDOWS = os.name == 'nt'
CREATE_NEW_PROCESS_GROUP = getattr(
    subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200)


def atomic_json_replace(path, payload, *, replace_attempts=40):
    """Publish JSON without exposing a partial file to concurrent readers.

    Windows can transiently reject ``os.replace`` while antivirus, indexing or
    another process holds the destination without delete sharing.  Use a
    writer-unique temporary name and bounded retries; callers decide whether a
    final PermissionError is fatal for their data class.
    """
    target = os.path.realpath(str(path))
    os.makedirs(os.path.dirname(target) or '.', exist_ok=True)
    temporary = (f'{target}.{os.getpid()}.{threading.get_ident()}.'
                 f'{time.monotonic_ns()}.tmp')
    try:
        with open(temporary, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
        attempts = max(1, int(replace_attempts))
        for attempt in range(attempts):
            try:
                os.replace(temporary, target)
                return
            except PermissionError:
                if attempt + 1 >= attempts:
                    raise
                time.sleep(min(0.1, 0.005 * (attempt + 1)))
    finally:
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass


def venv_python(base_dir, *, windows=IS_WINDOWS, fallback=None):
    """Return this checkout's virtualenv interpreter on either platform."""
    relative = (('Scripts', 'python.exe') if windows
                else ('bin', 'python'))
    candidate = os.path.join(base_dir, '.venv', *relative)
    return candidate if os.path.exists(candidate) else (fallback or sys.executable)


def task_popen_kwargs(*, windows=IS_WINDOWS):
    """Start one independently manageable top-level task."""
    if windows:
        return {'creationflags': CREATE_NEW_PROCESS_GROUP}
    return {'start_new_session': True}


def utf8_child_environment(environ=None):
    """Keep Chinese progress/error logs readable on Windows code pages."""
    child = dict(os.environ if environ is None else environ)
    child.setdefault('PYTHONUTF8', '1')
    child.setdefault('PYTHONIOENCODING', 'utf-8')
    return child


def _psutil():
    try:
        import psutil
    except ImportError as exc:  # pragma: no cover - guarded by requirements.txt
        raise RuntimeError('Windows 进程管理需要安装 psutil') from exc
    return psutil


def windows_pid_start_token(pid):
    """Stable identity token that prevents acting on a reused Windows PID."""
    psutil = _psutil()
    try:
        return f'{psutil.Process(int(pid)).create_time():.6f}'
    except (psutil.Error, OSError, ValueError):
        return None


def windows_process_alive(pid):
    psutil = _psutil()
    try:
        process = psutil.Process(int(pid))
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.Error, OSError, ValueError):
        return False


def windows_process_tree_cpu_seconds(pid):
    """Return cumulative CPU seconds for a root and all current descendants."""
    psutil = _psutil()
    try:
        root = psutil.Process(int(pid))
        processes = [root, *root.children(recursive=True)]
    except (psutil.Error, OSError, ValueError):
        return None
    total = 0.0
    found = False
    for process in processes:
        try:
            times = process.cpu_times()
            total += float(times.user) + float(times.system)
            found = True
        except (psutil.Error, OSError, ValueError):
            continue
    return total if found else None


def stop_windows_process_tree(pid, timeout=2.0):
    """Terminate one persisted task tree, then force-kill only survivors.

    Returns ``(forced, stopped)``.  Descendants are snapshotted before the root
    is terminated so they remain controllable even if Windows reparents them.
    """
    psutil = _psutil()
    try:
        root = psutil.Process(int(pid))
        descendants = root.children(recursive=True)
    except psutil.NoSuchProcess:
        return False, True
    except (psutil.Error, OSError, ValueError):
        return False, False

    targets = [*reversed(descendants), root]
    for process in targets:
        try:
            process.terminate()
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError):
            pass
    _gone, alive = psutil.wait_procs(targets, timeout=max(0.0, float(timeout)))
    forced = bool(alive)
    for process in alive:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError):
            pass
    if alive:
        _gone, alive = psutil.wait_procs(alive, timeout=1.0)
    # A final short identity-safe check avoids reporting success while a kill
    # is still being delivered, without making the HTTP Stop request hang.
    def still_running(process):
        try:
            return process.is_running()
        except (psutil.Error, OSError):
            return False

    if alive:
        until = time.monotonic() + 0.25
        while time.monotonic() < until and any(map(still_running, alive)):
            time.sleep(0.01)
    stopped = not any(map(still_running, alive))
    return forced, stopped
