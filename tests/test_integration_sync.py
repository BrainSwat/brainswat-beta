"""Operator fast-forwards against real Git refs and the Broker database."""

from __future__ import annotations

import sqlite3
import subprocess

import pytest
from fastapi.testclient import TestClient

from helpers import sample_project_cfg
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app


SYNC_URL = "/api/live/projects/demo/integration/fast-forward"
INTEGRATION_REF = "refs/heads/custom/integration"


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def broker(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker")
    app = create_unified_app(config, auto_seed_project=False)
    sched = app.state.scheduler
    project = sample_project_cfg()
    project["git"]["integration_branch"] = INTEGRATION_REF
    sched.register_project(project)
    bare = config.bare_repos_dir / "demo.git"
    checkout = tmp_path / "operator"
    git(tmp_path, "clone", str(bare), str(checkout))
    old_commit = git(checkout, "rev-parse", "HEAD")
    git(checkout, "-c", "user.name=Operator", "-c", "user.email=operator@example.test",
        "commit", "--allow-empty", "-m", "Operator fix")
    new_commit = git(checkout, "rev-parse", "HEAD")
    git(checkout, "push", "origin", "HEAD:refs/heads/ops/main-sync")
    try:
        yield app, sched, bare, old_commit, new_commit
    finally:
        app.state.storage.close()


def test_operator_fast_forward_updates_ref_db_and_event(broker):
    app, sched, bare, old_commit, new_commit = broker
    subscriber = sched.subscribe_events()
    with TestClient(app) as client:
        result = client.post(SYNC_URL, json={"commit": new_commit})
        assert result.status_code == 200, result.text
        assert result.json() == {"project_id": "demo", "old_commit": old_commit, "integration_commit": new_commit}
        assert client.post(SYNC_URL, json={"commit": new_commit}).status_code == 200
    assert git(bare, "rev-parse", INTEGRATION_REF) == new_commit
    assert git(bare, "rev-parse", "refs/heads/main") == old_commit
    assert sched.get_project("demo")["integration_commit"] == new_commit
    event, = sched.list_events_since(project_id="demo")
    assert event["event_type"] == "integration.synced"
    assert event["payload"] == {"old_commit": old_commit, "new_commit": new_commit}
    assert event["actor"] == {"kind": "human", "id": "operator"}
    assert subscriber.get_nowait() == event
    assert sched.scan_events(project_id="demo", after_seq=0) == ([], event["seq"])


def test_operator_fast_forward_refuses_unknown_and_divergent_commits(broker):
    app, sched, bare, old_commit, new_commit = broker
    unrelated = git(
        bare, "-c", "user.name=Operator", "-c", "user.email=operator@example.test",
        "commit-tree", f"{old_commit}^{{tree}}", "-m", "Unrelated root",
    )
    with TestClient(app) as client:
        assert client.post(SYNC_URL, json={"commit": "0" * len(new_commit)}).status_code == 400
        assert client.post(SYNC_URL, json={"commit": unrelated}).status_code == 409
    assert git(bare, "rev-parse", INTEGRATION_REF) == old_commit
    assert sched.get_project("demo")["integration_commit"] == old_commit
    assert sched.list_events_since(project_id="demo") == []


def test_fast_forward_restores_ref_when_sql_write_fails(broker):
    app, sched, bare, old_commit, new_commit = broker
    with app.state.storage.transaction() as conn:
        conn.execute("""
            CREATE TRIGGER reject_sync BEFORE INSERT ON events
            WHEN NEW.event_type = 'integration.synced'
            BEGIN SELECT RAISE(ABORT, 'event insert failed'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="event insert failed"):
        sched.fast_forward_integration("demo", new_commit, actor_id="operator")
    assert git(bare, "rev-parse", INTEGRATION_REF) == old_commit
    assert sched.get_project("demo")["integration_commit"] == old_commit
    assert sched.list_events_since(project_id="demo") == []


@pytest.mark.parametrize("branch", ["refs/heads/main", "master"])
def test_fast_forward_refuses_protected_targets_even_if_config_omits_them(broker, branch):
    app, sched, bare, old_commit, new_commit = broker
    project = sample_project_cfg()
    project["git"].update(integration_branch=branch, protected_branches=["release"])
    if branch == "master":
        git(bare, "update-ref", "refs/heads/master", old_commit)
    sched.register_project(project)
    with TestClient(app) as client:
        result = client.post(SYNC_URL, json={"commit": new_commit})
    assert result.status_code == 409, result.text
    assert git(bare, "rev-parse", f"refs/heads/{branch.removeprefix('refs/heads/')}") == old_commit
    assert sched.get_project("demo")["integration_commit"] == old_commit
