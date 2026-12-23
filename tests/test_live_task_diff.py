"""Studio task diff reads from the Broker's Git repository."""

from __future__ import annotations

import subprocess
from functools import partial

import httpx
import pytest

from helpers import make_report, sample_project_cfg, sample_task
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app


DIFF_URL = "/api/live/tasks/task-1/diff"
INTEGRATION = "agent/custom-integration"


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Diff Test", "-c", "user.email=test@example.invalid", *args],
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
    ).strip()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def diff_setup(tmp_path, anyio_backend):
    cfg = BrokerConfig(data_dir=tmp_path / "broker", network_mode="lan")
    app = create_unified_app(cfg, auto_seed_project=False, start_local_worker=False)
    try:
        sched = app.state.scheduler
        project = sample_project_cfg("demo")
        project["git"]["integration_branch"] = INTEGRATION
        sched.register_project(project)
        bare = cfg.bare_repos_dir / "demo.git"
        work = tmp_path / "work"
        git(tmp_path, "clone", "-b", INTEGRATION, str(bare), str(work))
        run_id = sched.create_or_update_run(project_id="demo", goal="test diff")["run_id"]
        sched.submit_task_dag(
            project_id="demo", run_id=run_id,
            tasks=[sample_task(project_id="demo", run_id=run_id, task_id="task-1", title="Task")],
        )
        (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            get_diff = partial(client.get, headers={"Authorization": f"Bearer {app.state.operator_token}"})
            yield app, client, get_diff, work, bare, claim
    finally:
        app.state.storage.close()


def commit(work, message):
    git(work, "add", "-A")
    git(work, "commit", "-m", message)
    return git(work, "rev-parse", "HEAD")


def report(app, work, claim, **commits):
    git(work, "push", "origin", f"HEAD:refs/heads/{claim['branch']}")
    task_report = make_report(claim, idempotency_key=f"diff-attempt-{claim['attempt_no']}")
    task_report["git"].update(commits)
    app.state.scheduler.submit_report(task_report)


@pytest.mark.anyio
async def test_task_diff_files_stats_and_reported_head(diff_setup):
    app, _, get_diff, work, _, claim = diff_setup
    (work / "old.txt").write_text("remove me\n", encoding="utf-8")
    (work / "rename.txt").write_text("rename me\n", encoding="utf-8")
    (work / "nested").write_text("directory replacement\n", encoding="utf-8")
    base = commit(work, "Task starting point ahead of integration")
    (work / "old.txt").unlink()
    (work / "rename.txt").rename(work / "renamed [1].txt")
    (work / "nested").unlink()
    (work / "nested").mkdir()
    (work / "nested" / "child").write_text("child only\n", encoding="utf-8")
    (work / "README.md").write_text("first\nsecond\n", encoding="utf-8")
    (work / "asset.bin").write_bytes(b"\0data")
    head = commit(work, "Task change")
    report(app, work, claim, base_commit=base, head_commit=head)
    (work / "later.txt").write_text("unreported\n", encoding="utf-8")
    commit(work, "A later branch commit")
    git(work, "push", "origin", f"HEAD:refs/heads/{claim['branch']}")

    response = await get_diff(DIFF_URL, params={"project_id": "demo", "attempt_no": 1})
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    result = response.json()
    assert result["total_files"] == 6
    assert result["truncated"] is False
    files = {file["path"]: file for file in result["files"]}
    assert {
        path: (file["status"], file["additions"], file["deletions"]) for path, file in files.items()
    } == {
        "README.md": ("M", 2, 1),
        "asset.bin": ("A", 0, 0),
        "nested": ("D", 0, 1),
        "nested/child": ("A", 1, 0),
        "old.txt": ("D", 0, 1),
        "renamed [1].txt": ("R", 0, 0),
    }
    assert "+second\n" in files["README.md"]["patch"]
    assert "-remove me\n" in files["old.txt"]["patch"]
    assert files["asset.bin"]["patch"] == ""
    assert "-directory replacement\n" in files["nested"]["patch"]
    assert "child only" not in files["nested"]["patch"]
    assert "+child only\n" in files["nested/child"]["patch"]
    assert "rename to renamed [1].txt" in files["renamed [1].txt"]["patch"]
    assert all(not file["truncated"] for file in files.values())

    sched = app.state.scheduler
    sched.reject_and_requeue_task(project_id="demo", task_id="task-1", review_feedback="Try again", fresh=True)
    (retry,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
    retry_head = git(work, "rev-parse", "HEAD")
    report(app, work, retry, head_commit=retry_head, base_commit=head)
    latest = await get_diff(DIFF_URL, params={"project_id": "demo"})
    assert latest.status_code == 200, latest.text
    assert [file["path"] for file in latest.json()["files"]] == ["later.txt"]
    original = await get_diff(DIFF_URL, params={"project_id": "demo", "attempt_no": 1})
    assert original.json() == result


@pytest.mark.anyio
async def test_task_diff_limits(diff_setup):
    app, _, get_diff, work, _, claim = diff_setup
    base = git(work, "rev-parse", "HEAD")
    (work / "00-oversized.txt").write_text("大" * 8000 + "\n", encoding="utf-8")
    for i in range(105):
        size = 9000 if i < 12 else 5
        (work / f"file-{i:03}.txt").write_text("é" * size + "\n", encoding="utf-8")
    head = commit(work, "Many files")
    report(app, work, claim, base_commit=base, head_commit=head)

    response = await get_diff(DIFF_URL, params={"project_id": "demo"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["total_files"] == 106
    assert len(result["files"]) == 100
    assert result["truncated"] is True
    files = {file["path"]: file for file in result["files"]}
    for name in ("00-oversized.txt", "file-011.txt"):
        assert files[name]["truncated"] is True
        assert files[name]["patch"] == ""
        assert files[name]["additions"] == 1
    patch_sizes = [len(file["patch"].encode()) for file in files.values()]
    assert max(patch_sizes) <= 20 * 1024
    assert 180 * 1024 < sum(patch_sizes) <= 200 * 1024


@pytest.mark.anyio
async def test_task_diff_merge_base_and_missing_inputs(diff_setup):
    app, client, get_diff, work, bare, claim = diff_setup
    params = {"project_id": "demo"}
    assert (await client.get(DIFF_URL, params=params)).status_code == 401
    assert (await get_diff("/api/live/tasks/missing/diff", params=params)).status_code == 404
    assert (await get_diff(DIFF_URL, params={"project_id": "different"})).status_code == 404
    response = await get_diff(DIFF_URL, params=params)
    assert response.status_code == 409
    assert "report" in response.json()["detail"]

    # Clear the task's stored base. With neither base available, use the
    # configured integration ref, which already contains shared.txt.
    with app.state.storage.transaction() as conn:
        conn.execute("UPDATE tasks SET base_commit = NULL WHERE task_id = ?", ("task-1",))
    (work / "shared.txt").write_text("new integration change\n", encoding="utf-8")
    commit(work, "Advance integration")
    git(work, "push", "origin", f"HEAD:refs/heads/{INTEGRATION}")
    (work / "task.txt").write_text("task only\n", encoding="utf-8")
    commit(work, "Task change")
    report(app, work, claim)
    response = await get_diff(DIFF_URL, params=params)
    assert response.status_code == 200, response.text
    assert [file["path"] for file in response.json()["files"]] == ["task.txt"]

    response = await get_diff(DIFF_URL, params={**params, "attempt_no": 2})
    assert response.status_code == 409
    assert "report" in response.json()["detail"]
    git(bare, "update-ref", "-d", f"refs/heads/{claim['branch']}")
    response = await get_diff(DIFF_URL, params=params)
    assert response.status_code == 409
    assert "branch" in response.json()["detail"]


@pytest.mark.anyio
async def test_task_diff_after_the_branch_is_cleaned_up(diff_setup):
    """B107 ③: without its branch, the diff comes from the reported head, then from the task's merge commit."""
    app, _, get_diff, work, bare, claim = diff_setup
    base = git(work, "rev-parse", "HEAD")
    (work / "task.txt").write_text("task change\n", encoding="utf-8")
    head = commit(work, "Task change")
    report(app, work, claim, base_commit=base, head_commit=head)
    sched = app.state.scheduler
    assert sched.accept_and_merge_task(project_id="demo", task_id="task-1", merge_strategy="squash")["merged"]
    git(bare, "update-ref", "-d", f"refs/heads/{claim['branch']}")

    response = await get_diff(DIFF_URL, params={"project_id": "demo"})
    assert response.status_code == 200, response.text
    assert response.json()["source"] == "head_commit"
    assert [file["path"] for file in response.json()["files"]] == ["task.txt"]

    git(bare, "gc", "-q", "--prune=now")
    response = await get_diff(DIFF_URL, params={"project_id": "demo"})
    assert response.status_code == 200, response.text
    assert response.json()["source"] == "merge_commit"
    assert [file["path"] for file in response.json()["files"]] == ["task.txt"]
    assert "+task change\n" in response.json()["files"][0]["patch"]


@pytest.mark.anyio
async def test_a_rejected_attempt_never_shows_the_merge_as_its_own_diff(diff_setup):
    """B107 ③: only the accepted attempt's diff falls back to the task's merge commit."""
    app, _, get_diff, work, bare, claim = diff_setup
    sched = app.state.scheduler
    base = git(work, "rev-parse", "HEAD")
    (work / "first.txt").write_text("first try\n", encoding="utf-8")
    report(app, work, claim, base_commit=base, head_commit=commit(work, "First try"))
    sched.reject_and_requeue_task(project_id="demo", task_id="task-1", review_feedback="Redo", fresh=True)
    (retry,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
    git(work, "reset", "-q", "--hard", base)
    (work / "second.txt").write_text("second try\n", encoding="utf-8")
    report(app, work, retry, base_commit=base, head_commit=commit(work, "Second try"))
    assert sched.accept_and_merge_task(project_id="demo", task_id="task-1", merge_strategy="squash")["merged"]
    assert sched.reap_task_branches(force=True) == {"demo": 2}
    git(bare, "gc", "-q", "--prune=now")

    first = await get_diff(DIFF_URL, params={"project_id": "demo", "attempt_no": 1})
    assert first.status_code == 409
    assert first.json()["detail"]["code"] == "branch_cleaned"
    second = await get_diff(DIFF_URL, params={"project_id": "demo", "attempt_no": 2})
    assert second.status_code == 200, second.text
    assert second.json()["source"] == "merge_commit"
    assert [file["path"] for file in second.json()["files"]] == ["second.txt"]
