"""F70: the Env lock, from the Broker's queue to the `exec_on_env` tool. Lease expiry is in test_invariants.py."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from ma_brain.handoff_policy import build_compact_snapshot
from ma_broker.server import create_broker_app
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_studio.policy_compiler import compile_topology_policy
from ma_worker import env_mcp, env_remote
from ma_worker.env_lock import EnvLockClient, env_lock, env_lock_client, run_with_env_lock, write_env_lock_context
from tests.helpers import NO_GAPS, mock_executor, sample_project_cfg, sample_studio_state, sample_task

AGENT = "agent-a"
ENV = {"id": "env-1", "name": "bench", "env_type": "local", "worker_node_id": "node-1", "permission": "exec"}


def _policy(**env_fields) -> dict:
    env = {**ENV, **env_fields}
    return {"envs": {"env-1": env}, "agent_envs": {AGENT: [env]}}


@pytest.fixture(autouse=True)
def _clear_ma_agent_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MA_AGENT_ID", raising=False)


@pytest.fixture
def broker(tmp_path: Path):
    app = create_broker_app(BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True))
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    sched.set_topology_policy(project_id="demo", policy=_policy())
    sched.register_worker({
        "schema_version": "1.0", "node_id": "node-1", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [mock_executor(AGENT)],
    })
    run_id = sched.create_or_update_run(project_id="demo", goal="g")["run_id"]
    tasks = [sample_task(project_id="demo", run_id=run_id, task_id=t, title=f"Task {t}", target_agent=AGENT) for t in ("t1", "t2", "t3")]
    sched.submit_task_dag(project_id="demo", run_id=run_id, tasks=tasks)
    leases = {c["task_spec"]["task_id"]: c["lease_id"] for c in sched.claim_tasks(node_id="node-1", executor_ids=[AGENT], max_items=3)}
    assert set(leases) == {"t1", "t2", "t3"}

    def ask(task_id: str, mode: str = "shared", *, hold: str = "", now: float | None = None) -> dict:
        return sched.acquire_env_lock(
            hold_id=hold or task_id, env_id="env-1", mode=mode, task_id=task_id, lease_id=leases[task_id], now_ts=now,
        )

    def client(task_id: str, **fields) -> EnvLockClient:
        path = write_env_lock_context(tmp_path / "worker", task_id=task_id, lease_id=leases[task_id], hmac_secret="dev-hmac-secret")
        found = env_lock_client(path, "http://broker")
        found.transport = httpx.ASGITransport(app=app)
        for name, value in fields.items():
            setattr(found, name, value)
        return found

    def release(task_id: str) -> None:
        sched.release_env_lock(hold_id=task_id, lease_id=leases[task_id])

    def rows() -> list[tuple[str, str, str]]:
        return [(r["task_id"], r["mode"], r["state"]) for r in sched.storage.query_all("SELECT * FROM env_locks ORDER BY seq")]

    yield SimpleNamespace(app=app, sched=sched, leases=leases, ask=ask, client=client, release=release, rows=rows, root=tmp_path)
    sched.storage.close()


@pytest.fixture
def tool(broker, monkeypatch):
    """`exec_on_env` of task t1's `ma-env`, reaching the Broker in process; the command itself is `tool.run`."""
    fake = broker.client("t1", clock=lambda: fake_now[0])
    fake_now = [0.0]

    async def sleep(seconds: float) -> None:
        fake_now[0] += seconds
        await asyncio.sleep(0)

    fake.sleep = sleep
    monkeypatch.setattr(env_mcp, "env_lock_client", lambda *_args: fake)
    state = SimpleNamespace(run=lambda: {"ok": True}, ran=0, client=fake)

    def execute(*_args, **_kwargs):
        state.ran += 1
        return state.run()

    monkeypatch.setattr(env_mcp, "execute_on_env_from_worker", execute)

    def call(node_id: str = "node-1", env: dict | None = None, **arguments) -> dict:
        policy = broker.root / "env_policy.json"
        policy.write_text(json.dumps({"node_id": node_id, "broker_url": "http://broker", **_policy(**(env or {}))}), encoding="utf-8")
        server = env_mcp.create_env_mcp_server(policy, default_agent_id=AGENT)
        result = asyncio.run(server.call_tool("exec_on_env", {"env_id": "env-1", "command": "true", **arguments}))
        return result.structured_content

    state.call = call
    return state


# --- the queue ---------------------------------------------------------------------------------------------------


def test_a_brains_snapshot_says_who_could_take_work_now_and_where_a_command_runs(broker):
    sched = broker.sched
    token = sched.create_brain("planner", "Planner", ["demo"])
    targets = [AGENT, "free-1", "paused-1", "down-1", "gone-1"]
    sched.set_topology_policy(project_id="demo", policy={
        **_policy(), "brain_dispatch": {"planner": targets},
        "envs": {"env-1": ENV, "env-2": {**ENV, "id": "env-2"}},
    })
    sched.register_worker({
        "schema_version": "1.0", "node_id": "node-1", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": agent, "executor_type": "mock", "adapter_mode": "cli_exec", "health_detail": "",
            "permission_gaps": NO_GAPS,
            "health": "OFFLINE" if agent == "down-1" else "READY", "capabilities": [], "current_load": 0,
            "max_concurrency": 3,  # the fixture's three tasks hold every slot of AGENT
        } for agent in targets[:-1]],
    })
    with sched.storage.transaction() as conn:
        conn.execute(
            "INSERT INTO executor_recovery (node_id, agent_id, paused_at, paused_reason)"
            " VALUES ('node-1', 'paused-1', ?, 'x')", (utc_now_iso(),),
        )
    broker.ask("t1")
    broker.ask("t2", "exclusive")

    snapshot = TestClient(broker.app).get(
        "/api/v1/brain/projects/demo/snapshot", headers={"Authorization": f"Bearer {token}"},
    )
    seen = build_compact_snapshot(snapshot.json())  # what the Brain's tool returns
    assert seen["agents_now"] == {
        AGENT: "busy", "free-1": "free", "paused-1": "paused", "down-1": "offline", "gone-1": "offline",
    }
    assert seen["env_running"] == {"env-1": {"tasks": ["t1"], "waiting": 1}}, "env-2 has no command running"
    assert "agents_now" not in sched.get_project_snapshot("demo"), "the operator's view is not a Brain's"


def test_shared_calls_run_side_by_side(broker):
    assert broker.ask("t1")["granted"] and broker.ask("t2")["granted"]


def test_an_exclusive_call_waits_for_everyone_and_then_keeps_everyone_off(broker):
    broker.ask("t1")
    assert not broker.ask("t2", "exclusive")["granted"]
    broker.release("t1")
    assert broker.ask("t2", "exclusive")["granted"]
    assert not broker.ask("t1")["granted"]
    assert not broker.ask("t3", "exclusive")["granted"]


def test_later_shared_calls_do_not_overtake_a_waiting_exclusive_one(broker):
    broker.ask("t1")
    broker.ask("t2", "exclusive")
    late = broker.ask("t3")
    assert not late["granted"]
    assert [(b["task_id"], b["state"]) for b in late["blocked_by"]] == [("t2", "WAITING")]


def test_a_waiter_that_stops_polling_leaves_the_queue(broker):
    now = time.time()
    broker.ask("t1", now=now)
    broker.ask("t2", "exclusive", now=now)
    assert not broker.ask("t3", now=now + 10)["granted"]
    assert broker.ask("t3", now=now + 31)["granted"]


def test_an_exclusive_only_env_makes_every_call_exclusive(broker):
    broker.sched.set_topology_policy(project_id="demo", policy=_policy(exclusive_only=True))
    assert broker.ask("t1")["mode"] == "exclusive"
    assert not broker.ask("t2")["granted"]


# --- the routes --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("change", "status"), [({"token": "0" * 64}, 401), ({"env_id": "env-2"}, 403)])
def test_the_routes_need_the_leases_own_token_and_an_env_its_agent_may_use(broker, change, status):
    client = broker.client("t1")
    body = {"task_id": "t1", "lease_id": client.lease_id, "token": client.token, "hold_id": "h", "env_id": "env-1", **change}

    async def post() -> int:
        async with httpx.AsyncClient(transport=client.transport, base_url="http://broker") as http:
            return (await http.post("/api/v1/worker/env-locks/acquire", json=body)).status_code

    assert asyncio.run(post()) == status
    assert broker.rows() == []


# --- the tool ----------------------------------------------------------------------------------------------------


def test_the_wait_is_bounded_and_the_busy_answer_names_the_holder(broker, tool):
    broker.ask("t2", "exclusive")
    answer = tool.call(wait_sec=12)
    assert (answer["ok"], answer["busy"], tool.ran) == (False, True, 0)
    (blocker,) = answer["blocked_by"]
    assert (blocker["task_id"], blocker["agent_id"], blocker["mode"], blocker["state"]) == ("t2", AGENT, "exclusive", "HELD")
    assert "waiting 12s" in answer["error"] and "held by task t2" in answer["error"]
    assert broker.rows() == [("t2", "exclusive", "HELD")], "the caller left the queue"


@pytest.mark.parametrize(("arguments", "env", "mode"), [
    ({}, {}, "shared"), ({"exclusive": True}, {}, "exclusive"), ({}, {"exclusive_only": True}, "exclusive"),
])
def test_the_lock_is_held_while_the_command_runs_and_released_when_it_fails(broker, tool, arguments, env, mode):
    seen = []

    def run():
        seen.extend(broker.rows())
        return {"ok": False, "exit_code": 1}

    tool.run = run
    answer = tool.call(env=env, **arguments)
    assert (answer["exit_code"], answer["env_lock"]["mode"]) == (1, mode)
    assert seen == [("t1", mode, "HELD")]
    assert broker.rows() == []


def test_a_relayed_command_holds_the_same_lock(broker, tool, monkeypatch):
    seen = []

    async def relay(*_args, **_kwargs):
        seen.extend(broker.rows())
        return {"ok": True, "executed_via": "node-1"}

    monkeypatch.setattr(env_mcp, "_relay_env_request", relay)
    assert tool.call(node_id="node-2", exclusive=True)["ok"]
    assert seen == [("t1", "exclusive", "HELD")]
    assert (broker.rows(), tool.ran) == ([], 0)


def test_without_an_answer_from_the_broker_the_command_is_not_run(tool):
    def refuse(request):
        raise httpx.ConnectError("down")

    tool.client.transport = httpx.MockTransport(refuse)
    answer = tool.call()
    assert not answer["ok"] and "Broker unreachable" in answer["error"]
    assert tool.ran == 0


def test_outside_a_task_only_an_exclusive_call_is_refused():
    async def work():
        return {"ok": True}

    assert asyncio.run(run_with_env_lock(None, "env-1", work))["ok"]
    assert not asyncio.run(run_with_env_lock(None, "env-1", work, exclusive=True))["ok"]


# --- the client --------------------------------------------------------------------------------------------------


def test_a_hold_is_released_when_the_body_raises(broker):
    async def scenario():
        with pytest.raises(RuntimeError):
            async with env_lock(broker.client("t1"), "env-1"):
                raise RuntimeError("boom")

    asyncio.run(scenario())
    assert broker.rows() == []


def test_a_held_lock_is_heartbeated(broker):
    async def scenario():
        beat = asyncio.Event()
        client = broker.client("t1")
        real = client.heartbeat
        slept = []

        async def sleep(seconds):
            slept.append(seconds)
            await asyncio.sleep(0)

        async def heartbeat(hold_id):
            answer = await real(hold_id)
            beat.set()
            return answer

        client.sleep, client.heartbeat = sleep, heartbeat
        async with env_lock(client, "env-1") as hold:
            with broker.sched.storage.transaction() as conn:
                conn.execute("UPDATE env_locks SET expires_at = ?", (time.time() + 5,))
            beat.clear()
            await asyncio.wait_for(beat.wait(), 10)
            (row,) = broker.sched.storage.query_all("SELECT expires_at FROM env_locks")
            assert row["expires_at"] > time.time() + 60
            assert slept[0] == 20.0 and not hold.lost

    asyncio.run(scenario())


def test_a_short_broker_outage_keeps_a_waiting_call_waiting(broker):
    broker.ask("t2", "exclusive")

    async def scenario():
        client = broker.client("t1")
        real = client.transport
        polls = []

        async def sleep(_seconds):
            polls.append(None)
            if len(polls) == 1:
                client.transport = httpx.MockTransport(lambda request: httpx.Response(503))
            elif len(polls) == 2:
                client.transport = real
                broker.release("t2")
            await asyncio.sleep(0)

        client.sleep = sleep
        async with env_lock(client, "env-1"):
            assert broker.rows() == [("t1", "shared", "HELD")]

    asyncio.run(scenario())


def test_a_cancelled_call_leaves_the_queue_but_keeps_its_hold_until_a_running_command_ends(broker):
    async def scenario():
        async def cancel(call):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call

        async def settle(expected):
            async with asyncio.timeout(10):
                while broker.rows() != expected:
                    await asyncio.sleep(0.005)

        started, finish, interrupted = asyncio.Event(), asyncio.Event(), []

        async def work():
            started.set()
            try:
                await finish.wait()
            except asyncio.CancelledError:
                interrupted.append(True)
                raise
            return {"ok": True}

        running = asyncio.create_task(run_with_env_lock(broker.client("t1"), "env-1", work, exclusive=True))
        await started.wait()
        waiting = asyncio.create_task(run_with_env_lock(broker.client("t2"), "env-1", work))
        await settle([("t1", "exclusive", "HELD"), ("t2", "shared", "WAITING")])
        await cancel(waiting)
        await settle([("t1", "exclusive", "HELD")])
        await cancel(running)
        for _ in range(5):
            await asyncio.sleep(0)
        assert not interrupted
        assert broker.rows() == [("t1", "exclusive", "HELD")]
        assert not broker.ask("t3")["granted"]
        broker.release("t3")
        finish.set()
        await settle([])

    asyncio.run(scenario())


# --- what the operator sees --------------------------------------------------------------------------------------


def test_a_waiting_task_says_which_env_it_waits_for_and_is_not_called_stalled(broker):
    silent = {"started_at": "2020-01-01T00:00:00Z", "last_output_at": "2020-01-01T00:00:00Z"}
    for task_id in ("t1", "t2", "t3"):
        broker.sched.heartbeat_task(task_id=task_id, lease_id=broker.leases[task_id], progress=silent)
    broker.ask("t1", "exclusive")
    broker.ask("t2")
    progress = broker.sched.active_task_progress(project_id="demo")
    assert {k: progress["t2"]["env_wait"][k] for k in ("env_id", "mode")} == {"env_id": "env-1", "mode": "shared"}
    assert "env_wait" not in progress["t1"]
    assert [progress[t]["stalled"] for t in ("t1", "t2", "t3")] == [False, False, True]


def test_the_card_setting_reaches_the_policy_and_the_snapshot_shows_the_lock(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "b"), auto_seed_project=False)
    state = sample_studio_state()
    for env in state["inventory"]["envs"]:
        env["exclusive_only"] = env["id"] == "env-local-win"
    envs = compile_topology_policy(state, "canvas-main")["envs"]
    assert {env_id for env_id, env in envs.items() if env["exclusive_only"]} == {"env-local-win"}

    held = {"env-1": {"holders": [], "waiting": []}}
    app.state.scheduler.env_lock_view = lambda: held
    assert TestClient(app).get("/api/live/snapshot").json()["env_locks"] == held


def test_a_command_may_run_long_enough_for_a_benchmark_under_one_hold(monkeypatch):
    limits = []

    def run(*_args, timeout, **_kwargs):
        limits.append(timeout)
        return env_remote.Outcome(returncode=0, stdout="", stderr="", duration_ms=1)

    monkeypatch.setattr(env_remote, "run_direct", run)
    for asked in (1200, 99999):
        assert env_mcp.execute_on_env_from_worker(ENV, "bench", timeout_sec=asked)["ok"]
    assert limits == [1200, 1800]


def test_attempt_no_in_lock_context_is_optional_and_not_sent_to_broker(tmp_path: Path):
    sent_bodies: list[dict] = []

    def capture(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"granted": True, "mode": "shared", "heartbeat_sec": 20.0})

    signing_key = "dev-hmac" + "-key"
    with_attempt = write_env_lock_context(
        tmp_path, task_id="t1", lease_id="l1", hmac_secret=signing_key, attempt_no=3,
    )
    assert json.loads(with_attempt.read_text(encoding="utf-8"))["attempt_no"] == 3

    without_attempt = write_env_lock_context(
        tmp_path, task_id="t1", lease_id="l2", hmac_secret=signing_key,
    )
    assert "attempt_no" not in json.loads(without_attempt.read_text(encoding="utf-8"))

    for ctx_path in (with_attempt, without_attempt):
        client = env_lock_client(ctx_path, "http://broker")
        assert client is not None
        client.transport = httpx.MockTransport(capture)
        asyncio.run(client.acquire("h1", "env-1", "shared"))

    assert len(sent_bodies) == 2
    for body in sent_bodies:
        assert set(body) == {"task_id", "lease_id", "token", "hold_id", "env_id", "mode"}
        assert "attempt_no" not in body
