"""The entrance for the user's phone (F88): the workbench on this computer's Tailscale address, behind a gate of its own.

The gate decides alone. It does not trust the client's address, the secrets of local mode or `operator_auth.decide`, and the
operator token never gets here: a phone holds a credential of its own, which works from the Tailscale device it was given to
and for what `TABLE` allows. Everything else is refused, and so is a field or a value the table does not name: nothing is
dropped in silence. The application is told by `PHONE_KEY` in the scope that a phone asks.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl

from starlette.routing import Match

from ma_core.messages import tr, use_lang
from ma_core.operator_auth import PHONE_KEY, ASGIApp, LoginCodeStore, Receive, Scope, Send
from ma_core.tailnet_gate import _DROPPED, _SINGLE, RECHECK_SEC, TAILNET, Gate, _again, _answer, _No, _object, _read
from ma_core.tailnet_host import MAX_WHOIS, clean

if TYPE_CHECKING:
    from ma_core.tailnet import Tailscale

PHONE_PORTS = (47620, 47621, 47622, 47623)
COOKIE = "bswat_phone"
COOKIE_SEC = 90 * 24 * 3600
SIGN_IN = "/phone"
SIGN_IN_PAGE = Path(__file__).resolve().parent.parent / "ma_studio" / "static" / "phone.html"
KNOWN_SEC = 60.0  # how long Tailscale's answer to who somebody is counts
UNKNOWN_SEC = 5.0
SEEN_SEC = 60.0
WRONG_CODES, PAUSE_SEC = 5, 60.0
CODE_BYTES = 1024
JSON_BYTES = 256 * 1024
MOST_ADDRESSES = 256


# --- what a phone may do ------------------------------------------------------------------------------------------------

Check = Callable[[Any], bool]


def _text(value: Any) -> bool:
    return isinstance(value, str)


def _id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", value) is not None


def _ids(value: Any) -> bool:
    return isinstance(value, list) and len(value) <= 100 and all(map(_id, value))


def _flag(value: Any) -> bool:
    return isinstance(value, bool)


def _number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _digits(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\d{1,18}", value) is not None


def _more_words(value: Any) -> bool:
    """Of all changes to a task only this one: something added to what it says."""
    return isinstance(value, dict) and set(value) == {"objective_append"} and _text(value["objective_append"])


def _one(*allowed: Any) -> Check:
    return lambda value: any(type(value) is type(one) and value == one for one in allowed)


@dataclass(frozen=True)
class Rule:
    """`body` and `query`: the fields that may be there, and what each may hold. `needs`: those that must be. `file`: the
    body is a file, measured by the route while it arrives. `delivers`: only while this is how the project is delivered, as
    the operator has set it up on the computer (`app.state.delivery_plan`)."""

    body: dict[str, Check] = field(default_factory=dict)
    needs: tuple[str, ...] = ()
    query: dict[str, Check] = field(default_factory=dict)
    file: bool = False
    delivers: Callable[[dict[str, Any]], bool] | None = None


def _planned(kind: str) -> Callable[[dict[str, Any]], bool]:
    return lambda plan: plan.get("kind") == kind and bool(plan.get("available"))


def _own_branch(kind: str) -> Callable[[dict[str, Any]], bool]:
    """Nothing can be merged or proposed there, and the plan names a branch of its own for the result."""
    return lambda plan: plan.get("kind") == kind and not plan.get("available") and bool((plan.get("details") or {}).get("own_branch"))


_LOOK = Rule()
_ACT = Rule()
_PROJECT = {"project_id": _id}
_FILE = {**_PROJECT, "path": _text, "task_id": _id, "attempt_no": _digits, "side": _one("before", "after"),
         "ref": _one("integration", "main")}

# One line for each route, by its path in the application. A route that is not here is refused; the test that walks through
# all routes wants a new one either here or in its list of what a phone may not do.
TABLE: dict[tuple[str, str], Rule] = {
    # The page itself
    ("GET", "/"): _LOOK,
    ("GET", "/app"): _LOOK,
    ("GET", "/app/"): Rule(query={"project": _id}),  # the page puts it into its own address
    ("GET", "/app/assets/{filename}"): _LOOK,
    ("GET", "/brand/{filename}"): _LOOK,
    ("GET", "/fonts/{filename}"): _LOOK,
    # What it reads. The answers that hold more of the computer than a phone needs are cut in `phone_views.py`.
    ("GET", "/api/state"): _LOOK,
    ("GET", "/api/live/snapshot"): Rule(query=_PROJECT),
    ("GET", "/api/live/nodes"): _LOOK,
    ("GET", "/api/live/brains"): _LOOK,
    ("GET", "/api/live/inbox"): Rule(query=_PROJECT),
    ("GET", "/api/live/inbox-totals"): _LOOK,
    ("GET", "/api/live/events"): Rule(query=_PROJECT),
    ("GET", "/api/live/conversations"): Rule(query={**_PROJECT, "include_archived": _one("true", "false")}),
    ("GET", "/api/live/conversations/{conversation_id}"): _LOOK,
    ("GET", "/api/live/conversations/{conversation_id}/feed"): Rule(query={"after_seq": _digits, "limit": _digits}),
    ("GET", "/api/live/tasks/{task_id}"): _LOOK,
    ("GET", "/api/live/tasks/{task_id}/diff"): Rule(query={**_PROJECT, "attempt_no": _digits}),
    ("GET", "/api/live/tasks/{task_id}/undo"): _LOOK,
    ("GET", "/api/live/projects/{project_id}/integration/diff"): _LOOK,
    ("GET", "/api/live/projects/{project_id}/sync"): _LOOK,
    ("GET", "/api/live/projects/{project_id}/sources"): _LOOK,
    ("GET", "/api/live/projects/{project_id}/delivery"): Rule(query={"run_id": _id}),
    ("GET", "/api/live/projects/{project_id}/deliveries/{delivery_id}"): _LOOK,
    ("GET", "/api/live/projects/{project_id}/integration/land-main"): _LOOK,
    ("GET", "/api/live/projects/{project_id}/upstream/job"): _LOOK,
    ("GET", "/api/live/runs/{run_id}/pull-request"): _LOOK,
    ("GET", "/api/live/diagnostics/{diag_id}"): _LOOK,  # of these only a delivery to another computer, see `_serve`
    ("GET", "/api/live/files/info"): Rule(query=_FILE),
    ("GET", "/api/live/files/raw"): Rule(query={**_FILE, "download": _one("true", "false")}),
    ("GET", "/api/live/files/page"): Rule(query={**_FILE, "mode": _one("static", "offline")}),
    ("GET", "/api/live/files/office"): Rule(query=_FILE),
    ("GET", "/api/live/files/tree"): Rule(query={**_PROJECT, "folder": _text, "ref": _one("integration", "main")}),
    ("GET", "/api/live/files/outputs"): Rule(query={**_PROJECT, "run_id": _id}),
    ("GET", "/api/live/message-files/{file_id}"): Rule(query={"download": _one("true", "false")}),
    # Conversations
    ("POST", "/api/live/conversations"): Rule(needs=("project_id", "brain_id"), body={
        **_PROJECT, "brain_id": _id, "canvas_id": _id, "title": _text, "autonomy": _one("suggest", "semi")}),
    ("PATCH", "/api/live/conversations/{conversation_id}"): Rule(needs=("title",), body={"title": _text}),
    ("POST", "/api/live/conversations/{conversation_id}/archive"): _ACT,
    ("POST", "/api/live/conversations/{conversation_id}/unarchive"): _ACT,
    ("POST", "/api/live/conversations/{conversation_id}/messages"): Rule(needs=("text",), body={"text": _text, "file_ids": _ids}),
    ("POST", "/api/live/conversations/{conversation_id}/stop-turn"): _ACT,
    ("POST", "/api/live/conversations/{conversation_id}/start"): Rule(body={"goal": _text, "title": _text, "from_message_id": _id}),
    ("POST", "/api/live/brains/{brain_id}/messages"): Rule(needs=("project_id", "text"), body={
        **_PROJECT, "text": _text, "run_id": lambda value: value is None or _id(value)}),
    ("POST", "/api/live/inbox/brain-messages/{message_id}/read"): _ACT,
    ("POST", "/api/live/projects/{project_id}/message-files"): Rule(query={"name": _text}, file=True),
    ("DELETE", "/api/live/message-files/{file_id}"): _ACT,
    ("POST", "/api/live/projects/{project_id}/search"): Rule(needs=("text",), body={"text": _text}),
    # Batches
    ("POST", "/api/live/runs/{run_id}/approve-dag"): Rule(body={"task_ids": _ids}),
    ("POST", "/api/live/runs/{run_id}/reject-dag"): Rule(needs=("feedback",), body={"feedback": _text}),
    ("POST", "/api/live/runs/{run_id}/resume"): Rule(needs=("project_id",), body={**_PROJECT, "note": _text}),
    ("POST", "/api/live/runs/{run_id}/cancel"): Rule(needs=("project_id",), body={**_PROJECT, "reason": _text}),
    # Tasks
    ("POST", "/api/live/tasks/{task_id}/accept"): Rule(needs=("project_id",), body={
        **_PROJECT, "attempt_no": _number, "review_summary": _text}),
    ("POST", "/api/live/tasks/{task_id}/reject"): Rule(needs=("project_id",), body={
        **_PROJECT, "review_feedback": _text, "next_target_agent": _id, "fresh": _flag}),
    ("POST", "/api/live/tasks/{task_id}/retry"): Rule(needs=("project_id",), body={
        **_PROJECT, "next_target_agent": _id, "note": _text, "feedback": _text, "resume_from_attempt": _number, "fresh": _flag,
        "from_base": _flag, "spec_patch": _more_words}),
    ("POST", "/api/live/tasks/{task_id}/continue"): Rule(needs=("project_id", "message"), body={
        **_PROJECT, "message": _text, "next_target_agent": _id}),
    ("POST", "/api/live/tasks/{task_id}/permission"): Rule(needs=("decision",), body={**_PROJECT, "decision": _one("lower")}),
    ("POST", "/api/live/tasks/{task_id}/drop"): Rule(needs=("project_id",), body={**_PROJECT, "reason": _text}),
    ("POST", "/api/live/tasks/{task_id}/notes"): Rule(needs=("project_id", "note_id", "text"), body={
        **_PROJECT, "note_id": _text, "text": _text}),
    ("DELETE", "/api/live/tasks/{task_id}/notes/{note_id}"): Rule(query=_PROJECT),
    ("POST", "/api/live/tasks/{task_id}/undo"): Rule(body={"restore": _flag, "unchecked": _one(False)}),
    ("POST", "/api/live/tasks/{task_id}/undo/agent"): Rule(needs=("target_agent",), body={"target_agent": _id}),
    # Delivering, as it was set up on the computer
    ("POST", "/api/live/projects/{project_id}/deliveries"): Rule(needs=("idempotency_key",), body={"idempotency_key": _text}),
    ("POST", "/api/live/projects/{project_id}/deliveries/{delivery_id}/retry"): _ACT,
    ("POST", "/api/live/projects/{project_id}/deliveries/{delivery_id}/cancel"): _ACT,
    ("POST", "/api/live/projects/{project_id}/integration/land-main"): Rule(delivers=_planned("land")),
    ("POST", "/api/live/projects/{project_id}/integration/export"): Rule(
        delivers=lambda plan: _planned("write_back")(plan) or _own_branch("land")(plan)),
    ("POST", "/api/live/projects/{project_id}/integration/export-to-node"): Rule(delivers=_planned("node_export")),
    ("POST", "/api/live/projects/{project_id}/upstream/push"): Rule(delivers=_own_branch("pull_request")),
    ("POST", "/api/live/runs/{run_id}/pull-request"): Rule(delivers=_planned("pull_request")),
}


def find_rule(app: Any, method: str, path: str) -> tuple[Rule | None, str, dict[str, Any]]:
    """The rule for a request, with the path of its route and what that found in the address. The application's own routes
    decide which one it is, in their order: a pattern of ours could take a new route for an old one."""
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
    for route in app.routes:
        match, found = route.matches(scope)
        if match is Match.FULL:
            template = getattr(route, "path", "")
            return TABLE.get((method, template)), template, found.get("path_params", {})
    return None, "", {}


def allows(rule: Rule, query: list[tuple[str, str]], body: dict[str, Any]) -> bool:
    names = [name for name, _ in query]
    return (
        len(set(names)) == len(names) and all(name in rule.query and rule.query[name](value) for name, value in query)
        and all(name in rule.body and rule.body[name](value) for name, value in body.items())
        and all(name in body for name in rule.needs)
    )


def offered(app: Any, action: dict[str, Any]) -> bool:
    """Whether a phone may press this button of the inbox (`scheduling/inbox.py`); one that asks for a text first has it
    filled in by the page."""
    rule, _, _ = find_rule(app, action["method"], action["path"])
    asked = {action["input"]: ""} if action.get("input") else {}
    query = [(name, str(value)) for name, value in (action.get("query") or {}).items()]
    return rule is not None and allows(rule, query, {**(action.get("body") or {}), **asked})


# --- the gate -----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Device:
    """What Tailscale said about an address, or that it said nothing certain (`stable_id` is empty)."""

    stable_id: str
    name: str
    user_id: int
    tagged: bool
    until: float


class PhoneCodes:
    """The code a phone is added with: one at a time, for five minutes, used once. After a few wrong ones nobody may try
    for a while."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._store = LoginCodeStore(clock=clock)
        self._wrong: list[float] = []

    def mint(self) -> dict[str, Any]:
        self.forget()
        code_id, code, expires_at = self._store.mint()
        return {"code_id": code_id, "code": code, "expires_at": expires_at, "ttl_sec": self._store.ttl_sec}

    def forget(self) -> None:
        self._store = LoginCodeStore(clock=self._clock)

    def status(self, code_id: str) -> str:
        return self._store.status(code_id)

    def redeem(self, code: str) -> bool:
        now = self._clock()
        self._wrong = [at for at in self._wrong if now - at < PAUSE_SEC]
        if len(self._wrong) >= WRONG_CODES:
            raise _No(429, tr("phone.pause"))
        if self._store.redeem(code):
            return True
        self._wrong.append(now)
        return False


class PhoneGate(Gate):
    single = _SINGLE | {b"origin", b"cookie", b"content-type", b"content-length", b"sec-fetch-site", b"x-bswat-lang"}
    challenge = b'Bearer realm="ma-studio"'  # by which the page knows that its sign-in is over (`app/src/stream.ts`)

    def __init__(
        self, app: ASGIApp, sched: Any, tailscale: Tailscale, codes: PhoneCodes, *, on_change: Callable[[], None] = lambda: None,
        network: str = TAILNET, recheck_sec: float = RECHECK_SEC, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(app, network=network, recheck_sec=recheck_sec)
        self._sched = sched
        self._tailscale = tailscale
        self._codes = codes
        self._on_change = on_change
        self._clock = clock
        self._devices: dict[str, _Device] = {}
        self._asking: dict[str, asyncio.Future[_Device]] = {}
        self._places = asyncio.Semaphore(MAX_WHOIS)
        self._seen: dict[str, float] = {}

    def _plain(self, path: str) -> bool:
        return path in ("/", "/app/") or super()._plain(path)

    async def _serve(self, scope: Scope, receive: Receive, send: Send) -> None:
        lang = next((value.decode("latin-1") for name, value in scope.get("headers", []) if name.lower() == b"x-bswat-lang"), "")
        with use_lang(lang):
            await self._pass(scope, receive, send)

    async def _pass(self, scope: Scope, receive: Receive, send: Send) -> None:
        path, headers = self._checked(scope)
        method = scope["method"]
        opens = method == "GET" and path in ("/", "/app", "/app/", SIGN_IN)
        self._check_page(method, headers, opens)
        ip, port = scope["client"][:2]
        try:
            device = await self._device(ip, port)
        except _No as no:
            if not opens:
                raise
            return await _page(send, no.reason, no.status)
        if path == SIGN_IN or path.startswith(SIGN_IN + "/"):
            return await self._signing_in(method, path, headers, device, receive, send)

        secret = self._credential(headers, device)
        if not secret:
            if opens:
                return await _redirect(send, SIGN_IN)
            raise _SignedOut()
        self._note(device)

        rule, template, found = find_rule(self._app, method, path)
        if rule is None:
            raise _No(403, tr("phone.on_the_computer"))
        try:
            query = parse_qsl(scope.get("query_string", b"").decode("ascii"), keep_blank_values=True, strict_parsing=True) \
                if scope.get("query_string") else []
        except ValueError:
            raise _No(400, "Bad request") from None
        body: dict[str, Any] = {}
        has_body = headers.get(b"content-length", b"0") != b"0" or b"transfer-encoding" in headers
        if rule.file:
            if headers.get(b"content-type", b"") != b"application/octet-stream":
                raise _No(415, "Only a file goes here")
        elif has_body:
            if method not in ("POST", "PATCH") or headers.get(b"content-type", b"").split(b";")[0].strip().lower() != b"application/json":
                raise _No(415, "Only JSON goes here")
            body = _object(await _read(receive, JSON_BYTES))
        if not allows(rule, query, body):
            raise _No(403, tr("phone.on_the_computer"))
        await self._check_place(rule, template, found)

        handed = self._scope(scope, device.stable_id)
        if not rule.file and method in ("POST", "PATCH"):
            # What was checked, and not what was sent: a name that is there twice could be read in two ways.
            data = json.dumps(body).encode() if has_body else b""
            handed["headers"] = [(name, value) for name, value in handed["headers"]
                                 if name.lower() not in (b"content-length", b"transfer-encoding", b"content-type")]
            handed["headers"].append((b"content-length", str(len(data)).encode()))
            if data:
                handed["headers"].append((b"content-type", b"application/json"))
            receive = _again(data, receive)

        async def still() -> None:
            now = await self._device(ip, port)
            if now.stable_id != device.stable_id or not self._sched.is_phone(secret, now.stable_id):
                raise _SignedOut()

        await self._watched(handed, receive, _sealed(send), still)

    # --- who it is ----------------------------------------------------------------------------------------------------

    def _check_page(self, method: str, headers: dict[bytes, bytes], opens: bool) -> None:
        """Other pages on the phone, those of other ports of this computer among them, get nothing here. Browsers leave
        `Sec-Fetch-Site` out on plain http; what is there must be right all the same."""
        origin = headers.get(b"origin")
        if (origin is not None or method not in ("GET", "HEAD")) and origin != f"http://{self.authority}".encode("latin-1"):
            raise _No(403, "Refused: this request comes from another web page")
        if headers.get(b"sec-fetch-site", b"none") not in (b"same-origin", b"none") and not (
            opens and headers.get(b"sec-fetch-mode") == b"navigate" and headers.get(b"sec-fetch-dest") == b"document"
        ):
            raise _No(403, "Refused: this request comes from another web page")

    async def _device(self, ip: str, port: int) -> _Device:
        """The user's own device at this address. Anything less than certain is refused, and asked about again."""
        known = self._devices.get(ip)
        if known is None or known.until <= self._clock():
            if ip not in self._asking:
                asking = self._asking[ip] = asyncio.ensure_future(self._ask(ip, port))
                asking.add_done_callback(lambda _: self._asking.pop(ip, None))
            known = await asyncio.shield(self._asking[ip])
        own = self._tailscale.status().user_id
        if not known.stable_id or not own:
            raise _No(503, tr("phone.not_sure"), reason="not_sure")
        if known.tagged or known.user_id != own:
            raise _No(403, tr("phone.other_user"), reason="other_user")
        return known

    async def _ask(self, ip: str, port: int) -> _Device:
        async with self._places:
            caller = await asyncio.to_thread(self._tailscale.whois, ip, port)
        now = self._clock()
        found = _Device("", "", 0, True, now + UNKNOWN_SEC) if caller is None else _Device(
            caller.stable_id, clean(caller.name) or "?", caller.user_id, caller.tagged, now + KNOWN_SEC)
        if len(self._devices) >= MOST_ADDRESSES:
            self._devices.clear()
        self._devices[ip] = found
        return found

    def _credential(self, headers: dict[bytes, bytes], device: _Device) -> str:
        """Cookies do not know ports: another server on this computer may have set one of the same name."""
        for part in headers.get(b"cookie", b"").decode("latin-1").split(";")[:50]:
            name, _, value = part.strip().partition("=")
            if name == COOKIE and value and self._sched.is_phone(value, device.stable_id):
                return value
        return ""

    def _note(self, device: _Device) -> None:
        now = self._clock()
        if now - self._seen.get(device.stable_id, float("-inf")) >= SEEN_SEC:
            self._seen[device.stable_id] = now
            self._sched.saw_phone(device.stable_id, device.name)

    # --- being added --------------------------------------------------------------------------------------------------

    async def _signing_in(
        self, method: str, path: str, headers: dict[bytes, bytes], device: _Device, receive: Receive, send: Send,
    ) -> None:
        if (method, path) == ("GET", SIGN_IN):
            return await _page(send)
        if (method, path) == ("GET", f"{SIGN_IN}/here"):  # a link from another app comes without the Strict cookie
            return await _answer(send, 200, {"added": bool(self._credential(headers, device))})
        if (method, path) != ("POST", SIGN_IN) or headers.get(b"content-type") != b"application/json":
            raise _No(403, tr("phone.on_the_computer"))
        code = _object(await _read(receive, CODE_BYTES)).get("code")
        if not self._codes.redeem(code if isinstance(code, str) else ""):
            raise _No(401, tr("phone.wrong_code"))
        secret = self._sched.add_phone(device.stable_id, device.name)
        self._on_change()
        await _answer(send, 200, {"added": True}, cookie=f"{COOKIE}={secret}; Path=/; Max-Age={COOKIE_SEC}; HttpOnly; SameSite=Strict")

    # --- what only the state of a project tells -----------------------------------------------------------------------

    async def _check_place(self, rule: Rule, template: str, found: dict[str, Any]) -> None:
        if template == "/api/live/diagnostics/{diag_id}":
            asked = self._sched.get_diagnostic(found["diag_id"])
            if not asked or asked.get("kind") != "export_to_node":
                raise _No(403, tr("phone.on_the_computer"))
        if rule.delivers is None:
            return
        project_id, run_id = found.get("project_id"), found.get("run_id")
        if run_id is not None:
            run = self._sched.get_run(run_id)
            project_id = run and run["project_id"]
        plan = await asyncio.to_thread(self._plan, project_id, run_id) if project_id else {}
        if not rule.delivers(plan):
            raise _No(409, tr("phone.not_the_delivery"))

    def _plan(self, project_id: str, run_id: str | None) -> dict[str, Any]:
        from fastapi import HTTPException

        try:
            plan = self._app.state.delivery_plan(project_id, None)  # type: ignore[attr-defined]
            if run_id is None or plan.get("run_id") == run_id:
                return plan
            # Another batch than the one that is delivered next: only a pull request that was asked for before.
            return self._app.state.delivery_plan(project_id, run_id) if self._sched.get_pull_request(run_id) else {}  # type: ignore[attr-defined]
        except HTTPException:
            return {}

    @staticmethod
    def _scope(scope: Scope, phone: str) -> Scope:
        dropped = _DROPPED | {b"x-ma-timestamp", b"x-ma-signature"}
        headers = [(name, value) for name, value in scope["headers"]
                   if name.lower() not in dropped and not name.lower().startswith(b"x-forwarded-")]
        return {**scope, "headers": headers, PHONE_KEY: phone}


class _SignedOut(_No):
    def __init__(self) -> None:
        super().__init__(401, tr("phone.removed"), challenge=True)


# --- answers ------------------------------------------------------------------------------------------------------------


def _sealed(send: Send) -> Send:
    """The application's answer: no cookie of its, and nothing another page of the phone could load."""

    async def sending(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            kept = [(name, value) for name, value in message.get("headers", []) if name.lower() != b"set-cookie"]
            there = {name.lower() for name, _ in kept}
            message = {**message, "headers": kept + [
                (name, value) for name, value in (
                    (b"x-content-type-options", b"nosniff"), (b"cross-origin-resource-policy", b"same-origin"),
                    (b"referrer-policy", b"no-referrer"),
                ) if name not in there]}
        await send(message)

    return sending


async def _redirect(send: Send, to: str) -> None:
    await send({"type": "http.response.start", "status": 303, "headers": [
        (b"location", to.encode()), (b"cache-control", b"no-store"), (b"content-length", b"0")]})
    await send({"type": "http.response.body", "body": b""})


async def _page(send: Send, reason: str = "", status: int = 200) -> None:
    """`static/phone.html`: how a phone is added; with `reason`, why this one cannot be."""
    page = SIGN_IN_PAGE.read_bytes().replace(b"__REASON__", reason.encode())
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"text/html; charset=utf-8"), (b"content-length", str(len(page)).encode()),
        (b"cache-control", b"no-store"), (b"referrer-policy", b"no-referrer"), (b"x-content-type-options", b"nosniff"),
        (b"content-security-policy", b"default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                     b"connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
    ]})
    await send({"type": "http.response.body", "body": page})
