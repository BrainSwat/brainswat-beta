"""Signing in the agents' CLIs from the workbench, with small scripts in place of the real ones."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ma_core import page_launch, terminal_launch
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_sign_in
from ma_worker import discovery, sign_in
from ma_worker.sign_in import SIGN_INS, SignIns, cleaned, page_in

pytestmark = pytest.mark.anyio
posix_only = pytest.mark.skipif(os.name == "nt", reason="the stand-ins are scripts with a #! line")

OAUTH = "https://auth.openai.com/oauth/authorize?redirect_uri=http%3A%2F%2F127.0.0.1%3A1455&state=S3CRET-state-value-0123456789"
PASTE = "https://claude.ai/oauth/authorize?z-paste"
CLAUDE = "https://claude.com/cai/oauth/authorize?redirect_uri=http%3A%2F%2Flocalhost%3A1&state=abc"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A home and a PATH of our own, a browser that only notes the page, and short waits."""
    home, bin_dir = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    opened: list[str] = []
    for name, value in {"CHECK_SEC": 0.1, "STEP_SEC": 0.03, "LINGER_SEC": 0.2, "PRINTED_WAIT_SEC": 0.3, "STOP_SEC": 2.0}.items():
        monkeypatch.setattr(sign_in, name, value)
    # On a busy computer a script may take seconds to start, and a state that is not known starts a sign-in.
    monkeypatch.setattr(discovery, "_CLI_DISCOVERY_TIMEOUT_SEC", 60.0)
    monkeypatch.setattr(page_launch, "open_page", lambda url: not opened.append(url))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # the home on Windows
    for name in ("CODEX_HOME", "DSH_HOME", "DEEPSEEK_API_KEY", "BROWSER", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]))

    def cli(name: str, body: str) -> None:
        """`body` runs for the sign-in; asked for its state, the script says whether `<home>/in` exists."""
        script = bin_dir / name
        status = {"codex": "'Logged in using ChatGPT' if signed else 'Not logged in'",
                  "claude": "'{\"loggedIn\": true}' if signed else '{\"loggedIn\": false}'"}.get(name, "'?'")
        script.write_text(
            f"#!{sys.executable}\nimport os, subprocess, sys, time\nfrom pathlib import Path\nhome = Path.home()\n"
            f"signed = (home / 'in').exists()\nif 'status' in sys.argv: print({status}); sys.exit(0 if signed else 1)\n"
            "(home / 'pid').write_text(str(os.getpid()))\n" + body, encoding="utf-8")
        script.chmod(0o755)

    return SimpleNamespace(home=home, cli=cli, opened=opened)


async def until(check, seconds: float = 15.0):
    for _ in range(int(seconds / 0.03)):
        if found := check():
            return found
        await asyncio.sleep(0.03)
    raise AssertionError("it did not happen in time")


def alive(home: Path, name: str = "pid") -> bool:
    """Whether it still runs. One that has ended answers a signal too, until the system has collected it."""
    pid = int((home / name).read_text())
    try:
        os.kill(pid, 0)
        if not Path("/proc/self/stat").exists():  # macOS
            return True
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except (ProcessLookupError, FileNotFoundError):
        return False


WAIT_FOR_OK = "while not (home / 'ok').exists(): time.sleep(.02)\n(home / 'in').write_text('')\n"
OPEN = "subprocess.run([os.environ['BROWSER'], '{}'])\n"


@posix_only
async def test_the_page_is_opened_and_the_sign_in_noticed(world):
    world.cli("codex", OPEN.format(OAUTH) + f"print('visit {OAUTH}', flush=True)\n" + WAIT_FOR_OK)
    told: list[str] = []
    signs = SignIns(told.append, Path())
    await signs.start("codex", "page")
    now = await until(lambda: (v := signs.view("codex"))["state"] == "waiting" and v)
    assert (now["link"], now["opened"], world.opened) == (OAUTH, True, [OAUTH])
    first = signs.jobs["codex"]
    await signs.start("codex", "page")  # a second click does not start a second one
    assert signs.jobs["codex"] is first
    assert await signs.reopen("codex") and world.opened == [OAUTH, OAUTH]
    (world.home / "ok").write_text("")
    now = await until(lambda: (v := signs.view("codex"))["state"] == "done" and v)
    await until(lambda: told)  # a moment after the state
    assert now["link"] is None and told == ["codex"] and not alive(world.home)
    signed_in_at = signs.signed_in_at.pop("codex")
    assert signed_in_at.endswith("Z")
    # Signed in by now: another click starts nothing, unless its service refuses that sign-in.
    (world.home / "pid").unlink()
    await signs.start("codex", "page")
    await until(lambda: signs.view("codex")["state"] == "done")
    assert not (world.home / "pid").exists() and not signs.signed_in_at
    await signs.start("codex", "page", again=True)
    await until(lambda: len(told) == 3)  # a moment after the state
    assert signs.view("codex")["state"] == "done" and "codex" in signs.signed_in_at
    assert (world.home / "pid").exists() and told == ["codex"] * 3


@posix_only
async def test_the_address_that_ends_on_a_code_to_paste_is_never_offered(world):
    world.cli("claude", f"print('visit {PASTE}', flush=True)\n" + OPEN.format(CLAUDE) + "time.sleep(60)\n")
    signs = SignIns(lambda cli: None, Path())
    await signs.start("claude_code", "page")
    now = await until(lambda: (v := signs.view("claude_code"))["state"] == "waiting" and v)
    assert now["link"] == CLAUDE and world.opened == [CLAUDE]
    world.cli("claude", f"print('visit {PASTE}', flush=True)\ntime.sleep(60)\n")
    await signs.cancel("claude_code")
    await signs.start("claude_code", "page")
    now = await until(lambda: (v := signs.view("claude_code"))["state"] == "waiting" and v)
    assert (now["link"], now["opened"], len(world.opened)) == (None, False, 1)
    await signs.close()


@posix_only
async def test_what_went_wrong_is_told_without_addresses_and_codes(world, caplog, capfd):
    world.cli("codex", f"print('Error: request to {OAUTH} failed: connection refused (ABCD-12345)')\nsys.exit(1)\n")
    signs = SignIns(lambda cli: None, Path())
    await signs.start("codex", "page")
    now = await until(lambda: (v := signs.view("codex"))["state"] == "failed" and v)
    assert (now["reason"], now["said"]) == ("network", "Error: request to … failed: connection refused (…)")
    # Finished without signing in, whatever its exit code says.
    world.cli("codex", "sys.exit(0)\n")
    await signs.start("codex", "page")
    assert (await until(lambda: (v := signs.view("codex"))["state"] == "failed" and v))["reason"] == "ended"
    captured = capfd.readouterr()
    assert "S3CRET" not in caplog.text + captured.out + captured.err


@posix_only
async def test_a_page_elsewhere_is_not_shown_and_a_missing_one_is_said(world, monkeypatch):
    monkeypatch.setattr(sign_in, "PAGE_WAIT_SEC", 0.6)
    world.cli("codex", OPEN.format("https://evil.example/oauth/authorize") + "print('http://auth.openai.com/x', flush=True)\ntime.sleep(60)\n")
    signs = SignIns(lambda cli: None, Path())
    await signs.start("codex", "page")
    now = await until(lambda: (v := signs.view("codex"))["state"] == "failed" and v)
    assert (now["reason"], now["link"], world.opened) == ("no_page", None, [])
    await until(lambda: not alive(world.home))


@posix_only
@pytest.mark.parametrize("how", ["cancel", "too_old", "unseen", "close"])
async def test_nothing_keeps_running(world, monkeypatch, how):
    child = "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n(home / 'child').write_text(str(p.pid))\n"
    world.cli("codex", child + OPEN.format(OAUTH) + "time.sleep(60)\n")
    signs = SignIns(lambda cli: None, Path())
    await signs.start("codex", "page")
    await until(lambda: signs.view("codex")["state"] == "waiting")
    assert alive(world.home) and alive(world.home, "child")
    if how == "cancel":
        await signs.cancel("codex")
        assert signs.view("codex") is None
    elif how == "close":
        await signs.close()
    else:
        monkeypatch.setattr(sign_in, {"too_old": "TOTAL_SEC", "unseen": "UNSEEN_SEC"}[how], 0.0)
        await until(lambda: signs.jobs["codex"].state == "failed")
        assert signs.jobs["codex"].reason == "expired"
    await until(lambda: not alive(world.home) and not alive(world.home, "child"))


@posix_only
async def test_the_token_of_deepseeks_page_stays_here(world):
    world.cli("dsh", "print('dsh web: http://127.0.0.1:4123/?token=t0p', flush=True)\n(home / 'argv').write_text(' '.join(sys.argv[1:]))\ntime.sleep(60)\n")
    signs = SignIns(lambda cli: None, Path())
    await signs.start("dsh", "page")
    now = await until(lambda: (v := signs.view("dsh"))["state"] == "waiting" and v)
    assert world.opened == ["http://127.0.0.1:4123/?token=t0p"] and "t0p" not in str(now) + repr(signs.jobs["dsh"])
    assert now["link"] is None and now["can_reopen"] and (world.home / "argv").read_text() == "web --no-open --port 0"
    store = world.home / ".dsh" / ".credentials.yaml"
    store.parent.mkdir()
    store.write_text("version: 1\nrecords:\n  client-connection/browser-session:\n    kind: x\n")
    await asyncio.sleep(0.3)  # the page itself leaves this record
    assert signs.view("dsh")["state"] == "waiting"
    store.write_text(store.read_text() + "  deepseek-account-platform/default:\n    kind: x\n")
    await until(lambda: signs.view("dsh")["state"] == "done")
    await until(lambda: not alive(world.home))


def test_a_replaced_deepseek_login_is_told_from_the_same_one(world):
    store = world.home / ".dsh" / ".credentials.yaml"
    store.parent.mkdir()
    store.write_text("version: 1\nrefs:\n  DEEPSEEK_API_KEY: one\nrecords:\n  a/b:\n    kind: x\n")
    before = discovery.dsh_login_mark()
    store.write_text(store.read_text().replace("kind: x", "kind: y"))
    assert discovery.dsh_login_mark() == before
    store.write_text(store.read_text().replace("one", "two"))
    assert discovery.dsh_login_mark() != before


async def test_a_terminal_window_runs_the_command_people_type(world, monkeypatch):
    ran: list[list[str]] = []
    monkeypatch.setattr(terminal_launch, "terminal_argv", lambda argv, cwd: argv)
    monkeypatch.setattr(terminal_launch, "launch", ran.append)
    state = {"now": "logged_out"}
    monkeypatch.setattr(discovery, "_login_state", lambda cli, path: state["now"])
    signs = SignIns(lambda cli: None, Path())
    await signs.start("agy", "terminal")
    await until(lambda: signs.view("agy")["state"] == "waiting")
    state["now"] = "logged_in"
    await until(lambda: signs.view("agy")["state"] == "done")
    await signs.start("opencode", "page")  # it has no page of its own, and nobody can tell how it ended
    await until(lambda: signs.view("opencode")["state"] == "opened")
    assert ran == [["agy", "login"], ["opencode", "auth", "login"]]

    def none(argv, cwd):
        raise terminal_launch.TerminalUnavailable("no terminal here")

    monkeypatch.setattr(terminal_launch, "terminal_argv", none)
    state["now"] = "logged_out"
    await signs.start("agy", "terminal")
    now = await until(lambda: (v := signs.view("agy"))["state"] == "failed" and v)
    assert (now["reason"], now["said"]) == ("terminal", "no terminal here")


def test_only_expected_pages_count():
    codex, dsh = SIGN_INS["codex"], SIGN_INS["dsh"]
    assert page_in(f"go to \x1b[94m{OAUTH}\x1b[39m now", codex) == OAUTH
    for other in ("http://auth.openai.com/x", "https://auth.openai.com.evil.example/x", "https://u" "@auth.openai.com/x",
                  "https://auth.openai.com:444/x", "http://127.0.0.1:1/x"):
        assert page_in(other, codex) == ""
    assert page_in("http://127.0.0.1:41/?token=a", dsh) and not page_in("http://10.0.0.1:41/?token=a https://x.example/", dsh)
    assert cleaned("") == "" and cleaned("first\n\x1b[31mInvalid key sk-" "abcdefghijklmnopqrstuvwxyz0123\x1b[0m\n") == "Invalid key …"


@pytest.mark.parametrize(("config", "env", "state"), [
    ('model_provider = "x"\n[model_providers.x]\nenv_key = "X_KEY"\n', {"X_KEY": "k"}, "logged_in"),
    ('model_provider = "x"\n[model_providers.x]\nenv_key = "X_KEY"\n', {}, "logged_out"),
    ('model_provider = "x"\n[model_providers.x]\nbase_url = "http://localhost:1"\n', {}, "logged_in"),
    ('model_provider = "x"\n[model_providers.x]\nrequires_openai_auth = true\n', {}, "logged_out"),
    ('model_provider = "openai"\n', {}, "logged_out"), ("[broken", {}, "logged_out"),
])
def test_codex_with_a_provider_of_its_own_needs_no_sign_in(tmp_path, monkeypatch, config, env, state):
    (tmp_path / "config.toml").write_text(config)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("X_KEY", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(discovery.subprocess, "run", lambda argv, **kw: discovery.subprocess.CompletedProcess(argv, 1, "", "Not logged in"))
    assert discovery._login_state("codex", "codex") == state


def test_which_program_opens_a_page(monkeypatch):
    url = "https://auth.openai.com/a?b=c&d=e"
    monkeypatch.setattr(page_launch.shutil, "which", lambda name, path=None: name if path != "/none" or "/" in name else None)
    monkeypatch.setattr(page_launch.platform, "release", lambda: "6.1.0")
    monkeypatch.setattr(page_launch.platform, "system", lambda: "Linux")
    assert page_launch.page_command(url, {"PATH": "/bin", "DISPLAY": ":0"}) == ["xdg-open", url]
    assert page_launch.page_command(url, {"PATH": "/bin"}) is None
    windows = ["url.dll,FileProtocolHandler", url]
    assert page_launch.page_command(url, {"PATH": "/none", "WSL_DISTRO_NAME": "Ubuntu"}) == [page_launch.WSL_RUNDLL, *windows]
    monkeypatch.setattr(page_launch.platform, "system", lambda: "Windows")
    assert page_launch.page_command(url, {"SystemRoot": "D:\\Win"}) == ["D:\\Win\\System32\\rundll32.exe", *windows]
    monkeypatch.setattr(page_launch.platform, "system", lambda: "Darwin")
    assert page_launch.page_command(url, {}) == ["/usr/bin/open", url]


# --- the routes ---


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(live_sign_in, "_windows_desktop_name", lambda: None)
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    app.state.embedded_worker = SimpleNamespace(config=SimpleNamespace(node_id="here"), signed_in=lambda cli: None)
    return app


def browser(app, client=("127.0.0.1", 1), **headers):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=client), base_url="http://localhost",
                             headers={"Origin": "http://localhost", **headers})


async def test_only_the_workbench_on_this_computer_starts_a_sign_in_and_only_a_known_one(app, monkeypatch):
    started: list[tuple] = []

    async def start(cli, way, *, again=False):
        started.append((cli, way, again))

    monkeypatch.setattr(app.state.sign_ins, "start", start)
    async with browser(app) as page:
        got = await page.get("/api/live/sign-in")
        assert got.headers["cache-control"] == "no-store" and got.json()["here"] is True
        assert got.json()["clis"]["codex"] == {
            "command": "codex login", "without_browser": "codex login --device-auth", "terminal_only": False, "now": None, "signed_in_at": None,
        }
        assert (await page.post("/api/live/sign-in/codex")).json() == {"now": None}
        assert (await page.post("/api/live/sign-in/dsh", json={"way": "terminal", "again": True})).status_code == 200
        assert started == [("codex", "page", False), ("dsh", "terminal", True)]
        assert (await page.post("/api/live/sign-in/bash")).status_code == 404
        for body in ({"command": "rm"}, {"way": "/bin/sh"}, {"link": "https://x.example"}):
            assert (await page.post("/api/live/sign-in/codex", json=body)).status_code == 422
        assert (await page.post("/api/live/sign-in/codex/page")).status_code == 409  # nothing to open
        for other in ("", "/page", "/cancel"):
            assert (await page.post(f"/api/live/sign-in/codex{other}", headers={"Origin": "http://evil.example"})).status_code in (401, 403)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)), base_url="http://localhost") as program:
        assert (await program.post("/api/live/sign-in/codex")).status_code == 401
    assert len(started) == 2


async def test_a_browser_elsewhere_is_told_why_not(app, monkeypatch):
    app.state.sign_ins.jobs["codex"] = sign_in.Job("codex", "page", state="waiting", page=OAUTH)
    app.state.embedded_worker = None
    async with browser(app) as page:
        got = (await page.get("/api/live/sign-in")).json()
        assert (got["here"], got["clis"]["codex"]["now"]) == (False, None) and "computer that runs" in got["why_not"]
        assert (await page.post("/api/live/sign-in/codex")).status_code == 409


async def test_signed_in_counts_once_the_computer_has_reported_it(app, monkeypatch):
    # An agent that talks ACP goes by its program.
    tools = {"codex": {"executor_type": "codex", "binary": "codex", "login_state": "logged_out"},
             "codebuddy": {"executor_type": "acp", "binary": "codebuddy", "login_state": "logged_out"}}
    monkeypatch.setattr(app.state.scheduler, "list_nodes_overview", lambda: [{"node_id": "here", "discovered_tools": list(tools.values())}])
    for cli in tools:
        app.state.sign_ins.jobs[cli] = sign_in.Job(cli, "page")
        app.state.sign_ins.jobs[cli].end("done")

    async def states(page):
        clis = (await page.get("/api/live/sign-in")).json()["clis"]
        return [clis[cli]["now"]["state"] for cli in tools]

    async with browser(app) as page:
        assert await states(page) == ["checking", "checking"]
        tools["codex"]["login_state"] = "logged_in"
        assert await states(page) == ["done", "checking"]
        tools["codebuddy"]["login_state"] = "logged_in"
        assert await states(page) == ["done", "done"]
