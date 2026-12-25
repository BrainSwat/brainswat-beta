"""The system's own dialog for choosing a folder: for whom it opens, one at a time, and what its end means. And what
is meant by the files and folders that arrive from the file manager. No test opens a real dialog."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys

import httpx
import pytest

from ma_core import folder_dialog
from ma_core.config import BrokerConfig
from ma_core.operator_auth import same_computer
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_open_folder

pytestmark = pytest.mark.anyio
# Waits until the test lets it go on, then answers like zenity: the folder, or 1 for a cancelled dialog.
STAND_IN = """
import os, sys, time
open(sys.argv[1] + ".open", "w").close()
while not os.path.exists(sys.argv[1]): time.sleep(0.01)
said = open(sys.argv[1], encoding="utf-8").read()
sys.stdout.buffer.write(os.fsencode(said) + b"\\n" if said else b"")
sys.exit(0 if said else 1)
"""


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Screen:
    """The dialogs a stand-in showed."""

    def __init__(self, folder) -> None:
        self.folder, self.asked = folder, []

    def command(self, _kind, _program, **asked):
        self.asked.append(asked)
        return [sys.executable, "-c", STAND_IN, str(self.folder / str(len(self.asked)))]

    async def shown(self, number):
        while not (self.folder / f"{number}.open").exists():
            await asyncio.sleep(0.01)

    def answer(self, number, text):
        part = self.folder / f"{number}.part"
        part.write_text(text, encoding="utf-8")
        part.rename(self.folder / str(number))


@pytest.fixture
def screen(tmp_path, monkeypatch):
    (tmp_path / "screen").mkdir()
    screen = Screen(tmp_path / "screen")
    monkeypatch.setattr(folder_dialog, "command", screen.command)
    for module in (folder_dialog, live_open_folder):
        monkeypatch.setattr(module, "available", lambda: ("zenity", "zenity"))
    monkeypatch.setattr(folder_dialog, "window_in_front", lambda: 0)
    return screen


def server(tmp_path, **options):
    return create_unified_app(BrokerConfig(data_dir=tmp_path / "broker", **options), auto_seed_project=False)


def browser(app, client=("127.0.0.1", 1), base_url="http://127.0.0.1:8443", **headers):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=client), base_url=base_url, headers=headers)


async def choose(page, **body):
    return await asyncio.wait_for(page.post("/api/live/folder-dialog", json=body), 30)


async def test_the_chosen_folder_a_cancelled_dialog_and_one_at_a_time(tmp_path, screen):
    app, shop = server(tmp_path), tmp_path / "代码" / "shop & co"
    shop.mkdir(parents=True)
    async with browser(app, Origin="http://127.0.0.1:8443") as page:
        page.headers["X-BSwat-Lang"] = "zh"
        assert (await page.get("/api/live/snapshot")).json()["folder_dialog"] is True
        first = asyncio.create_task(choose(page, start="/nowhere/at/all"))
        await screen.shown(1)
        second = await choose(page)
        assert second.status_code == 409 and "已经打开" in second.json()["detail"]
        assert (await page.get("/api/health")).status_code == 200  # the server goes on meanwhile
        screen.answer(1, str(shop))
        assert (await first).json() == {"path": str(shop)}
        assert screen.asked == [{"title": "选择项目文件夹", "button": "选这个文件夹", "start": "", "owner": 0}]

        # The next one begins beside it, or in the folder that stands in the field; cancelled is no error.
        screen.answer(2, "")
        assert (await choose(page)).json() == {"path": None}
        screen.answer(3, "")
        await choose(page, start=str(shop))
        assert [asked["start"] for asked in screen.asked[1:]] == [str(shop.parent), str(shop)]


async def test_it_begins_beside_the_newest_project_and_never_on_a_network_folder(tmp_path, screen):
    app, shop = server(tmp_path), tmp_path / "code" / "shop"
    shop.mkdir(parents=True)
    (shop / "a.txt").write_text("a")
    async with browser(app) as page:
        made = await page.post("/api/live/projects", json={"project_id": "shop", "source": "path", "path": str(shop)})
        assert made.status_code == 200, made.text
        for number, start in enumerate(("", "\\\\nas\\code", "relative"), 1):
            screen.answer(number, "")
            await choose(page, start=start)
    assert [asked["start"] for asked in screen.asked] == [str(shop.parent)] * 3


async def test_a_dialog_nobody_waits_for_is_closed(tmp_path, screen, monkeypatch):
    dialog, left, shown = folder_dialog.FolderDialog(), False, []

    class Shown(folder_dialog._Shown):
        def __init__(self, *args, **options):
            super().__init__(*args, **options)
            shown.append(self)

    async def gone():
        return left

    monkeypatch.setattr(folder_dialog, "_Shown", Shown)
    asking = asyncio.create_task(dialog.ask(title="", button="", start="", gone=gone))
    await screen.shown(1)
    left = True
    assert await asking is None
    await asyncio.to_thread(shown[0].process.wait, 30)
    # The server stops while one is open: the request is cancelled, and the dialog goes with it.
    left = False
    asking = asyncio.create_task(dialog.ask(title="", button="", start="", gone=gone))
    await screen.shown(2)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await asyncio.to_thread(shown[1].process.wait, 30)
    screen.answer(3, str(tmp_path))
    assert await dialog.ask(title="", button="", start="", gone=gone) == str(tmp_path)


async def test_only_a_page_on_this_computer_gets_it(tmp_path, screen, monkeypatch):
    app = server(tmp_path)
    # Another site, and one whose name was pointed at this computer: the gate lets neither in.
    for options in ({"Origin": "http://evil.example"}, {"base_url": "http://evil.example:8443", "Origin": "http://evil.example:8443"}):
        async with browser(app, **options) as page:
            assert (await choose(page)).status_code == 403
    # A proxy on this computer that asks for somebody elsewhere.
    for options in ({"X-Forwarded-For": "100.64.0.9"}, {"Referer": "https://studio.example/app/"}):
        async with browser(app, **options) as page:
            assert (await page.get("/api/live/snapshot")).json()["folder_dialog"] is False
            refused = await choose(page)
            assert refused.status_code == 409 and "only on the computer" in refused.json()["detail"]

    monkeypatch.setenv("BSWAT_TEST_TOKEN", "operator-token-for-this-test")
    lan = server(tmp_path / "lan", network_mode="lan", dashboard_token_ref="env:BSWAT_TEST_TOKEN")
    signed_in = {"Authorization": "Bearer operator-token-for-this-test"}
    async with browser(lan, client=("192.0.2.7", 1), **signed_in) as page:
        assert (await page.get("/api/live/snapshot")).json()["folder_dialog"] is False
        assert (await choose(page)).status_code == 409
    async with browser(lan) as page:
        assert (await choose(page)).status_code == 401
    assert screen.asked == []
    async with browser(lan, **signed_in) as page:
        assert (await page.get("/api/live/snapshot")).json()["folder_dialog"] is True


async def test_a_computer_without_a_dialog(tmp_path, monkeypatch):
    monkeypatch.setattr(live_open_folder, "available", lambda: None)
    async with browser(server(tmp_path)) as page:
        assert (await page.get("/api/live/snapshot")).json()["folder_dialog"] is False
        assert (await choose(page)).status_code == 409


def test_who_sits_at_this_computer():
    host = {"host": "localhost:8443"}
    assert same_computer("127.0.0.1", host) and same_computer("::1", {"host": "[::1]:8443", "origin": "http://[::1]:8443"})
    assert not same_computer("192.0.2.7", host) and not same_computer("127.0.0.1", {})
    assert not same_computer("127.0.0.1", {**host, "forwarded": "for=192.0.2.7"})
    assert not same_computer("127.0.0.1", {"host": "[broken"})


def test_which_dialog_each_system_has(tmp_path, monkeypatch):
    def on(system, release="", **env):
        monkeypatch.setattr(folder_dialog.platform, "system", lambda: system)
        monkeypatch.setattr(folder_dialog.platform, "release", lambda: release)
        found = folder_dialog.find({"PATH": str(tmp_path), **env})
        return found and found[0]

    monkeypatch.setattr(folder_dialog, "WSL_POWERSHELL", str(tmp_path / "none"))
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".exe")
    for screen in (True, False):
        monkeypatch.setattr(folder_dialog, "_on_a_screen", lambda screen=screen: screen)
        assert on("Windows") == ("windows" if screen else None)
    assert on("Darwin") == "mac" and on("FreeBSD") is None and on("Linux", DISPLAY=":0") is None
    for name in ("zenity", "kdialog"):
        program = tmp_path / (f"{name}.exe" if os.name == "nt" else name)
        program.write_text("")
        program.chmod(0o755)
    assert on("Linux") is None  # no screen
    assert on("Linux", DISPLAY=":0") == "zenity"
    assert on("Linux", WAYLAND_DISPLAY="wayland-0", XDG_CURRENT_DESKTOP="KDE") == "kdialog"
    assert on("Linux", "6.6-microsoft-standard-WSL2", DISPLAY=":0") == "zenity"  # Windows' programs are switched off there
    powershell = tmp_path / "powershell.exe"
    powershell.write_text("")
    powershell.chmod(0o755)
    assert on("Linux", "6.6-microsoft-standard-WSL2") == "wsl"


def test_the_command_for_each_system():
    def of(kind, start="/work/a, b"):
        return folder_dialog.command(kind, "program", title="选择", button="这个’;calc", start=start, owner=7)

    assert of("windows") == ["program", "-P", "-m", "ma_core.folder_dialog", "7", "选择", "这个’;calc", "/work/a, b"]
    assert of("zenity") == ["program", "--file-selection", "--directory", "--title=选择", "--filename=/work/a, b/"]
    assert of("zenity", "") == ["program", "--file-selection", "--directory", "--title=选择"]
    assert of("kdialog") == ["program", "--title", "选择", "--getexistingdirectory", "/work/a, b"]
    assert of("mac")[-2:] == ["选择", "/work/a, b"] and "default location" in " ".join(of("mac"))
    assert "default location" not in " ".join(of("mac", ""))
    # What the operator's folders are called never becomes a part of the script.
    script = of("wsl")[-1]
    assert script.isascii() and base64.b64encode("这个’;calc".encode()).decode() in script
    assert "'" not in folder_dialog._SHARP


def test_what_the_end_of_a_dialog_means():
    chosen = folder_dialog.chosen
    path = "D:\\代码\\shop"
    assert chosen("windows", 0, json.dumps({"path": path}).encode(), b"") == path
    assert chosen("windows", 0, b'{"path": null}', b"") is None
    assert chosen("wsl", 0, base64.b64encode(path.encode()), b"") == path and chosen("wsl", 0, b"", b"") is None
    assert chosen("mac", 0, b"/Users/me/shop/\n", b"") == "/Users/me/shop"
    assert chosen("mac", 1, b"", b"execution error: User canceled. (-128)") is None
    assert chosen("zenity", 0, b"/work/shop\n", b"Gtk-Message: something about a theme") == "/work/shop"
    assert chosen("zenity", 0, b"/\n", b"") == "/"
    assert chosen("zenity", 1, b"", b"Gtk-WARNING: a theme") is None and chosen("kdialog", 1, b"", b"") is None
    for kind, code, out, err in (("windows", 1, b"", b"Traceback\nOSError: no"), ("windows", 0, b"", b""), ("wsl", 1, b"", b"no"),
                                 ("wsl", 0, b"?", b""), ("mac", 1, b"", b"not allowed (-1743)"),
                                 ("zenity", 1, b"", b"cannot open display: :0"), ("kdialog", 134, b"", b"")):
        with pytest.raises(folder_dialog.DialogFailed):
            chosen(kind, code, out, err)


async def test_which_folder_is_meant_by_what_arrives(tmp_path):
    shop = tmp_path / "shop & co" / "商店"
    (shop / "src").mkdir(parents=True)
    (shop / "a.txt").write_text("a")
    subprocess.run(["git", "init", "-q", str(tmp_path / "shop & co" / "site")], check=True)
    async with browser(server(tmp_path)) as page:
        async def arrive(*paths):
            answer = await page.post("/api/live/folders/arrived", json={"paths": [str(path) for path in paths]})
            assert answer.status_code == 200, answer.text
            return answer.json()

        nothing = {"branch": None, "uncommitted": 0, "repositories": [], "error": None}
        assert await arrive(shop) == {"folders": [str(shop)], "file": None, "found": nothing}
        # A file stands for the folder around it; the same folder twice is one.
        assert await arrive(shop / "a.txt", f"{shop}{os.sep}") == {"folders": [str(shop)], "file": "a.txt", "found": nothing}
        assert (await arrive(shop.parent))["found"]["repositories"] == ["site"]
        assert await arrive(shop, shop / "src") == {"folders": [str(shop), str(shop / "src")], "file": None, "found": None}
        # What cannot be a project says so before anything is clicked.
        assert "whole drive" in (await arrive(tmp_path.anchor))["found"]["error"]
        assert "no such folder" in (await arrive(tmp_path / "gone"))["found"]["error"]
        assert "no such folder" in (await arrive("shop"))["found"]["error"]
        assert "commit" in (await arrive(shop.parent / "site"))["found"]["error"].lower()
        assert (await page.post("/api/live/folders/arrived", json={"paths": []})).status_code == 422
        assert (await page.get("/api/live/snapshot")).json()["project_index"] == []  # nothing was opened
