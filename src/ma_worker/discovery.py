"""Host CLI / SDK auto-discovery and environment diagnostics for zero-config Worker onboarding."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any

from ma_core.instruction_files import INSTRUCTIONS_CLEANUP_CAPABILITY
from ma_core.messages import english, msg
from ma_core.permission_levels import PERMISSION_CAPABILITY
from ma_core.skills import SKILLS_CAPABILITY
from ma_core.version import build_id, package_version
from ma_worker import private_node
from ma_worker.claude_provider import provider_env, provider_models
from ma_worker.win_job import spawn_managed_process

logger = logging.getLogger(__name__)


_MODEL_CACHE: dict[tuple[str, str], tuple[float, list[str]]] = {}
_MODEL_CACHE_TTL_SEC = 600.0
_CLI_VERSION_CACHE: dict[str, tuple[float, tuple[int, ...] | None, str]] = {}
_CLI_DISCOVERY_TIMEOUT_SEC = 3.0
_SIGNED_IN_TTL_SEC = 120.0
_SIGNED_IN: dict[tuple[str, str], tuple[float, tuple[int, ...] | None]] = {}  # CLI and path to when, and its login file then

FALLBACK_MODELS: dict[str, list[str]] = {
    "codex": [],
    "agy": [],
    "claude": [],
    "cursor": [],
}


def _discover_codex_models_from_cache() -> list[str]:
    """Read live account models from Codex CLI's `$CODEX_HOME/models_cache.json` (or `~/.codex/models_cache.json`)."""
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    cache_path = codex_home / "models_cache.json"
    models: list[str] = []
    if cache_path.is_file():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            items = raw.get("models", raw) if isinstance(raw, dict) else raw
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    vis = str(item.get("visibility") or "list").lower()
                    if vis == "hide":
                        continue
                    slug = str(item.get("slug") or item.get("id") or item.get("name") or "").strip()
                    if slug and slug not in models:
                        models.append(slug)
        except Exception:
            # The Worker can continue discovery without cached Codex models.
            logger.debug("Could not read cached Codex models", exc_info=True)
    return models


async def _discover_codex_models_from_app_server(command: list[str]) -> list[str] | None:
    """Read the visible model IDs over Codex's stdio JSON-RPC transport."""
    managed = None
    try:
        async with asyncio.timeout(_CLI_DISCOVERY_TIMEOUT_SEC):
            managed = await spawn_managed_process(
                command, cwd=Path.cwd(), stdin_pipe=True, stderr=subprocess.DEVNULL,
            )
            proc = managed.proc
            assert proc.stdin is not None and proc.stdout is not None

            async def send(message: dict[str, Any]) -> None:
                proc.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
                await proc.stdin.drain()

            async def request(request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
                await send({"id": request_id, "method": method, "params": params})
                while line := await proc.stdout.readline():
                    message = json.loads(line)
                    if not isinstance(message, dict) or message.get("id") != request_id or "method" in message:
                        continue
                    result = message.get("result")
                    if "error" in message or not isinstance(result, dict):
                        break
                    return result
                raise ValueError(f"Codex app-server did not return a result for {method}")

            await request(0, "initialize", {"clientInfo": {"name": "brainswat", "version": package_version() or "unknown"}})
            await send({"method": "initialized"})
            models: dict[str, None] = {}
            request_id = 1
            params = {}
            while True:
                result = await request(request_id, "model/list", params)
                if not isinstance(result.get("data"), list):
                    raise ValueError("Invalid Codex model/list result")
                for item in result["data"]:
                    if isinstance(item, dict) and not item.get("hidden"):
                        model_id = item.get("id")
                        if isinstance(model_id, str) and model_id.strip():
                            models[model_id.strip()] = None
                cursor = result.get("nextCursor")
                if not cursor:
                    return list(models)
                params = {"cursor": cursor}
                request_id += 1
    except (OSError, TimeoutError, ValueError):
        logger.debug("Could not discover models from Codex app-server", exc_info=True)
        return None
    finally:
        if managed is not None:
            # Drain the pipes while stopping the server, including any native child of a CLI launcher.
            await asyncio.gather(
                managed.terminate_tree(), asyncio.wait_for(managed.proc.communicate(), timeout=2.0),
                return_exceptions=True,
            )


def _parse_claude_model_aliases(help_text: str) -> list[str]:
    option = re.search(r"(?m)^[ \t]*--model[ \t]+<[^>]+>[ \t]+(.+(?:\n[ \t]+[^\s-].*)*)", help_text)
    if not option:
        return []
    aliases = re.search(r"\balias\b[^()]*\(e\.g\.,?\s+([^()]+)\)", option[1], re.IGNORECASE)
    if not aliases:
        return []
    models = []
    for raw in re.split(r",\s*(?:or\s+)?|\s+or\s+", aliases[1]):
        model = re.fullmatch(r"""(['"`]?)([a-zA-Z0-9][a-zA-Z0-9._-]*)\1""", raw.strip())
        if not model:
            return []
        models.append(model[2])
    return list(dict.fromkeys(models))


def _cached_cli_models(cache_key: tuple[str, str]) -> list[str] | None:
    cached = _MODEL_CACHE.get(cache_key)
    if cached and monotonic() - cached[0] < _MODEL_CACHE_TTL_SEC:
        return list(cached[1])
    return None


def _remember_models(cache_key: tuple[str, str], models: list[str]) -> list[str]:
    """Keep what was read; when nothing could be read, the list read before stays."""
    models = models or _MODEL_CACHE.get(cache_key, (0.0, []))[1]
    _MODEL_CACHE[cache_key] = (monotonic(), models)
    return list(models)


def expire_cli_models(executor_type: str) -> None:
    """The next question for this CLI's models asks the CLI again instead of the cache."""
    for key, (_, models) in list(_MODEL_CACHE.items()):
        if key[0] == executor_type.removesuffix("_code"):
            _MODEL_CACHE[key] = (float("-inf"), models)


async def discover_codex_cli_models(binary: str = "") -> list[str]:
    cache_key = ("codex", binary)
    cached = _cached_cli_models(cache_key)
    if cached is not None:
        return cached
    exe = shutil.which(binary or "codex")
    reported = await _discover_codex_models_from_app_server([exe, "app-server"]) if exe else None
    models = _discover_codex_models_from_cache() if reported is None else reported
    return _remember_models(cache_key, models)


def discover_cli_models(executor_type: str, binary: str = "") -> list[str]:
    """Discover real available models from local CLI / cache (cached 10 min, never returns stale guesses)."""
    etype = (executor_type or "").strip().lower()
    bin_name = (binary or "").strip()
    if etype == "codex":
        return _discover_codex_models_from_cache()
    cache_key = (etype, bin_name)
    provider = provider_env() if etype == "claude" else {}
    if provider.get("ANTHROPIC_BASE_URL"):  # another provider: its models, read again after a switch
        cache_key = (etype, bin_name + "\0" + hashlib.sha256(json.dumps(provider, sort_keys=True).encode()).hexdigest())
    cached = _cached_cli_models(cache_key)
    if cached is not None:
        return cached

    models: list[str] = []
    if etype == "agy":
        exe = shutil.which(bin_name or "agy")
        if exe:
            try:
                proc = subprocess.run([exe, "models"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=12.0, check=False)
                if proc.returncode == 0:
                    for raw_line in proc.stdout.splitlines():
                        line = raw_line.strip()
                        if not line or line.lower().startswith(("fetching", "available", "name", "---")):
                            continue
                        model_id = line.split()[0].strip()
                        if model_id and len(model_id) <= 80 and model_id not in models:
                            models.append(model_id)
            except Exception:
                # The Worker can continue discovery without the AGY model list.
                logger.debug("Could not discover AGY models", exc_info=True)
    elif etype == "claude":
        models = provider_models(provider)
        exe = shutil.which(bin_name or "claude")
        if exe and not models:
            try:
                proc = subprocess.run(
                    [exe, "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=_CLI_DISCOVERY_TIMEOUT_SEC, check=False,
                )
                if proc.returncode == 0:
                    models = _parse_claude_model_aliases(proc.stdout)
                    if models and "haiku" not in models:  # an alias too, but the help only names examples
                        models.append("haiku")
            except (OSError, subprocess.TimeoutExpired):
                logger.debug("Could not discover Claude Code model aliases", exc_info=True)
    elif etype == "custom":
        low = bin_name.lower()
        if "cursor" in low or low == "agent":
            exe = shutil.which(bin_name) or shutil.which("cursor-agent") or shutil.which("agent")
            if exe:
                try:
                    proc = subprocess.run([exe, "models"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=12.0, check=False)
                    if proc.returncode == 0:
                        for raw_line in proc.stdout.splitlines():
                            line = raw_line.strip().lstrip("*-• ").strip()
                            if not line or line.lower().startswith(("available", "loading", "tip", "models")):
                                continue
                            model_id = line.split()[0].strip()
                            if model_id and len(model_id) <= 80 and model_id not in models:
                                models.append(model_id)
                except Exception:
                    # The Worker can continue discovery without the Cursor model list.
                    logger.debug("Could not discover Cursor models", exc_info=True)

    return _remember_models(cache_key, models)


def _probe_version(
    binary_path: str, args: list[str] | None = None, *, require_success: bool = False,
) -> str | None:
    try:
        res = subprocess.run(
            [binary_path, *(args or ["--version"])],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,  # WorkBuddy's build without Node, a 187 MB file, takes about 2 seconds
            check=False,
        )
        if require_success and res.returncode != 0:
            return None
        out = (res.stdout or res.stderr or "").strip()
        if not out:
            return None
        return out.splitlines()[0][:120]
    except Exception:
        return None


def _file_mark(path: str) -> tuple[int, ...] | None:
    """Changes when a program is updated in place or the link to it leads to another version."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _remembered_version(binary_path: str) -> str:
    now, mark = monotonic(), _file_mark(binary_path)
    cached = _CLI_VERSION_CACHE.get(binary_path)
    if cached and now - cached[0] < _MODEL_CACHE_TTL_SEC and cached[1] == mark:
        return cached[2]
    version = _probe_version(binary_path, require_success=True) or ""
    _CLI_VERSION_CACHE[binary_path] = (now, mark, version)
    return version


def discover_cli_version(binary_path: str) -> str:
    return _remembered_version(binary_path)[:40] if binary_path else ""


def _tool_version(binary_path: str) -> str | None:
    """What a found program says of its version. Each registration, every 20 seconds, asks for that of every agent CLI on
    the computer: starting them all each time cost more than everything else an idle Worker does."""
    return _remembered_version(binary_path) or _probe_version(binary_path)


# DeepSeek Harness's `engines.node`. An older Node runs its launcher without a word and ends with exit code 0.
DSH_NODE_RANGE = "^24.22.3 || >=26.13.1"
# The names of its two logins: an API key, and a sign-in on its web page.
DSH_KEY, DSH_ACCOUNT = "DEEPSEEK_API_KEY", "deepseek-account-platform/default"


def find_program(name: str) -> str | None:
    """Where a program is: `shutil.which`, and an agent that BrainSwat installed with its own Node.js is found as well.

    The computer's own copy comes first, as long as it can work."""
    own, ours = shutil.which(name), private_node.launcher(name)
    if not own or not ours:
        return own or ours
    if name == "dsh":
        return own if _launcher_mentions(own, "@deepseek-ai") and not dsh_node_problem(own) else ours
    from ma_worker import workbuddy

    return own if _launcher_mentions(own, "@tencent-ai") and not workbuddy.problem(own) else ours


def node_range(wanted: str) -> list[tuple[bool, list[int]]]:
    """A range as npm writes it, as (whether later main versions count too, the lowest one); empty when it is unreadable."""
    ranges = [(">" in part, [int(n) for n in re.findall(r"\d+", part)[:3]]) for part in wanted.split("||")]
    return ranges if all(low for _, low in ranges) else []


def node_fits(ranges: list[tuple[bool, list[int]]], have: list[int]) -> bool:
    return not ranges or any(have >= low and (open_ended or have[0] == low[0]) for open_ended, low in ranges)


def node_problem(agent: str, wanted: str, program: str | None) -> dict[str, Any] | None:
    """Why `agent` cannot run on the Node.js it gets, as a `msg()`: BrainSwat's own where it was installed with that, else
    the one in PATH. None when it can, or when its range is unreadable. `program` is None before it is installed."""
    ranges = node_range(wanted)
    number = private_node.version() if private_node.is_ours(program) else None
    node = shutil.which("node")
    found = "v" + ".".join(map(str, number)) if number else discover_cli_version(node) if node else ""
    have = [int(n) for n in re.findall(r"\d+", found)[:3]]
    if not ranges or (found or node) and (not have or node_fits(ranges, have)):
        return None
    words = ", or ".join(
        ".".join(map(str, low)) + (" or later" if open_ended else f" or a later {low[0]}") for open_ended, low in ranges
    )
    by_hand = "" if private_node.can_fetch() else "_by_hand"
    if not found:
        return msg(f"node.missing{by_hand}", agent=agent, wanted=words)
    return msg(f"node.old{by_hand}", agent=agent, wanted=words, found=found)


def dsh_node_range(dsh_path: str | None) -> str:
    """What the DeepSeek Harness at this path asks for; what the last one we know asks for when there is none."""
    if dsh_path:  # npm links the launcher to `lib/bin.js`; on Windows a file beside `node_modules` calls it
        for package in (
            private_node.package_folder("@deepseek-ai/dsh") if private_node.is_ours(dsh_path) else None,
            Path(os.path.realpath(dsh_path)).parents[1], Path(dsh_path).parent / "node_modules/@deepseek-ai/dsh",
        ):
            try:
                manifest = json.loads((package / "package.json").read_text(encoding="utf-8")) if package else {}
                if manifest["name"] == "@deepseek-ai/dsh":
                    return str(manifest["engines"]["node"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return DSH_NODE_RANGE


def dsh_node_problem(dsh_path: str | None = None) -> dict[str, Any] | None:
    """Why DeepSeek Harness cannot run on the Node.js it gets, as a `msg()`; None when it can."""
    dsh_path = dsh_path or find_program("dsh")
    return node_problem("DeepSeek Harness", dsh_node_range(dsh_path), dsh_path)


def dsh_logins() -> set[str]:
    """The names of the logins DeepSeek Harness finds on this computer. Their values are not kept."""
    home = Path(os.environ.get("DSH_HOME", "").strip() or "~/.dsh").expanduser()
    names = {DSH_KEY} if os.environ.get(DSH_KEY, "").strip() else set()
    try:  # its own store, a fixed layout: `refs:` and `records:`, each with one two-space indented name per login
        names.update(re.findall(r"^  ([\w./-]+):", (home / ".credentials.yaml").read_text(encoding="utf-8"), re.MULTILINE))
    except (OSError, UnicodeDecodeError):
        pass
    try:
        if re.search(rf"^\s*(?:export\s+)?{DSH_KEY}\s*=\s*\S", (home / ".env").read_text(encoding="utf-8"), re.MULTILINE):
            names.add(DSH_KEY)
    except (OSError, UnicodeDecodeError):
        pass
    # Names with a slash are its own records. Only one of them is a sign-in: opening its web page already leaves some, and
    # `deepseek-account-platform/device` stays after a sign-out.
    return {name for name in names if "/" not in name or name == DSH_ACCOUNT}


def dsh_login_mark() -> str:
    """Changes when one of the logins of `dsh_logins` does, so that a refused one is seen to be replaced."""
    home = Path(os.environ.get("DSH_HOME", "").strip() or "~/.dsh").expanduser()
    kept = []
    for name in (".credentials.yaml", ".env"):
        try:
            text = (home / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for entry in re.split(r"^(?=  [\w./-]+:)", text, flags=re.MULTILINE) if name != ".env" else [text]:
            key = entry.strip().split(":")[0]
            if name == ".env" or "/" not in key or key == DSH_ACCOUNT:
                kept.append(entry)
    return hashlib.sha256("\0".join(kept).encode()).hexdigest()


def _host_os_name() -> str:
    sys_name = platform.system().lower()
    if sys_name.startswith("win"):
        return "windows"
    if sys_name == "darwin":
        return "macos"
    return "linux"


_WINDOWS_PROGRAM_EXTENSIONS = (".com", ".exe", ".bat", ".cmd")
_UNREPORTABLE_PROGRAM_NAME = re.compile(r"[/\\:\x00-\x1f\x7f\ud800-\udfff]")
_VERIFICATION_PROGRAMS_MAX_NAMES = 16384
# Workers with different interpreter directories still share most of PATH.
_VERIFICATION_PROGRAMS_MAX_AGE_SEC = 600.0
_VERIFICATION_DIRECTORY_CACHE: dict[
    tuple[str, bool, tuple[str, ...]], tuple[int, float, frozenset[str] | None]
] = {}
_VERIFICATION_DIRECTORY_CACHE_LOCK = Lock()


def _verification_env_value(env: dict[str, str], key: str, default: str = "") -> str:
    if os.name == "nt":
        return next((value for name, value in env.items() if name.upper() == key), default)
    return env.get(key, default)


def verification_path_entries(env: dict[str, str]) -> list[Path]:
    value = _verification_env_value(env, "PATH", os.defpath)
    entries = value.split(os.pathsep)
    if os.name == "nt":
        entries = [entry.strip('"') for entry in entries]
        entries = [entry for entry in entries if entry]
    return [Path(entry) for entry in entries]


def _verification_extensions(env: dict[str, str]) -> tuple[str, ...]:
    value = _verification_env_value(env, "PATHEXT") or ";".join(_WINDOWS_PROGRAM_EXTENSIONS)
    return tuple(ext.lower() for ext in value.split(";") if ext)


def _is_verification_program(path: Path) -> bool:
    try:
        mode = path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISREG(mode) and (os.name == "nt" or os.access(path, os.X_OK))


def resolve_verification_program(
    program: str, *, env: dict[str, str], cwd: Path | None,
) -> Path | None:
    """Resolve with the child environment, including on Windows where CreateProcess uses the parent's PATH."""
    windows = os.name == "nt"
    names = [program]
    if windows:
        extensions = _verification_extensions(env)
        if not program.lower().endswith(extensions + _WINDOWS_PROGRAM_EXTENSIONS):
            names = [program + ext for ext in extensions]
    explicit = bool(os.path.dirname(program))
    directories = [Path(".")] if explicit else verification_path_entries(env)
    for directory in directories:
        for name in names:
            candidate = directory / name
            if not candidate.is_absolute():
                if cwd is None:
                    continue
                candidate = cwd / candidate
                if not candidate.is_absolute():
                    continue
            try:
                if _is_verification_program(candidate):
                    return candidate
            except OSError:
                continue  # A later PATH entry may be accessible.
    return None


def clear_verification_programs_cache() -> None:
    """Discard cached PATH directory scans, including between tests that simulate filesystem changes."""
    with _VERIFICATION_DIRECTORY_CACHE_LOCK:
        _VERIFICATION_DIRECTORY_CACHE.clear()


def _scan_verification_directory(
    directory: Path, windows: bool, extensions: tuple[str, ...],
) -> frozenset[str] | None:
    executable_suffixes = extensions + _WINDOWS_PROGRAM_EXTENSIONS
    names = set()
    with os.scandir(directory) as entries:
        for entry in entries:
            name = entry.name.lower() if windows else entry.name
            if windows and not name.endswith(executable_suffixes):
                continue
            if not _is_verification_program(directory / entry.name):
                continue
            if len(name) > 255 or not name.strip() or _UNREPORTABLE_PROGRAM_NAME.search(name):
                return None
            names.add(name)
            for suffix in extensions:
                if name.endswith(suffix):
                    alias = name[:-len(suffix)]
                    if alias.strip() and alias not in (".", "..") and not alias.endswith(executable_suffixes):
                        names.add(alias)
            if len(names) > _VERIFICATION_PROGRAMS_MAX_NAMES:
                return None
    return frozenset(names)


def _verification_directory_programs(
    directory: Path, windows: bool, extensions: tuple[str, ...],
) -> frozenset[str] | None:
    key = (str(directory), windows, extensions)
    # Hold the lock through a miss so simultaneous registrations share the same scan.
    with _VERIFICATION_DIRECTORY_CACHE_LOCK:
        try:
            info = directory.stat()
            now = monotonic()
            cached = _VERIFICATION_DIRECTORY_CACHE.get(key)
            if (
                cached is not None
                and cached[0] == info.st_mtime_ns
                and now - cached[1] < _VERIFICATION_PROGRAMS_MAX_AGE_SEC
                and stat.S_ISDIR(info.st_mode)
            ):
                return cached[2]
            programs = _scan_verification_directory(directory, windows, extensions)
        except (FileNotFoundError, NotADirectoryError):
            programs = frozenset()
        except (OSError, ValueError):
            programs = None
        else:
            _VERIFICATION_DIRECTORY_CACHE[key] = (info.st_mtime_ns, now, programs)
            return programs
        _VERIFICATION_DIRECTORY_CACHE.pop(key, None)
        return programs


def discover_verification_programs(env: dict[str, str]) -> list[str] | None:
    """Return a complete, bounded snapshot of names on the verification PATH, when knowable."""
    directories = verification_path_entries(env)
    if any(not directory.is_absolute() for directory in directories):
        return None  # These entries depend on the future verification cwd.

    windows = os.name == "nt"
    extensions = _verification_extensions(env) if windows else ()
    names = set()
    try:
        if sys.executable and _is_verification_program(Path(sys.executable)):
            names.add("python")
    except OSError:
        return None
    for directory in dict.fromkeys(directories):
        programs = _verification_directory_programs(directory, windows, extensions)
        if programs is None:
            return None
        names.update(programs)
        if len(names) > _VERIFICATION_PROGRAMS_MAX_NAMES:
            return None
    return sorted(names)


def verification_programs_digest(programs: list[str]) -> str:
    """Order-independent digest of a verification_programs snapshot, sent on heartbeats instead of the list (B82)."""
    body = "\n".join(sorted(set(programs))).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()


# B82: Worker features the Broker may rely on. `verification.direct_exec`: verification commands run as argument
# lists without a shell, and a command that needs one declares `shell: true` (batch 29). `worker.self_upgrade`: the
# Worker handles the `upgrade_worker` diagnostic (F58); older Workers must be upgraded by hand once.
# `worker.upgrade_when_idle`: an upgrade asked for while work is in flight waits for the Worker to be idle (B126).
# `node.baseline_sync`: `sync_from_node` takes `merge` and `plain` (B136: merge a diverged repository, snapshot a
# plain folder). `brain.instructions_cleanup`: the `remove_instructions` diagnostic. `brain.code_copy`: a managed Brain
# turn starts with a copy of its projects' integration commits. `brain.turn_stop`: it ends a running planner turn when
# the operator stops it (F86). `brain.turn_files`: a planner turn gets the files the operator added (F84).
WORKER_CAPABILITIES: tuple[str, ...] = (
    "verification.direct_exec", "worker.self_upgrade", "project.prepare_commands", "worker.upgrade_when_idle",
    "node.baseline_sync", "brain.review_fetch", "brain.code_copy", "brain.turn_stop", "brain.turn_files", "task.model_choice",
    SKILLS_CAPABILITY, INSTRUCTIONS_CLEANUP_CAPABILITY, PERMISSION_CAPABILITY,
)


def worker_identity() -> dict[str, Any]:
    """Version, build and capabilities this Worker reports on registration and every heartbeat (B82)."""
    return {
        "worker_version": package_version(),
        "worker_build": build_id(),
        "worker_capabilities": list(WORKER_CAPABILITIES),
    }


_LOGIN_COMMANDS = {
    "codex": ("codex login", "login", "status"),
    "claude_code": ("claude auth login", "auth", "status"),
    "agy": ("agy login", "login", "--status"),
    # These two have no command for the state: `dsh_logins` and `workbuddy.sign_in` read it from their files.
    "dsh": ("dsh web",),  # it signs in on its own web page
    "codebuddy": ("codebuddy",),  # on its own first screen
}


def login_command(cli: str, path: str | None) -> str:
    """What a person types to sign in. An agent with BrainSwat's own Node.js is not on their PATH: it needs its whole path."""
    command = _LOGIN_COMMANDS[cli][0]
    if not path or not private_node.is_ours(path):
        return command
    call = "& " if os.name == "nt" and " " in path else ""  # PowerShell takes a quoted path for a text otherwise
    return call + " ".join((private_node.quoted(path), *command.split()[1:]))


def _not_found(cli: str, node: dict[str, Any] | None) -> str:
    """The detail of an agent that is not installed. Whether it can be, and what comes along, is said before anyone tries."""
    if node is None or (not node["key"].endswith("_by_hand") and private_node.version()):  # it came with another agent
        return f"Not found in PATH (`{cli}`)"
    return english(node if node["key"].endswith("_by_hand") else msg("node.comes_along"))


def _codex_has_own_provider() -> bool:
    """Whether Codex's configuration names a provider that needs no OpenAI sign-in, as CC Switch or a provider's guide
    sets it up. `codex login status` does not look at it."""
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
        provider = config["model_providers"][config["model_provider"]]
        key = provider.get("env_key")
        return not provider.get("requires_openai_auth") and (not key or bool(os.environ.get(key, "").strip()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _login_state(cli: str, path: str | None) -> str:
    if not path:
        return "unknown"
    if cli == "dsh":
        return "logged_in" if dsh_logins() else "logged_out"
    if cli == "codebuddy":
        from ma_worker import workbuddy

        return "logged_in" if workbuddy.sign_in() else "logged_out"
    try:
        proc = subprocess.run(
            [path, *_LOGIN_COMMANDS[cli][1:]], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=_CLI_DISCOVERY_TIMEOUT_SEC, check=False,
        )
        if cli == "codex":
            from ma_worker.adapters.codex_adapter import parse_codex_login_status

            output = proc.stdout + "\n" + proc.stderr
            if "not logged in" in output.casefold():
                return "logged_in" if _codex_has_own_provider() else "logged_out"
            if proc.returncode == 0 and parse_codex_login_status(output) in ("subscription", "api"):
                return "logged_in"
        elif cli == "claude_code":
            status = json.loads(proc.stdout)
            if isinstance(status, dict) and isinstance(status.get("loggedIn"), bool):
                return "logged_in" if status["loggedIn"] else "logged_out"
        elif cli == "agy":
            # Older versions can reject --status with exit 1.
            output = (proc.stdout + "\n" + proc.stderr).casefold()
            if "unknown flag" in output or "unknown option" in output:
                return "unknown"
            if proc.returncode == 1 and ("not logged in" in output or "not signed in" in output):
                return "logged_out"
            if proc.returncode == 0:
                return "logged_in"
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return "unknown"


def _login_file_mark(cli: str) -> tuple[int, ...] | None:
    """Changes when the CLI's own sign-in does, where it is kept in a file. Only the file's date and size are read."""
    if cli == "codex":
        return _file_mark(str(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"))
    if cli == "claude_code":
        return _file_mark(str(Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / ".credentials.json"))
    return None


def _reported_login_state(cli: str, path: str | None) -> str:
    """The sign-in state for a registration, every 20 seconds. Asking starts the CLI, so "signed in" is kept for two
    minutes, or until its file changes; any other answer is asked for again each time, so that signing in shows at once."""
    if not path or cli not in ("codex", "claude_code", "agy"):  # the others are read from a file anyway
        return _login_state(cli, path)
    now, mark = monotonic(), _login_file_mark(cli)
    kept = _SIGNED_IN.get((cli, path))
    if kept and now - kept[0] < _SIGNED_IN_TTL_SEC and kept[1] == mark:
        return "logged_in"
    state = _login_state(cli, path)
    if state == "logged_in":
        _SIGNED_IN[(cli, path)] = (now, mark)
    else:
        _SIGNED_IN.pop((cli, path), None)
    return state


# ACP agents found by their launcher (F43). `binaries` in order of preference; a name in `distinct` is trusted as is,
# any other counts only when the launcher's resolved path or contents mention `marker`.
_ACP_AGENTS: tuple[dict[str, Any], ...] = (
    # Cursor's Agent CLI (its docs: `agent acp`). The installer links `cursor-agent` and `agent` to the same program;
    # `agent` is a common name, so it counts only when it resolves into Cursor's install. B51: never `cursor`, the
    # editor's launcher.
    {"name": "Cursor Agent CLI (ACP)", "binaries": ("cursor-agent", "agent"), "distinct": ("cursor-agent",),
     "marker": "cursor-agent", "args": ("acp",), "agent_id": "local-cursor-1"},
    # Grok Build (xai-org/grok-build, user guide "agent mode"). The community grok-cli installs a `grok` too; the
    # official program is built from the `xai-grok-pager` crate. No `--always-approve`: permission requests come to
    # the Worker, which answers them from the task scope.
    {"name": "Grok Build (ACP)", "binaries": ("grok",), "distinct": (), "marker": "xai-grok",
     "args": ("agent", "stdio"), "agent_id": "local-grok-1"},
)
_LAUNCHER_SCAN_LIMIT = 256 * 1024 * 1024
# Discovery runs with every registration: a program is read again only when it changed.
_launcher_marks: dict[tuple[str, str, int, int], bool] = {}


def _launcher_mentions(path: str, marker: str) -> bool:
    """Whether a launcher's resolved path, or the program or shim itself, names `marker` (read, never run)."""
    try:
        real = os.path.realpath(path)
        if marker.lower() in real.lower():
            return True
        st = os.stat(real)
        key = (real, marker, st.st_size, st.st_mtime_ns)
        if key not in _launcher_marks:
            if len(_launcher_marks) > 64:
                _launcher_marks.clear()
            _launcher_marks[key] = _file_mentions(real, marker.lower().encode())
        return _launcher_marks[key]
    except OSError:
        return False


def _file_mentions(path: str, needle: bytes) -> bool:
    tail = b""
    with open(path, "rb") as launcher:
        for _ in range(_LAUNCHER_SCAN_LIMIT // (1 << 20)):
            chunk = launcher.read(1 << 20)
            if not chunk:
                return False
            if needle in (tail + chunk).lower():
                return True
            tail = chunk[-len(needle):]
    return False


def _workbuddy_tool() -> dict[str, Any]:
    """WorkBuddy's command line, CodeBuddy Code. The desktop app alone brings a copy that cannot take tasks."""
    from ma_worker import workbuddy
    from ma_worker.cli_install import cli_support

    path = find_program(workbuddy.CLI)
    ours = bool(path) and _launcher_mentions(path, "@tencent-ai")
    if ours or (path and workbuddy.desktop_copy(path)):
        problem = workbuddy.problem(path)
        detail = english(problem) if problem else f"Found at {path}"
    elif workbuddy.desktop_app():
        problem, detail = True, english(msg("workbuddy.desktop_only"))
    else:
        problem = True
        detail = f"{path} is not {workbuddy.NAME}" if path else _not_found(workbuddy.CLI, workbuddy.node_problem())
    return {
        "name": workbuddy.NAME,
        "executor_type": "acp",
        "adapter_mode": "cli_exec",
        "binary": workbuddy.CLI,
        "binary_path": path if ours else None,
        "version": _tool_version(path) if ours and not problem else None,
        "available": not problem,
        "recommended_agent_id": "local-codebuddy-1",
        "command_template": None,
        "command": [workbuddy.CLI, "--acp"],
        "detail": detail,
        "login_command": login_command(workbuddy.CLI, path),
        "login_state": _login_state(workbuddy.CLI, path if ours else None),
        **cli_support(workbuddy.CLI),
    }


def discover_host_tools(*, include_mock: bool | None = None) -> list[dict[str, Any]]:
    """Scan local machine for available agent CLIs / SDKs so Studio UI can enable them with one click."""
    from ma_worker.cli_install import cli_support

    if include_mock is None:
        include_mock = os.environ.get("MA_DISABLE_MOCK", "").strip() != "1"
    tools: list[dict[str, Any]] = []
    if include_mock:
        tools.append(
            {
                "name": "Mock Smoke Executor",
                "executor_type": "mock",
                "adapter_mode": "mock",
                "binary": "builtin",
                "binary_path": "builtin",
                "version": "1.0",
                "available": True,
                "recommended_agent_id": "local-mock-1",
                "command_template": None,
                "detail": "Built-in deterministic executor for workflow smoke testing.",
            }
        )

    # Codex CLI
    codex_path = shutil.which("codex")
    tools.append(
        {
            "name": "Codex CLI",
            "executor_type": "codex",
            "adapter_mode": "cli_exec",
            "binary": "codex",
            "binary_path": codex_path,
            "version": _tool_version(codex_path) if codex_path else None,
            "available": bool(codex_path),
            "recommended_agent_id": "local-codex-1",
            "command_template": None,
            "detail": f"Found at {codex_path}" if codex_path else "Not found in PATH (`codex`)",
        }
    )

    # AGY CLI / SDK
    try:
        has_agy_sdk = importlib.util.find_spec("google.antigravity") is not None
    except ModuleNotFoundError:
        has_agy_sdk = False
    agy_path = shutil.which("agy")
    tools.append(
        {
            "name": "AGY CLI / SDK",
            "executor_type": "agy",
            "adapter_mode": "python_sdk" if has_agy_sdk else "cli_exec",
            "binary": "agy",
            "binary_path": agy_path,
            "version": _tool_version(agy_path) if agy_path else ("sdk" if has_agy_sdk else None),
            "available": bool(has_agy_sdk or agy_path),
            "recommended_agent_id": "local-agy-1",
            "command_template": None,
            "detail": (
                "google-antigravity SDK available"
                if has_agy_sdk
                else (f"Found at {agy_path}" if agy_path else "Neither google-antigravity SDK nor `agy` CLI found")
            ),
        }
    )

    claude_path = shutil.which("claude")
    tools.append(
        {
            "name": "Claude Code CLI",
            "executor_type": "claude_code",
            "adapter_mode": "cli_exec",
            "binary": "claude",
            "binary_path": claude_path,
            "version": _tool_version(claude_path) if claude_path else None,
            "available": bool(claude_path),
            "recommended_agent_id": "local-claude-1",
            "command_template": None,
            "detail": f"Found at {claude_path}" if claude_path else "Not found in PATH (`claude`)",
        }
    )

    # `dsh` is also an older distributed shell: only the launcher of the npm package counts. Its recommended ID is not
    # `local-dsh-1`, which an agent added through ACP before 0.6.0 may have.
    dsh_path = find_program("dsh")
    dsh_found = bool(dsh_path) and _launcher_mentions(dsh_path, "@deepseek-ai")
    dsh_problem = dsh_node_problem(dsh_path) if dsh_found else None
    tools.append(
        {
            "name": "DeepSeek Harness",
            "executor_type": "dsh",
            "adapter_mode": "cli_exec",
            "binary": "dsh",
            "binary_path": dsh_path if dsh_found else None,
            "version": _tool_version(dsh_path) if dsh_found else None,
            "available": dsh_found and dsh_problem is None,
            "recommended_agent_id": "local-deepseek-1",
            "command_template": None,
            "detail": (
                english(dsh_problem) if dsh_problem else f"Found at {dsh_path}" if dsh_found
                else f"{dsh_path} is not DeepSeek Harness" if dsh_path else _not_found("dsh", dsh_node_problem(None))
            ),
        }
    )

    for tool in tools:
        cli = tool["executor_type"]
        if cli in _LOGIN_COMMANDS:
            tool.update(cli_support(cli))
            tool["login_command"] = login_command(cli, tool["binary_path"])
            tool["login_state"] = _reported_login_state(cli, tool["binary_path"])

    # ACP agents (F43): OpenCode is verified. Others are added by hand with their launch command.
    opencode_path = shutil.which("opencode")
    tools.append(
        {
            "name": "OpenCode (ACP)",
            "executor_type": "acp",
            "adapter_mode": "cli_exec",
            "binary": "opencode",
            "binary_path": opencode_path,
            "version": _tool_version(opencode_path) if opencode_path else None,
            "available": bool(opencode_path),
            "recommended_agent_id": "local-opencode-1",
            "command_template": None,
            "command": ["opencode", "acp"],
            "detail": f"Found at {opencode_path}" if opencode_path else "Not found in PATH (`opencode`)",
        }
    )
    tools.append(_workbuddy_tool())
    # Other ACP agents with an ACP mode in their own docs, not yet run end to end here. Several share a binary name
    # with an unrelated program, so each counts only when its launcher shows where it came from (`marker`), and none
    # is run to read a version: an unknown option may start a UI or a session.
    for spec in _ACP_AGENTS:
        found_path, found_bin = None, spec["binaries"][0]
        for name in spec["binaries"]:
            found_path = shutil.which(name)
            if found_path:
                found_bin = name
                break
        trusted = bool(found_path) and (
            (found_bin in spec["distinct"]) or _launcher_mentions(found_path, spec["marker"])
        )
        tools.append(
            {
                "name": spec["name"],
                "executor_type": "acp",
                "adapter_mode": "cli_exec",
                "binary": found_bin,
                "binary_path": found_path if trusted else None,
                "version": None,
                "available": trusted,
                "recommended_agent_id": spec["agent_id"],
                "command_template": None,
                "command": [found_bin, *spec["args"]],
                "detail": (
                    f"Found at {found_path}" if trusted
                    else f"{found_path} is not {spec['name'].removesuffix(' (ACP)')}" if found_path
                    else f"Not found in PATH (`{' / '.join(spec['binaries'])}`)"
                ),
            }
        )

    # Generic custom CLIs (Aider). Cursor's Agent CLI is an ACP agent above.
    custom_specs = [
        ("Aider CLI", ["aider"], "local-aider-1", "aider --yes --message-file {prompt_file}"),
    ]
    for label, binaries, rec_id, tpl in custom_specs:
        # Custom templates run through the system shell; `$(cat …)` needs a POSIX shell, not cmd.exe.
        posix_only = "$(" in tpl and sys.platform == "win32"
        found = None
        chosen_bin = binaries[0]
        for b in binaries:
            p = shutil.which(b)
            if p:
                found = p
                chosen_bin = b
                break
        rendered_tpl = tpl.replace("{binary}", chosen_bin)
        tools.append(
            {
                "name": label,
                "executor_type": "custom",
                "adapter_mode": "cli_exec",
                "binary": chosen_bin,
                "binary_path": found,
                "version": _tool_version(found) if found else None,
                "available": bool(found) and not posix_only,
                "recommended_agent_id": rec_id,
                "command_template": rendered_tpl,
                "detail": (
                    f"Found at {found}, but its command template needs a POSIX shell; configure it by hand on Windows"
                    if found and posix_only
                    else f"Found at {found}" if found else f"Not found in PATH (`{' / '.join(binaries)}`)"
                ),
            }
        )

    return tools


def _rewrite_in_place(path: Path) -> None:
    with open(path, "r+", encoding="utf-8") as existing:
        existing.write("two")
        existing.truncate()


def _replace_over(source: Path, existing: Path) -> None:
    os.replace(source, existing)


def probe_rewrite(directory: Path) -> tuple[bool, str]:
    """B164: whether a file that already exists in `directory` can be changed, in both ways tools change files.

    Creating a file is not enough. On some shared or mounted paths a new file can be written while an existing one
    cannot be rewritten or replaced, and then an executor's first edit of a checked-out file fails. Returns
    (ok, what failed and why). Touches only its own probe directory and removes it.
    """
    probe_dir = directory / f".ma_rewrite_probe-{os.getpid()}"
    step = "create a file"
    try:
        probe_dir.mkdir(parents=True, exist_ok=True)
        target = probe_dir / "existing.txt"
        target.write_text("one", encoding="utf-8")
        step = "rewrite an existing file in place"
        _rewrite_in_place(target)
        if target.read_text(encoding="utf-8") != "two":
            return False, f"Could not {step} in {directory}: the file kept its old content"
        step = "replace an existing file"
        replacement = probe_dir / "replacement.txt"
        replacement.write_text("three", encoding="utf-8")
        _replace_over(replacement, target)
        if target.read_text(encoding="utf-8") != "three":
            return False, f"Could not {step} in {directory}: the file kept its old content"
        step = "delete a file"
        target.unlink()
        return True, str(directory)
    except OSError as exc:
        return False, f"Could not {step} in {directory}: {exc}"
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


def probe_host_environment(local_root: Path, worktrees_dir: Path | None = None) -> dict[str, Any]:
    """Check OS, git, python, disk space, local_root writability and worktree rewriting for UI diagnostics."""
    git_path = shutil.which("git")
    git_ver = _probe_version(git_path) if git_path else None
    local_root_writable = False
    disk_free_mb: int | None = None
    error_detail = ""
    try:
        local_root.mkdir(parents=True, exist_ok=True)
        probe_file = local_root / ".ma_write_probe"
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink(missing_ok=True)
        local_root_writable = True
        usage = shutil.disk_usage(local_root)
        disk_free_mb = int(usage.free // (1024 * 1024))
    except OSError as exc:
        error_detail = str(exc)
    # B164: where task worktrees are checked out; an executor's work is changing files that already exist there.
    rewrite_ok, rewrite_detail = probe_rewrite(worktrees_dir or local_root / "wt")

    return {
        "host_os": _host_os_name(),
        "hostname": platform.node(),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "git_available": bool(git_path),
        "git_version": git_ver,
        "local_root": str(local_root),
        "local_root_writable": local_root_writable,
        "disk_free_mb": disk_free_mb,
        "error_detail": error_detail,
        "worktree_rewrite": rewrite_ok,
        "worktree_rewrite_detail": rewrite_detail,
    }
