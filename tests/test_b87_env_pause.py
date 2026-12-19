"""Startup diagnostics and executor recovery policy."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from helpers import make_report
from test_invariants import PID, WORKER, InvariantTestCase

from ma_broker.scheduling.common import ACTIONABLE_EVENT_TYPES
from ma_brain.handoff_policy import compact_event
from ma_core.config import WorkerConfig
from ma_git.worktree_manager import HygieneResult
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.base import startup_environment_failure
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.workspace_git import PreparedWorktree


@pytest.mark.parametrize(
    "executor, diagnostic, exit_code, category",
    [
        ("Codex", "ERROR: The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account.",
         1, "executor_config"),
        ("Codex", "error: unknown model: gpt-6.3-astra", 1, "executor_config"),
        ("Codex", 'unexpected status 400 Bad Request: {"detail":"Unknown model: gpt-6.3-astra"}, url: ...',
         1, "executor_config"),
        ("Codex", "Error: Unsupported model: gpt-6.3-astra", 1, "executor_config"),
        ("Codex", "Not logged in", 1, "login"),
        ("Codex", "Authentication required", 1, "login"),
        ("Codex", r"No Python at 'C:\Users\worker\AppData\Local\Programs\Python\Python312\python.exe'",
         103, "executor_config"),
        ("Claude Code", "Invalid model: claude-invalid", 1, "executor_config"),
        ("Claude Code", "There's an issue with the selected model (claude-invalid).", 1, "executor_config"),
        ("Claude Code", "Not logged in · Please run /login", 1, "login"),
        ("AGY CLI", "You are not signed in. Please run agy auth login.", 1, "login"),
        ("Codex", "Error: status code: 401", 1, None),
        ("Codex", "Failed to connect", 1, None),
        ("Codex", "Build failed: unknown model type in source file", 1, None),
        ("Codex", "Error: unexpected failure", 103, None),
        ("Claude Code", "Not logged in · Please run /login", 0, None),
        ("AGY CLI", "Ordinary compiler error", 1, None),
    ],
)
def test_cli_startup_diagnostics(executor, diagnostic, exit_code, category):
    failure = startup_environment_failure(executor, diagnostic, exit_code)
    if category is None:
        assert failure is None
    else:
        assert failure["deterministic"] is True
        assert failure["category"] == category
        assert len(failure["detail"].splitlines()) == 1


class ExecutorPauseTests(InvariantTestCase):
    def test_deterministic_failure_emits_actionable_pause_and_task_decision(self) -> None:
        self.submit("initial", "queued")
        (claim,) = self.claim()
        report = make_report(claim, idempotency_key="startup", status="FAILED_ENVIRONMENT", verification_results=[])
        detail = "Codex requires CLI login."
        report["environment_failure"] = {"deterministic": True, "category": "login", "detail": detail}
        self.assertEqual(self.sched.submit_report(report)["task_status"], "NEEDS_DECISION")
        self.assertEqual(self.sched.submit_report(report)["task_status"], "NEEDS_DECISION")
        events = self.sched.list_events_since(project_id=PID)
        (paused,) = [e for e in events if e["event_type"] == "executor.paused"]
        self.assertEqual(paused["severity"], "WARN")
        self.assertEqual(paused["payload"], {
            "node_id": "node-1", "agent_id": WORKER, "task_id": "initial", "category": "login", "detail": detail,
        })
        self.assertIn("executor.paused", ACTIONABLE_EVENT_TYPES)
        self.assertEqual(compact_event(paused)["detail"], detail)
        (decision,) = [e for e in events if e["event_type"] == "task.needs_decision"]
        self.assertEqual(decision["payload"], {"reason": "environment_deterministic", "detail": detail})
        snapshot = self.sched.get_project_snapshot(PID, self.run_id)
        (queued,) = [task for task in snapshot["tasks_summary"] if task["task_id"] == "queued"]
        self.assertEqual(queued["waiting"]["reason"], f"paused: {detail}")
        self.assertEqual(self.claim(), [])

    def test_third_consecutive_environment_failure_pauses_and_success_resets_streak(self) -> None:
        self.submit("t1", "t2", "t3", "t4", "t5", "t6", "t7")
        for index, status in enumerate(["FAILED_ENVIRONMENT"] * 2 + ["SUCCESS"] + ["FAILED_ENVIRONMENT"] * 3, 1):
            (claim,) = self.claim()
            self.assertEqual(claim["task_spec"]["task_id"], f"t{index}")
            report = make_report(claim, idempotency_key=f"t{index}", status=status)
            self.sched.submit_report(report)
            self.sched.submit_report(report)

        events = self.sched.list_events_since(project_id=PID)
        (paused,) = [e for e in events if e["event_type"] == "executor.paused"]
        self.assertEqual(paused["payload"]["task_id"], "t6")
        self.assertEqual(paused["payload"]["category"], "repeated_environment_failure")
        self.assertEqual(self.task("t7")["status"], "QUEUED")
        self.assertEqual(self.claim(), [])


class WorkerStartupReportTests(InvariantTestCase):
    def test_adapters_report_only_explicit_startup_failures_as_deterministic(self) -> None:
        tool_output = {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 1}}
        cases = [
            (CodexCliAdapter, [{"type": "turn.failed", "error": {"message": "Unknown model: clippy"}}],
             1, "FAILED_ENVIRONMENT", "executor_config"),
            (CodexCliAdapter, [{"type": "item.completed", "item": {"type": "error", "message": "Not logged in"}}],
             1, "FAILED_ENVIRONMENT", "login"),
            (CodexCliAdapter, [r"No Python at 'C:\Python312\python.exe'"],
             103, "FAILED_ENVIRONMENT", "executor_config"),
            (ClaudeCodeCliAdapter, [{"type": "result", "subtype": "error_during_execution",
                                    "is_error": True, "errors": ["Invalid model: clippy"]}],
             1, "FAILED_ENVIRONMENT", "executor_config"),
            (ClaudeCodeCliAdapter, ["Not logged in · Please run /login"], 1, "FAILED_ENVIRONMENT", "login"),
            (ClaudeCodeCliAdapter, [{"type": "assistant", "error": "authentication_failed",
                                    "message": {"content": [{"type": "text", "text": "Not logged in"}]}}],
             1, "FAILED_ENVIRONMENT", "login"),
            (AgyCliOrSdkAdapter, [{"event": "error", "message": "You are not signed in."}],
             1, "FAILED_ENVIRONMENT", "login"),
            (CodexCliAdapter, [tool_output, "Unknown model: clippy"], 1, "FAILED_EXECUTOR", None),
            (CodexCliAdapter, ["status code: 401"], 1, "FAILED_ENVIRONMENT", None),
            (CodexCliAdapter, [{"type": "item.completed", "item": {"type": "error", "message": "status code: 401"}}],
             1, "FAILED_EXECUTOR", None),
            (AgyCliOrSdkAdapter, ["Ordinary compiler error"], 1, "FAILED_EXECUTOR", None),
        ]
        worktree = Path(self._tmp.name)
        hygiene = HygieneResult(
            path_policy_passed=True, path_violations=[], secret_scan_passed=True,
            secret_findings_count=0, diff_size_passed=True,
        )
        for index, (adapter_type, diagnostics, exit_code, status, category) in enumerate(cases):
            with self.subTest(adapter=adapter_type.__name__, diagnostics=diagnostics):
                task_id = f"cli-{index}"
                self.submit(task_id, sandbox_mode="read-only")
                (claim,) = self.claim()
                adapter = adapter_type(WORKER)
                daemon = WorkerDaemon(WorkerConfig(node_id="node-1", local_root=worktree / "worker"),
                                      adapters={WORKER: adapter})
                lines = [line if isinstance(line, str) else json.dumps(line) for line in diagnostics]
                stdout = AsyncMock()
                stdout.readline.side_effect = [line.encode() + b"\n" for line in lines] + [b""]
                stdin = MagicMock()
                stdin.drain = AsyncMock()
                process = SimpleNamespace(stdout=stdout, stdin=stdin, wait=AsyncMock(return_value=exit_code))
                managed = SimpleNamespace(proc=process, reap=AsyncMock())
                with (
                    patch(f"{adapter_type.__module__}.spawn_managed_process", return_value=managed),
                    patch.object(adapter, "probe", return_value=SimpleNamespace(executor_type=adapter_type.__name__)),
                    patch.object(
                        daemon.workspace, "prepare", return_value=PreparedWorktree(worktree, claim["branch"], {}),
                    ),
                    patch.object(daemon.worktree_mgr, "run_hygiene_checks", return_value=hygiene),
                    patch.object(daemon.worktree_mgr, "cleanup_worktree"),
                    patch.object(daemon, "_send_heartbeat"),
                    patch.object(daemon, "_upload_artifacts_typed", return_value=[]),
                    patch.object(daemon, "_submit_report_with_spool", return_value={}),
                    patch.object(daemon, "_queue_account_probe"),
                ):
                    report = asyncio.run(daemon.process_claimed_task(claim))["report"]
                self.assertEqual(report["status"], status)
                self.assertEqual(report["verification_results"], [])
                self.assertEqual(adapter.current_load, 0)
                if category:
                    self.assertEqual(report["environment_failure"], {
                        "deterministic": True, "category": category, "detail": report["summary"],
                    })
                else:
                    self.assertNotIn("environment_failure", report)
                self.sched.cancel_task(project_id=PID, task_id=task_id)
