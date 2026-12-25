"""F38 ①: Worker heartbeats carry a progress summary; the Broker stores it and flags stalled executors."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from helpers import mock_executor, sample_project_cfg, sample_task

from ma_brain.handoff_policy import build_compact_snapshot
from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.progress import progress_view, sanitize_progress
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.schemas import validate_payload
from ma_core.serve import create_unified_app
from ma_worker.adapters.base import ExecutionEvent, ExecutionHandle, ExecutionInvocation
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.progress import ExecutionProgress, workspace_diff_stats

PID = "f38"
WORKER = "local-mock-1"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
    ).stdout


class WorkspaceDiffStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "t@example.invalid")
        _git(self.repo, "config", "user.name", "t")
        (self.repo / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
        (self.repo / "gone.txt").write_text("x\ny\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "base")
        self.base = _git(self.repo, "rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_counts_tracked_and_untracked_changes_without_touching_the_index(self) -> None:
        (self.repo / "a.txt").write_text("one\nTWO\nthree\nfour\n", encoding="utf-8")  # +2 -1
        (self.repo / "gone.txt").unlink()  # -2
        (self.repo / "new.py").write_text("print(1)\nprint(2)\nprint(3)", encoding="utf-8")  # untracked, 3 lines
        (self.repo / "blob.bin").write_bytes(b"\0\1\2")  # untracked binary: a file, no lines
        (self.repo / "ignored").mkdir()
        (self.repo / "ignored" / "x.txt").write_text("skip\n", encoding="utf-8")
        index = self.repo / ".git" / "index"
        before = (index.read_bytes(), index.stat().st_mtime_ns, _git(self.repo, "diff", "--cached", "--name-only"))

        stats = workspace_diff_stats(self.repo, self.base)

        self.assertEqual(stats, {"files_changed": 4, "additions": 5, "deletions": 3})
        after = (index.read_bytes(), index.stat().st_mtime_ns, _git(self.repo, "diff", "--cached", "--name-only"))
        self.assertEqual(before, after, "the index must stay untouched")
        self.assertIn("new.py", _git(self.repo, "ls-files", "--others", "--exclude-standard"))

    def test_progress_caches_stats_and_omits_them_on_git_failure(self) -> None:
        now = [1000.0]
        tracker = ExecutionProgress(self.repo, self.base, clock=lambda: now[0])
        first = asyncio.run(tracker.snapshot())
        self.assertEqual(first["files_changed"], 0)
        self.assertNotIn("last_output_at", first, "no executor output yet")
        self.assertNotIn("last_action", first)

        (self.repo / "new.txt").write_text("hi\n", encoding="utf-8")
        now[0] += 30
        self.assertEqual(asyncio.run(tracker.snapshot())["files_changed"], 0, "cached within 60 s")
        now[0] += 31
        self.assertEqual(asyncio.run(tracker.snapshot())["files_changed"], 1)

        broken = ExecutionProgress(self.repo, "not-a-commit")
        snap = asyncio.run(broken.snapshot())
        self.assertEqual(set(snap), {"started_at"})

    def test_note_event_summarises_and_keeps_last_output_when_idle(self) -> None:
        tracker = ExecutionProgress(self.repo, self.base)
        tracker.note_event("  running\n  pytest   tests/x.py " + "y" * 300)
        self.assertTrue(tracker.last_action.startswith("running pytest tests/x.py y"))
        self.assertEqual(len(tracker.last_action), 160)
        stamp = tracker.last_output_at
        self.assertIsNotNone(stamp)
        tracker.note_event("")  # output with no message still counts as output but keeps the last action
        self.assertTrue(tracker.last_action.startswith("running"))
        snap1 = asyncio.run(tracker.snapshot())
        snap2 = asyncio.run(tracker.snapshot())
        self.assertEqual(snap1["last_output_at"], snap2["last_output_at"], "idle heartbeats keep last_output_at")
        self.assertNotIn("fix_round", snap2, "its checks have not sent it back")
        tracker.fix_round = 1
        self.assertEqual(asyncio.run(tracker.snapshot())["fix_round"], 1)


class WorkerHeartbeatPayloadTests(unittest.TestCase):
    def test_executing_heartbeats_carry_progress_and_events_update_it(self) -> None:
        sent: list[dict] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/heartbeat"):
                sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = WorkerConfig(
                node_id="node-a", broker_url="http://broker.test", local_root=root,
                worker_token_ref="literal:tok", hmac_secret_ref="literal:hmac", allow_loopback_dev=True,
            )
            adapter = MockAdapter("mock-1")
            daemon = WorkerDaemon(cfg, adapters={"mock-1": adapter}, transport=httpx.MockTransport(respond))

            asyncio.run(daemon._send_heartbeat("t1", "l", "EXECUTING_AGENT"))
            self.assertNotIn("progress", sent[-1], "no execution tracked: plain heartbeat")

            tracker = ExecutionProgress(root, "HEAD", started_at="2026-12-08T00:00:00Z")
            daemon._progress["t1"] = tracker

            class Events(MockAdapter):
                async def stream_events(self, handle):  # type: ignore[override]
                    yield ExecutionEvent(kind="progress", message="editing src/x.py")

            inv = ExecutionInvocation(
                task_id="t1", attempt_no=1, lease_id="l", worktree_path=root, prompt_file=root / "p.md",
                output_summary_path=root / "s.json", artifact_dir=root / "art",
            )
            handle = ExecutionHandle(execution_id="t1", agent_id="mock-1", invocation=inv)
            asyncio.run(daemon._consume_adapter_events(Events("mock-1"), handle, "t1", "l"))
            progress = sent[-1]["progress"]
            self.assertEqual(progress["started_at"], "2026-12-08T00:00:00Z")
            self.assertEqual(progress["last_action"], "editing src/x.py")
            self.assertIn("last_output_at", progress)
            self.assertNotIn("files_changed", progress, "not a git repo: counts omitted")

            asyncio.run(daemon._send_heartbeat("t1", "l", "VERIFYING", "Running Verification Harness"))
            self.assertNotIn("progress", sent[-1], "only the executing stage carries progress")


class BrokerProgressTests(unittest.TestCase):
    guardrails: dict = {"stall_warn_sec": 300}

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        cfg = BrokerConfig(data_dir=Path(self._tmp.name) / "broker", allow_loopback_dev=True)
        self.storage = BrokerStorage(cfg.db_path)
        self.sched = BrokerScheduler(self.storage, cfg)
        self.sched.register_project(sample_project_cfg(PID, **self.guardrails))
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="progress")["run_id"]
        self.sched.register_worker({
            "schema_version": "1.0", "node_id": "node-1", "host_os": "linux",
            "reported_at": utc_now_iso(), "executors": [mock_executor()],
        })
        self.sched.submit_task_dag(
            project_id=PID, run_id=self.run_id,
            tasks=[sample_task(project_id=PID, run_id=self.run_id, task_id=t, title=f"Task {t}") for t in ("t1", "t2")],
        )
        self.c1, self.c2 = self.sched.claim_tasks(node_id="node-1", executor_ids=[WORKER], max_items=2)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def snapshot_task(self, task_id: str) -> dict:
        snap = self.sched.get_project_snapshot(PID)
        return next(t for t in snap["tasks_summary"] if t["task_id"] == task_id)

    def test_stores_latest_progress_and_flags_stall_from_guardrail(self) -> None:
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        progress = {
            "started_at": _iso(now - timedelta(minutes=20)),
            "files_changed": 3, "additions": 40, "deletions": 2,
            "last_action": "running tests",
            "last_output_at": _iso(now - timedelta(seconds=200)),
        }
        self.sched.heartbeat_task(task_id="t1", lease_id=self.c1["lease_id"], progress=progress)
        self.sched.heartbeat_task(task_id="t2", lease_id=self.c2["lease_id"])  # an older Worker

        with patch("ma_broker.scheduling.progress.time.time", return_value=now.timestamp()):
            t1 = self.snapshot_task("t1")
            t2 = self.snapshot_task("t2")
            overview = self.sched.get_project_runs_overview(PID)
        self.assertEqual(t1["progress"], {**progress, "idle_sec": 200, "stalled": False})
        self.assertNotIn("progress", t2, "no progress sent: the field is absent, not defaulted")
        (run,) = overview["runs"]
        by_id = {t["task_id"]: t for t in run["tasks"]}
        self.assertEqual(by_id["t1"]["progress"]["idle_sec"], 200)
        self.assertNotIn("progress", by_id["t2"])

        later = now + timedelta(seconds=101)
        view = self.sched.active_task_progress(task_id="t1", now_ts=later.timestamp())["t1"]
        self.assertEqual((view["idle_sec"], view["stalled"]), (301, True))

        # A legacy heartbeat after a progress one keeps the stored progress.
        self.sched.heartbeat_task(task_id="t1", lease_id=self.c1["lease_id"], message="still here")
        self.assertEqual(self.sched.active_task_progress(task_id="t1")["t1"]["files_changed"], 3)

    def test_default_threshold_and_started_at_fallback(self) -> None:
        start = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        view = progress_view(json.dumps({"started_at": _iso(start)}), 600, now_ts=start.timestamp() + 601)
        self.assertEqual((view["idle_sec"], view["stalled"]), (601, True))
        self.assertIsNone(progress_view(None, 600))
        for stage in ("VERIFYING", "SUBMITTED"):
            view = progress_view(
                json.dumps({"started_at": _iso(start), "files_changed": 4}), 600,
                now_ts=start.timestamp() + 601, stage=stage,
            )
            self.assertEqual(view, {"started_at": _iso(start), "files_changed": 4}, stage)
        executing = progress_view(
            json.dumps({"started_at": _iso(start)}), 600, now_ts=start.timestamp() + 601, stage="EXECUTING_AGENT",
        )
        self.assertTrue(executing["stalled"])

        cfg = sample_project_cfg("f38-default")
        self.sched.register_project(cfg)
        run_id = self.sched.create_or_update_run(project_id="f38-default", goal="d")["run_id"]
        self.sched.submit_task_dag(
            project_id="f38-default", run_id=run_id,
            tasks=[sample_task(project_id="f38-default", run_id=run_id, task_id="d1", title="Task d1")],
        )
        (claim,) = self.sched.claim_tasks(node_id="node-1", executor_ids=[WORKER], max_items=1)
        self.sched.heartbeat_task(
            task_id="d1", lease_id=claim["lease_id"], progress={"last_output_at": _iso(start)},
        )
        for elapsed, stalled in ((600, False), (601, True)):
            view = self.sched.active_task_progress(task_id="d1", now_ts=start.timestamp() + elapsed)["d1"]
            self.assertEqual(view["stalled"], stalled)

    def test_sanitises_types_lengths_and_unknown_fields(self) -> None:
        self.sched.heartbeat_task(task_id="t1", lease_id=self.c1["lease_id"], progress={
            "started_at": "not a time",
            "files_changed": "3", "additions": True, "deletions": -1, "fix_round": 2,
            "last_action": "x" * 1000,
            "last_output_at": utc_now_iso(),
            "transcript": "full log that must not be stored",
        })
        stored = json.loads(self.storage.query_one(
            "SELECT progress_json FROM leases WHERE lease_id = ?", (self.c1["lease_id"],),
        )["progress_json"])
        self.assertEqual(set(stored), {"last_action", "last_output_at", "fix_round"})
        self.assertEqual(len(stored["last_action"]), 160)
        self.assertIsNone(sanitize_progress("junk"))
        self.assertIsNone(sanitize_progress({"unknown": 1}))

    def test_progress_disappears_once_the_task_leaves_execution(self) -> None:
        self.sched.heartbeat_task(task_id="t1", lease_id=self.c1["lease_id"], progress={"files_changed": 1})
        self.assertIn("progress", self.snapshot_task("t1"))
        self.sched.cancel_task(project_id=PID, task_id="t1")
        self.assertNotIn("progress", self.snapshot_task("t1"))

    def test_brain_compact_snapshot_does_not_carry_progress(self) -> None:
        self.sched.heartbeat_task(
            task_id="t1", lease_id=self.c1["lease_id"], progress={"last_action": "busy", "files_changed": 2},
        )
        compact = build_compact_snapshot(self.sched.get_project_snapshot(PID))
        self.assertNotIn("progress", json.dumps(compact))

    def test_heartbeats_with_progress_add_no_events(self) -> None:
        before = len(self.sched.list_events_since(project_id=PID))
        for _ in range(5):
            self.sched.heartbeat_task(task_id="t1", lease_id=self.c1["lease_id"], progress={"files_changed": 1})
        self.assertEqual(len(self.sched.list_events_since(project_id=PID)), before)

    def test_startup_adds_the_progress_column_to_an_existing_database(self) -> None:
        db_path = self.storage.db_path
        self.storage.close()
        conn = sqlite3.connect(str(db_path))
        conn.execute("ALTER TABLE leases DROP COLUMN progress_json")
        conn.commit()
        conn.close()
        self.storage = BrokerStorage(db_path)
        self.sched = BrokerScheduler(self.storage, self.sched.config)
        self.sched.heartbeat_task(task_id="t1", lease_id=self.c1["lease_id"], progress={"files_changed": 7})
        self.assertEqual(self.sched.active_task_progress(task_id="t1")["t1"]["files_changed"], 7)


class LiveTaskDetailProgressTests(unittest.TestCase):
    def test_live_task_detail_exposes_progress_for_running_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_unified_app(
                BrokerConfig(data_dir=Path(tmp) / "serve", network_mode="local"),
                auto_seed_project=False,
                start_local_worker=False,
            )
            try:
                sched = app.state.scheduler
                sched.register_project(sample_project_cfg(PID))
                run_id = sched.create_or_update_run(project_id=PID, goal="detail")["run_id"]
                sched.register_worker({
                    "schema_version": "1.0", "node_id": "node-1", "host_os": "linux",
                    "reported_at": utc_now_iso(), "executors": [mock_executor()],
                })
                sched.submit_task_dag(
                    project_id=PID, run_id=run_id,
                    tasks=[sample_task(project_id=PID, run_id=run_id, task_id=t, title=f"Task {t}") for t in ("t1", "t2")],
                )
                c1, c2 = sched.claim_tasks(node_id="node-1", executor_ids=[WORKER], max_items=2)
                sched.heartbeat_task(task_id="t1", lease_id=c1["lease_id"], progress={
                    "last_output_at": utc_now_iso(), "files_changed": 2,
                })
                sched.heartbeat_task(task_id="t2", lease_id=c2["lease_id"])

                async def fetch(task_id: str) -> dict:
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                        resp = await client.get(f"/api/live/tasks/{task_id}")
                        self.assertEqual(resp.status_code, 200)
                        return resp.json()["task"]

                t1 = asyncio.run(fetch("t1"))
                self.assertEqual(t1["progress"]["files_changed"], 2)
                self.assertFalse(t1["progress"]["stalled"])
                self.assertLess(t1["progress"]["idle_sec"], 60)
                self.assertNotIn("progress", asyncio.run(fetch("t2")))
            finally:
                app.state.storage.close()


class ProjectConfigTests(unittest.TestCase):
    def test_template_and_schema_carry_stall_warn_sec(self) -> None:
        template_path = Path(__file__).resolve().parents[1] / "src" / "ma_core" / "project_template.json"
        template = json.loads(template_path.read_text(encoding="utf-8"))
        self.assertEqual(template["guardrails"]["stall_warn_sec"], 600)
        validate_payload("project.schema.json", template)
        schema_path = template_path.parent / "schemas" / "project.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(schema["properties"]["guardrails"]["properties"]["stall_warn_sec"]["default"], 600)


if __name__ == "__main__":
    unittest.main()
