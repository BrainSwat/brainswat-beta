"""B135: one "Deliver" action decided from the project's source record, and a plain folder on the Broker's machine as
a project's source (snapshotted, never written on import; written back on delivery)."""

from __future__ import annotations

import subprocess

import httpx
import pytest

from helpers import make_report, sample_project_cfg, sample_task
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_git.worktree_manager import WorktreeManager
from test_project_import import git, place_shop, record_node_source

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def scan(folder):
    """Every path under `folder` with its bytes (None for a directory)."""
    return {
        str(p.relative_to(folder)): (None if p.is_dir() else p.read_bytes()) for p in sorted(folder.rglob("*"))
    }


def make_repo(path, branch="main"):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    git(path, "checkout", "-q", "-b", branch)
    (path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    git(path, "add", "app.py")
    git(path, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "start")
    return git(path, "rev-parse", "HEAD")


def make_folder(path):
    (path / "docs").mkdir(parents=True)
    (path / "notes.txt").write_bytes(b"line one\r\nline two\r\n")  # CRLF kept byte for byte
    (path / "docs" / "plan.md").write_text("# plan\n", encoding="utf-8")
    (path / "old.txt").write_text("to be removed by the project\n", encoding="utf-8")
    return path


async def start(config):
    app = create_unified_app(config, auto_seed_project=False)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
    return app, client, lifespan


async def stop(app, client, lifespan):
    await client.aclose()
    await lifespan.__aexit__(None, None, None)
    app.state.storage.close()


@pytest.fixture
async def broker(tmp_path):
    app, client, lifespan = await start(BrokerConfig(data_dir=tmp_path / "broker"))
    try:
        yield app, client, app.state.scheduler
    finally:
        await stop(app, client, lifespan)


def commit_change(sched, project_id, tmp_path, edit):
    """A change merged into the project's integration branch, as an accepted task leaves it."""
    bare = sched.config.bare_repos_dir / f"{project_id}.git"
    work = tmp_path / f"edit-{project_id}"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    edit(work)
    git(work, "add", "-A")
    git(work, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "change")
    git(work, "push", "-q", "origin", "HEAD:refs/heads/edit")
    commit = git(work, "rev-parse", "HEAD")
    sched.fast_forward_integration(project_id, commit, "operator")
    return commit


def merged_run(sched, tmp_path, project_id, run_id):
    """A finished run with one accepted, merged task."""
    sched.create_or_update_run(project_id=project_id, run_id=run_id, title="Release", goal="Ship it")
    sched.submit_task_dag(project_id=project_id, run_id=run_id, tasks=[
        sample_task(project_id=project_id, run_id=run_id, task_id=f"{run_id}-t", title="Add item"),
    ])
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
    manager = WorktreeManager(tmp_path / "repos", tmp_path / "worktrees")
    path, branch = manager.prepare_worktree(
        project_id=project_id, remote_url=str(sched.config.bare_repos_dir / f"{project_id}.git"), task_id=f"{run_id}-t",
        attempt_no=1, agent_id="local-mock-1", base_commit=claim["task_spec"]["base_commit"],
    )
    (path / "item.txt").write_text("item", encoding="utf-8")
    head, pushed = manager.commit_and_push(wt_path=path, branch=branch, task_id=f"{run_id}-t", agent_id="local-mock-1", title="item")
    report = make_report(claim, idempotency_key=f"{run_id}-item")
    report["git"].update(head_commit=head, pushed=pushed)
    sched.submit_report(report)
    assert sched.accept_and_merge_task(project_id=project_id, task_id=f"{run_id}-t")["merged"]
    assert sched.get_run(run_id)["status"] == "COMPLETED"


async def delivery(client, project_id, run_id=None):
    response = await client.get(f"/api/live/projects/{project_id}/delivery", params={"run_id": run_id} if run_id else {})
    assert response.status_code == 200, response.text
    body = response.json()
    return body["kind"], body["available"], body["reason_code"], body


async def test_delivery_is_decided_from_the_source_record_for_each_kind(broker, tmp_path):
    app, client, sched = broker
    # 1. created from a GitHub address: a pull request against the upstream branch, for the newest run that merged work
    token = tmp_path / "token"
    token.write_text("t0ken", encoding="utf-8")
    cfg = sample_project_cfg("pr")
    cfg["upstream"] = {"url": "https://github.com/team/shop.git", "branch": "trunk"}
    sched.register_project(cfg)
    with sched.storage.transaction() as conn:  # as the import from the address records it
        conn.execute("INSERT INTO project_sources (project_id, kind, recorded_at) VALUES ('pr', 'upstream', 'x')")
    assert (await delivery(client, "pr"))[:3] == ("pull_request", False, "no_credential")
    sched.set_github_pr("pr", {"enabled": True, "token_ref": f"file:{token}"})
    assert (await delivery(client, "pr"))[:3] == ("pull_request", False, "no_run")
    merged_run(sched, tmp_path, "pr", "r1")
    kind, available, _, body = await delivery(client, "pr")
    assert (kind, available, body["run_id"]) == ("pull_request", True, "r1")
    assert body["details"] == {"host": "github.com", "repository": "team/shop", "base": "trunk", "head": "bswat/r1"}
    sched.set_github_pr("pr", {"enabled": False, "token_ref": f"file:{token}"})
    assert (await delivery(client, "pr", "r1"))[:3] == ("pull_request", False, "pr_off")

    # 2. a git repository on the Broker's machine: land, once there are verification commands
    repo = tmp_path / "repo"
    make_repo(repo)
    assert (await client.post("/api/live/projects", json={"project_id": "land", "source": "path", "path": str(repo)})).status_code == 200
    kind, available, reason, body = await delivery(client, "land")
    own = {"branch": "agent/integration", "up_to_date": False}
    assert (kind, available, reason, body["details"]) == (
        "land", False, "no_verification", {"path": str(repo.resolve()), "branch": "main", "own_branch": own})
    # Without them it can still go to a branch of its own, which leaves main alone.
    main = git(repo, "rev-parse", "main")
    assert (await client.post("/api/live/projects/land/integration/export")).status_code == 200
    assert (await delivery(client, "land"))[3]["details"]["own_branch"] == {**own, "up_to_date": True}
    assert git(repo, "rev-parse", "agent/integration") == sched.get_project("land")["integration_commit"]
    assert git(repo, "rev-parse", "main") == main
    last = (await delivery(client, "land"))[3]["last"]
    assert (last["kind"], last["branch"]) == ("export", "agent/integration")
    sched.set_default_verification_commands("land", [{"name": "ok", "cmd": "true", "required": True}])
    assert (await delivery(client, "land"))[:3] == ("land", True, None)

    # 3. a plain folder on the Broker's machine: write the files back
    folder = make_folder(tmp_path / "files")
    assert (await client.post("/api/live/projects", json={"project_id": "files", "source": "path", "path": str(folder)})).status_code == 200
    kind, available, _, body = await delivery(client, "files")
    assert (kind, available, body["details"]) == ("write_back", True, {"path": str(folder.resolve())})

    # 4. a directory on a node: take it back there (this node is not registered, so it cannot now, and says why)
    sched.register_project(sample_project_cfg("shop"))
    record_node_source(sched)
    kind, available, reason, body = await delivery(client, "shop")
    assert (kind, available, reason) == ("node_export", False, "node")
    assert "not registered" in body["reason"]
    assert body["details"]["node_id"] == "laptop"

    # 5. pushed in: nowhere to deliver to
    assert (await client.post("/api/live/projects", json={"project_id": "pushed", "source": "push"})).status_code == 200
    assert (await delivery(client, "pushed"))[:3] == (None, False, "no_source")


async def test_a_plain_folder_becomes_a_project_and_the_folder_is_not_written(broker, tmp_path):
    app, client, sched = broker
    folder = make_folder(tmp_path / "files")
    before = scan(folder)
    created = await client.post("/api/live/projects", json={"project_id": "files", "source": "path", "path": str(folder)})
    assert created.status_code == 200, created.text
    body = created.json()
    assert "import_error" not in body
    assert scan(folder) == before  # nothing added, changed or removed; no .git
    snapshot = body["import"]["snapshot"]
    assert (snapshot["file_count"], snapshot["total_bytes"]) == (3, sum(len(v) for v in before.values() if v))
    assert sched.project_source("files") == {
        "kind": "local_dir", "path": str(folder.resolve()), "is_git": False, "commit": body["project"]["integration_commit"],
    }
    bare = sched.config.bare_repos_dir / "files.git"
    shown = subprocess.run(["git", "--git-dir", str(bare), "show", "agent/integration:notes.txt"], capture_output=True, check=True)
    assert shown.stdout == b"line one\r\nline two\r\n"
    # The snapshot lives in the Broker's data directory, not in the folder.
    assert list((sched.config.data_dir / "local_imports" / "imports").glob("*.git"))


async def test_delivering_to_a_plain_folder_writes_back_project_files_only(broker, tmp_path):
    app, client, sched = broker
    folder = make_folder(tmp_path / "files")
    assert (await client.post("/api/live/projects", json={"project_id": "files", "source": "path", "path": str(folder)})).status_code == 200
    (folder / "mine.txt").write_text("the user's own file\n", encoding="utf-8")

    def edit(work):
        (work / "docs" / "plan.md").write_text("# plan v2\n", encoding="utf-8")
        (work / "new.py").write_text("x = 1\n", encoding="utf-8")
        (work / "old.txt").unlink()

    commit = commit_change(sched, "files", tmp_path, edit)
    written = await client.post("/api/live/projects/files/integration/export")
    assert written.status_code == 200, written.text
    assert (written.json()["files"], written.json()["deleted"]) == (3, 1)
    assert (folder / "docs" / "plan.md").read_text(encoding="utf-8") == "# plan v2\n"
    assert (folder / "new.py").is_file() and not (folder / "old.txt").exists()
    assert (folder / "mine.txt").read_text(encoding="utf-8") == "the user's own file\n"
    assert not (folder / ".git").exists()
    assert sched.project_source("files")["commit"] == commit


async def test_writing_back_refuses_after_an_outside_change_and_writes_nothing(broker, tmp_path):
    app, client, sched = broker
    folder = make_folder(tmp_path / "files")
    assert (await client.post("/api/live/projects", json={"project_id": "files", "source": "path", "path": str(folder)})).status_code == 200
    commit_change(sched, "files", tmp_path, lambda work: (work / "build.txt").write_text("b\n", encoding="utf-8"))
    (folder / "build.txt").mkdir()  # not the project's, in the way of one of its files
    (folder / "build.txt" / "keep.bin").write_bytes(b"\x00")
    before = scan(folder)
    refused = await client.post("/api/live/projects/files/integration/export")
    assert refused.status_code == 409 and "in the way" in refused.json()["detail"]
    kind, available, reason, body = await delivery(client, "files")
    assert (kind, available, reason, body["details"]["blocked"]) == ("write_back", False, "in_the_way", "build.txt")
    assert scan(folder) == before
    (folder / "build.txt" / "keep.bin").unlink()
    (folder / "build.txt").rmdir()
    make_repo(folder / "nested")  # still plain: a repository inside is not the folder itself
    subprocess.run(["git", "init", "-q", str(folder)], check=True)  # the folder itself became a repository
    before = scan(folder)
    assert (await delivery(client, "files"))[:3] == ("write_back", False, "kind_changed")
    refused = await client.post("/api/live/projects/files/integration/export")
    assert refused.status_code == 409 and "git repository now" in refused.json()["detail"]
    assert scan(folder) == before


async def test_a_plain_folder_has_no_branch_to_sync_and_says_so(broker, tmp_path):
    app, client, sched = broker
    folder = make_folder(tmp_path / "files")
    assert (await client.post("/api/live/projects", json={"project_id": "files", "source": "path", "path": str(folder)})).status_code == 200
    lag = (await client.get("/api/live/projects/files/integration/lag")).json()
    assert lag["available"] is False and "plain files" in lag["reason"]
    sync = await client.post("/api/live/projects/files/integration/sync", json={"branch": "main"})
    assert sync.status_code == 400 and "plain files" in sync.json()["detail"]
    land = await client.post("/api/live/projects/files/integration/land-main")
    assert land.status_code == 400 and "plain files" in land.json()["detail"]


async def test_the_source_outlives_its_card(broker, tmp_path):
    app, client, sched = broker
    repo = tmp_path / "repo"
    make_repo(repo)
    assert (await client.post("/api/live/projects", json={"project_id": "shop", "source": "path", "path": str(repo)})).status_code == 200
    sched.set_default_verification_commands("shop", [{"name": "ok", "cmd": "true", "required": True}])
    await place_shop(client, str(repo))
    state = (await client.get("/api/state")).json()
    state["inventory"]["projects"], state["canvases"][0]["cards"] = [], []  # the card is deleted
    assert (await client.put("/api/state", json=state)).status_code == 200
    kind, available, _, body = await delivery(client, "shop")
    assert (kind, available, body["details"]["path"]) == ("land", True, str(repo.resolve()))
    lag = (await client.get("/api/live/projects/shop/integration/lag")).json()
    assert lag["available"] is True and lag["behind"] == 0


async def test_projects_imported_before_the_record_get_their_source_once_at_start(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker")
    repo, plain = tmp_path / "repo", make_folder(tmp_path / "plain")
    make_repo(repo)
    app, client, lifespan = await start(config)
    sched = app.state.scheduler
    try:
        for pid in ("up", "node", "card", "plaincard", "nocard", "gone", "subdir", "offcanvas"):
            cfg = sample_project_cfg(pid)
            if pid == "up":
                cfg["upstream"] = {"url": "https://github.com/team/shop.git", "branch": "main"}
            sched.register_project(cfg)  # seeded: it has code, as an older import left it
        sched.register_project(sample_project_cfg("empty"), seed_repo=False)  # no code yet
        with sched.storage.transaction() as conn:
            conn.execute(
                "INSERT INTO project_node_sources (project_id, node_id, path, is_git, \"commit\", imported_at)"
                " VALUES ('node', 'laptop', 'C:/work', 0, 'c', 'x')"
            )
            conn.execute("DELETE FROM broker_meta WHERE key = 'project_source_backfill'")  # as before this version
        state = (await client.get("/api/state")).json()
        (repo / "src").mkdir()
        paths = {"card": str(repo), "plaincard": str(plain), "gone": str(tmp_path / "missing"), "nocard": "",
                 "subdir": str(repo / "src"), "offcanvas": str(repo)}
        state["inventory"]["projects"] = [
            {"id": f"dir-{pid}", "kind": "project", "name": pid, "project_id": pid, "path": path} for pid, path in paths.items()
        ]
        state["canvases"][0]["cards"] = [{"entity_id": f"dir-{pid}", "kind": "project"} for pid in paths if pid != "offcanvas"]
        assert (await client.put("/api/state", json=state)).status_code == 200
    finally:
        await stop(app, client, lifespan)

    app, client, lifespan = await start(config)
    sched = app.state.scheduler
    try:
        assert {pid: sched.project_source(pid) for pid in ("up", "node", "card", "plaincard", "nocard", "gone", "empty", "subdir", "offcanvas")} == {
            "up": {"kind": "upstream", "url": "https://github.com/team/shop.git", "branch": "main"},
            "node": {"kind": "node_dir", "node_id": "laptop", "path": "C:/work", "is_git": False, "commit": "c"},
            "card": {"kind": "local_dir", "path": str(repo), "is_git": True, "commit": None},
            # never imported as plain files: recorded as pushed, so nothing is ever written there
            "plaincard": {"kind": "push"},
            "nocard": {"kind": "push"},
            "gone": {"kind": "local_dir", "path": str(tmp_path / "missing"), "is_git": True, "commit": None},
            "empty": None,
            # inside a repository's work tree (git ran there), and a card left on no canvas: still the repository
            "subdir": {"kind": "local_dir", "path": str(repo / "src"), "is_git": True, "commit": None},
            "offcanvas": {"kind": "local_dir", "path": str(repo), "is_git": True, "commit": None},
        }
        sched.set_default_verification_commands("card", [{"name": "ok", "cmd": "true", "required": True}])
        assert (await delivery(client, "card"))[:2] == ("land", True)  # lands exactly as before, from the record
        state = (await client.get("/api/state")).json()
        state["inventory"]["projects"][0]["path"] = str(plain)  # a later card edit is display only
        assert (await client.put("/api/state", json=state)).status_code == 200
    finally:
        await stop(app, client, lifespan)

    app, client, lifespan = await start(config)
    try:
        assert app.state.scheduler.project_source("card") == {
            "kind": "local_dir", "path": str(repo), "is_git": True, "commit": None,
        }
        assert app.state.scheduler.backfill_project_sources({"card": str(plain)}) is None
    finally:
        await stop(app, client, lifespan)


async def test_delivery_marks_opened_pull_request_up_to_date_only_when_commit_matches(broker, tmp_path):
    _, client, sched = broker
    token = tmp_path / "token"
    token.write_text("t0ken", encoding="utf-8")
    cfg = sample_project_cfg("pr")
    cfg["upstream"] = {"url": "https://github.com/team/shop.git", "branch": "trunk"}
    sched.register_project(cfg)
    with sched.storage.transaction() as conn:
        conn.execute("INSERT INTO project_sources (project_id, kind, recorded_at) VALUES ('pr', 'upstream', 'x')")
    sched.set_github_pr("pr", {"enabled": True, "token_ref": f"file:{token}"})
    merged_run(sched, tmp_path, "pr", "r1")
    with sched.storage.transaction() as conn:
        commit = sched.pull_request_commit(conn, "r1")
        conn.execute(
            "INSERT INTO run_pull_requests "
            '(run_id, project_id, status, "commit", head_branch, base_branch, requested_by, pr_number, pr_url, created_at, updated_at) '
            "VALUES ('r1', 'pr', 'OPENED', ?, 'bswat/r1', 'trunk', 'auto', 7, 'https://github.com/team/shop/pull/7', 'x', 'x')",
            (commit,),
        )
    kind, available, _, body = await delivery(client, "pr", "r1")
    assert (kind, available) == ("pull_request", True)
    assert body["details"]["pull_request"] == {
        "status": "OPENED", "pr_number": 7, "pr_url": "https://github.com/team/shop/pull/7", "up_to_date": True,
    }
    with sched.storage.transaction() as conn:
        conn.execute('UPDATE run_pull_requests SET "commit" = ? WHERE run_id = \'r1\'', ("0" * 40,))
    _, available, _, stale = await delivery(client, "pr", "r1")
    assert available is True
    assert stale["details"]["pull_request"]["up_to_date"] is False
    with sched.storage.transaction() as conn:
        conn.execute('UPDATE run_pull_requests SET "commit" = ?, status = \'FAILED\' WHERE run_id = \'r1\'', (commit,))
    _, available, _, failed = await delivery(client, "pr", "r1")
    assert available is True
    assert failed["details"]["pull_request"]["up_to_date"] is False


async def test_the_whole_batch_can_be_read_before_it_is_delivered(broker, tmp_path):
    """What Deliver would bring there, by file and by task; bounded like a task's diff, and nothing is changed by reading."""
    app, client, sched = broker
    repo = tmp_path / "shop"
    make_repo(repo)
    created = (await client.post("/api/live/projects", json={"project_id": "shop", "name": "Shop", "source": "path", "path": str(repo)})).json()
    assert not created.get("import_error"), created
    url = "/api/live/projects/shop/integration/diff"
    assert (await client.get(url)).json()["files"] == []

    bare = sched.config.bare_repos_dir / "shop.git"
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", "-b", "agent/integration", str(bare), str(work)], check=True)
    for task_id, name, text in (("t-1", "app.py", "print('hi')\n-- a\n"), ("t-2", "说明.md", "# 说明\n"), ("t-2", "app.py", "print('hi')\n-- b\n")):
        (work / name).write_text(text, encoding="utf-8")
        git(work, "add", "-A")
        git(work, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", f"Do {task_id}\n\nBrainSwat-Task: {task_id}\nBrainSwat-Agent: a")
    git(work, "push", "-q", "origin", "HEAD:refs/heads/agent/integration")
    head = git(work, "rev-parse", "HEAD")
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE projects SET integration_commit = ? WHERE project_id = 'shop'", (head,))
    # The source goes on meanwhile: that is no change of the batch.
    (repo / "other.txt").write_text("mine\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "mine")

    before = scan(repo)
    # One of its files, as it was before the batch and as it is on the branch now: the Broker's own copy has no such branch.
    async def shown(path, **asked):
        return await client.get("/api/live/files/info", params={"project_id": "shop", "path": path, **asked})
    assert not (await shown("app.py", side="before")).json()["text"].endswith("-- b\n")
    assert (await shown("app.py")).json()["text"].endswith("-- b\n")
    assert (await shown("说明.md", side="before")).status_code == 404 and (await shown("说明.md")).status_code == 200
    assert (await shown("other.txt", side="before")).status_code == 404 and (await shown("other.txt", ref="main")).json()["text"] == "mine\n"
    diff = (await client.get(url)).json()
    assert [(f["path"], f["status"], f["additions"], f["deletions"]) for f in diff["files"]] == [("app.py", "M", 1, 0), ("说明.md", "A", 1, 0)]
    assert "+-- b" in diff["files"][0]["patch"] and diff["total_files"] == 2
    assert diff["tasks"] == [{"task_id": "t-1", "title": "t-1", "files": ["app.py"]}, {"task_id": "t-2", "title": "t-2", "files": ["说明.md", "app.py"]}]
    assert scan(repo) == before
    assert (await client.get("/api/live/projects/none/integration/diff")).status_code == 404


async def test_the_batch_of_a_plain_folder_is_what_was_changed_since_it_was_last_written_back(broker, tmp_path):
    app, client, sched = broker
    folder = make_folder(tmp_path / "files")
    assert (await client.post("/api/live/projects", json={"project_id": "files", "source": "path", "path": str(folder)})).status_code == 200
    url = "/api/live/projects/files/integration/diff"
    assert (await client.get(url)).json()["files"] == []
    commit_change(sched, "files", tmp_path, lambda work: (work / "docs" / "plan.md").write_text("# plan v2\n", encoding="utf-8"))
    assert [f["path"] for f in (await client.get(url)).json()["files"]] == ["docs/plan.md"]
    assert (await client.post("/api/live/projects/files/integration/export")).status_code == 200
    assert (await client.get(url)).json()["files"] == []
