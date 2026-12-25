"""Remote Orchestrator Broker package (SQLite WAL state machine, DAG scheduler, REST/SSE/Git).

Re-exports resolve lazily (PEP 562), as in ``ma_core``: every planner turn starts the MCP server anew, and it needs only
``ma_broker.scheduling.common``, not the scheduler with everything behind it (the Worker and its adapters).
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS = {
    "BrokerScheduler": "ma_broker.scheduler",
    "BrokerStorage": "ma_broker.storage",
    "PolicyViolationError": "ma_broker.scheduler",
    "WebhookNotifier": "ma_broker.notifier",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'ma_broker' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
