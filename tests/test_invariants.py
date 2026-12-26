"""One focused test per architectural invariant from docs/01 §4 that the other tests leave uncovered.

(2) machine-verified gates, (3) branch cleanup touching only task branches, (5) idempotency, (6) leased execution,
(7) bounded autonomy, plus atomic claims.
Tests run against an in-process broker.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import sys
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from helpers import NO_GAPS, make_report, mock_executor, passing_result, sample_project_cfg, sample_task
from mcp.server.mcpserver.exceptions import ToolError

from ma_broker.scheduler import ACTIONABLE_EVENT_TYPES, BrokerScheduler, PolicyViolationError, StateConflictError
from ma_broker.server import create_broker_app
from ma_broker.storage import BrokerStorage
from ma_brain.handoff_policy import build_compact_snapshot, compact_event
from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.permission_levels import PERMISSION_CAPABILITY
from ma_core.schemas import SchemaValidationError
from ma_core.serve import create_unified_app
from ma_git import compose
from ma_git.git_http_gateway import init_bare_repo
from ma_git.integration_merger import MergeOutcome
from ma_git.worktree_manager import HygieneResult, WorktreeManager
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.base import ExecutionEvent, ExecutionHandle, cli_environment_reason, quota_reset_at
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import VERIFY_FIX_INTRO, WorkerDaemon
from ma_worker.harness import VerificationHarness, verification_env

PID = "inv"
WORKER = "local-mock-1"
_seed_dir: tempfile.TemporaryDirectory[str] | None = None
_seed_repo: Path | None = None
_seed_refs = 0


def _acquire_seed_repo() -> Path:
    global _seed_dir, _seed_repo, _seed_refs
    if _seed_repo is None:
        seed_dir = tempfile.TemporaryDirectory()
        try:
            seed_repo = init_bare_repo(Path(seed_dir.name), PID)
        except BaseException:
            seed_dir.cleanup()
            raise
        _seed_dir = seed_dir
        _seed_repo = seed_repo
    _seed_refs += 1
    return _seed_repo


def _release_seed_repo() -> None:
    global _seed_dir, _seed_repo, _seed_refs
    if _seed_refs == 0:
        return
    _seed_refs -= 1
    if _seed_refs == 0 and _seed_dir is not None:
        seed_dir = _seed_dir
        _seed_dir = None
        _seed_repo = None
        seed_dir.cleanup()


def setUpModule() -> None:
    _acquire_seed_repo()


def tearDownModule() -> None:
    _release_seed_repo()


class InvariantTestCase(unittest.TestCase):
    guardrails: dict = {}
    _class_seed_repo: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._class_seed_repo = _acquire_seed_repo()

        def _cleanup_seed_repo() -> None:
            cls._class_seed_repo = None
            _release_seed_repo()

        cls.addClassCleanup(_cleanup_seed_repo)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        cfg = BrokerConfig(data_dir=Path(self._tmp.name) / "broker", allow_loopback_dev=True)
        self.storage = BrokerStorage(cfg.db_path)
        self.addCleanup(self.storage.close)
        self.sched = BrokerScheduler(self.storage, cfg)
        seed_repo = self._class_seed_repo
        if seed_repo is None:
            seed_repo = _acquire_seed_repo()
            self.addCleanup(_release_seed_repo)
        shutil.copytree(seed_repo, cfg.bare_repos_dir / seed_repo.name)
        self.sched.register_project(sample_project_cfg(PID, **self.guardrails), seed_repo=False)
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="invariants")["run_id"]

    def submit(self, *task_ids: str, run_id: str | None = None, verify_shell: bool = False, **kw) -> dict:
        rid = run_id or self.run_id
        specs = [sample_task(project_id=PID, run_id=rid, task_id=t, title=f"Task {t}", **kw) for t in task_ids]
        if verify_shell:
            for spec in specs:
                spec["verification"]["commands"][0]["shell"] = True
        return self.sched.submit_task_dag(project_id=PID, run_id=rid, tasks=specs)

    def claim(self, n: int = 1) -> list[dict]:
        return self.sched.claim_tasks(node_id="node-1", executor_ids=[WORKER], max_items=n)

    def register(self, **fields) -> None:
        self.sched.register_worker({
            "schema_version": "1.0", "node_id": "node-1", "host_os": "linux",
            "reported_at": utc_now_iso(), "executors": [mock_executor(WORKER)], **fields,
        })

    def expire_lease(self, claim: dict) -> None:
        with self.storage.transaction() as conn:
            conn.execute("UPDATE leases SET expires_at = ? WHERE lease_id = ?", (time.time() - 1, claim["lease_id"]))

    def task(self, task_id: str) -> dict:
        row = self.storage.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        assert row is not None
        return row


class MachineVerifiedGateTests(InvariantTestCase):
    """(2) An executor saying SUCCESS is not enough: the required verification must have really passed."""

    def test_first_failing_line_cannot_be_hidden_by_a_last_passing_line(self) -> None:
        command = "python -c \"raise SystemExit(1)\"\npython -c \"raise SystemExit(0)\""
        with self.assertRaisesRegex(ValueError, r"Task 't1' check 'unit-tests'.*Split lines into separate entries"):
            self.submit("t1", verify_cmd=command, verify_shell=True)
        self.assertIsNone(self.storage.query_one("SELECT 1 FROM tasks WHERE task_id = 't1'"))
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], 0)

    def test_success_report_missing_required_verification_is_not_reviewable(self) -> None:
        self.submit("t1")
        (c,) = self.claim()
        resp = self.sched.submit_report(make_report(c, idempotency_key="k1", verification_results=[]))
        self.assertNotEqual(resp["task_status"], "IN_REVIEW", "a required command that never ran cannot pass")
        self.assertNotEqual(self.task("t1")["status"], "IN_REVIEW")

    def test_passed_flag_contradicting_nonzero_exit_code_fails_the_gate(self) -> None:
        self.submit("t1")
        (c,) = self.claim()
        forged = {**passing_result(), "passed": True, "exit_code": 1}
        resp = self.sched.submit_report(make_report(c, idempotency_key="k1", verification_results=[forged]))
        self.assertNotEqual(resp["task_status"], "IN_REVIEW")

    def test_genuinely_passing_report_reaches_review(self) -> None:
        self.submit("t1")
        (c,) = self.claim()
        resp = self.sched.submit_report(make_report(c, idempotency_key="k1"))
        self.assertEqual(resp["task_status"], "IN_REVIEW")

    def test_only_tasks_in_review_can_be_accepted(self) -> None:
        # Attempt 1 fails verification (its branch exists); accepting now would merge failing code.
        self.submit("t1")
        (c,) = self.claim()
        failing = {**passing_result(), "passed": False, "exit_code": 1}
        self.sched.submit_report(make_report(c, idempotency_key="k1", status="FAILED_VERIFICATION", verification_results=[failing]))
        self.assertEqual(self.task("t1")["status"], "QUEUED")
        with self.assertRaises(StateConflictError):
            self.sched.accept_and_merge_task(project_id=PID, task_id="t1", review_summary="LGTM")
        self.assertEqual(self.task("t1")["status"], "QUEUED")

    def test_accept_refuses_an_earlier_attempt_with_a_failed_required_check(self) -> None:
        self.submit("t1")
        (c1,) = self.claim()
        failing = {**passing_result(), "passed": True, "exit_code": 1}
        self.sched.submit_report(make_report(c1, idempotency_key="k1", status="SUCCESS", verification_results=[failing]))
        (c2,) = self.claim()
        self.sched.submit_report(make_report(c2, idempotency_key="k2"))
        self.assertEqual(self.task("t1")["status"], "IN_REVIEW")
        with self.assertRaisesRegex(StateConflictError, "required check .* failed .exit 1"):
            self.sched.accept_and_merge_task(project_id=PID, task_id="t1", attempt_no=1, review_summary="LGTM")

    def test_cross_review_only_adds_a_gate_and_never_replaces_verification(self) -> None:
        """F31: a review verdict comes from an executor too, so skipping or passing it never bypasses the Harness."""
        self.sched.set_cross_review(PID, ["**"])
        self.submit("t1")
        (c1,) = self.claim()
        failing = {**passing_result(), "passed": True, "exit_code": 1}
        report = make_report(c1, idempotency_key="k1", verification_results=[failing])
        report["git"]["changed_files"] = [{"path": "a.py", "change_type": "A", "additions": 1, "deletions": 0}]
        self.sched.submit_report(report)
        (c2,) = self.claim()
        self.sched.submit_report(make_report(c2, idempotency_key="k2"))
        with self.assertRaisesRegex(StateConflictError, "required check .* failed .exit 1"):
            self.sched.accept_and_merge_task(project_id=PID, task_id="t1", attempt_no=1, skip_cross_review=True)

    def pushed_report(self, claim: dict, key: str, **kw) -> dict:
        root = Path(self._tmp.name)
        manager = WorktreeManager(root / "repos", root / "worktrees")
        spec = claim["task_spec"]
        path, branch = manager.prepare_worktree(
            project_id=PID, remote_url=str(self.sched.config.bare_repos_dir / f"{PID}.git"),
            task_id=spec["task_id"], attempt_no=claim["attempt_no"], agent_id=WORKER, base_commit=spec["base_commit"],
        )
        (path / f"{key}.txt").write_text("change\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(wt_path=path, branch=branch, task_id=spec["task_id"], agent_id=WORKER, title=key)
        report = make_report(claim, idempotency_key=key, **kw)
        report["git"].update(head_commit=head, pushed=pushed)
        return report

    def test_zero_verification_results_without_allow_empty_cannot_pass_or_be_accepted(self) -> None:
        """B67: only optional checks configured and none ran, so nothing was machine-verified."""
        for auto_merge in (True, False):
            run_id = self.sched.create_or_update_run(project_id=PID, goal="g", auto_merge_low_risk=auto_merge)["run_id"]
            spec = sample_task(project_id=PID, run_id=run_id, task_id="t1", title="Task t1")
            spec["verification"]["commands"][0]["required"] = False
            if auto_merge:
                spec["task_id"] = "auto"
            self.sched.submit_task_dag(project_id=PID, run_id=run_id, tasks=[spec])
            (c1,) = self.claim()
            resp = self.sched.submit_report(self.pushed_report(c1, spec["task_id"], verification_results=[]))
            self.assertNotIn(resp["task_status"], ("IN_REVIEW", "ACCEPTED"), "an unverified attempt must not pass")
            self.assertIn("no verification results", "; ".join(resp["gate_failures"]))
            if auto_merge:
                self.assertNotEqual(self.task("auto")["status"], "ACCEPTED", "auto-merge must not take it either")
                self.sched.cancel_task(project_id=PID, task_id="auto")
        (c2,) = self.claim()
        self.sched.submit_report(make_report(c2, idempotency_key="t1-2"))
        self.assertEqual(self.task("t1")["status"], "IN_REVIEW")
        with self.assertRaisesRegex(StateConflictError, "no verification results"):
            self.sched.accept_and_merge_task(project_id=PID, task_id="t1", attempt_no=1, review_summary="LGTM")

    def test_explicit_allow_empty_keeps_the_zero_check_path(self) -> None:
        run_id = self.sched.create_or_update_run(project_id=PID, goal="auto", auto_merge_low_risk=True)["run_id"]
        spec = sample_task(project_id=PID, run_id=run_id, task_id="t1", title="Task t1")
        spec["verification"] = {"commands": [], "allow_empty": True}
        self.sched.submit_task_dag(project_id=PID, run_id=run_id, tasks=[spec])
        (c1,) = self.claim()
        self.assertEqual(c1["task_spec"]["verification"], {"commands": [], "allow_empty": True})
        resp = self.sched.submit_report(self.pushed_report(c1, "k1", verification_results=[]))
        self.assertNotIn("gate_failures", resp)
        self.assertEqual(self.task("t1")["status"], "ACCEPTED", "auto-merge takes the explicitly unverified task")


class NeedsDecisionTests(InvariantTestCase):
    def prepare_worktree(self, claim: dict) -> tuple[WorktreeManager, Path, str]:
        root = Path(self._tmp.name)
        manager = WorktreeManager(root / "repos", root / "worktrees")
        spec = claim["task_spec"]
        path, branch = manager.prepare_worktree(
            project_id=PID,
            remote_url=str(self.sched.config.bare_repos_dir / f"{PID}.git"),
            task_id=spec["task_id"],
            attempt_no=claim["attempt_no"],
            agent_id=WORKER,
            base_commit=spec["base_commit"],
            resume_from_branch=spec.get("context_pack", {}).get("resume_from_branch"),
        )
        return manager, path, branch

    def blocked_report(self, claim: dict) -> dict:
        return {
            **make_report(claim, idempotency_key=f"blocked-{claim['attempt_no']}", status="BLOCKED_NEEDS_DECISION"),
            "summary": "Implementation complete",
            "blockers": ["Executor sandbox denied a socket"],
        }

    def test_blocked_report_parks_task_and_emits_actionable_digest(self) -> None:
        self.submit("t1", "other")
        claims = {claim["task_spec"]["task_id"]: claim for claim in self.claim(2)}
        claim = claims["t1"]
        with self.storage.transaction() as conn:
            conn.execute("UPDATE runs SET consecutive_failures = 1 WHERE run_id = ?", (self.run_id,))
            conn.execute("UPDATE projects SET consecutive_failures = 1 WHERE project_id = ?", (PID,))
        report = self.blocked_report(claim)
        with patch.object(self.sched, "_notify_workers_of_queued") as notify:
            response = self.sched.submit_report(report)
            self.assertEqual(self.sched.submit_report(report), response)
            notify.assert_not_called()
        self.assertEqual(response["task_status"], "NEEDS_DECISION")
        self.assertEqual(self.task("t1")["attempt_no"], claim["attempt_no"])
        self.assertIsNone(self.task("t1")["current_lease_id"])
        lease = self.storage.query_one("SELECT status FROM leases WHERE lease_id = ?", (claim["lease_id"],))
        attempt = self.storage.query_one("SELECT status, finished_at FROM attempts WHERE lease_id = ?", (claim["lease_id"],))
        self.assertEqual(lease["status"], "COMPLETED")
        self.assertEqual(attempt["status"], report["status"])
        self.assertIsNotNone(attempt["finished_at"])
        self.assertEqual(self.sched.get_run(self.run_id)["consecutive_failures"], 1)
        self.assertEqual(self.sched.get_project(PID)["consecutive_failures"], 1)
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "CLOSED")

        events, _ = self.sched.scan_events(project_id=PID, after_seq=0)
        (event,) = [compact_event(evt) for evt in events if evt["task_id"] == "t1"]
        self.assertEqual((event["type"], event["severity"]), ("task.needs_decision", "WARN"))
        self.assertEqual(event["digest"]["branch"], claim["branch"])
        self.assertTrue(event["digest"]["pushed"])
        self.assertEqual(event["digest"]["blockers"], report["blockers"])
        self.assertEqual(event["digest"]["checks"][0]["exit_code"], 0)
        self.assertEqual(event["digest"]["gate_failures"], [])

        self.sched.cancel_task(project_id=PID, task_id="other")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "ACTIVE")
        self.sched.drop_task(project_id=PID, task_id="t1")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")

    def test_accept_merges_the_selected_earlier_blocked_attempt(self) -> None:
        self.submit("t1")
        (first,) = self.claim()
        manager, path, branch = self.prepare_worktree(first)
        (path / "result.txt").write_text("First attempt\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(
            wt_path=path, branch=branch, task_id="t1", agent_id=WORKER, title="First attempt",
        )
        report = self.blocked_report(first)
        report["git"].update(head_commit=head, pushed=pushed)
        self.sched.submit_report(report)
        self.sched.retry_failed_task(project_id=PID, task_id="t1")
        (second,) = self.claim()
        self.sched.submit_report(self.blocked_report(second))
        accepted = self.sched.accept_and_merge_task(project_id=PID, task_id="t1", attempt_no=first["attempt_no"])
        self.assertTrue(accepted["merged"])
        bare_repo = self.sched.config.bare_repos_dir / f"{PID}.git"
        result = subprocess.check_output(
            ["git", "-C", str(bare_repo), "show", "agent/integration:result.txt"], text=True,
        )
        self.assertEqual(result, "First attempt\n")
        replay = self.sched.accept_and_merge_task(project_id=PID, task_id="t1", attempt_no=first["attempt_no"])
        self.assertTrue(replay["already_accepted"])
        with self.assertRaises(StateConflictError):
            self.sched.accept_and_merge_task(project_id=PID, task_id="t1", attempt_no=second["attempt_no"])
        self.assertEqual(self.task("t1")["status"], "ACCEPTED")

    def test_accept_rejects_unpushed_branch_or_failed_hygiene(self) -> None:
        for task_id, gate, field, reason in (
            ("unpushed", "git", "pushed", "branch was not pushed"),
            ("unsafe", "hygiene_checks", "path_policy_passed", "hygiene checks failed"),
        ):
            with self.subTest(task_id=task_id):
                self.submit(task_id)
                (claim,) = self.claim()
                report = make_report(claim, idempotency_key=task_id, status="BLOCKED_NEEDS_DECISION")
                report[gate][field] = False
                self.assertEqual(self.sched.submit_report(report)["task_status"], "NEEDS_DECISION")
                with self.assertRaisesRegex(StateConflictError, reason):
                    self.sched.accept_and_merge_task(project_id=PID, task_id=task_id)

    def test_only_a_redo_from_the_base_leaves_the_last_attempts_files_behind(self) -> None:
        """B163, on a real repository: the worktree's parent commit and its files, for each way of going on."""
        self.submit("t1")
        (claim,) = self.claim()
        base = claim["task_spec"]["base_commit"]
        manager, path, branch = self.prepare_worktree(claim)
        (path / "feature.txt").write_text("half done\n", encoding="utf-8")
        (path / "debug_dump.txt").write_text("left over\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(
            wt_path=path, branch=branch, task_id="t1", agent_id=WORKER, title="First try",
        )
        first = self.blocked_report(claim)
        first["git"].update(base_commit=base, head_commit=head, pushed=pushed)
        self.sched.submit_report(first)

        def head_of(wt: Path) -> str:
            return subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True, check=True,
            ).stdout.strip()

        def go_on(**how) -> tuple[dict, Path]:
            res = self.sched.retry_failed_task(
                project_id=PID, task_id="t1", resume_from_attempt=how.pop("attempt", None), **how,
            )
            (nxt,) = self.claim()
            _, wt, _ = self.prepare_worktree(nxt)
            with self.storage.transaction() as conn:  # hand the claim back so the next way can be tried
                conn.execute("UPDATE tasks SET status = 'NEEDS_DECISION', current_lease_id = NULL WHERE task_id = 't1'")
            return res, wt

        res, wt = go_on(attempt=claim["attempt_no"])
        self.assertEqual((res["start"]["code"], head_of(wt)), ("branch", head))
        self.assertTrue((wt / "debug_dump.txt").exists())

        res, wt = go_on(attempt=claim["attempt_no"], fresh=True)
        self.assertEqual((res["start"]["session"], res["start"]["code"], head_of(wt)), ("new", "branch", head))
        self.assertTrue((wt / "debug_dump.txt").exists())

        res, wt = go_on(from_base=True)
        self.assertEqual((res["start"]["code"], res["start"]["commit"], head_of(wt)), ("base", base[:12], base))
        self.assertFalse((wt / "debug_dump.txt").exists())
        self.assertFalse((wt / "feature.txt").exists())
        # The failed branch is still in the Broker's repository.
        bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        kept = subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{branch}"], cwd=bare, capture_output=True, text=True,
        )
        self.assertEqual(kept.stdout.strip(), head)

    def test_retry_resumes_selected_attempt_branch_and_passes_feedback(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        manager, path, branch = self.prepare_worktree(claim)
        (path / "partial.txt").write_text("Preserved work\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(
            wt_path=path, branch=branch, task_id="t1", agent_id=WORKER, title="Partial work",
        )
        first = self.blocked_report(claim)
        first["git"].update(base_commit=claim["task_spec"]["base_commit"], head_commit=head, pushed=pushed)
        self.sched.submit_report(first)
        self.sched.retry_failed_task(project_id=PID, task_id="t1")
        (second,) = self.claim()
        self.assertEqual(second["task_spec"]["context_pack"]["resume_from_branch"], claim["branch"])
        latest = self.blocked_report(second)
        latest["git"]["pushed"] = False
        self.sched.submit_report(latest)
        with self.assertRaisesRegex(StateConflictError, "no submitted report"):
            self.sched.retry_failed_task(project_id=PID, task_id="t1", resume_from_attempt=99)
        self.assertEqual(self.task("t1")["attempt_no"], second["attempt_no"])
        self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")
        self.sched.retry_failed_task(
            project_id=PID, task_id="t1", resume_from_attempt=claim["attempt_no"], note="Proceed",
        )
        (resumed,) = self.claim()
        self.assertEqual(resumed["attempt_no"], second["attempt_no"] + 1)
        context = resumed["task_spec"]["context_pack"]
        self.assertEqual(context["resume_from_branch"], claim["branch"])
        feedback = context["previous_attempt_feedback"]
        for message in ("Proceed", first["summary"], *first["blockers"]):
            self.assertIn(message, feedback)
        _, resumed_path, _ = self.prepare_worktree(resumed)
        self.assertEqual((resumed_path / "partial.txt").read_text(encoding="utf-8"), "Preserved work\n")

        latest = self.blocked_report(resumed)
        latest["git"]["pushed"] = False
        latest["session_id"] = "local-session"
        self.sched.submit_report(latest)
        self.sched.retry_failed_task(project_id=PID, task_id="t1", feedback="Continue remotely")
        (remote,) = self.sched.claim_tasks(node_id="node-2", executor_ids=[WORKER])
        ctx = remote["task_spec"]["context_pack"]
        self.assertEqual(ctx["resume_from_branch"], claim["branch"])
        self.assertNotIn("resume_session_id", ctx)
        self.assertEqual(ctx["followup_prompt"], "Continue remotely")
        self.assertFalse(remote["task_context"]["reuse_worktree"])

    def test_retry_sends_followup_and_resumes_unless_fresh(self) -> None:
        self.submit("t1")
        (previous,) = self.claim()
        for fresh in (False, True):
            report = self.blocked_report(previous)
            report["session_id"] = "previous-session"
            report["git"].update(base_commit=previous["task_spec"]["base_commit"], pushed=False)
            self.sched.submit_report(report)
            self.sched.retry_failed_task(
                project_id=PID, task_id="t1", feedback="Repair the edge case", note="Legacy text", fresh=fresh,
            )
            (previous,) = self.claim()
            context = previous["task_spec"]["context_pack"]
            self.assertEqual(context.get("resume_session_id"), None if fresh else "previous-session")
            self.assertEqual(context["followup_prompt"], "Repair the edge case")
            self.assertIs(previous["task_context"]["reuse_worktree"], not fresh)
        event = self.sched.list_events_since(project_id=PID)[-2]
        self.assertEqual(event["event_type"], "task.created")
        self.assertEqual(event["payload"]["feedback"], "Repair the edge case")

    def test_retry_refuses_queued_task_without_mutating_it(self) -> None:
        self.submit("t1")
        before = self.task("t1")
        with self.assertRaisesRegex(StateConflictError, "QUEUED"):
            self.sched.retry_failed_task(project_id=PID, task_id="t1", next_target_agent="other-worker")
        self.assertEqual(self.task("t1"), before)


class RetryFeedbackTests(InvariantTestCase):
    guardrails = {"max_retries_per_task": 2, "max_consecutive_failures": 5}

    def test_automatic_retry_carries_digest_and_respects_attempt_budget(self) -> None:
        self.submit("t1")
        (first,) = self.claim()
        failed = {**passing_result(), "required": False, "passed": False, "exit_code": 2,
                  "output_tail": "omitted-prefix" + "." * 600 + "assertion at end"}
        optional = {**failed, "name": "optional-check", "output_tail": "ignored optional output"}
        report = make_report(
            first, idempotency_key="failed-first", status="FAILED_HYGIENE", verification_results=[failed, optional],
        )
        report["git"]["pushed"] = False
        report["hygiene_checks"].update(
            secret_scan_passed=False, findings=[{"path": "fixture.txt", "line": 4, "rule": "bearer_token"}],
        )
        report.update(session_id="automatic-session", blockers=["Database migration required"])
        result = self.sched.submit_report(report)
        self.assertEqual(self.sched.submit_report(report), result)
        (retry,) = self.claim()
        ctx = retry["task_spec"]["context_pack"]
        self.assertEqual(ctx["resume_session_id"], "automatic-session")
        feedback = ctx["followup_prompt"]
        self.assertEqual(ctx["previous_attempt_feedback"], feedback)
        for fragment in ("FAILED_HYGIENE", "unit-tests (exit 2)", "assertion at end",
                         "fixture.txt:4: bearer_token", "Database migration required"):
            self.assertIn(fragment, feedback)
        for fragment in ("omitted-prefix", "optional-check", "ignored optional output"):
            self.assertNotIn(fragment, feedback)
        self.assertLessEqual(len(feedback), 3800)
        exhausted = self.sched.submit_report(make_report(retry, idempotency_key="failed-retry", status="FAILED_EXECUTOR"))
        self.assertEqual(exhausted["task_status"], "FAILED_EXHAUSTED")
        self.assertEqual(retry["attempt_no"], 2)
        self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], 2)
        self.assertEqual(self.claim(), [])

    def test_worker_restores_unpushed_content_only_on_the_same_node_and_agent(self) -> None:
        root = Path(self._tmp.name)
        bare_repo = self.sched.config.bare_repos_dir / f"{PID}.git"
        retained = b"\x00previous\xff"
        credential = " ".join(("Bearer", "fixture-" + "retry-token"))

        for scenario in ("same", "other-node", "other-agent", "missing", "new-base"):
            with self.subTest(scenario=scenario):
                node = "node-2" if scenario == "other-node" else "node-1"
                agent = "different-agent" if scenario == "other-agent" else WORKER
                self.submit(scenario)
                (first,) = self.claim()
                daemon = WorkerDaemon(WorkerConfig(node_id="node-1", local_root=root / "worker"))
                manager = daemon.worktree_mgr
                prepare = manager.prepare_worktree

                async def checkout(claim):
                    with patch.object(manager, "prepare_worktree", side_effect=lambda **kw: prepare(
                        **{**kw, "remote_url": str(bare_repo)},
                    )):
                        return await daemon.workspace.prepare(claim, claim["attempt_no"], AsyncMock())

                original = asyncio.run(checkout(first))
                (original.path / "committed.txt").write_text("local commit\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(original.path), "add", "committed.txt"], check=True)
                subprocess.run(
                    ["git", "-C", str(original.path), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                     "commit", "-qm", "Unpushed commit"], check=True,
                )
                (original.path / "partial.bin").write_bytes(retained)
                (original.path / "hygiene.txt").write_text(credential + "\n", encoding="utf-8")
                report = make_report(first, idempotency_key=scenario, status="BLOCKED_NEEDS_DECISION")
                report.update(session_id="local-session")
                report["git"].update(base_commit=first["task_spec"]["base_commit"], pushed=False)
                self.sched.submit_report(report)
                self.sched.retry_failed_task(
                    project_id=PID, task_id=scenario, resume_from_attempt=first["attempt_no"], feedback="Keep fixing",
                    next_target_agent=agent,
                )
                if scenario == "missing":
                    self.assertTrue(manager.cleanup_worktree(PID, original.path))
                if scenario == "new-base":
                    integration = root / "integration"
                    subprocess.run(["git", "clone", "-q", str(bare_repo), str(integration)], check=True)
                    integration_git = ["git", "-C", str(integration)]
                    subprocess.run(
                        [*integration_git, "checkout", "--detach", first["task_spec"]["base_commit"]],
                        check=True, capture_output=True,
                    )
                    (integration / "README.md").write_text("New integration content\n", encoding="utf-8")
                    subprocess.run(
                        [*integration_git, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                         "commit", "-qam", "Advance integration"], check=True,
                    )
                    subprocess.run(
                        [*integration_git, "push", "-q", "origin", "HEAD:refs/heads/agent/integration"], check=True,
                    )
                    new_base = subprocess.check_output([*integration_git, "rev-parse", "HEAD"], text=True).strip()
                    with self.storage.transaction() as conn:
                        conn.execute("UPDATE projects SET integration_commit = ? WHERE project_id = ?", (new_base, PID))
                        conn.execute("UPDATE tasks SET base_commit = NULL WHERE task_id = ?", (scenario,))
                daemon.config.node_id = node
                (retry,) = self.sched.claim_tasks(node_id=node, executor_ids=[agent])
                self.assertEqual(retry["task_context"]["previous_attempt"], {
                    "attempt_no": first["attempt_no"], "node_id": "node-1", "agent": WORKER,
                    "pushed": False, "branch": first["branch"],
                })
                ctx = retry["task_spec"]["context_pack"]
                self.assertIn("Keep fixing", ctx["followup_prompt"])
                self.assertEqual(ctx.get("resume_session_id"), "local-session" if node == "node-1" and agent == WORKER else None)
                resumed = asyncio.run(checkout(retry))
                self.assertEqual(resumed.branch, retry["branch"])
                self.assertNotEqual(resumed.path, original.path)
                if scenario == "same":
                    self.assertEqual((resumed.path / "partial.bin").read_bytes(), retained)
                    self.assertTrue((resumed.path / "committed.txt").is_file())
                    hygiene = daemon.workspace.check_hygiene(retry, resumed)
                    self.assertFalse(hygiene.secret_scan_passed)
                    publish = daemon.workspace.publish
                    self.assertFalse(asyncio.run(publish(retry["task_spec"], resumed, hygiene, None, AsyncMock()))[1])
                    (resumed.path / "hygiene.txt").unlink()
                    hygiene = daemon.workspace.check_hygiene(retry, resumed)
                    self.assertTrue(asyncio.run(publish(retry["task_spec"], resumed, hygiene, None, AsyncMock()))[1])
                    remote = ["git", "-C", str(bare_repo)]
                    parent = subprocess.check_output([*remote, "rev-parse", f"{retry['branch']}^"], text=True).strip()
                    self.assertEqual(parent, retry["task_spec"]["base_commit"])
                    old_ref = subprocess.run([*remote, "show-ref", "--verify", "--quiet", f"refs/heads/{first['branch']}"])
                    self.assertNotEqual(old_ref.returncode, 0)
                    self.assertTrue((original.path / "hygiene.txt").is_file())
                else:
                    self.assertFalse((resumed.path / "partial.bin").exists())
                    self.assertFalse((resumed.path / "committed.txt").exists())
                    self.assertFalse((resumed.path / "hygiene.txt").exists())
                if scenario == "new-base":
                    self.assertEqual(retry["task_spec"]["base_commit"], new_base)
                    self.assertFalse(retry["task_context"]["reuse_worktree"])
                    self.assertEqual((resumed.path / "README.md").read_text(encoding="utf-8"), "New integration content\n")
                    # Exercise the Worker's own check with an incorrect recommendation to reuse.
                    retry["task_context"]["reuse_worktree"] = True
                    checked = asyncio.run(checkout(retry))
                    self.assertEqual((checked.path / "README.md").read_text(encoding="utf-8"), "New integration content\n")
                    self.assertEqual(subprocess.check_output(
                        ["git", "-C", str(checked.path), "status", "--porcelain"], text=True,
                    ), "")
                self.sched.cancel_task(project_id=PID, task_id=scenario)

    def test_only_owner_or_operator_amends_and_next_report_uses_new_verification(self) -> None:
        self.submit("t1")
        (first,) = self.claim()
        self.sched.submit_report(make_report(first, idempotency_key="stopped", status="BLOCKED_NEEDS_DECISION"))
        owner = self.sched.create_brain("owner", "Owner", [PID])
        other = self.sched.create_brain("other", "Other", [PID])
        self.sched.set_run_owner(self.run_id, "owner")
        app = create_unified_app(self.sched.config, auto_seed_project=False)
        self.addCleanup(app.state.storage.close)
        # After the app exists: starting it publishes the canvas's own policy.
        self.sched.set_topology_policy(PID, {"brain_dispatch": {"owner": [WORKER], "other": [WORKER]}})
        verification = {
            "commands": [{"name": "new-check", "cmd": "python -m unittest", "required": True}],
            "require_clean_git_diff": True,
        }
        patch_body = {"objective_append": "Check the alternate path.", "verification": verification}

        async def edit():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                path = "/api/v1/brain/tasks/t1/retry"
                body = {"project_id": PID, "feedback": "Continue with the updated spec", "spec_patch": patch_body}
                denied = await client.post(path, json=body, headers={"Authorization": f"Bearer {other}"})
                self.assertEqual(denied.status_code, 403)
                malformed = await client.post(
                    path, json={**body, "spec_patch": {"verification": {"commands": [{}]}}},
                    headers={"Authorization": f"Bearer {owner}"},
                )
                self.assertEqual(malformed.status_code, 400)
                self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")
                edited = await client.post(path, json=body, headers={"Authorization": f"Bearer {owner}"})
                self.assertEqual(edited.status_code, 200, edited.text)

        asyncio.run(edit())
        (retry,) = self.claim()
        self.assertTrue(retry["task_context"]["spec_amended"])
        self.assertEqual(retry["task_spec"]["verification"], verification)
        self.assertEqual(retry["task_spec"]["objective"]["summary"],
                         f"Implement Task t1\n\n## Amendment ({utc_now_iso()[:10]})\nCheck the alternate path.")
        (amendment,) = [
            event for event in self.sched.list_events_since(project_id=PID) if event["event_type"] == "task.spec_amended"
        ]
        self.assertEqual(amendment["actor"], {"kind": "claude_brain", "id": "owner"})
        self.assertEqual(amendment["payload"]["verification"]["command_names"], ["new-check"])
        self.assertNotIn(verification["commands"][0]["cmd"], json.dumps(amendment))
        self.assertNotIn("task.spec_amended", ACTIONABLE_EVENT_TYPES)
        report = make_report(retry, idempotency_key="stale-checks")
        with self.assertRaises(SchemaValidationError):
            self.sched.submit_report({**report, "verification": first["task_spec"]["verification"]})
        result = self.sched.submit_report(report)
        self.assertEqual(result["task_status"], "FAILED_EXHAUSTED")
        self.assertIn("required check 'new-check' has no result", result["gate_failures"])

    def test_studio_operator_amends_cancelled_task_and_mcp_amends_failed_task(self) -> None:
        self.submit("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1")
        worker_credential = "integration-" + "worker-credential"
        with patch.dict("os.environ", {"MA_WORKER_TOKEN": worker_credential}):
            app = create_unified_app(self.sched.config, auto_seed_project=False)
        self.addCleanup(app.state.storage.close)

        async def edit():
            body = {"project_id": PID, "feedback": "Studio feedback", "fresh": True,
                    "spec_patch": {"objective_append": "Studio amendment."}}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                for path in ("/api/live/tasks/t1/retry", "/api/v1/brain/tasks/t1/retry"):
                    denied = await client.post(path, json=body, headers={"Authorization": f"Bearer {worker_credential}"})
                    self.assertEqual(denied.status_code, 401)
                edited = await client.post("/api/live/tasks/t1/retry", json=body)
                self.assertEqual(edited.status_code, 200, edited.text)

            (retry,) = self.claim()
            self.assertIn("Studio amendment.", retry["task_spec"]["objective"]["summary"])
            self.assertEqual(retry["task_spec"]["context_pack"]["followup_prompt"], "Studio feedback")
            self.assertEqual(self.sched.submit_report(make_report(
                retry, idempotency_key="failed-amended-task", status="FAILED_EXECUTOR",
            ))["task_status"], "FAILED_EXHAUSTED")

            self.sched.set_topology_policy(PID, {"agent_prompts": {WORKER: "Refreshed topology"}})
            mcp = create_mcp_server(BrokerBrainClient(scheduler=self.sched))
            result = await mcp.call_tool("retry_task", {
                "project_id": PID, "task_id": "t1", "feedback": "MCP feedback", "fresh": True,
                "spec_patch": {"objective_append": "MCP amendment.", "verification": {"commands": []}},
            })
            self.assertFalse(result.is_error)
            (amended,) = self.claim()
            spec = amended["task_spec"]
            for text in ("Studio amendment.", "MCP amendment."):
                self.assertIn(text, spec["objective"]["summary"])
            # U5: the current topology travels with the claim, not inside the summary.
            self.assertNotIn("Refreshed topology", spec["objective"]["summary"])
            self.assertEqual(amended["topology_block"], "Refreshed topology")
            self.assertEqual(spec["verification"], {"commands": []})
            self.assertEqual(spec["context_pack"]["followup_prompt"], "MCP feedback")

        asyncio.run(edit())


class TopologyAtClaimTests(InvariantTestCase):
    """U5: a queued task picks up the canvas saved after dispatch; the stored spec never holds the topology."""

    def test_claim_attaches_current_topology_without_touching_the_spec(self) -> None:
        self.sched.set_topology_policy(PID, {"agent_prompts": {WORKER: "Topology v1"}})
        self.submit("t1")
        self.sched.set_topology_policy(PID, {"agent_prompts": {WORKER: "Topology v2"}})
        (claim,) = self.claim()
        self.assertEqual(claim["topology_block"], "Topology v2")
        self.assertNotIn("Topology", claim["task_spec"]["objective"]["summary"])
        stored = self.sched.storage.loads(self.task("t1")["spec_json"])
        self.assertNotIn("Topology", json.dumps(stored))

    def test_no_policy_prompt_means_no_block(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        self.assertNotIn("topology_block", claim)


class IdempotencyTests(InvariantTestCase):
    """(5) Retries after network blips or restarts must not duplicate work or state transitions."""

    def test_duplicate_report_is_applied_once(self) -> None:
        self.submit("t1")
        (c,) = self.claim()
        failing = {**passing_result(), "passed": False, "exit_code": 1}
        report = make_report(c, idempotency_key="same-key", status="FAILED_VERIFICATION", verification_results=[failing])
        first = self.sched.submit_report(report)
        second = self.sched.submit_report(report)
        self.assertEqual(first, second)
        t = self.task("t1")
        self.assertEqual(t["attempt_no"], 2, "a replayed failure must not burn a second retry")
        failures = self.storage.query_one("SELECT consecutive_failures FROM runs WHERE run_id = ?", (self.run_id,))
        self.assertEqual(failures["consecutive_failures"], 1)
        (retry,) = self.claim()
        self.assertEqual(retry["attempt_no"], 2)
        self.assertEqual(self.sched.submit_report(report), first)
        self.assertEqual(self.task("t1")["current_lease_id"], retry["lease_id"])

    def test_resubmitting_the_same_dag_is_a_no_op(self) -> None:
        first = self.submit("t1", "t2")
        second = self.submit("t1", "t2")
        self.assertEqual(sorted(second["task_ids"]), ["t1", "t2"])
        self.assertEqual(second.get("queued_task_ids", []), [], "nothing new to queue on replay")
        count = self.storage.query_one("SELECT COUNT(*) AS n FROM tasks WHERE run_id = ?", (self.run_id,))["n"]
        self.assertEqual(count, 2)
        self.assertEqual(sorted(first["queued_task_ids"]), ["t1", "t2"])

    def test_reusing_a_task_id_with_a_different_spec_is_a_clear_conflict(self) -> None:
        self.submit("t1")
        changed = sample_task(project_id=PID, run_id=self.run_id, task_id="t1", title="Something else")
        with self.assertRaises(StateConflictError) as ctx:
            self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[changed])
        self.assertIn("t1", str(ctx.exception))

    def test_reusing_a_task_id_in_another_run_is_a_clear_conflict(self) -> None:
        self.submit("t1")
        other_run = self.sched.create_or_update_run(project_id=PID, goal="second run")["run_id"]
        with self.assertRaises(StateConflictError) as ctx:
            self.submit("t1", run_id=other_run)
        self.assertIn("t1", str(ctx.exception))


class RelayedCommandTests(InvariantTestCase):
    """(5) A command on an Env that another computer connects to runs at most once, and (6) for the agent of its lease."""

    ENV = {"id": "env-1", "env_type": "local", "worker_node_id": "far", "permission": "exec"}

    def setUp(self) -> None:
        super().setUp()
        other = {**self.ENV, "id": "env-2"}
        self.sched.set_topology_policy(project_id=PID, policy={
            "envs": {"env-1": self.ENV, "env-2": other}, "agent_envs": {WORKER: [self.ENV], "someone-else": [other]},
        })
        self.register()
        self.submit("t1")
        (self.lease,) = self.claim()

    def ask(self, hold_id: str) -> dict:
        return self.sched.queue_env_call(
            node_id="far", kind="exec_env", payload={"env": self.ENV, "command": "true"}, hold=(hold_id, self.lease["lease_id"]),
        )

    def lock(self, hold_id: str) -> None:
        self.sched.acquire_env_lock(
            hold_id=hold_id, env_id="env-1", mode="shared", task_id="t1", lease_id=self.lease["lease_id"])

    def handed_out(self) -> list[str]:
        return [d["diag_id"] for d in self.sched.get_worker_runtime_config("far")["pending_diagnostics"]]

    def test_a_relayed_command_runs_at_most_once(self) -> None:
        self.lock("h")
        diag_id = self.ask("h")["diag_id"]
        with self.assertRaises(StateConflictError):
            self.ask("h")  # the same request once more
        self.assertEqual(self.handed_out(), [diag_id])
        with self.storage.transaction() as conn:  # no answer for a long time: it may have run
            conn.execute("UPDATE node_diagnostics SET dispatched_at = dispatched_at - 100000")
        self.assertEqual(self.handed_out(), [])
        self.assertEqual(self.sched.end_lost_env_commands(), 1)
        self.assertEqual(self.sched.get_diagnostic(diag_id)["result"]["ran"], "maybe")
        self.assertEqual(self.handed_out(), [])

        self.lock("h2")
        withdrawn = self.ask("h2")["diag_id"]
        self.sched._start_env_calls()  # the server starts again: whoever asked is gone
        self.assertEqual(self.sched.get_diagnostic(withdrawn)["result"]["ran"], "no")
        self.assertEqual(self.handed_out(), [])

        self.lock("h3")
        forgotten = self.ask("h3")["diag_id"]
        self.assertEqual(self.sched.end_lost_env_commands(now_ts=time.time() + 30), 0, "somebody may still follow it")
        self.assertEqual(self.sched.end_lost_env_commands(now_ts=time.time() + 120), 1)
        self.assertEqual(self.sched.get_diagnostic(forgotten)["result"]["ran"], "no")
        self.assertEqual(self.handed_out(), [])

    def test_only_the_leases_own_agent_counts(self) -> None:
        lease = self.sched.env_lock_lease(task_id="t1", lease_id=self.lease["lease_id"])
        self.assertEqual(self.sched.env_of_lease(lease, "env-1")["permission"], "exec")
        with self.assertRaises(PolicyViolationError):
            self.sched.env_of_lease(lease, "env-2")
        self.expire_lease(self.lease)
        self.sched.reap_expired_leases()
        with self.assertRaises(StateConflictError):
            self.sched.env_lock_lease(task_id="t1", lease_id=self.lease["lease_id"])


class MilestoneReportTests(InvariantTestCase):
    def test_only_owner_can_append_reports_and_the_operator_reads_them_from_the_broker(self) -> None:
        owner = self.sched.create_brain("owner", "Owner", [PID])
        other = self.sched.create_brain("other", "Other", [PID])
        self.sched.set_run_owner(self.run_id, "owner")
        # Simulate opening a pre-report database with a run already in it.
        with self.storage.transaction() as conn:
            conn.execute("DROP TABLE IF EXISTS milestone_reports")
        app = create_unified_app(self.sched.config, auto_seed_project=False)
        self.addCleanup(app.state.storage.close)
        cwd = Path(self._tmp.name) / "checkout"
        cwd.mkdir()

        async def report():
            mcp = create_mcp_server(BrokerBrainClient(scheduler=self.sched, token=owner))
            body = {"project_id": PID, "title": "First", "summary_md": "**Done**"}
            first = await mcp.call_tool("write_milestone_report", {"run_id": self.run_id, **body})
            first_id = first.structured_content["report_id"]
            self.assertEqual(list(cwd.iterdir()), [])
            path = f"/api/v1/brain/runs/{self.run_id}/reports"
            headers = {"Authorization": f"Bearer {owner}"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                denied = await client.post(path, json=body, headers={"Authorization": f"Bearer {other}"})
                self.assertEqual(denied.status_code, 403)
                oversized = await client.post(path, json={**body, "summary_md": "x" * 4001}, headers=headers)
                self.assertEqual(oversized.status_code, 400)
                second = await client.post(path, json={**body, "title": "After reopening"}, headers=headers)
                self.assertEqual(second.status_code, 200, second.text)
                response = await client.get(f"/api/live/runs/{self.run_id}/reports")
                reports = response.json()["reports"]
            ids = [first_id, second.json()["report_id"]]
            self.assertEqual([r["report_id"] for r in reports], ids)
            self.assertEqual([r["title"] for r in reports], ["First", "After reopening"])
            self.assertEqual(reports[0]["summary_md"], body["summary_md"])
            self.assertEqual(reports[0]["brain_id"], "owner")
            self.assertTrue(reports[0]["created_at"])
            events = self.sched.list_events_since(project_id=PID)
            self.assertEqual([e["payload"] for e in events if e["event_type"] == "run.milestone_report"],
                             [{"report_id": rid} for rid in ids])

        previous = Path.cwd()
        try:
            os.chdir(cwd)
            asyncio.run(report())
        finally:
            os.chdir(previous)


class RunPlanningTests(InvariantTestCase):
    def test_owner_changes_request_planning_once(self) -> None:
        self.sched.create_brain("planner-a", "Planner A", [PID])
        self.sched.create_brain("planner-b", "Planner B", [PID])
        self.sched.set_run_owner(self.run_id, "planner-a")
        self.sched.set_run_owner(self.run_id, "planner-a")
        self.sched.set_run_owner(self.run_id, None)
        goal = "g" * 2100
        run = self.sched.create_or_update_run(project_id=PID, goal=goal, planning_brain_id="planner-b")
        self.sched.create_or_update_run(
            project_id=PID, run_id=run["run_id"], goal=goal, planning_brain_id="planner-b",
        )

        events, last_seq = self.sched.scan_events(project_id=PID, after_seq=0)
        self.assertEqual([event["event_type"] for event in events], ["run.planning_requested"] * 2)
        self.assertEqual(events[0]["payload"], {
            "run_id": self.run_id, "title": "Automated Run", "goal": "invariants",
            "owner_brain_id": "planner-a", "requested_by": "operator",
        })
        self.assertEqual(events[1]["payload"]["goal"], goal)
        self.assertEqual(compact_event(events[1])["goal"], goal[:2000])
        self.assertEqual(compact_event(events[1])["run_id"], run["run_id"])
        addressed, cursor = self.sched.scan_events(project_id=PID, after_seq=0, brain_id="planner-b")
        self.assertEqual((addressed, cursor), (events[1:], last_seq))
        self.assertEqual(self.sched.get_project_snapshot(PID, run["run_id"])["tasks_summary"], [])

    def test_pending_runs_are_active_owned_taskless_and_bounded(self) -> None:
        self.sched.create_brain("planner-a", "Planner A", [PID])
        self.sched.create_brain("planner-b", "Planner B", [PID])
        pending_ids = []
        for i in range(11):
            run = self.sched.create_or_update_run(project_id=PID, title=f"Pending {i}", goal="plan", brain_id="planner-a")
            pending_ids.append(run["run_id"])
        with_task = self.sched.create_or_update_run(project_id=PID, goal="started", brain_id="planner-a")
        self.submit("planned-task", run_id=with_task["run_id"])
        closed = self.sched.create_or_update_run(project_id=PID, goal="closed", brain_id="planner-a")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE runs SET status = 'COMPLETED' WHERE run_id = ?", (closed["run_id"],))
        self.sched.create_or_update_run(project_id=PID, goal="someone else's", brain_id="planner-b")

        snapshot = self.sched.get_project_snapshot(PID, brain_id="planner-a")
        self.assertEqual(snapshot["pending_planning_runs"], [
            {"run_id": pending_ids[i], "title": f"Pending {i}"} for i in range(10, 0, -1)
        ])


class LeaseTests(InvariantTestCase):
    """(6) A worker that goes silent loses its lease; the task is retried and the old lease is dead."""

    def test_expired_lease_requeues_next_attempt_and_old_lease_is_rejected(self) -> None:
        self.register()
        self.submit("t1")
        (c1,) = self.claim()
        self.sched.heartbeat_task(task_id="t1", lease_id=c1["lease_id"])  # extends, does not save it forever

        self.assertEqual(self.sched.reap_expired_leases(now_ts=time.time() + 30), [], "within TTL: not reaped")
        self.expire_lease(c1)
        reaped = self.sched.reap_expired_leases()
        self.assertEqual([r["task_id"] for r in reaped], ["t1"])
        self.assertEqual(self.task("t1")["status"], "QUEUED")
        self.assertEqual(self.task("t1")["attempt_no"], 2)

        with self.assertRaises(StateConflictError):
            self.sched.heartbeat_task(task_id="t1", lease_id=c1["lease_id"])
        with self.assertRaises(StateConflictError):
            self.sched.submit_report(make_report(c1, idempotency_key="zombie"))

        (c2,) = self.claim()
        self.assertEqual(c2["attempt_no"], 2)
        self.assertIn("LEASE_EXPIRED", c2["task_spec"]["context_pack"]["followup_prompt"])
        self.assertNotEqual(c2["lease_id"], c1["lease_id"])
        self.assertNotEqual(c2["branch"], c1["branch"], "each attempt works on its own branch")

    def test_an_env_hold_expires_without_heartbeats_and_ends_with_its_task_lease(self) -> None:
        self.sched.set_topology_policy(project_id=PID, policy={"envs": {"env-1": {"id": "env-1"}}, "agent_envs": {WORKER: [{"id": "env-1"}]}})
        self.register()
        self.submit("t1")
        (c1,) = self.claim()
        now = time.time()

        def acquire(hold_id: str, at: float) -> bool:
            return self.sched.acquire_env_lock(
                hold_id=hold_id, env_id="env-1", mode="exclusive", task_id="t1", lease_id=c1["lease_id"], now_ts=at,
            )["granted"]

        self.assertTrue(acquire("silent", now))
        self.assertTrue(self.sched.heartbeat_env_lock(hold_id="silent", lease_id=c1["lease_id"], now_ts=now + 100)["held"])
        self.assertEqual(self.sched.reap_env_locks(now_ts=now + 200), 0, "a heartbeat extends the hold")
        self.assertEqual(self.sched.reap_env_locks(now_ts=now + 300), 1, "a silent hold is reclaimed")
        self.assertFalse(self.sched.heartbeat_env_lock(hold_id="silent", lease_id=c1["lease_id"], now_ts=now + 301)["held"])

        self.assertTrue(acquire("orphan", now + 301), "the Env is free again")
        self.expire_lease(c1)
        self.sched.reap_expired_leases()
        self.assertEqual(self.sched.reap_env_locks(now_ts=now + 302), 1, "a hold does not outlive its task's lease")

    def test_a_project_is_not_deleted_from_under_a_lease_and_deleting_touches_no_branch(self) -> None:
        """(6) deleting a project never orphans a lease; (3) and it writes no ref: the repository goes as a whole."""
        self.register()
        self.submit("t1")
        (claim,) = self.claim()
        repo = self.sched.config.bare_repos_dir / f"{PID}.git"
        refs = subprocess.run(["git", "--git-dir", str(repo), "show-ref"], capture_output=True, text=True).stdout
        with self.storage.transaction() as conn:  # archived behind the open run's back
            conn.execute("UPDATE projects SET archived_at = ? WHERE project_id = ?", (utc_now_iso(), PID))
        with self.assertRaises(StateConflictError) as refused:
            self.sched.delete_project(PID)
        self.assertEqual([b["code"] for b in refused.exception.blockers], ["unfinished_runs", "active_leases"])
        self.sched.heartbeat_task(task_id="t1", lease_id=claim["lease_id"])  # the lease is alive and its task is there
        self.assertEqual(
            subprocess.run(["git", "--git-dir", str(repo), "show-ref"], capture_output=True, text=True).stdout, refs,
        )
        self.sched.cancel_run(project_id=PID, run_id=self.run_id)
        self.assertEqual(self.sched.delete_project(PID)["leftovers"], [])
        self.assertEqual(self.storage.query_all("SELECT lease_id FROM leases"), [])
        self.assertFalse(repo.exists())


class EventNoiseTests(InvariantTestCase):
    def test_worker_online_only_announces_new_stale_or_changed_profiles(self) -> None:
        executor = {
            "agent_id": WORKER, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": ["code_edit", "unit_test"], "max_concurrency": 1, "current_load": 0,
        }
        second = {**executor, "agent_id": "local-mock-2"}

        def online_events() -> list[dict]:
            return [e for e in self.sched.list_events_since(project_id="_system") if e["event_type"] == "worker.online"]

        with patch("ma_broker.scheduling.dispatch.time.time", return_value=1000) as clock:
            self.register(executors=[executor])
            self.register(executors=[executor])
            clock.return_value += 20
            self.register(
                reported_at="2026-12-01T00:00:00Z",
                executors=[{**executor, "current_load": 1, "capabilities": ["unit_test", "code_edit"]}],
            )
            self.assertEqual(len(online_events()), 1)
            self.assertEqual(self.sched.list_workers()[0]["last_seen_at"], 1020)

            self.register(executors=[executor, second])
            self.register(executors=[second, executor])
            self.assertEqual(len(online_events()), 2)
            degraded = {**executor, "health": "DEGRADED"}
            self.register(executors=[degraded, second])
            changed = {**degraded, "capabilities": ["code_edit"]}
            self.register(executors=[changed, second])
            self.assertEqual(len(online_events()), 4)

            clock.return_value += 91
            self.assertEqual(self.sched.list_workers(), [])
            self.register(executors=[changed, second])
            self.assertEqual(len(online_events()), 5)

    def test_startup_adds_progress_storage_to_an_existing_database(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        with self.storage.transaction() as conn:
            legacy = self.sched._emit_event(
                conn=conn, event_type="task.progress", severity="INFO", project_id=PID, run_id=self.run_id,
                task_id="t1", attempt_no=1, actor_kind="local_worker", actor_id="node-1", summary="legacy line",
            )
            conn.execute("DROP VIEW event_stream")
            conn.execute("DROP TABLE attempt_progress")

        db_path = self.storage.db_path
        self.storage.close()
        self.storage = BrokerStorage(db_path)
        self.addCleanup(self.storage.close)
        self.sched = BrokerScheduler(self.storage, self.sched.config)
        self.sched.heartbeat_task(task_id="t1", lease_id=claim["lease_id"], message="new line")
        self.assertEqual(self.sched.list_task_events("t1")[-2], legacy)
        (progress,) = self.sched.list_events_since(project_id=PID, after_seq=legacy["seq"])
        self.assertEqual(progress["summary"], "new line")

    def test_progress_retains_the_newest_thousand_lines_per_attempt(self) -> None:
        self.register()
        self.submit("t1")
        (first,) = self.claim()
        for i in range(1002):
            self.sched.heartbeat_task(task_id="t1", lease_id=first["lease_id"], message=f"line {i}")

        self.expire_lease(first)
        self.sched.reap_expired_leases()
        (second,) = self.claim()
        self.sched.heartbeat_task(task_id="t1", lease_id=second["lease_id"], message="next attempt")
        self.sched.heartbeat_task(task_id="t1", lease_id=second["lease_id"])

        rows = self.storage.query_all("SELECT attempt_no, event_json FROM attempt_progress ORDER BY seq")
        self.assertEqual(
            [(r["attempt_no"], json.loads(r["event_json"])["summary"]) for r in rows],
            [(1, f"line {i}") for i in range(2, 1002)] + [(2, "next attempt")],
        )
        self.assertEqual(self.storage.query_all("SELECT seq FROM events WHERE event_type = 'task.progress'"), [])
        for log in self.sched.ledger.logs_dir.rglob("*.jsonl"):
            self.assertNotIn('"event_type": "task.progress"', log.read_text(encoding="utf-8"))


class CancelledAttemptBudgetTests(InvariantTestCase):
    guardrails = {"max_retries_per_task": 3, "max_total_attempts_per_run": 4}

    def test_cancelled_attempt_does_not_consume_review_retry_budget(self) -> None:
        self.submit("t1")
        (first,) = self.claim()
        self.assertEqual(first["attempt_no"], 1)
        self.sched.cancel_task(project_id=PID, task_id="t1")
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], 1)
        resumed = self.sched.retry_failed_task(project_id=PID, task_id="t1")
        self.assertEqual((resumed["new_attempt_no"], resumed["max_retries"]), (2, 3))

        for attempt_no, expected_status, next_attempt in (
            (2, "QUEUED", 3), (3, "QUEUED", 4), (4, "FAILED_EXHAUSTED", 4),
        ):
            with self.subTest(attempt_no=attempt_no):
                (claim,) = self.claim()
                self.assertEqual(claim["attempt_no"], attempt_no)
                self.sched.submit_report(make_report(claim, idempotency_key=f"review-{attempt_no}"))
                rejected = self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="Revise")
                self.assertEqual((rejected["status"], rejected["new_attempt_no"]), (expected_status, next_attempt))
                self.assertEqual(self.task("t1")["status"], expected_status)
                self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], attempt_no)

        attempts = self.storage.query_all("SELECT attempt_no, status FROM attempts ORDER BY attempt_no")
        self.assertEqual([row["attempt_no"] for row in attempts], [1, 2, 3, 4])
        self.assertEqual(attempts[0]["status"], "CANCELLED")

    def test_review_exhausts_budget_after_three_attempts_without_cancellation(self) -> None:
        self.submit("t1")
        for attempt_no, expected_status in enumerate(("QUEUED", "QUEUED", "FAILED_EXHAUSTED"), start=1):
            (claim,) = self.claim()
            self.assertEqual(claim["attempt_no"], attempt_no)
            self.sched.submit_report(make_report(claim, idempotency_key=f"review-{attempt_no}"))
            rejected = self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="Revise")
            self.assertEqual(rejected["status"], expected_status)

    def test_repeated_cancellations_keep_the_task_limit_and_exhaust_the_run_budget(self) -> None:
        self.submit("t1")
        for attempt_no in range(1, 5):
            (claim,) = self.claim()
            self.assertEqual(claim["attempt_no"], attempt_no)
            self.sched.cancel_task(project_id=PID, task_id="t1")
            resumed = self.sched.retry_failed_task(project_id=PID, task_id="t1")
            self.assertEqual((resumed["new_attempt_no"], resumed["max_retries"]), (attempt_no + 1, 3))

        self.assertEqual(self.claim(), [])
        run = self.sched.get_run(self.run_id)
        self.assertEqual((run["status"], run["total_attempts"]), ("PAUSED_CIRCUIT_OPEN", 4))


class BoundedAutonomyTests(InvariantTestCase):
    """(7) Every loop has a bound; hitting one stops dispatch instead of burning attempts forever."""

    guardrails = {"max_retries_per_task": 2, "max_consecutive_failures": 20, "max_total_attempts_per_run": 3}

    def _fail(self, claim: dict, key: str) -> dict:
        failing = {**passing_result(), "passed": False, "exit_code": 1}
        return self.sched.submit_report(
            make_report(claim, idempotency_key=key, status="FAILED_VERIFICATION", verification_results=[failing])
        )

    def test_retries_are_bounded_per_task(self) -> None:
        self.submit("t1")
        for i in (1, 2):
            (c,) = self.claim()
            resp = self._fail(c, f"k{i}")
        self.assertEqual(resp["task_status"], "FAILED_EXHAUSTED")
        self.assertEqual(self.claim(), [])

    def test_queued_revision_keeps_the_original_retry_bound(self) -> None:
        self.submit("t1")
        (first,) = self.claim()
        self.assertEqual(self._fail(first, "first")["task_status"], "QUEUED")

        revised = self.sched.retry_failed_task(
            project_id=PID, task_id="t1", spec_patch={"objective_append": "Clarify the fix."},
        )
        self.assertTrue(revised["in_place"])
        self.assertEqual((revised["attempt_no"], revised["max_retries"]), (2, 2))
        (second,) = self.claim()
        self.assertEqual(second["attempt_no"], 2)
        self.assertEqual(self._fail(second, "second")["task_status"], "FAILED_EXHAUSTED")
        self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], 2)
        self.assertEqual(self.claim(), [])

    def test_worker_cancelled_report_still_consumes_task_budget(self) -> None:
        self.submit("t1")
        (first,) = self.claim()
        cancelled = self.sched.submit_report(make_report(first, idempotency_key="cancelled", status="CANCELLED"))
        self.assertEqual(cancelled["task_status"], "QUEUED")
        (second,) = self.claim()
        self.assertEqual(self._fail(second, "failed")["task_status"], "FAILED_EXHAUSTED")

    def test_lease_expiry_also_consumes_retries(self) -> None:
        self.submit("t1")
        for _ in (1, 2):
            (claim,) = self.claim()
            self.register()
            self.expire_lease(claim)
            self.sched.reap_expired_leases()
        self.assertEqual(self.task("t1")["status"], "FAILED_EXHAUSTED")

    def test_total_attempts_per_run_trips_the_circuit(self) -> None:
        self.submit("t1", "t2", "t3", "t4")
        for i in range(3):
            (c,) = self.claim()
            self.sched.submit_report(make_report(c, idempotency_key=f"ok{i}"))
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "OPEN")

    def test_attempt_budget_reset_resumes_original_queue_and_remains_bounded(self) -> None:
        self.submit("t1", "t2", "t3", "t4", "t5", "t6")
        first_wave = self.claim(6)
        self.assertEqual(len(first_wave), 3)
        self._fail(first_wave[0], "before-reset-failure")
        for claim in first_wave[1:]:
            self.sched.submit_report(make_report(claim, idempotency_key=claim["task_spec"]["task_id"]))
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "PAUSED_CIRCUIT_OPEN")

        attempts_sql = "SELECT * FROM attempts ORDER BY rowid"
        events_sql = "SELECT * FROM events ORDER BY seq"
        attempts_before = self.storage.query_all(attempts_sql)
        events_before = self.storage.query_all(events_sql)
        spec_before = self.task("t1")["spec_json"]
        config_before = self.sched.get_project(PID)["config"]

        app = create_unified_app(self.sched.config, auto_seed_project=False)
        self.addCleanup(app.state.storage.close)

        async def reset_from_studio() -> None:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                before = await client.get("/api/live/snapshot", params={"project_id": PID})
                self.assertEqual(before.status_code, 200, before.text)
                self.assertEqual(before.json()["snapshot"]["runs"][0]["attempt_budget_used"], 3)
                resumed = await client.post(
                    f"/api/live/runs/{self.run_id}/resume", json={"project_id": PID, "reset_counters": True},
                )
                self.assertEqual(resumed.status_code, 200, resumed.text)
                self.assertEqual(resumed.json()["attempt_budget_used"], 0)
                after = await client.get("/api/live/snapshot", params={"project_id": PID})
                self.assertEqual(after.status_code, 200, after.text)
                snapshot = after.json()["snapshot"]
                self.assertEqual(snapshot["max_total_attempts_per_run"], 3)
                (run,) = snapshot["runs"]
                self.assertEqual(run["attempt_budget_used"], 0)
                self.assertEqual(run["total_attempts"], 3)

        asyncio.run(reset_from_studio())
        self.assertEqual(self.storage.query_all(attempts_sql), attempts_before)
        events_after = self.storage.query_all(events_sql)
        self.assertEqual(events_after[:-1], events_before)
        self.assertEqual(events_after[-1]["event_type"], "run.resumed")
        self.assertEqual(self.task("t1")["spec_json"], spec_before)
        self.assertEqual(self.sched.get_project(PID)["config"], config_before)

        (retried,) = self.claim()
        self.assertEqual(retried["task_spec"]["task_id"], "t1")
        self.assertEqual(retried["attempt_no"], 2)
        run = self.sched.get_run(self.run_id)
        self.assertEqual(run["attempt_budget_used"], 1)
        self.assertEqual(run["total_attempts"], 4)
        self.assertEqual(run["status"], "ACTIVE")
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "CLOSED")
        second_wave = self.claim(6)
        self.assertEqual([claim["task_spec"]["task_id"] for claim in second_wave], ["t4", "t5"])
        for claim in [retried, *second_wave]:
            self.sched.submit_report(make_report(claim, idempotency_key=claim["task_spec"]["task_id"]))

        self.assertEqual(self.claim(), [])
        self.assertEqual(self.task("t6")["status"], "QUEUED")
        run = self.sched.get_run(self.run_id)
        self.assertEqual(run["attempt_budget_used"], 3)
        self.assertEqual(run["total_attempts"], 6)
        self.assertEqual(run["status"], "PAUSED_CIRCUIT_OPEN")
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "OPEN")

        self.sched.resume_run(project_id=PID, run_id=self.run_id, reset_counters=False)
        self.assertEqual(self.sched.get_run(self.run_id)["attempt_budget_used"], 3)
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "PAUSED_CIRCUIT_OPEN")

    def test_environment_refund_only_releases_a_slot_in_the_lease_budget_segment(self) -> None:
        self.submit("t1", "t2")
        (old,) = self.claim()
        spec_before = self.task("t1")["spec_json"]
        self.sched.resume_run(project_id=PID, run_id=self.run_id, reset_counters=True)
        self.assertEqual(self.task("t1")["spec_json"], spec_before)
        (current,) = self.claim()
        for claim, used in ((old, 1), (current, 0)):
            report = make_report(
                claim, idempotency_key=claim["task_spec"]["task_id"], status="FAILED_ENVIRONMENT",
            )
            self.sched.submit_report(report)
            run = self.sched.get_run(self.run_id)
            self.assertEqual(run["attempt_budget_used"], used)
            self.assertEqual(run["total_attempts"], used)

    def test_legacy_database_preserves_attempt_budget_and_reservations(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        with self.storage.transaction() as conn:
            conn.execute("ALTER TABLE runs DROP COLUMN attempt_budget_baseline")
            conn.execute("ALTER TABLE leases DROP COLUMN outside_attempt_budget")
        db_path = self.storage.db_path
        self.storage.close()
        self.storage = BrokerStorage(db_path)
        self.addCleanup(self.storage.close)
        self.sched = BrokerScheduler(self.storage, self.sched.config)

        self.assertEqual(self.sched.get_run(self.run_id)["attempt_budget_used"], 1)
        self.sched.submit_report(make_report(claim, idempotency_key="legacy-refund", status="FAILED_ENVIRONMENT"))
        self.assertEqual(self.sched.get_run(self.run_id)["attempt_budget_used"], 0)


class RunDurationTests(InvariantTestCase):
    """(7) B58: a run that outlives guardrails.max_run_duration_sec is paused; running work may still finish."""

    guardrails = {"max_run_duration_sec": 3600}

    def test_brain_cancelled_run_still_reaches_its_duration_limit(self) -> None:
        brain_id = "planner-duration"
        self.sched.create_brain(brain_id, "Duration planner", [PID])
        run_id = self.run_id
        run = self.sched.set_run_owner(run_id, brain_id)
        self.submit("cancelled")
        self.sched.cancel_task(project_id=PID, task_id="cancelled", brain_id=brain_id)
        self.assertEqual(self.sched.get_run(run_id)["status"], "ACTIVE")

        started = datetime.fromisoformat(run["started_at"].replace("Z", "+00:00")).timestamp()
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=started + 3600), [])
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=started + 3601), [run_id])
        run = self.sched.get_run(run_id)
        self.assertEqual(run["status"], "PAUSED_CIRCUIT_OPEN")
        self.assertIn("max_run_duration_sec=3600", run["paused_reason"])

    def test_overdue_run_stops_new_claims_but_running_task_still_reports(self) -> None:
        self.submit("t1", "t2")
        (running,) = self.claim()
        started = time.time()

        self.assertEqual(self.sched.reap_overdue_runs(now_ts=started + 3500), [])
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=started + 3700), [self.run_id])

        run = self.sched.get_run(self.run_id)
        self.assertEqual(run["status"], "PAUSED_CIRCUIT_OPEN")
        self.assertIn("max_run_duration_sec=3600", run["paused_reason"])
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "OPEN")
        self.assertEqual(self.claim(), [])
        # Already paused: a later sweep does not trip it again.
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=started + 9000), [])

        response = self.sched.submit_report(make_report(running, idempotency_key="finish"))
        self.assertEqual(response["task_status"], "IN_REVIEW")
        self.assertEqual(self.task("t2")["status"], "QUEUED")

    def test_resume_restarts_the_clock(self) -> None:
        self.submit("t1")
        start = time.time()
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=start + 3700), [self.run_id])

        self.sched.resume_run(project_id=PID, run_id=self.run_id)
        resumed = time.time()
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=resumed + 3500), [])
        self.assertEqual(len(self.claim()), 1)
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=resumed + 3700), [self.run_id])

    def test_a_changed_limit_applies_to_the_open_run_and_moves_its_shown_deadline(self) -> None:
        before = self.sched.get_project(PID)["config"]["guardrails"]
        self.sched.set_run_duration_limit(PID, 7200)
        self.assertEqual(
            self.sched.get_project(PID)["config"]["guardrails"], {**before, "max_run_duration_sec": 7200},
        )
        start = time.time()
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=start + 3700), [])
        (run,) = self.sched.get_project_runs_overview(PID)["runs"]
        deadline = datetime.fromisoformat(run["deadline_at"].replace("Z", "+00:00")).timestamp()
        self.assertAlmostEqual(deadline, start + 7200, delta=60)
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=start + 7300), [self.run_id])
        (paused,) = self.sched.get_project_runs_overview(PID)["runs"]
        self.assertNotIn("deadline_at", paused)
        with self.assertRaises(ValueError):
            self.sched.set_run_duration_limit(PID, 60)

    def test_missing_limit_falls_back_to_the_schema_default(self) -> None:
        project = self.sched.get_project(PID)
        cfg = project["config"]
        del cfg["guardrails"]["max_run_duration_sec"]
        with self.storage.transaction() as conn:
            conn.execute("UPDATE projects SET config_json = ? WHERE project_id = ?", (json.dumps(cfg), PID))
        start = time.time()
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=start + 3700), [])
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=start + 28800 + 100), [self.run_id])

    def test_broker_watchdog_runs_the_duration_sweep(self) -> None:
        source = Path(__file__).resolve().parents[1] / "src" / "ma_broker" / "server.py"
        self.assertIn('("reap_overdue_runs", sched.reap_overdue_runs)', source.read_text(encoding="utf-8"))


class EnvironmentRecoveryTests(InvariantTestCase):
    guardrails = {"max_retries_per_task": 2, "max_environment_retries": 2, "max_total_attempts_per_run": 2}

    def test_usage_limits_do_not_count_toward_executor_pause(self) -> None:
        self.submit("t1", "t2", "t3", "t4", "t5", "t6", "t7")
        reset = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(timespec="seconds")
        failures = (
            ("CLI connection failed.", None),
            ("Codex usage limit reached.", None),
            (f"Codex usage limit reached; resets at {reset}.", None),
            ("Provider requested a delay.", reset),
            ("CLI connection failed.", None),
            ("CLI connection failed.", None),
        )
        for index, (summary, retry_at) in enumerate(failures, 1):
            (claim,) = self.claim()
            self.assertEqual(claim["task_spec"]["task_id"], f"t{index}")
            report = make_report(
                claim, idempotency_key=f"quota-streak-{index}", status="FAILED_ENVIRONMENT",
                summary=summary, verification_results=[],
            )
            if retry_at:
                report["retry_not_before"] = retry_at
            self.sched.submit_report(report)

        (paused,) = [
            e for e in self.sched.list_events_since(project_id=PID) if e["event_type"] == "executor.paused"
        ]
        self.assertEqual(paused["payload"]["task_id"], "t6")
        self.assertEqual(paused["payload"]["category"], "repeated_environment_failure")
        self.assertEqual(self.task("t7")["status"], "QUEUED")
        self.assertEqual(self.claim(), [])

    def test_deterministic_environment_failure_refunds_task_and_run_budget(self) -> None:
        self.submit("t1")
        (first,) = self.claim()
        report = make_report(first, idempotency_key="real", status="FAILED_EXECUTOR")
        self.assertEqual(self.sched.submit_report(report)["task_status"], "QUEUED")
        (second,) = self.claim()
        report = make_report(second, idempotency_key="config", status="FAILED_ENVIRONMENT", verification_results=[])
        report["environment_failure"] = {
            "deterministic": True, "category": "executor_config", "detail": "Codex rejected the configured model.",
        }
        self.assertEqual(self.sched.submit_report(report)["task_status"], "NEEDS_DECISION")
        self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], 1)
        task = self.task("t1")
        self.assertEqual((task["max_retries"], task["attempt_no"], task["environment_retries"]), (2, 2, 0))

        self.sched.retry_failed_task(project_id=PID, task_id="t1", next_target_agent="replacement")
        (replacement,) = self.sched.claim_tasks(node_id="node-2", executor_ids=["replacement"])
        self.assertEqual(replacement["attempt_no"], 3)
        report = make_report(replacement, idempotency_key="last", status="FAILED_EXECUTOR")
        self.assertEqual(self.sched.submit_report(report)["task_status"], "FAILED_EXHAUSTED")
        self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], 2)

    def test_paused_executor_is_never_leased_a_task(self) -> None:
        self.submit("t1", "t2")
        (first,) = self.claim()
        report = make_report(first, idempotency_key="login", status="FAILED_ENVIRONMENT", verification_results=[])
        report["environment_failure"] = {
            "deterministic": True, "category": "login", "detail": "Codex requires CLI login.",
        }
        self.sched.submit_report(report)
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.task("t2")["status"], "QUEUED")
        # A local executor with the same ID on another node is independently eligible.
        (other,) = self.sched.claim_tasks(node_id="node-2", executor_ids=[WORKER])
        self.assertEqual(other["task_spec"]["task_id"], "t2")

    def test_same_worker_exception_twice_stops_requeue_for_a_decision(self) -> None:
        # (7) B79: a Worker bug fails every re-dispatch the same way; the second identical one stops the loop.
        self.submit("t1")
        summary = "Worker exception [AttributeError at worktree_manager.py:_git]: 'NoneType' has no attribute 'x'"
        for key, expected in (("w1", "QUEUED"), ("w2", "NEEDS_DECISION")):
            with self.storage.transaction() as conn:
                conn.execute("UPDATE tasks SET not_before = NULL WHERE task_id = 't1'")
            (claim,) = self.claim()
            response = self.sched.submit_report(make_report(
                claim, idempotency_key=key, status="FAILED_ENVIRONMENT", summary=summary, verification_results=[],
            ))
            self.assertEqual(response["task_status"], expected)
        self.assertEqual(self.task("t1")["environment_retries"], 1)
        self.assertEqual(self.claim(), [])

    def test_reports_preserve_budgets_and_pause_after_two_backed_off_retries(self) -> None:
        self.submit("t1", "t2")
        with patch("ma_broker.scheduling.dispatch.time.time", return_value=time.time()) as clock:
            now = clock.return_value
            (first,) = self.claim()
            self.sched.submit_report(make_report(first, idempotency_key="real", status="TIMED_OUT"))
            for retry, delay in enumerate((60, 120, 0)):
                (claim,) = self.claim()
                self.assertEqual(claim["task_spec"]["task_id"], "t1")
                report = make_report(
                    claim, idempotency_key=f"env{retry}", status="FAILED_ENVIRONMENT",
                    summary="Codex authentication failed. Check CLI login credentials.", verification_results=[],
                )
                response = self.sched.submit_report(report)
                self.assertEqual(response, self.sched.submit_report(report))
                task = self.task("t1")
                self.assertEqual(task["max_retries"] - task["attempt_no"], 0)
                self.assertEqual(task["environment_retries"], min(retry + 1, 2))
                run = self.sched.get_run(self.run_id)
                self.assertEqual(run["total_attempts"], 1)
                self.assertEqual(run["consecutive_failures"], 1)
                self.assertEqual(self.sched.get_project(PID)["consecutive_failures"], 1)
                self.assertEqual(self.sched.get_project(PID)["circuit_state"], "CLOSED")
                if delay:
                    self.assertEqual(task["not_before"], now + delay)
                    clock.return_value = now + delay - 1
                    # A separate queued task remains eligible during the back-off.
                    if retry == 0:
                        (other,) = self.sched.claim_tasks(node_id="node-2", executor_ids=[WORKER])
                        self.assertEqual(other["task_spec"]["task_id"], "t2")
                        self.assertEqual(self.claim(), [])  # Run limit is reserved while t2 is in flight.
                        self.sched.submit_report(make_report(
                            other, idempotency_key="other-env", status="FAILED_ENVIRONMENT",
                        ))
                        self.sched.cancel_task(project_id=PID, task_id="t2")
                    else:
                        self.assertEqual(self.claim(), [])
                    now += delay
                    clock.return_value = now
                else:
                    self.assertEqual(run["status"], "PAUSED_ENVIRONMENT")
                    self.assertIn("resume", run["paused_reason"])
                    self.assertEqual(self.claim(2), [])

        types = [evt["event_type"] for evt in self.sched.list_events_since(project_id=PID)]
        self.assertEqual(types.count("task.failed_retryable"), 1)
        self.assertEqual(types.count("task.environment_retry"), 3)
        self.assertEqual(types.count("run.paused_environment"), 1)
        self.assertNotIn("task.environment_retry", ACTIONABLE_EVENT_TYPES)
        self.assertIn("run.paused_environment", ACTIONABLE_EVENT_TYPES)
        (project,) = self.sched.list_projects()
        self.assertEqual(project["active_run"], {"run_id": self.run_id, "status": "PAUSED_ENVIRONMENT"})
        self.sched.resume_run(project_id=PID, run_id=self.run_id)
        run = self.sched.get_run(self.run_id)
        self.assertEqual(run["status"], "ACTIVE")
        self.assertIsNone(run["paused_reason"])
        self.assertEqual(self.task("t1")["environment_retries"], 0)
        self.assertTrue(self.sched.resume_node_executor("node-1", WORKER)["resumed"])
        (resumed,) = self.claim()
        self.sched.submit_report(make_report(resumed, idempotency_key="final-real", status="FAILED_EXECUTOR"))
        self.assertEqual(self.task("t1")["status"], "FAILED_EXHAUSTED")

    def test_default_environment_cap_and_maximum_delay(self) -> None:
        self.sched.register_project(sample_project_cfg(PID))
        self.submit("t1")
        with patch("ma_broker.scheduling.dispatch.time.time", return_value=time.time()) as clock:
            for retry, delay in enumerate((60, 120, 240, 480, 900)):
                (claim,) = self.sched.claim_tasks(node_id=f"node-{retry // 3 + 1}", executor_ids=[WORKER])
                self.sched.submit_report(make_report(claim, idempotency_key=f"default{retry}", status="FAILED_ENVIRONMENT"))
                self.assertEqual(self.task("t1")["not_before"], clock.return_value + delay)
                clock.return_value += delay
            (claim,) = self.sched.claim_tasks(node_id="node-2", executor_ids=[WORKER])
            self.sched.submit_report(make_report(claim, idempotency_key="default-cap", status="FAILED_ENVIRONMENT"))
            self.assertEqual(self.task("t1")["environment_retries"], 5)
            self.assertEqual(self.sched.get_run(self.run_id)["status"], "PAUSED_ENVIRONMENT")

    def test_dead_node_lease_refunds_attempt_and_backs_off(self) -> None:
        self.register()
        self.submit("t1")
        (claim,) = self.claim()
        now = time.time() + 61
        (reaped,) = self.sched.reap_expired_leases(now_ts=now)
        self.assertEqual(reaped["new_status"], "QUEUED")
        task = self.task("t1")
        self.assertEqual(task["max_retries"], 3)
        self.assertEqual(task["not_before"], now + 60)
        self.assertEqual(self.sched.get_run(self.run_id)["consecutive_failures"], 0)
        self.assertEqual(self.claim(), [])
        attempt = self.storage.query_one("SELECT * FROM attempts WHERE lease_id = ?", (claim["lease_id"],))
        self.assertEqual(attempt["status"], "FAILED_ENVIRONMENT")

    def test_live_node_lease_failures_trip_the_breaker(self) -> None:
        self.register()
        self.submit("t1")
        for _ in (1, 2):
            (claim,) = self.claim()
            self.expire_lease(claim)
            self.sched.reap_expired_leases()
        task = self.task("t1")
        self.assertEqual(task["status"], "FAILED_EXHAUSTED")
        self.assertEqual(task["max_retries"], 2)
        self.assertEqual(task["environment_retries"], 0)
        self.assertEqual(self.sched.get_run(self.run_id)["consecutive_failures"], 2)
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "OPEN")

    def test_registration_reclaims_only_abandoned_leases_for_the_registering_node(self) -> None:
        self.submit("abandoned", "retained")
        claims = {claim["task_spec"]["task_id"]: claim for claim in self.claim(2)}
        old_id = claims["abandoned"]["lease_id"]
        retained_id = claims["retained"]["lease_id"]
        self.register()  # A legacy client supplies no lease inventory.
        self.assertEqual(self.task("abandoned")["current_lease_id"], old_id)
        self.register(node_id="node-2", active_lease_ids=[])
        self.assertEqual(self.task("abandoned")["current_lease_id"], old_id)
        for _ in range(2):
            self.register(active_lease_ids=[retained_id])
        self.assertEqual(self.task("retained")["current_lease_id"], retained_id)
        task = self.task("abandoned")
        self.assertEqual((task["status"], task["attempt_no"], task["environment_retries"]), ("QUEUED", 2, 1))
        self.assertGreater(task["not_before"], time.time())
        self.assertEqual(self.sched.get_run(self.run_id)["consecutive_failures"], 0)
        with self.assertRaises(StateConflictError):
            self.sched.submit_report(make_report(claims["abandoned"], idempotency_key="old"))


    def test_paired_registration_can_only_reclaim_its_own_leases(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        token = self.sched.create_pairing_token(label="second node")["pairing_token"]
        paired = self.sched.pair_worker_node(pairing_token=token, node_id="node-2")
        app = create_broker_app(self.sched.config, storage=self.storage, scheduler=self.sched)
        transport = httpx.ASGITransport(app=app)
        daemon = WorkerDaemon(
            WorkerConfig(
                node_id="node-2", broker_url="http://localhost", local_root=Path(self._tmp.name) / "node-2",
                worker_token_ref=f"literal:{paired['worker_token']}", hmac_secret_ref=f"literal:{paired['hmac_secret']}",
            ),
            adapters={}, transport=transport,
        )

        async def register() -> None:
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                response = await daemon._post_signed(client, "/api/v1/worker/register", {
                    "schema_version": "1.0", "node_id": "node-1", "host_os": "linux",
                    "reported_at": utc_now_iso(), "executors": [], "active_lease_ids": [],
                })
                self.assertEqual(response.status_code, 403)
                response = await daemon._post_signed(client, "/api/v1/worker/claim", {
                    "node_id": "node-1", "executor_ids": [WORKER], "max_items": 1,
                })
                self.assertEqual(response.status_code, 403, "claims, too, only for its own node (F05)")
            self.assertTrue((await daemon.register_node())["registered"])

        asyncio.run(register())
        self.assertEqual(self.task("t1")["current_lease_id"], claim["lease_id"])


class VerificationPreflightTests(InvariantTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = MockAdapter(WORKER)
        paired = self.sched.pair_worker_node(
            pairing_token=self.sched.create_pairing_token(label="preflight")["pairing_token"],
            node_id="node-1",
        )
        self.sched.upsert_node_executor("node-1", {"agent_id": WORKER, "executor_type": "mock"})
        app = create_broker_app(self.sched.config, storage=self.storage, scheduler=self.sched)
        self.daemon = WorkerDaemon(
            WorkerConfig(
                node_id="node-1", broker_url="http://localhost", local_root=Path(self._tmp.name) / "worker",
                worker_token_ref=f"literal:{paired['worker_token']}", hmac_secret_ref=f"literal:{paired['hmac_secret']}",
            ),
            adapters={WORKER: self.adapter}, transport=httpx.ASGITransport(app=app),
        )

    def test_missing_required_program_blocks_before_worktree_or_executor(self) -> None:
        program = "ma-missing-verification-tool"
        verify_cmd = (
            f'set SAMPLE=test && set "FLAG=with spaces" && {program} --check'
            if os.name == "nt"
            else f'export SAMPLE=test && FLAG="with spaces" {program} --check'
        )
        self.submit("t1", verify_shell=True, verify_cmd=verify_cmd)
        (claim,) = asyncio.run(self.daemon.claim_available_tasks())
        with (
            patch.object(self.daemon.worktree_mgr, "prepare_worktree") as prepare,
            patch.object(self.adapter, "start") as start,
        ):
            result = asyncio.run(self.daemon.process_claimed_task(claim))
        prepare.assert_not_called()
        start.assert_not_called()
        self.assertEqual(result["report"]["status"], "BLOCKED_NEEDS_DECISION")
        self.assertEqual(result["report"]["blockers"], [
            f"verification command '{program}' not found on worker node-1/{WORKER}",
        ])
        self.assertEqual(result["report"]["verification_results"], [])
        self.assertEqual(result["broker_response"]["task_status"], "NEEDS_DECISION")
        self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")
        self.assertEqual(self.daemon._active_lease_ids, set())
        self.assertEqual(self.daemon._inflight[WORKER], 0)

    def test_present_programs_and_builtins_pass_preflight(self) -> None:
        verify_cmd = (
            f'echo "&&" literal&&set "FLAG=a && b"&&set OTHER=1&&"{sys.executable}" -V||ver& git --version | echo'
            if os.name == "nt"
            else f'echo "&&" literal&&FLAG="a && b" OTHER=1 "{sys.executable}" -V||true; git --version | echo'
        )
        self.submit("t1", verify_shell=True, verify_cmd=verify_cmd)
        (claim,) = asyncio.run(self.daemon.claim_available_tasks())
        claim["task_spec"]["verification"]["commands"].append({
            "name": "optional", "cmd": "ma-missing-optional-tool", "required": False,
        })
        with (
            patch.object(self.daemon, "_execute_claimed_task") as execute,
            patch.object(self.daemon, "_queue_account_probe"),
        ):
            asyncio.run(self.daemon.process_claimed_task(claim))
        execute.assert_awaited_once_with(claim, self.adapter)


class HygieneFixRoundTests(InvariantTestCase):
    guardrails = {"max_diff_lines_per_task": 100}

    def run_hygiene_task(
        self, *, repair: bool, verification_first: bool = False, diff_overrun: bool = False,
    ) -> tuple[dict, list[str], str]:
        credential = " ".join(("Bearer", "fixture-" + "token-1234"))

        class HygieneAdapter(MockAdapter):
            async def _perform_work(self, handle: ExecutionHandle, is_followup: bool = False) -> ExecutionEvent:
                if diff_overrun:
                    contents = "header\n" * 101
                elif repair and is_followup:
                    contents = "header\n"
                else:
                    contents = f"header\n+++ {credential}\n"
                (handle.invocation.worktree_path / "fixture.txt").write_text(contents, encoding="utf-8")
                if verification_first and is_followup:
                    (handle.invocation.worktree_path / "ready").touch()
                return ExecutionEvent(kind="finished", message="Fixture written")

        command = (
            "from pathlib import Path; assert Path('ready').is_file()"
            if verification_first
            else "from pathlib import Path; assert Path('fixture.txt').is_file()"
        )
        self.submit("t1", verify_cmd=f'"{sys.executable}" -c "{command}"')
        (claim,) = self.claim()
        if verification_first:
            # Exercise silent failure feedback before the required check stops the run.
            claim["task_spec"]["verification"]["commands"].insert(0, {
                "name": "silent-check",
                "cmd": f'"{sys.executable}" -c "from pathlib import Path; raise SystemExit(0 if Path(\'ready\').is_file() else 7)"',
                "required": False,
            })
        adapter = HygieneAdapter(WORKER)
        daemon = WorkerDaemon(
            WorkerConfig(node_id="node-1", local_root=Path(self._tmp.name) / "worker"),
            adapters={WORKER: adapter},
        )
        bare_repo = self.sched.config.bare_repos_dir / f"{PID}.git"
        prepare_worktree = daemon.worktree_mgr.prepare_worktree
        with (
            patch.object(daemon.worktree_mgr, "prepare_worktree",
                         side_effect=lambda **kwargs: prepare_worktree(**{**kwargs, "remote_url": str(bare_repo)})),
            patch.object(daemon, "_send_heartbeat"),
            patch.object(daemon, "_upload_artifacts_typed", return_value=[]),
            patch.object(daemon, "_submit_report_with_spool", side_effect=self.sched.submit_report),
            patch.object(daemon, "_queue_account_probe"),
            patch.object(adapter, "start", wraps=adapter.start) as start,
            patch.object(adapter, "send_followup", wraps=adapter.send_followup) as followup,
            patch.object(daemon.harness, "run_checks", wraps=daemon.harness.run_checks) as verify,
        ):
            report = asyncio.run(daemon.process_claimed_task(claim))["report"]
        start.assert_awaited_once()
        self.assertEqual(verify.await_count, followup.await_count + 1)
        first_handle = followup.await_args_list[0].args[0]
        self.assertEqual(first_handle.invocation.attempt_no, 1)
        for call in followup.await_args_list:
            self.assertIs(call.args[0], first_handle)
        self.assertEqual(self.storage.query_all("SELECT attempt_no FROM attempts WHERE task_id = 't1'"),
                         [{"attempt_no": 1}])
        git = report["git"]
        remote_head = subprocess.run(
            ["git", "-C", str(bare_repo), "rev-parse", "--verify", f"refs/heads/{git['branch']}"],
            capture_output=True, text=True,
        )
        self.assertEqual(remote_head.returncode == 0, git["pushed"])
        if git["pushed"]:
            self.assertEqual(remote_head.stdout.strip(), git["head_commit"])
        return report, [call.args[1] for call in followup.await_args_list], credential

    def test_corrected_hygiene_passes_in_the_same_attempt(self) -> None:
        report, (feedback,), credential = self.run_hygiene_task(repair=True)
        self.assertEqual(report["status"], "SUCCESS")
        self.assertEqual(report["local_fix_rounds_used"], 1)
        self.assertTrue(report["git"]["pushed"])
        self.assertEqual(report["verification_results"][0]["exit_code"], 0)
        self.assertEqual(report["hygiene_checks"]["findings"], [])
        self.assertIn('{"path": "fixture.txt", "line": 2, "rule": "bearer_token"}', feedback)
        self.assertNotIn(credential, feedback)

    def test_persistent_hygiene_failure_is_reported_without_secret_material(self) -> None:
        report, feedback, credential = self.run_hygiene_task(repair=False)
        self.assertEqual(report["status"], "FAILED_HYGIENE")
        self.assertEqual(report["local_fix_rounds_used"], 2)
        self.assertFalse(report["git"]["pushed"])
        self.assertEqual(report["git"]["head_commit"], report["git"]["base_commit"])
        findings = [{"path": "fixture.txt", "line": 2, "rule": "bearer_token"}]
        self.assertEqual(report["hygiene_checks"]["findings"], findings)
        (event,) = [
            compact_event(event) for event in self.sched.list_events_since(project_id=PID)
            if event["event_type"] == "task.failed_retryable"
        ]
        self.assertEqual(event["digest"]["hygiene_findings"], findings)
        for payload in (json.dumps(report), json.dumps(event), *feedback):
            self.assertNotIn(credential.split()[1], payload)

    def test_persistent_diff_size_overrun_publishes_branch_after_fix_budget(self) -> None:
        report, feedback, _ = self.run_hygiene_task(repair=False, diff_overrun=True)
        self.assertEqual(report["status"], "FAILED_HYGIENE")
        self.assertEqual(report["local_fix_rounds_used"], 2)
        self.assertTrue(report["git"]["pushed"])
        self.assertEqual(report["verification_results"][0]["exit_code"], 0)
        self.assertFalse(report["hygiene_checks"]["diff_size_passed"])
        finding = {"total_additions": 101, "total_deletions": 0, "limit_lines": 100}
        self.assertEqual(report["hygiene_checks"]["findings"], [finding])
        for prompt in feedback:
            self.assertIn(json.dumps(finding), prompt)

    def test_verification_and_hygiene_share_the_fix_budget(self) -> None:
        report, (first, second), _ = self.run_hygiene_task(repair=False, verification_first=True)
        self.assertEqual(report["status"], "FAILED_HYGIENE")
        self.assertEqual(report["local_fix_rounds_used"], 2)
        silent_check, unit_tests = report["verification_results"]
        self.assertEqual(unit_tests["exit_code"], 0)
        self.assertEqual(silent_check["exit_code"], 0)
        self.assertTrue(first.startswith(VERIFY_FIX_INTRO))
        self.assertIn(f"[unit-tests] exit=1\n{unit_tests['cmd']}\n", first)
        self.assertIn("AssertionError", first)
        self.assertIn(f"[silent-check] exit=7\n{silent_check['cmd']}\n(no output)", first)
        self.assertIn('"rule": "bearer_token"', second)


class WorkerEnvironmentReportTests(InvariantTestCase):
    def test_cli_signatures_and_launch_failures_become_bounded_reports(self) -> None:
        cli_error = json.dumps({"type": "turn.failed", "error": {"message": "status code: 401"}})
        agy_error = json.dumps({"event": "error", "message": "HTTP 403 Forbidden"})
        successful_turn = json.dumps({"type": "turn.completed"})
        tool_output = json.dumps({"type": "item.completed", "item": {
            "type": "command_execution", "aggregated_output": "HTTP 401 Unauthorized", "exit_code": 1,
        }})
        signature_cases = (
            (CodexCliAdapter, ["workspace routing discovery failed"], 1, "FAILED_ENVIRONMENT"),
            (CodexCliAdapter, ["Reconnecting... 1/5", "Reconnecting... 2/5"], 1, "FAILED_ENVIRONMENT"),
            (CodexCliAdapter, [cli_error], 1, "FAILED_ENVIRONMENT"),
            (CodexCliAdapter, ["Reconnecting... 1/5"], 1, "FAILED_EXECUTOR"),
            (CodexCliAdapter, [tool_output], 1, "FAILED_EXECUTOR"),
            (CodexCliAdapter, ["connection refused", successful_turn], 0, "SUCCESS"),
            (CodexCliAdapter, None, 0, "FAILED_ENVIRONMENT"),
            (AgyCliOrSdkAdapter, [agy_error], 1, "FAILED_ENVIRONMENT"),
            (AgyCliOrSdkAdapter, ["Please log in to continue"], 0, "FAILED_ENVIRONMENT"),
            (AgyCliOrSdkAdapter, ["getaddrinfo ENOTFOUND"], 1, "FAILED_ENVIRONMENT"),
            (AgyCliOrSdkAdapter, ["connection timed out"], 1, "FAILED_ENVIRONMENT"),
            (AgyCliOrSdkAdapter, ["ordinary compiler error"], 1, "FAILED_EXECUTOR"),
            (AgyCliOrSdkAdapter, None, 0, "FAILED_ENVIRONMENT"),
        )
        worktree = Path(self._tmp.name)
        hygiene = HygieneResult(
            path_policy_passed=True, path_violations=[], secret_scan_passed=True,
            secret_findings_count=0, diff_size_passed=True,
        )
        for index, (adapter_type, lines, exit_code, expected) in enumerate(signature_cases):
            with self.subTest(adapter=adapter_type.__name__, lines=lines):
                task_id = f"cli-{index}"
                self.submit(task_id, sandbox_mode="read-only")
                (claim,) = self.claim()
                adapter = adapter_type(WORKER)
                daemon = WorkerDaemon(WorkerConfig(node_id="node-1", local_root=worktree / "worker"),
                                      adapters={WORKER: adapter})
                command = [str(worktree / "missing-binary")]
                if lines is not None:
                    code = "import sys; print(" + repr("\n".join(lines)) + f"); sys.exit({exit_code})"
                    command = [sys.executable, "-c", code]
                with (
                    patch.object(adapter, "build_command", return_value=command),
                    patch.object(daemon.worktree_mgr, "prepare_worktree", return_value=(worktree, claim["branch"])),
                    patch.object(daemon.worktree_mgr, "run_hygiene_checks", return_value=hygiene),
                    patch.object(daemon.worktree_mgr, "cleanup_worktree"),
                    patch.object(daemon, "_send_heartbeat"),
                    patch.object(daemon, "_upload_artifacts_typed", return_value=[]),
                    patch.object(daemon, "_submit_report_with_spool", return_value={}),
                    patch.object(daemon, "_queue_account_probe"),
                ):
                    claim["task_spec"]["verification"]["commands"] = []
                    report = asyncio.run(daemon.process_claimed_task(claim))["report"]
                self.assertEqual(report["status"], expected)
                self.assertEqual(adapter.current_load, 0)
                self.assertEqual(daemon._active_lease_ids, set())
                if expected == "FAILED_ENVIRONMENT":
                    self.assertLess(len(report["summary"]), 150)
                    self.assertIn("Check", report["summary"])
                    self.assertNotIn("missing-binary", report["summary"])
                self.sched.cancel_task(project_id=PID, task_id=task_id)


class ControlPlaneCarriesNoContentTests(InvariantTestCase):
    """Invariant 4 for what the operator adds to a message (F84)."""

    def test_an_added_file_is_only_referred_to_in_events_turns_and_the_database(self) -> None:
        content = b"\x89PNG\r\n\x1a\n" + b"seen-on-the-screen"

        async def upload():
            yield content

        self.sched.create_brain(brain_id="planner", name="P", project_ids=[PID])
        self.sched.register_worker({
            "schema_version": "1.0", "node_id": "node-p", "host_os": "linux", "reported_at": utc_now_iso(),
            "worker_capabilities": ["brain.turn_files"],
            "executors": [{"agent_id": "planner", "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
                           "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0}],
        })
        self.sched.set_brain_managed("planner", enabled=True, workdir="/work")
        talk = self.sched.create_conversation(project_id=PID, brain_id="planner")["conversation_id"]
        file = asyncio.run(self.sched.store_message_file(PID, "a.png", upload()))
        self.sched.post_conversation_message(talk, "look", file_ids=[file["file_id"]])
        (turn,) = self.sched.schedule_brain_turns()
        self.assertEqual([item["file_id"] for item in self.sched.get_diagnostic(turn["diag_id"])["payload"]["files"]],
                         [file["file_id"]])
        self.assertNotIn("seen-on-the-screen", "\n".join(self.storage._conn.iterdump()))


class TaskClosureTests(InvariantTestCase):
    guardrails = {"max_retries_per_task": 1, "max_consecutive_failures": 10}

    def completion_event(self) -> dict:
        (completed,) = self.storage.query_all(
            "SELECT event_json FROM events WHERE run_id = ? AND event_type = 'run.completed'", (self.run_id,),
        )
        return self.storage.loads(completed["event_json"])

    def test_accepted_task_rejects_both_cancel_and_drop(self) -> None:
        self.submit("t1", sandbox_mode="read-only")
        (claim,) = self.claim()
        report = make_report(claim, idempotency_key="accepted")
        report["git"]["pushed"] = False
        self.sched.submit_report(report)
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")
        self.assertEqual(self.completion_event()["severity"], "SUCCESS")
        for close in (self.sched.cancel_task, self.sched.drop_task):
            with self.subTest(operation=close.__name__):
                with self.assertRaisesRegex(StateConflictError, "ACCEPTED"):
                    close(project_id=PID, task_id="t1")
                self.assertEqual(self.task("t1")["status"], "ACCEPTED")

    def test_accepted_task_conflict_reaches_http_and_mcp_callers(self) -> None:
        self.submit("t1", sandbox_mode="read-only")
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="accepted-http"))
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        app = create_unified_app(self.sched.config, auto_seed_project=False)
        self.addCleanup(app.state.storage.close)

        async def check_callers() -> None:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                for path in ("/api/v1/brain/tasks/t1/cancel", "/api/live/tasks/t1/drop"):
                    with self.subTest(path=path):
                        response = await client.post(path, json={"project_id": PID})
                        self.assertEqual(response.status_code, 409, response.text)
                        self.assertIn("ACCEPTED", response.json()["detail"])
            mcp = create_mcp_server(BrokerBrainClient(scheduler=self.sched))
            with self.assertRaisesRegex(ToolError, "ACCEPTED"):
                await mcp.call_tool("cancel_task", {"project_id": PID, "task_id": "t1"})

        asyncio.run(check_callers())
        self.assertEqual(self.task("t1")["status"], "ACCEPTED")

    def test_cancel_cannot_overtake_an_accept_in_git_merge(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="merging"))
        merging = threading.Event()
        finish_merge = threading.Event()

        def merge(**kwargs) -> MergeOutcome:
            merging.set()
            self.assertTrue(finish_merge.wait(timeout=5))
            return MergeOutcome(merged=True, integration_commit="merged-head")

        with patch("ma_broker.scheduling.review.accept_and_merge_branch", side_effect=merge):
            with ThreadPoolExecutor(max_workers=2) as pool:
                accepted = pool.submit(self.sched.accept_and_merge_task, project_id=PID, task_id="t1")
                self.assertTrue(merging.wait(timeout=5))
                cancelled = pool.submit(self.sched.cancel_task, project_id=PID, task_id="t1")
                try:
                    with self.assertRaises(TimeoutError):
                        cancelled.result(timeout=0.2)
                finally:
                    finish_merge.set()
                self.assertTrue(accepted.result(timeout=5)["merged"])
                with self.assertRaisesRegex(StateConflictError, "ACCEPTED"):
                    cancelled.result(timeout=5)
        self.assertEqual(self.task("t1")["status"], "ACCEPTED")

    def test_cancel_and_drop_close_attempts_and_complete_the_run(self) -> None:
        self.submit("cancelled", "dropped")
        claims = {claim["task_spec"]["task_id"]: claim for claim in self.claim(2)}
        for task_id, close, status, run_status in (
            ("cancelled", self.sched.cancel_task, "CANCELLED", "ACTIVE"),
            ("dropped", self.sched.drop_task, "DROPPED", "COMPLETED"),
        ):
            with self.subTest(operation=close.__name__):
                close(project_id=PID, task_id=task_id)
                task = self.task(task_id)
                self.assertEqual(task["status"], status)
                self.assertIsNone(task["current_lease_id"])
                lease_id = claims[task_id]["lease_id"]
                attempt = self.storage.query_one("SELECT * FROM attempts WHERE lease_id = ?", (lease_id,))
                self.assertEqual(attempt["status"], status)
                self.assertEqual(attempt["finished_at"], task["updated_at"])
                with self.assertRaisesRegex(StateConflictError, "invalid lease"):
                    self.sched.submit_report(make_report(claims[task_id], idempotency_key=task_id))
                self.assertEqual(self.sched.get_run(self.run_id)["status"], run_status)
                for repeat in (self.sched.cancel_task, self.sched.drop_task):
                    with self.assertRaisesRegex(StateConflictError, status):
                        repeat(project_id=PID, task_id=task_id)
        self.assertTrue(self.sched.get_run(self.run_id)["finished_at"])
        event = self.completion_event()
        self.assertEqual(event["severity"], "WARN")
        self.assertIn("1 dropped task(s): dropped", event["summary"])
        self.assertEqual(event["payload"]["dropped_task_ids"], ["dropped"])
        self.assertEqual(event["payload"]["exhausted_task_ids"], [])

    def test_dropping_all_tasks_keeps_the_run_open_for_replacement_work(self) -> None:
        self.submit("first", "last")
        for task_id in ("first", "last"):
            self.sched.drop_task(project_id=PID, task_id=task_id)
            self.assertEqual(self.task(task_id)["status"], "DROPPED")
        run = self.sched.get_run(self.run_id)
        self.assertEqual(run["status"], "ACTIVE")
        self.assertIsNone(run["finished_at"])
        self.assertIsNone(self.storage.query_one(
            "SELECT 1 FROM events WHERE run_id = ? AND event_type = 'run.completed'", (self.run_id,),
        ))
        self.assertEqual(self.submit("replacement")["queued_task_ids"], ["replacement"])

    def test_dropping_the_last_open_task_completes_a_run_with_an_accepted_task(self) -> None:
        self.submit("accepted", sandbox_mode="read-only")
        self.submit("dropped", depends_on=["accepted"])
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="accepted-before-drop"))
        self.sched.accept_and_merge_task(project_id=PID, task_id="accepted")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "ACTIVE")
        self.sched.drop_task(project_id=PID, task_id="dropped")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")
        self.assertEqual(self.completion_event()["payload"]["dropped_task_ids"], ["dropped"])

    def test_cancel_settles_run_with_only_terminal_tasks_remaining(self) -> None:
        self.submit("exhausted", "last")
        claims = {claim["task_spec"]["task_id"]: claim for claim in self.claim(2)}
        self.sched.submit_report(make_report(
            claims["exhausted"], idempotency_key="exhausted", status="FAILED_VERIFICATION",
        ))
        with self.assertRaisesRegex(StateConflictError, "FAILED_EXHAUSTED"):
            self.sched.cancel_task(project_id=PID, task_id="exhausted")
        self.sched.cancel_task(project_id=PID, task_id="last")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")
        event = self.completion_event()
        self.assertEqual(event["severity"], "WARN")
        self.assertIn("1 exhausted task(s): exhausted", event["summary"])
        self.assertEqual(event["payload"]["exhausted_task_ids"], ["exhausted"])
        self.assertEqual(event["payload"]["dropped_task_ids"], [])

    def test_exhausted_task_can_only_be_dropped(self) -> None:
        # The inbox offers "drop" for a task whose retries ran out: the one way out of that final state.
        self.submit("exhausted")
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="exhausted", status="FAILED_VERIFICATION"))
        self.assertEqual(self.task("exhausted")["status"], "FAILED_EXHAUSTED")
        with self.assertRaisesRegex(StateConflictError, "FAILED_EXHAUSTED"):
            self.sched.cancel_task(project_id=PID, task_id="exhausted")
        self.sched.drop_task(project_id=PID, task_id="exhausted")
        self.assertEqual(self.task("exhausted")["status"], "DROPPED")
        with self.assertRaisesRegex(StateConflictError, "DROPPED"):
            self.sched.drop_task(project_id=PID, task_id="exhausted")

    def test_accept_settles_run_with_exhausted_and_dropped_tasks(self) -> None:
        self.submit("accepted", "exhausted", "dropped", sandbox_mode="read-only")
        claims = {claim["task_spec"]["task_id"]: claim for claim in self.claim(3)}
        self.sched.submit_report(make_report(
            claims["exhausted"], idempotency_key="exhausted", status="FAILED_VERIFICATION",
        ))
        self.sched.drop_task(project_id=PID, task_id="dropped")
        self.sched.submit_report(make_report(claims["accepted"], idempotency_key="accepted"))
        self.sched.accept_and_merge_task(project_id=PID, task_id="accepted")

        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")
        event = self.completion_event()
        self.assertEqual(event["severity"], "WARN")
        self.assertEqual(event["payload"]["exhausted_task_ids"], ["exhausted"])
        self.assertEqual(event["payload"]["dropped_task_ids"], ["dropped"])

    def test_retry_of_cancelled_task_reopens_the_completed_run(self) -> None:
        self.submit("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")
        self.assertEqual(self.completion_event()["severity"], "SUCCESS")
        self.sched.retry_failed_task(project_id=PID, task_id="t1")
        self.assertIsNone(self.sched.get_run(self.run_id)["finished_at"])
        (claim,) = self.claim()
        self.assertEqual(claim["attempt_no"], 2)


class ConsecutiveFailureCircuitTests(InvariantTestCase):
    guardrails = {"max_retries_per_task": 9, "max_consecutive_failures": 2}

    def test_circuit_opens_and_freezes_dispatch_until_resumed(self) -> None:
        self.submit("t1", "t2")
        failing = {**passing_result(), "passed": False, "exit_code": 1}
        for i in (1, 2):
            (c,) = self.claim()
            self.sched.submit_report(
                make_report(c, idempotency_key=f"f{i}", status="FAILED_VERIFICATION", verification_results=[failing])
            )
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "OPEN")
        self.assertEqual(self.claim(2), [], "an open circuit dispatches nothing")
        self.sched.resume_run(project_id=PID, run_id=self.run_id)
        self.assertEqual(len(self.claim(2)), 2)


class ReadOnlyFailureTests(InvariantTestCase):
    guardrails = {"max_retries_per_task": 3}

    def test_a_verify_only_task_ends_with_its_failed_checks(self) -> None:
        """B133: its executor may change nothing, so the same commands would only fail again."""
        spec = sample_task(project_id=PID, run_id=self.run_id, task_id="look", title="Look", sandbox_mode="read-only")
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[{**spec, "task_type": "VERIFY"}])
        (claim,) = self.claim()
        failing = {**passing_result(), "passed": False, "exit_code": 1}
        result = self.sched.submit_report(
            make_report(claim, idempotency_key="look-a1", status="FAILED_VERIFICATION", verification_results=[failing])
        )
        self.assertEqual((result["task_status"], self.claim()), ("FAILED_EXHAUSTED", []))


class AtomicClaimTests(InvariantTestCase):
    def test_same_batch_overlapping_tasks_wait_in_submission_order(self) -> None:
        first_id, later_id = "zz-first", "aa-later"
        first, later = [
            sample_task(project_id=PID, run_id=self.run_id, task_id=task_id, title=task_id)
            for task_id in (first_id, later_id)
        ]
        first["scope"] = {"paths": ["src/**"]}
        later["scope"] = {"paths": ["src/main.py"]}
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[first, later])
        self.assertEqual(self.task(first_id)["created_at"], self.task(later_id)["created_at"])

        (claim,) = self.claim(2)
        self.assertEqual(claim["task_spec"]["task_id"], first_id)
        self.assertEqual(self.task(later_id)["status"], "QUEUED")
        self.assertEqual(self.claim(), [])

        self.sched.submit_report(make_report(claim, idempotency_key=first_id))
        self.assertEqual(self.claim(), [])
        with patch("ma_broker.scheduling.review.accept_and_merge_branch",
                   return_value=MergeOutcome(merged=True, integration_commit="merged-head")):
            self.assertTrue(self.sched.accept_and_merge_task(project_id=PID, task_id=first_id)["merged"])
        (released,) = self.claim()
        self.assertEqual(released["task_spec"]["task_id"], later_id)

    def test_concurrent_claims_never_hand_out_a_task_twice(self) -> None:
        ids = [f"t{i:02d}" for i in range(20)]
        self.submit(*ids)
        got: list[str] = []
        lock = threading.Lock()

        def worker() -> None:
            while True:
                batch = self.sched.claim_tasks(node_id="n", executor_ids=[WORKER], max_items=2)
                if not batch:
                    return
                with lock:
                    got.extend(c["task_spec"]["task_id"] for c in batch)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(sorted(got), ids)



class MergeConflictBaseTests(InvariantTestCase):
    """Conflict retries pin the current integration head, with or without a pushed attempt."""

    def _stuck_on(self, task_id: str, status: str) -> None:
        self.submit(task_id)
        self.claim()  # stores the base the first attempt used
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET status = ?, current_lease_id = NULL, base_commit = 'old-base' WHERE task_id = ?",
                (status, task_id),
            )
            conn.execute("UPDATE projects SET integration_commit = 'new-head' WHERE project_id = ?", (PID,))

    def test_reject_after_conflict_redoes_on_the_integration_head(self) -> None:
        self._stuck_on("t1", "MERGE_CONFLICT")
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="conflict")
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["base_commit"], "new-head")
        self.assertNotIn("task_context", claim)

    def test_retry_after_conflict_redoes_on_the_integration_head(self) -> None:
        self._stuck_on("t1", "MERGE_CONFLICT")
        self.sched.retry_failed_task(project_id=PID, task_id="t1")
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["base_commit"], "new-head")
        self.assertNotIn("merge_base_update", claim["task_context"])

    def test_retry_of_an_ordinary_failure_keeps_its_base(self) -> None:
        self._stuck_on("t1", "FAILED_RETRYABLE")
        self.sched.retry_failed_task(project_id=PID, task_id="t1")
        self.assertEqual(self.claim()[0]["task_spec"]["base_commit"], "old-base")



class RejectContinuesAttemptTests(InvariantTestCase):
    """B17: a rejected attempt is continued from its branch (and, on the same worker, its CLI session)."""

    def _submitted(self, *, session_id: str = "sess-1", pushed: bool = True) -> dict:
        self.submit("t1")
        (claim,) = self.claim()
        report = make_report(claim, idempotency_key="r1", summary="first try")
        report["session_id"] = session_id
        report["git"]["pushed"] = pushed
        report["git"]["head_commit"] = "1" * 40
        self.sched.submit_report(report)
        self.assertEqual(self.task("t1")["status"], "IN_REVIEW")
        return claim

    def _ctx(self) -> dict:
        return self.storage.loads(self.task("t1")["spec_json"])["context_pack"]

    def test_reject_resumes_branch_and_session_with_the_feedback(self) -> None:
        claim = self._submitted()
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="fix the edge case")
        ctx = self._ctx()
        self.assertEqual(ctx["resume_from_branch"], claim["branch"])
        self.assertEqual(ctx["resume_session_id"], "sess-1")
        self.assertEqual(ctx["followup_prompt"], "fix the edge case")
        self.assertEqual(ctx["previous_attempt_feedback"], "fix the edge case")
        self.assertEqual(ctx["previous_summary"], "first try")
        (next_claim,) = self.claim()
        self.assertEqual(next_claim["attempt_no"], 2)
        self.assertEqual(next_claim["task_spec"]["context_pack"]["resume_from_branch"], claim["branch"])

    def test_reassigned_reject_keeps_the_branch_but_not_the_session(self) -> None:
        claim = self._submitted()
        self.sched.reject_and_requeue_task(
            project_id=PID, task_id="t1", review_feedback="try elsewhere", next_target_agent="other-exec",
        )
        ctx = self._ctx()
        self.assertEqual(ctx["resume_from_branch"], claim["branch"])
        self.assertNotIn("resume_session_id", ctx)

    def test_unpushed_attempt_is_not_resumed_from_a_branch(self) -> None:
        self._submitted(pushed=False)
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="again")
        self.assertNotIn("resume_from_branch", self._ctx())

    def test_reject_after_merge_conflict_starts_fresh(self) -> None:
        self._submitted()
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'MERGE_CONFLICT' WHERE task_id = 't1'")
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="redo", fresh=True)
        ctx = self._ctx()
        for key in ("resume_from_branch", "resume_session_id", "followup_prompt"):
            self.assertNotIn(key, ctx)
        self.assertEqual(ctx["previous_attempt_feedback"], "redo")
        self.assertNotIn("task_context", self.claim()[0])

    def _accept_with_conflict(self) -> dict:
        claim = self._submitted()
        paths = [f"conflict-{i}.txt" for i in range(21)]
        with patch("ma_broker.scheduling.review.accept_and_merge_branch",
                   return_value=MergeOutcome(merged=False, conflict_files=paths)):
            self.assertEqual(self.sched.accept_and_merge_task(project_id=PID, task_id="t1")["conflict_files"], paths)
        with self.storage.transaction() as conn:
            conn.execute("UPDATE projects SET integration_commit = 'new-head' WHERE project_id = ?", (PID,))
        return claim

    def _conflict_at_limit(self) -> dict:
        first = self._accept_with_conflict()
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET max_retries = attempt_no WHERE task_id = 't1'")
        return first

    def test_reject_after_merge_conflict_continues_on_new_base(self) -> None:
        first = self._conflict_at_limit()
        result = self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="Preserve the validation")
        self.assertEqual(result["status"], "QUEUED")
        (claim,) = self.claim()
        self.assertEqual(claim["attempt_no"], 2)
        self.assertEqual(claim["task_spec"]["base_commit"], "new-head")
        self.assertEqual(
            claim["task_context"]["merge_base_update"], {"from_branch": first["branch"], "from_commit": "1" * 40},
        )
        ctx = claim["task_spec"]["context_pack"]
        self.assertNotIn("resume_from_branch", ctx)
        self.assertEqual(ctx["resume_session_id"], "sess-1")
        for fragment in ("Preserve the validation", "conflict-0.txt", "conflict-19.txt"):
            self.assertIn(fragment, ctx["followup_prompt"])
        self.assertNotIn("conflict-20.txt", ctx["followup_prompt"])
        self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], 2)

    def test_only_two_conflict_rejections_are_free_across_run_resume(self) -> None:
        self._conflict_at_limit()
        for attempt, expected in enumerate(("QUEUED", "QUEUED", "FAILED_EXHAUSTED"), 1):
            result = self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="resolve")
            self.assertEqual(result["status"], expected)
            if expected == "QUEUED":
                self.sched.resume_run(project_id=PID, run_id=self.run_id)
                (claim,) = self.claim()
                self.sched.submit_report(make_report(claim, idempotency_key=f"retry-{attempt}"))
                with patch("ma_broker.scheduling.review.accept_and_merge_branch",
                           return_value=MergeOutcome(merged=False, conflict_files=["a.txt"])):
                    self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        task = self.task("t1")
        self.assertEqual((task["conflict_retries"], task["max_retries"]), (2, 3))

    def test_fresh_conflict_rejection_uses_an_attempt(self) -> None:
        self._conflict_at_limit()
        result = self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="redo", fresh=True)
        self.assertEqual(result["status"], "FAILED_EXHAUSTED")
        self.assertEqual(self.task("t1")["conflict_retries"], 0)

    def test_ordinary_rejection_after_conflict_exhausts_budget(self) -> None:
        self._conflict_at_limit()
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="resolve")
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="resolved"))
        result = self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="revise")
        self.assertEqual(result["status"], "FAILED_EXHAUSTED")

    def test_executor_failure_after_conflict_exhausts_budget(self) -> None:
        self._conflict_at_limit()
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="resolve")
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="failed", status="FAILED_EXECUTOR"))
        self.assertEqual(self.task("t1")["status"], "FAILED_EXHAUSTED")

    def test_existing_task_starts_with_no_conflict_retries_after_migration(self) -> None:
        self.submit("t1")
        with self.storage.transaction() as conn:
            conn.execute("ALTER TABLE tasks DROP COLUMN conflict_retries")
        reopened = BrokerStorage(self.storage.db_path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.query_one("SELECT conflict_retries FROM tasks WHERE task_id = 't1'")["conflict_retries"], 0)

    def test_retry_after_merge_conflict_continues_from_another_node_without_its_session(self) -> None:
        first = self._accept_with_conflict()
        self.sched.retry_failed_task(project_id=PID, task_id="t1")
        (claim,) = self.sched.claim_tasks(node_id="node-2", executor_ids=[WORKER])
        self.assertEqual(claim["task_spec"]["base_commit"], "new-head")
        self.assertEqual(claim["task_context"]["merge_base_update"]["from_branch"], first["branch"])
        ctx = claim["task_spec"]["context_pack"]
        self.assertNotIn("resume_session_id", ctx)
        self.assertIn("conflict-0.txt", ctx["followup_prompt"])

    def test_fresh_retry_after_merge_conflict_discards_previous_attempt(self) -> None:
        self._accept_with_conflict()
        self.sched.retry_failed_task(project_id=PID, task_id="t1", fresh=True)
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["base_commit"], "new-head")
        self.assertNotIn("merge_base_update", claim["task_context"])
        self.assertNotIn("resume_session_id", claim["task_spec"]["context_pack"])

    def test_reject_needs_a_task_under_review(self) -> None:
        """F12: a leased, merged or closed task cannot be pushed back to the queue."""
        self.submit("t1")
        (claim,) = self.claim()
        with self.assertRaisesRegex(StateConflictError, "is LEASED"):
            self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="too early")
        self.sched.submit_report(make_report(claim, idempotency_key="r1"))
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="stop")
        with self.assertRaisesRegex(StateConflictError, "is CANCELLED"):
            self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="too late")
        self.assertEqual(self.task("t1")["attempt_no"], 1)

    def test_reject_loses_to_a_concurrent_state_change(self) -> None:
        """F12: the requeue applies only to the state that was reviewed."""
        self._submitted()
        original = self.sched._apply_resume_context

        def cancel_meanwhile(*args, **kwargs):
            with self.storage.transaction() as conn:
                conn.execute("UPDATE tasks SET status = 'CANCELLED' WHERE task_id = 't1'")
            return original(*args, **kwargs)

        with patch.object(self.sched, "_apply_resume_context", side_effect=cancel_meanwhile):
            with self.assertRaisesRegex(StateConflictError, "changed while it was being rejected"):
                self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="x")
        self.assertEqual(self.task("t1")["status"], "CANCELLED")



class MergeContinuationWorkerTests(InvariantTestCase):
    guardrails = {"local_fix_rounds": 0}

    @staticmethod
    def git(path: Path, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()

    def _queue_continuation(self, *, conflict: bool) -> tuple[WorkerDaemon, dict, str]:
        broker_dir = self.sched.config.data_dir
        self.bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        root = Path(self._tmp.name)
        prior = WorktreeManager(root / "author-repos", root / "author-wt")
        verify_cmd = f'''"{sys.executable}" -c "import os; assert os.path.isfile('task-only.txt')"'''
        self.submit("implement", verify_cmd=verify_cmd)
        self.submit("advance")
        claims = {c["task_spec"]["task_id"]: c for c in self.claim(2)}
        commits = {}
        for task_id, filename in (("implement", "task-only.txt"), ("advance", "integration-only.txt")):
            claim = claims[task_id]
            path, branch = prior.prepare_worktree(
                project_id=PID, remote_url=str(self.bare), task_id=task_id, attempt_no=1, agent_id=WORKER,
                base_commit=claim["task_spec"]["base_commit"],
            )
            (path / filename).write_text(f"{task_id} code\n", encoding="utf-8")
            if conflict:
                (path / "README.md").write_text(f"{task_id} change\n", encoding="utf-8")
            head, pushed = prior.commit_and_push(
                wt_path=path, branch=branch, task_id=task_id, agent_id=WORKER, title=task_id,
            )
            commits[task_id] = head
            report = make_report(claim, idempotency_key=task_id)
            report["git"].update(head_commit=head, pushed=pushed)
            report["session_id"] = "previous-session"
            self.sched.submit_report(report)
        self.assertTrue(self.sched.accept_and_merge_task(project_id=PID, task_id="advance")["merged"])
        if conflict:
            outcome = self.sched.accept_and_merge_task(project_id=PID, task_id="implement")
            self.assertEqual(outcome["conflict_files"], ["README.md"])
        else:
            with patch("ma_broker.scheduling.review.accept_and_merge_branch", return_value=MergeOutcome(merged=False)):
                self.assertFalse(self.sched.accept_and_merge_task(project_id=PID, task_id="implement")["merged"])
        self.sched.reject_and_requeue_task(project_id=PID, task_id="implement", review_feedback="Check the integration changes")
        (claim,) = self.claim()
        daemon = WorkerDaemon(WorkerConfig(node_id="node-1", broker_url=broker_dir.as_uri(), local_root=root / "worker"))
        claim["git_remote_path"] = f"/repos/{PID}.git"
        return daemon, claim, commits["implement"]

    def _execute(self, daemon: WorkerDaemon, claim: dict, *, edit=None) -> dict:
        adapter = MockAdapter(WORKER)

        async def stream(handle):
            inv = handle.invocation
            self.assertEqual(self.git(inv.worktree_path, "rev-parse", "HEAD"), claim["task_spec"]["base_commit"])
            self.assertTrue((inv.worktree_path / "task-only.txt").is_file())
            self.assertTrue((inv.worktree_path / "integration-only.txt").is_file())
            if edit:
                edit(inv)
            yield ExecutionEvent(kind="finished", message="Test executor completed")

        with (
            patch.object(adapter, "send_followup", wraps=adapter.send_followup) as followup,
            patch.object(adapter, "stream_events", side_effect=stream),
            patch.object(daemon, "_send_heartbeat", new_callable=AsyncMock),
            patch.object(daemon, "_upload_artifacts_typed", AsyncMock(return_value=[])),
            patch.object(daemon, "_submit_report_with_spool", AsyncMock(side_effect=self.sched.submit_report)),
        ):
            result = asyncio.run(daemon._execute_claimed_task(claim, adapter))
        if claim["task_spec"]["context_pack"].get("resume_session_id"):
            followup.assert_awaited_once()
            prior, feedback = followup.await_args.args
            self.assertEqual(prior.backend_ref["session_id"], "previous-session")
            self.assertIn("Check the integration changes", feedback)
        else:
            followup.assert_not_awaited()
        return result

    def _assert_published_merge(self, claim: dict, head: str, previous: str) -> None:
        self.assertEqual(self.git(self.bare, "rev-parse", claim["branch"]), head)
        self.assertEqual(
            self.git(self.bare, "show", "-s", "--format=%P", head).split(),
            [claim["task_spec"]["base_commit"], previous],
        )
        self.assertTrue(self.sched.accept_and_merge_task(project_id=PID, task_id="implement")["merged"])

    def test_clean_merge_verifies_and_reports_only_the_task_diff(self) -> None:
        daemon, claim, previous = self._queue_continuation(conflict=False)
        claim["task_spec"]["context_pack"]["allowed_paths"] = ["task-only.txt"]
        report = self._execute(daemon, claim)["report"]
        self.assertEqual(report["status"], "SUCCESS", report)
        self.assertTrue(report["verification_results"][0]["passed"])
        self.assertEqual([f["path"] for f in report["git"]["changed_files"]], ["task-only.txt"])
        self.assertEqual(report["git"]["diff_stats"], {"files_changed": 1, "total_additions": 1, "total_deletions": 0})
        self._assert_published_merge(claim, report["git"]["head_commit"], previous)

    def test_conflicted_merge_sends_full_prompt_and_can_be_resolved_and_accepted(self) -> None:
        daemon, claim, previous = self._queue_continuation(conflict=True)
        claim["task_spec"]["context_pack"].pop("resume_session_id")

        def resolve(inv):
            prompt = inv.prompt_file.read_text(encoding="utf-8")
            self.assertIn("Implement Task implement", prompt)
            self.assertIn("Git left a merge in progress with conflicts in these files:\n- 'README.md'", prompt)
            self.assertIn("preserving the task's intent and the integration changes", prompt)
            self.assertIn("you do not need to run git add, the Worker stages resolved files.", prompt)
            self.assertIn("<" * 7 + " HEAD", (inv.worktree_path / "README.md").read_text(encoding="utf-8"))
            self.assertTrue(self.git(inv.worktree_path, "ls-files", "--unmerged"))
            (inv.worktree_path / "README.md").write_text("advance change\nimplement change\n", encoding="utf-8")
            self.git(inv.worktree_path, "add", "README.md")

        report = self._execute(daemon, claim, edit=resolve)["report"]
        self.assertEqual(report["status"], "SUCCESS", report)
        self._assert_published_merge(claim, report["git"]["head_commit"], previous)

    def test_staged_conflict_markers_prevent_commit_and_push(self) -> None:
        daemon, claim, _ = self._queue_continuation(conflict=True)

        def stage_markers(inv):
            self.assertIn("Git left a merge in progress with conflicts in these files:\n- 'README.md'", inv.followup_prompt)
            self.git(inv.worktree_path, "add", "README.md")
            self.assertFalse(self.git(inv.worktree_path, "ls-files", "--unmerged"))

        result = self._execute(daemon, claim, edit=stage_markers)
        report = result["report"]
        self.assertEqual(report["status"], "FAILED_VERIFICATION", report)
        self.assertIn("conflict markers in 'README.md'", report["summary"])
        self.assertFalse(report["git"]["pushed"])
        self.assertEqual(self.git(Path(result["worktree_path"]), "rev-parse", "HEAD"), claim["task_spec"]["base_commit"])
        self.assertFalse(subprocess.run([
            "git", "-C", str(self.bare), "show-ref", "--verify", "--quiet", f"refs/heads/{claim['branch']}",
        ]).returncode == 0)
        (retry,) = self.claim()
        self.assertEqual(retry["task_context"]["merge_base_update"], claim["task_context"]["merge_base_update"])
        self.assertFalse(retry["task_context"]["reuse_worktree"])

    def test_worker_stages_clean_conflict_resolution_and_publishes(self) -> None:
        daemon, claim, previous = self._queue_continuation(conflict=True)
        resolution = "advance change\nimplement change\n"

        def edit_without_staging(inv):
            self.assertIn("you do not need to run git add, the Worker stages resolved files.", inv.followup_prompt)
            (inv.worktree_path / "README.md").write_text(resolution, encoding="utf-8")
            self.assertTrue(self.git(inv.worktree_path, "ls-files", "--unmerged"))

        report = self._execute(daemon, claim, edit=edit_without_staging)["report"]
        self.assertEqual(report["status"], "SUCCESS", report)
        self.assertTrue(report["git"]["pushed"])
        head = report["git"]["head_commit"]
        self.assertEqual(self.git(self.bare, "show", f"{head}:README.md"), resolution.rstrip("\n"))
        self._assert_published_merge(claim, head, previous)


class TaskBranchCleanupRefTests(InvariantTestCase):
    """(3) Branch cleanup deletes only recorded `agent/*` task branches, never the integration or protected ones."""

    def test_cleanup_never_deletes_a_non_task_ref_even_when_one_is_recorded(self) -> None:
        bare = self.sched.config.bare_repos_dir / f"{PID}.git"

        def refs() -> str:
            return subprocess.check_output(
                ["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname) %(objectname)"], text=True,
            )

        self.submit("t1")
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="t1"))
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="stop")
        head = subprocess.check_output(
            ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/agent/integration"], text=True,
        ).strip()
        for name in ("main", "master", "ops/main-sync", "import/main"):
            subprocess.run(["git", "--git-dir", str(bare), "update-ref", f"refs/heads/{name}", head], check=True)
        before = refs()
        later = time.time() + 8 * 86400
        for recorded in ("main", "master", "refs/heads/main", "ops/main-sync", "import/main", "agent/integration",
                         "refs/heads/agent/integration"):
            with self.subTest(recorded=recorded):
                with self.storage.transaction() as conn:
                    conn.execute(
                        "UPDATE leases SET worktree_branch = ? WHERE lease_id = ?", (recorded, claim["lease_id"]),
                    )
                self.assertEqual(self.sched.reap_task_branches(now_ts=later, force=True), {})
                self.assertEqual(self.sched.preview_task_branch_cleanup(now_ts=later)[PID], {"not_task_branch": 1})
        self.assertEqual(refs(), before)


class CircuitClosesWithItsRunTests(InvariantTestCase):
    """B19: a circuit opened for a run does not outlive it."""

    def test_cancelling_the_last_task_of_a_tripped_run_closes_the_circuit(self) -> None:
        self.submit("t1")
        self.sched.trip_circuit_breaker(project_id=PID, run_id=self.run_id, reason="manual")
        self.sched.cancel_task(project_id=PID, task_id="t1")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")
        project = self.sched.get_project(PID)
        self.assertEqual(project["circuit_state"], "CLOSED")
        self.assertEqual(project["consecutive_failures"], 0)

    def test_circuit_stays_open_while_another_run_is_open(self) -> None:
        self.submit("t1")
        other = self.sched.create_or_update_run(project_id=PID, goal="other")["run_id"]
        self.submit("t2", run_id=other)
        self.sched.trip_circuit_breaker(project_id=PID, run_id=self.run_id, reason="manual")
        self.sched.cancel_task(project_id=PID, task_id="t1")
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "OPEN")

    def test_resume_refuses_a_completed_run(self) -> None:
        self.submit("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1")
        with self.assertRaises(StateConflictError):
            self.sched.resume_run(project_id=PID, run_id=self.run_id)
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")



class QuotaExhaustionTests(InvariantTestCase):
    """B18: an executor out of quota waits for the provider's reset instead of burning attempts."""

    LIMIT = (
        "You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
        "https://chatgpt.com/settings/usage to purchase more credits or try again at 2:56 PM."
    )

    def test_reset_times_are_read_from_provider_messages(self) -> None:
        now = datetime(2026, 12, 4, 3, 54, tzinfo=timezone.utc)
        self.assertEqual(quota_reset_at(self.LIMIT, now), "2026-12-04T14:56:00Z")
        self.assertEqual(quota_reset_at("try again at 2:56 AM", now), "2026-12-05T02:56:00Z")
        self.assertEqual(quota_reset_at("try again in 3 hours 5 minutes", now), "2026-12-04T06:59:00Z")
        self.assertEqual(quota_reset_at("try again at Dec 8th, 2026 9:00 AM", now), "2026-12-08T09:00:00Z")
        self.assertIsNone(quota_reset_at("usage limit reached", now))
        self.assertEqual(cli_environment_reason("Codex", "usage limit reached"), "Codex usage limit reached.")

    def test_worker_reports_the_reset_time(self) -> None:
        self.submit("t1", sandbox_mode="read-only")
        (claim,) = self.claim()
        adapter = CodexCliAdapter(WORKER)
        worktree = Path(self._tmp.name)
        daemon = WorkerDaemon(WorkerConfig(node_id="node-1", local_root=worktree / "worker"), adapters={WORKER: adapter})
        line = json.dumps({"type": "turn.failed", "error": {"message": self.LIMIT}})
        code = "import sys; print(" + repr(line) + "); sys.exit(1)"
        hygiene = HygieneResult(
            path_policy_passed=True, path_violations=[], secret_scan_passed=True,
            secret_findings_count=0, diff_size_passed=True,
        )
        with (
            patch.object(adapter, "build_command", return_value=[sys.executable, "-c", code]),
            patch.object(daemon.worktree_mgr, "prepare_worktree", return_value=(worktree, claim["branch"])),
            patch.object(daemon.worktree_mgr, "run_hygiene_checks", return_value=hygiene),
            patch.object(daemon.worktree_mgr, "cleanup_worktree"),
            patch.object(daemon, "_send_heartbeat"),
            patch.object(daemon, "_upload_artifacts_typed", return_value=[]),
            patch.object(daemon, "_submit_report_with_spool", return_value={}),
            patch.object(daemon, "_queue_account_probe"),
        ):
            claim["task_spec"]["verification"]["commands"] = []
            report = asyncio.run(daemon.process_claimed_task(claim))["report"]
        self.assertEqual(report["status"], "FAILED_ENVIRONMENT")
        self.assertIn("usage limit", report["summary"])
        reset = datetime.fromisoformat(report["retry_not_before"].replace("Z", "+00:00"))
        self.assertLess(datetime.now(timezone.utc), reset)
        self.assertLess(reset - datetime.now(timezone.utc), timedelta(days=1))
        self.sched.submit_report(report)  # schema-valid

    def test_broker_waits_until_the_reset(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        reset = datetime.now(timezone.utc) + timedelta(hours=2)
        report = make_report(
            claim, idempotency_key="quota", status="FAILED_ENVIRONMENT", verification_results=[],
            summary="Codex usage limit reached.",
        )
        report["retry_not_before"] = reset.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        self.sched.submit_report(report)
        task = self.task("t1")
        self.assertEqual(task["status"], "QUEUED")
        self.assertAlmostEqual(task["not_before"], reset.timestamp() + 60, delta=2)
        self.assertEqual(self.claim(), [])
        with patch("ma_broker.scheduling.dispatch.time.time", return_value=reset.timestamp() + 61):
            self.assertEqual(len(self.claim()), 1)

    def _register_quota(self, remaining: float, resets_in: timedelta, *, extra: list[dict] | None = None) -> None:
        resets_at = (datetime.now(timezone.utc) + resets_in).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        windows = [{"name": "5h", "remaining_percent": remaining, "resets_at": resets_at}]
        if extra is not None:
            windows = [{**w, "resets_at": resets_at} for w in extra]
        self.register(executors=[{
            "agent_id": WORKER, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0,
            "account": {
                "auth_mode": "subscription", "source": "test", "checked_at": utc_now_iso(),
                "windows": windows,
            },
        }])

    def test_one_exhausted_model_group_does_not_block_the_executor(self) -> None:
        # B53: AGY with no model reports every group; only one (unknown) applies.
        self.submit("t1")
        self._register_quota(0, timedelta(hours=1), extra=[
            {"name": "Gemini weekly", "remaining_percent": 83, "group": "Gemini"},
            {"name": "Claude/GPT weekly", "remaining_percent": 0, "group": "Claude/GPT"},
        ])
        self.assertEqual(len(self.claim()), 1)

    def test_every_model_group_exhausted_blocks_the_executor(self) -> None:
        self.submit("t1")
        self._register_quota(0, timedelta(hours=1), extra=[
            {"name": "Gemini 5h", "remaining_percent": 0, "group": "Gemini"},
            {"name": "Gemini weekly", "remaining_percent": 40, "group": "Gemini"},
            {"name": "Claude/GPT weekly", "remaining_percent": 0, "group": "Claude/GPT"},
        ])
        self.assertEqual(self.claim(), [])

    def test_claims_skip_an_executor_until_its_quota_resets(self) -> None:
        self.submit("t1")
        self._register_quota(0, timedelta(hours=1))
        self.assertEqual(self.claim(), [])
        self._register_quota(0, -timedelta(minutes=1))
        self.assertEqual(len(self.claim()), 1)

    # F44 ①: a task that has not started and is stuck on an exhausted executor goes to an equivalent one.
    SPARE = "local-mock-2"
    THIRD = "local-mock-3"

    def _quota_executor(
        self, agent_id: str, remaining: float, *, age_sec: int = 0, resets_in_min: int = 120, **fields,
    ) -> dict:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        resets_at = (now + timedelta(minutes=resets_in_min)).isoformat().replace("+00:00", "Z")
        observed_at = (now - timedelta(seconds=age_sec)).isoformat().replace("+00:00", "Z")
        return {
            "agent_id": agent_id, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0,
            "account": {
                "auth_mode": "subscription", "source": "test", "checked_at": utc_now_iso(), "observed_at": observed_at,
                "windows": [
                    {"name": "5h", "remaining_percent": remaining, "resets_at": resets_at},
                    {"name": "weekly", "remaining_percent": 90, "resets_at": resets_at},
                ],
            },
            **fields,
        }

    def _stuck_task(self, *, autonomy: str) -> None:
        """Brain-dispatched `t1` on WORKER, whose quota is gone for two hours, next to a fit SPARE."""
        self.sched.create_brain("owner", "Owner", [PID])
        self.sched.set_run_owner(self.run_id, "owner")
        self.sched.set_run_autonomy(self.run_id, autonomy)
        agents = (WORKER, self.SPARE, self.THIRD)
        self.sched.set_topology_policy(PID, {
            "agent_access": {agent: {"directory_permission": "worktree-rw"} for agent in agents},
            "brain_dispatch": {"owner": list(agents)},
        })
        self.sched.submit_task_dag(
            project_id=PID, run_id=self.run_id, brain_id="owner",
            tasks=[sample_task(project_id=PID, run_id=self.run_id, task_id="t1", title="Task t1")],
        )
        self.register(executors=[self._quota_executor(WORKER, 0, age_sec=60), self._quota_executor(self.SPARE, 60)])

    def _quota_events(self, event_type: str) -> list[dict]:
        return [e for e in self.sched.list_events_since(project_id=PID) if e["event_type"] == event_type]

    def _label_account(self, agent_id: str, value: str) -> None:
        self.sched.upsert_node_executor("node-1", {
            "agent_id": agent_id, "executor_type": "codex", "account_label": value,
        })

    def test_full_autonomy_moves_a_quota_stuck_task_once_to_the_executor_with_most_quota(self) -> None:
        self._stuck_task(autonomy="full")
        executor = self._quota_executor
        self.register(executors=[
            executor(WORKER, 0, age_sec=60), executor(self.SPARE, 60), executor(self.THIRD, 85, age_sec=120),
        ])
        # The best spare is on a distinct account despite its older quota observation.
        self._label_account(WORKER, "work")
        self._label_account(self.THIRD, "personal")
        self.assertEqual(
            self.sched.route_quota_stuck_tasks(),
            [{"task_id": "t1", "action": "moved", "from": WORKER, "to": self.THIRD}],
        )
        (event,) = self._quota_events("task.quota_rerouted")
        self.assertEqual((event["payload"]["from_agent"], event["payload"]["target_agent"]), (WORKER, self.THIRD))
        self.assertEqual(event["payload"]["reason"], "quota")
        self.assertEqual(self.task("t1")["dispatcher"], "owner", "the Brain's delegate edge is still checked at claim")
        # (7) Bounded: when the substitute runs out too, the task is not moved again.
        self.register(executors=[
            executor(WORKER, 80), executor(self.SPARE, 60), executor(self.THIRD, 0, age_sec=60),
        ])
        self.assertEqual(self.sched.route_quota_stuck_tasks(), [])
        self.assertEqual(self.task("t1")["target_agent"], self.THIRD)
        # (6) The move creates no lease: only the new target's claim does, once.
        self.register(executors=[executor(WORKER, 80), executor(self.SPARE, 60), executor(self.THIRD, 60)])
        self.assertEqual(self.sched.claim_tasks(node_id="node-1", executor_ids=[WORKER, self.SPARE], max_items=2), [])
        (claim,) = self.sched.claim_tasks(node_id="node-1", executor_ids=[self.THIRD], max_items=2)
        self.assertEqual(claim["task_spec"]["target_agent"], self.THIRD)
        self.assertEqual(self.storage.query_one("SELECT COUNT(*) AS n FROM leases WHERE task_id = 't1'")["n"], 1)

    def test_without_full_autonomy_the_brain_is_told_once_and_moves_the_task_itself(self) -> None:
        self._stuck_task(autonomy="semi")
        self.assertEqual(self.sched.route_quota_stuck_tasks()[0]["action"], "suggested")
        self.assertEqual(self.sched.route_quota_stuck_tasks(), [], "once per task and executor")
        self.assertEqual(self.task("t1")["target_agent"], WORKER)
        (event,) = self._quota_events("task.quota_stuck")
        self.assertIn("task.quota_stuck", ACTIONABLE_EVENT_TYPES)
        self.assertNotIn("task.quota_rerouted", ACTIONABLE_EVENT_TYPES)
        self.assertIn(f"retry_task with next_target_agent='{self.SPARE}'", compact_event(event)["summary"])
        self.sched.retry_failed_task(project_id=PID, task_id="t1", next_target_agent=self.SPARE, brain_id="owner")
        self.assertEqual(self.task("t1")["target_agent"], self.SPARE)

    def test_only_an_equivalent_executor_on_another_account_substitutes(self) -> None:
        self._stuck_task(autonomy="full")
        executor = self._quota_executor
        stuck = executor(WORKER, 0, age_sec=60)
        policy = self.sched.get_topology_policy(PID)
        spare_rule = policy["agent_access"][self.SPARE]

        def expect_no_move(label: str, *spares: dict, target: dict = stuck, access: dict | None = None) -> None:
            with self.subTest(label):
                self.register(executors=[target, *spares])
                if access is not None:
                    self.sched.set_topology_policy(PID, {**policy, **access})
                self.assertEqual(self.sched.route_quota_stuck_tasks(), [])
                self.sched.set_topology_policy(PID, policy)

        expect_no_move("other executor type", executor(self.SPARE, 60, executor_type="agy"))
        expect_no_move("other model", executor(self.SPARE, 60, model_hint="other-model"))
        expect_no_move("missing capability", executor(self.SPARE, 60, capabilities=["research"]))
        expect_no_move("sandbox not supported", executor(self.SPARE, 60, supported_sandboxes=["read-only"]))
        expect_no_move("almost out of quota", executor(self.SPARE, 5))
        no_windows = {"auth_mode": "api", "source": "test", "checked_at": utc_now_iso(), "windows": []}
        expect_no_move("quota unknown", {**executor(self.SPARE, 60), "account": no_windows})
        # B76: observed before the target ran out, so it may be the same account not yet showing it.
        expect_no_move("not shown to be another account", executor(self.SPARE, 60, age_sec=120))
        expect_no_move("offline", executor(self.SPARE, 60, health="OFFLINE"))
        expect_no_move(
            "reset is near", executor(self.SPARE, 60), target=executor(WORKER, 0, age_sec=60, resets_in_min=20),
        )
        expect_no_move(
            "not a delegate target of the dispatching Brain", executor(self.SPARE, 60),
            access={"brain_dispatch": {"owner": [WORKER]}},
        )
        expect_no_move("not an Agent of the project", executor(self.SPARE, 60), access={
            "agent_access": {WORKER: policy["agent_access"][WORKER]},
        })
        expect_no_move("lacks an environment grant of the target", executor(self.SPARE, 60), access={
            "agent_access": {
                WORKER: {**policy["agent_access"][WORKER], "authorized_env_ids": ["env-1"]}, self.SPARE: spare_rule,
            },
        })
        with self.subTest("other host OS"):
            self.register(executors=[stuck])
            self.sched.register_worker({
                "schema_version": "1.0", "node_id": "node-2", "host_os": "windows", "reported_at": utc_now_iso(),
                "executors": [executor(self.SPARE, 60)],
            })
            self.assertEqual(self.sched.route_quota_stuck_tasks(), [])
            self.sched.retire_worker_node("node-2")
        self._label_account(WORKER, "work")
        self._label_account(self.SPARE, "work")
        expect_no_move("same account despite fresh observation", executor(self.SPARE, 60))
        self._label_account(self.SPARE, "personal")
        expect_no_move("different account with unknown quota", executor(self.SPARE, 60, account=no_windows))
        self._label_account(self.SPARE, "")
        expect_no_move("unlabelled spare needs a fresh observation", executor(self.SPARE, 60, age_sec=120))
        self.assertEqual(self.task("t1")["target_agent"], WORKER)
        self.register(executors=[stuck, executor(self.SPARE, 60)])
        self.assertEqual(self.sched.route_quota_stuck_tasks()[0]["to"], self.SPARE, "the same setup with a fit spare")

    def test_a_started_task_is_never_moved_for_quota(self) -> None:
        self._stuck_task(autonomy="full")
        self.register(executors=[self._quota_executor(WORKER, 50, age_sec=60), self._quota_executor(self.SPARE, 60)])
        (claim,) = self.claim()
        self.expire_lease(claim)
        self.sched.reap_expired_leases()
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET not_before = NULL WHERE task_id = 't1'")
        self.assertEqual(self.task("t1")["status"], "QUEUED")
        self.register(executors=[self._quota_executor(WORKER, 0, age_sec=60), self._quota_executor(self.SPARE, 60)])
        self.assertEqual(self.sched.get_task_waiting_reason("t1")["reason"], "quota")
        self.assertEqual(self.sched.route_quota_stuck_tasks(), [])
        self.assertEqual(self.task("t1")["target_agent"], WORKER)

    # 0.6.0: the operator's own answer to a used-up quota, once by a click or as the project's standing policy.
    def _started_task_out_of_quota(self) -> None:
        self._stuck_task(autonomy="semi")
        self.register(executors=[self._quota_executor(WORKER, 50, age_sec=60)])
        self._fail("limit", reset_in_h=2)
        self.register(executors=[
            self._quota_executor(WORKER, 0, age_sec=60), self._quota_executor(self.SPARE, 60, executor_type="agy"),
        ])
        self.assertEqual(self.sched.get_task_waiting_reason("t1")["reason"], "quota")

    def test_a_task_given_to_another_agent_does_not_wait_for_the_first_ones_reset(self) -> None:
        self._started_task_out_of_quota()
        self.sched.retry_failed_task(project_id=PID, task_id="t1", next_target_agent=self.SPARE)
        self.assertIsNone(self.task("t1")["not_before"])
        (claim,) = self.sched.claim_tasks(node_id="node-1", executor_ids=[self.SPARE], max_items=1)
        self.assertEqual(claim["task_spec"]["target_agent"], self.SPARE)

    def test_quota_policy_decides_whether_a_task_is_moved_or_the_operator_asked(self) -> None:
        self._started_task_out_of_quota()

        def asked() -> bool:
            return any(i["kind"] == "agent_quota" for i in self.sched.get_operator_inbox(PID)["items"])

        self.assertEqual((self.sched.move_quota_waits(), asked()), ([], True), "the default asks and moves nothing")
        self.sched.set_quota_policy(PID, "wait")
        self.assertEqual((self.sched.move_quota_waits(), asked()), ([], False))
        self.sched.set_quota_policy(PID, "move")
        self.assertEqual(self.sched.move_quota_waits(), [{"task_id": "t1", "from": WORKER, "to": self.SPARE}])
        # Bounded: it is not moved back to the agent it left, even when that one has quota again.
        self.register(executors=[
            self._quota_executor(WORKER, 80), self._quota_executor(self.SPARE, 0, executor_type="agy"),
        ])
        self.assertEqual(self.sched.move_quota_waits(), [])
        self.assertEqual(self.task("t1")["target_agent"], self.SPARE)
        with self.assertRaises(ValueError):
            self.sched.set_quota_policy(PID, "never")

    # An account paid by use: empty is like a used-up quota without a reset (scheduling/balance.py).
    def _paid_executor(self, state: str) -> dict:
        now = utc_now_iso()
        return {**self._quota_executor(WORKER, 50), "account": {
            "auth_mode": "api", "source": "dsh credentials", "checked_at": now, "windows": [],
            "balance": {"state": state, "read_at": now, "amounts": [{"currency": "CNY", "amount": "0.40"}]},
        }}

    def test_a_task_on_an_empty_account_is_moved_only_by_the_projects_policy_and_once(self) -> None:
        self._stuck_task(autonomy="semi")
        self.register(executors=[self._paid_executor("empty"), self._quota_executor(self.SPARE, 60, executor_type="agy")])
        self.assertEqual(self.sched.get_task_waiting_reason("t1"), {"reason": "balance", "agent_id": WORKER})
        self.assertEqual((self.claim(), self.sched.move_quota_waits()), ([], []))
        self.sched.set_quota_policy(PID, "move")
        self.assertEqual(self.sched.move_quota_waits(), [{"task_id": "t1", "from": WORKER, "to": self.SPARE}])
        self.assertEqual(self.sched.move_quota_waits(), [])

    def test_a_refusal_with_money_left_keeps_the_agent_paused(self) -> None:
        # Invariant 7: readings that keep showing money do not lift the pause, so refusals cannot follow each other.
        self.register(executors=[self._paid_executor("low")])
        with self.storage.transaction() as conn:
            conn.execute("INSERT INTO executor_recovery (node_id, agent_id, paused_at, paused_reason) VALUES (?, ?, ?, ?)",
                         ("node-1", WORKER, utc_now_iso(), "The account has no balance left."))
        paused = lambda: self.storage.query_one("SELECT paused_at FROM executor_recovery WHERE agent_id = ?", (WORKER,))
        for _ in range(3):
            self.register(executors=[self._paid_executor("low")])
            self.assertIsNotNone(paused())
        self.submit("t1")
        self.register(executors=[self._paid_executor("empty")])
        self.assertEqual((paused(), self.claim()), (None, []), "the reading holds the work back instead")
        self.register(executors=[self._paid_executor("ok")])
        self.assertEqual(len(self.claim()), 1)

    # B181: a task waiting for the reset goes on early when a later reading shows quota left.
    def _fail(self, key: str, *, status: str = "FAILED_ENVIRONMENT", reset_in_h: float | None = None) -> float:
        """Claim a task and report a failure, with a quota reset when `reset_in_h` is given. Returns the reset time."""
        (claim,) = self.claim()
        report = make_report(claim, idempotency_key=key, status=status, summary=key, verification_results=[])
        reset = datetime.fromtimestamp(int(time.time() + (reset_in_h or 0) * 3600), timezone.utc)
        if reset_in_h is not None:
            report["retry_not_before"] = reset.isoformat().replace("+00:00", "Z")
        self.assertEqual(self.sched.submit_report(report)["task_status"], "QUEUED")
        return reset.timestamp()

    def _read_quota(self, *, remaining: float | None = 80, node_id: str = "node-1", **fields) -> None:
        """A registration whose reading is from a minute after now, so after any failure so far."""
        self.register(node_id=node_id, executors=[self._quota_executor(WORKER, remaining, age_sec=-60, **fields)])

    def test_a_newer_reading_with_quota_left_ends_the_wait_for_the_reset(self) -> None:
        self.submit("t1")
        reset = self._fail("limit", reset_in_h=2)
        self._read_quota()
        self.assertEqual(self.claim(), [])
        signals = self.sched.worker_queue("node-1")
        while not signals.empty():
            signals.get_nowait()
        self.assertEqual(self.sched.release_quota_waits(now_ts=time.time()), ["t1"])
        self.assertEqual(signals.get_nowait(), {"type": "task.available", "task_ids": ["t1"]})
        (event,) = self._quota_events("task.quota_wait_released")
        payload = event["payload"]
        self.assertEqual((event["severity"], payload["agent_id"], payload["node_id"]), ("INFO", WORKER, "node-1"))
        self.assertEqual(datetime.fromisoformat(payload["quota_reset_at"]).timestamp(), reset)
        (worker,) = self.sched.list_workers()
        self.assertEqual(payload["observed_at"], worker["executors"][0]["account"]["observed_at"])
        self.assertNotIn("task.quota_wait_released", ACTIONABLE_EVENT_TYPES)
        self.assertEqual(len(self.claim()), 1)
        server = Path(__file__).resolve().parents[1] / "src" / "ma_broker" / "server.py"
        self.assertIn('("release_quota_waits", sched.release_quota_waits)', server.read_text(encoding="utf-8"))

    def test_an_unclear_reading_or_a_blocked_task_keeps_the_wait(self) -> None:
        self.submit("t1")
        self._fail("limit", reset_in_h=2)
        (failure,) = self._quota_events("task.environment_retry")
        good = self._quota_executor(WORKER, 80, age_sec=-60)

        def expect_wait(label: str, *executors: dict, now_ts: float | None = None) -> None:
            with self.subTest(label):
                self.register(executors=list(executors) or [good])
                self.assertEqual(self.sched.release_quota_waits(now_ts=now_ts or time.time()), [])

        def reading(**account) -> dict:
            merged = {**good["account"], **account}
            return {**good, "account": {key: value for key, value in merged.items() if value is not None}}

        def groups(left: float) -> list[dict]:
            return [
                {"name": f"{group} weekly", "group": group, "remaining_percent": remaining, "resets_at": None}
                for group, remaining in (("Gemini", 80), ("Claude/GPT", left))
            ]

        expect_wait("no account", {key: value for key, value in good.items() if key != "account"})
        expect_wait("no observation time", reading(observed_at=None))
        expect_wait("read before the failure", self._quota_executor(WORKER, 80, age_sec=60))
        expect_wait(
            "read in the second of the failure", reading(observed_at=failure["occurred_at"].replace("Z", ".900Z")),
        )
        expect_wait("no windows", reading(windows=[]))
        expect_wait("a window without a number", self._quota_executor(WORKER, None, age_sec=-60))
        # A used-up window whose reset has passed, or of one model group (B53), does not make the executor exhausted.
        expect_wait("a used-up window", self._quota_executor(WORKER, 0, age_sec=-60, resets_in_min=-1))
        expect_wait("a used-up model group", reading(windows=groups(0)))
        expect_wait("executor offline", {**good, "health": "OFFLINE"})
        expect_wait("node not seen lately", now_ts=time.time() + 100)
        with self.subTest("only another node's reading shows quota"):
            self.register(executors=[self._quota_executor(WORKER, 0, age_sec=-60)])
            self._read_quota(node_id="node-2")
            self.assertEqual(self.sched.release_quota_waits(now_ts=time.time()), [])

        def expect_wait_while(label: str, change: str, undo: str) -> None:
            with self.storage.transaction() as conn:
                conn.execute(change)
            expect_wait(label)
            with self.storage.transaction() as conn:
                conn.execute(undo)

        for label, table, column, blocked, usual in (
            ("run paused", "runs", "status", "'PAUSED_ENVIRONMENT'", "'ACTIVE'"),
            ("circuit open", "projects", "circuit_state", "'OPEN'", "'CLOSED'"),
            ("project archived", "projects", "archived_at", "'2026-12-01T00:00:00Z'", "NULL"),
            ("reassigned to another executor", "tasks", "target_agent", f"'{self.SPARE}'", f"'{WORKER}'"),
        ):
            expect_wait_while(label, f"UPDATE {table} SET {column} = {blocked}", f"UPDATE {table} SET {column} = {usual}")
        expect_wait_while(
            "executor paused",
            "INSERT INTO executor_recovery (node_id, agent_id, paused_at, paused_reason) "
            f"VALUES ('node-1', '{WORKER}', '2026-12-01T00:00:00Z', 'login')",
            "DELETE FROM executor_recovery",
        )
        self.sched.upsert_node_executor("node-1", {"agent_id": WORKER, "executor_type": "codex", "enabled": False})
        expect_wait("executor disabled")
        self._label_account(WORKER, "work")
        self._label_account(self.SPARE, "work")
        later = self._quota_executor(self.SPARE, 80, age_sec=-90)
        later["account"]["windows"] = groups(0)
        expect_wait("the same account seen used up later", reading(windows=groups(80)), later)
        self.register(executors=[good])
        self.assertEqual(self.sched.release_quota_waits(now_ts=time.time()), ["t1"], "the same setup, nothing in the way")

    def test_an_ordinary_back_off_is_not_shortened_by_a_quota_reading(self) -> None:
        self.submit("t1")
        self._fail("CLI connection failed.")
        self._read_quota()
        self.assertEqual(self.sched.release_quota_waits(now_ts=time.time()), [])

    def test_a_limit_hit_after_an_early_release_is_waited_out_before_the_next_release(self) -> None:
        self.submit("t1")
        with patch("ma_broker.scheduling.dispatch.time.time", return_value=time.time()) as clock:
            self._fail("limit-1", reset_in_h=2)
            self._read_quota()
            self.assertEqual(self.sched.release_quota_waits(now_ts=clock.return_value), ["t1"])
            # The provider still refuses, whatever the reading says: one extra attempt, then the whole wait.
            reset = self._fail("limit-2", reset_in_h=3)
            for _ in range(3):
                self._read_quota()
                self.assertEqual(self.sched.release_quota_waits(now_ts=clock.return_value), [])
                self.assertEqual(self.claim(), [])
            task = self.task("t1")
            self.assertEqual((task["not_before"], task["environment_retries"]), (reset + 60, 2))
            clock.return_value = reset + 61
            self._fail("limit-3", reset_in_h=3)
            self._read_quota()
            self.assertEqual(self.sched.release_quota_waits(now_ts=clock.return_value), ["t1"])

    def test_only_an_attempt_that_got_past_the_limit_allows_another_early_release(self) -> None:
        # Between the early release and the next limit: an interruption proves nothing, a run of the executor does.
        for task_id, status, released in (("t1", "FAILED_ENVIRONMENT", []), ("t2", "FAILED_EXECUTOR", ["t2"])):
            with self.subTest(status), patch(
                "ma_broker.scheduling.dispatch.time.time", return_value=time.time(),
            ) as clock:
                self.submit(task_id)
                self._fail(f"{task_id}-limit-1", reset_in_h=2)
                self._read_quota()
                self.assertEqual(self.sched.release_quota_waits(now_ts=clock.return_value), [task_id])
                self._fail(f"{task_id}-between", status=status)
                clock.return_value += 3600  # past the ordinary back-off
                self._read_quota()
                self._fail(f"{task_id}-limit-2", reset_in_h=3)
                self.assertEqual(self.sched.release_quota_waits(now_ts=clock.return_value), released)

    def test_claims_proceed_with_quota_left(self) -> None:
        self.submit("t1")
        self._register_quota(3, timedelta(hours=1))
        self.assertEqual(len(self.claim()), 1)


class VerificationEnvironmentTests(unittest.TestCase):
    """B4: verification commands do not inherit the Worker process's own settings."""

    def test_commands_see_only_the_allow_listed_environment(self) -> None:
        probe = "import json, os; print(json.dumps(sorted(os.environ)))"
        cmd = f'"{sys.executable}" -c "{probe}"'
        leaked = {"MA_DISABLE_MOCK": "1", "OPENAI_API_KEY": "sk-test", "MA_VERIFY_ENV_PASSTHROUGH": "JAVA_HOME"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ", {**leaked, "JAVA_HOME": "/opt/jdk", "LC_ALL": "C.UTF-8"},
        ):
            harness = VerificationHarness(Path(tmp) / "art")
            outcome = asyncio.run(harness.run_checks(
                project_id=PID, task_id="t1", attempt_no=1, worktree_path=Path(tmp),
                commands=[{"name": "env", "cmd": cmd}],
            ))
            self.assertTrue(outcome.all_required_passed, outcome.results)
            names = set(json.loads(outcome.log_files[0].read_text(encoding="utf-8").strip().splitlines()[-1]))
        self.assertIn("PATH", names)
        self.assertIn("JAVA_HOME", names)
        self.assertIn("LC_ALL", names)
        self.assertFalse(names & {"MA_DISABLE_MOCK", "OPENAI_API_KEY", "MA_VERIFY_ENV_PASSTHROUGH"}, names)

    def test_the_workers_own_environment_comes_first_on_path(self) -> None:
        # F3: started by full path without activating its venv, a plain `python` must still be the venv's one.
        venv_bin = os.path.join(os.sep, "opt", "venv", "bin")
        system = os.pathsep.join([os.path.join(os.sep, "usr", "bin"), os.path.join(os.sep, "bin")])
        env = verification_env({"PATH": system}, interpreter=os.path.join(venv_bin, "python"))
        self.assertEqual(env["PATH"].split(os.pathsep)[0], venv_bin)
        # Already listed (e.g. an activated venv, or the operator's own order): PATH is left as it is.
        listed = os.pathsep.join([os.path.join(os.sep, "usr", "bin"), venv_bin])
        self.assertEqual(verification_env({"PATH": listed}, interpreter=os.path.join(venv_bin, "python"))["PATH"], listed)



class ExecutorConfigGateTests(InvariantTestCase):
    """F05: claims honour the Broker's executor config; Workers converge on it, draining busy adapters."""

    MOCK = {"agent_id": WORKER, "executor_type": "mock", "max_concurrency": 1}

    def test_claims_need_an_enabled_executor_on_the_claiming_node(self) -> None:
        self.submit("t1")
        self.sched.upsert_node_executor("node-1", {**self.MOCK, "enabled": False})
        self.assertEqual(self.claim(), [])
        self.sched.upsert_node_executor("node-1", {**self.MOCK, "enabled": True})
        claims = self.sched.claim_tasks(node_id="node-2", executor_ids=[WORKER], max_items=1)
        self.assertEqual(claims, [], "configured on node-1 only")
        self.assertEqual(len(self.claim()), 1)

    def test_removing_the_last_executor_keeps_the_node_managed(self) -> None:
        self.sched.upsert_node_executor("node-1", self.MOCK)
        self.submit("t1")
        self.sched.delete_node_executor("node-1", WORKER)
        self.assertEqual(self.claim(), [])
        config = self.sched.get_worker_runtime_config("node-1")
        self.assertEqual((config["executors"], config["executors_managed"]), ([], True))
        event = self.sched.list_events_since(project_id="_global")[-1]
        self.assertEqual(event["severity"], "WARN")
        self.assertEqual(event["payload"]["stranded_task_ids"], ["t1"])

    def _daemon(self) -> WorkerDaemon:
        return WorkerDaemon(
            WorkerConfig(node_id="node-1", local_root=Path(self._tmp.name) / "worker"),
            adapters={WORKER: MockAdapter(WORKER)},
        )

    def test_worker_unloads_on_an_empty_managed_list_only(self) -> None:
        daemon = self._daemon()
        self.assertFalse(daemon.apply_dynamic_executors([]))
        self.assertFalse(daemon.apply_dynamic_executors([{**self.MOCK, "enabled": False}]))
        self.assertIn(WORKER, daemon.adapters)
        self.assertTrue(daemon.apply_dynamic_executors([{**self.MOCK, "enabled": False}], managed=True))
        self.assertEqual(daemon.adapters, {})

    def test_busy_removed_adapter_drains_then_unloads(self) -> None:
        daemon = self._daemon()
        busy = daemon.adapters[WORKER]
        busy.current_load = 1
        self.assertTrue(daemon.apply_dynamic_executors([], managed=True))
        self.assertIs(daemon.adapters[WORKER], busy)
        self.assertEqual(daemon._draining, {WORKER})
        with patch.object(daemon, "_post_signed") as post:
            self.assertEqual(asyncio.run(daemon.claim_available_tasks()), [])
            post.assert_not_called()
        busy.current_load = 0
        self.assertTrue(daemon.apply_dynamic_executors([], managed=True))
        self.assertEqual((daemon.adapters, daemon._draining), ({}, set()))
        self.assertFalse(daemon.apply_dynamic_executors([], managed=True))

    def test_editing_another_executor_leaves_a_busy_one_alone(self) -> None:
        daemon = self._daemon()
        entries = [
            {**self.MOCK, "enabled": True, "max_concurrency": 2},
            {"agent_id": "mock-b", "executor_type": "mock", "enabled": True},
        ]
        self.assertTrue(daemon.apply_dynamic_executors(entries, managed=True))
        busy, other = daemon.adapters[WORKER], daemon.adapters["mock-b"]
        busy.current_load = 1
        entries[1] = {**entries[1], "max_concurrency": 3}
        self.assertTrue(daemon.apply_dynamic_executors(entries, managed=True))
        self.assertIs(daemon.adapters[WORKER], busy)
        self.assertIsNot(daemon.adapters["mock-b"], other)
        self.assertEqual(daemon._draining, set())
        self.assertFalse(daemon.apply_dynamic_executors(entries, managed=True))
        with patch.object(daemon, "_post_signed", new_callable=AsyncMock) as post:
            post.return_value = MagicMock()
            post.return_value.json.return_value = {"tasks": []}
            asyncio.run(daemon.claim_available_tasks())
        self.assertIn(WORKER, post.call_args.args[2]["executor_ids"])

    def test_changed_busy_executor_drains_then_is_rebuilt_once(self) -> None:
        daemon = self._daemon()
        entries = [{**self.MOCK, "enabled": True}]
        daemon.apply_dynamic_executors(entries, managed=True)
        busy = daemon.adapters[WORKER]
        busy.current_load = 1
        entries = [{**self.MOCK, "enabled": True, "max_concurrency": 2}]
        self.assertTrue(daemon.apply_dynamic_executors(entries, managed=True))
        self.assertEqual(daemon._draining, {WORKER})
        self.assertFalse(daemon.apply_dynamic_executors(entries, managed=True), "no churn while draining")
        busy.current_load = 0
        self.assertTrue(daemon.apply_dynamic_executors(entries, managed=True))
        self.assertIsNot(daemon.adapters[WORKER], busy)
        self.assertEqual(daemon.adapters[WORKER].max_concurrency, 2)
        self.assertFalse(daemon.apply_dynamic_executors(entries, managed=True))


class NodeRetirementTests(InvariantTestCase):
    """F07: a retired node takes no work and cannot re-register; its records stay; pairing again restores it."""

    def test_retired_node_drains_then_disappears(self) -> None:
        self.register()
        self.submit("t1", "t2")
        (claim,) = self.claim()
        result = self.sched.retire_worker_node("node-1", reason="decommissioned")
        self.assertEqual(result["active_leases"], 1)
        self.assertEqual(self.claim(), [])
        with self.assertRaises(PolicyViolationError):
            self.register()
        (node,) = self.sched.list_workers(include_offline=True)
        self.assertEqual(node["node_status"], "RETIRED")
        self.assertEqual(self.sched.list_workers(), [])
        self.sched.submit_report(make_report(claim, idempotency_key="drain"))
        self.assertEqual(self.task("t1")["status"], "IN_REVIEW")
        self.assertEqual(self.sched.list_workers(include_offline=True), [])
        self.assertNotIn("node-1", {n["node_id"] for n in self.sched.list_nodes_overview()})
        self.assertIsNotNone(self.storage.query_one("SELECT 1 FROM worker_nodes WHERE node_id = 'node-1'"))
        event = [e for e in self.sched.list_events_since(project_id="_global") if e["event_type"] == "node.retired"]
        self.assertEqual(len(event), 1)

    def test_revoked_credentials_stop_authenticating_and_pairing_restores(self) -> None:
        token = self.sched.create_pairing_token(suggested_node_id="node-1")["pairing_token"]
        creds = self.sched.pair_worker_node(pairing_token=token, node_id="node-1")
        self.assertIsNotNone(self.sched.get_node_credentials(node_id="node-1", worker_token=creds["worker_token"]))
        self.sched.retire_worker_node("node-1")
        self.sched.revoke_node_credentials("node-1")
        self.assertIsNone(self.sched.get_node_credentials(node_id="node-1", worker_token=creds["worker_token"]))
        with self.assertRaises(ValueError):
            self.sched.revoke_node_credentials("node-1")
        token = self.sched.create_pairing_token(suggested_node_id="node-1")["pairing_token"]
        self.sched.pair_worker_node(pairing_token=token, node_id="node-1")
        self.register()
        self.assertFalse(self.sched.get_worker_runtime_config("node-1")["retired"])



class DropCleanupTests(InvariantTestCase):
    """F03: a drop never removes a worktree its attempt is still using; cleanup jobs cannot hang."""

    def _daemon(self) -> WorkerDaemon:
        return WorkerDaemon(
            WorkerConfig(node_id="node-1", local_root=Path(self._tmp.name) / "worker"),
            adapters={WORKER: MockAdapter(WORKER)},
        )

    def _cleanup(self, daemon: WorkerDaemon) -> dict:
        diag = {"diag_id": "diag-1", "kind": "cleanup_worktree", "payload": {"project_id": PID, "task_id": "t1"}}
        with patch.object(daemon, "_post_signed"):
            return asyncio.run(daemon.run_diagnostic(diag))

    def test_cleanup_waits_for_the_running_attempt(self) -> None:
        daemon = self._daemon()
        claim = {"lease_id": "lease-1", "attempt_no": 1, "task_spec": {"task_id": "t1", "target_agent": WORKER}}
        started, release = threading.Event(), threading.Event()

        async def attempt(_claim):
            started.set()
            await asyncio.get_running_loop().run_in_executor(None, release.wait)
            return {}

        async def scenario(cleanup) -> None:
            running = asyncio.create_task(daemon.process_claimed_task(claim))
            await asyncio.get_running_loop().run_in_executor(None, started.wait)
            try:
                with patch.object(daemon, "_post_signed"):
                    result = await daemon.run_diagnostic(
                        {"diag_id": "d", "kind": "cleanup_worktree", "payload": {"project_id": PID, "task_id": "t1"}},
                    )
                self.assertIn("Deferred", result["checks"][0]["detail"])
                cleanup.assert_not_called()
            finally:
                release.set()
                await running

        with (
            patch.object(daemon, "_process_claimed_task", side_effect=attempt),
            patch.object(daemon.worktree_mgr, "cleanup_task_worktrees", return_value=1) as cleanup,
        ):
            asyncio.run(scenario(cleanup))
            cleanup.assert_called_once_with(PID, "t1")
        self.assertEqual(daemon._deferred_cleanups, {})

    def test_cleanup_of_an_idle_task_runs_at_once(self) -> None:
        daemon = self._daemon()
        with patch.object(daemon.worktree_mgr, "cleanup_task_worktrees", return_value=2) as cleanup:
            result = self._cleanup(daemon)
        cleanup.assert_called_once_with(PID, "t1")
        self.assertIn("Removed 2", result["checks"][0]["detail"])

    def test_unanswered_diagnostics_are_redispatched_then_failed(self) -> None:
        diag_id = self.sched.enqueue_node_diagnostic(node_id="node-1", kind="ping")["diag_id"]
        now = time.time()
        handed = []
        for offset in (0, 1, 601, 1202, 1803):
            with patch("ma_broker.scheduling.nodes.time.time", return_value=now + offset):
                handed.append([d["diag_id"] for d in self.sched.get_worker_runtime_config("node-1")["pending_diagnostics"]])
        self.assertEqual(handed, [[diag_id], [], [diag_id], [diag_id], []])
        self.assertEqual(self.sched.get_diagnostic(diag_id)["status"], "FAILED")

    def test_diagnostics_left_running_by_older_versions_are_failed_not_rerun(self) -> None:
        diag_id = self.sched.enqueue_node_diagnostic(node_id="node-1", kind="smoke_test")["diag_id"]
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE node_diagnostics SET status = 'RUNNING', dispatched_at = NULL, dispatch_count = 0"
                " WHERE diag_id = ?", (diag_id,),
            )
        legacy = Path(self._tmp.name) / "legacy.db"
        with closing(sqlite3.connect(self.sched.config.db_path)) as src, closing(sqlite3.connect(legacy)) as dst:
            src.backup(dst)
        with closing(sqlite3.connect(legacy)) as conn, conn:
            for column in ("dispatched_at", "dispatch_count"):
                conn.execute(f"ALTER TABLE node_diagnostics DROP COLUMN {column}")
        reopened = BrokerStorage(legacy)
        try:
            sched = BrokerScheduler(reopened, self.sched.config)
            self.assertEqual(sched.get_worker_runtime_config("node-1")["pending_diagnostics"], [])
            self.assertEqual(sched.get_diagnostic(diag_id)["status"], "FAILED")
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()


class ClaimTimePolicyTests(InvariantTestCase):
    """B9: the topology policy is checked again when a task is claimed, not only at dispatch."""

    def set_rule(self, **rule) -> None:
        self.sched.set_topology_policy(PID, {"agent_access": {WORKER: {"directory_permission": "worktree-rw", **rule}}})

    def blocked_events(self) -> list[dict]:
        return [e for e in self.sched.list_events_since(project_id=PID) if e["event_type"] == "task.policy_blocked"]

    def test_revoked_grant_holds_a_queued_task_until_restored(self) -> None:
        self.set_rule()
        self.submit("t1")
        self.set_rule(revoked=True, directory_permission="none")
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.task("t1")["status"], "QUEUED")
        self.assertEqual(self.task("t1")["attempt_no"], 1, "a held task spends no attempt")
        (event,) = self.blocked_events()
        self.assertEqual(event["severity"], "WARN")
        self.assertIn("revoked", event["payload"]["reason"])
        self.assertIn("task.policy_blocked", ACTIONABLE_EVENT_TYPES)

        self.set_rule()
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["task_id"], "t1")

    def test_lowered_directory_access_and_removed_canvas_block_claims(self) -> None:
        self.set_rule()
        self.submit("t1")
        self.set_rule(directory_permission="read-only")
        self.assertEqual(self.claim(), [])
        self.sched.set_topology_policy(PID, {"revoked": True})
        self.assertEqual(self.claim(), [])
        reasons = [e["payload"]["reason"] for e in self.blocked_events()]
        self.assertEqual(len(reasons), 2, "one notice per distinct reason")
        self.assertIn("read-only", reasons[0])
        self.assertIn("no governing canvas", reasons[1])

    def test_an_agent_only_on_a_canvas_that_does_not_govern_the_project_claims_nothing(self) -> None:
        """F61: after the governing canvas changes, a task queued for an agent that is only on the other canvas waits."""
        self.set_rule()
        self.submit("t1")
        self.set_rule(directory_permission="none", revoked=True, other_canvas=True)
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.task("t1")["status"], "QUEUED")
        (event,) = self.blocked_events()
        self.assertIn(f"does not govern '{PID}'", event["payload"]["reason"])

    def test_blocked_task_does_not_hold_up_others(self) -> None:
        self.submit("t1")
        self.submit("t2", target_agent="local-mock-2")
        self.sched.set_topology_policy(PID, {"agent_access": {WORKER: {"directory_permission": "none"}}})
        claims = self.sched.claim_tasks(node_id="node-1", executor_ids=[WORKER, "local-mock-2"], max_items=1)
        self.assertEqual([c["task_spec"]["task_id"] for c in claims], ["t2"])

    def test_removed_brain_edge_holds_only_tasks_dispatched_by_that_brain(self) -> None:
        brain_id = "owner"
        self.sched.create_brain(brain_id, "Owner", [PID])
        self.sched.set_run_owner(self.run_id, brain_id)
        policy = {
            "agent_access": {WORKER: {"directory_permission": "worktree-rw"}},
            "brain_dispatch": {brain_id: [WORKER]},
        }
        self.sched.set_topology_policy(PID, policy)
        self.sched.submit_task_dag(
            project_id=PID, run_id=self.run_id, brain_id=brain_id,
            tasks=[sample_task(project_id=PID, run_id=self.run_id, task_id="brain-task", title="Brain task")],
        )
        self.submit("operator-task", "legacy-task")
        self.assertEqual(self.task("operator-task")["dispatcher"], "operator")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET dispatcher = NULL WHERE task_id = 'legacy-task'")

        self.sched.set_topology_policy(PID, {**policy, "brain_dispatch": {}})
        self.assertEqual(
            {claim["task_spec"]["task_id"] for claim in self.claim(3)}, {"operator-task", "legacy-task"},
        )
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.task("brain-task")["status"], "QUEUED")
        self.assertEqual(self.task("brain-task")["attempt_no"], 1)
        self.assertIsNone(self.storage.query_one("SELECT 1 FROM attempts WHERE task_id = 'brain-task'"))
        (event,) = self.blocked_events()
        self.assertEqual(event["task_id"], "brain-task")
        self.assertIn(f"Brain '{brain_id}' from dispatching to '{WORKER}'", event["payload"]["reason"])

        self.sched.set_topology_policy(PID, policy)
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["task_id"], "brain-task")
        self.assertEqual(claim["attempt_no"], 1)

    def test_brain_requeues_record_the_new_dispatcher(self) -> None:
        brain_id = "owner"
        self.sched.create_brain(brain_id, "Owner", [PID])
        self.sched.set_run_owner(self.run_id, brain_id)
        next_worker = "local-mock-2"
        policy = {"brain_dispatch": {brain_id: [WORKER, next_worker]}}
        self.sched.set_topology_policy(PID, policy)
        self.submit("reject-task", "retry-task", "continue-task")
        for claim in self.claim(3):
            self.sched.submit_report(make_report(claim, idempotency_key=claim["task_spec"]["task_id"]))
        self.sched.cancel_task(project_id=PID, task_id="retry-task", reason="retry test")

        self.sched.reject_and_requeue_task(
            project_id=PID, task_id="reject-task", review_feedback="Reassign", next_target_agent=next_worker,
            brain_id=brain_id,
        )
        self.sched.retry_failed_task(project_id=PID, task_id="retry-task", brain_id=brain_id)
        self.sched.continue_task_session(project_id=PID, task_id="continue-task", message="Follow up", brain_id=brain_id)
        self.sched.set_topology_policy(PID, {})

        self.assertEqual(self.sched.claim_tasks(node_id="node-1", executor_ids=[WORKER, next_worker], max_items=3), [])
        self.assertEqual({event["task_id"] for event in self.blocked_events()},
                         {"reject-task", "retry-task", "continue-task"})
        for task_id in ("reject-task", "retry-task", "continue-task"):
            self.assertEqual(self.task(task_id)["dispatcher"], brain_id)
            self.assertEqual(self.task(task_id)["attempt_no"], 2)

        self.sched.continue_task_session(project_id=PID, task_id="continue-task", message="Operator follow-up")
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["task_id"], "continue-task")
        self.assertEqual(self.task("continue-task")["dispatcher"], "operator")


class RunAutonomyInvariantTests(InvariantTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sched.create_brain("planner", "Planner", [PID])
        self.sched.set_run_owner(self.run_id, "planner")
        self.sched.set_topology_policy(PID, {"brain_dispatch": {"planner": [WORKER]}})

    def test_awaiting_approval_is_never_claimed_or_settles_run(self) -> None:
        self.sched.set_run_autonomy(self.run_id, "suggest")
        pending = sample_task(project_id=PID, run_id=self.run_id, task_id="pending", title="Pending task")
        result = self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[pending], brain_id="planner")
        self.assertEqual(result["queued_task_ids"], [])
        self.submit("manual", sandbox_mode="read-only")
        (claim,) = self.claim(n=2)
        self.assertEqual(claim["task_spec"]["task_id"], "manual")
        self.sched.submit_report(make_report(claim, idempotency_key="manual"))
        self.sched.accept_and_merge_task(project_id=PID, task_id="manual")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "ACTIVE")
        self.assertEqual(self.task("pending")["status"], "AWAITING_APPROVAL")
        self.assertEqual(self.claim(), [])
        self.assertIsNone(self.storage.query_one("SELECT 1 FROM leases WHERE task_id = 'pending'"))
        self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], 1)

    def test_semi_brain_cannot_merge_high_risk_task(self) -> None:
        self.submit("high-risk")
        (claim,) = self.claim()
        report = make_report(claim, idempotency_key="high-risk")
        report["git"]["changed_files"] = [{"path": ".env.example", "change_type": "M", "additions": 1, "deletions": 0}]
        self.sched.submit_report(report)
        with patch("ma_broker.scheduling.review.accept_and_merge_branch") as merge:
            result = self.sched.accept_and_merge_task(project_id=PID, task_id="high-risk", brain_id="planner")
            merge.assert_not_called()
        self.assertEqual(result["status"], "NEEDS_OPERATOR")
        self.assertFalse(result["merged"])
        self.assertEqual(self.task("high-risk")["status"], "IN_REVIEW")

    def dispatch(self, *task_ids: str) -> list[str]:
        """The Brain's submission; returns which of its tasks wait for the operator (all or none)."""
        specs = [sample_task(project_id=PID, run_id=self.run_id, task_id=t, title=f"Task {t}") for t in task_ids]
        result = self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=specs, brain_id="planner")
        waiting = [t for t in task_ids if self.task(t)["status"] == "AWAITING_APPROVAL"]
        self.assertEqual(result["queued_task_ids"], [t for t in task_ids if t not in waiting])
        # At the suggest level every task waits, so the result does not call it a grown plan.
        grown = [] if self.sched.get_run(self.run_id)["autonomy"] == "suggest" else waiting
        self.assertEqual(result.get("awaiting_approval", {}).get("task_ids", []), grown)
        return waiting

    def hold_turn(self, holder: str, *, expires_in: float = 3600) -> None:
        with self.storage.transaction() as conn:
            conn.execute("UPDATE brains SET lease_holder = ?, lease_expires_at = ? WHERE brain_id = 'planner'",
                         (holder, time.time() + expires_in))

    def test_a_grown_plan_waits_as_a_whole_and_keeps_the_run_open(self) -> None:
        self.sched.set_land_verification_commands(PID, [{"name": "full", "cmd": "python -m pytest -q", "required": True}])
        plan = [f"p{n}" for n in range(8)]
        self.assertEqual(self.dispatch(*plan), [])
        self.assertEqual(self.dispatch("a1", "a2"), [])
        self.sched.cancel_task(project_id=PID, task_id="a1", brain_id="planner")  # was dispatched: still counts
        self.submit("manual-1", "manual-2")
        self.assertEqual(self.dispatch("b1", "b2", "b3"), ["b1", "b2", "b3"], "2 + 3 is over half of 8")
        self.assertEqual(self.dispatch("c1"), ["c1"], "a smaller submission does not get around the wait")
        self.submit("manual-3")
        self.assertEqual({claim["task_spec"]["task_id"] for claim in self.claim(n=20)},
                         {*plan, "a2", "manual-1", "manual-2", "manual-3"})

        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'ACCEPTED', merge_commit = 'abc' WHERE status = 'LEASED'"
                         " AND task_id != 'manual-3'")
        self.sched.cancel_task(project_id=PID, task_id="manual-3")  # the last open task apart from the waiting ones
        checks = "SELECT status FROM run_checks WHERE run_id = ?"
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "ACTIVE")
        self.assertEqual(self.storage.query_all(checks, (self.run_id,)), [])
        # After a failed closing check the run may be finished with a reason, but not while additions wait.
        with self.storage.transaction() as conn:
            conn.execute("INSERT INTO run_checks (check_id, project_id, run_id, status, commit_sha, created_at)"
                         " VALUES ('rc-failed', ?, ?, 'FAILED', 'earlier-head', ?)", (PID, self.run_id, utc_now_iso()))
        with self.assertRaises(StateConflictError):
            self.sched.finish_run(project_id=PID, run_id=self.run_id, reason="Done", brain_id="planner")

        self.assertEqual(self.sched.reject_run_dag(self.run_id, "Too much")["dropped_task_ids"], ["b1", "b2", "b3", "c1"])
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")
        self.assertEqual(len(self.storage.query_all(checks, (self.run_id,))), 2, "the closing check ran only now")
        self.assertEqual(self.dispatch("d1", "d2"), [], "rejected tasks do not count: 2 + 2 is half of 8, not over it")
        self.assertEqual(self.dispatch("d3"), ["d3"])

    def test_an_approval_makes_the_additions_plan_and_starts_the_count_again(self) -> None:
        self.dispatch("p1")
        self.assertEqual(self.dispatch("a1", "a2", "a3"), [], "three additions never ask, however small the plan")
        self.assertEqual(self.dispatch("b1", "b2"), ["b1", "b2"])
        self.sched.approve_run_dag(self.run_id, ["b1"])
        # The plan is now p1, a1-a3 and b1; b2 still waits and counts as the first addition.
        self.assertEqual(self.dispatch("c1", "c2"), [])
        self.assertEqual(self.dispatch("c3"), ["c3"])
        self.sched.approve_run_dag(self.run_id, [])  # approves nothing, so nothing starts again
        self.assertEqual(self.dispatch("c4"), ["c4"])

        # Suggestions are plan once they are approved, not before.
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="suggestions", brain_id="planner")["run_id"]
        self.assertEqual(self.dispatch("q1"), [])
        self.sched.set_run_autonomy(self.run_id, "suggest")
        suggested = [f"s{n}" for n in range(7)]
        self.assertEqual(self.dispatch(*suggested), suggested)
        (item,) = [item for item in self.sched.get_operator_inbox(PID)["items"]
                   if (item["run_id"], item["kind"]) == (self.run_id, "awaiting_approval")]
        self.assertNotIn("reason", item)
        self.sched.set_run_autonomy(self.run_id, "semi")
        self.assertEqual(self.dispatch("t1", "t2", "t3", "t4"), ["t1", "t2", "t3", "t4"])
        self.sched.approve_run_dag(self.run_id, suggested)
        self.sched.reject_run_dag(self.run_id, "Only the suggestions")
        self.assertEqual(self.dispatch("u1", "u2", "u3", "u4"), [], "half of q1 and the seven approved suggestions")
        self.assertEqual(self.dispatch("u5"), ["u5"])

    def test_the_first_turn_and_other_autonomy_levels_make_the_plan(self) -> None:
        self.sched.set_run_autonomy(self.run_id, "suggest")
        self.assertEqual(self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, brain_id="planner", tasks=[
            sample_task(project_id=PID, run_id=self.run_id, task_id="refused", title="Refused plan"),
        ]).keys() & {"awaiting_approval"}, set())
        self.sched.reject_run_dag(self.run_id, "Plan it differently")
        self.sched.set_run_autonomy(self.run_id, "semi")
        self.hold_turn("turn-1")
        self.assertEqual(self.dispatch("p1"), [], "after the whole plan was refused, the next dispatch is the first")
        self.assertEqual(self.dispatch("p2", "p3", "p4", "p5"), [], "the same turn still plans")
        self.hold_turn("turn-1", expires_in=-1)  # not reclaimed yet, but over
        self.assertEqual(self.dispatch("e1", "e2", "e3", "e4"), ["e1", "e2", "e3", "e4"])
        self.sched.reject_run_dag(self.run_id, "Not now")
        self.hold_turn("turn-2")
        self.sched.set_run_autonomy(self.run_id, "full")
        self.assertEqual(self.dispatch("f1", "f2", "f3", "f4", "f5"), [])
        self.sched.set_run_autonomy(self.run_id, "semi")
        self.assertEqual(self.dispatch("s1", "s2", "s3", "s4", "s5"), [], "half of the 10 planned at any level")
        self.assertEqual(self.dispatch("s6"), ["s6"])

    def test_tasks_from_before_the_upgrade_are_the_plan(self) -> None:
        self.submit(*(f"old{n}" for n in range(8)))
        with self.storage.transaction() as conn:
            conn.execute("ALTER TABLE tasks DROP COLUMN plan_role")
            conn.execute("ALTER TABLE runs DROP COLUMN plan_turn")
        db_path = self.storage.db_path
        self.storage.close()
        self.storage = BrokerStorage(db_path)
        self.addCleanup(self.storage.close)
        self.sched = BrokerScheduler(self.storage, self.sched.config)
        self.assertEqual(self.dispatch("a1", "a2", "a3", "a4"), [])
        self.assertEqual(self.dispatch("a5"), ["a5"])


class BrainSelfPermissionTests(InvariantTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sched.create_brain(WORKER, "Brain executor", [PID])
        self.sched.set_run_owner(self.run_id, WORKER)
        self.sched.set_topology_policy(PID, {"brain_dispatch": {WORKER: [WORKER]}})

    def test_brain_cannot_dispatch_to_itself_with_self_edit_disabled(self) -> None:
        spec = sample_task(project_id=PID, run_id=self.run_id, task_id="self-task", title="Self task")
        with self.assertRaisesRegex(PolicyViolationError, "Allow self-edit"):
            self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[spec], brain_id=WORKER)
        self.assertIsNone(self.storage.query_one("SELECT 1 FROM tasks WHERE task_id = 'self-task'"))

    def test_brain_cannot_reassign_a_retry_or_rejection_to_itself_with_self_edit_disabled(self) -> None:
        other_agent = "local-mock-2"
        self.submit("reject-task", "retry-task", target_agent=other_agent)
        for claim in self.sched.claim_tasks(node_id="node-1", executor_ids=[other_agent], max_items=2):
            self.sched.submit_report(make_report(claim, idempotency_key=claim["task_spec"]["task_id"]))
        self.sched.cancel_task(project_id=PID, task_id="retry-task")

        for task_id, requeue, extra in (
            ("retry-task", self.sched.retry_failed_task, {}),
            ("reject-task", self.sched.reject_and_requeue_task, {"review_feedback": "Revise"}),
        ):
            with self.subTest(task_id=task_id):
                before = self.task(task_id)
                with self.assertRaisesRegex(PolicyViolationError, "Allow self-edit"):
                    requeue(project_id=PID, task_id=task_id, next_target_agent=WORKER, brain_id=WORKER, **extra)
                self.assertEqual(self.task(task_id), before)

    def test_disabled_self_approval_blocks_brain_and_auto_merge_but_allows_operator(self) -> None:
        self.sched.create_or_update_run(
            project_id=PID, run_id=self.run_id, goal="invariants", auto_merge_low_risk=True,
        )
        self.submit("self-task")
        (claim,) = self.claim()
        with patch(
            "ma_broker.scheduling.review.accept_and_merge_branch",
            return_value=MergeOutcome(merged=True, integration_commit="merged-head"),
        ) as merge:
            report = self.sched.submit_report(make_report(claim, idempotency_key="self-task"))
            self.assertEqual(report["task_status"], "IN_REVIEW")
            with self.assertRaisesRegex(PolicyViolationError, "operator or another Brain"):
                self.sched.accept_and_merge_task(project_id=PID, task_id="self-task", brain_id=WORKER)
            merge.assert_not_called()
            self.assertEqual(self.task("self-task")["status"], "IN_REVIEW")
            self.assertTrue(self.sched.accept_and_merge_task(project_id=PID, task_id="self-task")["merged"])
            merge.assert_called_once()

    def test_self_approval_uses_the_selected_attempts_executor_after_reassignment(self) -> None:
        self.submit("self-task", sandbox_mode="read-only")
        (first,) = self.claim()
        self.sched.submit_report(make_report(first, idempotency_key="first"))

        other_agent = "local-mock-2"
        self.sched.reject_and_requeue_task(
            project_id=PID, task_id="self-task", review_feedback="Try another agent", next_target_agent=other_agent,
            fresh=True,
        )
        (second,) = self.sched.claim_tasks(node_id="node-1", executor_ids=[other_agent], max_items=1)
        self.sched.submit_report(make_report(second, idempotency_key="second"))
        with self.assertRaisesRegex(PolicyViolationError, "operator or another Brain"):
            self.sched.accept_and_merge_task(
                project_id=PID, task_id="self-task", brain_id=WORKER, attempt_no=first["attempt_no"],
            )
        self.assertTrue(self.sched.accept_and_merge_task(
            project_id=PID, task_id="self-task", brain_id=WORKER, attempt_no=second["attempt_no"],
        )["merged"])


class ExecutorConcurrencyCapTests(InvariantTestCase):
    """B21: the Broker enforces each executor's max_concurrency when leasing."""

    def register_executor(self, max_concurrency: int) -> None:
        self.register(executors=[{
            "agent_id": WORKER, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": ["code_edit"], "max_concurrency": max_concurrency, "current_load": 0,
        }])

    def test_registered_cap_limits_live_leases(self) -> None:
        self.register_executor(1)
        self.submit("t1", "t2")
        (first,) = self.claim(2)
        self.assertEqual(self.claim(2), [], "slot is held until the lease ends")
        self.sched.submit_report(make_report(first, idempotency_key="cap-1"))
        (second,) = self.claim(2)
        self.assertNotEqual(second["task_spec"]["task_id"], first["task_spec"]["task_id"])

    def test_cancel_and_reclaim_free_the_slot(self) -> None:
        self.register_executor(1)
        self.submit("t1", "t2", "t3")
        (first,) = self.claim()
        self.sched.cancel_task(project_id=PID, task_id=first["task_spec"]["task_id"])
        (second,) = self.claim()
        self.expire_lease(second)
        self.sched.reap_expired_leases()
        self.assertEqual(len(self.claim()), 1)

    def test_managed_config_overrides_the_registration(self) -> None:
        self.register_executor(1)
        self.sched.upsert_node_executor("node-1", {"agent_id": WORKER, "executor_type": "mock", "max_concurrency": 2})
        self.submit("t1", "t2", "t3")
        self.assertEqual(len(self.claim(3)), 2)
        self.assertEqual(self.claim(3), [])


class WorkerPushLeaseTests(InvariantTestCase):
    """B20 (invariants 3 and 6): a Worker pushes only the branch of a lease it currently holds."""

    def ref(self, claim: dict) -> str:
        return f"refs/heads/{claim['branch']}"

    def assert_refused(self, refs: list[str], node_id: str | None = None, why: str = "") -> None:
        with self.assertRaises(PolicyViolationError, msg=why):
            self.sched.check_worker_push_refs(PID, refs, node_id)

    def test_live_lease_may_push_its_own_branch_only(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        self.sched.check_worker_push_refs(PID, [self.ref(claim)], "node-1")
        self.sched.check_worker_push_refs(PID, [self.ref(claim)], None)
        self.assert_refused([self.ref(claim)], "node-2", "another node's credentials")
        self.assert_refused([self.ref(claim).replace("-a1", "-a2")], why="a branch without a lease")
        self.assertRaises(PolicyViolationError, self.sched.check_worker_push_refs, "other", [self.ref(claim)])

    def test_cancelled_expired_and_superseded_attempts_cannot_push(self) -> None:
        self.submit("t1", "t2")
        first, second = self.claim(2)
        self.sched.cancel_task(project_id=PID, task_id=first["task_spec"]["task_id"])
        self.assert_refused([self.ref(first)], why="cancelled")

        self.expire_lease(second)
        self.assert_refused([self.ref(second)], why="expired but not yet reaped")
        self.sched.reap_expired_leases()
        (again,) = self.claim()
        self.assertEqual(again["task_spec"]["task_id"], second["task_spec"]["task_id"])
        self.assertNotEqual(again["branch"], second["branch"])
        self.assert_refused([self.ref(second)], why="superseded by a newer attempt")
        self.sched.check_worker_push_refs(PID, [self.ref(again)], "node-1")

    def test_submitted_attempt_cannot_push_again(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="push-1"))
        self.assert_refused([self.ref(claim)], why="lease completed on report")


class NodeImportPushTests(InvariantTestCase):
    """F60 (invariant 3): a node's credential writes a project's import/ ref only while it runs the import into
    that project the operator confirmed, and the gateway's static rule lets import/ through only to that check."""

    def test_a_node_writes_an_import_ref_only_while_it_runs_that_import(self) -> None:
        from ma_git.git_http_gateway import RefPolicyError, check_worker_ref_policy

        self.sched.register_project(sample_project_cfg("fresh"), seed_repo=False)  # created, no code yet
        token = self.sched.create_pairing_token(label="laptop")["pairing_token"]
        self.sched.pair_worker_node(pairing_token=token, node_id="laptop")
        self.sched.register_worker({
            "schema_version": "1.0", "node_id": "laptop", "host_os": "windows", "reported_at": utc_now_iso(),
            "executors": [],
        })
        ref = "refs/heads/import/main"

        def refused(project_id: str, refs: list[str], node_id: str | None, why: str) -> None:
            with self.assertRaises(PolicyViolationError, msg=why):
                self.sched.check_worker_push_refs(project_id, refs, node_id)

        refused("fresh", [ref], "laptop", "no import running")
        self.sched.request_import_push(
            "fresh", node_id="laptop", path="C:/Users/me/app", commit="a" * 40, branch="main", embedded_node_id=None,
        )
        refused("fresh", [ref], "laptop", "requested but not yet picked up by the node")
        (diag,) = self.sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
        self.sched.check_worker_push_refs("fresh", [ref], "laptop")
        with self.assertRaisesRegex(PolicyViolationError, "paired node's own credential"):
            self.sched.check_worker_push_refs("fresh", [ref], None)  # the shared built-in Worker token
        refused("fresh", [ref], "node-1", "another node")
        refused("fresh", ["refs/heads/import/other"], "laptop", "another branch")
        refused(PID, [ref], "laptop", "another project, which has code")
        refused("fresh", [ref, "refs/heads/agent/fresh/t1/x-a1"], "laptop", "mixed with a task branch")
        with self.assertRaises(RefPolicyError):
            check_worker_ref_policy("fresh", [ref])  # without the Broker's check, import/ stays closed
        check_worker_ref_policy("fresh", [ref], allow_import=True)
        with self.storage.transaction() as conn:
            conn.execute("UPDATE projects SET integration_commit = ? WHERE project_id = 'fresh'", ("b" * 40,))
        refused("fresh", [ref], "laptop", "the project got its code another way meanwhile")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE projects SET integration_commit = NULL WHERE project_id = 'fresh'")
        self.sched.check_worker_push_refs("fresh", [ref], "laptop")
        self.sched.record_diagnostic_result(
            diag_id=diag["diag_id"], result={"status": "FAILED", "summary": "x"}, reporting_node_id="laptop",
        )
        refused("fresh", [ref], "laptop", "the import finished")

        # Syncing later commits from the node writes one staging ref, only while that sync runs (the Broker then
        # fast-forwards the integration branch only).
        sync_ref = "refs/heads/import/node-sync"
        with self.storage.transaction() as conn:
            conn.execute("UPDATE projects SET integration_commit = ? WHERE project_id = 'fresh'", ("b" * 40,))
            conn.execute(
                "INSERT INTO project_node_sources (project_id, node_id, path, is_git, \"commit\", imported_at)"
                " VALUES ('fresh', 'laptop', 'C:/Users/me/app', 1, ?, ?)", ("b" * 40, utc_now_iso()),
            )
        refused("fresh", [sync_ref], "laptop", "no sync running")
        self.sched.request_node_sync("fresh", embedded_node_id=None)
        (sync,) = self.sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
        self.sched.check_worker_push_refs("fresh", [sync_ref], "laptop")
        refused("fresh", [sync_ref], "node-1", "another node")
        refused("fresh", ["refs/heads/agent/integration"], "laptop", "the integration branch itself")
        refused("fresh", [ref], "laptop", "an import ref of a project that has code")
        refused(PID, [sync_ref], "laptop", "another project's sync ref, while this one's sync runs")
        self.sched.record_diagnostic_result(
            diag_id=sync["diag_id"], result={"status": "FAILED", "summary": "x"}, reporting_node_id="laptop",
        )
        refused("fresh", [sync_ref], "laptop", "the sync finished")


class TimedOutAttemptTests(InvariantTestCase):
    """B57: a timed-out attempt's files reach the next attempt via its branch, but never count as delivered (2)."""

    def setUp(self) -> None:
        super().setUp()
        self.bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        self.verify_cmd = f'"{sys.executable}" -c "pass"'

    def worker(self, node_id: str, adapter: MockAdapter | None = None) -> WorkerDaemon:
        root = Path(self._tmp.name) / f"worker-{node_id}"
        return WorkerDaemon(
            WorkerConfig(node_id=node_id, local_root=root), adapters={WORKER: adapter or MockAdapter(WORKER)},
        )

    def run_timed_out(self, claim: dict, files: dict[str, str], *, tree_exited: bool | None = True) -> dict:
        """Run `claim` on a Worker whose executor writes `files` and then hits its time limit."""

        class TimingOut(MockAdapter):
            async def _perform_work(self, handle: ExecutionHandle, is_followup: bool = False) -> ExecutionEvent:
                for name, text in files.items():
                    target = handle.invocation.worktree_path / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(text, encoding="utf-8")
                if tree_exited is not None:  # What terminate_tree() recorded for the real process tree.
                    handle.backend_ref["managed"] = MagicMock(tree_exited=tree_exited)
                return ExecutionEvent(kind="failed", message="Executor timed out", stage="TIMED_OUT")

        daemon = self.worker("node-1", TimingOut(WORKER))
        prepare = daemon.worktree_mgr.prepare_worktree
        with (
            patch.object(daemon.worktree_mgr, "prepare_worktree",
                         side_effect=lambda **kw: prepare(**{**kw, "remote_url": str(self.bare)})),
            patch.object(daemon, "_send_heartbeat"),
            patch.object(daemon, "_upload_artifacts_typed", return_value=[]),
            patch.object(daemon, "_submit_report_with_spool", side_effect=self.sched.submit_report),
            patch.object(daemon, "_queue_account_probe"),
        ):
            return asyncio.run(daemon.process_claimed_task(claim))["report"]

    def remote_branch(self, branch: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "--git-dir", str(self.bare), "log", "-1", "--format=%H%n%s", f"refs/heads/{branch}"],
            capture_output=True, text=True,
        )

    def test_timed_out_attempt_pushes_unfinished_work_and_the_next_attempt_continues_it(self) -> None:
        self.submit("t1", verify_cmd=self.verify_cmd)
        (first,) = self.claim()
        report = self.run_timed_out(first, {"partial.py": "def half_done():\n    pass\n"})
        self.assertEqual(report["status"], "TIMED_OUT")
        self.assertTrue(report["git"]["pushed"])
        head, subject = self.remote_branch(first["branch"]).stdout.split("\n", 1)
        self.assertEqual(head, report["git"]["head_commit"])
        self.assertTrue(subject.startswith("[incomplete: timed out] ") and "[task:" not in subject, subject)
        self.assertEqual(self.task("t1")["status"], "QUEUED")

        # Another node: the files come from the pushed branch, not from the old worktree.
        (retry,) = self.sched.claim_tasks(node_id="node-2", executor_ids=[WORKER])
        ctx = retry["task_spec"]["context_pack"]
        self.assertEqual(ctx["resume_from_branch"], first["branch"])
        self.assertIn("Previous attempt status: TIMED_OUT", ctx["followup_prompt"])
        self.assertIn("unfinished changes are already in your worktree", ctx["followup_prompt"])
        self.assertIn("instead of redoing the work", ctx["followup_prompt"])
        other = self.worker("node-2")
        prepare = other.worktree_mgr.prepare_worktree
        with patch.object(other.worktree_mgr, "prepare_worktree",
                          side_effect=lambda **kw: prepare(**{**kw, "remote_url": str(self.bare)})):
            resumed = asyncio.run(other.workspace.prepare(retry, retry["attempt_no"], AsyncMock()))
        self.assertEqual((resumed.path / "partial.py").read_text(encoding="utf-8"), "def half_done():\n    pass\n")
        self.assertEqual(
            subprocess.check_output(["git", "-C", str(resumed.path), "rev-parse", "HEAD"], text=True).strip(), head,
        )

    def test_timed_out_attempt_with_failed_gates_or_a_live_process_is_not_pushed(self) -> None:
        credential = " ".join(("Bearer", "fixture-" + "timeout-token"))
        for task_id, files, forbidden, tree_exited, blocker in (
            ("secret", {"leak.txt": f"+++ {credential}\n"}, [], True, None),
            ("path", {"locked/file.txt": "x\n"}, ["locked/**"], True, None),
            ("live", {"partial.py": "x = 1\n"}, [], False, "still running after the timeout"),
        ):
            with self.subTest(task_id=task_id):
                self.submit(task_id, verify_cmd=self.verify_cmd)
                (claim,) = self.claim()
                claim["task_spec"].setdefault("context_pack", {})["forbidden_paths"] = forbidden
                report = self.run_timed_out(claim, files, tree_exited=tree_exited)
                self.assertEqual(report["status"], "TIMED_OUT")
                self.assertFalse(report["git"]["pushed"])
                self.assertEqual(report["git"]["head_commit"], report["git"]["base_commit"])
                self.assertNotEqual(self.remote_branch(claim["branch"]).returncode, 0)
                if blocker:
                    self.assertTrue(any(blocker in item for item in report["blockers"]), report["blockers"])
                self.sched.cancel_task(project_id=PID, task_id=task_id)

    def test_timed_out_attempt_is_never_accepted_or_auto_merged(self) -> None:
        """Even with a pushed branch and every gate green, a TIMED_OUT attempt is not a deliverable."""
        self.sched.create_or_update_run(project_id=PID, run_id=self.run_id, goal="invariants", auto_merge_low_risk=True)
        integration = self.sched.get_project(PID)["integration_commit"]
        self.submit("t1", verify_cmd=self.verify_cmd)
        (first,) = self.claim()
        root = Path(self._tmp.name)
        manager = WorktreeManager(root / "repos", root / "worktrees")
        path, branch = manager.prepare_worktree(
            project_id=PID, remote_url=str(self.bare), task_id="t1", attempt_no=1, agent_id=WORKER,
            base_commit=first["task_spec"]["base_commit"],
        )
        (path / "partial.py").write_text("x = 1\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(
            wt_path=path, branch=branch, task_id="t1", agent_id=WORKER, title="t1", incomplete_reason="timed out",
        )
        timed_out = make_report(first, idempotency_key="timeout-1", status="TIMED_OUT")
        timed_out["git"].update(base_commit=first["task_spec"]["base_commit"], head_commit=head, pushed=pushed)
        response = self.sched.submit_report(timed_out)
        self.assertNotIn("auto_merged", response)
        self.assertEqual(response["task_status"], "QUEUED")

        # The next attempt asks for a decision, so the task is reviewable while attempt 1 stays TIMED_OUT.
        (second,) = self.claim()
        self.sched.submit_report(make_report(second, idempotency_key="timeout-2", status="BLOCKED_NEEDS_DECISION"))
        self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")
        brain = self.sched.create_brain("owner", "Owner", [PID])
        self.assertTrue(brain)
        self.sched.set_run_owner(self.run_id, "owner")
        self.sched.set_topology_policy(PID, {"brain_dispatch": {"owner": [WORKER]}})
        for kwargs in ({}, {"brain_id": "owner"}, {"auto_merge": True}, {"skip_cross_review": True}):
            with self.subTest(**kwargs), self.assertRaisesRegex(StateConflictError, "ended TIMED_OUT"):
                self.sched.accept_and_merge_task(project_id=PID, task_id="t1", attempt_no=1, **kwargs)

        app = create_unified_app(self.sched.config, auto_seed_project=False)
        self.addCleanup(app.state.storage.close)

        async def studio_accept() -> httpx.Response:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                return await client.post("/api/live/tasks/t1/accept", json={"project_id": PID, "attempt_no": 1})

        refused = asyncio.run(studio_accept())
        self.assertEqual(refused.status_code, 400, refused.text)
        self.assertIn("ended TIMED_OUT", refused.text)
        self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")
        self.assertEqual(self.sched.get_project(PID)["integration_commit"], integration)
        self.assertEqual(self.storage.query_all("SELECT * FROM merge_checks"), [])

    def test_continue_restores_unpushed_files_on_the_same_node_and_agent(self) -> None:
        """continue_task_session used to drop the retry context, so local restore silently never ran."""
        self.submit("t1", verify_cmd=self.verify_cmd)
        (first,) = self.claim()
        daemon = self.worker("node-1")
        prepare = daemon.worktree_mgr.prepare_worktree

        def checkout(claim: dict):
            with patch.object(daemon.worktree_mgr, "prepare_worktree",
                              side_effect=lambda **kw: prepare(**{**kw, "remote_url": str(self.bare)})):
                return asyncio.run(daemon.workspace.prepare(claim, claim["attempt_no"], AsyncMock()))

        original = checkout(first)
        (original.path / "kept.txt").write_text("unpushed\n", encoding="utf-8")
        report = make_report(first, idempotency_key="continue-1", status="TIMED_OUT")
        report["git"].update(base_commit=first["task_spec"]["base_commit"], pushed=False)
        report["session_id"] = "local-session"
        self.sched.submit_report(report)
        self.sched.cancel_task(project_id=PID, task_id="t1")
        self.sched.continue_task_session(project_id=PID, task_id="t1", message="Keep going")
        (resumed,) = self.claim()
        self.assertTrue(resumed["task_context"]["reuse_worktree"])
        ctx = resumed["task_spec"]["context_pack"]
        self.assertEqual((ctx["followup_prompt"], ctx["resume_session_id"]), ("Keep going", "local-session"))
        self.assertEqual((checkout(resumed).path / "kept.txt").read_text(encoding="utf-8"), "unpushed\n")

    def _retried_clean_task(self) -> tuple[dict, dict, Callable[[dict], Path]]:
        """B182: a writable task that must leave no changes timed out with a file left behind, and was retried on the
        same machine. Returns what the retry said, its claim, and a function that prepares a claim's worktree."""
        spec = sample_task(project_id=PID, run_id=self.run_id, task_id="t1", title="Check t1", verify_cmd=self.verify_cmd)
        spec["verification"]["require_clean_git_diff"] = True
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[spec])
        (first,) = self.claim()
        daemon = self.worker("node-1")
        prepare = daemon.worktree_mgr.prepare_worktree

        def checkout(claim: dict) -> Path:
            with patch.object(daemon.worktree_mgr, "prepare_worktree",
                              side_effect=lambda **kw: prepare(**{**kw, "remote_url": str(self.bare)})):
                return asyncio.run(daemon.workspace.prepare(claim, claim["attempt_no"], AsyncMock())).path

        (checkout(first) / "leftover.txt").write_text("scratch\n", encoding="utf-8")
        report = make_report(first, idempotency_key="clean-1", status="TIMED_OUT")
        report["git"].update(base_commit=first["task_spec"]["base_commit"], pushed=False)
        report["session_id"] = "local-session"
        self.sched.submit_report(report)
        self.sched.cancel_task(project_id=PID, task_id="t1")
        result = self.sched.retry_failed_task(project_id=PID, task_id="t1")
        (claim,) = self.claim()
        return result, claim, checkout

    def assert_clean_start(self, path: Path, claim: dict) -> None:
        git = ["git", "-C", str(path)]
        self.assertEqual(subprocess.check_output([*git, "status", "--porcelain"], text=True), "")
        self.assertEqual(
            subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip(), claim["task_spec"]["base_commit"],
        )

    def test_retry_of_a_task_that_must_leave_no_changes_keeps_the_session_without_the_old_files(self) -> None:
        result, claim, checkout = self._retried_clean_task()
        base = claim["task_spec"]["base_commit"]
        self.assertEqual(result["start"], {"session": "continue", "code": "base", "commit": base[:12]})
        self.assertIs(claim["task_context"]["reuse_worktree"], False)  # what an older Worker goes by
        self.assertEqual(set(claim["task_context"]), {"previous_attempt", "reuse_worktree"})
        ctx = claim["task_spec"]["context_pack"]
        self.assertEqual(ctx["resume_session_id"], "local-session")
        self.assertIn("the files your previous attempt left are gone", ctx["followup_prompt"])
        self.assertIn("The previous attempt ran out of time.", ctx["followup_prompt"])
        self.assertNotIn("continue from them", ctx["followup_prompt"])
        self.assert_clean_start(checkout(claim), claim)

    def test_worker_keeps_old_files_out_of_a_clean_task_when_an_older_broker_asks_for_them(self) -> None:
        _, claim, checkout = self._retried_clean_task()
        claim["task_context"]["reuse_worktree"] = True
        self.assert_clean_start(checkout(claim), claim)

        # The same Broker would also continue a branch pushed before the task was changed to leave no changes.
        author = Path(self._tmp.name) / "author"
        git = ["git", "-C", str(author), "-c", "user.name=Test", "-c", "user.email=test@example.com"]
        subprocess.run(["git", "clone", "-q", str(self.bare), str(author)], check=True)
        subprocess.run([*git, "checkout", "-q", "--detach", claim["task_spec"]["base_commit"]], check=True)
        (author / "pushed.txt").write_text("old\n", encoding="utf-8")
        subprocess.run([*git, "add", "pushed.txt"], check=True)
        subprocess.run([*git, "commit", "-qm", "old work"], check=True)
        old_branch = claim["task_context"]["previous_attempt"]["branch"]
        subprocess.run([*git, "push", "-q", "origin", f"HEAD:refs/heads/{old_branch}"], check=True)
        old_head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        claim["task_spec"]["context_pack"]["resume_from_branch"] = old_branch
        self.assert_clean_start(checkout(claim), claim)
        claim["task_context"]["merge_base_update"] = {"from_branch": old_branch, "from_commit": old_head}
        self.assert_clean_start(checkout(claim), claim)


class ManagedProcessTreeTests(unittest.TestCase):
    """B57: a timed-out executor's files are pushed only once its whole process tree is confirmed gone."""

    @unittest.skipIf(sys.platform.startswith("win"), "POSIX process groups")
    def test_terminate_tree_waits_for_grandchildren_and_reports_it(self) -> None:
        from ma_worker import win_job

        async def scenario(alive: bool) -> tuple[bool | None, int]:
            with tempfile.TemporaryDirectory() as td:
                managed = await win_job.spawn_managed_process(
                    "sleep 30 & echo $!; wait", cwd=Path(td), shell=True,
                )
                grandchild = int((await managed.proc.stdout.readline()).decode().strip())
                if alive:
                    with patch.object(win_job, "TREE_EXIT_WAIT_SEC", 0.3), \
                            patch.object(win_job, "_process_group_alive", return_value=True):
                        await managed.terminate_tree()
                else:
                    await managed.terminate_tree()
                return managed.tree_exited, grandchild

        exited, grandchild = asyncio.run(scenario(alive=False))
        self.assertTrue(exited)
        with self.assertRaises(ProcessLookupError):
            os.kill(grandchild, 0)
        self.assertFalse(asyncio.run(scenario(alive=True))[0])

    @unittest.skipIf(sys.platform.startswith("win"), "POSIX sessions")
    def test_terminate_tree_ends_a_command_that_runs_in_a_session_of_its_own(self) -> None:
        """Agent CLIs start each command that way: stopping a task used to leave its command running to the end."""
        from ma_worker import win_job

        # The "CLI" starts a command in a new session, and that one a process of its own beside it.
        cli = ("import subprocess, sys; p = subprocess.Popen(['sh', '-c', 'sleep 30 & echo $$ $!; wait'],"
               " start_new_session=True); p.wait()")

        async def scenario(table) -> tuple[bool | None, list[int]]:
            with tempfile.TemporaryDirectory() as td, table:
                managed = await win_job.spawn_managed_process([sys.executable, "-c", cli], cwd=Path(td))
                pids = [int(pid) for pid in (await managed.proc.stdout.readline()).split()]
                await managed.terminate_tree()
                return managed.tree_exited, pids

        exists = Path.exists
        for name, table in (
            ("the system's own way", contextlib.nullcontext()),
            ("without /proc", patch.object(Path, "exists", lambda self: str(self) != "/proc/self/stat" and exists(self))),
        ):
            with self.subTest(name):
                exited, pids = asyncio.run(scenario(table))
                self.assertTrue(exited)
                self.assertEqual(len(pids), 2)
                for pid in pids:
                    self.assertFalse(win_job._process_alive(pid))


class PostMergeVerificationTests(InvariantTestCase):
    """B22: with post-merge verification the integration branch moves only after the merge result passes."""

    def setUp(self) -> None:
        super().setUp()
        cfg = sample_project_cfg(PID)
        cfg["post_merge_verification"] = {"commands": [{"name": "suite", "cmd": "python -m pytest -q", "required": True}]}
        self.sched.register_project(cfg)
        self.register()
        self.bare = self.sched.config.bare_repos_dir / f"{PID}.git"

    def integration_head(self) -> str:
        return subprocess.run(
            ["git", "--git-dir", str(self.bare), "rev-parse", "refs/heads/agent/integration"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    def branch_exists(self, branch: str) -> bool:
        return subprocess.run(
            ["git", "--git-dir", str(self.bare), "rev-parse", "--verify", f"refs/heads/{branch}"],
            capture_output=True, text=True,
        ).returncode == 0

    def finish(self, task_id: str, filename: str) -> None:
        """Claim `task_id`, commit one file on its branch, push it and report success."""
        claims = self.__dict__.setdefault("_claims", {})
        if task_id not in claims:
            claims.update({c["task_spec"]["task_id"]: c for c in self.claim(5)})
        claim = claims.pop(task_id)
        root = Path(self._tmp.name)
        manager = WorktreeManager(root / "repos", root / "worktrees")
        spec = claim["task_spec"]
        path, branch = manager.prepare_worktree(
            project_id=PID, remote_url=str(self.bare), task_id=task_id, attempt_no=claim["attempt_no"],
            agent_id=WORKER, base_commit=spec["base_commit"],
        )
        (path / filename).write_text(f"{task_id}\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(
            wt_path=path, branch=branch, task_id=task_id, agent_id=WORKER, title=task_id,
        )
        report = make_report(claim, idempotency_key=f"{task_id}-a{claim['attempt_no']}")
        report["git"].update(head_commit=head, pushed=pushed)
        self.sched.submit_report(report)

    def check(self, task_id: str) -> dict:
        row = self.storage.query_one(
            "SELECT * FROM merge_checks WHERE task_id = ? ORDER BY rowid DESC LIMIT 1", (task_id,),
        )
        assert row is not None
        return row

    def answer(self, task_id: str, *, passed: bool = True, **extra) -> None:
        diag_id = self.check(task_id)["diag_id"]
        result = {
            "status": "PASSED" if passed else "FAILED",
            "checks": [{"name": "suite", "passed": passed, "exit_code": 0 if passed else 1, "detail": ""}],
            **extra,
        }
        self.sched.record_diagnostic_result(diag_id=diag_id, result=result)

    def events_of(self, event_type: str) -> list[dict]:
        rows = self.storage.query_all(
            "SELECT event_json FROM events WHERE event_type = ? ORDER BY seq", (event_type,),
        )
        return [json.loads(r["event_json"]) for r in rows]

    def test_pass_advances_integration_and_unlocks_dependents(self) -> None:
        self.submit("t1")
        self.submit("t2", depends_on=["t1"])
        before = self.integration_head()
        self.finish("t1", "a.txt")
        pending = self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        self.assertEqual(pending["status"], "MERGE_VERIFYING")
        self.assertFalse(pending["merged"])
        check = self.check("t1")
        self.assertEqual(check["status"], "RUNNING")
        self.assertEqual(check["base_commit"], before)
        diag = self.sched.get_diagnostic(check["diag_id"])
        self.assertEqual(diag["kind"], "verify_merge")
        self.assertEqual(diag["node_id"], "node-1")
        self.assertEqual(diag["payload"]["commands"][0]["name"], "suite")
        # Nothing moved yet: integration, the task and its dependent all wait for the verdict.
        self.assertEqual(self.integration_head(), before)
        self.assertEqual(self.task("t2")["status"], "BLOCKED_DEPS")
        self.assertTrue(self.branch_exists(check["stage_branch"]))
        # A replayed accept is idempotent (invariant 5).
        self.assertEqual(self.sched.accept_and_merge_task(project_id=PID, task_id="t1")["check_id"], check["check_id"])

        self.answer("t1")
        self.assertEqual(self.task("t1")["status"], "ACCEPTED")
        self.assertEqual(self.integration_head(), check["candidate_commit"])
        self.assertEqual(self.sched.get_project(PID)["integration_commit"], check["candidate_commit"])
        self.assertEqual(self.task("t2")["status"], "QUEUED")
        self.assertFalse(self.branch_exists(check["stage_branch"]))

    def test_prepare_commands_travel_with_the_check_and_extend_its_bound(self) -> None:
        """F59: the Worker prepares the merge result before verifying it; the deadline covers that time too."""
        self.register(worker_capabilities=["project.prepare_commands"])
        self.sched.set_prepare_commands(PID, [
            {"name": "sync", "cmd": "uv sync --locked", "timeout_sec": 900}, {"name": "npm", "cmd": "npm ci"},
        ])
        self.submit("t1")
        self.finish("t1", "a.txt")
        started = time.time()
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        finished = time.time()
        check = self.check("t1")
        payload = self.sched.get_diagnostic(check["diag_id"])["payload"]
        self.assertEqual([c["name"] for c in payload["project_prepare_commands"]], ["sync", "npm"])
        # Grace 300 + the suite's default 300 + the prepare commands' 900 and default 600. The deadline is set
        # somewhere during the merge, however long that takes on this machine.
        self.assertGreaterEqual(check["deadline_ts"], started + 2100 - 1)
        self.assertLessEqual(check["deadline_ts"], finished + 2100 + 1)

    def test_prepare_project_merges_are_verified_only_where_the_commands_can_run(self) -> None:
        """F59: a Worker without prepare support would verify in its own environment; pick another node or stop."""
        self.submit("t1")
        self.finish("t1", "a.txt")  # On node-1, which cannot run prepare commands.
        self.sched.set_prepare_commands(PID, [{"name": "sync", "cmd": "uv sync --locked"}])
        before = self.integration_head()
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        self.assertEqual(self.check("t1")["status"], "ERROR")
        self.assertIn("runs project prepare commands", self.events_of("task.needs_decision")[-1]["summary"])
        self.assertEqual(self.integration_head(), before)

        self.sched.register_worker({
            "schema_version": "1.0", "node_id": "node-2", "host_os": "linux", "reported_at": utc_now_iso(),
            "executors": [], "worker_capabilities": ["project.prepare_commands"],
        })
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        check = self.check("t1")
        self.assertEqual((check["status"], check["node_id"]), ("RUNNING", "node-2"))
        self.assertEqual(self.sched.get_diagnostic(check["diag_id"])["node_id"], "node-2")

    def test_failure_leaves_integration_and_dependents_untouched(self) -> None:
        self.submit("t1")
        self.submit("t2", depends_on=["t1"])
        before = self.integration_head()
        self.finish("t1", "a.txt")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        stage = self.check("t1")["stage_branch"]
        self.answer("t1", passed=False)
        self.assertEqual(self.task("t1")["status"], "MERGE_CONFLICT")
        self.assertEqual(self.integration_head(), before)
        self.assertEqual(self.task("t2")["status"], "BLOCKED_DEPS")
        self.assertFalse(self.branch_exists(stage))
        (event,) = self.events_of("task.merge_conflict")
        self.assertIn("task.merge_conflict", ACTIONABLE_EVENT_TYPES)
        self.assertEqual(event["payload"]["kind"], "post_merge_verification")
        self.assertEqual(event["payload"]["failed_checks"][0]["name"], "suite")
        # The conflict path can continue from the pushed attempt on the current integration head.
        limit = self.task("t1")["max_retries"]
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="breaks the suite")
        self.assertEqual(self.task("t1")["status"], "QUEUED")
        self.assertEqual(self.task("t1")["max_retries"], limit)
        self.assertEqual(self.task("t1")["conflict_retries"], 0)
        (retry,) = self.claim()
        self.assertIn("Post-merge verification failed: suite", retry["task_spec"]["context_pack"]["followup_prompt"])
        self.assertIn("merge_base_update", retry["task_context"])

    def test_accepts_queue_per_project_and_build_on_the_previous_result(self) -> None:
        self.submit("t1", "t2")
        self.finish("t1", "a.txt")
        self.finish("t2", "b.txt")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        queued = self.sched.accept_and_merge_task(project_id=PID, task_id="t2")
        self.assertEqual(queued["check_status"], "QUEUED")
        self.assertIsNone(self.check("t2")["diag_id"])
        self.answer("t1")
        second = self.check("t2")
        self.assertEqual(second["status"], "RUNNING")
        self.assertEqual(second["base_commit"], self.check("t1")["candidate_commit"])
        self.answer("t2")
        self.assertEqual(self.integration_head(), second["candidate_commit"])

    def test_an_undo_adds_a_verified_commit_and_rewrites_nothing(self) -> None:
        """F85, invariants 2, 3 and 7: a task is taken out by a new commit that a Worker verified, or not at all."""
        self.submit("t1", "t2")
        for task_id, name in (("t1", "a.txt"), ("t2", "b.txt")):
            self.finish(task_id, name)
            self.sched.accept_and_merge_task(project_id=PID, task_id=task_id)
            self.answer(task_id)
        both = self.integration_head()

        def undo_and_answer(passed: bool) -> None:
            self.assertEqual(self.sched.undo_task(PID, "t1")["status"], "VERIFYING")
            self.assertEqual((self.integration_head(), self.task("t1")["status"]), (both, "ACCEPTED"))
            row = self.storage.query_one("SELECT * FROM task_undos ORDER BY rowid DESC LIMIT 1")
            self.assertGreater(row["deadline_ts"], time.time())
            self.sched.record_diagnostic_result(diag_id=row["diag_id"], result={
                "status": "PASSED" if passed else "FAILED",
                "checks": [{"name": "suite", "passed": passed, "exit_code": 0 if passed else 1}],
            })

        undo_and_answer(False)
        self.assertEqual((self.integration_head(), self.task("t1")["status"]), (both, "ACCEPTED"))
        undo_and_answer(True)
        self.assertEqual(self.task("t1")["status"], "CANCELLED")
        listed = subprocess.run(
            ["git", "--git-dir", str(self.bare), "log", "--format=%H", "--first-parent", "-n", "2", "agent/integration"],
            capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertEqual(listed[1], both, "one commit on top of what was there")

    def test_integration_moved_meanwhile_rebuilds_instead_of_overwriting(self) -> None:
        self.submit("t1", "t2")
        self.finish("t1", "a.txt")
        self.finish("t2", "b.txt")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        first = self.check("t1")
        # Someone else moves integration (e.g. an operator sync): here, t2's branch head.
        t2_head = subprocess.run(
            ["git", "--git-dir", str(self.bare), "for-each-ref", "--format=%(objectname)", "refs/heads/agent/inv/t2/"],
            capture_output=True, text=True, check=True,
        ).stdout.split()[0]
        subprocess.run(["git", "--git-dir", str(self.bare), "update-ref", "refs/heads/agent/integration", t2_head], check=True)
        self.answer("t1")
        rebuilt = self.check("t1")
        self.assertEqual(rebuilt["status"], "RUNNING")
        self.assertEqual(rebuilt["rebuilds"], 1)
        self.assertEqual(rebuilt["base_commit"], t2_head)
        self.assertNotEqual(rebuilt["diag_id"], first["diag_id"])
        self.assertEqual(self.integration_head(), t2_head)  # not overwritten with the stale candidate
        self.answer("t1")
        self.assertEqual(self.task("t1")["status"], "ACCEPTED")
        self.assertEqual(self.integration_head(), rebuilt["candidate_commit"])

    def test_no_result_before_the_deadline_is_bounded_and_uses_no_retry(self) -> None:
        self.submit("t1")
        self.finish("t1", "a.txt")
        before = self.integration_head()
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        attempt_no = self.task("t1")["attempt_no"]
        self.sched.reap_merge_checks(now_ts=time.time() + 10 ** 6)
        self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")
        self.assertEqual(self.task("t1")["attempt_no"], attempt_no)
        self.assertEqual(self.check("t1")["status"], "ERROR")
        self.assertEqual(self.integration_head(), before)
        self.assertEqual(self.events_of("task.needs_decision")[-1]["payload"]["kind"], "merge_check_error")
        # A late answer to the expired check changes nothing; accepting again starts a fresh check.
        self.answer("t1")
        self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        self.assertEqual(self.check("t1")["status"], "RUNNING")
        self.answer("t1")
        self.assertEqual(self.task("t1")["status"], "ACCEPTED")

    def test_environment_error_is_not_a_verdict(self) -> None:
        self.submit("t1")
        self.finish("t1", "a.txt")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        self.answer("t1", passed=False, environment_error="Verification programs not found on this node: pytest")
        self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")
        self.assertEqual(self.events_of("task.merge_conflict"), [])

    def test_cancel_while_verifying_drops_the_check_and_starts_the_next(self) -> None:
        self.submit("t1", "t2")
        self.finish("t1", "a.txt")
        self.finish("t2", "b.txt")
        before = self.integration_head()
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t2")
        first = self.check("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1")
        self.assertEqual(self.check("t1")["status"], "CANCELLED")
        self.assertFalse(self.branch_exists(first["stage_branch"]))
        self.assertEqual(self.sched.get_diagnostic(first["diag_id"])["status"], "FAILED")
        second = self.check("t2")  # started right away, not on the next watchdog tick
        self.assertEqual(second["status"], "RUNNING")
        self.assertEqual(second["base_commit"], before)
        self.answer("t1")  # a late answer for the cancelled check is ignored
        self.assertEqual(self.task("t1")["status"], "CANCELLED")

    def test_late_pass_never_revives_a_closed_task(self) -> None:
        self.submit("t1")
        self.finish("t1", "a.txt")
        before = self.integration_head()
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        self.sched.cancel_run(project_id=PID, run_id=self.run_id, reason="stop")
        self.answer("t1")
        self.assertEqual(self.integration_head(), before)
        self.assertNotEqual(self.task("t1")["status"], "ACCEPTED")
        # Even a close that bypassed the merge-check hook cannot be undone by a late pass.
        self.sched.create_or_update_run(project_id=PID, goal="again", run_id="r2")
        self.submit("t3", run_id="r2")
        self.finish("t3", "c.txt")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t3")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'DROPPED' WHERE task_id = 't3'")
        self.answer("t3")
        self.assertEqual(self.task("t3")["status"], "DROPPED")
        self.assertEqual(self.check("t3")["status"], "CANCELLED")
        self.assertEqual(self.integration_head(), before)


class ExplorationNeverMergesTests(InvariantTestCase):
    """(3) F69: accepting an exploration writes neither the integration nor a protected branch, nor a staging one."""

    def test_accept_moves_no_ref_even_with_a_post_merge_check(self) -> None:
        cfg = sample_project_cfg(PID)
        cfg["post_merge_verification"] = {"commands": [{"name": "full", "cmd": "python -m pytest -q", "required": True}]}
        self.sched.register_project(cfg)
        bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        spec = {**sample_task(project_id=PID, run_id=self.run_id, task_id="e1", title="Try A"), "explore": True}
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[spec])
        (claim,) = self.claim()
        root = Path(self._tmp.name)
        manager = WorktreeManager(root / "repos", root / "worktrees")
        path, branch = manager.prepare_worktree(
            project_id=PID, remote_url=str(bare), task_id="e1", attempt_no=1, agent_id=WORKER,
            base_commit=claim["task_spec"]["base_commit"],
        )
        (path / "idea.txt").write_text("idea\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(wt_path=path, branch=branch, task_id="e1", agent_id=WORKER, title="Try A")
        report = make_report(claim, idempotency_key="e1-a1")
        report["git"].update(head_commit=head, pushed=pushed)
        self.sched.submit_report(report)

        def refs() -> str:
            return subprocess.check_output(["git", "--git-dir", str(bare), "show-ref"], text=True)

        before = refs()
        self.assertIn("refs/heads/agent/integration", before)
        result = self.sched.accept_and_merge_task(project_id=PID, task_id="e1")
        self.assertEqual((result["status"], result["merged"]), ("ACCEPTED", False))
        self.assertEqual(refs(), before)


class RunClosingCheckTests(InvariantTestCase):
    """B100 ②: a run that merged work completes only after its closing check (the full verification) passes."""

    LAND = [{"name": "full", "cmd": "python -m pytest -q", "required": True, "timeout_sec": 1500}]

    def setUp(self) -> None:
        super().setUp()
        cfg = sample_project_cfg(PID)
        cfg["land_verification_commands"] = self.LAND
        self.sched.register_project(cfg)
        self.register()
        self.bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        self._claims: dict[str, dict] = {}

    def integration_head(self) -> str:
        return subprocess.run(
            ["git", "--git-dir", str(self.bare), "rev-parse", "refs/heads/agent/integration"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    def merge(self, task_id: str) -> dict:
        """Submit, run and accept `task_id` with one committed file; the merge needs no post-merge check here."""
        self.submit(task_id)
        self._claims.update({c["task_spec"]["task_id"]: c for c in self.claim(5)})
        claim = self._claims.pop(task_id)
        root = Path(self._tmp.name)
        manager = WorktreeManager(root / "repos", root / "worktrees")
        spec = claim["task_spec"]
        path, branch = manager.prepare_worktree(
            project_id=PID, remote_url=str(self.bare), task_id=task_id, attempt_no=claim["attempt_no"],
            agent_id=WORKER, base_commit=spec["base_commit"],
        )
        (path / f"{task_id}.txt").write_text(f"{task_id}\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(wt_path=path, branch=branch, task_id=task_id, agent_id=WORKER, title=task_id)
        report = make_report(claim, idempotency_key=f"{task_id}-a{claim['attempt_no']}")
        report["git"].update(head_commit=head, pushed=pushed)
        self.sched.submit_report(report)
        return self.sched.accept_and_merge_task(project_id=PID, task_id=task_id)

    def run_status(self) -> str:
        return self.sched.get_run(self.run_id)["status"]

    def checks(self) -> list[dict]:
        return self.storage.query_all("SELECT * FROM run_checks WHERE run_id = ? ORDER BY rowid", (self.run_id,))

    def answer(self, *, passed: bool, **extra) -> None:
        result = {
            "status": "PASSED" if passed else "FAILED",
            "checks": [{"name": "full", "passed": passed, "exit_code": 0 if passed else 1, "detail": "1 failed"}],
            **extra,
        }
        self.sched.record_diagnostic_result(diag_id=self.checks()[-1]["diag_id"], result=result)

    def events_of(self, event_type: str) -> list[dict]:
        rows = self.storage.query_all(
            "SELECT event_json FROM events WHERE event_type = ? AND run_id = ? ORDER BY seq", (event_type, self.run_id),
        )
        return [json.loads(r["event_json"]) for r in rows]

    def test_pull_request_never_pushes_a_protected_head(self) -> None:
        cfg = sample_project_cfg(PID)
        cfg["git"]["protected_branches"].append(f"refs/heads/bswat/{self.run_id}")
        cfg["github_pr"] = {"enabled": True, "auto": True, "repository": "owner/repo", "token_ref": "env:PR_TEST"}
        self.sched.register_project(cfg)
        self.merge("t1")
        with patch("ma_broker.scheduling.pull_requests.publish_run_pull_request") as publish:
            asyncio.run(self.sched.reap_pull_requests())
            publish.assert_not_called()
        row = self.sched.get_pull_request(self.run_id)
        self.assertEqual((row["status"], row["outcome"]), ("FAILED", "push_rejected"))

    def test_merged_work_is_verified_on_the_integration_head_before_the_run_completes(self) -> None:
        self.assertTrue(self.merge("t1")["merged"])
        head = self.integration_head()
        self.assertEqual(self.task("t1")["status"], "ACCEPTED")
        self.assertEqual(self.run_status(), "VERIFYING")
        self.assertEqual(self.events_of("run.completed"), [])
        (check,) = self.checks()
        self.assertEqual((check["status"], check["commit_sha"], check["node_id"]), ("RUNNING", head, "node-1"))
        diag = self.sched.get_diagnostic(check["diag_id"])
        self.assertEqual(diag["kind"], "verify_merge")
        self.assertEqual(diag["payload"]["branch"], "agent/integration")
        self.assertEqual(diag["payload"]["commit"], head)
        self.assertEqual(diag["payload"]["commands"], self.LAND)
        self.assertEqual(diag["payload"]["task_id"], self.run_id)
        self.assertEqual(self.events_of("run.verifying")[0]["payload"]["commit"], head)
        self.assertEqual(self.sched.get_project_snapshot(PID)["active_run"]["closing_check"]["status"], "RUNNING")

        self.answer(passed=True)
        self.assertEqual(self.run_status(), "COMPLETED")
        (completed,) = self.events_of("run.completed")
        self.assertEqual(completed["severity"], "SUCCESS")
        self.assertEqual(completed["payload"]["closing_check"]["status"], "PASSED")
        # The check only reads: the integration branch stays where the merge left it (invariant 3).
        self.assertEqual(self.integration_head(), head)

    def test_a_failed_check_reopens_the_run_for_fixes_in_the_same_run(self) -> None:
        self.merge("t1")
        self.answer(passed=False)
        self.assertEqual(self.run_status(), "ACTIVE")
        (failed,) = self.events_of("run.verification_failed")
        self.assertIn("run.verification_failed", ACTIONABLE_EVENT_TYPES)
        self.assertEqual(failed["payload"]["failed_checks"], [{"name": "full", "exit_code": 1, "detail": "1 failed"}])
        self.assertEqual(self.events_of("run.completed"), [])

        self.merge("fix")
        first, second = self.checks()
        self.assertEqual((first["status"], second["status"]), ("FAILED", "RUNNING"))
        self.assertEqual(second["commit_sha"], self.integration_head())
        self.assertEqual(self.run_status(), "VERIFYING")
        self.answer(passed=True)
        self.assertEqual(self.run_status(), "COMPLETED")

    def test_new_tasks_supersede_a_running_check_and_its_late_result_is_ignored(self) -> None:
        self.merge("t1")
        stale = self.checks()[0]
        self.submit("t2")
        self.assertEqual(self.run_status(), "ACTIVE")
        self.assertEqual(self.checks()[0]["status"], "CANCELLED")
        self.assertEqual(self.sched.get_diagnostic(stale["diag_id"])["status"], "FAILED")
        self.assertEqual(len(self.events_of("run.reopened")), 1)
        with self.storage.transaction() as conn:  # The Worker had already started it before the cancel.
            conn.execute("UPDATE node_diagnostics SET status = 'RUNNING' WHERE diag_id = ?", (stale["diag_id"],))
        self.sched.complete_run_check(diag_id=stale["diag_id"], result={"status": "PASSED", "checks": []})
        self.assertEqual(self.run_status(), "ACTIVE")
        self.assertEqual(self.events_of("run.completed"), [])

    def test_every_closing_check_is_bounded_by_its_deadline(self) -> None:
        """(7) Without a result the run still ends; landing re-runs the full verification anyway."""
        started = time.time()
        self.merge("t1")
        merged = time.time()
        (check,) = self.checks()
        # Grace 300 + the landing command's 1500, counted from some moment of the merge, however long that took.
        self.assertGreaterEqual(check["deadline_ts"], started + 1800 - 1)
        self.assertLessEqual(check["deadline_ts"], merged + 1800 + 1)
        self.sched.reap_run_checks(now_ts=check["deadline_ts"] - 1)
        self.assertEqual(self.run_status(), "VERIFYING")
        self.sched.reap_run_checks(now_ts=check["deadline_ts"] + 1)
        self.assertEqual(self.checks()[0]["status"], "ERROR")
        self.assertEqual(self.sched.get_diagnostic(check["diag_id"])["status"], "FAILED")
        self.assertEqual(self.run_status(), "COMPLETED")
        (completed,) = self.events_of("run.completed")
        self.assertEqual(completed["severity"], "WARN")
        self.assertEqual(completed["payload"]["closing_check"]["status"], "ERROR")
        self.assertIn("could not run", completed["summary"])

    def test_repeated_failures_open_the_circuit_and_resume_resets_the_bound(self) -> None:
        """(7) The third failed closing check pauses the run; resuming it resets the count, and the next fix is checked."""
        self.merge("t1")
        self.answer(passed=False)
        for n in range(2):
            self.merge(f"fix{n}")
            self.answer(passed=False)
        self.assertEqual([c["status"] for c in self.checks()], ["FAILED", "FAILED", "FAILED"])
        self.assertEqual(self.run_status(), "PAUSED_CIRCUIT_OPEN")
        self.assertEqual(len(self.events_of("run.paused_circuit_open")), 1)
        self.assertEqual(self.events_of("run.verification_failed")[-1]["payload"]["failures"], 3)

        # Resuming does not re-check the commit that just failed: it waits for a fix or a finish.
        resumed = self.sched.resume_run(project_id=PID, run_id=self.run_id)
        self.assertEqual((resumed["run_status"], self.run_status()), ("ACTIVE", "ACTIVE"))
        self.assertEqual(len(self.checks()), 3)
        self.merge("fix2")
        self.assertEqual(self.run_status(), "VERIFYING")
        self.answer(passed=False)
        self.assertEqual(self.run_status(), "ACTIVE")  # one failure since the resume
        self.assertEqual(self.events_of("run.verification_failed")[-1]["payload"]["failures"], 1)
        self.assertEqual(self.sched.finish_run(project_id=PID, run_id=self.run_id, reason="flaky")["status"], "COMPLETED")
        self.assertEqual(self.run_status(), "COMPLETED")
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "CLOSED")

    def test_a_resume_without_reset_keeps_the_bound(self) -> None:
        self.merge("t1")
        self.answer(passed=False)
        for n in range(2):
            self.merge(f"fix{n}")
            self.answer(passed=False)
        self.sched.resume_run(project_id=PID, run_id=self.run_id, reset_counters=False)
        self.merge("fix2")
        self.answer(passed=False)
        self.assertEqual(self.run_status(), "PAUSED_CIRCUIT_OPEN")

    def test_a_failed_check_is_not_rerun_at_the_same_commit(self) -> None:
        """Turn boundaries and cancelled fix tasks settle the run again; it keeps waiting instead of re-checking."""
        self.sched.create_brain("brain-a", "brain-a", [PID])
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="brain run", brain_id="brain-a")["run_id"]
        self.merge("t1")
        self.answer(passed=False)
        self.sched.record_brain_await("brain-a")
        self.assertEqual(self.run_status(), "ACTIVE")
        self.submit("fix")
        self.sched.cancel_task(project_id=PID, task_id="fix")
        self.sched.record_brain_await("brain-a")
        self.assertEqual(self.run_status(), "ACTIVE")
        self.assertEqual([c["status"] for c in self.checks()], ["FAILED"])
        self.assertEqual(len(self.events_of("run.verification_failed")), 1)
        self.sched.finish_run(project_id=PID, run_id=self.run_id, reason="Unrelated", brain_id="brain-a")
        self.assertEqual(self.run_status(), "COMPLETED")

    def test_cancelling_the_run_ends_its_check(self) -> None:
        self.merge("t1")
        (check,) = self.checks()
        self.sched.cancel_run(project_id=PID, run_id=self.run_id, reason="stop")
        self.assertEqual(self.run_status(), "ABORTED")
        self.assertEqual(self.checks()[0]["status"], "CANCELLED")
        self.assertEqual(self.sched.get_diagnostic(check["diag_id"])["status"], "FAILED")
        self.sched.complete_run_check(diag_id=check["diag_id"], result={"status": "PASSED", "checks": []})
        self.sched.reap_run_checks(now_ts=check["deadline_ts"] + 1)
        self.assertEqual(self.run_status(), "ABORTED")
        self.assertEqual(self.events_of("run.completed"), [])

    def test_a_paused_run_checks_again_after_its_resume(self) -> None:
        self.merge("t1")
        (check,) = self.checks()
        self.sched.trip_circuit_breaker(project_id=PID, run_id=self.run_id, reason="hold on")
        self.assertEqual(self.run_status(), "PAUSED_CIRCUIT_OPEN")
        self.assertEqual(self.checks()[0]["status"], "CANCELLED")
        self.sched.reap_run_checks(now_ts=check["deadline_ts"] + 1)
        self.sched.complete_run_check(diag_id=check["diag_id"], result={"status": "PASSED", "checks": []})
        self.assertEqual(self.run_status(), "PAUSED_CIRCUIT_OPEN")
        self.assertEqual(self.events_of("run.completed"), [])

        resumed = self.sched.resume_run(project_id=PID, run_id=self.run_id)
        self.assertEqual(resumed["run_status"], "VERIFYING")
        self.assertEqual([c["status"] for c in self.checks()], ["CANCELLED", "RUNNING"])
        self.answer(passed=True)
        self.assertEqual(self.run_status(), "COMPLETED")

    def test_the_run_duration_watchdog_leaves_a_running_check_to_its_own_deadline(self) -> None:
        self.merge("t1")
        self.assertEqual(self.sched.reap_overdue_runs(now_ts=time.time() + 10 * 86400), [])
        self.assertEqual(self.run_status(), "VERIFYING")

    def test_retrying_a_task_reopens_the_run_and_ends_its_check(self) -> None:
        self.submit("t2")
        self.sched.cancel_task(project_id=PID, task_id="t2")
        self.merge("t1")
        self.assertEqual(self.run_status(), "VERIFYING")
        self.sched.retry_failed_task(project_id=PID, task_id="t2")
        self.assertEqual(self.run_status(), "ACTIVE")
        self.assertEqual(self.checks()[0]["status"], "CANCELLED")

    def test_a_worker_runs_the_check_on_the_integration_head(self) -> None:
        """The Worker's own verify_merge handler checks out the branch and commit the Broker names."""
        merged = {
            "name": "merged", "required": True, "timeout_sec": 60,
            "cmd": "python -c \"import pathlib, sys; sys.exit(0 if pathlib.Path('t1.txt').is_file() else 3)\"",
        }
        self.sched.set_land_verification_commands(PID, [merged])
        self.merge("t1")
        (check,) = self.checks()
        payload = self.sched.get_diagnostic(check["diag_id"])["payload"]
        daemon = WorkerDaemon(WorkerConfig(
            node_id="node-1", broker_url="http://127.0.0.1:9", local_root=Path(self._tmp.name) / "worker",
        ))

        async def checkout(project_id: str, p: dict) -> Path:  # the real checkout, from the test's bare repository
            return daemon.workspace.manager.prepare_detached_worktree(
                project_id=project_id, remote_url=str(self.bare), name=f"{project_id[:8]}-mc-{p['check_id'][-10:]}",
                branch=p["branch"], commit=p["commit"],
            )

        with patch.object(daemon.workspace, "prepare_merge_check", side_effect=checkout):
            passed, checks, extra = asyncio.run(daemon._verify_merge(payload))
        self.assertEqual((passed, extra, [c["exit_code"] for c in checks]), (True, {}, [0]))
        self.sched.record_diagnostic_result(
            diag_id=check["diag_id"], result={"status": "PASSED", "checks": checks, **extra},
        )
        self.assertEqual(self.run_status(), "COMPLETED")

    def test_a_check_overtaken_by_another_merge_verifies_the_new_head(self) -> None:
        self.merge("t1")
        (first,) = self.checks()
        mine, self.run_id = self.run_id, self.sched.create_or_update_run(project_id=PID, goal="other")["run_id"]
        self.merge("o1")  # another run moves the integration branch
        self.run_id = mine
        self.sched.record_diagnostic_result(diag_id=first["diag_id"], result={
            "status": "FAILED", "checks": [],
            "environment_error": "Could not check out the merge result: Branch 'agent/integration' is not at the "
            "expected commit",
        })
        self.assertEqual(self.run_status(), "VERIFYING")
        old, new = self.checks()
        self.assertEqual((old["status"], new["status"]), ("ERROR", "RUNNING"))
        self.assertEqual(new["commit_sha"], self.integration_head())
        self.assertNotEqual(new["commit_sha"], old["commit_sha"])
        self.answer(passed=True)
        self.assertEqual(self.run_status(), "COMPLETED")

    def test_the_brain_sees_what_failed(self) -> None:
        self.merge("t1")
        self.answer(passed=False)
        (event,) = [e for e in self.sched.list_events_since(project_id=PID) if e["event_type"] == "run.verification_failed"]
        compact = compact_event(event)
        self.assertEqual(compact["failed_checks"], [{"name": "full", "exit_code": 1, "detail": "1 failed"}])
        snapshot = build_compact_snapshot(self.sched.get_project_snapshot(PID))
        closing = snapshot["active_run"]["closing_check"]
        self.assertEqual((closing["status"], closing["commit"]), ("FAILED", self.integration_head()[:12]))
        self.assertEqual(closing["failed_checks"][0]["name"], "full")

    def test_finishing_a_run_needs_a_failed_check_and_a_reason(self) -> None:
        self.merge("t1")
        with self.assertRaises(StateConflictError):  # still checking
            self.sched.finish_run(project_id=PID, run_id=self.run_id, reason="unrelated")
        self.answer(passed=False)
        with self.assertRaises(ValueError):
            self.sched.finish_run(project_id=PID, run_id=self.run_id, reason="  ")
        self.sched.finish_run(project_id=PID, run_id=self.run_id, reason="Pre-existing failure in test_x")
        self.assertEqual(self.run_status(), "COMPLETED")
        (completed,) = self.events_of("run.completed")
        self.assertEqual(completed["severity"], "WARN")
        closing = completed["payload"]["closing_check"]
        self.assertEqual((closing["status"], closing["finished_by"]), ("FAILED", "operator"))
        self.assertEqual(closing["reason"], "Pre-existing failure in test_x")
        with self.assertRaises(StateConflictError):
            self.sched.finish_run(project_id=PID, run_id=self.run_id, reason="again")
        # Reopened without new merged work, the run keeps that verdict instead of waiting forever.
        self.submit("t2")
        self.sched.cancel_task(project_id=PID, task_id="t2")
        self.assertEqual(self.run_status(), "COMPLETED")
        self.assertEqual(len(self.checks()), 1)
        again = self.events_of("run.completed")[-1]["payload"]["closing_check"]
        self.assertEqual((again["finished_by"], again["reason"]), ("operator", "Pre-existing failure in test_x"))

    def test_no_check_without_merged_work_or_landing_commands(self) -> None:
        self.submit("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1")
        self.assertEqual(self.run_status(), "COMPLETED")
        self.assertEqual(self.checks(), [])
        self.sched.set_land_verification_commands(PID, [])
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="no landing commands")["run_id"]
        self.merge("t2")
        self.assertEqual(self.run_status(), "COMPLETED")
        self.assertEqual(self.checks(), [])
        self.assertNotIn("closing_check", self.events_of("run.completed")[0]["payload"])

    def test_a_run_that_merged_nothing_skips_the_check(self) -> None:
        """B127: accepted read-only work moves no branch, so there is nothing new to verify."""
        self.submit("look", sandbox_mode="read-only")
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="look-a1"))
        self.sched.accept_and_merge_task(project_id=PID, task_id="look")
        self.assertEqual(self.run_status(), "COMPLETED")
        self.assertEqual((self.checks(), self.events_of("run.verifying")), ([], []))
        (completed,) = self.events_of("run.completed")
        self.assertEqual(completed["severity"], "SUCCESS")
        self.assertIn("closing check skipped", completed["summary"])
        self.assertEqual(completed["payload"]["closing_check_skipped"], "no_merged_commits")
        # A merge elsewhere in the run keeps the check, whichever task settles the run.
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="mixed")["run_id"]
        self.submit("look2", sandbox_mode="read-only")
        (claim,) = self.claim()
        self.merge("t1")
        self.sched.submit_report(make_report(claim, idempotency_key="look2-a1"))
        self.sched.accept_and_merge_task(project_id=PID, task_id="look2")
        self.assertEqual(self.run_status(), "VERIFYING")
        self.assertEqual(self.checks()[0]["commit_sha"], self.integration_head())

    def test_without_an_online_worker_the_run_completes_with_a_warning(self) -> None:
        self.submit("t1")
        self._claims.update({c["task_spec"]["task_id"]: c for c in self.claim(5)})
        with self.storage.transaction() as conn:
            conn.execute("UPDATE worker_nodes SET status = 'OFFLINE'")
        self.submit_and_accept_claimed("t1")
        self.assertEqual(self.run_status(), "COMPLETED")
        (check,) = self.checks()
        self.assertEqual(check["status"], "ERROR")
        (completed,) = self.events_of("run.completed")
        self.assertEqual(completed["severity"], "WARN")
        self.assertIn("No online Worker", completed["payload"]["closing_check"]["summary"])

    def test_preferred_closing_check_node_wins_over_fresher_heartbeat(self) -> None:
        """B172: when the project pins a closing-check node and it is online, it gets the check even if another node is fresher."""
        self.register(node_id="node-fast")
        self.register(node_id="node-newer")
        now = time.time()
        with self.storage.transaction() as conn:
            conn.execute("UPDATE worker_nodes SET last_seen_at = ? WHERE node_id = 'node-fast'", (now - 30,))
            conn.execute("UPDATE worker_nodes SET last_seen_at = ? WHERE node_id = 'node-newer'", (now,))
        self.sched.set_closing_check_node(PID, "node-fast")

        self.merge("t1")
        (check,) = self.checks()
        self.assertEqual(check["node_id"], "node-fast")
        (ev,) = self.events_of("run.verifying")
        self.assertEqual(ev["payload"]["node_id"], "node-fast")
        self.assertNotIn("preferred_node_id", ev["payload"])
        self.assertNotIn("fallback_reason", ev["payload"])

    def test_unavailable_preferred_node_falls_back_with_reason_or_errors_when_none_left(self) -> None:
        """B172: offline, stale, retired or prepare-unsupported preferred nodes fall back with reason; no other online node errors."""
        from ma_broker.scheduling.dispatch import _WORKER_STALE_AFTER_SEC
        from ma_broker.scheduling.verification import PROJECT_PREPARE_CAPABILITY

        # 1. Stale heartbeat (still marked ONLINE) falls back to node-1 with reason 'offline'.
        self.register(node_id="node-pref")
        self.sched.set_closing_check_node(PID, "node-pref")
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE worker_nodes SET status = 'ONLINE', last_seen_at = ? WHERE node_id = 'node-pref'",
                (time.time() - _WORKER_STALE_AFTER_SEC - 30,),
            )
            conn.execute("UPDATE worker_nodes SET last_seen_at = ? WHERE node_id = 'node-1'", (time.time(),))
        self.merge("t-stale")
        self.assertEqual(self.checks()[-1]["node_id"], "node-1")
        ev = self.events_of("run.verifying")[-1]
        self.assertEqual(ev["payload"]["preferred_node_id"], "node-pref")
        self.assertEqual(ev["payload"]["fallback_reason"], "offline")
        self.assertIn("node-pref", ev["summary"])
        self.assertIn("node-1", ev["summary"])
        self.answer(passed=True)

        # 2. Retired node falls back with reason 'retired'.
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="retired")["run_id"]
        with self.storage.transaction() as conn:
            conn.execute("UPDATE worker_nodes SET status = 'ONLINE', last_seen_at = ? WHERE node_id = 'node-pref'", (time.time(),))
            conn.execute(
                "INSERT INTO node_admin (node_id, retired_at) VALUES ('node-pref', ?) "
                "ON CONFLICT(node_id) DO UPDATE SET retired_at = excluded.retired_at",
                (utc_now_iso(),),
            )
        self.merge("t-ret")
        self.assertEqual(self.checks()[-1]["node_id"], "node-1")
        ev = self.events_of("run.verifying")[-1]
        self.assertEqual((ev["payload"]["preferred_node_id"], ev["payload"]["fallback_reason"]), ("node-pref", "retired"))
        self.answer(passed=True)

        # 3. Project has prepare_commands and preferred node lacks capability -> falls back with 'prepare_unsupported'.
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="prep")["run_id"]
        self.register(node_id="node-1", worker_capabilities=[PROJECT_PREPARE_CAPABILITY])
        self.register(node_id="node-no-prep", worker_capabilities=[])
        self.sched.set_prepare_commands(PID, [{"name": "sync", "cmd": "python -c pass"}])
        self.sched.set_closing_check_node(PID, "node-no-prep")
        self.merge("t-prep")
        self.assertEqual(self.checks()[-1]["node_id"], "node-1")
        ev = self.events_of("run.verifying")[-1]
        self.assertEqual(
            (ev["payload"]["preferred_node_id"], ev["payload"]["fallback_reason"]),
            ("node-no-prep", "prepare_unsupported"),
        )
        self.answer(passed=True)

        # 4. No other online node left -> existing "No online Worker" error path.
        self.sched.set_prepare_commands(PID, [])
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="none-left")["run_id"]
        self.submit("t-none")
        self._claims.update({c["task_spec"]["task_id"]: c for c in self.claim(5)})
        with self.storage.transaction() as conn:
            conn.execute("UPDATE worker_nodes SET status = 'OFFLINE'")
            conn.execute(
                "UPDATE worker_nodes SET status = 'ONLINE', last_seen_at = ? WHERE node_id = 'node-no-prep'",
                (time.time() - _WORKER_STALE_AFTER_SEC - 30,),
            )
        self.submit_and_accept_claimed("t-none")
        self.assertEqual(self.run_status(), "COMPLETED")
        self.assertEqual(self.checks()[-1]["status"], "ERROR")
        self.assertIn("No online Worker", self.events_of("run.completed")[-1]["payload"]["closing_check"]["summary"])

    def submit_and_accept_claimed(self, task_id: str) -> None:
        claim = self._claims.pop(task_id)
        root = Path(self._tmp.name)
        manager = WorktreeManager(root / "repos", root / "worktrees")
        path, branch = manager.prepare_worktree(
            project_id=PID, remote_url=str(self.bare), task_id=task_id, attempt_no=claim["attempt_no"],
            agent_id=WORKER, base_commit=claim["task_spec"]["base_commit"],
        )
        (path / f"{task_id}.txt").write_text("x\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(wt_path=path, branch=branch, task_id=task_id, agent_id=WORKER, title=task_id)
        report = make_report(claim, idempotency_key=f"{task_id}-a{claim['attempt_no']}")
        report["git"].update(head_commit=head, pushed=pushed)
        self.sched.submit_report(report)
        self.sched.accept_and_merge_task(project_id=PID, task_id=task_id)


class BrainTurnTests(InvariantTestCase):
    """(6)(7) F35: a turn-driven Brain (Codex, AGY) is woken per actionable event under a bounded Brain lease."""

    BRAIN = "planner-t"

    def setUp(self) -> None:
        super().setUp()
        self.sched.create_brain(self.BRAIN, "Turn Brain", [PID])
        self.sched.create_brain("planner-other", "Other", [PID])
        self.register(executors=[{
            "agent_id": self.BRAIN, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }])
        result = self.sched.set_brain_managed(self.BRAIN, enabled=True, workdir="/brains/t")
        self.assertEqual((result["kind"], result["driver_state"]), ("brain_turns", "IDLE"))
        self.assertEqual(self.sched.schedule_brain_turns(), [], "only just made a planner: nobody asked it anything")
        # The first turn opens a new session.
        self.sched.post_operator_message(self.BRAIN, PID, "hello")
        (first,) = self.sched.schedule_brain_turns()
        self.assertIsNone(self.payload(first)["session_id"])
        self.finish(first, session_id="sess-1")

    def brain(self) -> dict:
        row = self.storage.query_one("SELECT * FROM brains WHERE brain_id = ?", (self.BRAIN,))
        assert row is not None
        return row

    def payload(self, diag: dict) -> dict:
        return self.sched.get_diagnostic(diag["diag_id"])["payload"]

    def finish(self, diag: dict, *, ok: bool = True, session_id: str | None = None, **extra) -> None:
        self.sched.record_diagnostic_result(diag_id=diag["diag_id"], reporting_node_id="node-1", result={
            "status": "PASSED" if ok else "FAILED", "turn_state": "IDLE" if ok else "FAILED",
            "turn_detail": "ok" if ok else "codex exited with code 1", "session_id": session_id, **extra,
        })

    def request_planning(self, brain_id: str | None = None) -> str:
        return self.sched.create_or_update_run(
            project_id=PID, goal="plan me", planning_brain_id=brain_id or self.BRAIN,
        )["run_id"]

    def test_actionable_event_starts_one_resumed_turn(self) -> None:
        self.assertEqual(self.sched.schedule_brain_turns(), [], "nothing pending, no turn")
        self.request_planning("planner-other")
        self.assertEqual(self.sched.schedule_brain_turns(), [], "another Brain's event does not wake this one")

        run_id = self.request_planning()
        (turn,) = self.sched.schedule_brain_turns()
        payload = self.payload(turn)
        self.assertEqual((turn["kind"], turn["node_id"]), ("brain_turn", "node-1"))
        # B92: a new batch's planning request opens a new session for Codex and AGY too.
        self.assertEqual((payload["cli"], payload["workdir"], payload["session_id"]), ("codex", "/brains/t", None))
        self.assertIn(f"run.planning_requested {run_id}", payload["prompt"])
        self.assertIn(f"after_event_seq={payload['last_event_seq']}", payload["prompt"])
        self.assertEqual(self.brain()["driver_state"], "TURN_RUNNING")
        # The Worker poll hands the turn out with the other diagnostics.
        handed = self.sched.get_worker_runtime_config("node-1")["pending_diagnostics"]
        self.assertEqual([d["diag_id"] for d in handed if d["kind"] == "brain_turn"], [turn["diag_id"]])

        self.finish(turn, session_id="sess-2")
        brain = self.brain()
        self.assertEqual((brain["driver_state"], brain["lease_holder"], brain["session_id"]), ("IDLE", None, "sess-2"))
        self.assertEqual(brain["turn_seq"], payload["last_event_seq"])
        self.assertEqual(self.sched.schedule_brain_turns(), [], "handled events do not wake it again")
        listed = next(b for b in self.sched.list_brains() if b["brain_id"] == self.BRAIN)
        self.assertEqual((listed["driver_mode"], listed["driver_state"]), ("turns", "IDLE"))

    def test_lease_is_exclusive_and_a_late_result_is_ignored(self) -> None:
        self.request_planning()
        (turn,) = self.sched.schedule_brain_turns()
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        self.assertEqual(self.sched.schedule_brain_turns(), [], "one driver at a time: no turn while the lease is held")
        self.assertEqual(self.brain()["lease_holder"], turn["diag_id"])
        self.finish(turn)
        (next_turn,) = self.sched.schedule_brain_turns()
        self.assertIn("brain.message", self.payload(next_turn)["prompt"], "handover happens between turns")
        self.finish(turn, ok=False)  # a duplicate result for a finished turn changes nothing
        self.assertEqual((self.brain()["lease_holder"], self.brain()["turn_failures"]), (next_turn["diag_id"], 0))

    def test_a_stopped_turn_keeps_its_lease_until_its_worker_ends_it_and_is_not_tried_again(self) -> None:
        self.register(worker_capabilities=["brain.turn_stop"], executors=[{
            "agent_id": self.BRAIN, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }])
        talk = self.sched.create_conversation(project_id=PID, brain_id=self.BRAIN)["conversation_id"]
        self.sched.post_conversation_message(talk, "one")
        (turn,) = self.sched.schedule_brain_turns()
        self.sched.get_worker_runtime_config("node-1")
        self.sched.post_conversation_message(talk, "two")
        self.assertEqual(self.sched.stop_conversation_turn(talk)["state"], "stopping")
        self.assertEqual(self.sched.schedule_brain_turns(), [], "its CLI may still run: no second one beside it")
        self.finish(turn, ok=False)
        self.assertEqual((self.brain()["driver_state"], self.brain()["turn_failures"]), ("IDLE", 0))
        (following,) = self.sched.schedule_brain_turns()
        self.assertEqual(len(self.payload(following)["event_seqs"]), 1, "only what the stopped turn was not about")

    def test_valid_interactive_heartbeat_suppresses_turns(self) -> None:
        brain = self.brain()
        with self.storage.transaction() as conn:
            conn.execute("UPDATE brains SET last_seen_at = ?, last_await_at = ? WHERE brain_id = ?",
                         (brain["turn_finished_at"] + 1, brain["turn_finished_at"] + 1, self.BRAIN))
        self.request_planning()
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=brain["turn_finished_at"] + 2), [])
        self.assertEqual(self.brain()["driver_state"], "INTERACTIVE")
        later = brain["turn_finished_at"] + 1000
        self.sched.brain_awaiting[self.BRAIN] += 1
        self.request_planning()
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=later), [])
        self.assertEqual(self.brain()["driver_state"], "INTERACTIVE", "a long wait holds interactive ownership")
        self.sched.brain_awaiting.clear()
        # Once the heartbeat lapses, the Broker drives again; what the interactive session saw stays with it.
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=later), [])
        self.assertEqual(self.brain()["driver_state"], "IDLE")
        self.request_planning()
        self.assertEqual(len(self.sched.schedule_brain_turns(now_ts=later)), 1)

    def test_a_session_that_only_looks_something_up_does_not_take_over(self) -> None:
        self.sched.touch_brain(self.BRAIN)  # say a snapshot call from a terminal
        self.request_planning()
        (turn,) = self.sched.schedule_brain_turns()
        self.finish(turn)

    def test_managed_turns_own_calls_are_not_an_interactive_heartbeat(self) -> None:
        self.request_planning()
        (turn,) = self.sched.schedule_brain_turns()
        self.sched.touch_brain(self.BRAIN)  # the turn's MCP calls
        self.finish(turn)
        self.request_planning()
        self.assertEqual(len(self.sched.schedule_brain_turns()), 1)

    def test_expired_lease_is_reclaimed_as_a_failed_turn(self) -> None:
        from ma_broker.scheduling.brain_turns import BRAIN_TURN_LEASE_GRACE_SEC, BRAIN_TURN_TIMEOUT_SEC

        self.request_planning()
        (turn,) = self.sched.schedule_brain_turns()
        start = time.time()
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=start + BRAIN_TURN_TIMEOUT_SEC), [], "within TTL")
        expired = start + BRAIN_TURN_TIMEOUT_SEC + BRAIN_TURN_LEASE_GRACE_SEC + 5
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=expired), [], "reclaimed, then backs off")
        brain = self.brain()
        self.assertEqual((brain["lease_holder"], brain["driver_state"], brain["turn_failures"]), (None, "FAILED", 1))
        self.assertEqual(self.sched.get_diagnostic(turn["diag_id"])["status"], "FAILED")
        self.finish(turn)  # the reclaimed turn's late result changes nothing
        self.assertEqual(self.brain()["turn_failures"], 1)
        (retry,) = self.sched.schedule_brain_turns(now_ts=expired + 120)
        self.assertIn("run.planning_requested", self.payload(retry)["prompt"], "unhandled events are retried")

    def test_reclaimed_conversation_turn_fails_and_keeps_its_events(self) -> None:
        """F54: a conversation's turn is leased like any other; reclaiming it fails it and keeps its events queued."""
        from ma_broker.scheduling.brain_turns import BRAIN_TURN_LEASE_GRACE_SEC, BRAIN_TURN_TIMEOUT_SEC

        conversation = self.sched.create_conversation(project_id=PID, brain_id=self.BRAIN)["conversation_id"]
        self.sched.post_conversation_message(conversation, "status?")
        (turn,) = self.sched.schedule_brain_turns()
        self.assertEqual(self.brain()["turn_conversation_id"], conversation)
        expired = time.time() + BRAIN_TURN_TIMEOUT_SEC + BRAIN_TURN_LEASE_GRACE_SEC + 5
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=expired), [], "reclaimed, then backs off")
        brain = self.brain()
        self.assertEqual(
            (brain["lease_holder"], brain["driver_state"], brain["turn_failures"], brain["turn_conversation_id"]),
            (None, "FAILED", 1, None),
        )
        self.assertEqual(brain["session_id"], "sess-1", "the Brain's own session is not the conversation's")
        (retry,) = self.sched.schedule_brain_turns(now_ts=expired + 120)
        self.assertEqual(self.payload(retry)["event_seqs"], self.payload(turn)["event_seqs"], "its events are retried")
        self.assertIn(f"operator conversation {conversation}", self.payload(retry)["prompt"])

    def test_a_brain_starts_at_most_one_run_per_operator_message(self) -> None:
        """Invariant 7 (F54): at every autonomy level a Brain starts a run only while answering an operator message,
        once per message: neither the retry of a failed turn nor a turn woken by run events starts another."""
        for autonomy in ("suggest", "semi", "full"):
            with self.subTest(autonomy=autonomy):
                self.check_one_run_per_operator_message(autonomy)

    def check_one_run_per_operator_message(self, autonomy: str) -> None:
        conversation = self.sched.create_conversation(
            project_id=PID, brain_id=self.BRAIN, autonomy=autonomy,
        )["conversation_id"]
        asked = self.sched.post_conversation_message(conversation, "go")
        outside = self.sched.reply_from_brain(
            self.BRAIN, PID, "on it", in_reply_to=asked["message_id"], propose_run={"goal": "do it"},
        )["proposal"]
        self.assertIsNone(outside["run_id"], "an interactive Brain holds no turn")
        self.assertIn("managed turn", outside["note"])
        (turn,) = self.sched.schedule_brain_turns()
        first = self.sched.reply_from_brain(self.BRAIN, PID, "starting", propose_run={"goal": "do it"})["proposal"]
        self.assertEqual(self.sched.get_run(first["run_id"])["autonomy"], autonomy)
        self.finish(turn, ok=False)
        self.sched.cancel_run(project_id=PID, run_id=first["run_id"])
        (retry,) = self.sched.schedule_brain_turns(now_ts=time.time() + 120)
        again = self.sched.reply_from_brain(self.BRAIN, PID, "again", propose_run={"goal": "do it"})["proposal"]
        self.assertIsNone(again["run_id"], "the retried turn answers the same message")
        self.assertIn("already started", again["note"])
        self.finish(retry)

        planned = self.sched.start_conversation_run(conversation, goal="by the operator")["run"]["run_id"]
        (woken,) = self.sched.schedule_brain_turns()
        self.sched.cancel_run(project_id=PID, run_id=planned)
        late = self.sched.reply_from_brain(self.BRAIN, PID, "more", propose_run={"goal": "more"})["proposal"]
        self.assertIsNone(late["run_id"])
        self.assertIn("no operator message", late["note"])
        self.finish(woken)

    def test_a_message_given_to_another_planner_does_not_start_a_second_run(self) -> None:
        """Invariant 7: the turn that began the run failed, so its message is still unread and goes along to the planner
        the operator picks next. It is the same message all the same."""
        other = "planner-other"
        self.register(executors=[{
            "agent_id": name, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        } for name in (self.BRAIN, other)])
        self.sched.set_brain_managed(other, enabled=True, workdir="/brains/o")
        conversation = self.sched.create_conversation(project_id=PID, brain_id=self.BRAIN)["conversation_id"]
        self.sched.post_conversation_message(conversation, "go")
        (turn,) = self.sched.schedule_brain_turns()
        run_id = self.sched.reply_from_brain(self.BRAIN, PID, "on it", propose_run={"goal": "do it"})["proposal"]["run_id"]
        self.assertIsNotNone(run_id)
        self.finish(turn, ok=False)
        self.sched.cancel_run(project_id=PID, run_id=run_id)
        self.sched.update_conversation(conversation, brain_id=other)
        (turn,) = self.sched.schedule_brain_turns()
        self.assertIn('"text": "go"', self.payload(turn)["prompt"])
        again = self.sched.reply_from_brain(other, PID, "me too", propose_run={"goal": "do it"})["proposal"]
        self.assertIsNone(again["run_id"])
        self.assertIn("already started", again["note"])
        self.finish(turn)
        self.sched.post_conversation_message(conversation, "go on then")
        (turn,) = self.sched.schedule_brain_turns()
        self.assertIsNotNone(
            self.sched.reply_from_brain(other, PID, "yes", propose_run={"goal": "do it"})["proposal"]["run_id"],
            "a new message is a new request",
        )

    def test_consecutive_failed_turns_open_the_brain_circuit(self) -> None:
        from ma_broker.scheduling.brain_turns import BRAIN_TURN_MAX_FAILURES

        self.sched.post_operator_message(self.BRAIN, PID, "status?")  # not a new batch, so the session is resumed
        now = time.time()
        for i in range(BRAIN_TURN_MAX_FAILURES):
            (turn,) = self.sched.schedule_brain_turns(now_ts=now + 1000 * (i + 1))
            self.finish(turn, ok=False)
        brain = self.brain()
        self.assertEqual((brain["driver_state"], brain["turn_failures"]), ("CIRCUIT_OPEN", BRAIN_TURN_MAX_FAILURES))
        self.assertIn("circuit breaker is open", brain["driver_detail"])
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=now + 10**6), [], "an open circuit starts no turn")
        events, _ = self.sched.scan_events(project_id="_global", after_seq=0, event_types=["brain.turns_circuit_open"])
        self.assertEqual(len(events), 1)
        # The operator re-enabling the Brain closes the circuit; the session is kept.
        self.assertEqual(self.sched.set_brain_managed(self.BRAIN, enabled=True, workdir=None)["driver_state"], "IDLE")
        (turn,) = self.sched.schedule_brain_turns()
        self.assertEqual((self.payload(turn)["session_id"], self.brain()["turn_failures"]), ("sess-1", 0))

    def stalled(self) -> list[dict]:
        return [i for i in self.sched.get_operator_inbox(PID)["items"] if i["kind"] == "brain_stalled"]

    def test_waking_a_stopped_brain_gives_it_exactly_one_more_turn(self) -> None:
        from ma_broker.scheduling.brain_turns import BRAIN_TURN_MAX_FAILURES
        from ma_broker.scheduling.common import StateConflictError

        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        with self.assertRaisesRegex(StateConflictError, "has not stopped"):
            self.sched.wake_brain(self.BRAIN)
        now = time.time()
        for i in range(BRAIN_TURN_MAX_FAILURES):
            self.assertEqual(self.stalled(), [], "it still tries by itself")
            (turn,) = self.sched.schedule_brain_turns(now_ts=now + 1000 * (i + 1))
            self.finish(turn, ok=False)
        (item,) = self.stalled()
        self.assertEqual((item["reason"], item["paused_reason"]), ("stopped", "codex exited with code 1"))
        self.assertEqual([a["path"] for a in item["actions"]], [f"/api/live/brains/{self.BRAIN}/wake"])
        events = self.payload(turn)["event_seqs"]
        for _ in range(2):  # each time the operator asks, and only then
            self.assertEqual(self.sched.wake_brain(self.BRAIN)["driver_state"], "IDLE")
            self.assertEqual(self.stalled(), [])
            (turn,) = self.sched.schedule_brain_turns(now_ts=now + 10**6)
            self.assertEqual(self.payload(turn)["event_seqs"], events, "what it left undone")
            self.finish(turn, ok=False)
            self.assertEqual(self.brain()["driver_state"], "CIRCUIT_OPEN")
            self.assertEqual(self.sched.schedule_brain_turns(now_ts=now + 10**7), [])
        self.sched.wake_brain(self.BRAIN)
        (turn,) = self.sched.schedule_brain_turns(now_ts=now + 10**6)
        self.finish(turn)
        self.assertEqual((self.brain()["driver_state"], self.brain()["turn_failures"], self.stalled()), ("IDLE", 0, []))

    def test_a_refused_sign_in_stops_the_brain_at_its_first_failure(self) -> None:
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        (turn,) = self.sched.schedule_brain_turns()
        self.finish(turn, ok=False, sign_in=True)
        self.assertEqual(self.brain()["driver_state"], "CIRCUIT_OPEN")
        self.assertEqual(self.stalled()[0]["reason"], "sign_in")
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=time.time() + 10**6), [])

    def test_a_used_up_limit_waits_for_its_reset_and_is_bounded(self) -> None:
        from ma_broker.scheduling.brain_turns import QUOTA_MAX_WAITS, QUOTA_RETRY_SEC

        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        now = time.time()
        reset = datetime.fromtimestamp(now + 5 * 3600, timezone.utc).isoformat()
        (turn,) = self.sched.schedule_brain_turns(now_ts=now)
        self.finish(turn, ok=False, quota={"detail": "You've hit your limit", "resets_at": reset})
        brain = self.brain()
        self.assertEqual((brain["driver_state"], brain["turn_failures"], brain["turn_quota_waits"]), ("FAILED", 0, 1))
        (shown,) = [b for b in self.sched.list_brains() if b["brain_id"] == self.BRAIN]
        self.assertTrue(shown["quota_resume_at"])
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=now + 4 * 3600), [], "not before the named reset")
        # After it, the same work continues by itself; a provider that names no time is asked again later, and later.
        later = now + 5 * 3600 + 120
        for _ in range(QUOTA_MAX_WAITS - 1):
            (turn,) = self.sched.schedule_brain_turns(now_ts=later)
            self.finish(turn, ok=False, quota={"detail": "You've hit your limit", "resets_at": None})
            self.assertEqual(self.sched.schedule_brain_turns(now_ts=time.time() + QUOTA_RETRY_SEC[0] - 60), [])
        (turn,) = self.sched.schedule_brain_turns(now_ts=later)
        self.finish(turn, ok=False, quota={"detail": "You've hit your limit", "resets_at": None})
        self.assertEqual(self.brain()["driver_state"], "CIRCUIT_OPEN", "the waits are bounded too")
        # Another model of the waiting Brain is tried at once, and success forgets the waits.
        agent = {"agent_id": self.sched._brain_agent_id(self.BRAIN), "executor_type": "codex", "model_hint": "old"}
        self.sched.upsert_node_executor("node-1", agent)
        self.sched.set_brain_managed(self.BRAIN, enabled=True, workdir=None)
        (turn,) = self.sched.schedule_brain_turns()
        self.finish(turn, ok=False, quota={"detail": "You've hit your limit", "resets_at": None})
        self.sched.upsert_node_executor("node-1", {**agent, "model_hint": "new"})
        (turn,) = self.sched.schedule_brain_turns()
        self.finish(turn)
        self.assertEqual((self.brain()["driver_state"], self.brain()["turn_quota_waits"]), ("IDLE", 0))

    def read_quota(self, remaining: float, *, age_sec: int = -60, weekly: float = 90) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        resets_at = (now + timedelta(hours=5)).isoformat()
        self.register(executors=[{
            "agent_id": self.BRAIN, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
            "account": {
                "auth_mode": "subscription", "source": "test", "checked_at": utc_now_iso(),
                "observed_at": (now - timedelta(seconds=age_sec)).isoformat().replace("+00:00", "Z"),
                "windows": [{"name": "5h", "remaining_percent": remaining, "resets_at": resets_at},
                            {"name": "weekly", "remaining_percent": weekly, "resets_at": resets_at}],
            },
        }])

    def test_a_brain_goes_on_as_soon_as_a_newer_reading_shows_quota_but_only_once_in_a_row(self) -> None:
        """B207: more quota was bought, and the Brain still waited for the reset its CLI had named."""
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        spent = {"detail": "You've hit your usage limit", "resets_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()}
        (turn,) = self.sched.schedule_brain_turns()
        self.finish(turn, ok=False, quota=spent)
        self.assertEqual(self.sched.release_brain_quota_waits(), [], "no reading")
        for label, reading in {
            "still used up": {"remaining": 0}, "one window is used up": {"remaining": 100, "weekly": 0},
            "read before the failure": {"remaining": 100, "age_sec": 60},
        }.items():
            self.read_quota(**reading)
            self.assertEqual(self.sched.release_brain_quota_waits(), [], label)
            self.assertEqual(self.sched.schedule_brain_turns(), [], label)
        self.read_quota(100)
        self.assertEqual(self.sched.release_brain_quota_waits(), [self.BRAIN])
        (shown,) = [b for b in self.sched.list_brains() if b["brain_id"] == self.BRAIN]
        self.assertEqual((shown["driver_state"], shown["quota_resume_at"]), ("IDLE", None), "the page says so at once")
        (turn,) = self.sched.schedule_brain_turns()
        self.assertIn("status?", self.payload(turn)["prompt"])
        # The provider refuses again: that reading was wrong, so this wait is served in full.
        self.finish(turn, ok=False, quota=spent)
        self.read_quota(100, age_sec=-120)
        self.assertEqual(self.sched.release_brain_quota_waits(), [])
        self.assertEqual(self.sched.schedule_brain_turns(), [])
        # The operator can still have it try at once, and a turn that succeeds makes the next wait a first one again.
        self.sched.wake_brain(self.BRAIN)
        (turn,) = self.sched.schedule_brain_turns()
        self.finish(turn)
        self.sched.post_operator_message(self.BRAIN, PID, "and now?")
        (turn,) = self.sched.schedule_brain_turns()
        self.finish(turn, ok=False, quota=spent)
        self.read_quota(100, age_sec=-180)
        self.assertEqual(self.sched.release_brain_quota_waits(), [self.BRAIN])

    def test_another_model_gives_a_stopped_brain_exactly_one_more_turn(self) -> None:
        from ma_broker.scheduling.brain_turns import BRAIN_TURN_MAX_FAILURES

        agent = {"agent_id": self.sched._brain_agent_id(self.BRAIN), "executor_type": "codex", "model_hint": "old"}
        self.sched.upsert_node_executor("node-1", agent)
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        now = time.time()
        for i in range(BRAIN_TURN_MAX_FAILURES):
            (turn,) = self.sched.schedule_brain_turns(now_ts=now + 1000 * (i + 1))
            self.finish(turn, ok=False)
        self.sched.upsert_node_executor("node-1", {**agent, "max_concurrency": 2})
        self.assertEqual(self.brain()["driver_state"], "CIRCUIT_OPEN", "the model is the same")
        self.sched.upsert_node_executor("node-1", {**agent, "model_hint": "new"})
        (turn,) = self.sched.schedule_brain_turns(now_ts=now + 10**6)
        self.finish(turn, ok=False)
        self.assertEqual(self.brain()["driver_state"], "CIRCUIT_OPEN")

    def test_stopping_ends_scheduling_and_the_running_turn_finishes(self) -> None:
        self.request_planning()
        (turn,) = self.sched.schedule_brain_turns()
        self.assertEqual(self.sched.set_brain_managed(self.BRAIN, enabled=False, workdir=None)["driver_state"], "STOPPING")
        self.finish(turn)
        self.assertEqual(self.brain()["driver_state"], "STOPPED")
        self.request_planning()
        self.assertEqual(self.sched.schedule_brain_turns(), [])

    def test_claude_stays_idle_then_resumes_work_and_starts_fresh_for_the_next_batch(self) -> None:
        claude = "planner-c"
        self.sched.create_brain(claude, "Claude Brain", [PID])
        self.register(executors=[{
            "agent_id": claude, "executor_type": "claude_code", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }])
        enabled = self.sched.set_brain_managed(claude, enabled=True, workdir="/brains/c")
        self.assertEqual((enabled["kind"], enabled["driver_state"]), ("brain_turns", "IDLE"))
        self.request_planning("planner-other")
        now = time.time()
        for offset in (0, 60, 600, 3600):
            self.assertEqual(self.sched.schedule_brain_turns(now_ts=now + offset), [])

        run = self.request_planning(claude)
        (first,) = self.sched.schedule_brain_turns()
        initial = self.payload(first)
        self.assertEqual((initial["cli"], initial["session_id"]), ("claude_code", None))
        self.assertIn(f"run.planning_requested {run}", initial["prompt"])
        self.assertIn("get_project_snapshot", initial["prompt"])
        self.assertIn("timeout_sec=0", initial["prompt"])
        self.finish(first, session_id="sess-c")

        self.sched.post_operator_message(claude, PID, "review this batch", run_id=run)
        next_run = self.request_planning(claude)
        (followup,) = self.sched.schedule_brain_turns()
        followup_payload = self.payload(followup)
        self.assertEqual(followup_payload["session_id"], "sess-c")
        self.assertIn("brain.message", followup_payload["prompt"])
        self.assertNotIn(next_run, followup_payload["prompt"])
        self.finish(followup)

        (next_batch,) = self.sched.schedule_brain_turns()
        self.assertIsNone(self.payload(next_batch)["session_id"])
        self.assertIn(f"run.planning_requested {next_run}", self.payload(next_batch)["prompt"])
        self.finish(next_batch, ok=False, session_id="sess-new")
        self.assertEqual(self.sched.schedule_brain_turns(), [])
        (retry,) = self.sched.schedule_brain_turns(now_ts=time.time() + 120)
        self.assertEqual(self.payload(retry)["session_id"], "sess-new")
        self.finish(retry)
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=time.time() + 3600), [])


class BrainStallTests(InvariantTestCase):
    """(7) B65: a managed Claude background Brain that stops calling await_events is noticed and can be woken."""

    BRAIN = "planner-c"
    WORKDIR = "/brains/c"

    def setUp(self) -> None:
        super().setUp()
        self.sched.create_brain(self.BRAIN, "Claude Brain", [PID])
        self.register(executors=[{
            "agent_id": self.BRAIN, "executor_type": "claude_code", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }])
        start = self.legacy_session_diag("start")
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE brains SET managed = 1, managed_node_id = 'node-1', managed_workdir = ?, last_wake_at = ?"
                " WHERE brain_id = ?", (self.WORKDIR, time.time(), self.BRAIN),
            )
        self.report_session(start, "RUNNING", session_id="sess-c", short_id="sc")
        self.awaited()

    def legacy_session_diag(self, action: str) -> dict:
        with self.storage.transaction() as conn:
            diag = self.sched._insert_node_diagnostic(
                conn, "node-1", "brain_session", self.BRAIN,
                {"action": action, "brain_id": self.BRAIN, "workdir": self.WORKDIR}, utc_now_iso(),
            )
            conn.execute("UPDATE brains SET driver_diag_id = ? WHERE brain_id = ?", (diag["diag_id"], self.BRAIN))
        return diag

    def brain(self) -> dict:
        row = self.storage.query_one("SELECT * FROM brains WHERE brain_id = ?", (self.BRAIN,))
        assert row is not None
        return row

    def listed(self) -> dict:
        return next(b for b in self.sched.list_brains() if b["brain_id"] == self.BRAIN)

    def report_session(self, diag: dict, state: str, **result) -> None:
        self.sched.record_diagnostic_result(diag_id=diag["diag_id"], reporting_node_id="node-1", result={
            "status": "PASSED" if state in ("RUNNING", "STOPPED") else "FAILED", "driver_state": state,
            "driver_detail": state, **result,
        })

    def awaited(self) -> None:
        """An await_events call that returned having scanned every event so far."""
        seq = self.storage.query_one("SELECT COALESCE(MAX(seq), 0) AS seq FROM events")["seq"]
        self.sched.record_brain_await(self.BRAIN, last_event_seq=seq)
        self.now = time.time()

    def stalled_at(self, offset: float) -> bool:
        return self.BRAIN in self.sched.detect_stalled_brains(now_ts=self.now + offset)

    def stalled_items(self, offset: float = 700) -> list[dict]:
        items = self.sched.get_operator_inbox(PID, now_ts=self.now + offset)["items"]
        return [item for item in items if item["kind"] == "brain_stalled"]

    def test_stall_needs_pending_work_and_the_threshold(self) -> None:
        self.assertEqual(self.sched.brain_stall_sec, 600)
        self.assertFalse(self.stalled_at(10_000), "idle without pending work is not a stall")
        self.assertEqual((self.listed()["stalled"], self.listed()["stalled_since"]), (False, None))

        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        self.assertFalse(self.stalled_at(500), "below the threshold")
        self.assertTrue(self.stalled_at(700))
        listed = self.listed()
        self.assertTrue(listed["stalled"])
        self.assertIsNotNone(listed["stalled_since"])
        awaited_at = datetime.fromtimestamp(int(self.brain()["last_await_at"]), timezone.utc)
        self.assertEqual(listed["last_await_at"], awaited_at.isoformat().replace("+00:00", "Z"))
        self.assertTrue(self.stalled_at(800), "stays stalled")
        self.assertEqual(self.listed()["stalled_since"], listed["stalled_since"], "stalled_since keeps the first sweep")

        # The Brain answered but never awaited again: the brain.message event came after its last await.
        self.sched.reply_from_brain(self.BRAIN, PID, "working on it")
        self.assertTrue(self.stalled_at(700))
        self.awaited()  # back in its loop
        self.assertFalse(self.listed()["stalled"], "an await clears the flag at once")
        self.assertFalse(self.stalled_at(10_000), "answered and awaited: nothing pending")

    def test_unanswered_operator_message_seen_by_the_last_await_still_counts(self) -> None:
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        self.awaited()  # the await returned the message; the turn then ended without a reply
        self.assertTrue(self.stalled_at(700))
        self.sched.reply_from_brain(self.BRAIN, PID, "done")
        # The first detection woke it (step 2); that episode stays open until it awaits again.
        self.assertTrue(self.stalled_at(700), "woken in this episode")
        self.awaited()
        self.assertFalse(self.stalled_at(700), "answered, and the reply is not an actionable event")

    def test_not_stalled_while_awaiting(self) -> None:
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        # An await that started (no cursor yet) keeps the Brain fresh; it waits at most 300 s.
        self.sched.record_brain_await(self.BRAIN)
        self.assertEqual(self.sched.detect_stalled_brains(now_ts=time.time() + 300), [])
        self.assertFalse(self.listed()["stalled"])

    def test_owned_active_run_with_zero_tasks_past_the_threshold(self) -> None:
        run_id = self.sched.create_or_update_run(project_id=PID, goal="plan", planning_brain_id=self.BRAIN)["run_id"]
        self.awaited()  # it received run.planning_requested, then stopped before submitting any task
        self.assertFalse(self.stalled_at(500))
        self.assertTrue(self.stalled_at(700))
        (item,) = self.stalled_items()
        self.assertEqual(item["run_id"], run_id)
        self.submit("s1", run_id=run_id)
        self.awaited()
        self.assertFalse(self.stalled_at(700), "a run with tasks is not waiting for the Brain")
        self.assertEqual(self.stalled_items(), [])

    def test_only_a_running_background_brain_can_stall(self) -> None:
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        for state in ("STARTING", "FAILED", "INTERACTIVE_CONFLICT", "STOPPED"):
            with self.storage.transaction() as conn:
                conn.execute("UPDATE brains SET driver_state = ? WHERE brain_id = ?", (state, self.BRAIN))
            self.assertFalse(self.stalled_at(700), state)

    def test_brain_stalled_inbox_item_is_operator_only(self) -> None:
        self.assertNotIn("brain_stalled", ACTIONABLE_EVENT_TYPES)
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        self.assertEqual(self.stalled_items(), [], "no item before the sweep marks the Brain")
        self.assertTrue(self.stalled_at(700))
        (item,) = self.stalled_items()
        self.assertEqual(set(item), {
            # brain_stalled fields
            "brain_id", "run_id", "reason", "resume_at", "last_await_at", "action",
            # the envelope every inbox item has
            "kind", "task_id", "sort_at", "actions", "run_title", "owner_brain_id",
        })
        self.assertEqual(
            (item["brain_id"], item["run_id"], item["reason"], item["resume_at"], item["action"]),
            (self.BRAIN, None, "idle", None, {"kind": "wake_brain", "brain_id": self.BRAIN}),
        )
        self.assertEqual(item["last_await_at"], self.listed()["last_await_at"])
        self.assertEqual(
            item["actions"], [{"id": "wake_brain", "method": "POST", "path": f"/api/live/brains/{self.BRAIN}/wake"}],
        )

    def test_wake_resumes_the_same_session_and_counts_as_a_restart(self) -> None:
        diag = self.sched.wake_brain(self.BRAIN)
        payload = self.sched.get_diagnostic(diag["diag_id"])["payload"]
        self.assertEqual(
            (diag["kind"], payload["action"], payload["session_id"], payload["short_id"], payload["workdir"]),
            ("brain_session", "wake", "sess-c", "sc", self.WORKDIR),
        )
        self.assertEqual(self.brain()["driver_state"], "STARTING")
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        self.assertFalse(self.stalled_at(10_000), "not stalled while the wake runs")
        # Exercise the legacy wake protocol just before migration replaces it.
        with patch.object(self.sched, "_schedule_legacy_brain_migrations"):
            handed = self.sched.get_worker_runtime_config("node-1")["pending_diagnostics"]
        self.assertEqual([d["diag_id"] for d in handed if d["kind"] == "brain_session"], [diag["diag_id"]])
        with self.assertRaises(StateConflictError):
            self.sched.wake_brain(self.BRAIN)  # already starting
        # The Worker resumed the session (--resume) and recorded one restart.
        self.report_session(diag, "RUNNING", session_id="sess-c", short_id="sc2", restart_attempts=[time.time()])
        brain = self.brain()
        self.assertEqual((brain["driver_state"], brain["session_id"], brain["short_id"]), ("RUNNING", "sess-c", "sc2"))
        # The stall clock restarts at the wake: a woken Brain gets the full threshold to await again.
        self.assertFalse(self.sched.detect_stalled_brains(now_ts=brain["last_wake_at"] + 500))
        self.assertTrue(self.sched.detect_stalled_brains(now_ts=brain["last_wake_at"] + 700))

    def test_wake_is_refused_while_an_interactive_session_holds_the_brain(self) -> None:
        self.sched.touch_brain(self.BRAIN)  # an MCP call just now
        with self.assertRaisesRegex(StateConflictError, "interactive session"):
            self.sched.wake_brain(self.BRAIN)
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE brains SET last_seen_at = ?, driver_state = 'INTERACTIVE_CONFLICT' WHERE brain_id = ?",
                (time.time() - 3600, self.BRAIN),
            )
        with self.assertRaisesRegex(StateConflictError, "interactive session"):
            self.sched.wake_brain(self.BRAIN)
        wakes = self.storage.query_one(
            "SELECT COUNT(*) AS n FROM node_diagnostics WHERE json_extract(payload_json, '$.action') = 'wake'",
        )
        self.assertEqual(wakes["n"], 0)

    def test_wake_is_refused_at_the_restart_cap(self) -> None:
        from ma_broker.scheduling.brain_stall import BRAIN_MAX_RESTARTS, BRAIN_RESTART_WINDOW_SEC
        from ma_worker import brain_supervisor

        self.assertEqual(
            (BRAIN_MAX_RESTARTS, BRAIN_RESTART_WINDOW_SEC),
            (brain_supervisor.MAX_RESTARTS, brain_supervisor.RESTART_WINDOW_SEC),
        )
        for _ in range(BRAIN_MAX_RESTARTS):
            diag = self.sched.wake_brain(self.BRAIN)
            attempts = self.sched.get_diagnostic(diag["diag_id"])["payload"]["restart_attempts"]
            self.report_session(
                diag, "RUNNING", session_id="sess-c", short_id="sc", restart_attempts=[*attempts, time.time()],
            )
        with self.assertRaisesRegex(StateConflictError, "restarted 3 times"):
            self.sched.wake_brain(self.BRAIN)
        # Attempts older than the window no longer count.
        later = time.time() + BRAIN_RESTART_WINDOW_SEC + 5
        self.assertEqual(self.sched.wake_brain(self.BRAIN, now_ts=later)["kind"], "brain_session")

    def test_stop_keeps_the_session_for_the_next_start(self) -> None:
        stop = self.sched.set_brain_managed(self.BRAIN, enabled=False, workdir=None)
        self.report_session(stop, "STOPPED", session_id=None, short_id=None)
        brain = self.brain()
        self.assertEqual((brain["driver_state"], brain["session_id"], brain["short_id"]), ("STOPPED", "sess-c", None))
        with self.assertRaisesRegex(StateConflictError, "not a managed Claude"):
            self.sched.wake_brain(self.BRAIN)
        start = self.sched.set_brain_managed(self.BRAIN, enabled=True, workdir=None)
        self.assertEqual(start["kind"], "brain_turns")
        self.assertEqual(self.brain()["session_id"], "sess-c")
        self.assertEqual(self.sched.schedule_brain_turns(), [])
        with self.assertRaises(LookupError):
            self.sched.wake_brain("nobody")

    def test_migration_waits_for_a_successful_stop_and_then_resumes_pending_work(self) -> None:
        self.sched.post_operator_message(self.BRAIN, PID, "pending at upgrade")
        (stop,) = self.sched.get_worker_runtime_config("node-1")["pending_diagnostics"]
        self.assertEqual((stop["kind"], stop["payload"]["action"]), ("brain_session", "stop"))
        self.assertEqual(stop["payload"]["session_id"], "sess-c")
        self.assertEqual(self.sched.schedule_brain_turns(), [])
        self.report_session(stop, "FAILED")
        self.assertEqual(self.sched.get_worker_runtime_config("node-1")["pending_diagnostics"], [])
        retry = self.sched.set_brain_managed(self.BRAIN, enabled=True, workdir=None)
        self.assertNotEqual(retry["diag_id"], stop["diag_id"])
        self.report_session(retry, "STOPPED")
        self.assertEqual((self.brain()["turn_executor"], self.brain()["short_id"]), ("claude_code", None))
        (turn,) = self.sched.get_worker_runtime_config("node-1")["pending_diagnostics"]
        self.assertEqual((turn["kind"], turn["payload"]["session_id"]), ("brain_turn", "sess-c"))
        self.assertIn("brain.message", turn["payload"]["prompt"])

    def test_migrated_idle_brain_starts_no_turn(self) -> None:
        (stop,) = self.sched.get_worker_runtime_config("node-1")["pending_diagnostics"]
        self.report_session(stop, "STOPPED")
        self.assertEqual(self.brain()["driver_state"], "IDLE")
        self.assertEqual(self.sched.schedule_brain_turns(now_ts=time.time() + 3600), [])

    def test_migration_recovers_an_operator_message_delivered_to_the_old_process(self) -> None:
        self.sched.post_operator_message(self.BRAIN, PID, "pending at upgrade")
        self.awaited()
        (stop,) = self.sched.get_worker_runtime_config("node-1")["pending_diagnostics"]
        self.report_session(stop, "STOPPED")
        (turn,) = self.sched.get_worker_runtime_config("node-1")["pending_diagnostics"]
        self.assertEqual(turn["kind"], "brain_turn")
        self.assertEqual(turn["payload"]["event_seqs"], [])
        self.assertIn("pending operator messages", turn["payload"]["prompt"])

    def test_await_route_records_the_await(self) -> None:
        token = self.sched.create_brain("planner-r", "Route", [PID])
        app = create_broker_app(self.sched.config, storage=self.storage, scheduler=self.sched)

        async def call() -> httpx.Response:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                return await client.post(
                    "/api/v1/brain/events/await", headers={"Authorization": f"Bearer {token}"},
                    json={"project_id": PID, "after_event_seq": 0, "timeout_sec": 0},
                )

        before = time.time()
        response = asyncio.run(call())
        self.assertEqual(response.status_code, 200, response.text)
        row = self.storage.query_one("SELECT last_await_at, last_await_seq FROM brains WHERE brain_id = 'planner-r'")
        self.assertGreaterEqual(row["last_await_at"], before)
        self.assertEqual(row["last_await_seq"], response.json()["last_event_seq"])

    # --- step 2: automatic wake -------------------------------------------------------------------------------

    def wakes(self) -> list[dict]:
        rows = self.storage.query_all(
            "SELECT diag_id, payload_json FROM node_diagnostics WHERE json_extract(payload_json, '$.action') = 'wake'"
            " ORDER BY rowid",
        )
        return [{"diag_id": row["diag_id"], **self.storage.loads(row["payload_json"])} for row in rows]

    def wake_events(self) -> list[dict]:
        return [
            evt for evt in self.sched.list_events_since(project_id=PID, limit=500)
            if evt["event_type"] == "brain.wakeup_started"
        ]

    def report_quota(self, quota: dict | None) -> None:
        """The Worker's periodic reconcile read the session transcript's last message."""
        reconcile = self.legacy_session_diag("reconcile")
        self.report_session(reconcile, "RUNNING", session_id="sess-c", short_id="sc", quota=quota)

    def test_first_detection_wakes_once_per_episode(self) -> None:
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        self.assertTrue(self.stalled_at(700))
        (wake,) = self.wakes()
        self.assertEqual((wake["session_id"], wake["short_id"], wake["restart_attempts"]), ("sess-c", "sc", []))
        brain = self.brain()
        self.assertEqual((brain["driver_state"], brain["driver_diag_id"]), ("STARTING", wake["diag_id"]))
        # One operator-facing event, which the Brain's await_events filter does not wake it for.
        (event,) = self.wake_events()
        self.assertNotIn(event["event_type"], ACTIONABLE_EVENT_TYPES)
        self.assertEqual(
            {key: event["payload"][key] for key in ("brain_id", "diag_id", "automatic", "reason", "resume_at")},
            {"brain_id": self.BRAIN, "diag_id": wake["diag_id"], "automatic": True, "reason": "idle",
             "resume_at": None},
        )
        # The item stays while the wake runs and after it, until the Brain awaits again.
        (item,) = self.stalled_items(701)
        self.assertEqual(item["reason"], "idle")
        self.report_session(wake, "RUNNING", session_id="sess-c", short_id="sc", restart_attempts=[time.time()])
        for offset in (800, 2000, 10_000):
            self.assertTrue(self.stalled_at(offset), offset)
            self.assertEqual(len(self.stalled_items(offset)), 1)
        self.assertEqual(len(self.wakes()), 1, "no second automatic wake in the same episode")
        self.assertEqual(len(self.wake_events()), 1)
        # Back in its loop: the episode ends; a later stall is a new episode and gets its own wake.
        self.awaited()
        self.assertEqual(self.stalled_items(0), [])
        self.assertIsNone(self.brain()["stall_woken_at"])
        self.sched.post_operator_message(self.BRAIN, PID, "and now?")
        self.assertTrue(self.stalled_at(1500))  # the stall clock counts from the (fake-clock) wake at +700
        self.assertEqual(len(self.wakes()), 2)

    def test_manual_wake_counts_as_the_episode_wake(self) -> None:
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        diag = self.sched.wake_brain(self.BRAIN)
        self.report_session(diag, "RUNNING", session_id="sess-c", short_id="sc", restart_attempts=[time.time()])
        woken_at = self.brain()["last_wake_at"]
        self.assertTrue(self.sched.detect_stalled_brains(now_ts=woken_at + 700))
        self.assertEqual(len(self.wakes()), 1, "the operator already woke it in this episode")
        self.assertEqual(self.wake_events(), [])

    def test_no_automatic_wake_under_a_valid_interactive_heartbeat(self) -> None:
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE brains SET last_seen_at = ? WHERE brain_id = ?", (self.now + 650, self.BRAIN))
        self.assertTrue(self.stalled_at(700))
        self.assertEqual((self.wakes(), self.wake_events()), ([], []))
        self.assertEqual(self.brain()["driver_state"], "RUNNING")
        self.assertEqual(len(self.stalled_items(700)), 1, "the operator still sees it")
        self.assertTrue(self.stalled_at(900), "heartbeat still valid (<= 330 s ago)")
        self.assertEqual(self.wakes(), [])
        # Once the interactive session is gone, a later sweep wakes it.
        self.assertTrue(self.stalled_at(1000))
        self.assertEqual(len(self.wakes()), 1)

    def test_automatic_wake_counts_toward_the_restart_cap(self) -> None:
        from ma_broker.scheduling.brain_stall import BRAIN_MAX_RESTARTS

        for count in range(BRAIN_MAX_RESTARTS):
            self.sched.post_operator_message(self.BRAIN, PID, f"status {count}?")
            self.assertTrue(self.stalled_at(700 * (count + 1)))  # past the previous (fake-clock) wake too
            wake = self.wakes()[-1]
            self.assertEqual(len(wake["restart_attempts"]), count, "earlier wakes are counted")
            self.report_session(
                wake, "RUNNING", session_id="sess-c", short_id="sc",
                restart_attempts=[*wake["restart_attempts"], time.time()],
            )
            self.awaited()
        self.assertEqual(len(self.wakes()), BRAIN_MAX_RESTARTS)
        self.sched.post_operator_message(self.BRAIN, PID, "still there?")
        offset = 700 * (BRAIN_MAX_RESTARTS + 1)
        self.assertTrue(self.stalled_at(offset))
        self.assertEqual(len(self.wakes()), BRAIN_MAX_RESTARTS, "refused at the cap")
        self.assertEqual(self.brain()["driver_state"], "RUNNING")
        self.assertEqual(len(self.stalled_items(offset)), 1)
        with self.assertRaisesRegex(StateConflictError, "restarted 3 times"):
            self.sched.wake_brain(self.BRAIN, now_ts=self.now + offset)

    def test_quota_stall_waits_for_the_reset_time(self) -> None:
        resets = datetime.fromtimestamp(int(self.now) + 3000, timezone.utc)
        resets_iso = resets.isoformat().replace("+00:00", "Z")
        self.report_quota({"detail": "You've hit your 5-hour limit · resets 3pm", "resets_at": resets_iso})
        brain = self.brain()
        self.assertEqual((brain["quota_detail"], brain["quota_resume_at"]),
                         ("You've hit your 5-hour limit · resets 3pm", resets.timestamp()))
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        self.assertTrue(self.stalled_at(700))
        (item,) = self.stalled_items(700)
        self.assertEqual((item["reason"], item["resume_at"]), ("quota", resets_iso))
        reset_offset = resets.timestamp() - self.now
        for offset in (700, 1500, reset_offset - 1):
            self.assertTrue(self.stalled_at(offset))
            self.assertEqual(self.wakes(), [], f"not before resume_at ({offset})")
        self.assertTrue(self.stalled_at(reset_offset))
        (wake,) = self.wakes()
        (event,) = self.wake_events()
        self.assertEqual((event["payload"]["reason"], event["payload"]["resume_at"]), ("quota", resets_iso))
        self.report_session(wake, "RUNNING", session_id="sess-c", short_id="sc", restart_attempts=[time.time()])
        self.assertTrue(self.stalled_at(reset_offset + 5000))
        self.assertEqual(len(self.wakes()), 1, "once")
        # A later reconcile sees a normal last message: the quota reason goes away.
        self.report_quota(None)
        self.assertEqual((self.brain()["quota_detail"], self.brain()["quota_resume_at"]), (None, None))
        (item,) = self.stalled_items(reset_offset + 5000)
        self.assertEqual((item["reason"], item["resume_at"]), ("idle", None))

    def test_quota_without_a_reset_time_is_left_to_the_operator(self) -> None:
        self.report_quota({"detail": "usage limit reached", "resets_at": None})
        self.sched.post_operator_message(self.BRAIN, PID, "status?")
        self.assertTrue(self.stalled_at(700))
        self.assertTrue(self.stalled_at(100_000))
        self.assertEqual(self.wakes(), [])
        (item,) = self.stalled_items(700)
        self.assertEqual((item["reason"], item["resume_at"]), ("quota", None))
        # A report without the quota key (no transcript found) keeps what was known.
        reconcile = self.legacy_session_diag("reconcile")
        self.report_session(reconcile, "RUNNING", session_id="sess-c", short_id="sc")
        self.assertEqual(self.brain()["quota_detail"], "usage limit reached")

    def test_invalid_quota_report_is_rejected(self) -> None:
        reconcile = self.legacy_session_diag("reconcile")
        for quota in ({"detail": "", "resets_at": None}, {"detail": "limit", "resets_at": "soon"}, "limit"):
            with self.assertRaises(ValueError):
                self.report_session(reconcile, "RUNNING", session_id="sess-c", short_id="sc", quota=quota)
            self.assertIsNone(self.brain()["quota_detail"])


class UpstreamResultBranchInvariantTest(unittest.TestCase):
    """(3) F67: what the Broker pushes to a repository it does not own is one commit to one unprotected branch:
    never `main`/`master` or a branch the caller protects, never forced, never a deletion, never a tag."""

    def test_result_push_refuses_protected_targets_force_and_deletion_and_passes_no_flag_that_could(self) -> None:
        from ma_git.upstream import push_commit

        sha = "a" * 40
        push = dict(remote="/srv/git/shop.git", commit=sha, branch="bswat/x", refuse_branches=["refs/heads/release", "trunk"])
        with patch("ma_git.upstream.run_remote") as run:
            for branch in ("main", "master", "Main", "refs/heads/main", "release", "Trunk", "", "+bswat/x",
                           "bswat/x:refs/heads/main", "bswat/../main", "-f"):
                self.assertEqual(push_commit(Path("bare.git"), **{**push, "branch": branch})["outcome"], "refused", branch)
            for commit in ("", "0" * 40, "+" + sha, f"{sha}:refs/heads/main", "HEAD", sha[:12]):
                self.assertEqual(push_commit(Path("bare.git"), **{**push, "commit": commit})["outcome"], "refused", commit)
            run.assert_not_called()
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            self.assertEqual(push_commit(Path("bare.git"), **push)["outcome"], "pushed")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--") + 1:], ["/srv/git/shop.git", f"{sha}:refs/heads/bswat/x"])
        self.assertIn("--no-follow-tags", args)
        self.assertFalse(
            [a for a in args if a in ("-f", "--force", "--tags", "--mirror", "--all", "--delete", "-d", "--prune")
             or a.startswith(("--force-", "+"))],
        )


class BaselineSyncRefsInvariantTest(InvariantTestCase):
    """(3) B136: a sync that merges the baseline into the integration branch, or finds it conflicting, writes only the
    integration branch and its own `agent/<project>/_sync|_verify/` refs: never `main`/`master` or a protected branch."""

    def test_sync_merge_and_conflict_never_write_a_protected_branch(self) -> None:
        bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        work = Path(self._tmp.name) / "work"
        subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)

        def commit(branch: str, start: str, name: str, text: str) -> str:
            subprocess.run(["git", "-C", str(work), "checkout", "-q", "-B", branch, start], check=True)
            (work / name).write_text(text, encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", name], check=True)
            subprocess.run(["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.test", "commit",
                            "-q", "-m", name], check=True)
            subprocess.run(["git", "-C", str(work), "push", "-q", "origin", f"HEAD:refs/heads/{branch}"], check=True)
            return subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

        def protected_refs() -> str:
            out = subprocess.check_output(
                ["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname) %(objectname)"], text=True,
            )
            return "\n".join(line for line in out.splitlines()
                             if not line.startswith(("refs/heads/agent/", "refs/heads/feature")))

        start = self.sched.get_project(PID)["integration_commit"]
        task = commit("feature-task", start, "task.txt", "t\n")
        self.sched.fast_forward_integration(PID, task, "operator")
        clean = commit("feature-a", start, "base.txt", "b\n")
        before = protected_refs()
        merged = self.sched.bring_baseline_in(PID, clean, kind="local_git", label="main of the source")
        self.assertEqual(merged["outcome"], "merged")
        conflict = commit("feature-b", start, "task.txt", "other\n")
        refused = self.sched.bring_baseline_in(PID, conflict, kind="local_git", label="main of the source")
        self.assertEqual(refused["outcome"], "conflict")
        self.assertEqual(protected_refs(), before)
        self.assertEqual(
            subprocess.check_output(["git", "--git-dir", str(bare), "rev-parse", "refs/heads/agent/integration"],
                                    text=True).strip(),
            merged["integration_commit"],
        )
        # An integration branch configured as protected is refused outright: no merge is made anywhere.
        cfg = sample_project_cfg(PID)
        cfg["git"]["protected_branches"] = ["main", "agent/integration"]
        self.sched.register_project(cfg, seed_repo=False)
        newer = commit("feature-c", clean, "more.txt", "m\n")
        with self.assertRaises(StateConflictError):
            self.sched.bring_baseline_in(PID, newer, kind="local_git", label="main of the source")
        self.assertEqual(protected_refs(), before)


class TimerRuleInvariantTests(InvariantTestCase):
    """(3)(7) F49: a timer rule acts for the operator, so its run is an ordinary run: based on and merged into the
    integration branch only, never writing a protected branch even when its pre-sync brings the baseline in, bounded
    like every run, and a rule whose runs keep failing stops opening runs."""

    guardrails = {"max_retries_per_task": 3, "max_consecutive_failures": 20, "max_total_attempts_per_run": 1}

    def setUp(self) -> None:
        super().setUp()
        self.sched.cancel_run(project_id=PID, run_id=self.run_id)  # a rule never fires beside an open run
        self.sched.create_brain("timer-brain", "timer-brain", [PID])
        self.sched.set_topology_policy(PID, {"brain_dispatch": {"timer-brain": [WORKER]}})
        self.sched.timer_tz = timezone.utc

    def _rule(self, **fields) -> dict:
        return self.sched.create_timer_rule(
            project_id=PID, name="Nightly", schedule={"kind": "hours", "every": 1}, goal="Keep it green", **fields,
        )

    def test_a_rule_run_and_its_presync_never_write_a_protected_branch(self) -> None:
        bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        source = Path(self._tmp.name) / "source"
        subprocess.run(["git", "clone", "-q", "--branch", "main", str(bare), str(source)], check=True)
        (source / "new.txt").write_text("n\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(source), "add", "new.txt"], check=True)
        subprocess.run(["git", "-C", str(source), "-c", "user.name=t", "-c", "user.email=t@example.test", "commit",
                        "-q", "-m", "new"], check=True)
        source_main = subprocess.check_output(["git", "-C", str(source), "rev-parse", "main"], text=True).strip()
        with self.storage.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO project_sources (project_id, kind, path, is_git, recorded_at)"
                " VALUES (?, 'local_dir', ?, 1, '2026-12-17T00:00:00Z')", (PID, str(source)),
            )

        def protected_refs() -> str:
            out = subprocess.check_output(
                ["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname) %(objectname)"], text=True,
            )
            return "\n".join(line for line in out.splitlines() if not line.startswith("refs/heads/agent/"))

        before = protected_refs()
        rule = self._rule(autonomy="full")
        fire = asyncio.run(self.sched.fire_timer_rule(rule["rule_id"]))
        self.assertEqual((fire["outcome"], fire["sync"]["status"]), ("started", "synced"))
        self.assertEqual(protected_refs(), before)
        self.assertEqual(subprocess.check_output(["git", "-C", str(source), "rev-parse", "main"], text=True).strip(),
                         source_main)
        run = self.storage.query_one("SELECT base_branch, base_commit FROM runs WHERE run_id = ?", (fire["run_id"],))
        self.assertEqual((run["base_branch"], run["base_commit"]), ("agent/integration", source_main))
        # A rule's run cannot be based on a protected branch either: it is refused before anything is written.
        cfg = sample_project_cfg(PID, **self.guardrails)
        cfg["git"]["protected_branches"] = ["main", "agent/integration"]
        self.sched.register_project(cfg, seed_repo=False)
        self.sched.cancel_run(project_id=PID, run_id=fire["run_id"])
        refused = asyncio.run(self.sched.fire_timer_rule(rule["rule_id"]))
        self.assertEqual((refused["outcome"], refused["run_id"]), ("error", None))
        self.assertEqual(protected_refs(), before)

    def test_a_rule_run_is_bounded_and_a_failing_rule_stops_opening_runs(self) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)]
        self.sched.timer_clock = lambda: clock[0]
        rule = self._rule(failure_limit=1)
        clock[0] += timedelta(hours=1)
        (fire,) = asyncio.run(self.sched.tick_timer_rules())
        self.submit("t1", "t2", run_id=fire["run_id"])
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="k1"))
        # The run's attempt budget (invariant 7) stops dispatch and opens the circuit, as for any run.
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.sched.get_project(PID)["circuit_state"], "OPEN")
        run = self.storage.query_one("SELECT status FROM runs WHERE run_id = ?", (fire["run_id"],))
        self.assertEqual(run["status"], "PAUSED_CIRCUIT_OPEN")
        # The breaker's pause is the rule's failure; at its limit the rule is off and opens nothing more.
        self.sched.cancel_run(project_id=PID, run_id=fire["run_id"])
        for hours in range(1, 4):
            clock[0] += timedelta(hours=1)
            self.assertEqual(asyncio.run(self.sched.tick_timer_rules()), [])
        stopped = self.sched.get_timer_rule(rule["rule_id"])
        self.assertEqual((stopped["enabled"], stopped["disabled_reason"]), (False, "failure_limit"))
        self.assertEqual(self.storage.query_one("SELECT COUNT(*) AS n FROM runs WHERE conversation_id IS NOT NULL")["n"], 1)


class DirectDispatchInvariantTests(InvariantTestCase):
    """A task the operator hands to an agent from a conversation (docs/14 §9) keeps every rule of a planned one."""

    guardrails = {"max_retries_per_task": 2, "max_consecutive_failures": 9}

    def setUp(self) -> None:
        super().setUp()
        self.sched.register_project({
            **sample_project_cfg(PID, **self.guardrails),
            "default_verification_commands": [
                {"name": "unit-tests", "cmd": "python -m pytest -q", "required": True, "timeout_sec": 60}],
        }, seed_repo=False)
        self.sched.create_brain("planner", "Planner", [PID])
        self.sched.set_topology_policy(PID, {"agent_access": {WORKER: {"directory_permission": "worktree-rw"}}})
        self.cid = self.sched.create_conversation(project_id=PID, brain_id="planner")["conversation_id"]

    def send(self, text: str = "Do it", key: str = "k") -> dict:
        return self.sched.dispatch_conversation_task(self.cid, agent_id=WORKER, text=text, idempotency_key=key)

    def test_the_same_request_is_one_task_in_one_run(self) -> None:
        """(5) Also after the task was sent again to work, and after its run ended."""
        first = self.send()
        self.assertEqual(self.send()["task_id"], first["task_id"])
        self.sched.cancel_task(project_id=PID, task_id=first["task_id"])
        self.assertTrue(self.send()["already_sent"])
        self.assertEqual(len(self.sched.get_conversation(self.cid)["run_ids"]), 1)
        self.assertNotEqual(self.send(key="other")["task_id"], first["task_id"])

    def test_a_conversation_keeps_one_open_run(self) -> None:
        runs = {self.send(f"Job {n}", key=f"k{n}")["run_id"] for n in range(3)}
        self.assertEqual(len(runs), 1)

    def test_it_is_accepted_only_after_its_checks_and_its_attempts_are_bounded(self) -> None:
        """(2) (7)"""
        task_id = self.send()["task_id"]
        for attempt in (1, 2):
            (claim,) = self.claim()
            self.sched.submit_report(make_report(
                claim, idempotency_key=f"direct-{attempt}", status="FAILED_VERIFICATION",
                verification_results=[{**passing_result(), "passed": False, "exit_code": 1}],
            ))
            with self.assertRaises(ValueError):
                self.sched.accept_and_merge_task(project_id=PID, task_id=task_id)
        self.assertEqual(self.task(task_id)["status"], "FAILED_EXHAUSTED")
        self.assertEqual(self.claim(), [])


class PermissionLevelInvariantTests(InvariantTestCase):
    """What an agent may do on its machine: only the operator allows more, and asking for more has a bound."""

    guardrails = {"max_retries_per_task": 9, "max_consecutive_failures": 9}

    def _register(self, **fields) -> None:
        self.register(worker_capabilities=[PERMISSION_CAPABILITY], executors=[{**mock_executor(WORKER), **fields}])

    def _stops_for(self, level: str) -> None:
        """The agent cannot go on with what it may do now, and says which level it needs."""
        (claim,) = self.claim()
        self.sched.submit_report({
            **make_report(claim, idempotency_key=claim["lease_id"], status="BLOCKED_NEEDS_DECISION", verification_results=[]),
            "needs_permission": {"level": level, "reason": "no network"},
        })
        self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")

    def test_a_planner_raises_a_task_to_a_level_once(self) -> None:
        """(7) An agent that keeps asking for the same level does not go round with its planner for ever."""
        self._register()
        self.sched.set_agent_permission(WORKER, PID, ceiling="edit")
        self.submit("t1", permission_level="edit")
        self._stops_for("edit_net")
        self.sched.retry_failed_task(project_id=PID, task_id="t1", permission_level="edit_net")
        self.assertEqual(self.claim(), [], "above the agent's ceiling: nothing runs before the operator answers")
        self.sched.decide_task_permission("t1", "lower")
        self._stops_for("edit_net")
        with self.assertRaises(StateConflictError):
            self.sched.retry_failed_task(project_id=PID, task_id="t1", permission_level="edit_net")
        self.assertEqual(self.task("t1")["status"], "NEEDS_DECISION")
        self.sched.retry_failed_task(project_id=PID, task_id="t1", permission_level="edit_net", granted=True)
        (claim,) = self.claim()
        self.assertEqual(claim["permission"], {"level": "edit_net"})

    def test_only_the_operator_gives_a_task_more_than_its_agent_may_do(self) -> None:
        """Neither a planner's submission or retry, nor the Broker's own retry, starts a task above the ceiling."""
        self._register()
        self.submit("t1", permission_level="full")
        self.assertEqual(self.claim(), [])
        self.sched.decide_task_permission("t1", "allow")
        (claim,) = self.claim()
        failing = {**passing_result(), "passed": False, "exit_code": 1}
        self.sched.submit_report(make_report(
            claim, idempotency_key="r1", status="FAILED_VERIFICATION", verification_results=[failing],
        ))
        (again,) = self.claim()
        self.assertEqual(again["permission"], {"level": "full"}, "the same task keeps what it was allowed")
        self.submit("t2", permission_level="full")
        self.assertEqual(self.claim(), [], "and no other task got it")

    def test_what_an_agent_may_do_in_one_project_it_may_not_do_in_another(self) -> None:
        self._register()
        self.sched.register_project(sample_project_cfg("other"))
        run_id = self.sched.create_or_update_run(project_id="other", goal="another project")["run_id"]
        self.sched.set_agent_permission(WORKER, "other", ceiling="full", confirm=True)
        self.sched.submit_task_dag(project_id="other", run_id=run_id, tasks=[sample_task(
            project_id="other", run_id=run_id, task_id="there", title="Task there", target_agent=WORKER,
            permission_level="full",
        )])
        self.submit("here", permission_level="full")
        (claim,) = self.claim()
        self.assertEqual((claim["task_spec"]["task_id"], claim["permission"]), ("there", {"level": "full"}))
        self.assertEqual(self.claim(), [])
        waiting = self.sched.get_task_waiting_reason("here")
        self.assertEqual((waiting["cause"], waiting["ceiling"]), ("above_ceiling", "edit_net"))
        asked = [(item["kind"], item.get("task_id")) for item in self.sched.get_operator_inbox(PID)["items"]]
        self.assertIn(("permission", "here"), asked)

    def test_a_machine_that_cannot_hold_a_level_gets_no_task_unasked(self) -> None:
        self._register(permission_gaps={**NO_GAPS, "edit_net": ["write"]})
        self.submit("t1")
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.sched.get_run(self.run_id)["total_attempts"], 0)
        self.sched.decide_task_permission("t1", "allow")
        self.assertEqual(len(self.claim()), 1)


class RetryStartTests(InvariantTestCase):
    """B163: a retry says where it starts, and a task sent back to its base never goes back to the given-up work."""

    def _report(self, claim: dict, key: str, *, status: str = "SUCCESS", pushed: bool = True, files: int = 2) -> dict:
        report = make_report(
            claim, idempotency_key=key, status=status, verification_results=None if status == "SUCCESS" else [],
        )
        report["session_id"] = f"sess-{claim['attempt_no']}"
        # A real Worker reports the base its worktree started from.
        report["git"].update(pushed=pushed, base_commit=claim["task_spec"]["base_commit"], head_commit="1" * 40)
        report["git"]["diff_stats"] = {"files_changed": files, "total_additions": 3, "total_deletions": 0}
        return report

    def _exhausted(self) -> dict:
        """One attempt that failed its checks, pushed its branch (one leftover file with it), and ran out of tries."""
        self.submit("t1")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET max_retries = 1 WHERE task_id = 't1'")
        (claim,) = self.claim()
        self.sched.submit_report(self._report(claim, "r1", status="FAILED_VERIFICATION", files=3))
        self.assertEqual(self.task("t1")["status"], "FAILED_EXHAUSTED")
        return claim

    def _in_review(self) -> dict:
        self.submit("t1")
        (claim,) = self.claim()
        self.sched.submit_report(self._report(claim, "r1"))
        return claim

    def _fail_without_push(self) -> dict:
        """The current attempt dies before it pushed anything; the Broker queues the next one by itself."""
        (claim,) = self.claim()
        self.sched.submit_report(self._report(claim, f"r{claim['attempt_no']}", status="FAILED_ENVIRONMENT", pushed=False))
        self.assertEqual(self.task("t1")["status"], "QUEUED")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET not_before = NULL WHERE task_id = 't1'")
        return claim

    def test_plain_retry_continues_the_pushed_branch_and_says_so(self) -> None:
        first = self._exhausted()
        res = self.sched.retry_failed_task(project_id=PID, task_id="t1")
        self.assertEqual(res["start"], {
            "session": "continue", "code": "branch", "branch": first["branch"], "commit": "1" * 12, "files": 3,
        })
        (claim,) = self.claim()
        ctx = claim["task_spec"]["context_pack"]
        self.assertEqual((ctx["resume_from_branch"], ctx["resume_session_id"]), (first["branch"], "sess-1"))
        self.assertEqual(claim["task_spec"]["base_commit"], first["task_spec"]["base_commit"])
        # What `start` is built from stays in the Broker: an older Worker never sees a key it does not know.
        for key in ("previous_head", "previous_files", "restart_attempt", "from_base"):
            self.assertNotIn(key, json.dumps(claim))

    def _register_as(self, executor_type: str) -> None:
        self.register(executors=[{
            "agent_id": WORKER, "executor_type": executor_type, "adapter_mode": "cli_exec", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0,
        }])

    def test_agy_starts_a_new_session_but_keeps_the_code_and_the_feedback(self) -> None:
        # B174: a resumed AGY session runs every command in the deleted worktree it started in.
        def retry() -> dict:
            self._exhausted()
            return self.sched.retry_failed_task(project_id=PID, task_id="t1")["start"]

        def reject() -> dict:
            self._in_review()
            return self.sched.reject_and_requeue_task(
                project_id=PID, task_id="t1", review_feedback="Rename the flag", brain_id=None,
            )["start"]

        def follow_up() -> dict:
            self._in_review()
            res = self.sched.continue_task_session(project_id=PID, task_id="t1", message="Rename the flag")
            return {"session": "continue" if res["resumed_session_id"] else "new", "code": "branch", "branch": res["resumed_branch"]}

        def merge_conflict() -> dict:
            self._conflicted()
            return self.sched.reject_and_requeue_task(
                project_id=PID, task_id="t1", review_feedback="Rename the flag", brain_id=None,
            )["start"]

        for case in (retry, reject, follow_up, merge_conflict):
            for executor_type, session in (("agy", "new"), ("codex", "continue")):
                with self.subTest(case=case.__name__, executor_type=executor_type):
                    self.setUp()
                    self._register_as(executor_type)
                    start = case()
                    self.assertEqual(start["session"], session)
                    self.assertEqual(start["code"], "merge" if case is merge_conflict else "branch")
                    (claim,) = self.claim()
                    ctx = claim["task_spec"]["context_pack"]
                    self.assertEqual(ctx.get("resume_session_id"), "sess-1" if session == "continue" else None)
                    self.assertEqual(ctx["previous_summary"], "done")
                    if case is merge_conflict:
                        self.assertEqual(claim["task_context"]["merge_base_update"]["from_branch"], start["branch"])
                    else:
                        self.assertEqual(ctx["resume_from_branch"], start["branch"])
                    if case is not retry:
                        self.assertIn("Rename the flag", ctx["followup_prompt"])

    def test_a_follow_up_to_merged_agy_work_starts_a_new_session(self) -> None:
        for executor_type, session in (("agy", None), ("codex", "sess-1")):
            with self.subTest(executor_type=executor_type):
                self.setUp()
                self._register_as(executor_type)
                self._in_review()
                with self.storage.transaction() as conn:
                    conn.execute("UPDATE tasks SET status = 'ACCEPTED' WHERE task_id = 't1'")
                res = self.sched.continue_task_session(project_id=PID, task_id="t1", message="Now add the docs")
                self.assertEqual((res["mode"], res["resumed_session_id"]), ("derived_new_task", session or ""))
                ctx = self.storage.loads(self.task(res["task_id"])["spec_json"])["context_pack"]
                self.assertEqual(ctx.get("resume_session_id"), session)

    def _conflicted(self) -> dict:
        first = self._in_review()
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'MERGE_CONFLICT' WHERE task_id = 't1'")
        return first

    def test_after_a_merge_conflict_the_start_names_the_integration_head_not_the_old_base(self) -> None:
        first = self._conflicted()
        merged = self.sched.retry_failed_task(project_id=PID, task_id="t1")
        self.assertEqual((merged["start"]["code"], merged["start"]["branch"]), ("merge", first["branch"]))
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="no, start over")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'MERGE_CONFLICT' WHERE task_id = 't1'")
        res = self.sched.retry_failed_task(project_id=PID, task_id="t1", from_base=True)
        self.assertEqual(res["start"], {"session": "new", "code": "integration"})
        self.assertEqual(self.task("t1")["restart_attempt"], res["new_attempt_no"])
        (claim,) = self.claim()
        self.assertNotIn("resume_from_branch", claim["task_spec"]["context_pack"])
        self.assertNotIn("merge_base_update", claim.get("task_context") or {})

    def test_a_fresh_reject_after_a_merge_conflict_gives_the_branch_up_too(self) -> None:
        self._conflicted()
        res = self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="redo", fresh=True)
        self.assertEqual(res["start"], {"session": "new", "code": "integration"})
        self.assertEqual(self.task("t1")["restart_attempt"], 2)

    def test_fresh_retry_still_keeps_the_code_and_only_drops_the_session(self) -> None:
        first = self._exhausted()
        res = self.sched.retry_failed_task(project_id=PID, task_id="t1", fresh=True)
        self.assertEqual((res["start"]["session"], res["start"]["code"], res["start"]["files"]), ("new", "branch", 3))
        ctx = self.claim()[0]["task_spec"]["context_pack"]
        self.assertEqual(ctx["resume_from_branch"], first["branch"])
        self.assertNotIn("resume_session_id", ctx)

    def test_retry_from_the_base_carries_nothing_over_and_keeps_the_old_branch(self) -> None:
        first = self._exhausted()
        base = first["task_spec"]["base_commit"]
        res = self.sched.retry_failed_task(project_id=PID, task_id="t1", from_base=True, feedback="start over")
        self.assertEqual(res["start"], {"session": "new", "code": "base", "commit": base[:12]})
        (claim,) = self.claim()
        ctx = claim["task_spec"]["context_pack"]
        for key in ("resume_from_branch", "resume_session_id", "previous_summary"):
            self.assertNotIn(key, ctx)
        self.assertEqual(ctx["previous_attempt_feedback"], "start over")
        self.assertEqual(claim["task_spec"]["base_commit"], base)
        self.assertFalse(claim["task_context"]["reuse_worktree"])
        self.assertNotIn("merge_base_update", claim["task_context"])
        self.assertNotEqual(claim["branch"], first["branch"])
        # The failed branch stays for whoever wants to look at it.
        kept = self.storage.query_one(
            "SELECT branch_deleted_at FROM leases WHERE task_id = 't1' AND worktree_branch = ?", (first["branch"],),
        )
        self.assertIsNone(kept["branch_deleted_at"])
        (event,) = [e for e in self.sched.list_task_events("t1") if e["event_type"] == "task.created" and e["attempt_no"] == 2]
        self.assertEqual(event["payload"]["start"]["code"], "base")
        # Only names, commits and counts travel (invariant 4); the claimed spec has no new field (older Workers).
        self.assertNotIn("from_base", json.dumps(claim["task_spec"]))

    # B182: an amendment on retry makes the task one that must leave no changes.
    CLEAN_PATCH = {"verification": {
        "commands": [{"name": "unit-tests", "cmd": "python -m pytest -q", "required": True}],
        "require_clean_git_diff": True,
    }}

    def test_a_task_amended_to_leave_no_changes_does_not_continue_its_old_branch(self) -> None:
        self.submit("t1")
        (first,) = self.claim()
        self.sched.submit_report(self._report(first, "r1", status="TIMED_OUT"))
        self.sched.cancel_task(project_id=PID, task_id="t1")
        res = self.sched.retry_failed_task(project_id=PID, task_id="t1", spec_patch=self.CLEAN_PATCH)
        base = first["task_spec"]["base_commit"]
        self.assertEqual(res["start"], {"session": "continue", "code": "base", "commit": base[:12]})
        ctx = self.claim()[0]["task_spec"]["context_pack"]
        self.assertNotIn("resume_from_branch", ctx)
        self.assertEqual(ctx["resume_session_id"], "sess-1")
        self.assertNotIn("already in your worktree", ctx["followup_prompt"])

    def test_a_queued_rework_amended_to_leave_no_changes_does_not_continue_its_old_branch(self) -> None:
        self._in_review()
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="only check it")
        self.sched.retry_failed_task(project_id=PID, task_id="t1", spec_patch=self.CLEAN_PATCH)
        ctx = self.claim()[0]["task_spec"]["context_pack"]
        self.assertNotIn("resume_from_branch", ctx)
        self.assertIn("the files your previous attempt left are gone", ctx["followup_prompt"])
        self.assertIn("only check it", ctx["followup_prompt"])

    def test_a_conflicted_task_amended_to_leave_no_changes_does_not_merge_its_old_branch(self) -> None:
        self._conflicted()
        res = self.sched.retry_failed_task(project_id=PID, task_id="t1", spec_patch=self.CLEAN_PATCH)
        self.assertEqual(res["start"], {"session": "continue", "code": "integration"})
        (claim,) = self.claim()
        self.assertNotIn("merge_base_update", claim["task_context"])
        self.assertNotIn("Resolve any conflicts", claim["task_spec"]["context_pack"]["followup_prompt"])

    def test_after_a_redo_from_the_base_no_later_attempt_goes_back_to_the_given_up_branch(self) -> None:
        first = self._exhausted()
        self.sched.retry_failed_task(project_id=PID, task_id="t1", from_base=True)
        second = self._fail_without_push()
        ctx = self.storage.loads(self.task("t1")["retry_context_json"])
        self.assertIsNone(ctx["pushed_branch"])
        (third,) = self.claim()
        self.assertNotIn("resume_from_branch", third["task_spec"]["context_pack"])
        self.assertNotEqual(third["branch"], first["branch"])
        self.assertEqual(third["task_context"]["previous_attempt"]["attempt_no"], second["attempt_no"])

    def test_after_a_fresh_reject_no_later_attempt_goes_back_to_the_rejected_branch(self) -> None:
        self._in_review()
        res = self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="redo", fresh=True)
        self.assertEqual((res["start"]["session"], res["start"]["code"]), ("new", "base"))
        self._fail_without_push()
        self.assertIsNone(self.storage.loads(self.task("t1")["retry_context_json"])["pushed_branch"])
        self.assertNotIn("resume_from_branch", self.claim()[0]["task_spec"]["context_pack"])

    def test_a_redo_nobody_claimed_is_still_a_redo_when_retried(self) -> None:
        first = self._in_review()
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="redo", fresh=True)
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="not now")
        res = self.sched.retry_failed_task(project_id=PID, task_id="t1")
        self.assertEqual(res["start"]["code"], "base")
        self.assertNotIn("resume_from_branch", self.claim()[0]["task_spec"]["context_pack"])
        # Naming the given-up attempt takes it up again, on purpose.
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="again")
        res = self.sched.retry_failed_task(project_id=PID, task_id="t1", resume_from_attempt=1)
        self.assertEqual((res["start"]["code"], res["start"]["branch"]), ("branch", first["branch"]))

    def test_plain_reject_says_it_continues_the_rejected_branch(self) -> None:
        first = self._in_review()
        res = self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="one more thing")
        self.assertEqual(res["start"], {
            "session": "continue", "code": "branch", "branch": first["branch"], "commit": "1" * 12, "files": 2,
        })
        (event,) = [e for e in self.sched.list_task_events("t1") if e["event_type"] == "task.rejected"]
        self.assertEqual(event["payload"]["start"], res["start"])

    def test_from_the_base_cannot_be_combined_with_continuing_or_an_unclaimed_task(self) -> None:
        self._exhausted()
        with self.assertRaisesRegex(ValueError, "cannot also continue resume_from_attempt"):
            self.sched.retry_failed_task(project_id=PID, task_id="t1", from_base=True, resume_from_attempt=1)
        with self.assertRaisesRegex(ValueError, "from_base must be a boolean"):
            self.sched.retry_failed_task(project_id=PID, task_id="t1", from_base="yes")
        self.sched.retry_failed_task(project_id=PID, task_id="t1")
        with self.assertRaisesRegex(ValueError, "unclaimed task does not support"):
            self.sched.retry_failed_task(project_id=PID, task_id="t1", from_base=True)

    def test_both_retry_routes_and_the_brain_client_pass_the_redo_from_the_base(self) -> None:
        first = self._exhausted()
        owner = self.sched.create_brain("owner", "Owner", [PID])
        self.sched.set_run_owner(self.run_id, "owner")
        app = create_unified_app(self.sched.config, auto_seed_project=False)
        self.addCleanup(app.state.storage.close)
        self.sched.set_topology_policy(PID, {"brain_dispatch": {"owner": [WORKER]}})

        async def drive() -> None:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                studio = await client.post("/api/live/tasks/t1/retry", json={"project_id": PID, "from_base": True})
                self.assertEqual(studio.status_code, 200, studio.text)
                self.assertEqual(studio.json()["start"]["code"], "base")
                self.sched.cancel_task(project_id=PID, task_id="t1", reason="again")
                both = await client.post(
                    "/api/v1/brain/tasks/t1/retry", headers={"Authorization": f"Bearer {owner}"},
                    json={"project_id": PID, "from_base": True, "resume_from_attempt": 1},
                )
                self.assertEqual(both.status_code, 400, both.text)
                brain = await client.post(
                    "/api/v1/brain/tasks/t1/retry", headers={"Authorization": f"Bearer {owner}"},
                    json={"project_id": PID, "from_base": True},
                )
                self.assertEqual(brain.status_code, 200, brain.text)
                self.assertEqual(brain.json()["start"]["code"], "base")

        asyncio.run(drive())
        self.assertNotIn("resume_from_branch", self.claim()[0]["task_spec"]["context_pack"])
        self.assertNotEqual(self.task("t1")["restart_attempt"], None)
        self.assertEqual(first["attempt_no"], 1)


class SeveralSourcesTests(InvariantTestCase):
    """A project whose code came from several places: (3) its composed commits never go to one of them, and (7) one
    delivery at a time, each step of it with a deadline."""

    def setUp(self) -> None:
        super().setUp()
        with self.storage.transaction() as conn:
            self.sched._record_source_items_in_tx(conn, PID, [
                {"folder": name, "kind": "git_url", "url": f"https://github.com/acme/{name}.git", "branch": "main",
                 "taken_commit": "1" * 40} for name in ("api", "web")
            ])

    def test_a_run_opens_no_pull_request_for_the_composed_commit(self) -> None:
        with self.assertRaisesRegex(StateConflictError, "several places"):
            self.sched.set_github_pr(PID, {"enabled": True, "auto": True, "repository": "acme/api"})
        with self.assertRaises(StateConflictError):
            self.sched.register_project(
                {**sample_project_cfg(PID), "github_pr": {"enabled": True, "auto": True, "repository": "acme/api"}},
                seed_repo=False,
            )
        with self.assertRaisesRegex(ValueError, "each source"):
            self.sched.request_pull_request(self.run_id)
        self.assertEqual(self.storage.query_all("SELECT * FROM run_pull_requests"), [])

    def test_work_outside_every_source_is_never_accepted(self) -> None:
        """(2) The Broker reads the branch itself: a report that says all is well, and names no such file, changes
        nothing, and neither do an override or the operator."""
        for task_id, extra in (("t1", {}), ("t2", {"explore": True})):
            spec = {**sample_task(project_id=PID, run_id=self.run_id, task_id=task_id, title="Stray work",
                                  scope_paths=[f"api/{task_id}/**"]), **extra}
            self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[spec])
            (claim,) = self.claim()
            report = MachineVerifiedGateTests.pushed_report(self, claim, task_id)  # writes a file at the top
            self.assertEqual(self.sched.submit_report(report)["task_status"], "IN_REVIEW")
            before = self.sched.get_project(PID)["integration_commit"]
            with self.assertRaisesRegex(StateConflictError, "outside every code source"):
                self.sched.accept_and_merge_task(
                    project_id=PID, task_id=task_id, scope_override_reason="fine", skip_cross_review=True,
                )
            self.assertEqual(self.task(task_id)["status"], "IN_REVIEW")
            self.assertEqual(self.sched.get_project(PID)["integration_commit"], before)

    def test_one_open_delivery_and_no_step_without_a_deadline(self) -> None:
        def start(delivery_id: str, status: str, deadline: float | None) -> None:
            with self.storage.transaction() as conn:
                conn.execute(
                    "INSERT INTO project_deliveries (delivery_id, project_id, integration_commit, status, deadline_ts,"
                    " created_at, updated_at) VALUES (?, ?, ?, ?, ?, 't', 't')", (delivery_id, PID, "1" * 40, status, deadline),
                )

        for status in ("PREPARING", "CHECKING", "PUBLISHING"):
            with self.assertRaises(sqlite3.IntegrityError):
                start("d", status, None)
        start("d1", "PREPARING", time.time() + 60)
        with self.assertRaises(sqlite3.IntegrityError):
            start("d2", "PREPARING", time.time() + 60)
        self.assertEqual(self.sched.open_delivery(PID)["delivery_id"], "d1")
        self.sched.reap_deliveries(now_ts=time.time() + 61)
        self.assertEqual(self.sched.get_delivery(PID, "d1")["status"], "FAILED")
        self.assertIsNone(self.sched.open_delivery(PID))


class DeliveryInvariantTests(InvariantTestCase):
    """A delivery to several local repositories: (2) nothing goes out without the harness's exit codes, and (3) it
    writes its own branch only: never one that is followed, protected, checked out or the default, and never by force."""

    COMMANDS = [{"name": "all", "cmd": "pytest", "required": True, "timeout_sec": 60}]

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self._tmp.name).resolve()
        self.repos = {name: self.root / name for name in ("api", "web")}
        self.pid, self.head = "several", "bswat/several"
        self.sched.register_project(
            {**sample_project_cfg(self.pid), "default_verification_commands": self.COMMANDS}, seed_repo=False,
        )
        self.bare = self.sched.config.bare_repos_dir / f"{self.pid}.git"
        items, heads = [], {}
        for number, (name, path) in enumerate(self.repos.items()):
            subprocess.run(["git", "init", "-q", str(path)], check=True)
            self.run_git(path, "checkout", "-q", "-b", "trunk")
            (path / "a.txt").write_text(name, encoding="utf-8")
            self.run_git(path, "add", "-A")
            self.run_git(path, "commit", "-q", "-m", "start")
            self.run_git(self.bare, "fetch", "-q", str(path), "trunk")
            commit, source_id = self.run_git(path, "rev-parse", "HEAD"), f"src-{number:010d}"
            heads[name] = compose.lift(self.bare, compose.Source(source_id, name), commit)
            items.append({"folder": name, "kind": "git_dir", "path": str(path), "branch": "trunk", "taken_commit": commit,
                          "source_id": source_id})
        stamp = compose.Stamp("BrainSwat", "brain@multi-agent.local", 1_700_000_000)
        first = compose.compose(self.bare, heads, stamp, "Start")
        self.run_git(self.bare, "update-ref", "refs/heads/import/main", first)
        self.sched.import_project_code(self.pid, expected_commit=first, source_items=items)
        work = self.root / "work"
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(self.bare), str(work)], check=True)
        self.run_git(work, "checkout", "-q", "-b", "task", first)
        for name in self.repos:
            (work / name / "a.txt").write_text(f"{name}, changed", encoding="utf-8")
        self.run_git(work, "commit", "-q", "-a", "-m", "change")
        self.run_git(work, "push", "-q", "origin", "HEAD:refs/heads/edit")
        self.sched.fast_forward_integration(self.pid, self.run_git(work, "rev-parse", "HEAD"), "operator")
        with self.storage.transaction() as conn:
            conn.execute("INSERT INTO worker_nodes (node_id, last_seen_at, registration_json) VALUES ('checker', ?, '{}')",
                         (time.time(),))

        async def fetch_sources(_sched, project_id: str) -> list[dict]:
            return [{"source_id": item["source_id"], "folder": item["folder"], "tip": item["taken_commit"],
                     "taken_commit": item["taken_commit"], "moved": False, "error": None}
                    for item in self.sched.source_items(project_id)]

        patcher = patch.object(BrokerScheduler, "fetch_sources", fetch_sources, create=True)  # the sync's method
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def run_git(path: Path, *args: str) -> str:
        done = subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                              capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def refs(self) -> dict[str, str]:
        return {name: self.run_git(path, "for-each-ref") for name, path in self.repos.items()}

    def start(self, key: str) -> str:
        async def drive() -> str:
            delivery_id = (await self.sched.request_delivery(self.pid, key))["delivery_id"]
            await self.sched.advance_deliveries()
            return delivery_id

        return asyncio.run(drive())

    def finish(self, delivery_id: str, result: dict) -> dict:
        diag = self.storage.query_one("SELECT diag_id FROM project_deliveries WHERE delivery_id = ?", (delivery_id,))
        self.sched.record_diagnostic_result(diag_id=diag["diag_id"], result=result)
        asyncio.run(self.sched.advance_deliveries())
        return self.sched.get_delivery(self.pid, delivery_id)

    def test_nothing_is_delivered_without_a_required_command_that_ended_with_zero(self) -> None:
        before = self.refs()
        good = {"name": "all", "passed": True, "exit_code": 0}
        for number, result in enumerate((
            {"status": "PASSED", "checks": []}, {"status": "PASSED", "checks": [{**good, "exit_code": None}]},
            {"status": "PASSED", "checks": [{**good, "exit_code": 1}]}, {"status": "FAILED", "checks": [good]},
            {"status": "PASSED", "checks": [{**good, "name": "something else"}]},
        )):
            view = self.finish(self.start(f"k{number}"), result)
            self.assertEqual((view["status"], self.refs()), ("FAILED", before), result)
        self.assertEqual(self.finish(self.start("good"), {"status": "PASSED", "checks": [good]})["status"], "DELIVERED")

    def test_a_delivery_writes_no_branch_but_its_own(self) -> None:
        before = {name: self.run_git(path, "rev-parse", "trunk") for name, path in self.repos.items()}
        view = self.finish(self.start("k"), {"status": "PASSED", "checks": [{"name": "all", "passed": True, "exit_code": 0}]})
        self.assertEqual(view["status"], "DELIVERED")
        for name, path in self.repos.items():
            self.assertEqual(self.run_git(path, "for-each-ref", "--format=%(refname)").split(),
                             [f"refs/heads/{self.head}", "refs/heads/trunk"])
            self.assertEqual(self.run_git(path, "rev-parse", "trunk"), before[name])
            self.assertEqual(self.run_git(path, "status", "--porcelain"), "")

    def test_a_branch_of_that_name_which_is_not_ours_to_write_is_refused(self) -> None:
        web = self.repos["web"]

        def refused(key: str) -> None:
            before = self.refs()
            view = self.sched.get_delivery(self.pid, self.start(key))
            self.assertEqual((view["status"], self.refs()), ("FAILED", before), view)
            self.assertTrue(view["items"][1]["error"], view)

        self.run_git(web, "checkout", "-q", "-b", self.head)  # checked out
        refused("checked-out")
        self.run_git(web, "commit", "-q", "--allow-empty", "-m", "somebody's own")  # writing it would need force
        self.run_git(web, "checkout", "-q", "trunk")
        refused("force")
        self.run_git(web, "branch", "-q", "-D", self.head)
        self.run_git(web, "worktree", "add", "-q", "-b", self.head, str(self.root / "elsewhere"))  # in another worktree
        refused("worktree")
        self.run_git(web, "worktree", "remove", "--force", str(self.root / "elsewhere"))
        self.run_git(web, "branch", "-q", "-D", self.head)
        self.run_git(web, "branch", "other")
        self.run_git(web, "symbolic-ref", f"refs/heads/{self.head}", "refs/heads/other")  # another branch's second name
        refused("symbolic")
        self.run_git(web, "symbolic-ref", "-d", f"refs/heads/{self.head}")

        project = self.sched.get_project(self.pid)["config"]
        project["git"]["protected_branches"] = ["main", self.head]
        self.sched.register_project(project, seed_repo=False)
        refused("protected")

    def test_the_followed_branch_is_refused_whatever_its_name(self) -> None:
        for path in self.repos.values():
            self.run_git(path, "branch", self.head)
        with self.storage.transaction() as conn:
            conn.execute("UPDATE project_source_items SET branch = ? WHERE project_id = ?", (self.head, self.pid))
        before = self.refs()
        view = self.sched.get_delivery(self.pid, self.start("k"))
        self.assertEqual((view["status"], self.refs()), ("FAILED", before))
        self.assertTrue(all(self.head in item["error"] for item in view["items"]), view)
