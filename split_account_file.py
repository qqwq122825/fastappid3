#!/usr/bin/env python3
"""Split a UTF-8 account TXT into line-safe 512 MiB text files."""
from __future__ import annotations

import argparse
import codecs
import datetime as dt
import os
import sys
import time
from pathlib import Path


DEFAULT_SIZE_MIB = 512
BAR_WIDTH = 28


def duration(seconds: float) -> str:
    value = max(0, int(seconds + 0.5))
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


class Progress:
    def __init__(self, total: int):
        self.total = total
        self.started = time.monotonic()
        self.last = 0.0
        self.finished = False
        self.update(0, 0, 0, force=True)

    def update(self, done: int, lines: int, parts: int, force: bool = False):
        if self.finished:
            return
        now = time.monotonic()
        if not force and done < self.total and now - self.last < 1.0:
            return
        elapsed = max(0.000001, now - self.started)
        percent = 100.0 if not self.total else min(100.0, done * 100.0 / self.total)
        filled = int(BAR_WIDTH * percent / 100.0)
        speed = done / elapsed
        eta = (self.total - done) / speed if speed > 0 and done < self.total else 0.0
        complete = done >= self.total
        print(
            f"\rSplitting [{'#' * filled}{'-' * (BAR_WIDTH - filled)}] {percent:6.2f}%  "
            f"{done / 1024**3:.2f}/{self.total / 1024**3:.2f} GiB  "
            f"{lines:,} lines  {parts} parts  {speed / 1024**2:.1f} MiB/s  ETA {duration(eta)}",
            end="\n" if complete else "",
            flush=True,
        )
        self.last = now
        self.finished = complete


def split_file(source: Path, output: Path, limit: int):
    total = source.stat().st_size
    if total <= 0:
        raise ValueError("input file is empty")
    output.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as probe:
        source_has_bom = probe.read(len(codecs.BOM_UTF8)) == codecs.BOM_UTF8
    progress = Progress(total)
    part_number = lines = done = payload_bytes = 0
    part_handle = None
    part_path = None
    part_size = part_lines = 0
    parts = []

    def close_part():
        nonlocal part_handle, part_path, part_size, part_lines
        if part_handle is not None:
            part_handle.flush()
            part_handle.close()
            parts.append((part_path, part_size, part_lines))
            part_handle = None

    def open_part():
        nonlocal part_handle, part_path, part_size, part_lines, part_number
        part_number += 1
        part_path = output / f"{source.stem}.part-{part_number:04d}.txt"
        part_handle = part_path.open("wb", buffering=1024 * 1024)
        part_handle.write(codecs.BOM_UTF8)
        part_size = len(codecs.BOM_UTF8)
        part_lines = 0

    try:
        with source.open("rb") as handle:
            for raw in handle:
                done += len(raw)
                if lines == 0 and raw.startswith(codecs.BOM_UTF8):
                    raw = raw[len(codecs.BOM_UTF8):]
                if len(raw) + len(codecs.BOM_UTF8) > limit:
                    raise ValueError(f"single line exceeds slice size at line {lines + 1}")
                if part_handle is None:
                    open_part()
                if part_lines and part_size + len(raw) > limit:
                    close_part()
                    open_part()
                part_handle.write(raw)
                part_size += len(raw)
                payload_bytes += len(raw)
                part_lines += 1
                lines += 1
                progress.update(done, lines, part_number)
        close_part()
        progress.update(total, lines, part_number, force=True)
    except BaseException:
        if part_handle is not None:
            part_handle.close()
        raise

    if not parts or sum(item[2] for item in parts) != lines:
        raise RuntimeError("slice line-count verification failed")
    if any(item[1] > limit for item in parts):
        raise RuntimeError("slice size verification failed")
    expected_payload = total - (len(codecs.BOM_UTF8) if source_has_bom else 0)
    if payload_bytes != expected_payload:
        raise RuntimeError("slice payload-byte verification failed")
    return parts, lines, payload_bytes


def main() -> int:
    parser = argparse.ArgumentParser(description="split one account TXT into line-safe 512 MiB files")
    parser.add_argument("account_file", nargs="?", help="account TXT path")
    parser.add_argument("--size-mib", type=int, default=DEFAULT_SIZE_MIB)
    parser.add_argument("--output-dir")
    args = parser.parse_args()
    value = args.account_file or input("Enter or drag the account TXT path, then press Enter: ").strip()
    source = Path(value.strip().strip('"')).expanduser().resolve()
    if not source.is_file() or source.suffix.lower() != ".txt":
        print(f"[ERROR] Select an existing TXT file: {source}", file=sys.stderr)
        return 2
    if args.size_mib < 1:
        print("[ERROR] --size-mib must be at least 1", file=sys.stderr)
        return 2
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    output = (Path(args.output_dir).resolve() if args.output_dir else
              source.parent / f"{source.stem}-{args.size_mib}MiB-slices-{stamp}")
    limit = args.size_mib * 1024 * 1024
    print(f"Input: {source}")
    print(f"Output: {output}")
    print(f"Maximum part size: {args.size_mib} MiB; account lines will never be split.")
    try:
        parts, lines, payload = split_file(source, output, limit)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[ERROR] Split failed: {exc}", file=sys.stderr)
        return 3
    summary = output / "切片摘要.txt"
    summary.write_text(
        f"输入文件: {source}\n切片大小上限: {args.size_mib} MiB\n"
        f"总行数: {lines}\n切片数量: {len(parts)}\n有效载荷字节: {payload}\n" +
        "\n".join(f"{item[0].name}\t{item[1]} bytes\t{item[2]} lines" for item in parts) + "\n",
        encoding="utf-8-sig",
    )
    print(f"Complete: {len(parts)} parts, {lines:,} lines.")
    print(f"Open folder: {output}")
    print(f"Summary: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
