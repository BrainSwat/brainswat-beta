"""Run the official Claude Code CLI and consume its stream-json output."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, AsyncIterator, Iterator

from ma_core.permission_levels import EDIT, EDIT_NET, FULL, LEVELS, READ
from ma_worker.adapters.account import ExecutorAccount, QuotaWindow, account_result, normalize_utc, read_account_cli
from ma_worker.adapters.base import (
    add_usage,
    ExecutionEvent,
    ExecutionHandle,
    ExecutionInvocation,
    ExecutorAdapter,
    ExecutorOutputSummary,
    WorkerCapabilityProfile,
    cli_environment_reason,
    has_fresh_result,
    startup_environment_failure,
    executor_launch,
    fresh_followup_prompt,
    note_quota_exhaustion,
    capture_message_summary,
    finalize_file_summary,
    git_common_dir,
    is_read_only,
    output_summary_from_message,
    package_cache_env,
    permission_request,
    read_summary_file,
    summary_mtime,
    with_summary_instructions,
    writable_dirs,
)
from ma_worker.balance import LastBalance, claude_code_key, read_key_balance
from ma_worker.claude_provider import run_env
from ma_worker.discovery import discover_cli_models, discover_cli_version
from ma_worker.harness import _SHELL_ASSIGNMENT, verification_command_segments
from ma_worker.sandbox_placeholders import remove_placeholders
from ma_worker.skills import CLAUDE_SETTINGS, claude_read_rule
from ma_worker.win_job import ManagedProcess, spawn_managed_process

logger = logging.getLogger(__name__)

VALID_CLAUDE_EFFORTS = {"low", "medium", "high", "xhigh", "max"}

# No bare "Edit" or "Write": such a rule allows writing anywhere on the machine. `acceptEdits` already covers the
# worktree and the report directory (`--add-dir`).
DEFAULT_ALLOWED_TOOLS = (
    "Read", "Glob", "Grep",
    "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)",
    "Bash(python -m pytest:*)", "Bash(python3 -m pytest:*)", "Bash(pytest:*)",
)
WEB_TOOLS = ("WebFetch", "WebSearch")
# Beside the default list at `edit_net` where commands run without a sandbox and only the listed ones run at all.
PACKAGE_MANAGER_TOOLS = tuple(f"Bash({name}:*)" for name in (
    "npm", "npx", "pnpm", "yarn", "uv", "uvx", "pip", "pip3", "python -m pip", "python3 -m pip", "poetry", "cargo",
    "go", "dotnet", "mvn", "gradle", "bundle", "composer",
))
# The first version whose sandbox and settings hold everything `_run_settings` relies on (its changelog: writes outside
# the working directories 2.1.314, a linked worktree's git data and settings 2.1.325).
MIN_SANDBOX_VERSION = (2, 1, 325)
SANDBOX_RECHECK_SEC = 600.0
SANDBOX_NOTE = (
    "\n\n---\n## Command sandbox\n"
    "Terminal commands run in a sandbox: they can write only in the working directory and the temporary directory "
    "(`$TMPDIR`). This repository's git data is read-only, so `git add` and `git commit` fail; the Worker commits your "
    "changes. Empty files such as `.bashrc` or `.vscode` that `git status` lists belong to the sandbox: ignore them.\n"
)
_sandbox_checks: dict[tuple[str, str], tuple[float, bool]] = {}


def os_sandbox_missing(cli_version: str) -> str:
    """Why Claude Code cannot confine commands on this machine; empty when it can. It uses bubblewrap and socat on
    Linux, and one that is installed may still not work, so it is tried (at most once in a while)."""
    version = tuple(int(part) for part in re.findall(r"\d+", cli_version)[:3])
    if os.name == "nt":
        return "Claude Code has none on Windows"
    if version < MIN_SANDBOX_VERSION:
        return f"it needs Claude Code {'.'.join(map(str, MIN_SANDBOX_VERSION))} or later"
    if sys.platform == "darwin":
        return "" if shutil.which("sandbox-exec") else "sandbox-exec is missing"
    bwrap, socat = shutil.which("bwrap"), shutil.which("socat")
    if not bwrap or not socat:
        return "bubblewrap and socat must both be installed"
    checked = _sandbox_checks.get((bwrap, socat))
    if checked is None or time.monotonic() - checked[0] > SANDBOX_RECHECK_SEC:
        try:
            works = subprocess.run(
                [bwrap, "--unshare-user", "--unshare-net", "--dev-bind", "/", "/", "true"],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
            ).returncode == 0
        except subprocess.TimeoutExpired:  # a busy machine: what was found before still counts
            works = checked is not None and checked[1]
        except OSError:
            works = False
        checked = _sandbox_checks[bwrap, socat] = time.monotonic(), works
    return "" if checked[1] else "bubblewrap does not work here (unprivileged user namespaces may be switched off)"


def _bash_rule_words(segment: str) -> list[tuple[str, str]]:
    lexer = shlex.shlex(segment, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        lexer.escape = ""

    words = []
    start = 0
    while (token := lexer.get_token()) is not None:
        end = lexer.instream.tell()
        # shlex consumes the whitespace after a word. Keep the original quotes and escapes.
        word_end = end - 1 if lexer.state == " " else end
        raw = segment[start:word_end].lstrip(lexer.whitespace)
        if os.name != "nt" and raw.startswith("#"):
            break
        words.append((raw, token))
        start = end
    return words


def _verification_bash_rules(command: str) -> Iterator[str]:
    # Parentheses and multiline commands cannot be represented by these tool rules.
    if any(char in command for char in "\r\n()`"):
        return

    for part in verification_command_segments(command):
        segment = part.strip()
        try:
            words = _bash_rule_words(segment)
        except ValueError:
            continue
        program = next((i for i, (raw, _) in enumerate(words) if not _SHELL_ASSIGNMENT.match(raw)), len(words))
        if program == len(words):
            continue

        end = program + 1
        if len(words) > end + 1 and words[end][1] == "-m" and not words[end + 1][1].startswith("-"):
            end += 2
        else:
            while end < len(words) and not words[end][1].startswith(("-", "<", ">", "&")):
                end += 1

        if end == program + 1:
            if "*" not in segment:
                yield f"Bash({segment})"
            continue

        prefix = " ".join(raw for raw, _ in words[program:end])
        # A literal star from the command would become a wildcard in a permission rule.
        if "*" not in prefix:
            yield f"Bash({prefix}:*)"
            assignments = " ".join(raw for raw, _ in words[:program])
            if assignments and "*" not in assignments:
                yield f"Bash({assignments} {prefix}:*)"


def _epoch_utc(value: Any) -> str | None:
    if type(value) in (int, float):
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _quota_windows(info: Any) -> list[QuotaWindow]:
    unified = info.get("unifiedWindows") if isinstance(info, dict) else None
    if not isinstance(unified, dict):
        return []
    windows: list[QuotaWindow] = []
    for key, name in (("five_hour", "5h"), ("seven_day", "weekly")):
        window = unified.get(key)
        if not isinstance(window, dict):
            continue
        used = window.get("utilization")
        resets_at = _epoch_utc(window.get("resetsAt"))
        remaining = None
        if type(used) in (int, float) and float("-inf") < used < float("inf"):
            remaining = (1 - min(1, max(0, used))) * 100
        if remaining is not None or resets_at is not None:
            windows.append({"name": name, "remaining_percent": remaining, "resets_at": resets_at})
    return windows


def _message_events(event: dict[str, Any], state: dict[str, Any]) -> list[ExecutionEvent]:
    message = event.get("message")
    blocks = message.get("content") if isinstance(message, dict) else None
    if not isinstance(blocks, list):
        return []
    events = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if event["type"] == "assistant" and kind == "text":
            text = str(block.get("text") or "").strip()
            if text:
                state["last_message"] = text[:1500]
                events.append(ExecutionEvent(kind="progress", message=f"💬 {text[:1200]}"))
        elif event["type"] == "assistant" and kind == "tool_use":
            name = str(block.get("name") or "tool")[:120]
            tool_id = block.get("id")
            if isinstance(tool_id, str):
                state["tool_names"][tool_id] = name
            inputs = block.get("input")
            command = inputs.get("command") if name == "Bash" and isinstance(inputs, dict) else None
            detail = str(command).replace("\n", " ")[:120] if command else name
            events.append(ExecutionEvent(kind="progress", message=f"🔧 `{detail}`"))
        elif kind == "tool_result":
            name = state["tool_names"].pop(str(block.get("tool_use_id") or ""), "tool")
            prefix = "❌" if block.get("is_error") else "🔧"
            outcome = "failed" if block.get("is_error") else "finished"
            events.append(ExecutionEvent(kind="progress", message=f"{prefix} `{name}` {outcome}"))
    return events


def _encode_project_path(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _session_record_is_stale(directory: Path, cutoff: float) -> bool:
    pending = [directory]
    while pending:
        path = pending.pop()
        metadata = path.lstat()
        if not metadata.st_mtime < cutoff:
            return False
        if stat.S_ISDIR(metadata.st_mode) and not path.is_junction():
            pending.extend(path.iterdir())
    return True



def claude_result_usage(result: dict[str, Any]) -> dict[str, Any]:
    """F32: token counts and the cost Claude Code reports in its final `result` event."""
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
    return add_usage({}, {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_input_tokens"),
        "cache_write_tokens": usage.get("cache_creation_input_tokens"),
        "reasoning_tokens": details.get("thinking_tokens"),
        "num_turns": result.get("num_turns"),
        "cost_usd": result.get("total_cost_usd"),
    })


class ClaudeCodeCliAdapter(ExecutorAdapter):
    """Execute tasks in the assigned worktree and resume by Claude session ID."""

    executor_type = "claude_code"
    instruction_file = "CLAUDE.local.md"
    per_task_env_mcp = True

    def __init__(
        self,
        agent_id: str = "local-claude-1",
        *,
        claude_bin: str = "claude",
        model_hint: str = "",
        reasoning_effort: str = "",
        allowed_tools: list[str] | None = None,
        max_concurrency: int = 1,
        local_root: Path | None = None,
    ) -> None:
        super().__init__(agent_id, max_concurrency=max_concurrency)
        self.claude_bin = claude_bin
        self.model_hint = model_hint.strip()
        eff = reasoning_effort.strip().lower()
        self.reasoning_effort = eff if eff in VALID_CLAUDE_EFFORTS else ""
        if allowed_tools is not None and (
            not isinstance(allowed_tools, list)
            or any(not isinstance(tool, str) or not tool.strip() or tool.startswith("-") for tool in allowed_tools)
        ):
            raise ValueError("allowed_tools must be a list of nonempty Claude Code tool rules")
        self.allowed_tools = DEFAULT_ALLOWED_TOOLS if allowed_tools is None else tuple(allowed_tools)
        self._own_tools = allowed_tools is not None
        # Why commands are not confined here, as the last probe reported it; "" when they are, None before the first.
        self._sandbox_missing: str | None = None
        self._quota_cache_path: Path | None = None
        self._stream_quota: tuple[list[QuotaWindow], datetime] | None = None
        self._last_balance = LastBalance()
        # F32: each session's last reported total_cost_usd, the baseline for its next resume.
        self._session_costs: dict[str, float] = {}
        if local_root is not None and re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,31}", agent_id):
            filename = f"{agent_id}.json"
            if PureWindowsPath(filename).is_reserved():
                filename = f"_{filename}"
            self._quota_cache_path = local_root / "account_cache" / filename
            self._stream_quota = self._load_quota_cache(self._quota_cache_path)

    def prune_session_records(self, worktrees_dir: Path, max_age_sec: float) -> list[str]:
        try:
            config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
            projects_dir = config_dir / "projects"
            if projects_dir.is_symlink() or projects_dir.is_junction():
                return []
            projects = list(projects_dir.iterdir())
            worktrees_dir = worktrees_dir.resolve()
            try:
                worktrees = list(worktrees_dir.iterdir())
            except FileNotFoundError:
                worktrees = []
            existing = {_encode_project_path(path) for path in worktrees if path.is_dir()}
        except FileNotFoundError:
            return []
        except (OSError, RuntimeError) as exc:
            logger.warning("Could not scan Claude session records: %s", exc)
            return []

        prefix = _encode_project_path(worktrees_dir) + "-"
        cutoff = time.time() - max_age_sec
        removed: list[str] = []
        for project in projects:
            if not project.name.startswith(prefix) or project.name in existing:
                continue
            try:
                if project.is_symlink() or project.is_junction() or not project.is_dir():
                    continue
                if _session_record_is_stale(project, cutoff):
                    shutil.rmtree(project)
                    removed.append(project.name)
            except (OSError, RecursionError) as exc:
                logger.warning("Could not prune Claude session records in %s: %s", project, exc)
        return removed

    @staticmethod
    def _load_quota_cache(path: Path) -> tuple[list[QuotaWindow], datetime] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or set(data) != {"windows", "observed_at"}:
                raise ValueError("Invalid cache fields")
            timestamp = data["observed_at"]
            observed = normalize_utc(timestamp) if isinstance(timestamp, str) else None
            if observed is None or not isinstance(data["windows"], list) or not data["windows"]:
                raise ValueError("Invalid observation")

            windows: list[QuotaWindow] = []
            for window in data["windows"]:
                if not isinstance(window, dict) or set(window) != {"name", "remaining_percent", "resets_at"}:
                    raise ValueError("Invalid window fields")
                name = window["name"]
                remaining = window["remaining_percent"]
                resets_at = window["resets_at"]
                if name not in ("5h", "weekly") or (remaining is None and resets_at is None):
                    raise ValueError("Invalid window")
                if remaining is not None and (type(remaining) not in (int, float) or not 0 <= remaining <= 100):
                    raise ValueError("Invalid remaining percentage")
                if resets_at is not None and (
                    not isinstance(resets_at, str)
                    or not resets_at.endswith(("Z", "+00:00"))
                    or normalize_utc(resets_at) is None
                ):
                    raise ValueError("Invalid reset time")
                windows.append({"name": name, "remaining_percent": remaining, "resets_at": resets_at})
            return windows, datetime.fromisoformat(observed)
        except (OSError, ValueError, RecursionError) as exc:
            logger.debug("Ignoring Claude quota cache %s (%s)", path, type(exc).__name__)
            return None

    @staticmethod
    def _save_quota_cache(path: Path, windows: list[QuotaWindow], observed_at: datetime) -> None:
        temporary_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as cache:
                temporary_path = Path(cache.name)
                json.dump({
                    "windows": windows,
                    "observed_at": observed_at.isoformat().replace("+00:00", "Z"),
                }, cache)
            os.replace(temporary_path, path)
        except OSError as exc:
            logger.debug("Could not save Claude quota cache %s (%s)", path, type(exc).__name__)
        finally:
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)

    async def _check_sandbox(self, exe: str | None) -> str:
        """Find out whether there is a sandbox for commands; returns the CLI's version."""
        version = await asyncio.to_thread(discover_cli_version, exe) if exe else ""
        if version or self._sandbox_missing is None:  # a version that could not be read this time says nothing
            self._sandbox_missing = await asyncio.to_thread(os_sandbox_missing, version)
        return version

    def _permission_gaps(self) -> dict[str, list[str]]:
        gaps: dict[str, list[str]] = {level: [] for level in LEVELS}
        if self._sandbox_missing:
            gaps |= {EDIT: ["write", "network"], EDIT_NET: ["write"]}
        if os.name != "nt" and os.geteuid() == 0:
            del gaps[FULL]  # the CLI refuses to skip its permission checks as root
        return gaps

    async def probe(self) -> WorkerCapabilityProfile:
        exe = shutil.which(self.claude_bin)
        models = await asyncio.to_thread(discover_cli_models, "claude", exe) if exe else []
        version = await self._check_sandbox(exe)
        detail = f"Resolved binary: {exe}" if exe else f"Binary '{self.claude_bin}' not found in PATH"
        if exe and self._sandbox_missing:
            detail += f". Commands run without a sandbox on this machine: {self._sandbox_missing}"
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
            available_models=models,
            models_exhaustive=False,
            cli_version=version,
            health_detail=detail,
            permission_gaps=self._permission_gaps(),
        )

    async def probe_account(self) -> ExecutorAccount:
        source = "claude auth status"
        output, error = await read_account_cli([shutil.which(self.claude_bin) or self.claude_bin, "auth", "status"])
        mode = "unknown"
        if not error:
            try:
                status = json.loads(output)
            except ValueError:
                status = None
                error = "Invalid auth status JSON"
            if isinstance(status, dict) and status.get("loggedIn") is not False:
                method = status.get("authMethod")
                if method == "claude.ai":
                    mode = "subscription"
                elif method in ("api_key", "api_key_helper", "oauth_token", "third_party", "console"):
                    mode = "api"
        key = await asyncio.to_thread(claude_code_key)
        # `hash`: only to notice another key, whose balance is another one.
        left = await self._last_balance.read(hash(key) if key else None, lambda: asyncio.to_thread(read_key_balance, key))
        if key:  # paid by use; the quota kept from an earlier subscription says nothing about it
            return account_result(source, mode, error=error, balance=left)
        if self._stream_quota:
            windows, observed_at = self._stream_quota
            return account_result(
                "claude stream", mode, windows=windows,
                observed_at=observed_at.isoformat().replace("+00:00", "Z"), error=error,
            )
        return account_result(source, mode, error=error)

    def _launch_env(self, invocation: ExecutionInvocation | None = None) -> dict[str, str]:
        # The user settings stay out of a run (`--setting-sources`), but not the sign-in another provider's set-up
        # keeps there. They win over the environment, as they do in the CLI itself.
        caches = package_cache_env(invocation) if invocation is not None and self._confined(invocation) else {}
        return {**super()._launch_env(invocation), **caches, **run_env()}

    def _confined(self, invocation: ExecutionInvocation) -> bool:
        """Whether this run's commands go through the OS sandbox. Until a probe has said that there is none they do:
        the CLI then refuses to start rather than run them unconfined."""
        return invocation.permission_level in (EDIT, EDIT_NET) and not self._sandbox_missing

    def _run_settings(self, invocation: ExecutionInvocation) -> dict[str, Any]:
        """The `--settings` that hold a run's level; they win over the repository's own `.claude/settings.json`."""
        settings: dict[str, Any] = {}
        if invocation.permission_level in (EDIT, EDIT_NET):
            settings["permissions"] = {"blockWritesOutsideWorkingDirectories": True}
        if invocation.permission_level == EDIT:
            # These run in the CLI itself, not in the sandbox, and the repository's settings could allow them.
            settings["permissions"]["deny"] = list(WEB_TOOLS)
        if invocation.skills_dir:
            settings |= CLAUDE_SETTINGS
        if invocation.permission_level == READ or self._confined(invocation):
            # The CLI starts these programs of the repository itself, outside the sandbox and the tool rules.
            settings |= {"disableAllHooks": True, "apiKeyHelper": ""}
        if self._confined(invocation):
            network = invocation.permission_level == EDIT_NET
            git_data = git_common_dir(invocation.worktree_path)
            settings["sandbox"] = {
                "enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                "autoAllowBashIfSandboxed": True,
                "network": {"allowedDomains": ["*"]} if network else {"allowedDomains": [], "strictAllowlist": True},
                # Without this a command could move the branches of the repository every task shares.
                "filesystem": {
                    "allowWrite": writable_dirs(invocation), "denyWrite": [str(git_data)] if git_data else [],
                },
            }
        return settings

    def build_command(self, invocation: ExecutionInvocation) -> list[str]:
        exe = shutil.which(self.claude_bin) or self.claude_bin
        cmd = [
            exe, "-p", "--output-format", "stream-json", "--verbose",
            "--strict-mcp-config", "--setting-sources", "project,local",
        ]
        if self.model_hint:
            cmd.extend(["--model", self.model_hint])
        if effort := self.effort_for(invocation):
            cmd.extend(["--effort", effort])
        if invocation.resume_session_id:
            cmd.extend(["--resume", invocation.resume_session_id])
        if settings := self._run_settings(invocation):
            cmd.extend(["--settings", json.dumps(settings, separators=(",", ":"))])
        skill_rules: list[str] = []
        if invocation.skills_dir:
            cmd.extend(["--plugin-dir", str(invocation.skills_dir)])
            skill_rules = [claude_read_rule(invocation.skills_dir)]
        if invocation.sandbox_mode == "read-only":
            cmd.extend([
                "--permission-mode", "dontAsk", "--tools", "Read,Glob,Grep,Skill" if skill_rules else "Read,Glob,Grep",
                *(["--allowedTools", *skill_rules] if skill_rules else []),
                "--disallowedTools", "Edit", "Write", "NotebookEdit", "Bash", "mcp__*",
            ])
        else:
            full = invocation.permission_level == FULL
            cmd.extend(["--permission-mode", "bypassPermissions" if full else "acceptEdits"])
            if invocation.output_summary_path:
                cmd.extend(["--add-dir", str(invocation.output_summary_path.parent)])
            verification_tools = dict.fromkeys(
                rule
                for check in invocation.task_spec.get("verification", {}).get("commands", [])
                for rule in _verification_bash_rules(check["cmd"])
                if rule not in self.allowed_tools
            )
            env_mcp_tools: list[str] = []
            if invocation.env_mcp is not None:
                # B63: `--strict-mcp-config` ignores every other MCP source, so the `ma-env` server comes only from
                # this Worker-owned file outside the worktree; nothing is registered with `claude mcp add`.
                cmd.extend(["--mcp-config", str(self.write_mcp_config(invocation))])
                env_mcp_tools.append(f"mcp__{invocation.env_mcp.name}")
            level_tools: tuple[str, ...] = ()
            if invocation.permission_level == EDIT_NET and not self._own_tools:
                level_tools = WEB_TOOLS if self._confined(invocation) else (*WEB_TOOLS, *PACKAGE_MANAGER_TOOLS)
            tools = [*self.allowed_tools, *level_tools, *verification_tools, *env_mcp_tools, *skill_rules]
            if tools:
                cmd.extend(["--allowedTools", *tools])
        return cmd

    @staticmethod
    def mcp_config_path(invocation: ExecutionInvocation) -> Path:
        return invocation.artifact_dir / "claude-mcp-config.json"

    @classmethod
    def write_mcp_config(cls, invocation: ExecutionInvocation) -> Path:
        """Write this run's `--mcp-config` JSON into the artifact directory (never the worktree)."""
        assert invocation.env_mcp is not None
        path = cls.mcp_config_path(invocation)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(invocation.env_mcp.claude_mcp_config(), ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    async def _launch(self, invocation: ExecutionInvocation, prompt: str) -> ExecutionHandle:
        previous_summary = summary_mtime(invocation.output_summary_path)
        if invocation.permission_level in (EDIT, EDIT_NET):
            if self._sandbox_missing is None:
                await self._check_sandbox(shutil.which(self.claude_bin))
            if self._confined(invocation):
                # What a killed run left behind, if this Worker died with it.
                await asyncio.to_thread(remove_placeholders, invocation.worktree_path)
                if not invocation.resume_session_id:
                    prompt += SANDBOX_NOTE
        with executor_launch("Claude Code"):
            managed = await spawn_managed_process(
                self.build_command(invocation), cwd=invocation.worktree_path,
                env=self._launch_env(invocation), stdin_pipe=True,
            )
        try:
            assert managed.proc.stdin is not None
            with suppress(BrokenPipeError, ConnectionResetError):
                # Read-only runs have no Write tool: the summary comes back as the final message (B80).
                managed.proc.stdin.write(with_summary_instructions(invocation, prompt).encode("utf-8"))
                await managed.proc.stdin.drain()
            managed.proc.stdin.close()
        except BaseException:
            await managed.reap()
            raise
        self.current_load += 1
        return ExecutionHandle(
            execution_id=f"claude-{uuid.uuid4().hex[:8]}",
            agent_id=self.agent_id,
            invocation=invocation,
            backend_ref={
                "managed": managed, "session_id": invocation.resume_session_id,
                "summary_mtime": previous_summary, "tool_names": {},
                # None: a resume whose earlier cost this Worker never saw (e.g. after a restart).
                "cost_baseline": (
                    self._session_costs.get(invocation.resume_session_id) if invocation.resume_session_id else 0.0
                ),
            },
        )

    async def start(self, invocation: ExecutionInvocation) -> ExecutionHandle:
        if invocation.followup_prompt:
            return await self._followup(invocation, invocation.resume_session_id, invocation.followup_prompt)
        return await self._launch(invocation, invocation.prompt_file.read_text(encoding="utf-8"))

    async def _followup(
        self, invocation: ExecutionInvocation, session_id: str, feedback: str,
    ) -> ExecutionHandle:
        updated = replace(invocation, resume_session_id=session_id, followup_prompt=feedback)
        if session_id:
            prompt = f"Continue the task in `{invocation.worktree_path}`.\n\n{feedback}"
            if not is_read_only(invocation):
                prompt += f"\n\nOverwrite the structured summary JSON at `{invocation.output_summary_path}`."
        else:
            prompt = fresh_followup_prompt(invocation, feedback)
        return await self._launch(updated, prompt)

    async def send_followup(self, handle: ExecutionHandle, feedback_prompt: str) -> ExecutionHandle:
        session_id = handle.backend_ref.get("session_id") or ""
        return await self._followup(handle.invocation, session_id, feedback_prompt)

    def observe_rate_limit(self, event: dict[str, Any]) -> None:
        """Keep the newest quota from a stream-json `rate_limit_event` (task runs and managed Brain turns)."""
        windows = _quota_windows(event.get("rate_limit_info"))
        if not windows:
            return
        timestamp = event.get("timestamp")
        observed = normalize_utc(timestamp) if isinstance(timestamp, str) else _epoch_utc(timestamp)
        observed_at = datetime.fromisoformat(observed) if observed else datetime.now(timezone.utc)
        if self._stream_quota is None or observed_at >= self._stream_quota[1]:
            self._stream_quota = windows, observed_at
            if self._quota_cache_path is not None:
                self._save_quota_cache(self._quota_cache_path, windows, observed_at)

    async def stream_events(self, handle: ExecutionHandle) -> AsyncIterator[ExecutionEvent]:
        state = handle.backend_ref
        managed: ManagedProcess = state["managed"]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + handle.invocation.timeout_sec
        try:
            yield ExecutionEvent(kind="started", message=f"Claude Code started ({handle.invocation.task_id})")
            assert managed.proc.stdout is not None
            while raw_line := await asyncio.wait_for(managed.proc.stdout.readline(), timeout=deadline - loop.time()):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    state["last_diagnostic"] = line[:1500]
                    diagnostics = state.setdefault("startup_diagnostics", [])
                    if not state.get("work_started") and len(diagnostics) < 30:
                        diagnostics.append(line[:1500])
                    environment_reason = cli_environment_reason("Claude Code", line)
                    if environment_reason:
                        state["environment_reason"] = environment_reason
                    note_quota_exhaustion(state, line)
                    yield ExecutionEvent(kind="progress", message=environment_reason or line[:240])
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "system" and event.get("subtype") == "init":
                    for field in ("session_id", "model"):
                        if isinstance(event.get(field), str) and event[field]:
                            state[field] = event[field]
                elif kind in ("assistant", "user"):
                    if kind == "assistant" and event.get("error"):
                        message = event.get("message")
                        content = message.get("content") if isinstance(message, dict) else None
                        if isinstance(content, list):
                            diagnostics = state.setdefault("startup_diagnostics", [])
                            for block in content:
                                if isinstance(block, dict) and block.get("type") == "text" and len(diagnostics) < 30:
                                    diagnostics.append(str(block.get("text") or "")[:1500])
                    elif kind == "assistant":
                        state["work_started"] = True
                    for progress in _message_events(event, state):
                        if kind == "user":
                            state["work_started"] = True  # _message_events emits user progress only for tool results.
                        yield progress
                elif kind == "rate_limit_event":
                    self.observe_rate_limit(event)
                elif kind == "result":
                    state["result"] = event
                    state["usage"] = self._round_usage(state, event)
            rc = await asyncio.wait_for(managed.proc.wait(), timeout=deadline - loop.time())
            if not handle.cancelled:
                capture_message_summary(handle, str((state.get("result") or {}).get("result") or ""))
            yield self._terminal_event(handle, rc)
        except asyncio.TimeoutError:
            if handle.cancelled:
                yield self._terminal_event(handle, managed.proc.returncode)
            else:
                await managed.terminate_tree()
                state["status"] = "TIMED_OUT"
                state["terminal_message"] = "Claude Code timed out"
                yield ExecutionEvent(kind="failed", message=state["terminal_message"], stage="TIMED_OUT")
        finally:
            await managed.reap()
            self.current_load -= 1
            if self._confined(handle.invocation):
                await asyncio.to_thread(remove_placeholders, handle.invocation.worktree_path)

    def _round_usage(self, state: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        """F32: tokens are this process's own, but `--resume` restores the session's earlier cost into
        total_cost_usd (checked 2026-12-07), so a resumed round reports only the cost added since."""
        usage = claude_result_usage(result)
        cost = float(usage.pop("cost_usd", 0.0))
        baseline = state.get("cost_baseline")
        if baseline is not None and cost - baseline > 0:
            usage["cost_usd"] = round(cost - baseline, 6)
        session = str(state.get("session_id") or result.get("session_id") or "")
        if session and cost > 0:
            self._session_costs[session] = cost
        return usage

    @staticmethod
    def _terminal_event(handle: ExecutionHandle, returncode: int | None) -> ExecutionEvent:
        state = handle.backend_ref
        result = state.get("result", {})
        if handle.cancelled:
            status, kind, message = "CANCELLED", "cancelled", "Claude Code execution cancelled"
        elif returncode == 0 and result.get("subtype") == "success" and not result.get("is_error"):
            status, kind, message = "SUCCESS", "finished", "Claude Code finished"
        else:
            errors = result.get("errors")
            detail = " ".join(error for error in errors if isinstance(error, str)) if isinstance(errors, list) else ""
            result_error = result.get("is_error") or (result and result.get("subtype") != "success")
            diagnostic = (result.get("result") or detail) if result_error else None
            diagnostic = diagnostic or state.get("last_diagnostic")
            if not diagnostic:
                diagnostic = f"Claude Code exited with code {returncode}"
                if not result:
                    diagnostic += " without a result"
                elif result_error:
                    diagnostic += f" ({result.get('subtype') or 'result error'})"
            diagnostic = str(diagnostic)
            note_quota_exhaustion(state, diagnostic)
            reason = cli_environment_reason("Claude Code", diagnostic) or state.get("environment_reason")
            if not state.get("work_started") and not has_fresh_result(handle):
                failure = startup_environment_failure(
                    "Claude Code", "\n".join([diagnostic, *state.get("startup_diagnostics", [])]), returncode,
                )
                if failure:
                    state["environment_failure"] = failure
                    reason = failure["detail"]
            status = "FAILED_ENVIRONMENT" if reason else "FAILED_EXECUTOR"
            kind, message = "failed", reason or diagnostic
        state["status"] = status
        state["terminal_message"] = message[:1500]
        return ExecutionEvent(kind=kind, message=message[:240], stage=status if kind != "finished" else "VERIFYING")

    async def cancel(self, handle: ExecutionHandle, reason: str) -> None:
        handle.cancelled = True
        await handle.backend_ref["managed"].terminate_tree()

    async def collect_summary(self, handle: ExecutionHandle) -> ExecutorOutputSummary:
        state = handle.backend_ref
        metadata = {
            "session_id": state["session_id"], "model": state.get("model", ""),
            "reasoning_effort": self.effort_for(handle.invocation),
        }
        if handle.cancelled:
            return ExecutorOutputSummary(executor_status="CANCELLED", summary="Cancelled", **metadata)
        status = state.get("status", "FAILED_EXECUTOR")
        if status != "SUCCESS":
            return ExecutorOutputSummary(
                executor_status=status, summary=state.get("terminal_message", "Claude Code did not finish"), **metadata,
            )
        path = handle.invocation.output_summary_path
        mtime = summary_mtime(path)
        final_message = str((state.get("result") or {}).get("result") or state.get("last_message") or "")
        if mtime is not None and mtime != state["summary_mtime"]:
            structured = read_summary_file(path)
            if structured is not None and isinstance(structured.get("summary"), str):
                output = ExecutorOutputSummary(
                    executor_status=structured.get("executor_status", status),
                    summary=structured["summary"],
                    review_findings=structured.get("review_findings", []),
                    blockers=structured.get("blockers", []),
                    notes_for_orchestrator=structured.get("notes_for_orchestrator", ""),
                    needs_permission=permission_request(structured),
                    **metadata,
                )
                return finalize_file_summary(output, final_message)
        output = output_summary_from_message(final_message, **metadata)
        if output is not None:
            return output
        summary = final_message or "Claude Code finished"
        return ExecutorOutputSummary(executor_status=status, summary=summary[:1500], **metadata)
