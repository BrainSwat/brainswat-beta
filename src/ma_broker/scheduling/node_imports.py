"""F60: import a project from a directory on a Worker node.

Two node operations, both operator-only (Studio routes; never the Brain): `import_preview` reads the directory and
pins what would be imported as a commit; `import_push` pushes exactly that commit to the project's
`refs/heads/import/<branch>`, which the Git gateway allows for that node only while the operation runs
(invariant 3). When the push reports success the Broker adopts the commit if the staging ref holds it. An
operation without an answer fails after `IMPORT_OPERATION_DEADLINE_SEC`, so Studio never waits forever (B126).
"""

from __future__ import annotations

import re
import subprocess
import time
from typing import Any

from ma_broker.scheduling.common import PolicyViolationError, StateConflictError
from ma_broker.scheduling.dispatch import _utc_timestamp
from ma_broker.scheduling.projects import IMPORT_BRANCH
from ma_core.config import utc_now_iso

BASELINE_SYNC_CAPABILITY = "node.baseline_sync"

# The node operations on a directory: bounded by the reaper, kept alive while the node reports them running.
NODE_DIRECTORY_KINDS = ("import_preview", "import_push", "export_to_node", "sync_from_node")
_KINDS_SQL = ", ".join(f"'{kind}'" for kind in NODE_DIRECTORY_KINDS)
IMPORT_OPERATION_DEADLINE_SEC = 1800  # not taken up, or not heard from, for this long: failed
IMPORT_OPERATION_MAX_SEC = 6 * 3600  # however much the node reports progress (invariant 7: bounded)
IMPORT_REF_PREFIX = "refs/heads/import/"
SYNC_REF = f"{IMPORT_REF_PREFIX}node-sync"  # never an import branch: imports go only into projects without code
_COMMIT = re.compile(r"^[0-9a-f]{40}$")


class NodeImportsMixin:
    def check_import_node(self, node_id: str, embedded_node_id: str | None) -> None:
        worker = next((w for w in self.list_workers(include_offline=True) if w["node_id"] == node_id), None)
        if worker is None:
            raise LookupError(f"Node '{node_id}' is not registered")
        if node_id == embedded_node_id:
            raise ValueError(
                "The built-in Worker runs on the Broker's own machine; import that directory with the path option"
            )
        if worker["node_status"] != "ONLINE":
            raise StateConflictError(f"Node '{node_id}' is not online")
        if self.get_node_credentials(node_id=node_id) is None:
            raise StateConflictError(
                f"Node '{node_id}' uses the shared Worker token; pair it from Studio to import from it"
            )

    @staticmethod
    def _import_path(path: str) -> str:
        path = str(path or "").strip()
        if not path or len(path) > 4096 or "\x00" in path:
            raise ValueError("Enter the full path of a directory on the node")
        return path

    def _enqueue_import(self, node_id: str, kind: str, payload: dict[str, Any], conn: Any) -> dict[str, Any]:
        return self._insert_node_diagnostic(conn, node_id, kind, None, payload, utc_now_iso())

    def request_import_preview(self, node_id: str, path: str, *, embedded_node_id: str | None) -> dict[str, Any]:
        """Ask a node to describe a directory for import. Reads only; the node checks its own allowed roots."""
        self.check_import_node(node_id, embedded_node_id)
        payload = {"path": self._import_path(path)}
        with self.storage.transaction() as conn:
            diag = self._enqueue_import(node_id, "import_preview", payload, conn)
        self._push_worker_signal(node_id, {"type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": "import_preview"})
        return diag

    def request_import_push(
        self, project_id: str, *, node_id: str, path: str, commit: str, branch: str, embedded_node_id: str | None,
    ) -> dict[str, Any]:
        """Ask a node to push the commit its preview pinned; the Broker adopts it when the node reports success."""
        if not _COMMIT.match(str(commit or "")):
            raise ValueError("Preview the directory first: the import needs the commit the preview showed")
        if not IMPORT_BRANCH.match(branch) or ".." in branch or branch.endswith((".lock", "/")):
            raise ValueError(f"Invalid branch name '{branch}'")
        payload = {"project_id": project_id, "branch": branch, "path": self._import_path(path), "commit": commit}
        self.check_import_node(node_id, embedded_node_id)
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = conn.execute(
                "SELECT integration_commit FROM projects WHERE project_id = ?", (project_id,),
            ).fetchone()
            if project is None:
                raise LookupError(f"Project '{project_id}' not found")
            if project["integration_commit"]:
                raise StateConflictError(f"Project '{project_id}' already has code")
            for row in conn.execute(
                "SELECT payload_json FROM node_diagnostics WHERE kind = 'import_push' AND status IN ('PENDING', 'RUNNING')"
            ).fetchall():
                if (self.storage.loads(row["payload_json"], {}) or {}).get("project_id") == project_id:
                    raise StateConflictError(f"An import into project '{project_id}' is already in progress")
            diag = self._enqueue_import(node_id, "import_push", payload, conn)
        self._push_worker_signal(node_id, {"type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": "import_push"})
        return diag

    def request_node_export(self, project_id: str, *, embedded_node_id: str | None) -> dict[str, Any]:
        """F60 point 6: ask the node a project was imported from to take its integration branch back there."""
        source = self.project_node_source(project_id)
        self.check_node_export(project_id, embedded_node_id=embedded_node_id)
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = self._check_node_export_in_tx(conn, project_id)
            git_cfg = (self.storage.loads(project["config_json"], {}) or {}).get("git") or {}
            payload = {
                "project_id": project_id, "path": source["path"], "is_git": bool(source["is_git"]),
                "commit": project["integration_commit"], "base_commit": source["commit"],
                "integration_branch": str(git_cfg.get("integration_branch") or "agent/integration").removeprefix("refs/heads/"),
            }
            diag = self._enqueue_import(source["node_id"], "export_to_node", payload, conn)
        self._push_worker_signal(
            source["node_id"], {"type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": "export_to_node"},
        )
        return diag

    def check_node_export(self, project_id: str, *, embedded_node_id: str | None) -> None:
        """Whether the take-back to the node can start now; raises as `request_node_export` refuses. Reads only."""
        if self.get_project(project_id) is None:
            raise LookupError(f"Project '{project_id}' not found")
        source = self.project_node_source(project_id)
        if source is None:
            raise ValueError(f"Project '{project_id}' was not imported from a directory on a node")
        self.check_import_node(source["node_id"], embedded_node_id)
        with self.storage.transaction() as conn:
            self._check_node_export_in_tx(conn, project_id)

    def _check_node_export_in_tx(self, conn: Any, project_id: str) -> Any:
        project = conn.execute(
            "SELECT integration_commit, config_json FROM projects WHERE project_id = ?", (project_id,),
        ).fetchone()
        if project is None or not project["integration_commit"]:
            raise StateConflictError(f"Project '{project_id}' has no code to take back")
        self.require_no_open_undo(project_id)
        for row in conn.execute(
            "SELECT payload_json FROM node_diagnostics WHERE kind = 'export_to_node' AND status IN ('PENDING', 'RUNNING')"
        ).fetchall():
            if (self.storage.loads(row["payload_json"], {}) or {}).get("project_id") == project_id:
                raise StateConflictError(f"Project '{project_id}' is already being taken back to its node")
        return project

    def node_supports_baseline_sync(self, node_id: str) -> bool:
        """B136: the node's Worker merges a diverged repository and snapshots a plain folder when asked to sync."""
        worker = next((w for w in self.list_workers(include_offline=True) if w["node_id"] == node_id), None)
        return bool(worker) and BASELINE_SYNC_CAPABILITY in (worker.get("worker_capabilities") or [])

    def request_node_sync(self, project_id: str, *, embedded_node_id: str | None) -> dict[str, Any]:
        """F60: bring commits made in the node's repository since the import into the project. B136: a Worker that
        can (`node.baseline_sync`) also sends a commit that does not build on the integration branch, for the Broker
        to merge, and snapshots a plain folder as a child of the commit it last held."""
        project_row = self.get_project(project_id)
        if project_row is None:
            raise LookupError(f"Project '{project_id}' not found")
        source = self.project_node_source(project_id)
        if source is None:
            raise ValueError(f"Project '{project_id}' was not imported from a directory on a node")
        self.check_import_node(source["node_id"], embedded_node_id)
        capable = self.node_supports_baseline_sync(source["node_id"])
        if not source["is_git"] and not capable:
            raise StateConflictError(
                f"The Worker on node '{source['node_id']}' is too old to snapshot a plain folder again; upgrade it first"
            )
        self.settle_baseline_syncs(project_id)
        git_cfg = project_row["config"]["git"]
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = conn.execute(
                "SELECT integration_commit FROM projects WHERE project_id = ?", (project_id,),
            ).fetchone()
            if project is None or not project["integration_commit"]:
                raise StateConflictError(f"Project '{project_id}' has no code to sync onto")
            for row in conn.execute(
                "SELECT payload_json FROM node_diagnostics WHERE kind = 'sync_from_node' AND status IN ('PENDING', 'RUNNING')"
            ).fetchall():
                if (self.storage.loads(row["payload_json"], {}) or {}).get("project_id") == project_id:
                    raise StateConflictError(f"Project '{project_id}' is already syncing from its node")
            payload = {
                "project_id": project_id, "path": source["path"], "base_commit": project["integration_commit"],
                "ref": SYNC_REF,
            }
            if capable:
                payload["merge"] = True
            if not source["is_git"]:
                folder = conn.execute(
                    'SELECT "commit" FROM project_node_sources WHERE project_id = ?', (project_id,),
                ).fetchone()
                payload.update(plain=True, parent=folder["commit"] or project["integration_commit"],
                               integration_branch=str(git_cfg.get("integration_branch") or "agent/integration")
                               .removeprefix("refs/heads/"))
            diag = self._enqueue_import(source["node_id"], "sync_from_node", payload, conn)
        self._push_worker_signal(
            source["node_id"], {"type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": "sync_from_node"},
        )
        return diag

    def _adopt_node_sync(self, row: dict[str, Any], result: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """After the node pushed its new commits: bring exactly that commit into the integration branch: a
        fast-forward, or (B136, `merge` asked) a merge or a reported conflict (`bring_baseline_in`)."""
        payload = self.storage.loads(row["payload_json"], {}) or {}
        project_id = str(payload.get("project_id") or "")
        synced = result.get("synced") if isinstance(result.get("synced"), dict) else {}
        commit = str(synced.get("commit") or "")
        if synced.get("up_to_date"):
            return "PASSED", result
        bare = self.config.bare_repos_dir / f"{project_id}.git"
        try:
            staged = subprocess.run(
                ["git", "--no-replace-objects", "--git-dir", str(bare), "rev-parse", "--verify", "--quiet", SYNC_REF],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=60,
            ).stdout.strip()
            if not _COMMIT.match(commit) or staged != commit:
                raise ValueError(f"the staging ref holds {staged[:12] or 'nothing'}, not the reported {commit[:12]}")
            if not payload.get("merge"):
                outcome = self.fast_forward_integration(project_id, commit, actor_id=f"node:{row['node_id']}")
            else:
                plain = bool(payload.get("plain"))
                outcome = self.bring_baseline_in(
                    project_id, commit, kind="node_folder" if plain else "node_git", actor_id="operator",
                    label=f"{'the folder' if plain else 'the repository'} {payload.get('path')} on node '{row['node_id']}'",
                    folder={"kind": "node_dir", "node_id": row["node_id"]} if plain else None,
                )
                if outcome["outcome"] == "conflict":
                    return "PASSED", {**result, "sync": outcome}
        except (ValueError, StateConflictError) as exc:
            reason = f"The node pushed, but the Broker could not fast-forward the integration branch: {exc}"
            return "FAILED", {
                **result, "status": "FAILED", "summary": reason[:500],
                "refusal": {"code": "adopt_failed", "reason": reason[:1000]},
            }
        finally:
            subprocess.run(
                ["git", "--git-dir", str(bare), "update-ref", "-d", SYNC_REF], capture_output=True, check=False, timeout=60,
            )
        return "PASSED", {**result, "old_commit": outcome["old_commit"], "integration_commit": outcome["integration_commit"],
                          **({"sync": outcome} if payload.get("merge") else {})}

    def _record_node_export_in_tx(self, conn: Any, row: Any) -> None:
        """The node wrote the commit it was sent: the next take-back deletes what the project removes after it."""
        payload = self.storage.loads(row["payload_json"], {}) or {}
        conn.execute(
            'UPDATE project_node_sources SET "commit" = ? WHERE project_id = ? AND node_id = ?',
            (payload.get("commit"), payload.get("project_id"), row["node_id"]),
        )

    def check_worker_import_refs(self, project_id: str, refs: list[str], node_id: str | None) -> None:
        """Invariant 3: a node's credential writes `import/<branch>` of a project only while that node runs the
        import into it that the operator confirmed, and only while the project has no code yet."""
        if node_id is None:
            raise PolicyViolationError("Import pushes need a paired node's own credential")
        if len(refs) != 1 or not refs[0].startswith(IMPORT_REF_PREFIX):
            raise PolicyViolationError("An import push updates exactly one import/ ref and nothing else")
        project = self.get_project(project_id)
        if refs[0] == SYNC_REF and project is not None and project["integration_commit"]:
            # A sync from the node: only while it runs on this node for this project (fast-forward checked after).
            for row in self.storage.query_all(
                "SELECT payload_json FROM node_diagnostics WHERE node_id = ? AND kind = 'sync_from_node' AND status = 'RUNNING'",
                (node_id,),
            ):
                if (self.storage.loads(row["payload_json"], {}) or {}).get("project_id") == project_id:
                    return
            raise PolicyViolationError(f"Worker push to '{refs[0]}' rejected: this node is not syncing that project")
        if project is None or project["integration_commit"]:
            raise PolicyViolationError(f"Worker push to '{refs[0]}' rejected: the project already has code")
        for row in self.storage.query_all(
            "SELECT payload_json FROM node_diagnostics WHERE node_id = ? AND kind = 'import_push' AND status = 'RUNNING'",
            (node_id,),
        ):
            payload = self.storage.loads(row["payload_json"], {}) or {}
            if payload.get("project_id") == project_id and f"{IMPORT_REF_PREFIX}{payload.get('branch')}" == refs[0]:
                return
        raise PolicyViolationError(f"Worker push to '{refs[0]}' rejected: this node is not running that import")

    def _adopt_node_import(self, row: dict[str, Any], result: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """After a node reports its push: adopt the confirmed commit if the staging ref holds it."""
        payload = self.storage.loads(row["payload_json"], {}) or {}
        pushed = result.get("pushed") if isinstance(result.get("pushed"), dict) else {}
        try:
            self.import_project_code(
                str(payload.get("project_id") or ""), branch=str(payload.get("branch") or ""), actor_id="operator",
                expected_commit=str(payload.get("commit") or ""),
                node_source={
                    "node_id": row["node_id"], "path": str(payload.get("path") or ""),
                    "is_git": pushed.get("source") == "git",
                },
            )
        except (ValueError, StateConflictError) as exc:
            reason = f"The node pushed, but the Broker could not adopt the import: {exc}"
            return "FAILED", {
                **result, "status": "FAILED", "summary": reason[:500],
                "refusal": {"code": "adopt_failed", "reason": reason[:1000]},
            }
        return "PASSED", {**result, "imported": True}

    def _mark_node_imports_alive(self, conn: Any, node_id: str, diag_ids: list[str], now_ts: float) -> None:
        """The node says it is still running these: not a lost dispatch to hand out again, nor a silent node."""
        marks = ",".join("?" * len(diag_ids))
        conn.execute(
            f"UPDATE node_diagnostics SET dispatched_at = ? WHERE node_id = ? AND status = 'RUNNING'"
            f" AND kind IN ({_KINDS_SQL}) AND diag_id IN ({marks})",
            (now_ts, node_id, *diag_ids),
        )

    def reap_node_imports(self, *, now_ts: float | None = None) -> None:
        """Fail import operations a node never took up, went silent on, or never finished, so Studio stops
        waiting on them. A node running one says so on every sync, which keeps it alive however long it takes."""
        now = time.time() if now_ts is None else now_ts
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT diag_id, node_id, kind, status, created_at, dispatched_at FROM node_diagnostics"
                f" WHERE kind IN ({_KINDS_SQL}) AND status IN ('PENDING', 'RUNNING')"
            ).fetchall()
            for row in rows:
                created = _utc_timestamp(row["created_at"])
                if created is None:
                    continue
                minutes = IMPORT_OPERATION_DEADLINE_SEC // 60
                if row["status"] == "PENDING" and now - created >= IMPORT_OPERATION_DEADLINE_SEC:
                    reason = f"No answer from node '{row['node_id']}' within {minutes} minutes"
                elif row["status"] == "RUNNING" and now - (row["dispatched_at"] or created) >= IMPORT_OPERATION_DEADLINE_SEC:
                    reason = f"Node '{row['node_id']}' has not been heard from for {minutes} minutes"
                elif now - created >= IMPORT_OPERATION_MAX_SEC:
                    reason = f"Node '{row['node_id']}' did not finish within {IMPORT_OPERATION_MAX_SEC // 3600} hours"
                else:
                    continue
                result = {"status": "FAILED", "summary": reason, "checks": [], "refusal": {"code": "no_answer", "reason": reason}}
                conn.execute(
                    "UPDATE node_diagnostics SET status = 'FAILED', result_json = ?, finished_at = ? WHERE diag_id = ?",
                    (self.storage.dumps(result), utc_now_iso(), row["diag_id"]),
                )
                events.append(self._emit_event(
                    conn=conn, event_type="node.diagnostic_completed", severity="WARN", project_id="_global",
                    actor_kind="broker", actor_id="diagnostics", summary=reason,
                    payload={"diag_id": row["diag_id"], "node_id": row["node_id"], "kind": row["kind"], "status": "FAILED"},
                ))
        self._broadcast_events(events)

    def project_node_import(self, project_id: str) -> dict[str, Any] | None:
        """B129: the project's latest import from a node while the operator still needs to see it.

        That is while it is waiting or pushing, or after it failed; None once it succeeded. The card and inspector
        show this instead of looking imported the moment the dialog closes.
        """
        row = self.storage.query_one(
            "SELECT diag_id, node_id, status, payload_json, result_json, created_at FROM node_diagnostics "
            "WHERE kind = 'import_push' AND json_extract(payload_json, '$.project_id') = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_id,),
        )
        if row is None or row["status"] == "PASSED":
            return None
        payload = self.storage.loads(row["payload_json"], {}) or {}
        result = None
        if row["status"] == "FAILED":
            # Only what says why (this rides on every project listing): the refusal, the summary, the check details.
            full = self.storage.loads(row["result_json"], {}) or {}
            result = {
                "refusal": full.get("refusal") if isinstance(full.get("refusal"), dict) else None,
                "summary": str(full.get("summary") or "")[:500],
                "checks": [{"detail": str(c.get("detail") or "")[:300]} for c in (full.get("checks") or [])[:5]
                           if isinstance(c, dict)],
            }
        return {
            "diag_id": row["diag_id"], "node_id": row["node_id"], "status": row["status"],
            "path": str(payload.get("path") or ""), "commit": str(payload.get("commit") or ""),
            "branch": str(payload.get("branch") or ""), "started_at": row["created_at"], "result": result,
        }

    def project_node_source(self, project_id: str) -> dict[str, Any] | None:
        return self.storage.query_one("SELECT * FROM project_node_sources WHERE project_id = ?", (project_id,))
