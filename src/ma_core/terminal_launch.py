"""F29: open an Agent session in the operating system's own terminal.

Commands are built here from stored identifiers only, never from request text: every identifier must match a
strict pattern and each command is an argv list. The caller decides whether launching is allowed at all (the browser
and the session must both be on the Broker's machine); otherwise the command is only shown for copying.
"""

from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from ma_core.messages import tr

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

# Interactive resume per executor type; the executor adapters use the same session ids. DeepSeek Harness has none: it
# ships no terminal mode that goes on with a session.
_RESUME = {
    "claude_code": lambda sid: ["claude", "--resume", sid],
    "codex": lambda sid: ["codex", "resume", sid],
    "agy": lambda sid: ["agy", "--conversation", sid],
}


class TerminalUnavailable(Exception):
    """No way to open a terminal here; the reason is shown next to the command."""


def brain_attach_argv(short_id: str) -> list[str]:
    _require_id(short_id)
    return ["claude", "attach", short_id]


def executor_resume_argv(executor_type: str, session_id: str) -> list[str]:
    builder = _RESUME.get(executor_type)
    if builder is None:
        raise ValueError(tr("terminal.no_resume", type=executor_type))
    _require_id(session_id)
    return builder(session_id)


def _require_id(value: str) -> None:
    if not SESSION_ID_RE.match(value or ""):
        raise ValueError("Session id has an unexpected format")


def display_command(argv: list[str], cwd: str | None = None, *, windows: bool = False) -> str:
    """The line to copy, for the shell of the machine the session is on: PowerShell on Windows, POSIX elsewhere."""
    if windows:
        return f"cd {_powershell_quote(cwd)}; {' '.join(argv)}" if cwd else " ".join(argv)
    command = shlex.join(argv)
    return f"cd {shlex.quote(cwd)} && {command}" if cwd else command


def terminal_argv(argv: list[str], cwd: str | None, env: dict[str, str] | None = None) -> list[str]:
    """The launcher argv for this machine, or TerminalUnavailable with the reason."""
    env = os.environ if env is None else env
    # Keep the window open after the session ends, and use a login shell so ~/.local/bin is on PATH.
    script = display_command(argv, cwd) + "; exec bash -l"
    distro = env.get("WSL_DISTRO_NAME")
    if distro:
        wt = shutil.which("wt.exe", path=env.get("PATH"))
        if not wt:
            raise TerminalUnavailable(tr("terminal.no_wt"))
        return [wt, "wsl.exe", "-d", distro, "--", "bash", "-lc", script]
    system = platform.system()
    if system == "Windows":
        return _windows_terminal_argv(argv, cwd, env)
    if system == "Darwin":
        apple = 'tell application "Terminal" to do script ' + _applescript_string(script)
        return ["osascript", "-e", apple, "-e", 'tell application "Terminal" to activate']
    if system == "Linux":
        if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
            raise TerminalUnavailable(tr("terminal.no_display"))
        for name, prefix in (
            ("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]), ("konsole", ["-e"]), ("xterm", ["-e"]),
        ):
            found = shutil.which(name, path=env.get("PATH"))
            if found:
                return [found, *prefix, "bash", "-lc", script]
        raise TerminalUnavailable(tr("terminal.none"))
    raise TerminalUnavailable(tr("terminal.unsupported", system=system))


def _powershell_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _windows_terminal_argv(argv: list[str], cwd: str | None, env: Any) -> list[str]:
    # Through PowerShell, so that a CLI installed as a .cmd or .ps1 file starts too; the policy that blocks .ps1 files
    # by default is lifted for this window only.
    shell = [shutil.which("powershell.exe", path=env.get("PATH")) or "powershell.exe", "-NoLogo", "-NoExit",
             "-ExecutionPolicy", "Bypass", "-Command"]
    command = "& " + " ".join(_powershell_quote(part) for part in argv)
    wt = shutil.which("wt.exe", path=env.get("PATH"))
    if wt:  # it reads `;` as the end of its own command, also inside quotes
        return [wt, *(["-d", cwd.replace(";", "\\;")] if cwd else []), *shell, command]
    return [*shell, f"Set-Location -LiteralPath {_powershell_quote(cwd)}; {command}" if cwd else command]


def _applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def launch(argv: list[str], *, popen: Callable[..., Any] = subprocess.Popen) -> None:
    """Start the terminal detached: it outlives the request and never blocks the server."""
    if os.name == "nt":
        from ma_core.windows_service import popen_detached

        popen_detached(argv, creationflags=subprocess.CREATE_NEW_CONSOLE, stdin=None, stdout=None, stderr=None,
                       cwd=str(Path.home()))
        return
    popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, cwd=str(Path.home()),
    )
