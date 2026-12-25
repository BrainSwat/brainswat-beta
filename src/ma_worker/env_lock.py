"""The `ma-env` side of the Env lock (Broker: `ma_broker/scheduling/env_locks.py`).

The Worker writes one small context file per task whose agent holds an Env (`write_env_lock_context`): the task,
its lease, and a token scoped to that lease (`ma_core.security.env_lock_token`), never the Worker's own credentials.
`ma-env` gets its path as `--lock-context` (per-task CLIs) or `MA_ENV_LOCK_CONTEXT` (CLIs registered globally).

`run_with_env_lock(client, env_id, work, exclusive=..., wait_sec=...)` is the one helper every Env tool wraps its
work in: it queues at the Broker, polls with backoff until granted or `wait_sec` is up (then answers `busy`, naming
who is in the way), heartbeats the hold while the work runs, and releases it however the work ends. `env_lock` is the
same as a context manager.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from ma_core.broker_tls import broker_tls
from ma_core.secret_files import open_secret_file
from ma_core.security import env_lock_token

ENV_LOCK_CONTEXT_VAR = "MA_ENV_LOCK_CONTEXT"
ENV_LOCK_CONTEXT_DIR = "env_locks"
ENV_LOCK_CONTEXT_MAX_AGE_SEC = 86400.0
DEFAULT_WAIT_SEC = 1800
MAX_WAIT_SEC = 7200
# The longest command this Worker runs on an Env (a benchmark must fit under one hold); a relayed one: `env_remote.py`.
MAX_COMMAND_SEC = 1800
_POLL_START_SEC = 0.5
_POLL_MAX_SEC = 5.0
_OUTAGE_SEC = 60.0


class EnvLockError(RuntimeError):
    """The lock could not be taken (Broker unreachable or refusing): the command is not run."""


class EnvLockUnreachable(EnvLockError):
    """The Broker did not answer, or answered with a server error; trying again may work."""


class EnvLockBusy(EnvLockError):
    """`wait_sec` passed while others held the Env or were ahead in its queue."""

    def __init__(self, env_id: str, mode: str, waited_sec: float, blocked_by: list[dict[str, Any]]) -> None:
        self.env_id, self.mode, self.waited_sec, self.blocked_by = env_id, mode, waited_sec, blocked_by
        super().__init__(self.describe())

    def describe(self) -> str:
        who = "; ".join(
            f"{'held' if h.get('state') == 'HELD' else 'queued first'} by task {h.get('task_id')} "
            f"(agent {h.get('agent_id')}, {h.get('mode')}, since {_iso(h.get('since'))})"
            for h in self.blocked_by
        )
        return (
            f"Env '{self.env_id}' is busy; the command was not run after waiting {int(self.waited_sec)}s for a "
            f"{self.mode} hold: {who}. Try again later or with a longer wait_sec."
        )

    def result(self) -> dict[str, Any]:
        return {"ok": False, "busy": True, "env_id": self.env_id, "error": self.describe(), "blocked_by": self.blocked_by}


def _iso(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def clamp_wait_sec(wait_sec: Any) -> int:
    try:
        value = int(wait_sec)
    except (TypeError, ValueError):
        value = DEFAULT_WAIT_SEC
    return max(0, min(value, MAX_WAIT_SEC))


def write_env_lock_context(
    local_root: Path,
    *,
    task_id: str,
    lease_id: str,
    hmac_secret: str,
    attempt_no: int | None = None,
    now: float | None = None,
) -> Path:
    """Write the task's lock context (owner-only) and drop ones older than a day; return its path."""
    folder = local_root / ENV_LOCK_CONTEXT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    current = time.time() if now is None else now
    for old in folder.glob("*.json"):
        with contextlib.suppress(OSError):
            if current - old.stat().st_mtime > ENV_LOCK_CONTEXT_MAX_AGE_SEC:
                old.unlink()
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in lease_id) or "lease"
    path = folder / f"{safe}.json"
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    payload: dict[str, Any] = {
        "task_id": task_id,
        "lease_id": lease_id,
        "token": env_lock_token(hmac_secret, task_id, lease_id),
    }
    if attempt_no is not None:
        payload["attempt_no"] = int(attempt_no)
    with open_secret_file(path, flags=os.O_EXCL) as handle:
        handle.write(json.dumps(payload))
    return path.resolve()


@dataclass
class EnvLockClient:
    """Talks to the Broker's `/api/v1/worker/env-locks/*` for one task lease. Clock and sleep are injectable."""

    broker_url: str
    task_id: str
    lease_id: str
    token: str
    transport: httpx.AsyncBaseTransport | None = None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    clock: Callable[[], float] = time.monotonic
    request_timeout_sec: float = 15.0
    _auth: dict[str, str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._auth = {"task_id": self.task_id, "lease_id": self.lease_id, "token": self.token}

    async def _post(self, operation: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.broker_url.rstrip('/')}/api/v1/worker/env-locks/{operation}"
        try:
            async with httpx.AsyncClient(timeout=self.request_timeout_sec, trust_env=False, verify=broker_tls(), transport=self.transport) as client:
                resp = await client.post(url, json={**self._auth, **body})
        except httpx.HTTPError as exc:
            raise EnvLockUnreachable(f"Broker unreachable for the env lock ({operation}): {exc}") from exc
        if resp.status_code >= 500:
            raise EnvLockUnreachable(f"Broker error for the env lock ({operation}, HTTP {resp.status_code})")
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail")
            except ValueError:
                detail = resp.text[:200]
            raise EnvLockError(f"Broker refused the env lock ({operation}, HTTP {resp.status_code}): {detail}")
        return resp.json()

    async def acquire(self, hold_id: str, env_id: str, mode: str) -> dict[str, Any]:
        return await self._post("acquire", {"hold_id": hold_id, "env_id": env_id, "mode": mode})

    async def heartbeat(self, hold_id: str) -> dict[str, Any]:
        return await self._post("heartbeat", {"hold_id": hold_id})

    async def release(self, hold_id: str) -> dict[str, Any]:
        return await self._post("release", {"hold_id": hold_id})

    async def ask_env(self, operation: str, body: dict[str, Any], *, timeout_sec: float) -> httpx.Response:
        """`probe` or `exec` on an Env another computer connects to, by the same token; the caller reads the answer."""
        async with httpx.AsyncClient(timeout=timeout_sec, trust_env=False, verify=broker_tls(), transport=self.transport) as client:
            return await client.post(f"{self.broker_url.rstrip('/')}/api/v1/worker/envs/{operation}", json={**body, **self._auth})


@dataclass
class EnvLockHold:
    env_id: str
    mode: str
    waited_sec: float
    lost: bool = False

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"mode": self.mode, "waited_sec": round(self.waited_sec, 1)}
        if self.lost:
            out["lost"] = True
        return out


@contextlib.asynccontextmanager
async def env_lock(
    client: EnvLockClient, env_id: str, *, exclusive: bool = False, wait_sec: int = DEFAULT_WAIT_SEC, hold_id: str = "",
) -> AsyncIterator[EnvLockHold]:
    """Hold `env_id`'s lock (shared, or exclusive) for the body; see the module docstring. `hold_id`: a new ID the
    caller made up, when it has to name the hold."""
    mode = "exclusive" if exclusive else "shared"
    hold_id = hold_id or uuid.uuid4().hex
    started = client.clock()
    deadline = started + clamp_wait_sec(wait_sec)
    delay = _POLL_START_SEC
    answered_at: float | None = None
    blocked_by: list[dict[str, Any]] = []
    try:
        while True:
            try:
                answer = await client.acquire(hold_id, env_id, mode)
            except EnvLockUnreachable:
                # Once queued, a short Broker outage (a restart) does not end the wait, though it may cost the place.
                if answered_at is None or client.clock() - answered_at > _OUTAGE_SEC:
                    raise
            else:
                answered_at = client.clock()
                mode = str(answer.get("mode") or mode)
                blocked_by = list(answer.get("blocked_by") or [])
                if answer.get("granted"):
                    break
            now = client.clock()
            if now >= deadline:
                raise EnvLockBusy(env_id, mode, now - started, blocked_by)
            await client.sleep(min(delay, deadline - now))
            delay = min(delay * 1.5, _POLL_MAX_SEC)
    except BaseException:
        # Leave the queue, so a call that gave up or was cancelled does not keep blocking others.
        with contextlib.suppress(Exception):
            await client.release(hold_id)
        raise

    hold = EnvLockHold(env_id=env_id, mode=mode, waited_sec=client.clock() - started)
    interval = float(answer.get("heartbeat_sec") or 20.0)

    async def beat() -> None:
        while True:
            await client.sleep(interval)
            try:
                if not (await client.heartbeat(hold_id)).get("held"):
                    hold.lost = True
                    return
            except EnvLockUnreachable:
                continue  # tried again at the next beat; the hold outlasts several
            except EnvLockError:
                hold.lost = True  # the task lease ended, and its holds with it
                return

    beater = asyncio.create_task(beat())
    try:
        yield hold
    finally:
        beater.cancel()
        await asyncio.gather(beater, return_exceptions=True)
        with contextlib.suppress(Exception):
            await client.release(hold_id)


def env_lock_client(context_path: str | Path | None, broker_url: str) -> EnvLockClient | None:
    """The lock client of the task this `ma-env` serves, or None outside a task."""
    path = context_path or os.environ.get(ENV_LOCK_CONTEXT_VAR, "")
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        context = {key: str(data[key]) for key in ("task_id", "lease_id", "token")}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise EnvLockError(f"The task's env lock context cannot be read: {exc}") from exc
    if not broker_url:
        raise EnvLockError("The env lock needs the Broker URL, and ma-env has none")
    return EnvLockClient(broker_url=broker_url, **context)


# Calls the client gave up on that still run; referenced here so the loop keeps them alive to the end.
_abandoned: set[asyncio.Task[Any]] = set()


async def settle_abandoned(*, timeout_sec: float) -> None:
    """Before the loop ends: let those calls give their holds back, so that others need not wait for them to expire."""
    if _abandoned:
        await asyncio.wait(set(_abandoned), timeout=timeout_sec)


async def run_with_env_lock(
    client: EnvLockClient | None,
    env_id: str,
    work: Callable[[], Awaitable[dict[str, Any]]],
    *,
    exclusive: bool = False,
    wait_sec: int = DEFAULT_WAIT_SEC,
    hold_id: str = "",
) -> dict[str, Any]:
    """Run `work` while holding the Env's lock and return its result plus `env_lock`, or the reason it did not run.

    When the tool call is cancelled while it waits, it leaves the queue. When it is cancelled while `work` runs, the
    command goes on and the hold is kept until `work` ends, which includes ending a timed-out command on the Env. Outside a task (`client` is None) a
    shared call runs without the lock and an exclusive one is refused, since nothing would keep others off the Env.
    """
    if client is None:
        if exclusive:
            return {
                "ok": False, "env_id": env_id,
                "error": f"An exclusive hold on env '{env_id}' is only available inside a task dispatched by the Broker.",
            }
        return {**await work(), "env_lock": "not taken (no task context)"}

    running = False

    async def locked() -> dict[str, Any]:
        nonlocal running
        try:
            async with env_lock(client, env_id, exclusive=exclusive, wait_sec=wait_sec, hold_id=hold_id) as hold:
                running = True
                result = await work()
                return {**result, "env_lock": hold.summary()}
        except EnvLockBusy as busy:
            return busy.result()
        except EnvLockError as exc:
            return {"ok": False, "env_id": env_id, "error": f"{exc}. The command was not run."}

    # Its own task: the caller's cancellation must not cut the release short.
    task = asyncio.create_task(locked())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not running:
            task.cancel()
        _abandoned.add(task)
        task.add_done_callback(_abandoned.discard)
        raise
