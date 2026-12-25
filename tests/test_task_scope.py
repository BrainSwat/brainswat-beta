"""Task change scopes across dispatch, claims and Worker reports."""

from __future__ import annotations

import asyncio
import json
import sys
from unittest.mock import AsyncMock, patch

import pytest
from helpers import make_report, sample_project_cfg, sample_task

from ma_brain.handoff_policy import compact_report
from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_broker.scheduler import ACTIONABLE_EVENT_TYPES, BrokerScheduler
from ma_broker.scheduling.common import StateConflictError
from ma_broker.scheduling.task_scope import review_blocks_queued_in_tx
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig
from ma_core.schemas import SchemaValidationError, validate_payload
from ma_core.task_scope import overlapping_patterns, scope_matches
from ma_git.worktree_manager import _match_any_glob
from ma_git.integration_merger import MergeOutcome
from ma_git.worktree_manager import ChangedFileStat, HygieneResult
from ma_worker.adapters.base import ExecutionEvent
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.workspace_git import GitWorkspace


PROJECT = "scopes"
WORKER = "local-mock-1"


def task(run_id, task_id, paths=None, **kwargs):
    spec = sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title=f"Task {task_id}", **kwargs)
    if paths is not None:
        spec["scope"] = {"paths": paths}
    return spec


@pytest.fixture
def broker(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    scheduler = BrokerScheduler(storage, config)
    scheduler.register_project(sample_project_cfg(PROJECT))
    try:
        yield scheduler
    finally:
        storage.close()


def run(broker):
    return broker.create_or_update_run(project_id=PROJECT, goal="change scope")["run_id"]


def submit(broker, run_id, *tasks):
    return broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=list(tasks))


def claim(broker, *workers):
    return broker.claim_tasks(node_id="node", executor_ids=list(workers or (WORKER,)), max_items=10)


@pytest.mark.parametrize("scope", [
    {"paths": ["/src/**"]},
    {"paths": ["C:/src/**"]},
    {"paths": ["C:src"]},
    {"paths": [r"\rooted"]},
    {"paths": ["../src"]},
    {"paths": ["src/../lib"]},
    {"paths": ["src/.."]},
    {"paths": [""]},
    {"paths": ["src/**"] * 51},
    {"paths": ["src/**"], "exclusive": "false"},
    {"exclusive": True},
    None,
])
def test_invalid_scope_is_rejected(scope):
    with pytest.raises(SchemaValidationError, match="scope"):
        validate_payload("task-spec.schema.json", {**task("run", "scoped"), "scope": scope})


def test_scope_is_optional_and_accepts_relative_globs():
    for spec in (task("run", "legacy"), task("run", "scoped", ["./src/**/lib?.py", "src/file..bak"])):
        validate_payload("task-spec.schema.json", spec)


def test_directory_scope_matches_nested_files_and_uses_a_directory_boundary(broker):
    assert scope_matches("schemas/a.json", "schemas/")
    assert scope_matches("schemas/x/y.json", "schemas/")
    assert not scope_matches("schemas-old/a.json", "schemas/")
    assert overlapping_patterns(["studio/static/"], ["studio/static-old/a.js"]) == []

    run_id = run(broker)
    first = task(run_id, "directory", ["studio/static/"], target_agent="first-agent")
    second = task(run_id, "nested", ["studio/static/js/a.js"])
    assert submit(broker, run_id, first)["scope_overlaps"] == []
    assert submit(broker, run_id, second)["scope_overlaps"] == [
        {"task_id": "nested", "other_task_id": "directory", "other_run_id": run_id, "other_run_owner": "operator",
         "same_run": True, "patterns": ["studio/static/js/a.js", "studio/static/"]},
    ]
    assert claim(broker) == []


@pytest.mark.parametrize("first_options,later_options,blocked", [
    ({}, {"sandbox_mode": "read-only"}, False),
    ({"task_type": "VERIFY"}, {}, False),
    ({"sandbox_mode": "read-only"}, {"task_type": "RESEARCH"}, False),
    ({}, {}, True),
])
def test_read_only_scopes_do_not_wait_or_block(broker, first_options, later_options, blocked):
    run_id = run(broker)
    first = {**task(run_id, "first", ["src/**"], target_agent="first-agent"), **first_options}
    later = {**task(run_id, "later", ["src/main.py"]), **later_options}
    submit(broker, run_id, first)
    (item,) = claim(broker, "first-agent")
    broker.submit_report(make_report(item, idempotency_key="first"))
    result = submit(broker, run_id, later)
    assert bool(result["scope_overlaps"]) is blocked
    assert ("scope_waits" in result) is blocked
    with broker.storage.transaction() as conn:
        assert review_blocks_queued_in_tx(conn, ["first"]) is blocked
    reason = broker.get_task_waiting_reason("later") or {}
    assert (reason.get("reason") == "scope_overlap") is blocked
    assert [item["task_spec"]["task_id"] for item in claim(broker)] == ([] if blocked else ["later"])


def test_exclusive_task_waits_across_runs_until_earlier_task_is_accepted(broker):
    first_run, second_run = run(broker), run(broker)
    first = task(first_run, "zz-first", ["src/**"], target_agent="first-agent")
    later = task(second_run, "aa-later", ["src/lib/*.py"])
    later["priority"] = 100
    assert submit(broker, first_run, first)["scope_overlaps"] == []
    result = submit(broker, second_run, later)
    (overlap,) = result["scope_overlaps"]
    (wait,) = result["scope_waits"]
    assert wait["task_id"] == "aa-later" and wait["waits_for"] == "zz-first"
    assert submit(broker, second_run, later)["scope_waits"] == [wait]
    assert overlap == {
        "task_id": "aa-later", "other_task_id": "zz-first", "other_run_id": first_run, "other_run_owner": "operator",
        "same_run": False, "patterns": ["src/lib/*.py", "src/**"],
    }
    assert claim(broker) == []  # The earlier task blocks while queued on another agent.
    (first_claim,) = claim(broker, "first-agent")
    assert claim(broker) == []
    broker.submit_report(make_report(first_claim, idempotency_key="first"))
    assert claim(broker) == []  # Finishing execution leaves the task in review.
    row = broker.storage.query_one("SELECT status, attempt_no FROM tasks WHERE task_id = 'aa-later'")
    assert row == {"status": "QUEUED", "attempt_no": 1}
    assert broker.get_run(second_run)["total_attempts"] == 0
    assert not broker.storage.query_all("SELECT * FROM attempts WHERE task_id = 'aa-later'")
    (event,) = [
        event for event in broker.list_events_since(project_id=PROJECT)
        if event["event_type"] == "task.scope_wait"
    ]
    assert event["severity"] == "INFO"
    assert event["task_id"] == "aa-later"
    assert event["payload"]["other_task_id"] == "zz-first"
    assert "task.scope_wait" not in ACTIONABLE_EVENT_TYPES
    with patch("ma_broker.scheduling.review.accept_and_merge_branch",
               return_value=MergeOutcome(merged=True, integration_commit="merged-head")):
        assert broker.accept_and_merge_task(project_id=PROJECT, task_id="zz-first")["merged"]
    assert "scope_waits" not in submit(broker, second_run, later)
    (released,) = claim(broker)
    assert released["task_spec"]["task_id"] == "aa-later"
    assert released["attempt_no"] == 1


def test_dag_batch_reports_one_pair_and_uses_submission_order_for_equal_timestamps(broker):
    run_id = run(broker)
    first = task(run_id, "zz-first", ["src/**"], target_agent="first-agent")
    later = task(run_id, "aa-later", ["src/lib?.py"])
    free = task(run_id, "free-task", ["src/lib?.py"])
    free["scope"]["exclusive"] = False
    unscoped = task(run_id, "unscoped")
    disjoint = task(run_id, "disjoint", ["docs/**"])
    result = submit(broker, run_id, first, later, free, unscoped, disjoint)
    assert {frozenset((item["task_id"], item["other_task_id"])) for item in result["scope_overlaps"]} == {
        frozenset(("zz-first", "aa-later")), frozenset(("zz-first", "free-task")), frozenset(("aa-later", "free-task")),
    }
    assert len(result["scope_overlaps"]) == 3
    (wait,) = result["scope_waits"]
    assert wait["task_id"] == "aa-later" and wait["waits_for"] == "zz-first"
    assert wait["patterns"] == ["src/lib?.py", "src/**"]
    assert all(value in wait["note"] for value in ["aa-later", "zz-first", *wait["patterns"]])
    assert {item["task_spec"]["task_id"] for item in claim(broker)} == {"free-task", "unscoped", "disjoint"}


def test_scope_waits_list_each_blocker_and_exclude_exploration_and_dependencies(broker):
    run_id = run(broker)
    first = task(run_id, "first", ["src/a.py"])
    second = task(run_id, "second", ["src/b.py"])
    explore = {**task(run_id, "explore", ["src/**"]), "explore": True}
    dependent = task(run_id, "dependent", ["src/a.py"], depends_on=["first"])
    assert "scope_waits" not in submit(broker, run_id, first, second, explore, dependent)
    result = submit(broker, run_id, task(run_id, "later", ["src/**"]))
    assert [(w["task_id"], w["waits_for"]) for w in result["scope_waits"]] == [
        ("later", "first"), ("later", "second"),
    ]


def test_earlier_nonexclusive_scope_blocks_a_later_exclusive_task(broker):
    run_id = run(broker)
    first = task(run_id, "first", ["src/**"])
    first["scope"]["exclusive"] = False
    later = task(run_id, "later", ["src/main.py"])
    submit(broker, run_id, first, later)
    assert [item["task_spec"]["task_id"] for item in claim(broker)] == ["first"]


def test_dispatch_and_claim_ignore_scopes_from_other_projects(broker):
    other_project = "outside-project"
    broker.register_project(sample_project_cfg(other_project))
    other_run = broker.create_or_update_run(project_id=other_project, goal="other project")["run_id"]
    first = {**task(other_run, "first", ["src/**"], target_agent="first-agent"), "project_id": other_project}
    broker.submit_task_dag(project_id=other_project, run_id=other_run, tasks=[first])

    run_id = run(broker)
    result = submit(broker, run_id, task(run_id, "later", ["src/main.py"]))
    assert result["scope_overlaps"] == []
    assert [item["task_spec"]["task_id"] for item in claim(broker)] == ["later"]


def test_mcp_dispatch_preserves_scope_and_returns_overlaps(broker):
    run_id = run(broker)
    mcp = create_mcp_server(BrokerBrainClient(scheduler=broker))

    async def call(tool, **payload):
        result = await mcp.call_tool(tool, {"project_id": PROJECT, "run_id": run_id, **payload})
        assert not result.is_error
        return json.loads(result.content[0].text)

    first = task(run_id, "first", ["src/**"])
    second = task(run_id, "second", ["src/nested/main.py"])
    assert asyncio.run(call("submit_task_dag", tasks=[first]))["scope_overlaps"] == []
    result = asyncio.run(call("dispatch_single_task", task_spec=second))
    assert result["scope_waits"][0]["waits_for"] == "first"
    assert result["scope_overlaps"] == [
        {"task_id": "second", "other_task_id": "first", "other_run_id": run_id, "other_run_owner": "operator",
         "same_run": True, "patterns": ["src/nested/main.py", "src/**"]},
    ]


def test_mcp_warns_about_whole_worktree_scope_on_submit_and_replay(broker):
    run_id = run(broker)
    mcp = create_mcp_server(BrokerBrainClient(scheduler=broker))
    payload = {"project_id": PROJECT, "run_id": run_id, "tasks": [task(run_id, "broad", ["**/*"])]}

    async def submit_dag():
        result = await mcp.call_tool("submit_task_dag", payload)
        assert not result.is_error
        return json.loads(result.content[0].text)

    first = asyncio.run(submit_dag())
    assert first["queued_task_ids"] == ["broad"]
    assert first["scope_overlaps"] == []
    (warning,) = first["warnings"]
    assert "'broad'" in warning and "'**/*'" in warning and "directories or files" in warning
    replay = asyncio.run(submit_dag())
    assert replay["queued_task_ids"] == []
    assert replay["warnings"] == first["warnings"]


def test_mcp_returns_actionable_error_for_multiline_optional_check(broker):
    run_id = run(broker)
    mcp = create_mcp_server(BrokerBrainClient(scheduler=broker))
    spec = task(run_id, "brain-invalid", verify_cmd="python -V\r")
    spec["verification"]["commands"][0]["required"] = False
    result = asyncio.run(mcp.call_tool(
        "dispatch_single_task", {"project_id": PROJECT, "run_id": run_id, "task_spec": spec},
    ))
    assert not result.is_error
    payload = json.loads(result.content[0].text)
    assert payload["ok"] is False
    assert "Task 'brain-invalid' check 'unit-tests'" in payload["error"]
    assert "Split lines" in payload["error"]
    assert not claim(broker)


def test_worker_reports_outside_paths_and_digest(broker, tmp_path):
    run_id = run(broker)
    spec = task(run_id, "scoped", ["src/**/*.py"], verify_cmd=f'"{sys.executable}" -c "print(1)"')
    submit(broker, run_id, spec)
    (item,) = claim(broker)
    daemon = WorkerDaemon(WorkerConfig(
        node_id="node", broker_url=broker.config.data_dir.as_uri(), local_root=tmp_path / "worker",
    ))
    item["git_remote_path"] = f"/repos/{PROJECT}.git"
    adapter = MockAdapter(WORKER)

    async def edit(handle):
        root = handle.invocation.worktree_path
        for name in ("src/main.py", "src/nested/deep.py", "src/nested/notes.txt", ".outside.py"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("changed\n", encoding="utf-8")
        yield ExecutionEvent(kind="finished", message="Finished")

    with (
        patch.object(adapter, "stream_events", side_effect=edit),
        patch.object(daemon, "_send_heartbeat", AsyncMock()),
        patch.object(daemon, "_upload_artifacts_typed", AsyncMock(return_value=[])),
        patch.object(daemon, "_submit_report_with_spool", AsyncMock(side_effect=broker.submit_report)),
    ):
        result = asyncio.run(daemon._execute_claimed_task(item, adapter))
    report = result["report"]
    assert report["status"] == "SUCCESS"
    assert report["scope_check"] == {
        "declared": ["src/**/*.py"], "outside": [".outside.py", "src/nested/notes.txt"],
    }
    assert compact_report(report)["scope_outside_count"] == 2
    (event,) = [
        event for event in broker.list_events_since(project_id=PROJECT)
        if event["event_type"] == "task.submitted"
    ]
    assert event["payload"]["digest"]["scope_outside_count"] == 2
    assert event["payload"]["digest"]["gate_failures"] == []


def test_report_bounds_outside_paths_and_checks_both_rename_paths():
    hygiene = HygieneResult(True, [], True, 0, True, changed_files=[
        ChangedFileStat("src/new.py", "R", 0, 0, previous_path="old.py"),
        *(ChangedFileStat(f"out/{n}.py", "A", 1, 0) for n in range(25)),
    ])
    assert GitWorkspace.scope_check(["src/**"], hygiene) == {
        "declared": ["src/**"], "outside": ["old.py", *(f"out/{n}.py" for n in range(19))],
    }


def test_reject_policy_refuses_cross_run_overlap_only(broker):
    """F30: with scope_overlap_policy 'reject', only exclusive overlaps with another run are refused."""
    broker.set_scope_overlap_policy(PROJECT, "reject")
    first_run, second_run = run(broker), run(broker)
    submit(broker, first_run, task(first_run, "base", ["src/**"]))
    reader = task(second_run, "reader", ["src/**", "lib/**"], sandbox_mode="read-only")
    assert submit(broker, second_run, reader)["scope_overlaps"] == []
    assert submit(broker, first_run, task(first_run, "writer", ["lib/**"]))["scope_overlaps"] == []
    # The same run keeps the dependency-chain behaviour: queue, not reject.
    same = submit(broker, first_run, task(first_run, "follow-up", ["src/a.py"]))
    assert same["queued_task_ids"] == ["follow-up"] and same["scope_overlaps"][0]["same_run"] is True

    with pytest.raises(StateConflictError, match="overlaps 'base' of run") as exc:
        submit(broker, second_run, task(second_run, "other", ["src/b.py"]))
    assert "owner operator" in str(exc.value)
    assert broker.storage.query_one("SELECT 1 FROM tasks WHERE task_id = 'other'") is None

    shared = task(second_run, "shared", ["src/c.py"])
    shared["scope"]["exclusive"] = False
    assert submit(broker, second_run, shared)["queued_task_ids"] == ["shared"]
    assert submit(broker, second_run, task(second_run, "docs", ["docs/**"]))["scope_overlaps"] == []

    broker.set_scope_overlap_policy(PROJECT, "queue")
    assert "scope_overlap_policy" not in broker.get_project(PROJECT)["config"]
    assert submit(broker, second_run, task(second_run, "other", ["src/b.py"]))["queued_task_ids"] == ["other"]
    with pytest.raises(ValueError):
        broker.set_scope_overlap_policy(PROJECT, "warn")


def test_reject_policy_names_the_owner_brain(broker):
    broker.set_scope_overlap_policy(PROJECT, "reject")
    owned = run(broker)
    with broker.storage.transaction() as conn:
        conn.execute("UPDATE runs SET owner_brain_id = 'brain-a' WHERE run_id = ?", (owned,))
    submit(broker, owned, task(owned, "a-task", ["src/**"]))
    other = run(broker)
    with pytest.raises(StateConflictError, match="owner brain-a"):
        submit(broker, other, task(other, "b-task", ["src/x.py"]))


@pytest.mark.parametrize(("path", "pattern", "meant"), [
    ("src/a.py", "src/**/*.py", True),  # `**` may stand for no folder at all, as in a scope
    ("src/x/a.py", "src/*.py", True), ("keys/deep/b.pem", "*.pem", True),  # and a `*` guards deeper folders too
    (".github/workflows/ci.yml", ".github/**", True),
    ("github/workflows/ci.yml", ".github/**", False), ("env_mcp.py", ".env*", False),  # the dot is part of the name
    ("src/a.py", "./src/a.py", True), ("docs/a.md", "src/**", False),
])
def test_allowed_and_forbidden_paths_count_in_both_readings_of_a_glob(path, pattern, meant):
    assert _match_any_glob(path, [pattern]) is meant
