"""Opening a project's folder in the file manager: which folder, for whom, and with which command."""

from __future__ import annotations

import hashlib
import os
from types import SimpleNamespace

import httpx
import pytest

from helpers import sample_project_cfg
from ma_core import folder_launch
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_folder

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def opened(monkeypatch):
    calls: list[tuple[list[str], str]] = []
    monkeypatch.setattr(folder_launch, "launch", lambda argv, cwd: calls.append((argv, cwd)))
    monkeypatch.setattr(folder_launch, "open_command", lambda folder: (["files", folder], folder))
    monkeypatch.setattr(folder_launch, "editor", lambda: ("VS Code", ["code"]))
    monkeypatch.setattr(live_folder, "_windows_desktop_name", lambda: None)
    return calls


@pytest.fixture
def app(tmp_path, opened):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    app.state.embedded_worker = SimpleNamespace(config=SimpleNamespace(node_id="here"))
    app.state.scheduler.register_project(sample_project_cfg("demo"))
    return app


def browser(app, client=("127.0.0.1", 1)):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=client), base_url="http://localhost")


async def test_only_the_recorded_folder_opens_and_only_for_a_browser_on_this_computer(app, opened, tmp_path, monkeypatch):
    folder = tmp_path / "shop, old"
    folder.mkdir()
    source = {"kind": "local_dir", "path": str(folder), "is_git": True, "commit": None}
    monkeypatch.setattr(app.state.scheduler, "project_source", lambda _id: source)
    url = "/api/live/projects/demo/folder"
    async with browser(app) as page:
        assert (await page.get(url)).json() == {"path": str(folder), "can_open": True, "editor": "VS Code"}
        assert (await page.post(f"{url}/open", json={"path": "/etc"})).json() == {"opened": str(folder)}
        assert opened == [(["files", str(folder)], str(folder))]
        assert (await page.post(f"{url}/open", headers={"Origin": "http://evil.example"})).status_code == 403

        # A folder imported through the server's own machine counts, one on another machine does not.
        source.update(kind="node_dir", node_id="here")
        assert (await page.get(url)).json()["can_open"] is True
        source["node_id"] = "elsewhere"
        assert (await page.get(url)).json() == {"path": str(folder), "can_open": False, "editor": None}
        assert (await page.post(f"{url}/open")).status_code == 409

        source.update(kind="local_dir", path=str(tmp_path / "gone"))
        assert (await page.post(f"{url}/open")).status_code == 409
        assert not (tmp_path / "gone").exists()
        source.clear()
        assert (await page.get(url)).json() == {"path": None, "can_open": False, "editor": None}
    assert len(opened) == 1


async def test_a_browser_elsewhere_cannot_open_it(tmp_path, opened, monkeypatch):
    monkeypatch.setenv("BSWAT_TEST_TOKEN", "operator-token-for-this-test")
    app = create_unified_app(
        BrokerConfig(data_dir=tmp_path / "broker", network_mode="lan", dashboard_token_ref="env:BSWAT_TEST_TOKEN"),
        auto_seed_project=False,
    )
    app.state.scheduler.register_project(sample_project_cfg("demo"))
    monkeypatch.setattr(app.state.scheduler, "project_source",
                        lambda _id: {"kind": "local_dir", "path": str(tmp_path), "is_git": False, "commit": None})
    async with browser(app, ("192.0.2.7", 1)) as page:
        page.headers["Authorization"] = "Bearer operator-token-for-this-test"
        assert (await page.get("/api/live/projects/demo/folder")).json()["can_open"] is False
        assert (await page.post("/api/live/projects/demo/folder/open")).status_code == 409
    assert opened == []


def test_the_command_for_each_system(tmp_path, monkeypatch):
    def on(system, release="", **env):
        monkeypatch.setattr(folder_launch.platform, "system", lambda: system)
        monkeypatch.setattr(folder_launch.platform, "release", lambda: release)
        return folder_launch.open_command("/work/a,b", {"PATH": str(tmp_path), **env})

    monkeypatch.setattr(folder_launch, "WSL_EXPLORER", str(tmp_path / "none"))
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".exe")
    assert on("Windows", SystemRoot="C:\\Windows") == (["C:\\Windows\\explorer.exe", "."], "/work/a,b")
    assert on("Darwin")[0] == ["open", "-a", "Finder", "/work/a,b"]
    assert on("Linux", DISPLAY=":0") is None and on("FreeBSD") is None
    names = {name: tmp_path / (f"{name}.exe" if os.name == "nt" else name) for name in ("xdg-open",)}
    names["explorer"] = tmp_path / "explorer.exe"
    for program in names.values():
        program.write_text("")
        program.chmod(0o755)
    assert on("Linux", DISPLAY=":0")[0] == [str(names["xdg-open"]), "/work/a,b"]
    assert on("Linux") is None  # no screen
    # WSL, also in a service whose environment does not name the distribution
    assert on("Linux", "6.6-microsoft-standard-WSL2") == ([str(names["explorer"]), "."], "/work/a,b")


async def test_a_file_of_the_folder_opens_in_a_code_editor(app, opened, tmp_path, monkeypatch):
    folder = tmp_path / "shop"
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "a b.py").write_bytes(b"one\r\ntwo\r\n")
    (folder / ".git").mkdir()
    (folder / ".git" / "config").write_text("")
    (folder / "x.code-workspace").write_text("{}")
    (tmp_path / "secret").write_text("no")
    source = {"kind": "local_dir", "path": str(folder), "is_git": True, "commit": None}
    monkeypatch.setattr(app.state.scheduler, "project_source", lambda _id: source)
    url = "/api/live/projects/demo/folder/edit"
    held = hashlib.sha1(b"blob 8\0one\ntwo\n").hexdigest()
    async with browser(app) as page:
        assert (await page.post(url, json={"path": "src/a b.py", "oid": held})).json() == {"editor": "VS Code", "same": True}
        assert opened == [(["code", os.path.realpath(folder / "src" / "a b.py")], str(folder))]
        assert (await page.post(url, json={"path": "src/a b.py", "oid": "0" * 40})).json()["same"] is False
        opened.clear()
        for path in ("../secret", "/etc/passwd", "src", "src/new.py", ".git/config", ".GIT/config", "x.code-workspace", "src/../../secret", "C:/x", "a\\b"):
            refused = await page.post(url, json={"path": path})
            assert refused.status_code == 409 and path in refused.json()["detail"], path
        assert (await page.post(url, json={"path": "src/a b.py"}, headers={"Origin": "http://evil.example"})).status_code == 403
        assert (await page.post(url, json={"path": "src/a b.py", "oid": "--x"})).status_code == 422
        source.update(kind="node_dir", node_id="elsewhere")
        assert (await page.post(url, json={"path": "src/a b.py"})).status_code == 409
        source.update(kind="local_dir")
        monkeypatch.setattr(folder_launch, "editor", lambda: None)
        assert (await page.post(url, json={"path": "src/a b.py"})).status_code == 409
    assert opened == []


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_link_does_not_lead_out_of_the_folder(tmp_path):
    folder = tmp_path / "shop"
    folder.mkdir()
    (tmp_path / "secret").write_text("no")
    (folder / "real").write_text("yes")
    (folder / "out").symlink_to(tmp_path / "secret")
    (folder / "up").symlink_to(tmp_path)
    (folder / "in").symlink_to(folder / "real")
    assert folder_launch.file_within(str(folder), "out") is None
    assert folder_launch.file_within(str(folder), "up/secret") is None
    assert folder_launch.file_within(str(folder), "in") == str((folder / "real").resolve())


def test_the_editor_of_each_system(tmp_path, monkeypatch):
    def on(system, release="", **env):
        monkeypatch.setattr(folder_launch.platform, "system", lambda: system)
        monkeypatch.setattr(folder_launch.platform, "release", lambda: release)
        return folder_launch.editor({"PATH": str(tmp_path / "bin"), **env})

    monkeypatch.setattr(folder_launch.Path, "home", lambda: tmp_path)
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".cmd")
    nowhere = {"LOCALAPPDATA": str(tmp_path), "SystemRoot": str(tmp_path / "Windows")}
    assert on("Windows", **nowhere) is None and on("Linux", DISPLAY=":0") is None and on("FreeBSD") is None
    notepad = tmp_path / "Windows" / "System32" / "notepad.exe"
    notepad.parent.mkdir(parents=True)
    notepad.write_text("")
    assert on("Windows", **nowhere) == (folder_launch.NOTEPAD, [str(notepad)])
    command = tmp_path / "bin" / ("code.cmd" if os.name == "nt" else "code")
    command.parent.mkdir()
    command.write_text("")
    command.chmod(0o755)
    assert on("Linux", DISPLAY=":0") == ("VS Code", [str(command)]) or os.name == "nt"
    assert on("Linux") is None  # no screen
    # In WSL the command would first download the editor's server part.
    assert on("Linux", "6.6-microsoft-standard-WSL2", DISPLAY=":0") is None
    (tmp_path / ".vscode-server").mkdir()
    assert on("Linux", "6.6-microsoft-standard-WSL2") == ("VS Code", [str(command)]) or os.name == "nt"
    # On Windows never the batch file, always the program
    program = tmp_path / "Code.exe"
    program.write_text("")
    assert on("Windows") == ("VS Code", [str(program)])
    placed = tmp_path / "Programs" / "cursor" / "Cursor.exe"
    placed.parent.mkdir(parents=True)
    placed.write_text("")
    program.unlink()
    assert on("Windows", LOCALAPPDATA=str(tmp_path)) == ("Cursor", [str(placed)])
    (tmp_path / "Applications" / "Cursor.app").mkdir(parents=True)
    assert on("Darwin") == ("Cursor", ["open", "-a", "Cursor"]) or (folder_launch.Path("/Applications/Visual Studio Code.app").is_dir())
