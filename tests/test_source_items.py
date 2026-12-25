"""Several code sources in one project: the tables, the scheduler methods, what each one-source action answers, and
the `/sources` routes. No route creates such a project yet, so the tests import one through the scheduler."""

from __future__ import annotations

import json
import sqlite3
import subprocess

import httpx
import pytest

from helpers import sample_project_cfg
from ma_broker.scheduler import StateConflictError
from ma_broker.scheduling.source_items import MAX_FOLDER_NAME, check_folder_name, folder_key, new_source_id, propose_folder_name
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig
from ma_core.git_credentials import set_host_credential
from ma_core.serve import create_unified_app
from test_delivery import make_repo, scan
from test_project_import import git, record_node_source

PID = "shop"
NEW_TABLES = ("project_source_items", "project_deliveries", "project_delivery_items")
C1, C2 = "1" * 40, "2" * 40
PASSWORD = "hunter2"  # apart from the address: together they look like a mailbox to the export scan


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def app(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    yield app
    app.state.storage.close()


def browser(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


def compose(sched, pid=PID):
    """An empty project whose staging ref holds a commit, as the composed import will leave it."""
    sched.register_project(sample_project_cfg(pid), seed_repo=False)
    bare = sched.config.bare_repos_dir / f"{pid}.git"
    tree = subprocess.run(["git", "-C", str(bare), "mktree"], input="", capture_output=True, text=True, check=True)
    commit = git(bare, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit-tree", tree.stdout.strip(), "-m", "S0")
    git(bare, "update-ref", "refs/heads/import/main", commit)
    return commit


def places(tmp_path):
    """A local repository, a GitHub address and a plain folder."""
    make_repo(tmp_path / "tools")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("a\n", encoding="utf-8")
    return [
        {"folder": "api", "kind": "git_url", "url": "https://github.com/acme/api.git", "branch": "main", "taken_commit": C1},
        {"folder": "tools", "kind": "git_dir", "path": str(tmp_path / "tools"), "branch": "main", "taken_commit": C1},
        {"folder": "docs", "kind": "folder", "path": str(tmp_path / "docs"), "taken_commit": C1},
    ]


def import_several(sched, items, pid=PID):
    sched.import_project_code(pid, expected_commit=compose(sched, pid), source_items=items)
    return {item["folder"]: item["source_id"] for item in sched.source_items(pid)}


def open_delivery(sched, status="PARTIAL", delivery_id="d1", **values):
    row = {"delivery_id": delivery_id, "project_id": PID, "integration_commit": C1, "status": status,
           "created_at": "t", "updated_at": "t", **values}
    with sched.storage.transaction() as conn:
        conn.execute(f"INSERT INTO project_deliveries ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))


# ------------------------------------------------------------------ folder names


@pytest.mark.parametrize("name", ["api", "x" * MAX_FOLDER_NAME, "文档", ".dotfiles", "web app", "console", "com10", "a.b"])
def test_a_usable_folder_name_is_kept(name):
    assert check_folder_name(name, ["other"]) == name


@pytest.mark.parametrize("name", [
    "", "  ", None, "x" * (MAX_FOLDER_NAME + 1), "a/b", "a\\b", "c:", "a*", "a[1]", "a\nb", "a\u200db", "\ud800", ".", "..",
    "a.", "a ", " a", "-a", ".git", ".GIT", ".gitmodules", "git~1", "nul", "NUL.txt", "Com1", "lpt¹", "API",
])
def test_an_unusable_folder_name_is_refused_in_words(name):
    with pytest.raises(ValueError, match="[Ff]older|reserved"):
        check_folder_name(name, ["api"])


def test_names_that_differ_only_in_case_or_in_how_an_accent_is_written_are_the_same():
    with pytest.raises(ValueError, match="already"):
        check_folder_name("CAFE\u0301", ["café"])


@pytest.mark.parametrize("place, name", [
    ("https://github.com/acme/api.git", "api"), ("/home/me/api/", "api"), ("C:\\Users\\me\\Web App", "Web App"),
    ("/srv/shop/.git", "shop"), ("/srv/.github", "github"), ("/srv/nul", "src-nul"), ("/", "source"), ("", "source"),
    ("/srv/what? [new]", "what- -new"), ("/srv/" + "long" * 10, "long" * 6), ("/srv/文档", "文档"),
])
def test_a_name_is_proposed_from_a_path_or_an_address(place, name):
    assert propose_folder_name(place) == name == check_folder_name(name)


def test_a_proposed_name_is_unique_and_never_too_long():
    taken = []
    for _ in range(12):
        name = propose_folder_name("/srv/" + "Long" * 10 if len(taken) % 2 else "/srv/" + "long" * 10, taken)
        assert check_folder_name(name, taken) == name
        taken.append(name)
    assert len({folder_key(name) for name in taken}) == 12


# ------------------------------------------------------------------ tables


def objects(path):
    with sqlite3.connect(path) as conn:
        return {name: sql for name, sql in conn.execute("SELECT name, sql FROM sqlite_master")}


def test_a_database_of_the_previous_version_only_gains_the_tables(tmp_path):
    path = tmp_path / "broker.sqlite"
    BrokerStorage(path).close()
    with sqlite3.connect(path) as conn:
        for table in reversed(NEW_TABLES):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("INSERT INTO projects (project_id, name, config_json, created_at, updated_at) VALUES ('p', 'P', '{}', 't', 't')")
        conn.execute("INSERT INTO project_sources (project_id, kind, path, is_git, recorded_at) VALUES ('p', 'local_dir', '/p', 1, 't')")
        rows = [conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("projects", "project_sources")]
    before = objects(path)
    assert not set(NEW_TABLES) & set(before)
    for _ in range(2):  # the upgrade, then a later start
        BrokerStorage(path).close()
        after = objects(path)
        added = set(after) - set(before)
        assert set(NEW_TABLES) <= added
        assert {name for name in added if not name.startswith("sqlite_autoindex_")} == {
            *NEW_TABLES, "idx_source_items_folder", "idx_deliveries_open",
        }
        assert {name: after[name] for name in before} == before
        with sqlite3.connect(path) as conn:
            assert [conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("projects", "project_sources")] == rows


def test_the_tables_refuse_wrong_states(app, tmp_path):
    sched = app.state.scheduler
    ids = import_several(sched, places(tmp_path))
    other = import_several(sched, places(tmp_path / "other"), "other") if (tmp_path / "other").mkdir() is None else {}

    def refused(sql, *params):
        with pytest.raises(sqlite3.IntegrityError), sched.storage.transaction() as conn:
            conn.execute(sql, params)

    refused("UPDATE project_source_items SET folder = 'API', folder_key = 'api' WHERE source_id = ?", ids["docs"])
    refused("UPDATE project_source_items SET url = 'https://x/y' WHERE source_id = ?", ids["tools"])
    refused("UPDATE project_source_items SET target = 'branch' WHERE source_id = ?", ids["docs"])
    open_delivery(sched)
    with pytest.raises(sqlite3.IntegrityError):
        open_delivery(sched, "PREPARING", "d2", deadline_ts=1.0)
    with pytest.raises(sqlite3.IntegrityError):
        open_delivery(sched, "FAILED", "d3")  # ended without saying when
    open_delivery(sched, "FAILED", "d3", finished_at="t")
    # An item of a delivery is one of that project's own sources.
    refused("INSERT INTO project_delivery_items (delivery_id, source_id, project_id) VALUES ('d1', ?, 'shop')", other["api"])


# ------------------------------------------------------------------ scheduler methods


def test_the_sources_are_recorded_with_the_import_or_nothing_is(app, tmp_path):
    sched = app.state.scheduler
    items = places(tmp_path)
    commit = compose(sched)
    twice = [items[0], {**items[1], "folder": "API"}]
    same = [items[0], {**items[0], "folder": "again", "branch": "dev"}]
    secret = [items[1], {**items[0], "url": f"https://me:{PASSWORD}@github.com/acme/api.git"}]
    chosen = new_source_id()
    for bad in (items[:1], twice, same, secret, [items[1], {**items[2], "path": "docs"}],
                [items[0], {**items[2], "target": "branch"}], [items[1], {**items[0], "target": "main"}],
                [items[1], {**items[0], "source_id": "main"}], [{**i, "source_id": chosen} for i in items]):
        with pytest.raises(ValueError) as refused:
            sched.import_project_code(PID, expected_commit=commit, source_items=bad)
        assert PASSWORD not in str(refused.value)
        assert sched.get_project(PID)["integration_commit"] is None and sched.source_items(PID) == []
        assert sched.project_source(PID) is None
        assert "agent/integration" not in git(sched.config.bare_repos_dir / f"{PID}.git", "for-each-ref")
    with pytest.raises(ValueError, match="composed commit alone"):
        sched.import_project_code(PID, source_path=str(tmp_path / "tools"), source_items=items)

    # The import fetched this one under its ID before the project had any code.
    sched.import_project_code(PID, expected_commit=commit, source_items=[{**items[0], "source_id": chosen}, *items[1:]])
    assert sched.source_item(PID, chosen)["folder"] == "api"
    assert sched.get_project(PID)["integration_commit"] == commit
    source = sched.project_source(PID)
    assert set(source) == {"kind", "sources"} and source["kind"] == "several"
    assert [(s["folder"], s["kind"], s["branch"]) for s in source["sources"]] == [
        ("api", "git_url", "main"), ("tools", "git_dir", "main"), ("docs", "folder", None),
    ]


def test_taken_delivered_and_removed_are_recorded_in_the_callers_transaction(app, tmp_path):
    sched = app.state.scheduler
    ids = import_several(sched, places(tmp_path))

    def do(method, *args):
        with sched.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            getattr(sched, method)(conn, PID, *args)

    def commits(folder):
        item = sched.source_item(PID, ids[folder])
        return item["taken_commit"], item["delivered_commit"]

    do("record_source_taken_in_tx", ids["api"], C2)
    do("record_source_delivered_in_tx", ids["tools"], C2)
    do("record_source_delivered_in_tx", ids["docs"], C2)  # the folder holds it now
    assert (commits("api"), commits("tools"), commits("docs")) == ((C2, None), (C1, C2), (C2, C2))
    with pytest.raises(LookupError):
        do("record_source_taken_in_tx", "src-none", C2)
    with pytest.raises(ValueError):
        do("record_source_taken_in_tx", ids["api"], "main")

    open_delivery(sched)
    with pytest.raises(StateConflictError, match="not finished"):
        do("remove_source_item_in_tx", ids["docs"])
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE project_deliveries SET status = 'CANCELLED', finished_at = 't'")
    do("remove_source_item_in_tx", ids["docs"])
    do("remove_source_item_in_tx", ids["tools"])
    assert [i["folder"] for i in sched.source_items(PID)] == ["api"]
    assert len(sched.source_items(PID, include_removed=True)) == 3
    assert sched.project_source(PID)["kind"] == "several"
    with pytest.raises(LookupError):
        do("record_source_taken_in_tx", ids["docs"], C1)
    with pytest.raises(StateConflictError, match="last source"):
        do("remove_source_item_in_tx", ids["api"])
    with sched.storage.transaction() as conn:  # a removed source's folder name is free again
        conn.execute("UPDATE project_source_items SET folder = 'Docs', folder_key = 'docs' WHERE source_id = ?", (ids["api"],))


# ------------------------------------------------------------------ what works on one source


@pytest.mark.anyio
async def test_every_one_source_action_refuses_several_in_words_and_writes_nothing(app, tmp_path):
    sched = app.state.scheduler
    import_several(sched, places(tmp_path))
    before = {name: scan(tmp_path / name) for name in ("tools", "docs")}
    commit = sched.get_project(PID)["integration_commit"]
    url = f"/api/live/projects/{PID}"
    zh = {"X-BSwat-Lang": "zh"}
    async with browser(app) as client:
        for method, path, body in (
            ("POST", "integration/export", None), ("POST", "integration/land-main", None),
            ("POST", "integration/sync", {"branch": "main"}), ("PUT", "github-pr", {"enabled": True}),
            ("GET", "github-pr", None),
        ):
            answer = await client.request(method, f"{url}/{path}", json=body, headers=zh)
            assert answer.status_code == 409 and "几个地方" in answer.json()["detail"], (path, answer.text)
        for path in ("integration/export-to-node", "integration/sync-from-node", "upstream/sync", "upstream/push"):
            assert (await client.post(f"{url}/{path}")).status_code in (400, 409), path
        plan = (await client.get(f"{url}/delivery")).json()  # its own way of delivering: test_deliveries.py
        assert (plan["available"], plan["kind"], plan["run_id"]) == (False, "several", None) and plan["reason"]
        lag = (await client.get(f"{url}/integration/lag")).json()
        assert lag["available"] is False and "several places" in lag["reason"]
        assert (await client.get(f"{url}/folder")).json() == {"path": None, "can_open": False, "editor": None}
        opened = await client.post(f"{url}/folder/open", headers=zh)
        assert opened.status_code == 409 and "几个地方" in opened.json()["detail"]
        listed = (await client.get("/api/live/status")).json()["projects"][0]["source"]
        assert listed == sched.project_source(PID)

    for method in (sched.take_folder_snapshot, sched.write_back_local_directory):
        with pytest.raises(StateConflictError, match="several places"):
            method(PID)
    assert sched.local_write_back_blocked(PID) == []
    assert sched.pr_source_path(PID) == ""
    assert sched.pull_request_target(sched.get_project(PID))["available"] is False
    # Settings that would send the composed commits to one repository cannot get in by registering again either.
    for extra in ({"upstream": {"url": "https://github.com/acme/api.git", "branch": "main"}}, {"github_pr": {"enabled": True, "auto": True}}):
        with pytest.raises(StateConflictError):
            sched.register_project({**sample_project_cfg(PID), **extra})

    assert {name: scan(tmp_path / name) for name in before} == before
    assert sched.get_project(PID)["integration_commit"] == commit


# ------------------------------------------------------------------ the routes


async def sources(client, pid=PID):
    answer = await client.get(f"/api/live/projects/{pid}/sources")
    assert answer.status_code == 200, answer.text
    return answer.json()


@pytest.mark.anyio
async def test_each_source_says_what_delivery_does_there_and_why(app, tmp_path):
    sched = app.state.scheduler
    items = places(tmp_path)
    make_repo(tmp_path / "lib")
    git(tmp_path / "lib", "remote", "add", "origin", f"https://me:{PASSWORD}@github.com/acme/lib.git")
    items += [
        {"folder": "lib", "kind": "git_dir", "path": str(tmp_path / "lib"), "branch": "main", "taken_commit": C1},
        {"folder": "wiki", "kind": "git_url", "url": "https://git.example.com/wiki.git", "branch": "dev", "taken_commit": C1},
    ]
    ids = import_several(sched, items)
    async with browser(app) as client:
        answer = await sources(client)
        assert answer["several"] is True and [s["folder"] for s in answer["sources"]] == ["api", "tools", "docs", "lib", "wiki"]
        assert PASSWORD not in json.dumps(answer)

        def says(answer):
            return {s["folder"]: (s["delivery"]["kind"], s["delivery"]["available"], s["delivery"]["reason_code"])
                    for s in answer["sources"]}

        assert says(answer) == {
            "api": ("pull_request", False, "no_credential"), "tools": ("branch", True, "not_github"),
            "docs": ("write_back", True, "write_back"), "lib": ("branch", True, "not_connected"),
            "wiki": ("branch", False, "no_credential"),
        }
        assert all(s["delivery"]["reason"] for s in answer["sources"])
        set_host_credential(sched.config.data_dir, "github.com", token="ghp_" + "x" * 30)
        api, tools, docs, lib, _wiki = (await sources(client))["sources"]
        assert (api["delivery"]["kind"], api["delivery"]["available"]) == ("pull_request", True)
        assert (api["delivery"]["repository"], api["delivery"]["branch"], api["delivery"]["base"]) == ("acme/api", "bswat/shop", "main")
        # Only GitHub can say whether it has the local branch's commits.
        assert (lib["delivery"]["kind"], lib["delivery"]["reason_code"]) == ("unknown", "at_delivery")
        assert "acme/lib" in lib["delivery"]["reason"]
        assert tools["delivery"]["kind"] == "branch" and docs["pull_request"] is None

        off = await client.put(f"/api/live/projects/{PID}/sources/{ids['api']}/github-pr", json={"enabled": False})
        assert off.status_code == 200
        (tmp_path / "docs" / "a.md").unlink()
        (tmp_path / "docs").rmdir()
        now = says(await sources(client))
        assert now["api"] == ("branch", True, "pr_off") and now["docs"] == ("write_back", False, "missing")
        assert (await client.get("/api/live/projects/nope/sources")).status_code == 404


@pytest.mark.anyio
async def test_a_source_has_its_own_pull_request_setting_and_no_token_is_kept(app, tmp_path):
    sched = app.state.scheduler
    ids = import_several(sched, places(tmp_path))
    url = f"/api/live/projects/{PID}/sources"
    token = "ghp_" + "s" * 36
    async with browser(app) as client:
        saved = await client.put(f"{url}/{ids['api']}/github-pr", json={"enabled": True, "token_ref": "env:API_TOKEN"})
        assert saved.status_code == 200, saved.text
        assert saved.json()["github_pr"] == {"enabled": True, "auto": False, "repository": "", "token_ref_configured": True}
        assert saved.json()["source_id"] == ids["api"] and saved.json()["target"]["repository"] == "acme/api"
        # An edit that does not name the reference keeps it, as the project's own setting does.
        await client.put(f"{url}/{ids['api']}/github-pr", json={"enabled": True, "auto": True})
        assert sched.source_item(PID, ids["api"])["github_pr"] == {"enabled": True, "auto": True, "token_ref": "env:API_TOKEN"}
        assert sched.source_item(PID, ids["tools"])["github_pr"] is None
        shown = json.dumps(await sources(client)) + json.dumps((await client.get("/api/live/status")).json())
        assert "API_TOKEN" not in shown

        for body in ({"enabled": True, "token_ref": token}, {"enabled": True, "repository": token},
                     {"enabled": True, "token": token}, {"auto": True}):
            refused = await client.put(f"{url}/{ids['api']}/github-pr", json=body)
            assert refused.status_code == 400 and token not in refused.text, body
        assert (await client.put(f"{url}/{ids['docs']}/github-pr", json={"enabled": True})).status_code == 409
        for unknown in ("main", "src-none"):
            assert (await client.put(f"{url}/{unknown}/github-pr", json={"enabled": True})).status_code == 404
        await client.put(f"{url}/{ids['api']}/github-pr", json={})
        assert sched.source_item(PID, ids["api"])["github_pr"] is None
    for path in sched.config.data_dir.rglob("*"):
        assert not path.is_file() or path.name.endswith("-shm") or token.encode() not in path.read_bytes(), path


@pytest.mark.anyio
async def test_a_one_source_project_is_one_entry_that_says_what_deliver_does_today(app, tmp_path):
    sched = app.state.scheduler
    head = make_repo(tmp_path / "repo")
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "a.txt").write_text("a\n", encoding="utf-8")
    for pid, folder in (("repo", "repo"), ("plain", "plain")):
        sched.register_project(sample_project_cfg(pid), seed_repo=False)
        sched.import_project_code(pid, source_path=str(tmp_path / folder))
    sched.register_project({**sample_project_cfg("web"), "upstream": {"url": "https://github.com/acme/web.git", "branch": "dev"}})
    with sched.storage.transaction() as conn:
        conn.execute("INSERT INTO project_sources (project_id, kind, recorded_at) VALUES ('web', 'upstream', 't')")
    sched.register_project(sample_project_cfg("empty"), seed_repo=False)
    sched.register_project(sample_project_cfg(PID))
    record_node_source(sched)

    async with browser(app) as client:
        async def only(pid):
            answer = await sources(client, pid)
            (entry,) = answer["sources"]
            assert answer["several"] is False and entry["source_id"] == "main" and entry["delivery"]["reason"]
            plan = (await client.get(f"/api/live/projects/{pid}/delivery")).json()
            assert (entry["delivery"]["kind"], entry["delivery"]["available"]) == (plan["kind"], plan["available"])
            old = (await client.get(f"/api/live/projects/{pid}/github-pr")).json()
            assert entry["pull_request"] == {key: old[key] for key in ("github_pr", "target", "credential")}
            return entry

        repo = await only("repo")
        assert (repo["kind"], repo["path"], repo["branch"], repo["taken_commit"]) == (
            "git_dir", str(tmp_path / "repo"), "main", head)
        assert (repo["delivery"]["kind"], repo["delivery"]["base"]) == ("land", "main")
        (tmp_path / "repo" / "new.py").write_text("1\n", encoding="utf-8")
        git(tmp_path / "repo", "add", "new.py")
        git(tmp_path / "repo", "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "more")
        assert (await only("repo"))["taken_commit"] is None  # not brought in, and nothing says what was

        plain = await only("plain")
        assert (plain["kind"], plain["branch"], plain["delivered_commit"]) == ("folder", None, None)
        assert plain["taken_commit"] == sched.get_project("plain")["integration_commit"]
        assert plain["delivery"]["kind"] == "write_back"
        assert (await client.post("/api/live/projects/plain/integration/export")).status_code == 200
        assert (await only("plain"))["delivered_commit"] == plain["taken_commit"]

        web = await only("web")
        assert (web["kind"], web["url"], web["branch"]) == ("git_url", "https://github.com/acme/web.git", "dev")
        assert (web["delivery"]["kind"], web["delivery"]["repository"], web["delivery"]["base"]) == ("pull_request", "acme/web", "dev")
        node = await only(PID)
        assert (node["kind"], node["node_id"], node["delivery"]["kind"]) == ("git_dir", "laptop", "node_export")
        empty = await only("empty")
        assert (empty["kind"], empty["delivery"]["kind"]) == (None, None)

        # `main` is the project's own setting: the same rules, the same place, the same answer.
        new = await client.put("/api/live/projects/repo/sources/main/github-pr", json={"enabled": True, "repository": "acme/repo"})
        old = await client.get("/api/live/projects/repo/github-pr")
        assert new.status_code == 200 and new.json() == {**old.json(), "source_id": "main"}
        assert sched.get_project("repo")["config"]["github_pr"] == {"enabled": True, "repository": "acme/repo"}
        assert (await client.put("/api/live/projects/repo/github-pr", json={"enabled": False})).status_code == 200
        assert (await client.put("/api/live/projects/repo/sources/main/github-pr", json={"token_ref": "x"})).status_code == 400
        assert (await client.put("/api/live/projects/nope/sources/main/github-pr", json={"enabled": True})).status_code == 404


# ------------------------------------------------------------------ archiving and deletion


@pytest.mark.anyio
async def test_an_open_delivery_blocks_archiving_and_deletion(app, tmp_path):
    sched = app.state.scheduler
    import_several(sched, places(tmp_path))
    url = f"/api/live/projects/{PID}"
    async with browser(app) as client:
        open_delivery(sched)
        assert (await client.post(f"{url}/archive")).status_code == 409
        with sched.storage.transaction() as conn:  # archived all the same, as an older state might be
            conn.execute("UPDATE projects SET archived_at = 't'")
        refused = await client.post(f"{url}/delete", json={"project_id": PID})
        assert refused.status_code == 409 and "delivery_open" in refused.text
        assert (await client.post(f"{url}/archive", json={"archived": False})).status_code == 200

        with sched.storage.transaction() as conn:
            conn.execute("UPDATE project_deliveries SET status = 'DELIVERED', finished_at = 't'")
        assert (await client.post(f"{url}/archive")).status_code == 200
        assert sched.project_source(PID)["kind"] == "several"
        assert (await client.post(f"{url}/delete", json={"project_id": PID})).status_code == 200
    assert sched.source_items(PID, include_removed=True) == []
    assert (tmp_path / "docs" / "a.md").read_text(encoding="utf-8") == "a\n"
