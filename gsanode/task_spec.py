"""Versioned immutable task definition for local and future managed execution."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping
import uuid


TASK_SPEC_SCHEMA_VERSION = 1
LEGACY_ORDER_POLICY = "legacy_seeded_shuffle"
STREAM_ORDER_POLICY = "source_order"
_ALLOWED_MODES = {"local", "managed"}
_ALLOWED_ORDER_POLICIES = {LEGACY_ORDER_POLICY, STREAM_ORDER_POLICY}


@dataclass(frozen=True)
class SourceSpec:
    path: str
    kind: str = "local_file"
    source_id: str | None = None
    source_generation: str | None = None

    def __post_init__(self) -> None:
        if self.kind != "local_file":
            raise ValueError(f"unsupported source kind: {self.kind}")
        if not str(self.path).strip():
            raise ValueError("source path is required")

    @property
    def absolute_path(self) -> str:
        return str(Path(self.path).expanduser().resolve())


@dataclass(frozen=True)
class ExecutionSpec:
    """Task 1 preserves the legacy per-process thread interpretation."""

    processes: int
    per_process_threads: int
    total_concurrency: int | None = None
    limit: int = 0
    offset: int = 0
    timeout: float = 20.0
    retry: int = 2

    def __post_init__(self) -> None:
        if self.processes < 1:
            raise ValueError("processes must be >= 1")
        if self.per_process_threads < 1:
            raise ValueError("per_process_threads must be >= 1")
        if self.total_concurrency is not None and self.total_concurrency < 1:
            raise ValueError("total_concurrency must be >= 1")
        if self.limit < 0 or self.offset < 0:
            raise ValueError("limit and offset must be >= 0")
        if self.timeout <= 0:
            raise ValueError("timeout must be > 0")
        if self.retry < 0:
            raise ValueError("retry must be >= 0")


@dataclass(frozen=True)
class TaskSpec:
    source: SourceSpec
    execution: ExecutionSpec
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    mode: str = "local"
    order_policy: str = LEGACY_ORDER_POLICY
    schema_version: int = TASK_SPEC_SCHEMA_VERSION
    settings: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.schema_version != TASK_SPEC_SCHEMA_VERSION:
            raise ValueError(f"unsupported TaskSpec schema: {self.schema_version}")
        if self.mode not in _ALLOWED_MODES:
            raise ValueError(f"unsupported task mode: {self.mode}")
        if self.order_policy not in _ALLOWED_ORDER_POLICIES:
            raise ValueError(f"unsupported order policy: {self.order_policy}")
        if not self.run_id:
            raise ValueError("run_id is required")
        # Secrets must remain references resolved by the controller/worker.
        normalized_settings = dict(self.settings)
        forbidden = {"proxy_api", "node_token", "password", "secret"}
        overlap = forbidden.intersection(
            str(key).lower() for key in normalized_settings)
        if overlap:
            raise ValueError(f"TaskSpec settings cannot contain secrets: {sorted(overlap)}")
        object.__setattr__(self, "settings",
                           MappingProxyType(normalized_settings))

    @classmethod
    def from_legacy_local(
        cls, path: str, *, processes: int, per_process_threads: int,
        limit: int = 0, offset: int = 0, timeout: float = 20.0,
        retry: int = 2, run_id: str | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> "TaskSpec":
        return cls(
            source=SourceSpec(path=str(path)),
            execution=ExecutionSpec(
                processes=int(processes),
                per_process_threads=int(per_process_threads),
                limit=int(limit), offset=int(offset), timeout=float(timeout),
                retry=int(retry),
            ),
            run_id=run_id or uuid.uuid4().hex,
            mode="local",
            order_policy=LEGACY_ORDER_POLICY,
            settings=dict(settings or {}),
        )

    @classmethod
    def from_stream_local(
        cls, path: str, *, processes: int, total_concurrency: int,
        limit: int = 0, offset: int = 0, timeout: float = 20.0,
        retry: int = 2, run_id: str | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> "TaskSpec":
        processes = int(processes)
        total_concurrency = int(total_concurrency)
        if processes < 1:
            raise ValueError("processes must be >= 1")
        if total_concurrency < 1:
            raise ValueError("total_concurrency must be >= 1")
        nominal = max(1, (total_concurrency + processes - 1) // processes)
        return cls(
            source=SourceSpec(path=str(path)),
            execution=ExecutionSpec(
                processes=processes, per_process_threads=nominal,
                total_concurrency=total_concurrency,
                limit=int(limit), offset=int(offset), timeout=float(timeout),
                retry=int(retry),
            ),
            run_id=run_id or uuid.uuid4().hex,
            mode="local", order_policy=STREAM_ORDER_POLICY,
            settings=dict(settings or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "mode": self.mode,
            "order_policy": self.order_policy,
            "source": asdict(self.source),
            "execution": asdict(self.execution),
            "settings": dict(self.settings),
        }
