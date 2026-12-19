"""Remote Brain control plane (Mode A MCP Server, quota-friendly handoff policy, optional API Event Driver)."""

from ma_brain.event_driver import DEFAULT_ALLOWED_TOOLS, ApiKeyRequiredError, EventDriver
from ma_brain.handoff_policy import (
    AutoMergeDecision,
    EventCoalescer,
    build_compact_snapshot,
    evaluate_low_risk_auto_merge,
)
from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server

__all__ = [
    "ApiKeyRequiredError",
    "AutoMergeDecision",
    "BrokerBrainClient",
    "DEFAULT_ALLOWED_TOOLS",
    "EventCoalescer",
    "EventDriver",
    "build_compact_snapshot",
    "create_mcp_server",
    "evaluate_low_risk_auto_merge",
]
