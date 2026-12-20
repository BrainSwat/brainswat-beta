"""`/api/live/integrations*` (F67): the built-in integrations, their switches and real state. Operator only, like
every `/api/live` route. Each integration's own routes are registered from here too."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from ma_core import integrations, office_preview
from ma_core.config import BrokerConfig
from ma_core.serve_routes.live_github import register_live_github_routes


def register_live_integration_routes(app: FastAPI, *, cfg: BrokerConfig) -> None:
    @app.get("/api/live/integrations")
    async def live_integrations() -> dict[str, Any]:
        return {"integrations": await asyncio.to_thread(integrations.list_integrations, cfg)}

    @app.post("/api/live/integrations/{integration_id}/enabled", response_model=None)
    async def live_integration_enabled(integration_id: str, body: dict[str, Any]) -> dict[str, Any] | JSONResponse:
        if integrations.integration(integration_id) is None:
            return JSONResponse({"error": f"Unknown integration: {integration_id}"}, status_code=404)
        if not isinstance(body.get("enabled"), bool):
            return JSONResponse({"error": "enabled must be true or false"}, status_code=400)
        await asyncio.to_thread(integrations.set_enabled, cfg, integration_id, body["enabled"])
        return {"integrations": await asyncio.to_thread(integrations.list_integrations, cfg)}

    @app.post("/api/live/integrations/libreoffice/{action}", response_model=None)
    async def live_office_action(action: Literal["install", "cancel", "remove"]) -> dict[str, Any] | JSONResponse:
        """`install` starts in the background; the list says how far it is."""
        if action == "install" and not await asyncio.to_thread(integrations.is_enabled, cfg, "libreoffice"):
            return JSONResponse({"error": "The integration is switched off"}, status_code=409)
        run = {"install": office_preview.start_install, "cancel": office_preview.cancel_install, "remove": office_preview.remove}[action]
        try:
            await asyncio.to_thread(run, cfg)
        except office_preview.OfficeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return {"integrations": await asyncio.to_thread(integrations.list_integrations, cfg)}

    register_live_github_routes(app, cfg=cfg)
