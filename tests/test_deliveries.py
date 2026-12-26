"""Delivering a several-source project: local repositories, a GitHub made of bare repositories and an in-memory API,
and a plain folder. `fetch_sources` is the sync's method; a stand-in answers for it here."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest

from helpers import sample_project_cfg, sample_task
from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling import deliveries
from ma_broker.scheduling.deliveries import SYNC_REF, delivered_ref, without_home_paths
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.git_credentials import set_host_credential
from ma_core.serve import create_unified_app
from ma_git import compose
from ma_worker import dir_import
from test_delivery import make_repo, scan
from test_project_import import git

PID = "shop"
HEAD = "bswat/shop"
TOKEN = "ghp_" + "secretsecret" * 3
STAMP = compose.Stamp("BrainSwat", "brain@multi-agent.local", 1_700_000_000)
CHECKS = [{"name": "all", "cmd": "pytest", "required": True, "timeout_sec": 60}]
PASSED = {"status": "PASSED", "checks": [{"name": "all", "passed": True, "exit_code": 0}]}
WHO = ("-c", "user.name=t", "-c", "user.email=t@example.test")
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Hub:
    """GitHub: its repositories are bare ones on disk."""

    def __init__(self, root: Path) -> None:
        self.root, self.pulls, self.calls = root, [], []
        self.private: dict[str, bool | None] = {}
        self.broken: dict[tuple[str, str], int] = {}  # (method, end of the path) -> status
        self.loop_thread = threading.get_ident()

    def path(self, name: str) -> Path:
        return self.root / f"{name.replace('/', '--')}.git"

    def add(self, name: str, source: Path, *, private: bool = False) -> None:
        subprocess.run(["git", "clone", "-q", "--bare", str(source), str(self.path(name))], check=True)
        self.private[name] = private

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert threading.get_ident() != self.loop_thread, "the network is never used on the event loop"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        self.calls.append((request.method, request.url.path))
        for (method, end), status in self.broken.items():
            if request.method == method and request.url.path.endswith(end):
                return httpx.Response(status, json={"message": "no"})
        _, _, owner, repo, *rest = request.url.path.split("/", 4)
        name = f"{owner}/{repo}"
        if name not in self.private:
            return httpx.Response(404, json={"message": "Not Found"})
        rest = rest[0] if rest else ""
        if not rest:
            return httpx.Response(200, json={"private": self.private[name], "default_branch": "main"})
        if rest.startswith("compare/"):
            branch, _, commit = rest.removeprefix("compare/").partition("...")
            bare = ["git", "--git-dir", str(self.path(name))]
            if subprocess.run([*bare, "cat-file", "-e", commit], capture_output=True).returncode:
                return httpx.Response(404, json={"message": "Not Found"})
            has = subprocess.run([*bare, "merge-base", "--is-ancestor", commit, branch]).returncode == 0
            return httpx.Response(200, json={"status": "behind" if has else "ahead"})
        mine = [pull for pull in self.pulls if pull["repo"] == name]
        if rest == "pulls" and request.method == "GET":
            head = request.url.params["head"].partition(":")[2]
            return httpx.Response(200, json=[pull for pull in mine if pull["head"] == head and pull["state"] == "open"])
        if rest == "pulls":
            sent = json.loads(request.content)
            pull = {"repo": name, "number": len(mine) + 1, "state": "open", "merged": False, "merge_commit_sha": "e" * 40, **sent}
            pull["html_url"] = f"https://github.com/{name}/pull/{pull['number']}"
            self.pulls.append(pull)
            return httpx.Response(201, json=pull)
        pull = mine[int(rest.removeprefix("pulls/")) - 1]
        if request.method == "PATCH":
            pull.update(json.loads(request.content))
        return httpx.Response(200, json=pull)


class World:
    def __init__(self, app, root: Path, monkeypatch) -> None:
        self.app, self.root, self.sched, self.monkeypatch = app, root, app.state.scheduler, monkeypatch
        self.hub, self.moved, self.errors, self.runs = Hub(root / "hub"), set(), {}, 0
        self.hub.root.mkdir()
        self.bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        self.sched.delivery_http = httpx.MockTransport(self.hub.handle)
        real = self.sched._delivery_remote

        def remote(item, target):
            address = real(item, target)
            found = re.fullmatch(r"https://github\.com/(.+)\.git", address)
            return str(self.hub.path(found[1])) if found else address

        async def fetch_sources(_sched, project_id):
            return [{"source_id": item["source_id"], "folder": item["folder"], "tip": item["taken_commit"],
                     "taken_commit": item["taken_commit"], "moved": item["folder"] in self.moved,
                     "error": self.errors.get(item["folder"])} for item in self.sched.source_items(project_id)]

        monkeypatch.setattr(self.sched, "_delivery_remote", remote)
        monkeypatch.setattr(BrokerScheduler, "fetch_sources", fetch_sources, raising=False)

    # what a project is made of

    def connect(self) -> None:
        set_host_credential(self.sched.config.data_dir, "github.com", TOKEN)

    def repo(self, name: str, *, hub: str | None = None, private: bool = False) -> Path:
        """A local repository on branch main, with a clone of it on GitHub."""
        path = self.root / name
        make_repo(path)
        if hub:
            self.hub.add(hub, path, private=private)
            git(path, "remote", "add", "origin", f"https://github.com/{hub}.git")
        return path

    def folder(self, name: str = "docs") -> Path:
        path = self.root / name
        path.mkdir()
        (path / "a.md").write_bytes(b"one\r\n")
        (path / "old.md").write_bytes(b"old\n")
        return path

    def create(self, *places: dict, commands=CHECKS) -> dict[str, str]:
        """The project made of the places, as the composed import leaves it. Folder to source ID."""
        self.sched.register_project(
            {**sample_project_cfg(PID), "default_verification_commands": commands}, seed_repo=False,
        )
        git(self.bare, "config", "core.autocrlf", "false")
        items, heads = [], {}
        for number, place in enumerate(places):
            source_id = f"src-{number}{'0' * 9}"
            if place["kind"] == "folder":
                local = self.root / "imports"
                commit = dir_import.snapshot_directory(
                    place["path"], dir_import.load_import_settings(local), local, inside_repo=None)["commit"]
                git(self.bare, "fetch", "-q", str(dir_import.snapshot_repo(local, place["path"])), "refs/heads/preview")
            else:
                where = place.get("path") or str(self.hub.path(place["url"].partition("github.com/")[2].removesuffix(".git")))
                git(self.bare, "fetch", "-q", where, "main")
                commit = git(self.bare, "rev-parse", "FETCH_HEAD")
            heads[place["folder"]] = compose.lift(self.bare, compose.Source(source_id, place["folder"]), commit)
            items.append({**place, "source_id": source_id, "taken_commit": commit,
                          **({} if place["kind"] == "folder" else {"branch": "main"})})
        first = compose.compose(self.bare, heads, STAMP, "Start")
        git(self.bare, "update-ref", "refs/heads/import/main", first)
        self.sched.import_project_code(PID, expected_commit=first, source_items=items)
        self.sched.register_worker({"schema_version": "1.0", "node_id": "node-1", "host_os": "linux",
                                    "reported_at": utc_now_iso(), "executors": []})
        return {item["folder"]: item["source_id"] for item in self.sched.source_items(PID)}

    # what happens to it

    def work(self, title: str, files: dict[str, str | None]) -> str:
        """A finished batch with one accepted task that made these files (None: removed them)."""
        self.runs += 1
        run, task, copy = f"r{self.runs}", f"t{self.runs}", self.root / f"work-{self.runs}"
        self.sched.create_or_update_run(project_id=PID, run_id=run, title=f"Batch {self.runs}", goal="g")
        spec = sample_task(project_id=PID, run_id=run, task_id=task, title=title)
        spec["scope"] = {**spec["scope"], "paths": [f"{item['folder']}/**" for item in self.sched.source_items(PID)]}
        self.sched.submit_task_dag(project_id=PID, run_id=run, tasks=[spec])
        base = self.sched.get_project(PID)["integration_commit"]
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(self.bare), str(copy)], check=True)
        git(copy, "config", "core.autocrlf", "false")
        git(copy, "checkout", "-q", "-b", "task", base)
        for name, content in files.items():
            if content is None:
                git(copy, "rm", "-q", "-r", name)
            else:
                (copy / name).parent.mkdir(parents=True, exist_ok=True)
                (copy / name).write_bytes(content.encode())
        git(copy, "add", "-A")
        git(copy, *WHO, "commit", "-q", "-m", title)
        git(copy, "checkout", "-q", "-b", "merged", base)
        git(copy, *WHO, "merge", "-q", "--no-ff", "-m", f"Merge {title}", "task")
        commit = git(copy, "rev-parse", "HEAD")
        git(copy, "push", "-q", "origin", f"HEAD:refs/heads/edit-{run}")
        with self.sched.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'ACCEPTED', merge_commit = ? WHERE task_id = ?", (commit, task))
            conn.execute("UPDATE runs SET status = 'COMPLETED', finished_at = ? WHERE run_id = ?", (f"2026-01-01T00:00:{self.runs:02d}Z", run))
        self.sched.fast_forward_integration(PID, commit, "operator")
        return commit

    def sync(self, folder: str, tip: str, merge_commit: str | None = None) -> None:
        """Take a new tip of one GitHub source in, as the sync does it."""
        items = {item["folder"]: item for item in self.sched.source_items(PID)}
        source = {name: compose.Source(item["source_id"], name) for name, item in items.items()}
        self.git_fetch(items[folder], tip)
        heads = {name: compose.lift(self.bare, source[name], tip if name == folder else item["taken_commit"])
                 for name, item in items.items()}
        integration, contained = self.sched.get_project(PID)["integration_commit"], []
        if delivered := items[folder]["delivered_commit"]:
            joined = compose.join_delivered(self.bare, source[folder], integration, delivered, tip, STAMP, "Delivered",
                                            merge_commit=merge_commit)
            integration, contained = joined.integration, [joined.contained] if joined.contained else []
        old = self.sched._ref_commit(PID, SYNC_REF)
        previous = old or git(self.bare, "rev-list", "--max-parents=99", "--grep=^Start$", "-1", integration)
        made = compose.compose(self.bare, heads, STAMP, "Sync", previous=previous, contained=contained)
        copy = self.root / f"sync-{tip[:8]}"
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(self.bare), str(copy)], check=True)
        git(copy, "fetch", "-q", "origin", *(f"{sha}:refs/heads/{name}" for name, sha in (("ours", integration), ("sync", made))))
        git(copy, "checkout", "-q", "ours")
        git(copy, *WHO, "merge", "-q", "-m", "Sync", "sync")
        commit = git(copy, "rev-parse", "HEAD")
        git(copy, "push", "-q", "origin", f"HEAD:refs/heads/sync-{tip[:8]}")
        self.sched.fast_forward_integration(PID, commit, "operator")
        compose.move_ref(self.bare, SYNC_REF, made, old)
        with self.sched.storage.transaction() as conn:
            self.sched.record_source_taken_in_tx(conn, PID, items[folder]["source_id"], tip)

    def git_fetch(self, item: dict, tip: str) -> None:
        git(self.bare, "fetch", "-q", str(self.hub.path(item["url"].partition("github.com/")[2].removesuffix(".git"))), "main")
        assert git(self.bare, "rev-parse", "FETCH_HEAD") == tip

    def plan(self) -> dict:
        return self.sched.several_delivery_plan(PID)

    async def start(self, key: str = "k1") -> str:
        """Request a delivery and take it as far as its check."""
        delivery_id = (await self.sched.request_delivery(PID, key))["delivery_id"]
        await self.sched.advance_deliveries()
        return delivery_id

    def check(self, result: dict = PASSED) -> None:
        (diag,) = self.sched.storage.query_all(
            "SELECT n.diag_id FROM node_diagnostics n JOIN project_deliveries d ON d.diag_id = n.diag_id WHERE d.status = 'CHECKING'")
        self.sched.record_diagnostic_result(diag_id=diag["diag_id"], result=result)

    async def deliver(self, key: str = "k1") -> dict:
        delivery_id = await self.start(key)
        if self.view(delivery_id)["status"] == "CHECKING":
            self.check()
        await self.sched.advance_deliveries()
        return self.view(delivery_id)

    def view(self, delivery_id: str) -> dict:
        return self.sched.get_delivery(PID, delivery_id)

    def branch(self, where: Path | str, name: str = HEAD) -> str | None:
        found = subprocess.run(["git", "-C", str(where), "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
                               capture_output=True, text=True)
        return found.stdout.strip() or None

    def refs(self, where: Path | str) -> str:
        return git(Path(where), "for-each-ref")

    def our_refs(self) -> list[str]:
        """What a delivery keeps for itself while it is open."""
        return [name for name in git(self.bare, "for-each-ref", "--format=%(refname)").splitlines()
                if name.startswith("refs/bswat/deliveries/") or "/_verify/" in name]


@pytest.fixture
async def world(tmp_path, monkeypatch):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    yield World(app, tmp_path, monkeypatch)
    app.state.storage.close()


def three(world) -> dict[str, Path]:
    """A GitHub repository (private), a local repository without GitHub, and a plain folder."""
    world.connect()
    world.repo("api-origin", hub="acme/api", private=True)
    places = {"api": world.hub.path("acme/api"), "tools": world.repo("tools"), "docs": world.folder()}
    world.ids = world.create(
        {"folder": "api", "kind": "git_url", "url": "https://github.com/acme/api.git"},
        {"folder": "tools", "kind": "git_dir", "path": str(places["tools"])},
        {"folder": "docs", "kind": "folder", "path": str(places["docs"])},
    )
    return places


CHANGE = {"api/new.py": "api\n", "tools/new.py": "tools\n", "docs/new.md": "docs\n", "docs/old.md": None}


def states(view: dict) -> dict[str, str]:
    return {item["folder"]: item["state"] for item in view["items"]}


# ------------------------------------------------------------------ the whole way


async def test_a_change_across_three_kinds_of_places_is_checked_once_and_delivered(world, caplog):
    places = three(world)
    commit = world.work("Add the new files", CHANGE)
    plan = world.plan()
    assert (plan["kind"], plan["available"], plan["reason"]) == ("several", True, None)
    assert [(item["folder"], item["kind"], item["files"], item["commits"]) for item in plan["details"]["items"]] == [
        ("api", "pull_request", 1, 1), ("tools", "branch", 1, 1), ("docs", "write_back", 2, 1),
    ]
    before = {name: world.refs(places[name]) for name in ("api", "tools")}, scan(places["docs"])
    main, checkout = world.branch(places["tools"], "main"), git(places["tools"], "status", "--porcelain", "--branch")

    delivery_id = await world.start()
    assert world.view(delivery_id)["status"] == "CHECKING"
    assert ({name: world.refs(places[name]) for name in ("api", "tools")}, scan(places["docs"])) == before  # nothing left yet
    assert not world.hub.pulls
    diag = world.sched.storage.query_one("SELECT * FROM node_diagnostics WHERE kind = 'verify_merge'")
    payload = json.loads(diag["payload_json"])
    assert payload["commit"] == commit == world.branch(world.bare, payload["branch"]) and payload["commands"] == CHECKS
    await world.sched.advance_deliveries()
    assert world.view(delivery_id)["status"] == "CHECKING" and not world.hub.pulls  # only the result moves it

    world.check()
    await world.sched.advance_deliveries()
    view = world.view(delivery_id)
    assert (view["status"], states(view)) == ("DELIVERED", {"api": "DONE", "tools": "DONE", "docs": "DONE"}), view
    assert not view["can_retry"] and not view["can_cancel"] and world.our_refs() == []
    # The commits are the sources' own: they stand on their history and hold only their files.
    for name in ("api", "tools"):
        head = world.branch(places[name])
        assert git(places[name], "merge-base", "--is-ancestor", "main", head) == ""
        assert git(places[name], "ls-tree", "-r", "--name-only", head).split() == ["app.py", "new.py"]
        assert git(places[name], "log", "-1", "--format=%s", head) == "Add the new files"
        assert git(world.bare, "rev-parse", delivered_ref(world.ids[name])) == head
    assert world.branch(places["tools"], "main") == main
    assert git(places["tools"], "status", "--porcelain", "--branch") == checkout == "## main"
    assert scan(places["docs"]) == {"a.md": b"one\r\n", "new.md": b"docs\n"}

    (pull,) = world.hub.pulls
    assert (pull["repo"], pull["head"], pull["base"], pull["title"]) == ("acme/api", HEAD, "main", "Batch 1")
    assert "- Add the new files" in pull["body"] and "- tools\n- docs\n" in pull["body"]
    assert "- all (passed, exit code 0)" in pull["body"] and str(world.root) not in pull["body"]
    assert view["items"][0]["pr_url"] == pull["html_url"] and view["items"][0]["pr_number"] == 1

    event = world.sched.list_events_since(project_id=PID)[-1]
    assert (event["event_type"], event["payload"]["direction"], event["payload"]["outcome"]) == (
        "integration.synced", "delivery", "delivered")
    with world.sched.storage.transaction() as conn:
        rows = [tuple(row) for table in ("project_deliveries", "project_delivery_items", "events", "node_diagnostics")
                for row in conn.execute(f"SELECT * FROM {table}")]
    assert TOKEN not in repr(rows) + caplog.text + json.dumps([view, plan])

    # The next plan has nothing left, though the pull request is still open.
    plan = world.plan()
    assert (plan["available"], plan["reason_code"]) == (False, "nothing")
    assert {item["kind"] for item in plan["details"]["items"]} == {"unchanged"}


async def test_an_untouched_source_is_left_out(world):
    places = three(world)
    world.work("Only the tools", {"tools/new.py": "tools\n"})
    kinds = {item["folder"]: item["kind"] for item in world.plan()["details"]["items"]}
    assert kinds == {"api": "unchanged", "tools": "branch", "docs": "unchanged"}
    before = world.refs(places["api"]), scan(places["docs"])
    view = await world.deliver()
    assert (view["status"], states(view)) == ("DELIVERED", {"api": "UNCHANGED", "tools": "DONE", "docs": "UNCHANGED"})
    assert (world.refs(places["api"]), scan(places["docs"])) == before and not world.hub.calls


async def test_two_deliveries_in_a_row_go_to_the_same_branch_and_pull_request(world):
    places = three(world)
    world.work("First task", CHANGE)
    await world.deliver("k1")
    first = world.branch(places["api"])
    world.work("Second task", {"api/more.py": "more\n", "docs/new.md": "docs, again\n"})
    plan = world.plan()
    assert [(item["folder"], item["kind"], item["files"]) for item in plan["details"]["items"]] == [
        ("api", "pull_request", 1), ("tools", "unchanged", 0), ("docs", "write_back", 1)]
    view = await world.deliver("k2")
    assert (view["status"], states(view)) == ("DELIVERED", {"api": "DONE", "tools": "UNCHANGED", "docs": "DONE"}), view
    (pull,) = world.hub.pulls  # still the same one, and its text covers both
    assert (pull["title"], "- First task\n- Second task\n" in pull["body"]) == ("Batch 2", True)
    git(places["api"], "merge-base", "--is-ancestor", first, world.branch(places["api"]))
    assert (places["docs"] / "new.md").read_text(encoding="utf-8") == "docs, again\n"
    assert git(places["api"], "rev-parse", "main") == world.sched.source_item(PID, world.ids["api"])["taken_commit"]


@pytest.mark.parametrize("how", ["merge", "squash"])
async def test_after_the_pull_request_was_merged_and_synced_only_newer_work_is_left(world, how):
    places = three(world)
    world.work("First task", CHANGE)
    await world.deliver("k1")
    maintainer = world.root / "maintainer"
    subprocess.run(["git", "clone", "-q", str(places["api"]), str(maintainer)], check=True)
    git(maintainer, *WHO, "merge", "-q", *(["--no-ff", "-m", "Merge it"] if how == "merge" else ["--squash"]), f"origin/{HEAD}")
    if how == "squash":
        git(maintainer, *WHO, "commit", "-q", "-m", "Squashed")
    merged = git(maintainer, "rev-parse", "HEAD")
    (maintainer / "theirs.py").write_bytes(b"theirs\n")
    git(maintainer, "add", "-A")
    git(maintainer, *WHO, "commit", "-q", "-m", "Upstream goes on")
    git(maintainer, "push", "-q", "origin", "main")
    world.hub.pulls[0].update(state="closed", merged=True, merge_commit_sha=merged)
    merge_commit = await asyncio.to_thread(world.sched.source_merge_commit, PID, world.ids["api"])
    world.sync("api", git(maintainer, "rev-parse", "HEAD"), merge_commit)
    plan = world.plan()
    assert plan["reason_code"] == "nothing" and plan["details"]["warnings"] == [], plan
    world.work("Second task", {"api/second.py": "second\n"})
    (api, *_) = world.plan()["details"]["items"]
    assert (api["kind"], api["files"]) == ("pull_request", 1)
    view = await world.deliver("k2")
    assert view["status"] == "DELIVERED", view
    assert len(world.hub.pulls) == 2  # a new one, with the new work alone
    assert "- Second task\n" in world.hub.pulls[1]["body"] and "First task" not in world.hub.pulls[1]["body"]
    assert git(places["api"], "diff", "--name-only", f"main...{HEAD}") == "second.py"


async def test_work_that_undoes_a_delivery_still_waiting_is_a_change(world):
    places = three(world)
    world.work("Add it", {"tools/new.py": "tools\n"})
    await world.deliver("k1")
    world.work("Take it back", {"tools/new.py": None})
    (_, tools, _) = world.plan()["details"]["items"]
    assert (tools["kind"], tools["files"]) == ("branch", 1)
    assert (await world.deliver("k2"))["status"] == "DELIVERED"
    assert git(places["tools"], "ls-tree", "--name-only", HEAD) == "app.py"


async def test_a_rewritten_history_is_said_in_the_plan(world):
    places = three(world)
    world.work("Work", {"api/new.py": "x\n"})
    assert world.plan()["details"]["warnings"] == []
    rewriter = world.root / "rewriter"
    subprocess.run(["git", "clone", "-q", str(places["api"]), str(rewriter)], check=True)
    git(rewriter, *WHO, "commit", "-q", "--amend", "-m", "start, said better")
    git(rewriter, "push", "-q", "--force", "origin", "main")
    world.sync("api", git(rewriter, "rev-parse", "HEAD"))
    (warning,) = world.plan()["details"]["warnings"]
    assert "api" in warning and "rewritten" in warning
    assert (await world.deliver())["status"] == "DELIVERED"


async def test_the_answer_of_the_last_batch_check_is_used_again_and_a_failed_one_is_not(world):
    three(world)
    world.work("Work", CHANGE)
    delivery_id = await world.start("k1")
    world.check({"status": "FAILED", "checks": [{"name": "all", "passed": False, "exit_code": 1}]})
    await world.sched.advance_deliveries()
    view = world.view(delivery_id)
    assert view["status"] == "FAILED" and "all" in view["message"] and world.our_refs() == [] and not world.hub.pulls
    delivery_id = await world.start("k2")
    assert world.view(delivery_id)["status"] == "CHECKING"  # checked anew
    world.check()
    world.sched.cancel_delivery(PID, delivery_id)
    delivery_id = await world.start("k3")
    assert world.view(delivery_id)["status"] == "DELIVERED"  # the pass at this very commit still counts
    # Other commands are another check.
    world.work("More", {"tools/more.py": "x\n"})
    delivery_id = await world.start("k4")
    assert world.view(delivery_id)["status"] == "CHECKING"


@pytest.mark.parametrize("result, words", [
    ({"status": "PASSED", "checks": []}, "actually ran"),
    ({"status": "PASSED", "checks": [{"name": "all", "passed": True, "exit_code": None}]}, None),
    ({"status": "PASSED", "checks": [{"name": "other", "passed": True, "exit_code": 0}]}, None),
    ({"status": "PASSED"}, None),
    ({"status": "FAILED", "checks": [{"name": "all", "passed": True, "exit_code": 0}]}, None),
    ({"status": "FAILED", "checks": [], "environment_error": "no python"}, "no python"),
])
async def test_only_real_exit_codes_let_a_delivery_go_on(world, result, words):
    places = three(world)
    world.work("Work", CHANGE)
    before = world.refs(places["api"]), world.refs(places["tools"]), scan(places["docs"])
    delivery_id = await world.start()
    world.check(result)
    await world.sched.advance_deliveries()
    view = world.view(delivery_id)
    assert view["status"] == "FAILED" and (words is None or words in view["message"]), view["message"]
    assert (world.refs(places["api"]), world.refs(places["tools"]), scan(places["docs"])) == before


# ------------------------------------------------------------------ what stops it before anything is sent


async def test_the_plan_says_what_keeps_the_project_from_being_delivered(world):
    places = three(world)
    assert world.plan()["reason_code"] == "nothing"
    world.work("Work", CHANGE)

    def refused() -> tuple[str, str]:
        plan = world.plan()
        assert plan["available"] is False
        return plan["reason_code"], plan["reason"]

    with world.sched.storage.transaction() as conn:
        conn.execute("UPDATE runs SET status = 'ACTIVE'")
    assert refused()[0] == "run_open" and "Batch 1" in refused()[1]
    with world.sched.storage.transaction() as conn:
        conn.execute("UPDATE runs SET status = 'COMPLETED'")
        conn.execute("UPDATE projects SET config_json = json_remove(config_json, '$.default_verification_commands')")
    assert refused()[0] == "no_verification"
    world.sched.set_land_verification_commands(PID, [{"name": "opt", "cmd": "true", "required": False}])
    assert refused()[0] == "no_verification"
    world.sched.set_land_verification_commands(PID, CHECKS)
    assert world.plan()["available"]
    for status, code in (("VERIFYING", "sync_open"), ("CONFLICT", "sync_conflict"), ("SUPERSEDED", None)):
        with world.sched.storage.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO baseline_syncs (sync_id, project_id, kind, label, baseline_commit, pin_branch, status, created_at)"
                " VALUES ('s1', ?, 'several', 'x', 'c', 'p', ?, '2026-01-01T00:00:00Z')", (PID, status),
            )
        assert world.plan()["reason_code"] == code
    places["docs"].rename(world.root / "elsewhere")
    assert refused()[0] == "source" and "docs" in refused()[1]
    (world.root / "elsewhere").rename(places["docs"])
    world.work("Stray", {"README.md": "x\n"})
    assert refused()[0] == "stray" and "README.md" in refused()[1]


async def test_a_source_whose_every_file_a_task_removed_is_named_and_not_delivered(world):
    places = three(world)
    world.work("Work", CHANGE)
    before = world.refs(places["api"]), world.refs(places["tools"]), scan(places["docs"])
    # Known to the plan.
    good = world.plan()
    assert good["available"]
    delivery_id = (await world.sched.request_delivery(PID, "k1"))["delivery_id"]
    empty = world.work("Clear tools", {"tools": None})
    plan = world.plan()
    assert (plan["available"], plan["reason_code"]) == (False, "delivery_open")
    # And, for a commit that got past the plan, to the preparation.
    with world.sched.storage.transaction() as conn:
        conn.execute("UPDATE project_deliveries SET integration_commit = ?", (empty,))
    await world.sched.advance_deliveries()
    view = world.view(delivery_id)
    assert view["status"] == "FAILED" and "tools" in view["message"], view["message"]
    plan = world.plan()
    assert (plan["available"], plan["reason_code"]) == (False, "missing_folder") and "tools" in plan["reason"]
    assert "api" not in plan["reason"] and "docs" not in plan["reason"]
    assert (world.refs(places["api"]), world.refs(places["tools"]), scan(places["docs"])) == before and not world.hub.calls


async def test_a_source_that_moved_or_cannot_be_read_stops_the_delivery(world):
    three(world)
    world.work("Work", CHANGE)
    world.moved = {"api"}
    delivery_id = await world.start("k1")
    view = world.view(delivery_id)
    assert (view["status"], view["reason_code"]) == ("FAILED", "sources_moved") and "api" in view["message"]
    assert [bool(item["error"]) for item in view["items"]] == [item["folder"] == "api" for item in view["items"]], "it is marked"
    world.moved, world.errors = set(), {"tools": "the disk is asleep"}
    delivery_id = await world.start("k2")
    view = world.view(delivery_id)
    assert (view["status"], view["reason_code"]) == ("FAILED", None) and "the disk is asleep" in view["message"]
    assert view["items"][1]["error"] and world.our_refs() == []


@pytest.mark.parametrize("trouble", ["folder", "tools", "api", "login"])
async def test_one_place_that_is_not_ready_means_that_nothing_is_sent_anywhere(world, trouble):
    places = three(world)
    world.work("Work", CHANGE)
    if trouble == "folder":
        (places["docs"] / "a.md").write_bytes(b"one\n")
        (places["docs"] / "old.md").write_bytes(b"edited meanwhile\n")
    elif trouble == "tools":
        git(places["tools"], "checkout", "-q", "-b", HEAD)
    elif trouble == "api":
        reviewer = world.root / "reviewer"
        subprocess.run(["git", "clone", "-q", str(places["api"]), str(reviewer)], check=True)
        git(reviewer, "checkout", "-q", "-b", HEAD)
        git(reviewer, *WHO, "commit", "-q", "--allow-empty", "-m", "a reviewer's")
        git(reviewer, "push", "-q", "origin", HEAD)
    else:
        world.hub.broken = {("GET", "/repos/acme/api"): 401}
    before = world.refs(places["api"]), world.refs(places["tools"]), scan(places["docs"])
    delivery_id = await world.start()
    view = world.view(delivery_id)
    folder = {"folder": "docs", "login": "api"}.get(trouble, trouble)
    assert view["status"] == "FAILED" and folder in view["message"], view["message"]
    errors = {item["folder"]: item["error"] for item in view["items"] if item["error"]}
    assert list(errors) == [folder]
    # Files that are newer than the last sync: only a sync helps, and the page offers it.
    assert view["reason_code"] == ("sources_moved" if trouble == "folder" else None)
    if trouble == "folder":
        assert "old.md" in errors["docs"] and "a.md" in errors["docs"]
    assert (world.refs(places["api"]), world.refs(places["tools"]), scan(places["docs"])) == before
    assert not world.hub.pulls and world.our_refs() == []
    assert not world.sched.storage.query_all("SELECT 1 FROM node_diagnostics")  # not even checked


async def test_a_place_that_changed_during_the_check_still_means_that_nothing_is_sent(world):
    places = three(world)
    world.work("Work", CHANGE)
    before = world.refs(places["api"]), world.refs(places["tools"])
    delivery_id = await world.start()
    (places["docs"] / "new.md").write_bytes(b"the operator's own\n")
    world.check()
    await world.sched.advance_deliveries()
    view = world.view(delivery_id)
    assert view["status"] == "FAILED" and "new.md" in view["message"], view["message"]
    assert (world.refs(places["api"]), world.refs(places["tools"])) == before
    assert (places["docs"] / "new.md").read_text(encoding="utf-8") == "the operator's own\n"
    assert (places["docs"] / "old.md").exists()


# ------------------------------------------------------------------ part of it arrived


async def test_a_push_that_fails_after_the_first_leaves_a_part_and_a_retry_does_only_the_rest(world):
    places = three(world)
    commit = world.work("Work", CHANGE)
    delivery_id = await world.start()
    real = deliveries.push_commit

    def fails(repo, *, remote, dry_run, **kwargs):
        if remote == str(places["tools"]) and not dry_run:
            return {"outcome": "push_rejected", "reason": "remote rejected (pre-receive hook declined)"}
        return real(repo, remote=remote, dry_run=dry_run, **kwargs)

    world.monkeypatch.setattr(deliveries, "push_commit", fails)
    world.check()
    await world.sched.advance_deliveries()
    view = world.view(delivery_id)
    assert (view["status"], states(view)) == ("PARTIAL", {"api": "PUSHED", "tools": "FAILED", "docs": "PENDING"}), view
    assert view["can_retry"] and view["can_cancel"] and view["items"][1]["error"]
    assert "api" in view["message"] and "tools" in view["message"]
    pushed = world.branch(places["api"])
    assert pushed and not world.branch(places["tools"]) and not world.hub.pulls
    assert (places["docs"] / "old.md").exists()  # plain folders come last
    await world.sched.advance_deliveries()
    assert world.view(delivery_id)["status"] == "PARTIAL"  # nothing goes on by itself
    assert world.plan()["reason_code"] == "delivery_open" and world.plan()["details"]["open"]["delivery_id"] == delivery_id

    # The project goes on; the retry delivers what was checked.
    world.monkeypatch.setattr(deliveries, "push_commit", real)
    world.work("Later", {"api/later.py": "later\n", "tools/later.py": "later\n"})
    assert world.sched.retry_delivery(PID, delivery_id)["status"] == "PUBLISHING"
    assert world.sched.retry_delivery(PID, delivery_id)["status"] == "PUBLISHING"  # a second click
    await world.sched.advance_deliveries()
    view = world.view(delivery_id)
    assert (view["status"], view["integration_commit"]) == ("DELIVERED", commit), view
    assert world.branch(places["api"]) == pushed and len(world.hub.pulls) == 1
    assert "later.py" not in git(places["tools"], "ls-tree", "--name-only", world.branch(places["tools"]))
    attempts = world.sched.storage.query_all("SELECT attempts FROM project_delivery_items ORDER BY source_id")
    assert [row["attempts"] for row in attempts] == [2, 2, 1]  # api: its push, its pull request


async def test_a_task_is_undone_for_all_places_or_not_at_all(world):
    """F85: one commit takes it out of every folder; what one of its places got already keeps it whole."""
    places = three(world)
    world.work("Everywhere", CHANGE)
    world.work("Tools only", {"tools/more.py": "more\n"})
    assert world.sched.undo_task(PID, "t1", unchecked=True)["status"] == "DONE"
    kinds = {item["folder"]: item["kind"] for item in world.plan()["details"]["items"]}
    assert kinds == {"api": "unchanged", "tools": "branch", "docs": "unchanged"}
    world.sched.undo_task(PID, "t1", restore=True, unchecked=True)

    real = deliveries.push_commit

    def fails(repo, *, remote, dry_run, **kwargs):
        if remote == str(places["tools"]) and not dry_run:
            return {"outcome": "push_rejected", "reason": "remote rejected (pre-receive hook declined)"}
        return real(repo, remote=remote, dry_run=dry_run, **kwargs)

    world.monkeypatch.setattr(deliveries, "push_commit", fails)
    delivery_id = await world.start()
    world.check()
    await world.sched.advance_deliveries()
    assert states(world.view(delivery_id)) == {"api": "PUSHED", "tools": "FAILED", "docs": "PENDING"}
    assert "under way" in world.sched.undo_plan(PID, "t2")["reason"]
    world.sched.cancel_delivery(PID, delivery_id)
    assert "“api”" in world.sched.undo_plan(PID, "t1")["reason"], "a part of it is out"
    assert world.sched.undo_plan(PID, "t2")["available"], "its only place got nothing"
    with world.sched.storage.transaction() as conn:  # the push was cut off by a crash: it may have arrived
        conn.execute("UPDATE project_deliveries SET result_json = json_set(result_json, '$.uncertain', json_array(?))", (world.ids["tools"],))
    assert "“tools”" in world.sched.undo_plan(PID, "t2")["reason"]


async def test_a_pull_request_that_cannot_be_opened_keeps_the_branch_and_is_opened_on_retry(world):
    places = three(world)
    world.work("Work", CHANGE)
    world.hub.broken = {("POST", "/pulls"): 403}
    view = await world.deliver()
    assert (view["status"], states(view)) == ("PARTIAL", {"api": "PUSHED", "tools": "DONE", "docs": "PENDING"}), view
    pushed = world.branch(places["api"])
    # A reviewer already works on the branch that arrived: no reason to stop, and nothing of theirs is touched.
    reviewer = world.root / "reviewer"
    subprocess.run(["git", "clone", "-q", "-b", HEAD, str(places["api"]), str(reviewer)], check=True)
    git(reviewer, *WHO, "commit", "-q", "--allow-empty", "-m", "a reviewer's")
    git(reviewer, "push", "-q", "origin", HEAD)
    theirs = world.branch(places["api"])
    assert theirs != pushed
    world.hub.broken = {}
    world.sched.retry_delivery(PID, view["delivery_id"])
    await world.sched.advance_deliveries()
    view = world.view(view["delivery_id"])
    assert view["status"] == "DELIVERED" and world.branch(places["api"]) == theirs
    # The next delivery would have to write over the reviewer's commit: it says so and sends nothing.
    world.work("Next", {"api/next.py": "x\n", "tools/next.py": "x\n"})
    tools = world.branch(places["tools"])
    view = await world.deliver("k2")
    assert view["status"] == "FAILED" and HEAD in view["message"], view["message"]
    assert (world.branch(places["api"]), world.branch(places["tools"])) == (theirs, tools)


async def test_a_broker_that_stops_right_after_a_push_finds_it_again(world):
    places = three(world)
    world.work("Work", CHANGE)
    delivery_id = await world.start()
    world.check()
    real = BrokerScheduler._record_place

    class Stopped(BaseException):
        pass

    def stops(sched, *args, **kwargs):
        raise Stopped

    world.monkeypatch.setattr(BrokerScheduler, "_record_place", stops)
    with pytest.raises(Stopped):
        await world.sched._advance_delivery(delivery_id, PID)
    world.monkeypatch.setattr(BrokerScheduler, "_record_place", real)
    pushed = world.branch(places["api"])
    assert pushed and world.view(delivery_id)["status"] == "PUBLISHING" and states(world.view(delivery_id))["api"] == "PENDING"

    # Out of time before anybody went on: what may have arrived is not called "nothing".
    world.sched.reap_deliveries(now_ts=time.time() + 10_000)
    view = world.view(delivery_id)
    assert view["status"] == "PARTIAL" and "api" in view["message"], view["message"]
    world.sched.retry_delivery(PID, delivery_id)
    again = BrokerScheduler(world.sched.storage, world.sched.config)  # the Broker after its restart
    again.delivery_http, again._delivery_remote = world.sched.delivery_http, world.sched._delivery_remote
    await again.advance_deliveries()
    view = again.get_delivery(PID, delivery_id)
    assert view["status"] == "DELIVERED" and world.branch(places["api"]) == pushed and len(world.hub.pulls) == 1


async def test_a_write_back_that_was_cut_off_is_finished_by_a_retry(world):
    places = three(world)
    world.work("Work", CHANGE)
    real = world.sched.write_back_folder

    def cut_off(project_id, path, **kwargs):
        (Path(path) / "new.md").write_bytes(b"docs\n")  # the first file, then the disk is full
        raise OSError("no space")

    world.monkeypatch.setattr(world.sched, "write_back_folder", cut_off)
    view = await world.deliver()
    assert (view["status"], states(view)) == ("PARTIAL", {"api": "DONE", "tools": "DONE", "docs": "FAILED"}), view
    world.monkeypatch.setattr(world.sched, "write_back_folder", real)
    world.sched.retry_delivery(PID, view["delivery_id"])
    await world.sched.advance_deliveries()
    assert world.view(view["delivery_id"])["status"] == "DELIVERED"
    assert scan(places["docs"]) == {"a.md": b"one\r\n", "new.md": b"docs\n"}


async def test_a_folder_edited_after_the_pushes_is_not_overwritten(world):
    places = three(world)
    world.work("Work", CHANGE)
    real = world.sched._delivery_text

    def edited(*args):  # while the pull request is being opened
        (places["docs"] / "old.md").write_bytes(b"the operator's own\n")
        return real(*args)

    world.monkeypatch.setattr(world.sched, "_delivery_text", edited)
    view = await world.deliver()
    assert (view["status"], states(view)) == ("PARTIAL", {"api": "DONE", "tools": "DONE", "docs": "FAILED"}), view
    assert "old.md" in view["items"][2]["error"]
    assert scan(places["docs"]) == {"a.md": b"one\r\n", "old.md": b"the operator's own\n"}


# ------------------------------------------------------------------ cancelling, deadlines, repeated clicks


@pytest.mark.parametrize("state", ["PREPARING", "CHECKING", "PUBLISHING", "PARTIAL"])
async def test_a_delivery_can_be_cancelled_in_every_open_state(world, state):
    places = three(world)
    world.work("Work", CHANGE)
    if state == "PREPARING":
        delivery_id = (await world.sched.request_delivery(PID, "k1"))["delivery_id"]
    else:
        delivery_id = await world.start()
    if state == "PUBLISHING":
        world.check()
    if state == "PARTIAL":
        world.hub.broken = {("POST", "/pulls"): 403}
        world.check()
        await world.sched.advance_deliveries()
    assert world.view(delivery_id)["status"] == state
    before = world.refs(places["api"]), world.refs(places["tools"]), scan(places["docs"])
    view = world.sched.cancel_delivery(PID, delivery_id)
    assert view["status"] == "CANCELLED" and not view["can_cancel"] and view["finished_at"]
    assert world.sched.cancel_delivery(PID, delivery_id)["status"] == "CANCELLED"
    if state == "PARTIAL":
        assert "api" in view["message"] and "tools" in view["message"] and "docs" not in view["message"]
    if state == "CHECKING":  # the check's answer comes too late
        diag = world.sched.storage.query_one("SELECT * FROM node_diagnostics")
        assert diag["status"] == "FAILED"
        world.sched.record_diagnostic_result(diag_id=diag["diag_id"], result=PASSED)
    await world.sched.advance_deliveries()
    assert world.view(delivery_id)["status"] == "CANCELLED" and world.our_refs() == []
    assert (world.refs(places["api"]), world.refs(places["tools"]), scan(places["docs"])) == before  # nothing more, nothing undone
    assert world.sched.open_delivery(PID) is None
    assert world.plan()["available"] or state == "PARTIAL"


async def test_a_cancel_while_a_place_is_written_records_that_place_and_goes_no_further(world):
    places = three(world)
    world.work("Work", CHANGE)
    delivery_id = await world.start()
    real = world.sched._push_source
    seen = []

    def cancelled(project, item, target, entry, *, dry_run):
        real(project, item, target, entry, dry_run=dry_run)
        if not dry_run:
            seen.append(world.sched.cancel_delivery(PID, delivery_id))
            assert world.sched.delivery_in_flight(PID) and world.plan()["reason_code"] == "stopping"

    world.monkeypatch.setattr(world.sched, "_push_source", cancelled)
    world.check()
    await world.sched.advance_deliveries()
    (first,) = seen
    assert first["status"] == "CANCELLED" and "api" in first["message"]  # may have arrived
    view = world.view(delivery_id)
    assert (view["status"], states(view)["api"]) == ("CANCELLED", "PUSHED") and "api" in view["message"]
    assert world.branch(places["api"]) and not world.branch(places["tools"]) and not world.hub.pulls
    assert not world.sched.delivery_in_flight(PID)
    await world.sched.advance_deliveries()
    assert world.our_refs() == []


async def test_a_check_nobody_answers_ends_by_its_deadline(world):
    places = three(world)
    world.work("Work", CHANGE)
    delivery_id = await world.start()
    world.sched.reap_deliveries()
    assert world.view(delivery_id)["status"] == "CHECKING"
    world.sched.reap_deliveries(now_ts=time.time() + 86_400)
    view = world.view(delivery_id)
    assert view["status"] == "FAILED" and "node-1" in view["message"], view["message"]
    diag = world.sched.storage.query_one("SELECT diag_id, status FROM node_diagnostics")
    assert diag["status"] == "FAILED"
    world.sched.record_diagnostic_result(diag_id=diag["diag_id"], result=PASSED)  # too late
    await world.sched.advance_deliveries()
    assert world.view(delivery_id)["status"] == "FAILED" and not world.branch(places["api"]) and world.our_refs() == []


async def test_no_computer_to_check_on(world):
    three(world)
    world.work("Work", CHANGE)
    with world.sched.storage.transaction() as conn:
        conn.execute("UPDATE worker_nodes SET status = 'OFFLINE'")
    delivery_id = await world.start()
    view = world.view(delivery_id)
    assert view["status"] == "FAILED" and "computer" in view["message"], view["message"]


async def test_the_broker_moves_deliveries_on_by_itself(world):
    called = asyncio.Event()

    async def advance() -> None:
        called.set()

    world.monkeypatch.setattr(world.sched, "advance_deliveries", advance)
    async with world.app.router.lifespan_context(world.app):
        await asyncio.wait_for(called.wait(), 30)


async def test_the_routes_start_one_delivery_for_a_repeated_click_and_answer_in_words(world):
    three(world)
    url = f"/api/live/projects/{PID}"
    zh = {"X-BSwat-Lang": "zh"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url="http://localhost") as client:
        nothing = await client.post(f"{url}/deliveries", json={"idempotency_key": "k0"}, headers=zh)
        assert nothing.status_code == 409 and re.search("[\u4e00-\u9fff]", nothing.json()["detail"])
        world.work("Work", CHANGE)
        for bad in ({}, {"idempotency_key": ""}, {"idempotency_key": 7}, {"idempotency_key": "x" * 201}):
            assert (await client.post(f"{url}/deliveries", json=bad)).status_code == 400
        assert (await client.post("/api/live/projects/none/deliveries", json={"idempotency_key": "k"})).status_code == 404
        first = (await client.post(f"{url}/deliveries", json={"idempotency_key": "k1"})).json()["delivery"]
        again = (await client.post(f"{url}/deliveries", json={"idempotency_key": "k1"})).json()["delivery"]
        assert first["delivery_id"] == again["delivery_id"]
        other = await client.post(f"{url}/deliveries", json={"idempotency_key": "k2"})
        assert other.status_code == 409
        one = f"{url}/deliveries/{first['delivery_id']}"
        assert (await client.post(f"{one}/retry")).status_code == 409
        assert (await client.get(f"{url}/deliveries/dlv-none")).status_code == 404
        plan = (await client.get(f"{url}/delivery", headers=zh)).json()
        assert plan["details"]["open"]["delivery_id"] == first["delivery_id"] and plan["reason_code"] == "delivery_open"
        cancelled = (await client.post(f"{one}/cancel", headers=zh)).json()["delivery"]
        assert cancelled["status"] == "CANCELLED" and re.search("[\u4e00-\u9fff]", cancelled["message"])
        assert (await client.get(one)).json()["delivery"]["status"] == "CANCELLED"
        # The key of an ended delivery is not a new one.
        assert (await client.post(f"{url}/deliveries", json={"idempotency_key": "k1"})).json()["delivery"]["status"] == "CANCELLED"
        # Its project cannot be deleted while a step of it still writes.
        world.sched._busy_deliveries[first["delivery_id"]] = PID
        blockers = (await client.get(f"{url}/deletion")).json()["blockers"]
        assert "delivery_running" in [blocker["code"] for blocker in blockers]
        del world.sched._busy_deliveries[first["delivery_id"]]
    assert len(world.sched.storage.query_all("SELECT 1 FROM project_deliveries")) == 1


# ------------------------------------------------------------------ which place, and what is said there


def github_and_folder(world, *, connected=True, **values) -> tuple[Path, Path]:
    if connected:
        world.connect()
    local, docs = world.repo("app", hub="acme/app"), world.folder()
    world.ids = world.create({"folder": "app", "kind": "git_dir", "path": str(local), **values},
                             {"folder": "docs", "kind": "folder", "path": str(docs)})
    return local, docs


async def test_a_local_repository_whose_commits_github_has_gets_a_pull_request(world):
    local, _ = github_and_folder(world)
    world.work("Work", {"app/new.py": "x\n"})
    assert world.plan()["details"]["items"][0]["kind"] == "unknown"  # only GitHub can tell; the plan does not ask
    assert not world.hub.calls
    before = world.refs(local)
    view = await world.deliver()
    assert (view["status"], view["items"][0]["kind"]) == ("DELIVERED", "pull_request"), view
    assert world.branch(world.hub.path("acme/app")) and world.refs(local) == before


async def test_a_local_repository_with_commits_github_does_not_have_gets_a_local_branch(world):
    world.connect()
    local, docs = world.repo("app", hub="acme/app"), world.folder()
    git(local, *WHO, "commit", "-q", "--allow-empty", "-m", "not pushed yet")
    world.create({"folder": "app", "kind": "git_dir", "path": str(local)}, {"folder": "docs", "kind": "folder", "path": str(docs)})
    world.work("Work", {"app/new.py": "x\n"})
    remote, main = world.refs(world.hub.path("acme/app")), world.branch(local, "main")
    view = await world.deliver()
    (item, _) = view["items"]
    assert (view["status"], item["kind"], item["pr_url"]) == ("DELIVERED", "branch", None), view
    assert "acme/app" in item["reason"] and world.branch(local) and world.branch(local, "main") == main
    assert world.refs(world.hub.path("acme/app")) == remote and not world.hub.pulls


@pytest.mark.parametrize("case", ["not_connected", "no_access", "down"])
async def test_a_local_repository_github_does_not_open_for_us(world, case):
    local, _ = github_and_folder(world, connected=case != "not_connected")
    if case == "no_access":
        world.hub.private.clear()
    if case == "down":
        world.hub.broken = {("GET", "/repos/acme/app"): 503}
    world.work("Work", {"app/new.py": "x\n"})
    view = await world.deliver()
    if case == "down":  # not known is no reason to choose another place
        assert view["status"] == "FAILED" and not world.branch(local) and "app" in view["message"]
    else:
        assert (view["status"], view["items"][0]["kind"]) == ("DELIVERED", "branch"), view
        assert view["items"][0]["reason"] and world.branch(local)


async def test_two_sources_of_one_github_repository_are_refused(world):
    world.connect()
    local = world.repo("app", hub="acme/app")
    world.create({"folder": "app", "kind": "git_url", "url": "https://github.com/acme/app.git"},
                 {"folder": "copy", "kind": "git_dir", "path": str(local)})
    world.work("Work", {"app/new.py": "x\n", "copy/new.py": "y\n"})
    plan = world.plan()
    assert (plan["available"], plan["reason_code"]) == (False, "same_repository")
    assert "app" in plan["reason"] and "copy" in plan["reason"]


async def test_two_worktrees_of_one_local_repository_are_refused(world):
    local = world.repo("app")
    git(local, "worktree", "add", "-q", "-b", "side", str(world.root / "side"))
    git(world.root / "side", "checkout", "-q", "--detach")
    world.create({"folder": "app", "kind": "git_dir", "path": str(local)},
                 {"folder": "side", "kind": "git_dir", "path": str(world.root / "side")})
    world.work("Work", {"app/new.py": "x\n", "side/new.py": "y\n"})
    assert world.plan()["reason_code"] == "same_repository"


@pytest.mark.parametrize("api_private, web_private, words", [(True, False, "acme/api"), (False, False, None), (True, True, None)])
async def test_pull_requests_name_and_link_each_other_and_a_private_name_is_warned_of(world, api_private, web_private, words):
    world.connect()
    for name, private in (("api", api_private), ("web", web_private)):
        world.repo(f"{name}-origin", hub=f"acme/{name}", private=private)
    world.create(*({"folder": name, "kind": "git_url", "url": f"https://github.com/acme/{name}.git"} for name in ("api", "web")))
    home = str(Path.home())
    world.work(f"Fix {home}/web and C:\\Users\\User Lee\\x", {"api/new.py": "x\n", "web/new.py": "y\n"})
    (warning,) = world.plan()["details"]["warnings"]  # not known yet: the plan does not ask
    assert "may" in warning and not world.hub.calls
    delivery_id = await world.start()
    warnings = world.view(delivery_id)["warnings"]  # known, and said before anything is sent
    assert (len(warnings) == 1 and words in warnings[0]) if words else warnings == [], warnings
    world.check()
    await world.sched.advance_deliveries()
    bodies = {pull["repo"]: pull["body"] for pull in world.hub.pulls}
    assert "[acme/web](https://github.com/acme/web)" in bodies["acme/api"]
    assert "[acme/api](https://github.com/acme/api)" in bodies["acme/web"]
    assert "acme/api" not in bodies["acme/api"]
    assert all(home not in body and "Lee" not in body and "- Fix ~/web and ~\\x\n" in body for body in bodies.values()), bodies


@pytest.mark.parametrize("said, shown", [
    ("see /srv/work/app/src", "see app/src"), ("see /srv/work/app2/src", "see /srv/work/app2/src"),
    ("/home/alice/x and /Users/alice", "~/x and ~"), ("/mnt/c/Users/Ann/x", "~/x"), (r"C:\Users\User Lee\x", r"~\x"),
    ("D:/users/me", "~"), ("api/home/page and /homepage", "api/home/page and /homepage"),
    ("https://x.test/users/ann", "https://x.test/users/ann"),
])
def test_home_paths_never_get_into_a_pull_request(said, shown):
    assert without_home_paths(said, [("/srv/work/app", "app")]) == shown


async def test_the_merge_commit_of_the_last_pull_request(world):
    three(world)
    api, tools = world.ids["api"], world.ids["tools"]

    async def ask(source_id):
        return await asyncio.to_thread(world.sched.source_merge_commit, PID, source_id)

    assert await ask(api) is None
    world.work("Work", CHANGE)
    await world.deliver()
    assert await ask(api) is None  # open: GitHub's trial merge is no answer
    world.hub.pulls[0].update(merged=True, state="closed", merge_commit_sha="b" * 40)
    assert await ask(api) == "b" * 40
    assert await ask(tools) is None
    world.hub.broken = {("GET", "/pulls/1"): 500}
    assert await ask(api) is None
