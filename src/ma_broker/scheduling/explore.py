"""F69 explorations: try alternatives in parallel on their own branches, compare them, carry the chosen one forward.

An explore task (`explore: true`) runs and is verified like any task (invariant 2 unchanged), but accepting it never
merges: it records "accepted as an exploration" and keeps the pushed branch. Explorations skip the scope-overlap
queue (they never merge, so they cannot conflict on the integration branch) and their branches stay until the
operator deletes them (`delete_exploration_branch`, an operator route; the Brain has no tool for it) or the project
has been archived for the usual week. A later task continues one with `base_from_task: <exploration id>`: it starts
from that exploration's accepted head and merges into the integration branch like any task.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from ma_core.messages import tr
from ma_git.task_branches import delete_task_branch

from ma_broker.scheduling.common import TERMINAL_TASK_STATUSES, PolicyViolationError, StateConflictError

logger = logging.getLogger(__name__)

EXPLORE_TASK_TYPES = ("IMPLEMENT", "REFACTOR", "BUGFIX", "TEST")


class InvalidExplorationReferenceError(PolicyViolationError):
    """Raised when `base_from_task` names a task that cannot be continued from."""


def is_explore(spec: dict[str, Any] | None) -> bool:
    return bool((spec or {}).get("explore"))


def _accepted_head_in_tx(conn, project_id: str, task_id: str) -> tuple[str, str] | None:
    """(branch, head commit) of the task's latest submitted attempt, or None without one."""
    row = conn.execute(
        "SELECT json_extract(report_json, '$.git.branch') AS branch, "
        "json_extract(report_json, '$.git.head_commit') AS head FROM attempts "
        "WHERE project_id = ? AND task_id = ? AND report_json IS NOT NULL ORDER BY attempt_no DESC LIMIT 1",
        (project_id, task_id),
    ).fetchone()
    return (row["branch"], row["head"]) if row and row["head"] else None


def check_explore_spec_in_tx(conn, project_id: str, spec: dict[str, Any], *, new: bool) -> str | None:
    """Validate `explore` and `base_from_task`; return the commit a `base_from_task` task starts from.

    `new` is False for an idempotent replay of a stored task: its exploration's branch may since have been deleted,
    and the replay must still succeed (invariant 5), so only the stored start is returned then.
    """
    task_id = spec["task_id"]
    if is_explore(spec) and (
        spec["task_type"] not in EXPLORE_TASK_TYPES or spec["sandbox_mode"] != "workspace-write"
    ):
        raise PolicyViolationError(tr(
            "explore.wrong_type", task_id=task_id, task_type=spec["task_type"], sandbox=spec["sandbox_mode"],
        ))
    base_id = spec.get("base_from_task")
    if not base_id:
        return None
    for field in ("review_of", "base_commit"):
        if spec.get(field):
            raise PolicyViolationError(tr("explore.base_conflict", task_id=task_id, field=field))
    if not new:
        row = conn.execute("SELECT base_commit FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return row["base_commit"] if row else None
    base = conn.execute(
        "SELECT status, spec_json FROM tasks WHERE task_id = ? AND project_id = ?", (base_id, project_id),
    ).fetchone()
    if base is None:
        raise InvalidExplorationReferenceError(tr("explore.base_missing", base=base_id, project_id=project_id))
    if not is_explore(json.loads(base["spec_json"])):
        raise InvalidExplorationReferenceError(tr("explore.base_not_explore", base=base_id))
    if base["status"] != "ACCEPTED":
        raise InvalidExplorationReferenceError(tr("explore.base_not_accepted", base=base_id, status=base["status"]))
    head = _accepted_head_in_tx(conn, project_id, base_id)
    deleted = head is not None and conn.execute(
        "SELECT 1 FROM leases WHERE task_id = ? AND worktree_branch = ? AND branch_deleted_at IS NOT NULL",
        (base_id, head[0]),
    ).fetchone()
    if head is None or deleted:
        raise InvalidExplorationReferenceError(tr("explore.base_branch_deleted", base=base_id))
    return head[1]


def with_carried_changes(conn, project_id: str, spec: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """The report with the changes of the explorations it continues added to its changed files and diff stats.

    A `base_from_task` task's own report starts at the exploration's head, yet accepting it merges both, so the checks
    on what merges (auto-merge, autonomy escalation, cross review) must see both. Returned unchanged for other tasks,
    and once a conflict redo reports against the integration branch (its diff then already holds everything).
    """
    git = report["git"]
    files, stats = list(git["changed_files"]), dict(git["diff_stats"])
    base, base_id, seen = git["base_commit"], spec.get("base_from_task"), set()
    while base_id and base_id not in seen:
        seen.add(base_id)
        row = conn.execute(
            "SELECT a.report_json, t.spec_json FROM attempts a JOIN tasks t ON t.task_id = a.task_id "
            "WHERE a.project_id = ? AND a.task_id = ? AND a.report_json IS NOT NULL ORDER BY a.attempt_no DESC LIMIT 1",
            (project_id, base_id),
        ).fetchone()
        carried = json.loads(row["report_json"])["git"] if row else None
        if carried is None or carried["head_commit"] != base:
            break
        files += carried["changed_files"]
        for key in stats:
            stats[key] += carried["diff_stats"][key]
        base, base_id = carried["base_commit"], json.loads(row["spec_json"]).get("base_from_task")
    return {**report, "git": {**git, "changed_files": files, "diff_stats": stats}} if seen else report


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ExplorationMixin:
    def delete_exploration_branch(self, *, project_id: str, task_id: str) -> dict[str, Any]:
        """Operator only: delete an ended exploration's branches (every attempt's) from the bare repository.

        Each deletion is recorded on its lease before Git runs, like the sweep; a branch Git refuses or fails to
        delete is unmarked again. Repeating the call deletes nothing more.
        """
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = conn.execute(
                "SELECT t.*, p.config_json FROM tasks t JOIN projects p ON p.project_id = t.project_id "
                "WHERE t.task_id = ? AND t.project_id = ?",
                (task_id, project_id),
            ).fetchone()
            if task is None:
                raise LookupError(f"Task '{task_id}' not found in project '{project_id}'")
            if not is_explore(self.storage.loads(task["spec_json"])):
                raise StateConflictError(tr("explore.delete_not_explore", task_id=task_id))
            if task["status"] not in TERMINAL_TASK_STATUSES:
                raise StateConflictError(tr("explore.delete_open", task_id=task_id, status=task["status"]))
            terminal = ", ".join("?" for _ in TERMINAL_TASK_STATUSES)
            user = conn.execute(
                f"SELECT task_id FROM tasks WHERE project_id = ? AND status NOT IN ({terminal}) "
                "AND json_extract(spec_json, '$.base_from_task') = ? LIMIT 1",
                (project_id, *TERMINAL_TASK_STATUSES, task_id),
            ).fetchone()
            if user:
                raise StateConflictError(tr("explore.delete_in_use", task_id=task_id, other=user["task_id"]))
            branches = [
                row["worktree_branch"] for row in conn.execute(
                    "SELECT DISTINCT worktree_branch FROM leases WHERE task_id = ? AND worktree_branch IS NOT NULL "
                    "AND branch_deleted_at IS NULL ORDER BY worktree_branch",
                    (task_id,),
                )
            ]
            if branches:
                conn.execute(
                    "UPDATE leases SET branch_deleted_at = ? WHERE task_id = ? AND worktree_branch IS NOT NULL "
                    "AND branch_deleted_at IS NULL",
                    (_iso(time.time()), task_id),
                )
            git_cfg = (self.storage.loads(task["config_json"], {}) or {}).get("git") or {}
        integration = git_cfg.get("integration_branch", "agent/integration").removeprefix("refs/heads/")
        protected = git_cfg.get("protected_branches", ["main", "master"])
        bare = self.config.bare_repos_dir / f"{project_id}.git"
        outcomes: dict[str, str] = {}
        for branch in branches:
            outcome = delete_task_branch(bare, branch, integration_branch=integration, protected_branches=protected)
            outcomes[branch] = outcome
            if outcome in ("refused", "failed"):
                logger.warning("Exploration branch %s of %s was not deleted (%s)", branch, task_id, outcome)
        kept = [branch for branch, outcome in outcomes.items() if outcome in ("refused", "failed")]
        with self.storage.transaction() as conn:
            for branch in kept:
                conn.execute(
                    "UPDATE leases SET branch_deleted_at = NULL WHERE task_id = ? AND worktree_branch = ?",
                    (task_id, branch),
                )
            if branches:
                events.append(self._emit_event(
                    conn=conn, event_type="task.exploration_branch_deleted", severity="INFO", project_id=project_id,
                    run_id=task["run_id"], task_id=task_id, actor_kind="human", actor_id="operator",
                    summary=f"Exploration branch of '{task_id}' deleted",
                    payload={"branches": [b for b in branches if b not in kept], "kept": kept},
                ))
        if events:
            self._broadcast_events(events, project_id)
        return {
            "task_id": task_id,
            "deleted": [b for b, o in outcomes.items() if o in ("deleted", "missing")],
            "failed": kept,
        }
