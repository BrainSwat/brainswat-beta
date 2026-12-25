"""What an open page reads every few seconds: it must stay cheap in a database with months of finished work."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers import NO_GAPS, make_report, sample_project_cfg, sample_task

from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app

PID, NODE, AGENT = "polled", "node", "local-mock-1"
REGISTRATION = {
    "schema_version": "1.0", "node_id": NODE, "host_os": "linux", "reported_at": "2026-12-25T00:00:00Z",
    "verification_programs": ["git", "python"],
    "executors": [{
        "agent_id": AGENT, "executor_type": "mock", "adapter_mode": "mock", "health": "READY", "permission_gaps": NO_GAPS,
        "capabilities": ["code_edit"], "max_concurrency": 4, "current_load": 0,
    }],
}


@pytest.fixture
def app(tmp_path: Path):
    # A database from before the indexes: opening it has to add them.
    before = BrokerStorage(tmp_path / "broker.db")
    with before.transaction() as conn:
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL AND tbl_name IN"
            " ('tasks', 'attempts', 'leases', 'node_diagnostics')"
        ).fetchall():
            conn.execute(f"DROP INDEX {name}")
    before.close()
    app = create_unified_app(BrokerConfig(data_dir=tmp_path), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg(PID))
    sched.register_worker(REGISTRATION)
    run_id = sched.create_or_update_run(project_id=PID, title="Run", goal="goal")["run_id"]
    sched.submit_task_dag(project_id=PID, run_id=run_id, tasks=[
        sample_task(project_id=PID, run_id=run_id, task_id=task_id, title="Task", target_agent=AGENT)
        for task_id in ("t1", "t2")
    ])
    yield app
    app.state.storage.close()


def test_the_reads_that_repeat_never_walk_the_history(app) -> None:
    sched, conn = app.state.scheduler, app.state.storage._conn
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    sched.attach_permissions([{"task_id": "t1"}, {"task_id": "t2"}])
    sched.list_nodes_overview()
    sched.latest_worker_upgrade(NODE)
    sched.latest_node_env_probe(NODE)
    sched.get_worker_runtime_config(NODE)
    sched.reap_worker_upgrades()
    sched.reap_node_imports()
    conn.set_trace_callback(None)
    asked = [sql for sql in statements if re.search(r"\b(attempts|node_diagnostics)\b", sql) and "SELECT" in sql]
    assert len(asked) >= 7
    for sql in asked:
        plan = [row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
        assert not [step for step in plan if re.match(r"SCAN (attempts|node_diagnostics|a|d|prior|instructions)\b", step)], sql


def test_long_texts_no_client_shows_stay_out_of_the_polled_answers(app) -> None:
    sched, client = app.state.scheduler, TestClient(app, client=("127.0.0.1", 5), base_url="http://127.0.0.1")

    def tasks() -> dict:
        snapshot = client.get(f"/api/live/snapshot?project_id={PID}").json()
        assert [node["node_id"] for node in snapshot["worker_nodes"]] == [NODE]
        assert "verification_programs" not in snapshot["worker_nodes"][0]
        return {task["task_id"]: task for task in snapshot["snapshot"]["runs"][0]["tasks"]}

    _, claim = sched.claim_tasks(node_id=NODE, executor_ids=[AGENT], max_items=2)
    assert tasks()["t2"]["objective_summary"] == claim["task_spec"]["objective"]["summary"]
    # Read before its report was there, the task shows the report once it is.
    sched.submit_report(make_report(claim, idempotency_key="one", summary="I did it"))
    shown = tasks()
    assert (shown["t2"]["verification"]["summary"], shown["t2"]["verification"]["report_status"]) == ("I did it", "SUCCESS")
    assert "objective_summary" not in shown["t2"] and shown["t1"]["objective_summary"]
    assert list(shown) == ["t1", "t2"]  # submitted in one second: in the order of submission, whatever their status

    with app.state.storage.transaction() as conn:
        conn.execute(
            "INSERT INTO node_diagnostics (diag_id, node_id, kind, status, payload_json, result_json, created_at)"
            " VALUES ('d1', ?, 'install_cli', 'PASSED', ?, ?, ?)",
            (NODE, '{"cli": "codex", "prompt": "long"}', '{"summary": "ok", "turn_steps": ["long"]}', utc_now_iso()),
        )
    (diag,) = client.get("/api/live/nodes").json()["nodes"][0]["recent_diagnostics"]
    assert (diag["payload"], diag["result"]) == ({"cli": "codex"}, {"summary": "ok"})
    assert client.get("/api/live/diagnostics/d1").json()["payload"]["prompt"] == "long"
