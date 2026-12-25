"""What the window program of the Windows application asks for: `python -m ma_core.desktop <action>`, one JSON line back.
Only `watch` stays, and prints a line for each notification.

The window program (`desktop/`) shows a window, a tray icon and the questions; every decision is made here. The server
itself is the background service of `windows_service.py` under a name of its own, with its own port and data, so it
never meets a BrainSwat that was installed from the command line.

For trying it out beside a real installation: `BSWAT_APP_NAME`, `BSWAT_APP_DATA` and `BSWAT_APP_NO_SIGN_IN=1`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ma_core import windows_service as service
from ma_core.version import build_id, package_version

INSTANCE_ENV = "BSWAT_APP_INSTANCE"
PORTS = range(8460, 8480)
START_TIMEOUT_SEC = 90.0  # the first start on a slow disk, with an antivirus reading every file
RELEASES = "https://api.github.com/repos/BrainSwat/brainswat-beta/releases?per_page=10"
DOWNLOADS = "https://github.com/BrainSwat/brainswat-beta/releases/download/"
SETUP = re.compile(r"BrainSwat-(\d[\w.]*)-setup\.exe")
MAX_SETUP_BYTES = 300 * 1024 * 1024
MIN_GIT = (2, 25)
NEWS_WAIT_SEC = 25.0  # how long the server holds the question for news (`serve_routes/live_app.py`)
APP_ID = "dev.brainswat.app"  # the name Windows knows our notifications by, as `identifier` in desktop/tauri.conf.json
BUSY = 10  # what `is-busy` ends with: the installer reads no JSON

WORDS = {
    "open": ("打开 BrainSwat", "Open BrainSwat"),
    "sign_in": ("登录 Windows 时启动", "Start when I sign in"),
    "check": ("检查更新", "Check for updates"),
    "quit": ("退出", "Quit"),
    "starting": ("正在启动…", "Starting…"),
    "waiting": ("做完手头的就退出", "Quits when the work is done"),
    "stay": ("不退出了", "Keep running"),
    "quit_title": ("还有任务在跑", "Work is still going on"),
    "quit_wait": ("等做完再退出", "Quit when done"),
    "quit_now": ("现在停止", "Stop now"),
    "cancel": ("取消", "Cancel"),
    "ok": ("好", "OK"),
    "answers": (
        "「等做完再退出」：不再开始新的，手头的做完就退出；排队的下次打开接着做。\n"
        "「现在停止」：正在跑的会断掉，下次打开时重新跑，并算作用掉一次重试。",
        "Quit when done: nothing new starts and it quits when the running work is finished; what is queued goes on next time.\n"
        "Stop now: running work is cut off. It runs again next time and uses up one retry."),
    "cut_off": ("更新会让它断掉，之后重新跑，并算作用掉一次重试。", " The update cuts it off; it runs again afterwards and uses up one retry."),
    "failed": ("没能启动", "It could not start"),
    "retry": ("再试一次", "Try again"),
    "newest": ("已经是最新版本", "This is the newest version"),
    "update_title": ("有新版本", "A new version"),
    "update_now": ("更新并重开", "Update and restart"),
    "later": ("以后再说", "Later"),
    "no_check": ("现在查不到更新，请稍后再试", "Could not look for updates. Try again later"),
    "no_answer": ("后台服务启动了，但一直没有回答。日志在：{log}", "The background service started but did not answer. Its log: {log}"),
    "bad_download": ("下载的安装包校验不对，没有安装", "The downloaded installer does not match its checksum; nothing was installed"),
}


def _chinese() -> bool:
    if os.name != "nt":
        return os.environ.get("LANG", "").startswith("zh")
    import ctypes

    # The language Windows itself is shown in, as the installer takes it; not the one of dates and numbers.
    return ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == 0x04


def say(key: str, **values: Any) -> str:
    return WORDS[key][0 if _chinese() else 1].format(**values)


def service_name() -> str:
    name = os.environ.get("BSWAT_APP_NAME") or "app"
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", name):
        raise ValueError("BSWAT_APP_NAME may contain letters, digits, '.', '_' and '-' only")
    return name


def app_dir() -> Path:
    return Path(os.environ.get("BSWAT_APP_DATA") or service.services_dir().parent / service_name())


def data_dir() -> Path:
    return app_dir() / "data"


def program_dir() -> Path:
    """Where the application was installed: `BrainSwat.exe`, `python/` and `git/`."""
    return Path(sys.executable).resolve().parent.parent


def _settings() -> dict[str, Any]:
    try:
        data = json.loads((app_dir() / "app.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _remember(**values: Any) -> None:
    app_dir().mkdir(parents=True, exist_ok=True)
    (app_dir() / "app.json").write_text(json.dumps({**_settings(), **values}), encoding="utf-8")


# ---- the server


def _ask(url: str, path: str, body: Any = None, timeout: float = 3.0) -> dict[str, Any] | None:
    request = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through the computer's proxy
    try:
        with direct.open(request, timeout=timeout) as response:
            data = json.load(response)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _free(port: int) -> bool:
    """Nobody listens there, in Windows or behind it (WSL answers on the same address)."""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
        return False
    except OSError:
        pass
    with socket.socket() as probe:
        if os.name != "nt":  # the port of a server that has just stopped is free; Windows sees it so by itself
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _pick_port(last: int | None) -> int:
    """The last one while it can be had: what the page remembers (language, theme, drafts) belongs to the address."""
    for port in [*([last] if last else []), *PORTS]:
        if _free(port):
            return port
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _known() -> dict[str, Any] | None:
    """The address and the mark of the server as it was last started."""
    definition = service.read_definition(service_name())
    if definition is None:
        return None
    args = [str(arg) for arg in definition["serve_args"]]
    port = int(args[args.index("--port") + 1])
    env = definition.get("env") or {}
    return {"port": port, "url": f"http://127.0.0.1:{port}", "instance": env.get(INSTANCE_ENV), "env": env}


def _state(known: dict[str, Any] | None) -> dict[str, Any] | None:
    """What our own server says; None when it does not answer or another program does."""
    if not known:
        return None
    state = _ask(known["url"], "/api/live/app")
    return state if state and known["instance"] and state.get("instance") == known["instance"] else None


def _this_build() -> str:
    return f"{package_version() or 'dev'} {build_id() or ''}".strip()


def open_app() -> dict[str, Any]:
    """See that the server runs, this installation's one, and say where."""
    name, known = service_name(), _known()
    if service.is_running(name):
        state = _wait_for(known) if _settings().get("build") == _this_build() else None
        if state is not None:
            if state["winding_down"]:
                _ask(known["url"], "/api/live/app/winding-down", {"on": False})
            return _opened(known)
        if not service.stop(name):  # an older version, or one that does not answer
            return {"ok": False, "message": say("no_answer", log=data_dir() / "logs" / "service.log")}
    port = _pick_port(known["port"] if known else None)
    env = {key: value for key, value in os.environ.items() if key.startswith("BSWAT_APP_") or key == "MA_DISABLE_MOCK"}
    service.write_definition(
        name, ["--port", str(port), "--data-dir", str(data_dir())],
        {"MA_DISABLE_MOCK": "1", **env, INSTANCE_ENV: secrets.token_urlsafe(16)},
        data_dir() / "logs", git_dir=program_dir() / "git",
    )
    _remember(build=_this_build())
    if "sign_in" not in _settings():
        set_sign_in(not os.environ.get("BSWAT_APP_NO_SIGN_IN"))
    service.start(name)
    known = _known()
    if _wait_for(known, START_TIMEOUT_SEC) is None:
        return {"ok": False, "message": say("no_answer", log=data_dir() / "logs" / "service.log")}
    return _opened(known)


def _opened(known: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "url": f"{known['url']}/app/", "origin": known["url"], "sign_in": signs_in()}


def _wait_for(known: dict[str, Any] | None, seconds: float = 20.0) -> dict[str, Any] | None:
    name, deadline, seen = service_name(), time.monotonic() + seconds, False
    while True:
        if state := _state(known):
            return state
        running = service.is_running(name)
        seen = seen or running
        if time.monotonic() > deadline or (seen and (not running or service.read_state(name).get("failures", 0) >= 2)):
            return None
        time.sleep(0.25)


def status() -> dict[str, Any]:
    known = _known()
    state = _state(known) if service.is_running(service_name()) else None
    return {"ok": True, "running": state is not None, "sign_in": signs_in(), **(state or {"busy": False, "tasks": 0}),
            "question": f"{_what_runs(state)}\n\n{say('answers')}" if state and state["busy"] else "",
            "cut_off": f"{_what_runs(state)}{say('cut_off')}" if state and state["busy"] else ""}


def _what_runs(state: dict[str, Any]) -> str:
    tasks, planning, other = state["tasks"], state["planning"], state["other"]
    if _chinese():
        parts = [f"有 {tasks} 个任务在跑" if tasks else "", "规划者正在工作" if planning else "", f"有 {other} 项检查或交付没做完" if other else ""]
        return "现在" + "，".join(p for p in parts if p) + "。"
    parts = [f"{tasks} {'task is' if tasks == 1 else 'tasks are'} running" if tasks else "",
             "the orchestrator is working" if planning else "", f"{other} checks or deliveries are not finished" if other else ""]
    text = ", ".join(p for p in parts if p)
    return text[0].upper() + text[1:] + "."


def wind_down(on: bool) -> dict[str, Any]:
    known = _known()
    state = _ask(known["url"], "/api/live/app/winding-down", {"on": on}) if _state(known) else None
    return {"ok": state is not None, "busy": bool(state and state["busy"])}


def stop() -> dict[str, Any]:
    return {"ok": service.stop(service_name())}


# ---- starting at sign-in: the window program, which shows only its tray icon then


def _sign_in_command() -> list[str]:
    return [str(program_dir() / "BrainSwat.exe"), "--hidden"]


def signs_in() -> bool:
    return service.starts_at_sign_in(service_name())


def set_sign_in(on: bool) -> dict[str, Any]:
    if on:
        service.enable_at_sign_in(service_name(), _sign_in_command())
    else:
        service.disable_at_sign_in(service_name())
    _remember(sign_in=on)
    return {"ok": True, "sign_in": signs_in()}


# ---- updates


def _order(version: str) -> tuple[Any, ...]:
    """`0.6.0b2` < `0.6.0`; enough for our own version numbers."""
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?", version)
    if not match:
        return ()
    major, minor, patch, stage, number = match.groups()
    return (int(major), int(minor), int(patch), {"a": 0, "b": 1, "rc": 2, None: 3}[stage], int(number or 0))


def _fetch(url: str, limit: int) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "BrainSwat"}), timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise OSError("the answer is too large")
    return data


def check_update() -> dict[str, Any]:
    """The newest release that brings an installer, when it is newer than this one."""
    try:
        releases = json.loads(_fetch(RELEASES, 4_000_000))
        found = [(match[1], release["tag_name"]) for release in releases if not release.get("draft")
                 for asset in release.get("assets", []) if (match := SETUP.fullmatch(asset.get("name", "")))]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"ok": False, "message": say("no_check")}
    newest = max(found, key=lambda item: _order(item[0]), default=None)
    if newest is None or _order(newest[0]) <= _order(package_version() or "") or newest[1] != f"v{newest[0]}":
        return {"ok": True, "version": None, "message": say("newest")}
    now = package_version()
    return {"ok": True, "version": newest[0], "message": (
        f"可以从 {now} 更新到 {newest[0]}。更新时会停一下后台服务，数据会先备份。" if _chinese()
        else f"{now} can be updated to {newest[0]}. The background service stops for a moment; your data is backed up first.")}


def get_update(version: str) -> dict[str, Any]:
    """Download the installer and compare it with the release's checksum file."""
    if not _order(version):
        raise ValueError("not a version")
    name = f"BrainSwat-{version}-setup.exe"
    folder = app_dir() / "updates"
    try:
        sums = _fetch(f"{DOWNLOADS}v{version}/SHA256SUMS", 100_000).decode("utf-8", "replace")
        wanted = next((parts[0].lower() for line in sums.splitlines()
                       if len(parts := line.split()) == 2 and parts[1].lstrip("*") == name), None)
        content = _fetch(f"{DOWNLOADS}v{version}/{name}", MAX_SETUP_BYTES) if wanted else b""
    except OSError:
        return {"ok": False, "message": say("no_check")}
    if not wanted or hashlib.sha256(content).hexdigest() != wanted:
        return {"ok": False, "message": say("bad_download")}
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("BrainSwat-*-setup.exe"):
        old.unlink(missing_ok=True)
    (folder / name).write_bytes(content)
    return {"ok": True, "installer": str(folder / name)}


# ---- notifications: the server says what is new, the window program shows it while none of its windows is in front


def _news() -> Iterator[dict[str, Any]]:
    """What there is to tell, as it comes up; never ends. Looks at each round where the server is: it may have been
    started again at another address."""
    rest = 0.0
    while True:
        try:
            known = _known()
        except ValueError:
            known = None
        answer = _ask(known["url"], "/api/live/app/news", {"instance": known["instance"], "lang": "zh" if _chinese() else "en"},
                      timeout=NEWS_WAIT_SEC + 15) if known and known["instance"] else None
        if answer and answer.get("news"):
            yield answer["news"]
        rest = 1.0 if answer is not None else min(max(rest * 2, 1.0), 30.0)
        time.sleep(rest)


def watch() -> dict[str, Any]:
    """Ends with the window program: its end of our input closes then, also when it crashed."""
    def ended() -> None:
        sys.stdin.buffer.read()
        os._exit(0)  # the question for news may still be open

    threading.Thread(target=ended, daemon=True).start()
    _tell_windows_our_name()
    for news in _news():
        print(json.dumps(news), flush=True)
    return {"ok": True}


def app_id() -> str:
    name = os.environ.get("BSWAT_APP_NAME")
    return f"{APP_ID}.{name}" if name else APP_ID


def _name_key() -> str:
    return rf"Software\Classes\AppUserModelId\{app_id()}"


def _tell_windows_our_name() -> None:
    """The name and the icon on our notifications. Written at each start, so they are right after a move or an update."""
    if os.name != "nt":
        return
    import winreg

    name = os.environ.get("BSWAT_APP_NAME")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _name_key()) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, f"BrainSwat ({name})" if name else "BrainSwat")
        winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, str(program_dir() / "BrainSwat.png"))


def _take_our_name_back() -> None:
    if os.name != "nt":
        return
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _name_key())
    except FileNotFoundError:
        pass


def windows_shows_none() -> bool:
    """The user has switched notifications off in Windows, all of them or ours. Read only: it is theirs to change."""
    if os.name != "nt":
        return False
    import winreg

    base = r"Software\Microsoft\Windows\CurrentVersion"
    for path, value in ((rf"{base}\PushNotifications", "ToastEnabled"), (rf"{base}\Notifications\Settings\{app_id()}", "Enabled")):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                if winreg.QueryValueEx(key, value)[0] == 0:
                    return True
        except OSError:
            pass  # never set: they are shown
    return False


# ---- called by the uninstaller


def uninstall() -> dict[str, Any]:
    """Stop the server and take away what starts it. The data stays; the uninstaller asks about it.

    The Node.js that BrainSwat got for itself, and the agents installed with it, are programs and go in any case. Windows'
    installer could not delete them with the data: their paths are too long for it."""
    from ma_worker import private_node

    name = service_name()
    stopped = service.stop(name)
    service.disable_at_sign_in(name)
    _take_our_name_back()
    if stopped:
        service.remove_definition(name)
        worker = data_dir() / "local_worker"
        _end_all(private_node.folder(worker))  # a sign-in left open in a terminal
        private_node.remove(worker)
    return {"ok": stopped, "data": str(app_dir())}


def make_way() -> dict[str, Any]:
    """Before the program's files are replaced or removed: stop the server, then end whatever still runs from them.

    That is the window program and the tool servers of agent sessions left open in a terminal; Windows replaces no
    file that is in use."""
    if not service.stop(service_name()):
        return {"ok": False}
    return {"ok": _end_all(program_dir())}


def _end_all(folder: Path) -> bool:
    """End whatever runs from `folder`. True when nothing does any more."""
    for pid in _running_from(folder):
        _end(pid)
    deadline = time.monotonic() + 10
    while (left := _running_from(folder)) and time.monotonic() < deadline:
        time.sleep(0.2)
    return not left


def _running_from(folder: Path) -> list[int]:
    """The processes whose program lies in `folder`, without this one."""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    import win32process

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    inside = os.path.normcase(str(folder.resolve())) + os.sep
    found = []
    for pid in win32process.EnumProcesses():
        handle = pid and pid != os.getpid() and kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        name, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)) and os.path.normcase(name.value).startswith(inside):
            found.append(pid)
        kernel.CloseHandle(handle)
    return found


def _end(pid: int) -> None:
    import win32api

    try:
        handle = win32api.OpenProcess(1, False, pid)  # PROCESS_TERMINATE
        win32api.TerminateProcess(handle, 0)
    except win32api.error:
        pass  # it ended by itself, or is not ours to end; the caller looks again


# ---- which Git the server and the agents use


def with_git(env: dict[str, str], git_dir: Path) -> dict[str, str]:
    """The user's own Git, which holds their sign-ins; the one we bring when theirs is missing, too old or incomplete."""
    if not (git_dir / "cmd").is_dir() or _git_is_fine(env):
        return env
    path = next((key for key in env if key.upper() == "PATH"), "PATH")
    # First, not last: an old Git of theirs would be found before it.
    return {**env, path: os.pathsep.join(part for part in (str(git_dir / "cmd"), env.get(path, "")) if part)}


def _git_is_fine(env: dict[str, str]) -> bool:
    options: dict[str, Any] = {"env": env, "capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace",
                               "timeout": 20, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    import shutil

    git = shutil.which("git", path=next((value for key, value in env.items() if key.upper() == "PATH"), ""))
    if not git:
        return False
    try:
        version = re.search(r"(\d+)\.(\d+)", subprocess.run([git, "--version"], **options).stdout)
        where = subprocess.run([git, "--exec-path"], **options).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(version and (int(version[1]), int(version[2])) >= MIN_GIT and where
                and any((Path(where) / file).is_file() for file in ("git-http-backend.exe", "git-http-backend")))


ACTIONS = {
    "words": lambda _: {
        "ok": True, "words": {key: say(key) for key, value in WORDS.items() if "{" not in value[0]},
        "sign_in": signs_in(), "webview": str(app_dir() / "webview"), "app_id": app_id(),
    },
    "open": lambda _: open_app(),
    "status": lambda _: status(),
    "wind-down": lambda value: wind_down(value == "on"),
    "stop": lambda _: stop(),
    "watch": lambda _: watch(),
    "sign-in": lambda value: set_sign_in(value == "on"),
    "check-update": lambda _: check_update(),
    "get-update": lambda value: get_update(value or ""),
    "is-busy": lambda _: {**status(), "ok": True},
    "make-way": lambda _: make_way(),
    "uninstall": lambda _: uninstall(),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ma_core.desktop")
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("value", nargs="?")
    args = parser.parse_args(argv)
    try:
        answer = ACTIONS[args.action](args.value)
    except Exception as exc:  # noqa: BLE001 - the window has nothing but this line to show
        answer = {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(answer), flush=True)  # ASCII only: a pipe has the system's code page
    if args.action == "is-busy" and answer.get("busy"):
        return BUSY
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
