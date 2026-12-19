"""Agent Client Protocol (ACP) adapter: drives any agent that speaks ACP over its stdio (F43).

ACP is newline-delimited JSON-RPC 2.0 on the child's stdin/stdout. One agent process serves one round: `initialize`,
then `session/new` (or `session/resume` / `session/load` for a fix round), then one `session/prompt`. The agent
streams `session/update` notifications while the prompt request is open and may send requests of its own
(`session/request_permission`).

Verified against OpenCode 2.5.1 (`opencode acp`) on 2026-12-15; `tests/fixtures/acp-opencode-session.jsonl` is a
scrubbed recording of that session. What ACP gives less of than the native adapters:

- No sandbox. The handshake declares no file or terminal capability, so the agent writes the disk itself and may
  never ask (OpenCode does not). Permission requests are answered from the task scope when they come, but the
  scope check on the worktree diff is the guard. A read-only round is not enforced either (write requests are
  refused when the agent asks), so the profile advertises `workspace-write` only and automatic rerouting never
  picks an ACP executor for a read-only task; one dispatched to it directly still runs.
- Usage is the prompt result's token counts and the session's reported cost. There is no quota or account data,
  and no reasoning-effort setting.
- ACP has no call that lists models: they are the `model` option of a session. `probe_models` opens one session in
  an empty temporary directory (`initialize`, `session/new`, then `session/close` when advertised; never a prompt,
  so no model call) to read them before the first task; every task's session refreshes them after that.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import tempfile
import time
import uuid
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from ma_core.instruction_files import instruction_file_for_cli, valid_instruction_filename
from ma_core.task_scope import scope_matches
from ma_core.version import package_version
from ma_worker.adapters.base import (
    ExecutionEvent,
    ExecutionHandle,
    ExecutionInvocation,
    ExecutorAdapter,
    ExecutorOutputSummary,
    WorkerCapabilityProfile,
    add_usage,
    capture_message_summary,
    cli_environment_reason,
    executor_launch,
    finalize_file_summary,
    fresh_followup_prompt,
    is_read_only,
    note_quota_exhaustion,
    output_summary_from_message,
    read_summary_file,
    summary_mtime,
    with_summary_instructions,
)
from ma_worker.discovery import discover_cli_version
from ma_worker.win_job import ManagedProcess, spawn_managed_process

PROTOCOL_VERSION = 1
AUTH_REQUIRED = -32000
METHOD_NOT_FOUND = -32601
# Set to 1 on the Worker to write each session's raw traffic to `<local_root>/acp-recordings/` (fixtures, debugging).
# The files hold prompts and file contents: they stay on the Worker and are never referenced in a report.
RECORD_ENV = "MA_ACP_RECORD"
FINAL_MESSAGE_LIMIT = 100_000
WRITE_KINDS = frozenset({"edit", "delete", "move"})
_SESSION_COSTS_MAX = 256


class AcpError(Exception):
    """The agent answered a request with a JSON-RPC error."""

    def __init__(self, method: str, code: Any, message: str) -> None:
        super().__init__(f"{method}: {message}")
        self.method, self.code, self.message = method, code, message


class AcpExited(Exception):
    """The agent closed its stdout (exited) while a request was open."""


class _ModelProbeFailed(Exception):
    """A model probe ended without a list; the message is the short reason shown to the operator."""


class AcpTimeout(Exception):
    def __init__(self, method: str, timeout: float) -> None:
        super().__init__(f"{method} timed out")
        self.method, self.timeout = method, timeout


def model_probe_dir() -> Path:
    """The one empty directory model probes open their session in. Kept between probes: an agent that registers each
    session directory as a project of its own (OpenCode does) then lists one probe project, not one per Worker start.
    Per user, made private, and refused if anything but our own directory (a link, another user's) sits there."""
    user = re.sub(r"[^A-Za-z0-9_.-]", "_", os.environ.get("USER") or os.environ.get("USERNAME") or "user")
    path = Path(tempfile.gettempdir()) / f"bswat-acp-models-{user}"
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    if path.is_symlink() or not path.is_dir():
        raise _ModelProbeFailed(f"'{path}' is not a directory this Worker made")
    if hasattr(os, "getuid") and path.stat().st_uid != os.getuid():
        raise _ModelProbeFailed(f"'{path}' belongs to another user")
    return path


def parse_acp_command(command: Any) -> list[str]:
    """The launch argv from configuration: a list, or one string split like a shell command line."""
    if isinstance(command, str):
        return shlex.split(command, posix=os.name != "nt")
    if isinstance(command, (list, tuple)):
        return [str(part) for part in command if str(part)]
    return []


class AcpConnection:
    """Line-delimited JSON-RPC over a child's stdio: requests with timeouts, and the agent's own traffic."""

    def __init__(
        self,
        managed: ManagedProcess,
        *,
        on_notification: Callable[[str, dict[str, Any]], None],
        on_request: Callable[[str, dict[str, Any]], dict[str, Any] | None],
        record_path: Path | None = None,
    ) -> None:
        self.managed = managed
        self._on_notification = on_notification
        self._on_request = on_request
        self._pending: dict[int, tuple[str, asyncio.Future[dict[str, Any]]]] = {}
        self._next_id = 0
        self._exited = False
        self._tasks: list[asyncio.Task[None]] = []
        # Lines that are not protocol messages (logs on stdout, everything on stderr), kept for failure details.
        self.diagnostics: deque[str] = deque(maxlen=30)
        self._record = None
        self._t0 = time.monotonic()
        if record_path is not None:
            with suppress(OSError):
                record_path.parent.mkdir(parents=True, exist_ok=True)
                self._record = record_path.open("w", encoding="utf-8")

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._read_stdout()), asyncio.create_task(self._read_stderr())]

    def _rec(self, direction: str, line: str) -> None:
        if self._record is not None:
            with suppress(OSError, ValueError):
                entry = {"t": round(time.monotonic() - self._t0, 3), "dir": direction, "line": line}
                self._record.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._record.flush()

    async def _send(self, message: dict[str, Any]) -> None:
        stdin = self.managed.proc.stdin
        if self._exited or stdin is None or stdin.is_closing():
            raise AcpExited()
        line = json.dumps(message, ensure_ascii=False)
        self._rec("out", line)
        try:
            stdin.write(line.encode("utf-8") + b"\n")
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise AcpExited() from exc

    async def call(self, method: str, params: dict[str, Any], timeout: float | None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = (method, future)
        try:
            await self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError as exc:
            raise AcpTimeout(method, timeout or 0) from exc
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _read_stdout(self) -> None:
        stdout = self.managed.proc.stdout
        assert stdout is not None
        try:
            while True:
                try:
                    raw = await stdout.readline()
                except ValueError:  # one line longer than the stream limit
                    self.diagnostics.append("ACP agent sent an oversized line")
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                self._rec("in", line)
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    message = None
                if not isinstance(message, dict):
                    self.diagnostics.append(line[:500])
                    continue
                await self._dispatch(message)
        finally:
            self._exited = True
            for _method, future in self._pending.values():
                if not future.done():
                    future.set_exception(AcpExited())

    async def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if isinstance(method, str) and "id" in message:
            result = self._on_request(method, params)
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
            if result is None:
                reply["error"] = {"code": METHOD_NOT_FOUND, "message": "Method not found"}
            else:
                reply["result"] = result
            with suppress(AcpExited):
                await self._send(reply)
        elif isinstance(method, str):
            self._on_notification(method, params)
        elif "id" in message:
            entry = self._pending.get(message["id"]) if isinstance(message["id"], int) else None
            if entry is None or entry[1].done():
                return
            error = message.get("error")
            if isinstance(error, dict):
                entry[1].set_exception(AcpError(entry[0], error.get("code"), str(error.get("message") or "")))
            else:
                result = message.get("result")
                entry[1].set_result(result if isinstance(result, dict) else {})

    async def _read_stderr(self) -> None:
        stderr = self.managed.proc.stderr
        if stderr is None:
            return
        while True:
            try:
                raw = await stderr.readline()
            except ValueError:
                continue
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                self._rec("err", line)
                self.diagnostics.append(line[:500])

    async def finish(self, wait_sec: float) -> None:
        """Close the agent's stdin (it is a server: this is how it is told to leave) and stop reading."""
        stdin = self.managed.proc.stdin
        if stdin is not None and not stdin.is_closing():
            with suppress(OSError):
                stdin.close()
        await self.wait_exit(wait_sec)

    async def wait_exit(self, wait_sec: float) -> None:
        """Give the agent a moment to exit, then take what it still had to say on stderr."""
        if wait_sec <= 0:
            return
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.managed.proc.wait(), wait_sec)
            if len(self._tasks) > 1:
                await asyncio.wait_for(asyncio.shield(self._tasks[1]), wait_sec)

    async def aclose(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task
        if self._record is not None:
            with suppress(OSError):
                self._record.close()
            self._record = None


@dataclass
class _Round:
    """What one round has seen so far."""

    invocation: ExecutionInvocation
    events: asyncio.Queue[ExecutionEvent | None]
    session_id: str = ""
    replaying: bool = False  # `session/load` replays the earlier conversation as updates: not this round's output
    message_key: str = ""
    message_text: str = ""
    message_pending: bool = False
    message_seq: int = 0
    final_message: str = ""
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_plan: str = ""
    cost_usd: float | None = None

    def emit(self, message: str) -> None:
        self.events.put_nowait(ExecutionEvent(kind="progress", message=message))


class AcpAdapter(ExecutorAdapter):
    """Runs a task through an ACP agent started with `command` (for example `opencode acp`)."""

    executor_type = "acp"
    per_task_env_mcp = True

    handshake_timeout_sec = 60.0
    session_timeout_sec = 120.0
    cancel_grace_sec = 5.0
    exit_wait_sec = 3.0
    # The whole model probe (start, handshake, session, close) must finish within this.
    model_probe_timeout_sec = 20.0

    def __init__(
        self,
        agent_id: str,
        *,
        command: list[str] | str,
        model_hint: str = "",
        capabilities: list[str] | None = None,
        max_concurrency: int = 1,
        instruction_file: str | None = None,
        local_root: Path | None = None,
    ) -> None:
        super().__init__(agent_id, max_concurrency=max_concurrency)
        self.command = parse_acp_command(command)
        if not self.command:
            raise ValueError(f"Executor {agent_id}: an ACP executor needs a launch command, e.g. ['opencode', 'acp']")
        self.instruction_file = (
            instruction_file if valid_instruction_filename(instruction_file) else instruction_file_for_cli(self.command[0])
        )
        self.model_hint = model_hint.strip()
        self.capabilities = capabilities or ["code_edit", "shell_exec"]
        self.local_root = Path(local_root) if local_root else None
        self.agent_name = "ACP agent"
        self._models: list[str] = []
        self._default_model = ""  # the agent's own choice for a new session
        self._models_detail = ""  # why the last model probe found no list, for display
        self._models_probed = False
        self._model_probe_lock = asyncio.Lock()
        self._login_detail = ""
        # Cost is reported as the session's running total; a resumed session subtracts what it had before.
        self._session_costs: dict[str, float] = {}

    async def probe(self) -> WorkerCapabilityProfile:
        found = shutil.which(self.command[0])
        if not found:
            health, detail = "OFFLINE", f"Binary '{self.command[0]}' not found in PATH"
        elif self._login_detail:
            health, detail = "DEGRADED", self._login_detail
        else:
            health, detail = "READY", f"Resolved binary: {found}"
        return WorkerCapabilityProfile(
            agent_id=self.agent_id,
            executor_type=self.executor_type,
            adapter_mode="cli_exec",
            health=health,
            capabilities=list(self.capabilities),
            max_concurrency=self.max_concurrency,
            current_load=self.current_load,
            model_hint=self.model_hint,
            # A session's `model` option, read by `probe_models` and again by every task. Not exhaustive: it is
            # a snapshot from one directory, and the session refuses a model it does not offer at run time.
            available_models=list(self._models),
            models_exhaustive=False,
            default_model=self._default_model,
            models_detail=self._models_detail,
            cli_version=await asyncio.to_thread(discover_cli_version, found) if found else "",
            health_detail=detail,
            supported_sandboxes=["workspace-write"],
        )

    # ---- model probe ----------------------------------------------------------------------------------

    def model_probe_due(self) -> bool:
        return not self._models_probed and shutil.which(self.command[0]) is not None

    async def probe_models(self) -> None:
        """Read the agent's models from a throwaway session; a failure leaves a short reason, never a health change."""
        async with self._model_probe_lock:
            self._models_probed = True
            step = ["start"]
            try:
                _option_id, offered, current = await asyncio.wait_for(
                    self._model_session(step), self.model_probe_timeout_sec,
                )
            except asyncio.TimeoutError:
                detail = f"Timed out after {self.model_probe_timeout_sec:g}s waiting for {step[0]}"
            except _ModelProbeFailed as exc:
                detail = str(exc)
            except Exception as exc:  # never let a probe take the Worker down
                detail = f"Model probe failed ({type(exc).__name__})"
            else:
                if offered:
                    self._models, self._default_model, self._models_detail = offered, current, ""
                    return
                detail = "The agent offers no model option"
            # The last list that was read stays: a failed refresh does not empty the dropdown.
            self._models_detail = detail[:160]

    async def _model_session(self, step: list[str]) -> tuple[str, list[str], str]:
        """`initialize` and `session/new` in an empty temporary directory, then close the session and stop."""
        found = shutil.which(self.command[0])
        if not found:
            raise _ModelProbeFailed(f"Binary '{self.command[0]}' not found in PATH")
        workdir = model_probe_dir()
        managed: ManagedProcess | None = None
        conn: AcpConnection | None = None
        try:
            try:
                managed = await spawn_managed_process(
                    [found, *self.command[1:]], cwd=workdir, env=self._launch_env(),
                    stdin_pipe=True, stderr=asyncio.subprocess.PIPE,
                )
            except OSError as exc:
                raise _ModelProbeFailed("Could not start the agent") from exc
            conn = AcpConnection(managed, on_notification=lambda _m, _p: None, on_request=lambda _m, _p: None)
            conn.start()
            try:
                step[0] = "initialize"
                init = await conn.call("initialize", self._initialize_params(), None)
                info = init.get("agentInfo") if isinstance(init.get("agentInfo"), dict) else {}
                if info.get("name"):
                    self.agent_name = f"ACP agent ({str(info['name'])[:40]})"
                caps = init.get("agentCapabilities") if isinstance(init.get("agentCapabilities"), dict) else {}
                session_caps = caps.get("sessionCapabilities") if isinstance(caps.get("sessionCapabilities"), dict) else {}
                step[0] = "session/new"
                session = await conn.call("session/new", {"cwd": str(workdir), "mcpServers": []}, None)
                session_id = str(session.get("sessionId") or "")
                if session_id and "close" in session_caps:
                    step[0] = "session/close"
                    with suppress(AcpError, AcpExited, AcpTimeout):
                        await conn.call("session/close", {"sessionId": session_id}, self.exit_wait_sec)
            except AcpError as exc:
                if exc.code == AUTH_REQUIRED:
                    raise _ModelProbeFailed("Not logged in") from exc
                raise _ModelProbeFailed(f"{exc.method} failed: {' '.join(exc.message.split())[:100]}") from exc
            except AcpExited as exc:
                await conn.wait_exit(self.exit_wait_sec)
                reason = cli_environment_reason(self.agent_name, "\n".join(conn.diagnostics))
                code = managed.proc.returncode
                raise _ModelProbeFailed(reason or f"Exited (code {code}) before answering {step[0]}") from exc
            await conn.finish(self.exit_wait_sec)
            return self._model_option(session.get("configOptions"))
        finally:
            if managed is not None:
                await managed.terminate_tree()  # the whole tree, also when the agent itself has already left
            if conn is not None:
                await conn.aclose()
            if managed is not None:
                await managed.reap()

    def _record_path(self, invocation: ExecutionInvocation, execution_id: str) -> Path | None:
        if os.environ.get(RECORD_ENV, "").strip() != "1" or self.local_root is None:
            return None
        task = re.sub(r"[^A-Za-z0-9._-]", "_", invocation.task_id)[:80]
        return self.local_root / "acp-recordings" / f"{task}-a{invocation.attempt_no}-{execution_id}.jsonl"

    async def start(self, invocation: ExecutionInvocation) -> ExecutionHandle:
        argv = [shutil.which(self.command[0]) or self.command[0], *self.command[1:]]
        previous_summary = summary_mtime(invocation.output_summary_path)
        with executor_launch("ACP agent"):
            managed = await spawn_managed_process(
                argv,
                cwd=invocation.worktree_path,
                env=self._launch_env(invocation),
                stdin_pipe=True,
                stderr=asyncio.subprocess.PIPE,
            )
        self.current_load += 1
        return ExecutionHandle(
            execution_id=f"acp-{uuid.uuid4().hex[:8]}",
            agent_id=self.agent_id,
            invocation=invocation,
            backend_ref={
                "managed": managed,
                "summary_mtime": previous_summary,
                "session_id": "",
                "final_message": "",
                "turn_done": asyncio.Event(),
            },
        )

    async def send_followup(self, handle: ExecutionHandle, feedback_prompt: str) -> ExecutionHandle:
        session_id = str((handle.backend_ref or {}).get("session_id") or "")
        # Whether the session can be resumed is only known once the new process has answered `initialize`,
        # so the round decides there: the resumed session gets the feedback, a new one gets the full task.
        return await self.start(
            replace(handle.invocation, resume_session_id=session_id, followup_prompt=feedback_prompt)
        )

    # ---- what the agent sends while a prompt is open -------------------------------------------------

    def _relative(self, invocation: ExecutionInvocation, raw: str) -> str | None:
        """Worktree-relative POSIX path, or None when the path is outside the worktree."""
        root = invocation.worktree_path.resolve()
        path = Path(raw)
        with suppress(OSError, RuntimeError, ValueError):
            return (path if path.is_absolute() else root / path).resolve().relative_to(root).as_posix()
        return None

    def _display_path(self, invocation: ExecutionInvocation, raw: str) -> str:
        return self._relative(invocation, raw) or Path(raw).name

    def _on_update(self, state: _Round, params: dict[str, Any]) -> None:
        update = params.get("update")
        if state.replaying or not isinstance(update, dict):
            return
        if state.session_id and params.get("sessionId") not in (None, state.session_id):
            return  # a child session's traffic
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content")
            text = str(content.get("text") or "") if isinstance(content, dict) and content.get("type") == "text" else ""
            key = str(update.get("messageId") or f"#{state.message_seq}")
            if key != state.message_key:
                self._flush_message(state)
                state.message_key, state.message_text = key, ""
            if text:
                state.message_text = (state.message_text + text)[:FINAL_MESSAGE_LIMIT]
                state.message_pending = True
            return
        # Anything else ends the message being streamed: report it once, whole, instead of chunk by chunk.
        self._flush_message(state)
        if kind in ("tool_call", "tool_call_update"):
            self._on_tool_call(state, update)
        elif kind == "plan":
            entries = [e for e in update.get("entries") or [] if isinstance(e, dict)]
            done = sum(1 for e in entries if e.get("status") == "completed")
            current = next((e for e in entries if e.get("status") == "in_progress"), None) or next(
                (e for e in entries if e.get("status") != "completed"), None
            )
            line = f"📋 Plan {done}/{len(entries)}" + (f": {str(current.get('content') or '')[:120]}" if current else "")
            if entries and line != state.last_plan:
                state.last_plan = line
                state.emit(line)
        elif kind == "usage_update":
            cost = update.get("cost")
            if isinstance(cost, dict) and str(cost.get("currency") or "").upper() == "USD":
                amount = cost.get("amount")
                if isinstance(amount, (int, float)) and not isinstance(amount, bool):
                    state.cost_usd = float(amount)

    def _flush_message(self, state: _Round) -> None:
        if not state.message_pending:
            return
        state.message_pending = False
        text = state.message_text.strip()
        # Without a messageId the next chunk starts a new message; with one, the id decides.
        state.message_seq += 1
        if text:
            state.final_message = text
            state.emit(f"💬 {text[:1200]}")

    def _on_tool_call(self, state: _Round, update: dict[str, Any]) -> None:
        call_id = str(update.get("toolCallId") or "")
        tool = state.tools.setdefault(call_id, {"title": "", "kind": "", "path": "", "announced": ""})
        for key in ("title", "kind"):
            if update.get(key):
                tool[key] = str(update[key])
        locations = [loc for loc in update.get("locations") or [] if isinstance(loc, dict) and loc.get("path")]
        if locations:
            tool["path"] = self._display_path(state.invocation, str(locations[0]["path"]))
        status = str(update.get("status") or "")
        stage = "failed" if status == "failed" else "seen" if status in ("in_progress", "completed") else ""
        if not stage or tool["announced"] in (stage, "failed"):
            return
        # The title is the agent's own text (OpenCode puts a shell command there): one short line, worktree-relative.
        root = str(state.invocation.worktree_path)
        title = (tool["title"] or tool["kind"] or "tool").replace(root + os.sep, "").replace(root, ".")
        label = " ".join(title.split())[:120]
        if tool["path"] and tool["path"] not in label:
            label = f"{label} {tool['path']}"
        tool["announced"] = stage
        state.emit(f"❌ {label} failed" if stage == "failed" else f"🔧 {label}")

    def _permission(self, state: _Round, params: dict[str, Any]) -> dict[str, Any]:
        """Answer `session/request_permission`: allow once, unless it names a write outside the task's scope."""
        inv = state.invocation
        call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        known = state.tools.get(str(call.get("toolCallId") or ""), {})
        kind = str(call.get("kind") or known.get("kind") or "")
        paths = [str(loc["path"]) for loc in call.get("locations") or [] if isinstance(loc, dict) and loc.get("path")]
        paths += [
            str(item["path"]) for item in call.get("content") or []
            if isinstance(item, dict) and item.get("type") == "diff" and item.get("path")
        ]
        denied = ""
        if kind in WRITE_KINDS:
            scope = [str(p) for p in ((inv.task_spec.get("scope") or {}).get("paths") or [])]
            artifact_root = inv.artifact_dir.resolve()
            if is_read_only(inv):
                denied = "this task is read-only"
            for raw in paths:
                if denied:
                    break
                relative = self._relative(inv, raw)
                if relative is None:
                    with suppress(OSError, RuntimeError, ValueError):
                        Path(raw).resolve().relative_to(artifact_root)
                        continue  # the summary file lives in the artifact directory
                    denied = f"{Path(raw).name} is outside the task worktree"
                elif scope and not any(scope_matches(relative, pattern) for pattern in scope):
                    denied = f"{relative} is outside the task scope"
        options = [o for o in params.get("options") or [] if isinstance(o, dict) and o.get("optionId")]
        wanted = ("reject_once", "reject_always") if denied else ("allow_once", "allow_always")
        pick = next((o for want in wanted for o in options if o.get("kind") == want), None)
        if denied:
            state.emit(f"⛔ Denied {kind}: {denied}")
        if pick is None:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": pick["optionId"]}}

    # ---- one round ------------------------------------------------------------------------------------

    @staticmethod
    def _model_option(config_options: Any) -> tuple[str, list[str], str]:
        """The session's model selector: (option id, offered values, current value)."""
        for option in config_options if isinstance(config_options, list) else []:
            if not isinstance(option, dict) or not (option.get("category") == "model" or option.get("id") == "model"):
                continue
            values: list[str] = []
            for entry in option.get("options") or []:
                if isinstance(entry, dict):  # flat, or grouped under `options`
                    nested = entry.get("options") if isinstance(entry.get("options"), list) else [entry]
                    values.extend(str(e["value"]) for e in nested if isinstance(e, dict) and e.get("value"))
            return str(option.get("id") or ""), values, str(option.get("currentValue") or "")
        return "", [], ""

    @staticmethod
    def _initialize_params() -> dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            # No file or terminal capability: the agent uses its own tools inside the session's cwd.
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "brainswat", "version": package_version() or "0"},
        }

    def _mcp_servers(self, invocation: ExecutionInvocation) -> list[dict[str, Any]]:
        server = invocation.env_mcp
        if server is None:
            return []
        return [{
            "name": server.name,
            "command": server.command,
            "args": list(server.args),
            "env": [{"name": key, "value": value} for key, value in server.env],
        }]

    async def _drive(self, handle: ExecutionHandle, conn: AcpConnection, state: _Round) -> tuple[str, str, str]:
        """Handshake, session, one prompt. Returns the closing event as (kind, message, stage)."""
        ref, inv = handle.backend_ref, handle.invocation
        login_hint = ""
        try:
            init = await conn.call("initialize", self._initialize_params(), self.handshake_timeout_sec)
            info = init.get("agentInfo") if isinstance(init.get("agentInfo"), dict) else {}
            if info.get("name"):
                self.agent_name = f"ACP agent ({str(info['name'])[:40]})"
            # `authMethods` only lists how to log in; agents list it when no login is needed too (OpenCode does).
            method = next((m for m in init.get("authMethods") or [] if isinstance(m, dict)), {})
            login_hint = " ".join(str(method.get("description") or method.get("name") or "").split())[:160]
            caps = init.get("agentCapabilities") if isinstance(init.get("agentCapabilities"), dict) else {}
            session_caps = caps.get("sessionCapabilities") if isinstance(caps.get("sessionCapabilities"), dict) else {}

            session_params = {"cwd": str(inv.worktree_path), "mcpServers": self._mcp_servers(inv)}
            previous = inv.resume_session_id if inv.followup_prompt else ""
            resume_method = "session/resume" if "resume" in session_caps else "session/load" if caps.get("loadSession") else ""
            session: dict[str, Any] = {}
            resumed = False
            if previous and resume_method:
                state.replaying = True
                try:
                    session = await conn.call(
                        resume_method, {"sessionId": previous, **session_params}, self.session_timeout_sec
                    )
                    resumed = True
                except AcpError as exc:
                    if exc.code == AUTH_REQUIRED:
                        raise
                    state.emit("⚠️ The earlier session could not be resumed; sending the full task to a new session")
                finally:
                    state.replaying = False
            if resumed:
                state.session_id = previous
            else:
                session = await conn.call("session/new", session_params, self.session_timeout_sec)
                state.session_id = str(session.get("sessionId") or "")
                if not state.session_id:
                    return "failed", f"{self.agent_name} returned no session id", "FAILED_EXECUTOR"
            ref["session_id"], ref["resumed"] = state.session_id, resumed
            self._login_detail = ""

            option_id, offered, current = self._model_option(session.get("configOptions"))
            if offered:
                self._models, self._models_detail = offered, ""
                if not resumed:  # a resumed session reports the model it was given, not the agent's default
                    self._default_model = current
            ref["model"] = current
            if self.model_hint and self.model_hint != current:
                if not option_id:
                    if not resumed:
                        state.emit("⚠️ This agent offers no model option; it runs its own default model")
                elif offered and self.model_hint not in offered:
                    detail = f"{self.agent_name} does not offer the configured model '{self.model_hint[:80]}'."
                    ref["environment_failure"] = {"deterministic": True, "category": "executor_config", "detail": detail}
                    return "failed", detail, "FAILED_ENVIRONMENT"
                else:
                    await conn.call(
                        "session/set_config_option",
                        {"sessionId": state.session_id, "configId": option_id, "value": self.model_hint},
                        self.handshake_timeout_sec,
                    )
                    ref["model"] = self.model_hint

            if not inv.followup_prompt:
                prompt = inv.prompt_file.read_text(encoding="utf-8")
            elif resumed:
                prompt = (
                    f"Continue the task in `{inv.worktree_path}`.\n"
                    f"Fix the root cause concisely without expanding scope.\n\n{inv.followup_prompt}\n"
                )
                if not is_read_only(inv):
                    prompt += f"\nAfterwards, overwrite the structured summary JSON at `{inv.output_summary_path}`.\n"
            else:
                prompt = fresh_followup_prompt(inv, inv.followup_prompt)
            ref["prompting"] = True
            result = await conn.call(
                "session/prompt",
                {
                    "sessionId": state.session_id,
                    "prompt": [{"type": "text", "text": with_summary_instructions(inv, prompt)}],
                },
                None,  # bounded by the task timeout in stream_events
            )
        except AcpError as exc:
            if exc.code == AUTH_REQUIRED:
                detail = f"{self.agent_name} requires login. Run the agent's login on this machine"
                detail += f": {login_hint}" if login_hint else "."
                self._login_detail = detail
                ref["environment_failure"] = {"deterministic": True, "category": "login", "detail": detail}
                return "failed", detail, "FAILED_ENVIRONMENT"
            ref["last_error"] = exc.message[:1500]
            note_quota_exhaustion(ref, exc.message)
            reason = cli_environment_reason(self.agent_name, exc.message)
            if reason:
                return "failed", reason, "FAILED_ENVIRONMENT"
            return "failed", f"{self.agent_name} {exc.method} failed: {' '.join(exc.message.split())[:240]}", "FAILED_EXECUTOR"
        except AcpTimeout as exc:
            return (
                "failed",
                f"{self.agent_name} did not answer {exc.method} within {exc.timeout:g}s.",
                "FAILED_ENVIRONMENT",
            )
        except AcpExited:
            if handle.cancelled:
                return "cancelled", "ACP execution cancelled", "CANCELLED"
            await conn.wait_exit(self.exit_wait_sec)
            diagnostic = "\n".join(conn.diagnostics)
            ref["last_error"] = diagnostic[-1500:]
            note_quota_exhaustion(ref, diagnostic)
            reason = cli_environment_reason(self.agent_name, diagnostic)
            if reason:
                return "failed", reason, "FAILED_ENVIRONMENT"
            code = conn.managed.proc.returncode
            when = "before finishing the turn" if ref.get("prompting") else "during the handshake"
            return "failed", f"{self.agent_name} exited (code {code}) {when}", "FAILED_EXECUTOR"
        finally:
            ref["turn_done"].set()

        self._flush_message(state)
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        # ACP counts cached and thought tokens apart from input and output, as the usage record does.
        round_usage: dict[str, Any] = {
            "input_tokens": usage.get("inputTokens"),
            "output_tokens": usage.get("outputTokens"),
            "cache_read_tokens": usage.get("cachedReadTokens"),
            "cache_write_tokens": usage.get("cachedWriteTokens"),
            "reasoning_tokens": usage.get("thoughtTokens"),
            "num_turns": 1,
        }
        if state.cost_usd is not None:
            before = self._session_costs.get(state.session_id)
            if not ref.get("resumed"):
                round_usage["cost_usd"] = state.cost_usd
            elif before is not None:
                round_usage["cost_usd"] = max(0.0, state.cost_usd - before)
            # A resumed session whose earlier total is unknown (Worker restarted) reports no cost for this round.
            self._session_costs[state.session_id] = state.cost_usd
            while len(self._session_costs) > _SESSION_COSTS_MAX:
                self._session_costs.pop(next(iter(self._session_costs)))
        ref["usage"] = add_usage({}, round_usage)

        stop = str(result.get("stopReason") or "")
        if stop == "end_turn":
            return "finished", "ACP turn finished", "EXECUTING_AGENT"
        if stop == "cancelled" and handle.cancelled:
            return "cancelled", "ACP execution cancelled", "CANCELLED"
        return "failed", f"{self.agent_name} stopped the turn: {stop[:60] or 'no stop reason'}", "FAILED_EXECUTOR"

    async def stream_events(self, handle: ExecutionHandle) -> AsyncIterator[ExecutionEvent]:
        ref, inv = handle.backend_ref, handle.invocation
        managed: ManagedProcess = ref["managed"]
        state = _Round(invocation=inv, events=asyncio.Queue())

        def on_notification(method: str, params: dict[str, Any]) -> None:
            if method == "session/update":
                self._on_update(state, params)

        def on_request(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
            return self._permission(state, params) if method == "session/request_permission" else None

        conn = AcpConnection(
            managed,
            on_notification=on_notification,
            on_request=on_request,
            record_path=self._record_path(inv, handle.execution_id),
        )
        ref["conn"] = conn
        mode = "fix round" if inv.followup_prompt else "new session"
        yield ExecutionEvent(kind="started", message=f"ACP agent started ({inv.task_id}, {mode})")
        conn.start()
        driver = asyncio.create_task(self._drive(handle, conn, state))
        driver.add_done_callback(lambda _task: state.events.put_nowait(None))
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + inv.timeout_sec
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    await managed.terminate_tree()
                    ref["timed_out"] = True
                    yield ExecutionEvent(kind="failed", message="ACP agent timed out", stage="TIMED_OUT")
                    return
                try:
                    event = await asyncio.wait_for(state.events.get(), timeout=min(remaining, 15.0))
                except asyncio.TimeoutError:
                    continue
                if event is None:
                    break
                yield event
            kind, message, stage = driver.result()
            ref["final_message"] = state.final_message
            if kind == "finished":
                capture_message_summary(handle, state.final_message)
            await conn.finish(self.exit_wait_sec if kind == "finished" else 0)
            yield ExecutionEvent(kind=kind, message=message, stage=stage)
        finally:
            ref["turn_done"].set()
            driver.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await driver
            await conn.aclose()
            if conn.diagnostics and inv.artifact_dir:
                with suppress(OSError):
                    inv.artifact_dir.mkdir(parents=True, exist_ok=True)
                    (inv.artifact_dir / "acp-diagnostics.log").write_text(
                        "\n".join(conn.diagnostics) + "\n", encoding="utf-8"
                    )
            await managed.reap()
            self.current_load = max(0, self.current_load - 1)

    async def cancel(self, handle: ExecutionHandle, reason: str) -> None:
        handle.cancelled = True
        ref = handle.backend_ref or {}
        conn: AcpConnection | None = ref.get("conn")
        turn_done: asyncio.Event | None = ref.get("turn_done")
        if conn is not None and turn_done is not None and ref.get("prompting") and not turn_done.is_set():
            # Ask first, so the agent can stop its tools and save the session; then stop the process either way.
            with suppress(AcpExited, asyncio.TimeoutError):
                await conn.notify("session/cancel", {"sessionId": ref.get("session_id")})
                await asyncio.wait_for(turn_done.wait(), self.cancel_grace_sec)
        managed: ManagedProcess | None = ref.get("managed")
        if managed:
            await managed.terminate_tree()

    async def collect_summary(self, handle: ExecutionHandle) -> ExecutorOutputSummary:
        ref = handle.backend_ref or {}
        metadata = {
            "session_id": str(ref.get("session_id") or ""),
            "model": str(ref.get("model") or ""),
            "reasoning_effort": "",
        }
        if handle.cancelled:
            return ExecutorOutputSummary(executor_status="CANCELLED", summary="Cancelled", **metadata)
        if ref.get("timed_out"):
            return ExecutorOutputSummary(executor_status="TIMED_OUT", summary="Timed out", **metadata)
        final_message = str(ref.get("final_message") or "")
        raw = read_summary_file(handle.invocation.output_summary_path)
        if raw is not None:
            output = ExecutorOutputSummary(
                executor_status=raw.get("executor_status", "SUCCESS"),
                summary=str(raw.get("summary", "")),
                review_findings=raw.get("review_findings", []),
                blockers=raw.get("blockers", []),
                notes_for_orchestrator=raw.get("notes_for_orchestrator", ""),
                **metadata,
            )
            return finalize_file_summary(output, final_message)
        output = output_summary_from_message(final_message, **metadata)
        if output is not None:
            return output
        fallback = final_message or str(ref.get("last_error") or "") or "ACP agent completed execution."
        return ExecutorOutputSummary(executor_status="SUCCESS", summary=fallback[:1500], **metadata)
