"""Account source contracts. Task 1 intentionally keeps the legacy list adapter."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Iterator, Sequence


@dataclass(frozen=True)
class AccountRecord:
    row_id: int
    account: str
    password: str


class AccountSource(ABC):
    @property
    @abstractmethod
    def total(self) -> int:
        raise NotImplementedError

    @abstractmethod
    def iter_range(self, start: int, count: int) -> Iterator[AccountRecord]:
        raise NotImplementedError


class LegacyListAccountSource(AccountSource):
    """Compatibility adapter; Task 2 replaces this with indexed streaming."""

    def __init__(self, path: str,
                 loader: Callable[..., Sequence[tuple[str, str]]], *,
                 shuffle: bool = True):
        self.path = str(path)
        self.loader = loader
        self.shuffle = bool(shuffle)
        self._rows: Sequence[tuple[str, str]] | None = None

    def _load(self) -> Sequence[tuple[str, str]]:
        if self._rows is None:
            self._rows = self.loader(self.path, 0, shuffle=self.shuffle)
        return self._rows

    @property
    def total(self) -> int:
        return len(self._load())

    def iter_range(self, start: int, count: int) -> Iterator[AccountRecord]:
        start = max(0, int(start))
        count = max(0, int(count))
        rows = self._load()
        stop = min(len(rows), start + count)
        for row_id in range(start, stop):
            account, password = rows[row_id]
            yield AccountRecord(row_id, account, password)
