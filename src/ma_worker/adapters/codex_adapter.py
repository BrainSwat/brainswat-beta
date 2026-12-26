"""Codex CLI Adapter (`codex exec --json -C <worktree> --sandbox <mode> -`) with Win32 Job governance.

Verified against codex-cli 0.173.0 on 2026-12-03 (real runs, without `--trust`: `exec --json -C --sandbox
--add-dir`, and `exec resume --json --all -c sandbox_mode=... -c sandbox_workspace_write.writable_roots=[...]
<thread_id> -`; the resumed run can write the worktree and refresh the summary; ~/.codex/config.toml is untouched).
Both forms also pass `-c approval_policy="never"` (B80). A read-only run has no writable root outside the worktree,
so it returns its summary as the final agent message and the adapter saves it (base.capture_message_summary).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tomllib
import uuid
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from ma_core.config import utc_now_iso
from ma_core.permission_levels import EDIT, EDIT_NET, FULL, LEVELS
from ma_worker.adapters.account import ExecutorAccount, QuotaWindow, account_result, normalize_utc, read_account_cli
from ma_worker.adapters.base import (
    ENV_MCP_NAME,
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
    package_cache_env,
    permission_request,
    read_summary_file,
    summary_mtime,
    with_summary_instructions,
    writable_dirs,
)
from ma_worker.discovery import discover_cli_version, discover_codex_cli_models
from ma_worker.skills import CODEX_OPTIONS
from ma_worker.win_job import ManagedProcess, spawn_managed_process

_WORKSPACE_ROUTING_FAILURE = re.compile(r"workspace routing discovery failed", re.IGNORECASE)
_RECONNECT_ATTEMPT = re.compile(r"\bReconnecting\.{3}\s*([1-5])/5\b", re.IGNORECASE)

VALID_CODEX_EFFORTS = {"low", "medium", "high", "xhigh", "max", "ultra"}
# B80: headless runs must never depend on the user's global approval setting; with one that asks, `codex exec` turns
# every approval request into `Rejected("approval request failed")`. `approval_policy` is the config key the installed
# codex-cli 0.173.0 records in its session turn_context (value "never" for `exec` runs); `exec` has no `-a` flag.
APPROVAL_POLICY_OVERRIDE = 'approval_policy="never"'
# The read-only summary arrives as the final agent message; keep enough of it for the JSON (summary + findings).
FINAL_MESSAGE_LIMIT = 100_000
ON_WINDOWS = os.name == "nt"
APP_SERVER_QUOTA_TIMEOUT_SEC = 5


def sandbox_writable_root_override(*directories: Path | str) -> list[str]:
    roots = json.dumps([str(directory) for directory in directories])
    return ["-c", f"sandbox_workspace_write.writable_roots={roots}"]


def _user_config() -> dict[str, Any] | None:
    """The user's Codex configuration; None when it cannot be read."""
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):  # Codex reports a file it cannot read itself
        return None


def _windows_sandbox_choice() -> str | None:
    """The sandbox the user's configuration names on Windows; empty for none, None when it cannot be read."""
    config = _user_config()
    if config is None:
        return None
    windows, features = config.get("windows"), config.get("features")
    if isinstance(windows, dict) and windows.get("sandbox"):
        return str(windows["sandbox"])
    if isinstance(features, dict):  # how older versions stored the choice
        if features.get("elevated_windows_sandbox"):
            return "elevated"
        if any("windows_sandbox" in name and value for name, value in features.items()):
            return "unelevated"
    return ""


def windows_sandbox_override() -> list[str]:
    """Per-run options that make `workspace-write` writable on a Windows where Codex has no sandbox selected.

    Only Codex's interactive setup writes `windows.sandbox`; after a plain `codex login` it is missing, and Codex then
    runs `workspace-write` as read-only without an error (measured with codex-cli 0.180.0 on Windows 10). `unelevated`
    needs no administrator; a choice the user made is left alone.
    """
    return ["-c", 'windows.sandbox="unelevated"'] if ON_WINDOWS and _windows_sandbox_choice() == "" else []


def permission_gaps() -> dict[str, list[str]]:
    """Codex's own sandbox holds every level, except on Windows: only its `elevated` sandbox closes the network there,
    the other one merely asks programs not to use it."""
    gaps: dict[str, list[str]] = {level: [] for level in LEVELS}
    if ON_WINDOWS and _windows_sandbox_choice() != "elevated":
        gaps[EDIT] = ["network"]
    return gaps


def parse_codex_login_status(output: str) -> str:
    output = output.casefold()
    if "logged in using chatgpt" in output:
        return "subscription"
    if re.search(r"\bapi[\s_-]+key\b", output):
        return "api"
    return "unknown"


def _epoch_utc(value: Any) -> str | None:
    if type(value) in (int, float):
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError, OSError):
            pass
    return None


def parse_codex_rate_limits(rate_limits: Any) -> list[QuotaWindow]:
    windows: list[QuotaWindow] = []
    if not isinstance(rate_limits, dict):
        return windows
    for period in ("primary", "secondary"):
        window = rate_limits.get(period)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent", window.get("usedPercent"))
        minutes = window.get("window_minutes", window.get("windowDurationMins"))
        if type(used) not in (int, float) or not float("-inf") < used < float("inf"):
            continue
        if type(minutes) is not int or minutes <= 0:
            continue
        windows.append({
            "name": {300: "5h", 10080: "weekly"}.get(minutes, f"{minutes}m"),
            "remaining_percent": 100 - min(100, max(0, used)),
            "resets_at": _epoch_utc(window.get("resets_at", window.get("resetsAt"))),
        })
    return windows


def _event_rate_limits(event: dict[str, Any]) -> list[QuotaWindow]:
    if event.get("type") == "event_msg":
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "token_count":
            return parse_codex_rate_limits(payload.get("rate_limits"))
    return parse_codex_rate_limits(event.get("rate_limits"))


def _codex_sessions_dir() -> Path:
    configured_home = os.environ.get("CODEX_HOME")
    codex_home = Path(configured_home).expanduser() if configured_home else Path.home() / ".codex"
    return (codex_home / "sessions").resolve()


def rollout_usage(session_id: str, kind: str = "total_token_usage") -> dict[str, int]:
    """F32: from the thread's local rollout, as of its last recorded request: its running token total, or that
    request's own usage (`last_token_usage`)."""
    if not session_id:
        return {}
    total: dict[str, int] = {}
    try:
        for path in _codex_sessions_dir().rglob("rollout-*.jsonl"):
            if session_id not in path.name or path.resolve() != path or not path.is_file():
                continue
            with path.open(encoding="utf-8") as rollout:
                for line in rollout:
                    if '"token_count"' not in line:
                        continue
                    try:
                        payload = json.loads(line).get("payload") or {}
                        found = (payload.get("info") or {}).get(kind)
                    except (json.JSONDecodeError, AttributeError):
                        continue
                    if isinstance(found, dict):
                        total = {key: _int(found.get(key)) for key in CODEX_USAGE_FIELDS}
    except (OSError, UnicodeDecodeError):
        return {}
    return total


def _rollout_model(session_id: str) -> str:
    if not session_id:
        return ""
    try:
        for path in _codex_sessions_dir().rglob("rollout-*.jsonl"):
            if session_id not in path.name or path.resolve() != path or not path.is_file():
                continue
            with path.open(encoding="utf-8") as rollout:
                for line in rollout:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "turn_context":
                        continue
                    payload = event.get("payload")
                    model = payload.get("model") if isinstance(payload, dict) else None
                    return model if isinstance(model, str) else ""
            break
    except (OSError, RuntimeError, ValueError):
        pass
    return ""


def _latest_rollout_quota() -> tuple[list[QuotaWindow], str | None]:
    sessions = _codex_sessions_dir()
    rollouts = []
    for path in sessions.glob("*/*/*/*.jsonl"):
        with suppress(OSError, RuntimeError):
            if path.resolve() == path and path.is_file():
                rollouts.append((path.stat().st_mtime, path))
    for mtime, path in sorted(rollouts, reverse=True):
        result: tuple[list[QuotaWindow], str | None] = ([], None)
        try:
            with path.open(encoding="utf-8", errors="replace") as rollout:
                for line in rollout:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "event_msg":
                        continue
                    windows = _event_rate_limits(event)
                    if windows:
                        timestamp = normalize_utc(str(event.get("timestamp") or "")) or _epoch_utc(mtime)
                        result = windows, timestamp
        except OSError:
            continue
        if result[0]:
            return result
    return [], None



async def _app_server_quota(exe: str) -> list[QuotaWindow]:
    """Read the experimental account endpoint without opening a thread or making a model request."""
    managed = None
    try:
        async with asyncio.timeout(APP_SERVER_QUOTA_TIMEOUT_SEC):
            managed = await spawn_managed_process(
                [exe, "app-server"], cwd=Path.cwd(), stdin_pipe=True, stderr=asyncio.subprocess.DEVNULL,
            )
            stdin, stdout = managed.proc.stdin, managed.proc.stdout
            assert stdin is not None and stdout is not None

            async def send(message: dict[str, Any]) -> None:
                stdin.write(json.dumps(message).encode("utf-8") + b"\n")
                await stdin.drain()

            async def response(request_id: int) -> dict[str, Any]:
                while line := await stdout.readline():
                    message = json.loads(line)
                    if isinstance(message, dict) and message.get("id") == request_id:
                        result = message.get("result")
                        if isinstance(result, dict) and "error" not in message:
                            return result
                        break
                raise ValueError("App-server request failed")

            await send({
                "id": 1, "method": "initialize",
                "params": {
                    "clientInfo": {"name": "brainswat", "version": "1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            })
            await response(1)
            await send({"method": "initialized"})
            await send({"id": 2, "method": "account/rateLimits/read"})
            return parse_codex_rate_limits((await response(2)).get("rateLimits"))
    except (OSError, RuntimeError, ValueError, TimeoutError):
        return []
    finally:
        if managed is not None:
            try:
                await managed.terminate_tree()
            finally:
                managed.close_handle()


CODEX_USAGE_FIELDS = (
    "input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens",
)


def codex_turn_usage(usage: Any, baseline: dict[str, Any] | None = None) -> dict[str, Any]:
    """F32: one round's usage from `turn.completed`.

    Codex reports the thread's running total there (codex-rs exec `usage_from_last_total`), and a resumed
    thread keeps counting from the earlier rounds (seen in rollouts, 2026-12-07), so a resume subtracts the
    total the thread had before it. Cached input is counted inside input_tokens, so it is split out.
    """
    if not isinstance(usage, dict):
        return {}
    base = baseline or {}
    usage = {key: max(0, _int(usage.get(key)) - _int(base.get(key))) for key in CODEX_USAGE_FIELDS}
    cached = _int(usage.get("cached_input_tokens"))
    return add_usage({}, {
        "input_tokens": max(0, _int(usage.get("input_tokens")) - cached),
        "cache_read_tokens": cached,
        "cache_write_tokens": usage.get("cache_write_input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "reasoning_tokens": usage.get("reasoning_output_tokens"),
        "num_turns": 1,
    })


class CodexCliAdapter(ExecutorAdapter):
    """Drives local `codex exec` non-interactively with stdin prompt & JSONL event parsing."""

    executor_type = "codex"
    instruction_file = "AGENTS.md"
    per_task_env_mcp = True

    def __init__(
        self,
        agent_id: str = "local-codex-1",
        *,
        codex_bin: str = "codex",
        model_hint: str = "",
        reasoning_effort: str = "",
        max_concurrency: int = 1,
    ) -> None:
        super().__init__(agent_id, max_concurrency=max_concurrency)
        self.codex_bin = codex_bin
        self.model_hint = model_hint.strip()
        eff = reasoning_effort.strip().lower()
        self.reasoning_effort = eff if eff in VALID_CODEX_EFFORTS else ""
        self._stream_quota: tuple[list[QuotaWindow], str] | None = None
        # F32: each thread's last reported running token total, the baseline for its next resume.
        self._thread_totals: dict[str, dict[str, int]] = {}

    async def probe_account(self) -> ExecutorAccount:
        source = "codex login status"
        exe = shutil.which(self.codex_bin) or self.codex_bin
        windows = await _app_server_quota(exe)
        if windows:
            now = utc_now_iso()
            return account_result("codex app-server", "subscription", windows=windows, checked_at=now, observed_at=now)
        output, error = await read_account_cli([exe, "login", "status"], merge_stderr=True)
        if error:
            return account_result(source, error=error)
        mode = parse_codex_login_status(output)
        if mode == "unknown":
            return account_result(source, error="Unrecognized login status")
        if mode == "api":
            return account_result(source, mode)
        try:
            windows, observed_at = await asyncio.to_thread(_latest_rollout_quota)
        except (OSError, RuntimeError):
            return account_result("codex rollout", mode, error="Could not read session quota")
        if self._stream_quota:
            stream_windows, stream_observed_at = self._stream_quota
            if observed_at is None or datetime.fromisoformat(stream_observed_at) >= datetime.fromisoformat(observed_at):
                return account_result("codex exec", mode, windows=stream_windows, observed_at=stream_observed_at)
        return account_result("codex rollout" if windows else source, mode, windows=windows, observed_at=observed_at)

    async def probe(self) -> WorkerCapabilityProfile:
        exe = shutil.which(self.codex_bin)
        return WorkerCapabilityProfile(
            agent_id=self.agent_id,
            executor_type=self.executor_type,
            adapter_mode="cli_exec",
            health="READY" if exe else "OFFLINE",
            capabilities=["code_edit", "refactor", "unit_test", "static_review", "shell_exec", "windows_build"],
            max_concurrency=self.max_concurrency,
            current_load=self.current_load,
            model_hint=self.model_hint,
            reasoning_effort=self.reasoning_effort,
            available_models=await discover_codex_cli_models(exe) if exe else [],
            cli_version=await asyncio.to_thread(discover_cli_version, exe) if exe else "",
            strengths_hint="High-precision backend logic, complex refactoring, strict unit tests, static code review.",
            health_detail=f"Resolved binary: {exe}" if exe else f"Binary '{self.codex_bin}' not found in PATH",
            permission_gaps=await asyncio.to_thread(permission_gaps),
        )

    def _launch_env(self, invocation: ExecutionInvocation | None = None) -> dict[str, str]:
        return {**super()._launch_env(invocation), **package_cache_env(invocation)}

    @staticmethod
    def _write_options(invocation: ExecutionInvocation, *, resume: bool) -> list[str]:
        """The options of a `workspace-write` run beside its mode."""
        cmd = windows_sandbox_override()
        if invocation.permission_level:
            # Both keys always: otherwise the user's own configuration would decide what a level means.
            network = json.dumps(invocation.permission_level == EDIT_NET)
            cmd += ["-c", f"sandbox_workspace_write.network_access={network}",
                    *sandbox_writable_root_override(*writable_dirs(invocation))]
        elif invocation.output_summary_path:
            directory = invocation.output_summary_path.parent
            cmd += sandbox_writable_root_override(directory) if resume else ["--add-dir", str(directory)]
        return cmd

    def servers_off(self, *names: str) -> list[str]:
        """Per-run options that keep a guest from MCP servers of the user's own configuration. Only those that are in
        it: Codex rejects an option for a server it does not know, which also ends a run when the file is unreadable."""
        if not self.guest:
            return []
        config = _user_config()
        known = names if config is None else config.get("mcp_servers") or {}
        return [part for name in names if name in known for part in ("-c", f"mcp_servers.{name}.enabled=false")]

    def build_command(self, invocation: ExecutionInvocation, *, force_fresh: bool = False) -> list[str]:
        # No `--trust`: it persists trust for the worktree in the user's ~/.codex/config.toml, and a trusted
        # project's own config (which an agent-written branch could supply) may run MCP commands outside the
        # sandbox. Everything a run needs is passed per invocation instead.
        model, effort = self.model_hint, self.effort_for(invocation)
        exe = shutil.which(self.codex_bin) or self.codex_bin
        sandbox = "read-only" if invocation.sandbox_mode == "read-only" else "workspace-write"
        if invocation.permission_level == FULL:
            sandbox = "danger-full-access"
        if not force_fresh and invocation.resume_session_id and invocation.followup_prompt:
            # `exec resume` has no --sandbox/--add-dir: untrusted, it would default to read-only and the fix
            # round could change nothing. Set both through per-run config overrides (TOML values).
            cmd = [
                exe,
                "exec",
                "resume",
                "--json",
                "--all",
                "-c",
                f"sandbox_mode={json.dumps(sandbox)}",
                "-c",
                APPROVAL_POLICY_OVERRIDE,
            ]
            if sandbox == "workspace-write":
                cmd.extend(self._write_options(invocation, resume=True))
            if model:
                cmd.extend(["-m", model])
            if effort:
                cmd.extend(["-c", f"model_reasoning_effort={effort}"])
            if invocation.env_mcp is not None:
                cmd.extend(invocation.env_mcp.codex_overrides())
            if invocation.skills_dir:
                cmd.extend(CODEX_OPTIONS)
            cmd.extend([invocation.resume_session_id, "-"])
            return cmd

        cmd = [
            exe,
            "exec",
            "--json",
            "-C",
            str(invocation.worktree_path),
            "--sandbox",
            sandbox,
            "-c",
            APPROVAL_POLICY_OVERRIDE,
        ]
        if sandbox == "workspace-write":
            cmd.extend(self._write_options(invocation, resume=False))
        if model:
            cmd.extend(["-m", model])
        if effort:
            cmd.extend(["-c", f"model_reasoning_effort={effort}"])
        if invocation.env_mcp is not None:
            # B63: the `ma-env` server rides on this run only; ~/.codex/config.toml stays untouched.
            cmd.extend(invocation.env_mcp.codex_overrides())
        if invocation.skills_dir:
            cmd.extend(CODEX_OPTIONS)
        cmd.append("-")
        return cmd

    @staticmethod
    def _error_text(evt: dict[str, Any]) -> str:
        err = evt.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        return str(evt.get("message") or err or evt)

    @staticmethod
    def _format_codex_jsonl_event(evt: dict[str, Any]) -> tuple[str | None, str | None]:
        """Return `(clean_stream_msg, assistant_text_if_any)` from a `codex exec --json` line."""
        etype = str(evt.get("type") or "")
        if etype in ("thread.started", "turn.started", "turn.completed", "item.started", "item.updated"):
            return None, None
        if etype == "item.completed" and isinstance(evt.get("item"), dict):
            item = evt["item"]
            itype = str(item.get("type") or "")
            if itype in ("agent_message", "assistant_message", "message"):
                txt = str(item.get("text") or "").strip()
                if txt:
                    return f"💬 {txt[:1200]}", txt[:FINAL_MESSAGE_LIMIT]
                return None, None
            if itype == "mcp_tool_call":
                srv = item.get("server") or "mcp"
                tool = item.get("tool") or item.get("name") or "call"
                err = item.get("error")
                status = str(item.get("status") or "")
                prefix = "❌" if (err or status == "failed") else "🔧"
                detail = f" -> {str(err)[:160]}" if err else ""
                return f"{prefix} MCP `{srv}.{tool}`{detail}", None
            if itype == "command_execution":
                cmd_str = str(item.get("command") or "").strip().replace("\n", " ")[:120]
                rc = item.get("exit_code")
                prefix = "❌" if (rc not in (None, 0)) else "🔧"
                rc_tag = f" (exit {rc})" if rc is not None else ""
                return f"{prefix} `{cmd_str}`{rc_tag}", None
            if itype == "reasoning":
                return None, None
        if etype in ("error", "turn.failed"):
            return f"❌ {CodexCliAdapter._error_text(evt)[:240]}", None
        msg = str(evt.get("message") or "").strip()
        return (msg[:240] if msg else None), None

    async def _launch(
        self,
        invocation: ExecutionInvocation,
        prompt_text: str,
        *,
        force_fresh: bool = False,
    ) -> ExecutionHandle:
        cmd = self.build_command(invocation, force_fresh=force_fresh)
        at = 3 if cmd[2:3] == ["resume"] else 2
        cmd[at:at] = self.servers_off("ma-broker", *([ENV_MCP_NAME] if invocation.env_mcp is None else []))
        prompt_text = with_summary_instructions(invocation, prompt_text)
        is_resume = not force_fresh and bool(invocation.resume_session_id and invocation.followup_prompt)
        sub_env = self._launch_env(invocation)
        previous_summary = summary_mtime(invocation.output_summary_path)
        sid = invocation.resume_session_id
        # Read before the round runs: it appends to the same rollout.
        baseline = (self._thread_totals.get(sid) or rollout_usage(sid)) if is_resume else {}
        with executor_launch("Codex"):
            managed = await spawn_managed_process(cmd, cwd=invocation.worktree_path, env=sub_env, stdin_pipe=True)
        try:
            assert managed.proc.stdin is not None
            # The CLI may exit before consuming stdin. Read its diagnostics from stdout.
            with suppress(BrokenPipeError, ConnectionResetError):
                managed.proc.stdin.write(prompt_text.encode("utf-8"))
                await managed.proc.stdin.drain()
            managed.proc.stdin.close()
        except BaseException:
            await managed.reap()
            raise
        return ExecutionHandle(
            execution_id=f"codex-{uuid.uuid4().hex[:8]}",
            agent_id=self.agent_id,
            invocation=invocation,
            backend_ref={
                "managed": managed,
                "last_message": "",
                "summary_mtime": previous_summary,
                "session_id": invocation.resume_session_id if is_resume else "",
                "resumed": is_resume,
                "usage_baseline": baseline,
            },
        )

    async def start(self, invocation: ExecutionInvocation) -> ExecutionHandle:
        if invocation.resume_session_id and invocation.followup_prompt:
            resume_text = f"{invocation.followup_prompt}\n\nWorking directory: `{invocation.worktree_path}`\n"
            if not is_read_only(invocation):
                resume_text += f"If writing structured summary JSON, write to: `{invocation.output_summary_path}`\n"
            handle = await self._launch(invocation, resume_text, force_fresh=False)
        else:
            prompt_text = invocation.prompt_file.read_text(encoding="utf-8")
            handle = await self._launch(invocation, prompt_text, force_fresh=True)
        self.current_load += 1
        return handle

    async def stream_events(self, handle: ExecutionHandle) -> AsyncIterator[ExecutionEvent]:
        managed: ManagedProcess = handle.backend_ref["managed"]
        transcript_lines: list[str] = []
        environment_reason = None
        reconnects: set[str] = set()
        turn_completed = False
        work_started = False
        startup_diagnostics: list[str] = []
        mode_tag = f"resumed {handle.backend_ref.get('session_id', '')[:12]}" if handle.backend_ref.get("resumed") else "new session"
        yield ExecutionEvent(kind="started", message=f"Codex exec started ({handle.invocation.task_id}, {mode_tag})")
        try:
            assert managed.proc.stdout is not None
            deadline = asyncio.get_running_loop().time() + handle.invocation.timeout_sec
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    await managed.terminate_tree()
                    handle.backend_ref["timed_out"] = True
                    yield ExecutionEvent(kind="failed", message="Codex exec timed out", stage="TIMED_OUT")
                    return
                try:
                    raw_line = await asyncio.wait_for(managed.proc.stdout.readline(), timeout=min(remaining, 15.0))
                except asyncio.TimeoutError:
                    continue
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                transcript_lines.append(line)
                diagnostic = None
                try:
                    evt = json.loads(line)
                    if not isinstance(evt, dict):
                        continue
                    windows = _event_rate_limits(evt)
                    if windows:
                        observed_at = normalize_utc(str(evt.get("timestamp") or ""))
                        if observed_at is None:
                            observed_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                        self._stream_quota = windows, observed_at
                    if evt.get("type") == "thread.started" and evt.get("thread_id"):
                        handle.backend_ref["session_id"] = str(evt["thread_id"])
                    event_type = evt.get("type")
                    item = evt.get("item")
                    if event_type in ("item.started", "item.updated", "item.completed"):
                        if isinstance(item, dict) and item.get("type") == "error":
                            if not work_started and len(startup_diagnostics) < 30:
                                startup_diagnostics.append(self._error_text(item)[:1500])
                        else:
                            work_started = True
                    elif event_type == "turn.completed":
                        work_started = True
                    if event_type in ("error", "turn.failed"):
                        diagnostic = self._error_text(evt)
                        handle.backend_ref["last_error"] = diagnostic[:1500]
                    elif event_type == "turn.completed":
                        turn_completed = True
                        total = evt.get("usage")
                        handle.backend_ref["usage"] = codex_turn_usage(total, handle.backend_ref.get("usage_baseline"))
                        thread = str(handle.backend_ref.get("session_id") or "")
                        if thread and isinstance(total, dict):
                            self._thread_totals[thread] = {key: _int(total.get(key)) for key in CODEX_USAGE_FIELDS}
                    clean_msg, assistant_txt = self._format_codex_jsonl_event(evt)
                    if assistant_txt:
                        handle.backend_ref["last_message"] = assistant_txt[:2000]
                        handle.backend_ref["final_message"] = assistant_txt
                except json.JSONDecodeError:
                    diagnostic = line
                    handle.backend_ref["last_raw"] = line[:1500]
                    clean_msg = line[:240]

                if diagnostic:
                    if not work_started and len(startup_diagnostics) < 30:
                        startup_diagnostics.append(diagnostic[:1500])
                    reason = cli_environment_reason("Codex", diagnostic)
                    note_quota_exhaustion(handle.backend_ref, diagnostic)
                    if _WORKSPACE_ROUTING_FAILURE.search(diagnostic):
                        reason = reason or "Codex workspace routing discovery failed. Check connectivity and CLI login."
                    reconnect = _RECONNECT_ATTEMPT.search(diagnostic)
                    if reconnect:
                        reconnects.add(reconnect[1])
                        if len(reconnects) >= 2:
                            reason = reason or "Codex repeatedly lost its connection. Check network connectivity."
                        clean_msg = "Codex is reconnecting."
                    if reason:
                        environment_reason = reason
                        clean_msg = reason
                if clean_msg:
                    yield ExecutionEvent(kind="progress", message=clean_msg)

            rc = await managed.proc.wait()
            if not handle.cancelled:
                capture_message_summary(handle, str(handle.backend_ref.get("final_message") or ""))
            if not handle.cancelled and not work_started and not has_fresh_result(handle):
                failure = startup_environment_failure("Codex", "\n".join(startup_diagnostics), rc)
                if failure:
                    handle.backend_ref["environment_failure"] = failure
                    yield ExecutionEvent(kind="failed", message=failure["detail"], stage="FAILED_ENVIRONMENT")
                    return
            if (
                environment_reason
                and not handle.cancelled
                and not turn_completed
                and (rc != 0 or not handle.backend_ref.get("last_message"))
                and not has_fresh_result(handle)
            ):
                yield ExecutionEvent(kind="failed", message=environment_reason, stage="FAILED_ENVIRONMENT")
                return
            if (
                rc != 0
                and handle.backend_ref.get("resumed")
                and not handle.backend_ref.get("last_message")
                and not handle.cancelled
            ):
                managed.close_handle()
                yield ExecutionEvent(kind="progress", message="⚠️ Thread resume unavailable; rerunning as a fresh session with the full task")
                inv = handle.invocation
                full_prompt = (
                    fresh_followup_prompt(inv, inv.followup_prompt)
                    if inv.followup_prompt
                    else inv.prompt_file.read_text(encoding="utf-8")
                )
                fb_handle = await self._launch(inv, full_prompt, force_fresh=True)
                handle.backend_ref["managed"] = fb_handle.backend_ref["managed"]
                handle.backend_ref["summary_mtime"] = fb_handle.backend_ref["summary_mtime"]
                handle.backend_ref["resumed"] = False
                handle.backend_ref["session_id"] = ""
                handle.backend_ref["usage_baseline"] = {}
                handle.backend_ref.pop("last_error", None)
                handle.backend_ref.pop("last_raw", None)
                async for ev in self.stream_events(handle):
                    yield ev
                return
            if handle.cancelled:
                yield ExecutionEvent(kind="cancelled", message="Codex execution cancelled", stage="CANCELLED")
            elif rc == 0:
                yield ExecutionEvent(kind="finished", message="Codex exec finished")
            else:
                yield ExecutionEvent(kind="failed", message=f"Codex exited with code {rc}", stage="FAILED_EXECUTOR")
        finally:
            if transcript_lines and handle.invocation.artifact_dir:
                try:
                    handle.invocation.artifact_dir.mkdir(parents=True, exist_ok=True)
                    (handle.invocation.artifact_dir / "transcript.log").write_text(
                        "\n".join(transcript_lines) + "\n", encoding="utf-8"
                    )
                except OSError:
                    pass
            cur_managed: ManagedProcess | None = handle.backend_ref.get("managed")
            if cur_managed is managed:
                await managed.reap()
                self.current_load = max(0, self.current_load - 1)

    async def send_followup(self, handle: ExecutionHandle, feedback_prompt: str) -> ExecutionHandle:
        combined = (
            f"Continue the task in `{handle.invocation.worktree_path}`.\n"
            f"Fix the root cause concisely without expanding scope.\n\n{feedback_prompt}\n"
        )
        if not is_read_only(handle.invocation):
            # Without this the round-1 summary file is left stale (seen with codex-cli 0.173.0). A read-only round
            # gets READ_ONLY_SUMMARY_NOTE at launch instead.
            combined += f"\nAfterwards, overwrite the structured summary JSON at `{handle.invocation.output_summary_path}`.\n"
        session_id = str(handle.backend_ref.get("session_id") or "")
        if session_id:
            # Resume the round-1 thread: it keeps the task, what it already read and the provider's warm cache.
            inv = replace(handle.invocation, resume_session_id=session_id, followup_prompt=combined)
            followup = await self._launch(inv, combined, force_fresh=False)
        else:
            inv = handle.invocation
            followup = await self._launch(inv, fresh_followup_prompt(inv, combined), force_fresh=True)
        self.current_load += 1
        return followup

    async def cancel(self, handle: ExecutionHandle, reason: str) -> None:
        handle.cancelled = True
        managed: ManagedProcess | None = handle.backend_ref.get("managed")
        if managed:
            await managed.terminate_tree()

    async def collect_summary(self, handle: ExecutionHandle) -> ExecutorOutputSummary:
        sid = str((handle.backend_ref or {}).get("session_id") or "")
        model = self.model_hint or _rollout_model(sid)
        metadata = {"session_id": sid, "model": model, "reasoning_effort": self.effort_for(handle.invocation)}
        if handle.cancelled:
            return ExecutorOutputSummary(executor_status="CANCELLED", summary="Cancelled", **metadata)
        if handle.backend_ref.get("timed_out"):
            return ExecutorOutputSummary(executor_status="TIMED_OUT", summary="Timed out", **metadata)
        ref = handle.backend_ref
        final_message = ref.get("final_message") or ref.get("last_message") or ""
        raw = read_summary_file(handle.invocation.output_summary_path)
        if raw is not None:
            output = ExecutorOutputSummary(
                executor_status=raw.get("executor_status", "SUCCESS"),
                summary=str(raw.get("summary", "")),
                review_findings=raw.get("review_findings", []),
                blockers=raw.get("blockers", []),
                notes_for_orchestrator=raw.get("notes_for_orchestrator", ""),
                needs_permission=permission_request(raw),
                **metadata,
            )
            return finalize_file_summary(output, final_message)
        output = output_summary_from_message(final_message, **metadata)
        if output is not None:
            return output
        fallback = ref.get("last_message") or ref.get("last_error") or ref.get("last_raw") or "Codex completed execution."
        return ExecutorOutputSummary(executor_status="SUCCESS", summary=fallback[:1500], **metadata)
