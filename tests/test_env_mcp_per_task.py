"""B63: the `ma-env` MCP server travels with each task that has an Env instead of living in global CLI config.

Codex gets `-c mcp_servers.ma-env.*` overrides, Claude Code a Worker-owned `--mcp-config` file outside the worktree;
AGY has no per-run option and keeps its global registration, which the diagnostic says. A separate, operator-only
diagnostic action removes the global `ma-env` entries earlier Workers wrote.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest import mock

import pytest

from ma_core.config import WorkerConfig
from ma_core.security import env_lock_token
from ma_worker import diagnostics as diagnostics_module
from ma_worker.adapters import AgyCliOrSdkAdapter, CodexCliAdapter, ExecutionInvocation
from ma_worker.adapters.agy_adapter import AGY_ENV_MCP_GLOBAL_NOTE
from ma_worker.adapters.base import ENV_MCP_NAME, ENV_MCP_NO_PROXY, ENV_MCP_TOOL_TIMEOUT_SEC, env_mcp_server
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.diagnostics import DiagnosticResult
from ma_worker.workspace_git import PreparedWorktree
from tests.helpers import sample_task

AGENT = "agent-a"
ENV = {"id": "env-1", "name": "Lab", "env_type": "ssh", "host": "10.0.0.5", "permission": "inspect-only"}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


@pytest.fixture
def cli_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record every CLI the Worker would run; pretend `claude` and `agy` are installed."""
    calls: list[list[str]] = []

    def fake_run(argv, *args, **kwargs):
        calls.append([str(a) for a in argv])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(diagnostics_module.subprocess, "run", fake_run)
    monkeypatch.setattr(diagnostics_module.shutil, "which", lambda name: f"/usr/bin/{name}")
    return calls


def _invocation(tmp_path: Path, *, env_mcp=None, sandbox: str = "workspace-write", **kw) -> ExecutionInvocation:
    worktree, artifacts = tmp_path / "wt", tmp_path / "art"
    worktree.mkdir(exist_ok=True)
    artifacts.mkdir(exist_ok=True)
    prompt = artifacts / "prompt.md"
    prompt.write_text("Task", encoding="utf-8")
    return ExecutionInvocation(
        "t-1", 1, "l-1", worktree, prompt, artifacts / "executor-summary.json", artifacts,
        sandbox_mode=sandbox, env_mcp=env_mcp, **kw,
    )


def _codex_config(cmd: list[str]) -> dict:
    pairs = [cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg == "-c"]
    return tomllib.loads("\n".join(pairs))


def _daemon(tmp_path: Path, adapters: dict, *, envs: list | None = None) -> WorkerDaemon:
    daemon = WorkerDaemon(WorkerConfig(node_id="n", local_root=tmp_path / "worker"), adapters=adapters)
    daemon.env_policy_path.parent.mkdir(parents=True, exist_ok=True)
    daemon.env_policy_path.write_text(
        json.dumps({"node_id": "n", "envs": {"env-1": ENV}, "agent_envs": {AGENT: envs if envs is not None else [ENV]}}),
        encoding="utf-8",
    )
    return daemon


# --- one shared launch spec ------------------------------------------------------------------------------------


def test_launch_spec_is_built_once_and_rendered_per_cli(tmp_path: Path):
    policy = tmp_path / "env_policy.json"
    spec = env_mcp_server(policy, agent_id=AGENT)
    assert spec.command == sys.executable
    assert list(spec.args) == ["-m", "ma_worker.env_mcp", "--policy-file", str(policy), "--agent-id", AGENT]
    server = spec.claude_mcp_config()["mcpServers"][ENV_MCP_NAME]
    assert (server["command"], server["args"], server["env"]) == (spec.command, list(spec.args), {"NO_PROXY": ENV_MCP_NO_PROXY})
    assert spec.cli_add_args() == ["--env", f"NO_PROXY={ENV_MCP_NO_PROXY}", ENV_MCP_NAME, "--", spec.command, *spec.args]


@pytest.mark.parametrize("directory", ["Py", "Py测试📁", "Py\x7f"])
def test_codex_overrides_are_valid_toml_with_windows_paths(directory: str):
    python = rf"C:\Program Files\{directory}\python.exe"
    policy = rf"C:\ma\{directory}\env_policy.json"
    spec = env_mcp_server(policy, agent_id=AGENT, python=python)
    settings = _codex_config(spec.codex_overrides())["mcp_servers"][ENV_MCP_NAME]
    assert settings == {
        "command": python,
        "args": ["-m", "ma_worker.env_mcp", "--policy-file", policy, "--agent-id", AGENT],
        "env": {"NO_PROXY": ENV_MCP_NO_PROXY},
        "env_vars": ["MA_AGENT_ID", "PATH", "HOME", "USER"],
        "default_tools_approval_mode": "approve",
        "tool_timeout_sec": ENV_MCP_TOOL_TIMEOUT_SEC,
    }


# --- adapters --------------------------------------------------------------------------------------------------


def test_codex_command_carries_ma_env_overrides_and_writes_no_global_config(tmp_path: Path, home: Path):
    spec = env_mcp_server(tmp_path / "env_policy.json", agent_id=AGENT)
    adapter = CodexCliAdapter("codex-1", codex_bin="codex")
    fresh = adapter.build_command(_invocation(tmp_path, env_mcp=spec))
    resumed = adapter.build_command(_invocation(tmp_path, env_mcp=spec, resume_session_id="th-1", followup_prompt="fix"))
    for cmd in (fresh, resumed):
        settings = _codex_config(cmd)["mcp_servers"][ENV_MCP_NAME]
        assert settings["command"] == sys.executable
        assert settings["args"] == list(spec.args)
        assert settings["env_vars"] == ["MA_AGENT_ID", "PATH", "HOME", "USER"]
        assert settings["default_tools_approval_mode"] == "approve"
        assert settings["tool_timeout_sec"] == ENV_MCP_TOOL_TIMEOUT_SEC
        assert cmd[-1] == "-"
    assert resumed[-2] == "th-1"
    assert not (home / ".codex" / "config.toml").exists()


def test_claude_command_carries_mcp_config_outside_worktree(tmp_path: Path, home: Path):
    spec = env_mcp_server(tmp_path / "env_policy.json", agent_id=AGENT)
    invocation = _invocation(tmp_path, env_mcp=spec)
    cmd = ClaudeCodeCliAdapter("claude-1").build_command(invocation)
    config_path = Path(cmd[cmd.index("--mcp-config") + 1])
    assert config_path.parent == invocation.artifact_dir
    assert invocation.worktree_path not in config_path.parents
    assert json.loads(config_path.read_text(encoding="utf-8")) == spec.claude_mcp_config()
    assert "--strict-mcp-config" in cmd
    assert f"mcp__{ENV_MCP_NAME}" in cmd[cmd.index("--allowedTools"):]
    assert not (home / ".claude.json").exists()


@pytest.mark.parametrize("sandbox", ["workspace-write", "read-only"])
def test_commands_without_env_are_unchanged(tmp_path: Path, sandbox: str):
    spec = env_mcp_server(tmp_path / "env_policy.json", agent_id=AGENT)
    codex = CodexCliAdapter("codex-1", codex_bin="codex")
    claude = ClaudeCodeCliAdapter("claude-1")
    agy = AgyCliOrSdkAdapter("agy-1")
    plain = _invocation(tmp_path, sandbox=sandbox)
    assert all("ma-env" not in arg for arg in codex.build_command(plain))
    assert "--mcp-config" not in claude.build_command(plain)
    assert not ClaudeCodeCliAdapter.mcp_config_path(plain).exists()
    # The same invocation with an Env differs only by the added options.
    with_env = _invocation(tmp_path, sandbox=sandbox, env_mcp=spec)
    codex_env = codex.build_command(with_env)
    extra = spec.codex_overrides()
    assert codex_env == [*codex.build_command(plain)[:-1], *extra, "-"]
    # AGY cannot take it per run: its command line never changes.
    assert agy.build_command(with_env, "p") == agy.build_command(plain, "p")


def test_claude_read_only_run_gets_no_mcp_server(tmp_path: Path):
    spec = env_mcp_server(tmp_path / "env_policy.json", agent_id=AGENT)
    claude = ClaudeCodeCliAdapter("claude-1")
    with_env = _invocation(tmp_path, sandbox="read-only", env_mcp=spec)
    assert claude.build_command(with_env) == claude.build_command(_invocation(tmp_path, sandbox="read-only"))


def test_per_task_support_flags():
    assert CodexCliAdapter.per_task_env_mcp and ClaudeCodeCliAdapter.per_task_env_mcp
    assert not AgyCliOrSdkAdapter.per_task_env_mcp


# --- daemon: only tasks whose agent holds an Env get it ---------------------------------------------------------


class _Capture(ClaudeCodeCliAdapter):
    def __init__(self, agent_id: str) -> None:
        super().__init__(agent_id)
        self.invocations: list[ExecutionInvocation] = []

    async def start(self, invocation):
        self.invocations.append(invocation)
        raise RuntimeError("stop after capture")


def _run_executor(daemon: WorkerDaemon, adapter, tmp_path: Path) -> ExecutionInvocation:
    worktree = tmp_path / "repo"
    worktree.mkdir(exist_ok=True)
    art = tmp_path / "art-run"
    art.mkdir(exist_ok=True)
    spec = {**sample_task(project_id="p", run_id="r", task_id="t1", title="T", target_agent=adapter.agent_id), "base_commit": "0" * 40}
    claim = {"task_spec": spec, "lease_id": "l1"}

    async def no_heartbeats(*args, **kwargs):
        return None

    with (
        mock.patch.object(daemon, "_deliver_topology", mock.AsyncMock(return_value=None)),
        mock.patch.object(daemon, "_heartbeat_loop", no_heartbeats),
    ):
        asyncio.run(daemon._run_executor(claim, 1, adapter, PreparedWorktree(worktree, "agent/x", {}), art))
    (invocation,) = adapter.invocations
    return invocation


def test_daemon_passes_env_mcp_only_to_agents_with_an_env(tmp_path: Path, home: Path, cli_calls):
    with_env, without = _Capture(AGENT), _Capture("agent-b")
    daemon = _daemon(tmp_path, {AGENT: with_env, "agent-b": without})
    got = _run_executor(daemon, with_env, tmp_path)
    lock_context = got.env_lock_context
    # F62: the per-task server also knows the task worktree (the only local root its transfer tools may use).
    assert got.env_mcp == env_mcp_server(
        daemon.env_policy_path.resolve(), agent_id=AGENT, worktree=(tmp_path / "repo").resolve(), lock_context=lock_context,
    )
    # The lock context names this task's lease and holds a token for it, never the Worker's own credentials.
    context = json.loads(lock_context.read_text(encoding="utf-8"))
    assert context == {
        "task_id": "t1", "lease_id": "l1", "token": env_lock_token(daemon._hmac_secret, "t1", "l1"), "attempt_no": 1,
    }
    assert with_env._launch_env(got)["MA_ENV_LOCK_CONTEXT"] == str(lock_context)
    assert with_env._launch_env(got)["MA_ENV_WORKTREE"] == str((tmp_path / "repo").resolve())
    assert _run_executor(daemon, without, tmp_path).env_mcp is None
    # Syncing the policy on a Worker with only per-task CLIs touches no global config.
    daemon._sync_env_policy_and_mcp({"envs": {"env-1": ENV}, "agent_envs": {AGENT: [ENV]}})
    assert cli_calls == []
    assert not (home / ".codex").exists()


@pytest.mark.parametrize(("change", "named"), [
    ({}, True), ({"permission": "inspect-only"}, False), ({"worker_node_id": "other"}, False), ({"env_type": "docker"}, False),
])
def test_task_prompt_names_the_transfer_tools_only_when_they_can_be_used(tmp_path: Path, change: dict, named: bool):
    env = {**ENV, "worker_node_id": "n", "permission": "exec", "work_dir": "/srv/work", **change}
    daemon = _daemon(tmp_path, {}, envs=[env])
    spec = sample_task(project_id="p", run_id="r", task_id="t1", title="T", target_agent=AGENT)
    prompt = daemon._render_prompt_file(
        task_spec=spec, executor_type="codex_cli", worktree_path=tmp_path, artifact_dir=tmp_path,
        output_summary_path=tmp_path / "s.json",
    ).read_text(encoding="utf-8")
    assert "exec_on_env" in prompt
    assert ("sync_dir_to_env" in prompt) is named
    assert ("relayed: at most 180 s per command, no file transfer" in prompt) is (env["worker_node_id"] == "other")


def test_b62_prompt_promises_env_tools_only_when_the_run_gets_them(tmp_path: Path, home: Path, monkeypatch):
    daemon = _daemon(tmp_path, {"agy-1": AgyCliOrSdkAdapter("agy-1")})
    claude, agy = ClaudeCodeCliAdapter("c"), daemon.adapters["agy-1"]
    assert daemon._env_tools_attached(CodexCliAdapter("x"), "read-only")
    assert daemon._env_tools_attached(claude, "workspace-write")
    assert not daemon._env_tools_attached(claude, "read-only")
    # AGY has only the global registration: nothing yet, then refused, then in place.
    assert not daemon._env_tools_attached(agy, "workspace-write")
    monkeypatch.setattr(diagnostics_module.shutil, "which", lambda name: f"/bin/{name}")
    for code, attached in ((1, False), (0, True)):
        monkeypatch.setattr(
            daemon, "_run_cli", lambda argv, timeout=20, code=code: subprocess.CompletedProcess(argv, code, "", "refused"),
        )
        daemon._provision_env_mcp_for_local_clis(force=True)
        assert daemon._env_tools_attached(agy, "workspace-write") is attached

    prompt = daemon._render_prompt_file(
        task_spec=sample_task(project_id="p", run_id="r", task_id="t1", title="T", target_agent=AGENT),
        executor_type="agy_cli", worktree_path=tmp_path, artifact_dir=tmp_path,
        output_summary_path=tmp_path / "s.json", env_tools=False,
    ).read_text(encoding="utf-8")
    assert "tools not connected" in prompt and "`blockers`" in prompt and "exec_on_env" not in prompt


def test_agent_with_empty_env_list_gets_nothing(tmp_path: Path):
    daemon = _daemon(tmp_path, {}, envs=[])
    assert daemon._env_mcp_for_agent(AGENT) is None
    assert daemon._env_mcp_for_agent("") is None


def test_sync_never_writes_codex_config_or_runs_claude_mcp_add(tmp_path: Path, home: Path, cli_calls):
    daemon = _daemon(tmp_path, {"codex-1": CodexCliAdapter("codex-1"), "claude-1": ClaudeCodeCliAdapter("claude-1")})
    daemon._sync_env_policy_and_mcp({"envs": {"env-1": ENV}, "agent_envs": {AGENT: [ENV]}})
    result = DiagnosticResult()
    assert asyncio.run(daemon._diag_provision_env_mcp({"payload": {}}, result))
    assert not (home / ".codex" / "config.toml").exists()
    assert not any(call[1:3] == ["mcp", "add"] for call in cli_calls)
    details = {c["name"]: c["detail"] for c in result.checks}
    assert "no global config written" in details["CodexCliAdapter_ma_env"]
    assert "no global config written" in details["ClaudeCodeCliAdapter_ma_env"]


# --- AGY ------------------------------------------------------------------------------------------------------


def test_agy_is_still_registered_globally_and_the_diagnostic_says_so(tmp_path: Path, home: Path, cli_calls):
    daemon = _daemon(tmp_path, {"agy-1": AgyCliOrSdkAdapter("agy-1")})
    result = DiagnosticResult()
    assert asyncio.run(daemon._diag_provision_env_mcp({"payload": {}}, result))
    spec = env_mcp_server(daemon.env_policy_path.resolve())
    assert ["/usr/bin/agy", "mcp", "add", *spec.cli_add_args()] in cli_calls
    (check,) = [c for c in result.checks if c["name"] == "agy_ma_env"]
    assert "AGY only has a global configuration" in check["detail"]
    assert result.extra["notes"] == [AGY_ENV_MCP_GLOBAL_NOTE]
    assert any("AGY only has a global configuration" in line for line in result.logs)
    assert not (home / ".codex").exists()


# --- clearing the old global entries ----------------------------------------------------------------------------


USER_CODEX_CONFIG = """model = "gpt-5"
approval_policy = "on-request"

[mcp_servers.other]
command = "node"
args = ["server.js"]

[mcp_servers.ma-env]
command = "/usr/bin/python3"
args = ["-m", "ma_worker.env_mcp", "--policy-file", "/x/env_policy.json"]
default_tools_approval_mode = "approve"
tool_timeout_sec = 180

[mcp_servers.ma-env.env]
NO_PROXY = "127.0.0.1"

[projects."/home/u/code"]
trust_level = "trusted"

[mcp_servers.ma-env-extra]
command = "keep-me"
"""


def test_clear_globals_removes_only_ma_env_entries(tmp_path: Path, home: Path, cli_calls):
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir()
    codex_cfg.write_text(USER_CODEX_CONFIG, encoding="utf-8")
    daemon = _daemon(tmp_path, {"agy-1": AgyCliOrSdkAdapter("agy-1")})
    result = DiagnosticResult()
    assert asyncio.run(daemon._diag_provision_env_mcp({"payload": {"action": "clear_globals"}}, result))

    remaining = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert ENV_MCP_NAME not in remaining["mcp_servers"]
    assert remaining["mcp_servers"]["other"] == {"command": "node", "args": ["server.js"]}
    assert remaining["mcp_servers"]["ma-env-extra"] == {"command": "keep-me"}
    assert remaining["projects"] == {"/home/u/code": {"trust_level": "trusted"}}
    assert (remaining["model"], remaining["approval_policy"]) == ("gpt-5", "on-request")

    assert ["/usr/bin/claude", "mcp", "remove", ENV_MCP_NAME] in cli_calls
    assert ["/usr/bin/agy", "mcp", "remove", ENV_MCP_NAME] in cli_calls
    assert not any("add" in call for call in cli_calls)
    assert {c["name"] for c in result.checks} == {"codex_clear_ma_env", "claude_clear_ma_env", "agy_clear_ma_env"}

    # The next policy sync does not silently put AGY's entry back.
    cli_calls.clear()
    daemon._sync_env_policy_and_mcp({"envs": {"env-1": ENV}, "agent_envs": {AGENT: [ENV]}})
    assert cli_calls == []


def test_clear_globals_is_not_run_automatically(tmp_path: Path, home: Path, cli_calls):
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir()
    codex_cfg.write_text(USER_CODEX_CONFIG, encoding="utf-8")
    daemon = _daemon(tmp_path, {"codex-1": CodexCliAdapter("codex-1"), "claude-1": ClaudeCodeCliAdapter("claude-1")})
    daemon._sync_env_policy_and_mcp({"envs": {"env-1": ENV}, "agent_envs": {AGENT: [ENV]}})
    asyncio.run(daemon._diag_provision_env_mcp({"payload": {}}, DiagnosticResult()))
    assert codex_cfg.read_text(encoding="utf-8") == USER_CODEX_CONFIG
    assert not any("remove" in call for call in cli_calls)


def test_clear_globals_without_any_config_or_cli(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(diagnostics_module.shutil, "which", lambda name: None)
    daemon = _daemon(tmp_path, {})
    result = DiagnosticResult()
    assert asyncio.run(daemon._diag_provision_env_mcp({"payload": {"action": "clear_globals"}}, result))
    assert not (home / ".codex").exists()


def test_unknown_action_fails(tmp_path: Path):
    daemon = _daemon(tmp_path, {})
    result = DiagnosticResult()
    assert not asyncio.run(daemon._diag_provision_env_mcp({"payload": {"action": "nope"}}, result))
