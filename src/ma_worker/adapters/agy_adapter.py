"""AGY adapter: the official `agy` CLI (or the google-antigravity SDK) in headless mode.

Verified against agy 1.5.23 on 2026-12-03 (real run: `-p … --output-format stream-json --mode
accept-edits --resume <conversation_id>`). There is deliberately no AGY Desktop bridge: driving the desktop
app's local endpoint with its CSRF token is not an official interface (removed in H3).

Confinement (measured with agy 1.6.2 on 2026-12-23, Linux and Windows 11): no `--dangerously-skip-permissions`, which
auto-approves `write_file` to any path. Instead `--mode accept-edits` (file edits auto-approved inside the workspace and
`--add-dir` roots only), `--sandbox`, and per-run `--settings`:

- `toolPermission: proceed-in-sandbox` runs every command inside the sandbox without asking (B169). It must not be
  combined with `command(*)`: the model can mark a command `BypassSandbox: true`, a matching allow rule approves that too
  (a `deny: unsandboxed(*)` rule does not stop it), and the command then writes anywhere.
- The sandbox hides most of what is outside the workspace. A `read_file(<dir>)` rule makes a directory readable, and only
  that, for commands as well: without the repository's git directory every `git` command fails in a worktree, and without
  the Python environment `python` is another one or none (B187). See `sandbox_read_dirs`.
- The sandbox has no network until a `read_url(<domain>)` rule opens it, for commands too; `read_url(*)` opens
  every host by name, on ports 80 and 443 only; on Linux nothing on the machine itself is reachable, on
  Windows its loopback services are (measured).
  A proxy named in git's own configuration bypasses the sandbox's and fails there: see GIT_PROXY_NOTE.
- A refused action ends the turn (an "…auto-denied…" line, exit code 0). The adapter resumes the session and tells it to
  go on without the action, at most MAX_REFUSALS times; then the run fails.
- A machine without a sandbox (Windows before 11 24H2, Linux without user namespaces) refuses every command under
  `proceed-in-sandbox`. There `command(*)` stays, unconfined, and the executor's health detail says so.

Permission levels (measured with agy 1.6.4 on 2026-12-24 on Linux, a local stand-in answering for the model):

- `edit` leaves `read_url(*)` out, so commands have no network; `edit_net` has it.
- Both name the worktree and the report directory in `write_file(<dir>)` rules: without one, commands in the sandbox
  could not write the workspace in that measurement. The rules open nothing else. A task without a level has them too.
- `full` is the one exception to "never `command(*)` while there is a sandbox": it runs without the sandbox on purpose.

The sandbox allows /tmp. A read-only run (`--mode plan`, no `--add-dir`) returns its summary as the final message, which
the adapter saves to the summary path (B80). A managed Brain turn allows no command at all (AGY_BRAIN_ALLOW).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, AsyncIterator


from ma_core.config import utc_now_iso
from ma_core.permission_levels import EDIT, EDIT_NET, FULL, LEVELS, READ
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
    git_common_dir,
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
from ma_worker.project_prepare import CACHE_ENV
from ma_worker.discovery import discover_cli_models, discover_cli_version
from ma_worker.win_job import ManagedProcess, spawn_managed_process

VALID_AGY_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
_NO_SANDBOX_RE = re.compile(r"--mode auto is not available: ([^\n]*(?:sandbox|namespace)[^\n]*)", re.I)
# Per-run settings (never saved). They replace the user's settings.json allow list for the run, so the Worker's `ma-env`
# MCP tools must be allowed here too or AGY auto-denies them (B73). Allowed for every run: the adapter does not know which
# Envs an agent holds, and the ma-env server itself checks each call against this agent's authorized Envs (MA_AGENT_ID),
# so an agent without Env access gets nothing. `read_url` is what opens the command sandbox's network, which is closed
# otherwise: tasks fetch sources and packages. (Codex's own sandbox stays closed unless the user's Codex settings open it.)
AGY_RUN_ALLOW = ("mcp(ma-env/*)", "read_url(*)")
AGY_OFFLINE_ALLOW = ("mcp(ma-env/*)",)
AGY_FULL_ALLOW = ("command(*)", "read_file(*)", "write_file(*)", *AGY_RUN_ALLOW)
# A managed Brain turn: MCP tools only, no command (see the module text).
AGY_BRAIN_ALLOW = ("mcp(ma-env/*)", "mcp(ma-broker/*)")
MAX_REFUSALS = 3
SANDBOX_NOTE = (
    "\n\n---\n## Command sandbox\n"
    "Terminal commands run in a sandbox: they can write only in the workspace and the temporary directory. "
    "This repository's git data is read-only: to fetch anything into git, use a temporary clone and delete it afterwards. "
    "Nobody can approve leaving it, so never request a bypass; a refused request interrupts the run.\n"
)
GIT_PROXY_NOTE = (
    "This machine's git configuration names its own proxy, which does not work in the sandbox. Run git commands that use "
    "the network as `git -c http.proxy={proxy} ...`.\n"
)
REFUSED_FOLLOWUP = (
    "Your last action was refused: nobody can approve one in this run, and commands cannot leave the sandbox. Do not ask "
    "for it again or try another way to the same result. Go on with the rest of the task inside the workspace, and name "
    "what you could not do in the summary's `blockers`."
)
REFUSED_NEEDS_LEVEL = (
    " Only when the task itself cannot be done without it: stop and name the level it needs in `needs_permission`, as "
    "your instructions say."
)


def agy_run_settings(allow: tuple[str, ...], *, commands_in_sandbox: bool = False) -> str:
    settings: dict[str, Any] = {"permissions": {"allow": list(allow)}}
    if commands_in_sandbox:
        settings["toolPermission"] = "proceed-in-sandbox"
    return json.dumps(settings, separators=(",", ":"))


def _windows_build() -> int | None:
    return sys.getwindowsversion().build if os.name == "nt" else None


def _git_names_a_proxy(worktree: Path, env: Mapping[str, str]) -> bool:
    """A configured `http.proxy` wins over the sandbox's HTTPS_PROXY, whose certificate is the only one trusted there."""
    try:
        found = subprocess.run(
            ["git", "config", "--get", "http.proxy"], cwd=worktree, env=dict(env), capture_output=True,
            stdin=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return found.returncode == 0 and bool(found.stdout.strip())


def _path_rules(kind: str, paths: Iterable[Path | str]) -> list[str]:
    # A rule ends at its parenthesis, and a star in it is a wildcard.
    return [f"{kind}({path})" for path in paths if not set("()*") & set(str(path))]


def _python_env_dirs(venv: Path) -> list[Path]:
    """A virtual environment and the interpreter it was made from."""
    try:
        config = (venv / "pyvenv.cfg").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    dirs = [venv]
    for line in config.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "home" and value.strip():
            home = Path(value.strip())  # Windows: the installation itself; elsewhere its `bin`
            for path in dict.fromkeys((home, home.resolve())):
                dirs += [path] if os.name == "nt" else [path, path.parent / "lib"]
    return dirs


def sandbox_read_dirs(worktree: Path, env: Mapping[str, str]) -> list[Path]:
    """What a task's commands must read outside the workspace: git data, the Python environment, the user's tools."""
    home = Path.home()
    dirs = [git_common_dir(worktree)]
    if env.get(CACHE_ENV):
        dirs.append(Path(env[CACHE_ENV]))  # holds the project's prepared environment
    for entry in env.get("PATH", "").split(os.pathsep):
        path = Path(entry)
        if not entry or not path.is_absolute():
            continue
        dirs += _python_env_dirs(path.parent)
        if path.is_relative_to(home):  # tools installed for the user; the sandbox shows the system's own
            dirs += [path, path.parent / "lib" / "node_modules"]
    return [
        path for path in dict.fromkeys(filter(None, dirs))
        if path.is_dir() and not home.is_relative_to(path)  # never the whole home directory
    ]


PERMISSION_DENIED_MARKER = "auto-denied"
_DENIED_PERMISSION_RE = re.compile(r'required the "([^"]+)" permission')
_READ_ACTIONS = frozenset({
    "read",
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "find_by_name",
    "grep_search",
})
_WRITE_ACTIONS = frozenset({
    "write",
    "edit",
    "write_file",
    "write_to_file",
    "edit_file",
    "delete_file",
    "create_file",
    "remove_file",
    "move_file",
    "rename_file",
    "replace_file_content",
    "multi_replace_file_content",
})


def _denied_action_kind(action: str) -> str:
    low = action.lower()
    if low in _READ_ACTIONS or low.startswith(("read_", "view_")):
        return "read"
    if low in _WRITE_ACTIONS or low.startswith(("write_", "edit_", "delete_")):
        return "write"
    return "other"


def _looks_like_real_path(value: str) -> bool:
    if not value or ("<" in value and ">" in value) or "*" in value or value == "...":
        return False
    return "/" in value or "\\" in value


def _extract_denied_path(denied: str, action: str) -> str:
    prefix = f"{action}("
    start = denied.find(prefix)
    while start != -1:
        pos = start + len(prefix)
        depth = 1
        while pos < len(denied) and depth > 0:
            ch = denied[pos]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            pos += 1
        if depth == 0:
            candidate = denied[start + len(prefix) : pos - 1].strip().strip("'\"")
            if _looks_like_real_path(candidate):
                return candidate
        start = denied.find(prefix, start + len(prefix))
    return ""


def _format_permission_denied_summary(denied: str) -> str:
    match = _DENIED_PERMISSION_RE.search(denied)
    action = match.group(1).strip() if match else ""
    kind = _denied_action_kind(action)
    path = _extract_denied_path(denied, action) if kind in ("read", "write") else ""
    if action:
        target = f" on {path}" if path else ""
        fact = f'AGY was refused the "{action}" permission{target}.'
    else:
        fact = "AGY was refused an action."
    if kind == "read":
        guidance = (
            "Place the needed file in the workspace or include its contents in the task description; "
            "do not skip permission checks."
        )
    elif kind == "write":
        guidance = (
            "Write only to files inside the workspace (read-only tasks cannot write files); "
            "do not skip permission checks."
        )
    else:
        guidance = (
            "This run does not allow that action; adjust the task so it is not needed, "
            "and do not skip permission checks."
        )
    return f"{fact} {guidance}\n\n{denied}"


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
    """F32: token counts from AGY's final `result` event. Cache reads are not part of its input_tokens (a request with
    2,481 input tokens read 10,560 from the cache, AGY 1.6.2), whatever its total_tokens adds up to.

    A resumed conversation counts on from its earlier rounds here; `AgyRoundUsage` gives one round's own.
    """
    if not isinstance(result, dict) or not isinstance(result.get("usage"), dict):
        return {}
    usage = result["usage"]
    return add_usage({}, {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_tokens"),
        "reasoning_tokens": usage.get("thinking_tokens"),
        "num_turns": result.get("num_turns"),
    })


class AgyRoundUsage:
    """B48: what one AGY process used, from its stream events.

    The `result` event's totals (tokens and `num_turns`) cover the whole conversation, earlier processes included.
    Each step reports its own tokens, and their sum is exactly what the process added (AGY 1.6.2, 2026-12-23).
    """

    def __init__(self) -> None:
        self._steps: dict[tuple[Any, Any], dict[str, Any]] = {}

    def note(self, evt: dict[str, Any]) -> None:
        step = evt.get("step_update")
        if isinstance(step, dict) and isinstance(step.get("usage"), dict):
            self._steps[evt.get("conversation_id"), step.get("step_index")] = step["usage"]  # a step's last word counts

    def total(self, result: Any) -> dict[str, Any]:
        """The round's usage; the result's own numbers when no step reported any."""
        if not self._steps:
            return agy_result_usage(result)
        keys = {key for usage in self._steps.values() for key in usage}
        return agy_result_usage({
            "usage": {key: sum(_int(usage.get(key)) for usage in self._steps.values()) for key in keys},
            "num_turns": 1,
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
        self._sandbox_missing: str | None = None  # why this machine has no command sandbox; "" when it has one

    async def probe_account(self) -> ExecutorAccount:
        return await _probe_agy_account(self.agy_bin, self.model_hint)

    async def sandbox_missing(self) -> str:
        """Why AGY cannot confine commands on this machine, or "" when it can. Asked once; calls no model.

        `/config` with Auto mode, which needs the sandbox, prints the reason. When the answer is unclear the sandbox
        counts as there: commands are then refused rather than run unconfined.
        """
        if self._sandbox_missing is None:
            build = _windows_build()
            if build is not None and build < 26100:
                self._sandbox_missing = "it needs Windows 11 24H2 or later"
            else:
                output, error = await read_account_cli([
                    shutil.which(self.agy_bin) or self.agy_bin, "-p", "/config", "--sandbox", "--mode", "auto",
                ], merge_stderr=True)
                if error:
                    return ""  # ask again next time
                match = _NO_SANDBOX_RE.search(output)
                self._sandbox_missing = match.group(1).strip()[:300] if match else ""
        return self._sandbox_missing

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
        gaps: dict[str, list[str]] = {level: [] for level in LEVELS}
        if exe and (missing := await self.sandbox_missing()):
            detail += f". Commands run without a sandbox on this machine: {missing}"
            gaps |= {READ: ["write"], EDIT: ["write", "network"], EDIT_NET: ["write"]}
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
            permission_gaps=gaps,
        )

    def build_command(
        self,
        invocation: ExecutionInvocation,
        prompt_text: str,
        *,
        resume_session_id: str = "",
        allow: tuple[str, ...] = AGY_RUN_ALLOW,
        commands_in_sandbox: bool = False,
        add_dirs: tuple[Path, ...] = (),
    ) -> list[str]:
        """`allow`: the run's permission rules. `commands_in_sandbox`: run commands without asking, inside the sandbox
        only. `add_dirs`: more directories to read (in `plan` mode the file tools cannot write to them). Only a run at
        `full` goes without the sandbox."""
        if self.guest:  # AGY has one `ma-env` and one `ma-broker` per computer, and here they are the operator's own
            allow = tuple(rule for rule in allow if not rule.startswith("mcp("))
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
            *([] if invocation.permission_level == FULL else ["--sandbox"]),
            "--settings",
            agy_run_settings(allow, commands_in_sandbox=commands_in_sandbox),
        ]
        if resume_session_id:
            cmd.extend(["--resume", resume_session_id])
        if invocation.output_summary_path and invocation.sandbox_mode != "read-only":
            cmd.extend(["--add-dir", str(invocation.output_summary_path.parent)])
        for path in (*add_dirs, *([invocation.skills_dir] if invocation.skills_dir else [])):
            cmd.extend(["--add-dir", str(path)])
        if self.model_hint:
            cmd.extend(["--model", self.model_hint])
        if effort := self.effort_for(invocation):
            cmd.extend(["--effort", effort])
        return cmd

    async def _task_command(self, invocation: ExecutionInvocation, prompt_text: str) -> tuple[list[str], dict[str, str]]:
        """The command line and environment of a task's run."""
        env = self._launch_env(invocation)
        resume = invocation.resume_session_id if invocation.followup_prompt else ""
        level = invocation.permission_level
        allow, sandboxed = AGY_OFFLINE_ALLOW if level == EDIT else AGY_RUN_ALLOW, False
        if level == FULL:
            allow = AGY_FULL_ALLOW
        elif await self.sandbox_missing():
            allow = ("command(*)", *allow)
        else:
            read_dirs = await asyncio.to_thread(sandbox_read_dirs, invocation.worktree_path, env)
            allow, sandboxed = (*allow, *_path_rules("read_file", read_dirs)), True
            if level in (EDIT, EDIT_NET):
                env.update(package_cache_env(invocation))
            if level in (EDIT, EDIT_NET) or (not level and not is_read_only(invocation)):  # no level: an older Broker
                allow += (*_path_rules("write_file", [invocation.worktree_path, *writable_dirs(invocation)]),)
            if not resume:
                prompt_text += SANDBOX_NOTE
                if level != EDIT and await asyncio.to_thread(_git_names_a_proxy, invocation.worktree_path, env):
                    prompt_text += GIT_PROXY_NOTE.format(proxy="$env:HTTPS_PROXY" if os.name == "nt" else "$HTTPS_PROXY")
        return self.build_command(
            invocation, with_summary_instructions(invocation, prompt_text), resume_session_id=resume, allow=allow,
            commands_in_sandbox=sandboxed,
        ), env

    @staticmethod
    def _resume_prompt(invocation: ExecutionInvocation, text: str) -> str:
        # Only in the worktree the session started in: AGY runs every command there and cannot be moved (B174).
        prompt_text = f"{text}\n\nWorking directory: `{invocation.worktree_path}`\n"
        if not is_read_only(invocation):
            prompt_text += f"Output Summary JSON Path: `{invocation.output_summary_path}`\n"
        return prompt_text

    async def start(self, invocation: ExecutionInvocation) -> ExecutionHandle:
        use_resume = bool(invocation.resume_session_id and invocation.followup_prompt)
        # Read-only: `plan` mode and no `--add-dir`, so the summary comes back as the final message (B80).
        cmd, sub_env = await self._task_command(
            invocation,
            self._resume_prompt(invocation, invocation.followup_prompt) if use_resume
            else invocation.prompt_file.read_text(encoding="utf-8"),
        )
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
        round_usage = AgyRoundUsage()
        usage_before = dict(handle.backend_ref.get("usage") or {})  # of the processes before this one in the round
        try:
            assert managed.proc.stdout is not None
            # Kept when a refused action or a failed resume starts another process: one limit for the whole round.
            deadline = handle.backend_ref.setdefault(
                "deadline", asyncio.get_running_loop().time() + handle.invocation.timeout_sec
            )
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
                    round_usage.note(parsed)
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
                        handle.backend_ref["usage"] = add_usage(dict(usage_before), round_usage.total(res_obj))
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
                cmd, sub_env = await self._task_command(fresh_inv, fb_prompt.read_text(encoding="utf-8"))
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
            refusals = int(handle.backend_ref.get("refusals") or 0)
            session_id = str(handle.backend_ref.get("session_id") or "")
            if rc == 0 and handle.backend_ref.get("permission_denied") and session_id and refusals < MAX_REFUSALS:
                # AGY stops at a refused action. Resume the session, which knows the task, and have it go on without.
                managed.close_handle()
                yield ExecutionEvent(
                    kind="progress",
                    message=f"⚠️ AGY was refused an action; telling it to go on without it ({refusals + 1}/{MAX_REFUSALS})",
                )
                go_on = REFUSED_FOLLOWUP + (REFUSED_NEEDS_LEVEL if inv.permission_level in (EDIT, EDIT_NET) else "")
                cmd, sub_env = await self._task_command(
                    replace(inv, resume_session_id=session_id, followup_prompt=go_on), self._resume_prompt(inv, go_on),
                )
                if handle.cancelled:
                    yield ExecutionEvent(kind="cancelled", message="AGY CLI cancelled", stage="CANCELLED")
                    return
                with executor_launch("AGY CLI"):
                    next_process = await spawn_managed_process(cmd, cwd=inv.worktree_path, env=sub_env, stdin_pipe=False)
                handle.backend_ref.update(
                    managed=next_process, refusals=refusals + 1, permission_denied="", resumed=True, produced=False,
                    last_line="", final_message="", response_buf="",
                )
                if handle.cancelled:  # while the process was starting
                    await next_process.terminate_tree()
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
            summary = ExecutorOutputSummary(
                executor_status="FAILED_EXECUTOR",
                summary=_format_permission_denied_summary(denied),
                session_id=sid,
            )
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
            needs_permission=permission_request(raw),
            session_id=sid,
        )
        return finalize_file_summary(output, final_message)
    output = output_summary_from_message(final_message, session_id=sid)
    if output is not None:
        return output
    return ExecutorOutputSummary(executor_status="SUCCESS", summary=fallback[:1500], session_id=sid)
