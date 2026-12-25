"""Remote Brain control plane (Mode A MCP Server, quota-friendly handoff policy, optional API Event Driver).

Re-exports resolve lazily (PEP 562), as in ``ma_core``: the Broker needs only ``ma_brain.handoff_policy``, not the MCP
library behind ``ma_brain.mcp_server``, whose import takes longer than the rest of the server's.
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS = {
    "ApiKeyRequiredError": "ma_brain.event_driver",
    "AutoMergeDecision": "ma_brain.handoff_policy",
    "BrokerBrainClient": "ma_brain.mcp_server",
    "DEFAULT_ALLOWED_TOOLS": "ma_brain.event_driver",
    "EventCoalescer": "ma_brain.handoff_policy",
    "EventDriver": "ma_brain.event_driver",
    "build_compact_snapshot": "ma_brain.handoff_policy",
    "create_mcp_server": "ma_brain.mcp_server",
    "evaluate_low_risk_auto_merge": "ma_brain.handoff_policy",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'ma_brain' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
