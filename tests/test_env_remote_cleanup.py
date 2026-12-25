"""B183: a command's processes on an Env end with its call. A fake ssh stands in for the server; nothing is dialled."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ma_broker.scheduling.env_calls import EnvAnswer
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_env
from ma_worker import env_mcp, env_remote

needs_env_side = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not shutil.which("setsid") or not shutil.which("bash"),
    reason="plays the Env's side with this machine's sh, setsid, bash and /proc",
)

AGENT = "agent-a"
ENV = {"id": "env-1", "name": "fake-env-b183", "env_type": "ssh", "host": "lab", "permission": "exec", "worker_node_id": "n1"}

# Like sshd: the far side has its own session and environment, sees end of input when this process is gone, and the
# connection stays open until its output is closed. As `docker` and `wsl` it runs the argv after the target instead.
# The files `output-gone` and `input-gone` beside the log break the connection, one direction at a time.
FAKE = """#!{python} -I
import json, os, select, subprocess, sys, threading
far = json.loads({far!r})
with open(far["log"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if "answer" in far:
    sys.exit(far["answer"])
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
if name == "ssh":
    shell = far["env"]["SHELL"]
    argv, program = [os.path.basename(shell), "-c", args[-1]], shell
else:
    argv = args[args.index("--") + 1:] if name == "wsl" else args[args.index("box") + 1:]
    program = None
remote = subprocess.Popen(
    argv, executable=program, env=far["env"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    start_new_session=True,
)
def pump(source, target, far_end, gone):
    gone = os.path.join(os.path.dirname(far["log"]), gone)
    try:
        while not os.path.exists(gone):
            if select.select([source], [], [], 0.05)[0]:
                chunk = os.read(source, 65536)
                if not chunk:
                    break
                os.write(target, chunk)
    except OSError:
        pass
    far_end.close()
threading.Thread(target=pump, args=(0, remote.stdin.fileno(), remote.stdin, "input-gone"), daemon=True).start()
outputs = [
    threading.Thread(target=pump, args=(stream.fileno(), target, stream, "output-gone"))
    for stream, target in ((remote.stdout, 1), (remote.stderr, 2))
]
for thread in outputs:
    thread.start()
for thread in outputs:
    thread.join()
code = remote.wait()
sys.stdout.flush()
os._exit(255 if code < 0 else code)
"""


def _until(condition: Callable[[], object], what: str, limit: float = 60.0) -> None:
    deadline = time.monotonic() + limit
    while not condition():
        assert time.monotonic() < deadline, f"gave up waiting until {what}"
        time.sleep(0.02)


class Lab:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp, self.monkeypatch = tmp, monkeypatch
        self.bin, self.far_bin, self.home, self.log = tmp / "bin", tmp / "far-bin", tmp / "home", tmp / "calls"
        for folder in (self.bin, self.far_bin, self.home):
            folder.mkdir()
        self.tag = uuid.uuid4().hex
        self.far = {
            "log": str(self.log),
            "env": {
                "PATH": f"{self.far_bin}:{os.defpath}:/usr/bin:/bin", "HOME": str(self.home), "SHELL": shutil.which("bash"),
                "SSH_CLIENT": "192.0.2.1 1 22", "FAR_SIDE": self.tag,
            },
        }
        self.install()
        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("HOME", str(tmp / "near-home"))
        monkeypatch.delenv("MA_AGENT_ID", raising=False)
        monkeypatch.setattr(env_remote, "TERM_GRACE_SEC", 1)

    def install(self) -> None:
        for name in ("ssh", "docker", "wsl"):
            path = self.bin / name
            path.write_text(FAKE.format(python=sys.executable, far=json.dumps(self.far)), encoding="utf-8")
            path.chmod(0o755)

    def far_tools(self, *names: str, **replaced: str) -> None:
        """Leave the far side only these programs, besides its login shell."""
        for name in names:
            (self.far_bin / name).symlink_to(shutil.which(name))
        for name, text in replaced.items():
            (self.far_bin / name).write_text(f"#!{shutil.which('bash')}\n{text}\n", encoding="utf-8")
            (self.far_bin / name).chmod(0o755)
        self.far["env"]["PATH"] = str(self.far_bin)
        self.install()

    def calls(self) -> list[str]:
        """The last argument of every connection: what the far side was asked to run."""
        return [json.loads(line)[-1] for line in self.log.read_text(encoding="utf-8").splitlines()]

    def alive(self) -> dict[int, str]:
        """The far side's processes that still run, by the tag in their environment."""
        found = {}
        for folder in Path("/proc").iterdir():
            if folder.name.isdigit():
                try:
                    if self.tag.encode() in (folder / "environ").read_bytes():
                        state = (folder / "stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()[0]
                        if state not in "ZX":
                            found[int(folder.name)] = (folder / "cmdline").read_text(errors="replace").replace("\0", " ").strip()
                except OSError:
                    pass  # it ended meanwhile, or belongs to someone else
        return found

    def pid(self, name: str) -> int:
        path = self.tmp / name
        _until(lambda: path.is_file() and path.read_text().strip(), f"the command wrote {name}")
        return int(path.read_text())

    def start(self, command: str, **env) -> SimpleNamespace:
        """The call on its own thread, with `child` (its connection) and `result()`."""
        before, box = set(env_remote._running), []
        thread = threading.Thread(
            target=lambda: box.append(env_mcp.execute_on_env_from_worker({**ENV, **env}, command, timeout_sec=1800)), daemon=True,
        )
        thread.start()
        _until(lambda: set(env_remote._running) - before or box, "the call started")

        def result() -> dict:
            thread.join(60)
            assert box, "the call did not return"
            return box[0]

        return SimpleNamespace(child=next(iter(set(env_remote._running) - before), None), result=result)


def _time_is_up(call: SimpleNamespace) -> None:
    call.child._wake.set()  # what the deadline does, at a moment the test chooses


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    lab = Lab(tmp_path, monkeypatch)
    yield lab
    for pid in lab.alive():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# A child that cleans up on TERM, a grandchild that ignores it, and a main command that would go on for long.
# The child writes no errors: bash reports the ended `sleep` before it runs the trap, and on a lost connection that kills it (SIGPIPE).
def _tree(lab: Lab) -> str:
    return (
        f"cd '{lab.tmp}'\n"
        "bash -c 'trap \"echo bye > bye; exit 0\" TERM; echo $$ > polite; while :; do sleep 0.05; done' 2>/dev/null &\n"
        "bash -c '(trap \"\" TERM; echo $BASHPID > stubborn; while :; do sleep 0.05; done) & wait' &\n"
        "echo so far; echo oops >&2; echo $$ > main; sleep 1000; echo never"
    )


@needs_env_side
@pytest.mark.parametrize("env", [{}, {"env_type": "docker", "host": "box"}, {"env_type": "wsl"}], ids=["ssh", "docker", "wsl"])
def test_a_command_that_runs_out_of_time_ends_with_all_its_processes(lab: Lab, env: dict):
    call = lab.start(_tree(lab), **env)
    for name in ("polite", "stubborn", "main"):
        lab.pid(name)
    _time_is_up(call)
    result = call.result()
    assert (result["ok"], result["processes_ended"]) == (False, True), result
    assert "timed out after 1800s" in result["error"] and "confirmed" in result["note"]
    assert result["stdout"] == "so far\n" and result["stderr"].startswith("oops\n")  # bash adds its own "Terminated"
    assert (lab.tmp / "bye").read_text() == "bye\n"
    _until(lambda: not lab.alive(), "every process on the far side ended")


@needs_env_side
@pytest.mark.parametrize("far_sh", ["dash", "bash", "busybox"])
def test_a_lost_connection_that_ends_the_command_first_leaves_no_quiet_child(lab: Lab, far_sh: str):
    if not shutil.which(far_sh):
        pytest.skip(f"no {far_sh} here")
    (lab.far_bin / "sh").symlink_to(shutil.which(far_sh))
    call = lab.start(f"cd '{lab.tmp}'; sleep 1000 & echo $! > quiet; echo $$ > main; while :; do echo tick; sleep 0.05; done")
    quiet, main = lab.pid("quiet"), lab.pid("main")
    (lab.tmp / "output-gone").touch()
    _until(lambda: main not in lab.alive(), "the command ended because nobody reads its output")
    time.sleep(0.5)  # for a script that would stand its watcher down now, before the input ends as well
    assert quiet in lab.alive()
    (lab.tmp / "input-gone").touch()
    _until(lambda: not lab.alive(), "the quiet child ended too")
    assert call.result()["processes_ended"] is False  # nothing could be confirmed over the lost connection


@needs_env_side
def test_other_processes_on_the_env_are_left_alone(lab: Lab):
    wait_for = f"cd '{lab.tmp}'; echo $$ > %s; until [ -e go ]; do sleep 0.05; done; echo done"
    ending, staying = lab.start(wait_for % "one"), lab.start(wait_for % "two")
    lab.pid("one"), lab.pid("two")
    _time_is_up(ending)
    assert ending.result()["processes_ended"]
    (lab.tmp / "go").touch()
    assert (staying.result()["exit_code"], staying.result()["stdout"]) == (0, "done\n")


@needs_env_side
@pytest.mark.parametrize("far_sh", ["dash", "bash", "busybox"])
def test_a_command_that_ends_by_itself_answers_as_without_the_script(lab: Lab, far_sh: str):
    if not shutil.which(far_sh):
        pytest.skip(f"no {far_sh} here")
    (lab.far_bin / "sh").symlink_to(shutil.which(far_sh))
    (lab.home / ".bashrc").write_text("echo welcome; echo 'rc warning' >&2; helper() { echo \"helped $1\"; }\n", encoding="utf-8")
    command = "\n".join([
        "a=(x 'y z'); [[ ${a[1]} == y* ]] && printf '%s|' \"${a[@]}\"; helper \"it's\"",
        "echo \"$0 $# $SHLVL\"; no-such-program; wc -c",
        "read -r _ _ _ _ group session _ < /proc/$$/stat; [ $group = $$ ] && [ $session = $$ ] && echo leader",
        "grep SigIgn /proc/self/status; for fd in /proc/$$/fd/*; do echo \"${fd##*/}\"; done",
        f"nohup sleep 1000 >/dev/null 2>&1 & echo $! > '{lab.tmp}/background'",
        "printf 'no newline'; exit 7",
    ])
    plain = subprocess.run(["ssh", "lab", command], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    os.kill(lab.pid("background"), signal.SIGKILL)
    assert plain.returncode == 7 and "helped it's" in plain.stdout and plain.stdout.count("welcome") == 1

    result = env_mcp.execute_on_env_from_worker(ENV, command, timeout_sec=600)
    assert (result["exit_code"], result["stdout"], result["stderr"]) == (7, plain.stdout, plain.stderr)
    assert "note" not in result and lab.calls() == [command, "sh"]
    _until(lambda: set(lab.alive()) == {lab.pid("background")}, "only the background program is left")


@needs_env_side
def test_a_background_program_survives_a_call_that_waits_for_its_output(lab: Lab):
    # 141 is also what a command returns that a lost connection ended; here the connection is there.
    call = lab.start(f"sleep 1000 & echo $! > '{lab.tmp}/background'; echo out; exit 141")
    _until(lambda: b" ended 141" in call.child.out, "the command itself ended")
    _time_is_up(call)
    result = call.result()
    assert "timed out" in result["error"] and "exit code 141" in result["note"] and result["stdout"] == "out\n"
    assert set(lab.alive()) == {lab.pid("background")}


@needs_env_side
@pytest.mark.parametrize(("case", "connections", "runs"), [
    ("no setsid", 1, 1), ("no sh", 2, 1), ("sh of Git for Windows", 2, 1),
    ("connection failed", 1, 0), ("another command answered", 1, 0),
])
def test_the_command_is_never_run_twice(lab: Lab, case: str, connections: int, runs: int):
    if case == "no setsid":
        lab.far_tools("sh", "uname")
    elif case == "no sh":
        lab.far_tools("uname", "setsid")
    elif case == "sh of Git for Windows":
        lab.far_tools("sh", "setsid", uname="echo MINGW64_NT-10.0-22631")
    else:
        lab.far["answer"] = 255 if case == "connection failed" else 0
        lab.install()
    result = env_mcp.execute_on_env_from_worker(ENV, f"echo ran >> '{lab.tmp}/ran'; echo out; echo err >&2; exit 4", timeout_sec=600)
    ran = lab.tmp / "ran"
    assert (len(lab.calls()), ran.read_text() if ran.exists() else "") == (connections, "ran\n" * runs), result
    if runs:
        assert (result["exit_code"], result["stdout"], result["stderr"]) == (4, "out\n", "err\n")
        assert result["note"] == env_remote.UNGUARDED
    elif case == "connection failed":
        assert (result["ok"], result["exit_code"]) == (False, 255)
    else:
        assert not result["ok"] and "did not confirm that the command ran" in result["error"]


@needs_env_side
def test_children_do_not_read_the_connection_to_the_cli(lab: Lab):
    (lab.bin / "docker").write_text("#!/bin/sh\ncat >&2\necho running\n", encoding="utf-8")
    ours, theirs = os.pipe()
    saved = os.dup(0)
    os.dup2(ours, 0)
    try:
        os.write(theirs, b"next request\n")
        local = env_mcp.execute_on_env_from_worker({**ENV, "env_type": "local"}, "cat; echo end", timeout_sec=30)
        remote = env_mcp.execute_on_env_from_worker(ENV, "cat; echo end", timeout_sec=30)
        probe = env_mcp.probe_env_from_worker({**ENV, "env_type": "docker", "host": "box"})
        assert (local["stdout"], remote["stdout"], probe["ok"]) == ("end\n", "end\n", True)
        assert os.read(ours, 100) == b"next request\n"
    finally:
        os.dup2(saved, 0)
        for fd in (saved, ours, theirs):
            os.close(fd)


@needs_env_side
def test_a_command_on_this_machine_still_stops_at_its_timeout():
    result = env_mcp.execute_on_env_from_worker({**ENV, "env_type": "local"}, "echo out; exec sleep 1000", timeout_sec=3)
    assert result == {"ok": False, "env_id": "env-1", "error": "Command timed out after 3s"}


def test_only_a_command_that_ended_by_itself_has_an_exit_code():
    ended = env_remote.run_direct([sys.executable, "-c", "print('out'); raise SystemExit(3)"], timeout=600)
    assert (ended.returncode, ended.stdout, ended.error) == (3, "out\n", "")
    late = env_remote.run_direct([sys.executable, "-c", "import time; time.sleep(1000)"], timeout=1)
    assert (late.returncode, late.error) == (None, "Command timed out after 1s")


@pytest.fixture
def lock_broker():
    """Grants every Env lock and calls `on_release` when one is given back."""
    state = SimpleNamespace(on_release=lambda: None, released=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/release"):
                state.released.append(state.on_release())
            body = json.dumps({"granted": True, "held": True, "mode": "exclusive"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@needs_env_side
@pytest.mark.parametrize("how", ["killed", "input closed"])
def test_a_command_ends_when_ma_env_does(lab: Lab, lock_broker, how: str):
    policy, context = lab.tmp / "env_policy.json", lab.tmp / "lock.json"
    policy.write_text(json.dumps({"node_id": "n1", "agent_envs": {AGENT: [ENV]}}), encoding="utf-8")
    context.write_text(json.dumps({"task_id": "t1", "lease_id": "l1", "token": "x"}), encoding="utf-8")
    lock_broker.on_release = lab.alive
    server = subprocess.Popen(
        [sys.executable, "-m", "ma_worker.env_mcp", "--policy-file", str(policy), "--agent-id", AGENT,
         "--broker-url", lock_broker.url, "--lock-context", str(context)],
        env={**os.environ, "PYTHONPATH": str(Path(env_mcp.__file__).parents[1])},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        def send(method: str, params: dict, **ids) -> None:
            server.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params, **ids}).encode() + b"\n")
            server.stdin.flush()

        client = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
        send("initialize", client, id=1)
        assert b'"result"' in server.stdout.readline()
        send("notifications/initialized", {})
        send("tools/call", {"name": "exec_on_env", "arguments": {
            "env_id": "env-1", "command": _tree(lab), "timeout_sec": 1800, "exclusive": True,
        }}, id=2)
        for name in ("polite", "stubborn", "main"):
            lab.pid(name)
        if how == "killed":
            server.kill()
        else:
            server.stdin.close()
            assert server.wait(60) == 0
            assert lock_broker.released == [{}], "the lock is held until the far side is clean, then given back"
        _until(lambda: not lab.alive(), "every process on the far side ended")
        assert (lab.tmp / "bye").read_text() == "bye\n"
        (log,) = (lab.tmp / "logs" / "env-commands").iterdir()
        records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert [record["phase"] for record in records] == (["start"] if how == "killed" else ["start", "end"]), records
        assert records[0]["command"] == _tree(lab) and len({record["call_id"] for record in records}) == 1
    finally:
        server.kill()
        server.wait()
        server.stdout.close()


def test_a_relayed_calls_clean_up_result_arrives_before_anyone_stops_waiting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MA_AGENT_ID", raising=False)
    policy = tmp_path / "env_policy.json"
    policy.write_text(json.dumps({"node_id": "n2", "broker_url": "http://broker", "agent_envs": {AGENT: [ENV]}}), encoding="utf-8")
    waits = {}
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    monkeypatch.setattr(live_env, "compile_topology_policy", lambda *_args, **_kwargs: {"agent_envs": {AGENT: [ENV]}})

    async def worker(*, payload, wait_sec, run_sec, **_kwargs):
        waits.update(command=payload["timeout_sec"], run=run_sec, broker=wait_sec + run_sec)
        cut_short = {"ok": False, "error": "Command timed out after 180s", "processes_ended": True}
        return EnvAnswer("yes", False, {"checks": [{"exec_result": cut_short}]})

    async def relay(_url, operation, payload, timeout_sec, **_kwargs):
        waits["ma-env"] = timeout_sec
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as client:
            return (await client.post(f"/api/live/env/{operation}", json=payload)).json()

    monkeypatch.setattr(app.state.scheduler, "ask_env_node", worker)
    monkeypatch.setattr(env_mcp, "_relay_env_request", relay)
    server = env_mcp.create_env_mcp_server(policy, default_agent_id=AGENT)
    call = server.call_tool("exec_on_env", {"env_id": "env-1", "command": "bench", "timeout_sec": 900})
    try:
        assert asyncio.run(call).structured_content["processes_ended"] is True
    finally:
        app.state.storage.close()
    assert waits["command"] == 180
    assert waits["command"] + env_remote.RELAY_START_SEC + env_remote.OVERRUN_SEC < waits["run"]
    assert waits["broker"] < waits["ma-env"]
