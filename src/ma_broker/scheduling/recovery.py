"""Bounded autonomy and operator recovery: circuit breaker, resume, retry, cancel, drop, continue."""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime
from sqlite3 import Connection, Row
from typing import Any

from ma_broker.scheduling.common import (
    TERMINAL_TASK_STATUSES, StateConflictError, _budgeted_attempt_no, _report_digest, acp_program,
)
from ma_core.config import utc_now_iso
from ma_core.messages import tr



# A provider "try again at" further away than this is not trusted as-is; the task is retried then.
QUOTA_WAIT_CAP_SEC = 8 * 24 * 3600
RETRY_FEEDBACK_LIMIT = 3800
BRANCH_CLEANED_NOTE = (
    "The previous attempt's branch was cleaned up after the task ended, so this attempt starts again from the base "
    "commit."
)
CLEAN_START_NOTE = (
    "This attempt starts from a clean worktree at the task's starting commit: the files your previous attempt left are "
    "gone. The task must also leave no changes in the worktree when it ends."
)
TIMED_OUT_NOTE = "The previous attempt ran out of time."
# B57: the Worker pushed the timed-out attempt's files; the next attempt checks out that branch.
TIMED_OUT_PUSHED_NOTE = (
    "The previous attempt ran out of time. Its unfinished changes are already in your worktree "
    "(committed on the branch you start from): continue from them instead of redoing the work."
)
TIMED_OUT_LOCAL_NOTE = (
    "The previous attempt ran out of time and its changes could not be pushed. Check git status: "
    "if its changes are in your worktree, continue from them instead of redoing the work."
)
MERGE_PREVIOUS_NOTE = (
    "Continue the previous attempt on the current integration head. Resolve any conflicts "
    "while preserving both the task's intent and the integration changes."
)
MERGE_EXPLORED_NOTE = (
    "Redo the task on the current integration head, with the exploration it continues merged in. "
    "Resolve any conflicts while preserving both the exploration's changes and the integration changes."
)
REDO_ON_INTEGRATION_NOTE = "Redo the task on the current integration head."
# Sentences that promise an earlier attempt's files, and what a task that must leave no changes is told instead.
CLEAN_TASK_NOTES = {
    TIMED_OUT_PUSHED_NOTE: TIMED_OUT_NOTE,
    TIMED_OUT_LOCAL_NOTE: TIMED_OUT_NOTE,
    MERGE_PREVIOUS_NOTE: REDO_ON_INTEGRATION_NOTE,
    MERGE_EXPLORED_NOTE: REDO_ON_INTEGRATION_NOTE,
}
TOPOLOGY_HEADING = "\n\n## Canvas Topology & Agent Prompt\n"
AMENDMENT_HEADING = "\n\n## Amendment ("
OBJECTIVE_LIMIT = 8000  # as in the task schema
UNDONE_NOTE = (
    "This task was accepted once and the operator has undone it since: its earlier change is not in the code you start from. "
    "Do the task again from what is there now."
)
UNFINISHED_REQUEST_NOTE = "Still to do, unless the words above say otherwise: the last attempt was stopped before it had finished this."
# The project schema's default for guardrails.max_run_duration_sec, used when a project leaves it out.
DEFAULT_MAX_RUN_DURATION_SEC = 28800


_WORKER_EXCEPTION_RE = re.compile(r"^Worker exception \[([^\]\n]{1,200})\]")
# Match the Worker summary from cli_environment_reason when no retry timestamp is supplied.
_USAGE_LIMIT_SUMMARY_RE = re.compile(r"(?:Codex|Claude Code|AGY CLI) usage limit reached(?:; resets at [^\r\n]+)?\.")


def worker_exception_signature(report: dict[str, Any] | None) -> str | None:
    """The `Type at file:function` a Worker puts in a FAILED_ENVIRONMENT report when processing raised (B79).

    Written by `ma_worker.daemon.worker_exception_summary`; keep the two formats in step.
    """
    if not report or report.get("status") != "FAILED_ENVIRONMENT":
        return None
    match = _WORKER_EXCEPTION_RE.match(str(report.get("summary") or ""))
    return match.group(1) if match else None


def _parse_utc_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo else None


def must_stay_clean(spec: dict[str, Any]) -> bool:
    """B182: whether the task must end without changes, so that no retry may start with an earlier attempt's files.

    The same rule as the Worker's hygiene check (`must_stay_clean` in `ma_worker.workspace_git`).
    """
    return bool((spec.get("verification") or {}).get("require_clean_git_diff", spec.get("sandbox_mode") == "read-only"))


# B174: executor types whose CLI ties a session to the directory it started in. AGY starts every command of a resumed
# session there, and its sandbox lets commands write only there, whatever the prompt says; the next attempt has
# another worktree and the old one is deleted. DeepSeek Harness refuses a session recorded in another directory.
_DIRECTORY_BOUND_SESSIONS = frozenset({"agy", "dsh"})
# The same for ACP agents, by the program they are started with: WorkBuddy opens an empty session in another directory.
_DIRECTORY_BOUND_ACP = frozenset({"codebuddy"})


def _followup_text(spec: dict[str, Any], message: str) -> str:
    """The feedback for the next attempt, true to what its worktree will hold (B182)."""
    if not must_stay_clean(spec):
        return message
    for note, clean_note in CLEAN_TASK_NOTES.items():
        message = message.replace(note, clean_note)
    # A continued session remembers files that are gone. First, so that a long message cannot cut the note off.
    if spec["context_pack"].get("resume_session_id") and CLEAN_START_NOTE not in message:
        message = f"{CLEAN_START_NOTE}\n\n{message}".strip()
    return message


def _with_unfinished_request(spec: dict[str, Any], message: str) -> str:
    """`message` for a task whose current attempt was stopped, or lost, before it reported: what that attempt was asked
    to do in addition is still to be done, and the next one may continue a session, or start one, that never heard it.
    The new words come first, so that a length limit cuts the old ones."""
    earlier = str((spec.get("context_pack") or {}).get("followup_prompt") or "").strip()
    if not earlier or earlier == message or f"\n{earlier}" in message:
        return message
    return f"{message}\n\n{UNFINISHED_REQUEST_NOTE}\n{earlier}"


def retry_start(
    spec: dict[str, Any], retry: dict[str, Any] | None, base_commit: str | None, *, on_integration: bool = False,
) -> dict[str, Any]:
    """B163: where a re-queued task's next attempt starts, as planned when it was queued.

    `session`: `continue` (the executor's earlier session, when the same executor on the same machine takes it) or
    `new`. `code`: `branch` (the earlier attempt's pushed branch, with its head and how many files it changed),
    `worktree` (unpushed work left on that machine), `merge` (the earlier branch merged onto the new base),
    `base` (a clean worktree at the task's base commit) or `integration` (a clean worktree at the integration head
    of the moment it is claimed: a redo after a merge conflict, `on_integration`). A task that must leave no changes
    keeps at most the session (B182).
    """
    retry = retry or {}
    ctx = spec.get("context_pack") or {}
    session = "continue" if ctx.get("resume_session_id") else "new"
    clean = must_stay_clean(spec)
    merge = retry.get("merge_base_update")
    if merge and not clean:
        return {"session": session, "code": "merge", "branch": merge.get("from_branch")}
    branch = ctx.get("resume_from_branch")
    if branch:
        start: dict[str, Any] = {"session": session, "code": "branch", "branch": branch}
        if (retry.get("previous_attempt") or {}).get("branch") == branch:
            if retry.get("previous_head"):
                start["commit"] = str(retry["previous_head"])[:12]
            if isinstance(retry.get("previous_files"), int):
                start["files"] = retry["previous_files"]
        return start
    if retry.get("reuse_worktree") and not clean:
        return {"session": session, "code": "worktree"}
    if on_integration:
        return {"session": session, "code": "integration"}
    return {"session": session, "code": "base", **({"commit": str(base_commit)[:12]} if base_commit else {})}


class RecoveryMixin:
    @staticmethod
    def _attempt_is_unclaimed_in_tx(conn: Connection, task: Row) -> bool:
        return conn.execute(
            """
            SELECT 1 FROM attempts WHERE task_id = :task_id AND attempt_no = :attempt_no
            UNION ALL
            SELECT 1 FROM leases WHERE task_id = :task_id AND attempt_no = :attempt_no
            LIMIT 1
            """,
            {"task_id": task["task_id"], "attempt_no": task["attempt_no"]},
        ).fetchone() is None

    def _next_manual_attempt_in_tx(self, conn: Connection, task: Row) -> int:
        attempt_no = int(task["attempt_no"])
        if task["status"] == "NEEDS_DECISION" and self._attempt_is_unclaimed_in_tx(conn, task):
            return attempt_no  # A pre-lease hold left this attempt available.
        return attempt_no + 1

    def _retry_context_in_tx(
        self, conn: Connection, task: Row, *, feedback: str = "", fresh: bool = False,
        resume_from_attempt: int | None = None, failure_status: str | None = None,
        merge_conflict: bool = False, from_base: bool = False,
    ) -> dict[str, Any]:
        previous = conn.execute(
            """
            SELECT a.attempt_no, a.status, a.report_json, l.node_id, l.agent_id, l.worktree_branch,
                   l.branch_deleted_at
            FROM attempts a JOIN leases l ON l.lease_id = a.lease_id
            WHERE a.task_id = ? AND a.attempt_no <= ?
            ORDER BY a.attempt_no DESC LIMIT 1
            """,
            (task["task_id"], task["attempt_no"] if resume_from_attempt is None else resume_from_attempt),
        ).fetchone()
        if resume_from_attempt is not None and (
            previous is None or previous["attempt_no"] != resume_from_attempt
        ):
            raise StateConflictError(
                f"Task '{task['task_id']}' attempt #{resume_from_attempt} has no submitted report or lease"
            )

        report = self.storage.loads(previous["report_json"], {}) if previous else {}
        status = failure_status or (previous["status"] if previous else task["status"])
        if (previous is not None or status != "NEEDS_DECISION") and (not feedback or resume_from_attempt is not None):
            digest = self._retry_failure_feedback(self.storage.loads(task["spec_json"]), report, status)
            feedback = "\n\n".join(filter(None, (feedback, digest)))
        context: dict[str, Any] = {"feedback": feedback[:RETRY_FEEDBACK_LIMIT]}
        if not previous:
            return context

        git = report.get("git", {})
        branch = previous["worktree_branch"]
        # B163: the task was sent back to its base at attempt `restart` (a redo from the base, or a fresh reject).
        # Attempts before it are given up: nothing continues their branch or session unless one is named.
        restart = int((task["restart_attempt"] if "restart_attempt" in task.keys() else None) or 0)
        if resume_from_attempt is None and previous["attempt_no"] < restart:
            from_base = True
        fresh = fresh or from_base
        # B107 ③: a cleaned-up branch is gone from the bare repository; start from the base instead.
        branch_gone = bool(previous["branch_deleted_at"])
        if branch_gone:
            # The note goes first so a long failure digest cannot cut it off.
            context["feedback"] = (
                BRANCH_CLEANED_NOTE + "\n\n" + context["feedback"]
            ).strip()[:RETRY_FEEDBACK_LIMIT]
        pushed = bool(git.get("pushed") and git.get("branch") == branch) and not branch_gone
        # Without its branch the old session's work is gone too: resend the full task instead of resuming it.
        resumable = not fresh and not branch_gone and report.get("agent_id") == previous["agent_id"]
        session_id = report.get("session_id", "") if resumable else ""
        pushed_branch = branch if pushed and not from_base else None
        if not pushed and not branch_gone and not from_base:
            # A conflict redo may have moved the integration base since the prior push. Never back past a restart.
            fallback = conn.execute(
                """
                SELECT l.worktree_branch FROM attempts a JOIN leases l ON l.lease_id = a.lease_id
                WHERE a.task_id = ? AND a.attempt_no < ? AND a.attempt_no >= ?
                  AND json_extract(a.report_json, '$.git.pushed') = 1
                  AND json_extract(a.report_json, '$.git.branch') = l.worktree_branch
                  AND l.branch_deleted_at IS NULL
                  AND json_extract(a.report_json, '$.git.base_commit') = ?
                ORDER BY a.attempt_no DESC LIMIT 1
                """,
                (task["task_id"], previous["attempt_no"], 0 if resume_from_attempt is not None else restart,
                 task["base_commit"]),
            ).fetchone()
            if fallback:
                pushed_branch = fallback["worktree_branch"]
        context.update(
            previous_attempt={
                "attempt_no": previous["attempt_no"], "node_id": previous["node_id"],
                "agent": previous["agent_id"], "pushed": pushed, "branch": branch,
            },
            previous_summary="" if from_base else report.get("summary", ""),
            previous_base_commit=git.get("base_commit"),
            session_id=session_id,
            reuse_worktree=not fresh and not pushed and not branch_gone,
            pushed_branch=pushed_branch,
            # For `retry_start`: what the continued branch holds. Never sent to a Worker.
            previous_head=str(git.get("head_commit") or "")[:40],
            previous_files=(git.get("diff_stats") or {}).get("files_changed"),
        )
        if merge_conflict and pushed and git.get("head_commit"):
            context["merge_base_update"] = {"from_branch": branch, "from_commit": git["head_commit"]}
        elif not merge_conflict and not pushed and not fresh and not branch_gone and resume_from_attempt is None:
            # A failed or expired continuation still needs both parents on its next attempt.
            pending_merge = (self.storage.loads(task["retry_context_json"]) or {}).get("merge_base_update")
            if pending_merge and conn.execute(
                "SELECT 1 FROM leases WHERE task_id = ? AND worktree_branch = ? AND branch_deleted_at IS NOT NULL",
                (task["task_id"], pending_merge.get("from_branch")),
            ).fetchone():
                pending_merge = None  # B107 ③: that branch was cleaned up; there is nothing left to merge
            if pending_merge:
                context.update(merge_base_update=pending_merge, reuse_worktree=False)
        return context

    def _merge_conflict_payload_in_tx(self, conn: Connection, task_id: str) -> dict[str, Any]:
        # Both direct acceptance and merge checks emit the conflict paths in this event.
        event = conn.execute(
            """
            SELECT event_json FROM events
            WHERE task_id = ? AND event_type = 'task.merge_conflict'
            ORDER BY seq DESC LIMIT 1
            """,
            (task_id,),
        ).fetchone()
        return self.storage.loads(event["event_json"])["payload"] if event else {}

    def _merge_conflict_retry_context_in_tx(
        self, conn: Connection, task: Row, *, feedback: str, fresh: bool, result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if result is None:
            result = self._merge_conflict_payload_in_tx(conn, task["task_id"])
        paths = result.get("conflict_files", [])
        details = ["Files reported by the previous merge:", *[f"- {path!r}" for path in paths[:20]]] if paths else []
        if result.get("failed_checks"):
            names = ", ".join(str(check["name"]) for check in result["failed_checks"][:5])
            details.append(f"Post-merge verification failed: {names}")
        context = {} if fresh else self._retry_context_in_tx(
            conn, task, feedback=feedback, merge_conflict=True,
        )
        if "merge_base_update" in context:
            context["feedback"] = "\n\n".join(filter(None, (
                MERGE_PREVIOUS_NOTE, "\n".join(details), feedback or context["feedback"],
            )))[:RETRY_FEEDBACK_LIMIT]
            return context
        explored = self._exploration_merge_in_tx(conn, task)
        if explored:
            # F69: a redo on the integration head would lose the exploration this task continues; merge it in first.
            return {"merge_base_update": explored, "reuse_worktree": False, "feedback": "\n\n".join(filter(None, (
                MERGE_EXPLORED_NOTE,
                "\n".join(details), feedback,
            )))[:RETRY_FEEDBACK_LIMIT]}
        return {"feedback": "\n\n".join(filter(None, (
            "\n".join(details), feedback or REDO_ON_INTEGRATION_NOTE,
        )))[:RETRY_FEEDBACK_LIMIT]}

    def _exploration_merge_in_tx(self, conn: Connection, task: Row) -> dict[str, str] | None:
        """The accepted exploration a `base_from_task` task continues, as a `merge_base_update`, while its branch
        is still there; None for other tasks."""
        base_id = (self.storage.loads(task["spec_json"]) or {}).get("base_from_task")
        if not base_id:
            return None
        row = conn.execute(
            "SELECT json_extract(a.report_json, '$.git.branch') AS branch, "
            "json_extract(a.report_json, '$.git.head_commit') AS head FROM attempts a "
            "WHERE a.project_id = ? AND a.task_id = ? AND a.report_json IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM leases l WHERE l.task_id = a.task_id "
            "AND l.worktree_branch = json_extract(a.report_json, '$.git.branch') AND l.branch_deleted_at IS NOT NULL) "
            "ORDER BY a.attempt_no DESC LIMIT 1",
            (task["project_id"], base_id),
        ).fetchone()
        if not row or not row["branch"] or not row["head"]:
            return None
        return {"from_branch": row["branch"], "from_commit": row["head"]}

    @staticmethod
    def _retry_failure_feedback(spec: dict[str, Any], report: dict[str, Any], status: str) -> str:
        digest = _report_digest(report, [])
        text = [f"Previous attempt status: {status}"]
        if status == "TIMED_OUT":
            if must_stay_clean(spec):
                text.append(TIMED_OUT_NOTE)
            else:
                pushed = (report.get("git") or {}).get("pushed")
                text.append(TIMED_OUT_PUSHED_NOTE if pushed else TIMED_OUT_LOCAL_NOTE)
        if digest["summary"]:
            text.append(digest["summary"])
        results = {result["name"]: result for result in report.get("verification_results", [])}
        required = dict.fromkeys(
            command["name"] for command in spec.get("verification", {}).get("commands", [])
            if command["required"]
        )
        required.update(dict.fromkeys(name for name, result in results.items() if result["required"]))
        failures = []
        for name in required:
            result = results.get(name)
            if result is None:
                failures.append(f"- {name[:64]}: no result")
            elif not result.get("skipped") and not (result["passed"] and result["exit_code"] == 0):
                tail = result["output_tail"].strip()[-260:]
                failures.append(f"- {name[:64]} (exit {result['exit_code']})" + (f": {tail}" if tail else ""))
            if len(failures) == 5:
                break
        if failures:
            text.extend(["Required verification failures:", *failures])
        skipped = [name[:64] for name, result in results.items() if result.get("skipped")]
        if skipped:
            text.extend(["Verification checks not run:", *(f"- {name}" for name in skipped[:5])])
        findings = []
        for finding in digest.get("hygiene_findings", [])[:5]:
            rule = finding.get("rule") or finding.get("reason")
            if not rule:
                rule = "file_size" if "size_bytes" in finding else "diff_size"
            location = finding.get("path", "")[:96]
            if "line" in finding:
                location = f"{location}:{finding['line']}"
            findings.append(f"- {location + ': ' if location else ''}{rule}")
        if findings:
            text.extend(["Hygiene findings:", *findings])
        elif not all(report.get("hygiene_checks", {}).get(key, True) for key in (
            "path_policy_passed", "secret_scan_passed", "diff_size_passed",
        )):
            text.append("Hygiene checks failed.")
        if digest["blockers"]:
            text.extend(["Blockers:", *[f"- {blocker}" for blocker in digest["blockers"]]])
        return "\n".join(text)[:RETRY_FEEDBACK_LIMIT]

    def _apply_retry_context(
        self, spec: dict[str, Any], retry: dict[str, Any], node_id: str,
    ) -> dict[str, Any]:
        if retry.get("preserve_resume_context"):
            # A review retry can already carry its continuation in the stored TaskSpec.
            ctx = spec.setdefault("context_pack", {})
            if "feedback" in retry:
                ctx["followup_prompt"] = retry["feedback"]
                ctx["previous_attempt_feedback"] = retry["feedback"]
            if must_stay_clean(spec):
                # The revision may be what made it so: the stored continuation can still name a branch.
                ctx.pop("resume_from_branch", None)
                for key, limit in (("followup_prompt", 5800), ("previous_attempt_feedback", 3800)):
                    if ctx.get(key):
                        ctx[key] = _followup_text(spec, ctx[key])[:limit]
            return {"spec_amended": True} if retry.get("spec_amended") else {}

        previous = retry.get("previous_attempt", {})
        same_location = (
            previous.get("node_id") == node_id and previous.get("agent") == spec["target_agent"]
        )
        pushed_branch = retry.get("pushed_branch")
        # B182: judged by the spec as it is now; the operator may have amended it since the last attempt.
        clean = must_stay_clean(spec)
        merge_base_update = None if clean else retry.get("merge_base_update")
        previous_base = retry.get("previous_base_commit")
        self._apply_resume_context(
            spec,
            {
                "agent_id": previous.get("agent"),
                "session_id": retry.get("session_id") if same_location else None,
                "summary": retry.get("previous_summary"),
                "git": {"pushed": bool(pushed_branch) and not merge_base_update, "branch": pushed_branch},
            },
            target_agent=spec["target_agent"], message=retry["feedback"],
        )
        task_context = {
            "previous_attempt": previous or None,
            "reuse_worktree": (
                same_location and spec["sandbox_mode"] == "workspace-write" and not clean
                and retry.get("reuse_worktree", False)
                and bool(previous_base) and previous_base == spec.get("base_commit")
            ),
        }
        if retry.get("spec_amended"):
            task_context["spec_amended"] = True
        if merge_base_update:
            task_context["merge_base_update"] = merge_base_update
        return task_context

    def _repeated_worker_exception_in_tx(self, conn: Connection, task: Row, report: dict[str, Any]) -> str | None:
        """The signature when this report and the task's previous attempt both died on the same Worker exception.

        A Worker bug fails every re-dispatch the same way (B78/B79); requeueing only burns executor runs.
        """
        signature = worker_exception_signature(report)
        if signature is None:
            return None
        previous = conn.execute(
            "SELECT report_json FROM attempts WHERE task_id = ? AND attempt_no < ? AND report_json IS NOT NULL "
            "ORDER BY attempt_no DESC LIMIT 1",
            (task["task_id"], report["attempt_no"]),
        ).fetchone()
        previous_report = self.storage.loads(previous["report_json"], {}) if previous else None
        return signature if worker_exception_signature(previous_report) == signature else None

    def _hold_repeated_worker_exception_in_tx(
        self, conn: Connection, task: Row, report: dict[str, Any], signature: str, now_iso: str,
        events: list[dict[str, Any]],
    ) -> None:
        """Stop auto-requeue and hand the task to the Brain (NEEDS_DECISION) instead of another retry."""
        conn.execute(
            "UPDATE tasks SET status = 'NEEDS_DECISION', current_lease_id = NULL, not_before = NULL, updated_at = ? "
            "WHERE task_id = ?",
            (now_iso, task["task_id"]),
        )
        events.append(self._emit_event(
            conn=conn, event_type="task.needs_decision", severity="WARN",
            project_id=task["project_id"], run_id=task["run_id"], task_id=task["task_id"],
            attempt_no=report["attempt_no"], actor_kind="local_worker", actor_id=report["agent_id"],
            summary=(
                f"Task '{task['task_id']}' failed twice in a row inside the Worker ({signature}); not retried "
                "automatically. Fix the Worker or its environment, then send the task back or cancel it."
            )[:500],
            payload={
                "reason": "repeated_worker_exception",
                "worker_exception": signature,
                "branch": report["git"]["branch"],
                "head_commit": report["git"]["head_commit"],
                "digest": _report_digest(report, []),
            },
        ))

    def _record_executor_result_in_tx(
        self, conn: Connection, task: Row, lease: Row, report: dict[str, Any], now: str,
        events: list[dict[str, Any]],
    ) -> None:
        node_id, agent_id = lease["node_id"], lease["agent_id"]
        if report["status"] != "FAILED_ENVIRONMENT":
            conn.execute(
                "UPDATE executor_recovery SET consecutive_failures = 0 WHERE node_id = ? AND agent_id = ?",
                (node_id, agent_id),
            )
            return

        if report.get("retry_not_before") or _USAGE_LIMIT_SUMMARY_RE.fullmatch(report["summary"].strip()):
            # Quota backoff handles these reports without changing the executor's failure streak.
            return

        failure = report.get("environment_failure")
        if failure:
            category, detail = failure["category"], failure["detail"]
        else:
            count = conn.execute(
                """
                INSERT INTO executor_recovery (node_id, agent_id, consecutive_failures) VALUES (?, ?, 1)
                ON CONFLICT(node_id, agent_id) DO UPDATE SET consecutive_failures = consecutive_failures + 1
                RETURNING consecutive_failures
                """,
                (node_id, agent_id),
            ).fetchone()[0]
            if count < 3:
                return
            category = "repeated_environment_failure"
            last_error = " ".join(report["summary"].split())[:160]
            detail = "Three consecutive environment failures." + (f" Latest: {last_error}" if last_error else "")

        paused = conn.execute(
            """
            INSERT INTO executor_recovery (node_id, agent_id, paused_at, paused_reason) VALUES (?, ?, ?, ?)
            ON CONFLICT(node_id, agent_id) DO UPDATE SET
                paused_at = excluded.paused_at, paused_reason = excluded.paused_reason
            WHERE executor_recovery.paused_at IS NULL
            """,
            (node_id, agent_id, now, detail),
        )
        if paused.rowcount:
            events.append(self._emit_event(
                conn=conn, event_type="executor.paused", severity="WARN", project_id=task["project_id"],
                run_id=task["run_id"], task_id=task["task_id"], attempt_no=task["attempt_no"],
                actor_kind="broker", actor_id=node_id,
                summary=f"Executor '{agent_id}' paused on '{node_id}': {detail}",
                payload={"node_id": node_id, "agent_id": agent_id, "category": category,
                         "detail": detail, "task_id": task["task_id"]},
            ))

    def _hold_deterministic_environment_failure_in_tx(
        self, conn: Connection, task: Row, report: dict[str, Any], now: str, events: list[dict[str, Any]],
    ) -> None:
        detail = report["environment_failure"]["detail"]
        self._refund_environment_attempt_in_tx(conn, task)
        conn.execute(
            "UPDATE tasks SET status = 'NEEDS_DECISION', current_lease_id = NULL, not_before = NULL, updated_at = ? "
            "WHERE task_id = ?",
            (now, task["task_id"]),
        )
        events.append(self._emit_event(
            conn=conn, event_type="task.needs_decision", severity="WARN",
            project_id=task["project_id"], run_id=task["run_id"], task_id=task["task_id"],
            attempt_no=task["attempt_no"], actor_kind="local_worker", actor_id=report["agent_id"],
            summary=f"Task '{task['task_id']}' needs reassignment: {detail}",
            payload={"reason": "environment_deterministic", "detail": detail},
        ))

    @staticmethod
    def _refund_environment_attempt_in_tx(conn: Connection, task: Row) -> None:
        # A lease carried over at budget reset only refunds the old segment.
        conn.execute(
            """
            UPDATE runs SET total_attempts = total_attempts - 1,
                attempt_budget_baseline = attempt_budget_baseline - (
                    SELECT outside_attempt_budget FROM leases WHERE lease_id = ?
                )
            WHERE run_id = ?
            """,
            (task["current_lease_id"], task["run_id"]),
        )

    def _retry_environment_in_tx(
        self, conn: Connection, task: Row, guardrails: dict, now_iso: str, now_ts: float,
        events: list[dict[str, Any]], *, reason: str, actor_kind: str, actor_id: str,
        retry_not_before: str | None = None, wait: bool = True,
    ) -> int:
        """`wait=False`: no delay before the next attempt, for a failure that already keeps the executor from claiming."""
        retry_count = task["environment_retries"]
        cap = guardrails.get("max_environment_retries", 5)
        next_attempt = task["attempt_no"] + 1
        can_retry = retry_count < cap
        not_before = now_ts + min(60 * 2 ** min(retry_count, 4), 900) if can_retry and wait else None
        quota_reset_ts = _parse_utc_ts(retry_not_before)
        if not_before is not None and quota_reset_ts is not None:
            # The executor ran out of quota (B18): retrying before the provider's reset only burns attempts.
            not_before = max(not_before, min(quota_reset_ts + 60, now_ts + QUOTA_WAIT_CAP_SEC))
        retry_context = self._retry_context_in_tx(conn, task, failure_status="FAILED_ENVIRONMENT")
        if not retry_context.get("previous_summary"):
            retry_context["feedback"] = f"{retry_context['feedback']}\n{reason}"[:RETRY_FEEDBACK_LIMIT]
        conn.execute(
            """
            UPDATE tasks
            SET status = 'QUEUED', attempt_no = ?, max_retries = max_retries + 1,
                environment_retries = ?, not_before = ?, current_lease_id = NULL, updated_at = ?, retry_context_json = ?
            WHERE task_id = ?
            """,
            (next_attempt, retry_count + int(can_retry), not_before, now_iso,
             self.storage.dumps(retry_context), task["task_id"]),
        )
        self._refund_environment_attempt_in_tx(conn, task)
        event_fields = {
            "project_id": task["project_id"],
            "run_id": task["run_id"],
            "task_id": task["task_id"],
            "attempt_no": task["attempt_no"],
        }
        if can_retry:
            events.append(self._emit_event(
                conn=conn, event_type="task.environment_retry", severity="INFO", **event_fields,
                actor_kind=actor_kind, actor_id=actor_id,
                summary=f"Task '{task['task_id']}' will retry after an environment interruption",
                payload={
                    "reason": reason, "environment_retries": retry_count + 1, "not_before": not_before,
                    **({"quota_reset_at": retry_not_before} if quota_reset_ts is not None else {}),
                },
            ))
        else:
            pause_reason = (
                f"Task '{task['task_id']}' reached its environment retry limit ({cap}). "
                f"{reason} Restore the executor or Worker environment, then resume the run."
            )
            paused = conn.execute(
                "UPDATE runs SET status = 'PAUSED_ENVIRONMENT', paused_reason = ? WHERE run_id = ? AND status = 'ACTIVE'",
                (pause_reason, task["run_id"]),
            )
            if paused.rowcount:
                events.append(self._emit_event(
                    conn=conn, event_type="run.paused_environment", severity="WARN", **event_fields,
                    actor_kind="broker", actor_id="environment-recovery",
                    summary=pause_reason[:500], payload={"reason": reason, "max_environment_retries": cap},
                ))
        return next_attempt

    def _record_failure_in_tx(
        self, conn: Connection, task: Row, guardrails: dict, now_iso: str,
        events: list[dict[str, Any]], *, failure_status: str, actor_kind: str, actor_id: str,
        gate_failures: list[str] | None = None, digest: dict[str, Any] | None = None, may_retry: bool = True,
    ) -> tuple[str, int]:
        run_id = task["run_id"]
        project_id = task["project_id"]
        conn.execute("UPDATE runs SET consecutive_failures = consecutive_failures + 1 WHERE run_id = ?", (run_id,))
        run = conn.execute("SELECT consecutive_failures, status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        failures = run["consecutive_failures"]
        conn.execute("UPDATE projects SET consecutive_failures = ? WHERE project_id = ?", (failures, project_id))

        attempt_no = task["attempt_no"]
        retry = may_retry and _budgeted_attempt_no(conn, task["task_id"], attempt_no) < task["max_retries"]
        new_status = "QUEUED" if retry else "FAILED_EXHAUSTED"
        next_attempt = attempt_no + int(retry)
        retry_context = self._retry_context_in_tx(conn, task, failure_status=failure_status) if retry else None
        conn.execute(
            """
            UPDATE tasks SET status = ?, attempt_no = ?, current_lease_id = NULL, not_before = NULL,
                updated_at = ?, retry_context_json = ? WHERE task_id = ?
            """,
            (new_status, next_attempt, now_iso,
             self.storage.dumps(retry_context) if retry_context else task["retry_context_json"], task["task_id"]),
        )
        checks = f"; gate: {'; '.join(gate_failures)}" if gate_failures else ""
        summary = f"Task '{task['task_id']}' attempt #{attempt_no} failed ({failure_status}) -> {new_status}"
        payload: dict[str, Any] = {"report_status": failure_status}
        if digest is not None:
            payload.update(gate_failures=gate_failures, digest=digest)
        events.append(self._emit_event(
            conn=conn, event_type="task.failed_retryable" if retry else "task.failed_exhausted", severity="WARN",
            project_id=project_id, run_id=run_id, task_id=task["task_id"], attempt_no=attempt_no,
            actor_kind=actor_kind, actor_id=actor_id, summary=(summary + checks)[:500], payload=payload,
        ))

        threshold = guardrails.get("max_consecutive_failures", 3)
        if failures >= threshold and run["status"] != "PAUSED_CIRCUIT_OPEN":
            self._trip_circuit_in_tx(
                conn, project_id, run_id, f"Consecutive failures reached threshold ({failures}/{threshold})", events,
            )
        return new_status, next_attempt

    def _trip_circuit_in_tx(
        self,
        conn,
        project_id: str,
        run_id: str,
        reason: str,
        events: list[dict[str, Any]],
        *,
        actor_kind: str = "broker",
        actor_id: str = "circuit-breaker",
    ) -> None:
        conn.execute(
            "UPDATE projects SET circuit_state = 'OPEN', updated_at = ? WHERE project_id = ?",
            (utc_now_iso(), project_id),
        )
        self._cancel_run_checks_in_tx(conn, run_id)
        conn.execute(
            "UPDATE runs SET status = 'PAUSED_CIRCUIT_OPEN', paused_reason = ? WHERE run_id = ?",
            (reason, run_id),
        )
        events.append(
            self._emit_event(
                conn=conn,
                event_type="run.paused_circuit_open",
                severity="CRITICAL",
                project_id=project_id,
                run_id=run_id,
                actor_kind=actor_kind,
                actor_id=actor_id,
                summary=f"Circuit breaker OPEN for '{project_id}': {reason}",
                payload={"reason": reason},
            )
        )

    @staticmethod
    def run_deadline(run: Any, project_config: dict[str, Any]) -> float | None:
        """When an open run reaches its duration limit; the clock starts at its start or its last resume."""
        limit = int((project_config.get("guardrails") or {}).get("max_run_duration_sec") or DEFAULT_MAX_RUN_DURATION_SEC)
        start = _parse_utc_ts(run["budget_started_at"] or run["started_at"])
        return None if start is None else start + limit

    def reap_overdue_runs(self, *, now_ts: float | None = None) -> list[str]:
        """Pause open runs that outlived their project's max_run_duration_sec (B58, invariant 7).

        The clock starts at the run's start, or at its last resume. Pausing only stops new claims: tasks already
        leased keep running and may still report. Returns the run ids that were paused.
        """
        now = time.time() if now_ts is None else now_ts
        events: dict[str, list[dict[str, Any]]] = {}
        paused: list[str] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT r.run_id, r.project_id, r.budget_started_at, r.started_at, p.config_json
                FROM runs r JOIN projects p ON p.project_id = r.project_id
                WHERE r.status IN ('ACTIVE', 'PLANNING')
                """
            ).fetchall()
            for row in rows:
                config = self.storage.loads(row["config_json"], {}) or {}
                deadline = self.run_deadline(row, config)
                if deadline is None or now <= deadline:
                    continue
                limit = int((config.get("guardrails") or {}).get("max_run_duration_sec") or DEFAULT_MAX_RUN_DURATION_SEC)
                hours = limit / 3600
                self._trip_circuit_in_tx(
                    conn, row["project_id"], row["run_id"],
                    f"Run exceeded its duration limit ({hours:g} h, guardrails.max_run_duration_sec={limit}); "
                    "tasks already running may finish, no new tasks start. Resume the run to give it another period.",
                    events.setdefault(row["project_id"], []),
                )
                paused.append(row["run_id"])
        for project_id, project_events in events.items():
            self._broadcast_events(project_events, project_id)
        return paused

    def trip_circuit_breaker(
        self, *, project_id: str, run_id: str, reason: str, actor_id: str = "operator", brain_id: str | None = None,
    ) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_brain_run_owner(conn, project_id, brain_id, run_id=run_id)
            self._trip_circuit_in_tx(
                conn, project_id, run_id, reason, events,
                actor_kind="claude_brain" if brain_id is not None else "human", actor_id=brain_id or actor_id,
            )
        self._broadcast_events(events, project_id)
        return {"circuit_state": "OPEN", "reason": reason}

    def resume_run(
        self, *, project_id: str, run_id: str, reset_counters: bool = True, note: str = "",
        brain_id: str | None = None,
    ) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        now = utc_now_iso()
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_brain_run_owner(conn, project_id, brain_id, run_id=run_id)
            run = conn.execute(
                "SELECT status, total_attempts - attempt_budget_baseline AS attempt_budget_used "
                "FROM runs WHERE run_id = ? AND project_id = ?",
                (run_id, project_id),
            ).fetchone()
            if not run:
                raise ValueError(f"Run '{run_id}' not found")
            if run["status"] == "COMPLETED":
                # Reopening a finished run leaves it ACTIVE with nothing to run (B19); retry a task instead.
                raise StateConflictError(tr("run.resume_completed", run_id=run_id))
            if reset_counters:
                conn.execute(
                    "UPDATE leases SET outside_attempt_budget = 1 WHERE lease_id IN "
                    "(SELECT current_lease_id FROM tasks WHERE run_id = ? AND current_lease_id IS NOT NULL)",
                    (run_id,),
                )
                conn.execute(
                    "UPDATE tasks SET environment_retries = 0 WHERE run_id = ? AND project_id = ?",
                    (run_id, project_id),
                )
                conn.execute(
                    "UPDATE projects SET circuit_state = 'CLOSED', consecutive_failures = 0, updated_at = ? WHERE project_id = ?",
                    (now, project_id),
                )
                conn.execute(
                    "UPDATE runs SET status = 'ACTIVE', consecutive_failures = 0, paused_reason = NULL, "
                    "budget_started_at = ?, attempt_budget_baseline = total_attempts WHERE run_id = ?",
                    (now, run_id),
                )
                conn.execute("UPDATE run_checks SET counts_toward_bound = 0 WHERE run_id = ?", (run_id,))
            else:
                conn.execute("UPDATE projects SET circuit_state = 'CLOSED', updated_at = ? WHERE project_id = ?", (now, project_id))
                conn.execute(
                    "UPDATE runs SET status = 'ACTIVE', paused_reason = NULL, budget_started_at = ? WHERE run_id = ?",
                    (now, run_id),
                )
            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="run.resumed",
                    severity="INFO",
                    project_id=project_id,
                    run_id=run_id,
                    actor_kind="claude_brain" if brain_id is not None else "human",
                    actor_id=brain_id or "operator",
                    summary=f"Run '{run_id}' resumed by {brain_id or 'operator'}" + (f": {note}" if note else ""),
                    payload={"reset_counters": reset_counters},
                )
            )
            self._resettle_resumed_run_in_tx(conn, project_id=project_id, run_id=run_id, events=events)
            run_status = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()["status"]
        self._broadcast_events(events, project_id)
        return {
            "circuit_state": "CLOSED",
            "run_status": run_status,
            "attempt_budget_used": 0 if reset_counters else run["attempt_budget_used"],
        }

    def retry_failed_task(
        self,
        *,
        project_id: str,
        task_id: str,
        next_target_agent: str | None = None,
        note: str = "",
        resume_from_attempt: int | None = None,
        feedback: str | None = None,
        fresh: bool = False,
        spec_patch: dict[str, Any] | None = None,
        actor_id: str = "studio",
        brain_id: str | None = None,
        from_base: bool = False,
        permission_level: str | None = None,
        granted: bool = False,
        accept_gaps: bool = False,
    ) -> dict[str, Any]:
        """Re-queue a stopped task or amend an unclaimed task in place.

        Where the next attempt starts (B163): by default it continues the last attempt's pushed branch and, on the
        same machine, its session. `fresh` drops the session and keeps the code. `from_base` drops both: a new
        worktree at the task's base commit (after a merge conflict: at the integration head), the earlier branch
        left in place. The result's `start` says which. A task the operator undid (F85) always starts at the
        integration head: git knows its earlier commits, and a merge would leave them out.

        `permission_level` changes what the task may do from here on; without it the task keeps its level. `granted`
        and `accept_gaps` are the operator's own words, as in `submit_task_dag`.
        """
        if not isinstance(fresh, bool):
            raise ValueError("fresh must be a boolean")
        if not isinstance(from_base, bool):
            raise ValueError("from_base must be a boolean")
        if from_base and resume_from_attempt is not None:
            raise ValueError("from_base=true redoes the task from its base; it cannot also continue resume_from_attempt")
        message = feedback if feedback is not None else note
        if not isinstance(message, str):
            raise ValueError("feedback must be text")
        if resume_from_attempt is not None and (type(resume_from_attempt) is not int or resume_from_attempt < 1):
            raise ValueError("resume_from_attempt must be a positive integer")
        said = message = message.strip()[:RETRY_FEEDBACK_LIMIT]
        undone = False
        now = utc_now_iso()
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_brain_run_owner(conn, project_id, brain_id, task_id=task_id)
            task = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ? AND project_id = ?", (task_id, project_id),
            ).fetchone()
            if not task:
                raise ValueError(f"Task '{task_id}' not found")
            status = task["status"]
            if task["dag_approval_required"]:
                raise StateConflictError(f"Task '{task_id}' requires DAG approval before it can be retried")
            in_place = status in ("QUEUED", "BLOCKED_DEPS")
            conflict = status == "MERGE_CONFLICT"
            if in_place:
                if task["current_lease_id"] is not None or not self._attempt_is_unclaimed_in_tx(conn, task):
                    raise StateConflictError(f"Task '{task_id}' current attempt has already been claimed")
                if resume_from_attempt is not None or fresh or from_base:
                    raise ValueError(
                        "In-place revision of an unclaimed task does not support resume_from_attempt, fresh=true "
                        "or from_base=true"
                    )
                if (
                    spec_patch is None
                    and (not next_target_agent or next_target_agent == task["target_agent"])
                    and not (feedback or "").strip()
                    and not (note if isinstance(note, str) else "").strip()
                    and permission_level is None
                ):
                    raise StateConflictError(
                        f"Task '{task_id}' is still {status} and has not been claimed; nothing to retry. "
                        "Pass next_target_agent, spec_patch, permission_level or feedback to revise it in place"
                    )
            elif status not in ("NEEDS_DECISION", "CANCELLED", "MERGE_CONFLICT") and not status.startswith("FAILED_"):
                raise StateConflictError(f"Task '{task_id}' cannot be retried while in status '{status}'")
            undone_attempt = self.undone_attempt(task)
            if resume_from_attempt is not None and resume_from_attempt <= undone_attempt:
                raise StateConflictError(tr("undo.redo_from_base"))
            undone = status == "CANCELLED" and task["attempt_no"] == undone_attempt
            if undone:
                if brain_id is not None:
                    raise StateConflictError(tr("undo.operator_only", task_id=task_id))
                from_base = True
                message = f"{UNDONE_NOTE}\n\n{message}".strip()[:RETRY_FEEDBACK_LIMIT]

            next_attempt = task["attempt_no"] if in_place else self._next_manual_attempt_in_tx(conn, task)
            new_max_retries = int(task["max_retries"])
            if not in_place:
                new_max_retries = max(new_max_retries, _budgeted_attempt_no(conn, task_id, next_attempt))
            spec = self.storage.loads(task["spec_json"])
            if undone:
                spec.pop("base_from_task", None)  # the exploration it went on from was merged, and taken out, with it
            if next_target_agent:
                spec["target_agent"] = next_target_agent
            policy = self.get_topology_policy(project_id) or {}
            self._require_brain_dispatch(project_id, spec["target_agent"], brain_id, policy)
            self._require_run_agent_in_tx(conn, task["run_id"], spec["target_agent"], brain_id)
            level_change = None
            if permission_level is not None:
                level_change = self._change_level_in_tx(conn, task, spec, permission_level, granted=granted)
            target_changed = spec["target_agent"] != task["target_agent"]
            feedback_changed = feedback is not None or bool(message)
            update_conflict_base = conflict and (resume_from_attempt is None or fresh)
            restart_attempt = task["restart_attempt"]
            start: dict[str, Any] | None = None
            if in_place:
                retry_context = self.storage.loads(task["retry_context_json"]) or {}
                if not retry_context and (feedback_changed or spec_patch is not None):
                    retry_context["preserve_resume_context"] = True
                if feedback_changed:
                    retry_context["feedback"] = message
                if target_changed:
                    spec.get("context_pack", {}).pop("resume_session_id", None)
            else:
                spec.pop("reasoning_effort", None)  # F72: a retry runs with the card's own effort
                retry_context = (
                    self._merge_conflict_retry_context_in_tx(conn, task, feedback=message, fresh=fresh or from_base)
                    if update_conflict_base
                    else self._retry_context_in_tx(
                        conn, task, feedback=message, fresh=fresh or conflict, resume_from_attempt=resume_from_attempt,
                        from_base=from_base,
                    )
                )
                if from_base or (update_conflict_base and fresh):  # both give up the earlier attempts' code
                    restart_attempt = next_attempt
                elif resume_from_attempt is not None and restart_attempt and resume_from_attempt < restart_attempt:
                    restart_attempt = resume_from_attempt  # a given-up attempt named on purpose is taken up again
                if conflict and not update_conflict_base and not retry_context["previous_attempt"]["pushed"]:
                    raise StateConflictError(f"Task '{task_id}' attempt #{resume_from_attempt} has no pushed branch")

                # Tasks dispatched before U5 carry a topology copy in the summary; drop it, the claim attaches the
                # current one. Amendments after it are kept.
                obj = spec["objective"]
                base_summary, topology_heading, previous_topology = obj["summary"].partition(TOPOLOGY_HEADING)
                if topology_heading:
                    _, amendment_heading, amendments = previous_topology.partition(AMENDMENT_HEADING)
                    obj["summary"] = base_summary + amendment_heading + amendments

            actor = {
                "actor_kind": "claude_brain" if brain_id is not None else "human",
                "actor_id": brain_id or actor_id,
            }
            if spec_patch is not None:
                self._amend_task_spec(spec, spec_patch, now)
            self._check_recovery_verification_in_tx(conn, spec)
            if spec_patch is not None:
                retry_context["spec_amended"] = True
            if not in_place:
                # After the amendment, which may decide what the next attempt starts from (B182).
                previous_node = (retry_context.get("previous_attempt") or {}).get("node_id", "")
                self._apply_retry_context(spec, retry_context, previous_node)
            if in_place:
                if target_changed and brain_id is None:
                    # A Brain's delegate edge identifies its target. Operator reassignment has no such edge.
                    target = spec["target_agent"]
                    if (
                        target not in (policy.get("agent_access") or {})
                        and not conn.execute(
                            "SELECT 1 FROM node_executor_configs WHERE agent_id = ? LIMIT 1", (target,),
                        ).fetchone()
                        and not any(
                            executor["agent_id"] == target
                            for worker in self.list_workers(include_offline=True)
                            for executor in worker["executors"]
                        )
                    ):
                        raise StateConflictError(
                            f"Task '{task_id}' in status '{status}' cannot be reassigned to unknown Agent '{target}'"
                        )
                dispatcher = (brain_id or "operator") if target_changed else task["dispatcher"]
                updated = conn.execute(
                    """
                    UPDATE tasks SET permission_granted = CASE WHEN target_agent = ? THEN permission_granted END,
                        target_agent = ?, dispatcher = ?, spec_json = ?, updated_at = ?, retry_context_json = ?,
                        not_before = CASE WHEN ? THEN NULL ELSE not_before END
                    WHERE task_id = ? AND status = ? AND attempt_no = ? AND current_lease_id IS NULL
                    """,
                    (
                        spec["target_agent"], spec["target_agent"], dispatcher, self.storage.dumps(spec), now,
                        self.storage.dumps(retry_context) if retry_context else task["retry_context_json"],
                        target_changed,  # the wait was for the previous executor: its quota, its machine
                        task_id, status, next_attempt,
                    ),
                )
                if updated.rowcount == 0:
                    raise StateConflictError(f"Task '{task_id}' changed state before it could be revised")
            if (in_place and (target_changed or feedback_changed)) or spec_patch is not None:
                changes: dict[str, Any] = {}
                change_summary: list[str] = []
                if in_place:
                    changes["in_place"] = True
                    if target_changed:
                        changes["target_agent"] = {"from": task["target_agent"], "to": spec["target_agent"]}
                        change_summary.append(f"target changed from {task['target_agent']} to {spec['target_agent']}")
                    if feedback_changed:
                        changes["feedback"] = True
                        change_summary.append("feedback updated")
                if spec_patch and "objective_append" in spec_patch:
                    changes["objective_append"] = True
                    change_summary.append("objective appended")
                if spec_patch and "verification" in spec_patch:
                    changes["verification"] = {
                        "command_names": [command["name"] for command in spec["verification"]["commands"]],
                        **{key: value for key, value in spec["verification"].items() if key != "commands"},
                    }
                    names = ", ".join(changes["verification"]["command_names"])
                    change_summary.append(f"verification replaced ({names or 'no commands'})")
                events.append(self._emit_event(
                    conn=conn, event_type="task.spec_amended", severity="INFO", **actor,
                    project_id=project_id, run_id=task["run_id"], task_id=task_id, attempt_no=next_attempt,
                    summary=f"Task '{task_id}' spec amended for attempt #{next_attempt}: "
                    + (", ".join(change_summary) or "no changes"),
                    payload=changes,
                ))

            if not in_place:
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'QUEUED', attempt_no = ?, max_retries = ?, target_agent = ?, dispatcher = ?,
                        permission_granted = CASE WHEN target_agent = ? THEN permission_granted END,
                        current_lease_id = NULL, spec_json = ?, updated_at = ?, retry_context_json = ?, not_before = NULL,
                        base_commit = CASE WHEN ? THEN NULL ELSE base_commit END, restart_attempt = ?
                    WHERE task_id = ?
                    """,
                    (
                        next_attempt, new_max_retries, spec["target_agent"], brain_id or "operator", spec["target_agent"],
                        self.storage.dumps(spec), now, self.storage.dumps(retry_context), update_conflict_base or undone,
                        restart_attempt, task_id,
                    ),
                )
                start = retry_start(spec, retry_context, task["base_commit"], on_integration=update_conflict_base or undone)
                conn.execute(
                    "UPDATE projects SET circuit_state = 'CLOSED', consecutive_failures = 0, updated_at = ? WHERE project_id = ?",
                    (now, project_id),
                )
                self._check_turn_scope_in_tx(conn, brain_id, task["run_id"])
                self._check_run_reopen_in_tx(
                    conn, task["run_id"], brain_id=brain_id, recovering=task["status"] == "FAILED_EXHAUSTED",
                )
                self._cancel_run_checks_in_tx(conn, task["run_id"])
                conn.execute(
                    "UPDATE runs SET status = 'ACTIVE', finished_at = NULL, consecutive_failures = 0, paused_reason = NULL WHERE run_id = ?",
                    (task["run_id"],),
                )
                events.append(
                    self._emit_event(
                        conn=conn,
                        event_type="task.created",
                        severity="INFO",
                        project_id=project_id,
                        run_id=task["run_id"],
                        task_id=task_id,
                        attempt_no=next_attempt,
                        **actor,
                        summary=f"Task '{task_id}' manually re-dispatched (attempt #{next_attempt}) -> {spec['target_agent']}",
                        payload={
                            "target_agent": spec["target_agent"],
                            "note": note[:300] if isinstance(note, str) else "",
                            "feedback": retry_context["feedback"],
                            "said": said,
                            "fresh": fresh,
                            "start": start,
                        },
                    )
                )
            if level_change:
                events.append(self._level_change_event_in_tx(conn, task, level_change, attempt_no=next_attempt, **actor))
            if permission_level is not None and granted:
                self._grant_level_in_tx(conn, task_id, permission_level)
            if accept_gaps:
                self._accept_dispatch_in_tx(conn, spec, task["project_id"])
        self._broadcast_events(events, project_id)
        if not in_place or target_changed or permission_level is not None or accept_gaps:
            self._notify_workers_of_queued([task_id])
        waiting = self.permission_waiting(task_id)
        return {
            "task_id": task_id,
            "new_attempt_no": next_attempt,
            "max_retries": new_max_retries,
            "status": status if in_place else "QUEUED",
            "target_agent": spec["target_agent"],
            **({"in_place": True, "attempt_no": next_attempt} if in_place else {}),
            **({"start": start} if start else {}),
            **({"waiting": waiting} if waiting else {}),
        }

    @staticmethod
    def _amend_task_spec(spec: dict[str, Any], patch: dict[str, Any], now: str) -> None:
        if not isinstance(patch, dict) or not patch or patch.keys() - {"objective_append", "verification"}:
            raise ValueError("spec_patch must contain objective_append, verification, or both")
        if "objective_append" in patch:
            appendix = patch["objective_append"]
            if not isinstance(appendix, str) or not appendix.strip():
                raise ValueError("objective_append must be non-empty text")
            appendix = f"{AMENDMENT_HEADING}{now[:10]})\n{appendix.strip()}"
            summary = spec["objective"]["summary"]
            base, topology_heading, remainder = summary.partition(TOPOLOGY_HEADING)
            if topology_heading:
                compiled, amendment_heading, amendments = remainder.partition(AMENDMENT_HEADING)
                budget = OBJECTIVE_LIMIT - len(base + topology_heading + amendment_heading + amendments + appendix)
                topology = topology_heading + compiled[:budget] if budget > 0 else ""
                summary = base + topology + amendment_heading + amendments
            spec["objective"]["summary"] = summary + appendix
        if "verification" in patch:
            verification = patch["verification"]
            if not isinstance(verification, dict):
                raise ValueError("spec_patch.verification must be an object")
            spec["verification"] = dict(verification)

    def _keep_in_request(self, spec: dict[str, Any], message: str, now: str) -> bool:
        """What the operator asks of a task under way belongs to the task, not to one attempt: a later attempt works from
        the request, and the planner reviews against it. False when it no longer fits; the next attempt still gets it."""
        kept = {**spec, "objective": dict(spec["objective"])}
        self._amend_task_spec(kept, {"objective_append": message}, now)
        if len(kept["objective"]["summary"]) > OBJECTIVE_LIMIT:
            return False
        spec["objective"] = kept["objective"]
        return True

    def _close_task_in_tx(
        self, conn: Connection, *, project_id: str, task_id: str, status: str, now: str,
        reopen: tuple[str, ...] = (),
    ) -> tuple[Row, str | None]:
        task = conn.execute(
            "SELECT * FROM tasks WHERE task_id = ? AND project_id = ?", (task_id, project_id),
        ).fetchone()
        if not task:
            raise ValueError(f"Task '{task_id}' not found")
        prev = task["status"]
        if prev in TERMINAL_TASK_STATUSES and prev not in reopen:
            raise StateConflictError(f"Task '{task_id}' is already {prev} and cannot be changed to {status}")

        updated = conn.execute(
            """
            UPDATE tasks SET status = ?, current_lease_id = NULL, updated_at = ?
            WHERE task_id = ? AND status = ? AND attempt_no = ? AND current_lease_id IS ?
            """,
            (status, now, task_id, prev, task["attempt_no"], task["current_lease_id"]),
        )
        if updated.rowcount == 0:
            raise StateConflictError(f"Task '{task_id}' changed state before it could be marked {status}")
        if prev == "MERGE_VERIFYING":
            self._cancel_merge_checks_in_tx(conn, task_id)

        conn.execute(
            """
            UPDATE attempts SET status = ?, finished_at = ?
            WHERE task_id = ? AND attempt_no = ? AND finished_at IS NULL
            """,
            (status, now, task_id, task["attempt_no"]),
        )
        lease_id = task["current_lease_id"]
        if lease_id is None:
            return task, None
        lease = conn.execute("SELECT node_id FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
        conn.execute("UPDATE leases SET status = 'CANCELLED' WHERE lease_id = ?", (lease_id,))
        return task, lease["node_id"] if lease else None

    def cancel_task(
        self, *, project_id: str, task_id: str, reason: str = "Cancelled by orchestrator", brain_id: str | None = None,
    ) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_brain_run_owner(conn, project_id, brain_id, task_id=task_id)
            now = utc_now_iso()
            task, target_node_id = self._close_task_in_tx(
                conn, project_id=project_id, task_id=task_id, status="CANCELLED", now=now,
            )
            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="task.cancelled",
                    severity="WARN",
                    project_id=project_id,
                    run_id=task["run_id"],
                    task_id=task_id,
                    actor_kind="claude_brain",
                    actor_id=brain_id or "operator",
                    summary=f"Task '{task_id}' cancelled: {reason}",
                )
            )
            # An authenticated Brain can only cancel tasks in its own run. Give it until its next
            # turn boundary to dispatch replacement tasks.
            if brain_id is None:
                self._complete_run_if_settled_in_tx(
                    conn,
                    project_id=project_id,
                    run_id=task["run_id"],
                    now=now,
                    events=events,
                    summary=f"Run '{task['run_id']}' closed after task cancellation",
                    payload={"cancelled_task_id": task_id},
                )
        self._broadcast_events(events, project_id)
        if target_node_id:
            self._push_worker_signal(target_node_id, {"type": "task.cancel", "task_id": task_id, "reason": reason})
        self._advance_merge_queue(project_id)  # B22: a cancelled pending merge frees the project's check slot
        return {"cancelled": True, "previous_state": task["status"]}

    def drop_task(self, *, project_id: str, task_id: str, reason: str = "Dropped in Topology Studio") -> dict[str, Any]:
        """Drop an open task, clean its worktrees, and keep downstream dependencies blocked."""
        events: list[dict[str, Any]] = []

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = utc_now_iso()
            # A task whose retries ran out is offered "drop" in the inbox: dropping it is how the operator
            # discards it, so that one terminal state may still become DROPPED.
            task, target_node_id = self._close_task_in_tx(
                conn, project_id=project_id, task_id=task_id, status="DROPPED", now=now,
                reopen=("FAILED_EXHAUSTED",),
            )
            prev = task["status"]
            lease_nodes = [
                row["node_id"]
                for row in conn.execute("SELECT DISTINCT node_id FROM leases WHERE task_id = ?", (task_id,))
                if row["node_id"]
            ]
            dep_rows = conn.execute(
                """
                SELECT d.task_id FROM task_deps d
                JOIN tasks t ON t.task_id = d.task_id
                WHERE d.depends_on_task_id = ? AND t.status NOT IN ('ACCEPTED', 'CANCELLED', 'DROPPED')
                """,
                (task_id,),
            ).fetchall()
            blocked_dependents = [r["task_id"] for r in dep_rows]

            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="task.cancelled",
                    severity="WARN",
                    project_id=project_id,
                    run_id=task["run_id"],
                    task_id=task_id,
                    actor_kind="human",
                    actor_id="studio",
                    summary=f"Task '{task_id}' dropped (discarded without merge): {reason[:240]}",
                    payload={"dropped": True, "previous_state": prev, "blocked_dependents": blocked_dependents},
                )
            )

            self._complete_run_if_settled_in_tx(
                conn,
                project_id=project_id,
                run_id=task["run_id"],
                now=now,
                events=events,
                summary=f"Run '{task['run_id']}' closed after task drop",
                payload={"dropped_task_id": task_id},
            )

        self._broadcast_events(events, project_id)
        self._advance_merge_queue(project_id)
        if target_node_id:
            self._push_worker_signal(target_node_id, {"type": "task.cancel", "task_id": task_id, "reason": reason})
        # Workers defer the removal while the attempt is still running there, so this cannot pull a live worktree
        # away; the result shows in the node's diagnostics (F03).
        cleanups: list[dict[str, Any]] = []
        for nid in lease_nodes:
            try:
                diag = self.enqueue_node_diagnostic(
                    node_id=nid,
                    kind="cleanup_worktree",
                    payload={"project_id": project_id, "task_id": task_id},
                )
                cleanups.append({"node_id": nid, "diag_id": diag["diag_id"]})
            except Exception as exc:
                cleanups.append({"node_id": nid, "error": str(exc)[:200]})
        return {
            "dropped": True,
            "task_id": task_id,
            "previous_state": prev,
            "status": "DROPPED",
            "blocked_dependents": blocked_dependents,
            "worktree_cleanups": cleanups,
        }

    def _session_to_continue(self, prev_report: dict[str, Any], target_agent: str) -> str:
        """The CLI session a new attempt (in a new worktree) by `target_agent` can continue, or "" for a new one.

        Fix rounds inside one attempt stay in its worktree and never ask here. Without a session the Worker sends the
        whole task with the earlier summary and the feedback.
        """
        session_id = str(prev_report.get("session_id") or "")
        if not session_id or prev_report.get("agent_id") != target_agent:
            return ""
        held = self.storage.query_all("SELECT config_json FROM node_executor_configs WHERE agent_id = ?", (target_agent,))
        if any(acp_program(self.storage.loads(row["config_json"], {})) in _DIRECTORY_BOUND_ACP for row in held):
            return ""
        for node in self.storage.query_all("SELECT registration_json FROM worker_nodes"):
            for executor in (self.storage.loads(node["registration_json"], {}) or {}).get("executors") or []:
                if executor.get("agent_id") == target_agent and executor.get("executor_type") in _DIRECTORY_BOUND_SESSIONS:
                    return ""
        return session_id

    def _apply_resume_context(
        self, spec: dict[str, Any], prev_report: dict[str, Any], *, target_agent: str, message: str,
    ) -> tuple[str, str | None]:
        """Point the next attempt at the previous one: same CLI session (same worker only) and its pushed branch.

        Shared by `continue_task_session` (Studio) and `reject_and_requeue_task` (Brain review). The branch lives in
        the Broker's repository, so any worker can continue from it; a CLI session only exists on the worker that
        ran it. Returns (resumed session id or "", resumed branch or None).
        """
        resume_sid = self._session_to_continue(prev_report, target_agent)
        prev_summary = str(prev_report.get("summary") or "")
        prev_git = prev_report.get("git") or {}
        prev_branch = str(prev_git.get("branch") or "")
        prev_pushed = bool(prev_git.get("pushed"))

        spec["target_agent"] = target_agent
        ctx = spec.setdefault("context_pack", {})
        if prev_summary:
            ctx["previous_summary"] = prev_summary[:3800]
        else:
            ctx.pop("previous_summary", None)
        if resume_sid:
            ctx["resume_session_id"] = resume_sid[:128]
        else:
            ctx.pop("resume_session_id", None)
        message = _followup_text(spec, message)
        ctx["followup_prompt"] = message[:5800]
        ctx["previous_attempt_feedback"] = message[:3800]
        if (
            prev_branch and prev_pushed and spec.get("sandbox_mode") == "workspace-write" and not must_stay_clean(spec)
        ):
            ctx["resume_from_branch"] = prev_branch[:200]
        else:
            ctx.pop("resume_from_branch", None)
        return resume_sid, ctx.get("resume_from_branch")

    def continue_task_session(
        self,
        *,
        project_id: str,
        task_id: str,
        message: str,
        next_target_agent: str | None = None,
        spec_patch: dict[str, Any] | None = None,
        actor_id: str = "studio",
        brain_id: str | None = None,
        permission_level: str | None = None,
        granted: bool = False,
        accept_gaps: bool = False,
    ) -> dict[str, Any]:
        """Continue conversing with a task's Agent session.

        - If task is IN_REVIEW / FAILED_* / DROPPED / CANCELLED: resumes in-place as attempt_no + 1,
          inheriting CLI `session_id` (when worker unchanged) and previous pushed git branch.
        - If task is ACCEPTED (already merged): derives a new child task on latest integration HEAD
          carrying over CLI `session_id` and previous summary context (an exploration: on its own head, F69).

        `permission_level`, `granted` and `accept_gaps` as in `retry_failed_task`.
        """
        with self.storage.transaction() as conn:
            self._require_brain_run_owner(conn, project_id, brain_id, task_id=task_id)
            task = self.storage.query_one("SELECT * FROM tasks WHERE task_id = ? AND project_id = ?", (task_id, project_id))
        msg = (message or "").strip()
        if not msg:
            raise ValueError("Follow-up message cannot be empty")
        if not task:
            raise ValueError(f"Task '{task_id}' not found")
        if task["dag_approval_required"]:
            raise StateConflictError(f"Task '{task_id}' requires DAG approval before it can be continued")
        if task["status"] in ("LEASED", "RUNNING"):
            raise ValueError(f"Task '{task_id}' is currently {task['status']}; wait for completion before continuing")

        latest_att = self.storage.query_one(
            "SELECT * FROM attempts WHERE task_id = ? AND report_json IS NOT NULL ORDER BY attempt_no DESC LIMIT 1",
            (task_id,),
        )
        undone_attempt = self.undone_attempt(task)
        if task["status"] != "ACCEPTED" and undone_attempt and (not latest_att or latest_att["attempt_no"] <= undone_attempt):
            # F85: nothing to go on from. What it did was taken out, so it is done again on the present code.
            again = self.retry_failed_task(
                project_id=project_id, task_id=task_id, next_target_agent=next_target_agent, feedback=msg,
                spec_patch=spec_patch, actor_id=actor_id, brain_id=brain_id, permission_level=permission_level,
                granted=granted, accept_gaps=accept_gaps,
            )
            return {"mode": "in_place_resume", "run_id": task["run_id"], "resumed_session_id": None, "resumed_branch": None, **again}
        prev_report = self.storage.loads(latest_att["report_json"], {}) if latest_att else {}
        spec = self.storage.loads(task["spec_json"])
        target_agent = (next_target_agent or task["target_agent"]).strip()
        resume_sid = self._session_to_continue(prev_report, target_agent)
        prev_summary = str(prev_report.get("summary") or "")

        if task["status"] == "ACCEPTED":
            child_id = f"{task_id[:34]}-c{uuid.uuid4().hex[:4]}"
            run_id = self._follow_up_run(task["run_id"]) if brain_id is None else task["run_id"]
            old_ctx = spec.get("context_pack") or {}
            child_ctx: dict[str, Any] = {}
            for k in ("context_files", "allowed_paths", "forbidden_paths"):
                if k in old_ctx:
                    child_ctx[k] = old_ctx[k]
            if prev_summary:
                child_ctx["previous_summary"] = prev_summary[:3800]
            child_ctx["followup_prompt"] = msg[:5800]
            if resume_sid:
                child_ctx["resume_session_id"] = resume_sid[:128]

            raw_base_obj = str(spec.get("objective", {}).get("summary") or task["title"])
            base_obj = raw_base_obj.split("\n\n## Canvas Topology")[0].strip()
            child_spec: dict[str, Any] = {
                "schema_version": "1.0",
                "project_id": project_id,
                "run_id": run_id,
                "task_id": child_id,
                "title": f"[续] {msg[:72]}" if len(msg) >= 4 else f"[续] {task['title']}"[:140],
                "task_type": spec.get("task_type", "IMPLEMENT"),
                "priority": int(spec.get("priority", 65)),
                "target_agent": target_agent,
                "depends_on": [],
                "sandbox_mode": spec.get("sandbox_mode", "workspace-write"),
                "objective": {
                    "summary": f"{msg[:4500]}\n\n(Derived follow-up from accepted task `{task_id}`: {base_obj[:1200]})"[:7500],
                    "acceptance_criteria": [f"Address follow-up request: {msg[:240]}"],
                },
                "context_pack": child_ctx,
                "verification": spec.get("verification") or {"require_clean_git_diff": False, "commands": []},
            }
            if level := permission_level or spec.get("permission_level"):
                child_spec["permission_level"] = level
            if "execution_limits" in spec:
                child_spec["execution_limits"] = spec["execution_limits"]
            if "scope" in spec:  # F57: a Brain's writable follow-up keeps the parent's declared scope
                child_spec["scope"] = {**spec["scope"], "paths": list(spec["scope"]["paths"])}
            if spec.get("explore"):
                # F69: an exploration's work is only on its own branch, so its follow-up starts there. It stays an
                # exploration: only a task dispatched with `base_from_task` on purpose carries it to integration.
                child_spec.update(explore=True, base_from_task=task_id)
            if spec_patch is not None:
                self._amend_task_spec(child_spec, spec_patch, utc_now_iso())
            dag = self.submit_task_dag(
                project_id=project_id, run_id=run_id, tasks=[child_spec], brain_id=brain_id,
                granted=granted and permission_level is not None, accept_gaps=accept_gaps,
            )
            waiting = self.permission_waiting(child_id)
            return {
                "mode": "derived_new_task",
                "parent_task_id": task_id,
                "task_id": child_id,
                "run_id": run_id,
                "status": "QUEUED" if child_id in dag["queued_task_ids"] else "AWAITING_APPROVAL",
                "target_agent": target_agent,
                "resumed_session_id": resume_sid,
                **({"awaiting_approval": dag["awaiting_approval"]} if "awaiting_approval" in dag else {}),
                **({"waiting": waiting} if waiting else {}),
            }

        # In-place session resume on existing unmerged task
        cleaned = latest_att and self.storage.query_one(
            "SELECT 1 FROM leases WHERE lease_id = ? AND branch_deleted_at IS NOT NULL", (latest_att["lease_id"],),
        )
        if cleaned:
            # B107 ③: the branch (and so the session's work) is gone: start again from the base with the full task.
            prev_report = {**prev_report, "session_id": "", "git": {**(prev_report.get("git") or {}), "pushed": False}}
            msg = f"{BRANCH_CLEANED_NOTE}\n\n{msg}"
        now = utc_now_iso()
        if spec_patch is not None:
            self._amend_task_spec(spec, spec_patch, now)
        said = msg
        if not latest_att or latest_att["attempt_no"] < task["attempt_no"]:
            msg = _with_unfinished_request(spec, msg)
        kept = brain_id is None and self._keep_in_request(spec, message, now)
        resume_sid, resumed_branch = self._apply_resume_context(
            spec, prev_report, target_agent=target_agent, message=msg,
        )

        events = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_brain_run_owner(conn, project_id, brain_id, task_id=task_id)
            self._require_brain_dispatch(project_id, target_agent, brain_id)
            self._require_run_agent_in_tx(conn, task["run_id"], target_agent, brain_id)
            self._check_recovery_verification_in_tx(conn, spec)
            level_change = None
            if permission_level is not None:
                level_change = self._change_level_in_tx(conn, task, spec, permission_level, granted=granted)
            next_attempt = self._next_manual_attempt_in_tx(conn, task)
            new_max_retries = max(int(task["max_retries"]), _budgeted_attempt_no(conn, task_id, next_attempt))
            # B57: carry the previous attempt's location so the claim can restore its unpushed files on the same
            # node and executor (`reuse_worktree`), as a retry does. Without it the continuation silently started
            # from the base commit. The claim re-applies the same resume context with this message.
            retry_context: dict[str, Any] | None = None
            if latest_att:
                try:
                    retry_context = self._retry_context_in_tx(
                        conn, task, feedback=msg, resume_from_attempt=latest_att["attempt_no"],
                    )
                except StateConflictError:
                    retry_context = None  # No lease recorded for it: keep the resume context set above.
            if retry_context is not None:
                retry_context["feedback"] = msg
            updated = conn.execute(
                """
                UPDATE tasks
                SET status = 'QUEUED', attempt_no = ?, max_retries = ?, target_agent = ?, dispatcher = ?,
                    permission_granted = CASE WHEN target_agent = ? THEN permission_granted END,
                    current_lease_id = NULL, spec_json = ?, updated_at = ?, retry_context_json = ?
                WHERE task_id = ? AND status = ? AND attempt_no = ?
                """,
                (
                    next_attempt, new_max_retries, target_agent, brain_id or "operator", target_agent,
                    self.storage.dumps(spec), now, self.storage.dumps(retry_context) if retry_context is not None else None,
                    task_id, task["status"], task["attempt_no"],
                ),
            )
            if updated.rowcount == 0:
                raise StateConflictError(f"Task '{task_id}' changed state before it could be continued")
            conn.execute(
                "UPDATE projects SET circuit_state = 'CLOSED', consecutive_failures = 0, updated_at = ? WHERE project_id = ?",
                (now, project_id),
            )
            self._check_turn_scope_in_tx(conn, brain_id, task["run_id"])
            self._check_run_reopen_in_tx(
                conn, task["run_id"], brain_id=brain_id, recovering=task["status"] == "FAILED_EXHAUSTED",
            )
            self._cancel_run_checks_in_tx(conn, task["run_id"])
            conn.execute(
                "UPDATE runs SET status = 'ACTIVE', finished_at = NULL, consecutive_failures = 0, paused_reason = NULL WHERE run_id = ?",
                (task["run_id"],),
            )
            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="task.created",
                    severity="INFO",
                    project_id=project_id,
                    run_id=task["run_id"],
                    task_id=task_id,
                    attempt_no=next_attempt,
                    actor_kind="claude_brain" if brain_id is not None else "human",
                    actor_id=brain_id or actor_id,
                    summary=(
                        f"Continued session on '{task_id}' (attempt #{next_attempt}"
                        + (f", session={resume_sid[:10]}" if resume_sid else ", context-replay")
                        + f") -> {target_agent}"
                    ),
                    payload={"target_agent": target_agent, "resumed_session_id": resume_sid, "message": said[:300],
                             **({"objective_append": True} if kept else {})},
                )
            )
            if level_change:
                events.append(self._level_change_event_in_tx(
                    conn, task, level_change, attempt_no=next_attempt,
                    actor_kind="claude_brain" if brain_id is not None else "human", actor_id=brain_id or actor_id,
                ))
            if permission_level is not None and granted:
                self._grant_level_in_tx(conn, task_id, permission_level)
            if accept_gaps:
                self._accept_dispatch_in_tx(conn, spec, task["project_id"])
        self._broadcast_events(events, project_id)
        self._notify_workers_of_queued([task_id])
        waiting = self.permission_waiting(task_id)
        return {
            "mode": "in_place_resume",
            "task_id": task_id,
            "run_id": task["run_id"],
            "new_attempt_no": next_attempt,
            "max_retries": new_max_retries,
            "status": "QUEUED",
            "target_agent": target_agent,
            "resumed_session_id": resume_sid,
            "resumed_branch": resumed_branch,
            **({"waiting": waiting} if waiting else {}),
        }
