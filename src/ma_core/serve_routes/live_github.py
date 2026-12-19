"""`/api/live/github/*` (F67): the operator's GitHub device login, its status, and the repositories it reaches.

Operator only, like every `/api/live` route (the serve middleware gates them). No response carries a token or the
device code: the handlers pass on what `ma_git.github_auth` built for showing.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from ma_core import integrations
from ma_core.config import BrokerConfig
from ma_git.github_auth import REASONS, GitHubError, connection_for

_NOT_CONNECTED = ("disabled", "not_connected", "refresh_expired", "refresh_rejected", "token_expired", "token_rejected", "store_unreadable")


def _failure(exc: GitHubError) -> JSONResponse:
    message = str(exc) or REASONS.get(exc.reason, exc.reason)
    return JSONResponse(
        {"error": message, "detail": {"reason": exc.reason, "message": message, "detail": exc.detail or None}},
        status_code=409 if exc.reason in _NOT_CONNECTED else 502,
    )


def register_live_github_routes(app: FastAPI, *, cfg: BrokerConfig) -> None:
    # Looked up on every request, so a test can put a connection with a stand-in transport in its place.
    def status() -> dict[str, Any]:
        """The connection's state plus the integration's switch (ma_core.integrations)."""
        return {**connection_for(cfg).status(), "enabled": integrations.is_enabled(cfg, "github")}

    def require_enabled() -> None:
        # Switched off, the saved login stays but nothing uses it: no new login, no listing.
        if not integrations.is_enabled(cfg, "github"):
            raise GitHubError("disabled")

    def start_login() -> dict[str, Any]:
        require_enabled()
        connection_for(cfg).start_login()
        return status()

    def list_installations() -> dict[str, Any]:
        require_enabled()
        return connection_for(cfg).list_installations()

    @app.get("/api/live/github/status")
    async def live_github_status() -> dict[str, Any]:
        return await asyncio.to_thread(status)

    @app.post("/api/live/github/login", response_model=None)
    async def live_github_login() -> dict[str, Any] | JSONResponse:
        try:
            return await asyncio.to_thread(start_login)
        except GitHubError as exc:
            return _failure(exc)

    @app.post("/api/live/github/login/cancel")
    async def live_github_login_cancel() -> dict[str, Any]:
        cancelled = await asyncio.to_thread(connection_for(cfg).cancel_login)
        return {"cancelled": cancelled, **await asyncio.to_thread(status)}

    @app.get("/api/live/github/repositories", response_model=None)
    async def live_github_repositories() -> dict[str, Any] | JSONResponse:
        try:
            return await asyncio.to_thread(list_installations)
        except GitHubError as exc:
            return _failure(exc)

    @app.post("/api/live/github/disconnect")
    async def live_github_disconnect() -> dict[str, Any]:
        removed = await asyncio.to_thread(connection_for(cfg).disconnect)
        return {"removed": removed, **await asyncio.to_thread(status)}
