from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import httpx

from ma_core.config import BrokerConfig, WorkerConfig
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_nodes
from ma_worker.adapters.account import account_result
from ma_worker.adapters.acp_adapter import AcpAdapter
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon


def test_refresh_diagnostic_forces_probe_and_joins_running_probe(tmp_path, monkeypatch):
    async def exercise():
        adapter = MockAdapter("test-agent")
        daemon = WorkerDaemon(
            WorkerConfig(node_id="test-node", local_root=tmp_path),
            adapters={adapter.agent_id: adapter},
        )
        started, release = asyncio.Event(), asyncio.Event()
        account = account_result(
            "codex rollout", "subscription",
            checked_at="2026-12-04T02:00:00Z", observed_at="2026-12-04T01:03:00Z",
        )

        async def slow_probe():
            started.set()
            await release.wait()
            return account

        probe = AsyncMock(side_effect=slow_probe)
        upload = AsyncMock()
        monkeypatch.setattr(adapter, "probe_account", probe)
        monkeypatch.setattr(daemon, "_upload_diagnostic_result", upload)
        daemon._next_account_probe[adapter] = time.monotonic() + 300
        daemon._accounts[adapter] = account_result("adapter")
        assert daemon._queue_account_probe(adapter) is None

        diag = {"kind": "refresh_account", "payload": {"agent_id": adapter.agent_id}}
        first = asyncio.create_task(daemon.run_diagnostic({**diag, "diag_id": "first"}))
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(daemon.run_diagnostic({**diag, "diag_id": "second"}))
        await asyncio.sleep(0)
        assert not second.done()
        release.set()

        for result in await asyncio.wait_for(asyncio.gather(first, second), timeout=2):
            assert result["status"] == "PASSED"
            assert result["account"] == account
        assert daemon._accounts[adapter] == account
        probe.assert_awaited_once()
        assert upload.await_count == 2

    asyncio.run(exercise())


def test_a_slow_account_reading_holds_no_other_work_up(tmp_path, monkeypatch):
    """Making an agent a planner took 9 seconds instead of 2: it waited behind the reading its card had just asked for."""
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])

    async def exercise():
        app = create_unified_app(
            BrokerConfig(data_dir=tmp_path / "broker", network_mode="local"),
            auto_seed_project=False, start_local_worker=False,
        )
        sched, adapter, release = app.state.scheduler, MockAdapter("test-agent"), asyncio.Event()
        daemon = WorkerDaemon(
            WorkerConfig(node_id="test-node", local_root=tmp_path / "worker", broker_url="http://localhost"),
            adapters={adapter.agent_id: adapter}, transport=httpx.ASGITransport(app=app),
        )

        async def slow_probe():
            await release.wait()
            return account_result("adapter")

        monkeypatch.setattr(adapter, "probe_account", slow_probe)
        daemon._next_account_probe[adapter] = time.monotonic() + 300
        await daemon.register_node()
        reading = sched.enqueue_account_refresh(adapter.agent_id)["diag_id"]
        other = sched.enqueue_node_diagnostic(node_id="test-node", kind="probe", agent_id=adapter.agent_id)["diag_id"]
        await asyncio.wait_for(daemon.sync_remote_config_and_diagnostics(), timeout=5)
        assert sched.get_diagnostic(other)["status"] in ("PASSED", "FAILED")
        assert sched.get_diagnostic(reading)["status"] == "RUNNING"
        release.set()
        await asyncio.wait_for(asyncio.gather(*daemon._background_tasks), timeout=5)
        assert sched.get_diagnostic(reading)["status"] == "PASSED"

    asyncio.run(exercise())


def test_refresh_api_updates_worker_views_and_limits_repeats(tmp_path, monkeypatch):
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])

    async def exercise():
        app = create_unified_app(
            BrokerConfig(data_dir=tmp_path / "broker", network_mode="local"),
            auto_seed_project=False, start_local_worker=False,
        )
        sched = app.state.scheduler
        transport = httpx.ASGITransport(app=app)
        adapter = MockAdapter("test-agent")
        daemon = WorkerDaemon(
            WorkerConfig(node_id="test-node", local_root=tmp_path / "worker", broker_url="http://localhost"),
            adapters={adapter.agent_id: adapter}, transport=transport,
        )
        original = account_result("adapter", checked_at="2026-12-04T01:00:00Z")
        refreshed = account_result(
            "codex rollout", "subscription",
            windows=[{"name": "5h", "remaining_percent": 45, "resets_at": None}],
            checked_at="2026-12-04T02:00:00Z", observed_at="2026-12-04T01:03:00Z",
        )
        probe = AsyncMock(return_value=refreshed)
        monkeypatch.setattr(adapter, "probe_account", probe)
        daemon._accounts[adapter] = original
        daemon._next_account_probe[adapter] = time.monotonic() + 300
        path = f"/api/live/agents/{adapter.agent_id}/refresh-account"
        queue = sched.worker_queue(daemon.config.node_id)
        try:
            await daemon.register_node()
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                request = asyncio.create_task(client.post(path))
                try:
                    signal = await asyncio.wait_for(queue.get(), timeout=2)
                    assert signal["kind"] == "refresh_account"
                    repeated = await client.post(path)
                    assert repeated.status_code == 429
                    retry_after = repeated.json()["retry_after"]
                    assert 0 < retry_after <= 30
                    assert repeated.headers["Retry-After"] == str(retry_after)
                    assert sched.list_workers()[0]["executors"][0]["account"] == original
                    await daemon.sync_remote_config_and_diagnostics()
                    response = await asyncio.wait_for(request, timeout=2)
                finally:
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
                assert response.status_code == 200, response.text
                assert response.json() == {
                    "account": refreshed,
                    "checked_at": refreshed["checked_at"],
                    "observed_at": refreshed["observed_at"],
                }
                probe.assert_awaited_once()
                assert sched.list_workers()[0]["executors"][0]["account"] == refreshed
                studio = (await client.get("/api/live/nodes")).json()
                assert studio["nodes"][0]["executors"][0]["account"] == refreshed
                assert (await client.post(path)).status_code == 429

                await daemon.register_node()
                assert sched.list_workers()[0]["executors"][0]["account"] == refreshed
                probe.assert_awaited_once()
        finally:
            app.state.storage.close()

    asyncio.run(exercise())


def test_refresh_api_offline_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])
    monkeypatch.setattr(live_nodes, "ACCOUNT_REFRESH_TIMEOUT_SEC", 0.01)

    async def exercise():
        app = create_unified_app(
            BrokerConfig(data_dir=tmp_path / "broker", network_mode="local"),
            auto_seed_project=False, start_local_worker=False,
        )
        transport = httpx.ASGITransport(app=app)
        adapter = MockAdapter("test-agent")
        daemon = WorkerDaemon(
            WorkerConfig(node_id="test-node", local_root=tmp_path / "worker", broker_url="http://localhost"),
            adapters={adapter.agent_id: adapter}, transport=transport,
        )
        daemon._next_account_probe[adapter] = time.monotonic() + 300
        path = f"/api/live/agents/{adapter.agent_id}/refresh-account"
        try:
            await daemon.register_node()
            with app.state.storage.transaction() as conn:
                conn.execute("UPDATE worker_nodes SET last_seen_at = 0 WHERE node_id = ?", (daemon.config.node_id,))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                offline = await client.post(path)
                assert offline.status_code == 409
                assert app.state.scheduler.list_node_diagnostics(daemon.config.node_id) == []

                await daemon.register_node()
                timed_out = await client.post(path)
                assert timed_out.status_code == 504
                assert "Timed out waiting for Worker" in timed_out.json()["detail"]
        finally:
            app.state.storage.close()

    asyncio.run(exercise())


def test_a_signed_out_account_is_looked_at_again_soon(monkeypatch, tmp_path):
    from ma_worker import daemon as module

    async def exercise():
        adapter = MockAdapter("test-agent")
        daemon = WorkerDaemon(WorkerConfig(node_id="test-node", local_root=tmp_path), adapters={adapter.agent_id: adapter})
        answers = iter([account_result("adapter", error="Not signed in"), account_result("adapter", "api"), account_result("adapter", "api")])
        monkeypatch.setattr(adapter, "probe_account", AsyncMock(side_effect=lambda: next(answers)))
        waits = []
        for _ in range(3):
            daemon._reregister_due = False
            before = time.monotonic()
            await daemon._refresh_account(adapter)
            waits.append((round(daemon._next_account_probe[adapter] - before, -1), daemon._reregister_due))
        # Soon while signed out, and the Broker hears of the sign-in at once; then the usual pace again.
        assert waits == [
            (module.SIGNED_OUT_REFRESH_SEC, True), (module.ACCOUNT_REFRESH_SEC, True), (module.ACCOUNT_REFRESH_SEC, False)]

    asyncio.run(exercise())


def test_a_sign_in_from_the_workbench_is_reported_at_once(tmp_path):
    codex, other = MockAdapter("codex"), MockAdapter("other")
    codex.executor_type = "codex"
    buddy, opencode = AcpAdapter("buddy", command=["/opt/bin/codebuddy", "--acp"]), AcpAdapter("open", command=["opencode", "acp"])
    adapters = (codex, other, buddy, opencode)
    daemon = WorkerDaemon(WorkerConfig(node_id="test-node", local_root=tmp_path), adapters={a.agent_id: a for a in adapters})
    later = time.monotonic() + 1000
    for cli, asked in (("codex", codex), ("codebuddy", buddy)):
        daemon._next_account_probe.update(dict.fromkeys(adapters, later))
        daemon._reregister_due = False
        daemon.signed_in(cli)
        assert daemon._reregister_due and [a for a in adapters if daemon._next_account_probe[a] == 0] == [asked]
