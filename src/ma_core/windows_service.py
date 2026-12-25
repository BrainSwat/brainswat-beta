"""`bswat service` on Windows: a hidden supervisor process, started at sign-in from the user's own `Run` registry key.

Nothing here needs administrator rights, which a real Windows service and a scheduled task with a sign-in trigger do.
The supervisor (`pythonw -m ma_core.windows_service <name>`) starts the server with a hidden console, so that git and
the agent CLIs it runs open no windows, starts it again when it fails, and stops it when `bswat service stop` asks.
The same limits as the systemd unit in `service.py` apply.
"""

from __future__ import annotations

import collections
import json
import locale
import logging
import os
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from ma_core.secret_files import open_secret_file

if os.name == "nt":
    import pywintypes
    import win32api
    import win32con
    import win32console
    import win32event
    import win32job
    import win32profile
    import win32security
    import winerror
    import winreg

MARKER = "Written by `bswat service install`."
MODULE = "ma_core.windows_service"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"  # Task Manager > Startup apps
RESTART_DELAY_SEC = 5.0
RESTART_WINDOW_SEC = 300.0
RESTART_LIMIT = 20
STOP_TIMEOUT_SEC = 20.0


# ---- the definition file, and the sign-in entry


def services_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "BrainSwat" / "services"


def definition_path(name: str) -> Path:
    return services_dir() / f"{name}.json"


def _state_path(name: str) -> Path:
    return services_dir() / f"{name}.state"


def read_definition(name: str) -> dict[str, Any] | None:
    """What `write_definition` stored. None: no file. ValueError: a file this command did not write."""
    path = definition_path(name)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("written_by") != MARKER or not isinstance(data.get("serve_args"), list):
        raise ValueError(f"{path} was not written by this command; it is left as it is.")
    return data


def write_definition(
    name: str, serve_args: list[str], env: dict[str, str], log_dir: Path, *, git_dir: Path | None = None,
) -> None:
    """`git_dir`: the Git the Windows application brings, for a computer without a usable one."""
    path = definition_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"written_by": MARKER, "serve_args": serve_args, "env": env, "log_dir": str(log_dir),
            **({"git_dir": str(git_dir)} if git_dir else {})}
    with open_secret_file(path, flags=os.O_TRUNC) as handle:  # a proxy address can hold a password
        json.dump(data, handle, ensure_ascii=False, indent=2)


def remove_definition(name: str) -> None:
    definition_path(name).unlink(missing_ok=True)
    _state_path(name).unlink(missing_ok=True)


def supervisor_command(name: str) -> list[str]:
    # -P: started at sign-in in a directory we do not choose, which must not be searched for modules.
    return [str(Path(sys.executable).with_name("pythonw.exe")), "-P", "-m", MODULE, name]


def _run_value_name(name: str) -> str:
    return f"BrainSwat ({name})"


def enable_at_sign_in(name: str, argv: list[str] | None = None) -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        command = subprocess.list2cmdline(argv or supervisor_command(name))
        winreg.SetValueEx(key, _run_value_name(name), 0, winreg.REG_SZ, command)


def disable_at_sign_in(name: str) -> None:
    for path in (RUN_KEY, APPROVED_KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _run_value_name(name))
        except FileNotFoundError:
            pass


def starts_at_sign_in(name: str) -> bool:
    value = _run_value_name(name)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, value)
    except FileNotFoundError:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY) as key:
            blob = winreg.QueryValueEx(key, value)[0]
    except FileNotFoundError:
        return True
    return not (blob and blob[0] & 1)  # an odd first byte: switched off by the user in Task Manager


# ---- talking to a running supervisor


def _event_name(name: str) -> str:
    # Global: `bswat service stop` may run in another session of the same user, for example over SSH.
    return f"Global\\BrainSwat-service-{win32api.GetUserName()}-{name}"


def is_running(name: str) -> bool:
    try:
        win32event.OpenEvent(win32con.SYNCHRONIZE, False, _event_name(name)).Close()
    except pywintypes.error as exc:
        return exc.winerror != winerror.ERROR_FILE_NOT_FOUND
    return True


def read_state(name: str) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def start(name: str) -> None:
    """Start the supervisor as sign-in would: with the user's own environment, not this terminal's."""
    if is_running(name):
        return
    _state_path(name).unlink(missing_ok=True)
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY | win32con.TOKEN_DUPLICATE)
    env = win32profile.CreateEnvironmentBlock(token, False)
    if "BSWAT_APP_NAME" in os.environ:  # a trial beside a real installation keeps its files in a place of its own
        env["LOCALAPPDATA"] = os.environ["LOCALAPPDATA"]
    popen_detached(supervisor_command(name), env=env, cwd=str(Path.home()),
                   creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


def popen_detached(argv: list[str], *, creationflags: int = 0, **options: Any) -> subprocess.Popen[bytes]:
    """Start a program outside this process's job, so that it lives on when the job ends."""
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, **options}
    try:
        return subprocess.Popen(argv, creationflags=creationflags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except PermissionError:  # the job of the terminal or service around us does not allow it
        return subprocess.Popen(argv, creationflags=creationflags, **options)


def stop(name: str) -> bool:
    """Ask the supervisor to stop the server and end; True once both are gone."""
    try:
        event = win32event.OpenEvent(win32event.EVENT_MODIFY_STATE, False, _event_name(name))
    except pywintypes.error as exc:
        return exc.winerror == winerror.ERROR_FILE_NOT_FOUND
    win32event.SetEvent(event)
    event.Close()  # the event is gone once the supervisor, its other holder, has ended
    deadline = time.monotonic() + STOP_TIMEOUT_SEC + 10
    while time.monotonic() < deadline:
        if not is_running(name):
            return True
        time.sleep(0.2)
    return False


# ---- the supervisor itself


def _decode(line: bytes) -> str:
    """Python writes to a pipe in the system's code page (GBK on a Chinese Windows); other programs write UTF-8."""
    try:
        return line.decode("utf-8").rstrip()
    except UnicodeDecodeError:
        return line.decode(locale.getencoding(), errors="replace").rstrip()


class _Supervisor:
    def __init__(self, name: str, definition: dict[str, Any], stop_event: Any, log: logging.Logger) -> None:
        self.name = name
        self.stop_event = stop_event
        self.log = log
        self.command = [str(Path(sys.executable).with_name("python.exe")), "-P", "-m", "ma_core.serve",
                        *definition["serve_args"]]
        self.env = {**os.environ, "PYTHONUNBUFFERED": "1", **(definition.get("env") or {})}
        if definition.get("git_dir"):
            from ma_core.desktop import with_git

            self.env = with_git(self.env, Path(definition["git_dir"]))
        # Every process the server starts ends with this one, however it ends. A terminal opened from Studio may leave.
        self.job = win32job.CreateJobObject(None, "")
        limits = win32job.QueryInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] = (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        win32job.SetInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation, limits)
        win32job.AssignProcessToJobObject(self.job, win32api.GetCurrentProcess())

    def run(self) -> None:
        failures: collections.deque[float] = collections.deque(maxlen=RESTART_LIMIT)
        while True:
            code, output = self._run_once()
            if code is None:
                self.log.info("Stopped on request.")
                return
            if code == 0:
                self.log.info("The server ended by itself without an error; not starting it again.")
                return
            now = time.monotonic()
            failures.append(now)
            self.log.error("The server ended with exit code %s. Its last output:\n%s", code, output or "(none)")
            if len(failures) == RESTART_LIMIT and now - failures[0] < RESTART_WINDOW_SEC:
                self.log.error("It failed %s times in %.0f seconds; giving up. Run `bswat service restart` after "
                               "fixing the cause.", RESTART_LIMIT, now - failures[0])
                return
            self._write_state(server_pid=None, failures=len(failures))
            if win32event.WaitForSingleObject(self.stop_event, int(RESTART_DELAY_SEC * 1000)) == win32event.WAIT_OBJECT_0:
                self.log.info("Stopped on request.")
                return

    def _run_once(self) -> tuple[int | None, str]:
        """Run the server until it ends (its exit code) or a stop is asked for (None)."""
        tail: collections.deque[str] = collections.deque(maxlen=40)
        proc = subprocess.Popen(
            self.command, env=self.env, cwd=str(Path.home()), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            # A hidden console the server's children share, and a group of its own for the Ctrl+Break that stops it.
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        # The server keeps its own log; this keeps what it says when it cannot even start.
        reader = threading.Thread(target=lambda: tail.extend(_decode(line) for line in proc.stdout), daemon=True)
        reader.start()
        self.log.info("Server started (process %s).", proc.pid)
        self._write_state(server_pid=proc.pid)
        signalled = win32event.WaitForMultipleObjects([self.stop_event, int(proc._handle)], False, win32event.INFINITE)
        if signalled == win32event.WAIT_OBJECT_0:
            self._ask_to_end(proc)
            self._end_the_rest()
            return None, ""
        code = proc.wait()
        self._end_the_rest()  # what a crashed server leaves behind would work beside the next one
        reader.join(timeout=2)
        return code, "\n".join(tail)

    def _ask_to_end(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            # A process has one console at most: join the server's for the moment the signal takes.
            try:
                win32console.FreeConsole()
            except pywintypes.error:
                pass  # it had none, as usual under pythonw
            win32console.AttachConsole(proc.pid)
            try:
                win32console.GenerateConsoleCtrlEvent(win32console.CTRL_BREAK_EVENT, proc.pid)
            finally:
                win32console.FreeConsole()
            proc.wait(timeout=STOP_TIMEOUT_SEC)
        except (pywintypes.error, subprocess.TimeoutExpired) as exc:
            self.log.warning("The server did not end when asked (%s); ending it now.", exc)

    def _end_the_rest(self) -> None:
        for _ in range(20):  # a process may start another one meanwhile
            others = [pid for pid in win32job.QueryInformationJobObject(self.job, win32job.JobObjectBasicProcessIdList)
                      if pid != os.getpid()]
            if not others:
                return
            for pid in others:
                try:
                    handle = win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, pid)
                    win32api.TerminateProcess(handle, 1)
                    handle.Close()
                except pywintypes.error:
                    pass  # it ended by itself
            time.sleep(0.1)

    def _write_state(self, **state: Any) -> None:
        try:
            _state_path(self.name).write_text(json.dumps({"supervisor_pid": os.getpid(), **state}), encoding="utf-8")
        except OSError as exc:
            self.log.warning("Could not write the state file: %s", exc)


def main(argv: list[str]) -> int:
    name = argv[0]
    definition = read_definition(name)
    if definition is None:
        return 1
    stop_event = win32event.CreateEvent(None, True, False, _event_name(name))
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        return 0  # already running
    log_dir = Path(definition["log_dir"])
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_dir / "service.log", maxBytes=1024 * 1024, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log = logging.getLogger("bswat.service")
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    try:
        _Supervisor(name, definition, stop_event, log).run()
    except Exception:
        log.exception("The supervisor failed.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
