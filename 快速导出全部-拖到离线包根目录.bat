@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "SELF=%~f0"
set "PY=runtime\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERROR] 请把本文件放到离线包最外层，和 app、runtime 文件夹同级。
  pause
  exit /b 2
)
if not exist "app\data" (
  echo [ERROR] 找不到 app\data。
  pause
  exit /b 2
)
set "TMP=%TEMP%\idchecker-fast-export-%RANDOM%-%RANDOM%.py"
"%PY%" -c "import os,pathlib; s=pathlib.Path(os.environ['SELF']).read_text(encoding='utf-8'); m='__'+'PYTHON_PAYLOAD__'; pathlib.Path(os.environ['TMP']).write_text(s.split(m,1)[1].lstrip('\r\n'),encoding='utf-8')"
if errorlevel 1 (
  echo [ERROR] 无法解包快速导出程序。
  pause
  exit /b 3
)
"%PY%" "%TMP%" "%CD%\app"
set "RC=%ERRORLEVEL%"
del /q "%TMP%" >nul 2>nul
echo.
if not "%RC%"=="0" echo [ERROR] 导出失败，错误码 %RC%。
pause
exit /b %RC%
__PYTHON_PAYLOAD__
from __future__ import annotations
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile

LABELS = [
    ('not_found', '不存在', ('not_found',)),
    ('timeout', '超时', ('timeout',)),
    ('error', '错误', ('error',)),
    ('wrong_password', '密码错误', ('wrong_password',)),
    ('valid', '密码正确', ('valid',)),
    ('need_2fa', '双重验证', ('need_2fa',)),
    ('not_active', '未激活', ('not_active',)),
    ('undetermined', '未判定', ('undetermined', 'need_mac', 'suspicious')),
    ('locked', '已锁定', ('locked', 'security_lock')),
]
IGNORED = {'duplicate_skipped', 'replayed_existing'}


def ledger_kind(path: Path) -> str:
    return 'byte' if path.name.endswith('.byte-ledger.sqlite3') else 'dense'


def connect(path: Path):
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro',
                         uri=True, timeout=30)
    db.execute('PRAGMA query_only=ON')
    db.execute('PRAGMA temp_store=MEMORY')
    return db


def task_ledgers(folder: Path):
    values = list(folder.glob('*.jsonl.byte-ledger.sqlite3'))
    values += list(folder.glob('*.jsonl.ledger.sqlite3'))
    return sorted(set(values))


def find_tasks(app: Path):
    tasks = app / 'data' / 'tasks'
    values = []
    if tasks.is_dir():
        for folder in tasks.glob('run-*'):
            if not folder.is_dir():
                continue
            ledgers = task_ledgers(folder)
            if not ledgers:
                continue
            stamp = max(path.stat().st_mtime for path in ledgers)
            size = sum(path.stat().st_size for path in ledgers)
            values.append((stamp, folder, ledgers, size))
    values.sort(reverse=True, key=lambda row: row[0])
    return values


def found_statuses(ledgers):
    found = set()
    for path in ledgers:
        db = connect(path)
        try:
            if ledger_kind(path) == 'byte':
                sql = "SELECT DISTINCT status FROM byte_terminal WHERE kind='valid'"
            else:
                sql = 'SELECT DISTINCT status FROM results'
            found.update(str(row[0]) for row in db.execute(sql) if row[0])
        finally:
            db.close()
    return found


def selected_groups(found):
    known = set()
    groups = []
    for key, label, aliases in LABELS:
        present = tuple(status for status in aliases if status in found)
        known.update(aliases)
        if present:
            groups.append((key, label, present))
    unknown = tuple(sorted(found - known - IGNORED))
    if unknown:
        for index, (key, label, statuses) in enumerate(groups):
            if key == 'error':
                groups[index] = (key, label, statuses + unknown)
                break
        else:
            groups.insert(2, ('error', '错误', unknown))
    return groups


def json1_available(db):
    try:
        return db.execute(
            "SELECT json_extract('{\"p\":\"ok\"}','$.p')").fetchone()[0] == 'ok'
    except sqlite3.DatabaseError:
        return False


def account_rows(path: Path, statuses):
    marks = ','.join('?' for _ in statuses)
    db = connect(path)
    try:
        native = json1_available(db)
        if ledger_kind(path) == 'byte':
            if native:
                sql = (
                    "SELECT email,CASE WHEN json_valid(payload) "
                    "THEN json_extract(payload,'$.password') END "
                    "FROM byte_terminal WHERE kind='valid' AND status IN (" +
                    marks + ') ORDER BY line_start')
                for email, password in db.execute(sql, statuses):
                    yield str(email or ''), str(password or '')
            else:
                sql = (
                    "SELECT email,payload FROM byte_terminal "
                    "WHERE kind='valid' AND status IN (" + marks +
                    ') ORDER BY line_start')
                for email, payload in db.execute(sql, statuses):
                    try:
                        password = json.loads(payload).get('password')
                    except (TypeError, ValueError):
                        password = ''
                    yield str(email or ''), str(password or '')
        else:
            if native:
                sql = (
                    "SELECT CASE WHEN json_valid(payload) "
                    "THEN json_extract(payload,'$.email') END,"
                    "CASE WHEN json_valid(payload) "
                    "THEN json_extract(payload,'$.password') END "
                    "FROM results WHERE status IN (" + marks +
                    ') ORDER BY row_id')
                for email, password in db.execute(sql, statuses):
                    yield str(email or ''), str(password or '')
            else:
                sql = ('SELECT payload FROM results WHERE status IN (' +
                       marks + ') ORDER BY row_id')
                for (payload,) in db.execute(sql, statuses):
                    try:
                        row = json.loads(payload)
                    except (TypeError, ValueError):
                        continue
                    yield str(row.get('email') or ''), str(row.get('password') or '')
    finally:
        db.close()


def choose_task(tasks):
    print('\n可导出的历史任务（最新在前）：')
    for index, (stamp, folder, ledgers, size) in enumerate(tasks[:20], 1):
        when = dt.datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M:%S')
        print(f'  {index:>2}. {folder.name}  {when}  '
              f'{len(ledgers)} 个分片  {size/1024/1024:.1f} MB 索引')
    answer = input('\n输入序号，直接回车导出最新任务 [1]：').strip()
    if not answer:
        return tasks[0]
    try:
        index = int(answer)
    except ValueError:
        raise SystemExit('序号无效。')
    if index < 1 or index > min(20, len(tasks)):
        raise SystemExit('序号超出范围。')
    return tasks[index - 1]


def main():
    if len(sys.argv) != 2:
        raise SystemExit('缺少 app 目录。')
    app = Path(sys.argv[1]).resolve()
    if not (app / 'data').is_dir():
        raise SystemExit(f'找不到数据目录：{app / "data"}')
    tasks = find_tasks(app)
    if not tasks:
        raise SystemExit('没有找到可导出的任务账本。')
    _, folder, ledgers, _ = choose_task(tasks)
    found = found_statuses(ledgers)
    groups = selected_groups(found)
    if not groups:
        raise SystemExit('该任务还没有可导出的结果。')

    package = app.parent
    output_dir = package / '快速导出'
    output_dir.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
    final_zip = output_dir / f'{stamp}_全部_账号.zip'
    temp_root = Path(tempfile.mkdtemp(prefix='.fast-export-', dir=output_dir))
    zip_tmp = temp_root / 'result.zip'
    parts = []
    total = 0
    started = time.perf_counter()
    try:
        print(f'\n任务：{folder.name}')
        print('格式：一个 ZIP，只含 分类名(数量).txt')
        for _, label, statuses in groups:
            part = temp_root / (label + '.txt')
            count = 0
            with part.open('w', encoding='utf-8', newline='') as output:
                for ledger in ledgers:
                    for email, password in account_rows(ledger, statuses):
                        email = email.strip()
                        if not email or not password:
                            continue
                        output.write(email + '----' + password + '\n')
                        count += 1
                        if count % 100000 == 0:
                            elapsed = max(0.001, time.perf_counter() - started)
                            print(f'\r{label}：{count:,} 条  '
                                  f'{total+count:,.0f} 条累计  '
                                  f'{(total+count)/elapsed:,.0f} 条/秒',
                                  end='', flush=True)
            if count:
                print(f'\r{label}：{count:,} 条' + ' ' * 45)
                parts.append((label, count, part))
                total += count

        with zipfile.ZipFile(zip_tmp, 'w', compression=zipfile.ZIP_STORED,
                             allowZip64=True) as bundle:
            for label, count, part in parts:
                bundle.write(part, arcname=f'{label}({count}).txt')
        os.replace(zip_tmp, final_zip)
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)

    elapsed = time.perf_counter() - started
    print('\n导出完成。')
    print(f'记录：{total:,} 条')
    print(f'耗时：{elapsed:.1f} 秒')
    print(f'文件：{final_zip}')
    print(f'大小：{final_zip.stat().st_size/1024/1024:.1f} MB')
    try:
        os.startfile(output_dir)
    except (AttributeError, OSError):
        pass


if __name__ == '__main__':
    main()
