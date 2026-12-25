"""Worker-local `ma-env` MCP Server for Topology-as-Access remote environment inspection & execution."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ma_core.messages import english, msg
from ma_core.security import redact_secrets
from ma_worker import env_remote
from ma_worker.env_lock import (
    DEFAULT_WAIT_SEC, MAX_COMMAND_SEC, EnvLockClient, EnvLockError, env_lock_client, run_with_env_lock, settle_abandoned,
)
from ma_worker.env_log import log_dir_for_policy, write_env_log
from ma_worker.env_transfer import ENV_WORKTREE_VAR, SSH_ENV_TYPES, register_transfer_tools

if TYPE_CHECKING:  # the Worker probes and runs commands with this module and never builds the server; the import is slow
    from mcp.server.mcpserver import MCPServer

# Commands/patterns blocked when an agent only has `inspect-only` permission on an Env.
_WRITE_OR_DANGEROUS_PATTERNS = (
    re.compile(r"(^|[;&|\s])(rm|rmdir|mv|cp|chmod|chown|mkfs|dd|reboot|shutdown|poweroff|halt|kill|pkill|killall|systemctl\s+(stop|restart|disable|start)|apt|apt-get|yum|dnf|pip\s+install|npm\s+install|useradd|userdel|passwd|mount|umount)\b", re.IGNORECASE),
    re.compile(r"(^|[^>])>>?[^&]"),  # file redirection > or >>
    re.compile(r"\b(tee|sed\s+-i|perl\s+-i)\b", re.IGNORECASE),
)

_WSL_WIN_SSH = Path("/mnt/c/Windows/System32/OpenSSH/ssh.exe")


def _is_wsl() -> bool:
    if platform.system().lower().startswith("win"):
        return False
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def _parse_ssh_config_entries(cfg_path: Path) -> tuple[set[str], dict[str, str]]:
    """Return `(aliases, hostname_to_alias)` parsed from an OpenSSH config file."""
    aliases: set[str] = set()
    host_to_alias: dict[str, str] = {}
    if not cfg_path.is_file():
        return aliases, host_to_alias
    current_aliases: list[str] = []
    try:
        for raw_line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            key, val = parts[0].lower(), parts[1].strip()
            if key == "host":
                current_aliases = [tok for tok in val.split() if "*" not in tok and "?" not in tok and not tok.startswith("!")]
                aliases.update(current_aliases)
            elif key == "hostname" and current_aliases:
                host_to_alias.setdefault(val.lower(), current_aliases[0])
    except OSError:
        pass
    return aliases, host_to_alias


def _windows_ssh_configs_from_wsl() -> list[Path]:
    users_root = Path("/mnt/c/Users")
    if not users_root.is_dir():
        return []
    found: list[Path] = []
    try:
        for child in users_root.iterdir():
            if child.name.lower() in ("public", "default", "default user", "all users"):
                continue
            cand = child / ".ssh" / "config"
            if cand.is_file():
                found.append(cand)
    except OSError:
        pass
    return found


def _is_ssh_config_alias(alias: str) -> bool:
    alias = (alias or "").strip()
    if not alias or any(ch.isspace() for ch in alias):
        return False
    aliases, _ = _parse_ssh_config_entries(Path.home() / ".ssh" / "config")
    return alias in aliases


def _strip_host(raw_host: str) -> str:
    h = (raw_host or "").strip()
    if "@" in h:
        h = h.split("@", 1)[-1].strip()
    for prefix in ("ssh://", "https://", "http://"):
        if h.startswith(prefix):
            h = h[len(prefix) :]
    return h.split("/", 1)[0]


def _resolve_ssh_runner_and_target(env: dict[str, Any]) -> tuple[str | None, str, int | None]:
    """Resolve `(ssh_binary, ssh_target, ssh_port)`.

    On WSL2 Workers, if an SSH Host alias or HostName is configured in Windows `%USERPROFILE%/.ssh/config`
    (where Windows keys have native NTFS ACLs rather than DrvFs 0777), seamlessly use Windows `ssh.exe`.
    """
    cred = str(env.get("credential_ref") or "").strip()
    env_name = str(env.get("name") or "").strip()
    raw_host = str(env.get("host") or "").strip()
    host_only = _strip_host(raw_host)
    port = env.get("port")
    try:
        port_int = int(port) if port not in (None, "") else None
    except (TypeError, ValueError):
        port_int = None

    native_ssh = shutil.which("ssh")
    native_aliases, native_host_map = _parse_ssh_config_entries(Path.home() / ".ssh" / "config")
    for cand_alias in (cred, env_name):
        if cand_alias and cand_alias in native_aliases and native_ssh:
            return native_ssh, cand_alias, None
    if host_only and host_only.lower() in native_host_map and native_ssh:
        return native_ssh, native_host_map[host_only.lower()], None

    if _is_wsl() and _WSL_WIN_SSH.is_file():
        for win_cfg in _windows_ssh_configs_from_wsl():
            win_aliases, win_host_map = _parse_ssh_config_entries(win_cfg)
            for cand_alias in (cred, env_name):
                if cand_alias and cand_alias in win_aliases:
                    return str(_WSL_WIN_SSH), cand_alias, None
            if host_only and host_only.lower() in win_host_map:
                return str(_WSL_WIN_SSH), win_host_map[host_only.lower()], None

    target = raw_host
    for prefix in ("ssh://", "https://", "http://"):
        if target.startswith(prefix):
            target = target[len(prefix) :]
    target = target.split("/", 1)[0]
    if "@" not in target and cred.startswith("ssh:") and "@" in cred:
        target = cred[4:].strip()
    ssh_bin = native_ssh or (str(_WSL_WIN_SSH) if _is_wsl() and _WSL_WIN_SSH.is_file() else None)
    return ssh_bin, target, port_int


def _resolve_ssh_target(env: dict[str, Any]) -> tuple[str, int | None]:
    _, target, port_int = _resolve_ssh_runner_and_target(env)
    return target, port_int


def _run_probe(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    # Without its own stdin the child would read `ma-env`'s, which is the MCP connection to the CLI.
    return subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, check=False,
    )


def _probe_tcp(host: str, port: int, parts: list[dict[str, Any]], *, banner: bool = False) -> bool:
    try:
        with socket.create_connection((host, port), timeout=3.5) as sock:
            said = ""
            if banner:
                sock.settimeout(1.2)
                try:
                    said = sock.recv(80).decode("utf-8", errors="replace").strip().splitlines()[0]
                except Exception:
                    said = ""
    except OSError as exc:
        parts.append(msg("probe.tcp_down", host=host, port=port, error=f"{exc.__class__.__name__}: {exc}"))
        return False
    if said:
        parts.append(msg("probe.tcp_ok_banner", host=host, port=port, banner=said[:48]))
    else:
        parts.append(msg("probe.tcp_ok", host=host, port=port))
    return True


# Why ssh did not log in, by its own words, and what that says about reaching the server: it was reached, it was not, or
# (None) nothing beyond what the connection test found. The first that fits counts.
_LOGIN_FAILURES: tuple[tuple[str, str, bool | None], ...] = (
    (r"unprotected private key|bad permissions", "key_permissions", True),
    (r"host key verification failed|identification has changed", "host_key", True),
    (r"too many authentication failures", "too_many_keys", True),
    (r"permission denied", "denied", True),
    (r"could not resolve hostname|name or service not known", "unknown_name", False),
    (r"connection refused", "refused", False),
    (r"timed out|no route to host|network is unreachable", "silent", False),
    (r"connection (closed|reset)", "closed", None),
)


def _ssh_destination(ssh_exe: str, target: str, port: int | None) -> dict[str, str]:
    """What ssh makes of the target with its own configuration (`ssh -G`, which connects to nothing); empty: it did not say."""
    try:
        proc = _run_probe([ssh_exe, "-G", *(["-p", str(port)] if port else []), target], timeout=3.0)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    found: dict[str, str] = {}
    for line in proc.stdout.splitlines() if proc.returncode == 0 else ():
        key, _, value = line.strip().partition(" ")
        found.setdefault(key.lower(), value.strip())
    return found


def _probe_ssh(env: dict[str, Any], parts: list[dict[str, Any]]) -> tuple[bool, bool | None]:
    """Whether the server is reached, and whether it lets this computer in: on the target a command would go to."""
    ssh_exe, target, port = _resolve_ssh_runner_and_target(env)
    if not target or not ssh_exe:
        parts.append(msg("probe.env.no_ssh" if target else "probe.env.no_host"))
        return False, None
    ssh = _ssh_destination(ssh_exe, target, port)
    proxied = any(ssh.get(key, "none").lower() not in ("", "none") for key in ("proxyjump", "proxycommand"))
    # Windows' ssh, started from WSL, may reach by name or on 127.0.0.1 what this side does not.
    from_windows = ssh_exe.lower().endswith("ssh.exe") and _is_wsl()
    reached = False
    if ssh.get("hostname") and ssh.get("port", "").isdigit() and not proxied and not from_windows:
        reached = _probe_tcp(ssh["hostname"], int(ssh["port"]), parts, banner=True)
        if not reached:
            return False, None
    # Behind another server, or when ssh did not say where it goes, the login test alone decides.
    cmd = [
        ssh_exe, "-o", "BatchMode=yes", "-o", "GSSAPIAuthentication=no", "-o", "ConnectTimeout=5",
        "-o", "StrictHostKeyChecking=accept-new", *(["-p", str(port)] if port else []), target, "echo MA_SSH_OK",
    ]
    try:
        proc = _run_probe(cmd, timeout=10.0)
    except subprocess.TimeoutExpired:
        why, reaches, error = "slow", None, ""
    except OSError as exc:
        why, reaches, error = "other", None, str(exc)
    else:
        if proc.returncode == 0 and "MA_SSH_OK" in proc.stdout:
            parts.append(msg("probe.env.ssh_ok", via="Windows OpenSSH" if from_windows else target))
            return True, True
        said = (proc.stderr or proc.stdout or "").strip()
        error = (said.splitlines() or [f"exit code {proc.returncode}"])[-1].strip()
        why, reaches = next(
            ((name, reaches) for words, name, reaches in _LOGIN_FAILURES if re.search(words, said, re.IGNORECASE)),
            # 255 is ssh's own failure; any other code came from the server, after a login.
            ("other", None) if proc.returncode == 255 else ("no_shell", True),
        )
        if proxied and re.search(r"connection (closed|reset)", said, re.IGNORECASE):  # it ended at the server in between
            why, reaches = "jump_denied" if why == "denied" else why, False
    parts[:] = [msg(f"probe.env.login.{why}", target=target, **({"error": error[:100]} if why == "other" else {}))]
    ok = reached if reaches is None else reaches
    return ok, False if ok else None


def probe_env_from_worker(env: dict[str, Any]) -> dict[str, Any]:
    """Run a real connectivity + non-interactive auth dial test from this Worker machine."""
    started = time.perf_counter()
    env_type = str(env.get("env_type") or "local").strip().lower()
    raw_host = str(env.get("host") or "").strip()
    host_only = _strip_host(raw_host)
    port = env.get("port")
    ok = False
    ssh_auth_ok: bool | None = None
    # F39: the detail's parts as messages, sent beside the English text for Studio to render in its language.
    parts: list[dict[str, Any]] = []

    def say(key: str, **params: Any) -> None:
        parts.append(msg(key, **params))

    if env_type == "local":
        shell = shutil.which("bash") or shutil.which("sh") or shutil.which("pwsh") or shutil.which("powershell") or "shell"
        ok = True
        say("probe.env.local_ok", system=platform.system(), shell=os.path.basename(shell))
    elif env_type == "wsl":
        wsl_exe = shutil.which("wsl") or shutil.which("wsl.exe")
        if not wsl_exe:
            if Path("/proc/version").is_file() and "microsoft" in Path("/proc/version").read_text(errors="ignore").lower():
                ok = True
                say("probe.env.inside_wsl")
            else:
                say("probe.env.no_wsl")
        else:
            distro = host_only if host_only and host_only.lower() not in ("localhost", "127.0.0.1", "wsl", "local") else ""
            cmd = [wsl_exe, "-d", distro, "--", "true"] if distro else [wsl_exe, "-l", "-q"]
            try:
                code: int | str = _run_probe(cmd, timeout=12.0).returncode  # it may have to start first
            except subprocess.TimeoutExpired:
                code = "timeout"
            ok = code == 0
            if ok:
                say("probe.env.wsl_ok", distro=distro or "default")
            else:
                say("probe.env.wsl_failed", code=code)
    elif env_type == "docker":
        docker_exe = shutil.which("docker")
        if not docker_exe:
            say("probe.env.no_docker")
        else:
            try:
                if host_only and host_only.lower() not in ("localhost", "127.0.0.1", "local", "docker"):
                    proc = _run_probe([docker_exe, "inspect", "-f", "{{.State.Status}}", host_only], timeout=5.0)
                    out = (proc.stdout or proc.stderr or "").strip()
                    ok = proc.returncode == 0 and out == "running"
                    say("probe.env.container", container=host_only, status=out or f"exit={proc.returncode}")
                else:
                    proc = _run_probe([docker_exe, "info", "--format", "{{.ServerVersion}}"], timeout=5.0)
                    out = (proc.stdout or proc.stderr or "").strip()
                    ok = proc.returncode == 0 and bool(out)
                    if ok:
                        say("probe.env.docker_ok", version=out)
                    else:
                        say("probe.env.docker_down", error=out[:140])
            except Exception as exc:
                say("probe.env.docker_error", error=str(exc))
    elif env_type in SSH_ENV_TYPES:
        ok, ssh_auth_ok = _probe_ssh(env, parts)
    elif env_type == "k8s":
        try:
            target_port = int(port) if port not in (None, "") else 6443
        except (TypeError, ValueError):
            target_port = 6443
        if not host_only:
            say("probe.env.no_host")
        else:
            ok = _probe_tcp(host_only, target_port, parts)
    else:
        say("probe.env.unsupported", env_type=env_type)

    latency_ms = int((time.perf_counter() - started) * 1000)
    return {
        "env_id": env.get("id") or env.get("env_id") or "",
        "ok": ok,
        "state": "IDLE" if ok else "FAULT",
        "ssh_auth_ok": ssh_auth_ok,
        "latency_ms": latency_ms,
        "detail": english(parts),
        "detail_i18n": parts,
    }


def is_readonly_command_safe(command: str) -> tuple[bool, str]:
    """Best-effort guardrail restricting `inspect-only` Env commands to read-only inspection."""
    cmd = (command or "").strip()
    if not cmd:
        return False, "Command is empty"
    for pat in _WRITE_OR_DANGEROUS_PATTERNS:
        m = pat.search(cmd)
        if m:
            return False, f"Blocked by inspect-only policy (matched '{m.group(0).strip()}')"
    return True, "ok"


def execute_on_env_from_worker(
    env: dict[str, Any],
    command: str,
    *,
    permission: str = "exec",
    timeout_sec: int = 30,
) -> dict[str, Any]:
    """Execute a command against an authorized Env node from this Worker machine."""
    if permission not in ("exec", "inspect-only"):
        return {"ok": False, "error": f"Permission '{permission}' does not allow command execution on Env"}
    if permission == "inspect-only":
        safe, reason = is_readonly_command_safe(command)
        if not safe:
            return {"ok": False, "error": reason}

    timeout = max(3, min(int(timeout_sec), MAX_COMMAND_SEC))
    env_type = str(env.get("env_type") or "local").strip().lower()
    connect: list[str] = []  # argv that, with `sh` added, starts a shell on the Env; empty: the command runs here
    direct: list[str] = []
    interpreter: list[str] | None = None  # None: the Env's login shell

    if env_type == "local":
        pass
    elif env_type in SSH_ENV_TYPES:
        ssh_exe, ssh_target, ssh_port = _resolve_ssh_runner_and_target(env)
        if not ssh_exe:
            return {"ok": False, "error": "Worker host has no `ssh` binary in PATH"}
        if not ssh_target:
            return {"ok": False, "error": "Env has no host / SSH alias configured"}
        options = [
            "-o",
            "BatchMode=yes",
            "-o",
            "GSSAPIAuthentication=no",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "StrictHostKeyChecking=accept-new",
        ]
        if ssh_port:
            options.extend(["-p", str(ssh_port)])
        connect = [ssh_exe, "-T", *options, ssh_target]
        direct = [ssh_exe, *options, ssh_target, command]
    elif env_type == "docker":
        docker_exe = shutil.which("docker")
        if not docker_exe:
            return {"ok": False, "error": "Worker host has no `docker` binary in PATH"}
        container = _strip_host(str(env.get("host") or ""))
        if not container or container.lower() in ("localhost", "127.0.0.1", "local", "docker"):
            return {"ok": False, "error": "Docker Env must specify container name in `host`"}
        interpreter = ["sh", "-lc"]
        connect = [docker_exe, "exec", "-i", container]
        direct = [docker_exe, "exec", container, *interpreter, command]
    elif env_type == "wsl":
        wsl_exe = shutil.which("wsl") or shutil.which("wsl.exe")
        if wsl_exe:
            distro = _strip_host(str(env.get("host") or ""))
            named = distro and distro.lower() not in ("localhost", "127.0.0.1", "wsl", "local")
            interpreter = ["bash", "-lc"]
            connect = [wsl_exe, *(["-d", distro] if named else []), "--"]
            direct = [*connect, *interpreter, command]
    else:
        return {"ok": False, "error": f"Unsupported env_type for remote exec: {env_type}"}

    env_id = env.get("id") or env.get("env_id") or ""
    try:
        if connect:
            outcome = env_remote.run_on_env(connect, direct, command, timeout=timeout, interpreter=interpreter)
        else:
            outcome = env_remote.run_direct(command, shell=True, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "env_id": env_id, "error": f"Execution failed: {exc}"}

    output = {
        "stdout": redact_secrets(outcome.stdout)[:8000],
        "stderr": redact_secrets(outcome.stderr)[:4000],
    }
    about_env: dict[str, Any] = {}
    if outcome.note:
        about_env["note"] = outcome.note
    if outcome.processes_ended is not None:
        about_env["processes_ended"] = outcome.processes_ended
    if outcome.error:
        # A command on this machine answers as it always did, without the output so far.
        return {"ok": False, "env_id": env_id, "error": outcome.error, **about_env, **(output if connect else {})}
    return {
        "ok": outcome.returncode == 0,
        "env_id": env_id,
        "env_name": env.get("name") or "",
        "permission": permission,
        "exit_code": outcome.returncode,
        "duration_ms": outcome.duration_ms,
        **output,
        **about_env,
    }


class EnvPolicyReader:
    """Reloads Worker-local `env_policy.json` (or Broker live policy) on every tool call so canvas changes apply instantly."""

    def __init__(
        self,
        policy_file: Path | None = None,
        *,
        default_agent_id: str | None = None,
        broker_url: str | None = None,
    ) -> None:
        self.policy_file = policy_file
        self.default_agent_id = (default_agent_id or "").strip() or None
        self.explicit_broker_url = (broker_url or os.environ.get("MA_BROKER_URL") or "").strip().rstrip("/")

    def _load(self) -> dict[str, Any]:
        if not self.policy_file or not self.policy_file.is_file():
            return {"node_id": "", "broker_url": self.explicit_broker_url, "envs": {}, "agent_envs": {}}
        try:
            return json.loads(self.policy_file.read_text(encoding="utf-8"))
        except Exception:
            return {"node_id": "", "broker_url": self.explicit_broker_url, "envs": {}, "agent_envs": {}}

    def node_id(self) -> str:
        return str(self._load().get("node_id") or "").strip()

    def out_of_reach(self, target: dict[str, Any]) -> bool:
        return env_out_of_reach(target, self._load())

    def broker_url(self) -> str:
        return (self.explicit_broker_url or str(self._load().get("broker_url") or "")).strip().rstrip("/")

    def resolve_agent_id(self, agent_id: str | None = None) -> str:
        return (agent_id or os.environ.get("MA_AGENT_ID") or self.default_agent_id or "").strip()

    def authorized_envs_for(self, agent_id: str | None = None) -> list[dict[str, Any]]:
        data = self._load()
        aid = self.resolve_agent_id(agent_id)
        envs_map: dict[str, dict[str, Any]] = data.get("envs") or {}
        agent_envs: dict[str, list[dict[str, Any]]] = data.get("agent_envs") or {}

        if aid and aid in agent_envs:
            return list(agent_envs[aid])
        if aid and agent_envs:
            # Explicit agent_id provided but has NO authorized Envs on canvas -> enforce strict 0 access!
            return []
        if not self.policy_file and self.explicit_broker_url:
            import httpx

            from ma_core.broker_tls import broker_tls

            try:
                with httpx.Client(timeout=8.0, trust_env=False, verify=broker_tls()) as client:
                    resp = client.get(f"{self.explicit_broker_url}/api/live/env/authorized", params={"agent_id": aid})
                    if resp.status_code == 200:
                        return list(resp.json().get("authorized_envs") or [])
            except Exception:
                return []
        # Fallback when invoked outside a specific agent context: return envs bound to this worker as read-only inspect
        return [{**e, "permission": "inspect-only"} for e in envs_map.values()]


def _should_route_via_broker(target: dict[str, Any], local_node_id: str) -> bool:
    target_wn = str(target.get("worker_node_id") or "").strip()
    # The Broker names the node. An older one sends its alias for the computer it runs on, which may not be this one.
    return target_wn in ("", "broker-local") or target_wn != local_node_id


def env_out_of_reach(target: dict[str, Any], policy: dict[str, Any]) -> bool:
    """On a computer paired over Tailscale: whether only the other computer could run something on this Env."""
    return policy.get("relay") is False and _should_route_via_broker(target, str(policy.get("node_id") or "").strip())


def _out_of_reach(env_id: str) -> dict[str, Any]:
    return {"ok": False, "env_id": env_id, "ran": "no", "error": (
        f"Env '{env_id}' belongs to another computer, and an agent on a paired computer cannot use it: nothing was run. "
        "Do not try to reach it another way. If the task needs it, say so in `blockers`: the task has to go to an agent "
        "on the computer that connects to this Env."
    )}


# How the Broker refuses, before it asks anybody. Others, a proxy's 408 or 499 say, may come after the command was passed on.
_REFUSED = (400, 401, 403, 405, 409, 413, 422)


async def _relay_env_request(
    broker_url: str, operation: str, payload: dict[str, Any], timeout_sec: float, *,
    lock: EnvLockClient | None = None, hold_id: str = "",
) -> dict[str, Any]:
    """Have the Broker ask the computer that connects to the Env. Within a task (`lock`) the task's own token says who
    asks; a session without one uses the operator's route, as before.

    When there is no result, the answer says whether the command was not run (`ran` "no") or may have run ("maybe").
    """
    env_id = str(payload["env_id"])

    def failed(why: str, *, ran: str) -> dict[str, Any]:
        text = f"Broker could not relay {operation} for env '{env_id}': {why}"
        if operation == "probe":
            return {"ok": False, "env_id": env_id, "error": text}
        text += ". The command was not run." if ran == "no" else (
            ". The command may have run, and may still be running: check the Env before you run it again.")
        return {"ok": False, "env_id": env_id, "ran": ran, "error": text}

    if not broker_url:
        return {"ok": False, "ran": "no", "error": f"Broker URL required to route env '{env_id}' to its Worker"}

    import httpx

    from ma_core.broker_tls import broker_tls

    try:
        resp = None
        if lock is not None:
            asked = {key: value for key, value in payload.items() if key != "agent_id"}  # the lease says whose task it is
            resp = await lock.ask_env(operation, {**asked, "hold_id": hold_id}, timeout_sec=timeout_sec)
        if resp is None or resp.status_code == 404:  # 404: a Broker older than that route, which has run nothing
            async with httpx.AsyncClient(timeout=timeout_sec, trust_env=False, verify=broker_tls()) as client:
                resp = await client.post(f"{broker_url}/api/live/env/{operation}", json=payload)
            if resp.status_code == 404:  # neither route: the entrance for paired computers
                return _out_of_reach(env_id)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        return failed(f"it cannot be reached ({exc or type(exc).__name__})", ran="no")
    except httpx.HTTPError as exc:
        return failed(f"no answer ({exc or type(exc).__name__})", ran="maybe")
    try:
        answer = resp.json()
    except ValueError:
        answer = None
    if resp.status_code in _REFUSED:
        detail = answer.get("detail") if isinstance(answer, dict) else None
        return failed(f"HTTP {resp.status_code}: {detail or 'refused'}", ran="no")
    if not resp.is_success or not isinstance(answer, dict):
        return failed(f"HTTP {resp.status_code}", ran="maybe")
    if operation == "exec" and "did not respond within timeout" in str(answer.get("error") or ""):  # an older Broker
        return {**answer, **failed(str(answer["error"]), ran="maybe")}
    return answer


@asynccontextmanager
async def _end_commands_with_the_server(_server: MCPServer) -> AsyncIterator[None]:
    """When the CLI closes `ma-env`'s input, end the commands still running instead of waiting for them.

    Their threads would otherwise keep this process, and the commands, alive to the end. The event loop still runs
    here, so each call keeps its Env lock until its command's processes are gone and then releases it.
    """
    try:
        yield
    finally:
        env_remote.stop_all()
        deadline = time.monotonic() + env_remote.OVERRUN_SEC
        while env_remote.any_running() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        await settle_abandoned(timeout_sec=3.0)


def create_env_mcp_server(
    policy_file: Path | None = None,
    *,
    default_agent_id: str | None = None,
    broker_url: str | None = None,
    worktree: Path | None = None,
    lock_context: Path | None = None,
) -> MCPServer:
    """Create the `ma-env` MCP server, relaying requests for other computers through the Broker.

    `worktree` is the task worktree the Worker launched this server for (F62 transfer tools); None disables transfer.
    """
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    reader = EnvPolicyReader(policy_file, default_agent_id=default_agent_id, broker_url=broker_url)
    mcp = MCPServer(
        name="ma-env",
        instructions=(
            "Environment Execution MCP Server (`ma-env`). "
            "Always call `list_authorized_envs` first to discover which remote/local Envs your node is connected to on the canvas, "
            "then use `probe_env` or `exec_on_env` strictly on authorized `env_id` targets. "
            "Move files with `upload_to_env`, `sync_dir_to_env` and `download_from_env` rather than through commands."
        ),
        lifespan=_end_commands_with_the_server,
    )
    command_log_dir = log_dir_for_policy(policy_file)
    register_transfer_tools(
        mcp, reader, worktree=worktree, lock_context=lock_context, log_dir=command_log_dir,
    )

    @mcp.tool(
        description=(
            "List the Env nodes this agent is authorized to use on the canvas, with each one's `env_id`, type, host, "
            "permission (`exec` or `inspect-only`) and work directory. `relayed` is true when another computer connects to "
            "the Env and runs the commands for you: at most 180 seconds each, and no file transfer. `out_of_reach` names "
            "Envs of the canvas that cannot be used from the computer you run on."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def list_authorized_envs(agent_id: str | None = None) -> dict[str, Any]:
        envs = reader.authorized_envs_for(agent_id)
        beyond = [e.get("id") or e.get("env_id") for e in envs if reader.out_of_reach(e)]
        safe_envs = [
            {
                "env_id": e.get("id") or e.get("env_id"),
                "name": e.get("name"),
                "env_type": e.get("env_type"),
                "host": e.get("host"),
                "port": e.get("port"),
                "os": e.get("os"),
                "permission": e.get("permission"),
                "worker_node_id": e.get("worker_node_id") or "",
                "relayed": _should_route_via_broker(e, reader.node_id()),
                "summary_hint": e.get("summary_hint") or "",
                "work_dir": e.get("work_dir") or "",
                "exclusive_only": bool(e.get("exclusive_only")),
            }
            for e in envs if not reader.out_of_reach(e)
        ]
        return {
            "agent_id": reader.resolve_agent_id(agent_id),
            "authorized_envs": safe_envs,
            **({"out_of_reach": beyond} if beyond else {}),
        }

    @mcp.tool(
        description="Run a live connectivity & SSH auth dial test against an authorized Env node.",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def probe_env(env_id: str, agent_id: str | None = None) -> dict[str, Any]:
        aid = reader.resolve_agent_id(agent_id)
        envs = reader.authorized_envs_for(aid)
        target = next((e for e in envs if (e.get("id") or e.get("env_id")) == env_id or e.get("name") == env_id), None)
        if not target:
            return {
                "ok": False,
                "error": f"Topology policy denies access to env '{env_id}'. Call list_authorized_envs to inspect allowed Envs.",
            }
        target_id = str(target.get("id") or target.get("env_id") or env_id)
        if reader.out_of_reach(target):
            return _out_of_reach(target_id)
        if _should_route_via_broker(target, reader.node_id()):
            try:
                lock = env_lock_client(lock_context, reader.broker_url())
            except EnvLockError as exc:
                return {"ok": False, "env_id": target_id, "error": str(exc)}
            return await _relay_env_request(
                reader.broker_url(), "probe", {"env_id": target_id, "agent_id": aid},
                timeout_sec=env_remote.ENV_CHECK_SEC + 10, lock=lock,
            )
        res = await asyncio.to_thread(probe_env_from_worker, target)
        res.pop("detail_i18n", None)  # for Studio; the agent reads the English detail
        return {**res, "executed_via": reader.node_id() or "local"}

    @mcp.tool(
        description=(
            "Execute a command on an authorized Env node via its owning Worker "
            "(enforces `exec` vs `inspect-only` read-only guardrails). "
            "Each call holds the Env's lock while it runs: shared by default, so commands run side by side; "
            "`exclusive=true` waits until nothing else runs on the Env and keeps others off it meanwhile "
            "(use it for performance measurements). `wait_sec` bounds the wait (default 1800, max 7200); "
            "when it passes, the command is not run and the call returns `busy` with who holds the Env. "
            "`timeout_sec` bounds the command itself (max 1800; 180 on an Env that `list_authorized_envs` calls "
            "`relayed`). The answer has the first 8,000 characters of stdout and 4,000 of stderr; write longer output to a "
            "file and read the part you need. When the call times "
            "out or the task is cancelled, the processes the command started on the Env are ended: TERM first, KILL a "
            "few seconds later (a relayed command does not learn of the cancelled task and runs to its own "
            "limit). What a command that has finished left in the background on purpose keeps running. When `note` in "
            "the answer says that the end of the processes is not guaranteed or not confirmed, check for leftovers "
            "yourself, above all before an exclusive measurement. When a relayed command has no result, `ran` says "
            "whether it was not run (`no`) or may have run (`maybe`): then look at the Env before you repeat it."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )
    async def exec_on_env(
        env_id: str,
        command: str,
        timeout_sec: int = 30,
        agent_id: str | None = None,
        exclusive: bool = False,
        wait_sec: int = DEFAULT_WAIT_SEC,
    ) -> dict[str, Any]:
        aid = reader.resolve_agent_id(agent_id)
        envs = reader.authorized_envs_for(aid)
        target = next((e for e in envs if (e.get("id") or e.get("env_id")) == env_id or e.get("name") == env_id), None)
        call_id = uuid.uuid4().hex[:12]
        if not target:
            err = f"Topology policy denies access to env '{env_id}'. Call list_authorized_envs to inspect allowed Envs."
            write_env_log(
                command_log_dir,
                {
                    "op": "exec",
                    "phase": "end",
                    "call_id": call_id,
                    "agent_id": aid,
                    "env_id": env_id,
                    "command": command,
                    "ok": False,
                    "outcome": "denied",
                    "error": err,
                },
                lock_context=lock_context,
            )
            return {"ok": False, "error": err}
        perm = str(target.get("permission") or "inspect-only")
        lock_env_id = str(target.get("id") or target.get("env_id") or env_id)
        if reader.out_of_reach(target):
            answer = _out_of_reach(lock_env_id)
            write_env_log(
                command_log_dir,
                {
                    "op": "exec", "phase": "end", "call_id": call_id, "agent_id": aid, "env_id": lock_env_id,
                    "command": command, "ok": False, "outcome": "denied", "error": answer["error"],
                },
                lock_context=lock_context,
            )
            return answer
        if perm == "inspect-only":
            safe, reason = is_readonly_command_safe(command)
            if not safe:
                write_env_log(
                    command_log_dir,
                    {
                        "op": "exec",
                        "phase": "end",
                        "call_id": call_id,
                        "agent_id": aid,
                        "env_id": lock_env_id,
                        "command": command,
                        "ok": False,
                        "outcome": "denied",
                        "error": reason,
                    },
                    lock_context=lock_context,
                )
                return {"ok": False, "error": reason}
        is_exclusive = exclusive or bool(target.get("exclusive_only"))
        is_relayed = _should_route_via_broker(target, reader.node_id())
        hold_id = uuid.uuid4().hex  # a relayed command names the hold it runs under
        ran = False

        async def run() -> dict[str, Any]:
            nonlocal ran
            ran = True
            started = time.perf_counter()
            write_env_log(
                command_log_dir,
                {
                    "op": "exec",
                    "phase": "start",
                    "call_id": call_id,
                    "agent_id": aid,
                    "env_id": lock_env_id,
                    "command": command,
                    "exclusive": is_exclusive,
                    "relayed": is_relayed,
                },
                lock_context=lock_context,
            )
            try:
                if is_relayed:
                    res = await _relay_env_request(
                        reader.broker_url(), "exec",
                        {
                            "env_id": lock_env_id,
                            "agent_id": aid,
                            "command": command,
                            "timeout_sec": timeout_sec,
                        },
                        # Longer than the Broker takes at most, which includes the clean-up after a timeout.
                        timeout_sec=env_remote.relay_call_sec(env_remote.relay_command_sec(timeout_sec)),
                        lock=lock, hold_id=hold_id,
                    )
                else:
                    local_res = await asyncio.to_thread(
                        execute_on_env_from_worker,
                        target,
                        command,
                        permission=perm,
                        timeout_sec=timeout_sec,
                    )
                    res = {**local_res, "executed_via": reader.node_id() or "local"}
            except BaseException as exc:
                duration_ms = int((time.perf_counter() - started) * 1000)
                write_env_log(
                    command_log_dir,
                    {
                        "op": "exec",
                        "phase": "end",
                        "call_id": call_id,
                        "agent_id": aid,
                        "env_id": lock_env_id,
                        "ok": False,
                        "outcome": "error",
                        "duration_ms": duration_ms,
                        "error": str(exc),
                        "relayed": is_relayed,
                    },
                    lock_context=lock_context,
                )
                raise

            ok = bool(res.get("ok"))
            err_text = str(res.get("error") or "")
            if ok:
                outcome = "ok"
            elif is_relayed and ("ran" in res or err_text.startswith(("Broker could not relay", "Broker URL required"))):
                outcome = "relay_error"
            elif "timed out" in err_text.lower():
                outcome = "timeout"
            elif "blocked by inspect-only" in err_text.lower() or "does not allow command execution" in err_text.lower():
                outcome = "denied"
            else:
                outcome = "failed"
            duration_ms = res.get("duration_ms")
            if not isinstance(duration_ms, int):
                duration_ms = int((time.perf_counter() - started) * 1000)
            write_env_log(
                command_log_dir,
                {
                    "op": "exec",
                    "phase": "end",
                    "call_id": call_id,
                    "agent_id": aid,
                    "env_id": lock_env_id,
                    "ok": ok,
                    "outcome": outcome,
                    "exit_code": res.get("exit_code"),
                    "duration_ms": duration_ms,
                    "error": err_text if not ok else None,
                    "relayed": is_relayed,
                },
                lock_context=lock_context,
            )
            return res

        # The Env lock is taken here, once, whichever node runs the command (this one, or relayed by the Broker).
        try:
            lock = env_lock_client(lock_context, reader.broker_url())
        except EnvLockError as exc:
            err = f"{exc}. The command was not run."
            write_env_log(
                command_log_dir,
                {
                    "op": "exec",
                    "phase": "end",
                    "call_id": call_id,
                    "agent_id": aid,
                    "env_id": lock_env_id,
                    "command": command,
                    "ok": False,
                    "outcome": "lock_error",
                    "error": err,
                    "exclusive": is_exclusive,
                },
                lock_context=lock_context,
            )
            return {"ok": False, "env_id": lock_env_id, "error": err}
        result = await run_with_env_lock(
            lock, lock_env_id, run, exclusive=is_exclusive, wait_sec=wait_sec, hold_id=hold_id,
        )
        if not ran:
            outcome = "busy" if result.get("busy") else "lock_error"
            write_env_log(
                command_log_dir,
                {
                    "op": "exec",
                    "phase": "end",
                    "call_id": call_id,
                    "agent_id": aid,
                    "env_id": lock_env_id,
                    "command": command,
                    "ok": False,
                    "outcome": outcome,
                    "error": result.get("error"),
                    "exclusive": is_exclusive,
                },
                lock_context=lock_context,
            )
        return result

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Multi-Agent Env MCP Server (`ma-env`)")
    parser.add_argument("--policy-file", default="", help="Path to Worker-managed env_policy.json")
    parser.add_argument("--broker-url", default="", help="Broker URL for Env execution relayed to a Worker")
    parser.add_argument("--agent-id", default="", help="Optional default agent_id (overrides MA_AGENT_ID if set)")
    parser.add_argument("--worktree", default="", help="Task worktree the transfer tools may read and write (F62)")
    parser.add_argument("--lock-context", default="", help="The task's Env lock context file written by the Worker")
    args = parser.parse_args(argv)
    pol_path = Path(args.policy_file) if args.policy_file else None
    worktree = args.worktree or os.environ.get(ENV_WORKTREE_VAR, "")
    server = create_env_mcp_server(
        pol_path,
        default_agent_id=args.agent_id or None,
        broker_url=args.broker_url or None,
        worktree=Path(worktree) if worktree else None,
        lock_context=Path(args.lock_context) if args.lock_context else None,
    )
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
