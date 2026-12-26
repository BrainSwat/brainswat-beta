"""`/api/live/tailnet`: pairing with other computers over Tailscale.

This module is loaded at every start and does nothing by itself: the parts of the feature are imported the first time
somebody looks at it, or at the start when it is switched on (`Tailnet._parts`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from ma_broker.scheduler import BrokerScheduler
from ma_core import tailnet_settings
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.messages import MESSAGES, tr
from ma_core.serve_routes._support import require_operator
from ma_core.serve_routes.live_phones import Phones, register_live_phone_routes
from ma_core.version import package_version

logger = logging.getLogger(__name__)

LOOKED_SEC = 45.0  # a page that shows this asks again well within that time
FAST_SEC, SLOW_SEC = 15.0, 60.0
BUSY_SEC = 2.0  # while an installation runs
MAX_PROBES = 8


class EnableRequest(BaseModel):
    enabled: bool


class JoinRequest(BaseModel):
    peer_id: str


class _Parts:
    """The modules of the feature, imported when it is used. Tests give their own."""

    def __init__(self) -> None:
        from ma_core import tailnet_host, tailnet_install
        from ma_core.tailnet import Tailscale

        self.tailscale = Tailscale()
        self.install = tailnet_install
        self.probe = tailnet_host.probe

    @staticmethod
    def joined(config: BrokerConfig, tailscale: Any, *, embedded: Any, on_change: Callable[[], None]) -> Any:
        from ma_core.joined import JoinedHosts

        return JoinedHosts(config, tailscale, embedded=embedded, on_change=on_change)

    @staticmethod
    def entrance(gate: Any, *, on_change: Callable[[], None], ports: tuple[int, ...] | None = None) -> Any:
        from ma_core.tailnet_gate import TAILNET_PORTS, Entrance

        return Entrance(gate, on_change=on_change, ports=ports or TAILNET_PORTS)


class Tailnet:
    """Everything of the feature in this process. All of it runs on the server's loop, except Tailscale's own program."""

    def __init__(
        self, app: FastAPI, cfg: BrokerConfig, sched: BrokerScheduler, *, make_parts: Callable[[], Any] = _Parts,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._app = app
        self._cfg = cfg
        self._sched = sched
        self._make_parts = make_parts
        self._made: Any = None
        self._clock = clock
        self._loop: asyncio.AbstractEventLoop | None = None
        self._watching: asyncio.Task[None] | None = None
        self._looking: asyncio.Task[None] | None = None
        self._woken = asyncio.Event()
        self._looked_at = self._read_at = float("-inf")
        self._told: Any = None
        self._switching = asyncio.Lock()
        self._found: dict[str, list[Any]] = {}  # by device, the BrainSwats that answered at the last look
        self._peers_at: str | None = None
        self._paused: list[dict[str, str]] | None = None  # the saved hosts, while the feature is off
        self.on = False
        self.phones = Phones(app, cfg, sched, self)  # switched on by itself
        self.host: Any = None
        self.entrance: Any = None
        self.joined: Any = None

    @property
    def _parts(self) -> Any:
        if self._made is None:
            self._made = self._make_parts()
        return self._made

    # --- with the server ----------------------------------------------------------------------------------------------

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if tailnet_settings.enabled(self._cfg):
            try:
                await self._switch_on()
            except Exception:  # never the reason why BrainSwat does not start
                logger.exception("Pairing over Tailscale could not be started")
                await self._switch_off()
        await self.phones.start()

    async def stop(self) -> None:
        """The entrance first, then the work for other computers; the rest of the server ends after this."""
        for task in (self._watching, self._looking):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        try:
            await self.phones.switch_off()
            await self._switch_off()
            if self._made is not None:
                await asyncio.to_thread(self._made.tailscale.cancel_login)
        except Exception:
            logger.exception("Pairing over Tailscale did not end cleanly")
        self._loop = None

    async def _switch_on(self) -> None:
        from ma_core.tailnet_gate import TailnetGate
        from ma_core.tailnet_host import TailnetHost

        parts = self._parts
        embedded = getattr(self._app.state, "embedded_worker", None)
        self.host = TailnetHost(
            self._cfg, self._sched, parts.tailscale, on_change=self.changed,
            own_node_id=lambda: embedded.config.node_id if embedded is not None else None,
        )
        self.entrance = parts.entrance(TailnetGate(self._app, self._sched, self.host), on_change=self.changed)
        self._sched.tailnet_requests = self.host.requests
        self.on = True
        self._place_entrance()
        self.joined = self._app.state.joined = parts.joined(
            self._cfg, parts.tailscale, embedded=embedded, on_change=self.changed)
        self.joined.hold(self._sched.winding_down)
        await self.joined.start()
        self._watch()

    async def _switch_off(self) -> None:
        self.on = False
        self._sched.tailnet_requests = None
        entrance, host, joined = self.entrance, self.host, self.joined
        self.entrance = self.host = self.joined = self._app.state.joined = None
        if entrance is not None:
            await entrance.stop()
        if host is not None:
            host.close()
        if joined is not None:
            await joined.stop()
        self._paused = None  # to be read again, now that nothing changes them any more

    # --- what is known, and when it is read again -----------------------------------------------------------------------

    def changed(self) -> None:
        """Have the open pages read again. Called from any thread; no Brain and no phone hears of it."""
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._sched._tell_pages, "tailnet.changed", None)
            except RuntimeError:  # the server has stopped
                pass

    def look_after(self) -> None:
        """Somebody is looking: keep what is shown up to date for a while."""
        self._looked_at = self._clock()
        self._watch()
        if self._clock() - self._read_at > FAST_SEC:
            self._woken.set()

    def _watch(self) -> None:
        if self._loop is not None and (self._watching is None or self._watching.done()):
            self._watching = asyncio.create_task(self._keep_reading())

    def _looked(self) -> bool:
        return self._clock() - self._looked_at < LOOKED_SEC

    async def _keep_reading(self) -> None:
        """While one of the two entrances is on, or somebody looks. Otherwise it ends, and nothing of the feature runs."""
        while self.on or self.phones.on or self._looked():
            self._woken.clear()
            try:
                await self.read()
                while self._parts.install.status(self._cfg).get("running"):
                    await asyncio.sleep(BUSY_SEC)
                    self._tell_if_changed()
                    self._read_at = float("-inf")  # it has changed what was read before
                if self._read_at == float("-inf"):
                    continue
            except Exception:
                logger.exception("Reading the state of Tailscale failed")
            try:
                await asyncio.wait_for(self._woken.wait(), FAST_SEC if self._looked() else SLOW_SEC)
            except TimeoutError:
                pass

    async def read(self) -> None:
        parts = self._parts
        self._read_at = self._clock()
        await asyncio.to_thread(parts.tailscale.refresh)
        if "missing" in (parts.install.firewall(self._cfg), self.phones.on and self.phones.firewall()):
            await asyncio.to_thread(parts.install.check_firewall, self._cfg)
        if self.host is not None:
            self.host.sweep()
        self._place_entrance()
        self._tell_if_changed()

    def _tell_if_changed(self) -> None:
        parts = self._parts
        now = (parts.tailscale.status(), parts.install.status(self._cfg), parts.install.firewall(self._cfg))
        if now != self._told:
            if self.joined is not None and self._told is not None and now[0] != self._told[0]:
                self.joined.network_changed()
            self._told = now
            self.changed()

    def _place_entrance(self) -> None:
        if self.entrance is not None:
            self._place(self.entrance, self._parts.install.firewall(self._cfg))
        self.phones.place()

    def _place(self, entrance: Any, firewall: str) -> None:
        status = self._parts.tailscale.status()
        if status.state in ("starting", "error") and status.detail != "other_user" and entrance.state["state"] == "on":
            return  # not read this time, which says nothing: closing would cut off every computer at work here
        if not (status.state in ("online", "offline") and status.tun and status.ip):
            entrance.listen_on(None, "userspace" if status.state == "userspace" else "tailscale")
        elif firewall == "missing":
            entrance.listen_on(None, "firewall")
        else:
            entrance.listen_on(status.ip)

    # --- the document ---------------------------------------------------------------------------------------------------

    def document(self) -> dict[str, Any]:
        """Everything the page shows of this. Reads what is known and starts nothing."""
        parts = self._parts
        status = parts.tailscale.status()
        helpers = self._sched.tailnet_helpers()
        saved = self._saved_hosts()
        hosts = self.joined.hosts() if self.joined is not None else [self._paused_host(host) for host in saved]
        removed = {host["instance_id"] for host in hosts if host["state"] == "removed"}
        host_devices = {host.get("stable_id") for host in saved if host["instance_id"] not in removed}
        helper_devices = {helper["stable_id"] for helper in helpers}
        paired = {known["instance_id"] for known in [*hosts, *helpers]} - removed
        return {
            "enabled": self.on,
            "tailscale": {
                "state": status.state, "detail": status.detail, "account": status.account,
                "computer": status.computer, "ip": status.ip, "login_url": status.login_url, "command": status.command,
            },
            "install": parts.install.status(self._cfg),
            "entrance": {
                **(self.entrance.state if self.entrance is not None else {"state": "off", "address": None, "reason": None}),
                "firewall": parts.install.firewall(self._cfg),
            },
            "peers": [self._peer(peer, host_devices, helper_devices, paired) for peer in status.peers],
            "peers_at": self._peers_at,
            "looking": self._looking is not None and not self._looking.done(),
            "asking": self.joined.asking() if self.joined is not None else None,
            "requests": [
                {key: value for key, value in request.items() if key != "asked_at"}
                for request in (self.host.requests() if self.host is not None else [])
            ],
            "hosts": hosts,
            "helpers": [{key: helper[key] for key in ("node_id", "instance_id", "name")} for helper in helpers],
            "phones": self.phones.document(),
        }

    def _saved_hosts(self) -> list[dict[str, str]]:
        if self.on:
            return tailnet_settings.saved_hosts(self._cfg)
        if self._paused is None:
            self._paused = tailnet_settings.saved_hosts(self._cfg)
        return self._paused

    @staticmethod
    def _paused_host(saved: dict[str, str]) -> dict[str, Any]:
        """In the form of `JoinedHosts.hosts`, for the time when nothing of it runs."""
        version, state = saved.get("version", ""), saved.get("state", "paused")
        return {
            "instance_id": saved["instance_id"], "name": saved.get("name", ""), "node_id": saved.get("node_id", ""),
            "state": state, "since": saved.get("since") or saved.get("joined_at", ""), "reason": saved.get("reason"),
            "version": version, "version_differs": bool(version) and version != (package_version() or ""), "tasks": [],
        }

    def _peer(self, peer: Any, host_devices: set[Any], helper_devices: set[Any], paired: set[str]) -> dict[str, Any]:
        """The relation is what was agreed, whether or not the computer answered the last look."""
        found = self._found.get(peer.stable_id, [])
        # Of several on one computer the one that has to do with this one.
        hello = next((h for h in found if h.instance_id in paired), found[0] if found else None)
        is_host, is_helper = peer.stable_id in host_devices, peer.stable_id in helper_devices
        return {
            "id": peer.stable_id, "name": peer.name, "os": peer.os, "online": peer.online, "same_user": peer.same_user,
            "brainswat": {"instance_id": hello.instance_id, "version": hello.version} if hello else None,
            "relation": "both" if is_host and is_helper else "host" if is_host else "helper" if is_helper else "none",
        }

    # --- what the operator does -----------------------------------------------------------------------------------------

    async def require_tun(self) -> None:
        """A Tailscale without a network of its own hands every connection from outside on from 127.0.0.1, which local
        mode takes for the operator."""
        status = await asyncio.to_thread(self._parts.tailscale.refresh)
        if status.state == "userspace" or (status.state in ("online", "offline") and not status.tun):
            raise HTTPException(status_code=409, detail=tr("tailnet.userspace"))

    async def enable(self, on: bool) -> None:
        async with self._switching:
            if on == self.on:
                return
            if on:
                await self.require_tun()
                try:
                    await self._switch_on()
                except Exception:
                    await self._switch_off()
                    raise
                tailnet_settings.set_enabled(self._cfg, True)
            else:
                tailnet_settings.set_enabled(self._cfg, False)
                await self._switch_off()
        self.changed()

    def require_on(self) -> None:
        if not self.on:
            raise HTTPException(status_code=409, detail=tr("tailnet.off"))

    def look(self) -> None:
        """Ask the online computers of the same user whether BrainSwat runs there."""
        if self._looking is None or self._looking.done():
            self._looking = asyncio.create_task(self._look())

    async def _look(self) -> None:
        places = asyncio.Semaphore(MAX_PROBES)

        async def ask(peer: Any) -> tuple[str, list[Any]]:
            async with places:
                return peer.stable_id, await self._parts.probe(peer.ip)

        try:
            await self.read()
            peers = [p for p in self._parts.tailscale.status().peers if p.online and p.same_user and p.ip]
            self._found = dict(await asyncio.gather(*(ask(peer) for peer in peers)))
            self._peers_at = utc_now_iso()
        except Exception:
            logger.exception("Looking for BrainSwat on other computers failed")
        finally:
            asyncio.get_running_loop().call_soon(self.changed)  # when this has ended, so that nobody reads `looking`

    def join(self, peer_id: str) -> None:
        self.require_on()
        peer = next((p for p in self._parts.tailscale.status().peers if p.stable_id == peer_id), None)
        if peer is None:
            raise HTTPException(status_code=409, detail=tr("tailnet.join.gone"))
        try:
            self.joined.ask(peer)
        except Exception as exc:
            message = f"tailnet.join.{getattr(exc, 'code', '')}"
            if message not in MESSAGES:
                raise
            raise HTTPException(status_code=409, detail=tr(message)) from exc

    def read_soon(self) -> None:
        """Something was started that changes what the next reading finds."""
        self._read_at = float("-inf")
        self.look_after()


def register_live_tailnet_routes(
    app: FastAPI, *, cfg: BrokerConfig, sched: BrokerScheduler, make_parts: Callable[[], Any] = _Parts,
) -> Tailnet:
    """The caller starts and stops what this returns with the server."""
    tailnet = Tailnet(app, cfg, sched, make_parts=make_parts)
    app.state.tailnet, app.state.joined = tailnet, None
    register_live_phone_routes(app, cfg=cfg, sched=sched, tailnet=tailnet)

    @app.get("/api/live/tailnet")
    async def live_tailnet() -> dict[str, Any]:
        tailnet.look_after()
        return tailnet.document()

    @app.post("/api/live/tailnet/enable")
    async def live_tailnet_enable(body: EnableRequest, request: Request) -> dict[str, Any]:
        require_operator(app, cfg, request)
        await tailnet.enable(body.enabled)
        tailnet.read_soon()
        return tailnet.document()

    def action(path: str, act: Callable[[], Any]) -> None:
        @app.post(f"/api/live/tailnet/{path}", name=f"live_tailnet_{path}")
        async def live_tailnet_action(request: Request) -> dict[str, Any]:
            require_operator(app, cfg, request)
            await asyncio.to_thread(act)
            tailnet.read_soon()
            return tailnet.document()

    action("install", lambda: tailnet._parts.install.start(cfg))
    action("install/cancel", lambda: tailnet._parts.install.cancel(cfg))
    action("allow", lambda: tailnet._parts.install.allow(cfg))
    action("login", lambda: tailnet._parts.tailscale.start_login())
    action("login/cancel", lambda: tailnet._parts.tailscale.cancel_login())

    @app.post("/api/live/tailnet/look")
    async def live_tailnet_look(request: Request) -> dict[str, Any]:
        require_operator(app, cfg, request)
        tailnet.require_on()
        tailnet.look()
        tailnet.look_after()
        return tailnet.document()

    @app.post("/api/live/tailnet/join")
    async def live_tailnet_join(body: JoinRequest, request: Request) -> dict[str, Any]:
        """The operator has confirmed that the other computer will be able to run commands on this one."""
        require_operator(app, cfg, request)
        tailnet.join(body.peer_id)
        return tailnet.document()

    @app.post("/api/live/tailnet/join/cancel")
    async def live_tailnet_join_cancel(request: Request) -> dict[str, Any]:
        require_operator(app, cfg, request)
        tailnet.require_on()
        tailnet.joined.cancel()
        return tailnet.document()

    # Whether a computer may join is the operator's answer alone: no Brain route and no MCP tool leads here.
    @app.post("/api/live/tailnet/requests/{request_id}/{answer}")
    async def live_tailnet_answer(request_id: str, answer: str, request: Request) -> dict[str, Any]:
        require_operator(app, cfg, request)
        if answer not in ("approve", "deny"):
            raise HTTPException(status_code=404, detail="Not Found")
        tailnet.require_on()
        try:
            getattr(tailnet.host, answer)(request_id)
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=tr("tailnet.request_over")) from exc
        return tailnet.document()

    @app.post("/api/live/tailnet/hosts/{instance_id}/leave")
    async def live_tailnet_leave(instance_id: str, request: Request) -> dict[str, Any]:
        require_operator(app, cfg, request)
        tailnet.require_on()
        try:
            tailnet.joined.leave(instance_id)
        except KeyError as exc:
            raise HTTPException(status_code=409, detail=tr("tailnet.not_joined")) from exc
        await asyncio.sleep(0)  # it starts on this loop's next turn, and the answer is to say that it is leaving
        return tailnet.document()

    return tailnet
