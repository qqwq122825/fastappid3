"""Single-owner immutable source preparation and sparse byte indexing."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Callable, Iterator

import portalocker

from .account_source import AccountRecord, AccountSource


INDEX_FORMAT_VERSION = 1
PARSER_VERSION = 1
NORMALIZATION_VERSION = 1
ORDER_POLICY = "source_order"


class PreparationError(RuntimeError):
    pass


class PreparationCancelled(PreparationError):
    """Cooperative handoff to the streaming reader, not a parsing failure."""


class SourceChangedError(PreparationError):
    pass


@dataclass(frozen=True)
class ParsedLine:
    start: int
    end: int
    payload: bytes | None
    oversized: bool = False


def _iter_binary_lines(handle, max_record_bytes: int, *,
                       start_offset: int = 0,
                       chunk_size: int = 1024 * 1024,
                       on_chunk: Callable[[bytes], None] | None = None,
                       progress: Callable[[int], None] | None = None,
                       total_size: int | None = None) -> Iterator[ParsedLine]:
    """Yield universal-newline records with physical byte offsets.

    CRLF is one delimiter; lone CR and LF are delimiters too. Oversized lines
    are drained without retaining their remaining bytes in memory.
    """
    handle.seek(start_offset)
    line_start = start_offset
    absolute = start_offset
    pending = b""
    oversized = False

    while True:
        chunk = handle.read(chunk_size)
        if not chunk:
            break
        if on_chunk:
            on_chunk(chunk)
        chunk_start = absolute
        absolute += len(chunk)
        if oversized:
            data = chunk
            data_start = chunk_start
        else:
            data = pending + chunk
            data_start = line_start
        pending = b""
        cursor = 0
        size = len(data)
        while cursor < size:
            lf = data.find(b"\n", cursor)
            cr = data.find(b"\r", cursor)
            if lf < 0:
                marker = cr
            elif cr < 0:
                marker = lf
            else:
                marker = min(lf, cr)
            if marker < 0:
                break
            # A CR at the physical end may be the first half of a CRLF split
            # across chunks. Keep it until the next read (or EOF).
            if data[marker] == 13 and marker + 1 == size:
                break
            delimiter_end = marker + 1
            if data[marker] == 13 and data[marker + 1] == 10:
                delimiter_end += 1
            end = data_start + delimiter_end
            payload = None if oversized else data[cursor:marker]
            if payload is not None and len(payload) > max_record_bytes:
                payload = None
                oversized = True
            yield ParsedLine(line_start, end, payload, oversized)
            line_start = end
            oversized = False
            cursor = delimiter_end
        tail = data[cursor:]
        if oversized or len(tail) > max_record_bytes:
            oversized = True
            pending = b""
        else:
            pending = tail
        if progress:
            progress(min(absolute, total_size or absolute))
    if pending.endswith(b"\r"):
        payload = pending[:-1]
        if len(payload) > max_record_bytes:
            payload = None
            oversized = True
        yield ParsedLine(line_start, absolute, payload, oversized)
        line_start = absolute
        pending = b""
        oversized = False
    if pending or oversized or line_start < absolute:
        yield ParsedLine(line_start, absolute,
                         None if oversized else pending, oversized)
    if progress:
        progress(total_size if total_size is not None else absolute)


def parse_account(payload: bytes, *, first_physical_line: bool = False):
    """Apply the version-1 legacy-compatible record rules."""
    text = payload.decode("utf-8", errors="replace")
    if first_physical_line:
        text = text.lstrip("\ufeff")
    text = text.strip()
    if not text:
        return None, "empty"
    if "----" not in text:
        return None, "format"
    account, _, password = text.partition("----")
    return (account.strip(), password.strip()), None


class _BoundedCounter:
    """Misra-Gries candidates: bounded memory, approximate top values."""

    def __init__(self, capacity: int = 128):
        self.capacity = max(8, int(capacity))
        self.counts: dict[str | int, int] = {}

    def add(self, key) -> None:
        if key in self.counts:
            self.counts[key] += 1
        elif len(self.counts) < self.capacity:
            self.counts[key] = 1
        else:
            dead = []
            for current in self.counts:
                self.counts[current] -= 1
                if self.counts[current] <= 0:
                    dead.append(current)
            for current in dead:
                del self.counts[current]

    def top(self, count: int) -> list[list[object]]:
        return [[key, value] for key, value in
                Counter(self.counts).most_common(count)]


@dataclass(frozen=True)
class PreparedSource:
    source_path: str
    index_path: str
    metadata: dict

    @property
    def total(self) -> int:
        return int(self.metadata["total_valid"])


class PreparationService:
    """Prepare one immutable source generation with a cross-process lock."""

    def __init__(self, index_dir: str | Path, *, checkpoint_every: int = 10_000,
                 checkpoint_bytes: int = 4 * 1024 * 1024,
                 max_record_bytes: int = 64 * 1024,
                 lock_timeout: float = 300.0):
        self.index_dir = Path(index_dir)
        self.checkpoint_every = max(1, int(checkpoint_every))
        self.checkpoint_bytes = max(1, int(checkpoint_bytes))
        self.max_record_bytes = max(128, int(max_record_bytes))
        self.lock_timeout = max(1.0, float(lock_timeout))
        self.scan_count = 0
        self._scan_lock = threading.Lock()

    def _path_key(self, source: Path) -> str:
        return hashlib.sha256(str(source).encode()).hexdigest()[:32]

    def _locator_path(self, source: Path) -> Path:
        return self.index_dir / f"{self._path_key(source)}.current.json"

    def _lock_path(self, source: Path) -> Path:
        return self.index_dir / ".locks" / f"{self._path_key(source)}.lock"

    def _progress_path(self, source: Path) -> Path:
        return self.index_dir / ".progress" / f"{self._path_key(source)}.json"

    @staticmethod
    def _identity(stat) -> dict[str, int]:
        return {
            "size": int(stat.st_size),
            "mtime_ns": int(stat.st_mtime_ns),
            "ctime_ns": int(stat.st_ctime_ns),
            "device": int(stat.st_dev),
            "inode": int(stat.st_ino),
        }

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        # POSIX can fsync a directory descriptor to make the preceding rename
        # durable. Windows rejects opening directories through os.open with
        # PermissionError; os.replace has already published the file there.
        if os.name == "nt":
            return
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _atomic_json(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        self._fsync_directory(path.parent)

    def _reuse(self, source: Path, identity: dict) -> PreparedSource | None:
        locator = self._locator_path(source)
        try:
            current = json.loads(locator.read_text(encoding="utf-8"))
            if current.get("source_identity") != identity:
                return None
            index_path = self.index_dir / current["index_name"]
            metadata = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if (metadata.get("index_format_version") != INDEX_FORMAT_VERSION
                or metadata.get("source_identity") != identity
                or metadata.get("source_path") != str(source)):
            return None
        return PreparedSource(str(source), str(index_path), metadata)

    def _import_companion(self, source: Path, identity: dict) -> PreparedSource | None:
        """Publish the trusted sparse index emitted by our large-file generator."""
        companion = Path(str(source) + ".idcheck-index.json")
        try:
            metadata = json.loads(companion.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        if (metadata.get("companion_format") != "idcheck-generated-index-v1"
                or metadata.get("index_format_version") != INDEX_FORMAT_VERSION
                or metadata.get("source_path") != str(source)
                or metadata.get("source_identity") != identity
                or int(metadata.get("source_size") or -1) != int(identity["size"])):
            return None
        checkpoints = metadata.get("checkpoints")
        if (not isinstance(checkpoints, list) or not checkpoints
                or checkpoints[0] != [0, 0]
                or int(metadata.get("total_valid") or 0) < 1):
            return None
        index_name = (f"{str(metadata.get('source_sha256') or '')[:32]}"
                      f"-v{INDEX_FORMAT_VERSION}.fidx")
        if len(index_name) < 40:
            return None
        index_path = self.index_dir / index_name
        self._atomic_json(index_path, metadata)
        self._atomic_json(self._locator_path(source), {
            "source_path": str(source), "source_identity": identity,
            "source_sha256": metadata["source_sha256"],
            "index_name": index_name,
            "index_format_version": INDEX_FORMAT_VERSION,
        })
        return PreparedSource(str(source), str(index_path), metadata)

    def lookup(self, path: str | Path) -> PreparedSource | None:
        """Return an already published generation without starting a scan."""
        source = Path(path).expanduser().resolve()
        try:
            identity = self._identity(source.stat())
        except OSError:
            return None
        return self._reuse(source, identity)

    def progress(self, path: str | Path) -> dict | None:
        """Read the last durable preparation state for a source path."""
        source = Path(path).expanduser().resolve()
        try:
            value = json.loads(
                self._progress_path(source).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None

    @classmethod
    def load_index(cls, index_path: str | Path, source_path: str | Path
                   ) -> PreparedSource:
        """Open a published index and verify it still names the same source."""
        source = Path(source_path).expanduser().resolve()
        index = Path(index_path).expanduser().resolve()
        try:
            metadata = json.loads(index.read_text(encoding="utf-8"))
            identity = cls._identity(source.stat())
        except (OSError, ValueError, TypeError) as exc:
            raise PreparationError(f"cannot load prepared source: {exc}") from exc
        if metadata.get("index_format_version") != INDEX_FORMAT_VERSION:
            raise PreparationError("unsupported source index version")
        if metadata.get("source_path") != str(source):
            raise PreparationError("source index belongs to another file")
        if metadata.get("source_identity") != identity:
            raise SourceChangedError("prepared source identity no longer matches the file")
        return PreparedSource(str(source), str(index), metadata)

    def prepare(self, path: str | Path, *,
                progress: Callable[[int, int], None] | None = None) -> PreparedSource:
        source = Path(path).expanduser().resolve()
        before = source.stat()
        identity = self._identity(before)
        self.index_dir.mkdir(parents=True, exist_ok=True)
        self._lock_path(source).parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self._lock_path(source)), mode="a+",
                              timeout=self.lock_timeout):
            before = source.stat()
            identity = self._identity(before)
            reused = self._reuse(source, identity)
            if reused is not None:
                self._atomic_json(self._progress_path(source), {
                    "state": "ready", "source_path": str(source),
                    "bytes_done": int(identity["size"]),
                    "bytes_total": int(identity["size"]),
                    "index_path": reused.index_path,
                    "updated_at": time.time(),
                })
                return reused
            imported = self._import_companion(source, identity)
            if imported is not None:
                self._atomic_json(self._progress_path(source), {
                    "state": "ready", "source_path": str(source),
                    "bytes_done": int(identity["size"]),
                    "bytes_total": int(identity["size"]),
                    "index_path": imported.index_path,
                    "imported_companion": True, "updated_at": time.time(),
                })
                return imported
            with self._scan_lock:
                self.scan_count += 1
            self._atomic_json(self._progress_path(source), {
                "state": "preparing", "source_path": str(source),
                "bytes_done": 0, "bytes_total": int(before.st_size),
                "physical_lines": 0, "valid_total": 0,
                "format_errors": 0, "empty_lines": 0,
                "updated_at": time.time(),
            })
            try:
                prepared = self._scan_and_publish(source, before, progress)
            except Exception as exc:
                last = self.progress(source) or {}
                last.update(state="cancelled" if isinstance(exc, PreparationCancelled) else "failed",
                            source_path=str(source), bytes_total=int(before.st_size),
                            error_type=type(exc).__name__, updated_at=time.time())
                self._atomic_json(self._progress_path(source), last)
                raise
            self._atomic_json(self._progress_path(source), {
                "state": "ready", "source_path": str(source),
                "bytes_done": int(before.st_size),
                "bytes_total": int(before.st_size),
                "index_path": prepared.index_path,
                "updated_at": time.time(),
            })
            return prepared

    def _scan_and_publish(self, source: Path, before,
                          progress: Callable[[int, int], None] | None) -> PreparedSource:
        size = int(before.st_size)
        digest = hashlib.sha256()
        checkpoints: list[list[int]] = [[0, 0]]
        valid = physical = format_errors = empty = oversized = 0
        password_equals = 0
        domains = _BoundedCounter()
        lengths = _BoundedCounter()
        last_checkpoint_offset = 0
        last_progress_bytes = 0
        last_progress_at = 0.0

        def report(position: int) -> None:
            nonlocal last_progress_bytes, last_progress_at
            now = time.monotonic()
            if (position >= size or position - last_progress_bytes >= 64 * 1024 * 1024
                    or now - last_progress_at >= 1.0):
                self._atomic_json(self._progress_path(source), {
                    "state": "preparing", "source_path": str(source),
                    "bytes_done": position, "bytes_total": size,
                    "physical_lines": physical, "valid_total": valid,
                    "format_errors": format_errors, "empty_lines": empty,
                    "updated_at": time.time(),
                })
                last_progress_bytes = position
                last_progress_at = now
            if progress:
                try:
                    progress(position, size)
                except PreparationCancelled:
                    # Preserve the current counters even inside a throttled interval.
                    self._atomic_json(self._progress_path(source), {
                        "state": "preparing", "source_path": str(source),
                        "bytes_done": position, "bytes_total": size,
                        "physical_lines": physical, "valid_total": valid,
                        "format_errors": format_errors, "empty_lines": empty,
                        "updated_at": time.time(),
                    })
                    raise

        with source.open("rb") as handle:
            for line in _iter_binary_lines(
                    handle, self.max_record_bytes, start_offset=0,
                    on_chunk=digest.update, progress=report, total_size=size):
                physical += 1
                if line.oversized:
                    oversized += 1
                    format_errors += 1
                    continue
                parsed, error = parse_account(
                    line.payload or b"", first_physical_line=(physical == 1))
                if error == "empty":
                    empty += 1
                    continue
                if error:
                    format_errors += 1
                    continue
                if (valid and (valid % self.checkpoint_every == 0
                               or line.start - last_checkpoint_offset
                               >= self.checkpoint_bytes)):
                    checkpoints.append([valid, line.start])
                    last_checkpoint_offset = line.start
                account, password = parsed
                local, _, domain = account.partition("@")
                domains.add(domain.lower() or "<no-at>")
                lengths.add(len(password))
                if password and password.lower() == local.lower():
                    password_equals += 1
                valid += 1

        after = source.stat()
        if self._identity(after) != self._identity(before):
            raise SourceChangedError("source changed while index was being built")
        source_hash = digest.hexdigest()
        index_name = f"{source_hash[:32]}-v{INDEX_FORMAT_VERSION}.fidx"
        index_path = self.index_dir / index_name
        metadata = {
            "index_format_version": INDEX_FORMAT_VERSION,
            "parser_version": PARSER_VERSION,
            "normalization_version": NORMALIZATION_VERSION,
            "order_policy": ORDER_POLICY,
            "source_path": str(source),
            "source_sha256": source_hash,
            "source_identity": self._identity(after),
            "source_size": size,
            "total_valid": valid,
            "physical_lines": physical,
            "format_errors": format_errors,
            "empty_lines": empty,
            "oversized_lines": oversized,
            "max_record_bytes": self.max_record_bytes,
            "checkpoint_every": self.checkpoint_every,
            "checkpoint_bytes": self.checkpoint_bytes,
            "checkpoints": checkpoints,
            "stats_approximate": True,
            "top_domains": domains.top(6),
            "password_lengths": lengths.top(5),
            "password_equals_account": password_equals,
            "prepared_at": time.time(),
        }
        self._atomic_json(index_path, metadata)
        self._atomic_json(self._locator_path(source), {
            "source_path": str(source),
            "source_identity": metadata["source_identity"],
            "source_sha256": source_hash,
            "index_name": index_name,
            "index_format_version": INDEX_FORMAT_VERSION,
        })
        return PreparedSource(str(source), str(index_path), metadata)


class IndexedLocalFileSource(AccountSource):
    """Read a stable valid-record range from a PreparedSource."""

    def __init__(self, prepared: PreparedSource):
        self.prepared = prepared
        self.path = Path(prepared.source_path)
        self.metadata = prepared.metadata
        self.checkpoints = [tuple(item) for item in self.metadata["checkpoints"]]
        self._checkpoint_rows = [item[0] for item in self.checkpoints]
        self.max_record_bytes = int(self.metadata["max_record_bytes"])
        self.last_read_bytes = 0
        self.last_seek_offset = 0
        self.last_end_offset = 0
        self._assert_unchanged()

    def _assert_unchanged(self) -> None:
        stat = self.path.stat()
        current = PreparationService._identity(stat)
        if current != self.metadata.get("source_identity"):
            raise SourceChangedError("prepared source identity no longer matches the file")

    @property
    def total(self) -> int:
        return int(self.metadata["total_valid"])

    def iter_range(self, start: int, count: int) -> Iterator[AccountRecord]:
        self._assert_unchanged()
        start = max(0, int(start))
        count = max(0, int(count))
        if count == 0 or start >= self.total:
            return
        stop = min(self.total, start + count)
        checkpoint_index = max(0, bisect_right(self._checkpoint_rows, start) - 1)
        row_id, offset = self.checkpoints[checkpoint_index]
        self.last_seek_offset = int(offset)
        self.last_read_bytes = 0
        self.last_end_offset = int(offset)
        physical_first = offset == 0
        read_bytes = 0
        def account_chunk(chunk: bytes) -> None:
            nonlocal read_bytes
            read_bytes += len(chunk)
            self.last_read_bytes = read_bytes
        try:
            with self.path.open("rb") as handle:
                for line in _iter_binary_lines(
                        handle, self.max_record_bytes, start_offset=offset,
                        on_chunk=account_chunk):
                    self.last_end_offset = int(line.end)
                    if line.oversized:
                        physical_first = False
                        continue
                    parsed, error = parse_account(
                        line.payload or b"", first_physical_line=physical_first)
                    physical_first = False
                    if error:
                        continue
                    if row_id >= stop:
                        break
                    if row_id >= start:
                        yield AccountRecord(row_id, parsed[0], parsed[1])
                    row_id += 1
        finally:
            self.last_read_bytes = read_bytes
        if row_id < stop:
            raise SourceChangedError(
                f"prepared source ended at row {row_id}, expected {stop}")
