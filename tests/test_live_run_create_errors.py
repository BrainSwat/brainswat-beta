"""B56: Studio run creation refuses bad tasks with the reason and leaves no empty run behind."""

from __future__ import annotations

import httpx
import pytest

from helpers import sample_project_cfg, sample_task
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app

PROJECT = "b56"
WORKER = "local-mock-1"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, anyio_backend):
    cfg = BrokerConfig(data_dir=tmp_path, network_mode="lan", allow_loopback_dev=True)
    app = create_unified_app(cfg, auto_seed_project=False)
    scheduler = app.state.scheduler
    scheduler.register_project(sample_project_cfg(PROJECT))
    operator = {"Authorization": f"Bearer {app.state.operator_token}"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as client:
            yield scheduler, client, operator
    finally:
        app.state.storage.close()


def _body(run_id: str, *, task_run_id: str | None = None) -> dict:
    task = sample_task(project_id=PROJECT, run_id=task_run_id or run_id, task_id="t-one", title="One task",
                       target_agent=WORKER)
    return {"project_id": PROJECT, "run_id": run_id, "title": "Batch", "tasks": [task]}


def _run_ids(scheduler) -> list[str]:
    return [row["run_id"] for row in scheduler.storage.query_all("SELECT run_id FROM runs")]


@pytest.mark.anyio
async def test_policy_refusal_is_403_with_reason_and_creates_no_run(broker):
    scheduler, client, operator = broker
    scheduler.set_topology_policy(PROJECT, {"agent_access": {WORKER: {"directory_permission": "none"}}})

    response = await client.post("/api/live/runs", headers=operator, json=_body("r-denied"))

    assert response.status_code == 403, response.text
    assert WORKER in response.json()["detail"]
    assert _run_ids(scheduler) == []


@pytest.mark.anyio
async def test_invalid_task_is_400_and_creates_no_run(broker):
    scheduler, client, operator = broker

    response = await client.post("/api/live/runs", headers=operator, json=_body("r-bad", task_run_id="r-other"))

    assert response.status_code == 400, response.text
    assert "mismatch" in response.json()["detail"]
    assert _run_ids(scheduler) == []


@pytest.mark.anyio
async def test_valid_tasks_still_create_the_run_and_leave_the_request_untouched(broker):
    scheduler, client, operator = broker
    body = _body("r-ok")
    sent = [dict(task) for task in body["tasks"]]

    response = await client.post("/api/live/runs", headers=operator, json=body)

    assert response.status_code == 200, response.text
    assert response.json()["dag"]["queued_task_ids"] == ["t-one"]
    assert _run_ids(scheduler) == ["r-ok"]
    assert body["tasks"] == sent
