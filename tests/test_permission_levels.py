"""The four permission levels: their order, what a task that names none gets, and what an executor cannot hold."""

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import ma_core
from ma_broker.storage import BrokerStorage
from ma_core import permission_levels as levels
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from tests.helpers import NO_GAPS, mock_executor, sample_project_cfg

SCHEMAS = Path(ma_core.__file__).parent / "schemas"


def test_the_schemas_name_the_same_levels():
    spec = json.loads((SCHEMAS / "task-spec.schema.json").read_text(encoding="utf-8"))
    report = json.loads((SCHEMAS / "task-report.schema.json").read_text(encoding="utf-8"))
    profile = json.loads((SCHEMAS / "worker-profile.schema.json").read_text(encoding="utf-8"))
    gaps = profile["properties"]["executors"]["items"]["properties"]["permission_gaps"]
    assert spec["properties"]["permission_level"]["enum"] == list(levels.LEVELS)
    assert report["properties"]["needs_permission"]["properties"]["level"]["enum"] == list(levels.LEVELS[1:])
    assert tuple(gaps["properties"]) == levels.LEVELS


@pytest.mark.parametrize(("spec", "level"), [
    ({"task_type": "IMPLEMENT", "sandbox_mode": "workspace-write"}, "edit_net"),
    ({"task_type": "REVIEW", "sandbox_mode": "read-only"}, "read"),
    ({"task_type": "RESEARCH"}, "read"),
    ({"task_type": "IMPLEMENT", "sandbox_mode": "workspace-write", "permission_level": "full"}, "full"),
    ({"task_type": "IMPLEMENT", "sandbox_mode": "read-only", "permission_level": "full"}, "read"),  # the lower one holds
    ({"task_type": "IMPLEMENT", "sandbox_mode": "workspace-write", "permission_level": "root"}, "edit_net"),
    ({"task_type": "IMPLEMENT", "sandbox_mode": "workspace-write", "permission_level": "edit"}, "edit"),
])
def test_the_level_of_a_task(spec, level):
    assert levels.level_of(spec) == level
    assert levels.sandbox_mode_of(level) == ("read-only" if level == "read" else "workspace-write")


def test_what_an_executor_cannot_hold():
    new = {"permission_gaps": {"read": [], "edit": ["network", "write"], "edit_net": ["write"], "full": []}}
    assert levels.gaps_of(new, "read") == []
    assert levels.gaps_of(new, "edit") == ["write", "network"]
    assert levels.gaps_of(new, "full") == []
    assert levels.gaps_of({"permission_gaps": {"read": []}}, "edit") is None  # it cannot run at that level
    assert levels.gaps_of({"permission_gaps": {"read": []}}, "full") is None
    # A Worker that says nothing is too old to hold anything but a read-only task: unknown is a gap, never a promise.
    assert [levels.gaps_of({}, level) for level in levels.LEVELS] == [[], ["unknown"], ["unknown"], None]
    assert levels.uncovered(["write", "network"], ["write"]) == ["network"]


def test_an_existing_database_gets_the_new_columns(tmp_path):
    path = tmp_path / "broker.sqlite3"
    BrokerStorage(path).close()
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE tasks DROP COLUMN permission_granted")
        conn.execute("ALTER TABLE attempts DROP COLUMN permission_json")
        conn.execute("DROP TABLE agent_permissions")
    storage = BrokerStorage(path)
    names = {table: {row["name"] for row in storage.query_all(f"PRAGMA table_info({table})")}
             for table in ("tasks", "attempts", "agent_permissions")}
    storage.close()
    assert "permission_granted" in names["tasks"] and "permission_json" in names["attempts"]
    assert names["agent_permissions"] == {"agent_id", "ceiling", "accepted_json", "updated_at"}


@pytest.fixture
def start(tmp_path):
    """Start the server on the same data folder, as often as asked."""
    started = []

    def run():
        if started:
            started[-1].state.storage.close()
        config = BrokerConfig(data_dir=tmp_path / "data", network_mode="local")
        started.append(create_unified_app(config, auto_seed_project=False, start_local_worker=False))
        return started[-1].state.scheduler, TestClient(started[-1], client=("127.0.0.1", 50000))

    yield run
    started[-1].state.storage.close()


def test_the_projects_there_are_keep_the_ceilings_and_a_later_one_gets_the_default(start):
    sched, _ = start()
    for project_id in ("open", "shelved"):
        sched.register_project(sample_project_cfg(project_id))
    sched.set_project_archived(project_id="shelved", archived=True)
    with sched.storage.transaction() as conn:  # as a version left it whose ceilings held in every project
        conn.execute("DROP TABLE agent_project_permissions")
        conn.execute("DELETE FROM broker_meta WHERE key = 'project_ceiling_backfill'")
        conn.executemany(
            "INSERT INTO agent_permissions (agent_id, ceiling, accepted_json, updated_at) VALUES (?, ?, ?, 'x')",
            [("free", "full", '{"edit": ["write"]}'), ("looks", "read", "{}"), ("usual", "edit_net", "{}")],
        )

    def ceilings(project_id):
        return {agent: sched.agent_permission(agent, project_id)["ceiling"] for agent in ("free", "looks", "usual")}

    usual = dict.fromkeys(("free", "looks", "usual"), "edit_net")
    sched, _ = start()
    assert ceilings("open") == ceilings("shelved") == {"free": "full", "looks": "read", "usual": "edit_net"}
    assert sched.storage.query_one("SELECT COUNT(*) AS n FROM agent_project_permissions")["n"] == 4
    sched.register_project(sample_project_cfg("later"))
    assert ceilings("later") == usual
    assert sched.agent_permission("free", "later")["accepted"] == {"edit": ["write"]}, "that is about the machine"

    sched.set_agent_permission("free", "open", ceiling="edit")
    sched, _ = start()
    assert ceilings("open") == {"free": "edit", "looks": "read", "usual": "edit_net"}
    assert (ceilings("shelved")["free"], ceilings("later")) == ("full", usual)


def test_a_ceiling_is_read_and_set_for_one_project(start):
    sched, client = start()
    for project_id in ("one", "two"):
        sched.register_project(sample_project_cfg(project_id))
    sched.register_worker({
        "schema_version": "1.0", "node_id": "node", "host_os": "linux", "reported_at": utc_now_iso(),
        "worker_capabilities": [levels.PERMISSION_CAPABILITY],
        "executors": [{**mock_executor("coder"), "permission_gaps": {**NO_GAPS, "edit": ["network"]}}],
    })
    path = "/api/live/agents/coder/permission"

    def snapshot(**query):
        (worker,) = client.get("/api/live/snapshot", params=query).json()["workers"]
        return worker.get("ceiling")

    answer = client.put(path, params={"project_id": "one"}, json={"ceiling": "full", "confirm": True})
    assert answer.json() == {
        "ceiling": "full", "gaps": {**NO_GAPS, "edit": ["network"]}, "accepted": {}, "worker_outdated": False,
    }
    assert client.get(path, params={"project_id": "one"}).json() == answer.json()
    assert client.get(path, params={"project_id": "two"}).json()["ceiling"] == "edit_net"
    assert [snapshot(project_id=name) for name in ("one", "two", "none")] == ["full", "edit_net", None]

    # What was accepted is about the machine, whichever project it was said in.
    client.put(path, params={"project_id": "two"}, json={"accept": "edit"})
    assert client.get(path, params={"project_id": "one"}).json()["accepted"] == {"edit": ["network"]}
    client.put(path, params={"project_id": "one"}, json={"withdraw": "edit"})
    assert client.get(path, params={"project_id": "two"}).json() == {**answer.json(), "ceiling": "edit_net"}

    for query, status, zh in (({}, 400, "请说明是哪个项目"), ({"project_id": "none"}, 404, "没有项目 'none'")):
        for body in (None, {"ceiling": "edit"}, {"accept": "edit"}):
            refused = client.request(
                "PUT" if body else "GET", path, params=query, json=body, headers={"X-BSwat-Lang": "zh"},
            )
            assert (refused.status_code, zh in refused.json()["detail"]) == (status, True), refused.text
    sched.register_project(sample_project_cfg("none"))
    assert client.get(path, params={"project_id": "none"}).json()["ceiling"] == "edit_net"


def test_a_deleted_project_leaves_no_ceiling(start):
    sched, client = start()
    sched.register_project(sample_project_cfg("gone"))
    sched.set_agent_permission("coder", "gone", ceiling="full", confirm=True)
    sched.set_project_archived(project_id="gone", archived=True)
    sched.delete_project("gone")
    assert sched.storage.query_all("SELECT * FROM agent_project_permissions") == []
    assert client.get("/api/live/agents/coder/permission", params={"project_id": "gone"}).status_code == 404
