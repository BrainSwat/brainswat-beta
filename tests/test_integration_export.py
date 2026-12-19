"""Export the Broker integration ref through the Studio endpoint using real repositories."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_project_import import anyio_backend, git, place_shop, record_node_source, server  # noqa: F401


EXPORT_URL = "/api/live/projects/shop/integration/export"
EXPORT_REF = "refs/heads/agent/integration"
MAIN_REF = "refs/heads/main"


def commit_tree(repo, parent, message):
    return git(repo, "-c", "user.name=t", "-c", "user.email=t@example.test",
               "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", message)


@pytest.fixture
async def imported_project(server):
    app, client, source, head = server
    git(source, "checkout", "-b", "main")
    created = await client.post("/api/live/projects", json={
        "project_id": "shop", "source": "path", "path": str(source), "branch": "main",
    })
    assert created.status_code == 200
    assert created.json()["project"]["integration_commit"] == head
    sched = app.state.scheduler
    bare = sched.config.bare_repos_dir / "shop.git"
    new_commit = commit_tree(bare, head, "Broker result")
    sched.fast_forward_integration("shop", new_commit, "operator")
    return sched, client, source, head, new_commit


@pytest.mark.parametrize("binding", ["broker-local", "dev-laptop", None])
@pytest.mark.anyio
async def test_export_creates_branch_then_fast_forwards_and_is_idempotent(server, imported_project, binding):
    app, _, _, _ = server
    sched, client, source, head, new_commit = imported_project
    app.state.embedded_worker = SimpleNamespace(config=SimpleNamespace(node_id="dev-laptop"))
    await place_shop(client, str(source), [] if binding is None else [binding])
    subscriber = sched.subscribe_events()
    before = sched.list_events_since(project_id="shop")[-1]["seq"]

    first = await client.post(EXPORT_URL, json={"branch": "main"})
    assert first.status_code == 200, first.text
    assert first.json() == {"branch": "agent/integration", "old_commit": None,
                            "new_commit": new_commit, "source_path": str(source.resolve())}
    bare = sched.config.bare_repos_dir / "shop.git"
    newer_commit = commit_tree(bare, new_commit, "Next Broker result")
    # Advance the authoritative Git ref without a database write to verify that export reads Git.
    git(bare, "update-ref", EXPORT_REF, newer_commit)
    advanced = await client.post(EXPORT_URL)
    assert advanced.status_code == 200, advanced.text
    assert advanced.json() == {**first.json(), "old_commit": new_commit, "new_commit": newer_commit}

    repeated = await client.post(EXPORT_URL)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json() == {**advanced.json(), "old_commit": newer_commit}
    assert git(source, "rev-parse", EXPORT_REF) == newer_commit
    assert git(source, "rev-parse", MAIN_REF) == head
    assert git(source, "symbolic-ref", "HEAD") == MAIN_REF
    assert git(source, "status", "--porcelain") == ""
    events = sched.list_events_since(project_id="shop", after_seq=before)
    assert [(event["event_type"], event["severity"], event["payload"]) for event in events] == [
        ("integration.synced", "INFO", {**first.json(), "direction": "export"}),
        ("integration.synced", "INFO", {**advanced.json(), "direction": "export"}),
    ]
    assert [subscriber.get_nowait(), subscriber.get_nowait()] == events
    assert sched.scan_events(project_id="shop", after_seq=before) == ([], events[-1]["seq"])


@pytest.mark.anyio
async def test_export_refuses_non_fast_forward(imported_project):
    sched, client, source, head, _ = imported_project
    await place_shop(client, str(source), ["broker-local"])
    local_commit = commit_tree(source, head, "Local result")
    git(source, "update-ref", EXPORT_REF, local_commit)

    response = await client.post(EXPORT_URL)
    assert response.status_code == 409, response.text
    assert "not a fast-forward" in response.json()["detail"]
    assert "has its own commits" in response.json()["detail"]
    assert git(source, "rev-parse", EXPORT_REF) == local_commit
    assert git(source, "rev-parse", MAIN_REF) == head
    assert all(e["payload"].get("direction") != "export" for e in sched.list_events_since(project_id="shop"))


@pytest.mark.parametrize("linked_worktree", [False, True])
@pytest.mark.anyio
async def test_export_refuses_checked_out_branch(imported_project, linked_worktree):
    _, client, source, head, _ = imported_project
    await place_shop(client, str(source), ["broker-local"])
    git(source, "branch", "agent/integration")
    git(source, "config", "receive.denyCurrentBranch", "updateInstead")
    if linked_worktree:
        git(source, "worktree", "add", str(source.parent / "linked"), "agent/integration")
    else:
        git(source, "checkout", "agent/integration")

    response = await client.post(EXPORT_URL)
    assert response.status_code == 409, response.text
    assert "Check out another branch" in response.json()["detail"]
    assert git(source, "rev-parse", EXPORT_REF) == head
    assert git(source, "rev-parse", MAIN_REF) == head


@pytest.mark.anyio
async def test_export_refuses_symbolic_ref_pointing_to_main(imported_project):
    _, client, source, head, _ = imported_project
    await place_shop(client, str(source), ["broker-local"])
    git(source, "checkout", "-b", "other")
    git(source, "symbolic-ref", EXPORT_REF, MAIN_REF)

    response = await client.post(EXPORT_URL)
    assert response.status_code == 409, response.text
    assert "symbolic ref" in response.json()["detail"]
    assert git(source, "rev-parse", MAIN_REF) == head
    assert git(source, "symbolic-ref", EXPORT_REF) == MAIN_REF


@pytest.mark.parametrize("exists", [False, True])
@pytest.mark.anyio
async def test_export_refuses_invalid_source_path(imported_project, exists):
    _, client, source, _, _ = imported_project
    await place_shop(client, str(source), ["broker-local"])
    # The recorded source directory is gone, or is no repository any more (the card's path plays no part).
    source.rename(source.parent / "moved")
    if exists:
        source.mkdir()

    response = await client.post(EXPORT_URL)
    assert response.status_code == 409, response.text
    assert "not an existing Git repository" in response.json()["detail"]


@pytest.mark.anyio
async def test_export_gives_remote_project_a_fetch_command(imported_project):
    sched, client, source, head, _ = imported_project
    await place_shop(client, str(source))
    record_node_source(sched)

    response = await client.post(EXPORT_URL)
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "run:" in detail
    assert "/git/shop.git" in detail
    assert f"{EXPORT_REF}:{EXPORT_REF}" in detail
    assert " fetch " in detail
    # Local mode (the test server's) carries the loopback token rather than a placeholder (B44).
    assert "<operator token>" not in detail
    assert git(source, "for-each-ref", EXPORT_REF) == ""
    assert git(source, "rev-parse", MAIN_REF) == head
