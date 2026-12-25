"""WorkBuddy (Tencent) as an executor: what is special about its command line, CodeBuddy Code (`codebuddy --acp`).

It is an ACP agent and runs through `adapters/acp_adapter.py`. This module holds what that protocol does not say: whether
the program found is the one that serves ACP, whether somebody is signed in, and what a refusal means for the operator.
Measured with `@tencent-ai/codebuddy-code` 2.191.6 on Linux; the Windows and macOS paths come from its own code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from ma_core.instruction_files import cli_name
from ma_core.messages import msg
from ma_core.permission_levels import EDIT, READ
from ma_worker import private_node
from ma_worker.adapters.base import ENV_MCP_NAME, UNCONFINED_GAPS, ExecutionInvocation, is_read_only

NAME = "WorkBuddy"
CLI = "codebuddy"
PACKAGE = "@tencent-ai/codebuddy-code"
DOCS = "https://www.workbuddy.ai/docs/cli/installation"
NODE_RANGE = ">=18.20.8"  # its launcher refuses an older one; the package names none
# A task leaves nothing for later: no notes about the project in the user's own directory (its memory asks the model to
# write them, and each would be refused as a write outside the task), no work that goes on after the answer, and no new
# version while others run. The operator updates it with the button.
RUN_ENV = {
    "CODEBUDDY_DISABLE_AUTO_MEMORY": "1", "CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS": "1", "DISABLE_AUTOUPDATER": "1",
}
# What its permission requests name instead of an ACP kind.
TOOL_KINDS = {
    "Write": "edit", "Edit": "edit", "MultiEdit": "edit", "NotebookEdit": "edit", "Bash": "execute",
    "PowerShell": "execute", "Monitor": "execute", "WebFetch": "fetch", "WebSearch": "fetch",
}
# Its rules for one run (`--settings`): it does not offer a denied tool to the model, and refuses it to a helper agent or
# through `DeferExecuteTool` as well. Its `--disallowedTools` has no effect over ACP. Name none of the tools it loads only
# on demand (`Monitor`): the whole turn ends with an internal error when the model calls such a denied one directly.
_WRITES, _FETCHES = ("Write", "Edit"), ("WebFetch", "WebSearch")
_COMMANDS = ("Bash", "PowerShell")
# At `read` it has these tools and no other (`--tools`): it has some twenty more, and those that make worktrees, teams or
# scheduled prompts run without a question where the user's settings allow them. The last two reach the Worker's own MCP
# server. An image search saves its pictures in the task's worktree, which is never merged for such a task.
_READ_TOOLS = (
    "Read", "Glob", "Grep", "ViewImage", "WebFetch", "WebSearch", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate",
    "ToolSearch", "DeferExecuteTool",
)
_KEYS = ("CODEBUDDY_API_KEY", "CODEBUDDY_AUTH_TOKEN")
_SIGN_IN_FILE = "Tencent-Cloud.coding-copilot"  # a server of one's own adds a suffix
_NO_CREDIT = re.compile(r"\bcredits? (?:are|is) used up\b|\bout of credits?\b|\binsufficient_quota\b", re.IGNORECASE)


def permission_gaps() -> dict[str, list[str]]:
    """`read` holds by its own rules (`run_args`), also where the user's settings allow more. That was measured on Linux
    only. A command may write or connect anywhere."""
    return {**UNCONFINED_GAPS, READ: []} if sys.platform == "linux" else UNCONFINED_GAPS


def is_workbuddy(command: list[str]) -> bool:
    return bool(command) and cli_name(command[0]) == CLI


def run_args(invocation: ExecutionInvocation) -> list[str]:
    """What its command line gets for one run: the limits of the task's level, in force beside the user's own settings."""
    denied: tuple[str, ...] = ()
    if invocation.permission_level == READ:
        denied = (*_WRITES, *_COMMANDS)
    elif is_read_only(invocation):
        denied = _WRITES
    elif invocation.permission_level == EDIT:
        denied = _FETCHES
    if not denied:
        return []
    path = invocation.artifact_dir / "workbuddy-settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"permissions": {"deny": list(denied)}}, indent=1) + "\n", encoding="utf-8")
    args = ["--settings", str(path.resolve())]
    if is_read_only(invocation) or invocation.permission_level == READ:
        # A server the user's settings allow is used without a question. The Worker's own comes with the session and stays.
        args.append("--strict-mcp-config")
    return [*args, "--tools", ",".join(_READ_TOOLS)] if invocation.permission_level == READ else args


def foreign_tool(name: str) -> bool:
    """Whether a tool is of an MCP server the user set up for themselves, not the Worker's own."""
    return name.startswith("mcp__") and not name.startswith(f"mcp__{ENV_MCP_NAME}__")


def desktop_copy(path: str) -> bool:
    """Whether this is the copy inside the desktop app. That build ends with exit code 0 when asked to serve ACP."""
    return "app.asar.unpacked" in os.path.realpath(path)


def desktop_app() -> Path | None:
    """Where the WorkBuddy desktop app is installed, if it is."""
    if sys.platform == "win32":
        roots = [os.environ.get(name) for name in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)")]
        places = [
            base / name for index, root in enumerate(roots) if root
            for base in [Path(root) / "Programs" if index == 0 else Path(root)] for name in ("WorkBuddy", "WorkBuddyAI")
        ]
    elif sys.platform == "darwin":
        places = [
            base / name for base in (Path("/Applications"), Path.home() / "Applications")
            for name in ("WorkBuddy.app", "WorkBuddy AI.app")
        ]
    else:
        places = []
    return next((place for place in places if place.is_dir()), None)


def from_npm(path: str) -> bool:
    """npm links the launcher into the package; on Windows a script beside `node_modules` calls it."""
    return (
        private_node.is_ours(path) or "node_modules" in os.path.realpath(path)
        or Path(path).suffix.lower() in (".cmd", ".ps1")
    )


def node_problem(path: str | None = None) -> dict[str, Any] | None:
    """Why the npm package cannot run on the Node.js it gets, as a `msg()`. The vendor's own build brings its program along."""
    from ma_worker import discovery

    return None if path and not from_npm(path) else discovery.node_problem(NAME, NODE_RANGE, path)


def problem(path: str) -> dict[str, Any] | None:
    """Why the `codebuddy` at `path` cannot take tasks, as a `msg()`; None when it can."""
    return msg("workbuddy.desktop_only") if desktop_copy(path) else node_problem(path)


def _data_dir() -> Path:
    home = Path.home()
    if sys.platform == "win32":
        base = home / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = home / ".local" / "share"
    return base / "CodeBuddyExtension" / "Data" / "Public" / "auth"


def _keys() -> list[str]:
    """The API keys set for it, in the environment or in the user's settings."""
    home = Path(os.environ.get("CODEBUDDY_CONFIG_DIR", "").strip() or "~/.codebuddy").expanduser()
    try:
        settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = None
    settings = settings if isinstance(settings, dict) else {}
    env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    found = [*(os.environ.get(key) for key in _KEYS), settings.get("apiKeyHelper"), *(env.get(key) for key in _KEYS)]
    return [value for one in found if (value := str(one or "").strip())]


def _accounts() -> list[Path]:
    """The files of the accounts that are signed in."""
    try:
        files = list(_data_dir().glob(f"{_SIGN_IN_FILE}*.info"))
    except OSError:
        return []
    # Signing out renames the file to a dated copy (its name goes on with a dot) or leaves a marker beside it.
    return [
        file for file in files
        if not file.name.startswith(f"{_SIGN_IN_FILE}.2") and not file.with_name(f"{file.name}.logged-out").exists()
    ]


def sign_in() -> str:
    """How somebody is signed in on this computer: "key", "account", or "" for nobody. No value is kept."""
    return "key" if _keys() else "account" if _accounts() else ""


def sign_in_mark() -> str:
    """Changes when a key or the sign-in does, so that a refused one is seen to be replaced. The account's file is not
    opened: the CLI writes it anew at each sign-in."""
    kept = _keys()
    for file in sorted(_accounts()):
        with suppress(OSError):
            stat = file.stat()
            kept.append(f"{file.name} {stat.st_size} {stat.st_mtime_ns}")
    return hashlib.sha256("\0".join(kept).encode()).hexdigest()


def failure_for(code: Any, data: Any, text: str) -> tuple[str, dict[str, Any]] | None:
    """What a refused request means, as (category of the environment failure, `msg()`); None when it is something else.

    `data` is the error's own: `statusCode` of the model service, `category` ("auth", "quota", ...) and its message.
    """
    data = data if isinstance(data, dict) else {}
    category, status = str(data.get("category") or ""), data.get("statusCode")
    if code == -32000 or category == "auth" or status == 401:
        return "login", msg("workbuddy.login")
    if code == -32003 or category == "quota" or status == 402 or _NO_CREDIT.search(text):
        return "executor_config", msg("workbuddy.credit")
    return None
