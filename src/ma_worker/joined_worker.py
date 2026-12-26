"""A Worker inside this server that works for another computer (docs: 0.6.0, pairing over Tailscale).

It runs beside the operator's own Worker, on the same CLIs and accounts. What the other computer asks for is limited to the
work itself: nothing it sends installs, updates or signs in anything here, reads or writes a folder of this computer, or
touches what the CLIs have registered for this computer's own projects.
"""

from __future__ import annotations

import asyncio
import re
import shlex
import shutil
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from ma_core.config import WorkerConfig, load_paired_credentials, save_paired_credentials
from ma_core.instruction_files import cli_name
from ma_core.permission_levels import PERMISSION_CAPABILITY
from ma_core.skills import SKILLS_CAPABILITY
from ma_worker.adapters.acp_adapter import AcpAdapter
from ma_worker.adapters.base import ExecutorAdapter
from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
from ma_worker.brain_provision import (
    BRAIN_ID_PATTERN, REQUIRED_TOOLS, build_launch, mcp_handshake, store_brain_token,
)
from ma_worker.daemon import BrokerStartupError, WorkerDaemon
from ma_worker.diagnostics import DiagnosticResult
from ma_worker.discovery import worker_identity
from ma_worker.slots import Slots
from ma_worker.turn_files import files_dir

CONNECTED, UNREACHABLE, REFUSED, REMOVED = "connected", "unreachable", "refused", "removed"
MAX_PAUSE_SEC = 60.0
AWAY_SEC = 2.0

# What the host must say, with a 401 or 403, for this computer to forget it. Without one of these the refusal may as well
# be a clock that is wrong or a server that is being repaired, and the credentials are kept.
REMOVED_REASONS = frozenset({"node_retired", "credentials_revoked"})  # as `ma_core/tailnet_gate.py` has them

CAPABILITIES = (
    "verification.direct_exec", "project.prepare_commands", "brain.review_fetch", "brain.code_copy", "brain.own_folder",
    "brain.turn_stop", "brain.turn_files",
    "task.model_choice", PERMISSION_CAPABILITY, SKILLS_CAPABILITY,
)
# Everything else is refused, also what a later version of the host may add.
ALLOWED_DIAGNOSTICS = frozenset({
    "ping", "probe", "refresh_account", "refresh_models", "smoke_test", "probe_node_env", "probe_env", "exec_env",
    "verify_merge", "cleanup_worktree", "provision_brain", "unprovision_brain", "brain_turn",
})
# These CLIs keep one `ma-broker` for the whole computer, and it belongs to its own projects.
NO_PLANNER = {"agy": "AGY", "cursor": "Cursor"}
AGENT_CLIS = frozenset({"claude", "codex", "agy", "cursor", "cursor-agent", "agent", "gemini"})
# Of the ACP agents, those that read a configuration in which this computer's `ma-broker` or `ma-env` may be registered.
ACP_CLIS = frozenset({*AGENT_CLIS, "codex-acp", "claude-code-acp", "claude-agent-acp"})

_DIRECTION = frozenset("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{1,47}")


def clean_text(value: Any, limit: int) -> str:
    """A text of another computer, for the page: one line, no control or direction characters, not longer than `limit`."""
    text = "".join(ch if ch.isprintable() and ch not in _DIRECTION else " " for ch in str(value or "")[:limit * 4])
    return " ".join(text.split())[:limit]


def removal_reason(response: httpx.Response) -> str | None:
    """The host's explicit word that this computer does not work for it any more; None for any other answer."""
    if response.status_code not in (401, 403):
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    for part in (body, detail):
        if isinstance(part, dict) and part.get("reason") in REMOVED_REASONS:
            return str(part["reason"])
    return None


def guest_refusal(adapter: ExecutorAdapter) -> str:
    """A command of the operator's own loads the CLI's whole configuration, with the tools of this computer's projects."""
    if isinstance(adapter, AcpAdapter):
        words, clis = list(adapter.command), ACP_CLIS
    elif isinstance(adapter, CustomCliAdapter):
        clis = AGENT_CLIS
        try:
            words = [adapter.probe_binary or "", *shlex.split(adapter.command_template)]
        except ValueError:
            words = [adapter.probe_binary or "", *adapter.command_template.split()]
    else:
        return ""
    names = {cli_name(word) for text in words for word in text.split() or [""]}
    if cli := next(iter(sorted(names & clis)), None):
        return (f"A custom command that runs {cli} is not available for another computer: it would load the tools registered "
                "on this computer for its own projects. Use the built-in agent for this CLI, if there is one.")
    return ""


class JoinedWorker(WorkerDaemon):
    home = False

    def __init__(
        self, config: WorkerConfig, *, slots: Slots, on_link: Callable[[str, str], None],
        on_work: Callable[[], None] = lambda: None, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Both are called on the Worker's thread. `on_link` hears how each contact with the host went: a state and a
        reason. `on_work`: a task has come or ended."""
        config.network_mode = "lan"  # whatever the host says: only `ma_core/tailnet.py` runs Tailscale's CLI
        config.enabled_executors = []  # the host names them; a default would be offered to it first
        self._on_link, self._on_work = on_link, on_work
        self._link = ""
        self._failures = 0
        self._unregistered = False  # the host refused the last registration; it may still answer other requests
        self._holding = False
        self._asking = False
        self._turns: dict[str, asyncio.Future[bool]] = {}  # by planner
        self._work: dict[str, dict[str, str]] = {}  # what the page shows of each task, by lease
        super().__init__(config, slots=slots, transport=transport)
        self.adapters = {}  # `adapters or ...` above reads an empty configuration as none

    # --- what the host may ask for -----------------------------------------------------------------------------------

    def _build_adapters(self, config: WorkerConfig) -> dict[str, ExecutorAdapter]:
        adapters = super()._build_adapters(config)
        for adapter in adapters.values():
            adapter.guest = True
            adapter.refused = guest_refusal(adapter)
        return adapters

    def _identity(self) -> dict[str, Any]:
        return {**worker_identity(), "worker_capabilities": list(CAPABILITIES)}

    async def _prepare_process(self) -> None:
        """Node.js for the CLIs stays the built-in Worker's."""

    def _provision_env_mcp_for_local_clis(self, *, force: bool = False) -> tuple[list[dict[str, Any]], list[str]]:
        return [], []

    def _refusal(self, diag: dict[str, Any]) -> tuple[str, str] | None:
        kind = diag.get("kind")
        payload = diag.get("payload") or {}
        if kind not in ALLOWED_DIAGNOSTICS:
            return "joined_computer", f"This computer only works for you: it does not accept '{str(kind)[:40]}' from another computer"
        if kind in ("provision_brain", "brain_turn"):
            cli = str(payload.get("cli_type" if kind == "provision_brain" else "cli") or "").lower()
            adapter = self.adapters.get(diag.get("agent_id") or "")
            cli = cli or (adapter.executor_type if adapter is not None else "")
            if cli in NO_PLANNER:
                return "joined_planner", (
                    f"{NO_PLANNER[cli]} cannot plan for another computer: it has one set of planner tools per computer, "
                    "which belongs to that computer's own projects. Choose Claude Code, Codex or DeepSeek Harness."
                )
            if not BRAIN_ID_PATTERN.fullmatch(str(payload.get("brain_id") or "")):
                return "invalid", "Invalid planner request"
            if kind == "brain_turn" and not self._brain_token(str(payload["brain_id"])).is_file():
                return "not_activated", "This planner was not set up on this computer. Set it up again in its card."
        # These become names of folders.
        named = [payload] if kind in ("cleanup_worktree", "verify_merge") else payload.get("review") or []
        if not all(_ID.fullmatch(str(item.get(name) or "")) for item in named for name in ("project_id", "task_id")):
            return "invalid", "Invalid project or task ID"
        return None

    def _normalize_claim(self, claim_item: dict[str, Any]) -> dict[str, Any]:  # type: ignore[override]
        spec = claim_item.get("task_spec") or {}
        if not all(_ID.fullmatch(str(spec.get(name) or "")) for name in ("project_id", "task_id")):
            raise ValueError("The other computer sent a task with an invalid ID")  # they become folder names
        return super()._normalize_claim(claim_item)

    # --- a planner of the host on this computer ----------------------------------------------------------------------

    def _brain_token(self, brain_id: str) -> Any:
        return self.config.local_root / "brain_tokens" / brain_id

    async def _diag_provision_brain(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """Keep the planner's token and try it. Nothing is registered in a CLI: each turn brings its tools along, and the
        host's address is the one this computer knows, since the host may only know its own loopback address."""
        payload = diag.get("payload") or {}
        profile = await self.adapters[diag["agent_id"]].probe() if diag.get("agent_id") in self.adapters else None
        if profile is None or profile.health == "OFFLINE":
            return self._check(result, "agent", False, (profile and profile.health_detail) or "This agent is not on this computer")
        token = str(payload.get("brain_token") or "")
        if not token:
            return self._check(result, "brain_token", False, "The planner's token is missing")
        path = await asyncio.to_thread(store_brain_token, self.config.local_root, str(payload["brain_id"]), token)
        self._check(result, "brain_token", True, f"Planner '{payload['brain_id']}' set up for managed turns on this computer")
        launch = build_launch(broker_url=self.config.broker_url, token_file=path)
        shake = await asyncio.to_thread(mcp_handshake, launch, call_tool="list_projects")
        tools = shake.get("tools") or []
        missing = [name for name in REQUIRED_TOOLS if name not in tools]
        call = shake.get("tool_call") or {}
        self._check(result, "mcp_handshake", bool(shake.get("ok")) and not missing,
                    f"{len(tools)} tools" if shake.get("ok") else f"{shake.get('stage')}: {shake.get('error')}")
        self._check(result, "broker_round_trip", bool(call.get("ok")),
                    "list_projects reached the host" if call.get("ok") else "list_projects failed")
        return all(check["passed"] for check in result.checks)

    @staticmethod
    def _check(result: DiagnosticResult, name: str, passed: bool, detail: str) -> bool:
        result.checks.append({"name": name, "passed": passed, "detail": detail[:500]})
        return passed

    async def _diag_unprovision_brain(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """The registrations the host names are not looked at: this Worker made none."""
        brain_id = str((diag.get("payload") or {}).get("brain_id") or "")
        if not BRAIN_ID_PATTERN.fullmatch(brain_id):
            return self._check(result, "brain_token", False, "Invalid planner ID")
        self._brain_token(brain_id).unlink(missing_ok=True)
        await asyncio.to_thread(shutil.rmtree, files_dir(self.config.local_root, brain_id), ignore_errors=True)
        if (turn := self._turns.get(brain_id)) is not None:
            turn.cancel()  # its CLI can reach the host no more and would only use up quota
        return self._check(result, "brain_token", True, f"Planner '{brain_id}' removed from this computer")

    async def _diag_brain_turn(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        payload = dict(diag["payload"])
        folder = (self.config.local_root / "brains" / payload["brain_id"]).resolve()
        folder.mkdir(parents=True, exist_ok=True)
        payload.update(workdir=str(folder), broker_url=self.config.broker_url)
        turn = asyncio.ensure_future(super()._diag_brain_turn({**diag, "payload": payload}, result))
        self._turns[payload["brain_id"]] = turn
        try:
            return await turn
        except asyncio.CancelledError:
            if (this := asyncio.current_task()) is not None and this.cancelling():
                raise  # the whole Worker ends
            detail = "This planner was removed from this computer"
            result.extra.update(turn_state="FAILED", turn_detail=detail, session_id=payload.get("session_id"))
            return self._check(result, "brain_turn", False, detail)
        finally:
            self._turns.pop(payload["brain_id"], None)

    # --- the link to the host ----------------------------------------------------------------------------------------

    def _tell(self, state: str, reason: str = "") -> None:
        self._link = state
        self._failures = 0 if state == CONNECTED else self._failures + 1
        self._on_link(state, reason)

    async def _broker_request(
        self, operation: str, request: Awaitable[httpx.Response], *, accepted_status: tuple[int, ...] = (),
    ) -> httpx.Response:
        try:
            response = await super()._broker_request(operation, request, accepted_status=accepted_status)
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            if operation in ("register", "config"):
                self._tell(UNREACHABLE, type(exc).__name__)
            raise
        if operation in ("register", "config"):
            if operation == "register":
                self._unregistered = response.is_client_error
            if response.is_success:
                if not self._unregistered:
                    self._tell(CONNECTED)
            elif reason := removal_reason(response):
                self._tell(REMOVED, reason)
                self.stop()
            elif response.is_client_error:
                self._tell(REFUSED, f"HTTP {response.status_code}")
            else:
                self._tell(UNREACHABLE, f"HTTP {response.status_code}")
        return response

    async def _register_with_retry(self) -> None:
        """The first registration may be refused for a while as any later one may; the loop below asks again."""
        try:
            await super()._register_with_retry()
        except BrokerStartupError:
            if self._link != REFUSED:
                raise

    def _pause_sec(self) -> float:
        return min(self.config.poll_interval_sec * 2 ** min(self._failures, 10), MAX_PAUSE_SEC)

    def _goes_on(self) -> bool:
        # While it holds or is refused, only the registration further on tells how the host stands to this computer.
        return (self._holding or self._unregistered or self._link == CONNECTED) and super()._goes_on()

    async def sync_remote_config_and_diagnostics(self) -> list[dict[str, Any]]:
        # Asking for the configuration also hands out planner turns and merge checks.
        if self._holding:
            return []
        self._asking = True
        try:
            return await super().sync_remote_config_and_diagnostics()
        finally:
            self._asking = False

    async def claim_available_tasks(self) -> list[dict[str, Any]]:
        if self._holding or self._link != CONNECTED:
            return []
        self._asking = True
        try:
            return await super().claim_available_tasks()
        finally:
            self._asking = False

    async def process_claimed_task(self, claim_item: dict[str, Any]) -> dict[str, Any]:
        spec = claim_item["task_spec"]
        lease_id = claim_item["lease_id"]
        self._work[lease_id] = {
            "task_id": str(spec["task_id"]), "title": clean_text(spec.get("title"), 200), "project": str(spec["project_id"]),
        }
        self._on_work()
        try:
            return await super().process_claimed_task(claim_item)
        finally:
            self._work.pop(lease_id, None)
            self._on_work()

    async def end_work(self) -> None:
        """Then tell the host, which otherwise takes this computer for present until it has been silent for long."""
        await super().end_work()
        if self._link != CONNECTED:
            return
        try:
            async with self._broker_client(AWAY_SEC) as client:
                await self._post_signed(client, "/api/v1/worker/away", {}, accepted_status=(404,))  # 404: an older one
        except (httpx.HTTPError, httpx.InvalidURL):
            pass

    # --- called on this Worker's loop --------------------------------------------------------------------------------

    def hold(self, on: bool) -> None:
        self._holding = on
        self._wake.set()

    def move_to(self, broker_url: str) -> None:
        """The host has another address now. Work in hand goes on: every request and every git command reads it anew."""
        if broker_url != self.config.broker_url:
            self.config.broker_url = broker_url
            saved = load_paired_credentials(self.config.local_root)
            if saved is not None:
                save_paired_credentials(self.config.local_root, {**saved, "broker_url": broker_url})
            self._last_env_policy_hash = None  # its file names the address; the next pass writes it
            if self._signals is not None:
                self._signals.cancel()
                self._signals = None
        self._wake.set()

    # --- asked from any thread ---------------------------------------------------------------------------------------

    def tasks(self) -> list[dict[str, str]]:
        return list(self._work.values())

    def other_work(self) -> tuple[int, int]:
        """Planner turns that run, and what else ending would cut off: merge checks and commands on an Env."""
        kinds = [task.get_name() for task in list(self._background_tasks)]
        return kinds.count("brain_turn"), kinds.count("verify_merge") + kinds.count("exec_env")

    def held(self) -> bool:
        """Nothing new can come: it holds, and no answer of the host is on its way."""
        return self._holding and not self._asking

    def quiet(self) -> bool:
        return self.held() and not self._active_lease_ids and not self._background_diagnostics
