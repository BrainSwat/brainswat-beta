"""F67 part 1: a project created from a git address, host tokens, sync from the upstream and the result branch.

Upstreams are local bare repositories; the authenticated one is `git http-backend` behind a Basic-auth check on a
loopback socket in this process (no server process is started and nothing outside this machine is contacted).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import secrets
import socket
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from ma_core import git_credentials
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_git import upstream as upstream_git
from ma_git.git_http_gateway import _parse_cgi_response, find_git_http_backend
from ma_git.upstream import UpstreamError, normalize_upstream_url, probe_upstream, push_commit

TOKEN = "tok-" + secrets.token_hex(16)
pytestmark = pytest.mark.anyio


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(work, name, text="x\n", message=None):
    (Path(work) / name).write_text(text, encoding="utf-8")
    git(work, "add", name)
    git(work, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", message or name)
    return git(work, "rev-parse", "HEAD")


class Upstream:
    """A bare repository standing in for the git host, and a clone to make commits in it with."""

    def __init__(self, root: Path) -> None:
        self.bare, self.work = root / "host" / "team" / "shop.git", root / "upstream-work"
        self.bare.parent.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "--bare", str(self.bare)], check=True)
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)
        git(self.work, "checkout", "-q", "-b", "trunk")
        self.first = commit(self.work, "app.py", "print('hi')\n")
        git(self.work, "push", "-q", str(self.bare), "trunk")
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/trunk")

    def add(self, name, *, branch="trunk", amend=False):
        git(self.work, "checkout", "-q", branch)
        if amend:
            git(self.work, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--amend", "-m", name)
            sha = git(self.work, "rev-parse", "HEAD")
            git(self.work, "push", "-q", "--force", str(self.bare), branch)
        else:
            sha = commit(self.work, name)
            git(self.work, "push", "-q", str(self.bare), branch)
        return sha

    def head(self, branch):
        return git(self.bare, "rev-parse", "--verify", f"refs/heads/{branch}")

    def branches(self):
        return set(git(self.bare, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def remote(tmp_path):
    return Upstream(tmp_path)


@pytest.fixture
async def server(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            yield app, client
    finally:
        app.state.storage.close()


@pytest.fixture
def git_host(tmp_path, remote):
    """The upstream over HTTP, readable and writable only with TOKEN as the Basic password."""
    try:
        backend = find_git_http_backend()
    except (FileNotFoundError, OSError):
        pytest.skip("git http-backend is not installed")
    seen: list[str] = []
    expected = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            auth = self.headers.get("Authorization", "")
            seen.append(auth)
            if auth != expected:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="test"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            path, _, query = self.path.partition("?")
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            env = {
                **os.environ, "GIT_PROJECT_ROOT": str(remote.bare.parent.parent), "GIT_HTTP_EXPORT_ALL": "1",
                "REQUEST_METHOD": self.command, "PATH_INFO": path, "QUERY_STRING": query, "REMOTE_USER": "operator",
                "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
                "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
            }
            status, headers, out = _parse_cgi_response(
                subprocess.run([str(backend)], input=body, env=env, capture_output=True, check=False).stdout
            )
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_POST = do_GET

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host = f"127.0.0.1:{httpd.server_address[1]}"
    try:
        yield {"url": f"http://{host}/team/shop.git", "host": host, "seen": seen}
    finally:
        httpd.shutdown()
        httpd.server_close()


async def wait_job(client, project_id="shop"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 60
    while loop.time() < deadline:
        job = (await client.get(f"/api/live/projects/{project_id}/upstream/job")).json()["job"]
        if job and job["status"] == "done":
            return job["result"]
        await asyncio.sleep(0.02)
    raise AssertionError("upstream job did not finish")


async def create(client, url, **extra):
    res = await client.post("/api/live/projects", json={"project_id": "shop", "source": "url", "url": url, **extra})
    if res.status_code != 200:
        return res
    return await wait_job(client)


def events(app):
    return app.state.scheduler.list_events_since(project_id="shop", limit=500)


def bare(app, project_id="shop"):
    return app.state.scheduler.config.bare_repos_dir / f"{project_id}.git"


# ---------------------------------------------------------------- A: create from an address


@pytest.mark.parametrize("named, as_file_url", [(None, False), ("release", True)])
async def test_create_from_address_starts_at_the_default_or_the_named_branch(server, remote, named, as_file_url):
    app, client = server
    git(remote.work, "checkout", "-q", "-b", "release")
    release = remote.add("release.txt", branch="release")
    url = remote.bare.as_uri() if as_file_url else str(remote.bare)
    result = await create(client, url, **({"branch": named} if named else {}))
    branch, head = (named, release) if named else ("trunk", remote.first)
    assert (result["outcome"], result["branch"], result["commit"]) == ("imported", branch, head)
    project = app.state.scheduler.get_project("shop")
    assert project["integration_commit"] == head
    assert project["config"]["upstream"] == {"url": url, "branch": branch}
    assert project["config"]["git"]["protected_branches"] == [branch]
    # The Broker keeps its own copy of the upstream branch; the staging ref is gone, as after a pushed import.
    assert git(bare(app), "rev-parse", f"refs/heads/{branch}") == head
    assert git(bare(app), "for-each-ref", "refs/heads/import/") == ""
    (event,) = [e for e in events(app) if e["event_type"] == "project.imported"]
    assert event["payload"]["source"] == "url"


def closed_port_url():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}/team/shop.git"


@pytest.mark.parametrize("case, code", [
    ("refused_connection", "unreachable"), ("no_repository", "not_found"), ("missing_branch", "branch_not_found"),
    ("empty", "empty_repository"), ("ssh", "invalid_address"), ("credential", "credential_in_address"),
    ("remote_http", "invalid_address"), ("ext", "invalid_address"),
])
async def test_create_refuses_in_plain_words_and_creates_nothing(server, remote, tmp_path, case, code):
    app, client = server
    body = {}
    if case == "refused_connection":
        url = closed_port_url()
    elif case == "no_repository":
        url = str(tmp_path / "nowhere")
    elif case == "missing_branch":
        url, body = str(remote.bare), {"branch": "nope"}
    elif case == "empty":
        url = str(tmp_path / "empty.git")
        subprocess.run(["git", "init", "-q", "--bare", url], check=True)
    else:
        url = {"ssh": "git@github.com:team/shop.git", "credential": f"https://user:{TOKEN}@example.test/team/shop.git",
               "remote_http": "http://example.test/team/shop.git", "ext": "ext::sh -c 'touch pwned'"}[case]
    res = await create(client, url, **body)
    assert res.status_code == 400, res.text
    detail = res.json()["detail"]
    assert detail["code"] == code and detail["message"]
    assert TOKEN not in res.text
    assert app.state.scheduler.get_project("shop") is None
    assert not bare(app).exists()


async def test_a_failed_first_fetch_leaves_a_project_that_can_fetch_again(server, remote, monkeypatch):
    app, client = server
    real = upstream_git.fetch_upstream
    monkeypatch.setattr(
        "ma_core.serve_routes.live_upstream.fetch_upstream",
        lambda *a, **k: (_ for _ in ()).throw(UpstreamError("timeout", "Git did not finish within 5 seconds and was stopped")),
    )
    failed = await create(client, str(remote.bare))
    assert (failed["outcome"], failed["code"]) == ("failed", "timeout")
    project = app.state.scheduler.get_project("shop")
    assert project["integration_commit"] is None and project["config"]["upstream"]["branch"] == "trunk"
    monkeypatch.setattr("ma_core.serve_routes.live_upstream.fetch_upstream", real)
    assert (await client.post("/api/live/projects/shop/import", json={"source": "url"})).status_code == 200
    assert (await wait_job(client))["outcome"] == "imported"
    assert app.state.scheduler.get_project("shop")["integration_commit"] == remote.first


def test_git_never_prompts_and_a_call_past_its_time_limit_is_stopped_with_its_helpers(monkeypatch, remote):
    seen = {}

    class Stuck:
        pid, returncode = 4321, None

        def __init__(self, args, **kwargs):
            seen.update(kwargs, args=args)

        def communicate(self, timeout=None):
            seen.setdefault("waits", []).append(timeout)
            if len(seen["waits"]) == 1:
                raise subprocess.TimeoutExpired("git", timeout)
            return "", ""

        def kill(self):
            seen["killed"] = "process only"

    monkeypatch.setattr(subprocess, "Popen", Stuck)
    monkeypatch.setenv("GIT_CURL_VERBOSE", "1")  # would print the Authorization header into the output
    monkeypatch.setenv("GIT_TRACE_CURL", "1")
    monkeypatch.setattr(os, "killpg", lambda pid, sig: seen.update(killed=("group", pid)), raising=False)
    monkeypatch.setattr(subprocess, "run", lambda args, **k: seen.update(killed=("group", int(args[-1]))))
    with pytest.raises(UpstreamError) as stopped:
        probe_upstream(str(remote.bare), timeout=7)
    assert stopped.value.code == "timeout" and "7 seconds" in str(stopped.value)
    assert seen["killed"] == ("group", 4321) and seen["waits"][0] == 7
    env = seen["env"]
    assert (env["GIT_TERMINAL_PROMPT"], env["GIT_ASKPASS"], env["SSH_ASKPASS"]) == ("0", "", "")
    assert env["GIT_ALLOW_PROTOCOL"] == "http:https:file" and seen["stdin"] == subprocess.DEVNULL
    assert not [key for key in env if key == "GIT_CURL_VERBOSE" or key.startswith("GIT_TRACE")]
    assert seen.get("start_new_session") or seen.get("creationflags")


def test_an_address_the_accounts_git_config_rewrites_to_another_protocol_is_named_as_that(tmp_path, monkeypatch, remote):
    # A common setting: url.<ssh address>.insteadOf = <https address>. Git then refuses the protocol BrainSwat does
    # not allow; the address here is on this machine, and git stops before it connects to anything.
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text('[url "ssh://git@127.0.0.1:1/"]\n\tinsteadOf = http://127.0.0.1:1/\n', encoding="utf-8")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    with pytest.raises(UpstreamError) as refused:
        probe_upstream("http://127.0.0.1:1/team/shop.git")
    assert refused.value.code == "protocol_rewritten" and "transport 'ssh' not allowed" in refused.value.detail
    assert "rewrites this address to another protocol (ssh)" in refused.value.message and "insteadOf" in refused.value.message
    pushed = push_commit(remote.bare, remote="http://127.0.0.1:1/team/shop.git", commit=remote.first, branch="bswat/x", refuse_branches=[])
    assert (pushed["outcome"], pushed["code"]) == ("error", "protocol_rewritten")


def test_a_host_that_shows_nothing_without_a_login_is_private_or_a_wrong_address():
    # GitHub gives one answer for a private repository and for one that does not exist; so does the message.
    said = upstream_git.failure(subprocess.CompletedProcess(
        [], 128, "", "fatal: could not read Username for 'https://github.com': terminal prompts disabled"), None)
    assert (said.code, said.message) == ("auth_required", "The host did not show this repository without a login: "
                                         "it is private (store a token for the host) or the address is wrong.")


# ---------------------------------------------------------------- B: credentials


def test_credential_file_is_private_and_holds_what_an_expiring_login_needs(tmp_path):
    data = tmp_path / "data"
    shown = git_credentials.set_host_credential(data, "GitHub.com", TOKEN)
    assert shown == {"host": "github.com", "set": True, "username": "x-access-token", "set_at": shown["set_at"],
                     "source": "operator", "expires_at": None}
    path = data / "secrets" / "git-credentials.json"
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # A login that issues expiring tokens replaces the entry, with the refresh token beside it.
    renewed = "tok-" + secrets.token_hex(8)
    git_credentials.set_host_credential(
        data, "github.com", renewed, source="device_login", expires_at="2027-01-01T08:00:00Z",
        refresh_token="refresh-" + TOKEN, refresh_expires_at="2027-07-01T00:00:00Z",
    )
    entry = git_credentials.get_host_credential(data, "github.com")
    assert (entry["token"], entry["refresh_token"], entry["expires_at"]) == (renewed, "refresh-" + TOKEN, "2027-01-01T08:00:00Z")
    assert TOKEN not in json.dumps(git_credentials.list_host_credentials(data))
    assert [p.name for p in path.parent.iterdir()] == ["git-credentials.json"]  # no staging file left behind
    for bad in ("", "two\nlines", " padded ", "naïve"):
        with pytest.raises(git_credentials.GitCredentialError) as refused:
            git_credentials.set_host_credential(data, "github.com", bad)
        assert bad.strip() == "" or bad.strip() not in str(refused.value)
    assert git_credentials.remove_host_credential(data, "github.com") is True
    assert git_credentials.get_host_credential(data, "github.com") is None


async def test_token_routes_are_write_only(server):
    app, client = server
    saved = await client.put("/api/live/git-credentials", json={"url": "https://Git.Example.test/team/shop.git", "token": TOKEN})
    listed = await client.get("/api/live/git-credentials")
    assert saved.status_code == 200 and [h["host"] for h in listed.json()["hosts"]] == ["git.example.test"]
    assert listed.json()["hosts"][0]["set_at"] and TOKEN not in saved.text + listed.text
    refused = await client.put("/api/live/git-credentials", json={"host": "git.example.test", "token": TOKEN + "\nhost=evil"})
    assert refused.status_code == 400 and TOKEN not in refused.text
    assert (await client.put("/api/live/git-credentials", json={"url": "/srv/git/shop.git", "token": TOKEN})).status_code == 400
    removed = await client.delete("/api/live/git-credentials/git.example.test")
    assert removed.json() == {"host": "git.example.test", "removed": True}
    assert (await client.get("/api/live/git-credentials")).json() == {"hosts": []}


async def test_host_token_wins_and_the_github_pr_token_file_still_works(server, tmp_path, monkeypatch):
    app, client = server
    sched = app.state.scheduler
    from helpers import sample_project_cfg

    token_file = tmp_path / "pr-token"
    token_file.write_text("file-" + TOKEN, encoding="utf-8")
    cfg = sample_project_cfg("shop")
    cfg["github_pr"] = {"enabled": True, "repository": "team/shop", "token_ref": f"file:{token_file}"}
    sched.register_project(cfg)

    # Looked up where git runs, on a thread: a login may renew its token over the network (refused on the loop).
    async def credential(host):
        return await asyncio.to_thread(sched.upstream_credential, host, "shop")

    assert (await credential("github.com"))["token"] == "file-" + TOKEN  # F45's file, as a fallback
    assert await credential("git.example.test") is None
    assert sched.upstream_credential_status("github.com", "shop")["source"] == "github_pr"
    git_credentials.set_host_credential(sched.config.data_dir, "github.com", TOKEN)
    assert (await credential("github.com"))["token"] == TOKEN
    # F45 keeps using the file its settings name; without one it uses the token stored for github.com.
    used = []
    monkeypatch.setattr(
        "ma_broker.scheduling.pull_requests.publish_run_pull_request",
        lambda *a, **k: used.append(k["token"]) or {"outcome": "error", "reason": "stop here"},
    )
    monkeypatch.setattr(sched, "_pr_body", lambda run, commit: "body")
    monkeypatch.setattr(sched, "get_run", lambda run_id: {"run_id": run_id, "title": "Run", "goal": ""})
    row = {"project_id": "shop", "run_id": "r1", "head_branch": "bswat/r1", "base_branch": "main", "commit": "a" * 40}
    await asyncio.to_thread(sched._publish_pr, row, None, None)
    sched.set_github_pr("shop", {"enabled": True, "repository": "team/shop"})
    stored = sched.get_project("shop")["config"]["github_pr"]
    stored.pop("token_ref")
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE projects SET config_json = ? WHERE project_id = 'shop'",
                     (sched.storage.dumps({**sched.get_project("shop")["config"], "github_pr": stored}),))
    await asyncio.to_thread(sched._publish_pr, row, None, None)
    assert used == ["file-" + TOKEN, TOKEN]


def test_git_output_is_redacted_before_it_is_shown():
    credential = {"token": TOKEN, "refresh_token": "refresh-" + TOKEN}
    stderr = (f"fatal: unable to access 'https://x-access-token:{TOKEN}@example.test/a.git/': denied for {TOKEN} "
              f"and refresh-{TOKEN}\nremote: https://bob:hunter2hunter2@example.test/b.git")
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    shown = upstream_git.redact(stderr + f"\n=> Send header: Authorization: Basic {basic}", credential)
    assert basic not in shown and TOKEN not in shown and "hunter2hunter2" not in shown and "bob" not in shown
    assert "https://example.test/a.git/" in shown
    failed = upstream_git.failure(subprocess.CompletedProcess([], 128, "", f"fatal: Authentication failed for {TOKEN}"), credential)
    assert failed.code == "auth_failed" and TOKEN not in str(failed)


class Recorder:
    """Everything the operator's token could leak into while the Broker works with an authenticated upstream."""

    def __init__(self, monkeypatch, caplog):
        self.argv: list[str] = []
        self.responses: list[str] = []
        caplog.set_level(logging.DEBUG)
        self.caplog = caplog
        real = subprocess.Popen
        recorder = self

        class Recording(real):
            def __init__(self, args, *a, **k):
                recorder.argv.append(repr(args))
                super().__init__(args, *a, **k)

        monkeypatch.setattr(subprocess, "Popen", Recording)

    async def call(self, client, method, url, **kwargs):
        res = await client.request(method, url, **kwargs)
        self.responses.append(res.text)
        return res

    def assert_token_nowhere(self, app, token, holders=("secrets/git-credentials.json",)):
        """`holders`: the only files under the data directory that may hold the token."""
        data_dir = app.state.scheduler.config.data_dir
        found = []
        for path in data_dir.rglob("*"):
            if path.is_file() and token.encode() in path.read_bytes():
                found.append(path.relative_to(data_dir).as_posix())
        assert found == list(holders)
        assert self.argv and token not in "\n".join(self.argv)
        assert token not in "\n".join(self.responses) and token not in self.caplog.text
        sched = app.state.scheduler
        assert token not in json.dumps(sched.list_projects()) + json.dumps(events(app))


async def test_token_reaches_git_over_http_and_appears_nowhere_else(server, remote, git_host, monkeypatch, caplog):
    app, client = server
    record = Recorder(monkeypatch, caplog)
    body = {"project_id": "shop", "source": "url", "url": git_host["url"]}
    # Without a token the host answers 401 and git must not prompt: a plain refusal, nothing created.
    missing = await record.call(client, "POST", "/api/live/projects", json=body)
    assert (missing.status_code, missing.json()["detail"]["code"]) == (400, "auth_required")
    await record.call(client, "PUT", "/api/live/git-credentials", json={"url": git_host["url"], "token": "wrong-" + TOKEN})
    wrong = await record.call(client, "POST", "/api/live/projects", json=body)
    assert (wrong.status_code, wrong.json()["detail"]["code"]) == (400, "auth_failed")
    assert app.state.scheduler.get_project("shop") is None

    await record.call(client, "PUT", "/api/live/git-credentials", json={"url": git_host["url"], "token": TOKEN})
    assert (await record.call(client, "POST", "/api/live/projects", json=body)).status_code == 200
    assert (await wait_job(client))["outcome"] == "imported"
    assert app.state.scheduler.get_project("shop")["integration_commit"] == remote.first

    new = remote.add("more.py")
    checked = (await record.call(client, "GET", "/api/live/projects/shop/upstream?check=true")).json()
    assert checked["credential"]["set"] is True and checked["check"]["behind"] == 1
    await record.call(client, "POST", "/api/live/projects/shop/upstream/sync")
    assert (await wait_job(client))["new_commit"] == new
    await record.call(client, "POST", "/api/live/projects/shop/upstream/push")
    pushed = await wait_job(client)
    assert pushed["outcome"] == "pushed" and remote.head("bswat/agent-integration") == remote.first
    record.responses.append(json.dumps(pushed))

    expected = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert expected in git_host["seen"]  # the host really received the token, as a Basic password
    record.assert_token_nowhere(app, TOKEN)


def test_the_helper_gives_the_token_to_its_own_host_only(tmp_path, remote, git_host):
    source = tmp_path / "source.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(remote.bare), str(source)], check=True)
    credential = {"token": TOKEN, "username": "x-access-token"}
    push = dict(remote=git_host["url"], commit=remote.first, branch="bswat/x", refuse_branches=["trunk"], credential=credential)
    elsewhere = push_commit(source, **push, host="git.example.test")
    assert elsewhere["outcome"] == "auth_failed" and "bswat/x" not in remote.branches()
    assert not [seen for seen in git_host["seen"] if seen]  # no Authorization header was ever sent
    assert push_commit(source, **push, host=git_host["host"])["outcome"] == "pushed"
    assert remote.head("bswat/x") == remote.first


# ---------------------------------------------------------------- C: sync from the upstream


async def test_sync_fast_forwards_the_brokers_copy_and_the_behind_main_check_takes_over(server, remote):
    app, client = server
    await create(client, str(remote.bare))
    sched = app.state.scheduler
    info = (await client.get("/api/live/projects/shop/upstream?check=true")).json()
    assert info["upstream"]["branch"] == "trunk" and info["credential"] is None
    assert (info["check"]["behind"], info["check"]["fast_forward"]) == (0, False)

    remote.add("one.py")
    new = remote.add("two.py")
    check = (await client.get("/api/live/projects/shop/upstream?check=true")).json()["check"]
    assert (check["behind"], check["ahead"], check["fast_forward"], check["upstream_commit"]) == (2, 0, True, new)
    assert git(bare(app), "rev-parse", "refs/heads/trunk") == remote.first  # looking changed nothing
    assert git(bare(app), "for-each-ref", "refs/ma-upstream/") == ""

    assert (await client.post("/api/live/projects/shop/upstream/sync")).status_code == 200
    synced = await wait_job(client)
    assert (synced["outcome"], synced["old_commit"], synced["new_commit"], synced["commits"]) == ("synced", remote.first, new, 2)
    assert git(bare(app), "rev-parse", "refs/heads/trunk") == new
    assert sched.get_project("shop")["integration_commit"] == remote.first  # the integration branch is a separate step
    (event,) = [e for e in events(app) if e["event_type"] == "project.upstream_synced"]
    assert event["payload"] == {"branch": "trunk", "old_commit": remote.first, "new_commit": new, "commits": 2}

    # The existing check, reading the Broker's own copy of the main branch: integration is behind and can follow.
    lag = (await client.get("/api/live/projects/shop/integration/lag")).json()
    assert (lag["available"], lag["branch"], lag["behind"], lag["fast_forward"]) == (True, "trunk", 2, True)
    moved = await client.post("/api/live/projects/shop/integration/sync", json={"branch": "trunk"})
    assert moved.status_code == 200 and sched.get_project("shop")["integration_commit"] == new

    await client.post("/api/live/projects/shop/upstream/sync")
    assert (await wait_job(client))["outcome"] == "up_to_date"


async def test_sync_refuses_when_the_upstream_history_was_rewritten(server, remote):
    app, client = server
    remote.add("one.py")
    await create(client, str(remote.bare))
    before = git(bare(app), "rev-parse", "refs/heads/trunk")
    remote.add("rewritten", amend=True)
    check = (await client.get("/api/live/projects/shop/upstream?check=true")).json()["check"]
    assert (check["ahead"], check["fast_forward"]) == (1, False)
    await client.post("/api/live/projects/shop/upstream/sync")
    refused = await wait_job(client)
    assert (refused["outcome"], refused["code"]) == ("refused", "not_fast_forward")
    assert "rewritten" in refused["message"]
    assert git(bare(app), "rev-parse", "refs/heads/trunk") == before
    assert git(bare(app), "for-each-ref", "refs/ma-upstream/") == ""


# ---------------------------------------------------------------- D: push the result branch


async def test_push_puts_the_integration_commit_on_a_branch_of_its_own(server, remote):
    app, client = server
    await create(client, str(remote.bare))
    sched = app.state.scheduler
    git(bare(app), "tag", "v1", remote.first)
    assert (await client.post("/api/live/projects/shop/upstream/push")).status_code == 200
    pushed = await wait_job(client)
    assert pushed == {"action": "push", "outcome": "pushed", "branch": "bswat/agent-integration",
                      "commit": remote.first, "old_commit": None}
    assert remote.head("bswat/agent-integration") == remote.first and remote.head("trunk") == remote.first
    assert git(remote.bare, "tag", "--list") == ""  # tags stay home
    (event,) = [e for e in events(app) if e["event_type"] == "project.upstream_pushed"]
    assert event["payload"] == {"branch": "bswat/agent-integration", "commit": remote.first, "old_commit": None}
    await client.post("/api/live/projects/shop/upstream/push", json={"branch": "review/shop"})
    assert (await wait_job(client))["branch"] == "review/shop" and remote.head("review/shop") == remote.first
    await client.post("/api/live/projects/shop/upstream/push")
    assert (await wait_job(client))["outcome"] == "up_to_date"


async def test_push_refuses_protected_and_default_branches_and_never_forces(server, remote):
    app, client = server
    git(remote.work, "checkout", "-q", "-b", "release")
    release = remote.add("release.txt", branch="release")
    await create(client, str(remote.bare), branch="release")
    # The branch the project follows, and main/master whatever the project says: refused before anything runs.
    for name in ("release", "refs/heads/release", "main", "MASTER"):
        refused = await client.post("/api/live/projects/shop/upstream/push", json={"branch": name})
        assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "protected_target"), name
    assert (await client.post("/api/live/projects/shop/upstream/push", json={"branch": "+x"})).status_code == 400
    # The upstream's own default branch is not in the project's settings; the job asks the upstream and refuses.
    await client.post("/api/live/projects/shop/upstream/push", json={"branch": "trunk"})
    refused = await wait_job(client)
    assert (refused["outcome"], refused["code"]) == ("refused", "protected_target")
    assert remote.head("trunk") == remote.first and remote.head("release") == release

    # Someone else's commits on the result branch: git rejects the push, and it is reported as rejected.
    git(remote.work, "checkout", "-q", "-b", "bswat/agent-integration", "trunk")
    theirs = remote.add("theirs.txt", branch="bswat/agent-integration")
    await client.post("/api/live/projects/shop/upstream/push")
    rejected = await wait_job(client)
    assert (rejected["outcome"], rejected["code"]) == ("rejected", "push_rejected")
    assert "rejected" in rejected["message"] and remote.head("bswat/agent-integration") == theirs
    assert not [e for e in events(app) if e["event_type"] == "project.upstream_pushed"]


async def test_a_result_for_a_host_without_pull_requests_goes_to_a_branch_of_its_own(server, remote, git_host, tmp_path):
    """What Studio offers there: decided from what is recorded here, and done once that branch has the result."""
    app, client = server
    await client.put("/api/live/git-credentials", json={"host": git_host["host"], "token": TOKEN})
    assert (await create(client, git_host["url"]))["outcome"] == "imported"
    sched = app.state.scheduler

    def work(name):
        clone = tmp_path / name
        subprocess.run(["git", "clone", "-q", str(bare(app)), str(clone)], check=True)
        git(clone, "checkout", "-q", sched.get_project("shop")["integration_commit"])
        sha = commit(clone, name)
        git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{name}")
        sched.fast_forward_integration("shop", sha, "operator")
        return sha

    async def plan():
        asked = len(git_host["seen"])
        body = (await client.get("/api/live/projects/shop/delivery")).json()
        assert len(git_host["seen"]) == asked  # the host is not asked for it
        assert (body["kind"], body["available"], body["reason_code"]) == ("pull_request", False, "pr_other_host")
        return body

    own = {"branch": "bswat/agent-integration", "base": "trunk", "address": git_host["url"], "up_to_date": False}
    body = await plan()
    assert (body["ahead"], body["details"]["own_branch"], body["last"]) == (0, own, None)
    first = work("one")
    body = await plan()
    assert (body["ahead"], body["details"]["own_branch"]) == (1, own)
    (source,) = (await client.get("/api/live/projects/shop/sources")).json()["sources"]
    said = source["delivery"]
    assert (said["kind"], said["available"], said["branch"], said["base"]) == ("branch", True, own["branch"], "trunk")

    await client.post("/api/live/projects/shop/upstream/push")
    assert (await wait_job(client))["outcome"] == "pushed"
    assert remote.head(own["branch"]) == first and remote.head("trunk") == remote.first
    body = await plan()
    assert body["details"]["own_branch"] == {**own, "up_to_date": True}
    assert (body["last"]["kind"], body["last"]["branch"]) == ("push", own["branch"])

    # More work waits again. Somebody brings it there by hand: the push finds it there, and that counts as delivered.
    second = work("two")
    assert (await plan())["details"]["own_branch"] == own
    git(bare(app), "push", "-q", str(remote.bare), f"{second}:refs/heads/{own['branch']}")
    for _ in range(2):
        await client.post("/api/live/projects/shop/upstream/push")
        assert (await wait_job(client))["outcome"] == "up_to_date"
    assert (await plan())["details"]["own_branch"]["up_to_date"] is True
    pushed = [e["payload"]["commit"] for e in events(app) if e["event_type"] == "project.upstream_pushed"]
    assert pushed == [first, second]

    # Squashed into the branch the project follows, it has arrived: once that is fetched, nothing is left to deliver.
    git(remote.work, "checkout", "-q", "trunk")
    git(remote.work, "fetch", "-q", str(remote.bare), own["branch"])
    git(remote.work, "merge", "-q", "--squash", "FETCH_HEAD")
    git(remote.work, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "squashed")
    git(remote.work, "push", "-q", str(remote.bare), "trunk")
    await client.post("/api/live/projects/shop/sync")
    assert (await wait_job(client))["outcome"] == "merged"
    assert (await plan())["ahead"] == 0
    assert (await client.get("/api/live/projects/shop/sync")).json()["ahead"] == 0

    # Without a token the job says that somebody has to sign in, which the page turns into a question.
    work("three")
    await client.delete(f"/api/live/git-credentials/{git_host['host']}")
    await client.post("/api/live/projects/shop/upstream/push")
    refused = await wait_job(client)
    assert (refused["outcome"], refused["code"]) == ("failed", "auth_required")


async def test_upstream_actions_need_an_upstream(server, tmp_path):
    app, client = server
    from helpers import sample_project_cfg

    app.state.scheduler.register_project(sample_project_cfg("shop"))
    assert (await client.get("/api/live/projects/shop/upstream")).json() == {"project_id": "shop", "upstream": None}
    for action in ("sync", "push"):
        assert (await client.post(f"/api/live/projects/shop/upstream/{action}")).status_code == 409
    assert (await client.get("/api/live/projects/nope/upstream")).status_code == 404


def test_addresses_are_normalized_and_never_keep_a_credential():
    assert normalize_upstream_url(" https://GitHub.com/Team/Shop.git ") == ("https://github.com/Team/Shop.git", "github.com")
    assert normalize_upstream_url("https://git.example.test:8443/a/b") == ("https://git.example.test:8443/a/b", "git.example.test:8443")
    assert normalize_upstream_url("http://localhost:3000/a/b.git")[1] == "localhost:3000"
    for bad in ("", "-upload-pack=x", "https://tok@example.test/a.git", "https://example.test", "relative/path",
                "https://example.test/a.git?x=1", "git://example.test/a.git", "example.test:a/b.git"):
        with pytest.raises(UpstreamError):
            normalize_upstream_url(bad)


async def test_a_project_is_not_deleted_while_an_upstream_job_runs(server, remote):
    app, client = server
    await create(client, str(remote.bare))
    release = threading.Event()
    app.state.upstream_jobs.start("shop", lambda job_id, progress: release.wait(30) and {"outcome": "pushed"})
    try:
        preview = (await client.get("/api/live/projects/shop/deletion")).json()
        assert "upstream_running" in json.dumps(preview)
    finally:
        release.set()
        app.state.upstream_jobs.join("shop", 30)
    assert "upstream_running" not in (await client.get("/api/live/projects/shop/deletion")).text


async def test_the_batch_of_an_upstream_project_is_the_agents_work_alone(server, remote, tmp_path):
    """What a pull request would bring, before it is opened: not what the upstream got meanwhile, fetched or not."""
    app, client = server
    await create(client, str(remote.bare))
    url = "/api/live/projects/shop/integration/diff"
    assert (await client.get(url)).json()["files"] == []

    work = tmp_path / "agent"
    subprocess.run(["git", "clone", "-q", "-b", "agent/integration", str(bare(app)), str(work)], check=True)
    head = commit(work, "ours.py")
    git(work, "push", "-q", "origin", "HEAD:refs/heads/edit")
    app.state.scheduler.fast_forward_integration("shop", head, "operator")
    remote.add("theirs.py")
    assert [f["path"] for f in (await client.get(url)).json()["files"]] == ["ours.py"]
    await client.post("/api/live/projects/shop/upstream/sync")
    assert (await wait_job(client))["outcome"] == "synced"
    assert [f["path"] for f in (await client.get(url)).json()["files"]] == ["ours.py"]
