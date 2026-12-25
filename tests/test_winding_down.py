"""Quitting the desktop application once the work under way is done: nothing new starts, what runs is counted."""

from __future__ import annotations

import threading

import httpx
import pytest

from helpers import NO_GAPS, make_report, sample_project_cfg, sample_task
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app

PROJECT, WORKER, NODE = "shop", "local-mock-1", "node-1"
APP = "/api/live/app"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, anyio_backend):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg(PROJECT))
    sched.register_worker({
        "schema_version": "1.0", "node_id": NODE, "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{"agent_id": WORKER, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
                       "permission_gaps": NO_GAPS, "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0}],
    })
    run = sched.create_or_update_run(project_id=PROJECT, title="r", goal="g", run_id="r1")["run_id"]
    sched.submit_task_dag(project_id=PROJECT, run_id=run, tasks=[
        sample_task(project_id=PROJECT, run_id=run, task_id=t, title=f"Task {t}") for t in ("t1", "t2")])
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            yield sched, client, app
    finally:
        app.state.storage.close()


async def test_work_under_way_ends_and_the_queue_waits_for_the_next_start(broker):
    sched, client, _ = broker
    claim = sched.claim_tasks(node_id=NODE, executor_ids=[WORKER])[0]
    state = (await client.post(f"{APP}/winding-down", json={"on": True})).json()
    assert (state["winding_down"], state["busy"], state["tasks"]) == (True, True, 1)
    sched.submit_report(make_report(claim, idempotency_key="one"))
    state = (await client.get(APP)).json()
    assert (state["busy"], state["tasks"]) == (False, 0)
    assert sched.claim_tasks(node_id=NODE, executor_ids=[WORKER]) == [], "nothing new may start"
    assert sched.schedule_brain_turns() == [] and await sched.tick_timer_rules() == []
    assert (await client.get("/api/live/snapshot", params={"project_id": PROJECT})).json()["winding_down"] is True
    await client.post(f"{APP}/winding-down", json={"on": False})
    assert len(sched.claim_tasks(node_id=NODE, executor_ids=[WORKER])) == 1, "the operator changed their mind"


async def test_landing_on_main_counts_as_work(broker):
    _, client, app = broker
    go_on = threading.Event()
    app.state.land_jobs.start(PROJECT, lambda job_id, progress: go_on.wait(10) and {})
    assert (await client.get(APP)).json()["busy"] is True
    go_on.set()
    app.state.land_jobs.join(PROJECT, 10)
    assert (await client.get(APP)).json()["busy"] is False


async def test_the_instance_is_the_one_of_this_start(broker, monkeypatch):
    _, client, _ = broker
    state = (await client.get(APP)).json()
    assert state["instance"] is None
    # What the command that lets a phone in repeats, or it would open another, empty BrainSwat.
    assert (state["port"], state["data_dir"]) == (80, str(broker[0].config.data_dir.resolve()))
    monkeypatch.setenv("BSWAT_APP_INSTANCE", "abc")
    assert (await client.get(APP)).json()["instance"] == "abc"
