"""Signing in the CLIs that agents run on, started by a click in the workbench.

Each CLI signs in by itself: this module starts its own command, shows the page it asks for, and sees whether it is
signed in afterwards. It works for the computer the server runs on only: the page leads back to an address on that
computer (`localhost`), so a browser elsewhere could not finish.

Everything is kept in memory. A CLI's output may hold a one-time address or token, so it is read here and goes nowhere
else: not into a log, an event, SQLite or a response. What a caller gets is a state, a reason from a fixed list, and the
CLI's last line with everything that looks like an address or a code taken out.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import signal
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from ma_core import page_launch, terminal_launch
from ma_core.config import utc_now_iso
from ma_core.security import redact_secrets
from ma_worker import discovery, private_node, workbuddy
from ma_worker.adapters.base import CLI_CONNECTIVITY_FAILURE
from ma_worker.win_job import NO_WINDOW

logger = logging.getLogger(__name__)

PAGE_WAIT_SEC = 45.0  # until the CLI must have named its page
PRINTED_WAIT_SEC = 3.0  # a CLI that prints its address opens it at the same time; that address is the better one
TOTAL_SEC = 600.0
UNSEEN_SEC = 180.0  # nobody has asked for the state: the workbench is closed. A hidden tab still asks once a minute
CHECK_SEC = 2.0
STEP_SEC = 0.3
LINGER_SEC = 4.0  # a server of its own still shows the page that says it worked
STOP_SEC = 3.0
KEEP_SEC = {"done": 30.0, "opened": 60.0, "failed": TOTAL_SEC}  # how long the outcome is told
OUTPUT_LIMIT = 16_384


@dataclass(frozen=True)
class SignIn:
    """How one CLI signs in. To add one: an entry in `SIGN_INS`, and its words in `app/src/signIn.ts`."""

    command: str  # what a person types; also run in a terminal window when the page way does not work
    hosts: tuple[str, ...] = ()  # where its sign-in page is. None: it asks its questions in a terminal window
    argv: tuple[str, ...] = ()  # when it is started with other arguments than `command`
    serves: bool = False  # the page is its own, on 127.0.0.1, and it keeps running after the sign-in
    prints_same: bool = True  # the address it prints leads back by itself, like the one it opens
    without_browser: str = ""  # the command for a computer that has no browser
    own_folder: bool = False  # it asks first whether to trust its folder: it gets an empty one, not the home directory


SIGN_INS: dict[str, SignIn] = {
    # The address it prints ends on a page with a code to paste into the CLI; only the one it opens comes back by itself.
    "claude_code": SignIn("claude auth login", ("claude.ai", "claude.com", "platform.claude.com"), prints_same=False,
                          without_browser="claude auth login"),
    "codex": SignIn("codex login", ("auth.openai.com",), without_browser="codex login --device-auth"),
    "agy": SignIn("agy login", ("accounts.google.com",), without_browser="agy login --no-browser"),
    # It has no sign-in command: its web page signs in, or saves an API key. The page's address holds a token.
    "dsh": SignIn("dsh web", argv=("dsh", "web", "--no-open", "--port", "0"), serves=True),
    # It asks which provider first. Its free models need no sign-in, so it is never reported as signed out.
    "opencode": SignIn("opencode auth login"),
    # WorkBuddy. It signs in on its first screen, where it asks which site to use.
    "codebuddy": SignIn("codebuddy", own_folder=True),
}

_URL = re.compile(r"https?://[^\s\"'<>\x00-\x1f]+")
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CODE_LIKE = re.compile(r"[A-Za-z0-9_\-./+=]{20,}|\b[A-Z0-9]{4,}-[A-Z0-9]{4,}\b")


@dataclass
class Job:
    cli: str
    way: str  # "page" or "terminal"
    state: str = "starting"  # -> "waiting" -> "done" or "failed"; "opened": a terminal whose outcome nobody can tell
    reason: str = ""  # of a failure: not_found, start, no_page, network, ended, expired, terminal
    said: str = ""
    opened: bool = False
    page: str = field(default="", repr=False)
    started: float = field(default_factory=monotonic)
    seen: float = field(default_factory=monotonic)
    finished: float = 0.0
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def running(self) -> bool:
        return self.state in ("starting", "waiting")

    def end(self, state: str, reason: str = "", said: str = "") -> None:
        self.state, self.reason, self.said, self.page, self.finished = state, reason, said, "", monotonic()


def cleaned(output: str) -> str:
    """The last line a CLI said, without addresses, codes and keys."""
    lines = [line.strip() for line in _ANSI.sub("", output).splitlines() if line.strip()]
    return " ".join(redact_secrets(_CODE_LIKE.sub("…", _URL.sub("…", lines[-1]))).split())[:200] if lines else ""


def page_in(text: str, spec: SignIn) -> str:
    """The sign-in page a CLI named: at its vendor, or its own on this computer. Any other address is ignored."""
    for url in _URL.findall(_ANSI.sub("", text)):
        try:
            parts = urlsplit(url)
            if parts.username or parts.password:
                continue
            if spec.serves and parts.scheme == "http" and parts.hostname == "127.0.0.1" and parts.port:
                return url
            if not spec.serves and parts.scheme == "https" and parts.hostname in spec.hosts and parts.port is None:
                return url
        except ValueError:
            continue
    return ""


def _mark(cli: str) -> tuple[str, str]:
    """The sign-in state, and where it can be told which login it is: one that the service refuses may be replaced."""
    spec = SIGN_INS[cli]
    state = discovery._login_state(cli, discovery.find_program(spec.command.split()[0])) if cli in discovery._LOGIN_COMMANDS else "unknown"
    return state, discovery.dsh_login_mark() if cli == "dsh" else workbuddy.sign_in_mark() if cli == "codebuddy" else ""


def _browser_stand_in(folder: Path, env: dict[str, str]) -> Path:
    """Let the CLI hand its page to this module instead of a browser. Returns the file the address arrives in.

    Which browser a CLI finds depends on the machine: in WSL and in a background service, Claude Code and AGY open none
    and do not say so, and AGY asks for a code to be pasted when there is no display.
    """
    page = folder / "page"
    script = (
        "#!/bin/sh\numask 077\nfor a in \"$@\"; do case \"$a\" in http*)\n"
        f"printf '%s\\n' \"$a\" > {shlex.quote(str(page))}.new && mv {shlex.quote(str(page))}.new {shlex.quote(str(page))};;\n"
        "esac; done\n"
    )
    for name in ("xdg-open", "open"):
        (folder / name).write_text(script, encoding="utf-8")
        (folder / name).chmod(0o700)
    env["BROWSER"] = str(folder / "xdg-open")
    env["PATH"] = os.pathsep.join([str(folder), env.get("PATH", os.defpath)])
    if not env.get("WAYLAND_DISPLAY"):
        env.setdefault("DISPLAY", ":0")
    return page


async def _stop(proc: asyncio.subprocess.Process) -> None:
    """End the CLI and what it started. Not `win_job`: closing its job would also end a browser the CLI opened."""
    if os.name == "nt":
        if proc.returncode is None:
            taskkill = os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", "taskkill.exe")
            with suppress(OSError, subprocess.TimeoutExpired):
                await asyncio.to_thread(
                    subprocess.run, [taskkill, "/PID", str(proc.pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False, creationflags=NO_WINDOW,
                )
            with suppress(ProcessLookupError):
                proc.kill()
    else:
        for sig in (signal.SIGTERM, signal.SIGKILL):  # it leads a process group of its own
            try:
                os.killpg(proc.pid, sig)
                deadline = monotonic() + STOP_SEC
                while monotonic() < deadline:
                    await asyncio.sleep(0.05)
                    os.killpg(proc.pid, 0)
            except (ProcessLookupError, PermissionError):
                break
    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), STOP_SEC)


class SignIns:
    """The sign-ins under way, at most one per CLI. Belongs to one event loop (the server's)."""

    def __init__(self, signed_in: Callable[[str], None], folder: Path) -> None:
        self._signed_in = signed_in  # called with the CLI when it is signed in
        # For `SignIn.own_folder`. Always the same one, so that the CLI asks about it once, and alone in its parent, which
        # the CLI offers to trust as well.
        self._folder = folder
        self.jobs: dict[str, Job] = {}
        self.signed_in_at: dict[str, str] = {}  # an agent paused before this moment was refused with the old sign-in

    def view(self, cli: str) -> dict[str, Any] | None:
        job = self.jobs.get(cli)
        if job is None:
            return None
        job.seen = monotonic()
        if not job.running and job.seen - job.finished > KEEP_SEC[job.state]:
            del self.jobs[cli]
            return None
        return {
            "way": job.way, "state": job.state, "reason": job.reason, "said": job.said, "opened": job.opened,
            "can_reopen": bool(job.page),
            # An address on this computer holds the token of the page: it is only opened from here, never sent.
            "link": job.page if job.page and not SIGN_INS[cli].serves else None,
        }

    def age(self, cli: str) -> float:
        """Seconds since the sign-in ended."""
        return monotonic() - self.jobs[cli].finished if cli in self.jobs else float("inf")

    async def start(self, cli: str, way: str, *, again: bool = False) -> None:
        """Start signing in. One that already runs the same way goes on; a finished or another one is replaced.

        `again`: the CLI says it is signed in, but its service refuses that sign-in. Otherwise one that is signed in by
        now, for example in a terminal a moment ago, is done at once.
        """
        spec = SIGN_INS[cli]
        if not spec.hosts and not spec.serves:
            way = "terminal"
        known = self.jobs.get(cli)
        if known and known.running and known.way == way:
            return
        await self.cancel(cli)
        job = self.jobs[cli] = Job(cli, way)
        job.task = asyncio.create_task(self._run(job, spec, again), name=f"sign-in-{cli}")

    async def cancel(self, cli: str) -> None:
        job = self.jobs.pop(cli, None)
        if job and job.task and not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)

    async def close(self) -> None:
        for cli in list(self.jobs):
            await self.cancel(cli)

    async def reopen(self, cli: str) -> bool:
        job = self.jobs.get(cli)
        if not job or not job.page:
            return False
        job.opened = await asyncio.to_thread(page_launch.open_page, job.page) or job.opened
        return job.opened

    async def _run(self, job: Job, spec: SignIn, again: bool) -> None:
        try:
            before = await asyncio.to_thread(_mark, job.cli)
            if before[0] == "logged_in" and not again:
                job.end("done")
            else:
                await (self._in_terminal if job.way == "terminal" else self._on_page)(job, spec, before)
                if job.state == "done":
                    self.signed_in_at[job.cli] = utc_now_iso()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - it must end in a state the operator can see; the text may hold an address
            logger.warning("Signing in %s failed", job.cli)
            job.end("failed", "start")
        if job.state == "done":
            self._signed_in(job.cli)

    async def _signed_in_since(self, cli: str, before: tuple[str, str]) -> bool:
        now = await asyncio.to_thread(_mark, cli)
        return now[0] == "logged_in" and now != before

    def _too_old(self, job: Job) -> bool:
        return monotonic() - job.started > TOTAL_SEC or monotonic() - job.seen > UNSEEN_SEC

    async def _in_terminal(self, job: Job, spec: SignIn, before: tuple[str, str]) -> None:
        def open_window() -> None:
            if spec.own_folder:
                self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            folder = str(self._folder) if spec.own_folder else None
            argv = spec.command.split()
            program = discovery.find_program(argv[0])
            if program and private_node.is_ours(program):  # it is not on the PATH of the user's own terminal
                argv[0] = program
            terminal_launch.launch(terminal_launch.terminal_argv(argv, folder))

        try:
            await asyncio.to_thread(open_window)
        except (terminal_launch.TerminalUnavailable, OSError) as exc:
            return job.end("failed", "terminal", str(exc)[:200])
        job.opened = True
        if job.cli not in discovery._LOGIN_COMMANDS:
            return job.end("opened")
        job.state = "waiting"
        while not self._too_old(job):  # the window is the user's own, only the watching ends
            await asyncio.sleep(CHECK_SEC)
            if await self._signed_in_since(job.cli, before):
                return job.end("done")
        job.end("failed", "expired")

    async def _on_page(self, job: Job, spec: SignIn, before: tuple[str, str]) -> None:
        argv = list(spec.argv) or spec.command.split()
        program = discovery.find_program(argv[0])
        if not program:
            return job.end("failed", "not_found")
        env, heard = dict(os.environ), bytearray()
        with tempfile.TemporaryDirectory(prefix="bswat-sign-in-", ignore_cleanup_errors=True) as folder:
            handed = _browser_stand_in(Path(folder), env) if os.name != "nt" and not spec.serves else None
            options: dict[str, Any] = {"creationflags": NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            try:
                # Its input stays open: one that also takes a pasted code would stop at the end of it.
                proc = await asyncio.create_subprocess_exec(
                    program, *argv[1:], env=env, cwd=str(Path.home()), stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **options,
                )
            except OSError:
                return job.end("failed", "start")

            async def listen() -> None:
                while chunk := await proc.stdout.read(4096):
                    heard.extend(chunk)
                    del heard[:-OUTPUT_LIMIT]

            listener = asyncio.create_task(listen())
            try:
                await self._watch(job, spec, before, proc, heard, handed)
            finally:
                await asyncio.shield(_stop(proc))
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)

    async def _watch(
        self, job: Job, spec: SignIn, before: tuple[str, str], proc: asyncio.subprocess.Process, heard: bytearray,
        handed: Path | None,
    ) -> None:
        def text() -> str:
            return heard.decode("utf-8", "replace")

        checked, printed_at = monotonic(), 0.0
        while proc.returncode is None:
            if monotonic() - checked > CHECK_SEC:
                if await self._signed_in_since(job.cli, before):
                    with suppress(asyncio.TimeoutError):  # it ends on its own, or its page shows that it worked
                        await asyncio.wait_for(proc.wait(), LINGER_SEC)
                    return job.end("done")
                checked = monotonic()
            if not job.page:
                asked = page_in(handed.read_text(encoding="utf-8", errors="replace"), spec) if handed and handed.exists() else ""
                printed = page_in(text(), spec)
                if printed and not printed_at:
                    printed_at = monotonic()
                if asked or (spec.serves and printed):
                    job.page = asked or printed
                    job.opened = await asyncio.to_thread(page_launch.open_page, job.page)
                    job.state = "waiting"
                elif printed and (handed is None or monotonic() - printed_at > PRINTED_WAIT_SEC):
                    job.page = printed if spec.prints_same else ""
                    job.opened = handed is None  # where there is no stand-in, the CLI opens a browser itself
                    job.state = "waiting"
                elif job.state == "starting" and monotonic() - job.started > PAGE_WAIT_SEC:
                    return job.end("failed", "no_page", cleaned(text()))
            if self._too_old(job):
                return job.end("failed", "expired")
            await asyncio.sleep(STEP_SEC)
        await asyncio.sleep(0.1)  # the rest of its output
        now = await asyncio.to_thread(_mark, job.cli)
        if (proc.returncode == 0 and not spec.serves and now[0] != "logged_out") or (now[0] == "logged_in" and now != before):
            return job.end("done")
        job.end("failed", "network" if CLI_CONNECTIVITY_FAILURE.search(text()) else "ended", cleaned(text()))
