"""Opening a project from several places, and syncing them: a repository at an address, one on this machine and a
plain folder. The "remote" is a local bare repository; nothing outside this machine is contacted."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from helpers import make_report, passing_result
from ma_broker.scheduling.source_items import SYNC_REF, tip_ref
from ma_core.config import BrokerConfig
from ma_core.git_credentials import set_host_credential
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_source_imports as imports
from ma_git import compose
from ma_git.worktree_manager import WorktreeManager
from ma_worker.workspace_git import GitWorkspace
from test_baseline_sync import commit_file, parents, register_node
from test_delivery import scan
from test_project_import import git
from test_upstream import TOKEN, Upstream, git_host  # noqa: F401  (a fixture)

pytestmark = pytest.mark.anyio
PID = "shop"
URL = "/api/live/source-imports"
LINES = "".join(f"line {n}\n" for n in range(1, 31))


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_app(tmp_path):
    return create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)


def browser(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


@pytest.fixture
async def broker(tmp_path):
    app = make_app(tmp_path)
    try:
        async with browser(app) as client:
            yield app, client, app.state.scheduler
    finally:
        app.state.storage.close()


class Places:
    """api: at an address; tools: a repository on this machine; docs: a plain folder."""

    def __init__(self, root: Path) -> None:
        self.api, self.tools, self.docs = Upstream(root), root / "tools", root / "docs"
        self.commit("api", "a.txt", LINES)
        subprocess.run(["git", "init", "-q", str(self.tools)], check=True)
        git(self.tools, "checkout", "-q", "-b", "main")
        self.commit("tools", "t.txt", LINES)
        self.docs.mkdir()
        (self.docs / "d.txt").write_bytes(LINES.replace("\n", "\r\n").encode())

    def commit(self, name: str, file: str, content: str) -> str:
        """LF on every system, as in what `task` writes, or whole files would differ."""
        repo = self.tools if name == "tools" else self.api.work
        (repo / file).write_text(content, encoding="utf-8", newline="\n")
        git(repo, "add", file)
        git(repo, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", file)
        if name == "api":
            git(repo, "push", "-q", str(self.api.bare), "trunk")
        return git(repo, "rev-parse", "HEAD")

    def sources(self) -> list[dict]:
        return [{"place": self.api.bare.as_uri(), "folder": "api"}, {"place": str(self.tools), "folder": "tools"},
                {"place": str(self.docs), "folder": "docs"}]


@pytest.fixture
def places(tmp_path):
    return Places(tmp_path)


@pytest.fixture
def remote(places):  # what `git_host` serves
    return places.api


async def wait_import(client, job_id):
    for _ in range(3000):
        job = (await client.get(f"{URL}/{job_id}")).json()["job"]
        if job["status"] != "RUNNING":
            return job
        await asyncio.sleep(0.02)
    raise AssertionError("the import did not finish")


async def start_import(client, sources, name="Shop", key="k1"):
    return await client.post(URL, json={"name": name, "idempotency_key": key, "sources": sources})


async def open_project(client, sources, **extra):
    started = await start_import(client, sources, **extra)
    assert started.status_code == 200, started.text
    return await wait_import(client, started.json()["job"]["job_id"])


async def opened(client, places):
    job = await open_project(client, places.sources())
    assert (job["status"], job["project_id"]) == ("DONE", PID), job


def bare(sched):
    return sched.config.bare_repos_dir / f"{PID}.git"


def bgit(sched, *args):
    return git(bare(sched), *args)


def integration(sched):
    head = sched.get_project(PID)["integration_commit"]
    assert bgit(sched, "rev-parse", "refs/heads/agent/integration") == head
    return head


def items(sched):
    return {item["folder"]: item for item in sched.source_items(PID)}


def task(sched, changes, base=None):
    """A task's commit, merged into the integration branch as an accepted one is."""
    base = base or integration(sched)
    work = Path(str(bare(sched)) + ".work")
    if not work.exists():
        git(bare(sched), "worktree", "add", "-q", "--detach", str(work), base)
    git(work, "checkout", "-q", "--detach", base)
    for name, content in changes.items():
        path = work / name
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
    git(work, "add", "-A")
    git(work, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "task")
    made = git(work, "rev-parse", "HEAD")
    sched.fast_forward_integration(PID, made, "operator")
    return made


def deliver(sched, folder):
    """What a delivery of this source leaves behind in the project; returns the commit it delivered."""
    item = items(sched)[folder]
    commit = compose.project(bare(sched), integration(sched), compose.Source(item["source_id"], folder))
    compose.move_ref(bare(sched), f"refs/bswat/sources/delivered/{item['source_id']}", commit, item["delivered_commit"])
    with sched.storage.transaction() as conn:
        sched.record_source_delivered_in_tx(conn, PID, item["source_id"], commit)
    return commit


async def sync(client, status=200, **headers):
    response = await client.post(f"/api/live/projects/{PID}/sync", headers=headers)
    assert response.status_code == status, response.text
    return response.json()


async def plan(client):
    response = await client.get(f"/api/live/projects/{PID}/sync")
    assert response.status_code == 200, response.text
    return response.json()


def edit(line, new, text=LINES):
    return text.replace(f"line {line}\n", f"{new}\n")


def states(body):
    return {source["folder"]: source["state"] for source in body["sources"]}


def recorded(sched):
    """What a sync must move together, or not at all."""
    row = sched.storage.query_one('SELECT "commit" FROM project_sources WHERE project_id = ?', (PID,))
    return (integration(sched), row["commit"], bgit(sched, "rev-parse", SYNC_REF),
            {name: item["taken_commit"] for name, item in items(sched).items()})


# ---------------------------------------------------------------- looking at places


async def test_check_says_what_each_place_is_and_creates_nothing(broker, places, tmp_path):
    app, client, sched = broker
    (places.tools / "t.txt").write_text("not committed\n", encoding="utf-8", newline="\n")
    git(places.tools, "branch", "next")
    before = scan(tmp_path / "docs")
    answer = (await client.post(f"{URL}/check", json={"places": [
        {"place": source["place"]} for source in places.sources()
    ] + [{"place": str(places.tools), "branch": "next"}]})).json()["places"]
    api, tools, docs, twice = answer
    assert (api["kind"], api["url"], api["folder"], api["branch"], api["error"]) == (
        "git_url", places.api.bare.as_uri(), "shop", "trunk", None)
    assert (tools["kind"], tools["path"], tools["folder"], tools["branch"]) == ("git_dir", str(places.tools.resolve()), "tools", "main")
    assert set(tools["branches"]) == {"main", "next"} and "not committed" in tools["warnings"][0]
    assert (docs["kind"], docs["folder"], docs["branch"], docs["warnings"], docs["error"]) == ("folder", "docs", None, [], None)
    assert twice["folder"] == "tools-2" and "twice" in twice["error"]
    assert scan(tmp_path / "docs") == before
    assert sched.list_projects() == [] and not (sched.config.data_dir / "source_imports").exists()


async def test_check_warns_about_what_will_not_come_along(broker, tmp_path):
    app, client, sched = broker
    inner = tmp_path / "inner"
    subprocess.run(["git", "init", "-q", str(inner)], check=True)
    commit_file(inner, "x.txt", "x\n")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    commit_file(repo, "sub/.gitattributes", "*.bin filter=lfs diff=lfs merge=lfs -text\n")
    commit_file(repo, ".gitattributes", "[attr]big -diff\n")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{git(inner, 'rev-parse', 'HEAD')},libs/inner")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "submodule")
    (repo / "libs" / "inner").mkdir(parents=True)
    holder = tmp_path / "holder"
    holder.mkdir()
    subprocess.run(["git", "clone", "-q", str(inner), str(holder / "one")], check=True)
    answer = (await client.post(f"{URL}/check", json={"places": [{"place": str(repo)}, {"place": str(holder)}]})).json()["places"]
    words = " ".join(answer[0]["warnings"])
    assert answer[0]["error"] is None and "libs/inner" in words and "LFS" in words and "[attr]" in words
    assert answer[1]["kind"] == "folder" and answer[1]["repositories"] == ["one"] and "without history" in answer[1]["warnings"][0]


async def test_check_refuses_in_words_and_never_repeats_a_credential(broker, places, tmp_path):
    app, client, sched = broker

    def repo(name):
        path = tmp_path / name
        subprocess.run(["git", "clone", "-q", str(places.tools), str(path)], check=True)
        return path

    empty = tmp_path / "empty"
    empty.mkdir()
    new = tmp_path / "new"
    subprocess.run(["git", "init", "-q", str(new)], check=True)
    detached, replaced, partial, sha256, no_files = (repo(n) for n in ("detached", "replaced", "partial", "sha256", "no_files"))
    git(detached, "checkout", "-q", "--detach")
    commit_file(replaced, "more.txt", "more\n")
    git(replaced, "replace", "HEAD", "HEAD~1")
    git(partial, "config", "remote.origin.promisor", "true")
    git(sha256, "config", "core.repositoryformatversion", "1")
    git(sha256, "config", "extensions.objectformat", "sha256")
    git(no_files, "rm", "-q", "t.txt")
    git(no_files, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "all gone")
    commit_file(places.tools, "u.txt", "u\n")
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth=1", places.tools.as_uri(), str(shallow)], check=True)
    cases = [
        (empty, "no files"), (new, "no commits"), (detached, "not on a branch"), (replaced, "altered"),
        (partial, "partial clone"), (sha256, "SHA-256"), (no_files, "no files"), (shallow, "shallow"),
        (tmp_path / "nowhere", "no such folder"), (sched.config.data_dir, "BrainSwat's own data"), ("tools", "full path"),
        ("git@github.com:acme/api.git", "SSH"), (f"https://me:{TOKEN}@example.test/a/b.git", "out of the address"),
        (f"https://example.test/a/b.git?token={TOKEN}", "https://"), (f"me:{TOKEN}@example.test/a/b", "https://"),
        ((tmp_path / "nowhere.git").as_uri(), ""), ("", "full path"),
    ]
    response = await client.post(f"{URL}/check", json={"places": [{"place": str(place)} for place, _ in cases]})
    assert TOKEN not in response.text
    for (place, words), answer in zip(cases, response.json()["places"], strict=True):
        assert answer["error"] and words in answer["error"], (place, answer)
        assert answer["folder"]
    other = await client.post(f"{URL}/check", json={"places": [
        {"place": str(places.tools), "branch": "gone"}, {"place": places.api.bare.as_uri(), "branch": "gone"},
        {"place": "/srv/x", "node_id": "laptop"},
    ]}, headers={"X-BSwat-Lang": "zh"})
    assert [answer["error"] for answer in other.json()["places"]] == [
        "没有这个分支：gone", "没有这个分支：gone",
        "现在只能把 BrainSwat 所在这台电脑上的文件夹和 Git 地址放在一起打开，别的电脑上的还不行。"]
    for body in ({}, {"places": []}, {"places": ["/x"]}, {"places": [{"place": "/x"}] * 21}):
        assert (await client.post(f"{URL}/check", json=body)).status_code == 400
    assert sched.list_projects() == []


# ---------------------------------------------------------------- opening


async def test_three_places_become_one_project_with_their_history(broker, places, tmp_path):
    app, client, sched = broker
    before = {name: scan(tmp_path / name) for name in ("tools", "docs", "host")}
    job = await open_project(client, places.sources(), name="Shop")
    assert (job["status"], job["project_id"], job["message"]) == ("DONE", PID, "")
    assert [(s["folder"], s["state"]) for s in job["sources"]] == [("api", "READY"), ("tools", "READY"), ("docs", "READY")]
    first = integration(sched)
    assert {name: scan(tmp_path / name) for name in before} == before  # the places are only read
    assert bgit(sched, "ls-tree", "--name-only", first).split() == ["api", "docs", "tools"]
    assert bgit(sched, "log", "--format=%s", first, "--", "api/a.txt") == "a.txt"
    assert subprocess.run(["git", "-C", str(bare(sched)), "show", f"{first}:docs/d.txt"], capture_output=True).stdout \
        == (places.docs / "d.txt").read_bytes()
    found = items(sched)
    assert [found[name]["kind"] for name in ("api", "tools", "docs")] == ["git_url", "git_dir", "folder"]
    assert found["api"]["taken_commit"] == places.api.head("trunk") and found["api"]["branch"] == "trunk"
    assert found["tools"]["taken_commit"] == git(places.tools, "rev-parse", "HEAD")
    for item in found.values():
        assert bgit(sched, "rev-parse", tip_ref(item["source_id"])) == item["taken_commit"]
        source = compose.Source(item["source_id"], item["folder"])
        assert compose.project(bare(sched), first, source) == item["taken_commit"]  # nothing changed: the original
    assert "BrainSwat-Folder: skip-dependencies nested" in bgit(sched, "show", "-s", "--format=%B", found["docs"]["taken_commit"])
    assert bgit(sched, "rev-parse", SYNC_REF) == first
    assert bgit(sched, "for-each-ref", "--format=%(refname)", "refs/heads/") == "refs/heads/agent/integration"
    assert subprocess.run(["git", "-C", str(bare(sched)), "config", "gc.auto"], capture_output=True).stdout == b""
    assert sched.project_source(PID)["kind"] == "several" and list((sched.config.data_dir / "source_imports").iterdir()) == []

    # The same key is the same job, and the same key for something else is refused.
    again = await start_import(client, places.sources())
    assert again.json()["job"] == job
    other = await start_import(client, places.sources()[:2])
    assert other.status_code == 409 and "idempotency_key" in other.json()["detail"]
    assert len(sched.list_projects()) == 1
    # Another key is another project, with an ID of its own.
    assert (await open_project(client, places.sources(), key="k2"))["project_id"] == "shop-2"
    assert (await client.get(f"{URL}/imp-none")).status_code == 404


async def test_the_same_key_twice_at_once_is_one_import(broker, places):
    app, client, sched = broker
    first, second = await asyncio.gather(*(start_import(client, places.sources()) for _ in range(2)))
    assert first.json()["job"]["job_id"] == second.json()["job"]["job_id"]
    await wait_import(client, first.json()["job"]["job_id"])
    assert [project["project_id"] for project in sched.list_projects()] == [PID]


async def test_a_request_that_cannot_work_is_refused_before_a_job_exists(broker, places):
    app, client, sched = broker
    good = places.sources()
    secret = {"place": f"https://me:{TOKEN}@example.test/a/b.git", "folder": "x"}
    for body, words in (
        ({"sources": good, "name": "Shop"}, "idempotency_key"), ({"sources": good, "idempotency_key": "k"}, "name"),
        ({"sources": good[:1]}, "two sources"), ({"sources": []}, "places"),
        ({"sources": [good[0], {**good[1], "folder": "API"}]}, "already"), ({"sources": [good[0], {**good[1], "folder": "nul"}]}, "reserved"),
        ({"sources": [good[0], secret]}, "out of the address"),
        ({"sources": [good[0], {**good[1], "node_id": "laptop"}]}, "computer"),
    ):
        body = body if {"name", "idempotency_key"} & set(body) else {"name": "Shop", "idempotency_key": "k", **body}
        response = await client.post(URL, json=body)
        assert response.status_code == 400 and words in response.json()["detail"], response.text
        assert TOKEN not in response.text
    assert sched.storage.query_all("SELECT key FROM broker_meta WHERE key LIKE 'source_import:%'") == []


def nothing_left(sched):
    data = sched.config.data_dir
    assert sched.list_projects(include_archived=True) == [] and sched.storage.query_all("SELECT * FROM deleted_projects") == []
    for table in ("project_source_items", "project_sources"):
        assert sched.storage.query_all(f"SELECT * FROM {table}") == []
    for folder in (sched.config.bare_repos_dir, data / "source_imports"):
        assert not folder.exists() or list(folder.iterdir()) == []


async def test_one_place_that_fails_leaves_no_project(broker, places, monkeypatch):
    app, client, sched = broker
    sources = places.sources()
    job = await open_project(client, [sources[0], {**sources[1], "branch": "gone"}, sources[2]])
    assert job["status"] == "FAILED" and job["project_id"] is None
    assert "tools: There is no branch called gone" in job["message"] and "nothing of it was kept" in job["message"]
    assert [s["state"] for s in job["sources"]] == ["WAITING", "FAILED", "WAITING"]
    job = await open_project(client, [sources[1], {**sources[1], "folder": "twice"}], key="k2")
    assert job["status"] == "FAILED" and "listed twice" in job["message"]
    # Gone after it was looked at, while the one before it is already fetched.
    monkeypatch.setattr(imports, "take_folder", lambda *a, **k: (_ for _ in ()).throw(imports.PlaceError("places.empty")))
    job = await open_project(client, sources, key="k3")
    assert job["status"] == "FAILED" and [s["state"] for s in job["sources"]] == ["READY", "READY", "FAILED"]
    monkeypatch.undo()
    # The last step fails: what it made is taken back, and the ID is free again.
    monkeypatch.setattr(sched, "import_project_code", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    job = await open_project(client, sources, key="k4")
    assert job["status"] == "FAILED" and "RuntimeError" in job["message"] and "disk full" not in job["message"]
    monkeypatch.undo()
    nothing_left(sched)
    assert (await open_project(client, sources, key="k5"))["project_id"] == PID


@pytest.mark.parametrize("where", ["fetching", "adopting", "imported"])
async def test_a_server_that_stops_in_the_middle_leaves_no_half_project_and_no_stuck_job(tmp_path, places, monkeypatch, where):
    app = make_app(tmp_path)
    sched = app.state.scheduler

    def stop(*args, **kwargs):  # with `_end_job` stopped too, nothing after this point is recorded
        raise RuntimeError("stopped")

    with monkeypatch.context() as patched:
        patched.setattr(imports, "_end_job", stop)
        if where == "fetching":
            patched.setattr(imports, "_run_job", lambda sched, job_id, *a, **k: (imports._staging(sched, job_id) / "objects").mkdir(parents=True))
        if where == "adopting":  # the project is registered and has no code yet
            patched.setattr(sched, "import_project_code", stop)
        async with browser(app) as client:
            job_id = (await start_import(client, places.sources())).json()["job"]["job_id"]
            await asyncio.to_thread(app.state.source_import_threads[job_id].join, 30)
            assert (await client.get(f"{URL}/{job_id}")).json()["job"]["status"] == "RUNNING"
        assert bool(sched.get_project(PID)) == (where != "fetching")
        app.state.storage.close()

    again = make_app(tmp_path)
    try:
        async with browser(again) as client:
            job = (await client.get(f"{URL}/{job_id}")).json()["job"]
            if where == "imported":
                assert (job["status"], job["project_id"]) == ("DONE", PID)
                assert (await sync(client))["outcome"] == "up_to_date"
            else:
                assert job["status"] == "FAILED" and "stopped in the middle" in job["message"]
                nothing_left(again.state.scheduler)
                assert PID not in json.dumps(again.state.studio_store.get_state())  # no card for it either
    finally:
        again.state.storage.close()


async def test_an_import_that_takes_too_long_is_ended(broker, places, monkeypatch):
    app, client, sched = broker
    hold = asyncio.Event()
    loop, real = asyncio.get_running_loop(), imports.fetch_commits

    def slow(*args, **kwargs):
        asyncio.run_coroutine_threadsafe(hold.wait(), loop).result()
        return real(*args, **kwargs)

    monkeypatch.setattr(imports, "fetch_commits", slow)
    monkeypatch.setattr(imports, "IMPORT_DEADLINE_SEC", 0)
    job_id = (await start_import(client, places.sources())).json()["job"]["job_id"]
    job = (await client.get(f"{URL}/{job_id}")).json()["job"]
    assert job["status"] == "FAILED" and "too long" in job["message"]
    hold.set()
    await asyncio.to_thread(app.state.source_import_threads[job_id].join, 30)
    nothing_left(sched)
    assert (await client.get(f"{URL}/{job_id}")).json()["job"] == job


async def test_the_hosts_token_is_used_and_appears_nowhere(broker, places, git_host, remote):
    app, client, sched = broker
    sources = [{"place": git_host["url"], "folder": "web"}, *places.sources()[1:]]
    job = await open_project(client, sources, key="none")
    assert job["status"] == "FAILED" and "private" in job["message"]
    set_host_credential(sched.config.data_dir, git_host["host"], TOKEN)
    checked = await client.post(f"{URL}/check", json={"places": [{"place": git_host["url"]}]})
    assert checked.json()["places"][0]["error"] is None
    job = await open_project(client, sources)
    assert job["status"] == "DONE", job
    remote.add("new.txt")
    assert states(result := await sync(client)) == {"web": "CHANGED", "tools": "UNCHANGED", "docs": "UNCHANGED"}
    set_host_credential(sched.config.data_dir, git_host["host"], "wrong-" + TOKEN[:4])
    refused = await sync(client)
    assert refused["outcome"] == "failed" and "refused the saved token" in refused["message"]
    said = json.dumps([job, checked.json(), result, refused])
    kept = b"".join(path.read_bytes() for path in sched.config.data_dir.rglob("*") if path.is_file() and "secrets" not in path.parts)
    assert TOKEN not in said and TOKEN.encode() not in kept


# ---------------------------------------------------------------- syncing


async def test_all_sources_come_in_with_one_merge_beside_a_merged_task(broker, places):
    app, client, sched = broker
    await opened(client, places)
    first = recorded(sched)
    assert (await sync(client))["outcome"] == "up_to_date" and recorded(sched) == first
    before = await plan(client)
    assert (before["kind"], before["available"], before["reason_code"], before["changed"], before["ahead"]) == (
        "several", True, "ask_host", None, 0)
    work = task(sched, {"api/a.txt": edit(5, "ours"), "tools/new.txt": "ours\n"})
    api = places.commit("api", "a.txt", edit(20, "theirs"))
    tools = places.commit("tools", "t.txt", edit(20, "theirs"))
    places.commit("tools", "u.txt", "u\n")
    (places.docs / "d.txt").write_text("by hand\n", encoding="utf-8", newline="\n")
    seen = await plan(client)
    assert states(seen) == {"api": "UNKNOWN", "tools": "CHANGED", "docs": "CHANGED"} and seen["changed"] is True
    assert [s["new_commits"] for s in seen["sources"]] == [None, 2, 1] and seen["ahead"] == 1
    result = await sync(client)
    assert (result["kind"], result["outcome"], result["verified"]) == ("several", "merged", False), result
    assert states(result) == {"api": "CHANGED", "tools": "CHANGED", "docs": "CHANGED"}
    assert [s["new_commits"] for s in result["sources"]] == [1, 2, 1]
    head, commit, ref, taken = recorded(sched)
    assert parents(sched, PID, head) == [work, commit] and ref == commit  # one merge of one commit
    assert bgit(sched, "show", f"{head}:api/a.txt") == edit(20, "theirs", edit(5, "ours")).strip()
    assert bgit(sched, "show", f"{head}:docs/d.txt") == "by hand" and bgit(sched, "show", f"{head}:tools/new.txt") == "ours"
    assert taken["api"] == api and taken["tools"] == git(places.tools, "rev-parse", "HEAD") != tools
    assert bgit(sched, "show", "-s", "--format=%P", taken["docs"]) == first[3]["docs"]
    assert bgit(sched, "for-each-ref", "refs/bswat/sources/pending", "refs/heads/agent/shop") == ""
    assert (await sync(client))["outcome"] == "up_to_date"
    after = await plan(client)
    assert (after["ahead"], states(after)) == (2, {"api": "UNKNOWN", "tools": "UNCHANGED", "docs": "UNCHANGED"})


async def test_without_own_work_the_branch_moves_to_the_sync_commit(broker, places):
    app, client, sched = broker
    await opened(client, places)
    places.commit("tools", "t.txt", edit(20, "theirs"))
    result = await sync(client)
    assert (result["outcome"], result["old_commit"]) == ("fast_forward", bgit(sched, "rev-parse", f"{result['integration_commit']}^1"))
    head, commit, ref, taken = recorded(sched)
    assert head == commit == ref == result["integration_commit"] and taken["tools"] == git(places.tools, "rev-parse", "HEAD")


@pytest.mark.parametrize("case", ["not recorded", "protected"])
async def test_a_branch_that_may_not_move_or_a_record_that_fails_leaves_everything_as_it_was(broker, places, monkeypatch, case):
    app, client, sched = broker
    await opened(client, places)
    before = recorded(sched)
    tools = places.commit("tools", "u.txt", "u\n")
    if case == "protected":  # invariant 3
        config = sched.get_project(PID)["config"]
        config["git"]["protected_branches"] = ["main", "Agent/Integration"]
        with sched.storage.transaction() as conn:
            conn.execute("UPDATE projects SET config_json = ? WHERE project_id = ?", (json.dumps(config), PID))
        assert "protected" in (await sync(client, status=409))["detail"]
        assert recorded(sched) == before
        return
    with monkeypatch.context() as patched:  # the branch has moved by then
        patched.setattr(sched, "record_source_taken_in_tx", lambda *a: (_ for _ in ()).throw(RuntimeError("disk full")))
        with pytest.raises(RuntimeError):
            await sched.sync_sources(PID)
    assert recorded(sched) == before
    assert (await sync(client))["outcome"] == "fast_forward" and recorded(sched)[3]["tools"] == tools


async def test_a_plain_read_asks_no_host(broker, places, monkeypatch):
    app, client, sched = broker
    await opened(client, places)

    def network(*args, **kwargs):
        raise AssertionError("asked a host")

    monkeypatch.setattr("ma_broker.scheduling.source_places.fetch_upstream", network)
    monkeypatch.setattr("ma_broker.scheduling.source_places.probe_upstream", network)
    refs = bgit(sched, "for-each-ref")
    assert (await plan(client))["reason_code"] == "ask_host"
    (places.docs / "d.txt").write_text("by hand\n", encoding="utf-8", newline="\n")
    assert (await plan(client))["changed"] is True
    assert bgit(sched, "for-each-ref") == refs


async def test_new_code_a_delivery_saw_at_an_address_is_said_until_it_is_brought_in(broker, places):
    app, client, sched = broker
    await opened(client, places)
    places.commit("api", "a.txt", edit(20, "theirs"))
    assert states(await plan(client))["api"] == "UNKNOWN"
    await sched.fetch_sources(PID)  # as a delivery does before it sends anything
    api = next(source for source in (await plan(client))["sources"] if source["folder"] == "api")
    assert (api["state"], api["changed"], api["new_commits"]) == ("CHANGED", True, 1)
    assert (await sync(client))["outcome"] != "up_to_date" and states(await plan(client))["api"] == "UNKNOWN"
    # Taken back there before anybody brought it in: the next look says so.
    places.commit("api", "a.txt", edit(21, "theirs"))
    await sched.fetch_sources(PID)
    git(places.api.bare, "update-ref", "refs/heads/trunk", "trunk~1")
    assert states(await plan(client))["api"] == "CHANGED"
    assert (await sync(client))["outcome"] == "up_to_date" and states(await plan(client))["api"] == "UNKNOWN"


async def test_one_source_that_cannot_be_read_stops_the_sync_and_is_named(broker, places):
    app, client, sched = broker
    await opened(client, places)
    before = recorded(sched)
    places.commit("api", "a.txt", edit(20, "theirs"))
    places.tools.rename(places.tools.with_name("moved"))
    result = await sync(client, **{"X-BSwat-Lang": "zh"})
    assert result["outcome"] == "failed" and result["message"].startswith("什么都没有改。tools：找不到这个文件夹")
    assert states(result) == {"api": "CHANGED", "tools": "FAILED", "docs": "UNCHANGED"}
    seen = await plan(client)
    assert (seen["available"], seen["reason_code"]) == (False, "check_failed") and seen["reason"].startswith("tools: The folder")
    assert recorded(sched) == before
    places.tools.with_name("moved").rename(places.tools)
    subprocess.run(["git", "init", "-q", str(places.docs)], check=True)
    result = await sync(client)
    assert states(result)["docs"] == "FAILED" and "is a Git repository now" in result["message"]
    assert recorded(sched) == before


async def test_a_rewritten_history_is_never_taken_from_an_address(broker, places):
    app, client, sched = broker
    await opened(client, places)
    before = recorded(sched)
    places.api.add("amended", amend=True)
    result = await sync(client)
    assert result["outcome"] == "failed" and "api: The history of its branch trunk was rewritten" in result["message"]
    (found,) = [s for s in await sched.fetch_sources(PID) if s["folder"] == "api"]
    assert found["error"] and not found["moved"] and recorded(sched) == before


async def test_a_local_branch_may_be_amended_or_go_back(broker, places):
    app, client, sched = broker
    older = git(places.tools, "rev-parse", "HEAD")
    places.commit("tools", "t.txt", edit(20, "theirs"))
    await opened(client, places)
    before = recorded(sched)
    git(places.tools, "reset", "-q", "--hard", older)
    result = await sync(client)
    assert result["outcome"] == "up_to_date" and states(result)["tools"] == "UNCHANGED"
    assert "went back" in result["sources"][1]["message"] and recorded(sched) == before
    task(sched, {"tools/t.txt": edit(5, "ours", edit(20, "theirs"))})
    amended = places.commit("tools", "t.txt", edit(20, "amended"))
    result = await sync(client)
    assert result["outcome"] == "merged" and "were rewritten" in result["sources"][1]["message"]
    assert result["sources"][1]["new_commits"] is None and recorded(sched)[3]["tools"] == amended
    assert bgit(sched, "show", f"{integration(sched)}:tools/t.txt") == edit(5, "ours", edit(20, "amended")).strip()


async def test_a_conflict_changes_nothing_until_its_task_is_accepted(broker, places, tmp_path):
    app, client, sched = broker
    await opened(client, places)
    task(sched, {"api/a.txt": edit(5, "ours")})
    before = recorded(sched)
    places.commit("api", "a.txt", edit(5, "theirs"))
    tools = places.commit("tools", "u.txt", "u\n")
    (places.docs / "e.txt").write_text("e\n", encoding="utf-8", newline="\n")
    result = await sync(client)
    assert (result["outcome"], result["conflict_files"]) == ("conflict", ["api/a.txt"]) and recorded(sched) == before
    again = await sync(client)  # the folder's snapshot, the commit and the conflict are the same ones
    assert (again["sync_id"], again["baseline_commit"]) == (result["sync_id"], result["baseline_commit"])
    assert (await plan(client))["open_sync"]["conflict_files"] == ["api/a.txt"]
    first_docs = (await sched.fetch_sources(PID))[2]["tip"]

    # A newer sync is taken in while the conflict of the older one waits.
    sched.set_default_verification_commands(PID, [{"name": "ok", "cmd": "true", "required": True}])
    register_node(sched, "node-1", ["local-mock-1"])
    dispatched = await client.post(f"/api/live/projects/{PID}/sync/conflict-task",
                                   json={"sync_id": result["sync_id"], "target_agent": "local-mock-1"})
    assert dispatched.status_code == 200, dispatched.text
    spec = dispatched.json()["task"]
    assert set(spec["scope"]["paths"]) == {"api/a.txt", "tools/u.txt", "docs/e.txt"}
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
    manager = WorktreeManager(tmp_path / "repos", tmp_path / "worktrees")
    path, branch = manager.prepare_worktree(
        project_id=PID, remote_url=str(bare(sched)), task_id=spec["task_id"], attempt_no=1, agent_id="local-mock-1",
        base_commit=claim["task_spec"]["base_commit"],
    )
    merged, conflicts = GitWorkspace._merge_previous_attempt(path, claim["task_context"]["merge_base_update"], None)
    assert conflicts == ("api/a.txt",)
    (path / "api" / "a.txt").write_text(edit(5, "both"), encoding="utf-8", newline="\n")
    git(path, "add", "api/a.txt")
    head, pushed = manager.commit_and_push(wt_path=path, branch=branch, task_id=spec["task_id"], agent_id="local-mock-1", title="merge")
    report = make_report(claim, idempotency_key="resolve", verification_results=[passing_result("ok", "true")])
    report["git"].update(head_commit=head, pushed=pushed)
    sched.submit_report(report)
    assert recorded(sched) == before
    assert sched.accept_and_merge_task(project_id=PID, task_id=spec["task_id"], merge_strategy="squash")["merged"]
    done = await plan(client)  # settled when the plan is read
    assert done["open_sync"] is None
    _, commit, ref, taken = recorded(sched)
    assert commit == ref == result["baseline_commit"] and (taken["tools"], taken["docs"]) == (tools, first_docs)
    assert (await sync(client))["outcome"] == "up_to_date"
    # And the next sync stands on it.
    places.commit("api", "a.txt", edit(5, "theirs", edit(25, "more")))
    assert (await sync(client))["outcome"] == "merged"
    assert bgit(sched, "show", f"{integration(sched)}:api/a.txt") == edit(5, "both", edit(25, "more")).strip()


def pins(sched, conflict):
    return bgit(sched, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{conflict['pin_branch']}")


@pytest.mark.parametrize("way, name", [("committed", "api/a.txt"), ("committed", "tools/t.txt"), ("went_back", "tools/t.txt")])
async def test_a_conflict_the_operator_solved_at_the_source_is_over(broker, places, way, name):
    app, client, sched = broker
    # The plan never asks a host, so it sees that a change was undone only when every place is on this computer.
    job = await open_project(client, places.sources() if way == "committed" else places.sources()[1:])
    assert job["status"] == "DONE", job
    folder, file = name.split("/")
    task(sched, {name: edit(5, "ours")})
    places.commit(folder, file, edit(5, "theirs"))
    conflict = await sync(client)
    assert (conflict["outcome"], conflict["conflict_files"]) == ("conflict", [name]) and pins(sched, conflict)
    seen = await plan(client)
    assert seen["available"] and seen["open_sync"]["sync_id"] == conflict["sync_id"], "another sync is offered meanwhile"

    if way == "committed":
        places.commit(folder, file, edit(20, "elsewhere"))  # line 5 is as it was
        with sched.storage.transaction() as conn:  # times are kept in seconds, and a host is not asked by the plan
            conn.execute("UPDATE baseline_syncs SET folder_json = json_set(folder_json, '$.made_at', '2000-01-01T00:00:00Z')")
        assert (await sync(client))["outcome"] == "merged"
    else:
        git(places.tools, "reset", "-q", "--hard", "HEAD~1")
    done = await plan(client)
    assert done["open_sync"] is None and pins(sched, conflict) == ""
    assert sched.get_baseline_sync(PID, conflict["sync_id"])["status"] == "SUPERSEDED"


async def test_a_sync_that_finds_nothing_new_ends_a_conflict_too(broker, places):
    app, client, sched = broker
    await opened(client, places)
    task(sched, {"tools/t.txt": edit(5, "ours")})
    places.commit("tools", "t.txt", edit(5, "theirs"))
    conflict = await sync(client)
    # One found after the sources were looked at stays: they may have moved since.
    sched.drop_past_source_conflicts(PID, nothing_new="2000-01-01T00:00:00Z")
    assert sched.latest_open_sync(PID)["sync_id"] == conflict["sync_id"]
    git(places.tools, "reset", "-q", "--hard", "HEAD~1")
    assert (await sync(client))["outcome"] == "up_to_date"
    assert sched.latest_open_sync(PID) is None


async def test_a_conflict_an_agent_works_on_stays_until_its_task_ends(broker, places):
    app, client, sched = broker
    await opened(client, places)
    task(sched, {"tools/t.txt": edit(5, "ours")})
    places.commit("tools", "t.txt", edit(5, "theirs"))
    conflict = await sync(client)
    sched.set_default_verification_commands(PID, [{"name": "ok", "cmd": "true", "required": True}])
    register_node(sched, "node-1", ["local-mock-1"])
    task_id = sched.dispatch_sync_conflict_task(PID, conflict["sync_id"], target_agent="local-mock-1")["task"]["task_id"]
    git(places.tools, "reset", "-q", "--hard", "HEAD~1")
    sched.settle_baseline_syncs(PID)
    sched.drop_past_source_conflicts(PID, nothing_new="2100-01-01T00:00:00Z")
    assert sched.latest_open_sync(PID)["task"]["task_id"] == task_id and pins(sched, conflict)
    sched.cancel_task(project_id=PID, task_id=task_id, reason="not needed")
    sched.drop_past_source_conflicts(PID, nothing_new="2100-01-01T00:00:00Z")
    assert sched.latest_open_sync(PID) is None


async def test_an_older_conflict_resolved_later_does_not_take_the_record_back(broker, places):
    app, client, sched = broker
    await opened(client, places)
    items_ = [{"source_id": items(sched)["tools"]["source_id"], "commit": c} for c in ("1" * 40, "2" * 40)]
    with sched.storage.transaction() as conn:
        sched._record_folder_commit_in_tx(conn, PID, {"kind": "several", "made_at": "2100-01-02", "sources": items_[1:]}, "b" * 40)
        sched._record_folder_commit_in_tx(conn, PID, {"kind": "several", "made_at": "2100-01-01", "sources": items_[:1]}, "a" * 40)
    row = sched.storage.query_one('SELECT "commit" FROM project_sources WHERE project_id = ?', (PID,))
    assert row["commit"] == "b" * 40 and items(sched)["tools"]["taken_commit"] == "2" * 40


@pytest.mark.parametrize("passes", [True, False])
async def test_a_project_that_verifies_merges_records_a_sync_only_when_it_passed(broker, places, passes):
    app, client, sched = broker
    await opened(client, places)
    register_node(sched, "node-1", ["local-mock-1"])
    sched.set_post_merge_verification(PID, {"commands": [{"name": "ok", "cmd": "true", "required": True}]})
    work = task(sched, {"api/a.txt": edit(5, "ours")})
    before = recorded(sched)
    tools = places.commit("tools", "u.txt", "u\n")
    result = await sync(client)
    assert result["outcome"] == "verifying" and recorded(sched) == before
    assert "verified" in (await sync(client, status=409))["detail"]
    checks = [{"name": "ok", "passed": passes, "exit_code": 0 if passes else 1}]
    sched.complete_sync_check(diag_id=result["diag_id"], result={"status": "PASSED" if passes else "FAILED", "checks": checks})
    if not passes:
        assert recorded(sched) == before
        return
    head, commit, ref, taken = recorded(sched)
    assert parents(sched, PID, head) == [work, commit] and ref == commit == result["baseline_commit"] and taken["tools"] == tools


async def test_the_sync_ref_is_repaired_after_a_stop_between_the_record_and_the_ref(broker, places, monkeypatch):
    app, client, sched = broker
    await opened(client, places)
    task(sched, {"api/a.txt": edit(5, "ours")})
    old = bgit(sched, "rev-parse", SYNC_REF)
    places.commit("tools", "u.txt", "u\n")
    real = compose.move_ref

    def stopped(repo, ref, new, held):
        if ref == SYNC_REF or new is None:  # nor can it clean up; the sync itself has happened
            raise compose.GitFailed("git_failed", "stopped")
        real(repo, ref, new, held)

    monkeypatch.setattr(compose, "move_ref", stopped)
    assert (await sync(client))["outcome"] == "merged"
    row = sched.storage.query_one('SELECT "commit" FROM project_sources WHERE project_id = ?', (PID,))
    assert bgit(sched, "rev-parse", SYNC_REF) == old != row["commit"]
    monkeypatch.undo()
    places.commit("tools", "u.txt", "u2\n")
    assert (await sync(client))["outcome"] == "merged"
    _, commit, ref, _ = recorded(sched)
    assert ref == commit and parents(sched, PID, commit)[0] == row["commit"]  # made from the record, not the stale ref


async def test_work_merged_during_a_sync_is_not_lost(broker, places, monkeypatch):
    app, client, sched = broker
    await opened(client, places)
    places.commit("tools", "u.txt", "u\n")
    real, made = sched._make_sync_commit, []

    def slow(project_id, base, fetched):
        result = real(project_id, base, fetched)
        if not made:
            made.append(task(sched, {"api/a.txt": edit(5, "ours")}))
        return result

    monkeypatch.setattr(sched, "_make_sync_commit", slow)
    assert (await sync(client))["outcome"] == "merged"
    assert parents(sched, PID, integration(sched)) == [made[0], recorded(sched)[1]]


# ---------------------------------------------------------------- after a delivery


async def squash(sched, places, moved_first):
    """Our delivered line 5 comes back as one commit of the upstream, which then goes on next to it."""
    task(sched, {"api/a.txt": edit(5, "ours")})
    deliver(sched, "api")
    task(sched, {"api/a.txt": edit(6, "later", edit(5, "ours"))})
    if moved_first:
        places.commit("api", "a.txt", edit(30, "theirs"))
    text = edit(30, "theirs", edit(5, "ours")) if moved_first else edit(5, "ours")
    taken = places.commit("api", "a.txt", text)
    places.commit("api", "a.txt", edit(25, "goes on", text))
    return taken


@pytest.mark.parametrize("moved_first", [False, True])
async def test_work_the_upstream_squashed_is_no_conflict(broker, places, monkeypatch, moved_first):
    app, client, sched = broker
    await opened(client, places)
    taken = await squash(sched, places, moved_first)
    asked = []

    def merge_commit(project_id, source_id):
        asked.append(items(sched)["api"]["source_id"] == source_id)
        return taken

    # The delivery of several sources implements this one (it asks the host for the pull request's merge commit).
    monkeypatch.setattr(sched, "source_merge_commit", merge_commit, raising=False)
    result = await sync(client)
    assert result["outcome"] == "merged", result
    assert asked == ([True] if moved_first else [])  # only when Git cannot tell
    expected = edit(25, "goes on", edit(6, "later", edit(5, "ours")))
    assert bgit(sched, "show", f"{integration(sched)}:api/a.txt") == (edit(30, "theirs", expected) if moved_first else expected).strip()
    following = deliver(sched, "api")
    assert bgit(sched, "merge-base", following, items(sched)["api"]["taken_commit"]) == items(sched)["api"]["taken_commit"]
    asked.clear()
    assert (await sync(client))["outcome"] == "up_to_date" and asked == []


@pytest.mark.parametrize("named", [None, "f" * 40])
async def test_a_squash_that_cannot_be_proven_ends_as_an_ordinary_conflict(broker, places, monkeypatch, named):
    app, client, sched = broker
    await opened(client, places)
    await squash(sched, places, True)
    before = recorded(sched)
    monkeypatch.setattr(sched, "source_merge_commit", lambda *_: named, raising=False)
    result = await sync(client)
    assert (result["outcome"], result["conflict_files"]) == ("conflict", ["api/a.txt"]) and recorded(sched) == before


async def test_a_merged_pull_request_and_a_written_folder_are_no_conflict(broker, places):
    app, client, sched = broker
    await opened(client, places)
    places.docs.joinpath("d.txt").write_text(LINES, encoding="utf-8", newline="\n")
    await sync(client)
    task(sched, {"api/a.txt": edit(5, "ours"), "docs/d.txt": edit(5, "ours")})
    api, docs = deliver(sched, "api"), deliver(sched, "docs")
    (places.docs / "d.txt").write_text(edit(5, "ours"), encoding="utf-8", newline="\n")
    assert (await sync(client))["outcome"] == "up_to_date"  # the folder holds what was delivered
    task(sched, {"api/a.txt": edit(6, "later", edit(5, "ours")), "docs/d.txt": edit(6, "later", edit(5, "ours"))})
    git(places.api.work, "fetch", "-q", str(bare(sched)), api)
    git(places.api.work, "-c", "user.name=t", "-c", "user.email=t@example.test", "merge", "-q", "--no-ff", "-m", "pr", api)
    places.commit("api", "a.txt", edit(20, "theirs", edit(5, "ours")))
    (places.docs / "d.txt").write_text(edit(20, "theirs", edit(5, "ours")), encoding="utf-8", newline="\n")
    result = await sync(client)
    assert result["outcome"] == "merged", result
    expected = edit(20, "theirs", edit(6, "later", edit(5, "ours"))).strip()
    for name in ("api/a.txt", "docs/d.txt"):
        assert bgit(sched, "show", f"{integration(sched)}:{name}") == expected
    assert bgit(sched, "show", "-s", "--format=%P", items(sched)["docs"]["taken_commit"]) == docs


@pytest.mark.parametrize("status", ["PREPARING", "PUBLISHING", "PARTIAL"])
async def test_no_sync_while_a_delivery_is_open(broker, places, status):
    from test_source_items import open_delivery

    app, client, sched = broker
    await opened(client, places)
    open_delivery(sched, status, deadline_ts=None if status == "PARTIAL" else time.time() + 60)
    assert "delivery" in (await sync(client, status=409))["detail"]


# ---------------------------------------------------------------- timer rules


async def test_a_timer_rule_syncs_all_sources_first_and_does_not_start_on_a_failure(broker, places):
    app, client, sched = broker
    await opened(client, places)
    assert (await sched._timer_presync(PID))["status"] == "up_to_date"
    tools = places.commit("tools", "u.txt", "u\n")
    result = await sched._timer_presync(PID)
    assert (result["kind"], result["status"]) == ("several", "synced") and items(sched)["tools"]["taken_commit"] == tools
    task(sched, {"api/a.txt": edit(5, "ours")})
    places.commit("api", "a.txt", edit(5, "theirs"))
    result = await sched._timer_presync(PID)
    assert result["status"] == "blocked" and "api/a.txt" in result["detail"]
    places.tools.rename(places.tools.with_name("moved"))
    result = await sched._timer_presync(PID)
    assert result["status"] == "blocked" and "tools" in result["detail"] and "folder is not there" in result["detail"]
