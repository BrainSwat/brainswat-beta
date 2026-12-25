"""F37 step 3: the operator inbox `GET /api/live/inbox` (docs/13 §4.3).

Each kind: build the state, see the item, deal with it, see it go. Plus the Brain-run rule, its alignment with
`ACTIONABLE_EVENT_TYPES`, operator auth, and that every action names a route that exists.
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from helpers import NO_GAPS, make_report, passing_result, sample_project_cfg, sample_task

from ma_broker.scheduling.common import ACTIONABLE_EVENT_TYPES
from ma_broker.scheduling.inbox import BRAIN_RUN_ESCALATED_KINDS, INBOX_KIND_EVENTS, operator_sees
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app

PID = "inbox"
AGENT = "local-mock-1"
BRAIN = "planner"
FAILING = {**passing_result(), "passed": False, "exit_code": 1}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class InboxTestCase(unittest.TestCase):
    guardrails: dict = {"max_retries_per_task": 9, "max_consecutive_failures": 20}

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = create_unified_app(
            BrokerConfig(data_dir=Path(self._tmp.name) / "data", network_mode="local"),
            auto_seed_project=False, start_local_worker=False,
        )
        self.sched = self.app.state.scheduler
        self.sched.register_project(sample_project_cfg(PID, **self.guardrails))
        self.run_id = self.sched.create_or_update_run(project_id=PID, title="Inbox run", goal="inbox")["run_id"]

    def tearDown(self) -> None:
        self.app.state.storage.close()
        self._tmp.cleanup()

    # helpers

    def register(self, *, windows: list[dict] | None = None, node_id: str = "node") -> None:
        executor: dict = {
            "agent_id": AGENT, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": ["code_edit"], "max_concurrency": 4, "current_load": 0,
        }
        if windows is not None:
            executor["account"] = {
                "auth_mode": "subscription", "source": "test", "checked_at": utc_now_iso(), "windows": windows,
            }
        self.sched.register_worker({
            "schema_version": "1.0", "node_id": node_id, "host_os": "linux", "reported_at": utc_now_iso(),
            "executors": [executor],
        })

    def submit(self, *task_ids: str, run_id: str | None = None, brain_id: str | None = None) -> None:
        rid = run_id or self.run_id
        self.sched.submit_task_dag(project_id=PID, run_id=rid, brain_id=brain_id, tasks=[
            sample_task(project_id=PID, run_id=rid, task_id=tid, title=f"Title {tid}", target_agent=AGENT)
            for tid in task_ids
        ])

    def claim(self) -> dict:
        (claim,) = self.sched.claim_tasks(node_id="node", executor_ids=[AGENT], max_items=1)
        return claim

    def report(self, claim: dict, key: str, **kw) -> None:
        self.sched.submit_report(make_report(claim, idempotency_key=key, **kw))

    def inbox(self, **kw) -> dict:
        return self.sched.get_operator_inbox(PID, **kw)

    def items(self, kind: str, **kw) -> list[dict]:
        return [item for item in self.inbox(**kw)["items"] if item["kind"] == kind]

    def make_brain_run(self, autonomy: str = "semi") -> str:
        self.sched.create_brain(BRAIN, BRAIN, [PID])
        self.sched.set_topology_policy(PID, {"brain_dispatch": {BRAIN: [AGENT]}})
        return self.sched.create_or_update_run(
            project_id=PID, title="Brain run", goal="brain", brain_id=BRAIN, autonomy=autonomy,
        )["run_id"]


class InboxKindTests(InboxTestCase):
    def test_review_appears_with_accept_and_diff_then_goes_when_dropped(self) -> None:
        self.submit("t1")
        self.report(self.claim(), "r1")
        (item,) = self.items("review")
        self.assertEqual((item["run_id"], item["task_id"], item["task_title"]), (self.run_id, "t1", "Title t1"))
        self.assertEqual(item["agent_id"], AGENT)
        self.assertEqual(item["run_title"], "Inbox run")
        self.assertIsNone(item["owner_brain_id"])
        self.assertEqual([a["id"] for a in item["actions"]], ["accept", "view_diff"])
        self.assertEqual(item["actions"][0], {
            "id": "accept", "method": "POST", "path": "/api/live/tasks/t1/accept", "body": {"project_id": PID},
        })
        self.assertEqual(item["actions"][1]["query"], {"project_id": PID})
        self.assertTrue(item["sort_at"])
        self.assertEqual(self.inbox()["total"], 1)

        self.sched.drop_task(project_id=PID, task_id="t1")
        self.assertEqual(self.inbox(), {"project_id": PID, "items": [], "total": 0})

    def test_needs_decision_carries_the_reason(self) -> None:
        self.submit("t1")
        claim = self.claim()
        report = make_report(claim, idempotency_key="nd", status="BLOCKED_NEEDS_DECISION", summary="Two options")
        report["blockers"] = ["Keep the old API or break it?"]
        self.sched.submit_report(report)
        (item,) = self.items("needs_decision")
        self.assertEqual(item["reason"]["blockers"], ["Keep the old API or break it?"])
        self.assertEqual(item["reason"]["executor_summary"], "Two options")
        self.assertEqual(item["reason"]["kind"], "executor_blocked")
        self.assertEqual([a["id"] for a in item["actions"]], ["open_task"])

        self.sched.retry_failed_task(project_id=PID, task_id="t1", feedback="Keep it")
        self.assertEqual(self.items("needs_decision"), [])

    def test_merge_conflict_lists_files_and_offers_redo(self) -> None:
        self.submit("t1")
        claim = self.claim()
        self.report(claim, "mc")
        with self.app.state.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'MERGE_CONFLICT' WHERE task_id = 't1'")
            self.sched._emit_event(
                conn=conn, event_type="task.merge_conflict", severity="WARN", project_id=PID, run_id=self.run_id,
                task_id="t1", attempt_no=1, actor_kind="broker", actor_id="integration-merger",
                summary="Merge conflict", payload={"conflict_files": ["src/a.py"], "error": "conflict"},
            )
        (item,) = self.items("merge_conflict")
        self.assertEqual(item["reason"], {"kind": "merge", "conflict_files": ["src/a.py"], "failed_checks": []})
        redo = item["actions"][1]
        self.assertEqual((redo["id"], redo["path"], redo["input"]), ("redo", "/api/live/tasks/t1/reject", "review_feedback"))

        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="Rebase", fresh=True)
        self.assertEqual(self.items("merge_conflict"), [])

    def test_awaiting_approval_in_a_suggest_brain_run(self) -> None:
        run_id = self.make_brain_run("suggest")
        self.submit("p1", "p2", run_id=run_id, brain_id=BRAIN)
        (item,) = self.items("awaiting_approval")
        self.assertEqual((item["run_id"], item["task_count"], item["task_ids"]), (run_id, 2, ["p1", "p2"]))
        self.assertEqual(item["owner_brain_id"], BRAIN)
        self.assertEqual(item["actions"][0]["path"], f"/api/live/runs/{run_id}/approve-dag")
        self.assertNotIn("reason", item)

        self.sched.approve_run_dag(run_id)
        self.assertEqual(self.items("awaiting_approval"), [])

    def test_additions_waiting_in_a_semi_run_say_how_much_the_plan_grew(self) -> None:
        run_id = self.make_brain_run()
        for batch in (["p1"], ["a1", "a2"], ["b1", "b2"]):
            self.submit(*batch, run_id=run_id, brain_id=BRAIN)
        (item,) = self.items("awaiting_approval")
        self.assertEqual(item["reason"], {"kind": "plan_growth", "planned": 1, "added": 2, "waiting": 2})
        self.assertEqual(item["task_ids"], ["b1", "b2"])
        self.assertEqual([action["id"] for action in item["actions"]], ["approve", "open_run"])

    def test_brain_message_is_unread_until_the_operator_replies(self) -> None:
        run_id = self.make_brain_run()
        self.sched.post_operator_message(BRAIN, PID, "How is it going?", run_id=run_id)
        self.assertEqual(self.items("brain_message"), [], "the operator spoke last")
        msg = self.sched.reply_from_brain(BRAIN, PID, "Half done", run_id=run_id)
        (item,) = self.items("brain_message")
        self.assertEqual((item["brain_id"], item["message_id"], item["text"]), (BRAIN, msg["message_id"], "Half done"))
        self.assertIs(item["dismissible"], True)
        self.assertEqual(item["actions"][0]["path"], f"/api/live/brains/{BRAIN}/messages")
        self.assertEqual(item["actions"][0]["body"], {"project_id": PID, "run_id": run_id, "text": ""})
        self.assertEqual(
            item["actions"][1],
            {"id": "dismiss", "method": "POST", "path": f"/api/live/inbox/brain-messages/{msg['message_id']}/read"},
        )

        self.sched.post_operator_message(BRAIN, PID, "Thanks", run_id=run_id)
        self.assertEqual(self.items("brain_message"), [])

    def _messages(self) -> dict[str, dict]:
        return {m["message_id"]: m for m in self.sched.list_brain_messages(BRAIN, PID)}

    def test_operator_reply_marks_earlier_brain_messages_read(self) -> None:
        run_id = self.make_brain_run()
        first = self.sched.reply_from_brain(BRAIN, PID, "Question 1", run_id=run_id)
        second = self.sched.reply_from_brain(BRAIN, PID, "Question 2", run_id=run_id)
        other = self.sched.reply_from_brain(BRAIN, PID, "Other conversation")  # no run: a separate group
        self.assertEqual({i["message_id"] for i in self.items("brain_message")}, {second["message_id"], other["message_id"]})

        self.sched.post_operator_message(BRAIN, PID, "Answer", run_id=run_id)
        messages = self._messages()
        self.assertIsNotNone(messages[first["message_id"]]["read_at"])
        self.assertIsNotNone(messages[second["message_id"]]["read_at"])
        self.assertIsNone(messages[other["message_id"]]["read_at"], "other conversations stay unread")
        self.assertEqual([i["message_id"] for i in self.items("brain_message")], [other["message_id"]])

        later = self.sched.reply_from_brain(BRAIN, PID, "Follow-up", run_id=run_id)
        self.assertIn(later["message_id"], {i["message_id"] for i in self.items("brain_message")})

    def test_read_route_hides_the_group_and_is_idempotent(self) -> None:
        run_id = self.make_brain_run()
        first = self.sched.reply_from_brain(BRAIN, PID, "Earlier", run_id=run_id)
        latest = self.sched.reply_from_brain(BRAIN, PID, "Latest", run_id=run_id)
        client = TestClient(self.app, client=("127.0.0.1", 50000))
        path = f"/api/live/inbox/brain-messages/{latest['message_id']}/read"

        response = client.post(path)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["marked"], 2)
        self.assertEqual(self.items("brain_message"), [])
        messages = self._messages()
        self.assertIsNotNone(messages[first["message_id"]]["read_at"])
        read_at = messages[latest["message_id"]]["read_at"]

        again = client.post(path)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["marked"], 0)
        self.assertEqual(self._messages()[latest["message_id"]]["read_at"], read_at, "the first read time is kept")

        self.assertEqual(client.post("/api/live/inbox/brain-messages/msg-nope/read").status_code, 404)
        operator = self.sched.post_operator_message(BRAIN, PID, "hi", run_id=run_id)
        self.assertEqual(
            client.post(f"/api/live/inbox/brain-messages/{operator['message_id']}/read").status_code, 404,
            "only Brain messages can be read",
        )

    def test_reading_an_earlier_message_keeps_later_ones_unread(self) -> None:
        run_id = self.make_brain_run()
        first = self.sched.reply_from_brain(BRAIN, PID, "Earlier", run_id=run_id)
        latest = self.sched.reply_from_brain(BRAIN, PID, "Latest", run_id=run_id)
        self.sched.mark_brain_messages_read(first["message_id"])
        (item,) = self.items("brain_message")
        self.assertEqual(item["message_id"], latest["message_id"])

    def test_notify_only_never_reaches_the_inbox_but_stays_in_the_chat(self) -> None:
        run_id = self.make_brain_run()
        note = self.sched.reply_from_brain(BRAIN, PID, "Task t1 merged", run_id=run_id, notify_only=True)
        self.assertEqual(self.items("brain_message"), [])
        listed = self._messages()[note["message_id"]]
        self.assertEqual((listed["text"], listed["notify_only"]), ("Task t1 merged", 1))

        question = self.sched.reply_from_brain(BRAIN, PID, "Shall I continue?", run_id=run_id)
        self.sched.reply_from_brain(BRAIN, PID, "FYI: t2 started", run_id=run_id, notify_only=True)
        (item,) = self.items("brain_message")
        self.assertEqual(item["message_id"], question["message_id"], "a later notice does not bury a question")

    def test_notify_only_over_the_brain_rpc(self) -> None:
        self.make_brain_run()
        token = self.sched.create_brain("rpc-brain", "rpc-brain", [PID])
        client = TestClient(self.app, client=("127.0.0.1", 50000))
        headers = {"Authorization": f"Bearer {token}"}
        response = client.post(
            "/api/v1/brain/messages", headers=headers,
            json={"project_id": PID, "text": "FYI", "notify_only": True},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["notify_only"], 1)
        response = client.post("/api/v1/brain/messages", headers=headers, json={"project_id": PID, "text": "Q?"})
        self.assertEqual(response.json()["notify_only"], 0)
        self.assertEqual([i["text"] for i in self.items("brain_message")], ["Q?"])

    def test_failed_exhausted_offers_retry_and_drop(self) -> None:
        task = sample_task(project_id=PID, run_id=self.run_id, task_id="t1", title="Title t1", target_agent=AGENT)
        task["execution_limits"] = {"max_retries": 1}
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[task])
        for i in range(3):
            if self._status("t1") == "QUEUED":
                self.report(self.claim(), f"f{i}", status="FAILED_VERIFICATION", verification_results=[FAILING])
        self.assertEqual(self._status("t1"), "FAILED_EXHAUSTED")
        (item,) = self.items("failed_exhausted")
        self.assertEqual([a["id"] for a in item["actions"]], ["retry", "drop"])
        self.assertTrue(item["reason"]["summary"])

        self.sched.retry_failed_task(project_id=PID, task_id="t1")
        self.assertEqual(self.items("failed_exhausted"), [])

    def _status(self, task_id: str) -> str:
        return self.app.state.storage.query_one("SELECT status FROM tasks WHERE task_id = ?", (task_id,))["status"]

    def test_agent_quota_groups_queued_tasks_with_the_reset_time(self) -> None:
        resets = _iso(datetime.now(timezone.utc) + timedelta(hours=2))
        self.register(windows=[{"name": "5h", "remaining_percent": 0, "resets_at": resets}])
        self.submit("q1", "q2")
        (item,) = self.items("agent_quota")
        self.assertEqual((item["agent_id"], item["resets_at"], item["task_count"]), (AGENT, resets, 2))
        self.assertEqual(item["actions"][0]["path"], f"/api/live/agents/{AGENT}/refresh-account")

        self.register(windows=[{"name": "5h", "remaining_percent": 50, "resets_at": resets}])
        self.assertEqual(self.items("agent_quota"), [])

    def test_node_offline_names_the_nodes_of_the_agent(self) -> None:
        self.register()
        with self.app.state.storage.transaction() as conn:
            conn.execute("UPDATE worker_nodes SET last_seen_at = ?", (time.time() - 600,))
        self.submit("o1")
        (item,) = self.items("node_offline")
        self.assertEqual((item["agent_id"], item["node_ids"], item["task_id"]), (AGENT, ["node"], "o1"))
        self.assertEqual(item["actions"][0], {"id": "open_nodes", "method": "GET", "path": "/api/live/nodes"})

        self.register()
        self.assertEqual(self.items("node_offline"), [])

    def test_stalled_task_from_heartbeat_progress(self) -> None:
        self.submit("s1")
        claim = self.claim()
        started = _iso(datetime.now(timezone.utc) - timedelta(hours=1))
        self.sched.heartbeat_task(
            task_id="s1", lease_id=claim["lease_id"], progress={"started_at": started, "last_action": "thinking"},
        )
        (item,) = self.items("task_stalled")
        self.assertEqual((item["task_id"], item["last_action"], item["last_output_at"]), ("s1", "thinking", started))
        self.assertGreater(item["idle_sec"], 600)

        self.sched.heartbeat_task(
            task_id="s1", lease_id=claim["lease_id"], progress={"started_at": started, "last_output_at": utc_now_iso()},
        )
        self.assertEqual(self.items("task_stalled"), [])

    def test_long_verification_is_not_a_stall(self) -> None:
        self.submit("s1")
        claim = self.claim()
        started = _iso(datetime.now(timezone.utc) - timedelta(hours=1))
        self.sched.heartbeat_task(
            task_id="s1", lease_id=claim["lease_id"], progress={"started_at": started, "files_changed": 2},
        )
        self.assertEqual(len(self.items("task_stalled")), 1)

        # The Worker moves on to verification: its heartbeats carry no progress, the stored one stays.
        self.sched.heartbeat_task(task_id="s1", lease_id=claim["lease_id"], stage="VERIFYING")
        self.assertEqual(self.items("task_stalled"), [], "a long verification is not the executor going quiet")
        view = self.sched.active_task_progress(task_id="s1")["s1"]
        self.assertEqual(view["files_changed"], 2, "stored progress is still shown")
        self.assertNotIn("stalled", view)
        self.assertNotIn("idle_sec", view)

        # A fix round sends the executor back to work: the stall check applies again.
        self.sched.heartbeat_task(
            task_id="s1", lease_id=claim["lease_id"], stage="EXECUTING_AGENT",
            progress={"started_at": started, "files_changed": 2},
        )
        (item,) = self.items("task_stalled")
        self.assertGreater(item["idle_sec"], 600)


class PausedRunTests(InboxTestCase):
    guardrails = {"max_retries_per_task": 9, "max_consecutive_failures": 2}

    def test_circuit_open_and_environment_pauses_with_reason(self) -> None:
        self.submit("t1", "t2")
        for i in (1, 2):
            self.report(self.claim(), f"f{i}", status="FAILED_VERIFICATION", verification_results=[FAILING])
        (item,) = self.items("run_paused")
        self.assertEqual((item["run_status"], item["pause_kind"]), ("PAUSED_CIRCUIT_OPEN", "circuit_open"))
        self.assertTrue(item["paused_reason"])
        self.assertTrue(item["sort_at"])
        self.assertEqual(item["actions"][0]["path"], f"/api/live/runs/{self.run_id}/resume")

        self.sched.resume_run(project_id=PID, run_id=self.run_id)
        self.assertEqual(self.items("run_paused"), [])

        with self.app.state.storage.transaction() as conn:
            conn.execute(
                "UPDATE runs SET status = 'PAUSED_ENVIRONMENT', paused_reason = 'codex CLI missing' WHERE run_id = ?",
                (self.run_id,),
            )
        (item,) = self.items("run_paused")
        self.assertEqual((item["pause_kind"], item["paused_reason"]), ("environment", "codex CLI missing"))


class BrainRunRuleTests(InboxTestCase):
    def test_brain_run_lists_only_escalations(self) -> None:
        run_id = self.make_brain_run()
        self.submit("b1", "b2", run_id=run_id, brain_id=BRAIN)
        self.report(self.claim(), "b1")
        self.assertEqual(self.items("review"), [], "the Brain reviews its own tasks")
        # Escalation: the Brain tried to accept and the Broker asked for the operator.
        with self.app.state.storage.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET needs_operator = 1, escalation_reasons_json = '[\"big diff\"]' WHERE task_id = 'b1'"
            )
        (item,) = self.items("review")
        self.assertEqual((item["needs_operator"], item["escalation_reasons"]), (True, ["big diff"]))
        self.assertEqual(item["owner_brain_id"], BRAIN)
        # b2 is queued for an agent on no live node: the Brain cannot fix that.
        self.assertEqual([i["task_id"] for i in self.items("node_offline")], ["b2"])

    def test_brain_run_hides_failures_the_brain_handles(self) -> None:
        run_id = self.make_brain_run()
        task = sample_task(project_id=PID, run_id=run_id, task_id="b1", title="Title b1", target_agent=AGENT)
        task["execution_limits"] = {"max_retries": 1}
        self.sched.submit_task_dag(project_id=PID, run_id=run_id, tasks=[task], brain_id=BRAIN)
        self.report(self.claim(), "x", status="FAILED_VERIFICATION", verification_results=[FAILING])
        self.assertEqual(self._status("b1"), "FAILED_EXHAUSTED")
        self.assertEqual(self.items("failed_exhausted"), [])
        self.sched.set_run_owner(run_id, None)
        self.assertEqual(len(self.items("failed_exhausted")), 1, "taken back: the operator handles it")

    def _status(self, task_id: str) -> str:
        return self.app.state.storage.query_one("SELECT status FROM tasks WHERE task_id = ?", (task_id,))["status"]

    def test_rule_aligns_with_the_brain_actionable_events(self) -> None:
        for kind, events in INBOX_KIND_EVENTS.items():
            self.assertLessEqual(set(events), ACTIONABLE_EVENT_TYPES, kind)
        no_brain_event = {kind for kind, events in INBOX_KIND_EVENTS.items() if not events}
        self.assertLessEqual(BRAIN_RUN_ESCALATED_KINDS, set(INBOX_KIND_EVENTS))
        # A paused run or executor requires the operator even when the Brain is told.
        self.assertLessEqual(no_brain_event, BRAIN_RUN_ESCALATED_KINDS)
        self.assertEqual(BRAIN_RUN_ESCALATED_KINDS - no_brain_event, {"run_paused", "executor_paused"})
        for kind in INBOX_KIND_EVENTS:
            self.assertTrue(operator_sees(kind, brain_owned=False))
            self.assertTrue(operator_sees(kind, brain_owned=True, needs_operator=True))
            self.assertEqual(operator_sees(kind, brain_owned=True), kind in BRAIN_RUN_ESCALATED_KINDS)


class InboxRouteTests(InboxTestCase):
    def test_the_totals_name_every_project_where_something_waits(self) -> None:
        self.sched.register_project(sample_project_cfg("quiet"))
        with TestClient(self.app, client=("127.0.0.1", 1)) as client:
            self.assertEqual(client.get("/api/live/inbox-totals").json(), {"projects": {}})
            self.submit("t1")
            self.report(self.claim(), "r1")
            # A paused agent is said in every project's own inbox, and belongs to none of them.
            with self.sched.storage.transaction() as conn:
                conn.execute("INSERT INTO executor_recovery (node_id, agent_id, paused_reason, paused_at) VALUES ('node', ?, 'x', ?)",
                             (AGENT, utc_now_iso()))
            self.assertEqual(self.sched.get_operator_inbox("quiet")["total"], 1)
            self.assertEqual(client.get("/api/live/inbox-totals").json(), {"projects": {PID: 1}})
            with self.sched.storage.transaction() as conn:
                conn.execute("UPDATE projects SET archived_at = ? WHERE project_id = ?", (utc_now_iso(), PID))
            self.assertEqual(client.get("/api/live/inbox-totals").json(), {"projects": {}})

    def test_resume_executor_from_inbox(self) -> None:
        self.register()
        run_id = self.make_brain_run()
        self.submit("t1", "t2", run_id=run_id, brain_id=BRAIN)
        report = make_report(self.claim(), idempotency_key="config", status="FAILED_ENVIRONMENT", verification_results=[])
        detail = "Codex rejected the configured model."
        report["environment_failure"] = {"deterministic": True, "category": "executor_config", "detail": detail}
        self.sched.submit_report(report)
        self.assertEqual(self.sched.get_task_waiting_reason("t2")["reason"], f"paused: {detail}")
        (node,) = self.sched.list_nodes_overview()
        self.assertEqual(node["executors"][0]["paused_reason"], detail)

        async def call() -> None:
            transport = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1234))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                response = await client.get("/api/live/inbox", params={"project_id": PID})
                self.assertEqual(response.status_code, 200)
                (item,) = response.json()["items"]
                self.assertEqual((item["kind"], item["node_id"], item["agent_id"], item["paused_reason"]),
                                 ("executor_paused", "node", AGENT, detail))
                (action,) = item["actions"]
                self.assertEqual(action, {
                    "id": "resume", "method": "POST", "path": f"/api/live/nodes/node/executors/{AGENT}/resume",
                })
                remote_transport = httpx.ASGITransport(app=self.app, client=("192.0.2.4", 1234))
                async with httpx.AsyncClient(transport=remote_transport, base_url="http://localhost") as remote:
                    refused = await remote.post(action["path"])
                    self.assertIn(refused.status_code, (401, 403))
                response = await client.post(action["path"])
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["resumed"])
                self.assertFalse((await client.post(action["path"])).json()["resumed"])
                response = await client.get("/api/live/inbox", params={"project_id": PID})
                self.assertEqual(response.json()["items"], [])

        asyncio.run(call())
        self.assertNotIn("paused_reason", self.sched.list_nodes_overview()[0]["executors"][0])
        self.assertEqual(self.claim()["task_spec"]["task_id"], "t2")
        (event,) = [e for e in self.sched.list_events_since(project_id="_global") if e["event_type"] == "executor.resumed"]
        self.assertEqual(event["payload"], {"node_id": "node", "agent_id": AGENT})

    def _populate(self) -> None:
        """One item of as many kinds as cheaply possible, for checking actions against the routes."""
        self.submit("t1", "t2", "t3", "t4")
        self.report(self.claim(), "r1")  # review
        claim = self.claim()
        report = make_report(claim, idempotency_key="nd", status="BLOCKED_NEEDS_DECISION")
        self.sched.submit_report(report)  # needs decision
        self.report(self.claim(), "r3")
        with self.app.state.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'MERGE_CONFLICT' WHERE task_id = 't3'")
            conn.execute("UPDATE tasks SET status = 'FAILED_EXHAUSTED' WHERE task_id = 't4'")
            conn.execute("UPDATE runs SET status = 'PAUSED_ENVIRONMENT', paused_reason = 'x' WHERE run_id = ?",
                         (self.run_id,))
        brain_run = self.make_brain_run("suggest")
        self.submit("p1", run_id=brain_run, brain_id=BRAIN)  # awaiting approval
        self.sched.reply_from_brain(BRAIN, PID, "hello", run_id=brain_run)
        operator_run = self.sched.create_or_update_run(project_id=PID, title="Queue", goal="q")["run_id"]
        self.submit("o1", run_id=operator_run)  # node offline (no live node)
        self.sched.submit_task_dag(project_id=PID, run_id=operator_run, tasks=[{
            **sample_task(project_id=PID, run_id=operator_run, task_id="o2", title="Title o2", target_agent=AGENT),
            "permission_level": "full",
        }])

    def test_every_action_names_an_existing_live_route(self) -> None:
        self._populate()
        result = self.inbox()
        kinds = {item["kind"] for item in result["items"]}
        self.assertLessEqual(
            {"review", "needs_decision", "merge_conflict", "failed_exhausted", "run_paused", "awaiting_approval",
             "brain_message", "node_offline", "permission"},
            kinds,
        )
        self.assertEqual(result["total"], len(result["items"]))
        quota_action = {"id": "x", "method": "POST", "path": f"/api/live/agents/{AGENT}/refresh-account"}
        stalled_action = {"id": "x", "method": "GET", "path": "/api/live/tasks/s1"}
        wake_action = {"id": "x", "method": "POST", "path": f"/api/live/brains/{BRAIN}/wake"}  # brain_stalled (B65)
        actions = [a for item in result["items"] for a in item["actions"]] + [quota_action, stalled_action, wake_action]
        for item in result["items"]:
            self.assertTrue(1 <= len(item["actions"]) <= (3 if item["kind"] == "permission" else 2), item)
        routes = [r for r in self.app.routes if getattr(r, "path", "").startswith("/api/live/")]
        for action in actions:
            self.assertTrue(action["path"].startswith("/api/live/"), action)
            self.assertTrue(
                any(r.path_regex.match(action["path"]) and action["method"] in r.methods for r in routes),
                f"no route for {action['method']} {action['path']}",
            )

    def test_http_view_and_unknown_project(self) -> None:
        self.submit("t1")
        self.report(self.claim(), "r1")
        client = TestClient(self.app, client=("127.0.0.1", 50000))
        response = client.get("/api/live/inbox", params={"project_id": PID})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["total"], 1)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(client.get("/api/live/inbox", params={"project_id": "nope"}).status_code, 404)


class BrainMessageMigrationTests(unittest.TestCase):
    def test_startup_upgrades_an_existing_brain_messages_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "broker.sqlite3"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE brain_messages (
                    message_id TEXT PRIMARY KEY NOT NULL, brain_id TEXT NOT NULL, project_id TEXT NOT NULL,
                    run_id TEXT, direction TEXT NOT NULL, text TEXT NOT NULL, in_reply_to TEXT,
                    created_at TEXT NOT NULL
                );
                INSERT INTO brain_messages VALUES ('m1', 'b', 'p', 'r', 'from_brain', 'answered', NULL, '2026-01-01T00:00:01Z');
                INSERT INTO brain_messages VALUES ('m2', 'b', 'p', 'r', 'to_brain', 'reply', NULL, '2026-01-01T00:00:02Z');
                INSERT INTO brain_messages VALUES ('m3', 'b', 'p', 'r', 'from_brain', 'open', NULL, '2026-01-01T00:00:03Z');
                INSERT INTO brain_messages VALUES ('m4', 'b', 'p', NULL, 'from_brain', 'other', NULL, '2026-01-01T00:00:00Z');
                """
            )
            conn.commit()
            conn.close()

            storage = BrokerStorage(db_path)
            try:
                rows = {r["message_id"]: r for r in storage.query_all("SELECT * FROM brain_messages")}
                self.assertIsNotNone(rows["m1"]["read_at"], "a message the operator answered stays read")
                self.assertIsNone(rows["m3"]["read_at"])
                self.assertIsNone(rows["m4"]["read_at"], "an operator reply in another run does not count")
                self.assertEqual({r["notify_only"] for r in rows.values()}, {0})
            finally:
                storage.close()
            BrokerStorage(db_path).close()  # a second start is a no-op


class InboxAuthTests(unittest.TestCase):
    def test_operator_auth_guards_the_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unset = "env:MA_TEST_DEFINITELY_UNSET_SECRET"
            app = create_unified_app(
                BrokerConfig(
                    host="127.0.0.1", port=8443, data_dir=Path(tmp) / "data", network_mode="lan",
                    allow_loopback_dev=True, worker_token_ref=unset, hmac_secret_ref=unset,
                    dashboard_token_ref=unset,
                ),
                auto_seed_project=False, start_local_worker=False,
            )
            try:
                app.state.scheduler.register_project(sample_project_cfg(PID))
                for addr in (("10.1.2.3", 50000), ("127.0.0.1", 50000)):
                    client = TestClient(app, client=addr)
                    self.assertIn(
                        client.get("/api/live/inbox", params={"project_id": PID}).status_code, (401, 403), addr,
                    )
                client = TestClient(app, client=("10.1.2.3", 50000))
                ok = client.get(
                    "/api/live/inbox", params={"project_id": PID},
                    headers={"Authorization": f"Bearer {app.state.operator_token}"},
                )
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertEqual(ok.json()["total"], 0)
            finally:
                app.state.storage.close()

        # Local mode serves loopback only.
        with tempfile.TemporaryDirectory() as tmp:
            app = create_unified_app(
                BrokerConfig(data_dir=Path(tmp) / "data", network_mode="local"),
                auto_seed_project=False, start_local_worker=False,
            )
            try:
                app.state.scheduler.register_project(sample_project_cfg(PID))
                remote = TestClient(app, client=("10.1.2.3", 50000))
                self.assertIn(remote.get("/api/live/inbox", params={"project_id": PID}).status_code, (401, 403))
            finally:
                app.state.storage.close()


if __name__ == "__main__":
    unittest.main()
