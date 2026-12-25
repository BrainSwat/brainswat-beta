"""Zero-cost deterministic MockAdapter for full E2E orchestration, failure, conflict & timeout testing."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

from ma_core.permission_levels import EDIT, EDIT_NET, LEVELS
from ma_worker.adapters.account import ExecutorAccount, account_result
from ma_worker.adapters.base import (
    ExecutionEvent,
    ExecutionHandle,
    ExecutionInvocation,
    ExecutorAdapter,
    ExecutorOutputSummary,
    WorkerCapabilityProfile,
    permission_request,
)


class MockAdapter(ExecutorAdapter):
    """Simulates real code edits inside Git Worktrees without spending external API tokens."""

    def __init__(
        self,
        agent_id: str = "local-mock-1",
        *,
        executor_type: str = "mock",
        capabilities: list[str] | None = None,
        max_concurrency: int = 2,
    ) -> None:
        super().__init__(agent_id, max_concurrency=max_concurrency)
        self.executor_type = executor_type
        self._capabilities = capabilities or [
            "code_edit",
            "refactor",
            "unit_test",
            "static_review",
            "frontend_ui",
            "browser_e2e",
        ]
        self._followup_counts: dict[str, int] = {}

    async def probe_account(self) -> ExecutorAccount:
        return account_result("mock")

    async def probe(self) -> WorkerCapabilityProfile:
        return WorkerCapabilityProfile(
            agent_id=self.agent_id,
            executor_type=self.executor_type,
            adapter_mode="mock",
            health="READY",
            capabilities=list(self._capabilities),
            max_concurrency=self.max_concurrency,
            current_load=self.current_load,
            model_hint="mock-deterministic-v1",
            strengths_hint="Deterministic E2E simulation backend (0 token cost).",
            health_detail="MockAdapter always READY",
            permission_gaps={level: [] for level in LEVELS},
        )

    async def start(self, invocation: ExecutionInvocation) -> ExecutionHandle:
        self.current_load += 1
        handle = ExecutionHandle(
            execution_id=f"mock-{uuid.uuid4().hex[:8]}",
            agent_id=self.agent_id,
            invocation=invocation,
            backend_ref={"round": 0},
        )
        return handle

    async def _perform_work(self, handle: ExecutionHandle, is_followup: bool = False) -> ExecutionEvent:
        inv = handle.invocation
        title = (inv.title or inv.task_spec.get("title") or "").upper()
        wt = inv.worktree_path
        task_id = inv.task_id

        if "[MOCK_TIMEOUT]" in title:
            await asyncio.sleep(max(1.5, float(inv.timeout_sec) + 1.0))

        await asyncio.sleep(0.05)
        if handle.cancelled:
            return ExecutionEvent(kind="cancelled", message="Mock execution cancelled", stage="CANCELLED")

        if inv.sandbox_mode == "read-only":
            summary_obj = {
                "executor_status": "SUCCESS",
                "summary": f"Completed read-only inspection/review for {task_id}.",
                "review_findings": [],
                "blockers": [],
            }
            inv.output_summary_path.parent.mkdir(parents=True, exist_ok=True)
            inv.output_summary_path.write_text(json.dumps(summary_obj, ensure_ascii=False), encoding="utf-8")
            return ExecutionEvent(kind="finished", message="Read-only mock finished")

        # Write deterministic file changes inside Worktree
        needs_net = "[MOCK_NEEDS_NET]" in title and inv.permission_level == EDIT
        if needs_net:
            part_file = wt / f"{task_id.replace('-', '_')}_part.txt"
            part_file.write_text("done before the network was needed\n", encoding="utf-8")
        elif "[MOCK_CONFLICT]" in title:
            target_file = wt / "shared_conflict.txt"
            target_file.write_text(f"Conflicting content from {task_id} ({self.agent_id})\n", encoding="utf-8")
        elif "[MOCK_FAIL]" in title:
            bad_file = wt / "broken_module.py"
            bad_file.write_text("def compute():\n    return 0  # intentional mock failure\n", encoding="utf-8")
        elif not is_followup and (
            "[MOCK_FIX_ROUND]" in title
            # Opt-in (`bswat demo`): the bug stays until the Broker sends the task back with feedback.
            or ("[MOCK_FIX_ON_RETRY]" in title and not inv.followup_prompt)
        ):
            mod_file = wt / f"{task_id.replace('-', '_')}_impl.py"
            mod_file.write_text("def add(a, b):\n    return a - b  # first round bug\n", encoding="utf-8")
        else:
            mod_file = wt / f"{task_id.replace('-', '_')}_impl.py"
            mod_file.write_text(
                f"def add(a, b):\n    return a + b\n\nTASK_ID = {task_id!r}\n",
                encoding="utf-8",
            )
            test_file = wt / f"test_{task_id.replace('-', '_')}.py"
            test_file.write_text(
                f"from {task_id.replace('-', '_')}_impl import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
                encoding="utf-8",
            )

        summary_obj = {
            "executor_status": "SUCCESS",
            "summary": f"MockAdapter applied worktree changes for {task_id} (followup={is_followup}).",
            "review_findings": [],
            "blockers": [],
        }
        if needs_net:
            reason = "The package has to be downloaded, and this run has no network."
            summary_obj |= {
                "executor_status": "BLOCKED_NEEDS_DECISION", "summary": reason, "blockers": [reason],
                "needs_permission": {"level": EDIT_NET, "reason": reason},
            }
        inv.output_summary_path.parent.mkdir(parents=True, exist_ok=True)
        inv.output_summary_path.write_text(json.dumps(summary_obj, ensure_ascii=False), encoding="utf-8")
        return ExecutionEvent(kind="finished", message=f"MockAdapter finished {task_id}")

    async def stream_events(self, handle: ExecutionHandle) -> AsyncIterator[ExecutionEvent]:
        yield ExecutionEvent(kind="started", message=f"Started {handle.invocation.task_id}", stage="EXECUTING_AGENT")
        try:
            done_evt = await self._perform_work(handle, is_followup=bool(handle.backend_ref.get("round", 0) > 0))
            yield done_evt
        finally:
            self.current_load = max(0, self.current_load - 1)

    async def send_followup(self, handle: ExecutionHandle, feedback_prompt: str) -> ExecutionHandle:
        self.current_load += 1
        handle.backend_ref["round"] = handle.backend_ref.get("round", 0) + 1
        handle.backend_ref["feedback"] = feedback_prompt
        return handle

    async def cancel(self, handle: ExecutionHandle, reason: str) -> None:
        handle.cancelled = True
        self.current_load = max(0, self.current_load - 1)

    async def collect_summary(self, handle: ExecutionHandle) -> ExecutorOutputSummary:
        if handle.cancelled:
            return ExecutorOutputSummary(executor_status="CANCELLED", summary="Execution cancelled")
        out_path = handle.invocation.output_summary_path
        if out_path.is_file():
            raw = json.loads(out_path.read_text(encoding="utf-8"))
            return ExecutorOutputSummary(
                executor_status=raw.get("executor_status", "SUCCESS"),
                summary=raw.get("summary", ""),
                review_findings=raw.get("review_findings", []),
                blockers=raw.get("blockers", []),
                needs_permission=permission_request(raw),
            )
        return ExecutorOutputSummary(executor_status="SUCCESS", summary="MockAdapter completed")
