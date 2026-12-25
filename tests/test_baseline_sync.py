"""B136: the one "Sync" action brings the baseline's new changes into the integration branch, whatever the project's
recorded source: a repository or a plain folder on the Broker's machine, an upstream, a node. Diverged history is
merged (verified first when the project verifies task merges); a conflict changes nothing and can become a
CONFLICT_RESOLVE task the operator dispatches."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from helpers import NO_GAPS, make_report, passing_result, sample_project_cfg
from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_git.worktree_manager import WorktreeManager
from ma_worker import dir_import
from ma_worker.workspace_git import GitWorkspace
from test_delivery import commit_change, make_folder, scan
from test_project_import import git, record_node_source

pytestmark = pytest.mark.anyio
VERIFY = [{"name": "ok", "cmd": "true", "required": True}]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            yield app, client, app.state.scheduler
    finally:
        app.state.storage.close()


def commit_file(repo, name, text, message=None, branch=None):
    if branch:
        git(repo, "checkout", "-q", branch)
    path = Path(repo) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", message or name)
    return git(repo, "rev-parse", "HEAD")


def make_repo(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    git(path, "checkout", "-q", "-b", "main")
    commit_file(path, "app.py", "print('hi')\n", "start")
    commit_file(path, "shared.txt", "one\n", "shared")
    return path


async def local_project(client, repo, project_id="shop"):
    created = await client.post("/api/live/projects", json={"project_id": project_id, "source": "path", "path": str(repo)})
    assert created.status_code == 200, created.text
    return created.json()


def bare_git(sched, project_id, *args):
    return git(sched.config.bare_repos_dir / f"{project_id}.git", *args)


async def plan(client, project_id="shop"):
    response = await client.get(f"/api/live/projects/{project_id}/sync")
    assert response.status_code == 200, response.text
    return response.json()


async def sync(client, project_id="shop"):
    response = await client.post(f"/api/live/projects/{project_id}/sync")
    assert response.status_code == 200, response.text
    return response.json()


async def wait_job(client, project_id="shop"):
    for _ in range(3000):
        job = (await client.get(f"/api/live/projects/{project_id}/upstream/job")).json()["job"]
        if job and job["status"] == "done":
            return job["result"]
        await asyncio.sleep(0.02)
    raise AssertionError("upstream job did not finish")


def register_node(sched, node_id, agents, capabilities=("verification.direct_exec",)):
    sched.register_worker({
        "schema_version": "1.0", "node_id": node_id, "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{"agent_id": agent, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
                       "capabilities": [], "max_concurrency": 5, "current_load": 0} for agent in agents],
        "worker_capabilities": list(capabilities),
    })


def parents(sched, project_id, commit):
    return bare_git(sched, project_id, "show", "-s", "--format=%P", commit).split()


# ---------------------------------------------------------------- the plan and its counts


async def test_sync_plan_and_counts_follow_the_recorded_source(broker, tmp_path):
    app, client, sched = broker
    # A repository on the Broker's machine: ↓ new commits of its main branch, ↑ integration commits main lacks.
    repo = make_repo(tmp_path / "repo")
    await local_project(client, repo)
    body = await plan(client)
    assert (body["kind"], body["available"], body["reason_code"], body["behind"], body["ahead"]) == (
        "local_git", False, "up_to_date", 0, 0)
    assert body["details"] == {"path": str(repo.resolve()), "branch": "main"}
    commit_file(repo, "a.txt", "a\n")
    commit_file(repo, "b.txt", "b\n")
    commit_change(sched, "shop", tmp_path, lambda work: (work / "task.txt").write_text("t\n", encoding="utf-8"))
    body = await plan(client)
    assert (body["available"], body["behind"], body["ahead"]) == (True, 2, 1)

    # An upstream: compared with what the upstream has now, fetched when the plan is read.
    upstream = make_repo(tmp_path / "up-work")
    up_bare = tmp_path / "up.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(upstream), str(up_bare)], check=True)
    created = await client.post("/api/live/projects", json={"project_id": "up", "source": "url", "url": str(up_bare)})
    assert created.status_code == 200, created.text
    await wait_job(client, "up")
    git(upstream, "push", "-q", str(up_bare), "main")  # nothing new yet
    assert (await plan(client, "up"))["reason_code"] == "up_to_date"
    commit_file(upstream, "c.txt", "c\n")
    git(upstream, "push", "-q", str(up_bare), "main")
    body = await plan(client, "up")
    assert (body["kind"], body["available"], body["behind"], body["ahead"]) == ("upstream", True, 1, 0)

    # A plain folder: "changed" from a snapshot compared with what it last held; never written.
    folder = make_folder(tmp_path / "files")
    assert (await client.post("/api/live/projects", json={"project_id": "files", "source": "path", "path": str(folder)})).status_code == 200
    body = await plan(client, "files")
    assert (body["kind"], body["available"], body["changed"], body["reason_code"]) == ("local_folder", False, False, "up_to_date")
    (folder / "notes.txt").write_text("edited\n", encoding="utf-8")
    before = scan(folder)
    body = await plan(client, "files")
    assert (body["available"], body["changed"], body["behind"]) == (True, True, None)
    assert scan(folder) == before
    assert bare_git(sched, "files", "for-each-ref", "refs/heads/agent/files/_sync/") == ""  # reading pins nothing

    # Pushed code: nowhere to sync from.
    assert (await client.post("/api/live/projects", json={"project_id": "pushed", "source": "push"})).status_code == 200
    body = await plan(client, "pushed")
    assert (body["kind"], body["available"], body["reason_code"]) == (None, False, "no_source")


async def test_a_node_source_is_synced_by_asking_the_node(broker):
    app, client, sched = broker
    from helpers import sample_project_cfg

    sched.register_project(sample_project_cfg("shop"))
    record_node_source(sched)
    body = await plan(client)
    assert (body["kind"], body["available"], body["behind"], body["reason_code"]) == ("node_git", True, None, "node")
    assert "not registered" in body["reason"]


# ---------------------------------------------------------------- one step from an upstream


async def test_upstream_sync_fetches_and_brings_the_commits_in_with_one_action(broker, tmp_path):
    app, client, sched = broker
    upstream = make_repo(tmp_path / "up-work")
    up_bare = tmp_path / "up.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(upstream), str(up_bare)], check=True)
    assert (await client.post("/api/live/projects", json={"project_id": "up", "source": "url", "url": str(up_bare)})).status_code == 200
    await wait_job(client, "up")
    new = commit_file(upstream, "c.txt", "c\n")
    git(upstream, "push", "-q", str(up_bare), "main")
    started = await sync(client, "up")
    assert started["kind"] == "upstream" and started["job"]
    result = await wait_job(client, "up")
    assert (result["outcome"], result["integration_commit"]) == ("fast_forward", new), result
    assert result["upstream"]["outcome"] == "synced"
    assert sched.get_project("up")["integration_commit"] == new
    assert bare_git(sched, "up", "rev-parse", "refs/heads/main") == new  # the Broker's copy of the upstream branch
    assert git(up_bare, "rev-parse", "refs/heads/main") == new  # the upstream itself is only read


# ---------------------------------------------------------------- diverged: merge


async def test_diverged_history_is_merged_and_said_to_be_unverified(broker, tmp_path):
    app, client, sched = broker
    repo = make_repo(tmp_path / "repo")
    await local_project(client, repo)
    task_head = commit_change(sched, "shop", tmp_path, lambda work: (work / "task.txt").write_text("t\n", encoding="utf-8"))
    baseline = commit_file(repo, "main.txt", "m\n")
    main_before = bare_git(sched, "shop", "for-each-ref", "refs/heads/main", "refs/heads/master")
    result = await sync(client)
    assert (result["kind"], result["outcome"], result["verified"]) == ("local_git", "merged", False), result
    merged = result["integration_commit"]
    assert parents(sched, "shop", merged) == [task_head, baseline]
    assert bare_git(sched, "shop", "rev-parse", "refs/heads/agent/integration") == merged
    assert sched.get_project("shop")["integration_commit"] == merged
    assert git(repo, "rev-parse", "main") == baseline  # the source repository is only read
    assert bare_git(sched, "shop", "for-each-ref", "refs/heads/main", "refs/heads/master") == main_before
    (event,) = [e for e in sched.list_events_since(project_id="shop", limit=500)
                if e["event_type"] == "integration.synced" and e["payload"].get("outcome") == "merged"]
    assert "not verified" in event["summary"]
    assert (await plan(client))["behind"] == 0


async def test_a_project_that_verifies_task_merges_verifies_a_sync_merge_first(broker, tmp_path):
    app, client, sched = broker
    repo = make_repo(tmp_path / "repo")
    await local_project(client, repo)
    sched.set_post_merge_verification("shop", {"commands": [{"name": "suite", "cmd": "true", "required": True}]})
    register_node(sched, "n1", [])  # an online Worker node to run the check, as a task merge needs
    old = commit_change(sched, "shop", tmp_path, lambda work: (work / "task.txt").write_text("t\n", encoding="utf-8"))
    commit_file(repo, "main.txt", "m\n")
    result = await sync(client)
    assert result["outcome"] == "verifying", result
    assert sched.get_project("shop")["integration_commit"] == old  # nothing moves before the verdict
    diag = sched.storage.query_one("SELECT * FROM node_diagnostics WHERE diag_id = ?", (result["diag_id"],))
    payload = sched.storage.loads(diag["payload_json"])
    assert (diag["kind"], diag["node_id"], payload["commands"]) == ("verify_merge", "n1", [{"name": "suite", "cmd": "true", "required": True}])
    candidate = payload["commit"]
    assert bare_git(sched, "shop", "rev-parse", f"refs/heads/{payload['branch']}") == candidate
    assert (await plan(client))["reason_code"] == "busy"

    sched.complete_sync_check(diag_id=result["diag_id"], result={"status": "FAILED", "checks": [
        {"name": "suite", "passed": False, "exit_code": 1, "detail": "boom"}]})
    assert sched.get_project("shop")["integration_commit"] == old
    assert sched.get_baseline_sync("shop", result["sync_id"])["status"] == "FAILED"

    again = await sync(client)
    sched.complete_sync_check(diag_id=again["diag_id"], result={"status": "PASSED", "checks": [
        {"name": "suite", "passed": True, "exit_code": 0}]})
    record = sched.get_baseline_sync("shop", again["sync_id"])
    assert (record["status"], record["verified"]) == ("MERGED", True)
    assert sched.get_project("shop")["integration_commit"] == bare_git(sched, "shop", "rev-parse", "refs/heads/agent/integration")
    assert parents(sched, "shop", sched.get_project("shop")["integration_commit"])[0] == old


# ---------------------------------------------------------------- a conflict


async def conflicted(client, sched, repo, tmp_path):
    await local_project(client, repo)
    commit_change(sched, "shop", tmp_path, lambda work: (work / "shared.txt").write_text("ours\n", encoding="utf-8"))
    commit_file(repo, "shared.txt", "theirs\n")
    commit_file(repo, "extra.txt", "extra\n")  # merges cleanly, but comes with the baseline
    return await sync(client)


async def test_a_conflict_changes_nothing_and_its_task_needs_verification_commands(broker, tmp_path):
    app, client, sched = broker
    repo = make_repo(tmp_path / "repo")
    old_main = git(repo, "rev-parse", "main")
    result = await conflicted(client, sched, repo, tmp_path)
    head = sched.get_project("shop")["integration_commit"]
    assert (result["outcome"], result["conflict_files"], result["integration_commit"]) == ("conflict", ["shared.txt"], head)
    assert bare_git(sched, "shop", "rev-parse", "refs/heads/agent/integration") == head
    assert git(repo, "status", "--porcelain") == "" and git(repo, "rev-parse", "main") != old_main
    assert sched.storage.query_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 0  # nothing dispatched by itself
    open_sync = (await plan(client))["open_sync"]
    assert (open_sync["status"], open_sync["conflict_files"]) == ("CONFLICT", ["shared.txt"])
    assert (await sync(client))["sync_id"] == result["sync_id"]  # syncing again keeps the one conflict
    assert sched.storage.query_one("SELECT COUNT(*) AS n FROM baseline_syncs")["n"] == 1
    refused = await client.post("/api/live/projects/shop/sync/conflict-task",
                                json={"sync_id": result["sync_id"], "target_agent": "local-mock-1"})
    assert refused.status_code == 400 and "verification" in refused.json()["detail"]
    assert sched.storage.query_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 0


async def test_a_confirmed_conflict_task_resolves_the_merge_and_brings_the_baseline_in(broker, tmp_path):
    app, client, sched = broker
    repo = make_repo(tmp_path / "repo")
    result = await conflicted(client, sched, repo, tmp_path)
    baseline = result["baseline_commit"]
    sched.set_default_verification_commands("shop", VERIFY)
    register_node(sched, "node-1", ["local-mock-1"])
    # Who may get it is the Broker's own dispatch check: read-only on the governing canvas is out.
    sched.set_topology_policy("shop", {"agent_access": {"local-mock-1": {"directory_permission": "read-only"}}})
    assert (await client.get("/api/live/projects/shop/sync-agents")).json()["agents"] == []
    sched.set_topology_policy("shop", {"agent_access": {"local-mock-1": {"directory_permission": "worktree-rw"}}})
    assert (await client.get("/api/live/projects/shop/sync-agents")).json()["agents"] == ["local-mock-1"]
    register_node(sched, "node-2", ["other-projects-agent"])  # on this computer, but not on the project's canvas
    assert (await client.get("/api/live/projects/shop/sync-agents")).json()["agents"] == ["local-mock-1"]
    dispatched = await client.post("/api/live/projects/shop/sync/conflict-task",
                                   json={"sync_id": result["sync_id"], "target_agent": "local-mock-1"})
    assert dispatched.status_code == 200, dispatched.text
    spec = dispatched.json()["task"]
    assert (spec["task_type"], spec["target_agent"], spec["verification"]["commands"]) == ("CONFLICT_RESOLVE", "local-mock-1", VERIFY)
    assert set(spec["scope"]["paths"]) == {"shared.txt", "extra.txt"}
    assert baseline in spec["objective"]["summary"] and "shared.txt" in spec["objective"]["summary"]
    assert sched.get_run(dispatched.json()["run_id"])["title"].startswith("Merge main of ")

    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
    update = claim["task_context"]["merge_base_update"]
    assert update == {"from_branch": f"agent/shop/_sync/{baseline[:12]}", "from_commit": baseline}
    # The Worker's own continuation path starts the merge in the task's worktree and leaves the conflict to resolve.
    manager = WorktreeManager(tmp_path / "repos", tmp_path / "worktrees")
    path, branch = manager.prepare_worktree(
        project_id="shop", remote_url=str(sched.config.bare_repos_dir / "shop.git"), task_id=spec["task_id"],
        attempt_no=1, agent_id="local-mock-1", base_commit=claim["task_spec"]["base_commit"],
    )
    merged, conflicts = GitWorkspace._merge_previous_attempt(path, update, None)
    assert (merged, conflicts) == (baseline, ("shared.txt",))
    (path / "shared.txt").write_text("ours\ntheirs\n", encoding="utf-8")
    git(path, "add", "shared.txt")
    head, pushed = manager.commit_and_push(wt_path=path, branch=branch, task_id=spec["task_id"], agent_id="local-mock-1", title="merge")
    report = make_report(claim, idempotency_key="resolve", verification_results=[passing_result("ok", "true")])
    report["git"].update(head_commit=head, pushed=pushed)
    sched.submit_report(report)
    # Not accepted by itself: it waits for review like any task.
    assert sched.storage.query_one("SELECT status FROM tasks WHERE task_id = ?", (spec["task_id"],))["status"] == "IN_REVIEW"
    accepted = sched.accept_and_merge_task(project_id="shop", task_id=spec["task_id"], merge_strategy="squash")
    assert accepted["merged"], accepted
    integration = sched.get_project("shop")["integration_commit"]
    assert subprocess.run(["git", "--git-dir", str(sched.config.bare_repos_dir / "shop.git"), "merge-base",
                           "--is-ancestor", baseline, integration]).returncode == 0  # no squash: the baseline is in
    assert bare_git(sched, "shop", "show", f"{integration}:shared.txt") == "ours\ntheirs"
    body = await plan(client)
    assert (body["behind"], body["open_sync"]) == (0, None)
    assert bare_git(sched, "shop", "for-each-ref", "refs/heads/agent/shop/_sync/") == ""  # the pin is gone


# ---------------------------------------------------------------- a plain folder


async def test_a_plain_folder_is_snapshotted_again_as_a_child_and_brought_in(broker, tmp_path):
    app, client, sched = broker
    folder = make_folder(tmp_path / "files")
    created = await client.post("/api/live/projects", json={"project_id": "files", "source": "path", "path": str(folder)})
    first = created.json()["project"]["integration_commit"]
    task_head = commit_change(sched, "files", tmp_path, lambda work: (work / "new.py").write_text("x = 1\n", encoding="utf-8"))
    (folder / "notes.txt").write_text("edited by hand\n", encoding="utf-8")
    before = scan(folder)
    result = await sync(client, "files")
    assert (result["kind"], result["outcome"]) == ("local_folder", "merged"), result
    snapshot = result["baseline_commit"]
    assert scan(folder) == before  # the folder is never written
    assert parents(sched, "files", snapshot) == [first]  # a child of what the folder held
    assert parents(sched, "files", result["integration_commit"]) == [task_head, snapshot]
    assert bare_git(sched, "files", "show", f"{result['integration_commit']}:notes.txt") == "edited by hand"
    assert sched.project_source("files")["commit"] == snapshot  # the next snapshot and write-back build on it
    again = await sync(client, "files")
    assert again["outcome"] == "up_to_date"


def test_a_plain_folder_on_a_node_is_snapshotted_as_a_child_and_merged(tmp_path):
    """The Broker asks a capable node; the Worker's own sync function snapshots the folder as a child of the commit
    the folder last held and pushes it; the Broker merges it with the integration branch's work."""
    cfg = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(cfg.db_path)
    sched = BrokerScheduler(storage, cfg)
    try:
        sched.register_project(sample_project_cfg("app"), seed_repo=False)
        token = sched.create_pairing_token(label="laptop")["pairing_token"]
        sched.pair_worker_node(pairing_token=token, node_id="laptop")
        register_node(sched, "laptop", [], capabilities=())
        folder = make_folder(tmp_path / "home" / "files")
        worker = tmp_path / "worker"
        worker.mkdir()
        (worker / dir_import.IMPORT_SETTINGS_FILE).write_text(json.dumps({"roots": [str(tmp_path / "home")]}), encoding="utf-8")
        bare = cfg.bare_repos_dir / "app.git"
        first = dir_import.preview_import(str(folder), worker)["commit"]
        snapshots = next(worker.rglob("*.git"))  # the Worker's snapshot repository of this folder
        git(snapshots, "push", "-q", str(bare), f"{first}:refs/heads/import/main")
        sched.request_import_push("app", node_id="laptop", path=str(folder), commit=first, branch="main",
                                  embedded_node_id=None)
        (push,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
        sched.record_diagnostic_result(diag_id=push["diag_id"], reporting_node_id="laptop",
                                       result={"status": "PASSED", "pushed": {"source": "directory"}})
        with storage.transaction() as conn:
            conn.execute("UPDATE project_node_sources SET is_git = 0 WHERE project_id = 'app'")
        assert sched.get_project("app")["integration_commit"] == first
        with pytest.raises(ValueError, match="too old"):  # a Worker without the capability is not asked
            sched.request_node_sync("app", embedded_node_id=None)
        register_node(sched, "laptop", [], capabilities=("node.baseline_sync",))
        task_head = commit_change(sched, "app", tmp_path, lambda work: (work / "new.py").write_text("x = 1\n", encoding="utf-8"))
        (folder / "notes.txt").write_text("edited on the node\n", encoding="utf-8")
        before = scan(folder)

        sched.request_node_sync("app", embedded_node_id=None)
        (ask,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
        payload = ask["payload"]
        assert (payload["plain"], payload["merge"], payload["parent"]) == (True, True, first)
        synced = dir_import.sync_from_node_directory(  # what the Worker's diagnostic runs, against the Broker's repo
            payload["path"], worker, base_commit=payload["base_commit"], remote_url=str(bare), ref=payload["ref"],
            auth_env={}, merge=True, plain=True, parent=payload["parent"],
            integration_ref=f"refs/heads/{payload['integration_branch']}",
        )
        assert scan(folder) == before  # the folder is never written
        assert git(bare, "show", "-s", "--format=%P", synced["commit"]) == first  # a child of what it last held
        done = sched.record_diagnostic_result(diag_id=ask["diag_id"], reporting_node_id="laptop",
                                              result={"status": "PASSED", "synced": synced})
        assert done["status"] == "PASSED" and done["result"]["sync"]["outcome"] == "merged", done
        merged = sched.get_project("app")["integration_commit"]
        assert git(bare, "show", "-s", "--format=%P", merged).split() == [task_head, synced["commit"]]
        assert sched.project_node_source("app")["commit"] == synced["commit"]
    finally:
        storage.close()
