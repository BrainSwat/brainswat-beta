"""F60: import a project from a directory on a Worker node (preview, confirm, push, adopt)."""

from __future__ import annotations

import asyncio
import json
import ntpath
import os
import posixpath
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from helpers import sample_project_cfg

from ma_broker.scheduler import BrokerScheduler, StateConflictError
from ma_broker.scheduling.node_imports import IMPORT_OPERATION_DEADLINE_SEC, IMPORT_OPERATION_MAX_SEC, SYNC_REF
from ma_broker.server import create_broker_app
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_worker import dir_import
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.dir_import import (
    ImportRefused,
    check_import_path,
    export_to_node_directory,
    key_file,
    key_files_in,
    load_import_settings,
    preview_import,
    push_import,
    snapshot_directory,
    snapshot_repo,
    sync_from_node_directory,
    too_wide,
)


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=cwd, check=True,
        capture_output=True, text=True,
    ).stdout.strip()


def _tree_state(root: Path) -> dict[str, tuple[int, int]]:
    """Every entry under `root` with its size and modification time, to prove a preview wrote nothing there."""
    return {
        str(path.relative_to(root)): (path.lstat().st_size, path.lstat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
    }


@pytest.mark.parametrize(
    ("pathmod", "raw", "links", "roots", "expected"),
    [
        (posixpath, "/home/me/app", {}, ["/home/me"], "/home/me/app"),
        (posixpath, "/srv/data", {}, ["/srv/data"], "/srv/data"),
        (posixpath, "/home/me/../other/app", {}, ["/home/me"], "outside_roots"),
        (posixpath, "/home/me/link", {"/home/me/link": "/etc"}, ["/home/me"], "outside_roots"),
        (posixpath, "/home/user/app", {}, ["/home/u"], "outside_roots"),  # a name prefix is not a parent
        (posixpath, "/srv/data/app", {}, ["/home/me", "/srv/data"], "/srv/data/app"),
        (posixpath, "app", {}, ["/home/me"], "not_absolute"),
        (posixpath, "/home/me/.ma/repos", {}, ["/home/me"], "worker_data"),
        (posixpath, "/home/me", {}, ["/home/me"], "worker_data"),  # it contains the Worker's data directory
        (ntpath, "c:/users/ME/app", {}, ["C:\\Users\\me"], "c:\\users\\ME\\app"),
        (ntpath, "D:\\work\\app", {}, ["C:\\Users\\me"], "outside_roots"),
        (ntpath, "D:\\work\\app", {}, ["D:\\"], "D:\\work\\app"),
        (ntpath, "\\work\\app", {}, ["C:\\"], "not_absolute"),
        (ntpath, "C:\\Users\\me\\junction", {"C:\\Users\\me\\junction": "C:\\Windows"}, ["C:\\Users\\me"], "outside_roots"),
    ],
)
def test_the_import_path_check_resolves_first_and_keeps_to_the_allowed_roots(pathmod, raw, links, roots, expected):
    worker_root = "/home/me/.ma" if pathmod is posixpath else "C:\\ma"

    def realpath(path: str) -> str:
        normal = pathmod.normpath(path)
        return links.get(normal, normal)

    if expected in ("outside_roots", "not_absolute", "worker_data"):
        with pytest.raises(ImportRefused) as refused:
            check_import_path(raw, roots, worker_root, pathmod=pathmod, realpath=realpath, settings_file="import.json")
        assert refused.value.code == expected
        if expected == "outside_roots":
            assert "import.json" in refused.value.reason  # says where to allow it
    else:
        assert check_import_path(raw, roots, worker_root, pathmod=pathmod, realpath=realpath) == expected


@pytest.mark.parametrize(("pathmod", "path", "wide"), [
    (posixpath, "/home/me", True), (posixpath, "/home/me/", True), (posixpath, "/home", True), (posixpath, "/", True),
    (posixpath, "/home/me/code/..", True), (posixpath, "/home/me/link", True),  # a link back to the home folder
    (posixpath, "/home/me/code", False), (posixpath, "/home/" + "melanie", False), (posixpath, "/srv/shop", False),
    (posixpath, "/mnt/c", True), (posixpath, "/mnt/c/Users/me", True), (posixpath, "/mnt/c/Users/me/shop", False),
    (posixpath, "/mnt/data", False),
    (ntpath, "C:\\Users\\ME", True), (ntpath, "c:/users", True), (ntpath, "C:\\", True), (ntpath, "D:\\", True),
    (ntpath, "D:\\shop", False), (ntpath, "C:\\Users\\me\\shop", False),
])
def test_a_home_folder_or_a_whole_drive_is_never_one_project(pathmod, path, wide):
    def realpath(some: str) -> str:
        normal = pathmod.normpath(some)
        return "/home/me" if normal == "/home/me/link" else normal

    home = "/home/me" if pathmod is posixpath else "C:\\Users\\me"
    assert too_wide(path, pathmod=pathmod, realpath=realpath, home=home) is wide


def test_a_node_refuses_its_home_folder_as_a_project(node, monkeypatch):
    home, worker = node
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    with pytest.raises(ImportRefused) as refused:
        preview_import(str(home), worker)
    assert refused.value.code == "too_wide"


@pytest.mark.parametrize(("rel", "key"), [
    (".ssh/config", ".ssh/"), ("backup/.AWS/credentials", "backup/.AWS/"), (".gnupg/a/b", ".gnupg/"), (".ssh", ".ssh"),
    (".claude/.credentials.json", ".claude/.credentials.json"), (".claude/projects/x/y.jsonl", ".claude/projects/"),
    (".codex/auth.json", ".codex/auth.json"), ("certs/Server.PEM", "certs/Server.PEM"), ("deploy/id_ed25519", "deploy/id_ed25519"),
    # a project's own: settings and commands of its agents, a public key, code whose name only begins like a key
    (".claude/settings.json", None), (".claude/commands/test.md", None), (".codex/config.toml", None),
    ("id_rsa.pub", None), ("id_mapping.py", None), ("docs/pem.md", None), ("src/projects/a.py", None),
])
def test_key_files_are_known_by_name(rel, key):
    assert key_file(rel) == key


def test_import_settings_default_to_the_home_directory_and_reject_a_broken_file(tmp_path):
    assert load_import_settings(tmp_path, home="/home/me").roots == ("/home/me",)
    (tmp_path / "import.json").write_text(json.dumps({"roots": ["/srv"], "max_files": 3}), encoding="utf-8")
    settings = load_import_settings(tmp_path, home="/home/me")
    assert (settings.roots, settings.max_files) == (("/srv",), 3)
    (tmp_path / "import.json").write_text('{"max_bytes": -1}', encoding="utf-8")
    with pytest.raises(ImportRefused) as refused:
        load_import_settings(tmp_path)
    assert refused.value.code == "settings_invalid"


@pytest.fixture
def node(tmp_path):
    """A node's home with an allowed root, and the Worker's data directory outside it."""
    home, worker = tmp_path / "home", tmp_path / "worker"
    home.mkdir()
    worker.mkdir()
    (worker / "import.json").write_text(json.dumps({"roots": [str(home)]}), encoding="utf-8")
    return home, worker


def test_a_plain_directory_is_snapshotted_byte_for_byte_without_being_touched(node):
    home, worker = node
    app = home / "app"
    (app / "node_modules" / "dep").mkdir(parents=True)
    (app / "src").mkdir()
    (app / "notes.txt").write_bytes(b"one\r\ntwo\r\n")
    (app / ".gitattributes").write_text("* text=auto\n", encoding="utf-8")  # would turn CRLF into LF on add
    (app / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (app / "node_modules" / "dep" / "big.js").write_bytes(b"x" * 1000)
    (app / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    _git("init", "-q", str(app / "vendored"))
    (app / "vendored" / "lib.c").write_text("int x;\n", encoding="utf-8")
    before = _tree_state(app)

    preview = preview_import(str(app), worker)

    assert _tree_state(app) == before
    assert (preview["source"], preview["file_count"], preview["gitignore"]) == ("directory", 4, True)
    assert preview["nested_repos"] == ["vendored/"] and preview["nested_repo_count"] == 1
    repo = snapshot_repo(worker, str(app))
    assert str(repo).startswith(str(worker))
    files = _git("--git-dir", str(repo), "ls-tree", "-r", "--name-only", preview["commit"]).splitlines()
    assert files == [".gitattributes", ".gitignore", "notes.txt", "src/main.py"]
    notes = subprocess.run(
        ["git", "--git-dir", str(repo), "cat-file", "blob", f"{preview['commit']}:notes.txt"],
        capture_output=True, check=True,
    ).stdout
    assert notes == b"one\r\ntwo\r\n"
    (app / "src" / "main.py").unlink()
    again = preview_import(str(app), worker)  # starts from an empty index: the files already seen count again
    assert again["file_count"] == 3
    assert "src/main.py" not in _git("--git-dir", str(repo), "ls-tree", "-r", "--name-only", again["commit"])


def test_links_that_lead_out_of_the_directory_are_left_out(node, tmp_path):
    """A symlink (or a Windows junction) inside the directory must not import what lies outside it."""
    home, worker = node
    app, secret = home / "app", tmp_path / "secret"
    app.mkdir()
    secret.mkdir()
    (secret / "key.pem").write_text("private\n", encoding="utf-8")
    (app / "main.py").write_text("print(1)\n", encoding="utf-8")
    try:
        os.symlink(secret, app / "certs", target_is_directory=True)
        os.symlink(app / "main.py", app / "entry.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need extra privileges on this machine")
    preview = preview_import(str(app), worker)
    assert (preview["outside_link_count"], preview["outside_links"]) == (1, ["certs"])
    files = _git("--git-dir", str(snapshot_repo(worker, str(app))), "ls-tree", "-r", "--name-only", preview["commit"])
    assert files.splitlines() == ["entry.py", "main.py"]


def test_key_files_stay_out_of_a_plain_directory_and_are_never_written_over(node, tmp_path):
    home, worker = node
    app = home / "app"
    for name in ("main.py", ".ssh/id_rsa", ".claude/settings.json", ".claude/.credentials.json", "certs/server.pem"):
        (app / name).parent.mkdir(parents=True, exist_ok=True)
        (app / name).write_text(f"{name}\n", encoding="utf-8")
    (app / ".gitignore").write_text("!*.pem\n", encoding="utf-8")  # stronger than any list outside the folder
    left_out = [".claude/.credentials.json", ".ssh/", "certs/server.pem"]
    assert key_files_in(str(app)) == left_out
    preview = preview_import(str(app), worker)
    assert (preview["key_files"], preview["key_file_count"], preview["file_count"]) == (left_out, 3, 3)
    repo = snapshot_repo(worker, str(app))
    held = _git("--git-dir", str(repo), "ls-tree", "-r", "--name-only", preview["commit"]).split()
    assert held == [".claude/settings.json", ".gitignore", "main.py"]

    # A later snapshot reads the folder the same way, so the keys do not look like deleted or new files.
    settings = load_import_settings(worker)
    again = snapshot_directory(str(app), settings, worker, inside_repo=None, parent=preview["commit"])
    assert again["changed"] is False and again["key_file_count"] == 3
    # A project from before they were left out has them, and keeps them.
    _git("--git-dir", str(repo), "--work-tree", str(app), "add", "-f", "--all", ".", cwd=app)
    old = _git("-c", "user.name=t", "-c", "user.email=t@example.com", "--git-dir", str(repo), "commit-tree",
               _git("--git-dir", str(repo), "write-tree").strip(), "-m", "Import of app\n\nBrainSwat-Folder: skip-dependencies").strip()
    assert snapshot_directory(str(app), settings, worker, inside_repo=None, parent=old)["changed"] is False

    # The project makes a file of that name itself: the user's own is not written over.
    broker = tmp_path / "broker.git"
    _git("init", "-q", "--bare", str(broker))
    _git("--git-dir", str(repo), "push", "-q", str(broker), f"{preview['commit']}:refs/heads/agent/integration")

    def add_key(work: Path) -> None:
        (work / "certs").mkdir()
        (work / "certs" / "server.pem").write_text("made by an agent\n", encoding="utf-8")

    keyed = _integration_commit(broker, tmp_path, "keyed", add_key)
    with pytest.raises(ImportRefused) as refused:
        _take_back(app, worker, broker, keyed, preview["commit"], is_git=False)
    assert (refused.value.code, refused.value.as_dict()["blocked"]) == ("in_the_way", ["certs/server.pem"])
    assert (app / "certs" / "server.pem").read_text(encoding="utf-8") == "certs/server.pem\n"


def test_a_directory_over_the_limits_is_refused_before_anything_is_built(node):
    home, worker = node
    (home / "data").mkdir()
    for index in range(3):
        (home / "data" / f"{index}.bin").write_bytes(b"x")
    (worker / "import.json").write_text(json.dumps({"roots": [str(home)], "max_files": 2}), encoding="utf-8")
    with pytest.raises(ImportRefused) as refused:
        preview_import(str(home / "data"), worker)
    assert refused.value.code == "over_limit" and refused.value.details["file_count"] == 3
    assert ".gitignore" in refused.value.reason
    repo = snapshot_repo(worker, str(home / "data"))
    assert subprocess.run(["git", "--git-dir", str(repo), "rev-parse", "--verify", "-q", "preview"]).returncode != 0


def test_a_repository_previews_its_checked_out_commit_and_pushes_only_that(node, tmp_path, monkeypatch):
    home, worker = node
    repo = home / "repo"
    (repo / "pkg").mkdir(parents=True)
    _git("init", "-q", str(repo))
    (repo / "pkg" / "a.py").write_text("a = 1\n", encoding="utf-8")
    inner = repo / "engine"  # a repository of its own inside, added by `git add`: only a link is committed
    _git("init", "-q", str(inner))
    (inner / "core.cpp").write_text("int x;\n", encoding="utf-8")
    _git("add", ".", cwd=inner)
    _git("commit", "-q", "-m", "inner", cwd=inner)
    _git("add", ".", cwd=repo)
    _git("commit", "-q", "-m", "first", cwd=repo)
    _git("tag", "-a", "v1", "-m", "release", cwd=repo)
    # The user's own push settings must not widen the push (a tag) or break it (signing the server cannot take).
    _git("config", "push.followTags", "true", cwd=repo)
    _git("config", "push.gpgSign", "true", cwd=repo)
    (repo / "wip.txt").write_text("not committed\n", encoding="utf-8")
    before = _tree_state(repo)

    preview = preview_import(str(repo), worker)

    assert _tree_state(repo) == before  # including .git: the status read left the index alone
    head = _git("rev-parse", "HEAD", cwd=repo)
    assert (preview["source"], preview["commit"], preview["uncommitted"], preview["file_count"]) == ("git", head, 1, 1)
    assert (preview["nested_repo_count"], preview["nested_repos"]) == (1, ["engine/"])
    inside = preview_import(str(repo / "pkg"), worker)
    assert (inside["source"], inside["inside_repo"]) == ("directory", os.path.realpath(repo))

    target = tmp_path / "broker.git"
    _git("init", "-q", "--bare", str(target))
    runs: list[tuple[list[str], float]] = []
    real_run = dir_import.subprocess.run

    def spy(args, **kwargs):
        runs.append((args, kwargs.get("timeout")))
        return real_run(args, **kwargs)

    monkeypatch.setattr(dir_import.subprocess, "run", spy)
    pushed = push_import(
        str(repo), worker, commit=head, remote_url=str(target), ref="refs/heads/import/main", auth_env=dict(os.environ),
    )
    assert pushed["source"] == "git"
    # A push over a slow link may take an hour: no 10-minute cap, but git gives up once the transfer stalls.
    ((push_args, push_timeout),) = [(args, timeout) for args, timeout in runs if "push" in args]
    assert push_timeout == dir_import.PUSH_TIMEOUT_SEC >= 3600
    assert {"http.lowSpeedLimit=1000", "http.lowSpeedTime=600"} <= set(push_args)
    assert _git("--git-dir", str(target), "rev-parse", "refs/heads/import/main") == head
    assert _git("--git-dir", str(target), "tag") == ""
    _git("commit", "-q", "--allow-empty", "-m", "later", cwd=repo)
    with pytest.raises(ImportRefused) as refused:
        push_import(
            str(repo), worker, commit=head, remote_url=str(target), ref="refs/heads/import/main", auth_env=dict(os.environ),
        )
    assert refused.value.code == "changed"


def _integration_commit(broker: Path, tmp_path: Path, name: str, change) -> str:
    """Commit `change(work_tree)` on the Broker's integration branch, as merged tasks do."""
    work = tmp_path / name
    _git("clone", "-q", "--branch", "agent/integration", str(broker), str(work))
    change(work)
    _git("add", "-A", cwd=work)
    _git("-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", name, cwd=work)
    _git("push", "-q", "origin", "HEAD:refs/heads/agent/integration", cwd=work)
    return _git("rev-parse", "HEAD", cwd=work)


def _take_back(path: Path, worker: Path, broker: Path, commit: str, base: str, *, is_git: bool) -> dict:
    return export_to_node_directory(
        str(path), worker, commit=commit, base_commit=base, is_git=is_git, remote_url=str(broker),
        integration_branch="agent/integration", auth_env=dict(os.environ),
    )


def test_taking_back_to_a_plain_directory_overwrites_the_project_files_and_nothing_else(node, tmp_path):
    home, worker = node
    app = home / "app"
    app.mkdir()
    for name, text in {"keep.txt": "v1\n", "gone.txt": "x\n", ".gitignore": "local.env\n", "local.env": "secret\n"}.items():
        (app / name).write_text(text, encoding="utf-8")
    imported = preview_import(str(app), worker)["commit"]
    broker = tmp_path / "broker.git"
    _git("init", "-q", "--bare", str(broker))
    _git("--git-dir", str(snapshot_repo(worker, str(app))), "push", "-q", str(broker),
         f"{imported}:refs/heads/agent/integration")

    def first(work: Path) -> None:
        (work / "keep.txt").write_text("v2\n", encoding="utf-8")
        (work / "gone.txt").unlink()
        (work / "new.txt").write_text("added\n", encoding="utf-8")

    merged = _integration_commit(broker, tmp_path, "first", first)
    (app / "keep.txt").write_text("edited on the node\n", encoding="utf-8")
    (app / "mine.txt").write_text("never part of the project\n", encoding="utf-8")

    out = _take_back(app, worker, broker, merged, imported, is_git=False)

    assert (out["files"], out["deleted"]) == (3, 1)
    assert (app / "keep.txt").read_text(encoding="utf-8") == "v2\n"  # the integration branch wins
    assert (app / "new.txt").exists() and not (app / "gone.txt").exists()
    assert (app / "mine.txt").read_text(encoding="utf-8") == "never part of the project\n"
    assert (app / "local.env").read_text(encoding="utf-8") == "secret\n"  # ignored: never imported, never touched

    later = _integration_commit(broker, tmp_path, "later", lambda work: (work / "new.txt").unlink())
    out = _take_back(app, worker, broker, later, merged, is_git=False)  # the last take-back is the baseline now
    assert out["deleted"] == 1 and not (app / "new.txt").exists() and (app / "mine.txt").exists()

    _git("init", "-q", str(app))
    with pytest.raises(ImportRefused) as refused:
        _take_back(app, worker, broker, later, merged, is_git=False)
    assert refused.value.code == "kind_changed"


def test_a_take_back_never_removes_what_the_project_never_had(node, tmp_path):
    home, worker = node
    app = home / "app"
    (app / "docs").mkdir(parents=True)
    (app / "Readme.md").write_text("old\n", encoding="utf-8")
    (app / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
    (app / "run").write_text("#!/bin/sh\n", encoding="utf-8")
    imported = preview_import(str(app), worker)["commit"]
    broker = tmp_path / "broker.git"
    _git("init", "-q", "--bare", str(broker))
    _git("--git-dir", str(snapshot_repo(worker, str(app))), "push", "-q", str(broker),
         f"{imported}:refs/heads/agent/integration")

    def rename(work: Path) -> None:
        _git("mv", "Readme.md", "README.md", cwd=work)  # a rename in case only
        (work / "README.md").write_text("new\n", encoding="utf-8")
        _git("rm", "-q", "run", cwd=work)  # the project's own file gives way to a directory: allowed
        (work / "run").mkdir()
        (work / "run" / "main.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    renamed = _integration_commit(broker, tmp_path, "renamed", rename)
    _take_back(app, worker, broker, renamed, imported, is_git=False)
    # On a case-insensitive file system the old name is the file just written: it must survive.
    assert [name for name in os.listdir(app) if name.casefold() == "readme.md"] == ["README.md"]
    assert (app / "README.md").read_text(encoding="utf-8") == "new\n"
    assert (app / "run" / "main.sh").is_file()

    def add_tools(work: Path) -> None:
        (work / "tools").mkdir()
        (work / "tools" / "run.sh").write_text("run\n", encoding="utf-8")

    tooled = _integration_commit(broker, tmp_path, "tooled", add_tools)
    (app / "tools").write_text("the user's own file\n", encoding="utf-8")  # where the project now needs a directory
    with pytest.raises(ImportRefused) as refused:
        _take_back(app, worker, broker, tooled, renamed, is_git=False)
    assert (refused.value.code, refused.value.as_dict()["blocked"]) == ("in_the_way", ["tools"])
    assert (app / "tools").read_text(encoding="utf-8") == "the user's own file\n"
    (app / "tools").unlink()

    def flatten(work: Path) -> None:
        _git("rm", "-r", "-q", "docs", cwd=work)
        (work / "docs").write_text("now a file\n", encoding="utf-8")

    flat = _integration_commit(broker, tmp_path, "flat", flatten)
    (app / "docs" / "mine.txt").write_text("the user's\n", encoding="utf-8")  # inside what is now a file
    with pytest.raises(ImportRefused) as refused:
        _take_back(app, worker, broker, flat, renamed, is_git=False)
    assert (refused.value.code, refused.value.as_dict()["blocked"]) == ("in_the_way", ["docs"])
    assert (app / "docs" / "mine.txt").exists() and not (app / "tools").exists()  # nothing was written


def test_taking_back_to_a_repository_updates_only_its_agent_integration_branch(node, tmp_path):
    home, worker = node
    repo = home / "repo"
    repo.mkdir()
    _git("init", "-q", str(repo))
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    _git("add", ".", cwd=repo)
    _git("commit", "-q", "-m", "first", cwd=repo)
    imported = _git("rev-parse", "HEAD", cwd=repo)
    checked_out = _git("symbolic-ref", "HEAD", cwd=repo)
    broker = tmp_path / "broker.git"
    _git("init", "-q", "--bare", str(broker))
    _git("push", "-q", str(broker), "HEAD:refs/heads/agent/integration", cwd=repo)
    merged = _integration_commit(broker, tmp_path, "merged", lambda work: (work / "b.py").write_text("b = 2\n"))

    out = _take_back(repo, worker, broker, merged, imported, is_git=True)

    assert (out["source"], out["old_commit"], out["new_commit"]) == ("git", None, merged)
    assert _git("rev-parse", "refs/heads/agent/integration", cwd=repo) == merged
    assert (_git("symbolic-ref", "HEAD", cwd=repo), _git("rev-parse", "HEAD", cwd=repo)) == (checked_out, imported)
    assert not (repo / "b.py").exists() and _git("status", "--porcelain", cwd=repo) == ""
    assert _take_back(repo, worker, broker, merged, imported, is_git=True)["old_commit"] == merged

    _git("checkout", "-q", "agent/integration", cwd=repo)
    with pytest.raises(ImportRefused) as refused:
        _take_back(repo, worker, broker, merged, imported, is_git=True)
    assert refused.value.code == "checked_out"
    _git("commit", "-q", "--allow-empty", "-m", "the user's own", cwd=repo)
    _git("checkout", "-q", "-", cwd=repo)
    with pytest.raises(ImportRefused) as refused:
        _take_back(repo, worker, broker, merged, imported, is_git=True)
    assert refused.value.code == "diverged"
    assert _git("rev-parse", "refs/heads/agent/integration", cwd=repo) != merged  # left as it was

    _git("update-ref", "-d", "refs/heads/agent/integration", cwd=repo)
    _git("symbolic-ref", "refs/heads/agent/integration", checked_out, cwd=repo)  # an alias of the checked-out one
    with pytest.raises(ImportRefused) as refused:
        _take_back(repo, worker, broker, merged, imported, is_git=True)
    assert refused.value.code == "symbolic_ref" and _git("rev-parse", "HEAD", cwd=repo) == imported


def test_a_repository_syncs_its_later_commits_only_as_a_fast_forward(node, tmp_path):
    home, worker = node
    repo = home / "repo"
    repo.mkdir()
    _git("init", "-q", str(repo))
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    _git("add", ".", cwd=repo)
    _git("commit", "-q", "-m", "imported", cwd=repo)
    imported = _git("rev-parse", "HEAD", cwd=repo)
    broker = tmp_path / "broker.git"
    _git("init", "-q", "--bare", str(broker))

    def sync(base: str) -> dict:
        return sync_from_node_directory(
            str(repo), worker, base_commit=base, remote_url=str(broker), ref=SYNC_REF, auth_env=dict(os.environ),
        )

    assert sync(imported)["up_to_date"] and _git("--git-dir", str(broker), "for-each-ref") == ""  # nothing pushed
    for n in (1, 2):
        _git("commit", "-q", "--allow-empty", "-m", f"handover {n}", cwd=repo)
    (repo / "wip.txt").write_text("not committed\n", encoding="utf-8")
    head = _git("rev-parse", "HEAD", cwd=repo)
    out = sync(imported)
    assert (out["commit"], out["commits"], out["uncommitted"], out["up_to_date"]) == (head, 2, 1, False)
    assert _git("--git-dir", str(broker), "rev-parse", SYNC_REF) == head

    for base, why in (("f" * 40, "the integration branch has work the node lacks"),
                      (head, "the node's checkout went back")):
        if base == head:
            _git("reset", "-q", "--hard", "HEAD~1", cwd=repo)
        with pytest.raises(ImportRefused) as refused:
            sync(base)
        assert refused.value.code == "not_fast_forward", why


@pytest.fixture
def sched(tmp_path):
    cfg = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(cfg.db_path)
    scheduler = BrokerScheduler(storage, cfg)
    scheduler.register_project(sample_project_cfg("app"), seed_repo=False)
    token = scheduler.create_pairing_token(label="laptop")["pairing_token"]
    scheduler.pair_worker_node(pairing_token=token, node_id="laptop")
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "laptop", "host_os": "windows", "reported_at": utc_now_iso(), "executors": [],
    })
    yield scheduler
    storage.close()


def _stage(sched: BrokerScheduler, tmp_path: Path, name: str) -> str:
    """Put a commit on the project's import staging ref, as a node's push does."""
    work = tmp_path / name
    _git("init", "-q", str(work))
    (work / "f.txt").write_text(name, encoding="utf-8")
    _git("add", ".", cwd=work)
    _git("commit", "-q", "-m", name, cwd=work)
    _git("push", "-q", str(sched.config.bare_repos_dir / "app.git"), "+HEAD:refs/heads/import/main", cwd=work)
    return _git("rev-parse", "HEAD", cwd=work)


def _running_push(sched: BrokerScheduler, commit: str) -> dict:
    sched.request_import_push(
        "app", node_id="laptop", path="C:\\Users\\me\\app", commit=commit, branch="main", embedded_node_id=None,
    )
    (diag,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
    return diag


def test_a_pushed_import_is_adopted_only_when_the_staging_ref_holds_the_confirmed_commit(sched, tmp_path):
    listed = lambda: next(p for p in sched.list_projects() if p["project_id"] == "app")["node_import"]  # noqa: E731
    confirmed = _stage(sched, tmp_path, "previewed")
    diag = _running_push(sched, confirmed)
    # B129: the project says it is being imported, from where, since when, until the import finishes.
    going = listed()
    assert (going["status"], going["node_id"], going["path"], going["commit"]) == (
        "RUNNING", "laptop", "C:\\Users\\me\\app", confirmed,
    ) and going["started_at"]
    _stage(sched, tmp_path, "something-else")  # the staging ref moved after the node pushed
    done = sched.record_diagnostic_result(
        diag_id=diag["diag_id"], result={"status": "PASSED", "pushed": {"source": "git"}}, reporting_node_id="laptop",
    )
    assert done["status"] == "FAILED" and done["result"]["refusal"]["code"] == "adopt_failed"
    assert sched.get_project("app")["integration_commit"] is None
    assert (listed()["status"], listed()["result"]["refusal"]["code"]) == ("FAILED", "adopt_failed")

    confirmed = _stage(sched, tmp_path, "previewed-again")
    diag = _running_push(sched, confirmed)
    with pytest.raises(PermissionError):
        sched.record_diagnostic_result(diag_id=diag["diag_id"], result={"status": "PASSED"}, reporting_node_id="desk")
    done = sched.record_diagnostic_result(
        diag_id=diag["diag_id"], result={"status": "PASSED", "pushed": {"source": "git"}}, reporting_node_id="laptop",
    )
    assert done["status"] == "PASSED"
    assert sched.get_project("app")["integration_commit"] == confirmed and listed() is None
    source = sched.project_node_source("app")
    assert (source["node_id"], source["path"], source["is_git"], source["commit"]) == (
        "laptop", "C:\\Users\\me\\app", 1, confirmed,
    )
    late = sched.record_diagnostic_result(
        diag_id=diag["diag_id"], result={"status": "FAILED", "summary": "late"}, reporting_node_id="laptop",
    )
    assert late["status"] == "PASSED" and sched.get_diagnostic(diag["diag_id"])["status"] == "PASSED"
    with pytest.raises(StateConflictError):
        _running_push(sched, confirmed)  # the project has code now


def test_a_take_back_goes_to_the_node_the_project_came_from_and_moves_the_baseline_when_done(sched, tmp_path):
    with pytest.raises(ValueError, match="not imported from a directory on a node"):
        sched.request_node_export("app", embedded_node_id=None)
    imported = _stage(sched, tmp_path, "imported")
    diag = _running_push(sched, imported)
    sched.record_diagnostic_result(
        diag_id=diag["diag_id"], result={"status": "PASSED", "pushed": {"source": "git"}}, reporting_node_id="laptop",
    )
    with sched.storage.transaction() as conn:  # tasks merged since the import
        conn.execute("UPDATE projects SET integration_commit = ? WHERE project_id = 'app'", ("e" * 40,))
    with pytest.raises(ValueError):
        sched.enqueue_node_diagnostic(node_id="laptop", kind="export_to_node", payload={"project_id": "app"})

    sched.request_node_export("app", embedded_node_id=None)
    with pytest.raises(StateConflictError, match="already being taken back"):
        sched.request_node_export("app", embedded_node_id=None)
    (take_back,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
    assert take_back["kind"] == "export_to_node"
    assert {k: take_back["payload"][k] for k in ("path", "is_git", "commit", "base_commit", "integration_branch")} == {
        "path": "C:\\Users\\me\\app", "is_git": True, "commit": "e" * 40, "base_commit": imported,
        "integration_branch": "agent/integration",
    }
    with pytest.raises(PermissionError):
        sched.record_diagnostic_result(diag_id=take_back["diag_id"], result={"status": "PASSED"}, reporting_node_id="desk")
    sched.record_diagnostic_result(diag_id=take_back["diag_id"], result={"status": "PASSED"}, reporting_node_id="laptop")
    assert sched.project_node_source("app")["commit"] == "e" * 40

    # A long take-back (a fetch over a slow link) is kept alive while the node reports it, and bounded after.
    sched.request_node_export("app", embedded_node_id=None)
    (take_back,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE node_diagnostics SET dispatched_at = dispatched_at - 3600 WHERE diag_id = ?",
                     (take_back["diag_id"],))
    assert sched.get_worker_runtime_config("laptop", still_running=[take_back["diag_id"]])["pending_diagnostics"] == []
    alive_at = sched.storage.query_one(
        "SELECT dispatched_at FROM node_diagnostics WHERE diag_id = ?", (take_back["diag_id"],),
    )["dispatched_at"]
    sched.reap_node_imports(now_ts=alive_at + IMPORT_OPERATION_DEADLINE_SEC + 1)
    assert sched.get_diagnostic(take_back["diag_id"])["status"] == "FAILED"


def test_a_sync_from_the_node_fast_forwards_the_integration_branch_to_the_pushed_commit_only(sched, tmp_path):
    with pytest.raises(LookupError):
        sched.request_node_sync("nope", embedded_node_id=None)
    with pytest.raises(ValueError, match="not imported from a directory on a node"):
        sched.request_node_sync("app", embedded_node_id=None)
    imported = _stage(sched, tmp_path, "imported")
    diag = _running_push(sched, imported)
    sched.record_diagnostic_result(
        diag_id=diag["diag_id"], result={"status": "PASSED", "pushed": {"source": "git"}}, reporting_node_id="laptop",
    )
    work, bare = tmp_path / "imported", sched.config.bare_repos_dir / "app.git"

    def node_syncs(commit: str, *, up_to_date: bool = False) -> dict:
        sched.request_node_sync("app", embedded_node_id=None)
        (sync,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
        assert sync["payload"]["base_commit"] == sched.get_project("app")["integration_commit"]
        return sched.record_diagnostic_result(
            diag_id=sync["diag_id"], reporting_node_id="laptop",
            result={"status": "PASSED", "synced": {"commit": commit, "up_to_date": up_to_date}},
        )

    with sched.storage.transaction() as conn:
        conn.execute("UPDATE project_node_sources SET is_git = 0 WHERE project_id = 'app'")
    with pytest.raises(ValueError, match="too old to snapshot a plain folder"):  # B136: a capable Worker can
        sched.request_node_sync("app", embedded_node_id=None)
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE project_node_sources SET is_git = 1 WHERE project_id = 'app'")
    assert node_syncs(imported, up_to_date=True)["status"] == "PASSED"
    for n in (1, 2):
        _git("commit", "-q", "--allow-empty", "-m", f"handover {n}", cwd=work)
    later = _git("rev-parse", "HEAD", cwd=work)
    _git("push", "-q", str(bare), f"HEAD:{SYNC_REF}", cwd=work)
    done = node_syncs(_git("rev-parse", "HEAD~1", cwd=work))  # a valid fast-forward, but not what was pushed
    assert done["status"] == "FAILED" and done["result"]["refusal"]["code"] == "adopt_failed"
    assert sched.get_project("app")["integration_commit"] == imported

    _git("push", "-q", str(bare), f"HEAD:{SYNC_REF}", cwd=work)
    sched.request_node_sync("app", embedded_node_id=None)
    with pytest.raises(StateConflictError, match="already syncing"):
        sched.request_node_sync("app", embedded_node_id=None)
    (sync,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
    done = sched.record_diagnostic_result(
        diag_id=sync["diag_id"], reporting_node_id="laptop",
        result={"status": "PASSED", "synced": {"commit": later, "up_to_date": False}},
    )
    assert done["status"] == "PASSED" and sched.get_project("app")["integration_commit"] == later
    assert _git("--git-dir", str(bare), "rev-parse", "refs/heads/agent/integration") == later
    assert _git("--git-dir", str(bare), "for-each-ref", SYNC_REF) == ""  # the staging ref is gone

    _git("reset", "-q", "--hard", "HEAD~1", cwd=work)  # a commit that does not build on the integration branch
    _git("commit", "-q", "--allow-empty", "-m", "elsewhere", cwd=work)
    _git("push", "-q", "--force", str(bare), f"HEAD:{SYNC_REF}", cwd=work)
    done = node_syncs(_git("rev-parse", "HEAD", cwd=work))
    assert done["status"] == "FAILED" and "not a fast-forward" in done["result"]["refusal"]["reason"]
    assert sched.get_project("app")["integration_commit"] == later


def test_import_requests_go_only_to_a_paired_online_node_other_than_the_built_in_one(sched):
    with pytest.raises(ValueError):
        sched.request_import_preview("laptop", "/p", embedded_node_id="laptop")
    with pytest.raises(LookupError):
        sched.request_import_preview("desk", "/p", embedded_node_id=None)
    sched.register_worker({
        "schema_version": "1.0", "node_id": "shared", "host_os": "linux", "reported_at": utc_now_iso(), "executors": [],
    })
    with pytest.raises(StateConflictError, match="shared Worker token"):
        sched.request_import_preview("shared", "/p", embedded_node_id=None)
    with pytest.raises(ValueError):
        sched.enqueue_node_diagnostic(node_id="laptop", kind="import_push", payload={"project_id": "app"})
    sched.request_import_push("app", node_id="laptop", path="/p", commit="a" * 40, branch="main", embedded_node_id=None)
    with pytest.raises(StateConflictError, match="already in progress"):
        sched.request_import_push("app", node_id="laptop", path="/q", commit="b" * 40, branch="main", embedded_node_id=None)


def test_an_import_fails_when_the_node_never_takes_it_up_or_goes_silent_but_not_while_it_reports_it_running(sched):
    from ma_broker.scheduling.dispatch import _utc_timestamp

    diag = sched.request_import_preview("laptop", "/p", embedded_node_id=None)
    created = _utc_timestamp(sched.get_diagnostic(diag["diag_id"])["created_at"])
    sched.reap_node_imports(now_ts=created + IMPORT_OPERATION_DEADLINE_SEC - 1)
    assert sched.get_diagnostic(diag["diag_id"])["status"] == "PENDING"
    sched.reap_node_imports(now_ts=created + IMPORT_OPERATION_DEADLINE_SEC + 1)
    failed = sched.get_diagnostic(diag["diag_id"])
    assert failed["status"] == "FAILED" and failed["result"]["refusal"]["code"] == "no_answer"

    def dispatch_state(diag_id: str) -> tuple[float, int]:
        row = sched.storage.query_one(
            "SELECT dispatched_at, dispatch_count FROM node_diagnostics WHERE diag_id = ?", (diag_id,),
        )
        return row["dispatched_at"], row["dispatch_count"]

    def age(diag_id: str, seconds: float) -> None:
        with sched.storage.transaction() as conn:
            conn.execute(
                "UPDATE node_diagnostics SET dispatched_at = dispatched_at - ? WHERE diag_id = ?", (seconds, diag_id),
            )

    push = _running_push(sched, "c" * 40)  # handed out: RUNNING
    age(push["diag_id"], 3600)  # an hour into a push over a slow link
    # The node says it is still at it: not handed out again (which would count towards failing it) ...
    assert sched.get_worker_runtime_config("laptop", still_running=[push["diag_id"]])["pending_diagnostics"] == []
    alive_at, count = dispatch_state(push["diag_id"])
    assert count == 1 and time.time() - alive_at < 60
    # ... nor failed by the reaper, however long ago it started, up to the hard bound.
    sched.reap_node_imports(now_ts=alive_at + IMPORT_OPERATION_DEADLINE_SEC - 1)
    assert sched.get_diagnostic(push["diag_id"])["status"] == "RUNNING"
    sched.reap_node_imports(now_ts=alive_at + IMPORT_OPERATION_DEADLINE_SEC + 1)  # then nothing more from the node
    silent = sched.get_diagnostic(push["diag_id"])
    assert silent["status"] == "FAILED" and "not been heard from" in silent["result"]["refusal"]["reason"]

    with sched.storage.transaction() as conn:
        conn.execute("UPDATE projects SET integration_commit = NULL WHERE project_id = 'app'")
    endless = _running_push(sched, "d" * 40)
    started = _utc_timestamp(sched.get_diagnostic(endless["diag_id"])["created_at"])
    age(endless["diag_id"], -IMPORT_OPERATION_MAX_SEC)  # it kept reporting itself alive
    sched.reap_node_imports(now_ts=started + IMPORT_OPERATION_MAX_SEC + 1)
    capped = sched.get_diagnostic(endless["diag_id"])
    assert capped["status"] == "FAILED" and "did not finish within 6 hours" in capped["result"]["refusal"]["reason"]


@pytest.mark.slow
def test_a_paired_node_previews_and_imports_a_directory_through_the_gateway(tmp_path):
    """The whole chain over HTTP: the node pushes with its own credential (a push over 1 MiB, B128), the gateway
    lets it write the import ref, and the Broker adopts the previewed commit."""
    cfg = BrokerConfig(
        host="127.0.0.1", port=0, data_dir=tmp_path / "broker", worker_token_ref="literal:tok-worker",
        hmac_secret_ref="literal:hmac-sec", dashboard_token_ref="literal:tok-dash", allow_loopback_dev=True,
    )
    storage = BrokerStorage(cfg.db_path)
    sched = BrokerScheduler(storage, cfg)
    sched.register_project(sample_project_cfg("app"), seed_repo=False)
    creds = sched.pair_worker_node(
        pairing_token=sched.create_pairing_token(label="laptop")["pairing_token"], node_id="laptop",
    )
    server = uvicorn.Server(uvicorn.Config(
        create_broker_app(cfg, storage=storage, scheduler=sched), host="127.0.0.1", port=0, log_level="warning",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        app = tmp_path / "home" / "app"
        app.mkdir(parents=True)
        (app / "data.bin").write_bytes(os.urandom(2 * 1024 * 1024))
        (app / "readme.txt").write_text("hello\n", encoding="utf-8")
        worker_root = tmp_path / "worker"
        worker_root.mkdir()
        (worker_root / "import.json").write_text(json.dumps({"roots": [str(tmp_path / "home")]}), encoding="utf-8")
        daemon = WorkerDaemon(
            WorkerConfig(
                node_id="laptop", broker_url=f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}",
                local_root=worker_root, worker_token_ref=f"literal:{creds['worker_token']}",
                hmac_secret_ref=f"literal:{creds['hmac_secret']}", allow_loopback_dev=True,
            ),
            adapters={"local-mock-1": MockAdapter("local-mock-1", max_concurrency=1)},
        )

        async def flow() -> dict:
            await daemon.register_node()
            sched.request_import_preview("laptop", str(app), embedded_node_id=None)
            (diag,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
            await daemon.run_diagnostic(diag)
            preview = sched.get_diagnostic(diag["diag_id"])["result"]["preview"]
            sched.request_import_push(
                "app", node_id="laptop", path=str(app), commit=preview["commit"], branch="main", embedded_node_id=None,
            )
            (diag,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
            # While the push runs in the background, the Worker's sync tells the Broker so: no second hand-out.
            with storage.transaction() as conn:
                conn.execute("UPDATE node_diagnostics SET dispatched_at = 0 WHERE diag_id = ?", (diag["diag_id"],))
            daemon._background_diagnostics.add(diag["diag_id"])
            await daemon.sync_remote_config_and_diagnostics()
            daemon._background_diagnostics.discard(diag["diag_id"])
            alive = storage.query_one(
                "SELECT dispatched_at, dispatch_count FROM node_diagnostics WHERE diag_id = ?", (diag["diag_id"],),
            )
            assert alive["dispatch_count"] == 1 and alive["dispatched_at"] > 0
            await daemon.run_diagnostic(diag)
            pushed = sched.get_diagnostic(diag["diag_id"])
            assert sched.get_project("app")["integration_commit"] == preview["commit"]  # adopted
            # Take a merged change back: the node fetches the integration branch with its own credential.
            merged = _integration_commit(
                cfg.bare_repos_dir / "app.git", tmp_path, "merged",
                lambda work: (work / "readme.txt").write_text("merged\n", encoding="utf-8"),
            )
            with storage.transaction() as conn:
                conn.execute("UPDATE projects SET integration_commit = ? WHERE project_id = 'app'", (merged,))
            sched.request_node_export("app", embedded_node_id=None)
            (diag,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
            await daemon.run_diagnostic(diag)
            return {"preview": preview, "push": pushed, "take_back": sched.get_diagnostic(diag["diag_id"])}

        outcome = asyncio.run(flow())
        assert outcome["push"]["status"] == "PASSED", outcome["push"]["result"]
        assert outcome["preview"]["file_count"] == 2
        assert outcome["take_back"]["status"] == "PASSED", outcome["take_back"]["result"]
        assert (app / "readme.txt").read_text(encoding="utf-8") == "merged\n"
        assert sched.project_node_source("app")["is_git"] == 0
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        storage.close()
