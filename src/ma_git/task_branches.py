"""B107 ③: the git side of cleaning up finished task branches in a project's bare repository.

Only branches the Broker recorded for a task attempt reach this module, and only names under `agent/` that are not the
integration branch or a protected branch are deleted, each only if it still points at the commit read just before
(invariant 3: nothing here touches anything but `agent/*` task branches).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Iterable

from ma_git.commit_text import TASK_TRAILER

_TASK_TAG = re.compile(r"^\[task:([^\]]+)\]")  # how commits were marked before 0.6.0


def _git(bare_repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-replace-objects", "--git-dir", str(bare_repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=60,
    )


def task_merge_commits(bare_repo: Path, integration_branch: str, task_ids: Iterable[str]) -> dict[str, str]:
    """The newest commit reachable from the integration branch that is marked with the task, for each wanted task.

    The integration merger marks every merge or squash commit it makes (`commit_text.py`). The whole history is
    searched, not just first parents: syncing the integration branch to `main` leaves earlier task merges on side
    branches, and such a commit's first parent is still the integration head it was merged onto.
    """
    wanted = set(task_ids)
    if not wanted:
        return {}
    ref = "refs/heads/" + integration_branch.removeprefix("refs/heads/")
    log = _git(bare_repo, "log", f"--format=%H%x1f%(trailers:key={TASK_TRAILER},valueonly,separator=%x1f)%x1f%s", ref, "--")
    found: dict[str, str] = {}
    if log.returncode != 0:
        return found
    for line in log.stdout.rstrip("\n").split("\n"):
        commit, task_id, *_, subject = line.split("\x1f")
        if not task_id and (old := _TASK_TAG.match(subject)):
            task_id = old.group(1)
        if task_id in wanted:
            found.setdefault(task_id, commit)
    return found


def branch_head(bare_repo: Path, branch: str) -> str | None:
    """The commit `branch` points at, or None when it does not exist."""
    head = _git(bare_repo, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch.removeprefix("refs/heads/"))
    return head.stdout.strip() if head.returncode == 0 else None


def reachable_from(bare_repo: Path, commit: str, branch: str) -> bool:
    """Whether `commit` is on `branch` (so its content stays readable after task branches go)."""
    ref = "refs/heads/" + branch.removeprefix("refs/heads/")
    return _git(bare_repo, "merge-base", "--is-ancestor", commit, ref).returncode == 0


def deletable_task_branch(branch: str, *, integration_branch: str, protected_branches: Iterable[str]) -> bool:
    name = branch.removeprefix("refs/heads/")
    protected = {p.removeprefix("refs/heads/") for p in protected_branches}
    return (
        name.startswith("agent/") and name != integration_branch.removeprefix("refs/heads/") and name not in protected
        and ".." not in name and not name.endswith("/") and "\0" not in name
    )


def delete_task_branch(
    bare_repo: Path, branch: str, *, integration_branch: str, protected_branches: Iterable[str],
) -> str:
    """Delete one task branch. Returns "deleted", "missing" (already gone) or "refused"/"failed"."""
    if not deletable_task_branch(branch, integration_branch=integration_branch, protected_branches=protected_branches):
        return "refused"
    ref = "refs/heads/" + branch.removeprefix("refs/heads/")
    current = _git(bare_repo, "rev-parse", "--verify", "--quiet", ref)
    if current.returncode != 0:
        return "missing"
    deleted = _git(bare_repo, "update-ref", "--no-deref", "-d", ref, current.stdout.strip())
    return "deleted" if deleted.returncode == 0 else "failed"
