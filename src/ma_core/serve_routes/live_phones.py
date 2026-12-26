"""`/api/live/tailnet/phones`: opening the workbench on a phone over Tailscale (F88). Part of `live_tailnet.py`: both read the
same Tailscale and have an entrance on its address, but each is switched on by itself, and the page gets one document.

Phones are added and removed here, on the computer, by the operator alone: no Brain route, no MCP tool and no phone leads here.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from ma_core import tailnet_settings
from ma_core.messages import tr
from ma_core.serve_routes._support import require_operator

if TYPE_CHECKING:
    from ma_core.serve_routes.live_tailnet import Tailnet

logger = logging.getLogger(__name__)


class PhonesRequest(BaseModel):
    enabled: bool


class Phones:
    def __init__(self, app: FastAPI, cfg: Any, sched: Any, tailnet: Tailnet) -> None:
        self._app = app
        self._cfg = cfg
        self._sched = sched
        self._tailnet = tailnet
        self.on = False
        self.entrance: Any = None
        self.codes: Any = None

    async def start(self) -> None:
        if tailnet_settings.phones_enabled(self._cfg):
            try:
                self.switch_on()
            except Exception:  # never the reason why BrainSwat does not start
                logger.exception("The entrance for phones could not be started")
                await self.switch_off()

    def switch_on(self) -> None:
        from ma_core.phone_gate import PHONE_PORTS, PhoneCodes, PhoneGate

        parts, changed = self._tailnet._parts, self._tailnet.changed
        self.codes = PhoneCodes()
        gate = PhoneGate(self._app, self._sched, parts.tailscale, self.codes, on_change=changed)
        self.entrance = parts.entrance(gate, on_change=changed, ports=PHONE_PORTS)
        self.on = True
        self.place()
        self._tailnet._watch()

    async def switch_off(self) -> None:
        self.on = False
        entrance, self.entrance, self.codes = self.entrance, None, None
        if entrance is not None:
            await entrance.stop()

    def place(self) -> None:
        if self.entrance is not None:
            self._tailnet._place(self.entrance, self.firewall())

    def firewall(self) -> str:
        from ma_core.phone_gate import PHONE_PORTS

        return self._tailnet._parts.install.firewall(self._cfg, PHONE_PORTS)

    async def enable(self, on: bool) -> None:
        async with self._tailnet._switching:
            if on == self.on:
                return
            if on:
                await self._tailnet.require_tun()
                try:
                    self.switch_on()
                except Exception:
                    await self.switch_off()
                    raise
                tailnet_settings.set_phones_enabled(self._cfg, True)
            else:
                tailnet_settings.set_phones_enabled(self._cfg, False)
                await self.switch_off()
        self._tailnet.changed()

    def mint(self) -> dict[str, Any]:
        """A code, in the part of the address that browsers send to nobody."""
        if not self.on:
            raise HTTPException(status_code=409, detail=tr("phone.off"))
        address = self.entrance.state["address"] if self.entrance.state["state"] == "on" else None
        if not address:
            raise HTTPException(status_code=409, detail=tr("phone.no_address"))
        minted = self.codes.mint()
        return {"url": f"{address}/phone#{minted.pop('code')}", **minted}

    def document(self) -> dict[str, Any]:
        state = self.entrance.state if self.entrance is not None else {"state": "off", "address": None, "reason": None}
        return {"enabled": self.on, "entrance": state, "list": self._sched.list_phones(),
                "by_address": self._cfg.network_mode != "local"}


def register_live_phone_routes(app: FastAPI, *, cfg: Any, sched: Any, tailnet: Tailnet) -> None:
    phones = tailnet.phones

    @app.post("/api/live/tailnet/phones/enable")
    async def live_phones_enable(body: PhonesRequest, request: Request) -> dict[str, Any]:
        require_operator(app, cfg, request)
        await phones.enable(body.enabled)
        tailnet.read_soon()
        return tailnet.document()

    @app.post("/api/live/tailnet/phones/code")
    async def live_phones_code(request: Request) -> dict[str, Any]:
        require_operator(app, cfg, request)
        return phones.mint()

    @app.get("/api/live/tailnet/phones/code/{code_id}")
    async def live_phones_code_status(code_id: str) -> dict[str, Any]:
        """Whether a phone has used it: `pending`, `used`, `expired` or `unknown`."""
        return {"status": phones.codes.status(code_id) if phones.codes is not None else "unknown"}

    @app.delete("/api/live/tailnet/phones/{phone_id}")
    async def live_phones_remove(phone_id: str, request: Request) -> dict[str, Any]:
        require_operator(app, cfg, request)
        if not sched.remove_phone(phone_id):
            raise HTTPException(status_code=404, detail=tr("phone.gone"))
        tailnet.changed()
        return tailnet.document()
