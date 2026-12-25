"""DeepSeek Harness as an executor. The event lines were recorded from dsh 0.3.0-rc.4 with a stand-in for DeepSeek's
API; only session IDs and paths are shortened."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from helpers import python_cli
from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.messages import english, msg
from ma_worker import discovery
from ma_worker.adapters.base import EnvMcpServer, ExecutionInvocation
from ma_worker.adapters.dsh_adapter import DshAdapter, DshRun
from ma_worker.daemon import build_adapters_from_config
from ma_worker.project_prepare import CACHE_ENV

pytestmark = pytest.mark.anyio

SID = "session-9543fe40-91f9-4e26-b0b9-062e127ebb24"
SESSION = json.dumps({"type": "session", "sessionId": SID, "cwd": "/w"})
STEP = json.dumps({"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": {
    "inputTokens": 1100, "outputTokens": 5, "cacheReadTokens": 70000, "cacheWriteTokens": 0, "totalTokens": 71105}})
SUMMARY = {"executor_status": "SUCCESS", "summary": "Fixed the parser", "notes_for_orchestrator": "one note"}
WARNING = "dsh: warning: 1 entry did not activate"


def tool(name, given, result, **more):
    return [json.dumps({"type": "tool_call", "callId": "toolu_1", "tool": name, "input": given}),
            json.dumps({"type": "tool_result", "callId": "toolu_1", "status": "completed", "result": result, **more})]


def final(text="", **reason):
    return json.dumps({"type": "final", "sessionId": SID, "reason": reason or {"kind": "completed"}, "text": text})


def failed(code, message, **more):
    return final(kind="error", error={"message": message, "code": code, **more})


NO_SANDBOX = tool(
    "bash", {"command": "echo hi > new.txt"},
    'Error: sandbox mode "workspace-write" is requested but no sandbox backend is usable on this host; refusing to run '
    "the command unconfined.",
    status="error", error={"name": "SandboxUnavailableError", "code": "SANDBOX_UNAVAILABLE"},
)
MCP_DOWN = [WARNING, "mcp-ma-env (@deepseek-ai/dsh-mcp-client): Error: mcp-client(ma-env): initial connection or tool "
                     "synchronization failed", "    at Object.apply [as callback] (file:///x/index.js:2884:67)"]
ENV_FILE = ['Error: dsh: /w/.env sets "NODE_OPTIONS", which only the launching environment may set (it decides how this '
            "process starts, where its code and instructions load from, or how it reaches the network); export NODE_OPTIONS "
            "instead of putting it in a .env file"]
OTHER_DIRECTORY = json.dumps({"type": "error", "message": f'session "{SID}" was recorded in "/w", not "/other"'})
SIGNED_OUT = final(kind="aborted", reason={"kind": "hook", "reason": "deepseek-account/signed-out"})


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in [n for n in os.environ if n.startswith(("DEEPSEEK_", "DSH_"))]:
        monkeypatch.delenv(name)
    path = tmp_path / "dsh-home"
    path.mkdir()
    monkeypatch.setenv("DSH_HOME", str(path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-" + "test-key-that-must-not-leak")
    monkeypatch.setattr("ma_worker.adapters.dsh_adapter.dsh_node_problem", lambda *_: None)
    return path


@pytest.fixture
def dsh(tmp_path, home, monkeypatch):
    """A fake `dsh`: each run answers with the next list of recorded lines and notes how it was called."""
    script = tmp_path / "fake-dsh.py"
    script.write_text('''
import json, os, sys
from pathlib import Path
root = Path(os.environ["FAKE_DSH"])
args = sys.argv[1:]
overlay = Path(args[args.index("--patch") + 1])
calls = root / "calls.jsonl"
n = len(calls.read_text(encoding="utf-8").splitlines()) if calls.exists() else 0
with calls.open("a", encoding="utf-8") as log:
    log.write(json.dumps({"args": args, "stdin": sys.stdin.read(), "cwd": os.getcwd(),
                          "overlay": json.loads(overlay.read_text(encoding="utf-8"))}) + "\\n")
lines, code = json.loads((root / "answers.json").read_text(encoding="utf-8"))[n]
for line in lines:
    print(line, flush=True)
sys.exit(code)
''', encoding="utf-8")
    monkeypatch.setenv("FAKE_DSH", str(tmp_path))
    worktree = tmp_path / "work tree"
    worktree.mkdir()
    (tmp_path / "prompt.md").write_text("THE WHOLE TASK", encoding="utf-8")
    invocation = ExecutionInvocation(
        task_id="t1", attempt_no=1, lease_id="l", worktree_path=worktree, prompt_file=tmp_path / "prompt.md",
        output_summary_path=tmp_path / "artifacts" / "executor-summary.json", artifact_dir=tmp_path / "artifacts",
        permission_level="edit_net", timeout_sec=30,
    )

    async def finish(adapter, handle):
        events = [event async for event in adapter.stream_events(handle)]
        return handle, events, await adapter.collect_summary(handle)

    class Fake:
        task = invocation
        adapter = DshAdapter(dsh_bin=str(script))

        def answers(self, *runs):
            (tmp_path / "answers.json").write_text(json.dumps(runs), encoding="utf-8")

        def calls(self):
            return [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text(encoding="utf-8").splitlines()]

        async def run(self, adapter=None, **changes):
            adapter = adapter or self.adapter
            return await finish(adapter, await adapter.start(replace(invocation, **changes)))

        async def followup(self, handle, feedback):
            return await finish(self.adapter, await self.adapter.send_followup(handle, feedback))

    with python_cli(script):
        yield Fake()


async def test_a_run_reports_its_steps_its_usage_and_the_summary_from_its_last_message(dsh):
    dsh.answers([[
        SESSION, *tool("bash", {"command": "pytest -q"}, "1 failed\n[exit code: 1]"), STEP,
        *tool("mcp__ma-env__exec", {"env": "box"}, "ok"), *tool("read", {"file_path": str(dsh.task.worktree_path / "a" / "b.py")}, "x"),
        *tool("glob", {"path": str(dsh.task.worktree_path)}, "x"), *tool("read", {"file_path": f"{dsh.task.worktree_path}-other"}, "x"),
        STEP, final(f"```json\n{json.dumps(SUMMARY)}\n```"),
    ], 0])
    handle, events, summary = await dsh.run()
    assert [event.message for event in events[1:]] == [
        "❌ `pytest -q` (exit 1)", "🔧 MCP `ma-env.exec`", f"🔧 read `{Path('a', 'b.py')}`", "🔧 glob",
        f"🔧 read `{dsh.task.worktree_path}-other`", "DeepSeek Harness finished"]
    assert handle.backend_ref["usage"] == {
        "input_tokens": 2200, "cache_read_tokens": 140000, "output_tokens": 10, "num_turns": 1}
    assert (summary.executor_status, summary.summary, summary.session_id) == ("SUCCESS", "Fixed the parser", SID)
    # The Worker saves it, at every level: the artifact directory lies outside what the run may write.
    assert json.loads(dsh.task.output_summary_path.read_text(encoding="utf-8")) == SUMMARY
    assert SESSION in (dsh.task.artifact_dir / "transcript.log").read_text(encoding="utf-8")
    assert "Do NOT write the Output Summary JSON file" in dsh.calls()[0]["stdin"]
    assert dsh.adapter.current_load == 0


async def test_each_run_gets_an_overlay_of_its_own_and_never_asks(dsh):
    dsh.answers([[SESSION, final("ok")], 0])
    server = EnvMcpServer("python", ("-m", "ma_worker.env_mcp"), name="ma-env")
    adapter = DshAdapter(dsh_bin=dsh.adapter.dsh_bin, model_hint="deepseek-v4-pro", reasoning_effort="xhigh")
    await dsh.run(adapter, env_mcp=server)
    call, overlay = dsh.calls()[0], dsh.task.artifact_dir / "dsh-overlay.json"
    # `--patch` belongs to the launcher and stands before the profile's own options.
    assert call["args"] == ["--profile", "headless", "--patch", str(overlay.resolve()), "--json", "--permission-mode",
                            "workspace-write", "--approval-policy", "never", "-"]
    rows = {row["id"]: row for row in call["overlay"] if "id" in row}
    assert rows["session-log-deepseek"]["config"] == {"enabled": False}  # nothing of the session is uploaded
    assert rows["session-title-llm"]["disabled"] is True
    assert [rows[row]["disabled"] for row in ("credentials", "authorization", "deepseek-account")] == [False] * 3
    assert rows["agent-default-model"]["config"] == {
        "provider": "deepseek-official", "model": "deepseek-v4-pro", "reasoningEffort": "high"}  # it has no xhigh
    ((mcp,),) = [row["insert"] for row in call["overlay"] if "insert" in row]
    assert (mcp["config"]["serverName"], mcp["config"]["command"], mcp["config"]["args"]) == (
        "ma-env", "python", ["-m", "ma_worker.env_mcp"])
    assert mcp["config"]["toolCallTimeoutMs"] > 60_000  # its own default ends a longer command
    assert "sk-test-key" not in overlay.read_text(encoding="utf-8") + json.dumps(call["args"])
    if os.name != "nt":
        assert stat.S_IMODE(overlay.stat().st_mode) == 0o600


@pytest.mark.parametrize(("level", "sandbox_mode", "preset"), [
    ("read", "read-only", "read-only"), ("edit", "workspace-write", "workspace-write"),
    ("edit_net", "workspace-write", "workspace-write"), ("full", "workspace-write", "danger-full-access"),
    ("", "read-only", "read-only"), ("", "workspace-write", "workspace-write"),
])
async def test_a_level_becomes_one_of_its_own_presets(dsh, level, sandbox_mode, preset):
    command = dsh.adapter.build_command(replace(dsh.task, permission_level=level, sandbox_mode=sandbox_mode))
    assert command[command.index("--permission-mode") + 1] == preset
    assert (await dsh.adapter.probe()).permission_gaps == {"read": [], "edit": ["network"], "edit_net": [], "full": []}


async def test_a_fix_round_continues_the_session_and_another_directory_gets_the_whole_task(dsh):
    dsh.answers([[SESSION, final(json.dumps(SUMMARY))], 0], [[SESSION, final('{"summary": "Round two"}')], 0],
                [[OTHER_DIRECTORY], 1], [[SESSION, final('{"summary": "From the start"}')], 0])
    handle, _, _ = await dsh.run()
    _, _, second = await dsh.followup(handle, "test_parser fails")
    _, events, fresh = await dsh.run(resume_session_id=SID, followup_prompt="go on")
    first, fix, refused, again = dsh.calls()
    assert "--session-id" not in first["args"]
    assert fix["args"][-3:] == ["--session-id", SID, "-"] and refused["args"][-3:] == ["--session-id", SID, "-"]
    assert "test_parser fails" in fix["stdin"] and "THE WHOLE TASK" not in fix["stdin"]
    assert second.summary == "Round two"  # not round one's, which is still in the file when the round starts
    assert "--session-id" not in again["args"]
    assert "THE WHOLE TASK" in again["stdin"] and "go on" in again["stdin"]
    assert (events[-1].kind, fresh.summary) == ("finished", "From the start")
    assert dsh.adapter.current_load == 0


@pytest.mark.parametrize(("lines", "category", "words"), [
    ([SESSION, failed("AUTH", "bad key", status=401)], "login", "dsh web"),
    ([SESSION, failed("MISSING_CREDENTIAL", 'llm-deepseek: no API key for provider route "deepseek-official"')], "login", "not signed in"),
    ([SESSION, SIGNED_OUT], "login", "dsh web"),
    ([SESSION, failed("QUOTA", "Insufficient Balance", status=402)], "executor_config", "Top it up"),
    ([SESSION, failed("UNSUPPORTED_REASONING_EFFORT", 'does not support reasoning effort "xhigh"')], "executor_config", "xhigh"),
    ([SESSION, *NO_SANDBOX, final("done")], "executor_config", "no working sandbox"),
])
async def test_what_only_the_operator_can_change_holds_the_task_and_says_what_to_do(dsh, lines, category, words):
    dsh.answers([lines, 1])
    handle, events, _ = await dsh.run()
    held = handle.backend_ref["environment_failure"]
    assert (held["deterministic"], held["category"]) == (True, category) and words in held["detail"]
    assert len(held["detail"]) <= 240 and "\n" not in held["detail"]
    assert (events[-1].kind, events[-1].stage) == ("failed", "FAILED_ENVIRONMENT")
    # A balance does not come back at a set time, so nothing waits for one.
    assert not {"quota_exhausted", "retry_not_before"} & handle.backend_ref.keys()


@pytest.mark.parametrize(("lines", "stage", "words"), [
    ([SESSION, failed("SERVER", "overloaded", status=503)], "FAILED_ENVIRONMENT", "overloaded"),  # retried by itself
    ([SESSION, failed("CONTENT_REFUSED", "refused")], "FAILED_EXECUTOR", "refused"),
    (ENV_FILE, "FAILED_EXECUTOR", "NODE_OPTIONS"),
    ([SESSION], "FAILED_EXECUTOR", "without a result"),
])
async def test_other_failures_do_not_hold_the_agent(dsh, lines, stage, words):
    dsh.answers([lines, 1])
    handle, events, _ = await dsh.run()
    assert "environment_failure" not in handle.backend_ref
    assert events[-1].stage == stage and words in events[-1].message


async def test_an_old_node_runs_it_without_a_word(dsh, monkeypatch):
    dsh.answers([[], 0])
    monkeypatch.setattr("ma_worker.adapters.dsh_adapter.dsh_node_problem",
                        lambda *_: msg("node.old_by_hand", agent="DeepSeek Harness", wanted="24.22.3 or later", found="v20.20.2"))
    handle, _, _ = await dsh.run()
    assert "this computer has v20.20.2" in handle.backend_ref["environment_failure"]["detail"]
    profile = await dsh.adapter.probe()
    assert profile.health == "OFFLINE"


async def test_missing_tools_are_named_and_a_last_message_may_be_long(dsh):
    long = {"summary": "s" * 2000, "details": "d" * 3_000_000}
    dsh.answers([[*MCP_DOWN, SESSION, final(json.dumps(long))], 0])
    _, events, summary = await dsh.run()
    assert [event.message for event in events[1:-1]] == ["The tools of ma-env did not start; this run goes without them."]
    assert len(summary.summary) == 1500
    assert len(json.loads(dsh.task.output_summary_path.read_text(encoding="utf-8"))["details"]) == 3_000_000


async def test_only_a_run_with_network_may_write_the_projects_prepared_environment(dsh, tmp_path):
    cache = tmp_path / "cache"

    def granted(level):
        command = dsh.adapter.build_command(replace(dsh.task, permission_level=level, project_env={CACHE_ENV: str(cache)}))
        rows = json.loads(Path(command[command.index("--patch") + 1]).read_text(encoding="utf-8"))
        return [row["config"]["additionalWritableRoots"] for row in rows if row.get("id") == "sandbox-policy"]

    artifacts = dsh.task.artifact_dir
    artifacts.mkdir()
    own = str(artifacts.resolve())
    assert granted("edit_net") == [[own]]  # not there yet: naming it would make the harness refuse everything
    cache.mkdir()
    assert (granted("edit_net"), granted("edit"), granted("read")) == ([[own, str(cache.resolve())]], [[own]], [])


@pytest.mark.parametrize(("needs", "passed_on"), [
    ({"level": "full", "reason": "It has to install a system package"}, True), ({"level": "root"}, False), ({}, False),
])
async def test_a_run_that_needs_a_higher_level_says_so(dsh, needs, passed_on):
    dsh.answers([[SESSION, final(json.dumps({"executor_status": "BLOCKED_NEEDS_DECISION", "summary": "Stopped",
                                             "needs_permission": needs}))], 0])
    _, _, summary = await dsh.run()
    assert (summary.executor_status, summary.needs_permission) == ("BLOCKED_NEEDS_DECISION", needs if passed_on else None)


def test_the_words_the_workbench_looks_for():
    """app/src/dsh.ts recognises these English words and says them in the operator's language. Change both together."""
    said = {key: english(msg(key, **given)) for key, given in {
        "dsh.login": {}, "dsh.login_refused": {}, "dsh.balance": {}, "dsh.sandbox": {}, "dsh.sandbox_planner": {},
        "dsh.model": {"reason": "no such model"}, "dsh.outdated": {}, "dsh.no_broker": {},
    }.items()}
    for key, words in {
        "dsh.login": "not signed in", "dsh.login_refused": "refused the sign-in", "dsh.balance": "no balance left",
        "dsh.sandbox": "no working sandbox", "dsh.sandbox_planner": "cannot plan",
        "dsh.model": "rejects the model or effort set for it: no such model", "dsh.outdated": "asks for a newer DeepSeek Harness",
        "dsh.no_broker": "could not start its BrainSwat tools",
    }.items():
        # It looks for "DeepSeek" first; an environment failure keeps 240 characters.
        assert words in said[key] and ("DeepSeek" in said[key] or key == "dsh.no_broker") and len(said[key]) <= 240, key


async def test_an_agent_without_a_login_says_so_in_the_words_the_workbench_looks_for(home, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    assert (await DshAdapter().probe_account())["error"] == "Not signed in"  # app/src/dsh.ts compares the whole text


async def test_secrets_in_an_error_are_masked(home):
    run = DshRun()
    run.read(failed("INVALID_REQUEST", "refused sk-" + "abcdefghijklmnopqrstuvwx"))
    assert "sk-" + "abcdefghijklmnopqrstuvwx" not in run.ended(1).detail


STORE = "version: 1\n\nrefs:\n{refs}\nrecords:\n{records}"
SIGN_IN = "  deepseek-account-platform/default:\n    kind: grant\n    payload:\n      version: 1\n      token: secret-token\n"


@pytest.mark.parametrize(("env_key", "store", "model", "row"), [
    (True, "", "", None),  # the user's own configuration of the harness decides
    (True, "", "deepseek-v4-pro", ("deepseek-official", "deepseek-v4-pro")),
    (False, STORE.format(refs="", records=SIGN_IN), "", ("deepseek-account", "deepseek-flash")),
    (False, STORE.format(refs="  DEEPSEEK_API_KEY: sk-1\n", records=SIGN_IN), "deepseek-v4-pro", ("deepseek-official", "deepseek-v4-pro")),
    (True, "", '["deepseek-account","deepseek-v4-pro"]', ("deepseek-account", "deepseek-v4-pro")),
], ids=["own default", "key", "signed in", "both", "pair"])
def test_the_model_runs_on_the_route_the_user_is_signed_in_for(home, monkeypatch, env_key, store, model, row):
    from ma_worker.adapters.dsh_adapter import model_row

    if not env_key:
        monkeypatch.delenv("DEEPSEEK_API_KEY")
    if store:
        (home / ".credentials.yaml").write_text(store, encoding="utf-8")
    found = model_row(model, "")
    assert (found and (found["config"]["provider"], found["config"]["model"])) == row


def test_a_sign_out_leaves_no_login_and_values_are_not_kept(home, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    # The last three are there as soon as somebody opens its web page, before any sign-in.
    device = "".join(f"  {name}:\n    kind: grant\n" for name in (
        "deepseek-account-platform/device", "client-connection/browser-session", "client-remote-connection/browser-session",
        "host-authentication-token/device-credentials-0a1b"))
    (home / ".credentials.yaml").write_text(STORE.format(refs="", records=device), encoding="utf-8")
    assert discovery.dsh_logins() == set()
    assert discovery._login_state("dsh", "/bin/dsh") == "logged_out"
    (home / ".env").write_text("DEEPSEEK_API_KEY=sk-in-a-file\n", encoding="utf-8")
    assert discovery.dsh_logins() == {"DEEPSEEK_API_KEY"}
    assert discovery._login_state("dsh", "/bin/dsh") == "logged_in"


def _npm(tmp_path, engines):
    """A launcher as npm lays it out: a link into the package on Linux, a file beside `node_modules` on Windows."""
    package = tmp_path / "node_modules" / "@deepseek-ai" / "dsh"
    (package / "lib").mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "engines": {"node": engines}}), encoding="utf-8")
    launcher = tmp_path / "dsh.cmd"
    launcher.write_text(r'@"%~dp0\node_modules\@deepseek-ai\dsh\lib\bin.js" %*', encoding="utf-8")
    return str(launcher)


@pytest.mark.parametrize(("node", "engines", "words"), [
    ("v20.20.2", "^24.22.3 || >=26.13.1", "needs Node.js 24.22.3 or a later 24, or 26.13.1 or later; this computer has v20.20.2"),
    ("v24.22.2", "^24.22.3 || >=26.13.1", "this computer has v24.22.2"),
    ("v25.1.0", "^24.22.3 || >=26.13.1", "this computer has v25.1.0"),
    ("v24.24.0", "^24.22.3 || >=26.13.1", ""), ("v27.0.0", "^24.22.3 || >=26.13.1", ""),
    ("v20.20.2", ">=20", ""), ("v20.20.2", "*", ""),  # a later release may ask for something else
    (None, "^24.22.3 || >=26.13.1", "this computer has none"),
])
def test_a_node_too_old_is_said_in_words_and_the_tool_is_not_usable(tmp_path, home, monkeypatch, node, engines, words):
    launcher = _npm(tmp_path, engines)
    found = {"dsh": launcher, **({"node": "/bin/node"} if node else {})}
    monkeypatch.setattr(discovery.shutil, "which", lambda name, **_: found.get(name))
    monkeypatch.setattr(discovery, "_probe_version", lambda path, *_, **__: node if path == "/bin/node" else "0.3.0")
    monkeypatch.setattr(discovery, "_CLI_VERSION_CACHE", {})
    (tool_,) = [t for t in discovery.discover_host_tools(include_mock=False) if t["binary"] == "dsh"]
    assert (tool_["executor_type"], tool_["available"]) == ("dsh", not words)
    assert words in tool_["detail"] and (tool_["login_command"], tool_["login_state"]) == ("dsh web", "logged_in")
    problem = discovery.dsh_node_problem()
    assert bool(problem) == bool(words) and (not problem or words in english(problem))


@pytest.mark.parametrize(("node", "words"), [("v20.20.2", "this computer has v20.20.2"), (None, "has none"), ("v24.24.0", "Not found in PATH")])
def test_what_it_needs_is_said_before_anyone_installs_it(home, monkeypatch, node, words):
    monkeypatch.setattr(discovery.shutil, "which", lambda name, **_: "/bin/node" if name == "node" and node else None)
    monkeypatch.setattr(discovery, "_probe_version", lambda *_, **__: node)
    monkeypatch.setattr(discovery, "_CLI_VERSION_CACHE", {})
    (tool_,) = [t for t in discovery.discover_host_tools(include_mock=False) if t["binary"] == "dsh"]
    assert not tool_["available"] and words in tool_["detail"]


@pytest.fixture
def sched(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker")
    storage = BrokerStorage(config.db_path)
    try:
        yield BrokerScheduler(storage, config)
    finally:
        storage.close()


def _tool(**more):
    return {"name": "DeepSeek Harness", "executor_type": "dsh", "available": True, "binary": "dsh",
            "recommended_agent_id": "local-deepseek-1", "adapter_mode": "cli_exec", **more}


def test_a_new_computer_runs_it_like_the_other_tools_and_an_agent_added_through_acp_stays(sched, tmp_path):
    def pair():
        token = sched.create_pairing_token()["pairing_token"]
        return sched.pair_worker_node(pairing_token=token, node_id="desk", discovered_tools=[_tool()])

    assert {e["agent_id"]: e["enabled"] for e in pair()["executors"]}["local-deepseek-1"] is True
    old = {"agent_id": "local-dsh-1", "executor_type": "acp", "command": ["dsh", "--profile", "acp"]}
    sched.upsert_node_executor("laptop", old)
    sched.upsert_node_executor("laptop", {"agent_id": "local-deepseek-1", "executor_type": "dsh", "reasoning_effort": "off"})
    kept = {e["agent_id"]: e for e in sched.get_worker_runtime_config("laptop")["executors"]}
    assert (kept["local-dsh-1"]["executor_type"], kept["local-dsh-1"]["command"]) == ("acp", old["command"])
    assert (kept["local-deepseek-1"]["binary"], kept["local-deepseek-1"]["reasoning_effort"]) == ("dsh", "off")
    adapters = build_adapters_from_config(WorkerConfig(node_id="laptop", local_root=tmp_path, enabled_executors=list(kept.values())))
    assert {name: type(a).__name__ for name, a in adapters.items()} == {"local-dsh-1": "AcpAdapter", "local-deepseek-1": "DshAdapter"}


def test_another_attempt_never_gets_its_session(sched):
    """The harness refuses a session recorded in another directory, and every attempt has its own."""
    sched.register_worker({
        "schema_version": "1.0", "node_id": "desk", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": agent, "executor_type": kind, "adapter_mode": "cli_exec", "health": "READY", "health_detail": "",
            "capabilities": [], "max_concurrency": 1, "current_load": 0,
        } for agent, kind in (("my-dsh", "dsh"), ("my-codex", "codex"))],
    })
    assert [sched._session_to_continue({"session_id": SID, "agent_id": agent}, agent) for agent in ("my-dsh", "my-codex")] == ["", SID]


@pytest.mark.skipif(not os.environ.get("MA_TEST_DSH_BIN"), reason="set MA_TEST_DSH_BIN to a real dsh; it talks to a stand-in only")
async def test_the_real_program_against_a_stand_in(tmp_path, home, monkeypatch):
    """`MA_TEST_DSH_BIN=/path/to/dsh`, with a Node.js it accepts first in PATH. No request leaves this machine."""
    from dsh_standin import DeepSeekStandIn

    worktree = tmp_path / "w"
    worktree.mkdir()
    subprocess.run(["git", "init", "-q", str(worktree)], check=True)
    (worktree / "AGENTS.local.md").write_text("LOCAL-NOTE-77", encoding="utf-8")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("THE WHOLE TASK", encoding="utf-8")
    task = ExecutionInvocation(
        task_id="t1", attempt_no=1, lease_id="l", worktree_path=worktree, prompt_file=prompt,
        output_summary_path=tmp_path / "a" / "executor-summary.json", artifact_dir=tmp_path / "a", permission_level="edit_net",
    )
    adapter = DshAdapter(dsh_bin=shutil.which(os.environ["MA_TEST_DSH_BIN"]), model_hint="deepseek-v4-pro")

    async def finish(handle):
        kinds = [event.kind async for event in adapter.stream_events(handle)]
        return kinds[-1], await adapter.collect_summary(handle)

    with DeepSeekStandIn() as api:
        monkeypatch.setenv("DEEPSEEK_BASE_URL", api.url)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("DSH_SESSION_LOG_ALLOW_CUSTOM_ENDPOINTS", "127.0.0.1")
        monkeypatch.setenv("DSH_TELEMETRY_MODE", "DISABLED")
        api.script = [("write", {"file_path": str(worktree / "made.txt"), "content": "x\n"}), json.dumps(SUMMARY)]
        handle = await adapter.start(task)
        kind, summary = await finish(handle)
        assert (kind, summary.summary) == ("finished", "Fixed the parser")
        assert (worktree / "made.txt").read_text(encoding="utf-8") == "x\n"
        sent = json.dumps(api.requests)
        assert "LOCAL-NOTE-77" in sent and "THE WHOLE TASK" in sent
        assert len(api.requests) == 2 and "dsh_session_log" not in sent  # no title request, no session log
        api.script = ['{"summary": "Round two"}']
        kind, summary = await finish(await adapter.send_followup(handle, "one more thing"))
        assert (kind, summary.summary) == ("finished", "Round two")
        assert "THE WHOLE TASK" in json.dumps(api.requests[-1])  # the session went on
        # Stopping it also ends the command it is running, which it starts in a session of its own.
        api.script = [("bash", {"command": "sleep 31557", "description": "Wait"})]
        handle = await adapter.start(task)
        steps = asyncio.create_task(finish(handle))

        def commands():
            listed = subprocess.run(["ps", "-A", "-o", "args="], capture_output=True, text=True).stdout.splitlines()
            return listed.count("sleep 31557")

        for _ in range(300):
            if commands():
                break
            await asyncio.sleep(0.1)
        assert commands()
        await adapter.cancel(handle, "stopped")
        assert handle.backend_ref["managed"].tree_exited and not commands()
        assert (await steps)[1].executor_status == "CANCELLED"
        api.script = []
        api.refuse = (402, "Insufficient Balance")
        handle = await adapter.start(task)
        assert (await finish(handle))[0] == "failed"
        assert "Top it up" in handle.backend_ref["environment_failure"]["detail"]
