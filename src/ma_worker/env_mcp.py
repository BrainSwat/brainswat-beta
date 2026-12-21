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
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from ma_core.messages import english, msg
from ma_core.security import redact_secrets
from ma_worker.env_lock import (
    DEFAULT_WAIT_SEC, MAX_COMMAND_SEC, EnvLockError, env_lock_client, run_with_env_lock,
)
from ma_worker.env_transfer import AUDIT_FILE_NAME, ENV_WORKTREE_VAR, register_transfer_tools
from ma_worker.win_job import NO_WINDOW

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
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5.0, check=False)
            ok = proc.returncode == 0
            if ok:
                say("probe.env.wsl_ok", distro=distro or "default")
            else:
                say("probe.env.wsl_failed", code=proc.returncode)
    elif env_type == "docker":
        docker_exe = shutil.which("docker")
        if not docker_exe:
            say("probe.env.no_docker")
        else:
            try:
                if host_only and host_only.lower() not in ("localhost", "127.0.0.1", "local", "docker"):
                    proc = subprocess.run(
                        [docker_exe, "inspect", "-f", "{{.State.Status}}", host_only],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=5.0,
                        check=False,
                    )
                    out = (proc.stdout or proc.stderr or "").strip()
                    ok = proc.returncode == 0 and out == "running"
                    say("probe.env.container", container=host_only, status=out or f"exit={proc.returncode}")
                else:
                    proc = subprocess.run(
                        [docker_exe, "info", "--format", "{{.ServerVersion}}"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=5.0,
                        check=False,
                    )
                    out = (proc.stdout or proc.stderr or "").strip()
                    ok = proc.returncode == 0 and bool(out)
                    if ok:
                        say("probe.env.docker_ok", version=out)
                    else:
                        say("probe.env.docker_down", error=out[:140])
            except Exception as exc:
                say("probe.env.docker_error", error=str(exc))
    elif env_type in ("ssh", "tailscale", "cloud_sandbox", "k8s"):
        default_port = 6443 if env_type == "k8s" else 22
        try:
            target_port = int(port) if port not in (None, "") else default_port
        except (TypeError, ValueError):
            target_port = default_port
        if not host_only:
            say("probe.env.no_host")
        else:
            try:
                with socket.create_connection((host_only, target_port), timeout=3.5) as sock:
                    banner = ""
                    if env_type == "ssh":
                        sock.settimeout(1.2)
                        try:
                            banner = sock.recv(80).decode("utf-8", errors="replace").strip().splitlines()[0]
                        except Exception:
                            banner = ""
                    ok = True
                    if banner:
                        say("probe.tcp_ok_banner", host=host_only, port=target_port, banner=banner[:48])
                    else:
                        say("probe.tcp_ok", host=host_only, port=target_port)
            except OSError as exc:
                say("probe.tcp_down", host=host_only, port=target_port, error=f"{exc.__class__.__name__}: {exc}")

            # If TCP succeeded for SSH, also verify non-interactive BatchMode SSH authentication!
            if ok and env_type == "ssh":
                ssh_exe, ssh_target, ssh_port = _resolve_ssh_runner_and_target(env)
                if ssh_exe and ssh_target:
                    cmd = [
                        ssh_exe,
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        "GSSAPIAuthentication=no",
                        "-o",
                        "ConnectTimeout=5",
                        "-o",
                        "StrictHostKeyChecking=accept-new",
                    ]
                    if ssh_port:
                        cmd.extend(["-p", str(ssh_port)])
                    cmd.extend([ssh_target, "echo MA_SSH_OK"])
                    try:
                        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10.0, check=False)
                        if proc.returncode == 0 and "MA_SSH_OK" in proc.stdout:
                            ssh_auth_ok = True
                            via_tag = "Windows OpenSSH" if ssh_exe.lower().endswith("ssh.exe") and _is_wsl() else ssh_target
                            say("probe.env.ssh_ok", via=via_tag)
                        else:
                            ssh_auth_ok = False
                            err = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["auth failed"]
                            say("probe.env.ssh_denied", target=ssh_target, error=err[0][:100])
                    except Exception as exc:
                        ssh_auth_ok = False
                        say("probe.env.ssh_error", error=str(exc))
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
    started = time.perf_counter()
    cmd_argv: list[str]
    use_shell = False

    if env_type == "local":
        use_shell = True
        cmd_argv = [command]
    elif env_type in ("ssh", "tailscale", "cloud_sandbox"):
        ssh_exe, ssh_target, ssh_port = _resolve_ssh_runner_and_target(env)
        if not ssh_exe:
            return {"ok": False, "error": "Worker host has no `ssh` binary in PATH"}
        if not ssh_target:
            return {"ok": False, "error": "Env has no host / SSH alias configured"}
        cmd_argv = [
            ssh_exe,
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
            cmd_argv.extend(["-p", str(ssh_port)])
        cmd_argv.extend([ssh_target, command])
    elif env_type == "docker":
        docker_exe = shutil.which("docker")
        if not docker_exe:
            return {"ok": False, "error": "Worker host has no `docker` binary in PATH"}
        container = _strip_host(str(env.get("host") or ""))
        if not container or container.lower() in ("localhost", "127.0.0.1", "local", "docker"):
            return {"ok": False, "error": "Docker Env must specify container name in `host`"}
        cmd_argv = [docker_exe, "exec", container, "sh", "-lc", command]
    elif env_type == "wsl":
        wsl_exe = shutil.which("wsl") or shutil.which("wsl.exe")
        if wsl_exe:
            distro = _strip_host(str(env.get("host") or ""))
            if distro and distro.lower() not in ("localhost", "127.0.0.1", "wsl", "local"):
                cmd_argv = [wsl_exe, "-d", distro, "--", "bash", "-lc", command]
            else:
                cmd_argv = [wsl_exe, "--", "bash", "-lc", command]
        else:
            use_shell = True
            cmd_argv = [command]
    else:
        return {"ok": False, "error": f"Unsupported env_type for remote exec: {env_type}"}

    try:
        proc = subprocess.run(
            command if use_shell else cmd_argv,
            shell=use_shell,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=NO_WINDOW,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        return {
            "ok": proc.returncode == 0,
            "env_id": env.get("id") or env.get("env_id") or "",
            "env_name": env.get("name") or "",
            "permission": permission,
            "exit_code": proc.returncode,
            "duration_ms": duration_ms,
            "stdout": redact_secrets(proc.stdout or "")[:8000],
            "stderr": redact_secrets(proc.stderr or "")[:4000],
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "env_id": env.get("id") or env.get("env_id") or "",
            "error": f"Command timed out after {timeout}s",
        }
    except Exception as exc:
        return {
            "ok": False,
            "env_id": env.get("id") or env.get("env_id") or "",
            "error": f"Execution failed: {exc}",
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

            try:
                with httpx.Client(timeout=8.0, trust_env=False) as client:
                    resp = client.get(f"{self.explicit_broker_url}/api/live/env/authorized", params={"agent_id": aid})
                    if resp.status_code == 200:
                        return list(resp.json().get("authorized_envs") or [])
            except Exception:
                return []
        # Fallback when invoked outside a specific agent context: return envs bound to this worker as read-only inspect
        return [{**e, "permission": "inspect-only"} for e in envs_map.values()]


def _should_route_via_broker(target: dict[str, Any], local_node_id: str) -> bool:
    target_wn = str(target.get("worker_node_id") or "").strip()
    # Legacy aliases need the Broker to resolve the embedded Worker.
    return target_wn in ("", "broker-local") or target_wn != local_node_id


async def _relay_env_request(
    broker_url: str, operation: str, payload: dict[str, Any], timeout_sec: float,
) -> dict[str, Any]:
    if not broker_url:
        return {"ok": False, "error": f"Broker URL required to route env '{payload['env_id']}' to its Worker"}

    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout_sec, trust_env=False) as client:
            resp = await client.post(f"{broker_url}/api/live/env/{operation}", json=payload)
            resp.raise_for_status()
            return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": f"Broker could not relay {operation} for env '{payload['env_id']}': {exc}"}


def create_env_mcp_server(
    policy_file: Path | None = None,
    *,
    default_agent_id: str | None = None,
    broker_url: str | None = None,
    worktree: Path | None = None,
    lock_context: Path | None = None,
) -> MCPServer:
    """Create the `ma-env` MCP server, relaying requests for other Workers through the Broker.

    `worktree` is the task worktree the Worker launched this server for (F62 transfer tools); None disables transfer.
    """
    reader = EnvPolicyReader(policy_file, default_agent_id=default_agent_id, broker_url=broker_url)
    mcp = MCPServer(
        name="ma-env",
        instructions=(
            "Environment Execution MCP Server (`ma-env`). "
            "Always call `list_authorized_envs` first to discover which remote/local Envs your node is connected to on the canvas, "
            "then use `probe_env` or `exec_on_env` strictly on authorized `env_id` targets. "
            "Move files with `upload_to_env`, `sync_dir_to_env` and `download_from_env` rather than through commands."
        ),
    )
    register_transfer_tools(
        mcp, reader, worktree=worktree, lock_context=lock_context, audit_file=policy_file.parent / AUDIT_FILE_NAME if policy_file else None,
    )

    @mcp.tool(
        description=(
            "List the Env nodes this agent is authorized to use on the canvas, with each one's `env_id`, type, host, "
            "permission (`exec` or `inspect-only`) and work directory."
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
                "summary_hint": e.get("summary_hint") or "",
                "work_dir": e.get("work_dir") or "",
                "exclusive_only": bool(e.get("exclusive_only")),
            }
            for e in envs
        ]
        return {
            "agent_id": reader.resolve_agent_id(agent_id),
            "authorized_envs": safe_envs,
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
        if _should_route_via_broker(target, reader.node_id()):
            return await _relay_env_request(
                reader.broker_url(), "probe",
                {"env_id": target.get("id") or target.get("env_id") or env_id, "agent_id": aid},
                timeout_sec=15.0,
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
            "`timeout_sec` bounds the command itself (max 1800; 180 when another node runs it). On an SSH Env, a "
            "command that is still running when the call times out or the task is cancelled may keep running there: "
            "start long jobs so that you can find and stop them, and check for leftovers before an exclusive "
            "measurement."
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
        if not target:
            return {
                "ok": False,
                "error": f"Topology policy denies access to env '{env_id}'. Call list_authorized_envs to inspect allowed Envs.",
            }
        perm = str(target.get("permission") or "inspect-only")
        if perm == "inspect-only":
            safe, reason = is_readonly_command_safe(command)
            if not safe:
                return {"ok": False, "error": reason}
        lock_env_id = str(target.get("id") or target.get("env_id") or env_id)

        async def run() -> dict[str, Any]:
            if _should_route_via_broker(target, reader.node_id()):
                return await _relay_env_request(
                    reader.broker_url(), "exec",
                    {
                        "env_id": lock_env_id,
                        "agent_id": aid,
                        "command": command,
                        "timeout_sec": timeout_sec,
                    },
                    timeout_sec=max(10, min(timeout_sec, 180) + 8),
                )
            res = await asyncio.to_thread(
                execute_on_env_from_worker,
                target,
                command,
                permission=perm,
                timeout_sec=timeout_sec,
            )
            return {**res, "executed_via": reader.node_id() or "local"}

        # The Env lock is taken here, once, whichever node runs the command (this one, or relayed by the Broker).
        try:
            lock = env_lock_client(lock_context, reader.broker_url())
        except EnvLockError as exc:
            return {"ok": False, "env_id": lock_env_id, "error": f"{exc}. The command was not run."}
        return await run_with_env_lock(
            lock, lock_env_id, run, exclusive=exclusive or bool(target.get("exclusive_only")), wait_sec=wait_sec,
        )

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
