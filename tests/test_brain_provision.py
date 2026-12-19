"""F2 / B1: activating a Brain registers a server command that works outside the Worker, and proves it."""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import threading
import time
import tomllib
from pathlib import Path

import httpx
import pytest
import uvicorn

from ma_core.config import BrokerConfig
from ma_broker.server import create_broker_app
from ma_worker import brain_provision
from ma_worker.brain_provision import (
    ServerLaunch,
    build_launch,
    ma_source_root,
    mcp_handshake,
    provision_brain,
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
