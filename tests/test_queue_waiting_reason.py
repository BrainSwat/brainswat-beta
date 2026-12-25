"""Tests for B55: waiting reason calculation on QUEUED/BLOCKED_DEPS tasks across Broker, MCP, and Studio live API."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from helpers import NO_GAPS, make_report, sample_project_cfg, sample_task

from ma_brain.handoff_policy import build_compact_snapshot
from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_git.integration_merger import MergeOutcome

PID = "b55"
AGENT = "win-agy"


def _iso_at(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class QueueWaitingReasonTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = BrokerConfig(data_dir=Path(self._tmp.name) / "broker", allow_loopback_dev=True)
        self.storage = BrokerStorage(self.cfg.db_path)
        self.sched = BrokerScheduler(self.storage, self.cfg)
        self.sched.register_project(sample_project_cfg(PID))
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="B55 waiting reasons")["run_id"]

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def _register_agent(
        self,
        *,
        node_id: str = "win-node",
        agent_id: str = AGENT,
        max_concurrency: int = 1,
        windows: list[dict] | None = None,
        health: str = "READY",
    ) -> None:
        executor: dict = {
            "agent_id": agent_id,
            "executor_type": "agy",
            "adapter_mode": "cli_exec",
            "permission_gaps": NO_GAPS,
            "health": health,
            "capabilities": ["code_edit"],
            "max_concurrency": max_concurrency,
            "current_load": 0,
        }
        if windows is not None:
            executor["account"] = {
                "auth_mode": "subscription",
                "source": "agy usage",
                "checked_at": utc_now_iso(),
                "windows": windows,
            }
        self.sched.register_worker({
            "schema_version": "1.0",
            "node_id": node_id,
            "host_os": "windows",
            "reported_at": utc_now_iso(),
            "worker_capabilities": ["verification.direct_exec"],
            "executors": [executor],
        })

    def _submit(self, *tasks: dict) -> None:
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=list(tasks))

    def _snapshot_task(self, task_id: str) -> dict:
        snap = self.sched.get_project_snapshot(PID, run_id=self.run_id)
        return next(t for t in snap["tasks_summary"] if t["task_id"] == task_id)

    def _overview_task(self, task_id: str) -> dict:
        ov = self.sched.get_project_runs_overview(PID)
        for run in ov["runs"]:
            for task in run["tasks"]:
                if task["task_id"] == task_id:
                    return task
        raise AssertionError(f"Task {task_id} not found in overview")

    def test_quota_exhausted_ungrouped_picks_earliest_reset(self) -> None:
        now = datetime.now(timezone.utc)
        early = _iso_at(now + timedelta(hours=1))
        late = _iso_at(now + timedelta(days=3))
        self._register_agent(windows=[
            {"name": "weekly", "remaining_percent": 0, "resets_at": late},
            {"name": "5h", "remaining_percent": 0, "resets_at": early},
        ])
        self._submit(sample_task(project_id=PID, run_id=self.run_id, task_id="t-quota", title="Quota task", target_agent=AGENT))

        expected = {"reason": "quota", "agent_id": AGENT, "resets_at": early}
        self.assertEqual(self.sched.get_task_waiting_reason("t-quota"), expected)
        self.assertEqual(self._snapshot_task("t-quota")["waiting"], expected)
        self.assertEqual(self._overview_task("t-quota")["waiting"], expected)

        compact = build_compact_snapshot(self.sched.get_project_snapshot(PID, run_id=self.run_id))
        self.assertEqual(compact["tasks"][0]["waiting"], expected)

    def test_quota_grouped_all_exhausted_vs_partially_exhausted(self) -> None:
        now = datetime.now(timezone.utc)
        early = _iso_at(now + timedelta(hours=1))
        late = _iso_at(now + timedelta(hours=6))

        # Grouped windows: every group has an exhausted window -> quota exhausted, earliest reset wins.
        self._register_agent(windows=[
            {"name": "Gemini 5h", "remaining_percent": 0, "resets_at": late, "group": "Gemini"},
            {"name": "Gemini weekly", "remaining_percent": 40, "resets_at": late, "group": "Gemini"},
            {"name": "Claude/GPT 5h", "remaining_percent": 0, "resets_at": early, "group": "Claude/GPT"},
        ])
        self._submit(sample_task(project_id=PID, run_id=self.run_id, task_id="t-grp", title="Grouped task", target_agent=AGENT))
        self.assertEqual(
            self._snapshot_task("t-grp")["waiting"],
            {"reason": "quota", "agent_id": AGENT, "resets_at": early},
        )

        # Grouped windows: only one group exhausted -> NOT quota exhausted (matches account_exhausted B53).
        self._register_agent(windows=[
            {"name": "Gemini weekly", "remaining_percent": 83, "resets_at": late, "group": "Gemini"},
            {"name": "Claude/GPT weekly", "remaining_percent": 0, "resets_at": early, "group": "Claude/GPT"},
        ])
        self.assertIsNone(self._snapshot_task("t-grp")["waiting"])

    def test_quota_recovered_after_resets_at_passed_is_not_quota(self) -> None:
        past = _iso_at(datetime.now(timezone.utc) - timedelta(minutes=5))
        self._register_agent(windows=[
            {"name": "5h", "remaining_percent": 0, "resets_at": past},
        ])
        self._submit(sample_task(project_id=PID, run_id=self.run_id, task_id="t-rec", title="Recovered task", target_agent=AGENT))
        self.assertIsNone(self.sched.get_task_waiting_reason("t-rec"))
        self.assertIsNone(self._snapshot_task("t-rec")["waiting"])

    def test_not_before_backoff_and_quota_retry_event(self) -> None:
        self._register_agent()
        self._submit(
            sample_task(project_id=PID, run_id=self.run_id, task_id="t-env", title="Env backoff", target_agent=AGENT),
            sample_task(project_id=PID, run_id=self.run_id, task_id="t-qretry", title="Quota retry", target_agent=AGENT),
        )
        # Claim and fail t-env with plain environment error (no retry_not_before).
        (claim1,) = self.sched.claim_tasks(node_id="win-node", executor_ids=[AGENT], max_items=1)
        self.assertEqual(claim1["task_spec"]["task_id"], "t-env")
        self.sched.submit_report(make_report(
            claim1, idempotency_key="env-1", status="FAILED_ENVIRONMENT",
            verification_results=[], summary="Temporary CLI network hiccup",
        ))
        waiting_env = self._snapshot_task("t-env")["waiting"]
        self.assertEqual(waiting_env["reason"], "backoff")
        self.assertTrue(waiting_env["not_before"].endswith("Z"))

        # Claim and fail t-qretry with quota retry_not_before.
        (claim2,) = self.sched.claim_tasks(node_id="win-node", executor_ids=[AGENT], max_items=1)
        self.assertEqual(claim2["task_spec"]["task_id"], "t-qretry")
        reset_iso = _iso_at(datetime.now(timezone.utc) + timedelta(hours=2))
        report2 = make_report(
            claim2, idempotency_key="quota-1", status="FAILED_ENVIRONMENT",
            verification_results=[], summary="Usage limit reached.",
        )
        report2["retry_not_before"] = reset_iso
        self.sched.submit_report(report2)

        waiting_q = self._snapshot_task("t-qretry")["waiting"]
        self.assertEqual(waiting_q["reason"], "quota")
        self.assertEqual(waiting_q["agent_id"], AGENT)
        self.assertEqual(waiting_q["resets_at"], reset_iso)
        self.assertTrue(waiting_q["not_before"].endswith("Z"))

        # Once not_before has elapsed, neither task reports backoff/quota.
        future_ts = (datetime.now(timezone.utc) + timedelta(hours=3)).timestamp()
        with patch("ma_broker.scheduling.dispatch.time.time", return_value=future_ts):
            self.assertEqual(self.sched.get_task_waiting_reason("t-env")["reason"], "agent_offline")
            self.assertEqual(self.sched.get_task_waiting_reason("t-qretry")["reason"], "agent_offline")

    def test_dependencies_waiting_reason(self) -> None:
        self._register_agent()
        self._submit(
            sample_task(project_id=PID, run_id=self.run_id, task_id="t-parent", title="Parent", target_agent=AGENT),
            sample_task(
                project_id=PID, run_id=self.run_id, task_id="t-child", title="Child",
                target_agent=AGENT, depends_on=["t-parent"],
            ),
        )
        expected = {"reason": "dependencies", "waiting_on": ["t-parent"]}
        self.assertEqual(self.sched.get_task_waiting_reason("t-child"), expected)
        self.assertEqual(self._snapshot_task("t-child")["waiting"], expected)
        self.assertEqual(self._overview_task("t-child")["waiting"], expected)

    def test_agent_offline_and_disabled(self) -> None:
        self._submit(sample_task(project_id=PID, run_id=self.run_id, task_id="t-off", title="Offline", target_agent=AGENT))
        expected = {"reason": "agent_offline", "agent_id": AGENT}
        # No worker node registered yet.
        self.assertEqual(self._snapshot_task("t-off")["waiting"], expected)

        # Register, then disable executor via node_executor_configs.
        self._register_agent()
        self.assertIsNone(self._snapshot_task("t-off")["waiting"])
        self.sched.upsert_node_executor("win-node", {
            "agent_id": AGENT, "executor_type": "agy", "enabled": False,
        })
        self.assertEqual(self._snapshot_task("t-off")["waiting"], expected)

        # Re-enable, then mark node stale (>90s since last_seen_at).
        self.sched.upsert_node_executor("win-node", {
            "agent_id": AGENT, "executor_type": "agy", "enabled": True,
        })
        self.assertIsNone(self._snapshot_task("t-off")["waiting"])
        with self.storage.transaction() as conn:
            conn.execute("UPDATE worker_nodes SET last_seen_at = ? WHERE node_id = ?", (time.time() - 300, "win-node"))
        self.assertEqual(self._snapshot_task("t-off")["waiting"], expected)

    def test_agent_busy_and_non_queued_omits_waiting(self) -> None:
        self._register_agent(max_concurrency=1)
        self._submit(
            sample_task(project_id=PID, run_id=self.run_id, task_id="t-run", title="Running", target_agent=AGENT),
            sample_task(project_id=PID, run_id=self.run_id, task_id="t-wait", title="Waiting", target_agent=AGENT),
        )
        (claim,) = self.sched.claim_tasks(node_id="win-node", executor_ids=[AGENT], max_items=2)
        self.assertEqual(claim["task_spec"]["task_id"], "t-run")

        # LEASED task does not carry waiting; QUEUED task reports agent_busy.
        snap_run = self._snapshot_task("t-run")
        snap_wait = self._snapshot_task("t-wait")
        self.assertNotIn("waiting", snap_run)
        self.assertEqual(snap_wait["waiting"], {"reason": "agent_busy", "agent_id": AGENT})

    def _submit_cross_run_scope_overlap(self, *, exclusive: bool = True) -> str:
        earlier_run_id = self.sched.create_or_update_run(project_id=PID, goal="Earlier batch")["run_id"]
        earlier = sample_task(
            project_id=PID, run_id=earlier_run_id, task_id="t-earlier", title="Earlier task",
            target_agent="earlier-agent",
        )
        earlier["scope"] = {"paths": ["tests/**"]}
        later = sample_task(
            project_id=PID, run_id=self.run_id, task_id="t-later", title="Later task", target_agent=AGENT,
        )
        later["scope"] = {"paths": ["tests/test_queue_waiting_reason.py"], "exclusive": exclusive}
        self.sched.submit_task_dag(project_id=PID, run_id=earlier_run_id, tasks=[earlier])
        self._submit(later)
        return earlier_run_id

    def test_cross_run_scope_overlap_blocks_idle_executor_until_accepted(self) -> None:
        earlier_run_id = self._submit_cross_run_scope_overlap()
        self._register_agent(node_id="earlier-node", agent_id="earlier-agent")
        (earlier_claim,) = self.sched.claim_tasks(node_id="earlier-node", executor_ids=["earlier-agent"])
        expected = {
            "reason": "scope_overlap", "other_task_id": "t-earlier", "other_run_id": earlier_run_id,
            "patterns": ["tests/test_queue_waiting_reason.py", "tests/**"],
        }
        self.assertEqual(self.sched.get_task_waiting_reason("t-later"), expected)

        self._register_agent()
        self.assertEqual(self._snapshot_task("t-later")["waiting"], expected)
        self.assertEqual(self._overview_task("t-later")["waiting"], expected)
        self.assertEqual(self.sched.claim_tasks(node_id="win-node", executor_ids=[AGENT]), [])

        self.sched.submit_report(make_report(earlier_claim, idempotency_key="scope-earlier"))
        with patch("ma_broker.scheduling.review.accept_and_merge_branch",
                   return_value=MergeOutcome(merged=True, integration_commit="merged-head")):
            self.assertTrue(self.sched.accept_and_merge_task(project_id=PID, task_id="t-earlier")["merged"])
        self.assertIsNone(self._snapshot_task("t-later")["waiting"])
        (claim,) = self.sched.claim_tasks(node_id="win-node", executor_ids=[AGENT])
        self.assertEqual(claim["task_spec"]["task_id"], "t-later")

    def test_nonexclusive_scope_can_claim_despite_overlap(self) -> None:
        self._submit_cross_run_scope_overlap(exclusive=False)
        self._register_agent()
        self.assertIsNone(self.sched.get_task_waiting_reason("t-later"))
        (claim,) = self.sched.claim_tasks(node_id="win-node", executor_ids=[AGENT])
        self.assertEqual(claim["task_spec"]["task_id"], "t-later")

    def test_scope_overlap_disappears_after_cancellation(self) -> None:
        self._submit_cross_run_scope_overlap()
        self._register_agent()
        self.assertEqual(self.sched.get_task_waiting_reason("t-later")["reason"], "scope_overlap")
        self.sched.cancel_task(project_id=PID, task_id="t-earlier")
        self.assertIsNone(self.sched.get_task_waiting_reason("t-later"))

    def test_live_task_detail_endpoint_includes_waiting_only_when_queued(self) -> None:
        app = create_unified_app(
            BrokerConfig(data_dir=Path(self._tmp.name) / "serve", network_mode="local"),
            auto_seed_project=False,
            start_local_worker=False,
        )
        try:
            sched = app.state.scheduler
            sched.register_project(sample_project_cfg(PID))
            run_id = sched.create_or_update_run(project_id=PID, goal="live detail")["run_id"]
            resets_at = _iso_at(datetime.now(timezone.utc) + timedelta(hours=2))
            sched.register_worker({
                "schema_version": "1.0",
                "node_id": "win-node",
                "host_os": "windows",
                "reported_at": utc_now_iso(),
                "worker_capabilities": ["verification.direct_exec"],
                "executors": [{
                    "agent_id": AGENT,
                    "executor_type": "agy",
                    "adapter_mode": "cli_exec",
                    "permission_gaps": NO_GAPS,
                    "health": "READY",
                    "capabilities": ["code_edit"],
                    "max_concurrency": 1,
                    "current_load": 0,
                    "account": {
                        "auth_mode": "subscription",
                        "source": "agy usage",
                        "checked_at": utc_now_iso(),
                        "windows": [{"name": "5h", "remaining_percent": 0, "resets_at": resets_at}],
                    },
                }],
            })
            sched.submit_task_dag(
                project_id=PID, run_id=run_id,
                tasks=[
                    sample_task(project_id=PID, run_id=run_id, task_id="t-q", title="Queued", target_agent=AGENT),
                    sample_task(project_id=PID, run_id=run_id, task_id="t-dep", title="Dependent", target_agent=AGENT, depends_on=["t-q"]),
                ],
            )

            async def fetch() -> tuple[dict, dict]:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    r1 = await client.get("/api/live/tasks/t-q")
                    r2 = await client.get("/api/live/tasks/t-dep")
                    self.assertEqual(r1.status_code, 200)
                    self.assertEqual(r2.status_code, 200)
                    return r1.json(), r2.json()

            detail_q, detail_dep = asyncio.run(fetch())
            self.assertEqual(detail_q["task"]["waiting"], {"reason": "quota", "agent_id": AGENT, "resets_at": resets_at})
            self.assertEqual(detail_dep["task"]["waiting"], {"reason": "dependencies", "waiting_on": ["t-q"]})

            # Cancel t-q -> terminal status must not carry waiting.
            sched.cancel_task(project_id=PID, task_id="t-q")

            async def fetch_cancelled() -> dict:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    r = await client.get("/api/live/tasks/t-q")
                    self.assertEqual(r.status_code, 200)
                    return r.json()

            detail_cancelled = asyncio.run(fetch_cancelled())
            self.assertNotIn("waiting", detail_cancelled["task"])
        finally:
            app.state.storage.close()


if __name__ == "__main__":
    unittest.main()
