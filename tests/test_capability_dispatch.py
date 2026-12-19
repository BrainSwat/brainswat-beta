"""B82: only Workers declaring direct execution can claim tasks that require it."""

from __future__ import annotations

import pytest
from helpers import sample_task
from test_broker_verification_preflight import AGENT, PROJECT, broker, store_legacy_task, submit, task
from test_worker_version_report import base_registration

from ma_brain.mcp_server import normalize_task_spec
from ma_core.verification_commands import verification_requires_direct_exec


DIRECT_EXEC = "verification.direct_exec"
POSIX_LITERAL = 'git diff "$HOME"'


@pytest.mark.parametrize(
    ("command", "posix", "windows"),
    [
        ("python -m pytest tests/test_x.py -q", False, False),
        ("git diff --check", False, False),
        ('git diff "a path"', False, False),
        ('git diff "$HOME"', True, False),
        ('git diff "%TEMP%"', False, True),
        ('git diff "!TEMP!"', False, True),
        ('git diff "%a variable%"', False, True),
        ('git diff "$(pwd)"', True, False),
        ('git diff "`pwd`"', True, False),
        (r'git diff "\$HOME"', False, False),
        ("git diff '$HOME'", False, False),
        ("git diff tests/test_*.py", True, False),
        ("git diff 'test_*.py'", False, False),
        ('git diff "a|b"', False, False),
        ("git diff | tool", True, True),
        ("git diff > result", True, True),
        ("git diff && tool", True, True),
        ("git diff; tool", True, False),
        ("git diff # comment", True, False),
        (r"tool C:\workspace\project", False, False),
        (r'tool "a\" | b"', False, True),
        ("tool ^&", True, True),
        ("./check.cmd -q", False, True),
        ("echo argument", True, True),
        ("tool ./echo", False, False),
    ],
)
def test_legacy_shell_interpretation(command, posix, windows):
    for host, expected in (("linux", posix), ("macos", posix), ("windows", windows)):
        assert verification_requires_direct_exec(command, host_os=host) is expected, host
        assert verification_requires_direct_exec(command, host_os=host, shell=True) is False, host


def register(scheduler, node_id, *, agent_id=AGENT, **fields):
    registration = base_registration(node_id, **fields)
    registration["executors"][0]["agent_id"] = agent_id
    scheduler.register_worker(registration)


def assert_waiting_for_upgrade(scheduler, run_id, *, agent_id=AGENT, task_id="candidate", attempts=0):
    expected = {
        "reason": "worker_upgrade_required",
        "agent_id": agent_id,
        "required_capability": DIRECT_EXEC,
    }
    assert scheduler.get_task_waiting_reason(task_id) == expected
    snapshot = scheduler.get_project_snapshot(PROJECT, run_id=run_id)
    queued = next(item for item in snapshot["tasks_summary"] if item["task_id"] == task_id)
    assert queued["status"] == "QUEUED"
    assert queued["waiting"] == expected
    assert scheduler.get_run(run_id)["total_attempts"] == attempts
    assert scheduler.get_project(PROJECT)["circuit_state"] == "CLOSED"


@pytest.mark.parametrize("shell", [None, False, True], ids=["omitted", "direct", "shell"])
@pytest.mark.parametrize("supports_direct", [False, True], ids=["old-worker", "new-worker"])
@pytest.mark.parametrize(("host_os", "command", "requires_direct"), [
    ("linux", POSIX_LITERAL, True),
    ("windows", 'git diff "%TEMP%"', True),
    ("linux", "git diff --check", False),
    ("windows", "git diff --check", False),
])
def test_claim_requires_capability_only_for_direct_checks(broker, shell, supports_direct, host_os, command, requires_direct):
    scheduler, run_id = broker
    registration = {"worker_capabilities": [DIRECT_EXEC]} if supports_direct else {}
    register(scheduler, "node", host_os=host_os, **registration)
    spec = task(run_id, command, **({} if shell is None else {"shell": shell}))
    assert submit(scheduler, run_id, spec)["queued_task_ids"] == ["candidate"]

    claims = scheduler.claim_tasks(node_id="node", executor_ids=[AGENT])
    if supports_direct or shell is True or not requires_direct:
        (claim,) = claims
        assert claim["task_spec"]["verification"] == spec["verification"]
        assert scheduler.get_run(run_id)["total_attempts"] == 1
    else:
        assert claims == []
        assert_waiting_for_upgrade(scheduler, run_id)
        assert scheduler.storage.query_one("SELECT 1 FROM attempts") is None
        assert scheduler.storage.query_one("SELECT 1 FROM leases") is None


def test_project_defaults_use_the_same_gate_and_do_not_block_other_tasks(broker):
    scheduler, run_id = broker
    register(scheduler, "old-node", worker_capabilities=["another.capability"])
    direct = {"name": "optional-direct", "cmd": POSIX_LITERAL, "shell": False, "required": False}
    shell = {"name": "shell", "cmd": "git status", "shell": True, "required": True}
    scheduler.set_default_verification_commands(PROJECT, [shell, direct])
    inherited = task(run_id, "git status")
    inherited["verification"]["commands"] = []
    shell_only = task(run_id, "git status", task_id="shell-only", shell=True)
    assert submit(scheduler, run_id, inherited, shell_only)["queued_task_ids"] == ["candidate", "shell-only"]
    assert_waiting_for_upgrade(scheduler, run_id)
    assert scheduler.get_task_waiting_reason("shell-only") is None

    (claim,) = scheduler.claim_tasks(node_id="old-node", executor_ids=[AGENT])
    assert claim["task_spec"]["task_id"] == "shell-only"
    assert_waiting_for_upgrade(scheduler, run_id, attempts=1)
    scheduler.cancel_task(project_id=PROJECT, task_id="shell-only")

    register(scheduler, "new-node", worker_capabilities=[DIRECT_EXEC])
    assert scheduler.get_task_waiting_reason("candidate") is None
    assert scheduler.claim_tasks(node_id="old-node", executor_ids=[AGENT]) == []
    (claim,) = scheduler.claim_tasks(node_id="new-node", executor_ids=[AGENT])
    assert claim["task_spec"]["verification"]["commands"] == [shell, direct]


def test_old_worker_can_claim_without_verification_commands(broker):
    scheduler, run_id = broker
    register(scheduler, "old-node")
    spec = task(run_id, "git status")
    spec["verification"] = {"commands": [], "allow_empty": True}
    submit(scheduler, run_id, spec)

    assert scheduler.get_task_waiting_reason("candidate") is None
    (claim,) = scheduler.claim_tasks(node_id="old-node", executor_ids=[AGENT])
    assert claim["task_spec"]["verification"] == spec["verification"]


def test_queue_and_claim_consider_each_workers_shell(broker):
    scheduler, run_id = broker
    register(scheduler, "windows-node", host_os="windows")
    submit(scheduler, run_id, task(run_id, 'git diff "%TEMP%"'))
    assert scheduler.claim_tasks(node_id="windows-node", executor_ids=[AGENT]) == []
    assert_waiting_for_upgrade(scheduler, run_id)

    register(scheduler, "linux-node")
    assert scheduler.get_task_waiting_reason("candidate") is None
    (claim,) = scheduler.claim_tasks(node_id="linux-node", executor_ids=[AGENT])
    assert claim["task_spec"]["task_id"] == "candidate"


def test_invalid_legacy_checks_still_get_a_preflight_diagnosis(broker):
    scheduler, run_id = broker
    register(scheduler, "old-node")
    store_legacy_task(scheduler, task(run_id, "git status\ngit diff --check"))

    assert scheduler.claim_tasks(node_id="old-node", executor_ids=[AGENT]) == []
    assert scheduler.storage.query_one("SELECT status FROM tasks") == {"status": "NEEDS_DECISION"}
    assert scheduler.get_run(run_id)["total_attempts"] == 0
    (event,) = scheduler.list_task_events("candidate")
    assert event["payload"]["kind"] == "invalid_verification"


def test_retry_to_older_worker_waits_until_it_declares_capability(broker):
    scheduler, run_id = broker
    register(scheduler, "new-node", worker_capabilities=[DIRECT_EXEC])
    register(scheduler, "other-node", agent_id="other-agent", worker_capabilities=[])
    submit(scheduler, run_id, task(run_id, POSIX_LITERAL))
    (first_claim,) = scheduler.claim_tasks(node_id="new-node", executor_ids=[AGENT])
    scheduler.cancel_task(project_id=PROJECT, task_id="candidate")

    scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate", next_target_agent="other-agent")
    attempts = scheduler.get_run(run_id)["total_attempts"]
    assert scheduler.claim_tasks(node_id="other-node", executor_ids=["other-agent"]) == []
    assert_waiting_for_upgrade(scheduler, run_id, agent_id="other-agent", attempts=attempts)
    assert scheduler.claim_tasks(node_id="new-node", executor_ids=[AGENT]) == []

    register(scheduler, "other-node", agent_id="other-agent", worker_capabilities=[DIRECT_EXEC])
    (claim,) = scheduler.claim_tasks(node_id="other-node", executor_ids=["other-agent"])
    assert claim["attempt_no"] == first_claim["attempt_no"] + 1
    assert claim["task_spec"]["target_agent"] == "other-agent"


def test_mcp_shorthand_input_requires_capability_even_at_exhausted_budget(broker):
    scheduler, run_id = broker
    register(scheduler, "old-node")
    brain_id = "planner"
    scheduler.create_brain(brain_id, "Planner", [PROJECT])
    scheduler.set_run_owner(run_id, brain_id)
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {brain_id: [AGENT]}})
    raw = sample_task(project_id=PROJECT, run_id=run_id, task_id="candidate", title="Verify", target_agent=AGENT)
    raw["verification"] = {"commands": [POSIX_LITERAL]}
    spec = normalize_task_spec(raw, project_id=PROJECT, run_id=run_id)
    result = scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[spec], brain_id=brain_id)
    assert result["queued_task_ids"] == ["candidate"]
    max_attempts = scheduler.get_project(PROJECT)["config"]["guardrails"]["max_total_attempts_per_run"]
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE runs SET total_attempts = ? WHERE run_id = ?", (max_attempts, run_id))

    assert scheduler.claim_tasks(node_id="unknown-node", executor_ids=[AGENT]) == []
    assert scheduler.claim_tasks(node_id="old-node", executor_ids=[AGENT]) == []
    assert_waiting_for_upgrade(scheduler, run_id, attempts=max_attempts)
