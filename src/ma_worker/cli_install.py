"""Operator-requested CLI maintenance. Only fixed vendor commands cross the process boundary."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ma_core.messages import english
from ma_worker import private_node, workbuddy
from ma_worker.discovery import (
    _CLI_VERSION_CACHE,
    discover_cli_version,
    dsh_node_problem,
    dsh_node_range,
    find_program,
    node_fits,
    node_range,
)
from ma_worker.win_job import NO_WINDOW


INSTALLER_TIMEOUT_SEC = 900  # with the download of Node.js before it, within the Broker's CLI_RESULT_TIMEOUT_SEC


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    docs: str
    requires: tuple[str, ...] = ()


_CODEX_DOCS = "https://learn.chatgpt.com/docs/codex/cli.md"
_CODEX_NPM = Command(("npm", "install", "-g", "@openai/codex"), _CODEX_DOCS, ("node",))
_CLAUDE_INSTALL = "https://code.claude.com/docs/en/overview"
_AGY_INSTALL = "https://antigravity.google/docs/cli/getting-started"
_DSH_DOCS = "https://github.com/deepseek-ai/deepseek-harness#run"
# DeepSeek Harness comes from npm only, and npm brings a newer version the same way.
_DSH_NPM = Command(("npm", "install", "-g", "@deepseek-ai/dsh"), _DSH_DOCS, ("node",))
# WorkBuddy's vendor also has an installer of its own (beta) and a Homebrew package; both update themselves.
_WORKBUDDY_NPM = Command(("npm", "install", "-g", workbuddy.PACKAGE), workbuddy.DOCS, ("node",))
# The agents that need a Node.js, and so may get BrainSwat's own (`private_node.py`), with the package they come in.
NPM_AGENTS = {"dsh": _DSH_NPM.argv[-1], workbuddy.CLI: workbuddy.PACKAGE}
_INSTALL_DOCS = {
    "claude_code": _CLAUDE_INSTALL, "agy": _AGY_INSTALL, "codex": _CODEX_DOCS, "dsh": _DSH_DOCS, "codebuddy": workbuddy.DOCS,
}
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
    "dsh": _DSH_NPM,
    "codebuddy": _WORKBUDDY_NPM,
}
_WINDOWS = {
    "claude_code": Command((*_PS, "$ErrorActionPreference='Stop'; irm https://claude.ai/install.ps1 | iex"), _CLAUDE_INSTALL),
    "agy": Command((*_PS, "$ErrorActionPreference='Stop'; irm https://antigravity.google/cli/install.ps1 | iex"), _AGY_INSTALL),
    "codex": Command((*_PS, "$ErrorActionPreference='Stop'; $env:CODEX_NON_INTERACTIVE='1'; "
                            "irm https://chatgpt.com/codex/install.ps1 | iex"), _CODEX_DOCS),
    "dsh": _DSH_NPM,
    "codebuddy": _WORKBUDDY_NPM,
}
_UPDATE = {"claude_code": _CLAUDE_UPDATE, "agy": _AGY_UPDATE, "dsh": _DSH_NPM, "codebuddy": _WORKBUDDY_NPM}
# Codex's documentation updates it by running its installer again.
COMMANDS = {
    "linux": {"install_cli": _UNIX, "update_cli": {**_UPDATE, "codex": _UNIX["codex"]}},
    "darwin": {"install_cli": _UNIX, "update_cli": {**_UPDATE, "codex": _UNIX["codex"]}},
    "windows": {"install_cli": _WINDOWS, "update_cli": {**_UPDATE, "codex": _WINDOWS["codex"]}},
}


class InstallSteps:
    """What an installation is doing now, for `WorkerDiagnostics._report_progress`. Written in the installer's thread."""

    def __init__(self) -> None:
        self.version = 0
        self._now: dict[str, Any] = {}

    def __call__(self, step: str, **numbers: int) -> None:
        now = {"step": step, **numbers}
        if now != self._now:
            self._now = now
            self.version += 1

    def live(self) -> dict[str, Any]:
        return {"install": self._now}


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


def _node_problem(cli: str, path: str | None) -> dict[str, Any] | None:
    return dsh_node_problem(path) if cli == "dsh" else workbuddy.node_problem()


def _own_node(cli: str) -> bool:
    """Whether `cli` is installed and updated with BrainSwat's own Node.js: it was before, or the computer has none for it."""
    if cli not in NPM_AGENTS or not private_node.can_fetch():
        return False
    path = find_program(cli)
    return private_node.is_ours(path) or bool(_node_problem(cli, path)) or not (path or shutil.which("npm"))


def _suits_all(number: private_node.Version) -> bool:
    """The one private copy serves every agent, whichever of them it is fetched for."""
    ranges = (dsh_node_range(private_node.launcher("dsh")), workbuddy.NODE_RANGE)
    return all(node_fits(node_range(wanted), list(number)) for wanted in ranges)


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
    if kind == "update_cli" and cli == workbuddy.CLI:
        path = find_program(cli)
        if path and not workbuddy.from_npm(path):
            return Command((), workbuddy.DOCS)
    if table and _own_node(cli):
        return Command((private_node.shown_command(NPM_AGENTS[cli]),), _INSTALL_DOCS[cli])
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


def _get_node(report: private_node.Report) -> str:
    """Have a private Node.js for the agents. Returns why there is none, for the summary."""
    try:
        private_node.ensure(_suits_all, report)
    except private_node.NodeUnavailable as exc:
        return (
            f"no_node: {exc.reason}: BrainSwat could not get Node.js. {exc}. Try again, or install Node.js from "
            "https://nodejs.org and restart BrainSwat."
        )
    return ""


def run_cli_install(
    kind: str, cli: str, report: private_node.Report = lambda step, **numbers: None,
) -> tuple[bool, str, str]:
    """Return a verdict, summary and bounded output tail for the diagnostic. `report` hears of each step as it begins:
    "node" (with `percent` and `mb`), "unpack" and "install"."""
    if cli not in _INSTALL_DOCS or kind not in ("install_cli", "update_cli"):
        return False, "failed: invalid CLI or action", ""
    add_vendor_dirs_to_path()
    if cli in NPM_AGENTS:  # the user may have just installed another Node.js
        _CLI_VERSION_CACHE.pop(shutil.which("node") or "", None)
    command = _host_command(kind, cli)
    if not command.argv:
        return False, f"unsupported: {command.docs}", ""
    binary = "claude" if cli == "claude_code" else cli
    own_node = _own_node(cli)
    if own_node:
        if failed := _get_node(report):
            return False, failed, ""
        argv, env = private_node.npm_install(NPM_AGENTS[cli])
    else:
        # npm installs them on any Node with a warning, and they do not run on an old one.
        if cli in NPM_AGENTS and (problem := _node_problem(cli, find_program(cli))):
            return False, f"missing_prerequisite: {english(problem)}", ""
        for name in (command.argv[0], *command.requires):
            if not shutil.which(name):
                return False, f"missing_prerequisite: {name} not on PATH", ""
        argv, env = [shutil.which(command.argv[0]) or "", *command.argv[1:]], None

    before = find_program(binary)
    if before:
        _CLI_VERSION_CACHE.pop(before, None)
    old = discover_cli_version(before) if before else ""
    report("install")
    try:
        proc = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
            timeout=INSTALLER_TIMEOUT_SEC, check=False, creationflags=NO_WINDOW,
        )
        output = proc.stdout
        error = f"exit {proc.returncode}" if proc.returncode else ""
    except subprocess.TimeoutExpired as exc:
        output, error = exc.output or b"", "installer timed out"
    except OSError as exc:
        output, error = b"", str(exc)

    add_vendor_dirs_to_path()
    if own_node:
        private_node.installed(cli, NPM_AGENTS[cli])
        if not error and not _suits_all(private_node.version() or (0, 0, 0)):  # the agent's new version asks for a later one
            if failed := _get_node(report):
                return False, failed, ""
    after = find_program(binary)
    for path in (before, after):
        if path:
            _CLI_VERSION_CACHE.pop(path, None)
    new = discover_cli_version(after) if after else ""
    tail = "\n".join(output.decode("utf-8", "replace").splitlines()[-40:])[-6000:]
    if error:
        return False, f"failed: {error}", tail
    if not after:
        return False, f"installed_not_on_path: restart Worker or add {binary} to PATH", tail
    if not new or (before == after and not old):
        return False, "failed: could not verify CLI version change", tail
    if before != after:  # there was none, or one that could not run on this computer's Node.js
        return True, f"installed: {new}", tail
    if old == new:
        return True, f"already_current: {new}", tail
    return True, f"updated: {old} -> {new}", tail
