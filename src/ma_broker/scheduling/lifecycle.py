"""Lifecycle of projects, runs and tasks: cancelling runs and archiving (F8).

Archiving hides a record from default listings and keeps everything behind it: events, attempts, reports,
idempotency keys, artifacts and git refs. Nothing here deletes data.
"""

from __future__ import annotations

import time
from typing import Any

from ma_broker.scheduling.common import TERMINAL_TASK_STATUSES, StateConflictError
from ma_core.config import utc_now_iso
from ma_core.messages import tr

OPEN_RUN_STATUSES = ("ACTIVE", "PLANNING", "PAUSED_CIRCUIT_OPEN", "PAUSED_ENVIRONMENT", "VERIFYING")
FINISHED_RUN_STATUSES = ("COMPLETED", "ABORTED")


class LifecycleMixin:
    def cancel_run(
        self, *, project_id: str, run_id: str, reason: str = "Cancelled by operator", brain_id: str | None = None,
        stop_turn: bool = False,
    ) -> dict[str, Any]:
        """Cancel every open task of the run (closing attempts and leases) and mark the run ABORTED.

        `stop_turn` (the operator's stop): the planner's current turn ends too; `planner` in the result says what became
        of it (`TurnStopMixin.stop_conversation_turn`, or `other_work`: a turn that is about other runs as well goes on)."""
        events: list[dict[str, Any]] = []
        signals: list[tuple[str, str]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute("SELECT * FROM runs WHERE run_id = ? AND project_id = ?", (run_id, project_id)).fetchone()
            if not run:
                raise ValueError(f"Run '{run_id}' not found in project '{project_id}'")
            self._require_brain_run_owner(conn, project_id, brain_id, run_id=run_id)
            if run["status"] in FINISHED_RUN_STATUSES:
                raise StateConflictError(tr("run.already_finished", run_id=run_id, status=run["status"]))
            now = utc_now_iso()
            actor = brain_id or "operator"
            placeholders = ", ".join("?" for _ in TERMINAL_TASK_STATUSES)
            open_tasks = [
                row["task_id"]
                for row in conn.execute(
                    f"SELECT task_id FROM tasks WHERE run_id = ? AND status NOT IN ({placeholders}) ORDER BY created_at",
                    (run_id, *TERMINAL_TASK_STATUSES),
                )
            ]
            for task_id in open_tasks:
                task, target_node_id = self._close_task_in_tx(
                    conn, project_id=project_id, task_id=task_id, status="CANCELLED", now=now,
                )
                if target_node_id:
                    signals.append((target_node_id, task_id))
                events.append(self._emit_event(
                    conn=conn, event_type="task.cancelled", severity="WARN", project_id=project_id, run_id=run_id,
                    task_id=task_id, actor_kind="claude_brain" if brain_id else "human", actor_id=actor,
                    summary=f"Task '{task_id}' cancelled with its run: {reason}",
                ))
            self._cancel_run_checks_in_tx(conn, run_id)
            conn.execute(
                "UPDATE runs SET status = 'ABORTED', finished_at = ?, paused_reason = ? WHERE run_id = ?",
                (now, reason[:500], run_id),
            )
            circuit_closed = self._close_circuit_if_no_open_run_in_tx(conn, project_id=project_id, now=now)
            events.append(self._emit_event(
                conn=conn, event_type="run.aborted", severity="WARN", project_id=project_id, run_id=run_id,
                actor_kind="claude_brain" if brain_id else "human", actor_id=actor,
                summary=f"Run '{run_id}' cancelled: {reason}",
                payload={"cancelled_task_ids": open_tasks, "circuit_closed": circuit_closed},
            ))
            planner, turn_node = None, None
            if stop_turn:
                if run["conversation_id"]:
                    self._note_stop_in_tx(conn, run["conversation_id"], run_id=run_id)
                planner, turn_events, turn_node = self._stop_turn_in_tx(
                    conn, time.time(), conversation_id=run["conversation_id"], brain_id=run["owner_brain_id"], run_id=run_id,
                )
                events += turn_events
        if stop_turn:
            self._after_turn_stop(events, turn_node, project_id)
        else:
            self._broadcast_events(events, project_id)
        for node_id, task_id in signals:
            self._push_worker_signal(node_id, {"type": "task.cancel", "task_id": task_id, "reason": reason})
        self._advance_merge_queue(project_id)
        return {"run_id": run_id, "status": "ABORTED", "cancelled_task_ids": open_tasks,
                **({"planner": planner} if stop_turn else {})}

    def _close_circuit_if_no_open_run_in_tx(self, conn, *, project_id: str, now: str) -> bool:
        placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        if conn.execute(
            f"SELECT 1 FROM runs WHERE project_id = ? AND status IN ({placeholders}) LIMIT 1",
            (project_id, *OPEN_RUN_STATUSES),
        ).fetchone():
            return False
        closed = conn.execute(
            "UPDATE projects SET circuit_state = 'CLOSED', consecutive_failures = 0, updated_at = ? "
            "WHERE project_id = ? AND circuit_state = 'OPEN'",
            (now, project_id),
        )
        return bool(closed.rowcount)

    def open_runs_by_project(self) -> dict[str, list[str]]:
        """Each project's runs that are not finished or cancelled, oldest first."""
        placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        rows = self.storage.query_all(
            f"SELECT project_id, run_id FROM runs WHERE status IN ({placeholders}) ORDER BY started_at, run_id",
            OPEN_RUN_STATUSES,
        )
        runs: dict[str, list[str]] = {}
        for row in rows:
            runs.setdefault(row["project_id"], []).append(row["run_id"])
        return runs

    def running_brain_turns_by_project(self, now_ts: float | None = None) -> dict[str, list[str]]:
        """Each project's Brains that have a managed turn running now (F61: a governing canvas is not switched then).

        A turn in a conversation concerns that conversation's project; any other turn concerns every project of its
        Brain. A turn runs while its lease is held and has not expired (`schedule_brain_turns` reclaims it after).
        """
        rows = self.storage.query_all(
            "SELECT b.brain_id, b.project_ids_json, c.project_id AS conversation_project FROM brains b"
            " LEFT JOIN conversations c ON c.conversation_id = b.turn_conversation_id"
            " WHERE b.lease_holder IS NOT NULL AND COALESCE(b.lease_expires_at, 0) > ? AND b.revoked_at IS NULL"
            " ORDER BY b.brain_id",
            (time.time() if now_ts is None else now_ts,),
        )
        turns: dict[str, list[str]] = {}
        for row in rows:
            projects = [row["conversation_project"]] if row["conversation_project"] else (
                self.storage.loads(row["project_ids_json"], []) or []
            )
            for project_id in projects:
                turns.setdefault(project_id, []).append(row["brain_id"])
        return turns

    def record_project_canvas_switch(
        self, project_id: str, *, from_canvas_id: str | None, canvas_id: str, canvas_name: str = "",
    ) -> dict[str, Any]:
        """Record that the operator made another canvas govern the project (F61). Studio owns the choice itself."""
        with self.storage.transaction() as conn:
            event = self._emit_event(
                conn=conn, event_type="project.canvas_switched", severity="INFO", project_id=project_id,
                actor_kind="human", actor_id="operator",
                summary=f"Project '{project_id}' is now governed by canvas '{canvas_name or canvas_id}'"[:450],
                payload={"from_canvas_id": from_canvas_id, "canvas_id": canvas_id},
            )
        self._broadcast_events([event], project_id)
        return event

    def set_run_archived(self, *, project_id: str, run_id: str, archived: bool) -> dict[str, Any]:
        def check(conn, run) -> None:
            if run["status"] not in FINISHED_RUN_STATUSES:
                raise StateConflictError(tr("run.archive_open", run_id=run_id, status=run["status"]))

        return self._set_archived(
            "runs", "run_id", run_id, project_id=project_id, archived=archived, label="Run", check=check,
            event_run_id=run_id,
        )

    def set_task_archived(self, *, project_id: str, task_id: str, archived: bool) -> dict[str, Any]:
        def check(conn, task) -> None:
            if task["status"] not in TERMINAL_TASK_STATUSES:
                raise StateConflictError(tr("task.archive_open", task_id=task_id, status=task["status"]))

        return self._set_archived(
            "tasks", "task_id", task_id, project_id=project_id, archived=archived, label="Task", check=check,
            event_task_id=task_id,
        )

    def set_project_archived(self, *, project_id: str, archived: bool) -> dict[str, Any]:
        def check(conn, project) -> None:
            placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
            open_run = conn.execute(
                f"SELECT run_id FROM runs WHERE project_id = ? AND status IN ({placeholders}) LIMIT 1",
                (project_id, *OPEN_RUN_STATUSES),
            ).fetchone()
            if open_run:
                raise StateConflictError(tr("project.archive_open_run", project_id=project_id, run_id=open_run["run_id"]))
            if self.open_delivery(project_id):
                raise StateConflictError(tr("project.archive_open_delivery"))

        return self._set_archived(
            "projects", "project_id", project_id, project_id=project_id, archived=archived, label="Project",
            check=check if archived else None,
        )

    def _set_archived(
        self, table: str, key: str, value: str, *, project_id: str, archived: bool, label: str,
        check=None, event_run_id: str | None = None, event_task_id: str | None = None,
    ) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(f"SELECT * FROM {table} WHERE {key} = ? AND project_id = ?", (value, project_id)).fetchone()
            if not row:
                raise ValueError(f"{label} '{value}' not found in project '{project_id}'")
            if bool(row["archived_at"]) == archived:
                return {key: value, "archived": archived, "archived_at": row["archived_at"], "changed": False}
            if archived and check is not None:
                check(conn, row)
            stamp = utc_now_iso() if archived else None
            events.append(self._archive_row_in_tx(
                conn, table, key, value, project_id=project_id, stamp=stamp, label=label,
                event_run_id=event_run_id, event_task_id=event_task_id,
            ))
        self._broadcast_events(events, project_id)
        return {key: value, "archived": archived, "archived_at": stamp, "changed": True}

    def _archive_row_in_tx(
        self, conn, table: str, key: str, value: str, *, project_id: str, stamp: str | None, label: str,
        event_run_id: str | None = None, event_task_id: str | None = None,
    ) -> dict[str, Any]:
        """Set or clear one row's `archived_at` and return its `<kind>.archived` / `<kind>.unarchived` event."""
        conn.execute(f"UPDATE {table} SET archived_at = ? WHERE {key} = ?", (stamp, value))
        return self._emit_event(
            conn=conn, event_type=f"{table[:-1]}.{'archived' if stamp else 'unarchived'}", severity="INFO",
            project_id=project_id, run_id=event_run_id, task_id=event_task_id,
            actor_kind="human", actor_id="operator",
            summary=f"{label} '{value}' {'archived' if stamp else 'restored from the archive'}",
        )

    def _require_unarchived_project(self, project_id: str) -> None:
        row = self.storage.query_one("SELECT archived_at FROM projects WHERE project_id = ?", (project_id,))
        if row and row["archived_at"]:
            raise StateConflictError(tr("project.archived", project_id=project_id))
