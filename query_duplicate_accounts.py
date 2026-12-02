#!/usr/bin/env python3
"""Export each repeated account/password credential once with its count."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path


MAX_LINE_BYTES = 64 * 1024
PROGRESS_INTERVAL_SECONDS = 1.0
PROGRESS_BAR_WIDTH = 28
ACCOUNT_BUCKETS = 64


def _format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0 or seconds == float("inf"):
        return "--:--"
    value = max(0, int(seconds + 0.5))
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


class ConsoleProgress:
    def __init__(self, phase: str, total: int):
        self.phase = phase
        self.total = max(0, int(total))
        self.started = time.monotonic()
        self.last_update = 0.0
        self.finished = False
        self.update(0, 0, force=True)

    def update(self, done: int, lines: int, force: bool = False) -> None:
        if self.finished:
            return
        now = time.monotonic()
        if not force and done < self.total and now - self.last_update < PROGRESS_INTERVAL_SECONDS:
            return
        elapsed = max(0.000001, now - self.started)
        percent = 100.0 if self.total == 0 else min(100.0, done * 100.0 / self.total)
        filled = int(PROGRESS_BAR_WIDTH * percent / 100.0)
        bar = "#" * filled + "-" * (PROGRESS_BAR_WIDTH - filled)
        speed = done / elapsed
        remaining = ((self.total - done) / speed) if speed > 0 and done < self.total else 0.0
        complete = done >= self.total
        print(
            f"\r{self.phase} [{bar}] {percent:6.2f}%  "
            f"{done / 1024**3:.2f}/{self.total / 1024**3:.2f} GiB  "
            f"{lines:,} rows  {speed / 1024**2:.1f} MiB/s  "
            f"ETA {_format_duration(remaining)}",
            end="\n" if complete else "",
            flush=True,
        )
        self.last_update = now
        self.finished = complete


def iter_accounts(path: Path):
    total = path.stat().st_size
    done = 0
    reporter = ConsoleProgress("Scanning account file", total)
    with path.open("rb") as source:
        for line_number, raw in enumerate(source, 1):
            done += len(raw)
            payload = raw.rstrip(b"\r\n")
            if len(payload) > MAX_LINE_BYTES:
                record = (line_number, None, None, "oversized")
            else:
                text = payload.decode("utf-8", errors="strict")
                if line_number == 1:
                    text = text.lstrip("\ufeff")
                body = text.strip()
                if not body:
                    record = (line_number, None, None, "empty")
                else:
                    account, separator, password = body.partition("----")
                    account, password = account.strip(), password.strip()
                    if not separator or not account or not password:
                        record = (line_number, None, None, "format")
                    else:
                        record = (line_number, account.casefold(), password, "valid")
            reporter.update(done, line_number)
            yield record
    reporter.update(total, locals().get("line_number", 0), force=True)


def credential_key(account: str, password: str) -> bytes:
    return account.encode("utf-8") + b"\0" + password.encode("utf-8")


def account_bucket(key: bytes) -> int:
    return hashlib.blake2b(key, digest_size=1).digest()[0] % ACCOUNT_BUCKETS


def find_duplicate_accounts(path: Path, output: Path):
    counts = dict(lines=0, valid=0, empty=0, format=0, oversized=0)
    unique_credentials = duplicate_credentials = extra_occurrences = 0
    with tempfile.TemporaryDirectory(prefix="idcheck-account-buckets-") as temporary:
        root = Path(temporary)
        bucket_paths = [root / f"bucket-{index:02d}.txt" for index in range(ACCOUNT_BUCKETS)]
        handles = [item.open("wb", buffering=1024 * 1024) for item in bucket_paths]
        try:
            for line, account, password, kind in iter_accounts(path):
                counts["lines"] = line
                if kind != "valid":
                    counts[kind] += 1
                    continue
                counts["valid"] += 1
                key = credential_key(account, password)
                handles[account_bucket(key)].write(key + b"\n")
        finally:
            for handle in handles:
                handle.close()

        total_bucket_bytes = sum(item.stat().st_size for item in bucket_paths)
        reporter = ConsoleProgress("Exporting repeated credentials", total_bucket_bytes)
        checked = 0
        with output.open("w", encoding="utf-8-sig", newline="\n") as result:
            for bucket_path in bucket_paths:
                local: dict[bytes, int] = {}
                with bucket_path.open("rb") as bucket:
                    for raw in bucket:
                        key = raw.rstrip(b"\n")
                        local[key] = local.get(key, 0) + 1
                for key, count in local.items():
                    if count > 1:
                        account, password = key.split(b"\0", 1)
                        result.write(
                            account.decode("utf-8") + "----" +
                            password.decode("utf-8") + f" *{count}\n"
                        )
                        duplicate_credentials += 1
                        extra_occurrences += count - 1
                unique_credentials += len(local)
                checked += bucket_path.stat().st_size
                reporter.update(checked, unique_credentials)
        reporter.update(total_bucket_bytes, unique_credentials, force=True)
    return counts, unique_credentials, duplicate_credentials, extra_occurrences


def main() -> int:
    parser = argparse.ArgumentParser(
        description="输入账号TXT路径，相同账号----密码只导出一次并附重复次数。"
    )
    parser.add_argument("account_file", nargs="?", help="账号TXT路径")
    parser.add_argument("--output-dir", default="duplicate-account-output")
    args = parser.parse_args()
    value = args.account_file
    if not value:
        value = input("请输入账号TXT路径（也可把文件拖到窗口后回车）：").strip()
    path = Path(value.strip().strip('"')).expanduser().resolve()
    if not path.is_file() or path.suffix.lower() != ".txt":
        print(f"[错误] 请选择存在的TXT文件：{path}", file=sys.stderr)
        return 2

    out = Path(args.output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    duplicate_path = out / f"重复账号密码-{stamp}.txt"
    print(f"正在查询：{path}")
    print("规则：完整的账号----密码相同才算重复；每组只导出一次并附出现次数。")
    try:
        counts, unique, duplicates, extras = find_duplicate_accounts(path, duplicate_path)
    except UnicodeDecodeError:
        print("[错误] 文件不是UTF-8文本，请转换编码后重试。", file=sys.stderr)
        return 3
    except OSError as exc:
        print(f"[错误] 查询失败：{exc}", file=sys.stderr)
        return 4

    if not duplicates:
        duplicate_path.unlink(missing_ok=True)
    summary_path = out / f"重复账号查询摘要-{stamp}.txt"
    summary = (
        f"输入文件: {path}\n"
        f"总行数: {counts['lines']}\n"
        f"有效账号行: {counts['valid']}\n"
        f"唯一账号密码组合数: {unique}\n"
        f"重复账号密码组合数: {duplicates}\n"
        f"多出的重复行数: {extras}\n"
        f"空行: {counts['empty']}\n"
        f"格式错误: {counts['format']}\n"
        f"超长行: {counts['oversized']}\n"
        f"重复账号密码文件: {duplicate_path if duplicates else '无'}\n"
    )
    summary_path.write_text(summary, encoding="utf-8-sig")
    print(summary, end="")
    print(f"摘要：{summary_path}")
    if duplicates:
        print(f"[发现重复] 每组账号----密码只写一次并附次数：{duplicate_path}")
        return 10
    print("[未发现重复账号密码组合]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
