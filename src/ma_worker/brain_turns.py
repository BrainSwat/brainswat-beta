"""F35/B81: run one managed Brain turn with Codex, AGY or Claude Code.

The Broker decides when a turn is due and holds the Brain lease (`ma_broker/scheduling/brain_turns.py`). This
module only runs the turn: the CLI's official resume command, or a
new session when none is recorded, in the Brain working directory, read-only, bounded by the turn timeout. The
command line comes from the executor's own adapter, so model, effort and binary settings apply unchanged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
from pathlib import Path, PureWindowsPath
from typing import Any

from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.base import ExecutionInvocation
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
from ma_worker.brain_provision import BRAIN_ID_PATTERN, SERVER_NAME, prepare_managed_claude_config
from ma_worker.brain_supervisor import CLAUDE_BRAIN_PERMISSIONS
from ma_worker.progress import summarize_action
from ma_worker.win_job import spawn_managed_process


logger = logging.getLogger(__name__)
SESSION_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
MAX_TURN_TIMEOUT_SEC = 3600
_TAIL_LINES = 5
# F55 (docs/14 §3.3): a turn's last message is cut like a reply card; its steps are kept up to this many, latest last.
TURN_REPLY_LIMIT = 2000
TURN_STEPS_KEPT = 40
TURN_LIVE_STEPS = 5


def review_git(git_dir: Path) -> str:
    """The git command a Brain reads a fetched repository with (forward slashes work in every shell on Windows)."""
    return f"git --git-dir {shlex.quote(git_dir.as_posix())}"


def review_prompt(items: list[dict[str, str]], dirs: dict[str, Path], ready: set[str]) -> str:
    """B149: tell the Brain how to read each change the Worker fetched, and which ones it could not."""
    if not items:
        return ""
    lines = ["", "Code to review. The Worker fetched it to this machine; nothing needs fetching. Read each change in full "
             "before you accept it (if the output is cut, read it file by file with `-- <path>`):"]
    missing = []
    for item in items:
        if item.get("with_operator"):
            lines.append(f"- {item['task_id']}: already passed to the operator; do not review or report it again.")
        elif item["head"] in ready:
            lines.append(f"- {item['task_id']}: `{review_git(dirs[item['project_id']])} diff {item['base']} {item['head']}`")
        else:
            missing.append(item["task_id"])
    if missing:
        lines.append(f"- Not available on this machine: {', '.join(missing)}. You cannot review these; accepting one "
                     "passes it to the operator. Say so in your reply.")
    return "\n".join(lines)


def turn_command(
    adapter: Any, cli: str, invocation: ExecutionInvocation, prompt: str, *, claude_config: Path | None = None,
    review_dirs: tuple[Path, ...] = (),
) -> tuple[list[str], bool]:
    """The adapter's own command for this turn and whether the prompt goes to stdin."""
    if cli == "codex" and isinstance(adapter, CodexCliAdapter):
        cmd = adapter.build_command(invocation)
        # Headless: the Brain's ma-broker tools must not wait for an approval nobody can give. Per run, like
        # the sandbox settings, so the user's config.toml is untouched.
        at = 3 if cmd[2:3] == ["resume"] else 2
        cmd[at:at] = ["-c", f'mcp_servers.{SERVER_NAME}.default_tools_approval_mode="approve"']
        return cmd, True
    if cli == "agy" and isinstance(adapter, AgyCliOrSdkAdapter):
        cmd = adapter.build_command(invocation, prompt, resume_session_id=invocation.resume_session_id)
        return cmd, False
    if cli == "claude_code" and claude_config is not None:
        if isinstance(adapter, ClaudeCodeCliAdapter):
            binary = adapter.claude_bin
        elif isinstance(adapter, CustomCliAdapter):
            binary = adapter.probe_binary
            if not binary:
                parts = shlex.split(adapter.command_template, posix=os.name != "nt")
                binary = parts[0] if parts else ""
            binary = binary.strip('"')
            if PureWindowsPath(binary).name.lower() not in {"claude", "claude.exe", "claude.cmd"}:
                raise ValueError(f"Agent '{adapter.agent_id}' is not a Claude Code executor on this node")
        else:
            raise ValueError(f"Agent '{getattr(adapter, 'agent_id', '?')}' is not a Claude Code executor on this node")
        cmd = [shutil.which(binary) or binary, "-p", "--output-format", "stream-json", "--verbose",
               "--mcp-config", str(claude_config), *CLAUDE_BRAIN_PERMISSIONS]
        # One rule per repository and reading command: a bare `git --git-dir` rule would allow any git command.
        at = cmd.index("--allowedTools") + 2
        cmd[at:at] = [f"Bash({review_git(path)} {sub}:*)" for path in review_dirs for sub in ("diff", "log", "show")]
        if adapter.model_hint:
            cmd += ["--model", adapter.model_hint]
        if adapter.reasoning_effort:
            cmd += ["--effort", adapter.reasoning_effort]
        if invocation.resume_session_id:
            cmd += ["--resume", invocation.resume_session_id]
        return cmd, True
    raise ValueError(f"Agent '{getattr(adapter, 'agent_id', '?')}' is not a {cli} executor on this node")


def _session_from(evt: dict[str, Any]) -> str | None:
    if evt.get("type") == "thread.started":  # codex exec --json
        value = evt.get("thread_id")
    elif evt.get("event") == "init":  # agy --output-format stream-json
        value = evt.get("conversation_id")
    elif evt.get("type") == "result" or (evt.get("type") == "system" and evt.get("subtype") == "init"):
        value = evt.get("session_id")  # claude -p --output-format stream-json
    else:
        return None
    return value if isinstance(value, str) and SESSION_ID.fullmatch(value) else None


def _error_from(evt: dict[str, Any]) -> str | None:
    if evt.get("type") == "result" and (evt.get("is_error") or str(evt.get("subtype", "")).startswith("error_")):
        return str(evt.get("errors") or evt.get("result") or evt.get("subtype") or "Claude Brain turn failed")
    if evt.get("type") in ("turn.failed", "error") or evt.get("event") == "error":
        err = evt.get("error")
        if isinstance(err, dict):
            err = err.get("message")
        return str(err or evt.get("message") or evt.get("type") or evt.get("event"))
    return None


class TurnTranscript:
    """F55: what the operator sees of one turn, read from the CLI's stream: its steps and its last message.

    Steps are one-line summaries (invariant 4): tool and MCP calls, commands, and the messages the Brain wrote before
    its last one. The last message is the turn's reply.
    """

    def __init__(self) -> None:
        self._lines: list[str] = []
        self._message = ""
        self._message_at: int | None = None
        self._agy_text = ""
        self._agy_seen: set[str] = set()

    def step(self, text: str) -> None:
        line = summarize_action(text)
        if line:
            self._lines.append(line)

    def say(self, text: str) -> None:
        text = text.strip()
        if text:
            self._message, self._message_at = text, len(self._lines)
            self._lines.append(summarize_action(f"💬 {text}"))

    def note(self, evt: dict[str, Any]) -> None:
        if evt.get("type") == "item.completed" and isinstance(evt.get("item"), dict):  # codex exec --json
            item = evt["item"]
            if item.get("type") in ("agent_message", "assistant_message", "message"):
                self.say(str(item.get("text") or ""))
            else:
                line, _ = CodexCliAdapter._format_codex_jsonl_event(evt)
                self.step(line or "")
        elif evt.get("type") == "assistant" and isinstance(evt.get("message"), dict):  # claude stream-json
            for block in evt["message"].get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    self.say(str(block.get("text") or ""))
                elif isinstance(block, dict) and block.get("type") == "tool_use":
                    self.step(_claude_tool_step(block))
        elif evt.get("type") == "result" and isinstance(evt.get("result"), str) and not evt.get("is_error"):
            if evt["result"].strip() != self._message:  # normally the last assistant text again
                self.say(evt["result"])
        elif evt.get("event") == "step_update" and isinstance(evt.get("step_update"), dict):  # agy stream-json
            update = evt["step_update"]
            self._agy_text += str(update.get("text_delta") or "")
            kind = str(update.get("step_type") or "")
            state = str(update.get("state") or "")
            key = f"{update.get('step_index')}:{kind}"
            if kind not in ("", "user_input", "agent_response") and state in ("DONE", "ERROR", "FAILED") \
                    and key not in self._agy_seen:
                self._agy_seen.add(key)
                self.say(self._agy_text)
                self._agy_text = ""
                name = update.get("tool_name") or (update.get("tool_call") or {}).get("name") or kind
                self.step(f"{'❌' if state != 'DONE' else '🔧'} {name}")
        elif evt.get("event") == "result" and isinstance(evt.get("result"), dict):
            text = str(evt["result"].get("response") or self._agy_text).strip()
            self._agy_text = ""
            if text != self._message:
                self.say(text)

    def note_safely(self, evt: dict[str, Any]) -> None:
        """Read one event; a line this parser does not understand is skipped and never fails the turn."""
        try:
            self.note(evt)
        except (TypeError, ValueError, AttributeError, KeyError):
            logger.debug("Skipping an unreadable Brain turn event", exc_info=True)

    @property
    def version(self) -> int:
        """Changes whenever a step or message is added: the live reporter sends only what changed."""
        return len(self._lines)

    def live(self) -> dict[str, Any]:
        """The running turn's latest steps, messages included, for Studio's "Brain 正在：…" line (F55 ③)."""
        return {"steps": self._lines[-TURN_LIVE_STEPS:], "count": len(self._lines)}

    def fields(self, *, finished: bool) -> dict[str, Any]:
        """The turn result's share: its last steps with their total, and its reply when the turn finished."""
        steps = [line for index, line in enumerate(self._lines) if index != self._message_at]
        out: dict[str, Any] = {"turn_steps": steps[-TURN_STEPS_KEPT:], "turn_step_count": len(steps)} if steps else {}
        if finished and self._message:
            cut = len(self._message) > TURN_REPLY_LIMIT
            out["turn_reply"] = self._message[: TURN_REPLY_LIMIT - 1] + "…" if cut else self._message
        return out


def _claude_tool_step(block: dict[str, Any]) -> str:
    name = str(block.get("name") or "tool")
    inputs = block.get("input") if isinstance(block.get("input"), dict) else {}
    if name.startswith("mcp__"):
        server, _, tool = name[5:].partition("__")
        return f"🔧 MCP `{server}.{tool}`"
    if name == "Bash" and inputs.get("command"):
        return f"🔧 `{inputs['command']}`"
    detail = inputs.get("file_path") or inputs.get("pattern") or inputs.get("path") or ""
    return f"🔧 `{name} {detail}`" if detail else f"🔧 `{name}`"


def _observe_quota(adapter: Any, evt: dict[str, Any]) -> None:
    """B97: a Claude Brain turn reports the account's quota for free; keep it like a task run does."""
    observe = getattr(adapter, "observe_rate_limit", None)
    if not callable(observe):
        return
    try:
        observe(evt)
    except (TypeError, ValueError, OSError):
        logger.warning("Ignoring an unreadable quota event from a Brain turn", exc_info=True)


async def run_brain_turn(
    payload: dict[str, Any], adapter: Any, *, local_root: Path, broker_url: str = "",
    transcript: TurnTranscript | None = None, review_dirs: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Run one turn; return `turn_state` (IDLE on success, FAILED), `turn_detail`, the session ID seen, and what
    `transcript` read of it (a caller passes its own to watch the turn while it runs)."""
    brain_id = str(payload.get("brain_id") or "")
    cli = str(payload.get("cli") or "")
    session_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else ""
    seen_session: str | None = None
    transcript = transcript if transcript is not None else TurnTranscript()

    def result(state: str, detail: str) -> dict[str, Any]:
        return {"turn_state": state, "turn_detail": detail[:300], "session_id": seen_session or session_id or None,
                **transcript.fields(finished=state == "IDLE")}

    if not BRAIN_ID_PATTERN.fullmatch(brain_id) or (session_id and not SESSION_ID.fullmatch(session_id)):
        return result("FAILED", "Invalid Brain turn request")
    workdir = Path(str(payload.get("workdir") or "")).expanduser()
    if not workdir.is_absolute() or not workdir.is_dir():
        return result("FAILED", f"Brain working directory is not an existing absolute directory: {workdir}")
    prompt = str(payload.get("prompt") or "")
    timeout = max(1, min(int(payload.get("timeout_sec") or 900), MAX_TURN_TIMEOUT_SEC))
    turn_dir = local_root / "brain_turns" / brain_id
    turn_dir.mkdir(parents=True, exist_ok=True)
    prompt_file = turn_dir / "prompt.md"
    prompt_file.write_text(prompt, encoding="utf-8")
    invocation = ExecutionInvocation(
        task_id=f"brain-turn-{brain_id}", attempt_no=0, lease_id="", worktree_path=workdir.resolve(),
        prompt_file=prompt_file, output_summary_path=turn_dir / "summary.json", artifact_dir=turn_dir,
        sandbox_mode="read-only", timeout_sec=timeout, title=f"Brain turn ({brain_id})",
        resume_session_id=session_id, followup_prompt=prompt if session_id else "",
    )
    try:
        config = None
        if cli == "claude_code" and isinstance(adapter, (ClaudeCodeCliAdapter, CustomCliAdapter)):
            config = prepare_managed_claude_config(
                invocation.worktree_path, local_root=local_root, brain_id=brain_id,
                broker_url=payload.get("broker_url") or broker_url,
            )
        cmd, use_stdin = turn_command(adapter, cli, invocation, prompt, claude_config=config, review_dirs=review_dirs)
        managed = await spawn_managed_process(
            cmd, cwd=invocation.worktree_path, env={**os.environ, "MA_AGENT_ID": adapter.agent_id},
            stdin_pipe=use_stdin,
        )
    except (ValueError, OSError) as exc:
        return result("FAILED", str(exc) if isinstance(exc, ValueError) else f"{cli} could not start: {exc}")

    error: str | None = None
    claude_result = False
    tail: list[str] = []
    try:
        if use_stdin:
            assert managed.proc.stdin is not None
            managed.proc.stdin.write(prompt.encode("utf-8"))
            await managed.proc.stdin.drain()
            managed.proc.stdin.close()
        assert managed.proc.stdout is not None
        async with asyncio.timeout(timeout):
            while raw := await managed.proc.stdout.readline():
                line = raw.decode("utf-8", errors="replace").strip()
                evt = None
                if line.startswith("{"):
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        evt = None
                if isinstance(evt, dict):
                    seen_session = _session_from(evt) or seen_session
                    transcript.note_safely(evt)
                    error = _error_from(evt) or error
                    claude_result = claude_result or evt.get("type") == "result"
                    if evt.get("type") == "rate_limit_event":
                        _observe_quota(adapter, evt)
                elif line:
                    tail = (tail + [line])[-_TAIL_LINES:]
            code = await managed.proc.wait()
    except TimeoutError:
        await managed.terminate_tree()
        return result("FAILED", f"Brain turn timed out after {timeout}s")
    except (OSError, ConnectionError) as exc:
        return result("FAILED", f"Brain turn I/O failed: {exc}")
    finally:
        await managed.reap()
    if code != 0 or error:
        detail = error or " | ".join(tail) or "no output"
        return result("FAILED", f"{cli} exited with code {code}: {detail}")
    if cli == "claude_code" and not claude_result:
        return result("FAILED", "Claude turn exited without a result")
    return result("IDLE", "Brain turn finished")
