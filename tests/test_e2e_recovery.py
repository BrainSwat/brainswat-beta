"""End-to-end recovery paths: a merge conflict healed by the planner, and a worker killed mid-task.

Both run over real localhost HTTP, the real Git Smart HTTP gateway and the worker's real git/harness, with the
planner driving only through the MCP tools, as the remote Claude does. Executors are mocks (no quota).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

import pytest
import uvicorn

from helpers import make_report, passing_result, sample_project_cfg, sample_task

from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_broker.scheduler import BrokerScheduler
from ma_broker.server import create_broker_app
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon

REPO_ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = "agent/integration"
LEASE_TTL_SEC = 30  # the schema minimum


async def _tool(mcp, name: str, args: dict) -> dict:
    res = await asyncio.wait_for(mcp.call_tool(name, args), timeout=30)
    return json.loads(res.content[0].text)


async def _await_event(mcp, project_id: str, cursor: int, event_type: str, *, task_id: str) -> tuple[dict, int]:
    """Wait the way the planner does: await_events with its cursor, until the event it must act on arrives."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        res = await _tool(mcp, "await_events", {"project_id": project_id, "after_event_seq": cursor, "timeout_sec": 2})
        cursor = int(res.get("last_event_seq", cursor))
        for ev in res.get("events", []):
            if ev.get("type") == event_type and ev.get("task_id") == task_id:  # compact view
                return ev, cursor
    raise AssertionError(f"planner never received {event_type} for {task_id}")


class _Broker:
    """A broker on a real ephemeral localhost port, plus the bare repo it serves."""

    def __init__(self, root: Path, project_id: str, **guardrails) -> None:
        self.project_id = project_id
        self.cfg = BrokerConfig(
            host="127.0.0.1",
            port=0,
            data_dir=root / "broker",
            worker_token_ref="literal:tok-worker",
            hmac_secret_ref="literal:hmac-sec",
            dashboard_token_ref="literal:tok-dash",
            allow_loopback_dev=True,
        )
        self.storage = BrokerStorage(self.cfg.db_path)
        self.sched = BrokerScheduler(self.storage, self.cfg)
        self.sched.register_project(sample_project_cfg(project_id, **guardrails))
        app = create_broker_app(self.cfg, storage=self.storage, scheduler=self.sched)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                break
            time.sleep(0.05)
        self.bare_repo = self.cfg.bare_repos_dir / f"{project_id}.git"

    def worker_config(self, node_id: str, local_root: Path) -> WorkerConfig:
        return WorkerConfig(
            node_id=node_id,
            broker_url=self.url,
            local_root=local_root,
            worker_token_ref="literal:tok-worker",
            hmac_secret_ref="literal:hmac-sec",
            allow_loopback_dev=True,
            heartbeat_interval_sec=1.0,
        )

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(self.bare_repo), *args], text=True).strip()

    def close(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)
        self.storage.close()


class _ConflictResolvingMock(MockAdapter):
    async def _perform_work(self, handle, is_followup=False):
        result = await super()._perform_work(handle, is_followup)
        if result.kind != "finished":
            return result

        worktree = handle.invocation.worktree_path
        git = ["git", "-C", str(worktree)]
        path = "shared_conflict.txt"
        if subprocess.check_output([*git, "ls-files", "--unmerged", "--", path]):
            integration = subprocess.check_output([*git, "show", f":2:{path}"])
            previous = subprocess.check_output([*git, "show", f":3:{path}"])
            (worktree / path).write_bytes(integration + previous)
            subprocess.run([*git, "add", "--", path], check=True)
        return result


@pytest.mark.slow
class MergeConflictRecoveryTest(unittest.TestCase):
    def test_conflict_is_reported_and_the_continuation_merges_both_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broker = _Broker(root, "conflict")
            try:
                asyncio.run(self._flow(broker, root))
            finally:
                broker.close()

    async def _flow(self, broker: _Broker, root: Path) -> None:
        daemon = WorkerDaemon(
            broker.worker_config("node-c", root / "worker"),
            adapters={"local-mock-1": _ConflictResolvingMock("local-mock-1")},
        )
        await daemon.register_node()
        mcp = create_mcp_server(BrokerBrainClient(broker_url=broker.url))
        pid = broker.project_id
        main_before = broker.git("rev-parse", "refs/heads/main")

        run_id = (await _tool(mcp, "create_or_update_run", {"project_id": pid, "goal": "Two edits to one file"}))["run_id"]
        # Two independent tasks from the same base, both rewriting shared_conflict.txt: the second merge must conflict.
        verify = f'"{sys.executable}" -c "open(\'shared_conflict.txt\').read()"'
        tasks = [
            sample_task(project_id=pid, run_id=run_id, task_id=tid, title=f"[MOCK_CONFLICT] edit {tid}", verify_cmd=verify)
            for tid in ("c-01", "c-02")
        ]
        for spec in tasks:
            spec["scope"] = {"paths": ["shared_conflict.txt"], "exclusive": False}
        result = await _tool(mcp, "submit_task_dag", {"project_id": pid, "run_id": run_id, "tasks": tasks})
        self.assertNotIn("scope_waits", result)

        reports = [w["report"] for w in await daemon.run_once()]
        self.assertCountEqual([r["task_id"] for r in reports], ["c-01", "c-02"])
        self.assertEqual(sorted(r["status"] for r in reports), ["SUCCESS", "SUCCESS"])
        previous_head = next(r["git"]["head_commit"] for r in reports if r["task_id"] == "c-02")

        first = await _tool(mcp, "accept_and_merge_task", {"project_id": pid, "task_id": "c-01", "review_summary": "ok"})
        self.assertTrue(first["merged"], first)
        head_after_c01 = broker.git("rev-parse", f"refs/heads/{INTEGRATION}")

        second = await _tool(mcp, "accept_and_merge_task", {"project_id": pid, "task_id": "c-02", "review_summary": "ok"})
        self.assertFalse(second["merged"], second)
        self.assertIn("shared_conflict.txt", second["conflict_files"])
        # The broker aborted the merge: integration is exactly c-01's merge, not a half-merged tree.
        self.assertEqual(broker.git("rev-parse", f"refs/heads/{INTEGRATION}"), head_after_c01)

        # The planner learns about it from await_events (an actionable event), with the conflicting files.
        ev, _ = await _await_event(mcp, pid, 0, "task.merge_conflict", task_id="c-02")
        self.assertIn("shared_conflict.txt", json.dumps(ev))

        continuation = await _tool(
            mcp,
            "reject_and_requeue_task",
            {"project_id": pid, "task_id": "c-02", "review_feedback": "Resolve the conflict and preserve both edits."},
        )
        self.assertEqual(continuation["status"], "QUEUED", continuation)

        wave2 = await daemon.run_once()
        self.assertEqual(len(wave2), 1)
        report = wave2[0]["report"]
        self.assertEqual(report["status"], "SUCCESS", report)
        self.assertEqual(report["attempt_no"], 2)
        self.assertEqual(report["git"]["base_commit"], head_after_c01)
        self.assertEqual(
            broker.git("show", "-s", "--format=%P", report["git"]["head_commit"]).split(),
            [head_after_c01, previous_head],
        )

        merged = await _tool(mcp, "accept_and_merge_task", {"project_id": pid, "task_id": "c-02", "review_summary": "ok"})
        self.assertTrue(merged["merged"], merged)
        content = broker.git("show", f"refs/heads/{INTEGRATION}:shared_conflict.txt")
        self.assertIn("c-01", content)
        self.assertIn("c-02", content)
        self.assertEqual(broker.git("rev-parse", "refs/heads/main"), main_before, "main must never be written")


SLOW_WORKER = textwrap.dedent(
    """\
    import asyncio, sys
    from pathlib import Path
    from ma_core.config import WorkerConfig
    from ma_worker.adapters.mock_adapter import MockAdapter
    from ma_worker.daemon import WorkerDaemon

    class StuckMock(MockAdapter):
        async def _perform_work(self, handle, is_followup=False):
            await asyncio.sleep(600)  # never finishes: the process gets killed mid-task

    broker_url, local_root = sys.argv[1], Path(sys.argv[2])
    cfg = WorkerConfig(
        node_id="node-a", broker_url=broker_url, local_root=local_root, worker_token_ref="literal:tok-worker",
        hmac_secret_ref="literal:hmac-sec", allow_loopback_dev=True, heartbeat_interval_sec=1.0,
    )
    daemon = WorkerDaemon(cfg, adapters={"shared-mock": StuckMock("shared-mock", max_concurrency=1)})

    async def main():
        await daemon.register_node()
        await daemon.run_once()

    asyncio.run(main())
    """
)


@pytest.mark.slow
class KilledWorkerRecoveryTest(unittest.TestCase):
    def test_killed_worker_lease_expires_and_another_node_finishes_the_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broker = _Broker(root, "lease", lease_ttl_sec=LEASE_TTL_SEC)
            script = root / "slow_worker.py"
            script.write_text(SLOW_WORKER, encoding="utf-8")
            log = root / "worker_a.log"
            proc = None
            try:
                with open(log, "w", encoding="utf-8") as fh:
                    proc = subprocess.Popen(
                        [sys.executable, str(script), broker.url, str(root / "node_a")],
                        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
                        stdout=fh,
                        stderr=subprocess.STDOUT,
                    )
                asyncio.run(self._flow(broker, root, proc))
            except BaseException:
                sys.stderr.write(f"\n--- node-a log ---\n{log.read_text(encoding='utf-8')[-3000:]}\n")
                raise
            finally:
                if proc and proc.poll() is None:
                    proc.kill()
                    proc.wait()
                broker.close()

    async def _flow(self, broker: _Broker, root: Path, proc: subprocess.Popen) -> None:
        mcp = create_mcp_server(BrokerBrainClient(broker_url=broker.url))
        pid = broker.project_id
        run_id = (await _tool(mcp, "create_or_update_run", {"project_id": pid, "goal": "Survive a dead worker"}))["run_id"]
        task = sample_task(
            project_id=pid,
            run_id=run_id,
            task_id="lease-01",
            title="Build adder",
            target_agent="shared-mock",
            verify_cmd=f'"{sys.executable}" -m pytest -q -p no:cacheprovider test_lease_01.py',
        )
        await _tool(mcp, "submit_task_dag", {"project_id": pid, "run_id": run_id, "tasks": [task]})

        # node-a (a separate process) leases the task and gets stuck executing it.
        deadline = time.monotonic() + 30
        lease = None
        while time.monotonic() < deadline and lease is None:
            lease = broker.storage.query_one(
                "SELECT * FROM leases WHERE task_id = 'lease-01' AND node_id = 'node-a' AND status = 'ACTIVE'"
            )
            await asyncio.sleep(0.2)
        self.assertIsNotNone(lease, "node-a never leased the task")
        self.assertIsNone(proc.poll(), "node-a should still be working")

        # The machine dies: no report, no more heartbeats.
        proc.kill()
        proc.wait()
        cursor = 0

        # Time passes beyond the lease TTL (the broker's own reaper loop does this on the wall clock).
        reaped = broker.sched.reap_expired_leases(now_ts=time.time() + LEASE_TTL_SEC + 5)
        self.assertEqual([r["task_id"] for r in reaped], ["lease-01"])
        self.assertEqual(reaped[0]["new_status"], "QUEUED")
        expired_lease = broker.storage.query_one("SELECT status FROM leases WHERE lease_id = ?", (lease["lease_id"],))
        self.assertEqual(expired_lease, {"status": "LEASE_EXPIRED"})

        events = broker.sched.list_events_since(project_id=pid)
        self.assertIn("task.environment_retry", [event["event_type"] for event in events])
        self.assertEqual(broker.sched.get_run(run_id)["consecutive_failures"], 0)

        # Another node offering the same executor picks up attempt 2 and finishes it.
        node_b = WorkerDaemon(
            broker.worker_config("node-b", root / "node_b"),
            adapters={"shared-mock": MockAdapter("shared-mock", max_concurrency=1)},
        )
        await node_b.register_node()
        self.assertEqual(await node_b.run_once(), [], "the replacement observes the environment back-off")
        with broker.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET not_before = ? WHERE task_id = 'lease-01'", (time.time() - 1,))
        wave = await node_b.run_once()
        self.assertEqual(len(wave), 1)
        report = wave[0]["report"]
        self.assertEqual(report["status"], "SUCCESS", report)
        self.assertEqual(report["attempt_no"], 2)

        await _await_event(mcp, pid, cursor, "task.submitted", task_id="lease-01")
        merged = await _tool(mcp, "accept_and_merge_task", {"project_id": pid, "task_id": "lease-01", "review_summary": "ok"})
        self.assertTrue(merged["merged"], merged)
        self.assertIn("lease_01_impl.py", broker.git("ls-tree", "--name-only", f"refs/heads/{INTEGRATION}"))

        attempts = broker.storage.query_all("SELECT attempt_no, status FROM attempts WHERE task_id = 'lease-01' ORDER BY attempt_no")
        self.assertEqual(attempts[0], {"attempt_no": 1, "status": "FAILED_ENVIRONMENT"})


class CancelledAttemptRecoveryTest(unittest.TestCase):
    def test_automatic_failure_retries_exclude_the_cancelled_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broker = _Broker(root, "cancel-budget", max_retries_per_task=3, max_consecutive_failures=4)
            try:
                asyncio.run(self._flow(broker, root))
            finally:
                broker.close()

    async def _flow(self, broker: _Broker, root: Path) -> None:
        mcp = create_mcp_server(BrokerBrainClient(broker_url=broker.url))
        daemon = WorkerDaemon(
            broker.worker_config("node-cancel", root / "worker"),
            adapters={"local-mock-1": MockAdapter("local-mock-1")},
        )
        await daemon.register_node()
        pid = broker.project_id
        run = await _tool(mcp, "create_or_update_run", {"project_id": pid, "goal": "Retry after cancellation"})
        run_id = run["run_id"]
        task_id = "cancel-01"
        task = sample_task(project_id=pid, run_id=run_id, task_id=task_id, title="Retry after cancellation")
        await _tool(mcp, "submit_task_dag", {"project_id": pid, "run_id": run_id, "tasks": [task]})

        (first,) = broker.sched.claim_tasks(node_id="node-cancel", executor_ids=["local-mock-1"], max_items=1)
        self.assertEqual(first["attempt_no"], 1)
        task_args = {"project_id": pid, "task_id": task_id}
        self.assertTrue((await _tool(mcp, "cancel_task", task_args))["cancelled"])
        self.assertEqual((await _tool(mcp, "retry_task", task_args))["new_attempt_no"], 2)

        failing = {**passing_result(), "passed": False, "exit_code": 1, "output_tail": "1 failed"}
        for attempt_no, expected_status, next_attempt in (
            (2, "QUEUED", 3), (3, "QUEUED", 4), (4, "FAILED_EXHAUSTED", 4),
        ):
            (claim,) = broker.sched.claim_tasks(node_id="node-cancel", executor_ids=["local-mock-1"], max_items=1)
            self.assertEqual(claim["attempt_no"], attempt_no)
            report = make_report(
                claim, idempotency_key=f"failed-{attempt_no}", status="FAILED_VERIFICATION", verification_results=[failing],
            )
            report["git"]["pushed"] = False
            result = await daemon._submit_report_with_spool(report)
            self.assertEqual(
                (result.get("task_status"), result.get("next_attempt_no")), (expected_status, next_attempt), result,
            )

        self.assertEqual(broker.sched.get_run(run_id)["total_attempts"], 4)


if __name__ == "__main__":
    unittest.main()
