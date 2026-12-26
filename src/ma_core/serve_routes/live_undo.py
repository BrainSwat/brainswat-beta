"""F85: undoing an accepted task (`ma_broker/scheduling/task_undo.py`), putting it back, and handing it to an agent.

Operator only (Studio routes behind the serve middleware): a planner has neither a route nor a tool for it.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import FastAPI, HTTPException, Response

from ma_broker.scheduler import BrokerScheduler, PolicyViolationError, StateConflictError
from ma_core.serve_routes._support import _publish_canvas_policies
from ma_studio.models import StudioStore


def register_live_undo_routes(app: FastAPI, *, store: StudioStore, sched: BrokerScheduler) -> None:
    def project_of(task_id: str) -> str:
        row = sched.storage.query_one("SELECT project_id FROM tasks WHERE task_id = ?", (task_id,))
        if not row:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        return row["project_id"]

    @app.get("/api/live/tasks/{task_id}/undo")
    async def live_undo_plan(task_id: str, response: Response) -> dict[str, Any]:
        """Whether it can be undone (or put back) now, why not, and which tasks build on it."""
        response.headers["Cache-Control"] = "no-store"
        plan = await asyncio.to_thread(sched.undo_plan, project_of(task_id), task_id)
        return {**plan, "agents": sched.sync_conflict_agents(project_of(task_id))}

    @app.post("/api/live/tasks/{task_id}/undo")
    async def live_undo_task(task_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """`restore`: put it back. `unchecked`: without the project's checks."""
        req = body or {}
        try:
            return sched.undo_task(
                project_of(task_id), task_id, restore=req.get("restore") is True, unchecked=req.get("unchecked") is True,
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/live/tasks/{task_id}/undo/agent")
    async def live_undo_by_agent(task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """After a conflict or failed checks: a task for `target_agent` to take the change out by hand."""
        project_id = project_of(task_id)
        try:
            _publish_canvas_policies(store.get_state(), sched, only_project_id=project_id)
        except Exception:  # noqa: BLE001 - the Broker's current policy still applies at dispatch
            pass
        try:
            return sched.dispatch_undo_task(project_id, task_id, target_agent=str(body.get("target_agent") or ""))
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
