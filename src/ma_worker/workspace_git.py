"""Git workspaces and deliverables for Worker tasks and diagnostics."""

from __future__ import annotations

import asyncio
import os
import platform
import re
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ma_core.config import WorkerConfig
from ma_core.instruction_files import (
    INSTRUCTION_FILE_BY_CLI, inject_topology_block, render_topology_block, strip_topology_block,
    valid_instruction_filename,
)
from ma_core.task_scope import scope_matches
from ma_git.commit_text import AUTHOR
from ma_git.worktree_manager import (
    MAX_HYGIENE_FINDINGS, HygieneResult, WorktreeManager, _git, has_commit, remove_tree,
)


def without_git_credential_helpers(existing: str = "") -> str:
    """`GIT_CONFIG_PARAMETERS` value that also resets `credential.helper` (what `git -c credential.helper=` sets).

    The worker authenticates to the broker's git gateway with its own token via GIT_ASKPASS. Without this, the
    host user's helpers (`store`, Git Credential Manager on Windows) are asked first: they save the worker
    token into the user's credential store and replay stale tokens from earlier brokers on the same
    host:port, so the clone fails with "Authentication failed". An empty value clears the helper list
    (git >= 2.9); unlike GIT_CONFIG_COUNT (git 2.31+) this works on git 2.25.
    """
    reset = "'credential.helper='"
    return f"{existing} {reset}".strip() if existing else reset


def worktree_retention_sec() -> float:
    """How long a finished attempt's worktree stays for inspection (MA_WORKTREE_RETENTION_HOURS, default 24)."""
    try:
        hours = float(os.environ.get("MA_WORKTREE_RETENTION_HOURS", "24"))
    except ValueError:
        hours = 24.0
    return max(hours, 0.0) * 3600.0


@dataclass(frozen=True)
class PreparedWorktree:
    path: Path
    branch: str
    git_env: dict[str, str]
    merge_commit: str | None = None
    conflict_paths: tuple[str, ...] = ()
    remote: tuple[str, str] = ("", "")  # the Broker's address at that time, and the repository's path below it


class UnresolvedMergeError(RuntimeError):
    """The continuation cannot be published until its merge is resolved."""


@dataclass(frozen=True)
class InstructionDelivery:
    """Outcome of writing the topology block into an agent's instruction file (U5)."""

    written: bool
    path: Path | None
    reason: str


def exclude_from_git(directory: Path, entry: str) -> None:
    """Add a line to the `info/exclude` of the repository of `directory`, which all its worktrees share."""
    exclude_rel = _git(directory, "rev-parse", "--git-path", "info/exclude").stdout.strip()
    if not exclude_rel:
        raise LookupError("could not locate the repository's info/exclude")
    exclude = Path(exclude_rel) if Path(exclude_rel).is_absolute() else directory / exclude_rel
    existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    if entry not in existing.splitlines():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        prefix = "" if not existing or existing.endswith("\n") else "\n"
        exclude.write_text(f"{existing}{prefix}{entry}\n", encoding="utf-8")


def write_instruction_file(directory: Path, filename: str, markdown: str, *, git_required: bool = False) -> InstructionDelivery:
    """Write the managed topology block into `directory/filename` without ever touching a checked-in file.

    In a git checkout the file must not be tracked (compared case-insensitively, as on NTFS); it is then added to
    the repository's info/exclude so it never shows up in status, diffs, hygiene or the pushed commit. A tracked
    file is left alone and the caller falls back to another channel. Outside git (`git_required=False`) the block
    is simply merged into the file. Text outside the managed markers is kept either way.
    """
    if not valid_instruction_filename(filename):
        return InstructionDelivery(False, None, f"invalid instruction file name {filename!r}")
    directory = Path(directory)
    if not directory.is_absolute() or not directory.is_dir():
        return InstructionDelivery(False, None, f"{directory} is not an existing absolute directory")
    target = directory / filename
    inside = _git(directory, "rev-parse", "--is-inside-work-tree")
    if inside.returncode == 0 and inside.stdout.strip() == "true":
        top = _git(directory, "rev-parse", "--show-toplevel").stdout.strip()
        if not top or Path(top).resolve() != directory.resolve():
            return InstructionDelivery(False, None, f"{directory} is inside a git checkout but not its top level")
        tracked = _git(directory, "ls-files", "-z", "--", f":(icase){filename}")
        if tracked.returncode != 0:
            return InstructionDelivery(False, None, f"git ls-files failed: {tracked.stderr.strip()}")
        if tracked.stdout.strip("\0"):
            return InstructionDelivery(False, None, f"{filename} is checked into the repository; not modified")
        try:
            exclude_from_git(directory, f"/{filename}")
        except LookupError as exc:
            return InstructionDelivery(False, None, str(exc))
    elif git_required:
        return InstructionDelivery(False, None, f"{directory} is not a git checkout")
    current = target.read_text(encoding="utf-8") if target.is_file() else ""
    target.write_text(inject_topology_block(current, render_topology_block(markdown)), encoding="utf-8")
    return InstructionDelivery(True, target, f"written to {filename}")


def remove_instruction_block(path: str) -> tuple[bool, str]:
    """Remove the managed topology block from the instruction file at `path`; (done, what happened).

    Only a file a CLI reads its instructions from, and only the text between the markers: the rest of the file is
    kept, and a file that held nothing else is deleted. Done also when there is nothing of ours to remove.
    """
    target = Path(path)
    if not target.is_absolute() or target.name not in INSTRUCTION_FILE_BY_CLI.values():
        return False, f"{path!r} is not an instruction file path"
    if not target.is_file():
        return True, f"{target}: no such file, nothing to remove"
    tracked = _git(target.parent, "ls-files", "-z", "--", f":(icase){target.name}") if target.parent.is_dir() else None
    if tracked is not None and tracked.returncode == 0 and tracked.stdout.strip("\0"):
        return False, f"{target} is checked into its repository; not modified"
    remaining = strip_topology_block(target.read_text(encoding="utf-8"))
    if remaining is None:
        return True, f"{target}: no BrainSwat block in the file, left as it is"
    if remaining.strip():
        target.write_text(remaining, encoding="utf-8")
        return True, f"{target}: block removed, the rest of the file kept"
    target.unlink()
    return True, f"{target}: file removed (it held only the block)"


def must_stay_clean(spec: dict[str, Any]) -> bool:
    """Whether the task must end without changes. The Broker plans retries by the same rule (B182, `must_stay_clean`
    in `ma_broker.scheduling.recovery`)."""
    return bool((spec.get("verification") or {}).get("require_clean_git_diff", spec["sandbox_mode"] == "read-only"))


class GitWorkspace:
    """Apply the Worker's Git policy using the shared worktree manager."""

    def __init__(self, config: WorkerConfig, worker_token: Callable[[], str]) -> None:
        self.config = config
        self._worker_token = worker_token
        self.manager = WorktreeManager(config.repos_dir, config.worktrees_dir)
        # Git work on a project's shared repository cache (clone, fetch, worktree add, config writes) runs in
        # threads (B74). It used to be serialised by the event loop; concurrent runs collide on git's lock
        # files (e.g. config.lock), so keep one at a time per project.
        self._repo_locks: dict[str, threading.Lock] = {}
        self._repo_locks_guard = threading.Lock()

    def _repo_lock(self, project_id: str) -> threading.Lock:
        with self._repo_locks_guard:
            return self._repo_locks.setdefault(project_id, threading.Lock())

    async def _in_repo_thread(
        self, project_id: str, func: Callable[..., Any], /, *args: Any, lock_deadline: float | None = None, **kwargs: Any,
    ) -> Any:
        """Run blocking git work off the event loop, one call at a time per project repository. With `lock_deadline`
        (`time.monotonic()`) it raises TimeoutError, having done nothing, when other work holds the repository then."""
        lock = self._repo_lock(project_id)

        def locked() -> Any:
            wait = -1 if lock_deadline is None else max(0.0, lock_deadline - time.monotonic())
            if not lock.acquire(timeout=wait):
                raise TimeoutError
            try:
                return func(*args, **kwargs)
            finally:
                lock.release()

        return await asyncio.to_thread(locked)

    def auth_env(self) -> dict[str, str]:
        """Provide Git Smart HTTP credentials via GIT_ASKPASS without embedding tokens in URLs."""
        env = os.environ.copy()
        env["MA_GIT_TOKEN"] = self._worker_token()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"
        # The Broker's own host too: an older curl does not read the address range.
        env["NO_PROXY"] = f"127.0.0.1,localhost,100.64.0.0/10,{urlsplit(self.config.broker_url).hostname or ''}".rstrip(",")
        if platform.system().lower().startswith("win"):
            askpass = self.config.spool_dir / "git_askpass.cmd"
            if not askpass.exists():
                askpass.write_text(
                    "@echo off\r\n"
                    "echo %* | findstr /I \"Username\" >nul && (echo worker & exit /b 0)\r\n"
                    "echo %MA_GIT_TOKEN%\r\n",
                    encoding="ascii",
                )
        else:
            askpass = self.config.spool_dir / "git_askpass.sh"
            if not askpass.exists():
                askpass.write_text(
                    "#!/bin/sh\n"
                    "case \"$1\" in *Username*) echo worker ;; *) echo \"$MA_GIT_TOKEN\" ;; esac\n",
                    encoding="utf-8",
                )
                askpass.chmod(0o700)
        env["GIT_ASKPASS"] = str(askpass)
        env["GIT_CONFIG_PARAMETERS"] = without_git_credential_helpers(env.get("GIT_CONFIG_PARAMETERS", ""))
        return env

    async def prepare(
        self,
        claim: dict[str, Any],
        attempt_no: int,
        before_checkout: Callable[[], Awaitable[None]],
    ) -> PreparedWorktree:
        spec = claim["task_spec"]
        remote = self.config.broker_url, claim["git_remote_path"]
        remote_url = "".join(remote)
        git_env = self.auth_env()
        ctx_pack = spec.get("context_pack") or {}
        retry = claim.get("task_context") or {}
        # B182: an older Broker may still ask to bring an earlier attempt's files into a task that must leave none.
        clean_retry = attempt_no > 1 and must_stay_clean(spec)
        merge_update = None if clean_retry else retry.get("merge_base_update")
        previous = retry.get("previous_attempt") or {}
        local_attempt = previous.get("attempt_no")
        reuse_local = (
            retry.get("reuse_worktree")
            and not clean_retry
            and spec["sandbox_mode"] == "workspace-write"
            and previous.get("node_id") == self.config.node_id
            and previous.get("agent") == spec["target_agent"]
            and previous.get("pushed") is False
            and isinstance(local_attempt, int) and 0 < local_attempt < attempt_no
        )
        await before_checkout()
        # B74: clone/fetch/worktree add block for as long as the network takes (minutes for a first clone over
        # Tailscale). Run them in a thread so the event loop keeps sending the lease heartbeats.
        path, branch = await self._in_repo_thread(
            spec["project_id"],
            self.manager.prepare_worktree,
            project_id=spec["project_id"],
            remote_url=remote_url,
            task_id=spec["task_id"],
            attempt_no=attempt_no,
            agent_id=spec["target_agent"],
            base_commit=spec["base_commit"],
            resume_from_branch=None if merge_update or clean_retry else ctx_pack.get("resume_from_branch"),
            resume_from_local_attempt=local_attempt if reuse_local and not merge_update else None,
            git_env=git_env,
        )
        if merge_update:
            commit, conflicts = await self._in_repo_thread(
                spec["project_id"], self._merge_previous_attempt, path, merge_update, git_env,
            )
            return PreparedWorktree(path, branch, git_env, commit, conflicts, remote=remote)
        return PreparedWorktree(path, branch, git_env, remote=remote)

    def _bring_commits(self, project_id: str, git_remote_path: str, commits: list[str], fetched: set[str]) -> Path:
        """This node's repository cache of a project, fetched first when a commit is missing. `fetched` holds the
        projects one Brain turn has fetched already: it asks for each at most once."""
        repo = self.manager.repos_dir / project_id
        cached = (repo / ".git").exists()
        if cached and all(has_commit(repo, commit) for commit in commits):
            return repo
        if project_id not in fetched:
            fetched.add(project_id)
            return self.manager.ensure_base_repo(
                project_id, f"{self.config.broker_url}{git_remote_path}", git_env=self.auth_env(),
            )
        if not cached:
            raise RuntimeError("the project could not be fetched in this turn")
        return repo

    async def fetch_for_review(
        self, project_id: str, git_remote_path: str, items: list[dict[str, str]], fetched: set[str] | None = None,
    ) -> tuple[Path, set[str]]:
        """B149: bring a project's commits into this node's repository cache for a Brain to read.

        Returns its git directory and the `head` commits that are really there with their base. The Brain's own
        working directory, the operator's checkout, is not touched.
        """
        def fetch() -> tuple[Path, set[str]]:
            repo = self._bring_commits(
                project_id, git_remote_path, [item[key] for item in items for key in ("base", "head")],
                set() if fetched is None else fetched,
            )
            return repo / ".git", {
                item["head"] for item in items if all(has_commit(repo, item[key]) for key in ("base", "head"))
            }

        return await self._in_repo_thread(project_id, fetch)

    # The code copies of managed Brain turns. They are worktrees of the repository cache, outside `worktrees_dir`,
    # whose stale entries are deleted. One Brain runs one turn at a time, so a copy per Brain has one reader.

    def code_copy_path(self, brain_id: str, project_id: str) -> Path:
        return self.config.local_root.resolve() / "brain_code" / brain_id / project_id

    async def fetch_for_code(
        self, project_id: str, git_remote_path: str, commit: str, fetched: set[str], *, deadline: float,
    ) -> bool:
        """Whether the cache holds `commit`, fetching only when it does not. A caller may give up waiting: the thread
        then finishes the fetch and touches no copy."""
        def fetch() -> bool:
            return has_commit(self._bring_commits(project_id, git_remote_path, [commit], fetched), commit)

        async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
            return await self._in_repo_thread(project_id, fetch, lock_deadline=deadline)

    async def refresh_code_copy(self, brain_id: str, project_id: str, commit: str, *, deadline: float) -> Path:
        """Check `commit` out in the Brain's copy of the project. Ends by itself at `deadline`: await it to the end,
        so that no thread changes the copy after its outcome is known."""
        copy = self.code_copy_path(brain_id, project_id)
        await self._in_repo_thread(
            project_id, self.manager.refresh_code_copy, project_id, copy, commit, deadline=deadline, lock_deadline=deadline,
        )
        return copy

    # The changes under review, as files for a Brain that cannot run git (AGY). One directory per Brain, emptied before
    # every turn.

    def review_files_path(self, brain_id: str) -> Path:
        return self.config.local_root.resolve() / "brain_review" / brain_id

    def clear_review_files(self, brain_id: str) -> bool:
        """Delete what the last turn was given; whether nothing of it is left."""
        return remove_tree(self.review_files_path(brain_id))

    async def write_review_file(self, project_id: str, target: Path, base: str, head: str, *, deadline: float) -> int:
        """Write one change, its commits and then its complete diff, to `target`; return the number of lines. The
        repository cache must hold both commits. Ends by itself at `deadline`: await it to the end. An incomplete file
        is deleted."""
        git = [
            "git", "--no-pager", "--git-dir", str(self.manager.repos_dir.resolve() / project_id / ".git"),
            "-c", "core.quotePath=false", "-c", "log.showSignature=false", "-c", "i18n.logOutputEncoding=UTF-8",
        ]
        # The user's git configuration must not shorten or reshape what is reviewed.
        log = ["log", "--no-color", "--no-decorate", "--no-patch", "--date=iso-strict",
               "--format=commit %H%nAuthor: %an%nDate: %ad%n%n%w(0,4,4)%B", f"{base}..{head}"]
        diff = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--unified=3", "--submodule=short",
                "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/", base, head]

        def write() -> int:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with target.open("wb") as out:
                    for title, args in ((f"Commits {base}..{head}", log), (f"Diff {base} {head}", diff)):
                        out.write(f"=== {title} ===\n".encode())
                        out.flush()
                        # Run in the review directory, so that no checkout's .gitattributes hides a file's text.
                        subprocess.run(
                            [*git, *args], cwd=target.parent, stdin=subprocess.DEVNULL, stdout=out,
                            stderr=subprocess.PIPE, timeout=max(0.0, deadline - time.monotonic()), check=True,
                        )
                        out.seek(0, os.SEEK_END)
                with target.open("rb") as written:
                    return sum(1 for _ in written)
            except BaseException:
                target.unlink(missing_ok=True)
                raise

        return await self._in_repo_thread(project_id, write, lock_deadline=deadline)

    @staticmethod
    def a_tracked_file(copy: Path) -> Path:
        """An ordinary file of a code copy to test reading with; its `.git` file when the commit has none."""
        listed = _git(copy, "ls-files", "--stage", "-z").stdout.split("\0")
        names = [entry.split("\t", 1)[1] for entry in listed if entry.startswith("100")]
        return copy / min(names, key=len, default=".git")

    def remove_code_copy(self, brain_id: str, project_id: str) -> bool:
        return remove_tree(self.code_copy_path(brain_id, project_id))

    def drop_code_copies(self, brain_id: str, keep: Iterable[str]) -> None:
        """Delete a Brain's copies of projects it no longer has."""
        root = self.code_copy_path(brain_id, "_").parent
        kept = set(keep)
        for entry in list(root.iterdir()) if root.is_dir() else []:
            if entry.name not in kept and not remove_tree(entry):
                print(f"[ma-worker] Could not delete the code copy {entry}", flush=True)

    @staticmethod
    def _unmerged_paths(path: Path) -> tuple[str, ...]:
        result = _git(path, "ls-files", "--unmerged", "-z")
        result.check_returncode()
        return tuple(dict.fromkeys(entry.split("\t", 1)[1] for entry in result.stdout.split("\0") if entry))

    @classmethod
    def _merge_previous_attempt(
        cls, path: Path, update: dict[str, str], git_env: dict[str, str],
    ) -> tuple[str, tuple[str, ...]]:
        branch, commit = update["from_branch"], update["from_commit"]
        if not branch.startswith("agent/") or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
            raise ValueError("Invalid branch or commit for merge continuation")
        remote_ref = f"refs/remotes/origin/{branch}"
        fetch = _git(path, "fetch", "--no-tags", "origin", f"refs/heads/{branch}:{remote_ref}", env=git_env)
        if fetch.returncode:
            raise RuntimeError(f"Could not fetch previous attempt branch {branch}: {fetch.stderr.strip()}")
        if _git(path, "merge-base", "--is-ancestor", commit, remote_ref).returncode:
            raise RuntimeError(f"Previous attempt commit {commit} is missing from {branch}")
        merge = _git(
            path, "-c", "rerere.enabled=false", "-c", f"user.name={AUTHOR}", "-c",
            "user.email=worker@multi-agent.local", "merge", "--no-ff", "--no-edit", "--no-commit", commit,
        )
        conflicts = cls._unmerged_paths(path)
        if merge.returncode and not conflicts:
            raise RuntimeError(f"Could not merge previous attempt {commit}: {(merge.stderr or merge.stdout).strip()}")
        return commit, conflicts

    @classmethod
    def merge_failure(
        cls, spec: dict[str, Any], worktree: PreparedWorktree, *, stage_resolved: bool = True,
    ) -> str | None:
        if worktree.merge_commit is None:
            return None
        path = worktree.path
        conflicts = cls._unmerged_paths(path)
        markers = _git(path, "grep", "--untracked", "-l", "-z", "-E", "-e", "^<<<<<<< |^>>>>>>> ", "--")
        if markers.returncode != 1:
            markers.check_returncode()
        marker_paths = markers.stdout.rstrip("\0").split("\0") if markers.stdout else []
        if stage_resolved and conflicts:
            marked = set(marker_paths)
            # A directory pathspec may stage unrelated files below it, even in literal mode.
            resolved = []
            for name in conflicts:
                target = path / name
                if name not in marked and (target.is_symlink() or not target.is_dir()):
                    resolved.append(name)
            if resolved:
                _git(path, "--literal-pathspecs", "add", "--", *resolved).check_returncode()
                print(f"[ma-worker] Staged resolved merge paths: {', '.join(map(repr, resolved))}", flush=True)
                return cls.merge_failure(spec, worktree, stage_resolved=False)
        if conflicts or marker_paths:
            details = []
            if conflicts:
                details.append(f"unmerged index entries in {', '.join(map(repr, conflicts[:20]))}")
            if marker_paths:
                details.append(f"conflict markers in {', '.join(map(repr, marker_paths[:20]))}")
            return "Merge resolution incomplete: " + "; ".join(details)
        pending = _git(path, "rev-parse", "--verify", "-q", "MERGE_HEAD").stdout.strip()
        base_present = _git(path, "merge-base", "--is-ancestor", spec["base_commit"], "HEAD").returncode == 0
        previous_present = (
            pending == worktree.merge_commit if pending
            else _git(path, "merge-base", "--is-ancestor", worktree.merge_commit, "HEAD").returncode == 0
        )
        if not (base_present and previous_present):
            return "Merge resolution incomplete: the worktree lost the merge with the pinned attempt or integration commit."
        return None

    def check_hygiene(self, claim: dict[str, Any], worktree: PreparedWorktree) -> HygieneResult:
        spec = claim["task_spec"]
        guardrails = claim.get("project_guardrails", {})
        ctx = spec.get("context_pack", {})
        ver_cfg = spec.get("verification", {})
        max_diff = int(ver_cfg.get("max_diff_lines_override", guardrails.get("max_diff_lines_per_task", 2000)))
        return self.manager.run_hygiene_checks(
            wt_path=worktree.path,
            base_commit=spec["base_commit"],
            allowed_paths=ctx.get("allowed_paths"),
            forbidden_paths=ctx.get("forbidden_paths"),
            max_diff_lines=max_diff,
            scope_paths=spec.get("scope", {}).get("paths"),
            require_clean_git_diff=must_stay_clean(spec),
        )

    def _moved_remote(self, worktree: PreparedWorktree) -> str | None:
        """Where to push when the Broker has another address than when the worktree was prepared; else None."""
        prepared_at, path = worktree.remote
        return f"{self.config.broker_url}{path}" if path and prepared_at != self.config.broker_url else None

    async def publish(
        self,
        spec: dict[str, Any],
        worktree: PreparedWorktree,
        hygiene: HygieneResult,
        exec_failed_status: str | None,
        before_push: Callable[[], Awaitable[None]],
        *,
        executor_stopped: bool = True,
    ) -> tuple[str, bool]:
        """Commit and push the attempt's worktree when its gates allow; return (head commit, pushed).

        A timed-out attempt is pushed as unfinished work (B57) so the next attempt, on any node, starts from it.
        Only once its executor's process tree is confirmed gone (`executor_stopped`): a process still running
        could write to the worktree during `git add`. The status stays TIMED_OUT, so it is never accepted.
        """
        timed_out = exec_failed_status == "TIMED_OUT"
        if (
            spec["sandbox_mode"] == "workspace-write"
            and hygiene.secret_scan_passed
            and hygiene.path_policy_passed
            and not hygiene.oversized_files
            and exec_failed_status not in ("CANCELLED", "FAILED_ENVIRONMENT")
            and (executor_stopped or not timed_out)
        ):
            await before_push()
            failure = self.merge_failure(spec, worktree)
            if failure:
                raise UnresolvedMergeError(failure)
            # B130: a push over a slow link takes minutes. It runs in a thread, like preparation (B74), so the
            # event loop keeps sending the lease heartbeats meanwhile.
            return await self._in_repo_thread(
                spec["project_id"],
                self.manager.commit_and_push,
                wt_path=worktree.path,
                branch=worktree.branch,
                task_id=spec["task_id"],
                agent_id=spec["target_agent"],
                title=spec["title"],
                git_env=self.auth_env(),
                incomplete_reason="timed out" if timed_out else None,
                remote_url=self._moved_remote(worktree),
            )
        return spec["base_commit"], False

    async def prepare_merge_check(self, project_id: str, payload: dict[str, Any]) -> Path:
        return await self._in_repo_thread(
            project_id,
            self.manager.prepare_detached_worktree,
            project_id=project_id,
            remote_url=f"{self.config.broker_url}/git/{project_id}.git",
            name=f"{project_id[:8]}-mc-{str(payload['check_id'])[-10:]}",
            branch=str(payload["branch"]),
            commit=str(payload["commit"]),
            git_env=self.auth_env(),
        )

    @staticmethod
    def init_smoke_repo(path: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "init", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)

    def claim_path(self, claim: dict[str, Any]) -> Path | None:
        spec = claim.get("task_spec") or {}
        project_id, task_id = spec.get("project_id"), spec.get("task_id")
        attempt_no = claim.get("attempt_no")
        if not (project_id and task_id and isinstance(attempt_no, int)):
            return None
        return self.manager.short_worktree_path(str(project_id), str(task_id), attempt_no)

    def cleanup_worktree(self, project_id: str, path: Path) -> None:
        self.manager.cleanup_worktree(project_id, path)

    def cleanup_registered_worktrees(self, paths: Iterable[str]) -> None:
        for stale_path in paths:
            path = Path(stale_path).resolve()  # `..` must not lead out
            if path.exists() and path.is_relative_to(self.config.worktrees_dir.resolve()):
                self.cleanup_worktree("_cleanup", path)

    def cleanup_task_worktrees(self, project_id: str, task_id: str) -> int:
        return self.manager.cleanup_task_worktrees(project_id, task_id)

    def cleanup_after_report(
        self, project_id: str, task_id: str, attempt_no: int, path: Path, *, succeeded: bool, keep: Iterable[Path],
    ) -> None:
        if succeeded:
            self.cleanup_worktree(project_id, path)
        # Earlier attempts' reports and branches are on the Broker (F09). Preserve any that are still exiting (F03).
        try:
            self.manager.cleanup_task_worktrees(project_id, task_id, below_attempt=attempt_no, keep=list(keep))
        except Exception as exc:
            print(f"[ma-worker] Cleanup of earlier attempts of {task_id} failed: {exc}", flush=True)

    def prune_stale_worktrees(self, keep: Iterable[Path], *, max_age_sec: float | None = None) -> list[str]:
        if max_age_sec is None:
            max_age_sec = worktree_retention_sec()
        return self.manager.prune_stale_worktrees(max_age_sec=max_age_sec, keep=keep)

    @staticmethod
    def git_report(
        base_commit: str, branch: str, head_commit: str, pushed: bool, hygiene: HygieneResult,
    ) -> dict[str, Any]:
        return {
            "base_commit": base_commit,
            "branch": branch,
            "head_commit": head_commit,
            "pushed": pushed,
            "changed_files": [
                {
                    "path": c.path,
                    **({"previous_path": c.previous_path} if c.previous_path is not None else {}),
                    "change_type": c.change_type,
                    "additions": c.additions,
                    "deletions": c.deletions,
                }
                for c in hygiene.changed_files
            ],
            "diff_stats": {
                "files_changed": len(hygiene.changed_files),
                "total_additions": hygiene.total_additions,
                "total_deletions": hygiene.total_deletions,
            },
        }

    @staticmethod
    def scope_check(declared: list[str], hygiene: HygieneResult) -> dict[str, list[str]]:
        outside: dict[str, None] = {}
        for change in hygiene.changed_files:
            for path in (change.previous_path, change.path):
                if path is not None and not any(scope_matches(path, pattern) for pattern in declared):
                    outside[path] = None
                    if len(outside) == 20:
                        return {"declared": declared, "outside": list(outside)}
        return {"declared": declared, "outside": list(outside)}

    @staticmethod
    def hygiene_report(hygiene: HygieneResult) -> dict[str, Any]:
        return {
            "path_policy_passed": hygiene.path_policy_passed,
            "path_violations": hygiene.path_violations,
            "secret_scan_passed": hygiene.secret_scan_passed,
            "secret_findings_count": hygiene.secret_findings_count,
            "diff_size_passed": hygiene.diff_size_passed,
            "findings": hygiene.findings[:MAX_HYGIENE_FINDINGS],
        }
