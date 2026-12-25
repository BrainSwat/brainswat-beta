"""B51/B52: what a Windows Worker reports about itself at pairing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ma_core.config import WorkerConfig
from ma_worker import daemon as daemon_mod
from ma_worker import discovery


def _cursor(tools: list[dict]) -> dict:
    return next(t for t in tools if t["name"] == "Cursor Agent CLI (ACP)")


def test_cursor_editor_launcher_is_not_the_agent_cli(monkeypatch):
    # B51: on Windows `cursor` is the editor's cursor.CMD launcher; it must not become an executor.
    found = {"cursor": r"C:\Users\u\AppData\Local\Programs\cursor\resources\app\bin\cursor.CMD"}
    monkeypatch.setattr(discovery.shutil, "which", lambda name: found.get(name))
    monkeypatch.setattr(discovery, "_probe_version", lambda *a, **k: "3.32.25")
    tool = _cursor(discovery.discover_host_tools(include_mock=False))
    assert tool["available"] is False
    assert "cursor-agent" in tool["detail"]


def test_cursor_agent_runs_over_acp_and_a_bare_agent_must_be_cursors(monkeypatch, tmp_path):
    # Over ACP it needs no POSIX shell, so Windows gets it too.
    monkeypatch.setattr(discovery.sys, "platform", "win32")
    found = {"cursor-agent": "/opt/cursor-agent"}
    monkeypatch.setattr(discovery.shutil, "which", lambda name: found.get(name))
    tool = _cursor(discovery.discover_host_tools(include_mock=False))
    assert (tool["available"], tool["executor_type"], tool["command"]) == (True, "acp", ["cursor-agent", "acp"])
    # `agent` alone is some other program unless it resolves into Cursor's install.
    other = tmp_path / "agent"
    other.write_bytes(b"\x7fELF another agent")
    found.clear()
    found["agent"] = str(other)
    assert _cursor(discovery.discover_host_tools(include_mock=False))["available"] is False
    install = tmp_path / "cursor-agent" / "versions" / "1" / "cursor-agent"
    install.parent.mkdir(parents=True)
    install.write_bytes(b"\x7fELF")
    link = tmp_path / "bin" / "agent"
    link.parent.mkdir()
    try:
        link.symlink_to(install)
    except OSError:  # Windows without the right to make links
        pytest.skip("cannot create a symlink here")
    found["agent"] = str(link)
    tool = _cursor(discovery.discover_host_tools(include_mock=False))
    assert (tool["available"], tool["command"]) == (True, ["agent", "acp"])


def test_tailscale_worker_reports_its_own_tailscale_ip(monkeypatch, tmp_path):
    # B52: the registration used to say 127.0.0.1 for a node reached over Tailscale.
    report = SimpleNamespace(public_route_preserved=True, warnings=[], self_ips=["fd7a:115c::5", "100.100.10.7"])
    monkeypatch.setattr(daemon_mod, "check_tailscale_health", lambda **kw: report)
    cfg = WorkerConfig(node_id="win", local_root=tmp_path, network_mode="tailscale", allow_loopback_dev=False)
    worker = daemon_mod.WorkerDaemon(cfg)
    worker.verify_network_baseline()
    assert worker.config.tailscale_ip == "100.100.10.7"


@pytest.mark.parametrize(
    ("binary", "launcher", "command"),
    [
        # npm's Windows shim names the package.
        ("dsh", b'@"%~dp0\\node_modules\\@deepseek-ai\\dsh\\lib\\bin.js" %*', None),
        ("codebuddy", b'@"%~dp0\\node_modules\\@tencent-ai\\codebuddy-code\\bin\\codebuddy" %*', ["codebuddy", "--acp"]),
        # A native program: the crate name lies deep inside it.
        ("grok", b"\x7fELF" + b"\0" * (3 << 20) + b"crates/codegen/xai-grok-pager/src/main.rs", ["grok", "agent", "stdio"]),
    ],
)
def test_an_agent_sharing_a_common_name_is_found_only_from_its_own_launcher(monkeypatch, tmp_path, binary, launcher, command):
    own = tmp_path / "own" / binary
    own.parent.mkdir()
    own.write_bytes(launcher)
    other = tmp_path / binary
    other.write_bytes(b"\x7fELF another program of the same name")
    found = {binary: str(own)}
    monkeypatch.setattr(discovery.shutil, "which", lambda name: found.get(name))
    monkeypatch.setattr(discovery, "dsh_node_problem", lambda path: None)

    def tool() -> dict:
        return next(t for t in discovery.discover_host_tools(include_mock=False) if t["binary"] == binary)

    # DeepSeek Harness has an executor type of its own and is not offered through ACP beside it.
    assert (tool()["available"], tool()["executor_type"], tool().get("command")) == (True, "acp" if command else "dsh", command)
    assert len([t for t in discovery.discover_host_tools(include_mock=False) if t["binary"] == binary]) == 1
    found[binary] = str(other)
    assert tool()["available"] is False
