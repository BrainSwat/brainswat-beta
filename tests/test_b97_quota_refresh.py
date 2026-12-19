from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from functools import partial

import httpx
import pytest

from ma_brain import mcp_server
from ma_brain.handoff_policy import _compact_quota
from ma_broker.scheduling import brain_turns
from ma_broker.storage import BrokerStorage
from ma_core.config import utc_now_iso
from ma_worker.adapters import account, codex_adapter
from ma_worker.win_job import spawn_managed_process
from test_brains import PROJECT, REMOTE, anyio_backend, broker, create_brain  # noqa: F401


BRAIN = "planner"
BRAIN_NODE = "brain-node"
WINDOWS = [
    {"name": "5h", "remaining_percent": 87, "resets_at": "2026-12-12T10:05:00Z"},
    {"name": "weekly", "remaining_percent": 59, "resets_at": "2026-12-19T10:00:00Z"},
]


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [None, "rpc_error", "timeout", "invalid"])
async def test_codex_account_uses_stdio_or_falls_back(tmp_path, monkeypatch, failure):
    script = tmp_path / "fake_codex.py"
    response = {"id": 2, "result": {"rateLimits": {
        key: {"usedPercent": 100 - window["remaining_percent"], "windowDurationMins": minutes,
              "resetsAt": int(datetime.fromisoformat(window["resets_at"]).timestamp())}
        for key, minutes, window in zip(("primary", "secondary"), (300, 10080), WINDOWS)
    }}}
    script.write_text(f"""
import json
import sys
import time

if sys.argv[1:] == ["login", "status"]:
    print("Logged in using ChatGPT", file=sys.stderr)
    sys.exit(0)
assert sys.argv[1:] == ["app-server"]
req = json.loads(sys.stdin.readline())
assert req["method"] == "initialize"
assert req["params"]["clientInfo"]["name"]
assert req["params"]["capabilities"]["experimentalApi"]
print(json.dumps({{"id": req["id"], "result": {{}}}}), flush=True)
notification = json.loads(sys.stdin.readline())
assert notification["method"] == "initialized" and "id" not in notification
req = json.loads(sys.stdin.readline())
assert req["method"] == "account/rateLimits/read"
print(json.dumps({{"method": "account/rateLimits/updated", "params": {{}}}}), flush=True)
failure = {failure!r}
if failure == "rpc_error":
    print(json.dumps({{"id": req["id"], "error": {{"code": -32601, "message": "not available"}}}}), flush=True)
elif failure == "invalid":
    print("not JSON", flush=True)
elif not failure:
    response = {response!r}
    response["id"] = req["id"]
    print(json.dumps(response), flush=True)
time.sleep(60)
""", encoding="utf-8")
    launched = []

    async def run_fake(command, **kwargs):
        proc = await spawn_managed_process([sys.executable, str(script), *command[1:]], **kwargs)
        launched.append((command[1:], proc))
        return proc

    monkeypatch.setattr(codex_adapter, "spawn_managed_process", run_fake)
    monkeypatch.setattr(account, "spawn_managed_process", run_fake)
    if failure == "timeout":
        monkeypatch.setattr(codex_adapter, "APP_SERVER_QUOTA_TIMEOUT_SEC", 0.3)

    sessions = tmp_path / "sessions" / "2026" / "12" / "12"
    sessions.mkdir(parents=True)
    monkeypatch.setattr(codex_adapter, "_codex_sessions_dir", lambda: tmp_path / "sessions")
    newest = sessions / "newest.jsonl"
    newest.write_text('{"type":"turn_context"}\n', encoding="utf-8")
    old = sessions / "old.jsonl"
    old.write_text(json.dumps({
        "type": "event_msg", "timestamp": "2026-12-12T01:00:00Z",
        "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": 50, "window_minutes": 300, "resets_at": 0},
        }},
    }), encoding="utf-8")
    os.utime(old, (1000, 1000))

    before = datetime.fromisoformat(utc_now_iso())
    result = await codex_adapter.CodexCliAdapter(codex_bin=sys.executable).probe_account()
    assert result["auth_mode"] == "subscription"
    assert all(proc.proc.returncode is not None for _, proc in launched)
    if failure:
        assert [args for args, _ in launched] == [["app-server"], ["login", "status"]]
        assert result["source"] == "codex rollout"
        assert result["windows"] == [{"name": "5h", "remaining_percent": 50, "resets_at": "1970-01-01T00:00:00Z"}]
        assert result["observed_at"] == "2026-12-12T01:00:00Z"
    else:
        assert [args for args, _ in launched] == [["app-server"]]
        assert result["source"] == "codex app-server"
        assert result["windows"] == WINDOWS
        assert result["observed_at"] == result["checked_at"]
        assert before <= datetime.fromisoformat(result["observed_at"]) <= datetime.fromisoformat(utc_now_iso())


def _register(sched, node_id, *executors):
    sched.register_worker({
        "schema_version": "1.0", "node_id": node_id, "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0, **executor,
        } for executor in executors],
    })


def _report_refresh(sched, diag_id, node_id, result):
    sched.record_diagnostic_result(
        diag_id=diag_id, result={"status": "PASSED", "account": result}, reporting_node_id=node_id,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("wake, times_out", [("planning", False), ("message", True)])
async def test_managed_turn_waits_for_dispatchable_executors(broker, tmp_path, monkeypatch, wake, times_out):
    app, studio, _, operator = broker
    sched = app.state.scheduler
    await create_brain(studio, operator, BRAIN, [PROJECT])
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["fresh", "stale", "recheck", "offline"]}})
    _register(sched, BRAIN_NODE, {"agent_id": BRAIN})
    fresh = account.account_result("codex app-server", "subscription", observed_at=utc_now_iso())
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    cached = account.account_result("codex rollout", "subscription", observed_at=old)
    _register(sched, "worker-a", {"agent_id": "fresh", "account": fresh}, {"agent_id": "stale", "account": cached})
    _register(sched, "worker-b", {"agent_id": "recheck"}, {"agent_id": "unrelated"})
    _register(sched, "worker-c", {"agent_id": "offline"})
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE worker_nodes SET last_seen_at = 0 WHERE node_id = 'worker-c'")
    sched.set_brain_managed(BRAIN, enabled=True, workdir=str(tmp_path))

    if times_out:
        monkeypatch.setattr(brain_turns, "BRAIN_QUOTA_REFRESH_TIMEOUT_SEC", 0.5)
    if wake == "planning":
        sched.create_or_update_run(project_id=PROJECT, goal="plan quota routing", planning_brain_id=BRAIN)
    else:
        sched.post_operator_message(BRAIN, PROJECT, "Check the run")

    turn_queue = sched.worker_queue(BRAIN_NODE)
    assert sched.get_worker_runtime_config(BRAIN_NODE)["pending_diagnostics"] == []
    (stale,) = sched.get_worker_runtime_config("worker-a")["pending_diagnostics"]
    (recheck,) = sched.get_worker_runtime_config("worker-b")["pending_diagnostics"]
    assert {diag["payload"]["agent_id"] for diag in (stale, recheck)} == {"stale", "recheck"}
    assert {diag["kind"] for diag in (stale, recheck)} == {"refresh_account"}
    assert sched.list_node_diagnostics("worker-c") == []
    assert sched.schedule_brain_turns() == []

    _report_refresh(sched, stale["diag_id"], "worker-a", fresh)
    assert sched.schedule_brain_turns() == []
    if not times_out:
        _report_refresh(sched, recheck["diag_id"], "worker-b", fresh)
    signal = await asyncio.wait_for(turn_queue.get(), timeout=2)
    assert signal["kind"] == "brain_turn"
    (turn,) = sched.get_worker_runtime_config(BRAIN_NODE)["pending_diagnostics"]
    assert signal["diag_id"] == turn["diag_id"]
    if times_out:
        assert sched.get_diagnostic(recheck["diag_id"])["status"] == "RUNNING"
        _report_refresh(sched, recheck["diag_id"], "worker-b", fresh)
    worker_b = next(worker for worker in sched.list_workers() if worker["node_id"] == "worker-b")
    assert worker_b["executors"][0]["account"] == fresh


def test_compact_quota_uses_observation_and_marks_expired_window():
    now = datetime.fromisoformat("2026-12-12T12:04:00Z")
    result = account.account_result(
        "codex rollout", "subscription", windows=WINDOWS,
        observed_at="2026-12-12T13:03:00+01:00", checked_at="2026-12-12T12:04:00Z",
    )
    assert _compact_quota(result, now) == (
        "subscription min 59% (weekly, resets 12-19). 5h reset, unconfirmed (observed 12:03Z)"
    )


@pytest.mark.anyio
async def test_list_workers_tool_refreshes_over_brain_rpc_and_limits_repeats(broker, monkeypatch):
    app, studio, _, operator = broker
    sched = app.state.scheduler
    token = await create_brain(studio, operator, BRAIN, [PROJECT])
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["exec"]}})
    _register(sched, "worker-a", {"agent_id": "exec", "account": account.account_result("cache", "subscription")})
    queue = sched.worker_queue("worker-a")
    client_factory = partial(httpx.AsyncClient, transport=httpx.ASGITransport(app=app, client=REMOTE))
    monkeypatch.setattr(mcp_server.httpx, "AsyncClient", client_factory)
    mcp = mcp_server.create_mcp_server(mcp_server.BrokerBrainClient(token=token))
    before = await mcp.list_tools()

    pending = asyncio.create_task(mcp.call_tool("list_workers", {"refresh_quota": True}))
    try:
        signal = await asyncio.wait_for(queue.get(), timeout=2)
        assert signal["kind"] == "refresh_account"
        assert not pending.done()
        observed = utc_now_iso()
        reset = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        refreshed = account.account_result(
            "codex app-server", "subscription", observed_at=observed,
            windows=[{"name": "5h", "remaining_percent": 71, "resets_at": reset}],
        )
        _report_refresh(sched, signal["diag_id"], "worker-a", refreshed)
        first = (await asyncio.wait_for(pending, timeout=2)).structured_content
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)

    assert "71%" in first["workers"][0]["executors"][0]["quota"]
    assert "note" not in first
    second = (await mcp.call_tool("list_workers", {"refresh_quota": True})).structured_content
    assert "rate-limited" in second["note"]
    assert second["workers"] == first["workers"]
    capacity = (await mcp.call_tool("get_capacity", {"refresh_quota": True})).structured_content
    assert capacity["note"] == second["note"]
    assert queue.empty()
    assert await mcp.list_tools() == before
    tool = next(tool for tool in before if tool.name == "list_workers")
    assert tool.description == (
        "List worker nodes (`host_os`, `shell`) and executors (Codex/AGY/...) with capabilities, health and load "
        "for routing. `verbose` adds registration and tool-discovery details."
    )
    assert tool.input_schema["properties"]["refresh_quota"]["type"] == "boolean"


@pytest.mark.anyio
async def test_operator_executor_account_label(broker):
    app, studio, _, operator = broker
    sched = app.state.scheduler
    _register(sched, "worker-a", {"agent_id": "ready"})
    with sched.storage.transaction() as conn:
        conn.execute("ALTER TABLE node_executor_configs DROP COLUMN account_label")
    BrokerStorage(sched.storage.db_path).close()
    assert "account_label" in {row["name"] for row in sched.storage.query_all("PRAGMA table_info(node_executor_configs)")}

    path = "/api/live/nodes/worker-a/executors"
    cfg = {"agent_id": "ready", "executor_type": "codex"}
    for invalid in ("a" * 65, "a\nb", "<bad>", 123):
        response = await studio.post(path, headers=operator, json={**cfg, "account_label": invalid})
        assert response.status_code == 400
    for changes, expected in [
        ({"account_label": "  工作 1  "}, "工作 1"),
        ({"reasoning_effort": "high"}, "工作 1"),
        ({"account_label": "personal"}, "personal"),
        ({"account_label": "  "}, None),
    ]:
        response = await studio.post(path, headers=operator, json={**cfg, **changes})
        assert response.status_code == 200, response.text
        assert response.json()["executor"].get("account_label") == expected
        assert sched.list_nodes_overview()[0]["configured_executors"][0].get("account_label") == expected
        assert "account_label" not in sched.get_worker_runtime_config("worker-a")["executors"][0]


@pytest.mark.anyio
async def test_get_capacity_reports_reachable_agents_and_each_window(broker, monkeypatch):
    app, studio, _, operator = broker
    sched = app.state.scheduler
    token = await create_brain(studio, operator, BRAIN, [PROJECT])
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["ready", "empty", "unknown", "away"]}})
    now = datetime.now(timezone.utc).replace(microsecond=0)
    observed = (now - timedelta(minutes=16)).isoformat().replace("+00:00", "Z")
    soon = (now + timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
    later = (now + timedelta(days=5)).isoformat().replace("+00:00", "Z")
    windows = [
        {"name": "5h", "remaining_percent": 87, "resets_at": soon},
        {"name": "weekly", "remaining_percent": 3, "resets_at": later},
    ]
    ready = account.account_result("cache", "subscription", windows=windows, observed_at=observed)
    empty = account.account_result("cache", "subscription", windows=[{**windows[0], "remaining_percent": 0}])
    _register(sched, "worker-a", {"agent_id": "ready", "account": ready}, {"agent_id": "empty", "account": empty},
              {"agent_id": "unknown"}, {"agent_id": "unrelated"}, {"agent_id": "away", "health": "OFFLINE"})
    sched.upsert_node_executor("worker-a", {"agent_id": "ready", "executor_type": "codex", "account_label": "work"})
    client_factory = partial(httpx.AsyncClient, transport=httpx.ASGITransport(app=app, client=REMOTE))
    monkeypatch.setattr(mcp_server.httpx, "AsyncClient", client_factory)
    mcp = mcp_server.create_mcp_server(mcp_server.BrokerBrainClient(token=token))
    result = (await mcp.call_tool("get_capacity", {})).structured_content
    agents = {agent["agent_id"]: agent for agent in result["agents"]}
    assert set(agents) == {"ready", "empty", "unknown", "away"}
    assert agents["ready"]["account_label"] == "work"
    assert "account_label" not in agents["empty"]
    assert agents["ready"]["claimable"] and agents["ready"]["stale"]
    assert agents["ready"]["observed_at"] == observed
    assert len(agents["ready"]["windows"]) == 2
    for window, expected in zip(agents["ready"]["windows"], windows):
        assert window.pop("reset_in").endswith("m")
        assert window == expected
    assert not agents["empty"]["claimable"]
    assert agents["empty"]["reason"] == "quota" and agents["empty"]["resets_at"] == soon
    assert agents["unknown"]["quota"] == "unknown"
    assert agents["away"]["reason"] == "agent_offline"

    with sched.storage.transaction() as conn:
        conn.execute(
            "INSERT INTO executor_recovery (node_id, agent_id, paused_at, paused_reason) VALUES (?, ?, ?, ?)",
            ("worker-a", "ready", now.timestamp(), "login required"),
        )
    local = mcp_server.create_mcp_server(mcp_server.BrokerBrainClient(scheduler=sched, token=token))
    verbose = (await local.call_tool("get_capacity", {"verbose": True})).structured_content
    local_agents = {agent["agent_id"]: agent for agent in verbose["agents"]}
    assert local_agents.keys() == agents.keys()
    assert local_agents["ready"]["account_label"] == "work"
    assert local_agents["ready"]["reason"] == "paused: login required"
    assert not local_agents["ready"]["claimable"]
