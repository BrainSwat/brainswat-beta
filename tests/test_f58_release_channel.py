"""F58 Broker-side release lookup, authenticated download and upgrade requests."""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest

from helpers import NO_GAPS, sample_project_cfg, sample_task
from ma_broker.scheduler import ACTIONABLE_EVENT_TYPES
from ma_broker.scheduling.nodes import UPGRADE_DEADLINE_SEC
from ma_core import version
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.release import ReleaseUnavailable, find_release
from ma_core.security import resolve_secret_ref, sign_hmac_headers
from ma_core.serve import create_unified_app


VERSION = "0.4.0"
BUILD = "0123abcd"
REQUIRES_DIST = ["fastapi>=0.115", 'pywin32>=306; sys_platform == "win32"']
RELEASE = "/api/v1/worker/release"
NODES = "/api/live/nodes"
NODE = "node-a"
UPGRADE = f"{NODES}/{NODE}/upgrade"


@pytest.fixture(autouse=True)
def running_build(monkeypatch):
    monkeypatch.setattr(version, "package_version", lambda: VERSION)
    monkeypatch.setattr(version, "build_id", lambda: BUILD)


def write_wheel(data_dir, *, build=BUILD, package_version=VERSION):
    directory = data_dir / "releases"
    directory.mkdir(exist_ok=True)
    path = directory / f"brainswat-{package_version}-py3-none-any.whl"
    with ZipFile(path, "w") as wheel:
        wheel.writestr("ma_core/_build_info.py", f'"""Generated build info."""\nBUILD_COMMIT = {build!r}\n')
        requirements = "".join(f"Requires-Dist: {item}\n" for item in REQUIRES_DIST)
        wheel.writestr(
            f"brainswat-{package_version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: brainswat\nVersion: {package_version}\n{requirements}",
        )
    return path


def test_find_release_checks_identity_and_preserves_requirements(tmp_path):
    write_wheel(tmp_path, package_version="0.3.0")
    path = write_wheel(tmp_path)
    (path.parent / "brainswat-0.0.0-py3-none-any.whl").write_bytes(b"corrupt wheel")
    content = path.read_bytes()
    release = find_release(tmp_path)
    assert release.path == path
    assert release.upgrade_payload() == {
        "version": VERSION, "build": BUILD, "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content), "requires_dist": REQUIRES_DIST,
    }


@pytest.mark.parametrize("identity", [{"build": "other"}, {"package_version": "0.3.0"}])
def test_find_release_rejects_mismatched_wheel(tmp_path, identity):
    write_wheel(tmp_path, **identity)
    with pytest.raises(ReleaseUnavailable, match="No release wheel matches"):
        find_release(tmp_path)


def test_find_release_reports_missing_directory(tmp_path):
    with pytest.raises(ReleaseUnavailable, match="releases directory is missing"):
        find_release(tmp_path)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def pair(sched, node_id):
    issued = sched.create_pairing_token(suggested_node_id=node_id)
    return sched.pair_worker_node(pairing_token=issued["pairing_token"], host_os="linux")


def signed(credentials, method, path, body=b""):
    return {
        **bearer(credentials["worker_token"]),
        "X-MA-Worker-Node": credentials["node_id"],
        **sign_hmac_headers(credentials["hmac_secret"], method, path, body),
    }


SELF_UPGRADE = ["verification.direct_exec", "worker.self_upgrade"]


def register(sched, *, build="older", agent_id="local-mock-1", capabilities=SELF_UPGRADE):
    sched.register_worker({
        "schema_version": "1.0", "node_id": NODE, "host_os": "linux", "reported_at": utc_now_iso(),
        "worker_build": build, "worker_capabilities": list(capabilities), "executors": [{
            "agent_id": agent_id, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": [], "max_concurrency": 1, "current_load": 0,
        }],
    })


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, request, anyio_backend):
    cfg = BrokerConfig(data_dir=tmp_path, network_mode=getattr(request, "param", "lan"))
    app = create_unified_app(cfg, auto_seed_project=False)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as client:
            yield app, client, bearer(app.state.operator_token)
    finally:
        app.state.storage.close()


@pytest.mark.anyio
async def test_broker_checks_for_release_at_startup(broker, tmp_path, caplog):
    app, _, _ = broker
    wheel = write_wheel(tmp_path)
    with caplog.at_level("INFO", logger="ma_broker.server"):
        async with app.router.lifespan_context(app):
            assert f"Worker release available: {wheel.name}" in caplog.text


@pytest.mark.anyio
async def test_worker_release_routes_require_signed_credentials_and_refresh_on_demand(broker, tmp_path):
    app, client, operator = broker
    creds = pair(app.state.scheduler, NODE)
    paths = (RELEASE, f"{RELEASE}/wheel")
    for path in paths:
        for headers in ({}, operator, bearer(creds["worker_token"]), signed(creds, "GET", f"{path}/wrong")):
            assert (await client.get(path, headers=headers)).status_code == 401
        unavailable = await client.get(path, headers=signed(creds, "GET", path))
        assert unavailable.status_code == 404
        assert "directory is missing" in unavailable.json()["detail"]

    wheel = write_wheel(tmp_path)
    content = wheel.read_bytes()
    metadata = await client.get(RELEASE, headers=signed(creds, "GET", RELEASE))
    assert metadata.status_code == 200
    assert metadata.json() == {
        "filename": wheel.name, "version": VERSION, "build": BUILD, "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(), "requires_dist": REQUIRES_DIST,
    }
    download = await client.get(paths[1], headers=signed(creds, "GET", paths[1]))
    assert download.status_code == 200
    assert download.content == content
    assert int(download.headers["Content-Length"]) == len(content)
    write_wheel(tmp_path, build="other")  # Replace the staged file at the same path.
    assert (await client.get(paths[1], headers=signed(creds, "GET", paths[1]))).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(("status", "event_type"), [
    ("PASSED", "node.upgrade_finished"), ("FAILED", "node.upgrade_failed"),
])
async def test_operator_requests_upgrade_and_only_assigned_worker_reports_result(broker, tmp_path, status, event_type):
    app, client, operator = broker
    sched = app.state.scheduler
    creds = pair(sched, NODE)
    other = pair(sched, "node-other")
    register(sched)
    wheel = write_wheel(tmp_path)
    content = wheel.read_bytes()
    payload = {
        "version": VERSION, "build": BUILD, "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(), "requires_dist": REQUIRES_DIST,
    }

    nodes = (await client.get(NODES, headers=operator)).json()["nodes"]
    node = next(node for node in nodes if node["node_id"] == NODE)
    assert node["upgrade_available"] is True
    assert node["upgrade_unavailable_reason"] is None

    response = await client.post(UPGRADE, headers=operator)
    assert response.status_code == 200, response.text
    diag_id = response.json()["diag_id"]
    config_path = f"/api/v1/worker/config/{NODE}"
    config = await client.get(config_path, headers=signed(creds, "GET", config_path))
    (diagnostic,) = config.json()["pending_diagnostics"]
    assert diagnostic["diag_id"] == diag_id
    assert diagnostic["kind"] == "upgrade_worker"
    assert diagnostic["payload"] == payload

    (requested,) = [
        event for event in sched.list_events_since(project_id="_global") if event["event_type"] == "node.upgrade_requested"
    ]
    assert requested["actor"] == {"kind": "human", "id": "operator"}
    assert requested["payload"] == {"diag_id": diag_id, "node_id": NODE, **payload}

    result_path = f"/api/v1/worker/diagnostics/{diag_id}/result"
    result = {"status": status, "summary": "Worker summary", "detail": "Worker upgrade detail"}
    body = json.dumps(result).encode()
    wrong = await client.post(result_path, content=body, headers=signed(other, "POST", result_path, body))
    assert wrong.status_code == 403
    for _ in range(2):
        response = await client.post(result_path, content=body, headers=signed(creds, "POST", result_path, body))
        assert response.status_code == 200, response.text
        assert response.json()["result"] == result
    (completed,) = [
        event for event in sched.list_events_since(project_id="_global") if event["event_type"] == event_type
    ]
    assert completed["actor"] == {"kind": "local_worker", "id": NODE}
    assert completed["payload"] == {"diag_id": diag_id, "node_id": NODE, "status": status, "detail": result["detail"]}
    assert {"node.upgrade_requested", "node.upgrade_finished", "node.upgrade_failed"}.isdisjoint(ACTIONABLE_EVENT_TYPES)


@pytest.mark.anyio
@pytest.mark.parametrize(("condition", "reason"), [
    ("no-release", "directory is missing"),
    ("offline", "offline"),
    ("built-in", "Upgrade the Broker instead"),
    ("current", "already runs this build"),
    ("busy", "Wait until idle"),
])
async def test_ineligible_nodes_are_rejected_and_show_the_same_reason(broker, tmp_path, condition, reason):
    app, client, operator = broker
    sched = app.state.scheduler
    if condition != "no-release":
        write_wheel(tmp_path)
    register(sched, build=BUILD if condition == "current" else "older")
    if condition == "built-in":
        app.state.embedded_worker = SimpleNamespace(config=SimpleNamespace(node_id=NODE))
    if condition == "offline":
        with sched.storage.transaction() as conn:
            conn.execute("UPDATE worker_nodes SET last_seen_at = 0 WHERE node_id = ?", (NODE,))
    if condition == "busy":
        sched.register_project(sample_project_cfg())
        run_id = sched.create_or_update_run(project_id="demo", goal="Test active lease")["run_id"]
        task = sample_task(project_id="demo", run_id=run_id, task_id="busy", title="Busy")
        sched.submit_task_dag(project_id="demo", run_id=run_id, tasks=[task])
        assert sched.claim_tasks(node_id=NODE, executor_ids=["local-mock-1"])

    refused = await client.post(UPGRADE, headers=operator)
    assert refused.status_code == 409, refused.text
    assert reason in refused.json()["detail"]
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    assert node["upgrade_available"] is False
    assert node["upgrade_unavailable_reason"] == refused.json()["detail"]
    assert sched.list_node_diagnostics(NODE) == []


@pytest.mark.anyio
@pytest.mark.parametrize("broker", ["local", "lan"], indirect=True)
async def test_brain_cannot_request_upgrade_or_use_generic_diagnostic_routes(broker, tmp_path):
    app, client, operator = broker
    sched = app.state.scheduler
    token = sched.create_brain("planner", "Planner", [])
    register(sched)
    write_wheel(tmp_path)
    for headers in ({}, bearer(token)):
        assert (await client.post(UPGRADE, headers=headers)).status_code == 401

    body = {"kind": "upgrade_worker", "payload": {"build": "arbitrary"}}
    assert (await client.post(f"{NODES}/{NODE}/diagnostics", json=body, headers=operator)).status_code == 400
    cfg = app.state.broker_config
    worker = bearer(resolve_secret_ref(cfg.worker_token_ref, default="dev-worker-token"))
    response = await client.post(f"/api/v1/dashboard/nodes/{NODE}/diagnostics", json=body, headers=worker)
    assert response.status_code == 400
    assert sched.list_node_diagnostics(NODE) == []


@pytest.mark.anyio
async def test_worker_without_self_upgrade_capability_must_be_upgraded_by_hand(broker, tmp_path):
    app, client, operator = broker
    write_wheel(tmp_path)
    register(app.state.scheduler, capabilities=["verification.direct_exec"])
    refused = await client.post(UPGRADE, headers=operator)
    assert refused.status_code == 409
    assert "by hand once" in refused.json()["detail"]
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    assert node["upgrade_unavailable_reason"] == refused.json()["detail"]
    assert node["latest_upgrade"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["PASSED", "FAILED"])
async def test_nodes_view_tracks_the_latest_upgrade_until_the_worker_reports(broker, tmp_path, status):
    app, client, operator = broker
    sched = app.state.scheduler
    creds = pair(sched, NODE)
    register(sched)
    write_wheel(tmp_path)
    diag_id = (await client.post(UPGRADE, headers=operator)).json()["diag_id"]

    # A second click while the first upgrade runs is refused, also while the restarting Worker is offline.
    again = await client.post(UPGRADE, headers=operator)
    assert again.status_code == 409
    assert again.json()["detail"] == "Worker upgrade is in progress"
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE worker_nodes SET last_seen_at = 0 WHERE node_id = ?", (NODE,))
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    assert node["upgrade_unavailable_reason"] == "Worker upgrade is in progress"
    assert node["latest_upgrade"] == {
        "diag_id": diag_id, "state": "in_progress", "to_version": VERSION, "to_build": BUILD,
        "requested_at": node["latest_upgrade"]["requested_at"], "finished_at": None, "detail": "",
    }

    # Work on the node comes first, and Studio says so (B131).
    register(sched)
    with sched.storage.transaction() as conn:
        conn.execute("PRAGMA defer_foreign_keys = ON")
        conn.execute("INSERT INTO leases (lease_id, task_id, attempt_no, agent_id, node_id, status, expires_at, last_heartbeat_at)"
                     " VALUES ('lease-1', 't-1', 1, 'agent-1', ?, 'ACTIVE', 9e12, 9e12)", (NODE,))
        assert sched.latest_worker_upgrade(NODE, node_status="ONLINE")["waiting_idle"] is True
        conn.execute("DELETE FROM leases WHERE lease_id = 'lease-1'")

    result_path = f"/api/v1/worker/diagnostics/{diag_id}/result"
    body = json.dumps({"status": status, "summary": "Summary", "detail": "Rolled\n back  to the old version"}).encode()
    assert (await client.post(result_path, content=body, headers=signed(creds, "POST", result_path, body))).is_success
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    latest = node["latest_upgrade"]
    assert latest["state"] == ("passed" if status == "PASSED" else "failed")
    assert latest["finished_at"]
    assert latest["detail"] == "Rolled back to the old version"
    assert node["upgrade_available"] is True  # The test Worker still reports the old build.


@pytest.mark.anyio
async def test_unanswered_upgrade_fails_with_an_upgrade_event(broker, tmp_path):
    app, client, operator = broker
    sched = app.state.scheduler
    creds = pair(sched, NODE)
    register(sched)
    write_wheel(tmp_path)
    diag_id = (await client.post(UPGRADE, headers=operator)).json()["diag_id"]
    with sched.storage.transaction() as conn:
        conn.execute(
            "UPDATE node_diagnostics SET status = 'RUNNING', dispatch_count = 3, dispatched_at = 0 WHERE diag_id = ?",
            (diag_id,),
        )
    config_path = f"/api/v1/worker/config/{NODE}"
    config = await client.get(config_path, headers=signed(creds, "GET", config_path))
    assert config.json()["pending_diagnostics"] == []
    (failed,) = [
        event for event in sched.list_events_since(project_id="_global") if event["event_type"] == "node.upgrade_failed"
    ]
    assert failed["payload"]["diag_id"] == diag_id
    assert "no result after 3 dispatches" in failed["payload"]["detail"]
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    assert node["latest_upgrade"]["state"] == "failed"
    assert node["upgrade_available"] is True


@pytest.mark.anyio
@pytest.mark.parametrize(("online", "minutes_ago", "state"), [
    (False, 20, "lost"), (False, 5, "in_progress"), (True, 20, "in_progress"),
])
async def test_node_that_never_returns_after_an_upgrade_is_shown_as_lost(broker, tmp_path, online, minutes_ago, state):
    """A Worker that never polls again never reaches the unanswered-diagnostic timeout; say so instead of 'in progress'."""
    app, client, operator = broker
    sched = app.state.scheduler
    register(sched)
    write_wheel(tmp_path)
    diag_id = (await client.post(UPGRADE, headers=operator)).json()["diag_id"]
    requested = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - minutes_ago * 60))
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE node_diagnostics SET created_at = ? WHERE diag_id = ?", (requested, diag_id))
        if not online:
            conn.execute("UPDATE worker_nodes SET last_seen_at = 0 WHERE node_id = ?", (NODE,))
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    latest = node["latest_upgrade"]
    assert latest["state"] == state
    assert latest["requested_at"] == requested
    if state == "lost":
        assert latest["detail"] == "No word from the Worker 20 min after the upgrade request"
        assert node["upgrade_unavailable_reason"] == "Worker upgrade is in progress"


@pytest.mark.anyio
async def test_upgrade_without_a_verdict_fails_at_its_deadline_and_can_be_retried(broker, tmp_path):
    """B126: the stored state stops saying in progress; the Worker's own late verdict replaces the Broker's once."""
    app, client, operator = broker
    sched = app.state.scheduler
    creds = pair(sched, NODE)
    register(sched)
    write_wheel(tmp_path)
    diag_id = (await client.post(UPGRADE, headers=operator)).json()["diag_id"]

    sched.reap_worker_upgrades(now_ts=time.time() + UPGRADE_DEADLINE_SEC - 60)
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    assert node["latest_upgrade"]["state"] == "in_progress"
    sched.reap_worker_upgrades(now_ts=time.time() + UPGRADE_DEADLINE_SEC + 60)
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    assert node["latest_upgrade"]["state"] == "failed"
    assert node["latest_upgrade"]["detail"] == "The Worker did not pick up the upgrade request within 30 min"
    assert node["upgrade_available"] is True

    result_path = f"/api/v1/worker/diagnostics/{diag_id}/result"
    body = json.dumps({"status": "FAILED", "summary": "wheel download failed", "detail": "wheel download failed"}).encode()
    for _ in range(2):
        response = await client.post(result_path, content=body, headers=signed(creds, "POST", result_path, body))
        assert response.status_code == 200, response.text
    failures = [
        event["payload"]["detail"] for event in sched.list_events_since(project_id="_global")
        if event["event_type"] == "node.upgrade_failed"
    ]
    assert failures == ["The Worker did not pick up the upgrade request within 30 min", "wheel download failed"]
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    assert node["latest_upgrade"]["detail"] == "wheel download failed"
    assert (await client.post(UPGRADE, headers=operator)).status_code == 200


@pytest.mark.anyio
async def test_busy_worker_that_waits_for_idle_accepts_an_upgrade_request(broker, tmp_path):
    """B126: a Worker that holds the upgrade until its work is done is not refused for an active lease."""
    app, client, operator = broker
    sched = app.state.scheduler
    write_wheel(tmp_path)
    register(sched, capabilities=[*SELF_UPGRADE, "worker.upgrade_when_idle"])
    sched.register_project(sample_project_cfg())
    run_id = sched.create_or_update_run(project_id="demo", goal="Test active lease")["run_id"]
    sched.submit_task_dag(project_id="demo", run_id=run_id, tasks=[
        sample_task(project_id="demo", run_id=run_id, task_id="busy", title="Busy"),
    ])
    assert sched.claim_tasks(node_id=NODE, executor_ids=["local-mock-1"])
    (node,) = (await client.get(NODES, headers=operator)).json()["nodes"]
    assert node["upgrade_available"] is True
    assert (await client.post(UPGRADE, headers=operator)).status_code == 200
