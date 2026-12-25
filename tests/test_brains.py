"""Brain credentials, project scope and run ownership through the Broker and Studio APIs."""

from __future__ import annotations

import hashlib
import re
import time
from functools import partial
from unittest.mock import patch

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from helpers import make_report, sample_project_cfg, sample_task
from ma_brain import mcp_server
from ma_brain.handoff_policy import build_compact_snapshot, compact_events_response
from ma_broker.scheduler import ACTIONABLE_EVENT_TYPES
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig
from ma_core.schemas import validate_payload
from ma_core.serve import create_unified_app
from ma_git.integration_merger import MergeOutcome

RPC = "/api/v1/brain"
REMOTE = ("10.1.2.3", 50000)
PROJECT = "primary"
OTHER = "secondary"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(("tool", "arguments", "status"), [
    ("retry_task", {"project_id": PROJECT, "task_id": "task-owned"}, 403),
    ("cancel_task", {"project_id": PROJECT, "task_id": "task-owned"}, 409),
    ("submit_task_dag", {"project_id": PROJECT, "run_id": "run-owned", "tasks": []}, 403),
    ("dispatch_single_task", {"project_id": PROJECT, "run_id": "run-owned", "task_spec": {}}, 403),
])
@pytest.mark.anyio
async def test_mcp_tool_errors_include_broker_status_and_detail(tool, arguments, status):
    detail = "Brain 'planner-a' does not own run 'run-owned'"
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json={"detail": detail}))
    client_factory = partial(httpx.AsyncClient, transport=transport)
    mcp = mcp_server.create_mcp_server(mcp_server.BrokerBrainClient())
    with patch.object(mcp_server.httpx, "AsyncClient", side_effect=client_factory):
        with pytest.raises(ToolError, match=re.escape(f"Broker {status}: {detail}")):
            await mcp.call_tool(tool, arguments)


async def create_brain(client, operator, brain_id, project_ids):
    response = await client.post(
        "/api/live/brains", headers=operator,
        json={"brain_id": brain_id, "name": brain_id, "project_ids": project_ids},
    )
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert set(response.json()) == {"brain_id", "token"}
    return response.json()["token"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, request, anyio_backend):
    mode = getattr(request, "param", "lan")
    cfg = BrokerConfig(data_dir=tmp_path, network_mode=mode, allow_loopback_dev=True)
    app = create_unified_app(cfg, auto_seed_project=False)
    scheduler = app.state.scheduler
    scheduler.register_project(sample_project_cfg(PROJECT))
    scheduler.register_project(sample_project_cfg(OTHER))
    studio_address = REMOTE if mode == "lan" else ("127.0.0.1", 50000)
    operator = bearer(app.state.operator_token)
    try:
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=studio_address), base_url="http://broker") as studio,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=REMOTE), base_url="http://broker") as remote,
        ):
            yield app, studio, remote, operator
    finally:
        app.state.storage.close()


@pytest.mark.parametrize("broker", ["local", "lan"], indirect=True)
@pytest.mark.anyio
async def test_scoped_credentials_from_any_address_and_revocation(broker):
    app, studio, remote, operator = broker
    token = await create_brain(studio, operator, "planner-a", [PROJECT])
    auth = bearer(token)
    store = app.state.storage
    row = store.query_one("SELECT * FROM brains WHERE brain_id = ?", ("planner-a",))
    digest = hashlib.sha256(token.encode()).hexdigest()
    assert row["token_hash"] == digest
    assert all(token not in str(value) for value in row.values())
    listed = await studio.get("/api/live/brains", headers=operator)
    assert listed.json()["brains"][0]["online"] is False
    assert "token_hash" not in listed.text and digest not in listed.text and token not in listed.text
    assert (await studio.post(
        "/api/live/brains", headers=operator,
        json={"brain_id": "planner-a", "name": "Duplicate", "project_ids": [OTHER]},
    )).status_code == 409
    for invalid in ("operator", "a", "-agent", "AGENT", "a" * 33):
        response = await studio.post(
            "/api/live/brains", headers=operator,
            json={"brain_id": invalid, "name": "Invalid", "project_ids": [PROJECT]},
        )
        assert response.status_code == 400

    response = await remote.get(f"{RPC}/projects", headers=auth)
    assert response.status_code == 200
    assert [project["project_id"] for project in response.json()["projects"]] == [PROJECT]
    response = await studio.get(f"{RPC}/projects", headers=auth)
    assert [project["project_id"] for project in response.json()["projects"]] == [PROJECT]
    assert (await studio.get("/api/live/brains", headers=operator)).json()["brains"][0]["online"] is True

    with store.transaction() as conn:
        conn.execute("UPDATE brains SET last_seen_at = ? WHERE brain_id = ?", (time.time() - 601, "planner-a"))
    assert (await studio.get("/api/live/brains", headers=operator)).json()["brains"][0]["online"] is False

    assert (await remote.get(f"{RPC}/projects/{OTHER}/snapshot", headers=auth)).status_code == 403
    assert (await remote.post(f"{RPC}/events/await", headers=auth, json={"project_id": OTHER})).status_code == 403
    assert (await remote.post(f"{RPC}/projects", headers=auth, json=sample_project_cfg(OTHER))).status_code == 403
    assert (await remote.post(f"{RPC}/topology-policy/{OTHER}", headers=auth, json={})).status_code == 403
    assert (await remote.post(
        f"{RPC}/runs", headers=auth, json={"project_id": OTHER, "goal": "out of scope"},
    )).status_code == 403
    assert (await studio.get("/api/live/brains", headers=operator)).json()["brains"][0]["online"] is True

    for _ in range(2):
        assert (await studio.post("/api/live/brains/planner-a/revoke", headers=operator)).status_code == 200
    assert (await remote.get(f"{RPC}/projects", headers=auth)).status_code == 401
    # Local loopback can act as the operator, so revocation must stop a known token before that fallback.
    assert (await studio.get(f"{RPC}/projects", headers=auth)).status_code == 401
    response = await studio.get(f"{RPC}/projects", headers=operator)
    assert response.status_code == 200
    assert {project["project_id"] for project in response.json()["projects"]} == {PROJECT, OTHER}
    assert app.state.scheduler.resolve_brain_token(token) is None
    assert (await studio.get("/api/live/brains", headers=operator)).json()["brains"][0]["online"] is False

    events = app.state.scheduler.list_events_since(project_id="_global")
    assert [event["event_type"] for event in events] == ["brain.created", "brain.revoked"]
    assert token not in str(events) and digest not in str(events)


@pytest.mark.anyio
async def test_ownership_scope_handoff_and_audit(broker):
    app, client, _, operator = broker
    first = bearer(await create_brain(client, operator, "planner-a", [PROJECT]))
    second = bearer(await create_brain(client, operator, "planner-b", [PROJECT]))
    outsider = bearer(await create_brain(client, operator, "planner-c", [OTHER]))
    sched = app.state.scheduler
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {
        "planner-a": ["local-mock-1"], "planner-b": ["local-mock-1"],
    }})

    request = {"project_id": PROJECT, "goal": "owned work", "run_id": "run-owned"}
    path = f"{RPC}/runs/run-owned"
    response = await client.post(f"{RPC}/runs", json=request, headers=first)
    assert response.status_code == 200, response.text
    assert response.json()["owner_brain_id"] == "planner-a"
    task_id = "task-owned"
    task_path = f"{RPC}/tasks/{task_id}"
    spec = sample_task(project_id=PROJECT, run_id="run-owned", task_id=task_id, title="Owned")
    response = await client.post(f"{path}/dag", headers=first, json={"project_id": PROJECT, "tasks": [spec]})
    assert response.status_code == 200, response.text
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"], max_items=1)
    sched.submit_report(make_report(claim, idempotency_key="report-owned"))

    for endpoint, body in [
        (f"{RPC}/runs", request),
        (f"{path}/dag", {"tasks": [spec]}),
        (f"{path}/circuit-trip", {"reason": "test"}),
        (f"{path}/resume", {}),
        (f"{task_path}/accept", {}),
        (f"{task_path}/reject", {"review_feedback": "try again"}),
        (f"{task_path}/cancel", {}),
        (f"{task_path}/retry", {}),
        (f"{task_path}/continue", {"message": "continue the task"}),
    ]:
        response = await client.post(endpoint, headers=second, json={"project_id": PROJECT, **body})
        assert response.status_code == 403, (endpoint, response.text)

    snapshot = f"{RPC}/projects/{PROJECT}/snapshot?run_id=run-owned"
    assert (await client.get(snapshot, headers=second)).json()["active_run"]["owner_brain_id"] == "planner-a"
    assert (await client.get(f"{task_path}/report", headers=second, params={"project_id": PROJECT})).status_code == 200
    response = await client.post(
        f"{RPC}/events/await", headers=second,
        json={"project_id": PROJECT, "event_types": ["*"], "timeout_sec": 0},
    )
    assert response.status_code == 200
    actors = {event["event_type"]: event["actor"]["id"] for event in response.json()["events"]}
    assert actors["run.started"] == actors["task.created"] == "planner-a"

    # A permitted project in the request cannot be used to reach an out-of-scope run or task.
    assert (await client.get(
        f"{RPC}/projects/{OTHER}/snapshot?run_id=run-owned", headers=outsider,
    )).status_code == 403
    assert (await client.get(f"{task_path}/report", headers=outsider, params={"project_id": OTHER})).status_code == 403
    assert (await client.post(
        f"{path}/circuit-trip", headers=outsider, json={"project_id": OTHER, "reason": "cross-project"},
    )).status_code == 403
    assert (await client.post(
        f"{RPC}/runs", headers=outsider, json={**request, "project_id": OTHER},
    )).status_code == 403

    response = await client.post(f"{RPC}/runs", headers=operator, json={**request, "title": "Operator update"})
    assert response.status_code == 200 and response.json()["owner_brain_id"] == "planner-a"
    response = await client.post(f"{path}/circuit-trip", headers=first, json={"project_id": PROJECT, "reason": "manual"})
    assert response.status_code == 200
    owner_path = "/api/live/runs/run-owned/owner"
    assert (await client.get("/api/live/brains", headers=first)).status_code == 401
    assert (await client.post(owner_path, headers=first, json={"brain_id": "planner-b"})).status_code == 401
    assert (await client.post(owner_path, headers=operator, json={"brain_id": "planner-c"})).status_code == 400
    response = await client.post(owner_path, headers=operator, json={"brain_id": "planner-b"})
    assert response.status_code == 200 and response.json()["owner_brain_id"] == "planner-b"
    assert (await client.post(f"{path}/resume", headers=first, json={"project_id": PROJECT})).status_code == 403
    assert (await client.post(f"{path}/resume", headers=second, json={"project_id": PROJECT})).status_code == 200
    assert (await client.post(
        f"{task_path}/continue", headers=second, json={"project_id": PROJECT, "message": "Follow up"},
    )).status_code == 200
    response = await client.post(owner_path, headers=operator, json={"brain_id": None})
    assert response.status_code == 200 and response.json()["owner_brain_id"] is None
    assert (await client.post(f"{task_path}/cancel", headers=second, json={"project_id": PROJECT})).status_code == 403
    assert (await client.post(f"{task_path}/cancel", headers=operator, json={"project_id": PROJECT})).status_code == 200

    events = sched.list_events_since(project_id=PROJECT)
    assert [(event["actor"]["id"], event["payload"]["owner_brain_id"])
            for event in events if event["event_type"] == "run.owner_changed"] == [
        ("operator", "planner-b"), ("operator", None),
    ]
    actors = {event["event_type"]: event["actor"]["id"] for event in events}
    assert actors["run.started"] == actors["task.cancelled"] == "operator"
    assert actors["run.paused_circuit_open"] == "planner-a"
    assert actors["run.resumed"] == actors["task.created"] == "planner-b"
    assert not ACTIONABLE_EVENT_TYPES.intersection({"brain.created", "brain.revoked", "run.owner_changed"})


@pytest.mark.parametrize(("agent_id", "brain_identity"), [("canvas-planner", {"brain_id": "planner-a"}), ("planner-a", {})])
@pytest.mark.anyio
async def test_studio_creates_run_for_activated_brain_identity(broker, agent_id, brain_identity):
    app, client, _, operator = broker
    store = app.state.studio_store
    store.mutate(lambda state: state["inventory"]["agents"].append(
        {"id": agent_id, "kind": "agent", "role": "brain", **brain_identity},
    ))
    request = {"project_id": PROJECT, "title": "Plan work", "goal": "Break the work into tasks",
               "brain_agent_id": agent_id, "run_id": "run-studio"}
    path = "/api/live/runs"
    response = await client.post(path, headers=operator, json=request)
    assert response.status_code == 400 and "'planner-a' is not active" in response.json()["detail"]
    await create_brain(client, operator, "planner-a", [PROJECT])
    response = await client.post(path, headers=operator, json={**request, "project_id": OTHER})
    assert response.status_code == 400 and "does not allow access" in response.json()["detail"]
    assert app.state.scheduler.get_run("run-studio") is None

    response = await client.post(path, headers=operator, json=request)
    assert response.status_code == 200, response.text
    created = response.json()
    assert created["brain_agent_id"] == agent_id
    assert created["run"]["owner_brain_id"] == "planner-a"
    assert created["dag"] is None
    snapshot = (await client.get("/api/live/snapshot", headers=operator, params={"project_id": PROJECT})).json()
    (run,) = snapshot["snapshot"]["runs"]
    assert (run["owner_brain_id"], run["last_seen_at"], run["tasks"]) == ("planner-a", None, [])
    (event,) = [event for event in snapshot["snapshot"]["recent_events"]
                if event["event_type"] == "run.planning_requested"]
    assert event["payload"] == {
        "run_id": "run-studio", "title": request["title"], "goal": request["goal"],
        "owner_brain_id": "planner-a", "requested_by": "operator",
    }

    await client.post("/api/live/brains/planner-a/revoke", headers=operator)
    response = await client.post(path, headers=operator, json={**request, "run_id": "run-revoked"})
    assert response.status_code == 400 and "'planner-a' was revoked" in response.json()["detail"]
    assert app.state.scheduler.get_run("run-revoked") is None


@pytest.mark.anyio
async def test_studio_run_handoff_wakes_owner_and_allows_dispatch(broker):
    app, client, _, operator = broker
    owner = bearer(await create_brain(client, operator, "planner-a", [PROJECT]))
    peer = bearer(await create_brain(client, operator, "planner-b", [PROJECT]))
    app.state.scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {"planner-a": ["local-mock-1"]}})
    run_id, title, goal = "run-handoff", "Hand off work", "Plan the work after handoff"
    response = await client.post(f"{RPC}/runs", headers=operator, json={
        "project_id": PROJECT, "run_id": run_id, "title": title, "goal": goal,
    })
    assert response.status_code == 200, response.text

    owner_path = f"/api/live/runs/{run_id}/owner"
    response = await client.post(owner_path, headers=operator, json={"brain_id": "planner-a"})
    assert response.status_code == 200 and response.json()["owner_brain_id"] == "planner-a"
    wait_path = f"{RPC}/events/await"
    wait_body = {"project_id": PROJECT, "timeout_sec": 0}
    waited = await client.post(wait_path, headers=owner, json=wait_body)
    assert waited.status_code == 200, waited.text
    (event,) = compact_events_response(waited.json())["events"]
    assert (event["type"], event["run_id"], event["goal"]) == ("run.planning_requested", run_id, goal)
    peer_waited = await client.post(wait_path, headers=peer, json=wait_body)
    assert peer_waited.json()["events"] == [] and peer_waited.json()["last_event_seq"] == event["seq"]

    snapshot_path = f"{RPC}/projects/{PROJECT}/snapshot"
    snapshot = (await client.get(snapshot_path, headers=owner)).json()
    assert build_compact_snapshot(snapshot)["pending_planning_runs"] == [{"run_id": run_id, "title": title}]
    peer_snapshot = (await client.get(snapshot_path, headers=peer)).json()
    assert build_compact_snapshot(peer_snapshot)["pending_planning_runs"] == []
    live_status = (await client.get("/api/live/status", headers=operator)).json()
    active_run = next(project["active_run"] for project in live_status["projects"] if project["project_id"] == PROJECT)
    assert active_run["owner_brain_id"] == "planner-a"
    assert active_run["last_seen_at"] == app.state.storage.query_one(
        "SELECT last_seen_at FROM brains WHERE brain_id = ?", ("planner-a",),
    )["last_seen_at"]
    assert isinstance(active_run["last_seen_at"], float)

    task = sample_task(project_id=PROJECT, run_id=run_id, task_id="handoff-task", title="First task")
    response = await client.post(
        f"{RPC}/runs/{run_id}/dag", headers=owner, json={"project_id": PROJECT, "tasks": [task]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["task_ids"] == ["handoff-task"]
    snapshot = (await client.get(snapshot_path, headers=owner)).json()
    assert build_compact_snapshot(snapshot)["pending_planning_runs"] == []

    response = await client.post(owner_path, headers=operator, json={"brain_id": None})
    assert response.status_code == 200 and response.json()["owner_brain_id"] is None
    waited = await client.post(wait_path, headers=owner, json={**wait_body, "after_event_seq": event["seq"]})
    assert waited.json()["events"] == []


@pytest.mark.anyio
async def test_owner_accepts_a_task_and_dispatches_its_session_follow_up(broker):
    app, client, _, operator = broker
    auth = bearer(await create_brain(client, operator, "planner-a", [PROJECT]))
    app.state.scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {"planner-a": ["local-mock-1"]}})
    run_id, task_id = "run-review", "task-review"
    response = await client.post(
        f"{RPC}/runs", headers=auth, json={"project_id": PROJECT, "goal": "review", "run_id": run_id},
    )
    assert response.status_code == 200, response.text
    spec = sample_task(
        project_id=PROJECT, run_id=run_id, task_id=task_id, title="Review", sandbox_mode="read-only",
    )
    response = await client.post(
        f"{RPC}/runs/{run_id}/dag", headers=auth, json={"project_id": PROJECT, "tasks": [spec]},
    )
    assert response.status_code == 200, response.text
    sched = app.state.scheduler
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"], max_items=1)
    sched.submit_report(make_report(claim, idempotency_key="report-review"))

    task_path = f"{RPC}/tasks/{task_id}"
    response = await client.post(f"{task_path}/accept", headers=auth, json={"project_id": PROJECT})
    assert response.status_code == 200, response.text
    denied = await client.post(f"{task_path}/continue", headers=auth, json={
        "project_id": PROJECT, "message": "Follow up", "next_target_agent": "ungranted-worker",
    })
    assert denied.status_code == 403
    response = await client.post(
        f"{task_path}/continue", headers=auth, json={"project_id": PROJECT, "message": "Follow up"},
    )
    assert response.status_code == 200, response.text
    follow_up = response.json()
    assert follow_up["mode"] == "derived_new_task"
    events = sched.list_events_since(project_id=PROJECT)
    assert [(event["task_id"], event["actor"]["id"]) for event in events
            if event["event_type"] in {"task.accepted", "task.created"}] == [
        (task_id, "planner-a"), (task_id, "planner-a"), (follow_up["task_id"], "planner-a"),
    ]


@pytest.mark.anyio
async def test_existing_runs_migrate_as_operator_owned(broker):
    app, _, _, _ = broker
    sched = app.state.scheduler
    storage = app.state.storage
    run_id = sched.create_or_update_run(project_id=PROJECT, goal="Legacy run")["run_id"]
    with storage.transaction() as conn:
        conn.execute("ALTER TABLE runs DROP COLUMN owner_brain_id")
        conn.execute("DROP TABLE brains")
    for _ in range(2):
        migrated = BrokerStorage(storage.db_path)
        try:
            assert migrated.query_one("SELECT owner_brain_id FROM runs WHERE run_id = ?", (run_id,)) == {
                "owner_brain_id": None,
            }
            assert migrated.query_all("SELECT * FROM brains") == []
        finally:
            migrated.close()


def test_mcp_cli_uses_scoped_secret_refs_before_operator_default(tmp_path, monkeypatch):
    monkeypatch.setenv("MA_DASHBOARD_TOKEN", "operator-secret")
    monkeypatch.setenv("MA_TEST_BRAIN_TOKEN", "brain-env-secret")
    token_file = tmp_path / "brain-token"
    token_file.write_text("brain-file-secret\n", encoding="utf-8")
    for args, token in [
        ([], "operator-secret"),
        (["--brain-token-ref", "env:MA_TEST_BRAIN_TOKEN"], "brain-env-secret"),
        (["--brain-token-ref", f"file:{token_file}"], "brain-file-secret"),
    ]:
        with patch.object(mcp_server, "create_mcp_server") as create_server:
            assert mcp_server.main(args) == 0
            (client,) = create_server.call_args.args
            assert client.headers == bearer(token)
            create_server.return_value.run.assert_called_once_with(transport="stdio")


@pytest.mark.anyio
async def test_a_brain_cannot_write_projects_or_policy(broker):
    """The topology policy grants dispatch permission, so a Brain must not be able to rewrite it."""
    app, studio, remote, operator = broker
    auth = bearer(await create_brain(studio, operator, "planner-p", [PROJECT]))
    policy = await remote.post(f"{RPC}/topology-policy/{PROJECT}", headers=auth, json={"project_id": PROJECT})
    assert policy.status_code == 403
    project = await remote.post(f"{RPC}/projects", headers=auth, json=sample_project_cfg(PROJECT))
    assert project.status_code == 403
    assert app.state.scheduler.get_topology_policy(PROJECT) is None


@pytest.mark.anyio
async def test_canvas_grants_only_connected_brains_and_revokes_on_edge_removal(broker):
    app, client, _, operator = broker
    planner = bearer(await create_brain(client, operator, "planner-a", [PROJECT]))
    unlisted = bearer(await create_brain(client, operator, "planner-b", [PROJECT]))
    run_id = "run-dispatch"
    request = {"project_id": PROJECT, "run_id": run_id, "goal": "Dispatch"}
    assert (await client.post(f"{RPC}/runs", headers=planner, json=request)).status_code == 200
    assert (await client.post(f"{RPC}/runs", headers=unlisted, json={
        **request, "run_id": "run-unlisted",
    })).status_code == 200

    async def dispatch(auth, task_id, target="local-mock-1", run=run_id):
        spec = sample_task(project_id=PROJECT, run_id=run, task_id=task_id, title=task_id, target_agent=target)
        return await client.post(f"{RPC}/runs/{run}/dag", headers=auth, json={"project_id": PROJECT, "tasks": [spec]})

    assert app.state.scheduler.get_topology_policy(PROJECT) is None
    assert (await dispatch(planner, "no-policy")).status_code == 403
    assert (await dispatch(operator, "operator-no-policy")).status_code == 200

    state = (await client.get("/api/state", headers=operator)).json()
    agents = [
        {"id": "brain-node", "kind": "agent", "name": "Planner", "role": "brain", "brain_id": "planner-a"},
        {"id": "local-mock-1", "kind": "agent", "name": "Worker"},
        {"id": "local-mock-2", "kind": "agent", "name": "Other worker"},
    ]
    for agent in agents:
        agent.update(provider={"type": "mock"}, connector={"type": "local"})
    project = {"id": "dir-primary", "kind": "project", "name": "Repo", "project_id": PROJECT, "path": "repo"}
    state["inventory"] = {"agents": agents, "projects": [project], "envs": []}
    canvas = state["canvases"][0]
    state["canvases"] = [canvas]
    canvas["cards"] = [{"entity_id": item["id"], "kind": item["kind"]} for item in [*agents, project]]
    canvas["edges"] = [
        {"source": "local-mock-1", "target": project["id"], "permission": "worktree-rw"},
        {"source": "local-mock-2", "target": project["id"], "permission": "worktree-rw"},
        {"source": "brain-node", "target": "local-mock-1", "permission": "delegate", "direction": "directed"},
    ]
    response = await client.put("/api/state", headers=operator, json=state)
    assert response.status_code == 200, response.text
    assert app.state.scheduler.get_topology_policy(PROJECT)["brain_dispatch"] == {"planner-a": ["local-mock-1"]}
    assert (await dispatch(planner, "with-grant")).status_code == 200
    assert (await dispatch(planner, "missing-edge", target="local-mock-2")).status_code == 403
    assert (await dispatch(unlisted, "unlisted-brain", run="run-unlisted")).status_code == 403
    assert (await dispatch(operator, "operator-no-edge", target="local-mock-2")).status_code == 200

    snapshot_url = f"{RPC}/projects/{PROJECT}/snapshot"
    snapshot = (await client.get(snapshot_url, headers=planner)).json()
    assert build_compact_snapshot(snapshot)["dispatch_targets"] == ["local-mock-1"]
    assert (await client.get(snapshot_url, headers=unlisted)).json()["dispatch_targets"] == []
    assert "dispatch_targets" not in (await client.get(snapshot_url, headers=operator)).json()

    canvas["edges"].pop()
    assert (await client.put("/api/state", headers=operator, json=state)).status_code == 200
    assert app.state.scheduler.get_topology_policy(PROJECT)["brain_dispatch"] == {"planner-a": []}
    assert (await dispatch(planner, "revoked-edge")).status_code == 403


@pytest.mark.parametrize("action, extra", [
    ("reject", {"review_feedback": "Try again"}),
    ("continue", {"message": "Follow up"}),
    ("retry", {}),
])
@pytest.mark.anyio
async def test_redispatch_checks_current_brain_grants(broker, action, extra):
    app, client, _, operator = broker
    auth = bearer(await create_brain(client, operator, "planner-a", [PROJECT]))
    sched = app.state.scheduler
    run_id = sched.create_or_update_run(project_id=PROJECT, goal="Review", brain_id="planner-a")["run_id"]
    task_id = f"task-{action}"
    spec = sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title=task_id)
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[spec])
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"], max_items=1)
    sched.submit_report(make_report(claim, idempotency_key=task_id))
    path = f"{RPC}/tasks/{task_id}"
    if action == "retry":
        assert (await client.post(f"{path}/cancel", headers=operator, json={"project_id": PROJECT})).status_code == 200
    payload = {"project_id": PROJECT, **extra}
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {"planner-a": ["allowed-worker"]}})
    before = app.state.storage.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
    for target in ({}, {"next_target_agent": "ungranted-worker"}):
        denied = await client.post(f"{path}/{action}", headers=auth, json={**payload, **target})
        assert denied.status_code == 403, denied.text
        assert app.state.storage.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,)) == before
    allowed = await client.post(f"{path}/{action}", headers=auth, json={
        **payload, "next_target_agent": "allowed-worker",
    })
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["target_agent"] == "allowed-worker"


@pytest.mark.parametrize("broker", ["local", "lan"], indirect=True)
@pytest.mark.anyio
async def test_brain_companion_flags_are_operator_only_and_audited(broker):
    app, client, _, operator = broker
    auth = bearer(await create_brain(client, operator, "planner-a", [PROJECT]))
    await create_brain(client, operator, "planner-b", [PROJECT])
    path = "/api/live/brains/planner-a"
    flags = {"allow_self_edit": True, "allow_self_approve": True, "allow_effort_choice": True}
    assert (await client.patch(path, headers=auth, json=flags)).status_code == 401
    assert (await client.put("/api/state", headers=auth, json={})).status_code == 401
    assert (await client.patch(f"{RPC}/brains/planner-a", headers=auth, json=flags)).status_code == 404
    snapshot_url = f"{RPC}/projects/{PROJECT}/snapshot"
    snapshot = (await client.get(snapshot_url, headers=auth)).json()
    assert snapshot["allow_self_edit"] is False and snapshot["allow_self_approve"] is False

    assert (await client.patch("/api/live/brains/missing", headers=operator, json=flags)).status_code == 404
    assert (await client.patch(path, headers=operator, json={"allow_self_edit": "true"})).status_code == 422
    assert (await client.patch(path, headers=operator, json=flags)).json() == {
        "brain_id": "planner-a", "self_approve_after_review": False, **flags,
    }
    new_flags = {**flags, "allow_self_edit": False}
    assert (await client.patch(path, headers=operator, json={"allow_self_edit": False})).json() == {
        "brain_id": "planner-a", "self_approve_after_review": False, **new_flags,
    }
    listed = (await client.get("/api/live/brains", headers=operator)).json()["brains"]
    assert {key: listed[0][key] for key in flags} == new_flags
    assert all(listed[1][key] is False for key in flags)
    compact = build_compact_snapshot((await client.get(snapshot_url, headers=auth)).json())
    assert (compact["allow_self_edit"], compact["allow_self_approve"], bool(compact["effort_choice"])) == (False, True, True)
    assert compact["dispatch_targets"] == []

    events = [
        event for event in app.state.scheduler.list_events_since(project_id="_global")
        if event["event_type"] == "brain.config_updated"
    ]
    assert [event["payload"] for event in events] == [
        {"brain_id": "planner-a", "self_approve_after_review": False, **flags},
        {"brain_id": "planner-a", "self_approve_after_review": False, **new_flags},
    ]
    for event in events:
        assert event["actor"] == {"kind": "human", "id": "operator"}
        validate_payload("event-and-webhook.schema.json", {key: value for key, value in event.items() if key != "seq"})


@pytest.mark.parametrize("auto_merge", [False, True])
@pytest.mark.anyio
async def test_activated_brain_can_dispatch_and_approve_its_agent_when_enabled(broker, auto_merge):
    app, client, _, operator = broker
    sched = app.state.scheduler
    brain_id, agent_id, node_id = "planner-a", "local-mock-1", "node-1"
    brain_path = f"/api/live/brains/{brain_id}"
    activation = await client.post(f"{brain_path}/activate", headers=operator, json={
        "project_ids": [PROJECT], "node_id": node_id, "agent_id": agent_id,
    })
    assert activation.status_code == 200, activation.text
    (job,) = sched.get_worker_runtime_config(node_id)["pending_diagnostics"]
    auth = bearer(job["payload"]["brain_token"])
    sched.record_diagnostic_result(diag_id=job["diag_id"], result={"status": "PASSED"})
    sched.set_topology_policy(PROJECT, {
        "agent_access": {agent_id: {"directory_permission": "worktree-rw"}},
        "brain_dispatch": {brain_id: []},
    })
    run = await client.post(f"{RPC}/runs", headers=auth, json={
        "project_id": PROJECT, "goal": "Self work", "auto_merge_low_risk": auto_merge,
    })
    assert run.status_code == 200, run.text
    run_id = run.json()["run_id"]
    task_id = "self-task"
    spec = sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title="Self task", target_agent=agent_id)
    dag_path = f"{RPC}/runs/{run_id}/dag"
    dag = {"project_id": PROJECT, "tasks": [spec]}
    denied = await client.post(dag_path, headers=auth, json=dag)
    assert denied.status_code == 403 and '"Allow self-edit"' in denied.json()["detail"]

    flags = await client.patch(brain_path, headers=operator, json={
        "allow_self_edit": True, "allow_self_approve": auto_merge,
    })
    assert flags.status_code == 200, flags.text
    snapshot = await client.get(f"{RPC}/projects/{PROJECT}/snapshot", headers=auth)
    assert snapshot.json()["dispatch_targets"] == [agent_id]
    dispatched = await client.post(dag_path, headers=auth, json=dag)
    assert dispatched.status_code == 200, dispatched.text
    (claim,) = sched.claim_tasks(node_id=node_id, executor_ids=[agent_id], max_items=1)
    assert claim["task_spec"]["sandbox_mode"] == "workspace-write"

    with patch(
        "ma_broker.scheduling.review.accept_and_merge_branch",
        return_value=MergeOutcome(merged=True, integration_commit="merged-head"),
    ) as merge:
        report = sched.submit_report(make_report(claim, idempotency_key=task_id))
        if auto_merge:
            assert report["task_status"] == "ACCEPTED" and report["auto_merged"]
        else:
            accept_path = f"{RPC}/tasks/{task_id}/accept"
            payload = {"project_id": PROJECT}
            denied = await client.post(accept_path, headers=auth, json=payload)
            assert denied.status_code == 403 and "operator or another Brain" in denied.json()["detail"]
            changed = await client.patch(brain_path, headers=operator, json={"allow_self_approve": True})
            assert changed.status_code == 200, changed.text
            accepted = await client.post(accept_path, headers=auth, json=payload)
            assert accepted.status_code == 200 and accepted.json()["merged"], accepted.text
        merge.assert_called_once()
        assert merge.call_args.kwargs["integration_branch"] == "agent/integration"


@pytest.mark.parametrize("broker", ["local"], indirect=True)
@pytest.mark.anyio
async def test_activation_probe_does_not_make_the_brain_online(broker, monkeypatch):
    """U30: the Worker's activation handshake proves access without counting as the Brain being present."""
    app, studio, remote, operator = broker
    token = await create_brain(studio, operator, "planner-a", [PROJECT])
    probe = {**bearer(token), "X-MA-Brain-Probe": "1"}
    response = await remote.get(f"{RPC}/projects", headers=probe)
    assert response.status_code == 200
    assert (await studio.get("/api/live/brains", headers=operator)).json()["brains"][0]["online"] is False

    monkeypatch.setenv("MA_BRAIN_PROBE", "1")
    from ma_brain.mcp_server import PROBE_HEADER, BrokerBrainClient
    assert BrokerBrainClient(token="t").headers[PROBE_HEADER] == "1"
    monkeypatch.delenv("MA_BRAIN_PROBE")
    assert PROBE_HEADER not in BrokerBrainClient(token="t").headers

    assert (await studio.post("/api/live/brains/planner-a/revoke", headers=operator)).status_code == 200
    assert (await remote.get(f"{RPC}/projects", headers=probe)).status_code == 401
