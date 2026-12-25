"""`/api/v1/brain/*` RPC routes."""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel

from ma_broker.scheduler import ACTIONABLE_EVENT_TYPES, BrokerScheduler, PolicyViolationError, StateConflictError
from ma_broker.scheduling.common import BRAIN_AWAIT_MAX_COALESCE_SEC, BRAIN_AWAIT_MAX_SEC
from ma_broker.scheduling.events import matches_awaited_event
from ma_broker.storage import BrokerStorage
from ma_core.schemas import SchemaValidationError


MAX_EVENTS_PER_AWAIT = 50


class MilestoneReportRequest(BaseModel):
    project_id: str
    title: str
    summary_md: str


class BrainReplyRequest(BaseModel):
    project_id: str
    text: str
    in_reply_to: str | None = None
    run_id: str | None = None
    notify_only: bool = False
    propose_run: dict[str, Any] | None = None


class BrainNoteRequest(BaseModel):
    text: str
    applies_everywhere: bool = False
    replaces: str | None = None


BRAIN_INSTRUCTIONS_PATH = "/api/v1/brain/instructions"


@dataclass(frozen=True)
class BrainPrincipal:
    kind: Literal["brain", "operator"]
    id: str
    project_ids: frozenset[str] = frozenset()

    @property
    def brain_id(self) -> str | None:
        return self.id if self.kind == "brain" else None

    def require_operator(self, action: str) -> None:
        if self.kind == "brain":
            raise HTTPException(status_code=403, detail=f"Only the operator may {action}")

    def require_project(self, project_id: str) -> None:
        if self.kind == "brain" and (not isinstance(project_id, str) or project_id not in self.project_ids):
            raise HTTPException(status_code=403, detail="Brain does not have access to this project")


def register_brain(
    app: FastAPI,
    *,
    store: BrokerStorage,
    sched: BrokerScheduler,
    resolve_brain_principal: Callable[..., Awaitable[BrainPrincipal]],
    operator_token: str,
) -> None:
    @app.post("/api/v1/brain/messages")
    async def brain_reply(
        body: BrainReplyRequest, principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        brain_id = principal.brain_id
        if brain_id is None:
            raise HTTPException(status_code=403, detail="A Brain token is required to reply")
        principal.require_project(body.project_id)
        try:
            return sched.reply_from_brain(brain_id, **body.model_dump())
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/projects")
    async def brain_register_project(
        payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_operator("register projects")
        try:
            return sched.register_project(payload)
        except StateConflictError as exc:  # the ID of a deleted project
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (SchemaValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/topology-policy/{project_id}")
    async def brain_set_topology_policy(
        project_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        # The policy decides what a Brain may dispatch, so a Brain must not write it.
        principal.require_operator("write topology policy")
        try:
            return sched.set_topology_policy(project_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/brain/projects")
    async def brain_list_projects(principal: BrainPrincipal = Depends(resolve_brain_principal)) -> dict[str, Any]:
        projects = sched.list_projects()
        if principal.brain_id is not None:
            projects = [p for p in projects if p["project_id"] in principal.project_ids]
        return {"projects": projects}

    @app.get(BRAIN_INSTRUCTIONS_PATH)
    async def brain_instructions(principal: BrainPrincipal = Depends(resolve_brain_principal)) -> dict[str, Any]:
        """The calling Brain's duties and canvas topology, as last compiled from the canvases. Its own only."""
        return sched.read_brain_instructions(principal.brain_id)

    def _note_call(principal: BrainPrincipal, project_id: str, call: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
        """F76: a Brain's own notes. The operator manages memory in Studio, not through a Brain's tools."""
        if principal.brain_id is None:
            raise HTTPException(status_code=403, detail="A Brain token is required to record or delete a note")
        principal.require_project(project_id)
        try:
            return call(principal.brain_id)
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/projects/{project_id}/notes")
    async def brain_remember(
        project_id: str, body: BrainNoteRequest, principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        return _note_call(principal, project_id, lambda brain_id: sched.brain_remember(
            brain_id, project_id, body.text, applies_everywhere=body.applies_everywhere, replaces=body.replaces,
        ))

    @app.post("/api/v1/brain/projects/{project_id}/notes/{note_id}/forget")
    async def brain_forget(
        project_id: str, note_id: str, principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        return _note_call(principal, project_id, lambda brain_id: sched.brain_forget(brain_id, project_id, note_id))

    @app.get("/api/v1/brain/projects/{project_id}/snapshot")
    async def brain_snapshot(
        project_id: str, run_id: str | None = None, principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(project_id)
        if principal.brain_id is not None and run_id:
            run = sched.get_run(run_id)
            if run:
                principal.require_project(run["project_id"])
                if run["project_id"] != project_id:
                    raise HTTPException(status_code=404, detail="Run not found for this project")
        try:
            return sched.get_project_snapshot(project_id, run_id=run_id, brain_id=principal.brain_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/brain/workers")
    async def brain_list_workers(
        include_offline: bool = False, refresh_quota: bool = False,
        principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        note = await sched.refresh_brain_quota(principal.brain_id) if refresh_quota else None
        return {"workers": sched.list_workers_for_brain(include_offline=include_offline), **({"note": note} if note else {})}

    @app.get("/api/v1/brain/capacity")
    async def brain_get_capacity(
        refresh_quota: bool = False, principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        return await sched.get_capacity(principal.brain_id, refresh_quota=refresh_quota)

    @app.post("/api/v1/brain/runs")
    async def brain_create_run(
        payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        try:
            return sched.create_or_update_run(
                project_id=payload["project_id"],
                brain_id=principal.brain_id,
                title=payload.get("title", "Automated Run"),
                goal=payload["goal"],
                base_branch=payload.get("base_branch"),
                auto_merge_low_risk=bool(payload.get("auto_merge_low_risk", False)),
                run_id=payload.get("run_id"),
                autonomy=payload.get("autonomy"),
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (PolicyViolationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/runs/{run_id}/dag")
    async def brain_submit_dag(
        run_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        try:
            return sched.submit_task_dag(
                project_id=payload["project_id"],
                brain_id=principal.brain_id,
                run_id=run_id,
                tasks=payload["tasks"],
            )
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (SchemaValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/runs/{run_id}/cancel")
    async def brain_cancel_run(
        run_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        try:
            return sched.cancel_run(
                project_id=payload["project_id"], run_id=run_id, brain_id=principal.brain_id,
                reason=str(payload.get("reason") or "Cancelled by orchestrator")[:500],
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/brain/runs/{run_id}/reports")
    async def brain_write_milestone_report(
        run_id: str, body: MilestoneReportRequest, principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(body.project_id)
        if principal.brain_id is None:
            raise HTTPException(status_code=403, detail="A Brain token is required to write a report")
        try:
            return sched.write_milestone_report(run_id=run_id, brain_id=principal.brain_id, **body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/runs/{run_id}/finish")
    async def brain_finish_run(
        run_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        try:
            return sched.finish_run(
                project_id=payload["project_id"], run_id=run_id, brain_id=principal.brain_id,
                reason=str(payload.get("reason") or ""),
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/tasks/{task_id}/cancel")
    async def brain_cancel_task(
        task_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        try:
            return sched.cancel_task(
                project_id=payload["project_id"],
                brain_id=principal.brain_id,
                task_id=task_id,
                reason=payload.get("reason", "Cancelled by orchestrator"),
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/brain/tasks/{task_id}/report")
    async def brain_get_report(
        task_id: str, project_id: str, attempt_no: int | None = None,
        principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(project_id)
        if principal.brain_id is not None:
            task = store.query_one("SELECT project_id FROM tasks WHERE task_id = ?", (task_id,))
            if task:
                principal.require_project(task["project_id"])
        try:
            return sched.get_task_report(project_id=project_id, task_id=task_id, attempt_no=attempt_no)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/brain/tasks/{task_id}/accept")
    async def brain_accept_task(
        task_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        try:
            return sched.accept_and_merge_task(
                project_id=payload["project_id"],
                brain_id=principal.brain_id,
                task_id=task_id,
                attempt_no=payload.get("attempt_no"),
                review_summary=payload.get("review_summary", ""),
                merge_strategy=payload.get("merge_strategy"),
                scope_override_reason=payload.get("scope_override_reason"),
            )
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/tasks/{task_id}/reject")
    async def brain_reject_task(
        task_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        try:
            return sched.reject_and_requeue_task(
                project_id=payload["project_id"],
                brain_id=principal.brain_id,
                task_id=task_id,
                review_feedback=payload["review_feedback"],
                next_target_agent=payload.get("next_target_agent"),
                fresh=payload.get("fresh", False),
            )
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/tasks/{task_id}/retry")
    async def brain_retry_task(
        task_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        if payload.get("spec_patch") is not None and principal.kind == "operator" and authorization:
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode(), operator_token.encode()):
                raise HTTPException(status_code=401, detail="Task amendments require a Brain or operator credential")
        try:
            return sched.retry_failed_task(
                project_id=payload["project_id"],
                brain_id=principal.brain_id,
                actor_id=principal.id,
                task_id=task_id,
                next_target_agent=payload.get("next_target_agent"),
                note=payload.get("note", ""),
                resume_from_attempt=payload.get("resume_from_attempt"),
                feedback=payload.get("feedback"),
                fresh=payload.get("fresh", False),
                from_base=payload.get("from_base", False),
                spec_patch=payload.get("spec_patch"),
                permission_level=payload.get("permission_level"),  # a request: only Studio's routes may grant one
            )
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/tasks/{task_id}/continue")
    async def brain_continue_task(
        task_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        try:
            return sched.continue_task_session(
                project_id=payload["project_id"],
                task_id=task_id,
                message=str(payload.get("message") or ""),
                next_target_agent=payload.get("next_target_agent"),
                actor_id=principal.id,
                brain_id=principal.brain_id,
            )
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/brain/runs/{run_id}/circuit-trip")
    async def brain_trip_circuit(
        run_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        return sched.trip_circuit_breaker(
            project_id=payload["project_id"],
            brain_id=principal.brain_id,
            run_id=run_id,
            reason=payload["reason"],
        )

    @app.post("/api/v1/brain/runs/{run_id}/resume")
    async def brain_resume_run(
        run_id: str, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        principal.require_project(payload["project_id"])
        try:
            return sched.resume_run(
                project_id=payload["project_id"],
                brain_id=principal.brain_id,
                run_id=run_id,
                reset_counters=bool(payload.get("reset_counters", True)),
                note=payload.get("note", ""),
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/brain/events/await")
    async def brain_await_events(
        request: Request, payload: dict[str, Any], principal: BrainPrincipal = Depends(resolve_brain_principal),
    ) -> dict[str, Any]:
        """Long-wait for events the planner can act on.

        Every return costs the planner a full turn, so the wait itself filters: by default only
        ACTIONABLE_EVENT_TYPES end it (`event_types: ["*"]` removes the type filter). `last_event_seq` is the
        highest seq *scanned*, matching or not, so skipped events are never rescanned or lost.
        """
        project_id = payload["project_id"]
        principal.require_project(project_id)
        cursor = int(payload.get("after_event_seq", 0))
        timeout_sec = min(float(payload.get("timeout_sec", 60)), BRAIN_AWAIT_MAX_SEC)
        coalesce_sec = min(float(payload.get("coalesce_ms", 2000)) / 1000.0, BRAIN_AWAIT_MAX_COALESCE_SEC)
        requested = set(payload.get("event_types") or [])
        wanted = None if "*" in requested else (requested or ACTIONABLE_EVENT_TYPES)

        # B65: the Broker notices a Brain that stops calling this (`scheduling/brain_stall.py`).
        if principal.brain_id:
            sched.record_brain_await(principal.brain_id)
            sched.brain_awaiting[principal.brain_id] += 1
        # Subscribe before scanning the backlog so nothing emitted in between is missed.
        q = sched.subscribe_events()
        app.state.brain_waiting += 1
        try:
            collected, cursor = sched.scan_events(
                project_id=project_id,
                after_seq=cursor,
                event_types=list(requested),
                max_events=MAX_EVENTS_PER_AWAIT,
                brain_id=principal.brain_id,
            )
            if collected:
                return {"events": collected, "last_event_seq": cursor, "timed_out": False}

            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout_sec

            def take(evt: dict[str, Any]) -> bool:
                nonlocal cursor
                seq = int(evt.get("seq", 0))
                if evt.get("project_id") != project_id or seq <= cursor:
                    return False
                cursor = seq
                if matches_awaited_event(evt, wanted, principal.brain_id):
                    collected.append(evt)
                    return True
                return False

            while not collected:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    # Release interactive ownership promptly if an hour-long wait loses its client.
                    evt = await asyncio.wait_for(q.get(), timeout=min(remaining, 30))
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    continue
                if take(evt) and evt.get("severity") != "CRITICAL" and coalesce_sec > 0:
                    # Short coalesce window so concurrent completions batch into one planner turn
                    await asyncio.sleep(coalesce_sec)
                    while not q.empty():
                        take(q.get_nowait())
        finally:
            app.state.brain_waiting -= 1
            sched.unsubscribe_events(q)
            if principal.brain_id:
                try:
                    if not await request.is_disconnected():
                        sched.record_brain_await(principal.brain_id, last_event_seq=cursor)
                        sched.touch_brain(principal.brain_id)
                finally:
                    sched.brain_awaiting[principal.brain_id] -= 1
                    if not sched.brain_awaiting[principal.brain_id]:
                        del sched.brain_awaiting[principal.brain_id]

        return {"events": collected, "last_event_seq": cursor, "timed_out": not collected}
