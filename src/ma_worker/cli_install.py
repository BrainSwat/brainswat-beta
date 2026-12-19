"""Operator-requested CLI maintenance. Only fixed vendor commands cross the process boundary."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ma_worker.discovery import _CLI_VERSION_CACHE, discover_cli_version
from ma_worker.win_job import NO_WINDOW


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    docs: str
    requires: tuple[str, ...] = ()


_CODEX_DOCS = "https://learn.chatgpt.com/docs/codex/cli.md"
_CODEX_NPM = Command(("npm", "install", "-g", "@openai/codex"), _CODEX_DOCS, ("node",))
_CLAUDE_INSTALL = "https://code.claude.com/docs/en/overview"
_AGY_INSTALL = "https://antigravity.google/docs/cli/getting-started"
_INSTALL_DOCS = {"claude_code": _CLAUDE_INSTALL, "agy": _AGY_INSTALL, "codex": _CODEX_DOCS}
_CLAUDE_UPDATE = Command(("claude", "update"), "https://code.claude.com/docs/en/cli-reference")
_AGY_UPDATE = Command(("agy", "update"), "https://antigravity.google/docs/cli/reference/")
_PS = ("powershell", "-NoProfile", "-NonInteractive", "-Command")
_UNIX = {
    "claude_code": Command(("bash", "-o", "pipefail", "-c", "curl -fsSL https://claude.ai/install.sh | bash"),
                           _CLAUDE_INSTALL, ("curl",)),
    "agy": Command(("bash", "-o", "pipefail", "-c", "curl -fsSL https://antigravity.google/cli/install.sh | bash"),
                   _AGY_INSTALL, ("curl",)),
    # The vendor's own installer brings its program along; the npm package needs Node.js first (B146).
    "codex": Command(("bash", "-o", "pipefail", "-c",
                      "curl -fsSL https://chatgpt.com/codex/install.sh | CODEX_NON_INTERACTIVE=1 sh"),
                     _CODEX_DOCS, ("curl",)),
}
_WINDOWS = {
    "claude_code": Command((*_PS, "$ErrorActionPreference='Stop'; irm https://claude.ai/install.ps1 | iex"), _CLAUDE_INSTALL),
    "agy": Command((*_PS, "$ErrorActionPreference='Stop'; irm https://antigravity.google/cli/install.ps1 | iex"), _AGY_INSTALL),
    "codex": Command((*_PS, "$ErrorActionPreference='Stop'; $env:CODEX_NON_INTERACTIVE='1'; "
                            "irm https://chatgpt.com/codex/install.ps1 | iex"), _CODEX_DOCS),
}
_UPDATE = {"claude_code": _CLAUDE_UPDATE, "agy": _AGY_UPDATE}
# Codex's documentation updates it by running its installer again.
COMMANDS = {
    "linux": {"install_cli": _UNIX, "update_cli": {**_UPDATE, "codex": _UNIX["codex"]}},
    "darwin": {"install_cli": _UNIX, "update_cli": {**_UPDATE, "codex": _UNIX["codex"]}},
    "windows": {"install_cli": _WINDOWS, "update_cli": {**_UPDATE, "codex": _WINDOWS["codex"]}},
}


def add_vendor_dirs_to_path() -> None:
    """Find CLIs where the vendors' installers put them.

    A running process never sees the PATH an installer writes for new terminals. The directories go last, so a
    program already found stays the one in use.
    """
    dirs = [Path.home() / ".local" / "bin"]
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        local = Path(os.environ["LOCALAPPDATA"])
        dirs += [local / "Programs" / "OpenAI" / "Codex" / "bin", local / "agy" / "bin"]
    entries = [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    known = {os.path.normcase(entry.rstrip("\\/")) for entry in entries}
    missing = [str(path) for path in dirs if os.path.normcase(path) not in known and path.is_dir()]
    if missing:
        os.environ["PATH"] = os.pathsep.join([*entries, *missing])


def _host_command(kind: str, cli: str) -> Command:
    # An empty argv preserves the vendor link even on an unsupported platform.
    table = COMMANDS.get(platform.system().lower(), {})
    if table and kind == "update_cli" and cli == "codex":
        path = shutil.which("codex")
        # npm's Windows launcher is a file beside node_modules; elsewhere it is a link into it.
        if path and ("node_modules" in os.path.realpath(path) or Path(path).suffix.lower() in (".cmd", ".ps1")):
            return _CODEX_NPM
        if path and "Caskroom" in os.path.realpath(path):  # Homebrew updates its own packages
            return Command((), _CODEX_DOCS)
    return table.get(kind, {}).get(cli) or Command((), _INSTALL_DOCS[cli])


def command_text(command: Command) -> str:
    """What the operator confirms: the script a shell is given, or the command itself."""
    if command.argv[:1] in (("bash",), ("powershell",)):
        return command.argv[-1]
    return " ".join(command.argv)


def cli_support(cli: str) -> dict[str, bool | str]:
    install = _host_command("install_cli", cli)
    update = _host_command("update_cli", cli)
    return {
        "install_supported": bool(install.argv),
        "update_supported": bool(update.argv),
        "install_command": command_text(install) if install.argv else "",
        "update_command": command_text(update) if update.argv else "",
        "docs_url": update.docs if install.argv and not update.argv else install.docs,
    }


def run_cli_install(kind: str, cli: str) -> tuple[bool, str, str]:
    """Return a verdict, summary and bounded output tail for the diagnostic."""
    if cli not in _INSTALL_DOCS or kind not in ("install_cli", "update_cli"):
        return False, "failed: invalid CLI or action", ""
    command = _host_command(kind, cli)
    if not command.argv:
        return False, f"unsupported: {command.docs}", ""
    add_vendor_dirs_to_path()
    executable, *args = command.argv
    program = shutil.which(executable)
    if not program:
        return False, f"missing_prerequisite: {executable} not on PATH", ""
    for name in command.requires:
        if not shutil.which(name):
            return False, f"missing_prerequisite: {name} not on PATH", ""

    binary = "claude" if cli == "claude_code" else cli
    before = shutil.which(binary)
    if before:
        _CLI_VERSION_CACHE.pop(before, None)
    old = discover_cli_version(before) if before else ""
    try:
        proc = subprocess.run(
            [program, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=900, check=False, creationflags=NO_WINDOW,
        )
        output = proc.stdout
        error = f"exit {proc.returncode}" if proc.returncode else ""
    except subprocess.TimeoutExpired as exc:
        output, error = exc.output or b"", "installer timed out"
    except OSError as exc:
        output, error = b"", str(exc)

    add_vendor_dirs_to_path()
    after = shutil.which(binary)
    for path in (before, after):
        if path:
            _CLI_VERSION_CACHE.pop(path, None)
    new = discover_cli_version(after) if after else ""
    tail = "\n".join(output.decode("utf-8", "replace").splitlines()[-40:])[-6000:]
    if error:
        return False, f"failed: {error}", tail
    if not after:
        return False, f"installed_not_on_path: restart Worker or add {binary} to PATH", tail
    if not new or (before and not old):
        return False, "failed: could not verify CLI version change", tail
    if not before:
        return True, f"installed: {new}", tail
    if old == new:
        return True, f"already_current: {new}", tail
    return True, f"updated: {old} -> {new}", tail
