"""F29: open a Brain or executor session in the system terminal, or show its command for copying."""

from __future__ import annotations

import os
from types import SimpleNamespace

import httpx
import pytest

from helpers import NO_GAPS, make_report, sample_project_cfg, sample_task
from ma_core import terminal_launch
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_git.worktree_manager import WorktreeManager

NODE = "laptop"
PID = "demo"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_commands_are_built_from_validated_ids_only():
    assert terminal_launch.brain_attach_argv("a1b2") == ["claude", "attach", "a1b2"]
    assert terminal_launch.executor_resume_argv("codex", "019a-uuid") == ["codex", "resume", "019a-uuid"]
    assert terminal_launch.executor_resume_argv("agy", "c1") == ["agy", "--conversation", "c1"]
    assert terminal_launch.executor_resume_argv("claude_code", "s1") == ["claude", "--resume", "s1"]
    for bad in ("", "x; rm -rf ~", "$(id)", "-flag", "a b"):
        with pytest.raises(ValueError):
            terminal_launch.brain_attach_argv(bad)
    for kind in ("custom", "dsh"):
        with pytest.raises(ValueError, match="cannot be continued in a terminal"):
            terminal_launch.executor_resume_argv(kind, "s1")
    assert terminal_launch.display_command(["claude", "attach", "a1"], "/tmp/my dir") == (
        "cd '/tmp/my dir' && claude attach a1"
    )


def test_terminal_choice_per_environment(tmp_path, monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".exe")
    wt = tmp_path / "wt.exe"
    wt.write_text("")
    wt.chmod(0o755)
    argv = terminal_launch.terminal_argv(["claude", "attach", "a1"], None, {"WSL_DISTRO_NAME": "Ubuntu",
                                                                            "PATH": str(tmp_path)})
    assert argv[:6] == [str(wt), "wsl.exe", "-d", "Ubuntu", "--", "bash"]
    assert argv[-1] == "claude attach a1; exec bash -l"
    with pytest.raises(terminal_launch.TerminalUnavailable, match="wt.exe"):
        terminal_launch.terminal_argv(["claude"], None, {"WSL_DISTRO_NAME": "Ubuntu", "PATH": "/nonexistent"})

    monkeypatch.setattr(terminal_launch.platform, "system", lambda: "Linux")
    with pytest.raises(terminal_launch.TerminalUnavailable, match="DISPLAY"):
        terminal_launch.terminal_argv(["claude"], None, {"PATH": str(tmp_path)})
    # The mocked platform selects the Linux launcher; shutil.which still uses the host's suffix rules.
    xterm = tmp_path / ("xterm.exe" if os.name == "nt" else "xterm")
    xterm.write_text("")
    xterm.chmod(0o755)
    assert terminal_launch.terminal_argv(["claude"], None, {"DISPLAY": ":0", "PATH": str(tmp_path)})[:2] == [
        str(xterm), "-e",
    ]


def test_windows_opens_the_session_through_powershell(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal_launch.platform, "system", lambda: "Windows")
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".exe")
    plain = terminal_launch.terminal_argv(["codex", "resume", "s1"], "C:\\it's; here", {"PATH": str(tmp_path)})
    assert plain[-1] == "Set-Location -LiteralPath 'C:\\it''s; here'; & 'codex' 'resume' 's1'" and "-NoExit" in plain
    wt = tmp_path / "wt.exe"
    wt.write_text("")
    wt.chmod(0o755)
    argv = terminal_launch.terminal_argv(["codex", "resume", "s1"], "C:\\it's; here", {"PATH": str(tmp_path)})
    # Windows Terminal splits its command line at every unescaped semicolon.
    assert argv[:3] == [str(wt), "-d", "C:\\it's\\; here"] and argv[-1] == "& 'codex' 'resume' 's1'"
    assert terminal_launch.display_command(["claude", "attach", "a1"], "C:\\my dir", windows=True) == (
        "cd 'C:\\my dir'; claude attach a1"
    )


@pytest.fixture
async def live(tmp_path, monkeypatch):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    app.state.embedded_worker = SimpleNamespace(
        config=SimpleNamespace(node_id=NODE), worktree_mgr=WorktreeManager(tmp_path / "repos", tmp_path / "wt"),
    )
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg(PID))
    for node, agent in ((NODE, "local-codex"), ("remote", "remote-agy")):
        sched.register_worker({
            "schema_version": "1.0", "node_id": node, "host_os": "linux", "reported_at": utc_now_iso(),
            "executors": [{
                "agent_id": agent, "executor_type": agent.split("-")[1],
                "adapter_mode": "cli_exec", "health": "READY", "health_detail": "", "capabilities": [],
                "permission_gaps": NO_GAPS,
                "max_concurrency": 1, "current_load": 0,
            }],
        })
    run_id = sched.create_or_update_run(project_id=PID, goal="terminal")["run_id"]
    for agent, sid in (("local-codex", "sess-local"), ("remote-agy", "sess-remote")):
        sched.submit_task_dag(project_id=PID, run_id=run_id, tasks=[
            sample_task(project_id=PID, run_id=run_id, task_id=f"t-{agent}", title="Terminal task", target_agent=agent),
        ])
        node = NODE if agent == "local-codex" else "remote"
        (claim,) = sched.claim_tasks(node_id=node, executor_ids=[agent])
        report = make_report(claim, idempotency_key=f"r-{agent}")
        report["session_id"] = sid
        sched.submit_report(report)
    launched: list[list[str]] = []
    monkeypatch.setattr(terminal_launch, "launch", lambda argv: launched.append(argv))
    monkeypatch.setattr(terminal_launch, "terminal_argv", lambda argv, cwd: ["term", *argv])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        yield client, launched


async def test_local_executor_session_opens_in_a_terminal(live):
    client, launched = live
    shown = await client.post("/api/live/sessions/terminal", json={"project_id": PID, "task_id": "t-local-codex"})
    assert shown.json() == {"command": "codex resume sess-local", "launched": False, "reason": ""}
    assert launched == []
    opened = await client.post("/api/live/sessions/terminal",
                               json={"project_id": PID, "task_id": "t-local-codex", "launch": True})
    assert opened.json()["launched"] is True
    assert launched == [["term", "codex", "resume", "sess-local"]]


async def test_a_task_session_opens_where_the_task_ran(live, tmp_path):
    client, _ = live
    worktree = WorktreeManager(tmp_path / "repos", tmp_path / "wt").short_worktree_path(PID, "t-local-codex", 1)
    worktree.mkdir()
    shown = await client.post("/api/live/sessions/terminal", json={"project_id": PID, "task_id": "t-local-codex"})
    assert shown.json()["command"] == terminal_launch.display_command(["codex", "resume", "sess-local"], str(worktree))


async def test_remote_session_and_cross_origin_are_not_launched(live):
    client, launched = live
    remote = await client.post("/api/live/sessions/terminal",
                               json={"project_id": PID, "task_id": "t-remote-agy", "launch": True})
    assert remote.json()["command"] == "agy --conversation sess-remote"
    assert remote.json()["launched"] is False and "another node" in remote.json()["reason"]
    forged = await client.post("/api/live/sessions/terminal", headers={"Origin": "http://evil.example"},
                               json={"project_id": PID, "task_id": "t-local-codex", "launch": True})
    assert forged.status_code == 403
    assert launched == []


async def test_only_managed_brains_can_be_attached(live):
    client, _ = live
    missing = await client.post("/api/live/sessions/terminal", json={"brain_id": "nobody"})
    assert missing.status_code == 400
    bad = await client.post("/api/live/sessions/terminal", json={})
    assert bad.status_code == 400
