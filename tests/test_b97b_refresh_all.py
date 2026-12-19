from __future__ import annotations

import pytest

from ma_broker.scheduling.nodes import ACCOUNT_REFRESH_COOLDOWN_SEC
from ma_worker.adapters.account import account_result
from test_b97_quota_refresh import _register, _report_refresh
from test_brains import anyio_backend, broker  # noqa: F401


REFRESH_ALL = "/api/live/accounts/refresh-all"


@pytest.mark.anyio
async def test_refresh_all_enqueues_supported_executors_and_reports_skips(broker):
    app, studio, _, operator = broker
    sched = app.state.scheduler
    _register(
        sched, "worker-a", {"agent_id": "cooldown-agent"}, {"agent_id": "codex-agent"},
        {"agent_id": "claude-agent", "executor_type": "claude_code"},
        {"agent_id": "custom-agent", "executor_type": "custom"},
        {"agent_id": "mock-agent", "executor_type": "mock", "adapter_mode": "mock"},
    )
    _register(sched, "worker-b", {"agent_id": "agy-agent", "executor_type": "agy"})
    _register(sched, "worker-offline", {"agent_id": "offline-agent"})
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE worker_nodes SET last_seen_at = 0 WHERE node_id = 'worker-offline'")

    previous = sched.enqueue_account_refresh("cooldown-agent")
    queues = {node_id: sched.worker_queue(node_id) for node_id in ("worker-a", "worker-b", "worker-offline")}
    response = await studio.post(REFRESH_ALL, headers=operator)
    assert response.status_code == 200, response.text
    entries = response.json()["results"]
    by_agent = {entry["agent_id"]: entry for entry in entries}
    assert len(entries) == len(by_agent) == 7
    assert by_agent["cooldown-agent"]["status"] == "rate_limited"
    assert 0 < by_agent["cooldown-agent"]["retry_after"] <= ACCOUNT_REFRESH_COOLDOWN_SEC
    skipped = {
        "claude-agent": ("worker-a", "unsupported"),
        "custom-agent": ("worker-a", "unsupported"),
        "mock-agent": ("worker-a", "unsupported"),
        "offline-agent": ("worker-offline", "offline"),
    }
    for agent_id, (node_id, status) in skipped.items():
        assert by_agent[agent_id] == {"agent_id": agent_id, "node_id": node_id, "status": status}

    targets = {"codex-agent": "worker-a", "agy-agent": "worker-b"}
    for agent_id, node_id in targets.items():
        diag_id = by_agent[agent_id]["diag_id"]
        assert by_agent[agent_id] == {
            "agent_id": agent_id, "node_id": node_id, "status": "queued", "diag_id": diag_id,
        }
        assert queues[node_id].get_nowait() == {"type": "diagnostic.run", "diag_id": diag_id, "kind": "refresh_account"}
        diag = sched.get_diagnostic(diag_id)
        assert (diag["node_id"], diag["agent_id"], diag["status"]) == (node_id, agent_id, "PENDING")
        assert diag["payload"] == {"agent_id": agent_id}

    repeated = await studio.post(REFRESH_ALL, headers=operator)
    assert repeated.status_code == 200, repeated.text
    repeat_entries = repeated.json()["results"]
    assert len(repeat_entries) == len(entries)
    for entry in repeat_entries:
        agent_id = entry["agent_id"]
        if agent_id in targets or agent_id == "cooldown-agent":
            assert 0 < entry["retry_after"] <= ACCOUNT_REFRESH_COOLDOWN_SEC
            assert entry == {
                "agent_id": agent_id, "node_id": by_agent[agent_id]["node_id"],
                "status": "rate_limited", "retry_after": entry["retry_after"],
            }
        else:
            assert entry == by_agent[agent_id]
    assert all(queue.empty() for queue in queues.values())
    assert {diag["diag_id"] for diag in sched.list_node_diagnostics("worker-a")} == {
        previous["diag_id"], by_agent["codex-agent"]["diag_id"],
    }
    assert len(sched.list_node_diagnostics("worker-b")) == 1
    assert sched.list_node_diagnostics("worker-offline") == []

    refreshed = account_result(
        "codex app-server", "subscription", windows=[{"name": "5h", "remaining_percent": 72, "resets_at": None}],
    )
    _report_refresh(sched, by_agent["codex-agent"]["diag_id"], "worker-a", refreshed)
    overview = await studio.get("/api/live/nodes", headers=operator)
    assert overview.status_code == 200, overview.text
    executors = {ex["agent_id"]: ex for node in overview.json()["nodes"] for ex in node["executors"]}
    assert executors["codex-agent"]["account"] == refreshed
    assert {agent_id for agent_id, ex in executors.items() if ex["quota_refresh_supported"]} == {
        "cooldown-agent", "codex-agent", "agy-agent", "offline-agent",
    }


@pytest.mark.anyio
async def test_refresh_all_uses_operator_auth_and_accepts_empty_registration(broker):
    _, studio, _, operator = broker
    assert (await studio.post(REFRESH_ALL)).status_code == 401
    response = await studio.post(REFRESH_ALL, headers=operator)
    assert response.status_code == 200, response.text
    assert response.json() == {"results": []}
