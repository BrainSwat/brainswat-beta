"""Executor progress carried by Worker heartbeats (F38): sanitising on receipt and the operator-facing view.

The Worker sends a small summary per heartbeat (never logs, invariant 4). The Broker keeps the latest one per
lease and derives `idle_sec` / `stalled` from `last_output_at` against the project's `stall_warn_sec` during
`EXECUTING_AGENT`. The verification stage can carry a bounded summary of the current command.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any


DEFAULT_STALL_WARN_SEC = 600
LAST_ACTION_MAX_CHARS = 160
_TIMESTAMP_MAX_CHARS = 40
_COUNT_FIELDS = ("files_changed", "additions", "deletions", "fix_round")
_TIME_FIELDS = ("started_at", "last_output_at")
_COUNT_MAX = 10**9
_VERIFICATION_FIELDS = {"name", "index", "total", "started_at", "tail"}
_VERIFICATION_NAME_MAX_CHARS = 64
PROGRESS_STATUSES = ("LEASED", "RUNNING")
STALL_STAGE = "EXECUTING_AGENT"


def _parse_utc(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _sanitize_verification(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or raw.keys() != _VERIFICATION_FIELDS:
        return None
    name, index, total, started_at, tail = (raw[key] for key in ("name", "index", "total", "started_at", "tail"))
    if not isinstance(name, str) or not 0 < len(name) <= _VERIFICATION_NAME_MAX_CHARS:
        return None
    if type(index) is not int or type(total) is not int or not 1 <= index <= total <= _COUNT_MAX:
        return None
    if not isinstance(started_at, str) or len(started_at) > _TIMESTAMP_MAX_CHARS or "T" not in started_at:
        return None
    try:
        if datetime.fromisoformat(started_at).tzinfo != timezone.utc:
            return None
    except ValueError:
        return None
    if not isinstance(tail, str):
        return None
    lines = [line for line in tail.splitlines() if line.strip()]
    return {**raw, "tail": "\n".join(line[:160] for line in lines[-5:])[-600:].lstrip("\n")}


def sanitize_progress(raw: Any) -> dict[str, Any] | None:
    """Keep only known, well-typed fields; drop the rest. Returns None when nothing usable remains."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in _TIME_FIELDS:
        value = raw.get(key)
        if isinstance(value, str) and len(value) <= _TIMESTAMP_MAX_CHARS and _parse_utc(value) is not None:
            out[key] = value
    for key in _COUNT_FIELDS:
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _COUNT_MAX:
            out[key] = value
    action = raw.get("last_action")
    if isinstance(action, str) and action.strip():
        out["last_action"] = " ".join(action.split())[:LAST_ACTION_MAX_CHARS]
    verification = _sanitize_verification(raw.get("verification"))
    if verification is not None:
        out["verification"] = verification
    return out or None


def stall_warn_sec(guardrails: dict[str, Any] | None) -> int:
    try:
        return int((guardrails or {}).get("stall_warn_sec", DEFAULT_STALL_WARN_SEC))
    except (TypeError, ValueError):
        return DEFAULT_STALL_WARN_SEC


def progress_view(
    progress_json: str | None, warn_sec: int, *, now_ts: float | None = None, stage: str | None = None,
) -> dict[str, Any] | None:
    """The stored progress plus `idle_sec` and `stalled`, or None when the Worker sent none.

    `idle_sec` / `stalled` are added only while the lease is in the executor stage; a missing stage counts as that
    stage (the heartbeat default). In any other stage the stored fields are returned unchanged, for display.
    """
    if not progress_json:
        return None
    try:
        progress = json.loads(progress_json)
    except ValueError:
        return None
    if not isinstance(progress, dict) or not progress:
        return None
    view = dict(progress)
    if stage != "VERIFYING":
        view.pop("verification", None)
    if not view:
        return None
    if stage and stage != STALL_STAGE:
        return view
    # An executor that has said nothing yet is measured from the start of its execution.
    last_output = _parse_utc(view.get("last_output_at") or view.get("started_at"))
    if last_output is not None:
        current = time.time() if now_ts is None else now_ts
        idle = max(0, int(current - last_output))
        view["idle_sec"] = idle
        view["stalled"] = idle > warn_sec
    return view
