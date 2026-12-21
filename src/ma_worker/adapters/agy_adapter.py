"""AGY adapter: the official `agy` CLI (or the google-antigravity SDK) in headless mode.

Verified against agy 1.5.23 on 2026-12-03 (real run: `-p … --output-format stream-json --mode
accept-edits --resume <conversation_id>`). There is deliberately no AGY Desktop bridge: driving the desktop
app's local endpoint with its CSRF token is not an official interface (removed in H3).

Confinement (verified with agy 1.5.23 on 2026-12-03, targets under $HOME): no `--dangerously-skip-permissions`,
which auto-approves `write_file` to any path. Instead `--mode accept-edits` (file edits auto-approved inside the
workspace and `--add-dir` roots only), `--sandbox` (terminal commands cannot read or write outside them, nor read
~/.config), and a per-run `--settings` allow rule for commands so headless runs do not stall on approval. A write
outside those roots is auto-denied: AGY prints a "…auto-denied…" line and stops, still exiting 0, so the adapter
reports the run as failed. The sandbox allows /tmp. A read-only run (`--mode plan`, no `--add-dir`) therefore
returns its summary as the final message, which the adapter saves to the summary path (B80).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
from dataclasses import replace
import shutil
import uuid
from typing import Any, AsyncIterator


from ma_core.config import utc_now_iso
from ma_worker.adapters.account import ExecutorAccount, QuotaWindow, account_result, normalize_utc, read_account_cli
from ma_worker.adapters.base import (
    _int,
    add_usage,
    ExecutionEvent,
    ExecutionHandle,
    ExecutionInvocation,
    ExecutorAdapter,
    ExecutorOutputSummary,
    WorkerCapabilityProfile,
    cli_environment_reason,
    startup_environment_failure,
    note_quota_exhaustion,
    executor_launch,
    fresh_followup_prompt,
    has_fresh_result,
    capture_message_summary,
    finalize_file_summary,
    is_read_only,
    output_summary_from_message,
    read_summary_file,
    summary_mtime,
    with_summary_instructions,
)
from ma_worker.discovery import discover_cli_models, discover_cli_version
from ma_worker.win_job import ManagedProcess, spawn_managed_process

VALID_AGY_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
# Per-run settings (never saved): commands are pre-approved but still run inside `--sandbox`. They replace the user's
# settings.json allow list for the run, so the Worker's `ma-env` MCP tools must be allowed here too or AGY auto-denies
# them (B73). Allowed for every run: the adapter does not know which Envs an agent holds, and the ma-env server itself
# checks each call against this agent's authorized Envs (MA_AGENT_ID), so an agent without Env access gets nothing.
AGY_RUN_SETTINGS = json.dumps({"permissions": {"allow": ["command(*)", "mcp(ma-env/*)"]}}, separators=(",", ":"))
PERMISSION_DENIED_MARKER = "auto-denied"
AGY_ENV_MCP_GLOBAL_NOTE = (
    "AGY only has a global configuration: the agy CLI cannot take an MCP configuration per call, so `ma-env` is "
    "registered in this machine's global AGY configuration with `agy mcp add`, and the operator sees it when using agy "
    "by hand too. The diagnostic provision_env_mcp (payload action=clear_globals) removes it."
)


def parse_agy_usage(output: str) -> list[QuotaWindow]:
    groups = {"gemini models": "Gemini", "claude and gpt models": "Claude/GPT"}
    periods = {"weekly limit remaining": "weekly", "five hour limit remaining": "5h"}
    windows: list[QuotaWindow] = []
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) not in (3, 4):
            continue
        group, label, remaining, *reset = (field.strip() for field in fields)
        period = periods.get(label.casefold())
        if not group or period is None:
            continue
        percent = None
        if remaining.casefold() != "disabled":
            if not re.fullmatch(r"\d+(?:\.\d+)?%", remaining):
                continue
            percent = float(remaining[:-1])
            if not 0 <= percent <= 100:
                continue
        name = groups.get(group.casefold(), group)
        windows.append({
            "name": f"{name} {period}",
            "remaining_percent": percent,
            "resets_at": normalize_utc(reset[0]) if reset and reset[0] else None,
        })
    return windows


def _model_quota_group(model_hint: str) -> str | None:
    """The `agy usage` group whose limits apply to this executor's model; None when unknown."""
    hint = model_hint.strip().lower()
    if hint.startswith("gemini"):
        return "Gemini"
    if hint.startswith(("claude", "gpt")):
        return "Claude/GPT"
    return None


async def _probe_agy_account(binary: str, model_hint: str = "") -> ExecutorAccount:
    source = "agy usage"
    output, error = await read_account_cli([shutil.which(binary) or binary, "usage"])
    if error:
        return account_result(source, error=error)
    windows = parse_agy_usage(output)
    group = _model_quota_group(model_hint)
    if group:
        # Other groups' limits don't constrain this executor; showing them would put e.g. an exhausted
        # Claude/GPT weekly limit on a Gemini executor's ring.
        windows = [w for w in windows if w["name"].startswith(group + " ")] or windows
    else:
        # B53: without a model the CLI's default applies, and `agy models` doesn't say which group that is.
        # Tag each window so the Broker blocks the executor only when every group is exhausted.
        windows = [{**w, "group": w["name"].rsplit(" ", 1)[0]} for w in windows]
    if not windows:
        return account_result(source, error="No quota windows in CLI output")
    checked_at = utc_now_iso()
    return account_result(source, "subscription", windows=windows, checked_at=checked_at, observed_at=checked_at)



def agy_result_usage(result: Any) -> dict[str, Any]:
    """F32: token counts from AGY's final `result` event.

    Whether cache reads are already inside input_tokens is not documented, so AGY's own total_tokens
    decides: when it equals input + output + thinking, the cache is inside input and is split out.
    Whether a resumed conversation reports only its own round is unverified (ROADMAP B48).
    """
    if not isinstance(result, dict) or not isinstance(result.get("usage"), dict):
        return {}
    usage = result["usage"]
    num = {key: _int(usage.get(key)) for key in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens")}
    input_tokens = num["input_tokens"]
    if num["cache_read_tokens"] and _int(usage.get("total_tokens")) == (
        num["input_tokens"] + num["output_tokens"] + num["thinking_tokens"]
    ):
        input_tokens = max(0, input_tokens - num["cache_read_tokens"])
    return add_usage({}, {
        "input_tokens": input_tokens,
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_tokens"),
        "reasoning_tokens": usage.get("thinking_tokens"),
        "num_turns": result.get("num_turns"),
    })


class AgyCliOrSdkAdapter(ExecutorAdapter):
    """Path A: Drives `google-antigravity` Python SDK or `agy` CLI headlessly inside Worktree."""

    executor_type = "agy"
    instruction_file = "GEMINI.md"
    # B63: agy 1.5.23 has no per-run MCP option (`--settings` carries permissions only), so `ma-env` can only be
    # registered globally with `agy mcp add`; the diagnostic result says so (AGY_ENV_MCP_GLOBAL_NOTE). Leave this
    # False until AGY gains a per-run option: the AGY command line must not change.
    per_task_env_mcp = False

    def __init__(
        self,
        agent_id: str = "local-agy-1",
        *,
        agy_bin: str = "agy",
        model_hint: str = "",
        reasoning_effort: str = "",
        max_concurrency: int = 1,
    ) -> None:
        super().__init__(agent_id, max_concurrency=max_concurrency)
        self.agy_bin = agy_bin
        self.model_hint = model_hint.strip()
        eff = reasoning_effort.strip().lower()
        self.reasoning_effort = eff if eff in VALID_AGY_EFFORTS else ""

    async def probe_account(self) -> ExecutorAccount:
        return await _probe_agy_account(self.agy_bin, self.model_hint)

    async def probe(self) -> WorkerCapabilityProfile:
        try:
            has_sdk = importlib.util.find_spec("google.antigravity") is not None
        except ModuleNotFoundError:
            has_sdk = False
        exe = shutil.which(self.agy_bin)
        ready = has_sdk or bool(exe)
        mode = "python_sdk" if has_sdk else "cli_exec"
        detail = (
            "google-antigravity SDK available"
            if has_sdk
            else (f"Resolved binary: {exe}" if exe else "Neither google-antigravity SDK nor `agy` CLI found")
        )
        return WorkerCapabilityProfile(
            agent_id=self.agent_id,
            executor_type=self.executor_type,
            adapter_mode=mode,
            health="READY" if ready else "OFFLINE",
            capabilities=["code_edit", "frontend_ui", "browser_e2e", "multimodal_inspect", "mcp_tools", "research"],
            max_concurrency=self.max_concurrency,
            current_load=self.current_load,
            model_hint=self.model_hint,
            reasoning_effort=self.reasoning_effort,
            available_models=await asyncio.to_thread(discover_cli_models, "agy", self.agy_bin) if ready else [],
            cli_version=await asyncio.to_thread(discover_cli_version, exe) if exe else "",
            strengths_hint="Frontend UI, full-stack glue, browser E2E verification with screenshots, tool research.",
            health_detail=detail,
        )

    def build_command(
        self,
        invocation: ExecutionInvocation,
        prompt_text: str,
        *,
        resume_session_id: str = "",
    ) -> list[str]:
        exe = shutil.which(self.agy_bin) or self.agy_bin
        mode = "plan" if is_read_only(invocation) else "accept-edits"
        cmd = [
            exe,
            "-p",
            prompt_text,
            "--output-format",
            "stream-json",
            "--mode",
            mode,
            "--sandbox",
            "--settings",
            AGY_RUN_SETTINGS,
        ]
        if resume_session_id:
            cmd.extend(["--resume", resume_session_id])
        if invocation.output_summary_path and invocation.sandbox_mode != "read-only":
            cmd.extend(["--add-dir", str(invocation.output_summary_path.parent)])
        if self.model_hint:
            cmd.extend(["--model", self.model_hint])
        if effort := self.effort_for(invocation):
            cmd.extend(["--effort", effort])
        return cmd

    async def start(self, invocation: ExecutionInvocation) -> ExecutionHandle:
        use_resume = bool(invocation.resume_session_id and invocation.followup_prompt)
        if use_resume:
            prompt_text = f"{invocation.followup_prompt}\n\nWorking directory: `{invocation.worktree_path}`\n"
            if not is_read_only(invocation):
                prompt_text += f"Output Summary JSON Path: `{invocation.output_summary_path}`\n"
            prompt_text = with_summary_instructions(invocation, prompt_text)
            cmd = self.build_command(invocation, prompt_text, resume_session_id=invocation.resume_session_id)
        else:
            # Read-only: `plan` mode and no `--add-dir`, so the summary comes back as the final message (B80).
            prompt_text = with_summary_instructions(invocation, invocation.prompt_file.read_text(encoding="utf-8"))
            cmd = self.build_command(invocation, prompt_text)
        sub_env = self._launch_env(invocation)
        previous_summary = summary_mtime(invocation.output_summary_path)
        with executor_launch("AGY CLI"):
            managed = await spawn_managed_process(cmd, cwd=invocation.worktree_path, env=sub_env, stdin_pipe=False)
        self.current_load += 1
        return ExecutionHandle(
            execution_id=f"agy-cli-{uuid.uuid4().hex[:8]}",
            agent_id=self.agent_id,
            invocation=invocation,
            backend_ref={
                "managed": managed,
                "last_line": "",
                "summary_mtime": previous_summary,
                "lines": [],
                "response_buf": "",
                "session_id": invocation.resume_session_id if use_resume else "",
                "resumed": use_resume,
            },
        )

    async def stream_events(self, handle: ExecutionHandle) -> AsyncIterator[ExecutionEvent]:
        managed: ManagedProcess = handle.backend_ref["managed"]
        yield ExecutionEvent(kind="started", message=f"AGY CLI started ({handle.invocation.task_id})")
        environment_reason = None
        usable_result = False
        last_step_sig = ""
        text_chunk_buf = ""
        last_flush_ts = asyncio.get_running_loop().time()
        startup_diagnostics: list[str] = []
        work_started = False
        try:
            assert managed.proc.stdout is not None
            deadline = asyncio.get_running_loop().time() + handle.invocation.timeout_sec
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    await managed.terminate_tree()
                    handle.backend_ref["timed_out"] = True
                    yield ExecutionEvent(kind="failed", message="AGY CLI timed out", stage="TIMED_OUT")
                    return
                try:
                    raw_line = await asyncio.wait_for(managed.proc.stdout.readline(), timeout=min(remaining, 15.0))
                except asyncio.TimeoutError:
                    if text_chunk_buf.strip():
                        msg = text_chunk_buf.strip()[:420]
                        text_chunk_buf = ""
                        last_flush_ts = asyncio.get_running_loop().time()
                        yield ExecutionEvent(kind="progress", message=f"💬 {msg}")
                    continue
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue

                lines_buf = handle.backend_ref.setdefault("lines", [])
                parsed: dict[str, Any] | None = None
                if line.startswith("{"):
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        parsed = None

                if isinstance(parsed, dict) and "event" in parsed:
                    evt_name = parsed.get("event")
                    if evt_name in ("step_update", "result"):
                        handle.backend_ref["produced"] = True
                    if evt_name == "init":
                        cid = str(parsed.get("conversation_id") or "")
                        if cid:
                            handle.backend_ref["session_id"] = cid
                        lines_buf.append(f"[init] AGY session {cid[:12]}")
                    elif evt_name == "step_update":
                        su = parsed.get("step_update") or {}
                        step_idx = su.get("step_index", "?")
                        step_type = str(su.get("step_type") or "")
                        state = str(su.get("state") or "")
                        delta = str(su.get("text_delta") or "")
                        if delta or step_type not in ("", "user_input", "agent_response"):
                            work_started = True
                        if delta:
                            handle.backend_ref["response_buf"] = handle.backend_ref.get("response_buf", "") + delta
                            text_chunk_buf += delta
                            now_ts = asyncio.get_running_loop().time()
                            if "\n\n" in text_chunk_buf or len(text_chunk_buf) >= 260 or (now_ts - last_flush_ts) >= 4.0:
                                flush_msg = text_chunk_buf.strip()[:420]
                                text_chunk_buf = ""
                                last_flush_ts = now_ts
                                if flush_msg:
                                    lines_buf.append(flush_msg)
                                    yield ExecutionEvent(kind="progress", message=f"💬 {flush_msg}")
                        elif step_type and step_type not in ("user_input", "agent_response"):
                            tool_name = (
                                su.get("tool_name")
                                or (su.get("tool_call") or {}).get("name")
                                or su.get("name")
                                or ""
                            )
                            # Emit one clean line per tool only when DONE or ERROR (avoid ACTIVE/DONE step spam)
                            if state in ("DONE", "ERROR", "FAILED"):
                                sig = f"{step_idx}:{step_type}:{state}:{tool_name}"
                                if sig != last_step_sig:
                                    last_step_sig = sig
                                    if text_chunk_buf.strip():
                                        flush_msg = text_chunk_buf.strip()[:420]
                                        text_chunk_buf = ""
                                        lines_buf.append(flush_msg)
                                        yield ExecutionEvent(kind="progress", message=f"💬 {flush_msg}")
                                    label = tool_name or step_type
                                    icon = "❌" if state in ("ERROR", "FAILED") else "🔧"
                                    msg = f"{icon} {label}" + (f" ({state})" if state in ("ERROR", "FAILED") else "")
                                    lines_buf.append(msg)
                                    yield ExecutionEvent(kind="progress", message=msg[:350])
                    elif evt_name in ("error", "fatal"):
                        error_text = str(parsed.get("error") or parsed.get("message") or "")
                        if not work_started and len(startup_diagnostics) < 30:
                            startup_diagnostics.append(error_text[:1500])
                        reason = cli_environment_reason("AGY CLI", error_text)
                        note_quota_exhaustion(handle.backend_ref, error_text)
                        if reason:
                            environment_reason = reason
                            yield ExecutionEvent(kind="progress", message=reason)
                    elif evt_name == "result":
                        if text_chunk_buf.strip():
                            flush_msg = text_chunk_buf.strip()[:420]
                            text_chunk_buf = ""
                            lines_buf.append(flush_msg)
                            yield ExecutionEvent(kind="progress", message=f"💬 {flush_msg}")
                        res_obj = parsed.get("result") or {}
                        handle.backend_ref["usage"] = agy_result_usage(res_obj)
                        final_resp = str(res_obj.get("response") or handle.backend_ref.get("response_buf") or "").strip()
                        if final_resp:
                            handle.backend_ref["last_line"] = final_resp[:1500]
                            handle.backend_ref["final_message"] = final_resp
                            lines_buf.append(f"[final]\n{final_resp}")
                        dur = res_obj.get("duration_seconds")
                        turns = res_obj.get("num_turns")
                        status = res_obj.get("status", "DONE")
                        diagnostic = res_obj.get("error") or parsed.get("error")
                        usable_result = str(status).upper() in ("DONE", "SUCCESS", "COMPLETED") and not diagnostic
                        if not usable_result:
                            failure_text = str(diagnostic or res_obj.get("message") or final_resp or status)
                            if not work_started and len(startup_diagnostics) < 30:
                                startup_diagnostics.append(str(diagnostic or res_obj.get("message") or "")[:1500])
                            reason = cli_environment_reason("AGY CLI", failure_text)
                            note_quota_exhaustion(handle.backend_ref, failure_text)
                            if reason:
                                environment_reason = reason
                        summary_msg = f"✅ Done ({status}, {turns} turns, {dur:.1f}s)" if isinstance(dur, (int, float)) else f"✅ Done ({status})"
                        lines_buf.append(summary_msg)
                        yield ExecutionEvent(kind="progress", message=summary_msg)
                else:
                    lines_buf.append(line)
                    handle.backend_ref["last_line"] = "\n".join(lines_buf[-15:])[:1500]
                    if PERMISSION_DENIED_MARKER in line:
                        # Headless AGY refused an action outside its confinement and stopped (still exit 0).
                        handle.backend_ref["permission_denied"] = line[:1500]
                    if not work_started and len(startup_diagnostics) < 30:
                        startup_diagnostics.append(line[:1500])
                    reason = cli_environment_reason("AGY CLI", line)
                    note_quota_exhaustion(handle.backend_ref, line)
                    if reason:
                        environment_reason = reason
                    yield ExecutionEvent(kind="progress", message=reason or line[:300])

            if text_chunk_buf.strip():
                flush_msg = text_chunk_buf.strip()[:420]
                handle.backend_ref.setdefault("lines", []).append(flush_msg)
                yield ExecutionEvent(kind="progress", message=f"💬 {flush_msg}")
            if not handle.backend_ref.get("last_line") and handle.backend_ref.get("response_buf"):
                handle.backend_ref["last_line"] = str(handle.backend_ref["response_buf"]).strip()[:1500]
            rc = await managed.proc.wait()
            inv = handle.invocation
            if not handle.cancelled:
                final = handle.backend_ref.get("final_message") or handle.backend_ref.get("response_buf") or ""
                capture_message_summary(handle, str(final))
            if handle.cancelled:
                yield ExecutionEvent(kind="cancelled", message="AGY CLI cancelled", stage="CANCELLED")
                return
            if (
                not work_started
                and not usable_result
                and not handle.backend_ref.get("permission_denied")
                and not has_fresh_result(handle)
            ):
                failure = startup_environment_failure("AGY CLI", "\n".join(startup_diagnostics), rc)
                if failure:
                    handle.backend_ref["environment_failure"] = failure
                    yield ExecutionEvent(kind="failed", message=failure["detail"], stage="FAILED_ENVIRONMENT")
                    return
            if (
                environment_reason
                and not usable_result
                and not handle.backend_ref.get("permission_denied")
                and not has_fresh_result(handle)
            ):
                yield ExecutionEvent(kind="failed", message=environment_reason, stage="FAILED_ENVIRONMENT")
                return
            if (
                rc != 0
                and handle.backend_ref.get("resumed")
                # Not last_line: a failed resume usually logs an error line first (stderr is merged into stdout).
                and not handle.backend_ref.get("produced")
                and not handle.cancelled
            ):
                # Resume failed outright (e.g. conversation expired): rerun fresh with the full task + feedback.
                managed.close_handle()
                yield ExecutionEvent(kind="progress", message="⚠️ Conversation resume unavailable; rerunning as a fresh session with the full task")
                fb_prompt = inv.artifact_dir / "followup_prompt.md"
                fb_prompt.write_text(fresh_followup_prompt(inv, inv.followup_prompt), encoding="utf-8")
                fresh_inv = replace(inv, prompt_file=fb_prompt, resume_session_id="", followup_prompt="")
                cmd = self.build_command(fresh_inv, with_summary_instructions(fresh_inv, fb_prompt.read_text(encoding="utf-8")))
                sub_env = self._launch_env(fresh_inv)
                handle.invocation = fresh_inv
                previous_summary = summary_mtime(fresh_inv.output_summary_path)
                with executor_launch("AGY CLI"):
                    fresh_process = await spawn_managed_process(cmd, cwd=inv.worktree_path, env=sub_env, stdin_pipe=False)
                handle.backend_ref.update(
                    managed=fresh_process,
                    summary_mtime=previous_summary,
                    resumed=False,
                    produced=False,
                    last_line="",
                    final_message="",
                    session_id="",
                    lines=[],
                    response_buf="",
                )
                self.current_load += 1  # the nested stream's `finally` releases it again
                async for ev in self.stream_events(handle):
                    yield ev
                return
            if rc == 0 and handle.backend_ref.get("permission_denied"):
                yield ExecutionEvent(
                    kind="failed", message="AGY stopped: an action outside its confinement was denied", stage="FAILED_EXECUTOR"
                )
                return
            yield ExecutionEvent(
                kind="finished" if rc == 0 else "failed",
                message=f"AGY CLI exited with code {rc}",
                stage="VERIFYING" if rc == 0 else "FAILED_EXECUTOR",
            )
        finally:
            await managed.reap()
            self.current_load = max(0, self.current_load - 1)

    async def send_followup(self, handle: ExecutionHandle, feedback_prompt: str) -> ExecutionHandle:
        session_id = str(handle.backend_ref.get("session_id") or "")
        if session_id:
            # Resume the round-1 conversation: full task context and a warm provider cache.
            return await self.start(replace(handle.invocation, resume_session_id=session_id, followup_prompt=feedback_prompt))
        tmp_prompt = handle.invocation.artifact_dir / "followup_prompt.md"
        tmp_prompt.write_text(fresh_followup_prompt(handle.invocation, feedback_prompt), encoding="utf-8")
        return await self.start(replace(handle.invocation, prompt_file=tmp_prompt))

    async def cancel(self, handle: ExecutionHandle, reason: str) -> None:
        handle.cancelled = True
        managed: ManagedProcess | None = handle.backend_ref.get("managed")
        if managed:
            await managed.terminate_tree()

    async def collect_summary(self, handle: ExecutionHandle) -> ExecutorOutputSummary:
        denied = str(handle.backend_ref.get("permission_denied") or "")
        if denied and not handle.cancelled:
            sid = str(handle.backend_ref.get("session_id") or "")
            summary = ExecutorOutputSummary(executor_status="FAILED_EXECUTOR", summary=denied, session_id=sid)
        else:
            summary = _read_summary_or_fallback(handle, handle.backend_ref.get("last_line") or "AGY CLI completed.")
        summary.model = self.model_hint
        summary.reasoning_effort = self.effort_for(handle.invocation)
        return summary


def _read_summary_or_fallback(handle: ExecutionHandle, fallback: str) -> ExecutorOutputSummary:
    ref = handle.backend_ref or {}
    sid = str(ref.get("session_id") or "")
    if handle.cancelled:
        return ExecutorOutputSummary(executor_status="CANCELLED", summary="Cancelled", session_id=sid)
    if ref.get("timed_out"):
        return ExecutorOutputSummary(executor_status="TIMED_OUT", summary="Timed out", session_id=sid)
    final_message = ref.get("final_message") or ref.get("response_buf") or ""
    raw = read_summary_file(handle.invocation.output_summary_path)
    if raw is not None:
        output = ExecutorOutputSummary(
            executor_status=raw.get("executor_status", "SUCCESS"),
            summary=str(raw.get("summary", "")),
            review_findings=raw.get("review_findings", []),
            blockers=raw.get("blockers", []),
            notes_for_orchestrator=raw.get("notes_for_orchestrator", ""),
            produced_artifacts=raw.get("produced_artifacts", []),
            session_id=sid,
        )
        return finalize_file_summary(output, final_message)
    output = output_summary_from_message(final_message, session_id=sid)
    if output is not None:
        return output
    return ExecutorOutputSummary(executor_status="SUCCESS", summary=fallback[:1500], session_id=sid)
