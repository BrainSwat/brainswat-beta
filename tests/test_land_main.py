"""F41: Studio's one-click landing of the integration branch on the source repository's main.

Real temporary Git repositories, local `origin` only: nothing touches the network.
"""

from __future__ import annotations

import asyncio
import subprocess

import pytest

from test_project_import import anyio_backend, git, place_shop, server  # noqa: F401


LAND_URL = "/api/live/projects/shop/integration/land-main"
IDENT = ("-c", "user.name=t", "-c", "user.email=t@example.test")


def check_files_cmd(*files: str) -> str:
    return (
        'python -c "import pathlib, sys; '
        'sys.exit(0 if all(pathlib.Path(p).is_file() for p in sys.argv[1:]) else 1)" '
        + " ".join(files)
    )


def commit_file(repo, name, content, message):
    (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", name)
    git(repo, *IDENT, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def assert_no_leftovers(source, app):
    assert git(source, "for-each-ref", "refs/ma-land/", "refs/heads/ma-land/") == ""
    assert len(git(source, "worktree", "list", "--porcelain").split("\n\n")) == 1
    work_root = app.state.scheduler.config.data_dir / "land-main"
    assert not work_root.exists() or not any(work_root.iterdir())


async def wait_job(client, timeout=60.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        job = (await client.get(LAND_URL)).json()["job"]
        if job and job["status"] == "done":
            return job
        await asyncio.sleep(0.05)
    raise AssertionError("landing job did not finish")


@pytest.fixture
async def project(server, request):
    """Project `shop` whose integration branch is one commit (feature.py) ahead of the landing target."""
    app, client, source, head = server
    branch = getattr(request, "param", "main")
    git(source, "branch", "-m", "trunk", branch)
    created = await client.post("/api/live/projects", json={
        "project_id": "shop", "source": "path", "path": str(source), "branch": branch,
    })
    assert created.status_code == 200, created.text
    await place_shop(client, str(source))
    git(source, "checkout", "-q", "-b", "feature")
    feature = commit_file(source, "feature.py", "FEATURE = 1\n", "feature")
    git(source, "checkout", "-q", branch)
    sched = app.state.scheduler
    sched.sync_integration("shop", branch="feature", source_path=str(source), actor_id="operator")
    git(source, "branch", "-D", "feature")
    assert sched.get_project("shop")["integration_commit"] == feature

    def set_commands(*cmds):
        sched.set_default_verification_commands(
            "shop", [{"name": f"check{i}", "cmd": cmd, "required": True} for i, cmd in enumerate(cmds)],
        )

    set_commands(check_files_cmd("feature.py", "app.py"))
    return app, client, source, head, feature, set_commands


@pytest.mark.parametrize("with_origin", [True, False])
@pytest.mark.anyio
async def test_land_merges_verifies_fast_forwards_pushes_and_syncs(project, tmp_path, with_origin):
    app, client, source, head, feature, _ = project
    if with_origin:
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        git(source, "remote", "add", "origin", str(origin))
        git(source, "push", "-q", "origin", "main")

    started = await client.post(LAND_URL)
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "running"
    job = await wait_job(client)
    result = job["result"]
    assert result["outcome"] == "landed", result

    new_main = git(source, "rev-parse", "refs/heads/main")
    assert result["main_commit"] == result["merge_commit"] == new_main
    assert git(source, "rev-parse", f"{new_main}^1") == head
    assert git(source, "rev-parse", f"{new_main}^2") == feature
    # main was checked out: the working tree moved with it and stays clean.
    assert git(source, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert (source / "feature.py").is_file()
    assert git(source, "status", "--porcelain") == ""
    assert [check["passed"] for check in result["verification"]] == [True]
    if with_origin:
        assert result["push"] == {"pushed": True, "remote": "origin"}
        assert git(origin, "rev-parse", "refs/heads/main") == new_main
    else:
        assert result["push"]["pushed"] is False and "origin" in result["push"]["skipped"]
    assert result["sync"]["ok"] is True
    assert app.state.scheduler.get_project("shop")["integration_commit"] == new_main
    assert result["redeploy_hint"]
    assert_no_leftovers(source, app)

    again = await client.post(LAND_URL)
    assert again.status_code == 200
    assert (await wait_job(client))["result"]["outcome"] == "up_to_date"


@pytest.mark.anyio
async def test_land_rolls_back_on_merge_conflict(project):
    app, client, source, _, feature, _ = project
    bare = app.state.scheduler.config.bare_repos_dir / "shop.git"
    git(source, "checkout", "-q", "-b", "theirs", feature)
    commit_file(source, "app.py", "print('integration')\n", "integration edit")
    git(source, "checkout", "-q", "main")
    app.state.scheduler.sync_integration("shop", branch="theirs", source_path=str(source), actor_id="operator")
    git(source, "branch", "-D", "theirs")
    git(source, "checkout", "-q", "-b", "work")
    local = commit_file(source, "app.py", "print('local main')\n", "local edit")
    git(source, "branch", "-f", "main", local)
    integration_before = git(bare, "rev-parse", "refs/heads/agent/integration")

    assert (await client.post(LAND_URL)).status_code == 200
    result = (await wait_job(client))["result"]
    assert result["outcome"] == "conflict", result
    assert result["conflicts"] == ["app.py"]
    assert git(source, "rev-parse", "refs/heads/main") == local
    assert git(source, "symbolic-ref", "HEAD") == "refs/heads/work"
    assert git(source, "status", "--porcelain") == ""
    assert git(bare, "rev-parse", "refs/heads/agent/integration") == integration_before
    assert_no_leftovers(source, app)


@pytest.mark.anyio
async def test_land_rolls_back_when_verification_fails(project):
    app, client, source, head, _, set_commands = project
    set_commands(
        check_files_cmd("feature.py"),
        'python -c "import sys; print(sys.argv[1]); sys.exit(3)" boom-output',
    )

    assert (await client.post(LAND_URL)).status_code == 200
    result = (await wait_job(client))["result"]
    assert result["outcome"] == "verification_failed", result
    assert [(f["name"], f["exit_code"]) for f in result["failed"]] == [("check1", 3)]
    assert "boom-output" in result["failed"][0]["output_tail"]
    assert git(source, "rev-parse", "refs/heads/main") == head
    assert git(source, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert not (source / "feature.py").exists()
    assert git(source, "status", "--porcelain") == ""
    assert "push" not in result and "sync" not in result
    assert_no_leftovers(source, app)


@pytest.mark.anyio
async def test_land_refuses_dirty_working_tree(project):
    app, client, source, head, _, _ = project
    (source / "app.py").write_text("print('uncommitted')\n", encoding="utf-8")

    assert (await client.post(LAND_URL)).status_code == 200
    result = (await wait_job(client))["result"]
    assert result["outcome"] == "refused"
    assert "uncommitted changes" in result["message"] and "app.py" in result["message"]
    # F39: the job keeps the message keyed; each reader gets it in its own Studio language.
    job_zh = (await client.get(LAND_URL, headers={"X-BSwat-Lang": "zh"})).json()["job"]
    assert "未提交" in job_zh["result"]["message"] and "app.py" in job_zh["result"]["message"]
    assert "message_i18n" not in job_zh["result"]
    assert git(source, "rev-parse", "refs/heads/main") == head
    assert (source / "app.py").read_text(encoding="utf-8") == "print('uncommitted')\n"
    assert_no_leftovers(source, app)


@pytest.mark.anyio
async def test_land_refuses_a_second_job_while_one_runs(project):
    app, client, source, _, _, set_commands = project
    set_commands('python -c "import time; time.sleep(2)"')

    first = await client.post(LAND_URL)
    assert first.status_code == 200
    second = await client.post(LAND_URL)
    assert second.status_code == 409
    assert first.json()["job_id"] in second.json()["detail"]
    assert (await wait_job(client))["result"]["outcome"] == "landed"
    # The project keeps where its result went last, for whoever comes back later.
    last = app.state.scheduler.last_delivery("shop")
    assert (last["kind"], last["branch"]) == ("land", "main")
    assert_no_leftovers(source, app)


@pytest.mark.anyio
async def test_land_requires_verification_commands_and_operator(project):
    app, client, _, _, _, set_commands = project
    set_commands()
    refused = await client.post(LAND_URL)
    assert refused.status_code == 400
    assert "The project has no check command" in refused.json()["detail"]
    refused_zh = await client.post(LAND_URL, headers={"X-BSwat-Lang": "zh"})
    assert refused_zh.status_code == 400
    assert "先在项目的设置里填「验收命令」" in refused_zh.json()["detail"]
    assert (await client.get(LAND_URL)).json()["job"] is None

    token = app.state.scheduler.create_brain("shop-brain", "Shop Brain", ["shop"])
    denied = await client.post(LAND_URL, headers={"Authorization": f"Bearer {token}"})
    assert denied.status_code == 401
