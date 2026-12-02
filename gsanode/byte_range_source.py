"""Bounded, byte-addressed account input for large local UTF-8 files.

This module implements the T1 contract from BYTE_SHARDED_STREAMING_REVIEW.md.
It deliberately has no dependency on the network executor or its ledger: a
byte-offset source identity must not be mixed with the legacy dense row IDs.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
from typing import BinaryIO, Iterator


UTF8_BOM = b"\xef\xbb\xbf"
UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
UTF32_BOMS = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
BOUNDARY_RULE_VERSION = 1
PARSER_VERSION = 1


class UnsupportedSourceEncoding(ValueError):
    """The byte sharding contract only accepts UTF-8/UTF-8 BOM."""


class SourceChangedError(RuntimeError):
    """The source no longer matches the identity used to create the plan."""


class LineKind(str, Enum):
    VALID = "valid"
    EMPTY = "empty"
    INVALID = "invalid"
    OVERSIZED = "oversized"


@dataclass(frozen=True)
class SourceIdentity:
    path: str
    size: int
    mtime_ns: int
    device: int
    inode: int

    @classmethod
    def capture(cls, path: str | os.PathLike[str]) -> "SourceIdentity":
        real = str(Path(path).resolve())
        stat = os.stat(real)
        return cls(real, int(stat.st_size), int(stat.st_mtime_ns),
                   int(getattr(stat, "st_dev", 0)),
                   int(getattr(stat, "st_ino", 0)))

    @property
    def generation_id(self) -> str:
        value = (f"{self.path}\0{self.size}\0{self.mtime_ns}\0"
                 f"{self.device}\0{self.inode}").encode("utf-8")
        return hashlib.sha256(value).hexdigest()

    def verify(self) -> None:
        current = self.capture(self.path)
        if current != self:
            raise SourceChangedError("source identity changed after planning")


@dataclass(frozen=True)
class ByteShard:
    shard_id: int
    range_start: int
    range_end: int
    threads: int


@dataclass(frozen=True)
class ByteShardPlan:
    source: SourceIdentity
    total_concurrency: int
    shards: tuple[ByteShard, ...]
    boundary_rule_version: int = BOUNDARY_RULE_VERSION
    parser_version: int = PARSER_VERSION

    @property
    def fixed_plan_id(self) -> str:
        body = [self.source.generation_id, str(self.total_concurrency),
                str(self.boundary_rule_version), str(self.parser_version)]
        body.extend(f"{s.shard_id}:{s.range_start}:{s.range_end}:{s.threads}"
                    for s in self.shards)
        return hashlib.sha256("|".join(body).encode("ascii")).hexdigest()

    def to_manifest(self) -> dict:
        return {
            "schema": 1,
            "route": "full",
            "source": {
                "path": self.source.path, "size": self.source.size,
                "mtime_ns": self.source.mtime_ns, "device": self.source.device,
                "inode": self.source.inode,
                "generation_id": self.source.generation_id,
            },
            "total_concurrency": self.total_concurrency,
            "boundary_rule_version": self.boundary_rule_version,
            "parser_version": self.parser_version,
            "fixed_plan_id": self.fixed_plan_id,
            "shards": [{
                "shard_id": shard.shard_id,
                "range_start": shard.range_start,
                "range_end": shard.range_end,
                "threads": shard.threads,
            } for shard in self.shards],
        }

    def save(self, path: str | os.PathLike[str]) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(self.to_manifest(), handle, ensure_ascii=False,
                      separators=(",", ":"), sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "ByteShardPlan":
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        source_data = payload["source"]
        source = SourceIdentity(
            str(source_data["path"]), int(source_data["size"]),
            int(source_data["mtime_ns"]), int(source_data.get("device", 0)),
            int(source_data.get("inode", 0)))
        shards = tuple(ByteShard(
            int(item["shard_id"]), int(item["range_start"]),
            int(item["range_end"]), int(item["threads"]))
            for item in payload["shards"])
        plan = cls(source, int(payload["total_concurrency"]), shards,
                   int(payload["boundary_rule_version"]),
                   int(payload["parser_version"]))
        if payload.get("fixed_plan_id") != plan.fixed_plan_id:
            raise ValueError("fixed shard plan checksum mismatch")
        if source_data.get("generation_id") != source.generation_id:
            raise ValueError("source generation checksum mismatch")
        return plan


def line_start_offset(path: str | os.PathLike[str], line_number: int,
                      *, chunk_bytes: int = 4 * 1024 * 1024) -> int:
    """Return the byte offset of a 1-based physical line without scanning EOF."""
    target = max(1, int(line_number)) - 1
    if target == 0:
        return 0
    separators = 0
    position = 0
    carry = b""
    with open(path, "rb") as handle:
        _detect_encoding(handle)
        while True:
            chunk = handle.read(max(1024, int(chunk_bytes)))
            eof = not chunk
            data = carry + chunk
            base = position - len(carry)
            index = 0
            limit = len(data)
            while index < limit:
                value = data[index]
                if value == 13:
                    if index + 1 >= limit and not eof:
                        break
                    end = index + (2 if index + 1 < limit and data[index + 1] == 10 else 1)
                    separators += 1
                    if separators == target:
                        return base + end
                    index = end
                    continue
                if value == 10:
                    separators += 1
                    if separators == target:
                        return base + index + 1
                index += 1
            if eof:
                return os.path.getsize(path)
            carry = data[index:] if index < limit else b""
            position += len(chunk)


def plan_byte_shards(path: str | os.PathLike[str], *, processes: int,
                     total_concurrency: int, range_start: int = 0) -> ByteShardPlan:
    """Create exact half-open byte ranges and an exact thread allocation."""
    source = SourceIdentity.capture(path)
    requested = int(processes)
    concurrency = int(total_concurrency)
    if requested < 1 or concurrency < 1:
        raise ValueError("processes and total_concurrency must be >= 1")
    start = max(0, min(source.size, int(range_start)))
    available = source.size - start
    if available == 0:
        count = 0
    else:
        count = min(requested, concurrency, available)
    q, r = divmod(concurrency, count) if count else (0, 0)
    shards = tuple(ByteShard(
        shard_id=i,
        range_start=start + available * i // count,
        range_end=start + available * (i + 1) // count,
        threads=q + (1 if i < r else 0),
    ) for i in range(count))
    return ByteShardPlan(source, concurrency, shards)


@dataclass(frozen=True)
class PhysicalLine:
    line_start_offset: int
    next_line_start: int
    kind: LineKind
    account: str = ""
    password: str = ""
    content_bytes: int = 0
    preview: str = ""
    detail: str = ""

    @property
    def stable_offset_id(self) -> int:
        return self.line_start_offset


def _detect_encoding(handle: BinaryIO) -> bool:
    handle.seek(0)
    prefix = handle.read(4)
    handle.seek(0)
    if any(prefix.startswith(bom) for bom in UTF32_BOMS):
        raise UnsupportedSourceEncoding("UTF-32 is not supported")
    if any(prefix.startswith(bom) for bom in UTF16_BOMS):
        raise UnsupportedSourceEncoding("UTF-16 is not supported")
    return prefix.startswith(UTF8_BOM)


def align_line_start(handle: BinaryIO, start: int, file_size: int,
                     *, scan_buffer_bytes: int = 64 * 1024) -> int:
    """Align a theoretical shard start without dropping an exact line start."""
    start = max(0, int(start))
    if start >= file_size:
        return file_size
    if start == 0:
        return 0
    handle.seek(start - 1)
    pair = handle.read(2)
    previous = pair[:1]
    current = pair[1:2]
    if previous == b"\n":
        return start
    if previous == b"\r":
        return start + 1 if current == b"\n" else start

    handle.seek(start)
    position = start
    while position < file_size:
        chunk = handle.read(min(scan_buffer_bytes, file_size - position))
        if not chunk:
            return file_size
        cr = chunk.find(b"\r")
        lf = chunk.find(b"\n")
        candidates = [value for value in (cr, lf) if value >= 0]
        if not candidates:
            position += len(chunk)
            continue
        index = min(candidates)
        absolute = position + index
        if chunk[index:index + 1] == b"\r":
            if index + 1 < len(chunk):
                return absolute + (2 if chunk[index + 1:index + 2] == b"\n" else 1)
            handle.seek(absolute + 1)
            return absolute + (2 if handle.read(1) == b"\n" else 1)
        return absolute + 1
    return file_size


class ByteRangeAccountSource:
    """Stream all physical lines whose starting offsets belong to one shard."""

    def __init__(self, path: str | os.PathLike[str], range_start: int,
                 range_end: int, *, max_line_bytes: int = 64 * 1024,
                 scan_buffer_bytes: int = 64 * 1024,
                 preview_bytes: int = 256,
                 expected_identity: SourceIdentity | None = None):
        self.path = str(Path(path).resolve())
        self.range_start = max(0, int(range_start))
        self.range_end = max(self.range_start, int(range_end))
        self.max_line_bytes = max(1, int(max_line_bytes))
        self.scan_buffer_bytes = max(1024, int(scan_buffer_bytes))
        self.preview_bytes = max(0, int(preview_bytes))
        self.identity = expected_identity or SourceIdentity.capture(self.path)
        if self.identity.path != self.path:
            raise SourceChangedError("planned path differs from opened path")
        self.aligned_start = self.range_start
        self.actual_io_bytes = 0
        self.reader_exhausted = False
        self.stop_reason: str | None = None

    def _make_line(self, start: int, next_start: int, content: bytes,
                   content_length: int, oversized: bool) -> PhysicalLine:
        preview_raw = content[:self.preview_bytes]
        preview = preview_raw.decode("utf-8", errors="replace")
        if oversized:
            return PhysicalLine(start, next_start, LineKind.OVERSIZED,
                                content_bytes=content_length, preview=preview,
                                detail="line exceeds max_line_bytes")
        try:
            text = content.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            return PhysicalLine(start, next_start, LineKind.INVALID,
                                content_bytes=content_length, preview=preview,
                                detail=f"invalid UTF-8 at byte {exc.start}")
        stripped = text.strip()
        if not stripped:
            return PhysicalLine(start, next_start, LineKind.EMPTY,
                                content_bytes=content_length)
        account, separator, password = stripped.partition("----")
        account, password = account.strip(), password.strip()
        if not separator or not account:
            return PhysicalLine(start, next_start, LineKind.INVALID,
                                content_bytes=content_length, preview=preview,
                                detail="expected account----password")
        return PhysicalLine(start, next_start, LineKind.VALID,
                            account=account, password=password,
                            content_bytes=content_length)

    def iter_lines(self) -> Iterator[PhysicalLine]:
        self.identity.verify()
        file_size = self.identity.size
        with open(self.path, "rb", buffering=self.scan_buffer_bytes) as handle:
            has_bom = _detect_encoding(handle)
            aligned = align_line_start(handle, self.range_start, file_size,
                                       scan_buffer_bytes=self.scan_buffer_bytes)
            self.aligned_start = aligned
            if aligned >= min(self.range_end, file_size):
                self.reader_exhausted = True
                self.stop_reason = "range_end" if aligned < file_size else "file_eof"
                return
            line_start = aligned
            cursor = aligned
            if line_start == 0 and has_bom:
                cursor = len(UTF8_BOM)
            handle.seek(cursor)
            kept = bytearray()
            content_length = 0
            oversized = False

            def feed(piece: bytes) -> None:
                nonlocal content_length, oversized
                content_length += len(piece)
                if not oversized:
                    room = self.max_line_bytes + 1 - len(kept)
                    if room > 0:
                        kept.extend(piece[:room])
                    oversized = content_length > self.max_line_bytes

            while cursor < file_size:
                chunk = handle.read(min(self.scan_buffer_bytes, file_size - cursor))
                if not chunk:
                    break
                self.actual_io_bytes += len(chunk)
                index = 0
                while index < len(chunk):
                    cr = chunk.find(b"\r", index)
                    lf = chunk.find(b"\n", index)
                    candidates = [value for value in (cr, lf) if value >= 0]
                    if not candidates:
                        feed(chunk[index:])
                        cursor += len(chunk) - index
                        index = len(chunk)
                        continue
                    stop = min(candidates)
                    feed(chunk[index:stop])
                    cursor += stop - index
                    delimiter = 1
                    if chunk[stop:stop + 1] == b"\r":
                        if stop + 1 < len(chunk):
                            if chunk[stop + 1:stop + 2] == b"\n":
                                delimiter = 2
                        else:
                            handle.seek(cursor + 1)
                            following = handle.read(1)
                            if following == b"\n":
                                delimiter = 2
                                self.actual_io_bytes += 1
                            handle.seek(cursor + delimiter)
                    next_start = cursor + delimiter
                    yield self._make_line(line_start, next_start, bytes(kept),
                                          content_length, oversized)
                    line_start = next_start
                    cursor = next_start
                    kept.clear(); content_length = 0; oversized = False
                    index = stop + delimiter
                    if line_start >= self.range_end:
                        self.reader_exhausted = True
                        self.stop_reason = "range_end"
                        return
            if cursor > line_start:
                yield self._make_line(line_start, cursor, bytes(kept),
                                      content_length, oversized)
            self.reader_exhausted = True
            self.stop_reason = "file_eof"

    def iter_accounts(self) -> Iterator[PhysicalLine]:
        for line in self.iter_lines():
            if line.kind is LineKind.VALID:
                yield line
