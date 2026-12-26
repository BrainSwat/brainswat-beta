"""Quota-friendly Mode A handoff, event coalescing, and deterministic low-risk auto-merge."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ma_broker.scheduling.common import event_decision_fields


HIGH_RISK_PATH_GLOBS = (
    "pyproject.toml",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "Cargo.toml",
    "Cargo.lock",
    ".github/**",
    "schemas/**",
    "*/schemas/*",  # nested wire contracts, e.g. src/ma_core/schemas/ (fnmatch `*` also matches "/")
    ".env*",
    "*.sql",
)


UNDONE_NOTE = "The operator took what these tasks changed out of the code again. Do them again only when the operator asks for it."


@dataclass
class AutoMergeDecision:
    eligible: bool
    reason: str


def _is_high_risk_path(path: str, folders: Collection[str] = ()) -> bool:
    """`folders`: the source folders of a project with several sources; each is the root of its own repository."""
    norm = path.replace("\\", "/").removeprefix("./")
    folder, _, rest = norm.partition("/")
    if rest and folder in folders and _is_high_risk_path(rest):
        return True
    for pat in HIGH_RISK_PATH_GLOBS:
        if pat.endswith("/**") and (norm == pat[:-3] or norm.startswith(pat[:-2])):
            return True
        if fnmatch.fnmatch(norm, pat):
            return True
    return False


def merge_escalation_reasons(
    report: dict[str, Any], *, escalate_lines: int, folders: Collection[str] = (),
) -> list[str]:
    reasons = []
    git = report["git"]
    for change in git["changed_files"]:
        path = change["path"]
        for changed_path in (path, change.get("previous_path")):
            if changed_path and _is_high_risk_path(changed_path, folders):
                reasons.append(f"Touches high-risk path '{changed_path}'")
        if change["change_type"] == "D":
            reasons.append(f"Deletes file '{path}'")
    stats = git["diff_stats"]
    total_lines = stats["total_additions"] + stats["total_deletions"]
    if total_lines > escalate_lines:
        reasons.append(f"Diff size {total_lines} exceeds escalation threshold {escalate_lines}")
    return reasons


def scope_outside_files(task_spec: dict[str, Any], report: dict[str, Any]) -> list[str]:
    if (
        "paths" not in task_spec.get("scope", {})
        or task_spec.get("sandbox_mode") == "read-only"
        or task_spec.get("task_type") in ("REVIEW", "VERIFY", "RESEARCH")
    ):
        return []
    return report.get("scope_check", {}).get("outside", [])[:20]


def scope_escalation_reason(files: list[str]) -> str:
    return (
        f"Changed files outside the declared scope include {', '.join(files)}. "
        "Accept again with a non-empty scope_override_reason or ask the operator to accept."
    )


def evaluate_low_risk_auto_merge(
    *,
    run: dict[str, Any],
    task_spec: dict[str, Any],
    report: dict[str, Any],
    max_auto_merge_diff_lines: int = 400,
    folders: Collection[str] = (),
) -> AutoMergeDecision:
    """Determine if a verified task can be deterministically merged without spending a Claude review turn."""
    if not run.get("auto_merge_low_risk"):
        return AutoMergeDecision(False, "Run has auto_merge_low_risk disabled")

    if outside := scope_outside_files(task_spec, report):
        return AutoMergeDecision(False, scope_escalation_reason(outside))

    if task_spec.get("task_type") not in ("TEST", "BUGFIX", "IMPLEMENT"):
        return AutoMergeDecision(False, f"Task type '{task_spec.get('task_type')}' requires explicit brain review")

    if report.get("status") != "SUCCESS":
        return AutoMergeDecision(False, f"Report status is '{report.get('status')}'")

    hyg = report.get("hygiene_checks", {})
    if not (hyg.get("path_policy_passed") and hyg.get("secret_scan_passed") and hyg.get("diff_size_passed")):
        return AutoMergeDecision(False, "Hygiene checks failed")

    for vr in report.get("verification_results", []):
        if vr.get("required") and not vr.get("passed"):
            return AutoMergeDecision(False, f"Required verification '{vr.get('name')}' failed")

    git_block = report.get("git", {})
    stats = git_block.get("diff_stats", {})
    total_lines = int(stats.get("total_additions", 0)) + int(stats.get("total_deletions", 0))
    if total_lines > max_auto_merge_diff_lines:
        return AutoMergeDecision(False, f"Diff size {total_lines} exceeds auto-merge threshold {max_auto_merge_diff_lines}")

    for cf in git_block.get("changed_files", []):
        if _is_high_risk_path(cf["path"], folders):
            return AutoMergeDecision(False, f"Touches high-risk path '{cf['path']}'")

    return AutoMergeDecision(True, "All deterministic verification & low-risk checks passed")


def _compact_waiting(waiting: Any) -> dict[str, Any] | None:
    if not isinstance(waiting, dict) or not waiting.get("reason"):
        return None
    out: dict[str, Any] = {"reason": waiting["reason"]}
    for key in ("agent_id", "resets_at", "not_before", "cause", "level", "ceiling", "gaps"):
        if waiting.get(key):
            out[key] = waiting[key]
    if waiting.get("waiting_on"):
        out["waiting_on"] = list(waiting["waiting_on"])[:5]
    return out


MAX_SOURCES_SHOWN = 20
SOURCES_NOTE = (
    "Each source is a top-level folder. Start every scope path with one, e.g. '<folder>/src/**'; nothing outside them "
    "can be changed. A check runs at the top unless its cwd_relative names a folder."
)


def _compact_sources(sources: list[dict[str, Any]]) -> dict[str, Any]:
    shown = [
        {"folder": source["folder"], "kind": source["kind"], **({"branch": source["branch"][:60]} if source["branch"] else {})}
        for source in sources[:MAX_SOURCES_SHOWN]
    ]
    more = len(sources) - len(shown)
    return {"note": SOURCES_NOTE, "folders": shown, **({"not_shown": more} if more else {})}


def build_compact_snapshot(snapshot: dict[str, Any], *, max_bytes: int = 3800) -> dict[str, Any]:
    """Produce a bounded <=4KB JSON snapshot for Mode A session resume or optional wake-ups. The operator's and the
    project's notes (F76, `memory`) come on top of that bound: they are capped where they are written, and must
    not push tasks or runs out of the view."""
    tasks = snapshot.get("tasks_summary", [])
    compact_tasks = []
    collapsed_counts = {"CANCELLED": 0, "DROPPED": 0}
    for t in tasks:
        status = t["status"]
        if status in collapsed_counts:
            collapsed_counts[status] += 1
            continue
        item = {
            "id": t["task_id"],
            "title": t["title"][:60],
            "target_agent": t["target_agent"],
            "status": status,
            "attempt": t["attempt_no"],
            "needs_operator": t.get("needs_operator", False),
            "escalation_reasons": t.get("escalation_reasons", []),
        }
        waiting = _compact_waiting(t.get("waiting"))
        if waiting:
            item["waiting"] = waiting
        if needs := (t.get("permission") or {}).get("needs"):
            item["needs_permission"] = needs
        if t.get("explore"):  # F69: never merged when accepted
            item["explore"] = True
        if t.get("base_from_task"):
            item["base_from_task"] = t["base_from_task"]
        compact_tasks.append(item)

    active_run = snapshot.get("active_run")
    result = {
        "project_id": snapshot["project_id"],
        "circuit_state": snapshot["circuit_state"],
        "consecutive_failures": snapshot["consecutive_failures"],
        "integration_commit": (snapshot.get("integration_commit") or "")[:12],
        "active_run": (
            {
                "run_id": snapshot["active_run"]["run_id"],
                "status": snapshot["active_run"]["status"],
                "autonomy": snapshot["active_run"].get("autonomy", "semi"),
                "total_attempts": snapshot["active_run"].get("total_attempts", 0),
                **({"closing_check": _compact_closing_check(active_run["closing_check"])}
                   if active_run.get("closing_check") else {}),
            }
            if active_run
            else None
        ),
        "pending_review_ids": [t["task_id"] for t in snapshot.get("pending_review_tasks", [])],
        "tasks": compact_tasks,
        "topology_access": snapshot.get("topology_access", {}),
        "last_event_seq": snapshot.get("last_event_seq", 0),
    }
    for key in (
        "dispatch_targets", "agents_now", "env_running", "allow_self_edit", "allow_self_approve", "self_approve_after_review",
        "effort_choice", "max_permission", "asks_first",
    ):
        if key in snapshot:
            result[key] = snapshot[key]
    if unreviewed := snapshot.get("auto_merged_unreviewed"):
        result["auto_merged_unreviewed"] = unreviewed[:10]
    for status, count in collapsed_counts.items():
        if count:
            result[f"{status.lower()}_tasks_collapsed"] = count

    encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_bytes and len(compact_tasks) > 10:
        # Collapse completed tasks into counts to stay strictly within budget
        non_done = [t for t in compact_tasks if t["status"] != "ACCEPTED"]
        done_count = len(compact_tasks) - len(non_done)
        result["tasks"] = non_done[:25]
        result["accepted_tasks_collapsed"] = done_count
    if "pending_planning_runs" in snapshot:
        pending: list[dict[str, str]] = []
        result["pending_planning_runs"] = pending
        for run in snapshot["pending_planning_runs"][:10]:
            pending.append({"run_id": run["run_id"], "title": run["title"][:60]})
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > max_bytes:
                pending.pop()
                break
    if "checks" in snapshot:  # operator's settings, so outside the bound too, but shortened here
        result["checks"] = {key: [cmd[:200] for cmd in cmds[:5]] for key, cmds in snapshot["checks"].items()}
    if snapshot.get("sources"):  # several code sources: like the two around it, capped and outside the bound
        result["sources"] = _compact_sources(snapshot["sources"])
    if undone := snapshot.get("undone_by_operator"):  # F85: few and short, and nothing else tells the planner
        result["undone_by_operator"] = {"note": UNDONE_NOTE, "tasks": [
            {"task_id": task["task_id"], "title": task["title"][:80]} for task in undone
        ]}
    if snapshot.get("memory"):
        result["memory"] = snapshot["memory"]
    if snapshot.get("permission_levels"):  # constant text, which must not push tasks out of the view either
        result["permission_levels"] = snapshot["permission_levels"]
    return result


class EventCoalescer:
    """Groups non-critical events within a short window so concurrent completions batch into 1 review."""

    def __init__(self, debounce_sec: float = 5.0) -> None:
        self.debounce_sec = debounce_sec
        self._buffers: dict[str, list[dict[str, Any]]] = {}

    def push(self, event: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
        """Push an event. Returns (flush_immediately, flushed_batch)."""
        pid = event["project_id"]
        buf = self._buffers.setdefault(pid, [])
        buf.append(event)
        if event.get("severity") == "CRITICAL":
            return True, self.pop_project(pid)
        return False, []

    def pop_project(self, project_id: str) -> list[dict[str, Any]]:
        return self._buffers.pop(project_id, [])

    def has_pending(self, project_id: str) -> bool:
        return bool(self._buffers.get(project_id))


# ---- Compact MCP views -------------------------------------------------------------------------------
# Everything a tool returns stays in the planner's context for the rest of the session, so the defaults
# carry only what a routing/review decision needs. Each tool keeps a `verbose` flag for the full payload.

_EVENT_PAYLOAD_KEYS = (
    "digest", "gate_failures", "conflict_files", "reason", "error", "agent_id", "target_agent",
    "auto_merged_unreviewed", "failed_checks", "explore", "exploration",
)


def _compact_closing_check(check: dict[str, Any]) -> dict[str, Any]:
    """B100 ②: the run's closing check at a glance; the failure details travel in `run.verification_failed`."""
    out: dict[str, Any] = {"status": check.get("status"), "commit": str(check.get("commit") or "")[:12]}
    if check.get("failed_checks"):
        out["failed_checks"] = [{"name": c.get("name"), "exit_code": c.get("exit_code")} for c in check["failed_checks"]]
    for key in ("summary", "finished_by", "reason"):
        if check.get(key):
            out[key] = str(check[key])[:200]
    return out


def compact_event(evt: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "seq": evt.get("seq"),
        "type": evt.get("event_type"),
        "severity": evt.get("severity"),
        "summary": evt.get("summary"),
    }
    if evt.get("task_id"):
        out["task_id"] = evt["task_id"]
    out.update(event_decision_fields(evt))
    payload = evt.get("payload") or {}
    for key in _EVENT_PAYLOAD_KEYS:
        if payload.get(key):
            out[key] = payload[key]
    if "digest" in out:
        for key in ("gate_failures", "needs_permission"):
            out.pop(key, None)  # already inside the digest
    return out


def compact_events_response(resp: dict[str, Any]) -> dict[str, Any]:
    return {**resp, "events": [compact_event(e) for e in resp.get("events", [])]}


def _quota_observation(account: dict[str, Any], now: datetime) -> tuple[datetime, bool]:
    observed = datetime.fromisoformat(account.get("observed_at") or account["checked_at"]).astimezone(timezone.utc)
    return observed, now - observed > timedelta(minutes=15)


def _capacity_window(window: dict[str, Any], now: datetime) -> dict[str, Any]:
    result = {key: value for key, value in window.items() if value is not None}
    if reset := window.get("resets_at"):
        seconds = (datetime.fromisoformat(reset) - now).total_seconds()
        if seconds <= 0:
            hint = "reset, unconfirmed"
        elif seconds < 60:
            hint = "<1m"
        else:
            hours, minutes = divmod(int(seconds // 60), 60)
            hint = f"{hours}h{minutes}m" if hours else f"{minutes}m"
        result["reset_in"] = hint
    return result


def _api_quota(account: dict[str, Any]) -> str:
    """What an agent paid by use has instead of a quota: whether its account still has money, never how much."""
    state = (account.get("balance") or {}).get("state")
    return f"api, balance {state}" if state else "api"


def compact_capacity(resp: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    agents = []
    for raw in resp.get("agents", []):
        agent = dict(raw)
        account = agent.pop("account", None) or {}
        if windows := account.get("windows"):
            observed, stale = _quota_observation(account, now)
            agent.update(observed_at=observed.isoformat().replace("+00:00", "Z"), stale=stale,
                         windows=[_capacity_window(window, now) for window in windows])
        else:
            agent["quota"] = _api_quota(account) if account.get("auth_mode") == "api" or account.get("balance") else "unknown"
        agents.append(agent)
    return {**({"agents": agents} if agents else {}), **({"note": resp["note"]} if resp.get("note") else {})}


def _compact_quota(account: dict[str, Any], now: datetime) -> str | None:
    mode = account.get("auth_mode")
    if account.get("balance"):
        return _api_quota(account)
    if mode not in ("subscription", "api"):
        return None
    quota = mode
    if mode == "subscription":
        minimum = None
        expired = []
        for window in account.get("windows", []):
            reset = window.get("resets_at")
            if reset and datetime.fromisoformat(reset) <= now:
                expired.append(f"{window['name']} reset, unconfirmed")
                continue
            percent = window.get("remaining_percent")
            if percent is None:
                continue
            if minimum is None or percent < minimum[0]:
                minimum = percent, window["name"], reset
        if minimum is not None:
            percent, name, reset = minimum
            reset_text = f", resets {reset[5:10]}" if reset else ""
            quota = f"subscription min {percent:g}% ({name}{reset_text})"
        if expired:
            quota += ". " + ". ".join(expired)
    if account.get("windows"):
        observed, stale = _quota_observation(account, now)
        observed_format = "%H:%MZ" if observed.date() == now.date() else "%m-%d %H:%MZ"
        quota += f" (observed {observed:{observed_format}})"
        if stale:
            quota += " (stale)"
    return quota


def _compact_host_os_and_shell(raw_host_os: Any) -> tuple[str, str]:
    """Return normalized host_os and effective explicit verification shell for a worker node."""
    host_os = raw_host_os.strip().lower() if isinstance(raw_host_os, str) else ""
    if host_os == "windows":
        return "windows", "cmd.exe"
    if host_os in ("linux", "macos"):
        return host_os, "sh"
    return host_os or "unknown", "unknown"


def compact_workers(resp: dict[str, Any]) -> dict[str, Any]:
    """Routing view: per executor, what it can do and whether it has room; no discovery/pairing metadata. How much it
    may do is set per project: `max_permission` in that project's snapshot."""
    now = datetime.now(timezone.utc)
    nodes = []
    for w in resp.get("workers", []):
        host_os, shell = _compact_host_os_and_shell(w.get("host_os"))
        executors = []
        for ex in w.get("executors", []):
            e = {
                "agent_id": ex.get("agent_id"),
                "type": ex.get("executor_type"),
                "health": ex.get("health"),
                "load": f"{ex.get('current_load', 0)}/{ex.get('max_concurrency', 1)}",
                "capabilities": ex.get("capabilities", []),
                "sandboxes": ex.get("supported_sandboxes", []),
            }
            for key in ("model_hint", "reasoning_effort", "strengths_hint"):
                if ex.get(key):
                    e[key] = ex[key]
            if ex.get("available_models"):
                e["available_models"] = ex["available_models"][:8]
            if ex.get("health") != "READY" and ex.get("health_detail"):
                e["health_detail"] = ex["health_detail"]
            if ex.get("shares_account_with"):  # B76: one subscription, so one quota for all of them
                e["shares_quota_with"] = ex["shares_account_with"]
            quota = _compact_quota(ex.get("account") or {}, now)
            if quota is not None:
                e["quota"] = quota
            executors.append(e)
        nodes.append(
            {
                "node_id": w.get("node_id"),
                "status": w.get("node_status"),
                "host_os": host_os,
                "shell": shell,
                "executors": executors,
            }
        )
    return {"workers": nodes, **({"note": resp["note"]} if "note" in resp else {})}


def compact_report(report: dict[str, Any], *, output_tail_chars: int = 1500, max_files: int = 50) -> dict[str, Any]:
    """Review view of a TaskReport: verdict, checks with bounded output, diff overview. Artifacts as a count."""
    git = report.get("git", {})
    files = git.get("changed_files", [])
    return {
        "task_id": report.get("task_id"),
        "attempt_no": report.get("attempt_no"),
        "agent_id": report.get("agent_id"),
        "status": report.get("status"),
        **({"request": report["request"]} if report.get("request") else {}),
        "summary": report.get("summary"),
        **({"details": report["details"]} if report.get("details") else {}),
        "local_fix_rounds_used": report.get("local_fix_rounds_used", 0),
        "git": {
            "branch": git.get("branch"),
            "base_commit": git.get("base_commit"),
            "head_commit": git.get("head_commit"),
            "pushed": git.get("pushed"),
            "diff_stats": git.get("diff_stats"),
            "changed_files": files[:max_files],
            **({"changed_files_truncated": len(files)} if len(files) > max_files else {}),
        },
        "verification_results": [
            {
                "name": v.get("name"),
                "required": v.get("required"),
                "passed": v.get("passed"),
                "exit_code": v.get("exit_code"),
                "output_tail": str(v.get("output_tail") or "")[-output_tail_chars:],
            }
            for v in report.get("verification_results", [])
        ],
        "hygiene_checks": report.get("hygiene_checks"),
        **({"scope_outside_count": len(report["scope_check"]["outside"])} if "scope_check" in report else {}),
        **({"warnings": report["warnings"]} if report.get("warnings") else {}),
        **({"merge_commit": report["merge_commit"]} if report.get("merge_commit") else {}),
        **({"explore": True} if report.get("explore") else {}),
        "review_findings": report.get("review_findings", []),
        "blockers": report.get("blockers", []),
        **({"needs_permission": report["needs_permission"]} if report.get("needs_permission") else {}),
        "artifact_count": len(report.get("artifacts", [])),
    }
