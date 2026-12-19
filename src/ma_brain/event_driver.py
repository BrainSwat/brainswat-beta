"""Optional Event Driver (disabled by default; strictly gated to metered ANTHROPIC_API_KEY mode)."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from ma_brain.handoff_policy import EventCoalescer, build_compact_snapshot


DEFAULT_ALLOWED_TOOLS = [
    "mcp__ma-broker__*",
    "Read",
    "Grep",
    "Glob",
    "Bash(git status*)",
    "Bash(git diff*)",
    "Bash(git log*)",
]


class ApiKeyRequiredError(PermissionError):
    """Raised if Event Driver is invoked without `api_event_driver` mode and `ANTHROPIC_API_KEY`."""


SubprocessRunner = Callable[[list[str], str], Awaitable[tuple[int, str, str]]]


async def _default_claude_runner(cmd: list[str], prompt: str) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate(input=prompt.encode("utf-8"))
    return proc.returncode or 0, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")


@dataclass
class WakeupOutcome:
    invoked: bool
    project_id: str
    event_count: int
    exit_code: int
    stdout: str = ""
    stderr: str = ""


class EventDriver:
    """Debounced, per-project-locked headless wake-up runner (ONLY for independent API Key mode)."""

    def __init__(
        self,
        *,
        brain_mode: str = "mode_a_interactive",
        mcp_config_path: Path | None = None,
        claude_bin: str = "claude",
        debounce_sec: float = 5.0,
        max_turns: int = 25,
        runner: SubprocessRunner | None = None,
    ) -> None:
        self.brain_mode = brain_mode
        self.mcp_config_path = mcp_config_path
        self.claude_bin = claude_bin
        self.max_turns = max_turns
        self.coalescer = EventCoalescer(debounce_sec=debounce_sec)
        self._runner = runner or _default_claude_runner
        self._project_locks: dict[str, asyncio.Lock] = {}

    def assert_allowed(self, *, allow_mock_for_test: bool = False) -> None:
        if self.brain_mode != "api_event_driver":
            raise ApiKeyRequiredError(
                "EventDriver is disabled in Mode A (personal subscription default). "
                "Set brain_mode='api_event_driver' with ANTHROPIC_API_KEY to enable."
            )
        if not allow_mock_for_test and not os.environ.get("ANTHROPIC_API_KEY"):
            raise ApiKeyRequiredError(
                "EventDriver requires an explicit ANTHROPIC_API_KEY environment variable."
            )

    def _lock_for(self, project_id: str) -> asyncio.Lock:
        if project_id not in self._project_locks:
            self._project_locks[project_id] = asyncio.Lock()
        return self._project_locks[project_id]

    def build_command(self) -> list[str]:
        cmd = [
            self.claude_bin,
            "-p",
            "--max-turns",
            str(self.max_turns),
            "--allowedTools",
            ",".join(DEFAULT_ALLOWED_TOOLS),
        ]
        if self.mcp_config_path:
            cmd.extend(["--mcp-config", str(self.mcp_config_path)])
        return cmd

    @staticmethod
    def build_wakeup_prompt(snapshot: dict[str, Any], events: list[dict[str, Any]]) -> str:
        compact = build_compact_snapshot(snapshot)
        compact_events = [
            {
                "event_type": e.get("event_type"),
                "task_id": e.get("task_id"),
                "severity": e.get("severity"),
                "summary": e.get("summary"),
            }
            for e in events
        ]
        return (
            "You are the Remote Architect & Orchestrator waking up on Broker events.\n"
            "Call `get_task_report`, inspect git diff locally, and run `accept_and_merge_task` / "
            "`reject_and_requeue_task` / `submit_task_dag` as needed.\n\n"
            f"Snapshot:\n```json\n{json.dumps(compact, ensure_ascii=False)}\n```\n\n"
            f"Triggered Events:\n```json\n{json.dumps(compact_events, ensure_ascii=False)}\n```\n"
        )

    async def handle_event(
        self,
        event: dict[str, Any],
        snapshot_fetcher: Callable[[str], Awaitable[dict[str, Any]]],
        *,
        allow_mock_for_test: bool = False,
    ) -> WakeupOutcome | None:
        self.assert_allowed(allow_mock_for_test=allow_mock_for_test)
        pid = event["project_id"]
        flush_now, batch = self.coalescer.push(event)
        if not flush_now:
            await asyncio.sleep(self.coalescer.debounce_sec)
            batch = self.coalescer.pop_project(pid)
            if not batch:
                return None

        async with self._lock_for(pid):
            snapshot = await snapshot_fetcher(pid)
            prompt = self.build_wakeup_prompt(snapshot, batch)
            rc, out, err = await self._runner(self.build_command(), prompt)
            return WakeupOutcome(
                invoked=True,
                project_id=pid,
                event_count=len(batch),
                exit_code=rc,
                stdout=out,
                stderr=err,
            )
