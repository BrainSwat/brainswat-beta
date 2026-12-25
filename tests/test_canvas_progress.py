"""What the workbench's canvas is told beyond the task list: who gave a task, where else an agent works, a planner's turn."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.permission_levels import PERMISSION_CAPABILITY
from ma_core.serve import create_unified_app
from ma_worker.discovery import WORKER_CAPABILITIES
from tests.helpers import NO_GAPS, make_report, sample_project_cfg, sample_task

HERE, THERE, AGENT, PLANNER = "demo", "other", "coder", "planner"


@pytest.fixture
def app(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True))
    sched = app.state.scheduler
    for project_id in (HERE, THERE):
        sched.register_project(sample_project_cfg(project_id))
    sched.create_brain(PLANNER, "Planner", [HERE, THERE])
    for node, agent, extra in (("node", AGENT, []), ("brain-node", PLANNER, list(WORKER_CAPABILITIES))):
        sched.register_worker({
            "schema_version": "1.0", "node_id": node, "host_os": "linux", "reported_at": utc_now_iso(),
            "worker_capabilities": [PERMISSION_CAPABILITY, *(c for c in extra if c != PERMISSION_CAPABILITY)],
            "executors": [{
                "agent_id": agent, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
                "health_detail": "", "capabilities": ["code_edit"], "current_load": 0, "max_concurrency": 4,
                "permission_gaps": NO_GAPS,
            }],
        })
    yield app
    app.state.storage.close()


def submit(sched, project_id, task_id, brain_id=None):
    run_id = sched.create_or_update_run(project_id=project_id, goal="g", brain_id=brain_id)["run_id"]
    sched.submit_task_dag(project_id=project_id, run_id=run_id, brain_id=brain_id, tasks=[
        sample_task(project_id=project_id, run_id=run_id, task_id=task_id, title=task_id, target_agent=AGENT),
    ])
    return run_id


def snapshot(app, project_id):
    return TestClient(app).get("/api/live/snapshot", params={"project_id": project_id}).json()["snapshot"]


def test_a_task_names_who_gave_it_and_an_agent_the_other_projects_it_works_for(app):
    sched = app.state.scheduler
    sched.set_topology_policy(HERE, {"brain_dispatch": {PLANNER: [AGENT]}})
    submit(sched, HERE, "planned", PLANNER)
    submit(sched, HERE, "handed")
    submit(sched, THERE, "away")
    given = {t["task_id"]: t["dispatcher"] for run in snapshot(app, HERE)["runs"] for t in run["tasks"]}
    assert given == {"planned": PLANNER, "handed": "operator"}
    assert snapshot(app, HERE)["working_elsewhere"] == {}, "queued is not at work"
    assert len(sched.claim_tasks(node_id="node", executor_ids=[AGENT], max_items=3)) == 3
    assert snapshot(app, HERE)["working_elsewhere"] == {AGENT: [THERE]}
    assert snapshot(app, THERE)["working_elsewhere"] == {AGENT: [HERE]}


def test_a_running_turn_says_its_project_its_reason_and_its_latest_step(app, tmp_path):
    sched, client = app.state.scheduler, TestClient(app)

    def turn():
        return client.get("/api/live/brains").json()["brains"][0]["turn"]

    sched.set_brain_managed(PLANNER, enabled=True, workdir=str(tmp_path))
    assert turn() is None
    run_id = sched.create_or_update_run(project_id=HERE, goal="g", brain_id=PLANNER)["run_id"]
    sched.post_operator_message(PLANNER, HERE, "Please look", run_id=run_id)
    (diag,) = sched.schedule_brain_turns()
    now = turn()
    assert (now["project_id"], now["step"]) == (HERE, None)
    assert now["about"] == ["brain.message"] and now["started_at"]
    sched.record_brain_turn_progress(diag_id=diag["diag_id"], progress={"steps": ["Read a.py", "Compare the two versions"]})
    assert turn()["step"] == "Compare the two versions"
    sched.node_away("brain-node")
    assert turn() is None, "nobody knows whether it still runs"
    sched.record_diagnostic_result(diag_id=diag["diag_id"], reporting_node_id="brain-node", result={
        "status": "PASSED", "turn_state": "IDLE", "turn_detail": "ok", "session_id": "s",
    })
    assert turn() is None


def test_a_task_that_goes_again_says_how_the_attempt_before_ended(app):
    sched = app.state.scheduler
    submit(sched, HERE, "again")

    def before():
        ((task,),) = [run["tasks"] for run in snapshot(app, HERE)["runs"]]
        return task["attempt_no"], task.get("previous_attempt")

    assert before() == (1, None)
    (item,) = sched.claim_tasks(node_id="node", executor_ids=[AGENT], max_items=1)
    report = make_report(item, idempotency_key="k", status="FAILED_VERIFICATION")
    for check in report["verification_results"]:
        check.update(passed=False, exit_code=1)
    names = [check["name"] for check in report["verification_results"]]
    sched.submit_report(report)
    failed = {"status": "FAILED_VERIFICATION", "failed_checks": names}
    assert names and before() == (2, failed)
    assert len(sched.claim_tasks(node_id="node", executor_ids=[AGENT], max_items=1)) == 1
    assert before() == (2, failed), "also while the next one is under way"


def test_a_turn_started_by_a_result_is_about_it_and_began_after_it_came_in(app, tmp_path):
    """The canvas shows a result as being reviewed only from these two facts."""
    sched = app.state.scheduler
    sched.set_topology_policy(HERE, {"brain_dispatch": {PLANNER: [AGENT]}})
    sched.set_brain_managed(PLANNER, enabled=True, workdir=str(tmp_path))
    submit(sched, HERE, "done", PLANNER)
    (item,) = sched.claim_tasks(node_id="node", executor_ids=[AGENT], max_items=1)
    sched.submit_report(make_report(item, idempotency_key="k"))
    assert len(sched.schedule_brain_turns()) == 1
    now = TestClient(app).get("/api/live/brains").json()["brains"][0]["turn"]
    ((task,),) = [run["tasks"] for run in snapshot(app, HERE)["runs"]]
    assert (now["project_id"], now["about"], task["status"]) == (HERE, ["task.submitted"], "IN_REVIEW")
    assert task["updated_at"] <= now["started_at"]
