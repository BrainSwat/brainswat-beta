"""The workbench on a phone over Tailscale (F88): who passes the gate, what a phone may do, and what it is told."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers import sample_project_cfg, sample_task
from test_tailnet_host import FakeParts, FakeTailscale, _app, free_ports, until

from ma_core import tailnet_settings
from ma_core.config import BrokerConfig
from ma_core.operator_auth import PHONE_KEY, from_local_studio_page, same_computer
from ma_core.phone_gate import COOKIE, KNOWN_SEC, PAUSE_SEC, TABLE, UNKNOWN_SEC, PhoneCodes, PhoneGate, find_rule
from ma_core.serve import create_unified_app
from ma_core.tailnet_gate import Entrance

HERE = "100.64.0.1:47620"
ORIGIN = {"Origin": f"http://{HERE}"}
PHONE, OTHER = "100.64.0.7", "100.64.0.8"


@pytest.fixture
def app(tmp_path):
    yield from _app(tmp_path)


@pytest.fixture(scope="module")
def refusing_app(tmp_path_factory):
    """For what changes nothing."""
    yield from _app(tmp_path_factory.mktemp("refusing"))


def device(stable_id="dev-phone", **kw):
    return SimpleNamespace(**{"stable_id": stable_id, "name": "Phone", "user_id": 7, "account": "name@example.com", "tagged": False, **kw})


class Side:
    """The gate with the real application behind it, as the devices of the tailnet reach it."""

    def __init__(self, app, **kw) -> None:
        self.app, self.sched = app, app.state.scheduler
        self.tailscale = FakeTailscale()
        self.devices = {PHONE: device(), OTHER: device("dev-tablet", name="Tablet")}
        self.asked = []
        self.tailscale.whois = lambda ip, port: (self.asked.append(ip), self.devices.get(ip))[1]
        self.now = 1000.0
        self.codes = PhoneCodes(clock=lambda: self.now)
        self.gate = PhoneGate(app, self.sched, self.tailscale, self.codes, clock=lambda: self.now, **kw)
        self.gate.authority = HERE
        self.cookie = ""

    async def send(self, method, path, *, ip=PHONE, cookie=None, headers=None, base=HERE, **kw):
        cookie = self.cookie if cookie is None else cookie
        given = {**(ORIGIN if method != "GET" else {}), **({"Cookie": f"{COOKIE}={cookie}"} if cookie else {}), **(headers or {})}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(self.gate, client=(ip, 5555)), base_url=f"http://{base}") as client:
            return await client.request(method, path, headers={k: v for k, v in given.items() if v is not None}, **kw)

    def __call__(self, method, path, **kw):
        return asyncio.run(self.send(method, path, **kw))

    def add(self, **kw):
        answer = self("POST", "/phone", json={"code": self.codes.mint()["code"]}, **kw)
        assert answer.status_code == 200, answer.text
        return answer.cookies[COOKIE]


@pytest.fixture
def side(app):
    side = Side(app)
    side.cookie = side.add()
    return side


@pytest.fixture
def refusing(refusing_app):
    side = Side(refusing_app)
    side.cookie = side.add()
    return side


# --- the table ----------------------------------------------------------------------------------------------------------

# What a phone may not do, route by route. A new route goes here or into `TABLE` of `ma_core/phone_gate.py`.
NOT_FOR_A_PHONE = """
GET /api/health                                          the gate has no use for it
GET /index.html  /styles.css  /js/{filename}             the classic view
GET /openapi.json  /docs  /docs/oauth2-redirect  /redoc
GET /api/live/status  /api/live/about  /api/live/brain-status  /api/live/diagnostics
GET /api/live/app  /api/live/app/notifications           the desktop application's
POST /api/live/app/winding-down  /api/live/app/notifications  /api/live/app/news
POST /api/live/mobile-login
GET /api/live/mobile-login/{code_id}
PUT /api/state                                           the canvas and everything behind it
DELETE /api/canvases/{canvas_id}
POST /api/projects/{project_id}/governing-canvas
GET /api/network/health  /api/policy/compile  /api/prompts/preview
POST /api/policy/publish  /api/prompts/preview  /api/prompts/cleanup  /api/prompts/cleanup/settle  /api/probe-all
POST /api/directories/{dir_id}/open-explorer  /api/envs/{env_id}/probe  /api/envs/{env_id}/open-terminal
POST /api/reset-empty  /api/agents/{agent_id}/probe
GET /api/live/env/authorized
POST /api/live/env/probe  /api/live/env/exec
POST /api/live/brains  /api/live/brains/{brain_id}/wake  /api/live/brains/{brain_id}/revoke  /api/live/brains/{brain_id}/activate
PUT /api/live/brains/{brain_id}/managed
PATCH /api/live/brains/{brain_id}
GET /api/live/brains/{brain_id}/messages  /api/live/runs/{run_id}/reports
POST /api/live/runs  /api/live/runs/{run_id}/tasks  /api/live/runs/{run_id}/owner
POST /api/live/runs/{run_id}/finish                      it counts a batch as done without its closing check
POST /api/live/runs/{run_id}/archive
PUT /api/live/runs/{run_id}/autonomy
GET /api/live/projects/defaults  /api/live/folders       folders of the computer
POST /api/live/projects  /api/live/projects/{project_id}/import  /api/live/projects/{project_id}/archive
GET /api/live/projects/{project_id}/deletion
POST /api/live/projects/{project_id}/delete
POST /api/live/projects/{project_id}/integration/sync-from-node  /api/live/projects/{project_id}/integration/fast-forward
POST /api/live/projects/{project_id}/integration/sync  /api/live/projects/{project_id}/sync
POST /api/live/projects/{project_id}/sync/conflict-task  /api/live/projects/{project_id}/upstream/sync
GET /api/live/projects/{project_id}/integration/lag  /api/live/projects/{project_id}/merge-checks
GET /api/live/projects/{project_id}/sync/{sync_id}  /api/live/projects/{project_id}/sync-agents
GET /api/live/projects/{project_id}/github-pr  /api/live/projects/{project_id}/upstream
PUT /api/live/projects/{project_id}/github-pr  /api/live/projects/{project_id}/sources/{source_id}/github-pr
PUT /api/live/projects/{project_id}/post-merge-verification  /api/live/projects/{project_id}/default-verification
PUT /api/live/projects/{project_id}/land-verification  /api/live/projects/{project_id}/closing-check-node
PUT /api/live/projects/{project_id}/prepare-commands  /api/live/projects/{project_id}/scope-overlap-policy
PUT /api/live/projects/{project_id}/run-duration-limit  /api/live/projects/{project_id}/default-task-timeout
PUT /api/live/projects/{project_id}/protected-paths  /api/live/projects/{project_id}/quota-policy
PUT /api/live/projects/{project_id}/cross-review  /api/live/projects/{project_id}/planner
GET /api/live/projects/{project_id}/folder
POST /api/live/projects/{project_id}/folder/open  /api/live/projects/{project_id}/folder/edit
POST /api/live/folder-dialog  /api/live/folders/arrived  /api/live/sessions/terminal
POST /api/live/projects/{project_id}/conversations/archive-done
POST /api/live/conversations/{conversation_id}/dispatch  an agent at work that no planner has a say in
POST /api/live/tasks/{task_id}/archive  /api/live/tasks/{task_id}/exploration-branch/delete
GET /api/live/agents/{agent_id}/permission
PUT /api/live/agents/{agent_id}/permission
POST /api/live/agents/{agent_id}/refresh-account  /api/live/agents/{agent_id}/refresh-models  /api/live/accounts/refresh-all
POST /api/live/nodes/{node_id}/cli/{cli}/install  /api/live/nodes/{node_id}/cli/{cli}/update  /api/live/nodes/{node_id}/upgrade
POST /api/live/nodes/pairing-tokens  /api/live/nodes/{node_id}/executors
POST /api/live/nodes/{node_id}/executors/{agent_id}/resume
DELETE /api/live/nodes/{node_id}/executors/{agent_id}
POST /api/live/nodes/{node_id}/retire  /api/live/nodes/{node_id}/revoke-credentials
POST /api/live/nodes/{node_id}/diagnostics  /api/live/nodes/{node_id}/import-preview
GET /api/live/nodes/{node_id}/diagnostics
GET /api/live/git-credentials
PUT /api/live/git-credentials
DELETE /api/live/git-credentials/{host}
POST /api/live/source-imports  /api/live/source-imports/check
GET /api/live/source-imports/{job_id}
GET /api/live/projects/{project_id}/timer-rules
POST /api/live/projects/{project_id}/timer-rules  /api/live/timer-rules/{rule_id}/enable  /api/live/timer-rules/{rule_id}/disable
POST /api/live/timer-rules/{rule_id}/run-now  /api/live/timer-rules/{rule_id}/fires/{fire_id}/dismiss
PATCH /api/live/timer-rules/{rule_id}
DELETE /api/live/timer-rules/{rule_id}
GET /api/live/projects/{project_id}/memory               what was noted for the planners
POST /api/live/projects/{project_id}/memory  /api/live/memory/{note_id}/promote  /api/live/memory/{note_id}/demote
POST /api/live/memory/{note_id}/keep  /api/live/memory/{note_id}/restore
PATCH /api/live/memory/{note_id}
DELETE /api/live/memory/{note_id}
GET /api/live/projects/{project_id}/skills  /api/live/projects/{project_id}/skills/files/{digest}
POST /api/live/projects/{project_id}/skills  /api/live/projects/{project_id}/skills/look
POST /api/live/projects/{project_id}/skills/{skill_id}/check  /api/live/projects/{project_id}/skills/{skill_id}/replace
PUT /api/live/projects/{project_id}/skills/{skill_id}/agents/{agent_id}
DELETE /api/live/projects/{project_id}/skills/{skill_id}
GET /api/live/projects/{project_id}/team
POST /api/live/projects/{project_id}/team  /api/live/projects/{project_id}/team/copy
GET /api/live/sign-in
POST /api/live/sign-in/{cli}  /api/live/sign-in/{cli}/page  /api/live/sign-in/{cli}/cancel
GET /api/live/integrations  /api/live/github/status  /api/live/github/repositories
POST /api/live/integrations/{integration_id}/enabled  /api/live/integrations/libreoffice/{action}
POST /api/live/integrations/phone_notify/{action}
POST /api/live/github/login  /api/live/github/login/cancel  /api/live/github/disconnect
GET /api/live/tailnet  /api/live/tailnet/phones/code/{code_id}
DELETE /api/live/tailnet/phones/{phone_id}
"""
NOT_FOR_A_PHONE_UNDER = ("/api/v1/worker/", "/api/v1/brain/", "/api/v1/dashboard/", "/git/", "/api/live/tailnet/")


def _refused_routes():
    for line in NOT_FOR_A_PHONE.strip().splitlines():
        method, _, rest = line.partition(" ")
        for path in re.findall(r"/\S*", rest):
            yield method, path


def test_every_route_is_either_allowed_or_refused_by_name(refusing_app) -> None:
    routes = {(method, route.path) for route in refusing_app.routes for method in route.methods or () if method not in ("HEAD", "OPTIONS")}
    refused = set(_refused_routes())
    assert not [route for route in TABLE if route not in routes], "in the table, but not in the application"
    assert not refused & set(TABLE)
    assert not refused - routes, "refused by name, but not in the application"
    unknown = {(m, p) for m, p in routes - set(TABLE) - refused if not p.startswith(NOT_FOR_A_PHONE_UNDER)}
    assert not unknown, "a new route: decide whether a phone may use it"
    assert not [p for _, p in TABLE if p.startswith(NOT_FOR_A_PHONE_UNDER)]


def test_what_is_not_in_the_table_is_refused_in_plain_words(refusing) -> None:
    for method, path in [*_refused_routes(), ("GET", "/api/v1/dashboard/events"), ("GET", "/git/demo.git/info/refs"), ("GET", "/nothing")]:
        path = re.sub(r"\{\w+\}", "x", path)
        answer = refusing(method, path, headers={"X-BSwat-Lang": "zh"}, **({"json": {}} if method in ("POST", "PUT", "PATCH") else {}))
        assert answer.status_code == 403 and "电脑" in answer.json()["detail"], (method, path, answer.text)


def test_a_new_route_does_not_pass_for_an_old_one(app) -> None:
    @app.get("/api/live/conversations/everything")
    async def everything():
        return {}

    app.router.routes.insert(0, app.router.routes.pop())
    assert find_rule(app, "GET", "/api/live/conversations/everything")[0] is None
    assert find_rule(app, "GET", "/api/live/conversations/conv-1")[0] is not None


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/api/live/conversations", {"project_id": "demo", "brain_id": "b", "autonomy": "full"}),
    ("PATCH", "/api/live/conversations/c", {"title": "x", "autonomy": "full"}),
    ("PATCH", "/api/live/conversations/c", {"title": "x", "autonomy": "semi"}),
    ("PATCH", "/api/live/conversations/c", {"title": "x", "verification": []}),
    ("PATCH", "/api/live/conversations/c", {"title": "x", "allowed_agents": []}),
    ("PATCH", "/api/live/conversations/c", {"title": "x", "reset_session": True}),
    ("POST", "/api/live/conversations/c/messages", {"text": "x", "brain_id": "other"}),
    ("POST", "/api/live/conversations/c/messages", {"text": "x", "file_ids": "../x"}),
    ("POST", "/api/live/conversations/c/messages", {"text": ["x"]}),
    ("POST", "/api/live/conversations/c/start", {"goal": "x", "autonomy": "full"}),
    ("POST", "/api/live/conversations/c/start", {"goal": "x", "auto_merge_low_risk": True}),
    ("POST", "/api/live/runs/r/resume", {}),  # without its project the canvas in use would decide
    ("POST", "/api/live/runs/r/resume", {"project_id": "demo", "reset_counters": True}),
    ("POST", "/api/live/tasks/t/accept", {"project_id": "demo", "skip_cross_review": True}),
    ("POST", "/api/live/tasks/t/accept", {"project_id": "demo", "scope_override_reason": "x"}),
    ("POST", "/api/live/tasks/t/retry", {"project_id": "demo", "permission_level": "full"}),
    ("POST", "/api/live/tasks/t/retry", {"project_id": "demo", "accept_gaps": True}),
    ("POST", "/api/live/tasks/t/retry", {"project_id": "demo", "spec_patch": {"verification": {"commands": []}}}),
    ("POST", "/api/live/tasks/t/retry", {"project_id": "demo", "spec_patch": {"objective_append": "x", "verification": {}}}),
    ("POST", "/api/live/tasks/t/continue", {"project_id": "demo", "message": "x", "permission_level": "full"}),
    ("POST", "/api/live/tasks/t/permission", {"decision": "allow"}),
    ("POST", "/api/live/tasks/t/undo", {"unchecked": True}),
    ("POST", "/api/live/projects/demo/integration/land-main", {"branch": "main"}),
    ("POST", "/api/live/projects/demo/upstream/push", {"branch": "main"}),
    ("GET", "/api/live/files/page?project_id=demo&path=a.html&mode=online", None),
    ("GET", "/api/live/projects/demo/sync?changes=true", None),
    ("GET", "/api/live/events?project_id=demo&project_id=other", None),
    ("GET", "/api/live/events?token=x", None),
])
def test_what_steers_further_than_a_phone_may_is_refused(refusing, method, path, body) -> None:
    answer = refusing(method, path, **({} if body is None else {"json": body}))
    assert answer.status_code in ((400,) if "token" in path else (403,)), answer.text


def test_what_was_checked_is_what_the_application_gets(refusing) -> None:
    """A field that is there twice is read once, a body of another kind not at all, and a long one ends."""
    twice = b'{"decision": "allow", "decision": "lower"}'
    got = []

    async def app(scope, receive, send):
        got.append(((await receive())["body"], dict(scope["headers"]), scope[PHONE_KEY]))
        await send({"type": "http.response.start", "status": 200, "headers": [(b"set-cookie", b"ma_operator=x")]})
        await send({"type": "http.response.body", "body": b""})

    app.routes = refusing.app.routes
    refusing.gate._app = app
    path = "/api/live/tasks/t/permission"
    sent = {"Content-Type": "application/json", "Authorization": "Bearer x", "X-Forwarded-For": "127.0.0.1", "Forwarded": "for=127.0.0.1"}
    answer = refusing("POST", path, content=twice, headers=sent)
    assert answer.status_code == 200 and "set-cookie" not in answer.headers
    assert answer.headers["cross-origin-resource-policy"] == "same-origin"
    [(body, headers, phone)] = got
    assert json.loads(body) == {"decision": "lower"} and headers[b"content-length"] == str(len(body)).encode()
    assert phone == "dev-phone"
    assert not {b"authorization", b"cookie", b"x-forwarded-for", b"forwarded"} & set(headers)
    assert refusing("POST", path, content=twice, headers={"Content-Type": "text/plain"}).status_code == 415
    assert refusing("POST", path, content=b"decision=allow", headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 415
    assert refusing("POST", path, json={"decision": "x" * 300_000}).status_code == 413
    assert refusing("POST", "/api/live/projects/demo/message-files?name=a", content=b"x", headers={"Content-Type": "text/html"}).status_code == 415


# --- who passes ---------------------------------------------------------------------------------------------------------


def test_nothing_is_there_before_the_phone_was_added(refusing) -> None:
    assert (opened := refusing("GET", "/app/", cookie="")).status_code == 303 and opened.headers["location"] == "/phone"
    page = refusing("GET", "/phone", cookie="")
    assert page.status_code == 200 and "script-src" in page.headers["content-security-policy"]
    for path in ("/api/state", "/app/assets/x.js"):
        answer = refusing("GET", path, cookie="")
        assert answer.status_code == 401 and "ma-studio" in answer.headers["www-authenticate"]


def test_the_credential_opens_nothing_from_another_device(refusing) -> None:
    """A cookie that was stolen, e.g. by another server on this computer: cookies do not know ports."""
    assert refusing("GET", "/api/live/brains").status_code == 200
    assert refusing("GET", "/api/live/brains", ip=OTHER).status_code == 401


@pytest.mark.parametrize("who", [
    device(user_id=8), device(tagged=True), device(stable_id="dev-phone", user_id=0)])
def test_a_device_of_somebody_else_gets_nothing_even_with_the_cookie_and_a_code(refusing, who) -> None:
    refusing.devices[PHONE] = who
    refusing.gate._devices.clear()
    assert refusing("GET", "/api/live/brains").status_code == 403
    assert refusing("POST", "/phone", json={"code": refusing.codes.mint()["code"]}).status_code == 403
    assert "bswat" not in refusing("GET", "/phone").headers.get("set-cookie", "")


def test_who_somebody_is_is_asked_now_and_then_and_doubt_is_no_permission(side) -> None:
    side.asked.clear()
    side("GET", "/api/live/brains")
    assert side.asked == []  # known for a minute
    side.now += KNOWN_SEC
    side.devices[PHONE] = None  # Tailscale does not answer
    answer = side("GET", "/api/live/brains")
    assert answer.status_code == 503 and "www-authenticate" not in answer.headers  # the phone is not told that it was removed
    side.devices[PHONE] = device()
    side.now += UNKNOWN_SEC
    assert side("GET", "/api/live/brains").status_code == 200
    side.tailscale.now.user_id = 8  # somebody else signed in on this computer
    assert side("GET", "/api/live/brains").status_code == 403
    side.tailscale.now.user_id = 0
    assert side("GET", "/api/live/brains").status_code == 503


@pytest.mark.parametrize(("method", "change", "status"), [
    ("GET", {"base": "100.64.0.1:8443"}, 404),
    ("GET", {"base": "evil.example.com:47620"}, 404),  # a name that points at this address
    ("GET", {"ip": "192.168.1.7"}, 404),
    ("GET", {"headers": {"Origin": "http://100.64.0.1:3000"}}, 403),  # another server of this computer: same site for a cookie
    ("GET", {"headers": {"Origin": "null"}}, 403),  # a page in a frame without an origin
    ("GET", {"headers": {"Sec-Fetch-Site": "same-site"}}, 403),
    ("GET", {"headers": {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}}, 403),
    ("POST", {"headers": {"Origin": None}}, 403),
    ("POST", {"headers": {"Origin": "https://100.64.0.1:47620"}}, 403),
    ("GET", {"headers": [("Host", HERE), ("Host", "127.0.0.1")]}, 400),
])
def test_other_pages_and_odd_requests_are_refused(refusing, method, change, status) -> None:
    path = "/api/live/brains" if method == "GET" else "/api/live/conversations/c/archive"
    if isinstance(change.get("headers"), list):
        async def send():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(refusing.gate, client=(PHONE, 1)), base_url=f"http://{HERE}") as client:
                return await client.get(path, headers=change["headers"])

        assert asyncio.run(send()).status_code == status
    else:
        assert refusing(method, path, **change).status_code == status


@pytest.mark.parametrize("path", ["//api/live/brains", "/app/../api/state", "/api/live/%2e%2e/state", "/api/live/brains/", "/app//"])
def test_an_odd_path_is_not_there(refusing, path) -> None:
    got = []

    async def send(message):
        got.append(message)

    asyncio.run(refusing.gate({
        "type": "http", "method": "GET", "path": path.replace("%2e", "."), "raw_path": path.encode(), "query_string": b"",
        "client": (PHONE, 1), "headers": [(b"host", HERE.encode()), (b"cookie", f"{COOKIE}={refusing.cookie}".encode())],
    }, None, send))
    assert got[0]["status"] == 404


# --- being added and removed --------------------------------------------------------------------------------------------


def test_a_code_is_used_once_and_only_for_five_minutes(side) -> None:
    code = side.codes.mint()["code"]
    assert side("POST", "/phone", json={"code": code}, headers={"Origin": "http://100.64.0.1:3000"}).status_code == 403
    first = side("POST", "/phone", json={"code": code}, ip=OTHER, cookie="")
    cookie = first.headers["set-cookie"]
    assert first.status_code == 200 and all(part in cookie for part in ("HttpOnly", "SameSite=Strict", "Path=/", "Max-Age=7776000"))
    assert side("POST", "/phone", json={"code": code}).status_code == 401
    late = side.codes.mint()["code"]
    side.now += 301
    assert side("POST", "/phone", json={"code": late}).status_code == 401
    replaced = side.codes.mint()["code"]
    side.codes.mint()
    assert side("POST", "/phone", json={"code": replaced}).status_code == 401
    kept = json.dumps(side.sched.storage.query_all("SELECT * FROM phones"))
    assert first.cookies[COOKIE] not in kept and side.cookie not in kept
    assert [(p["id"], p["name"]) for p in side.sched.list_phones()] == [("dev-phone", "Phone"), ("dev-tablet", "Tablet")]


def test_after_a_few_wrong_codes_nobody_may_try_for_a_while(side) -> None:
    code = side.codes.mint()["code"]
    for _ in range(5):
        assert side("POST", "/phone", json={"code": "x"}).status_code == 401
    assert side("POST", "/phone", json={"code": code}).status_code == 429
    side.now += PAUSE_SEC
    assert side("POST", "/phone", json={"code": code}).status_code == 200


def test_a_credential_ends_after_ninety_days_and_a_phone_has_only_a_few(side) -> None:
    with side.sched.storage.transaction() as conn:
        conn.execute("UPDATE phones SET added_at = '2026-01-01T00:00:00Z'")
    assert side("GET", "/api/live/brains").status_code == 401
    cookies = [side.add() for _ in range(6)]
    assert [side("GET", "/api/live/brains", cookie=c).status_code for c in (cookies[0], cookies[-1])] == [401, 200]


@pytest.mark.parametrize("how", ["removed", "other_user", "switched_off"])
def test_what_is_open_ends_when_the_phone_may_no_longer_be_here(app, how) -> None:
    """On a real listener, with the page's own stream of events."""
    side = Side(app, network="127.0.0.0/8", recheck_sec=0.01)
    side.devices["127.0.0.1"] = device()

    async def run():
        entrance = Entrance(side.gate, on_change=lambda: None, ports=free_ports(1), retry_sec=0.01)
        entrance.listen_on("127.0.0.1")
        await until(lambda: entrance.state["state"] == "on")
        address = entrance.state["address"]
        async with httpx.AsyncClient(trust_env=False, base_url=address, headers={"Origin": address}) as client:
            code = side.codes.mint()["code"]
            assert (await client.post("/phone", json={"code": code})).status_code == 200
            async with client.stream("GET", "/api/live/events") as stream:
                assert stream.status_code == 200
                if how == "removed":
                    side.sched.remove_phone("dev-phone")
                elif how == "other_user":
                    side.devices["127.0.0.1"] = device(user_id=8)
                    side.now += KNOWN_SEC
                else:
                    entrance.listen_on(None)
                with pytest.raises(httpx.HTTPError):  # cut off, not completed
                    async with asyncio.timeout(10):
                        async for _ in stream.aiter_raw():
                            pass
            if how == "removed":
                assert (await client.get("/api/state")).status_code == 401
        await entrance.stop()

    asyncio.run(run())


# --- the application behind it ------------------------------------------------------------------------------------------


def test_a_phone_is_never_taken_for_this_computer(refusing) -> None:
    headers = {"host": HERE, "origin": f"http://{HERE}"}
    assert not same_computer(PHONE, headers)
    assert not from_local_studio_page(refusing.app.state.broker_config, headers, "http")


HOME_OF_IT = "/srv/SECRET-USER/项目"


@pytest.fixture
def busy(side):
    """A project with an environment, secrets, and a task that waits for the operator."""
    app, sched = side.app, side.sched
    cfg = sample_project_cfg("demo")
    sched.register_project(cfg)
    store = app.state.studio_store
    state = store.get_state()
    state.pop("revision", None)
    state["inventory"]["projects"].append({
        "id": "dir-demo", "kind": "project", "name": "Demo", "project_id": "demo", "path": "/srv/SECRET-FOLDER", "git_remote": "",
        "integration_branch": "agent/integration", "protected_branches": ["main"], "worktree_mode": True, "base_prompt": "SECRET-PROMPT"})
    state["inventory"]["envs"].append({
        "id": "env-1", "kind": "env", "name": "GPU", "env_type": "ssh", "host": "SECRET-HOST", "port": 22,
        "credential_ref": "file:/srv/SECRET-USER/.ssh/key", "work_dir": "/SECRET-DIR", "base_prompt": ""})
    state["canvases"][0]["cards"] += [
        {"entity_id": "dir-demo", "kind": "project", "x": 0, "y": 0, "canvas_prompt_override": ""},
        {"entity_id": "env-1", "kind": "env", "x": 0, "y": 0, "canvas_prompt_override": ""}]
    store.replace_state(state)
    return side


def test_no_answer_holds_a_secret_or_more_of_the_computer_than_needed(busy, tmp_path) -> None:
    app = busy.app
    run = busy.sched.create_or_update_run(project_id="demo", title="Batch", goal="x")["run_id"]
    busy.sched.submit_task_dag(project_id="demo", run_id=run, tasks=[sample_task(project_id="demo", run_id=run, task_id="t-one", title="One task", target_agent="mock")])
    worker = {
        "schema_version": "1.0", "node_id": "n", "host_os": "linux", "reported_at": "2026-12-26T00:00:00Z", "tailscale_ip": "100.64.0.99",
        "local_root": "/SECRET-ROOT", "discovered_tools": [{"name": "x", "path": "/SECRET-TOOL"}], "executors": [{
            "agent_id": "mock", "executor_type": "mock", "health": "READY", "health_detail": "", "max_concurrency": 1, "current_load": 0,
            "binary_path": "/SECRET-BINARY", "account": {"email": "SECRET-MAIL", "windows": []}}]}
    with busy.sched.storage.transaction() as conn:
        conn.execute("INSERT INTO worker_nodes (node_id, registration_json, status, last_seen_at) VALUES ('n', ?, 'ONLINE', 9e9)",
                     (json.dumps(worker),))
        conn.execute("INSERT INTO node_diagnostics (diag_id, node_id, kind, status, payload_json, created_at)"
                     " VALUES ('diag-1', 'n', 'probe', 'PASSED', '{\"path\": \"SECRET-FOLDER\"}', '2026-01-01T00:00:00Z')")
        conn.execute("INSERT INTO attempts (attempt_id, task_id, project_id, run_id, attempt_no, agent_id, lease_id, status, started_at,"
                     " report_json) VALUES ('a', 't-one', 'demo', ?, 1, 'mock', 'SECRET-LEASE', 'SUCCESS', '2026-01-01T00:00:00Z', ?)",
                     (run, json.dumps({"session_id": "SECRET-SESSION", "summary": "Done", "status": "SUCCESS", "git": {
                         "branch": "agent/x", "changed_files": [], "worktree": "/SECRET-WORKTREE"}})))
        conn.execute("INSERT INTO project_sources (project_id, kind, path, is_git, recorded_at) VALUES ('demo', 'local_dir', ?, 1, 'x')",
                     (HOME_OF_IT,))
        for name, text in (("prompt.md", "SECRET-PROMPT"), ("transcript.log", f"Read {HOME_OF_IT}/a.py")):
            (tmp_path / name).write_text(text, encoding="utf-8")
            conn.execute("INSERT INTO artifacts VALUES (?, 'demo', 't-one', 1, 'trace', ?, ?, 1, 'x', 'x')", (name, name, str(tmp_path / name)))
        for number, payload in enumerate(({"lease_id": "SECRET-LEASE"}, {"path": HOME_OF_IT})):
            busy.sched._emit_event(conn=conn, event_type="task.leased", severity="INFO", project_id="demo", run_id=run, task_id="t-one",
                                   actor_kind="human", actor_id=f"x{number}", summary=f"At {HOME_OF_IT}", payload=payload)
    app.state.operator_token = "SECRET-OPERATOR"
    names = {"project_id": "demo", "run_id": run, "task_id": "t-one", "diag_id": "diag-1", "filename": "x.js"}
    secrets = ("SECRET", str(app.state.broker_config.data_dir), "dev-", "100.64.0.99", "session_id", "attach_command")
    seen = 0
    for (method, template), rule in TABLE.items():
        if template == "/api/live/events" or method == "DELETE":
            continue
        path = re.sub(r"\{(\w+)\}", lambda m: names.get(m[1], "x"), template)
        query = {name: names.get(name, "x") for name in rule.query if name in ("project_id", "run_id", "path")}
        answer = busy(method, path, params=query, **({"json": {}} if method == "POST" and not rule.file else {}))
        found = [secret for secret in secrets if secret in answer.text]
        assert not found, (method, template, found, answer.text[:500])
        seen += answer.status_code == 200
    assert seen > 15
    assert busy("GET", "/api/live/projects/demo/delivery").json()["details"]["path"] == "项目"
    assert [log["content"] for log in busy("GET", "/api/live/tasks/t-one").json()["logs"]] == ["Read 项目/a.py"]
    assert busy("GET", "/api/live/diagnostics/diag-1").status_code == 403
    state = busy("GET", "/api/state").json()
    assert [card["entity_id"] for card in state["canvases"][0]["cards"]][-2:] == ["dir-demo", "env-1"]
    [node] = busy("GET", "/api/live/nodes").json()["nodes"]
    assert (node["node_status"], node["executors"][0]["account"]) == ("ONLINE", {"windows": []})
    assert busy("GET", "/api/live/tasks/t-one").json()["attempts"][0]["report"]["summary"] == "Done"
    assert state["inventory"]["envs"] == [{"id": "env-1", "kind": "env", "name": "GPU", "env_type": "ssh"}]


def test_a_delivery_goes_only_the_way_that_was_set_up(busy) -> None:
    routes = {"land": "projects/demo/integration/land-main", "write_back": "projects/demo/integration/export",
              "node_export": "projects/demo/integration/export-to-node", "pull_request": "runs/r/pull-request"}
    passed = []

    async def app(scope, receive, send):
        passed.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    app.routes, app.state = busy.app.routes, SimpleNamespace()
    busy.gate._app = app
    busy.sched.get_run = lambda run_id: {"project_id": "demo"}
    for kind in routes:
        app.state.delivery_plan = lambda project_id, run_id, kind=kind: {"kind": kind, "available": True, "run_id": "r"}
        for route in routes.values():
            busy("POST", f"/api/live/{route}", json={})
        assert [p.removeprefix("/api/live/") for p in passed] == [routes[kind]], kind
        passed.clear()
    app.state.delivery_plan = lambda *_: {"kind": "pull_request", "available": True, "run_id": "another"}
    assert busy("POST", "/api/live/runs/r/pull-request").status_code == 409
    app.state.delivery_plan = lambda *_: {"kind": "land", "available": False, "details": {"own_branch": {"branch": "agent/integration"}}}
    assert busy("POST", f"/api/live/{routes['write_back']}").status_code == 200
    assert busy("POST", f"/api/live/{routes['land']}").status_code == 409


def test_the_inbox_offers_only_what_a_phone_may_press(busy) -> None:
    pid = {"project_id": "demo"}
    actions = [
        {"id": "accept", "method": "POST", "path": "/api/live/tasks/t/accept", "body": pid},
        {"id": "redo", "method": "POST", "path": "/api/live/tasks/t/reject", "body": pid, "input": "review_feedback"},
        {"id": "allow_continue", "method": "POST", "path": "/api/live/tasks/t/retry", "body": {**pid, "permission_level": "full"}},
        {"id": "allow", "method": "POST", "path": "/api/live/tasks/t/permission", "body": {**pid, "decision": "allow"}},
        {"id": "lower", "method": "POST", "path": "/api/live/tasks/t/permission", "body": {**pid, "decision": "lower"}},
    ]
    items = [{"kind": "permission", "actions": actions}, {"kind": "tailnet_request", "actions": []}]
    busy.sched.get_operator_inbox = lambda project_id: {"project_id": project_id, "items": items, "total": 2}
    answer = busy("GET", "/api/live/inbox", params=pid).json()
    assert [[a["id"] for a in item["actions"]] for item in answer["items"]] == [["accept", "redo", "lower"]]
    assert answer["total"] == 1 and answer["items"][0]["on_the_computer"] is True


def test_events_of_the_whole_computer_come_without_their_words(refusing) -> None:
    from ma_core.phone_views import event

    said = {"seq": 3, "event_type": "worker.offline", "project_id": "_system", "summary": "Worker node 'x' is offline", "payload": {"node_id": "x"}}
    assert event(None, said) == {"seq": 3, "event_type": "worker.offline", "project_id": "_system"}
    assert event(None, {**said, "project_id": "demo"})["summary"]


def test_a_folder_goes_by_its_name_in_events_and_errors_too(busy) -> None:
    from ma_core.short_folders import ShortFolders

    said = {"path": HOME_OF_IT, "at": "D:\\SECRET-USER\\shop\\a.py", "home": f"{Path.home()}/x"}

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        for ascii_only in (True, False):
            await send({"type": "http.response.body", "body": json.dumps(said, ensure_ascii=ascii_only).encode() + b"\n", "more_body": ascii_only})

    sched = SimpleNamespace(source_folders=lambda: [HOME_OF_IT, "D:\\SECRET-USER\\shop"])
    short = ShortFolders(app, sched, Path("/srv/data"))

    async def ask(path, **scope):
        got = []

        async def send(message):
            got.append(message)

        await short({"type": "http", "path": path, **scope}, None, send)
        return b"".join(message.get("body", b"") for message in got).decode().splitlines()

    for line in asyncio.run(ask("/api/live/events", **{PHONE_KEY: "dev-phone"})):
        assert json.loads(line) == {"path": "项目", "at": "shop\\a.py", "home": "~/x"}
    # On the computer everything stays, and what is in a file stays everywhere.
    for told in (ask("/api/live/events"), ask("/api/live/files/raw", **{PHONE_KEY: "dev-phone"})):
        assert json.loads(asyncio.run(told)[0]) == said


def test_a_file_an_agent_wrote_can_do_nothing_in_the_users_name(busy) -> None:
    """A page with a script stands in a frame without an origin, so that no request of its has the cookie, and never goes online."""
    repo = busy.app.state.broker_config.bare_repos_dir / "demo.git"
    git = lambda *args, **kw: subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, **kw).stdout.strip()  # noqa: E731
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    blob = git("hash-object", "-w", "--stdin", input=b"<script>fetch('/api/state')</script>")
    tree = git("mktree", input=b"100644 blob " + blob + b"\tevil.html\n100644 blob " + blob + b"\tevil.svg\n")
    commit = git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit-tree", tree.decode(), "-m", "x")
    git("update-ref", "refs/heads/agent/integration", commit.decode())
    ask = {"project_id": "demo", "path": "evil.html"}
    page = busy("GET", "/api/live/files/page", params={**ask, "mode": "offline"})
    rules = page.headers["content-security-policy"]
    assert page.status_code == 200 and "sandbox allow-scripts;" in rules and "allow-same-origin" not in rules and "default-src 'none'" in rules
    assert busy("GET", "/api/live/files/page", params={**ask, "mode": "online"}).status_code == 403
    assert busy("GET", "/api/live/files/raw", params=ask).headers["content-disposition"].startswith("attachment")
    assert "sandbox;" in busy("GET", "/api/live/files/raw", params={**ask, "path": "evil.svg"}).headers["content-security-policy"]


def test_a_phone_works_also_where_the_computer_itself_has_to_sign_in(tmp_path) -> None:
    config = BrokerConfig(data_dir=tmp_path / "data", network_mode="lan", port=8622, public_url="http://192.168.0.9:8622")
    app = create_unified_app(config, auto_seed_project=False)
    with TestClient(app) as client:
        assert client.get("/api/state").status_code == 401
        side = Side(app)
        assert side("GET", "/api/state").status_code == 401
        side.cookie = side.add()
        assert side("GET", "/api/state").status_code == 200
        assert side("POST", "/api/live/inbox/brain-messages/none/read").status_code == 404
        assert side("POST", "/api/live/tailnet/phones/code").status_code == 403


def test_a_large_file_arrives_whole() -> None:
    from ma_core.short_folders import ShortFolders

    async def app(scope, receive, send):  # in several parts, with the length said before, as files are sent
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"6")]})
        for part, more in ((b"abc", True), (b"def", False)):
            await send({"type": "http.response.body", "body": part, "more_body": more})

    for path in ("/api/live/message-files/one", "/api/live/other"):
        got = []

        async def send(message):
            got.append(message)

        asyncio.run(ShortFolders(app, SimpleNamespace(source_folders=list), Path("/srv/data"))(
            {"type": "http", "path": path, PHONE_KEY: "x"}, None, send))
        assert dict(got[0]["headers"])[b"content-length"] == b"6"
        assert b"".join(message.get("body", b"") for message in got) == b"abcdef"


# --- on the computer ----------------------------------------------------------------------------------------------------


@pytest.fixture
def operator(app):
    parts = FakeParts()
    app.state.tailnet._make_parts = lambda: parts
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1), headers={"Origin": "http://127.0.0.1"}) as client:
        yield SimpleNamespace(client=client, parts=parts, app=app)


def test_phones_are_switched_on_by_themselves_and_managed_on_the_computer(operator) -> None:
    client, parts, sched = operator.client, operator.parts, operator.app.state.scheduler
    base = "/api/live/tailnet/phones"
    assert client.get("/api/live/tailnet").json()["phones"] == {
        "enabled": False, "entrance": {"state": "off", "address": None, "reason": None}, "list": [], "by_address": False}
    assert client.post(f"{base}/code").status_code == 409
    parts.tailscale.now.tun = False
    assert client.post(f"{base}/enable", json={"enabled": True}).status_code == 409
    parts.tailscale.now.tun = True
    document = client.post(f"{base}/enable", json={"enabled": True}).json()
    assert (document["enabled"], document["phones"]["enabled"]) == (False, True)  # pairing stays off
    assert parts.gate.place == ("100.64.0.1", "") and tailnet_settings.phones_enabled(operator.app.state.broker_config)
    assert client.post(f"{base}/code").status_code == 409  # not listening yet
    parts.gate.state = {"state": "on", "address": "http://100.64.0.1:47620", "reason": None}
    code = client.post(f"{base}/code").json()
    assert re.fullmatch(r"http://100\.64\.0\.1:47620/phone#[\w-]{32}", code["url"])
    assert client.get(f"{base}/code/{code['code_id']}").json() == {"status": "pending"}

    sched.add_phone("dev-phone", "Phone")
    assert [p["name"] for p in client.get("/api/live/tailnet").json()["phones"]["list"]] == ["Phone"]
    assert client.request("DELETE", f"{base}/dev-phone").json()["phones"]["list"] == []
    assert client.request("DELETE", f"{base}/dev-phone").status_code == 404
    for method, path in (("POST", "enable"), ("POST", "code"), ("DELETE", "dev-phone")):
        assert client.request(method, f"{base}/{path}", json={"enabled": True}, headers={"Origin": ""}).status_code == 401
    client.post(f"{base}/enable", json={"enabled": False})
    assert parts.gate.place is None


def test_the_page_knows_that_it_runs_on_a_phone(refusing, tmp_path, monkeypatch) -> None:
    from ma_core import serve

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "index.html").write_text('<!doctype html><html lang="en"></html>', encoding="utf-8")
    monkeypatch.setattr(serve, "STATIC_DIR", tmp_path)
    page = refusing("GET", "/app/?project=demo")  # as after a reload
    assert "<html data-phone lang=" in page.text and "frame-ancestors" in page.headers["content-security-policy"]
