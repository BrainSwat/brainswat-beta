"""Agent names at every inbound control-plane boundary (T4).

The legacy aliases (worker_id, target_worker, next_target_worker, recommended_worker_id) were removed before
v0.3.0: every boundary takes only the current names, and the wire schemas refuse the old ones.
"""

import asyncio
import json

import httpx
import pytest
from helpers import make_report, sample_project_cfg, sample_task
from mcp.server.mcpserver.exceptions import ToolError

from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.schemas import validate_payload
from ma_core.serve import create_unified_app
from ma_worker.daemon import WorkerDaemon


AGENT = "local-mock-1"
OTHER_AGENT = "local-mock-2"
PROJECT = "alias-demo"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(params=["preferred"])
def naming(request):
    return request.param


def aliases(naming, legacy, preferred, value=AGENT):
    values = {}
    if naming != "preferred":
        values[legacy] = OTHER_AGENT if naming == "conflict" else value
    if naming != "legacy":
        values[preferred] = value
    return values


def assert_response(response, naming, legacy, preferred):
    if naming == "conflict":
        assert response.status_code in (400, 422), response.text
        assert legacy in response.json()["detail"]
        assert preferred in response.json()["detail"]
    else:
        assert response.status_code == 200, response.text


@pytest.fixture
async def api(tmp_path, monkeypatch):
    credential = "alias-test-credential"
    monkeypatch.setenv("MA_WORKER_TOKEN", credential)
    app = create_unified_app(
        BrokerConfig(data_dir=tmp_path, require_hmac=False),
        auto_seed_project=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost", headers={"Authorization": f"Bearer {credential}"},
    ) as client:
        yield client, app.state.scheduler
    app.state.storage.close()


@pytest.fixture
def run(api):
    _, sched = api
    sched.register_project(sample_project_cfg(PROJECT))
    return sched.create_or_update_run(project_id=PROJECT, goal="Check agent aliases")["run_id"]


def spec_for(run, naming):
    spec = sample_task(project_id=PROJECT, run_id=run, task_id="alias-task", title="Check aliases")
    spec.pop("target_agent")
    return {**spec, **aliases(naming, "target_worker", "target_agent")}


def stored_spec(sched, task_id="alias-task"):
    row = sched.storage.query_one("SELECT spec_json FROM tasks WHERE task_id = ?", (task_id,))
    return sched.storage.loads(row["spec_json"]) if row else None


@pytest.mark.parametrize("route", ["brain-dag", "live-dag", "live-dispatch", "live-smoke"])
async def test_task_submission(api, run, naming, route):
    client, sched = api
    spec = spec_for(run, naming)
    validate_payload("task-spec.schema.json", spec)
    if route == "brain-dag":
        path = f"/api/v1/brain/runs/{run}/dag"
        body = {"project_id": PROJECT, "tasks": [spec]}
    elif route == "live-dag":
        path = "/api/live/runs"
        body = {"project_id": PROJECT, "run_id": run, "title": "Alias run", "tasks": [spec]}
    elif route == "live-dispatch":
        path = f"/api/live/runs/{run}/tasks"
        body = {
            "task_id": spec["task_id"], "title": spec["title"],
            "verify_cmd": spec["verification"]["commands"][0]["cmd"],
            **aliases(naming, "target_worker", "target_agent"),
        }
    else:
        path = "/api/live/runs"
        body = {
            "project_id": PROJECT, "run_id": run, "title": "Alias run", "scaffold_smoke_dag": True,
            **aliases(naming, "target_worker", "target_agent"),
        }
    response = await client.post(path, json=body)
    assert_response(response, naming, "target_worker", "target_agent")
    task_id = f"smoke-{run[-6:].lower()}" if route == "live-smoke" else spec["task_id"]
    persisted = stored_spec(sched, task_id)
    if naming == "conflict":
        assert persisted is None
    else:
        assert persisted["target_agent"] == AGENT
        assert "target_worker" not in persisted
        detail = (await client.get(f"/api/live/tasks/{task_id}")).json()
        assert detail["task"]["target_agent"] == AGENT
        assert "target_worker" not in detail["task"]
        if route == "live-dispatch":
            assert response.json()["task"]["target_agent"] == AGENT
            assert "target_worker" not in response.json()["task"]
        if route == "brain-dag":
            replay = await client.post(path, json={**body, "tasks": [spec_for(run, "preferred")]})
            assert replay.status_code == 200, replay.text
            assert replay.json()["queued_task_ids"] == []


def prepare_task(sched, run, action):
    sched.submit_task_dag(project_id=PROJECT, run_id=run, tasks=[spec_for(run, "preferred")])
    if action == "retry":
        sched.cancel_task(project_id=PROJECT, task_id="alias-task", reason="Retry setup")
    elif action in ("reject", "continue"):
        (claim,) = sched.claim_tasks(node_id="alias-node", executor_ids=[AGENT])
        sched.submit_report(make_report(claim, idempotency_key="reassignment"))


@pytest.mark.parametrize("prefix", ["/api/v1/brain", "/api/live"])
@pytest.mark.parametrize("action", ["reject", "retry", "continue"])
async def test_task_reassignment(api, run, naming, prefix, action):
    client, sched = api
    prepare_task(sched, run, action)
    response = await client.post(f"{prefix}/tasks/alias-task/{action}", json={
        "project_id": PROJECT, "review_feedback": "Revise task", "message": "Continue task",
        **aliases(naming, "next_target_worker", "next_target_agent", value="retarget-agent"),
    })
    assert_response(response, naming, "next_target_worker", "next_target_agent")
    assert stored_spec(sched)["target_agent"] == (AGENT if naming == "conflict" else "retarget-agent")


@pytest.mark.parametrize("legacy,preferred", [
    ("worker_id", "agent_id"), ("recommended_worker_id", "recommended_agent_id"),
])
async def test_worker_registration(api, naming, legacy, preferred):
    client, sched = api
    registration = {
        "schema_version": "1.0", "node_id": "alias-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": AGENT, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "capabilities": [], "max_concurrency": 1, "current_load": 0,
        }],
        "discovered_tools": [{
            "name": "mock", "executor_type": "mock", "available": True, "recommended_agent_id": AGENT,
        }],
    }
    collection = "executors" if legacy == "worker_id" else "discovered_tools"
    entry = registration[collection][0]
    entry.pop(preferred)
    entry.update(aliases(naming, legacy, preferred))
    validate_payload("worker-profile.schema.json", registration)
    response = await client.post("/api/v1/worker/register", json=registration)
    assert_response(response, naming, legacy, preferred)
    workers = sched.list_workers()
    if naming == "conflict":
        assert not workers
    else:
        assert workers[0][collection][0][preferred] == AGENT
        assert legacy not in workers[0][collection][0]


async def test_worker_pairing(api, naming):
    client, sched = api
    pairing = sched.create_pairing_token()
    fields = aliases(naming, "recommended_worker_id", "recommended_agent_id", value="new-codex")
    response = await client.post("/api/v1/worker/pair", json={
        "pairing_token": pairing["pairing_token"],
        "node_id": "alias-node",
        "discovered_tools": [{"name": "codex", "executor_type": "codex", "available": True, **fields}],
    })
    assert_response(response, naming, "recommended_worker_id", "recommended_agent_id")
    if naming != "conflict":
        executors = response.json()["executors"]
        assert any(executor["agent_id"] == "new-codex" for executor in executors)


async def test_worker_report(api, run, naming):
    client, sched = api
    prepare_task(sched, run, "report")
    (claim,) = sched.claim_tasks(node_id="alias-node", executor_ids=[AGENT])
    assert claim["task_spec"]["target_agent"] == AGENT
    assert "target_worker" not in claim["task_spec"]
    report = make_report(claim, idempotency_key="alias-report")
    report.pop("agent_id")
    report.update(aliases(naming, "worker_id", "agent_id"))
    validate_payload("task-report.schema.json", report)
    response = await client.post("/api/v1/worker/tasks/alias-task/report", json=report)
    assert_response(response, naming, "worker_id", "agent_id")
    if naming != "conflict":
        stored = sched.get_task_report(project_id=PROJECT, task_id="alias-task")
        assert stored["agent_id"] == AGENT
        assert "worker_id" not in stored
        detail = (await client.get("/api/live/tasks/alias-task")).json()
        assert detail["attempts"][0]["agent_id"] == AGENT
        assert "worker_id" not in detail["attempts"][0]


@pytest.mark.parametrize("prefix", ["/api/v1/dashboard", "/api/live"])
@pytest.mark.parametrize("resource", ["executors", "diagnostics"])
async def test_node_agent_settings(api, naming, prefix, resource):
    client, sched = api
    response = await client.post(f"{prefix}/nodes/alias-node/{resource}", json={
        "executor_type": "mock", **aliases(naming, "worker_id", "agent_id"),
    })
    assert_response(response, naming, "worker_id", "agent_id")
    if naming != "conflict":
        config = sched.get_worker_runtime_config("alias-node")
        collection = "executors" if resource == "executors" else "pending_diagnostics"
        (entry,) = config[collection]
        assert entry["agent_id"] == AGENT
        assert "worker_id" not in entry


async def test_live_brain_activation(api, naming):
    client, sched = api
    sched.register_project(sample_project_cfg(PROJECT), seed_repo=False)
    response = await client.post("/api/live/brains/alias-brain/activate", json={
        "node_id": "alias-node", "project_ids": [PROJECT], **aliases(naming, "worker_id", "agent_id"),
    })
    assert_response(response, naming, "worker_id", "agent_id")
    diagnostics = sched.list_node_diagnostics("alias-node")
    if naming == "conflict":
        assert not diagnostics
    else:
        assert diagnostics[0]["agent_id"] == AGENT
        assert "worker_id" not in diagnostics[0]


async def test_studio_topology_import(api, naming):
    client, _ = api
    state = (await client.get("/api/state")).json()
    state["inventory"]["agents"] = [
        {"id": "canvas-card", "kind": "agent", "name": "Executor", **aliases(naming, "worker_id", "agent_id")}
    ]
    response = await client.put("/api/state", json=state)
    assert_response(response, naming, "worker_id", "agent_id")
    agents = (await client.get("/api/state")).json()["inventory"]["agents"]
    if naming == "conflict":
        assert not agents
    else:
        assert agents[0]["agent_id"] == AGENT
        assert "worker_id" not in agents[0]


def test_worker_claim_ingest(tmp_path, naming):
    claim = {"lease_id": "lease", "task_spec": spec_for("alias-run", naming)}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"tasks": [claim]}))
    worker = WorkerDaemon(WorkerConfig(local_root=tmp_path), transport=transport)
    (claimed,) = asyncio.run(worker.claim_available_tasks())
    assert claimed["task_spec"]["target_agent"] == AGENT
    assert worker._inflight == {AGENT: 1}


def test_worker_config_executor_alias(tmp_path, naming):
    path = tmp_path / "worker.json"
    path.write_text(json.dumps({"enabled_executors": [
        {"executor_type": "mock", **aliases(naming, "worker_id", "agent_id")},
    ]}), encoding="utf-8")
    config = WorkerConfig.from_file(path)
    assert config.enabled_executors == [{"executor_type": "mock", "agent_id": AGENT}]


@pytest.mark.parametrize("tool_name", ["submit_task_dag", "dispatch_single_task", "reject_and_requeue_task", "retry_task"])
async def test_mcp_agent_aliases(api, run, naming, tool_name):
    _, sched = api
    mcp = create_mcp_server(BrokerBrainClient(scheduler=sched))
    args = {"project_id": PROJECT}
    if tool_name in ("submit_task_dag", "dispatch_single_task"):
        args["run_id"] = run
        spec = spec_for(run, naming)
        args.update({"tasks": [spec]} if tool_name == "submit_task_dag" else {"task_spec": spec})
        legacy, preferred = "target_worker", "target_agent"
        expected = AGENT
    else:
        action = "retry" if tool_name == "retry_task" else "reject"
        prepare_task(sched, run, action)
        args["task_id"] = "alias-task"
        if action == "reject":
            args["review_feedback"] = "Revise task"
        legacy, preferred = "next_target_worker", "next_target_agent"
        expected = "retarget-agent"
        args.update(aliases(naming, legacy, preferred, value=expected))
    if naming == "conflict":
        with pytest.raises(ToolError, match=f"{preferred}.*{legacy}"):
            await mcp.call_tool(tool_name, args)
        persisted = stored_spec(sched)
        if legacy == "target_worker":
            assert persisted is None
        else:
            assert persisted["target_agent"] == AGENT
    else:
        result = await mcp.call_tool(tool_name, args)
        assert not result.is_error, result.content
        assert stored_spec(sched)["target_agent"] == expected


@pytest.mark.parametrize("schema,build", [
    ("task-spec.schema.json", lambda: {
        **{k: v for k, v in sample_task(project_id=PROJECT, run_id="r", task_id="t", title="Old name").items()
           if k != "target_agent"},
        "target_worker": AGENT,
    }),
    ("task-report.schema.json", lambda: {
        **{k: v for k, v in make_report({
            "lease_id": "l", "attempt_no": 1, "branch": "agent/t",
            "task_spec": sample_task(project_id=PROJECT, run_id="r", task_id="t", title="Old name"),
        }, idempotency_key="legacy-report").items() if k != "agent_id"},
        "worker_id": AGENT,
    }),
    ("worker-profile.schema.json", lambda: {
        "schema_version": "1.0", "node_id": "n", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "worker_id": AGENT, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "capabilities": [], "max_concurrency": 1, "current_load": 0,
        }],
    }),
])
def test_wire_schemas_refuse_the_removed_legacy_names(schema, build):
    from ma_core.schemas import SchemaValidationError
    with pytest.raises(SchemaValidationError):
        validate_payload(schema, build())
