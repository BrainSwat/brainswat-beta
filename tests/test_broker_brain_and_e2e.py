"""End-to-end tests for Broker DAG, Lease Reaper, Circuit Breaker, MCP, Handoff, WorkerDaemon & Studio."""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import uvicorn

from helpers import make_report, sample_studio_state
from helpers import sample_project_cfg as _sample_project_cfg
from helpers import sample_task as _sample_task

from ma_brain.event_driver import DEFAULT_ALLOWED_TOOLS, ApiKeyRequiredError, EventDriver
from ma_brain.handoff_policy import build_compact_snapshot, evaluate_low_risk_auto_merge
from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_broker.notifier import WebhookNotifier
from ma_broker.scheduler import BrokerScheduler, PolicyViolationError, StateConflictError
from ma_broker.server import create_broker_app
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon
from ma_studio.policy_compiler import compile_topology_policy


class BrokerStateAndBrainTests(unittest.TestCase):
    def test_topology_policy_blocks_unauthorized_write_and_circuit_breaker_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BrokerConfig(data_dir=Path(tmp) / "broker", allow_loopback_dev=True)
            storage = BrokerStorage(cfg.db_path)
            sched = BrokerScheduler(storage, cfg)
            sched.register_project(_sample_project_cfg("pol"))

            # Publish a read-only policy for local-codex-ro
            sched.set_topology_policy(
                "pol",
                {
                    "project_id": "pol",
                    "agent_access": {
                        "local-codex-ro": {
                            "allowed_dispatchers": ["remote-claude"],
                            "directory_permission": "read-only",
                        }
                    },
                },
            )
            run = sched.create_or_update_run(project_id="pol", goal="Test policy")

            # Dispatching workspace-write task to read-only agent must raise PolicyViolationError
            bad_spec = _sample_task(
                project_id="pol",
                run_id=run["run_id"],
                task_id="t-bad",
                title="Write forbidden",
                target_agent="local-codex-ro",
                sandbox_mode="workspace-write",
            )
            with self.assertRaises(PolicyViolationError):
                sched.submit_task_dag(project_id="pol", run_id=run["run_id"], tasks=[bad_spec])

            # Read-only spec succeeds and claims cleanly
            ro_spec = _sample_task(
                project_id="pol",
                run_id=run["run_id"],
                task_id="t-ro",
                title="Inspect code",
                target_agent="local-codex-ro",
                sandbox_mode="read-only",
            )
            sched.submit_task_dag(project_id="pol", run_id=run["run_id"], tasks=[ro_spec])
            claimed = sched.claim_tasks(node_id="n1", executor_ids=["local-codex-ro"], max_items=1)
            self.assertEqual(len(claimed), 1)
            lease_id = claimed[0]["lease_id"]

            # Let the lease go silent while the node still heartbeats, then reject its late report.
            sched.register_worker({
                "schema_version": "1.0", "node_id": "n1", "host_os": "linux",
                "reported_at": utc_now_iso(), "executors": [], "active_lease_ids": [lease_id],
            })
            with storage.transaction() as conn:
                conn.execute("UPDATE leases SET expires_at = ? WHERE lease_id = ?", (time.time() - 1, lease_id))
            reaped = sched.reap_expired_leases()
            self.assertEqual(len(reaped), 1)
            with self.assertRaises(StateConflictError):
                sched.submit_report(
                    {
                        "schema_version": "1.0",
                        "idempotency_key": "late-zombie-1",
                        "project_id": "pol",
                        "run_id": run["run_id"],
                        "task_id": "t-ro",
                        "attempt_no": 1,
                        "lease_id": lease_id,
                        "agent_id": "local-codex-ro",
                        "status": "SUCCESS",
                        "started_at": "2026-12-02T00:00:00Z",
                        "finished_at": "2026-12-02T00:01:00Z",
                        "git": {
                            "base_commit": "HEAD",
                            "branch": "agent/pol/t-ro/local-codex-ro-a1",
                            "head_commit": "HEAD",
                            "pushed": False,
                            "changed_files": [],
                            "diff_stats": {"files_changed": 0, "total_additions": 0, "total_deletions": 0},
                        },
                        "verification_results": [],
                        "hygiene_checks": {
                            "path_policy_passed": True,
                            "secret_scan_passed": True,
                            "diff_size_passed": True,
                        },
                        "summary": "Zombie report",
                    }
                )

            # The expired lease and a failed verification together reach the threshold of 2.
            c2 = sched.claim_tasks(node_id="n1", executor_ids=["local-codex-ro"], max_items=1)
            self.assertEqual(len(c2), 1)
            sched.submit_report(
                {
                    "schema_version": "1.0",
                    "idempotency_key": "fail-idem-1",
                    "project_id": "pol",
                    "run_id": run["run_id"],
                    "task_id": "t-ro",
                    "attempt_no": c2[0]["attempt_no"],
                    "lease_id": c2[0]["lease_id"],
                    "agent_id": "local-codex-ro",
                    "status": "FAILED_VERIFICATION",
                    "started_at": "2026-12-02T00:00:00Z",
                    "finished_at": "2026-12-02T00:01:00Z",
                    "git": {
                        "base_commit": "HEAD",
                        "branch": "agent/pol/t-ro/local-codex-ro-a2",
                        "head_commit": "HEAD",
                        "pushed": False,
                        "changed_files": [],
                        "diff_stats": {"files_changed": 0, "total_additions": 0, "total_deletions": 0},
                    },
                    "verification_results": [
                        {
                            "name": "check",
                            "cmd": "exit 1",
                            "required": True,
                            "passed": False,
                            "exit_code": 1,
                            "duration_ms": 10,
                            "output_tail": "failed",
                        }
                    ],
                    "hygiene_checks": {
                        "path_policy_passed": True,
                        "secret_scan_passed": True,
                        "diff_size_passed": True,
                    },
                    "summary": "Failed check",
                }
            )

            proj_after = sched.get_project("pol")
            self.assertEqual(proj_after["circuit_state"], "OPEN")
            # Resume restores CLOSED
            sched.resume_run(project_id="pol", run_id=run["run_id"], note="Fixed env")
            self.assertEqual(sched.get_project("pol")["circuit_state"], "CLOSED")
            storage.close()

    def test_mcp_tools_handoff_policy_and_event_driver_gating(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = BrokerConfig(data_dir=Path(tmp) / "broker", allow_loopback_dev=True)
                storage = BrokerStorage(cfg.db_path)
                try:
                    sched = BrokerScheduler(storage, cfg)
                    sched.register_project(_sample_project_cfg("mcpdemo"))

                    mcp = create_mcp_server(BrokerBrainClient(scheduler=sched))
                    tools = await mcp.list_tools()
                    self.assertEqual(len(tools), 20)
                    self.assertIn("get_capacity", {tool.name for tool in tools})

                    snap = await mcp.call_tool("get_project_snapshot", {"project_id": "mcpdemo"})
                    self.assertFalse(snap.is_error)

                    # Test low-risk auto-merge gate
                    low_risk = evaluate_low_risk_auto_merge(
                        run={"auto_merge_low_risk": True},
                        task_spec={"task_type": "BUGFIX"},
                        report={
                            "status": "SUCCESS",
                            "hygiene_checks": {"path_policy_passed": True, "secret_scan_passed": True, "diff_size_passed": True},
                            "verification_results": [{"name": "pytest", "required": True, "passed": True}],
                            "git": {"diff_stats": {"total_additions": 10, "total_deletions": 2}, "changed_files": [{"path": "src/a.py"}]},
                        },
                    )
                    self.assertTrue(low_risk.eligible)
                    high_risk = evaluate_low_risk_auto_merge(
                        run={"auto_merge_low_risk": True},
                        task_spec={"task_type": "BUGFIX"},
                        report={
                            "status": "SUCCESS",
                            "hygiene_checks": {"path_policy_passed": True, "secret_scan_passed": True, "diff_size_passed": True},
                            "verification_results": [{"name": "pytest", "required": True, "passed": True}],
                            "git": {"diff_stats": {"total_additions": 5, "total_deletions": 0}, "changed_files": [{"path": "schemas/task-spec.schema.json"}]},
                        },
                    )
                    self.assertFalse(high_risk.eligible)
                    nested = evaluate_low_risk_auto_merge(
                        run={"auto_merge_low_risk": True},
                        task_spec={"task_type": "BUGFIX"},
                        report={
                            "status": "SUCCESS",
                            "hygiene_checks": {"path_policy_passed": True, "secret_scan_passed": True, "diff_size_passed": True},
                            "verification_results": [{"name": "pytest", "required": True, "passed": True}],
                            "git": {"diff_stats": {"total_additions": 5, "total_deletions": 0},
                                    "changed_files": [{"path": "src/ma_core/schemas/task-spec.schema.json"}]},
                        },
                    )
                    self.assertFalse(nested.eligible)

                    # Mode A blocks EventDriver auto-spawn by default
                    drv_mode_a = EventDriver(brain_mode="mode_a_interactive")
                    with self.assertRaises(ApiKeyRequiredError):
                        await drv_mode_a.handle_event(
                            {"project_id": "mcpdemo", "event_type": "task.submitted", "severity": "INFO", "summary": "x"},
                            lambda pid: asyncio.sleep(0, result={}),
                        )

                    # Optional API EventDriver coalesces & passes scoped --allowedTools
                    invocations: list[list[str]] = []

                    async def mock_claude(cmd: list[str], prompt: str) -> tuple[int, str, str]:
                        invocations.append(cmd)
                        return 0, "done", ""

                    drv_api = EventDriver(brain_mode="api_event_driver", debounce_sec=0.05, runner=mock_claude)
                    self.assertIn("mcp__ma-broker__*", DEFAULT_ALLOWED_TOOLS)
                    self.assertNotIn("--dangerously-skip-permissions", drv_api.build_command())

                    async def fetch_snap(pid: str) -> dict:
                        return sched.get_project_snapshot(pid)

                    await asyncio.gather(
                        drv_api.handle_event(
                            {"project_id": "mcpdemo", "event_type": "task.submitted", "severity": "INFO", "summary": "a"},
                            fetch_snap,
                            allow_mock_for_test=True,
                        ),
                        drv_api.handle_event(
                            {"project_id": "mcpdemo", "event_type": "task.submitted", "severity": "INFO", "summary": "b"},
                            fetch_snap,
                            allow_mock_for_test=True,
                        ),
                    )
                    self.assertEqual(len(invocations), 1)
                finally:
                    storage.close()

        asyncio.run(_run())

    def test_mcp_retry_task_requeues_exhausted_task(self) -> None:
        async def _run(use_http: bool) -> None:
            with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                cfg = BrokerConfig(data_dir=Path(tmp) / "broker", allow_loopback_dev=True)
                storage = BrokerStorage(cfg.db_path)
                try:
                    sched = BrokerScheduler(storage, cfg)
                    project_id = "retrydemo"
                    task_id = "t-retry"
                    sched.register_project(_sample_project_cfg(project_id, max_retries_per_task=1))
                    run_id = sched.create_or_update_run(project_id=project_id, goal="Retry exhausted task")["run_id"]
                    spec = _sample_task(project_id=project_id, run_id=run_id, task_id=task_id, title="Retry task")
                    sched.submit_task_dag(project_id=project_id, run_id=run_id, tasks=[spec])

                    if use_http:
                        app = create_broker_app(cfg, storage=storage, scheduler=sched)
                        transport = httpx.ASGITransport(app=app)
                        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                            conflict = await client.post(
                                f"/api/v1/brain/tasks/{task_id}/retry", json={"project_id": project_id},
                            )
                            self.assertEqual(conflict.status_code, 409)
                            self.assertIn("QUEUED", conflict.json()["detail"])
                        stack.enter_context(patch(
                            "ma_brain.mcp_server.httpx.AsyncClient",
                            side_effect=partial(httpx.AsyncClient, transport=transport),
                        ))
                    (claim,) = sched.claim_tasks(node_id="n1", executor_ids=[spec["target_agent"]])
                    mcp = create_mcp_server(BrokerBrainClient(scheduler=None if use_http else sched))
                    args = {"project_id": project_id, "task_id": task_id}
                    rejected = await mcp.call_tool("retry_task", args)
                    self.assertFalse(rejected.is_error)
                    self.assertEqual(
                        rejected.structured_content,
                        {"error": f"Task '{task_id}' cannot be retried while in status 'LEASED'"},
                    )

                    report = make_report(
                        claim, idempotency_key="retry-exhausted", status="FAILED_VERIFICATION", verification_results=[]
                    )
                    self.assertEqual(sched.submit_report(report)["task_status"], "FAILED_EXHAUSTED")

                    result = await mcp.call_tool(
                        "retry_task", {
                            **args, "next_target_agent": "local-mock-2", "note": "Environment fixed",
                            "resume_from_attempt": claim["attempt_no"],
                        },
                    )
                    next_attempt = claim["attempt_no"] + 1
                    self.assertFalse(result.is_error)
                    self.assertEqual(
                        result.structured_content,
                        {
                            "task_id": task_id,
                            "new_attempt_no": next_attempt,
                            "max_retries": next_attempt,
                            "status": "QUEUED",
                            "target_agent": "local-mock-2",
                            # B163: reassigned, so a new session; the code continues the named attempt's branch.
                            "start": {
                                "session": "new", "code": "branch", "branch": claim["branch"],
                                "commit": "HEAD", "files": 0,
                            },
                        },
                    )
                    task = storage.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
                    self.assertEqual(task["status"], "QUEUED")
                    self.assertEqual(task["attempt_no"], next_attempt)
                    context = storage.loads(task["spec_json"])["context_pack"]
                    self.assertEqual(context["resume_from_branch"], claim["branch"])
                    self.assertIn("Environment fixed", context["previous_attempt_feedback"])
                    self.assertIn(report["summary"], context["previous_attempt_feedback"])
                finally:
                    storage.close()

        for use_http in (False, True):
            with self.subTest(use_http=use_http):
                asyncio.run(_run(use_http))

    def test_webhook_notifier_mocked(self) -> None:
        async def _run() -> None:
            sent_urls: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                sent_urls.append(str(request.url))
                return httpx.Response(200, json={"ok": True})

            transport = httpx.MockTransport(handler)
            notifier = WebhookNotifier(transport=transport)
            import os

            os.environ["MA_TEST_HOOK_URL"] = "https://hook.local/ding"
            os.environ["MA_TEST_HOOK_SEC"] = "sec123"
            try:
                res = await notifier.deliver_event(
                    {
                        "notifications": {
                            "webhooks": [
                                {
                                    "id": "ding",
                                    "provider": "dingtalk",
                                    "url_env": "MA_TEST_HOOK_URL",
                                    "secret_env": "MA_TEST_HOOK_SEC",
                                    "events": ["run.paused_circuit_open"],
                                }
                            ]
                        }
                    },
                    {
                        "schema_version": "1.0",
                        "event_id": "evt-1",
                        "occurred_at": "2026-12-02T00:00:00Z",
                        "event_type": "run.paused_circuit_open",
                        "severity": "CRITICAL",
                        "project_id": "p1",
                        "actor": {"kind": "broker", "id": "b1"},
                        "summary": "Tripped",
                        "payload": {},
                    },
                )
                self.assertTrue(res[0]["delivered"])
            finally:
                os.environ.pop("MA_TEST_HOOK_URL", None)
                os.environ.pop("MA_TEST_HOOK_SEC", None)

        asyncio.run(_run())

    def test_studio_topology_policy_compiler(self) -> None:
        state = sample_studio_state()
        policy = compile_topology_policy(state, "canvas-main")
        self.assertEqual(policy["project_id"], "multi-agent")
        self.assertEqual(policy["agent_access"]["local-codex"]["directory_permission"], "worktree-rw")
        self.assertIn("remote-claude", policy["agent_access"]["local-codex"]["allowed_dispatchers"])


@pytest.mark.slow
class FullEndToEndLoopTests(unittest.TestCase):
    def test_full_e2e_broker_git_worker_harness_fast_fix_and_mcp_merge(self) -> None:
        """Full end-to-end test over real localhost HTTP + Git Smart HTTP + MockAdapter + Harness + MCP."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            b_cfg = BrokerConfig(
                host="127.0.0.1",
                port=0,
                data_dir=tmp_path / "broker",
                worker_token_ref="literal:tok-worker",
                hmac_secret_ref="literal:hmac-sec",
                dashboard_token_ref="literal:tok-dash",
                allow_loopback_dev=True,
            )
            storage = BrokerStorage(b_cfg.db_path)
            sched = BrokerScheduler(storage, b_cfg)
            sched.register_project(_sample_project_cfg("e2e"))

            app = create_broker_app(b_cfg, storage=storage, scheduler=sched)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()

            uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
            server = uvicorn.Server(uv_cfg)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            for _ in range(60):
                if server.started:
                    break
                time.sleep(0.05)

            async def _e2e_flow() -> None:
                broker_url = f"http://127.0.0.1:{port}"
                w_cfg = WorkerConfig(
                    node_id="win-e2e-01",
                    broker_url=broker_url,
                    local_root=tmp_path / "local_ma",
                    worker_token_ref="literal:tok-worker",
                    hmac_secret_ref="literal:hmac-sec",
                    allow_loopback_dev=True,
                    heartbeat_interval_sec=5.0,
                )
                daemon = WorkerDaemon(
                    w_cfg,
                    adapters={"local-mock-1": MockAdapter("local-mock-1", max_concurrency=2)},
                )
                daemon.verify_network_baseline()
                await daemon.register_node()

                # Brain (MCP) creates Run and 2-task DAG: t1 triggers [MOCK_FIX_ROUND] fast-fix, t2 depends on t1
                mcp = create_mcp_server(BrokerBrainClient(broker_url=broker_url))
                run_res = await mcp.call_tool(
                    "create_or_update_run",
                    {"project_id": "e2e", "title": "E2E Flow", "goal": "Verify end-to-end orchestration"},
                )
                run_id = json.loads(run_res.content[0].text)["run_id"]

                t1_spec = _sample_task(
                    project_id="e2e",
                    run_id=run_id,
                    task_id="t-01",
                    title="[MOCK_FIX_ROUND] Build calculator",
                    verify_cmd=f'"{sys.executable}" -m pytest -q test_t_01.py',
                )
                t2_spec = _sample_task(
                    project_id="e2e",
                    run_id=run_id,
                    task_id="t-02",
                    title="Follow-up module",
                    depends_on=["t-01"],
                    verify_cmd=f'"{sys.executable}" -m pytest -q test_t_02.py',
                )
                await mcp.call_tool(
                    "submit_task_dag",
                    {"project_id": "e2e", "run_id": run_id, "tasks": [t1_spec, t2_spec]},
                )

                # Wave 1: Worker claims & executes t-01 (round 1 fails pytest -> local fast fix -> round 2 passes!)
                wave1 = await daemon.run_once()
                self.assertEqual(len(wave1), 1)
                r1 = wave1[0]["report"]
                self.assertEqual(r1["status"], "SUCCESS")
                self.assertEqual(r1["local_fix_rounds_used"], 1)
                self.assertTrue(r1["git"]["pushed"])
                self.assertGreaterEqual(len(r1["artifacts"]), 1)

                # Brain reviews & merges t-01 -> unlocks t-02
                merge1 = await mcp.call_tool(
                    "accept_and_merge_task",
                    {"project_id": "e2e", "task_id": "t-01", "review_summary": "LGTM"},
                )
                merge1_data = json.loads(merge1.content[0].text)
                self.assertTrue(merge1_data["merged"])
                self.assertEqual(merge1_data["unlocked_task_ids"], ["t-02"])

                # Wave 2: Worker executes t-02 -> Brain accepts -> Run becomes COMPLETED
                wave2 = await daemon.run_once()
                self.assertEqual(len(wave2), 1)
                self.assertEqual(wave2[0]["report"]["status"], "SUCCESS")

                merge2 = await mcp.call_tool(
                    "accept_and_merge_task",
                    {"project_id": "e2e", "task_id": "t-02", "review_summary": "LGTM"},
                )
                self.assertTrue(json.loads(merge2.content[0].text)["merged"])

                snap_res = await mcp.call_tool("get_project_snapshot", {"project_id": "e2e"})
                snap = json.loads(snap_res.content[0].text)
                self.assertEqual(snap["active_run"]["status"], "COMPLETED")

                # Verify `main` branch inside bare repo was NEVER modified (still has only initial commit)
                bare_repo = b_cfg.bare_repos_dir / "e2e.git"
                main_count = subprocess.check_output(
                    ["git", "-C", str(bare_repo), "rev-list", "--count", "refs/heads/main"],
                    text=True,
                ).strip()
                int_count = subprocess.check_output(
                    ["git", "-C", str(bare_repo), "rev-list", "--count", "refs/heads/agent/integration"],
                    text=True,
                ).strip()
                self.assertEqual(main_count, "1")
                self.assertGreater(int(int_count), 1)

            try:
                asyncio.run(_e2e_flow())
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                storage.close()


if __name__ == "__main__":
    unittest.main()
