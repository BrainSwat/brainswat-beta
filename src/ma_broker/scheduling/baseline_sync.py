"""B136: "Sync" brings the project's baseline (the newest commit of where its code came from) into the integration
branch, whatever that source is: the main branch of a repository on the Broker's machine, the upstream branch, a
node's repository, or a fresh snapshot of a plain folder.

`bring_baseline_in` decides how, from git alone:

- the integration branch already contains the commit: nothing to do;
- the integration branch has nothing of its own since: fast-forward (`fast_forward_integration`, unchanged);
- both moved: merge, as an accepted task is merged (`ma_git.integration_merger.accept_and_merge_branch`, the same
  clone, identity and refusal of protected targets). A project with post-merge verification commands
  (`post_merge_verification.commands`, the rule a task merge follows) gets the merge staged and verified on a Worker
  through the same `verify_merge` diagnostic first, and the integration branch moves by compare-and-swap only on a
  pass; without them the merge goes straight in and is recorded as not verified;
- the merge conflicts: nothing changes. The commit stays pinned under `agent/<project>/_sync/<sha>` and the operator
  may dispatch a CONFLICT_RESOLVE task for it (`dispatch_sync_conflict_task`); the Worker starts that merge in the
  task's worktree (the `merge_base_update` continuation of F20) and the task is reviewed and accepted as any other.

Nothing here writes the source, the upstream or a protected branch (invariant 3); every merge check is bounded by
its deadline (invariant 7, `reap_sync_checks`).

A project with several sources syncs through `sync_sources` (`scheduling/source_items.py`), which makes one commit of
all of them and brings it in here; its `folder` then names every source's commit, recorded where a folder's is.
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from typing import Any

from ma_core.config import utc_now_iso
from ma_git.integration_merger import accept_and_merge_branch, advance_branch, delete_branch

from ma_broker.scheduling.common import TERMINAL_TASK_STATUSES, PolicyViolationError, StateConflictError
from ma_broker.scheduling.lifecycle import OPEN_RUN_STATUSES
from ma_broker.scheduling.merge_checks import (
    DEFAULT_COMMAND_TIMEOUT_SEC, DEFAULT_PREPARE_TIMEOUT_SEC, MERGE_CHECK_GRACE_SEC, stage_branch_for,
)

SCOPE_PATHS_MAX = 50  # task-spec.schema.json: scope.paths maxItems
DIFF_LINES_MARGIN = 2000


def sync_pin_branch(project_id: str, commit: str) -> str:
    """Where a baseline commit waits to be merged: under the Worker fetch prefix `agent/<project>/`, like a merge
    check's staging branch, so a conflict task's Worker can fetch it; no lease names it, so no Worker may push it."""
    return f"agent/{project_id}/_sync/{commit[:12]}"


def post_merge_commands(project_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """What a task merge of this project is verified with before the integration branch moves (B22). A sync has no
    task commands of its own, so only the project's."""
    return [dict(c) for c in (project_cfg.get("post_merge_verification") or {}).get("commands") or []]


class BaselineSyncMixin:
    # ------------------------------------------------------------------ git helpers

    def _bare_git(self, project_id: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "--no-replace-objects", "--git-dir", str(self.config.bare_repos_dir / f"{project_id}.git"), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )

    def _is_ancestor(self, project_id: str, older: str, newer: str) -> bool:
        return self._bare_git(project_id, "merge-base", "--is-ancestor", older, newer).returncode == 0

    def _count_commits(self, project_id: str, span: str) -> int | None:
        counted = self._bare_git(project_id, "rev-list", "--count", span)
        return int(counted.stdout.strip() or 0) if counted.returncode == 0 else None

    def baseline_counts(self, project_id: str, baseline: str | None) -> dict[str, int | None]:
        """`behind`: commits of the baseline the integration branch lacks; `ahead`: commits of the integration branch
        the baseline lacks (what Deliver would bring there): none when both hold the same files, as after somebody
        squashed a result into the baseline. None when git cannot tell."""
        project = self.get_project(project_id)
        integration = project["integration_commit"] if project else None
        if not integration or not baseline:
            return {"behind": None, "ahead": None}
        trees = self._bare_git(project_id, "rev-parse", f"{baseline}^{{tree}}", f"{integration}^{{tree}}").stdout.split()
        same = len(trees) == 2 and trees[0] == trees[1]
        return {
            "behind": self._count_commits(project_id, f"{integration}..{baseline}"),
            "ahead": 0 if same else self._count_commits(project_id, f"{baseline}..{integration}"),
        }

    def _changed_files(self, project_id: str, base: str, commit: str) -> tuple[list[str], int]:
        """Files `commit` changed since `base`, and how many lines (for the conflict task's diff-size limit)."""
        listed = self._bare_git(project_id, "diff", "--numstat", "--no-renames", "-z", base, commit)
        files: list[str] = []
        lines = 0
        for entry in listed.stdout.split("\0"):
            parts = entry.split("\t", 2)
            if len(parts) != 3 or not parts[2]:
                continue
            files.append(parts[2])
            lines += sum(int(n) for n in parts[:2] if n.isdigit())
        return files, lines

    # ------------------------------------------------------------------ bringing a commit in

    def bring_baseline_in(
        self, project_id: str, commit: str, *, kind: str, label: str, actor_id: str = "operator",
        folder: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Bring `commit` (in the project's bare repository) into the integration branch: nothing, a fast-forward, a
        merge (verified first when the project verifies task merges), or nothing because it conflicts. `label` names
        the baseline in the operator's words ("main of /src/shop"); `folder` ({"kind", "node_id"?}) marks a snapshot of
        a plain folder, whose recorded commit then advances to it, or ({"kind": "several", "made_at", "sources"}) a
        sync commit of several sources. Returns `{"outcome": ...}`."""
        project = self.get_project(project_id)
        if not project:
            raise ValueError(f"Project '{project_id}' not found")
        resolved = self._bare_git(project_id, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}")
        if resolved.returncode:
            raise ValueError(f"Commit '{commit}' is not in the project's repository")
        commit = resolved.stdout.strip()
        old = project["integration_commit"]
        if not old:
            raise StateConflictError(f"Project '{project_id}' has no code yet")
        base = {"kind": kind, "label": label, "baseline_commit": commit, "old_commit": old}
        bare = self.config.bare_repos_dir / f"{project_id}.git"
        if self._is_ancestor(project_id, commit, old):
            self._record_folder_commit(project_id, folder, commit)
            delete_branch(bare, sync_pin_branch(project_id, commit))
            return {**base, "outcome": "up_to_date", "integration_commit": old}
        if self._is_ancestor(project_id, old, commit):
            if (folder or {}).get("kind") == "several":
                moved = self._fast_forward_to_sync(project_id, commit, old=old, folder=folder, label=label, actor_id=actor_id)
            else:
                moved = self.fast_forward_integration(project_id, commit, actor_id)
                self._record_folder_commit(project_id, folder, commit)
            delete_branch(bare, sync_pin_branch(project_id, commit))
            return {**base, "outcome": "fast_forward", "integration_commit": moved["integration_commit"],
                    "commits": self._count_commits(project_id, f"{old}..{commit}")}
        return self._merge_baseline(project_id, commit, kind=kind, label=label, actor_id=actor_id, folder=folder)

    def _fast_forward_to_sync(
        self, project_id: str, commit: str, *, old: str, folder: dict[str, Any], label: str, actor_id: str,
    ) -> dict[str, Any]:
        """`fast_forward_integration` for a sync commit of several sources: what was taken of each is recorded in the
        transaction that moves the branch."""
        bare = self.config.bare_repos_dir / f"{project_id}.git"
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")  # serialize with accepts, fast-forwards and imports
            project = self.get_project(project_id)
            git_cfg = project["config"]["git"]
            branch = git_cfg.get("integration_branch", "agent/integration").removeprefix("refs/heads/")
            protected = {name.removeprefix("refs/heads/").casefold() for name in git_cfg.get("protected_branches", [])}
            if branch.casefold() in protected | {"main", "master"}:
                raise StateConflictError(f"Integration target '{branch}' is protected")
            if project["integration_commit"] != old or not advance_branch(bare, branch, commit, old):
                raise StateConflictError(f"The integration branch '{branch}' does not match the recorded commit")
            try:
                conn.execute(
                    "UPDATE projects SET integration_commit = ?, updated_at = ? WHERE project_id = ?",
                    (commit, utc_now_iso(), project_id),
                )
                self._record_folder_commit_in_tx(conn, project_id, folder, commit)
                event = self._emit_event(
                    conn=conn, event_type="integration.synced", severity="INFO", project_id=project_id,
                    actor_kind="human", actor_id=actor_id,
                    summary=f"Fast-forwarded '{branch}' from {old[:8]} to {commit[:8]}: {label}"[:500],
                    payload={"direction": "baseline", "outcome": "fast_forward", "old_commit": old, "new_commit": commit},
                )
                conn.commit()
            except Exception:
                advance_branch(bare, branch, old, commit)
                raise
        self._broadcast_events([event], project_id)
        self.last_source_sync(project_id)
        return {"integration_commit": commit}

    def _merge_baseline(
        self, project_id: str, commit: str, *, kind: str, label: str, actor_id: str, folder: dict[str, Any] | None,
    ) -> dict[str, Any]:
        sync_id = f"sync-{uuid.uuid4().hex[:10]}"
        pin = sync_pin_branch(project_id, commit)
        pinned = self._bare_git(project_id, "update-ref", "--no-deref", f"refs/heads/{pin}", commit)
        if pinned.returncode:
            raise StateConflictError(f"Could not keep the commit under '{pin}': {pinned.stderr.strip()[-200:]}")
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")  # serialize with accepts, fast-forwards and imports
            project = self.get_project(project_id)
            git_cfg = project["config"]["git"]
            integration_branch = git_cfg.get("integration_branch", "agent/integration").removeprefix("refs/heads/")
            protected = git_cfg.get("protected_branches", ["main", "master"])
            old = project["integration_commit"]
            head = self._bare_git(project_id, "show-ref", "--verify", "--hash", f"refs/heads/{integration_branch}")
            if head.returncode or head.stdout.strip() != old:
                raise StateConflictError(f"The integration branch '{integration_branch}' does not match the recorded commit")
            commands = post_merge_commands(project["config"])
            stage = stage_branch_for(project_id, sync_id) if commands else None
            outcome = accept_and_merge_branch(
                remote_clones_dir=self.config.remote_clones_dir,
                bare_repo_path=self.config.bare_repos_dir / f"{project_id}.git",
                project_id=project_id, task_branch=pin, task_id=sync_id, agent_id=actor_id,
                title=f"Merge {label} ({commit[:8]}) into {integration_branch}",
                integration_branch=integration_branch, protected_branches=protected,
                merge_strategy="merge-no-ff", stage_ref=stage,
            )
            row = {
                "sync_id": sync_id, "project_id": project_id, "kind": kind, "label": label[:300],
                "baseline_commit": commit, "pin_branch": pin, "base_commit": old,
                "folder_json": json.dumps(folder) if folder else None, "created_at": utc_now_iso(),
            }
            result: dict[str, Any] = {
                "kind": kind, "label": label, "baseline_commit": commit, "old_commit": old, "sync_id": sync_id,
            }
            if not outcome.merged:
                files = list(outcome.conflict_files)
                if not files:
                    raise StateConflictError(f"Could not merge {commit[:8]} into '{integration_branch}': "
                                             f"{(outcome.error_message or '')[:300]}")
                # Syncing again before the same commit is taken in keeps the one conflict (and its task, if any).
                same = conn.execute(
                    "SELECT sync_id FROM baseline_syncs WHERE project_id = ? AND baseline_commit = ? AND status = 'CONFLICT'"
                    " ORDER BY created_at DESC, rowid DESC LIMIT 1", (project_id, commit),
                ).fetchone()
                if same:
                    sync_id = result["sync_id"] = same[0]
                else:
                    self._insert_sync_in_tx(conn, {**row, "status": "CONFLICT", "result_json": json.dumps({"files": files})})
                events.append(self._emit_event(
                    conn=conn, event_type="integration.synced", severity="WARN", project_id=project_id,
                    actor_kind="human", actor_id=actor_id,
                    summary=f"{label} ({commit[:8]}) conflicts with '{integration_branch}' in {', '.join(files[:5])}; "
                    "nothing was changed",
                    payload={"direction": "baseline", "outcome": "conflict", "sync_id": sync_id,
                             "baseline_commit": commit, "conflict_files": files[:50]},
                ))
                result.update(outcome="conflict", conflict_files=files, integration_commit=old, pin_branch=pin)
            elif stage:
                result.update(self._start_sync_check_in_tx(
                    conn, row=row, project=project, stage=stage, candidate=outcome.integration_commit,
                    base=outcome.base_commit, commands=commands, events=events, actor_id=actor_id,
                ))
            else:
                new = outcome.integration_commit
                conn.execute(
                    "UPDATE projects SET integration_commit = ?, updated_at = ? WHERE project_id = ?",
                    (new, utc_now_iso(), project_id),
                )
                self._insert_sync_in_tx(conn, {**row, "status": "MERGED", "candidate_commit": new,
                                               "finished_at": utc_now_iso()})
                if folder:
                    self._record_folder_commit_in_tx(conn, project_id, folder, commit)
                events.append(self._emit_event(
                    conn=conn, event_type="integration.synced", severity="INFO", project_id=project_id,
                    actor_kind="human", actor_id=actor_id,
                    summary=f"Merged {label} ({commit[:8]}) into '{integration_branch}' at {new[:8]}; not verified: "
                    "the project has no post-merge verification commands",
                    payload={"direction": "baseline", "outcome": "merged", "verified": False, "sync_id": sync_id,
                             "old_commit": old, "new_commit": new, "baseline_commit": commit},
                ))
                result.update(outcome="merged", verified=False, integration_commit=new)
        self._broadcast_events(events, project_id)
        self._flush_merge_signals()
        if result["outcome"] in ("merged", "not_verified"):
            delete_branch(self.config.bare_repos_dir / f"{project_id}.git", pin)
        if kind == "several":
            self.last_source_sync(project_id)
        return result

    def _insert_sync_in_tx(self, conn, row: dict[str, Any]) -> None:
        columns = ", ".join(row)
        conn.execute(
            f"INSERT INTO baseline_syncs ({columns}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()),
        )

    def _start_sync_check_in_tx(
        self, conn, *, row: dict[str, Any], project: dict[str, Any], stage: str, candidate: str, base: str,
        commands: list[dict[str, Any]], events: list[dict[str, Any]], actor_id: str,
    ) -> dict[str, Any]:
        """Hand the staged merge to a Worker exactly as a task's merge check does (B22): same diagnostic, the project's
        post-merge commands and prepare commands, the same node choice and deadline."""
        project_id = project["project_id"]
        prepare = project["config"].get("prepare_commands") or []
        node_id = self._merge_check_fallback_node(conn, require_prepare=bool(prepare))
        if not node_id:
            delete_branch(self.config.bare_repos_dir / f"{project_id}.git", stage)
            needs = " that runs project prepare commands" if prepare else ""
            summary = f"No online Worker node{needs} to verify the merge; the integration branch did not move"
            self._insert_sync_in_tx(conn, {**row, "status": "ERROR", "finished_at": utc_now_iso(),
                                           "result_json": json.dumps({"summary": summary})})
            return {"outcome": "not_verified", "reason": summary, "integration_commit": row["base_commit"]}
        deadline = time.time() + MERGE_CHECK_GRACE_SEC + sum(
            int(c.get("timeout_sec") or DEFAULT_COMMAND_TIMEOUT_SEC) for c in commands
        ) + sum(int(c.get("timeout_sec") or DEFAULT_PREPARE_TIMEOUT_SEC) for c in prepare)
        diag_id = f"diag-{uuid.uuid4().hex[:10]}"
        payload = {
            "check_id": row["sync_id"], "project_id": project_id, "task_id": row["sync_id"], "attempt_no": 1,
            "branch": stage, "commit": candidate, "commands": commands,
            **({"project_prepare_commands": prepare} if prepare else {}),
        }
        conn.execute(
            "INSERT INTO node_diagnostics (diag_id, node_id, agent_id, kind, status, payload_json, created_at)"
            " VALUES (?, ?, NULL, 'verify_merge', 'PENDING', ?, ?)",
            (diag_id, node_id, self.storage.dumps(payload), utc_now_iso()),
        )
        self._insert_sync_in_tx(conn, {
            **row, "status": "VERIFYING", "base_commit": base, "candidate_commit": candidate, "stage_branch": stage,
            "node_id": node_id, "diag_id": diag_id, "deadline_ts": deadline,
        })
        events.append(self._emit_event(
            conn=conn, event_type="integration.synced", severity="INFO", project_id=project_id,
            actor_kind="human", actor_id=actor_id,
            summary=f"Merged {row['label']} ({row['baseline_commit'][:8]}) on a staging branch; verifying it on "
            f"'{node_id}' before the integration branch moves",
            payload={"direction": "baseline", "outcome": "verifying", "sync_id": row["sync_id"], "diag_id": diag_id},
        ))
        self._pending_merge_signals.append((node_id, diag_id))
        return {"outcome": "verifying", "diag_id": diag_id, "node_id": node_id, "integration_commit": base}

    def complete_sync_check(self, *, diag_id: str, result: dict[str, Any]) -> None:
        """A Worker's `verify_merge` result for a staged sync merge: advance the integration branch on a pass
        (compare-and-swap, as for a task), otherwise leave it."""
        events: list[dict[str, Any]] = []
        project_id = None
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM baseline_syncs WHERE diag_id = ? AND status = 'VERIFYING'", (diag_id,),
            ).fetchone()
            if not row:
                return  # a merge check's or a closing check's result, or one already reaped
            project_id = row["project_id"]
            self._end_sync_check_in_tx(conn, row, result, events)
        self._broadcast_events(events, project_id)
        if row["kind"] == "several":
            self.last_source_sync(project_id)

    def _end_sync_check_in_tx(self, conn, row, result: dict[str, Any], events: list[dict[str, Any]]) -> None:
        project_id = row["project_id"]
        bare = self.config.bare_repos_dir / f"{project_id}.git"
        checks = list(result.get("checks") or [])
        failed = [
            {"name": c.get("name"), "exit_code": c.get("exit_code"), "detail": str(c.get("detail") or "")[-300:]}
            for c in checks if not c.get("passed") and c.get("exit_code", 0) is not None
        ]
        now = utc_now_iso()

        def close(status: str, outcome: dict[str, Any], summary: str, severity: str = "WARN", verified: int = 0) -> None:
            conn.execute(
                "UPDATE baseline_syncs SET status = ?, verified = ?, result_json = ?, finished_at = ? WHERE sync_id = ?",
                (status, verified, self.storage.dumps(outcome), now, row["sync_id"]),
            )
            delete_branch(bare, row["stage_branch"])
            events.append(self._emit_event(
                conn=conn, event_type="integration.synced", severity=severity, project_id=project_id,
                actor_kind="broker", actor_id="merge-check", summary=summary[:500],
                payload={"direction": "baseline", "outcome": status.lower(), "sync_id": row["sync_id"], **outcome},
            ))

        if result.get("environment_error") or result.get("timed_out"):
            reason = str(result.get("environment_error") or result.get("summary") or "")[:500]
            close("ERROR", {"summary": reason}, f"The merge of {row['label']} could not be verified: {reason}; the "
                  "integration branch did not move")
            return
        if str(result.get("status", "")).upper() != "PASSED":
            names = ", ".join(str(f["name"]) for f in failed) or "verification"
            close("FAILED", {"failed_checks": failed}, f"The merge of {row['label']} ({row['baseline_commit'][:8]}) "
                  f"failed post-merge verification ({names}); the integration branch did not move")
            return
        project = self.get_project(project_id)
        branch = project["config"]["git"].get("integration_branch", "agent/integration")
        if project["integration_commit"] != row["base_commit"] or not advance_branch(
            bare, branch, row["candidate_commit"], row["base_commit"],
        ):
            close("FAILED", {"summary": "integration branch moved"}, f"The integration branch moved while the merge of "
                  f"{row['label']} was verified; nothing was changed. Sync again.")
            return
        conn.execute(
            "UPDATE projects SET integration_commit = ?, updated_at = ? WHERE project_id = ?",
            (row["candidate_commit"], now, project_id),
        )
        if row["folder_json"]:
            self._record_folder_commit_in_tx(conn, project_id, json.loads(row["folder_json"]), row["baseline_commit"])
        close("MERGED", {"checks": [c.get("name") for c in checks], "old_commit": row["base_commit"],
                         "new_commit": row["candidate_commit"]},
              f"Merged {row['label']} ({row['baseline_commit'][:8]}) into '{branch}' at {row['candidate_commit'][:8]}; "
              "post-merge verification passed", severity="INFO", verified=1)
        delete_branch(bare, row["pin_branch"])

    def reap_sync_checks(self, *, now_ts: float | None = None) -> None:
        """Bound every sync merge check (invariant 7): no result by its deadline and the integration branch stays."""
        current = now_ts if now_ts is not None else time.time()
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute(
                "SELECT * FROM baseline_syncs WHERE status = 'VERIFYING' AND deadline_ts < ?", (current,),
            ).fetchall():
                conn.execute(
                    "UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE diag_id = ? "
                    "AND status IN ('PENDING', 'RUNNING')", (utc_now_iso(), row["diag_id"]),
                )
                self._end_sync_check_in_tx(conn, row, {
                    "timed_out": True, "summary": f"No result from node '{row['node_id']}' before the deadline",
                }, events)
        for event in events:
            self._broadcast_events([event], event.get("project_id"))

    # ------------------------------------------------------------------ plain folders

    def _record_folder_commit(self, project_id: str, folder: dict[str, Any] | None, commit: str) -> None:
        if not folder:
            return
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._record_folder_commit_in_tx(conn, project_id, folder, commit)
        if folder.get("kind") == "several":
            self.last_source_sync(project_id)

    def _record_folder_commit_in_tx(self, conn, project_id: str, folder: dict[str, Any], commit: str) -> None:
        """The folder holds `commit` and the integration branch contains it: the next snapshot builds on it, and the
        next write-back deletes only what the project removed after it."""
        if folder.get("kind") == "several":
            self._record_sync_in_tx(conn, project_id, folder, commit)
        elif folder.get("kind") == "node_dir":
            conn.execute(
                'UPDATE project_node_sources SET "commit" = ? WHERE project_id = ? AND node_id = ?',
                (commit, project_id, folder.get("node_id")),
            )
        else:
            conn.execute(
                'UPDATE project_sources SET "commit" = ? WHERE project_id = ? AND kind = \'local_dir\'',
                (commit, project_id),
            )

    def settle_baseline_syncs(self, project_id: str) -> None:
        """Conflicts the integration branch has since taken in (their task was accepted) are RESOLVED: their pin goes,
        and a folder snapshot among them becomes the folder's recorded commit. Called when the project's sync plan is
        read and before a sync; no timer."""
        project = self.get_project(project_id)
        if not project or not project["integration_commit"]:
            return
        integration = project["integration_commit"]
        rows = self.storage.query_all(
            "SELECT * FROM baseline_syncs WHERE project_id = ? AND status = 'CONFLICT' ORDER BY created_at, rowid",
            (project_id,),
        )
        settled = [row for row in rows if self._is_ancestor(project_id, row["baseline_commit"], integration)]
        if not settled:
            self.drop_past_source_conflicts(project_id)
            return
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in settled:
                conn.execute(
                    "UPDATE baseline_syncs SET status = 'RESOLVED', finished_at = ? WHERE sync_id = ? AND status = 'CONFLICT'",
                    (utc_now_iso(), row["sync_id"]),
                )
                if row["folder_json"]:
                    self._record_folder_commit_in_tx(conn, project_id, json.loads(row["folder_json"]), row["baseline_commit"])
        for row in settled:
            delete_branch(self.config.bare_repos_dir / f"{project_id}.git", row["pin_branch"])
        if any(row["kind"] == "several" for row in settled):
            self.last_source_sync(project_id)
        self.drop_past_source_conflicts(project_id)

    def drop_past_source_conflicts(self, project_id: str, *, nothing_new: str | None = None) -> None:
        """Conflicts of a project of several sources that no longer say anything are SUPERSEDED: a later sync took every
        source as it is now, or each source is again what was taken in, because the operator undid the change there
        (`nothing_new`: when the sources were looked at; a conflict found since then stays). A sync commit does not descend from an earlier one that conflicted, so the ancestor test of
        `settle_baseline_syncs` never sees either. One whose task is still at work is left alone."""
        rows = self.storage.query_all(
            "SELECT s.*, t.status AS task_status FROM baseline_syncs s LEFT JOIN tasks t ON t.task_id = s.task_id"
            " WHERE s.project_id = ? AND s.kind = 'several' AND s.status = 'CONFLICT'", (project_id,),
        )
        last = self.storage.query_one("SELECT recorded_at FROM project_sources WHERE project_id = ?", (project_id,))

        def made_at(row: dict[str, Any]) -> str:
            return (self.storage.loads(row["folder_json"], {}) or {}).get("made_at") or row["created_at"]

        past = [
            row for row in rows
            if (row["task_status"] is None or row["task_status"] in TERMINAL_TASK_STATUSES)
            and ((nothing_new and row["created_at"] <= nothing_new) or (last and made_at(row) < last["recorded_at"]))
        ]
        for row in past:
            with self.storage.transaction() as conn:
                dropped = conn.execute(
                    "UPDATE baseline_syncs SET status = 'SUPERSEDED', finished_at = ? WHERE sync_id = ?"
                    " AND status = 'CONFLICT' AND task_id IS ?", (utc_now_iso(), row["sync_id"], row["task_id"]),
                ).rowcount
            if dropped:
                delete_branch(self.config.bare_repos_dir / f"{project_id}.git", row["pin_branch"])

    def latest_open_sync(self, project_id: str) -> dict[str, Any] | None:
        """The project's sync that still needs the operator or a Worker: a merge being verified, or a conflict not
        yet taken in (with its task, once dispatched). None otherwise."""
        row = self.storage.query_one(
            "SELECT * FROM baseline_syncs WHERE project_id = ? AND status IN ('VERIFYING', 'CONFLICT')"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_id,),
        )
        if not row:
            return None
        return self._sync_view(row)

    def get_baseline_sync(self, project_id: str, sync_id: str) -> dict[str, Any] | None:
        row = self.storage.query_one(
            "SELECT * FROM baseline_syncs WHERE project_id = ? AND sync_id = ?", (project_id, sync_id),
        )
        return self._sync_view(row) if row else None

    def _sync_view(self, row: dict[str, Any]) -> dict[str, Any]:
        result = self.storage.loads(row.get("result_json"), {}) or {}
        view = {key: row[key] for key in (
            "sync_id", "kind", "label", "baseline_commit", "status", "node_id", "diag_id", "task_id", "created_at",
            "finished_at",
        )}
        view["verified"] = bool(row["verified"])
        view["conflict_files"] = list(result.get("files") or [])
        for key in ("summary", "failed_checks", "new_commit"):
            if result.get(key):
                view[key] = result[key]
        if row["task_id"]:
            task = self.storage.query_one("SELECT status, run_id FROM tasks WHERE task_id = ?", (row["task_id"],))
            view["task"] = {"task_id": row["task_id"], "status": task["status"] if task else None,
                            "run_id": task["run_id"] if task else None}
        return view

    # ------------------------------------------------------------------ the conflict task

    def sync_conflict_agents(self, project_id: str) -> list[str]:
        """Agents a conflict task may go to: registered executors on the canvas that governs the project (any, when no
        canvas does) that the Broker's own dispatch check (`_check_topology_access`, the one a submitted task meets)
        lets write the project's worktree."""
        executors = sorted({
            executor["agent_id"] for worker in self.list_workers(include_offline=True)
            for executor in (worker.get("executors") or []) if executor.get("agent_id")
        })
        policy = self.get_topology_policy(project_id) or {}
        allowed = []
        for agent in executors:
            if policy and agent not in (policy.get("agent_access") or {}):
                continue  # another project's agent, or one that is on no canvas
            probe = {"target_agent": agent, "sandbox_mode": "workspace-write", "task_type": "CONFLICT_RESOLVE"}
            try:
                self._check_topology_access(project_id, probe, policy)
            except PolicyViolationError:
                continue
            allowed.append(agent)
        return allowed

    def dispatch_sync_conflict_task(
        self, project_id: str, sync_id: str, *, target_agent: str, run_id: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch the CONFLICT_RESOLVE task for a sync that conflicted, after the operator confirmed it. The task's
        Worker starts the merge of the pinned commit in its worktree; the executor resolves it; the project's default
        verification commands decide (invariant 2: none, no task). Accepting it brings the commit in."""
        project = self.get_project(project_id)
        if not project:
            raise LookupError(f"Project '{project_id}' not found")
        commands = [dict(c) for c in project["config"].get("default_verification_commands") or []]
        if not commands:
            raise ValueError(
                "The project has no default verification commands, so nothing could check the resolved merge. Add "
                "them in the project's Settings first."
            )
        self.settle_baseline_syncs(project_id)
        row = self.storage.query_one(
            "SELECT * FROM baseline_syncs WHERE project_id = ? AND sync_id = ?", (project_id, sync_id),
        )
        if not row:
            raise LookupError(f"Sync '{sync_id}' not found")
        if row["status"] != "CONFLICT":
            raise StateConflictError(f"Sync '{sync_id}' is {row['status']}; only a conflict gets a resolution task")
        if row["task_id"]:
            task = self.storage.query_one("SELECT status FROM tasks WHERE task_id = ?", (row["task_id"],))
            if task and task["status"] not in TERMINAL_TASK_STATUSES:
                raise StateConflictError(f"Task '{row['task_id']}' is already resolving this conflict")
        if target_agent not in self.sync_conflict_agents(project_id):
            raise ValueError(f"'{target_agent}' may not write this project's code on the canvas that governs it")
        commit, pin = row["baseline_commit"], row["pin_branch"]
        if self._bare_git(project_id, "rev-parse", "--verify", "--quiet", f"refs/heads/{pin}").stdout.strip() != commit:
            self._bare_git(project_id, "update-ref", "--no-deref", f"refs/heads/{pin}", commit)
        files = list((self.storage.loads(row["result_json"], {}) or {}).get("files") or [])
        git_cfg = project["config"]["git"]
        integration_branch = git_cfg.get("integration_branch", "agent/integration").removeprefix("refs/heads/")
        integration = project["integration_commit"]
        merge_base = self._bare_git(project_id, "merge-base", integration, commit).stdout.strip() or integration
        changed, lines = self._changed_files(project_id, merge_base, commit)
        # The merge brings every file the baseline changed, not only the conflicting ones: in scope too when they fit.
        scope = sorted(set(files) | set(changed))
        scope = scope if len(scope) <= SCOPE_PATHS_MAX else sorted(files)[:SCOPE_PATHS_MAX]
        if run_id:
            run = self.get_run(run_id)
            if not run or run["project_id"] != project_id or run["status"] not in OPEN_RUN_STATUSES:
                raise StateConflictError(f"Run '{run_id}' is not an open run of project '{project_id}'")
        else:
            run_id = self.create_or_update_run(
                project_id=project_id, title=f"Merge {row['label']} into {integration_branch}"[:140],
                goal=f"Merge {commit} ({row['label']}) into the integration branch and resolve its conflicts.",
            )["run_id"]
        file_list = ", ".join(files[:20]) + (f" and {len(files) - 20} more" if len(files) > 20 else "")
        task_id = f"sync-{commit[:8]}-{uuid.uuid4().hex[:4]}"
        guard = int(project["config"].get("guardrails", {}).get("max_diff_lines_per_task", 2000))
        verification: dict[str, Any] = {"commands": commands}
        if lines + DIFF_LINES_MARGIN > guard:
            verification["max_diff_lines_override"] = lines + DIFF_LINES_MARGIN
        spec = {
            "schema_version": "1.0", "project_id": project_id, "run_id": run_id, "task_id": task_id,
            "title": f"Resolve the merge of {row['label']} ({commit[:8]})"[:140],
            "task_type": "CONFLICT_RESOLVE", "priority": 80, "target_agent": target_agent,
            "sandbox_mode": "workspace-write",
            "objective": {
                "summary": (
                    f"Merge {commit} ({row['label']}) into the integration branch '{integration_branch}'. The Worker "
                    f"has started that merge in your worktree; it conflicts in {file_list}. Resolve the listed "
                    "conflicts keeping both sides' intent: the integration branch's changes and the baseline's. Then "
                    "run the project's verification. Leave the merge uncommitted for the Worker."
                )[:7500],
                "acceptance_criteria": [
                    f"The worktree's merge of {commit[:12]} is complete: no conflict markers and no unmerged files",
                    "Both sides' changes are kept where they do not contradict; where they do, the choice is explained",
                    "The project's verification commands pass",
                ],
            },
            "scope": {"paths": scope},
            "verification": verification,
            "context_pack": {"conflict_context": {
                "source_branch": pin, "target_integration_commit": integration, "conflict_files": files[:200],
            }},
        }
        feedback = (
            f"Git has started merging {commit[:12]} ({row['label']}) into the integration branch in this worktree. "
            "Resolve the conflicts, keeping both sides' intent."
        )
        dag = self.submit_task_dag(
            project_id=project_id, run_id=run_id, tasks=[spec],
            retry_contexts={task_id: {"feedback": feedback,
                                      "merge_base_update": {"from_branch": pin, "from_commit": commit}}},
        )
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE baseline_syncs SET task_id = ? WHERE sync_id = ?", (task_id, sync_id))
        return {"project_id": project_id, "run_id": run_id, "task_id": task_id, "task": spec, "dag": dag}

    def is_sync_conflict_task(self, spec: dict[str, Any]) -> bool:
        """A CONFLICT_RESOLVE task that brings a sync's baseline in: accepting it must keep that commit (no squash)."""
        source = str(((spec.get("context_pack") or {}).get("conflict_context") or {}).get("source_branch") or "")
        return spec.get("task_type") == "CONFLICT_RESOLVE" and source.startswith(f"agent/{spec.get('project_id')}/_sync/")
