"""Broker publication against a local bare remote and an in-memory GitHub API."""

import asyncio
import json
import secrets
import subprocess
import threading

import httpx
import pytest

from helpers import make_report, mock_executor, sample_project_cfg, sample_task
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_git.worktree_manager import WorktreeManager


TOKEN = secrets.token_urlsafe(32)
URL = "https://github.com/example/shop/pull/42"
PR = {"number": 42, "html_url": URL}
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def app(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "data"), auto_seed_project=False)
    sched = app.state.scheduler
    token = tmp_path / "token"
    token.write_text(TOKEN, encoding="utf-8")
    cfg = sample_project_cfg("shop")
    cfg["github_pr"] = {"enabled": True, "auto": True, "repository": "example/shop", "token_ref": f"file:{token}"}
    sched.register_project(cfg)
    sched.create_or_update_run(project_id="shop", run_id="release", title="Release", goal="Ship it")
    subprocess.run(["git", "init", "--bare", str(tmp_path / "remote.git")], check=True)
    yield app
    app.state.storage.close()


def merge(sched, root):
    spec = sample_task(project_id="shop", run_id="release", task_id="item", title="Add item")
    sched.submit_task_dag(project_id="shop", run_id="release", tasks=[spec])
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
    manager = WorktreeManager(root / "repos", root / "worktrees")
    path, branch = manager.prepare_worktree(
        project_id="shop", remote_url=str(sched.config.bare_repos_dir / "shop.git"), task_id="item",
        attempt_no=1, agent_id="local-mock-1", base_commit=claim["task_spec"]["base_commit"],
    )
    (path / "item.txt").write_text("item", encoding="utf-8")
    head, pushed = manager.commit_and_push(
        wt_path=path, branch=branch, task_id="item", agent_id="local-mock-1", title="item",
    )
    report = make_report(claim, idempotency_key="release-item")
    report["git"].update(head_commit=head, pushed=pushed)
    sched.submit_report(report)
    assert sched.accept_and_merge_task(project_id="shop", task_id="item")["merged"]


async def test_publish_completed_run(app, tmp_path, caplog):
    sched = app.state.scheduler
    sched.set_land_verification_commands("shop", [{"name": "full", "cmd": "pytest", "required": True}])
    sched.register_worker({"schema_version": "1.0", "node_id": "node-1", "host_os": "linux",
                           "reported_at": utc_now_iso(), "executors": [mock_executor()]})
    calls = []
    loop_thread = threading.get_ident()

    def github(request):
        assert threading.get_ident() != loop_thread
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=[])
        post = json.loads(request.content)
        assert post["title"] == "Release"
        assert all(text in post["body"] for text in ("Ship it", "Add item", "unit-tests (passed, exit code 0)",
                                                     f"Closing check at `{commit}` passed"))
        assert "1 passed" not in post["body"] and "pytest" not in post["body"]
        return httpx.Response(201, json=PR)

    remote = str(tmp_path / "remote.git")
    args = {"push_url": remote, "http": httpx.MockTransport(github)}
    merge(sched, tmp_path)
    assert sched.get_pull_request("release") is None
    check = sched.storage.query_one("SELECT * FROM run_checks")
    commit = check["commit_sha"]
    sched.record_diagnostic_result(diag_id=check["diag_id"], result={"status": "PASSED", "checks": []})
    pending = sched.get_pull_request("release")
    assert pending["status"] == "PENDING" and pending["commit"] == commit and not calls
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE projects SET integration_commit = ?", ("a" * 40,))
    await asyncio.gather(sched.reap_pull_requests(**args), sched.reap_pull_requests(**args))
    opened = sched.get_pull_request("release")
    assert opened["status"] == "OPENED" and opened["pr_number"] == 42 and opened["pr_url"] == URL
    assert subprocess.check_output(["git", "-C", remote, "rev-parse", "bswat/release"], text=True).strip() == commit
    events = sched.list_events_since(project_id="shop")
    assert events[-1]["event_type"] == "run.pr_opened"
    assert events[-1]["payload"] == {"run_id": "release", "pr_number": 42, "pr_url": URL, "commit": commit,
                                     "head_branch": "bswat/release", "base_branch": "main", "updated": False}
    assert sched.request_pull_request("release") == opened
    await sched.reap_pull_requests(**args)
    assert calls == ["GET", "POST"]
    assert TOKEN not in json.dumps([events, pending, opened]) + caplog.text


async def test_restart_and_failure_bounds(app, tmp_path):
    sched = app.state.scheduler
    merge(sched, tmp_path)
    calls = []
    code = 503

    def github(request):
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(code, json=[PR])
        return httpx.Response(200, json=PR)

    args = {"push_url": str(tmp_path / "remote.git"), "http": httpx.MockTransport(github)}
    for _ in range(4):
        await sched.reap_pull_requests(**args)
    row = sched.get_pull_request("release")
    assert row["status"] == "FAILED" and row["attempts"] == 3 and len(calls) == 3
    assert [e["event_type"] for e in sched.list_events_since() if e["event_type"].startswith("run.pr")] == ["run.pr_failed"]
    code = 401
    sched.request_pull_request("release")
    await sched.reap_pull_requests(**args)
    row = sched.get_pull_request("release")
    assert row["status"] == "FAILED" and row["attempts"] == 1
    (item,) = sched.get_operator_inbox("shop")["items"]
    assert item["kind"] == "pr_failed" and item["reason"]["outcome"] == "auth_failed"
    sched.request_pull_request("release")
    assert sched.get_operator_inbox("shop")["total"] == 1
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE run_pull_requests SET status='PUBLISHING', attempts=1, updated_at='2000-01-01T00:00:00Z'")
    code = 200
    await sched.reap_pull_requests(**args)
    # The pull request was there; nothing in it says that we wrote its text, so it stays.
    assert calls == ["GET"] * 5 and sched.get_pull_request("release")["status"] == "OPENED"
    assert sched.get_pull_request("release")["status"] == "OPENED"
    assert sched.list_events_since()[-1]["payload"]["updated"] is True
    assert sched.get_operator_inbox("shop")["total"] == 0


async def test_operator_routes(app, tmp_path, monkeypatch):
    sched = app.state.scheduler
    path = "/api/live/projects/shop/github-pr"
    pr = "/api/live/runs/release/pull-request"
    calls = []
    monkeypatch.setattr("ma_broker.scheduling.pull_requests.publish_run_pull_request", lambda *a, **kw: calls.append(kw))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        settings = {"enabled": True, "auto": False, "repository": "", "token_ref": f"literal:{TOKEN}"}
        bad = await client.put(path, json=settings)
        assert bad.status_code == 400 and TOKEN not in bad.text
        settings["token_ref"] = f"file:{tmp_path / 'token'}"
        saved = await client.put(path, json=settings)
        read = await client.get(path)
        assert saved.json() == read.json()
        assert read.json()["github_pr"]["token_ref_configured"]
        assert TOKEN not in read.text and "file:" not in read.text
        # The project list feeds the Brain, the Studio snapshot and the dashboard: no reference there either.
        listed = next(p for p in sched.list_projects() if p["project_id"] == "shop")["config"]["github_pr"]
        assert listed == {"enabled": True, "auto": False, "repository": "", "token_ref_configured": True}
        assert sched.get_project("shop")["config"]["github_pr"]["token_ref"].startswith("file:")
        assert (await client.post(pr)).status_code == 409
        merge(sched, tmp_path)
        assert (await client.get(pr)).status_code == 404
        pending = await client.post(pr)
        assert pending.json()["status"] == "PENDING" and not calls
        assert (await client.get(pr)).json() == pending.json()
        assert (await client.put(path, json={})).status_code == 200
        assert (await client.post(pr)).status_code == 400


async def test_only_real_merges_queue_publication(app):
    sched = app.state.scheduler
    spec = sample_task(project_id="shop", run_id="release", task_id="review", title="Review", sandbox_mode="read-only")
    sched.submit_task_dag(project_id="shop", run_id="release", tasks=[spec])
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
    report = make_report(claim, idempotency_key="review")
    report["git"]["pushed"] = False
    sched.submit_report(report)
    sched.accept_and_merge_task(project_id="shop", task_id="review")
    assert sched.get_run("release")["status"] == "COMPLETED"
    assert sched.get_pull_request("release") is None


async def test_repository_from_local_origin(app, tmp_path):
    sched = app.state.scheduler
    sched.set_github_pr("shop", {"enabled": True, "auto": True, "repository": ""})
    merge(sched, tmp_path)
    source = str(tmp_path / "remote.git")
    sched.pr_source_path = lambda pid: source
    paths = []

    def github(request):
        paths.append(request.url.path)
        return httpx.Response(200, json=[] if request.method == "GET" else PR)

    args = {"push_url": source, "http": httpx.MockTransport(github)}
    await sched.reap_pull_requests(**args)
    assert "origin" in sched.get_pull_request("release")["error"] and not paths
    subprocess.run(["git", "-C", source, "remote", "add", "origin", "git@github.com:owner/project.git"], check=True)
    sched.request_pull_request("release")
    await sched.reap_pull_requests(**args)
    assert paths == ["/repos/owner/project/pulls"] * 2
