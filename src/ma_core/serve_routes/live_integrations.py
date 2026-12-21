"""`/api/live/integrations*` (F67): the built-in integrations, their switches and real state. Operator only, like
every `/api/live` route. Each integration's own routes are registered from here too."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from ma_core import integrations, office_preview, phone_notify
from ma_core.config import BrokerConfig
from ma_core.messages import current_lang, render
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

    @app.post("/api/live/integrations/phone_notify/{action}", response_model=None)
    async def live_phone_notify_action(
        action: Literal["save", "test", "remove"], body: dict[str, Any],
    ) -> dict[str, Any] | JSONResponse:
        """OBS-08. `save` keeps an address only after the service took a test message. No answer carries the address."""
        if action == "remove":
            await asyncio.to_thread(phone_notify.remove_settings, cfg)
            return {"integrations": await asyncio.to_thread(integrations.list_integrations, cfg)}
        lang = current_lang()
        try:
            if action == "save":
                settings = phone_notify.checked_settings(body.get("provider"), body.get("url"), body.get("secret"), lang=lang)
            else:
                settings = await asyncio.to_thread(phone_notify.read_settings, cfg)
                if settings is None:
                    return JSONResponse({"error": "No address is saved"}, status_code=409)
            await asyncio.to_thread(
                phone_notify.send, settings, render("notify.test_title", lang), [render("notify.test_line", lang)],
            )
        except phone_notify.PhoneNotifyError as exc:
            if action == "test":
                await asyncio.to_thread(phone_notify.record_delivery, cfg, settings, str(exc))
            return JSONResponse({"error": str(exc)}, status_code=400)
        if action == "save":
            await asyncio.to_thread(phone_notify.save_settings, cfg, settings)
        else:
            await asyncio.to_thread(phone_notify.record_delivery, cfg, settings, None)
        return {"integrations": await asyncio.to_thread(integrations.list_integrations, cfg)}

    register_live_github_routes(app, cfg=cfg)
