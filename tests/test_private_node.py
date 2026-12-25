"""BrainSwat's own Node.js for the agents from npm: which one, how it is checked and unpacked, who gets to see it."""

import asyncio
import hashlib
import http.server
import io
import json
import os
import shutil
import sys
import tarfile
import threading
import zipfile
from pathlib import Path

import httpx
import pytest

from ma_core import desktop, terminal_launch
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.messages import english
from ma_core.serve import create_unified_app
from ma_studio import prober
from ma_worker import brain_turns, cli_install, discovery, private_node, sign_in, workbuddy
from ma_worker.adapters.acp_adapter import AcpAdapter
from ma_worker.adapters.base import ExecutionInvocation
from ma_worker.adapters.dsh_adapter import DshAdapter
from ma_worker.daemon import WorkerDaemon

WINDOWS = os.name == "nt"
posix_only = pytest.mark.skipif(WINDOWS, reason="the stand-in for node is a script, which no node.exe can be")
LISTED, SUFFIX = ("win-x64-zip", "win-x64.zip") if WINDOWS else ("linux-x64", "linux-x64.tar.gz")
ANY = {"files": [LISTED], "lts": "Krypton"}

# What `node` does in these tests: say its version, be npm, or run an agent, which prints what it sees.
NODE = '''
import json, os, sys
from pathlib import Path
version, args = sys.argv[1], sys.argv[2:]
if args == ["--version"]:
    print(version)
elif args[0].endswith("npm-cli.js"):
    Path(os.environ["NPM_LOG"]).open("a").write(json.dumps({"args": args[1:], "path": os.environ["PATH"], "node": version}) + "\\n")
    if os.environ.get("NPM_FAILS"):
        sys.exit("npm error code ENOTFOUND")
    Path(args[args.index("--cache") + 1]).mkdir(exist_ok=True)
    package = Path(args[args.index("--prefix") + 1]) / "lib/node_modules" / args[-1]
    (package / "lib").mkdir(parents=True, exist_ok=True)
    (package / "lib/bin.js").touch()
    (package / "package.json").write_text(json.dumps({
        "name": args[-1], "bin": {"dsh": "lib/bin.js", "codebuddy": "lib/bin.js"}, "engines": {"node": os.environ.get("ENGINES", ">=20")},
    }))
elif args[1:] == ["--version"]:
    print(os.environ.get("AGENT_VERSION", "1.0.0"))
else:
    print(json.dumps({"args": args[1:], "path": os.environ["PATH"], "node": version}))
'''


@pytest.fixture(params=["asyncio"])
def anyio_backend(request):
    return request.param


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A stand-in for nodejs.org: `files` maps a path to what is answered, a pair with the length it claims."""
    files: dict[str, bytes | tuple[bytes, int]] = {}
    asked: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            answer = files.get(self.path)
            if isinstance(answer, str):
                self.send_response(302)
                self.send_header("Location", answer)
                self.end_headers()
                return
            body, size = answer if isinstance(answer, tuple) else (answer or b"", len(answer or b""))
            self.send_response(200 if answer is not None else 404)
            self.send_header("Content-Length", str(size))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setattr(private_node, "DIST", f"http://127.0.0.1:{server.server_port}/dist")
    monkeypatch.setattr(private_node, "_build", lambda: (LISTED, SUFFIX))
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    if WINDOWS:
        monkeypatch.setattr(private_node, "_try_it", lambda node, name: None)
    private_node.use(tmp_path / "root")
    files["asked"] = asked
    yield files
    server.shutdown()
    server.server_close()


def archive(name: str, entries: dict[str, bytes], links: dict[str, str] | None = None) -> bytes:
    out = io.BytesIO()
    if name.endswith(".zip"):
        with zipfile.ZipFile(out, "w") as packed:
            for path, data in entries.items():
                packed.writestr(path, data)
        return out.getvalue()
    with tarfile.open(fileobj=out, mode="w:gz") as packed:
        for path, data in entries.items():
            info = tarfile.TarInfo(path)
            info.size, info.mode = len(data), 0o755
            packed.addfile(info, io.BytesIO(data))
        for path, target in (links or {}).items():
            info = tarfile.TarInfo(path)
            info.type, info.linkname = (tarfile.LNKTYPE if path.endswith("hard") else tarfile.SYMTYPE), target
            packed.addfile(info)
    return out.getvalue()


def publish(site, *versions: str, tmp_path: Path) -> None:
    """These versions as nodejs.org has them, the newest first."""
    script = tmp_path / "fake-node.py"
    script.write_text(NODE, encoding="utf-8")
    for version in versions:
        top = f"node-{version}-{SUFFIX.split('.')[0]}"
        node = f'#!/bin/sh\nexec "{sys.executable}" "{script}" {version} "$@"\n'.encode()
        lib = "node_modules" if WINDOWS else "lib/node_modules"
        packed = archive(SUFFIX, {f"{top}/{'node.exe' if WINDOWS else 'bin/node'}": node, f"{top}/{lib}/npm/bin/npm-cli.js": b""})
        name = f"{top}.{SUFFIX.split('.', 1)[1]}"
        site[f"/dist/{version}/{name}"] = packed
        site[f"/dist/{version}/SHASUMS256.txt"] = f"{'0' * 64}  other.zip\n{hashlib.sha256(packed).hexdigest()}  {name}\n".encode()
    site["/dist/index.json"] = json.dumps([{"version": version, **ANY} for version in versions]).encode()


def left(tmp_path: Path) -> list[str]:
    home = tmp_path / "root" / "tools" / "node"
    return sorted(path.name for path in home.iterdir()) if home.is_dir() else []


def ensure(fits=lambda number: True) -> list[tuple]:
    steps: list[tuple] = []
    private_node.ensure(fits, lambda step, **numbers: steps.append((step, numbers)))
    return steps


# ---- which one


def test_the_newest_long_term_release_of_the_tested_line_that_fits_every_agent():
    releases = [
        {"version": "v27.0.0-alpha.0.5.0", **ANY}, {"version": "v27.1.0", **ANY, "lts": False}, {"version": "v26.15.1", **ANY},
        {"version": "v24.25.0", **ANY, "files": ["src"]}, {"version": "v24.24.0", **ANY}, {"version": "v24.9.0", **ANY},
        {"version": "../../evil", **ANY}, {"version": None},
    ]
    assert private_node._newest(releases, LISTED, cli_install._suits_all) == (24, 24, 0)
    # Once DeepSeek Harness no longer takes that line, the next one that both take.
    assert private_node._newest(releases, LISTED, lambda number: number >= (26, 0, 0)) == (26, 15, 1)
    assert private_node._newest(releases, LISTED, lambda number: number > (90, 0, 0)) is None
    assert private_node._newest({"not": "a list"}, LISTED, cli_install._suits_all) is None
    assert [cli_install._suits_all(number) for number in [(24, 22, 2), (24, 22, 3), (25, 9, 0), (26, 13, 1)]] == [False, True, False, True]


def test_no_build_for_this_computer_is_known_before_anything_is_fetched(monkeypatch, tmp_path):
    assert not private_node.can_fetch()  # no Worker has said where
    private_node.use(tmp_path)
    monkeypatch.setattr(private_node.sys, "platform", "linux")
    for machine, libc, build in [
        ("x86_64", ("glibc", "2.31"), "linux-x64"), ("aarch64", ("glibc", "2.28"), "linux-arm64"), ("x86_64", ("glibc", "2.17"), None),
        ("x86_64", ("", ""), None), ("riscv64", ("glibc", "2.39"), None),
    ]:
        monkeypatch.setattr(private_node.platform, "machine", lambda machine=machine: machine)
        monkeypatch.setattr(private_node.platform, "libc_ver", lambda libc=libc: libc)
        assert (private_node._build() or (None,))[0] == build
        assert private_node.can_fetch() == bool(build)
    monkeypatch.setattr(private_node.sys, "platform", "darwin")
    monkeypatch.setattr(private_node.platform, "machine", lambda: "arm64")
    assert private_node._build()[0] == "osx-arm64-tar" and private_node._build()[1].startswith("darwin-arm64.tar.")
    monkeypatch.setattr(private_node.sys, "platform", "win32")
    assert private_node._build() == ("win-arm64-zip", "win-arm64.zip")


# ---- getting it


def test_it_is_fetched_checked_and_used(site, tmp_path):
    publish(site, "v24.24.0", tmp_path=tmp_path)
    steps = ensure()
    assert [step for step, _ in steps][-1] == "unpack" and steps[0] == ("node", {"percent": 0})
    assert private_node.version() == (24, 24, 0) and left(tmp_path) == ["current", "v24.24.0"]
    site["asked"].clear()
    assert ensure() == [] and site["asked"] == ["/dist/index.json"]  # the newest is there


def test_a_file_with_another_checksum_is_neither_unpacked_nor_kept(site, tmp_path, monkeypatch):
    publish(site, "v24.24.0", tmp_path=tmp_path)
    monkeypatch.setattr(private_node, "unpack", lambda *args: pytest.fail("unpacked before it was checked"))
    name = next(path for path in site if path.endswith(SUFFIX))
    site[name] = site[name] + b"x"
    with pytest.raises(private_node.NodeUnavailable) as failed:
        ensure()
    assert failed.value.reason == "checksum" and left(tmp_path) == [] and private_node.version() is None
    site["/dist/v24.24.0/SHASUMS256.txt"] = b"nothing about it\n"
    with pytest.raises(private_node.NodeUnavailable, match="names no checksum"):
        ensure()


def test_a_download_that_breaks_off_leaves_nothing_that_looks_ready(site, tmp_path):
    publish(site, "v24.24.0", tmp_path=tmp_path)
    name = next(path for path in site if path.endswith(SUFFIX))
    whole = site[name]
    site[name] = (whole[:-20], len(whole))
    with pytest.raises(private_node.NodeUnavailable) as failed:
        ensure()
    assert failed.value.reason == "network" and left(tmp_path) == []
    site[name] = whole
    ensure()
    # A newer one that does not come: the one that is there stays in use.
    publish(site, "v24.25.0", tmp_path=tmp_path)
    name = next(path for path in site if "v24.25.0" in path and path.endswith(SUFFIX))
    site[name] = (site[name][:-20], len(site[name]))
    ensure()
    assert private_node.version() == (24, 24, 0) and left(tmp_path) == ["current", "v24.24.0"]
    with pytest.raises(private_node.NodeUnavailable):  # but not when it does not fit
        ensure(lambda number: number > (24, 24, 0))


@pytest.mark.parametrize(("answer", "reason"), [
    (None, "refused"), (b"<html>", "archive"), (b"[]", "unsupported"), ("http://127.0.0.1:9/dist/index.json", "network"),
])
def test_why_it_did_not_come(site, tmp_path, answer, reason):
    if answer is not None:
        site["/dist/index.json"] = answer
    with pytest.raises(private_node.NodeUnavailable) as failed:
        ensure()
    assert failed.value.reason == reason and left(tmp_path) == []


def test_another_site_cannot_stand_in_for_nodejs_org(site, tmp_path):
    publish(site, "v24.24.0", tmp_path=tmp_path)
    site["/elsewhere"] = site["/dist/index.json"]
    site["/dist/index.json"] = "/elsewhere"
    with pytest.raises(private_node.NodeUnavailable, match="another site"):
        ensure()


def test_limits_on_time_and_size(site, tmp_path, monkeypatch):
    publish(site, "v24.24.0", tmp_path=tmp_path)
    monkeypatch.setattr(private_node, "MAX_ARCHIVE", 10)
    with pytest.raises(private_node.NodeUnavailable, match="larger than expected"):
        ensure()
    monkeypatch.setattr(private_node, "TIME_LIMIT_SEC", -1.0)
    with pytest.raises(private_node.NodeUnavailable) as failed:
        ensure()
    assert failed.value.reason == "slow" and left(tmp_path) == []


@pytest.mark.parametrize("name", ["bad.zip", "bad.tar.gz"])
@pytest.mark.parametrize("entry", [
    "../evil", "top/../../evil", "/evil", "other/evil", "evil", "top/a\\..\\..\\evil", "top/C:evil", "top/new\nline",
])
def test_a_hostile_archive_writes_nothing_outside(tmp_path, name, entry):
    packed, target = tmp_path / name, tmp_path / "in" / "node"
    target.parent.mkdir()
    packed.write_bytes(archive(name, {"top/good": b"x", entry: b"evil"}))
    if name.endswith(".zip"):  # the module replaces a backslash of its own system on writing: put it back
        packed.write_bytes(packed.read_bytes().replace(b"top/a/../../evil", b"top/a\\..\\..\\evil"))
    with pytest.raises(private_node.NodeUnavailable) as failed:
        private_node.unpack(packed, target, "top")
    assert failed.value.reason == "archive"
    assert sorted(path.name for path in tmp_path.rglob("*") if path.is_file()) in (sorted(["good", name]), [name])


@pytest.mark.parametrize(("link", "to"), [
    ("top/a", "../../evil"), ("top/a", "/etc/passwd"), ("top/d/a", "../../x"), ("top/hard", "top/good"),
])
def test_a_link_in_the_archive_stays_inside(tmp_path, link, to):
    packed = tmp_path / "bad.tar.gz"
    packed.write_bytes(archive("bad.tar.gz", {"top/good": b"x"}, {link: to}))
    with pytest.raises(private_node.NodeUnavailable) as failed:
        private_node.unpack(packed, tmp_path / "node", "top")
    assert failed.value.reason == "archive"


def test_too_much_in_a_small_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(private_node, "MAX_UNPACKED", 1000)
    packed = tmp_path / "bomb.zip"
    packed.write_bytes(archive("bomb.zip", {"top/a": b"x" * 600, "top/b": b"x" * 600}))
    with pytest.raises(private_node.NodeUnavailable, match="larger than expected"):
        private_node.unpack(packed, tmp_path / "node", "top")


@posix_only
def test_one_that_does_not_run_here_is_not_kept(site, tmp_path, monkeypatch):
    publish(site, "v24.24.0", tmp_path=tmp_path)
    monkeypatch.setattr(private_node.subprocess, "run", lambda *args, **kwargs: private_node.subprocess.CompletedProcess(
        args, 1, b"", b"node: /lib/libc.so.6: version `GLIBC_2.28' not found"))
    with pytest.raises(private_node.NodeUnavailable, match="GLIBC_2.28") as failed:
        ensure()
    assert failed.value.reason == "start" and left(tmp_path) == []


# ---- installing an agent with it


@pytest.fixture
def bare(site, tmp_path, monkeypatch):
    """A computer without Node.js, and nodejs.org within reach. Returns what npm was asked, and what the user has."""
    publish(site, "v24.24.0", tmp_path=tmp_path)
    own = tmp_path / "own"
    own.mkdir()
    log = tmp_path / "npm.log"
    monkeypatch.setenv("NPM_LOG", str(log))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(own), "/usr/bin", "/bin"]))
    find = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *args, **more: None if (
        name in ("node", "npm", "dsh", "codebuddy") and not (own / name).exists()) else find(name, *args, **more))
    monkeypatch.setattr(cli_install, "add_vendor_dirs_to_path", lambda: None)
    monkeypatch.setattr(discovery, "_CLI_VERSION_CACHE", {})
    monkeypatch.setattr(cli_install, "_CLI_VERSION_CACHE", discovery._CLI_VERSION_CACHE)
    monkeypatch.setattr(workbuddy, "desktop_app", lambda: None)
    return (lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []), own


def tool(binary: str) -> dict:
    return next(t for t in discovery.discover_host_tools(include_mock=False) if t["binary"] == binary)


def program(path: Path, text: str) -> None:
    path.write_text(f"#!/bin/sh\n{text}\n", encoding="utf-8")
    path.chmod(0o755)


@posix_only
@pytest.mark.parametrize(("cli", "package"), [("dsh", "@deepseek-ai/dsh"), ("codebuddy", "@tencent-ai/codebuddy-code")])
def test_install_brings_what_is_missing(bare, tmp_path, cli, package):
    asked, _ = bare
    before = dict(os.environ)
    absent = tool(cli)
    # The page offers the button and says what comes along; "needs Node.js" would hide it.
    assert not absent["available"] and absent["detail"] == "Not installed. Installing it also gets it a Node.js of its own."
    steps = cli_install.InstallSteps()
    assert cli_install.run_cli_install("install_cli", cli, steps)[:2] == (True, "installed: 1.0.0")
    assert steps.live() == {"install": {"step": "install"}} and steps.version > 3
    # The other one goes on that Node.js: nothing more is announced.
    assert tool("codebuddy" if cli == "dsh" else "dsh")["detail"].startswith("Not found in PATH")
    assert prober.probe_agent({"id": "a", "connector": {"type": "local", "probe_target": cli}})["state"] == "IDLE"
    home = tmp_path / "root" / "tools" / "node"
    (npm,) = asked()
    # Nothing goes into the user's npm folders, and npm's cache does not stay.
    assert npm["args"][:6] == ["install", "-g", "--prefix", str(home / "npm"), "--cache", str(home / "npm-cache")]
    assert npm["args"][-1] == package and npm["path"].split(os.pathsep)[0] == str(home / "v24.24.0" / "bin")
    assert left(tmp_path) == ["bin", "current", "npm", "v24.24.0"]
    found = tool(cli)
    assert (found["available"], found["version"], found["binary_path"]) == (True, "1.0.0", str(home / "bin" / cli))
    assert found["login_command"].startswith(str(home / "bin" / cli))  # it is on nobody's PATH
    assert str(home / "npm") in found["update_command"] and package in found["update_command"]
    # Only the agent sees that Node.js, behind the computer's own programs.
    assert dict(os.environ) == before
    seen = json.loads(private_node.subprocess.run([found["binary_path"], "a b", "$x"], capture_output=True, text=True).stdout)
    assert seen["args"] == ["a b", "$x"] and seen["node"] == "v24.24.0"
    assert seen["path"] == os.pathsep.join([os.environ["PATH"], str(home / "v24.24.0" / "bin")])
    assert cli_install.run_cli_install("update_cli", cli)[:2] == (True, "already_current: 1.0.0")


def test_the_launchers_name_no_version():
    """cmd reads a batch file on while its program runs: one that changed under it would run whatever stands there then."""
    for text in (private_node._WINDOWS, private_node._POSIX):
        written = text.format(script="npm/x/bin.js")
        assert "current" in written and not private_node.re.search(r"v\d", written) and written.isascii()
    lines = private_node._WINDOWS.format(script="x").splitlines(keepends=True)
    assert all(line.endswith("\r\n") for line in lines) and lines[-1] == '"%BSWAT_NODE%\\node.exe" "%~dp0..\\x" %*\r\n'


@posix_only
def test_installing_again_brings_a_newer_node_and_the_agents_go_on(bare, site, tmp_path, monkeypatch):
    asked, _ = bare
    for cli in ("codebuddy", "dsh"):
        assert cli_install.run_cli_install("install_cli", cli)[0]
    publish(site, "v24.25.0", tmp_path=tmp_path)
    monkeypatch.setenv("AGENT_VERSION", "1.1.0")
    # The version is read again: the agent changed, although its launcher did not.
    assert cli_install.run_cli_install("update_cli", "dsh")[:2] == (True, "already_current: 1.1.0")
    assert asked()[-1]["node"] == "v24.25.0" and private_node.version() == (24, 25, 0)
    assert "v24.24.0" in left(tmp_path)  # an agent at work may still run from it
    launcher = tool("codebuddy")["binary_path"]
    assert json.loads(private_node.subprocess.run([launcher, "x"], capture_output=True, text=True).stdout)["node"] == "v24.25.0"
    (tmp_path / "root/tools/node/.new-left").mkdir()
    private_node.tidy()
    assert left(tmp_path) == ["bin", "current", "npm", "v24.25.0"] and tool("dsh")["available"]


@posix_only
def test_an_agent_that_asks_for_a_later_node_after_its_update_gets_it(bare, site, tmp_path, monkeypatch):
    publish(site, "v26.15.1", "v24.24.0", tmp_path=tmp_path)
    monkeypatch.setenv("ENGINES", ">=26.14.0")
    assert cli_install.run_cli_install("install_cli", "dsh")[:2] == (True, "installed: 1.0.0")
    assert private_node.version() == (26, 15, 1) and tool("dsh")["available"]


@posix_only
def test_without_a_network_the_way_by_hand_is_said(bare, site, tmp_path, monkeypatch):
    site.pop("/dist/index.json")
    passed, summary, _ = cli_install.run_cli_install("install_cli", "dsh")
    assert not passed and summary.startswith("no_node: refused: BrainSwat could not get Node.js.") and "https://nodejs.org" in summary
    monkeypatch.setattr(private_node, "_build", lambda: None)  # nodejs.org builds none for this computer
    passed, summary, _ = cli_install.run_cli_install("install_cli", "codebuddy")
    assert not passed and summary.startswith("missing_prerequisite: WorkBuddy needs Node.js 18.20.8 or later, and this computer has none.")
    assert "Install it from https://nodejs.org" in tool("codebuddy")["detail"]


@posix_only
def test_npm_that_fails_is_reported_and_leaves_no_agent(bare, tmp_path, monkeypatch):
    monkeypatch.setenv("NPM_FAILS", "1")
    passed, summary, tail = cli_install.run_cli_install("install_cli", "dsh")
    assert (passed, summary, tail) == (False, "failed: exit 1", "npm error code ENOTFOUND")
    assert private_node.launcher("dsh") is None and not tool("dsh")["available"]


@posix_only
def test_who_has_a_node_of_their_own_keeps_it(bare, site, tmp_path, monkeypatch):
    asked, own = bare
    program(own / "node", "echo v24.24.0")
    program(own / "npm", f'echo "$*" >> "{tmp_path}/own-npm"; printf "#!/bin/sh\\n# @deepseek-ai/dsh\\necho 0.3.0\\n" > "{own}/dsh"; chmod +x "{own}/dsh"')
    site["asked"].clear()
    assert tool("dsh")["install_command"] == "npm install -g @deepseek-ai/dsh"
    assert cli_install.run_cli_install("install_cli", "dsh")[:2] == (True, "installed: 0.3.0")
    assert (tmp_path / "own-npm").read_text() == "install -g @deepseek-ai/dsh\n" and not asked()
    assert site["asked"] == [] and left(tmp_path) == []
    assert (tool("dsh")["binary_path"], tool("dsh")["login_command"]) == (str(own / "dsh"), "dsh web")


@posix_only
def test_a_copy_of_the_users_own_comes_first_as_long_as_it_can_work(bare, monkeypatch):
    asked, own = bare
    program(own / "node", "echo v20.20.2")
    program(own / "npm", "exit 9")
    program(own / "dsh", "# node_modules/@deepseek-ai/dsh\necho 0.2.0")
    old = tool("dsh")
    assert not old["available"] and "this computer has v20.20.2. Press Install beside it" in old["detail"]
    # Its Node.js is too old: the button gets one that fits, and theirs is left as it is.
    assert cli_install.run_cli_install("install_cli", "dsh")[:2] == (True, "installed: 1.0.0") and len(asked()) == 1
    assert tool("dsh")["binary_path"] == private_node.launcher("dsh")
    program(own / "node", "echo v24.24.0")
    discovery._CLI_VERSION_CACHE.clear()
    assert tool("dsh")["binary_path"] == str(own / "dsh")
    # A program that only has the same name never stands in the way.
    program(own / "dsh", "echo distributed shell")
    assert tool("dsh")["binary_path"] == private_node.launcher("dsh")


# ---- everything that runs an agent finds it


@posix_only
@pytest.mark.anyio
async def test_tasks_planner_checks_and_sign_in_run_that_copy(bare, tmp_path, monkeypatch):
    for cli in ("dsh", "codebuddy"):
        assert cli_install.run_cli_install("install_cli", cli)[0]
    dsh, buddy = private_node.launcher("dsh"), private_node.launcher("codebuddy")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("x", encoding="utf-8")
    task = ExecutionInvocation(
        task_id="t", attempt_no=1, lease_id="l", worktree_path=tmp_path, prompt_file=prompt,
        output_summary_path=tmp_path / "s.json", artifact_dir=tmp_path / "a", permission_level="edit_net",
    )
    harness = DshAdapter()
    assert harness.build_command(task)[0] == harness.build_planner_command(task, {})[0] == dsh
    assert brain_turns.turn_command(harness, "dsh", task, "x", dsh_server={})[0][0] == dsh
    profile = await harness.probe()
    assert (profile.health, profile.cli_version) == ("READY", "1.0.0")
    adapter = AcpAdapter("local-codebuddy-1", command=["codebuddy", "--acp"])
    assert (await adapter.probe()).health == "READY" and adapter.model_probe_due()
    # The sign-in in a terminal window: that shell does not know the program by its name.
    opened = []
    monkeypatch.setattr(terminal_launch, "terminal_argv", lambda argv, cwd=None: argv)
    monkeypatch.setattr(terminal_launch, "launch", opened.append)
    monkeypatch.setattr(sign_in, "CHECK_SEC", 0.01)
    signing = sign_in.SignIns(lambda cli: None, tmp_path / "empty")
    await signing.start("codebuddy", "terminal")
    async with asyncio.timeout(10):
        while not opened:
            await asyncio.sleep(0.01)
    await signing.close()
    assert opened == [[buddy]]


# ---- how far it is


@pytest.fixture
def broker(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_worker({
        "schema_version": "1.0", "node_id": "node-a", "host_os": "linux", "reported_at": utc_now_iso(), "executors": [],
    })
    try:
        yield sched
    finally:
        app.state.storage.close()


def test_the_page_can_ask_which_step_an_installation_is_at(broker):
    diag_id = broker.enqueue_node_diagnostic(
        node_id="node-a", kind="install_cli", payload={"cli": "dsh"}, operator_cli_request=True)["diag_id"]
    say = lambda step, **more: broker.record_diagnostic_progress(diag_id=diag_id, progress={"install": {"step": step, **more}})  # noqa: E731
    with pytest.raises(Exception, match="is over"):  # not handed out yet
        say("install")
    broker.get_worker_runtime_config("node-a")
    say("node", percent=45, mb=38, note="text", other=-1)
    assert broker.get_diagnostic(diag_id)["result"] == {"step": "node", "percent": 45, "mb": 38}
    assert broker.get_diagnostic(diag_id)["status"] == "RUNNING"
    for wrong in ({"install": {"step": "rm -rf"}}, {"install": None}, {}, None):
        with pytest.raises(ValueError):
            broker.record_diagnostic_progress(diag_id=diag_id, progress=wrong)
    with pytest.raises(PermissionError):
        broker.record_diagnostic_progress(diag_id=diag_id, progress={"install": {"step": "install"}}, reporting_node_id="node-b")
    broker.record_diagnostic_result(diag_id=diag_id, result={"status": "PASSED", "summary": "installed: 1"})
    with pytest.raises(Exception, match="is over"):
        say("install")
    assert broker.get_diagnostic(diag_id)["result"]["summary"] == "installed: 1"


@pytest.mark.parametrize("status", [200, 404])  # 404: a Broker from before this
def test_the_worker_tells_each_step_while_it_installs(tmp_path, monkeypatch, status):
    said, go_on = [], threading.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/progress"):
            said.append(json.loads(request.content))
            go_on.set()
            return httpx.Response(status, json={})
        return httpx.Response(200, json={})

    def install(kind, cli, report):
        for step in ("node", "install"):
            go_on.clear()
            report(step)
            go_on.wait(5 if status == 200 or not said else 0)
        return True, "installed: 1", ""

    monkeypatch.setattr("ma_worker.daemon.run_cli_install", install)
    monkeypatch.setattr("ma_worker.daemon.INSTALL_PROGRESS_INTERVAL_SEC", 0.01)
    worker = WorkerDaemon(WorkerConfig(
        node_id="node-a", local_root=tmp_path, broker_url="http://broker", worker_token_ref="literal:test",
        hmac_secret_ref="literal:test",
    ), transport=httpx.MockTransport(answer))
    result = asyncio.run(worker.run_diagnostic({"diag_id": "d", "kind": "install_cli", "payload": {"cli": "dsh"}}))
    assert result["summary"] == "installed: 1"
    assert said == [{"install": {"step": "node"}}, {"install": {"step": "install"}}][:2 if status == 200 else 1]


# ---- the rest


def test_npm_goes_through_the_proxy_the_download_went_through(site, tmp_path, monkeypatch):
    publish(site, "v24.24.0", tmp_path=tmp_path)
    ensure()
    monkeypatch.setattr(private_node.urllib.request, "getproxies", lambda: {"https": "http://127.0.0.1:7890", "http": "", "all": "socks5://x"})
    env = private_node.npm_install("thing")[1]
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890" and "HTTP_PROXY" not in env


def test_the_words_for_a_node_that_does_not_fit(monkeypatch, tmp_path):
    """app/src/nodeText.ts looks for these English words. Change both together."""
    monkeypatch.setattr(discovery.shutil, "which", lambda name: "/bin/node" if name == "node" else None)
    monkeypatch.setattr(discovery, "discover_cli_version", lambda path: "v16.1.0")
    said = lambda: english(discovery.node_problem("WorkBuddy", ">=18.20.8", None))  # noqa: E731
    assert said() == ("WorkBuddy needs Node.js 18.20.8 or later; this computer has v16.1.0. Update Node.js from https://nodejs.org, "
                      "then restart BrainSwat.")
    private_node.use(tmp_path)
    monkeypatch.setattr(private_node, "_build", lambda: (LISTED, SUFFIX))
    assert said() == ("WorkBuddy needs Node.js 18.20.8 or later; this computer has v16.1.0. Press Install beside it: BrainSwat gets "
                      "it a Node.js of its own.")
    monkeypatch.setattr(discovery.shutil, "which", lambda name: None)
    assert ", and this computer has none. Press Install beside it: BrainSwat gets it a Node.js of its own." in said()


def test_uninstalling_the_application_takes_it_along(site, tmp_path, monkeypatch):
    data = tmp_path / "app" / "data"
    private_node.use(data / "local_worker")
    publish(site, "v24.24.0", tmp_path=tmp_path)
    ensure()
    (data / "local_worker" / "repos").mkdir()
    monkeypatch.setattr(desktop, "data_dir", lambda: data)
    monkeypatch.setattr(desktop.service, "stop", lambda name: True)
    monkeypatch.setattr(desktop.service, "disable_at_sign_in", lambda name: None)
    monkeypatch.setattr(desktop.service, "remove_definition", lambda name: None)
    assert desktop.uninstall()["ok"]
    assert not (data / "local_worker" / "tools" / "node").exists() and (data / "local_worker" / "repos").is_dir()
