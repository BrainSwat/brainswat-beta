"""End-to-end tests for unified `ma serve`, optional network modes, zero-config pairing, hot-reload, and node diagnostics."""

from __future__ import annotations

import asyncio
import functools
import json
import shutil
import socket
import sys
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import httpx
import pytest
import uvicorn

from helpers import DISCOVERED_EXECUTOR_CLIS

from ma_core.config import BrokerConfig, WorkerConfig, load_paired_credentials
from ma_core.serve import create_unified_app
from ma_worker.daemon import WorkerDaemon, pair_with_broker
from ma_worker.discovery import discover_host_tools, probe_host_environment


@pytest.fixture(autouse=True)
def hide_host_executor_clis(monkeypatch):
    find = shutil.which

    def which(command, *args, **kwargs):
        if command in DISCOVERED_EXECUTOR_CLIS:
            return None
        return find(command, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", which)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_call(url: str, *, method: str = "GET", payload: dict | None = None, token: str | None = None) -> tuple[int, str]:
    opener = build_opener(ProxyHandler({}))
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = Request(url, data=data, headers=headers, method=method)
    with opener.open(req, timeout=10.0) as resp:
        return resp.status, resp.read().decode("utf-8")


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None, token: str | None = None) -> dict:
    _, raw = _http_call(url, method=method, payload=payload, token=token)
    return json.loads(raw)


class NetworkModeAndDiscoveryTests(unittest.TestCase):
    def test_optional_network_mode_tailscale_gate(self) -> None:
        self.assertFalse(BrokerConfig(network_mode="local", allow_loopback_dev=True).requires_tailscale_check)
        self.assertTrue(BrokerConfig(network_mode="local", allow_loopback_dev=False).requires_tailscale_check)
        self.assertFalse(BrokerConfig(network_mode="lan", allow_loopback_dev=False).requires_tailscale_check)
        self.assertFalse(BrokerConfig(network_mode="public_https", allow_loopback_dev=False).requires_tailscale_check)
        self.assertTrue(BrokerConfig(network_mode="tailscale", allow_loopback_dev=True).requires_tailscale_check)

        self.assertFalse(WorkerConfig(network_mode="lan", allow_loopback_dev=False).requires_tailscale_check)
        self.assertTrue(WorkerConfig(network_mode="tailscale", allow_loopback_dev=True).requires_tailscale_check)

    def test_host_cli_discovery_and_env_probe(self) -> None:
        tools = discover_host_tools(include_mock=True)
        self.assertGreaterEqual(len(tools), 5)
        mock_tool = next(t for t in tools if t["executor_type"] == "mock")
        self.assertTrue(mock_tool["available"])
        with tempfile.TemporaryDirectory() as tmp:
            env = probe_host_environment(Path(tmp))
            self.assertTrue(env["local_root_writable"])
            self.assertTrue(env["git_available"])


class LiveNodeEmbeddedWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_nodes_marks_only_the_embedded_worker(self) -> None:
        for start_local_worker in (True, False):
            with self.subTest(start_local_worker=start_local_worker), tempfile.TemporaryDirectory() as tmp:
                cfg = BrokerConfig(data_dir=Path(tmp), network_mode="local")
                with patch("ma_core.serve.platform.node", return_value="Embedded-Box"):
                    app = create_unified_app(cfg, auto_seed_project=False, start_local_worker=start_local_worker)
                try:
                    with patch.object(WorkerDaemon, "run_forever"):
                        async with (
                            app.router.lifespan_context(app),
                            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client,
                        ):
                            for node_id in ("embedded-box", "remote-box"):
                                app.state.scheduler.register_worker({
                                    "schema_version": "1.0",
                                    "node_id": node_id,
                                    "host_os": "linux",
                                    "reported_at": "2026-01-01T00:00:00Z",
                                    "executors": [],
                                })

                            response = await client.get("/api/live/nodes")
                    self.assertEqual(response.status_code, 200)
                    nodes = {node["node_id"]: node for node in response.json()["nodes"]}
                    self.assertCountEqual(nodes, ["embedded-box", "remote-box"])
                    self.assertIs(nodes["embedded-box"]["is_embedded"], start_local_worker)
                    self.assertIs(nodes["remote-box"]["is_embedded"], False)
                finally:
                    app.state.storage.close()


@pytest.mark.slow
class UnifiedServeZeroConfigOnboardingTests(unittest.TestCase):
    def test_unified_serve_pairing_hot_reload_diagnostics_and_paired_git_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            port = _free_port()
            base_url = f"http://127.0.0.1:{port}"

            cfg = BrokerConfig(
                host="127.0.0.1",
                port=port,
                data_dir=root / "server_data",
                network_mode="lan",
                allow_loopback_dev=False,  # LAN mode must start cleanly without Tailscale!
                lease_reap_interval_sec=60.0,
            )
            app = create_unified_app(cfg, auto_seed_project=True, start_local_worker=False)
            # lan mode: the Studio/live API requires the operator token (the dashboard token).
            op_token = app.state.operator_token
            op_call = functools.partial(_http_call, token=op_token)
            op_json = functools.partial(_http_json, token=op_token)
            uv_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
            thread = threading.Thread(target=uv_server.run, daemon=True)
            thread.start()

            for _ in range(50):
                try:
                    op_json(f"{base_url}/api/health")
                    break
                except Exception:
                    time.sleep(0.1)

            try:
                # 1. Unified single-port serves Studio UI + Live API + seeded project
                status_code, html = op_call(f"{base_url}/")
                self.assertEqual(status_code, 200)
                self.assertIn("node-hub-modal", html)
                status_live = op_json(f"{base_url}/api/live/status")
                self.assertTrue(status_live["connected"])
                self.assertTrue(status_live["unified"])
                self.assertEqual(status_live["network_mode"], "lan")

                # 2. Issue one-time Pairing Token from Studio UI API
                issued = op_json(
                    f"{base_url}/api/live/nodes/pairing-tokens",
                    method="POST",
                    payload={"suggested_node_id": "remote-box-01", "network_mode": "lan"},
                )
                tok = issued["pairing_token"]
                self.assertTrue(tok.startswith("map_"))
                self.assertIn("--join", issued["commands"]["powershell"])
                self.assertIn("--join", issued["commands"]["bash"])
                self.assertNotIn("docker", issued["commands"])
                self.assertNotIn("--local-root", issued["commands"]["bash"])
                self.assertTrue(issued["commands"]["bash"].startswith("bswat-worker --broker-url "))  # F3: installed console script
                self.assertEqual(issued["commands"]["powershell"], issued["commands"]["bash"])

                # 3. Zero-config Worker joins with pairing token -> persists node_credentials.json
                worker_root = root / "worker_node"
                w_cfg = asyncio.run(
                    pair_with_broker(
                        broker_url=base_url,
                        pairing_token=tok,
                        node_id="remote-box-01",
                        local_root=worker_root,
                        network_mode="lan",
                    )
                )
                self.assertEqual(w_cfg.node_id, "remote-box-01")
                saved_creds = load_paired_credentials(worker_root)
                self.assertIsNotNone(saved_creds)
                assert saved_creds is not None
                self.assertTrue(saved_creds["worker_token"].startswith("maw_"))

                # Reusing the same pairing token must fail with 401
                with self.assertRaises(HTTPError) as ctx:
                    op_json(
                        f"{base_url}/api/v1/worker/pair",
                        method="POST",
                        payload={"pairing_token": tok, "node_id": "intruder"},
                    )
                self.assertEqual(ctx.exception.code, 401)

                # 4. Paired WorkerDaemon registers using its per-node credentials & reports discovered CLIs
                daemon = WorkerDaemon(w_cfg)
                asyncio.run(daemon.register_node())

                nodes_res = op_json(f"{base_url}/api/live/nodes")
                self.assertEqual(len(nodes_res["nodes"]), 1)
                node_info = nodes_res["nodes"][0]
                self.assertEqual(node_info["node_id"], "remote-box-01")
                self.assertGreaterEqual(len(node_info["discovered_tools"]), 5)

                # 5. Dynamic Executor Hot-Reload from UI (zero config file edit, no restart)
                op_json(
                    f"{base_url}/api/live/nodes/remote-box-01/executors",
                    method="POST",
                    payload={"agent_id": "local-mock-2", "executor_type": "mock", "max_concurrency": 3, "enabled": True},
                )
                op_json(
                    f"{base_url}/api/live/nodes/remote-box-01/executors",
                    method="POST",
                    payload={
                        "agent_id": "local-echo-1",
                        "executor_type": "custom",
                        "binary": sys.executable,
                        "command_template": f'"{sys.executable}" -c "print(\'ok\')"',
                        "max_concurrency": 1,
                        "enabled": True,
                    },
                )
                asyncio.run(daemon.sync_remote_config_and_diagnostics())
                self.assertIn("local-mock-2", daemon.adapters)
                self.assertIn("local-echo-1", daemon.adapters)

                # Delete custom executor via UI API -> hot-unloaded on next sync
                opener = build_opener(ProxyHandler({}))
                del_req = Request(
                    f"{base_url}/api/live/nodes/remote-box-01/executors/local-echo-1",
                    method="DELETE",
                    headers={"Authorization": f"Bearer {op_token}"},
                )
                with opener.open(del_req, timeout=8.0) as resp:
                    self.assertEqual(resp.status, 200)
                asyncio.run(daemon.sync_remote_config_and_diagnostics())
                self.assertNotIn("local-echo-1", daemon.adapters)
                self.assertIn("local-mock-2", daemon.adapters)

                # 6. Pure-UI Live Node Diagnostics (ping, probe, smoke_test)
                for kind in ("ping", "probe", "smoke_test"):
                    enq = op_json(
                        f"{base_url}/api/live/nodes/remote-box-01/diagnostics",
                        method="POST",
                        payload={"kind": kind, "agent_id": "local-mock-2"},
                    )
                    diag_id = enq["diag_id"]
                    asyncio.run(daemon.sync_remote_config_and_diagnostics())
                    result = op_json(f"{base_url}/api/live/diagnostics/{diag_id}")
                    self.assertEqual(result["status"], "PASSED", msg=f"{kind} failed: {result}")
                    if kind == "smoke_test":
                        self.assertIn("MA_DIAG_OK", result["result"]["output_log"])

                # 7. Real end-to-end Live Run + Git Smart HTTP push authenticated by per-node paired token
                created = op_json(
                    f"{base_url}/api/live/runs",
                    method="POST",
                    payload={
                        "title": "Paired Worker Live Run",
                        "goal": "Verify hot-reloaded executor executes & merges via per-node token",
                        "scaffold_smoke_dag": True,
                        "target_agent": "local-mock-2",
                    },
                )
                task_id = created["dag"]["task_ids"][0]
                wave = asyncio.run(daemon.run_once())
                self.assertEqual(len(wave), 1)
                self.assertEqual(wave[0]["report"]["status"], "SUCCESS")

                accepted = op_json(
                    f"{base_url}/api/live/tasks/{task_id}/accept",
                    method="POST",
                    payload={"project_id": "multi-agent", "review_summary": "Verified paired node"},
                )
                self.assertTrue(accepted["merged"])
            finally:
                uv_server.should_exit = True
                thread.join(timeout=5)
                app.state.storage.close()

    def test_brain_run_topology_auto_injection_retry_and_provision_diag(self) -> None:
        # A cold scan of the host's entire PATH can delay registration past the Env probe timeout.
        with (
            patch("ma_worker.daemon.discover_verification_programs", return_value=None),
            tempfile.TemporaryDirectory(prefix="ma-brain-topo-") as td,
        ):
            root = Path(td)
            port = _free_port()
            base_url = f"http://127.0.0.1:{port}"
            cfg = BrokerConfig(
                host="127.0.0.1",
                port=port,
                data_dir=root / "broker_data",
                network_mode="local",
                lease_reap_interval_sec=60.0,
            )
            app = create_unified_app(
                cfg,
                auto_seed_project=False,
                start_local_worker=True,
            )
            uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
            uv_server = uvicorn.Server(uv_cfg)
            thread = threading.Thread(target=uv_server.run, daemon=True)
            thread.start()
            for _ in range(50):
                try:
                    _http_json(f"{base_url}/api/health")
                    break
                except Exception:
                    time.sleep(0.1)
            try:

                # Build a clean canvas: brain-agy -> worker-codex -> dir-app (brain NOT directly linked to dir!)
                state = _http_json(f"{base_url}/api/state")
                state["inventory"]["agents"] = [
                    {
                        "id": "brain-agy",
                        "kind": "agent",
                        "name": "AGY Brain",
                        "role": "brain",
                        "summary_hint": "Architecture planner",
                        "provider": {"type": "agy", "model_hint": "", "custom_command_template": ""},
                        "connector": {"type": "local", "endpoint": "local://brain", "host_env_id": None, "probe_target": "agy", "credential_ref": ""},
                        "status": {"state": "IDLE", "current_task": None, "error_detail": None, "last_probed_at": None},
                        "visibility_depth": "2",
                        "base_prompt": "BRAIN_CUSTOM_RULE: Always split tasks cleanly.",
                        "sync_target": {"mode": "runtime_store", "file_path": "", "runtime_channel": "broker://prompts/brain-agy"},
                        "sync_state": {"last_synced_hash": None, "last_synced_at": None, "pending_sync": False},
                    },
                    {
                        "id": "worker-codex",
                        "kind": "agent",
                        "name": "Codex Worker",
                        "role": "worker",
                        "summary_hint": "Code implementer",
                        "provider": {"type": "codex", "model_hint": "", "custom_command_template": ""},
                        "connector": {"type": "local", "endpoint": "local://codex", "host_env_id": None, "probe_target": "codex", "credential_ref": ""},
                        "status": {"state": "IDLE", "current_task": None, "error_detail": None, "last_probed_at": None},
                        "visibility_depth": "2",
                        "base_prompt": "CODEX_CUSTOM_RULE: Write minimal clean Python.",
                        "sync_target": {"mode": "runtime_store", "file_path": "", "runtime_channel": "broker://prompts/worker-codex"},
                        "sync_state": {"last_synced_hash": None, "last_synced_at": None, "pending_sync": False},
                    },
                ]
                state["inventory"]["projects"] = [
                    {
                        "id": "dir-app",
                        "kind": "project",
                        "name": "App Repo",
                        "summary_hint": "Main repo",
                        "project_id": "dir-app",
                        "path": str(root / "repo"),
                        "git_remote": "",
                        "integration_branch": "agent/integration",
                        "protected_branches": ["main"],
                        "worktree_mode": True,
                        "base_prompt": "Keep tests green.",
                    }
                ]
                canvas = state["canvases"][0]
                canvas["cards"] = [
                    {"entity_id": "brain-agy", "kind": "agent", "x": 40, "y": 40, "canvas_prompt_override": ""},
                    {"entity_id": "worker-codex", "kind": "agent", "x": 360, "y": 40, "canvas_prompt_override": "Prefer pytest."},
                    {"entity_id": "dir-app", "kind": "project", "x": 680, "y": 40, "canvas_prompt_override": ""},
                ]
                canvas["edges"] = [
                    {"id": "e1", "source": "brain-agy", "target": "worker-codex", "direction": "directed", "permission": "delegate", "note": "派单"},
                    {"id": "e2", "source": "worker-codex", "target": "dir-app", "direction": "bidirectional", "permission": "worktree-rw", "note": "读写代码"},
                ]
                _http_json(f"{base_url}/api/state", method="PUT", payload=state)
                # Runs need the canvas's project registered with code (F1): import it from a local repository.
                repo = root / "source"
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                subprocess.run(
                    ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test",
                     "commit", "-q", "--allow-empty", "-m", "start"], check=True,
                )
                branch = subprocess.run(
                    ["git", "-C", str(repo), "symbolic-ref", "--short", "HEAD"], check=True, capture_output=True, text=True,
                ).stdout.strip()
                imported = _http_json(
                    f"{base_url}/api/live/projects", method="POST",
                    payload={"project_id": "dir-app", "source": "path", "path": str(repo), "branch": branch},
                )
                self.assertNotIn("import_error", imported)

                # 1. Create a Brain-delegated Live Run (even though brain-agy has no direct edge to dir-app!)
                brain_token = app.state.scheduler.create_brain("brain-agy", "AGY Brain", ["dir-app"])
                created = _http_json(
                    f"{base_url}/api/live/runs",
                    method="POST",
                    payload={
                        "title": "Brain Orchestration Test",
                        "goal": "Ask worker-codex to build a hello module",
                        "brain_agent_id": "brain-agy",
                    },
                )
                self.assertEqual(created["brain_agent_id"], "brain-agy")
                run_id = created["run"]["run_id"]
                self.assertEqual(created["run"]["owner_brain_id"], "brain-agy")
                self.assertIsNone(created["dag"])
                self.assertEqual(app.state.scheduler.get_project_snapshot("dir-app", run_id)["tasks_summary"], [])

                agent_prompts = app.state.scheduler.get_topology_policy("dir-app")["agent_prompts"]
                self.assertIn("BRAIN_CUSTOM_RULE", agent_prompts["brain-agy"])

                # 2. Simulate Brain delegating a subtask via Broker submit_task_dag -> worker-codex MUST auto-receive its compiled prompt!
                sub_spec = {
                    "schema_version": "1.0",
                    "project_id": "dir-app",
                    "run_id": run_id,
                    "task_id": "sub-codex-1",
                    "title": "Implement hello module",
                    "task_type": "IMPLEMENT",
                    "priority": 60,
                    "target_agent": "worker-codex",
                    "sandbox_mode": "workspace-write",
                    "scope": {"paths": ["hello.py"]},
                    "objective": {
                        "summary": "Create hello.py",
                        "acceptance_criteria": ["hello.py exists"],
                    },
                    "verification": {"require_clean_git_diff": False, "commands": [], "allow_empty": True},
                }
                _http_json(
                    f"{base_url}/api/v1/brain/runs/{run_id}/dag", method="POST", token=brain_token,
                    payload={"project_id": "dir-app", "tasks": [sub_spec]},
                )
                sub_detail = _http_json(f"{base_url}/api/live/tasks/sub-codex-1")
                self.assertNotIn("CODEX_CUSTOM_RULE", sub_detail["task"]["spec"]["objective"]["summary"])
                self.assertIn("CODEX_CUSTOM_RULE", agent_prompts["worker-codex"])
                self.assertIn("Prefer pytest.", agent_prompts["worker-codex"])

                # 3. Simulate FAILED_EXECUTOR on sub-codex-1 and retry via Live retry endpoint
                with app.state.storage.transaction() as conn:
                    conn.execute(
                        "UPDATE tasks SET status = 'FAILED_EXECUTOR', attempt_no = 1, max_retries = 1 WHERE task_id = ?",
                        ("sub-codex-1",),
                    )
                retried = _http_json(
                    f"{base_url}/api/live/tasks/sub-codex-1/retry",
                    method="POST",
                    payload={"project_id": "dir-app", "next_target_agent": "worker-codex"},
                )
                self.assertEqual(retried["status"], "QUEUED")
                self.assertEqual(retried["new_attempt_no"], 2)
                self.assertGreaterEqual(retried["max_retries"], 2)

                # 4. Verify MCP dispatch_single_task auto-normalizes minimal LLM TaskSpec & returns structured error on policy block
                from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server

                mcp_srv = create_mcp_server(BrokerBrainClient(broker_url=base_url, token=brain_token))
                mcp_res = asyncio.run(
                    mcp_srv.call_tool(
                        "dispatch_single_task",
                        {
                            "project_id": "dir-app",
                            "run_id": run_id,
                            "task_spec": {
                                "target_agent": "worker-codex",
                                "title": "Minimal LLM delegated task",
                                "description": "Write a quick status log",
                                "scope": {"paths": ["status.log"]},
                                "verification": {"commands": ["python -c pass"]},
                                "extra_unknown_key": "ignored-cleanly",
                            },
                        },
                    )
                )
                self.assertFalse(mcp_res.is_error, msg=f"MCP dispatch failed: {mcp_res}")
                snap_res = app.state.scheduler.get_project_snapshot("dir-app", run_id=run_id)
                self.assertIn("topology_access", snap_res)
                self.assertIn("worker-codex", snap_res["topology_access"])

                # 5. Verify Directory Explorer open (dry_run + create_if_missing), Env manual probe, and Env terminal launch (dry_run)
                dir_missing = _http_json(
                    f"{base_url}/api/directories/dir-app/open-explorer",
                    method="POST",
                    payload={"dry_run": True},
                )
                self.assertFalse(dir_missing["ok"])
                self.assertFalse(dir_missing["exists"])
                dir_created = _http_json(
                    f"{base_url}/api/directories/dir-app/open-explorer",
                    method="POST",
                    payload={"create_if_missing": True, "dry_run": True},
                )
                self.assertTrue(dir_created["ok"])
                self.assertTrue((root / "repo").is_dir())

                state_env = _http_json(f"{base_url}/api/state")
                state_env["inventory"]["envs"] = [
                    {
                        "id": "env-local",
                        "kind": "env",
                        "name": "Local Box",
                        "env_type": "local",
                        "host": "localhost",
                        "port": None,
                        "os": "windows",
                        "credential_ref": "",
                        "base_prompt": "",
                    },
                    {
                        "id": "env-ssh",
                        "kind": "env",
                        "name": "Remote SSH",
                        "env_type": "ssh",
                        "host": "ops@10.0.0.8",
                        "port": 2222,
                        "os": "linux",
                        "credential_ref": "ssh-agent",
                        "base_prompt": "",
                    },
                ]
                _http_json(f"{base_url}/api/state", method="PUT", payload=state_env)

                probed_env = _http_json(f"{base_url}/api/envs/env-local/probe", method="POST")
                self.assertTrue(probed_env["probe"]["ok"])
                self.assertEqual(probed_env["probe"]["state"], "IDLE")
                self.assertEqual(probed_env["via_worker"], app.state.embedded_worker.config.node_id)

                term_res = _http_json(
                    f"{base_url}/api/envs/env-ssh/open-terminal",
                    method="POST",
                    payload={"dry_run": True},
                )
                self.assertTrue(term_res["ok"])
                self.assertIn("ssh -p 2222 ops@10.0.0.8", term_res["command"])

                # 6. Verify adapter model_hint & reasoning_effort CLI flags + Broker executor persistence
                from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
                from ma_worker.adapters.base import ExecutionInvocation
                from ma_worker.adapters.codex_adapter import CodexCliAdapter
                from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter

                dummy_inv = ExecutionInvocation(
                    task_id="t-model",
                    attempt_no=1,
                    lease_id="lease-1",
                    worktree_path=root,
                    prompt_file=root / "p.md",
                    output_summary_path=root / "s.json",
                    artifact_dir=root,
                    sandbox_mode="workspace-write",
                )
                agy_cmd = AgyCliOrSdkAdapter("a1", model_hint="gemini-4-neon-high", reasoning_effort="xhigh").build_command(
                    dummy_inv, "hi"
                )
                self.assertIn("--model", agy_cmd)
                self.assertIn("gemini-4-neon-high", agy_cmd)
                self.assertIn("--effort", agy_cmd)
                self.assertIn("xhigh", agy_cmd)

                codex_cmd = CodexCliAdapter("c1", model_hint="gpt-5.3-codex", reasoning_effort="high").build_command(
                    dummy_inv
                )
                self.assertIn("-m", codex_cmd)
                self.assertIn("gpt-5.3-codex", codex_cmd)
                self.assertIn("model_reasoning_effort=high", codex_cmd)

                cursor_cmd = CustomCliAdapter(
                    "cur1",
                    command_template="cursor-agent -p --trust --force '{prompt_file}'",
                    probe_binary="cursor-agent",
                    model_hint="claude-opus-4-6",
                    reasoning_effort="high",
                ).render_command(dummy_inv)
                self.assertIn("--model", cursor_cmd)
                self.assertIn("claude-opus-4-6[effort=high]", cursor_cmd)

                # 7. Verify provision_brain diagnostic kind & model/effort executor upsert
                pair_tok = _http_json(
                    f"{base_url}/api/live/nodes/pairing-tokens",
                    method="POST",
                    payload={"suggested_node_id": "wsl-box"},
                )["pairing_token"]
                _http_json(
                    f"{base_url}/api/v1/worker/pair",
                    method="POST",
                    payload={"pairing_token": pair_tok, "node_id": "wsl-box"},
                )
                up_ex = _http_json(
                    f"{base_url}/api/live/nodes/wsl-box/executors",
                    method="POST",
                    payload={
                        "agent_id": "brain-agy",
                        "executor_type": "agy",
                        "binary": "agy",
                        "model_hint": "gemini-4-neon-high",
                        "reasoning_effort": "high",
                    },
                )
                self.assertEqual(up_ex["executor"]["model_hint"], "gemini-4-neon-high")
                self.assertEqual(up_ex["executor"]["reasoning_effort"], "high")
                diag = _http_json(
                    f"{base_url}/api/live/nodes/wsl-box/diagnostics",
                    method="POST",
                    payload={"kind": "provision_brain", "agent_id": "brain-agy"},
                )
                self.assertEqual(diag["kind"], "provision_brain")
                self.assertEqual(diag["status"], "PENDING")

                # 8. Verify Worker-bound Env policy compilation, Worker-side `ma-env` MCP authorization & guardrails
                from ma_worker.env_mcp import create_env_mcp_server, execute_on_env_from_worker, probe_env_from_worker

                state_with_env = _http_json(f"{base_url}/api/state")
                state_with_env["inventory"]["envs"][0]["worker_node_id"] = "wsl-box"
                state_with_env["canvases"][0]["cards"].append(
                    {"entity_id": "env-local", "kind": "env", "x": 680, "y": 240, "canvas_prompt_override": ""}
                )
                state_with_env["canvases"][0]["edges"].append(
                    {
                        "id": "e-env-1",
                        "source": "worker-codex",
                        "target": "env-local",
                        "direction": "directed",
                        "permission": "inspect-only",
                        "note": "只读巡检",
                    }
                )
                _http_json(f"{base_url}/api/state", method="PUT", payload=state_with_env)
                _http_json(
                    f"{base_url}/api/policy/publish",
                    method="POST",
                    payload={"canvas_id": state_with_env["canvases"][0]["id"]},
                )

                rt_cfg = app.state.scheduler.get_worker_runtime_config("wsl-box")
                self.assertIn("env-local", rt_cfg["env_policy"]["envs"])

                pol_file = root / "env_policy.json"
                pol_file.write_text(
                    json.dumps(
                        {
                            "node_id": "wsl-box",
                            "envs": rt_cfg["env_policy"]["envs"],
                            "agent_envs": {
                                "worker-codex": [{**rt_cfg["env_policy"]["envs"]["env-local"], "permission": "inspect-only"}],
                                "brain-agy": [],
                            },
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                env_mcp = create_env_mcp_server(pol_file)
                listed_codex = asyncio.run(env_mcp.call_tool("list_authorized_envs", {"agent_id": "worker-codex"}))
                self.assertFalse(listed_codex.is_error)
                self.assertIn("env-local", str(listed_codex))

                listed_brain = asyncio.run(env_mcp.call_tool("list_authorized_envs", {"agent_id": "brain-agy"}))
                self.assertNotIn("env-local", str(listed_brain))

                # inspect-only blocks destructive/write commands, allows safe read-only echo
                blocked = execute_on_env_from_worker(
                    rt_cfg["env_policy"]["envs"]["env-local"], "rm -rf /tmp/foo", permission="inspect-only"
                )
                self.assertFalse(blocked["ok"])
                self.assertIn("inspect-only", blocked["error"])

                ok_exec = execute_on_env_from_worker(
                    rt_cfg["env_policy"]["envs"]["env-local"], "echo ENV_MCP_OK", permission="inspect-only"
                )
                self.assertTrue(ok_exec["ok"])
                self.assertIn("ENV_MCP_OK", ok_exec["stdout"])

                local_dial = probe_env_from_worker(rt_cfg["env_policy"]["envs"]["env-local"])
                self.assertTrue(local_dial["ok"])

                # The legacy empty binding routes from ma-env through the Broker to the embedded Worker.
                state_broker_env = _http_json(f"{base_url}/api/state")
                state_broker_env["inventory"]["envs"][0]["worker_node_id"] = ""
                _http_json(f"{base_url}/api/state", method="PUT", payload=state_broker_env)
                broker_pol_file = root / "env_policy_broker_routed.json"
                broker_pol_file.write_text(
                    json.dumps(
                        {
                            "node_id": "wsl-box",
                            "broker_url": base_url,
                            "envs": {"env-local": {**rt_cfg["env_policy"]["envs"]["env-local"], "worker_node_id": ""}},
                            "agent_envs": {
                                "worker-codex": [{**rt_cfg["env_policy"]["envs"]["env-local"], "worker_node_id": "", "permission": "inspect-only"}],
                                "brain-agy": [],
                            },
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                routed_mcp = create_env_mcp_server(broker_pol_file)
                routed_exec = asyncio.run(
                    routed_mcp.call_tool(
                        "exec_on_env",
                        {"env_id": "env-local", "command": "echo VIA_BROKER_GATEWAY", "agent_id": "worker-codex"},
                    )
                )
                self.assertFalse(routed_exec.is_error)
                self.assertIn("VIA_BROKER_GATEWAY", str(routed_exec))
                self.assertEqual(routed_exec.structured_content["executed_via"], app.state.embedded_worker.config.node_id)

                # Verify Codex MCP TOML upsert writes headless `default_tools_approval_mode = "approve"` without clobbering siblings
                from ma_worker.adapters.base import ExecutionInvocation
                from ma_worker.adapters.codex_adapter import CodexCliAdapter
                from ma_worker.daemon import WorkerDaemon

                codex_toml = root / "codex_config.toml"
                WorkerDaemon._upsert_codex_mcp_server(
                    "ma-env",
                    "/usr/bin/python3",
                    ["-m", "ma_worker.env_mcp", "--policy-file", "/tmp/env_policy.json"],
                    env_vars=["MA_AGENT_ID", "PATH"],
                    cfg_path=codex_toml,
                )
                WorkerDaemon._upsert_codex_mcp_server(
                    "ma-broker",
                    "/usr/bin/python3",
                    ["-m", "ma_brain.mcp_server", "--broker-url", base_url, "--transport", "stdio"],
                    env={"NO_PROXY": "127.0.0.1,localhost"},
                    env_vars=["MA_AGENT_ID"],
                    cfg_path=codex_toml,
                )
                toml_txt = codex_toml.read_text(encoding="utf-8")
                self.assertIn("[mcp_servers.ma-env]", toml_txt)
                self.assertIn("[mcp_servers.ma-broker]", toml_txt)
                self.assertGreaterEqual(toml_txt.count('default_tools_approval_mode = "approve"'), 2)

                codex_adp = CodexCliAdapter("worker-codex", codex_bin="codex")
                built_cmd = codex_adp.build_command(
                    ExecutionInvocation(
                        task_id="t-1",
                        attempt_no=1,
                        lease_id="l-1",
                        worktree_path=root / "wt",
                        prompt_file=root / "art" / "prompt.md",
                        output_summary_path=root / "art" / "executor-summary.json",
                        artifact_dir=root / "art",
                        sandbox_mode="workspace-write",
                    )
                )
                self.assertNotIn("--trust", built_cmd)  # persists trust in ~/.codex/config.toml; see codex_adapter
                self.assertIn("--add-dir", built_cmd)

                # 9. U5: executors get the topology with every task; a Brain's block is written by its node
                canvas_id = _http_json(f"{base_url}/api/state")["canvases"][0]["id"]
                previews = {
                    p["agent_id"]: p
                    for p in _http_json(f"{base_url}/api/prompts/preview", method="POST", payload={"canvas_id": canvas_id})["previews"]
                }
                self.assertEqual(previews["worker-codex"]["delivery"]["kind"], "task_worktree")
                self.assertEqual(previews["brain-agy"]["delivery"]["filename"], "GEMINI.md")
                not_sent = _http_json(
                    f"{base_url}/api/prompts/sync", method="POST", payload={"canvas_id": canvas_id, "agent_ids": ["brain-agy"]},
                )
                self.assertEqual(not_sent["results"][0]["outcome"], "NOT_SENT")
                self.assertEqual(not_sent["results"][0]["reason"], "Brain working directory not set")

                brain_dir = root / "brain-home"
                brain_dir.mkdir()
                with_dir = _http_json(f"{base_url}/api/state")
                next(a for a in with_dir["inventory"]["agents"] if a["id"] == "brain-agy")["brain_dir"] = str(brain_dir)
                _http_json(f"{base_url}/api/state", method="PUT", payload=with_dir)
                sent = _http_json(
                    f"{base_url}/api/prompts/sync", method="POST", payload={"canvas_id": canvas_id, "agent_ids": ["brain-agy"]},
                )["results"][0]
                self.assertEqual((sent["outcome"], sent["node_id"]), ("SENT", "wsl-box"))
                diag = _http_json(f"{base_url}/api/live/diagnostics/{sent['diag_id']}")
                self.assertEqual(diag["kind"], "write_instructions")
                self.assertEqual(diag["payload"]["directory"], str(brain_dir))
                self.assertEqual(diag["payload"]["filename"], "GEMINI.md")
                self.assertIn("BRAIN_CUSTOM_RULE", diag["payload"]["markdown"])
                recorded = next(a for a in _http_json(f"{base_url}/api/state")["inventory"]["agents"] if a["id"] == "brain-agy")
                self.assertEqual(recorded["sync_state"]["last_sent"]["diag_id"], sent["diag_id"])
                self.assertFalse(
                    _http_json(f"{base_url}/api/prompts/preview", method="POST",
                               payload={"canvas_id": canvas_id, "agent_ids": ["brain-agy"]})["previews"][0]["has_changes"]
                )
                # Callers cannot pick the directory or file themselves through the generic diagnostics route.
                with self.assertRaises(HTTPError) as blocked:
                    _http_json(
                        f"{base_url}/api/live/nodes/wsl-box/diagnostics",
                        method="POST",
                        payload={"kind": "write_instructions", "payload": {"directory": "/", "filename": "AGENTS.md", "markdown": "x"}},
                    )
                self.assertEqual(blocked.exception.code, 400)

                # 10. Verify Task Drop (blocked downstream safety) & Native Session Resume (in-place + derived on ACCEPTED)
                from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter

                resume_cmd = codex_adp.build_command(
                    ExecutionInvocation(
                        task_id="t-1",
                        attempt_no=2,
                        lease_id="l-2",
                        worktree_path=root / "wt",
                        prompt_file=root / "art" / "prompt.md",
                        output_summary_path=root / "art" / "executor-summary.json",
                        artifact_dir=root / "art",
                        sandbox_mode="workspace-write",
                        resume_session_id="01a23758-8a70-74a3-85c7-cf04efa2aac6",
                        followup_prompt="Please also check Python version.",
                    )
                )
                self.assertEqual(resume_cmd[1:3], ["exec", "resume"])
                self.assertIn("--all", resume_cmd)
                self.assertIn("01a23758-8a70-74a3-85c7-cf04efa2aac6", resume_cmd)

                agy_adp = AgyCliOrSdkAdapter("brain-agy", agy_bin="agy")
                agy_resume_cmd = agy_adp.build_command(
                    ExecutionInvocation(
                        task_id="t-1",
                        attempt_no=2,
                        lease_id="l-2",
                        worktree_path=root / "wt",
                        prompt_file=root / "art" / "prompt.md",
                        output_summary_path=root / "art" / "executor-summary.json",
                        artifact_dir=root / "art",
                        sandbox_mode="workspace-write",
                    ),
                    "Follow-up question",
                    resume_session_id="conv-xyz-999",
                )
                self.assertIn("--resume", agy_resume_cmd)
                self.assertIn("conv-xyz-999", agy_resume_cmd)

                # Submit two chained tasks to test Drop keeping downstream BLOCKED_DEPS
                app.state.scheduler.submit_task_dag(
                    project_id="dir-app",
                    run_id=run_id,
                    tasks=[
                        {
                            "schema_version": "1.0",
                            "project_id": "dir-app",
                            "run_id": run_id,
                            "task_id": "drop-upstream",
                            "title": "Upstream exploratory task",
                            "task_type": "IMPLEMENT",
                            "priority": 50,
                            "target_agent": "worker-codex",
                            "sandbox_mode": "workspace-write",
                            "objective": {"summary": "Explore", "acceptance_criteria": ["Done"]},
                            "verification": {"require_clean_git_diff": False, "commands": [], "allow_empty": True},
                        },
                        {
                            "schema_version": "1.0",
                            "project_id": "dir-app",
                            "run_id": run_id,
                            "task_id": "drop-downstream",
                            "title": "Downstream dependent task",
                            "task_type": "IMPLEMENT",
                            "priority": 50,
                            "target_agent": "worker-codex",
                            "depends_on": ["drop-upstream"],
                            "sandbox_mode": "workspace-write",
                            "objective": {"summary": "Build on upstream", "acceptance_criteria": ["Done"]},
                            "verification": {"require_clean_git_diff": False, "commands": [], "allow_empty": True},
                        },
                    ],
                )
                with app.state.storage.transaction() as conn:
                    conn.execute("UPDATE tasks SET status = 'IN_REVIEW' WHERE task_id = 'drop-upstream'")

                dropped_res = _http_json(
                    f"{base_url}/api/live/tasks/drop-upstream/drop",
                    method="POST",
                    payload={"project_id": "dir-app", "reason": "Abandoned prototype"},
                )
                self.assertTrue(dropped_res["dropped"])
                self.assertEqual(dropped_res["status"], "DROPPED")
                self.assertIn("drop-downstream", dropped_res["blocked_dependents"])
                down_row = app.state.storage.query_one("SELECT status FROM tasks WHERE task_id = 'drop-downstream'")
                self.assertEqual(down_row["status"], "BLOCKED_DEPS")

                # Seed a prior attempt report with session_id & pushed branch on sub-codex-1 (IN_REVIEW), then call /continue
                fake_report = {
                    "agent_id": "worker-codex",
                    "session_id": "thread-codex-777",
                    "status": "SUCCESS",
                    "summary": "Initial hello.py written.",
                    "git": {"branch": "agent/dir-app/sub-codex-1/worker-codex-a2", "pushed": True},
                }
                with app.state.storage.transaction() as conn:
                    conn.execute("UPDATE tasks SET status = 'IN_REVIEW', attempt_no = 2 WHERE task_id = 'sub-codex-1'")
                    conn.execute(
                        """
                        INSERT INTO attempts (attempt_id, task_id, project_id, run_id, attempt_no, agent_id, lease_id, status, started_at, finished_at, report_json)
                        VALUES ('att-sub-2', 'sub-codex-1', 'dir-app', ?, 2, 'worker-codex', 'lease-2', 'SUCCEEDED', '2026-12-03T00:00:00Z', '2026-12-03T00:01:00Z', ?)
                        """,
                        (run_id, json.dumps(fake_report)),
                    )

                cont_inplace = _http_json(
                    f"{base_url}/api/live/tasks/sub-codex-1/continue",
                    method="POST",
                    payload={"project_id": "dir-app", "message": "Also add docstring to hello.py"},
                )
                self.assertEqual(cont_inplace["mode"], "in_place_resume")
                self.assertEqual(cont_inplace["resumed_session_id"], "thread-codex-777")
                self.assertEqual(cont_inplace["resumed_branch"], "agent/dir-app/sub-codex-1/worker-codex-a2")
                cont_detail = _http_json(f"{base_url}/api/live/tasks/sub-codex-1")
                cpack = cont_detail["task"]["spec"]["context_pack"]
                self.assertEqual(cpack["resume_session_id"], "thread-codex-777")
                self.assertEqual(cpack["followup_prompt"], "Also add docstring to hello.py")

                # Now mark sub-codex-1 as ACCEPTED -> /continue must derive a new child task instead of mutating accepted task!
                with app.state.storage.transaction() as conn:
                    conn.execute("UPDATE tasks SET status = 'ACCEPTED' WHERE task_id = 'sub-codex-1'")
                cont_derived = _http_json(
                    f"{base_url}/api/live/tasks/sub-codex-1/continue",
                    method="POST",
                    payload={"project_id": "dir-app", "message": "Add CLI entry point next"},
                )
                self.assertEqual(cont_derived["mode"], "derived_new_task")
                self.assertEqual(cont_derived["parent_task_id"], "sub-codex-1")
                self.assertNotEqual(cont_derived["task_id"], "sub-codex-1")
                self.assertEqual(cont_derived["resumed_session_id"], "thread-codex-777")
                parent_after = app.state.storage.query_one("SELECT status FROM tasks WHERE task_id = 'sub-codex-1'")
                self.assertEqual(parent_after["status"], "ACCEPTED")
            finally:
                uv_server.should_exit = True
                thread.join(timeout=5)
                app.state.storage.close()


if __name__ == "__main__":
    unittest.main()
