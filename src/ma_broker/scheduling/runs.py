"""Runs and task DAGs: creation, idempotent submission, cycle checks, snapshots and overviews."""

from __future__ import annotations

import copy
import uuid
from collections import deque
from datetime import datetime, timezone
from sqlite3 import Row
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.messages import tr

from ma_broker.scheduling.brain_stall import epoch_iso
from ma_broker.scheduling.brains import BrainOwnershipError
from ma_broker.scheduling.common import (
    TERMINAL_TASK_STATUSES, PolicyViolationError, StateConflictError, decode_task_escalation,
    fill_default_verification, validate_autonomy,
)
from ma_core.usage import add_usage
from ma_broker.scheduling.cross_review import check_review_spec_in_tx
from ma_broker.scheduling.explore import check_explore_spec_in_tx
from ma_broker.scheduling.plan_growth import (
    absorb_additions_in_tx, place_submission_in_tx, submission_awaiting_approval,
)
from ma_broker.scheduling.run_checks import closing_check_commands
from ma_broker.scheduling.task_scope import (
    check_brain_guardrails_in_tx, cross_run_conflicts, dispatch_scope_overlaps, dispatch_scope_waits,
)
from ma_broker.scheduling.task_effort import EFFORT_GUIDANCE
from ma_broker.scheduling.task_permission import PERMISSION_GUIDANCE, settle_level
from ma_broker.scheduling.verification import validate_task_spec, validate_task_verification


# What the run overview reads of an attempt's report.
_REPORT_FIELDS = ("status", "summary", "verification_results", "hygiene_checks", "metrics", "git")


def _run_view(run: Row | dict[str, Any]) -> dict[str, Any]:
    view = dict(run)
    view["attempt_budget_used"] = view["total_attempts"] - view.pop("attempt_budget_baseline")
    view.pop("plan_turn")
    return view


class RunsMixin:
    def create_or_update_run(
        self,
        *,
        project_id: str,
        title: str = "Automated Run",
        goal: str,
        base_branch: str | None = None,
        auto_merge_low_risk: bool = False,
        run_id: str | None = None,
        brain_id: str | None = None,
        planning_brain_id: str | None = None,
        autonomy: str | None = None,
        conversation_id: str | None = None,
        from_message_id: str | None = None,
        self_start: bool = False,
        direct: bool = False,
        change_planner: bool = False,
    ) -> dict[str, Any]:
        """Create a run, or update an existing one's title and goal.

        `direct`: the operator dispatches its tasks, so its Brain only reviews them and is not asked for a plan
        (`dispatch_conversation_task`).

        F54: `from_message_id` starts a Brain proposal in its conversation; `self_start` is the Brain starting its own
        proposal while it answers an operator message (`_check_start_from_message_in_tx`). A new run without an
        `autonomy` takes its conversation's. F61: a new run records the canvas it starts on: its conversation's, else
        the canvas governing the project now. An update leaves it alone.

        `change_planner`: the conversation goes to `planning_brain_id` first, in the same transaction.
        """
        if autonomy is not None:
            validate_autonomy(autonomy)
        if self_start and (brain_id is None or from_message_id is None):
            raise ValueError("A Brain starts a run itself only from its proposal")
        proj = self.get_project(project_id)
        if not proj:
            raise ValueError(f"Project '{project_id}' not found")
        git_cfg = proj["config"]["git"]
        branch = base_branch or git_cfg.get("integration_branch", "agent/integration")

        base_commit = proj["integration_commit"] or "HEAD"
        rid = run_id or f"run-{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()
        events: list[dict[str, Any]] = []

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_brain_run_owner(conn, project_id, brain_id, run_id=rid, allow_new=True)
            existing = conn.execute(
                "SELECT project_id, owner_brain_id, autonomy FROM runs WHERE run_id = ?", (rid,),
            ).fetchone()
            if existing and existing["project_id"] != project_id:
                # Run IDs are global: never let one project's request update another project's run (F15).
                raise StateConflictError(f"Run '{rid}' belongs to project '{existing['project_id']}'")
            if existing and brain_id is not None and autonomy is not None and autonomy != existing["autonomy"]:
                raise BrainOwnershipError("Only the operator may change an existing run's autonomy")
            if not existing and proj.get("archived_at"):
                raise StateConflictError(f"Project '{project_id}' is archived; unarchive it before starting new work")
            if not self_start:
                self._check_turn_scope_in_tx(conn, brain_id, rid if existing else None)
            if from_message_id is not None:
                if existing or conversation_id is None:
                    raise ValueError("A proposal starts a new run in its conversation")
                self._check_start_from_message_in_tx(
                    conn, conversation_id, from_message_id, self_start_brain=brain_id if self_start else None,
                )
            if branch in git_cfg.get("protected_branches", ["main", "master"]):
                raise PolicyViolationError(f"Cannot base automated Run directly on protected branch '{branch}'")
            if change_planner:
                talk = self._require_conversation_in_tx(conn, conversation_id, open_only=True)
                events += self._change_planner_in_tx(conn, talk, planning_brain_id)
            if planning_brain_id is not None:
                self._require_active_brain_for_project(conn, planning_brain_id, project_id)
                if existing and existing["owner_brain_id"] != planning_brain_id:
                    raise StateConflictError(f"Run '{rid}' already exists. Use run ownership transfer to assign its Brain.")
            if conversation_id is not None:
                self._attach_run_to_conversation_in_tx(
                    conn, conversation_id, project_id=project_id, brain_id=planning_brain_id or brain_id,
                    existing=existing is not None, autonomy=autonomy,
                )
            conn.execute(
                """
                INSERT INTO runs (run_id, project_id, title, goal, base_branch, base_commit, status, auto_merge_low_risk,
                                  started_at, owner_brain_id, autonomy, conversation_id, started_from_message_id,
                                  allowed_agents_json, verification_json, canvas_id)
                VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?,
                        COALESCE(?, (SELECT autonomy FROM conversations WHERE conversation_id = ?), 'semi'), ?, ?,
                        (SELECT allowed_agents_json FROM conversations WHERE conversation_id = ?),
                        (SELECT verification_json FROM conversations WHERE conversation_id = ?),
                        COALESCE((SELECT canvas_id FROM conversations WHERE conversation_id = ?), ?))
                ON CONFLICT(run_id) DO UPDATE SET
                    title = excluded.title,
                    goal = excluded.goal,
                    auto_merge_low_risk = excluded.auto_merge_low_risk,
                    autonomy = COALESCE(?, runs.autonomy)
                """,
                (rid, project_id, title, goal, branch, base_commit, 1 if auto_merge_low_risk else 0, now,
                 planning_brain_id or brain_id, autonomy, conversation_id, conversation_id, from_message_id,
                 conversation_id, conversation_id, conversation_id, self._governing_canvas_in_tx(conn, project_id), autonomy),
            )
            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="run.started",
                    severity="INFO",
                    project_id=project_id,
                    run_id=rid,
                    actor_kind="human" if planning_brain_id else "claude_brain",
                    actor_id=brain_id or "operator",
                    summary=f"Run '{rid}' started: {title}",
                    payload={
                        "base_branch": branch, "base_commit": base_commit,
                        **({"conversation_id": conversation_id} if conversation_id else {}),
                        **({"from_message_id": from_message_id} if from_message_id else {}),
                        **({"direct": True} if direct else {}),
                    },
                )
            )
            if planning_brain_id is not None and not existing and not direct:
                events.append(self._emit_run_planning_requested(
                    conn, project_id=project_id, run_id=rid, title=title, goal=goal, brain_id=planning_brain_id,
                    conversation_id=conversation_id,
                ))
        self._broadcast_events(events, project_id)
        return self.get_run(rid)  # type: ignore[return-value]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        run = self.storage.query_one("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        return _run_view(run) if run else None

    def write_milestone_report(
        self, *, project_id: str, run_id: str, brain_id: str, title: str, summary_md: str,
    ) -> dict[str, Any]:
        # Match the operator message budget so reports stay short enough to read in the UI.
        if not title.strip() or len(title) > 200:
            raise ValueError("Report title must contain text and be at most 200 characters")
        if not summary_md.strip() or len(summary_md) > 4000:
            raise ValueError("Report summary must contain text and be at most 4000 characters")
        with self.storage.transaction() as conn:
            self._require_brain_run_owner(conn, project_id, brain_id, run_id=run_id)
            report_id = conn.execute(
                "INSERT INTO milestone_reports (run_id, brain_id, title, summary_md, created_at) VALUES (?, ?, ?, ?, ?)",
                (run_id, brain_id, title, summary_md, utc_now_iso()),
            ).lastrowid
            event = self._emit_event(
                conn=conn, event_type="run.milestone_report", severity="INFO", project_id=project_id, run_id=run_id,
                actor_kind="claude_brain", actor_id=brain_id, summary=f"Milestone report: {title}",
                payload={"report_id": report_id},
            )
        self._broadcast_events([event])
        return {"report_id": report_id, "project_id": project_id, "run_id": run_id}

    def list_milestone_reports(self, run_id: str) -> list[dict[str, Any]]:
        return self.storage.query_all(
            "SELECT * FROM milestone_reports WHERE run_id = ? ORDER BY report_id", (run_id,),
        )

    def set_run_autonomy(self, run_id: str, autonomy: str) -> dict[str, Any]:
        validate_autonomy(autonomy)
        with self.storage.transaction() as conn:
            conn.execute("UPDATE runs SET autonomy = ? WHERE run_id = ?", (autonomy, run_id))
            run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run is None:
                raise ValueError(f"Run '{run_id}' not found")
            if run["conversation_id"]:  # F54: one autonomy per conversation, shown on both
                conn.execute(
                    "UPDATE conversations SET autonomy = ?, updated_at = ? WHERE conversation_id = ?",
                    (autonomy, utc_now_iso(), run["conversation_id"]),
                )
        return _run_view(run)

    def approve_run_dag(self, run_id: str, task_ids: list[str] | None = None) -> dict[str, Any]:
        queued_ids: list[str] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._run_for_dag_decision(conn, run_id)
            pending = {
                row["task_id"]: row["next_status"]
                for row in conn.execute(
                    """
                    SELECT t.task_id, CASE WHEN EXISTS (
                        SELECT 1 FROM task_deps d LEFT JOIN tasks p
                          ON p.task_id = d.depends_on_task_id AND p.project_id = t.project_id
                        WHERE d.task_id = t.task_id AND p.status IS NOT 'ACCEPTED'
                    ) THEN 'BLOCKED_DEPS' ELSE 'QUEUED' END AS next_status
                    FROM tasks t WHERE t.run_id = ? AND t.status = 'AWAITING_APPROVAL'
                    ORDER BY t.rowid
                    """,
                    (run_id,),
                )
            }
            selected = list(pending) if task_ids is None else list(dict.fromkeys(task_ids))
            if any(task_id not in pending for task_id in selected):
                raise StateConflictError("All selected tasks must be awaiting approval in this run")
            now = utc_now_iso()
            for task_id in selected:
                status = pending[task_id]
                conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ?, dag_approval_required = 0 WHERE task_id = ?",
                    (status, now, task_id),
                )
                if status == "QUEUED":
                    queued_ids.append(task_id)
            if selected:
                absorb_additions_in_tx(conn, run_id)
        self._notify_workers_of_queued(queued_ids)
        return {"run_id": run_id, "approved_task_ids": selected, "queued_task_ids": queued_ids}

    def reject_run_dag(self, run_id: str, feedback: str) -> dict[str, Any]:
        feedback = feedback.strip()
        if not feedback:
            raise ValueError("Rejection feedback is required")
        events: list[dict[str, Any]] = []
        rejection_event = None
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = self._run_for_dag_decision(conn, run_id)
            project_id = run["project_id"]
            now = utc_now_iso()
            dropped_ids = [row["task_id"] for row in conn.execute(
                "SELECT task_id FROM tasks WHERE run_id = ? AND status = 'AWAITING_APPROVAL' ORDER BY rowid",
                (run_id,),
            )]
            if dropped_ids:
                conn.execute(
                    "UPDATE tasks SET status = 'DROPPED', updated_at = ? "
                    "WHERE run_id = ? AND status = 'AWAITING_APPROVAL'",
                    (now, run_id),
                )
                rejection_event = self._emit_event(
                    conn=conn, event_type="run.dag_rejected", severity="WARN",
                    project_id=project_id, run_id=run_id, actor_kind="human", actor_id="operator",
                    summary=f"Operator rejected the proposed tasks for run '{run_id}'",
                    payload={"feedback": feedback, "target_brain_id": run["owner_brain_id"],
                             "dropped_task_ids": dropped_ids},
                )
                self._complete_run_if_settled_in_tx(
                    conn, project_id=project_id, run_id=run_id, now=now, events=events,
                    summary=f"Run '{run_id}' completed", payload={},
                )
        if rejection_event is not None:
            self._broadcast_events([rejection_event])
        self._broadcast_events(events, project_id)
        return {"run_id": run_id, "dropped_task_ids": dropped_ids}

    @staticmethod
    def _run_for_dag_decision(conn, run_id: str):
        run = conn.execute("SELECT project_id, owner_brain_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run is None:
            raise LookupError(f"Run '{run_id}' not found")
        return run

    def _complete_brain_runs_in_tx(
        self, conn, brain_id: str, events: list[dict[str, Any]], *, planner_stopped: bool = False,
    ) -> None:
        """Settle the Brain's active runs at a turn boundary. `planner_stopped`: the operator ended that turn, so a run
        that completes here does not wake the Brain again for its report."""
        now = utc_now_iso()
        runs = conn.execute(
            "SELECT run_id, project_id FROM runs WHERE owner_brain_id = ? AND status = 'ACTIVE'",
            (brain_id,),
        ).fetchall()
        for run in runs:
            run_id = run["run_id"]
            self._complete_run_if_settled_in_tx(
                conn, project_id=run["project_id"], run_id=run_id, now=now, events=events,
                summary=f"Run '{run_id}' completed", payload={"planner_stopped": True} if planner_stopped else {},
            )

    def _complete_run_if_settled_in_tx(
        self, conn, *, project_id: str, run_id: str, now: str, events: list[dict[str, Any]],
        summary: str, payload: dict[str, Any], closing_check: dict[str, Any] | None = None,
    ) -> None:
        """Complete a run whose tasks have all finished, after its closing check (B100 ②) when one applies.

        `closing_check` is passed when that check already ended (or the run is finished despite it); it is recorded on
        the completion instead of starting another check.
        """
        placeholders = ", ".join("?" for _ in TERMINAL_TASK_STATUSES)
        settled = conn.execute(
            f"""
            SELECT status FROM runs
            WHERE run_id = ? AND status != 'COMPLETED'
              AND EXISTS (
                  SELECT 1 FROM tasks WHERE run_id = runs.run_id AND status != 'DROPPED'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM tasks WHERE run_id = runs.run_id AND status NOT IN ({placeholders})
              )
            """,
            (run_id, *TERMINAL_TASK_STATUSES),
        ).fetchone()
        if not settled:
            return
        if closing_check is None:
            if settled["status"] == "VERIFYING":
                return  # already waiting for its closing check
            hold, closing_check = self._start_run_check_in_tx(
                conn, project_id=project_id, run_id=run_id, run_status=settled["status"], events=events,
            )
            if hold:
                return
        updated = conn.execute(
            "UPDATE runs SET status = 'COMPLETED', finished_at = ? WHERE run_id = ? AND status != 'COMPLETED'",
            (now, run_id),
        )
        if updated.rowcount:
            task_ids_by_status = {"FAILED_EXHAUSTED": [], "DROPPED": []}
            for row in conn.execute(
                "SELECT task_id, status FROM tasks WHERE run_id = ? AND status IN ('FAILED_EXHAUSTED', 'DROPPED')"
                " ORDER BY task_id",
                (run_id,),
            ):
                task_ids_by_status[row["status"]].append(row["task_id"])
            exhausted = task_ids_by_status["FAILED_EXHAUSTED"]
            dropped = task_ids_by_status["DROPPED"]
            severity = "SUCCESS"
            if exhausted or dropped:
                severity = "WARN"
                details = [
                    f"{len(task_ids)} {label} task(s): {', '.join(task_ids)}"
                    for label, task_ids in (("exhausted", exhausted), ("dropped", dropped))
                    if task_ids
                ]
                summary = f"Run '{run_id}' finished with " + "; ".join(details)
                payload = {**payload, "exhausted_task_ids": exhausted, "dropped_task_ids": dropped}
            if closing_check is not None:
                payload = {**payload, "closing_check": closing_check}
                if closing_check["status"] != "PASSED":
                    severity = "WARN"
                    if closing_check.get("finished_by"):
                        summary += f"; closing check failed, finished by {closing_check['finished_by']}: "
                        summary += closing_check.get("reason", "")
                    else:
                        summary += f"; closing check could not run: {closing_check.get('summary', '')}"
            elif self._run_check_skipped_in_tx(conn, project_id, run_id):
                summary += "; closing check skipped: no task of this run merged a commit"
                payload = {**payload, "closing_check_skipped": "no_merged_commits"}
            self._record_pr_completion_in_tx(conn, project_id, run_id, payload)
            # A circuit opened for this run would otherwise stay open with nothing left to resume (B19):
            # close it when no other open or paused run remains in the project.
            other_open = conn.execute(
                "SELECT 1 FROM runs WHERE project_id = ? AND run_id != ? AND status IN "
                "('ACTIVE', 'PLANNING', 'PAUSED_CIRCUIT_OPEN', 'PAUSED_ENVIRONMENT', 'VERIFYING') LIMIT 1",
                (project_id, run_id),
            ).fetchone()
            if not other_open:
                closed = conn.execute(
                    "UPDATE projects SET circuit_state = 'CLOSED', consecutive_failures = 0, updated_at = ? "
                    "WHERE project_id = ? AND circuit_state = 'OPEN'",
                    (now, project_id),
                )
                if closed.rowcount:
                    payload = {**payload, "circuit_closed": True}
            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="run.completed",
                    severity=severity,
                    project_id=project_id,
                    run_id=run_id,
                    actor_kind="broker",
                    actor_id="scheduler",
                    summary=summary[:500],
                    payload=payload,
                )
            )

    @staticmethod
    def _validate_dag_acyclic(tasks: list[dict[str, Any]]) -> None:
        task_ids = {t["task_id"] for t in tasks}
        indeg: dict[str, int] = {tid: 0 for tid in task_ids}
        adj: dict[str, list[str]] = {tid: [] for tid in task_ids}
        for t in tasks:
            for dep in t.get("depends_on", []):
                if dep in task_ids:
                    adj[dep].append(t["task_id"])
                    indeg[t["task_id"]] += 1

        q = deque([tid for tid, deg in indeg.items() if deg == 0])
        visited = 0
        while q:
            u = q.popleft()
            visited += 1
            for v in adj[u]:
                indeg[v] -= 1
                if indeg[v] == 0:
                    q.append(v)
        if visited != len(task_ids):
            raise ValueError("Task DAG contains a dependency cycle")

    def validate_task_dag(
        self,
        *,
        project_id: str,
        run_id: str,
        tasks: list[dict[str, Any]],
        brain_id: str | None = None,
    ) -> None:
        """Run submit_task_dag's checks without writing, so a caller can refuse before creating the run (B56).

        Raises what submit_task_dag would: SchemaValidationError/ValueError, PolicyViolationError, StateConflictError.
        """
        proj = self.get_project(project_id)
        if not proj:
            raise ValueError(f"Project '{project_id}' not found")
        # The policy check rewrites specs (topology block, clean-diff rule): check copies, leave the caller's alone.
        tasks = [copy.deepcopy(spec) for spec in tasks]
        with self.storage.transaction() as conn:
            self._check_task_specs_in_tx(conn, proj, run_id, tasks, brain_id)
            self._preflight_new_tasks_in_tx(conn, project_id, run_id, tasks)

    def _check_task_specs_in_tx(
        self, conn, proj: dict[str, Any], run_id: str, tasks: list[dict[str, Any]], brain_id: str | None,
    ) -> dict[str, str]:
        """Project state, schema, run match, topology policy, start commits and acyclicity; returns the start commits
        of REVIEW tasks (F31) and of tasks continuing an exploration (F69)."""
        project_id = proj["project_id"]
        if not proj["integration_commit"]:
            raise StateConflictError(f"Project '{project_id}' has no code yet; finish its import first")
        if proj.get("archived_at"):
            raise StateConflictError(f"Project '{project_id}' is archived; unarchive it before starting new work")
        review_bases: dict[str, str] = {}  # F31: a REVIEW starts from the commit it reviews
        run = conn.execute("SELECT verification_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        # F54: a conversation's run may carry its own default verification, chosen by the operator
        defaults = (
            self.storage.loads(run["verification_json"] if run else None, None)
            or proj["config"].get("default_verification_commands") or []
        )
        effort_choice = brain_id is None or self.get_brain_config(brain_id)["allow_effort_choice"]  # F72
        for raw_spec in tasks:
            settle_level(raw_spec)
            fill_default_verification(raw_spec, defaults)
            if not effort_choice:
                raw_spec.pop("reasoning_effort", None)
            validate_task_spec(raw_spec)
            if raw_spec["project_id"] != project_id or raw_spec["run_id"] != run_id:
                raise ValueError(f"Task '{raw_spec['task_id']}' project_id/run_id mismatch")
            self._enforce_topology_policy(project_id, raw_spec, brain_id=brain_id)
            self._require_run_agent_in_tx(conn, run_id, raw_spec["target_agent"], brain_id)
            review_base = check_review_spec_in_tx(conn, project_id, raw_spec)
            if review_base:
                review_bases[raw_spec["task_id"]] = review_base
            # F69: a task continuing an accepted exploration starts from its head
            stored = conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (raw_spec["task_id"],)).fetchone()
            explore_base = check_explore_spec_in_tx(conn, project_id, raw_spec, new=stored is None)
            if explore_base:
                review_bases[raw_spec["task_id"]] = explore_base
        self._validate_dag_acyclic(tasks)
        if brain_id is not None:  # F57: a Brain's decisions pass framework checks; operators are not limited
            check_brain_guardrails_in_tx(conn, proj["config"], run_id, tasks)
        return review_bases

    def _preflight_new_tasks_in_tx(
        self, conn, project_id: str, run_id: str, tasks: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        new_specs = []
        profiles_by_agent: dict[str, list[dict[str, Any]]] = {}
        check_programs = not self._project_prepares_in_tx(conn, project_id)
        for spec in tasks:
            existing = conn.execute(
                "SELECT project_id, run_id, spec_json FROM tasks WHERE task_id = ?", (spec["task_id"],)
            ).fetchone()
            if existing is None:
                new_specs.append(spec)
            elif (
                existing["project_id"] != project_id
                or existing["run_id"] != run_id
                or self.storage.loads(existing["spec_json"]) != spec
            ):
                raise StateConflictError(
                    f"task_id '{spec['task_id']}' already exists (project '{existing['project_id']}', "
                    f"run '{existing['run_id']}') with a different spec; task ids must be unique, pick a new one"
                )
        self._require_source_scope(project_id, new_specs)
        # Replays do not create work and must still succeed after a Worker's registration changes.
        for spec in new_specs:
            if spec["verification"]["commands"]:
                agent_id = spec["target_agent"]
                if agent_id not in profiles_by_agent:
                    profiles_by_agent[agent_id] = self._verification_profiles_in_tx(conn, agent_id)
                validate_task_verification(spec, profiles_by_agent[agent_id], check_programs=check_programs)
        return new_specs

    def submit_task_dag(
        self,
        *,
        project_id: str,
        run_id: str,
        tasks: list[dict[str, Any]],
        brain_id: str | None = None,
        retry_contexts: dict[str, dict[str, Any]] | None = None,
        granted: bool = False,
        accept_gaps: bool = False,
    ) -> dict[str, Any]:
        """Submit tasks to a run. `retry_contexts` (Broker-internal, B136): a task's starting context, stored in the
        same transaction so no Worker can claim the task without it.

        `granted` and `accept_gaps` are the operator's own words, set by the routes only the operator uses: the
        permission level a task names was picked by hand, and what its agent cannot hold was read and accepted."""
        proj = self.get_project(project_id)
        if not proj:
            raise ValueError(f"Project '{project_id}' not found")
        guardrails = proj["config"]["guardrails"]
        default_retries = int(guardrails.get("max_retries_per_task", 3))
        events: list[dict[str, Any]] = []
        queued_ids: list[str] = []

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_brain_run_owner(conn, project_id, brain_id, run_id=run_id)
            run = self.get_run(run_id)
            if not run or run["project_id"] != project_id:
                raise ValueError(f"Run '{run_id}' not found for project '{project_id}'")
            review_bases = self._check_task_specs_in_tx(conn, proj, run_id, tasks, brain_id)

            new_specs = self._preflight_new_tasks_in_tx(conn, project_id, run_id, tasks)
            warnings = [
                tr("scope.wildcard", task_id=spec["task_id"])
                for spec in tasks if "**/*" in spec.get("scope", {}).get("paths", [])
            ]

            def submission_result() -> dict[str, Any]:
                waits = dispatch_scope_waits(conn, tasks)
                growth = submission_awaiting_approval(conn, run_id, [t["task_id"] for t in tasks])
                return {
                    "task_ids": [t["task_id"] for t in tasks],
                    "queued_task_ids": queued_ids,
                    "dag_valid": True,
                    "scope_overlaps": dispatch_scope_overlaps(conn, project_id, tasks),
                    **({"scope_waits": waits} if waits else {}),
                    **({"awaiting_approval": growth} if growth else {}),
                    **({"warnings": warnings} if warnings else {}),
                }

            if not new_specs:
                return submission_result()

            # F54 pure chat: in its conversation's turn a Brain dispatches only into that conversation's runs, and
            # it never adds tasks to a finished conversation run (that is a new run, which it proposes).
            self._check_turn_scope_in_tx(conn, brain_id, run_id)
            if brain_id is not None:
                self._check_run_reopen_in_tx(conn, run_id, brain_id=brain_id)
                self._check_direct_run_in_tx(conn, run_id, new_specs)
            self._require_turn_code_in_tx(conn, brain_id, project_id)
            if proj["config"].get("scope_overlap_policy") == "reject":
                conflicts = cross_run_conflicts(dispatch_scope_overlaps(conn, project_id, new_specs), new_specs)
                if conflicts:
                    detail = "; ".join(
                        f"'{c['task_id']}' overlaps '{c['other_task_id']}' of run '{c['other_run_id']}' "
                        f"(owner {c['other_run_owner']}) on {', '.join(c['patterns'])}"
                        for c in conflicts
                    )
                    raise StateConflictError(tr("scope.overlap_rejected", detail=detail))

            existing_accepted = {
                row["task_id"]
                for row in conn.execute(
                    "SELECT task_id FROM tasks WHERE project_id = ? AND status = 'ACCEPTED'", (project_id,)
                ).fetchall()
            }
            now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            plan_role, plan_grew = place_submission_in_tx(
                conn, run_id=run_id, autonomy=run["autonomy"], brain_id=brain_id, new_tasks=len(new_specs),
            )
            awaiting_approval = plan_grew or (brain_id is not None and run["autonomy"] == "suggest")
            for spec in new_specs:
                tid = spec["task_id"]
                deps = spec.get("depends_on", [])
                all_deps_done = all(d in existing_accepted for d in deps)
                status = "QUEUED" if (not deps or all_deps_done) else "BLOCKED_DEPS"
                if awaiting_approval:
                    status = "AWAITING_APPROVAL"
                if status == "QUEUED":
                    queued_ids.append(tid)
                max_retries = int(spec.get("execution_limits", {}).get("max_retries", default_retries))
                conn.execute(
                    """
                    INSERT INTO tasks (task_id, project_id, run_id, title, task_type, priority, target_agent, dispatcher,
                        routing_rationale, spec_json, status, dag_approval_required, plan_role, attempt_no, max_retries,
                        base_commit, permission_granted, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        project_id,
                        run_id,
                        spec["title"],
                        spec["task_type"],
                        int(spec.get("priority", 50)),
                        spec["target_agent"],
                        brain_id or "operator",
                        spec.get("routing_rationale"),
                        self.storage.dumps(spec),
                        status,
                        awaiting_approval,
                        plan_role,
                        max_retries,
                        review_bases.get(tid) or spec.get("base_commit"),
                        spec.get("permission_level") if granted else None,
                        now,
                        now,
                    ),
                )
                if accept_gaps:
                    self._accept_dispatch_in_tx(conn, spec, project_id)
                for dep in deps:
                    conn.execute(
                        "INSERT OR IGNORE INTO task_deps (task_id, depends_on_task_id) VALUES (?, ?)",
                        (tid, dep),
                    )
                if (retry_contexts or {}).get(tid):
                    conn.execute(
                        "UPDATE tasks SET retry_context_json = ? WHERE task_id = ?",
                        (self.storage.dumps(retry_contexts[tid]), tid),
                    )
                events.append(
                    self._emit_event(
                        conn=conn,
                        event_type="task.created",
                        severity="INFO",
                        project_id=project_id,
                        run_id=run_id,
                        task_id=tid,
                        actor_kind="claude_brain",
                        actor_id=brain_id or "operator",
                        summary=f"Task '{tid}' ({spec['title']}) -> {spec['target_agent']} [{status}]",
                        payload={"target_agent": spec["target_agent"], "status": status},
                    )
                )
            result = submission_result()
            if run["status"] in ("COMPLETED", "VERIFYING"):
                self._check_run_reopen_in_tx(conn, run_id)
                self._cancel_run_checks_in_tx(conn, run_id)
                conn.execute("UPDATE runs SET status = 'ACTIVE', finished_at = NULL WHERE run_id = ?", (run_id,))
                events.append(self._emit_event(
                    conn=conn, event_type="run.reopened", severity="INFO", project_id=project_id, run_id=run_id,
                    actor_kind="claude_brain" if brain_id is not None else "human", actor_id=brain_id or "operator",
                    summary=f"Run '{run_id}' reopened with {len(new_specs)} new task(s)",
                    payload={"previous_finished_at": run["finished_at"], "new_task_count": len(new_specs)},
                ))

        self._broadcast_events(events, project_id)
        self._notify_workers_of_queued(queued_ids)
        return result

    def _notify_workers_of_queued(self, task_ids: list[str]) -> None:
        if not task_ids:
            return
        nodes = self.storage.query_all("SELECT node_id FROM worker_nodes WHERE status = 'ONLINE'")
        for n in nodes:
            self._push_worker_signal(n["node_id"], {"type": "task.available", "task_ids": task_ids})

    def get_project_snapshot(
        self, project_id: str, run_id: str | None = None, *, include_archived: bool = False,
        brain_id: str | None = None,
    ) -> dict[str, Any]:
        proj = self.get_project(project_id)
        if not proj:
            raise ValueError(f"Project '{project_id}' not found")
        if run_id:
            run = self.get_run(run_id)
        else:
            row = self.storage.query_one(
                "SELECT * FROM runs WHERE project_id = ?"
                + ("" if include_archived else " AND archived_at IS NULL")
                + " ORDER BY started_at DESC LIMIT 1",
                (project_id,),
            )
            run = _run_view(row) if row else None
        tasks = []
        unreviewed = []
        if run:
            closing = self.latest_run_checks([run["run_id"]]).get(run["run_id"])
            if closing:
                run["closing_check"] = closing
            tasks = self.storage.query_all(
                "SELECT task_id, title, task_type, target_agent, status, attempt_no, max_retries, updated_at,"
                " not_before, needs_operator, escalation_reasons_json,"
                " json_extract(spec_json, '$.explore') AS explore, json_extract(spec_json, '$.base_from_task') AS base_from_task,"
                " json_extract(spec_json, '$.reasoning_effort') AS reasoning_effort"
                " FROM tasks WHERE run_id = ?" + ("" if include_archived else " AND archived_at IS NULL")
                + " ORDER BY created_at ASC, rowid",
                (run["run_id"],),
            )
            self._attach_waiting_reasons(tasks)
            self.attach_permissions(tasks)
            progress_by_task = self.active_task_progress(project_id=project_id)
            for task in tasks:
                task.pop("not_before", None)
                decode_task_escalation(task)
                for key in ("explore", "base_from_task", "reasoning_effort"):  # only present when set
                    if not task[key]:
                        task.pop(key)
                if "explore" in task:
                    task["explore"] = True
                if task["task_id"] in progress_by_task:
                    task["progress"] = progress_by_task[task["task_id"]]
            unreviewed = self.storage.query_all(
                """
                SELECT t.task_id FROM tasks t
                JOIN events e ON e.seq = (
                    SELECT seq FROM events WHERE task_id = t.task_id AND event_type = 'task.accepted'
                    ORDER BY seq DESC LIMIT 1
                )
                WHERE t.project_id = ? AND t.run_id = ? AND t.status = 'ACCEPTED'
                  AND (? OR t.archived_at IS NULL)
                  AND json_extract(e.event_json, '$.payload.auto_merged_unreviewed') = 1
                ORDER BY e.seq DESC LIMIT 10
                """,
                (project_id, run["run_id"], include_archived),
            )

        last_evt = self.storage.query_one(
            "SELECT seq FROM event_stream WHERE project_id = ? ORDER BY seq DESC LIMIT 1", (project_id,),
        )
        policy = self.get_topology_policy(project_id) or {}
        snapshot = {
            "project_id": project_id,
            "name": proj["name"],
            "circuit_state": proj["circuit_state"],
            "consecutive_failures": proj["consecutive_failures"],
            "integration_branch": proj["config"]["git"]["integration_branch"],
            "integration_commit": proj["integration_commit"],
            "active_run": run,
            "tasks_summary": tasks,
            "pending_review_tasks": [t for t in tasks if t["status"] in ("IN_REVIEW", "NEEDS_DECISION")],
            "topology_access": policy.get("agent_access", {}),
            "last_event_seq": last_evt["seq"] if last_evt else 0,
        }
        if sources := self.source_items(project_id):
            snapshot["sources"] = [{key: item[key] for key in ("folder", "kind", "branch")} for item in sources]
        if undone := self.undone_for_planner(project_id):
            snapshot["undone_by_operator"] = undone
        if unreviewed:
            snapshot["auto_merged_unreviewed"] = [row["task_id"] for row in unreviewed]
        if brain_id is not None:
            snapshot["pending_planning_runs"] = self.storage.query_all(
                """
                SELECT r.run_id, r.title
                FROM runs r
                WHERE r.project_id = ? AND r.owner_brain_id = ? AND r.archived_at IS NULL
                  AND r.status IN ('ACTIVE', 'PLANNING')
                  AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.run_id = r.run_id)
                ORDER BY r.started_at DESC, r.rowid DESC
                LIMIT 10
                """,
                (project_id, brain_id),
            )
            brain_config = self.get_brain_config(brain_id)
            snapshot["dispatch_targets"] = self._brain_dispatch_targets(
                policy, brain_id, self._brain_agent_id(brain_id), brain_config["allow_self_edit"],
            )
            # B179: what a task runs when its spec names no command, and what runs once at the end of the run anyway.
            own = self.storage.query_one("SELECT verification_json FROM runs WHERE run_id = ?", (run["run_id"],)) if run else None
            defaults = (own and self.storage.loads(own["verification_json"], None)) or (
                proj["config"].get("default_verification_commands") or []
            )
            several = bool(snapshot.get("sources"))

            def shown(command: dict[str, Any]) -> str:
                """With several sources the same command can stand for two folders: say in which one it runs."""
                folder = command.get("cwd_relative") or "."
                return f"{command['cmd']} (in {folder}/)" if several and folder != "." else command["cmd"]

            snapshot["checks"] = {
                "task_default": [shown(command) for command in defaults],
                "closing_check": [shown(command) for command in closing_check_commands(proj["config"])],
            }
            memory = self.memory_for_brain(project_id)  # F76
            if memory:
                snapshot["memory"] = memory
            # B158: who could take work now, so a turn looks at the whole run and not only at its events.
            snapshot["agents_now"] = self.dispatch_target_states(snapshot["dispatch_targets"])
            if policy.get("envs"):
                # A lock exists only while a command runs: an Env not listed has no command of a task running on it
                # now, which is all the Broker knows about that machine.
                snapshot["env_running"] = {
                    env_id: {"tasks": sorted({holder["task_id"] for holder in lock["holders"]}),
                             **({"waiting": len(lock["waiting"])} if lock["waiting"] else {})}
                    for env_id, lock in self.env_lock_view().items() if env_id in policy["envs"]
                }
            snapshot["permission_levels"] = PERMISSION_GUIDANCE
            if ceilings := self.other_ceilings(project_id, snapshot["dispatch_targets"]):
                snapshot["max_permission"] = ceilings
            if asks := self.levels_that_ask(project_id, snapshot["dispatch_targets"]):
                snapshot["asks_first"] = asks
            if not brain_config["self_approve_after_review"]:  # said only while it is on
                brain_config.pop("self_approve_after_review")
            if brain_config.pop("allow_effort_choice"):  # F72: while it is off, the Brain is not told about it
                snapshot["effort_choice"] = EFFORT_GUIDANCE
            snapshot.update(brain_config)
        return snapshot

    def _attempt_reports(self, attempt_ids: list[str]) -> dict[str, dict[str, Any]]:
        """The `_REPORT_FIELDS` of these attempts' reports. A report is written once, with the end of its attempt, and
        never changes, so each is decoded once: a page that is open asks for all of a project's every few seconds."""
        known = self._reports_read
        unread = [attempt_id for attempt_id in attempt_ids if attempt_id not in known]
        for start in range(0, len(unread), 400):
            batch = unread[start:start + 400]
            for row in self.storage.query_all(
                f"SELECT attempt_id, report_json FROM attempts WHERE attempt_id IN ({', '.join('?' for _ in batch)})",
                tuple(batch),
            ):
                report = self.storage.loads(row["report_json"], None) or {}
                known[row["attempt_id"]] = {field: report.get(field) for field in _REPORT_FIELDS}
        return {attempt_id: known[attempt_id] for attempt_id in attempt_ids if attempt_id in known}

    def get_project_runs_overview(
        self, project_id: str, *, event_limit: int = 50, include_archived: bool = False,
    ) -> dict[str, Any]:
        """Return all runs, enriched DAG tasks (deps, branches, verification), events & circuit state."""
        proj = self.get_project(project_id)
        if not proj:
            raise ValueError(f"Project '{project_id}' not found")

        hide = "" if include_archived else " AND archived_at IS NULL"
        hide_runs = "" if include_archived else " AND r.archived_at IS NULL"
        runs = self.storage.query_all(
            "SELECT r.*, b.last_seen_at FROM runs r LEFT JOIN brains b ON b.brain_id = r.owner_brain_id"
            f" WHERE r.project_id = ?{hide_runs} ORDER BY r.started_at DESC",
            (project_id,),
        )
        raw_tasks = self.storage.query_all(
            """
            SELECT task_id, run_id, title, task_type, priority, target_agent, dispatcher, routing_rationale,
                   status, attempt_no, max_retries, base_commit, current_lease_id,
                   not_before, created_at, updated_at, archived_at, needs_operator, escalation_reasons_json,
                   json_extract(spec_json, '$.sandbox_mode', '$.objective.summary', '$.explore', '$.reasoning_effort',
                                '$.base_from_task') AS from_spec
            FROM tasks
            WHERE project_id = ?""" + hide + """
            ORDER BY created_at ASC, rowid
            """,
            (project_id,),
        )
        self._attach_waiting_reasons(raw_tasks)
        self.attach_permissions(raw_tasks)
        dep_rows = self.storage.query_all(
            """
            SELECT d.task_id, d.depends_on_task_id
            FROM task_deps d
            JOIN tasks t ON t.task_id = d.task_id
            WHERE t.project_id = ?
            """,
            (project_id,),
        )
        deps_by_task: dict[str, list[str]] = {}
        for row in dep_rows:
            deps_by_task.setdefault(row["task_id"], []).append(row["depends_on_task_id"])

        attempt_rows = self.storage.query_all(
            "SELECT attempt_id, task_id, attempt_no, status, report_json IS NOT NULL AS reported FROM attempts "
            "WHERE project_id = ? ORDER BY attempt_no DESC",
            (project_id,),
        )
        reports = self._attempt_reports([row["attempt_id"] for row in attempt_rows if row["reported"]])
        latest_attempt_by_task: dict[str, dict[str, Any]] = {}
        usage_by_task: dict[str, dict[str, Any]] = {}
        attempt_now = {task["task_id"]: task["attempt_no"] for task in raw_tasks}
        ended_before: dict[str, dict[str, Any]] = {}  # how the attempt before the current one ended
        for row in attempt_rows:
            row["report"] = reports.get(row["attempt_id"])
            if row["attempt_no"] < attempt_now.get(row["task_id"], 0) and row["task_id"] not in ended_before:
                ended = row["report"] or {}
                ended_before[row["task_id"]] = {
                    "status": ended.get("status") or row["status"],
                    "failed_checks": [str(check.get("name")) for check in ended.get("verification_results") or []
                                      if not check.get("passed") and not check.get("skipped")][:5],
                }
            if row["task_id"] not in latest_attempt_by_task:
                latest_attempt_by_task[row["task_id"]] = row
            if row["report"]:
                # F32: every attempt's executor usage counts toward its task and run.
                add_usage(usage_by_task.setdefault(row["task_id"], {}), row["report"].get("metrics"))

        active_leases = self.storage.query_all(
            """
            SELECT l.task_id, l.worktree_branch, l.stage
            FROM leases l
            JOIN tasks t ON t.task_id = l.task_id
            WHERE t.project_id = ? AND l.status = 'ACTIVE'
            """,
            (project_id,),
        )
        lease_by_task = {row["task_id"]: row for row in active_leases}
        deleted_branches = {
            (row["task_id"], row["worktree_branch"]) for row in self.storage.query_all(
                "SELECT l.task_id, l.worktree_branch FROM leases l JOIN tasks t ON t.task_id = l.task_id "
                "WHERE t.project_id = ? AND l.branch_deleted_at IS NOT NULL",
                (project_id,),
            )
        }
        progress_by_task = self.active_task_progress(project_id=project_id)

        undos = self.undo_views(project_id)
        tasks_by_run: dict[str, list[dict[str, Any]]] = {}
        for task in raw_tasks:
            if task["task_id"] in undos:  # F85
                task["undo"] = undos[task["task_id"]]
            task.pop("not_before", None)
            decode_task_escalation(task)
            sandbox_mode, objective, explore, effort, base_from_task = self.storage.loads(task.pop("from_spec"))
            latest_att = latest_attempt_by_task.get(task["task_id"])
            report = latest_att["report"] if latest_att else None
            git_info = (report["git"] if report else None) or {}
            lease = lease_by_task.get(task["task_id"])
            task["depends_on"] = deps_by_task.get(task["task_id"], [])
            task["sandbox_mode"] = sandbox_mode
            if not (report and report["summary"]):  # Studio shows it until the task has said itself what it did
                task["objective_summary"] = objective or ""
            task["worktree_branch"] = git_info.get("branch") or (lease.get("worktree_branch") if lease else None)
            task["head_commit"] = git_info.get("head_commit")
            if explore:  # F69: tried on its own branch, never merged
                task["explore"] = True
                task["branch_deleted"] = (task["task_id"], task["worktree_branch"]) in deleted_branches
            if effort:  # F72
                task["reasoning_effort"] = effort
            if base_from_task:
                task["base_from_task"] = base_from_task
            task["stage"] = lease.get("stage") if lease else None
            if task["task_id"] in progress_by_task:
                task["progress"] = progress_by_task[task["task_id"]]
            task["usage"] = usage_by_task.get(task["task_id"]) or {}
            if task["task_id"] in ended_before:
                task["previous_attempt"] = ended_before[task["task_id"]]
            task["verification"] = {
                "report_status": report["status"] if report else None,
                "summary": report["summary"] if report else None,
                "results": (report["verification_results"] if report else None) or [],
                "hygiene": report["hygiene_checks"] if report else None,
            }
            tasks_by_run.setdefault(task["run_id"], []).append(task)

        brain_usage_by_run: dict[str, dict[str, Any]] = {}
        for row in self.storage.query_all(
            "SELECT u.run_id, u.usage_json FROM brain_turn_usage u JOIN runs r ON r.run_id = u.run_id WHERE r.project_id = ?",
            (project_id,),
        ):
            add_usage(brain_usage_by_run.setdefault(row["run_id"], {}), self.storage.loads(row["usage_json"]))

        runs_out = []
        closing_by_run = self.latest_run_checks([run["run_id"] for run in runs])
        for run in runs:
            run_dict = _run_view(run)
            if run["run_id"] in closing_by_run:
                run_dict["closing_check"] = closing_by_run[run["run_id"]]
            if run["status"] in ("ACTIVE", "PLANNING"):  # the only states the duration limit applies to
                run_dict["deadline_at"] = epoch_iso(self.run_deadline(run, proj["config"]))
            run_dict["tasks"] = tasks_by_run.get(run["run_id"], [])
            run_usage: dict[str, Any] = {}
            for task in run_dict["tasks"]:
                add_usage(run_usage, task["usage"])
            run_dict["usage"] = run_usage
            run_dict["brain_usage"] = brain_usage_by_run.get(run["run_id"], {})
            runs_out.append(run_dict)

        # An agent without a task here may still be at work for another project: "free" would be wrong.
        elsewhere: dict[str, list[str]] = {}
        for row in self.storage.query_all(
            "SELECT DISTINCT target_agent, project_id FROM tasks WHERE status IN ('LEASED', 'RUNNING')"
            " AND project_id != ? ORDER BY project_id", (project_id,),
        ):
            elsewhere.setdefault(row["target_agent"], []).append(row["project_id"])

        recent_rows = self.storage.query_all(
            "SELECT seq, event_json FROM event_stream WHERE project_id = ? ORDER BY seq DESC LIMIT ?",
            (project_id, event_limit),
        )
        recent_events = self._decode_event_rows(reversed(recent_rows))
        last_evt = self.storage.query_one(
            "SELECT seq FROM event_stream WHERE project_id = ? ORDER BY seq DESC LIMIT 1", (project_id,),
        )
        return {
            "project_id": project_id,
            "name": proj["name"],
            "circuit_state": proj["circuit_state"],
            "consecutive_failures": proj["consecutive_failures"],
            "integration_branch": proj["config"]["git"]["integration_branch"],
            "integration_commit": proj["integration_commit"],
            "runs": runs_out,
            "recent_events": recent_events,
            "last_event_seq": last_evt["seq"] if last_evt else 0,
            "working_elsewhere": elsewhere,
        }
