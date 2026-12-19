"""Regression coverage for watchdog failures and diagnostic result delivery."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from ma_broker.server import create_broker_app
from ma_core.config import BrokerConfig, WorkerConfig
from ma_worker.daemon import WorkerDaemon


def test_watchdog_reports_failure_and_recovers(tmp_path, monkeypatch, caplog):
    config = BrokerConfig(data_dir=tmp_path, lease_reap_interval_sec=0.01)
    app = create_broker_app(config)
    scheduler = app.state.scheduler
    calls = []
    error = "lease reaping failed " + "x" * 300

    async def scenario():
        first_pass, second_pass = asyncio.Event(), asyncio.Event()

        def reap_leases():
            calls.append("leases")
            if len(calls) == 1:
                raise RuntimeError(error)

        def reap_merges():
            calls.append("merges")
            if len(calls) == 2:
                first_pass.set()
            elif len(calls) == 4:
                config.lease_reap_interval_sec = 60
                second_pass.set()

        monkeypatch.setattr(scheduler, "reap_expired_leases", reap_leases)
        monkeypatch.setattr(scheduler, "reap_merge_checks", reap_merges)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as client:
            initial = (await client.get("/api/health")).json()["watchdog"]
            assert initial == {
                "last_ok_at": None, "last_error": None, "last_error_at": None, "consecutive_failures": 0,
            }
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(first_pass.wait(), timeout=2)
                failed = (await client.get("/api/health")).json()["watchdog"]
                assert failed["last_ok_at"] is None
                assert failed["last_error"] == f"RuntimeError: {error}"[:300]
                assert failed["last_error_at"]
                assert failed["consecutive_failures"] == 1

                await asyncio.wait_for(second_pass.wait(), timeout=2)
                recovered = (await client.get("/api/health")).json()["watchdog"]
                assert recovered["last_ok_at"]
                assert recovered["consecutive_failures"] == 0
                assert recovered["last_error"] == failed["last_error"]
                assert recovered["last_error_at"] == failed["last_error_at"]

    asyncio.run(scenario())
    assert calls == ["leases", "merges", "leases", "merges"]
    assert any(
        "reap_expired_leases" in record.getMessage() and record.exc_info
        for record in caplog.records
    )


@pytest.mark.parametrize("broker_recovers, retryable_status", [(True, 503), (False, 503), (True, 408), (True, 429)])
def test_diagnostic_upload_retries(tmp_path, monkeypatch, caplog, broker_recovers, retryable_status):
    app = create_broker_app(BrokerConfig(data_dir=tmp_path / "broker"))
    scheduler = app.state.scheduler
    diag = scheduler.enqueue_node_diagnostic(node_id="node-1", kind="cleanup_worktree")
    path = f"/api/v1/worker/diagnostics/{diag['diag_id']}/result"
    broker = httpx.ASGITransport(app=app)
    requests = []

    async def handle(request):
        assert request.method == "POST"
        assert request.url.path == path
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            raise httpx.ConnectError("broker unavailable", request=request)
        if len(requests) == 2 or not broker_recovers:
            return httpx.Response(retryable_status)
        return await broker.handle_async_request(request)

    sleep = AsyncMock()
    monkeypatch.setattr("ma_worker.daemon.sleep", sleep)
    daemon = WorkerDaemon(
        WorkerConfig(node_id="node-1", broker_url="http://broker", local_root=tmp_path / "worker"),
        transport=httpx.MockTransport(handle),
    )
    result = asyncio.run(daemon.run_diagnostic(diag))

    assert result["status"] == "PASSED"
    assert len(requests) == 3
    assert all({"diag_id": diag["diag_id"], **payload} == result for payload in requests)
    assert [call.args for call in sleep.await_args_list] == [(1,), (2,)]
    completed = [
        event for event in scheduler.list_events_since(project_id="_global")
        if event["event_type"] == "node.diagnostic_completed"
    ]
    saved = scheduler.get_diagnostic(diag["diag_id"])
    if broker_recovers:
        assert saved["result"] == requests[-1]
        assert len(completed) == 1
        assert diag["diag_id"] not in caplog.text
    else:
        assert saved["status"] == "PENDING"
        assert completed == []
        assert any(record.levelname == "ERROR" and diag["diag_id"] in record.getMessage() for record in caplog.records)


def test_diagnostic_upload_stops_on_conflict(tmp_path, monkeypatch, caplog):
    handle = AsyncMock(return_value=httpx.Response(409))
    sleep = AsyncMock()
    monkeypatch.setattr("ma_worker.daemon.sleep", sleep)
    daemon = WorkerDaemon(
        WorkerConfig(node_id="node-1", broker_url="http://broker", local_root=tmp_path / "worker"),
        transport=httpx.MockTransport(handle),
    )
    diag = {"diag_id": "diag-closed", "kind": "cleanup_worktree"}

    result = asyncio.run(daemon.run_diagnostic(diag))

    assert result["status"] == "PASSED"
    handle.assert_awaited_once()
    request = handle.await_args.args[0]
    assert request.method == "POST"
    assert request.url.path == "/api/v1/worker/diagnostics/diag-closed/result"
    sleep.assert_not_awaited()
    (record,) = caplog.records
    assert record.levelname == "WARNING"
    assert "diag-closed" in record.getMessage()
    assert "409" in record.getMessage()
