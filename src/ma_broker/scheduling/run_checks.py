"""B100 ②: the closing check of a run.

When every task of a run has finished and at least one of them brought a merge commit to the integration branch, a
project with `land_verification_commands` does not complete the run yet (a run that merged nothing completes at once,
B127: the check would verify nothing new). The run enters VERIFYING and one Worker runs those
commands (the full verification) on the integration head, through the same `verify_merge` diagnostic as post-merge
verification, so any Worker can run it. A pass completes the run. A failure puts the run back to ACTIVE with an
actionable `run.verification_failed` event: the Brain adds fix tasks to the same run, bounded by its attempt budget,
or finishes the run with a reason when the failure is unrelated to the run's changes. Until the integration head moves,
the run waits for one of those and is never re-checked at the same commit. A paused run waits for its resume, and the
third failure since the last resume opens the circuit (invariant 7). A check that cannot run (no
Worker, an environment error, no result before its deadline) completes the run with a warning; landing still runs
the full verification before anything reaches the target branch. Nothing here writes a branch (invariant 3).
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from ma_broker.scheduling.common import TERMINAL_TASK_STATUSES, StateConflictError
from ma_broker.scheduling.dispatch import _WORKER_STALE_AFTER_SEC
from ma_broker.scheduling.lifecycle import OPEN_RUN_STATUSES
from ma_broker.scheduling.merge_checks import (
    DEFAULT_COMMAND_TIMEOUT_SEC, DEFAULT_PREPARE_TIMEOUT_SEC, MERGE_CHECK_GRACE_SEC,
)
from ma_core.config import utc_now_iso
from ma_core.messages import tr

# Invariant 7: this many failed closing checks since the run's last resume pause it with its circuit open.
MAX_FAILED_RUN_CHECKS = 3
CHECKING_RUN_STATUSES = ("ACTIVE", "PLANNING")
FAILED_DETAIL_CHARS = 800
_FALLBACK_REASON_TEXT = {
    "offline": "it is offline",
    "retired": "it is retired",
    "missing": "it is unknown",
    "prepare_unsupported": "it does not support project prepare commands",
}


def closing_check_commands(project_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """The full verification a project runs at the end of a run: its explicit landing commands, nothing else."""
    return list(project_cfg.get("land_verification_commands") or [])


def _failed_checks(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "name": c.get("name"),
            "exit_code": c.get("exit_code"),
            # Test runners print their summary last.
            "detail": str(c.get("detail") or "")[-FAILED_DETAIL_CHARS:],
        }
        for c in checks
        if not c.get("passed") and c.get("exit_code", 0) is not None
    ]


class RunChecksMixin:
    def _start_run_check_in_tx(
        self, conn, *, project_id: str, run_id: str, run_status: str, events: list[dict[str, Any]],
    ) -> tuple[bool, dict[str, Any] | None]:
        """Decide what a settled run does next.

        Returns `(hold, closing_check)`: `hold` means the run waits (a check started, its failure awaits fix tasks or
        `finish_run`, or the run is paused) and must not complete now; otherwise `closing_check` is what to record on
        the completion, or None when no check applies.
        """
        if run_status not in OPEN_RUN_STATUSES:
            return False, None
        project = self.get_project(project_id)
        commands = closing_check_commands(project["config"])
        commit = project.get("integration_commit")
        if not commands or not commit or not self._run_merged_work_in_tx(conn, run_id):
            return False, None
        self._cancel_run_checks_in_tx(conn, run_id)
        latest = conn.execute(
            "SELECT * FROM run_checks WHERE run_id = ? AND status != 'CANCELLED' ORDER BY created_at DESC, rowid DESC "
            "LIMIT 1",
            (run_id,),
        ).fetchone()
        if latest and latest["commit_sha"] == commit:
            if latest["status"] == "FAILED":
                accepted = self.storage.loads(latest["result_json"], {}) or {}
                if not accepted.get("finished_by"):
                    return True, None  # nothing new to verify: fix tasks or finish_run come next
                # Already finished with a reason at this commit (finish_run); a reopened run keeps that verdict.
                return False, {
                    "check_id": latest["check_id"], "commit": commit, "node_id": latest["node_id"], "status": "FAILED",
                    "finished_by": accepted["finished_by"], "reason": accepted.get("reason", ""),
                }
            if latest["status"] == "PASSED":
                return False, {
                    "check_id": latest["check_id"], "commit": commit, "node_id": latest["node_id"], "status": "PASSED",
                }
        if run_status not in CHECKING_RUN_STATUSES:
            return True, None  # paused: resuming the run starts the check
        checks_so_far = conn.execute("SELECT COUNT(*) FROM run_checks WHERE run_id = ?", (run_id,)).fetchone()[0]
        prepare = project["config"].get("prepare_commands") or []
        preferred_node_id = str(project["config"].get("closing_check_node_id") or "").strip() or None
        node_id, fallback_reason = self._pick_closing_check_node_in_tx(
            conn, preferred_node_id=preferred_node_id, require_prepare=bool(prepare),
        )
        check_id = f"rc-{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()
        if not node_id:
            needs = " that runs project prepare commands" if prepare else ""
            summary = f"No online Worker node{needs} to run the closing check"
            conn.execute(
                """
                INSERT INTO run_checks (check_id, project_id, run_id, status, commit_sha, result_json, created_at,
                    finished_at)
                VALUES (?, ?, ?, 'ERROR', ?, ?, ?, ?)
                """,
                (check_id, project_id, run_id, commit, self.storage.dumps({"summary": summary}), now, now),
            )
            return False, {"check_id": check_id, "status": "ERROR", "commit": commit, "summary": summary}
        deadline = time.time() + MERGE_CHECK_GRACE_SEC + sum(
            int(c.get("timeout_sec") or DEFAULT_COMMAND_TIMEOUT_SEC) for c in commands
        ) + sum(int(c.get("timeout_sec") or DEFAULT_PREPARE_TIMEOUT_SEC) for c in prepare)
        diag_id = f"diag-{uuid.uuid4().hex[:10]}"
        payload = {
            "check_id": check_id,
            "project_id": project_id,
            "task_id": run_id,
            "attempt_no": checks_so_far + 1,
            "branch": project["config"]["git"].get("integration_branch", "agent/integration"),
            "commit": commit,
            "commands": commands,
            **({"project_prepare_commands": prepare} if prepare else {}),
        }
        conn.execute(
            """
            INSERT INTO node_diagnostics (diag_id, node_id, agent_id, kind, status, payload_json, created_at)
            VALUES (?, ?, NULL, 'verify_merge', 'PENDING', ?, ?)
            """,
            (diag_id, node_id, self.storage.dumps(payload), now),
        )
        conn.execute(
            """
            INSERT INTO run_checks (check_id, project_id, run_id, status, node_id, diag_id, commit_sha, deadline_ts,
                created_at)
            VALUES (?, ?, ?, 'RUNNING', ?, ?, ?, ?, ?)
            """,
            (check_id, project_id, run_id, node_id, diag_id, commit, deadline, now),
        )
        conn.execute("UPDATE runs SET status = 'VERIFYING' WHERE run_id = ?", (run_id,))
        event_payload: dict[str, Any] = {"check_id": check_id, "node_id": node_id, "commit": commit}
        if fallback_reason and preferred_node_id:
            why = _FALLBACK_REASON_TEXT.get(fallback_reason, fallback_reason)
            event_summary = (
                f"Run '{run_id}': every task finished; preferred closing-check node '{preferred_node_id}' was not used "
                f"({why}), running the closing check on '{node_id}' at {commit[:10]}"
            )
            event_payload["preferred_node_id"] = preferred_node_id
            event_payload["fallback_reason"] = fallback_reason
        else:
            event_summary = (
                f"Run '{run_id}': every task finished; running the closing check on '{node_id}' at {commit[:10]}"
            )
        events.append(self._emit_event(
            conn=conn, event_type="run.verifying", severity="INFO", project_id=project_id, run_id=run_id,
            actor_kind="broker", actor_id="scheduler",
            summary=event_summary,
            payload=event_payload,
        ))
        self._pending_merge_signals.append((node_id, diag_id))
        return True, None

    def _pick_closing_check_node_in_tx(
        self, conn, *, preferred_node_id: str | None, require_prepare: bool,
    ) -> tuple[str | None, str | None]:
        """B172: use the project's preferred node when it is online, fresh, not retired, and supports prepare commands;
        otherwise fall back to `_merge_check_fallback_node` excluding it and report why."""
        if not preferred_node_id:
            return self._merge_check_fallback_node(conn, require_prepare=require_prepare), None
        row = conn.execute(
            "SELECT w.node_id, w.status, w.last_seen_at, w.registration_json, a.retired_at "
            "FROM worker_nodes w LEFT JOIN node_admin a ON a.node_id = w.node_id "
            "WHERE w.node_id = ?",
            (preferred_node_id,),
        ).fetchone()
        reason: str | None = None
        if row is None:
            reason = "missing"
        elif row["retired_at"]:
            reason = "retired"
        elif row["status"] != "ONLINE" or (time.time() - float(row["last_seen_at"] or 0.0)) > _WORKER_STALE_AFTER_SEC:
            reason = "offline"
        elif require_prepare and not self._registration_supports_prepare(row["registration_json"]):
            reason = "prepare_unsupported"
        if reason is None:
            return preferred_node_id, None
        fallback = self._merge_check_fallback_node(
            conn, require_prepare=require_prepare, exclude_node_id=preferred_node_id,
        )
        return fallback, reason

    @staticmethod
    def _run_merged_work_in_tx(conn, run_id: str) -> bool:
        """Whether a task of the run brought a commit to the integration branch.

        `merge_commit` is set by the Broker only when a task's own merge made a commit; a read-only task, or a merge
        with nothing to add, leaves it empty (B127).
        """
        return conn.execute(
            "SELECT 1 FROM tasks WHERE run_id = ? AND status = 'ACCEPTED' AND merge_commit IS NOT NULL LIMIT 1",
            (run_id,),
        ).fetchone() is not None

    def _run_check_skipped_in_tx(self, conn, project_id: str, run_id: str) -> bool:
        """B127: the project has a closing check, and the run's accepted tasks merged nothing for it to verify."""
        return bool(closing_check_commands(self.get_project(project_id)["config"])) and conn.execute(
            "SELECT 1 FROM tasks WHERE run_id = ? AND status = 'ACCEPTED' LIMIT 1", (run_id,),
        ).fetchone() is not None and not self._run_merged_work_in_tx(conn, run_id)

    def _resettle_resumed_run_in_tx(self, conn, *, project_id: str, run_id: str, events: list[dict[str, Any]]) -> None:
        """A resumed run whose tasks all finished starts its closing check now; nothing else would wake it."""
        if not closing_check_commands(self.get_project(project_id)["config"]) or not self._run_merged_work_in_tx(conn, run_id):
            return
        self._complete_run_if_settled_in_tx(
            conn, project_id=project_id, run_id=run_id, now=utc_now_iso(), events=events,
            summary=f"Run '{run_id}' completed", payload={},
        )

    def _cancel_run_checks_in_tx(self, conn, run_id: str) -> None:
        """Supersede a run's pending closing check; a Worker already running it finishes, and its result is ignored."""
        now = utc_now_iso()
        for row in conn.execute(
            "SELECT check_id, diag_id FROM run_checks WHERE run_id = ? AND status = 'RUNNING'", (run_id,),
        ).fetchall():
            conn.execute(
                "UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE diag_id = ? AND status = 'PENDING'",
                (now, row["diag_id"]),
            )
            self._close_run_check_in_tx(conn, row["check_id"], "CANCELLED", {"summary": "Superseded"})

    def _close_run_check_in_tx(self, conn, check_id: str, status: str, result: dict[str, Any]) -> None:
        conn.execute(
            "UPDATE run_checks SET status = ?, result_json = ?, finished_at = COALESCE(finished_at, ?) WHERE check_id = ?",
            (status, self.storage.dumps(result), utc_now_iso(), check_id),
        )

    def _end_run_check_in_tx(self, conn, check, *, result: dict[str, Any], events: list[dict[str, Any]]) -> None:
        """Apply a closing check's outcome to its VERIFYING run."""
        run_id, project_id = check["run_id"], check["project_id"]
        now = utc_now_iso()
        closing = {"check_id": check["check_id"], "commit": check["commit_sha"], "node_id": check["node_id"]}
        if result.get("environment_error") or result.get("timed_out"):
            summary = str(result.get("environment_error") or result.get("summary") or "")[:500]
            self._close_run_check_in_tx(conn, check["check_id"], "ERROR", {"summary": summary})
            closing_check: dict[str, Any] | None = {**closing, "status": "ERROR", "summary": summary}
            head = self.get_project(project_id).get("integration_commit")
            if not result.get("timed_out") and head and head != check["commit_sha"]:
                # Another run merged before this Worker checked the branch out: verify the new head instead.
                # Each retry needs a new merge, so this stays bounded.
                hold, again = self._start_run_check_in_tx(
                    conn, project_id=project_id, run_id=run_id, run_status="ACTIVE", events=events,
                )
                if hold:
                    return
                closing_check = again or closing_check
            self._complete_run_if_settled_in_tx(
                conn, project_id=project_id, run_id=run_id, now=now, events=events,
                summary=f"Run '{run_id}' completed", payload={}, closing_check=closing_check,
            )
            return
        checks = list(result.get("checks") or [])
        if str(result.get("status", "")).upper() == "PASSED":
            self._close_run_check_in_tx(conn, check["check_id"], "PASSED", {"checks": checks})
            self._complete_run_if_settled_in_tx(
                conn, project_id=project_id, run_id=run_id, now=now, events=events,
                summary=f"Run '{run_id}' completed; closing check passed at {check['commit_sha'][:10]}", payload={},
                closing_check={**closing, "status": "PASSED"},
            )
            return
        failed = _failed_checks(checks)
        self._close_run_check_in_tx(conn, check["check_id"], "FAILED", {"failed_checks": failed})
        conn.execute("UPDATE runs SET status = 'ACTIVE' WHERE run_id = ? AND status = 'VERIFYING'", (run_id,))
        failures = conn.execute(
            "SELECT COUNT(*) FROM run_checks WHERE run_id = ? AND status = 'FAILED' AND counts_toward_bound = 1",
            (run_id,),
        ).fetchone()[0]
        names = ", ".join(str(f["name"]) for f in failed) or "verification"
        events.append(self._emit_event(
            conn=conn, event_type="run.verification_failed", severity="WARN", project_id=project_id, run_id=run_id,
            actor_kind="broker", actor_id="scheduler",
            summary=(
                f"Closing check of run '{run_id}' failed at {check['commit_sha'][:10]}: {names}. "
                "Add fix tasks to this run, or finish it with a reason if the failure is unrelated."
            )[:500],
            payload={**closing, "failed_checks": failed, "failures": failures},
        ))
        if failures >= MAX_FAILED_RUN_CHECKS:
            self._trip_circuit_in_tx(
                conn, project_id, run_id,
                f"Closing check failed {failures} times; fix it and resume the run, or finish the run with a reason",
                events,
            )

    def complete_run_check(self, *, diag_id: str, result: dict[str, Any]) -> None:
        """Apply a Worker's `verify_merge` result when it belongs to a closing check."""
        events: list[dict[str, Any]] = []
        project_id = None
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            check = conn.execute(
                "SELECT * FROM run_checks WHERE diag_id = ? AND status = 'RUNNING'", (diag_id,),
            ).fetchone()
            if not check:
                return  # a merge check's result, or a superseded closing check
            project_id = check["project_id"]
            run = conn.execute("SELECT status FROM runs WHERE run_id = ?", (check["run_id"],)).fetchone()
            if not run or run["status"] != "VERIFYING":
                # New tasks, a retry or a cancel moved the run on; never complete it from this result.
                self._close_run_check_in_tx(conn, check["check_id"], "CANCELLED", {"summary": "Run changed meanwhile"})
                return
            self._end_run_check_in_tx(conn, check, result=result, events=events)
        self._broadcast_events(events, project_id)

    def reap_run_checks(self, *, now_ts: float | None = None) -> None:
        """Bound every closing check (invariant 7): without a result by its deadline the run completes with a warning."""
        current = now_ts if now_ts is not None else time.time()
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for check in conn.execute(
                "SELECT * FROM run_checks WHERE status = 'RUNNING' AND deadline_ts < ?", (current,),
            ).fetchall():
                conn.execute(
                    "UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE diag_id = ? "
                    "AND status IN ('PENDING', 'RUNNING')",
                    (utc_now_iso(), check["diag_id"]),
                )
                run = conn.execute("SELECT status FROM runs WHERE run_id = ?", (check["run_id"],)).fetchone()
                if not run or run["status"] != "VERIFYING":
                    self._close_run_check_in_tx(conn, check["check_id"], "CANCELLED", {"summary": "Run changed meanwhile"})
                    continue
                self._end_run_check_in_tx(conn, check, events=events, result={
                    "timed_out": True,
                    "summary": f"No result from node '{check['node_id']}' before the closing check's deadline",
                })
        for event in events:
            self._broadcast_events([event], event.get("project_id"))

    def finish_run(
        self, *, project_id: str, run_id: str, reason: str, brain_id: str | None = None,
    ) -> dict[str, Any]:
        """Complete a run whose latest closing check failed, recording who accepted that and why."""
        reason = " ".join(str(reason or "").split())[:500]
        if not reason:
            raise ValueError(tr("run.finish_needs_reason"))
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute(
                "SELECT status FROM runs WHERE run_id = ? AND project_id = ?", (run_id, project_id),
            ).fetchone()
            if not run:
                raise ValueError(f"Run '{run_id}' not found in project '{project_id}'")
            self._require_brain_run_owner(conn, project_id, brain_id, run_id=run_id)
            placeholders = ", ".join("?" for _ in TERMINAL_TASK_STATUSES)
            open_task = conn.execute(
                f"SELECT 1 FROM tasks WHERE run_id = ? AND status NOT IN ({placeholders}) LIMIT 1",
                (run_id, *TERMINAL_TASK_STATUSES),
            ).fetchone()
            latest = conn.execute(
                "SELECT * FROM run_checks WHERE run_id = ? AND status != 'CANCELLED' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if run["status"] not in ("ACTIVE", "PAUSED_CIRCUIT_OPEN") or open_task or not latest \
                    or latest["status"] != "FAILED":
                raise StateConflictError(tr("run.finish_not_allowed", run_id=run_id))
            actor = brain_id or "operator"
            result = self.storage.loads(latest["result_json"], {}) or {}
            self._close_run_check_in_tx(conn, latest["check_id"], "FAILED", {
                **result, "finished_by": actor, "reason": reason,
            })
            self._complete_run_if_settled_in_tx(
                conn, project_id=project_id, run_id=run_id, now=utc_now_iso(), events=events,
                summary=f"Run '{run_id}' completed", payload={},
                closing_check={
                    "check_id": latest["check_id"], "commit": latest["commit_sha"], "node_id": latest["node_id"],
                    "status": "FAILED", "finished_by": actor, "reason": reason,
                },
            )
        self._broadcast_events(events, project_id)
        return {"run_id": run_id, "status": "COMPLETED"}

    def latest_run_checks(self, run_ids: list[str]) -> dict[str, dict[str, Any]]:
        """The latest closing check of each run, for run views; runs without one are absent."""
        if not run_ids:
            return {}
        placeholders = ", ".join("?" for _ in run_ids)
        rows = self.storage.query_all(
            f"""
            SELECT run_id, check_id, status, node_id, commit_sha, created_at, finished_at, result_json
            FROM run_checks WHERE run_id IN ({placeholders}) AND status != 'CANCELLED'
            ORDER BY created_at ASC, rowid ASC
            """,
            tuple(run_ids),
        )
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            result = self.storage.loads(row.pop("result_json"), {}) or {}
            view = {
                "check_id": row["check_id"], "status": row["status"], "node_id": row["node_id"],
                "commit": row["commit_sha"], "created_at": row["created_at"], "finished_at": row["finished_at"],
            }
            if result.get("summary"):
                view["summary"] = result["summary"]
            for key in ("failed_checks", "finished_by", "reason"):
                if result.get(key):
                    view[key] = result[key]
            latest[row["run_id"]] = view
        return latest
