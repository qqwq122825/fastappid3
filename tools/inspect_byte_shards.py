#!/usr/bin/env python3
"""Offline T1 verifier: plan and scan a large account file without networking."""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gsanode.byte_range_source import (  # noqa: E402
    ByteRangeAccountSource, plan_byte_shards,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate byte-shard ownership without sending requests")
    parser.add_argument("source")
    parser.add_argument("--processes", type=int, default=8)
    parser.add_argument("--concurrency", type=int, default=2000)
    parser.add_argument("--max-line-bytes", type=int, default=64 * 1024)
    parser.add_argument("--plan", default="")
    args = parser.parse_args()

    plan = plan_byte_shards(args.source, processes=args.processes,
                            total_concurrency=args.concurrency)
    plan_path = args.plan or str(Path(args.source).with_suffix(
        Path(args.source).suffix + ".byte-plan.json"))
    plan.save(plan_path)
    started = time.monotonic()
    total = collections.Counter()
    per_shard = []
    # Shards are scanned in range order and every shard yields line offsets in
    # order, so one previous offset proves global strict monotonicity without
    # retaining hundreds of millions of IDs in memory.
    previous_offset = -1
    for shard in plan.shards:
        source = ByteRangeAccountSource(
            args.source, shard.range_start, shard.range_end,
            max_line_bytes=args.max_line_bytes,
            expected_identity=plan.source)
        counts = collections.Counter()
        for line in source.iter_lines():
            if line.line_start_offset <= previous_offset:
                raise RuntimeError(
                    f"non-monotonic/duplicate line offset {line.line_start_offset}")
            previous_offset = line.line_start_offset
            counts[line.kind.value] += 1
        total.update(counts)
        per_shard.append({
            "shard": shard.shard_id, "threads": shard.threads,
            "range": [shard.range_start, shard.range_end],
            "aligned_start": source.aligned_start,
            "actual_io_bytes": source.actual_io_bytes,
            "stop_reason": source.stop_reason,
            "counts": dict(counts),
        })
    elapsed = time.monotonic() - started
    result = {
        "source_bytes": plan.source.size,
        "fixed_plan_id": plan.fixed_plan_id,
        "plan_path": str(Path(plan_path).resolve()),
        "elapsed_seconds": round(elapsed, 3),
        "scan_mib_per_second": round(
            plan.source.size / 1024 / 1024 / elapsed, 2) if elapsed else None,
        "counts": dict(total), "shards": per_shard,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
