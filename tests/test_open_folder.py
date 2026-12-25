"""Opening a folder as people have them: any branch, several repositories in one folder, dependencies without .gitignore."""

import subprocess

import httpx
import pytest

from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_worker import dir_import


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def repository(path, files, branch="main"):
    path.mkdir(parents=True)
    git(path, "init")
    git(path, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-m", "first")
    return path


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def studio(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "data"), auto_seed_project=False)
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            yield client, app
    finally:
        app.state.storage.close()


async def opened(client, path, **extra):
    return await client.post("/api/live/projects", json={"project_id": "shop", "source": "path", "path": str(path), **extra})


def files_of(app, project_id="shop"):
    sched = app.state.scheduler
    repo = sched.config.bare_repos_dir / f"{project_id}.git"
    listed = subprocess.run(
        ["git", "--git-dir", str(repo), "ls-tree", "-r", "--name-only", sched.get_project(project_id)["integration_commit"]],
        check=True, capture_output=True, text=True,
    ).stdout
    return listed.split()


@pytest.mark.anyio
async def test_the_checked_out_branch_is_opened(studio, tmp_path):
    client, app = studio
    made = (await opened(client, repository(tmp_path / "old", {"a.js": "1"}, "master"))).json()
    assert "import_error" not in made
    assert made["project"]["config"]["git"]["protected_branches"][0] == "master"
    assert files_of(app) == ["a.js"]


@pytest.mark.anyio
async def test_a_folder_that_cannot_be_opened_leaves_no_project(studio, tmp_path):
    client, app = studio
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init")
    head = repository(tmp_path / "head", {"a": "1"})
    git(head, "checkout", "--detach")
    for path, word in ((empty, "no commits"), (head, "not on a branch"), (tmp_path / "gone", "no such folder")):
        answer = await opened(client, path)
        assert answer.status_code == 400 and word in answer.json()["detail"]
    assert app.state.scheduler.get_project("shop") is None


@pytest.mark.anyio
async def test_several_repositories_are_never_opened_as_an_empty_project(studio, tmp_path):
    client, app = studio
    folder = tmp_path / "work"
    web = repository(folder / "web", {"a.js": "1", ".gitignore": "dist/\n", "gone.js": "1"})
    repository(folder / "services" / "api", {"b.py": "2", "deep/c d.py": "3"})
    (folder / "readme.md").write_text("hello", encoding="utf-8")
    (web / "dist").mkdir()
    (web / "dist" / "out.js").write_text("built", encoding="utf-8")
    (web / "new.js").write_text("not committed yet", encoding="utf-8")
    (web / "gone.js").unlink()

    refused = await opened(client, folder)
    assert refused.status_code == 409
    assert refused.json()["detail"]["repositories"] == ["services/api", "web"]
    assert app.state.scheduler.get_project("shop") is None

    before = git(web, "rev-parse", "HEAD"), git(web, "status", "--porcelain")
    made = (await opened(client, folder, repositories="together")).json()
    assert "import_error" not in made
    held = subprocess.run(
        ["git", "--git-dir", str(app.state.scheduler.config.bare_repos_dir / "shop.git"), "ls-tree", "-r", "-z", "--name-only",
         made["project"]["integration_commit"]], check=True, capture_output=True, text=True,
    ).stdout.split("\0")
    assert [name for name in held if name] == [
        "readme.md", "services/api/b.py", "services/api/deep/c d.py", "web/.gitignore", "web/a.js", "web/new.js",
    ]
    assert (git(web, "rev-parse", "HEAD"), git(web, "status", "--porcelain")) == before

    # A later sync reads the repositories again: nothing changed, then one file did.
    sched = app.state.scheduler
    assert sched.take_folder_snapshot("shop", pin=False)["changed"] is False
    (web / "a.js").write_text("2", encoding="utf-8")
    assert sched.take_folder_snapshot("shop", pin=False)["changed"] is True


def test_finished_work_goes_back_into_each_repository(tmp_path):
    folder = tmp_path / "work"
    web = repository(folder / "web", {"a.js": "1"})
    api = repository(folder / "api", {"b.py": "2"})
    root = tmp_path / "root"
    root.mkdir()
    settings = dir_import.load_import_settings(root)
    taken = dir_import.snapshot_directory(str(folder), settings, root, inside_repo=None, include_nested=True)
    work = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "-b", "preview", str(dir_import.snapshot_repo(root, str(folder))), str(work)], check=True)
    (work / "web" / "a.js").write_text("changed", encoding="utf-8")
    (work / "api" / "new.py").write_text("new", encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-m", "work")
    dir_import.export_to_directory(
        str(folder), root, git(work, "rev-parse", "HEAD"), taken["commit"], str(work), "refs/heads/preview", {},
    )
    assert git(web, "status", "--porcelain") == "M a.js"
    assert git(api, "status", "--porcelain") == "?? new.py"


@pytest.mark.anyio
async def test_dependencies_stay_out_without_a_gitignore(studio, tmp_path):
    client, app = studio
    folder = tmp_path / "plain"
    (folder / "node_modules" / "left-pad").mkdir(parents=True)
    (folder / "node_modules" / "left-pad" / "index.js").write_text("x", encoding="utf-8")
    (folder / "index.js").write_text("x", encoding="utf-8")
    assert "import_error" not in (await opened(client, folder)).json()
    assert files_of(app) == ["index.js"]


@pytest.mark.anyio
async def test_key_files_are_said_before_a_folder_is_opened_and_stay_out(studio, tmp_path):
    client, app = studio
    folder = tmp_path / "plain"
    for name in ("index.js", ".aws/credentials", "web/id_rsa"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("x", encoding="utf-8")
    asked = await opened(client, folder)
    assert (asked.status_code, asked.json()["detail"]["code"]) == (409, "key_files")
    assert asked.json()["detail"]["files"] == [".aws/", "web/id_rsa"]
    assert app.state.scheduler.get_project("shop") is None
    made = (await opened(client, folder, key_files="left_out")).json()
    assert made["import"]["snapshot"]["key_file_count"] == 2
    assert files_of(app) == ["index.js"]

    # With several places it is a note beside the place.
    checked = await client.post("/api/live/source-imports/check", json={"places": [{"place": str(folder)}]}, headers={"X-BSwat-Lang": "zh"})
    assert any("web/id_rsa" in note and "不带进项目" in note for note in checked.json()["places"][0]["warnings"])


@pytest.mark.anyio
async def test_the_home_folder_and_whole_drives_are_refused_everywhere(studio, tmp_path, monkeypatch):
    client, app = studio
    home = tmp_path / "home"
    repository(home / "shop", {"a": "1"})
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for path in (home, tmp_path, tmp_path.anchor):
        for extra in ({}, {"branch": "main"}, {"repositories": "together"}):
            refused = await opened(client, path, **extra)
            assert refused.status_code == 400 and "not one project" in refused.json()["detail"], (path, extra)
        checked = (await client.post("/api/live/source-imports/check", json={"places": [{"place": str(path)}]})).json()
        assert "not one project" in checked["places"][0]["error"]
        assert (await client.get("/api/live/folders", params={"path": str(path)})).json()["wide"] is True
    assert app.state.scheduler.get_project("shop") is None
    assert (await client.get("/api/live/folders", params={"path": str(home / "shop")})).json()["wide"] is False
    assert (await opened(client, home / "shop")).status_code == 200


@pytest.mark.anyio
async def test_uncommitted_work_is_counted_when_a_repository_is_opened_and_beside_the_newest_code(studio, tmp_path):
    client, _ = studio
    repo = repository(tmp_path / "shop", {"a.js": "1", "b.js": "1"})
    (repo / "a.js").write_text("2", encoding="utf-8")
    (repo / "new.js").write_text("x", encoding="utf-8")
    before = (repo / ".git" / "index").stat().st_mtime_ns
    assert (await opened(client, repo)).json()["uncommitted"] == 2
    assert "uncommitted" not in (await client.get("/api/live/projects/shop/sync")).json()["details"]
    asked = (await client.get("/api/live/projects/shop/sync", params={"changes": "true"})).json()
    assert (asked["reason_code"], asked["details"]["uncommitted"]) == ("up_to_date", 2)
    assert (repo / ".git" / "index").stat().st_mtime_ns == before


@pytest.mark.anyio
async def test_folders_can_be_browsed(studio, tmp_path):
    client, _ = studio
    repository(tmp_path / "here" / "shop", {"a": "1"})
    (tmp_path / "here" / "notes").mkdir()
    (tmp_path / "here" / "secret.txt").write_text("x", encoding="utf-8")
    seen = (await client.get("/api/live/folders", params={"path": str(tmp_path / "here")})).json()
    assert seen["folders"] == [{"name": "notes", "git": False}, {"name": "shop", "git": True}]
    assert seen["parent"] == str(tmp_path) and seen["git"] is False
    assert (await client.get("/api/live/folders", params={"path": "relative"})).status_code == 400


@pytest.mark.anyio
async def test_everyone_starts_at_the_workbench_when_it_is_built(studio, tmp_path, monkeypatch):
    client, _ = studio
    static = tmp_path / "static"
    (static / "app").mkdir(parents=True)
    (static / "index.html").write_text("classic", encoding="utf-8")
    monkeypatch.setattr("ma_core.serve.STATIC_DIR", static)
    assert (await client.get("/")).status_code == 200  # a source checkout without the build: the classic page
    (static / "app" / "index.html").write_text("workbench", encoding="utf-8")
    answer = await client.get("/")
    assert answer.status_code == 307 and answer.headers["location"] == "/app/"
    assert (await client.get("/index.html")).status_code == 200


@pytest.mark.anyio
async def test_opening_a_folder_again_changes_nothing_for_its_first_project(studio, tmp_path):
    client, app = studio
    folder = tmp_path / "work"
    folder.mkdir()
    (folder / "a.txt").write_text("1", encoding="utf-8")
    assert "import_error" not in (await opened(client, folder)).json()
    repository(folder / "web", {"b.js": "1"})
    second = {"project_id": "other", "source": "path", "path": str(folder), "repositories": "together"}
    assert "import_error" not in (await client.post("/api/live/projects", json=second)).json()
    sched = app.state.scheduler
    assert sched.take_folder_snapshot("shop", pin=False)["changed"] is False
    assert sched.take_folder_snapshot("other", pin=False)["changed"] is False


def test_a_folder_imported_before_directories_were_left_out_keeps_them(tmp_path):
    folder, root = tmp_path / "old", tmp_path / "root"
    (folder / "venv").mkdir(parents=True)
    (folder / "venv" / "mine.txt").write_text("x", encoding="utf-8")
    root.mkdir()
    settings = dir_import.load_import_settings(root)
    dir_import.snapshot_directory(str(folder), settings, root, inside_repo=None)
    repo = dir_import.snapshot_repo(root, str(folder))
    # As an older version made it: the file is in the project and the commit says nothing about how it was read.
    blob = git(repo, "hash-object", "-w", str(folder / "venv" / "mine.txt"))
    inner = subprocess.run(["git", "-C", str(repo), "mktree"], input=f"100644 blob {blob}\tmine.txt\n".encode(),  # as text, Windows would add a CR
                           capture_output=True, check=True).stdout.decode().strip()
    tree = subprocess.run(["git", "-C", str(repo), "mktree"], input=f"040000 tree {inner}\tvenv\n".encode(),
                          capture_output=True, check=True).stdout.decode().strip()
    old = git(repo, "commit-tree", tree, "-m", "Import of old")
    assert dir_import.snapshot_directory(str(folder), settings, root, inside_repo=None, parent=old)["changed"] is False
