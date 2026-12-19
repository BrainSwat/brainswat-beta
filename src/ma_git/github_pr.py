"""Publish a finished run from the Broker's bare repository. Call off the event loop."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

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

    try:
        with httpx.Client(
            transport=http, headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(30, connect=10),
        ) as client:
            response = client.get(pulls, params={"state": "open", "head": f"{owner}:{head}", "base": base})
            if not response.is_success:
                return _api_error(response)
            existing = response.json()
            if not isinstance(existing, list):
                raise ValueError
            fields = {"title": title, "body": body}
            if existing:
                number = int(existing[0]["number"])
                response = client.patch(f"{pulls}/{number}", json=fields)
                outcome = "updated"
            else:
                response = client.post(pulls, json={**fields, "head": head, "base": base})
                outcome = "opened"
            if not response.is_success:
                return _api_error(response)
            pr = response.json()
            url = pr["html_url"]
            if not isinstance(url, str) or token in url:
                raise ValueError
            return {"outcome": outcome, "number": int(pr["number"]), "html_url": url}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError):
        return {"outcome": "error", "reason": "GitHub request failed or returned invalid data"}
