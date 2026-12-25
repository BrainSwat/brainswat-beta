"""Executor Adapter implementations for built-in and custom backends."""

from ma_worker.adapters.acp_adapter import AcpAdapter
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.base import (
    ExecutionEvent,
    ExecutionHandle,
    ExecutionInvocation,
    ExecutorAdapter,
    ExecutorOutputSummary,
    WorkerCapabilityProfile,
)
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
from ma_worker.adapters.dsh_adapter import DshAdapter
from ma_worker.adapters.mock_adapter import MockAdapter

__all__ = [
    "AcpAdapter",
    "AgyCliOrSdkAdapter",
    "ClaudeCodeCliAdapter",
    "CodexCliAdapter",
    "CustomCliAdapter",
    "DshAdapter",
    "ExecutionEvent",
    "ExecutionHandle",
    "ExecutionInvocation",
    "ExecutorAdapter",
    "ExecutorOutputSummary",
    "MockAdapter",
    "WorkerCapabilityProfile",
]
