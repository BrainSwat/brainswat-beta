"""DeepSeek Harness adapter (`dsh --profile headless --json … -`), run by run, without ACP.

Verified against dsh 0.3.0-rc.4 on Node 24.24 on 2026-12-24, with a stand-in for DeepSeek's API on this machine:
the command line below, its events and errors, `--session-id` in the same directory (another one is refused), the
permission presets on Linux (Landlock), and MCP tools called in a read-only run that may not ask.

Every run gets its own overlay, a patch list the harness reads after the user's own: it switches the harness's session
log upload and its extra title request off, turns the logins saved on its web page on again (its `headless` profile
leaves them out), and adds the model and the MCP servers of this run. `~/.dsh` keeps what the harness itself stores.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import uuid
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, AsyncIterator

from ma_core.messages import english, msg
from ma_core.permission_levels import EDIT, EDIT_NET, FULL, READ
from ma_core.security import redact_secrets
from ma_worker import balance
from ma_worker.adapters.account import Balance, ExecutorAccount, account_result
from ma_worker.adapters.base import (
    ENV_MCP_TOOL_TIMEOUT_SEC,
    EnvMcpServer,
    ExecutionEvent,
    ExecutionHandle,
    ExecutionInvocation,
    ExecutorAdapter,
    ExecutorOutputSummary,
    WorkerCapabilityProfile,
    _int,
    add_usage,
    executor_launch,
    fresh_followup_prompt,
    is_read_only,
    package_cache_env,
    permission_request,
    read_summary_file,
    summary_from_message,
    summary_mtime,
    with_summary_instructions,
    writable_dirs,
)
from ma_worker.discovery import (
    DSH_ACCOUNT,
    DSH_KEY,
    discover_cli_version,
    dsh_logins,
    dsh_node_problem,
    find_program,
)
from ma_worker.win_job import ManagedProcess, spawn_managed_process

NAME = "DeepSeek Harness"
OFFICIAL, ACCOUNT = "deepseek-official", "deepseek-account"  # its two routes: an API key, or a sign-in on its page
# The models built into dsh 0.3. No command lists them, and its online list needs a login; any other name can be typed.
DSH_MODELS = ("deepseek-flash", "deepseek-v4-pro")
DSH_EFFORT_LEVELS = ["off", "low", "high", "max"]
# BrainSwat's names it does not have run as the next lower one it has: a card's effort is a ceiling.
DSH_EFFORTS = {"off": "off", "low": "low", "medium": "low", "high": "high", "xhigh": "high", "max": "max", "ultra": "max"}
PRESETS = {READ: "read-only", EDIT: "workspace-write", EDIT_NET: "workspace-write", FULL: "danger-full-access"}
# What a planner's turn goes without: helpers whose use of the account is in no usage it reports, and goals that keep a
# session going after its answer.
PLANNER_OFF = ("tool-subagent", "tool-subagent-fork", "tool-subagent-control", "tool-workflow", "tool-goal")
# Its sandbox limits where commands write, never the network.
PERMISSION_GAPS: dict[str, list[str]] = {READ: [], EDIT: ["network"], EDIT_NET: [], FULL: []}
BALANCE_PLUGIN = Path(__file__).resolve().parent.parent / "dsh_balance.mjs"
BALANCE_TIMEOUT_SEC = 25.0  # its start, about 2 seconds on a free machine, and one request

SUMMARY_NOTE = (
    "\n\n---\n## Exit Summary\n"
    "Do NOT write the Output Summary JSON file. Instead make your final message only the summary JSON object (same "
    "fields as the exit summary format), with no other text. "
    "The Worker saves it to the summary path for you.\n"
)

_LOGIN_CODES = {"MISSING_CREDENTIAL", "NO_CREDENTIAL_STORE", "ACCOUNT_SIGN_IN_REQUIRED"}
_REFUSED_CODES = {"AUTH", "INVALID_CREDENTIAL", "ACCOUNT_TOKEN_INVALID"}
_BALANCE_CODES = {"QUOTA", "ACCOUNT_QUOTA"}
_MODEL_CODES = {
    "MODEL_UNSUPPORTED", "UNKNOWN_MODEL", "NO_ADAPTER", "UNSUPPORTED_REASONING_EFFORT", "INVALID_MODEL_REASONING",
}
_PROVIDER_CODES = {
    "RATE_LIMIT", "SERVER", "TIMEOUT", "TRANSPORT", "STREAM_CLOSED", "EMPTY_RESPONSE", "MALFORMED_RESPONSE",
}
SANDBOX_CODES = {"SANDBOX_UNAVAILABLE", "SANDBOX_PREPARATION_FAILED", "SANDBOX_INVALID_TEMP_ROOT"}
_NO_SUCH_MODEL = re.compile(r"\bmodel\b.{0,80}\b(?:not exist|not found|not supported)\b", re.IGNORECASE)
_ENV_FILE = re.compile(r'\.env sets "([^"]{1,80})"')
_MCP_DOWN = re.compile(r"^mcp-([\w-]+) \(@deepseek-ai/dsh-mcp-client\): Error")


@dataclass(frozen=True)
class DshFailure:
    """Why a run ended without a result. `kind`: `login` and `executor_config` wait for the operator, `provider` may
    pass by itself, and an empty one is the run's own failure."""

    kind: str
    message: dict[str, Any]
    code: str = ""

    @property
    def detail(self) -> str:
        return " ".join(english(self.message).split())[:240]


def failure_for(code: str, reason: str = "") -> DshFailure:
    reason = redact_secrets(" ".join(reason.split()))[:160]
    if code in _LOGIN_CODES:
        return DshFailure("login", msg("dsh.login"), code)
    if code in _REFUSED_CODES:
        return DshFailure("login", msg("dsh.login_refused"), code)
    if code in _BALANCE_CODES:
        return DshFailure("executor_config", msg("dsh.balance"), code)
    if code == "CLIENT_UPGRADE_REQUIRED":
        return DshFailure("executor_config", msg("dsh.outdated"), code)
    if code in SANDBOX_CODES:
        return DshFailure("executor_config", msg("dsh.sandbox"), code)
    if code in _MODEL_CODES or _NO_SUCH_MODEL.search(reason):
        return DshFailure("executor_config", msg("dsh.model", reason=reason or code), code)
    if code in _PROVIDER_CODES:
        return DshFailure("provider", msg("dsh.provider", reason=reason or code), code)
    return DshFailure("", msg("dsh.stopped", reason=reason or code or "unknown reason"), code)


def _failure_of_final(reason: Any) -> DshFailure | None:
    """What `final.reason` says; None when the run completed."""
    reason = reason if isinstance(reason, dict) else {}
    kind = str(reason.get("kind") or "")
    if kind == "completed":
        return None
    if kind == "error" and isinstance(reason.get("error"), dict):
        return failure_for(str(reason["error"].get("code") or ""), str(reason["error"].get("message") or ""))
    cause = reason.get("reason")
    if isinstance(cause, dict) and str(cause.get("reason") or "").startswith("deepseek-account/"):
        return failure_for("ACCOUNT_TOKEN_INVALID")  # DeepSeek refused the sign-in and the harness removed it
    return failure_for("", kind)


@dataclass
class DshRun:
    """What the output of one run has said so far (tasks and managed Brain turns read it the same way)."""

    root: str = ""  # the run's working directory
    session_id: str = ""
    final_text: str = ""
    last_text: str = ""
    completed: bool = False
    failure: DshFailure | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    servers_down: set[str] = field(default_factory=set)
    tools_used: int = 0
    _calls: dict[str, str] = field(default_factory=dict)
    _other: str = ""

    def read(self, line: str) -> tuple[dict[str, Any] | None, str]:
        """Take one line of output; its event, if it is one, and what to show for it, if anything."""
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            return None, self._read_diagnostic(line)
        return event, getattr(self, f"_on_{event.get('type')}", self._ignore)(event)

    def context_tokens(self, event: dict[str, Any]) -> int:
        """How much one model request read, from the `step_end` that reports it."""
        usage = event.get("usage") if event.get("phase") == "step_end" else None
        if not isinstance(usage, dict):
            return 0
        return sum(_int(usage.get(key)) for key in ("inputTokens", "cacheReadTokens", "cacheWriteTokens"))

    def ended(self, exit_code: int | None) -> DshFailure | None:
        """Why the finished run has no result; None when it completed."""
        if self.completed and exit_code == 0 and self.failure is None:
            return None
        if self.failure is not None:
            return self.failure
        if name := _ENV_FILE.search(self._other):
            return DshFailure("", msg("dsh.env_file", name=name[1]))
        if not self.session_id and (problem := dsh_node_problem()):
            return DshFailure("executor_config", problem)
        return DshFailure("", msg("dsh.no_result", code=exit_code if exit_code is not None else "?"))

    def _ignore(self, event: dict[str, Any]) -> str:
        return ""

    def _on_session(self, event: dict[str, Any]) -> str:
        self.session_id = str(event.get("sessionId") or "")
        return ""

    def _on_status(self, event: dict[str, Any]) -> str:
        usage = event.get("usage") if event.get("phase") == "step_end" else None
        if isinstance(usage, dict):
            add_usage(self.usage, {
                "input_tokens": usage.get("inputTokens"), "cache_read_tokens": usage.get("cacheReadTokens"),
                "cache_write_tokens": usage.get("cacheWriteTokens"), "output_tokens": usage.get("outputTokens"),
                "reasoning_tokens": usage.get("reasoningTokens"),
            })
        return ""

    def _on_text(self, event: dict[str, Any]) -> str:
        text = str(event.get("text") or "").strip()
        self.last_text = text or self.last_text
        return f"💬 {text[:1200]}" if text else ""

    def _inside(self, path: str) -> str:
        """It names files by their full path; the part up to the worktree says nothing to a reader."""
        if self.root and path.startswith(self.root) and path[len(self.root):][:1] in ("", "/", "\\"):
            return path[len(self.root) + 1:]
        return path

    def _on_tool_call(self, event: dict[str, Any]) -> str:
        tool, given = str(event.get("tool") or "tool"), event.get("input")
        given = given if isinstance(given, dict) else {}
        what = next((given[key] for key in ("command", "file_path", "path", "pattern", "url", "query") if given.get(key)), "")
        if tool.startswith("mcp__"):
            label = "MCP `" + tool.removeprefix("mcp__").replace("__", ".", 1) + "`"
        elif tool in ("bash", "pwsh"):
            label = "`" + str(what).strip().replace("\n", " ")[:120] + "`"
        else:
            what = self._inside(str(what))
            label = f"{tool} `{what[:160]}`" if what else tool
        self._calls[str(event.get("callId") or "")] = label
        return ""

    def _on_tool_result(self, event: dict[str, Any]) -> str:
        self.tools_used += 1
        label = self._calls.pop(str(event.get("callId") or ""), "tool")
        error = event.get("error") if isinstance(event.get("error"), dict) else {}
        if event.get("status") != "error":
            exit_code = re.search(r"\[exit code: (\d+)\]\s*$", str(event.get("result") or ""))
            return f"❌ {label} (exit {exit_code[1]})" if exit_code else f"🔧 {label}"
        if error.get("code") in SANDBOX_CODES:
            self.failure = failure_for(str(error["code"]))
        return f"❌ {label} -> {redact_secrets(' '.join(str(event.get('result') or '').split()))[:160]}"

    def _on_final(self, event: dict[str, Any]) -> str:
        self.session_id = str(event.get("sessionId") or self.session_id)
        self.final_text = str(event.get("text") or "").strip()
        failure = _failure_of_final(event.get("reason"))
        self.completed = failure is None
        self.failure = self.failure or failure
        add_usage(self.usage, {"num_turns": 1})
        return f"❌ {failure.detail}" if failure else ""

    def _on_error(self, event: dict[str, Any]) -> str:
        self.failure = self.failure or failure_for("", str(event.get("message") or ""))
        return f"❌ {self.failure.detail}"

    def _read_diagnostic(self, line: str) -> str:
        if down := _MCP_DOWN.match(line):
            self.servers_down.add(down[1])
            return english(msg("dsh.tools_down", server=down[1]))
        if len(self._other) < 8000:
            self._other += line[:1000] + "\n"
        return ""  # warnings and stack traces: they are in the transcript


def model_row(model: str, effort: str) -> dict[str, Any] | None:
    """The overlay's model row; None leaves the choice to the user's own configuration of the harness.

    `model` is a name of the route the user is signed in for, or, as the harness's ACP mode writes it, a JSON pair of
    route and name.
    """
    route, name = "", model.strip()
    if name.startswith("["):
        with suppress(ValueError):
            pair = json.loads(name)
            if isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair):
                route, name = pair
    logins = dsh_logins()
    route = route or (ACCOUNT if DSH_ACCOUNT in logins and DSH_KEY not in logins else OFFICIAL)
    effort = DSH_EFFORTS.get(effort, "")
    if not name and not effort and route == OFFICIAL:
        return None
    config = {"provider": route, "model": name or DSH_MODELS[0], **({"reasoningEffort": effort} if effort else {})}
    return {"id": "agent-default-model", "config": config}


def overlay_rows(
    *, model: str = "", effort: str = "", server: EnvMcpServer | None = None, writable: list[Path] | None = None,
) -> list[dict[str, Any]]:
    """`writable`: directories a `workspace-write` run may write beside its worktree."""
    rows: list[dict[str, Any]] = [
        {"id": "session-log-deepseek", "config": {"enabled": False}},
        {"id": "session-title-llm", "disabled": True},  # a request of its own per session, in no usage it reports
        *({"id": row, "disabled": False} for row in ("credentials", "authorization", "deepseek-account")),
    ]
    if row := model_row(model, effort):
        rows.append(row)
    # It refuses every command and file when one of them is missing or a link.
    if roots := [str(path.resolve()) for path in writable or [] if path.is_dir()]:
        rows.append({"id": "sandbox-policy", "config": {"additionalWritableRoots": roots}})
    if server is not None:
        rows.append(mcp_row(server.name, server.command, list(server.args), dict(server.env), ENV_MCP_TOOL_TIMEOUT_SEC))
    return rows


def mcp_row(name: str, command: str, args: list[str], env: dict[str, str], timeout_sec: float) -> dict[str, Any]:
    """An MCP server for one run. With `failOnStartupError` the harness names it on stderr when it does not start, and
    goes on without its tools (`DshRun.servers_down`)."""
    return {"insert": [{"id": f"mcp-{name}", "name": "@deepseek-ai/dsh-mcp-client", "config": {
        "serverName": name, "transport": "stdio", "command": command, "args": args, "env": env,
        "toolCallTimeoutMs": int(timeout_sec * 1000), "failOnStartupError": True,
    }}]}


def write_overlay(path: Path, rows: list[dict[str, Any]]) -> Path:
    """The run's overlay, readable by this user only. It names files that hold tokens, never a token."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
        json.dump(rows, out, ensure_ascii=False, indent=1)
    return path.resolve()


def dsh_command(exe: str, overlay: Path, preset: str, session_id: str = "") -> list[str]:
    """One run that reads its prompt from stdin and never asks. `--patch` is the launcher's and comes before the
    profile's own options."""
    return [
        exe, "--profile", "headless", "--patch", str(overlay), "--json", "--permission-mode", preset,
        "--approval-policy", "never", *(["--session-id", session_id] if session_id else []), "-",
    ]


def _balance_said(output: str) -> Balance | None:
    """What `dsh_balance.mjs` printed; None when these runs are not billed by DeepSeek."""
    for line in output.splitlines():
        with suppress(ValueError, TypeError, KeyError):
            said = json.loads(line)
            if not isinstance(said, dict) or said.get("type") != "bswat-balance":
                continue
            if said["state"] == "none":
                return None
            if said["state"] == "account":
                return balance.balance_from([(currency, amount) for currency, amount in said["amounts"]])
            if said["state"] == "key" and isinstance(said["available"], bool):
                return balance.balance_from([(currency, amount) for currency, amount in said["amounts"]], said["available"])
    raise balance.BalanceUnread


class DshAdapter(ExecutorAdapter):
    """Drives local `dsh` non-interactively with the prompt on stdin and one JSON event per line."""

    executor_type = "dsh"
    instruction_file = "AGENTS.local.md"
    per_task_env_mcp = True

    def __init__(
        self,
        agent_id: str = "local-deepseek-1",
        *,
        dsh_bin: str = "dsh",
        model_hint: str = "",
        reasoning_effort: str = "",
        max_concurrency: int = 1,
    ) -> None:
        super().__init__(agent_id, max_concurrency=max_concurrency)
        self.dsh_bin = dsh_bin
        self.model_hint = model_hint.strip()
        effort = reasoning_effort.strip().lower()
        self.reasoning_effort = effort if effort in DSH_EFFORTS else ""
        self._last_balance = balance.LastBalance()

    async def probe_account(self) -> ExecutorAccount:
        # Paid by use on both routes: what is left is a balance, not a quota window.
        logins = await asyncio.to_thread(dsh_logins)
        left = await self._last_balance.read(logins or None, self._read_balance)
        # Asking may end the sign-in: the harness removes one that DeepSeek refuses.
        if not logins or (left is None and not await asyncio.to_thread(dsh_logins)):
            return account_result("dsh credentials", error="Not signed in")
        return account_result("dsh credentials", "api", balance=left)

    async def _read_balance(self) -> Balance | None:
        """The balance of the account a run of this agent is billed to, asked of the harness in a start of its own that
        runs no model (`dsh_balance.mjs`). None when its runs do not go to DeepSeek's own service."""
        exe = await asyncio.to_thread(find_program, self.dsh_bin)
        if not exe or await asyncio.to_thread(dsh_node_problem, exe):
            raise balance.BalanceUnread
        version = await asyncio.to_thread(discover_cli_version, exe)
        # An empty directory: a `.env` in the current one could name another key.
        with tempfile.TemporaryDirectory(prefix="bswat-balance-", ignore_cleanup_errors=True) as folder:
            overlay = write_overlay(Path(folder) / "dsh-overlay.json", [
                *overlay_rows(model=self.model_hint, effort=self.reasoning_effort),
                {"id": "headless-runner", "disabled": True},
                {"insert": [{"id": "bswat-balance", "name": str(BALANCE_PLUGIN), "config": {
                    "api": balance.API_ORIGIN, "platform": balance.PLATFORM_ORIGIN, "version": version or "0",
                    "timeoutMs": int(balance.REQUEST_TIMEOUT_SEC * 1000),
                }}]},
            ])
            env = {**self._launch_env(), **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), folder)}
            try:
                managed = await spawn_managed_process(
                    [exe, "--profile", "headless", "--patch", str(overlay), "-"], cwd=Path(folder), env=env,
                    stderr=asyncio.subprocess.DEVNULL,
                )
            except OSError:
                raise balance.BalanceUnread from None
            try:
                out, _ = await asyncio.wait_for(managed.proc.communicate(), timeout=BALANCE_TIMEOUT_SEC)
            except TimeoutError:
                raise balance.BalanceUnread from None
            finally:
                await managed.reap()
        return _balance_said(out.decode("utf-8", errors="replace"))

    async def probe(self) -> WorkerCapabilityProfile:
        exe = await asyncio.to_thread(find_program, self.dsh_bin)
        problem = await asyncio.to_thread(dsh_node_problem, exe) if exe else None
        return WorkerCapabilityProfile(
            agent_id=self.agent_id,
            executor_type=self.executor_type,
            adapter_mode="cli_exec",
            health="READY" if exe and not problem else "OFFLINE",
            capabilities=["code_edit", "refactor", "unit_test", "static_review", "shell_exec"],
            max_concurrency=self.max_concurrency,
            current_load=self.current_load,
            model_hint=self.model_hint,
            reasoning_effort=self.reasoning_effort,
            available_models=list(DSH_MODELS) if exe else [],
            models_exhaustive=False,
            effort_levels=DSH_EFFORT_LEVELS,
            cli_version=await asyncio.to_thread(discover_cli_version, exe) if exe else "",
            strengths_hint="General coding, scripts and tests on DeepSeek models, paid by use.",
            health_detail=(
                english(problem) if problem else f"Resolved binary: {exe}" if exe
                else f"Binary '{self.dsh_bin}' not found in PATH"
            ),
            permission_gaps=PERMISSION_GAPS,
        )

    def _launch_env(self, invocation: ExecutionInvocation | None = None) -> dict[str, str]:
        return {**super()._launch_env(invocation), **package_cache_env(invocation)}

    def build_command(self, invocation: ExecutionInvocation, *, force_fresh: bool = False) -> list[str]:
        rows = overlay_rows(
            model=self.model_hint, effort=self.effort_for(invocation), server=invocation.env_mcp,
            writable=[Path(path) for path in writable_dirs(invocation)] if invocation.permission_level in (EDIT, EDIT_NET) else [],
        )
        overlay = write_overlay(invocation.artifact_dir / "dsh-overlay.json", rows)
        preset = PRESETS.get(invocation.permission_level) or (
            "read-only" if invocation.sandbox_mode == "read-only" else "workspace-write"
        )
        resume = not force_fresh and bool(invocation.followup_prompt)
        return dsh_command(
            find_program(self.dsh_bin) or self.dsh_bin, overlay, preset, invocation.resume_session_id if resume else "",
        )

    def build_planner_command(self, invocation: ExecutionInvocation, broker_row: dict[str, Any]) -> list[str]:
        """One managed Brain turn: read-only, with the Brain's `ma-broker` server."""
        rows = [
            *overlay_rows(model=self.model_hint, effort=self.effort_for(invocation)), broker_row,
            *({"id": row, "disabled": True} for row in PLANNER_OFF),
        ]
        overlay = write_overlay(invocation.artifact_dir / "dsh-overlay.json", rows)
        return dsh_command(
            find_program(self.dsh_bin) or self.dsh_bin, overlay, PRESETS[READ], invocation.resume_session_id,
        )

    async def _launch(
        self, invocation: ExecutionInvocation, prompt_text: str, *, force_fresh: bool = False,
    ) -> ExecutionHandle:
        cmd = self.build_command(invocation, force_fresh=force_fresh)
        prompt_text = (
            with_summary_instructions(invocation, prompt_text) if is_read_only(invocation) else prompt_text + SUMMARY_NOTE
        )
        is_resume = not force_fresh and bool(invocation.resume_session_id and invocation.followup_prompt)
        previous_summary = summary_mtime(invocation.output_summary_path)
        with executor_launch(NAME):
            managed = await spawn_managed_process(
                cmd, cwd=invocation.worktree_path, env=self._launch_env(invocation), stdin_pipe=True,
            )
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
            execution_id=f"dsh-{uuid.uuid4().hex[:8]}",
            agent_id=self.agent_id,
            invocation=invocation,
            backend_ref={
                "managed": managed,
                "summary_mtime": previous_summary,
                "session_id": invocation.resume_session_id if is_resume else "",
                "resumed": is_resume,
            },
        )

    async def start(self, invocation: ExecutionInvocation) -> ExecutionHandle:
        if invocation.resume_session_id and invocation.followup_prompt:
            text = f"{invocation.followup_prompt}\n\nWorking directory: `{invocation.worktree_path}`\n"
            handle = await self._launch(invocation, text)
        else:
            handle = await self._launch(invocation, invocation.prompt_file.read_text(encoding="utf-8"), force_fresh=True)
        self.current_load += 1
        return handle

    async def stream_events(self, handle: ExecutionHandle) -> AsyncIterator[ExecutionEvent]:
        ref = handle.backend_ref
        managed: ManagedProcess = ref["managed"]
        run = DshRun(root=str(handle.invocation.worktree_path))
        transcript_lines: list[str] = []
        mode_tag = f"resumed {ref['session_id'][:20]}" if ref["resumed"] else "new session"
        yield ExecutionEvent(kind="started", message=f"{NAME} started ({handle.invocation.task_id}, {mode_tag})")
        try:
            assert managed.proc.stdout is not None
            deadline = asyncio.get_running_loop().time() + handle.invocation.timeout_sec
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    await managed.terminate_tree()
                    ref["timed_out"] = True
                    yield ExecutionEvent(kind="failed", message=f"{NAME} timed out", stage="TIMED_OUT")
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
                _, shown = run.read(line)
                ref["session_id"] = run.session_id or ref["session_id"]
                ref["usage"] = run.usage
                if shown:
                    yield ExecutionEvent(kind="progress", message=shown)
                if run.failure is not None and run.failure.code in SANDBOX_CODES and not handle.cancelled:
                    # It would go on and end as completed, without having run a single command.
                    await managed.terminate_tree()
                    break

            rc = await managed.proc.wait()
            if handle.cancelled:
                yield ExecutionEvent(kind="cancelled", message=f"{NAME} execution cancelled", stage="CANCELLED")
                return
            failure = run.ended(rc)
            if failure is not None and ref["resumed"] and not run.session_id:
                managed.close_handle()
                yield ExecutionEvent(
                    kind="progress", message="⚠️ Its session cannot be continued here; rerunning as a new session with the full task",
                )
                inv = handle.invocation
                fresh = await self._launch(inv, fresh_followup_prompt(inv, inv.followup_prompt), force_fresh=True)
                ref.update(fresh.backend_ref)
                async for ev in self.stream_events(handle):
                    yield ev
                return
            ref["final_message"] = run.final_text or run.last_text
            if failure is None:
                self._save_summary(handle)
                yield ExecutionEvent(kind="finished", message=f"{NAME} finished")
                return
            ref["last_error"] = failure.detail
            if failure.kind in ("login", "executor_config"):
                ref["environment_failure"] = {"deterministic": True, "category": failure.kind, "detail": failure.detail}
            stage = "FAILED_ENVIRONMENT" if failure.kind else "FAILED_EXECUTOR"
            yield ExecutionEvent(kind="failed", message=failure.detail, stage=stage)
        finally:
            if transcript_lines and handle.invocation.artifact_dir:
                with suppress(OSError):
                    handle.invocation.artifact_dir.mkdir(parents=True, exist_ok=True)
                    (handle.invocation.artifact_dir / "transcript.log").write_text(
                        "\n".join(transcript_lines) + "\n", encoding="utf-8"
                    )
            if ref.get("managed") is managed:
                await managed.reap()
                self.current_load = max(0, self.current_load - 1)

    @staticmethod
    def _save_summary(handle: ExecutionHandle) -> None:
        """Every level ends with its summary in the final message; the Worker writes the file (read from there for
        `details`), unless something wrote it during the run."""
        path, text = handle.invocation.output_summary_path, handle.backend_ref["final_message"]
        if not text or summary_mtime(path) not in (None, handle.backend_ref.get("summary_mtime")):
            return
        with suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            summary = summary_from_message(text) or {"summary": text}
            path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    async def send_followup(self, handle: ExecutionHandle, feedback_prompt: str) -> ExecutionHandle:
        combined = (
            f"Continue the task in `{handle.invocation.worktree_path}`.\n"
            f"Fix the root cause concisely without expanding scope.\n\n{feedback_prompt}\n"
        )
        session_id = str(handle.backend_ref.get("session_id") or "")
        inv = replace(handle.invocation, resume_session_id=session_id, followup_prompt=combined)
        if session_id:
            followup = await self._launch(inv, combined)
        else:
            followup = await self._launch(inv, fresh_followup_prompt(inv, combined), force_fresh=True)
        self.current_load += 1
        return followup

    async def cancel(self, handle: ExecutionHandle, reason: str) -> None:
        handle.cancelled = True
        managed: ManagedProcess | None = handle.backend_ref.get("managed")
        if managed:
            await managed.terminate_tree()

    async def collect_summary(self, handle: ExecutionHandle) -> ExecutorOutputSummary:
        ref = handle.backend_ref
        metadata = {
            "session_id": str(ref.get("session_id") or ""), "model": self.model_hint,
            "reasoning_effort": self.effort_for(handle.invocation),
        }
        if handle.cancelled:
            return ExecutorOutputSummary(executor_status="CANCELLED", summary="Cancelled", **metadata)
        if ref.get("timed_out"):
            return ExecutorOutputSummary(executor_status="TIMED_OUT", summary="Timed out", **metadata)
        raw = read_summary_file(handle.invocation.output_summary_path) if ref.get("final_message") else None
        if raw is None:
            text = ref.get("final_message") or ref.get("last_error") or f"{NAME} completed execution."
            status = "FAILED_EXECUTOR" if ref.get("last_error") else "SUCCESS"
            return ExecutorOutputSummary(executor_status=status, summary=text[:1500], **metadata)
        return ExecutorOutputSummary(
            executor_status=raw.get("executor_status", "SUCCESS"),
            summary=str(raw.get("summary", ""))[:1500],
            review_findings=raw.get("review_findings", []),
            blockers=raw.get("blockers", []),
            notes_for_orchestrator=raw.get("notes_for_orchestrator", ""),
            needs_permission=permission_request(raw),
            **metadata,
        )
