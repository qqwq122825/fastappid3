"""Offline-only synthetic fixtures for the staged large-file refactor."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit


_REQUIRED_POSITIVE_INTS = (
    "memory_budget_bytes",
    "outbox_budget_bytes",
    "stop_deadline_seconds",
    "ui_p95_limit_ms",
    "rate_limit_requests_per_second",
    "max_record_bytes",
    "ready_queue_max_records",
    "pipeline_max_records",
    "pipeline_max_bytes",
)


@dataclass(frozen=True)
class SyntheticBudget:
    raw: dict

    @classmethod
    def load(cls, path: str | Path) -> "SyntheticBudget":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data.get("schema_version") != 1:
            raise ValueError("unsupported synthetic budget schema")
        if data.get("synthetic_only") is not True:
            raise ValueError("synthetic_only must be true")
        hosts = data.get("allowed_test_hosts")
        if not isinstance(hosts, list) or not hosts:
            raise ValueError("allowed_test_hosts must be a non-empty list")
        for key in _REQUIRED_POSITIVE_INTS:
            value = data.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{key} must be a positive integer")
        if data["ready_queue_max_records"] > data["pipeline_max_records"]:
            raise ValueError("ready queue cannot exceed whole-pipeline record budget")
        return cls(data)

    def assert_loopback_url(self, url: str) -> None:
        host = urlsplit(url).hostname
        if not host or host not in self.raw["allowed_test_hosts"]:
            raise ValueError("synthetic executor may only connect to approved loopback hosts")
        if host not in {"localhost"}:
            try:
                if not ipaddress.ip_address(host).is_loopback:
                    raise ValueError("synthetic executor target is not loopback")
            except ValueError as exc:
                if "not loopback" in str(exc):
                    raise
                raise ValueError("synthetic executor host is invalid") from exc


def write_synthetic_accounts(path: str | Path, count: int) -> str:
    """Write deterministic UTF-8 account-like records without real credentials."""
    if count < 0:
        raise ValueError("count must be non-negative")
    target = Path(path)
    digest = hashlib.sha256()
    with target.open("wb") as handle:
        for row_id in range(count):
            line = f"synthetic-{row_id:012d}@example.invalid----pw-{row_id:012d}\n".encode()
            handle.write(line)
            digest.update(line)
    return digest.hexdigest()


class OfflineExecutor:
    """Deterministic executor used by architecture tests; performs no I/O."""

    def execute(self, row_id: int, account: str, password: str) -> dict:
        payload = f"{row_id}\0{account}\0{password}".encode()
        bucket = hashlib.blake2s(payload, digest_size=1).digest()[0] % 4
        status = ("ok", "wrong_password", "locked", "retryable")[bucket]
        return {"row_id": row_id, "status": status, "attempts": 1}
