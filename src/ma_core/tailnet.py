"""This computer's Tailscale: the only place that runs its command line.

An installed, signed-in Tailscale is taken as it is: nothing here changes a setting. `Tailscale.status` is the last
reading and starts no process; `refresh` reads again. The address a sign-in opens is a secret until it is used: it goes
to the operator's page only, never into a log or an error.
"""

from __future__ import annotations

import atexit
import ipaddress
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import weakref
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

STATUS_SEC = 5
WHOIS_SEC = 3
LOGIN_SEC = 600
LINUX_INSTALL = "curl -fsSL https://tailscale.com/install.sh | sh"
# Keeps every setting. Where a sign-in is needed and there are settings of the operator's, it prints the whole command.
LINUX_UP = "sudo tailscale up"
OFFICIAL_CONTROL = ("", "https://controlplane.tailscale.com", "https://login.tailscale.com")
NO_BRAINSWAT = ("ios", "android", "tvos")
# Settings a new sign-in would drop, because it starts from an empty profile, and what they are when nobody set them.
# The ones `_login_flags` hands on are not here.
OWN_SETTINGS: dict[str, tuple[Any, ...]] = {
    "ExitNodeID": ("", None), "ExitNodeIP": ("", None), "ExitNodeAllowLANAccess": (False, None), "AutoExitNode": ("", None),
    "AdvertiseRoutes": (None, []), "AdvertiseTags": (None, []), "AdvertiseServices": (None, []), "RunSSH": (False, None),
    "RunWebClient": (False, None), "ShieldsUp": (False, None), "NoSNAT": (False, None), "PostureChecking": (False, None),
    "ForceDaemon": (False, None), **({"NetfilterMode": (2, None)} if sys.platform.startswith("linux") else {}),
}


@dataclass(frozen=True)
class TailscalePeer:
    stable_id: str
    name: str
    os: str  # windows, linux, macos, ... in lower case
    ip: str  # IPv4, or empty
    online: bool
    user_id: int
    same_user: bool  # the same account as this computer; never for a tagged or shared-in device


@dataclass(frozen=True)
class TailscaleStatus:
    """``state``: not_installed, stopped, needs_login, needs_approval, starting, online, offline, userspace, error.
    ``detail`` is a code the page has words for, or empty; see `DETAILS`."""

    state: str
    detail: str = ""
    tun: bool = False
    ip: str = ""
    computer: str = ""
    stable_id: str = ""
    user_id: int = 0  # 0: not known
    account: str = ""
    login_url: str | None = field(default=None, repr=False)  # so that no log line of a status holds it
    command: str | None = None
    peers: tuple[TailscalePeer, ...] = ()


DETAILS = (
    "not_read",  # starting: nothing was read yet
    "open_tailscale",  # stopped or needs_login: the operator does it in the Tailscale program itself
    "own_settings",  # needs_login on Linux: `command` prints the full command, with the operator's settings, to run next
    "signing_in",  # needs_login: the sign-in runs; the address follows in `login_url`
    "permission",  # needs_login: only an administrator may sign in here; `command` says how
    "login_failed", "login_timeout",
    "login_address",  # the address to sign in at was not Tailscale's, so it is not shown
    "service",  # error: Tailscale's background service does not answer
    "other_user",  # error: another user of this computer is using Tailscale
    "unreadable",  # error: the program failed or its answer made no sense
)


@dataclass(frozen=True)
class Caller:
    """Who is behind a connection that came in over Tailscale."""

    stable_id: str
    name: str
    user_id: int
    account: str
    tagged: bool


def find_program() -> str | None:
    """Looked up every time: Tailscale may be installed while the server runs."""
    known: list[Path] = []
    if os.name == "nt":
        known = [Path(folder) / "Tailscale" / "tailscale.exe"
                 for folder in (os.environ.get("ProgramFiles"), r"C:\Program Files") if folder]
        # Before PATH, where Windows also means the current folder, which an agent may have written to.
        if found := next((path for path in known if path.is_file()), None):
            return str(found)
    if on_path := shutil.which("tailscale"):
        return on_path
    if sys.platform == "darwin":
        known = [Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")]
    if os.name != "nt":
        known += [Path("/usr/local/bin/tailscale"), Path("/opt/homebrew/bin/tailscale")]
    return next((str(path) for path in known if path.is_file()), None)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _user(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _ipv4(addresses: Any) -> str:
    for text in addresses if isinstance(addresses, list) else ():
        try:
            if ipaddress.ip_address(text).version == 4:
                return str(text)
        except ValueError:
            continue
    return ""


def _name(device: dict[str, Any]) -> str:
    """The first label of its name in the tailnet; the computer's own name need not be unique there."""
    return _text(device.get("DNSName")).split(".")[0] or _text(device.get("HostName"))


def _peers(data: dict[str, Any], own_user: int) -> tuple[TailscalePeer, ...]:
    peers = []
    for device in map(_dict, _dict(data.get("Peer")).values()):
        system, tags = _text(device.get("OS")).lower(), device.get("Tags")
        # Not a computer that could run BrainSwat: a phone, somebody this one is shared with, a Mullvad exit node.
        if not _text(device.get("ID")) or system in NO_BRAINSWAT or device.get("ShareeNode") or (
                isinstance(tags, list) and "tag:mullvad-exit-node" in tags):
            continue
        user = _user(device.get("UserID"))
        peers.append(TailscalePeer(
            stable_id=device["ID"], name=_name(device), os=system, ip=_ipv4(device.get("TailscaleIPs")),
            online=device.get("Online") is True, user_id=user,
            same_user=bool(own_user) and user == own_user and not tags and not device.get("AltSharerUserID"),
        ))
    return tuple(sorted(peers, key=lambda peer: (peer.name.lower(), peer.stable_id)))


def _state(data: dict[str, Any], own: dict[str, Any]) -> tuple[str, str]:
    backend = data.get("BackendState")
    if backend == "Running":
        if data.get("TUN") is not True:  # it would hand inbound connections to 127.0.0.1
            return "userspace", ""
        return ("online" if own.get("Online") is True else "offline"), ""
    if backend == "NoState" and os.name == "nt":
        return "stopped", "open_tailscale"  # on Windows it works only while its own program runs in the tray
    if backend in ("NoState", "Starting"):
        return "starting", ""
    if backend == "NeedsLogin":
        return "needs_login", ""
    if backend == "NeedsMachineAuth":
        return "needs_approval", ""
    if backend == "Stopped":
        return "stopped", "" if sys.platform.startswith("linux") else "open_tailscale"
    return "error", "other_user" if backend == "InUseOtherUser" else "unreadable"


def _login_address(url: str, control: str) -> bool:
    """Whether this is where Tailscale, or the control server the operator chose, signs people in."""
    try:
        found, own = urlsplit(url), urlsplit(control)
        if found.scheme != "https" or found.username is not None or found.password is not None:
            return False
        if any(char.isspace() or not char.isprintable() or char == "\\" for char in url):
            return False
        if found.hostname == "login.tailscale.com":
            return found.port in (None, 443)
        return control not in OFFICIAL_CONTROL and bool(found.hostname) and found.hostname == own.hostname
    except ValueError:
        return False


def _login_flags(prefs: dict[str, Any]) -> list[str] | None:
    """How to sign in without losing a setting, or None when the operator has some that only `tailscale up` keeps.

    `tailscale login` always starts from an empty profile (see its source), so what was set has to be said again.
    """
    if any(name in prefs and prefs[name] not in unset for name, unset in OWN_SETTINGS.items()):
        return None
    if _dict(prefs.get("AppConnector")).get("Advertise"):
        return None
    signed_in_before = bool(_text(_dict(_dict(prefs.get("Config")).get("UserProfile")).get("LoginName")))
    dns, routes = (prefs.get("CorpDNS") is True, prefs.get("RouteAll") is True) if signed_in_before else (False, False)
    flags = [f"--accept-dns={str(dns).lower()}", f"--accept-routes={str(routes).lower()}"]
    if (control := _text(prefs.get("ControlURL"))) not in OFFICIAL_CONTROL:
        flags.append(f"--login-server={control}")
    for flag, name in (("hostname", "Hostname"), ("operator", "OperatorUser")):
        if value := _text(prefs.get(name)):
            flags.append(f"--{flag}={value}")
    return flags


class _Login:
    """One sign-in under way."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.process: subprocess.Popen[str] | None = None
        self.lock = threading.Lock()

    def stop(self) -> None:
        with self.lock:
            self.cancelled.set()
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()


class Tailscale:
    """``command`` replaces the installed program, for tests."""

    def __init__(self, command: list[str] | None = None) -> None:
        self._command = command
        self._status = TailscaleStatus("starting", "not_read")
        self._reading = threading.Lock()
        self._reads = 0
        self._login_lock = threading.Lock()
        self._login: _Login | None = None
        self._login_result = ""  # how the last sign-in ended, while one is still needed
        self._flags: list[str] | None = None  # of a sign-in that was broken off: the settings it left are not the operator's
        self._control = ""  # the operator's own control server, when the sign-in goes there

    # --------------------------------------------------------------- reading

    def _program(self) -> list[str] | None:
        if self._command is not None:
            return self._command
        found = find_program()
        if found is None:
            return None
        # The program inside the macOS app opens its window unless it is told to be the command line.
        return ["/usr/bin/env", "TAILSCALE_BE_CLI=1", found] if ".app/" in found else [found]

    @staticmethod
    def _run(argv: list[str], timeout: float) -> tuple[int, str, str]:
        from ma_network.tailscale_doctor import _default_runner

        return _default_runner(argv, timeout=timeout)

    def _json(self, program: list[str], *args: str, timeout: float) -> tuple[dict[str, Any] | None, str]:
        """The answer, or None and what the program said, which may hold an address and is never passed on."""
        code, out, said = self._run([*program, *args], timeout)
        if code != 0:
            return None, said
        try:
            data = json.loads(out)
        except ValueError:
            return None, ""
        return (data, "") if isinstance(data, dict) else (None, "")

    def status(self) -> TailscaleStatus:
        """The last reading. Starts no process."""
        return self._status

    def refresh(self) -> TailscaleStatus:
        """Read again (at most 5 s); call it off the event loop. Those who ask while one is read wait for one more, not
        for one each."""
        asked = self._reads
        with self._reading:
            if self._reads > asked:  # began after this call did
                return self._status
            self._reads += 1
            found, address = self._read()
            with self._login_lock:  # so that a reading begun before a cancel does not bring the address back
                self._status = found = self._with_login(found, address)
            return found

    def _read(self) -> tuple[TailscaleStatus, str]:
        """The status, and the address to sign in at as Tailscale gives it."""
        linux = sys.platform.startswith("linux")
        program = self._program()
        if program is None:
            return TailscaleStatus("not_installed", command=LINUX_INSTALL if linux else None), ""
        data, said = self._json(program, "status", "--json", timeout=STATUS_SEC)
        if data is None:
            if "already in use" in said.lower():
                return TailscaleStatus("error", "other_user"), ""
            if "failed to connect to local" not in said.lower():
                return TailscaleStatus("error", "unreadable"), ""
            systemd = linux and Path("/run/systemd/system").is_dir()
            return TailscaleStatus("error", "service", command="sudo systemctl start tailscaled" if systemd else None), ""
        own = _dict(data.get("Self"))
        state, detail = _state(data, own)
        user = 0 if own.get("Tags") else _user(own.get("UserID"))  # tagged devices share one made-up user
        found = TailscaleStatus(
            state=state, detail=detail, tun=data.get("TUN") is True, ip=_ipv4(own.get("TailscaleIPs")), computer=_name(own),
            stable_id=_text(own.get("ID")), user_id=user,
            account=_text(_dict(_dict(data.get("User")).get(str(user))).get("LoginName")),
            command=LINUX_UP if linux and state == "stopped" else None, peers=_peers(data, user),
        )
        return found, _text(data.get("AuthURL"))

    # --------------------------------------------------------------- who is calling

    def whois(self, ip: str, port: int) -> Caller | None:
        """Who is at the other end of a connection (at most 3 s), or None when that is not certain."""
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return None
        program = self._program()
        if program is None:
            return None
        where = f"[{address}]:{int(port)}" if address.version == 6 else f"{address}:{int(port)}"
        data, _ = self._json(program, "whois", "--json", where, timeout=WHOIS_SEC)
        node, profile = _dict(_dict(data).get("Node")), _dict(_dict(data).get("UserProfile"))
        stable_id, user = _text(node.get("StableID")), _user(node.get("User"))
        if not stable_id or not user or user != profile.get("ID") or node.get("Sharer"):
            return None
        return Caller(stable_id=stable_id, name=_text(node.get("Name")).split(".")[0] or _text(node.get("ComputedName")),
                      user_id=user, account=_text(profile.get("LoginName")), tagged=bool(node.get("Tags")))

    # --------------------------------------------------------------- signing in

    def _with_login(self, found: TailscaleStatus, address: str) -> TailscaleStatus:
        """What the sign-in adds to a reading. The caller holds `_login_lock`."""
        if found.state != "needs_login":
            self._login_result = ""
            if found.state != "starting":
                self._flags = None
            return found
        if self._login is not None:
            if not address:
                return replace(found, detail="signing_in")
            if _login_address(address, self._control):
                return replace(found, detail="signing_in", login_url=address)
            return replace(found, detail="login_address")
        command = None
        if sys.platform.startswith("linux"):
            if self._login_result == "own_settings":
                command = LINUX_UP
            elif self._login_result == "permission":
                flags = self._flags or []
                operator = "" if any(flag.startswith("--operator=") for flag in flags) else " --operator=$USER"
                command = f"{LINUX_UP} {shlex.join(flags)}{operator}"
        return replace(found, detail=self._login_result, command=command)

    def start_login(self) -> None:
        """Begin the sign-in in the background. Does nothing unless Tailscale asks for one."""
        with self._login_lock:
            if self._login is not None or self._status.state != "needs_login":
                return
            login = self._login = _Login()
            self._login_result = ""
            self._status = replace(self._status, detail="signing_in", login_url=None, command=None)
        # It must not outlive the server; `--timeout` ends it when the server had no time to.
        atexit.register(_stop_at_exit, weakref.ref(login))
        threading.Thread(target=self._sign_in, args=(login,), name="tailscale-login", daemon=True).start()

    def cancel_login(self) -> None:
        """Stop the sign-in, if one runs. The page loses the address at once."""
        with self._login_lock:
            login, self._login = self._login, None
            self._login_result = ""
            if login is not None and self._status.state == "needs_login":
                self._status = replace(self._status, detail="", login_url=None)
        if login is not None:
            login.stop()

    def _sign_in(self, login: _Login) -> None:
        try:
            result = self._run_login(login)
        except (OSError, subprocess.SubprocessError):
            result = "login_failed"
        finally:
            login.stop()
        with self._login_lock:
            if self._login is not login:  # cancelled, and perhaps started again
                return
            self._login, self._login_result = None, result
        self.refresh()

    def _run_login(self, login: _Login) -> str:
        """Returns how it ended: empty when Tailscale says the computer is signed in."""
        program = self._program()
        if program is None or self.refresh().state != "needs_login":
            return ""
        prefs, _ = self._json(program, "debug", "prefs", timeout=STATUS_SEC)
        if prefs is None:
            return "login_failed"
        flags = self._flags or _login_flags(prefs)
        if flags is None:
            return "own_settings" if sys.platform.startswith("linux") else "open_tailscale"
        with login.lock:
            if login.cancelled.is_set():
                return ""
            self._flags = flags
            self._control = next((flag.partition("=")[2] for flag in flags if flag.startswith("--login-server=")), "")
            login.process = subprocess.Popen(
                [*program, "login", *flags, f"--timeout={LOGIN_SEC}s"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        said = ""
        for _ in range(LOGIN_SEC):
            try:
                said = login.process.communicate(timeout=1)[1] or ""
                break
            except subprocess.TimeoutExpired:
                if self._status.login_url is None:
                    self.refresh()
        else:
            return "login_timeout"
        if login.process.returncode == 0:
            return ""
        # Its words may hold the address, so only what they mean leaves this function.
        said = said.lower()
        if "access denied" in said or "permission denied" in said:
            return "permission"
        return "login_timeout" if "timeout" in said or "timed out" in said else "login_failed"


def _stop_at_exit(reference: weakref.ref[_Login]) -> None:
    if (login := reference()) is not None:
        login.stop()
