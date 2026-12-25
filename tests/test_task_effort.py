"""F72: a task may run with less effort than its executor's card sets, and executors on one account share one quota (B76)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from ma_brain.handoff_policy import build_compact_snapshot
from ma_broker.server import create_broker_app
from ma_broker.scheduling.task_effort import TASK_MODEL_CAPABILITY
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.schemas import validate_payload
from ma_worker.adapters.base import ExecutionInvocation
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from tests.helpers import NO_GAPS, make_report, sample_project_cfg, sample_task

PROJECT, AGENT = "demo", "coder"


def register(sched, node="node", agent=AGENT, *, capabilities=(TASK_MODEL_CAPABILITY,), account=None, effort="high", **config) -> None:
    sched.register_worker({
        "schema_version": "1.0", "node_id": node, "host_os": "linux", "reported_at": utc_now_iso(),
        "worker_capabilities": list(capabilities),
        "executors": [{
            "agent_id": agent, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "permission_gaps": NO_GAPS,
            "health_detail": "", "capabilities": ["code_edit"], "current_load": 0, "max_concurrency": 2,
            "reasoning_effort": effort,
            **({"account": account} if account else {}),
        }],
    })
    sched.upsert_node_executor(node, {"agent_id": agent, "executor_type": "codex", "max_concurrency": 2, **config})


@pytest.fixture
def broker(tmp_path):
    sched = create_broker_app(BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)).state.scheduler
    sched.register_project(sample_project_cfg())
    run_id = sched.create_or_update_run(project_id=PROJECT, goal="effort")["run_id"]
    yield sched, run_id
    sched.storage.close()


def submit(sched, run_id, task_id="one", **fields) -> None:
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[
        {**sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title="A task", target_agent=AGENT), **fields},
    ])


def claim(sched, node="node"):
    (item,) = sched.claim_tasks(node_id=node, executor_ids=[AGENT])
    validate_payload("task-spec.schema.json", item["task_spec"])
    assert "reasoning_effort" not in item["task_spec"]  # a Worker that predates the field would refuse the spec
    return item


def finish(sched, item, key, session="session-1") -> None:
    sched.submit_report({**make_report(item, idempotency_key=key), "session_id": session})


def test_a_task_runs_with_less_effort_but_never_more_than_the_card(broker):
    sched, run_id = broker
    for node, effort, capabilities, asked, choice in (
        ("node", "high", (TASK_MODEL_CAPABILITY,), "low", {"requested": "low", "reasoning_effort": "low"}),
        ("node", "high", (TASK_MODEL_CAPABILITY,), "max", {"requested": "max", "not_applied": "above_card"}),
        ("node", "", (TASK_MODEL_CAPABILITY,), "low", {"requested": "low", "not_applied": "no_card_effort"}),
        ("node", "high", (), "low", {"requested": "low", "not_applied": "worker_outdated"}),
        ("node", "high", (TASK_MODEL_CAPABILITY,), "high", None),
    ):
        register(sched, node, effort=effort, capabilities=capabilities)
        submit(sched, run_id, reasoning_effort=asked)
        item = claim(sched)
        assert item.get("model_choice") == (choice if choice and "reasoning_effort" in choice else None)
        stored = sched.storage.query_one("SELECT model_choice_json FROM attempts")["model_choice_json"]
        assert sched.storage.loads(stored) == choice
        with sched.storage.transaction() as conn:  # the next case starts afresh
            for table in ("leases", "attempts", "tasks"):
                conn.execute(f"DELETE FROM {table}")


def test_a_brain_hears_of_the_effort_only_while_it_is_switched_on(broker, monkeypatch):
    sched, run_id = broker
    register(sched)
    sched.create_brain("planner", "Planner", [PROJECT])
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE runs SET owner_brain_id = 'planner'")
    monkeypatch.setattr(sched, "_check_topology_access", lambda *args, **kwargs: True)
    monkeypatch.setattr(sched, "_require_brain_dispatch", lambda *args, **kwargs: None)
    told = lambda: "effort" in json.dumps(build_compact_snapshot(sched.get_project_snapshot(PROJECT, brain_id="planner")))

    def send(task_id):
        sched.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id="planner", tasks=[{
            **sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title="A task", target_agent=AGENT),
            "reasoning_effort": "low",
        }])
        return claim(sched)

    assert not told()
    off = send("off")  # sent anyway: left out, not refused
    assert "model_choice" not in off
    finish(sched, off, "a0")
    sched.update_brain_config("planner", allow_effort_choice=True)
    assert told()
    first = send("one")
    assert first["model_choice"]["reasoning_effort"] == "low"
    finish(sched, first, "a1")
    sched.reject_and_requeue_task(project_id=PROJECT, task_id="one", review_feedback="Still wrong", brain_id="planner")
    second = claim(sched)
    assert "model_choice" not in second  # rework runs with the card's own effort, in the same session
    assert second["task_spec"]["context_pack"]["resume_session_id"] == "session-1"


def test_the_effort_belongs_to_the_invocation_not_the_adapter(tmp_path):
    adapter = CodexCliAdapter(AGENT, model_hint="card-model", reasoning_effort="high")

    def command(**choice):
        return adapter.build_command(ExecutionInvocation(
            task_id="t", attempt_no=1, lease_id="l", worktree_path=tmp_path, prompt_file=Path("p"),
            output_summary_path=tmp_path / "s.json", artifact_dir=tmp_path, **choice,
        ))

    assert "model_reasoning_effort=low" in command(reasoning_effort="low")
    assert "model_reasoning_effort=high" in command()


def test_executors_on_one_account_share_the_latest_reading(broker):
    sched, run_id = broker
    stamp = lambda offset: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset))

    def account(left, seen):
        return {"auth_mode": "subscription", "source": "codex", "checked_at": stamp(seen), "observed_at": stamp(seen),
                "windows": [{"name": "5h", "remaining_percent": left, "resets_at": stamp(3600)}]}

    register(sched, account=account(80, -600), account_label="work")
    register(sched, "other", "helper", account=account(0, -5))
    submit(sched, run_id)
    read = lambda: {e["agent_id"]: e for w in sched.list_workers() for e in w["executors"]}
    assert read()[AGENT]["account"]["windows"][0]["remaining_percent"] == 80  # no common label: two quotas

    register(sched, "other", "helper", account=account(0, -5), account_label="work")
    shown = read()[AGENT]
    assert shown["account"]["windows"][0]["remaining_percent"] == 0
    assert shown["shares_account_with"] == ["helper"]
    assert sched.claim_tasks(node_id="node", executor_ids=[AGENT]) == []  # the shared quota is used up
    assert sched.get_task_waiting_reason("one")["reason"] == "quota"  # and the task says what it waits for
