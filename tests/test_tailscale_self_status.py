"""Local Tailscale status and its shared Studio polling cache."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from functools import partial

import httpx
import pytest

from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_runs
from ma_network import tailscale_doctor
from ma_network.tailscale_doctor import tailscale_self_status


@pytest.mark.parametrize(
    ("payload", "state", "detail"),
    [
        ({"BackendState": "Running", "Self": {"Online": True}}, "online", "Self.Online=true"),
        ({"BackendState": "Running", "Self": {"Online": False}}, "offline", "Self.Online=false"),
        ({"BackendState": "Running", "Self": {"Online": 1}}, "offline", "Self.Online=missing or invalid"),
        ({"BackendState": "Running", "Self": None}, "offline", "Self.Online=missing or invalid"),
        ({"BackendState": "Stopped", "Self": {"Online": True}}, "offline", "BackendState=Stopped"),
        ({"BackendState": "NeedsLogin"}, "offline", "BackendState=NeedsLogin"),
    ],
)
def test_self_status(payload, state, detail):
    def runner(cmd):
        assert cmd == ["tailscale-test", "status", "--json"]
        return 0, json.dumps(payload), ""

    result = tailscale_self_status(runner, "tailscale-test")
    assert result["state"] == state
    assert detail in result["detail"]


def test_self_status_nonzero_exit_has_bounded_error_summary():
    def runner(cmd):
        return 1, "", "cannot connect to tailscaled " + "x" * 300 + "\nmore output"

    result = tailscale_self_status(runner, "tailscale-test")
    assert result["state"] == "unavailable"
    assert "code 1" in result["detail"]
    assert "cannot connect to tailscaled" in result["detail"]
    assert len(result["detail"]) <= 200
    assert "\n" not in result["detail"]


def test_self_status_invalid_json():
    result = tailscale_self_status(lambda cmd: (0, "invalid", ""), "tailscale-test")
    assert result["state"] == "unavailable"
    assert "Invalid JSON" in result["detail"]


def test_self_status_runner_timeout():
    def runner(cmd):
        raise subprocess.TimeoutExpired(cmd, 5)

    result = tailscale_self_status(runner, "tailscale-test")
    assert result["state"] == "unavailable"
    assert "timed out" in result["detail"]


def test_self_status_default_runner_uses_five_second_timeout(monkeypatch):
    def run(cmd, *, timeout, **kwargs):
        assert cmd == ["tailscale-test", "status", "--json"]
        assert timeout == 5
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(tailscale_doctor.subprocess, "run", run)
    result = tailscale_self_status(tailscale_bin="tailscale-test")
    assert result["state"] == "unavailable"
    assert "timed out" in result["detail"]


@pytest.mark.parametrize(
    ("platform", "hint"),
    [
        ("linux", "sudo systemctl restart tailscaled"),
        ("win32", "Reconnect in the Tailscale client or restart the Tailscale service."),
    ],
)
def test_self_status_not_installed(monkeypatch, platform, hint):
    monkeypatch.setattr(tailscale_doctor.shutil, "which", lambda _: None)
    monkeypatch.setattr(tailscale_doctor.sys, "platform", platform)

    def runner(cmd):
        pytest.fail("The runner must not start when the Tailscale CLI is missing")

    result = tailscale_self_status(runner)
    assert result["state"] == "not_installed"
    assert "not found" in result["detail"]
    assert result["restart_hint"] == hint


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("network_mode", ["tailscale", "local", "lan", "public_https"])
async def test_live_tailscale_status_cache(tmp_path, monkeypatch, network_mode):
    loop_thread = threading.get_ident()
    calls = []
    now = 100.0

    def runner(cmd):
        assert threading.get_ident() != loop_thread
        calls.append(cmd)
        return 0, json.dumps({"BackendState": "Running", "Self": {"Online": len(calls) == 1}}), ""

    monkeypatch.setattr(live_runs, "tailscale_self_status", partial(tailscale_self_status, runner, "tailscale-test"))
    monkeypatch.setattr(live_runs, "monotonic", lambda: now)
    app = create_unified_app(BrokerConfig(data_dir=tmp_path, network_mode=network_mode), auto_seed_project=False)
    endpoints = ("/api/live/snapshot", "/api/live/status")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            headers={"Authorization": f"Bearer {app.state.operator_token}"},
        ) as client:
            async def get_status(path):
                response = await client.get(path)
                assert response.status_code == 200, response.text
                return response.json()["tailscale"]

            snapshot, status = await asyncio.gather(*(get_status(path) for path in endpoints))
            if network_mode == "tailscale":
                assert snapshot == status
                assert status["state"] == "online"
                assert len(calls) == 1

                now += 29
                assert await get_status(endpoints[0]) == status
                assert len(calls) == 1

                now += 1
                refreshed = await get_status(endpoints[1])
                assert refreshed["state"] == "offline"
                assert await get_status(endpoints[0]) == refreshed
                assert len(calls) == 2
            else:
                assert snapshot is None
                assert status is None
                assert not calls
    finally:
        app.state.storage.close()
