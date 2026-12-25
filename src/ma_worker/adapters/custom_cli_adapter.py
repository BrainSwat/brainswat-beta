"""Declarative template adapter for arbitrary market CLI / SSH / HTTP-MCP agents."""

from __future__ import annotations

import asyncio
import json
import shlex
import shutil
import uuid
from dataclasses import replace
from typing import AsyncIterator

from ma_core.instruction_files import instruction_file_for_cli, valid_instruction_filename
from ma_worker.adapters.account import ExecutorAccount, account_result
from ma_worker.adapters.base import (
    ExecutionEvent,
    ExecutionHandle,
    ExecutionInvocation,
    ExecutorAdapter,
    ExecutorOutputSummary,
    UNCONFINED_GAPS,
    WorkerCapabilityProfile,
    executor_launch,
    finalize_file_summary,
    fresh_followup_prompt,
    permission_request,
    read_summary_file,
)
from ma_worker.discovery import discover_cli_models, discover_cli_version
from ma_worker.win_job import ManagedProcess, spawn_managed_process


class CustomCliAdapter(ExecutorAdapter):
    """Config-driven command template adapter (`{worktree_path}`, `{prompt_file}`, `{output_summary_path}`, `{model}`, `{effort}`)."""

    executor_type = "custom"

    def __init__(
        self,
        agent_id: str,
        *,
        command_template: str,
        probe_binary: str | None = None,
        model_hint: str = "",
        reasoning_effort: str = "",
        auth_mode: str | None = None,
        capabilities: list[str] | None = None,
        max_concurrency: int = 1,
        instruction_file: str | None = None,
    ) -> None:
        super().__init__(agent_id, max_concurrency=max_concurrency)
        self.command_template = command_template
        # Configured explicitly, or known from the CLI binary (claude -> CLAUDE.local.md, ...).
        cli = probe_binary or (shlex.split(command_template) or [""])[0]
        self.instruction_file = (
            instruction_file if valid_instruction_filename(instruction_file) else instruction_file_for_cli(cli)
        )
        self.probe_binary = probe_binary
        self.model_hint = model_hint.strip()
        self.reasoning_effort = reasoning_effort.strip().lower()
        mode = str(auth_mode or "").strip().lower()
        self.auth_mode = mode if mode in ("subscription", "api") else "unknown"
        self.capabilities = capabilities or ["code_edit", "shell_exec"]

    @property
    def program(self) -> str:
        return self.probe_binary or (shlex.split(self.command_template) or [""])[0]

    async def probe_account(self) -> ExecutorAccount:
        return account_result("config", self.auth_mode)

    async def probe(self) -> WorkerCapabilityProfile:
        binary = self.probe_binary or shlex.split(self.command_template)[0]
        found = shutil.which(binary)
        return WorkerCapabilityProfile(
            agent_id=self.agent_id,
            executor_type=self.executor_type,
            adapter_mode="cli_exec",
            health="READY" if found else "OFFLINE",
            capabilities=list(self.capabilities),
            max_concurrency=self.max_concurrency,
            current_load=self.current_load,
            model_hint=self.model_hint,
            reasoning_effort=self.reasoning_effort,
            available_models=await asyncio.to_thread(discover_cli_models, "custom", binary) if found else [],
            cli_version=await asyncio.to_thread(discover_cli_version, found) if found else "",
            health_detail=f"Resolved: {found}" if found else f"Binary '{binary}' not found",
            permission_gaps=UNCONFINED_GAPS,
        )

    def render_command(self, invocation: ExecutionInvocation) -> str:
        model, effort = self.model_hint, self.effort_for(invocation)
        rendered_cmd = self.command_template.format(
            worktree_path=str(invocation.worktree_path),
            prompt_file=str(invocation.prompt_file),
            output_summary_path=str(invocation.output_summary_path),
            sandbox_mode=invocation.sandbox_mode,
            model=model,
            effort=effort,
        )
        binary = (self.probe_binary or shlex.split(self.command_template)[0]).lower()
        # Automatically inject --model / --effort flags for known CLIs when not explicitly templated
        if model and "{model}" not in self.command_template and "--model" not in rendered_cmd:
            if any(k in binary for k in ("claude", "cursor", "agent", "aider")):
                model_arg = model
                if ("cursor" in binary or binary == "agent") and effort and "[" not in model_arg:
                    model_arg = f"{model_arg}[effort={effort}]"
                rendered_cmd = f"{rendered_cmd} --model {shlex.quote(model_arg)}"
        if effort and "{effort}" not in self.command_template and "--effort" not in rendered_cmd:
            if "claude" in binary:
                eff = effort if effort in ("low", "medium", "high") else "high"
                rendered_cmd = f"{rendered_cmd} --effort {eff}"
        if invocation.resume_session_id and "--resume" not in rendered_cmd and "claude" in binary:
            rendered_cmd = f"{rendered_cmd} --resume {shlex.quote(invocation.resume_session_id)}"
        return rendered_cmd

    async def start(self, invocation: ExecutionInvocation) -> ExecutionHandle:
        uses_prompt_file = "{prompt_file}" in self.command_template
        rendered_cmd = self.render_command(invocation)
        sub_env = self._launch_env(invocation)
        with executor_launch("Custom CLI"):
            managed = await spawn_managed_process(
                rendered_cmd,
                cwd=invocation.worktree_path,
                env=sub_env,
                shell=True,
                stdin_pipe=not uses_prompt_file,
            )
        if not uses_prompt_file and managed.proc.stdin is not None:
            prompt_text = invocation.prompt_file.read_text(encoding="utf-8")
            managed.proc.stdin.write(prompt_text.encode("utf-8"))
            await managed.proc.stdin.drain()
            managed.proc.stdin.close()
        self.current_load += 1
        return ExecutionHandle(
            execution_id=f"custom-{uuid.uuid4().hex[:8]}",
            agent_id=self.agent_id,
            invocation=invocation,
            backend_ref={"managed": managed, "last_line": ""},
        )

    async def stream_events(self, handle: ExecutionHandle) -> AsyncIterator[ExecutionEvent]:
        managed: ManagedProcess = handle.backend_ref["managed"]
        yield ExecutionEvent(kind="started", message=f"Custom CLI started ({handle.invocation.task_id})")
        try:
            assert managed.proc.stdout is not None
            deadline = asyncio.get_running_loop().time() + handle.invocation.timeout_sec
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    await managed.terminate_tree()
                    handle.backend_ref["timed_out"] = True
                    yield ExecutionEvent(kind="failed", message="Custom CLI timed out", stage="TIMED_OUT")
                    return
                try:
                    raw = await asyncio.wait_for(managed.proc.stdout.readline(), timeout=min(remaining, 15.0))
                except asyncio.TimeoutError:
                    yield ExecutionEvent(kind="progress", message="Custom CLI running...")
                    continue
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    if line.startswith("{"):
                        try:
                            j = json.loads(line)
                            sid = j.get("session_id") or j.get("conversation_id")
                            if sid:
                                handle.backend_ref["session_id"] = str(sid)
                        except json.JSONDecodeError:
                            pass
                    handle.backend_ref["last_line"] = line[:1500]
                    yield ExecutionEvent(kind="progress", message=line[:200])
            rc = await managed.proc.wait()
            yield ExecutionEvent(
                kind="finished" if rc == 0 else "failed",
                message=f"Custom CLI exited {rc}",
            )
        finally:
            await managed.reap()
            self.current_load = max(0, self.current_load - 1)

    async def send_followup(self, handle: ExecutionHandle, feedback_prompt: str) -> ExecutionHandle:
        tmp = handle.invocation.artifact_dir / "followup_prompt.md"
        tmp.write_text(fresh_followup_prompt(handle.invocation, feedback_prompt), encoding="utf-8")
        return await self.start(replace(handle.invocation, prompt_file=tmp))

    async def cancel(self, handle: ExecutionHandle, reason: str) -> None:
        handle.cancelled = True
        managed: ManagedProcess | None = handle.backend_ref.get("managed")
        if managed:
            await managed.terminate_tree()

    async def collect_summary(self, handle: ExecutionHandle) -> ExecutorOutputSummary:
        sid = str((handle.backend_ref or {}).get("session_id") or handle.invocation.resume_session_id or "")
        metadata = {"session_id": sid, "model": self.model_hint, "reasoning_effort": self.effort_for(handle.invocation)}
        if handle.cancelled:
            return ExecutorOutputSummary(executor_status="CANCELLED", summary="Cancelled", **metadata)
        if handle.backend_ref.get("timed_out"):
            return ExecutorOutputSummary(executor_status="TIMED_OUT", summary="Timed out", **metadata)
        raw = read_summary_file(handle.invocation.output_summary_path)
        if raw is not None:
            return finalize_file_summary(ExecutorOutputSummary(
                executor_status=raw.get("executor_status", "SUCCESS"),
                summary=str(raw.get("summary", "")),
                review_findings=raw.get("review_findings", []),
                blockers=raw.get("blockers", []),
                needs_permission=permission_request(raw),
                **metadata,
            ))
        return ExecutorOutputSummary(
            executor_status="SUCCESS",
            summary=(handle.backend_ref.get("last_line") or "Custom CLI completed")[:1500],
            **metadata,
        )
