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
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any

from ma_core.version import build_id, package_version
from ma_worker.win_job import spawn_managed_process

logger = logging.getLogger(__name__)


_MODEL_CACHE: dict[tuple[str, str], tuple[float, list[str]]] = {}
_MODEL_CACHE_TTL_SEC = 600.0
_CLI_VERSION_CACHE: dict[str, tuple[float, str]] = {}
_CLI_DISCOVERY_TIMEOUT_SEC = 3.0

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


async def discover_codex_cli_models(binary: str = "") -> list[str]:
    cache_key = ("codex", binary)
    cached = _cached_cli_models(cache_key)
    if cached is not None:
        return cached
    exe = shutil.which(binary or "codex")
    reported = await _discover_codex_models_from_app_server([exe, "app-server"]) if exe else None
    models = _discover_codex_models_from_cache() if reported is None else reported
    _MODEL_CACHE[cache_key] = (monotonic(), models)
    return list(models)


def discover_cli_models(executor_type: str, binary: str = "") -> list[str]:
    """Discover real available models from local CLI / cache (cached 10 min, never returns stale guesses)."""
    etype = (executor_type or "").strip().lower()
    bin_name = (binary or "").strip()
    if etype == "codex":
        return _discover_codex_models_from_cache()
    cache_key = (etype, bin_name)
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
        exe = shutil.which(bin_name or "claude")
        if exe:
            try:
                proc = subprocess.run(
                    [exe, "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=_CLI_DISCOVERY_TIMEOUT_SEC, check=False,
                )
                if proc.returncode == 0:
                    models = _parse_claude_model_aliases(proc.stdout)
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

    _MODEL_CACHE[cache_key] = (monotonic(), models)
    return list(models)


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
            timeout=2.0,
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


def discover_cli_version(binary_path: str) -> str:
    if not binary_path:
        return ""
    now = monotonic()
    cached = _CLI_VERSION_CACHE.get(binary_path)
    if cached and now - cached[0] < _MODEL_CACHE_TTL_SEC:
        return cached[1]
    version = (_probe_version(binary_path, require_success=True) or "")[:40]
    _CLI_VERSION_CACHE[binary_path] = (now, version)
    return version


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
# plain folder).
WORKER_CAPABILITIES: tuple[str, ...] = (
    "verification.direct_exec", "worker.self_upgrade", "project.prepare_commands", "worker.upgrade_when_idle",
    "node.baseline_sync", "brain.review_fetch",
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
}


def _login_state(cli: str, path: str | None) -> str:
    if not path:
        return "unknown"
    try:
        proc = subprocess.run(
            [path, *_LOGIN_COMMANDS[cli][1:]], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=_CLI_DISCOVERY_TIMEOUT_SEC, check=False,
        )
        if cli == "codex":
            from ma_worker.adapters.codex_adapter import parse_codex_login_status

            output = proc.stdout + "\n" + proc.stderr
            if "not logged in" in output.casefold():
                return "logged_out"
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
            "version": _probe_version(codex_path) if codex_path else None,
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
            "version": _probe_version(agy_path) if agy_path else ("sdk" if has_agy_sdk else None),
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
            "version": _probe_version(claude_path) if claude_path else None,
            "available": bool(claude_path),
            "recommended_agent_id": "local-claude-1",
            "command_template": None,
            "detail": f"Found at {claude_path}" if claude_path else "Not found in PATH (`claude`)",
        }
    )

    for tool in tools:
        cli = tool["executor_type"]
        if cli in _LOGIN_COMMANDS:
            tool.update(cli_support(cli))
            tool["login_command"] = _LOGIN_COMMANDS[cli][0]
            tool["login_state"] = _login_state(cli, tool["binary_path"])

    # ACP agents (F43): verified with OpenCode. Other ACP agents are added by hand with their launch command.
    opencode_path = shutil.which("opencode")
    tools.append(
        {
            "name": "OpenCode (ACP)",
            "executor_type": "acp",
            "adapter_mode": "cli_exec",
            "binary": "opencode",
            "binary_path": opencode_path,
            "version": _probe_version(opencode_path) if opencode_path else None,
            "available": bool(opencode_path),
            "recommended_agent_id": "local-opencode-1",
            "command_template": None,
            "command": ["opencode", "acp"],
            "detail": f"Found at {opencode_path}" if opencode_path else "Not found in PATH (`opencode`)",
        }
    )

    # Generic custom CLIs (Aider, Cursor Agent)
    custom_specs = [
        ("Aider CLI", ["aider"], "local-aider-1", "aider --yes --message-file {prompt_file}"),
        # B51: not `cursor`, which is the Cursor editor's launcher (cursor.CMD on Windows), not the Agent CLI.
        ("Cursor Agent CLI", ["cursor-agent", "agent"], "local-cursor-1", "{binary} -p --trust --force --output-format text \"$(cat '{prompt_file}')\""),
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
                "version": _probe_version(found) if found else None,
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


def probe_host_environment(local_root: Path) -> dict[str, Any]:
    """Check OS, git, python, disk space, and local_root writability for UI diagnostics."""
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
    }
