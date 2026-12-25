"""The computers this one has joined and works for (pairing over Tailscale).

Each has a folder `<data-dir>/joined/<8 characters>/`: `host.json` (which computer, no secret), this computer's credentials
there, and the working files of its Worker, which runs on a thread of its own (`ma_worker/joined_worker.py`). The other
computer is trusted with nothing before its operator has approved, and its texts never are: they are cut and cleaned.

`reason` is a code for the page. While asking: `no_answer`, `already_joined`, `refused`, `bad_answer`, `pairing_failed`, or
one of `ASK_REFUSALS`. Of a host: `tailscale_off`, `offline`, `gone`, `other_user`, `no_answer`, `refused`, `credentials`,
`error`; for `removed` what the host said (`joined_worker.REMOVED_REASONS`).
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import platform
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from ma_core.config import WorkerConfig, load_paired_credentials, utc_now_iso
from ma_core.secret_files import protect_secret_acl
from ma_core.security import sign_hmac_headers
from ma_core.version import package_version
from ma_git.worktree_manager import remove_tree
from ma_worker.daemon import pair_with_broker
from ma_worker.joined_worker import (
    CONNECTED, REFUSED, REMOVED, UNREACHABLE, JoinedWorker, clean_text, removal_reason,
)
from ma_worker.slots import Slots
from ma_worker.thread import WorkerThread

if TYPE_CHECKING:
    from ma_core.tailnet import Tailscale, TailscalePeer

logger = logging.getLogger(__name__)

CONNECTING, LEAVING, FAILED = "connecting", "leaving", "failed"
REQUESTS_PATH = "/api/tailnet/requests"
LEAVE_PATH = "/api/v1/worker/leave"
ASK_POLL_SEC = 2.0
ASK_LIMIT_SEC = 300
FIRST_RETRY_SEC, MAX_RETRY_SEC = 2.0, 60.0
LOOK_SEC = 2.0  # how often a waiting host looks at the cached Tailscale status
QUIET_SEC = 0.5
STOP_SEC = 15.0
MAX_ANSWER_BYTES = 16 * 1024
SEARCH_AT_ONCE = 8  # computers asked in one look for a host whose device is gone
ASK_REFUSALS = frozenset({"same_computer", "too_many", "other_user", "already_asking"})  # as `tailnet_host.Refused` has them

_FOLDER = re.compile(r"[0-9a-f]{8}")
_INSTANCE = re.compile(r"[A-Za-z0-9_-]{8,64}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SECRET = re.compile(r"[A-Za-z0-9._~+/=-]{8,512}")
_CODE = re.compile(r"[0-9]{6}")
_NODE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_HOST_FILE = "host.json"
_CREDENTIALS = "node_credentials.json"


class JoinError(Exception):
    """`ask` was refused before anything was sent; `code`: `asking`, `already_joined`, `other_user` or `offline`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Failed(Exception):
    """Asking ended; the text is the `reason`."""


@dataclass
class _Host:
    folder: Path
    instance_id: str
    name: str
    stable_id: str
    node_id: str
    address: str
    version: str = ""
    joined_at: str = ""
    state: str = CONNECTING
    since: str = field(default_factory=utc_now_iso)
    reason: str | None = None
    thread: WorkerThread | None = None
    verdict: str = ""  # the host's word that it removed this computer, until it is checked
    searched: set[str] = field(default_factory=set)  # devices that are not it, in the present search for its new ID
    sought: bool = False  # that search has asked every one of them
    at_once: bool = False  # leave without waiting for the work in hand
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def worker(self) -> JoinedWorker | None:
        return self.thread.daemon if self.thread is not None else None  # type: ignore[return-value]

    def save(self) -> None:
        kept = {name: getattr(self, name) for name in (
            "instance_id", "name", "stable_id", "node_id", "address", "version", "joined_at")}
        if self.state in (LEAVING, REMOVED):  # these outlast a restart
            kept.update(state=self.state, since=self.since, reason=self.reason)
        path = self.folder / _HOST_FILE
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)

    @classmethod
    def load(cls, folder: Path) -> _Host | None:
        try:
            kept = json.loads((folder / _HOST_FILE).read_text(encoding="utf-8"))
            return cls(folder=folder, **{key: kept[key] for key in (
                "instance_id", "name", "stable_id", "node_id", "address", "version", "joined_at", "state", "since", "reason",
            ) if key in kept})
        except (OSError, ValueError, TypeError):
            return None


@dataclass
class _Asking:
    peer_id: str
    name: str
    code: str = ""
    state: str = "waiting"
    reason: str | None = None
    expires_at: int = 0
    withdraw: tuple[str, str] | None = None  # the request's address and secret
    task: asyncio.Task[None] | None = None

    @property
    def open(self) -> bool:
        return self.state in ("waiting", "pairing")


# --- what the host sends: one function per answer (T2 `tailnet_gate.py` / `tailnet_host.py`) ----------------------------


def _hello_url(ip: str, hello: Any) -> str:
    return f"http://{ip}:{int(hello.port)}"


def _request_body(instance_id: str, name: str) -> dict[str, str]:
    system = platform.system().lower()
    return {"instance_id": instance_id, "name": name[:80], "os": "macos" if system == "darwin" else system,
            "version": package_version() or ""}


def _read_request(answer: dict[str, Any]) -> tuple[str, str, str]:
    """ID, secret and code of a join request the host has taken."""
    request_id, secret, code = (str(answer.get(key) or "") for key in ("id", "secret", "code"))
    if not (_REQUEST_ID.fullmatch(request_id) and _SECRET.fullmatch(secret) and _CODE.fullmatch(code)):
        raise _Failed("bad_answer")
    return request_id, secret, code


def _read_poll(answer: dict[str, Any]) -> tuple[str, str, str]:
    """State of the request (`waiting`, `approved`, `denied`, `expired`) and, once, the pairing token and the node ID."""
    state, token, node_id = (str(answer.get(key) or "") for key in ("state", "pairing_token", "node_id"))
    if state not in ("waiting", "approved", "denied", "expired") or (
        state == "approved" and not (_SECRET.fullmatch(token) and _NODE.fullmatch(node_id))
    ):
        raise _Failed("bad_answer")
    return state, token, node_id


class JoinedHosts:
    """Everything here changes on the server's event loop; the methods without `async` may be called from any thread."""

    def __init__(
        self, config: Any, tailscale: Tailscale, *, embedded: Any, on_change: Callable[[], None], host_side: Any = None,
    ) -> None:
        """`embedded`: the built-in Worker, or None. `on_change`: something the page shows has changed; it may be called
        from any thread. `host_side`: `ma_core.tailnet_host`, given by tests."""
        self._config = config
        self._tailscale = tailscale
        self._slots: Slots = embedded.slots if embedded is not None else Slots()
        self._on_change = on_change
        self._host_side = host_side
        self._root = Path(config.data_dir).resolve() / "joined"
        self._hosts: dict[str, _Host] = {}
        self._asking: _Asking | None = None
        self._holding = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    # --- the contract ------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        """Go on with every computer joined before. Returns at once: none of them needs to be there."""
        self._loop = asyncio.get_running_loop()
        for host in await asyncio.to_thread(self._load):
            self._hosts[host.instance_id] = host
            self._run(self._keep(host))

    async def stop(self) -> None:
        """End the Workers, and with them the CLIs they started."""
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await asyncio.gather(*(self._end_worker(host) for host in self._hosts.values()))

    def ask(self, peer: TailscalePeer) -> None:
        """Ask the operator of `peer` to let this computer work for it. Raises JoinError."""
        if self._asking is not None and self._asking.open:
            raise JoinError("asking")
        if not peer.same_user:
            raise JoinError("other_user")
        if not peer.online or not peer.ip:
            raise JoinError("offline")
        if any(host.stable_id == peer.stable_id and host.state != REMOVED for host in self._hosts.values()):
            raise JoinError("already_joined")
        asking = self._asking = _Asking(
            peer.stable_id, clean_text(peer.name, 80), expires_at=int(time.time()) + ASK_LIMIT_SEC)
        self._on_loop(self._begin, asking, peer)
        self._on_change()

    def cancel(self) -> None:
        asking, self._asking = self._asking, None
        if asking is not None:
            self._on_loop(self._withdraw, asking)
            self._on_change()

    def leave(self, instance_id: str) -> None:
        """Stop working for a computer once the work in hand has ended; a second call does not wait for it. For a host
        that has removed this computer: take it off the list. KeyError for an unknown one."""
        host = self._hosts[instance_id]
        self._on_loop(self._start_leaving, host)

    def asking(self) -> dict[str, Any] | None:
        asking = self._asking
        return None if asking is None else {
            "peer_id": asking.peer_id, "name": asking.name, "code": asking.code, "state": asking.state,
            "reason": asking.reason, "expires_at": asking.expires_at,
        }

    def hosts(self) -> list[dict[str, Any]]:
        own = package_version() or ""
        return [{
            "instance_id": host.instance_id, "name": host.name, "node_id": host.node_id, "state": host.state,
            "since": host.since, "reason": host.reason, "version": host.version,
            "version_differs": bool(host.version) and host.version != own,
            "tasks": worker.tasks() if (worker := host.worker) is not None else [],
        } for host in sorted(list(self._hosts.values()), key=lambda host: (host.joined_at, host.instance_id))]

    def running_tasks(self) -> int:
        return self.work()["tasks"]

    def hold(self, on: bool) -> None:
        """Start nothing new for any host; what is in hand goes on. Leaving goes on holding whatever is said here."""
        self._holding = on
        for host in list(self._hosts.values()):
            self._tell_hold(host)

    # --- beyond the contract -----------------------------------------------------------------------------------------

    def work(self) -> dict[str, int]:
        """What stopping the server would cut off, in the words of `BrokerScheduler.work_under_way`."""
        found = {"tasks": 0, "planning": 0, "other": 0}
        for host in list(self._hosts.values()):
            if (worker := host.worker) is not None:
                planning, other = worker.other_work()
                found["tasks"] += len(worker.tasks())
                found["planning"] += planning
                # What the host is handing over just now would be cut off too.
                found["other"] += other + (self._holding and not worker.held())
        return found

    def network_changed(self) -> None:
        """Tailscale is back or has changed: look for the hosts that did not answer now."""
        for host in list(self._hosts.values()):
            if host.state != CONNECTED:
                self._on_loop(host.changed.set)

    # --- plumbing ----------------------------------------------------------------------------------------------------

    def _on_loop(self, func: Callable[..., Any], *args: Any) -> None:
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(func, *args)
            except RuntimeError:  # the server has stopped
                pass

    def _run(self, work: Any) -> asyncio.Task[None]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _side(self) -> Any:
        if self._host_side is None:
            self._host_side = importlib.import_module("ma_core.tailnet_host")
        return self._host_side

    async def _probe(self, ip: str) -> list[Any]:
        probe = self._side().probe
        try:
            if inspect.iscoroutinefunction(probe):
                return list(await probe(ip))
            return list(await asyncio.to_thread(probe, ip))
        except (OSError, httpx.HTTPError, ValueError) as exc:
            logger.debug("Looking for BrainSwat at a computer failed: %s", type(exc).__name__)
            return []

    async def _call(
        self, method: str, url: str, *, body: bytes | None = None, headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """One request to another computer: no proxy, no redirect, and only so much of an answer."""
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10.0) as client:
            async with client.stream(
                method, url, content=body,
                headers={"Content-Type": "application/json", "Accept-Encoding": "identity", **(headers or {})},
            ) as response:
                received = b""
                async for part in response.aiter_raw():
                    received += part
                    if len(received) > MAX_ANSWER_BYTES:
                        raise httpx.DecodingError("The answer is too long")
                return httpx.Response(response.status_code, content=received)

    @staticmethod
    def _answer(response: httpx.Response) -> dict[str, Any]:
        try:
            answer = response.json()
        except ValueError:
            answer = None
        if response.is_success and isinstance(answer, dict):
            return answer
        reason = answer.get("reason") if isinstance(answer, dict) else None
        if response.is_client_error:
            raise _Failed(reason if isinstance(reason, str) and reason in ASK_REFUSALS else "refused")
        raise _Failed("bad_answer")

    def _set(self, host: _Host, state: str, reason: str | None = None) -> None:
        """Write a state down. Whoever waits for the host goes on when it is another one."""
        if host.state == state and host.reason == reason:
            return
        if host.state != state:
            host.state, host.since = state, utc_now_iso()
            host.changed.set()
        host.reason = reason
        self._on_change()

    # --- asking to join ----------------------------------------------------------------------------------------------

    def _begin(self, asking: _Asking, peer: TailscalePeer) -> None:
        if self._asking is asking:  # not cancelled meanwhile
            asking.task = self._run(self._ask(asking, peer))

    def _withdraw(self, asking: _Asking) -> None:
        if asking.task is not None:
            asking.task.cancel()
        if asking.withdraw is not None and asking.open:
            url, secret = asking.withdraw

            async def tell() -> None:
                try:
                    await self._call("DELETE", url, headers={"Authorization": f"Bearer {secret}"})
                except httpx.HTTPError:
                    pass  # it runs out by itself

            self._run(tell())

    async def _ask(self, asking: _Asking, peer: TailscalePeer) -> None:
        try:
            await self._ask_and_pair(asking, peer)
        except _Failed as exc:
            asking.state, asking.reason = "failed", str(exc)
        except (httpx.HTTPError, httpx.InvalidURL):
            asking.state, asking.reason = "failed", "no_answer"
        except Exception:
            logger.exception("Asking a computer to join it failed")
            asking.state, asking.reason = "failed", "bad_answer"
        self._on_change()

    async def _ask_and_pair(self, asking: _Asking, peer: TailscalePeer) -> None:
        hello = next(iter(await self._probe(peer.ip)), None)
        if hello is None:
            raise _Failed("no_answer")
        instance_id = str(hello.instance_id)
        if not _INSTANCE.fullmatch(instance_id):
            raise _Failed("bad_answer")
        known = self._hosts.get(instance_id)
        if known is not None and known.state != REMOVED:
            raise _Failed("already_joined")
        base = _hello_url(peer.ip, hello)
        own_id = await asyncio.to_thread(self._side().instance_id, self._config)
        name = self._tailscale.status().computer or platform.node()
        answer = self._answer(await self._call(
            "POST", base + REQUESTS_PATH, body=json.dumps(_request_body(own_id, name)).encode()))
        request_id, secret, asking.code = _read_request(answer)
        url = f"{base}{REQUESTS_PATH}/{request_id}"
        asking.withdraw = (url, secret)
        self._on_change()
        approved = await self._approval(asking, url, secret)
        if approved is None:
            return
        asking.state, asking.withdraw = "pairing", None
        self._on_change()
        await self._pair(asking, peer, hello, base, *approved)

    async def _approval(self, asking: _Asking, url: str, secret: str) -> tuple[str, str] | None:
        """The pairing token and the node ID, or None when the request ended without them."""
        while time.time() < asking.expires_at:
            await asyncio.sleep(ASK_POLL_SEC)
            try:
                response = await self._call("GET", url, headers={"Authorization": f"Bearer {secret}"})
            except httpx.HTTPError:
                continue
            if response.status_code == 404:  # it does not know the request any more
                break
            if response.is_server_error:
                continue
            state, token, node_id = _read_poll(self._answer(response))
            if state == "approved":
                return token, node_id
            if state != "waiting":
                asking.state = state
                return None
        asking.state = "expired"
        return None

    async def _pair(
        self, asking: _Asking, peer: TailscalePeer, hello: Any, base: str, token: str, node_id: str,
    ) -> None:
        folder = self._root / secrets.token_hex(4)
        await asyncio.to_thread(self._make_folder, folder)
        try:
            paired = await pair_with_broker(
                broker_url=base, pairing_token=token, node_id=node_id,
                local_root=folder, network_mode="lan", guest=True,
            )
        except BaseException as exc:  # also when cancelled: nothing of it may stay
            await asyncio.shield(asyncio.to_thread(self._delete, folder))
            if isinstance(exc, (httpx.HTTPError, httpx.InvalidURL, KeyError, ValueError, OSError)):
                raise _Failed("pairing_failed") from None
            raise
        host = _Host(
            folder=folder, instance_id=str(hello.instance_id), name=clean_text(hello.name, 80) or asking.name,
            stable_id=peer.stable_id, node_id=paired.node_id, address=base, version=clean_text(hello.version, 40),
            joined_at=utc_now_iso(),
        )
        await asyncio.to_thread(host.save)
        former = self._hosts.get(host.instance_id)
        self._hosts[host.instance_id] = host
        if former is not None:
            await asyncio.to_thread(self._delete, former.folder)
        if self._asking is asking:
            self._asking = None
        self._run(self._keep(host))

    # --- one host ----------------------------------------------------------------------------------------------------

    async def _keep(self, host: _Host) -> None:
        """Look after one host until this computer has left it, or it has removed this computer."""
        delay = FIRST_RETRY_SEC
        while host.state != REMOVED:
            host.changed.clear()
            if host.state == LEAVING:
                if await self._leave(host):
                    return
            elif host.state == CONNECTED and host.thread is not None and not host.verdict:
                delay = FIRST_RETRY_SEC
                await host.changed.wait()
                continue
            else:
                address = await self._locate(host)
                if host.state == LEAVING:
                    continue
                if address and host.verdict and address == host.address:
                    await self._was_removed(host)
                    return
                host.verdict = ""  # somebody else said so
                if address:
                    await self._work_at(host, address)
            await self._wait(host, delay)
            delay = min(delay * 2, MAX_RETRY_SEC)

    def _peer(self, host: _Host, status: Any) -> Any:
        return next((peer for peer in status.peers if peer.stable_id == host.stable_id), None)

    def _in_reach(self, host: _Host) -> bool:
        """By the cached status, which costs no process."""
        status = self._tailscale.status()
        peer = self._peer(host, status)
        return status.state == "online" and peer is not None and bool(peer.online)

    async def _wait(self, host: _Host, seconds: float) -> None:
        """Until something about the host changes, it comes back into reach, or the time is over."""
        before = self._in_reach(host)
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            try:
                await asyncio.wait_for(host.changed.wait(), min(left, LOOK_SEC))
                return
            except TimeoutError:
                now = self._in_reach(host)
                if now and not before:
                    return
                before = now

    async def _locate(self, host: _Host) -> str | None:
        """Where the host answers now: its device by Tailscale's own ID, then the port by the ID of its BrainSwat. A
        credential is only ever sent to an address found this way, so only to a device of the same user."""
        found: Any = None
        try:
            status = await asyncio.to_thread(self._tailscale.refresh)
        except Exception as exc:
            logger.warning("Could not read the Tailscale status: %s", type(exc).__name__)
            status = None
        peer = self._peer(host, status) if status is not None else None
        if status is None or status.state != "online":
            reason = "tailscale_off"
        elif peer is None:
            reason = "gone"
            peer, found = await self._search(host, status)
        elif not peer.same_user:
            reason = "other_user"
        elif not peer.online or not peer.ip:
            reason = "offline"
        else:
            reason = "no_answer"
            found = await self._greeting(host, peer)
        if found is None:
            if host.thread is not None and status is not None and any(
                not other.same_user and other.ip and host.address.startswith(f"http://{other.ip}:") for other in status.peers
            ):
                await self._end_worker(host)  # its old address is somebody else's now: the Worker must not go on asking there
            self._set(host, LEAVING if host.state == LEAVING else UNREACHABLE, reason)
            return None
        host.searched, host.sought = set(), False
        name, version = clean_text(found.name, 80) or host.name, clean_text(found.version, 40)
        if (name, version, peer.stable_id) != (host.name, host.version, host.stable_id):
            host.name, host.version, host.stable_id = name, version, peer.stable_id
            await asyncio.to_thread(host.save)
            self._on_change()
        return _hello_url(peer.ip, found)

    async def _greeting(self, host: _Host, peer: Any) -> Any:
        return next((hello for hello in await self._probe(peer.ip) if hello.instance_id == host.instance_id), None)

    async def _search(self, host: _Host, status: Any) -> tuple[Any, Any]:
        """A computer that signed in to Tailscale again may have a new ID there: look for the host's BrainSwat on the
        user's other computers, a few at a time. Who it is, is proved only by whether it takes our credentials."""
        peers = [peer for peer in status.peers if peer.same_user and peer.online and peer.ip]
        left = [peer for peer in peers if peer.stable_id not in host.searched]
        if host.sought or not left:  # the next round: it may have come back meanwhile
            host.searched, host.sought, left = set(), False, peers
        left.sort(key=lambda peer: clean_text(peer.name, 80) != host.name)
        asked = left[:SEARCH_AT_ONCE]
        answers = await asyncio.gather(*(self._greeting(host, peer) for peer in asked))
        host.searched.update(peer.stable_id for peer in asked)
        host.sought = len(asked) == len(left)
        return next(((peer, hello) for peer, hello in zip(asked, answers, strict=True) if hello is not None), (None, None))

    async def _work_at(self, host: _Host, address: str) -> None:
        if address != host.address:
            host.address = address
            await asyncio.to_thread(host.save)
        if host.thread is not None:
            host.thread.call(host.worker.move_to, address)  # type: ignore[union-attr]
            return
        saved = await asyncio.to_thread(load_paired_credentials, host.folder)
        if host.state == LEAVING:
            return
        if saved is None:
            self._set(host, FAILED, "credentials")
            return
        worker = JoinedWorker(
            WorkerConfig(
                node_id=host.node_id, broker_url=address, local_root=host.folder, poll_interval_sec=2.0,
                worker_token_ref=f"literal:{saved['worker_token']}", hmac_secret_ref=f"literal:{saved['hmac_secret']}",
                tailscale_ip=self._tailscale.status().ip or None,
            ),
            slots=self._slots,
            on_link=lambda state, reason: self._on_loop(self._linked, host, worker, state, reason),
            on_work=self._on_change,
        )
        worker.hold(self._holding)
        host.thread = WorkerThread(
            worker, name=f"ma-joined-{host.folder.name}", on_end=lambda error: self._on_loop(self._ended, host, worker, error),
        )
        host.thread.start()

    def _linked(self, host: _Host, worker: JoinedWorker, state: str, reason: str) -> None:
        if host.worker is not worker or host.state in (LEAVING, REMOVED):
            return
        if state == REMOVED:
            host.verdict = reason
            host.changed.set()
        elif state == CONNECTED:
            self._set(host, CONNECTED)
        elif state == REFUSED:
            self._set(host, FAILED, "refused")
        elif host.state != UNREACHABLE:  # `_locate` knows better why
            self._set(host, UNREACHABLE, "no_answer")

    def _ended(self, host: _Host, worker: JoinedWorker, error: Exception | None) -> None:
        if host.worker is not worker:
            return
        host.thread = None
        if error is not None and host.state not in (LEAVING, REMOVED) and not host.verdict:
            logger.warning("The Worker for a joined computer stopped: %s", type(error).__name__)
            self._set(host, FAILED, "error")

    def _tell_hold(self, host: _Host) -> None:
        if (thread := host.thread) is not None:
            thread.call(thread.daemon.hold, self._holding or host.state == LEAVING)  # type: ignore[attr-defined]

    async def _end_worker(self, host: _Host) -> None:
        if (thread := host.thread) is not None:
            thread.stop()
            if not await asyncio.to_thread(thread.join, STOP_SEC):
                logger.warning("The Worker for a joined computer did not end in time")
            host.thread = None

    # --- the end of it -----------------------------------------------------------------------------------------------

    async def _was_removed(self, host: _Host) -> None:
        await self._end_worker(host)
        self._set(host, REMOVED, host.verdict)
        await asyncio.to_thread(host.save)
        await asyncio.to_thread(self._empty, host.folder, {_HOST_FILE})

    def _start_leaving(self, host: _Host) -> None:
        if self._hosts.get(host.instance_id) is not host:
            return
        if host.state == REMOVED:
            self._run(self._forget(host))
            return
        host.at_once = host.state == LEAVING
        self._set(host, LEAVING)
        host.changed.set()
        self._tell_hold(host)

    async def _leave(self, host: _Host) -> bool:
        """Whether this computer has left: its work has ended and the host knows, or cannot be told any more."""
        await asyncio.to_thread(host.save)  # first: a restart goes on from here
        while (worker := host.worker) is not None and not host.at_once and not worker.quiet():
            self._tell_hold(host)  # it may have been started just before
            await asyncio.sleep(QUIET_SEC)
        await self._end_worker(host)
        await asyncio.to_thread(self._empty, host.folder, {_HOST_FILE, _CREDENTIALS})
        if not await self._told(host):
            return False
        await self._forget(host)
        return True

    async def _told(self, host: _Host) -> bool:
        saved = await asyncio.to_thread(load_paired_credentials, host.folder)
        if saved is None:
            return True  # nothing left to prove with who is leaving
        address = await self._locate(host)
        if address is None:
            return host.reason == "gone" and host.sought  # in this network no more, under no ID: nobody to tell
        body = json.dumps({"node_id": host.node_id}).encode()
        try:
            response = await self._call("POST", address + LEAVE_PATH, body=body, headers={
                "Authorization": f"Bearer {saved['worker_token']}", "X-MA-Worker-Node": host.node_id,
                **sign_hmac_headers(saved["hmac_secret"], "POST", LEAVE_PATH, body),
            })
        except httpx.HTTPError:
            return False
        # 404: a version that cannot be told. Its operator sees this computer as offline and can remove it.
        return response.is_success or removal_reason(response) is not None or response.status_code == 404

    async def _forget(self, host: _Host) -> None:
        if self._hosts.get(host.instance_id) is host:
            del self._hosts[host.instance_id]
        await asyncio.to_thread(self._delete, host.folder)
        self._on_change()

    # --- folders (blocking) ------------------------------------------------------------------------------------------

    def _make_folder(self, folder: Path) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        folder.mkdir(mode=0o700)
        protect_secret_acl(folder, directory=True)

    def _load(self) -> list[_Host]:
        hosts = []
        for folder in sorted(self._root.iterdir()) if self._root.is_dir() else []:
            if not _FOLDER.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
                continue
            host = _Host.load(folder)
            if host is not None:
                hosts.append(host)
            elif not (folder / _HOST_FILE).exists():  # what an unfinished pairing or a file in use has left
                self._delete(folder)
        return hosts

    @staticmethod
    def _empty(folder: Path, keep: set[str]) -> None:
        entries = [entry for entry in folder.iterdir() if entry.name not in keep] if folder.is_dir() else []
        for entry in sorted(entries, key=lambda entry: entry.name != _CREDENTIALS):  # the secret first
            if entry.is_dir() and not entry.is_symlink():
                remove_tree(entry)
            else:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:  # in use (Windows): the next pass or the final deletion takes it
                    pass

    @classmethod
    def _delete(cls, folder: Path) -> None:
        """The secrets first and `host.json` with them: a folder without it is deleted at the next start, if a file of it
        is still in use now (Windows)."""
        cls._empty(folder, set())
        if not remove_tree(folder):
            logger.warning("Some files of a computer this one has left are still in use; they are deleted at the next start")
