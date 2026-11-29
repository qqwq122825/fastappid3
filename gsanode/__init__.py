"""Execution contracts shared by the local controller and future NodeAgent."""

from .account_source import AccountRecord, AccountSource, LegacyListAccountSource
from .result_sink import CallbackResultSink, ResultSink
from .runner import LegacyRunPlan, ProcessRange, TaskRunner
from .task_spec import ExecutionSpec, SourceSpec, TaskSpec

__all__ = [
    "AccountRecord", "AccountSource", "CallbackResultSink", "ExecutionSpec",
    "LegacyListAccountSource", "LegacyRunPlan", "ProcessRange", "ResultSink",
    "SourceSpec", "TaskRunner", "TaskSpec",
]
