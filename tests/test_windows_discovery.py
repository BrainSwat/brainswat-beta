"""B51/B52: what a Windows Worker reports about itself at pairing."""

from __future__ import annotations

from types import SimpleNamespace

from ma_core.config import WorkerConfig
from ma_worker import daemon as daemon_mod
from ma_worker import discovery


def _cursor(tools: list[dict]) -> dict:
    return next(t for t in tools if t["name"] == "Cursor Agent CLI")


def test_cursor_editor_launcher_is_not_the_agent_cli(monkeypatch):
    # B51: on Windows `cursor` is the editor's cursor.CMD launcher; it must not become an executor.
    found = {"cursor": r"C:\Users\u\AppData\Local\Programs\cursor\resources\app\bin\cursor.CMD"}
    monkeypatch.setattr(discovery.shutil, "which", lambda name: found.get(name))
    monkeypatch.setattr(discovery, "_probe_version", lambda *a, **k: "3.32.25")
    tool = _cursor(discovery.discover_host_tools(include_mock=False))
    assert tool["available"] is False
    assert "cursor-agent" in tool["detail"]


def test_posix_only_template_is_not_offered_on_windows(monkeypatch):
    monkeypatch.setattr(discovery.shutil, "which", lambda name: "/opt/cursor-agent" if name == "cursor-agent" else None)
    monkeypatch.setattr(discovery, "_probe_version", lambda *a, **k: "1.0")
    monkeypatch.setattr(discovery.sys, "platform", "win32")
    tool = _cursor(discovery.discover_host_tools(include_mock=False))
    assert tool["available"] is False
    assert "POSIX shell" in tool["detail"]
    monkeypatch.setattr(discovery.sys, "platform", "linux")
    assert _cursor(discovery.discover_host_tools(include_mock=False))["available"] is True


def test_tailscale_worker_reports_its_own_tailscale_ip(monkeypatch, tmp_path):
    # B52: the registration used to say 127.0.0.1 for a node reached over Tailscale.
    report = SimpleNamespace(public_route_preserved=True, warnings=[], self_ips=["fd7a:115c::5", "100.100.10.7"])
    monkeypatch.setattr(daemon_mod, "check_tailscale_health", lambda **kw: report)
    cfg = WorkerConfig(node_id="win", local_root=tmp_path, network_mode="tailscale", allow_loopback_dev=False)
    worker = daemon_mod.WorkerDaemon(cfg)
    worker.verify_network_baseline()
    assert worker.config.tailscale_ip == "100.100.10.7"
