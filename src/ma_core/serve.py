"""Unified single-command server (`ma serve`) hosting Broker, Topology Studio UI & optional embedded Local Worker."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import platform
import re
import shutil
import sqlite3
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles

from ma_broker.server import create_broker_app
from ma_core import diagnostics
from ma_core.compression import CompressionMiddleware
from ma_core.config import VALID_NETWORK_MODES, BrokerConfig, WorkerConfig, self_url
from ma_core.messages import LanguageMiddleware
from ma_core.operator_auth import (
    from_phone,
    install_operator_auth,
    mcp_brain_hint,
    operator_login_url,
    printable_operator_ref,
    requires_operator_token,
)
from ma_core.security import redact_url_tokens
from ma_core.serve_routes._support import (  # noqa: F401  (also re-exported)
    STATIC_DIR,
    STUDIO_DIR,
    _compile_topology_brief,
    _require_registered_project,
    _is_ssh_config_alias,
    _place_registered_projects,
    _publish_canvas_policies,
    _seed_default_project,
    _windows_desktop_name,
    project_card_paths,
)
from ma_core.serve_routes.live_conversations import register_live_conversation_routes
from ma_core.serve_routes.live_env import register_live_env_routes
from ma_core.serve_routes.live_deliveries import register_live_delivery_routes
from ma_core.serve_routes.live_files import register_live_file_routes
from ma_core.serve_routes.live_message_files import register_message_file_routes
from ma_core.serve_routes.live_integrations import register_live_integration_routes
from ma_core.serve_routes.live_nodes import register_live_node_routes
from ma_core.serve_routes.live_runs import register_live_run_routes
from ma_core.serve_routes.live_upstream import register_live_upstream_routes
from ma_core.serve_routes.live_source_imports import recover_source_imports, register_live_source_import_routes
from ma_core.serve_routes.live_sources import register_live_source_routes
from ma_core.serve_routes.live_sync import register_live_sync_routes
from ma_core.serve_routes.live_undo import register_live_undo_routes
from ma_core.serve_routes.live_sign_in import register_live_sign_in_routes
from ma_core.serve_routes.live_tailnet import register_live_tailnet_routes
from ma_core.serve_routes.live_team import register_live_team_routes
from ma_core.serve_routes.live_app import register_live_app_routes
from ma_core.serve_routes.live_memory import register_live_memory_routes
from ma_core.serve_routes.live_search import register_live_search_routes
from ma_core.serve_routes.live_skills import register_live_skill_routes
from ma_core.serve_routes.live_timer_rules import register_live_timer_rule_routes
from ma_core.serve_routes.studio import register_studio_routes
from ma_core.short_folders import ShortFolders
from ma_core.upgrade_backup import backup_before_upgrade, current_build
from ma_worker.daemon import WorkerDaemon
from ma_worker.thread import WorkerThread
from ma_worker.worker_log import console_log

from ma_studio.models import StudioStore


def create_unified_app(
    config: BrokerConfig | None = None,
    *,
    studio_store: StudioStore | None = None,
    auto_seed_project: bool = True,
    start_local_worker: bool = False,
    local_worker_root: Path | None = None,
) -> FastAPI:
    """Build a single FastAPI application combining Broker control plane + Visual Topology Studio UI."""
    cfg = config or BrokerConfig()
    app = create_broker_app(cfg)  # also replaces unset secrets with generated ones outside local mode
    store = studio_store or StudioStore(cfg.data_dir / "studio_state.json")
    sched = app.state.scheduler
    broker_url = cfg.public_url or f"http://127.0.0.1:{cfg.port}"

    if auto_seed_project:
        _seed_default_project(app, broker_url)
    recover_source_imports(sched)  # before anything below sees a project that an interrupted import left half made
    _place_registered_projects(store, sched)
    # B135: projects imported before the Broker recorded their source get it once, from the card the old routes read.
    try:
        recorded = sched.backfill_project_sources(project_card_paths(store.get_state()))
        if recorded and any(recorded.values()):
            print(f"[ma-serve] Recorded the source of projects imported before this version: {recorded}",
                  file=sys.stderr, flush=True)
    except Exception as exc:  # keep the server starting; the next start tries again
        print(f"[ma-serve] Could not record the projects' sources: {exc!r}", file=sys.stderr, flush=True)
    # F61: from the first moment each project's policy comes from its governing canvas alone. Policies stored by an
    # older version merged every canvas holding the project and would otherwise stay until the next canvas save.
    try:
        _publish_canvas_policies(store.get_state(), sched)
    except Exception as exc:  # keep the server starting; the stored policies stay in force
        print(f"[ma-serve] Could not publish the canvas policies at start: {exc!r}", file=sys.stderr, flush=True)

    app.state.studio_store = store

    if start_local_worker:
        orig_lifespan = app.router.lifespan_context
        worker_root = (local_worker_root or (cfg.data_dir / "local_worker")).resolve()
        raw_host = (platform.node() or "local-host").lower()
        node_id = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in raw_host).strip("-_")[:24] or "local-node"

        @asynccontextmanager
        async def _unified_lifespan(fastapi_app: FastAPI):
            async with orig_lifespan(fastapi_app):
                w_cfg = WorkerConfig(
                    node_id=node_id,
                    broker_url=self_url(cfg),
                    local_root=worker_root,
                    worker_token_ref=cfg.worker_token_ref,
                    hmac_secret_ref=cfg.hmac_secret_ref,
                    network_mode="local",
                    allow_loopback_dev=True,
                    poll_interval_sec=2.0,
                    enabled_executors=(
                        []
                        if os.environ.get("MA_DISABLE_MOCK", "").strip() == "1"
                        else WorkerConfig().enabled_executors
                    ),
                )
                daemon = WorkerDaemon(w_cfg)
                fastapi_app.state.embedded_worker = daemon

                def _embedded_ended(exc: Exception | None) -> None:
                    if exc is not None:
                        print(f"[ma-serve] embedded worker stopped with error: {exc!r}", file=sys.stderr, flush=True)

                worker_thread = WorkerThread(daemon, name="ma-embedded-worker", on_end=_embedded_ended)
                worker_thread.start()
                try:
                    yield
                finally:
                    await fastapi_app.state.sign_ins.close()  # no CLI waits for its sign-in without a server
                    worker_thread.stop()
                    await asyncio.to_thread(worker_thread.join, 15)

        app.router.lifespan_context = _unified_lifespan

    def get_embedded_node_id() -> str | None:
        daemon = getattr(app.state, "embedded_worker", None)
        return daemon.config.node_id if daemon is not None else None

    sched.embedded_node_id = get_embedded_node_id  # so that every Worker is told where "this computer" is

    # Route groups (ma_core/serve_routes/), registered in their original order.
    register_studio_routes(app, store=store, sched=sched, broker_url=broker_url)
    register_live_env_routes(app, store=store, sched=sched)
    register_live_run_routes(
        app, cfg=cfg, store=store, sched=sched, broker_url=broker_url, get_embedded_node_id=get_embedded_node_id,
    )
    register_live_node_routes(app, cfg=cfg, sched=sched, get_embedded_node_id=get_embedded_node_id)
    register_live_upstream_routes(app, cfg=cfg, sched=sched)
    register_live_source_routes(app, sched=sched)  # after the run routes: it uses their delivery plan
    register_live_source_import_routes(app, cfg=cfg, sched=sched, broker_url=broker_url, get_embedded_node_id=get_embedded_node_id)
    register_live_delivery_routes(app, sched=sched)
    register_live_sync_routes(app, cfg=cfg, store=store, sched=sched, get_embedded_node_id=get_embedded_node_id)
    register_live_undo_routes(app, store=store, sched=sched)
    register_live_conversation_routes(app, store=store, sched=sched)
    register_live_timer_rule_routes(app, store=store, sched=sched)  # F49
    register_live_memory_routes(app, sched=sched)  # F76
    register_live_search_routes(app, cfg=cfg, sched=sched)
    register_live_skill_routes(app, cfg=cfg, store=store, sched=sched, get_embedded_node_id=get_embedded_node_id)  # F90
    register_live_app_routes(app, sched=sched)
    register_live_team_routes(app, cfg=cfg, store=store, sched=sched, broker_url=broker_url)
    register_live_sign_in_routes(app, cfg=cfg, sched=sched, get_embedded_node_id=get_embedded_node_id)
    register_live_file_routes(app, cfg=cfg, sched=sched)  # F64: file previews
    register_message_file_routes(app, sched=sched)  # F84: pictures and files in a conversation
    register_live_integration_routes(app, cfg=cfg)  # F67: also registers each integration's own routes
    tailnet = register_live_tailnet_routes(app, cfg=cfg, sched=sched)
    inner_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _tailnet_lifespan(fastapi_app: FastAPI):
        # Innermost: it finds the built-in Worker there, and ends before it.
        async with inner_lifespan(fastapi_app):
            await tailnet.start()
            try:
                yield
            finally:
                await tailnet.stop()

    app.router.lifespan_context = _tailnet_lifespan

    @app.get("/api/live/about")
    async def live_about() -> dict:
        return diagnostics.about()

    @app.get("/api/live/diagnostics")
    async def live_diagnostics() -> Response:
        content = await asyncio.to_thread(diagnostics.build_bundle, cfg.data_dir)
        return Response(content, media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{diagnostics.bundle_name()}"', "Cache-Control": "no-store",
        })

    @app.get("/api/live/brain-status")
    async def live_brain_status() -> dict:
        last_seen = app.state.brain_last_seen_at
        waiting = app.state.brain_waiting
        return {
            "connected": waiting > 0 or (
                last_seen is not None and (datetime.now(timezone.utc) - last_seen).total_seconds() < 120
            ),
            "last_seen_at": last_seen.isoformat() if last_seen is not None else None,
            "waiting": waiting,
        }

    # ---- Static Topology Studio Frontend ----

    static_files = StaticFiles(directory=STATIC_DIR)

    async def studio_asset(request: Request, filename: str) -> Response:
        response = await static_files.get_response(filename, request.scope)
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/")
    async def start_page(request: Request) -> Response:
        # The workbench is where everyone starts; the classic client stays at /index.html. A source checkout that
        # never built the workbench has only the classic one.
        if (STATIC_DIR / "app" / "index.html").is_file():
            return RedirectResponse("/app/", status_code=307, headers={"Cache-Control": "no-cache"})
        return await studio_index(request)

    @app.get("/index.html", include_in_schema=False)
    async def studio_index(request: Request) -> Response:
        response = await studio_asset(request, "index.html")
        # F64: the only frames are file previews. A page in one cannot leave for another address (its own policy
        # cannot forbid that, the page around it can), so "no network" holds.
        response.headers["Content-Security-Policy"] = "frame-src 'self'; frame-ancestors 'self'"
        return response

    # The 0.6.0 workbench (app/, built with Vite into static/app/). File names in assets/ change with their content.
    @app.get("/app", include_in_schema=False)
    @app.get("/app/", include_in_schema=False)
    async def workbench_index(request: Request) -> Response:
        if not (STATIC_DIR / "app" / "index.html").is_file():
            raise HTTPException(status_code=404, detail="The workbench is not built: run `npm ci && npm run build` in app/")
        if not from_phone(request):
            response = await studio_asset(request, "app/index.html")
        else:  # the page then leaves out what a phone may not do
            page = (STATIC_DIR / "app" / "index.html").read_text(encoding="utf-8")
            response = HTMLResponse(page.replace("<html ", "<html data-phone ", 1), headers={"Cache-Control": "no-store"})
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'self'; "
            "base-uri 'none'; form-action 'self'"
        )
        return response

    @app.get("/app/assets/{filename}")
    async def workbench_asset(request: Request, filename: str) -> Response:
        if not re.fullmatch(r"[A-Za-z0-9_-]+(\.[A-Za-z0-9]+)+", filename):
            raise HTTPException(status_code=404, detail="Not Found")
        response = await static_files.get_response(f"app/assets/{filename}", request.scope)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    @app.get("/styles.css")
    async def studio_css(request: Request) -> Response:
        return await studio_asset(request, "styles.css")

    # The Studio client is a fixed set of ordered scripts under static/js/ (see index.html).
    studio_scripts = frozenset(path.name for path in (STATIC_DIR / "js").glob("*.js"))
    brand_dir = STATIC_DIR / "brand"
    studio_brand_assets = frozenset(path.name for path in brand_dir.iterdir() if path.is_file()) if brand_dir.is_dir() else frozenset()
    fonts_dir = STATIC_DIR / "fonts"
    studio_fonts = frozenset(path.name for path in fonts_dir.iterdir() if path.is_file()) if fonts_dir.is_dir() else frozenset()

    @app.get("/js/{filename}")
    async def studio_js(request: Request, filename: str) -> Response:
        if filename not in studio_scripts:
            raise HTTPException(status_code=404, detail="Not Found")
        return await studio_asset(request, f"js/{filename}")

    @app.get("/brand/{filename}")
    async def studio_brand(request: Request, filename: str) -> Response:
        if filename not in studio_brand_assets:
            raise HTTPException(status_code=404, detail="Not Found")
        return await studio_asset(request, f"brand/{filename}")

    @app.get("/fonts/{filename}")
    async def studio_font(request: Request, filename: str) -> Response:
        if filename not in studio_fonts:
            raise HTTPException(status_code=404, detail="Not Found")
        return await studio_asset(request, f"fonts/{filename}")

    # F39: Studio's `X-BSwat-Lang` header sets the language of operator-facing text for the request.
    app.add_middleware(LanguageMiddleware)
    app.add_middleware(ShortFolders, sched=sched, data_dir=cfg.data_dir)
    app.add_middleware(CompressionMiddleware)
    install_operator_auth(app, cfg, is_brain_token=sched.is_brain_token)
    return app


def package_version() -> str:
    """The installed distribution's version, or "dev" when running from a source checkout without installing."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("brainswat")
    except PackageNotFoundError:
        return "dev"


def _git_missing() -> bool:
    if shutil.which("git"):
        return False
    print("BrainSwat needs Git, and none was found in PATH. Install it (Ubuntu: sudo apt install git; macOS: "
          "xcode-select --install; Windows: https://git-scm.com) and start again.", file=sys.stderr, flush=True)
    return True


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "demo":
        from ma_core import demo

        return 2 if not {"-h", "--help"} & set(raw_argv) and _git_missing() else demo.main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "service":
        from ma_core import service

        return service.main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "login":
        from ma_core import login

        return login.main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "diagnostics":
        return diagnostics.main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "serve":
        raw_argv = raw_argv[1:]

    args = parse_serve_args(raw_argv)
    if _git_missing():
        return 2
    cfg = resolve_config(args)
    with console_log(cfg.data_dir / "logs" / "serve.log", tag="ma-serve", name="Server", clean=redact_url_tokens):
        return _serve(args, cfg)


def parse_serve_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="BrainSwat unified server (Broker + Studio UI + local Worker)",
        epilog="First time here? `bswat demo` runs one task through the whole loop with the free mock executor. "
               "`bswat service install` keeps the server running in the background. "
               "`bswat login` prints the link that signs a browser in. "
               "`bswat diagnostics` writes a file to attach to a bug report.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {package_version()}")
    parser.add_argument("--config", type=Path, default=None, help="Optional broker config (.toml/.json)")
    parser.add_argument("--network-mode", choices=VALID_NETWORK_MODES, default="local", help="Network exposure mode (default: local)")
    parser.add_argument("--host", default=None, help="Bind host (defaults to 127.0.0.1 in local mode, 0.0.0.0 in lan/public_https)")
    parser.add_argument("--port", type=int, default=8443, help="Unified HTTP port (default: 8443)")
    parser.add_argument("--public-url", default=None, help="Optional externally reachable URL for node pairing commands")
    parser.add_argument("--data-dir", type=Path, default=None, help="Override Broker + Studio data directory")
    parser.add_argument("--no-local-worker", action="store_true", help="Disable embedded local Worker daemon")
    parser.add_argument("--demo", action="store_true", help="Register the example project (ma_core/project_template.json) if no project exists; the canvas stays blank")
    parser.add_argument("--clean-slate", action="store_true", help="No effect; accepted for compatibility with older launch commands")
    parser.add_argument("--no-mock", action="store_true", help="Hide/disable built-in mock executor across discovery and pairing")
    return parser.parse_args(argv)


def resolve_config(args: argparse.Namespace) -> BrokerConfig:
    cfg = BrokerConfig.from_file(args.config) if args.config else BrokerConfig()
    cfg.network_mode = args.network_mode
    cfg.port = args.port
    if args.host:
        cfg.host = args.host
    elif args.config is None:
        cfg.host = "127.0.0.1" if cfg.network_mode == "local" else "0.0.0.0"
    if args.public_url:
        cfg.public_url = args.public_url.rstrip("/")
    if args.data_dir:
        cfg.data_dir = args.data_dir.expanduser().resolve()  # PowerShell passes `~` on as it is
    cfg.allow_loopback_dev = cfg.network_mode != "tailscale"
    return cfg


class _RedactAccessLog(logging.Filter):
    """The access log prints the request line, and a Studio login link carries the operator token in it."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(redact_url_tokens(arg) if isinstance(arg, str) else arg for arg in record.args)
        return True


def _serve(args: argparse.Namespace, cfg: BrokerConfig) -> int:
    if args.no_mock:
        os.environ["MA_DISABLE_MOCK"] = "1"
    try:
        saved = backup_before_upgrade(cfg.data_dir, current_build())
        if saved:
            print(f"[ma-serve] New build: the database was copied to {saved} first", file=sys.stderr, flush=True)
    except (OSError, sqlite3.Error) as exc:  # e.g. a full disk: say so, keep the server usable, try again next start
        print(f"[ma-serve] Could not back up the database before this upgrade: {exc!r}", file=sys.stderr, flush=True)

    app = create_unified_app(
        cfg,
        auto_seed_project=args.demo,
        start_local_worker=not args.no_local_worker,
    )
    print(f"BrainSwat Studio + Broker running at http://{cfg.host}:{cfg.port} (mode={cfg.network_mode})", flush=True)
    if requires_operator_token(cfg):
        base = cfg.public_url or f"http://{'127.0.0.1' if cfg.host in ('0.0.0.0', '::') else cfg.host}:{cfg.port}"
        if sys.stdout.isatty():
            link = operator_login_url(base, app.state.operator_token)
            print(f"Open the Studio (sets a login cookie; keep this URL private): {link}", flush=True)
        else:
            location = printable_operator_ref(cfg) or "dashboard_token_ref in the broker config"
            print(f"Open the Studio at {base.rstrip('/')}/", flush=True)
            print(
                f"Signing in needs the operator token from {location}; `bswat login` prints it with a ready link. "
                "Programs send Authorization: Bearer <token>.",
                flush=True,
            )
    print(mcp_brain_hint(cfg, self_url(cfg)), flush=True)
    logging.getLogger("uvicorn.access").addFilter(_RedactAccessLog())
    # A Brain waiting in await_events holds its request for up to an hour; without a limit, stopping waits for it.
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info", timeout_graceful_shutdown=3)
    return 0


if __name__ == "__main__":
    sys.exit(main())
