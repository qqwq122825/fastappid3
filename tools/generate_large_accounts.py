#!/usr/bin/env python3
"""Generate a large, real (non-sparse) account file by repeating valid rows."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time


GIB = 1024 ** 3
DEFAULT_BLOCK_BYTES = 32 * 1024 * 1024
INDEX_FORMAT_VERSION = 1
CHECKPOINT_EVERY = 10_000


def _source_lines(path: Path) -> list[bytes]:
    text = path.read_text(encoding="utf-8-sig")
    rows = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "----" not in line:
            raise ValueError(f"invalid account row (missing ----): {line[:80]}")
        rows.append((line + "\n").encode("utf-8"))
    if not rows:
        raise ValueError("input has no valid account rows")
    return rows


def generate_file(source: str | Path, output: str | Path, target_bytes: int, *,
                  block_bytes: int = DEFAULT_BLOCK_BYTES, progress=None) -> int:
    """Write exactly ``target_bytes`` and a reusable companion sparse index."""
    source, output = Path(source), Path(output)
    rows = _source_lines(source)
    shortest = min(rows, key=len)
    if target_bytes < len(shortest):
        raise ValueError("target is smaller than the shortest valid account row")
    pattern = b"".join(rows)
    repeats = max(1, int(block_bytes) // len(pattern))
    block = pattern * repeats
    written = 0
    normal_rows = 0
    digest = hashlib.sha256()
    started = time.monotonic()
    last_report = 0.0

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb", buffering=1024 * 1024) as handle:
        # Always reserve one valid final row. It is padded with spaces before
        # its newline so the resulting file is exactly the requested size;
        # the account parser strips those harmless trailing spaces.
        while target_bytes - written >= len(block) + len(shortest):
            handle.write(block)
            digest.update(block)
            written += len(block)
            normal_rows += repeats * len(rows)
            now = time.monotonic()
            if progress and now - last_report >= 1.0:
                progress(written, target_bytes, now - started)
                last_report = now
        while target_bytes - written >= len(pattern) + len(shortest):
            handle.write(pattern)
            digest.update(pattern)
            written += len(pattern)
            normal_rows += len(rows)
        remaining = target_bytes - written
        final = shortest[:-1] + (b" " * (remaining - len(shortest))) + b"\n"
        handle.write(final)
        digest.update(final)
        written += len(final)
        handle.flush()
        os.fsync(handle.fileno())
    stat = output.stat()
    total_rows = normal_rows + 1
    row_lengths = [len(row) for row in rows]
    prefix = [0]
    for length in row_lengths:
        prefix.append(prefix[-1] + length)
    checkpoints = [[0, 0]]
    for row_id in range(CHECKPOINT_EVERY, total_rows, CHECKPOINT_EVERY):
        cycles, remainder = divmod(row_id, len(rows))
        checkpoints.append([row_id, cycles * len(pattern) + prefix[remainder]])
    metadata = {
        "companion_format": "idcheck-generated-index-v1",
        "index_format_version": INDEX_FORMAT_VERSION,
        "parser_version": 1,
        "normalization_version": 1,
        "order_policy": "source_order",
        "source_path": str(output.resolve()),
        "source_sha256": digest.hexdigest(),
        "source_identity": {
            "size": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns),
            "ctime_ns": int(stat.st_ctime_ns), "device": int(stat.st_dev),
            "inode": int(stat.st_ino),
        },
        "source_size": written,
        "total_valid": total_rows,
        "physical_lines": total_rows,
        "format_errors": 0, "empty_lines": 0, "oversized_lines": 0,
        "max_record_bytes": 64 * 1024,
        "checkpoint_every": CHECKPOINT_EVERY,
        "checkpoint_bytes": 4 * 1024 * 1024,
        "checkpoints": checkpoints,
        "stats_approximate": True,
        "top_domains": [], "password_lengths": [],
        "password_equals_account": 0,
        "prepared_at": time.time(),
    }
    companion = Path(str(output) + ".idcheck-index.json")
    temporary = companion.with_suffix(companion.suffix + ".tmp")
    temporary.write_text(json.dumps(metadata, ensure_ascii=False,
                                    separators=(",", ":")), encoding="utf-8")
    os.replace(temporary, companion)
    if progress:
        progress(written, target_bytes, time.monotonic() - started)
    return written


def _display(done: int, total: int, elapsed: float) -> None:
    rate = done / max(elapsed, 0.001)
    left = max(0, total - done)
    eta = left / rate if rate else 0
    message = (f"{done / total * 100:6.2f}%  "
               f"{done / GIB:6.2f}/{total / GIB:.2f} GiB  "
               f"{rate / 1024 / 1024:7.1f} MiB/s  "
               f"ETA {eta / 60:5.1f} min")
    print("\r" + message + " " * 8, end="", flush=True)
    if done >= total:
        print()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", help="small UTF-8 account file")
    parser.add_argument("--output", help="destination .txt")
    parser.add_argument("--size-gib", type=float, default=10.0)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    source = Path(args.input).expanduser().resolve()
    output = (Path(args.output).expanduser().resolve() if args.output else
              source.with_name(f"{source.stem}-10GiB.txt"))
    if source == output:
        parser.error("output must differ from input")
    if output.exists() and not args.force:
        parser.error(f"output already exists: {output}")
    target = int(float(args.size_gib) * GIB)
    try:
        written = generate_file(source, output, target, progress=_display)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Created: {output}")
    print(f"Bytes: {written:,} ({written / GIB:.2f} GiB)")
    print(f"Companion index: {output}.idcheck-index.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
