"""Remote controlled merge of accepted task branches into integration branch (never main)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from ma_git.commit_text import AUTHOR, commit_message
from ma_git.git_http_gateway import configure_cross_platform_git_repo


@dataclass
class MergeOutcome:
    merged: bool
    integration_commit: str | None = None
    base_commit: str | None = None  # integration head the merge was built on (staged merges, B22)
    conflict_files: list[str] = field(default_factory=list)
    error_message: str | None = None


def _git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def ensure_remote_clone(remote_clones_dir: Path, bare_repo_path: Path, project_id: str, integration_branch: str) -> Path:
    clone_dir = remote_clones_dir / project_id
    remote_clones_dir.mkdir(parents=True, exist_ok=True)
    if not (clone_dir / ".git").exists():
        subprocess.run(
            ["git", "clone", str(bare_repo_path), str(clone_dir)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        configure_cross_platform_git_repo(clone_dir, is_bare=False)
    else:
        _git(clone_dir, "remote", "set-url", "origin", str(bare_repo_path))
        _git(clone_dir, "fetch", "origin", "--prune")

    chk = _git(clone_dir, "checkout", integration_branch)
    if chk.returncode != 0:
        _git(clone_dir, "checkout", "-B", integration_branch, f"origin/{integration_branch}")
    else:
        _git(clone_dir, "reset", "--hard", f"origin/{integration_branch}")
    return clone_dir


def accept_and_merge_branch(
    *,
    remote_clones_dir: Path,
    bare_repo_path: Path,
    project_id: str,
    task_branch: str,
    task_id: str,
    agent_id: str,
    title: str,
    integration_branch: str = "agent/integration",
    protected_branches: Iterable[str] = ("main", "master"),
    merge_strategy: str = "merge-no-ff",
    stage_ref: str | None = None,
) -> MergeOutcome:
    """Merge an accepted task branch into `integration_branch`; abort cleanly and report conflicts.

    With `stage_ref` (B22), the merge result is pushed to that branch instead and `integration_branch` is left
    untouched; `integration_commit` is then the candidate commit and `base_commit` the integration head it was
    built on, for a later compare-and-swap advance (`advance_branch`).
    """
    clean_target = integration_branch.removeprefix("refs/heads/")
    protected_set = {b.removeprefix("refs/heads/") for b in protected_branches}
    if clean_target in protected_set:
        return MergeOutcome(
            merged=False,
            error_message=f"Integration target '{clean_target}' is in protected_branches; merge refused.",
        )

    clone_dir = ensure_remote_clone(remote_clones_dir, bare_repo_path, project_id, clean_target)
    fetch_res = _git(clone_dir, "fetch", "origin", "--prune")
    if fetch_res.returncode != 0:
        return MergeOutcome(merged=False, error_message=fetch_res.stderr.strip())

    # Ensure clean integration working tree
    _git(clone_dir, "checkout", clean_target)
    _git(clone_dir, "reset", "--hard", f"origin/{clean_target}")

    remote_task_ref = f"origin/{task_branch.removeprefix('refs/heads/')}"
    verify_ref = _git(clone_dir, "rev-parse", "--verify", remote_task_ref)
    if verify_ref.returncode != 0:
        return MergeOutcome(merged=False, error_message=f"Task branch '{remote_task_ref}' not found in bare repo")

    commit_msg = commit_message(title, task_id=task_id, agent_id=agent_id)
    if merge_strategy == "squash":
        merge_res = _git(clone_dir, "merge", "--squash", remote_task_ref)
        if merge_res.returncode == 0:
            commit_res = _git(
                clone_dir,
                "-c",
                f"user.name={AUTHOR}",
                "-c",
                "user.email=brain@multi-agent.local",
                "commit",
                "-m",
                commit_msg,
            )
            if commit_res.returncode != 0 and "nothing to commit" not in commit_res.stdout.lower():
                return MergeOutcome(merged=False, error_message=commit_res.stderr.strip())
    else:
        merge_res = _git(
            clone_dir,
            "-c",
            f"user.name={AUTHOR}",
            "-c",
            "user.email=brain@multi-agent.local",
            "merge",
            "--no-ff",
            "-m",
            commit_msg,
            remote_task_ref,
        )

    if merge_res.returncode != 0:
        # Collect unmerged files BEFORE aborting so Claude/Worker get exact conflict paths
        conflict_out = _git(clone_dir, "diff", "--name-only", "--diff-filter=U")
        conflicts = [line.strip() for line in conflict_out.stdout.splitlines() if line.strip()]
        _git(clone_dir, "merge", "--abort")
        _git(clone_dir, "reset", "--hard", f"origin/{clean_target}")
        if conflicts:
            return MergeOutcome(merged=False, conflict_files=conflicts, error_message="Merge conflict detected")
        return MergeOutcome(merged=False, error_message=(merge_res.stderr or merge_res.stdout).strip())

    head_sha = _git(clone_dir, "rev-parse", "HEAD").stdout.strip()
    base_sha = _git(clone_dir, "rev-parse", f"origin/{clean_target}").stdout.strip()
    if stage_ref:
        target = stage_ref.removeprefix("refs/heads/")
        if target in protected_set or target == clean_target:
            return MergeOutcome(merged=False, error_message=f"Stage ref '{target}' must not be a protected or integration branch")
        push_res = _git(clone_dir, "push", "--force", "origin", f"HEAD:refs/heads/{target}")
        # Leave the shared merge clone on the real integration head for the next merge.
        _git(clone_dir, "reset", "--hard", f"origin/{clean_target}")
    else:
        push_res = _git(clone_dir, "push", "origin", clean_target)
    if push_res.returncode != 0:
        return MergeOutcome(merged=False, error_message=f"Push failed: {push_res.stderr.strip()}")
    return MergeOutcome(merged=True, integration_commit=head_sha, base_commit=base_sha)


def revert_commit(
    *, remote_clones_dir: Path, bare_repo_path: Path, project_id: str, commit: str, message: str,
    integration_branch: str, stage_ref: str,
) -> MergeOutcome:
    """Take what `commit` brought in out again, as a new commit on top of the integration head, pushed to `stage_ref`:
    the integration branch itself does not move (`advance_branch` does that). Where a later change touched the same
    places nothing is made, and `conflict_files` names them. A change that is gone already gives an empty commit, so
    that doing it again after a crash ends as it should."""
    branch, target = integration_branch.removeprefix("refs/heads/"), stage_ref.removeprefix("refs/heads/")
    clone_dir = ensure_remote_clone(remote_clones_dir, bare_repo_path, project_id, branch)
    base_sha = _git(clone_dir, "rev-parse", "HEAD").stdout.strip()
    parents = _git(clone_dir, "rev-list", "--parents", "-n", "1", commit).stdout.split()[1:]
    if not parents:
        return MergeOutcome(merged=False, error_message=f"Commit '{commit}' cannot be taken out")
    try:
        reverted = _git(clone_dir, "revert", "--no-commit", *(["-m", "1"] if len(parents) > 1 else []), commit)
        if reverted.returncode != 0:
            unmerged = _git(clone_dir, "diff", "--name-only", "-z", "--diff-filter=U").stdout
            return MergeOutcome(
                merged=False, base_commit=base_sha, conflict_files=[name for name in unmerged.split("\0") if name],
                error_message=reverted.stderr.strip(),
            )
        made = _git(
            clone_dir, "-c", f"user.name={AUTHOR}", "-c", "user.email=brain@multi-agent.local",
            "commit", "--allow-empty", "-m", message,
        )
        if made.returncode != 0:
            return MergeOutcome(merged=False, error_message=made.stderr.strip())
        candidate = _git(clone_dir, "rev-parse", "HEAD").stdout.strip()
        pushed = _git(clone_dir, "push", "--force", "origin", f"HEAD:refs/heads/{target}")
        if pushed.returncode != 0:
            return MergeOutcome(merged=False, error_message=f"Push failed: {pushed.stderr.strip()}")
        return MergeOutcome(merged=True, integration_commit=candidate, base_commit=base_sha)
    finally:  # the shared merge clone goes back to the real integration head, without a half-done revert
        _git(clone_dir, "reset", "--hard", f"origin/{branch}")


def advance_branch(bare_repo_path: Path, branch: str, new_commit: str, expected_old: str) -> bool:
    """Compare-and-swap `branch` in the bare repo from `expected_old` to `new_commit` (B22)."""
    ref = f"refs/heads/{branch.removeprefix('refs/heads/')}"
    return _git(bare_repo_path, "update-ref", ref, new_commit, expected_old).returncode == 0


def delete_branch(bare_repo_path: Path, branch: str) -> None:
    """Remove a staging branch from the bare repo; a missing branch is fine."""
    _git(bare_repo_path, "update-ref", "-d", f"refs/heads/{branch.removeprefix('refs/heads/')}")
