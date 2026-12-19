"""B87: the Worker explains Broker outages and retries initial registration."""

from __future__ import annotations

import asyncio
import secrets
import signal
from unittest.mock import AsyncMock

import httpx
import pytest

from ma_core.config import WorkerConfig
from ma_worker import cli
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon


BROKER = "https://broker.test:8443"


def make_worker(tmp_path, monkeypatch, respond, broker_url=BROKER):
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])
    adapter = MockAdapter("mock-a")
    worker = WorkerDaemon(
        WorkerConfig(
            node_id="node-a", broker_url=broker_url, local_root=tmp_path, poll_interval_sec=0,
            worker_token_ref=f"literal:{secrets.token_urlsafe(24)}",
            hmac_secret_ref=f"literal:{secrets.token_urlsafe(24)}",
        ),
        adapters={adapter.agent_id: adapter},
        transport=httpx.MockTransport(respond),
    )
    monkeypatch.setattr(worker, "_verification_programs", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_sweep_stale_worktrees", lambda: None)
    return worker


@pytest.mark.parametrize("failure_count", [2, 9])
def test_initial_registration_retries_and_enters_polling(tmp_path, monkeypatch, capsys, failure_count):
    requests = []
    delays = []
    bounds = []

    def respond(request):
        operation = request.url.path.rsplit("/", 1)[-1]
        requests.append(operation)
        if operation == "register" and len(requests) <= failure_count:
            if failure_count == 9 and len(requests) % 2 == 0:
                return httpx.Response(503)
            raise httpx.ConnectTimeout("")
        if operation == "claim":
            worker.stop()
        return httpx.Response(200, json={})

    def jitter(lower, upper):
        bounds.append((lower, upper))
        return (lower + upper) / 2

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("ma_worker.daemon.random.uniform", jitter)
    monkeypatch.setattr("ma_worker.daemon.sleep", sleep)
    worker = make_worker(tmp_path, monkeypatch, respond)
    asyncio.run(worker.run_forever())

    assert requests == ["register"] * (failure_count + 1) + ["node-a", "claim"]
    assert len(delays) == failure_count
    assert delays[0] < delays[1]
    assert delays == sorted(delays)
    assert all(0 < lower < delay < upper <= 60 for (lower, upper), delay in zip(bounds, delays))
    if failure_count == 9:
        assert bounds[-1][1] == 60
    output = capsys.readouterr().out
    assert f"Broker register failed at {BROKER}: ConnectTimeout\n" in output
    assert output.count("recovered") == 1
    assert "Polling" in output


@pytest.mark.parametrize("status", [400, 401, 403])
def test_registration_rejection_exits_without_retry(tmp_path, monkeypatch, capsys, status):
    requests = []
    secret = secrets.token_urlsafe(24)
    raw_url = f"{BROKER}?token={secret}"

    def respond(request):
        requests.append(request)
        authorization = request.headers["Authorization"]
        return httpx.Response(status, json={"detail": f"Registration rejected for {raw_url} ({authorization})"})

    worker = make_worker(tmp_path, monkeypatch, respond, raw_url)
    monkeypatch.setattr(cli, "WorkerDaemon", lambda config: worker)
    sleep = AsyncMock()
    monkeypatch.setattr("ma_worker.daemon.sleep", sleep)

    exit_code = cli.main(["--once", "--local-root", str(tmp_path), "--broker-url", raw_url])

    assert exit_code == 1
    assert len(requests) == 1
    sleep.assert_not_awaited()
    output = capsys.readouterr()
    assert f"Registration failed at {BROKER}: HTTPStatusError: HTTP {status}" in output.err
    assert "Registration rejected" in output.err
    assert ("pairing command in Studio" if status in (401, 403) else "Check the Broker URL") in output.err
    assert secret not in output.out + output.err
    assert "?token=" not in output.out + output.err
    assert requests[0].headers["Authorization"].removeprefix("Bearer ") not in output.out + output.err


@pytest.mark.parametrize(
    "secret",
    ["map_" + "a" * 32, "-" + "a" * 31, "--" + "a" * 30],
    ids=["prefixed", "single-dash", "double-dash"],
)
def test_pairing_rejection_redacts_token_and_explains_next_step(tmp_path, monkeypatch, capsys, secret):
    async def pair_with_broker(*, pairing_token, **kwargs):
        assert pairing_token == secret
        request = httpx.Request("POST", f"{BROKER}/api/v1/worker/pair")
        httpx.Response(401, request=request, json={"detail": f"Invalid pairing token {secret}"}).raise_for_status()

    monkeypatch.setattr(cli, "pair_with_broker", pair_with_broker)
    exit_code = cli.main(["--join", secret, "--broker-url", BROKER, "--local-root", str(tmp_path)])

    assert exit_code == 1
    output = capsys.readouterr().err
    assert f"Broker pairing failed at {BROKER}: HTTPStatusError: HTTP 401" in output
    assert "Invalid pairing token" in output
    assert "fresh pairing command in Studio" in output
    assert secret not in output


def test_join_without_token_keeps_the_following_option(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--join", "--broker-url", BROKER, "--local-root", str(tmp_path)])
    assert exc.value.code == 2
    assert "argument --join: expected one argument" in capsys.readouterr().err


def test_connection_errors_are_throttled_across_calls_and_log_one_recovery(tmp_path, monkeypatch, capsys):
    now = 0.0
    healthy = False
    password = secrets.token_urlsafe(24)
    query_token = secrets.token_urlsafe(24)
    raw_url = f"https://worker:{password}@broker.test:8443/base?token={query_token}"

    def respond(request):
        if not healthy:
            raise httpx.ConnectTimeout("")
        return httpx.Response(200, json={})

    monkeypatch.setattr("ma_worker.daemon.monotonic", lambda: now)
    worker = make_worker(tmp_path, monkeypatch, respond, raw_url)

    async def exercise():
        nonlocal now, healthy
        await worker._send_heartbeat("t1", "l1", "VERIFYING")
        now = 10
        await worker.sync_remote_config_and_diagnostics()
        now = 59
        await worker._send_heartbeat("t2", "l2", "VERIFYING")
        now = 60
        await worker._send_heartbeat("t1", "l1", "VERIFYING")
        healthy = True
        await worker._send_heartbeat("t1", "l1", "VERIFYING")
        await worker._send_heartbeat("t1", "l1", "VERIFYING")
        healthy = False
        await worker._send_heartbeat("t1", "l1", "VERIFYING")

    asyncio.run(exercise())

    assert capsys.readouterr().out.splitlines() == [
        f"[ma-worker] Broker heartbeat failed at {BROKER}: ConnectTimeout",
        f"[ma-worker] Broker heartbeat failed at {BROKER}: ConnectTimeout (3 repeated failures since last log)",
        f"[ma-worker] Broker communication with {BROKER} recovered (heartbeat)",
        f"[ma-worker] Broker heartbeat failed at {BROKER}: ConnectTimeout",
    ]


def test_success_on_another_endpoint_does_not_reset_http_failure(tmp_path, monkeypatch, capsys):
    statuses = iter([503, 503, 200])

    def respond(request):
        if request.url.path.endswith("/claim"):
            return httpx.Response(next(statuses), json={})
        return httpx.Response(200, json={})

    worker = make_worker(tmp_path, monkeypatch, respond)

    async def exercise():
        for _ in range(2):
            await worker.sync_remote_config_and_diagnostics()
            with pytest.raises(httpx.HTTPStatusError):
                await worker.claim_available_tasks()
        await worker.claim_available_tasks()

    asyncio.run(exercise())

    output = capsys.readouterr().out.splitlines()
    assert len(output) == 2
    assert f"Broker claim failed at {BROKER}: HTTPStatusError: HTTP 503" in output[0]
    assert output[1].endswith("recovered (claim)")


@pytest.mark.parametrize("stop_during_backoff", [False, True])
def test_stop_cancels_registration_or_backoff(tmp_path, monkeypatch, stop_during_backoff):
    requests = []

    async def exercise():
        waiting = asyncio.Event()
        cancelled = asyncio.Event()

        async def block_until_cancelled():
            waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def respond(request):
            requests.append(request)
            if stop_during_backoff:
                raise httpx.ConnectError("connection refused")
            await block_until_cancelled()

        async def sleep(delay):
            await block_until_cancelled()

        monkeypatch.setattr("ma_worker.daemon.sleep", sleep)
        worker = make_worker(tmp_path, monkeypatch, respond)
        running = asyncio.create_task(worker.run_forever())
        try:
            await asyncio.wait_for(waiting.wait(), timeout=2)
            worker.stop()
            await asyncio.wait_for(running, timeout=2)
            assert cancelled.is_set()
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    asyncio.run(exercise())
    assert len(requests) == 1


def test_cli_stop_signal_interrupts_backoff(tmp_path, monkeypatch):
    real_signal = signal.signal
    handler = signal.SIG_DFL

    def install(signum, new_handler):
        nonlocal handler
        if signum != signal.SIGTERM:
            return real_signal(signum, new_handler)
        previous, handler = handler, new_handler
        return previous

    def respond(request):
        raise httpx.ConnectTimeout("")

    async def sleep(delay):
        assert callable(handler)
        handler(signal.SIGTERM, None)
        await asyncio.wait_for(asyncio.Event().wait(), timeout=2)

    worker = make_worker(tmp_path, monkeypatch, respond)
    monkeypatch.setattr(cli, "WorkerDaemon", lambda config: worker)
    monkeypatch.setattr(cli.signal, "signal", install)
    monkeypatch.setattr("ma_worker.daemon.sleep", sleep)

    assert cli.main(["--local-root", str(tmp_path), "--broker-url", BROKER]) == 0
    assert handler is signal.SIG_DFL
