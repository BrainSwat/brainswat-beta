"""B72: an explicit `verification.allow_empty` never falls back to the project's default verification commands.

Each test drives the real path a Brain or the operator uses (MCP tool -> Broker HTTP route -> stored TaskSpec -> claim
payload -> acceptance gate) against a project whose default commands are a Broker-local interpreter path, as in
batch 26 T2.
"""

from __future__ import annotations

import json

import httpx
import pytest

from helpers import NO_GAPS, make_report, sample_project_cfg, sample_task
from ma_brain import mcp_server
from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app


PROJECT = "b72"
AGENT = "local-mock-1"
# The batch 26 default: a required check named '1' pointing at the Broker host's venv.
DEFAULT = {"name": "1", "cmd": "/home/user/.venvs/multi-agent/bin/python -m pytest -q", "required": True, "timeout_sec": 600}
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def live(tmp_path, monkeypatch):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    scheduler = app.state.scheduler
    scheduler.register_project(sample_project_cfg(PROJECT))
    scheduler.set_default_verification_commands(PROJECT, [DEFAULT])
    scheduler.register_worker({
        "schema_version": "1.0",
        "node_id": "win-node",
        "host_os": "windows",
        "reported_at": utc_now_iso(),
        "worker_capabilities": ["verification.direct_exec"],
        "executors": [{
            "agent_id": AGENT,
            "executor_type": "mock",
            "adapter_mode": "mock",
            "permission_gaps": NO_GAPS,
            "health": "READY",
            "capabilities": [],
            "max_concurrency": 1,
            "current_load": 0,
        }],
    })
    run_id = scheduler.create_or_update_run(project_id=PROJECT, goal="B72")["run_id"]
    real_client = httpx.AsyncClient
    # The MCP server talks HTTP to the Broker; route it into this app instead of a socket.
    monkeypatch.setattr(
        mcp_server.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.ASGITransport(app=app), **kwargs),
    )
    mcp = create_mcp_server(BrokerBrainClient(broker_url="http://localhost"))
    try:
        async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            yield mcp, client, scheduler, run_id
    finally:
        app.state.storage.close()


async def call_tool(mcp, tool, **payload):
    result = await mcp.call_tool(tool, {"project_id": PROJECT, **payload})
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def stored_verification(scheduler, task_id):
    row = scheduler.storage.query_one("SELECT spec_json FROM tasks WHERE task_id = ?", (task_id,))
    return scheduler.storage.loads(row["spec_json"])["verification"]


def claim_one(scheduler, task_id):
    (claim,) = scheduler.claim_tasks(node_id="win-node", executor_ids=[AGENT])
    assert claim["task_spec"]["task_id"] == task_id
    return claim


def report_without_results(scheduler, claim, key):
    """What the Worker sends when it had nothing to run: zero verification results. Returns the gate's failures."""
    response = scheduler.submit_report(make_report(claim, idempotency_key=key, verification_results=[]))
    failures = response.get("gate_failures", [])
    assert (response["task_status"] == "IN_REVIEW") == (not failures), response
    return failures


def review_task(task_id, **verification):
    """A REVIEW task as the Brain writes it for `submit_task_dag` (the batch 26 T2 shape)."""
    return {
        "task_id": task_id, "target_agent": AGENT, "task_type": "REVIEW", "title": f"Review {task_id}",
        "objective": {"summary": "Read the diff and report findings", "acceptance_criteria": ["Findings reported"]},
        "verification": verification,
    }


@pytest.mark.parametrize("tool", ["submit_task_dag", "dispatch_single_task"])
async def test_mcp_allow_empty_reaches_the_claim_with_zero_commands_and_passes_the_gate(live, tool):
    mcp, _, scheduler, run_id = live
    spec = review_task("t2-review", commands=[], allow_empty=True)
    payload = {"tasks": [spec]} if tool == "submit_task_dag" else {"task_spec": spec}
    result = await call_tool(mcp, tool, run_id=run_id, **payload)
    assert result["task_ids"] == ["t2-review"]

    assert stored_verification(scheduler, "t2-review") == {
        "require_clean_git_diff": True, "commands": [], "allow_empty": True,
    }
    claim = claim_one(scheduler, "t2-review")
    assert claim["task_spec"]["verification"]["commands"] == []
    assert claim["task_spec"]["verification"]["allow_empty"] is True
    assert report_without_results(scheduler, claim, "t2-empty") == []
    assert scheduler.accept_and_merge_task(project_id=PROJECT, task_id="t2-review")["merged"] is True


@pytest.mark.parametrize("verification", [{"commands": []}, {}, {"commands": [], "allow_empty": False}])
async def test_mcp_without_allow_empty_still_fills_the_project_defaults(live, verification):
    """Also the batch 26 symptom: a spec that lost `allow_empty` on the way in gets the default check '1'."""
    mcp, _, scheduler, run_id = live
    await call_tool(mcp, "submit_task_dag", run_id=run_id, tasks=[review_task("defaulted", **verification)])

    assert stored_verification(scheduler, "defaulted")["commands"] == [DEFAULT]
    claim = claim_one(scheduler, "defaulted")
    assert claim["task_spec"]["verification"]["commands"] == [DEFAULT]
    assert "allow_empty" not in claim["task_spec"]["verification"]
    assert report_without_results(scheduler, claim, "defaulted-empty") == [
        "required check '1' has no result",
        "no verification results: nothing was machine-verified (add verification commands, "
        "or set verification.allow_empty to accept without checks)",
    ]


async def test_mcp_task_commands_win_over_defaults(live):
    mcp, _, scheduler, run_id = live
    await call_tool(mcp, "submit_task_dag", run_id=run_id, tasks=[review_task("own", commands=["echo ok"])])
    (command,) = claim_one(scheduler, "own")["task_spec"]["verification"]["commands"]
    assert (command["name"], command["cmd"]) == ("check-1", "echo ok")


@pytest.mark.parametrize("via", ["mcp", "studio"])
async def test_retry_spec_patch_with_allow_empty_drops_the_defaults(live, via):
    mcp, client, scheduler, run_id = live
    await call_tool(mcp, "submit_task_dag", run_id=run_id, tasks=[review_task("retried", commands=[])])
    assert stored_verification(scheduler, "retried")["commands"] == [DEFAULT]
    scheduler.cancel_task(project_id=PROJECT, task_id="retried")

    spec_patch = {"verification": {"commands": [], "allow_empty": True, "require_clean_git_diff": True}}
    if via == "mcp":
        result = await call_tool(mcp, "retry_task", task_id="retried", feedback="No checks needed", spec_patch=spec_patch)
    else:
        response = await client.post(
            "/api/live/tasks/retried/retry",
            json={"project_id": PROJECT, "feedback": "No checks needed", "spec_patch": spec_patch},
        )
        assert response.status_code == 200, response.text
        result = response.json()
    assert result["status"] == "QUEUED", result

    assert stored_verification(scheduler, "retried") == spec_patch["verification"]
    claim = claim_one(scheduler, "retried")
    assert claim["task_spec"]["verification"] == spec_patch["verification"]
    assert report_without_results(scheduler, claim, f"retried-{via}") == []


@pytest.mark.parametrize("body", [
    {"allow_empty_verification": True},
    {"verification": {"commands": [], "allow_empty": True}},
])
async def test_studio_dispatch_with_allow_empty_ignores_the_project_defaults(live, body):
    _, client, scheduler, run_id = live
    response = await client.post(
        f"/api/live/runs/{run_id}/tasks",
        json={"title": "Studio review", "target_agent": AGENT, "task_id": "studio", "task_type": "REVIEW", **body},
    )
    assert response.status_code == 200, response.text

    assert stored_verification(scheduler, "studio") == {
        "require_clean_git_diff": True, "commands": [], "allow_empty": True,
    }
    claim = claim_one(scheduler, "studio")
    assert claim["task_spec"]["verification"]["commands"] == []
    assert report_without_results(scheduler, claim, "studio-empty") == []


async def test_broker_route_keeps_allow_empty_from_a_full_task_spec(live):
    """The Broker side alone: a schema-complete spec posted to the Brain route is stored exactly as sent."""
    _, client, scheduler, run_id = live
    spec = sample_task(project_id=PROJECT, run_id=run_id, task_id="raw", title="Raw spec")
    spec["verification"] = {"commands": [], "allow_empty": True}
    response = await client.post(f"/api/v1/brain/runs/{run_id}/dag", json={"project_id": PROJECT, "tasks": [spec]})
    assert response.status_code == 200, response.text
    assert claim_one(scheduler, "raw")["task_spec"]["verification"] == {"commands": [], "allow_empty": True}
