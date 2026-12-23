"""B79: a Worker-side exception becomes a failure report, and a repeat stops auto-requeue.
B74: heartbeats keep the lease alive while a slow worktree preparation runs."""

from __future__ import annotations

import asyncio
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from helpers import make_report, sample_project_cfg, sample_task

from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.recovery import worker_exception_signature
from ma_broker.server import create_broker_app
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon, worker_exception_summary

PID = "b79"
WORKER = "local-mock-1"


def _decode_git_output(output: bytes | None) -> str:
    # Stands in for B78: git output decoded to None, then used as text.
    return output.splitlines()  # type: ignore[union-attr]


class _BrokerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        cfg = BrokerConfig(data_dir=Path(self._tmp.name) / "broker", allow_loopback_dev=True)
        self.storage = BrokerStorage(cfg.db_path)
        self.sched = BrokerScheduler(self.storage, cfg)
        self.sched.register_project(sample_project_cfg(PID))
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="b79")["run_id"]

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def submit(self, task_id: str = "t1") -> None:
        spec = sample_task(project_id=PID, run_id=self.run_id, task_id=task_id, title=f"Task {task_id}")
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[spec])

    def make_claimable(self, task_id: str = "t1") -> None:
        # Environment retries back off; the test does not wait for it.
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET not_before = NULL WHERE task_id = ?", (task_id,))

    def claim(self) -> dict:
        (claim,) = self.sched.claim_tasks(node_id="node-1", executor_ids=[WORKER], max_items=1)
        return claim

    def task(self, task_id: str = "t1") -> dict:
        row = self.storage.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        assert row is not None
        return row

    def events(self, event_type: str) -> list[dict]:
        rows = self.storage.query_all(
            "SELECT event_json FROM events WHERE task_id = 't1' AND event_type = ? ORDER BY seq", (event_type,),
        )
        return [self.storage.loads(row["event_json"]) for row in rows]


class WorkerExceptionReportTests(_BrokerCase):
    def setUp(self) -> None:
        super().setUp()
        paired = self.sched.pair_worker_node(
            pairing_token=self.sched.create_pairing_token(label="b79")["pairing_token"], node_id="node-1",
        )
        self.sched.upsert_node_executor("node-1", {"agent_id": WORKER, "executor_type": "mock"})
        app = create_broker_app(self.sched.config, storage=self.storage, scheduler=self.sched)
        self.daemon = WorkerDaemon(
            WorkerConfig(
                node_id="node-1", broker_url="http://localhost", local_root=Path(self._tmp.name) / "worker",
                worker_token_ref=f"literal:{paired['worker_token']}", hmac_secret_ref=f"literal:{paired['hmac_secret']}",
            ),
            adapters={WORKER: MockAdapter(WORKER)}, transport=httpx.ASGITransport(app=app),
        )

    def run_failing_attempt(self, error: Exception | None = None) -> dict:
        (claim,) = asyncio.run(self.daemon.claim_available_tasks())

        async def explode(_claim, _adapter):
            if error is not None:
                raise error
            _decode_git_output(None)

        with (
            patch.object(self.daemon, "_execute_claimed_task", side_effect=explode),
            patch.object(self.daemon, "_queue_account_probe"),
        ):
            return asyncio.run(self.daemon.process_claimed_task(claim))

    def test_exception_while_processing_is_reported_with_a_short_summary(self) -> None:
        self.submit()
        result = self.run_failing_attempt()
        report = result["report"]
        self.assertEqual(report["status"], "FAILED_ENVIRONMENT")
        self.assertTrue(report["summary"].startswith(
            "Worker exception [AttributeError at test_b79_b74_worker.py:_decode_git_output]: "
        ), report["summary"])
        self.assertIn("splitlines", report["summary"])
        self.assertNotIn("Traceback", report["summary"])
        self.assertLessEqual(len(report["summary"]), 300)
        self.assertEqual(report["blockers"], [report["summary"]])
        # The Broker heard at once and retried it as an environment failure; nothing was lost silently.
        self.assertEqual(result["broker_response"]["task_status"], "QUEUED")
        task = self.task()
        self.assertEqual((task["status"], task["attempt_no"], task["environment_retries"]), ("QUEUED", 2, 1))
        attempt = self.storage.query_one("SELECT status FROM attempts WHERE task_id = 't1' AND attempt_no = 1")
        self.assertEqual(attempt["status"], "FAILED_ENVIRONMENT")
        self.assertEqual(self.daemon._active_lease_ids, set())
        self.assertEqual(self.daemon._reported_leases, set())
        self.assertEqual(list(self.daemon.config.spool_dir.glob("report-*.json")), [])

    def test_same_exception_twice_stops_auto_requeue_and_reaches_the_brain(self) -> None:
        self.submit()
        self.run_failing_attempt()
        self.make_claimable()
        result = self.run_failing_attempt()
        self.assertEqual(result["broker_response"]["task_status"], "NEEDS_DECISION")
        task = self.task()
        self.assertEqual((task["status"], task["attempt_no"]), ("NEEDS_DECISION", 2))
        self.assertIsNone(task["current_lease_id"])
        (event,) = self.events("task.needs_decision")
        self.assertIn("AttributeError at test_b79_b74_worker.py:_decode_git_output", event["summary"])
        # Nothing is claimable until the Brain decides.
        self.make_claimable()
        self.assertEqual(asyncio.run(self.daemon.claim_available_tasks()), [])

    def test_long_multiline_message_is_collapsed_and_capped(self) -> None:
        self.submit()
        report = self.run_failing_attempt(RuntimeError("line one\n" + "x" * 2000))["report"]
        self.assertLessEqual(len(report["summary"]), 300)
        self.assertNotIn("\n", report["summary"])
        self.assertTrue(report["summary"].endswith("..."))
        self.assertEqual(worker_exception_signature(report), "RuntimeError at test_b79_b74_worker.py:explode")

    def test_exception_after_the_report_was_sent_does_not_report_twice(self) -> None:
        self.submit()
        (claim,) = asyncio.run(self.daemon.claim_available_tasks())

        async def report_then_explode(claim_item, _adapter):
            await self.daemon._submit_report_with_spool(make_report(claim_item, idempotency_key="k1"))
            raise OSError("cleanup failed")

        with (
            patch.object(self.daemon, "_execute_claimed_task", side_effect=report_then_explode),
            patch.object(self.daemon, "_queue_account_probe"),
            patch.object(self.daemon, "_report_worker_exception") as fallback,
        ):
            result = asyncio.run(self.daemon.process_claimed_task(claim))
        fallback.assert_not_called()
        self.assertIsNone(result["report"])
        self.assertEqual(self.task()["status"], "IN_REVIEW")

    def test_unreportable_claim_does_not_raise(self) -> None:
        claim = {"lease_id": "lease-x", "attempt_no": 1, "task_spec": {"task_id": "tx", "target_agent": WORKER}}

        async def explode(_claim):
            raise ValueError("boom")

        with patch.object(self.daemon, "_process_claimed_task", side_effect=explode):
            result = asyncio.run(self.daemon.process_claimed_task(claim))
        self.assertIsNone(result["report"])
        self.assertIn("ValueError", result["error"])


class RepeatedWorkerExceptionBrokerTests(_BrokerCase):
    def fail(self, summary: str, key: str) -> dict:
        claim = self.claim()
        return self.sched.submit_report(make_report(
            claim, idempotency_key=key, status="FAILED_ENVIRONMENT", summary=summary, verification_results=[],
        ))

    def test_repeat_signature_goes_to_needs_decision_and_the_brain_can_send_it_back(self) -> None:
        self.submit()
        first = self.fail("Worker exception [KeyError at daemon.py:_run]: 'x'", "k1")
        self.assertEqual(first["task_status"], "QUEUED")
        self.make_claimable()
        second = self.fail("Worker exception [KeyError at daemon.py:_run]: 'y'", "k2")
        self.assertEqual(second["task_status"], "NEEDS_DECISION")
        self.assertEqual(self.task()["status"], "NEEDS_DECISION")
        (event,) = self.events("task.needs_decision")
        self.assertEqual(event["severity"], "WARN")
        # Still bounded and recoverable: the Brain sends it back (or cancels it).
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="Worker fixed, try again")
        self.assertEqual(self.task()["status"], "QUEUED")

    def test_different_signatures_and_plain_environment_failures_keep_retrying(self) -> None:
        self.submit()
        self.assertEqual(self.fail("Worker exception [KeyError at daemon.py:_run]: 'x'", "k1")["task_status"], "QUEUED")
        self.make_claimable()
        self.assertEqual(self.fail("Worker exception [OSError at worktree_manager.py:_git]: x", "k2")["task_status"], "QUEUED")
        self.make_claimable()
        self.assertEqual(self.fail("Executor CLI not logged in", "k3")["task_status"], "QUEUED")
        self.assertTrue(self.sched.resume_node_executor("node-1", WORKER)["resumed"])
        self.make_claimable()
        self.assertEqual(self.fail("Executor CLI not logged in", "k4")["task_status"], "QUEUED")
        self.assertEqual(self.events("task.needs_decision"), [])

    def test_signature_only_counts_for_environment_failures(self) -> None:
        summary = "Worker exception [KeyError at daemon.py:_run]: 'x'"
        self.assertEqual(worker_exception_signature({"status": "FAILED_ENVIRONMENT", "summary": summary}),
                         "KeyError at daemon.py:_run")
        self.assertIsNone(worker_exception_signature({"status": "FAILED_EXECUTOR", "summary": summary}))
        self.assertIsNone(worker_exception_signature(None))

    def test_worker_summary_round_trips_to_the_broker_signature(self) -> None:
        try:
            _decode_git_output(None)
        except AttributeError as exc:
            summary = worker_exception_summary(exc)
        self.assertEqual(
            worker_exception_signature({"status": "FAILED_ENVIRONMENT", "summary": summary}),
            "AttributeError at test_b79_b74_worker.py:_decode_git_output",
        )


class PrepareHeartbeatTests(unittest.TestCase):
    """B74: blocking git work in preparation must not stop the lease heartbeats."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.daemon = WorkerDaemon(
            WorkerConfig(node_id="node-1", local_root=Path(self._tmp.name) / "worker", heartbeat_interval_sec=0.05),
            adapters={WORKER: MockAdapter(WORKER)},
        )
        self.claim = {
            "lease_id": "lease-1", "attempt_no": 1, "branch": "agent/b79/t1/a1", "git_remote_path": "/git/b79.git",
            "task_spec": {
                "task_id": "t1", "project_id": PID, "target_agent": WORKER, "sandbox_mode": "workspace-write",
                "base_commit": "0" * 40,
            },
        }
        self.beats: list[tuple[float, str, str]] = []

        async def record(task_id, lease_id, stage, message=""):
            self.beats.append((time.monotonic(), stage, message))

        self.record = record

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_heartbeats_continue_during_a_slow_blocking_prepare(self) -> None:
        threads: list[threading.Thread] = []
        started = threading.Event()
        third_beat = threading.Event()
        count = 0

        async def record(task_id, lease_id, stage, message=""):
            nonlocal count
            if started.is_set() and stage == "PREPARING_WORKTREE":
                count += 1
                if count == 3:
                    third_beat.set()
            await self.record(task_id, lease_id, stage, message)

        def slow_prepare(**kwargs):
            threads.append(threading.current_thread())
            started.set()
            self.assertTrue(third_beat.wait(timeout=30), "timed out waiting for three PREPARING_WORKTREE heartbeats")
            return Path(self._tmp.name) / "wt", "agent/b79/t1/a1"

        async def prepare():
            prepared = await self.daemon._prepare_workspace(self.claim, 1)
            beats_after_return = len(self.beats)
            await asyncio.sleep(0.2)
            self.assertEqual(len(self.beats), beats_after_return, "heartbeats stop once preparation ends")
            return prepared

        with (
            patch.object(self.daemon.worktree_mgr, "prepare_worktree", side_effect=slow_prepare),
            patch.object(self.daemon, "_send_heartbeat", side_effect=record),
        ):
            prepared = asyncio.run(prepare())
        self.assertEqual(prepared.branch, "agent/b79/t1/a1")
        self.assertIsNot(threads[0], threading.main_thread(), "git work must run off the event loop")
        self.assertGreaterEqual(count, 3, self.beats)

    def test_concurrent_prepares_of_one_project_do_not_overlap(self) -> None:
        # They share the project's repository cache; parallel git runs collide on its lock files.
        active, overlaps = [0], []
        guard = threading.Lock()

        def prepare(**kwargs):
            with guard:
                active[0] += 1
                overlaps.append(active[0])
            time.sleep(0.1)
            with guard:
                active[0] -= 1
            return Path(self._tmp.name) / kwargs["task_id"], f"agent/b79/{kwargs['task_id']}/a1"

        other = {**self.claim, "lease_id": "lease-2", "task_spec": {**self.claim["task_spec"], "task_id": "t2"}}

        async def scenario() -> None:
            await asyncio.gather(
                self.daemon._prepare_workspace(self.claim, 1), self.daemon._prepare_workspace(other, 1),
            )

        with (
            patch.object(self.daemon.worktree_mgr, "prepare_worktree", side_effect=prepare),
            patch.object(self.daemon, "_send_heartbeat", side_effect=self.record),
        ):
            asyncio.run(scenario())
        self.assertEqual(overlaps, [1, 1])
        self.assertGreaterEqual(len([b for b in self.beats if b[2] == ""]), 2, "the waiting task keeps its lease")

    def test_heartbeats_continue_during_a_slow_blocking_push(self) -> None:
        """B130: a push over a slow link ran on the event loop; the lease expired and the attempt was lost."""
        from types import SimpleNamespace

        from ma_git.worktree_manager import HygieneResult
        from ma_worker.workspace_git import PreparedWorktree

        threads: list[threading.Thread] = []
        started, third_beat = threading.Event(), threading.Event()
        count = 0

        async def record(task_id, lease_id, stage, message=""):
            nonlocal count
            if started.is_set() and stage == "PUSHING":
                count += 1
                if count == 3:
                    third_beat.set()
            await self.record(task_id, lease_id, stage, message)

        def slow_push(**kwargs):
            threads.append(threading.current_thread())
            started.set()
            self.assertTrue(third_beat.wait(timeout=30), "timed out waiting for three PUSHING heartbeats")
            raise RuntimeError("stop after the push")  # the rest of the deliverable is not under test

        claim = {**self.claim, "task_spec": {**self.claim["task_spec"], "run_id": "r1", "title": "t"}}
        worktree = PreparedWorktree(Path(self._tmp.name) / "wt", "agent/b79/t1/a1", {})
        execution = SimpleNamespace(
            executor_stopped=True, failed_status=None,
            hygiene=HygieneResult(path_policy_passed=True, path_violations=[], secret_scan_passed=True,
                                  secret_findings_count=0, diff_size_passed=True),
        )
        with (
            patch.object(self.daemon.workspace, "merge_failure", return_value=None),
            patch.object(self.daemon.worktree_mgr, "commit_and_push", side_effect=slow_push),
            patch.object(self.daemon, "_send_heartbeat", side_effect=record),
        ):
            with self.assertRaisesRegex(RuntimeError, "stop after the push"):
                asyncio.run(self.daemon._collect_and_publish_deliverable(
                    claim, 1, worktree, Path(self._tmp.name), "2026-01-01T00:00:00Z", execution,
                ))
            beats_after_return = len(self.beats)
            asyncio.run(asyncio.sleep(0.2))
        self.assertIsNot(threads[0], threading.main_thread(), "the push must run off the event loop")
        self.assertEqual(len(self.beats), beats_after_return, "heartbeats stop once the push ends")

    def test_heartbeat_loop_stops_when_prepare_fails(self) -> None:
        def broken_prepare(**kwargs):
            time.sleep(0.15)
            raise RuntimeError("clone failed")

        async def scenario() -> int:
            with self.assertRaises(RuntimeError):
                await self.daemon._prepare_workspace(self.claim, 1)
            count = len(self.beats)
            await asyncio.sleep(0.2)
            return count

        with (
            patch.object(self.daemon.worktree_mgr, "prepare_worktree", side_effect=broken_prepare),
            patch.object(self.daemon, "_send_heartbeat", side_effect=self.record),
        ):
            count = asyncio.run(scenario())
        self.assertGreaterEqual(count, 2)
        self.assertEqual(len(self.beats), count)


if __name__ == "__main__":
    unittest.main()
