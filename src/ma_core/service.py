"""`bswat service`: keep the server running after the terminal closes, and start it again at login (Linux and WSL).

It writes one systemd *user* unit, so nothing needs root. A unit this command did not write is never replaced.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

MARKER = "# Written by `bswat service install`."
DEFAULT_NAME = "bswat"
START_TIMEOUT_SEC = 40.0


def unit_path(name: str) -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user" / f"{name}.service"


def _quote(value: str, *, command: bool = False) -> str:
    """One systemd word: `%` starts a specifier everywhere, `$` a variable only on a command line."""
    if "\n" in value or "\r" in value:
        raise ValueError("a value for the service must not contain a line break")
    value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if command:
        value = value.replace("$", "$$")
    return f'"{value}"'


def render_unit(command: list[str], env: dict[str, str]) -> str:
    lines = [
        MARKER,
        "[Unit]",
        "Description=BrainSwat (Broker, Studio and this machine's Worker)",
        "StartLimitIntervalSec=300",
        "StartLimitBurst=20",
        "",
        "[Service]",
        "WorkingDirectory=%h",
        # systemd starts with a bare environment, where the agent CLIs would not be found.
        *(f"Environment={_quote(f'{key}={value}')}" for key, value in env.items()),
        f"ExecStart={' '.join(_quote(part, command=True) for part in command)}",
        "Restart=on-failure",
        "RestartSec=5",
        "KillMode=mixed",
        "TimeoutStopSec=20",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def service_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", os.defpath), "PYTHONUNBUFFERED": "1"}
    for key in ("LANG", "WSL_DISTRO_NAME", "http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def _systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=False, timeout=60)


def _unsupported_reason() -> str | None:
    if not sys.platform.startswith("linux"):
        return "`bswat service` works on Linux and WSL only for now. Run `bswat serve` in a terminal you keep open."
    if shutil.which("systemctl") is None:
        return "systemd was not found, so `bswat service` cannot be used. Run `bswat serve` in tmux instead."
    if _systemctl("show-environment").returncode != 0:
        text = "systemd is not running for your user, so `bswat service` cannot be used."
        if os.environ.get("WSL_DISTRO_NAME"):
            text += (" On WSL, put these two lines in /etc/wsl.conf:\n\n  [boot]\n  systemd=true\n\n"
                     "then run `wsl --shutdown` in Windows and open WSL again.")
        return text
    return None


def _port_in_use(url: str) -> bool:
    address = urlsplit(url)
    try:
        socket.create_connection((address.hostname, address.port), timeout=1).close()
    except OSError:
        return False
    return True


def _wait_until_up(url: str, name: str) -> bool:
    deadline = time.monotonic() + START_TIMEOUT_SEC
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/health", timeout=2) as response:
                if response.status == 200:
                    return True
        except OSError:
            pass
        if _systemctl("is-failed", name).returncode == 0:
            return False
        time.sleep(0.5)
    return False


def _install(name: str, serve_argv: list[str]) -> int:
    from ma_core.serve import parse_serve_args, resolve_config, self_url

    args = parse_serve_args(serve_argv)  # a wrong option fails here, not later in the background
    cfg = resolve_config(args)
    path = unit_path(name)
    if path.exists() and MARKER not in path.read_text(encoding="utf-8"):
        print(f"{path} exists and was not written by this command; it is left as it is. "
              "Choose another name with --name.", file=sys.stderr)
        return 1
    if _systemctl("is-active", name).returncode != 0 and _port_in_use(self_url(cfg)):
        print(f"Port {cfg.port} is already in use. Stop the server running there first, or pass another --port.",
              file=sys.stderr)
        return 1

    # An absolute data directory: the service does not start in the current directory.
    forwarded = [*serve_argv, "--data-dir", str(cfg.data_dir.resolve())]
    if args.config:
        forwarded += ["--config", str(args.config.resolve())]
    command = [str(Path(sys.executable).parent / "bswat"), "serve", *forwarded]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_unit(command, service_env()), encoding="utf-8")
    path.chmod(0o600)  # a proxy address can hold a password
    for step in (("daemon-reload",), ("enable", name), ("restart", name)):
        done = _systemctl(*step)
        if done.returncode != 0:
            print(f"systemctl --user {' '.join(step)} failed: {done.stderr.strip()}", file=sys.stderr)
            return 1
    if not _wait_until_up(self_url(cfg), name):
        print(f"The service was installed but did not answer. See: journalctl --user -u {name} -n 50", file=sys.stderr)
        return 1

    lingers = subprocess.run(["loginctl", "enable-linger", getpass.getuser()],
                             capture_output=True, check=False, stdin=subprocess.DEVNULL).returncode == 0 \
        if shutil.which("loginctl") else False
    own = self_url(cfg).replace("127.0.0.1", "localhost")
    print(f"BrainSwat is running in the background: {own if cfg.network_mode == 'local' else cfg.public_url or own}")
    if cfg.network_mode != "local":
        print(f"To sign in, run: bswat login{'' if name == DEFAULT_NAME else f' --name {name}'}")
    if os.environ.get("WSL_DISTRO_NAME"):
        print("It starts by itself whenever WSL starts. After a Windows restart, open WSL once.")
    elif lingers:
        print("It starts by itself when this machine starts.")
    else:
        print("It starts by itself when you log in.")
    print(f"Log: {cfg.data_dir / 'logs' / 'serve.log'}\nStop and remove it: bswat service uninstall")
    return 0


def _uninstall(name: str) -> int:
    path = unit_path(name)
    if not path.exists():
        print(f"No service at {path}.")
        return 0
    if MARKER not in path.read_text(encoding="utf-8"):
        print(f"{path} was not written by this command; it is left as it is.", file=sys.stderr)
        return 1
    done = _systemctl("disable", "--now", name)
    if done.returncode != 0:
        print(f"systemctl --user disable --now {name} failed: {done.stderr.strip()}", file=sys.stderr)
        return 1
    path.unlink()
    _systemctl("daemon-reload")
    print("The service is stopped and removed. Your data directory was not touched.")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="bswat service",
        description="Run the server in the background and start it again at login (Linux and WSL, systemd user service).",
        epilog="`install` accepts every `bswat serve` option, for example: bswat service install --port 8443 --data-dir ~/ma-data",
        allow_abbrev=False,  # `--n...` must reach the server's own options
    )
    parser.add_argument("action", choices=("install", "uninstall", "restart", "status"))
    parser.add_argument("--name", default=DEFAULT_NAME, help="Service name (default: bswat)")
    args, rest = parser.parse_known_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.name):
        parser.error("--name may contain letters, digits, '.', '_' and '-' only")
    if rest and args.action != "install":
        parser.error(f"unrecognized arguments: {' '.join(rest)}")
    reason = _unsupported_reason()
    if reason:
        print(reason, file=sys.stderr)
        return 1
    if args.action == "install":
        return _install(args.name, rest)
    if args.action == "uninstall":
        return _uninstall(args.name)
    command = ["systemctl", "--user", args.action, args.name, *(["--no-pager"] if args.action == "status" else [])]
    return subprocess.run(command, check=False).returncode
