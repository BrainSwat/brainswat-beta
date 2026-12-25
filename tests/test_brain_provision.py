"""F2 / B1: activating a Brain registers a server command that works outside the Worker, and proves it."""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

import httpx
import pytest
import uvicorn

import ma_brain
from ma_core.config import BrokerConfig
from ma_broker.server import create_broker_app
from ma_worker import brain_provision
from ma_worker.brain_provision import (
    ServerLaunch,
    build_launch,
    ma_source_root,
    mcp_handshake,
    provision_brain,
    remove_brain_registration,
    store_brain_token,
)


@pytest.fixture
def broker_url(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = create_broker_app(BrokerConfig(data_dir=tmp_path / "broker", port=port))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            httpx.get(f"{url}/api/health", trust_env=False)
            break
        except httpx.TransportError:
            time.sleep(0.05)
    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        app.state.storage.close()


def unused_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def test_launch_carries_its_own_pythonpath_and_token_reference(tmp_path):
    token_file = store_brain_token(tmp_path, "planner", "s3cret")
    launch = build_launch(broker_url="http://b:8443/", token_file=token_file, cwd=tmp_path)
    assert launch.env["PYTHONPATH"] == str(ma_source_root())
    assert (ma_source_root() / "ma_brain" / "mcp_server.py").is_file()
    assert launch.args[-2:] == ["--brain-token-ref", f"file:{token_file}"]
    assert "--broker-url" in launch.args and "http://b:8443" in launch.args
    assert "s3cret" not in launch.display()  # the token never appears in a registered command
    if os.name != "nt":
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    with pytest.raises(ValueError):
        store_brain_token(tmp_path, "../escape", "x")


def test_handshake_runs_the_registered_command_in_a_clean_environment(broker_url, monkeypatch, tmp_path):
    # The Worker's own PYTHONPATH must not make a broken registration look healthy (B1).
    monkeypatch.setenv("PYTHONPATH", str(ma_source_root()))
    launch = build_launch(broker_url=broker_url, cwd=tmp_path)
    shake = mcp_handshake(launch, call_tool="list_projects")
    assert shake["ok"], shake
    assert {"get_project_snapshot", "submit_task_dag", "await_events"} <= set(shake["tools"])
    assert shake["tool_call"]["ok"], shake

    # Disable site-packages for the negative probe so an installed BrainSwat cannot supply the module.
    broken = ServerLaunch(
        command=launch.command, args=["-S", *launch.args],
        env={**launch.env, "PYTHONPATH": str(tmp_path / "missing")}, cwd=launch.cwd,
    )
    failed = mcp_handshake(broken, timeout_sec=20)
    assert not failed["ok"]
    assert "No module named 'ma_brain'" in failed.get("stderr", ""), failed


def fake_cli(calls: list[list[str]], returncode: int = 0):
    def runner(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr="")
    return runner


@pytest.mark.timing
def test_claude_registration_in_the_chosen_scope(broker_url, tmp_path, monkeypatch):
    monkeypatch.setattr(brain_provision.shutil, "which", lambda name: f"/usr/bin/{name}")
    calls: list[list[str]] = []
    result = provision_brain(
        cli_type="claude", broker_url=broker_url, scope="project", project_dir=str(tmp_path),
        local_root=tmp_path / "worker", runner=fake_cli(calls),
    )
    remove, add = calls
    assert remove[1:] == ["mcp", "remove", "--scope", "project", "ma-broker"]
    assert add[1:8] == ["mcp", "add", "--scope", "project", "--transport", "stdio", "ma-broker"]
    assert add.index("ma-broker") < add.index("-e")  # -e is variadic in the real CLI
    assert f"PYTHONPATH={ma_source_root()}" in add
    server_argv = add[add.index("--") + 1:]
    assert server_argv[1:3] == ["-m", "ma_brain.mcp_server"] and broker_url in server_argv
    assert result.passed, result.checks
    assert [c["name"] for c in result.checks] == ["claude_mcp_add", "mcp_handshake", "broker_round_trip"]
    assert "PYTHONPATH=" in result.registered_command


@pytest.mark.timing
def test_deepseek_harness_is_connected_turn_by_turn_and_nothing_is_written_for_it(tmp_path, monkeypatch):
    monkeypatch.setattr(brain_provision, "mcp_handshake", lambda launch, **_: {
        "ok": True, "tools": brain_provision.REQUIRED_TOOLS, "tool_call": {"ok": True}})
    home = tmp_path / "home"
    home.mkdir()
    result = provision_brain(
        cli_type="dsh", broker_url="http://b:1", local_root=tmp_path / "worker", home=home, runner=fake_cli([]),
    )
    assert result.passed, result.checks
    assert [check["name"] for check in result.checks] == ["dsh_mcp_config", "mcp_handshake", "broker_round_trip"]
    assert not list(home.iterdir()) and not (tmp_path / "worker").exists()
    removed = remove_brain_registration(
        brain_id="old", local_root=tmp_path / "worker", home=home, runner=fake_cli([]),
        registrations=[{"cli_type": "dsh", "scope": "user", "project_dir": None}],
    )
    assert removed.passed and [check["name"] for check in removed.checks] == ["token_removed"]


def test_unreachable_broker_fails_the_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(brain_provision.shutil, "which", lambda name: f"/usr/bin/{name}")
    result = provision_brain(
        cli_type="cursor", broker_url=unused_url(), local_root=tmp_path / "worker", home=tmp_path,
    )
    assert not result.passed
    names = {c["name"]: c["passed"] for c in result.checks}
    assert names == {"cursor_mcp_config": True, "mcp_handshake": True, "broker_round_trip": False}


def test_codex_project_scope_writes_env_into_the_project_config(tmp_path, monkeypatch):
    monkeypatch.setattr(brain_provision.shutil, "which", lambda name: f"/usr/bin/{name}")
    project = tmp_path / "repo"
    project.mkdir()
    cfg = project / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text('model = "x"\n\n[mcp_servers.ma-broker]\ncommand = "old"\n', encoding="utf-8")
    launch = build_launch(broker_url="http://b:1", cwd=project)
    result = brain_provision.ProvisionResult()
    assert brain_provision.register_codex(launch, "project", result, home=tmp_path / "home")
    text = cfg.read_text(encoding="utf-8")
    assert 'model = "x"' in text and '"old"' not in text
    assert tomllib.loads(text)["mcp_servers"]["ma-broker"]["env"]["PYTHONPATH"] == str(ma_source_root())
    assert not (tmp_path / "home" / ".codex").exists()


def test_invalid_requests_are_refused_before_touching_any_cli(tmp_path):
    for kwargs, check in (
        ({"cli_type": "vim"}, "cli_type"),
        ({"cli_type": "claude", "scope": "global"}, "scope"),
        ({"cli_type": "claude", "scope": "project"}, "project_dir"),
        ({"cli_type": "claude", "project_dir": "relative/dir"}, "project_dir"),
    ):
        result = provision_brain(broker_url="http://b:1", local_root=tmp_path, **kwargs)
        assert [c["name"] for c in result.checks] == [check] and not result.passed


def test_activation_issues_the_brains_own_token_to_the_worker_only(tmp_path):
    from fastapi.testclient import TestClient
    from helpers import sample_project_cfg

    from ma_core.serve import create_unified_app

    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "b"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("shop"))
    body = {"project_ids": ["shop"], "node_id": "node-1", "cli_type": "claude", "scope": "user"}
    try:
        with TestClient(app) as client:
            first = client.post("/api/live/brains/planner/activate", json=body)
            assert first.status_code == 200, first.text
            assert first.json()["brain_created"] and "brain_token" not in first.text
            stored = sched.storage.query_one(
                "SELECT payload_json FROM node_diagnostics WHERE diag_id = ?", (first.json()["diag_id"],),
            )
            token = sched.storage.loads(stored["payload_json"])["brain_token"]
            assert sched.resolve_brain_token(token)["brain_id"] == "planner"
            shown = client.get(f"/api/live/diagnostics/{first.json()['diag_id']}").json()
            assert shown["payload"]["brain_token"] == "***"

            again = client.post("/api/live/brains/planner/activate", json=body)
            assert again.status_code == 200 and not again.json()["brain_created"]
            assert sched.resolve_brain_token(token) is None  # rotated: the old token no longer works

            sched.record_diagnostic_result(diag_id=again.json()["diag_id"], result={"status": "PASSED"})
            kept = sched.storage.query_one(
                "SELECT payload_json FROM node_diagnostics WHERE diag_id = ?", (again.json()["diag_id"],),
            )
            assert sched.storage.loads(kept["payload_json"])["brain_token"] == "***"  # dropped once answered

            assert client.post("/api/live/brains/planner/activate", json={**body, "project_ids": ["nope"]}).status_code == 400
            assert client.post("/api/live/brains/planner/activate", json={**body, "node_id": ""}).status_code == 400
            sched.revoke_brain("planner")
            assert client.post("/api/live/brains/planner/activate", json=body).status_code == 409
    finally:
        app.state.storage.close()


@pytest.mark.skipif(not shutil.which("claude"), reason="needs the real Claude Code CLI")
def test_registration_with_the_real_claude_cli(tmp_path):
    """The argument order is checked against the real `claude mcp add` (project scope writes only tmp_path)."""
    launch = build_launch(broker_url="http://127.0.0.1:1", cwd=tmp_path)
    result = brain_provision.ProvisionResult()
    assert brain_provision.register_claude(launch, "project", result), result.checks
    server = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["ma-broker"]
    assert server["args"] == launch.args and server["env"] == launch.env


@pytest.fixture
def activated(tmp_path):
    """A machine on which `old` was activated for every CLI, in the user's and in a project's configuration."""
    home, repo, root = tmp_path / "home", tmp_path / "repo", tmp_path / "worker"
    for directory in (home / ".gemini" / "config", repo):
        directory.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    token = store_brain_token(root, "old", "dead")

    def write(token_file):
        launch = build_launch(broker_url="http://b:1", token_file=token_file)
        entry = {"command": launch.command, "args": launch.args, "env": launch.env}
        for base in (home, repo):
            brain_provision.upsert_codex_server(base / ".codex" / "config.toml", launch)
            brain_provision.register_cursor(launch, "user", brain_provision.ProvisionResult(), home=base)
        for path in (home / ".claude.json", home / ".gemini" / "config" / "mcp_config.json", repo / ".mcp.json"):
            path.write_text(json.dumps({"mcpServers": {"ma-broker": entry}}), encoding="utf-8")

    write(token)
    brain_provision.install_gateway_credential(repo, "http://10.0.0.1:1", token)
    calls: list[list[str]] = []

    def remove(**fields):
        return remove_brain_registration(
            brain_id="old", local_root=root, home=home, runner=fake_cli(calls), registrations=[
                {"cli_type": "", "scope": scope, "project_dir": str(repo)} for scope in ("user", "project")
            ], **fields,
        )

    return home, repo, root, write, remove, calls


def test_revoking_removes_only_what_points_at_that_brains_token(activated, monkeypatch):
    """B178."""
    monkeypatch.setattr(brain_provision.shutil, "which", lambda name: f"/usr/bin/{name}")
    home, repo, root, write, remove, calls = activated
    user_config = home / ".codex" / "config.toml"
    user_config.write_text('model = "x"\n\n' + user_config.read_text(encoding="utf-8") + '\n[mcp_servers.mine]\ncommand = "m"\n',
                           encoding="utf-8")
    result = remove()
    assert result.passed, result.checks
    assert tomllib.loads(user_config.read_text(encoding="utf-8")) == {"model": "x", "mcp_servers": {"mine": {"command": "m"}}}
    for gone in (repo / ".codex" / "config.toml", repo / ".mcp.json", root / "brain_tokens" / "old"):
        assert not gone.exists()  # they held nothing else
    # Files the CLI keeps writing to are left to the CLI.
    assert sorted(call[1:] for call in calls) == [
        ["mcp", "remove", "--scope", "user", "ma-broker"], ["mcp", "remove", "ma-broker"],
    ]
    config = subprocess.run(["git", "-C", str(repo), "config", "--local", "--list"], capture_output=True, text=True).stdout
    assert "credential" not in config


def test_revoking_leaves_a_later_brains_entry_and_reports_what_it_could_not_edit(activated, monkeypatch):
    monkeypatch.setattr(brain_provision.shutil, "which", lambda name: f"/usr/bin/{name}")
    home, repo, root, write, remove, calls = activated
    write(store_brain_token(root, "new", "live"))
    before = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert remove().passed and calls == []
    assert (home / ".codex" / "config.toml").read_text(encoding="utf-8") == before
    assert (repo / ".mcp.json").is_file() and (root / "brain_tokens" / "new").is_file()
    (home / ".codex" / "config.toml").write_text("not toml [", encoding="utf-8")
    result = remove()
    assert not result.passed and (home / ".codex" / "config.toml").read_text(encoding="utf-8") == "not toml ["
    assert [c["name"] for c in result.checks if not c["passed"]] == ["codex_removed"]


def test_revoking_asks_every_machine_the_brain_was_activated_on(tmp_path):
    from fastapi.testclient import TestClient
    from helpers import sample_project_cfg

    from ma_core.serve import create_unified_app

    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "b"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("shop"))
    body = {"project_ids": ["shop"], "node_id": "node-1", "agent_id": "codex-1", "cli_type": "codex"}
    try:
        with TestClient(app) as client:
            with sched.storage.transaction() as conn:
                conn.execute(
                    "INSERT INTO worker_nodes (node_id, registration_json, last_seen_at) VALUES ('node-1', '{}', 0)",
                )
            for fields in ({"scope": "user"}, {"scope": "project", "project_dir": "/w"}, {"scope": "user"}):
                assert client.post("/api/live/brains/planner/activate", json={**body, **fields}).status_code == 200
            client.post("/api/live/brains/planner/activate", json={**body, "node_id": "deleted-node"})
            revoked = client.post("/api/live/brains/planner/revoke").json()
            (cleanup,) = revoked["cleanups"]
            assert revoked["revoked"] and cleanup["node_id"] == "node-1"
            diag = client.get(f"/api/live/diagnostics/{cleanup['diag_id']}").json()
            assert (diag["kind"], diag["status"], diag["agent_id"]) == ("unprovision_brain", "PENDING", "codex-1")
            assert diag["payload"] == {"brain_id": "planner", "registrations": [
                {"cli_type": "codex", "scope": "user", "project_dir": None},
                {"cli_type": "codex", "scope": "project", "project_dir": "/w"},
            ]}
            assert client.post("/api/live/brains/planner/revoke").json()["cleanups"] == []
    finally:
        app.state.storage.close()


@pytest.mark.parametrize(("started", "unneeded"), [
    # A planner turn waits for this server before its first model request, and the CLI starts it anew every turn.
    ("ma_brain.mcp_server", ("ma_broker.scheduler", "ma_worker.daemon")),
    # The CLI starts `ma-env` anew for every task with an Env; the Worker uses the same module without the MCP library.
    ("ma_worker.env_mcp", ("ma_worker.daemon", "ma_worker.adapters", "mcp")),
    # The MCP library takes nearly half of the server's start; the Broker loads `handoff_policy` at the first review.
    ("ma_core.serve, ma_brain.handoff_policy", ("mcp",)),
])
def test_a_process_starts_without_what_it_does_not_need(started, unneeded):
    code = f"import sys, {started}; print([m for m in {unneeded} if m in sys.modules])"
    found = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env={
        **os.environ, "PYTHONPATH": str(Path(ma_brain.__file__).resolve().parents[1])}).stdout
    assert found.strip() == "[]"
