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
