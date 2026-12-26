"""Durable, per-run GitHub publication. Only the worker thread resolves credentials or contacts GitHub.

Where a run's pull request goes (`pull_request_target`): for a project created from a git address on a GitHub host
(F67), to that repository, against the branch the project follows; for any other project, to the repository its
GitHub PR settings name or its source directory's origin (F45). A GitHub host is github.com, or the host a
switched-on, connected integration opens pull requests on (`ma_core.integrations`, capability `pull_requests`).
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from ma_broker.scheduling.common import StateConflictError
from ma_broker.scheduling.upstream import login_no_access_text, login_reconnect_text
from ma_core import integrations
from ma_core.config import utc_now_iso
from ma_core.messages import tr
from ma_core.security import SecretResolutionError, resolve_secret_ref
from ma_git.github_pr import (
    DEFAULT_API_BASE, build_pr_body, parse_github_remote, publish_run_pull_request, repository_of_address,
)
from ma_git.upstream import RESULT_BRANCH_PREFIX, UpstreamError, normalize_upstream_url


MAX_ATTEMPTS = 3
PUBLISH_TIMEOUT_SEC = 300  # 120s push plus two HTTP requests and a margin
GITHUB_HOST = "github.com"


def _pr_base(config: dict[str, Any]) -> str:
    """The branch a pull request asks to merge into: the upstream branch the project follows, else its main branch."""
    upstream = config.get("upstream")
    return upstream["branch"] if upstream else config["git"]["protected_branches"][0].removeprefix("refs/heads/")


class PullRequestsMixin:
    pr_source_path: Callable[[str], str] | None = None

    def get_pull_request(self, run_id: str) -> dict[str, Any] | None:
        return self.storage.query_one("SELECT * FROM run_pull_requests WHERE run_id = ?", (run_id,))

    def pull_request_target(self, project: dict[str, Any]) -> dict[str, Any]:
        """Where this project's pull requests go, from what is recorded now, and whether they are on. Reads this
        machine's disk at most (which integration is switched on and connected); never the network.

        `{"available", "enabled", "from_upstream", "host", "repository", "base", "remote", "reason", "message"}`:
        `available` False means no pull request can be opened for this project at all (`reason`: `other_host`,
        `local_upstream`, `address` or `several_sources`, with a plain `message`). `repository` is "" when it is read from the source
        directory's origin at publication. `remote` is the address the branch is pushed to (None: the repository
        on github.com). Without settings, pull requests are on for a project created from a GitHub address (the
        operator asks for each one; `auto` still needs the settings) and off for any other."""
        config = project["config"]
        settings = config.get("github_pr") or {}
        target: dict[str, Any] = {
            "available": True, "enabled": bool(settings.get("enabled")), "from_upstream": False, "host": GITHUB_HOST,
            "repository": settings.get("repository") or "", "base": _pr_base(config), "remote": None, "reason": None,
            "message": None,
        }
        if self.source_items(project["project_id"]):  # its commits hold every source: none goes to one repository
            return {**target, "available": False, "enabled": False, "host": None, "repository": "",
                    "reason": "several_sources", "message": tr("sources.pr_per_source")}
        upstream = config.get("upstream")
        if not upstream:
            return target

        def unavailable(reason: str, message: str, host: str | None) -> dict[str, Any]:
            return {**target, "available": False, "enabled": False, "from_upstream": True, "host": host,
                    "repository": "", "reason": reason, "message": message}

        try:
            url, host = normalize_upstream_url(upstream["url"])
        except UpstreamError:
            return unavailable("address", "The project's git address cannot be read.", None)
        if not host:
            return unavailable("local_upstream", "The project's code comes from a path on this machine, not from "
                               "GitHub: there is nowhere to open a pull request.", None)
        if host != GITHUB_HOST and integrations.pull_request_api(self.config, host) is None:
            return unavailable("other_host", f"The project's code comes from {host}. Pull requests are opened on "
                               "GitHub only.", host)
        try:
            owner, repo = repository_of_address(url)
        except ValueError:
            return unavailable("address", "The project's git address does not name an owner and a repository.", host)
        return {**target, "enabled": bool(settings.get("enabled", True)), "from_upstream": True, "host": host,
                "repository": f"{owner}/{repo}", "remote": url}

    def _pr_failures(self, project_id: str) -> list[dict[str, Any]]:
        # A terminal error remains visible during an operator retry until publication succeeds.
        return self.storage.query_all(
            "SELECT run_id, updated_at, outcome, error FROM run_pull_requests WHERE project_id = ? AND error IS NOT NULL",
            (project_id,),
        )

    def _completion_payload(self, run_id: str) -> dict[str, Any]:
        event = self.storage.query_one(
            "SELECT event_json FROM events WHERE run_id = ? AND event_type = 'run.completed' ORDER BY seq DESC LIMIT 1",
            (run_id,),
        )
        return self.storage.loads(event["event_json"])["payload"] if event else {}

    def _record_pr_completion_in_tx(self, conn, project_id: str, run_id: str, payload: dict[str, Any]) -> None:
        project = self.get_project(project_id)
        settings = project["config"].get("github_pr")
        # Read-only accepts have no merge commit, even when they settle the run. A project created from a git
        # address can have its pull request asked for without settings (F67), so its commit is recorded too.
        if not (settings or project["config"].get("upstream")) or not conn.execute(
            "SELECT 1 FROM tasks WHERE run_id = ? AND status = 'ACCEPTED' AND merge_commit IS NOT NULL LIMIT 1",
            (run_id,),
        ).fetchone():
            return
        commit = (payload.get("closing_check") or {}).get("commit") or project["integration_commit"]
        payload["integration_commit"] = commit
        if settings and settings["enabled"] and settings.get("auto"):
            self._queue_pr_in_tx(conn, project, run_id, commit, "auto")

    def _queue_pr_in_tx(self, conn, project, run_id: str, commit: str, requested_by: str) -> dict[str, Any]:
        current = self.get_pull_request(run_id)
        if current and current["commit"] == commit and current["status"] != "FAILED":
            return current
        now = utc_now_iso()
        base = _pr_base(project["config"])
        conn.execute(
            """
            INSERT INTO run_pull_requests (run_id, project_id, status, "commit", head_branch, base_branch,
                requested_by, created_at, updated_at)
            VALUES (?, ?, 'PENDING', ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET status = 'PENDING', "commit" = excluded."commit",
                base_branch = excluded.base_branch, attempts = 0, requested_by = excluded.requested_by,
                pr_number = NULL, pr_url = NULL, outcome = CASE WHEN error IS NOT NULL THEN outcome END,
                updated_at = excluded.updated_at
            """,
            (run_id, project["project_id"], commit, f"{RESULT_BRANCH_PREFIX}{run_id}", base, requested_by, now, now),
        )
        return self.get_pull_request(run_id)

    def request_pull_request(self, run_id: str) -> dict[str, Any]:
        run = self.get_run(run_id)
        if not run:
            raise LookupError("Run not found")
        # Asked before the transaction: it reads which integration is connected from this machine's disk.
        target = self.pull_request_target(self.get_project(run["project_id"]))
        if not target["available"]:
            raise ValueError(target["message"])
        if not target["enabled"]:
            raise ValueError("GitHub pull requests are not enabled")
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.require_no_open_undo(run["project_id"])
            commit = self.pull_request_commit(conn, run_id)
            project = self.get_project(self.get_run(run_id)["project_id"])
            return self._queue_pr_in_tx(conn, project, run_id, commit, "operator")

    def pull_request_commit(self, conn, run_id: str) -> str:
        """The integration commit a pull request for this run carries. Raises as `request_pull_request` refuses:
        LookupError (no run), StateConflictError (not finished), ValueError (nothing merged). Reads only."""
        run = self.get_run(run_id)
        if not run:
            raise LookupError("Run not found")
        if run["status"] != "COMPLETED":
            raise StateConflictError("Run has not completed")
        completion = self._completion_payload(run_id)
        commit = (completion.get("closing_check") or {}).get("commit") or completion.get("integration_commit")
        if not commit:
            # Runs completed before PR settings were enabled may only have the last merge recorded.
            merged = conn.execute(
                "SELECT merge_commit FROM tasks WHERE run_id = ? AND status = 'ACCEPTED' AND merge_commit IS NOT NULL "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1", (run_id,),
            ).fetchone()
            if not merged or not merged["merge_commit"]:
                raise ValueError("No merged integration commit recorded for this run")
            commit = merged["merge_commit"]
        return self.commit_after_undos(run["project_id"], commit)

    def latest_delivered_run(self, project_id: str) -> str | None:
        """The project's most recently finished run that merged work, or None."""
        row = self.storage.query_one(
            "SELECT r.run_id FROM runs r WHERE r.project_id = ? AND r.status = 'COMPLETED' AND EXISTS (SELECT 1 FROM"
            " tasks t WHERE t.run_id = r.run_id AND t.status = 'ACCEPTED' AND t.merge_commit IS NOT NULL)"
            " ORDER BY COALESCE(r.finished_at, r.started_at) DESC, r.rowid DESC LIMIT 1", (project_id,),
        )
        return row["run_id"] if row else None

    def _pr_body(self, run, commit: str) -> str:
        tasks = self.storage.query_all(
            """SELECT t.title, (SELECT report_json FROM attempts a WHERE a.task_id = t.task_id
                   AND a.attempt_no = t.attempt_no AND a.report_json IS NOT NULL ORDER BY a.rowid DESC LIMIT 1) AS report
               FROM tasks t WHERE t.run_id = ? AND t.status = 'ACCEPTED' AND t.merge_commit IS NOT NULL
               ORDER BY t.rowid""", (run["run_id"],),
        )
        checks = [
            {key: check.get(key) for key in ("name", "exit_code", "passed")}
            for task in tasks
            for check in self.storage.loads(task["report"], {}).get("verification_results", [])
        ]
        closing = self._completion_payload(run["run_id"]).get("closing_check")
        undo = self.undo_that_made(run["project_id"], commit)
        if undo and (closing or {}).get("commit") != commit:  # F85: made after the run's own check
            closing = {"status": "PASSED"} if undo["verified"] else None
        body = build_pr_body(
            title=run["title"], goal=run["goal"], merged_tasks=tasks, verification_results=checks,
            closing_check={"commit": commit, "passed": bool(closing and closing["status"] == "PASSED")},
        )
        # The formatter assumes a check ran. Don't report a missing check as a failure.
        if not closing:
            body = body.replace(f"Closing check at `{commit}` failed.", "Closing check not run.")
        return body

    def _pr_credential(
        self, host: str, project_id: str, token_ref: str | None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """(credential, None), or (None, outcome and reason). The token file the pull-request settings name wins;
        without one, the order every git call uses (F67). May wait on the network, as `upstream_credential`."""
        if token_ref:
            try:
                token = resolve_secret_ref(token_ref)
            except (SecretResolutionError, ValueError, OSError):
                return None, {"outcome": "auth_failed", "reason": "Cannot resolve GitHub token reference"}
            return {"host": host, "token": token, "username": "x-access-token"}, None
        if credential := self.upstream_credential(host, project_id):
            return credential, None
        login = integrations.git_login(self.config, host)
        if login and login["state"] == "needs_reconnect":
            return None, {"outcome": "login_reconnect", "reason": login_reconnect_text(login)}
        connect = f"connect {login['name']} in Integrations, " if login else ""
        return None, {"outcome": "auth_failed", "reason": f"No token for {host}: {connect}store a token for the "
                      "host, or name a token file in the GitHub PR settings"}

    def _publish_pr(self, row, push_url, http) -> dict[str, Any]:
        """Runs on a worker thread, outside any transaction: the token is resolved here, right before git runs."""
        pid = row["project_id"]
        project = self.get_project(pid)
        cfg = project["config"]
        settings = cfg.get("github_pr") or {}
        target = self.pull_request_target(project)
        if not target["available"]:
            return {"outcome": "disabled", "reason": target["message"]}
        if not target["enabled"]:
            return {"outcome": "disabled", "reason": "GitHub pull requests are disabled"}
        protected = cfg["git"]["protected_branches"]
        if row["head_branch"] in {b.removeprefix("refs/heads/") for b in protected}:
            return {"outcome": "push_rejected", "reason": "Pull request head is protected"}
        if target["repository"]:
            owner, repo = target["repository"].split("/")
        else:
            source = self.pr_source_path(pid) if self.pr_source_path else None
            source = source or cfg["git"].get("remote_clone_path")
            try:
                if not source or not Path(source).is_absolute():
                    raise ValueError
                origin = subprocess.run(
                    ["git", "-C", source, "config", "--local", "--get", "remote.origin.url"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=10,
                )
                owner, repo = parse_github_remote(origin.stdout.strip())
            except (ValueError, OSError, subprocess.SubprocessError):
                return {"outcome": "not_found", "reason": "Cannot read a GitHub origin. Set repository to owner/repo."}
        host = target["host"]
        credential, refused = self._pr_credential(host, pid, settings.get("token_ref"))
        if refused:
            return refused
        token = credential["token"]
        run = self.get_run(row["run_id"])
        result = publish_run_pull_request(
            self.config.bare_repos_dir / f"{pid}.git", commit=row["commit"], head_branch=row["head_branch"],
            base_branch=row["base_branch"], protected_branches=protected, owner=owner, repo=repo, token=token,
            title=run["title"], body=self._pr_body(run, row["commit"]), http=http, host=host,
            push_url=push_url if push_url is not None else target["remote"],
            # The App path: the API of the same GitHub the login was made on.
            api_base=integrations.pull_request_api(self.config, host) or DEFAULT_API_BASE,
        )
        if credential.get("source") == "integration" and result["outcome"] in ("auth_failed", "not_found"):
            return {"outcome": "login_no_access",
                    "reason": login_no_access_text(credential.get("login") or {}, f"{owner}/{repo}")}
        return result

    async def reap_pull_requests(self, *, push_url: str | None = None, http: httpx.BaseTransport | None = None) -> None:
        candidates = self.storage.query_all(
            "SELECT * FROM run_pull_requests WHERE status = 'PENDING' OR "
            "(status = 'PUBLISHING' AND (julianday('now') - julianday(updated_at)) * 86400 >= ?)",
            (PUBLISH_TIMEOUT_SEC,),
        )
        for row in candidates:
            rid = row["run_id"]
            with self.storage.transaction() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if row["status"] == "PUBLISHING":
                    conn.execute(
                        "UPDATE run_pull_requests SET status = 'PENDING' WHERE run_id = ? AND status = 'PUBLISHING' "
                        "AND updated_at = ? AND attempts = ?", (rid, row["updated_at"], row["attempts"]),
                    )
                claimed = conn.execute(
                    """UPDATE run_pull_requests SET status = 'PUBLISHING', attempts = min(attempts + 1, ?),
                       updated_at = ? WHERE run_id = ? AND status = 'PENDING' AND attempts = ? AND "commit" = ?""",
                    (MAX_ATTEMPTS, utc_now_iso(), rid, row["attempts"], row["commit"]),
                )
                if not claimed.rowcount:
                    continue
                claim = self.get_pull_request(rid)
            if row["attempts"] >= MAX_ATTEMPTS:
                result = {"outcome": "error", "reason": "Publication timed out"}
            else:
                try:
                    result = await asyncio.to_thread(self._publish_pr, claim, push_url, http)
                except Exception:
                    # Never persist or log arbitrary transport exceptions containing credentials.
                    result = {"outcome": "error", "reason": "GitHub publication failed"}
            self._finish_pr(claim, result)

    def _finish_pr(self, row, result) -> None:
        outcome = result["outcome"]
        opened = outcome in ("opened", "updated")
        retry = outcome in ("error", "network") and row["attempts"] < MAX_ATTEMPTS
        status = "OPENED" if opened else "FAILED"
        reason = (result.get("reason") or "Publication failed")[:300]
        error = None if opened else reason
        if retry:
            status, outcome, error = "PENDING", row["outcome"], row["error"]
        rid, pid = row["run_id"], row["project_id"]
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            saved = conn.execute(
                """UPDATE run_pull_requests SET status = ?, updated_at = ?, pr_number = ?, pr_url = ?, outcome = ?,
                   error = ? WHERE run_id = ? AND status = 'PUBLISHING' AND attempts = ? AND "commit" = ?
                   AND updated_at = ?""",
                (status, utc_now_iso(), result.get("number"), result.get("html_url"), outcome, error,
                 rid, row["attempts"], row["commit"], row["updated_at"]),
            )
            if not saved.rowcount or retry:
                return
            if opened:
                payload = {key: row[key] for key in ("run_id", "head_branch", "base_branch", "commit")}
                payload.update(pr_number=result["number"], pr_url=result["html_url"], updated=outcome == "updated")
            else:
                # `pushed`: the commit is, or after a lost answer may be, on the host all the same (F85: it counts as sent).
                payload = {"run_id": rid, "outcome": outcome, "reason": reason, "commit": row["commit"],
                           "pushed": bool(result.get("pushed") or outcome in ("error", "network") or row["attempts"] > 1)}
            event = self._emit_event(
                conn=conn, project_id=pid, run_id=rid, actor_kind="broker", actor_id="scheduler",
                event_type="run.pr_opened" if opened else "run.pr_failed", severity="SUCCESS" if opened else "WARN",
                summary=f"Pull request {outcome} for run {rid}"[:500], payload=payload,
            )
        self._broadcast_events([event], pid)
