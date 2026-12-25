"""F54 conversations (docs/14): storage, routes, feed, and how they meet Brain messages, the inbox and stall checks."""

from __future__ import annotations

import sqlite3
import time

import httpx
import pytest

from helpers import make_report, passing_result, sample_project_cfg, sample_task
from ma_brain.handoff_policy import compact_event
from ma_broker.scheduler import BrokerScheduler, PolicyViolationError, StateConflictError
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_conversations

PROJECT = "talk"
OTHER = "elsewhere"
BRAIN = "planner"
PEER = "peer-planner"
WORKER = "local-mock-1"
RPC = "/api/v1/brain"
LIVE = "/api/live/conversations"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, anyio_backend):
    cfg = BrokerConfig(data_dir=tmp_path, network_mode="lan", allow_loopback_dev=True)
    app = create_unified_app(cfg, auto_seed_project=False)
    scheduler = app.state.scheduler
    scheduler.register_project(sample_project_cfg(PROJECT))
    scheduler.register_project(sample_project_cfg(OTHER))
    headers = {"operator": {"Authorization": f"Bearer {app.state.operator_token}"}}
    for brain_id in (BRAIN, PEER):
        token = scheduler.create_brain(brain_id, brain_id, [PROJECT])
        headers[brain_id] = {"Authorization": f"Bearer {token}"}
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: [WORKER]}})
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as client:
            yield scheduler, client, headers, app
    finally:
        app.state.storage.close()


async def _create(client, headers, **body):
    response = await client.post(LIVE, headers=headers["operator"], json={"project_id": PROJECT, "brain_id": BRAIN, **body})
    assert response.status_code == 200, response.text
    return response.json()


async def _say(client, headers, conversation_id, text):
    response = await client.post(f"{LIVE}/{conversation_id}/messages", headers=headers["operator"], json={"text": text})
    assert response.status_code == 200, response.text
    return response.json()


async def _reply(client, headers, text, **body):
    response = await client.post(
        f"{RPC}/messages", headers=headers[BRAIN], json={"project_id": PROJECT, "text": text, **body},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _feed(client, headers, conversation_id, **params):
    response = await client.get(f"{LIVE}/{conversation_id}/feed", headers=headers["operator"], params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _events(scheduler, event_type):
    return [
        scheduler.storage.loads(row["event_json"])
        for row in scheduler.storage.query_all("SELECT event_json FROM events WHERE event_type = ? ORDER BY seq", (event_type,))
    ]


def _task(run_id, task_id, **fields):
    return sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title=f"Task {task_id}", **fields)


@pytest.mark.anyio
async def test_create_and_update_check_project_brain_and_autonomy(broker):
    scheduler, client, headers, app = broker
    operator = headers["operator"]
    created = await _create(client, headers)
    assert {key: created[key] for key in ("project_id", "brain_id", "title", "autonomy", "state", "run_ids")} == {
        "project_id": PROJECT, "brain_id": BRAIN, "title": "New conversation", "autonomy": "semi", "state": "chat",
        "run_ids": [],
    }
    assert (created["active_run_id"], created["unread"], created["legacy"], created["read_only"]) == (None, 0, False, False)
    (event,) = _events(scheduler, "conversation.created")
    assert event["payload"] == {"conversation_id": created["conversation_id"], "brain_id": BRAIN}

    assert (await client.post(LIVE, headers=operator, json={"project_id": PROJECT})).status_code == 422
    app.state.studio_store.mutate(lambda state: state["inventory"]["agents"].append(
        {"id": "canvas-planner", "kind": "agent", "role": "brain", "brain_id": BRAIN},
    ))
    via_agent = await client.post(LIVE, headers=operator, json={"project_id": PROJECT, "brain_id": "canvas-planner"})
    assert via_agent.status_code == 200 and via_agent.json()["brain_id"] == BRAIN
    assert (await client.post(LIVE, json={"project_id": PROJECT, "brain_id": BRAIN})).status_code == 401
    assert (await client.post(LIVE, headers=headers[BRAIN], json={"project_id": PROJECT, "brain_id": BRAIN})).status_code == 401
    cases = [
        ({"project_id": "missing"}, 404),
        ({"project_id": OTHER}, 409),  # the Brain is not on that project
        ({"brain_id": "nobody"}, 409),
        ({"autonomy": "yolo"}, 400),
    ]
    for body, status in cases:
        response = await client.post(LIVE, headers=operator, json={"project_id": PROJECT, "brain_id": BRAIN, **body})
        assert response.status_code == status, (body, response.text)

    path = f"{LIVE}/{created['conversation_id']}"
    updated = await client.patch(path, headers=operator, json={"title": "  登录页  ", "autonomy": "full"})
    assert updated.status_code == 200, updated.text
    assert (updated.json()["title"], updated.json()["autonomy"]) == ("登录页", "full")
    assert _events(scheduler, "conversation.updated")[-1]["payload"]["autonomy"] == "full"
    assert (await client.patch(path, headers=operator, json={"reset_session": True})).json()["autonomy"] == "full"
    assert _events(scheduler, "conversation.updated")[-1]["payload"]["session_reset"] is True
    assert (await client.patch(path, headers=operator, json={"autonomy": "max"})).status_code == 400
    assert (await client.patch(path, headers=operator, json={"title": " "})).status_code == 400
    assert (await client.patch(path, headers=headers[BRAIN], json={"autonomy": "full"})).status_code == 401
    assert (await client.patch(f"{LIVE}/conv-missing", headers=operator, json={"title": "x"})).status_code == 404
    assert (await client.get(f"{LIVE}/conv-missing", headers=operator)).status_code == 404


@pytest.mark.anyio
async def test_message_wakes_the_brain_and_its_reply_returns_to_the_conversation(broker):
    scheduler, client, headers, app = broker
    conversation = await _create(client, headers)
    cid = conversation["conversation_id"]
    message = await _say(client, headers, cid, "\n  修一下登录页  \n细节见 issue 12")
    assert (message["conversation_id"], message["kind"], message["run_id"]) == (cid, "operator", None)
    assert scheduler.get_conversation(cid)["title"] == "修一下登录页"

    wait = {"project_id": PROJECT, "timeout_sec": 0, "coalesce_ms": 0}
    (event,) = (await client.post(f"{RPC}/events/await", headers=headers[BRAIN], json=wait)).json()["events"]
    assert event["event_type"] == "brain.message"
    assert event["payload"]["conversation_id"] == cid
    assert compact_event(event)["conversation_id"] == cid
    assert (await client.post(f"{RPC}/events/await", headers=headers[PEER], json=wait)).json()["events"] == []

    reply = await _reply(client, headers, "好的，我先看看", in_reply_to=message["message_id"])
    assert (reply["conversation_id"], reply["kind"]) == (cid, "reply")
    (reply_event,) = _events(scheduler, "brain.reply")
    assert reply_event["payload"]["conversation_id"] == cid
    assert scheduler.get_conversation(cid)["unread"] == 1

    inbox = [item for item in scheduler.get_operator_inbox(PROJECT)["items"] if item["kind"] == "brain_message"]
    (item,) = inbox
    assert item["conversation_id"] == cid and item["message_id"] == reply["message_id"]
    (action,) = [action for action in item["actions"] if action["id"] == "reply"]
    assert action["path"] == f"{LIVE}/{cid}/messages" and action["body"] == {"text": ""}

    # A Brain message outside any conversation is its own thread: answering in the conversation leaves it unread.
    loose = await _reply(client, headers, "另一件事")
    assert loose["conversation_id"] is None
    await _say(client, headers, cid, "继续")
    assert scheduler.get_conversation(cid)["unread"] == 0
    (left,) = [item for item in scheduler.get_operator_inbox(PROJECT)["items"] if item["kind"] == "brain_message"]
    assert left["message_id"] == loose["message_id"] and "conversation_id" not in left

    # And an operator message outside conversations answers only its own thread, not the conversation's.
    unanswered = await _reply(client, headers, "还有一个问题", in_reply_to=message["message_id"])
    assert unanswered["run_id"] is None and scheduler.get_conversation(cid)["unread"] == 1
    old_entry = f"/api/live/brains/{BRAIN}/messages"
    outside = await client.post(old_entry, headers=headers["operator"], json={"project_id": PROJECT, "text": "旧入口"})
    assert outside.status_code == 200 and outside.json()["conversation_id"] is None
    assert scheduler.get_conversation(cid)["unread"] == 1
    assert [item["message_id"] for item in scheduler.get_operator_inbox(PROJECT)["items"]
            if item["kind"] == "brain_message"] == [unanswered["message_id"]]

    started = scheduler.start_conversation_run(cid, goal="改登录页", autonomy="full")
    assert started["run"]["autonomy"] == "full" and started["conversation"]["autonomy"] == "full"
    run_id = started["run"]["run_id"]
    by_run = await _reply(client, headers, "开始规划", run_id=run_id)
    assert by_run["conversation_id"] == cid
    assert [item["message_id"] for item in scheduler.get_operator_inbox(PROJECT)["items"]
            if item["kind"] == "brain_message"] == [by_run["message_id"]]
    scheduler.cancel_run(project_id=PROJECT, run_id=run_id)
    scheduler.archive_conversation(cid)
    assert [item for item in scheduler.get_operator_inbox(PROJECT)["items"] if item["kind"] == "brain_message"] == []
    refused = await client.post(old_entry, headers=headers["operator"], json={
        "project_id": PROJECT, "run_id": run_id, "text": "已归档",
    })
    assert refused.status_code == 409


@pytest.mark.anyio
async def test_one_open_run_per_conversation_and_archive_waits_for_it(broker):
    scheduler, client, headers, app = broker
    operator = headers["operator"]
    cid = (await _create(client, headers, autonomy="suggest"))["conversation_id"]
    start = f"{LIVE}/{cid}/start"
    assert (await client.post(start, headers=operator, json={"goal": "  "})).status_code == 400
    assert (await client.post(f"{LIVE}/conv-missing/start", headers=operator, json={"goal": "x"})).status_code == 404

    synced = []
    real_sync = live_conversations._publish_canvas_policies

    def record_sync(state, sched, **kwargs):
        synced.append(kwargs)
        return real_sync(state, sched, **kwargs)

    live_conversations._publish_canvas_policies = record_sync
    try:
        started = await client.post(start, headers=operator, json={
            "goal": "把登录页改成两栏\n并补测试", "auto_merge_low_risk": True,
        })
    finally:
        live_conversations._publish_canvas_policies = real_sync
    assert started.status_code == 200, started.text
    assert synced == [{"only_project_id": PROJECT}]
    run = started.json()["run"]
    assert (run["autonomy"], run["title"]) == ("suggest", "把登录页改成两栏")
    view = started.json()["conversation"]
    assert (view["state"], view["active_run_id"], view["run_ids"]) == ("active", run["run_id"], [run["run_id"]])
    assert view["title"] == "把登录页改成两栏"  # started before any message: the run's title names the conversation
    stored = scheduler.storage.query_one(
        "SELECT conversation_id, owner_brain_id, auto_merge_low_risk FROM runs WHERE run_id = ?", (run["run_id"],),
    )
    # The dispatch window's auto-merge option comes along when it hands work to a Brain through a conversation.
    assert (stored["conversation_id"], stored["owner_brain_id"], stored["auto_merge_low_risk"]) == (cid, BRAIN, 1)
    # A message about the conversation's run sent from the older per-Brain chat joins the conversation too.
    old_entry = await client.post(f"/api/live/brains/{BRAIN}/messages", headers=operator, json={
        "project_id": PROJECT, "run_id": run["run_id"], "text": "从旧入口问",
    })
    assert old_entry.status_code == 200 and old_entry.json()["conversation_id"] == cid
    (planning,) = _events(scheduler, "run.planning_requested")
    assert planning["payload"]["conversation_id"] == cid
    assert compact_event(planning)["conversation_id"] == cid
    assert _events(scheduler, "run.started")[-1]["payload"]["conversation_id"] == cid

    second = await client.post(start, headers=operator, json={"goal": "另一件事", "autonomy": "full"})
    assert second.status_code == 409 and "one at a time" in second.json()["detail"]
    assert scheduler.get_conversation(cid)["autonomy"] == "suggest"  # a refused start changes nothing
    assert (await client.post(f"{LIVE}/{cid}/archive", headers=operator)).status_code == 409
    idle = scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]
    with pytest.raises(StateConflictError, match="is with Brain"):  # a run joins only its own Brain's conversation
        scheduler.create_or_update_run(
            project_id=PROJECT, title="t", goal="g", planning_brain_id=PEER, conversation_id=idle,
        )
    scheduler.create_or_update_run(project_id=PROJECT, title="t", goal="g", run_id="run-loose", planning_brain_id=BRAIN)
    with pytest.raises(StateConflictError, match="Only a new run"):  # and an existing run cannot be moved into one
        scheduler.create_or_update_run(
            project_id=PROJECT, title="t", goal="g", run_id="run-loose", planning_brain_id=BRAIN, conversation_id=idle,
        )
    assert scheduler.storage.query_one("SELECT conversation_id FROM runs WHERE run_id = 'run-loose'")["conversation_id"] is None
    assert scheduler.get_conversation(idle)["run_ids"] == []

    scheduler.submit_task_dag(project_id=PROJECT, run_id=run["run_id"], brain_id=BRAIN, tasks=[
        _task(run["run_id"], "root"), _task(run["run_id"], "leaf", depends_on=["root"]),
    ])
    feed = await _feed(client, headers, cid)
    (proposed,) = [card for card in feed["cards"] if card["kind"] == "plan_proposed"]
    assert [task["task_id"] for task in proposed["tasks"]] == ["root", "leaf"]
    assert "tasks_dispatched" not in [card["kind"] for card in feed["cards"]]
    state = feed["state"]
    assert state["run"]["task_counts"] == {"AWAITING_APPROVAL": 2}
    assert [(task["task_id"], task["depends_on"]) for task in state["awaiting_approval"]] == [
        ("root", []), ("leaf", ["root"]),
    ]

    def autonomy():
        stored = scheduler.storage.query_one("SELECT autonomy FROM runs WHERE run_id = ?", (run["run_id"],))
        return scheduler.get_conversation(cid)["autonomy"], stored["autonomy"]

    assert (await client.patch(f"{LIVE}/{cid}", headers=operator, json={"autonomy": "semi"})).status_code == 200
    assert autonomy() == ("semi", "semi")
    scheduler.set_run_autonomy(run["run_id"], "suggest")
    assert autonomy() == ("suggest", "suggest")
    with pytest.raises(StateConflictError, match="not to another Brain"):
        scheduler.set_run_owner(run["run_id"], PEER)
    assert scheduler.set_run_owner(run["run_id"], None)["owner_brain_id"] is None  # the operator may take it over
    assert scheduler.set_run_owner(run["run_id"], BRAIN)["owner_brain_id"] == BRAIN  # and hand it back
    assert _events(scheduler, "run.planning_requested")[-1]["payload"]["conversation_id"] == cid

    scheduler.approve_run_dag(run["run_id"], ["root"])
    scheduler.reject_run_dag(run["run_id"], "先只做 root")
    scheduler.cancel_run(project_id=PROJECT, run_id=run["run_id"])
    assert scheduler.get_conversation(cid)["state"] == "done"
    cards = (await _feed(client, headers, cid))["cards"]
    (rejected,) = [card for card in cards if card["kind"] == "plan_rejected"]
    assert rejected["feedback"] == "先只做 root"

    # A finished run of the conversation cannot reopen while another of its runs is open, nor once it is archived.
    newer = scheduler.start_conversation_run(cid, goal="第二批")["run"]["run_id"]
    with pytest.raises(StateConflictError, match="cannot reopen"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="root")
    with pytest.raises(StateConflictError, match="cannot reopen"):
        scheduler.continue_task_session(project_id=PROJECT, task_id="root", message="接着做")
    assert scheduler.storage.query_one("SELECT status FROM runs WHERE run_id = ?", (run["run_id"],))["status"] == "ABORTED"
    scheduler.cancel_run(project_id=PROJECT, run_id=newer)
    archived = await client.post(f"{LIVE}/{cid}/archive", headers=operator)
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived_at"]
    assert scheduler.storage.query_one("SELECT archived_at FROM runs WHERE run_id = ?", (run["run_id"],))["archived_at"]
    assert _events(scheduler, "conversation.archived")[-1]["payload"]["run_ids"] == [run["run_id"], newer]
    assert [event["run_id"] for event in _events(scheduler, "run.archived")] == [run["run_id"], newer]
    with pytest.raises(StateConflictError, match="archived conversation"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="root")
    listed = (await client.get(LIVE, headers=operator, params={"project_id": PROJECT})).json()["conversations"]
    assert cid not in [view["conversation_id"] for view in listed]
    listed = (await client.get(LIVE, headers=operator, params={"project_id": PROJECT, "include_archived": True})).json()
    assert cid in [view["conversation_id"] for view in listed["conversations"]]
    assert (await client.post(f"{LIVE}/{cid}/messages", headers=operator, json={"text": "还在吗"})).status_code == 409
    assert (await client.post(start, headers=operator, json={"goal": "再来"})).status_code == 409
    assert (await client.post(f"{LIVE}/{cid}/archive", headers=operator)).status_code == 200  # idempotent


@pytest.mark.anyio
async def test_the_state_says_how_much_the_plan_grew_while_additions_wait(broker):
    scheduler, client, headers, _ = broker
    cid = (await _create(client, headers))["conversation_id"]
    run_id = scheduler.start_conversation_run(cid, goal="第一批")["run"]["run_id"]

    async def state_after(*task_ids):
        scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN,
                                  tasks=[_task(run_id, task_id) for task_id in task_ids])
        return (await _feed(client, headers, cid))["state"]

    await state_after("p1")
    assert "plan_growth" not in await state_after("a1", "a2")
    state = await state_after("b1", "b2")
    assert state["plan_growth"] == {"planned": 1, "added": 2, "waiting": 2}
    assert [task["task_id"] for task in state["awaiting_approval"]] == ["b1", "b2"]


@pytest.mark.anyio
async def test_new_tasks_do_not_reopen_a_finished_run_beside_an_open_one(broker):
    scheduler, client, headers, app = broker
    cid = scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN, autonomy="suggest")["conversation_id"]
    first = scheduler.start_conversation_run(cid, goal="第一批")["run"]["run_id"]
    scheduler.submit_task_dag(project_id=PROJECT, run_id=first, brain_id=BRAIN, tasks=[
        _task(first, "kept"), _task(first, "dropped"),
    ])
    scheduler.approve_run_dag(first, ["kept"])
    scheduler.cancel_task(project_id=PROJECT, task_id="kept")
    scheduler.reject_run_dag(first, "不做了")
    assert scheduler.get_run(first)["status"] == "COMPLETED"
    second = scheduler.start_conversation_run(cid, goal="第二批")["run"]["run_id"]
    with pytest.raises(StateConflictError, match="cannot reopen"):
        scheduler.submit_task_dag(project_id=PROJECT, run_id=first, tasks=[_task(first, "more")])
    assert scheduler.get_run(first)["status"] == "COMPLETED"
    assert scheduler.storage.query_one("SELECT COUNT(*) AS n FROM tasks WHERE task_id = 'more'")["n"] == 0
    scheduler.cancel_run(project_id=PROJECT, run_id=second)
    # Pure chat: a Brain never adds tasks to a finished conversation run; new work there is a proposed run.
    with pytest.raises(PolicyViolationError, match="propose_run"):
        scheduler.submit_task_dag(project_id=PROJECT, run_id=first, brain_id=BRAIN, tasks=[_task(first, "more")])
    reopened = scheduler.submit_task_dag(project_id=PROJECT, run_id=first, tasks=[_task(first, "more")])
    assert reopened["task_ids"] == ["more"] and scheduler.get_conversation(cid)["active_run_id"] == first


@pytest.mark.anyio
async def test_a_proposal_is_a_start_button_that_starts_one_run(broker):
    scheduler, client, headers, app = broker
    cid = (await _create(client, headers))["conversation_id"]
    asked = await _say(client, headers, cid, "登录页能改成两栏吗？")
    loose = await client.post(f"{RPC}/messages", headers=headers[BRAIN], json={
        "project_id": PROJECT, "text": "x", "propose_run": {"goal": "g"},
    })
    assert loose.status_code == 400 and "conversation" in loose.text
    reply = await _reply(client, headers, "可以，要改 3 个文件", in_reply_to=asked["message_id"],
                         propose_run={"title": "两栏登录页", "goal": "登录页改两栏"})
    assert reply["proposal"]["run_id"] is None and "only in the managed turn" in reply["proposal"]["note"]
    (card,) = [c for c in (await _feed(client, headers, cid))["cards"] if c["kind"] == "brain_reply"]
    assert card["proposal"] == {"title": "两栏登录页", "goal": "登录页改两栏", "run_id": None, "startable": True}

    start = f"{LIVE}/{cid}/start"
    not_one = await client.post(start, headers=headers["operator"], json={"from_message_id": asked["message_id"], "goal": "x"})
    assert not_one.status_code == 400 and "no run proposal" in not_one.text
    started = await client.post(start, headers=headers["operator"], json={"from_message_id": reply["message_id"]})
    assert started.status_code == 200, started.text
    run = started.json()["run"]
    assert (run["title"], run["goal"]) == ("两栏登录页", "登录页改两栏")
    feed = (await _feed(client, headers, cid))["cards"]
    (card,) = [c for c in feed if c["kind"] == "brain_reply"]
    assert (card["proposal"]["run_id"], card["proposal"]["startable"]) == (run["run_id"], False)
    (begun,) = [c for c in feed if c["kind"] == "run_started"]
    assert (begun["started_by"], begun["from_message_id"]) == ("operator", reply["message_id"])
    late = await _reply(client, headers, "还可以加记住我", in_reply_to=asked["message_id"], propose_run={"goal": "记住我"})
    (card,) = [c for c in (await _feed(client, headers, cid))["cards"] if c.get("message_id") == late["message_id"]]
    assert card["proposal"]["startable"] is False, "a run is open"
    scheduler.cancel_run(project_id=PROJECT, run_id=run["run_id"])
    again = await client.post(start, headers=headers["operator"], json={"from_message_id": reply["message_id"]})
    assert again.status_code == 409 and "already started" in again.text


@pytest.mark.anyio
async def test_a_brain_reopens_a_finished_conversation_run_only_to_recover_a_failed_task(broker):
    scheduler, client, headers, app = broker
    cid = scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]
    run = scheduler.start_conversation_run(cid, goal="g")["run"]["run_id"]
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run, brain_id=BRAIN, tasks=[
        _task(run, "failed"), _task(run, "stopped"),
    ])
    with scheduler.storage.transaction() as conn:  # where a run ends when its last task fails for good
        conn.execute("UPDATE tasks SET status = 'FAILED_EXHAUSTED' WHERE task_id = 'failed'")
        conn.execute("UPDATE tasks SET status = 'CANCELLED' WHERE task_id = 'stopped'")
        conn.execute("UPDATE runs SET status = 'COMPLETED' WHERE run_id = ?", (run,))
    with pytest.raises(PolicyViolationError, match="propose_run"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="stopped", brain_id=BRAIN)
    with pytest.raises(PolicyViolationError, match="propose_run"):
        scheduler.continue_task_session(project_id=PROJECT, task_id="stopped", message="继续", brain_id=BRAIN)
    scheduler.retry_failed_task(project_id=PROJECT, task_id="failed", brain_id=BRAIN)
    assert scheduler.get_run(run)["status"] == "ACTIVE"
    scheduler.cancel_run(project_id=PROJECT, run_id=run)
    with scheduler.storage.transaction() as conn:  # a run the operator stopped still holds a task that failed
        conn.execute("UPDATE tasks SET status = 'FAILED_EXHAUSTED' WHERE task_id = 'failed'")
    with pytest.raises(PolicyViolationError, match="ABORTED"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="failed", brain_id=BRAIN)


@pytest.mark.anyio
async def test_a_conversation_limits_its_runs_to_the_chosen_agents_and_verification(broker):
    scheduler, client, headers, app = broker
    operator = headers["operator"]
    other = "local-mock-2"
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: [WORKER, other]}})
    cid = (await _create(client, headers))["conversation_id"]
    patch = f"{LIVE}/{cid}"
    refused = await client.patch(patch, headers=operator, json={"allowed_agents": ["stranger"]})
    assert refused.status_code == 400 and f"it may use: {WORKER}, {other}" in refused.json()["detail"]
    assert (await client.patch(patch, headers=operator, json={"verification": [{"cmd": 1}]})).status_code == 400
    check = [{"name": "unit", "cmd": "python -m pytest -q tests/unit", "required": True}]
    chosen = await client.patch(patch, headers=operator, json={"allowed_agents": [WORKER], "verification": check})
    assert (chosen.json()["allowed_agents"], chosen.json()["verification"]) == ([WORKER], check)
    assert (await _feed(client, headers, cid))["state"]["dispatch_targets"] == [WORKER, other]

    run = (await client.post(f"{LIVE}/{cid}/start", headers=operator, json={"goal": "改登录页"})).json()["run"]["run_id"]
    planning = compact_event(_events(scheduler, "run.planning_requested")[-1])
    assert (planning["allowed_agents"], planning["verification"]) == ([WORKER], check)
    started = next(card for card in (await _feed(client, headers, cid))["cards"] if card["kind"] == "run_started")
    assert (started["allowed_agents"], started["verification"]) == ([WORKER], check)

    with pytest.raises(PolicyViolationError, match=f"may dispatch only to {WORKER}"):
        scheduler.submit_task_dag(project_id=PROJECT, run_id=run, brain_id=BRAIN, tasks=[
            _task(run, "elsewhere", target_agent=other),
        ])
    bare = _task(run, "bare")
    bare["verification"]["commands"] = []
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run, brain_id=BRAIN, tasks=[bare])
    stored = scheduler.storage.query_one("SELECT spec_json FROM tasks WHERE task_id = 'bare'")
    assert scheduler.storage.loads(stored["spec_json"])["verification"]["commands"] == check
    with pytest.raises(PolicyViolationError, match="may dispatch only"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="bare", brain_id=BRAIN, next_target_agent=other)
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE tasks SET status = 'IN_REVIEW' WHERE task_id = 'bare'")
    with pytest.raises(PolicyViolationError, match="may dispatch only"):
        scheduler.reject_and_requeue_task(
            project_id=PROJECT, task_id="bare", review_feedback="换人", next_target_agent=other, brain_id=BRAIN,
        )
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE tasks SET status = 'CANCELLED' WHERE task_id = 'bare'")
    with pytest.raises(PolicyViolationError, match="may dispatch only"):
        scheduler.continue_task_session(
            project_id=PROJECT, task_id="bare", message="继续", next_target_agent=other, brain_id=BRAIN,
        )
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run, tasks=[_task(run, "by-operator", target_agent=other)])

    cleared = await client.patch(patch, headers=operator, json={"allowed_agents": []})  # the open run follows
    assert cleared.json()["allowed_agents"] is None and cleared.json()["verification"] == check
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run, brain_id=BRAIN, tasks=[
        _task(run, "now-allowed", target_agent=other),
    ])


@pytest.mark.anyio
async def test_archiving_finished_conversations_keeps_unread_replies_and_can_be_undone(broker):
    scheduler, client, headers, app = broker
    operator = headers["operator"]

    def finish(run_id):
        with scheduler.storage.transaction() as conn:
            conn.execute("UPDATE runs SET status = 'COMPLETED' WHERE run_id = ?", (run_id,))

    done = scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]
    first = scheduler.start_conversation_run(done, goal="第一批")["run"]["run_id"]
    finish(first)
    scheduler.set_run_archived(project_id=PROJECT, run_id=first, archived=True)
    second = scheduler.start_conversation_run(done, goal="第二批")["run"]["run_id"]
    finish(second)
    unread = scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]
    finish(scheduler.start_conversation_run(unread, goal="g")["run"]["run_id"])
    asked = await _say(client, headers, unread, "做完了吗")
    await _reply(client, headers, "做完了", in_reply_to=asked["message_id"])
    chat = scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]
    active = scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]
    scheduler.start_conversation_run(active, goal="g")
    scheduler.create_or_update_run(project_id=PROJECT, title="旧批次", goal="g", run_id="run-old")
    finish("run-old")

    response = await client.post(f"/api/live/projects/{PROJECT}/conversations/archive-done", headers=operator)
    assert response.status_code == 200, response.text
    assert sorted(response.json()["archived"]) == sorted([done, "run:run-old"])
    assert response.json()["kept_unread"] == [unread]
    listed = (await client.get(LIVE, headers=operator, params={"project_id": PROJECT})).json()["conversations"]
    assert sorted(view["conversation_id"] for view in listed) == sorted([unread, chat, active])

    restored = await client.post(f"{LIVE}/{done}/unarchive", headers=operator)
    assert restored.status_code == 200 and restored.json()["archived_at"] is None
    archived = {row["run_id"]: row["archived_at"] for row in scheduler.storage.query_all(
        "SELECT run_id, archived_at FROM runs WHERE conversation_id = ?", (done,),
    )}
    assert archived[second] is None and archived[first]  # a run archived on its own stays archived
    assert _events(scheduler, "conversation.unarchived")[-1]["payload"]["run_ids"] == [second]
    assert (await client.post(f"{LIVE}/run:run-old/unarchive", headers=operator)).json()["archived_at"] is None


@pytest.mark.anyio
async def test_feed_cards_follow_the_conversation_with_a_seq_cursor(broker):
    scheduler, client, headers, app = broker
    cid = (await _create(client, headers))["conversation_id"]
    other = (await _create(client, headers))["conversation_id"]
    asked = await _say(client, headers, cid, "做个登录页")
    await _say(client, headers, other, "别的对话")
    await _reply(client, headers, "收到" + "长" * 2500, in_reply_to=asked["message_id"])
    run = scheduler.start_conversation_run(cid, goal="登录页两栏")["run"]
    run_id = run["run_id"]
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        _task(run_id, "ui"), _task(run_id, "api"),
    ])

    feed = await _feed(client, headers, cid)
    kinds = [card["kind"] for card in feed["cards"]]
    assert kinds == ["operator_message", "brain_reply", "run_started", "tasks_dispatched"]
    said, replied, started, dispatched = feed["cards"]
    assert (said["text"], said["message_id"]) == ("做个登录页", asked["message_id"])
    assert replied["truncated"] and len(replied["text"]) == 2000 and replied["in_reply_to"] == asked["message_id"]
    assert (started["goal"], started["autonomy"], started["run_id"]) == ("登录页两栏", "semi", run_id)
    assert [task["task_id"] for task in dispatched["tasks"]] == ["ui", "api"]
    assert all(task["target_agent"] == WORKER for task in dispatched["tasks"])
    assert [card["seq"] for card in feed["cards"]] == sorted(card["seq"] for card in feed["cards"])
    assert feed["more"] is False and feed["next_seq"] >= dispatched["seq"]
    assert feed["state"]["brain"]["brain_id"] == BRAIN
    assert feed["state"]["run"]["run_id"] == run_id

    cursor = feed["next_seq"]
    assert (await _feed(client, headers, cid, after_seq=cursor))["cards"] == []
    await _say(client, headers, other, "不影响这里")
    later = await _say(client, headers, cid, "进度？")
    (card,) = (await _feed(client, headers, cid, after_seq=cursor))["cards"]
    assert (card["kind"], card["message_id"], card["run_id"]) == ("operator_message", later["message_id"], run_id)
    page = await _feed(client, headers, cid, limit=1)
    assert page["more"] is True and len(page["cards"]) == 1 and page["next_seq"] == said["seq"]

    claim = scheduler.claim_tasks(node_id="node", executor_ids=[WORKER], max_items=1)[0]
    running = (await _feed(client, headers, cid, after_seq=cursor))["state"]["running"]
    assert [task["task_id"] for task in running] == [claim["task_spec"]["task_id"]]
    scheduler.submit_report(make_report(claim, idempotency_key="f54-feed"))
    after = await _feed(client, headers, cid, after_seq=cursor, limit=2)
    assert [card["kind"] for card in after["cards"]] == ["operator_message", "review_ready"]
    assert after["more"] is False
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE tasks SET needs_operator = 1 WHERE task_id = ?", (claim["task_spec"]["task_id"],))
    escalated = (await _feed(client, headers, cid, after_seq=after["next_seq"]))["state"]["in_review"]
    # An escalated task waits for the operator even where the Brain reviews (semi-auto).
    assert [(task["task_id"], task["needs_operator"]) for task in escalated] == [(claim["task_spec"]["task_id"], True)]
    scheduler.reject_and_requeue_task(
        project_id=PROJECT, task_id=claim["task_spec"]["task_id"], review_feedback="按钮颜色不对",
    )
    sent_back = (await _feed(client, headers, cid, after_seq=after["next_seq"]))["cards"]
    assert [(card["kind"], card["feedback"], card["by"]) for card in sent_back] == [("sent_back", "按钮颜色不对", "operator")]
    scheduler.cancel_run(project_id=PROJECT, run_id=run_id)
    with scheduler.storage.transaction() as conn:  # a task the Brain dropped from the plan counts as cancelled too
        conn.execute("UPDATE tasks SET status = 'DROPPED' WHERE task_id = 'api'")
    ended = (await _feed(client, headers, cid, after_seq=after["next_seq"]))["cards"]
    assert [card["kind"] for card in ended] == ["sent_back", "cancelled", "run_aborted"]
    assert sorted(task["task_id"] for task in ended[1]["tasks"]) == ["api", "ui"]
    # A run's end reads as its tasks' outcome, not the Broker's log line.
    assert (ended[2]["counts"], ended[2]["by"]) == ({"accepted": 0, "failed": 0, "cancelled": 2}, "operator")
    review = after["cards"][-1]
    assert review["kind"] == "review_ready" and review["task"]["task_id"] == claim["task_spec"]["task_id"]
    assert [task["task_id"] for task in after["state"]["in_review"]] == [claim["task_spec"]["task_id"]]
    assert after["state"]["running"] == []

    cursor = (await _feed(client, headers, cid))["next_seq"]
    with scheduler.storage.transaction() as conn:
        scheduler._emit_event(
            conn=conn, event_type="task.escalated", severity="WARN", project_id=PROJECT, run_id=run_id,
            task_id="ui", attempt_no=1, actor_kind="human", actor_id="operator", summary="Scope override approved",
            payload={"kind": "scope_override", "reason": "operator", "files": ["docs/notes.md"]},
        )
        scheduler._emit_event(
            conn=conn, event_type="run.completed", severity="WARN", project_id=PROJECT, run_id=run_id,
            actor_kind="broker", actor_id="scheduler", summary="Run finished",
            payload={"closing_check": {"status": "FAILED", "finished_by": "operator", "reason": "测试不稳定"}},
        )
    # Accepting changes outside a task's scope is logged as `task.escalated`, but it is the operator's own decision.
    override, finished = (await _feed(client, headers, cid, after_seq=cursor))["cards"]
    assert (override["kind"], override["files"]) == ("scope_override", ["docs/notes.md"])
    # A run finished without its closing check says so, with who decided and why.
    assert finished["closing_check"] == {"status": "FAILED", "finished_by": "operator", "reason": "测试不稳定"}
    # The Brain's milestone report on the run reaches the conversation in full, even after the run has ended.
    body = "做完了两栏布局。\n没验证：手机宽度。" + "细" * 3000
    scheduler.write_milestone_report(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, title="登录页", summary_md=body)
    report = (await _feed(client, headers, cid, after_seq=override["seq"]))["cards"][-1]
    assert (report["kind"], report["title"], report["text"], report["run_id"]) == ("milestone_report", "登录页", body, run_id)


@pytest.mark.anyio
async def test_a_failed_task_card_names_the_checks_that_did_not_pass(broker):
    scheduler, client, headers, app = broker
    cid = (await _create(client, headers))["conversation_id"]
    run_id = scheduler.start_conversation_run(cid, goal="登录页")["run"]["run_id"]
    task = {**_task(run_id, "ui"), "execution_limits": {"max_retries": 1}}
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[task])
    (claim,) = scheduler.claim_tasks(node_id="node", executor_ids=[WORKER], max_items=1)
    scheduler.submit_report(make_report(claim, idempotency_key="f63-fail", status="FAILED_VERIFICATION", verification_results=[
        {**passing_result("lint"), "output_tail": "ok"},
        {**passing_result(), "passed": False, "exit_code": 1, "output_tail": "AssertionError: 1 != 2"},
    ]))

    (card,) = [card for card in (await _feed(client, headers, cid))["cards"] if card["kind"] == "task_failed"]
    # Names and the report's status only (invariant 4): no command line, no output.
    assert (card["task"]["task_id"], card["report_status"], card["failed_checks"]) == (
        "ui", "FAILED_VERIFICATION", ["unit-tests"],
    )
    assert "AssertionError" not in str(card)


@pytest.mark.anyio
async def test_an_attempt_that_failed_and_is_tried_again_has_a_card_of_its_own(broker):
    """Without it a conversation shows a failure only once every attempt is used up. The events of older batches are
    the same, so they show it too, also those written before an event carried its report's digest."""
    scheduler, client, headers, app = broker
    cid = (await _create(client, headers))["conversation_id"]
    run_id = scheduler.start_conversation_run(cid, goal="登录页")["run"]["run_id"]
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[_task(run_id, "ui")])
    (claim,) = scheduler.claim_tasks(node_id="node", executor_ids=[WORKER], max_items=1)
    scheduler.submit_report(make_report(claim, idempotency_key="first", status="FAILED_VERIFICATION", verification_results=[
        {**passing_result("lint"), "output_tail": "ok"},
        {**passing_result(), "passed": False, "exit_code": 1, "output_tail": "AssertionError: 1 != 2"},
    ]))
    with scheduler.storage.transaction() as conn:
        scheduler._emit_event(
            conn=conn, event_type="task.failed_retryable", severity="WARN", project_id=PROJECT, run_id=run_id, task_id="ui",
            attempt_no=2, actor_kind="broker", actor_id="scheduler", summary="attempt #2 failed",
        )

    feed = await _feed(client, headers, cid)
    first, old = [card for card in feed["cards"] if card["kind"] == "attempt_failed"]
    assert (first["task"]["task_id"], first["attempt_no"], first["report_status"], first["failed_checks"]) == (
        "ui", 1, "FAILED_VERIFICATION", ["unit-tests"],
    )
    assert "AssertionError" not in str(first)
    assert (old["attempt_no"], old["report_status"], old["failed_checks"]) == (2, None, [])
    assert not [card for card in feed["cards"] if card["kind"] == "task_failed"]


@pytest.mark.anyio
async def test_a_conversation_shows_its_runs_pull_requests_as_cards_and_in_its_state(broker):
    """F45: the PR events become cards linking only to https; the state says whether PRs are on and where each run's
    request stands now, since cards are never fetched twice."""
    scheduler, client, headers, app = broker
    cid = (await _create(client, headers))["conversation_id"]
    run_id = scheduler.start_conversation_run(cid, goal="登录页")["run"]["run_id"]
    state = (await _feed(client, headers, cid))["state"]
    assert (state["github_pr"], state["pull_requests"]) == (False, {})

    scheduler.set_github_pr(PROJECT, {"enabled": True, "token_ref": "env:GH_TOKEN"})
    with scheduler.storage.transaction() as conn:
        conn.execute(
            """INSERT INTO run_pull_requests (run_id, project_id, status, "commit", head_branch, base_branch,
               pr_number, pr_url, outcome, requested_by, created_at, updated_at)
               VALUES (?, ?, 'OPENED', 'abc', ?, 'main', 7, 'javascript:alert(1)', 'opened', 'operator', 'now', 'now')""",
            (run_id, PROJECT, f"bswat/{run_id}"),
        )
        for event_type, payload in (
            ("run.pr_failed", {"run_id": run_id, "outcome": "auth_failed", "reason": "r" * 500}),
            ("run.pr_opened", {"run_id": run_id, "head_branch": f"bswat/{run_id}", "base_branch": "main", "commit": "abc",
                               "pr_number": 7, "pr_url": "https://github.com/o/r/pull/7", "updated": False}),
            ("run.pr_opened", {"run_id": run_id, "pr_number": 7, "pr_url": "http://example.test/7", "updated": True}),
        ):
            scheduler._emit_event(conn=conn, project_id=PROJECT, run_id=run_id, actor_kind="broker", actor_id="scheduler",
                                  event_type=event_type, severity="INFO", summary="", payload=payload)
    feed = await _feed(client, headers, cid)
    failed, opened, odd = [card for card in feed["cards"] if card["kind"] in ("pr_opened", "pr_failed")]
    assert (failed["kind"], failed["outcome"], failed["reason"]) == ("pr_failed", "auth_failed", "r" * 300)
    assert (opened["pr_number"], opened["pr_url"], opened["updated"], opened["base_branch"]) == (
        7, "https://github.com/o/r/pull/7", False, "main",
    )
    assert (odd["pr_url"], odd["updated"]) == ("", True)
    assert feed["state"]["github_pr"] is True
    assert feed["state"]["pull_requests"] == {
        run_id: {"run_id": run_id, "status": "OPENED", "pr_number": 7, "pr_url": None, "outcome": "opened"},
    }


@pytest.mark.anyio
async def test_runs_started_elsewhere_are_read_only_entries(broker):
    scheduler, client, headers, app = broker
    operator = headers["operator"]
    scheduler.create_or_update_run(project_id=PROJECT, title="旧批次", goal="g", run_id="run-old", planning_brain_id=BRAIN)
    sent = await client.post(f"/api/live/brains/{BRAIN}/messages", headers=operator, json={
        "project_id": PROJECT, "run_id": "run-old", "text": "旧批次的消息",
    })
    assert sent.status_code == 200, sent.text
    await _create(client, headers)

    listed = (await client.get(LIVE, headers=operator, params={"project_id": PROJECT})).json()["conversations"]
    (legacy,) = [view for view in listed if view["legacy"]]
    assert {key: legacy[key] for key in ("conversation_id", "title", "state", "read_only", "brain_id", "run_ids")} == {
        "conversation_id": "run:run-old", "title": "旧批次", "state": "active", "read_only": True, "brain_id": BRAIN,
        "run_ids": ["run-old"],
    }
    cards = (await _feed(client, headers, "run:run-old"))["cards"]
    assert [card["kind"] for card in cards] == ["run_started", "operator_message"]
    assert cards[1]["message_id"] == sent.json()["message_id"]

    assert (await client.post(f"{LIVE}/run:run-old/messages", headers=operator, json={"text": "x"})).status_code == 409
    assert (await client.post(f"{LIVE}/run:run-old/start", headers=operator, json={"goal": "x"})).status_code == 409
    assert (await client.get(f"{LIVE}/run:missing", headers=operator)).status_code == 404
    assert (await client.post(f"{LIVE}/run:run-old/archive", headers=operator)).status_code in (400, 409)
    scheduler.cancel_run(project_id=PROJECT, run_id="run-old")
    archived = await client.post(f"{LIVE}/run:run-old/archive", headers=operator)
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived_at"]
    listed = (await client.get(LIVE, headers=operator, params={"project_id": PROJECT})).json()["conversations"]
    assert [view["legacy"] for view in listed] == [False]
    scheduler.create_or_update_run(project_id=PROJECT, title="无 Brain", goal="g", run_id="run-bare")
    assert (await _feed(client, headers, "run:run-bare"))["cards"][0]["started_by"] == "operator"


@pytest.mark.anyio
async def test_inbox_shows_the_latest_unread_reply_of_each_conversation(broker):
    scheduler, client, headers, app = broker
    first = (await _create(client, headers))["conversation_id"]
    second = (await _create(client, headers))["conversation_id"]
    asked_first = await _say(client, headers, first, "第一个")
    asked_second = await _say(client, headers, second, "第二个")
    await _reply(client, headers, "一", in_reply_to=asked_first["message_id"])
    latest_first = await _reply(client, headers, "一（补充）", in_reply_to=asked_first["message_id"])
    latest_second = await _reply(client, headers, "二", in_reply_to=asked_second["message_id"])
    items = [item for item in scheduler.get_operator_inbox(PROJECT)["items"] if item["kind"] == "brain_message"]
    assert sorted((item["conversation_id"], item["message_id"]) for item in items) == sorted([
        (first, latest_first["message_id"]), (second, latest_second["message_id"]),
    ])
    assert [view["unread"] for view in sorted(scheduler.list_conversations(PROJECT), key=lambda v: v["conversation_id"] != first)] == [2, 1]


@pytest.mark.anyio
async def test_stall_check_reads_replies_by_conversation(broker):
    scheduler, client, headers, app = broker
    first = (await _create(client, headers))["conversation_id"]
    second = (await _create(client, headers))["conversation_id"]

    def pending():
        # The Brain has read every event so far; only unanswered operator messages are left to find.
        last = scheduler.storage.query_one("SELECT MAX(seq) AS seq FROM events")["seq"]
        scheduler.record_brain_await(BRAIN, last_event_seq=last)
        with scheduler.storage.transaction() as conn:
            brain = dict(conn.execute("SELECT * FROM brains WHERE brain_id = ?", (BRAIN,)).fetchone())
            return scheduler._brain_stall_pending(conn, brain, time.time())

    asked = await _say(client, headers, first, "第一个问题")
    assert pending() == {"kind": "operator_message", "project_id": PROJECT, "run_id": None}
    await _reply(client, headers, "答复", in_reply_to=asked["message_id"])
    assert pending() is None
    await _say(client, headers, second, "第二个问题")
    # A later reply in the first conversation does not answer the message in the second.
    await _reply(client, headers, "补充", in_reply_to=asked["message_id"])
    assert pending() == {"kind": "operator_message", "project_id": PROJECT, "run_id": None}


@pytest.mark.anyio
async def test_a_conversation_belongs_to_its_canvas_and_is_read_only_while_another_governs(broker):
    """F61 ⑥: conversations and runs record their canvas; off the governing canvas one is read, not continued."""
    scheduler, client, headers, app = broker
    operator = headers["operator"]

    def govern(canvas_id):
        scheduler.set_topology_policy(PROJECT, {"canvas_id": canvas_id, "brain_dispatch": {BRAIN: [WORKER]}})

    async def listed(canvas_id):
        response = await client.get(LIVE, headers=operator, params={"project_id": PROJECT, "canvas_id": canvas_id})
        return [view["conversation_id"] for view in response.json()["conversations"]]

    unrecorded = (await _create(client, headers))["conversation_id"]  # no canvas governed the project yet
    govern("c1")
    elsewhere = await client.post(LIVE, headers=operator, json={"project_id": PROJECT, "brain_id": BRAIN, "canvas_id": "c9"})
    assert elsewhere.status_code == 400, elsewhere.text  # Studio has no such canvas holding the project
    with pytest.raises(StateConflictError, match="Canvas 'c2' does not govern project 'talk' \\(canvas 'c1' governs it now\\)"):
        scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN, canvas_id="c2")
    view = await _create(client, headers)
    cid = view["conversation_id"]
    assert (view["canvas_id"], view["governing_canvas_id"], view["read_only"]) == ("c1", "c1", False)
    started = await client.post(f"{LIVE}/{cid}/start", headers=operator, json={"goal": "g"})
    assert started.json()["run"]["canvas_id"] == "c1", started.text
    scheduler.cancel_run(project_id=PROJECT, run_id=started.json()["run"]["run_id"])

    govern("c2")
    assert (await listed("c1"), await listed("c2")) == ([cid], [unrecorded])
    view = (await client.get(f"{LIVE}/{cid}", headers=operator)).json()
    assert (view["canvas_id"], view["governing_canvas_id"], view["read_only"]) == ("c1", "c2", True)
    for path, body in (("messages", {"text": "还在吗"}), ("start", {"goal": "again"})):
        refused = await client.post(f"{LIVE}/{cid}/{path}", headers=operator, json=body)
        assert refused.status_code == 409, refused.text
        assert "can be read but not continued: Canvas 'c1' does not govern project 'talk'" in refused.json()["detail"]
    assert (await _feed(client, headers, cid))["conversation"]["read_only"] is True
    await _say(client, headers, unrecorded, "an unrecorded conversation follows the project")
    assert scheduler.create_or_update_run(project_id=PROJECT, goal="from the Brain")["canvas_id"] == "c2"

    govern("c1")
    await _say(client, headers, cid, "回来了")


def test_earlier_conversations_and_runs_are_recorded_once_on_the_canvas_governing_at_the_upgrade(tmp_path):
    """F61 ⑥: the first start fills rows from before canvases were recorded; nothing is filled a second time."""
    cfg = BrokerConfig(data_dir=tmp_path, allow_loopback_dev=True)
    storage = BrokerStorage(cfg.db_path)
    scheduler = BrokerScheduler(storage, cfg)
    scheduler.register_project(sample_project_cfg(PROJECT))
    scheduler.create_brain(BRAIN, BRAIN, [PROJECT])
    cid = scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]
    run_id = scheduler.create_or_update_run(project_id=PROJECT, goal="g")["run_id"]
    assert (scheduler.get_conversation(cid)["canvas_id"], scheduler.get_run(run_id)["canvas_id"]) == (None, None)
    storage.close()

    app = create_unified_app(cfg, auto_seed_project=False)  # places the project on the blank canvas and publishes
    try:
        scheduler = app.state.scheduler
        canvas_id = app.state.studio_store.get_state()["project_canvas"][PROJECT]
        assert (scheduler.get_conversation(cid)["canvas_id"], scheduler.get_run(run_id)["canvas_id"]) == (canvas_id, canvas_id)
        scheduler.set_topology_policy(PROJECT, {"revoked": True})
        later = scheduler.create_or_update_run(project_id=PROJECT, goal="while no canvas governs")["run_id"]
        assert scheduler.backfill_canvas_ids({PROJECT: "another"}) is None
        assert (scheduler.get_run(later)["canvas_id"], scheduler.get_run(run_id)["canvas_id"]) == (None, canvas_id)
    finally:
        app.state.storage.close()


def test_an_older_database_gains_the_conversation_columns(tmp_path):
    path = tmp_path / "broker.db"
    BrokerStorage(path).close()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX idx_runs_conversation")
        conn.execute("DROP INDEX idx_brain_messages_conversation")
        conn.execute("ALTER TABLE runs DROP COLUMN conversation_id")
        conn.execute("ALTER TABLE brain_messages DROP COLUMN conversation_id")
        conn.execute("ALTER TABLE brain_messages DROP COLUMN kind")
        conn.execute("ALTER TABLE runs DROP COLUMN allowed_agents_json")
        conn.execute("ALTER TABLE runs DROP COLUMN verification_json")
        conn.execute("ALTER TABLE runs DROP COLUMN canvas_id")
        conn.execute("DROP TABLE conversations")
    storage = BrokerStorage(path)
    try:
        def columns(table):
            return {row["name"] for row in storage.query_all(f"PRAGMA table_info({table})")}

        assert {"conversation_id", "allowed_agents_json", "verification_json", "canvas_id"} <= columns("runs")
        assert {"conversation_id", "kind"} <= columns("brain_messages")
        assert {
            "conversation_id", "brain_id", "autonomy", "session_id", "archived_at", "allowed_agents_json",
            "verification_json", "canvas_id",
        } <= columns("conversations")
    finally:
        storage.close()
