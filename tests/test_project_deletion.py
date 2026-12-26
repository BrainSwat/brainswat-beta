"""Deleting a project (operator only): the preview, the refusals, what is removed, and the ID that is never reused."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from helpers import make_report, sample_project_cfg, sample_task

from ma_broker.scheduler import StateConflictError
from ma_broker.scheduling import project_deletion
from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app

DOOMED = "doomed-prj"
KEEPER = "keeper-prj"
BRAIN = "planner"
WORKER = "local-mock-1"
# Columns that tie a row to a project, directly or through one of its runs, tasks or conversations.
OWNER_COLUMNS = ("project_id", "run_id", "task_id", "conversation_id")


def fill(sched, pid: str) -> dict[str, list[str]]:
    """Give the project a row in every table that can hold one, and finish its run so it can be archived."""
    run_id = sched.create_or_update_run(project_id=pid, goal="g")["run_id"]
    tasks = [sample_task(project_id=pid, run_id=run_id, task_id=f"{pid}-t{n}", title=f"Task {n}") for n in (1, 2)]
    tasks[1]["depends_on"] = [tasks[0]["task_id"]]
    sched.submit_task_dag(project_id=pid, run_id=run_id, tasks=tasks)
    (claim,) = sched.claim_tasks(node_id="n1", executor_ids=[WORKER], max_items=1)
    sched.heartbeat_task(task_id=claim["task_spec"]["task_id"], lease_id=claim["lease_id"], message="working")
    sched.submit_report(make_report(claim, idempotency_key=f"{pid}-report"))
    sched.cancel_run(project_id=pid, run_id=run_id)
    conversation_id = sched.create_conversation(project_id=pid, brain_id=BRAIN, title="talk")["conversation_id"]
    sched.post_conversation_message(conversation_id, "hello")
    sched.set_topology_policy(pid, {"agent_access": {}})
    task_id, diag_id, now = tasks[0]["task_id"], f"diag-{pid}", "2026-12-16T00:00:00Z"
    with sched.storage.transaction() as conn:
        conn.execute(
            'INSERT INTO project_node_sources (project_id, node_id, path, is_git, "commit", imported_at)'
            " VALUES (?, 'n1', '/src', 1, 'abc', ?)", (pid, now),
        )
        conn.execute(
            "INSERT INTO project_sources (project_id, kind, recorded_at) VALUES (?, 'node_dir', ?)", (pid, now),
        )
        conn.execute(
            "INSERT INTO project_source_items (source_id, project_id, folder, folder_key, position, kind, path,"
            " taken_commit, recorded_at) VALUES (?, ?, 'docs', 'docs', 0, 'folder', '/docs', 'abc', ?)",
            (f"src-{pid}", pid, now),
        )
        conn.execute(
            "INSERT INTO project_deliveries (delivery_id, project_id, integration_commit, status, created_at,"
            " updated_at, finished_at) VALUES (?, ?, 'abc', 'DELIVERED', ?, ?, ?)", (f"dl-{pid}", pid, now, now, now),
        )
        conn.execute(
            "INSERT INTO project_delivery_items (delivery_id, source_id, project_id, state) VALUES (?, ?, ?, 'DONE')",
            (f"dl-{pid}", f"src-{pid}", pid),
        )
        conn.execute(
            'INSERT INTO run_pull_requests (run_id, project_id, status, "commit", head_branch, base_branch,'
            " requested_by, created_at, updated_at) VALUES (?, ?, 'OPENED', 'abc', 'h', 'main', 'operator', ?, ?)",
            (run_id, pid, now, now),
        )
        conn.execute(
            "INSERT INTO message_files (file_id, project_id, message_id, conversation_id, name, kind, media_type, size, sha256,"
            " created_at) VALUES (?, ?, 'sent', ?, 'a', 'file', 'x', 1, 'x', ?)", (f"file-{pid}", pid, conversation_id, now),
        )
        conn.execute(
            "INSERT INTO brain_turn_usage (diag_id, brain_id, run_id, conversation_id, usage_json, finished_at)"
            " VALUES (?, ?, ?, ?, '{}', ?)",
            (f"turn-{pid}", BRAIN, run_id, conversation_id, now),
        )
        conn.execute(
            "INSERT INTO milestone_reports (run_id, brain_id, title, summary_md, created_at) VALUES (?, ?, 't', 's', ?)",
            (run_id, BRAIN, now),
        )
        conn.execute(
            "INSERT INTO artifacts (artifact_id, project_id, task_id, attempt_no, kind, filename, storage_path,"
            " size_bytes, sha256, created_at) VALUES (?, ?, ?, 1, 'log', 'a.log', 'x', 1, 'h', ?)",
            (f"art-{pid}", pid, task_id, now),
        )
        conn.execute(
            "INSERT INTO merge_checks (check_id, project_id, run_id, task_id, attempt_no, status, task_branch, created_at)"
            " VALUES (?, ?, ?, ?, 1, 'PASSED', 'b', ?)", (f"mc-{pid}", pid, run_id, task_id, now),
        )
        conn.execute(
            "INSERT INTO run_checks (check_id, project_id, run_id, status, diag_id, commit_sha, created_at)"
            " VALUES (?, ?, ?, 'PASSED', ?, 'abc', ?)", (f"rc-{pid}", pid, run_id, diag_id, now),
        )
        conn.execute(
            "INSERT INTO baseline_syncs (sync_id, project_id, kind, label, baseline_commit, pin_branch, status, created_at)"
            " VALUES (?, ?, 'local_git', 'main', 'abc', 'agent/x/_sync/abc', 'MERGED', ?)", (f"bs-{pid}", pid, now),
        )
        conn.execute(
            "INSERT INTO task_undos (undo_id, project_id, task_id, attempt_no, action, status, target_commit, created_at)"
            " VALUES (?, ?, 'x', 1, 'UNDO', 'DONE', 'abc', ?)", (f"undo-{pid}", pid, now),
        )
        conn.execute(
            "INSERT INTO node_diagnostics (diag_id, node_id, kind, status, payload_json, created_at)"
            " VALUES (?, 'n1', 'run_check', 'PASSED', '{}', ?)", (diag_id, now),
        )
        conn.execute(
            "INSERT INTO node_diagnostics (diag_id, node_id, kind, status, payload_json, created_at)"
            " VALUES (?, 'n1', 'import_push', 'PASSED', ?, ?)", (f"imp-{pid}", json.dumps({"project_id": pid}), now),
        )
        conn.execute(  # F70
            "INSERT INTO env_locks (hold_id, env_id, mode, state, task_id, lease_id, agent_id, node_id, requested_at, expires_at)"
            " VALUES (?, 'env-1', 'shared', 'HELD', ?, 'l', 'a', 'n1', 0, 0)", (f"hold-{pid}", task_id),
        )
        conn.execute(  # words waiting for the agent at work
            "INSERT INTO task_notes (note_id, task_id, text, created_at) VALUES (?, ?, 'x', ?)", (f"note-{pid}", task_id, now),
        )
    rule_id = sched.create_timer_rule(  # F49
        project_id=pid, name="nightly", schedule={"kind": "hours", "every": 1}, goal="g",
    )["rule_id"]
    with sched.storage.transaction() as conn:
        conn.execute(
            "INSERT INTO timer_rule_fires (fire_id, rule_id, project_id, slot, trigger, fired_at, outcome, run_id)"
            " VALUES (?, ?, ?, 'manual:x', 'manual', ?, 'started', ?)", (f"fire-{pid}", rule_id, pid, now, run_id),
        )
    for name in (f"repos/{pid}.git", f"clones/{pid}", f"artifacts/{pid}", f"artifacts/land-main/{pid}", f"logs/{pid}",
                 f"attachments/{pid}"):
        (sched.config.data_dir / name).mkdir(parents=True, exist_ok=True)
    sched.add_memory_note(scope="project", project_id=pid, text=f"a lesson of {pid}")  # F76
    moved = sched.add_memory_note(scope="service", text=f"a preference, now of {pid}")["note_id"]
    sched.move_memory_note(moved, scope="project", project_id=pid)  # F89: kept for an undo, with both places
    sched.set_agent_permission(WORKER, pid, ceiling="edit")  # F80
    sched.add_skill(pid, {"SKILL.md": b"---\nname: x\ndescription: y\n---\n"}, {"kind": "folder", "path": "/x"}, [WORKER])  # F90
    return {"run_id": [run_id], "task_id": [t["task_id"] for t in tasks], "conversation_id": [conversation_id]}


def tables(storage) -> dict[str, list[str]]:
    names = [r["name"] for r in storage.query_all(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )]
    return {name: [c["name"] for c in storage.query_all(f"PRAGMA table_info({name})")] for name in names}


def owned_rows(storage, pid: str, ids: dict[str, list[str]]) -> dict[str, int]:
    """Rows per table that belong to the project, for every table with an owner column (read from the schema)."""
    wanted = {"project_id": [pid], **ids}
    counts = {}
    for table, columns in tables(storage).items():
        clauses, params = [], []
        for column in OWNER_COLUMNS:
            if column in columns:
                clauses.append(f"{column} IN ({', '.join('?' for _ in wanted[column])})")
                params += wanted[column]
        if clauses:
            counts[table] = storage.query_one(f"SELECT COUNT(*) AS n FROM {table} WHERE {' OR '.join(clauses)}", tuple(params))["n"]
    return counts


def cells_naming(storage, needle: str) -> list[tuple[str, str]]:
    """Every (table, column) holding the text, in any row: catches IDs kept inside JSON or under another name."""
    found = []
    for table, columns in tables(storage).items():
        for row in storage.query_all(f"SELECT * FROM {table}"):
            if table == "events" and row["project_id"] == "_global":
                continue  # the Broker's own log of global actions (Brain created, project deleted) names projects
            found += [(table, column) for column in columns if isinstance(row[column], str) and needle in row[column]]
    return found


@pytest.fixture
def broker(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "b"), auto_seed_project=False)
    sched = app.state.scheduler
    for pid in (DOOMED, KEEPER):
        sched.register_project(sample_project_cfg(pid))
    sched.create_brain(BRAIN, "Planner", [DOOMED, KEEPER])
    # A Brain no canvas agent stands for: the canvas publish never touches its list, only the delete does.
    sched.create_brain("loner", "Loner", [DOOMED])
    ids = {pid: fill(sched, pid) for pid in (DOOMED, KEEPER)}
    # The watchdog would reclaim the Env locks `fill` wrote (their task leases have ended) at some point of the test.
    sched.reap_env_locks = lambda: 0
    entity = {"id": f"dir-{DOOMED}", "kind": "project", "name": "Doomed", "project_id": DOOMED, "path": ""}
    other = {"id": f"dir-{KEEPER}", "kind": "project", "name": "Keeper", "project_id": KEEPER, "path": ""}
    agent = {"id": WORKER, "kind": "agent", "name": "Mock", "brain_id": BRAIN, "role": "brain",
             "provider": {"type": "mock"}, "connector": {"type": "local"}}
    app.state.studio_store.replace_state({
        "active_canvas_id": "c1",
        "inventory": {"agents": [agent], "projects": [entity, other], "envs": []},
        "canvases": [{
            "id": "c1", "name": "Main",
            "cards": [{"entity_id": entity["id"], "kind": "project"}, {"entity_id": other["id"], "kind": "project"},
                      {"entity_id": WORKER, "kind": "agent"}],
            "edges": [{"id": "e1", "source": WORKER, "target": entity["id"], "permission": "worktree-rw"},
                      {"id": "e2", "source": WORKER, "target": other["id"], "permission": "worktree-rw"}],
        }],
    })
    try:
        with TestClient(app) as client:
            yield sched, client, app, ids
    finally:
        app.state.storage.close()


def archive(sched, pid: str = DOOMED) -> None:
    sched.set_project_archived(project_id=pid, archived=True)


def delete(client, pid: str = DOOMED):
    return client.post(f"/api/live/projects/{pid}/delete", json={"project_id": pid})


def test_a_project_that_is_not_archived_is_refused(broker):
    sched, client, _app, _ids = broker
    refused = delete(client)
    assert refused.status_code == 409
    assert [b["code"] for b in refused.json()["detail"]["blockers"]] == ["not_archived"]
    assert sched.get_project(DOOMED) and sched.deleted_project(DOOMED) is None


def test_an_unfinished_run_or_running_check_is_refused_and_named(broker):
    sched, client, _app, ids = broker
    archive(sched)
    run_id = ids[DOOMED]["run_id"][0]
    # Archiving refuses an open run, so one can only appear behind it: the delete checks again in its transaction.
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE runs SET status = 'ACTIVE' WHERE run_id = ?", (run_id,))
        conn.execute("UPDATE run_checks SET status = 'RUNNING' WHERE project_id = ?", (DOOMED,))
    detail = delete(client).json()["detail"]
    assert {b["code"]: b.get("runs") or b.get("count") for b in detail["blockers"]} == {
        "unfinished_runs": [run_id], "checks_running": 1,
    }
    assert run_id in detail["message"] and sched.get_project(DOOMED)
    assert (sched.config.bare_repos_dir / f"{DOOMED}.git").is_dir()


def test_the_body_must_repeat_the_project_id(broker):
    sched, client, _app, _ids = broker
    archive(sched)
    assert client.post(f"/api/live/projects/{DOOMED}/delete", json={"project_id": KEEPER}).status_code == 400
    assert client.post(f"/api/live/projects/{DOOMED}/delete", json={}).status_code == 400
    assert sched.get_project(DOOMED)


def test_the_preview_counts_what_the_delete_then_removes(broker):
    sched, client, _app, _ids = broker
    before = client.get(f"/api/live/projects/{DOOMED}/deletion").json()
    assert before["can_delete"] is False and [b["code"] for b in before["blockers"]] == ["not_archived"]
    archive(sched)
    preview = client.get(f"/api/live/projects/{DOOMED}/deletion").json()
    assert preview["can_delete"] is True and preview["blockers"] == []
    assert preview["counts"] == {"runs": 1, "tasks": 2, "conversations": 1, "messages": 1}
    assert preview["canvases"] == [{"id": "c1", "name": "Main"}]
    assert preview["brains"] == [{"brain_id": "loner", "name": "Loner"}, {"brain_id": BRAIN, "name": "Planner"}]
    assert preview["repository"]["exists"] is True and preview["repository"]["path"].endswith(f"{DOOMED}.git")
    assert preview["worker_files_kept"] is True
    assert sched.get_project(DOOMED), "a preview changes nothing"
    result = delete(client).json()
    assert result["removed"] == preview["counts"] and result["canvases"] == preview["canvases"]


def test_delete_leaves_no_row_of_the_project_in_any_table(broker):
    sched, client, _app, ids = broker
    storage = sched.storage
    before = owned_rows(storage, DOOMED, ids[DOOMED])
    # A table added later with an owner column must get a row in `fill`, or this test would pass without checking it.
    assert [table for table, count in before.items() if not count] == ["deleted_projects"]
    assert cells_naming(storage, DOOMED), "the scan below finds the project before the delete"
    archive(sched)
    assert delete(client).status_code == 200
    assert {table: count for table, count in owned_rows(storage, DOOMED, ids[DOOMED]).items() if count} == {
        "deleted_projects": 1,
    }
    assert sorted(set(cells_naming(storage, DOOMED))) == [("deleted_projects", "project_id")]
    assert storage.query_all("SELECT status FROM leases l WHERE NOT EXISTS (SELECT 1 FROM tasks t WHERE t.task_id = l.task_id)") == []


def test_delete_leaves_other_projects_alone(broker):
    sched, client, _app, ids = broker
    storage = sched.storage
    before = owned_rows(storage, KEEPER, ids[KEEPER])
    nodes = storage.query_all("SELECT * FROM worker_nodes")
    # The report key of another project's task whose ID starts like a doomed task's ID.
    neighbour = f"{ids[DOOMED]['task_id'][0]}-alpha-a1-lease-x"
    with storage.transaction() as conn:
        conn.execute("INSERT INTO idempotency_keys VALUES (?, 'report', '{}', '2026-12-16T00:00:00Z')", (neighbour,))
    archive(sched)
    assert delete(client).status_code == 200
    assert storage.query_one("SELECT 1 FROM idempotency_keys WHERE idempotency_key = ?", (neighbour,))
    assert owned_rows(storage, KEEPER, ids[KEEPER]) == before
    assert storage.query_all("SELECT * FROM worker_nodes") == nodes
    assert all((sched.config.data_dir / name).is_dir() for name in (f"repos/{KEEPER}.git", f"clones/{KEEPER}", f"artifacts/{KEEPER}"))


def test_delete_removes_the_projects_directories_and_keeps_its_event_log(broker):
    sched, client, _app, _ids = broker
    data = sched.config.data_dir
    archive(sched)
    assert delete(client).json()["leftovers"] == []
    for name in (f"repos/{DOOMED}.git", f"clones/{DOOMED}", f"artifacts/{DOOMED}", f"artifacts/land-main/{DOOMED}",
                 f"attachments/{DOOMED}"):
        assert not (data / name).exists(), name
    assert (data / "logs" / DOOMED).is_dir()
    (event,) = [e for e in sched.list_events_since(project_id="_global") if e["event_type"] == "project.deleted"]
    assert event["payload"]["project_id"] == DOOMED and event["payload"]["counts"]["tasks"] == 2
    logged = "".join(path.read_text(encoding="utf-8") for path in (data / "logs" / "_global").rglob("*.jsonl"))
    assert '"project.deleted"' in logged


def test_a_directory_that_cannot_be_removed_is_reported_and_the_project_is_still_gone(broker, monkeypatch):
    sched, client, _app, _ids = broker
    archive(sched)
    monkeypatch.setattr(project_deletion, "_remove_tree", lambda path: "PermissionError: in use")
    result = delete(client).json()
    repository = str(sched.config.bare_repos_dir / f"{DOOMED}.git")
    assert {"kind": "repository", "path": repository, "error": "PermissionError: in use"} in result["leftovers"]
    assert result["deleted"] is True and sched.get_project(DOOMED) is None


def test_a_deleted_project_id_is_never_given_to_another_project(broker):
    sched, client, _app, _ids = broker
    archive(sched)
    assert delete(client).status_code == 200
    with pytest.raises(StateConflictError, match="cannot be used again"):
        sched.register_project(sample_project_cfg(DOOMED))
    assert not (sched.config.bare_repos_dir / f"{DOOMED}.git").exists(), "a refused registration creates no repository"
    created = client.post("/api/live/projects", json={"project_id": DOOMED, "name": "Again", "source": "push"})
    assert created.status_code == 409 and created.json()["detail"]["code"] == "project_id_deleted"
    assert sched.get_project(DOOMED) is None
    assert delete(client).status_code == 404


def test_delete_cleans_the_studio_state_and_the_brain_project_lists(broker):
    sched, client, app, _ids = broker
    archive(sched)
    revision = app.state.studio_store.get_revision()
    assert delete(client).json()["canvas_revision"] > revision
    state = app.state.studio_store.get_state()
    assert [p["project_id"] for p in state["inventory"]["projects"]] == [KEEPER]
    (canvas,) = state["canvases"]
    assert [card["entity_id"] for card in canvas["cards"]] == [f"dir-{KEEPER}", WORKER]
    assert [edge["id"] for edge in canvas["edges"]] == ["e2"]
    assert state["project_canvas"] == {KEEPER: "c1"}
    brains = {row["brain_id"]: json.loads(row["project_ids_json"]) for row in sched.storage.query_all("SELECT * FROM brains")}
    assert brains == {BRAIN: [KEEPER], "loner": []}
    assert DOOMED not in [p["project_id"] for p in client.get("/api/live/snapshot").json()["project_index"]]
    assert sched.get_topology_policy(KEEPER).get("revoked") is not True


def test_the_example_project_is_not_seeded_again_after_it_was_deleted(tmp_path):
    cfg = BrokerConfig(data_dir=tmp_path / "b")
    app = create_unified_app(cfg, auto_seed_project=True)
    (seeded,) = [p["project_id"] for p in app.state.scheduler.list_projects()]
    archive(app.state.scheduler, seeded)
    app.state.scheduler.delete_project(seeded)
    app.state.storage.close()
    again = create_unified_app(cfg, auto_seed_project=True)  # used to raise: the seed's ID is used up
    try:
        assert again.state.scheduler.list_projects(include_archived=True) == []
    finally:
        again.state.storage.close()


def test_no_brain_tool_or_brain_route_deletes_a_project(broker):
    _sched, _client, app, _ids = broker
    tools = [tool.name for tool in asyncio.run(create_mcp_server(BrokerBrainClient()).list_tools())]
    assert tools and not [name for name in tools if "delet" in name or "remove_project" in name]
    deleting = [route.path for route in app.routes if "delet" in getattr(route, "path", "")]
    assert sorted(deleting) == [
        "/api/live/projects/{project_id}/delete", "/api/live/projects/{project_id}/deletion",
        "/api/live/tasks/{task_id}/exploration-branch/delete",  # F69: also operator only, one task branch
    ]
