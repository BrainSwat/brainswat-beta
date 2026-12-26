"""The entrance for other computers of the tailnet: a second listener on this computer's Tailscale address, and the gate
in front of the application that decides who passes. The one for a phone (`ma_core/phone_gate.py`) is built from the same
parts: `Gate` and `Entrance`.

The gate trusts nothing the application's own checks trust in local mode: not the client's address, not the shared Worker,
HMAC and operator secrets (public `dev-*` values there). A caller is one paired node, by the credential issued to it, or a
Brain that works on such a node. What is not in the table below is answered 404 before the application sees it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import hmac
import ipaddress
import json
import logging
import re
import socket
import sys
from collections.abc import Awaitable, Callable, Iterator
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

import uvicorn

from ma_core.operator_auth import ASGIApp, Receive, Scope, Send
from ma_core.security import env_lock_token
from ma_core.tailnet_host import HELLO_PATH, TAILNET_PORTS, Refused

if TYPE_CHECKING:
    from ma_core.tailnet_host import TailnetHost

logger = logging.getLogger(__name__)

TAILNET = "100.64.0.0/10"  # every Tailscale IPv4 address
OPEN_BODY_BYTES = 4096
PAIR_BODY_BYTES = 64 * 1024  # it names the CLIs found on the computer, which takes more than 4 KB
OPEN_BODY_SEC = 10.0
RECHECK_SEC = 2.0
MAX_CONNECTIONS = 256
RETRY_SEC = 5.0
STOP_SEC = 3  # as the main server (`ma_core/serve.py`)

_ID = r"[A-Za-z0-9_-]{1,96}"
_PATH = re.compile(r"(/[A-Za-z0-9_-][A-Za-z0-9._-]*)+")
_REQUESTS = "/api/tailnet/requests"
_REQUEST = re.compile(rf"{_REQUESTS}/({_ID})")
_ENV_LOCKS = re.compile(r"/api/v1/worker/env-locks/(acquire|heartbeat|release)")
_CONFIG = re.compile(rf"/api/v1/worker/config/({_ID})")
_NODE_CALLS = (
    ("POST", re.compile(r"/api/v1/worker/(register|claim|leave|away)")),
    ("GET", _CONFIG),
    ("GET", re.compile(r"/api/v1/worker/stream")),
    ("GET", re.compile(r"/api/v1/worker/release(/wheel)?")),
    ("GET", re.compile(rf"/api/v1/worker/skills/{_ID}")),
    ("POST", re.compile(rf"/api/v1/worker/tasks/{_ID}/(heartbeat|report|artifacts)")),
    ("POST", re.compile(rf"/api/v1/worker/diagnostics/{_ID}/(result|progress)")),
    ("GET", re.compile(rf"/api/v1/worker/diagnostics/{_ID}/files/{_ID}")),
)
_BRAIN = re.compile(rf"/api/v1/brain(/{_ID})+")
_GIT_REFS = re.compile(rf"/git/{_ID}\.git/info/refs")
_GIT_PACK = re.compile(rf"/git/{_ID}\.git/(git-upload-pack|git-receive-pack)")
_GIT_SERVICES = (b"service=git-upload-pack", b"service=git-receive-pack")
# A second one of these could be read by the gate and another by the application.
_SINGLE = frozenset({b"authorization", b"host", b"x-ma-worker-node", b"x-ma-timestamp", b"x-ma-signature"})
_DROPPED = frozenset({b"authorization", b"x-ma-worker-node", b"cookie", b"forwarded", b"x-real-ip"})

_REMOVED = {
    "node_retired": (403, "This computer was removed"),
    "credentials_revoked": (401, "The credentials of this computer were revoked"),
}


class _No(Exception):
    """Refused. `reason` is what a joined computer goes by: it is only ever sent with a credential that was once valid."""

    def __init__(self, status: int = 404, detail: str = "Not found", *, reason: str = "", challenge: bool = False) -> None:
        super().__init__(detail)
        self.status, self.detail, self.reason, self.challenge = status, detail, reason, challenge


async def _answer(send: Send, status: int, body: dict[str, Any], *, challenge: bytes = b"", cookie: str = "") -> None:
    data = json.dumps(body, ensure_ascii=False).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode()),
               (b"cache-control", b"no-store")]
    if challenge:
        headers.append((b"www-authenticate", challenge))
    if cookie:
        headers.append((b"set-cookie", cookie.encode("latin-1")))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": data})


async def _read(receive: Receive, limit: int) -> bytes:
    """The body of somebody without a credential: only so much of it, and only for so long."""
    body, more = b"", True
    try:
        async with asyncio.timeout(OPEN_BODY_SEC):
            while more:
                message = await receive()
                if message["type"] != "http.request":
                    raise _No(400, "Bad request")
                body, more = body + message.get("body", b""), message.get("more_body", False)
                if len(body) > limit:
                    raise _No(413, "Too large")
    except TimeoutError:
        raise _No(408, "Too slow") from None
    return body


def _object(body: bytes) -> dict[str, Any]:
    try:
        found = json.loads(body)
    except (ValueError, RecursionError):
        found = None
    if not isinstance(found, dict):
        raise _No(400, "Bad request")
    return found


def _again(body: bytes, receive: Receive) -> Receive:
    """`receive` for the application, starting with a body that was read here."""
    first = [{"type": "http.request", "body": body, "more_body": False}]

    async def replay() -> dict[str, Any]:
        return first.pop() if first else await receive()

    return replay


def _token(authorization: bytes | None, *, basic: bool = False) -> str:
    scheme, _, value = (authorization or b"").decode("latin-1").strip().partition(" ")
    if scheme.lower() == "bearer":
        return value.strip()
    if basic and scheme.lower() == "basic":
        try:
            return base64.b64decode(value.strip(), validate=True).decode("utf-8").partition(":")[2]
        except ValueError:
            pass
    return ""


class Gate:
    """What every gate on this address does: it reads a request in one way only, and ends what runs when its caller may no
    longer be here. `_serve` decides."""

    single: frozenset[bytes] = _SINGLE
    challenge = b'Basic realm="ma-git"'  # git sends its credential only when it is asked for one

    def __init__(self, app: ASGIApp, *, network: str = TAILNET, recheck_sec: float = RECHECK_SEC) -> None:
        self._app = app
        self._network = ipaddress.ip_network(network)
        self._recheck_sec = recheck_sec
        self.authority = ""  # `address:port` it is reached at; set by the listener

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        if scope["type"] != "http":
            return
        try:
            await self._serve(scope, receive, send)
        except _No as no:
            await _answer(send, no.status, {"detail": no.detail, **({"reason": no.reason} if no.reason else {})},
                          challenge=self.challenge if no.challenge else b"")
        except Refused as refused:
            await _answer(send, refused.status, {"detail": refused.reason, "reason": refused.reason})

    async def _serve(self, scope: Scope, receive: Receive, send: Send) -> None:
        raise NotImplementedError

    # --- what is odd is refused, not repaired -------------------------------------------------------------------------

    def _plain(self, path: str) -> bool:
        return _PATH.fullmatch(path) is not None

    def _checked(self, scope: Scope) -> tuple[str, dict[bytes, bytes]]:
        """The path and the headers, if there is only one way to read them."""
        try:
            client = ipaddress.ip_address((scope.get("client") or ("", 0))[0])
        except ValueError:
            raise _No() from None
        if client not in self._network:  # e.g. a computer of the local network that sends packets for this address here
            raise _No()
        path = scope.get("path", "")
        if (
            scope.get("raw_path", path.encode()) != path.encode("utf-8", "replace") or scope.get("root_path")
            or not self._plain(path)
        ):
            raise _No()
        headers: dict[bytes, bytes] = {}
        for name, value in scope.get("headers", []):
            name = name.lower()
            if name in headers and name in self.single:
                raise _No(400, "Bad request")
            headers[name] = value
        if headers.get(b"host", b"").decode("latin-1") != self.authority:
            raise _No()
        try:
            named = parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True, max_num_fields=32)
        except ValueError:
            raise _No(400, "Bad request") from None
        if {"token", "login_code"} & {name.lower() for name in named}:
            raise _No(400, "Bad request")
        return path, headers

    async def _watched(self, scope: Scope, receive: Receive, send: Send, still: Callable[[], Any]) -> None:
        """Run the application for as long as the caller may be here: a Brain waits up to an hour for events, and a
        computer that was removed must not go on listening."""
        started = False

        async def sending(message: dict[str, Any]) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        work = asyncio.ensure_future(self._app(scope, receive, sending))
        try:
            while not (await asyncio.wait({work}, timeout=self._recheck_sec))[0]:
                if asyncio.iscoroutine(asked := still()):
                    await asked
            work.result()
        except _No:
            if not started:
                raise  # once the work has ended, see below
        finally:
            await self._end(work)

    @staticmethod
    async def _end(work: asyncio.Future[Any]) -> None:
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)


class TailnetGate(Gate):
    def __init__(self, app: ASGIApp, sched: Any, host: TailnetHost, *, network: str = TAILNET, recheck_sec: float = RECHECK_SEC) -> None:
        super().__init__(app, network=network, recheck_sec=recheck_sec)
        self._sched = sched
        self._host = host

    # --- who passes ---------------------------------------------------------------------------------------------------

    async def _serve(self, scope: Scope, receive: Receive, send: Send) -> None:
        path, headers = self._checked(scope)
        # No page in a browser has business here: another site could otherwise ask to join in the user's name.
        if b"origin" in headers or b"sec-fetch-site" in headers:
            raise _No()
        method = scope["method"]
        authorization = headers.get(b"authorization")
        if path.startswith("/api/tailnet/"):
            return await self._joining(method, path, authorization, scope, receive, send)
        if (method, path) == ("GET", "/api/health"):
            return await _answer(send, 200, {"status": "ok"})
        if (method, path) == ("POST", "/api/v1/worker/pair"):
            body = await _read(receive, PAIR_BODY_BYTES)
            _object(body)
            return await self._app(self._scope(scope), _again(body, receive), send)
        if method == "POST" and _ENV_LOCKS.fullmatch(path):
            body = await _read(receive, OPEN_BODY_BYTES)
            self._check_env_lock(_object(body))
            return await self._app(self._scope(scope), _again(body, receive), send)

        if any(method == allowed and pattern.fullmatch(path) for allowed, pattern in _NODE_CALLS):
            token = _token(authorization)
            node_id = self._node(token)
            self._check_names(path, scope, headers, node_id)
            return await self._watched(self._scope(scope, token, node_id), receive, send, lambda: self._node(token))
        if method in ("GET", "POST") and _BRAIN.fullmatch(path):
            token = _token(authorization)
            self._brain(token)
            return await self._watched(self._scope(scope, token), receive, send, lambda: self._brain(token))
        if (method == "POST" and _GIT_PACK.fullmatch(path)) or (
            method == "GET" and _GIT_REFS.fullmatch(path) and scope.get("query_string", b"") in _GIT_SERVICES
        ):
            token = _token(authorization, basic=True)
            who = self._git_caller(token)
            return await self._watched(self._scope(scope, token), receive, send, lambda: who(token))
        raise _No()

    def _node(self, token: str) -> str:
        node_id, standing = self._sched.credential_node(token) if token else (None, "unknown")
        if standing in _REMOVED:
            status, detail = _REMOVED[standing]
            raise _No(status, detail, reason=standing)
        if node_id is None or standing != "ok":
            raise _No(401, "This credential is not known here")
        return node_id

    def _brain(self, token: str) -> str:
        brain_id = self._sched.remote_brain(token) if token else None
        if brain_id is None:
            raise _No(401, "This credential is not known here")
        return brain_id

    def _git_caller(self, token: str) -> Callable[[str], str]:
        if token and self._sched.remote_brain(token) is not None:
            return self._brain
        try:
            self._node(token)
        except _No as no:
            no.challenge = no.status == 401
            raise
        return self._node

    @staticmethod
    def _check_names(path: str, scope: Scope, headers: dict[bytes, bytes], node_id: str) -> None:
        """Wherever a request names its node outside the body, it names the one its credential was issued to. (Bodies are
        checked by the routes, `ma_broker/routes/worker.py`.)"""
        named = [headers[b"x-ma-worker-node"].decode("latin-1")] if b"x-ma-worker-node" in headers else []
        if config := _CONFIG.fullmatch(path):
            named.append(config[1])
        if path == "/api/v1/worker/stream":
            named += parse_qs(scope.get("query_string", b"").decode("latin-1")).get("node_id", [""])
        if any(name != node_id for name in named):
            raise _No(403, "This credential belongs to another computer")

    def _check_env_lock(self, payload: dict[str, Any]) -> None:
        """`ma-env` shows a token made from the secret of the node that holds its task. The application would also take
        one made from the shared secret."""
        task_id, lease_id, token = (str(payload.get(key) or "") for key in ("task_id", "lease_id", "token"))
        node_id = self._sched.lease_node(lease_id)
        credentials = self._sched.get_node_credentials(node_id=node_id) if node_id else None
        expected = env_lock_token(str(credentials["hmac_secret"]), task_id, lease_id) if credentials else ""
        if not expected or not hmac.compare_digest(expected.encode(), token.encode("utf-8", "replace")):
            raise _No(401, "Invalid env lock token")
        if self._sched.credential_node(credentials["worker_token"])[1] != "ok":
            raise _No(403, _REMOVED["node_retired"][1], reason="node_retired")

    # --- passing it on ------------------------------------------------------------------------------------------------

    @staticmethod
    def _scope(scope: Scope, token: str = "", node_id: str = "") -> Scope:
        """The request as the application gets it: with the one credential that was checked, and without a word about
        whom it was forwarded for."""
        headers = [(name, value) for name, value in scope["headers"]
                   if name.lower() not in _DROPPED and not name.lower().startswith(b"x-forwarded-")]
        if token:
            headers.append((b"authorization", f"Bearer {token}".encode("latin-1")))
        if node_id:
            headers.append((b"x-ma-worker-node", node_id.encode("latin-1")))
        return {**scope, "headers": headers}

    # --- asking to join -----------------------------------------------------------------------------------------------

    async def _joining(
        self, method: str, path: str, authorization: bytes | None, scope: Scope, receive: Receive, send: Send,
    ) -> None:
        if (method, path) == ("GET", HELLO_PATH):
            return await _answer(send, 200, self._host.hello())
        if (method, path) == ("POST", _REQUESTS):
            body = _object(await _read(receive, OPEN_BODY_BYTES))
            ip, port = scope["client"][:2]
            return await _answer(send, 200, await self._host.ask(ip, port, body))
        if (asked := _REQUEST.fullmatch(path)) and method in ("GET", "DELETE"):
            secret = _token(authorization)
            if method == "GET":
                return await _answer(send, 200, self._host.poll(asked[1], secret))
            self._host.withdraw(asked[1], secret)
            return await _answer(send, 200, {"state": "withdrawn"})
        raise _No()


# --- the listener -----------------------------------------------------------------------------------------------------


class _Config(uvicorn.Config):
    def configure_logging(self) -> None:
        """The loggers belong to the main server: switching the access log off here would switch it off there too."""

    def load(self) -> None:
        super().load()
        protocol: Any = self.http_protocol_class

        def quiet(*args: Any, **kwargs: Any) -> Any:
            made = protocol(*args, **kwargs)
            made.access_log = False  # it would name the other computers, and it goes by the logger, not by the setting
            return made

        self.http_protocol_class = quiet  # type: ignore[assignment]


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield  # Ctrl+C and a stopped service are the main server's


def _bind(ip: str, port: int) -> socket.socket:
    listening = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":  # otherwise another program could take the same port as well
            listening.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listening.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listening.bind((ip, port))
        listening.listen(128)  # on Linux only this finds a port that somebody listens on with SO_REUSEADDR
        listening.setblocking(False)
    except BaseException:
        listening.close()
        raise
    return listening


class Entrance:
    """Listens where it is told to for as long as it is told to. It runs on the main server's loop, where every write of
    the scheduler belongs, and whatever happens to it, the main server goes on."""

    def __init__(
        self, gate: Gate, *, on_change: Callable[[], None], ports: tuple[int, ...] = TAILNET_PORTS,
        bind: Callable[[str, int], socket.socket] = _bind, retry_sec: float = RETRY_SEC,
    ) -> None:
        self._gate = gate
        self._on_change = on_change
        self._ports = ports
        self._bind = bind
        self._retry_sec = retry_sec
        self._wanted: str | None = None
        self._why = ""
        self._ip = ""
        self._server: _Server | None = None
        self._serving: asyncio.Task[None] | None = None
        self._task: asyncio.Task[None] | None = None
        self._woken = asyncio.Event()
        self.state: dict[str, Any] = {"state": "waiting", "address": None, "reason": None}

    def listen_on(self, ip: str | None, why: str = "") -> None:
        """The address to be reached at; None, and why, while there is none."""
        if (ip, why) != (self._wanted, self._why) or self._task is None:
            self._wanted, self._why = ip, why
            self._woken.set()
        if self._task is None:
            self._task = asyncio.create_task(self._keep())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self._close()

    def _say(self, state: str, address: str | None = None, reason: str | None = None) -> None:
        now = {"state": state, "address": address, "reason": reason}
        if now != self.state:
            self.state = now
            self._on_change()

    async def _keep(self) -> None:
        while True:
            self._woken.clear()
            try:
                await self._follow()
            except Exception:
                logger.exception("The entrance for other computers failed")
                self._say("error", reason="failed")
            waits: set[asyncio.Future[Any]] = {asyncio.ensure_future(self._woken.wait())}
            serving = {self._serving} if self._serving is not None else set()
            open_or_unwanted = self._serving is not None or self._wanted is None
            _, pending = await asyncio.wait(
                waits | serving, timeout=None if open_or_unwanted else self._retry_sec, return_when=asyncio.FIRST_COMPLETED)
            for wait in waits & pending:
                wait.cancel()

    async def _follow(self) -> None:
        if self._serving is not None and self._serving.done():
            await self._close()
            return self._say("error", reason="failed")  # and again after a while
        if self._serving is not None and self._ip != self._wanted:
            await self._close()
        if self._wanted is None:
            self._say("waiting", reason=self._why or None)
        elif self._serving is None:
            self._open(self._wanted)

    def _open(self, ip: str) -> None:
        reason = "ports_taken"
        for port in self._ports:
            try:
                listening = self._bind(ip, port)
            except OSError as exc:
                if exc.errno == errno.EADDRNOTAVAIL:  # Tailscale knows its address but does not have it yet
                    return self._say("waiting", reason="address")
                if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
                    reason = "failed"
                continue
            break
        else:
            return self._say("error", reason=reason)
        self._gate.authority = f"{ip}:{port}"
        self._ip = ip
        self._server = _Server(_Config(
            self._gate, lifespan="off", ws="none", proxy_headers=False, log_config=None, log_level=None,
            server_header=False, limit_concurrency=MAX_CONNECTIONS, timeout_graceful_shutdown=STOP_SEC,
        ))
        self._serving = asyncio.create_task(self._run(self._server, listening))
        self._say("on", f"http://{ip}:{port}")

    @staticmethod
    async def _run(server: _Server, listening: socket.socket) -> None:
        try:
            await server.serve(sockets=[listening])
        except asyncio.CancelledError:
            raise
        except (Exception, SystemExit) as exc:
            logger.error("The entrance for other computers stopped: %s", type(exc).__name__)
        finally:
            listening.close()

    async def _close(self) -> None:
        if self._server is None or self._serving is None:
            return
        self._server.should_exit = True
        done, _ = await asyncio.wait({self._serving}, timeout=STOP_SEC + 2)
        if not done:
            self._serving.cancel()
            await asyncio.gather(self._serving, return_exceptions=True)
        self._server = self._serving = None
