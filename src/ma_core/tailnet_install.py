"""Install Tailscale on Windows, and let other computers of the tailnet through the Windows firewall.

The installer is the official MSI, checked by its checksum and by its signature, and held open against any change from
before the check until Windows is done with it. The installation and the firewall rule share one administrator prompt.
What runs behind that prompt is a command line of programs in System32 only: a script file, PowerShell (it loads modules
from the user's own folders) or BrainSwat's own Python could be changed by anything the user runs.

Elsewhere nothing is installed: Linux gets the official command to run (`tailnet.py`), macOS the download page.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import hashlib
import ipaddress
import json
import os
import platform
import re
import shutil
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ma_core import tailnet

PAGES = "https://pkgs.tailscale.com/stable/"
DOWNLOAD_PAGE = "https://tailscale.com/download"
SIGNER = "Tailscale Inc."
MAX_BYTES = 400 * 1024**2  # the installer has about 172 MB
MAX_INDEX_BYTES = 1024**2
DISK_NEEDED = 1024**3
INSTALL_LIMIT_SEC = 30 * 60
RULE = "BrainSwat (Tailscale)"
PORTS = (47610, 47613)
PHONE_PORTS = (47620, 47623)
REMOTE = "100.64.0.0/10"  # the addresses Tailscale gives out
_RULES_KEY = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules"


class InstallError(Exception):
    """``reason`` is a code the page has its own words for; the text is for the log and as a fallback."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class _Cancelled(Exception):
    pass


@dataclass
class _Job:
    """The step under way, or how the last one ended. Lives in memory: a restarted server has none."""

    running: bool = False
    step: str | None = None  # download, check, install, firewall
    percent: int | None = None
    size: int = 0
    reason: str | None = None
    message: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)


_jobs: dict[str, _Job] = {}
_jobs_lock = threading.Lock()
_firewall = {PORTS: "missing", PHONE_PORTS: "missing"}  # one per computer, so not per data directory


def _home(config: Any) -> Path:
    return Path(getattr(config, "data_dir", config)).resolve() / "tools" / "tailscale-setup"


def _windows() -> bool:
    return os.name == "nt"


def status(config: Any) -> dict[str, Any]:
    """The `install` object of ``GET /api/live/tailnet``. ``step``: download, check, install or firewall.
    ``reason``: declined, failed, download_failed, bad_checksum, bad_signature, disk_full, unsupported or None."""
    with _jobs_lock:
        job = _jobs.get(str(_home(config))) or _Job()
        return {
            "supported": _windows(), "running": job.running, "step": job.step if job.running else None,
            "percent": job.percent if job.running else None, "reason": job.reason, "message": job.message,
            "download_bytes": job.size, "download_page": DOWNLOAD_PAGE,
        }


def start(config: Any) -> None:
    """Download, check and install Tailscale and set the firewall rule, in a thread of its own. Does nothing while a
    step runs. Where Tailscale is there already, only the rule is set."""
    _begin(config, _install if tailnet.find_program() is None else _allow)


def allow(config: Any) -> None:
    """Set the firewall rule alone, with one administrator prompt; progress in `status` with step ``firewall``."""
    _begin(config, _allow)


def cancel(config: Any) -> None:
    """Stop a download. The administrator prompt and what follows it cannot be stopped from here."""
    with _jobs_lock:
        job = _jobs.get(str(_home(config)))
    if job:
        job.cancel.set()


def _begin(config: Any, work: Any) -> None:
    home = _home(config)
    with _jobs_lock:
        job = _jobs.get(str(home))
        if job and job.running:
            return
        job = _jobs[str(home)] = _Job(running=True, step="firewall" if work is _allow else "download")

    def run() -> None:
        reason = message = None
        try:
            if not _windows():
                raise InstallError("unsupported", "BrainSwat installs Tailscale on Windows only")
            work(home, job)
        except _Cancelled:
            pass
        except InstallError as exc:
            reason, message = exc.reason, str(exc)
        except Exception as exc:  # a full disk, a folder that cannot be written: the operator sees it and can try again
            reason, message = "failed", f"{type(exc).__name__}: {exc}"
        with contextlib.suppress(Exception):  # whatever happens, the job must end
            check_firewall(config)
        with _jobs_lock:
            job.running, job.reason, job.message = False, reason, message

    threading.Thread(target=run, name="tailscale-install", daemon=True).start()


def _set(job: _Job, step: str, percent: int | None = None) -> None:
    if job.cancel.is_set():
        raise _Cancelled
    with _jobs_lock:
        job.step, job.percent = step, percent


# --------------------------------------------------------------- install

def _install(home: Path, job: _Job) -> None:
    program = _program_path()
    _quoted(str(home)), _quoted(program)  # a path that cannot be passed on is known before the download
    shutil.rmtree(home, ignore_errors=True)  # of an installation the server did not live to finish
    home.mkdir(parents=True)
    try:
        _restrict(home)
        if shutil.disk_usage(home).free < DISK_NEEDED:
            raise InstallError("disk_full", "Installing needs 1 GB of free disk space")
        _set(job, "download", 0)
        name = _installer_name(_fetch("?mode=json", MAX_INDEX_BYTES), _machine())
        digest = _digest(_fetch(f"{name}.sha256", 1024))
        file = home / name
        _download(name, file, job)
        with _held(file) as content:
            _set(job, "check")
            found = hashlib.file_digest(content, "sha256").hexdigest()
            if found != digest:
                raise InstallError("bad_checksum", "The downloaded file is not the expected one")
            _check_signer(*_signature(file))
            _set(job, "install")
            code = _elevated([*_rule_commands(program, _rules()), _msi_command(file)])
        if code in (1602, 1223):
            raise InstallError("declined", "The installation was declined")
        if code not in (0, 3010):  # 3010: done, and Windows wants a restart some time
            raise InstallError("failed", f"The Tailscale installer ended with code {code}")
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _fetch(path: str, limit: int) -> bytes:
    import httpx

    data = b""
    try:
        with httpx.stream("GET", PAGES + path, timeout=60) as answer:
            _only_ok(answer)
            for chunk in answer.iter_bytes():
                data += chunk
                if len(data) > limit:
                    raise InstallError("download_failed", "The answer of pkgs.tailscale.com is too long")
    except httpx.HTTPError as exc:
        raise InstallError("download_failed", f"{type(exc).__name__}: {exc}") from exc
    return data


def _only_ok(answer: Any) -> None:
    if answer.status_code != 200:  # a redirect too: these files are served from that address itself
        raise InstallError("download_failed", f"pkgs.tailscale.com answered {answer.status_code}")


def _installer_name(index: bytes, machine: str) -> str:
    try:
        name = json.loads(index)["MSIs"][machine]
    except (ValueError, KeyError, TypeError) as exc:
        raise InstallError("unsupported", f"There is no Tailscale installer for {machine}") from exc
    if not isinstance(name, str) or not re.fullmatch(rf"tailscale-setup-[0-9]+(\.[0-9]+){{1,3}}-{machine}\.msi", name):
        raise InstallError("download_failed", "The package list names an unexpected file")
    return name


def _digest(text: bytes) -> str:
    if not re.fullmatch(rb"[0-9a-f]{64}\s*", text):
        raise InstallError("download_failed", "The checksum of the installer cannot be read")
    return text[:64].decode()


def _download(name: str, target: Path, job: _Job) -> None:
    import httpx

    done = 0
    try:
        with httpx.stream("GET", PAGES + name, timeout=60) as answer, target.open("xb") as out:
            _only_ok(answer)
            size = int(answer.headers.get("content-length") or 0)
            with _jobs_lock:
                job.size = size
            for chunk in answer.iter_bytes(1 << 20):
                done += len(chunk)
                if max(done, size) > MAX_BYTES:
                    raise InstallError("download_failed", "The installer is larger than expected")
                out.write(chunk)
                _set(job, "download", min(done * 100 // size, 100) if size else None)
    except httpx.HTTPError as exc:
        raise InstallError("download_failed", f"{type(exc).__name__}: {exc}") from exc


def _machine() -> str:
    """The processor of the computer, which a program built for another one (Python on ARM) is not told."""
    if os.name == "nt":
        with contextlib.suppress(AttributeError, OSError):
            process, native = ctypes.c_ushort(), ctypes.c_ushort()
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            kernel32.IsWow64Process2.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            if kernel32.IsWow64Process2(kernel32.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)):
                return {0x8664: "amd64", 0xAA64: "arm64", 0x014C: "x86"}.get(native.value, "unknown")
    machine = platform.machine().lower()
    return {"x86_64": "amd64", "aarch64": "arm64", "i386": "x86", "i686": "x86"}.get(machine, machine)


def _restrict(folder: Path) -> None:
    """Only the user, administrators and Windows itself, whose installer service reads the file under its own account."""
    if os.name != "nt":
        folder.chmod(0o700)
        return
    import ntsecuritycon
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()
    acl = win32security.ACL()
    inherit = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
    for who in (user, win32security.CreateWellKnownSid(win32security.WinLocalSystemSid),
                win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid)):
        acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, inherit, ntsecuritycon.FILE_ALL_ACCESS, who)
    win32security.SetNamedSecurityInfo(
        str(folder), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION, None, None, acl, None)


@contextlib.contextmanager
def _held(file: Path) -> Iterator[Any]:
    """The file, open for reading. On Windows nobody can write, replace or delete it, or rename a folder above it,
    until this ends."""
    if os.name != "nt":
        with file.open("rb") as content:
            yield content
        return
    import msvcrt

    import win32con
    import win32file

    handle = win32file.CreateFile(str(file), win32con.GENERIC_READ, win32con.FILE_SHARE_READ, None, win32con.OPEN_EXISTING, 0, None)
    with os.fdopen(msvcrt.open_osfhandle(handle.Detach(), os.O_RDONLY | os.O_BINARY), "rb") as content:
        yield content


def _system_folder() -> str:
    """Asked of Windows, because an environment variable can say anything."""
    import win32api

    return win32api.GetSystemDirectory()


def _signature(file: Path) -> tuple[str, bytes]:
    """What Windows says about the signature, and the signer's certificate."""
    script = (
        "$s = Get-AuthenticodeSignature -LiteralPath $env:BSWAT_SIGNED_FILE; $s.Status.ToString(); "
        "if ($s.SignerCertificate) { [Convert]::ToBase64String($s.SignerCertificate.RawData) }")
    # A PSModulePath of PowerShell 7, inherited from a terminal, keeps this one from finding its own modules.
    env = {name: value for name, value in os.environ.items() if name.upper() != "PSMODULEPATH"}
    env["BSWAT_SIGNED_FILE"] = str(file)
    found = subprocess.run(
        [_system_folder() + r"\WindowsPowerShell\v1.0\powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", timeout=180, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.split()
    return (found[0] if found else ""), base64.b64decode(found[1]) if len(found) == 2 else b""


def _check_signer(state: str, certificate: bytes) -> None:
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    if state != "Valid":
        raise InstallError("bad_signature", f"Windows does not accept the signature of the installer ({state or 'no answer'})")
    try:
        names = [item.value for item in x509.load_der_x509_certificate(certificate).subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)]
    except ValueError:
        names = []
    if names != [SIGNER]:
        raise InstallError("bad_signature", "The installer is not signed by Tailscale")


# --------------------------------------------------------------- the administrator's step

def _quoted(value: str) -> str:
    """For `cmd /c`, where only these characters mean something inside quotes."""
    if re.search(r'["%\x00-\x1f]', value) or value.endswith("\\"):
        raise InstallError("failed", f"Windows cannot pass on this path safely: {value}")
    return f'"{value}"'


def _msi_command(file: Path) -> str:
    """The last command, so that its exit code is the one of the whole step. It has a window, so `cmd` must be told to wait."""
    return f'start "" /wait {_quoted(_system_folder() + chr(92) + "msiexec.exe")} /i {_quoted(str(file))} /passive /norestart'


def _elevated(commands: list[str]) -> int:
    """Run the commands one after the other behind one administrator prompt; the exit code of the last one, which `cmd`
    passes on after `start /wait` only when it is told to `exit`."""
    return _run_elevated(_system_folder() + r"\cmd.exe", f'/d /e:on /v:off /s /c "{" & ".join([*commands, "exit"])}"')


def _run_elevated(program: str, arguments: str, verb: str = "runas") -> int:
    import pythoncom
    import pywintypes
    import win32con
    import win32event
    import win32process
    import winerror
    from win32com.shell import shell, shellcon

    pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    try:
        started = shell.ShellExecuteEx(
            fMask=shellcon.SEE_MASK_NOCLOSEPROCESS | shellcon.SEE_MASK_FLAG_DDEWAIT | shellcon.SEE_MASK_FLAG_NO_UI,  # wait, no message box
            lpVerb=verb, lpFile=program, lpParameters=arguments, lpDirectory=_system_folder(), nShow=win32con.SW_HIDE)
        handle = started["hProcess"]
        if win32event.WaitForSingleObject(handle, INSTALL_LIMIT_SEC * 1000) != win32event.WAIT_OBJECT_0:
            raise InstallError("failed", "The installation did not end within half an hour")
        return win32process.GetExitCodeProcess(handle)
    except pywintypes.error as exc:
        if exc.winerror == winerror.ERROR_CANCELLED:
            raise InstallError("declined", "The administrator prompt was declined") from exc
        raise InstallError("failed", f"Windows could not start the step (error {exc.winerror})") from exc
    finally:
        pythoncom.CoUninitialize()


# --------------------------------------------------------------- firewall

def firewall(config: Any, ports: tuple[int, ...] = PORTS) -> str:
    """``ok``, ``missing`` or ``not_needed`` as last checked; starts nothing. ``missing`` on Windows until checked. Asked for
    one entrance at a time: a rule written before there was one for phones still does for the other."""
    return _firewall[ports[0], ports[-1]] if _windows() else "not_needed"


def check_firewall(config: Any) -> str:
    """Look at the firewall's rules now; call it off the event loop."""
    if not _windows():
        return "not_needed"
    rules, program = _rules(), _program_path()
    _firewall.update({ports: _judge(rules, program, ports) for ports in _firewall})
    return _firewall[PORTS]


def _allow(home: Path, job: _Job) -> None:
    program = _program_path()
    code = _elevated(_rule_commands(program, _rules()))
    if any(_judge(_rules(), program, ports) != "ok" for ports in (PORTS, PHONE_PORTS)):
        raise InstallError("failed", f"Windows did not take the firewall rule (code {code})")


def _program_path() -> str:
    """The program that listens: in a virtual environment `sys.executable` only starts it."""
    import win32api

    return os.path.realpath(win32api.GetModuleFileName(0))


def _rules() -> list[dict[str, list[str]]]:
    """Every rule of the Windows firewall, from the registry: `netsh` tells whether one allows or blocks only in the
    language of the system. An entry reads ``v2.30|Action=Allow|Active=TRUE|Dir=In|Protocol=6|App=C:\\...|Name=...|``."""
    import winreg

    rules = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _RULES_KEY) as key:
        for index in range(winreg.QueryInfoKey(key)[1]):
            try:
                value = winreg.EnumValue(key, index)[1]
            except OSError:  # one was removed meanwhile
                break
            rules.append(_parse(str(value)))
    return rules


def _parse(value: str) -> dict[str, list[str]]:
    rule: dict[str, list[str]] = {}
    for part in value.split("|"):
        name, sign, text = part.partition("=")
        if sign:
            rule.setdefault(name, []).append(text)
    return rule


def _is(rule: dict[str, list[str]], name: str, value: str) -> bool:
    return [text.lower() for text in rule.get(name, [])] == [value.lower()]


def _for_program(rule: dict[str, list[str]], program: str) -> bool:
    """An active rule for connections that come in to this program over TCP (or over anything)."""
    apps = [os.path.expandvars(app).lower() for app in rule.get("App", [])]
    return (_is(rule, "Active", "TRUE") and _is(rule, "Dir", "In") and apps == [program.lower()]
            and ("Protocol" not in rule or _is(rule, "Protocol", "6")))


def _blocks(rules: list[dict[str, list[str]]], program: str) -> list[dict[str, list[str]]]:
    return [rule for rule in rules if _is(rule, "Action", "Block") and _for_program(rule, program)]


def _judge(rules: list[dict[str, list[str]]], program: str, ports: tuple[int, int] = PORTS) -> str:
    """Whether BrainSwat's rule is there as it is written today, and no other one blocks the program, which would win."""
    if _blocks(rules, program):
        return "missing"
    return "ok" if any(_is(rule, "Action", "Allow") and _is(rule, "Name", RULE)
                       and len(rule.get("Profile", [])) in (0, 3)  # every network, said or not
                       and _for_program(rule, program) and _covers(rule, ports) for rule in rules) else "missing"


def _covers(rule: dict[str, list[str]], wanted: tuple[int, int]) -> bool:
    """The ports and addresses, however Windows wrote them down. What cannot be read counts as right: the rule has our
    name, and asking for the administrator again would change nothing."""
    ports = [text for name, texts in rule.items() if name.startswith("LPort") for text in texts]
    remote = [text for name, texts in rule.items() if name.startswith("RA4") for text in texts]
    try:
        spans = [tuple(int(end) for end in (text.split("-") * 2)[:2]) for text in ports]
        networks = [ipaddress.ip_network(text, strict=False) for text in remote]
    except ValueError:
        return True
    return ((not spans or any(low <= wanted[0] and wanted[1] <= high for low, high in spans))
            and (not networks or any(network.supernet_of(ipaddress.ip_network(REMOTE)) for network in networks if network.version == 4)))


def _rule_commands(program: str, rules: list[dict[str, list[str]]]) -> list[str]:
    """The rule under its name, in place of an older one, and without the Block rules Windows wrote for this program when
    its question was dismissed. `netsh` cannot be told to delete only what blocks, so each is named as closely as it can be."""
    netsh = _quoted(_system_folder() + r"\netsh.exe") + " advfirewall firewall"
    app = _quoted(program)
    commands = []
    for rule in _blocks(rules, program):
        name = (rule.get("Name") or [""])[0]
        # A name from the program's own description may hold anything, and "@..." stands for a text in a library.
        named = _quoted(name) if re.fullmatch(r"[^@\"%\x00-\x1f][^\"%\x00-\x1f]*(?<!\\)", name) else "all"
        profiles = [text.lower() for text in rule.get("Profile", []) if text.lower() in ("public", "private", "domain")]
        commands.append(f"{netsh} delete rule name={named} dir=in program={app} protocol={'tcp' if 'Protocol' in rule else 'any'}"
                        + (f" profile={','.join(profiles)}" if profiles else ""))
    return [
        *dict.fromkeys(commands),
        f'{netsh} delete rule name="{RULE}"',
        f'{netsh} add rule name="{RULE}" dir=in action=allow protocol=TCP localport={PORTS[0]}-{PORTS[1]},{PHONE_PORTS[0]}-{PHONE_PORTS[1]} remoteip={REMOTE} '
        f"program={app} profile=any enable=yes",
    ]
