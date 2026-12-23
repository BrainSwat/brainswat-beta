"""F57 ①: a Brain's task submissions pass framework guardrails; operator dispatches do not."""

from __future__ import annotations

import pytest
from helpers import make_report, sample_project_cfg, sample_task

from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.common import PolicyViolationError
from ma_broker.scheduling.task_scope import covers_whole_repo
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig
from ma_core.schemas import SchemaValidationError, validate_payload

PROJECT = "guarded"
BRAIN = "planner"
WORKER = "local-mock-1"
REVIEWER = "reviewer-agent"


def make_broker(tmp_path, **guardrails):
    config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    scheduler = BrokerScheduler(storage, config)
    scheduler.register_project(sample_project_cfg(PROJECT, **guardrails))
    scheduler.create_brain(BRAIN, "Planner", [PROJECT])
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: [WORKER, REVIEWER]}})
    return scheduler


@pytest.fixture
def broker_factory(tmp_path):
    made = []

    def factory(**guardrails):
        scheduler = make_broker(tmp_path / f"b{len(made)}", **guardrails)
        made.append(scheduler)
        return scheduler

    yield factory
    for scheduler in made:
        scheduler.storage.close()


def brain_run(broker) -> str:
    return broker.create_or_update_run(project_id=PROJECT, goal="guarded work", brain_id=BRAIN)["run_id"]


def task(run_id, task_id, **kwargs):
    return sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title=f"Task {task_id}", **kwargs)


def task_count(broker) -> int:
    return broker.storage.query_one("SELECT COUNT(*) AS n FROM tasks")["n"]


def assert_rejected(broker, run_id, tasks, *fragments):
    """The whole batch is refused: no task stored, no attempt spent, and the message names rule and numbers."""
    before_tasks = task_count(broker)
    before_attempts = broker.get_run(run_id)["total_attempts"]
    with pytest.raises(PolicyViolationError) as exc:
        broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=tasks, brain_id=BRAIN)
    message = str(exc.value)
    for fragment in fragments:
        assert fragment in message, message
    assert task_count(broker) == before_tasks
    assert broker.get_run(run_id)["total_attempts"] == before_attempts
    return message


def submit(broker, run_id, *tasks, brain_id=BRAIN):
    return broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=list(tasks), brain_id=brain_id)


# Rule 1: protected paths


def test_protected_path_rejects_brain_writable_task_only(broker_factory):
    broker = broker_factory(protected_paths=["docs/**"])
    run_id = brain_run(broker)
    roadmap = task(run_id, "edit-roadmap", scope_paths=["docs/ROADMAP.md"])
    fine = task(run_id, "edit-src", scope_paths=["src/app/**"])
    assert_rejected(broker, run_id, [fine, roadmap], "protected_paths", "'edit-roadmap'", "docs/ROADMAP.md", "docs/**")

    # A read-only task may look at protected files; a scope beside them is fine.
    reader = task(run_id, "read-roadmap", scope_paths=["docs/ROADMAP.md"], sandbox_mode="read-only")
    assert submit(broker, run_id, fine, reader)["queued_task_ids"] == ["edit-src", "read-roadmap"]


def test_protected_path_does_not_limit_the_operator(broker_factory):
    broker = broker_factory(protected_paths=["docs/**"])
    run_id = broker.create_or_update_run(project_id=PROJECT, goal="operator work")["run_id"]
    roadmap = task(run_id, "edit-roadmap", scope_paths=["docs/ROADMAP.md"])
    assert submit(broker, run_id, roadmap, brain_id=None)["queued_task_ids"] == ["edit-roadmap"]


def test_set_protected_paths_updates_and_clears_brain_guardrail(broker_factory):
    broker = broker_factory()
    before = dict(broker.get_project(PROJECT)["config"]["guardrails"])
    run_id = brain_run(broker)

    broker.set_protected_paths(PROJECT, [" docs/** ", "  "])
    assert_rejected(
        broker, run_id, [task(run_id, "edit-roadmap", scope_paths=["docs/ROADMAP.md"])],
        "protected_paths", "'edit-roadmap'", "docs/ROADMAP.md", "docs/**",
    )

    broker.set_protected_paths(PROJECT, [])
    assert submit(broker, run_id, task(run_id, "edit-roadmap", scope_paths=["docs/ROADMAP.md"]))["queued_task_ids"] == [
        "edit-roadmap"
    ]
    after = broker.get_project(PROJECT)["config"]["guardrails"]
    assert after["max_retries_per_task"] == before["max_retries_per_task"]
    assert after["max_run_duration_sec"] == before["max_run_duration_sec"]


# Rule 2: writable tasks need a specific scope


@pytest.mark.parametrize("paths", [["**"], ["**/*"], ["*"], ["."], ["./**"], ["src/ok.py", "**/*"]])
def test_whole_repository_scope_is_rejected_for_a_brain(broker_factory, paths):
    broker = broker_factory()
    run_id = brain_run(broker)
    assert_rejected(broker, run_id, [task(run_id, "broad", scope_paths=paths)], "scope_required", "'broad'",
                    "whole repository")


@pytest.mark.parametrize("scope", [None, []])
def test_missing_or_empty_scope_is_rejected_for_a_brain(broker_factory, scope):
    broker = broker_factory()
    run_id = brain_run(broker)
    spec = task(run_id, "unscoped")
    if scope is None:
        spec.pop("scope")
    else:
        spec["scope"] = {"paths": scope}
    assert_rejected(broker, run_id, [spec], "scope_required", "'unscoped'", "0 patterns")


def test_scope_rule_skips_read_only_tasks_and_the_operator(broker_factory):
    broker = broker_factory()
    run_id = brain_run(broker)
    reader = task(run_id, "reader", sandbox_mode="read-only")
    reader.pop("scope")
    assert submit(broker, run_id, reader)["queued_task_ids"] == ["reader"]

    operator_run = broker.create_or_update_run(project_id=PROJECT, goal="operator work")["run_id"]
    broad = task(operator_run, "broad", scope_paths=["**/*"])
    unscoped = task(operator_run, "unscoped")
    unscoped.pop("scope")
    result = submit(broker, operator_run, broad, unscoped, brain_id=None)
    assert result["queued_task_ids"] == ["broad", "unscoped"]
    assert any("'broad'" in warning for warning in result["warnings"])


def test_covers_whole_repo():
    for pattern in ("**", "**/*", "*", ".", "./**", "./", "*/**"):
        assert covers_whole_repo(pattern), pattern
    # A file-type glob such as `*.py` names something specific, so it is allowed.
    for pattern in ("src/**", "*.py", "docs/", "README.md", "src/*"):
        assert not covers_whole_repo(pattern), pattern


# Rule 3: task budgets


def test_max_tasks_per_submit(broker_factory):
    broker = broker_factory(max_tasks_per_submit=2)
    run_id = brain_run(broker)
    specs = [task(run_id, f"t{n}") for n in range(3)]
    assert_rejected(broker, run_id, specs, "max_tasks_per_submit", "3 new tasks", "limit of 2")
    assert submit(broker, run_id, *specs[:2])["queued_task_ids"] == ["t0", "t1"]

    operator_run = broker.create_or_update_run(project_id=PROJECT, goal="operator work")["run_id"]
    many = [task(operator_run, f"op{n}") for n in range(3)]
    assert len(submit(broker, operator_run, *many, brain_id=None)["queued_task_ids"]) == 3


def test_max_tasks_per_run_counts_existing_tasks_but_not_replays_or_cancelled(broker_factory):
    broker = broker_factory(max_tasks_per_submit=2, max_tasks_per_run=3)
    run_id = brain_run(broker)
    first = [task(run_id, "a1"), task(run_id, "a2")]
    assert submit(broker, run_id, *first)["queued_task_ids"] == ["a1", "a2"]
    replay = submit(broker, run_id, *first)  # an idempotent replay adds nothing
    assert replay["queued_task_ids"] == [] and replay["dag_valid"]

    more = [task(run_id, "b1"), task(run_id, "b2")]
    assert_rejected(broker, run_id, more, "max_tasks_per_run", "already has 2 tasks", "adds 2", "limit of 3")

    broker.cancel_task(project_id=PROJECT, task_id="a2", brain_id=BRAIN)
    assert submit(broker, run_id, *more)["queued_task_ids"] == ["b1", "b2"]
    assert submit(broker, run_id, *more)["queued_task_ids"] == []  # replay at the limit still succeeds


def test_default_task_budgets_are_generous(broker_factory):
    broker = broker_factory()
    run_id = brain_run(broker)
    specs = [task(run_id, f"t{n:02d}") for n in range(12)]
    assert len(submit(broker, run_id, *specs)["queued_task_ids"]) == 12
    assert_rejected(broker, run_id, [task(run_id, f"u{n:02d}") for n in range(13)], "max_tasks_per_submit", "13",
                    "limit of 12")


# Rule 4: one REVIEW per reviewed task


def implemented(broker, run_id, task_id="impl") -> str:
    """An operator-dispatched task with a report, ready for review; returns its head commit."""
    submit(broker, run_id, task(run_id, task_id), brain_id=None)
    (claim,) = broker.claim_tasks(node_id="node-1", executor_ids=[WORKER], max_items=1)
    head = "ab" * 20
    report = make_report(claim, idempotency_key=task_id)
    report["git"]["head_commit"] = head
    broker.submit_report(report)
    return head


def review(run_id, task_id, head, reviewed="impl"):
    spec = task(run_id, task_id, target_agent=REVIEWER, sandbox_mode="read-only")
    spec["task_type"] = "REVIEW"
    spec["review_of"] = {"task_id": reviewed, "head_commit": head[:12]}
    return spec


def test_one_review_per_task(broker_factory):
    broker = broker_factory()
    run_id = brain_run(broker)
    head = implemented(broker, run_id)

    two = [review(run_id, "review-1", head), review(run_id, "review-2", head)]
    assert_rejected(broker, run_id, two, "one_review_per_task", "'impl'", "2 REVIEW tasks", "limit of 1")
    assert submit(broker, run_id, two[0])["queued_task_ids"] == ["review-1"]
    assert submit(broker, run_id, two[0])["queued_task_ids"] == []  # replay
    assert_rejected(broker, run_id, [two[1]], "one_review_per_task", "review-1, review-2")

    broker.cancel_task(project_id=PROJECT, task_id="review-1", brain_id=BRAIN)
    assert submit(broker, run_id, two[1])["queued_task_ids"] == ["review-2"]


def test_operator_may_order_several_reviews(broker_factory):
    broker = broker_factory()
    run_id = brain_run(broker)
    head = implemented(broker, run_id)
    reviews = [review(run_id, "review-1", head), review(run_id, "review-2", head)]
    assert submit(broker, run_id, *reviews, brain_id=None)["queued_task_ids"] == ["review-1", "review-2"]


# Configuration


def test_project_schema_accepts_new_fields_and_old_configs():
    validate_payload("project.schema.json", sample_project_cfg(PROJECT))  # an old config without them
    validate_payload("project.schema.json", sample_project_cfg(
        PROJECT, protected_paths=["docs/**", "README.md"], max_tasks_per_submit=5, max_tasks_per_run=20,
    ))
    with pytest.raises(SchemaValidationError):
        validate_payload("project.schema.json", sample_project_cfg(PROJECT, max_tasks_per_run=0))


def test_template_and_studio_defaults_carry_the_budgets():
    from ma_core.serve_routes._support import load_project_template, new_project_manifest

    limits = load_project_template()["guardrails"]
    assert (limits["max_tasks_per_submit"], limits["max_tasks_per_run"]) == (12, 40)
    manifest = new_project_manifest("fresh", name="Fresh", branch="main", broker_base_url="http://127.0.0.1:1")
    validate_payload("project.schema.json", manifest)
    assert manifest["guardrails"]["max_tasks_per_run"] == 40
