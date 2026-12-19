"""`/api/live/nodes/*`: pairing tokens, dynamic executors and node diagnostics."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from ma_broker.scheduler import BrokerScheduler, StateConflictError
from ma_broker.scheduling.nodes import AccountRefreshRateLimitError
from ma_core.config import BrokerConfig
from ma_core.operator_auth import decide, from_local_studio_page
from ma_core.release import ReleaseUnavailable, find_release
from ma_core.version import build_id, package_version


ACCOUNT_REFRESH_TIMEOUT_SEC = 60.0
# A model probe is bounded at 20 s on the Worker; this leaves room for the Worker's poll and its re-registration.
MODELS_REFRESH_TIMEOUT_SEC = 45.0


def _env_probe_summary(probe: dict[str, Any] | None) -> dict[str, Any] | None:
    if probe is None:
        return None
    result = probe["result"] or {}
    checks = result.get("checks")
    issues = []
    for check in checks if isinstance(checks, list) else []:
        if not isinstance(check, dict) or not isinstance(check.get("name"), str):
            continue
        if check.get("passed") and not check.get("warning"):
            continue
        parts = (check.get("scope"), check.get("agent_id"), check["name"])
        issues.append({
            "name": ".".join(part for part in parts if isinstance(part, str) and part),
            "severity": "warn" if check.get("warning") else "fail",
            "detail": " ".join(str(check.get("detail") or "").split())[:300],
        })
    failed = probe["status"] == "FAILED" or any(issue["severity"] == "fail" for issue in issues)
    if failed and not issues:
        detail = " ".join(str(result.get("summary") or "Probe failed").split())[:300]
        issues.append({"name": "probe_node_env", "severity": "fail", "detail": detail})
    return {"status": "fail" if failed else "warn" if issues else "ok", "checked_at": probe["finished_at"], "issues": issues}


def register_live_node_routes(
    app: FastAPI, *, cfg: BrokerConfig, sched: BrokerScheduler, get_embedded_node_id: Callable[[], str | None],
) -> None:
    @app.get("/api/live/nodes")
    async def live_nodes() -> dict[str, Any]:
        embedded_node_id = get_embedded_node_id()
        unavailable = None
        try:
            release = await asyncio.to_thread(find_release, cfg.data_dir)
        except ReleaseUnavailable as exc:
            release = None
            unavailable = str(exc)
        nodes = sched.list_nodes_overview()
        for node in nodes:
            node_id = node["node_id"]
            reason = unavailable if release is None else sched.worker_upgrade_unavailable_reason(
                node_id, node, release=release, embedded_node_id=embedded_node_id,
            )
            node.update(
                is_embedded=node_id == embedded_node_id,
                upgrade_available=reason is None,
                upgrade_unavailable_reason=reason,
                latest_upgrade=sched.latest_worker_upgrade(node_id, node_status=node.get("node_status")),
                env_probe=_env_probe_summary(sched.latest_node_env_probe(node_id)),
            )
        # B82: each node carries worker_version / worker_build / version_status against these.
        return {
            "network_mode": cfg.network_mode,
            "broker_version": package_version(),
            "broker_build": build_id(),
            "nodes": nodes,
        }

    def require_operator(request: Request) -> None:
        # Stricter than the rest of Studio, which trusts loopback: local mode accepts only the Studio page itself.
        if from_local_studio_page(cfg, dict(request.headers), request.url.scheme):
            return
        auth = decide(
            local_only=False, token=app.state.operator_token, method=request.method, path=request.url.path,
            query_string="", client_host="", headers=dict(request.headers), scheme=request.url.scheme,
        )
        if not auth.allowed:
            raise HTTPException(status_code=auth.status, detail=auth.message)

    def queue_cli(node_id: str, cli: str, kind: str, request: Request) -> dict[str, Any]:
        require_operator(request)
        try:
            return sched.enqueue_node_diagnostic(
                node_id=node_id, kind=kind, payload={"cli": cli}, operator_cli_request=True,
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/nodes/{node_id}/cli/{cli}/install")
    async def live_install_cli(node_id: str, cli: str, request: Request) -> dict[str, Any]:
        return queue_cli(node_id, cli, "install_cli", request)

    @app.post("/api/live/nodes/{node_id}/cli/{cli}/update")
    async def live_update_cli(node_id: str, cli: str, request: Request) -> dict[str, Any]:
        return queue_cli(node_id, cli, "update_cli", request)

    @app.post("/api/live/nodes/{node_id}/upgrade")
    async def live_upgrade_worker(node_id: str, request: Request) -> dict[str, Any]:
        """Queue an upgrade_worker diagnostic for a remote node using the Broker's staged release."""
        require_operator(request)
        try:
            release = await asyncio.to_thread(find_release, cfg.data_dir)
            return sched.request_worker_upgrade(node_id, release=release, embedded_node_id=get_embedded_node_id())
        except (ReleaseUnavailable, StateConflictError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/live/nodes/pairing-tokens")
    async def live_create_pairing_token(request: Request, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        issued = sched.create_pairing_token(
            label=str(req.get("label") or ""),
            suggested_node_id=req.get("suggested_node_id"),
            network_hint=req.get("network_mode") or cfg.network_mode,
            ttl_sec=int(req.get("ttl_sec", 600)),
        )
        advertised_url = (req.get("broker_url") or cfg.public_url or str(request.base_url)).rstrip("/")
        tok = issued["pairing_token"]
        node_flag = f" --node-id {issued['suggested_node_id']}" if issued.get("suggested_node_id") else ""
        mode_flag = f" --network-mode {issued['network_hint']}"
        no_mock_flag = " --no-mock" if os.environ.get("MA_DISABLE_MOCK", "").strip() == "1" else ""
        issued["broker_url"] = advertised_url
        # F3: `bswat-worker` is the console script of the installed package, run with its virtual environment active
        # (README). The Worker keeps its credentials and worktrees in its own directory (~/.ma, C:\\ma).
        join = f"bswat-worker --broker-url {advertised_url} --join {tok}{node_flag}{mode_flag}{no_mock_flag}"
        issued["commands"] = {"powershell": join, "bash": join}
        return issued

    @app.post("/api/live/nodes/{node_id}/executors")
    async def live_upsert_executor(node_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return sched.upsert_node_executor(node_id, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/nodes/{node_id}/executors/{agent_id}/resume")
    async def live_resume_executor(node_id: str, agent_id: str) -> dict[str, Any]:
        return sched.resume_node_executor(node_id, agent_id)

    @app.delete("/api/live/nodes/{node_id}/executors/{agent_id}")
    async def live_delete_executor(node_id: str, agent_id: str) -> dict[str, Any]:
        return sched.delete_node_executor(node_id, agent_id)

    @app.post("/api/live/nodes/{node_id}/retire")
    async def live_retire_node(node_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return sched.retire_worker_node(node_id, reason=str((body or {}).get("reason") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/live/nodes/{node_id}/revoke-credentials")
    async def live_revoke_node_credentials(node_id: str) -> dict[str, Any]:
        try:
            return sched.revoke_node_credentials(node_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/live/nodes/{node_id}/diagnostics")
    async def live_trigger_diagnostic(node_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("kind") == "write_instructions":
            # Directory, file and content must come from Studio's own state (POST /api/prompts/sync), not a request.
            raise HTTPException(status_code=400, detail="write_instructions is started from POST /api/prompts/sync")
        if body.get("kind") == "refresh_account":
            raise HTTPException(status_code=400, detail="Use POST /api/live/agents/{agent_id}/refresh-account")
        if body.get("kind") == "upgrade_worker":
            raise HTTPException(status_code=400, detail="Use POST /api/live/nodes/{node_id}/upgrade")
        try:
            return sched.enqueue_node_diagnostic(
                node_id=node_id,
                kind=str(body.get("kind") or "ping"),
                agent_id=body.get("agent_id"),
                payload=body.get("payload"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/nodes/{node_id}/import-preview")
    async def live_import_preview(node_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """F60: ask a node to describe a directory for import; poll GET /api/live/diagnostics/{diag_id}."""
        try:
            return sched.request_import_preview(
                node_id, str(body.get("path") or ""), embedded_node_id=get_embedded_node_id(),
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/agents/{agent_id}/refresh-account", response_model=None)
    async def live_refresh_account(agent_id: str) -> dict[str, Any] | JSONResponse:
        try:
            pending = sched.enqueue_account_refresh(agent_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except AccountRefreshRateLimitError as exc:
            return JSONResponse(
                status_code=429,
                content={"detail": str(exc), "retry_after": exc.retry_after},
                headers={"Retry-After": str(exc.retry_after)},
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + ACCOUNT_REFRESH_TIMEOUT_SEC
        while (remaining := deadline - loop.time()) > 0:
            diag = sched.get_diagnostic(pending["diag_id"])
            if diag and diag["status"] in ("PASSED", "FAILED"):
                result = diag["result"] or {}
                if diag["status"] == "FAILED":
                    raise HTTPException(status_code=502, detail=result.get("summary") or "Worker account probe failed")
                account = result["account"]
                return {
                    "account": account,
                    "checked_at": account["checked_at"],
                    "observed_at": account.get("observed_at"),
                }
            await asyncio.sleep(min(0.2, remaining))
        raise HTTPException(status_code=504, detail=f"Timed out waiting for Worker to refresh Agent '{agent_id}'")

    @app.post("/api/live/agents/{agent_id}/refresh-models")
    async def live_refresh_models(agent_id: str) -> dict[str, Any]:
        """Read the agent's model list again on its Worker; the answer carries the list, default and failure reason."""
        try:
            pending = sched.enqueue_models_refresh(agent_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        loop = asyncio.get_running_loop()
        deadline = loop.time() + MODELS_REFRESH_TIMEOUT_SEC
        while (remaining := deadline - loop.time()) > 0:
            diag = sched.get_diagnostic(pending["diag_id"])
            if diag and diag["status"] in ("PASSED", "FAILED"):
                result = diag["result"] or {}
                if not isinstance(result.get("models"), dict):
                    raise HTTPException(status_code=502, detail=result.get("summary") or "Worker model refresh failed")
                return result["models"]
            await asyncio.sleep(min(0.2, remaining))
        raise HTTPException(status_code=504, detail=f"Timed out waiting for Worker to list the models of '{agent_id}'")

    @app.post("/api/live/accounts/refresh-all")
    async def live_refresh_all_accounts() -> dict[str, Any]:
        return {"results": sched.enqueue_all_account_refreshes()}

    @app.get("/api/live/nodes/{node_id}/diagnostics")
    async def live_list_node_diagnostics(node_id: str, limit: int = 15) -> dict[str, Any]:
        return {"node_id": node_id, "diagnostics": sched.list_node_diagnostics(node_id, limit=limit)}

    @app.get("/api/live/diagnostics/{diag_id}")
    async def live_get_diagnostic(diag_id: str) -> dict[str, Any]:
        diag = sched.get_diagnostic(diag_id)
        if not diag:
            raise HTTPException(status_code=404, detail="Diagnostic not found")
        return diag
