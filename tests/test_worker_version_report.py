"""B82 ①④: Worker version, build and capabilities on registration; verification_programs sent as a digest."""

from __future__ import annotations

import re
import asyncio
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from helpers import NO_GAPS
from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core import version as version_mod
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.schemas import SchemaValidationError, validate_payload
from ma_core.serve import create_unified_app
from ma_worker import discovery
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon

REPO = Path(__file__).resolve().parents[1]
PROGRAMS = ["git", "python", "pytest"]


def base_registration(node_id: str = "node-a", **fields) -> dict:
    return {
        "schema_version": "1.0",
        "node_id": node_id,
        "host_os": "linux",
        "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": f"mock-{node_id}",
            "executor_type": "mock",
            "adapter_mode": "mock",
            "health": "READY",
            "capabilities": [],
            "max_concurrency": 1,
            "current_load": 0,
            "permission_gaps": NO_GAPS,
        }],
        **fields,
    }


@pytest.fixture
def scheduler(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    try:
        yield BrokerScheduler(storage, config)
    finally:
        storage.close()


def stored(scheduler: BrokerScheduler, node_id: str = "node-a") -> dict:
    row = scheduler.storage.query_all("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,))[0]
    return scheduler.storage.loads(row["registration_json"])


# --- build identity -------------------------------------------------------------------------------------------


def test_build_id_reads_build_info_module(monkeypatch):
    monkeypatch.setitem(sys.modules, "ma_core._build_info", types.SimpleNamespace(BUILD_COMMIT=" 0123abcd4567 "))
    assert version_mod.build_id() == "0123abcd4567"


def test_build_id_is_none_when_build_info_missing_or_empty(monkeypatch):
    monkeypatch.setitem(sys.modules, "ma_core._build_info", None)  # import raises ImportError
    assert version_mod.build_id() is None
    monkeypatch.setitem(sys.modules, "ma_core._build_info", types.SimpleNamespace(BUILD_COMMIT=None))
    assert version_mod.build_id() is None
    monkeypatch.setitem(sys.modules, "ma_core._build_info", types.SimpleNamespace(BUILD_COMMIT="  "))
    assert version_mod.build_id() is None
    monkeypatch.setitem(sys.modules, "ma_core._build_info", types.SimpleNamespace())
    assert version_mod.build_id() is None


def test_source_checkout_build_info_is_unknown():
    from ma_core import _build_info

    assert _build_info.BUILD_COMMIT is None


def test_version_lookup_never_touches_git(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError(f"runtime version lookup must not run processes: {args!r}")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "ma_core._build_info", None)
    assert version_mod.build_id() is None
    version_mod.package_version()  # metadata only
    source = Path(version_mod.__file__).read_text(encoding="utf-8")
    assert ".git" not in source and "subprocess" not in source


def test_package_version_is_none_when_not_installed(monkeypatch):
    def missing(name):
        raise version_mod.PackageNotFoundError(name)

    monkeypatch.setattr(version_mod, "version", missing)
    assert version_mod.package_version() is None
    monkeypatch.setattr(version_mod, "version", lambda name: "0.4.0")
    assert version_mod.package_version() == "0.4.0"


def _load_setup_module():
    spec = importlib.util.spec_from_file_location("brainswat_setup_under_test", REPO / "setup.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # __name__ is not "__main__", so setup() does not run
    return module


def test_build_hook_writes_commit_into_build_info(monkeypatch, tmp_path):
    setup_mod = _load_setup_module()
    monkeypatch.setenv("BRAINSWAT_BUILD_COMMIT", "feedface1234")
    assert setup_mod.resolve_build_commit(tmp_path) == "feedface1234"
    target = setup_mod.write_build_info(tmp_path / "build-lib", "feedface1234")
    assert target == tmp_path / "build-lib" / "ma_core" / "_build_info.py"
    namespace: dict = {}
    exec(target.read_text(encoding="utf-8"), namespace)
    assert namespace["BUILD_COMMIT"] == "feedface1234"
    namespace = {}
    exec(setup_mod.render_build_info(None), namespace)
    assert namespace["BUILD_COMMIT"] is None

    monkeypatch.delenv("BRAINSWAT_BUILD_COMMIT")

    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(setup_mod.subprocess, "run", no_git)
    assert setup_mod.resolve_build_commit(tmp_path) is None
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 128, stdout="", stderr="not a git repository"),
    )
    assert setup_mod.resolve_build_commit(tmp_path) is None


def test_version_status_rules():
    vs = version_mod.version_status
    assert vs(None, None, reference_version="0.4.0", reference_build="abc") == "unknown"
    assert vs("0.3.9", None, reference_version="0.4.0", reference_build=None) == "outdated"
    assert vs("0.4.0", "dev1", reference_version="0.4.0", reference_build="rel1") == "outdated"
    assert vs("0.4.0", None, reference_version="0.4.0", reference_build="rel1") == "current"
    assert vs("0.4.0", "rel1", reference_version="0.4.0", reference_build="rel1") == "current"
    assert vs("0.4.0", "x", reference_version=None, reference_build=None) == "current"


# --- schema ----------------------------------------------------------------------------------------------------


def test_identity_fields_validate_against_worker_schema():
    identity = discovery.worker_identity()
    assert set(identity) == {"worker_version", "worker_build", "worker_capabilities"}
    assert "verification.direct_exec" in identity["worker_capabilities"]
    digest = discovery.verification_programs_digest(PROGRAMS)
    validate_payload("worker-profile.schema.json", base_registration(**identity, verification_programs_digest=digest))
    validate_payload("worker-profile.schema.json", base_registration(
        worker_version="0.4.0", worker_build=None, worker_capabilities=["verification.direct_exec"],
    ))
    for bad in ({"verification_programs_digest": "md5:abc"}, {"worker_capabilities": ["Bad Name"]},
                {"worker_version": 4}):
        with pytest.raises(SchemaValidationError):
            validate_payload("worker-profile.schema.json", base_registration(**bad))


def test_digest_is_order_independent_and_changes_with_content():
    digest = discovery.verification_programs_digest
    assert digest(["b", "a"]) == digest(["a", "b"])
    assert digest(["a"]) != digest(["a", "b"])
    assert digest([]).startswith("sha256:")


# --- Broker storage and node view -------------------------------------------------------------------------------


def test_broker_stores_identity_and_flags_version_mismatch(scheduler, monkeypatch):
    monkeypatch.setattr("ma_broker.scheduling.nodes.package_version", lambda: "0.4.0")
    monkeypatch.setattr("ma_broker.scheduling.nodes.build_id", lambda: "rel1")
    scheduler.register_worker(base_registration(
        "node-a", worker_version="0.4.0", worker_build="rel1", worker_capabilities=["verification.direct_exec"],
    ))
    scheduler.register_worker(base_registration("node-b", worker_version="0.4.0", worker_build="dev9"))
    scheduler.register_worker(base_registration("node-c", worker_version="0.3.0", worker_build=None))
    scheduler.register_worker(base_registration("node-old"))  # an older Worker without the new fields
    assert stored(scheduler, "node-a")["worker_build"] == "rel1"
    nodes = {n["node_id"]: n for n in scheduler.list_nodes_overview()}
    assert nodes["node-a"]["worker_version"] == "0.4.0"
    assert nodes["node-a"]["worker_capabilities"] == ["verification.direct_exec"]
    assert nodes["node-a"]["version_status"] == "current"
    assert nodes["node-b"]["version_status"] == "outdated"
    assert nodes["node-c"]["version_status"] == "outdated"
    old = nodes["node-old"]
    assert old["node_status"] == "ONLINE"
    assert (old["worker_version"], old["worker_build"], old["worker_capabilities"]) == (None, None, [])
    assert old["version_status"] == "unknown"


# --- digest-only heartbeats at the Broker ----------------------------------------------------------------------


def test_broker_keeps_programs_on_digest_only_heartbeat(scheduler):
    digest = discovery.verification_programs_digest(PROGRAMS)
    first = scheduler.register_worker(base_registration(verification_programs=PROGRAMS, verification_programs_digest=digest))
    assert "resend_verification_programs" not in first
    again = scheduler.register_worker(base_registration(verification_programs_digest=digest))
    assert "resend_verification_programs" not in again
    assert stored(scheduler)["verification_programs"] == PROGRAMS

    changed = [*PROGRAMS, "node"]
    new_digest = discovery.verification_programs_digest(changed)
    scheduler.register_worker(base_registration(verification_programs=changed, verification_programs_digest=new_digest))
    assert stored(scheduler)["verification_programs"] == changed
    scheduler.register_worker(base_registration(verification_programs_digest=new_digest))
    assert stored(scheduler)["verification_programs"] == changed


def test_broker_requests_full_list_for_unknown_digest(scheduler):
    digest = discovery.verification_programs_digest(PROGRAMS)
    response = scheduler.register_worker(base_registration(verification_programs_digest=digest))
    assert response["resend_verification_programs"] is True
    assert "verification_programs" not in stored(scheduler)  # unknown until the full list arrives

    scheduler.register_worker(base_registration(verification_programs=PROGRAMS, verification_programs_digest=digest))
    other = discovery.verification_programs_digest(["only-this"])
    response = scheduler.register_worker(base_registration(verification_programs_digest=other))
    assert response["resend_verification_programs"] is True
    assert "verification_programs" not in stored(scheduler)  # a stale list for another digest is not kept


def test_old_worker_registration_without_digest_still_replaces_snapshot(scheduler):
    scheduler.register_worker(base_registration(verification_programs=PROGRAMS))
    assert stored(scheduler)["verification_programs"] == PROGRAMS
    response = scheduler.register_worker(base_registration())
    assert "resend_verification_programs" not in response
    assert "verification_programs" not in stored(scheduler)


# --- Worker end to end -----------------------------------------------------------------------------------------


class RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.registrations: list[dict] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/worker/register":
            body = await request.aread()
            self.registrations.append(json.loads(body))
        return await self.inner.handle_async_request(request)


def _unified_app(data_dir: Path):
    return create_unified_app(
        BrokerConfig(data_dir=data_dir, network_mode="local"), auto_seed_project=False, start_local_worker=False,
    )


def test_worker_heartbeats_send_digest_and_full_list_only_when_needed(tmp_path, monkeypatch):
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])
    programs = list(PROGRAMS)
    discover = Mock(side_effect=lambda env: list(programs))
    monkeypatch.setattr("ma_worker.daemon.discover_verification_programs", discover)
    monkeypatch.setattr(discovery, "package_version", lambda: "0.4.0")
    monkeypatch.setattr(discovery, "build_id", lambda: "abc123def456")

    async def exercise():
        app = _unified_app(tmp_path / "broker")
        transport = RecordingTransport(httpx.ASGITransport(app=app))
        adapter = MockAdapter("mock-a")
        daemon = WorkerDaemon(
            WorkerConfig(node_id="node-a", local_root=tmp_path / "worker", broker_url="http://localhost"),
            adapters={adapter.agent_id: adapter},
            transport=transport,
        )
        sched = app.state.scheduler

        # First registration in this process: full list, digest, version, build, capabilities.
        await daemon.register_node()
        first = transport.registrations[-1]
        validate_payload("worker-profile.schema.json", first)
        assert first["verification_programs"] == PROGRAMS
        assert first["verification_programs_digest"] == discovery.verification_programs_digest(PROGRAMS)
        assert first["worker_version"] == "0.4.0"
        assert first["worker_build"] == "abc123def456"
        assert "verification.direct_exec" in first["worker_capabilities"]

        # Unchanged list: the heartbeat carries only the digest; the Broker keeps the list.
        await daemon.register_node()
        second = transport.registrations[-1]
        validate_payload("worker-profile.schema.json", second)
        assert "verification_programs" not in second
        assert second["verification_programs_digest"] == first["verification_programs_digest"]
        assert stored(sched)["verification_programs"] == PROGRAMS

        # Changed list: sent in full and stored.
        programs.append("node")
        await daemon.register_node()
        third = transport.registrations[-1]
        assert third["verification_programs"] == [*PROGRAMS, "node"]
        assert stored(sched)["verification_programs"] == [*PROGRAMS, "node"]
        await daemon.register_node()
        assert "verification_programs" not in transport.registrations[-1]

        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            live = (await client.get("/api/live/nodes")).json()
        assert "broker_version" in live and "broker_build" in live
        node = live["nodes"][0]
        assert (node["worker_version"], node["worker_build"]) == ("0.4.0", "abc123def456")
        assert node["version_status"] in ("current", "outdated")
        assert "verification.direct_exec" in node["worker_capabilities"]

        # The Broker lost its state (fresh database): it asks for the list, and the next heartbeat carries it.
        fresh = _unified_app(tmp_path / "broker-fresh")
        transport.inner = httpx.ASGITransport(app=fresh)
        response = await daemon.register_node()
        assert "verification_programs" not in transport.registrations[-1]
        assert response["resend_verification_programs"] is True
        await daemon.register_node()
        assert transport.registrations[-1]["verification_programs"] == [*PROGRAMS, "node"]
        assert stored(fresh.state.scheduler)["verification_programs"] == [*PROGRAMS, "node"]
        await daemon.register_node()
        assert "verification_programs" not in transport.registrations[-1]

    asyncio.run(exercise())


def test_worker_without_program_snapshot_sends_neither_list_nor_digest(tmp_path, monkeypatch):
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])
    monkeypatch.setattr("ma_worker.daemon.discover_verification_programs", Mock(return_value=None))

    async def exercise():
        app = _unified_app(tmp_path / "broker")
        transport = RecordingTransport(httpx.ASGITransport(app=app))
        adapter = MockAdapter("mock-a")
        daemon = WorkerDaemon(
            WorkerConfig(node_id="node-a", local_root=tmp_path / "worker", broker_url="http://localhost"),
            adapters={adapter.agent_id: adapter},
            transport=transport,
        )
        response = await daemon.register_node()
        sent = transport.registrations[-1]
        assert "verification_programs" not in sent and "verification_programs_digest" not in sent
        assert "resend_verification_programs" not in response
        assert "worker_capabilities" in sent

    asyncio.run(exercise())
