"""Planning facade used before invoking the existing worker implementation."""
from __future__ import annotations

from dataclasses import dataclass

from .task_spec import TaskSpec


@dataclass(frozen=True)
class ProcessRange:
    index: int
    row_start: int
    row_count: int
    threads: int


@dataclass(frozen=True)
class LegacyRunPlan:
    effective_total: int
    process_count: int
    per_process_threads: int
    total_threads: int
    ranges: tuple[ProcessRange, ...] = ()


class TaskRunner:
    """Task 1 facade; execution remains delegated to simple.py/run_mp.py."""

    def __init__(self, spec: TaskSpec):
        self.spec = spec

    def _effective_total(self, source_total: int) -> int:
        execution = self.spec.execution
        available = max(0, int(source_total) - execution.offset)
        return available if not execution.limit else min(execution.limit, available)

    def plan_web_start(self, source_total: int) -> LegacyRunPlan:
        """Exactly preserve web.start_job's legacy process/thread shrinking."""
        execution = self.spec.execution
        effective = self._effective_total(source_total)
        processes = execution.processes
        threads = execution.per_process_threads
        if effective > 0:
            processes = min(
                processes, max(1, (effective + threads - 1) // threads))
            if processes == 1:
                threads = min(threads, effective)
        return LegacyRunPlan(
            effective_total=effective,
            process_count=processes,
            per_process_threads=threads,
            total_threads=min(effective, threads * processes),
        )

    def plan_worker_ranges(self, source_total: int) -> LegacyRunPlan:
        """Exactly preserve run_mp.build_jobs range and thread semantics."""
        execution = self.spec.execution
        effective = self._effective_total(source_total)
        requested = execution.processes
        threads = execution.per_process_threads
        process_count = (
            min(requested, max(1, (effective + threads - 1) // threads))
            if effective else 0
        )
        per = ((effective + process_count - 1) // process_count
               if process_count else 0)
        ranges = []
        for index in range(process_count):
            row_start = execution.offset + index * per
            left = effective - index * per
            row_count = min(per, left)
            if row_count <= 0:
                break
            ranges.append(ProcessRange(
                index=index, row_start=row_start, row_count=row_count,
                threads=min(threads, row_count),
            ))
        actual_threads = sum(item.threads for item in ranges)
        return LegacyRunPlan(
            effective_total=effective,
            process_count=len(ranges),
            per_process_threads=threads,
            total_threads=actual_threads,
            ranges=tuple(ranges),
        )
