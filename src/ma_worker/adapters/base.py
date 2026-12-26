"""Unified Runner abstraction interface decoupling Worker Daemon from Codex/AGY/Custom CLIs."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

from ma_core.permission_levels import EDIT, EDIT_NET, FULL, READ, rank
from ma_core.usage import USAGE_INT_KEYS, add_usage  # noqa: F401  (re-exported for adapters)
from ma_git.worktree_manager import TASK_TMP_DIR
from ma_worker.adapters.account import ExecutorAccount, account_result
from ma_worker.env_lock import ENV_LOCK_CONTEXT_VAR, MAX_COMMAND_SEC, MAX_WAIT_SEC
from ma_worker.env_transfer import ENV_WORKTREE_VAR
from ma_worker.harness import prepend_worker_python
from ma_worker.project_prepare import CACHE_ENV


logger = logging.getLogger(__name__)


class ExecutorEnvironmentError(RuntimeError):
    """The executor could not run because its local or provider environment failed."""


@contextmanager
def executor_launch(executor_name: str) -> Iterator[None]:
    """Summarize OS process-launch failures without exposing command lines or paths."""
    try:
        yield
    except OSError as exc:
        raise ExecutorEnvironmentError(f"{executor_name} process could not start. Check the binary and permissions.") from exc


CLI_AUTH_FAILURE = re.compile(
    r"\b(?:not logged in|logged out|log[ -]?in (?:required|first)|auth(?:entication)? (?:required|failed|expired)|"
    r"(?:access |refresh )?token (?:has )?expired|"
    r"(?:please|must|need to)\s+(?:log[ -]?in|sign[ -]?in)|"
    r"(?:run|use)\s+[`'\"]?(?:codex|agy) (?:login|auth login))\b|"
    r"\b(?:HTTP(?:/[\d.]+)?(?: error)?|status(?: code)?|response)[:= ]+"
    r"(?:client error \(?\s*)?(?:401|403)\b|\b(?:401 Unauthorized|403 Forbidden)\b",
    re.IGNORECASE,
)
CLI_CONNECTIVITY_FAILURE = re.compile(
    r"\b(?:DNS (?:error|failure|(?:lookup|resolution|query) (?:failed|timed out))|"
    r"ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ENETUNREACH|ETIMEDOUT|"
    r"getaddrinfo|name or service not known|temporary failure in name resolution|"
    r"no such host|(?:could not|unable to) resolve host|network (?:is )?unreachable|"
    r"connection (?:attempt )?(?:refused|reset|timed out|timeout)|"
    r"(?:connect|request) (?:timed out|timeout)|operation timed out|failed to connect)\b",
    re.IGNORECASE,
)


CLI_QUOTA_EXHAUSTED = re.compile(
    r"\b(?:usage limit|(?:rate|quota) limit (?:reached|exceeded)|quota (?:exceeded|exhausted)|"
    r"RESOURCE_EXHAUSTED|insufficient_quota|429 Too Many Requests|out of credits)\b",
    re.IGNORECASE,
)
# A provider's answer (402, DeepSeek's words) on an empty account. `ma_broker/scheduling/balance.py` looks for ours below.
CLI_NO_BALANCE = re.compile(r"\b402\b.{0,200}\binsufficient[ _]balance\b", re.IGNORECASE)
_RESET_AT = re.compile(
    r"try again (?:at|after)\s+(?:(?P<date>[A-Z][a-z]{2,8}\.? \d{1,2}(?:st|nd|rd|th)?,? \d{4}),?\s+)?"
    r"(?P<time>\d{1,2}:\d{2})\s*(?P<ampm>[AP]\.?M\.?)?",
    re.IGNORECASE,
)
_RESET_IN = re.compile(
    r"try again in\s+(?:(?P<h>\d+)\s*(?:hours?|hrs?|h)\b)?[\s,and]*(?:(?P<m>\d+)\s*(?:minutes?|mins?|m)\b)?",
    re.IGNORECASE,
)


def quota_reset_at(diagnostic: str, now: datetime | None = None) -> str | None:
    """UTC time a provider says its usage limit lifts ("try again at 2:56 PM" / "in 3 hours"), if it says so.

    Clock times without a date are the Worker's local time, today or (if already past) tomorrow.
    """
    now = now if now is not None and now.tzinfo else (now or datetime.now()).astimezone()
    if match := _RESET_IN.search(diagnostic):
        hours, minutes = int(match["h"] or 0), int(match["m"] or 0)
        if hours or minutes:
            return _utc_iso(now + timedelta(hours=hours, minutes=minutes))
    if match := _RESET_AT.search(diagnostic):
        hour, minute = (int(part) for part in match["time"].split(":"))
        ampm = (match["ampm"] or "").replace(".", "").upper()
        if ampm:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if ampm == "PM" else 0)
        if hour > 23 or minute > 59:
            return None
        if match["date"]:
            raw = re.sub(r"(\d)(?:st|nd|rd|th)", r"\1", match["date"].replace(".", "").replace(",", ""))
            for fmt in ("%b %d %Y", "%B %d %Y"):
                try:
                    day = datetime.strptime(raw, fmt).date()
                    break
                except ValueError:
                    continue
            else:
                return None
            return _utc_iso(datetime.combine(day, time(hour, minute), tzinfo=now.tzinfo))
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return _utc_iso(at if at > now else at + timedelta(days=1))
    return None


def _utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def note_quota_exhaustion(backend_ref: dict, diagnostic: str) -> None:
    """Remember that a run stopped on a provider usage limit, and when the provider said it lifts."""
    if CLI_QUOTA_EXHAUSTED.search(diagnostic):
        backend_ref["quota_exhausted"] = True
        reset = quota_reset_at(diagnostic)
        if reset:
            backend_ref["retry_not_before"] = reset


def _no_balance(executor_name: str) -> str:
    return f"{executor_name}: its account has no balance left. Top it up at its provider."


def cli_environment_reason(executor_name: str, diagnostic: str) -> str | None:
    if CLI_NO_BALANCE.search(diagnostic):
        return _no_balance(executor_name)
    if CLI_QUOTA_EXHAUSTED.search(diagnostic):
        reset = quota_reset_at(diagnostic)
        return f"{executor_name} usage limit reached" + (f"; resets at {reset}." if reset else ".")
    if CLI_AUTH_FAILURE.search(diagnostic):
        return f"{executor_name} authentication failed. Check CLI login credentials."
    if CLI_CONNECTIVITY_FAILURE.search(diagnostic):
        return f"{executor_name} could not reach its service. Check network connectivity."
    return None


_STARTUP_MODEL_ERRORS = {
    "Codex": re.compile(
        r"^(?:unsupported model|unknown model)\b|"
        r"^(?:the )?model [^\r\n]{1,128}? is not supported\b|"
        r"^the ['\"][^'\"]{1,128}['\"] model is not supported\b", re.IGNORECASE,
    ),
    "Claude Code": re.compile(r"^invalid model\b|^there['’]s an issue with the selected model\b", re.IGNORECASE),
}
_STARTUP_LOGIN_ERRORS = {
    "Codex": re.compile(r"^(?:not logged in|auth(?:entication)? required|login required)\b", re.IGNORECASE),
    "Claude Code": re.compile(r"^not logged in\b", re.IGNORECASE),
    "AGY CLI": re.compile(r"^(?:you are |user is )?not signed in\b", re.IGNORECASE),
}
_CODEX_PYTHON_ERROR = re.compile(r"^(?:No Python at\s+\S|sandbox Python launcher exited 103\b)", re.IGNORECASE)
_CODEX_BAD_REQUEST = re.compile(r"^unexpected status 400 Bad Request:\s*(?=\{)", re.IGNORECASE)


def startup_environment_failure(executor: str, diagnostic: str, exit_code: int | None) -> dict[str, Any] | None:
    """Identify explicit CLI setup failures. Call only on diagnostic output before executor work."""
    if exit_code in (None, 0):
        return None
    model_error = _STARTUP_MODEL_ERRORS.get(executor)
    login_error = _STARTUP_LOGIN_ERRORS.get(executor)
    for line in diagnostic.splitlines():
        line = re.sub(r"^(?:error|fatal):\s*", "", line.strip(), flags=re.IGNORECASE)
        if executor == "Codex" and (wrapper := _CODEX_BAD_REQUEST.match(line)):
            try:
                body, _ = json.JSONDecoder().raw_decode(line[wrapper.end():])
            except ValueError:
                continue
            line = str(body.get("detail") or "") if isinstance(body, dict) else ""
        if executor == "Codex" and exit_code == 103 and _CODEX_PYTHON_ERROR.match(line):
            category, detail = "executor_config", "Codex could not start the sandbox Python interpreter."
        elif model_error and model_error.search(line):
            category, detail = "executor_config", f"{executor} rejected the configured model."
        elif login_error and login_error.match(line):
            category, detail = "login", f"{executor} requires CLI login."
        elif CLI_NO_BALANCE.search(line):
            category, detail = "executor_config", _no_balance(executor)
        else:
            continue
        return {"deterministic": True, "category": category, "detail": detail}
    return None


def summary_mtime(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def read_summary_file(path: Path) -> dict[str, Any] | None:
    """Read a UTF-8 executor summary, allowing a leading BOM."""
    try:
        if not path.is_file():
            return None
        summary = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        logger.warning("Ignoring executor summary file (%s)", type(exc).__name__)
        return None
    if not isinstance(summary, dict):
        logger.warning("Ignoring executor summary file (expected a JSON object)")
        return None
    return summary


def has_fresh_result(handle: ExecutionHandle) -> bool:
    path = handle.invocation.output_summary_path
    modified = summary_mtime(path)
    if modified is None or modified == handle.backend_ref.get("summary_mtime"):
        return False
    summary = read_summary_file(path)
    return (
        summary is not None
        and summary.get("executor_status", "SUCCESS") in ("SUCCESS", "BLOCKED_NEEDS_DECISION")
        and isinstance(summary.get("summary"), str)
        and bool(summary["summary"].strip())
    )


# What an agent whose tools and commands the Worker cannot confine (ACP, custom CLI) does not hold at each level.
UNCONFINED_GAPS = {READ: ["write"], EDIT: ["write", "network"], EDIT_NET: ["write"], FULL: []}


@dataclass
class WorkerCapabilityProfile:
    agent_id: str
    executor_type: str  # "codex" | "agy" | "mock" | "custom"
    adapter_mode: str  # "cli_exec" | "mcp_server" | "python_sdk" | "mock"
    health: str  # "READY" | "DEGRADED" | "OFFLINE"
    capabilities: list[str]
    max_concurrency: int = 1
    current_load: int = 0
    model_hint: str = ""
    reasoning_effort: str = ""
    available_models: list[str] = field(default_factory=list)
    strengths_hint: str = ""
    health_detail: str = ""
    supported_sandboxes: list[str] = field(default_factory=lambda: ["workspace-write", "read-only"])
    cli_version: str = ""
    models_exhaustive: bool = True
    # The model the executor uses when none is configured, and why its model list could not be read (ACP).
    default_model: str = ""
    models_detail: str = ""
    effort_levels: list[str] | None = None  # what the configured model offers, when the agent says so (ACP)
    # Per permission level, the limits this executor cannot hold on this machine; None is sent as nothing.
    permission_gaps: dict[str, list[str]] | None = None

    def to_registration_dict(self) -> dict[str, Any]:
        optional = {key: value for key, value in (
            ("default_model", self.default_model[:200]), ("models_detail", self.models_detail[:160]),
        ) if value}
        if self.effort_levels is not None:
            optional["effort_levels"] = [level[:32] for level in self.effort_levels[:20]]
        if self.permission_gaps is not None:
            optional["permission_gaps"] = {level: list(gaps) for level, gaps in self.permission_gaps.items()}
        return {
            "agent_id": self.agent_id,
            "executor_type": self.executor_type,
            "adapter_mode": self.adapter_mode,
            "model_hint": self.model_hint,
            "reasoning_effort": self.reasoning_effort,
            "available_models": list(self.available_models),
            "models_exhaustive": self.models_exhaustive,
            "cli_version": self.cli_version,
            "health": self.health,
            "health_detail": self.health_detail,
            "capabilities": self.capabilities,
            "strengths_hint": self.strengths_hint,
            "max_concurrency": self.max_concurrency,
            "current_load": self.current_load,
            "supported_sandboxes": self.supported_sandboxes,
            **optional,
        }


# The secrets of this computer's own server, for an executor that works for another computer.
LOCAL_SECRET_VARS = frozenset({"MA_WORKER_TOKEN", "MA_HMAC_SECRET", "MA_DASHBOARD_TOKEN"})

ENV_MCP_NAME = "ma-env"
ENV_MCP_NO_PROXY = "127.0.0.1,localhost,100.64.0.0/10"
# The longest `ma-env` call: the Env lock's longest wait, the longest command, and room for the round trips.
ENV_MCP_TOOL_TIMEOUT_SEC = MAX_WAIT_SEC + MAX_COMMAND_SEC + 60


@dataclass(frozen=True)
class EnvMcpServer:
    """How to launch the Worker-local `ma-env` MCP server. Built once (`env_mcp_server`) and rendered per CLI.

    B63: it travels with each task whose agent holds an Env, as per-run CLI options, instead of being written into
    the user's global CLI configuration.
    """

    command: str
    args: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = (("NO_PROXY", ENV_MCP_NO_PROXY),)
    name: str = ENV_MCP_NAME

    def codex_overrides(self) -> list[str]:
        """`-c key=value` pairs for `codex exec`, with values encoded as TOML."""

        def toml_value(value: str | list[str]) -> str:
            # JSON's ASCII mode can emit surrogate pairs, which TOML rejects. TOML also requires DEL to be escaped.
            return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")

        prefix = f"mcp_servers.{self.name}"
        env_table = "{" + ", ".join(f"{toml_value(k)} = {toml_value(v)}" for k, v in self.env) + "}"
        values = [
            f"command={toml_value(self.command)}",
            f"args={toml_value(list(self.args))}",
            f"env={env_table}",
            f"env_vars={toml_value(['MA_AGENT_ID', 'PATH', 'HOME', 'USER'])}",
            'default_tools_approval_mode="approve"',
            # A call may wait for the Env lock, then run a long command or transfer (they stop themselves before this).
            f"tool_timeout_sec={ENV_MCP_TOOL_TIMEOUT_SEC}",
        ]
        out: list[str] = []
        for value in values:
            out.extend(["-c", f"{prefix}.{value}"])
        return out

    def claude_mcp_config(self) -> dict[str, Any]:
        """The `--mcp-config` JSON document for Claude Code."""
        return {
            "mcpServers": {
                self.name: {"type": "stdio", "command": self.command, "args": list(self.args), "env": dict(self.env)},
            }
        }

    def cli_add_args(self) -> list[str]:
        """`<cli> mcp add` arguments for CLIs that only have a global MCP registry (AGY)."""
        env_flags = [part for k, v in self.env for part in ("--env", f"{k}={v}")]
        return [*env_flags, self.name, "--", self.command, *self.args]


def env_mcp_server(
    policy_path: Path | str, *, agent_id: str = "", worktree: Path | str | None = None, python: str | None = None,
    lock_context: Path | str | None = None,
) -> EnvMcpServer:
    """The single place that assembles the `ma-env` launch command (shared by every adapter and diagnostic).

    `worktree` (per-task launches only) is the one directory the F62 transfer tools may read and write locally.
    """
    args = ["-m", "ma_worker.env_mcp", "--policy-file", str(policy_path)]
    if agent_id:
        args.extend(["--agent-id", agent_id])
    if worktree:
        args.extend(["--worktree", str(worktree)])
    if lock_context:
        args.extend(["--lock-context", str(lock_context)])
    return EnvMcpServer(command=python or sys.executable, args=tuple(args))


@dataclass
class ExecutionInvocation:
    task_id: str
    attempt_no: int
    lease_id: str
    worktree_path: Path
    prompt_file: Path
    output_summary_path: Path
    artifact_dir: Path
    sandbox_mode: str = "workspace-write"
    timeout_sec: int = 1200
    title: str = ""
    resume_session_id: str = ""
    followup_prompt: str = ""
    task_spec: dict[str, Any] = field(default_factory=dict)
    # Set only when the task's agent holds at least one Env on this Worker (B63).
    env_mcp: EnvMcpServer | None = None
    # Env lock: the task's lock context file (`ma_worker/env_lock.py`), also exported as MA_ENV_LOCK_CONTEXT for CLIs
    # whose `ma-env` is registered globally.
    env_lock_context: Path | None = None
    # F59: the project's prepared environment (cache variables, and its python once it exists), as the Harness uses.
    project_env: dict[str, str] = field(default_factory=dict)
    project_python: str = ""
    # F72: this task's own effort, when the Broker sent one. It travels with the invocation, since one
    # adapter runs several tasks at once; empty means the adapter's own (`effort_for`).
    reasoning_effort: str = ""
    # The permission level the Broker resolved for this task (ma_core/permission_levels.py). Empty from an older Broker
    # and for a managed Brain turn: `sandbox_mode` alone decides then, as before the levels.
    permission_level: str = ""
    # F90: the directory of the skills this run is given (`ma_worker/skills.py`); None when there are none.
    skills_dir: Path | None = None

    def __post_init__(self) -> None:
        if not self.permission_level:
            return
        rank(self.permission_level)  # an unknown level never runs
        if self.sandbox_mode == "read-only":  # the lower of the two holds
            self.permission_level = READ
        elif self.permission_level == READ:
            self.sandbox_mode = "read-only"


def writable_dirs(invocation: ExecutionInvocation) -> list[str]:
    """What a sandboxed run may write beside its worktree: the report directory and, with network, the project's
    prepared environment, where an install puts its packages."""
    dirs = [str(invocation.output_summary_path.parent)] if invocation.output_summary_path else []
    if invocation.permission_level == EDIT_NET and invocation.project_env.get(CACHE_ENV):
        dirs.append(invocation.project_env[CACHE_ENV])
    return dirs


def git_common_dir(worktree: Path) -> Path | None:
    """The repository directory a linked worktree keeps its git data in; None when `.git` is inside the workspace."""
    try:
        pointer = (worktree / ".git").read_text(encoding="utf-8").strip()
        if not pointer.startswith("gitdir:"):
            return None
        git_dir = (worktree / pointer.removeprefix("gitdir:").strip()).resolve()
        common = (git_dir / (git_dir / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except (OSError, UnicodeDecodeError):
        return None
    # The agent can write the `.git` file: only a repository counts, whatever it points to.
    return common if (common / "HEAD").is_file() and (common / "objects").is_dir() else None


def package_cache_env(invocation: ExecutionInvocation | None) -> dict[str, str]:
    """Package caches a sandboxed run can write: npm and uv fail on the user's own, which are read-only there."""
    if invocation is None or invocation.permission_level not in (EDIT, EDIT_NET):
        return {}
    project = invocation.project_env.get(CACHE_ENV) if invocation.permission_level == EDIT_NET else None
    root = Path(project) if project else invocation.worktree_path.resolve() / TASK_TMP_DIR
    return {
        name: str(root / "packages" / tool)
        for name, tool in (("npm_config_cache", "npm"), ("UV_CACHE_DIR", "uv"), ("PIP_CACHE_DIR", "pip"))
    }


def fresh_followup_prompt(invocation: "ExecutionInvocation", feedback: str) -> str:
    """Prompt for a fix round that cannot resume the round-1 session: the full task, then the feedback.

    A fresh executor session knows nothing, so sending it only the feedback loses the task itself.
    """
    original = invocation.prompt_file.read_text(encoding="utf-8") if invocation.prompt_file.is_file() else ""
    return (
        f"{original}\n\n---\n## Fix Round (Priority)\n"
        "This round continues the task above in a new session. Check the worktree (`git status`, `git diff`) for "
        "the changes already made, then address the feedback below.\n\n"
        f"{feedback}\n"
    )


# B80: a read-only run cannot write the summary file in the artifact directory (outside the worktree). Headless CLIs
# reject such a write instead of asking (Codex: `Rejected("approval request failed")`; AGY: auto-denied; Claude: no
# Write tool). The executor returns the summary as its final message instead and the Worker saves it to the file.
READ_ONLY_SUMMARY_NOTE = (
    "\n\n---\n## Exit Summary (read-only run)\n"
    "This run is read-only and cannot write outside the worktree, so do NOT write the Output Summary JSON file: "
    "the write would be rejected. Instead make your final message only the summary JSON object (same fields as "
    "the exit summary format), with no other text. The Worker saves it to the summary path for you.\n"
)


def is_read_only(invocation: "ExecutionInvocation") -> bool:
    return invocation.sandbox_mode == "read-only"


def with_summary_instructions(invocation: "ExecutionInvocation", prompt: str) -> str:
    """The prompt as sent: read-only runs are told to return the summary as their final message (B80)."""
    return prompt + READ_ONLY_SUMMARY_NOTE if is_read_only(invocation) else prompt


def summary_from_message(text: str) -> dict[str, Any] | None:
    """The summary JSON object in an executor's final message: the whole message, a fenced block, or the last
    embedded object that has a string `summary`."""
    text = (text or "").strip()
    if not text:
        return None
    candidates = [text, *reversed(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S))]
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("summary"), str):
            return value
    decoder = json.JSONDecoder()
    found = None
    for start in (m.start() for m in re.finditer(r"\{", text)):
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("summary"), str):
            found = value
    return found


def capture_message_summary(handle: "ExecutionHandle", final_message: str) -> bool:
    """For a read-only run, save the summary JSON from the executor's final message to the summary path, unless the
    executor already wrote a fresh one (e.g. through the callback MCP tool). The Worker writes it, not the executor."""
    invocation = handle.invocation
    if not is_read_only(invocation) or not invocation.output_summary_path:
        return False
    if summary_mtime(invocation.output_summary_path) not in (None, (handle.backend_ref or {}).get("summary_mtime")):
        return False
    summary = summary_from_message(final_message)
    if summary is None:
        return False
    try:
        invocation.output_summary_path.parent.mkdir(parents=True, exist_ok=True)
        invocation.output_summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return False
    return True


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0


@dataclass
class ExecutionEvent:
    kind: str  # "started" | "progress" | "finished" | "failed" | "cancelled"
    message: str
    stage: str = "EXECUTING_AGENT"
    metrics: dict[str, int] = field(default_factory=dict)


@dataclass
class ExecutionHandle:
    execution_id: str
    agent_id: str
    invocation: ExecutionInvocation
    backend_ref: Any = None
    cancelled: bool = False


@dataclass
class ExecutorOutputSummary:
    executor_status: str  # "SUCCESS" | "FAILED_EXECUTOR" | "FAILED_ENVIRONMENT" | "TIMED_OUT" | "BLOCKED_NEEDS_DECISION" | "CANCELLED"
    summary: str
    review_findings: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    notes_for_orchestrator: str = ""
    produced_artifacts: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, int] = field(default_factory=dict)
    session_id: str = ""
    model: str = ""
    reasoning_effort: str = ""
    needs_permission: dict[str, str] | None = None  # {"level", "reason"}: it stopped because it needs a higher level


def has_damaged_summary_text(text: str) -> bool:
    """Detect runs of replacement question marks covering at least 15% of non-space characters."""
    return "???" in text and text.count("?") * 100 >= 15 * sum(not char.isspace() for char in text)


def permission_request(raw: dict[str, Any]) -> dict[str, str] | None:
    """The higher level an executor's summary says it needs (`needs_permission`), with its reason; None for anything
    that names no such level."""
    asked = raw.get("needs_permission")
    if not isinstance(asked, dict) or asked.get("level") not in (EDIT, EDIT_NET, FULL):
        return None
    texts = [text.strip() for text in (asked.get("reason"), raw.get("summary")) if isinstance(text, str)]
    return {"level": asked["level"], "reason": next(filter(None, texts), "")[:300]}


def output_summary_from_message(text: str, **metadata: str) -> ExecutorOutputSummary | None:
    """Use an executor's structured final message when its summary file is unavailable."""
    raw = summary_from_message(text)
    if raw is None:
        return None
    return ExecutorOutputSummary(
        executor_status=raw.get("executor_status", "SUCCESS"),
        summary=raw["summary"][:1500],
        review_findings=raw.get("review_findings", []),
        blockers=raw.get("blockers", []),
        notes_for_orchestrator=raw.get("notes_for_orchestrator", ""),
        produced_artifacts=raw.get("produced_artifacts", []),
        needs_permission=permission_request(raw),
        **metadata,
    )


def finalize_file_summary(output: ExecutorOutputSummary, final_message: str = "") -> ExecutorOutputSummary:
    """Recover damaged summary text when a final message is available and flag damaged blockers."""
    replaced = bool(final_message.strip()) and has_damaged_summary_text(output.summary)
    damaged_blockers = isinstance(output.blockers, list) and any(
        isinstance(blocker, str) and has_damaged_summary_text(blocker) for blocker in output.blockers
    )
    note = ""
    if replaced:
        output.summary = final_message
        note = "The summary file lost non-ASCII text and the executor's final message was used"
        if damaged_blockers:
            note += ", with damaged blockers kept as written"
    elif damaged_blockers:
        note = "The summary file lost non-ASCII text in its blockers, which were kept as written"
    if note:
        output.notes_for_orchestrator = f"{output.notes_for_orchestrator or ''} {note}.".strip()
    output.summary = output.summary[:1500]
    return output


class ExecutorAdapter(ABC):
    """Unified Runner interface for all local agent execution backends."""

    executor_type: str

    # The file this CLI reads its standing instructions from in its working directory (ma_core.instruction_files).
    # The Worker writes the canvas topology there; None sends it inside the task prompt instead.
    instruction_file: str | None = None
    # True when the CLI takes the `ma-env` MCP server per run (invocation.env_mcp); False means the Worker can only
    # register it in the CLI's global configuration (B63).
    per_task_env_mcp: bool = False
    # Works for another computer (`ma_worker/joined_worker.py`): must not reach the `ma-env` and `ma-broker` tools that
    # are registered here for this computer's own projects.
    guest: bool = False
    refused: str = ""  # why this executor takes no work here

    def __init__(self, agent_id: str, max_concurrency: int = 1) -> None:
        self.agent_id = agent_id
        self.max_concurrency = max_concurrency
        self.current_load = 0
        self.model_hint = ""
        self.reasoning_effort = ""

    def effort_for(self, invocation: ExecutionInvocation) -> str:
        return invocation.reasoning_effort or self.reasoning_effort

    def own_env(self) -> dict[str, str]:
        hidden = LOCAL_SECRET_VARS if self.guest else ()
        return {**{name: value for name, value in os.environ.items() if name not in hidden}, "MA_AGENT_ID": self.agent_id}

    def _launch_env(self, invocation: ExecutionInvocation | None = None) -> dict[str, str]:
        env = prepend_worker_python(self.own_env())
        env.pop(ENV_LOCK_CONTEXT_VAR, None)
        env.pop(ENV_WORKTREE_VAR, None)
        if invocation is not None and invocation.env_lock_context is not None:  # the agent holds an Env
            env[ENV_LOCK_CONTEXT_VAR] = str(invocation.env_lock_context)
            env[ENV_WORKTREE_VAR] = str(invocation.worktree_path.resolve())
        if invocation is not None and invocation.project_env:
            env.update(invocation.project_env)
            if invocation.project_python:
                prepend_worker_python(env, interpreter=invocation.project_python)
        return env

    @abstractmethod
    async def probe(self) -> WorkerCapabilityProfile:
        """Probe backend health, login/binary readiness, and current load."""

    async def probe_account(self) -> ExecutorAccount:
        """Collect account metadata independently of backend health."""
        return account_result("adapter")

    def model_probe_due(self) -> bool:
        """Whether `probe_models` has a first run to do; the Worker checks this when it registers."""
        return False

    def keep_models_of(self, previous: ExecutorAdapter) -> None:
        """Take over what the adapter this one replaces had read about models, until `probe_models` reads it again."""

    async def probe_models(self) -> None:
        """Refresh what `probe()` reports about models, where that needs more than `probe()` itself does."""

    def prune_session_records(self, worktrees_dir: Path, max_age_sec: float) -> list[str]:
        """Remove expired session records for worktrees that no longer exist."""
        return []

    @abstractmethod
    async def start(self, invocation: ExecutionInvocation) -> ExecutionHandle:
        """Start an isolated execution inside invocation.worktree_path."""

    @abstractmethod
    async def stream_events(self, handle: ExecutionHandle) -> AsyncIterator[ExecutionEvent]:
        """Yield progress/completion events during execution."""

    @abstractmethod
    async def send_followup(self, handle: ExecutionHandle, feedback_prompt: str) -> ExecutionHandle:
        """Run an intra-attempt local fast-fix iteration with verification failure output."""

    @abstractmethod
    async def cancel(self, handle: ExecutionHandle, reason: str) -> None:
        """Force-terminate the spawned process tree on timeout or cancellation."""

    @abstractmethod
    async def collect_summary(self, handle: ExecutionHandle) -> ExecutorOutputSummary:
        """Read structured executor output summary (never replaces Harness checks)."""
