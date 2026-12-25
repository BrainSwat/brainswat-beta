"""Read a bounded task diff from the Broker's bare repository."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import NotRequired, TypedDict

from ma_git.commit_text import TASK_TRAILER


MAX_FILE_PATCH_BYTES = 20 * 1024
MAX_TOTAL_PATCH_BYTES = 200 * 1024
MAX_FILES = 100
_COMMIT_ID = re.compile(r"[0-9a-fA-F]{4,64}")


class TaskDiffUnavailable(ValueError):
    pass


class FileDiff(TypedDict):
    path: str
    old_path: str  # where it was before a rename or copy; the same path otherwise
    status: str
    additions: int
    deletions: int
    patch: str
    truncated: bool


class TaskCommits(TypedDict):
    base: str
    head: str
    source: str  # as in TaskDiff


class BatchTask(TypedDict):
    task_id: str
    files: list[str]


class TaskDiff(TypedDict):
    files: list[FileDiff]
    total_files: int
    truncated: bool
    source: str  # "branch", "head_commit" or "merge_commit" (B107 ③)
    tasks: NotRequired[list[BatchTask]]  # of a whole batch only


def _exact_pathspec(path: bytes) -> str:
    # A glob pathspec containing an escape matches just this path, including
    # when one tree has a file here and the other has a directory here.
    escaped = re.sub(rb"([\\*?\[])", rb"\\\1", path)
    if b"\\" not in escaped:
        escaped = b"\\" + escaped
    return ":(top,glob)" + os.fsdecode(escaped)


def _read_patch(command: list[str], limit: int) -> tuple[str, int, bool]:
    if not limit:
        return "", 0, True

    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        assert process.stdout is not None
        output = process.stdout.read(limit + 1)
        if len(output) > limit:
            process.kill()
            return "", 0, True
        if process.wait() != 0:
            raise TaskDiffUnavailable("Git could not read the file patch")

    patch = output.decode("utf-8", errors="replace")
    size = len(patch.encode("utf-8"))
    if size > limit:
        return "", 0, True
    return patch, size, False


def resolve_task_commits(
    bare_repo: Path, *, branch: str, head_commit: str | None, base_commits: tuple[str | None, ...],
    integration_branch: str, merge_commit: str | None = None,
) -> TaskCommits:
    """The two commits an attempt's diff is read between; the file preview (F64) shows the same two.

    B107 ③: once the branch is cleaned up, the reported head commit is used while Git still has it (a normal merge
    keeps it on the integration branch); failing that, the task's own merge commit against its first parent, which is
    what reached the integration branch (a squash merge keeps only that). `source` says which one was read.
    """
    if not branch:
        raise TaskDiffUnavailable("The attempt has no task branch")
    if not bare_repo.is_dir():
        raise TaskDiffUnavailable("The project's bare repository is unavailable")

    git = ["git", "--no-replace-objects", "--git-dir", str(bare_repo)]

    def run(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([*git, *args], capture_output=True, check=False, timeout=30)

    def resolve_commit(commit: str | None) -> str:
        if not commit or not _COMMIT_ID.fullmatch(commit):
            return ""
        result = run("rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
        return result.stdout.decode("ascii").strip() if result.returncode == 0 else ""

    def branch_commit(name: str) -> str:
        ref = "refs/heads/" + name.removeprefix("refs/heads/")
        if "\0" in ref:
            return ""
        result = run("show-ref", "--verify", "--hash", ref)
        return resolve_commit(result.stdout.decode("ascii").strip()) if result.returncode == 0 else ""

    reported = head_commit if head_commit and head_commit != "HEAD" else None
    branch_head = branch_commit(branch)
    source = "branch"
    base = ""
    if branch_head:
        head = resolve_commit(reported) if reported else branch_head
    else:
        head, source = resolve_commit(reported), "head_commit"
        if not head:
            merged = resolve_commit(merge_commit)
            parent = run("rev-parse", "--verify", "--end-of-options", f"{merged}^1^{{commit}}") if merged else None
            if not merged or parent is None or parent.returncode != 0:
                raise TaskDiffUnavailable("The task branch no longer exists in the project's bare repository")
            head, base, source = merged, parent.stdout.decode("ascii").strip(), "merge_commit"
    if not head:
        raise TaskDiffUnavailable("The reported head commit is unavailable in the project's bare repository")

    base = base or next((resolved for commit in base_commits if (resolved := resolve_commit(commit))), "")
    if not base:
        integration_head = branch_commit(integration_branch)
        if not integration_head:
            raise TaskDiffUnavailable("The integration branch is unavailable and no task base commit could be resolved")
        result = run("merge-base", integration_head, head)
        if result.returncode != 0:
            raise TaskDiffUnavailable("No merge base exists between the task and integration branches")
        base = result.stdout.decode("ascii").strip()

    return {"base": base, "head": head, "source": source}


def read_task_diff(
    bare_repo: Path, *, branch: str, head_commit: str | None, base_commits: tuple[str | None, ...],
    integration_branch: str, merge_commit: str | None = None,
) -> TaskDiff:
    """The attempt's diff, between the commits `resolve_task_commits` finds."""
    commits = resolve_task_commits(
        bare_repo, branch=branch, head_commit=head_commit, base_commits=base_commits,
        integration_branch=integration_branch, merge_commit=merge_commit,
    )
    return read_diff(bare_repo, base=commits["base"], head=commits["head"], source=commits["source"])


def read_batch(bare_repo: Path, *, target: str, integration: str) -> TaskDiff:
    """What the integration commit would bring to `target`, the commit its code came from or goes to: its changes since
    the two parted, and which task changed which of the files (`tasks`, in the order they came in)."""
    git = ["git", "--no-replace-objects", "--git-dir", str(bare_repo)]
    parted = subprocess.run([*git, "merge-base", target, integration], capture_output=True, text=True, encoding="utf-8", errors="replace",
                            check=False, timeout=30)
    base = parted.stdout.strip()
    if parted.returncode != 0 or not base:
        raise TaskDiffUnavailable("The project's code and its source have no commit in common")
    diff = read_diff(bare_repo, base=base, head=integration, source="branch")
    logged = subprocess.run(
        [*git, "log", "--no-merges", "--reverse", "-z", f"--format=%x01%(trailers:key={TASK_TRAILER},valueonly)%x02", "--name-only", f"{base}..{integration}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=30,
    )
    here = {file["path"] for file in diff["files"]}
    tasks: dict[str, list[str]] = {}
    for commit in logged.stdout.split("\x01")[1:]:
        named, _, names = commit.partition("\x02")
        if task_id := named.strip():
            paths = tasks.setdefault(task_id, [])
            paths += [name for name in (part.strip("\n") for part in names.split("\0")) if name in here and name not in paths]
    diff["tasks"] = [{"task_id": task_id, "files": paths} for task_id, paths in tasks.items()]
    return diff


def read_diff(bare_repo: Path, *, base: str, head: str, source: str) -> TaskDiff:
    """The changes between two commits, bounded in files and bytes."""
    git = ["git", "--no-replace-objects", "--git-dir", str(bare_repo)]

    def run(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([*git, *args], capture_output=True, check=False, timeout=30)

    diff = [
        "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--find-renames",
        "--ignore-submodules=none", "--submodule=short",
    ]
    names = run(*diff, "--name-status", "-z", base, head, "--")
    stats = run(*diff, "--numstat", "-z", base, head, "--")
    if names.returncode != 0 or stats.returncode != 0:
        raise TaskDiffUnavailable("Git could not read the task diff statistics")

    fields = iter(names.stdout.split(b"\0"))
    statuses: list[tuple[str, tuple[bytes, ...]]] = []
    for entry in fields:
        if not entry:
            break
        status = chr(entry[0])
        paths = (next(fields), next(fields)) if status in ("R", "C") else (next(fields),)
        statuses.append((status, paths))

    total_files = len(statuses)
    files: list[FileDiff] = []
    remaining = MAX_TOTAL_PATCH_BYTES
    fields = iter(stats.stdout.split(b"\0"))
    for status, paths in statuses[:MAX_FILES]:
        additions, deletions, path = next(fields).split(b"\t", 2)
        if not path:
            next(fields)
            next(fields)

        binary = additions == b"-" or deletions == b"-"
        patch, truncated = "", False
        if not binary:
            patch, size, truncated = _read_patch(
                [*git, *diff, "--patch", base, head, "--", *map(_exact_pathspec, paths)],
                min(MAX_FILE_PATCH_BYTES, remaining),
            )
            remaining -= size
        files.append({
            "path": paths[-1].decode("utf-8", errors="replace"),
            "old_path": paths[0].decode("utf-8", errors="replace"),
            "status": status,
            "additions": 0 if binary else int(additions),
            "deletions": 0 if binary else int(deletions),
            "patch": patch,
            "truncated": truncated,
        })

    return {
        "files": files,
        "total_files": total_files,
        "truncated": total_files > MAX_FILES or any(file["truncated"] for file in files),
        "source": source,
    }
