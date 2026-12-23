"""Worker upgrade protocol and installer, using temporary files and stand-in commands."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ma_core import version
from ma_core.config import WorkerConfig
from ma_core.security import verify_hmac_headers
from ma_worker import cli, discovery, self_upgrade, upgrade_helper
from ma_worker.daemon import WorkerDaemon
from ma_worker.worker_log import worker_log


OLD, NEW = "old-build", "new-build"
WHEEL = "brainswat-0.4.0-py3-none-any.whl"
WHEEL_BYTES = b"fake wheel bytes"
RELEASE = "/api/v1/worker/release"
RESULT = "/api/v1/worker/diagnostics/diag-upgrade/result"
REQUIREMENTS = ["httpx>=0.27", "pytest; extra == 'dev'"]


@pytest.fixture
def worker_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "build_id", lambda: OLD)
    monkeypatch.setattr(self_upgrade, "_has_pip", lambda: True)
    monkeypatch.setattr(
        self_upgrade.metadata, "distribution", lambda name: SimpleNamespace(requires=REQUIREMENTS, version="0.4.0"),
    )
    requests, results = [], []
    payload = {
        "version": "0.4.0", "build": NEW, "size": len(WHEEL_BYTES),
        "sha256": hashlib.sha256(WHEEL_BYTES).hexdigest(), "requires_dist": REQUIREMENTS[::-1],
    }
    diag = {"diag_id": "diag-upgrade", "kind": "upgrade_worker", "payload": payload}

    def respond(request):
        path = request.url.path
        assert request.headers["Authorization"] == "Bearer fake-worker"
        assert request.headers["X-MA-Worker-Node"] == "test-worker"
        if path != "/api/v1/worker/config/test-worker":
            valid, reason = verify_hmac_headers(
                "fake-hmac", request.method, path, request.content,
                request.headers.get("X-MA-Timestamp"), request.headers.get("X-MA-Signature"),
            )
            assert valid, reason
        requests.append((request.method, path))
        if path == "/api/v1/worker/config/test-worker":
            pending = [] if results else [diag, {"diag_id": "other", "kind": "ping"}]
            return httpx.Response(200, json={"pending_diagnostics": pending})
        if path == "/api/v1/worker/register":
            return httpx.Response(200, json={})
        if path == "/api/v1/worker/claim":
            return httpx.Response(200, json={"tasks": []})
        if path == RELEASE:
            assert request.method == "GET"
            return httpx.Response(200, json={"filename": WHEEL})
        if path == f"{RELEASE}/wheel":
            assert request.method == "GET"
            return httpx.Response(200, content=WHEEL_BYTES)
        assert path == RESULT and request.method == "POST"
        results.append(json.loads(request.content))
        return httpx.Response(200, json={})

    worker = WorkerDaemon(WorkerConfig(
        node_id="test-worker", local_root=tmp_path, broker_url="http://broker",
        worker_token_ref="literal:fake-worker", hmac_secret_ref="literal:fake-hmac",
    ), transport=httpx.MockTransport(respond))
    worker.restart_argv = [sys.executable, "-m", "ma_worker.cli", "--config", "worker.toml"]
    return worker, diag, requests, results


@pytest.mark.parametrize(("condition", "status", "reason"), [
    ("built-in", "FAILED", "built-in Worker"),
    ("busy", "FAILED", "Worker is busy"),
    ("dependencies", "FAILED", "dependencies changed; upgrade manually with pip"),
    ("no-pip", "FAILED", "pip is missing"),
    ("current", "PASSED", f"already running {OLD}"),
])
def test_upgrade_refusals(worker_fixture, monkeypatch, condition, status, reason):
    worker, diag, requests, results = worker_fixture
    if condition == "no-pip":
        monkeypatch.setattr(self_upgrade, "_has_pip", lambda: False)
    if condition == "built-in":
        worker.restart_argv = None
    if condition == "busy":
        worker._active_lease_ids.add("preparing-worktree")
    if condition == "dependencies":
        diag["payload"]["requires_dist"].append("requests")
    if condition == "current":
        diag["payload"]["build"] = OLD
    result = asyncio.run(worker.run_diagnostic(diag))
    assert requests == [("POST", RESULT)]
    assert result["status"] == results[0]["status"] == status
    assert reason in results[0]["summary"]
    assert not worker._stop_event.is_set()


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("sha256", "0" * 64, "SHA-256 mismatch"),
    ("size", len(WHEEL_BYTES) + 1, "size mismatch"),
    ("size", len(WHEEL_BYTES) - 1, "size mismatch"),
])
def test_download_rejects_bad_wheel(worker_fixture, tmp_path, field, value, reason):
    worker, diag, requests, results = worker_fixture
    diag["payload"][field] = value
    result = asyncio.run(worker.run_diagnostic(diag))
    assert requests == [("GET", RELEASE), ("GET", f"{RELEASE}/wheel"), ("POST", RESULT)]
    assert result["status"] == results[0]["status"] == "FAILED"
    assert reason in results[0]["detail"]
    assert not list((tmp_path / "upgrades" / NEW).iterdir())
    assert not (tmp_path / "upgrades" / "plan.json").exists()
    assert not worker._stop_event.is_set()


def test_download_retries_after_connection_failure(worker_fixture, monkeypatch):
    worker, diag, requests, _ = worker_fixture
    first_requests = []
    respond = worker._transport.handler

    def disconnect_once(request):
        if not first_requests:
            first_requests.append(request.url.path)
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return respond(request)

    monkeypatch.setattr(worker, "_transport", httpx.MockTransport(disconnect_once))
    monkeypatch.setattr(self_upgrade, "DOWNLOAD_RETRY_PAUSE_SEC", 0)

    wheel = asyncio.run(worker._upgrade._download(diag["payload"]))

    assert first_requests == [RELEASE]
    assert requests == [("GET", RELEASE), ("GET", f"{RELEASE}/wheel")]
    assert wheel.read_bytes() == WHEEL_BYTES


def test_download_allows_slow_progress_but_times_out_on_stall(worker_fixture, monkeypatch):
    worker, diag, _, _ = worker_fixture
    respond = worker._transport.handler
    now = 0.0

    async def advance(seconds):
        nonlocal now
        now += seconds
        # Let the loop schedule and then run any timers that just expired.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    class SlowWheel(httpx.AsyncByteStream):
        def __init__(self, stalled, read_timeout):
            self.stalled = stalled
            self.read_timeout = read_timeout

        async def __aiter__(self):
            if self.stalled:
                await advance(self.read_timeout)
                raise httpx.ReadTimeout("")
            for byte in WHEEL_BYTES:
                await advance(20)
                yield bytes([byte])

    async def download():
        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: now)
        stalled = False

        async def handle(request):
            if request.url.path != f"{RELEASE}/wheel":
                return respond(request)
            # MockTransport does not enforce the network read timeout itself.
            read_timeout = request.extensions["timeout"]["read"]
            assert read_timeout == 30
            return httpx.Response(200, stream=SlowWheel(stalled, read_timeout))

        monkeypatch.setattr(worker, "_transport", httpx.MockTransport(handle))
        monkeypatch.setattr(self_upgrade, "DOWNLOAD_RETRY_PAUSE_SEC", 0)
        wheel = await worker._upgrade._download(diag["payload"])
        assert now > 240 and wheel.read_bytes() == WHEEL_BYTES

        stalled = True
        started = now
        with pytest.raises(ValueError, match="after 3 attempts: .*timed out.*ReadTimeout"):
            await worker._upgrade._download(diag["payload"])
        assert now - started == 90

    asyncio.run(download())


def test_verified_wheel_handoff_stops_polling_without_reporting(worker_fixture, tmp_path, monkeypatch):
    worker, _, requests, results = worker_fixture
    upgrades = tmp_path / "upgrades"
    wheel = upgrades / NEW / WHEEL
    plan = upgrades / "plan.json"
    spawned = []

    def spawn(path):
        assert path == plan and wheel.read_bytes() == WHEEL_BYTES
        spawned.append(json.loads(path.read_text(encoding="utf-8")))

    monkeypatch.setattr(self_upgrade, "_spawn_helper", spawn)
    before = time.time()
    assert asyncio.run(worker.run_once()) == []
    assert asyncio.run(worker.claim_available_tasks()) == []
    assert worker._stop_event.is_set()
    assert before <= spawned[0].pop("created_at") <= time.time()
    assert spawned == [{
        "diag_id": "diag-upgrade", "from_build": OLD, "to_build": NEW,
        "wheel": str(wheel), "argv": worker.restart_argv, "cwd": os.getcwd(),
        "interpreter": sys.executable, "pid": os.getpid(),
    }]
    assert requests == [("GET", "/api/v1/worker/config/test-worker"), ("GET", RELEASE), ("GET", f"{RELEASE}/wheel")]
    assert not results


def test_failed_helper_spawn_reports_failure_without_stopping(worker_fixture, monkeypatch):
    worker, diag, _, results = worker_fixture

    def fail_spawn(path):
        raise OSError("helper could not start")

    monkeypatch.setattr(self_upgrade, "_spawn_helper", fail_spawn)
    asyncio.run(worker.run_diagnostic(diag))
    assert results[0]["detail"] == "helper could not start"
    assert not worker._upgrade.plan.exists()
    assert not worker._stop_event.is_set()


@pytest.mark.timing
def test_detached_helper_survives_the_launching_process(tmp_path):
    package = tmp_path / "ma_worker"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "upgrade_helper.py").write_text(
        "import sys, time\nfrom pathlib import Path\ntime.sleep(0.3)\nPath(sys.argv[1]).touch()\n",
        encoding="utf-8",
    )
    ready = tmp_path / "helper-ran"
    source = Path(self_upgrade.__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-c", "\n".join([
        "import os, sys",
        "from pathlib import Path",
        "sys.path.insert(0, sys.argv[1])",
        "from ma_worker.self_upgrade import _spawn_helper",
        "plan = Path(sys.argv[2])",
        "os.chdir(plan.parent)",
        "_spawn_helper(plan)",
    ]), str(source), str(ready)], check=True, timeout=10)
    deadline = time.monotonic() + 5
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ready.is_file(), (tmp_path / "upgrade.log").read_text(encoding="utf-8", errors="replace")


@pytest.mark.parametrize(("status", "detail", "summary"), [
    ("PASSED", "registered", f"upgraded {OLD} -> {NEW}"),
    ("FAILED", "registration timed out", "rolled back: registration timed out"),
])
def test_startup_publishes_marker_and_reports_result_once(worker_fixture, monkeypatch, capsys, status, detail, summary):
    worker, _, requests, results = worker_fixture
    build = NEW if status == "PASSED" else OLD
    monkeypatch.setattr(discovery, "build_id", lambda: build)
    marker = worker._upgrade.directory / f"healthy-{build}"
    worker._upgrade.directory.mkdir()
    upgrade_helper.write_json(worker._upgrade.plan, {"helper_pid": os.getpid(), "created_at": time.time()})

    async def run():
        async def helper_result():
            while not marker.exists():
                await asyncio.sleep(0.01)
            upgrade_helper.write_json(worker._upgrade.result, {
                "diag_id": "diag-upgrade", "status": status, "from_build": OLD, "to_build": NEW, "detail": detail,
            })

        helper = asyncio.create_task(helper_result())
        assert await worker.register_initial()
        await asyncio.wait_for(helper, timeout=2)
        assert await worker._upgrade.report_result()

    asyncio.run(run())
    assert requests == [("POST", "/api/v1/worker/register"), ("POST", RESULT)]
    assert results == [{"status": status, "summary": summary, "detail": detail}]
    assert marker.is_file()
    assert not worker._upgrade.plan.exists() and not worker._upgrade.result.exists()
    assert capsys.readouterr().out.count("Waiting for the Worker upgrade helper") == 1


@pytest.mark.parametrize(("condition", "reason"), [
    ("dead-helper", "helper process exited"),
    ("stale-plan", "plan expired"),
    ("legacy-stale-plan", "plan expired"),
])
def test_worker_reports_interrupted_upgrade_and_resumes_claiming(worker_fixture, condition, reason):
    worker, _, requests, results = worker_fixture
    upgrade = worker._upgrade
    upgrade.directory.mkdir()
    plan = {"diag_id": "diag-upgrade", "from_build": OLD, "to_build": NEW}
    stale_time = time.time() - upgrade_helper.HELPER_TIMEOUT - 1
    if condition == "dead-helper":
        with subprocess.Popen([sys.executable, "-c", "pass"]) as helper:
            assert helper.wait(timeout=10) == 0
            plan.update(helper_pid=helper.pid, created_at=time.time())
    elif condition == "stale-plan":
        plan.update(helper_pid=os.getpid(), created_at=stale_time)
    upgrade_helper.write_json(upgrade.plan, plan)
    if condition == "legacy-stale-plan":
        os.utime(upgrade.plan, (stale_time, stale_time))

    assert asyncio.run(worker.run_once()) == []
    assert requests == [("POST", RESULT), ("GET", "/api/v1/worker/config/test-worker"), ("POST", "/api/v1/worker/claim")]
    detail = f"upgrade helper did not finish ({reason}); installation state was not verified"
    assert results == [{"status": "FAILED", "summary": detail, "detail": detail}]
    assert not upgrade.plan.exists() and not upgrade.result.exists()


def test_late_helper_does_not_overwrite_worker_recovery_result(worker_fixture, monkeypatch):
    worker, _, _, _ = worker_fixture
    upgrade = worker._upgrade
    upgrade.directory.mkdir()
    upgrade_helper.write_json(upgrade.plan, {
        "diag_id": "diag-upgrade", "from_build": OLD, "to_build": NEW, "created_at": time.time(),
    })

    def finish_late(plan, directory):
        plan["created_at"] -= upgrade_helper.HELPER_TIMEOUT + 1
        upgrade_helper.write_json(upgrade.plan, plan)
        assert not upgrade.awaiting_helper()
        return "replacement Worker registered with the Broker"

    monkeypatch.setattr(upgrade_helper, "_upgrade", finish_late)
    assert not upgrade_helper.run_upgrade(upgrade.plan)
    result = json.loads(upgrade.result.read_text(encoding="utf-8"))
    assert result["status"] == "FAILED" and "plan expired" in result["detail"]


@pytest.mark.parametrize("answer", [True, None])  # None: the Broker does not know the request; do not keep it
def test_startup_keeps_result_until_broker_ack(worker_fixture, monkeypatch, answer):
    worker, _, _, _ = worker_fixture
    worker._upgrade.directory.mkdir()
    worker._upgrade.plan.touch()
    upgrade_helper.write_json(worker._upgrade.result, {
        "diag_id": "diag-upgrade", "status": "FAILED", "from_build": OLD, "to_build": NEW, "detail": "timed out",
    })
    acks = iter([False, answer])

    async def upload(diag_id, result):
        return next(acks)

    monkeypatch.setattr(worker, "_upload_diagnostic_result", upload)
    assert not asyncio.run(worker._upgrade.report_result())
    assert worker._upgrade.plan.exists() and worker._upgrade.result.exists()
    assert asyncio.run(worker._upgrade.report_result())
    assert not worker._upgrade.plan.exists() and not worker._upgrade.result.exists()


def test_unreported_refusal_is_kept_and_sent_once_after_restart(worker_fixture, monkeypatch):
    """B126: a verdict the Broker never received survives on disk and is delivered when the Worker is back."""
    worker, diag, requests, results = worker_fixture
    reachable = worker._transport
    down = True

    def respond(request):
        if down and request.url.path == RESULT:
            raise httpx.ConnectError("network is unreachable")
        return reachable.handler(request)

    async def no_sleep(delay):
        return None

    monkeypatch.setattr("ma_worker.daemon.sleep", no_sleep)
    worker._transport = httpx.MockTransport(respond)
    diag["payload"]["requires_dist"].append("requests")
    asyncio.run(worker.run_diagnostic(diag))
    assert not results and worker._upgrade.result.is_file()
    assert not asyncio.run(worker._upgrade.report_result())

    down = False
    restarted = WorkerDaemon(worker.config, transport=worker._transport)
    restarted.restart_argv = worker.restart_argv
    assert asyncio.run(restarted.register_initial())
    assert asyncio.run(restarted._upgrade.report_result())
    reason = "dependencies changed; upgrade manually with pip"
    assert results == [{"status": "FAILED", "summary": reason, "detail": reason}]
    assert not restarted._upgrade.result.exists()


@pytest.mark.parametrize("becomes_idle", [True, False])
def test_upgrade_requested_while_busy_waits_for_idle_within_a_bound(worker_fixture, monkeypatch, becomes_idle):
    """B126: the request is held while work is in flight, then runs, or fails with the reason at the time limit."""
    worker, diag, requests, results = worker_fixture
    config_path = "/api/v1/worker/config/test-worker"
    fixture_transport = worker._transport

    def respond(request):
        if down and request.url.path == RESULT:
            raise httpx.ConnectError("network is unreachable")
        if request.url.path == config_path and not results:
            requests.append((request.method, config_path))
            return httpx.Response(200, json={"pending_diagnostics": [diag]})  # handed out again while unanswered
        return fixture_transport.handler(request)

    async def no_sleep(delay):
        return None

    monkeypatch.setattr("ma_worker.daemon.sleep", no_sleep)
    worker._transport = httpx.MockTransport(respond)
    now, down = 0.0, False
    worker._upgrade._clock = lambda: now
    spawned = []
    monkeypatch.setattr(self_upgrade, "_spawn_helper", spawned.append)
    worker._active_lease_ids.add("lease-in-flight")

    for now in (0.0, self_upgrade.BUSY_WAIT_SEC - 1):
        asyncio.run(worker.sync_remote_config_and_diagnostics())
        assert asyncio.run(worker.claim_available_tasks()) == []
    assert requests == [("GET", config_path)] * 2 and not spawned

    if becomes_idle:
        worker._active_lease_ids.clear()
    else:
        now = self_upgrade.BUSY_WAIT_SEC
        down = True
    asyncio.run(worker.sync_remote_config_and_diagnostics())
    if not becomes_idle:
        # The verdict was kept, not run again or held again; the next sync delivers it.
        assert not results and worker._upgrade.result.is_file() and not worker._upgrade.waiting_for_idle()
        down = False
        asyncio.run(worker.sync_remote_config_and_diagnostics())
    if becomes_idle:
        assert spawned == [worker._upgrade.plan] and worker._stop_event.is_set() and not results
    else:
        assert not spawned and not worker._stop_event.is_set()
        assert [(r["status"], r["summary"]) for r in results] == [
            ("FAILED", "Worker stayed busy for 10 min; the upgrade did not start"),
        ]
        asyncio.run(worker.claim_available_tasks())
        assert requests[-1] == ("POST", "/api/v1/worker/claim")


def test_paired_cli_restart_drops_consumed_join_argument(worker_fixture, tmp_path, monkeypatch):
    worker, _, _, _ = worker_fixture

    async def pair(**kwargs):
        return worker.config

    async def run():
        return None

    monkeypatch.setattr(cli, "pair_with_broker", pair)
    monkeypatch.setattr(cli, "WorkerDaemon", lambda config: worker)
    monkeypatch.setattr(worker, "run_forever", run)
    assert cli.main(["--broker-url", "http://broker", "--jo=test-pair-token", "--local-root", str(tmp_path)]) == 0
    assert worker.restart_argv == [sys.executable, "-m", "ma_worker.cli", "--local-root", str(tmp_path)]


@pytest.mark.parametrize("can_open", [True, False])
def test_standalone_cli_persists_console_output(tmp_path, monkeypatch, capsys, can_open):
    root = tmp_path / "worker"
    root.mkdir()
    config = tmp_path / "worker.toml"
    config.write_text(f"[worker]\nlocal_root = {json.dumps(root.as_posix())}\n", encoding="utf-8")
    log = root / "logs" / "worker.log"
    if not can_open:
        log.parent.touch()

    async def run():
        print("[ma-worker] test output", flush=True)
        logger = logging.Logger("worker-test")
        logger.addHandler(logging.StreamHandler())
        logger.warning("test warning\nsecond line")

    monkeypatch.setattr(cli, "WorkerDaemon", lambda cfg: SimpleNamespace(run_forever=run))
    assert cli.main(["--config", str(config)]) == 0
    console = capsys.readouterr()
    assert "[ma-worker] test output\n" in console.out
    assert "test warning\nsecond line\n" in console.err
    if can_open:
        assert f"Worker log at {log.resolve()}" in console.out
        lines = log.read_text(encoding="utf-8").splitlines()
        timestamp = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} "
        for message in ("[ma-worker] test output", "test warning", "second line"):
            assert any(re.fullmatch(timestamp + re.escape(message), line) for line in lines)
    else:
        assert console.err.count("Could not write Worker log") == 1


def test_standalone_cli_logs_unhandled_startup_exception_without_console(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    def fail(_cfg):
        raise RuntimeError("test startup failure")

    monkeypatch.setattr(cli, "WorkerDaemon", fail)
    with pytest.raises(RuntimeError, match="test startup failure"):
        cli.main(["--local-root", str(tmp_path)])

    output = (tmp_path / "logs" / "worker.log").read_text(encoding="utf-8")
    assert " Traceback (most recent call last):\n" in output
    assert " RuntimeError: test startup failure\n" in output
    assert sys.stdout is None and sys.stderr is None


def test_worker_log_does_not_duplicate_upgrade_helper_redirect(tmp_path, monkeypatch):
    log = tmp_path / "logs" / "worker.log"
    log.parent.mkdir()
    with log.open("a", encoding="utf-8") as redirected, monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", redirected)
        patch.setattr(sys, "stderr", redirected)
        with worker_log(tmp_path):
            print("[ma-worker] redirected output", flush=True)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[1].endswith(" [ma-worker] redirected output")


@pytest.mark.parametrize("can_rotate", [True, False])
def test_worker_log_rotates_and_survives_rotation_failure(tmp_path, monkeypatch, capsys, can_rotate):
    monkeypatch.setattr("ma_worker.worker_log.MAX_LOG_BYTES", 256)
    if not can_rotate:
        def fail_rotation(*_args):
            raise OSError("test rotation failure")

        monkeypatch.setattr("ma_worker.worker_log.RotatingFileHandler.rotate", fail_rotation)

    with worker_log(tmp_path):
        for index in range(30):
            print(f"[ma-worker] rotation message {index}", flush=True)

    console = capsys.readouterr()
    assert "[ma-worker] rotation message 29\n" in console.out
    logs = tmp_path / "logs"
    if can_rotate:
        assert sorted(path.name for path in logs.iterdir()) == [
            "worker.log", "worker.log.1", "worker.log.2", "worker.log.3",
        ]
        assert "[ma-worker] rotation message 29\n" in (logs / "worker.log").read_text(encoding="utf-8")
    else:
        assert console.err.count("Could not write Worker log") == 1


@pytest.fixture
def fake_install(tmp_path, monkeypatch):
    site = tmp_path / "Lib" / "site-packages"
    scripts = tmp_path / "Scripts"
    dist = site / "brainswat-0.4.0.dist-info"
    dist.mkdir(parents=True)
    scripts.mkdir()
    module = site / "worker.py"
    launcher = scripts / "bswat-worker.exe"
    alias = scripts / "ma-worker.exe"
    unrelated = scripts / "manual.exe"
    module.write_text("old", encoding="utf-8")
    launcher.write_text("old launcher", encoding="utf-8")
    alias.write_text("old alias", encoding="utf-8")
    unrelated.write_text("unrelated", encoding="utf-8")
    (dist / "METADATA").write_text("Name: brainswat\nVersion: 0.4.0\n", encoding="utf-8")
    record = dist / "RECORD"
    with record.open("w", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerows(
            (os.path.relpath(path, site).replace(os.sep, "/"), "", "")
            for path in [module, launcher, alias, dist / "METADATA", record]
        )
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(upgrade_helper.sysconfig, "get_path", lambda name: str(scripts))
    upgrades = tmp_path / "upgrades"
    upgrades.mkdir()
    return SimpleNamespace(
        site=site, scripts=scripts, dist=dist, module=module, launcher=launcher, alias=alias,
        unrelated=unrelated, record=record, upgrades=upgrades,
    )


@pytest.mark.parametrize("mode", ["healthy", "exit", "timeout", "pip-failure"])
def test_helper_installs_checks_health_and_rolls_back(fake_install, tmp_path, monkeypatch, mode):
    install = fake_install
    marker = install.upgrades / f"healthy-{NEW}"
    marker.touch()  # A marker from an earlier run does not count.
    extra = install.site / "new_module.py"
    old_started = tmp_path / "old-started"
    candidate_pid = tmp_path / "candidate-pid"
    argv = [sys.executable, "-c", "\n".join([
        "from pathlib import Path",
        "import os, sys, time",
        "module, marker, old_started = map(Path, sys.argv[1:4])",
        "mode = sys.argv[4]",
        "assert sys.prefix == sys.argv[6]",
        "if module.read_text() != 'old': Path(sys.argv[5]).write_text(str(os.getpid()))",
        "if module.read_text() == 'old': old_started.touch()",
        "elif mode == 'healthy':",
        "    marker.touch()",
        "    time.sleep(30)",
        "elif mode == 'timeout': time.sleep(30)",
        "else: sys.exit(7)",
    ]), str(install.module), str(marker), str(old_started), mode, str(candidate_pid), sys.prefix]
    plan_path = install.upgrades / "plan.json"
    wheel = install.upgrades / WHEEL
    wheel.touch()
    old = install.upgrades / "backup-earlier"
    old.mkdir()
    old_record = install.record.read_bytes()
    old_worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.25)"])
    upgrade_helper.write_json(plan_path, {
        "diag_id": "diag-upgrade", "from_build": OLD, "to_build": NEW, "interpreter": sys.executable,
        "pid": old_worker.pid, "cwd": str(tmp_path), "argv": argv, "wheel": str(wheel),
    })
    real_run = subprocess.run
    spawned = []
    start_worker = upgrade_helper._start_worker

    def run(command, **kwargs):
        if command[1:3] != ["-m", "pip"]:
            return real_run(command, **kwargs)
        assert command == [sys.executable, "-m", "pip", "install", "--no-deps", "--force-reinstall", "--no-index", str(wheel)]
        assert old_worker.poll() == 0
        assert not marker.exists()
        helper_plan = json.loads(plan_path.read_text(encoding="utf-8"))
        assert helper_plan["helper_pid"] == os.getpid() and helper_plan["created_at"] > 0
        if os.name == "nt":
            assert not install.launcher.exists() and not install.alias.exists()
            assert len(list(install.scripts.glob("*.exe.old-*"))) == 2
            assert install.unrelated.is_file()
        return real_run([sys.executable, "-c", "\n".join([
            "from pathlib import Path",
            "import sys",
            "module, launcher, alias, extra, record = map(Path, sys.argv[1:6])",
            "for path in (module, launcher, alias, extra): path.write_text('new')",
            "with record.open('a', encoding='utf-8') as stream: stream.write('new_module.py,,\\n')",
            "sys.exit(4 if sys.argv[6] == 'pip-failure' else 0)",
        ]), str(install.module), str(install.launcher), str(install.alias), str(extra), str(install.record), mode], **kwargs)

    def start(plan, local_root):
        process = start_worker(plan, local_root)
        spawned.append(process)
        if mode == "timeout" and len(spawned) == 1:
            # Keep candidate startup outside the helper's short health-check window.
            deadline = time.monotonic() + 60
            while not (candidate_pid.is_file() and candidate_pid.read_text().strip()):
                if process.poll() is not None:
                    pytest.fail(f"candidate exited with code {process.returncode} before writing its PID")
                if time.monotonic() >= deadline:
                    pytest.fail("candidate did not write its PID within 60 seconds")
                time.sleep(0.05)
        return process

    monkeypatch.setattr(upgrade_helper.subprocess, "run", run)
    monkeypatch.setattr(upgrade_helper, "_start_worker", start)
    monkeypatch.setattr(upgrade_helper, "HEALTH_TIMEOUT", 2 if mode == "timeout" else 10)
    if os.name != "nt":
        # Reap our fake parent on POSIX, where the helper cannot reap a process it did not start.
        old_worker.wait(timeout=5)
    try:
        assert upgrade_helper.run_upgrade(plan_path) == (mode == "healthy")
        result = json.loads((install.upgrades / "result.json").read_text(encoding="utf-8"))
        assert result["diag_id"] == "diag-upgrade" and result["from_build"] == OLD and result["to_build"] == NEW
        assert list(install.upgrades.glob("backup-*")) == [install.upgrades / f"backup-{OLD}"]
        assert not list(install.scripts.glob("*.exe.old-*"))
        assert install.unrelated.read_text(encoding="utf-8") == "unrelated"
        if mode == "healthy":
            assert marker.is_file() and result["status"] == "PASSED"
            assert install.module.read_text(encoding="utf-8") == "new" and extra.is_file()
            assert len(spawned) == 1 and spawned[0].poll() is None
            assert int(candidate_pid.read_text()) == spawned[0].pid
        else:
            assert result["status"] == "FAILED"
            reason = {"exit": "exited with code 7", "timeout": "health check timed out", "pip-failure": "exit status 4"}[mode]
            assert reason in result["detail"]
            assert install.module.read_text(encoding="utf-8") == "old" and not extra.exists()
            assert install.launcher.read_text(encoding="utf-8") == "old launcher"
            assert install.alias.read_text(encoding="utf-8") == "old alias"
            assert install.record.read_bytes() == old_record
            assert len(spawned) == (1 if mode == "pip-failure" else 2)
            if mode == "timeout":
                assert int(candidate_pid.read_text()) == spawned[0].pid and spawned[0].poll() is not None
            assert spawned[-1].wait(timeout=10) == 0 and old_started.is_file()
    finally:
        for process in [old_worker, *spawned]:
            upgrade_helper._stop_worker(process)


def test_helper_does_not_install_or_restart_while_old_worker_is_alive(fake_install, monkeypatch):
    install = fake_install
    monkeypatch.setattr(upgrade_helper, "EXIT_TIMEOUT", 0)
    plan = install.upgrades / "plan.json"
    upgrade_helper.write_json(plan, {"diag_id": "diag-upgrade", "from_build": OLD, "to_build": NEW, "pid": os.getpid()})
    assert not upgrade_helper.run_upgrade(plan)
    result = json.loads((install.upgrades / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "FAILED" and "old Worker did not exit" in result["detail"]
    assert not list(install.upgrades.glob("backup-*"))
    assert install.module.read_text(encoding="utf-8") == "old"


def test_windows_rename_branch_only_moves_recorded_launchers(fake_install, monkeypatch):
    monkeypatch.setattr(upgrade_helper, "IS_WINDOWS", True)
    install = fake_install
    renamed = {}
    upgrade_helper._rename_launchers(upgrade_helper._record_paths(upgrade_helper.metadata.distribution("brainswat")), renamed)
    assert set(renamed) == {install.launcher, install.alias}
    assert all(not path.exists() and moved.is_file() for path, moved in renamed.items())
    assert install.unrelated.is_file()


@pytest.mark.skipif(os.name != "nt", reason="running Windows launcher rename requires Windows")
def test_windows_can_rename_a_running_launcher(fake_install):
    install = fake_install
    shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe", install.launcher)
    process = subprocess.Popen(
        [str(install.launcher), "/d", "/c", "set /p value="], stdin=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        assert process.poll() is None
        renamed = {}
        upgrade_helper._rename_launchers({install.launcher}, renamed)
        assert not install.launcher.exists() and renamed[install.launcher].is_file()
        assert process.poll() is None
        renamed[install.launcher].replace(install.launcher)
    finally:
        process.communicate(b"done\r\n", timeout=10)
