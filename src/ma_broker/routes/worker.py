"""`/api/v1/worker/*` control-plane routes."""

from __future__ import annotations

import asyncio
import hmac
import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from sse_starlette.sse import EventSourceResponse
from starlette.background import BackgroundTask

from ma_broker.scheduler import BrokerScheduler, PolicyViolationError, StateConflictError
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.release import ReleaseUnavailable, find_release, open_release
from ma_core.schemas import SchemaValidationError
from ma_core.security import env_lock_token
from ma_worker.env_remote import relay_command_sec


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
    def paired_node(request: Request) -> str | None:
        """The node a paired Worker's credential was issued to; None for the shared token of this server's own Workers. What
        the request says about its node is not asked: with its own credential a node could name another one."""
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if token == worker_token:
            return None
        credentials = sched.get_node_credentials(worker_token=token)
        return str(credentials["node_id"]) if credentials else ""

    def require_own_lease(request: Request, payload: Any) -> None:
        node_id = paired_node(request)
        lease_id = payload.get("lease_id") if isinstance(payload, dict) else None
        holder = sched.lease_node(str(lease_id)) if node_id is not None else None
        if holder is not None and holder != node_id:
            raise HTTPException(status_code=403, detail="This lease belongs to another node")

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

    @app.get("/api/v1/worker/skills/{digest}", dependencies=[Depends(verify_worker_release_auth)])
    def worker_skill(digest: str, request: Request) -> Response:
        """The files of a skill, for a computer that has an agent it is ticked for (F90)."""
        data = sched.skill_for_node(digest, paired_node(request))
        if data is None:
            raise HTTPException(status_code=404, detail="No such skill for this computer")
        return Response(data, media_type="application/json")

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
        if paired_node(request) not in (None, node_id):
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
            return sched.record_diagnostic_result(
                diag_id=diag_id, result=payload, reporting_node_id=paired_node(request),
            )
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
        """F55: the latest steps of a running Brain turn or CLI installation. 409: it is over, stop reporting."""
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            return sched.record_diagnostic_progress(
                diag_id=diag_id, progress=payload, reporting_node_id=paired_node(request),
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/worker/diagnostics/{diag_id}/files/{file_id}", dependencies=[Depends(verify_worker_release_auth)])
    def worker_turn_file(diag_id: str, file_id: str, request: Request) -> FileResponse:
        """F84: a file of the conversation, for the Worker that runs this planner turn."""
        try:
            _, path = sched.turn_file(diag_id, file_id, paired_node(request))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not path.is_file():
            raise HTTPException(status_code=404, detail="The file is gone")
        return FileResponse(path, media_type="application/octet-stream")

    @app.post("/api/v1/worker/register")
    async def worker_register(request: Request, raw_body: bytes = Depends(verify_worker_auth)) -> dict[str, Any]:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if isinstance(payload, dict):
                if paired_node(request) not in (None, payload.get("node_id")):
                    raise HTTPException(status_code=403, detail="Worker registration must use its paired node ID")
            return sched.register_worker(payload)
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (json.JSONDecodeError, SchemaValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/worker/leave")
    async def worker_leave(request: Request, _raw: bytes = Depends(verify_worker_auth)) -> dict[str, Any]:
        """A paired computer stops working for this one: its node is retired and its credentials end."""
        node_id = paired_node(request)
        if not node_id:
            raise HTTPException(status_code=403, detail="Only a paired node can leave")
        return sched.leave_node(node_id)

    @app.post("/api/v1/worker/away")
    async def worker_away(request: Request, _raw: bytes = Depends(verify_worker_auth)) -> dict[str, Any]:
        """A paired computer stops for now, e.g. because BrainSwat is closed there. It is back when it registers."""
        node_id = paired_node(request)
        if not node_id:
            raise HTTPException(status_code=403, detail="Only a paired node can say so")
        sched.node_away(node_id)
        return {"away": True}

    @app.get("/api/v1/worker/stream")
    async def worker_stream(
        request: Request,
        node_id: str,
        authorization: str | None = Header(default=None),
    ):
        token = (authorization or "").removeprefix("Bearer ").strip()
        if _resolve_worker_hmac_secret(token, node_id) is None:
            raise HTTPException(status_code=401, detail="Invalid Worker Bearer token")
        if paired_node(request) not in (None, node_id):
            raise HTTPException(status_code=403, detail="Worker signals must use its paired node ID")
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
        if paired_node(request) not in (None, payload.get("node_id")):
            # A paired node claims only for itself (F05), as it registers only as itself.
            raise HTTPException(status_code=403, detail="Worker claims must use its paired node ID")
        claimed = sched.claim_tasks(
            node_id=payload["node_id"],
            executor_ids=payload.get("executor_ids", []),
            max_items=int(payload.get("max_items", 1)),
        )
        return {"tasks": claimed}

    @app.post("/api/v1/worker/tasks/{task_id}/heartbeat")
    async def worker_heartbeat(
        task_id: str, request: Request, raw_body: bytes = Depends(verify_worker_auth),
    ) -> dict[str, Any]:
        payload = json.loads(raw_body.decode("utf-8"))
        require_own_lease(request, payload)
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

    # A check or a command on an Env that another computer connects to, for the `ma-env` of a task. Beside the lock's
    # routes, since the caller is known the same way: by the token of its task lease, whatever the network mode. Neither
    # answers 404: to `ma-env` that is a Broker without these routes.

    def _leased_env(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
        """The caller's lease, the Env as the lease's own agent holds it now, and the node that connects to the Env.
        Of what the body says about the caller only the lease and its token count, and both are checked."""
        lease = _env_lock_caller(payload)
        env_id = str(payload.get("env_id") or "")
        try:
            env = sched.env_of_lease(lease, env_id)
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        node_id = sched.env_node_id(env.get("worker_node_id"))
        if not node_id:
            raise HTTPException(status_code=409, detail=f"No Worker connects to env '{env_id}'")
        return lease, env, node_id

    @app.post("/api/v1/worker/envs/probe")
    async def worker_env_probe(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        _, env, node_id = _leased_env(payload)
        return await sched.agent_probe(node_id=node_id, env=env, gone=request.is_disconnected)

    @app.post("/api/v1/worker/envs/exec")
    async def worker_env_exec(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        """Runs only while this lease holds this Env's lock, as `hold_id`; one hold is good for one command."""
        lease, env, node_id = _leased_env(payload)
        command = payload.get("command")
        if not isinstance(command, str) or not command.strip():
            raise HTTPException(status_code=400, detail="command is required")
        try:
            timeout_sec = relay_command_sec(payload.get("timeout_sec"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=400, detail="timeout_sec must be a number of seconds") from exc
        try:
            return await sched.run_on_env_node(
                node_id=node_id, env=env, command=command, permission=env["permission"], timeout_sec=timeout_sec,
                hold=(str(payload.get("hold_id") or ""), lease["lease_id"]), gone=request.is_disconnected,
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/worker/tasks/{task_id}/report")
    async def worker_report(
        task_id: str, request: Request, raw_body: bytes = Depends(verify_worker_auth),
    ) -> dict[str, Any]:
        payload = json.loads(raw_body.decode("utf-8"))
        require_own_lease(request, payload)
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
        request: Request,
        project_id: str = Form(...),
        attempt_no: int = Form(...),
        kind: str = Form(...),
        file: UploadFile = File(...),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        token = (authorization or "").removeprefix("Bearer ").strip()
        if _resolve_worker_hmac_secret(token) is None:
            raise HTTPException(status_code=401, detail="Invalid Worker Bearer token")
        node_id = paired_node(request)  # the IDs become folder names, so they must be those of an attempt it had
        if node_id is not None and not sched.node_has_attempt(
            node_id, project_id=project_id, task_id=task_id, attempt_no=attempt_no,
        ):
            raise HTTPException(status_code=403, detail="This attempt belongs to another node")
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
