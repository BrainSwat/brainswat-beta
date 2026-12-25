"""Local Windows/macOS Git Worktree isolation, pre-push hygiene gate, and retry-safe cleanup."""

from __future__ import annotations

import codecs
import fnmatch
import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from ma_core.security import NAMED_SECRET_PATTERNS
from ma_core.task_scope import scope_matches
from ma_git.commit_text import AUTHOR, commit_message
from ma_git.git_http_gateway import configure_cross_platform_git_repo


logger = logging.getLogger(__name__)
GLOBAL_FORBIDDEN_PATHS = (
    ".collab/ARCHITECTURE.md",
    ".collab/DECISIONS.md",
    ".collab/reports/**",
)
MAX_HYGIENE_FINDINGS = 50
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass
class ChangedFileStat:
    path: str
    change_type: str  # A | M | D | R
    additions: int
    deletions: int
    previous_path: str | None = None


@dataclass
class HygieneResult:
    path_policy_passed: bool
    path_violations: list[str]
    secret_scan_passed: bool
    secret_findings_count: int
    diff_size_passed: bool
    changed_files: list[ChangedFileStat] = field(default_factory=list)
    total_additions: int = 0
    total_deletions: int = 0
    oversized_files: list[str] = field(default_factory=list)
    findings: list[dict[str, str | int]] = field(default_factory=list)

    @property
    def all_passed(self) -> bool:
        return (
            self.path_policy_passed
            and self.secret_scan_passed
            and self.diff_size_passed
            and not self.oversized_files
        )


def _git(
    repo_dir: Path, *args: str, env: dict[str, str] | None = None, timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
        check=False,
    )


def has_commit(repo_dir: Path, commit: str) -> bool:
    return _git(repo_dir, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0


def _link_info(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return info
    return None


def _remove_read_only(remove: Any, path: str, exc: BaseException) -> None:
    """Git writes its objects read-only, which Windows does not delete."""
    if not isinstance(exc, PermissionError):
        raise exc
    os.chmod(path, stat.S_IWRITE)
    remove(path)


def remove_tree(path: Path, *, retries: int = 4) -> bool:
    """Delete a directory (or a link in its place) without git; return whether its path is absent afterwards."""
    # Keep the last component intact: resolving a junction would delete its target.
    if os.name == "nt":
        full = os.path.abspath(path)
        if not full.startswith("\\\\"):
            path = Path("\\\\?\\" + full)
    for attempt in range(retries):
        try:
            link = _link_info(path)
            if link is not None:
                if os.name == "nt" and link.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                    path.rmdir()
                else:
                    path.unlink()
            else:
                shutil.rmtree(path, onexc=_remove_read_only if os.name == "nt" else None)
            return True
        except FileNotFoundError:
            if not os.path.lexists(path):
                return True
        except OSError:
            time.sleep(0.15 * (attempt + 1))
    return False


def _match_any_glob(path: str, patterns: Iterable[str]) -> bool:
    """Whether a path is meant by one of the globs of `allowed_paths` or `forbidden_paths`.

    A glob can be read in two ways and counts in both: as in a task's scope, where `src/**/*.py` includes `src/a.py`
    (`scope_matches`), and as here ever since, where a `*` also spans folders, so that `*.pem` guards what lies deeper
    (`_within_folder` in `ma_broker/scheduling/task_scope.py` cuts globs to a source's folder by that reading).
    """
    return any(
        scope_matches(path, pattern) or fnmatch.fnmatch(path, pattern.removeprefix("./"))
        for pattern in (pattern.replace("\\", "/") for pattern in patterns)
    )


def _added_diff_lines(patch: str) -> Iterable[tuple[str, int, str]]:
    path = ""
    new_line: int | None = None
    for line in patch.split("\n"):
        if line.startswith("diff --git "):
            path = ""
            new_line = None
        elif line.startswith("@@ "):
            header = _HUNK_HEADER.match(line)
            new_line = int(header[1]) if header else None
        elif new_line is None and line.startswith("+++ "):
            git_path = line[4:].removesuffix("\t")
            # Git quotes unusual paths using C escapes, including octal UTF-8 bytes.
            if git_path.startswith('"'):
                git_path = codecs.escape_decode(git_path[1:-1].encode("utf-8"))[0].decode(
                    "utf-8", errors="replace",
                )
            path = git_path.removeprefix("b/")
        elif new_line is not None and line.startswith(("+", " ")):
            if line.startswith("+"):
                yield path, new_line, line[1:]
            new_line += 1


# B130: an executor once left a source tree cut into dozens of archives in the worktree, and all of it was pushed.
TASK_TMP_DIR = ".ma-tmp"
MAX_ADDED_BYTES = 20 * 1024 * 1024
MAX_ADDED_OUTSIDE_SCOPE = 20

# Build and tool caches that verification or the executor create while running tests. Listed in the base clone's
# info/exclude (shared by all its worktrees) so `git add -A` never commits them into a task branch when the
# project has no .gitignore (B43). Exclude rules never affect files the repository already tracks.
CACHE_EXCLUDE_PATTERNS = (
    "__pycache__/",
    "*.py[cod]",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".tox/",
    "node_modules/",
    ".cache/",
    # F59: an editable install of a setuptools project (`uv sync`, `pip install -e .`) writes it into the source tree.
    "*.egg-info/",
    # B130: where the executor guides tell an executor to put temporary files and archives.
    f"/{TASK_TMP_DIR}/",
)
_CACHE_EXCLUDE_HEADER = "# ma: build and tool caches (B43)"


def ensure_cache_excludes(repo_dir: Path) -> bool:
    """Append CACHE_EXCLUDE_PATTERNS to the repository's info/exclude once; keep everything already there."""
    exclude_rel = _git(repo_dir, "rev-parse", "--git-path", "info/exclude").stdout.strip()
    if not exclude_rel:
        return False
    exclude = Path(exclude_rel) if Path(exclude_rel).is_absolute() else Path(repo_dir) / exclude_rel
    existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    lines = set(existing.splitlines())
    missing = [pattern for pattern in CACHE_EXCLUDE_PATTERNS if pattern not in lines]
    if not missing:
        return False
    block = ([_CACHE_EXCLUDE_HEADER] if _CACHE_EXCLUDE_HEADER not in lines else []) + missing
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text(existing + prefix + "\n".join(block) + "\n", encoding="utf-8")
    return True


class WorktreeManager:
    """Manages short-path isolated Worktrees (`<local_root>/wt/<short_key>`) per task attempt."""

    def __init__(self, repos_dir: Path, worktrees_dir: Path) -> None:
        self.repos_dir = repos_dir
        self.worktrees_dir = worktrees_dir
        self.repos_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)

    def ensure_base_repo(self, project_id: str, remote_url: str, *, git_env: dict[str, str] | None = None) -> Path:
        base_dir = self.repos_dir / project_id
        if not (base_dir / ".git").exists():
            res = subprocess.run(
                ["git", "clone", remote_url, str(base_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=git_env,
                check=False,
            )
            if res.returncode != 0:
                raise RuntimeError(f"git clone failed for {project_id}: {res.stderr.strip()}")
            configure_cross_platform_git_repo(base_dir, is_bare=False)
        else:
            _git(base_dir, "remote", "set-url", "origin", remote_url)
            fetch_res = _git(base_dir, "fetch", "origin", "--prune", env=git_env)
            if fetch_res.returncode != 0:
                raise RuntimeError(f"git fetch failed for {project_id}: {fetch_res.stderr.strip()}")
            head_res = _git(base_dir, "remote", "set-head", "origin", "--auto", env=git_env)
            if head_res.returncode != 0:
                logger.warning("Could not update origin/HEAD for %s: %s", project_id, head_res.stderr.strip())
            configure_cross_platform_git_repo(base_dir, is_bare=False)
        ensure_cache_excludes(base_dir)
        return base_dir

    @staticmethod
    def _worktree_attempt_prefix(project_id: str, task_id: str) -> str:
        identity = f"{project_id}/{task_id}".encode("utf-8")
        digest = hashlib.sha256(identity).hexdigest()[:8]
        # A dot cannot occur in a legacy name because task and project IDs exclude it.
        return f"{project_id[:8]}-{task_id[:16]}.{digest}-a"

    def short_worktree_path(self, project_id: str, task_id: str, attempt_no: int) -> Path:
        return self.worktrees_dir / f"{self._worktree_attempt_prefix(project_id, task_id)}{attempt_no}"

    def prepare_worktree(
        self,
        *,
        project_id: str,
        remote_url: str,
        task_id: str,
        attempt_no: int,
        agent_id: str,
        base_commit: str,
        resume_from_branch: str | None = None,
        resume_from_local_attempt: int | None = None,
        git_env: dict[str, str] | None = None,
    ) -> tuple[Path, str]:
        base_dir = self.ensure_base_repo(project_id, remote_url, git_env=git_env)
        wt_path = self.short_worktree_path(project_id, task_id, attempt_no)
        branch = f"agent/{project_id}/{task_id}/{agent_id}-a{attempt_no}"

        if wt_path.exists() and not self.cleanup_worktree(project_id, wt_path):
            raise RuntimeError(f"Could not remove existing worktree: {wt_path}")

        start_ref = base_commit
        if resume_from_branch:
            chk = _git(base_dir, "rev-parse", "--verify", f"origin/{resume_from_branch}")
            if chk.returncode == 0 and chk.stdout.strip():
                start_ref = chk.stdout.strip()

        # Delete stale local branch if re-running same attempt key
        _git(base_dir, "branch", "-D", branch)
        res = _git(base_dir, "worktree", "add", "-b", branch, str(wt_path), start_ref)
        if res.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {res.stderr.strip()}")
        configure_cross_platform_git_repo(wt_path, is_bare=False)
        if resume_from_local_attempt is not None:
            previous = self.short_worktree_path(project_id, task_id, resume_from_local_attempt)
            previous_branch = f"agent/{project_id}/{task_id}/{agent_id}-a{resume_from_local_attempt}"
            self._restore_local_changes(previous, wt_path, previous_branch)
        return wt_path, branch

    @staticmethod
    def _restore_local_changes(previous: Path, destination: Path, previous_branch: str) -> None:
        """Carry over the previous checkout's final content without inheriting its local commits."""
        if previous.is_symlink() or not (previous / ".git").is_file():
            return
        start = _git(destination, "rev-parse", "HEAD")
        start.check_returncode()
        base_commit = start.stdout.strip()
        # The branch creation entry records the actual checkout, including any pushed fallback.
        reflog = _git(previous, "reflog", "show", "--format=%H%x09%gs", f"refs/heads/{previous_branch}")
        entries = reflog.stdout.splitlines()
        if reflog.returncode != 0 or not entries:
            return
        original_commit, _, action = entries[-1].partition("\t")
        if original_commit != base_commit or not action.startswith("branch: Created from "):
            return
        if _git(previous, "merge-base", "--is-ancestor", base_commit, "HEAD").returncode != 0:
            return
        try:
            index_result = _git(previous, "rev-parse", "--git-path", "index")
            if index_result.returncode != 0:
                raise RuntimeError(index_result.stderr.strip())
            with tempfile.TemporaryDirectory(dir=destination.parent) as temp_dir:
                index = Path(temp_dir).resolve() / "index"
                shutil.copyfile(previous / index_result.stdout.strip(), index)
                env = {**os.environ, "GIT_INDEX_FILE": str(index)}
                staged = _git(previous, "add", "-A", env=env)
                if staged.returncode != 0:
                    raise RuntimeError(staged.stderr.strip())
                snapshot = subprocess.run(
                    ["git", "-C", str(previous), "diff", "--cached", "--binary", "--full-index",
                     "--no-ext-diff", "--no-textconv", base_commit, "--"],
                    env=env, capture_output=True, check=True,
                ).stdout
        except (OSError, RuntimeError, subprocess.CalledProcessError):
            if not (previous / ".git").is_file():
                return
            raise
        if snapshot:
            subprocess.run(
                ["git", "-C", str(destination), "apply", "--index", "--whitespace=nowarn"],
                input=snapshot, capture_output=True, check=True,
            )

    def prepare_detached_worktree(
        self, *, project_id: str, remote_url: str, name: str, branch: str, commit: str,
        git_env: dict[str, str] | None = None,
    ) -> Path:
        """Check out `commit` (the head of `branch` on the Broker) detached, for a read-only merge check (B22)."""
        base_dir = self.ensure_base_repo(project_id, remote_url, git_env=git_env)
        head = _git(base_dir, "rev-parse", "--verify", f"origin/{branch}^{{commit}}")
        if head.returncode != 0 or head.stdout.strip() != commit:
            raise RuntimeError(f"Branch '{branch}' is not at the expected commit {commit[:12]}")
        wt_path = self.worktrees_dir / name
        if wt_path.exists() and not self.cleanup_worktree(project_id, wt_path):
            raise RuntimeError(f"Could not remove existing worktree: {wt_path}")
        res = _git(base_dir, "worktree", "add", "--detach", str(wt_path), commit)
        if res.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {res.stderr.strip()}")
        configure_cross_platform_git_repo(wt_path, is_bare=False)
        return wt_path

    def refresh_code_copy(self, project_id: str, copy: Path, commit: str, *, deadline: float) -> None:
        """Make `copy` a clean detached checkout of `commit`, which the repository cache must already hold.

        Uses no network. Every git call is one process without children, killed at `deadline` (`time.monotonic()`), so
        when this raises (TimeoutError, RuntimeError, OSError) nothing is left running that could change the copy.
        """
        base_dir = self.repos_dir / project_id

        def run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            try:
                return _git(
                    repo, "-c", f"core.hooksPath={os.devnull}", "-c", "submodule.recurse=false", *args, timeout=left,
                )
            except subprocess.TimeoutExpired:
                raise TimeoutError from None

        def must(repo: Path, *args: str) -> str:
            result = run(repo, *args)
            if result.returncode:
                raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()}")
            return result.stdout

        def checkout() -> None:
            must(copy, "checkout", "--quiet", "--force", "--detach", commit)
            must(copy, "clean", "-ffdxq")
            if must(copy, "rev-parse", "HEAD").strip() != commit:
                raise RuntimeError("the copy is not at the expected commit")
            changed = must(copy, "status", "--porcelain", "--untracked-files=all", "--ignored").splitlines()
            # A file committed with other line ends than its .gitattributes asks for shows as changed right after a
            # checkout; its text is still the commit's.
            if changed and (
                any(not line.startswith(" M ") for line in changed)
                or run(copy, "diff", "--quiet", "--no-ext-diff", "--no-textconv", "--ignore-cr-at-eol", "HEAD").returncode
            ):
                raise RuntimeError(f"the copy differs from the commit in {len(changed)} file(s)")

        # Only a worktree of this project's cache is reused: git run in any other directory could act on a repository
        # around it.
        if _link_info(copy) is None and self._owning_project(copy) == project_id:
            try:
                return checkout()
            except RuntimeError:
                logger.warning("Rebuilding the code copy of %s after checkout failed", project_id)
        if not remove_tree(copy):
            raise RuntimeError("the old copy could not be deleted")
        copy.parent.mkdir(parents=True, exist_ok=True)
        must(base_dir, "worktree", "prune")
        # `worktree add` checks out in a child process, which would outlive a killed parent: check out separately.
        must(base_dir, "worktree", "add", "--no-checkout", "--detach", str(copy), commit)
        checkout()

    def collect_changed_files(self, wt_path: Path, base_commit: str) -> list[ChangedFileStat]:
        # Stage untracked files intentionally with -N so diff stats cover new files without altering commit state
        _git(wt_path, "add", "-N", ".")
        status_res = _git(wt_path, "diff", "--name-status", "-z", base_commit)
        numstat_res = _git(wt_path, "diff", "--numstat", "-z", base_commit)

        type_map: dict[str, str] = {}
        status_fields = iter(status_res.stdout.rstrip("\0").split("\0"))
        for status in status_fields:
            if not status:
                break
            raw_type = status[0]
            path = next(status_fields)
            if raw_type in ("R", "C"):
                path = next(status_fields)
            type_map[path] = raw_type if raw_type in ("A", "M", "D", "R") else "M"

        stats: list[ChangedFileStat] = []
        numstat_fields = iter(numstat_res.stdout.rstrip("\0").split("\0"))
        for entry in numstat_fields:
            if not entry:
                break
            add_s, del_s, path = entry.split("\t", 2)
            previous_path = None
            if not path:  # Renames and copies carry two separate NUL-terminated paths.
                source = next(numstat_fields)
                path = next(numstat_fields)
                if type_map.get(path) == "R":
                    previous_path = source
            adds = int(add_s) if add_s.isdigit() else 0
            dels = int(del_s) if del_s.isdigit() else 0
            stats.append(
                ChangedFileStat(
                    path=path,
                    change_type=type_map.get(path, "M"),
                    additions=adds,
                    deletions=dels,
                    previous_path=previous_path,
                )
            )
        return stats

    def run_hygiene_checks(
        self,
        *,
        wt_path: Path,
        base_commit: str,
        allowed_paths: list[str] | None = None,
        forbidden_paths: list[str] | None = None,
        max_diff_lines: int = 2000,
        max_file_bytes: int = 10 * 1024 * 1024,
        max_added_bytes: int = MAX_ADDED_BYTES,
        scope_paths: list[str] | None = None,
        require_clean_git_diff: bool = False,
    ) -> HygieneResult:
        changed = self.collect_changed_files(wt_path, base_commit)
        total_add = sum(c.additions for c in changed)
        total_del = sum(c.deletions for c in changed)

        violations: list[str] = []
        findings: list[dict[str, str | int]] = []
        if require_clean_git_diff and changed:
            violations.append(f"Read-only task left {len(changed)} modified file(s)")

        merged_forbidden = [*GLOBAL_FORBIDDEN_PATHS, *(forbidden_paths or [])]
        wt_resolved = wt_path.resolve()
        oversized: list[str] = []
        added_bytes = 0
        added_outside: list[str] = []

        for item in changed:
            paths = [item.path, item.previous_path] if item.previous_path is not None else [item.path]
            for path in paths:
                if require_clean_git_diff:
                    findings.append({"path": path, "reason": "read_only_change"})
                if _match_any_glob(path, merged_forbidden):
                    violations.append(f"Forbidden path modified: {path}")
                    findings.append({"path": path, "reason": "forbidden_path"})
                if allowed_paths and not _match_any_glob(path, allowed_paths):
                    violations.append(f"Outside allowed_paths: {path}")
                    findings.append({"path": path, "reason": "outside_allowed_paths"})

            full_p = wt_path / item.path
            if full_p.is_symlink():
                try:
                    full_p.resolve().relative_to(wt_resolved)
                except ValueError:
                    violations.append(f"Symlink escape outside worktree: {item.path}")
                    findings.append({"path": item.path, "reason": "symlink_escape"})
            elif full_p.is_file():
                size = full_p.stat().st_size
                if item.change_type == "A":
                    added_bytes += size
                    if scope_paths and not any(scope_matches(item.path, pattern) for pattern in scope_paths):
                        added_outside.append(item.path)
                if size > max_file_bytes:
                    oversized.append(item.path)
                    findings.append({"path": item.path, "size_bytes": size, "limit_bytes": max_file_bytes})

        # B130: many files, each small enough, can still be a push nobody wanted. A few new files outside the declared
        # scope stay a note for the reviewer (`scope_check`); this many are leftovers or another task's work.
        if added_bytes > max_added_bytes:
            violations.append(f"New files add up to {added_bytes} bytes (limit {max_added_bytes})")
            findings.append({
                "path": "(all new files together)", "size_bytes": added_bytes, "limit_bytes": max_added_bytes,
            })
        if len(added_outside) > MAX_ADDED_OUTSIDE_SCOPE:
            violations.append(f"{len(added_outside)} new files are outside the declared scope")
            findings.extend({"path": path, "reason": "outside_allowed_paths"} for path in added_outside[:20])

        # Scan added lines in diff for secret patterns
        diff_res = _git(
            wt_path, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-textconv",
            "--dst-prefix=b/", base_commit,
        )
        secret_hits = 0
        for path, line, added_line in _added_diff_lines(diff_res.stdout):
            rules = [name for name, pattern in NAMED_SECRET_PATTERNS if pattern.search(added_line)]
            if rules:
                secret_hits += 1
                findings.extend({"path": path, "line": line, "rule": rule} for rule in rules)

        diff_size_ok = (total_add + total_del) <= max_diff_lines
        if not diff_size_ok:
            findings.append({
                "total_additions": total_add, "total_deletions": total_del, "limit_lines": max_diff_lines,
            })
        return HygieneResult(
            path_policy_passed=len(violations) == 0,
            path_violations=violations,
            secret_scan_passed=secret_hits == 0,
            secret_findings_count=secret_hits,
            diff_size_passed=diff_size_ok,
            changed_files=changed,
            total_additions=total_add,
            total_deletions=total_del,
            oversized_files=oversized,
            findings=findings,
        )

    def commit_and_push(
        self,
        *,
        wt_path: Path,
        branch: str,
        task_id: str,
        agent_id: str,
        title: str,
        git_env: dict[str, str] | None = None,
        incomplete_reason: str | None = None,
        remote_url: str | None = None,
    ) -> tuple[str, bool]:
        """Auto-stage/commit remaining worktree changes and push task branch to origin.

        `remote_url`: where the Broker is now, when its address may have changed since the worktree was prepared.

        `incomplete_reason` (e.g. "timed out") marks the commit as unfinished work kept for the next attempt (B57).
        """
        staged = _git(wt_path, "add", "-A")
        if staged.returncode:
            raise RuntimeError(f"git add failed: {staged.stderr.strip()}")
        status_res = _git(wt_path, "status", "--porcelain")
        status_res.check_returncode()
        merging = _git(wt_path, "rev-parse", "--verify", "-q", "MERGE_HEAD").returncode == 0
        if status_res.stdout.strip() or merging:
            message = commit_message(title, task_id=task_id, agent_id=agent_id, incomplete=incomplete_reason)
            commit_args = ("--no-edit",) if merging and not incomplete_reason else ("-m", message)
            commit_res = _git(
                wt_path,
                "-c",
                f"user.name={AUTHOR}",
                "-c",
                "user.email=worker@multi-agent.local",
                "commit",
                *commit_args,
            )
            if commit_res.returncode != 0:
                raise RuntimeError(f"git commit failed: {commit_res.stderr.strip()}")

        head_sha = _git(wt_path, "rev-parse", "HEAD").stdout.strip()
        if remote_url:
            _git(wt_path, "remote", "set-url", "origin", remote_url)
        push_res = _git(wt_path, "push", "-u", "origin", f"HEAD:refs/heads/{branch}", env=git_env)
        if push_res.returncode != 0:
            raise RuntimeError(f"git push failed: {push_res.stderr.strip()}")
        return head_sha, True

    def cleanup_worktree(self, project_id: str, wt_path: Path, *, retries: int = 4) -> bool:
        """Remove the worktree and return whether its path is absent afterwards."""
        base_dir = self.repos_dir / project_id
        for attempt in range(retries):
            if (base_dir / ".git").exists():
                _git(base_dir, "worktree", "remove", "--force", str(wt_path))
                _git(base_dir, "worktree", "prune")
            if wt_path.exists():
                try:
                    shutil.rmtree(wt_path, ignore_errors=False)
                except OSError:
                    time.sleep(0.15 * (attempt + 1))
                    continue
            if not wt_path.exists():
                return True
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
            if (base_dir / ".git").exists():
                _git(base_dir, "worktree", "prune")
        return not wt_path.exists()

    def cleanup_task_worktrees(
        self, project_id: str, task_id: str, *, below_attempt: int | None = None, keep: Iterable[Path] = (),
    ) -> int:
        """Remove this task's digest-named attempts (only those before `below_attempt` if given), except `keep`.

        Returns the number of paths removed.
        """
        if not self.worktrees_dir.exists():
            return 0
        kept = {Path(p).resolve() for p in keep}
        prefix = self._worktree_attempt_prefix(project_id, task_id)
        cleaned = 0
        for entry in list(self.worktrees_dir.iterdir()):
            if not entry.name.startswith(prefix):
                continue
            attempt = entry.name[len(prefix):]
            if not (attempt.isascii() and attempt.isdecimal() and entry.is_dir()):
                continue
            if below_attempt is not None and int(attempt) >= below_attempt:
                continue
            if entry.resolve() in kept:
                continue
            if self.cleanup_worktree(project_id, entry):
                cleaned += 1
        return cleaned

    def _owning_project(self, wt_path: Path) -> str | None:
        """The project whose base clone registered this worktree, read from its `.git` file."""
        try:
            gitdir = (wt_path / ".git").read_text(encoding="utf-8").strip().removeprefix("gitdir:").strip()
        except OSError:
            return None
        # <repos_dir>/<project_id>/.git/worktrees/<name>
        parts = Path(gitdir).parts
        if len(parts) >= 4 and parts[-2] == "worktrees" and parts[-3] == ".git":
            return parts[-4]
        return None

    def prune_stale_worktrees(self, *, max_age_sec: float, keep: Iterable[Path] = ()) -> list[str]:
        """Remove worktrees untouched for `max_age_sec`, except `keep` (live attempts); return removed paths (F09).

        Successful attempts are removed right after their report; failed, cancelled, expired or crashed ones stay
        for inspection until this sweep. Reports, branches and SHAs live on the Broker, so nothing reviewable is lost.
        """
        if not self.worktrees_dir.exists():
            return []
        kept = {Path(p).resolve() for p in keep}
        cutoff = time.time() - max_age_sec
        removed: list[str] = []
        for entry in list(self.worktrees_dir.iterdir()):
            if not entry.is_dir() or entry.resolve() in kept:
                continue
            try:
                if entry.stat().st_mtime > cutoff:
                    continue
            except OSError:
                continue
            project_id = self._owning_project(entry)
            if project_id is not None:
                done = self.cleanup_worktree(project_id, entry)
            else:
                shutil.rmtree(entry, ignore_errors=True)
                done = not entry.exists()
            if done:
                removed.append(str(entry))
        return removed

    def list_active_worktrees(self) -> list[dict[str, str]]:
        """Enumerate existing worktree folders on disk for crash-recovery reconciliation."""
        found: list[dict[str, str]] = []
        if not self.worktrees_dir.exists():
            return found
        for entry in self.worktrees_dir.iterdir():
            if entry.is_dir():
                found.append({"path": str(entry), "name": entry.name})
        return found
