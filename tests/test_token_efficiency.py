"""Token efficiency of the planner loop and executor fix rounds.

The planner (a Claude Code session on MCP) pays a full turn every time `await_events` returns, and keeps every
tool response in context. Executors pay for cold sessions. These tests pin the behaviour that keeps both low:
bookkeeping events never wake the planner, responses stay compact, and fix rounds resume the round-1 session.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from helpers import make_report, python_cli, sample_project_cfg, sample_studio_state, sample_task

from ma_brain.handoff_policy import build_compact_snapshot, compact_event, compact_report, compact_workers
from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_broker.scheduler import ACTIONABLE_EVENT_TYPES, BrokerScheduler
from ma_broker.scheduling.task_permission import PERMISSION_GUIDANCE
from ma_broker.server import MAX_EVENTS_PER_AWAIT, create_broker_app
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig
from ma_worker.adapters.base import ExecutionInvocation, fresh_followup_prompt
from ma_worker.adapters.agy_adapter import MAX_REFUSALS, AgyCliOrSdkAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.brain_supervisor import WAKE_PROMPT
from ma_worker.daemon import VERIFY_FIX_INTRO, WorkerDaemon, executor_role_guide

PID = "tok"


class AwaitEventsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        cfg = BrokerConfig(data_dir=Path(self._tmp.name) / "broker", allow_loopback_dev=True)
        self.storage = BrokerStorage(cfg.db_path)
        self.sched = BrokerScheduler(self.storage, cfg)
        self.sched.register_project(sample_project_cfg(PID))
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="tokens")["run_id"]
        self.app = create_broker_app(cfg, storage=self.storage, scheduler=self.sched)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def await_events(self, after: int = 0, **extra) -> dict:
        body = {"project_id": PID, "after_event_seq": after, "timeout_sec": 0.3, "coalesce_ms": 0, **extra}
        async def post() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.post("/api/v1/brain/events/await", json=body)

        resp = asyncio.run(post())
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _claim_and_heartbeat(self, task_id: str) -> dict:
        self.sched.submit_task_dag(
            project_id=PID, run_id=self.run_id,
            tasks=[sample_task(project_id=PID, run_id=self.run_id, task_id=task_id, title=f"Task {task_id}")],
        )
        (claim,) = self.sched.claim_tasks(node_id="n", executor_ids=["local-mock-1"])
        for i in range(5):
            self.sched.heartbeat_task(task_id=task_id, lease_id=claim["lease_id"], message=f"tool call {i}")
        return claim

    def test_bookkeeping_never_wakes_the_planner_but_advances_the_cursor(self) -> None:
        self._claim_and_heartbeat("t1")  # run.started, task.created, task.leased, 5x task.progress
        resp = self.await_events()
        self.assertEqual(resp["events"], [])
        self.assertTrue(resp["timed_out"])
        last_seq = self.sched.list_events_since(project_id=PID)[-1]["seq"]
        self.assertEqual(resp["last_event_seq"], last_seq, "skipped events must not be rescanned next call")

        everything = self.await_events(event_types=["*"])
        self.assertGreaterEqual(len(everything["events"]), 8, "opt-in to all events still works")

    def test_submission_wakes_the_planner_with_a_decision_ready_digest(self) -> None:
        claim = self._claim_and_heartbeat("t1")
        cursor = self.await_events()["last_event_seq"]
        self.sched.submit_report(make_report(claim, idempotency_key="ok-1"))
        resp = self.await_events(after=cursor)
        (evt,) = resp["events"]
        self.assertEqual(evt["event_type"], "task.submitted")
        digest = evt["payload"]["digest"]
        self.assertEqual(digest["gate_failures"], [])
        self.assertEqual(digest["checks"], [{"name": "unit-tests", "passed": True, "exit_code": 0}])
        self.assertEqual(digest["branch"], claim["branch"])
        compact = compact_event(evt)
        self.assertIn("digest", compact)
        self.assertLess(len(json.dumps(compact)), 900, "a review wake-up should cost a few hundred bytes")

    def test_backlog_beyond_one_reply_is_delivered_in_order_without_loss(self) -> None:
        total = MAX_EVENTS_PER_AWAIT + 7
        with self.storage.transaction() as conn:
            for i in range(total):
                self.sched._emit_event(
                    conn=conn, event_type="task.progress", severity="INFO", project_id=PID,
                    actor_kind="local_worker", actor_id="n", summary=f"noise {i}",
                )
                self.sched._emit_event(
                    conn=conn, event_type="task.failed_retryable", severity="WARN", project_id=PID,
                    actor_kind="local_worker", actor_id="n", summary=f"fail {i}",
                )
        seen: list[str] = []
        cursor = 0
        for _ in range(5):
            resp = self.await_events(after=cursor)
            if not resp["events"]:
                break
            seen += [e["summary"] for e in resp["events"]]
            self.assertLessEqual(len(resp["events"]), MAX_EVENTS_PER_AWAIT)
            cursor = resp["last_event_seq"]
        self.assertEqual(seen, [f"fail {i}" for i in range(total)])

    def test_actionable_set_covers_every_decision_point(self) -> None:
        for etype in ("task.submitted", "task.failed_exhausted", "task.merge_conflict", "run.paused_circuit_open",
                      "task.policy_blocked", "run.planning_requested", "run.dag_rejected", "brain.message",
                      "run.verification_failed"):
            self.assertIn(etype, ACTIONABLE_EVENT_TYPES)
        for etype in ("task.created", "task.leased", "task.progress", "task.escalated", "worker.online", "brain.reply",
                      "run.verifying", "run.milestone_report"):
            self.assertNotIn(etype, ACTIONABLE_EVENT_TYPES)

    def test_long_wait_keeps_the_requested_budget_up_to_one_hour(self) -> None:
        for requested, expected in ((600, 600), (7200, 3600)):
            with self.subTest(requested=requested):
                elapsed = 0.0

                async def simulate_timeout(awaitable, timeout):
                    nonlocal elapsed
                    awaitable.close()
                    elapsed += timeout
                    raise TimeoutError

                fake_clock = SimpleNamespace(time=lambda: elapsed)
                fake_asyncio = SimpleNamespace(get_running_loop=lambda: fake_clock, wait_for=simulate_timeout,
                                             TimeoutError=TimeoutError)
                with patch("ma_broker.routes.brain.asyncio", fake_asyncio):
                    response = self.await_events(timeout_sec=requested)
                self.assertEqual(elapsed, expected)
                self.assertTrue(response["timed_out"])
                self.assertEqual(self.app.state.brain_waiting, 0)

    def test_mcp_http_read_budget_outlasts_the_broker_long_wait(self) -> None:
        timeouts = []

        async def capture(request):
            timeouts.append(request.extensions["timeout"])
            return httpx.Response(200, json={})

        async def calls():
            client = BrokerBrainClient()
            await client.call("POST", "/api/v1/brain/events/await", json_body={"timeout_sec": 3600})
            await client.call("GET", "/health")

        mock_client = partial(httpx.AsyncClient, transport=httpx.MockTransport(capture))
        with patch("ma_brain.mcp_server.httpx.AsyncClient", mock_client):
            asyncio.run(calls())
        self.assertGreater(timeouts[0]["read"], 3610)
        self.assertEqual(timeouts[0]["connect"], timeouts[1]["connect"])
        self.assertEqual(timeouts[1]["read"], 310.0)


class CompactViewTests(unittest.TestCase):
    def test_snapshot_folds_cancelled_and_dropped_tasks_only_in_compact_view(self) -> None:
        snapshot = {
            "project_id": PID, "circuit_state": "CLOSED", "consecutive_failures": 0,
            "tasks_summary": [
                {"task_id": f"t{i}", "title": f"Task {i}", "target_agent": "codex-1",
                 "status": status, "attempt_no": 1}
                for i, status in enumerate(("CANCELLED", "ACCEPTED", "DROPPED", "QUEUED", "CANCELLED"))
            ],
        }
        client = BrokerBrainClient()
        mcp = create_mcp_server(client)

        async def get_snapshot(**kwargs) -> dict:
            result = await mcp.call_tool("get_project_snapshot", {"project_id": PID, **kwargs})
            return json.loads(result.content[0].text)

        with patch.object(client, "call", return_value=snapshot):
            compact = asyncio.run(get_snapshot())
            verbose = asyncio.run(get_snapshot(compact=False))

        self.assertEqual([(t["id"], t["status"]) for t in compact["tasks"]], [("t1", "ACCEPTED"), ("t3", "QUEUED")])
        self.assertEqual(compact["cancelled_tasks_collapsed"], 2)
        self.assertEqual(compact["dropped_tasks_collapsed"], 1)
        self.assertNotIn("accepted_tasks_collapsed", compact)
        self.assertEqual(verbose, snapshot)

    def test_snapshot_keeps_accepted_task_budget_rule_and_omits_zero_counts(self) -> None:
        snapshot = {
            "project_id": PID, "circuit_state": "CLOSED", "consecutive_failures": 0,
            "tasks_summary": [
                {"task_id": f"t{i}", "title": f"Task {i}", "target_agent": "codex-1",
                 "status": "ACCEPTED", "attempt_no": 1}
                for i in range(11)
            ],
        }
        compact = build_compact_snapshot(snapshot)
        self.assertEqual([t["id"] for t in compact["tasks"]], [t["task_id"] for t in snapshot["tasks_summary"]])
        self.assertNotIn("accepted_tasks_collapsed", compact)
        self.assertNotIn("cancelled_tasks_collapsed", compact)
        self.assertNotIn("dropped_tasks_collapsed", compact)
        self.assertEqual(build_compact_snapshot(snapshot, max_bytes=500), {
            **compact, "tasks": [], "accepted_tasks_collapsed": 11,
        })

    def test_the_permission_paragraph_is_constant_and_pushes_no_task_out(self) -> None:
        """It is read at the start of every turn: a change here is paid for by every planner, so make it on purpose."""
        self.assertEqual(PERMISSION_GUIDANCE, (
            "A task spec may name a `permission_level`: `read` (changes no file), `edit` (changes code, its commands "
            "have no network), `edit_net` (the same with network) or `full` (no limits on that machine). Mostly leave "
            "it out: work on code then runs with network, and reviews, checks and research read-only. Name `edit` for "
            "work that needs no network, and a higher level only when the work cannot be done without it. At a level "
            "listed for an agent in `asks_first` the task waits for the user first, because that agent cannot hold the "
            "level's limits on its machine: name it there only when the limit matters. Above an "
            "agent's `max_permission` (given here when it is not `edit_net`) the task waits until the user allows it; "
            "an agent at `read` only looks, so give it no code to change. When an agent stopped with "
            "`needs_permission`, `retry_task` with `permission_level` lets it go on from where it was."
        ))
        snapshot = {
            "project_id": PID, "circuit_state": "CLOSED", "consecutive_failures": 0,
            "tasks_summary": [
                {"task_id": f"t{i}", "title": f"Task {i}", "target_agent": "codex-1", "status": "QUEUED", "attempt_no": 1}
                for i in range(20)
            ],
        }
        self.assertEqual(
            build_compact_snapshot({**snapshot, "permission_levels": PERMISSION_GUIDANCE}, max_bytes=1200),
            {**build_compact_snapshot(snapshot, max_bytes=1200), "permission_levels": PERMISSION_GUIDANCE},
        )

    def test_a_planner_can_name_a_permission_level_in_the_tools(self) -> None:
        client = BrokerBrainClient()
        mcp = create_mcp_server(client)
        retry = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "retry_task")
        self.assertIn("`permission_level` changes what the task may do from here on.", retry.description)
        self.assertIn("permission_level", retry.input_schema["properties"])
        with patch.object(client, "call", return_value={}) as call:
            asyncio.run(mcp.call_tool("retry_task", {"project_id": PID, "task_id": "t1", "permission_level": "edit_net"}))
        self.assertEqual(call.call_args.kwargs.get("json_body", call.call_args.args[-1])["permission_level"], "edit_net")

    def test_pending_planning_runs_fit_the_snapshot_budget(self) -> None:
        snapshot = {
            "project_id": PID, "circuit_state": "CLOSED", "consecutive_failures": 0,
            "pending_planning_runs": [
                {"run_id": f"run-{i}", "title": "规划" * 100, "goal": "long goal"} for i in range(12)
            ],
        }
        self.assertEqual(len(build_compact_snapshot(snapshot)["pending_planning_runs"]), 10)
        compact = build_compact_snapshot(snapshot, max_bytes=500)
        self.assertEqual(compact["pending_planning_runs"], [{"run_id": "run-0", "title": "规划" * 30}])
        self.assertLessEqual(len(json.dumps(compact, ensure_ascii=False).encode("utf-8")), 500)

    def test_capacity_description_and_compact_probe(self) -> None:
        client = BrokerBrainClient()
        mcp = create_mcp_server(client)
        tool = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "get_capacity")
        self.assertEqual(tool.description, (
            "Check agent availability, remaining quota by window and reset times once before planning a batch. "
            "`verbose` returns raw account probes."
        ))
        raw = {"agents": [{
            "agent_id": "a", "node_id": "pc", "type": "agy", "claimable": True,
            "account": {"source": "agy usage", "checked_at": "2025-01-01T00:00:00Z",
                        "windows": [{"name": "Pro weekly", "remaining_percent": None, "resets_at": None}]},
        }]}
        with patch.object(client, "call", return_value=raw):
            compact = asyncio.run(mcp.call_tool("get_capacity", {})).structured_content
            verbose = asyncio.run(mcp.call_tool("get_capacity", {"verbose": True})).structured_content
        self.assertEqual(verbose, raw)
        self.assertEqual(compact, {"agents": [{
            "agent_id": "a", "node_id": "pc", "type": "agy", "claimable": True,
            "observed_at": "2025-01-01T00:00:00Z", "stale": True, "windows": [{"name": "Pro weekly"}],
        }]})

    def test_workers_view_drops_discovery_metadata(self) -> None:
        raw = {
            "workers": [
                {
                    "schema_version": "1.0", "node_id": "pc", "node_status": "ONLINE", "host_os": "linux",
                    "reported_at": "x", "venv_python": "/opt/venv/bin/python",
                    "command_inventory": {"python": "/opt/venv/bin/python", "git": "/usr/bin/git"},
                    "executors": [
                        {
                            "agent_id": "codex-1", "executor_type": "codex", "health": "READY",
                            "health_detail": "Resolved binary: /usr/bin/codex", "capabilities": ["code_edit"],
                            "current_load": 1, "max_concurrency": 2, "supported_sandboxes": ["workspace-write"],
                            "ceiling": "edit", "permission_gaps": {"read": [], "edit": ["write"]},
                            "available_models": [f"m{i}" for i in range(30)],
                        }
                    ],
                    "discovered_tools": [{"name": f"tool{i}", "available": False, "detail": "x" * 80} for i in range(6)],
                }
            ]
        }
        view = compact_workers(raw)
        node = view["workers"][0]
        self.assertEqual(node["host_os"], "linux")
        self.assertEqual(node["shell"], "sh")
        ex = node["executors"][0]
        self.assertEqual(ex["agent_id"], "codex-1")
        self.assertNotIn("worker_id", ex)
        self.assertEqual(ex["load"], "1/2")
        self.assertNotIn("max_permission", ex, "it is set per project, and this view knows no project")
        self.assertNotIn("permission_gaps", ex, "that is the operator's to judge")
        self.assertNotIn("health_detail", ex, "only shown when the executor is not READY")
        self.assertEqual(len(ex["available_models"]), 8)
        dumped = json.dumps(view)
        for hidden in ("discovered_tools", "command_inventory", "venv_python", "/opt/venv", "/usr/bin"):
            self.assertNotIn(hidden, dumped)
        self.assertLess(len(dumped), len(json.dumps(raw)) / 2)

    def test_workers_view_exposes_host_os_and_effective_shell_per_node(self) -> None:
        raw = {
            "workers": [
                {"node_id": "win-1", "node_status": "ONLINE", "host_os": "windows", "executors": []},
                {"node_id": "lin-1", "node_status": "ONLINE", "host_os": "linux", "executors": []},
                {"node_id": "mac-1", "node_status": "ONLINE", "host_os": "macos", "executors": []},
                {"node_id": "missing-1", "node_status": "ONLINE", "executors": []},
                {"node_id": "other-1", "node_status": "ONLINE", "host_os": "freebsd", "executors": []},
            ]
        }
        nodes = {n["node_id"]: (n["host_os"], n["shell"]) for n in compact_workers(raw)["workers"]}
        self.assertEqual(
            nodes,
            {
                "win-1": ("windows", "cmd.exe"),
                "lin-1": ("linux", "sh"),
                "mac-1": ("macos", "sh"),
                "missing-1": ("unknown", "unknown"),
                "other-1": ("freebsd", "unknown"),
            },
        )

    def test_report_view_bounds_output_and_drops_artifacts(self) -> None:
        report = {
            "task_id": "t", "attempt_no": 1, "agent_id": "codex-1", "status": "FAILED_VERIFICATION", "summary": "s",
            "git": {"branch": "b", "head_commit": "c", "pushed": True, "diff_stats": {},
                    "changed_files": [{"path": f"f{i}"} for i in range(80)]},
            "verification_results": [{"name": "unit", "required": True, "passed": False, "exit_code": 1,
                                      "output_tail": "x" * 10_000}],
            "hygiene_checks": {}, "artifacts": [{"path": "/very/long/path" * 10}] * 20,
        }
        view = compact_report(report)
        self.assertEqual(view["agent_id"], "codex-1")
        self.assertNotIn("worker_id", view)
        self.assertEqual(len(view["verification_results"][0]["output_tail"]), 1500)
        self.assertEqual(len(view["git"]["changed_files"]), 50)
        self.assertEqual(view["git"]["changed_files_truncated"], 80)
        self.assertEqual(view["artifact_count"], 20)
        self.assertNotIn("artifacts", view)

    def test_compact_event_keeps_agent_names(self) -> None:
        current = compact_event({"payload": {"agent_id": "codex-1", "target_agent": "agy-1"}})
        self.assertEqual(current["agent_id"], "codex-1")
        self.assertEqual(current["target_agent"], "agy-1")


FAKE_CODEX = textwrap.dedent(
    """\
    import json, os, sys
    stdin = sys.stdin.read()
    with open(os.environ["FAKE_CODEX_LOG"], "a") as fh:
        fh.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin}}) + "\\n")
    if "resume" in sys.argv[1:] and os.environ.get("FAKE_CODEX_RESUME_FAILS"):
        # What a real failed resume looks like: a log line on stderr (merged into stdout), an error event, exit 1.
        print("2026-12-03T08:32:01Z ERROR codex_core: thread th-round1 not found", file=sys.stderr, flush=True)
        print(json.dumps({{"type": "turn.failed", "error": {{"message": "thread not found"}}}}), flush=True)
        sys.exit(1)
    if os.environ.get("FAKE_CODEX_FAILS"):
        print("2026-12-03T08:32:01Z ERROR rmcp::transport::worker: unrelated connector noise", file=sys.stderr, flush=True)
        print(json.dumps({{"type": "turn.failed", "error": {{"message": "workspace routing discovery failed"}}}}), flush=True)
        print("2026-12-03T08:32:02Z WARN codex_core: shutting down", file=sys.stderr, flush=True)
        sys.exit(1)
    if not os.environ.get("FAKE_CODEX_NO_THREAD"):
        print(json.dumps({{"type": "thread.started", "thread_id": "th-round1"}}))
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "done"}}}}))
    """
)


class FixRoundTests(unittest.TestCase):
    """A local fix round must keep the task: resume the round-1 session, or resend the full task."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        fake = root / "bin" / "codex"
        fake.parent.mkdir()
        fake.write_text(FAKE_CODEX.format(), encoding="utf-8")
        self.enterContext(python_cli(fake))
        self.log = root / "calls.jsonl"
        os.environ["FAKE_CODEX_LOG"] = str(self.log)
        self.addCleanup(os.environ.pop, "FAKE_CODEX_LOG", None)
        for var in ("FAKE_CODEX_NO_THREAD", "FAKE_CODEX_RESUME_FAILS", "FAKE_CODEX_FAILS"):
            self.addCleanup(os.environ.pop, var, None)
        (root / "wt").mkdir()
        (root / "art").mkdir()
        prompt = root / "art" / "prompt.md"
        prompt.write_text("ROLE GUIDE\n\n# Task Assignment: t1 — implement the adder", encoding="utf-8")
        self.inv = ExecutionInvocation(
            task_id="t1", attempt_no=1, lease_id="l1", worktree_path=root / "wt", prompt_file=prompt,
            output_summary_path=root / "art" / "summary.json", artifact_dir=root / "art", timeout_sec=30,
        )
        self.adapter = CodexCliAdapter(codex_bin=str(fake))

    async def _run_two_rounds(self) -> list[str]:
        handle = await self.adapter.start(self.inv)
        async for _ in self.adapter.stream_events(handle):
            pass
        kinds = []
        handle = await self.adapter.send_followup(handle, "[unit-tests] exit=1\nassert 5 == -1")
        async for ev in self.adapter.stream_events(handle):
            kinds.append(ev.kind)
        return kinds

    def calls(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_fix_round_resumes_the_round_one_thread(self) -> None:
        asyncio.run(self._run_two_rounds())
        first, second = self.calls()
        self.assertNotIn("resume", first["argv"])
        self.assertIn("resume", second["argv"])
        self.assertIn("th-round1", second["argv"])
        self.assertIn("assert 5 == -1", second["stdin"])
        self.assertIn(str(self.inv.output_summary_path), second["stdin"], "the fix round must refresh the summary")
        self.assertNotIn("ROLE GUIDE", second["stdin"], "a resumed thread already has the task; don't resend it")

    def test_codex_runs_without_persisting_trust_and_resume_keeps_write_access(self) -> None:
        asyncio.run(self._run_two_rounds())
        first, second = self.calls()
        for call in (first, second):
            self.assertNotIn("--trust", call["argv"], "--trust writes to the user's config and trusts branch content")
        self.assertIn("workspace-write", first["argv"])
        overrides = [second["argv"][i + 1] for i, arg in enumerate(second["argv"]) if arg == "-c"]
        self.assertIn('sandbox_mode="workspace-write"', overrides, "an untrusted resume defaults to read-only")
        roots = [o for o in overrides if o.startswith("sandbox_workspace_write.writable_roots=")]
        self.assertEqual(
            roots, [f"sandbox_workspace_write.writable_roots={json.dumps([str(self.inv.output_summary_path.parent)])}"]
        )

    def test_fix_round_without_a_session_resends_the_whole_task(self) -> None:
        os.environ["FAKE_CODEX_NO_THREAD"] = "1"
        asyncio.run(self._run_two_rounds())
        _, second = self.calls()
        self.assertNotIn("resume", second["argv"])
        self.assertIn("implement the adder", second["stdin"], "a fresh session must still know the task")
        self.assertIn("assert 5 == -1", second["stdin"])

    def test_failed_resume_falls_back_even_when_codex_logs_an_error_first(self) -> None:
        os.environ["FAKE_CODEX_RESUME_FAILS"] = "1"
        kinds = asyncio.run(self._run_two_rounds())
        _, resumed, fresh = self.calls()
        self.assertIn("resume", resumed["argv"])
        self.assertNotIn("resume", fresh["argv"])
        self.assertIn("implement the adder", fresh["stdin"])
        self.assertIn("assert 5 == -1", fresh["stdin"])
        self.assertEqual(kinds[-1], "finished")
        self.assertEqual(self.adapter.current_load, 0)

    def test_failed_run_reports_codex_error_not_log_noise(self) -> None:
        os.environ["FAKE_CODEX_FAILS"] = "1"

        async def run_once():
            handle = await self.adapter.start(self.inv)
            kinds = [ev.kind async for ev in self.adapter.stream_events(handle)]
            return kinds, await self.adapter.collect_summary(handle)

        kinds, summary = asyncio.run(run_once())
        self.assertEqual(kinds[-1], "failed")
        self.assertEqual(summary.summary, "workspace routing discovery failed")


FAKE_AGY = textwrap.dedent(
    """\
    import json, os, sys
    argv = sys.argv[1:]
    if "/config" in argv:  # real agy 1.6.2: a local command, no model call
        if os.environ.get("FAKE_AGY_NO_SANDBOX"):
            print(
                "warning: --mode auto is not available: cannot create the sandbox's user namespace: "
                "operation not permitted (EPERM); continuing in the default mode.", file=sys.stderr,
            )
        print("agentMode\\tauto\\nenableTerminalSandbox\\tfalse")
        sys.exit(0)
    with open(os.environ["FAKE_AGY_LOG"], "a") as fh:
        fh.write(json.dumps({{"argv": argv}}) + "\\n")
    if "--resume" in argv and os.environ.get("FAKE_AGY_RESUME_FAILS"):
        # e.g. the conversation expired: an error log line (stderr is merged into stdout), no agent output
        print("Error: conversation conv-round1 not found", file=sys.stderr, flush=True)
        sys.exit(1)
    print(json.dumps({{"event": "init", "conversation_id": "conv-round1"}}))
    usage = {{}}
    if os.environ.get("FAKE_AGY_USAGE"):
        # real agy 1.6.2: each step reports its own tokens, the result the whole conversation's so far (B48)
        step = {{"input_tokens": 100, "output_tokens": 10, "thinking_tokens": 4, "cache_read_tokens": 900}}
        rounds = len(open(os.environ["FAKE_AGY_LOG"]).readlines())
        usage = {{"num_turns": rounds, "usage": {{key: value * 2 * rounds for key, value in step.items()}}}}
        for index in (1, 1, 3):  # one step reported twice
            print(json.dumps({{"event": "step_update", "conversation_id": "conv-round1", "step_update": {{
                "step_index": index, "step_type": "agent_response", "state": "DONE", "usage": step}}}}))
        print(json.dumps({{"event": "result", "result": {{"response": "", "status": "SUCCESS", **usage}}}}), flush=True)
    refused_rounds = int(os.environ.get("FAKE_AGY_DENIED_ROUNDS") or 99)
    if os.environ.get("FAKE_AGY_DENIED") and len(open(os.environ["FAKE_AGY_LOG"]).readlines()) <= refused_rounds:
        # real agy 1.5.23 wording when a headless run hits a permission it cannot prompt for; exit code stays 0
        denied = os.environ["FAKE_AGY_DENIED"]
        if denied == "1":
            denied = (
                'jetski: no output produced — a tool required the "write_file" permission that headless mode '
                'cannot prompt for, so it was auto-denied.'
            )
        print(denied, file=sys.stderr, flush=True)
        sys.exit(0)
    print(json.dumps({{"event": "result", "result": {{"response": "done", "status": "DONE", **usage}}}}))
    """
)


class AgyFixRoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        fake = root / "bin" / "agy"
        fake.parent.mkdir()
        fake.write_text(FAKE_AGY.format(), encoding="utf-8")
        self.enterContext(python_cli(fake))
        self.log = root / "calls.jsonl"
        os.environ["FAKE_AGY_LOG"] = str(self.log)
        self.addCleanup(os.environ.pop, "FAKE_AGY_LOG", None)
        self.addCleanup(os.environ.pop, "FAKE_AGY_RESUME_FAILS", None)
        (root / "wt").mkdir()
        (root / "art").mkdir()
        prompt = root / "art" / "prompt.md"
        prompt.write_text("ROLE GUIDE\n\n# Task Assignment: t1 — build the login page", encoding="utf-8")
        self.inv = ExecutionInvocation(
            task_id="t1", attempt_no=1, lease_id="l1", worktree_path=root / "wt", prompt_file=prompt,
            output_summary_path=root / "art" / "summary.json", artifact_dir=root / "art", timeout_sec=30,
        )
        self.adapter = AgyCliOrSdkAdapter(agy_bin=str(fake))
        # Whatever this machine runs: only the fake CLI says whether there is a sandbox.
        self.enterContext(patch("ma_worker.adapters.agy_adapter._windows_build", lambda: None))

    async def _run_two_rounds(self) -> list[str]:
        kinds: list[str] = []
        handle = await self.adapter.start(self.inv)
        async for _ in self.adapter.stream_events(handle):
            pass
        handle = await self.adapter.send_followup(handle, "[e2e] exit=1\nbutton not found")
        async for ev in self.adapter.stream_events(handle):
            kinds.append(ev.kind)
        return kinds

    def calls(self) -> list[list[str]]:
        return [json.loads(line)["argv"] for line in self.log.read_text().splitlines()]

    @staticmethod
    def prompt_of(argv: list[str]) -> str:
        return argv[argv.index("-p") + 1]

    def test_fix_round_resumes_the_round_one_conversation(self) -> None:
        asyncio.run(self._run_two_rounds())
        first, second = self.calls()
        self.assertNotIn("--resume", first)
        self.assertEqual(second[second.index("--resume") + 1], "conv-round1")
        self.assertIn("button not found", self.prompt_of(second))
        self.assertNotIn("ROLE GUIDE", self.prompt_of(second))

    def test_runs_confined_without_skipping_permissions(self) -> None:
        asyncio.run(self._run_two_rounds())
        for argv in self.calls():
            self.assertNotIn("--dangerously-skip-permissions", argv)
            self.assertIn("--sandbox", argv)
            self.assertEqual(argv[argv.index("--mode") + 1], "accept-edits")
            settings = json.loads(argv[argv.index("--settings") + 1])
            # B169: with a `command(*)` rule AGY also approves commands that ask to leave the sandbox.
            self.assertEqual(settings["toolPermission"], "proceed-in-sandbox")
            allow = settings["permissions"]["allow"]
            self.assertEqual(allow[:2], ["mcp(ma-env/*)", "read_url(*)"])  # B73; the sandbox's network (B189)
            # agy 1.6.4: without such a rule its commands cannot write the worktree. An older Broker names no level.
            own = [f"write_file({path})" for path in (self.inv.worktree_path, self.inv.artifact_dir)]
            self.assertEqual([rule for rule in allow[2:] if not rule.startswith("read_file(")], own)
            self.assertEqual(argv[argv.index("--add-dir") + 1], str(self.inv.artifact_dir))

    def test_without_a_sandbox_commands_stay_allowed_and_the_profile_says_so(self) -> None:
        # There AGY refuses every command under `proceed-in-sandbox`.
        os.environ["FAKE_AGY_NO_SANDBOX"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_AGY_NO_SANDBOX", None)
        asyncio.run(self._run_two_rounds())
        for argv in self.calls():
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertEqual(settings, {"permissions": {"allow": ["command(*)", "mcp(ma-env/*)", "read_url(*)"]}})
        self.assertNotIn("sandbox", self.prompt_of(self.calls()[0]))
        with patch("ma_worker.adapters.agy_adapter.shutil.which", lambda name, *a, **k: name):
            detail = asyncio.run(self.adapter.probe()).health_detail
        self.assertIn("without a sandbox on this machine: cannot create the sandbox's user namespace", detail)

    def _at_level(self, level: str) -> tuple[list[str], dict]:
        """The rounds of a run at a level: whether each asked for the sandbox, and the settings, equal for both."""
        self.inv = replace(self.inv, sandbox_mode="workspace-write", permission_level=level)
        asyncio.run(self._run_two_rounds())
        first, second = self.calls()[-2:]
        settings = [json.loads(argv[argv.index("--settings") + 1]) for argv in (first, second)]
        self.assertEqual(settings[0], settings[1])
        return ["--sandbox" in argv for argv in (first, second)], settings[0]

    def test_a_level_decides_the_network_the_writable_directories_and_the_sandbox(self) -> None:
        own = [f"write_file({path})" for path in (self.inv.worktree_path, self.inv.artifact_dir)]
        for level, network in (("edit", []), ("edit_net", ["read_url(*)"])):
            sandbox, settings = self._at_level(level)
            allow = [rule for rule in settings["permissions"]["allow"] if not rule.startswith("read_file(")]
            self.assertEqual((sandbox, settings["toolPermission"]), ([True, True], "proceed-in-sandbox"))
            self.assertEqual(allow, ["mcp(ma-env/*)", *network, *own])
        sandbox, settings = self._at_level("full")  # the one run that takes `command(*)` where there is a sandbox
        self.assertEqual((sandbox, "toolPermission" in settings), ([False, False], False))
        self.assertLessEqual({"command(*)", "write_file(*)", "read_url(*)"}, set(settings["permissions"]["allow"]))
        self.assertNotIn("Command sandbox", self.prompt_of(self.calls()[-2]))
        self.assertEqual(self._at_level("read")[1]["permissions"]["allow"][:2], ["mcp(ma-env/*)", "read_url(*)"])
        with patch("ma_worker.adapters.agy_adapter.shutil.which", lambda name, *a, **k: name):
            gaps = asyncio.run(self.adapter.probe()).permission_gaps
        self.assertEqual(gaps, {"read": [], "edit": [], "edit_net": [], "full": []})

    def test_levels_without_a_sandbox_report_what_they_cannot_hold(self) -> None:
        os.environ["FAKE_AGY_NO_SANDBOX"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_AGY_NO_SANDBOX", None)
        self.assertEqual(self._at_level("edit")[1], {"permissions": {"allow": ["command(*)", "mcp(ma-env/*)"]}})
        self.assertIn("read_url(*)", self._at_level("edit_net")[1]["permissions"]["allow"])
        with patch("ma_worker.adapters.agy_adapter.shutil.which", lambda name, *a, **k: name):
            gaps = asyncio.run(self.adapter.probe()).permission_gaps
        self.assertEqual(gaps, {"read": ["write"], "edit": ["write", "network"], "edit_net": ["write"], "full": []})

    def test_a_proxy_in_the_git_configuration_is_named_in_the_prompt(self) -> None:
        worktree = self.inv.worktree_path
        subprocess.run(["git", "init", "-q", "."], cwd=worktree, check=True)
        for value, noted in (("", False), ("http://127.0.0.1:12080", True)):
            subprocess.run(["git", "config", "http.proxy", value], cwd=worktree, check=True)
            asyncio.run(self._run_two_rounds())
            first, second = self.calls()[-2:]
            self.assertEqual("-c http.proxy=" in self.prompt_of(first), noted)
            self.assertNotIn("-c http.proxy=", self.prompt_of(second), "the session has read it")

    def test_windows_before_11_24h2_has_no_sandbox(self) -> None:
        for build, missing in ((19045, "it needs Windows 11 24H2 or later"), (26100, "")):
            with patch("ma_worker.adapters.agy_adapter._windows_build", lambda build=build: build):
                self.assertEqual(asyncio.run(AgyCliOrSdkAdapter(agy_bin=self.adapter.agy_bin).sandbox_missing()), missing)

    def test_resumed_rounds_count_only_their_own_tokens(self) -> None:
        # B48: the refused process and the one that goes on after it are round 1; the fix round is a third process.
        os.environ.update(FAKE_AGY_USAGE="1", FAKE_AGY_DENIED="1", FAKE_AGY_DENIED_ROUNDS="1")
        for name in ("FAKE_AGY_USAGE", "FAKE_AGY_DENIED", "FAKE_AGY_DENIED_ROUNDS"):
            self.addCleanup(os.environ.pop, name, None)

        async def rounds() -> list[dict]:
            handle = await self.adapter.start(self.inv)
            used = []
            for feedback in ("[e2e] exit=1", None):
                async for _ in self.adapter.stream_events(handle):
                    pass
                used.append(handle.backend_ref["usage"])
                if feedback:
                    handle = await self.adapter.send_followup(handle, feedback)
            return used

        one = {"input_tokens": 200, "output_tokens": 20, "cache_read_tokens": 1800, "reasoning_tokens": 8, "num_turns": 1}
        self.assertEqual(asyncio.run(rounds()), [{key: value * 2 for key, value in one.items()}, one])
        self.assertEqual(len(self.calls()), 3)

    def test_a_refused_action_does_not_end_the_run(self) -> None:
        os.environ.update(FAKE_AGY_DENIED="1", FAKE_AGY_DENIED_ROUNDS="1")
        for name in ("FAKE_AGY_DENIED", "FAKE_AGY_DENIED_ROUNDS"):
            self.addCleanup(os.environ.pop, name, None)

        async def run_once():
            handle = await self.adapter.start(self.inv)
            kinds = [ev.kind async for ev in self.adapter.stream_events(handle)]
            return kinds, await self.adapter.collect_summary(handle)

        kinds, summary = asyncio.run(run_once())
        first, second = self.calls()
        self.assertEqual(second[second.index("--resume") + 1], "conv-round1")
        self.assertIn("was refused", self.prompt_of(second))
        self.assertIn(str(self.inv.output_summary_path), self.prompt_of(second))
        self.assertEqual((kinds[-1], kinds.count("failed")), ("finished", 0))
        self.assertEqual(summary.executor_status, "SUCCESS")
        self.assertEqual(self.adapter.current_load, 0)

    def test_denied_action_fails_the_run_despite_exit_zero(self) -> None:
        os.environ["FAKE_AGY_DENIED"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_AGY_DENIED", None)

        async def run_once():
            handle = await self.adapter.start(self.inv)
            kinds = [ev.kind async for ev in self.adapter.stream_events(handle)]
            return kinds, await self.adapter.collect_summary(handle)

        kinds, summary = asyncio.run(run_once())
        self.assertEqual(len(self.calls()), 1 + MAX_REFUSALS)
        self.assertEqual(kinds[-1], "failed")
        self.assertEqual(summary.executor_status, "FAILED_EXECUTOR")
        self.assertIn("auto-denied", summary.summary)
        self.assertEqual(self.adapter.current_load, 0)

    def test_denied_action_prepends_safe_advice(self) -> None:
        self.addCleanup(os.environ.pop, "FAKE_AGY_DENIED", None)
        real_read_denied = (
            'jetski: no output produced — a tool required the "read_file" permission that headless mode '
            'cannot prompt for, so it was auto-denied. Add an allow-rule under permissions.allow in '
            'settings.json (e.g. read_file(<target>)). Alternatively, re-run with '
            '--dangerously-skip-permissions to auto-approve all tools.'
        )
        cases = [
            (
                "real_read_placeholder",
                real_read_denied,
                "read_file",
                None,
                "read",
            ),
            (
                "read_posix_path",
                real_read_denied.replace("read_file(<target>)", "read_file(/data/spec.md)"),
                "read_file",
                "/data/spec.md",
                "read",
            ),
            (
                "read_windows_path_with_spaces",
                real_read_denied.replace(
                    "read_file(<target>)", r"read_file(C:\Users\me\My Docs\spec.md)"
                ),
                "read_file",
                r"C:\Users\me\My Docs\spec.md",
                "read",
            ),
            (
                "write_file_denied",
                real_read_denied.replace('"read_file"', '"write_file"').replace(
                    "read_file(<target>)", "write_file(/etc/hosts)"
                ),
                "write_file",
                "/etc/hosts",
                "write",
            ),
            (
                "mcp_denied",
                real_read_denied.replace('"read_file"', '"mcp"').replace(
                    "read_file(<target>)", "mcp(other/tool)"
                ),
                "mcp",
                None,
                "other",
            ),
            (
                "unknown_action",
                "jetski: no output produced — tool call was auto-denied.",
                None,
                None,
                "other",
            ),
        ]

        async def run_once():
            handle = await self.adapter.start(self.inv)
            kinds = [ev.kind async for ev in self.adapter.stream_events(handle)]
            return handle, kinds, await self.adapter.collect_summary(handle)

        for name, raw, action, expected_path, kind in cases:
            with self.subTest(name=name):
                os.environ["FAKE_AGY_DENIED"] = raw
                handle, kinds, summary = asyncio.run(run_once())
                self.assertEqual(kinds[-1], "failed")
                self.assertEqual(summary.executor_status, "FAILED_EXECUTOR")
                self.assertEqual(handle.backend_ref["permission_denied"], raw)
                self.assertTrue(summary.summary.endswith(raw))
                prefix = summary.summary[: -len(raw)]
                self.assertTrue(prefix.strip())
                self.assertIn("do not skip permission checks", prefix.lower())
                self.assertNotIn("<target>", prefix)
                self.assertNotIn("settings.json", prefix)
                self.assertNotIn("outside the task workspace", prefix.lower())
                if action:
                    self.assertIn(action, prefix)
                else:
                    self.assertIn("an action", prefix.lower())
                if expected_path:
                    self.assertIn(expected_path, prefix)
                if kind == "read":
                    self.assertIn("workspace", prefix.lower())
                    self.assertIn("task description", prefix.lower())
                elif kind == "write":
                    self.assertIn("workspace", prefix.lower())
                    self.assertIn("read-only", prefix.lower())
                    self.assertNotIn("task description", prefix.lower())
                    self.assertNotIn("place the needed file", prefix.lower())
                else:
                    self.assertNotIn("workspace", prefix.lower())
                    self.assertNotIn("other/tool", prefix)
                    self.assertIn("not allow", prefix.lower())

        for argv in self.calls():
            self.assertNotIn("--dangerously-skip-permissions", argv)
            self.assertIn("--sandbox", argv)
            self.assertEqual(argv[argv.index("--mode") + 1], "accept-edits")
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertNotIn("command(*)", settings["permissions"]["allow"])

    def test_failed_resume_falls_back_to_a_fresh_run_with_the_whole_task(self) -> None:
        os.environ["FAKE_AGY_RESUME_FAILS"] = "1"
        kinds = asyncio.run(self._run_two_rounds())
        _, resumed, fresh = self.calls()
        self.assertIn("--resume", resumed)
        self.assertNotIn("--resume", fresh)
        self.assertIn("build the login page", self.prompt_of(fresh))
        self.assertIn("button not found", self.prompt_of(fresh))
        self.assertEqual(kinds[-1], "finished", "the fallback run's result is what counts")
        self.assertEqual(self.adapter.current_load, 0, "load accounting survives the fallback")


class TopologyPromptStabilityTests(unittest.TestCase):
    def test_compiled_topology_block_ignores_live_agent_status(self) -> None:
        """The block lands in agents' instruction files; runtime churn must not change it (or its hash)."""
        import copy

        from ma_studio.compiler import compile_canvas_prompts

        state = sample_studio_state()
        brain = next(a for a in state["inventory"]["agents"] if a["id"] == "local-codex")
        brain["role"] = "brain"
        hints = {"multi-agent": "/broker/repos/multi-agent.git"}
        before = compile_canvas_prompts(state, brain_repo_hint=hints)
        busy = copy.deepcopy(state)
        for agent in busy["inventory"]["agents"]:
            agent.setdefault("status", {})["state"] = "RUNNING"
        after = compile_canvas_prompts(busy, brain_repo_hint=hints)
        self.assertTrue(before)
        self.assertEqual(before, after)


class ExecutorPromptOrderTests(unittest.TestCase):
    def test_verification_commands_in_initial_and_fresh_prompts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daemon = WorkerDaemon(WorkerConfig(node_id="n", local_root=root / "w"), adapters={})
            spec = sample_task(project_id=PID, run_id="r", task_id="t1", title="Title t1")
            commands = spec["verification"]["commands"]
            commands.append({"name": "style", "cmd": "python -m ruff check .", "cwd_relative": "src"})
            prompt_args = dict(
                task_spec=spec, executor_type="codex", worktree_path=root / "wt",
                artifact_dir=root, output_summary_path=root / "s.json",
            )
            prompt_file = daemon._render_prompt_file(**prompt_args)
            invocation = ExecutionInvocation(
                task_id="t1", attempt_no=1, lease_id="l1", worktree_path=root / "wt",
                prompt_file=prompt_file, output_summary_path=root / "s.json", artifact_dir=root,
            )
            initial = prompt_file.read_text(encoding="utf-8")
            self_check_guidance = (
                "`python` in these commands is the Worker's interpreter, whose directory is first on your PATH. "
                "Run the commands exactly as shown for self-checks. Avoid absolute interpreter paths, environment "
                "variable prefixes, pipes, `timeout` wrappers, and extra interpreter flags such as `-B`, since "
                "some unattended executors reject altered commands."
            )
            for prompt in (initial, fresh_followup_prompt(invocation, "Try again")):
                self.assertIn("## Verification Commands", prompt)
                self.assertIn("After you exit, the Worker runs these commands itself", prompt)
                self.assertIn("must exit with code 0", prompt)
                self.assertIn("- **unit-tests** `python -m pytest -q`\n", prompt)
                self.assertIn(
                    "- **style** `python -m ruff check .` (working directory `src`)\n\n" + self_check_guidance,
                    prompt,
                )
            self.assertIn("## Fix Round (Priority)", fresh_followup_prompt(invocation, "Try again"))

            commands.clear()
            empty_prompt = daemon._render_prompt_file(**prompt_args).read_text(encoding="utf-8")
            self.assertNotIn("## Verification Commands", empty_prompt)
            self.assertNotIn(self_check_guidance, empty_prompt)

    def test_worker_prompt_text_is_english(self) -> None:
        """F39a: the role guides, task prompt, fix-round lead-in and Brain wake prompt carry no Chinese text."""
        cjk = re.compile(r"[　-〿一-鿿＀-￯]")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daemon = WorkerDaemon(WorkerConfig(node_id="n", local_root=root / "w"), adapters={})
            for executor_type in ("codex", "claude_code", "agy", "custom"):
                for task_type in ("IMPLEMENT", "REVIEW"):
                    spec = sample_task(project_id=PID, run_id="r", task_id="t1", title="Title")
                    spec["task_type"] = task_type
                    spec["verification"]["commands"].append({"name": "lint", "cmd": "ruff .", "cwd_relative": "src"})
                    prompt = daemon._render_prompt_file(
                        task_spec=spec, executor_type=executor_type, worktree_path=root / "wt",
                        artifact_dir=root, output_summary_path=root / "s.json",
                    ).read_text(encoding="utf-8")
                    self.assertIsNone(cjk.search(prompt), (executor_type, task_type, cjk.search(prompt)))
                    self.assertEqual("## Reviewer Duties" in prompt, task_type == "REVIEW")
        for text in (VERIFY_FIX_INTRO, WAKE_PROMPT):
            self.assertIsNone(cjk.search(text))
        self.assertIn("# Executor Guide (Claude Code)", executor_role_guide("claude_code"))
        self.assertIn("# Executor Guide (Codex)", executor_role_guide("codex"))
        self.assertIn("# Executor Guide (AGY)", executor_role_guide("agy"))
        self.assertIn("# Executor Guide (Codex)", executor_role_guide("custom"))

    def test_static_role_guide_is_the_prompt_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daemon = WorkerDaemon(WorkerConfig(node_id="n", local_root=root / "w"), adapters={})
            prompts = []
            for tid in ("t1", "t2"):
                spec = sample_task(project_id=PID, run_id="r", task_id=tid, title=f"Title {tid}")
                (root / tid).mkdir()
                path = daemon._render_prompt_file(
                    task_spec=spec, executor_type="codex", worktree_path=root / tid / "wt",
                    artifact_dir=root / tid, output_summary_path=root / tid / "s.json",
                )
                prompts.append(path.read_text(encoding="utf-8"))
            guide = (Path(__file__).resolve().parents[1] / "src" / "ma_worker" / "templates" / "AGENTS.md").read_text(encoding="utf-8")
            for p in prompts:
                self.assertTrue(p.startswith(guide), "role guide must come first so providers can cache it")
            shared = os.path.commonprefix(prompts)
            self.assertGreaterEqual(len(shared), len(guide), "two different tasks share the whole guide as prefix")


if __name__ == "__main__":
    unittest.main()
