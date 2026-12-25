"""Register the `ma-broker` MCP server in a Brain's CLI and prove that the registered command really works (F2, B1).

The registration carries everything the server needs to start outside the Worker process: an explicit PYTHONPATH
(harmless for an installed package, needed when running from a source checkout), the Broker URL, and, when the Broker issued one, a file reference to the Brain's
own token. The self-check launches exactly that command, with exactly that environment and working directory, and
completes an MCP handshake; importing the module inside the Worker (which happens to have PYTHONPATH set) proved
nothing.
"""

from __future__ import annotations

import ipaddress
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from ma_core.secret_files import open_secret_file, protect_secret_acl
from ma_worker.win_job import NO_WINDOW

SERVER_NAME = "ma-broker"
# Longer than the longest `await_events` wait.
CODEX_TOOL_TIMEOUT_SEC = 330
NO_PROXY = "127.0.0.1,localhost,100.64.0.0/10"
VALID_SCOPES = ("user", "project")
SUPPORTED_CLIS = ("claude", "codex", "agy", "cursor", "dsh")
# Tools a working Brain server must expose; checked after the handshake.
REQUIRED_TOOLS = ("get_project_snapshot", "submit_task_dag", "await_events")
BRAIN_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")


@dataclass
class ServerLaunch:
    """The exact command a CLI will run to start the Brain MCP server."""

    command: str
    args: list[str]
    env: dict[str, str]
    cwd: Path | None = None

    def display(self) -> str:
        env = " ".join(f"{k}={v}" for k, v in sorted(self.env.items()))
        argv = " ".join(_quote(a) for a in [self.command, *self.args])
        return f"{env} {argv}".strip()


@dataclass
class ProvisionResult:
    checks: list[dict[str, Any]] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    registered_command: str = ""
    config_location: str = ""

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c["passed"] for c in self.checks)

    def check(self, name: str, passed: bool, detail: str) -> bool:
        self.checks.append({"name": name, "passed": passed, "detail": detail[:300]})
        return passed


def _quote(value: str) -> str:
    return value if re.fullmatch(r"[\w@%+=:,./-]+", value) else json.dumps(value)


def ma_source_root() -> Path:
    """The directory that must be on PYTHONPATH for `python -m ma_brain.mcp_server` to import."""
    import ma_brain

    return Path(ma_brain.__file__).resolve().parents[1]


def store_brain_token(local_root: Path, brain_id: str, token: str) -> Path:
    """Keep the Brain's token in a private file and return its path; the registration refers to it, never inlines it."""
    if not BRAIN_ID_PATTERN.match(brain_id):
        raise ValueError(f"Invalid brain id: {brain_id!r}")
    secrets_dir = local_root / "brain_tokens"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    protect_secret_acl(secrets_dir, directory=True)
    path = secrets_dir / brain_id
    with open_secret_file(path, flags=os.O_TRUNC) as handle:
        handle.write(token)
    if os.name != "nt":
        os.chmod(path, 0o600)
    return path.resolve()


def protect_brain_tokens(local_root: Path) -> None:
    if os.name != "nt":
        return
    secrets_dir = local_root / "brain_tokens"
    if secrets_dir.is_dir():
        protect_secret_acl(secrets_dir, directory=True)
        for path in secrets_dir.glob("*"):
            if BRAIN_ID_PATTERN.fullmatch(path.name) and path.is_file():
                protect_secret_acl(path)


# The user name in the gateway address the compiled Brain block prints (`ma_studio.compiler`); the credential
# below answers for this name only.
GATEWAY_USER = "brain"


def install_gateway_credential(workdir: Path, gateway_url: str, token_file: Path) -> tuple[bool, str]:
    """Let `git fetch <scheme>://brain@<host>/git/<project>.git` in the Brain's working directory authenticate (B103).

    Writes a credential helper into that repository's own git config under `credential.<scheme>://brain@<host>`,
    so it answers only for the user name `brain` at the Broker's address: the machine's other helpers and any
    other user of that address (an operator pushing from the same checkout) are untouched. The helper reads the
    Brain's token file when git asks, so the token is in no command line, URL or config file, and that token only
    reads on the gateway. The empty first value keeps other helpers from storing the Brain token. The key has no
    path because git before 2.26 does not match one here.

    Returns (written, what happened) for the activation log. Nothing is written outside a git repository, and
    an entry that does not hand back the token when git asks is removed again.
    """
    scheme, sep, rest = gateway_url.partition("://")
    host = rest.split("/", 1)[0]
    if scheme not in ("http", "https") or not sep or not host or "@" in host:
        return False, f"no Git credential written: {gateway_url!r} is not an http(s) address"
    address = f"{scheme}://{GATEWAY_USER}@{host}"
    key = f"credential.{address}.helper"
    # Run by git through its own sh on every platform (Git for Windows ships one).
    helper = (
        "!f() { test \"$1\" = get && printf 'password=%s\\n' "
        f"\"$(cat {shlex.quote(token_file.as_posix())})\"; }}; f"
    )
    # A Worker's own git calls reset every helper (workspace_git); the Brain's shell does not, so neither does this.
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_CONFIG_PARAMETERS", "GIT_ASKPASS")}
    env["GIT_TERMINAL_PROMPT"] = "0"

    def git(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(workdir), *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False, timeout=30, input=stdin, env=env,
        )

    try:
        git_dir = git("rev-parse", "--absolute-git-dir")
        if git_dir.returncode != 0:
            return False, f"no Git credential written: {workdir} is not in a Git repository"
        config_file = Path(git_dir.stdout.strip()) / "config"
        git("config", "--local", "--unset-all", key)
        written = all(git("config", "--local", "--add", key, value).returncode == 0 for value in ("", helper))
        # An empty core.askPass keeps a failing helper from opening a password window.
        filled = git("-c", "core.askPass=", "credential", "fill", stdin=f"url={address}/\n\n") if written else None
        token = token_file.read_text(encoding="utf-8").rstrip("\r\n")  # as `$(cat ...)` hands it to git
        if filled is None or filled.returncode != 0 or f"password={token}" not in filled.stdout.splitlines():
            git("config", "--local", "--unset-all", key)
            return False, f"no Git credential kept in {config_file}: git could not read the token through the helper"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"no Git credential written: {type(exc).__name__}"
    return True, (
        f"wrote {key} (an empty value, then a helper that reads {token_file}) into {config_file}; it answers "
        f"only `git fetch {address}/git/<project>.git`"
    )


# Set for the activation handshake's MCP server; ma_brain.mcp_server then marks its requests as a probe.
PROBE_ENV = "MA_BRAIN_PROBE"


def build_launch(
    *, broker_url: str, token_file: Path | None = None, cwd: Path | None = None, python: str | None = None,
) -> ServerLaunch:
    args = ["-m", "ma_brain.mcp_server", "--broker-url", broker_url.rstrip("/"), "--transport", "stdio"]
    if token_file is not None:
        args += ["--brain-token-ref", f"file:{token_file}"]
    env = {"PYTHONPATH": str(ma_source_root()), "NO_PROXY": NO_PROXY}
    return ServerLaunch(command=python or sys.executable, args=args, env=env, cwd=cwd)


def _clean_environment(extra: dict[str, str]) -> dict[str, str]:
    """What a CLI started by the user would see: the user's environment without the Worker's own Python setup."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    env.update(extra)
    return env


def mcp_handshake(launch: ServerLaunch, *, call_tool: str | None = None, timeout_sec: float = 30.0) -> dict[str, Any]:
    """Start the server as the CLI would and run initialize -> tools/list (-> one tool call); return what happened."""
    try:
        proc = subprocess.Popen(
            [launch.command, *launch.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(launch.cwd) if launch.cwd else None,
            creationflags=NO_WINDOW,
            # The probe proves the Broker is reachable; it must not make the Brain look online (U30).
            env=_clean_environment({**launch.env, PROBE_ENV: "1"}),
        )
    except OSError as exc:
        return {"ok": False, "stage": "start", "error": str(exc)}

    lines: queue.Queue[str | None] = queue.Queue()
    stderr_tail = ""

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()

    def pump_stderr() -> None:
        nonlocal stderr_tail
        assert proc.stderr is not None
        # A full stderr pipe can block the server before it replies on stdout.
        with proc.stderr as stream:
            while chunk := stream.read(4096):
                stderr_tail = (stderr_tail + chunk)[-4096:]

    stderr_reader = threading.Thread(target=pump_stderr, daemon=True)
    stderr_reader.start()

    def stop_and_read_stderr() -> str:
        try:
            proc.kill()
        except OSError:
            pass
        stderr_reader.join(timeout=5)
        return stderr_tail.strip()[-400:]

    def send(message: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def receive(request_id: int) -> dict[str, Any]:
        while True:
            line = lines.get(timeout=timeout_sec)
            if line is None:
                raise EOFError("server exited")
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue  # stray output; a real CLI would choke on it too, but the handshake decides
            if message.get("id") == request_id:
                return message

    stage = "initialize"
    try:
        send({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "ma-provision-check", "version": "1"},
            },
        })
        init = receive(1)
        if "error" in init:
            return {"ok": False, "stage": stage, "error": json.dumps(init["error"])[:300]}
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        stage = "tools/list"
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = receive(2)
        tools = sorted(t.get("name", "") for t in (listed.get("result") or {}).get("tools") or [])
        result: dict[str, Any] = {
            "ok": True,
            "server": ((init.get("result") or {}).get("serverInfo") or {}).get("name", ""),
            "tools": tools,
        }
        if call_tool:
            stage = f"tools/call {call_tool}"
            send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": call_tool, "arguments": {}}})
            called = receive(3)
            outcome = called.get("result") or {}
            text = " ".join(c.get("text", "") for c in outcome.get("content") or [] if isinstance(c, dict))
            result["tool_call"] = {"name": call_tool, "ok": "error" not in called and not outcome.get("isError"), "text": text[:300]}
        return result
    except queue.Empty:
        return {
            "ok": False, "stage": stage, "error": f"no response within {timeout_sec:.0f}s",
            "stderr": stop_and_read_stderr(),
        }
    except (EOFError, BrokenPipeError, OSError) as exc:
        return {"ok": False, "stage": stage, "error": str(exc), "stderr": stop_and_read_stderr()}
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            proc.kill()


Runner = Callable[..., subprocess.CompletedProcess[str]]


def _run(cmd: list[str], *, cwd: Path | None = None, runner: Runner = subprocess.run) -> subprocess.CompletedProcess[str]:
    return runner(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False, cwd=str(cwd) if cwd else None)


def register_claude(launch: ServerLaunch, scope: str, result: ProvisionResult, *, runner: Runner = subprocess.run) -> bool:
    exe = shutil.which("claude")
    if not exe:
        return result.check("claude_mcp_add", False, "Binary 'claude' not found in PATH")
    # `add` refuses an existing name; replace it in the chosen scope only.
    _run([exe, "mcp", "remove", "--scope", scope, SERVER_NAME], cwd=launch.cwd, runner=runner)
    env_flags = [flag for k, v in sorted(launch.env.items()) for flag in ("-e", f"{k}={v}")]
    # `-e` is variadic in `claude mcp add`: the name must come before it, or it is read as one more KEY=value.
    cmd = [exe, "mcp", "add", "--scope", scope, "--transport", "stdio", SERVER_NAME, *env_flags, "--", launch.command, *launch.args]
    res = _run(cmd, cwd=launch.cwd, runner=runner)
    result.logs.append(f"[provision] claude mcp add --scope {scope} exit={res.returncode}: {(res.stdout + res.stderr).strip()[:300]}")
    result.config_location = f"claude ({scope} scope{f', {launch.cwd}' if scope == 'project' else ''})"
    return result.check(
        "claude_mcp_add", res.returncode == 0,
        f"Registered {SERVER_NAME} in Claude Code, {scope} scope" if res.returncode == 0 else (res.stderr or res.stdout).strip(),
    )


def _toml_string(value: str) -> str:
    return json.dumps(value)


def _strip_codex_server(text: str) -> str:
    pattern = rf"(?m)^\[mcp_servers\.{re.escape(SERVER_NAME)}(?:\.[^\]]+)?\][^\r\n]*\r?\n?(?:(?!\[)[^\r\n]*\r?\n?)*"
    return re.sub(pattern, "", text)


def upsert_codex_server(cfg_path: Path, launch: ServerLaunch) -> Path:
    """Write the server into a Codex config.toml (user: ~/.codex, project: <dir>/.codex), replacing an older entry."""
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
    cleaned = _strip_codex_server(existing).rstrip()
    lines = [
        f"[mcp_servers.{SERVER_NAME}]",
        f"command = {_toml_string(launch.command)}",
        f"args = {json.dumps(launch.args)}",
        f"tool_timeout_sec = {CODEX_TOOL_TIMEOUT_SEC}",
        "",
        f"[mcp_servers.{SERVER_NAME}.env]",
        *(f"{k} = {_toml_string(v)}" for k, v in sorted(launch.env.items())),
    ]
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text((cleaned + "\n\n" + "\n".join(lines)).lstrip() + "\n", encoding="utf-8")
    return cfg_path


def register_codex(launch: ServerLaunch, scope: str, result: ProvisionResult, *, home: Path | None = None) -> bool:
    if not shutil.which("codex"):
        return result.check("codex_mcp_add", False, "Binary 'codex' not found in PATH")
    base = (launch.cwd if scope == "project" and launch.cwd else (home or Path.home())) / ".codex"
    path = upsert_codex_server(base / "config.toml", launch)
    result.config_location = str(path)
    result.logs.append(f"[provision] codex: wrote [{'mcp_servers.' + SERVER_NAME}] into {path}")
    return result.check("codex_mcp_add", True, f"Registered {SERVER_NAME} in {path}")


def register_agy(launch: ServerLaunch, scope: str, result: ProvisionResult, *, runner: Runner = subprocess.run) -> bool:
    exe = shutil.which("agy")
    if not exe:
        return result.check("agy_mcp_add", False, "Binary 'agy' not found in PATH")
    env_flags = [flag for k, v in sorted(launch.env.items()) for flag in ("--env", f"{k}={v}")]
    res = _run([exe, "mcp", "add", *env_flags, SERVER_NAME, "--", launch.command, *launch.args], cwd=launch.cwd, runner=runner)
    result.logs.append(f"[provision] agy mcp add exit={res.returncode}: {(res.stdout + res.stderr).strip()[:300]}")
    result.config_location = "agy mcp"
    if scope == "project":
        result.logs.append("[provision] agy has no per-project MCP scope; registered for the user")
    return result.check(
        "agy_mcp_add", res.returncode == 0,
        f"Registered {SERVER_NAME} in agy" if res.returncode == 0 else (res.stderr or res.stdout).strip(),
    )


def register_cursor(launch: ServerLaunch, scope: str, result: ProvisionResult, *, home: Path | None = None) -> bool:
    base = launch.cwd if scope == "project" and launch.cwd else (home or Path.home())
    mcp_file = base / ".cursor" / "mcp.json"
    try:
        existing = json.loads(mcp_file.read_text(encoding="utf-8")) if mcp_file.is_file() else {}
    except (OSError, json.JSONDecodeError):
        existing = {}
    if not isinstance(existing, dict):
        existing = {}
    existing.setdefault("mcpServers", {})[SERVER_NAME] = {"command": launch.command, "args": launch.args, "env": launch.env}
    mcp_file.parent.mkdir(parents=True, exist_ok=True)
    mcp_file.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    result.config_location = str(mcp_file)
    result.logs.append(f"[provision] wrote {SERVER_NAME} into {mcp_file}")
    return result.check("cursor_mcp_config", True, f"Updated {mcp_file}")


def provision_brain(
    *,
    cli_type: str,
    broker_url: str,
    scope: str = "user",
    project_dir: str | None = None,
    brain_id: str | None = None,
    brain_token: str | None = None,
    gateway_url: str | None = None,
    local_root: Path,
    runner: Runner = subprocess.run,
    home: Path | None = None,
) -> ProvisionResult:
    result = ProvisionResult()
    cli_type = (cli_type or "").lower()
    if cli_type not in SUPPORTED_CLIS:
        result.check("cli_type", False, f"Unsupported Brain CLI: {cli_type or 'unknown'} (supported: {', '.join(SUPPORTED_CLIS)})")
        return result
    if scope not in VALID_SCOPES:
        result.check("scope", False, f"Scope must be one of {', '.join(VALID_SCOPES)}")
        return result
    cwd: Path | None = None
    if project_dir:
        cwd = Path(project_dir).expanduser()
        if not cwd.is_absolute() or not cwd.is_dir():
            result.check("project_dir", False, f"Brain working directory {project_dir!r} is not an existing absolute directory")
            return result
    elif scope == "project":
        result.check("project_dir", False, "Project scope needs the Brain's working directory")
        return result

    token_file = None
    if brain_token:
        try:
            token_file = store_brain_token(local_root, brain_id or "", brain_token)
        except (ValueError, OSError) as exc:
            result.check("brain_token", False, str(exc))
            return result
        result.check("brain_token", True, f"Brain '{brain_id}' token stored at {token_file}")
        if gateway_url:
            # Never fails activation: without it the Brain reviews from the task report, as its duties say.
            name = urlsplit(gateway_url).hostname or ""
            try:
                loopback = name == "localhost" or ipaddress.ip_address(name).is_loopback
            except ValueError:
                loopback = False  # a host name is not resolved: activation stays offline and deterministic
            if loopback:
                note = f"no Git credential written: {gateway_url} is this machine, review reads the repository path"
            elif cwd is None:
                note = (
                    "no Git credential written: activation named no Brain working directory, so this Brain "
                    f"cannot fetch from {gateway_url}"
                )
            else:
                note = install_gateway_credential(cwd, gateway_url, token_file)[1]
            result.logs.append(f"[provision] git: {note}")

    launch = build_launch(broker_url=broker_url, token_file=token_file, cwd=cwd)
    result.registered_command = launch.display()

    if cli_type == "claude":
        registered = register_claude(launch, scope, result, runner=runner)
    elif cli_type == "codex":
        registered = register_codex(launch, scope, result, home=home)
    elif cli_type == "agy":
        registered = register_agy(launch, scope, result, runner=runner)
    elif cli_type == "dsh":
        registered = result.check(
            "dsh_mcp_config", True,
            f"DeepSeek Harness gets the {SERVER_NAME} tools with each managed turn; its own configuration stays as it is, "
            "so a session you open yourself does not have them",
        )
    else:
        registered = register_cursor(launch, scope, result, home=home)
    if not registered:
        return result

    # Self-check: the registered command, its environment and directory, an MCP handshake, and one Broker round-trip.
    shake = mcp_handshake(launch, call_tool="list_projects")
    if not shake.get("ok"):
        detail = f"{shake.get('stage')}: {shake.get('error')}"
        if shake.get("stderr"):
            detail += f" | stderr: {shake['stderr']}"
        result.check("mcp_handshake", False, detail)
        return result
    missing = [t for t in REQUIRED_TOOLS if t not in shake["tools"]]
    result.check(
        "mcp_handshake", not missing,
        f"{shake.get('server') or SERVER_NAME} answered with {len(shake['tools'])} tools"
        + (f"; missing {', '.join(missing)}" if missing else ""),
    )
    call = shake.get("tool_call") or {}
    result.check(
        "broker_round_trip", bool(call.get("ok")),
        "list_projects reached the Broker" if call.get("ok") else f"list_projects failed: {call.get('text') or 'no result'}",
    )
    return result


def prepare_managed_claude_config(workdir: Path, *, local_root: Path, brain_id: str, broker_url: str) -> Path:
    """Supply the project MCP config for --strict-mcp-config, including user-scoped activations."""
    path = workdir / ".mcp.json"
    token_file = local_root / "brain_tokens" / brain_id
    if not token_file.is_file():
        return path  # A manually configured Brain can already have its own project MCP configuration.
    config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(config, dict) or not isinstance(config.setdefault("mcpServers", {}), dict):
        raise ValueError(f"Invalid Claude MCP configuration: {path}")
    launch = build_launch(broker_url=broker_url, token_file=token_file.resolve(), cwd=workdir)
    entry = {"type": "stdio", "command": launch.command, "args": launch.args, "env": launch.env}
    if config["mcpServers"].get(SERVER_NAME) != entry:
        config["mcpServers"][SERVER_NAME] = entry
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def always_loaded_claude_config(path: Path, *, local_root: Path, brain_id: str, broker_url: str) -> Path | None:
    """This Brain's server again, for one managed turn's own `--mcp-config` file after the project's: of two entries
    with one name Claude Code takes the later. `alwaysLoad` keeps its tools out of the CLI's tool search, so a turn does
    not spend a model request on looking them up. Not in the project's `.mcp.json`: other sessions there read that too."""
    launch = managed_launch(local_root=local_root, brain_id=brain_id, broker_url=broker_url)
    if launch is None:
        return None
    entry = {"type": "stdio", "command": launch.command, "args": launch.args, "env": launch.env, "alwaysLoad": True}
    path.write_text(json.dumps({"mcpServers": {SERVER_NAME: entry}}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def managed_launch(*, local_root: Path, brain_id: str, broker_url: str) -> ServerLaunch | None:
    """This Brain's server for one managed turn; None for a Brain that was not activated on this machine."""
    token_file = local_root / "brain_tokens" / brain_id
    return build_launch(broker_url=broker_url, token_file=token_file.resolve()) if token_file.is_file() else None


def managed_codex_overrides(*, local_root: Path, brain_id: str, broker_url: str) -> list[str]:
    """This Brain's server as `-c key=value` options (TOML values) for one `codex exec`; empty for a Brain set up by
    hand, which has no token file here and brings its own Codex configuration."""
    launch = managed_launch(local_root=local_root, brain_id=brain_id, broker_url=broker_url)
    if launch is None:
        return []

    def toml(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")

    env = "{" + ", ".join(f"{toml(k)} = {toml(v)}" for k, v in sorted(launch.env.items())) + "}"
    values = {
        "command": toml(launch.command), "args": toml(launch.args), "env": env,
        "tool_timeout_sec": str(CODEX_TOOL_TIMEOUT_SEC),
    }
    return [part for key, value in values.items() for part in ("-c", f"mcp_servers.{SERVER_NAME}.{key}={value}")]


# --- B178: a revoked Brain takes its registrations with it ------------------------------------------------------------


def _names_token(entry: Any, token_file: Path) -> bool:
    """Whether a CLI's `ma-broker` entry starts the server with this Brain's token. The entry is shared by name, so
    another Brain may have replaced it since; that one is left alone."""
    args = entry.get("args") if isinstance(entry, dict) else None
    refs = [arg[5:] for arg in args if isinstance(arg, str) and arg.startswith("file:")] if isinstance(args, list) else []
    return any(os.path.normcase(os.path.normpath(ref)) == os.path.normcase(os.path.normpath(token_file)) for ref in refs)


def _json_servers(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    document = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    servers = document.get("mcpServers") if isinstance(document, dict) else None
    return (document if isinstance(document, dict) else {}), (servers if isinstance(servers, dict) else {})


def _drop_from_json(path: Path, token_file: Path) -> bool:
    document, servers = _json_servers(path)
    if not _names_token(servers.get(SERVER_NAME), token_file):
        return False
    del servers[SERVER_NAME]
    if document == {"mcpServers": {}}:
        path.unlink()  # it held nothing else
    else:
        path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def _drop_from_codex(path: Path, token_file: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    config = tomllib.loads(text)
    servers = config.get("mcp_servers") or {}
    if not _names_token(servers.get(SERVER_NAME), token_file):
        return False
    del servers[SERVER_NAME]
    if not servers:
        config.pop("mcp_servers")
    kept = _strip_codex_server(text).strip()
    if tomllib.loads(kept) != config:
        raise ValueError(f"{path} is laid out in a way that cannot be edited safely")
    if kept:
        path.write_text(kept + "\n", encoding="utf-8")
    else:
        path.unlink()
    return True


def _drop_with_cli(cli: str, extra: list[str], config: Path, token_file: Path, *, runner: Runner) -> bool:
    """For a file the CLI itself keeps writing to: read it to see whose entry it is, let the CLI remove it."""
    if not _names_token(_json_servers(config)[1].get(SERVER_NAME), token_file):
        return False
    exe = shutil.which(cli)
    if not exe:
        raise ValueError(f"'{cli}' is not on PATH")
    res = _run([exe, "mcp", "remove", *extra, SERVER_NAME], runner=runner)
    if res.returncode != 0:
        raise ValueError((res.stderr or res.stdout).strip() or f"{cli} mcp remove exited with code {res.returncode}")
    return True


def _drop_gateway_credential(workdir: Path, token_file: Path) -> bool:
    """Undo `install_gateway_credential` in this directory's repository, if its helper reads this Brain's token."""
    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(workdir), "config", "--local", *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False, timeout=30,
        )

    keys = {
        line.split(" ", 1)[0]
        for line in git("--get-regexp", rf"^credential\..*{GATEWAY_USER}@.*\.helper$").stdout.splitlines()
        if token_file.as_posix() in line
    }
    for key in keys:
        if git("--unset-all", key).returncode != 0:
            raise ValueError(f"git could not remove {key} in {workdir}")
    return bool(keys)


def remove_brain_registration(
    *, brain_id: str, registrations: list[dict[str, Any]], local_root: Path,
    runner: Runner = subprocess.run, home: Path | None = None,
) -> ProvisionResult:
    """Undo what activating this Brain wrote on this machine: its `ma-broker` entry in the CLI's configuration, the
    Git credential in its working directory, and its token file. `registrations`: what each activation asked for
    (`cli_type`, `scope`, `project_dir`). Nothing that does not point at this Brain's token is touched."""
    result = ProvisionResult()
    if not BRAIN_ID_PATTERN.match(brain_id):
        result.check("brain_id", False, f"Invalid brain id: {brain_id!r}")
        return result
    token_file = (local_root / "brain_tokens" / brain_id).resolve()
    base = home or Path.home()
    claude_home = Path(os.environ["CLAUDE_CONFIG_DIR"]) if os.environ.get("CLAUDE_CONFIG_DIR") and home is None else base
    places: dict[tuple[str, str], tuple[str, Callable[[], bool]]] = {}
    for item in registrations:
        cli = str(item.get("cli_type") or "").lower()
        directory = Path(str(item["project_dir"])).expanduser() if item.get("project_dir") else None
        if directory is not None and not (directory.is_absolute() and directory.is_dir()):
            directory = None
        in_project = item.get("scope") == "project"
        for name in (cli,) if cli in SUPPORTED_CLIS else SUPPORTED_CLIS:
            # Bound per iteration: the calls run after the loop.
            if name == "agy":
                path = base / ".gemini" / "config" / "mcp_config.json"
                action = lambda path=path: _drop_with_cli("agy", [], path, token_file, runner=runner)
            elif name == "dsh":
                continue  # nothing of it was written
            elif in_project and directory is None:
                continue  # the directory is gone, and the entry with it
            elif name == "codex":
                path = (directory if in_project else base) / ".codex" / "config.toml"
                action = lambda path=path: _drop_from_codex(path, token_file)
            elif name == "cursor":
                path = (directory if in_project else base) / ".cursor" / "mcp.json"
                action = lambda path=path: _drop_from_json(path, token_file)
            elif in_project:
                path = directory / ".mcp.json"
                action = lambda path=path: _drop_from_json(path, token_file)
            else:
                path = claude_home / ".claude.json"
                action = lambda path=path: _drop_with_cli("claude", ["--scope", "user"], path, token_file, runner=runner)
            places[name, str(path)] = (f"{SERVER_NAME} entry in {path}", action)
        if directory is not None:
            places["git", str(directory)] = (
                f"Git credential in {directory}",
                lambda directory=directory: _drop_gateway_credential(directory, token_file),
            )
    for (name, _), (what, action) in places.items():
        try:
            removed = action()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result.check(f"{name}_removed", False, f"Could not remove the {what}: {exc}")
        else:
            result.check(f"{name}_removed", True, f"Removed the {what}" if removed else f"No {what} of this Brain")
    try:
        token_file.unlink(missing_ok=True)
    except OSError as exc:
        result.check("token_removed", False, f"Could not delete {token_file}: {exc}")
    else:
        result.check("token_removed", True, f"The token file {token_file} is gone")
    return result
