"""Land the Broker's integration branch on the target branch in the source repository (F41).

An operator action from Studio, never automation: fetch the integration commit into the source repository, merge it
with `--no-ff` onto a temporary branch based on the target in a temporary linked worktree, run the project's verification
there, and fast-forward the target only when every required command exits 0. The user's own working tree is never
switched to another branch; it only moves when the target is checked out there and the fast-forward lands. Every
failure path removes the temporary worktree, branch and ref, so the source repository keeps no half-done state.

Uses only Git 2.25 features (`worktree add -b`, `merge --ff-only`; no `switch`/`restore`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from ma_core.messages import english, msg


LAND_BRANCH_PREFIX = "ma-land/"
LAND_REF_PREFIX = "refs/ma-land/"
FALLBACK_IDENTITY = ("-c", "user.name=BrainSwat", "-c", "user.email=brainswat@localhost")
IN_PROGRESS_MARKERS = {
    "MERGE_HEAD": "land.marker.merge",
    "CHERRY_PICK_HEAD": "land.marker.cherry_pick",
    "REVERT_HEAD": "land.marker.revert",
    "rebase-merge": "land.marker.rebase",
    "rebase-apply": "land.marker.rebase_am",
    "BISECT_LOG": "land.marker.bisect",
}

# verify(worktree) -> (all required passed, per-command results with name/cmd/exit_code/output_tail)
Verify = Callable[[Path], tuple[bool, list[dict[str, Any]]]]


class LandRefused(Exception):
    """The source repository is not in a state that can be landed from; nothing was changed.

    `str()` is English; `i18n` is the message for Studio to show in its own language (F39)."""

    def __init__(self, key: str, **params: Any) -> None:
        self.i18n = msg(key, **params)
        super().__init__(english(self.i18n))


def _said(outcome: str, key: str, **params: Any) -> dict[str, Any]:
    """An outcome's message: English text plus the message Studio renders in its language."""
    message = msg(key, **params)
    return {"outcome": outcome, "message": english(message), "message_i18n": message}


def _tail(text: str, limit: int = 1500) -> str:
    text = text.strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def land_main(
    bare_repo: Path,
    *,
    source_path: str,
    integration_branch: str,
    main_branch: str,
    job_id: str,
    work_root: Path,
    verify: Verify,
    sync_back: Callable[[], dict[str, Any]] | None = None,
    progress: Callable[[str], None] = lambda _step: None,
) -> dict[str, Any]:
    """Run one landing. Raises LandRefused before touching anything; otherwise returns a result with `outcome`.

    Outcomes: `landed`, `up_to_date`, `conflict`, `verification_failed`, `main_moved`, `error`.
    """
    env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    integration_ref = "refs/heads/" + integration_branch.removeprefix("refs/heads/")
    main_name = main_branch.removeprefix("refs/heads/")
    main_ref = f"refs/heads/{main_name}"
    temp_branch = f"{LAND_BRANCH_PREFIX}{job_id}"
    fetched_ref = f"{LAND_REF_PREFIX}{job_id}/integration"

    def git(cwd: Path | str, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["git", "--no-replace-objects", "-C", str(cwd), *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, env=env,
            )
        except OSError as exc:
            raise LandRefused("land.git_unavailable", error=str(exc)) from exc

    # --- Preflight: refuse without changing anything. ---
    source = Path(source_path).expanduser()
    if not source_path or not source.is_absolute() or not source.is_dir():
        raise LandRefused("land.source_missing", path=str(source_path))
    top = git(source, "rev-parse", "--show-toplevel")
    bare_check = git(source, "rev-parse", "--is-bare-repository")
    if top.returncode or bare_check.stdout.strip() != "false":
        raise LandRefused("land.source_not_repo", path=str(source_path))
    repo = Path(top.stdout.strip())

    def refuse_unless_switchable(worktree: Path) -> None:
        for marker, label in IN_PROGRESS_MARKERS.items():
            marker_path = git(worktree, "rev-parse", "--git-path", marker).stdout.strip()
            if marker_path and (worktree / marker_path if not Path(marker_path).is_absolute() else Path(marker_path)).exists():
                raise LandRefused("land.in_progress", worktree=str(worktree), operation=msg(label))
        dirty = git(worktree, "status", "--porcelain", "--untracked-files=no")
        if dirty.returncode:
            raise LandRefused("land.status_unreadable", worktree=str(worktree), error=_tail(dirty.stderr, 300))
        if dirty.stdout.strip():
            files = [line[3:] for line in dirty.stdout.splitlines()][:20]
            raise LandRefused("land.dirty", worktree=str(worktree), files=", ".join(files))

    refuse_unless_switchable(repo)
    old_main = git(repo, "rev-parse", "--verify", "--quiet", f"{main_ref}^{{commit}}")
    if old_main.returncode:
        raise LandRefused("land.no_branch", branch=main_name)
    old_main_sha = old_main.stdout.strip()
    if git(repo, "symbolic-ref", "--quiet", main_ref).returncode == 0:
        raise LandRefused("land.symbolic_ref", branch=main_name)

    worktrees = git(repo, "worktree", "list", "--porcelain")
    if worktrees.returncode:
        raise LandRefused("land.worktrees_unreadable", error=_tail(worktrees.stderr, 300))
    main_checkout: Path | None = None
    current: Path | None = None
    for line in worktrees.stdout.splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree "):])
        elif line == f"branch {main_ref}" and current is not None:
            main_checkout = current
    if main_checkout is not None and main_checkout.resolve() != repo.resolve():
        refuse_unless_switchable(main_checkout)

    # --- Fetch the integration commit. ---
    progress("fetch")
    fetched = git(repo, "fetch", "--no-tags", "--no-recurse-submodules", str(bare_repo),
                  f"+{integration_ref}:{fetched_ref}")
    if fetched.returncode:
        git(repo, "update-ref", "-d", fetched_ref)
        raise LandRefused("land.fetch_failed", ref=integration_ref, error=_tail(fetched.stderr, 300))
    integration_sha = git(repo, "rev-parse", "--verify", f"{fetched_ref}^{{commit}}").stdout.strip()

    result: dict[str, Any] = {
        "source_path": str(repo), "main_branch": main_name, "integration_branch": integration_ref.removeprefix("refs/heads/"),
        "old_main": old_main_sha, "integration_commit": integration_sha,
    }
    temp_dir = work_root / job_id
    created_worktree = False
    try:
        if git(repo, "merge-base", "--is-ancestor", integration_sha, old_main_sha).returncode == 0:
            return {**result, "main_commit": old_main_sha, **_said("up_to_date", "land.up_to_date", branch=main_name)}

        # --- Merge onto a temporary branch in a temporary worktree. ---
        progress("merge")
        work_root.mkdir(parents=True, exist_ok=True)
        added = git(repo, "worktree", "add", "--quiet", "-b", temp_branch, str(temp_dir), old_main_sha)
        if added.returncode:
            return {**result, **_said("error", "land.temp_worktree_failed", error=_tail(added.stderr, 500))}
        created_worktree = True
        identity = () if git(temp_dir, "var", "GIT_COMMITTER_IDENT").returncode == 0 else FALLBACK_IDENTITY
        merged = git(
            temp_dir, *identity, "merge", "--no-ff", "--no-edit",
            "-m", f"Merge {result['integration_branch']} into {main_name} (BrainSwat land {job_id})", integration_sha,
        )
        if merged.returncode:
            conflicts = git(temp_dir, "diff", "--name-only", "--diff-filter=U").stdout.split()
            git(temp_dir, "merge", "--abort")
            if conflicts:
                return {**result, "conflicts": conflicts,
                        **_said("conflict", "land.conflict", count=len(conflicts), branch=main_name)}
            return {**result, **_said("error", "land.merge_failed", error=_tail(merged.stdout + merged.stderr, 800))}
        merge_sha = git(temp_dir, "rev-parse", "HEAD").stdout.strip()
        result["merge_commit"] = merge_sha

        # --- Full verification on the merge result. ---
        progress("verify")
        passed, checks = verify(temp_dir)
        result["verification"] = [
            {key: item.get(key) for key in ("name", "cmd", "required", "passed", "exit_code", "duration_ms")}
            for item in checks
        ]
        if not passed:
            failed = [
                {"name": item.get("name"), "cmd": item.get("cmd"), "exit_code": item.get("exit_code"),
                 "output_tail": _tail(str(item.get("output_tail") or ""), 3000)}
                for item in checks if item.get("required", True) and not item.get("passed")
            ]
            return {**result, "failed": failed, **_said(
                "verification_failed", "land.verification_failed",
                checks=", ".join(str(f["name"]) for f in failed), branch=main_name,
            )}

        # --- Fast-forward main, only if nobody moved it meanwhile. ---
        progress("fast_forward")
        now_main = git(repo, "rev-parse", "--verify", f"{main_ref}^{{commit}}").stdout.strip()
        if now_main != old_main_sha:
            return {**result, **_said(
                "main_moved", "land.main_moved", branch=main_name, old=old_main_sha[:8], new=now_main[:8],
            )}
        if main_checkout is not None:
            refuse_unless_switchable(main_checkout)
            head = git(main_checkout, "symbolic-ref", "--quiet", "HEAD").stdout.strip()
            if head != main_ref:
                return {**result, **_said(
                    "main_moved", "land.checkout_moved", checkout=str(main_checkout), branch=main_name,
                )}
            moved = git(main_checkout, "merge", "--ff-only", "--quiet", merge_sha)
        else:
            moved = git(repo, "update-ref", "-m", f"BrainSwat land {job_id}", main_ref, merge_sha, old_main_sha)
        if moved.returncode:
            return {**result, **_said("error", "land.ff_failed", branch=main_name, error=_tail(moved.stdout + moved.stderr, 800))}
        result["main_commit"] = merge_sha

        # --- Push to origin when there is one. ---
        progress("push")
        if git(repo, "remote", "get-url", "origin").returncode:
            skipped = msg("land.no_origin")
            result["push"] = {"pushed": False, "skipped": english(skipped), "skipped_i18n": skipped}
        else:
            pushed = git(repo, "push", "--porcelain", "origin", f"{main_ref}:{main_ref}")
            result["push"] = (
                {"pushed": True, "remote": "origin"} if pushed.returncode == 0
                else {"pushed": False, "error": _tail(pushed.stdout + pushed.stderr, 800)}
            )
    except LandRefused as exc:
        return {**result, "outcome": "error", "message": str(exc), "message_i18n": exc.i18n}
    finally:
        if created_worktree:
            if git(repo, "worktree", "remove", "--force", str(temp_dir)).returncode:
                shutil.rmtree(temp_dir, ignore_errors=True)
                git(repo, "worktree", "prune")
            git(repo, "branch", "-D", temp_branch)
        git(repo, "update-ref", "-d", fetched_ref)

    # --- Bring the Broker's integration branch up to the new main. ---
    progress("sync")
    if sync_back is not None:
        try:
            result["sync"] = {"ok": True, **sync_back()}
        except Exception as exc:  # noqa: BLE001 - main already landed; report the sync problem instead.
            result["sync"] = {"ok": False, "error": str(exc)}
    result.update(_said("landed", "land.landed", branch=main_name, old=old_main_sha[:8], new=result["main_commit"][:8]))
    hint = msg("land.redeploy_hint", branch=main_name)
    result["redeploy_hint"], result["redeploy_hint_i18n"] = english(hint), hint
    return result
