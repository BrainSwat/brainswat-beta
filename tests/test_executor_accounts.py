from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from ma_brain.handoff_policy import compact_workers
from ma_core.config import BrokerConfig, WorkerConfig
from ma_core.serve import create_unified_app
from ma_worker.adapters.account import account_result
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter, parse_agy_usage
from ma_worker.adapters.base import ExecutionHandle, ExecutionInvocation
from ma_worker.adapters.codex_adapter import (
    CodexCliAdapter,
    _latest_rollout_quota,
    parse_codex_login_status,
    parse_codex_rate_limits,
)
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon, build_adapters_from_config


@pytest.mark.parametrize(("output", "mode"), [
    ("Logged in using ChatGPT\n", "subscription"),
    ("Logged in using an API key\n", "api"),
    ("Not logged in\n", "unknown"),
])
def test_codex_login_status(output, mode):
    assert parse_codex_login_status(output) == mode


def test_codex_rate_limits():
    primary = {"used_percent": 12.5, "window_minutes": 300, "resets_at": 0}
    secondary = {"used_percent": 100, "window_minutes": 10080}
    five_hour = {"name": "5h", "remaining_percent": 87.5, "resets_at": "1970-01-01T00:00:00Z"}
    assert parse_codex_rate_limits({"primary": primary}) == [five_hour]
    assert parse_codex_rate_limits({"primary": primary, "secondary": secondary}) == [
        five_hour,
        {"name": "weekly", "remaining_percent": 0, "resets_at": None},
    ]
    assert parse_codex_rate_limits({"secondary": {**secondary, "window_minutes": 60}}) == [
        {"name": "60m", "remaining_percent": 0, "resets_at": None},
    ]
    assert parse_codex_rate_limits({"primary": {**primary, "used_percent": float("nan")}}) == []


def test_codex_reads_latest_quota_from_newest_rollout(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    sessions = home / "sessions" / "2026" / "12" / "04"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))

    def token_count(used):
        return json.dumps({
            "timestamp": "2026-12-04T01:02:03Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {"primary": {"used_percent": used, "window_minutes": 300}},
            },
        })

    old = sessions / "old.jsonl"
    old.write_text(token_count(80), encoding="utf-8")
    os.utime(old, (0, 0))
    recent = sessions / "new.jsonl"
    recent.write_text(
        "\n".join([token_count(30), token_count(55), '{"partial":']), encoding="utf-8",
    )
    os.utime(recent, (1, 1))
    (sessions / "newest.jsonl").write_text('{"type":"turn_context"}\n', encoding="utf-8")

    assert _latest_rollout_quota() == (
        [{"name": "5h", "remaining_percent": 45, "resets_at": None}],
        "2026-12-04T01:02:03Z",
    )


@pytest.mark.parametrize(("rollout_at", "source", "remaining", "observed_at"), [
    (None, "codex exec", 77, "2026-12-04T01:02:03.123456Z"),
    ("2026-12-04T01:02:03Z", "codex exec", 77, "2026-12-04T01:02:03.123456Z"),
    ("2026-12-04T01:03:00Z", "codex rollout", 45, "2026-12-04T01:03:00Z"),
])
def test_codex_uses_newest_quota_observation(tmp_path, monkeypatch, rollout_at, source, remaining, observed_at):
    read_cli = AsyncMock(return_value=("Logged in using ChatGPT", None))
    monkeypatch.setattr("ma_worker.adapters.codex_adapter.read_account_cli", read_cli)
    monkeypatch.setattr("ma_worker.adapters.codex_adapter._app_server_quota", AsyncMock(return_value=[]))
    rollout_windows = [{"name": "5h", "remaining_percent": 45, "resets_at": None}] if rollout_at else []
    read_rollout = Mock(return_value=(rollout_windows, rollout_at))
    monkeypatch.setattr("ma_worker.adapters.codex_adapter._latest_rollout_quota", read_rollout)
    checked_at = "2026-12-04T02:00:00Z"
    monkeypatch.setattr("ma_worker.adapters.account.utc_now_iso", lambda: checked_at)

    async def exercise():
        adapter = CodexCliAdapter()
        stdout = asyncio.StreamReader()
        stdout.feed_data(
            b'{"type":"turn.completed","timestamp":"2026-12-04T01:02:03.123456Z",'
            b'"rate_limits":{"primary":{"used_percent":23,"window_minutes":300}}}\n',
        )
        stdout.feed_eof()
        managed = SimpleNamespace(proc=SimpleNamespace(stdout=stdout, wait=AsyncMock(return_value=0)), close_handle=Mock(), reap=AsyncMock())
        invocation = ExecutionInvocation(
            task_id="exec", attempt_no=1, lease_id="lease", worktree_path=tmp_path,
            prompt_file=tmp_path / "prompt.md", output_summary_path=tmp_path / "summary.json",
            artifact_dir=tmp_path,
        )
        handle = ExecutionHandle("exec", adapter.agent_id, invocation, backend_ref={"managed": managed})
        assert [event.kind async for event in adapter.stream_events(handle)] == ["started", "finished"]
        result = await adapter.probe_account()
        assert read_cli.await_args.args[0][1:] == ["login", "status"]
        read_rollout.assert_called_once_with()
        assert result == {
            "source": source,
            "auth_mode": "subscription",
            "windows": [{"name": "5h", "remaining_percent": remaining, "resets_at": None}],
            "checked_at": checked_at,
            "observed_at": observed_at,
        }

    asyncio.run(exercise())


def test_agy_usage():
    assert parse_agy_usage(
        "Gemini Models\tWeekly Limit Remaining\t10%\t2026-12-08T09:00:00+09:00\n"
        "Gemini Models\tFive Hour Limit Remaining\tdisabled\t\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t75%\t\n"
        "other CLI output\n"
    ) == [
        {"name": "Gemini weekly", "remaining_percent": 10, "resets_at": "2026-12-08T00:00:00Z"},
        {"name": "Gemini 5h", "remaining_percent": None, "resets_at": None},
        {"name": "Claude/GPT 5h", "remaining_percent": 75, "resets_at": None},
    ]


def test_agy_observes_quota_at_probe_time(monkeypatch):
    checked_at = "2026-12-04T02:00:00Z"
    monkeypatch.setattr("ma_worker.adapters.agy_adapter.utc_now_iso", lambda: checked_at)
    read_cli = AsyncMock(return_value=("Gemini Models\tWeekly Limit Remaining\t10%\t\n", None))
    monkeypatch.setattr("ma_worker.adapters.agy_adapter.read_account_cli", read_cli)

    result = asyncio.run(AgyCliOrSdkAdapter().probe_account())

    assert read_cli.await_args.args[0][1:] == ["usage"]
    # No model configured: which group applies is unknown, so the window carries its group (B53).
    assert result["windows"] == [{"name": "Gemini weekly", "remaining_percent": 10, "resets_at": None, "group": "Gemini"}]
    assert result["checked_at"] == result["observed_at"] == checked_at


def test_custom_account_uses_config_and_mock_stays_unknown():
    custom, mock = build_adapters_from_config(WorkerConfig(enabled_executors=[
        {"agent_id": "custom-cli", "executor_type": "custom", "command_template": "custom", "auth_mode": "api"},
        {"agent_id": "mock-cli", "executor_type": "mock", "auth_mode": "subscription"},
    ])).values()
    assert asyncio.run(custom.probe_account())["auth_mode"] == "api"
    assert asyncio.run(mock.probe_account())["auth_mode"] == "unknown"



def test_agy_desktop_bridge_mode_is_rejected(tmp_path):
    """H3: the AGY Desktop bridge is gone; a leftover `desktop_api` entry fails loudly instead of falling back."""
    entry = {"agent_id": "agy-desk", "executor_type": "agy", "adapter_mode": "desktop_api"}
    with pytest.raises(ValueError, match="desktop_api"):
        build_adapters_from_config(WorkerConfig(enabled_executors=[entry]))
    app = create_unified_app(BrokerConfig(data_dir=tmp_path), start_local_worker=False)
    with pytest.raises(ValueError, match="desktop_api"):
        app.state.scheduler.upsert_node_executor("node-1", entry)

def test_compact_workers_quota():
    now = datetime.now(timezone.utc)
    stale_at = (now - timedelta(minutes=16)).replace(second=0, microsecond=0)
    stale_time = stale_at.isoformat()
    elapsed_reset = (now - timedelta(hours=1)).isoformat()
    future_reset = (now + timedelta(days=2)).isoformat()
    elapsed_window = {"name": "Gemini 5h", "remaining_percent": 0, "resets_at": elapsed_reset}
    windows = [
        elapsed_window,
        {"name": "5h", "remaining_percent": 42, "resets_at": None},
        {"name": "Gemini weekly", "remaining_percent": 10, "resets_at": future_reset},
        {"name": "Claude/GPT 5h", "remaining_percent": None, "resets_at": None},
    ]
    subscriptions = [
        account_result("agy usage", "subscription", windows=windows, observed_at=stale_time),
        account_result("agy usage", "subscription", windows=windows, checked_at=stale_time),
        account_result("agy usage", "subscription", windows=[elapsed_window], observed_at=stale_time),
        account_result("agy usage", "subscription", windows=windows[-1:], observed_at=stale_time),
    ]
    executors = [{"account": account} for account in [
        *subscriptions, account_result("config", "api"), account_result("adapter"),
    ]]
    view = compact_workers({"workers": [{"executors": executors}]})["workers"][0]["executors"]
    minimum = f"subscription min 10% (Gemini weekly, resets {future_reset[5:10]}). Gemini 5h reset, unconfirmed"
    for executor, prefix in zip(view[:4], [minimum, minimum, "subscription. Gemini 5h reset, unconfirmed", "subscription"]):
        quota = executor["quota"]
        assert quota.startswith(f"{prefix} (observed ")
        assert quota.endswith(f"{stale_at:%H:%MZ}) (stale)")
    assert view[4]["quota"] == "api"
    assert "quota" not in view[-1]
    assert all("account" not in ex for ex in view)


def test_account_probe_background_cadence_and_routes(tmp_path, monkeypatch):
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])
    # Keep the registration timing independent of the host PATH scan (seconds on WSL).
    discover_programs = Mock(return_value=None)
    monkeypatch.setattr("ma_worker.daemon.discover_verification_programs", discover_programs)

    async def exercise():
        app = create_unified_app(
            BrokerConfig(data_dir=tmp_path / "broker", network_mode="local"),
            auto_seed_project=False,
            start_local_worker=False,
        )
        transport = httpx.ASGITransport(app=app)
        adapter = MockAdapter("test-mock")
        started, release = asyncio.Event(), asyncio.Event()
        account = account_result(
            "codex rollout", "subscription",
            windows=[{"name": "5h", "remaining_percent": 45, "resets_at": None}],
            checked_at="2026-12-04T02:00:00Z",
            observed_at="2026-12-04T01:03:00Z",
        )

        async def slow_probe():
            started.set()
            await release.wait()
            return account

        probe = AsyncMock(side_effect=slow_probe)
        monkeypatch.setattr(adapter, "probe_account", probe)
        daemon = WorkerDaemon(
            WorkerConfig(node_id="test-node", local_root=tmp_path / "worker", broker_url="http://localhost"),
            adapters={adapter.agent_id: adapter},
            transport=transport,
        )
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                await asyncio.wait_for(daemon.register_node(), timeout=2)
                discover_programs.assert_called_once()
                await asyncio.wait_for(started.wait(), timeout=2)
                assert await asyncio.wait_for(daemon.claim_available_tasks(), timeout=2) == []
                release.set()
                await daemon._account_probes[adapter]
                await daemon.register_node()
                assert probe.await_count == 1

                for path, key in (("/api/live/nodes", "nodes"), ("/api/v1/brain/workers", "workers")):
                    response = await client.get(path)
                    response.raise_for_status()
                    executor = response.json()[key][0]["executors"][0]
                    assert executor["account"] == account
                    assert executor["health"] == "READY"

                # The next task's completion forces a refresh within the cadence window.
                probe.side_effect = RuntimeError("private CLI details")
                monkeypatch.setattr(daemon, "_execute_claimed_task", AsyncMock(return_value={}))
                await daemon.process_claimed_task({
                    "task_spec": {"target_agent": adapter.agent_id}, "lease_id": "lease-task",
                })
                await daemon._account_probes[adapter]
                assert probe.await_count == 2
                await daemon.register_node()
                live = (await client.get("/api/live/nodes")).json()["nodes"][0]["executors"][0]
                assert live["health"] == "READY"
                assert live["account"] == {**account, "error": "Account probe failed"}
                assert await daemon.claim_available_tasks() == []

                refreshed = {**account, "checked_at": "2026-12-04T02:10:00Z"}
                gate = asyncio.Event()

                async def gated_probe():
                    # Registration yields to the loop (PATH scan in a thread); keep the probe pending until awaited.
                    await gate.wait()
                    return refreshed

                probe.side_effect = gated_probe
                daemon._next_account_probe[adapter] = 0
                await daemon.register_node()
                gate.set()
                await daemon._account_probes[adapter]
                assert probe.await_count == 3
                await daemon.register_node()
                live = (await client.get("/api/live/nodes")).json()["nodes"][0]["executors"][0]
                assert live["account"] == refreshed
        finally:
            release.set()
            app.state.storage.close()

    asyncio.run(exercise())


def test_codex_login_status_reads_stderr(monkeypatch):
    # `codex login status` prints "Logged in using ChatGPT" on stderr.
    read_cli = AsyncMock(return_value=("Logged in using ChatGPT", None))
    monkeypatch.setattr("ma_worker.adapters.codex_adapter.read_account_cli", read_cli)
    monkeypatch.setattr("ma_worker.adapters.codex_adapter._app_server_quota", AsyncMock(return_value=[]))
    monkeypatch.setattr("ma_worker.adapters.codex_adapter._latest_rollout_quota", Mock(return_value=([], None)))

    result = asyncio.run(CodexCliAdapter().probe_account())

    assert read_cli.await_args.kwargs == {"merge_stderr": True}
    assert result["auth_mode"] == "subscription"


def test_agy_keeps_only_the_model_groups_windows(monkeypatch):
    usage = (
        "Gemini Models\tWeekly Limit Remaining\t9%\t2026-12-08T13:26:54Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t97%\t\n"
        "Claude and GPT models\tWeekly Limit Remaining\t0%\t\n"
        "Claude and GPT models\tFive Hour Limit Remaining\tdisabled\t\n"
    )
    monkeypatch.setattr("ma_worker.adapters.agy_adapter.read_account_cli", AsyncMock(return_value=(usage, None)))

    gemini = asyncio.run(AgyCliOrSdkAdapter(model_hint="gemini-4-neon-low").probe_account())
    unknown = asyncio.run(AgyCliOrSdkAdapter().probe_account())

    assert [w["name"] for w in gemini["windows"]] == ["Gemini weekly", "Gemini 5h"]
    assert len(unknown["windows"]) == 4
