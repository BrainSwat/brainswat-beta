"""Local Worker Daemon: registration, SSE/poll claiming, Worktree lifecycle, Harness, fast-fix loop & reporting."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import platform
import random
import re
import shutil
import time
import traceback
import uuid
from asyncio import sleep
from collections.abc import Awaitable
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from ma_core.broker_tls import broker_tls
from ma_core.config import (
    WorkerConfig,
    default_local_root,
    protect_paired_credentials,
    save_paired_credentials,
    utc_now_iso,
)
from ma_core.instruction_files import cli_name, task_language_note
from ma_core.messages import english, msg
from ma_core.permission_levels import EDIT, EDIT_NET, FULL, READ, rank
from ma_core.schemas import validate_payload
from ma_core.security import redact_secrets, resolve_secret_ref, sign_hmac_headers
from ma_core.skills import Files
from ma_git.worktree_manager import HygieneResult
from ma_network.tailscale_doctor import TailscaleComplianceError, check_tailscale_health
from ma_worker import private_node
from ma_worker.adapters.account import ExecutorAccount, account_result
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.base import (
    add_usage,
    ExecutionHandle, ExecutionInvocation, ExecutorAdapter, ExecutorEnvironmentError, ExecutorOutputSummary,
    fresh_followup_prompt,
)
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.adapters.acp_adapter import AcpAdapter
from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
from ma_worker.adapters.dsh_adapter import DshAdapter
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.brain_provision import protect_brain_tokens
from ma_worker.cli_install import InstallSteps, add_vendor_dirs_to_path, run_cli_install
from ma_worker.diagnostics import INSTALL_PROGRESS_INTERVAL_SEC, DiagnosticResult, WorkerDiagnostics
from ma_worker.dir_import import (
    ImportRefused,
    export_to_node_directory,
    preview_import,
    push_import,
    sync_from_node_directory,
)
from ma_worker.discovery import (
    _host_os_name,
    discover_host_tools,
    discover_verification_programs,
    expire_cli_models,
    verification_programs_digest,
    worker_identity,
)
from ma_worker.env_mcp import _should_route_via_broker, env_out_of_reach
from ma_worker.env_probe import probe_node_env
from ma_worker.env_remote import RELAY_MAX_COMMAND_SEC
from ma_worker.env_transfer import SSH_ENV_TYPES
from ma_worker.harness import (
    VerificationHarness, VerificationRunOutcome, _preflight_issues, verification_env,
)
from ma_worker.progress import ExecutionProgress
from ma_worker.project_prepare import PrepareOutcome, ProjectSetup, prepare_commands, project_env, run_prepare
from ma_worker.self_upgrade import WorkerUpgrade
from ma_worker.skills import fetch_skills, lay_out, skill_cli
from ma_worker.slots import Slots
from ma_worker.turn_files import drop_old_files
from ma_worker.workspace_git import (
    GitWorkspace, PreparedWorktree, UnresolvedMergeError, worktree_retention_sec, write_instruction_file,
)


logger = logging.getLogger(__name__)


BROKER_LOG_INTERVAL_SEC = 60.0
REGISTER_RETRY_MAX_SEC = 60.0
WORK_END_SEC = 10.0  # how long a stopping Worker waits for the processes of its cancelled work to end
# The Broker's stream of signals: the first wait before it is opened again, and how long it may be silent (the Broker
# sends a keep-alive every 15 seconds).
SIGNAL_RETRY_SEC = 5.0
SIGNAL_SILENCE_SEC = 45.0
_MERGE_RESOLUTION_INSTRUCTION = (
    "Edit the conflicted files to remove every conflict marker; you do not need to run git add, "
    "the Worker stages resolved files."
)
_HTTP_URL = re.compile(r"https?://[^\s<>'\"]+", re.IGNORECASE)


def broker_origin(url: str) -> str:
    """Return the Broker address safe to display in logs."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if host and parts.scheme in ("http", "https"):
            port = parts.port
            if port is None:
                port = 443 if parts.scheme == "https" else 80
            if ":" in host:
                host = f"[{host}]"
            return f"{parts.scheme}://{host}:{port}"
    except ValueError:
        pass
    return "<invalid Broker URL>"


def broker_error_reason(exc: Exception, secrets: list[str]) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        message = f"HTTP {response.status_code} {response.reason_phrase}"
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("detail"), str):
            message += f" ({data['detail']})"
    else:
        message = str(exc)
    message = _HTTP_URL.sub(lambda match: broker_origin(match[0]), message)
    message = redact_secrets(message, secrets)
    for secret in secrets:
        if 0 < len(secret) < 6:
            message = re.sub(rf"(?<!\w){re.escape(secret)}(?!\w)", "[REDACTED_SECRET]", message)
    message = " ".join(message.split())
    error_type = type(exc).__name__
    return f"{error_type}: {message}" if message else error_type


class BrokerStartupError(RuntimeError):
    """Initial registration failed and retrying requires an operator change."""


@dataclass
class _BrokerFailure:
    reason: str
    logged_at: float
    suppressed: int = 0


_FINDING_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
# The executor guide each product gets in front of every task; other executors get the Codex one (F40).
ROLE_GUIDE_BY_EXECUTOR = {"agy": "AGY-WORKER-SKILL.md", "claude_code": "CLAUDE.md", "codex": "AGENTS.md", "dsh": "AGENTS.md"}
READ_ONLY_TASK_TYPES = frozenset({"REVIEW", "VERIFY", "RESEARCH"})
MAX_REPORT_DETAILS = 20_000


def _report_details(summary_file: Path, summary: str) -> str:
    """A read-only task's full report: its result is text, which the summary's limit cuts off. Empty when the
    executor wrote none and its summary fits."""
    try:
        raw = json.loads(summary_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    if not isinstance(raw, dict):
        return ""
    for text in (raw.get("details"), raw.get("summary")):
        if isinstance(text, str) and text.strip() and text.strip() != summary.strip():
            return text.strip()[:MAX_REPORT_DETAILS]
    return ""


# B79: summary prefix of the report a Worker sends when processing a claim raised. The Broker parses the
# bracketed signature (`ma_broker.scheduling.recovery.worker_exception_signature`) to stop re-dispatching a task
# that keeps failing the same way. Keep both sides in step.
WORKER_EXCEPTION_PREFIX = "Worker exception"
WORKER_EXCEPTION_SUMMARY_LIMIT = 300


def worker_exception_summary(exc: BaseException) -> str:
    """One line naming the exception type, where it was raised and its message, at most ~300 chars.

    Invariant 4: only a summary goes to the Broker. No traceback body and no source lines, just the innermost
    frame's file name and function, which also makes the signature stable across attempts (paths and attempt
    numbers in the message vary, the raise site does not).
    """
    frames = traceback.extract_tb(exc.__traceback__)
    where = f" at {Path(frames[-1].filename).name}:{frames[-1].name}" if frames else ""
    signature = f"{type(exc).__name__}{where}"[:120]
    message = " ".join(str(exc).split())
    text = f"{WORKER_EXCEPTION_PREFIX} [{signature}]: {message}" if message else f"{WORKER_EXCEPTION_PREFIX} [{signature}]"
    if len(text) > WORKER_EXCEPTION_SUMMARY_LIMIT:
        text = text[: WORKER_EXCEPTION_SUMMARY_LIMIT - 3] + "..."
    return text


def executor_role_guide(executor_type: str, task_type: str | None = None) -> str:
    """Static per product and task kind, so it stays a cacheable prompt prefix: the product's executor guide, plus
    the reviewer duties for read-only tasks."""
    parts = []
    for name in (ROLE_GUIDE_BY_EXECUTOR.get(executor_type, "AGENTS.md"),
                 "REVIEWER.md" if task_type in READ_ONLY_TASK_TYPES else None):
        path = TEMPLATES_DIR / name if name else None
        if path is not None and path.is_file():
            parts.append(path.read_text(encoding="utf-8").strip())
    return "\n\n".join(parts) + "\n" if parts else ""


# Lead-in of a verification fix round; the failing commands and their output tails follow it.
VERIFY_FIX_INTRO = (
    "Verification failed after you exited. Fix the root cause in the code; "
    "do not weaken, skip or delete tests. Before you finish, rerun what failed: from a test suite only the "
    "failing tests, not the whole suite. Every check runs again after you exit."
)


_LEVEL_LIMITS = {
    READ: "This run is read-only: look at whatever the task needs, and change no file.",
    EDIT: "This run may write only in its worktree and its artifact directory, and its commands have no network.",
    EDIT_NET: (
        "This run may write only in its worktree and its artifact directory. Its commands have network: use it for what "
        "the task needs, such as installing dependencies."
    ),
    FULL: (
        "This run is not confined: its commands reach the whole machine and the network. Outside the worktree, change "
        "only what the task names."
    ),
}
_LEVEL_STOP = """
Nobody can approve more while it runs: do not ask, and do not work around a limit.

- A check of your own that a limit stops is no reason to stop: finish the task and name the check in `blockers`. The
  Worker runs the verification commands itself, outside these limits.
- Give a tool that must write a cache or settings elsewhere a directory in `.ma-tmp/`. If git refuses a commit, leave
  the changes uncommitted: the Worker commits them.
- When the task itself cannot be done within the limits, stop there. Leave what you have done in the worktree, since the
  next attempt goes on from it, and write the exit summary with `"executor_status": "BLOCKED_NEEDS_DECISION"` and
  `"needs_permission": {"level": "%s", "reason": "<one sentence: what is missing, and for what>"}`. %s"""
_LEVEL_NEXT = {
    EDIT: (EDIT_NET, "Name the\n  lowest level that is enough: `edit_net` adds network, `full` also writing anywhere."),
    EDIT_NET: (FULL, "The level\n  `full` allows writing anywhere on this machine."),
}


def permission_note(level: str) -> str:
    """The prompt's fixed section on what a run at this level may do; empty for a claim that names no level."""
    if not level:
        return ""
    stop = _LEVEL_STOP % _LEVEL_NEXT[level] if level in _LEVEL_NEXT else ""
    return f"## Permissions of This Run\n\n{_LEVEL_LIMITS[level]}{stop}"


def _claim_level(claim_item: dict[str, Any]) -> str:
    """The permission level a claim names, "" from an older Broker. A read-only task is `read`, whatever it names."""
    level = str((claim_item.get("permission") or {}).get("level") or "")
    return READ if level and claim_item["task_spec"]["sandbox_mode"] == "read-only" else level


def _stopped_for_permission(summary: ExecutorOutputSummary, level: str) -> bool:
    """Whether the executor stopped because its task needs a higher level than the run had."""
    return (
        level in _LEVEL_NEXT and summary.executor_status == "BLOCKED_NEEDS_DECISION"
        and summary.needs_permission is not None and rank(summary.needs_permission["level"]) > rank(level)
    )


SOURCE_INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
MAX_SOURCE_FOLDERS_LISTED = 30


def _folder_names(folders: list[str]) -> str:
    more = len(folders) - MAX_SOURCE_FOLDERS_LISTED
    names = ", ".join(f"`{folder}/`" for folder in folders[:MAX_SOURCE_FOLDERS_LISTED])
    return names + (f" and {more} more top-level folders" if more > 0 else "")


def source_folders_note(folders: list[str], worktree: Path, *, read_only: bool) -> list[str]:
    """The prompt's section on a project whose code comes from several places, one top-level folder each."""
    lines = ["", "## Source Folders", f"This project puts several code sources side by side: {_folder_names(folders)}."]
    if not read_only:
        lines.append(
            "Change files only inside these folders. A file anywhere else, also at the top of the worktree, belongs to no "
            "source, cannot be delivered and makes the task fail: remove what your tools leave there."
        )
    found = [
        f"- `{folder}/{name}`" for folder in folders[:MAX_SOURCE_FOLDERS_LISTED] for name in SOURCE_INSTRUCTION_FILES
        if (worktree / folder / name).is_file()
    ]
    if found:
        lines += ["Each folder has its own rules. Read a folder's files listed here before you change anything in it:", *found]
    return lines


def normalize_report_findings(raw: Any) -> list[dict[str, Any]]:
    """Fit executor-written review findings to task-report.schema.json.

    Executors write the summary JSON themselves and sometimes add fields (id, root_cause, suggested_fix, ...).
    Rejecting the whole report for that lost a finished attempt, so keep the schema fields, fold useful extras
    into `suggestion`, and drop the rest.
    """
    out: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            item = {"message": str(item)}
        sev = str(item.get("severity") or "INFO").upper()
        message = item.get("message") or item.get("description") or item.get("title") or item.get("root_cause") or ""
        suggestion = item.get("suggestion") or item.get("suggested_fix") or ""
        finding: dict[str, Any] = {
            "severity": sev if sev in _FINDING_SEVERITIES else "INFO",
            "file": str(item.get("file") or item.get("path") or "")[:500],
            "message": str(message)[:1000] or "(no message)",
        }
        for key in ("line_start", "line_end"):
            try:
                val = int(item.get(key))
            except (TypeError, ValueError):
                continue
            if val >= 1:
                finding[key] = val
        if suggestion:
            finding["suggestion"] = str(suggestion)[:1000]
        out.append(finding)
    return out


def normalize_report_blockers(raw: Any) -> list[str]:
    return [str(b)[:500] for b in (raw if isinstance(raw, list) else []) if str(b).strip()]


ACCOUNT_REFRESH_SEC = 5 * 60
SIGNED_OUT_REFRESH_SEC = 20  # somebody who has just signed in is looking at the card
SIGNED_OUT = re.compile(r"\bnot (?:logged|signed) in\b", re.IGNORECASE)


def build_adapters_from_config(cfg: WorkerConfig) -> dict[str, ExecutorAdapter]:
    adapters: dict[str, ExecutorAdapter] = {}
    for entry in cfg.enabled_executors:
        agent_id = entry["agent_id"]
        etype = entry["executor_type"]
        conc = int(entry.get("max_concurrency", 1))
        if etype == "mock":
            adapters[agent_id] = MockAdapter(agent_id, max_concurrency=conc, capabilities=entry.get("capabilities"))
            adapters[agent_id].instruction_file = entry.get("instruction_file") or None
        elif etype == "codex":
            adapters[agent_id] = CodexCliAdapter(
                agent_id,
                codex_bin=entry.get("binary", "codex"),
                model_hint=entry.get("model_hint", ""),
                reasoning_effort=entry.get("reasoning_effort", ""),
                max_concurrency=conc,
            )
        elif etype == "claude_code":
            adapters[agent_id] = ClaudeCodeCliAdapter(
                agent_id,
                claude_bin=entry.get("binary") or "claude",
                model_hint=entry.get("model_hint", ""),
                reasoning_effort=entry.get("reasoning_effort", ""),
                allowed_tools=entry.get("allowed_tools"),
                max_concurrency=conc,
                local_root=cfg.local_root,
            )
        elif etype == "agy":
            if entry.get("adapter_mode", "cli_exec") == "desktop_api":
                raise ValueError(
                    f"Executor {agent_id}: adapter_mode 'desktop_api' (AGY Desktop bridge) was removed; use 'cli_exec'"
                )
            adapters[agent_id] = AgyCliOrSdkAdapter(
                agent_id,
                agy_bin=entry.get("binary", "agy"),
                model_hint=entry.get("model_hint", ""),
                reasoning_effort=entry.get("reasoning_effort", ""),
                max_concurrency=conc,
            )
        elif etype == "dsh":
            adapters[agent_id] = DshAdapter(
                agent_id,
                dsh_bin=entry.get("binary") or "dsh",
                model_hint=entry.get("model_hint", ""),
                reasoning_effort=entry.get("reasoning_effort", ""),
                max_concurrency=conc,
            )
        elif etype == "acp":
            adapters[agent_id] = AcpAdapter(
                agent_id,
                command=entry.get("command") or [],
                model_hint=entry.get("model_hint", ""),
                reasoning_effort=entry.get("reasoning_effort", ""),
                capabilities=entry.get("capabilities"),
                max_concurrency=conc,
                instruction_file=entry.get("instruction_file"),
                local_root=cfg.local_root,
            )
        else:
            adapters[agent_id] = CustomCliAdapter(
                agent_id,
                command_template=entry["command_template"],
                probe_binary=entry.get("binary"),
                model_hint=entry.get("model_hint", ""),
                reasoning_effort=entry.get("reasoning_effort", ""),
                capabilities=entry.get("capabilities"),
                auth_mode=entry.get("auth_mode"),
                max_concurrency=conc,
                instruction_file=entry.get("instruction_file"),
            )
    return adapters


WORKTREE_SWEEP_INTERVAL_SEC = 600.0


def slot_name(adapter: ExecutorAdapter) -> str:
    """The CLI an executor starts, whatever way it is configured: what `Slots` counts."""
    if isinstance(adapter, AcpAdapter):
        return cli_name(adapter.command[0]) if adapter.command else "acp"
    if isinstance(adapter, CustomCliAdapter):
        name = cli_name(adapter.program)
        return "claude_code" if name == "claude" else name
    return adapter.executor_type


def _take_round_usage(handle: ExecutionHandle | None, total: dict[str, Any]) -> None:
    """F32: move one CLI round's reported usage into the attempt total, so a reused handle never counts twice."""
    ref = handle.backend_ref if handle is not None and isinstance(handle.backend_ref, dict) else {}
    add_usage(total, ref.pop("usage", None))


@dataclass
class _ExecutionResult:
    summary: ExecutorOutputSummary
    verification: VerificationRunOutcome
    hygiene: HygieneResult | None
    prompt_file: Path
    transcript_lines: list[str]
    fix_rounds_used: int
    failed_status: str | None
    retry_not_before: str | None
    usage: dict[str, Any] = field(default_factory=dict)
    environment_failure: dict[str, Any] | None = None
    # False when a timed-out executor's process tree could not be confirmed gone: its changes are not pushed (B57).
    executor_stopped: bool = True


def _executor_tree_stopped(handle: ExecutionHandle | None) -> bool:
    """Whether the executor of a timed-out attempt left no running process that could still write files (B57)."""
    managed = (handle.backend_ref or {}).get("managed") if handle is not None else None
    return managed is None or getattr(managed, "tree_exited", None) is True


class WorkerDaemon(WorkerDiagnostics):
    """Async Local Worker Daemon managing multi-executor concurrency over Tailscale/HTTP."""

    def __init__(
        self,
        config: WorkerConfig,
        *,
        adapters: dict[str, ExecutorAdapter] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        slots: Slots | None = None,
    ) -> None:
        self.config = config
        self.slots = slots or Slots()  # shared with the Workers that work for other computers in this process
        self._places: dict[str, str] = {}  # lease to the CLI whose place its task holds
        self._loop: asyncio.AbstractEventLoop | None = None
        self.adapters = adapters or self._build_adapters(config)
        self._transport = transport
        self.workspace = GitWorkspace(config, lambda: self._worker_token)
        self.harness = VerificationHarness(config.artifacts_dir)
        self._maintaining_cli: str | None = None
        self._background_diagnostics: set[str] = set()
        self._turn_stops: dict[str, asyncio.Event] = {}  # the planner turns that run here, to end them (F86)
        self._preparing_turns: dict[str, asyncio.Task[Any]] = {}  # by planner, the last one
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._running_tasks: set[asyncio.Task[Any]] = set()
        self._startup_env_probe: str | None = None
        protect_paired_credentials(config.credentials_path)
        protect_brain_tokens(config.local_root)
        self._worker_token = resolve_secret_ref(config.worker_token_ref, default="dev-worker-token")
        self._hmac_secret = resolve_secret_ref(config.hmac_secret_ref, default="dev-hmac-secret")
        self._broker_failures: dict[str, _BrokerFailure] = {}
        self.config.spool_dir.mkdir(parents=True, exist_ok=True)
        self._active_handles: dict[str, ExecutionHandle] = {}
        self._progress: dict[str, ExecutionProgress] = {}
        self._verification_progress: dict[str, dict[str, Any] | None] = {}
        self._prepare_locks: dict[str, asyncio.Lock] = {}
        self._active_lease_ids: set[str] = set()
        # Tasks claimed per executor and not yet finished. An executor's load only rises once its process
        # starts, seconds after the claim (worktree preparation), so without this the next poll would see the
        # executor idle and claim a second task past max_concurrency.
        self._inflight: dict[str, int] = {}
        # Executors removed or reconfigured by the Broker while busy: they finish their task, take no new work.
        self._draining: set[str] = set()
        # Tasks claimed and not yet finished here, and cleanups a drop asked for while they ran (F03): deleting a
        # live worktree breaks the attempt, and an attempt still preparing would recreate it after the cleanup.
        self._lease_tasks: dict[str, str] = {}
        self._deferred_cleanups: dict[str, str] = {}
        # Worktrees of attempts running here, which the stale-worktree sweep must never touch (F09).
        self._live_worktrees: dict[str, Path] = {}
        # Leases whose report was already handed to the Broker (or spooled) in this process run (B79).
        self._reported_leases: set[str] = set()
        self._last_worktree_sweep_ts = 0.0
        self._stop_event = asyncio.Event()
        self._wake = asyncio.Event()  # poll now: a signal of the Broker, or a stop
        self._signals: asyncio.Task[None] | None = None
        self._last_executor_config_hash: str | None = None
        self._last_env_policy_hash: str | None = None
        self._last_env_mcp_sig: str | None = None
        self._env_mcp_registered: set[str] = set()  # B62: the CLIs whose global `ma-env` registration succeeded
        self._last_register_ts: float = 0.0
        # Digest of the verification_programs snapshot the Broker last received in full (B82). Until it changes,
        # heartbeats carry only the digest; None (process start, or the Broker asked) sends the full list.
        self._programs_digest_sent: str | None = None
        self._accounts: dict[ExecutorAdapter, ExecutorAccount] = {}
        self._next_account_probe: dict[ExecutorAdapter, float] = {}
        self._account_probes: dict[ExecutorAdapter, asyncio.Task[ExecutorAccount | None]] = {}
        self._account_probe_pending: set[ExecutorAdapter] = set()
        # Model lists an adapter reads with a process of its own (ACP): once per adapter instance, and on request.
        self._model_probes: dict[ExecutorAdapter, asyncio.Task[None]] = {}
        self._reregister_due = False
        self.restart_argv: list[str] | None = None  # Set only by the standalone Worker CLI.
        self._upgrade = WorkerUpgrade(self)

    # What a Worker that works for another computer does its own way (`joined_worker.py`).

    home = True  # the operator's own Worker: its numbers of places bind all of this process

    def _build_adapters(self, config: WorkerConfig) -> dict[str, ExecutorAdapter]:
        return build_adapters_from_config(config)

    async def _discovered_tools(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(discover_host_tools)

    def _identity(self) -> dict[str, Any]:
        return worker_identity()

    def _refusal(self, diag: dict[str, Any]) -> tuple[str, str] | None:
        """Why this Worker does not run a diagnostic, as a code and a text."""
        return None

    async def _prepare_process(self) -> None:
        private_node.use(self.config.local_root)
        await asyncio.to_thread(private_node.tidy)

    def _goes_on(self) -> bool:
        """Whether the rest of a pass has a point after the Broker was asked for its configuration."""
        return not self._stop_event.is_set()

    def _pause_sec(self) -> float:
        return self.config.poll_interval_sec

    @property
    def worktree_mgr(self):
        return self.workspace.manager

    def _git_auth_env(self) -> dict[str, str]:
        return self.workspace.auth_env()

    def _broker_error_reason(self, exc: Exception) -> str:
        return broker_error_reason(exc, [self._worker_token, self._hmac_secret])

    def _log_broker_failure(self, key: str, operation: str, exc: Exception) -> None:
        reason = self._broker_error_reason(exc)
        now = monotonic()
        previous = self._broker_failures.get(key)
        suffix = ""
        if previous is not None and previous.reason == reason:
            if now - previous.logged_at < BROKER_LOG_INTERVAL_SEC:
                previous.suppressed += 1
                return
            suffix = f" ({previous.suppressed + 1} repeated failures since last log)"
        self._broker_failures[key] = _BrokerFailure(reason, now)
        address = broker_origin(self.config.broker_url)
        print(f"[ma-worker] Broker {operation} failed at {address}: {reason}{suffix}", flush=True)

    def _broker_client(self, timeout: float | httpx.Timeout = 15.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.config.broker_url, transport=self._transport, timeout=timeout, trust_env=False, verify=broker_tls(),
        )

    async def _broker_request(
        self, operation: str, request: Awaitable[httpx.Response], *, accepted_status: tuple[int, ...] = (),
    ) -> httpx.Response:
        try:
            response = await request
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            self._log_broker_failure("connection", operation, exc)
            raise
        if response.is_success or response.status_code in accepted_status:
            # Transport failures span endpoints. HTTP failures clear when the affected operation succeeds.
            connection_failure = self._broker_failures.pop("connection", None)
            operation_failure = self._broker_failures.pop(operation, None)
            if connection_failure is not None or operation_failure is not None:
                address = broker_origin(self.config.broker_url)
                print(f"[ma-worker] Broker communication with {address} recovered ({operation})", flush=True)
        else:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                self._log_broker_failure(operation, operation, exc)
        return response

    async def _post_signed(
        self, client: httpx.AsyncClient, path: str, payload: dict[str, Any], *, accepted_status: tuple[int, ...] = (),
    ) -> httpx.Response:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            **self._worker_headers(),
            "Content-Type": "application/json",
            **sign_hmac_headers(self._hmac_secret, "POST", path, body),
        }
        return await self._broker_request(
            path.rsplit("/", 1)[-1], client.post(path, content=body, headers=headers), accepted_status=accepted_status,
        )

    def _worker_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._worker_token}",
            "X-MA-Worker-Node": self.config.node_id,
        }

    async def _get_signed(self, client: httpx.AsyncClient, path: str) -> httpx.Response:
        return await self._broker_request("config", client.get(path, headers=self._worker_headers()))

    async def _fetch_skills(self, items: list[dict[str, str]]) -> dict[str, Files]:
        """The files of the skills ticked for an agent (F90), by name."""
        if not items:
            return {}
        async with self._broker_client(60.0) as client:
            async def download(digest: str) -> bytes:
                path = f"/api/v1/worker/skills/{digest}"
                headers = {**self._worker_headers(), **sign_hmac_headers(self._hmac_secret, "GET", path, b"")}
                response = await self._broker_request("skills", client.get(path, headers=headers))
                response.raise_for_status()
                return response.content

            return await fetch_skills(items, download)

    def verify_network_baseline(self) -> None:
        if not self.config.requires_tailscale_check:
            return
        report = check_tailscale_health(peer_ip=self.config.peer_tailscale_ip, allow_loopback_dev=False)
        if not report.public_route_preserved:
            raise TailscaleComplianceError(
                f"Worker startup blocked by Tailscale Split-Tunnel check: {report.warnings}"
            )
        if not self.config.tailscale_ip:
            # B52: report this node's own Tailscale IPv4 instead of the 127.0.0.1 placeholder.
            self.config.tailscale_ip = next((ip for ip in report.self_ips if "." in ip), None)

    def _queue_account_probe(
        self, adapter: ExecutorAdapter, *, after_task: bool = False, force: bool = False,
    ) -> asyncio.Task[ExecutorAccount | None] | None:
        if self._stop_event.is_set() or self.adapters.get(adapter.agent_id) is not adapter:
            return None
        probe = self._account_probes.get(adapter)
        if probe is not None:
            if after_task:
                self._account_probe_pending.add(adapter)
        elif force or after_task or time.monotonic() >= self._next_account_probe.get(adapter, 0):
            probe = asyncio.create_task(self._refresh_account(adapter))
            self._account_probes[adapter] = probe
        return probe

    def signed_in(self, cli: str) -> None:
        """A CLI of this computer was just signed in: look at it now instead of at the next turn. Any thread may call."""
        expire_cli_models(cli)
        for adapter in list(self.adapters.values()):
            if cli == (cli_name(adapter.command[0]) if isinstance(adapter, AcpAdapter) else adapter.executor_type):
                self._next_account_probe[adapter] = 0
        self._reregister_due = True

    async def _refresh_account(self, adapter: ExecutorAdapter) -> ExecutorAccount | None:
        try:
            while self.adapters.get(adapter.agent_id) is adapter:
                self._account_probe_pending.discard(adapter)
                self._next_account_probe[adapter] = time.monotonic() + ACCOUNT_REFRESH_SEC
                try:
                    account = await adapter.probe_account()
                except Exception:
                    account = account_result("adapter", error="Account probe failed")
                if self.adapters.get(adapter.agent_id) is not adapter:
                    return None
                previous = self._accounts.get(adapter)
                if account.get("error") and previous:
                    # Keep the last successful check and its data when a refresh fails.
                    fresh, account = account, {**previous, "error": account["error"]}
                    if "balance" in fresh:
                        account["balance"] = fresh["balance"]
                    elif SIGNED_OUT.search(account["error"]):
                        account.pop("balance", None)  # nobody's any more
                self._accounts[adapter] = account
                if SIGNED_OUT.search(account.get("error") or ""):
                    self._next_account_probe[adapter] = time.monotonic() + SIGNED_OUT_REFRESH_SEC
                state = (account.get("balance") or {}).get("state")
                if (previous or {}).get("error") != account.get("error") \
                        or ((previous or {}).get("balance") or {}).get("state") != state:
                    self._reregister_due = True
                if adapter not in self._account_probe_pending:
                    return account
            return None
        finally:
            self._account_probes.pop(adapter, None)
            self._account_probe_pending.discard(adapter)

    def _queue_model_probe(self, adapter: ExecutorAdapter, *, force: bool = False) -> asyncio.Task[None] | None:
        """Start the adapter's model probe in the background (joined when one already runs)."""
        if self._stop_event.is_set() or self.adapters.get(adapter.agent_id) is not adapter:
            return None
        probe = self._model_probes.get(adapter)
        if probe is None and (force or adapter.model_probe_due()):
            probe = asyncio.create_task(self._run_model_probe(adapter), name=f"model-probe-{adapter.agent_id}")
            self._model_probes[adapter] = probe
        return probe

    async def _run_model_probe(self, adapter: ExecutorAdapter) -> None:
        try:
            await adapter.probe_models()
        except Exception as exc:  # an adapter bug must not end the Worker
            print(f"[ma-worker] Model probe of '{adapter.agent_id}' failed: {type(exc).__name__}", flush=True)
        finally:
            self._model_probes.pop(adapter, None)
        if self.adapters.get(adapter.agent_id) is adapter:
            self._reregister_due = True  # the poll loop reports the result without waiting for the heartbeat

    async def _cancel_model_probes(self) -> None:
        probes = list(self._model_probes.values())
        self._model_probes.clear()
        for probe in probes:
            probe.cancel()
        await asyncio.gather(*probes, return_exceptions=True)

    async def register_node(self) -> dict[str, Any]:
        # A completed attempt may have a durable report even after its process has restarted.
        await self.flush_spooled_reports()
        profiles = []
        executors = []
        for agent_id, adapter in list(self.adapters.items()):
            if agent_id in self._draining:
                continue  # Removed or reconfigured: not offered to the planner while its last task finishes.
            self._queue_account_probe(adapter)
            self._queue_model_probe(adapter)
            profile = await adapter.probe()
            if adapter.refused:
                profile.health, profile.health_detail = "OFFLINE", adapter.refused
            profiles.append(profile)
            executor = profile.to_registration_dict()
            if adapter in self._accounts:
                executor["account"] = self._accounts[adapter]
            executors.append(executor)
        reg = {
            "schema_version": "1.0",
            "node_id": self.config.node_id,
            "host_os": _host_os_name(),
            "tailscale_ip": self.config.tailscale_ip or "127.0.0.1",
            "network_mode": self.config.network_mode,
            "reported_at": utc_now_iso(),
            "executors": executors,
            "discovered_tools": await self._discovered_tools(),
            "active_worktrees": [],
            "active_lease_ids": sorted(self._active_lease_ids),
            **self._identity(),
        }
        programs = await self._verification_programs()
        programs_digest = None
        if programs is not None:
            programs_digest = verification_programs_digest(programs)
            reg["verification_programs_digest"] = programs_digest
            if programs_digest != self._programs_digest_sent:
                reg["verification_programs"] = programs
        validate_payload("worker-profile.schema.json", reg)
        async with self._broker_client() as client:
            resp = await self._post_signed(client, "/api/v1/worker/register", reg)
            resp.raise_for_status()
            if not self._last_register_ts:
                self._upgrade.mark_healthy(reg.get("worker_build"))
            self._last_register_ts = time.time()
            data = resp.json()
            if "verification_programs" in reg:
                self._programs_digest_sent = programs_digest
            if programs_digest is None or data.get("resend_verification_programs"):
                # Unknown snapshot, or the Broker has no list for this digest: send the list in full next time.
                self._programs_digest_sent = None
            summary_list = ", ".join(f"{p.agent_id}:{p.health}" for p in profiles) or "none"
            print(f"[ma-worker] Registered node='{self.config.node_id}' executors=[{summary_list}]", flush=True)
            self.workspace.cleanup_registered_worktrees(data.get("cleanup_worktree_paths", []))
            return data

    def apply_dynamic_executors(self, executor_entries: list[dict[str, Any]], *, managed: bool = False) -> bool:
        """Hot-reload idle adapters from Broker-managed executor configs without restarting Worker.

        With `managed`, the Broker's list is authoritative: an empty or all-disabled list unloads everything.
        Otherwise an empty list means "not configured remotely" and the local config stays (F05).
        Busy adapters that were removed or reconfigured keep running their task but take no new work
        (`_draining`); the config is applied again on later syncs until they are idle and replaced.
        """
        enabled_entries = [entry for entry in executor_entries if entry.get("enabled", True)]
        if not enabled_entries and not managed:
            return False
        digest = hashlib.sha256(
            json.dumps(enabled_entries, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if digest == self._last_executor_config_hash:
            return False

        # Keep the running instance of every executor whose entry did not change (its load, account probe and
        # state stay); build new adapters only for new or changed entries.
        previous = {str(e.get("agent_id")): e for e in self.config.enabled_executors or []}
        changed_entries = [
            e for e in enabled_entries
            if str(e.get("agent_id")) not in self.adapters or previous.get(str(e.get("agent_id"))) != e
        ]
        new_adapters = self._build_adapters(
            WorkerConfig(local_root=self.config.local_root, enabled_executors=changed_entries)
        )
        wanted = {str(e.get("agent_id")) for e in enabled_entries}
        merged: dict[str, ExecutorAdapter] = {}
        draining: set[str] = set()
        for agent_id in wanted:
            existing = self.adapters.get(agent_id)
            new_adp = new_adapters.get(agent_id)
            if new_adp is None and existing is not None:
                merged[agent_id] = existing  # unchanged
            elif existing is not None and existing.current_load > 0:
                merged[agent_id] = existing  # changed while busy: finish first
                draining.add(agent_id)
            elif new_adp is not None:
                if existing is not None:
                    new_adp.keep_models_of(existing)
                merged[agent_id] = new_adp
        for agent_id, existing in self.adapters.items():
            if agent_id not in wanted and existing.current_load > 0:
                merged[agent_id] = existing  # removed while busy: finish first
                draining.add(agent_id)

        for adapter in set(self.adapters.values()) - set(merged.values()):
            self._accounts.pop(adapter, None)
            self._next_account_probe.pop(adapter, None)
            probe = self._model_probes.pop(adapter, None)
            if probe is not None:
                probe.cancel()  # its process is stopped by the probe's own cleanup
        changed = merged != self.adapters or draining != self._draining
        self.adapters = merged
        self._draining = draining
        # Entries still draining are left out, so they count as changed (and get rebuilt) once idle.
        self.config.enabled_executors = [e for e in enabled_entries if str(e.get("agent_id")) not in draining]
        # Only a fully applied config is remembered; while adapters drain, the next sync converges it.
        self._last_executor_config_hash = None if draining else digest
        self._offer_places()
        return changed

    async def sync_remote_config_and_diagnostics(self) -> list[dict[str, Any]]:
        """Pull UI-configured executors + pending diagnostic jobs from Broker and execute them."""
        upgrade_reported = await self._upgrade.report_result()
        if self._upgrade.awaiting_helper():
            return []
        results: list[dict[str, Any]] = []
        # B126: an upgrade that waited for in-flight work runs once the Worker is idle, or fails at its time limit.
        queued_upgrade = self._upgrade.take_queued() if upgrade_reported else None
        if queued_upgrade is not None:
            res = await self.run_diagnostic(queued_upgrade)
            if res is None:
                return []  # The restarted Worker reports the upgrade result.
            print(f"[ma-worker] Diagnostic {res['diag_id']} -> {res.get('status')}: {res.get('summary')}", flush=True)
            results.append(res)
            # If that verdict did not reach the Broker it was kept; the same request must not start over below.
            upgrade_reported = not self._upgrade.result.exists()
        try:
            async with self._broker_client() as client:
                query = {}
                if self._startup_env_probe:
                    query["startup_env_probe"] = self._startup_env_probe
                if self._background_diagnostics:
                    # Still at work on these (an import push over a slow link can take an hour): not lost.
                    query["running"] = ",".join(sorted(self._background_diagnostics))
                path = f"/api/v1/worker/config/{self.config.node_id}"
                if query:
                    path += "?" + urlencode(query)
                asked_at = time.monotonic()
                resp = await self._get_signed(client, path)
                if resp.status_code != 200:
                    return results
                data = resp.json()
                self._startup_env_probe = None
        except Exception:
            return results

        remote_executors = data.get("executors") or []
        if self.apply_dynamic_executors(remote_executors, managed=bool(data.get("executors_managed"))):
            print(
                f"[ma-worker] Hot-reloaded executors from Broker: {list(self.adapters.keys())}",
                flush=True,
            )
            try:
                await self.register_node()
            except (httpx.HTTPError, httpx.InvalidURL):
                pass  # Already logged by the Broker request.
            except Exception as exc:
                print(f"[ma-worker] Re-register after hot-reload failed: {exc}", flush=True)

        env_policy = data.get("env_policy")
        if isinstance(env_policy, dict):
            self._sync_env_policy_and_mcp(env_policy)

        cancelled = set(data.get("cancelled_leases") or [])
        for task_id, handle in list(self._active_handles.items()):
            if handle.invocation.lease_id in cancelled and not handle.cancelled:
                stop = asyncio.create_task(self._cancel_active_execution(task_id, "Cancelled on the Broker"))
                self._background_tasks.add(stop)  # ending a process tree can take seconds
                stop.add_done_callback(self._background_tasks.discard)

        for diag_id in data.get("stopped_turns") or []:
            if (stop := self._turn_stops.get(diag_id)) is not None:
                stop.set()

        pending_diags = data.get("pending_diagnostics") or []
        # Somebody waits for these, and they wait for nothing before them.
        pending_diags.sort(key=lambda diag: diag.get("kind") not in ("exec_env", "probe_env"))
        for diag in pending_diags:
            diag["asked_at"] = asked_at
            if diag.get("kind") == "upgrade_worker" and not upgrade_reported:
                continue  # Retry delivering the existing verdict before accepting another upgrade.
            if diag.get("kind") == "upgrade_worker" and self._upgrade.queue_if_busy(diag):
                continue
            kind = diag.get("kind")
            if self._refusal(diag) is None and kind in (
                "verify_merge", "brain_turn", "probe_node_env", "import_preview", "import_push", "export_to_node",
                "sync_from_node", "refresh_account", "refresh_models", "install_cli", "update_cli", "exec_env", "probe_env",
            ):
                # Keep syncing and claiming while long-running diagnostics execute. Reading an account starts its CLI,
                # which can take many seconds: making an agent a planner waited behind the reading its card had asked for.
                if diag["diag_id"] not in self._background_diagnostics:
                    if kind in ("install_cli", "update_cli"):
                        self._maintaining_cli = diag["payload"]["cli"]
                    self._background_diagnostics.add(diag["diag_id"])
                    task = asyncio.create_task(self._run_background_diagnostic(diag), name=kind)
                    self._background_tasks.add(task)
                    task.add_done_callback(self._background_tasks.discard)
                continue
            print(f"[ma-worker] Running diagnostic {diag['diag_id']} ({diag.get('kind')})...", flush=True)
            res = await self.run_diagnostic(diag)
            if res is None:
                break  # The restarted Worker reports the upgrade result.
            print(f"[ma-worker] Diagnostic {diag['diag_id']} -> {res.get('status')}: {res.get('summary')}", flush=True)
            results.append(res)
        return results

    async def _run_background_diagnostic(self, diag: dict[str, Any]) -> None:
        label = {
            "brain_turn": "Brain turn", "verify_merge": "Merge check", "probe_node_env": "Node environment probe",
            "import_preview": "Import preview", "import_push": "Import push", "export_to_node": "Take-back to node",
            "install_cli": "CLI installation", "update_cli": "CLI update",
            "sync_from_node": "Sync from node", "refresh_account": "Account reading", "refresh_models": "Model refresh",
            "exec_env": "Relayed command", "probe_env": "Env check",
        }[diag["kind"]]
        print(f"[ma-worker] {label} {diag['diag_id']} started...", flush=True)
        try:
            res = await self.run_diagnostic(diag)
            if res is not None:
                print(f"[ma-worker] {label} {diag['diag_id']} -> {res.get('status')}: {res.get('summary')}", flush=True)
        finally:
            if diag["kind"] in ("install_cli", "update_cli"):
                self._maintaining_cli = None
            self._background_diagnostics.discard(diag["diag_id"])

    async def run_diagnostic(self, diag: dict[str, Any]) -> dict[str, Any] | None:
        """Execute a Broker-dispatched diagnostic and report back."""
        diag_id = diag["diag_id"]
        kind = diag.get("kind", "ping")
        started = time.perf_counter()
        result = DiagnosticResult()
        checks, logs, extra_result = result.checks, result.logs, result.extra
        handlers = {
            "ping": self._diag_ping,
            "probe": self._diag_probe,
            "refresh_account": self._diag_refresh_account,
            "refresh_models": self._diag_refresh_models,
            "smoke_test": self._diag_smoke_test,
            "provision_brain": self._diag_provision_brain,
            "unprovision_brain": self._diag_unprovision_brain,
            "brain_session": self._diag_brain_session,
            "brain_turn": self._diag_brain_turn,
            "probe_env": self._diag_probe_env,
            "probe_node_env": self._diag_probe_node_env,
            "exec_env": self._diag_exec_env,
            "provision_env_mcp": self._diag_provision_env_mcp,
            "verify_merge": self._diag_verify_merge,
            "cleanup_worktree": self._diag_cleanup_worktree,
            "write_instructions": self._diag_write_instructions,
            "remove_instructions": self._diag_remove_instructions,
            "install_cli": self._diag_cli_install,
            "update_cli": self._diag_cli_install,
            "upgrade_worker": self._diag_upgrade_worker,
            "import_preview": self._diag_import_preview,
            "import_push": self._diag_import_push,
            "export_to_node": self._diag_export_to_node,
            "sync_from_node": self._diag_sync_from_node,
        }

        try:
            handler = handlers.get(kind) if isinstance(kind, str) else None
            refusal = self._refusal(diag)
            if refusal is not None:
                passed = False
                extra_result.update(refusal={"code": refusal[0], "reason": refusal[1]}, summary=f"refused: {refusal[1]}")
                checks.append({"name": "refused", "passed": False, "detail": refusal[1]})
                if kind == "brain_turn":  # the Broker takes a turn for over by its state
                    extra_result.update(turn_state="FAILED", turn_detail=refusal[1], session_id=None)
            elif handler is None:
                passed = False
                checks.append({"name": "kind", "passed": False, "detail": f"Unknown diagnostic kind: {kind}"})
            else:
                passed = await handler(diag, result)
                if passed is None:
                    return None
        except Exception as exc:
            passed = False
            reason = str(exc)
            if kind == "ping" and isinstance(exc, (httpx.HTTPError, httpx.InvalidURL)):
                self._log_broker_failure("connection", "ping", exc)
                reason = f"{broker_origin(self.config.broker_url)}: {self._broker_error_reason(exc)}"
            checks.append({"name": "exception", "passed": False, "detail": reason})
            if kind == "verify_merge":  # the check could not run: not a verdict on the merge (B22)
                extra_result["environment_error"] = f"Merge check crashed on this node: {exc}"[:500]
            logs.append(f"[error] {reason}")

        duration_ms = int((time.perf_counter() - started) * 1000)
        result_payload = {
            "status": "PASSED" if passed else "FAILED",
            "duration_ms": duration_ms,
            "checks": checks,
            "output_log": "\n".join(logs)[:6000],
            "summary": f"{kind} {'PASSED' if passed else 'FAILED'} ({sum(1 for c in checks if c['passed'])}/{len(checks)} checks, {duration_ms}ms)",
            **extra_result,
        }
        uploaded = await self._upload_diagnostic_result(diag_id, result_payload)
        if uploaded is False and kind == "upgrade_worker":
            # B126: the Broker waits on this verdict. Keep it on disk; it is sent again on the next sync or start.
            self._upgrade.keep_result(diag, result_payload)
        return {"diag_id": diag_id, **result_payload}

    async def _diag_probe_node_env(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        executors = {
            agent_id: adapter.codex_bin if isinstance(adapter, CodexCliAdapter) else None
            for agent_id, adapter in self.adapters.items() if agent_id not in self._draining
        }
        result.checks.extend(await probe_node_env(
            self.config.broker_url, executors=executors, cwd=self.config.local_root, transport=self._transport,
            worktrees_dir=self.config.worktrees_dir, artifacts_dir=self.config.artifacts_dir,
        ))
        return all(check["passed"] or check.get("warning") for check in result.checks)

    async def _diag_cli_install(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        cli = diag["payload"]["cli"]
        for agent_id, adapter in self.adapters.items():
            if adapter.executor_type == cli and (adapter.current_load or self._inflight.get(agent_id)):
                result.extra["summary"] = f"failed: {cli} executor {agent_id} is busy"
                return False
        if not self.slots.close(cli):
            result.extra["summary"] = f"failed: {cli} is at work for another computer"
            return False
        steps = InstallSteps()
        reporter = asyncio.create_task(self._report_progress(diag["diag_id"], steps, INSTALL_PROGRESS_INTERVAL_SEC))
        try:
            passed, summary, tail = await asyncio.to_thread(run_cli_install, diag["kind"], cli, steps)
        finally:
            self.slots.open(cli)
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)
        result.extra["summary"] = summary
        result.logs.append(tail)
        self._reregister_due = True
        return passed

    async def _diag_upgrade_worker(self, diag: dict[str, Any], result: DiagnosticResult) -> bool | None:
        return await self._upgrade.prepare(diag, result)

    async def _diag_import_preview(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """F60: describe a directory on this node for import and pin it as a commit; the directory is only read."""
        path = str((diag.get("payload") or {}).get("path") or "")
        try:
            preview = await asyncio.to_thread(preview_import, path, self.config.local_root)
        except ImportRefused as exc:
            result.extra["refusal"] = exc.as_dict()
            result.checks.append({"name": "import_preview", "passed": False, "detail": exc.reason[:500]})
            return False
        result.extra["preview"] = preview
        result.checks.append({
            "name": "import_preview", "passed": True,
            "detail": f"{preview['file_count']} files, {preview['total_bytes']} bytes at {preview['commit'][:12]}",
        })
        return True

    async def _diag_import_push(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """F60: push the commit the operator confirmed to the project's import staging ref; the Broker adopts it."""
        payload = diag.get("payload") or {}
        project_id, branch = str(payload.get("project_id") or ""), str(payload.get("branch") or "")
        commit = str(payload.get("commit") or "")
        if not (re.fullmatch(r"[0-9a-f]{40}", commit) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", project_id)
                and re.fullmatch(r"[A-Za-z0-9._/-]+", branch)):
            result.extra["refusal"] = {"code": "invalid", "reason": "Malformed import request"}
            result.checks.append({"name": "import_push", "passed": False, "detail": "Malformed import request"})
            return False
        try:
            pushed = await asyncio.to_thread(
                push_import, str(payload.get("path") or ""), self.config.local_root, commit=commit,
                remote_url=f"{self.config.broker_url}/git/{project_id}.git", ref=f"refs/heads/import/{branch}",
                auth_env=self.workspace.auth_env(),
            )
        except ImportRefused as exc:
            result.extra["refusal"] = exc.as_dict()
            result.checks.append({"name": "import_push", "passed": False, "detail": exc.reason[:500]})
            return False
        result.extra["pushed"] = pushed
        result.checks.append({"name": "import_push", "passed": True, "detail": f"Pushed {commit[:12]} to {pushed['ref']}"})
        return True

    async def _diag_sync_from_node(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """F60: push the commits made in the node's repository since the import, for a fast-forward; B136: or for a
        merge, or a fresh snapshot of a plain folder."""
        payload = diag.get("payload") or {}
        project_id, base_commit = str(payload.get("project_id") or ""), str(payload.get("base_commit") or "")
        ref = str(payload.get("ref") or "")
        if not (re.fullmatch(r"[0-9a-f]{40}", base_commit) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", project_id)
                and re.fullmatch(r"refs/heads/import/[A-Za-z0-9._-]+", ref)):
            result.extra["refusal"] = {"code": "invalid", "reason": "Malformed sync request"}
            result.checks.append({"name": "sync_from_node", "passed": False, "detail": "Malformed sync request"})
            return False
        parent = str(payload.get("parent") or "")
        integration_branch = str(payload.get("integration_branch") or "")
        if payload.get("plain") and not (
            re.fullmatch(r"[0-9a-f]{40}", parent) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", integration_branch)
        ):
            result.extra["refusal"] = {"code": "invalid", "reason": "Malformed sync request"}
            result.checks.append({"name": "sync_from_node", "passed": False, "detail": "Malformed sync request"})
            return False
        try:
            synced = await asyncio.to_thread(
                sync_from_node_directory, str(payload.get("path") or ""), self.config.local_root,
                base_commit=base_commit, remote_url=f"{self.config.broker_url}/git/{project_id}.git", ref=ref,
                auth_env=self.workspace.auth_env(), merge=bool(payload.get("merge")), plain=bool(payload.get("plain")),
                parent=parent, integration_ref=f"refs/heads/{integration_branch}" if integration_branch else "",
            )
        except ImportRefused as exc:
            result.extra["refusal"] = exc.as_dict()
            result.checks.append({"name": "sync_from_node", "passed": False, "detail": exc.reason[:500]})
            return False
        result.extra["synced"] = synced
        result.checks.append({"name": "sync_from_node", "passed": True, "detail": f"At {synced['commit'][:12]}"})
        return True

    async def _diag_export_to_node(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """F60 point 6: take the project's integration branch back to the directory it was imported from."""
        payload = diag.get("payload") or {}
        project_id = str(payload.get("project_id") or "")
        commit, base_commit = str(payload.get("commit") or ""), str(payload.get("base_commit") or "")
        integration_branch = str(payload.get("integration_branch") or "")
        if not (re.fullmatch(r"[0-9a-f]{40}", commit) and re.fullmatch(r"[0-9a-f]{40}", base_commit)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", project_id)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", integration_branch) and ".." not in integration_branch):
            result.extra["refusal"] = {"code": "invalid", "reason": "Malformed take-back request"}
            result.checks.append({"name": "export_to_node", "passed": False, "detail": "Malformed take-back request"})
            return False
        try:
            exported = await asyncio.to_thread(
                export_to_node_directory, str(payload.get("path") or ""), self.config.local_root, commit=commit,
                base_commit=base_commit, is_git=bool(payload.get("is_git")), integration_branch=integration_branch,
                remote_url=f"{self.config.broker_url}/git/{project_id}.git", auth_env=self.workspace.auth_env(),
            )
        except ImportRefused as exc:
            result.extra["refusal"] = exc.as_dict()
            result.checks.append({"name": "export_to_node", "passed": False, "detail": exc.reason[:500]})
            return False
        result.extra["exported"] = exported
        result.checks.append({"name": "export_to_node", "passed": True, "detail": f"Took {commit[:12]} back to {exported['path']}"})
        return True

    async def _diag_refresh_account(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        agent_id = (diag.get("payload") or {}).get("agent_id")
        adapter = self.adapters.get(agent_id) if isinstance(agent_id, str) and agent_id not in self._draining else None
        probe = self._queue_account_probe(adapter, force=True) if adapter is not None else None
        account = await asyncio.shield(probe) if probe is not None else None
        if account is not None:
            result.extra["account"] = account
        error = account.get("error") if account is not None else "Executor unavailable on this node"
        result.checks.append({"name": "account", "passed": not error, "detail": error or "Account checked"})
        return not error

    async def _diag_refresh_models(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """Probe the executor's models again, re-register so every view has them, and return what was found."""
        agent_id = (diag.get("payload") or {}).get("agent_id")
        adapter = self.adapters.get(agent_id) if isinstance(agent_id, str) and agent_id not in self._draining else None
        if adapter is None:
            result.checks.append({"name": "models", "passed": False, "detail": "Executor unavailable on this node"})
            return False
        expire_cli_models(adapter.executor_type)
        probe = self._queue_model_probe(adapter, force=True)
        if probe is not None:
            await asyncio.shield(probe)
        self._reregister_due = False
        await self.register_node()
        profile = await adapter.probe()
        detail = profile.models_detail
        result.extra["models"] = {
            "available_models": list(profile.available_models),
            "default_model": profile.default_model,
            "models_detail": detail,
            "effort_levels": profile.effort_levels,
        }
        found = f"{len(profile.available_models)} models" if profile.available_models else "No model list"
        result.checks.append({"name": "models", "passed": not detail, "detail": detail or found})
        # A probe that ran and found nothing is an answer with a reason, not a failed request.
        return True

    async def _upload_diagnostic_result(self, diag_id: str, result_payload: dict[str, Any]) -> bool | None:
        """True once the Broker has the result, None when it does not know the diagnostic or refuses the result's
        content (HTTP 400/404: sending it again gets the same answer), False for every other failure."""
        async with self._broker_client() as client:
            for retry_delay in (1, 2, None):
                try:
                    response = await self._post_signed(
                        client, f"/api/v1/worker/diagnostics/{diag_id}/result", result_payload,
                    )
                    if not response.is_success:
                        status = response.status_code
                        if 400 <= status < 500 and status not in (408, 429):
                            logger.warning("Broker rejected diagnostic result %s with HTTP %s", diag_id, status)
                            return None if status in (400, 404) else False
                        response.raise_for_status()
                    return True
                except Exception as exc:
                    if retry_delay is None:
                        # The Broker-failure line above names the cause; this one names the lost result (T6).
                        logger.error(
                            "Failed to upload diagnostic result %s after 3 attempts: %s", diag_id,
                            self._broker_error_reason(exc),
                        )
                        return False
                    await sleep(retry_delay)
        return False

    async def _diag_cleanup_worktree(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        checks = result.checks
        logs = result.logs
        pl = diag.get("payload") or {}
        pid = str(pl.get("project_id") or "")
        tid = str(pl.get("task_id") or "")
        if pid and tid and tid in self._lease_tasks.values():
            # Still running here: remove it once the attempt has exited (F03).
            self._deferred_cleanups[tid] = pid
            detail = f"Deferred: {pid}/{tid} is still running on this Worker; removed when it exits"
            logs.append(f"[cleanup_worktree] project={pid} task={tid} deferred until the attempt exits")
        else:
            cnt = self.workspace.cleanup_task_worktrees(pid, tid) if (pid and tid) else 0
            detail = f"Removed {cnt} worktree(s) for {pid}/{tid}"
            logs.append(f"[cleanup_worktree] project={pid} task={tid} removed={cnt}")
        checks.append({"name": "cleanup_worktree", "passed": True, "detail": detail})
        return True

    async def flush_spooled_reports(self) -> int:
        sent = 0
        for file_path in sorted(self.config.spool_dir.glob("report-*.json")):
            try:
                report = json.loads(file_path.read_text(encoding="utf-8"))
                async with self._broker_client() as client:
                    resp = await self._post_signed(
                        client, f"/api/v1/worker/tasks/{report['task_id']}/report", report, accepted_status=(409,),
                    )
                    if resp.status_code in (200, 409):
                        file_path.unlink(missing_ok=True)
                        sent += 1
            except Exception:
                continue
        return sent

    async def claim_available_tasks(self) -> list[dict[str, Any]]:
        if self._stop_event.is_set() or self._upgrade.awaiting_helper() or self._upgrade.waiting_for_idle():
            return []
        free = {
            agent_id: adp.max_concurrency - max(adp.current_load, self._inflight.get(agent_id, 0))
            for agent_id, adp in self.adapters.items()
            if agent_id not in self._draining and adp.executor_type != self._maintaining_cli
        }
        by_cli: dict[str, list[str]] = {}
        for agent_id, count in free.items():
            if count > 0 and not self.adapters[agent_id].refused:
                by_cli.setdefault(slot_name(self.adapters[agent_id]), []).append(agent_id)
        if not by_cli:
            return []
        self._offer_places()
        # One request for all is enough while nobody else counts on the places. Otherwise one per CLI: the Broker is told
        # one number for the whole request, and must not fill it with tasks of a CLI that has fewer places left.
        claimed: list[dict[str, Any]] = []
        for clis in [list(by_cli)] if self.slots.alone(self) else [[cli] for cli in by_cli]:
            try:
                claimed += await self._claim({cli: {a: free[a] for a in by_cli[cli]} for cli in clis})
            except Exception:
                if not claimed:
                    raise
                break  # logged already; what the other requests brought must be worked on
        return claimed

    def _offer_places(self) -> None:
        places: dict[str, int] = {}
        for agent_id, adapter in self.adapters.items():
            if agent_id not in self._draining and not adapter.refused:
                cli = slot_name(adapter)
                places[cli] = places.get(cli, 0) + adapter.max_concurrency
        self.slots.offer(self, places, self.wake, home=self.home)

    async def _claim(self, free: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
        """Ask for tasks for the agents of some CLIs (CLI to agent to free runs), as many as there are places."""
        reserved = {cli: self.slots.reserve(self, cli, sum(agents.values())) for cli, agents in free.items()}
        try:
            ready_executors = [agent_id for cli, agents in free.items() if reserved[cli] for agent_id in agents]
            if not ready_executors:
                return []
            async with self._broker_client() as client:
                resp = await self._post_signed(
                    client,
                    "/api/v1/worker/claim",
                    {
                        "node_id": self.config.node_id,
                        "executor_ids": ready_executors,
                        "max_items": sum(reserved.values()),
                    },
                )
                resp.raise_for_status()
                tasks = [self._normalize_claim(item) for item in resp.json().get("tasks", [])]
            for item in tasks:
                self._active_lease_ids.add(item["lease_id"])
                self._lease_tasks[item["lease_id"]] = str((item.get("task_spec") or {}).get("task_id") or "")
                agent_id = self._claim_executor_id(item)
                self._inflight[agent_id] = self._inflight.get(agent_id, 0) + 1
                adapter = self.adapters.get(agent_id)
                cli = slot_name(adapter) if adapter is not None else ""
                if reserved.get(cli):
                    reserved[cli] -= 1
                    self._places[item["lease_id"]] = cli
            return tasks
        finally:
            for cli, count in reserved.items():
                self.slots.give_back(self, cli, count)

    @staticmethod
    def _normalize_claim(claim_item: dict[str, Any]) -> dict[str, Any]:
        if "task_spec" in claim_item and _claim_level(claim_item) == READ:
            claim_item["task_spec"]["sandbox_mode"] = "read-only"  # of the two, the lower one holds
        return claim_item

    @staticmethod
    def _claim_executor_id(claim_item: dict[str, Any]) -> str:
        return str((claim_item.get("task_spec") or {}).get("target_agent") or "")

    def _render_prompt_file(
        self,
        *,
        task_spec: dict[str, Any],
        executor_type: str,
        worktree_path: Path,
        artifact_dir: Path,
        output_summary_path: Path,
        topology_block: str | None = None,
        permission_level: str = "",
        language_note: str = "",
        env_tools: bool = True,
        source_folders: list[str] | None = None,
    ) -> Path:
        role_guide = executor_role_guide(executor_type, task_spec.get("task_type"))

        ctx = task_spec.get("context_pack", {})
        obj = task_spec["objective"]
        # The static role guide goes FIRST: executor providers cache by identical prompt prefix, so putting it
        # ahead of anything task-specific lets every task on this worker reuse it. The task follows, and the
        # most specific instructions (feedback, follow-ups) come last, where they also weigh most.
        lines = [role_guide, "", "---", ""] if role_guide else []
        if topology_block:
            # A pure function of the canvas, so it can stay in the cached prefix (CLAUDE.md gotcha).
            lines += ["# Canvas Topology", "", topology_block, "", "---", ""]
        if permission_level:
            lines += [permission_note(permission_level), "", "---", ""]
        lines += [
            f"# Task Assignment: {task_spec['task_id']} — {task_spec['title']}",
            "",
            f"- **Worktree Path (ONLY writable directory)**: `{worktree_path}`",
            f"- **Artifact Directory**: `{artifact_dir}`",
            f"- **Output Summary JSON Path**: `{output_summary_path}`",
            f"- **Sandbox Mode**: `{task_spec['sandbox_mode']}`",
            "",
            "## Objective & Acceptance Criteria",
            obj["summary"],
            "",
            "### Acceptance Criteria",
            *[f"- {c}" for c in obj.get("acceptance_criteria", [])],
        ]
        if obj.get("non_goals"):
            lines.extend(["", "### Non-Goals (DO NOT modify)", *[f"- {g}" for g in obj["non_goals"]]])
        if ctx.get("context_files"):
            lines.extend(["", "### Context Files", *[f"- `{f}`" for f in ctx["context_files"]]])
        if ctx.get("allowed_paths"):
            lines.extend(["", "### Allowed Paths", *[f"- `{p}`" for p in ctx["allowed_paths"]]])
        if ctx.get("forbidden_paths"):
            lines.extend(["", "### Forbidden Paths", *[f"- `{p}`" for p in ctx["forbidden_paths"]]])
        if source_folders:
            lines.extend(source_folders_note(
                source_folders, worktree_path, read_only=task_spec["sandbox_mode"] == "read-only",
            ))
        scope_paths = task_spec.get("scope", {}).get("paths", [])
        if scope_paths:
            lines.extend(["", "### Expected Change Scope", *[f"- `{p}`" for p in scope_paths]])
        commands = task_spec.get("verification", {}).get("commands", [])
        if commands:
            lines.extend([
                "",
                "## Verification Commands",
                "",
                "After you exit, the Worker runs these commands itself. Each must exit with code 0 for the task to pass.",
                "",
            ])
            for command in commands:
                cwd = command.get("cwd_relative") or "."
                line = f"- **{command['name']}** `{command['cmd']}`"
                if cwd != ".":
                    line += f" (working directory `{cwd}`)"
                lines.append(line)
            lines.extend([
                "",
                "`python` in these commands is the Worker's interpreter, whose directory is first on your PATH. "
                "Run the commands exactly as shown for self-checks. Avoid absolute interpreter paths, environment "
                "variable prefixes, pipes, `timeout` wrappers, and extra interpreter flags such as `-B`, since "
                "some unattended executors reject altered commands.",
            ])
        if ctx.get("previous_summary"):
            lines.extend(["", "## Previous Session Summary", ctx["previous_summary"]])
        if ctx.get("previous_attempt_feedback"):
            lines.extend(["", "## Previous Attempt Feedback", ctx["previous_attempt_feedback"]])
        if ctx.get("followup_prompt"):
            lines.extend(["", "## Follow-Up Instruction (Priority)", ctx["followup_prompt"]])
        # Inform the Agent if this Worker has `ma-env` MCP authorized Envs for it
        if self.env_policy_path.is_file():
            try:
                ep = json.loads(self.env_policy_path.read_text(encoding="utf-8"))
                granted = (ep.get("agent_envs") or {}).get(task_spec.get("target_agent"), [])
                my_envs = [e for e in granted if not env_out_of_reach(e, ep)]
                relayed = [e for e in my_envs if _should_route_via_broker(e, str(ep.get("node_id") or ""))]
                names = [
                    f"- `{e.get('id')}` (**{e.get('name')}**, `{e.get('env_type')}`, host=`{e.get('host') or 'local'}`, permission=`{e.get('permission')}`"
                    + (f"; relayed: at most {RELAY_MAX_COMMAND_SEC} s per command, no file transfer)" if e in relayed else ")")
                    for e in my_envs
                ]
                if len(my_envs) < len(granted):
                    lines.extend([
                        "",
                        "## Environments you cannot use from here",
                        "Your canvas lists these Envs, but they belong to another computer and you work on a paired one, from "
                        "which they cannot be used. Do not try to reach them another way. If the task needs one, say so in "
                        "`blockers`: the task has to go to an agent on the computer that connects to it.",
                        *(f"- `{e.get('id')}` (**{e.get('name')}**)" for e in granted if e not in my_envs),
                    ])
                if my_envs and not env_tools:
                    lines.extend([
                        "",
                        "## Authorized Remote Environments (tools not connected)",
                        "These Env nodes are authorized for you, but the `ma-env` tools that reach them are not connected in "
                        "this run. Do not try to reach the machines another way. If the task needs them, say in `blockers` "
                        "that the `ma-env` tools were not connected:",
                        *names,
                    ])
                elif my_envs:
                    lines.extend([
                        "",
                        "## Authorized Remote Environments (`ma-env` MCP)",
                        "These Env nodes are authorized for you through the `ma-env` MCP tools (`list_authorized_envs`, "
                        "`probe_env`, `exec_on_env`). They run outside your command sandbox, so they also work where its "
                        "network is closed:",
                        *names,
                        "For performance measurements (benchmarks, timings), call `exec_on_env` with `exclusive=true` so nothing else runs on that Env meanwhile.",
                    ])
                    if any(
                        e.get("permission") == "exec" and e.get("work_dir") and e not in relayed
                        and (e.get("env_type") or "local") in ("local", *SSH_ENV_TYPES) for e in my_envs
                    ):
                        lines.append(
                            "Move files with `upload_to_env`, `sync_dir_to_env` and `download_from_env` (under the Env's work "
                            "directory); sync code with them instead of pasting it through commands."
                        )
            except Exception:
                # The environment hints are optional, so the executor prompt can still be written.
                logger.debug("Could not add environment policy to the executor prompt", exc_info=True)
        if language_note:
            lines.extend(["", "## Language", language_note])
        prompt_file = artifact_dir / "prompt.md"
        prompt_file.write_text("\n".join(lines), encoding="utf-8")
        return prompt_file

    def _sweep_stale_worktrees(self, *, now: float | None = None) -> list[str]:
        """Every 10 minutes, remove stale worktrees, expired executor session records and old files of conversations."""
        now = time.time() if now is None else now
        if now - self._last_worktree_sweep_ts < WORKTREE_SWEEP_INTERVAL_SEC:
            return []
        self._last_worktree_sweep_ts = now
        max_age_sec = worktree_retention_sec()
        drop_old_files(self.config.local_root)
        try:
            removed = self.workspace.prune_stale_worktrees(
                keep=list(self._live_worktrees.values()), max_age_sec=max_age_sec,
            )
        except Exception as exc:
            print(f"[ma-worker] Stale worktree sweep failed: {exc}", flush=True)
            removed = []
        if removed:
            print(f"[ma-worker] Removed {len(removed)} stale worktree(s)", flush=True)
        for adapter in self.adapters.values():
            try:
                adapter.prune_session_records(self.config.worktrees_dir, max_age_sec)
            except Exception:
                logger.exception("Session record sweep failed for executor %s", adapter.agent_id)
        return removed

    async def process_claimed_task(self, claim_item: dict[str, Any]) -> dict[str, Any]:
        claim_item = self._normalize_claim(claim_item)
        lease_id = claim_item["lease_id"]
        self._active_lease_ids.add(lease_id)
        spec = claim_item.get("task_spec") or {}
        task_id = str(spec.get("task_id") or "")
        self._lease_tasks[lease_id] = task_id
        live_path = self.workspace.claim_path(claim_item)
        if live_path is not None:
            self._live_worktrees[lease_id] = live_path
        try:
            return await self._process_claimed_task(claim_item)
        except Exception as exc:
            # B79: an exception here used to end the asyncio task silently ("Task exception was never
            # retrieved"); the Broker only noticed the lost lease at the next registration. Report it now.
            logger.exception("Processing task %s (lease %s) raised", task_id, lease_id)
            print(f"[ma-worker] Task '{task_id}' failed inside the Worker: {worker_exception_summary(exc)}", flush=True)
            if lease_id in self._reported_leases:
                # The attempt already reported (e.g. cleanup after the report raised): the lease is closed.
                return {"report": None, "broker_response": None, "worktree_path": None, "error": type(exc).__name__}
            return await self._report_worker_exception(claim_item, exc)
        finally:
            self._reported_leases.discard(lease_id)
            self._live_worktrees.pop(lease_id, None)
            self._active_lease_ids.discard(lease_id)
            agent_id = self._claim_executor_id(claim_item)
            if self._inflight.get(agent_id, 0) > 0:
                self._inflight[agent_id] -= 1
            if cli := self._places.pop(lease_id, None):
                self.slots.give_back(self, cli)
            self._lease_tasks.pop(lease_id, None)
            if task_id not in self._lease_tasks.values():
                project_id = self._deferred_cleanups.pop(task_id, None)
                if project_id is not None:
                    try:
                        removed = self.workspace.cleanup_task_worktrees(project_id, task_id)
                        print(f"[ma-worker] Deferred cleanup of dropped {project_id}/{task_id}: removed {removed}", flush=True)
                    except OSError as exc:
                        print(f"[ma-worker] Deferred cleanup of dropped {project_id}/{task_id} failed: {exc}", flush=True)

    async def _verification_programs(self) -> list[str] | None:
        """Read the shared PATH inventory off the event loop."""
        return await asyncio.to_thread(discover_verification_programs, verification_env())

    async def _process_claimed_task(self, claim_item: dict[str, Any]) -> dict[str, Any]:
        """Execute a single claimed TaskSpec end-to-end inside an isolated Worktree."""
        spec = claim_item["task_spec"]
        # F59: programs a project's prepare commands install exist only after they ran, in the worktree.
        issues = [] if prepare_commands(claim_item) else _preflight_issues(spec.get("verification", {}).get("commands", []))
        if issues:
            return await self._report_verification_spec_block(claim_item, issues)

        adapter = self.adapters[spec["target_agent"]]
        try:
            return await self._execute_claimed_task(claim_item, adapter)
        finally:
            self._queue_account_probe(adapter, after_task=True)

    async def _report_verification_spec_block(
        self,
        claim_item: dict[str, Any],
        issues: list[tuple[str, str | None]],
        *,
        worktree: PreparedWorktree | None = None,
        started_at: str | None = None,
    ) -> dict[str, Any]:
        agent_id = claim_item["task_spec"]["target_agent"]
        blockers = normalize_report_blockers(list(dict.fromkeys(
            redact_secrets(reason if program is None else
                           f"verification command {program!r} not found on worker {self.config.node_id}/{agent_id}")
            for reason, program in issues
        )))
        summary = "\n".join(blockers)
        if any(program is not None for _, program in issues):
            summary += '\nUse an available executable or set "shell": true for a shell builtin.'
        return await self._report_before_executor(
            claim_item, status="BLOCKED_NEEDS_DECISION", summary=summary, blockers=blockers,
            worktree=worktree, started_at=started_at,
        )

    async def _report_before_executor(
        self,
        claim_item: dict[str, Any],
        *,
        status: str,
        summary: str,
        blockers: list[str],
        worktree: PreparedWorktree | None,
        started_at: str | None,
    ) -> dict[str, Any]:
        """Report an attempt that ended before its executor started; the executor never touched the worktree."""
        spec = claim_item["task_spec"]
        task_id = spec["task_id"]
        attempt_no = int(claim_item["attempt_no"])
        lease_id = claim_item["lease_id"]
        now = utc_now_iso()
        report = {
            "schema_version": "1.0",
            "idempotency_key": f"{task_id}-a{attempt_no}-{lease_id}",
            "project_id": spec["project_id"],
            "run_id": spec["run_id"],
            "task_id": task_id,
            "attempt_no": attempt_no,
            "lease_id": lease_id,
            "agent_id": spec["target_agent"],
            "status": status,
            "started_at": started_at or now,
            "finished_at": now,
            "local_fix_rounds_used": 0,
            "git": {
                "base_commit": spec["base_commit"],
                "branch": worktree.branch if worktree else claim_item["branch"],
                "head_commit": spec["base_commit"],
                "pushed": False,
                "changed_files": [],
                "diff_stats": {"files_changed": 0, "total_additions": 0, "total_deletions": 0},
            },
            "verification_results": [],
            "hygiene_checks": {"path_policy_passed": False, "secret_scan_passed": False, "diff_size_passed": False},
            "summary": summary[:1500],
            "blockers": blockers,
        }
        if "scope" in spec:
            report["scope_check"] = {"declared": spec["scope"]["paths"], "outside": []}
        validate_payload("task-report.schema.json", report)
        submit_res = await self._submit_report_with_spool(report)
        if worktree is not None:
            self.workspace.cleanup_after_report(
                spec["project_id"], task_id, attempt_no, worktree.path,
                succeeded=False, keep=self._live_worktrees.values(),
            )
        return {"report": report, "broker_response": submit_res, "worktree_path": str(worktree.path) if worktree else None}

    async def _report_worker_exception(self, claim_item: dict[str, Any], exc: Exception) -> dict[str, Any]:
        """Submit a failure report for a claim whose processing raised (B79); never raises itself."""
        summary = worker_exception_summary(exc)
        result: dict[str, Any] = {"report": None, "broker_response": None, "worktree_path": None, "error": summary}
        try:
            spec = claim_item["task_spec"]
            task_id = spec["task_id"]
            attempt_no = int(claim_item["attempt_no"])
            lease_id = claim_item["lease_id"]
            now = utc_now_iso()
            # Status FAILED_ENVIRONMENT, deliberately: the fault is in the Worker or its host (e.g. B78's GBK
            # decoding), not in the executor's work, so it must not burn the task's retry budget the way
            # FAILED_EXECUTOR would. It is still bounded: the Broker counts it against max_environment_retries
            # (then pauses the run), and stops re-dispatching at once when the previous attempt failed with
            # the same signature, sending the task to NEEDS_DECISION for the Brain. A silent lease loss was
            # already handled as an environment retry; this only makes it immediate and visible.
            report = {
                "schema_version": "1.0",
                "idempotency_key": f"{task_id}-a{attempt_no}-{lease_id}-worker-exception",
                "project_id": spec["project_id"],
                "run_id": spec["run_id"],
                "task_id": task_id,
                "attempt_no": attempt_no,
                "lease_id": lease_id,
                "agent_id": spec["target_agent"],
                "status": "FAILED_ENVIRONMENT",
                "started_at": now,
                "finished_at": now,
                "git": {
                    "base_commit": spec["base_commit"],
                    "branch": claim_item.get("branch") or "",
                    "head_commit": spec["base_commit"],
                    "pushed": False,
                    "changed_files": [],
                    "diff_stats": {"files_changed": 0, "total_additions": 0, "total_deletions": 0},
                },
                "verification_results": [],
                "hygiene_checks": {"path_policy_passed": False, "secret_scan_passed": False, "diff_size_passed": False},
                "summary": summary,
                "blockers": [summary],
            }
            validate_payload("task-report.schema.json", report)
        except Exception:
            logger.exception("Could not build the failure report for a claim that raised")
            return result
        result["report"] = report
        result["broker_response"] = await self._submit_report_with_spool(report)
        return result

    async def _execute_claimed_task(self, claim_item: dict[str, Any], adapter: ExecutorAdapter) -> dict[str, Any]:
        spec = claim_item["task_spec"]
        attempt_no = int(claim_item["attempt_no"])
        started_at = utc_now_iso()
        art_dir = self.config.artifacts_dir / spec["project_id"] / spec["task_id"] / f"a{attempt_no}"
        art_dir.mkdir(parents=True, exist_ok=True)

        worktree = await self._prepare_workspace(claim_item, attempt_no)
        project = self._project_setup(claim_item, spec["project_id"])
        if project is not None:
            prepared = await self._prepare_task_project(claim_item, project, worktree)
            # A retry that merged the integration branch with conflicts may hold conflict markers in a lock file;
            # the executor resolves them, and the commands run again before verification.
            if not prepared.passed and not worktree.conflict_paths:
                return await self._report_before_executor(
                    claim_item, status="FAILED_ENVIRONMENT", summary=prepared.summary,
                    blockers=normalize_report_blockers([prepared.summary]),
                    worktree=worktree, started_at=started_at,
                )
        issues = _preflight_issues(
            spec.get("verification", {}).get("commands", []), worktree.path,
            interpreter=project.env.python() if project is not None else None,
        )
        if issues:
            return await self._report_verification_spec_block(
                claim_item, issues, worktree=worktree, started_at=started_at,
            )
        execution = await self._run_executor(claim_item, attempt_no, adapter, worktree, art_dir, project=project)
        return await self._collect_and_publish_deliverable(claim_item, attempt_no, worktree, art_dir, started_at, execution)

    def _project_setup(self, source: dict[str, Any], project_id: str) -> ProjectSetup | None:
        """F59: the project's prepare commands from a claim or merge-check payload, with its cache on this Worker."""
        commands = prepare_commands(source)
        return ProjectSetup(project_env(self.config.local_root, project_id), commands) if commands else None

    async def _prepare_project(
        self, project: ProjectSetup, *, project_id: str, task_id: str, attempt_no: int, worktree_path: Path,
    ) -> PrepareOutcome:
        lock = self._prepare_locks.setdefault(project_id, asyncio.Lock())
        outcome = await run_prepare(
            self.harness, project.env, lock, project_id=project_id, task_id=task_id, attempt_no=attempt_no,
            worktree_path=worktree_path, commands=project.commands,
        )
        if outcome.passed:
            project.pending = False
        return outcome

    async def _prepare_task_project(
        self, claim_item: dict[str, Any], project: ProjectSetup, worktree: PreparedWorktree,
    ) -> PrepareOutcome:
        """Run the prepare commands before the executor starts, renewing the lease meanwhile (a first install is slow)."""
        spec = claim_item["task_spec"]
        task_id = spec["task_id"]
        lease_id = claim_item["lease_id"]
        await self._send_heartbeat(task_id, lease_id, "PREPARING_WORKTREE", f"Running project prepare commands for {task_id}")
        stop_hb = asyncio.Event()
        hb_task = asyncio.create_task(self._heartbeat_loop(task_id, lease_id, stop_hb, stage="PREPARING_WORKTREE"))
        try:
            return await self._prepare_project(
                project, project_id=spec["project_id"], task_id=task_id, attempt_no=int(claim_item["attempt_no"]),
                worktree_path=worktree.path,
            )
        finally:
            stop_hb.set()
            await hb_task

    async def _prepare_workspace(self, claim_item: dict[str, Any], attempt_no: int) -> PreparedWorktree:
        task_id = claim_item["task_spec"]["task_id"]

        lease_id = claim_item["lease_id"]

        async def preparing() -> None:
            await self._send_heartbeat(task_id, lease_id, "PREPARING_WORKTREE", f"Preparing worktree for {task_id}")

        # B74: a first clone over a slow link can take minutes. The git work runs in a thread (see
        # GitWorkspace.prepare), and this loop keeps renewing the lease while it does.
        stop_hb = asyncio.Event()
        hb_task = asyncio.create_task(self._heartbeat_loop(task_id, lease_id, stop_hb, stage="PREPARING_WORKTREE"))
        try:
            return await self.workspace.prepare(claim_item, attempt_no, preparing)
        finally:
            stop_hb.set()
            await hb_task

    async def _deliver_topology(
        self, claim_item: dict[str, Any], adapter: ExecutorAdapter, worktree: PreparedWorktree,
    ) -> str | None:
        """Put the canvas topology where the agent's CLI reads instructions (U5); return it if the prompt must carry it."""
        block = str(claim_item.get("topology_block") or "").strip()
        if not block:
            return None
        spec = claim_item["task_spec"]
        if adapter.instruction_file:
            delivery = write_instruction_file(worktree.path, adapter.instruction_file, block, git_required=True)
            if delivery.written:
                await self._send_heartbeat(
                    spec["task_id"], claim_item["lease_id"], "PREPARING_WORKTREE",
                    f"Topology written to {adapter.instruction_file} in the worktree",
                )
                return None
            message = f"Topology sent in the task prompt: {delivery.reason}"
        else:
            message = "Topology sent in the task prompt: this executor has no instruction file"
        await self._send_heartbeat(spec["task_id"], claim_item["lease_id"], "PREPARING_WORKTREE", message)
        return block

    async def _run_executor(
        self,
        claim_item: dict[str, Any],
        attempt_no: int,
        adapter: ExecutorAdapter,
        worktree: PreparedWorktree,
        art_dir: Path,
        *,
        project: ProjectSetup | None = None,
    ) -> _ExecutionResult:
        spec = claim_item["task_spec"]
        task_id = spec["task_id"]
        lease_id = claim_item["lease_id"]
        guardrails = claim_item.get("project_guardrails", {})
        ctx_pack = spec.get("context_pack") or {}
        output_summary_path = art_dir / "executor-summary.json"
        source_folders = [str(folder) for folder in claim_item.get("source_folders") or []]
        level = _claim_level(claim_item)

        topology = await self._deliver_topology(claim_item, adapter, worktree)
        # F56: the project's task language, repeated with every fix round's (English) feedback.
        language_note = task_language_note(claim_item.get("task_language"))
        prompt_file = self._render_prompt_file(
            task_spec=spec,
            executor_type=adapter.executor_type,
            worktree_path=worktree.path,
            artifact_dir=art_dir,
            output_summary_path=output_summary_path,
            topology_block=topology,
            permission_level=level,
            language_note=language_note,
            env_tools=self._env_tools_attached(adapter, spec["sandbox_mode"]),
            source_folders=source_folders,
        )

        limits = spec.get("execution_limits", {})
        timeout_sec = int(limits.get("timeout_sec", guardrails.get("default_task_timeout_sec", 1200)))
        local_fix_limit = (
            0 if spec["sandbox_mode"] == "read-only"
            else int(limits.get("local_fix_rounds", guardrails.get("local_fix_rounds", 2)))
        )
        followup = str(ctx_pack.get("followup_prompt") or "")
        if (claim_item.get("task_context") or {}).get("spec_amended") and ctx_pack.get("resume_session_id"):
            # Send the updated task instructions along with the feedback when resuming a session after an amendment.
            followup = prompt_file.read_text(encoding="utf-8")  # ends with the language note already
        elif followup:
            # A resumed session gets only this text: repeat the task language after the Broker's feedback (F56), and
            # the source folders and the permission level, which may have changed since.
            if level:
                followup = f"{followup}\n\n{permission_note(level)}"
            if source_folders and spec["sandbox_mode"] != "read-only":
                followup = f"{followup}\n\nOnly changes inside {_folder_names(source_folders)} can be delivered."
            if language_note and not worktree.merge_commit:
                followup = f"{followup}\n\n{language_note}"

        env_lock_context = self._env_lock_context_for(
            str(spec["target_agent"]), task_id=task_id, lease_id=lease_id, attempt_no=attempt_no,
        )
        invocation = ExecutionInvocation(
            task_id=task_id,
            attempt_no=attempt_no,
            lease_id=lease_id,
            worktree_path=worktree.path,
            prompt_file=prompt_file,
            output_summary_path=output_summary_path,
            artifact_dir=art_dir,
            sandbox_mode=spec["sandbox_mode"],
            timeout_sec=timeout_sec,
            title=spec["title"],
            resume_session_id=str(ctx_pack.get("resume_session_id") or ""),
            followup_prompt=followup,
            task_spec=spec,
            # B63: `ma-env` travels with the task (only when its agent holds an Env), not in the CLI's global config.
            env_mcp=(
                self._env_mcp_for_agent(
                    str(spec["target_agent"]), worktree=worktree.path, lock_context=env_lock_context,
                )
                if getattr(adapter, "per_task_env_mcp", False) else None
            ),
            env_lock_context=env_lock_context,
            project_env=project.env.env() if project is not None else {},
            project_python=(project.env.python() or "") if project is not None else "",
            reasoning_effort=str((claim_item.get("model_choice") or {}).get("reasoning_effort") or ""),
            permission_level=level,
        )
        if worktree.merge_commit:
            merge_feedback = []
            if worktree.conflict_paths:
                merge_feedback.extend([
                    "Git left a merge in progress with conflicts in these files:",
                    *[f"- {path!r}" for path in worktree.conflict_paths],
                ])
            merge_feedback.extend([
                "Resolve any conflicts while preserving the task's intent and the integration changes.",
                _MERGE_RESOLUTION_INSTRUCTION,
                "Leave the merge uncommitted for the Worker.",
            ])
            if level and invocation.resume_session_id and not followup:
                merge_feedback += ["", permission_note(level)]
            feedback = "\n".join([*merge_feedback, *([language_note] if language_note else [])])
            invocation.followup_prompt = "\n\n".join(filter(None, (followup, feedback)))
            prompt_file.write_text(fresh_followup_prompt(invocation, feedback), encoding="utf-8")

        self._progress[task_id] = ExecutionProgress(worktree.path, spec["base_commit"])
        stop_hb = asyncio.Event()
        hb_task = asyncio.create_task(self._heartbeat_loop(task_id, lease_id, stop_hb))
        handle: ExecutionHandle | None = None
        retry_not_before: str | None = None
        fix_rounds_used = 0
        verify_outcome = VerificationRunOutcome(all_required_passed=True)
        hygiene: HygieneResult | None = None
        exec_failed_status: str | None = None
        transcript_lines: list[str] = []
        if level:
            transcript_lines.append(f"[{utc_now_iso()[11:19]}] (EXECUTING_AGENT) Permission level: {level}")
            logger.info("Task %s attempt %s runs at permission level %s", task_id, attempt_no, level)
        usage: dict[str, Any] = {}
        skills: dict[str, Files] = {}
        skills_run = self.config.local_root / "skills" / "runs" / lease_id

        async def give_skills() -> Path | None:
            return await asyncio.to_thread(lay_out, skill_cli(adapter), skills, run_dir=skills_run, workdir=worktree.path)

        try:
            try:
                skills = await self._fetch_skills(claim_item.get("skills") or [])
                invocation.skills_dir = await give_skills()
            except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, LookupError) as exc:
                raise ExecutorEnvironmentError(english(msg("skills.not_fetched", error=str(exc)[:300]))) from exc
            if worktree.merge_commit and invocation.resume_session_id:
                previous = ExecutionHandle(
                    execution_id=lease_id, agent_id=spec["target_agent"], invocation=invocation,
                    backend_ref={"session_id": invocation.resume_session_id},
                )
                handle = await adapter.send_followup(previous, invocation.followup_prompt)
            else:
                handle = await adapter.start(invocation)
            self._active_handles[task_id] = handle
            exec_failed_status = await self._consume_adapter_events(
                adapter, handle, task_id, lease_id, transcript_lines=transcript_lines
            )
            _take_round_usage(handle, usage)

            if exec_failed_status is None:
                # Verification and hygiene share the fix budget while the executor lease stays active.
                commands = spec.get("verification", {}).get("commands", [])
                while True:
                    if level and _stopped_for_permission(await adapter.collect_summary(handle), level):
                        break  # the work is unfinished on purpose: checks and fix rounds would only spend time on it
                    merge_failure = self.workspace.merge_failure(spec, worktree)
                    if not merge_failure:
                        verify_outcome = await self._verify_task(invocation, spec["project_id"], commands, project=project)
                        if verify_outcome.spec_blockers:
                            break
                        if verify_outcome.all_required_passed:
                            hygiene = self.workspace.check_hygiene(claim_item, worktree)
                            if hygiene.all_passed:
                                break
                    if fix_rounds_used >= local_fix_limit:
                        break
                    fix_rounds_used += 1
                    self._progress[task_id].fix_round = fix_rounds_used
                    if merge_failure:
                        failed_details = f"{merge_failure}\n{_MERGE_RESOLUTION_INSTRUCTION}"
                    elif hygiene is not None:
                        findings = self.workspace.hygiene_report(hygiene)["findings"]
                        failed_details = "Worker hygiene checks failed. Fix the findings below."
                        if not hygiene.secret_scan_passed:
                            failed_details += " Use runtime variables for credentials instead of literal values in added lines."
                        if source_folders and any(f.get("reason") == "outside_allowed_paths" for f in findings):
                            failed_details += (
                                f" Only {_folder_names(source_folders)} can be delivered: move what lies outside the "
                                "paths this task may change into them, or remove it."
                            )
                        failed_details += "\n" + json.dumps(findings, ensure_ascii=False)
                    else:
                        failed_details = VERIFY_FIX_INTRO + "\n\n" + "\n\n".join(
                            (f"[{r['name']}] not run\n{r['output_tail']}" if r.get("skipped") else
                             f"[{r['name']}] exit={r['exit_code']}\n{r['cmd']}\n"
                             f"{r['output_tail'] or '(no output)'}")
                            for r in verify_outcome.results
                            if not r["passed"]
                        )
                    if language_note:
                        failed_details += "\n\n" + language_note
                    hygiene = None  # The follow-up may change the worktree.
                    await self._send_heartbeat(
                        task_id,
                        lease_id,
                        "EXECUTING_AGENT",
                        f"Local fast-fix round {fix_rounds_used}/{local_fix_limit}",
                    )
                    if skills:
                        await give_skills()
                    handle = await adapter.send_followup(handle, failed_details)
                    self._active_handles[task_id] = handle
                    exec_failed_status = await self._consume_adapter_events(
                        adapter, handle, task_id, lease_id, transcript_lines=transcript_lines
                    )
                    _take_round_usage(handle, usage)
                    if exec_failed_status is not None:
                        break

            summary_obj = (
                await adapter.collect_summary(handle)
                if handle is not None
                else ExecutorOutputSummary(executor_status="FAILED_EXECUTOR", summary="Adapter failed to start")
            )
        except ExecutorEnvironmentError as exc:
            exec_failed_status = "FAILED_ENVIRONMENT"
            summary_obj = ExecutorOutputSummary(executor_status=exec_failed_status, summary=str(exc))
            retry_not_before = self._quota_retry_not_before(adapter, handle)
        except Exception as exc:
            exec_failed_status = "FAILED_EXECUTOR"
            summary_obj = ExecutorOutputSummary(executor_status="FAILED_EXECUTOR", summary=f"Execution error: {exc}"[:1500])
            transcript_lines.append(f"[error] {exc}")
        finally:
            if skills:
                await asyncio.to_thread(shutil.rmtree, skills_run, ignore_errors=True)
            _take_round_usage(handle, usage)
            stop_hb.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
            self._active_handles.pop(task_id, None)
            self._progress.pop(task_id, None)

        return _ExecutionResult(
            executor_stopped=exec_failed_status != "TIMED_OUT" or _executor_tree_stopped(handle),
            summary=summary_obj,
            verification=verify_outcome,
            hygiene=hygiene,
            prompt_file=prompt_file,
            transcript_lines=transcript_lines,
            fix_rounds_used=fix_rounds_used,
            usage=usage,
            failed_status=exec_failed_status,
            retry_not_before=retry_not_before,
            environment_failure=(
                handle.backend_ref.get("environment_failure") if handle is not None and fix_rounds_used == 0 else None
            ),
        )

    async def _verify_task(
        self,
        invocation: ExecutionInvocation,
        project_id: str,
        commands: list[dict[str, Any]],
        *,
        project: ProjectSetup | None = None,
    ) -> VerificationRunOutcome:
        task_id = invocation.task_id
        tracker = self._progress.get(task_id)
        self._verification_progress[task_id] = None

        def note_verification(progress: dict[str, Any]) -> None:
            previous = self._verification_progress[task_id]
            if tracker is not None and progress["tail"] != (previous or {}).get("tail", ""):
                tracker.note_event("")
            self._verification_progress[task_id] = progress

        try:
            await self._send_heartbeat(task_id, invocation.lease_id, "VERIFYING", "Running Verification Harness")
            if project is not None and project.pending:
                # Deferred past a conflicted merge: failing now is the executor's to fix, like a failed check.
                prepared = await self._prepare_project(
                    project, project_id=project_id, task_id=task_id, attempt_no=invocation.attempt_no,
                    worktree_path=invocation.worktree_path,
                )
                if not prepared.passed:
                    return VerificationRunOutcome(all_required_passed=False, results=[
                        {**r, "name": r["name"] if r["name"].startswith("prepare: ") else f"prepare: {r['name']}"}
                        for r in prepared.results
                    ])
            return await self.harness.run_checks(
                project_id=project_id,
                task_id=task_id,
                attempt_no=invocation.attempt_no,
                worktree_path=invocation.worktree_path,
                commands=commands,
                on_progress=note_verification,
                extra_env=project.env.env() if project is not None else None,
                interpreter=project.env.python() if project is not None else None,
            )
        finally:
            self._verification_progress.pop(task_id, None)

    async def _collect_and_publish_deliverable(
        self,
        claim_item: dict[str, Any],
        attempt_no: int,
        worktree: PreparedWorktree,
        art_dir: Path,
        started_at: str,
        execution: _ExecutionResult,
    ) -> dict[str, Any]:
        spec = claim_item["task_spec"]
        project_id = spec["project_id"]
        run_id = spec["run_id"]
        task_id = spec["task_id"]
        lease_id = claim_item["lease_id"]
        agent_id = spec["target_agent"]

        async def pushing() -> None:
            await self._send_heartbeat(task_id, lease_id, "PUSHING", f"Pushing branch {worktree.branch}")

        merge_failure = self.workspace.merge_failure(spec, worktree, stage_resolved=execution.executor_stopped)
        hygiene = execution.hygiene or self.workspace.check_hygiene(claim_item, worktree)
        head_commit, pushed = spec["base_commit"], False
        if not merge_failure:
            # B130: the push can take minutes over a slow link; keep renewing the lease while it runs (the git
            # work is in a thread, see GitWorkspace.publish). Without this the lease expired mid-push, the Broker
            # refused the push and the report, and the whole attempt was lost.
            stop_hb = asyncio.Event()
            hb_task = asyncio.create_task(self._heartbeat_loop(task_id, lease_id, stop_hb, stage="PUSHING"))
            try:
                head_commit, pushed = await self.workspace.publish(
                    spec, worktree, hygiene, execution.failed_status, pushing,
                    executor_stopped=execution.executor_stopped,
                )
            except UnresolvedMergeError as exc:
                merge_failure = str(exc)
            finally:
                stop_hb.set()
                await hb_task
        summary_obj = execution.summary
        verify_outcome = execution.verification
        if verify_outcome.spec_blockers:
            final_status = "BLOCKED_NEEDS_DECISION"
        elif merge_failure and execution.failed_status in (None, "FAILED_EXECUTOR"):
            final_status = "FAILED_VERIFICATION"
        elif execution.failed_status is not None:
            final_status = execution.failed_status
        elif summary_obj.executor_status == "BLOCKED_NEEDS_DECISION":
            final_status = "BLOCKED_NEEDS_DECISION"
        elif not hygiene.all_passed:
            final_status = "FAILED_HYGIENE"
        elif not verify_outcome.all_required_passed:
            final_status = "FAILED_VERIFICATION"
        else:
            final_status = "SUCCESS"

        # Persist execution transcript & upload prompt + transcript + verification logs to Broker
        extra_trace_files: list[tuple[Path, str]] = []
        if execution.prompt_file.is_file():
            extra_trace_files.append((execution.prompt_file, "trace"))
        if execution.transcript_lines:
            transcript_file = art_dir / "transcript.log"
            transcript_file.write_text("\n".join(execution.transcript_lines), encoding="utf-8")
            extra_trace_files.append((transcript_file, "trace"))
        for lf in verify_outcome.log_files:
            extra_trace_files.append((lf, "build_log"))
        uploaded_artifacts = []
        if final_status != "FAILED_ENVIRONMENT":
            uploaded_artifacts = await self._upload_artifacts_typed(project_id, task_id, attempt_no, extra_trace_files)
        log_artifact_ids = {a["filename"]: a["artifact_id"] for a in uploaded_artifacts if a["kind"] == "build_log"}
        for result in verify_outcome.results:
            filename = result.pop("full_log_artifact_id", None)
            if filename in log_artifact_ids:
                result["full_log_artifact_id"] = log_artifact_ids[filename]

        if verify_outcome.spec_blockers:
            summary = "\n".join(verify_outcome.spec_blockers)
        elif final_status == "FAILED_VERIFICATION" and merge_failure:
            summary = merge_failure
        else:
            summary = summary_obj.summary
        worker_blockers = list(verify_outcome.spec_blockers)
        if merge_failure:
            worker_blockers.append(merge_failure)
        if not execution.executor_stopped:
            worker_blockers.append(
                "Executor processes were still running after the timeout; the unfinished changes were not pushed."
            )
        report = {
            "schema_version": "1.0",
            "idempotency_key": f"{task_id}-a{attempt_no}-{lease_id}",
            "project_id": project_id,
            "run_id": run_id,
            "task_id": task_id,
            "attempt_no": attempt_no,
            "lease_id": lease_id,
            "agent_id": agent_id,
            "status": final_status,
            "started_at": started_at,
            "finished_at": utc_now_iso(),
            "local_fix_rounds_used": execution.fix_rounds_used,
            "git": self.workspace.git_report(spec["base_commit"], worktree.branch, head_commit, pushed, hygiene),
            "verification_results": verify_outcome.results,
            "hygiene_checks": self.workspace.hygiene_report(hygiene),
            "summary": (summary or f"Completed with status {final_status}")[:1500],
            "review_findings": normalize_report_findings(summary_obj.review_findings),
            "blockers": normalize_report_blockers(worker_blockers + summary_obj.blockers),
            "artifacts": uploaded_artifacts,
        }
        if final_status == "BLOCKED_NEEDS_DECISION" and _stopped_for_permission(summary_obj, _claim_level(claim_item)):
            report["needs_permission"] = summary_obj.needs_permission
        if claim_item.get("report_details") and spec.get("task_type") in READ_ONLY_TASK_TYPES:
            if details := _report_details(art_dir / "executor-summary.json", report["summary"]):
                report["details"] = details
        if "scope" in spec:
            report["scope_check"] = self.workspace.scope_check(spec["scope"]["paths"], hygiene)
        if final_status == "FAILED_ENVIRONMENT":
            if execution.environment_failure:
                report["environment_failure"] = execution.environment_failure
            elif execution.retry_not_before:
                report["retry_not_before"] = execution.retry_not_before
        if execution.usage:
            report["metrics"] = dict(execution.usage)
        if summary_obj.session_id:
            report["session_id"] = summary_obj.session_id[:128]
        if summary_obj.model:
            report["model"] = summary_obj.model[:128]
        if summary_obj.reasoning_effort:
            report["reasoning_effort"] = summary_obj.reasoning_effort[:32]
        validate_payload("task-report.schema.json", report)
        submit_res = await self._submit_report_with_spool(report)

        self.workspace.cleanup_after_report(
            project_id, task_id, attempt_no, worktree.path,
            succeeded=final_status == "SUCCESS", keep=self._live_worktrees.values(),
        )
        return {"report": report, "broker_response": submit_res, "worktree_path": str(worktree.path)}

    async def _consume_adapter_events(
        self,
        adapter: ExecutorAdapter,
        handle: ExecutionHandle,
        task_id: str,
        lease_id: str,
        *,
        transcript_lines: list[str] | None = None,
    ) -> str | None:
        async with aclosing(adapter.stream_events(handle)) as stream:
            async for evt in stream:
                tracker = self._progress.get(task_id)
                if tracker is not None:
                    tracker.note_event(evt.message)
                if evt.message and transcript_lines is not None:
                    ts = utc_now_iso()[11:19]
                    transcript_lines.append(f"[{ts}] ({evt.stage or evt.kind}) {evt.message}")
                if evt.kind == "progress":
                    await self._send_heartbeat(task_id, lease_id, evt.stage, evt.message)
                elif evt.kind == "cancelled":
                    return "CANCELLED"
                elif evt.kind == "failed":
                    if evt.stage == "FAILED_ENVIRONMENT":
                        raise ExecutorEnvironmentError(evt.message)
                    if evt.stage == "TIMED_OUT":
                        return "TIMED_OUT"
                    return "FAILED_EXECUTOR"
        return None

    def _quota_retry_not_before(self, adapter: ExecutorAdapter, handle: ExecutionHandle | None) -> str | None:
        """When an executor stopped on its usage limit: the time the limit lifts, if known (B18)."""
        ref = handle.backend_ref if handle is not None else {}
        if not ref.get("quota_exhausted"):
            return None
        if ref.get("retry_not_before"):
            return str(ref["retry_not_before"])
        return self._exhausted_window_reset(adapter)

    def _exhausted_window_reset(self, adapter: ExecutorAdapter) -> str | None:
        """When the provider named no time: the earliest reset of the account probe's exhausted windows."""
        account = self._accounts.get(adapter) or {}
        resets = [
            str(window["resets_at"])
            for window in account.get("windows", [])
            if window.get("resets_at") and window.get("remaining_percent") is not None and window["remaining_percent"] <= 0
        ]
        return min(resets) if resets else None

    async def _upload_artifacts_typed(
        self,
        project_id: str,
        task_id: str,
        attempt_no: int,
        files_with_kind: list[tuple[Path, str]],
    ) -> list[dict[str, Any]]:
        uploaded: list[dict[str, Any]] = []
        async with self._broker_client() as client:
            for lf, kind in files_with_kind:
                if not lf.is_file() or lf.stat().st_size > self.config.max_artifact_bytes:
                    continue
                try:
                    resp = await self._broker_request(
                        "artifacts",
                        client.post(
                            f"/api/v1/worker/tasks/{task_id}/artifacts",
                            headers={"Authorization": f"Bearer {self._worker_token}"},
                            data={"project_id": project_id, "attempt_no": str(attempt_no), "kind": kind},
                            files={"file": (lf.name, lf.read_bytes(), "text/plain")},
                        ),
                    )
                    if resp.status_code == 200:
                        uploaded.append(resp.json())
                except Exception:
                    continue
        return uploaded

    async def _send_heartbeat(self, task_id: str, lease_id: str, stage: str, message: str = "") -> None:
        payload: dict[str, Any] = {"lease_id": lease_id, "stage": stage, "message": message}
        tracker = self._progress.get(task_id)
        if tracker is not None and (stage == "EXECUTING_AGENT" or (
            stage == "VERIFYING" and task_id in self._verification_progress
        )):
            try:
                payload["progress"] = await tracker.snapshot()
            except Exception:
                logger.debug("Could not summarise progress for task %s", task_id, exc_info=True)
        # Verification can start while the periodic heartbeat is awaiting worktree statistics.
        if stage in ("EXECUTING_AGENT", "VERIFYING") and task_id in self._verification_progress:
            payload["stage"] = "VERIFYING"
            verification = self._verification_progress[task_id]
            if verification is not None:
                payload.setdefault("progress", {})["verification"] = verification
        try:
            async with self._broker_client(8.0) as client:
                resp = await self._post_signed(
                    client,
                    f"/api/v1/worker/tasks/{task_id}/heartbeat",
                    payload,
                    accepted_status=(409,),
                )
        except Exception:
            return
        if resp.status_code == 409:
            # The Broker no longer recognises this lease (cancelled, expired or reassigned): stop the executor
            # instead of letting it keep spending tokens on work nobody will accept.
            await self._cancel_active_execution(task_id, f"Lease no longer valid: {resp.text[:200]}")

    async def _cancel_active_execution(self, task_id: str, reason: str) -> None:
        handle = self._active_handles.get(task_id)
        if handle is None or handle.cancelled:
            return
        adapter = self.adapters.get(handle.agent_id)
        if adapter is None:
            return
        try:
            await adapter.cancel(handle, reason)
        except Exception:
            # The heartbeat or executor cleanup can still stop the attempt.
            logger.debug("Could not cancel execution for task %s", task_id, exc_info=True)

    async def _heartbeat_loop(
        self, task_id: str, lease_id: str, stop_evt: asyncio.Event, *, stage: str = "EXECUTING_AGENT",
    ) -> None:
        while not stop_evt.is_set():
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=self.config.heartbeat_interval_sec)
            except asyncio.TimeoutError:
                await self._send_heartbeat(task_id, lease_id, stage, "")

    async def _upload_artifacts(
        self,
        project_id: str,
        task_id: str,
        attempt_no: int,
        log_files: list[Path],
    ) -> list[dict[str, Any]]:
        return await self._upload_artifacts_typed(
            project_id, task_id, attempt_no, [(path, "build_log") for path in log_files],
        )

    async def _submit_report_with_spool(self, report: dict[str, Any]) -> dict[str, Any]:
        spool_file = self.config.spool_dir / f"report-{report['task_id']}-a{report['attempt_no']}-{int(time.time())}.json"
        self._reported_leases.add(report["lease_id"])
        try:
            async with self._broker_client() as client:
                resp = await self._post_signed(client, f"/api/v1/worker/tasks/{report['task_id']}/report", report)
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:
            spool_file.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            return {"spooled": True, "spool_file": str(spool_file), "error": self._broker_error_reason(exc)}

    async def run_once(self) -> list[dict[str, Any]]:
        """Single poll-and-execute pass (ideal for testing and cron/manual runs)."""
        await self.sync_remote_config_and_diagnostics()
        if self._stop_event.is_set():
            return []
        for adapter in self.adapters.values():
            self._queue_account_probe(adapter)
        await self.flush_spooled_reports()
        claimed = await self.claim_available_tasks()
        results = await asyncio.gather(*(self.process_claimed_task(item) for item in claimed))
        # A one-shot Worker can claim tasks while probing, but must upload the result before exiting.
        await asyncio.gather(*(task for task in self._background_tasks if task.get_name() in (
            "probe_node_env", "refresh_account", "refresh_models", "install_cli", "update_cli", "exec_env", "probe_env")))
        return results

    async def run_forever(self) -> None:
        self._loop = asyncio.get_running_loop()
        add_vendor_dirs_to_path()
        await self._prepare_process()
        self._offer_places()
        try:
            await self._poll_until_stopped()
        finally:
            probes = list(self._account_probes.values())
            for probe in probes:
                probe.cancel()
            await asyncio.gather(*probes, return_exceptions=True)
            self._account_probes.clear()
            self._account_probe_pending.clear()
            await self._cancel_model_probes()
            if self._signals is not None:
                self._signals.cancel()
                await asyncio.gather(self._signals, return_exceptions=True)
                self._signals = None

    async def register_initial(self) -> bool:
        """Register before polling and let stop() interrupt both requests and backoff."""
        if self._stop_event.is_set():
            return False
        registration = asyncio.create_task(self._register_with_retry())
        stopped = asyncio.create_task(self._stop_event.wait())
        try:
            await asyncio.wait((registration, stopped), return_when=asyncio.FIRST_COMPLETED)
            if self._stop_event.is_set():
                return False
            await registration
            if not self._startup_env_probe:
                self._startup_env_probe = uuid.uuid4().hex
            return True
        finally:
            registration.cancel()
            stopped.cancel()
            await asyncio.gather(registration, stopped, return_exceptions=True)

    async def _register_with_retry(self) -> None:
        delay = 1.0
        while not self._stop_event.is_set():
            try:
                await self.register_node()
                await self._upgrade.wait_for_result()
                return
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                if isinstance(exc, httpx.HTTPStatusError):
                    retryable = exc.response.is_server_error
                else:
                    retryable = isinstance(exc, httpx.TransportError) and not isinstance(
                        exc, (httpx.UnsupportedProtocol, httpx.LocalProtocolError),
                    )
                if not retryable:
                    address = broker_origin(self.config.broker_url)
                    reason = self._broker_error_reason(exc)
                    advice = "Check the Broker URL and worker configuration before restarting."
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403):
                        advice = "Check worker credentials and node ID, or generate a new pairing command in Studio."
                    raise BrokerStartupError(f"Registration failed at {address}: {reason}. {advice}") from None
            await sleep(random.uniform(delay * 0.8, delay))
            delay = min(delay * 2, REGISTER_RETRY_MAX_SEC)

    async def _poll_until_stopped(self) -> None:
        self.verify_network_baseline()
        if not await self.register_initial():
            return
        address = broker_origin(self.config.broker_url)
        print(f"[ma-worker] Polling {address} every {self.config.poll_interval_sec}s (Ctrl+C to stop)", flush=True)
        while not self._stop_event.is_set():
            self._wake.clear()  # before the pass: a signal during it means another pass
            try:
                await self.sync_remote_config_and_diagnostics()
                if self._stop_event.is_set():
                    break
                if not self._goes_on():
                    raise httpx.ConnectError("The Broker did not answer")
                for adapter in self.adapters.values():
                    self._queue_account_probe(adapter)
                if self._reregister_due or time.time() - self._last_register_ts >= self.config.heartbeat_interval_sec:
                    self._reregister_due = False
                    await self.register_node()
                else:
                    await self.flush_spooled_reports()
                self._sweep_stale_worktrees()
                claimed = await self.claim_available_tasks()
                for item in claimed:
                    spec = item.get("task_spec", {})
                    print(
                        f"[ma-worker] Claimed task '{spec.get('task_id')}' -> worker '{spec.get('target_agent')}' (attempt #{item.get('attempt_no')})",
                        flush=True,
                    )
                    t = asyncio.create_task(self.process_claimed_task(item))
                    self._running_tasks.add(t)
                    t.add_done_callback(self._running_tasks.discard)
            except (httpx.HTTPError, httpx.InvalidURL):
                pass  # Already logged by the Broker request.
            except Exception as exc:
                print(f"[ma-worker] Loop error: {self._broker_error_reason(exc)}", flush=True)
            if self._signals is None and not self._stop_event.is_set():
                self._signals = asyncio.create_task(self._listen_for_signals())
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._pause_sec())
            except asyncio.TimeoutError:
                continue

    async def _listen_for_signals(self) -> None:
        """Let the Broker bring the next poll forward. A signal carries no work and none is needed: without this stream (an
        older Broker, a proxy that holds it back) the Worker polls as often as ever, so its loss is not worth a warning."""
        path = "/api/v1/worker/stream?" + urlencode({"node_id": self.config.node_id})
        delay = SIGNAL_RETRY_SEC
        while True:
            try:
                async with self._broker_client(
                    httpx.Timeout(15.0, read=SIGNAL_SILENCE_SEC),
                ) as client, client.stream("GET", path, headers=self._worker_headers()) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        delay = SIGNAL_RETRY_SEC
                        if line.startswith("event:") and line[6:].strip() not in ("connected", "ping"):
                            self._wake.set()
            except (httpx.HTTPError, httpx.InvalidURL):
                pass
            await asyncio.sleep(random.uniform(delay * 0.8, delay))
            delay = min(delay * 2, REGISTER_RETRY_MAX_SEC)

    def stop(self) -> None:
        self._stop_event.set()
        self._wake.set()

    def wake(self) -> None:
        """Poll now instead of at the next turn. Any thread may call."""
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._wake.set)
            except RuntimeError:  # it has ended
                pass

    async def end_work(self) -> None:
        """Cancel what still runs after `run_forever`, which ends the processes of it, and give every place back."""
        try:
            left = {*self._running_tasks, *self._background_tasks}
            for task in left:
                task.cancel()
            if left:
                await asyncio.wait(left, timeout=WORK_END_SEC)
        finally:
            self.slots.leave(self)


async def pair_with_broker(
    *,
    broker_url: str,
    pairing_token: str,
    node_id: str | None = None,
    local_root: Path | None = None,
    network_mode: str = "local",
    transport: httpx.AsyncBaseTransport | None = None,
    guest: bool = False,
) -> WorkerConfig:
    """Zero-config node onboarding: exchange a one-time pairing token for persistent node credentials. `guest`: this
    process has a Worker of its own, whose Node.js and settings stay as they are."""
    root = (local_root or default_local_root()).resolve()
    if not guest:
        private_node.use(root)
    sys_name = platform.system().lower()
    host_os = "windows" if sys_name.startswith("win") else ("macos" if sys_name == "darwin" else "linux")
    raw_host = (node_id or platform.node() or "worker-node").lower()
    sanitized = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in raw_host).strip("-_")[:28]
    if not sanitized or not sanitized[0].isalnum():
        sanitized = f"node-{uuid.uuid4().hex[:6]}"

    payload = {
        "pairing_token": pairing_token,
        "node_id": sanitized,
        "host_os": host_os,
        "network_mode": network_mode,
        "discovered_tools": await asyncio.to_thread(discover_host_tools),
    }
    async with httpx.AsyncClient(base_url=broker_url.rstrip("/"), transport=transport, timeout=15.0, trust_env=False, verify=broker_tls()) as client:
        resp = await client.post("/api/v1/worker/pair", json=payload)
        resp.raise_for_status()
        data = resp.json()

    creds = {
        "node_id": data["node_id"],
        "broker_url": broker_url.rstrip("/"),
        "worker_token": data["worker_token"],
        "hmac_secret": data["hmac_secret"],
        "network_mode": data.get("network_mode", network_mode),
        "paired_at": utc_now_iso(),
    }
    save_paired_credentials(root, creds)
    return WorkerConfig(
        node_id=creds["node_id"],
        broker_url=creds["broker_url"],
        local_root=root,
        worker_token_ref=f"literal:{creds['worker_token']}",
        hmac_secret_ref=f"literal:{creds['hmac_secret']}",
        network_mode=creds["network_mode"],
        allow_loopback_dev=creds["network_mode"] != "tailscale",
        enabled_executors=data["executors"] if "executors" in data else WorkerConfig().enabled_executors,
    )
