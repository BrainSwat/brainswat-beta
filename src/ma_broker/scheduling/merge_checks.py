"""Post-merge verification (B22): merge into a staging branch, verify the result on a Worker, then advance.

A project with `post_merge_verification.commands` does not merge an accepted task straight into its integration
branch. The Broker merges into `agent/<project>/_verify/<check_id>` instead and hands a `verify_merge` diagnostic
to the node that ran the attempt; the Worker runs the commands through its Verification Harness on that merge
result. Only on a pass does the integration branch move, by compare-and-swap, and only then is the task ACCEPTED
and its dependents unlocked. So a semantic conflict (two branches that each pass but break together) never
reaches the integration branch, and nothing is ever claimed on top of it.

One check runs per project at a time; later accepts wait in a FIFO queue, so each check is built on the
integration head left by the previous one. A failed check sends the task to MERGE_CONFLICT (the existing
actionable `task.merge_conflict` event, `kind: "post_merge_verification"`), whose reject path redoes the task from
the current integration head. A check that cannot run (Worker error, no result before its deadline) is an
environment failure: the task goes to NEEDS_DECISION without using a retry, and the Brain can accept it again.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from ma_core.config import utc_now_iso
from ma_broker.scheduling.common import StateConflictError
from ma_broker.scheduling.verification import PROJECT_PREPARE_CAPABILITY
from ma_git.integration_merger import accept_and_merge_branch, advance_branch, delete_branch

# Extra time on top of the commands' own timeouts for fetching, worktree setup and reporting.
MERGE_CHECK_GRACE_SEC = 300
# How often a check is rebuilt when the integration branch moved underneath it before giving up.
MERGE_CHECK_MAX_REBUILDS = 2
DEFAULT_COMMAND_TIMEOUT_SEC = 300
# F59: a prepare command's default timeout; the Worker's `project_prepare.DEFAULT_TIMEOUT_SEC` matches it.
DEFAULT_PREPARE_TIMEOUT_SEC = 600


def stage_branch_for(project_id: str, check_id: str) -> str:
    # Under the Worker push prefix `agent/<project>/`, so Workers can fetch it, but no lease ever names it, so the
    # git gateway refuses any Worker push or delete there (B20).
    return f"agent/{project_id}/_verify/{check_id}"


def merge_check_commands(project_cfg: dict[str, Any], spec: dict[str, Any]) -> list[dict[str, Any]]:
    pmv = project_cfg.get("post_merge_verification") or {}
    commands = [dict(c) for c in pmv.get("commands") or []]
    if pmv.get("include_task_commands", True):
        seen = {c["cmd"] for c in commands}
        for c in (spec.get("verification") or {}).get("commands") or []:
            if c.get("cmd") and c["cmd"] not in seen:
                commands.append(dict(c))
                seen.add(c["cmd"])
    return commands


class MergeChecksMixin:
    def get_project_merge_checks(self, project_id: str) -> dict[str, Any] | None:
        with self.storage.transaction() as conn:
            conn.execute("BEGIN")
            project = conn.execute(
                "SELECT integration_commit, config_json FROM projects WHERE project_id = ?", (project_id,),
            ).fetchone()
            if project is None:
                return None
            active = conn.execute(
                """
                SELECT check_id, task_id, run_id, attempt_no, status, node_id, created_at, deadline_ts, rebuilds
                FROM merge_checks
                WHERE project_id = ? AND status IN ('PENDING', 'QUEUED', 'RUNNING')
                ORDER BY rowid
                """,
                (project_id,),
            ).fetchall()
            finished = conn.execute(
                """
                SELECT check_id, task_id, run_id, attempt_no, status, finished_at, result_json
                FROM merge_checks
                WHERE project_id = ? AND finished_at IS NOT NULL
                ORDER BY finished_at DESC, rowid DESC LIMIT 5
                """,
                (project_id,),
            ).fetchall()

        recent = []
        for row in finished:
            check = dict(row)
            result = self.storage.loads(check.pop("result_json"), {}) or {}
            # Verification results expose check names only. Environment errors store a short reason.
            summary = ", ".join(
                item["name"] for item in result.get("failed_checks", []) if isinstance(item.get("name"), str)
            )
            conflict_files = result.get("conflict_files") or []
            if check["status"] == "FAILED" and conflict_files:
                summary = "merge conflict: " + ", ".join(conflict_files[:5])
            elif check["status"] == "ERROR":
                summary = str(result.get("summary") or "").partition("\n")[0].rstrip()[:500]
            check["result_summary"] = summary
            recent.append(check)
        config = self.storage.loads(project["config_json"])
        return {
            "integration_commit": project["integration_commit"],
            "post_merge_verification": config.get("post_merge_verification"),
            # F30 / F31 settings, shown next to post-merge verification in the project inspector.
            "scope_overlap_policy": config.get("scope_overlap_policy", "queue"),
            "cross_review": config.get("cross_review"),
            "active": [dict(row) for row in active],
            "recent": recent,
        }

    # ---- accept: stage the merge -------------------------------------------------------------------------------

    def _stage_merge_in_tx(
        self, conn, *, project: dict[str, Any], task, spec: dict[str, Any], report: dict[str, Any],
        review_summary: str, merge_strategy: str | None, actor_id: str, events: list[dict[str, Any]],
    ) -> dict[str, Any]:
        project_id = project["project_id"]
        task_id = task["task_id"]
        attempt_no = int(report["attempt_no"])
        lease = conn.execute(
            "SELECT node_id FROM leases WHERE task_id = ? AND attempt_no = ? ORDER BY expires_at DESC LIMIT 1",
            (task_id, attempt_no),
        ).fetchone()
        check_id = f"mc-{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO merge_checks (check_id, project_id, run_id, task_id, attempt_no, status, node_id,
                task_branch, merge_strategy, review_summary, actor_id, created_at)
            VALUES (?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?)
            """,
            (check_id, project_id, task["run_id"], task_id, attempt_no, lease["node_id"] if lease else None,
             report["git"]["branch"], merge_strategy, review_summary, actor_id, now),
        )
        conn.execute(
            "UPDATE tasks SET status = 'MERGE_VERIFYING', updated_at = ? WHERE task_id = ?", (now, task_id),
        )
        running = conn.execute(
            "SELECT 1 FROM merge_checks WHERE project_id = ? AND status = 'RUNNING'", (project_id,),
        ).fetchone()
        events.append(self._emit_event(
            conn=conn, event_type="task.merge_verifying", severity="INFO", project_id=project_id,
            run_id=task["run_id"], task_id=task_id, attempt_no=attempt_no, actor_kind="claude_brain",
            actor_id=actor_id,
            summary=f"Task '{task_id}' accepted for merge; " + (
                "waiting for the merge check ahead of it" if running else "verifying the merge result"
            ),
            payload={"check_id": check_id, "queued": bool(running)},
        ))
        if not running:
            self._start_merge_check_in_tx(conn, check_id, events=events)
        return self._merge_check_response(conn, task_id) or {}

    def _merge_check_response(self, conn, task_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM merge_checks WHERE task_id = ? ORDER BY rowid DESC LIMIT 1", (task_id,),
        ).fetchone()
        if not row:
            return None
        task = conn.execute("SELECT status FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        status = task["status"] if task else row["status"]
        response: dict[str, Any] = {
            "merged": False,
            "status": status,
            "check_id": row["check_id"],
            "check_status": row["status"],
            "attempt_no": row["attempt_no"],
            "integration_commit": None,
            "conflict_files": [],
            "unlocked_task_ids": [],
        }
        if status == "MERGE_VERIFYING":
            response["note"] = (
                "The merge result is being verified on a Worker; the integration branch moves only if it passes. "
                "A failure arrives as task.merge_conflict."
            )
        elif status == "MERGE_CONFLICT":
            result = self.storage.loads(row["result_json"], {}) or {}
            response["conflict_files"] = list(result.get("conflict_files") or [])
            response["error"] = result.get("summary")
        return response

    # ---- starting a check --------------------------------------------------------------------------------------

    def _start_merge_check_in_tx(self, conn, check_id: str, *, events: list[dict[str, Any]]) -> bool:
        """Merge the check's task branch onto the current integration head and hand it to a Worker.

        Returns False when the check ended here (merge conflict or no node to run it on).
        """
        check = conn.execute("SELECT * FROM merge_checks WHERE check_id = ?", (check_id,)).fetchone()
        project = self.get_project(check["project_id"])
        task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (check["task_id"],)).fetchone()
        git_cfg = project["config"]["git"]
        integration_branch = git_cfg.get("integration_branch", "agent/integration")
        stage = stage_branch_for(check["project_id"], check_id)
        try:  # asked at acceptance too, but an undo can have come while this check waited or ran
            self.require_nothing_undone(check["project_id"], check["task_branch"])
        except StateConflictError as exc:
            self._error_merge_check_in_tx(conn, check, summary=str(exc), events=events)
            return False
        outcome = accept_and_merge_branch(
            remote_clones_dir=self.config.remote_clones_dir,
            bare_repo_path=self.config.bare_repos_dir / f"{check['project_id']}.git",
            project_id=check["project_id"],
            task_branch=check["task_branch"],
            task_id=check["task_id"],
            agent_id=task["target_agent"],
            title=task["title"],
            integration_branch=integration_branch,
            protected_branches=git_cfg.get("protected_branches", ["main", "master"]),
            merge_strategy=check["merge_strategy"] or git_cfg.get("default_merge_strategy", "merge-no-ff"),
            stage_ref=stage,
        )
        if not outcome.merged:
            self._fail_merge_check_in_tx(
                conn, check, kind="merge_conflict", events=events,
                summary=f"Merge conflict for '{check['task_id']}': {', '.join(outcome.conflict_files)}"
                if outcome.conflict_files else f"Merge of '{check['task_id']}' failed: {outcome.error_message}",
                result={"conflict_files": outcome.conflict_files, "error": outcome.error_message},
            )
            return False
        prepare = project["config"].get("prepare_commands") or []
        node_id = check["node_id"] or self._merge_check_fallback_node(conn)
        if prepare and not self._node_supports_prepare(conn, node_id):
            node_id = self._merge_check_fallback_node(conn, require_prepare=True)
        if not node_id:
            delete_branch(self.config.bare_repos_dir / f"{check['project_id']}.git", stage)
            needs = " that runs project prepare commands (upgrade a Worker)" if prepare else ""
            self._error_merge_check_in_tx(
                conn, check, events=events, summary=f"No Worker node{needs} to verify the merge of '{check['task_id']}'",
            )
            return False
        spec = self.storage.loads(task["spec_json"])
        commands = merge_check_commands(project["config"], spec)
        deadline = time.time() + MERGE_CHECK_GRACE_SEC + sum(
            int(c.get("timeout_sec") or DEFAULT_COMMAND_TIMEOUT_SEC) for c in commands
        ) + sum(int(c.get("timeout_sec") or DEFAULT_PREPARE_TIMEOUT_SEC) for c in prepare)
        diag_id = f"diag-{uuid.uuid4().hex[:10]}"
        payload = {
            "check_id": check_id,
            "project_id": check["project_id"],
            "task_id": check["task_id"],
            "attempt_no": check["attempt_no"],
            "branch": stage,
            "commit": outcome.integration_commit,
            "commands": commands,
            **({"project_prepare_commands": prepare} if prepare else {}),
        }
        conn.execute(
            """
            INSERT INTO node_diagnostics (diag_id, node_id, agent_id, kind, status, payload_json, created_at)
            VALUES (?, ?, NULL, 'verify_merge', 'PENDING', ?, ?)
            """,
            (diag_id, node_id, self.storage.dumps(payload), utc_now_iso()),
        )
        conn.execute(
            """
            UPDATE merge_checks SET status = 'RUNNING', node_id = ?, diag_id = ?, stage_branch = ?, base_commit = ?,
                candidate_commit = ?, deadline_ts = ?
            WHERE check_id = ?
            """,
            (node_id, diag_id, stage, outcome.base_commit, outcome.integration_commit, deadline, check_id),
        )
        self._pending_merge_signals.append((node_id, diag_id))
        return True

    def _merge_check_fallback_node(
        self, conn, *, require_prepare: bool = False, exclude_node_id: str | None = None,
    ) -> str | None:
        rows = conn.execute(
            "SELECT node_id, registration_json FROM worker_nodes WHERE status = 'ONLINE' ORDER BY last_seen_at DESC"
        ).fetchall()
        for row in rows:
            if exclude_node_id and row["node_id"] == exclude_node_id:
                continue
            if not require_prepare or self._registration_supports_prepare(row["registration_json"]):
                return row["node_id"]
        return None

    def _node_supports_prepare(self, conn, node_id: str | None) -> bool:
        if not node_id:
            return False
        row = conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
        return bool(row) and self._registration_supports_prepare(row["registration_json"])

    def _registration_supports_prepare(self, registration_json: str | None) -> bool:
        registration = self.storage.loads(registration_json, {}) or {}
        return PROJECT_PREPARE_CAPABILITY in registration.get("worker_capabilities", [])

    def _flush_merge_signals(self) -> None:
        signals, self._pending_merge_signals[:] = list(self._pending_merge_signals), []
        for node_id, diag_id in signals:
            self._push_worker_signal(node_id, {"type": "diagnostic.run", "diag_id": diag_id, "kind": "verify_merge"})

    # ---- ending a check ----------------------------------------------------------------------------------------

    def _close_merge_check_in_tx(self, conn, check, status: str, result: dict[str, Any]) -> None:
        conn.execute(
            "UPDATE merge_checks SET status = ?, result_json = ?, finished_at = ? WHERE check_id = ?",
            (status, self.storage.dumps(result), utc_now_iso(), check["check_id"]),
        )
        if check["stage_branch"]:
            delete_branch(self.config.bare_repos_dir / f"{check['project_id']}.git", check["stage_branch"])

    def _fail_merge_check_in_tx(
        self, conn, check, *, kind: str, summary: str, result: dict[str, Any], events: list[dict[str, Any]],
    ) -> None:
        """Record MERGE_CONFLICT so a later reject can continue on the current integration head."""
        self._close_merge_check_in_tx(conn, check, "FAILED", {"summary": summary, **result})
        conn.execute(
            "UPDATE tasks SET status = 'MERGE_CONFLICT', updated_at = ? WHERE task_id = ? AND status = 'MERGE_VERIFYING'",
            (utc_now_iso(), check["task_id"]),
        )
        events.append(self._emit_event(
            conn=conn, event_type="task.merge_conflict", severity="WARN", project_id=check["project_id"],
            run_id=check["run_id"], task_id=check["task_id"], attempt_no=check["attempt_no"], actor_kind="broker",
            actor_id="merge-check", summary=summary,
            payload={"kind": kind, "check_id": check["check_id"], "conflict_files": result.get("conflict_files", []),
                     "failed_checks": result.get("failed_checks", []), "error": result.get("error")},
        ))

    def _error_merge_check_in_tx(self, conn, check, *, summary: str, events: list[dict[str, Any]]) -> None:
        """The check could not run: an environment failure, so no retry is used and the Brain decides."""
        self._close_merge_check_in_tx(conn, check, "ERROR", {"summary": summary})
        conn.execute(
            "UPDATE tasks SET status = 'NEEDS_DECISION', updated_at = ? WHERE task_id = ? AND status = 'MERGE_VERIFYING'",
            (utc_now_iso(), check["task_id"]),
        )
        events.append(self._emit_event(
            conn=conn, event_type="task.needs_decision", severity="WARN", project_id=check["project_id"],
            run_id=check["run_id"], task_id=check["task_id"], attempt_no=check["attempt_no"], actor_kind="broker",
            actor_id="merge-check",
            summary=f"{summary}; the integration branch did not move. Accept again to re-run the merge check.",
            payload={"kind": "merge_check_error", "check_id": check["check_id"]},
        ))

    def _cancel_merge_checks_in_tx(self, conn, task_id: str) -> None:
        """A task closed while its merge was pending (cancel, drop, run cancel): drop the check and its branch."""
        for check in conn.execute(
            "SELECT * FROM merge_checks WHERE task_id = ? AND status IN ('QUEUED', 'RUNNING')", (task_id,),
        ).fetchall():
            self._close_merge_check_in_tx(conn, check, "CANCELLED", {"summary": "Task closed"})
            if check["diag_id"]:
                conn.execute(
                    "UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE diag_id = ? "
                    "AND status IN ('PENDING', 'RUNNING')",
                    (utc_now_iso(), check["diag_id"]),
                )

    def complete_merge_check(self, *, diag_id: str, result: dict[str, Any]) -> None:
        """Apply a Worker's `verify_merge` result: advance integration on a pass, otherwise send the task back."""
        events: list[dict[str, Any]] = []
        unlocked: list[str] = []
        project_id = None
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            check = conn.execute(
                "SELECT * FROM merge_checks WHERE diag_id = ? AND status = 'RUNNING'", (diag_id,),
            ).fetchone()
            if not check:
                return  # cancelled, timed out or already applied
            project_id = check["project_id"]
            task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (check["task_id"],)).fetchone()
            checks = list(result.get("checks") or [])
            if not task or task["status"] != "MERGE_VERIFYING":
                # Closed some other way meanwhile: never revive the task or move integration for it.
                self._close_merge_check_in_tx(conn, check, "CANCELLED", {"summary": "Task no longer pending"})
                result = {"_ignored": True}
            # The merge diagnostic projects skipped Harness results with a null exit code.
            skipped = [c for c in checks if "exit_code" in c and c["exit_code"] is None]
            failed = [
                {"name": c.get("name"), "exit_code": c.get("exit_code"), "detail": str(c.get("detail") or "")[:300]}
                for c in checks if not c.get("passed") and c.get("exit_code", 0) is not None
            ]
            if result.get("_ignored"):
                pass
            elif result.get("environment_error"):
                self._error_merge_check_in_tx(
                    conn, check, events=events,
                    summary=f"Merge check for '{check['task_id']}' could not run: {result['environment_error']}"[:500],
                )
            elif str(result.get("status", "")).upper() != "PASSED":
                names = ", ".join(str(f["name"]) for f in failed) or "verification"
                self._fail_merge_check_in_tx(
                    conn, check, kind="post_merge_verification", events=events,
                    summary=f"Merge result of '{check['task_id']}' failed post-merge verification: {names}",
                    result={"failed_checks": failed, **({"skipped_checks": skipped} if skipped else {})},
                )
            else:
                project = self.get_project(project_id)
                integration_branch = project["config"]["git"].get("integration_branch", "agent/integration")
                bare = self.config.bare_repos_dir / f"{project_id}.git"
                if advance_branch(bare, integration_branch, check["candidate_commit"], check["base_commit"]):
                    self._close_merge_check_in_tx(conn, check, "PASSED", {"checks": checks})
                    unlocked = self._finalize_acceptance_in_tx(
                        conn, project_id=project_id, task=task, attempt_no=check["attempt_no"],
                        merged_commit=check["candidate_commit"], review_summary=check["review_summary"] or "",
                        actor_id=check["actor_id"] or "operator", events=events,
                        payload_extra={"post_merge_check": check["check_id"]},
                        own_merge=check["candidate_commit"] != check["base_commit"],
                    )
                elif check["rebuilds"] < MERGE_CHECK_MAX_REBUILDS:
                    # The integration branch moved (e.g. an operator sync): rebuild on the new head and verify again.
                    delete_branch(bare, check["stage_branch"])
                    conn.execute(
                        "UPDATE merge_checks SET rebuilds = rebuilds + 1, status = 'QUEUED' WHERE check_id = ?",
                        (check["check_id"],),
                    )
                    self._start_merge_check_in_tx(conn, check["check_id"], events=events)
                else:
                    self._fail_merge_check_in_tx(
                        conn, check, kind="integration_moved", events=events,
                        summary=f"Integration branch kept moving while '{check['task_id']}' was verified",
                        result={"error": "integration branch moved"},
                    )
        self._after_merge_check(project_id, events, unlocked)

    def _after_merge_check(self, project_id: str | None, events: list[dict[str, Any]], unlocked: list[str]) -> None:
        if events:
            self._broadcast_events(events, project_id)
        self._notify_workers_of_queued(unlocked)
        self._flush_merge_signals()
        if project_id:
            self._advance_merge_queue(project_id)

    def _advance_merge_queue(self, project_id: str) -> None:
        """Start the oldest queued check of the project when none is running."""
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            while not conn.execute(
                "SELECT 1 FROM merge_checks WHERE project_id = ? AND status = 'RUNNING'", (project_id,),
            ).fetchone():
                nxt = conn.execute(
                    "SELECT * FROM merge_checks WHERE project_id = ? AND status = 'QUEUED' ORDER BY rowid LIMIT 1",
                    (project_id,),
                ).fetchone()
                if not nxt:
                    break
                task = conn.execute("SELECT status FROM tasks WHERE task_id = ?", (nxt["task_id"],)).fetchone()
                if not task or task["status"] != "MERGE_VERIFYING":
                    self._close_merge_check_in_tx(conn, nxt, "CANCELLED", {"summary": "Task no longer pending"})
                    continue
                self._start_merge_check_in_tx(conn, nxt["check_id"], events=events)
        if events:
            self._broadcast_events(events, project_id)
        self._flush_merge_signals()

    def reap_merge_checks(self, *, now_ts: float | None = None) -> None:
        """Bound every check (invariant 7): past its deadline it is an environment failure. Then refill queues."""
        current = now_ts if now_ts is not None else time.time()
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for check in conn.execute(
                "SELECT * FROM merge_checks WHERE status = 'RUNNING' AND deadline_ts < ?", (current,),
            ).fetchall():
                if check["diag_id"]:
                    conn.execute(
                        "UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE diag_id = ? "
                        "AND status IN ('PENDING', 'RUNNING')",
                        (utc_now_iso(), check["diag_id"]),
                    )
                self._error_merge_check_in_tx(
                    conn, check, events=events,
                    summary=f"Merge check for '{check['task_id']}' got no result from node "
                    f"'{check['node_id']}' before its deadline",
                )
            projects = [r["project_id"] for r in conn.execute(
                "SELECT DISTINCT project_id FROM merge_checks WHERE status = 'QUEUED'"
            ).fetchall()]
        if events:
            for ev in events:
                self._broadcast_events([ev], ev.get("project_id"))
        for pid in projects:
            self._advance_merge_queue(pid)
