"""`/api/v1/worker/*` control-plane routes."""

from __future__ import annotations

import asyncio
import hmac
import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from sse_starlette.sse import EventSourceResponse
from starlette.background import BackgroundTask

from ma_broker.scheduler import BrokerScheduler, PolicyViolationError, StateConflictError
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.release import ReleaseUnavailable, find_release, open_release
from ma_core.schemas import SchemaValidationError
from ma_core.security import env_lock_token


def register_worker(
    app: FastAPI,
    *,
    cfg: BrokerConfig,
    sched: BrokerScheduler,
    worker_token: str,
    verify_worker_auth: Callable[..., Awaitable[bytes]],
    verify_worker_release_auth: Callable[..., Awaitable[bytes]],
    _resolve_worker_hmac_secret: Callable[..., str | None],
) -> None:
    @app.get("/api/v1/worker/release", dependencies=[Depends(verify_worker_release_auth)])
    def worker_release() -> dict[str, Any]:
        """Return the upgrade payload fields plus the wheel filename."""
        try:
            release = find_release(cfg.data_dir)
        except ReleaseUnavailable as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {**release.upgrade_payload(), "filename": release.path.name}

    @app.get("/api/v1/worker/release/wheel", dependencies=[Depends(verify_worker_release_auth)])
    def worker_release_wheel() -> StreamingResponse:
        """Stream the current wheel. Workers verify it against the diagnostic's sha256 and size."""
        try:
            release, wheel = open_release(cfg.data_dir)
        except ReleaseUnavailable as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return StreamingResponse(
            iter(lambda: wheel.read(64 * 1024), b""),
            media_type="application/octet-stream",
            headers={"Content-Length": str(release.size)},
            background=BackgroundTask(wheel.close),
        )

    @app.post("/api/v1/worker/pair")
    async def worker_pair(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return sched.pair_worker_node(
                pairing_token=str(payload.get("pairing_token") or ""),
                node_id=payload.get("node_id"),
                host_os=str(payload.get("host_os") or "windows"),
                network_mode=str(payload.get("network_mode") or cfg.network_mode),
                discovered_tools=payload.get("discovered_tools"),
            )
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/worker/config/{node_id}")
    async def worker_runtime_config(
        node_id: str,
        request: Request,
        _raw: bytes = Depends(verify_worker_auth),
        startup_env_probe: UUID | None = None,
        running: str = "",
    ) -> dict[str, Any]:
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if token != worker_token:
            credentials = sched.get_node_credentials(worker_token=token)
            if not credentials or node_id != credentials["node_id"]:
                raise HTTPException(status_code=403, detail="Worker config must use its paired node ID")
        # The diagnostics the Worker is still running in the background (F60: a long import push is not lost).
        still_running = [diag_id for diag_id in running.split(",") if diag_id][:50]
        return sched.get_worker_runtime_config(
            node_id, startup_env_probe=startup_env_probe, still_running=still_running,
        )

    @app.post("/api/v1/worker/diagnostics/{diag_id}/result")
    async def worker_diagnostic_result(
        diag_id: str,
        request: Request,
        raw_body: bytes = Depends(verify_worker_auth),
    ) -> dict[str, Any]:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            credentials = sched.get_node_credentials(worker_token=token) if token != worker_token else None
            reporting_node_id = None if token == worker_token else (credentials or {}).get("node_id", "")
            return sched.record_diagnostic_result(diag_id=diag_id, result=payload, reporting_node_id=reporting_node_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/worker/diagnostics/{diag_id}/progress")
    async def worker_diagnostic_progress(
        diag_id: str,
        request: Request,
        raw_body: bytes = Depends(verify_worker_auth),
    ) -> dict[str, Any]:
        """F55: a running Brain turn's latest steps. 409 tells the Worker the turn is over and to stop reporting."""
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            credentials = sched.get_node_credentials(worker_token=token) if token != worker_token else None
            reporting_node_id = None if token == worker_token else (credentials or {}).get("node_id", "")
            return sched.record_brain_turn_progress(
                diag_id=diag_id, progress=payload, reporting_node_id=reporting_node_id,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/worker/register")
    async def worker_register(request: Request, raw_body: bytes = Depends(verify_worker_auth)) -> dict[str, Any]:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            if token != worker_token and isinstance(payload, dict):
                if payload.get("node_id") != request.headers.get("x-ma-worker-node"):
                    raise HTTPException(status_code=403, detail="Worker registration must use its paired node ID")
            return sched.register_worker(payload)
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (json.JSONDecodeError, SchemaValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/worker/stream")
    async def worker_stream(
        request: Request,
        node_id: str,
        authorization: str | None = Header(default=None),
    ):
        token = (authorization or "").removeprefix("Bearer ").strip()
        if _resolve_worker_hmac_secret(token, node_id) is None:
            raise HTTPException(status_code=401, detail="Invalid Worker Bearer token")
        q = sched.worker_queue(node_id)

        async def _gen():
            yield {"event": "connected", "data": json.dumps({"node_id": node_id, "time": utc_now_iso()})}
            while True:
                if await request.is_disconnected():
                    break
                try:
                    sig = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield {"event": sig.get("type", "signal"), "data": json.dumps(sig)}
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": json.dumps({"time": utc_now_iso()})}

        return EventSourceResponse(_gen())

    @app.post("/api/v1/worker/claim")
    async def worker_claim(request: Request, raw_body: bytes = Depends(verify_worker_auth)) -> dict[str, Any]:
        payload = json.loads(raw_body.decode("utf-8"))
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if token != worker_token and payload.get("node_id") != request.headers.get("x-ma-worker-node"):
            # A paired node claims only for itself (F05), as it registers only as itself.
            raise HTTPException(status_code=403, detail="Worker claims must use its paired node ID")
        claimed = sched.claim_tasks(
            node_id=payload["node_id"],
            executor_ids=payload.get("executor_ids", []),
            max_items=int(payload.get("max_items", 1)),
        )
        return {"tasks": claimed}

    @app.post("/api/v1/worker/tasks/{task_id}/heartbeat")
    async def worker_heartbeat(task_id: str, raw_body: bytes = Depends(verify_worker_auth)) -> dict[str, Any]:
        payload = json.loads(raw_body.decode("utf-8"))
        try:
            return sched.heartbeat_task(
                task_id=task_id,
                lease_id=payload["lease_id"],
                stage=payload.get("stage", "EXECUTING_AGENT"),
                message=payload.get("message", ""),
                progress=payload.get("progress"),
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def _env_lock_caller(payload: dict[str, Any]) -> dict[str, Any]:
        """The task lease an Env lock call belongs to, checked against its lease-scoped token (`env_lock_token`)."""
        task_id, lease_id = str(payload.get("task_id") or ""), str(payload.get("lease_id") or "")
        token = str(payload.get("token") or "")
        try:
            lease = sched.env_lock_lease(task_id=task_id, lease_id=lease_id)
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        node_creds = sched.get_node_credentials(node_id=lease["node_id"])
        secrets = [s for s in ((node_creds or {}).get("hmac_secret"), _resolve_worker_hmac_secret(worker_token)) if s]
        if not token or not any(hmac.compare_digest(env_lock_token(str(s), task_id, lease_id), token) for s in secrets):
            raise HTTPException(status_code=401, detail="Invalid env lock token")
        return lease

    @app.post("/api/v1/worker/env-locks/acquire")
    async def worker_env_lock_acquire(payload: dict[str, Any]) -> dict[str, Any]:
        """Queue for, or take, an Env's lock for one `exec_on_env` call; the caller polls until `granted`."""
        _env_lock_caller(payload)
        try:
            return sched.acquire_env_lock(
                hold_id=str(payload.get("hold_id") or ""), env_id=str(payload.get("env_id") or ""),
                mode=str(payload.get("mode") or "shared"), task_id=str(payload["task_id"]),
                lease_id=str(payload["lease_id"]),
            )
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/worker/env-locks/heartbeat")
    async def worker_env_lock_heartbeat(payload: dict[str, Any]) -> dict[str, Any]:
        _env_lock_caller(payload)
        return sched.heartbeat_env_lock(hold_id=str(payload.get("hold_id") or ""), lease_id=str(payload["lease_id"]))

    @app.post("/api/v1/worker/env-locks/release")
    async def worker_env_lock_release(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            _env_lock_caller(payload)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            # The task lease already ended: its rows are reclaimed with it, so there is nothing left to release.
            return {"released": False}
        return sched.release_env_lock(hold_id=str(payload.get("hold_id") or ""), lease_id=str(payload["lease_id"]))

    @app.post("/api/v1/worker/tasks/{task_id}/report")
    async def worker_report(task_id: str, raw_body: bytes = Depends(verify_worker_auth)) -> dict[str, Any]:
        payload = json.loads(raw_body.decode("utf-8"))
        if payload.get("task_id") != task_id:
            raise HTTPException(status_code=400, detail="task_id mismatch")
        try:
            return sched.submit_report(payload)
        except SchemaValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/worker/tasks/{task_id}/artifacts")
    async def worker_upload_artifact(
        task_id: str,
        project_id: str = Form(...),
        attempt_no: int = Form(...),
        kind: str = Form(...),
        file: UploadFile = File(...),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        token = (authorization or "").removeprefix("Bearer ").strip()
        if _resolve_worker_hmac_secret(token) is None:
            raise HTTPException(status_code=401, detail="Invalid Worker Bearer token")
        content = await file.read()
        if len(content) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Artifact exceeds 5MB limit")
        return sched.store_artifact(
            project_id=project_id,
            task_id=task_id,
            attempt_no=attempt_no,
            kind=kind,
            filename=file.filename or "artifact.bin",
            content=content,
        )
