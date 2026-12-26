"""FastAPI ASGI server hosting Worker control plane, Dashboard SSE, Brain RPC, and Git Smart HTTP."""

from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from ma_broker.routes.brain import MAX_EVENTS_PER_AWAIT as MAX_EVENTS_PER_AWAIT
from ma_broker.routes.brain import BRAIN_INSTRUCTIONS_PATH, BrainPrincipal, register_brain
from ma_broker.routes.dashboard import register_dashboard
from ma_broker.routes.git import register_git
from ma_broker.routes.worker import register_worker
from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.brains import BrainOwnershipError, BrainRunNotFoundError
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.operator_auth import ensure_operator_secrets, requires_operator_token
from ma_core.release import ReleaseUnavailable, find_release
from ma_core.security import resolve_secret_ref, verify_hmac_headers
from ma_git.git_http_gateway import GitHttpGateway
from ma_network.tailscale_doctor import TailscaleComplianceError, check_tailscale_health


logger = logging.getLogger(__name__)


def create_broker_app(
    config: BrokerConfig | None = None,
    *,
    storage: BrokerStorage | None = None,
    scheduler: BrokerScheduler | None = None,
    enforce_loopback_on_brain: bool = True,
) -> FastAPI:
    cfg = config or BrokerConfig()
    store = storage or BrokerStorage(cfg.db_path)
    sched = scheduler or BrokerScheduler(store, cfg)
    gateway = GitHttpGateway(cfg.bare_repos_dir)

    # Outside local mode, unset secrets are generated and persisted rather than falling back to dev-* defaults.
    ensure_operator_secrets(cfg)
    worker_token = resolve_secret_ref(cfg.worker_token_ref, default="dev-worker-token")
    hmac_secret = resolve_secret_ref(cfg.hmac_secret_ref, default="dev-hmac-secret")
    dashboard_token = resolve_secret_ref(cfg.dashboard_token_ref, default="dev-dashboard-token")
    watchdog: dict[str, Any] = {
        "last_ok_at": None,
        "last_error": None,
        "last_error_at": None,
        "consecutive_failures": 0,
    }

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if cfg.requires_tailscale_check:
            report = check_tailscale_health(peer_ip=cfg.peer_tailscale_ip, allow_loopback_dev=False)
            if not report.public_route_preserved:
                raise TailscaleComplianceError(
                    f"Broker startup blocked by Tailscale Split-Tunnel compliance check: {report.warnings}"
                )

        try:
            release = await asyncio.to_thread(find_release, cfg.data_dir)
        except ReleaseUnavailable as exc:
            logger.info("Worker upgrades unavailable: %s", exc)
        else:
            logger.info("Worker release available: %s", release.path.name)

        stop_evt = asyncio.Event()
        reapers = (
            ("reap_expired_leases", sched.reap_expired_leases),
            ("route_quota_stuck_tasks", sched.route_quota_stuck_tasks),
            ("release_quota_waits", sched.release_quota_waits),
            ("release_brain_quota_waits", sched.release_brain_quota_waits),
            ("move_quota_waits", sched.move_quota_waits),
            ("reap_merge_checks", sched.reap_merge_checks),
            ("end_lost_env_commands", sched.end_lost_env_commands),
            ("reap_env_locks", sched.reap_env_locks),
            ("reap_memory_undo", sched.reap_memory_undo),
            ("reap_run_checks", sched.reap_run_checks),
            ("reap_sync_checks", sched.reap_sync_checks),
            ("reap_deliveries", sched.reap_deliveries),
            ("reap_task_undos", sched.reap_task_undos),
            ("reap_node_imports", sched.reap_node_imports),
            ("reap_worker_upgrades", sched.reap_worker_upgrades),
            ("reap_overdue_runs", sched.reap_overdue_runs),
            ("detect_stalled_brains", sched.detect_stalled_brains),
            ("tell_nodes_gone", sched.tell_nodes_gone),
            ("reap_unsent_files", sched.reap_unsent_files),
        )

        async def _watchdog_loop() -> None:
            while not stop_evt.is_set():
                failed = False
                try:
                    # B107 ③: many Git calls when it runs (throttled inside); keep them off the server's event loop.
                    # It goes first so the pass's counters below are updated without yielding in between.
                    await asyncio.to_thread(sched.reap_task_branches)
                except Exception as exc:
                    logger.exception("Broker watchdog failed in reap_task_branches")
                    watchdog["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
                    watchdog["last_error_at"] = utc_now_iso()
                    failed = True
                for name, reap in reapers:
                    try:
                        reap()
                    except Exception as exc:
                        logger.exception("Broker watchdog failed in %s", name)
                        watchdog["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
                        watchdog["last_error_at"] = utc_now_iso()
                        failed = True
                if failed:
                    watchdog["consecutive_failures"] += 1
                else:
                    watchdog["last_ok_at"] = utc_now_iso()
                    watchdog["consecutive_failures"] = 0
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=cfg.lease_reap_interval_sec)
                except asyncio.TimeoutError:
                    continue

        async def _publish_loop() -> None:
            # GitHub latency must not delay lease reaping.
            while not stop_evt.is_set():
                try:
                    await sched.reap_pull_requests()
                except Exception:
                    logger.exception("Broker pull request tick failed")
                try:
                    await asyncio.to_thread(sched.notify_operator)  # OBS-08
                except Exception:
                    logger.exception("Broker phone notification tick failed")
                await asyncio.sleep(cfg.lease_reap_interval_sec)

        async def _timer_loop() -> None:
            # F49: timer rules. Its own loop: a rule's pre-sync may wait on a git host (on a thread), which must not
            # delay lease reaping. Each pass handles at most one slot per rule (`tick_timer_rules`).
            while not stop_evt.is_set():
                try:
                    await sched.tick_timer_rules()
                except Exception:
                    logger.exception("Broker timer rule tick failed")
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=cfg.lease_reap_interval_sec)
                except asyncio.TimeoutError:
                    continue

        async def _delivery_loop() -> None:
            # Each pass is a task of its own: a slow git host of one project must not hold up another's delivery.
            passes: set[asyncio.Task[None]] = set()

            def ended(done: asyncio.Task[None]) -> None:
                passes.discard(done)
                if not done.cancelled() and (error := done.exception()):
                    logger.error("Broker delivery tick failed: %s", type(error).__name__)

            try:
                while True:
                    passes.add(task := asyncio.create_task(sched.advance_deliveries()))
                    task.add_done_callback(ended)
                    await asyncio.sleep(min(cfg.lease_reap_interval_sec, 5.0))
            finally:
                for task in passes:
                    task.cancel()
                await asyncio.gather(*passes, return_exceptions=True)

        publisher = asyncio.create_task(_publish_loop())
        deliveries = asyncio.create_task(_delivery_loop())
        timers = asyncio.create_task(_timer_loop())
        task = asyncio.create_task(_watchdog_loop())
        try:
            yield
        finally:
            stop_evt.set()
            task.cancel()
            publisher.cancel()
            timers.cancel()
            deliveries.cancel()
            await asyncio.gather(task, publisher, timers, deliveries, return_exceptions=True)

    app = FastAPI(title="BrainSwat Broker", lifespan=lifespan)
    app.state.broker_config = cfg
    app.state.storage = store
    app.state.scheduler = sched
    app.state.brain_last_seen_at = None
    app.state.brain_waiting = 0

    # ---- Auth Dependencies ----

    def _resolve_worker_hmac_secret(token: str, node_id: str | None = None) -> str | None:
        if not token:
            return None
        if token == worker_token:
            return hmac_secret
        creds = sched.get_node_credentials(node_id=node_id, worker_token=token)
        if creds:
            return str(creds["hmac_secret"])
        return None

    def worker_auth(*, sign_reads: bool = False):
        async def verify_worker_auth(
            request: Request,
            authorization: str | None = Header(default=None),
            x_ma_timestamp: str | None = Header(default=None),
            x_ma_signature: str | None = Header(default=None),
            x_ma_worker_node: str | None = Header(default=None, alias="X-MA-Worker-Node"),
        ) -> bytes:
            token = (authorization or "").removeprefix("Bearer ").strip()
            resolved_secret = _resolve_worker_hmac_secret(token, x_ma_worker_node)
            if resolved_secret is None:
                raise HTTPException(status_code=401, detail="Invalid Worker Bearer token")
            body = await request.body()
            if cfg.require_hmac and (sign_reads or request.method.upper() in ("POST", "PUT", "PATCH", "DELETE")):
                ok, msg = verify_hmac_headers(
                    resolved_secret,
                    request.method,
                    request.url.path,
                    body,
                    x_ma_timestamp,
                    x_ma_signature,
                )
                if not ok:
                    raise HTTPException(status_code=401, detail=msg)
            return body

        return verify_worker_auth

    async def verify_dashboard_auth(
        authorization: str | None = Header(default=None),
        token: str | None = None,
    ) -> None:
        supplied = (authorization or "").removeprefix("Bearer ").strip() or (token or "")
        if supplied not in (dashboard_token, worker_token):
            raise HTTPException(status_code=401, detail="Invalid Dashboard token")

    async def resolve_brain_principal(
        request: Request, authorization: str | None = Header(default=None),
    ) -> BrainPrincipal:
        scheme, _, credential = (authorization or "").partition(" ")
        if scheme.lower() == "bearer" and (token := credential.strip()):
            brain = sched.resolve_brain_token(token)
            if brain is not None:
                if request.method != "GET" and sched.turn_stopping(brain["brain_id"]):
                    raise HTTPException(status_code=409, detail="The operator stopped this turn: nothing more is done in it. End it now.")
                # An activation probe authenticates like the Brain but leaves its online state alone (U30). So does
                # reading the instructions: a session that only reads them has not taken over the Brain's events.
                if request.headers.get("x-ma-brain-probe") != "1" and request.url.path != BRAIN_INSTRUCTIONS_PATH:
                    if not sched.touch_brain(brain["brain_id"]):
                        raise HTTPException(status_code=401, detail="Brain token has been revoked")
                    app.state.brain_last_seen_at = datetime.now(timezone.utc)
                return BrainPrincipal(
                    "brain", brain["brain_id"], frozenset(store.loads(brain["project_ids_json"])),
                )
            if sched.is_revoked_brain_token(token):
                raise HTTPException(status_code=401, detail="Brain token has been revoked")
        if enforce_loopback_on_brain:
            if requires_operator_token(cfg):
                # Behind a reverse proxy every request is loopback, so require the operator token.
                supplied = (authorization or "").removeprefix("Bearer ").strip()
                if not supplied or not hmac.compare_digest(supplied.encode(), dashboard_token.encode()):
                    raise HTTPException(status_code=401, detail="Brain RPC requires the operator token outside local mode")
            else:
                client_host = request.client.host if request.client else ""
                if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
                    raise HTTPException(status_code=403, detail="Brain RPC restricted to localhost")
        app.state.brain_last_seen_at = datetime.now(timezone.utc)
        return BrainPrincipal("operator", "operator")

    @app.exception_handler(BrainOwnershipError)
    async def brain_ownership_error(_request: Request, exc: BrainOwnershipError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.exception_handler(BrainRunNotFoundError)
    async def brain_run_not_found(_request: Request, exc: BrainRunNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    # ---- Health ----

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "ma-broker",
            "brain_mode": cfg.brain_mode,
            "network_mode": cfg.network_mode,
            "time": utc_now_iso(),
            "watchdog": watchdog.copy(),
        }

    register_worker(
        app,
        cfg=cfg,
        sched=sched,
        worker_token=worker_token,
        verify_worker_auth=worker_auth(),
        verify_worker_release_auth=worker_auth(sign_reads=True),
        _resolve_worker_hmac_secret=_resolve_worker_hmac_secret,
    )
    register_dashboard(app, cfg=cfg, store=store, sched=sched, verify_dashboard_auth=verify_dashboard_auth)
    register_brain(
        app, store=store, sched=sched, resolve_brain_principal=resolve_brain_principal, operator_token=dashboard_token,
    )
    register_git(
        app,
        sched=sched,
        gateway=gateway,
        worker_token=worker_token,
        dashboard_token=dashboard_token,
        _resolve_worker_hmac_secret=_resolve_worker_hmac_secret,
    )

    return app
