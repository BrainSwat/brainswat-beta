"""Project registry and topology-as-access policy."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.messages import tr
from ma_core.schemas import SchemaValidationError, validate_payload
from ma_git.git_http_gateway import init_bare_repo
from ma_git.integration_export import EXPORT_BRANCH, IntegrationExportError, export_integration as push_integration
from ma_worker import dir_import

from ma_broker.scheduling.baseline_sync import sync_pin_branch
from ma_broker.scheduling.common import PolicyViolationError, StateConflictError


logger = logging.getLogger(__name__)
IMPORT_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
MAIN_SYNC_BRANCH = "ops/main-sync"
SOURCE_KINDS = ("upstream", "local_dir", "node_dir", "push")
# Where the Broker keeps the snapshot repositories of plain directories on its own machine (as a Worker does in its
# own data directory), and the import.json whose "max_files" / "max_bytes" bound them; its "roots" do not apply here.
LOCAL_IMPORTS_DIR = "local_imports"
LOCAL_FETCH_TIMEOUT_SEC = 600  # a repository on a slow or disconnected drive must not hold an import forever


def _git_at(path: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", path, *args], capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False, env=dir_import._git_env(), stdin=subprocess.DEVNULL, timeout=60,
    )


def checked_out_branch(path: str) -> str | None:
    """The branch a repository has checked out, for an import that names none; None when `path` is a plain folder.
    Raises ValueError, in words for the operator, when there is nothing to import yet."""
    if not is_repository_at(path):
        return None
    branch = _git_at(path, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
    if _git_at(path, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").returncode:
        raise ValueError(tr("import.no_commits"))
    if not branch:
        raise ValueError(tr("import.detached"))
    return branch


def uncommitted_at(path: str) -> int:
    """How many changed or new files of a repository no commit holds: a project never sees those. 0 when git cannot tell."""
    try:  # reading the status must not refresh (write) the repository's index
        status = _git_at(path, "--no-optional-locks", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=normal")
    except (OSError, subprocess.TimeoutExpired):
        return 0
    return sum(1 for item in status.stdout.split("\0") if item) if status.returncode == 0 else 0


def is_repository_at(path: str) -> bool:
    """Whether git treats `path` itself as a repository: the top of a work tree, or a bare repository. A directory
    inside another repository's work tree is not (as for an import from a node). Raises ValueError for a `.git`
    git cannot read: such a directory is never copied as plain files."""
    try:
        top = dir_import.repository_top(path)
    except dir_import.ImportRefused as exc:
        raise ValueError(exc.reason) from None
    if top is not None:
        return os.path.normcase(top) == os.path.normcase(os.path.realpath(path))
    bare = _git_at(path, "rev-parse", "--is-bare-repository", "--absolute-git-dir")
    lines = bare.stdout.split("\n")
    return bare.returncode == 0 and lines[0].strip() == "true" and len(lines) > 1 and (
        os.path.normcase(os.path.realpath(lines[1].strip())) == os.path.normcase(os.path.realpath(path))
    )


def public_project_config(config: dict[str, Any]) -> dict[str, Any]:
    """The project config as views outside the scheduler get it: the Brain, Studio and the dashboard.

    A secret reference names where a secret lives (an environment variable or a file path), so it stays inside the
    Broker; a view only learns that one is configured. `get_project` keeps the stored config for the scheduler itself.
    """
    settings = config.get("github_pr")
    if not settings:
        return config
    shown = {key: value for key, value in settings.items() if key != "token_ref"}
    shown["token_ref_configured"] = bool(settings.get("token_ref"))
    return {**config, "github_pr": shown}


class ProjectsMixin:
    def register_project(self, project_cfg: dict[str, Any], *, seed_repo: bool = True) -> dict[str, Any]:
        try:
            validate_payload("project.schema.json", project_cfg)
        except SchemaValidationError as exc:
            if "github_pr" in str(exc):
                raise SchemaValidationError("Invalid github_pr settings. Use an env: or file: token_ref.") from None
            raise
        project_cfg = {"workspace": {"kind": "git"}, **project_cfg}
        project_id = project_cfg["project_id"]
        # Before the repository is created: a refused registration must leave nothing behind.
        self._refuse_deleted_project_id(project_id)
        git_cfg = project_cfg["git"]
        integration_branch = git_cfg.get("integration_branch", "agent/integration").removeprefix("refs/heads/")
        protected = git_cfg.get("protected_branches", ["main", "master"])
        default_branch = protected[0] if protected else "main"

        bare_path = init_bare_repo(
            self.config.bare_repos_dir,
            project_id,
            default_branch=default_branch,
            integration_branch=integration_branch,
            seed_initial_commit=seed_repo,
        )
        now = utc_now_iso()

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._refuse_deleted_project_id(project_id, conn)
            head_res = subprocess.run(
                ["git", "-C", str(bare_path), "show-ref", "--verify", "--hash", f"refs/heads/{integration_branch}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            integration_commit = head_res.stdout.strip() if head_res.returncode == 0 else None
            if self.source_items(project_id):
                self._refuse_one_source_settings(project_cfg)
            existing = conn.execute(
                "SELECT created_at FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            created_at = existing["created_at"] if existing else now
            conn.execute(
                """
                INSERT INTO projects (project_id, name, config_json, circuit_state, consecutive_failures, integration_commit, created_at, updated_at)
                VALUES (?, ?, ?, 'CLOSED', 0, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    name = excluded.name,
                    config_json = excluded.config_json,
                    integration_commit = COALESCE(excluded.integration_commit, projects.integration_commit),
                    updated_at = excluded.updated_at
                """,
                (project_id, project_cfg["name"], self.storage.dumps(project_cfg), integration_commit, created_at, now),
            )
        project = self.get_project(project_id)
        return {**project, "config": public_project_config(project["config"])}  # type: ignore[dict-item]

    def get_github_pr(self, project_id: str) -> dict[str, Any]:
        """The project's GitHub PR settings as they take effect, where its pull requests go (`target`, F67) and
        which token would open them (`credential`): no secret, no secret reference, and nothing from the network."""
        project = self.get_project(project_id)
        if not project:
            raise LookupError("Project not found")
        if self.source_items(project_id):
            raise StateConflictError(tr("sources.pr_per_source"))
        settings = project["config"].get("github_pr", {})
        target = self.pull_request_target(project)
        if not target["available"]:
            credential = None
        elif settings.get("token_ref"):
            credential = {"host": target["host"], "set": True, "source": "github_pr"}
        else:
            credential = self.upstream_credential_status(target["host"], project_id)
        return {"project_id": project_id, "github_pr": {
            "enabled": target["enabled"], "auto": settings.get("auto", False),
            "repository": settings.get("repository", ""), "token_ref_configured": bool(settings.get("token_ref")),
        }, "target": {key: target[key] for key in ("available", "reason", "from_upstream", "host", "repository", "base")},
            "credential": credential}

    def set_github_pr(self, project_id: str, settings: dict[str, Any]) -> dict[str, Any]:
        if self.source_items(project_id):
            raise StateConflictError(tr("sources.pr_per_source"))
        self._set_project_config_field(project_id, "github_pr", settings or None, clear=not settings)
        return self.get_github_pr(project_id)

    def set_post_merge_verification(self, project_id: str, settings: dict[str, Any] | None) -> dict[str, Any]:
        """Turn post-merge verification (B22) on with `settings`, or off with None. Operator only.

        It applies to accepts from now on; merge checks already queued or running keep their commands.
        """
        return self._set_project_config_field(
            project_id, "post_merge_verification", settings,
            clear=not settings or not (settings.get("commands") or settings.get("include_task_commands")),
        )

    def set_default_verification_commands(self, project_id: str, commands: list[dict[str, Any]]) -> dict[str, Any]:
        return self._set_project_config_field(
            project_id, "default_verification_commands", commands, clear=commands == [],
        )

    def set_land_verification_commands(self, project_id: str, commands: list[dict[str, Any]]) -> dict[str, Any]:
        return self._set_project_config_field(
            project_id, "land_verification_commands", commands, clear=commands == [],
        )

    def set_closing_check_node(self, project_id: str, node_id: str | None) -> dict[str, Any]:
        """B172: pin a project's closing check to a known, non-retired Worker node; empty/None restores Auto."""
        if node_id is not None and not isinstance(node_id, str):
            raise ValueError(tr("closing_check.node_invalid"))
        cleaned = (node_id or "").strip()
        if cleaned:
            row = self.storage.query_one(
                "SELECT w.node_id, a.retired_at FROM worker_nodes w "
                "LEFT JOIN node_admin a ON a.node_id = w.node_id "
                "WHERE w.node_id = ?",
                (cleaned,),
            )
            if not row:
                raise ValueError(tr("closing_check.node_unknown", node_id=cleaned))
            if row["retired_at"]:
                raise ValueError(tr("closing_check.node_retired", node_id=cleaned))
        return self._set_project_config_field(
            project_id, "closing_check_node_id", cleaned or None, clear=not cleaned,
        )

    def set_prepare_commands(self, project_id: str, commands: list[dict[str, Any]]) -> dict[str, Any]:
        """F59: commands that prepare the project's environment in each task worktree; [] clears them. Operator only.

        Every prepare command must pass, so a `required` flag (sent by the shared Studio command editor) is dropped.
        """
        if not isinstance(commands, list) or not all(isinstance(c, dict) for c in commands):
            raise ValueError("commands must be a list of objects")
        cleaned = [{k: v for k, v in command.items() if k != "required"} for command in commands]
        return self._set_project_config_field(project_id, "prepare_commands", cleaned, clear=cleaned == [])

    def set_scope_overlap_policy(self, project_id: str, policy: str) -> dict[str, Any]:
        """F30: 'queue' (default) or 'reject' for scopes that overlap another run's unfinished tasks."""
        if policy not in ("queue", "reject"):
            raise ValueError("scope_overlap_policy must be 'queue' or 'reject'")
        return self._set_project_config_field(project_id, "scope_overlap_policy", policy, clear=policy == "queue")

    def set_quota_policy(self, project_id: str, policy: Any) -> dict[str, Any]:
        """A task waits for its agent's quota: 'ask' shows it to the operator (default), 'move' gives it to a free
        agent (`move_quota_waits`), 'wait' does neither. In every case it goes on by itself after the reset."""
        if policy not in ("ask", "move", "wait"):
            raise ValueError("quota_policy must be 'ask', 'move' or 'wait'")
        return self._set_project_config_field(project_id, "quota_policy", policy, clear=policy == "ask")

    def set_cross_review(self, project_id: str, paths: list[str]) -> dict[str, Any]:
        """F31: path rules that require a passing REVIEW by another executor before merge; [] turns it off."""
        cleaned = [str(p).strip() for p in paths if str(p).strip()]
        return self._set_project_config_field(
            project_id, "cross_review", {"paths": cleaned} if cleaned else None, clear=not cleaned,
        )

    def set_run_duration_limit(self, project_id: str, seconds: int) -> dict[str, Any]:
        """How long a run of this project may take before it pauses (invariant 7). Applies to open runs at once."""
        result = self._set_project_config_field(
            project_id, "guardrails", {"max_run_duration_sec": int(seconds)}, clear=False,
        )
        return {"project_id": project_id, "max_run_duration_sec": result["guardrails"]["max_run_duration_sec"]}

    def set_default_task_timeout(self, project_id: str, seconds: int) -> dict[str, Any]:
        """Default timeout for tasks that do not set their own. Applies to tasks claimed after the change."""
        if isinstance(seconds, bool) or not isinstance(seconds, int):
            raise ValueError("'seconds' must be a whole number")
        result = self._set_project_config_field(
            project_id, "guardrails", {"default_task_timeout_sec": seconds}, clear=False,
        )
        return {
            "project_id": project_id,
            "default_task_timeout_sec": result["guardrails"]["default_task_timeout_sec"],
        }

    def copy_working_settings(self, from_project_id: str, project_id: str) -> None:
        """Take over how another project's team works: its quota policy, time limits and overlap policy. A setting the
        other project leaves at its default is left at the default here too. Settings about its code are not copied."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            source, target = (
                self.storage.loads(row["config_json"], {}) if row else None for row in (
                    conn.execute("SELECT config_json FROM projects WHERE project_id = ?", (pid,)).fetchone()
                    for pid in (from_project_id, project_id)
                )
            )
            if source is None or target is None:
                raise LookupError("Project not found")
            for key in ("quota_policy", "scope_overlap_policy"):
                target.pop(key, None)
                if key in source:
                    target[key] = source[key]
            limits = source.get("guardrails") or {}
            for key in ("max_run_duration_sec", "default_task_timeout_sec"):
                if key in limits:
                    target["guardrails"][key] = limits[key]
            validate_payload("project.schema.json", target)
            conn.execute(
                "UPDATE projects SET config_json = ?, updated_at = ? WHERE project_id = ?",
                (self.storage.dumps(target), utc_now_iso(), project_id),
            )

    def set_protected_paths(self, project_id: str, paths: list[str]) -> dict[str, Any]:
        """F57: path rules Brain-dispatched writable tasks may not touch; [] protects no files."""
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise ValueError("'paths' must be a list of strings")
        cleaned = [p.strip() for p in paths if p.strip()]
        result = self._set_project_config_field(
            project_id, "guardrails", {"protected_paths": cleaned}, clear=False,
        )
        return {"project_id": project_id, "protected_paths": result["guardrails"]["protected_paths"]}

    def _set_project_config_field(
        self, project_id: str, field: str, value: Any, *, clear: bool,
    ) -> dict[str, Any]:
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT config_json FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row:
                raise ValueError(f"Project '{project_id}' not found")
            cfg = self.storage.loads(row["config_json"], {})
            if field == "github_pr" and value and "token_ref" not in value:
                # The settings form never receives the reference. Preserve it on unrelated edits.
                if ref := cfg.get(field, {}).get("token_ref"):
                    value = {**value, "token_ref": ref}
            if field == "guardrails":
                value = {**cfg.get(field, {}), **value}
            if value is not None or not clear:
                cfg[field] = value
            validate_payload("project.schema.json", cfg)
            if clear:
                cfg.pop(field, None)
            conn.execute(
                "UPDATE projects SET config_json = ?, updated_at = ? WHERE project_id = ?",
                (self.storage.dumps(cfg), utc_now_iso(), project_id),
            )
        return {"project_id": project_id, field: cfg.get(field)}

    def fast_forward_integration(self, project_id: str, commit: str, actor_id: str) -> dict[str, Any]:
        bare_repo = self.config.bare_repos_dir / f"{project_id}.git"

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "--no-replace-objects", "--git-dir", str(bare_repo), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")  # Serialize with acceptance and project registration.
            project = self.get_project(project_id)
            if not project:
                raise ValueError(f"Project '{project_id}' not found")

            git_cfg = project["config"]["git"]
            branch = git_cfg.get("integration_branch", "agent/integration").removeprefix("refs/heads/")
            protected = {name.removeprefix("refs/heads/").casefold() for name in git_cfg.get("protected_branches", [])}
            if branch.casefold() in protected | {"main", "master"}:
                raise StateConflictError(f"Integration target '{branch}' is protected")

            ref = f"refs/heads/{branch}"
            old_commit = project["integration_commit"]
            head = git("show-ref", "--verify", "--hash", ref)
            if not old_commit or head.returncode or head.stdout.strip() != old_commit:
                raise StateConflictError(f"Integration ref '{ref}' does not match the recorded commit")
            if git("symbolic-ref", "--quiet", ref).returncode == 0:
                raise StateConflictError(f"Integration ref '{ref}' is symbolic")

            resolved = git("rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
            if resolved.returncode:
                raise ValueError(f"Commit '{commit}' not found in the project's bare repository")
            new_commit = resolved.stdout.strip()
            if git("merge-base", "--is-ancestor", old_commit, new_commit).returncode:
                raise StateConflictError(f"Commit '{new_commit}' is not a fast-forward from '{old_commit}'")

            result = {"project_id": project_id, "old_commit": old_commit, "integration_commit": new_commit}
            if new_commit == old_commit:
                return result

            conn.execute(
                "UPDATE projects SET integration_commit = ?, updated_at = ? WHERE project_id = ?",
                (new_commit, utc_now_iso(), project_id),
            )
            updated = git("update-ref", "--no-deref", ref, new_commit, old_commit)
            if updated.returncode:
                raise StateConflictError(f"Could not update integration ref '{ref}': {updated.stderr.strip()}")

            try:
                event = self._emit_event(
                    conn=conn,
                    event_type="integration.synced",
                    severity="INFO",
                    project_id=project_id,
                    actor_kind="human",
                    actor_id=actor_id,
                    summary=f"Fast-forwarded '{branch}' from {old_commit[:8]} to {new_commit[:8]}",
                    payload={"old_commit": old_commit, "new_commit": new_commit},
                )
                # Commit while holding the write guard so a failure can restore the ref before releasing it.
                conn.commit()
            except Exception:
                restored = git("update-ref", "--no-deref", ref, old_commit, new_commit)
                if restored.returncode:
                    raise RuntimeError(f"Could not restore integration ref '{ref}': {restored.stderr.strip()}")
                raise

        self._broadcast_events([event], project_id)
        return result

    def sync_integration(self, project_id: str, *, branch: str, source_path: str, actor_id: str) -> dict[str, Any]:
        """Fetch a Broker-host checkout's branch and fast-forward integration to the fetched commit."""
        if not IMPORT_BRANCH.fullmatch(branch) or ".." in branch or branch.endswith((".lock", "/")):
            raise ValueError(f"Invalid branch name '{branch}'")
        source = Path(source_path).expanduser()
        if not source.is_absolute() or not source.is_dir():
            raise ValueError(f"'{source_path}' is not an existing absolute directory on the Broker host")
        bare_repo = self.config.bare_repos_dir / f"{project_id}.git"
        sync_ref = f"refs/heads/{MAIN_SYNC_BRANCH}"
        # Pin this fetch separately so a concurrent sync or operator push cannot substitute another commit.
        fetched_ref = f"refs/ma-sync/{uuid.uuid4().hex}"

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "--no-replace-objects", "--git-dir", str(bare_repo), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = self.get_project(project_id)
            if not project:
                raise ValueError(f"Project '{project_id}' not found")
            git_cfg = project["config"]["git"]
            configured_branches = [git_cfg.get("integration_branch", "agent/integration"),
                                   *git_cfg.get("protected_branches", [])]
            if MAIN_SYNC_BRANCH in {name.removeprefix("refs/heads/").casefold() for name in configured_branches}:
                raise StateConflictError(f"Staging ref '{sync_ref}' is configured as an integration or protected branch")

            try:
                fetched = git("fetch", "--no-tags", str(source.resolve()), f"refs/heads/{branch}:{fetched_ref}")
                if fetched.returncode:
                    raise ValueError(
                        f"Could not fetch branch '{branch}' from '{source_path}': {fetched.stderr.strip()[-300:]}"
                    )
                resolved = git("rev-parse", "--verify", f"{fetched_ref}^{{commit}}")
                if resolved.returncode:
                    raise ValueError(f"Fetched branch '{branch}' does not contain a commit")
                commit = resolved.stdout.strip()
                staged = git("update-ref", "--no-deref", sync_ref, commit)
                if staged.returncode:
                    raise StateConflictError(f"Could not update staging ref '{sync_ref}': {staged.stderr.strip()}")
            finally:
                git("update-ref", "--no-deref", "-d", fetched_ref)

        return self.fast_forward_integration(project_id, commit, actor_id)

    def integration_lag(self, project_id: str, *, branch: str, source_path: str) -> dict[str, Any]:
        """B88: how many commits a Broker-host checkout's branch is ahead of integration, and whether
        `sync_integration` could fast-forward to it. Read-only: the fetched commit is pinned under a temporary ref
        that is deleted again; nothing the Broker records changes."""
        if not IMPORT_BRANCH.fullmatch(branch) or ".." in branch or branch.endswith((".lock", "/")):
            raise ValueError(f"Invalid branch name '{branch}'")
        source = Path(source_path).expanduser()
        if not source.is_absolute() or not source.is_dir():
            raise ValueError(f"'{source_path}' is not an existing absolute directory on the Broker host")
        project = self.get_project(project_id)
        if not project:
            raise ValueError(f"Project '{project_id}' not found")
        integration = project["integration_commit"]
        bare_repo = self.config.bare_repos_dir / f"{project_id}.git"
        fetched_ref = f"refs/ma-sync/{uuid.uuid4().hex}"

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "--no-replace-objects", "--git-dir", str(bare_repo), *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )

        try:
            fetched = git("fetch", "--no-tags", str(source.resolve()), f"refs/heads/{branch}:{fetched_ref}")
            if fetched.returncode:
                raise ValueError(f"Could not fetch branch '{branch}' from '{source_path}': {fetched.stderr.strip()[-300:]}")
            commit = git("rev-parse", "--verify", f"{fetched_ref}^{{commit}}").stdout.strip()
            if not integration or not commit:
                return {"branch": branch, "integration_commit": integration, "branch_commit": commit or None,
                        "behind": 0, "ahead": 0, "fast_forward": False}
            counted = git("rev-list", "--count", f"{integration}..{commit}")
            behind = int(counted.stdout.strip() or 0) if counted.returncode == 0 else 0
            counted = git("rev-list", "--count", f"{commit}..{integration}")  # B136: what landing would bring there
            ahead = int(counted.stdout.strip() or 0) if counted.returncode == 0 else 0
            trees = git("rev-parse", f"{commit}^{{tree}}", f"{integration}^{{tree}}").stdout.split()
            if len(trees) == 2 and trees[0] == trees[1]:
                ahead = 0  # the same files: a result that was squashed into the branch has arrived
            # The same test `fast_forward_integration` applies, so a sync offered here is a sync that succeeds.
            ancestor = git("merge-base", "--is-ancestor", integration, commit).returncode == 0
        finally:
            git("update-ref", "--no-deref", "-d", fetched_ref)
        return {"branch": branch, "integration_commit": integration, "branch_commit": commit,
                "behind": behind, "ahead": ahead, "fast_forward": ancestor and behind > 0}

    def sync_local_baseline(self, project_id: str, *, branch: str, source_path: str, actor_id: str) -> dict[str, Any]:
        """B136: bring the newest commit of `branch` in a repository on the Broker's machine into the integration
        branch (`bring_baseline_in`: fast-forward, merge, or a conflict that changes nothing). The repository is only
        read; its commit is pinned under a temporary ref while it is brought in."""
        if not IMPORT_BRANCH.fullmatch(branch) or ".." in branch or branch.endswith((".lock", "/")):
            raise ValueError(f"Invalid branch name '{branch}'")
        source = Path(source_path).expanduser()
        if not source.is_absolute() or not source.is_dir():
            raise ValueError(f"'{source_path}' is not an existing absolute directory on the Broker host")
        fetched_ref = f"refs/ma-sync/{uuid.uuid4().hex}"
        try:
            fetched = self._bare_git(project_id, "fetch", "--no-tags", str(source.resolve()),
                                     f"refs/heads/{branch}:{fetched_ref}")
            if fetched.returncode:
                raise ValueError(f"Could not fetch branch '{branch}' from '{source_path}': {fetched.stderr.strip()[-300:]}")
            commit = self._bare_git(project_id, "rev-parse", "--verify", f"{fetched_ref}^{{commit}}").stdout.strip()
            if not commit:
                raise ValueError(f"Fetched branch '{branch}' does not contain a commit")
            return self.bring_baseline_in(
                project_id, commit, kind="local_git", label=f"{branch} of {source_path}", actor_id=actor_id,
            )
        finally:
            self._bare_git(project_id, "update-ref", "--no-deref", "-d", fetched_ref)

    def take_folder_snapshot(self, project_id: str, *, pin: bool = True) -> dict[str, Any]:
        """B136: snapshot the plain folder on the Broker's machine the project came from, as a child commit of what
        the folder last held (`project_sources.commit`), the way the import did (`ma_worker.dir_import`): the folder is
        never written; the snapshot repository in the Broker's data directory is. Returns `{"changed": False}` when its
        files are those of that commit; otherwise the snapshot's commit, now in the project's repository under its
        sync pin (`pin` False: only `changed`). Blocks on git: call it off the event loop."""
        source = self.project_source(project_id)
        if source and source["kind"] == "several":
            raise StateConflictError(tr("sources.one_only"))
        if not source or source["kind"] != "local_dir" or source["is_git"]:
            raise ValueError(f"Project '{project_id}' was not imported from plain files on the Broker's machine")
        path = source["path"]
        if not os.path.isdir(path):
            raise ValueError(f"There is no directory at '{path}' any more")
        if is_repository_at(path):
            raise StateConflictError(f"'{path}' is a git repository now; it was imported as plain files")
        project = self.get_project(project_id)
        parent = source["commit"] or project["integration_commit"]
        root = self._local_imports_root()
        bare = str(self.config.bare_repos_dir / f"{project_id}.git")
        branch = project["config"]["git"].get("integration_branch", EXPORT_BRANCH).removeprefix("refs/heads/")
        try:
            settings = dir_import.load_import_settings(root)
            path = dir_import.check_import_path(path, None, str(self.config.data_dir), settings_file=settings.settings_file)
            snapshot = dir_import.snapshot_directory(
                path, settings, root, inside_repo=dir_import.repository_top(path), parent=parent,
                parent_source=(bare, f"refs/heads/{branch}"),
            )
        except dir_import.ImportRefused as exc:
            raise ValueError(exc.reason) from None
        if not snapshot["changed"] or not pin:  # `pin` False: only whether the files changed (the sync plan)
            return {"changed": snapshot["changed"], "path": path, "commit": parent if not snapshot["changed"] else None}
        pin = sync_pin_branch(project_id, snapshot["commit"])
        fetched = self._bare_git(project_id, "fetch", "--no-tags", str(dir_import.snapshot_repo(root, path)),
                                 f"+refs/heads/preview:refs/heads/{pin}")
        if fetched.returncode:
            raise ValueError(f"Could not take the snapshot of '{path}': {fetched.stderr.strip()[-300:]}")
        return {"changed": True, "path": path, "commit": snapshot["commit"], "parent": parent,
                "file_count": snapshot["file_count"], "total_bytes": snapshot["total_bytes"]}

    async def export_integration(
        self, project_id: str, *, source_path: str, actor_id: str,
    ) -> dict[str, str | None]:
        project = self.get_project(project_id)
        if not project:
            raise ValueError(f"Project '{project_id}' not found")
        try:
            result = await asyncio.to_thread(
                push_integration, self.config.bare_repos_dir / f"{project_id}.git",
                integration_branch=project["config"]["git"].get("integration_branch", EXPORT_BRANCH),
                source_path=source_path,
            )
        except IntegrationExportError as exc:
            raise StateConflictError(str(exc)) from exc

        if result["old_commit"] != result["new_commit"]:
            with self.storage.transaction() as conn:
                event = self._emit_event(
                    conn=conn, event_type="integration.synced", severity="INFO", project_id=project_id,
                    actor_kind="human", actor_id=actor_id,
                    summary=f"Exported '{EXPORT_BRANCH}' to the source repository",
                    payload={**result, "direction": "export"},
                )
            self._broadcast_events([event], project_id)
        return result

    def _local_imports_root(self) -> Path:
        return self.config.data_dir / LOCAL_IMPORTS_DIR

    def stage_local_import(
        self, project_id: str, *, branch: str, source_path: str, include_nested: bool = False,
    ) -> dict[str, Any]:
        """Put the code of a directory on the Broker's machine on the project's `import/<branch>` staging ref.

        A git repository: its `branch` is fetched, as before. Any other directory is snapshotted the way a Worker
        snapshots one on its node (`ma_worker.dir_import`): a repository in the Broker's data directory whose work
        tree is the directory, byte for byte, within the same file-count and size limits. The directory itself is
        never written. Blocks on git: call it off the event loop. Returns where the code came from and, for a
        snapshot, what it holds (counts and sizes only)."""
        if not IMPORT_BRANCH.match(branch) or ".." in branch or branch.endswith((".lock", "/")):
            raise ValueError(f"Invalid branch name '{branch}'")
        source = Path(source_path).expanduser()
        if not source.is_absolute() or not source.is_dir():
            raise ValueError(f"'{source_path}' is not an existing absolute directory on the Broker host")
        path = str(source.resolve())
        if dir_import.too_wide(path):
            raise ValueError(tr("import.too_wide"))
        bare_repo = self.config.bare_repos_dir / f"{project_id}.git"
        import_ref = f"refs/heads/import/{branch}"

        def fetch(remote: str, refspec: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "--no-replace-objects", "--git-dir", str(bare_repo), "fetch", "--no-tags", remote, refspec],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
                stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=LOCAL_FETCH_TIMEOUT_SEC,
            )

        if is_repository_at(path):
            try:
                fetched = fetch(path, f"+refs/heads/{branch}:{import_ref}")
            except subprocess.TimeoutExpired:
                raise ValueError(tr("import.timeout", minutes=LOCAL_FETCH_TIMEOUT_SEC // 60)) from None
            if fetched.returncode:
                raise ValueError(
                    f"Could not fetch branch '{branch}' from '{source_path}': {fetched.stderr.strip()[-300:]}"
                )
            return {"path": path, "is_git": True, "commit": None, "snapshot": None}
        root = self._local_imports_root()
        try:
            settings = dir_import.load_import_settings(root)
            path = dir_import.check_import_path(
                path, None, str(self.config.data_dir), settings_file=settings.settings_file,
            )
            snapshot = dir_import.snapshot_directory(
                path, settings, root, inside_repo=dir_import.repository_top(path), include_nested=include_nested,
            )
        except dir_import.ImportRefused as exc:
            raise ValueError(exc.reason) from None
        fetched = fetch(str(dir_import.snapshot_repo(root, path)), f"+refs/heads/preview:{import_ref}")
        if fetched.returncode:
            raise ValueError(f"Could not take the snapshot of '{path}': {fetched.stderr.strip()[-300:]}")
        counts = {key: snapshot[key] for key in (
            "file_count", "total_bytes", "largest", "gitignore", "nested_repos", "nested_repo_count",
            "outside_links", "outside_link_count", "key_files", "key_file_count",
        )}
        return {"path": path, "is_git": False, "commit": snapshot["commit"], "snapshot": {
            **counts, "limits": {"max_files": settings.max_files, "max_bytes": settings.max_bytes},
        }}

    def project_source(self, project_id: str) -> dict[str, Any] | None:
        """Where the project's code came from, as the Broker recorded it when it imported the code (None: not
        recorded, e.g. a project with no code yet). `{"kind": "upstream", "url", "branch"}`, `{"kind":
        "local_dir", "path", "is_git", "commit"}`, `{"kind": "node_dir", "node_id", "path", "is_git", "commit"}` or
        `{"kind": "push"}`. A project whose code came from several places has `{"kind": "several", "sources": [...]}`
        (`source_items`) and none of the other keys: what works on one place refuses it. Delivery, landing, sync and
        export decide from this alone, never from a Studio card."""
        if items := self.source_items(project_id):
            keys = ("source_id", "folder", "kind", "path", "url", "branch")
            return {"kind": "several", "sources": [{key: item[key] for key in keys} for item in items]}
        row = self.storage.query_one("SELECT * FROM project_sources WHERE project_id = ?", (project_id,))
        if not row:
            return None
        kind = row["kind"]
        if kind == "upstream":
            project = self.get_project(project_id)
            upstream = (project["config"].get("upstream") if project else None) or {}
            return {"kind": kind, "url": upstream.get("url"), "branch": upstream.get("branch")}
        if kind == "node_dir":
            node = self.project_node_source(project_id) or {}
            return {"kind": kind, "node_id": node.get("node_id"), "path": node.get("path"),
                    "is_git": bool(node.get("is_git")), "commit": node.get("commit")}
        if kind == "local_dir":
            return {"kind": kind, "path": row["path"], "is_git": bool(row["is_git"]), "commit": row["commit"]}
        return {"kind": "push"}

    def source_folders(self) -> list[str]:
        """Every folder a project's code was taken from, on this computer or another."""
        return [row["path"] for row in self.storage.query_all(
            "SELECT path FROM project_sources WHERE path IS NOT NULL UNION SELECT path FROM project_node_sources"
            " UNION SELECT path FROM project_source_items WHERE path IS NOT NULL")]

    def backfill_project_sources(self, card_paths: dict[str, str]) -> dict[str, int] | None:
        """Once per database: record the source of every project that has code but no source record (imported by a
        version before `project_sources`). `card_paths`: each project's Studio card path, preferred as the old
        routes preferred it; read here once and never again. A card path on this machine that is not a git
        repository is not recorded as one: nothing was ever imported from it as plain files, so it is recorded as
        `push` and nothing is ever written there. Returns the count per kind, or None when it was already done."""
        if self.storage.query_one("SELECT 1 FROM broker_meta WHERE key = 'project_source_backfill'"):
            return None
        rows = self.storage.query_all(
            "SELECT p.project_id, p.config_json, p.integration_commit FROM projects p"
            " LEFT JOIN project_sources s ON s.project_id = p.project_id"
            " WHERE s.project_id IS NULL AND p.integration_commit IS NOT NULL"
        )
        planned: list[tuple[str, str, str | None, int | None]] = []
        for row in rows:
            pid = row["project_id"]
            config = self.storage.loads(row["config_json"], {}) or {}
            path = str(card_paths.get(pid) or "").strip()
            if config.get("upstream"):
                planned.append((pid, "upstream", None, None))
            elif self.project_node_source(pid):
                planned.append((pid, "node_dir", None, None))
            elif path:
                # Plain only when no git repository holds it: a path inside a work tree (git ran there for the old
                # land) or a bare repository stays the repository it was, as does one git cannot read now.
                try:
                    plain = os.path.isdir(path) and dir_import.repository_top(path) is None and not is_repository_at(path)
                except (ValueError, dir_import.ImportRefused):
                    plain = False
                planned.append((pid, "push", None, None) if plain else (pid, "local_dir", path, 1))
            else:
                planned.append((pid, "push", None, None))
        counts = dict.fromkeys(SOURCE_KINDS, 0)
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM broker_meta WHERE key = 'project_source_backfill'").fetchone():
                return None
            now = utc_now_iso()
            for pid, kind, path, is_git in planned:
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO project_sources (project_id, kind, path, is_git, recorded_at)"
                    " VALUES (?, ?, ?, ?, ?)", (pid, kind, path, is_git, now),
                ).rowcount
                counts[kind] += inserted
            conn.execute("INSERT INTO broker_meta (key, value) VALUES ('project_source_backfill', ?)", (now,))
        return counts

    def write_back_local_directory(self, project_id: str) -> dict[str, Any]:
        """Delivery to a plain directory on the Broker's machine: make its project files match the integration
        branch, exactly as the take-back to a plain directory on a node does (`dir_import.export_to_directory`):
        each file of the branch is written as stored (edits made to it in the directory are overwritten), files the
        project removed since the last import or write-back are deleted, and files the project never had are left
        alone. Refused, with nothing written, when the directory has become a git repository or something that is
        not the project's is in the way of its files. Blocks on git: call it off the event loop, then
        `record_local_write_back` on it."""
        source = self.project_source(project_id)
        if source and source["kind"] == "several":
            raise StateConflictError(tr("sources.one_only"))
        if not source or source["kind"] != "local_dir" or source["is_git"]:
            raise ValueError(f"Project '{project_id}' was not imported from plain files on the Broker's machine")
        project = self.get_project(project_id)
        commit = project["integration_commit"] if project else None
        if not commit:
            raise StateConflictError(f"Project '{project_id}' has no code to write back")
        branch = project["config"]["git"].get("integration_branch", EXPORT_BRANCH).removeprefix("refs/heads/")
        return self.write_back_folder(
            project_id, source["path"], commit=commit, base_commit=source["commit"] or "", ref=f"refs/heads/{branch}",
        )

    def write_back_folder(self, project_id: str, path: str, *, commit: str, base_commit: str, ref: str) -> dict[str, Any]:
        """`write_back_local_directory` for one plain folder: its files become those of `commit`, which `ref` of the
        project's repository reaches; what `base_commit` had and `commit` has not is deleted."""
        if not os.path.isdir(path):
            raise ValueError(f"There is no directory at '{path}' any more; nothing was written")
        if is_repository_at(path):
            raise StateConflictError(
                f"'{path}' is a git repository now; it was imported as plain files, so nothing was written"
            )
        try:
            out = dir_import.export_to_directory(
                path, self._local_imports_root(), commit, base_commit,
                str(self.config.bare_repos_dir / f"{project_id}.git"), ref, dict(os.environ),
            )
        except dir_import.ImportRefused as exc:
            raise StateConflictError(exc.reason) from None
        return {**out, "path": path}

    def local_write_back_blocked(self, project_id: str) -> list[str]:
        """What is not the project's but stands where the write-back would put its files (a directory where a file
        goes, or a file where a directory goes): the write-back refuses while there is any. Reads only."""
        source = self.project_source(project_id)
        project = self.get_project(project_id)
        if not source or source["kind"] != "local_dir" or not project or not project["integration_commit"]:
            return []
        bare = str(self.config.bare_repos_dir / f"{project_id}.git")

        def tree(commit: str | None) -> list[str]:
            if not commit:
                return []
            listed = subprocess.run(
                ["git", "--no-replace-objects", "--git-dir", bare, "ls-tree", "-r", "-z", "--name-only", commit],
                capture_output=True, check=False,
            )
            return [os.fsdecode(raw) for raw in listed.stdout.split(b"\0") if raw] if listed.returncode == 0 else []

        return dir_import.in_the_way(source["path"], tree(project["integration_commit"]), set(tree(source["commit"])))

    def record_local_write_back(self, project_id: str, result: dict[str, Any], *, actor_id: str) -> None:
        """The directory now holds `result["new_commit"]`: the next write-back deletes what the project removes
        after it (as `_record_node_export_in_tx` does for a node)."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                'UPDATE project_sources SET "commit" = ? WHERE project_id = ? AND kind = \'local_dir\'',
                (result["new_commit"], project_id),
            )
            event = self._emit_event(
                conn=conn, event_type="integration.synced", severity="INFO", project_id=project_id,
                actor_kind="human", actor_id=actor_id,
                summary=f"Wrote the integration branch back to {result['path']} ({result['files']} files)",
                payload={"direction": "write_back", "new_commit": result["new_commit"], "files": result["files"],
                         "deleted": result["deleted"]},
            )
        self._broadcast_events([event], project_id)

    def record_landing(self, project_id: str, *, branch: str, path: str, commit: str, actor_id: str) -> None:
        """The project's result is on the main branch of its repository now (`ma_git.land_main` put it there)."""
        with self.storage.transaction() as conn:
            event = self._emit_event(
                conn=conn, event_type="integration.synced", severity="INFO", project_id=project_id,
                actor_kind="human", actor_id=actor_id, summary=f"Landed on '{branch}' of {path}",
                payload={"direction": "land", "branch": branch, "new_commit": commit},
            )
        self._broadcast_events([event], project_id)

    def last_delivery(self, project_id: str) -> dict[str, Any] | None:
        """When a project with one source on this computer was last delivered, and how: `land` and `export` name the
        branch, `write_back` puts files back."""
        row = self.storage.query_one(
            "SELECT occurred_at, event_json FROM events WHERE project_id = ? AND event_type = 'integration.synced'"
            " AND json_extract(event_json, '$.payload.direction') IN ('land', 'export', 'write_back')"
            " ORDER BY seq DESC LIMIT 1", (project_id,),
        )
        if not row:
            return None
        payload = self.storage.loads(row["event_json"], {})["payload"]
        return {"at": row["occurred_at"], "kind": payload["direction"], "branch": payload.get("branch")}

    def import_project_code(
        self, project_id: str, *, branch: str = "main", source_path: str | None = None, actor_id: str = "operator",
        expected_commit: str | None = None, node_source: dict[str, Any] | None = None, from_upstream: bool = False,
        staged: dict[str, Any] | None = None, source_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Give a newly created, still empty project its starting code (F1).

        With `source_path`, the Broker fetches `branch` from that Git repository on its own host; otherwise the
        operator has already pushed it to `refs/heads/import/<branch>` through the Git gateway. The commit
        becomes the integration branch's start. A project that already has code is refused: later upstream
        changes come in with `fast_forward_integration`.

        A path that is not a git repository is snapshotted (`stage_local_import`). The source is recorded in
        `project_sources` in the same transaction (`project_source`).

        A directory import from a node (F60) passes the commit the operator confirmed, which the staging ref must
        hold, and where it came from (`node_source`: node_id, path, is_git), recorded with the import. An import
        from the project's upstream address (F67, `from_upstream`) was fetched into the staging ref by the Broker.

        `source_items`: the places of a several-source project (`check_source_items`), recorded with the import. The
        staging ref then holds the commit composed of them, which `expected_commit` must name.
        """
        if source_items is not None and (
            source_path or staged or node_source or from_upstream or not expected_commit
        ):
            raise ValueError("source_items go with the composed commit alone")
        if not IMPORT_BRANCH.match(branch) or ".." in branch or branch.endswith((".lock", "/")):
            raise ValueError(f"Invalid branch name '{branch}'")
        project = self.get_project(project_id)
        if not project:
            raise ValueError(f"Project '{project_id}' not found")
        if project["integration_commit"]:
            raise StateConflictError(
                f"Project '{project_id}' already has code; bring later commits in with an integration fast-forward"
            )
        bare_repo = self.config.bare_repos_dir / f"{project_id}.git"
        import_ref = f"refs/heads/import/{branch}"

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "--no-replace-objects", "--git-dir", str(bare_repo), *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )

        if source_path is not None:
            # `staged`: the route staged it off the event loop already (a snapshot can take a while).
            staged = staged or self.stage_local_import(project_id, branch=branch, source_path=source_path)
            if staged["commit"] and expected_commit is None:
                expected_commit = staged["commit"]  # the snapshot just taken, not one another import put there
        resolved = git("rev-parse", "--verify", "--quiet", f"{import_ref}^{{commit}}")
        if resolved.returncode:
            raise ValueError(f"Nothing pushed to '{import_ref}' yet")
        commit = resolved.stdout.strip()
        if expected_commit is not None and commit != expected_commit:
            raise ValueError(f"'{import_ref}' holds {commit[:12]}, not the confirmed {expected_commit[:12]}")

        git_cfg = project["config"]["git"]
        integration_ref = "refs/heads/" + git_cfg.get("integration_branch", "agent/integration").removeprefix("refs/heads/")
        zero = "0" * 40
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")  # Serialize with merges, fast-forwards and other imports.
            current = conn.execute(
                "SELECT integration_commit FROM projects WHERE project_id = ?", (project_id,),
            ).fetchone()
            if current["integration_commit"]:
                raise StateConflictError(f"Project '{project_id}' already has code")
            created = git("update-ref", "--no-deref", integration_ref, commit, zero)
            if created.returncode:
                raise StateConflictError(f"Could not create '{integration_ref}': {created.stderr.strip()}")
            try:
                head = git("symbolic-ref", "HEAD", integration_ref)
                if head.returncode:
                    raise StateConflictError(f"Could not set bare repository HEAD: {head.stderr.strip()}")
                conn.execute(
                    "UPDATE projects SET integration_commit = ?, updated_at = ? WHERE project_id = ?",
                    (commit, utc_now_iso(), project_id),
                )
                if source_items is not None:
                    self._record_source_items_in_tx(conn, project_id, source_items)
                source = "node" if node_source else "path" if source_path else "url" if from_upstream else "push"
                kind = {"node": "node_dir", "path": "local_dir", "url": "upstream", "push": "push"}[source]
                conn.execute(
                    'INSERT OR REPLACE INTO project_sources (project_id, kind, path, is_git, "commit", recorded_at)'
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (project_id, kind, staged["path"] if staged else None,
                     int(staged["is_git"]) if staged else None, commit if staged else None, utc_now_iso()),
                )
                if node_source:
                    conn.execute(
                        "INSERT OR REPLACE INTO project_node_sources"
                        ' (project_id, node_id, path, is_git, "commit", imported_at) VALUES (?, ?, ?, ?, ?, ?)',
                        (project_id, node_source["node_id"], node_source["path"], int(bool(node_source["is_git"])),
                         commit, utc_now_iso()),
                    )
                events.append(self._emit_event(
                    conn=conn, event_type="project.imported", severity="INFO", project_id=project_id,
                    actor_kind="human", actor_id=actor_id,
                    summary=f"Imported '{branch}' at {commit[:8]} into project '{project_id}'",
                    payload={
                        "branch": branch, "commit": commit, "source": source,
                        **({"node_id": node_source["node_id"], "path": node_source["path"]} if node_source else {}),
                        **({"source": "several", "folders": [i["folder"] for i in self.source_items(project_id)]}
                           if source_items is not None else {}),
                    },
                ))
                conn.commit()
            except Exception:
                git("update-ref", "--no-deref", "-d", integration_ref, commit)
                raise
        # A new push may have replaced the staging ref while the import was in progress.
        deleted = git("update-ref", "--no-deref", "-d", import_ref, commit)
        if deleted.returncode:
            logger.warning("Could not delete staging ref %s for %s: %s", import_ref, project_id, deleted.stderr.strip())
        self._broadcast_events(events, project_id)
        result = {"project_id": project_id, "branch": branch, "integration_commit": commit}
        if staged:
            result["source"] = {"kind": "local_dir", "path": staged["path"], "is_git": staged["is_git"]}
            if staged["snapshot"]:
                result["snapshot"] = staged["snapshot"]
        return result

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = self.storage.query_one("SELECT * FROM projects WHERE project_id = ?", (project_id,))
        if not row:
            return None
        row["config"] = self.storage.loads(row.pop("config_json"))
        return row

    def list_projects(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        rows = self.storage.query_all(
            "SELECT * FROM projects" + ("" if include_archived else " WHERE archived_at IS NULL") + " ORDER BY updated_at DESC"
        )
        for r in rows:
            r["config"] = public_project_config(self.storage.loads(r.pop("config_json")))
            active_run = self.storage.query_one(
                """
                SELECT r.run_id, r.status, r.owner_brain_id, b.last_seen_at
                FROM runs r LEFT JOIN brains b ON b.brain_id = r.owner_brain_id
                WHERE r.project_id = ? AND r.status IN ('ACTIVE', 'PAUSED_CIRCUIT_OPEN', 'PAUSED_ENVIRONMENT', 'PLANNING', 'VERIFYING')
                ORDER BY r.started_at DESC LIMIT 1
                """,
                (r["project_id"],),
            )
            if active_run and active_run["owner_brain_id"] is None:
                del active_run["owner_brain_id"], active_run["last_seen_at"]
            r["active_run"] = active_run
            source = self.project_node_source(r["project_id"])  # F60: imported from a directory on a node
            r["node_source"] = {key: source[key] for key in ("node_id", "path", "is_git")} if source else None
            # Where the code came from, as recorded at import; Studio shows it (no commit: nothing it needs).
            recorded = self.project_source(r["project_id"])
            r["source"] = {key: value for key, value in recorded.items() if key != "commit"} if recorded else None
            # B129: an import from a node still going, or failed, before the project has any code.
            r["node_import"] = None if r.get("integration_commit") else self.project_node_import(r["project_id"])
        return rows

    def list_project_index(self) -> list[dict[str, Any]]:
        """Every project, archived ones included, with just what Studio needs to name one and place its card."""
        rows = self.storage.query_all(
            "SELECT project_id, name, archived_at, integration_commit, config_json FROM projects ORDER BY name, project_id"
        )
        index = []
        for row in rows:
            config = self.storage.loads(row.pop("config_json"), {}) or {}
            git_cfg = config.get("git") or {}
            row["config"] = {
                "description": config.get("description") or "",
                "git": {key: git_cfg[key] for key in ("bare_repo_url", "integration_branch", "protected_branches") if key in git_cfg},
            }
            index.append(row)
        return index

    def set_topology_policy(self, project_id: str, policy: dict[str, Any]) -> dict[str, Any]:
        if not self.get_project(project_id):
            raise ValueError(f"Project '{project_id}' not found")
        now = utc_now_iso()
        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO topology_policies (project_id, policy_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    policy_json = excluded.policy_json,
                    updated_at = excluded.updated_at
                """,
                (project_id, self.storage.dumps(policy), now),
            )
        return {"project_id": project_id, "policy": policy, "updated_at": now}

    def get_topology_policy(self, project_id: str) -> dict[str, Any] | None:
        row = self.storage.query_one(
            "SELECT policy_json, updated_at FROM topology_policies WHERE project_id = ?",
            (project_id,),
        )
        if not row:
            return None
        return self.storage.loads(row["policy_json"])

    def _governing_canvas_in_tx(self, conn, project_id: str) -> str | None:
        """The canvas whose policy is in force for the project (F61), as Studio published it; None when the project
        has no governing canvas (its policy is revoked) or no policy from a canvas."""
        row = conn.execute(
            "SELECT json_extract(policy_json, '$.canvas_id') AS canvas_id, json_extract(policy_json, '$.revoked') AS revoked"
            " FROM topology_policies WHERE project_id = ?", (project_id,),
        ).fetchone()
        if row is None or row["revoked"] or not isinstance(row["canvas_id"], str):
            return None
        return row["canvas_id"] or None

    def backfill_canvas_ids(self, project_canvas: dict[str, str | None]) -> dict[str, int] | None:
        """F61 ⑥, once per database: record conversations and runs from before canvases were recorded on the canvas
        governing their project now (`project_canvas`, from Studio). Returns the rows filled, or None when it was
        already done: later rows without a canvas were created while no canvas governed the project, and stay so.
        """
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM broker_meta WHERE key = 'canvas_backfill'").fetchone():
                return None
            filled = {"runs": 0, "conversations": 0}
            for project_id, canvas_id in sorted(project_canvas.items()):
                if not canvas_id:
                    continue
                for table in filled:
                    filled[table] += conn.execute(
                        f"UPDATE {table} SET canvas_id = ? WHERE project_id = ? AND canvas_id IS NULL",
                        (canvas_id, project_id),
                    ).rowcount
            conn.execute("INSERT INTO broker_meta (key, value) VALUES ('canvas_backfill', ?)", (utc_now_iso(),))
        return filled

    @staticmethod
    def _brain_dispatch_targets(
        policy: dict[str, Any], brain_id: str, own_agent: str, allow_self_edit: bool,
    ) -> list[str]:
        if policy.get("revoked"):
            return []
        dispatch = policy.get("brain_dispatch")
        targets = dispatch.get(brain_id) if isinstance(dispatch, dict) else None
        if not isinstance(targets, list):
            targets = []
        agent_edges = policy.get("agent_access") or {}
        allowed = [
            target for target in targets
            if isinstance(target, str) and target != own_agent and not (agent_edges.get(target) or {}).get("revoked")
        ]
        if allow_self_edit and not (agent_edges.get(own_agent) or {}).get("revoked"):
            allowed.append(own_agent)
        return allowed

    def _require_brain_dispatch(
        self, project_id: str, target_agent: str, brain_id: str | None, policy: dict[str, Any] | None = None,
    ) -> None:
        if brain_id is None:
            return
        own_agent = self._brain_agent_id(brain_id)
        allow_self_edit = self.get_brain_config(brain_id)["allow_self_edit"]
        if target_agent == own_agent and not allow_self_edit:
            raise PolicyViolationError(tr("dispatch.self_edit_off", brain_id=brain_id, agent_id=target_agent))
        if policy is None:
            policy = self.get_topology_policy(project_id) or {}
        if target_agent not in self._brain_dispatch_targets(policy, brain_id, own_agent, allow_self_edit):
            raise PolicyViolationError(
                f"Topology policy forbids Brain '{brain_id}' from dispatching to '{target_agent}' in '{project_id}'"
            )

    def _enforce_topology_policy(
        self, project_id: str, spec: dict[str, Any], *, brain_id: str | None = None,
    ) -> dict[str, Any]:
        """Enforce Studio edge permissions on TaskSpec and auto-inject compiled agent topology prompts."""
        policy = self.get_topology_policy(project_id) or {}
        if not self._check_topology_access(project_id, spec, policy, brain_id=brain_id):
            return spec
        target = spec["target_agent"]
        rule = (policy.get("agent_access") or {}).get(target) or {}
        if rule.get("directory_permission") in ("read-only", "none"):
            spec.setdefault("verification", {})["require_clean_git_diff"] = True

        # The compiled topology is not copied into the spec: claim_tasks attaches the current one (U5).
        return spec

    def _check_topology_access(
        self, project_id: str, spec: dict[str, Any], policy: dict[str, Any], *, brain_id: str | None = None,
    ) -> bool:
        """Raise PolicyViolationError when the policy forbids this task; return False when no policy applies.

        Pure check: used at dispatch (`_enforce_topology_policy`) and again when a Worker claims the task (B9),
        so a permission revoked while the task waited in the queue stops it from running.
        """
        target = spec["target_agent"]
        self._require_brain_dispatch(project_id, target, brain_id, policy)
        if not policy:
            return False

        agent_edges = policy.get("agent_access", {})
        if policy.get("revoked"):
            # No canvas covers the project any more: its grants are gone (F06).
            raise PolicyViolationError(
                f"Project '{project_id}' has no governing canvas; its topology permissions were revoked"
            )
        if (agent_edges.get(target) or {}).get("other_canvas"):
            # F61: placed only on a canvas of the project that does not govern it.
            raise PolicyViolationError(
                f"'{target}' is only on a canvas that does not govern '{project_id}' now; its edges there give no access"
            )
        if (agent_edges.get(target) or {}).get("revoked"):
            raise PolicyViolationError(f"'{target}' was removed from the canvas of '{project_id}'; its access was revoked")
        if target in agent_edges:
            rule = agent_edges[target]
            # Check if dispatcher -> target connection is explicitly disallowed when dispatchers are constrained
            allowed_dispatchers = rule.get("allowed_dispatchers")
            dispatcher = spec.get("dispatcher_agent_id")
            if allowed_dispatchers is not None and dispatcher and dispatcher not in allowed_dispatchers:
                raise PolicyViolationError(
                    f"Topology policy forbids '{dispatcher}' from dispatching tasks to '{target}'"
                )

            dir_perm = rule.get("directory_permission")
            is_orchestrator_readonly = (
                spec.get("sandbox_mode") == "read-only"
                and spec.get("task_type") in ("RESEARCH", "REVIEW")
                and bool(rule.get("can_delegate_to"))
            )
            if dir_perm == "none" and not is_orchestrator_readonly:
                raise PolicyViolationError(
                    f"Topology policy gives '{target}' no access to project directory '{project_id}'"
                )
            if dir_perm == "read-only" and spec.get("sandbox_mode") == "workspace-write":
                raise PolicyViolationError(
                    f"Topology policy restricts '{target}' to read-only access on '{project_id}'"
                )
        return True
