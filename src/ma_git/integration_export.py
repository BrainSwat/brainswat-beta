"""Export the Broker's integration commit to the source repository."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


EXPORT_BRANCH = "agent/integration"
EXPORT_REF = f"refs/heads/{EXPORT_BRANCH}"


def exported_commit(source_path: str | Path) -> str | None:
    """The commit the source repository's own integration branch is at, as an earlier export left it."""
    try:
        read = subprocess.run(
            ["git", "-C", str(source_path), "rev-parse", "--verify", "--quiet", f"{EXPORT_REF}^{{commit}}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return read.stdout.strip() or None if read.returncode == 0 else None


class IntegrationExportError(Exception):
    pass


def export_integration(
    bare_repo: Path, *, integration_branch: str, source_path: str,
) -> dict[str, str | None]:
    invalid_source = f"Source path '{source_path}' is not an existing Git repository"
    try:
        source = Path(source_path).expanduser()
        if not source.is_absolute() or not source.is_dir():
            raise IntegrationExportError(invalid_source)
        source = source.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise IntegrationExportError(invalid_source) from exc

    env = {**os.environ, "LC_ALL": "C"}

    def git(repo_args: list[str], *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["git", "--no-replace-objects", *repo_args, *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, env=env,
            )
        except OSError as exc:
            raise IntegrationExportError(f"Could not run Git: {exc}") from exc

    source_repo_args = ["-C", str(source)]
    location = git(source_repo_args, "rev-parse", "--show-prefix", "--is-inside-work-tree", "--is-bare-repository")
    if location.returncode or location.stdout.splitlines() not in (["", "true", "false"], ["", "false", "true"]):
        raise IntegrationExportError(invalid_source)

    symbolic = git(source_repo_args, "symbolic-ref", "--quiet", EXPORT_REF)
    if symbolic.returncode == 0:
        raise IntegrationExportError(f"Source branch '{EXPORT_BRANCH}' is a symbolic ref and cannot be exported to")
    if symbolic.returncode != 1:
        raise IntegrationExportError(f"Could not inspect source branch '{EXPORT_BRANCH}': {symbolic.stderr.strip()[-300:]}")
    worktrees = git(source_repo_args, "worktree", "list", "--porcelain")
    if worktrees.returncode:
        raise IntegrationExportError(f"Could not inspect source worktrees: {worktrees.stderr.strip()[-300:]}")
    checked_out = f"Source branch '{EXPORT_BRANCH}' is checked out. Check out another branch before exporting."
    if f"branch {EXPORT_REF}" in worktrees.stdout.splitlines():
        raise IntegrationExportError(checked_out)

    bare_repo_args = ["--git-dir", str(bare_repo)]
    integration_ref = f"refs/heads/{integration_branch.removeprefix('refs/heads/')}"
    resolved = git(bare_repo_args, "rev-parse", "--verify", f"{integration_ref}^{{commit}}")
    if resolved.returncode:
        raise IntegrationExportError(f"Broker integration ref '{integration_ref}' has no commit to export")
    new_commit = resolved.stdout.strip()

    # Pin the commit and use the push report to get the actual previous tip, even with concurrent exports.
    refspec = f"{new_commit}:{EXPORT_REF}"
    pushed = git(
        bare_repo_args, "-c", f"core.abbrev={len(new_commit)}", "push", "--porcelain",
        "--no-follow-tags", "--recurse-submodules=no", "--no-verify", "--", str(source), refspec,
    )
    for line in pushed.stdout.splitlines():
        fields = line.split("\t", 2)
        if len(fields) != 3 or fields[1] != refspec:
            continue
        flag, _, summary = fields
        if pushed.returncode == 0 and flag in (" ", "*", "="):
            old_commit = {"*": None, "=": new_commit}.get(flag, summary.split("..", 1)[0])
            return {"branch": EXPORT_BRANCH, "old_commit": old_commit, "new_commit": new_commit,
                    "source_path": str(source)}
        if summary in ("[rejected] (non-fast-forward)", "[rejected] (fetch first)"):
            raise IntegrationExportError(
                f"Export is not a fast-forward: source branch '{EXPORT_BRANCH}' has its own commits"
            )
        if "branch is currently checked out" in summary:
            raise IntegrationExportError(checked_out)
        raise IntegrationExportError(f"Could not export '{EXPORT_BRANCH}': {summary}")
    raise IntegrationExportError(f"Could not export '{EXPORT_BRANCH}': {pushed.stderr.strip()[-300:]}")
