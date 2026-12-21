"""F32: summing the usage each executor CLI reports (tokens, turns and, where reported, cost)."""

from __future__ import annotations

from typing import Any

# A session's context only grows from one model request to the next. One that is this much smaller than the request
# before it was made after the CLI compacted the session: what the session read at its start may be gone from it.
CONTEXT_DROP_RATIO = 0.8

USAGE_INT_KEYS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "num_turns",
)


def add_usage(total: dict[str, Any], usage: dict[str, Any] | None) -> dict[str, Any]:
    """F32: add one CLI round's usage (as the CLI reported it) to a running total."""
    for key, value in (usage or {}).items():
        if key in USAGE_INT_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            total[key] = int(total.get(key, 0)) + int(value)
        elif key == "cost_usd" and isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            total[key] = round(float(total.get(key, 0.0)) + float(value), 6)
    return total
