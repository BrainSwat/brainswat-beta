"""B71: a tailscale_worker agent is reachable when the Broker sees its Worker's heartbeat; it is never TCP-probed."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from helpers import sample_project_cfg
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.messages import use_lang
from ma_core.serve import create_unified_app
from ma_studio import prober


def _agent(endpoint: str = "win-node://win-codex", probe_target: str = "100.100.20.2", **extra) -> dict:
    return {
        "id": "win-codex",
        "agent_id": "win-codex",
        "provider": {"type": "codex"},
        "connector": {"type": "tailscale_worker", "endpoint": endpoint, "probe_target": probe_target},
        **extra,
    }


def _node(node_id: str = "win-node", status: str = "ONLINE", last_seen_at: float | None = None, **extra) -> dict:
    return {"node_id": node_id, "node_status": status, "last_seen_at": last_seen_at, "executors": [], **extra}


@pytest.fixture(autouse=True)
def chinese_studio():
    """These checks read the Chinese texts; a request without the language header gets English (F39)."""
    with use_lang("zh"):
        yield


@pytest.fixture
def no_tcp(monkeypatch):
    calls: list[tuple] = []

    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("tailscale_worker must not be TCP-probed")

    monkeypatch.setattr(prober, "_probe_tcp", forbidden)
    monkeypatch.setattr(prober.socket, "create_connection", forbidden)
    return calls


def test_online_node_is_reachable_with_heartbeat_age(no_tcp):
    res = prober.probe_agent(_agent(), [_node(last_seen_at=time.time() - 12)])
    assert res["state"] == "IDLE"
    assert res["agent_id"] == "win-codex"
    assert "Worker `win-node` 在线" in res["detail"]
    assert "最近心跳 1" in res["detail"] and "秒前" in res["detail"]
    assert no_tcp == []


def test_heartbeat_age_text():
    ok, detail = prober._probe_worker_node(_agent(), [_node(last_seen_at=1000.0)], now_ts=1012.0)
    assert ok and detail == "Worker `win-node` 在线 · 最近心跳 12 秒前"
    ok, detail = prober._probe_worker_node(_agent(), [_node(last_seen_at=1000.0)], now_ts=1000.0 + 600)
    assert ok and detail.endswith("最近心跳 10 分钟前")


def test_offline_node_is_unreachable_with_last_seen(no_tcp):
    seen = 1_700_000_000.0
    ok, detail = prober._probe_worker_node(_agent(), [_node(status="OFFLINE", last_seen_at=seen)], now_ts=seen + 300)
    assert not ok
    assert detail == "Worker `win-node` 离线 · 最后心跳 2023-11-14 22:13:20 UTC（5 分钟前）"

    res = prober.probe_agent(_agent(), [_node(status="OFFLINE", last_seen_at=time.time() - 3600)])
    assert res["state"] == "FAULT"
    assert "离线" in res["detail"] and "最后心跳" in res["detail"]
    assert no_tcp == []


def test_paired_but_never_seen_and_retired_nodes(no_tcp):
    res = prober.probe_agent(_agent(), [_node(status="PAIRED_OFFLINE", last_seen_at=None)])
    assert res["state"] == "FAULT"
    assert res["detail"] == "Worker `win-node` 离线 · 从未收到心跳"

    res = prober.probe_agent(_agent(), [_node(status="RETIRED", last_seen_at=time.time() - 30)])
    assert res["state"] == "FAULT"
    assert "Worker `win-node` 已退役" in res["detail"]


def test_unknown_node_has_a_clear_message(no_tcp):
    res = prober.probe_agent(_agent(), [_node(node_id="other-node", last_seen_at=time.time())])
    assert res["state"] == "FAULT"
    assert res["detail"] == "Broker 中没有 Worker 节点 `win-node`（尚未配对或已移除）"

    res = prober.probe_agent(_agent(endpoint="", probe_target="100.9.9.9"), [])
    assert res["state"] == "FAULT"
    assert "无法确定该执行器所在的 Worker 节点" in res["detail"]

    res = prober.probe_agent(_agent(), None)
    assert res["state"] == "FAULT"
    assert "Worker 节点状态不可用" in res["detail"]
    assert no_tcp == []


def test_node_resolved_from_executor_or_tailscale_ip_without_endpoint(no_tcp):
    now = time.time()
    by_executor = _node(node_id="desk", last_seen_at=now, executors=[{"agent_id": "win-codex"}])
    res = prober.probe_agent(_agent(endpoint="100.100.20.2:8443"), [_node(node_id="x", last_seen_at=now), by_executor])
    assert res["state"] == "IDLE" and "Worker `desk` 在线" in res["detail"]

    by_config = _node(node_id="cfg", last_seen_at=now, configured_executors=[{"agent_id": "win-codex"}])
    assert "`cfg`" in prober.probe_agent(_agent(endpoint=""), [by_config])["detail"]

    by_ip = _node(node_id="ip-node", last_seen_at=now, tailscale_ip="100.100.20.2")
    assert "`ip-node`" in prober.probe_agent(_agent(endpoint=""), [by_ip])["detail"]
    assert no_tcp == []


def test_other_connector_types_still_use_tcp(monkeypatch):
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(prober, "_probe_tcp", lambda target, default_port=80, timeout=0.7: (calls.append((target, default_port)) or (True, "ok")))
    agent = {"id": "mcp", "provider": {"type": "codex"}, "connector": {"type": "http_mcp", "probe_target": "host:9000"}}
    assert prober.probe_agent(agent, [])["state"] == "IDLE"
    agent = {"id": "ssh", "provider": {"type": "codex"}, "connector": {"type": "ssh", "probe_target": "box"}}
    assert prober.probe_agent(agent, [])["state"] == "IDLE"
    assert calls == [("host:9000", 8443), ("box", 22)]


def _register(sched, node_id: str, agent_id: str) -> None:
    sched.register_worker({
        "schema_version": "1.0", "node_id": node_id, "host_os": "windows", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": agent_id, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": [], "max_concurrency": 1, "current_load": 0,
        }],
    })


def test_studio_probe_routes_read_broker_heartbeats(tmp_path, no_tcp):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    try:
        sched = app.state.scheduler
        sched.register_project(sample_project_cfg("demo"))
        _register(sched, "live-node", "live-codex")
        _register(sched, "stale-node", "stale-codex")
        with app.state.storage.transaction() as conn:
            conn.execute("UPDATE worker_nodes SET last_seen_at = ? WHERE node_id = 'stale-node'", (time.time() - 600,))

        def add_agents(state):
            for agent_id, node_id in (("live-codex", "live-node"), ("stale-codex", "stale-node"), ("lost", "gone")):
                state["inventory"]["agents"].append({
                    "id": agent_id, "kind": "agent", "agent_id": agent_id, "name": agent_id,
                    "provider": {"type": "codex"},
                    "connector": {"type": "tailscale_worker", "endpoint": f"{node_id}://{agent_id}", "probe_target": "100.64.0.9"},
                    "base_prompt": "",
                })

        app.state.studio_store.mutate(add_agents)

        async def call():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                single = await client.post("/api/agents/live-codex/probe", headers={"X-BSwat-Lang": "zh"})
                every = await client.post("/api/probe-all")
                return single, every

        single, every = asyncio.run(call())
        assert single.status_code == 200 and every.status_code == 200
        probe = single.json()["probe"]
        assert probe["state"] == "IDLE" and "Worker `live-node` 在线 · 最近心跳" in probe["detail"]

        results = {r["agent_id"]: r for r in every.json()["results"]}
        assert results["live-codex"]["state"] == "IDLE"
        assert results["stale-codex"]["state"] == "FAULT"
        # No language header (an API client): English, whatever the server's own context says.
        assert "Worker `stale-node` offline · last heartbeat" in results["stale-codex"]["detail"]
        assert "10 min ago" in results["stale-codex"]["detail"]
        assert results["lost"]["state"] == "FAULT"
        assert "The Broker has no Worker node `gone`" in results["lost"]["detail"]
        assert no_tcp == []
    finally:
        app.state.storage.close()
