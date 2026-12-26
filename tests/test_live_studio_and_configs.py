"""Tests for production configs, ma-worker-callback MCP, Broker /runs, and Studio Live mode."""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.request import ProxyHandler, Request, build_opener

import httpx
import pytest
import uvicorn

from helpers import sample_project_cfg, sample_task
from ma_broker.cli import register_projects_from_paths
from ma_broker.server import create_broker_app
from ma_core.config import PROJECT_TEMPLATE_FILE, BrokerConfig, WorkerConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
from ma_core.schemas import validate_payload
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_env, studio as studio_routes
from ma_worker import env_mcp
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.base import ExecutionHandle, ExecutionInvocation
from ma_worker.callback_mcp import create_callback_mcp_server, write_executor_summary
from ma_worker.daemon import WorkerDaemon
from ma_studio import prober


@pytest.fixture
def dashboard_token(monkeypatch):
    token = secrets.token_urlsafe(24)
    monkeypatch.setenv("MA_TEST_DASHBOARD_TOKEN", token)
    return token


@pytest.fixture
def canvas_policy_app(tmp_path, dashboard_token):
    app = create_unified_app(
        BrokerConfig(data_dir=tmp_path, dashboard_token_ref="env:MA_TEST_DASHBOARD_TOKEN"),
        auto_seed_project=False,
    )
    yield app
    app.state.storage.close()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def live_client(canvas_policy_app, anyio_backend):
    transport = httpx.ASGITransport(app=canvas_policy_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest.mark.anyio
async def test_task_progress_keeps_its_detail_and_sse_envelope(canvas_policy_app, live_client, dashboard_token):
    app = canvas_policy_app
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    run_id = sched.create_or_update_run(project_id="demo", goal="progress")["run_id"]
    sched.submit_task_dag(
        project_id="demo", run_id=run_id,
        tasks=[sample_task(project_id="demo", run_id=run_id, task_id="task-1", title="Task")],
    )
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
    with app.state.storage.transaction() as conn:
        legacy = sched._emit_event(
            conn=conn, event_type="task.progress", severity="INFO", project_id="demo", run_id=run_id,
            task_id="task-1", attempt_no=1, actor_kind="local_worker", actor_id="node-1",
            summary="legacy line", payload={"stage": "EXECUTING_AGENT"},
        )

    route = next(route for route in app.routes if route.path == "/api/live/events")
    request = SimpleNamespace(scope={}, headers={"Last-Event-ID": str(legacy["seq"])}, is_disconnected=AsyncMock(return_value=False))
    # Start the stream and drain the persisted backlog before testing a live heartbeat.
    sched.heartbeat_task(task_id="task-1", lease_id=claim["lease_id"], message="backlog line")
    response = await route.endpoint(request, project_id="demo")
    async with asyncio.timeout(3):
        try:
            backlog = await anext(response.body_iterator)
            assert json.loads(backlog["data"])["summary"] == "backlog line"
            sched.heartbeat_task(task_id="task-1", lease_id=claim["lease_id"], stage="VERIFYING", message="x" * 500)
            frame = await anext(response.body_iterator)
            sched._tell_pages("brain.steps", "demo")
            signal = await anext(response.body_iterator)
        finally:
            await response.body_iterator.aclose()
    assert signal["event"] == "brain.steps" and "id" not in signal, "an id would make a page that reconnects start over"

    progress = json.loads(frame["data"])
    assert frame["event"] == "task.progress"
    assert frame["id"] == str(progress["seq"])
    assert progress == {
        **legacy,
        "event_id": progress["event_id"],
        "seq": progress["seq"],
        "occurred_at": progress["occurred_at"],
        "summary": "x" * 450,
        "payload": {"stage": "VERIFYING"},
    }
    assert progress["event_id"] != legacy["event_id"]

    with app.state.storage.transaction() as conn:
        following = sched._emit_event(
            conn=conn, event_type="task.submitted", severity="INFO", project_id="demo", run_id=run_id,
            task_id="task-1", attempt_no=1, actor_kind="local_worker", actor_id="node-1", summary="finished",
        )
    assert sched.list_events_since(project_id="demo", after_seq=progress["seq"]) == [following]
    assert app.state.storage.query_all("SELECT seq FROM events WHERE event_type = 'task.progress'") == [
        {"seq": legacy["seq"]},
    ]

    live = await live_client.get("/api/live/tasks/task-1")
    dashboard = await live_client.get(
        "/api/v1/dashboard/tasks/task-1", headers={"Authorization": f"Bearer {dashboard_token}"},
    )
    assert live.status_code == dashboard.status_code == 200
    events = live.json()["events"]
    assert dashboard.json()["events"] == events
    assert events[-4:] == [legacy, json.loads(backlog["data"]), progress, following]
    assert [(e["occurred_at"], e["seq"]) for e in events] == sorted((e["occurred_at"], e["seq"]) for e in events)

    query = {"project_id": "demo", "after_event_seq": legacy["seq"], "timeout_sec": 0.1}
    actionable = await live_client.post("/api/v1/brain/events/await", json=query)
    assert actionable.status_code == 200
    assert actionable.json() == {"events": [following], "last_event_seq": following["seq"], "timed_out": False}
    everything = await live_client.post("/api/v1/brain/events/await", json={**query, "event_types": ["*"]})
    assert everything.status_code == 200
    assert everything.json()["events"] == [json.loads(backlog["data"]), progress, following]


@pytest.mark.anyio
async def test_live_project_merge_checks_empty_and_unknown(canvas_policy_app, live_client):
    app = canvas_policy_app
    app.state.scheduler.register_project(sample_project_cfg("demo"), seed_repo=False)

    response = await live_client.get("/api/live/projects/demo/merge-checks")
    assert response.status_code == 200
    assert response.json() == {
        "integration_commit": None,
        "post_merge_verification": None,
        "scope_overlap_policy": "queue",
        "cross_review": None,
        "active": [],
        "recent": [],
    }
    missing = await live_client.get("/api/live/projects/missing/merge-checks")
    assert missing.status_code == 404
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as remote:
        denied = await remote.get("/api/live/projects/demo/merge-checks")
        assert denied.status_code == 403


@pytest.mark.anyio
async def test_live_project_merge_checks_queue_and_recent(canvas_policy_app, live_client):
    app = canvas_policy_app
    project = app.state.scheduler.register_project(sample_project_cfg("demo"))
    settings = {
        "commands": [{"name": "suite", "cmd": "pytest", "timeout_sec": 120, "required": True}],
        "include_task_commands": False,
    }
    saved = await live_client.put("/api/live/projects/demo/post-merge-verification", json=settings)
    assert saved.status_code == 200
    created_at = "2026-12-01T00:00:00Z"
    result = json.dumps({
        "summary": "private merge error",
        "failed_checks": [{"name": "suite", "exit_code": 1, "detail": "private command output"}],
    })
    with app.state.storage.transaction() as conn:
        conn.executemany(
            """
            INSERT INTO merge_checks (check_id, project_id, run_id, task_id, attempt_no, status, node_id,
                task_branch, created_at, deadline_ts, rebuilds, finished_at, result_json)
            VALUES (?, ?, 'run-1', ?, 2, ?, ?, 'agent/test', ?, ?, ?, ?, ?)
            """,
            [
                ("running", "demo", "task-1", "RUNNING", "node-1", created_at, 1800000000.0, 1, None, None),
                ("queued", "demo", "task-2", "QUEUED", None, created_at, None, 0, None, None),
                ("pending", "demo", "task-3", "PENDING", None, created_at, None, 0, None, None),
                ("other", "other-project", "task-4", "RUNNING", "node-2", created_at, None, 0, None, None),
                *[
                    (f"finished-{day}", "demo", "task-5", status,
                     "node-1", created_at, None, 0, f"2026-12-0{day}T00:00:00Z", result_json)
                    for day, status, result_json in [
                        (7, "FAILED", result),
                        (6, "FAILED", json.dumps({
                            "conflict_files": [f"file-{i}.py" for i in range(1, 7)],
                            "summary": "private conflict details",
                        })),
                        (5, "ERROR", json.dumps({
                            "summary": "No result before the deadline", "output_log": "private diagnostic log",
                        })),
                        (4, "PASSED", None),
                        (3, "PASSED", None),
                        (2, "PASSED", None),
                    ]
                ],
            ],
        )

    response = await live_client.get("/api/live/projects/demo/merge-checks")
    assert response.status_code == 200
    data = response.json()
    assert data["integration_commit"] == project["integration_commit"]
    assert data["post_merge_verification"] == settings
    assert data["active"] == [
        dict(check_id="running", run_id="run-1", task_id="task-1", attempt_no=2, status="RUNNING",
             node_id="node-1", created_at=created_at, deadline_ts=1800000000.0, rebuilds=1),
        dict(check_id="queued", run_id="run-1", task_id="task-2", attempt_no=2, status="QUEUED",
             node_id=None, created_at=created_at, deadline_ts=None, rebuilds=0),
        dict(check_id="pending", run_id="run-1", task_id="task-3", attempt_no=2, status="PENDING",
             node_id=None, created_at=created_at, deadline_ts=None, rebuilds=0),
    ]
    assert [check["check_id"] for check in data["recent"]] == [f"finished-{day}" for day in range(7, 2, -1)]
    assert data["recent"][0] == {
        "check_id": "finished-7", "task_id": "task-5", "run_id": "run-1", "attempt_no": 2,
        "status": "FAILED", "finished_at": "2026-12-07T00:00:00Z", "result_summary": "suite",
    }
    assert data["recent"][1]["result_summary"] == "merge conflict: file-1.py, file-2.py, file-3.py, file-4.py, file-5.py"
    assert data["recent"][2]["result_summary"] == "No result before the deadline"
    assert "private" not in response.text
    disabled = await live_client.put("/api/live/projects/demo/post-merge-verification", json={})
    assert disabled.status_code == 200
    response = await live_client.get("/api/live/projects/demo/merge-checks")
    assert response.json()["post_merge_verification"] is None


def _project_canvas(state, project_id):
    state["inventory"]["agents"] = [{
        "id": "local-mock-1", "kind": "agent", "name": "Worker",
        "provider": {"type": "mock"}, "connector": {"type": "local"},
    }]
    state["inventory"]["projects"] = [{
        "id": "dir-demo", "kind": "project", "name": "Demo Repo",
        "project_id": project_id, "path": "repo",
    }]
    canvas = state["canvases"][0]
    canvas["cards"] = [
        {"entity_id": "local-mock-1", "kind": "agent"},
        {"entity_id": "dir-demo", "kind": "project"},
    ]
    canvas["edges"] = [{"source": "local-mock-1", "target": "dir-demo", "permission": "read-only"}]
    return canvas


def test_canvas_edge_edits_change_brain_dispatch_permissions(canvas_policy_app):
    app = canvas_policy_app
    sched = app.state.scheduler
    project_id = "demo"
    sched.register_project(sample_project_cfg(project_id))
    run_id = sched.create_or_update_run(project_id=project_id, goal="Test canvas policy")["run_id"]

    async def edit_and_dispatch():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            async def dispatch(task_id, sandbox_mode):
                task = sample_task(
                    project_id=project_id, run_id=run_id, task_id=task_id,
                    title=task_id, sandbox_mode=sandbox_mode,
                )
                return await client.post(
                    f"/api/v1/brain/runs/{run_id}/dag", json={"project_id": project_id, "tasks": [task]},
                )

            state = (await client.get("/api/state")).json()
            canvas = _project_canvas(state, project_id)
            # Publishing also covers canvases other than the active one.
            state["canvases"].insert(0, {"id": "other-canvas", "name": "Other"})
            state["active_canvas_id"] = "other-canvas"
            assert sched.get_topology_policy(project_id) is None
            assert (await client.put("/api/state", json=state)).status_code == 200

            blocked_write = await dispatch("write-with-read-only", "workspace-write")
            assert blocked_write.status_code == 403
            assert "restricts 'local-mock-1' to read-only access" in blocked_write.json()["detail"]
            assert (await dispatch("read-with-edge", "read-only")).status_code == 200

            canvas["edges"].clear()
            assert (await client.put("/api/state", json=state)).status_code == 200
            blocked_read = await dispatch("read-without-edge", "read-only")
            assert blocked_read.status_code == 403
            assert "gives 'local-mock-1' no access" in blocked_read.json()["detail"]
            assert sched.get_topology_policy(project_id)["agent_access"]["local-mock-1"]["directory_permission"] == "none"

    asyncio.run(edit_and_dispatch())


def test_canvas_policy_skips_unregistered_and_uncompilable_canvases(canvas_policy_app):
    app = canvas_policy_app
    app.state.scheduler.register_project(sample_project_cfg("demo"))

    async def save_canvas():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            state = (await client.get("/api/state")).json()
            canvas = _project_canvas(state, "unregistered")
            assert (await client.put("/api/state", json=state)).status_code == 200
            assert app.state.storage.query_all("SELECT project_id FROM topology_policies") == []

            state["inventory"]["projects"][0]["project_id"] = "demo"
            canvas["edges"] = [{"source": "local-mock-1"}]
            assert (await client.put("/api/state", json=state)).status_code == 200
            assert app.state.storage.query_all("SELECT project_id FROM topology_policies") == []

    asyncio.run(save_canvas())


def test_canvas_policy_skips_identical_write_and_supports_explicit_publish(canvas_policy_app, monkeypatch):
    app = canvas_policy_app
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    publish = sched.set_topology_policy
    writes = []

    def record_publish(project_id, policy):
        writes.append(project_id)
        return publish(project_id, policy)

    monkeypatch.setattr(sched, "set_topology_policy", record_publish)

    async def save_and_publish():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            state = (await client.get("/api/state")).json()
            canvas = _project_canvas(state, "demo")
            assert (await client.put("/api/state", json=state)).status_code == 200
            canvas["cards"][0]["x"] = 100
            assert (await client.put("/api/state", json=state)).status_code == 200
            assert writes == ["demo"]

            response = await client.post("/api/policy/publish", json={"canvas_id": canvas["id"]})
            assert response.status_code == 200
            assert response.json()["published"] is True
            assert response.json()["policy"] == sched.get_topology_policy("demo")

    asyncio.run(save_and_publish())


@pytest.mark.parametrize("binding", ["broker-local", "", None, "remote-worker"])
@pytest.mark.parametrize("embedded", [True, False])
def test_env_routes_use_hosting_worker(tmp_path, monkeypatch, binding, embedded):
    def unexpected_execution(*args, **kwargs):
        pytest.fail("Broker attempted an in-process env operation")

    monkeypatch.setattr(env_mcp, "execute_on_env_from_worker", unexpected_execution)
    monkeypatch.setattr(env_mcp, "probe_env_from_worker", unexpected_execution)
    monkeypatch.setattr(live_env, "execute_on_env_from_worker", unexpected_execution, raising=False)
    monkeypatch.setattr(live_env, "probe_env_from_worker", unexpected_execution, raising=False)
    monkeypatch.setattr(prober, "probe_env", unexpected_execution, raising=False)
    monkeypatch.setattr(studio_routes, "probe_env", unexpected_execution, raising=False)

    app = create_unified_app(
        BrokerConfig(data_dir=tmp_path), auto_seed_project=False,
    )
    if embedded:
        app.state.embedded_worker = SimpleNamespace(config=SimpleNamespace(node_id="embedded-worker"))
    expected_node = "remote-worker" if binding == "remote-worker" else ("embedded-worker" if embedded else None)

    sched = app.state.scheduler
    enqueue = sched.queue_env_call
    queued = []

    def complete_diagnostic(*, node_id, kind, payload, hold):
        assert hold is None, "outside a task there is no lock to name"
        diag = enqueue(node_id=node_id, kind=kind, payload=payload)
        queued.append(sched.get_diagnostic(diag["diag_id"]))
        result = {"probe": {"ok": True, "detail": "Worker probe"}} if kind == "probe_env" else {
            "exec_result": {"ok": True, "stdout": "Worker exec"},
        }
        sched.record_diagnostic_result(diag_id=diag["diag_id"], result={"status": "PASSED", "checks": [result]})
        return diag

    monkeypatch.setattr(sched, "queue_env_call", complete_diagnostic)

    async def request_env_operations():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            state = (await client.get("/api/state")).json()
            env = {"id": "test-env", "kind": "env", "name": "Test env", "env_type": "local"}
            if binding is not None:
                env["worker_node_id"] = binding
            state["inventory"]["envs"] = [env]
            state["canvases"][0]["cards"].append({"entity_id": "test-env", "kind": "env", "x": 0, "y": 0})
            assert (await client.put("/api/state", json=state)).status_code == 200

            live_exec = await client.post("/api/live/env/exec", json={"env_id": "test-env", "command": "echo hello"})
            live_probe = await client.post("/api/live/env/probe", json={"env_id": "test-env"})
            studio_probe = await client.post("/api/envs/test-env/probe")
            assert live_exec.status_code == live_probe.status_code == studio_probe.status_code == 200
            return live_exec.json(), live_probe.json(), studio_probe.json()

    exec_result, probe_result, studio = asyncio.run(request_env_operations())

    if expected_node is None:
        error = "No Worker hosts env 'test-env'; bind it to a Worker"
        assert exec_result == probe_result == {"ok": False, "error": error}
        assert studio["probe"]["ok"] is False
        assert studio["probe"]["state"] == "FAULT"
        assert studio["probe"]["detail"] == error
        assert not queued
    else:
        assert [(d["node_id"], d["kind"]) for d in queued] == [
            (expected_node, "exec_env"), (expected_node, "probe_env"), (expected_node, "probe_env"),
        ]
        assert all(d["payload"]["env"]["id"] == "test-env" for d in queued)
        assert queued[0]["payload"]["permission"] == "inspect-only"
        assert queued[0]["payload"]["command"] == "echo hello"
        assert exec_result == {"ok": True, "stdout": "Worker exec", "executed_via": expected_node}
        assert probe_result == {"ok": True, "detail": "Worker probe", "executed_via": expected_node}
        assert studio["via_worker"] == expected_node
        assert studio["probe"]["state"] == "IDLE"
        assert studio["probe"]["detail"] == f"[via {expected_node}] Worker probe"

    assert studio["state"]["inventory"]["envs"][0]["status"]["detail"] == studio["probe"]["detail"]


def test_brain_status_tracks_rpc_and_in_flight_waits(tmp_path, monkeypatch):
    app = create_unified_app(
        BrokerConfig(data_dir=tmp_path, network_mode="lan"), auto_seed_project=False,
    )

    async def exercise_status():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            auth = {"Authorization": f"Bearer {app.state.operator_token}"}

            async def status():
                response = await client.get("/api/live/brain-status", headers=auth)
                assert response.status_code == 200
                return response.json()

            assert (await client.get("/api/live/brain-status")).status_code == 401
            assert (await client.get("/api/v1/brain/projects")).status_code == 401
            assert await status() == {"connected": False, "last_seen_at": None, "waiting": 0}
            assert (await client.get("/api/v1/brain/projects", headers=auth)).status_code == 200
            seen = await status()
            assert seen == {"connected": True, "last_seen_at": seen["last_seen_at"], "waiting": 0}
            assert datetime.fromisoformat(seen["last_seen_at"]).utcoffset() == timedelta(0)

            stale = datetime.now(timezone.utc) - timedelta(seconds=121)
            app.state.brain_last_seen_at = stale
            assert await status() == {"connected": False, "last_seen_at": stale.isoformat(), "waiting": 0}

            subscribed = asyncio.Event()
            subscribe_events = app.state.scheduler.subscribe_events

            def subscribe():
                queue = subscribe_events()
                subscribed.set()
                return queue

            monkeypatch.setattr(app.state.scheduler, "subscribe_events", subscribe)
            pending = asyncio.create_task(client.post(
                "/api/v1/brain/events/await", headers=auth, json={"project_id": "demo", "timeout_sec": 60},
            ))
            try:
                await asyncio.wait_for(subscribed.wait(), timeout=2)
                waiting = await status()
                assert waiting["waiting"] == 1
                assert waiting["last_seen_at"] != stale.isoformat()
                app.state.brain_last_seen_at = stale
                assert await status() == {"connected": True, "last_seen_at": stale.isoformat(), "waiting": 1}
            finally:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            assert await status() == {"connected": False, "last_seen_at": stale.isoformat(), "waiting": 0}

    asyncio.run(exercise_status())


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None, headers: dict | None = None) -> dict:
    opener = build_opener(ProxyHandler({}))
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = Request(url, data=data, headers=req_headers, method=method)
    with opener.open(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


class ConfigTemplatesAndCliTests(unittest.TestCase):
    def test_example_configs_load_and_validate(self) -> None:
        broker_cfg = BrokerConfig.from_file(REPO_ROOT / "configs" / "broker.example.toml")
        self.assertEqual(broker_cfg.brain_mode, "mode_a_interactive")
        self.assertFalse(broker_cfg.allow_loopback_dev)
        self.assertTrue(broker_cfg.worker_token_ref.startswith("env:"))
        self.assertTrue(broker_cfg.hmac_secret_ref.startswith("env:"))
        self.assertTrue(broker_cfg.dashboard_token_ref.startswith("env:"))

        worker_cfg = WorkerConfig.from_file(REPO_ROOT / "configs" / "worker.example.toml")
        self.assertFalse(worker_cfg.allow_loopback_dev)
        agent_ids = {item["agent_id"] for item in worker_cfg.enabled_executors}
        self.assertIn("local-mock-1", agent_ids)
        self.assertIn("local-codex-1", agent_ids)
        self.assertIn("local-agy-1", agent_ids)

        demo_proj = json.loads((PROJECT_TEMPLATE_FILE).read_text(encoding="utf-8"))
        validate_payload("project.schema.json", demo_proj)

        claude_mcp = json.loads((REPO_ROOT / "configs" / "claude-mcp.example.json").read_text(encoding="utf-8"))
        self.assertIn("ma-broker", claude_mcp["mcpServers"])

        agy_mcp = json.loads((REPO_ROOT / "configs" / "agy-mcp.example.json").read_text(encoding="utf-8"))
        self.assertIn("ma-worker-callback", agy_mcp["mcpServers"])

    def test_broker_cli_register_projects_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = BrokerConfig(data_dir=root / "broker_data", allow_loopback_dev=True)
            app = create_broker_app(cfg)
            try:
                registered = register_projects_from_paths(app, [PROJECT_TEMPLATE_FILE])
                self.assertEqual(len(registered), 1)
                self.assertEqual(registered[0]["project_id"], "multi-agent")
                projects = app.state.scheduler.list_projects()
                self.assertTrue(any(p["project_id"] == "multi-agent" for p in projects))
            finally:
                app.state.storage.close()


class CallbackMcpTests(unittest.TestCase):
    def test_submit_executor_summary_round_trip_and_path_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifacts_root = root / "artifacts"
            out_path = artifacts_root / "multi-agent" / "t-ui-1" / "a1" / "executor-summary.json"

            with self.assertRaises(ValueError):
                write_executor_summary(
                    output_summary_path=root / "outside" / "executor-summary.json",
                    artifacts_root=artifacts_root,
                    executor_status="SUCCESS",
                    summary="should fail",
                )

            with self.assertRaises(ValueError):
                write_executor_summary(
                    output_summary_path=out_path,
                    artifacts_root=artifacts_root,
                    executor_status="SUCCESS",
                    summary="bad artifact path",
                    produced_artifacts=[{"kind": "screenshot", "filename": "../escape.png", "description": "bad"}],
                )

            mcp = create_callback_mcp_server(artifacts_root=artifacts_root)
            res = asyncio.run(
                mcp.call_tool(
                    "submit_executor_summary",
                    {
                        "output_summary_path": str(out_path),
                        "executor_status": "SUCCESS",
                        "summary": "Built studio live UI and captured verification screenshot.",
                        "produced_artifacts": [
                            {"kind": "screenshot", "filename": "live-ui.png", "description": "Studio UI"}
                        ],
                        "notes_for_orchestrator": "Ready for merge",
                    },
                )
            )
            payload = json.loads(res.content[0].text)
            self.assertTrue(payload["ok"])
            self.assertTrue(out_path.is_file())

            adapter = AgyCliOrSdkAdapter("local-agy-1")
            inv = ExecutionInvocation(
                task_id="t-ui-1",
                attempt_no=1,
                lease_id="l-1",
                worktree_path=root,
                prompt_file=root / "prompt.md",
                output_summary_path=out_path,
                artifact_dir=out_path.parent,
                sandbox_mode="workspace-write",
                timeout_sec=60,
                title="UI task",
            )
            handle = ExecutionHandle(execution_id="exec-1", agent_id="local-agy-1", invocation=inv, backend_ref={})
            collected = asyncio.run(adapter.collect_summary(handle))
            self.assertEqual(collected.executor_status, "SUCCESS")
            self.assertEqual(collected.produced_artifacts[0]["filename"], "live-ui.png")
            self.assertEqual(collected.notes_for_orchestrator, "Ready for merge")


@pytest.mark.slow
class StudioLiveBrokerIntegrationTests(unittest.TestCase):
    def test_studio_live_snapshot_sse_worker_run_circuit_and_accept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            port = _free_port()
            base_url = f"http://127.0.0.1:{port}"

            cfg = BrokerConfig(
                host="127.0.0.1",
                port=port,
                data_dir=root / "broker",
                worker_token_ref="literal:dev-worker-token",
                hmac_secret_ref="literal:dev-hmac-secret",
                dashboard_token_ref="literal:dev-dashboard-token",
                allow_loopback_dev=True,
                lease_reap_interval_sec=60.0,
            )
            app = create_unified_app(cfg, auto_seed_project=True)
            server = uvicorn.Server(uvicorn.Config(app, host=cfg.host, port=port, log_level="warning"))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()

            try:
                for _ in range(50):
                    if server.started:
                        break
                    time.sleep(0.1)
                self.assertTrue(server.started, "Unified server did not start")

                # 1. Start WorkerDaemon on loopback and register local-mock-1
                w_cfg = WorkerConfig(
                    node_id="win-local-smoke",
                    broker_url=base_url,
                    local_root=root / "worker_root",
                    worker_token_ref="literal:dev-worker-token",
                    hmac_secret_ref="literal:dev-hmac-secret",
                    allow_loopback_dev=True,
                )
                daemon = WorkerDaemon(w_cfg)

                async def _register_and_run_wave() -> list[dict]:
                    daemon.verify_network_baseline()
                    await daemon.register_node()
                    return await daemon.run_once()

                asyncio.run(daemon.register_node())

                # 2. Studio creates a Live Run with scaffold_smoke_dag in the demo project
                created = _http_json(
                    f"{base_url}/api/live/runs",
                    method="POST",
                    payload={
                        "title": "Live Smoke Verification",
                        "goal": "Validate Studio -> Broker -> Worker -> Studio Accept",
                        "scaffold_smoke_dag": True,
                    },
                )
                self.assertEqual(created["project_id"], "multi-agent")
                run_id = created["run"]["run_id"]
                task_id = created["dag"]["task_ids"][0]

                # 3. Direct Broker /runs endpoint + Studio /api/live/snapshot
                direct_runs = _http_json(
                    f"{base_url}/api/v1/dashboard/projects/multi-agent/runs",
                    headers={"Authorization": "Bearer dev-dashboard-token"},
                )
                self.assertEqual(len(direct_runs["runs"]), 1)
                self.assertEqual(direct_runs["runs"][0]["tasks"][0]["task_id"], task_id)

                snap1 = _http_json(f"{base_url}/api/live/snapshot")
                self.assertTrue(snap1["connected"])
                self.assertTrue(snap1["project_registered"])
                self.assertEqual(len(snap1["workers"]), 1)
                self.assertEqual(snap1["snapshot"]["circuit_state"], "CLOSED")

                # 4. Studio SSE stream replays Broker backlog events
                opener = build_opener(ProxyHandler({}))
                with opener.open(f"{base_url}/api/live/events?project_id=multi-agent", timeout=5.0) as sse_resp:
                    self.assertEqual(sse_resp.status, 200)
                    lines = []
                    for _ in range(12):
                        line = sse_resp.readline().decode("utf-8", errors="replace")
                        if not line:
                            break
                        lines.append(line)
                        if "run.started" in line or "task.created" in line:
                            break
                    joined = "".join(lines)
                    self.assertTrue("event:" in joined or "data:" in joined)

                # 5. Execute smoke task through WorkerDaemon -> enters IN_REVIEW
                wave = asyncio.run(_register_and_run_wave())
                self.assertEqual(len(wave), 1)
                self.assertEqual(wave[0]["report"]["status"], "SUCCESS")

                # 6. Inspect live task via Studio
                detail = _http_json(f"{base_url}/api/live/tasks/{task_id}")
                self.assertEqual(detail["task"]["status"], "IN_REVIEW")
                self.assertEqual(detail["attempts"][0]["report"]["verification_results"][0]["exit_code"], 0)

                # 7. Trip circuit breaker directly on Broker -> Studio snapshot shows OPEN -> Studio resumes
                _http_json(
                    f"{base_url}/api/v1/brain/runs/{run_id}/circuit-trip",
                    method="POST",
                    payload={"project_id": "multi-agent", "reason": "Manual drill test"},
                )
                snap_open = _http_json(f"{base_url}/api/live/snapshot")
                self.assertEqual(snap_open["snapshot"]["circuit_state"], "OPEN")
                self.assertEqual(snap_open["snapshot"]["runs"][0]["status"], "PAUSED_CIRCUIT_OPEN")

                resumed = _http_json(
                    f"{base_url}/api/live/runs/{run_id}/resume",
                    method="POST",
                    payload={"project_id": "multi-agent", "note": "Resumed via test"},
                )
                self.assertEqual(resumed["circuit_state"], "CLOSED")

                # 8. Accept task via Studio Live -> Run completes
                accepted = _http_json(
                    f"{base_url}/api/live/tasks/{task_id}/accept",
                    method="POST",
                    payload={"project_id": "multi-agent", "review_summary": "Smoke verified"},
                )
                self.assertTrue(accepted["merged"])

                snap_final = _http_json(f"{base_url}/api/live/snapshot")
                self.assertEqual(snap_final["snapshot"]["runs"][0]["status"], "COMPLETED")
                self.assertEqual(snap_final["snapshot"]["runs"][0]["tasks"][0]["status"], "ACCEPTED")
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                app.state.storage.close()


if __name__ == "__main__":
    unittest.main()


def test_new_studio_starts_blank(tmp_path):
    from ma_studio.models import StudioStore

    state = StudioStore(tmp_path / "studio_state.json").get_state()
    assert state["inventory"] == {"agents": [], "projects": [], "envs": []}
    assert [(c["cards"], c["edges"]) for c in state["canvases"]] == [([], [])]
