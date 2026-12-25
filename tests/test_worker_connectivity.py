"""B87: the Worker explains Broker outages and retries initial registration."""

from __future__ import annotations

import asyncio
import secrets
import signal
import socket
import ssl
import time
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn

from ma_broker.server import create_broker_app
from ma_core.broker_tls import broker_tls
from ma_core.config import BrokerConfig, WorkerConfig
from ma_worker import cli
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon


pytestmark = pytest.mark.anyio
BROKER = "https://broker.test:8443"


@pytest.fixture
def anyio_backend():
    return "asyncio"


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


def _count_polls(worker, monkeypatch):
    """The Worker with a queue that gets one item per poll pass."""
    polls = asyncio.Queue()
    claim = worker.claim_available_tasks

    async def counted():
        claimed = await claim()
        polls.put_nowait(time.monotonic())
        return claimed

    monkeypatch.setattr(worker, "claim_available_tasks", counted)
    return polls


async def test_a_signal_of_the_broker_brings_the_next_poll_forward(tmp_path, monkeypatch):
    """Against the real route: with an hour between polls, only the signal can cause the second one."""
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = create_broker_app(BrokerConfig(data_dir=tmp_path / "broker", port=port))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    worker = WorkerDaemon(
        WorkerConfig(node_id="node-a", broker_url=f"http://127.0.0.1:{port}", local_root=tmp_path / "w", poll_interval_sec=3600),
        adapters={"mock-a": MockAdapter("mock-a")},
    )
    polls = _count_polls(worker, monkeypatch)
    running = asyncio.create_task(worker.run_forever())
    sched = app.state.scheduler
    try:
        async with asyncio.timeout(30):
            await polls.get()
            while "node-a" not in sched._worker_queues:  # the stream is open
                await asyncio.sleep(0.01)
            assert polls.empty()
            sched._push_worker_signal("node-a", {"type": "task.available", "task_ids": ["t1"]})
            await polls.get()
            worker.stop()
            await running
            server.should_exit = True
            await serving
    finally:
        running.cancel()
        server.force_exit = server.should_exit = True
        await asyncio.gather(running, serving, return_exceptions=True)


async def test_keep_alives_cause_no_poll_and_a_stop_ends_an_open_stream(tmp_path, monkeypatch):
    closed = asyncio.Event()

    async def respond(request):
        if not request.url.path.endswith("/stream"):
            return httpx.Response(200, json={})
        assert request.headers["authorization"].startswith("Bearer ") and request.url.params["node_id"] == "node-a"

        async def lines():
            try:
                yield b"event: connected\r\ndata: {}\r\n\r\n"
                yield b": ping\r\n\r\nevent: ping\r\ndata: {}\r\n\r\n"
                for _ in range(100):
                    await asyncio.sleep(0)
                assert polls.qsize() == 1, "a keep-alive is no signal"
                yield b"event: brain.wake\r\ndata: {}\r\n\r\n"
                await asyncio.Event().wait()
            finally:
                closed.set()

        return httpx.Response(200, content=lines())

    worker = make_worker(tmp_path, monkeypatch, respond)
    worker.config.poll_interval_sec = 3600
    polls = _count_polls(worker, monkeypatch)
    running = asyncio.create_task(worker.run_forever())
    try:
        async with asyncio.timeout(30):
            while polls.qsize() < 2:
                await asyncio.sleep(0.01)
            worker.stop()
            await running
            await closed.wait()
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("stream", ["refused", "missing", "ends"])
async def test_without_the_stream_the_worker_goes_on_polling(tmp_path, monkeypatch, capsys, stream):
    monkeypatch.setattr("ma_worker.daemon.SIGNAL_RETRY_SEC", 3600)
    asked = []

    def respond(request):
        if not request.url.path.endswith("/stream"):
            return httpx.Response(200, json={})
        asked.append(request)
        if stream == "refused":
            raise httpx.ConnectError("connection refused")
        return httpx.Response(404 if stream == "missing" else 200)

    worker = make_worker(tmp_path, monkeypatch, respond)
    polls = _count_polls(worker, monkeypatch)
    running = asyncio.create_task(worker.run_forever())
    try:
        async with asyncio.timeout(30):
            for _ in range(20):
                await polls.get()
            worker.stop()
            await running
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert len(asked) == 1, "the next try waits"
    assert "failed" not in capsys.readouterr().out, "losing it costs nothing worth a warning"


async def test_the_shared_tls_settings_verify_a_broker_as_httpx_does(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/ca.pem")  # not read with trust_env=False
    broker_tls.cache_clear()
    shared, httpx_own = broker_tls(), httpx.create_ssl_context(trust_env=False)
    assert broker_tls() is shared
    assert shared.verify_mode is ssl.CERT_REQUIRED and shared.check_hostname
    assert shared.get_ca_certs() == httpx_own.get_ca_certs() != []
