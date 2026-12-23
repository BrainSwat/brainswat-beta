"""B100 ②: the operator, the Brain route and the MCP tool can finish a run whose closing check failed."""

from __future__ import annotations

import httpx
import pytest

from helpers import sample_project_cfg, sample_task
from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app

PROJECT = "demo"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def live(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    scheduler = app.state.scheduler
    scheduler.register_project(sample_project_cfg(PROJECT))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            yield client, scheduler
    finally:
        app.state.storage.close()


def _failed_run(scheduler, run_id: str, *, check: str | None = "FAILED") -> str:
    """A run whose one task merged and whose closing check ended with `check` (the Broker path is in test_invariants)."""
    scheduler.create_or_update_run(project_id=PROJECT, goal="closing", run_id=run_id)
    spec = sample_task(project_id=PROJECT, run_id=run_id, task_id=f"{run_id}-t", title="Closing task")
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[spec])
    now = utc_now_iso()
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE tasks SET status = 'ACCEPTED' WHERE run_id = ?", (run_id,))
        conn.execute("UPDATE runs SET status = 'ACTIVE' WHERE run_id = ?", (run_id,))
        if check:
            conn.execute(
                "INSERT INTO run_checks (check_id, project_id, run_id, status, node_id, diag_id, commit_sha, "
                "deadline_ts, result_json, created_at, finished_at) VALUES (?, ?, ?, ?, 'node-1', NULL, ?, 0, ?, ?, ?)",
                (f"rc-{run_id}", PROJECT, run_id, check, "c" * 40,
                 scheduler.storage.dumps({"status": check, "failed_checks": [{"name": "full", "exit_code": 1}]}),
                 now, now),
            )
    return run_id


async def test_operator_finishes_a_failed_run_from_studio(live):
    client, scheduler = live
    run_id = _failed_run(scheduler, "run-op")
    path = f"/api/live/runs/{run_id}/finish"
    assert (await client.post("/api/live/runs/nope/finish", json={"reason": "x"})).status_code == 404
    assert (await client.post(path, json={})).status_code == 400
    snapshot = (await client.get("/api/live/snapshot", params={"project_id": PROJECT})).json()["snapshot"]
    (run,) = [r for r in snapshot["runs"] if r["run_id"] == run_id]
    assert run["closing_check"]["status"] == "FAILED"
    assert run["closing_check"]["failed_checks"] == [{"name": "full", "exit_code": 1}]

    response = await client.post(path, json={"reason": "Known flaky test"})
    assert response.status_code == 200, response.text
    assert response.json() == {"run_id": run_id, "status": "COMPLETED"}
    assert scheduler.get_run(run_id)["status"] == "COMPLETED"
    view = scheduler.latest_run_checks([run_id])[run_id]
    assert (view["finished_by"], view["reason"]) == ("operator", "Known flaky test")
    assert (await client.post(path, json={"reason": "again"})).status_code == 409


async def test_only_a_failed_check_can_be_finished_this_way(live):
    client, scheduler = live
    for run_id, check in (("run-none", None), ("run-passed", "PASSED"), ("run-error", "ERROR")):
        _failed_run(scheduler, run_id, check=check)
        response = await client.post(f"/api/live/runs/{run_id}/finish", json={"reason": "r"})
        assert response.status_code == 409, (run_id, response.text)


async def test_brain_route_finishes_the_run(live):
    client, scheduler = live
    run_id = _failed_run(scheduler, "run-brain")
    path = f"/api/v1/brain/runs/{run_id}/finish"
    assert (await client.post(path, json={"project_id": PROJECT, "reason": ""})).status_code == 400
    response = await client.post(path, json={"project_id": PROJECT, "reason": "Unrelated failure"})
    assert response.status_code == 200, response.text
    assert scheduler.get_run(run_id)["status"] == "COMPLETED"
    assert (await client.post(path, json={"project_id": PROJECT, "reason": "again"})).status_code == 409


async def test_mcp_finish_run_tool(live):
    _, scheduler = live
    run_id = _failed_run(scheduler, "run-mcp")
    mcp = create_mcp_server(BrokerBrainClient(scheduler=scheduler))
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    assert "run.verification_failed" in (tools["finish_run"].description or "")
    result = await mcp.call_tool("finish_run", {"project_id": PROJECT, "run_id": run_id, "reason": "Unrelated"})
    assert not result.is_error
    assert scheduler.get_run(run_id)["status"] == "COMPLETED"


async def test_closing_check_node_route_sets_clears_and_validates(live):
    """B172: PUT /api/live/projects/{id}/closing-check-node sets, clears, validates, and feeds closing_check cards."""
    client, scheduler = live
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "node-1", "host_os": "linux",
        "reported_at": utc_now_iso(), "executors": [],
    })
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "node-old", "host_os": "linux",
        "reported_at": utc_now_iso(), "executors": [],
    })
    with scheduler.storage.transaction() as conn:
        conn.execute("INSERT INTO node_admin (node_id, retired_at) VALUES ('node-old', ?)", (utc_now_iso(),))

    url = f"/api/live/projects/{PROJECT}/closing-check-node"
    saved = await client.put(url, json={"node_id": "node-1"})
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"project_id": PROJECT, "closing_check_node_id": "node-1"}
    assert scheduler.get_project(PROJECT)["config"]["closing_check_node_id"] == "node-1"

    unknown_en = await client.put(url, json={"node_id": "ghost"})
    unknown_zh = await client.put(url, json={"node_id": "ghost"}, headers={"X-BSwat-Lang": "zh"})
    assert unknown_en.status_code == unknown_zh.status_code == 400
    assert "ghost" in unknown_en.json()["detail"]
    assert "Broker 中没有 Worker 节点 'ghost'" == unknown_zh.json()["detail"]

    retired = await client.put(url, json={"node_id": "node-old"})
    assert retired.status_code == 400
    assert "retired" in retired.json()["detail"]

    bad_type = await client.put(url, json={"node_id": 123})
    assert bad_type.status_code == 400

    cleared = await client.put(url, json={"node_id": ""})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {"project_id": PROJECT, "closing_check_node_id": None}
    assert "closing_check_node_id" not in scheduler.get_project(PROJECT)["config"]

    # Conversation feed carries fallback fields on closing_check cards.
    scheduler.create_brain("b1", "Brain 1", [PROJECT])
    conv = scheduler.create_conversation(project_id=PROJECT, brain_id="b1")
    run = scheduler.start_conversation_run(conv["conversation_id"], goal="test fallback")["run"]
    with scheduler.storage.transaction() as conn:
        scheduler._emit_event(
            conn=conn, event_type="run.verifying", severity="INFO", project_id=PROJECT, run_id=run["run_id"],
            actor_kind="broker", actor_id="scheduler",
            summary="fallback test",
            payload={
                "check_id": "rc-1", "node_id": "node-2", "commit": "a" * 40,
                "preferred_node_id": "node-1", "fallback_reason": "offline",
            },
        )
    cards = scheduler.conversation_feed(conv["conversation_id"])["cards"]
    closing = next(c for c in cards if c["kind"] == "closing_check")
    assert closing["node_id"] == "node-2"
    assert closing["preferred_node_id"] == "node-1"
    assert closing["fallback_reason"] == "offline"
