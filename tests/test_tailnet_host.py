"""Pairing over Tailscale, this computer as the host: the gate of the entrance, who may join, and what it leaves behind."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers import NO_GAPS, sample_project_cfg, sample_task

from ma_broker.scheduling.common import ACTIONABLE_EVENT_TYPES
from ma_broker.scheduling.operator_notify import NOTIFY_EVENTS, NOTIFY_KINDS
from ma_core import tailnet_gate, tailnet_settings
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.messages import MESSAGES
from ma_core.security import env_lock_token, sign_hmac_headers
from ma_core.serve import create_unified_app
from ma_core.serve_routes.live_tailnet import Tailnet
from ma_core.tailnet_gate import Entrance, TailnetGate
from ma_core.tailnet_host import TailnetHost, probe

HOST = "100.64.0.1:47610"
PEER = "100.64.0.9"
OTHER_INSTANCE = "b" * 32


def peer(stable_id="dev-helper", name="Desktop", **kw):
    return SimpleNamespace(**{"stable_id": stable_id, "name": name, "os": "windows", "ip": PEER, "online": True,
                              "user_id": 7, "same_user": True, **kw})


class FakeTailscale:
    def __init__(self, **kw) -> None:
        self.now = SimpleNamespace(**{
            "state": "online", "detail": "", "tun": True, "ip": "100.64.0.1", "computer": "Laptop", "stable_id": "dev-host",
            "user_id": 7, "account": "name@example.com", "login_url": None, "command": None, "peers": (peer(),), **kw})
        self.caller = SimpleNamespace(stable_id="dev-helper", name="Desktop", user_id=7, account="name@example.com", tagged=False)
        self.reads = 0

    def status(self):
        return self.now

    def refresh(self):
        self.reads += 1
        return self.now

    def whois(self, _ip, _port):
        return self.caller

    def cancel_login(self) -> None:
        pass


def _app(folder):
    app = create_unified_app(BrokerConfig(data_dir=folder / "data", network_mode="local", port=8621), auto_seed_project=False)
    yield app
    app.state.storage.close()


@pytest.fixture
def app(tmp_path):
    yield from _app(tmp_path)


@pytest.fixture(scope="module")
def refusing_app(tmp_path_factory):
    """For what is refused before it changes anything."""
    yield from _app(tmp_path_factory.mktemp("refusing"))


@pytest.fixture
def sched(app):
    return app.state.scheduler


class Side:
    """The host's gate with the real application behind it, as another computer reaches it."""

    def __init__(self, app, **kw) -> None:
        self.tailscale = FakeTailscale()
        self.changes = 0
        self.time = 1000.0
        self.host = TailnetHost(app.state.broker_config, app.state.scheduler, self.tailscale,
                                on_change=self._changed, own_node_id=lambda: "laptop", clock=lambda: self.time)
        self.gate = TailnetGate(app, app.state.scheduler, self.host, **kw)
        self.gate.authority = HOST

    def _changed(self) -> None:
        self.changes += 1

    def __call__(self, method, path, *, ip=PEER, **kw):
        async def send():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(self.gate, client=(ip, 5555)), base_url=f"http://{HOST}",
            ) as client:
                return await client.request(method, path, **kw)

        return asyncio.run(send())

    def ask(self, instance_id=OTHER_INSTANCE):
        return self("POST", "/api/tailnet/requests", json={"instance_id": instance_id, "name": "x", "os": "linux", "version": "0.6.0"})


@pytest.fixture
def side(app):
    return Side(app)


@pytest.fixture
def refusing(refusing_app):
    return Side(refusing_app)


def pair(sched, node_id):
    token = sched.create_pairing_token()["pairing_token"]
    return sched.pair_worker_node(pairing_token=token, node_id=node_id)


def bearer(token, **more):
    return {"Authorization": f"Bearer {token}", **more}


def signed(creds, path, payload, **more):
    body = json.dumps(payload).encode()
    return {"content": body, "headers": {
        **bearer(creds["worker_token"]), **sign_hmac_headers(creds["hmac_secret"], "POST", path, body), **more}}


def registration(node_id):
    return {
        "schema_version": "1.0", "node_id": node_id, "host_os": "linux", "network_mode": "lan", "tailscale_ip": PEER,
        "reported_at": utc_now_iso(),
        "executors": [{"agent_id": "local-mock-1", "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
                       "permission_gaps": NO_GAPS, "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0}],
    }


# --- the gate ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method, path", [
    ("GET", "/"), ("GET", "/app/"), ("GET", "/api/state"), ("GET", "/api/live/tailnet"), ("POST", "/api/live/tailnet/enable"),
    ("GET", "/api/v1/dashboard/projects"), ("GET", "/docs"), ("GET", "/openapi.json"), ("POST", "/login"),
    # tricks with the path
    ("GET", "/api/tailnet/hello/"), ("GET", "//api/tailnet/hello"), ("GET", "/api/tailnet/Hello"),
    ("GET", "/api/tailnet/%68ello"), ("GET", "/api/v1/worker/%2e%2e/%2e%2e/live/tailnet"), ("GET", "/api/health/../state"),
    ("GET", "/api/v1/worker/config%2Fdesk"), ("GET", "/api/v1/brain/..%2f..%2fstate"), ("GET", "/git/demo.git/..%2f..%2fx/info/refs"),
    ("GET", "/api/v1/worker/config/desk;x"), ("GET", "/api/v1/brain/projects%00"),
    # an Env of this computer, with the token of a task or without
    ("POST", "/api/v1/worker/envs/exec"), ("POST", "/api/v1/worker/envs/probe"), ("POST", "/api/live/env/exec"),
    # other methods, and what git's old protocol reads
    ("HEAD", "/api/health"), ("OPTIONS", "/api/tailnet/requests"), ("PUT", "/api/v1/worker/register"),
    ("DELETE", "/api/v1/brain/projects"), ("GET", "/git/demo.git/HEAD"), ("GET", "/git/demo.git/info/refs"),
])
def test_everything_else_is_not_there_even_with_a_credential(refusing, refusing_app, method, path) -> None:
    creds = pair(refusing_app.state.scheduler, "desk")
    # httpx would tidy up a path; the raw one goes to the gate as a server passes it on.
    raw = path.encode()
    scope_path = httpx.URL(f"http://x{path}").path if "%" in path else path
    sent = []

    async def send(message):
        sent.append(message)

    asyncio.run(refusing.gate({
        "type": "http", "method": method, "path": scope_path, "raw_path": raw, "root_path": "", "query_string": b"",
        "headers": [(b"host", HOST.encode()), (b"authorization", f"Bearer {creds['worker_token']}".encode())],
        "client": (PEER, 1), "scheme": "http",
    }, None, send))
    assert sent[0]["status"] == 404


@pytest.mark.parametrize("change", [
    {"ip": "127.0.0.1"}, {"ip": "192.168.1.5"},
    {"headers": {"Host": "attacker.example:47610"}}, {"headers": {"Origin": f"http://{HOST}"}},
    {"headers": {"Sec-Fetch-Site": "cross-site"}},
])
def test_only_programs_on_the_tailnet_are_answered(refusing, change) -> None:
    assert refusing("GET", "/api/tailnet/hello").status_code == 200
    assert refusing("GET", "/api/tailnet/hello", **change).status_code == 404


def test_the_known_secrets_of_local_mode_open_nothing(side, sched) -> None:
    pair(sched, "desk")
    brain = sched.create_brain("planner", "Planner", ["demo"])  # a planner of this computer itself
    for token in ("dev-worker-token", "dev-dashboard-token", "dev-hmac-secret", "", brain):
        for method, path in (("GET", "/api/v1/worker/config/desk"), ("GET", "/api/v1/brain/projects"),
                             ("GET", "/git/demo.git/info/refs?service=git-upload-pack")):
            answer = side(method, path, headers={"Authorization": f"Bearer {token}"} if token else {})
            assert (answer.status_code, "reason" in answer.json()) == (401, False), (token, path)
    assert side("GET", "/api/v1/brain/projects?token=dev-dashboard-token").status_code == 400
    # git shows its credential only when it is asked to
    assert "Basic" in side("GET", "/git/demo.git/info/refs?service=git-upload-pack").headers["www-authenticate"]


def test_a_node_passes_with_its_own_credential_and_only_as_itself(side, sched) -> None:
    creds, other = pair(sched, "desk"), pair(sched, "other")
    register = "/api/v1/worker/register"
    assert side("POST", register, **signed(creds, register, registration("desk"))).status_code == 200
    assert side("GET", "/api/v1/worker/config/desk", headers=bearer(creds["worker_token"])).status_code == 200
    # git's own way of sending it
    sched.register_project(sample_project_cfg("demo"))
    assert side("GET", "/git/demo.git/info/refs?service=git-upload-pack", auth=("worker", creds["worker_token"])).status_code != 401

    diag = sched.enqueue_node_diagnostic(node_id="other", kind="ping")["diag_id"]
    result = f"/api/v1/worker/diagnostics/{diag}/result"
    for answer in (
        side("GET", "/api/v1/worker/config/other", headers=bearer(creds["worker_token"])),
        side("GET", "/api/v1/worker/stream?node_id=other", headers=bearer(creds["worker_token"])),
        side("GET", "/api/v1/worker/stream?node_id=desk&node_id=other", headers=bearer(creds["worker_token"])),
        side("POST", register, **signed(creds, register, registration("other"))),
        side("POST", register, **signed(creds, register, registration("other"), **{"X-MA-Worker-Node": "other"})),
        side("POST", "/api/v1/worker/claim", **signed(creds, "/api/v1/worker/claim", {"node_id": "other"})),
        side("POST", result, **signed(creds, result, {"status": "PASSED"})),
    ):
        assert answer.status_code == 403
    twice = [("Authorization", f"Bearer {creds['worker_token']}"), ("Authorization", f"Bearer {other['worker_token']}")]
    assert side("GET", "/api/v1/worker/config/desk", headers=twice).status_code == 400


def test_a_lease_and_its_files_belong_to_the_node_that_has_it(side, sched, app) -> None:
    creds, other = pair(sched, "desk"), pair(sched, "other")
    sched.register_project(sample_project_cfg("demo"))
    run_id = sched.create_or_update_run(project_id="demo", title="t", goal="g")["run_id"]
    sched.register_worker(registration("desk"))
    sched.submit_task_dag(project_id="demo", run_id=run_id, tasks=[
        sample_task(project_id="demo", run_id=run_id, task_id="one", title="One", target_agent="local-mock-1")])
    lease = sched.claim_tasks(node_id="desk", executor_ids=["local-mock-1"], max_items=1)[0]["lease_id"]

    beat = "/api/v1/worker/tasks/one/heartbeat"
    assert side("POST", beat, **signed(other, beat, {"lease_id": lease})).status_code == 403
    assert side("POST", beat, **signed(creds, beat, {"lease_id": lease})).status_code == 200
    report = "/api/v1/worker/tasks/one/report"
    assert side("POST", report, **signed(other, report, {"task_id": "one", "lease_id": lease})).status_code == 403

    def upload(who, project_id):
        return side("POST", "/api/v1/worker/tasks/one/artifacts", headers=bearer(who["worker_token"]),
                    data={"project_id": project_id, "attempt_no": "1", "kind": "log"}, files={"file": ("a.log", b"x")})

    outside = app.state.broker_config.data_dir / "outside"
    assert [upload(*args).status_code for args in ((other, "demo"), (creds, str(outside)), (creds, "../../outside"), (creds, "demo"))] \
        == [403, 403, 403, 200]
    assert not outside.exists()

    # `ma-env` has no credential, only a token made from its own node's secret
    def lock(secret):
        return side("POST", "/api/v1/worker/env-locks/heartbeat", json={
            "task_id": "one", "lease_id": lease, "hold_id": "h", "token": env_lock_token(secret, "one", lease)}).status_code

    assert (lock(creds["hmac_secret"]), lock(other["hmac_secret"]), lock("dev-hmac-secret")) == (200, 401, 401)


def planner_on(sched, node_id):
    token = sched.create_brain("planner", "Planner", ["demo"])
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE brains SET managed = 1, managed_node_id = ? WHERE brain_id = 'planner'", (node_id,))
    return token


def test_the_files_of_a_conversation_go_only_to_the_computer_whose_turn_runs(side, sched) -> None:
    creds, other = pair(sched, "desk"), pair(sched, "other")
    sched.register_worker(registration("desk"))
    sched.register_project(sample_project_cfg("demo"))
    planner_on(sched, "desk")

    async def content():
        yield b"what the operator added"

    file = asyncio.run(sched.store_message_file("demo", "a.log", content()))["file_id"]
    with sched.storage.transaction() as conn:
        diag = sched._insert_node_diagnostic(
            conn, "desk", "brain_turn", "local-mock-1", {"files": [{"file_id": file}]}, utc_now_iso())["diag_id"]
        conn.execute("UPDATE brains SET lease_holder = ? WHERE brain_id = 'planner'", (diag,))
    path = f"/api/v1/worker/diagnostics/{diag}/files/{file}"

    def get(who, **more):
        return side("GET", path, headers={
            **bearer(who["worker_token"]), **sign_hmac_headers(who["hmac_secret"], "GET", path, b""), **more})

    assert get(creds).status_code == 404, "the turn has not begun"
    assert sched.get_worker_runtime_config("desk")["pending_diagnostics"]
    assert get(creds).content == b"what the operator added"
    assert [get(other).status_code, get(other, **{"X-MA-Worker-Node": "desk"}).status_code] == [403, 403]
    assert side("GET", path, headers=bearer(creds["worker_token"])).status_code == 401, "signed, like everything a turn is given"
    assert side("GET", f"/api/live/message-files/{file}", headers=bearer(creds["worker_token"])).status_code == 404


def test_a_planner_passes_while_its_computer_does(side, sched) -> None:
    pair(sched, "desk")
    sched.register_worker(registration("desk"))
    sched.register_project(sample_project_cfg("demo"))
    token = planner_on(sched, "desk")
    call = lambda: side("GET", "/api/v1/brain/projects", headers=bearer(token))  # noqa: E731
    assert [p["project_id"] for p in call().json()["projects"]] == ["demo"]
    assert side("POST", "/api/v1/brain/projects", headers=bearer(token), json={}).status_code == 403  # the operator's
    sched.retire_worker_node("desk")
    assert call().status_code == 401


def test_a_planner_that_is_being_set_up_passes_before_it_is_managed(side, sched) -> None:
    pair(sched, "desk")
    sched.register_worker(registration("desk"))
    token = sched.create_brain("planner", "Planner", ["demo"])
    call = lambda: side("GET", "/api/v1/brain/projects", headers=bearer(token)).status_code  # noqa: E731
    sched.enqueue_node_diagnostic(node_id="desk", kind="provision_brain", agent_id="local-mock-1", payload={
        "brain_id": "planner", "brain_token": token, "cli_type": "codex", "scope": "user", "broker_url": "http://x"})
    assert call() == 401
    assert sched.get_worker_runtime_config("desk")["pending_diagnostics"]  # handed out: it runs
    assert call() == 200


def test_removing_a_computer_ends_what_its_planner_waits_for(app, sched) -> None:
    side = Side(app, recheck_sec=0.01)
    pair(sched, "desk")
    sched.register_worker(registration("desk"))
    sched.register_project(sample_project_cfg("demo"))
    token = planner_on(sched, "desk")

    async def wait_and_remove():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(side.gate, client=(PEER, 1)), base_url=f"http://{HOST}") as client:
            waiting = asyncio.create_task(client.post(
                "/api/v1/brain/events/await", headers=bearer(token), json={"project_id": "demo", "timeout_sec": 3600}))
            while not sched.brain_awaiting["planner"]:
                await asyncio.sleep(0)
            sched.retire_worker_node("desk")
            return await waiting

    assert asyncio.run(wait_and_remove()).status_code == 401
    assert not sched.brain_awaiting["planner"]


def test_a_computer_learns_that_it_was_removed_and_can_leave_by_itself(side, sched) -> None:
    leave = "/api/v1/worker/leave"
    creds = pair(sched, "desk")
    config = lambda who: side("GET", f"/api/v1/worker/config/{who['node_id']}", headers=bearer(who["worker_token"]))  # noqa: E731
    sched.retire_worker_node("desk")
    assert (config(creds).status_code, config(creds).json()["reason"]) == (403, "node_retired")
    other = pair(sched, "other")
    assert side("POST", leave, **signed(other, leave, {"node_id": "desk"})).json() == {"left": True, "node_id": "other"}
    assert (config(other).status_code, config(other).json()["reason"]) == (401, "credentials_revoked")
    # A credential that never was one here says nothing about removal: the helper keeps its own.
    assert "reason" not in side("GET", "/api/v1/worker/config/desk", headers=bearer("maw_unknown")).json()


def test_bodies_of_strangers_are_small(refusing) -> None:
    side = refusing
    assert side("POST", "/api/tailnet/requests", content=b" " * 5000).status_code == 413
    assert side("POST", "/api/v1/worker/pair", content=b" " * 70_000).status_code == 413
    assert side("POST", "/api/tailnet/requests", content=b"[" * 4000).status_code == 400
    # What a real computer sends to pair is more than 4 KB and gets as far as the check of its token.
    assert side("POST", "/api/v1/worker/pair", json={"pairing_token": "x", "discovered_tools": [{"n": "x" * 9000}]}).status_code == 401


def test_every_worker_route_is_known_to_the_gate(refusing_app) -> None:
    """A new one is refused at the entrance until somebody has decided who may call it."""
    patterns = [pattern for _, pattern in tailnet_gate._NODE_CALLS] + [tailnet_gate._ENV_LOCKS]
    routes = [route.path for route in refusing_app.routes if getattr(route, "path", "").startswith("/api/v1/worker/")]
    # An agent on a paired computer uses no Env of this one: these two are not there, on purpose.
    apart = ("/api/v1/worker/pair", "/api/v1/worker/envs/probe", "/api/v1/worker/envs/exec")
    unknown = [path for path in routes if path not in apart and not any(
        pattern.fullmatch(path.replace("{", "").replace("}", "")) for pattern in patterns)]
    assert routes and unknown == []


# --- asking to join ---------------------------------------------------------------------------------------------------


def test_a_computer_joins_once_after_the_operator_said_so(side, sched) -> None:
    asked = side.ask().json()
    mine = bearer(asked["secret"])
    path = f"/api/tailnet/requests/{asked['id']}"
    assert side("GET", path, headers=bearer("another")).status_code == 404
    assert side("GET", path, headers=mine).json()["state"] == "waiting"
    shown = side.host.requests()[0]
    assert (shown["name"], shown["account"], shown["os"], shown["code"]) == ("Desktop", "name@example.com", "windows", asked["code"])
    assert asked["secret"] not in repr(vars(side.host))

    side.host.approve(asked["id"])
    with pytest.raises(LookupError):
        side.host.approve(asked["id"])
    given = side("GET", path, headers=mine).json()
    assert (given["state"], given["node_id"]) == ("approved", "desktop")
    assert side("GET", path, headers=mine).status_code == 404  # the token is given out once

    sched.register_worker(registration("other"))
    # Whatever it calls itself, it becomes the node it was approved as.
    paired = side("POST", "/api/v1/worker/pair", json={"pairing_token": given["pairing_token"], "node_id": "other", "host_os": "linux"})
    assert paired.json()["node_id"] == "desktop"
    assert side("POST", "/api/v1/worker/pair", json={"pairing_token": given["pairing_token"]}).status_code == 401
    assert [(h["node_id"], h["instance_id"]) for h in sched.tailnet_helpers()] == [("desktop", OTHER_INSTANCE)]


@pytest.mark.parametrize("ended", ["expired", "denied", "withdrawn", "switched off"])
def test_a_request_that_ended_lets_nobody_in(side, sched, ended) -> None:
    asked = side.ask().json()
    path, mine = f"/api/tailnet/requests/{asked['id']}", bearer(asked["secret"])
    if ended == "denied":
        side.host.deny(asked["id"])
        assert side("GET", path, headers=mine).json() == {"state": "denied"}
    else:
        side.host.approve(asked["id"])
        token = next(iter(side.host._requests.values())).token
        if ended == "expired":
            side.time += 301
        elif ended == "withdrawn":
            assert side("DELETE", path, headers=mine).status_code == 200
        else:
            side.host.close()
        assert side("GET", path, headers=mine).status_code == 404
        assert side("POST", "/api/v1/worker/pair", json={"pairing_token": token}).status_code == 401
    with pytest.raises(LookupError):
        side.host.approve(asked["id"])
    assert sched.tailnet_helpers() == []


@pytest.mark.parametrize("caller", [None, {"tagged": True}, {"user_id": 8}, {"user_id": 0}, {"stable_id": ""}])
def test_only_the_same_user_may_ask(refusing, caller) -> None:
    side = refusing
    if caller == {"user_id": 0}:
        side.tailscale.now.user_id = 0  # not known on either side is not the same
    side.tailscale.caller = None if caller is None else SimpleNamespace(**{**vars(side.tailscale.caller), **caller})
    assert side.ask().status_code == 403
    assert side.host.requests() == []


def test_open_requests_are_few_and_one_per_computer(side) -> None:
    first = side.ask().json()
    second = side.ask().json()  # it asks again: the first is over
    assert [r["id"] for r in side.host.requests()] == [second["id"]] != [first["id"]]
    side.tailscale.caller.stable_id = "dev-thief"
    assert side.ask().status_code == 409  # with an instance ID it has read elsewhere
    for number in range(4):
        side.tailscale.caller.stable_id = f"dev-{number}"
        assert side.ask(f"instance-{number}").status_code == 200
    side.tailscale.caller.stable_id = "dev-more"
    assert side.ask("instance-more").status_code == 429


def test_a_node_id_stays_with_its_computer(sched) -> None:
    def join(instance, device, name="Desktop"):
        node_id = sched.reserve_tailnet_node(instance_id=instance, stable_id=device, name=name, reserved=frozenset({"laptop"}))
        token = sched.create_pairing_token(suggested_node_id=node_id, fixed_node=True)["pairing_token"]
        return sched.pair_worker_node(pairing_token=token, host_os="linux")["node_id"]

    assert join("instance-a", "dev-a") == "desktop"
    sched.leave_node("desktop")
    assert join("instance-a", "dev-a", "Renamed") == "desktop"
    assert join("instance-b", "dev-b") == "desktop-2"
    assert join("instance-a", "dev-c") == "desktop-3"  # the ID alone, which is no secret, brings no node back
    assert join("instance-d", "dev-d", "Laptop") == "laptop-2"  # this computer's own
    assert join("instance-e", "dev-e", "电脑") == "computer"
    assert pair(sched, "desktop")["node_id"] == "desktop-4"  # nor does the command for pairing


# --- finding others ---------------------------------------------------------------------------------------------------


def test_what_another_computer_says_about_itself_is_checked() -> None:
    good = {"app": "brainswat", "instance_id": "instance-a", "name": " A\u202eB\n" + "x" * 200, "os": "beos", "version": "0.6.0"}

    async def said(body):
        yield body if isinstance(body, bytes) else json.dumps(body).encode()

    answers = {
        47610: httpx.Response(200, content=said(good)), 47611: httpx.Response(200, content=said(b"{" * 9000)),
        47612: httpx.Response(302, headers={"Location": "http://100.64.0.9:47610/api/tailnet/hello"}),
        47613: httpx.Response(200, content=said({**good, "instance_id": "../x"})),
    }
    found = asyncio.run(probe(PEER, transport=httpx.MockTransport(lambda request: answers[request.url.port])))
    assert [(h.port, h.instance_id, h.os, h.version) for h in found] == [(47610, "instance-a", "", "0.6.0")]
    assert found[0].name.startswith("A B xxx") and len(found[0].name) == 80


# --- the listener -----------------------------------------------------------------------------------------------------


def free_ports(count):
    held = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
    ports = tuple(s.getsockname()[1] for s in held)
    for s in held:
        s.close()
    return ports


async def until(condition) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def test_the_entrance_follows_the_address_and_leaves_the_main_server_alone(app) -> None:
    gate = Side(app, network="127.0.0.0/8").gate
    ports = free_ports(2)
    here = {"127.0.0.1"}
    changes = []

    def bind(ip, port):
        if ip not in here:
            raise OSError(errno.EADDRNOTAVAIL, "not yet")
        return tailnet_gate._bind(ip, port)

    async def hello(url):
        async with httpx.AsyncClient(trust_env=False) as client:
            return (await client.get(f"{url}/api/tailnet/hello")).status_code

    async def run():
        entrance = Entrance(gate, on_change=lambda: changes.append(entrance.state["state"]), ports=ports, bind=bind, retry_sec=0.01)
        access = logging.getLogger("uvicorn.access")
        lines = []
        handler = logging.Handler()
        handler.emit = lambda record: lines.append(record.getMessage())
        access.addHandler(handler)
        with socket.create_server(("127.0.0.1", ports[0])):  # another BrainSwat of this computer
            entrance.listen_on("127.0.0.2")
            await until(lambda: entrance.state["reason"] == "address")
            here.add("127.0.0.2")  # Tailscale is up now
            await until(lambda: entrance.state["state"] == "on")
            assert await hello(first := entrance.state["address"]) == 200
            entrance.listen_on("127.0.0.1")
            await until(lambda: entrance.state["address"] == f"http://127.0.0.1:{ports[1]}")
            assert await hello(entrance.state["address"]) == 200
            with pytest.raises(httpx.ConnectError):
                await hello(first)
            entrance.listen_on(None, "tailscale")
            await until(lambda: entrance.state == {"state": "waiting", "address": None, "reason": "tailscale"})
            with socket.create_server(("127.0.0.1", ports[1])):
                entrance.listen_on("127.0.0.1")
                await until(lambda: entrance.state["state"] == "error")
                assert entrance.state["reason"] == "ports_taken"
            await until(lambda: entrance.state["state"] == "on")  # it tries again by itself
        await entrance.stop()
        assert handler in access.handlers and lines == []  # the main server's log goes on, without the other computers
        access.removeHandler(handler)

    asyncio.run(run())


# --- the operator's side ----------------------------------------------------------------------------------------------


class FakeJoined:
    def __init__(self) -> None:
        self.running = False
        self.asked = []

    async def start(self):
        self.running = True

    async def stop(self):
        self.running = False

    def hold(self, on):
        pass

    def network_changed(self):
        pass

    def work(self):
        return {}

    def hosts(self):
        return []

    def asking(self):
        return None

    def ask(self, asked):
        self.asked.append(asked.stable_id)


class FakeInstall:
    rule = "ok"

    def status(self, _config):
        return {"supported": True, "running": False}

    def firewall(self, _config, *_ports):
        return self.rule

    check_firewall = firewall

    def allow(self, _config):
        self.rule = "ok"


class FakeEntrance:
    def __init__(self) -> None:
        self.state = {"state": "waiting", "address": None, "reason": None}
        self.place = None

    def listen_on(self, ip, why=""):
        self.place = (ip, why)

    async def stop(self):
        self.place = None


class FakeParts:
    def __init__(self) -> None:
        self.tailscale, self.install, self.gate = FakeTailscale(), FakeInstall(), FakeEntrance()
        self.work = FakeJoined()
        self.probed = []

    async def probe(self, ip):
        self.probed.append(ip)
        return [SimpleNamespace(port=47610, instance_id=OTHER_INSTANCE, version="0.6.0")]

    def joined(self, *_args, **_kw):
        return self.work

    def entrance(self, _gate, **_kw):
        return self.gate


@pytest.fixture
def operator(app):
    """The page, with the feature's parts replaced."""
    parts = FakeParts()
    app.state.parts = parts
    tailnet = app.state.tailnet
    tailnet._make_parts = lambda: parts
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1), headers={"Origin": "http://127.0.0.1"}) as client:
        yield SimpleNamespace(client=client, parts=parts, tailnet=tailnet, app=app)


def test_switching_on_and_off(operator) -> None:
    client, parts = operator.client, operator.parts
    assert client.get("/api/live/tailnet").json()["entrance"]["state"] == "off"
    assert client.post("/api/live/tailnet/join", json={"peer_id": "dev-helper"}).status_code == 409
    parts.tailscale.now.tun = False
    refused = client.post("/api/live/tailnet/enable", json={"enabled": True}, headers={"X-BSwat-Lang": "zh"})
    assert refused.status_code == 409 and "userspace" in refused.json()["detail"]
    parts.tailscale.now.tun = True
    parts.install.rule = "missing"
    assert client.post("/api/live/tailnet/enable", json={"enabled": True}).json()["enabled"] is True
    assert parts.gate.place == (None, "firewall")  # nothing listens that Windows would ask about
    client.post("/api/live/tailnet/join", json={"peer_id": "dev-helper"})  # joining others needs no entrance
    assert parts.work.asked == ["dev-helper"]
    client.post("/api/live/tailnet/allow")
    client.portal.call(operator.tailnet.read)
    assert parts.gate.place == ("100.64.0.1", "")
    parts.gate.state = {"state": "on", "address": "http://100.64.0.1:47610", "reason": None}
    known = vars(parts.tailscale.now).copy()
    for state, place in (("error", ("100.64.0.1", "")), ("stopped", (None, "tailscale")), ("online", ("100.64.0.1", ""))):
        vars(parts.tailscale.now).update(known if state == "online" else {"state": state, "tun": False, "ip": ""})
        client.portal.call(operator.tailnet.read)
        assert parts.gate.place == place, state  # a reading that failed closes nothing
    client.post("/api/live/tailnet/enable", json={"enabled": False})
    assert (parts.gate.place, parts.work.running) == (None, False)
    assert tailnet_settings.enabled(operator.app.state.broker_config) is False


def test_what_was_joined_is_known_without_a_look_and_shown_as_paused_while_off(operator) -> None:
    client, parts = operator.client, operator.parts
    folders = operator.app.state.broker_config.data_dir / "joined"

    def save(folder, instance, device, **more):
        (folders / folder).mkdir(parents=True)
        (folders / folder / "host.json").write_text(json.dumps({
            "instance_id": instance, "name": "Desktop", "stable_id": device, "node_id": "laptop", "joined_at": "2026-12-25", **more}))

    save("0000000a", "instance-a", "dev-a")
    save("0000000b", "instance-b", "dev-b", state="removed", since="2026-12-26", reason="node_retired")
    save("unfinished", "instance-c", "dev-c")
    parts.tailscale.now.peers = (peer(stable_id="dev-a", online=False), peer(stable_id="dev-b"), peer(stable_id="dev-c"))
    parts.tailscale.now.detail = "service"

    document = client.get("/api/live/tailnet").json()
    assert document["tailscale"]["detail"] == "service"  # the page has the words
    assert [(h["instance_id"], h["state"], h["reason"], h["tasks"]) for h in document["hosts"]] == [
        ("instance-a", "paused", None, []), ("instance-b", "removed", "node_retired", [])]
    assert [p["relation"] for p in document["peers"]] == ["host", "none", "none"]
    assert (operator.tailnet.joined, parts.work.running, parts.probed) == (None, False, [])

    client.post("/api/live/tailnet/enable", json={"enabled": True})
    parts.work.hosts = lambda: [{"instance_id": "instance-a", "state": "unreachable"}]
    document = client.get("/api/live/tailnet").json()
    assert [h["state"] for h in document["hosts"]] == ["unreachable"]
    assert document["peers"][0]["relation"] == "host"


def test_only_the_page_may_answer_a_request(operator) -> None:
    for path in ("enable", "allow", "join", "requests/x/approve", "hosts/x/leave"):
        answer = operator.client.post(
            f"/api/live/tailnet/{path}", json={"enabled": True, "peer_id": "x"}, headers={"Origin": ""})
        assert answer.status_code == 401, path


def test_the_answer_to_leaving_says_that_it_is_leaving(operator) -> None:
    operator.client.post("/api/live/tailnet/enable", json={"enabled": True})
    host = {"instance_id": "instance-a", "state": "connected"}
    operator.parts.work.hosts = lambda: [host]
    operator.parts.work.leave = lambda _: asyncio.get_running_loop().call_soon(host.update, {"state": "leaving"})
    answer = operator.client.post("/api/live/tailnet/hosts/instance-a/leave").json()
    assert [h["state"] for h in answer["hosts"]] == ["leaving"]


def test_a_request_shows_in_the_inbox_and_joining_shows_everywhere(operator) -> None:
    client, sched = operator.client, operator.app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    client.post("/api/live/tailnet/enable", json={"enabled": True})
    asked = client.portal.call(operator.tailnet.host.ask, PEER, 1, {"instance_id": OTHER_INSTANCE, "version": "0.6.0"})
    item = client.get("/api/live/inbox", params={"project_id": "demo"}).json()["items"][0]
    assert (item["kind"], item["name"], item["code"]) == ("tailnet_request", "Desktop", asked["code"])
    assert client.get("/api/live/inbox-totals").json()["projects"] == {}
    approve = item["actions"][0]
    assert client.request(approve["method"], approve["path"]).json()["requests"] == []
    assert client.request(approve["method"], approve["path"]).status_code == 409
    given = operator.tailnet.host.poll(asked["id"], asked["secret"])
    sched.pair_worker_node(pairing_token=given["pairing_token"])

    client.post("/api/live/tailnet/look")
    client.portal.call(asyncio.wait, {operator.tailnet._looking})
    document = client.get("/api/live/tailnet").json()
    assert document["looking"] is False and document["peers_at"]
    assert (document["peers"][0]["relation"], document["peers"][0]["brainswat"]["version"]) == ("helper", "0.6.0")
    assert document["helpers"] == [{"node_id": "desktop", "instance_id": OTHER_INSTANCE, "name": "Desktop"}]
    node = next(n for n in client.get("/api/live/nodes").json()["nodes"] if n["node_id"] == "desktop")
    assert (node["tailnet"], node["upgrade_available"]) == (True, False)
    assert node["upgrade_unavailable_reason"] == MESSAGES["tailnet.update_there"][1]


def test_only_online_computers_of_the_same_user_are_asked(operator) -> None:
    operator.parts.tailscale.now.peers = (
        peer("a", ip="100.64.0.2"), peer("b", ip="100.64.0.3", online=False), peer("c", ip="100.64.0.4", same_user=False))
    operator.client.get("/api/live/tailnet")
    assert operator.client.post("/api/live/tailnet/look").status_code == 409  # off: nobody is asked
    operator.client.post("/api/live/tailnet/enable", json={"enabled": True})
    operator.client.post("/api/live/tailnet/look")
    operator.client.portal.call(asyncio.wait, {operator.tailnet._looking})
    assert operator.parts.probed == ["100.64.0.2"]


def test_tailscale_is_read_only_while_it_is_on_or_somebody_looks(app) -> None:
    parts, now = FakeParts(), [0.0]
    tailnet = Tailnet(app, app.state.broker_config, app.state.scheduler, make_parts=lambda: parts, clock=lambda: now[0])

    async def run():
        await tailnet.start()
        assert tailnet._made is None and tailnet._watching is None
        tailnet.look_after()
        await until(lambda: parts.tailscale.reads == 1)
        now[0] = 100.0  # the page was closed
        tailnet._woken.set()
        await asyncio.wait_for(tailnet._watching, 10)
        assert parts.tailscale.reads == 1
        await tailnet.stop()

    asyncio.run(run())


def test_nothing_of_the_feature_is_loaded_while_it_is_off(tmp_path) -> None:
    code = (
        "import sys, pathlib\n"
        "from fastapi.testclient import TestClient\n"
        "from ma_core.config import BrokerConfig\nfrom ma_core.serve import create_unified_app\n"
        "app = create_unified_app(BrokerConfig(data_dir=pathlib.Path(sys.argv[1]), port=8621), auto_seed_project=False)\n"
        "with TestClient(app): pass\n"
        "print([m for m in sys.modules if m.startswith(('ma_core.tailnet', 'ma_core.joined', 'ma_core.phone_gate', 'ma_core.phone_views'))])\n"
    )
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, check=True,
                          env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
                               "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(tmp_path)})
    assert done.stdout.strip().splitlines()[-1] == "['ma_core.tailnet_settings']"


# --- events -----------------------------------------------------------------------------------------------------------


def test_pages_hear_when_a_computer_comes_and_goes_and_no_planner_does(sched) -> None:
    pages, others = sched.subscribe_events(page=True), sched.subscribe_events()

    def seen(q):
        types = [q.get_nowait()["event_type"] for _ in range(q.qsize())]
        return [event for event in types if event.startswith(("worker.o", "tailnet."))]

    for _ in range(3):
        sched.register_worker(registration("desk"))
    assert seen(pages) == ["worker.online"]
    last = sched.storage.query_one("SELECT last_seen_at FROM worker_nodes")["last_seen_at"]
    sched._start_node_states()  # a restart
    sched._started_at = last + 60
    sched.tell_nodes_gone(now_ts=last + 95)  # it has not had the time to come back
    assert seen(pages) == []
    for later in (300, 400):
        sched.tell_nodes_gone(now_ts=last + later)
    assert seen(pages) == ["worker.offline"]
    with sched.storage.transaction() as conn:  # the heartbeat of a task comes before it registers again
        conn.execute("UPDATE worker_nodes SET last_seen_at = ?", (time.time(),))
    sched.register_worker(registration("desk"))
    sched.node_away("desk")  # closed there: known at once
    assert seen(pages) == ["worker.online", "worker.offline"]
    assert sched.list_workers(include_offline=True)[0]["node_status"] == "OFFLINE"
    sched.register_worker(registration("desk"))
    assert seen(pages) == ["worker.online"]
    sched._tell_pages("tailnet.changed", None)
    assert (seen(pages), seen(others)) == (["tailnet.changed"], ["worker.online", "worker.offline"] * 2 + ["worker.online"])
    quiet = {"worker.online", "worker.offline", "tailnet.changed"}
    assert not quiet & (ACTIONABLE_EVENT_TYPES | set(NOTIFY_EVENTS)) and "tailnet_request" not in NOTIFY_KINDS
