"""B107 ③: delete finished task branches from a project's bare repository once nothing needs them.

The rules, decided by the operator on 2026-12-12:

- A merged task's branches go once the merge is final and what they showed can still be read on the integration
  branch: the task is ACCEPTED, no merge check is open for it, the Brain has reviewed an auto-merge, and no open
  review task points at it. Each branch must be reachable from the integration branch, or the task's own merge commit
  (recorded at acceptance, or found by the task named in it) must be, as after a squash merge. Branches of the
  task's earlier attempts go with it. Read-only tasks merge nothing and go under the same conditions.
- A task that failed, was cancelled or was dropped keeps its branches for 7 days after it ended; retrying it reopens
  the task and restarts that clock.
- Nothing in a run paused by its circuit breaker is touched (docs/04 §3.3 keeps the failure scene until it resumes).
- F69: an accepted exploration keeps its branches until the operator deletes them (`delete_exploration_branch`), or
  until its project has been archived for 7 days; and any branch a running `base_from_task` task continues stays.

Only branches recorded for a task's attempts (`leases.worktree_branch`) are considered, and `ma_git.task_branches`
deletes only `agent/*` names other than the integration and protected branches (invariant 3). Each deletion is
recorded on its leases (`branch_deleted_at`) before Git runs, so a retry that races the sweep starts from the base
instead of a branch about to vanish; if the Broker stops between the two, that branch simply stays. Git runs outside
the SQLite write lock, at most once per sweep interval. `preview_task_branch_cleanup` runs the same decisions without
changing anything and counts why each kept branch is kept.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ma_broker.scheduling.common import TERMINAL_TASK_STATUSES
from ma_git.task_branches import (
    branch_head, deletable_task_branch, delete_task_branch, reachable_from, task_merge_commits,
)

logger = logging.getLogger(__name__)

FINISHED_BRANCH_KEEP_SEC = 7 * 86400
BRANCH_SWEEP_INTERVAL_SEC = 600
READ_ONLY_TASK_TYPES = ("REVIEW", "VERIFY", "RESEARCH")
ENDED_TASK_STATUSES = tuple(status for status in TERMINAL_TASK_STATUSES if status != "ACCEPTED")
OPEN_MERGE_CHECK_STATUSES = ("PENDING", "QUEUED", "RUNNING")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_only_spec(spec: dict[str, Any]) -> bool:
    return spec.get("sandbox_mode") == "read-only" or spec.get("task_type") in READ_ONLY_TASK_TYPES


def _hold_reason(row: dict[str, Any], cutoff: str) -> str | None:
    """Why the database says this branch must stay, or None when only the Git checks remain."""
    if row["leased"]:
        return "running"
    if row["paused"]:
        return "run_paused"
    if row["continued"]:
        return "continued"
    if row["status"] == "ACCEPTED" and row["explore"] and not (row["archived_at"] and row["archived_at"] <= cutoff):
        return "exploration"
    if row["status"] in ENDED_TASK_STATUSES:
        return None if row["updated_at"] <= cutoff else "recently_ended"
    if row["status"] != "ACCEPTED":
        return "task_open"
    if row["checking"]:
        return "merge_check_open"
    if row["unreviewed"]:
        return "awaiting_brain_review"
    if row["reviewing"]:
        return "review_open"
    return None


class BranchCleanupMixin:
    _last_branch_sweep: float = 0.0

    def reap_task_branches(self, *, now_ts: float | None = None, force: bool = False) -> dict[str, int]:
        """Delete the task branches the rules above allow; returns the number deleted per project."""
        now = time.time() if now_ts is None else now_ts
        if not force and now - self._last_branch_sweep < BRANCH_SWEEP_INTERVAL_SEC:
            return {}
        self._last_branch_sweep = now
        deleted: dict[str, int] = {}
        for project_id, outcomes in self._sweep_all_projects(now, dry_run=False).items():
            if outcomes["deleted"]:
                deleted[project_id] = outcomes["deleted"]
                logger.info("Deleted %d finished task branch(es) in project %s", outcomes["deleted"], project_id)
        return deleted

    def preview_task_branch_cleanup(self, *, now_ts: float | None = None) -> dict[str, dict[str, int]]:
        """What a sweep would do now, per project: `would_delete` plus a count per reason a branch is kept."""
        now = time.time() if now_ts is None else now_ts
        return {pid: dict(outcomes) for pid, outcomes in self._sweep_all_projects(now, dry_run=True).items()}

    def _sweep_all_projects(self, now: float, *, dry_run: bool) -> dict[str, Counter]:
        results: dict[str, Counter] = {}
        for project in self.storage.query_all("SELECT project_id, config_json FROM projects ORDER BY project_id"):
            try:
                results[project["project_id"]] = self._sweep_project_branches(
                    project["project_id"], project["config_json"], now, dry_run=dry_run,
                )
            except Exception:  # one broken repository must not stop the others or the reaper loop
                logger.exception("Task branch cleanup failed for project %s", project["project_id"])
        return results

    def _branch_rows(self, project_id: str) -> list[dict[str, Any]]:
        terminal = ", ".join("?" for _ in TERMINAL_TASK_STATUSES)
        open_checks = ", ".join("?" for _ in OPEN_MERGE_CHECK_STATUSES)
        return self.storage.query_all(
            f"""
            WITH open_tasks AS (  -- once for the project, not once for each of its branches
                SELECT json_extract(spec_json, '$.base_from_task') AS continues,
                       json_extract(spec_json, '$.review_of.task_id') AS reviews
                FROM tasks WHERE project_id = ? AND status NOT IN ({terminal})
            )
            SELECT l.worktree_branch, t.task_id, t.status, t.updated_at, t.merge_commit, t.spec_json,
                   COALESCE(json_extract(t.spec_json, '$.explore'), 0) AS explore,
                   (SELECT p.archived_at FROM projects p WHERE p.project_id = t.project_id) AS archived_at,
                   t.task_id IN (SELECT continues FROM open_tasks WHERE continues IS NOT NULL) AS continued,
                   EXISTS (SELECT 1 FROM leases a WHERE a.task_id = t.task_id AND a.status = 'ACTIVE') AS leased,
                   EXISTS (
                     SELECT 1 FROM runs u WHERE u.run_id = t.run_id AND u.status = 'PAUSED_CIRCUIT_OPEN'
                   ) AS paused,
                   EXISTS (
                     SELECT 1 FROM merge_checks m WHERE m.task_id = t.task_id AND m.status IN ({open_checks})
                   ) AS checking,
                   COALESCE((
                     SELECT json_extract(e.event_json, '$.payload.auto_merged_unreviewed') FROM events e
                     WHERE e.task_id = t.task_id AND e.event_type = 'task.accepted' ORDER BY e.seq DESC LIMIT 1
                   ), 0) AS unreviewed,
                   t.task_id IN (SELECT reviews FROM open_tasks WHERE reviews IS NOT NULL) AS reviewing
            FROM leases l JOIN tasks t ON t.task_id = l.task_id
            WHERE t.project_id = ? AND l.worktree_branch IS NOT NULL AND l.branch_deleted_at IS NULL
            GROUP BY t.task_id, l.worktree_branch
            ORDER BY t.task_id, l.worktree_branch
            """,
            (project_id, *TERMINAL_TASK_STATUSES, *OPEN_MERGE_CHECK_STATUSES, project_id),
        )

    def _sweep_project_branches(self, project_id: str, config_json: str, now: float, *, dry_run: bool) -> Counter:
        outcomes: Counter = Counter()
        bare = self.config.bare_repos_dir / f"{project_id}.git"
        if not bare.is_dir():
            return outcomes
        git_cfg = (self.storage.loads(config_json, {}) or {}).get("git") or {}
        integration = git_cfg.get("integration_branch", "agent/integration").removeprefix("refs/heads/")
        protected = git_cfg.get("protected_branches", ["main", "master"])
        cutoff = _iso(now - FINISHED_BRANCH_KEEP_SEC)
        candidates = []
        for row in self._branch_rows(project_id):
            reason = _hold_reason(row, cutoff)
            if reason is None and not deletable_task_branch(
                row["worktree_branch"], integration_branch=integration, protected_branches=protected,
            ):
                reason = "not_task_branch"
            if reason:
                outcomes[reason] += 1
            else:
                # An exploration merges nothing, so there is nothing to find on the integration branch.
                row["writes"] = (
                    row["status"] == "ACCEPTED" and not row["explore"]
                    and not read_only_spec(self.storage.loads(row["spec_json"], {}))
                )
                candidates.append(row)
        if not candidates:
            return outcomes
        merge_commits = self._task_merge_commits(
            bare, integration, {r["task_id"]: r["merge_commit"] for r in candidates if r["writes"]}, dry_run=dry_run,
        )
        landed: dict[str, bool] = {}
        for row in candidates:
            task_id, branch = row["task_id"], row["worktree_branch"]
            head = branch_head(bare, branch)
            if head is None:
                # Never pushed (or removed by hand): nothing to delete, and not marked, so a retry still reuses the
                # Worker's local worktree as before.
                outcomes["not_in_repo"] += 1
                continue
            if row["writes"] and not self._content_landed(bare, integration, (head, merge_commits.get(task_id)), landed):
                outcomes["not_on_integration"] += 1
                continue
            if dry_run:
                outcomes["would_delete"] += 1
                continue
            if not self._mark_branch_deleted(task_id, branch, row["status"], row["updated_at"]):
                outcomes["task_changed"] += 1  # e.g. a retry since the rows were read
                continue
            outcome = delete_task_branch(bare, branch, integration_branch=integration, protected_branches=protected)
            outcomes[outcome] += 1
            if outcome in ("refused", "failed"):
                with self.storage.transaction() as conn:
                    conn.execute(
                        "UPDATE leases SET branch_deleted_at = NULL WHERE task_id = ? AND worktree_branch = ?",
                        (task_id, branch),
                    )
                logger.warning("Task branch %s of %s was not deleted (%s)", branch, task_id, outcome)
        return outcomes

    def _task_merge_commits(
        self, bare: Path, integration: str, recorded: dict[str, str | None], *, dry_run: bool,
    ) -> dict[str, str]:
        """Each writing task's own merge commit; tasks merged before it was recorded are found by their subject."""
        commits = {task_id: commit for task_id, commit in recorded.items() if commit}
        # An undone task's commit is still in the history, but it is not what the task has there now (F85).
        missing = set(recorded) - set(commits) - {row["task_id"] for row in self.storage.query_all("SELECT task_id FROM task_undos")}
        found = task_merge_commits(bare, integration, missing) if missing else {}
        if found and not dry_run:
            with self.storage.transaction() as conn:
                for task_id, commit in found.items():
                    conn.execute(
                        "UPDATE tasks SET merge_commit = ? WHERE task_id = ? AND merge_commit IS NULL", (commit, task_id),
                    )
        return {**commits, **found}

    @staticmethod
    def _content_landed(bare: Path, integration: str, commits: tuple[str | None, ...], cache: dict[str, bool]) -> bool:
        """Whether the branch head or the task's merge commit is on the integration branch."""
        for commit in commits:
            if not commit:
                continue
            if commit not in cache:
                cache[commit] = reachable_from(bare, commit, integration)
            if cache[commit]:
                return True
        return False

    def _mark_branch_deleted(self, task_id: str, branch: str, status: str, updated_at: str) -> bool:
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT project_id, status, updated_at FROM tasks WHERE task_id = ?", (task_id,),
            ).fetchone()
            if not current or (current["status"], current["updated_at"]) != (status, updated_at):
                return False
            terminal = ", ".join("?" for _ in TERMINAL_TASK_STATUSES)
            # A review (or, F69, a task continuing this exploration) submitted since the rows were read starts from
            # this task's head: keep the branch for it.
            if conn.execute(
                f"SELECT 1 FROM tasks WHERE project_id = ? AND status NOT IN ({terminal}) "
                "AND (json_extract(spec_json, '$.review_of.task_id') = ? "
                "OR json_extract(spec_json, '$.base_from_task') = ?)",
                (current["project_id"], *TERMINAL_TASK_STATUSES, task_id, task_id),
            ).fetchone():
                return False
            conn.execute(
                "UPDATE leases SET branch_deleted_at = ? WHERE task_id = ? AND worktree_branch = ? "
                "AND branch_deleted_at IS NULL",
                (_iso(time.time()), task_id, branch),
            )
        return True
