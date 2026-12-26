"""Shared scheduler errors, actionable events, and helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from sqlite3 import Connection
from typing import Any

from ma_broker.storage import BrokerStorage
from ma_core.instruction_files import cli_name
from ma_core.messages import tr


BRAIN_AWAIT_MAX_SEC = 3600
BRAIN_AWAIT_MAX_COALESCE_SEC = 10


def validate_autonomy(autonomy: str) -> None:
    if autonomy not in ("suggest", "semi", "full"):
        raise ValueError("autonomy must be 'suggest', 'semi', or 'full'")


def acp_program(config: dict[str, Any]) -> str:
    """The program an ACP agent is started with, from its settings on the node (`codebuddy`); "" for other agents."""
    return cli_name((config.get("command") or [""])[0]) if config.get("executor_type") == "acp" else ""


def decode_task_escalation(task: dict[str, Any]) -> None:
    task["needs_operator"] = bool(task["needs_operator"])
    task["escalation_reasons"] = BrokerStorage.loads(task.pop("escalation_reasons_json"))


# Before the digest of a token (`brains.token_hash`) whose Brain has stood down. It must stay known as ended: on loopback, a
# token nobody knows is not a Brain's, and the caller would be taken for the operator.
TOKEN_ENDED = "ended:"


class PolicyViolationError(PermissionError):
    """Raised when a TaskSpec violates Topology-as-Access constraints or protected branches."""


# Events that need a planner decision. `await_events` returns only these by default: each return costs the
# planner a full turn, and bookkeeping (task.created/leased/progress, worker.online, ...) needs none.
ACTIONABLE_EVENT_TYPES = frozenset(
    {
        "brain.message",
        "task.submitted",
        "task.needs_decision",
        "task.policy_blocked",
        "task.quota_stuck",
        "task.failed_retryable",
        "task.failed_exhausted",
        "task.merge_conflict",
        "task.undone",  # only when tasks wait for it now (`matches_awaited_event`)
        "worker.lease_expired",
        "executor.paused",
        "run.planning_requested",
        "run.dag_rejected",
        "run.paused_circuit_open",
        "run.paused_environment",
        "run.completed",
        "run.verification_failed",
    }
)


# Stands in for the text of a message that has none: the column allows no empty one.
NO_TEXT = "\u2060"  # a character that nobody sees or types


def message_text(stored: str) -> str:
    """What the message says; empty for one that has files or steps only."""
    return "" if stored == NO_TEXT else stored


def event_decision_fields(evt: dict[str, Any], *, message_text_limit: int = 2000) -> dict[str, Any]:
    """Extract the routing and decision details shared by managed turns and compact event views."""
    event_type = evt.get("event_type")
    payload = evt.get("payload") or {}
    if event_type == "run.planning_requested":
        return {
            "run_id": payload["run_id"],
            "owner_brain_id": payload["owner_brain_id"],
            "goal": payload["goal"][:2000],
            **({"conversation_id": payload["conversation_id"]} if payload.get("conversation_id") else {}),
            # F54: agents the run may use and its default verification, when the operator chose them
            **{key: payload[key] for key in ("allowed_agents", "verification") if payload.get(key)},
        }
    if event_type == "brain.message":
        return {
            "message_id": payload["message_id"],
            "run_id": payload["run_id"],
            "text": message_text(payload["text"])[:message_text_limit],
            **({"files": payload["files"]} if payload.get("files") else {}),  # how many the operator added (F84)
            **({"conversation_id": payload["conversation_id"]} if payload.get("conversation_id") else {}),
        }
    if event_type == "run.dag_rejected":
        return {"run_id": evt["run_id"], "feedback": payload["feedback"][:2000]}
    if event_type == "task.needs_decision" and (needs := (payload.get("digest") or {}).get("needs_permission")):
        return {"needs_permission": needs}
    if event_type == "executor.paused":
        return {key: payload[key] for key in ("node_id", "agent_id", "category", "detail") if key in payload}
    return {}


class StateConflictError(ValueError):
    """Raised on invalid state transition or stale lease."""


TERMINAL_TASK_STATUSES = ("ACCEPTED", "CANCELLED", "DROPPED", "FAILED_EXHAUSTED")


def _budgeted_attempt_no(conn: Connection, task_id: str, attempt_no: int) -> int:
    """Return the attempt number for the task budget after refunded attempts."""
    excluded = conn.execute(
        """
        SELECT COUNT(*) FROM attempts
        WHERE task_id = ? AND attempt_no <= ?
          AND ((status = 'CANCELLED' AND report_json IS NULL)
               OR (status = 'FAILED_ENVIRONMENT'
                   AND json_extract(report_json, '$.environment_failure.deterministic') = 1))
        """,
        (task_id, attempt_no),
    ).fetchone()[0]
    return attempt_no - excluded


def _report_digest(report: dict[str, Any], gate_failures: list[str]) -> dict[str, Any]:
    """Summarize the report for the planner without fetching the full report."""
    git = report.get("git", {})
    digest = {
        "status": report.get("status"),
        "attempt_no": report.get("attempt_no"),
        "gate_failures": gate_failures,
        "checks": [
            {"name": v.get("name"), "passed": False, "skipped": True} if v.get("skipped") else
            {"name": v.get("name"), "passed": bool(v.get("passed")), "exit_code": v.get("exit_code")}
            for v in report.get("verification_results", [])[:10]
        ],
        "branch": git.get("branch"),
        "pushed": git.get("pushed"),
        "head_commit": str(git.get("head_commit") or "")[:12],
        "diff_stats": git.get("diff_stats"),
        "local_fix_rounds_used": report.get("local_fix_rounds_used", 0),
        "summary": str(report.get("summary") or "")[:300],
        "blockers": [str(b)[:200] for b in (report.get("blockers") or [])[:5]],
    }
    findings = report.get("hygiene_checks", {}).get("findings")
    if findings:
        digest["hygiene_findings"] = findings
    if "scope_check" in report:
        digest["scope_outside_count"] = len(report["scope_check"]["outside"])
    return digest


SCOPE_OUTSIDE_NAMES = 5


def scope_outside_summary(spec: dict[str, Any], report: dict[str, Any]) -> tuple[int, list[str]]:
    """B162: how many files an attempt changed outside its declared scope, and the first few names.

    Decided by the same rule as the accept gate (`scope_outside_files`), so what a reviewer is shown before
    accepting is what the gate acts on. Names are capped: every event is read by a Brain.
    """
    from ma_brain.handoff_policy import scope_outside_files

    outside = scope_outside_files(spec, report)
    if not outside:
        return 0, []
    total = max(len(outside), len((report.get("scope_check") or {}).get("outside") or []))
    return total, [str(path)[:200] for path in outside[:SCOPE_OUTSIDE_NAMES]]


def _required_check_failure(name: str, result: dict[str, Any]) -> str | None:
    if result.get("skipped"):
        return f"required check '{name}' was not run"
    if not (result.get("passed") and result.get("exit_code") == 0):
        return f"required check '{name}' failed (exit {result.get('exit_code')})"
    return None


def _verification_gate_failures(spec: dict[str, Any], report: dict[str, Any]) -> list[str]:
    """Why a report fails the machine-verified gate (invariant 2); empty if it passes.

    The task spec, not the report, decides what is required: every required command must have a result
    that passed with exit code 0. A result claiming `passed` with a non-zero exit code does not count.
    """
    results = report.get("verification_results", [])
    by_name = {r.get("name"): r for r in results}
    failures: list[str] = []
    for cmd in spec.get("verification", {}).get("commands", []):
        if not cmd.get("required", True):
            continue
        res = by_name.get(cmd["name"])
        if res is None:
            failures.append(f"required check '{cmd['name']}' has no result")
        elif msg := _required_check_failure(cmd["name"], res):
            failures.append(msg)
    # Any result the worker itself marked required must also have really passed.
    for res in results:
        if res.get("required") and (msg := _required_check_failure(res["name"], res)) and msg not in failures:
            failures.append(msg)
    # B67: zero results means nothing was machine-verified; only an explicit allow_empty spec may pass that way.
    if not results and spec.get("verification", {}).get("allow_empty") is not True:
        failures.append(
            "no verification results: nothing was machine-verified (add verification commands, "
            "or set verification.allow_empty to accept without checks)"
        )
    return failures


def fill_default_verification(spec: dict[str, Any], defaults: list[dict[str, Any]]) -> None:
    """B67: give a spec without verification commands the project's defaults, or refuse it.

    An explicit `verification.allow_empty: true` keeps the empty list. Mutates `spec` in place so the stored
    TaskSpec is exactly what the Worker runs.
    """
    verification = spec.get("verification")
    if not isinstance(verification, dict):
        return  # schema validation reports the missing/invalid object
    if verification.get("commands") or verification.get("allow_empty") is True:
        return
    if not defaults:
        raise ValueError(tr("dispatch.no_default_verification", task_id=str(spec.get("task_id"))))
    verification["commands"] = [dict(cmd) for cmd in defaults]


def _report_gate_failures(spec: dict[str, Any], report: dict[str, Any]) -> list[str]:
    failures = _verification_gate_failures(spec, report)
    hygiene = report["hygiene_checks"]
    if not (hygiene["path_policy_passed"] and hygiene["secret_scan_passed"] and hygiene["diff_size_passed"]):
        failures.append("hygiene checks failed")
    return failures


def _parse_utc_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
