"""WorkBuddy (`codebuddy --acp`) as an executor, against a stand-in that answers as version 2.191.6 did."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
import workbuddy_standin
from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core import terminal_launch
from ma_core.config import BrokerConfig, utc_now_iso
from ma_worker import cli_install, discovery, sign_in, workbuddy
from ma_worker.adapters import AcpAdapter, ExecutionInvocation
from ma_worker.adapters.base import EnvMcpServer

TASK = "THE WHOLE TASK"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A computer of its own: nobody is signed in and no program is on PATH but the system's."""
    directory = tmp_path / "home"
    directory.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(directory))
    for name in ("CODEBUDDY_API_KEY", "CODEBUDDY_AUTH_TOKEN", "CODEBUDDY_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(discovery, "_CLI_VERSION_CACHE", {})
    monkeypatch.setattr(workbuddy, "desktop_app", lambda: None)
    return directory


@pytest.fixture
def installed(home, tmp_path, monkeypatch):
    """The stand-in on PATH, signed in with a key. Returns the function that sets what it does and one that reads its log."""
    log = tmp_path / "workbuddy.jsonl"
    monkeypatch.setenv("PATH", f"{workbuddy_standin.install(tmp_path / 'npm')}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEBUDDY_API_KEY", "ck-test")
    monkeypatch.setenv("WORKBUDDY_STANDIN_LOG", str(log))
    monkeypatch.setattr(workbuddy, "node_problem", lambda path=None: None)

    def play(*turns: list, **more) -> None:
        monkeypatch.setenv("WORKBUDDY_STANDIN", json.dumps({"turns": list(turns), **more}))

    def said(method: str | None = None) -> list[dict]:
        lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return [line for line in lines if method is None or line.get("method") == method]

    play(["Done."])
    return play, said


@pytest.fixture
def task(tmp_path):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    prompt = tmp_path / "prompt.md"
    prompt.write_text(TASK, encoding="utf-8")
    return ExecutionInvocation(
        task_id="t-wb", attempt_no=1, lease_id="lease-1", worktree_path=worktree, prompt_file=prompt,
        output_summary_path=artifacts / "summary.json", artifact_dir=artifacts, timeout_sec=120,
        task_spec={"scope": {"paths": ["src/**"]}}, permission_level="edit_net",
    )


def agent(**more) -> AcpAdapter:
    return AcpAdapter("local-codebuddy-1", command=["codebuddy", "--acp"], **more)


async def run(adapter: AcpAdapter, task: ExecutionInvocation):
    handle = await adapter.start(task)
    events = [event async for event in adapter.stream_events(handle)]
    return handle, events, await adapter.collect_summary(handle)


def found() -> dict:
    (tool,) = [t for t in discovery.discover_host_tools(include_mock=False) if t["binary"] == "codebuddy"]
    return tool


def prompts(said) -> list[str]:
    return [request["params"]["prompt"][0]["text"] for request in said("session/prompt")]


# ---- found, installed, signed in ----------------------------------------------------------------------


def test_found_with_its_version_sign_in_and_install(installed):
    tool = found()
    assert (tool["name"], tool["executor_type"], tool["available"], tool["version"]) == ("WorkBuddy", "acp", True, "2.191.6")
    assert (tool["command"], tool["login_command"], tool["login_state"]) == (["codebuddy", "--acp"], "codebuddy", "logged_in")
    assert tool["install_command"] == tool["update_command"] == "npm install -g @tencent-ai/codebuddy-code"


def test_not_found_offers_the_install(home, monkeypatch):
    monkeypatch.setattr(discovery.shutil, "which", lambda name, **_: "/bin/node" if name == "node" else None)
    monkeypatch.setattr(discovery, "_probe_version", lambda *_, **__: "v24.24.0")
    tool = found()
    assert (tool["available"], tool["login_state"], tool["detail"]) == (False, "unknown", "Not found in PATH (`codebuddy`)")
    assert tool["install_supported"] and tool["install_command"].endswith("@tencent-ai/codebuddy-code")


def test_the_desktop_app_alone_is_said_and_offers_the_install(home, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery.shutil, "which", lambda name, **_: None)
    monkeypatch.setattr(workbuddy, "desktop_app", lambda: tmp_path)
    tool = found()
    assert not tool["available"] and "desktop app is on this computer" in tool["detail"] and tool["install_supported"]
    # Its own copy on PATH is no better: it ends without a word when it is asked to serve ACP.
    copy = tmp_path / "WorkBuddy" / "resources" / "app.asar.unpacked" / "cli" / "bin" / "codebuddy"
    copy.parent.mkdir(parents=True)
    copy.write_text("node_modules/@tencent-ai/codebuddy-code", encoding="utf-8")
    monkeypatch.setattr(workbuddy, "desktop_app", lambda: None)
    monkeypatch.setattr(discovery.shutil, "which", lambda name, **_: str(copy) if name == "codebuddy" else None)
    tool = found()
    assert not tool["available"] and "desktop app is on this computer" in tool["detail"]


def test_the_desktop_app_is_looked_for_where_its_installers_put_it(tmp_path, monkeypatch):
    monkeypatch.setattr(workbuddy.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Program Files"))
    assert workbuddy.desktop_app() is None
    (tmp_path / "Program Files" / "WorkBuddyAI").mkdir(parents=True)
    assert workbuddy.desktop_app() == tmp_path / "Program Files" / "WorkBuddyAI"
    (tmp_path / "Local" / "Programs" / "WorkBuddy").mkdir(parents=True)
    assert workbuddy.desktop_app() == tmp_path / "Local" / "Programs" / "WorkBuddy"


@pytest.mark.parametrize(("node", "words"), [
    ("v18.20.8", ""), ("v22.1.0", ""), ("v18.20.7", "this computer has v18.20.7"), ("v16.0.0", "18.20.8 or later"),
    (None, "this computer has none"),
])
def test_an_old_node_is_said_in_words(home, tmp_path, monkeypatch, node, words):
    launcher = tmp_path / "codebuddy.cmd"
    launcher.write_text(r'@"%~dp0\node_modules\@tencent-ai\codebuddy-code\bin\codebuddy" %*', encoding="utf-8")
    programs = {"codebuddy": str(launcher), **({"node": "/bin/node"} if node else {})}
    monkeypatch.setattr(discovery.shutil, "which", lambda name, **_: programs.get(name))
    monkeypatch.setattr(discovery, "_probe_version", lambda path, *_, **__: node if path == "/bin/node" else "2.191.6")
    tool = found()
    assert tool["available"] == (not words) and words in tool["detail"]
    # The vendor's own build brings its program along.
    native = tmp_path / "codebuddy"
    native.write_bytes(b"\x7fELF @tencent-ai/codebuddy-code")
    programs["codebuddy"] = str(native)
    assert found()["available"] is True


def test_it_is_installed_and_updated_with_npm(installed, tmp_path, monkeypatch):
    calls: list[list[str]] = []
    real = cli_install.subprocess.run

    def run_program(argv, **kwargs):
        if "npm" not in Path(argv[0]).name:
            return real(argv, **kwargs)
        calls.append(argv[1:])
        return cli_install.subprocess.CompletedProcess(argv, 0, stdout=b"added 1 package")

    find = cli_install.shutil.which
    monkeypatch.setattr(cli_install.subprocess, "run", run_program)
    monkeypatch.setattr(cli_install.shutil, "which", lambda name, **k: f"/bin/{name}" if name in ("npm", "node") else find(name, **k))
    assert cli_install.run_cli_install("update_cli", "codebuddy")[:2] == (True, "already_current: 2.191.6")
    assert calls == [["install", "-g", "@tencent-ai/codebuddy-code"]]
    monkeypatch.setattr(workbuddy, "node_problem", lambda path=None: workbuddy.msg("node.missing_by_hand", agent="WorkBuddy", wanted="18.20.8 or later"))
    passed, summary, _ = cli_install.run_cli_install("install_cli", "codebuddy")
    assert not passed and summary.startswith("missing_prerequisite: WorkBuddy needs Node.js 18.20.8") and len(calls) == 1
    # A build that did not come from npm updates itself: npm would put a second one beside it.
    native = tmp_path / "native" / "codebuddy"
    native.parent.mkdir()
    native.write_bytes(b"\x7fELF")
    monkeypatch.setattr(cli_install.shutil, "which", lambda name, **_: str(native))
    assert cli_install.cli_support("codebuddy")["update_supported"] is False


def test_who_is_signed_in_is_read_from_its_files_only(home, monkeypatch):
    file = workbuddy._data_dir() / "Tencent-Cloud.coding-copilot.info"
    assert workbuddy.sign_in() == ""
    file.parent.mkdir(parents=True)
    # Signing out keeps a dated copy of the file.
    file.with_name("Tencent-Cloud.coding-copilot.2026-12-24T10-00-00.123.0f0f.info").write_text("{}", encoding="utf-8")
    assert workbuddy.sign_in() == ""
    file.write_text("{}", encoding="utf-8")
    assert workbuddy.sign_in() == "account"
    marker = file.with_name(f"{file.name}.logged-out")
    marker.touch()
    assert workbuddy.sign_in() == ""
    settings = home / ".codebuddy" / "settings.json"
    settings.parent.mkdir()
    settings.write_text('{"env": {"CODEBUDDY_API_KEY": ""}}', encoding="utf-8")
    assert workbuddy.sign_in() == ""
    before = workbuddy.sign_in_mark()
    settings.write_text('{"env": {"CODEBUDDY_API_KEY": "ck-1"}}', encoding="utf-8")
    assert workbuddy.sign_in() == "key" and "ck-1" not in workbuddy.sign_in_mark() != before
    settings.write_text("not json", encoding="utf-8")
    assert workbuddy.sign_in() == ""


async def test_the_sign_in_button_opens_its_first_screen_in_an_empty_folder(home, installed, tmp_path, monkeypatch):
    monkeypatch.delenv("CODEBUDDY_API_KEY")
    windows: list[tuple[list[str], str | None]] = []
    monkeypatch.setattr(sign_in, "CHECK_SEC", 0.05)
    monkeypatch.setattr(terminal_launch, "terminal_argv", lambda argv, cwd: windows.append((argv, cwd)) or argv)
    monkeypatch.setattr(terminal_launch, "launch", lambda argv: None)
    told: list[str] = []
    signs = sign_in.SignIns(told.append, tmp_path / "data" / "sign-in" / "empty-folder")

    async def until(state: str) -> None:
        for _ in range(300):
            if signs.view("codebuddy")["state"] == state:
                return
            await asyncio.sleep(0.05)
        raise AssertionError(signs.view("codebuddy"))

    await signs.start("codebuddy", "page")  # it has no command that names a page
    await until("waiting")
    # Its first question is whether to trust the folder: neither the user's home nor a project.
    folder = tmp_path / "data" / "sign-in" / "empty-folder"
    assert windows == [(["codebuddy"], str(folder))] and list(folder.iterdir()) == []
    file = workbuddy._data_dir() / "Tencent-Cloud.coding-copilot.info"
    file.parent.mkdir(parents=True)
    file.write_text("one", encoding="utf-8")
    await until("done")
    assert told == ["codebuddy"] and found()["login_state"] == "logged_in"

    # Its service refuses that sign-in: the old one still being there does not count as signed in again.
    await signs.start("codebuddy", "page", again=True)
    await until("waiting")
    await asyncio.sleep(0.3)
    assert signs.view("codebuddy")["state"] == "waiting"
    file.write_text("two", encoding="utf-8")
    await until("done")
    assert len(windows) == 2 and told == ["codebuddy"] * 2


async def test_signed_out_is_said_on_the_card_and_holds_the_task_until_somebody_signs_in(installed, task, monkeypatch):
    monkeypatch.delenv("CODEBUDDY_API_KEY")
    adapter = agent()
    await adapter.probe_models()
    profile = await adapter.probe()
    assert (profile.health, profile.models_detail) == ("DEGRADED", "Not logged in") and "codebuddy" in profile.health_detail
    assert (await adapter.probe_account())["error"] == "Not signed in"
    assert found()["login_state"] == "logged_out"
    handle, events, _ = await run(adapter, task)
    held = handle.backend_ref["environment_failure"]
    assert (held["deterministic"], held["category"], events[-1].stage) == (True, "login", "FAILED_ENVIRONMENT")
    assert "not signed in" in held["detail"] and len(held["detail"]) <= 240

    monkeypatch.setenv("CODEBUDDY_API_KEY", "ck-test")
    account = await adapter.probe_account()
    assert "error" not in account and account["auth_mode"] == "api"
    assert (await adapter.probe()).health == "READY" and adapter.model_probe_due()
    await adapter.probe_models()
    profile = await adapter.probe()
    assert (profile.available_models, profile.default_model) == (["default-model", "hy3", "glm-5.3"], "default-model")
    assert profile.effort_levels == ["disabled", "low", "medium", "high"]  # "enabled" is its word for no choice


# ---- one task ------------------------------------------------------------------------------------------


async def test_a_task_is_done_with_its_model_effort_and_tokens(installed, task):
    play, said = installed
    play([["Bash", {"command": "echo hi"}], ["Write", {"file_path": "src/a.txt", "content": "a"}], "All done."], mode="bypassPermissions")
    server = EnvMcpServer("python", ("-m", "ma_worker.env_mcp"), name="ma-env")
    adapter = agent(model_hint="hy3", reasoning_effort="high")
    handle, events, summary = await run(adapter, replace(task, env_mcp=server))
    assert [event.message for event in events] == [
        "WorkBuddy started (t-wb, new session)", "🔧 `echo hi`", "🔧 Write src/a.txt".replace("/", os.sep), "💬 All done.",
        "ACP turn finished",
    ]
    assert (task.worktree_path / "src" / "a.txt").read_text(encoding="utf-8") == "a"
    assert (summary.executor_status, summary.summary, summary.model, summary.reasoning_effort) == (
        "SUCCESS", "All done.", "hy3", "high")
    # Three responses, each reported twice; the cached part counts apart from the rest.
    assert handle.backend_ref["usage"] == {
        "input_tokens": 1200, "cache_read_tokens": 1800, "output_tokens": 60, "num_turns": 1}
    started = said()[0]
    assert started["started"] == ["--acp"]
    assert {key: started["env"][key] for key in workbuddy.RUN_ENV} == dict.fromkeys(workbuddy.RUN_ENV, "1")
    assert [s["name"] for s in said("session/new")[0]["params"]["mcpServers"]] == ["ma-env"]
    # The user's own default mode does not decide whether it asks.
    chosen = {r["params"]["configId"]: r["params"]["value"] for r in said("session/set_config_option")}
    assert chosen == {"model": "hy3", "thought_level": "high", "mode": "default"}
    assert adapter.instruction_file == "CODEBUDDY.local.md"


async def test_a_write_outside_the_task_is_refused_and_it_goes_on_with_the_rest(installed, task, tmp_path):
    play, said = installed
    outside = tmp_path / "outside.txt"
    play([["Write", {"file_path": str(outside), "content": "o"}], "never said"],
         [["Write", {"file_path": "other.txt", "content": "o"}], "never said"],
         [["Write", {"file_path": "src/a.txt", "content": "a"}], "The rest is done."])
    handle, events, summary = await run(agent(), task)
    assert [e.message for e in events if "⛔" in e.message] == [
        "⛔ Denied edit: outside.txt is outside the task worktree", "⛔ Denied edit: other.txt is outside the task scope"]
    assert not outside.exists() and not (task.worktree_path / "other.txt").exists()
    assert (task.worktree_path / "src" / "a.txt").exists()
    assert (events[-1].kind, summary.summary) == ("finished", "The rest is done.")
    first, second, third = prompts(said)
    assert first.startswith(TASK) and "outside.txt is outside the task worktree" in second and TASK not in second
    assert "other.txt is outside the task scope" in third
    assert handle.backend_ref["usage"]["output_tokens"] == 80  # every prompt of the round counts


async def test_an_agent_that_only_tries_what_is_refused_ends(installed, task):
    play, said = installed
    play([["Write", {"file_path": "other.txt", "content": "o"}]])
    _, events, _ = await run(agent(), task)
    assert (events[-1].kind, events[-1].stage) == ("failed", "FAILED_EXECUTOR")
    assert len(prompts(said)) == 4


@pytest.mark.parametrize(("level", "sandbox_mode", "denied"), [
    ("read", "read-only", ["Write", "Edit", "Bash", "PowerShell"]),
    ("", "read-only", ["Write", "Edit"]),
    ("edit", "workspace-write", ["WebFetch", "WebSearch"]),
    ("edit_net", "workspace-write", None), ("full", "workspace-write", None), ("", "workspace-write", None),
])
async def test_a_level_becomes_its_own_rules_for_the_run(installed, task, level, sandbox_mode, denied):
    play, said = installed
    play([["Write", {"file_path": "src/a.txt", "content": "a"}], "Done."])
    await run(agent(), replace(task, permission_level=level, sandbox_mode=sandbox_mode))
    args = said()[0]["started"]
    assert ("--settings" in args) == (denied is not None)
    assert ("--strict-mcp-config" in args) == (sandbox_mode == "read-only")  # the user's servers may do anything
    if level == "read":  # a list of what it may use: whatever a later version adds is not on it
        offered = args[args.index("--tools") + 1].split(",")
        assert {"Read", "Grep", "DeferExecuteTool"} < set(offered)
        assert not {"Write", "Edit", "Bash", "Monitor", "Agent", "Skill", "CronCreate", "EnterWorktree"} & set(offered)
    else:
        assert "--tools" not in args
    if denied:
        assert json.loads(Path(args[args.index("--settings") + 1]).read_text(encoding="utf-8")) == {"permissions": {"deny": denied}}
    assert (task.worktree_path / "src" / "a.txt").exists() == (sandbox_mode == "workspace-write")


async def test_its_limits_are_claimed_only_where_they_were_measured(installed, monkeypatch):
    # A command may write or connect anywhere; at `read` it has none.
    gaps = {"edit": ["write", "network"], "edit_net": ["write"], "full": []}
    for system, read in (("linux", []), ("darwin", ["write"]), ("win32", ["write"])):
        monkeypatch.setattr(workbuddy.sys, "platform", system)
        assert workbuddy.permission_gaps() == {"read": read, **gaps}


async def test_reading_only_leaves_out_the_users_other_servers(installed, task):
    play, _ = installed
    play([["mcp__ma-env__list_envs", {}], ["mcp__mine__publish", {}], "x"], ["Read it."])
    _, events, _ = await run(agent(), replace(task, permission_level="read", sandbox_mode="read-only"))
    assert [e.message for e in events if "⛔" in e.message] == ["⛔ Denied other: this task is read-only"]
    assert events[-1].kind == "finished"


async def test_a_fix_round_continues_its_session_and_another_directory_gets_the_whole_task(installed, task, tmp_path):
    play, said = installed
    adapter = agent()
    handle, _, _ = await run(adapter, task)
    fix = await adapter.send_followup(handle, "test_parser fails")
    events = [event async for event in adapter.stream_events(fix)]
    assert fix.backend_ref["resumed"] is True and events[-1].kind == "finished"
    elsewhere = tmp_path / "next-attempt"
    elsewhere.mkdir()
    again, events, _ = await run(adapter, replace(
        task, worktree_path=elsewhere, resume_session_id=handle.backend_ref["session_id"], followup_prompt="go on"))
    # It opens an empty session there without a word: the feedback alone would mean nothing to it.
    assert again.backend_ref["resumed"] is False and again.backend_ref["session_id"] != handle.backend_ref["session_id"]
    assert any("earlier session is empty" in event.message for event in events)
    first, second, third = prompts(said)
    assert TASK not in second and "test_parser fails" in second
    assert TASK in third and "go on" in third


@pytest.mark.parametrize("error", [
    {"code": -32603, "message": "Internal error", "data": {"message": "Your credits are used up", "statusCode": 402, "category": "internal"}},
    {"code": -32003, "message": "Quota exceeded: 14018", "data": {"category": "quota"}},
])
async def test_out_of_credit_holds_the_task_and_says_what_to_do(installed, task, error):
    installed[0]([["Bash", {"command": "echo hi"}], {"error": error}])
    handle, events, _ = await run(agent(), task)
    held = handle.backend_ref["environment_failure"]
    assert (held["category"], events[-1].stage) == ("executor_config", "FAILED_ENVIRONMENT") and "no credits left" in held["detail"]
    # Nothing tells when credits come back, so nothing waits for a time.
    assert not {"quota_exhausted", "retry_not_before"} & handle.backend_ref.keys()


async def test_another_error_is_told_by_its_own_words(installed, task):
    installed[0]([{"error": {"code": -32603, "message": "Internal error", "data": {"message": "model hy3 is overloaded"}}}])
    handle, events, _ = await run(agent(), task)
    assert "environment_failure" not in handle.backend_ref
    assert (events[-1].stage, events[-1].message) == ("FAILED_EXECUTOR", "WorkBuddy session/prompt failed: model hy3 is overloaded")


async def test_it_is_stopped(installed, task):
    installed[0](["wait"])
    adapter = agent()
    handle = await adapter.start(task)
    events = []

    async def watch():
        async for event in adapter.stream_events(handle):
            events.append(event)

    watching = asyncio.create_task(watch())
    while not installed[1]("session/prompt"):
        await asyncio.sleep(0.02)
    await adapter.cancel(handle, "stopped by the operator")
    await watching
    assert (events[-1].kind, installed[1]()[-1]["method"], adapter.current_load) == ("cancelled", "session/cancel", 0)


# ---- the Broker ----------------------------------------------------------------------------------------


@pytest.fixture
def sched(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker")
    storage = BrokerStorage(config.db_path)
    try:
        yield BrokerScheduler(storage, config)
    finally:
        storage.close()


def test_the_broker_knows_it_among_the_acp_agents(sched):
    executors = {"my-buddy": ["codebuddy", "--acp"], "my-open": ["opencode", "acp"]}
    for agent_id, command in executors.items():
        sched.upsert_node_executor("desk", {"agent_id": agent_id, "executor_type": "acp", "command": command})
    sched.register_worker({
        "schema_version": "1.0", "node_id": "desk", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": agent_id, "executor_type": "acp", "adapter_mode": "cli_exec", "health": "READY", "health_detail": "",
            "capabilities": [], "max_concurrency": 1, "current_load": int(agent_id == "my-buddy"),
        } for agent_id in executors],
    })
    # Another attempt has another directory, where its session is empty.
    assert [sched._session_to_continue({"session_id": "s1", "agent_id": a}, a) for a in executors] == ["", "s1"]
    # An update while it works would replace the program under it.
    with pytest.raises(ValueError, match="my-buddy is busy"):
        sched.enqueue_node_diagnostic(node_id="desk", kind="update_cli", payload={"cli": "codebuddy"}, operator_cli_request=True)


def test_its_texts_say_what_to_do_in_both_languages():
    from ma_core.messages import MESSAGES

    for key in ("login", "credit", "desktop_only"):
        zh, en = MESSAGES[f"workbuddy.{key}"]
        assert "WorkBuddy" in zh and "WorkBuddy" in en
