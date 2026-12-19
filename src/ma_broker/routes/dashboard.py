"""`/api/v1/dashboard/*` observability routes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from sse_starlette.sse import EventSourceResponse

from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso


def register_dashboard(
    app: FastAPI,
    *,
    cfg: BrokerConfig,
    store: BrokerStorage,
    sched: BrokerScheduler,
    verify_dashboard_auth: Callable[..., Awaitable[None]],
) -> None:
    @app.get("/api/v1/dashboard/projects", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_projects() -> dict[str, Any]:
        return {"projects": sched.list_projects()}

    @app.get("/api/v1/dashboard/projects/{project_id}/dag", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_project_dag(project_id: str, run_id: str | None = None) -> dict[str, Any]:
        try:
            snap = sched.get_project_snapshot(project_id, run_id=run_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        deps = []
        if snap["active_run"]:
            rid = snap["active_run"]["run_id"]
            deps = store.query_all(
                """
                SELECT d.task_id, d.depends_on_task_id
                FROM task_deps d
                JOIN tasks t ON t.task_id = d.task_id
                WHERE t.run_id = ?
                """,
                (rid,),
            )
        return {**snap, "edges": deps}

    @app.get("/api/v1/dashboard/tasks/{task_id}", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_task_detail(task_id: str) -> dict[str, Any]:
        task = store.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        attempts = store.query_all("SELECT * FROM attempts WHERE task_id = ? ORDER BY attempt_no DESC", (task_id,))
        artifacts = store.query_all("SELECT * FROM artifacts WHERE task_id = ? ORDER BY created_at DESC", (task_id,))
        task["spec"] = store.loads(task.pop("spec_json"))
        if task["status"] == "QUEUED":
            task["waiting"] = sched.get_task_waiting_reason(task_id)
        elif task["status"] == "BLOCKED_DEPS":
            waiting = sched.get_task_waiting_reason(task_id)
            if waiting is not None:
                task["waiting"] = waiting
        for a in attempts:
            a["report"] = store.loads(a.pop("report_json"))
        return {"task": task, "attempts": attempts, "artifacts": artifacts, "events": sched.list_task_events(task_id)}

    @app.get("/api/v1/dashboard/projects/{project_id}/runs", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_project_runs(project_id: str, event_limit: int = 50) -> dict[str, Any]:
        try:
            return sched.get_project_runs_overview(project_id, event_limit=max(1, min(event_limit, 200)))
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/dashboard/workers", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_workers(include_offline: bool = True) -> dict[str, Any]:
        return {"workers": sched.list_workers(include_offline=include_offline)}

    @app.get("/api/v1/dashboard/nodes", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_nodes() -> dict[str, Any]:
        return {"network_mode": cfg.network_mode, "nodes": sched.list_nodes_overview()}

    @app.post("/api/v1/dashboard/nodes/pairing-tokens", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_create_pairing_token(request: Request, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        issued = sched.create_pairing_token(
            label=str(body.get("label") or ""),
            suggested_node_id=body.get("suggested_node_id"),
            network_hint=body.get("network_mode") or cfg.network_mode,
            ttl_sec=int(body.get("ttl_sec", 600)),
        )
        advertised_url = (body.get("broker_url") or cfg.public_url or str(request.base_url)).rstrip("/")
        tok = issued["pairing_token"]
        node_flag = f" --node-id {issued['suggested_node_id']}" if issued.get("suggested_node_id") else ""
        mode_flag = f" --network-mode {issued['network_hint']}"
        issued["broker_url"] = advertised_url
        # F3: the installed package's console script; no Docker image ships.
        join = f"bswat-worker --broker-url {advertised_url} --join {tok}{node_flag}{mode_flag}"
        issued["commands"] = {"powershell": join, "bash": join}
        return issued

    @app.post("/api/v1/dashboard/nodes/{node_id}/executors", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_upsert_executor(node_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return sched.upsert_node_executor(node_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/v1/dashboard/nodes/{node_id}/executors/{agent_id}", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_delete_executor(node_id: str, agent_id: str) -> dict[str, Any]:
        return sched.delete_node_executor(node_id, agent_id)

    @app.post("/api/v1/dashboard/nodes/{node_id}/diagnostics", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_trigger_diagnostic(node_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("kind") == "upgrade_worker":
            raise HTTPException(status_code=400, detail="Use POST /api/live/nodes/{node_id}/upgrade")
        try:
            return sched.enqueue_node_diagnostic(
                node_id=node_id,
                kind=str(payload.get("kind") or "ping"),
                agent_id=payload.get("agent_id"),
                payload=payload.get("payload"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/dashboard/nodes/{node_id}/diagnostics", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_list_node_diagnostics(node_id: str, limit: int = 15) -> dict[str, Any]:
        return {"node_id": node_id, "diagnostics": sched.list_node_diagnostics(node_id, limit=limit)}

    @app.get("/api/v1/dashboard/diagnostics/{diag_id}", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_get_diagnostic(diag_id: str) -> dict[str, Any]:
        diag = sched.get_diagnostic(diag_id)
        if not diag:
            raise HTTPException(status_code=404, detail="Diagnostic not found")
        return diag

    @app.get("/api/v1/dashboard/events/stream", dependencies=[Depends(verify_dashboard_auth)])
    async def dash_events_stream(
        request: Request,
        project_id: str | None = None,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ):
        after_seq = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0
        q = sched.subscribe_events()

        async def _gen():
            try:
                backlog = sched.list_events_since(project_id=project_id, after_seq=after_seq, limit=200)
                for evt in backlog:
                    yield {"id": str(evt["seq"]), "event": evt["event_type"], "data": json.dumps(evt)}
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(q.get(), timeout=15.0)
                        if project_id and evt.get("project_id") not in (project_id, "_global"):
                            continue
                        yield {"id": str(evt.get("seq", 0)), "event": evt["event_type"], "data": json.dumps(evt)}
                    except asyncio.TimeoutError:
                        yield {"event": "ping", "data": json.dumps({"time": utc_now_iso()})}
            finally:
                sched.unsubscribe_events(q)

        return EventSourceResponse(_gen())
