from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.schemas import validate_payload
from ma_worker.adapters import ClaudeCodeCliAdapter, CustomCliAdapter, ExecutionInvocation, claude_code_adapter
from ma_worker.adapters.claude_code_adapter import DEFAULT_ALLOWED_TOOLS
from ma_worker.brain_turns import turn_command
from ma_worker.daemon import WorkerDaemon, build_adapters_from_config
from ma_worker.discovery import discover_host_tools
from ma_worker.progress import workspace_diff_stats

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

STREAM = [
    {"type": "system", "subtype": "init", "session_id": "round-1", "model": "claude-actual"},
    {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Checking the worktree"},
        {"type": "tool_use", "id": "tool-1", "name": "Bash", "input": {"command": "git status --short"}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "tool-1", "content": "raw tool output", "is_error": False},
    ]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "Completed the task."},
]


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    binary = tmp_path / ("claude.exe" if os.name == "nt" else "claude")
    log = tmp_path / "cli-calls.jsonl"
    script = """import json, os, sys

args = sys.argv[1:]
prompt = sys.stdin.read() if args[:1] == ["-p"] else ""
with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as log:
    print(json.dumps({"args": args, "prompt": prompt, "cwd": os.getcwd()}), file=log)

if args == ["auth", "status"]:
    print(os.environ["FAKE_CLAUDE_AUTH"])
    sys.exit(int(os.environ.get("FAKE_CLAUDE_AUTH_EXIT", 0)))
if args == ["--version"]:
    print("2.1.0 (Claude Code)")
    sys.exit(0)
if args == ["--help"]:
    print("  --model <model>  Model for the current session. Use an alias (e.g. 'sonnet' or 'opus') or a full name.")
    sys.exit(0)
assert args[:4] == ["-p", "--output-format", "stream-json", "--verbose"]
print(os.environ["FAKE_CLAUDE_STREAM"])
sys.exit(int(os.environ.get("FAKE_CLAUDE_EXIT", 0)))
"""
    binary.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
    binary.chmod(0o755)
    if os.name == "nt":
        # Reuse Python as the fake executable's launcher on Windows, where shebangs are unavailable.
        import ma_worker.adapters.account as account
        import ma_worker.adapters.claude_code_adapter as claude
        import ma_worker.discovery as discovery

        def launch(command):
            return [sys.executable, *command] if command[0] == str(binary) else command

        spawn = claude.spawn_managed_process
        run = discovery.subprocess.run

        async def spawn_with_fake(command, **kwargs):
            return await spawn(launch(command), **kwargs)

        def run_with_fake(command, *args, **kwargs):
            return run(launch(command), *args, **kwargs)

        monkeypatch.setattr(claude, "spawn_managed_process", spawn_with_fake)
        monkeypatch.setattr(account, "spawn_managed_process", spawn_with_fake)
        monkeypatch.setattr(discovery.subprocess, "run", run_with_fake)
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-user-settings"))
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", '{"loggedIn": true, "authMethod": "claude.ai"}')
    monkeypatch.setenv("FAKE_CLAUDE_STREAM", "\n".join(map(json.dumps, STREAM)))

    def calls():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    return binary, calls


@pytest.fixture
def invocation(tmp_path):
    worktree = tmp_path / "worktree"
    artifacts = tmp_path / "artifacts"
    worktree.mkdir()
    artifacts.mkdir()
    prompt = artifacts / "prompt.md"
    prompt.write_text("Original task instructions", encoding="utf-8")
    return ExecutionInvocation("task-1", 1, "lease-1", worktree, prompt, artifacts / "summary.json", artifacts)


@pytest.mark.parametrize("configured,expected", [("ultra", ""), ("max", "max")])
def test_effort_in_registration_and_task_and_brain_commands(invocation, configured, expected):
    adapter = ClaudeCodeCliAdapter(claude_bin="claude-not-installed", reasoning_effort=configured)
    assert asyncio.run(adapter.probe()).reasoning_effort == expected
    brain, _ = turn_command(adapter, "claude_code", invocation, "prompt", claude_config=Path("mcp.json"))
    for command in (adapter.build_command(invocation), brain):
        if expected:
            assert command[command.index("--effort") + 1] == expected
        else:
            assert "--effort" not in command


def test_execute_and_resume(fake_claude, invocation):
    binary, calls = fake_claude
    adapter = ClaudeCodeCliAdapter(claude_bin=str(binary), model_hint="sonnet", reasoning_effort="high")

    async def exercise():
        profile = await adapter.probe()
        assert (profile.executor_type, profile.adapter_mode) == ("claude_code", "cli_exec")
        assert profile.available_models == ["sonnet", "opus", "haiku"]
        assert profile.to_registration_dict()["models_exhaustive"] is False
        assert profile.to_registration_dict()["cli_version"] == "2.1.0 (Claude Code)"
        await adapter.probe()  # Uses the cached help and version.
        assert adapter.instruction_file == "CLAUDE.local.md"
        first = await adapter.start(invocation)
        assert adapter.current_load == 1
        events = [event async for event in adapter.stream_events(first)]
        assert [event.kind for event in events] == ["started", "progress", "progress", "progress", "finished"]
        assert [event.message for event in events[1:4]] == [
            "💬 Checking the worktree", "🔧 `git status --short`", "🔧 `Bash` finished",
        ]
        summary = await adapter.collect_summary(first)
        assert (summary.executor_status, summary.summary) == ("SUCCESS", "Completed the task.")
        assert (summary.session_id, summary.model, summary.reasoning_effort) == ("round-1", "claude-actual", "high")

        invocation.output_summary_path.write_text('{"summary": "Stale summary"}', encoding="utf-8")
        followup = await adapter.send_followup(first, "Fix the failing assertion")
        assert [event.kind async for event in adapter.stream_events(followup)][-1] == "finished"
        assert (await adapter.collect_summary(followup)).summary == "Completed the task."
        assert adapter.current_load == 0

    asyncio.run(exercise())
    help_call, version_call, initial, resumed = calls()
    assert help_call["args"] == ["--help"]
    assert version_call["args"] == ["--version"]
    args = initial["args"]
    assert args[:4] == ["-p", "--output-format", "stream-json", "--verbose"]
    assert "--strict-mcp-config" in args
    assert args[args.index("--setting-sources") + 1] == "project,local"
    assert args[args.index("--model") + 1] == "sonnet"
    assert args[args.index("--effort") + 1] == "high"
    assert args[args.index("--permission-mode") + 1] == "acceptEdits"
    assert args[args.index("--add-dir") + 1] == str(invocation.artifact_dir)
    allowed = set(args[args.index("--allowedTools") + 1:])
    assert {"Read", "Glob", "Grep", "Bash(git status:*)", "Bash(pytest:*)"} <= allowed
    assert not allowed & {"Edit", "Write"}  # bare, they allow writing outside the worktree too
    assert "--resume" not in args
    assert initial["prompt"] == "Original task instructions"
    assert Path(initial["cwd"]) == invocation.worktree_path
    assert resumed["args"][resumed["args"].index("--resume") + 1] == "round-1"
    assert "Fix the failing assertion" in resumed["prompt"]
    assert str(invocation.output_summary_path) in resumed["prompt"]
    assert "Original task instructions" not in resumed["prompt"]


def test_verification_bash_rules_extend_configured_tools(invocation):
    python = "/home/u/.venvs/v/bin/python -m pytest"
    commands = [
        f"PYTHONDONTWRITEBYTECODE=1 {python} -p no:cacheprovider -q",
        f"{python} -v && npm run test -- --ci || node; git status --short | grep -q modified",
        'MODE="fast check" CI=1 npm run test -- --ci',
        'npm run "lint|format" -- --ci',
        'python -c "print 1"',
        'bash -lc "npm run test"',
        "npm run test -- --watch=false",
    ]
    adapter = ClaudeCodeCliAdapter(allowed_tools=["Read", "Bash(git status:*)"])
    invocation = replace(invocation, task_spec={"verification": {
        "commands": [
            {"cmd": command, "shell": True} if index < 3 else {"cmd": command}
            for index, command in enumerate(commands)
        ],
    }})

    args = adapter.build_command(invocation)
    assert args[args.index("--allowedTools") + 1:] == [
        "Read", "Bash(git status:*)",
        f"Bash({python}:*)", f"Bash(PYTHONDONTWRITEBYTECODE=1 {python}:*)",
        "Bash(npm run test:*)", "Bash(node)", "Bash(grep -q modified)",
        'Bash(MODE="fast check" CI=1 npm run test:*)',
        'Bash(npm run "lint|format":*)',
        'Bash(python -c "print 1")', 'Bash(bash -lc "npm run test")',
    ]


NO_WEB = {"deny": ["WebFetch", "WebSearch"]}
OWN_PROGRAMS_OFF = {"disableAllHooks": True, "apiKeyHelper": ""}


def _with_level(adapter, invocation, level, *, sandbox):
    adapter._sandbox_missing = {True: "", False: "none", None: None}[sandbox]  # what the probe found
    args = adapter.build_command(replace(invocation, permission_level=level))
    tools = args[args.index("--allowedTools") + 1:] if "--allowedTools" in args else []
    settings = json.loads(args[args.index("--settings") + 1]) if "--settings" in args else {}
    return args[args.index("--permission-mode") + 1], settings, set(tools)


def test_levels_with_an_os_sandbox(invocation, tmp_path):
    repo = tmp_path / "repo"
    git_dir = repo / ".git" / "worktrees" / "w"
    git_dir.mkdir(parents=True)
    (repo / ".git" / "objects").mkdir()
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (invocation.worktree_path / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    invocation = replace(invocation, project_env={"BSWAT_PROJECT_CACHE": "/cache/p"})
    adapter, report = ClaudeCodeCliAdapter(), str(invocation.artifact_dir)
    without = {key: _with_level(adapter, invocation, "", sandbox=key) for key in (True, False)}
    assert without[True] == without[False] == ("acceptEdits", {}, set(DEFAULT_ALLOWED_TOOLS))

    for level, denied, network, writable in (
        ("edit", NO_WEB, {"allowedDomains": [], "strictAllowlist": True}, [report]),
        ("edit_net", {}, {"allowedDomains": ["*"]}, [report, "/cache/p"]),
    ):
        mode, settings, tools = _with_level(adapter, invocation, level, sandbox=True)
        assert mode == "acceptEdits"
        assert settings == {
            "permissions": {"blockWritesOutsideWorkingDirectories": True, **denied}, **OWN_PROGRAMS_OFF,
            "sandbox": {
                "enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                "autoAllowBashIfSandboxed": True, "network": network,
                "filesystem": {"allowWrite": writable, "denyWrite": [str((repo / ".git").resolve())]},
            },
        }
        assert tools - set(DEFAULT_ALLOWED_TOOLS) == ({"WebFetch", "WebSearch"} if level == "edit_net" else set())
    adapter._sandbox_missing = ""
    packages = str(Path("/cache/p/packages/uv"))
    assert adapter._launch_env(replace(invocation, permission_level="edit_net"))["UV_CACHE_DIR"] == packages


def test_levels_without_an_os_sandbox(invocation):
    adapter = ClaudeCodeCliAdapter()
    outside_blocked = {"permissions": {"blockWritesOutsideWorkingDirectories": True}}
    assert _with_level(adapter, invocation, "edit", sandbox=False) == (
        "acceptEdits", {"permissions": {**outside_blocked["permissions"], **NO_WEB}}, set(DEFAULT_ALLOWED_TOOLS),
    )
    mode, settings, tools = _with_level(adapter, invocation, "edit_net", sandbox=False)
    assert (mode, settings) == ("acceptEdits", outside_blocked)
    assert {"WebFetch", "WebSearch", "Bash(npm:*)", "Bash(uv:*)", "Bash(python -m pip:*)"} <= tools
    # A list of the user's own stays as written.
    own = ClaudeCodeCliAdapter(allowed_tools=["Read", "Write"])
    assert _with_level(own, invocation, "edit_net", sandbox=False)[2] == {"Read", "Write"}

    for sandbox in (True, False):
        assert _with_level(adapter, invocation, "read", sandbox=sandbox) == ("dontAsk", OWN_PROGRAMS_OFF, set())
        assert _with_level(adapter, invocation, "full", sandbox=sandbox)[:2] == ("bypassPermissions", {})
    # Before any probe a run asks for the sandbox: the CLI refuses to start without one.
    assert _with_level(adapter, invocation, "edit", sandbox=None)[1]["sandbox"]["failIfUnavailable"]


@pytest.mark.skipif(sys.platform != "linux", reason="bubblewrap is Linux only")
@pytest.mark.parametrize(("version", "bwrap", "socat", "held"), [
    ("2.1.325 (Claude Code)", "exit 0", True, True),
    ("2.1.324 (Claude Code)", "exit 0", True, False),  # its sandbox does not protect a linked worktree
    ("2.1.358 (Claude Code)", "exit 1", True, False),  # installed, but the machine does not let it work
    ("2.1.358 (Claude Code)", "exit 0", False, False),
])
def test_gaps_follow_the_sandbox_this_machine_really_has(tmp_path, monkeypatch, version, bwrap, socat, held):
    monkeypatch.setattr(claude_code_adapter, "_sandbox_checks", {})
    monkeypatch.setattr(claude_code_adapter, "discover_cli_version", lambda exe: version)
    monkeypatch.setattr(claude_code_adapter, "discover_cli_models", lambda *args: [])
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    calls = tmp_path / "calls"
    programs = {"claude": "exit 0", "bwrap": f"echo x >> {calls}; {bwrap}", **({"socat": ""} if socat else {})}
    for name, body in programs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    adapter = ClaudeCodeCliAdapter()
    profile = asyncio.run(adapter.probe())
    asyncio.run(adapter.probe())
    gaps = {"edit": [], "edit_net": []} if held else {"edit": ["write", "network"], "edit_net": ["write"]}
    assert profile.permission_gaps == {"read": [], "full": [], **gaps}
    assert ("without a sandbox" in profile.health_detail) is not held
    assert not calls.exists() or calls.read_text(encoding="utf-8") == "x\n"  # tried once, then remembered
    # A version that cannot be read for once does not turn a confined executor into an unconfined one.
    monkeypatch.setattr(claude_code_adapter, "discover_cli_version", lambda exe: "")
    assert asyncio.run(adapter.probe()).permission_gaps == profile.permission_gaps
    monkeypatch.setattr(os, "geteuid", lambda: 0)  # the CLI does not skip its checks for root
    assert "full" not in asyncio.run(adapter.probe()).permission_gaps


@pytest.mark.skipif(os.name == "nt", reason="the sandbox is not available on Windows")
def test_placeholders_of_a_killed_sandbox_do_not_stay_in_the_worktree(fake_claude, invocation):
    binary, calls = fake_claude
    worktree = invocation.worktree_path
    (worktree / ".claude").mkdir()
    subprocess.run(["git", "init", "-q"], cwd=worktree, check=True)
    for name in (".tracked", ".bashrc", ".claude/settings.json", ".gitkeep"):
        (worktree / name).touch()
        (worktree / name).chmod(0o644 if name == ".gitkeep" else 0o666)
    subprocess.run(["git", "add", ".tracked"], cwd=worktree, check=True)
    assert workspace_diff_stats(worktree, EMPTY_TREE)["files_changed"] == 2  # .tracked and .gitkeep
    adapter = ClaudeCodeCliAdapter(claude_bin=str(binary))
    adapter._sandbox_missing = ""

    async def exercise():
        handle = await adapter.start(replace(invocation, permission_level="edit"))
        assert not (worktree / ".bashrc").exists()
        (worktree / ".zshrc").touch()
        (worktree / ".zshrc").chmod(0o666)
        async for _ in adapter.stream_events(handle):
            pass

    asyncio.run(exercise())
    assert sorted(p.name for p in worktree.iterdir()) == [".claude", ".git", ".gitkeep", ".tracked"]
    assert not any((worktree / ".claude").iterdir())
    assert "ignore them" in calls()[-1]["prompt"]


@pytest.mark.parametrize("invalid_segment", ["x\ny", "x\ry", "(x", "x)", "`x`", "$(x)"])
def test_unrepresentable_segment_skips_entire_verification_command(invocation, invalid_segment):
    adapter = ClaudeCodeCliAdapter(allowed_tools=[])
    invocation = replace(invocation, task_spec={"verification": {"commands": [
        {"cmd": f"npm run test && echo {invalid_segment} || git status", "shell": True},
        {"cmd": "node"},
    ]}})

    args = adapter.build_command(invocation)
    assert args[args.index("--allowedTools") + 1:] == ["Bash(node)"]


def test_verification_commands_do_not_introduce_wildcards(invocation):
    adapter = ClaudeCodeCliAdapter(allowed_tools=[])
    invocation = replace(invocation, task_spec={"verification": {"commands": [
        {"cmd": "npm run *", "shell": True}, {"cmd": 'node -e "a*b"'}, {"cmd": "npm run lint -- *.js", "shell": True},
    ]}})

    args = adapter.build_command(invocation)
    assert args[args.index("--allowedTools") + 1:] == ["Bash(npm run lint:*)"]


def test_no_verification_keeps_configured_tools(invocation):
    adapter = ClaudeCodeCliAdapter(allowed_tools=["Read", "Bash(git status:*)"])
    args = adapter.build_command(invocation)
    assert args[args.index("--allowedTools") + 1:] == ["Read", "Bash(git status:*)"]
    assert "--allowedTools" not in ClaudeCodeCliAdapter(allowed_tools=[]).build_command(invocation)


def test_fresh_structured_summary_preserves_cli_metadata(fake_claude, invocation):
    binary, _ = fake_claude
    adapter = ClaudeCodeCliAdapter(claude_bin=str(binary))

    async def exercise():
        handle = await adapter.start(invocation)
        invocation.output_summary_path.write_text(json.dumps({
            "executor_status": "BLOCKED_NEEDS_DECISION",
            "summary": "A decision is required.",
            "blockers": ["Pick an output format."],
            "model": "ignored-model",
        }), encoding="utf-8")
        assert [event.kind async for event in adapter.stream_events(handle)][-1] == "finished"
        return await adapter.collect_summary(handle)

    summary = asyncio.run(exercise())
    assert summary.executor_status == "BLOCKED_NEEDS_DECISION"
    assert summary.blockers == ["Pick an output format."]
    assert summary.model == "claude-actual"


def test_read_only_and_fresh_followup(fake_claude, invocation, monkeypatch):
    binary, calls = fake_claude
    monkeypatch.setenv("FAKE_CLAUDE_STREAM", "\n".join(map(json.dumps, STREAM[1:])))
    adapter = ClaudeCodeCliAdapter(claude_bin=str(binary), allowed_tools=["Write", "Bash"])

    async def exercise():
        first = await adapter.start(replace(invocation, sandbox_mode="read-only", task_spec={"verification": {
            "commands": [{"cmd": "npm run test"}],
        }}))
        assert [event.kind async for event in adapter.stream_events(first)][-1] == "finished"
        followup = await adapter.send_followup(first, "Review the edge case")
        assert [event.kind async for event in adapter.stream_events(followup)][-1] == "finished"
        assert (await adapter.collect_summary(followup)).model == ""

    asyncio.run(exercise())
    first, followup = calls()
    for call in (first, followup):
        args = call["args"]
        assert "--strict-mcp-config" in args
        assert args[args.index("--setting-sources") + 1] == "project,local"
        assert args[args.index("--permission-mode") + 1] == "dontAsk"
        assert args[args.index("--disallowedTools") + 1:] == ["Edit", "Write", "NotebookEdit", "Bash", "mcp__*"]
        assert args[args.index("--tools") + 1] == "Read,Glob,Grep"
        assert {"--resume", "--allowedTools", "--add-dir", "--model", "--effort"}.isdisjoint(args)
    assert followup["prompt"].startswith("Original task instructions")
    assert "Review the edge case" in followup["prompt"]


def test_read_only_summary_comes_from_the_final_message(fake_claude, invocation, monkeypatch):
    # B80: a read-only run has no Write tool, so it must not be asked to write the summary file; the adapter saves
    # the JSON the executor returns as its final message.
    from ma_worker.adapters.base import READ_ONLY_SUMMARY_NOTE

    binary, calls = fake_claude
    final = json.dumps({"executor_status": "SUCCESS", "summary": "Reviewed.", "review_findings": [
        {"severity": "HIGH", "file": "a.py", "line_start": 3, "message": "bug", "suggestion": "fix"},
    ]})
    result = {"type": "result", "subtype": "success", "is_error": False, "result": f"```json\n{final}\n```"}
    monkeypatch.setenv("FAKE_CLAUDE_STREAM", "\n".join(map(json.dumps, [*STREAM[:-1], result])))
    adapter = ClaudeCodeCliAdapter(claude_bin=str(binary))
    read_only = replace(invocation, sandbox_mode="read-only")

    async def exercise():
        first = await adapter.start(read_only)
        assert [event.kind async for event in adapter.stream_events(first)][-1] == "finished"
        followup = await adapter.send_followup(first, "Check the other module")
        assert [event.kind async for event in adapter.stream_events(followup)][-1] == "finished"
        return await adapter.collect_summary(first), await adapter.collect_summary(followup)

    first_summary, _ = asyncio.run(exercise())
    assert first_summary.summary == "Reviewed."
    assert first_summary.review_findings[0]["file"] == "a.py"
    assert json.loads(invocation.output_summary_path.read_text(encoding="utf-8"))["summary"] == "Reviewed."
    for call in calls():
        assert call["prompt"].endswith(READ_ONLY_SUMMARY_NOTE)
        assert "Overwrite the structured summary JSON" not in call["prompt"]
        assert "--add-dir" not in call["args"]

    # A workspace-write run keeps writing the file itself and gets no read-only note.
    monkeypatch.setenv("FAKE_CLAUDE_STREAM", "\n".join(map(json.dumps, STREAM)))
    invocation.output_summary_path.unlink()

    async def write_run():
        handle = await adapter.start(invocation)
        assert [event.kind async for event in adapter.stream_events(handle)][-1] == "finished"

    asyncio.run(write_run())
    assert READ_ONLY_SUMMARY_NOTE not in calls()[-1]["prompt"]
    assert not invocation.output_summary_path.exists()


@pytest.mark.parametrize(("result", "exit_code", "status", "summary"), [
    ({"subtype": "error_during_execution", "is_error": True, "errors": ["Execution failed"]},
     "0", "FAILED_EXECUTOR", "Execution failed"),
    (None, "0", "FAILED_EXECUTOR", "without a result"),
    ({"subtype": "success", "is_error": False, "result": "Completed the task."}, "1", "FAILED_EXECUTOR", "code 1"),
])
def test_terminal_result_and_exit_status(fake_claude, invocation, monkeypatch, result, exit_code, status, summary):
    binary, _ = fake_claude
    adapter = ClaudeCodeCliAdapter(claude_bin=str(binary))
    events = STREAM[:-1]
    if result is not None:
        events = [*events, {"type": "result", **result}]
    monkeypatch.setenv("FAKE_CLAUDE_STREAM", "\n".join(map(json.dumps, events)))
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", exit_code)

    async def exercise():
        handle = await adapter.start(invocation)
        assert [event.kind async for event in adapter.stream_events(handle)][-1] == "failed"
        report = await adapter.collect_summary(handle)
        assert report.executor_status == status
        assert summary in report.summary

    asyncio.run(exercise())


@pytest.mark.parametrize(("method", "exit_code", "mode"), [
    ("claude.ai", 0, "subscription"), ("api_key", 0, "api"), ("third_party", 0, "api"),
    ("none", 1, "unknown"), ("future_method", 0, "unknown"),
])
def test_probe_auth_uses_only_auth_status(fake_claude, monkeypatch, method, exit_code, mode):
    binary, calls = fake_claude
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", json.dumps({"loggedIn": exit_code == 0, "authMethod": method}))
    monkeypatch.setenv("FAKE_CLAUDE_AUTH_EXIT", str(exit_code))
    account = asyncio.run(ClaudeCodeCliAdapter(claude_bin=str(binary)).probe_account())
    assert account["auth_mode"] == mode
    assert account["windows"] == []
    assert account["source"] == "claude auth status"
    assert [call["args"] for call in calls()] == [["auth", "status"]]


@pytest.mark.parametrize("persist", [False, True])
def test_stream_quota_is_observed_and_reused(fake_claude, invocation, tmp_path, monkeypatch, persist):
    binary, calls = fake_claude
    limits = {
        "type": "rate_limit_event",
        "timestamp": "2026-12-06T12:00:00+09:00",
        "rate_limit_info": {"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": 0.125, "resetsAt": 3600},
            "seven_day": {"utilization": 0.75, "resetsAt": 86400},
        }},
    }
    earlier = {
        **limits,
        "timestamp": "2026-12-06T02:00:00Z",
        "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": 1}}},
    }
    missing_windows = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}
    events = [*STREAM[:-1], earlier, limits, earlier, missing_windows, STREAM[-1]]
    monkeypatch.setenv("FAKE_CLAUDE_STREAM", "\n".join(map(json.dumps, events)))
    state_dir = tmp_path / "worker-state"
    entry = {"agent_id": "local-claude-1", "executor_type": "claude_code", "binary": str(binary)}
    config = WorkerConfig(local_root=state_dir, enabled_executors=[entry])
    if persist:
        adapter = build_adapters_from_config(config)[entry["agent_id"]]
    else:
        adapter = ClaudeCodeCliAdapter(claude_bin=str(binary))

    async def exercise():
        assert (await adapter.probe_account())["windows"] == []
        handle = await adapter.start(invocation)
        assert [event.kind async for event in adapter.stream_events(handle)][-1] == "finished"
        return await adapter.probe_account()

    account = asyncio.run(exercise())
    assert account["auth_mode"] == "subscription"
    assert account["source"] == "claude stream"
    assert account["observed_at"] == "2026-12-06T03:00:00Z"
    assert account["windows"] == [
        {"name": "5h", "remaining_percent": 87.5, "resets_at": "1970-01-01T01:00:00Z"},
        {"name": "weekly", "remaining_percent": 25.0, "resets_at": "1970-01-02T00:00:00Z"},
    ]
    assert [call["args"][0] for call in calls()] == ["auth", "-p", "auth"]
    if not persist:
        assert not state_dir.exists()
        assert asyncio.run(ClaudeCodeCliAdapter(claude_bin=str(binary)).probe_account())["windows"] == []
        return

    cache = state_dir / "account_cache" / "local-claude-1.json"
    expected = {key: account[key] for key in ("windows", "observed_at")}
    assert json.loads(cache.read_text(encoding="utf-8")) == expected
    assert list(cache.parent.iterdir()) == [cache]

    restarted = WorkerDaemon(config)
    restored = restarted.adapters[entry["agent_id"]]
    assert restored is not adapter
    monkeypatch.setenv("FAKE_CLAUDE_STREAM", "\n".join(map(json.dumps, [earlier, STREAM[-1]])))

    async def exercise_restart():
        account = await restored.probe_account()
        assert account["source"] == "claude stream"
        assert {key: account[key] for key in expected} == expected
        handle = await restored.start(invocation)
        assert [event.kind async for event in restored.stream_events(handle)][-1] == "finished"
        account = await restored.probe_account()
        assert {key: account[key] for key in expected} == expected

    asyncio.run(exercise_restart())
    assert json.loads(cache.read_text(encoding="utf-8")) == expected

    assert restarted.apply_dynamic_executors([{**entry, "model_hint": "sonnet"}])
    reloaded = restarted.adapters[entry["agent_id"]]
    assert reloaded is not restored
    account = asyncio.run(reloaded.probe_account())
    assert {key: account[key] for key in expected} == expected


@pytest.mark.parametrize("cache_contents", [
    None,
    b"{broken json",
    b"\xff",
    b'{"windows":[{"name":"5h","remaining_percent":50,"resets_at":null}],"observed_at":"invalid"}',
    b'{"windows":[{"name":"5h","remaining_percent":true,"resets_at":null}],"observed_at":"2026-12-06T03:00:00Z"}',
])
def test_invalid_quota_cache_does_not_affect_probe(fake_claude, tmp_path, caplog, cache_contents):
    binary, calls = fake_claude
    cache = tmp_path / "account_cache" / "local-claude-1.json"
    if cache_contents is not None:
        cache.parent.mkdir()
        cache.write_bytes(cache_contents)
    with caplog.at_level("DEBUG", logger="ma_worker.adapters.claude_code_adapter"):
        adapter = ClaudeCodeCliAdapter(claude_bin=str(binary), local_root=tmp_path)

    account = asyncio.run(adapter.probe_account())
    assert account["source"] == "claude auth status"
    assert account["auth_mode"] == "subscription"
    assert account["windows"] == []
    assert "observed_at" not in account
    assert "Ignoring Claude quota cache" in caplog.text
    assert [call["args"] for call in calls()] == [["auth", "status"]]


def test_discovery_pairing_and_executor_config(fake_claude, invocation, tmp_path, monkeypatch):
    binary, calls = fake_claude
    monkeypatch.delenv("MA_DISABLE_MOCK", raising=False)
    monkeypatch.setattr("ma_worker.discovery.shutil.which", lambda name: str(binary) if name == "claude" else None)
    tools = discover_host_tools(include_mock=False)
    claude = next(tool for tool in tools if tool["binary"] == "claude")
    assert (claude["executor_type"], claude["adapter_mode"], claude["available"]) == ("claude_code", "cli_exec", True)
    assert claude["command_template"] is None
    assert claude["version"] == "2.1.0 (Claude Code)"
    # F53: discovery also reads the login state; nothing else runs the CLI.
    assert [call["args"] for call in calls()] == [["--version"], ["auth", "status"]]

    cfg = BrokerConfig(data_dir=tmp_path / "broker")
    storage = BrokerStorage(cfg.db_path)
    try:
        scheduler = BrokerScheduler(storage, cfg)
        pairing = scheduler.create_pairing_token()
        paired = scheduler.pair_worker_node(
            pairing_token=pairing["pairing_token"], node_id="node-1", discovered_tools=tools,
        )
        seeded = {entry["agent_id"]: entry for entry in paired["executors"]}
        assert seeded["local-mock-1"]["executor_type"] == "mock"
        native_seed = seeded[claude["recommended_agent_id"]]
        assert (native_seed["executor_type"], native_seed["binary"]) == ("claude_code", "claude")
        configured = scheduler.upsert_node_executor("node-1", {
            "agent_id": "local-claude-1", "executor_type": "claude_code", "allowed_tools": ["Read"],
        })["executor"]
        assert configured["binary"] == "claude"
    finally:
        storage.close()

    native, custom = build_adapters_from_config(WorkerConfig(local_root=tmp_path / "worker", enabled_executors=[
        configured,
        {"agent_id": "legacy-claude", "executor_type": "custom", "command_template": "claude -p"},
    ])).values()
    assert isinstance(native, ClaudeCodeCliAdapter)
    assert isinstance(custom, CustomCliAdapter)
    assert native.build_command(invocation)[-2:] == ["--allowedTools", "Read"]
    profile = asyncio.run(native.probe())
    validate_payload("worker-profile.schema.json", {
        "schema_version": "1.0", "node_id": "node-1", "host_os": "windows", "reported_at": utc_now_iso(),
        "executors": [profile.to_registration_dict()], "discovered_tools": tools,
    })
