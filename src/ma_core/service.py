"""`bswat service`: keep the server running after the terminal closes, and start it again at login.

On Linux and WSL it writes one systemd *user* unit, so nothing needs root; on Windows see `windows_service.py`.
A unit this command did not write is never replaced.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from ma_core import windows_service

MARKER = "# Written by `bswat service install`."
DEFAULT_NAME = "bswat"
START_TIMEOUT_SEC = 40.0
ON_WINDOWS = os.name == "nt"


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
        return "`bswat service` works on Linux, WSL and Windows only for now. Run `bswat serve` in a terminal you keep open."
    if shutil.which("systemctl") is None:
        return "systemd was not found, so `bswat service` cannot be used. Run `bswat serve` in tmux instead."
    if _systemctl("show-environment").returncode != 0:
        text = ("systemd is not running for your user, so `bswat service` cannot be used. "
                "Run `bswat serve` in a terminal you keep open instead.")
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


def _failed(name: str) -> bool:
    return _systemctl("is-failed", name).returncode == 0


def _wait_until_up(url: str, name: str, failed: Callable[[str], bool] = _failed) -> bool:
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through the machine's proxy
    deadline = time.monotonic() + START_TIMEOUT_SEC
    while time.monotonic() < deadline:
        try:
            with direct.open(f"{url}/api/health", timeout=2) as response:
                if response.status == 200:
                    return True
        except OSError:
            pass
        if failed(name):
            return False
        time.sleep(0.5)
    return False


def installed_serve_args(name: str) -> list[str] | None:
    """The `bswat serve` options the installed service runs with; None when there is none."""
    if ON_WINDOWS:
        try:
            definition = windows_service.read_definition(name)
        except ValueError:
            return None
        return None if definition is None else [str(arg) for arg in definition["serve_args"]]
    path = unit_path(name)
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():  # the reverse of `render_unit`
        if line.startswith("ExecStart="):
            words = [word.replace("$$", "$").replace("%%", "%") for word in shlex.split(line.partition("=")[2])]
            return words[words.index("serve") + 1:] if "serve" in words else None
    return None


def _forwarded_args(serve_argv: list[str], args: argparse.Namespace, data_dir: Path) -> list[str]:
    """Absolute paths: the service does not start in the current directory."""
    forwarded = [*serve_argv, "--data-dir", str(data_dir.resolve())]
    if args.config:
        forwarded += ["--config", str(args.config.resolve())]
    return forwarded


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

    command = [str(Path(sys.executable).parent / "bswat"), "serve", *_forwarded_args(serve_argv, args, cfg.data_dir)]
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


# ---- Windows


def _windows_failed(name: str) -> bool:
    """The supervisor has ended, or the server keeps failing."""
    return not windows_service.is_running(name) or windows_service.read_state(name).get("failures", 0) >= 2


def _windows_start(name: str) -> int:
    from ma_core.serve import parse_serve_args, resolve_config, self_url

    cfg = resolve_config(parse_serve_args(installed_serve_args(name) or []))
    windows_service.start(name)
    deadline = time.monotonic() + 10  # until the supervisor itself is up, "not running" is no failure
    while not windows_service.is_running(name) and time.monotonic() < deadline:
        time.sleep(0.1)
    if not _wait_until_up(self_url(cfg), name, _windows_failed):
        print(f"The service was started but did not answer. See {cfg.data_dir / 'logs' / 'service.log'}", file=sys.stderr)
        return 1
    # Not `localhost`: with WSL on the same machine, that name can lead to a server inside WSL.
    print(f"BrainSwat is running in the background: {self_url(cfg) if cfg.network_mode == 'local' else cfg.public_url or self_url(cfg)}")
    return 0


def _windows_stop(name: str) -> bool:
    if windows_service.stop(name):
        return True
    print("The service did not stop. If it was started from an administrator window, stop it from one too.", file=sys.stderr)
    return False


def _windows_install(name: str, serve_argv: list[str]) -> int:
    from ma_core.serve import parse_serve_args, resolve_config, self_url

    args = parse_serve_args(serve_argv)
    cfg = resolve_config(args)
    windows_service.read_definition(name)  # refuses a file this command did not write
    if windows_service.is_running(name):
        if not _windows_stop(name):
            return 1
    if _port_in_use(self_url(cfg)):
        print(f"Port {cfg.port} is already in use. Stop the server running there first, or pass another --port.",
              file=sys.stderr)
        return 1
    env = {key: value for key, value in service_env().items() if key != "PATH"}  # sign-in sets the user's own PATH
    windows_service.write_definition(name, _forwarded_args(serve_argv, args, cfg.data_dir), env,
                                     cfg.data_dir.resolve() / "logs")
    windows_service.enable_at_sign_in(name)
    if _windows_start(name) != 0:
        return 1
    if cfg.network_mode != "local":
        print(f"To sign in, run: bswat login{'' if name == DEFAULT_NAME else f' --name {name}'}")
    print("It starts by itself when you sign in to Windows.")
    print(f"Log: {cfg.data_dir / 'logs' / 'serve.log'}\nStop and remove it: bswat service uninstall")
    return 0


def _windows_status(name: str) -> int:
    from ma_core.serve import parse_serve_args, resolve_config, self_url

    cfg = resolve_config(parse_serve_args(installed_serve_args(name) or []))
    running = windows_service.is_running(name)
    pid = windows_service.read_state(name).get("server_pid") if running else None
    print(f"{name}: {f'running (process {pid})' if pid else 'waiting to start the server again' if running else 'stopped'}")
    print(f"Address: {self_url(cfg)}\nStarts at sign-in: {'yes' if windows_service.starts_at_sign_in(name) else 'no'}")
    print(f"Logs: {cfg.data_dir / 'logs'}")
    return 0 if running else 3  # as systemctl does


def _windows_main(action: str, name: str, serve_argv: list[str]) -> int:
    try:
        if action == "install":
            return _windows_install(name, serve_argv)
        if windows_service.read_definition(name) is None:
            print(f"No service named '{name}'. Create it with: bswat service install",
                  file=sys.stdout if action == "uninstall" else sys.stderr)
            return 0 if action == "uninstall" else 4 if action == "status" else 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    if action == "status":
        return _windows_status(name)
    if action in ("stop", "restart", "uninstall") and not _windows_stop(name):
        return 1
    if action in ("start", "restart"):
        return _windows_start(name)
    if action == "uninstall":
        windows_service.disable_at_sign_in(name)
        windows_service.remove_definition(name)
        print("The service is stopped and removed. Your data directory was not touched.")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="bswat service",
        description="Run the server in the background and start it again at login.",
        epilog="Linux and WSL: a systemd user service. Windows: a hidden process that starts when you sign in. "
               "`install` accepts every `bswat serve` option, for example: bswat service install --port 8443 --data-dir ~/ma-data",
        allow_abbrev=False,  # `--n...` must reach the server's own options
    )
    parser.add_argument("action", choices=("install", "uninstall", "start", "stop", "restart", "status"))
    parser.add_argument("--name", default=DEFAULT_NAME, help="Service name (default: bswat)")
    args, rest = parser.parse_known_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.name):
        parser.error("--name may contain letters, digits, '.', '_' and '-' only")
    if rest and args.action != "install":
        parser.error(f"unrecognized arguments: {' '.join(rest)}")
    if ON_WINDOWS:
        return _windows_main(args.action, args.name, rest)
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
