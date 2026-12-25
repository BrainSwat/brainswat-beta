"""Permission levels, the Broker's side: which task may start, who is asked, and what an answer changes."""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from ma_brain.handoff_policy import build_compact_snapshot, compact_event
from ma_broker.scheduling.common import ACTIONABLE_EVENT_TYPES, PolicyViolationError, StateConflictError
from ma_broker.scheduling.inbox import operator_sees
from ma_broker.scheduling.task_permission import permission_wait
from ma_broker.server import create_broker_app
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.permission_levels import LEVELS, PERMISSION_CAPABILITY
from ma_core.schemas import SchemaValidationError, validate_payload
from ma_core.serve import create_unified_app
from ma_worker.discovery import WORKER_CAPABILITIES
from tests.helpers import NO_GAPS, make_report, sample_project_cfg, sample_task

PROJECT, AGENT = "demo", "coder"
# Claude Code on a machine without a system sandbox, as its Worker reports it.
WINDOWS_GAPS = {"read": [], "edit": ["write", "network"], "edit_net": ["write"], "full": []}


def register(sched, node="node", agent=AGENT, *, gaps=NO_GAPS, capabilities=(PERMISSION_CAPABILITY,)) -> None:
    """`gaps=None` and no capability: a Worker that predates the levels."""
    sched.register_worker({
        "schema_version": "1.0", "node_id": node, "host_os": "linux", "reported_at": utc_now_iso(),
        "worker_capabilities": list(capabilities),
        "executors": [{
            "agent_id": agent, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["code_edit"], "current_load": 0, "max_concurrency": 4,
            **({} if gaps is None else {"permission_gaps": gaps}),
        }],
    })


def register_old(sched, node="node") -> None:
    register(sched, node, gaps=None, capabilities=())


def submit(sched, run_id, *task_ids, brain_id=None, granted=False, accept_gaps=False, **fields) -> None:
    sched.submit_task_dag(
        project_id=PROJECT, run_id=run_id, brain_id=brain_id, granted=granted, accept_gaps=accept_gaps, tasks=[
            {**sample_task(project_id=PROJECT, run_id=run_id, task_id=tid, title=f"Task {tid}", target_agent=AGENT), **fields}
            for tid in task_ids or ("one",)
        ],
    )


def claim(sched, node="node", max_items=1) -> list[dict]:
    """What the node gets. No spec names a level: a Worker that predates the field would refuse the spec."""
    items = sched.claim_tasks(node_id=node, executor_ids=[AGENT], max_items=max_items)
    for item in items:
        validate_payload("task-spec.schema.json", item["task_spec"])
        assert "permission_level" not in json.dumps(item)
    return items


def stop(sched, item, level="edit_net", session="session-1") -> None:
    """The agent ends its attempt because it may do too little; what it did is pushed."""
    report = make_report(item, idempotency_key=f"stop-{item['lease_id']}", status="BLOCKED_NEEDS_DECISION")
    sched.submit_report({
        **report, "session_id": session, "needs_permission": {"level": level, "reason": "npm install has no network"},
    })


def waiting(sched, task_id="one") -> dict | None:
    return sched.get_task_waiting_reason(task_id)


def ran(sched, task_id="one") -> dict:
    row = sched.storage.query_one(
        "SELECT permission_json FROM attempts WHERE task_id = ? ORDER BY attempt_no DESC LIMIT 1", (task_id,),
    )
    return json.loads(row["permission_json"])


def stored_spec(sched, task_id="one") -> dict:
    return json.loads(sched.storage.query_one("SELECT spec_json FROM tasks WHERE task_id = ?", (task_id,))["spec_json"])


@pytest.fixture
def broker(tmp_path):
    sched = create_broker_app(BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)).state.scheduler
    sched.register_project(sample_project_cfg(max_retries_per_task=6, max_consecutive_failures=9))
    run_id = sched.create_or_update_run(project_id=PROJECT, goal="levels")["run_id"]
    yield sched, run_id
    sched.storage.close()


@pytest.mark.parametrize(("level", "ceiling", "granted", "gaps", "accepted", "outdated", "cause"), [
    ("read", "read", None, [], [], False, None),
    ("edit", "edit_net", None, [], [], False, None),
    ("edit_net", "edit_net", None, [], [], False, None),
    ("edit_net", "edit", None, [], [], False, "above_ceiling"),
    ("edit_net", "edit", "edit_net", [], [], False, None),
    ("full", "edit", "edit_net", [], [], False, "above_ceiling"),  # a lower grant does not reach it
    ("full", "edit_net", "full", [], [], False, None),
    ("edit", "edit_net", None, ["network"], [], False, "not_guaranteed"),
    ("edit", "edit_net", None, ["network"], ["network"], False, None),
    ("edit", "edit_net", None, ["write", "network"], ["network"], False, "not_guaranteed"),  # the gaps grew
    ("edit_net", "edit", None, ["write"], [], False, "above_ceiling"),  # both: the gaps are named too
    ("edit", "edit_net", None, ["unknown"], [], True, "not_guaranteed"),
    ("edit", "edit_net", None, ["unknown"], ["unknown"], True, None),
    ("full", "full", None, None, [], True, "worker_outdated"),
    ("full", "full", None, None, [], False, "not_supported"),
])
def test_the_gate(level, ceiling, granted, gaps, accepted, outdated, cause):
    wait = permission_wait(level, ceiling=ceiling, granted=granted, gaps=gaps, accepted=accepted, outdated=outdated)
    if cause is None:
        assert wait is None
    else:
        open_gaps = [gap for gap in gaps or [] if gap not in accepted]
        assert wait == {"cause": cause, "level": level, "ceiling": ceiling, "gaps": open_gaps}


def test_an_agents_ceiling_and_accepted_limits(broker):
    sched, _ = broker
    assert sched.agent_permission("nobody", PROJECT) == {
        "ceiling": "edit_net", "gaps": {}, "accepted": {}, "worker_outdated": False,
    }
    register(sched, gaps=WINDOWS_GAPS)
    assert sched.agent_permission(AGENT, PROJECT)["gaps"] == WINDOWS_GAPS
    with pytest.raises(ValueError, match="confirm"):
        sched.set_agent_permission(AGENT, PROJECT, ceiling="full")
    assert sched.agent_permission(AGENT, PROJECT)["ceiling"] == "edit_net"
    assert sched.set_agent_permission(AGENT, PROJECT, ceiling="full", confirm=True)["ceiling"] == "full"
    settings = sched.set_agent_permission(AGENT, PROJECT, ceiling="edit", accept="edit")
    assert (settings["ceiling"], settings["accepted"]) == ("edit", {"edit": ["write", "network"]})
    assert sched.set_agent_permission(AGENT, PROJECT, ceiling="read")["accepted"] == settings["accepted"]
    for wrong in ({}, {"ceiling": "root"}, {"accept": "all"}):
        with pytest.raises(ValueError):
            sched.set_agent_permission(AGENT, PROJECT, **wrong)

    register_old(sched)
    settings = sched.agent_permission(AGENT, PROJECT)
    assert settings["worker_outdated"] is True
    assert settings["gaps"] == {"read": [], "edit": ["unknown"], "edit_net": ["unknown"]}


def test_a_named_level_and_the_sandbox_mode_agree_and_the_lower_one_holds(broker):
    sched, run_id = broker
    for task_id, fields, level, sandbox_mode, clean in (
        ("none", {}, None, "workspace-write", None),
        ("net", {"permission_level": "edit_net"}, "edit_net", "workspace-write", None),
        ("read", {"permission_level": "read"}, "read", "read-only", True),
        ("both", {"permission_level": "full", "sandbox_mode": "read-only"}, "read", "read-only", None),
    ):
        for _ in range(2):  # sending it again is the same submission
            submit(sched, run_id, task_id, **fields)
        spec = stored_spec(sched, task_id)
        assert (spec.get("permission_level"), spec["sandbox_mode"]) == (level, sandbox_mode)
        assert spec["verification"].get("require_clean_git_diff") is clean
    with pytest.raises(SchemaValidationError):
        submit(sched, run_id, "wrong", permission_level="root")


def test_a_task_that_names_no_level_runs_at_the_ceiling_without_asking(broker):
    sched, run_id = broker
    register(sched)
    for ceiling in ("edit_net", "edit"):
        sched.set_agent_permission(AGENT, PROJECT, ceiling=ceiling)
        submit(sched, run_id, ceiling)
        assert waiting(sched, ceiling) is None
        assert inbox(sched) == []
        (item,) = claim(sched)
        assert item["permission"] == {"level": ceiling}
        assert ran(sched, ceiling) == {"level": ceiling, "requested": "edit_net", "gaps": []}
        assert "permission_level" not in stored_spec(sched, ceiling)
    submit(sched, run_id, "named", permission_level="edit_net")  # the same work, with the level named
    assert (waiting(sched, "named")["cause"], waiting(sched, "named")["level"]) == ("above_ceiling", "edit_net")
    assert claim(sched) == []


def test_work_on_code_does_not_start_on_an_agent_that_may_only_look(broker):
    """It could not write a file there, so it asks for `edit` although it names no level; `lower` is no answer to that."""
    sched, run_id = broker
    register(sched)
    sched.set_agent_permission(AGENT, PROJECT, ceiling="read")
    submit(sched, run_id, "look", task_type="RESEARCH", sandbox_mode="read-only")
    assert claim(sched)[0]["permission"] == {"level": "read"}
    submit(sched, run_id, granted=True)  # dispatched by hand, but nobody picked a level
    assert waiting(sched) == {
        "reason": "permission", "agent_id": AGENT, "cause": "above_ceiling", "level": "edit", "ceiling": "read", "gaps": [],
    }
    assert claim(sched) == []
    assert sched.storage.query_one("SELECT 1 FROM attempts WHERE task_id = 'one'") is None
    (item,) = inbox(sched)
    assert [action["id"] for action in item["actions"]] == ["allow", "drop"]
    with pytest.raises(StateConflictError):
        sched.decide_task_permission("one", "lower")
    assert sched.decide_task_permission("one", "allow")["waiting"] is None
    (work,) = claim(sched)
    assert (work["permission"], work["task_spec"]["sandbox_mode"]) == ({"level": "edit"}, "workspace-write")
    submit(sched, run_id, "two")
    assert waiting(sched, "two")["cause"] == "above_ceiling", "it was allowed for one task"


def test_a_named_level_above_the_ceiling_waits_and_holds_nothing_else_up(broker):
    sched, run_id = broker
    register(sched)
    submit(sched, run_id, "one", permission_level="full")
    submit(sched, run_id, "two", "three")
    wait = {"cause": "above_ceiling", "level": "full", "ceiling": "edit_net", "gaps": []}
    assert waiting(sched) == {"reason": "permission", "agent_id": AGENT, **wait}
    assert [item["task_spec"]["task_id"] for item in claim(sched, max_items=5)] == ["two", "three"]
    assert waiting(sched)["cause"] == "above_ceiling"
    assert sched.storage.query_one("SELECT status FROM tasks WHERE task_id = 'one'")["status"] == "QUEUED"
    assert sched.storage.query_one("SELECT COUNT(*) AS n FROM leases")["n"] == 2
    items = sched.get_operator_inbox(PROJECT, now_ts=time.time() + 7200)["items"]
    assert [item["kind"] for item in items if item["task_id"] == "one"] == ["permission"], "waiting is not being stuck"
    sched.set_agent_permission(AGENT, PROJECT, ceiling="full", confirm=True)
    assert claim(sched)[0]["permission"] == {"level": "full"}


def test_a_level_the_operator_picked_by_hand_is_allowed_for_that_task(broker):
    sched, run_id = broker
    register(sched)
    submit(sched, run_id, "one", permission_level="full", granted=True)
    submit(sched, run_id, "two", permission_level="full")
    assert [item["permission"] for item in claim(sched, max_items=5)] == [{"level": "full"}]
    assert sched.agent_permission(AGENT, PROJECT)["ceiling"] == "edit_net"


def test_limits_an_agent_cannot_hold_are_asked_about_once_and_again_when_they_grow(broker):
    sched, run_id = broker
    register(sched, gaps={**NO_GAPS, "edit_net": ["write"]})
    submit(sched, run_id)
    assert waiting(sched) == {
        "reason": "permission", "agent_id": AGENT, "cause": "not_guaranteed", "level": "edit_net", "ceiling": "edit_net",
        "gaps": ["write"],
    }
    assert claim(sched) == []
    submit(sched, run_id, "two", accept_gaps=True)  # its dispatch dialog said so
    assert sched.agent_permission(AGENT, PROJECT)["accepted"] == {"edit_net": ["write"]}
    assert len(claim(sched, max_items=5)) == 2
    assert ran(sched) == {"level": "edit_net", "requested": "edit_net", "gaps": ["write"]}

    register(sched, gaps={**NO_GAPS, "edit_net": ["write", "network"]})
    submit(sched, run_id, "three")
    assert waiting(sched, "three")["gaps"] == ["network"]
    assert claim(sched) == []
    sched.decide_task_permission("three", "allow")
    submit(sched, run_id, "four")
    assert (waiting(sched, "four"), inbox(sched)) == (None, []), "one answer holds for the agent's next task too"
    assert len(claim(sched, max_items=5)) == 2


def test_an_acceptance_can_be_taken_back_and_the_next_task_asks_again(broker):
    sched, run_id = broker
    register(sched, gaps=WINDOWS_GAPS)
    sched.set_agent_permission(AGENT, PROJECT, ceiling="edit_net", accept="edit")
    submit(sched, run_id, "running", "queued", accept_gaps=True)
    (running,) = claim(sched)
    assert waiting(sched, "queued") is None

    kept = sched.set_agent_permission(AGENT, PROJECT, withdraw="edit_net")
    assert (kept["ceiling"], kept["accepted"]) == ("edit_net", {"edit": ["write", "network"]}), "only that level"
    assert waiting(sched, "queued")["cause"] == "not_guaranteed"
    assert claim(sched) == []
    # What runs already goes on: its report is taken as any other.
    sched.submit_report(make_report(running, idempotency_key="done"))
    assert sched.storage.query_one("SELECT status FROM tasks WHERE task_id = 'running'")["status"] == "IN_REVIEW"

    sched.decide_task_permission("queued", "allow")
    assert claim(sched)[0]["task_spec"]["task_id"] == "queued"
    assert sched.set_agent_permission(AGENT, PROJECT, withdraw="read")["accepted"] == {
        "edit": ["write", "network"], "edit_net": ["write"],
    }, "nothing was accepted there"
    for wrong in ({}, {"withdraw": "root"}, {"accept": "edit", "withdraw": "edit"}):
        with pytest.raises(ValueError):
            sched.set_agent_permission(AGENT, PROJECT, **wrong)


def test_the_machine_a_task_goes_to_decides_about_the_limits(broker):
    sched, run_id = broker
    register(sched, "sandboxed")
    register(sched, "bare", gaps=WINDOWS_GAPS)
    submit(sched, run_id)
    assert waiting(sched) is None  # one of its machines can start it
    assert claim(sched, "bare") == []
    assert len(claim(sched, "sandboxed")) == 1


def test_an_older_worker_runs_as_before_once_the_operator_accepted_that(broker):
    sched, run_id = broker
    register_old(sched)
    submit(sched, run_id, "read", permission_level="read")
    submit(sched, run_id, "one")
    submit(sched, run_id, "full", permission_level="full", granted=True)
    assert waiting(sched)["gaps"] == ["unknown"]
    sched.set_agent_permission(AGENT, PROJECT, accept="edit_net")
    items = claim(sched, max_items=5)
    assert [item["task_spec"]["task_id"] for item in items] == ["read", "one"]
    assert all("permission" not in item for item in items)
    assert ran(sched) == {
        "level": "edit_net", "requested": "edit_net", "gaps": ["unknown"], "not_applied": "worker_outdated",
    }
    # `full` was allowed, but this Worker would run it with less and not say so.
    wait = waiting(sched, "full")
    assert (wait["reason"], wait["required_capability"], wait["cause"]) == (
        "worker_upgrade_required", PERMISSION_CAPABILITY, "worker_outdated",
    )
    register(sched)
    assert claim(sched)[0]["permission"] == {"level": "full"}


def test_a_level_the_machine_cannot_run_at_all(broker):
    sched, run_id = broker
    register(sched, gaps={level: [] for level in ("read", "edit", "edit_net")})
    submit(sched, run_id, permission_level="full", granted=True)
    assert waiting(sched)["cause"] == "not_supported"
    assert claim(sched) == []


def test_a_node_without_a_registration_never_gets_full(broker):
    sched, run_id = broker
    submit(sched, run_id, "full", permission_level="full", granted=True)
    submit(sched, run_id, "one")
    (item,) = claim(sched, "unknown-node", max_items=5)
    assert item["task_spec"]["task_id"] == "one"
    assert "permission" not in item


def test_while_the_agent_is_away_only_its_ceiling_is_asked_about(broker):
    sched, run_id = broker
    submit(sched, run_id, "one", permission_level="full")
    submit(sched, run_id, "two")
    submit(sched, run_id, "three", permission_level="full", granted=True)
    assert waiting(sched)["cause"] == "above_ceiling"
    assert [waiting(sched, tid)["reason"] for tid in ("two", "three")] == ["agent_offline", "agent_offline"]


def test_a_raise_goes_on_from_the_pushed_branch_and_the_session(broker):
    sched, run_id = broker
    register(sched)
    submit(sched, run_id, permission_level="edit")
    (item,) = claim(sched)
    stop(sched, item)
    result = sched.retry_failed_task(project_id=PROJECT, task_id="one", permission_level="edit_net")
    assert "waiting" not in result  # within the ceiling
    assert result["start"]["code"] == "branch"
    (again,) = claim(sched)
    assert again["permission"] == {"level": "edit_net"}
    context = again["task_spec"]["context_pack"]
    assert (context["resume_from_branch"], context["resume_session_id"]) == (item["branch"], "session-1")
    # From here on it keeps that level: a retry, a rejection and an automatic retry alike.
    sched.submit_report(make_report(again, idempotency_key="failed", status="FAILED_EXECUTOR"))
    (third,) = claim(sched)
    assert third["permission"] == {"level": "edit_net"}
    sched.submit_report(make_report(third, idempotency_key="done"))
    sched.reject_and_requeue_task(project_id=PROJECT, task_id="one", review_feedback="Once more")
    assert claim(sched)[0]["permission"] == {"level": "edit_net"}


def test_a_planner_asks_for_more_than_the_ceiling_and_only_the_operator_grants_it(broker):
    sched, run_id = broker
    register(sched)
    sched.set_agent_permission(AGENT, PROJECT, ceiling="edit")
    submit(sched, run_id)
    (item,) = claim(sched)
    assert item["permission"] == {"level": "edit"}
    stop(sched, item)
    result = sched.retry_failed_task(project_id=PROJECT, task_id="one", permission_level="edit_net")
    assert (result["waiting"]["cause"], result["waiting"]["level"]) == ("above_ceiling", "edit_net")
    assert claim(sched) == []
    result = sched.retry_failed_task(project_id=PROJECT, task_id="one", permission_level="edit_net", granted=True)
    assert "waiting" not in result
    assert claim(sched)[0]["permission"] == {"level": "edit_net"}


def test_a_read_only_task_stays_one(broker):
    sched, run_id = broker
    register(sched)
    submit(sched, run_id, "look", task_type="RESEARCH", sandbox_mode="read-only")
    submit(sched, run_id, "change")
    for task_id, level in (("look", "edit"), ("change", "read")):
        with pytest.raises(PolicyViolationError):
            sched.retry_failed_task(project_id=PROJECT, task_id=task_id, permission_level=level, granted=True)
    with pytest.raises(ValueError):
        sched.retry_failed_task(project_id=PROJECT, task_id="change", permission_level="root")


def test_what_was_granted_holds_for_the_agent_it_was_granted_for(broker):
    sched, run_id = broker
    for agent in (AGENT, "other"):
        register(sched, f"node-{agent}", agent)
    submit(sched, run_id, permission_level="full", granted=True)
    assert waiting(sched) is None
    result = sched.retry_failed_task(project_id=PROJECT, task_id="one", next_target_agent="other")
    assert (result["waiting"]["agent_id"], result["waiting"]["cause"]) == ("other", "above_ceiling")


def test_a_note_taken_along_keeps_the_level(broker):
    sched, run_id = broker
    register(sched)
    submit(sched, run_id, permission_level="edit")
    (item,) = claim(sched)
    sched.add_task_note(project_id=PROJECT, task_id="one", note_id="note-0001", text="Use the short name")
    sched.submit_report(make_report(item, idempotency_key="failed", status="FAILED_EXECUTOR"))
    assert claim(sched)[0]["permission"] == {"level": "edit"}
    assert stored_spec(sched)["permission_level"] == "edit"


def test_a_follow_up_to_merged_work_asks_for_the_same_level(broker):
    sched, run_id = broker
    register(sched)
    submit(sched, run_id, permission_level="edit")
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE tasks SET status = 'ACCEPTED' WHERE task_id = 'one'")
    first = sched.continue_task_session(project_id=PROJECT, task_id="one", message="And the docs")
    assert stored_spec(sched, first["task_id"])["permission_level"] == "edit"
    second = sched.continue_task_session(
        project_id=PROJECT, task_id="one", message="And publish it", permission_level="full", granted=True,
    )
    assert waiting(sched, second["task_id"])["reason"] == "scope_overlap"  # and not permission


def inbox(sched, kind="permission") -> list[dict]:
    return [item for item in sched.get_operator_inbox(PROJECT)["items"] if item["kind"] == kind]


def test_the_inbox_asks_and_one_answer_settles_both_reasons(broker):
    sched, run_id = broker
    register(sched, gaps=WINDOWS_GAPS)
    sched.set_agent_permission(AGENT, PROJECT, ceiling="edit")
    submit(sched, run_id, permission_level="edit_net")
    (item,) = inbox(sched)
    assert (item["task_id"], item["agent_id"], item["run_id"]) == ("one", AGENT, run_id)
    assert item["reason"] == {"reason": "above_ceiling", "level": "edit_net", "ceiling": "edit", "gaps": ["write"]}
    assert [action["id"] for action in item["actions"]] == ["allow", "lower", "drop"]
    assert sched.decide_task_permission("one", "allow")["waiting"] is None
    assert inbox(sched) == []
    assert claim(sched)[0]["permission"] == {"level": "edit_net"}
    assert sched.agent_permission(AGENT, PROJECT) == {
        "ceiling": "edit", "gaps": WINDOWS_GAPS, "accepted": {"edit_net": ["write"]}, "worker_outdated": False,
    }
    with pytest.raises(StateConflictError):
        sched.decide_task_permission("one", "allow")

    submit(sched, run_id, "two", permission_level="edit_net")  # the ceiling was allowed for one task only
    assert waiting(sched, "two")["cause"] == "above_ceiling"
    answer = sched.decide_task_permission("two", "lower")
    assert (answer["waiting"]["cause"], answer["waiting"]["level"]) == ("not_guaranteed", "edit")
    assert [action["id"] for action in inbox(sched)[0]["actions"]] == ["allow", "drop"]
    with pytest.raises(StateConflictError):
        sched.decide_task_permission("two", "lower")
    assert sched.decide_task_permission("two", "allow")["waiting"] is None
    assert claim(sched)[0]["permission"] == {"level": "edit"}


def test_what_the_operator_allowed_is_on_record_and_wakes_no_planner(broker):
    sched, run_id = broker
    register(sched, gaps=WINDOWS_GAPS)
    sched.set_agent_permission(AGENT, PROJECT, ceiling="edit")
    submit(sched, run_id, "one", "two", permission_level="edit_net")
    sched.decide_task_permission("one", "allow")
    sched.decide_task_permission("two", "lower")  # changes the task itself, which has an event already
    granted = [
        json.loads(row["event_json"]) for row in
        sched.storage.query_all("SELECT event_json FROM events WHERE event_type = 'task.permission_granted'")
    ]
    assert [(event["task_id"], event["run_id"], event["actor"]["kind"], event["payload"]) for event in granted] == [
        ("one", run_id, "human", {"level": "edit_net", "ceiling": "edit", "gaps": ["write"]}),
    ]
    assert "task.permission_granted" not in ACTIONABLE_EVENT_TYPES
    (card,) = [card for card in sched.conversation_feed(f"run:{run_id}")["cards"] if card["kind"] == "permission_granted"]
    assert (card["task"]["task_id"], card["level"]) == ("one", "edit_net")


def test_a_question_stays_while_the_machine_is_away_and_one_it_cannot_answer_is_not_asked(broker):
    sched, run_id = broker
    register(sched, gaps=WINDOWS_GAPS)
    submit(sched, run_id)
    submit(sched, run_id, "full", permission_level="full", granted=True)
    register_old(sched, "old")
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE worker_nodes SET last_seen_at = 0")
    assert [item["task_id"] for item in inbox(sched)] == ["one"]
    assert waiting(sched, "full")["reason"] == "agent_offline"


def test_a_level_the_machine_cannot_run_is_shown_without_an_answer_that_would_do_nothing(broker):
    sched, run_id = broker
    register(sched, gaps={level: [] for level in ("read", "edit", "edit_net")})
    submit(sched, run_id, permission_level="full", granted=True)
    (item,) = inbox(sched)
    assert (item["reason"]["reason"], [action["id"] for action in item["actions"]]) == ("not_supported", ["drop", "open_task"])


def test_the_operator_is_asked_in_every_run_whoever_owns_it():
    assert all(operator_sees("permission", brain_owned=owned, autonomy=autonomy)
               for owned in (True, False) for autonomy in ("suggest", "semi", "full"))


def test_a_stop_for_more_permission_reaches_the_event_the_snapshot_and_the_inbox(broker):
    sched, run_id = broker
    register(sched)
    submit(sched, run_id, permission_level="edit")
    stop(sched, claim(sched)[0])
    needs = {"level": "edit_net", "reason": "npm install has no network"}
    event = [e for e in sched.list_task_events("one") if e["event_type"] == "task.needs_decision"][-1]
    assert event["payload"]["digest"]["needs_permission"] == needs
    assert compact_event(event)["digest"]["needs_permission"] == needs
    (task,) = build_compact_snapshot(sched.get_project_snapshot(PROJECT, run_id=run_id))["tasks"]
    assert task["needs_permission"] == needs
    (item,) = inbox(sched, "needs_decision")
    assert item["needs_permission"] == {**needs, "gaps": []}
    assert [action["id"] for action in item["actions"]] == ["allow_continue", "open_task"]
    assert item["actions"][0]["body"] == {"project_id": PROJECT, "permission_level": "edit_net"}
    (shown,) = sched.get_project_runs_overview(PROJECT)["runs"][0]["tasks"]
    assert shown["permission"] == {
        "level": "edit", "waiting": None, "needs": needs, "ran": {"level": "edit", "gaps": [], "not_applied": None},
    }


@pytest.mark.parametrize(("spec", "asked"), [
    ({"permission_level": "edit_net"}, "edit_net"),  # it had that already
    ({"task_type": "RESEARCH", "sandbox_mode": "read-only"}, "edit"),  # a read-only task is never given more
])
def test_a_stop_for_what_a_task_had_or_cannot_get_is_an_ordinary_decision(broker, spec, asked):
    sched, run_id = broker
    register(sched)
    submit(sched, run_id, **spec)
    stop(sched, claim(sched)[0], asked)
    (item,) = inbox(sched, "needs_decision")
    assert "needs_permission" not in item
    assert [action["id"] for action in item["actions"]] == ["open_task"]


def test_the_phone_hears_of_a_wait_once_and_by_name_only(broker, monkeypatch):
    from ma_core import integrations, phone_notify

    sched, run_id = broker
    sent: list[list[str]] = []
    monkeypatch.setattr(phone_notify, "read_settings", lambda config: {"lang": "en"})
    monkeypatch.setattr(phone_notify, "record_delivery", lambda *args: None)
    monkeypatch.setattr(phone_notify, "send", lambda settings, title, lines, **_: sent.append(lines))
    monkeypatch.setattr(integrations, "is_enabled", lambda config, name: True)
    register(sched)
    now = time.time()
    sched.notify_operator(now_ts=now)
    submit(sched, run_id, permission_level="full")
    for minute in range(3):
        sched.notify_operator(now_ts=now + 100 * (minute + 1))
    assert sent == [["[Demo Project] Waits for your permission: Task one"]]


def test_waiting_for_permission_is_neither_a_failure_nor_a_stall(broker, tmp_path):
    """Not for the task, not for its run, and not for the planner whose turn dispatched it."""
    sched, _ = broker
    sched.create_brain("planner", "Planner", [PROJECT])
    register(sched)
    register(sched, "brain-node", "planner", capabilities=WORKER_CAPABILITIES)
    sched.set_brain_managed("planner", enabled=True, workdir=str(tmp_path))
    run_id = sched.create_or_update_run(project_id=PROJECT, goal="levels", brain_id="planner")["run_id"]
    sched.post_operator_message("planner", PROJECT, "Publish it", run_id=run_id)
    (turn,) = sched.schedule_brain_turns()
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {"planner": [AGENT]}})
    code = sched.get_diagnostic(turn["diag_id"])["payload"]["code"]
    sched.record_brain_turn_progress(diag_id=turn["diag_id"], progress={
        "code_ready": {item["project_id"]: item["integration_commit"] for item in code},
    })
    submit(sched, run_id, brain_id="planner", permission_level="full")
    sched.reply_from_brain("planner", PROJECT, "It waits for you.", run_id=run_id)
    sched.record_diagnostic_result(diag_id=turn["diag_id"], reporting_node_id="brain-node", result={
        "status": "PASSED", "turn_state": "IDLE", "turn_detail": "ok", "session_id": "s",
    })

    def state() -> dict:
        one = sched.storage.query_one
        return {
            "task": one("SELECT status, attempt_no, needs_operator FROM tasks WHERE task_id = 'one'"),
            "run": one("SELECT status, total_attempts, consecutive_failures, paused_reason FROM runs WHERE run_id = ?", (run_id,)),
            "project": one("SELECT circuit_state, consecutive_failures FROM projects WHERE project_id = ?", (PROJECT,)),
            "planner": one("SELECT driver_state, turn_failures, stalled_since FROM brains WHERE brain_id = 'planner'"),
        }

    before = state()
    assert before["run"] == {"status": "ACTIVE", "total_attempts": 0, "consecutive_failures": 0, "paused_reason": None}
    assert before["project"] == {"circuit_state": "CLOSED", "consecutive_failures": 0}
    assert before["planner"] == {"driver_state": "IDLE", "turn_failures": 0, "stalled_since": None}
    later = time.time() + 3000  # within the run's own time limit
    assert claim(sched) == []
    sched.reap_expired_leases(now_ts=later)
    assert (sched.reap_overdue_runs(now_ts=later), sched.detect_stalled_brains(later)) == ([], [])
    assert sched.schedule_brain_turns(now_ts=later) == [], "and it starts no turn, which could change nothing"
    assert sched._turn_quota_refreshes == {}, "nor is one on its way"
    assert state() == before
    assert [item["kind"] for item in sched.get_operator_inbox(PROJECT)["items"] if item.get("task_id")] == ["permission"]


def test_the_planner_is_told_the_same_words_every_time_and_sees_each_ceiling(broker):
    from ma_brain.handoff_policy import compact_workers

    sched, run_id = broker
    register(sched)
    sched.create_brain("planner", "planner", [PROJECT])
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {"planner": [AGENT]}})
    first = build_compact_snapshot(sched.get_project_snapshot(PROJECT, brain_id="planner"))
    assert "max_permission" not in first
    sched.set_agent_permission(AGENT, PROJECT, ceiling="edit")
    submit(sched, run_id, permission_level="full")
    second = build_compact_snapshot(sched.get_project_snapshot(PROJECT, brain_id="planner"))
    assert first["permission_levels"] == second["permission_levels"]
    assert second["max_permission"] == {AGENT: "edit"}
    assert second["tasks"][0]["waiting"] == {
        "reason": "permission", "agent_id": AGENT, "cause": "above_ceiling", "level": "full", "ceiling": "edit",
    }
    (node,) = compact_workers({"workers": sched.list_workers_for_brain()})["workers"]
    assert "max_permission" not in node["executors"][0], "no project is known there"

    sched.register_project(sample_project_cfg("other"))
    sched.set_topology_policy("other", {"brain_dispatch": {"planner": [AGENT]}})
    assert "max_permission" not in sched.get_project_snapshot("other", brain_id="planner")
    sched.set_agent_permission(AGENT, "other", ceiling="full", confirm=True)
    assert sched.get_project_snapshot("other", brain_id="planner")["max_permission"] == {AGENT: "full"}
    assert sched.get_project_snapshot(PROJECT, brain_id="planner")["max_permission"] == {AGENT: "edit"}


def test_the_planner_is_told_at_which_levels_a_task_would_wait_for_the_user(broker):
    """A planner named `edit` for a task without network, on an agent that cannot close it: the task waited for a click."""
    sched, run_id = broker
    sched.create_brain("planner", "planner", [PROJECT])
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {"planner": [AGENT]}})

    def asks():
        return build_compact_snapshot(sched.get_project_snapshot(PROJECT, brain_id="planner")).get("asks_first")

    register(sched)
    assert asks() is None  # it holds every limit
    register(sched, gaps={"read": [], "edit": ["network"], "edit_net": []})
    assert asks() == {AGENT: ["edit"]}
    submit(sched, run_id, "named", permission_level="edit")
    submit(sched, run_id, "default")
    assert [item["task_spec"]["task_id"] for item in claim(sched, max_items=2)] == ["default"]
    register(sched, node="other")
    assert asks() is None  # another machine can take it without asking
    sched.set_agent_permission(AGENT, PROJECT, ceiling="read")
    register(sched, node="other", gaps={"read": [], "edit": ["network"], "edit_net": []})
    assert asks() is None  # above the ceiling, which `max_permission` says


@pytest.fixture
def studio(tmp_path):
    app = create_unified_app(
        BrokerConfig(data_dir=tmp_path / "studio", network_mode="local"), auto_seed_project=False, start_local_worker=False,
    )
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg())
    run_id = sched.create_or_update_run(project_id=PROJECT, goal="levels")["run_id"]
    yield sched, run_id, TestClient(app, client=("127.0.0.1", 50000))
    app.state.storage.close()


def test_the_operators_routes(studio):
    sched, run_id, client = studio
    register(sched, gaps=WINDOWS_GAPS)
    settings = f"/api/live/agents/{AGENT}/permission?project_id={PROJECT}"
    assert client.get(settings).json() == {
        "ceiling": "edit_net", "gaps": WINDOWS_GAPS, "accepted": {}, "worker_outdated": False,
    }
    assert client.put(settings, json={"ceiling": "full"}).status_code == 400
    assert client.put(settings, json={"ceiling": "root"}).status_code == 400
    assert client.put(settings, json={"ceiling": "edit"}).json()["ceiling"] == "edit"

    def dispatch(task_id, **body):
        response = client.post(f"/api/live/runs/{run_id}/tasks", json={
            "task_id": task_id, "title": f"Task {task_id}", "target_agent": AGENT, "allow_empty_verification": True, **body,
        })
        assert response.status_code == 200, response.text
        return client.get(f"/api/live/tasks/{task_id}").json()["task"]

    task = dispatch("auto")
    assert "permission_granted" not in task
    assert task["permission"] == {"level": "edit", "needs": None, "ran": None, "waiting": {
        "reason": "not_guaranteed", "level": "edit", "ceiling": "edit", "gaps": ["write", "network"],
    }}
    assert dispatch("picked", permission_level="edit_net", accept_gaps=True)["permission"]["waiting"] is None
    assert client.post("/api/live/tasks/picked/permission", json={"decision": "allow"}).status_code == 409
    assert client.post("/api/live/tasks/none/permission", json={"decision": "allow"}).status_code == 404
    assert client.post("/api/live/tasks/auto/permission", json={"decision": "maybe"}).status_code == 422
    assert client.post("/api/live/tasks/auto/permission", json={"decision": "allow"}).json()["waiting"] is None
    assert client.get(settings).json()["accepted"] == {"edit": ["write", "network"], "edit_net": ["write"]}

    assert client.put(settings, json={"withdraw": "root"}).status_code == 400
    assert client.put(settings, json={"withdraw": "edit"}).json()["accepted"] == {"edit_net": ["write"]}
    assert client.get("/api/live/tasks/auto").json()["task"]["permission"]["waiting"]["reason"] == "not_guaranteed"
    assert client.put(settings, json={"accept": "edit"}).json()["accepted"] == {"edit": ["write", "network"], "edit_net": ["write"]}

    (auto, picked) = claim(sched, max_items=2)
    assert (auto["permission"], picked["permission"]) == ({"level": "edit"}, {"level": "edit_net"})
    stop(sched, auto)
    (item,) = inbox(sched, "needs_decision")
    action = item["actions"][0]
    assert client.request(action["method"], action["path"], json=action["body"]).status_code == 200
    assert claim(sched)[0]["permission"] == {"level": "edit_net"}
    detail = client.get("/api/live/tasks/auto").json()
    assert detail["task"]["permission"]["ran"] == {"level": "edit_net", "gaps": ["write"], "not_applied": None}
    assert [attempt["permission"]["level"] for attempt in detail["attempts"]] == ["edit_net", "edit"]
    (worker,) = client.get("/api/live/status").json()["workers"]
    (executor,) = worker["executors"]
    assert ("ceiling" in executor, executor["permission_gaps"]) == (False, WINDOWS_GAPS), "no project, so no ceiling"


def test_what_the_workbench_sends_and_reads(studio):
    """The workbench is written against these names: the body of the three requests that may allow more, and the two
    inbox items. Nothing else would notice a rename, since an unknown field in a body is ignored."""
    sched, _, client = studio
    register(sched, gaps=WINDOWS_GAPS)
    sched.create_brain("planner", "Planner", [PROJECT])
    sched.set_topology_policy(PROJECT, {"agent_access": {AGENT: {"directory_permission": "worktree-rw"}}})
    conversation = sched.create_conversation(project_id=PROJECT, brain_id="planner")["conversation_id"]
    allowed = {"permission_level": "edit_net", "accept_gaps": True}

    def post(path, **body) -> dict:
        """The answer, after the agent's settings went back to a ceiling of `edit` with nothing accepted."""
        with sched.storage.transaction() as conn:
            conn.execute("DELETE FROM agent_permissions")
            conn.execute("DELETE FROM agent_project_permissions")
        sched.set_agent_permission(AGENT, PROJECT, ceiling="edit")
        response = client.post(f"/api/live{path}", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    def dispatch(key, **body) -> str:
        return post(f"/conversations/{conversation}/dispatch", agent_id=AGENT, text=f"Job {key}", idempotency_key=key,
                    allow_empty_verification=True, **body)["task_id"]

    def runs_as_allowed(task_id) -> dict:
        assert sched.agent_permission(AGENT, PROJECT)["accepted"] == {"edit_net": ["write"]}
        (item,) = claim(sched)
        assert (item["task_spec"]["task_id"], item["permission"]) == (task_id, {"level": "edit_net"})
        return item

    # A named level alone is allowed, but says nothing about what the machine cannot hold.
    task_id = dispatch("a", permission_level="edit_net")
    (item,) = client.get("/api/live/inbox", params={"project_id": PROJECT}).json()["items"]
    path = f"/api/live/tasks/{task_id}"
    run_id = item["run_id"]
    assert {key: item[key] for key in item if key not in ("sort_at", "run_title")} == {
        "kind": "permission", "run_id": run_id, "task_id": task_id, "task_title": "Job a", "agent_id": AGENT,
        "attempt_no": 1, "owner_brain_id": "planner",
        "reason": {"reason": "not_guaranteed", "level": "edit_net", "ceiling": "edit", "gaps": ["write"]},
        "actions": [
            {"id": "allow", "method": "POST", "path": f"{path}/permission",
             "body": {"project_id": PROJECT, "decision": "allow"}},
            {"id": "drop", "method": "POST", "path": f"{path}/drop", "body": {"project_id": PROJECT}},
        ],
    }
    post(f"/tasks/{task_id}/drop", project_id=PROJECT)

    runs_as_allowed(dispatch("b", **allowed))

    task_id = dispatch("c", permission_level="edit", accept_gaps=True)
    stop(sched, claim(sched)[0])
    (item,) = inbox(sched, "needs_decision")
    assert item["planner_away"] == "offline"
    assert item["needs_permission"] == {"level": "edit_net", "reason": "npm install has no network", "gaps": ["write"]}
    assert item["actions"] == [
        {"id": "allow_continue", "method": "POST", "path": f"/api/live/tasks/{task_id}/retry",
         "body": {"project_id": PROJECT, **allowed}},
        {"id": "open_task", "method": "GET", "path": f"/api/live/tasks/{task_id}"},
    ]
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE brains SET last_seen_at = ? WHERE brain_id = 'planner'", (time.time(),))
    assert inbox(sched, "needs_decision") == [], "a planner at work answers first"
    post(f"/tasks/{task_id}/retry", **item["actions"][0]["body"])
    runs_as_allowed(task_id)

    with sched.storage.transaction() as conn:
        conn.execute("UPDATE tasks SET status = 'ACCEPTED' WHERE task_id = ?", (task_id,))
    follow_up = post(f"/tasks/{task_id}/continue", project_id=PROJECT, message="And the docs", **allowed)["task_id"]
    runs_as_allowed(follow_up)

    # An answer says so when the task waits: work on code for an agent that may only look, with no level picked.
    sched.set_agent_permission(AGENT, PROJECT, ceiling="read")
    asks = {"reason": "permission", "agent_id": AGENT, "cause": "above_ceiling", "level": "edit", "ceiling": "read",
            "gaps": ["write", "network"]}
    for path, body in (
        (f"/conversations/{conversation}/dispatch", {"agent_id": AGENT, "text": "Job d", "idempotency_key": "d"}),
        (f"/runs/{run_id}/tasks", {"title": "Job e", "target_agent": AGENT}),
    ):
        answer = client.post(f"/api/live{path}", json={**body, "allow_empty_verification": True})
        assert answer.json()["waiting"] == asks, answer.text
    sched.set_agent_permission(AGENT, PROJECT, ceiling="edit")

    seen = client.get("/api/live/snapshot", params={"project_id": PROJECT}).json()
    (executor,) = seen["workers"]
    assert (executor["ceiling"], executor["permission_gaps"]) == ("edit", WINDOWS_GAPS)
    shown = {task["task_id"]: task["permission"] for run in seen["snapshot"]["runs"] for task in run["tasks"]}
    assert shown[follow_up] == {
        "level": "edit_net", "waiting": None, "needs": None,
        "ran": {"level": "edit_net", "gaps": ["write"], "not_applied": None},
    }


def test_a_planners_route_asks_and_never_grants_whatever_it_signs_in_with(studio):
    sched, run_id, client = studio
    register(sched, gaps=WINDOWS_GAPS)
    submit(sched, run_id)
    body = {"project_id": PROJECT, "permission_level": "full", "granted": True, "accept_gaps": True}
    response = client.post("/api/v1/brain/tasks/one/retry", json=body)
    assert response.json()["waiting"]["cause"] == "above_ceiling", response.text
    task = sample_task(project_id=PROJECT, run_id=run_id, task_id="two", title="Task two", target_agent=AGENT)
    response = client.post(f"/api/v1/brain/runs/{run_id}/dag", json={
        "project_id": PROJECT, "tasks": [{**task, "permission_level": "full"}], "granted": True, "accept_gaps": True,
    })
    assert response.status_code == 200, response.text
    assert waiting(sched, "two")["cause"] == "above_ceiling"
    assert sched.agent_permission(AGENT, PROJECT)["accepted"] == {}
    # An agent's settings, what was accepted among them, have no route of the planner's.
    paths = [route.path for route in client.app.routes if hasattr(route, "path")]
    assert "/api/live/agents/{agent_id}/permission" in paths
    assert not [path for path in paths if path.startswith("/api/v1/") and "permission" in path]


def test_deleting_a_project_takes_its_ceilings_and_leaves_what_was_accepted(studio):
    sched, run_id, client = studio
    register(sched, gaps=WINDOWS_GAPS)
    sched.register_project(sample_project_cfg("other"))
    sched.set_agent_permission(AGENT, "other", ceiling="read")
    sched.set_agent_permission(AGENT, PROJECT, ceiling="edit", accept="edit")
    submit(sched, run_id, permission_level="full")
    sched.drop_task(project_id=PROJECT, task_id="one")
    sched.cancel_run(project_id=PROJECT, run_id=run_id)
    sched.set_project_archived(project_id=PROJECT, archived=True)
    sched.delete_project(PROJECT)
    assert sched.storage.query_all("SELECT agent_id, project_id, ceiling FROM agent_project_permissions") == [
        {"agent_id": AGENT, "project_id": "other", "ceiling": "read"},
    ]
    assert sched.agent_permission(AGENT, "other")["accepted"] == {"edit": ["write", "network"]}
    assert sched.storage.query_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 0
