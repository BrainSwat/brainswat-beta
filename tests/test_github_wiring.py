"""F67: the two halves joined. A GitHub login made on the Integrations page is what git presents to the host, a
project is created from a repository of the list, and its run becomes a pull request, with nothing typed twice.

GitHub is `tests/fake_github.py` on a loopback socket of this process: one address is the login, the API and the
host git clones from and pushes to (`git http-backend` behind a check that the Basic password is the token that
stand-in issued). Nothing outside this machine is contacted.
"""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from helpers import make_report, sample_project_cfg, sample_task
from ma_core import git_credentials, integrations
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_git.git_http_gateway import find_git_http_backend
from ma_git.github_auth import GitHubConnection, GitHubSettings, forget_connection, set_connection
from ma_git.worktree_manager import WorktreeManager

from tests.fake_github import FakeGitHub, repo
from tests.test_github_auth import Clock
from tests.test_upstream import Recorder, Upstream, wait_job

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def basic(token: str) -> str:
    return "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()


def connect(hub, web_url: str | None = None, transport: httpx.BaseTransport | None = None) -> GitHubConnection:
    """This data directory's GitHub connection, talking to the stand-in; time passes only when the test says so."""
    def wait(cancel: threading.Event, seconds: float) -> bool:
        hub.clock.now += seconds
        return cancel.is_set()

    settings = GitHubSettings(client_id="Iv1.wiring", web_url=web_url or hub.address, api_url=hub.address)
    hub.conn = set_connection(GitHubConnection(
        hub.data_dir, settings=settings, transport=transport, clock=hub.clock, wait=wait, spawn=hub.pollers.append,
    ))
    return hub.conn


async def login(hub) -> dict:
    """The device login as the operator makes it: ask for a code, approve it on GitHub, the poller saves the login."""
    started = await hub.client.post("/api/live/github/login")
    assert started.json()["state"] == "pending", started.text
    hub.fake.decision = "approve"
    await asyncio.to_thread(hub.pollers.pop())
    return json.loads(hub.conn.path.read_text(encoding="utf-8"))


@pytest.fixture
async def hub(tmp_path):
    try:
        find_git_http_backend()
    except (FileNotFoundError, OSError):
        pytest.skip("git http-backend is not installed")
    remote = Upstream(tmp_path)  # <tmp>/host/team/shop.git, default branch `trunk`
    fake = FakeGitHub()
    fake.pull_url = "https://github.test"
    data_dir = tmp_path / "broker"
    with fake.serve(git_root=remote.bare.parent.parent) as address:
        fake.installations = [{
            "id": 101, "account": {"login": "team", "type": "Organization"}, "repository_selection": "selected",
            "repositories": [repo("team/shop", private=True, default_branch="trunk", host=address)],
        }]
        app = create_unified_app(BrokerConfig(data_dir=data_dir), auto_seed_project=False)
        try:
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            ) as client:
                found = SimpleNamespace(
                    app=app, client=client, sched=app.state.scheduler, fake=fake, remote=remote, address=address,
                    host=address.removeprefix("http://"), data_dir=data_dir, clock=Clock(), pollers=[], conn=None,
                    tmp=tmp_path,
                )
                connect(found)
                yield found
        finally:
            forget_connection(data_dir)
            app.state.storage.close()


def merge_one_task(hub, project_id: str, run_id: str) -> str:
    """A run with one accepted, merged task, as a Worker would leave it; returns the integration commit."""
    sched = hub.sched
    sched.create_or_update_run(project_id=project_id, run_id=run_id, title="Release", goal="Ship it")
    sched.submit_task_dag(project_id=project_id, run_id=run_id, tasks=[
        sample_task(project_id=project_id, run_id=run_id, task_id="item", title="Add item"),
    ])
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["local-mock-1"])
    manager = WorktreeManager(hub.tmp / "repos", hub.tmp / "worktrees")
    path, branch = manager.prepare_worktree(
        project_id=project_id, remote_url=str(sched.config.bare_repos_dir / f"{project_id}.git"), task_id="item",
        attempt_no=1, agent_id="local-mock-1", base_commit=claim["task_spec"]["base_commit"],
    )
    (path / "item.txt").write_text("item", encoding="utf-8")
    head, pushed = manager.commit_and_push(wt_path=path, branch=branch, task_id="item", agent_id="local-mock-1", title="item")
    report = make_report(claim, idempotency_key=f"{run_id}-item")
    report["git"].update(head_commit=head, pushed=pushed)
    sched.submit_report(report)
    assert sched.accept_and_merge_task(project_id=project_id, task_id="item")["merged"]
    assert sched.get_run(run_id)["status"] == "COMPLETED"
    return sched.get_project(project_id)["integration_commit"]


async def publish(hub, run_id: str) -> dict:
    """Let the Broker's publisher work until the run's pull request is settled (it also ticks on its own)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 120
    while loop.time() < deadline:
        await hub.sched.reap_pull_requests()
        row = hub.sched.get_pull_request(run_id)
        if row["status"] in ("OPENED", "FAILED"):
            return row
        await asyncio.sleep(0.02)
    raise AssertionError("the pull request was not settled")


# ---------------------------------------------------------------- the whole chain


async def test_login_to_clone_to_result_branch_to_pull_request_and_the_tokens_stay_in_their_file(hub, monkeypatch, caplog):
    client, fake, remote, sched = hub.client, hub.fake, hub.remote, hub.sched
    record = Recorder(monkeypatch, caplog)
    address = f"{hub.address}/team/shop.git"
    # Where the login is asked for its token (it may renew it over the network): never on the server's loop.
    asked_on: list[int] = []
    ask = integrations.git_credentials
    monkeypatch.setattr(integrations, "git_credentials", lambda *a: asked_on.append(threading.get_ident()) or ask(*a))
    body = {"project_id": "shop", "source": "url", "url": address}

    # Not connected: the host shows nothing without a login, and connecting is named as one of the ways in.
    refused = await record.call(client, "POST", "/api/live/projects", json=body)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "auth_required")
    assert refused.json()["detail"]["integration"] == "github" and "connect GitHub in Integrations" in refused.json()["detail"]["message"]

    saved = await login(hub)
    assert saved["access_token"] == fake.access_token and saved["login"] == "octo-dev"

    # The list the dialog offers: picking a repository gives the address and the branch.
    listed = await record.call(client, "GET", "/api/live/github/repositories")
    (picked,) = listed.json()["installations"][0]["repositories"]
    assert (picked["clone_url"], picked["default_branch"], picked["can_push"]) == (address, "trunk", True)

    # Switched off, the login is not used: the same clone is refused as needing a token, and GitHub is not named.
    await record.call(client, "POST", "/api/live/integrations/github/enabled", json={"enabled": False})
    off = (await record.call(client, "POST", "/api/live/projects", json=body)).json()["detail"]
    assert off["code"] == "auth_required" and "integration" not in off and "GitHub" not in off["message"]
    assert not [seen for seen in fake.git_seen if seen] and sched.get_project("shop") is None
    await record.call(client, "POST", "/api/live/integrations/github/enabled", json={"enabled": True})

    # Created from the picked repository: git presented the saved login's token, as the Basic password.
    created = await record.call(client, "POST", "/api/live/projects", json={**body, "url": picked["clone_url"], "branch": picked["default_branch"]})
    assert created.status_code == 200, created.text
    assert (await wait_job(client))["outcome"] == "imported"
    assert sched.get_project("shop")["integration_commit"] == remote.first
    assert basic(saved["access_token"]) in fake.git_seen

    shown = (await record.call(client, "GET", "/api/live/projects/shop/upstream")).json()["credential"]
    assert (shown["set"], shown["source"], shown["login"]["account"], shown["set_at"]) == (True, "integration", "octo-dev", "2027-01-15T08:00:05Z")

    # Nine hours later the token has expired: the next git call renews it first, and the host accepts the new one.
    hub.clock.now += 9 * 3600
    new = remote.add("more.py")
    await record.call(client, "POST", "/api/live/projects/shop/upstream/sync")
    assert (await wait_job(client))["new_commit"] == new
    renewed = json.loads(hub.conn.path.read_text(encoding="utf-8"))["access_token"]
    assert fake.refresh_count == 1 and renewed != saved["access_token"] and basic(renewed) in fake.git_seen

    await record.call(client, "POST", "/api/live/projects/shop/upstream/push")
    pushed = await wait_job(client)
    assert pushed["outcome"] == "pushed" and remote.head("bswat/agent-integration") == remote.first
    record.responses.append(json.dumps(pushed))

    # A finished run becomes a pull request with no repository name and no token file filled in anywhere.
    commit = merge_one_task(hub, "shop", "release")
    settings = (await record.call(client, "GET", "/api/live/projects/shop/github-pr")).json()
    assert settings["github_pr"] == {"enabled": True, "auto": False, "repository": "", "token_ref_configured": False}
    assert settings["target"] == {"available": True, "reason": None, "from_upstream": True, "host": hub.host,
                                  "repository": "team/shop", "base": "trunk"}
    assert settings["credential"]["source"] == "integration"
    asked = await record.call(client, "POST", "/api/live/runs/release/pull-request")
    assert (asked.status_code, asked.json()["status"], asked.json()["base_branch"]) == (200, "PENDING", "trunk")
    opened = await publish(hub, "release")
    assert (opened["status"], opened["pr_number"], opened["pr_url"]) == ("OPENED", 1, "https://github.test/team/shop/pull/1")
    (pull,) = fake.pulls
    assert (pull["owner"], pull["repo"], pull["base"], pull["head"], pull["title"]) == ("team", "shop", "trunk", "bswat/release", "Release")
    assert remote.head("bswat/release") == commit and remote.head("trunk") == new
    # Asked by the two refused creations, the creation, the first fetch, the sync, the push and the pull request.
    assert len(asked_on) == 7 and threading.get_ident() not in asked_on

    # The tokens GitHub issued are in the login file and nowhere else: not in SQLite, Studio's state, an event, a
    # log line, a response or an argument list. The first pair was replaced by the renewal and is in no file at all.
    record.responses.append((await client.get("/api/state")).text)
    record.responses.append(json.dumps(sched.conversation_feed("run:release")))
    assert len(fake.issued) == 4 and len(fake.device_codes) == 1
    current = {fake.access_token, fake.refresh_token}
    for secret in fake.secrets():
        record.assert_token_nowhere(hub.app, secret, holders=["secrets/github-app-login.json"] if secret in current else [])

    # Disconnected, the login is gone from this machine: the same repository is again refused as needing a token.
    await record.call(client, "POST", "/api/live/github/disconnect")
    check = (await record.call(client, "GET", "/api/live/projects/shop/upstream?check=true")).json()
    assert check["check"]["error"]["code"] == "auth_required" and check["credential"]["set"] is False
    again = await record.call(client, "POST", "/api/live/projects", json={**body, "project_id": "shop2"})
    assert (again.status_code, again.json()["detail"]["code"]) == (400, "auth_required")
    for secret in fake.secrets():
        record.assert_token_nowhere(hub.app, secret, holders=[])


# ---------------------------------------------------------------- one order for a host's credential


async def test_one_order_for_a_hosts_credential_and_studio_reads_it_without_asking_github(hub, tmp_path):
    sched, fake = hub.sched, hub.fake
    connect(hub, web_url="https://github.com", transport=fake.transport())  # the login speaks for github.com
    token_file = tmp_path / "pr-token"
    token_file.write_text("file-token", encoding="utf-8")
    sched.register_project({**sample_project_cfg("shop"), "github_pr": {"enabled": True, "token_ref": f"file:{token_file}"}})

    async def used(host="github.com"):
        found = await asyncio.to_thread(sched.upstream_credential, host, "shop")
        return (found["source"], found["token"]) if found else None

    def shown(host="github.com"):
        fake.requests.clear()
        status = sched.upstream_credential_status(host, "shop")  # on the loop, as the route calls it
        assert fake.requests == [] and "token" not in (status or {})  # GitHub was not asked; no secret in it
        return (status["set"], status["source"], (status.get("login") or {}).get("account")) if status else None

    with pytest.raises(RuntimeError):  # the lookup may wait on the network: refused on the event loop
        sched.upstream_credential("github.com", "shop")
    assert await used() == ("github_pr", "file-token") and shown() == (True, "github_pr", None)

    saved = await login(hub)
    assert await used() == ("integration", saved["access_token"])
    assert shown() == (True, "integration", "octo-dev")
    assert sched.upstream_credential_status("github.com", "shop")["set_at"] == "2027-01-15T08:00:05Z"  # connected since
    assert await used("git.example.test") is None and shown("git.example.test") is None  # another host gets nothing

    git_credentials.set_host_credential(hub.data_dir, "github.com", "stored-token")
    assert await used() == ("operator", "stored-token") and shown() == (True, "operator", None)
    git_credentials.remove_host_credential(hub.data_dir, "github.com")

    integrations.set_enabled(hub.data_dir, "github", False)  # off: the saved login is not used and not shown
    assert await used() == ("github_pr", "file-token") and shown() == (True, "github_pr", None)


# ---------------------------------------------------------------- a refusal names its likely cause


async def test_a_refusal_says_what_the_login_cannot_reach_or_that_it_must_be_connected_again(hub):
    client, fake, remote = hub.client, hub.fake, hub.remote
    subprocess.run(["git", "clone", "-q", "--bare", str(remote.bare), str(remote.bare.parent / "docs.git")], check=True)
    await login(hub)

    # A repository the App was not given: GitHub answers "not found" to the login, and the message says why.
    hidden = await client.post("/api/live/projects", json={"project_id": "docs", "source": "url", "url": f"{hub.address}/team/docs.git"})
    detail = hidden.json()["detail"]
    assert (hidden.status_code, detail["code"], detail["account"]) == (400, "login_no_access", "octo-dev")
    assert detail["access_url"] == f"{hub.address}/apps/brainswat/installations/new" and detail["access_url"] in detail["message"]
    assert hub.sched.get_project("docs") is None

    # Reachable but read-only: the project is created, and the refused push says the same thing.
    fake.installations[0]["repositories"].append(repo("team/docs", push=False, default_branch="trunk", host=hub.address))
    created = await client.post("/api/live/projects", json={"project_id": "docs", "source": "url", "url": f"{hub.address}/team/docs.git"})
    assert created.status_code == 200 and (await wait_job(client, "docs"))["outcome"] == "imported"
    await client.post("/api/live/projects/docs/upstream/push")
    pushed = await wait_job(client, "docs")
    assert (pushed["outcome"], pushed["code"], pushed["account"]) == ("failed", "login_no_access", "octo-dev")
    assert "bswat/agent-integration" not in subprocess.run(
        ["git", "-C", str(remote.bare.parent / "docs.git"), "branch", "--list"], capture_output=True, text=True, check=True,
    ).stdout

    # The login was revoked on GitHub: renewing it fails, and that is what is said, not "needs a token".
    hub.clock.now += 9 * 3600
    fake.refresh_error = "bad_refresh_token"
    stale = (await client.get("/api/live/projects/docs/upstream?check=true")).json()
    assert (stale["check"]["error"]["code"], stale["check"]["error"]["account"]) == ("login_reconnect", "octo-dev")
    assert (stale["credential"]["set"], stale["credential"]["login"]["state"]) == (False, "needs_reconnect")
    for text in (hidden.text, json.dumps(pushed), json.dumps(stale)):
        assert not [secret for secret in fake.secrets() if secret in text]


# ---------------------------------------------------------------- where a pull request goes


async def test_a_pull_request_goes_where_the_projects_address_says_and_nowhere_for_another_host(hub, tmp_path, monkeypatch):
    sched = hub.sched
    calls: list[dict] = []
    answer = {"outcome": "error", "reason": "stop here"}
    monkeypatch.setattr(
        "ma_broker.scheduling.pull_requests.publish_run_pull_request",
        lambda bare, **kwargs: calls.append(kwargs) or dict(answer),
    )
    monkeypatch.setattr(sched, "_pr_body", lambda run, commit: "body")

    def project(project_id: str, url: str, **extra) -> dict:
        sched.register_project({**sample_project_cfg(project_id), "upstream": {"url": url, "branch": "develop"}, **extra})
        sched.create_or_update_run(project_id=project_id, run_id=f"{project_id}-run", title="Run", goal="")
        return sched.pull_request_target(sched.get_project(project_id))

    async def publish_now(project_id: str) -> dict:
        row = {"project_id": project_id, "run_id": f"{project_id}-run", "head_branch": f"bswat/{project_id}-run",
               "base_branch": "develop", "commit": "a" * 40}
        result = await asyncio.to_thread(sched._publish_pr, row, None, None)
        return calls[-1] if result.get("reason") == "stop here" else result

    # github.com, with no GitHub PR settings and the integration not connected: on, to the address's repository.
    target = project("app", "https://github.com/acme/app.git")
    assert {key: target[key] for key in ("available", "enabled", "from_upstream", "host", "repository", "base", "remote")} == {
        "available": True, "enabled": True, "from_upstream": True, "host": "github.com", "repository": "acme/app",
        "base": "develop", "remote": "https://github.com/acme/app.git"}
    assert (await publish_now("app"))["outcome"] == "auth_failed"  # nothing to open it with yet
    git_credentials.set_host_credential(hub.data_dir, "github.com", "stored-token")
    sent = await publish_now("app")
    assert (sent["owner"], sent["repo"], sent["base_branch"], sent["host"], sent["push_url"], sent["api_base"], sent["token"]) == (
        "acme", "app", "develop", "github.com", "https://github.com/acme/app.git", "https://api.github.com", "stored-token")
    # A token file named in the settings still wins; switching pull requests off there is respected.
    token_file = tmp_path / "pr-token"
    token_file.write_text("file-token", encoding="utf-8")
    sched.set_github_pr("app", {"enabled": True, "token_ref": f"file:{token_file}"})
    assert (await publish_now("app"))["token"] == "file-token"
    sched.set_github_pr("app", {"enabled": False})
    with pytest.raises(ValueError, match="not enabled"):
        sched.request_pull_request("app-run")

    # Another host: nowhere to open one. Asking is refused in plain words and the conversation says why.
    elsewhere = project("lab", "https://git.example.test/acme/lab.git")
    assert (elsewhere["available"], elsewhere["reason"], elsewhere["host"]) == (False, "other_host", "git.example.test")
    with pytest.raises(ValueError, match="git.example.test"):
        sched.request_pull_request("lab-run")
    state = sched.conversation_feed("run:lab-run")["state"]
    assert (state["github_pr"], state["pull_request_unavailable"]) == (False, {"reason": "other_host", "host": "git.example.test"})
    assert (await publish_now("lab"))["outcome"] == "disabled"

    # The GitHub the login was made on (here the stand-in's address): its API, with the login's token. Off: gone.
    own = f"{hub.address}/team/shop.git"
    assert project("shop", own)["reason"] == "other_host"  # not connected yet
    saved = await login(hub)
    assert sched.pull_request_target(sched.get_project("shop"))["available"] is True
    assert sched.conversation_feed("run:shop-run")["state"]["github_pr"] is True
    sent = await publish_now("shop")
    assert (sent["owner"], sent["repo"], sent["host"], sent["push_url"], sent["api_base"], sent["token"]) == (
        "team", "shop", hub.host, own, hub.address, saved["access_token"])
    # GitHub refusing the login for this repository is said as that, with the page where its reach is changed; the
    # same answer to a token the operator supplied stays what it was.
    answer.update(outcome="not_found", reason="Not Found")
    refused = await publish_now("shop")
    assert refused["outcome"] == "login_no_access"
    assert all(part in refused["reason"] for part in (hub.fake.login, "team/shop", "/installations/new"))
    sched.set_github_pr("app", {"enabled": True, "token_ref": f"file:{token_file}"})
    assert (await publish_now("app"))["outcome"] == "not_found"
    answer.update(outcome="error", reason="stop here")
    integrations.set_enabled(hub.data_dir, "github", False)
    assert sched.pull_request_target(sched.get_project("shop"))["reason"] == "other_host"
    assert sched.pull_request_target(sched.get_project("app"))["available"] is True  # github.com needs no integration
