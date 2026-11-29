"""Bounded ownership credits for the byte pipeline (not a node RSS promise).

Retirement credits survive queue dequeue, retries and out-of-order commits.
Drain queues have separate budgets so a full retirement window cannot prevent
already admitted work from completing. No credit wait holds a writer lock.
"""
from __future__ import annotations

from collections import deque
import queue
import threading
import time


class CreditCancelled(RuntimeError):
    pass


class RetirementWindow:
    """One sequential reader, one committer; release only a durable prefix.

    Admission charges include input objects and metadata, not source span. A
    multi-gigabyte drained oversized line therefore consumes one bounded slot.
    The caller must reserve result/scratch budgets separately before dispatch.
    """

    def __init__(self, start, *, max_records=20000, max_bytes=16 * 1024 * 1024):
        if max_records < 1 or max_bytes < 1:
            raise ValueError('retirement budgets must be positive')
        self.max_records, self.max_bytes = int(max_records), int(max_bytes)
        self._safe = self._tail = int(start)
        self._rows = deque()
        self._bytes = 0
        self._closed = False
        self._cv = threading.Condition()
        self._peak_records = self._peak_bytes = 0

    def admit(self, start, end, charged_bytes, *, stop=None, timeout=None):
        start, end, size = int(start), int(end), int(charged_bytes)
        if end <= start or size <= 0 or size > self.max_bytes:
            raise ValueError('invalid line chain or single-line credit overflow')
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cv:
            if start != self._tail:
                raise ValueError('discovery must follow the physical line chain')
            while len(self._rows) >= self.max_records or self._bytes + size > self.max_bytes:
                self._check_cancel(stop)
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise queue.Full
                self._cv.wait(min(0.1, remaining) if remaining is not None else 0.1)
            self._check_cancel(stop)
            self._rows.append((start, end, size))
            self._tail = end
            self._bytes += size
            self._peak_records = max(self._peak_records, len(self._rows))
            self._peak_bytes = max(self._peak_bytes, self._bytes)

    def _check_cancel(self, stop):
        if self._closed or (stop is not None and stop.is_set()):
            raise CreditCancelled('retirement admission stopped')

    def retire(self, next_safe_offset):
        """Acknowledge the ledger's contiguous watermark, never max(result ID)."""
        offset = int(next_safe_offset)
        with self._cv:
            if offset < self._safe or offset > self._tail:
                raise ValueError('retirement watermark outside discovered chain')
            if offset != self._safe and not any(end == offset for _, end, _ in self._rows):
                raise ValueError('retirement watermark is not a physical boundary')
            while self._rows and self._rows[0][1] <= offset:
                self._bytes -= self._rows.popleft()[2]
            self._safe = offset
            self._cv.notify_all()

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    def snapshot(self):
        with self._cv:
            return dict(next_safe_offset=self._safe, discovered_end=self._tail,
                        records=len(self._rows), bytes=self._bytes,
                        max_records=self.max_records, max_bytes=self.max_bytes,
                        peak_records=self._peak_records, peak_bytes=self._peak_bytes)


class OwnedByteQueue:
    """Count/byte-bounded queue; dequeue transfers ownership, ack frees credit.

    Producers provide a conservative charge covering object/container memory,
    retained payload, copies and scratch. Received items remain charged until
    acknowledged. Separate instances are used for input and result drain.
    """

    def __init__(self, *, max_records, max_bytes):
        if max_records < 1 or max_bytes < 1:
            raise ValueError('queue budgets must be positive')
        self.max_records, self.max_bytes = int(max_records), int(max_bytes)
        self._cv = threading.Condition()
        self._queue = deque()
        self._owned = {}
        self._seq = 0
        self._bytes = 0
        self._closed = False
        self._peak_records = self._peak_bytes = 0

    def reserve(self, charged_bytes, *, stop=None, timeout=None):
        """Reserve result/scratch capacity BEFORE dispatch or result assembly."""
        size = int(charged_bytes)
        if not 0 < size <= self.max_bytes:
            raise ValueError('single object exceeds queue credit')
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cv:
            while len(self._owned) >= self.max_records or self._bytes + size > self.max_bytes:
                self._check_cancel(stop)
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise queue.Full
                self._cv.wait(min(0.1, remaining) if remaining is not None else 0.1)
            self._check_cancel(stop)
            self._seq += 1
            token = self._seq
            self._owned[token] = (size, 'reserved')
            self._bytes += size
            self._peak_records = max(self._peak_records, len(self._owned))
            self._peak_bytes = max(self._peak_bytes, self._bytes)
            return token

    def publish(self, token, item):
        # Publishing pre-admitted work never waits for new input credit. It is
        # also allowed during shutdown so the sole writer can drain results.
        with self._cv:
            size, state = self._owned[token]
            if state != 'reserved':
                raise RuntimeError('reservation already published')
            self._owned[token] = (size, 'queued')
            self._queue.append((token, item))
            self._cv.notify_all()

    def cancel_reservation(self, token):
        with self._cv:
            size, state = self._owned[token]
            if state != 'reserved':
                raise RuntimeError('only undispatched reservations may be cancelled')
            del self._owned[token]
            self._bytes -= size
            self._cv.notify_all()

    def put(self, item, charged_bytes, *, stop=None, timeout=None):
        token = self.reserve(charged_bytes, stop=stop, timeout=timeout)
        self.publish(token, item)
        return token

    def _check_cancel(self, stop):
        if self._closed or (stop is not None and stop.is_set()):
            raise CreditCancelled('queue stopped')

    def get(self, *, timeout=None, stop=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cv:
            while not self._queue:
                self._check_cancel(stop)
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise queue.Empty
                self._cv.wait(min(0.1, remaining) if remaining is not None else 0.1)
            token, item = self._queue.popleft()
            size, _ = self._owned[token]
            self._owned[token] = (size, 'received')
            return token, item

    def get_batch(self, *, max_records=1000, max_bytes=1024 * 1024,
                  max_wait=0.1, stop=None):
        """Flush a partial batch on count, bytes, time or cancellation.

        A record stays owned until ack, including while the writer holds a
        partially filled batch. This routine never waits for new input credit.
        Charges must cover encoded results and their encoding scratch too.
        """
        if max_records < 1 or max_bytes < 1 or max_wait < 0:
            raise ValueError('invalid batch limits')
        batch, charged = [], 0
        deadline = None
        with self._cv:
            while len(batch) < max_records:
                while not self._queue:
                    if batch and (self._closed or (stop is not None and stop.is_set())):
                        return batch
                    self._check_cancel(stop)
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        return batch
                    self._cv.wait(min(0.1, remaining) if remaining is not None else 0.1)
                token, item = self._queue[0]
                size, _ = self._owned[token]
                if charged + size > max_bytes:
                    if batch:
                        return batch
                    raise ValueError('single reserved object exceeds batch budget')
                self._queue.popleft()
                self._owned[token] = (size, 'received')
                batch.append((token, item))
                charged += size
                if deadline is None:
                    deadline = time.monotonic() + max_wait
                if charged == max_bytes or time.monotonic() >= deadline:
                    return batch
        return batch

    def ack(self, token):
        with self._cv:
            size, state = self._owned[token]
            if state != 'received':
                raise RuntimeError('cannot acknowledge an item still queued')
            del self._owned[token]
            self._bytes -= size
            self._cv.notify_all()

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    def snapshot(self):
        with self._cv:
            return dict(queued=len(self._queue), owned=len(self._owned),
                        reserved=sum(state == 'reserved' for _, state in self._owned.values()),
                        bytes=self._bytes, max_records=self.max_records,
                        max_bytes=self.max_bytes, peak_records=self._peak_records,
                        peak_bytes=self._peak_bytes)
