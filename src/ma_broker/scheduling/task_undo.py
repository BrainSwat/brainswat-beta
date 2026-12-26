"""F85: undo an accepted task whose change is on the integration branch and has not been delivered yet.

An undo is a new commit on top of the integration branch that takes the task's merge commit out (`revert_commit`);
nothing is rewritten or forced (invariant 3), and the user's own branches are not touched. All of a project's code is in
that one branch, also when it comes from several places, so an undo is done for all of them or for none.

`undo_task` makes the commit on a staging branch. When the project has checks, a Worker runs them on that commit through
the `verify_merge` diagnostic every merge check uses, and only a pass lets the branch move (invariant 2); a branch that
moved meanwhile has the commit built again, a bounded number of times. A conflict with a later change, or checks that
fail, leave everything as it was: the operator may then do it without the checks (`unchecked`) or hand it to an agent
(`dispatch_undo_task`), whose task is checked and reviewed as any other and settles this undo when it is accepted.

An undone task is CANCELLED without a `merge_commit`, so whatever counts merged work leaves it out by itself, and its
branch is given up: the branch's commits are in the history of the integration branch, where a merge would take them for
known and leave them out. Doing the task again therefore starts from the present code (`undone_attempt`), and a branch
that carries undone commits all the same is refused at acceptance (`require_nothing_undone`).

"Delivered" means the change may have left BrainSwat's own branches: see `_delivered_to`. Only the operator undoes; no
MCP tool and no Brain route does.
"""

from __future__ import annotations

import subprocess
import time
import uuid
from collections.abc import Callable
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.messages import msg, text, tr
from ma_git.commit_text import commit_message, undo_message
from ma_git.integration_merger import advance_branch, delete_branch, revert_commit

from ma_broker.scheduling.baseline_sync import DIFF_LINES_MARGIN, SCOPE_PATHS_MAX, post_merge_commands
from ma_broker.scheduling.branch_cleanup import read_only_spec
from ma_broker.scheduling.common import TERMINAL_TASK_STATUSES, StateConflictError
from ma_broker.scheduling.explore import is_explore
from ma_broker.scheduling.merge_checks import (
    DEFAULT_COMMAND_TIMEOUT_SEC, DEFAULT_PREPARE_TIMEOUT_SEC, MERGE_CHECK_GRACE_SEC, MERGE_CHECK_MAX_REBUILDS,
    stage_branch_for,
)
from ma_broker.scheduling.run_checks import FAILED_DETAIL_CHARS, closing_check_commands

OPEN = ("VERIFYING", "READY")
HELPER_PREFIX = "undo-"  # of the ID of a task that takes a change out by hand
FILES_SHOWN = 20
LOOK_TIMEOUT_SEC = 15


def undo_commands(config: dict[str, Any]) -> list[dict[str, Any]]:
    """What the code without the change must pass: what a merge is checked with, and what is checked before delivery."""
    wanted = [*post_merge_commands(config), *(closing_check_commands(config) or config.get("default_verification_commands") or [])]
    return list({command["cmd"]: dict(command) for command in reversed(wanted)}.values())[::-1]


class TaskUndoMixin:
    # Set by the server: whether something is being delivered that only it knows of (a landing, a write-back, a push).
    delivery_running: Callable[[str], bool] | None = None

    # ---- what stands ---------------------------------------------------------------------------------------------

    def _standing_undos(self, project_id: str, task_id: str | None = None) -> list[dict[str, Any]]:
        """The undos that hold now, oldest first: done, and not put back."""
        return self.storage.query_all(
            "SELECT * FROM task_undos u WHERE project_id = ? AND action = 'UNDO' AND status = 'DONE'"
            + (" AND task_id = ?" if task_id else "")
            + " AND NOT EXISTS (SELECT 1 FROM task_undos r WHERE r.action = 'RESTORE' AND r.status = 'DONE'"
            '   AND r.project_id = u.project_id AND r.target_commit = u."commit") ORDER BY u.rowid',
            (project_id, task_id) if task_id else (project_id,),
        )

    def undone_attempt(self, task: Any) -> int:
        """The attempt whose merged work was taken out last; no attempt up to it can be gone on from. 0: none."""
        return max((undo["attempt_no"] for undo in self._standing_undos(task["project_id"], task["task_id"])), default=0)

    def undo_open(self, project_id: str) -> bool:
        """The project's code is about to change by itself: nothing may be delivered meanwhile."""
        return self.storage.query_one(
            "SELECT 1 FROM task_undos WHERE project_id = ? AND status IN ('VERIFYING', 'READY')", (project_id,),
        ) is not None

    def require_no_open_undo(self, project_id: str) -> None:
        if self.undo_open(project_id):
            raise StateConflictError(tr("undo.delivery_waits"))

    def require_nothing_undone(self, project_id: str, branch: str) -> None:
        """Refuse to merge a branch that holds a part of an undone task's own commits: git knows them from before the
        undo and would leave them out without a word. A branch that began at the merged result is fine, and so is one
        from before it."""
        for undo in self._standing_undos(project_id):
            merged = undo["target_commit"]
            shared = self._bare_git(project_id, "merge-base", branch, merged).stdout.strip()
            if shared and shared != merged and not self._is_ancestor(project_id, shared, f"{merged}^1"):
                raise StateConflictError(tr("undo.stale_branch"))

    def commit_after_undos(self, project_id: str, commit: str) -> str:
        """The commit a delivery of `commit` sends: when something in it was undone (or put back) since, the one that
        did it. That one also holds what was merged in between."""
        for undo in self.storage.query_all(
            "SELECT target_commit, \"commit\" FROM task_undos WHERE project_id = ? AND status = 'DONE' ORDER BY finished_at, rowid",
            (project_id,),
        ):
            if self._is_ancestor(project_id, undo["target_commit"], commit) and not self._is_ancestor(project_id, undo["commit"], commit):
                commit = undo["commit"]
        return commit

    def undo_that_made(self, project_id: str, commit: str) -> dict[str, Any] | None:
        return self.storage.query_one(
            "SELECT * FROM task_undos WHERE project_id = ? AND \"commit\" = ? AND status = 'DONE'", (project_id, commit),
        )

    def undone_tasks(self, project_id: str) -> dict[str, dict[str, Any]]:
        """The tasks whose change is out of the code now, the last undone first."""
        found: dict[str, dict[str, Any]] = {}
        for undo in reversed(self._standing_undos(project_id)):
            task = self.storage.query_one("SELECT task_id, title, status, archived_at FROM tasks WHERE task_id = ?", (undo["task_id"],))
            if task and task["status"] != "ACCEPTED":
                found[task["task_id"]] = task
        return found

    def undone_for_planner(self, project_id: str) -> list[dict[str, Any]]:
        """For the project snapshot: the latest tasks the operator took out and nobody does again."""
        return [
            {"task_id": task["task_id"], "title": task["title"]} for task in self.undone_tasks(project_id).values()
            if task["status"] == "CANCELLED" and not task["archived_at"]
        ][:5]

    def _undo_view(self, row: dict[str, Any]) -> dict[str, Any]:
        result = self.storage.loads(row["result_json"], {}) or {}
        helper = row["helper_task_id"] and self.storage.query_one(
            "SELECT status FROM tasks WHERE task_id = ?", (row["helper_task_id"],))
        return {
            "undo_id": row["undo_id"], "task_id": row["task_id"], "action": row["action"], "status": row["status"],
            "checked": bool(row["verified"]), "files": (result.get("files") or [])[:FILES_SHOWN],
            "failed_checks": result.get("failed_checks") or [],
            "reason": text(result["reason"]) if result.get("reason") else None,
            "helper": {"task_id": row["helper_task_id"], "status": helper["status"]} if helper else None,
            "at": row["finished_at"] or row["created_at"],
        }

    def undo_views(self, project_id: str) -> dict[str, dict[str, Any]]:
        """Per task what the page shows of its last undo: one under way, one that holds, or one that did not work out."""
        views: dict[str, dict[str, Any]] = {}
        for row in self.storage.query_all(
            "SELECT u.*, t.status AS task_status, t.merge_commit, t.attempt_no AS task_attempt FROM task_undos u"
            " JOIN tasks t ON t.task_id = u.task_id WHERE u.project_id = ? ORDER BY u.rowid", (project_id,),
        ):
            views.pop(row["task_id"], None)
            undone = row["task_status"] == "CANCELLED" and row["task_attempt"] == row["attempt_no"]
            if row["status"] == "DONE":
                current = undone and row["action"] == "UNDO"
            elif row["action"] == "UNDO":
                current = row["task_status"] == "ACCEPTED" and row["merge_commit"] == row["target_commit"]
            else:
                current = undone
            if current:
                views[row["task_id"]] = self._undo_view(row)
        return views

    # ---- whether it can be done ----------------------------------------------------------------------------------

    def _look(self, *args: str) -> str | None:
        """One look with git at somebody's repository; None when it cannot tell."""
        try:
            done = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  check=False, timeout=LOOK_TIMEOUT_SEC)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    def _delivered_to(self, project: dict[str, Any], commit: str) -> Any | None:
        """Where the user's side has the change already, in words; None when nowhere.

        - a landing, a write-back, a push to the address or a take-back to another computer that carried it;
        - a pull request that was opened with it, also when it is still open or was closed: whether somebody merged it
          is only known to its host, and its branch there holds the change either way;
        - of several places, any that the change touches and that got it, or may have got it before a crash;
        - any branch of the user's own that holds it: the Broker's copies of protected branches, and the repository on
          this machine. There `agent/integration` does not count: an export leaves it, it is BrainSwat's own, and the
          next one brings the undo along.
        """
        project_id = project["project_id"]
        for event in self.storage.query_all(
            "SELECT event_type, json_extract(event_json, '$.payload') AS payload FROM events WHERE project_id = ? AND ("
            " event_type IN ('run.pr_opened', 'project.upstream_pushed')"
            " OR (event_type = 'run.pr_failed' AND json_extract(event_json, '$.payload.pushed'))"
            " OR (event_type = 'integration.synced' AND json_extract(event_json, '$.payload.direction') IN ('land', 'write_back')))"
            " ORDER BY seq DESC LIMIT 20", (project_id,),  # what was sent earlier is in what was sent later
        ):
            payload = self.storage.loads(event["payload"], {}) or {}
            sent = payload.get("new_commit") or payload.get("commit")
            if sent and self._is_ancestor(project_id, commit, sent):
                if event["event_type"].startswith("run.pr_"):
                    return msg("undo.in_pull_request")
                if payload.get("direction") == "write_back":
                    return msg("undo.in_folder")
                return msg("undo.in_branch", branch=str(payload.get("branch") or ""))
        for row in self.storage.query_all(
            "SELECT payload_json FROM node_diagnostics WHERE kind = 'export_to_node' AND status IN ('PASSED', 'FAILED')"
            " AND json_extract(payload_json, '$.project_id') = ? ORDER BY rowid DESC LIMIT 5", (project_id,),
        ):  # a failed one too: its answer may have been lost after the files were written
            sent = (self.storage.loads(row["payload_json"], {}) or {}).get("commit")
            if sent and self._is_ancestor(project_id, commit, sent):
                return msg("undo.on_node")
        for item in self.source_items(project_id, include_removed=True):
            sent_to = self.storage.query_all(
                "SELECT d.integration_commit FROM project_delivery_items i JOIN project_deliveries d"
                " ON d.delivery_id = i.delivery_id WHERE i.source_id = ? AND (i.state IN ('PUSHED', 'DONE') OR EXISTS"
                " (SELECT 1 FROM json_each(d.result_json, '$.uncertain') WHERE value = i.source_id))", (item["source_id"],),
            )
            if any(self._is_ancestor(project_id, commit, row["integration_commit"]) for row in sent_to) and self._bare_git(
                project_id, "diff", "--quiet", "--no-renames", f"{commit}^1", commit, "--", f"{item['folder']}/",
            ).returncode == 1:
                return msg("undo.in_place", folder=item["folder"])
        contains = ("for-each-ref", "--contains", commit, "--format=%(refname:short)")
        own = [str(name).removeprefix("refs/heads/") for name in project["config"]["git"].get("protected_branches") or []]
        held = self._bare_git(project_id, *contains, "refs/heads").stdout.split()
        if there := next((name for name in own if name in held), None):
            return msg("undo.in_branch", branch=there)
        source = self.project_source(project_id) or {}
        repositories = [source["path"]] if source.get("kind") == "local_dir" and source.get("is_git") else [
            item["path"] for item in self.source_items(project_id) if item["kind"] == "git_dir"]
        for path in repositories:
            if self._look("-C", path, "cat-file", "-e", f"{commit}^{{commit}}") is None:
                continue  # it never got there
            branches = self._look("-C", path, *contains, "refs/heads", "refs/remotes")
            if branches is None:
                return msg("undo.cannot_tell")
            if there := next((
                name for name in branches.split() if not name.endswith("agent/integration") and f"agent/{project_id}/" not in name
            ), None):
                return msg("undo.in_branch", branch=there)
        return None

    def _delivery_busy(self, project_id: str) -> bool:
        return bool(
            (self.delivery_running and self.delivery_running(project_id))
            or self.delivery_in_flight(project_id) or self.open_delivery(project_id)
            or self.storage.query_one(
                "SELECT 1 FROM run_pull_requests WHERE project_id = ? AND status IN ('PENDING', 'PUBLISHING')", (project_id,))
            or self.storage.query_one(
                "SELECT 1 FROM node_diagnostics WHERE kind = 'export_to_node' AND status IN ('PENDING', 'RUNNING')"
                " AND json_extract(payload_json, '$.project_id') = ?", (project_id,))
        )

    def _undo_refusal(self, project: dict[str, Any], task: dict[str, Any], *, restore: bool, undo_id: str = "") -> Any | None:
        """Why the task cannot be undone (or put back) now, in words; None when it can. `undo_id`: asked again for that one."""
        project_id, task_id = project["project_id"], task["task_id"]
        if project.get("archived_at"):
            return msg("undo.archived")
        if other := self.storage.query_one(
            "SELECT task_id FROM task_undos WHERE project_id = ? AND status IN ('VERIFYING', 'READY') AND undo_id <> ?",
            (project_id, undo_id),
        ):
            return msg("undo.running" if other["task_id"] == task_id else "undo.other_open")
        if restore:
            standing = self._standing_undos(project_id, task_id)
            if task["status"] != "CANCELLED" or not standing or standing[-1]["attempt_no"] != task["attempt_no"]:
                return msg("undo.not_undone")
            if standing[-1]["helper_task_id"]:
                return msg("undo.by_agent")
            return msg("undo.delivering") if self._delivery_busy(project_id) else None
        spec = self.storage.loads(task["spec_json"], {}) or {}
        commit = task["merge_commit"]
        if is_explore(spec) or read_only_spec(spec) or (task["status"] == "ACCEPTED" and not commit):
            return msg("undo.merged_nothing")
        if task["status"] != "ACCEPTED":
            return msg("undo.not_accepted")
        if self.is_sync_conflict_task(spec):
            return msg("undo.brought_yours")  # taking it out would drop the user's own commits
        if self.storage.query_one("SELECT 1 FROM task_undos WHERE helper_task_id = ? AND status = 'DONE'", (task_id,)):
            return msg("undo.took_out")
        if self.storage.query_one(
            f"SELECT 1 FROM task_undos u JOIN tasks t ON t.task_id = u.helper_task_id WHERE u.task_id = ? AND u.status <> 'DONE'"
            f" AND t.status NOT IN ({', '.join('?' for _ in TERMINAL_TASK_STATUSES)})", (task_id, *TERMINAL_TASK_STATUSES),
        ):
            return msg("undo.with_agent")
        if not self._is_ancestor(project_id, commit, project["integration_commit"] or ""):
            return msg("undo.not_there")
        if where := self._delivered_to(project, commit):
            return where
        return msg("undo.delivering") if self._delivery_busy(project_id) else None

    def _dependents(self, task_id: str) -> list[dict[str, Any]]:
        """The tasks that build on this one, also through others, as far as they are done, under way or waiting."""
        return self.storage.query_all(
            """
            WITH RECURSIVE later(task_id) AS (
                SELECT task_id FROM task_deps WHERE depends_on_task_id = ?
                UNION SELECT d.task_id FROM task_deps d JOIN later l ON d.depends_on_task_id = l.task_id
            )
            SELECT t.task_id, t.title, t.status FROM tasks t JOIN later USING (task_id)
            WHERE t.status NOT IN ('CANCELLED', 'DROPPED') ORDER BY t.rowid
            """, (task_id,),
        )

    def undo_plan(self, project_id: str, task_id: str) -> dict[str, Any]:
        """Whether the task can be undone, or put back, and what to know before. Runs git: call it off the event loop."""
        project, task = self._undo_subject(project_id, task_id)
        restore = task["status"] == "CANCELLED" and bool(self._standing_undos(project_id, task_id))
        refused = self._undo_refusal(project, task, restore=restore)
        return {
            "task_id": task_id, "action": "RESTORE" if restore else "UNDO", "available": refused is None,
            "reason": text(refused) if refused else None, "checks": bool(undo_commands(project["config"])),
            "dependents": self._dependents(task_id), "last": self.undo_views(project_id).get(task_id),
        }

    def _undo_subject(self, project_id: str, task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        project = self.get_project(project_id)
        task = self.storage.query_one("SELECT * FROM tasks WHERE task_id = ? AND project_id = ?", (task_id, project_id))
        if not project or not task:
            raise LookupError(f"Task '{task_id}' not found in project '{project_id}'")
        return project, task

    # ---- doing it ------------------------------------------------------------------------------------------------

    def undo_task(self, project_id: str, task_id: str, *, restore: bool = False, unchecked: bool = False) -> dict[str, Any]:
        """Take the task's change out, or put it back (`restore`). Pressed twice it is done once. `unchecked`: the
        operator does it without the project's checks. Returns the undo as the page shows it."""
        action, events = "RESTORE" if restore else "UNDO", []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project, task = self._undo_subject(project_id, task_id)
            last = self.storage.query_one("SELECT * FROM task_undos WHERE task_id = ? ORDER BY rowid DESC LIMIT 1", (task_id,))
            if last and last["action"] == action and (
                last["status"] in OPEN or (last["status"] == "DONE" and task_id in self.undo_views(project_id))
            ):
                return self._undo_view(last)
            if refused := self._undo_refusal(project, task, restore=restore):
                raise StateConflictError(text(refused))
            undo_id = f"undo-{uuid.uuid4().hex[:10]}"
            conn.execute(
                "INSERT INTO task_undos (undo_id, project_id, task_id, attempt_no, action, status, target_commit,"
                " unchecked, created_at) VALUES (?, ?, ?, ?, ?, 'READY', ?, ?, ?)",
                (undo_id, project_id, task_id, task["attempt_no"], action,
                 self._standing_undos(project_id, task_id)[-1]["commit"] if restore else task["merge_commit"],
                 int(unchecked), utc_now_iso()),
            )
            self._build_undo_in_tx(conn, undo_id, events)
        self._after_undo(project_id, undo_id, events)
        return self._undo_view(self._undo_row(undo_id))

    def _undo_row(self, undo_id: str) -> dict[str, Any]:
        return self.storage.query_one("SELECT * FROM task_undos WHERE undo_id = ?", (undo_id,))

    def _build_undo_in_tx(self, conn, undo_id: str, events: list[dict[str, Any]]) -> None:
        """Make the commit on the present head: READY, VERIFYING on a Worker, or ended without a change."""
        row = self._undo_row(undo_id)
        project, task = self._undo_subject(row["project_id"], row["task_id"])
        project_id, config = row["project_id"], project["config"]
        stage = stage_branch_for(project_id, undo_id)
        outcome = revert_commit(
            remote_clones_dir=self.config.remote_clones_dir, bare_repo_path=self.config.bare_repos_dir / f"{project_id}.git",
            project_id=project_id, commit=row["target_commit"], stage_ref=stage,
            integration_branch=config["git"].get("integration_branch", "agent/integration"),
            message=commit_message(task["title"], task_id=task["task_id"], agent_id=task["target_agent"])
            if row["action"] == "RESTORE" else undo_message(task["title"], task_id=task["task_id"]),
        )
        if not outcome.merged:
            if outcome.conflict_files:
                self._stop_undo_in_tx(conn, row, "CONFLICT", events, files=outcome.conflict_files)
            else:
                self._stop_undo_in_tx(conn, row, "ERROR", events, reason=msg("undo.git_failed"), detail=outcome.error_message)
            return
        conn.execute(
            'UPDATE task_undos SET base_commit = ?, "commit" = ?, stage_branch = ? WHERE undo_id = ?',
            (outcome.base_commit, outcome.integration_commit, stage, undo_id),
        )
        commands = undo_commands(config)
        if not commands or row["unchecked"]:
            conn.execute("UPDATE task_undos SET status = 'READY' WHERE undo_id = ?", (undo_id,))
            return
        prepare = config.get("prepare_commands") or []
        node_id, _ = self._pick_closing_check_node_in_tx(
            conn, preferred_node_id=str(config.get("closing_check_node_id") or "").strip() or None,
            require_prepare=bool(prepare),
        )
        if not node_id:
            self._stop_undo_in_tx(conn, self._undo_row(undo_id), "ERROR", events, reason=msg("undo.no_worker"))
            return
        diag_id = f"diag-{uuid.uuid4().hex[:10]}"
        conn.execute(
            "INSERT INTO node_diagnostics (diag_id, node_id, agent_id, kind, status, payload_json, created_at)"
            " VALUES (?, ?, NULL, 'verify_merge', 'PENDING', ?, ?)",
            (diag_id, node_id, self.storage.dumps({
                "check_id": undo_id, "project_id": project_id, "task_id": undo_id, "attempt_no": row["rebuilds"] + 1,
                "branch": stage, "commit": outcome.integration_commit, "commands": commands,
                **({"project_prepare_commands": prepare} if prepare else {}),
            }), utc_now_iso()),
        )
        deadline = time.time() + MERGE_CHECK_GRACE_SEC + sum(
            int(c.get("timeout_sec") or DEFAULT_COMMAND_TIMEOUT_SEC) for c in commands
        ) + sum(int(c.get("timeout_sec") or DEFAULT_PREPARE_TIMEOUT_SEC) for c in prepare)
        conn.execute(
            "UPDATE task_undos SET status = 'VERIFYING', node_id = ?, diag_id = ?, deadline_ts = ? WHERE undo_id = ?",
            (node_id, diag_id, deadline, undo_id),
        )
        self._pending_merge_signals.append((node_id, diag_id))

    def _stop_undo_in_tx(
        self, conn, row: dict[str, Any], status: str, events: list[dict[str, Any]], *, reason: Any = None,
        files: list[str] | None = None, failed_checks: list[dict[str, Any]] | None = None, detail: str | None = None,
    ) -> None:
        """It ended without a change: the branch stays where it was."""
        conn.execute(
            "UPDATE task_undos SET status = ?, result_json = ?, finished_at = ? WHERE undo_id = ?",
            (status, self.storage.dumps({"files": files or [], "failed_checks": failed_checks or [], "reason": reason,
                                         "detail": str(detail or "")[:300]}), utc_now_iso(), row["undo_id"]),
        )
        self._drop_stage(row)
        task = self.storage.query_one("SELECT run_id FROM tasks WHERE task_id = ?", (row["task_id"],))
        events.append(self._emit_event(
            conn=conn, event_type="task.undo_stopped", severity="WARN", project_id=row["project_id"], run_id=task["run_id"],
            task_id=row["task_id"], attempt_no=row["attempt_no"], actor_kind="broker", actor_id="scheduler",
            summary=f"Undoing '{row['task_id']}' changed nothing: {status.lower()}",
            payload={"undo_id": row["undo_id"], "action": row["action"], "outcome": status.lower()},
        ))

    def _drop_stage(self, row: dict[str, Any]) -> None:
        if row["stage_branch"]:
            delete_branch(self.config.bare_repos_dir / f"{row['project_id']}.git", row["stage_branch"])

    def _after_undo(self, project_id: str, undo_id: str, events: list[dict[str, Any]]) -> None:
        """Called once the undo is on disk: what is READY moves the branch now."""
        if events:
            self._broadcast_events(events, project_id)
        self._flush_merge_signals()
        if self._undo_row(undo_id)["status"] == "READY":
            self._apply_undo(undo_id)

    def _apply_undo(self, undo_id: str) -> None:
        events: list[dict[str, Any]] = []
        unlocked: list[str] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._undo_row(undo_id)
            if row["status"] != "READY":
                return
            project_id = row["project_id"]
            project, task = self._undo_subject(project_id, row["task_id"])
            branch = project["config"]["git"].get("integration_branch", "agent/integration").removeprefix("refs/heads/")
            head = self._bare_git(project_id, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").stdout.strip()
            moved = self._is_ancestor(project_id, row["commit"], head)  # before a crash
            if not moved and (refused := self._undo_refusal(project, task, restore=row["action"] == "RESTORE", undo_id=undo_id)):
                self._stop_undo_in_tx(conn, row, "FAILED", events, reason=refused)
            elif not moved and not advance_branch(
                self.config.bare_repos_dir / f"{project_id}.git", branch, row["commit"], row["base_commit"],
            ):
                self._rebuild_undo_in_tx(conn, row, events)
            else:
                unlocked = self._finish_undo_in_tx(conn, row, task, events)
        self._notify_workers_of_queued(unlocked)
        self._after_undo(project_id, undo_id, events)

    def _rebuild_undo_in_tx(self, conn, row: dict[str, Any], events: list[dict[str, Any]]) -> None:
        """Something was merged meanwhile: once more on the new head, a bounded number of times (invariant 7)."""
        if row["rebuilds"] >= MERGE_CHECK_MAX_REBUILDS:
            self._stop_undo_in_tx(conn, row, "FAILED", events, reason=msg("undo.kept_moving"))
            return
        self._drop_stage(row)
        conn.execute("UPDATE task_undos SET rebuilds = rebuilds + 1, verified = 0 WHERE undo_id = ?", (row["undo_id"],))
        self._build_undo_in_tx(conn, row["undo_id"], events)

    def _finish_undo_in_tx(self, conn, row: dict[str, Any], task: dict[str, Any], events: list[dict[str, Any]]) -> list[str]:
        """The branch holds the commit: record it, and what follows for the tasks and the run."""
        project_id, commit, now = row["project_id"], row["commit"], utc_now_iso()
        conn.execute(
            "UPDATE projects SET integration_commit = ?, updated_at = ? WHERE project_id = ? AND integration_commit = ?",
            (commit, now, project_id, row["base_commit"]),
        )
        conn.execute("UPDATE task_undos SET status = 'DONE', finished_at = ? WHERE undo_id = ?", (now, row["undo_id"]))
        self._drop_stage(row)
        if row["verified"] and closing_check_commands(self.get_project(project_id)["config"]):
            # What the run's closing check would run has just passed on this very commit.
            conn.execute(
                "INSERT INTO run_checks (check_id, project_id, run_id, status, node_id, commit_sha, result_json, created_at,"
                " finished_at) VALUES (?, ?, ?, 'PASSED', ?, ?, '{}', ?, ?)",
                (f"rc-{row['undo_id']}", project_id, task["run_id"], row["node_id"], commit, now, now),
            )
        if row["action"] == "UNDO":
            self._mark_undone_in_tx(conn, task, row, commit, events)
            return []
        conn.execute(
            "UPDATE tasks SET status = 'ACCEPTED', merge_commit = ?, updated_at = ? WHERE task_id = ?", (commit, now, task["task_id"]),
        )
        events.append(self._emit_event(
            conn=conn, event_type="task.accepted", severity="INFO", project_id=project_id, run_id=task["run_id"],
            task_id=task["task_id"], attempt_no=task["attempt_no"], actor_kind="human", actor_id="operator",
            summary=f"The change of '{task['task_id']}' is back on the integration branch ({commit[:8]})",
            payload={"integration_commit": commit, "restored": True},
        ))
        unlocked = self._unlock_downstream_in_tx(conn, project_id, now)
        self._resettle_after_undo_in_tx(conn, project_id, task["run_id"], events)
        return unlocked

    def _mark_undone_in_tx(
        self, conn, task: dict[str, Any], row: dict[str, Any], commit: str, events: list[dict[str, Any]],
    ) -> None:
        now = utc_now_iso()
        conn.execute(
            "UPDATE tasks SET status = 'CANCELLED', merge_commit = NULL, base_commit = NULL, restart_attempt = attempt_no + 1,"
            " needs_operator = 0, escalation_reasons_json = '[]', updated_at = ? WHERE task_id = ?", (now, task["task_id"]),
        )
        # What waits in the queue for this task's result waits for it again; what runs goes on, on the code it started from.
        blocked = [found["task_id"] for found in conn.execute(
            "SELECT t.task_id FROM tasks t JOIN task_deps d ON d.task_id = t.task_id WHERE d.depends_on_task_id = ?"
            " AND t.status = 'QUEUED' AND t.current_lease_id IS NULL", (task["task_id"],),
        ).fetchall()]
        conn.executemany(
            "UPDATE tasks SET status = 'BLOCKED_DEPS', updated_at = ? WHERE task_id = ?", [(now, task_id) for task_id in blocked],
        )
        events.append(self._emit_event(
            conn=conn, event_type="task.undone", severity="WARN", project_id=task["project_id"], run_id=task["run_id"],
            task_id=task["task_id"], attempt_no=task["attempt_no"], actor_kind="human", actor_id="operator",
            summary=f"The operator took the change of '{task['task_id']}' out of the integration branch ({commit[:8]})",
            # `blocks`: what waits now has no task that brings what it needs, so its planner is asked; else it is only told.
            payload={"undo_id": row["undo_id"], "commit": commit, "checked": bool(row["verified"]), "blocks": blocked},
        ))
        self._resettle_after_undo_in_tx(conn, task["project_id"], task["run_id"], events)

    def _resettle_after_undo_in_tx(self, conn, project_id: str, run_id: str, events: list[dict[str, Any]]) -> None:
        """A run under way whose tasks have all ended has its closing check on the new code; a finished one stays as it is."""
        run = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run["status"] not in ("ACTIVE", "VERIFYING"):
            return
        self._cancel_run_checks_in_tx(conn, run_id)
        conn.execute("UPDATE runs SET status = 'ACTIVE' WHERE run_id = ?", (run_id,))
        self._complete_run_if_settled_in_tx(
            conn, project_id=project_id, run_id=run_id, now=utc_now_iso(), events=events,
            summary=f"Run '{run_id}' completed", payload={},
        )

    # ---- the checks ----------------------------------------------------------------------------------------------

    def complete_undo_check(self, *, diag_id: str, result: dict[str, Any]) -> None:
        """A Worker's `verify_merge` result when it belongs to an undo."""
        self._end_undo_check("diag_id = ?", diag_id, result)

    def reap_task_undos(self, *, now_ts: float | None = None) -> None:
        """No result by its deadline ends an undo (invariant 7); one that a crash cut short is finished."""
        current = now_ts if now_ts is not None else time.time()
        for row in self.storage.query_all(
            "SELECT undo_id, diag_id, node_id FROM task_undos WHERE status = 'VERIFYING' AND deadline_ts < ?", (current,),
        ):
            with self.storage.transaction() as conn:
                conn.execute("UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE diag_id = ?"
                             " AND status IN ('PENDING', 'RUNNING')", (utc_now_iso(), row["diag_id"]))
            self._end_undo_check("undo_id = ?", row["undo_id"], {"environment_error": f"No result from '{row['node_id']}' in time"})
        for row in self.storage.query_all("SELECT undo_id FROM task_undos WHERE status = 'READY'"):
            self._apply_undo(row["undo_id"])

    def _end_undo_check(self, where: str, value: str, result: dict[str, Any]) -> None:
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.storage.query_one(f"SELECT * FROM task_undos WHERE {where} AND status = 'VERIFYING'", (value,))
            if not row:
                return  # another check's result, or one that came too late
            if result.get("environment_error"):
                self._stop_undo_in_tx(conn, row, "ERROR", events, reason=msg("undo.check_did_not_run"),
                                      detail=result["environment_error"])
            elif str(result.get("status", "")).upper() != "PASSED":
                self._stop_undo_in_tx(conn, row, "FAILED", events, reason=msg("undo.check_failed"), failed_checks=[
                    {"name": c.get("name"), "exit_code": c.get("exit_code"), "detail": str(c.get("detail") or "")[-FAILED_DETAIL_CHARS:]}
                    for c in result.get("checks") or [] if not c.get("passed") and c.get("exit_code", 0) is not None
                ])
            else:
                conn.execute("UPDATE task_undos SET status = 'READY', verified = 1 WHERE undo_id = ?", (row["undo_id"],))
        self._after_undo(row["project_id"], row["undo_id"], events)

    # ---- by an agent ---------------------------------------------------------------------------------------------

    def dispatch_undo_task(self, project_id: str, task_id: str, *, target_agent: str) -> dict[str, Any]:
        """After a conflict, or checks that failed: a task of the operator's for an agent to take the change out by hand,
        checked and reviewed as any other. Its acceptance makes this one undone (`_settle_undo_helper_in_tx`)."""
        project, task = self._undo_subject(project_id, task_id)
        row = self.storage.query_one("SELECT * FROM task_undos WHERE task_id = ? ORDER BY rowid DESC LIMIT 1", (task_id,))
        if not row or row["action"] != "UNDO" or row["status"] not in ("CONFLICT", "FAILED"):
            raise StateConflictError(tr("undo.nothing_to_hand_over"))
        if refused := self._undo_refusal(project, task, restore=False):
            raise StateConflictError(text(refused))
        if target_agent not in self.sync_conflict_agents(project_id):
            raise ValueError(tr("undo.agent_may_not", agent=target_agent))
        config, commit = project["config"], row["target_commit"]
        files, lines = self._changed_files(project_id, f"{commit}^1", commit)
        result = self.storage.loads(row["result_json"], {}) or {}
        conflicts = result.get("files") or []
        # What the change touched and where later work meets it; more than a scope can name has none. Where checks fail
        # without it, what needs it is somewhere else, and nobody knows where.
        scope = sorted({*files, *conflicts}) if conflicts else []
        commands = [dict(c) for c in config.get("default_verification_commands") or undo_commands(config)]
        merge = len(self._bare_git(project_id, "rev-list", "--parents", "-n", "1", commit).stdout.split()) > 2
        why = (
            f"Git cannot do it alone: later changes touch the same places in {', '.join(conflicts[:FILES_SHOWN])}."
            if conflicts else "Taking it out as a whole makes these checks fail: "
            + ", ".join(str(check["name"]) for check in result.get("failed_checks") or []) + "."
        )
        helper_id = f"{HELPER_PREFIX}{commit[:8]}-{uuid.uuid4().hex[:4]}"
        # Without a check the operator's review alone decides, as for any task of a project that has none.
        verification: dict[str, Any] = {"commands": commands, **({} if commands else {"allow_empty": True})}
        if lines + DIFF_LINES_MARGIN > int(config.get("guardrails", {}).get("max_diff_lines_per_task", 2000)):
            verification["max_diff_lines_override"] = lines + DIFF_LINES_MARGIN
        spec = {
            "schema_version": "1.0", "project_id": project_id, "run_id": self._follow_up_run(task["run_id"]), "task_id": helper_id,
            "title": tr("undo.helper_title", title=task["title"])[:140], "task_type": "REFACTOR", "priority": 80,
            "target_agent": target_agent, "sandbox_mode": "workspace-write",
            "objective": {
                "summary": (
                    f"The operator undoes the task \"{task['title']}\": take its change, commit {commit}, out of the code. {why}\n\n"
                    f"`git show {'-m --first-parent ' if merge else ''}{commit[:12]}` shows the change; `git revert --no-commit "
                    f"{'-m 1 ' if merge else ''}{commit[:12]}` starts taking it out. Keep everything that came after it and does "
                    "not need it; where later work builds on it, adapt that work to do without. Do not commit: the Worker does."
                )[:7500],
                "acceptance_criteria": [
                    "What the change added or altered is gone, and what it removed is back",
                    "Every later change that does not depend on it still works as before",
                ],
            },
            **({"scope": {"paths": scope}} if 0 < len(scope) <= SCOPE_PATHS_MAX else {}),
            "verification": verification,
        }
        dag = self.submit_task_dag(project_id=project_id, run_id=spec["run_id"], tasks=[spec])
        with self.storage.transaction() as conn:
            conn.execute("UPDATE task_undos SET helper_task_id = ? WHERE undo_id = ?", (helper_id, row["undo_id"]))
        return {"task_id": helper_id, "run_id": spec["run_id"], **({"warnings": dag["warnings"]} if dag.get("warnings") else {})}

    def _settle_undo_helper_in_tx(self, conn, helper_id: str, commit: str, events: list[dict[str, Any]]) -> None:
        """An agent's task that takes a change out was merged at `commit`: the task it is about is undone."""
        row = self.storage.query_one("SELECT * FROM task_undos WHERE helper_task_id = ? AND status <> 'DONE'", (helper_id,))
        task = row and self.storage.query_one(
            "SELECT * FROM tasks WHERE task_id = ? AND status = 'ACCEPTED' AND merge_commit = ?", (row["task_id"], row["target_commit"]),
        )
        if not task:
            return
        conn.execute(
            "UPDATE task_undos SET status = 'DONE', \"commit\" = ?, finished_at = ? WHERE undo_id = ?",
            (commit, utc_now_iso(), row["undo_id"]),
        )
        self._mark_undone_in_tx(conn, task, row, commit, events)
