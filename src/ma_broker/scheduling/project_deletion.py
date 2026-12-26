"""Deleting a project: the preview, the checks, the rows, the files, and the ID that is never used again.

Operator only (a route under `/api/live`); no Brain tool reaches this. Worker nodes are not told: their mirror and
worktrees of the project stay on their disks, which is why the ID is recorded and refused from then on.
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ma_core.config import utc_now_iso

from ma_broker.scheduling.common import StateConflictError
from ma_broker.scheduling.lifecycle import OPEN_RUN_STATUSES


# Rows of a project found through one of these columns in a table that may have no `project_id` column.
_REACHED_BY = (("run_id", "runs"), ("task_id", "tasks"), ("conversation_id", "conversations"))
# Never emptied by a deletion: the record of deleted IDs itself, and the row deleted last.
_KEPT_TABLES = ("deleted_projects", "projects")
_SIZE_WALK_LIMIT = 20000


class ProjectDeletionBlocked(StateConflictError):
    """The project cannot be deleted now; `blockers` says what is in the way (each with a `code`)."""

    def __init__(self, project_id: str, blockers: list[dict[str, Any]]) -> None:
        super().__init__(
            f"Project '{project_id}' cannot be deleted: " + "; ".join(blocker["message"] for blocker in blockers)
        )
        self.blockers = blockers


def _chunks(values: list[str], size: int = 400) -> list[list[str]]:
    return [values[start:start + size] for start in range(0, len(values), size)]


def _directory_size(path: Path) -> int | None:
    """Bytes under `path`, or None when it holds more files than is cheap to count."""
    total = seen = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            seen += 1
            if seen > _SIZE_WALK_LIMIT:
                return None
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def _remove_tree(path: Path) -> str | None:
    """Remove a directory tree; the error text when something is left."""
    def retry_writable(function, failed_path, _error) -> None:
        # Git object files are read-only, which stops their removal on Windows.
        os.chmod(failed_path, stat.S_IWRITE | stat.S_IREAD)
        function(failed_path)

    try:
        shutil.rmtree(path, onexc=retry_writable)
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


class ProjectDeletionMixin:
    def deleted_project(self, project_id: str) -> dict[str, Any] | None:
        return self.storage.query_one("SELECT * FROM deleted_projects WHERE project_id = ?", (project_id,))

    def _refuse_deleted_project_id(self, project_id: str, conn=None) -> None:
        sql = "SELECT name, deleted_at FROM deleted_projects WHERE project_id = ?"
        row = conn.execute(sql, (project_id,)).fetchone() if conn is not None else self.storage.query_one(sql, (project_id,))
        if row:
            raise StateConflictError(
                f"Project ID '{project_id}' belonged to project '{row['name']}', deleted on {row['deleted_at'][:10]}. "
                "A deleted project's ID cannot be used again (Worker nodes may still hold its files); choose another ID."
            )

    def _project_files(self, project_id: str) -> list[tuple[str, Path]]:
        """The project's own directories under the Broker data directory. The event log (`logs/`) is kept."""
        cfg = self.config
        return [
            ("repository", cfg.bare_repos_dir / f"{project_id}.git"),
            ("merge_clone", cfg.remote_clones_dir / project_id),
            ("artifacts", cfg.artifacts_dir / project_id),
            ("landing_artifacts", cfg.artifacts_dir / "land-main" / project_id),
            ("attachments", self._files_dir(project_id)),
        ]

    def _project_deletion_blockers(
        self, conn, project, also_running: Callable[[], list[dict[str, Any]]] | None,
    ) -> list[dict[str, Any]]:
        project_id = project["project_id"]
        blockers: list[dict[str, Any]] = []
        if not project["archived_at"]:
            blockers.append({"code": "not_archived", "message": "it is not archived; archive it first"})
        placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        runs = [row["run_id"] for row in conn.execute(
            f"SELECT run_id FROM runs WHERE project_id = ? AND status IN ({placeholders}) ORDER BY started_at, run_id",
            (project_id, *OPEN_RUN_STATUSES),
        )]
        if runs:
            blockers.append({
                "code": "unfinished_runs", "runs": runs,
                "message": f"it has unfinished runs ({', '.join(runs)}); finish or cancel them first",
            })
        leased = [row["task_id"] for row in conn.execute(
            "SELECT DISTINCT t.task_id FROM leases l JOIN tasks t ON t.task_id = l.task_id"
            " WHERE t.project_id = ? AND l.status = 'ACTIVE' ORDER BY t.task_id", (project_id,),
        )]
        if leased:
            blockers.append({
                "code": "active_leases", "tasks": leased,
                "message": f"a Worker is still working on its tasks ({', '.join(leased)})",
            })
        checks = conn.execute(
            "SELECT (SELECT COUNT(*) FROM merge_checks WHERE project_id = ? AND status IN ('PENDING', 'QUEUED', 'RUNNING'))"
            " + (SELECT COUNT(*) FROM run_checks WHERE project_id = ? AND status = 'RUNNING')"
            " + (SELECT COUNT(*) FROM task_undos WHERE project_id = ? AND status IN ('VERIFYING', 'READY')) AS n",
            (project_id, project_id, project_id),
        ).fetchone()["n"]
        if checks:
            blockers.append({
                "code": "checks_running", "count": checks,
                "message": f"{checks} merge or closing check(s) of it are still running",
            })
        kinds = sorted({row["kind"] for row in conn.execute(
            "SELECT kind FROM node_diagnostics WHERE status IN ('PENDING', 'RUNNING') AND json_valid(payload_json)"
            " AND json_extract(payload_json, '$.project_id') = ?", (project_id,),
        )})
        if kinds:
            blockers.append({
                "code": "node_operation_running", "kinds": kinds,
                "message": f"a node is still working for it ({', '.join(kinds)})",
            })
        publishing = conn.execute(
            "SELECT COUNT(*) AS n FROM run_pull_requests WHERE project_id = ? AND status = 'PUBLISHING'", (project_id,),
        ).fetchone()["n"]
        if publishing:
            blockers.append({"code": "pull_request_publishing", "message": "a pull request of it is being opened"})
        if delivery := self.open_delivery(project_id):
            blockers.append({
                "code": "delivery_open", "delivery_id": delivery["delivery_id"],
                "message": "a delivery to its sources is not finished; finish or cancel it first",
            })
        brains = [row["brain_id"] for row in conn.execute(
            "SELECT b.brain_id FROM brains b JOIN conversations c ON c.conversation_id = b.turn_conversation_id"
            " WHERE c.project_id = ? AND b.lease_holder IS NOT NULL AND COALESCE(b.lease_expires_at, 0) > ?"
            " AND b.revoked_at IS NULL ORDER BY b.brain_id", (project_id, time.time()),
        )]
        if brains:
            blockers.append({
                "code": "brain_turn_running", "brains": brains,
                "message": f"a Brain turn is in progress in one of its conversations ({', '.join(brains)})",
            })
        if also_running is not None:
            blockers.extend(also_running())
        return blockers

    def _project_deletion_counts(self, conn, project_id: str) -> dict[str, int]:
        def count(sql: str) -> int:
            return conn.execute(sql, (project_id,)).fetchone()[0]

        return {
            "runs": count("SELECT COUNT(*) FROM runs WHERE project_id = ?"),
            "tasks": count("SELECT COUNT(*) FROM tasks WHERE project_id = ?"),
            "conversations": count("SELECT COUNT(*) FROM conversations WHERE project_id = ?"),
            "messages": count("SELECT COUNT(*) FROM brain_messages WHERE project_id = ?"),
        }

    def _brains_with_project(self, conn, project_id: str) -> list[dict[str, Any]]:
        return [
            {"brain_id": row["brain_id"], "name": row["name"] or row["brain_id"]}
            for row in conn.execute("SELECT brain_id, name, project_ids_json FROM brains ORDER BY brain_id")
            if project_id in (self.storage.loads(row["project_ids_json"], []) or [])
        ]

    def preview_project_deletion(
        self, project_id: str, *, also_running: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """What deleting the project would remove, as counts and names, and what stops it now. Changes nothing."""
        with self.storage.transaction() as conn:
            project = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not project:
                raise LookupError(f"Project '{project_id}' not found")
            blockers = self._project_deletion_blockers(conn, project, also_running)
            counts = self._project_deletion_counts(conn, project_id)
            brains = self._brains_with_project(conn, project_id)
        repository = self.config.bare_repos_dir / f"{project_id}.git"
        exists = repository.is_dir()
        return {
            "project_id": project_id,
            "name": project["name"],
            "archived": bool(project["archived_at"]),
            "can_delete": not blockers,
            "blockers": blockers,
            "counts": counts,
            "brains": brains,
            "repository": {
                "path": str(repository), "exists": exists, "size_bytes": _directory_size(repository) if exists else 0,
            },
        }

    def delete_project(
        self, project_id: str, *, also_running: Callable[[], list[dict[str, Any]]] | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Delete an archived, idle project for good and record its ID as used up.

        One transaction checks every condition again and removes every row of the project; `before_commit` (the
        Studio state's own cleanup) runs inside it, so a failure there leaves the project whole. The project's
        directories are removed after the commit; one that cannot be removed is reported in `leftovers`, and the
        project is gone all the same. The JSONL event log is kept, and one `project.deleted` event is added to it.
        """
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not project:
                raise LookupError(f"Project '{project_id}' not found")
            blockers = self._project_deletion_blockers(conn, project, also_running)
            if blockers:
                raise ProjectDeletionBlocked(project_id, blockers)
            counts = self._project_deletion_counts(conn, project_id)
            brains = self._brains_with_project(conn, project_id)
            self._delete_project_rows(conn, project_id)
            deleted_at = utc_now_iso()
            conn.execute(
                "INSERT INTO deleted_projects (project_id, name, deleted_at) VALUES (?, ?, ?)",
                (project_id, project["name"], deleted_at),
            )
            if before_commit is not None:
                before_commit()
            # Filed under `_global`: the deleted project keeps no row of its own, this one included.
            event = self._emit_event(
                conn=conn, event_type="project.deleted", severity="WARN", project_id="_global",
                actor_kind="human", actor_id="operator",
                summary=(
                    f"Project '{project_id}' ({project['name']}) deleted with {counts['runs']} runs, "
                    f"{counts['tasks']} tasks and {counts['conversations']} conversations"
                )[:450],
                payload={
                    "project_id": project_id, "name": project["name"], "counts": counts,
                    "brains": [brain["brain_id"] for brain in brains],
                },
            )
        self._broadcast_events([event])
        self.drop_unused_skill_files()
        return {
            "deleted": True, "project_id": project_id, "name": project["name"], "deleted_at": deleted_at,
            "removed": counts, "brains": brains, "leftovers": self._remove_project_files(project_id),
        }

    def _delete_project_rows(self, conn, project_id: str) -> None:
        ids = {
            column: [row[0] for row in conn.execute(f"SELECT {column} FROM {table} WHERE project_id = ?", (project_id,))]
            for column, table in _REACHED_BY
        }
        # Rows that name the project only inside JSON or by another table's key.
        diag_ids = [row[0] for row in conn.execute(
            "SELECT diag_id FROM merge_checks WHERE project_id = ? AND diag_id IS NOT NULL"
            " UNION SELECT diag_id FROM run_checks WHERE project_id = ? AND diag_id IS NOT NULL"
            " UNION SELECT diag_id FROM node_diagnostics WHERE json_valid(payload_json)"
            " AND json_extract(payload_json, '$.project_id') = ?",
            (project_id, project_id, project_id),
        )]
        report_keys = [row[0] for row in conn.execute(
            "SELECT json_extract(report_json, '$.idempotency_key') FROM attempts"
            " WHERE project_id = ? AND report_json IS NOT NULL AND json_valid(report_json)", (project_id,),
        ) if row[0]]
        for chunk in _chunks(diag_ids):
            conn.execute(f"DELETE FROM node_diagnostics WHERE diag_id IN ({', '.join('?' for _ in chunk)})", chunk)
        for chunk in _chunks(report_keys):
            conn.execute(f"DELETE FROM idempotency_keys WHERE idempotency_key IN ({', '.join('?' for _ in chunk)})", chunk)
        # The keys a Worker builds for a report, "<task>-a<attempt>-<lease>" (plus a suffix when it reports its own
        # failure), stored even when the report was refused. Matched whole, from the leases: a prefix of the task ID
        # would also take the keys of another project's task whose ID merely starts the same way.
        lease_keys: list[str] = []
        for chunk in _chunks(ids["task_id"]):
            for row in conn.execute(
                f"SELECT task_id, attempt_no, lease_id FROM leases WHERE task_id IN ({', '.join('?' for _ in chunk)})", chunk,
            ).fetchall():
                key = f"{row['task_id']}-a{row['attempt_no']}-{row['lease_id']}"
                lease_keys += [key, f"{key}-worker-exception"]
        for chunk in _chunks(lease_keys):
            conn.execute(f"DELETE FROM idempotency_keys WHERE idempotency_key IN ({', '.join('?' for _ in chunk)})", chunk)
        for chunk in _chunks(ids["task_id"]):
            conn.execute(f"DELETE FROM task_deps WHERE depends_on_task_id IN ({', '.join('?' for _ in chunk)})", chunk)
        for row in conn.execute("SELECT brain_id, project_ids_json, turn_conversation_id FROM brains").fetchall():
            listed = self.storage.loads(row["project_ids_json"], []) or []
            if project_id in listed:
                conn.execute(
                    "UPDATE brains SET project_ids_json = ? WHERE brain_id = ?",
                    (self.storage.dumps([pid for pid in listed if pid != project_id]), row["brain_id"]),
                )
            if row["turn_conversation_id"] in ids["conversation_id"]:
                conn.execute("UPDATE brains SET turn_conversation_id = NULL WHERE brain_id = ?", (row["brain_id"],))

        # Every table is read from the schema, so one added later with any of these columns is emptied too.
        tables = [
            row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall() if row["name"] not in _KEPT_TABLES
        ]
        columns = {table: {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")} for table in tables}
        for table in tables:
            for column, _owner in _REACHED_BY:
                if column not in columns[table]:
                    continue
                for chunk in _chunks(ids[column]):
                    conn.execute(f"DELETE FROM {table} WHERE {column} IN ({', '.join('?' for _ in chunk)})", chunk)
        for table in tables:
            if "project_id" in columns[table]:
                conn.execute(f"DELETE FROM {table} WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))

    def _remove_project_files(self, project_id: str) -> list[dict[str, str]]:
        leftovers: list[dict[str, str]] = []
        for kind, path in self._project_files(project_id):
            if not os.path.lexists(path):
                continue
            if path.is_symlink() or not path.is_dir():
                error = "not a plain directory; left untouched"
            else:
                error = _remove_tree(path)
            if error:
                leftovers.append({"kind": kind, "path": str(path), "error": error})
        return leftovers
