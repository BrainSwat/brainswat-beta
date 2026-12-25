"""Broker admission and recovery against Worker verification profiles."""

from __future__ import annotations

import time

import pytest
from helpers import NO_GAPS, make_report, passing_result, sample_project_cfg, sample_task

from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.brains import BrainOwnershipError
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.verification_commands import VerificationCommandError


PROJECT = "preflight"
AGENT = "linux-agent"
WINDOWS_AGENT = "windows-agent"


@pytest.fixture
def broker(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    scheduler = BrokerScheduler(storage, config)
    scheduler.register_project(sample_project_cfg(PROJECT))
    run_id = scheduler.create_or_update_run(project_id=PROJECT, goal="Verify commands")["run_id"]
    try:
        yield scheduler, run_id
    finally:
        storage.close()


def register(scheduler, node_id, host_os, *, agent_id=AGENT, **fields):
    scheduler.register_worker({
        "schema_version": "1.0",
        "node_id": node_id,
        "host_os": host_os,
        "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": agent_id,
            "executor_type": "mock",
            "adapter_mode": "mock",
            "permission_gaps": NO_GAPS,
            "health": "READY",
            "capabilities": [],
            "max_concurrency": 1,
            "current_load": 0,
        }],
        **fields,
    })


def task(run_id, cmd, *, task_id="candidate", agent_id=AGENT, **check_fields):
    spec = sample_task(
        project_id=PROJECT, run_id=run_id, task_id=task_id, title="Verify candidate",
        target_agent=agent_id, verify_cmd=cmd,
    )
    spec["verification"]["commands"][0].update(check_fields)
    return spec


def submit(scheduler, run_id, *specs):
    return scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=list(specs))


def store_legacy_task(scheduler, spec):
    now = utc_now_iso()
    with scheduler.storage.transaction() as conn:
        conn.execute(
            """
            INSERT INTO tasks (task_id, project_id, run_id, title, task_type, target_agent,
                               spec_json, status, created_at, updated_at, max_retries)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?, 1)
            """,
            (
                spec["task_id"], spec["project_id"], spec["run_id"], spec["title"],
                spec["task_type"], spec["target_agent"], scheduler.storage.dumps(spec), now, now,
            ),
        )


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize(("command", "message"), [
    ("Run focused tests for the affected module.", "executable command"),
    ("python -V\r\npython -m pytest", "Split lines"),
    ("python -V\r", "Split lines"),
])
def test_validate_and_submit_check_raw_command_before_writing(broker, required, command, message):
    scheduler, run_id = broker
    good = task(run_id, "python -V", task_id="good")
    invalid = task(run_id, command, required=required)
    for check in (scheduler.validate_task_dag, scheduler.submit_task_dag):
        with pytest.raises(VerificationCommandError, match=f"candidate.*unit-tests.*{message}"):
            check(project_id=PROJECT, run_id=run_id, tasks=[good, invalid])
    assert scheduler.storage.query_one("SELECT 1 FROM tasks") is None
    assert scheduler.get_run(run_id)["total_attempts"] == 0


def test_inherited_commands_are_checked_against_target_inventory(broker):
    scheduler, run_id = broker
    register(scheduler, "linux-node", "linux", verification_programs=["python"])
    spec = task(run_id, "python -V")
    defaults = [{**spec["verification"]["commands"][0], "name": "default-smoke", "cmd": "git diff --check"}]
    scheduler.set_default_verification_commands(PROJECT, defaults)
    spec["verification"]["commands"] = []
    with pytest.raises(VerificationCommandError, match="candidate.*default-smoke.*linux-node.*'git'.*PATH"):
        submit(scheduler, run_id, spec)
    assert scheduler.storage.query_one("SELECT 1 FROM tasks") is None
    register(scheduler, "linux-node", "linux", verification_programs=["python", "git"])
    assert submit(scheduler, run_id, spec)["queued_task_ids"] == ["candidate"]


@pytest.mark.parametrize(("command", "message"), [
    ("Verify that every test passes.", "executable command"),
    ("python -V\npython -m pytest", "Split lines"),
])
def test_inherited_invalid_optional_check_is_refused(broker, command, message):
    scheduler, run_id = broker
    spec = task(run_id, command, name="optional-default", required=False)
    config = scheduler.get_project(PROJECT)["config"]
    config["default_verification_commands"] = spec["verification"]["commands"]
    # Existing projects may have persisted defaults before the command schema rejected newlines.
    with scheduler.storage.transaction() as conn:
        conn.execute(
            "UPDATE projects SET config_json = ? WHERE project_id = ?", (scheduler.storage.dumps(config), PROJECT),
        )
    spec["verification"]["commands"] = []
    with pytest.raises(VerificationCommandError, match=f"candidate.*optional-default.*{message}"):
        submit(scheduler, run_id, spec)
    assert scheduler.storage.query_one("SELECT 1 FROM tasks") is None


@pytest.mark.parametrize(("host_os", "programs", "command", "shell", "allowed"), [
    ("linux", [], "git diff --check", False, False),
    ("linux", ["python"], "PYTHON -V", False, False),
    ("linux", [], "echo hello", False, False),
    ("linux", [], "echo hello", True, True),
    ("linux", ["git"], "echo hello && git diff --check", True, True),
    ("linux", [], "./tools/check.sh", False, True),
    ("windows", [], "DIR", False, False),
    ("windows", [], "DIR", True, True),
    ("windows", ["gIt.ExE"], "GIT diff --check", False, True),
    ("windows", ["git.exe"], "GIT.CMD diff --check", False, False),
    ("windows", [], r"tools\check.cmd", False, True),
    ("windows", None, "git diff --check", False, True),
    ("windows", None, "git diff %TEMP%", False, False),
])
def test_lookup_uses_worker_os_inventory_and_shell_mode(broker, host_os, programs, command, shell, allowed):
    scheduler, run_id = broker
    inventory = {} if programs is None else {"verification_programs": programs}
    register(scheduler, "target-node", host_os, **inventory)
    spec = task(run_id, command, shell=shell)
    if allowed:
        assert submit(scheduler, run_id, spec)["task_ids"] == ["candidate"]
    else:
        with pytest.raises(VerificationCommandError, match="candidate.*unit-tests.*target-node"):
            submit(scheduler, run_id, spec)
        assert scheduler.storage.query_one("SELECT 1 FROM tasks") is None


def test_offline_and_unregistered_agents_defer_lookup(broker):
    scheduler, run_id = broker
    register(scheduler, "stale-node", "linux", verification_programs=[])
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE worker_nodes SET last_seen_at = ?", (time.time() - 600,))
    assert submit(
        scheduler, run_id, task(run_id, "git diff --check"), task(
            run_id, "git diff --check", task_id="unregistered", agent_id="unknown-agent",
        ),
    )["queued_task_ids"] == ["candidate", "unregistered"]


def test_only_compatible_node_claims_unpinned_task(broker):
    scheduler, run_id = broker
    register(scheduler, "linux-node", "linux", verification_programs=["git"])
    register(scheduler, "windows-node", "windows", verification_programs=["git.exe"])
    spec = task(run_id, "git diff %TEMP%")  # %TEMP% is literal for direct execution on Linux.
    assert submit(scheduler, run_id, spec)["queued_task_ids"] == ["candidate"]
    assert scheduler.claim_tasks(node_id="windows-node", executor_ids=[AGENT]) == []
    assert scheduler.get_run(run_id)["total_attempts"] == 0
    (claim,) = scheduler.claim_tasks(node_id="linux-node", executor_ids=[AGENT])
    assert claim["attempt_no"] == 1


@pytest.mark.parametrize(("command", "hint"), [
    ("git diff --check\rgit status --short", "Split lines into separate entries"),
    ("git diff --check\ngit status --short", "Split lines into separate entries"),
    ("git diff --check\r\ngit status --short", "Split lines into separate entries"),
    ("Verify that git status --short reports a clean worktree.", "Expected an executable command"),
])
@pytest.mark.parametrize("recovery", ["retry", "continue"])
def test_legacy_invalid_task_is_held_until_amended(broker, command, hint, recovery):
    scheduler, run_id = broker
    register(scheduler, "linux-node", "linux", verification_programs=["git"])
    register(scheduler, "windows-node", "windows", verification_programs=["git.exe"])
    spec = task(run_id, "git diff %TEMP%")  # This earlier check fails only on Windows.
    spec["verification"]["commands"].append({
        "name": "legacy-check-label", "cmd": command, "required": True,
    })
    store_legacy_task(scheduler, spec)
    subscriber = scheduler.subscribe_events()

    def stored():
        return scheduler.storage.query_one("SELECT * FROM tasks WHERE task_id = 'candidate'")

    def recover(verification, *, brain_id=None):
        kwargs = {
            "project_id": PROJECT, "task_id": "candidate", "spec_patch": {"verification": verification},
            "brain_id": brain_id,
        }
        if recovery == "retry":
            return scheduler.retry_failed_task(**kwargs)
        return scheduler.continue_task_session(**kwargs, message="Use separate commands.")

    assert scheduler.claim_tasks(node_id="windows-node", executor_ids=[AGENT]) == []
    held = stored()
    assert held["status"] == "NEEDS_DECISION"
    assert held["current_lease_id"] is None
    assert held["attempt_no"] == held["max_retries"] == 1
    assert scheduler.get_run(run_id)["total_attempts"] == 0
    assert scheduler.storage.query_one("SELECT 1 FROM attempts") is None
    assert scheduler.storage.query_one("SELECT 1 FROM leases") is None
    event = subscriber.get_nowait()
    assert event["event_type"] == "task.needs_decision"
    assert (event["project_id"], event["run_id"], event["task_id"]) == (PROJECT, run_id, "candidate")
    assert event["payload"]["kind"] == "invalid_verification"
    assert event["payload"]["field"] == "verification.commands.1.cmd"
    assert hint in event["summary"]
    assert "git status --short" not in repr(event)
    assert "legacy-check-label" not in repr(event)

    for node_id in ("windows-node", "linux-node"):
        assert scheduler.claim_tasks(node_id=node_id, executor_ids=[AGENT]) == []
    with pytest.raises(VerificationCommandError, match=hint):
        recover(spec["verification"])
    assert stored() == held
    assert subscriber.empty()
    assert scheduler.list_task_events("candidate") == [event]

    verification = task(run_id, "git diff --check")["verification"]
    verification["commands"].append({"name": "status-check", "cmd": "git status --short", "required": True})
    with pytest.raises(BrainOwnershipError, match="Only the owning Brain"):
        recover(verification, brain_id="other-brain")
    assert stored() == held
    assert subscriber.empty()
    assert scheduler.list_task_events("candidate") == [event]

    result = recover(verification)
    assert result["status"] == "QUEUED"
    assert result["new_attempt_no"] == 1
    assert stored()["max_retries"] == 1
    (claim,) = scheduler.claim_tasks(node_id="windows-node", executor_ids=[AGENT])
    assert claim["attempt_no"] == 1
    assert claim["task_spec"]["verification"] == verification
    assert scheduler.get_run(run_id)["total_attempts"] == 1
    reported = scheduler.submit_report(make_report(
        claim, idempotency_key="repaired-checks",
        verification_results=[passing_result(check["name"], check["cmd"]) for check in verification["commands"]],
    ))
    assert reported == {"accepted_report": True, "task_status": "IN_REVIEW", "attempt_no": 1}


@pytest.mark.parametrize(("second_command", "field", "hint"), [
    ("Verify that git passed.", "verification.commands.1.cmd", "Expected an executable command"),
    ("git diff %TEMP%", "verification.commands", "No supported OS accepts all verification commands together"),
])
def test_legacy_mixed_platform_checks_report_the_actual_problem(broker, second_command, field, hint):
    scheduler, run_id = broker
    register(scheduler, "linux-node", "linux", verification_programs=["git"])
    register(scheduler, "windows-node", "windows", verification_programs=["git.exe"])
    spec = task(run_id, "git diff $TEMP")  # A direct command with a literal dollar on Windows.
    spec["verification"]["commands"].append({"name": "second-check", "cmd": second_command, "required": True})
    store_legacy_task(scheduler, spec)

    assert scheduler.claim_tasks(node_id="linux-node", executor_ids=[AGENT]) == []
    assert scheduler.storage.query_one("SELECT status FROM tasks") == {"status": "NEEDS_DECISION"}
    (event,) = scheduler.list_task_events("candidate")
    assert event["event_type"] == "task.needs_decision"
    assert event["payload"]["field"] == field
    assert hint in event["summary"]
    assert "git diff $TEMP" not in repr(event)
    assert second_command not in repr(event)
    assert "second-check" not in repr(event)
    if field == "verification.commands":
        assert "linux: verification.commands.0.cmd" in event["summary"]
        assert "windows: verification.commands.1.cmd" in event["summary"]


@pytest.mark.parametrize("recovery", ["retry", "continue"])
@pytest.mark.parametrize("missing_attempt", [False, True])
def test_recovery_allocates_a_new_attempt_after_a_lease(broker, recovery, missing_attempt):
    scheduler, run_id = broker
    register(scheduler, "linux-node", "linux", verification_programs=["git"])
    submit(scheduler, run_id, task(run_id, "git diff --check"))
    (first_claim,) = scheduler.claim_tasks(node_id="linux-node", executor_ids=[AGENT])
    report = scheduler.submit_report(make_report(
        first_claim, idempotency_key="blocked-after-lease", status="BLOCKED_NEEDS_DECISION",
        verification_results=[passing_result(cmd="git diff --check")],
    ))
    assert report["task_status"] == "NEEDS_DECISION"
    if missing_attempt:
        with scheduler.storage.transaction() as conn:
            conn.execute("DELETE FROM attempts WHERE lease_id = ?", (first_claim["lease_id"],))

    if recovery == "retry":
        result = scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate")
    else:
        result = scheduler.continue_task_session(project_id=PROJECT, task_id="candidate", message="Proceed.")
    assert result["status"] == "QUEUED"
    assert result["new_attempt_no"] == 2
    (second_claim,) = scheduler.claim_tasks(node_id="linux-node", executor_ids=[AGENT])
    assert second_claim["attempt_no"] == 2
    assert scheduler.storage.query_all("SELECT attempt_no FROM leases ORDER BY attempt_no") == [
        {"attempt_no": 1}, {"attempt_no": 2},
    ]


@pytest.mark.parametrize(("command", "windows_programs"), [
    ("git diff %TEMP%", ["git.exe"]),
    ("git diff --check", []),
])
def test_legacy_task_waits_for_a_compatible_node(broker, command, windows_programs):
    scheduler, run_id = broker
    register(scheduler, "windows-node", "windows", verification_programs=windows_programs)
    store_legacy_task(scheduler, task(run_id, command))
    subscriber = scheduler.subscribe_events()

    assert scheduler.claim_tasks(node_id="windows-node", executor_ids=[AGENT]) == []
    assert scheduler.storage.query_one("SELECT status FROM tasks") == {"status": "QUEUED"}
    assert scheduler.get_run(run_id)["total_attempts"] == 0
    assert subscriber.empty()

    register(scheduler, "linux-node", "linux", verification_programs=["git"])
    (claim,) = scheduler.claim_tasks(node_id="linux-node", executor_ids=[AGENT])
    assert claim["attempt_no"] == 1
    assert claim["task_spec"]["verification"]["commands"][0]["cmd"] == command


def test_all_eligible_workers_report_why_they_cannot_run_a_check(broker):
    scheduler, run_id = broker
    register(scheduler, "linux-node", "linux", verification_programs=[])
    register(scheduler, "windows-node", "windows", verification_programs=[])
    spec = task(run_id, "git diff --check")
    with pytest.raises(VerificationCommandError, match="candidate.*unit-tests.*linux-node.*windows-node.*PATH"):
        submit(scheduler, run_id, spec)
    assert scheduler.storage.query_one("SELECT 1 FROM tasks") is None

    # An eligible Worker with no PATH snapshot can still check the program at execution time.
    register(scheduler, "windows-node", "windows")
    assert submit(scheduler, run_id, spec)["queued_task_ids"] == ["candidate"]
    assert scheduler.claim_tasks(node_id="linux-node", executor_ids=[AGENT]) == []
    (claim,) = scheduler.claim_tasks(node_id="windows-node", executor_ids=[AGENT])
    assert claim["attempt_no"] == 1


def test_managed_executor_route_excludes_other_registrations(broker):
    scheduler, run_id = broker
    register(scheduler, "linux-node", "linux", verification_programs=["git"])
    register(scheduler, "windows-node", "windows", verification_programs=[])
    scheduler.upsert_node_executor("windows-node", {"agent_id": AGENT, "executor_type": "mock"})
    with pytest.raises(VerificationCommandError, match="windows-node.*'git'.*PATH"):
        submit(scheduler, run_id, task(run_id, "git diff --check"))


def test_identical_dag_replay_survives_inventory_change(broker):
    scheduler, run_id = broker
    spec = task(run_id, "git diff --check")
    register(scheduler, "target-node", "linux", verification_programs=["git"])
    assert submit(scheduler, run_id, spec)["queued_task_ids"] == ["candidate"]
    register(scheduler, "target-node", "linux", verification_programs=[])
    scheduler.validate_task_dag(project_id=PROJECT, run_id=run_id, tasks=[spec])
    assert submit(scheduler, run_id, spec)["queued_task_ids"] == []
    with pytest.raises(VerificationCommandError, match="'git'.*PATH"):
        submit(scheduler, run_id, spec, task(run_id, "git diff --check", task_id="new-task"))
    assert scheduler.storage.query_all("SELECT task_id FROM tasks") == [{"task_id": "candidate"}]


def test_retry_and_reject_use_patched_command_and_destination(broker):
    scheduler, run_id = broker
    register(scheduler, "linux-node", "linux", verification_programs=["git"])
    register(scheduler, "windows-node", "windows", agent_id=WINDOWS_AGENT, verification_programs=[])
    spec = task(run_id, "git diff --check")
    submit(scheduler, run_id, spec)
    scheduler.cancel_task(project_id=PROJECT, task_id="candidate")

    def stored():
        return scheduler.storage.query_one("SELECT * FROM tasks WHERE task_id = 'candidate'")

    before = stored()
    with pytest.raises(VerificationCommandError, match="windows-node.*'git'.*PATH"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate", next_target_agent=WINDOWS_AGENT)
    assert stored() == before

    # cmd.exe's DIR is a builtin. On sh the uppercase name would require an external program.
    patch = task(run_id, "DIR", shell=True)["verification"]
    retried = scheduler.retry_failed_task(
        project_id=PROJECT, task_id="candidate", next_target_agent=WINDOWS_AGENT, spec_patch={"verification": patch},
    )
    assert retried["new_attempt_no"] == 2
    (claim,) = scheduler.claim_tasks(node_id="windows-node", executor_ids=[WINDOWS_AGENT])
    assert claim["task_spec"]["verification"] == patch
    scheduler.submit_report(make_report(
        claim, idempotency_key="windows-check", verification_results=[passing_result(cmd="DIR")],
    ))

    before = stored()
    with pytest.raises(VerificationCommandError, match="linux-node.*'DIR'.*PATH"):
        scheduler.reject_and_requeue_task(
            project_id=PROJECT, task_id="candidate", next_target_agent=AGENT, review_feedback="Please revise",
        )
    assert stored() == before
    result = scheduler.reject_and_requeue_task(project_id=PROJECT, task_id="candidate", review_feedback="Please revise")
    assert result["new_attempt_no"] == 3
