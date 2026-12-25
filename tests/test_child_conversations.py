"""Child conversations (docs/14 §9): work the operator hands to an agent directly from a conversation, how the planner
reviews it, who decides while the planner is away, and ending a batch whose closing check failed."""

from __future__ import annotations

import time

import httpx
import pytest

from helpers import NO_GAPS, make_report, passing_result, sample_project_cfg, sample_task
from ma_brain.handoff_policy import compact_report
from ma_broker.scheduler import PolicyViolationError
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_git.worktree_manager import WorktreeManager

PROJECT = "talk"
BRAIN = "planner"
WORKER = "local-mock-1"
LIVE = "/api/live/conversations"
CHECKS = [{"name": "unit", "cmd": "python -m pytest -q", "required": True, "timeout_sec": 60}]

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, anyio_backend):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project({**sample_project_cfg(PROJECT), "default_verification_commands": CHECKS})
    sched.create_brain(BRAIN, BRAIN, [PROJECT])
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            yield sched, client, app
    finally:
        app.state.storage.close()


def _conversation(sched) -> str:
    return sched.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]


def _set(sched, sql: str, *params) -> None:
    with sched.storage.transaction() as conn:
        conn.execute(sql, params)


async def test_the_feed_offers_finishing_only_while_a_closing_check_stands_failed(broker):
    sched, client, _ = broker
    cid = _conversation(sched)
    run_id = sched.start_conversation_run(cid, goal="closing")["run"]["run_id"]
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id="t1", title="Closing task")])

    async def can_finish():
        run = (await client.get(f"{LIVE}/{cid}/feed")).json()["state"]["run"]
        return run and run["can_finish"]

    assert await can_finish() is False
    now = utc_now_iso()
    _set(sched, "INSERT INTO run_checks (check_id, project_id, run_id, status, node_id, commit_sha, deadline_ts,"
         " result_json, created_at, finished_at) VALUES ('rc-1', ?, ?, 'FAILED', 'n', ?, 0, '{}', ?, ?)",
         PROJECT, run_id, "c" * 40, now, now)
    assert await can_finish() is False, "a task is still open"
    _set(sched, "UPDATE tasks SET status = 'ACCEPTED' WHERE task_id = 't1'")
    assert await can_finish() is True
    _set(sched, "UPDATE runs SET status = 'VERIFYING' WHERE run_id = ?", run_id)
    assert await can_finish() is False, "a new check is running"
    _set(sched, "UPDATE runs SET status = 'PAUSED_CIRCUIT_OPEN' WHERE run_id = ?", run_id)
    assert await can_finish() is True
    done = await client.post(f"/api/live/runs/{run_id}/finish", json={"project_id": PROJECT, "reason": "Unrelated"})
    assert done.status_code == 200, done.text
    assert await can_finish() is None


# --- direct dispatch ---------------------------------------------------------------------------------------------------

def _policy(sched, *agents, **rules) -> None:
    """The project's canvas: `agents` may change it, `rules` gives other agents' access; the planner dispatches to WORKER."""
    access = {agent: {"directory_permission": "worktree-rw"} for agent in agents}
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: [WORKER]}, "agent_access": {**access, **rules}})


def _register(sched, *agents) -> None:
    sched.register_worker({
        "schema_version": "1.0", "node_id": "node", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{"agent_id": agent, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
                       "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0} for agent in agents],
    })


async def _dispatch(client, cid, text="Add a login page", agent=WORKER, key="k-1", status=200, **body):
    response = await client.post(f"{LIVE}/{cid}/dispatch", json={
        "agent_id": agent, "text": text, "idempotency_key": key, **body})
    assert response.status_code == status, response.text
    return response.json()


def _status(sched, task_id):
    return sched.storage.query_one("SELECT status FROM tasks WHERE task_id = ?", (task_id,))["status"]


def _types(sched, run_id):
    return [row["event_type"] for row in sched.storage.query_all(
        "SELECT event_type FROM events WHERE run_id = ? ORDER BY seq", (run_id,))]


def _finish_work(sched, agent=WORKER, name="work"):
    """Do the agent's next task as a Worker would: one committed file, checks passed; it waits for review afterwards."""
    (claim,) = sched.claim_tasks(node_id="node", executor_ids=[agent], max_items=1)
    spec, root = claim["task_spec"], sched.config.data_dir / "test-worker"
    where = {"project_id": PROJECT, "task_id": spec["task_id"], "attempt_no": claim["attempt_no"], "agent_id": agent}
    manager = WorktreeManager(root / "repos", root / "worktrees")
    path, branch = manager.prepare_worktree(
        remote_url=str(sched.config.bare_repos_dir / f"{PROJECT}.git"), base_commit=spec["base_commit"], **where)
    (path / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
    head, pushed = manager.commit_and_push(
        wt_path=path, branch=branch, task_id=spec["task_id"], agent_id=agent, title=name)
    done = make_report(claim, idempotency_key=f"{spec['task_id']}-{claim['attempt_no']}",
                       verification_results=[passing_result("unit")])
    done["git"].update(head_commit=head, pushed=pushed)
    sched.submit_report(done)
    return head


def _review_item(sched, **when):
    return next((i for i in sched.get_operator_inbox(PROJECT, **when)["items"] if i["kind"] == "review"), None)


async def test_direct_dispatch_starts_a_run_nobody_plans(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    cid = _conversation(sched)
    sent = await _dispatch(client, cid, "Add a login page\nwith a reset link")
    run = sched.get_run(sent["run_id"])
    assert (sent["new_run"], run["owner_brain_id"], run["goal"], run["conversation_id"]) == (
        True, BRAIN, "Add a login page\nwith a reset link", cid)
    task = sched.storage.query_one("SELECT * FROM tasks WHERE task_id = ?", (sent["task_id"],))
    assert (task["status"], task["plan_role"], task["target_agent"], task["title"]) == (
        "QUEUED", "none", WORKER, "Add a login page")
    assert sched.storage.loads(task["spec_json"])["verification"]["commands"] == CHECKS
    assert "run.planning_requested" not in _types(sched, sent["run_id"])
    assert sched.get_project_snapshot(PROJECT, brain_id=BRAIN)["pending_planning_runs"] == []
    assert sched.get_conversation(cid)["title"] == "Add a login page"

    feed = (await client.get(f"{LIVE}/{cid}/feed")).json()
    started, handed = feed["cards"]
    assert (started["kind"], started["direct"]) == ("run_started", True)
    assert (handed["kind"], handed["by"], handed["text"]) == ("tasks_dispatched", "operator", "Add a login page\nwith a reset link")
    assert feed["state"]["direct_agents"] == [WORKER]

    # A second one joins the open run; the same message sent twice is one task.
    more = await _dispatch(client, cid, "Also a logout button", key="k-2")
    assert (more["run_id"], more["new_run"]) == (sent["run_id"], False)
    again = await _dispatch(client, cid, "Also a logout button", key="k-2")
    assert (again["task_id"], again["already_sent"]) == (more["task_id"], True)
    assert len(sched.storage.query_all("SELECT 1 FROM tasks")) == 2


async def test_direct_dispatch_joins_a_planned_run_without_touching_its_plan(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    cid = _conversation(sched)
    run_id = sched.start_conversation_run(cid, goal="big plan", autonomy="suggest")["run"]["run_id"]
    planned = sample_task(project_id=PROJECT, run_id=run_id, task_id="p1", title="Planned")
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[planned], brain_id=BRAIN)
    sent = await _dispatch(client, cid)
    assert sent["run_id"] == run_id
    assert (_status(sched, "p1"), _status(sched, sent["task_id"])) == ("AWAITING_APPROVAL", "QUEUED")
    # The planner still plans in its own run.
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id="p2", title="Planned too")])
    kinds = [(c["kind"], c.get("by"), len(c.get("tasks", []))) for c in (await client.get(f"{LIVE}/{cid}/feed")).json()["cards"]]
    assert kinds == [("run_started", None, 0), ("plan_proposed", None, 1), ("tasks_dispatched", "operator", 1),
                     ("plan_proposed", None, 1)]


async def test_a_refused_direct_dispatch_leaves_nothing_behind(broker):
    sched, client, _ = broker
    _policy(sched, WORKER, reader={"directory_permission": "read-only"}, gone={"revoked": True},
            elsewhere={"directory_permission": "worktree-rw", "other_canvas": True}, spare={"directory_permission": "worktree-rw"})
    cid = _conversation(sched)
    for agent in ("nobody", "reader", "gone", "elsewhere"):
        assert agent in (await _dispatch(client, cid, agent=agent, status=403))["detail"]
    await _dispatch(client, cid, "  ", status=400)
    await _dispatch(client, cid, "x" * 7501, status=400)
    sched.update_conversation(cid, allowed_agents=[WORKER])
    assert "spare" in (await _dispatch(client, cid, agent="spare", status=403))["detail"]
    # A command its machine cannot run is refused before the run exists (B56).
    _register(sched, WORKER)
    sched.update_conversation(cid, verification=[{"name": "bad", "cmd": "a && b", "required": True}])
    await _dispatch(client, cid, status=400)
    sched.update_conversation(cid, verification=[])
    assert sched.storage.query_all("SELECT 1 FROM runs") == [] and sched.get_conversation(cid)["state"] == "chat"

    sched.archive_conversation(cid)
    await _dispatch(client, cid, status=409)
    await _dispatch(client, "conv-nope", status=404)
    assert sched.storage.query_all("SELECT 1 FROM runs") == []


async def test_checks_come_from_the_conversation_and_are_never_skipped_silently(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    cid = _conversation(sched)
    own = [{"name": "own", "cmd": "python -m pytest tests/own -q", "required": True, "timeout_sec": 60}]
    sched.update_conversation(cid, verification=own)
    sent = await _dispatch(client, cid)

    def verification(task_id):
        row = sched.storage.query_one("SELECT spec_json FROM tasks WHERE task_id = ?", (task_id,))
        return sched.storage.loads(row["spec_json"])["verification"]

    assert verification(sent["task_id"])["commands"] == own

    sched.register_project(sample_project_cfg(PROJECT))
    bare = _conversation(sched)
    refused = await _dispatch(client, bare, status=400)
    assert "check" in refused["detail"] and sched.get_conversation(bare)["run_ids"] == []
    allowed = await _dispatch(client, bare, allow_empty_verification=True)
    assert verification(allowed["task_id"])["allow_empty"] is True


async def test_after_a_stopped_run_a_direct_dispatch_starts_a_new_one(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    cid = _conversation(sched)
    first = await _dispatch(client, cid)
    sched.cancel_run(project_id=PROJECT, run_id=first["run_id"])
    second = await _dispatch(client, cid, key="k-2")
    assert second["new_run"] and second["run_id"] != first["run_id"]
    assert sched.get_conversation(cid)["active_run_id"] == second["run_id"]


# --- the planner reviews, and only that ---------------------------------------------------------------------------------

async def test_the_planner_reviews_direct_work_and_adds_none(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    _register(sched, WORKER)
    cid = _conversation(sched)
    sent = await _dispatch(client, cid)
    run_id = sent["run_id"]

    def add(task_id, **fields):
        spec = {**sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title="More work"), **fields}
        return sched.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[spec], brain_id=BRAIN)

    with pytest.raises(PolicyViolationError, match="directly"):
        add("extra")
    # Once the operator writes to the planner there, it may be asked for more.
    sched.post_conversation_message(cid, "Please also document it")
    add("extra")
    sched.cancel_task(project_id=PROJECT, task_id="extra")

    _finish_work(sched)
    assert _status(sched, sent["task_id"]) == "IN_REVIEW"
    sched.reject_and_requeue_task(
        project_id=PROJECT, task_id=sent["task_id"], review_feedback="Add a test", brain_id=BRAIN)
    assert _status(sched, sent["task_id"]) == "QUEUED"


async def test_a_direct_run_whose_closing_check_failed_takes_fix_tasks(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    cid = _conversation(sched)
    run_id = (await _dispatch(client, cid))["run_id"]
    now = utc_now_iso()
    _set(sched, "INSERT INTO run_checks (check_id, project_id, run_id, status, node_id, commit_sha, deadline_ts,"
         " result_json, created_at, finished_at) VALUES ('rc-1', ?, ?, 'FAILED', 'n', ?, 0, '{}', ?, ?)",
         PROJECT, run_id, "c" * 40, now, now)
    fix = sample_task(project_id=PROJECT, run_id=run_id, task_id="fix", title="Fix the check")
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[fix], brain_id=BRAIN)
    assert _status(sched, "fix") == "QUEUED"


def _manage(sched, state="IDLE", **columns) -> None:
    """A managed planner on `node`, as activation leaves it."""
    fields = {"managed": 1, "turn_executor": "codex", "managed_node_id": "node", "managed_workdir": "/tmp",
              "driver_state": state, **columns}
    _set(sched, f"UPDATE brains SET {', '.join(f'{name} = ?' for name in fields)} WHERE brain_id = ?",
         *fields.values(), BRAIN)


async def test_a_managed_turn_is_told_to_review_only_and_a_clean_end_wakes_nobody(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    _register(sched, WORKER)
    _manage(sched)
    cid = _conversation(sched)
    sent = await _dispatch(client, cid)
    assert sched.schedule_brain_turns() == [], "nothing to plan, so the planner is not woken by the dispatch"
    _finish_work(sched)
    (diag,) = sched.schedule_brain_turns()
    prompt = sched.storage.loads(sched.storage.query_one(
        "SELECT payload_json FROM node_diagnostics WHERE diag_id = ?", (diag["diag_id"],))["payload_json"])["prompt"]
    assert "dispatched the tasks of the running batch directly" in prompt
    assert "agents_now shows a free executor" not in prompt and "write its milestone report" not in prompt

    assert sched.accept_and_merge_task(project_id=PROJECT, task_id=sent["task_id"], brain_id=BRAIN)["merged"]
    assert sched.get_run(sent["run_id"])["status"] == "COMPLETED", "a run of direct tasks ends by itself"
    _set(sched, "UPDATE brains SET lease_holder = NULL, driver_state = 'IDLE' WHERE brain_id = ?", BRAIN)
    with sched.storage.transaction() as conn:
        brain = dict(conn.execute("SELECT * FROM brains WHERE brain_id = ?", (BRAIN,)).fetchone())
        backlog = sched._brain_turn_backlog(conn, brain, 10**9)
    assert "run.completed" not in [event["event_type"] for event in backlog]


# --- the planner is away ------------------------------------------------------------------------------------------------

async def test_direct_work_reaches_the_operator_only_while_the_planner_is_away(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    _register(sched, WORKER)
    _manage(sched)
    cid = _conversation(sched)
    sent = await _dispatch(client, cid)
    _finish_work(sched)
    now = time.time()
    assert _review_item(sched) is None, "between two turns the planner is there"
    _manage(sched, "TURN_RUNNING", lease_holder="d", lease_expires_at=now + 900)
    assert _review_item(sched) is None
    _manage(sched, "FAILED", lease_holder=None, turn_finished_at=now, turn_failures=1)
    assert _review_item(sched) is None, "a failed turn is tried again by itself"
    _manage(sched, "FAILED", quota_resume_at=now + 3600)
    assert _review_item(sched)["planner_away"] == "quota"
    _manage(sched, "CIRCUIT_OPEN", quota_resume_at=None)
    assert _review_item(sched)["planner_away"] == "stopped"
    _manage(sched)
    assert _review_item(sched) is None
    assert _review_item(sched, now_ts=now + 100) is None, "a Worker that restarts is not a planner that left"
    assert _review_item(sched, now_ts=now + 400)["planner_away"] == "offline"
    _set(sched, "UPDATE brains SET managed = 0, turn_executor = NULL, last_seen_at = ? WHERE brain_id = ?", now, BRAIN)
    assert _review_item(sched) is None
    item = _review_item(sched, now_ts=now + 700)
    assert item["planner_away"] == "offline" and item["task_id"] == sent["task_id"]
    assert [action["id"] for action in item["actions"]] == ["accept", "view_diff"]


async def test_a_planned_task_stays_with_an_absent_planner(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    _register(sched, WORKER)
    cid = _conversation(sched)
    run_id = sched.start_conversation_run(cid, goal="plan")["run"]["run_id"]
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id="p1", title="Planned")])
    _finish_work(sched)
    assert _review_item(sched) is None


async def test_the_second_decision_gets_an_answer_and_no_second_merge(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    _register(sched, WORKER)
    cid = _conversation(sched)
    sent = await _dispatch(client, cid)
    _finish_work(sched)
    path = f"/api/live/tasks/{sent['task_id']}"
    first = await client.post(f"{path}/accept", json={"project_id": PROJECT})
    assert first.status_code == 200 and first.json()["merged"]
    late = sched.accept_and_merge_task(project_id=PROJECT, task_id=sent["task_id"], brain_id=BRAIN)
    assert late["already_accepted"] is True
    refused = await client.post(f"{path}/reject", json={"project_id": PROJECT, "review_feedback": "No"})
    assert refused.status_code == 409, refused.text
    assert _types(sched, sent["run_id"]).count("task.accepted") == 1


async def test_the_planner_as_the_agent_follows_its_own_work_settings(broker):
    sched, client, _ = broker
    _policy(sched, BRAIN, WORKER)
    _register(sched, BRAIN, WORKER)
    _manage(sched)
    cid = _conversation(sched)
    sent = await _dispatch(client, cid, agent=BRAIN)
    _finish_work(sched, agent=BRAIN)
    item = _review_item(sched)
    assert item["own_work"] is True and "planner_away" not in item
    with pytest.raises(PolicyViolationError, match="its own Agent"):
        sched.accept_and_merge_task(project_id=PROJECT, task_id=sent["task_id"], brain_id=BRAIN)
    assert sched.accept_and_merge_task(project_id=PROJECT, task_id=sent["task_id"])["merged"]


async def test_a_plain_retry_of_a_planned_task_puts_no_words_in_the_operators_mouth(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    cid = _conversation(sched)
    run_id = sched.start_conversation_run(cid, goal="plan")["run"]["run_id"]
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id="p1", title="Planned")])

    async def retry(**body):
        _set(sched, "UPDATE tasks SET status = 'FAILED_EXHAUSTED' WHERE task_id = 'p1'")
        response = await client.post("/api/live/tasks/p1/retry", json={"project_id": PROJECT, **body})
        assert response.status_code == 200, response.text
        return (await client.get(f"{LIVE}/{cid}/feed")).json()["cards"][-1]

    plain = await retry()
    assert (plain["by"], plain["again"], plain["text"]) == ("operator", True, "")
    assert (await retry(feedback="Use the new API"))["text"] == "Use the new API"


# --- going on in a child ------------------------------------------------------------------------------------------------

async def test_a_follow_up_to_merged_work_joins_the_conversations_open_run(broker):
    sched, client, _ = broker
    _policy(sched, WORKER)
    _register(sched, WORKER)
    cid = _conversation(sched)
    first = await _dispatch(client, cid)
    _finish_work(sched)
    sched.accept_and_merge_task(project_id=PROJECT, task_id=first["task_id"])

    async def go_on(message):
        response = await client.post(
            f"/api/live/tasks/{first['task_id']}/continue", json={"project_id": PROJECT, "message": message})
        assert response.status_code == 200, response.text
        return response.json()

    alone = await go_on("Make it blue")
    assert alone["run_id"] == first["run_id"] and sched.get_run(first["run_id"])["status"] == "ACTIVE"
    card = (await client.get(f"{LIVE}/{cid}/feed")).json()["cards"][-2]
    assert (card["kind"], card["by"], card["text"]) == ("tasks_dispatched", "operator", "Make it blue")
    sched.cancel_task(project_id=PROJECT, task_id=alone["task_id"])
    assert sched.get_run(first["run_id"])["status"] == "COMPLETED"

    second = await _dispatch(client, cid, "Something else", key="k-2")
    assert second["run_id"] != first["run_id"]
    joined = await go_on("Make it red")
    assert joined["run_id"] == second["run_id"]
    assert sched.get_run(first["run_id"])["status"] == "COMPLETED"


def _claim(sched, agent=WORKER):
    (claim,) = sched.claim_tasks(node_id="node", executor_ids=[agent], max_items=1)
    return claim


async def _note(client, task_id, text, note_id="n-1", status=200):
    response = await client.post(f"/api/live/tasks/{task_id}/notes", json={
        "project_id": PROJECT, "note_id": note_id, "text": text})
    assert response.status_code == status, response.text
    return response.json()


async def _notes(client, task_id):
    return [n["text"] for n in (await client.get(f"/api/live/tasks/{task_id}")).json()["task"]["notes"]]


async def _working(sched, client):
    """A directly dispatched task whose agent is at work."""
    _policy(sched, WORKER)
    _register(sched, WORKER)
    made = await _dispatch(client, _conversation(sched))
    return made["task_id"], made["run_id"], _claim(sched)


def _report(sched, claim, **fields):
    return sched.submit_report(make_report(
        claim, idempotency_key=f"r-{claim['task_spec']['task_id']}-{claim['attempt_no']}", **fields))


PASSED = {"verification_results": [passing_result("unit")]}


async def test_words_to_an_agent_at_work_go_on_before_any_review(broker):
    sched, client, _ = broker
    task_id, run_id, claim = await _working(sched, client)
    await _note(client, task_id, "Also remember the user")
    await _note(client, task_id, "Also remember the user")  # sent twice: one note
    await _note(client, task_id, "And use the blue button", "n-2")
    assert await _notes(client, task_id) == ["Also remember the user", "And use the blue button"]
    assert _status(sched, task_id) == "LEASED"  # nothing interrupts it

    _report(sched, claim, **PASSED)

    assert _status(sched, task_id) == "QUEUED" and await _notes(client, task_id) == []
    again = _claim(sched)
    assert again["attempt_no"] == 2
    assert again["task_spec"]["context_pack"]["followup_prompt"] == "Also remember the user\n\nAnd use the blue button"
    # Nobody was asked to review the first attempt; the second one is reviewed as usual.
    def wakes():
        events, _ = sched.scan_events(project_id=PROJECT, after_seq=0, brain_id=BRAIN)
        return [e["attempt_no"] for e in events if e["event_type"] == "task.submitted"]

    assert wakes() == []
    _report(sched, again, **PASSED)
    assert _status(sched, task_id) == "IN_REVIEW" and wakes() == [2]


async def test_what_a_stopped_attempt_was_asked_is_not_lost(broker):
    """Stopped while it worked on the operator's second wish: "go on" still means both, for the agent and the reviewer."""
    sched, client, _ = broker
    task_id, run_id, claim = await _working(sched, client)
    await _note(client, task_id, "Add an example to the README")
    _report(sched, claim, **PASSED)
    second = _claim(sched)
    assert second["attempt_no"] == 2 and sched.get_worker_runtime_config("node")["cancelled_leases"] == []
    stopped = await client.post(f"/api/live/runs/{run_id}/cancel", json={"project_id": PROJECT, "reason": "Stopped"})
    assert stopped.status_code == 200 and _status(sched, task_id) == "CANCELLED", stopped.text
    assert sched.get_worker_runtime_config("node")["cancelled_leases"] == [second["lease_id"]]  # its Worker ends it at once

    more = await client.post(f"/api/live/tasks/{task_id}/continue", json={"project_id": PROJECT, "message": "Go on, no sleep"})
    assert more.status_code == 200, more.text
    third = _claim(sched)

    told = third["task_spec"]["context_pack"]["followup_prompt"]
    assert third["attempt_no"] == 3 and told.startswith("Go on, no sleep\n\n") and told.endswith("Add an example to the README")
    detail = (await client.get(f"/api/live/tasks/{task_id}")).json()
    request = detail["task"]["spec"]["objective"]["summary"]
    assert request.count("Add an example to the README") == request.count("Go on, no sleep") == 1
    again = [e["payload"] for e in detail["events"] if e["event_type"] == "task.created" and e["attempt_no"]]
    assert [(p["message"], p["objective_append"]) for p in again] == [
        ("Add an example to the README", True), ("Go on, no sleep", True)]
    # The reviewer reads the whole request with the result, and nothing is left over once an attempt has reported.
    _report(sched, third, **PASSED)
    asked = compact_report(sched.get_task_report(project_id=PROJECT, task_id=task_id))["request"]
    assert asked.startswith("Add a login page") and "Add an example to the README" in asked and "Go on, no sleep" in asked
    await client.post(f"/api/live/tasks/{task_id}/continue", json={"project_id": PROJECT, "message": "Shorter, please"})
    assert _claim(sched)["task_spec"]["context_pack"]["followup_prompt"] == "Shorter, please"


@pytest.mark.parametrize("how", ["continue", "retry"])
async def test_a_session_that_never_heard_the_stopped_attempts_words_is_told_them(broker, how):
    sched, client, _ = broker
    task_id, run_id, claim = await _working(sched, client)
    await _note(client, task_id, "Add an example to the README")
    sched.submit_report({**make_report(claim, idempotency_key="r-1", **PASSED), "session_id": "session-1"})
    assert _claim(sched)["task_spec"]["context_pack"]["resume_session_id"] == "session-1"
    await client.post(f"/api/live/runs/{run_id}/cancel", json={"project_id": PROJECT, "reason": "Stopped"})
    body = {"message": "Go on"} if how == "continue" else {}
    sent = await client.post(f"/api/live/tasks/{task_id}/{how}", json={"project_id": PROJECT, **body})
    assert sent.status_code == 200, sent.text

    again = _claim(sched)

    pack = again["task_spec"]["context_pack"]
    if how == "continue":  # the first attempt's session goes on, and gets the words with this message
        assert pack["resume_session_id"] == "session-1" and "Add an example to the README" in pack["followup_prompt"]
    else:  # a new session, which gets the whole request
        assert not pack.get("resume_session_id")
    assert "Add an example to the README" in again["task_spec"]["objective"]["summary"]


async def test_a_planner_reads_of_its_own_task_only_what_was_added(broker):
    """It wrote the request itself, in the same session: only the operator's later words are new to it."""
    sched, _, _ = broker
    _policy(sched, WORKER)
    _register(sched, WORKER)
    run_id = sched.start_conversation_run(_conversation(sched), goal="Build it")["run"]["run_id"]
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id="t1", title="Its own")])

    def request():
        return sched.get_task_report(project_id=PROJECT, task_id="t1").get("request")

    _report(sched, _claim(sched), **PASSED)
    assert request() is None
    sched.continue_task_session(project_id=PROJECT, task_id="t1", message="In blue, please")
    _report(sched, _claim(sched), **PASSED)
    assert request().endswith("In blue, please") and "\n" not in request().removesuffix("\nIn blue, please")


async def test_words_go_along_when_a_failed_attempt_is_tried_again(broker):
    sched, client, _ = broker
    task_id, run_id, claim = await _working(sched, client)
    await _note(client, task_id, "Mind the empty name")
    _report(sched, claim, status="FAILED_VERIFICATION")
    assert _status(sched, task_id) == "QUEUED" and await _notes(client, task_id) == ["Mind the empty name"]

    again = _claim(sched)

    assert "Mind the empty name" in again["task_spec"]["objective"]["summary"]
    assert again["task_context"]["spec_amended"] is True
    assert await _notes(client, task_id) == [] and "task.spec_amended" in _types(sched, run_id)
    stored = sched.storage.loads(sched.storage.query_one(
        "SELECT spec_json FROM tasks WHERE task_id = ?", (task_id,))["spec_json"])
    assert stored["objective"]["summary"].count("Mind the empty name") == 1


@pytest.mark.parametrize("stop", ["exhausted", "question", "paused"])
async def test_words_never_restart_a_task_that_stopped(broker, stop):
    sched, client, _ = broker
    task_id, run_id, claim = await _working(sched, client)
    await _note(client, task_id, "Go on")
    if stop == "exhausted":
        _set(sched, "UPDATE tasks SET max_retries = 1 WHERE task_id = ?", task_id)
        _report(sched, claim, status="FAILED_VERIFICATION")
    elif stop == "question":
        _report(sched, claim, status="BLOCKED_NEEDS_DECISION")
    else:
        _set(sched, "UPDATE runs SET status = 'PAUSED_CIRCUIT_OPEN' WHERE run_id = ?", run_id)
        _report(sched, claim, **PASSED)
        assert sched.get_run(run_id)["status"] == "PAUSED_CIRCUIT_OPEN"
    assert _status(sched, task_id) == {
        "exhausted": "FAILED_EXHAUSTED", "question": "NEEDS_DECISION", "paused": "IN_REVIEW"}[stop]
    assert await _notes(client, task_id) == ["Go on"]
    taken = await client.request("DELETE", f"/api/live/tasks/{task_id}/notes/n-1", params={"project_id": PROJECT})
    assert taken.json() == {"text": "Go on"} and await _notes(client, task_id) == []


async def test_a_review_is_asked_for_when_going_on_fails(broker, monkeypatch):
    sched, client, _ = broker
    task_id, run_id, claim = await _working(sched, client)
    await _note(client, task_id, "Go on")
    monkeypatch.setattr(sched, "continue_task_session", lambda **_: (_ for _ in ()).throw(PolicyViolationError("no")))
    _report(sched, claim, **PASSED)
    assert _status(sched, task_id) == "IN_REVIEW" and await _notes(client, task_id) == ["Go on"]
    flags = [bool(sched.storage.loads(row["event_json"])["payload"].get("goes_on")) for row in sched.storage.query_all(
        "SELECT event_json FROM events WHERE task_id = ? AND event_type = 'task.submitted' ORDER BY seq", (task_id,))]
    assert flags == [True, False]


async def test_what_cannot_be_kept_or_taken_back_is_refused(broker):
    sched, client, _ = broker
    task_id, run_id, claim = await _working(sched, client)
    await _note(client, task_id, " ", status=400)
    await _note(client, task_id, "x" * 2001, status=400)
    for n in range(3):
        await _note(client, task_id, "x" * 2000, f"long-{n}")
    await _note(client, task_id, "x" * 2000, "long-3", status=400)  # the request it joins ends at 8000 characters
    gone = await client.request("DELETE", f"/api/live/tasks/{task_id}/notes/none", params={"project_id": PROJECT})
    assert gone.status_code == 409
    _set(sched, "DELETE FROM task_notes")
    _report(sched, claim, **PASSED)
    await _note(client, task_id, "Too late", status=409)
