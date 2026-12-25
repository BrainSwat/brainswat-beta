"""The host side of pairing over Tailscale: who this BrainSwat is, who asks to join it, and finding it on other computers.

Everything another computer says is untrusted text: it is checked, cut and cleaned here. Requests live in memory only.
A request's secret is kept as its hash; the pairing token of an approved one is kept until the asker fetches it, once.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import platform
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ma_core.config import utc_now_iso
from ma_core.tailnet_settings import INSTANCE_ID, enabled, instance_id, set_enabled  # noqa: F401  (offered to others)
from ma_core.version import package_version

if TYPE_CHECKING:
    from ma_core.tailnet import Caller, Tailscale

logger = logging.getLogger(__name__)

TAILNET_PORTS = (47610, 47611, 47612, 47613)
APP = "brainswat"
HELLO_PATH = "/api/tailnet/hello"
MAX_OPEN_REQUESTS = 5
REQUEST_SEC = 300
PAIRING_SEC = 300
MAX_WHOIS = 2  # processes at a time, for callers nobody knows yet
PROBE_SEC = 2.0
MAX_HELLO_BYTES = 4096
SYSTEMS = ("windows", "macos", "linux")
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,39}")


def clean(value: Any, limit: int = 80) -> str:
    """One line of printable text (which excludes control and direction characters), at most `limit` characters."""
    text = "".join(ch if ch.isprintable() else " " for ch in value[:limit * 4]) if isinstance(value, str) else ""
    return " ".join(text.split())[:limit]


def _system(value: Any) -> str:
    return value if value in SYSTEMS else ""


def _version(value: Any) -> str:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else ""


@dataclass(frozen=True)
class Hello:
    """What a BrainSwat on another computer says about itself."""

    port: int
    instance_id: str
    name: str
    os: str
    version: str


async def probe(ip: str, *, transport: Any = None) -> list[Hello]:
    """The BrainSwats that answer at a computer of the tailnet: every port, at most `PROBE_SEC` in all."""
    import httpx

    async def ask(client: httpx.AsyncClient, port: int) -> Hello | None:
        received = b""
        async with client.stream("GET", f"http://{ip}:{port}{HELLO_PATH}") as response:
            if response.status_code != 200:
                return None
            async for part in response.aiter_raw():
                received += part
                if len(received) > MAX_HELLO_BYTES:
                    return None
        said = json.loads(received)
        if not isinstance(said, dict) or said.get("app") != APP:
            return None
        found = said.get("instance_id")
        if not (isinstance(found, str) and INSTANCE_ID.fullmatch(found)):
            return None
        return Hello(port, found, clean(said.get("name")), _system(said.get("os")), _version(said.get("version")))

    async def bounded(client: httpx.AsyncClient, port: int) -> Hello | None:
        try:
            async with asyncio.timeout(PROBE_SEC):
                return await ask(client, port)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, OSError, ValueError, RecursionError):
            return None

    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=PROBE_SEC, transport=transport, headers={"Accept-Encoding": "identity"},
    ) as client:
        found = await asyncio.gather(*(bounded(client, port) for port in TAILNET_PORTS))
    return [hello for hello in found if hello is not None]


class Refused(Exception):
    """An answer to somebody who asks to join; `reason` is a code, and says nothing about anybody else."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


@dataclass
class _Request:
    id: str
    secret_hash: str
    instance_id: str
    stable_id: str
    name: str
    os: str
    version: str
    account: str
    code: str
    expires_at: float
    asked_at: str = field(default_factory=utc_now_iso)
    state: str = "waiting"  # approved, denied
    token: str = field(default="", repr=False)
    node_id: str = ""


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", "replace")).hexdigest()


class TailnetHost:
    def __init__(
        self, config: Any, sched: Any, tailscale: Tailscale, *, on_change: Callable[[], None],
        own_node_id: Callable[[], str | None] = lambda: None, clock: Callable[[], float] = time.time,
    ) -> None:
        self._config = config
        self._sched = sched
        self._tailscale = tailscale
        self._on_change = on_change
        self._own_node_id = own_node_id
        self._clock = clock
        self._requests: dict[str, _Request] = {}
        self._whois = asyncio.Semaphore(MAX_WHOIS)
        self._asking = 0
        self._instance_id = instance_id(config)

    def hello(self) -> dict[str, Any]:
        system = platform.system().lower()
        return {
            "app": APP, "instance_id": self._instance_id,
            "name": self._tailscale.status().computer or clean(platform.node()),
            "os": "macos" if system == "darwin" else _system(system), "version": package_version() or "",
        }

    # --- the asker's side, over the entrance --------------------------------------------------------------------------

    async def ask(self, ip: str, port: int, body: Any) -> dict[str, Any]:
        """Take a request to join. Raises Refused."""
        asker = body.get("instance_id") if isinstance(body, dict) else None
        if not (isinstance(asker, str) and INSTANCE_ID.fullmatch(asker)):
            raise Refused(400, "bad_request")
        if asker == self._instance_id:
            raise Refused(409, "same_computer")
        if self._asking >= MAX_OPEN_REQUESTS:
            raise Refused(429, "too_many")
        self._asking += 1
        try:
            async with self._whois:
                caller = await asyncio.to_thread(self._tailscale.whois, ip, port)
        except Exception as exc:  # whatever is wrong with Tailscale, nobody is let in for it
            logger.warning("Could not ask Tailscale who wants to join: %s", type(exc).__name__)
            caller = None
        finally:
            self._asking -= 1
        if not self._may_ask(caller):
            raise Refused(403, "other_user")
        assert caller is not None
        self._sweep()
        for former in [r for r in self._requests.values() if r.stable_id == caller.stable_id or r.instance_id == asker]:
            if former.stable_id != caller.stable_id:  # an instance ID is no secret: it ends nobody else's request
                raise Refused(409, "already_asking")
            self._drop(former)
        if len(self._requests) >= MAX_OPEN_REQUESTS:
            raise Refused(429, "too_many")
        known = next((p for p in self._tailscale.status().peers if p.stable_id == caller.stable_id), None)
        secret = secrets.token_urlsafe(32)
        request = _Request(
            id=secrets.token_urlsafe(12), secret_hash=_hash(secret), instance_id=asker, stable_id=caller.stable_id,
            # Tailscale's word for the computer's name; what it says about itself is no proof of anything.
            name=clean(caller.name) or "?", os=_system(known.os if known else body.get("os")),
            version=_version(body.get("version")), account=clean(caller.account),
            code=f"{secrets.randbelow(1_000_000):06d}", expires_at=self._clock() + REQUEST_SEC,
        )
        self._requests[request.id] = request
        self._on_change()
        return {"id": request.id, "secret": secret, "code": request.code, "state": "waiting",
                "expires_at": int(request.expires_at)}

    def _may_ask(self, caller: Caller | None) -> bool:
        own = self._tailscale.status().user_id
        return caller is not None and not caller.tagged and bool(caller.stable_id) and bool(own) and caller.user_id == own

    def _mine(self, request_id: str, secret: str) -> _Request:
        self._sweep()
        request = self._requests.get(request_id)
        if not hmac.compare_digest(_hash(secret), request.secret_hash if request else _hash("")) or request is None:
            raise Refused(404, "unknown")
        return request

    def poll(self, request_id: str, secret: str) -> dict[str, Any]:
        """How the request stands; with the approval comes the pairing token, and with that the request is over."""
        request = self._mine(request_id, secret)
        if request.state == "waiting":
            return {"state": "waiting", "expires_at": int(request.expires_at)}
        del self._requests[request.id]
        self._on_change()
        if request.state == "denied":
            return {"state": "denied"}
        return {"state": "approved", "pairing_token": request.token, "node_id": request.node_id}

    def withdraw(self, request_id: str, secret: str) -> None:
        self._drop(self._mine(request_id, secret))
        self._on_change()

    # --- the operator's side ------------------------------------------------------------------------------------------

    def requests(self) -> list[dict[str, Any]]:
        """Those that wait for an answer. Asked from any thread."""
        now = self._clock()
        return [
            {key: getattr(r, key) for key in ("id", "name", "os", "version", "account", "code", "asked_at")}
            | {"expires_at": int(r.expires_at)}
            for r in list(self._requests.values()) if r.state == "waiting" and r.expires_at > now
        ]

    def _waiting(self, request_id: str) -> _Request:
        self._sweep()
        request = self._requests.get(request_id)
        if request is None or request.state != "waiting":
            raise LookupError(request_id)
        return request

    def approve(self, request_id: str) -> None:
        """Let the computer join: the next poll of the one that asked gets a pairing token for one node ID. LookupError when
        the request has ended or was answered before."""
        request = self._waiting(request_id)
        own = self._own_node_id()
        node_id = self._sched.reserve_tailnet_node(
            instance_id=request.instance_id, stable_id=request.stable_id, name=request.name,
            reserved=frozenset({own} if own else ()),
        )
        issued = self._sched.create_pairing_token(
            label=request.name, suggested_node_id=node_id, network_hint="lan", ttl_sec=PAIRING_SEC, fixed_node=True)
        request.state, request.node_id, request.token = "approved", node_id, issued["pairing_token"]
        request.expires_at = self._clock() + PAIRING_SEC
        self._on_change()

    def deny(self, request_id: str) -> None:
        self._waiting(request_id).state = "denied"
        self._on_change()

    def close(self) -> None:
        """The entrance is switched off: nothing that was asked or approved here counts any more."""
        for request in list(self._requests.values()):
            self._drop(request)

    def sweep(self) -> None:
        if self._sweep():
            self._on_change()

    def _sweep(self) -> bool:
        now = self._clock()
        over = [request for request in self._requests.values() if request.expires_at <= now]
        for request in over:
            self._drop(request)
        return bool(over)

    def _drop(self, request: _Request) -> None:
        self._requests.pop(request.id, None)
        if request.token:
            self._sched.void_pairing_token(request.node_id)
