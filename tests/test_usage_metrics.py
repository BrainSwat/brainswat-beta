"""F32: executor usage (tokens, turns, cost) is parsed per CLI, summed per attempt and rolled up per task and run."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from helpers import make_report
from test_invariants import PID, InvariantTestCase

from ma_core.schemas import validate_payload
from ma_core.usage import add_usage
from ma_worker.adapters.agy_adapter import agy_result_usage
from ma_worker.adapters.base import ExecutionHandle, ExecutionInvocation
from ma_worker.adapters.claude_code_adapter import claude_result_usage
from ma_worker.adapters.codex_adapter import CodexCliAdapter, codex_turn_usage
from ma_worker.brain_turns import TurnUsage
from ma_worker.daemon import _take_round_usage


def test_claude_result_usage_reads_tokens_turns_and_cost():
    # Shape of a real `claude -p --output-format stream-json` result event (2026-12-07).
    result = {
        "type": "result", "subtype": "success", "num_turns": 4, "total_cost_usd": 0.0421,
        "usage": {
            "input_tokens": 12, "output_tokens": 900, "cache_read_input_tokens": 30000,
            "cache_creation_input_tokens": 2000, "output_tokens_details": {"thinking_tokens": 300},
            "server_tool_use": {"web_search_requests": 0},
        },
    }
    assert claude_result_usage(result) == {
        "input_tokens": 12, "output_tokens": 900, "cache_read_tokens": 30000, "cache_write_tokens": 2000,
        "reasoning_tokens": 300, "num_turns": 4, "cost_usd": 0.0421,
    }
    assert claude_result_usage({"type": "result"}) == {}


def test_codex_splits_cached_input_out_of_input_tokens():
    usage = {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 50, "reasoning_output_tokens": 20}
    assert add_usage({}, codex_turn_usage(usage)) == {
        "input_tokens": 200, "cache_read_tokens": 800, "output_tokens": 50, "reasoning_tokens": 20, "num_turns": 1,
    }
    assert codex_turn_usage(None) == {}


def test_agy_result_usage():
    result = {"status": "OK", "num_turns": 3, "usage": {
        "input_tokens": 40, "output_tokens": 7, "thinking_tokens": 5, "cache_read_tokens": 90, "total_tokens": 142,
    }}
    assert agy_result_usage(result) == {
        "input_tokens": 40, "output_tokens": 7, "cache_read_tokens": 90, "reasoning_tokens": 5, "num_turns": 3,
    }
    assert agy_result_usage("broken") == {}


def test_add_usage_ignores_junk_and_sums():
    total = add_usage({}, {"input_tokens": 3, "cost_usd": 0.1, "output_tokens": True, "num_turns": -2, "x": 9})
    add_usage(total, {"input_tokens": 4.0, "cost_usd": 0.2, "output_tokens": "5"})
    add_usage(total, None)
    assert total == {"input_tokens": 7, "cost_usd": 0.3}


def test_codex_stream_records_turn_usage(tmp_path):
    async def exercise():
        adapter = CodexCliAdapter()
        stdout = asyncio.StreamReader()
        stdout.feed_data(json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 500, "cached_input_tokens": 400, "output_tokens": 30,
        }}).encode() + b"\n")
        stdout.feed_eof()
        managed = SimpleNamespace(
            proc=SimpleNamespace(stdout=stdout, wait=AsyncMock(return_value=0)), close_handle=Mock(), reap=AsyncMock(),
        )
        invocation = ExecutionInvocation(
            task_id="t", attempt_no=1, lease_id="l", worktree_path=tmp_path, prompt_file=tmp_path / "p.md",
            output_summary_path=tmp_path / "s.json", artifact_dir=tmp_path,
        )
        handle = ExecutionHandle("t", adapter.agent_id, invocation, backend_ref={"managed": managed})
        adapter.current_load = 1
        async for _ in adapter.stream_events(handle):
            pass
        return handle

    handle = asyncio.run(exercise())
    assert handle.backend_ref["usage"] == {"input_tokens": 100, "cache_read_tokens": 400, "output_tokens": 30,
                                           "num_turns": 1}


def test_reused_handle_counts_each_round_once(tmp_path):
    # Some adapters return the same handle from send_followup; every round's usage must still count exactly once.
    handle = ExecutionHandle("t", "a", None, backend_ref={"usage": {"output_tokens": 10, "cost_usd": 0.5}})
    total: dict = {}
    _take_round_usage(handle, total)
    _take_round_usage(handle, total)  # the attempt's final sweep finds nothing left
    handle.backend_ref["usage"] = {"output_tokens": 5, "cost_usd": 0.25}
    _take_round_usage(handle, total)
    _take_round_usage(None, total)
    assert total == {"output_tokens": 15, "cost_usd": 0.75}


class UsageRollupTests(InvariantTestCase):
    def report_with(self, claim: dict, key: str, status: str, metrics: dict) -> dict:
        report = make_report(claim, idempotency_key=key, status=status)
        report["metrics"] = metrics
        validate_payload("task-report.schema.json", report)
        return report

    def test_every_attempt_counts_toward_task_and_run(self) -> None:
        self.submit("t1", "t2")
        first, second = self.claim(2)
        by_id = {c["task_spec"]["task_id"]: c for c in (first, second)}
        self.sched.submit_report(self.report_with(by_id["t1"], "t1-a1", "FAILED_EXECUTOR",
                                                  {"input_tokens": 100, "cost_usd": 0.1, "num_turns": 2}))
        self.sched.submit_report(self.report_with(by_id["t2"], "t2-a1", "SUCCESS",
                                                  {"input_tokens": 1, "duration_ms": 9}))
        (retry,) = self.claim()
        self.assertEqual(retry["attempt_no"], 2)
        self.sched.submit_report(self.report_with(retry, "t1-a2", "SUCCESS",
                                                  {"input_tokens": 50, "cost_usd": 0.05, "num_turns": 1}))

        (run,) = [r for r in self.sched.get_project_runs_overview(PID)["runs"] if r["run_id"] == self.run_id]
        tasks = {t["task_id"]: t for t in run["tasks"]}
        self.assertEqual(tasks["t1"]["usage"], {"input_tokens": 150, "cost_usd": 0.15, "num_turns": 3})
        self.assertEqual(tasks["t2"]["usage"], {"input_tokens": 1})
        self.assertEqual(run["usage"], {"input_tokens": 151, "cost_usd": 0.15, "num_turns": 3})


def test_agy_cache_reads_are_not_taken_out_of_the_input():
    # A real request: input_tokens leaves the cache out, and total_tokens does not count it either.
    result = {"num_turns": 1, "usage": {
        "input_tokens": 12481, "cache_read_tokens": 10560, "output_tokens": 105, "thinking_tokens": 0,
        "total_tokens": 12586,
    }}
    assert agy_result_usage(result)["input_tokens"] == 12481


def test_a_resumed_agy_brain_turn_counts_only_its_own_tokens():
    # Numbers of a real resumed conversation (AGY 1.6.2, 2026-12-23): the result adds the earlier turn (B48).
    turn = TurnUsage("agy", "conv-1")
    for index, step in ((3, (13635, 773, 677, 0)), (5, (2887, 531, 485, 11586))):
        turn.note({"event": "step_update", "conversation_id": "conv-1", "step_update": {
            "step_index": index, "usage": dict(zip(
                ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens"), step, strict=True,
            )),
        }})
    turn.note({"event": "result", "result": {"num_turns": 2, "usage": {
        "input_tokens": 31834, "output_tokens": 1635, "thinking_tokens": 1363, "cache_read_tokens": 22149,
    }}})
    assert turn.fields("conv-1") == {"turn_usage": {
        "input_tokens": 16522, "output_tokens": 1304, "reasoning_tokens": 1162, "cache_read_tokens": 11586,
        "num_turns": 1,
    }}


def _stream_codex(adapter, tmp_path, lines, backend_ref):
    async def exercise():
        stdout = asyncio.StreamReader()
        for line in lines:
            stdout.feed_data(json.dumps(line).encode() + b"\n")
        stdout.feed_eof()
        managed = SimpleNamespace(
            proc=SimpleNamespace(stdout=stdout, wait=AsyncMock(return_value=0)), close_handle=Mock(), reap=AsyncMock(),
        )
        invocation = ExecutionInvocation(
            task_id="t", attempt_no=1, lease_id="l", worktree_path=tmp_path, prompt_file=tmp_path / "p.md",
            output_summary_path=tmp_path / "s.json", artifact_dir=tmp_path,
        )
        handle = ExecutionHandle("t", adapter.agent_id, invocation, backend_ref={"managed": managed, **backend_ref})
        adapter.current_load = 1
        async for _ in adapter.stream_events(handle):
            pass
        return handle

    return asyncio.run(exercise())


def test_codex_resume_reports_only_what_the_round_added(tmp_path):
    # turn.completed carries the thread's running total, which keeps counting across `exec resume`.
    adapter = CodexCliAdapter()
    first = _stream_codex(adapter, tmp_path, [
        {"type": "thread.started", "thread_id": "th-1"},
        {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 50}},
    ], {})
    assert first.backend_ref["usage"]["output_tokens"] == 50
    assert adapter._thread_totals["th-1"]["input_tokens"] == 1000

    resumed = _stream_codex(adapter, tmp_path, [
        {"type": "thread.started", "thread_id": "th-1"},
        {"type": "turn.completed", "usage": {"input_tokens": 1800, "cached_input_tokens": 1300, "output_tokens": 80}},
    ], {"session_id": "th-1", "resumed": True, "usage_baseline": adapter._thread_totals["th-1"]})
    assert resumed.backend_ref["usage"] == {
        "input_tokens": 100, "cache_read_tokens": 700, "output_tokens": 30, "num_turns": 1,
    }


def test_codex_resume_baseline_falls_back_to_the_rollout(tmp_path, monkeypatch):
    from ma_worker.adapters.codex_adapter import rollout_usage

    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    day = home / "sessions" / "2026" / "12" / "07"
    day.mkdir(parents=True)
    events = [
        {"type": "event_msg", "payload": {"type": "token_count", "info": None}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 1}}}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 30, "cached_input_tokens": 20, "output_tokens": 3, "reasoning_output_tokens": 2}}}},
    ]
    (day / "rollout-2026-12-07-th-9.jsonl").write_text("\n".join(map(json.dumps, events)) + "\nnot json\n",
                                                       encoding="utf-8")
    assert rollout_usage("th-9") == {
        "input_tokens": 30, "cached_input_tokens": 20, "cache_write_input_tokens": 0, "output_tokens": 3,
        "reasoning_output_tokens": 2,
    }
    assert rollout_usage("missing") == {}
    assert rollout_usage("") == {}


def test_claude_resume_counts_only_the_cost_added_since():
    from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter

    adapter = ClaudeCodeCliAdapter()
    result = {"session_id": "s-1", "total_cost_usd": 0.2, "usage": {"output_tokens": 10}}
    fresh = adapter._round_usage({"session_id": "", "cost_baseline": 0.0}, result)
    assert fresh == {"output_tokens": 10, "cost_usd": 0.2}
    # `--resume` restores the session's earlier cost into total_cost_usd (checked with a real CLI, 2026-12-07).
    resumed = adapter._round_usage(
        {"session_id": "s-1", "cost_baseline": adapter._session_costs.get("s-1")},
        {"session_id": "s-1", "total_cost_usd": 0.25, "usage": {"output_tokens": 4}},
    )
    assert resumed == {"output_tokens": 4, "cost_usd": 0.05}
    # A resume this Worker never saw the earlier cost of: keep the tokens, drop the unknown cost.
    unknown = adapter._round_usage({"session_id": "s-2", "cost_baseline": None},
                                   {"session_id": "s-2", "total_cost_usd": 0.9, "usage": {"output_tokens": 2}})
    assert unknown == {"output_tokens": 2}
