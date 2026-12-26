"""F35/B81: run one managed Brain turn with Codex, AGY, Claude Code or DeepSeek Harness.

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
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath
from typing import Any

from ma_core.messages import english, msg
from ma_core.skills import Files
from ma_core.usage import CONTEXT_DROP_RATIO, add_usage
from ma_worker.adapters.agy_adapter import AGY_BRAIN_ALLOW, PERMISSION_DENIED_MARKER, AgyCliOrSdkAdapter, AgyRoundUsage
from ma_worker.adapters.base import CLI_AUTH_FAILURE, ENV_MCP_NAME, ExecutionInvocation
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter, claude_result_usage
from ma_worker.adapters.codex_adapter import CodexCliAdapter, codex_turn_usage, rollout_usage
from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
from ma_worker.adapters.dsh_adapter import SANDBOX_CODES, DshAdapter, DshRun, mcp_row
from ma_worker.brain_provision import (
    BRAIN_ID_PATTERN, CODEX_TOOL_TIMEOUT_SEC, SERVER_NAME, always_loaded_claude_config, managed_codex_overrides,
    managed_launch, prepare_managed_claude_config,
)
from ma_worker.claude_provider import run_env
from ma_worker.brain_supervisor import CLAUDE_BRAIN_PERMISSIONS, quota_from_text
from ma_worker.progress import summarize_action
from ma_worker.skills import CLAUDE_SETTINGS, lay_out
from ma_worker.win_job import OUTPUT_DRAIN_WAIT_SEC, TREE_EXIT_WAIT_SEC, ManagedProcess, spawn_managed_process


logger = logging.getLogger(__name__)
SESSION_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
MAX_TURN_TIMEOUT_SEC = 3600
_TAIL_LINES = 5
# What Claude Code (2.1.358) and Codex (0.177.3) say of a session that they no longer have.
LOST_SESSION = re.compile(r"No conversation found with session ID|no rollout found for thread id")
# F55 (docs/14 §3.3): a turn's last message is cut like a reply card; its steps are kept up to this many, latest last.
TURN_REPLY_LIMIT = 2000
TURN_STEPS_KEPT = 40
TURN_LIVE_STEPS = 5
# Claude Code asks a service that answers 401 ten more times, for about three minutes. By this try, some four seconds
# in, a sign-in it could renew by itself has been renewed.
CLAUDE_REFUSED_TRIES = 4


def review_git(git_dir: Path) -> str:
    """The git command a Brain reads a fetched repository with (forward slashes work in every shell on Windows)."""
    return f"git --git-dir {shlex.quote(git_dir.as_posix())}"


# AGY's turn allows no command: its sandbox can be bypassed (see agy_adapter), and a refused command ends the turn.
AGY_TURN_NOTE = """
This turn has no terminal: a command, any `git` command included, is refused, and the refusal stops the turn. The steps
of your Brain instructions that run `git fetch`, `git diff` or another command do not apply here. Read with your file
tools, in your working directory and in the directories named below, but never inside a `.git` directory: that is refused
the same way, and this text or the project snapshot names the commits. Use the `ma-broker` tools for everything else."""


def review_prompt(
    items: list[dict[str, str]], dirs: dict[str, Path], ready: set[str],
    files: dict[tuple[str, str], tuple[Path, int]] | None = None,
) -> str:
    """B149: tell the Brain how to read each change the Worker fetched, and which ones it could not. With `files`
    (project and task to a file and its number of lines) it reads files; otherwise it runs git."""
    if not items:
        return ""
    if files is None:
        intro = ("Code to review. The Worker fetched it to this machine; nothing needs fetching. Read each change in full "
                 "before you accept it (if the output is cut, read it file by file with `-- <path>`):")
    else:
        intro = ("Code to review. The Worker wrote each change to a file of its own for this turn: its commits, then the "
                 "complete diff. Read the whole file, to its last line, before you accept the change (in several parts "
                 "when one read does not show all of it):")
    lines = ["", intro]
    missing = []
    for item in items:
        if item.get("with_operator"):
            lines.append(f"- {item['task_id']}: already passed to the operator; do not review or report it again.")
        elif item["head"] in ready and files is not None:
            path, count = files[item["project_id"], item["task_id"]]
            lines.append(f"- {item['task_id']}: `{path.as_posix()}` ({count} lines)")
        elif item["head"] in ready:
            lines.append(f"- {item['task_id']}: `{review_git(dirs[item['project_id']])} diff {item['base']} {item['head']}`")
        else:
            missing.append(item["task_id"])
    if missing:
        lines.append(f"- Not available on this machine: {', '.join(missing)}. You cannot review these; accepting one "
                     "passes it to the operator. Say so in your reply.")
    return "\n".join(lines)


def code_prompt(
    items: list[dict[str, Any]], copies: dict[str, Path], git_dirs: dict[str, Path], missing: dict[str, str], *, resumed: bool,
) -> str:
    """Tell the Brain where this turn's code copies are, and for which projects there is none and why. `git_dirs`: the
    repositories it may run git in, for the history; none for a Brain without a terminal."""
    lines = [""]
    if copies:
        lines.append(
            "Code of this turn. The Worker checked out the exact integration commit of each project below on this "
            "machine. Read code there and in no older copy elsewhere (your working directory may hold one). The "
            "directories are read-only for you and are restored every turn; work merged during this turn is not in them."
        )
    for item in items:
        project_id, commit = item["project_id"], item["integration_commit"]
        if project_id not in copies:
            continue
        line = f"- {project_id}: `{copies[project_id].as_posix()}`, branch {item['integration_branch']}, commit {commit}."
        if project_id in git_dirs:
            git = review_git(git_dirs[project_id])
            line += f" History: `{git} log {commit}`, `{git} show <commit>`."
        lines.append(line)
        previous = item.get("previous_commit")
        if previous and previous != commit:
            lines.append(
                f"  Changed since this session last got it: {previous} → {commit}. What you read of it before is out of "
                "date: read again what you rely on."
            )
        elif resumed and not previous:
            lines.append("  What you read of it earlier in this session may be out of date.")
    for project_id, reason in missing.items():
        lines.append(
            f"- {project_id}: NO code copy in this turn: {reason}. Do not plan from code you remember or find elsewhere. "
            "The Broker refuses new tasks for it in this turn: tell the operator with reply_to_operator, and end the "
            "turn when nothing else is left to do."
        )
    return "\n".join(lines)


def turn_command(
    adapter: Any, cli: str, invocation: ExecutionInvocation, prompt: str, *, claude_config: Path | None = None,
    claude_server: Path | None = None, review_dirs: tuple[Path, ...] = (), codex_server: list[str] | None = None,
    dsh_server: dict[str, Any] | None = None, pictures: tuple[Path, ...] = (), files: Path | None = None,
) -> tuple[list[str], bool]:
    """The adapter's own command for this turn and whether the prompt goes to stdin. `review_dirs`: what the Worker
    prepared for the turn to read; git directories for Claude Code, code copies and the review files for AGY.
    The Brain's `ma-broker` server for this turn: `claude_server` as a second MCP file, `codex_server` as per-run Codex
    options, `dsh_server` as a row of the overlay DeepSeek Harness gets. `files`: the folder of what the operator added to
    the conversation, and `pictures` those of it that go to the model with the prompt, where the CLI can do that."""
    if cli == "codex" and isinstance(adapter, CodexCliAdapter):
        cmd = adapter.build_command(invocation)
        # Headless: the Brain's ma-broker tools must not wait for an approval nobody can give. Per run, like
        # the sandbox settings, so the user's config.toml is untouched. The server itself travels the same way (B176):
        # Codex ignores a project's own config until the user trusts the directory, and then only the approval setting
        # would be left, which it rejects. The operator chose the directory, which need not be a Git repository.
        at = 3 if cmd[2:3] == ["resume"] else 2
        cmd[at:at] = [
            "--skip-git-repo-check", *(codex_server or []), *adapter.servers_off(ENV_MCP_NAME),
            "-c", f'mcp_servers.{SERVER_NAME}.default_tools_approval_mode="approve"',
            *(f"--image={path}" for path in pictures),
        ]
        return cmd, True
    if cli == "agy" and isinstance(adapter, AgyCliOrSdkAdapter):
        # Headless AGY auto-denies everything its settings do not name: a Brain's turn gets MCP tools and no command.
        cmd = adapter.build_command(
            invocation, prompt, resume_session_id=invocation.resume_session_id, allow=AGY_BRAIN_ALLOW,
            add_dirs=(*review_dirs, *([files] if files else ())),
        )
        return cmd, False
    if cli == "dsh" and isinstance(adapter, DshAdapter) and dsh_server is not None:
        return adapter.build_planner_command(invocation, dsh_server), True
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
               "--mcp-config", str(claude_config), *([str(claude_server)] if claude_server else []), *CLAUDE_BRAIN_PERMISSIONS]
        # One rule per repository and reading command: a bare `git --git-dir` rule would allow any git command.
        at = cmd.index("--allowedTools") + 2
        cmd[at:at] = [f"Bash({review_git(path)} {sub}:*)" for path in review_dirs for sub in ("diff", "log", "show")]
        if adapter.model_hint:
            cmd += ["--model", adapter.model_hint]
        if adapter.reasoning_effort:
            cmd += ["--effort", adapter.reasoning_effort]
        if invocation.resume_session_id:
            cmd += ["--resume", invocation.resume_session_id]
        if invocation.skills_dir:
            cmd += ["--plugin-dir", str(invocation.skills_dir), "--settings", json.dumps(CLAUDE_SETTINGS)]
        return cmd, True
    raise ValueError(f"Agent '{getattr(adapter, 'agent_id', '?')}' is not a {cli} executor on this node")


def _last_words(tail: list[str], limit: int = 240) -> str:
    """The end of a failed CLI's output: the reason is its last line, often after long warnings."""
    text = " | ".join(tail)
    return text if len(text) <= limit else "…" + text[1 - limit:]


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


def _claude_refused(evt: dict[str, Any]) -> bool:
    """Claude Code says in its stream that its sign-in or API key is missing or was not accepted, for good."""
    if evt.get("type") == "system" and evt.get("subtype") == "api_retry":
        return evt.get("error_status") == 401 and int(evt.get("attempt") or 0) >= CLAUDE_REFUSED_TRIES
    return evt.get("type") == "assistant" and evt.get("error") == "authentication_failed"


class TurnUsage:
    """F72: the tokens one turn used, and how large the session's context was at its last model request. Also the
    context at the turn's first request, and whether the CLI compacted the session during the turn (Claude Code says
    so in its stream; a request much smaller than the one before it shows the same): the Broker gives a compacted
    session its Brain instructions again."""

    def __init__(self, cli: str, session_id: str) -> None:
        self.cli = cli
        # Codex reports the thread's running total: what it was before this turn is subtracted.
        self._before = rollout_usage(session_id) if cli == "codex" and session_id else {}
        self._agy = AgyRoundUsage()
        self._requests: dict[Any, dict[str, Any]] = {}  # Claude Code's, by message
        self.usage: dict[str, Any] = {}
        self._context = 0
        self._first_context = 0
        self._compacted = False

    def note_context(self, context: int) -> None:
        """How much one model request read, for a CLI that reports each of them."""
        if context:
            self._compacted = self._compacted or context < self._context * CONTEXT_DROP_RATIO
            self._first_context = self._first_context or context
            self._context = context

    def note(self, evt: dict[str, Any]) -> None:
        if self.cli == "claude_code" and evt.get("type") == "system" and evt.get("subtype") == "compact_boundary":
            self._compacted = True
        elif self.cli == "claude_code" and evt.get("type") == "assistant":
            message = evt.get("message") or {}
            usage = message.get("usage") or {}
            self._requests[message.get("id")] = claude_result_usage({"usage": usage})
            if evt.get("parent_tool_use_id"):
                return
            self.note_context(sum(
                int(usage.get(key) or 0)
                for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            ))
        elif self.cli == "claude_code" and evt.get("type") == "result":
            self.usage = claude_result_usage(evt)
            self.usage.pop("cost_usd", None)  # a resumed session's cost includes its earlier turns
        elif self.cli == "codex" and evt.get("type") == "turn.completed":
            self.usage = codex_turn_usage(evt.get("usage"), self._before)
        elif self.cli == "agy":
            self._agy.note(evt)
            if evt.get("event") == "result":
                self.usage = self._agy.total(evt.get("result"))

    def note_safely(self, evt: dict[str, Any]) -> None:
        try:
            self.note(evt)
        except (TypeError, ValueError, AttributeError, KeyError):
            logger.debug("Skipping unreadable usage in a Brain turn event", exc_info=True)

    def cut_off(self, session_id: str) -> None:
        """The turn was stopped, so the CLI's own sum never came: what it reported request by request."""
        if self.usage:
            return
        if self.cli == "claude_code":
            for request in self._requests.values():
                add_usage(self.usage, request)
        elif self.cli == "codex" and session_id:
            self.usage = codex_turn_usage(rollout_usage(session_id), self._before)
            if self.usage.keys() <= {"num_turns"}:
                self.usage = {}
        elif self.cli == "agy":
            self.usage = self._agy.total({})

    def fields(self, session_id: str) -> dict[str, Any]:
        if self.cli == "codex" and session_id:
            self._context = rollout_usage(session_id, "last_token_usage").get("input_tokens", 0)
        return {**({"turn_usage": self.usage} if self.usage else {}),
                **({"context_tokens": self._context} if self._context else {}),
                **({"context_start_tokens": self._first_context} if self._first_context else {}),
                **({"context_compacted": True} if self._compacted else {})}


class TurnTranscript:
    """F55: what the operator sees of one turn, read from the CLI's stream: its steps and its last message.

    Steps are one-line summaries (invariant 4): tool and MCP calls, commands, and the messages the Brain wrote before
    its last one. The last message is the turn's reply.
    """

    def __init__(self) -> None:
        self._lines: list[str] = []
        self._notes: dict[str, dict[str, Any]] = {}
        self._message = ""
        self._message_at: int | None = None
        self._agy_text = ""
        self._agy_seen: set[str] = set()

    def step(self, text: str, message: dict[str, Any] | None = None) -> None:
        """`message`: the step as a `ma_core.messages.msg()`, for the Worker's own notes. Studio shows it in the
        operator's language, and it stays among the kept steps however many follow."""
        line = summarize_action(text)
        if line:
            self._lines.append(line)
            if message is not None:
                self._notes[line] = message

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

    def cut_off(self) -> None:
        """The turn was stopped: what AGY was still writing counts as said."""
        self.say(self._agy_text)
        self._agy_text = ""

    @property
    def heard(self) -> bool:
        """Whether the CLI did or said anything yet, the Worker's own notes aside."""
        return len(self._lines) > len(self._notes)

    @property
    def version(self) -> int:
        """Changes whenever a step or message is added: the live reporter sends only what changed."""
        return len(self._lines)

    def live(self) -> dict[str, Any]:
        """The running turn's latest steps, messages included, for Studio's "Brain 正在：…" line (F55 ③)."""
        steps = self._lines[-TURN_LIVE_STEPS:]
        notes = {line: self._notes[line] for line in steps if line in self._notes}
        return {"steps": steps, "count": len(self._lines), **({"messages": notes} if notes else {})}

    def fields(self, *, finished: bool) -> dict[str, Any]:
        """The turn result's share: its last steps with their total, and its reply when the turn finished."""
        steps = [line for index, line in enumerate(self._lines) if index != self._message_at]
        notes = list(self._notes)[:TURN_STEPS_KEPT]  # written before the CLI starts, so they come first
        others = [line for line in steps if line not in self._notes]
        kept = notes + others[max(0, len(others) - (TURN_STEPS_KEPT - len(notes))):]
        out: dict[str, Any] = {"turn_steps": kept, "turn_step_count": len(steps)} if steps else {}
        if notes:
            out["turn_step_messages"] = {line: self._notes[line] for line in notes}
        if finished and self._message:
            cut = len(self._message) > TURN_REPLY_LIMIT
            out["turn_reply"] = self._message[: TURN_REPLY_LIMIT - 1] + "…" if cut else self._message
        return out


class AgyDenials:
    """What headless AGY refused in one turn. It exits 0 either way: a refusal that ended the turn leaves no answer.

    What the model wrote before the refusal is in the final `response` too, and a refused tool step ends as `DONE`
    (agy 1.6.1), so the order of the events decides: an answer is text after the last tool step."""

    _NAME = re.compile(r"[\w.:-]{1,64}")
    _LINE_NAME = re.compile(r'"([\w.:-]{1,64})" permission')

    def __init__(self) -> None:
        self._names: list[str] = []
        self._line_seen = False
        self._answered = False
        self._tool_steps: set[str] = set()
        self._text_after_tool = False

    def _add(self, name: Any) -> None:
        if isinstance(name, str) and self._NAME.fullmatch(name) and name not in self._names:
            self._names.append(name)

    def note(self, evt: dict[str, Any]) -> None:
        update = evt.get("step_update")
        if evt.get("event") == "step_update" and isinstance(update, dict):
            step = str(update.get("step_index"))
            if update.get("step_type") == "tool" or update.get("tool_name"):
                if step not in self._tool_steps:  # a later update of the same step is not a new one
                    self._tool_steps.add(step)
                    self._text_after_tool = False
            elif str(update.get("text_delta") or "").strip():
                self._text_after_tool = True
            return
        result = evt.get("result")
        if evt.get("event") != "result" or not isinstance(result, dict):
            return
        self._answered = self._text_after_tool if self._tool_steps else bool(str(result.get("response") or "").strip())
        denied = result.get("denied_actions")
        for item in denied if isinstance(denied, list) else []:
            if isinstance(item, dict):
                self._add(item.get("action"))

    def note_line(self, line: str) -> bool:
        """Read one line of plain output; True when it is AGY's notice that a refusal ended the turn."""
        if PERMISSION_DENIED_MARKER not in line:
            return False
        self._line_seen = True
        if match := self._LINE_NAME.search(line):
            self._add(match[1])
        return True

    @property
    def stopped_turn(self) -> bool:
        return self._line_seen or bool(self._names and not self._answered)

    def text(self) -> str:
        """The refused permissions in our own words (AGY's notice recommends switching its permission checks off);
        empty when nothing was refused."""
        if self._names:
            return "AGY was denied permission for: " + ", ".join(self._names)
        return "AGY was denied a permission it did not name" if self._line_seen else ""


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


def _note_dsh_line(run: DshRun, line: str, transcript: TurnTranscript, usage: TurnUsage) -> None:
    event, shown = run.read(line)
    if event is None:
        if SERVER_NAME not in run.servers_down:  # that one ends the turn
            transcript.step(shown)
    elif event.get("type") == "text":
        transcript.say(str(event.get("text") or ""))
    elif event.get("type") == "tool_result":
        transcript.step(shown)
    elif event.get("type") == "status":
        usage.usage = run.usage
        usage.note_context(run.context_tokens(event))


def stopped_result(session_id: str | None, transcript: TurnTranscript) -> dict[str, Any]:
    """F86: the operator stopped the turn. What it had said so far stays."""
    transcript.cut_off()
    return {"turn_state": "STOPPED", "turn_detail": english(msg("brain.turn_stopped")), "session_id": session_id or None,
            **transcript.fields(finished=True)}


async def _end_when_stopped(managed: ManagedProcess, stop: asyncio.Event, limit: asyncio.Timeout) -> None:
    await stop.wait()
    # A process that got away from the tree may hold the output open: reading ends then at the latest.
    limit.reschedule(asyncio.get_running_loop().time() + TREE_EXIT_WAIT_SEC + OUTPUT_DRAIN_WAIT_SEC)
    await managed.terminate_tree()


async def run_brain_turn(
    payload: dict[str, Any], adapter: Any, *, local_root: Path, broker_url: str = "",
    transcript: TurnTranscript | None = None, review_dirs: tuple[Path, ...] = (), stop: asyncio.Event | None = None,
    pictures: tuple[Path, ...] = (), files: Path | None = None,
    skills: Mapping[str, Files] | None = None,
) -> dict[str, Any]:
    """Run one turn; return `turn_state` (IDLE on success, FAILED, STOPPED), `turn_detail`, the session ID seen, and what
    `transcript` read of it (a caller passes its own to watch the turn while it runs). `stop` ends the CLI with every
    process below it; a turn that ended by itself in the same moment counts as ended by itself."""
    stop = stop or asyncio.Event()
    brain_id = str(payload.get("brain_id") or "")
    cli = str(payload.get("cli") or "")
    session_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else ""
    seen_session: str | None = None
    transcript = transcript if transcript is not None else TurnTranscript()

    usage: TurnUsage | None = None

    def result(state: str, detail: str) -> dict[str, Any]:
        session = seen_session or session_id
        return {"turn_state": state, "turn_detail": detail[:300], "session_id": session or None,
                **transcript.fields(finished=state == "IDLE"), **(usage.fields(session) if usage else {})}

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
    usage = TurnUsage(cli, session_id)
    try:
        config = claude_server = None
        if cli == "claude_code" and isinstance(adapter, (ClaudeCodeCliAdapter, CustomCliAdapter)):
            url = payload.get("broker_url") or broker_url
            config = prepare_managed_claude_config(
                invocation.worktree_path, local_root=local_root, brain_id=brain_id, broker_url=url,
            )
            claude_server = always_loaded_claude_config(
                turn_dir / "claude-mcp.json", local_root=local_root, brain_id=brain_id, broker_url=url,
            )
        codex_server = managed_codex_overrides(
            local_root=local_root, brain_id=brain_id, broker_url=payload.get("broker_url") or broker_url,
        ) if cli == "codex" else None
        dsh_server = None
        if cli == "dsh":
            launch = managed_launch(
                local_root=local_root, brain_id=brain_id, broker_url=payload.get("broker_url") or broker_url,
            )
            if launch is None:
                raise ValueError(english(msg("dsh.not_activated")))
            dsh_server = mcp_row(SERVER_NAME, launch.command, launch.args, launch.env, CODEX_TOOL_TIMEOUT_SEC)
        # Codex reads the skills of a run in the folder it works in. One the operator chose is not ours to write to.
        own = invocation.worktree_path.is_relative_to((local_root / "brains").resolve())
        try:
            invocation.skills_dir = lay_out(
                cli, skills or {}, run_dir=turn_dir / "skills", workdir=invocation.worktree_path if own else None, git=False,
            )
        except LookupError:
            note = msg("skills.not_here")
            transcript.step(english(note), note)
        cmd, use_stdin = turn_command(
            adapter, cli, invocation, prompt, claude_config=config, claude_server=claude_server, review_dirs=review_dirs,
            codex_server=codex_server, dsh_server=dsh_server, pictures=pictures, files=files,
        )
        managed = await spawn_managed_process(
            cmd, cwd=invocation.worktree_path, env={
                # The user's Claude Code settings may switch its advisor on: half a minute more before the operator reads
                # an answer (operator's decision, 2026-12-24). Set in BrainSwat's own environment, "0" keeps it.
                **({"CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1"} if cli == "claude_code" else {}),
                **adapter.own_env(), **(run_env() if cli == "claude_code" else {}),
            },
            stdin_pipe=use_stdin,
        )
    except (ValueError, OSError) as exc:
        return result("FAILED", str(exc) if isinstance(exc, ValueError) else f"{cli} could not start: {exc}")

    code: int | None = None
    watch: asyncio.Task[None] | None = None
    error: str | None = None
    refused = False
    claude_result = False
    denials = AgyDenials() if cli == "agy" else None
    dsh = DshRun() if cli == "dsh" else None
    tail: list[str] = []
    try:
        assert managed.proc.stdout is not None
        async with asyncio.timeout(timeout) as limit:
            watch = asyncio.create_task(_end_when_stopped(managed, stop, limit))
            if use_stdin:
                assert managed.proc.stdin is not None
                managed.proc.stdin.write(prompt.encode("utf-8"))
                await managed.proc.stdin.drain()
                managed.proc.stdin.close()
            while raw := await managed.proc.stdout.readline():
                line = raw.decode("utf-8", errors="replace").strip()
                if dsh is not None:
                    _note_dsh_line(dsh, line, transcript, usage)
                    seen_session = dsh.session_id if SESSION_ID.fullmatch(dsh.session_id) else seen_session
                    if SERVER_NAME in dsh.servers_down or (dsh.failure and dsh.failure.code in SANDBOX_CODES):
                        # It would go on without its tools or its shell, and end as if it had done its work.
                        await managed.terminate_tree()
                        break
                    continue
                evt = None
                if line.startswith("{"):
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        evt = None
                if isinstance(evt, dict):
                    seen_session = _session_from(evt) or seen_session
                    transcript.note_safely(evt)
                    usage.note_safely(evt)
                    if denials:
                        denials.note(evt)
                    error = _error_from(evt) or error
                    if cli == "claude_code" and _claude_refused(evt):
                        refused = True
                        if evt.get("type") == "system":
                            error = "API Error: 401"
                            await managed.terminate_tree()
                            break
                    claude_result = claude_result or evt.get("type") == "result"
                    if evt.get("type") == "rate_limit_event":
                        _observe_quota(adapter, evt)
                elif line:
                    # A cut-off JSON line may hold the model's own words, so it is never read as AGY's notice.
                    if denials and not line.startswith("{") and denials.note_line(line):
                        line = denials.text()
                    tail = (tail + [line])[-_TAIL_LINES:]
            code = await managed.proc.wait()
    except TimeoutError:
        await managed.terminate_tree()
        if not stop.is_set():
            return result("FAILED", f"Brain turn timed out after {timeout}s")
    except (OSError, ConnectionError) as exc:
        if not stop.is_set():
            return result("FAILED", f"Brain turn I/O failed: {exc}")
    finally:
        if watch is not None:
            if not stop.is_set():
                watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
        await managed.reap()
    if stop.is_set() and code != 0:
        if managed.tree_exited is False:
            note = msg("brain.turn_left")
            transcript.step(english(note), note)
        # A session that was only just opened may not be on disk yet; the next turn then starts one of its own.
        session = seen_session if transcript.heard else session_id
        usage.cut_off(session or "")
        return {**stopped_result(session, transcript), **usage.fields(session or "")}
    if dsh is not None and SERVER_NAME in dsh.servers_down:
        return result("FAILED", english(msg("dsh.no_broker")))
    lost = dsh.failure and not dsh.session_id if dsh is not None else (
        code != 0 and not transcript.heard and any(map(LOST_SESSION.search, [error or "", *tail]))
    )
    if session_id and lost:
        # Its store no longer has the session, and every later turn would fail the same way. The new one has not read
        # the Brain instructions: reported as compacted, it gets them with its next turn.
        note = msg("brain.new_session")
        transcript.step(english(note), note)
        fresh = await run_brain_turn(
            {**payload, "session_id": "", "prompt": f"{prompt}{payload.get('earlier_files') or ''}"}, adapter,
            local_root=local_root, broker_url=broker_url, transcript=transcript, review_dirs=review_dirs, stop=stop,
            pictures=pictures, files=files, skills=skills,
        )
        return {**fresh, "context_compacted": True}
    if dsh is not None:
        # Paid by use: a balance that is used up has no reset to wait for, so no `quota` goes with it.
        failure = dsh.ended(code)
        if failure and failure.code in SANDBOX_CODES:
            return result("FAILED", english(msg("dsh.sandbox_planner")))
        if failure:
            return {**result("FAILED", failure.detail), **({"sign_in": True} if failure.kind == "login" else {})}
        return result("IDLE", "Brain turn finished")
    if code != 0 or error:
        detail = error or _last_words(tail) or "no output"
        # A used-up limit is reported apart from other failures: the Broker waits for its reset instead of counting it.
        # Raw output may hold the model's own words, so there only a short line of its own counts.
        quota = quota_from_text(error, synthetic=True) if error else next(filter(None, map(quota_from_text, reversed(tail))), None)
        # Nor does trying again help a sign-in that is missing or refused. The same care with raw output.
        said = [error] if error else [line for line in tail if len(line) <= 300]
        refused = refused or (cli != "claude_code" and not quota and any(map(CLI_AUTH_FAILURE.search, said)))
        return {**result("FAILED", f"{cli} exited with code {code}: {detail}"), **({"quota": quota} if quota else {}),
                **({"sign_in": True} if refused else {})}
    if cli == "claude_code" and not claude_result:
        return result("FAILED", "Claude turn exited without a result")
    if denials and denials.stopped_turn:
        return result("FAILED", f"{denials.text()}; the turn stopped there")
    if denials and denials.text():
        transcript.step(f"⚠️ {denials.text()}")
    return result("IDLE", "Brain turn finished")
