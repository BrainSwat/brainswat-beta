"""B107: bare repository defaults and one-time import refs."""

import os
import subprocess
from pathlib import Path

import pytest

from helpers import sample_project_cfg
from ma_git import git_http_gateway
from ma_git.git_http_gateway import init_bare_repo
from ma_git.worktree_manager import WorktreeManager
from test_project_import import anyio_backend, git, server  # noqa: F401


@pytest.mark.anyio
async def test_imported_main_is_absent_and_fresh_clone_checks_out_integration(server, tmp_path):
    app, _, source, commit = server
    sched = app.state.scheduler
    project = sample_project_cfg("shop")
    project["git"]["integration_branch"] = "refs/heads/custom/integration"
    sched.register_project(project, seed_repo=False)
    git(source, "branch", "main")
    bare = sched.config.bare_repos_dir / "shop.git"
    git(bare, "symbolic-ref", "HEAD", "refs/heads/main")  # An empty repo registered before B107.

    sched.import_project_code("shop", source_path=str(source))

    assert git(bare, "for-each-ref", "--format=%(refname)", "refs/heads/") == "refs/heads/custom/integration"
    assert git(bare, "symbolic-ref", "HEAD") == "refs/heads/custom/integration"
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", str(bare), str(checkout))
    assert git(checkout, "symbolic-ref", "HEAD") == "refs/heads/custom/integration"
    assert git(checkout, "rev-parse", "HEAD") == commit


@pytest.mark.anyio
async def test_import_preserves_a_concurrent_update_to_the_staging_ref(server, monkeypatch):
    app, _, source, commit = server
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("shop"), seed_repo=False)
    bare = sched.config.bare_repos_dir / "shop.git"
    staging_ref = "refs/heads/import/trunk"
    git(source, "push", str(bare), f"trunk:{staging_ref}")
    git(source, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "--allow-empty", "-m", "new push")
    next_commit = git(source, "rev-parse", "HEAD")
    emit_event = sched._emit_event

    def push_before_import_commits(**kwargs):
        git(source, "push", str(bare), f"trunk:{staging_ref}")
        return emit_event(**kwargs)

    monkeypatch.setattr(sched, "_emit_event", push_before_import_commits)
    assert sched.import_project_code("shop", branch="trunk")["integration_commit"] == commit
    assert git(bare, "rev-parse", "HEAD") == commit
    assert git(bare, "rev-parse", staging_ref) == next_commit


def test_base_repo_repairs_origin_head_after_old_default_branch_is_deleted(tmp_path):
    integration = "custom/integration"
    integration_ref = f"refs/heads/{integration}"
    bare = init_bare_repo(tmp_path / "bare", "shop", integration_branch=integration)
    assert git(bare, "symbolic-ref", "HEAD") == integration_ref
    git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
    manager = WorktreeManager(tmp_path / "repos", tmp_path / "worktrees")
    clone = manager.ensure_base_repo("shop", str(bare))
    assert git(clone, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/main"

    git(bare, "symbolic-ref", "HEAD", integration_ref)
    git(bare, "update-ref", "-d", "refs/heads/main")

    assert manager.ensure_base_repo("shop", str(bare)) == clone
    assert git(clone, "symbolic-ref", "refs/remotes/origin/HEAD") == f"refs/remotes/origin/{integration}"
    assert git(clone, "for-each-ref", "refs/remotes/origin/main") == ""


@pytest.mark.parametrize("system, path", [("nt", ["/prefix/bin", "/usr/bin"]), ("posix", ["/usr/bin"])])
def test_the_backend_finds_the_libraries_of_a_git_without_an_installer(monkeypatch, system, path):
    """MinGit keeps its DLLs in <prefix>/bin; started on its own, git-http-backend.exe does not look there."""
    backend, env = Path("/prefix/libexec/git-core/git-http-backend.exe"), {"PATH": "/usr/bin"}
    monkeypatch.setattr(os, "name", system)
    git_http_gateway._add_git_libraries(env, backend)
    monkeypatch.undo()
    assert [Path(entry).as_posix() for entry in env["PATH"].split(os.pathsep)] == path


def test_what_a_deletion_left_of_a_repository_is_completed(tmp_path):
    left = tmp_path / "bare" / "shop.git" / "objects" / "49"
    left.mkdir(parents=True)
    (left / "5c4132ad88d19dbf2e9010c82d01a7c7500bc0").write_bytes(b"old")
    bare = init_bare_repo(tmp_path / "bare", "shop", integration_branch="agent/integration")
    head = subprocess.run(["git", "--git-dir", str(bare), "rev-parse", "--verify", "agent/integration"], capture_output=True)
    assert head.returncode == 0
