"""Publish a finished run from the Broker's bare repository. Call off the event loop."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from ma_git.upstream import push_commit


DEFAULT_API_BASE = "https://api.github.com"
_OWNER_REPO = r"([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?"
_REMOTE = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)" + _OWNER_REPO)
_PATH = re.compile("/" + _OWNER_REPO + "/?")


def parse_github_remote(url: str) -> tuple[str, str]:
    match = _REMOTE.fullmatch(url)
    if not match or match[2] in (".", "..", ".git"):
        raise ValueError("Expected a GitHub HTTPS or SSH remote with owner/repository")
    return match[1], match[2]


def repository_of_address(url: str) -> tuple[str, str]:
    """owner and repository of an HTTP(S) git address on a GitHub host, whatever the host is called."""
    match = _PATH.fullmatch(urlsplit(url).path)
    if not match or match[2] in (".", "..", ".git"):
        raise ValueError("Expected an address of the form https://host/owner/repository")
    return match[1], match[2]


def build_pr_body(
    *,
    title: str,
    goal: str,
    merged_tasks: Iterable[Mapping[str, Any]],
    verification_results: Iterable[Mapping[str, Any]],
    closing_check: Mapping[str, Any],
) -> str:
    """Select only public fields from task and verification records."""
    lines = [f"## {title}", "", goal, "", "### Merged tasks", ""]
    lines.extend(f"- {task['title']}" for task in merged_tasks)
    lines.extend(["", "### Verification", ""])
    for check in verification_results:
        status = "passed" if check["passed"] else "failed"
        lines.append(f"- {check['name']} ({status}, exit code {check['exit_code']})")
    closing = "passed" if closing_check["passed"] else "failed"
    lines.extend([
        "", f"Closing check at `{closing_check['commit']}` {closing}.",
        "", "Opened by BrainSwat. The reviewer decides whether to merge.",
    ])
    return "\n".join(lines)


def _api_error(response: httpx.Response) -> dict[str, str]:
    status = response.status_code
    outcome = {401: "auth_failed", 403: "auth_failed", 404: "not_found"}.get(status, "error")
    if status == 422 and "no commits between" in response.text.lower():
        outcome = "nothing_to_compare"
    return {"outcome": outcome, "reason": f"GitHub returned HTTP {status}"}


def publish_run_pull_request(
    bare_repo: Path,
    *,
    commit: str,
    head_branch: str,
    base_branch: str,
    protected_branches: Iterable[str],
    owner: str,
    repo: str,
    token: str,
    title: str,
    body: str,
    api_base: str = DEFAULT_API_BASE,
    push_url: str | None = None,
    host: str = "github.com",
    http: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Push a commit SHA without forcing, then open or refresh the matching open PR. `push_url` is the address
    the branch is pushed to (default: the repository on github.com) and `host` the host the token belongs to: git
    gives it to that host only."""
    head = head_branch.removeprefix("refs/heads/")
    base = base_branch.removeprefix("refs/heads/")
    if not token or not token.isascii() or not token.isprintable():
        return {"outcome": "auth_failed", "reason": "Missing or invalid GitHub credentials"}

    remote = str(push_url) if push_url is not None else f"https://github.com/{owner}/{repo}.git"
    pulls = f"{api_base.rstrip('/')}/repos/{owner}/{repo}/pulls"
    if any(token in value for value in (str(bare_repo), remote, commit, head, pulls, base, title, body)):
        return {"outcome": "error", "reason": "Credential in publication data"}
    # The push and its rules (no protected target, no force, no deletion, no tags) are shared with F67.
    pushed = push_commit(
        bare_repo, remote=remote, commit=commit, branch=head, refuse_branches=[*protected_branches, base],
        credential={"token": token, "username": "x-access-token"}, host=host,
    )
    if pushed["outcome"] not in ("pushed", "up_to_date"):
        outcome = "error" if pushed["outcome"] == "refused" else pushed["outcome"]
        return {"outcome": outcome, "reason": pushed["reason"]}

    opened = open_pull_request(
        head=head, base=base, owner=owner, repo=repo, token=token, title=title, body=body, api_base=api_base, http=http,
    )
    return opened if opened["outcome"] in ("opened", "updated") else {**opened, "pushed": True}


def _client(token: str, http: httpx.BaseTransport | None) -> httpx.Client:
    return httpx.Client(
        transport=http, headers={"Authorization": f"Bearer {token}"}, timeout=httpx.Timeout(30, connect=10),
    )


# The last line of a pull request's text, which GitHub does not show: digests of the title and the text as we wrote them.
_WRITTEN = re.compile(r"\s*<!-- bswat title=([0-9a-f]{16}) text=([0-9a-f]{16}) -->\s*\Z")


def _digest(value: str) -> str:
    return hashlib.sha256(value.replace("\r\n", "\n").strip().encode()).hexdigest()[:16]  # GitHub's editor ends lines with CR LF


def _fields(title: str, text: str, title_digest: str, text_digest: str) -> dict[str, str]:
    return {"title": title, "body": f"{text}\n\n<!-- bswat title={title_digest} text={text_digest} -->"}


def _refreshed(title: str, body: str, there: Mapping[str, Any]) -> dict[str, str] | None:
    """The new title and text of an open pull request, each only where it still says what we wrote; what somebody edited
    stays. None: both stay, also when nothing tells what we wrote."""
    old_title, old_body = str(there.get("title") or ""), str(there.get("body") or "")
    written = _WRITTEN.search(old_body)
    if not written:
        return None
    old_text = old_body[:written.start()]
    own_title, own_text = _digest(old_title) == written[1], _digest(old_text) == written[2]
    if not own_title and not own_text:
        return None
    return _fields(title if own_title else old_title, body if own_text else old_text,
                   _digest(title) if own_title else written[1], _digest(body) if own_text else written[2])


def open_pull_request(
    *, head: str, base: str, owner: str, repo: str, token: str, title: str, body: str,
    api_base: str = DEFAULT_API_BASE, http: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Open the pull request of a branch that is pushed already, or refresh the title and text of the open one where nobody
    edited them."""
    pulls = f"{api_base.rstrip('/')}/repos/{owner}/{repo}/pulls"
    if any(token in value for value in (pulls, head, base, title, body)):
        return {"outcome": "error", "reason": "Credential in publication data"}
    try:
        with _client(token, http) as client:
            response = client.get(pulls, params={"state": "open", "head": f"{owner}:{head}", "base": base})
            if not response.is_success:
                return _api_error(response)
            existing = response.json()
            if not isinstance(existing, list):
                raise ValueError
            if existing:
                pr, outcome = existing[0], "updated"
                number, fields = int(pr["number"]), _refreshed(title, body, pr)
                response = client.patch(f"{pulls}/{number}", json=fields) if fields else None
            else:
                outcome = "opened"
                fields = _fields(title, body, _digest(title), _digest(body))
                response = client.post(pulls, json={**fields, "head": head, "base": base})
            if response is not None:
                if not response.is_success:
                    return _api_error(response)
                pr = response.json()
            url = pr["html_url"]
            if not isinstance(url, str) or token in url:
                raise ValueError
            return {"outcome": outcome, "number": int(pr["number"]), "html_url": url}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError):
        return {"outcome": "error", "reason": "GitHub request failed or returned invalid data"}


def _get(
    owner: str, repo: str, path: str, *, token: str, api_base: str, http: httpx.BaseTransport | None,
) -> dict[str, Any]:
    """`{"outcome": "ok", "data": {...}}`, or how it failed, in the words of `_api_error`."""
    try:
        with _client(token, http) as client:
            response = client.get(f"{api_base.rstrip('/')}/repos/{owner}/{repo}{path}")
            if not response.is_success:
                return _api_error(response)
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            return {"outcome": "ok", "data": data}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return {"outcome": "error", "reason": "GitHub request failed or returned invalid data"}


def repository_facts(
    owner: str, repo: str, *, token: str, api_base: str = DEFAULT_API_BASE, http: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """`{"outcome": "ok", "private": bool | None, "default_branch": str | None}`, or how asking failed."""
    answer = _get(owner, repo, "", token=token, api_base=api_base, http=http)
    if answer["outcome"] != "ok":
        return answer
    private, default = answer["data"].get("private"), answer["data"].get("default_branch")
    return {"outcome": "ok", "private": private if isinstance(private, bool) else None,
            "default_branch": default if isinstance(default, str) else None}


def branch_contains(
    owner: str, repo: str, branch: str, commit: str, *, token: str, api_base: str = DEFAULT_API_BASE,
    http: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """`{"outcome": "ok", "contains": bool}`: whether the repository's branch already has the commit. A branch or a
    commit GitHub does not know means no."""
    span = f"{quote(branch, safe='')}...{commit}"
    answer = _get(owner, repo, f"/compare/{span}?per_page=1", token=token, api_base=api_base, http=http)
    if answer["outcome"] == "not_found":
        return {"outcome": "ok", "contains": False}
    if answer["outcome"] != "ok":
        return answer
    return {"outcome": "ok", "contains": answer["data"].get("status") in ("identical", "behind")}


def merge_commit_of(
    owner: str, repo: str, number: int, *, token: str, api_base: str = DEFAULT_API_BASE,
    http: httpx.BaseTransport | None = None,
) -> str | None:
    """The commit a merged pull request became; None when it is not merged or GitHub does not say. An open one has a
    `merge_commit_sha` too: GitHub's own trial merge, which is no answer."""
    answer = _get(owner, repo, f"/pulls/{int(number)}", token=token, api_base=api_base, http=http)
    data = answer.get("data") or {}
    commit = data.get("merge_commit_sha")
    merged = data.get("merged") is True and isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit)
    return commit if merged else None


def build_delivery_body(
    *, tasks: Iterable[str], others: Iterable[tuple[str, str | None]], checks: Iterable[Mapping[str, Any]],
) -> str:
    """The text of one pull request of a delivery to several places: the tasks, the other places (name and link; no
    link for a place on the operator's machine) and the checks that all of them passed together."""
    tasks, others = list(tasks), list(others)
    lines = ["### Merged tasks", "", *(f"- {title}" for title in tasks)] if tasks else []
    if others:
        lines += ["", "### Part of one change", "", "This work was made and checked together with changes in:", ""]
        lines += [f"- [{name}]({url})" if url else f"- {name}" for name, url in others]
    lines += ["", "### Verification", ""]
    lines += [f"- {check['name']} ({'passed' if check['passed'] else 'failed'}, exit code {check['exit_code']})"
              for check in checks]
    return "\n".join([*lines, "", "Opened by BrainSwat. The reviewer decides whether to merge."]).lstrip("\n")
