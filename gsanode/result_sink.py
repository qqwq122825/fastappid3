"""Result sink contract shared by local and managed execution."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable, Mapping


class ResultSink(ABC):
    @abstractmethod
    def emit(self, result: Mapping[str, Any]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        return None


class CallbackResultSink(ResultSink):
    """Thin compatibility adapter around the existing result callback."""

    def __init__(self, callback: Callable[[Mapping[str, Any]], None]):
        self.callback = callback

    def emit(self, result: Mapping[str, Any]) -> None:
        self.callback(result)
