"""F59: prepare a project's own environment before an executor or the Harness works on it.

A project imported from an existing repository needs its own dependencies: the Worker's virtual environment has
BrainSwat's, not the project's. The project's `prepare_commands` (for example `uv sync --locked` or `npm ci`) run in
the task worktree before the executor starts and before merge-check verification. Their cache lives outside the
worktree, one per project under `<local_root>/cache/<project_id>` (`BSWAT_PROJECT_CACHE`), and uv puts the project's
virtual environment there (`UV_PROJECT_ENVIRONMENT`, always this project's own: a Worker-wide value would mix every
project into one environment). Once that environment exists, `python` in verification commands means its interpreter,
and the executor sees the same variables. Projects without prepare commands keep the Worker's environment exactly.

The environment is shared by the project's tasks on this Worker, so prepare runs are serialised per project: an
asyncio lock within the Worker process and an OS file lock (released by the OS if the process dies) across processes.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ma_git.worktree_manager import _git

CACHE_ENV = "BSWAT_PROJECT_CACHE"
UV_ENV = "UV_PROJECT_ENVIRONMENT"
DEFAULT_TIMEOUT_SEC = 600
LOCK_NAME = ".prepare.lock"
LOCK_POLL_SEC = 0.5
CHANGED_PATHS_SHOWN = 8
CLEAN_CHECK_NAME = "prepare: worktree unchanged"


def _safe_component(project_id: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in project_id).strip(".")
    return safe or "_"


@dataclass(frozen=True)
class ProjectEnv:
    """Where a project's prepared environment lives on this Worker."""

    cache_dir: Path

    @property
    def venv_dir(self) -> Path:
        return self.cache_dir / "venv"

    def python(self) -> str | None:
        """The project's interpreter once a prepare command has created the environment, else None."""
        candidate = (
            self.venv_dir / "Scripts" / "python.exe" if os.name == "nt" else self.venv_dir / "bin" / "python"
        )
        return str(candidate) if candidate.is_file() else None

    def env(self) -> dict[str, str]:
        """Variables added for prepare commands, the Harness and the executor."""
        return {CACHE_ENV: str(self.cache_dir), UV_ENV: str(self.venv_dir)}


def project_env(local_root: Path, project_id: str) -> ProjectEnv:
    cache_dir = local_root / "cache" / _safe_component(project_id)
    cache_dir.mkdir(parents=True, exist_ok=True)
    return ProjectEnv(cache_dir)


def prepare_commands(source: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The prepare commands a claim or merge-check payload carries, as required Harness commands."""
    commands = (source or {}).get("project_prepare_commands") or []
    return [
        {"timeout_sec": DEFAULT_TIMEOUT_SEC, **command, "required": True}
        for command in commands if isinstance(command, dict) and command.get("cmd")
    ]


@dataclass
class ProjectSetup:
    """A task's project environment: its commands, and whether they still have to pass before verification."""

    env: ProjectEnv
    commands: list[dict[str, Any]]
    pending: bool = True


@dataclass
class PrepareOutcome:
    passed: bool
    results: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""


class _HostLock:
    """An exclusive lock on a file in the project's cache, held through an open descriptor."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: int | None = None

    def try_acquire(self) -> bool:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None


def worktree_status(path: Path) -> set[str]:
    """`<status> <path>` for every changed or untracked, not ignored, path in the worktree."""
    result = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
    result.check_returncode()
    output = result.stdout
    found: set[str] = set()
    skip_next = False
    for entry in output.split("\0"):
        if skip_next:
            skip_next = False  # The source path of a rename or copy.
            continue
        if len(entry) < 4:
            continue
        found.add(f"{entry[:2]} {entry[3:]}")
        skip_next = entry[0] in "RC"
    return found


def describe_failure(results: list[dict[str, Any]]) -> str:
    """One line for a summary: which prepare command failed, how, and the end of its output."""
    failed = next((r for r in results if not r.get("passed")), None)
    if failed is None:
        return "Project prepare failed"
    tail = " | ".join(line.strip() for line in str(failed.get("output_tail") or "").strip().splitlines()[-5:])
    if failed.get("name") == CLEAN_CHECK_NAME:
        return tail[:1500]
    return f"Project prepare command '{failed.get('name')}' failed (exit {failed.get('exit_code')}): {tail}"[:1500]


def _changed_worktree_result(changed: list[str]) -> dict[str, Any]:
    shown = ", ".join(entry[3:] for entry in changed[:CHANGED_PATHS_SHOWN])  # Entries are `XY path`.
    more = f" and {len(changed) - CHANGED_PATHS_SHOWN} more" if len(changed) > CHANGED_PATHS_SHOWN else ""
    message = (
        f"Project prepare commands changed the worktree: {shown}{more}. They would be committed as task changes. "
        f"Ignore generated paths in .gitignore, keep caches under ${CACHE_ENV}, and use lock-respecting commands "
        "(for example `uv sync --locked`, `npm ci`)."
    )
    return {
        "name": CLEAN_CHECK_NAME, "cmd": "git status --porcelain", "required": True, "passed": False,
        "exit_code": 1, "duration_ms": 0, "output_tail": message,
    }


async def run_prepare(
    harness: Any,
    env: ProjectEnv,
    lock: asyncio.Lock,
    *,
    project_id: str,
    task_id: str,
    attempt_no: int,
    worktree_path: Path,
    commands: list[dict[str, Any]],
) -> PrepareOutcome:
    """Run the prepare commands one by one in the worktree; stop at the first failure.

    Each command resolves `python` afresh, so a command after `uv sync` already uses the project's environment.
    Afterwards the worktree must show no new changes: whatever prepare leaves there would be committed with the task.
    """
    async with lock:
        host_lock = _HostLock(env.cache_dir / LOCK_NAME)
        while not host_lock.try_acquire():
            await asyncio.sleep(LOCK_POLL_SEC)
        try:
            before = await asyncio.to_thread(worktree_status, worktree_path)
            results: list[dict[str, Any]] = []
            for command in commands:
                outcome = await harness.run_checks(
                    project_id=project_id, task_id=f"{task_id}.prepare", attempt_no=attempt_no,
                    worktree_path=worktree_path, commands=[command], extra_env=env.env(),
                    interpreter=env.python(),
                )
                results.extend(outcome.results)
                if not outcome.all_required_passed:
                    return PrepareOutcome(False, results, describe_failure(results))
            changed = sorted(await asyncio.to_thread(worktree_status, worktree_path) - before)
            if changed:
                results.append(_changed_worktree_result(changed))
                return PrepareOutcome(False, results, describe_failure(results))
            return PrepareOutcome(True, results)
        finally:
            host_lock.release()
