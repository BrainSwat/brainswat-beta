"""Operator authentication for the Studio UI and its live API in `ma serve`.

The Broker's control-plane routes carry their own auth (worker Bearer+HMAC, dashboard token,
mode-dependent Brain RPC auth, git Basic/Bearer). Studio routes (`/api/state`, `/api/live/*`, probes, prompt sync) have
none of their own, yet they can dispatch tasks with arbitrary verification commands, run env commands, write
prompt files and mint pairing tokens. The ASGI middleware gates them through ``decide()``.

* local-only (``ma serve --network-mode local``): loopback clients only. There is no sign-in then, and every web page
  the user has open runs in a browser on this computer, so what the browser says about a request keeps other pages
  out (``from_another_site``).
* otherwise: the operator token is required from every client, loopback included. Behind a reverse proxy
  every request arrives from 127.0.0.1, so loopback proves nothing there.

Browsers authenticate once, on the sign-in page (``POST /login``) or via ``/?token=<operator token>``. Both set an
HttpOnly, SameSite=Strict cookie; the link also redirects to strip the token from the URL. Cookie-authenticated state changes must also pass a
same-origin check.
"""

from __future__ import annotations

import hmac
import html
import ipaddress
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from ma_core.secret_files import open_secret_file, protect_secret_acl
from ma_core.security import SecretResolutionError, resolve_secret_ref

if TYPE_CHECKING:
    from ma_core.config import BrokerConfig

COOKIE_NAME = "ma_operator"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
# Routes the Broker app authenticates itself; the gate must not interfere with them.
SELF_AUTHENTICATED_PREFIXES = ("/api/v1/worker/", "/api/v1/brain/", "/api/v1/dashboard/", "/git/")
# Set in the ASGI scope, where no client can put it, for a request that the gate for phones let through
# (`ma_core/phone_gate.py`): the ID of the phone's Tailscale device.
PHONE_KEY = "bswat.phone"
LOGIN_PATH = "/login"
LOGIN_PAGE = Path(__file__).resolve().parent.parent / "ma_studio" / "static" / "login.html"
PUBLIC_PATHS = frozenset({"/api/health"})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
UNAUTHENTICATED_MESSAGE = (
    "Operator token required: open the link `bswat login` prints on the server's computer, or send 'Authorization: Bearer <token>'"
)

_SECRET_REFS = (
    ("worker_token_ref", "worker_token"),
    ("hmac_secret_ref", "hmac_secret"),
    ("dashboard_token_ref", "dashboard_token"),
)


# ---------------------------------------------------------------- secrets


def requires_operator_token(cfg: "BrokerConfig") -> bool:
    return cfg.network_mode != "local"


def ensure_operator_secrets(cfg: "BrokerConfig") -> None:
    """Outside local mode, replace any unresolvable secret ref with a generated, persisted one.

    Without this, the Broker falls back to fixed ``dev-*`` defaults that anyone can guess. Generated
    secrets live in ``<data_dir>/secrets/`` (0600) so tokens and paired workers survive restarts.
    """
    secrets_dir = cfg.data_dir / "secrets"
    if os.name == "nt" and secrets_dir.is_dir():
        protect_secret_acl(secrets_dir, directory=True)
        for _, filename in _SECRET_REFS:
            path = secrets_dir / filename
            if path.is_file():
                protect_secret_acl(path)
    if not requires_operator_token(cfg):
        return

    for attr, filename in _SECRET_REFS:
        try:
            resolve_secret_ref(getattr(cfg, attr))
            continue
        except SecretResolutionError:
            pass
        path = secrets_dir / filename
        if not path.is_file():
            secrets_dir.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                protect_secret_acl(secrets_dir, directory=True)
            else:
                os.chmod(secrets_dir, 0o700)
            with open_secret_file(path, flags=os.O_EXCL) as fh:
                fh.write(secrets.token_urlsafe(32))
        setattr(cfg, attr, f"file:{path}")


def is_loopback_bind(host: str) -> bool:
    """True if binding `host` exposes the server to this machine only ("" and 0.0.0.0 mean all interfaces)."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _mcp_command() -> str:
    """The installed `bswat-mcp` next to this interpreter (works without an activated venv); a source checkout's fallback."""
    import sys

    script = Path(sys.executable).with_name("bswat-mcp.exe" if os.name == "nt" else "bswat-mcp")
    return str(script) if script.is_file() else f"{sys.executable} -m ma_brain.mcp_server"


def printable_operator_ref(cfg: "BrokerConfig") -> str | None:
    """A literal: reference contains the credential itself."""
    ref = cfg.dashboard_token_ref.strip()
    return ref if ref.startswith(("env:", "file:")) else None


def mcp_brain_hint(cfg: "BrokerConfig", broker_url: str) -> str:
    """How to start the planner's MCP server against this Broker (prints the token *reference*, never the token)."""
    cmd = f"{_mcp_command()} --broker-url {broker_url.rstrip('/')}"
    if requires_operator_token(cfg):
        cmd += f" --broker-token-ref {printable_operator_ref(cfg) or '<secret-ref>'}"
    return f"Planner MCP server: {cmd}"


def operator_login_url(base_url: str, token: str) -> str:
    return f"{base_url.rstrip('/')}/?{urlencode({'token': token})}"


class LoginCodeStore:
    """Process-local codes. Keep only IDs for recently consumed or expired codes."""

    def __init__(self, ttl_sec: int = 300, clock: Callable[[], float] = time.time) -> None:
        self.ttl_sec = ttl_sec
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[str, float]] = {}
        self._history: dict[str, str] = {}

    def _finish(self, code_id: str, status: str) -> None:
        del self._pending[code_id]
        self._history[code_id] = status
        if len(self._history) > 20:
            del self._history[next(iter(self._history))]

    def _prune(self, now: float) -> None:
        for code_id, (_, expiry) in list(self._pending.items()):
            if now >= expiry:
                self._finish(code_id, "expired")

    def mint(self) -> tuple[str, str, float]:
        with self._lock:
            now = self._clock()
            self._prune(now)
            if len(self._pending) >= 20:
                self._finish(next(iter(self._pending)), "expired")
            code_id, code = secrets.token_urlsafe(16), secrets.token_urlsafe(24)
            expires_at = now + self.ttl_sec
            self._pending[code_id] = (code, expires_at)
            return code_id, code, expires_at

    def redeem(self, code: str) -> bool:
        if not code.isascii():
            return False
        with self._lock:
            self._prune(self._clock())
            for code_id, (expected, _) in self._pending.items():
                if hmac.compare_digest(code, expected):
                    self._finish(code_id, "used")
                    return True
            return False

    def status(self, code_id: str) -> str:
        with self._lock:
            self._prune(self._clock())
            if code_id in self._pending:
                return "pending"
            return self._history.get(code_id, "unknown")


# ---------------------------------------------------------------- decision


@dataclass(frozen=True)
class AuthDecision:
    """``status`` 0 = let the request through; 200/204/303 = signed in; otherwise deny, with the sign-in page
    for a browser opening an address and JSON for everything else."""

    status: int = 0
    message: str = ""
    location: str = ""
    set_cookie: str = ""
    page_reason: str = "token"  # what the sign-in page says to a browser: token, bad_token, bad_code or local

    @property
    def allowed(self) -> bool:
        return self.status == 0


ALLOW = AuthDecision()


def from_phone(request: Any) -> bool:
    return PHONE_KEY in request.scope


def _cookie(headers: dict[str, str], name: str) -> str:
    for part in headers.get("cookie", "").split(";"):
        key, _, val = part.strip().partition("=")
        if key == name:
            return val
    return ""


def _session_cookie(token: str, headers: dict[str, str], scheme: str) -> str:
    secure = "; Secure" if (headers.get("x-forwarded-proto") or scheme) == "https" else ""
    return f"{COOKIE_NAME}={token}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict{secure}"


def same_origin(headers: dict[str, str], scheme: str) -> bool:
    origin = headers.get("origin")
    if not origin:  # non-browser clients (and same-origin GETs) don't send one
        return True
    scheme = headers.get("x-forwarded-proto") or scheme
    host = headers.get("x-forwarded-host") or headers.get("host", "")
    return origin == f"{scheme}://{host}"


def same_computer(client_host: str, headers: dict[str, str]) -> bool:
    """Whether the browser runs on this computer, as far as that can be told. A window on its screen is for nobody else.

    Behind a reverse proxy every request comes from loopback; the proxy names whom it asks for, or the page's address
    is not a loopback one. An SSH tunnel looks like this computer.
    """
    if client_host not in LOOPBACK_HOSTS or {"forwarded", "x-forwarded-for", "x-forwarded-host"}.intersection(headers):
        return False
    pages = [f"//{headers.get('host', '')}", *(headers[name] for name in ("origin", "referer") if headers.get(name))]
    try:
        return all(urlsplit(page).hostname in LOOPBACK_HOSTS for page in pages)
    except ValueError:
        return False


def from_local_studio_page(cfg: "BrokerConfig", headers: dict[str, str], scheme: str) -> bool:
    """True for a click in a Studio page of a local-mode server, which issues no token (B143).

    The browser states the page's origin on every change. The loopback host name keeps out another site, including
    one whose name was pointed at this machine. A program on this computer can still forge the header.
    """
    if requires_operator_token(cfg) or not headers.get("origin"):
        return False
    try:
        host = urlsplit(f"//{headers.get('host', '')}").hostname
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1") and same_origin(headers, scheme)


def from_another_site(method: str, path: str, headers: dict[str, str], scheme: str = "http") -> bool:
    """Whether a browser sent this for a web page that is not ours. Programs, which state none of it, are not judged.

    * A name with a dot is a DNS name, and whoever owns one can point it at this computer to pass as our own page. We are
      reached by address or by a name of this computer.
    * A browser names the page's origin with every change, and with ``Sec-Fetch-Site`` whether a request is its own site's.
      Another port of this computer is another page too: a project's own server may run there.
    * A link from elsewhere may open Studio, as a page of its own, but nothing under ``/api/``: reading has effects as
      well (a path on a network share is looked up with the user's Windows credentials).
    """
    try:
        host = urlsplit(f"//{headers.get('host', '')}").hostname or ""
    except ValueError:
        return True
    if "." in host and not host.endswith(".localhost"):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return True
    if not same_origin(headers, scheme):
        return True
    if headers.get("sec-fetch-site") in ("cross-site", "same-site"):
        opens_a_page = headers.get("sec-fetch-mode") == "navigate" and headers.get("sec-fetch-dest") == "document"
        return not (opens_a_page and method.upper() in ("GET", "HEAD") and not path.startswith("/api/"))
    return False


def decide(
    *,
    local_only: bool,
    token: str,
    method: str,
    path: str,
    query_string: str,
    client_host: str,
    headers: dict[str, str],
    scheme: str = "http",
    redeem_login_code: Callable[[str], bool] | None = None,
) -> AuthDecision:
    """Authorize one request. ``headers`` must have lower-cased names."""
    if local_only and from_another_site(method, path, headers, scheme):
        return AuthDecision(403, "Refused: this request comes from another web page, not from BrainSwat's own")
    if path in PUBLIC_PATHS or path.startswith(SELF_AUTHENTICATED_PREFIXES):
        return ALLOW

    if local_only:
        if client_host in LOOPBACK_HOSTS:
            return ALLOW
        return AuthDecision(403, "Studio and live API are restricted to localhost on this server", page_reason="local")

    def token_ok(supplied: str) -> bool:
        return bool(supplied) and bool(token) and hmac.compare_digest(supplied.encode(), token.encode())

    method = method.upper()
    query = parse_qs(query_string, keep_blank_values=True)
    mobile = method in ("GET", "HEAD") and "login_code" in query
    if not mobile and "token" in query:
        query = parse_qs(query_string)  # Preserve the original token login's handling of blank values.
    if mobile or ("token" in query and method in SAFE_METHODS):
        if mobile:
            if not redeem_login_code or not redeem_login_code(query["login_code"][0]):
                return AuthDecision(401, "Login code expired or already used; generate a new QR code in Studio", page_reason="bad_code")
            # ASGI paths are decoded. Keep the HTML navigation on this origin.
            path = "/" + quote(path.lstrip("/"))
        elif not token_ok(query["token"][0]):
            return AuthDecision(401, "Invalid operator token", page_reason="bad_token")
        rest = {k: v for k, v in query.items() if k not in ("token", "login_code")}
        return AuthDecision(
            200 if mobile else 303,
            location=path + (f"?{urlencode(rest, doseq=True)}" if rest else ""),
            set_cookie=_session_cookie(token, headers, scheme),
        )

    bearer = headers.get("authorization", "")
    if bearer.lower().startswith("bearer ") and token_ok(bearer[7:].strip()):
        return ALLOW

    if token_ok(_cookie(headers, COOKIE_NAME)):
        if method not in SAFE_METHODS and not same_origin(headers, scheme):
            return AuthDecision(403, "Cross-origin request rejected")
        return ALLOW

    return AuthDecision(401, UNAUTHENTICATED_MESSAGE)


def deny_body(decision: AuthDecision) -> bytes:
    return json.dumps({"ok": False, "error": decision.message, "detail": decision.message}).encode("utf-8")


# ---------------------------------------------------------------- ASGI adapter (ma serve)

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class OperatorAuthMiddleware:
    """Pure-ASGI so SSE / streaming responses pass through untouched."""

    def __init__(
        self, app: ASGIApp, *, local_only: bool, operator_token: str,
        is_brain_token: Callable[[str], bool] | None = None,
        redeem_login_code: Callable[[str], bool] | None = None,
    ) -> None:
        self.app = app
        self.local_only = local_only
        self.token = operator_token
        self.is_brain_token = is_brain_token
        self.redeem_login_code = redeem_login_code

    async def _sign_in(self, receive: Receive, headers: dict[str, str], scheme: str) -> AuthDecision:
        """``POST /login`` with ``{"token": ...}``: the sign-in page and Studio's own dialog."""
        body, more = b"", True
        while more and len(body) <= 4096:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            body, more = body + message.get("body", b""), message.get("more_body", False)
        if not same_origin(headers, scheme):
            return AuthDecision(403, "Cross-origin request rejected")
        try:
            supplied = json.loads(body)["token"] if not more else None
        except (ValueError, KeyError, TypeError):
            supplied = None
        if not (isinstance(supplied, str) and supplied and self.token
                and hmac.compare_digest(supplied.encode("utf-8", "replace"), self.token.encode())):
            return AuthDecision(401, "Invalid operator token")
        return AuthDecision(204, set_cookie=_session_cookie(self.token, headers, scheme))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        if PHONE_KEY in scope:  # its gate has decided, by rules of its own
            return await self.app(scope, receive, send)
        is_ws = scope["type"] == "websocket"
        path = scope.get("path", "")
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        query = scope.get("query_string", b"").decode("latin-1")
        if query and {"token", "login_code"}.intersection(parse_qs(query, keep_blank_values=True)):
            # Uvicorn builds its access line from the original scope when the response starts.
            # Preserve the full request for downstream routes, including self-authenticated ones.
            original = scope
            scope = scope.copy()
            original["query_string"] = b""
        decision = decide(
            local_only=self.local_only,
            token=self.token,
            method="GET" if is_ws else scope.get("method", "GET"),
            path=path,
            query_string="" if is_ws else query,
            redeem_login_code=self.redeem_login_code,
            client_host=(scope.get("client") or ("", 0))[0],
            headers=headers,
            scheme=scope.get("scheme", "http"),
        )
        if (
            decision.allowed and self.local_only and self.is_brain_token
            and path not in PUBLIC_PATHS and not path.startswith(SELF_AUTHENTICATED_PREFIXES)
        ):
            # An explicitly authenticated Brain keeps its restricted identity on loopback.
            scheme, _, credential = headers.get("authorization", "").partition(" ")
            if scheme.lower() == "bearer" and (token := credential.strip()) and self.is_brain_token(token):
                decision = AuthDecision(401, UNAUTHENTICATED_MESSAGE)
        browser = not is_ws and scope.get("method") in ("GET", "HEAD") and "text/html" in headers.get("accept", "")
        if path == LOGIN_PATH and not is_ws and not self.local_only:
            if scope.get("method") == "POST":
                decision = await self._sign_in(receive, headers, scope.get("scheme", "http"))
            elif decision.allowed:
                decision = AuthDecision(303, location="/") if browser else AuthDecision(204)
        if decision.allowed:
            return await self.app(scope, receive, send)
        if is_ws:  # closing before accept makes the server answer the handshake with 403
            return await send({"type": "websocket.close", "code": 1008, "reason": decision.message[:120]})
        if decision.status == 200:
            # A camera navigation needs a same-site document before the Strict cookie can be sent.
            body = (
                '<!doctype html><title>Studio</title>'
                f'<script>location.replace({json.dumps(decision.location)})</script>'
                f'<noscript><meta http-equiv="refresh" content="0;url={html.escape(decision.location)}"></noscript>'
            ).encode()
            headers = [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"set-cookie", decision.set_cookie.encode("latin-1")),
                (b"cache-control", b"no-store"),
                (b"referrer-policy", b"no-referrer"),
            ]
        elif decision.status in (204, 303):
            headers = [(b"cache-control", b"no-store")]
            if decision.location:
                headers.append((b"location", decision.location.encode("latin-1")))
            if decision.set_cookie:
                headers.append((b"set-cookie", decision.set_cookie.encode("latin-1")))
            body = b""
        else:
            if browser:
                body = LOGIN_PAGE.read_text(encoding="utf-8").replace("__REASON__", decision.page_reason).encode()
                headers = [(b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store"),
                           (b"referrer-policy", b"no-referrer"), (b"x-frame-options", b"DENY")]
            else:
                body = deny_body(decision)
                headers = [(b"content-type", b"application/json")]
            if decision.status == 401:
                headers.append((b"www-authenticate", b'Bearer realm="ma-studio"'))
        if decision.status != 204:
            headers.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": decision.status, "headers": headers})
        await send({"type": "http.response.body", "body": body})


def install_operator_auth(
    app: Any, cfg: "BrokerConfig", *, is_brain_token: Callable[[str], bool] | None = None,
) -> str:
    """Wrap `app` with OperatorAuthMiddleware; returns the operator token (the dashboard token)."""
    token = resolve_secret_ref(cfg.dashboard_token_ref, default="dev-dashboard-token")
    app.state.login_codes = LoginCodeStore()
    app.add_middleware(
        OperatorAuthMiddleware, local_only=not requires_operator_token(cfg),
        operator_token=token, is_brain_token=is_brain_token,
        redeem_login_code=lambda code: app.state.login_codes.redeem(code),
    )
    app.state.operator_token = token
    return token
