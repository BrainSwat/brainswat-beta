"""The four permission levels a task can run with, lowest first. Standard library only, like `config`.

- `read`: no file changes. It does not promise a closed network.
- `edit`: writes in the task's working directory only; the commands the agent runs have no network.
- `edit_net`: writes in the working directory only, with network.
- `full`: no sandbox.

A gap is a limit an executor cannot hold on its machine: `write` (it may write elsewhere; at `read`, change files at
all), `network` (its commands reach the network), `unknown` (its Worker is too old to say). A level with gaps runs only
after the operator accepted them for that agent. Verification commands and `ma-env` run outside every level.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

READ, EDIT, EDIT_NET, FULL = LEVELS = ("read", "edit", "edit_net", "full")
GAPS = ("write", "network", "unknown")
DEFAULT_CEILING = EDIT_NET

# Sent by a Worker that runs a task at the level the claim names. Older Workers are sent none.
PERMISSION_CAPABILITY = "task.permission_level"

READ_ONLY_TASK_TYPES = frozenset({"REVIEW", "VERIFY", "RESEARCH"})


def rank(level: str) -> int:
    """Where a level stands; a name that is no level raises ValueError."""
    return LEVELS.index(level)


def lower(first: str, second: str) -> str:
    return min(first, second, key=rank)


def sandbox_mode_of(level: str) -> str:
    """The older `sandbox_mode` a task spec carries beside its level."""
    return "read-only" if level == READ else "workspace-write"


def default_level(task_type: str, sandbox_mode: str = "") -> str:
    """The level of a task that names none. An agent with a lower ceiling runs it at its ceiling, without asking."""
    read_only = sandbox_mode == "read-only" or (not sandbox_mode and task_type.upper() in READ_ONLY_TASK_TYPES)
    return READ if read_only else EDIT_NET


def level_of(spec: Mapping[str, Any]) -> str:
    """The level a task spec asks for. A read-only task is `read` whatever else it says, and `read` is read-only."""
    level = spec.get("permission_level")
    base = default_level(str(spec.get("task_type") or ""), str(spec.get("sandbox_mode") or ""))
    return base if level not in LEVELS or base == READ else level


def gaps_of(executor: Mapping[str, Any], level: str) -> list[str] | None:
    """The limits of `level` this executor cannot hold, as its Worker reports them; None when it cannot run at it."""
    if level == FULL and "permission_gaps" in executor:
        return [] if FULL in executor["permission_gaps"] else None
    reported = executor.get("permission_gaps")
    if reported is None:  # a Worker that predates the levels: it does run read-only tasks read-only
        return {READ: [], FULL: None}.get(level, ["unknown"])
    return sorted(set(reported[level]), key=GAPS.index) if level in reported else None


def uncovered(gaps: Iterable[str], accepted: Iterable[str]) -> list[str]:
    """The gaps the operator has not accepted yet."""
    return [gap for gap in gaps if gap not in set(accepted)]
