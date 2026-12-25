"""Run publication with real local Git pushes and an in-memory GitHub API."""

import json
import logging
import secrets
import subprocess

import httpx
import pytest

from ma_git import upstream
from ma_git.github_pr import build_pr_body, open_pull_request, parse_github_remote, publish_run_pull_request


TOKEN = secrets.token_hex(16)
HEAD = "bswat/run-42"
PR = {"number": 7, "html_url": "https://github.com/org/project/pull/7"}


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, input=""
    ).stdout.strip()


def shown(body):
    """The text as GitHub shows it: without the note of what we wrote."""
    return body.partition("<!-- bswat ")[0].strip()


def commit(repo, message, *parents):
    return git(repo, "-c", "user.name=test", "-c", "user.email=test@example.test",
               "commit-tree", git(repo, "mktree"), "-m", message, *parents)


@pytest.fixture
def publication(tmp_path):
    source, remote = tmp_path / "source.git", tmp_path / "remote.git"
    for path in (source, remote):
        path.mkdir()
        git(path, "init", "--bare")
    return dict(bare_repo=source, commit=commit(source, "first"), head_branch=HEAD, base_branch="trunk",
                protected_branches=["refs/heads/release"], owner="org", repo="project", token=TOKEN,
                title="Run", body="Verified", push_url=str(remote))


def test_open_retry_update_and_reject_divergence(publication):
    calls, there = [], {}

    def github(request):
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if request.method == "GET":
            assert dict(request.url.params) == {"head": f"org:{HEAD}", "base": "trunk", "state": "open"}
            return httpx.Response(200, json=[there] if there else [])
        sent = json.loads(request.content)
        there.update(PR, title=sent["title"], body=sent["body"])
        calls.append((request.method, request.url.path, {**sent, "body": shown(sent["body"])}))
        return httpx.Response(201 if request.method == "POST" else 200, json=there)

    publication["http"] = httpx.MockTransport(github)
    remote, source = publication["push_url"], publication["bare_repo"]
    first = publication["commit"]
    assert publish_run_pull_request(**publication) == {"outcome": "opened", **PR}
    assert git(remote, "rev-parse", HEAD) == first
    assert calls == [("POST", "/repos/org/project/pulls", {
        "head": HEAD, "base": "trunk", "title": "Run", "body": "Verified",
    })]
    second = commit(source, "second", "-p", first)
    publication.update(commit=second, title="Final", body="Passed")
    for _ in range(2):
        assert publish_run_pull_request(**publication) == {"outcome": "updated", **PR}
    assert calls[1:] == [("PATCH", "/repos/org/project/pulls/7", {"title": "Final", "body": "Passed"})] * 2
    publication["commit"] = commit(source, "diverged", "-p", first)
    assert publish_run_pull_request(**publication)["outcome"] == "push_rejected"
    assert git(remote, "rev-parse", HEAD) == second
    assert len(calls) == 3


def test_what_somebody_edited_in_a_pull_request_stays():
    there = {}

    def github(request):
        if request.method == "GET":
            return httpx.Response(200, json=[there] if there else [])
        there.update(PR, **{key: value for key, value in json.loads(request.content).items() if key in ("title", "body")})
        return httpx.Response(200, json=there)

    def deliver(title, body):
        result = open_pull_request(head=HEAD, base="trunk", owner="org", repo="project", token=TOKEN, title=title, body=body,
                                   http=httpx.MockTransport(github))
        assert result == {"outcome": "updated" if number else "opened", **PR}
        return there["title"], shown(there["body"])

    number = 0
    assert deliver("One", "- a\n- b") == ("One", "- a\n- b")
    number = 1
    there["body"] = there["body"].replace("\n", "\r\n")  # saved in GitHub's editor without a change
    assert deliver("Two", "- a\n- c") == ("Two", "- a\n- c")
    there["title"] = "Better title"
    assert deliver("Three", "- d") == ("Better title", "- d")
    assert deliver("Four", "- e") == ("Better title", "- e")  # and it stays edited
    there["body"] = "Please look at a.py first.\n" + there["body"]
    assert deliver("Five", "- f") == ("Better title", "Please look at a.py first.\n- e")
    there["title"] = "Six"
    there["body"] = "All mine"  # nothing tells any more what we wrote
    assert deliver("Seven", "- g") == ("Six", "All mine")


def test_refuse_unsafe_push_before_io(publication, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected Git or HTTP call")

    monkeypatch.setattr(upstream, "run_remote", unexpected)
    publication["http"] = httpx.MockTransport(unexpected)
    for head in ("", "trunk", "refs/heads/trunk", "release", "main", "master"):
        assert publish_run_pull_request(**{**publication, "head_branch": head})["outcome"] == "error"
    for sha in ("", "0" * 40, "+" + publication["commit"]):
        assert publish_run_pull_request(**{**publication, "commit": sha})["outcome"] == "error"


def test_api_outcomes(publication):
    def github(request):
        if request.method == "GET" and status == 422:
            return httpx.Response(200, json=[])
        return httpx.Response(status, json={"message": message})

    for status, message, expected in (
        (401, "Unauthorized", "auth_failed"), (403, "Forbidden", "auth_failed"),
        (404, "Missing", "not_found"), (422, "No commits between trunk and branch", "nothing_to_compare"),
        (422, "Invalid title", "error"),
    ):
        result = publish_run_pull_request(**publication, http=httpx.MockTransport(github))
        assert result["outcome"] == expected


def test_token_stays_out_of_argv_results_and_logs(publication, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    other_token = secrets.token_hex(16)
    calls = []

    def push(args, **kwargs):
        calls.append(args)
        assert kwargs["env"]["BSWAT_GIT_PASSWORD"] == TOKEN
        assert kwargs["env"]["BSWAT_GIT_HOST"] == "github.com"  # the helper answers for no other host
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        return subprocess.CompletedProcess(args, int(bool(stderr)), "", stderr)

    def github(request):
        if failure:
            raise httpx.ConnectError(TOKEN)
        return httpx.Response(200, json=[] if request.method == "GET" else PR)

    monkeypatch.setattr(upstream, "run_remote", push)
    for stderr, failure, outcome in (
        ("", False, "opened"), ("", True, "error"),
        (f"Authentication failed {TOKEN}", False, "auth_failed"),
        (f"fatal: {TOKEN} Bearer {other_token}", False, "error"),
    ):
        result = publish_run_pull_request(**publication, http=httpx.MockTransport(github))
        assert result["outcome"] == outcome
        assert TOKEN not in repr(result)
        assert other_token not in repr(result)
    assert calls and TOKEN not in repr(calls)
    assert TOKEN not in caplog.text


def test_parse_github_remote():
    for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/"):
        for suffix in ("", ".git"):
            assert parse_github_remote(prefix + "org/my.repo" + suffix) == ("org", "my.repo")
    with pytest.raises(ValueError, match="GitHub"):
        parse_github_remote("https://example.com/org/my.repo")


def test_body_selects_only_public_fields():
    private = dict(output_tail="raw output", node_name="private host", executor_id="worker-42",
                   path="private/path", account="private account")
    body = build_pr_body(
        title="Run title", goal="Run goal", merged_tasks=[dict(title="Fix bug", **private)],
        verification_results=[dict(name="pytest", exit_code=1, passed=False, **private)],
        closing_check=dict(commit="abc123", passed=True, **private),
    )
    for field in ("Run title", "Run goal", "Fix bug", "pytest", "exit code 1", "failed", "abc123", "passed"):
        assert field in body
    assert all(value not in body for value in private.values())
    assert body.endswith("Opened by BrainSwat. The reviewer decides whether to merge.")
