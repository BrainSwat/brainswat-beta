"""The computer that joins another one and works for it: places, refusals, state, address, leaving."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ma_core import joined
from ma_core.config import WorkerConfig, load_paired_credentials, save_paired_credentials
from ma_core.joined import JoinedHosts, JoinError
from ma_core.serve_routes.live_app import register_live_app_routes
from ma_git.worktree_manager import WorktreeManager
from ma_worker.adapters.agy_adapter import AGY_FULL_ALLOW, AgyCliOrSdkAdapter
from ma_worker.adapters.base import ExecutionInvocation
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.diagnostics import WorkerDiagnostics
from ma_worker.joined_worker import CONNECTED, REFUSED, REMOVED, UNREACHABLE, JoinedWorker
from ma_worker.slots import Slots
from ma_worker.workspace_git import GitWorkspace, PreparedWorktree

INSTANCE = "host-instance-0001"


# --- places -----------------------------------------------------------------------------------------------------------


def test_the_built_in_number_holds_for_all_and_a_free_place_wakes_who_waits() -> None:
    slots, woken = Slots(), []
    slots.offer("home", {"codex": 2}, lambda: woken.append("home"), home=True)
    slots.offer("guest", {"codex": 5, "agy": 1}, lambda: woken.append("guest"))
    assert slots.reserve("home", "codex", 1) == 1
    # Each gets a part and brings no task back: nobody is woken, or they would wake each other without end.
    for worker in ("guest", "home", "guest"):
        assert slots.reserve(worker, "codex", 2) == 1
        slots.give_back(worker, "codex")
    assert woken == []
    assert slots.reserve("home", "codex", 1) == 1
    assert slots.reserve("guest", "codex", 5) == 0
    assert slots.reserve("guest", "agy", 3) == 1  # not at home: the guest's own number
    slots.give_back("home", "codex")
    assert woken == ["guest"]
    slots.give_back("home", "codex", 5)
    slots.give_back("home", "codex")  # twice frees nothing more
    assert slots.reserve("guest", "codex", 5) == 2
    assert not slots.close("codex")  # in use: it cannot be updated
    slots.leave("guest")
    assert slots.close("codex") and slots.reserve("home", "codex", 1) == 0
    slots.open("codex")
    assert slots.reserve("home", "codex", 2) == 2


def _worker(tmp_path: Path, answer=None, *, slots: Slots | None = None, executors=()) -> tuple[JoinedWorker, list]:
    links: list[tuple[str, str]] = []
    worker = JoinedWorker(
        WorkerConfig(node_id="laptop", broker_url="http://host", local_root=tmp_path / "joined",
                     worker_token_ref="literal:t", hmac_secret_ref="literal:h"),
        slots=slots or Slots(), on_link=lambda state, reason: links.append((state, reason)),
        transport=httpx.MockTransport(answer or (lambda request: httpx.Response(200, json={}))),
    )
    worker.adapters = worker._build_adapters(WorkerConfig(broker_url="http://host", enabled_executors=list(executors)))
    return worker, links


MOCK = {"agent_id": "far-mock", "executor_type": "mock", "max_concurrency": 3}


@pytest.mark.parametrize("fails", [False, True])
def test_a_claim_asks_for_the_places_it_has_and_returns_the_rest(tmp_path: Path, fails: bool) -> None:
    slots, asked = Slots(), []
    slots.offer("home", {"mock": 3}, lambda: None, home=True)
    slots.reserve("home", "mock", 1)

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content)["max_items"])
        spec = {"project_id": "demo", "task_id": "one", "target_agent": "far-mock"}
        return httpx.Response(500) if fails else httpx.Response(200, json={"tasks": [{"lease_id": "l1", "task_spec": spec}]})

    worker, _ = _worker(tmp_path, answer, slots=slots, executors=[MOCK])
    worker._link = CONNECTED

    async def run() -> None:
        if fails:
            with pytest.raises(httpx.HTTPStatusError):
                await worker.claim_available_tasks()
            return
        (claim,) = await worker.claim_available_tasks()

        async def crash(_claim):
            raise asyncio.CancelledError

        worker._process_claimed_task = crash
        assert slots.reserve("home", "mock", 3) == 1  # the task holds one, two were free again
        with pytest.raises(asyncio.CancelledError):
            await worker.process_claimed_task(claim)

    asyncio.run(run())
    assert asked == [2]
    assert slots.reserve("home", "mock", 3) == (2 if fails else 1)


def test_a_worker_that_ends_cancels_its_work_and_holds_no_place(tmp_path: Path) -> None:
    slots = Slots()
    daemon = WorkerDaemon(WorkerConfig(local_root=tmp_path, broker_url="http://host"), adapters={"m": MockAdapter("m")}, slots=slots)
    ended = []

    async def work() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)  # where an adapter ends the CLI's processes

    async def run() -> None:
        daemon._offer_places()
        assert slots.reserve(daemon, "mock", 1) == 1
        daemon._running_tasks.add(asyncio.create_task(work()))
        await asyncio.sleep(0)
        await daemon.end_work()

    asyncio.run(run())
    slots.offer("next", {"mock": 1}, lambda: None)
    assert ended == [True] and slots.reserve("next", "mock", 1) == 1


def test_the_host_hears_that_this_computer_stops_when_it_can(tmp_path: Path) -> None:
    told: list[str] = []
    worker, _ = _worker(tmp_path, lambda request: told.append(request.url.path) or httpx.Response(200, json={}))
    asyncio.run(worker.end_work())
    assert told == []  # no contact now
    worker._link = CONNECTED
    asyncio.run(worker.end_work())
    assert told == ["/api/v1/worker/away"]


# --- what a host may do here ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [
    "brain_session", "provision_env_mcp", "write_instructions", "remove_instructions", "install_cli", "update_cli",
    "upgrade_worker", "import_preview", "import_push", "export_to_node", "sync_from_node", "something_new",
])
def test_the_host_cannot_change_this_computer(tmp_path: Path, kind: str) -> None:
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        if "/config/" in str(request.url):
            return httpx.Response(200, json={"pending_diagnostics": [
                {"diag_id": "d1", "kind": kind, "payload": {"cli": "codex", "path": str(tmp_path)}}]})
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    worker, _ = _worker(tmp_path, answer)
    asyncio.run(worker.sync_remote_config_and_diagnostics())
    (result,) = sent
    assert result["status"] == "FAILED" and result["refusal"]["code"] == "joined_computer"
    assert worker._maintaining_cli is None and not worker._background_tasks
    assert not {"worker.self_upgrade", "node.baseline_sync"} & set(worker._identity()["worker_capabilities"])


def test_a_planner_turn_stays_in_its_own_folder_and_uses_the_address_known_here(tmp_path: Path, monkeypatch) -> None:
    seen = []

    async def turn(self, diag, result) -> bool:
        seen.append(diag["payload"])
        return True

    monkeypatch.setattr(WorkerDiagnostics, "_diag_brain_turn", turn)
    worker, _ = _worker(tmp_path)
    payload = {"brain_id": "planner", "cli": "codex", "workdir": "/srv/elsewhere", "broker_url": "http://127.0.0.1:8443"}
    diag = {"diag_id": "d", "kind": "brain_turn", "payload": payload}
    # Without a token of its own the CLI would take the operator's `ma-broker`.
    refused = asyncio.run(worker.run_diagnostic(diag))
    assert refused["turn_state"] == "FAILED" and refused["refusal"]["code"] == "not_activated" and not seen
    token = worker._brain_token("planner")
    token.parent.mkdir(parents=True)
    token.write_text("x")
    assert asyncio.run(worker.run_diagnostic({**diag, "payload": {**payload, "cli": "agy"}}))["turn_state"] == "FAILED"
    asyncio.run(worker.run_diagnostic(diag))
    (used,) = seen
    assert used["broker_url"] == "http://host"
    assert Path(used["workdir"]) == (tmp_path / "joined" / "brains" / "planner").resolve()


def test_removing_a_planner_ends_its_turn_and_its_token(tmp_path: Path, monkeypatch) -> None:
    async def turn(self, diag, result) -> bool:
        await asyncio.Event().wait()

    monkeypatch.setattr(WorkerDiagnostics, "_diag_brain_turn", turn)
    worker, _ = _worker(tmp_path)
    token = worker._brain_token("planner")
    token.parent.mkdir(parents=True)
    token.write_text("t")

    async def run() -> dict:
        running = asyncio.create_task(worker.run_diagnostic(
            {"diag_id": "d", "kind": "brain_turn", "payload": {"brain_id": "planner", "cli": "codex"}}))
        await _until(lambda: "planner" in worker._turns)
        await worker.run_diagnostic({"diag_id": "u", "kind": "unprovision_brain", "payload": {"brain_id": "planner"}})
        return await running

    result = asyncio.run(run())
    assert result["status"] == "FAILED" and not token.exists() and not worker._turns


def test_guests_do_not_get_the_tools_and_secrets_of_this_computers_projects(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("MA_DASHBOARD_TOKEN", "secret")
    (tmp_path / "config.toml").write_text('[mcp_servers.ma-broker]\ncommand = "x"\n[mcp_servers.other]\ncommand = "y"\n')
    codex, agy = CodexCliAdapter("a"), AgyCliOrSdkAdapter("b")
    invocation = ExecutionInvocation("t", 1, "l", tmp_path, tmp_path / "p", tmp_path / "s.json", tmp_path)
    assert codex.servers_off("ma-broker") == [] and "MA_DASHBOARD_TOKEN" in codex.own_env()
    assert "mcp(ma-env/*)" in " ".join(agy.build_command(invocation, "x", allow=AGY_FULL_ALLOW))
    codex.guest = agy.guest = True
    assert codex.servers_off("ma-broker", "ma-env") == ["-c", "mcp_servers.ma-broker.enabled=false"]
    assert "MA_DASHBOARD_TOKEN" not in codex.own_env()
    command = " ".join(agy.build_command(invocation, "x", allow=AGY_FULL_ALLOW))
    assert "mcp(" not in command and "command(*)" in command


def test_a_custom_command_around_an_agent_cli_takes_no_work(tmp_path: Path) -> None:
    custom = {"executor_type": "custom", "max_concurrency": 1}
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.extend(json.loads(request.content)["executor_ids"])
        return httpx.Response(200, json={"tasks": []})

    worker, _ = _worker(tmp_path, answer, executors=[
        {**custom, "agent_id": "wrapped", "command_template": 'bash -c "claude -p < {prompt_file}"'},
        {**custom, "agent_id": "plain", "command_template": "aider --file {prompt_file}"},
        {"agent_id": "acp", "executor_type": "acp", "command": ["cursor-agent", "acp"]},
    ])
    worker._link = CONNECTED
    asyncio.run(worker.claim_available_tasks())
    assert worker.adapters["acp"].refused and asked == ["plain"] and "claude" in worker.adapters["wrapped"].refused


def test_an_id_that_would_lead_out_of_the_folder_is_not_accepted(tmp_path: Path) -> None:
    worker, _ = _worker(tmp_path)
    with pytest.raises(ValueError):
        worker._normalize_claim({"lease_id": "l", "task_spec": {"project_id": "../../x", "task_id": "one"}})
    assert worker._refusal({"kind": "verify_merge", "payload": {"project_id": "demo", "task_id": "../x"}})
    assert worker._refusal({"kind": "verify_merge", "payload": {"project_id": "demo", "task_id": "one"}}) is None
    outside = tmp_path / "outside"
    outside.mkdir()
    worker.config.worktrees_dir.mkdir(parents=True, exist_ok=True)
    worker.workspace.cleanup_registered_worktrees([f"{worker.config.worktrees_dir.resolve()}/../../outside"])
    assert outside.is_dir()


# --- the link ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("answer", "state"), [
    (httpx.Response(200, json={}), CONNECTED),
    (httpx.Response(502), UNREACHABLE),
    (httpx.Response(401, json={"detail": "clock"}), REFUSED),
    (httpx.Response(403, json={"detail": "no", "reason": "something_else"}), REFUSED),
    (httpx.Response(500, json={"reason": "node_retired"}), UNREACHABLE),
    (httpx.Response(403, json={"detail": "retired", "reason": "node_retired"}), REMOVED),
    (httpx.Response(401, json={"detail": {"reason": "credentials_revoked"}}), REMOVED),
    (httpx.ConnectError("down"), UNREACHABLE),
])
def test_only_the_hosts_own_word_removes_this_computer(tmp_path: Path, answer, state: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    worker, links = _worker(tmp_path, respond)
    asyncio.run(worker.sync_remote_config_and_diagnostics())
    assert [link[0] for link in links] == [state]
    assert worker._stop_event.is_set() == (state == REMOVED)


def test_pauses_grow_to_a_minute_and_a_holding_worker_asks_for_nothing(tmp_path: Path) -> None:
    calls = []
    worker, _ = _worker(tmp_path, lambda request: calls.append(request.url.path) or httpx.Response(503), executors=[MOCK])

    async def run() -> None:
        for _ in range(8):
            await worker.sync_remote_config_and_diagnostics()
        assert worker._pause_sec() == 60 and not worker._goes_on()
        calls.clear()
        worker.hold(True)
        worker._link = CONNECTED
        await worker.sync_remote_config_and_diagnostics()
        assert await worker.claim_available_tasks() == [] and calls == []
        assert worker.quiet() and worker._goes_on()  # it still registers

    asyncio.run(run())


# --- JoinedHosts ------------------------------------------------------------------------------------------------------


class _Thread:
    """Stands in for `WorkerThread`: runs what is called at once and never polls."""

    made: list[_Thread] = []

    def __init__(self, daemon, *, name, on_end) -> None:
        self.daemon, self.ended = daemon, False
        _Thread.made.append(self)

    def start(self) -> None:
        self.daemon._tell(CONNECTED)

    def call(self, func, *args) -> None:
        func(*args)

    def stop(self) -> None:
        self.ended = True

    def join(self, timeout: float) -> bool:
        return True


class _World:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(joined, "WorkerThread", _Thread)
        for name in ("FIRST_RETRY_SEC", "MAX_RETRY_SEC", "LOOK_SEC", "QUIET_SEC", "ASK_POLL_SEC"):
            monkeypatch.setattr(joined, name, 0.001)
        monkeypatch.setattr(JoinedHosts, "_call", self._call)
        _Thread.made = []
        self.root = tmp_path / "joined"
        self.config = SimpleNamespace(data_dir=tmp_path)
        self.port: int | None = 47610
        self.peer = SimpleNamespace(stable_id="peer1", name="desktop", os="linux", ip="100.64.0.1", online=True, same_user=True)
        self.others: list[SimpleNamespace] = []
        self.asked: list[str] = []
        self.answers: list[httpx.Response] = []
        self.sent: list[tuple[str, str, dict, bytes | None]] = []

    def hosts(self) -> JoinedHosts:
        status = SimpleNamespace(state="online", ip="100.64.0.2", computer="laptop", peers=[*self.others, self.peer])

        def probe(ip: str) -> list[SimpleNamespace]:
            self.asked.append(ip)
            return [] if self.port is None or ip != self.peer.ip else [
                SimpleNamespace(port=self.port, instance_id=INSTANCE, name="desk\u202etop\n", os="linux", version="0.6.0")]

        side = SimpleNamespace(instance_id=lambda config: "own-instance-1", probe=probe)
        return JoinedHosts(self.config, SimpleNamespace(status=lambda: status, refresh=lambda: status),
                           embedded=None, on_change=lambda: None, host_side=side)

    async def _call(self, method, url, *, body=None, headers=None) -> httpx.Response:
        self.sent.append((method, url, headers or {}, body))
        return self.answers.pop(0) if self.answers else httpx.Response(503)

    def joined_before(self) -> Path:
        folder = self.root / "0123abcd"
        (folder / "wt").mkdir(parents=True)
        (folder / "wt" / "file").write_text("code of the host")
        save_paired_credentials(folder, {"node_id": "laptop", "worker_token": "tok", "hmac_secret": "mac"})
        (folder / "host.json").write_text(json.dumps({
            "instance_id": INSTANCE, "name": "desktop", "stable_id": "peer1", "node_id": "laptop",
            "address": "http://100.64.0.1:47610", "joined_at": "2026-12-25T00:00:00Z"}))
        return folder


@pytest.fixture
def world(tmp_path: Path, monkeypatch) -> _World:
    return _World(tmp_path, monkeypatch)


async def _until(true) -> None:
    async with asyncio.timeout(20):
        while not true():
            await asyncio.sleep(0.001)


def _state(hosts: JoinedHosts) -> str:
    return hosts.hosts()[0]["state"]


def test_a_new_address_moves_the_running_worker(world: _World) -> None:
    folder = world.joined_before()

    async def run() -> None:
        hosts = world.hosts()
        await hosts.start()
        await _until(lambda: _state(hosts) == "connected")
        worker = _Thread.made[0].daemon
        world.port = None
        worker._tell(UNREACHABLE, "ConnectError")
        await _until(lambda: _state(hosts) == "unreachable")
        since = hosts.hosts()[0]["since"]
        world.port = 47611
        await _until(lambda: worker.config.broker_url.endswith(":47611"))
        assert hosts.hosts()[0]["since"] == since and len(_Thread.made) == 1  # the same Worker, with its work
        worker._tell(CONNECTED)
        await _until(lambda: _state(hosts) == "connected")
        await hosts.stop()

    asyncio.run(run())
    assert load_paired_credentials(folder)["broker_url"].endswith(":47611")
    assert json.loads((folder / "host.json").read_text())["address"].endswith(":47611")


def _peer(number: int, same_user: bool = True) -> SimpleNamespace:
    return SimpleNamespace(stable_id=f"other{number}", name=f"pc{number}", os="linux", ip=f"100.64.0.{100 + number}", online=True,
                           same_user=same_user)


def test_a_host_that_signed_in_again_is_found_under_its_new_id(world: _World) -> None:
    folder = world.joined_before()
    world.others = [_peer(n) for n in range(10)] + [_peer(99, same_user=False)]
    world.peer.stable_id, world.peer.name = "new-id", "renamed"  # so it is the last one looked at

    async def run() -> None:
        hosts = world.hosts()
        host = joined._Host.load(folder)
        assert await hosts._locate(host) is None and host.reason == "gone"
        assert len(world.asked) == 8 and not host.sought  # not all were asked: not yet gone for good
        assert await hosts._locate(host) == "http://100.64.0.1:47610" and len(world.asked) == 11

        world.asked.clear()
        world.peer.stable_id, world.peer.same_user, host.stable_id = "newer-id", False, "new-id"
        for _ in range(4):
            assert await hosts._locate(host) is None
        assert not {"100.64.0.1", "100.64.0.199"} & set(world.asked)  # a device of somebody else is not even looked at

    asyncio.run(run())
    assert json.loads((folder / "host.json").read_text())["stable_id"] == "new-id"


def test_leaving_a_host_that_is_gone_looks_everywhere_first(world: _World) -> None:
    folder = world.joined_before()
    world.others = [_peer(n) for n in range(10)]
    world.peer.stable_id, world.port = "new-id", None

    async def run() -> None:
        hosts = world.hosts()
        await hosts.start()
        hosts.leave(INSTANCE)
        await _until(lambda: hosts.hosts() == [] and not folder.exists())
        await hosts.stop()

    asyncio.run(run())
    assert len(set(world.asked)) == 11 and world.sent == []


def test_an_address_that_is_somebody_elses_now_gets_nothing_more(world: _World) -> None:
    world.joined_before()

    async def run() -> None:
        hosts = world.hosts()
        await hosts.start()
        await _until(lambda: _state(hosts) == "connected")
        world.peer.stable_id, world.peer.same_user = "new-id", False
        _Thread.made[0].daemon._tell(UNREACHABLE, "ConnectError")
        await _until(lambda: _Thread.made[0].ended)
        await hosts.stop()

    asyncio.run(run())


@pytest.mark.parametrize("host_answers", [True, False])
def test_removal_counts_only_from_the_host_itself(world: _World, host_answers: bool) -> None:
    folder = world.joined_before()

    async def run() -> None:
        hosts = world.hosts()
        await hosts.start()
        await _until(lambda: _state(hosts) == "connected")
        if not host_answers:
            world.port = None  # something else answered at its old address
        _Thread.made[0].daemon._tell(REMOVED, "node_retired")
        await _until(lambda: _state(hosts) != "connected")
        await _until(lambda: _state(hosts) == ("removed" if host_answers else "unreachable"))
        if host_answers:
            await _until(lambda: os.listdir(folder) == ["host.json"])
            again = world.hosts()
            await again.start()  # it is still told after a restart, until the operator takes it off the list
            assert _state(again) == "removed" and again.hosts()[0]["reason"] == "node_retired"
            again.leave(INSTANCE)
            await _until(lambda: not folder.exists() and again.hosts() == [])
        else:
            assert load_paired_credentials(folder) is not None
        await hosts.stop()

    asyncio.run(run())


def test_leaving_waits_for_the_work_and_survives_a_restart_until_the_host_was_told(world: _World) -> None:
    folder = world.joined_before()

    async def first() -> None:
        hosts = world.hosts()
        await hosts.start()
        await _until(lambda: _state(hosts) == "connected")
        thread = _Thread.made[0]
        thread.daemon._active_lease_ids.add("lease")
        thread.daemon._asking = True  # the host is just handing something over
        hosts.hold(True)
        assert hosts.work()["other"] == 1
        thread.daemon._asking = False
        assert hosts.work()["other"] == 0
        world.port = None
        hosts.leave(INSTANCE)
        await _until(lambda: thread.daemon._holding)
        assert not thread.ended and (folder / "wt").exists()
        thread.daemon._active_lease_ids.clear()
        await _until(lambda: sorted(os.listdir(folder)) == ["host.json", "node_credentials.json"])
        assert thread.ended
        await hosts.stop()

    async def second() -> None:
        hosts = world.hosts()
        await hosts.start()
        assert _state(hosts) == "leaving"
        world.answers = [httpx.Response(503), httpx.Response(200, json={})]
        world.port = 47612
        await _until(lambda: hosts.hosts() == [])
        await _until(lambda: not folder.exists())
        await hosts.stop()

    asyncio.run(first())
    asyncio.run(second())
    assert len(_Thread.made) == 1  # no Worker was started again
    method, url, headers, _ = world.sent[-1]
    assert (method, url) == ("POST", "http://100.64.0.1:47612/api/v1/worker/leave")
    assert headers["Authorization"] == "Bearer tok" and headers["X-MA-Worker-Node"] == "laptop" and "X-MA-Signature" in headers


TAKEN = {"id": "r1", "secret": "a-long-secret", "code": "123456"}
APPROVED = {"state": "approved", "pairing_token": "pair-token", "node_id": "laptop"}


@pytest.mark.parametrize(("answers", "state", "reason"), [
    ([TAKEN, {"state": "waiting"}, {"state": "denied"}], "denied", None),
    ([TAKEN, {"state": "expired"}], "expired", None),
    ([{**TAKEN, "code": "<b>1</b>"}], "failed", "bad_answer"),
    ([{**TAKEN, "id": "../../api"}], "failed", "bad_answer"),
    ([TAKEN, {**APPROVED, "node_id": "../x"}], "failed", "bad_answer"),
    ([None], "failed", "too_many"),
    ([TAKEN, APPROVED], None, None),
])
def test_asking_to_join(world: _World, monkeypatch, answers, state, reason) -> None:
    world.answers = [httpx.Response(429, json={"reason": "too_many"}) if answer is None else httpx.Response(200, json=answer) for answer in answers]

    async def pair(**given):
        assert (given["pairing_token"], given["node_id"], given["guest"]) == ("pair-token", "laptop", True)
        save_paired_credentials(given["local_root"], {"worker_token": "tok", "hmac_secret": "mac"})
        return SimpleNamespace(node_id=given["node_id"])

    monkeypatch.setattr(joined, "pair_with_broker", pair)

    async def run() -> None:
        hosts = world.hosts()
        await hosts.start()
        hosts.ask(world.peer)
        with pytest.raises(JoinError, match="asking"):
            hosts.ask(world.peer)
        if state is None:
            await _until(lambda: hosts.hosts() and _state(hosts) == "connected")
            assert hosts.asking() is None and hosts.hosts()[0]["name"] == "desk top"
            with pytest.raises(JoinError, match="already_joined"):
                hosts.ask(world.peer)
        else:
            await _until(lambda: hosts.asking()["state"] == state)
            assert hosts.asking()["reason"] == reason and hosts.hosts() == []
            assert not world.root.exists()
        await hosts.stop()

    asyncio.run(run())


def test_a_device_of_somebody_else_is_never_asked(world: _World) -> None:
    world.peer.same_user = False
    with pytest.raises(JoinError, match="other_user"):
        world.hosts().ask(world.peer)
    assert world.sent == []


def test_an_answer_without_end_is_cut_off() -> None:
    async def run() -> None:
        async def serve(reader, writer) -> None:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100000000\r\n\r\n" + b"x" * 200_000)
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        hosts = JoinedHosts(SimpleNamespace(data_dir="."), None, embedded=None, on_change=lambda: None)
        with pytest.raises(httpx.HTTPError):
            await hosts._call("GET", f"http://127.0.0.1:{port}/")
        server.close()

    asyncio.run(run())


# --- the rest of this server ------------------------------------------------------------------------------------------


def test_work_for_others_counts_before_quitting_and_is_held_with_the_rest() -> None:
    app, held = FastAPI(), []
    jobs = SimpleNamespace(running=lambda: 0)
    app.state.land_jobs = app.state.upstream_jobs = jobs
    idle = {"winding_down": False, "tasks": 0, "planning": 0, "other": 0, "busy": False}
    app.state.joined = SimpleNamespace(work=lambda: {"tasks": 1, "planning": 0, "other": 0}, hold=held.append)
    register_live_app_routes(app, sched=SimpleNamespace(
        work_under_way=lambda: dict(idle), wind_down=lambda on: None, config=SimpleNamespace(data_dir=Path("."))))
    client = TestClient(app)
    state = client.get("/api/live/app").json()
    assert state["busy"] and state["tasks"] == 1
    client.post("/api/live/app/winding-down", json={"on": True})
    assert held == [True]


def test_a_push_goes_to_the_brokers_present_address(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()

    for name in ("old", "new"):
        git("init", "--bare", str(tmp_path / name))
    git("clone", str(tmp_path / "old"), str(tmp_path / "work"))
    (tmp_path / "work" / "a.txt").write_text("a")
    manager = WorktreeManager(tmp_path / "repos", tmp_path / "wt")
    head, _ = manager.commit_and_push(
        wt_path=tmp_path / "work", branch="agent/x", task_id="t", agent_id="a", title="x", remote_url=str(tmp_path / "new"))
    assert git("-C", str(tmp_path / "new"), "rev-parse", "agent/x") == head
    # Only an address that really changed touches the repository's remote.
    workspace = GitWorkspace(WorkerConfig(local_root=tmp_path / "w", broker_url="http://a"), lambda: "")
    prepared = PreparedWorktree(tmp_path, "agent/x", {}, remote=("http://a", "/git/demo.git"))
    assert workspace._moved_remote(prepared) is None
    workspace.config.broker_url = "http://b"
    assert workspace._moved_remote(prepared) == "http://b/git/demo.git"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_paired_credentials_are_for_their_owner_only(tmp_path: Path) -> None:
    (tmp_path / "node_credentials.tmp").write_text("left by an older version")
    path = save_paired_credentials(tmp_path, {"worker_token": "t", "hmac_secret": "h"})
    assert path.stat().st_mode & 0o077 == 0
