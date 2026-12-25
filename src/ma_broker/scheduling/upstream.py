"""F67: a project's upstream repository as the Broker records it. Fetching and pushing happen in
`ma_git.upstream`, off the event loop, and the methods here adopt what was fetched in a short transaction (the
rule for anything that reaches a network, see T9). One method here may itself wait on the network:
`upstream_credential`, when a login has to renew its token; it refuses to run on the event loop."""

from __future__ import annotations

import asyncio
import logging
import subprocess
from typing import Any

from ma_core import integrations
from ma_core.config import utc_now_iso
from ma_core.git_credentials import get_host_credential, host_credential_status
from ma_core.security import SecretResolutionError, resolve_secret_ref
from ma_git.upstream import AUTH_REQUIRED_TEXT, RESULT_BRANCH_PREFIX, UpstreamError, normalize_upstream_url

from ma_broker.scheduling.common import StateConflictError


logger = logging.getLogger(__name__)
_ZERO = "0" * 40


def _login_info(login: dict[str, Any]) -> dict[str, str]:
    return {key: login.get(key) for key in ("integration", "account", "access_url") if login.get(key)}


def login_no_access_text(login: dict[str, Any], repository: str = "this repository") -> str:
    who = f"The {login.get('name') or 'saved'} login" + (f" as {login['account']}" if login.get("account") else "")
    where = f" ({login['access_url']})" if login.get("access_url") else ""
    return f"{who} cannot reach {repository}. Add it to the repositories the app may reach{where}, or check the address."


def login_reconnect_text(login: dict[str, Any]) -> str:
    who = f"The {login.get('name') or 'saved'} login" + (f" as {login['account']}" if login.get("account") else "")
    return f"{who} has expired or was revoked. Connect it again in Integrations."


class UpstreamMixin:
    def _upstream_git(self, project_id: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "--no-replace-objects", "--git-dir", str(self.config.bare_repos_dir / f"{project_id}.git"), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )

    def project_upstream(self, project_id: str) -> dict[str, Any]:
        """The project's upstream: address (never with a credential), branch, the host its token is stored under,
        the Broker's own branch that mirrors it and the default name of the result branch."""
        project = self.get_project(project_id)
        if not project:
            raise LookupError(f"Project '{project_id}' not found")
        upstream = project["config"].get("upstream")
        if not upstream:
            raise StateConflictError(f"Project '{project_id}' has no upstream repository")
        git_cfg = project["config"]["git"]
        url, host = normalize_upstream_url(upstream["url"])
        integration = git_cfg.get("integration_branch", "agent/integration").removeprefix("refs/heads/")
        protected = [str(name).removeprefix("refs/heads/") for name in git_cfg.get("protected_branches") or []]
        return {
            "url": url, "branch": upstream["branch"], "host": host, "local_branch": protected[0] if protected else upstream["branch"],
            "protected_branches": protected, "integration_branch": integration,
            "push_branch": RESULT_BRANCH_PREFIX + integration.replace("/", "-"),
            "integration_commit": project["integration_commit"],
        }

    def _github_pr_token(self, project_id: str | None) -> str | None:
        project = self.get_project(project_id) if project_id else None
        ref = ((project or {}).get("config", {}).get("github_pr") or {}).get("token_ref")
        if not ref:
            return None
        try:
            return resolve_secret_ref(ref) or None
        except (SecretResolutionError, ValueError, OSError):
            return None

    def upstream_credential(self, host: str | None, project_id: str | None = None) -> dict[str, Any] | None:
        """The credential git gets for `host` and where it came from (`source`). One order, for every caller:

        1. `operator`: the token the operator stored for the host;
        2. `integration`: the login of a switched-on, connected integration that speaks for the host, asked
           through `ma_core.integrations` so that its switch is respected (`login` says whose it is, no secret);
        3. `github_pr`: for github.com, the token file the project's GitHub PR settings name (F45).

        Step 2 may renew the token over the network, so this runs right before git does, on a thread: never on
        the event loop (refused here) and never inside a database transaction. Never return it to a client."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("upstream_credential may wait on the network: call it from a thread")
        if not host:
            return None
        stored = get_host_credential(self.config.data_dir, host)
        if stored:
            return stored
        if login := integrations.git_credentials(self.config, host):
            return {"host": host, "token": login[1], "username": login[0], "source": "integration",
                    "login": integrations.git_login(self.config, host)}
        if host == "github.com" and (token := self._github_pr_token(project_id)):
            return {"host": host, "token": token, "username": "x-access-token", "source": "github_pr"}
        return None

    def upstream_credential_status(self, host: str | None, project_id: str | None = None) -> dict[str, Any] | None:
        """What git would use for the host now, in the order of `upstream_credential`, for Studio to show. Holds
        no secret and never waits on the network: a login's account and "since" come from its saved state. When
        nothing is in use but a switched-on integration speaks for the host, `set` is False and `login` says where
        that login stands (not connected, or to be connected again)."""
        if not host:
            return None
        if status := host_credential_status(self.config.data_dir, host):
            return status
        login = integrations.git_login(self.config, host)
        if login and login["state"] == "connected":
            return {"host": host, "set": True, "username": None, "set_at": login["since"], "source": "integration",
                    "expires_at": None, "login": login}
        if host == "github.com" and self._github_pr_token(project_id):
            return {"host": host, "set": True, "username": "x-access-token", "set_at": None, "source": "github_pr",
                    "expires_at": None, "login": login}
        return {"host": host, "set": False, "source": None, "login": login} if login else None

    def explain_upstream_failure(
        self, error: UpstreamError, host: str | None, credential: dict[str, Any] | None,
    ) -> UpstreamError:
        """A refused git call in the operator's terms when a login is involved: the login cannot reach the
        repository (with the page where that is changed), the login must be connected again, or connecting is
        one of the ways in. Anything else is returned as it is. Reads this machine's disk only."""
        if credential and credential.get("source") == "integration":
            if error.code not in ("auth_failed", "not_found"):
                return error
            login = credential.get("login") or {}
            return UpstreamError("login_no_access", login_no_access_text(login), error.detail, info=_login_info(login))
        if credential or error.code != "auth_required":
            return error
        login = integrations.git_login(self.config, host)
        if not login:
            return error
        if login["state"] == "needs_reconnect":
            return UpstreamError("login_reconnect", login_reconnect_text(login), error.detail, info=_login_info(login))
        how = f"connect {login['name']} in Integrations, or store a token for the host"
        return UpstreamError("auth_required", AUTH_REQUIRED_TEXT.format(how=how), error.detail, info=_login_info(login))

    def upstream_local_commit(self, project_id: str, local_branch: str) -> str | None:
        head = self._upstream_git(project_id, "show-ref", "--verify", "--hash", f"refs/heads/{local_branch}")
        return head.stdout.strip() or None if head.returncode == 0 else None

    def adopt_upstream_import(self, project_id: str, *, branch: str, commit: str, actor_id: str = "operator") -> dict[str, Any]:
        """Start the project from the commit just fetched into `refs/heads/import/<branch>`, as a pushed import
        does, and keep the Broker's copy of the upstream branch at that commit."""
        result = self.import_project_code(
            project_id, branch=branch, expected_commit=commit, actor_id=actor_id, from_upstream=True,
        )
        local = self.project_upstream(project_id)["local_branch"]
        if local != self.project_upstream(project_id)["integration_branch"]:
            created = self._upstream_git(project_id, "update-ref", "--no-deref", f"refs/heads/{local}", commit, _ZERO)
            if created.returncode and self.upstream_local_commit(project_id, local) != commit:
                logger.warning("Could not create %s for %s: %s", local, project_id, created.stderr.strip()[-200:])
        return result

    def upstream_status(self, project_id: str, fetched_ref: str) -> dict[str, Any]:
        """Compare the upstream commit pinned under `fetched_ref` with the Broker's copy, then drop the pin.
        Read-only for everything the Broker records."""
        try:
            upstream = self.project_upstream(project_id)
            new = self._upstream_git(project_id, "rev-parse", "--verify", "--quiet", f"{fetched_ref}^{{commit}}").stdout.strip()
            old = self.upstream_local_commit(project_id, upstream["local_branch"])

            def count(span: str) -> int:
                counted = self._upstream_git(project_id, "rev-list", "--count", span)
                return int(counted.stdout.strip() or 0) if counted.returncode == 0 else 0

            behind = count(f"{old}..{new}") if old and new else 0
            ahead = count(f"{new}..{old}") if old and new else 0
            return {
                "checked_at": utc_now_iso(), "branch": upstream["branch"], "upstream_commit": new or None,
                "local_commit": old, "behind": behind, "ahead": ahead,
                "fast_forward": bool(new) and (not old or ahead == 0) and (not old or behind > 0),
            }
        finally:
            self._upstream_git(project_id, "update-ref", "--no-deref", "-d", fetched_ref)

    def fast_forward_upstream(self, project_id: str, fetched_ref: str, actor_id: str = "operator") -> dict[str, Any]:
        """Move the Broker's copy of the upstream branch to the commit pinned under `fetched_ref`, fast-forward
        only, then drop the pin. An operator action; it never touches the integration branch or the upstream."""
        event = None
        try:
            with self.storage.transaction() as conn:
                conn.execute("BEGIN IMMEDIATE")
                upstream = self.project_upstream(project_id)
                local = upstream["local_branch"]
                ref = f"refs/heads/{local}"
                if local == upstream["integration_branch"]:
                    raise UpstreamError("git_error", f"'{local}' is the integration branch and cannot mirror the upstream")
                resolved = self._upstream_git(project_id, "rev-parse", "--verify", "--quiet", f"{fetched_ref}^{{commit}}")
                if resolved.returncode:
                    raise UpstreamError("git_error", "The fetched upstream branch holds no commit")
                new = resolved.stdout.strip()
                old = self.upstream_local_commit(project_id, local)
                result = {"outcome": "up_to_date", "branch": local, "old_commit": old, "new_commit": new, "commits": 0}
                if old == new:
                    return result
                if old and self._upstream_git(project_id, "merge-base", "--is-ancestor", old, new).returncode:
                    raise UpstreamError(
                        "not_fast_forward",
                        f"The upstream branch '{upstream['branch']}' ({new[:8]}) does not contain the Broker's copy "
                        f"({old[:8]}): its history was rewritten. Nothing was changed.",
                    )
                counted = self._upstream_git(project_id, "rev-list", "--count", f"{old}..{new}" if old else new)
                commits = int(counted.stdout.strip() or 0) if counted.returncode == 0 else 0
                moved = self._upstream_git(project_id, "update-ref", "--no-deref", ref, new, old or _ZERO)
                if moved.returncode:
                    raise UpstreamError("git_error", f"Could not update '{ref}': {moved.stderr.strip()[-200:]}")
                try:
                    event = self._emit_event(
                        conn=conn, event_type="project.upstream_synced", severity="INFO", project_id=project_id,
                        actor_kind="human", actor_id=actor_id,
                        summary=f"Fast-forwarded '{local}' to the upstream's {new[:8]} ({commits} new commit(s))",
                        payload={"branch": local, "old_commit": old, "new_commit": new, "commits": commits},
                    )
                    conn.commit()
                except Exception:
                    if old:
                        self._upstream_git(project_id, "update-ref", "--no-deref", ref, old, new)
                    else:
                        self._upstream_git(project_id, "update-ref", "--no-deref", "-d", ref, new)
                    raise
                result.update(outcome="synced", commits=commits)
        finally:
            self._upstream_git(project_id, "update-ref", "--no-deref", "-d", fetched_ref)
        if event:
            self._broadcast_events([event], project_id)
        return result

    def last_upstream_push(self, project_id: str, branch: str) -> dict[str, Any] | None:
        """When this branch of the upstream got a result last, and which commit."""
        row = self.storage.query_one(
            "SELECT occurred_at, json_extract(event_json, '$.payload.commit') AS commit_id FROM events"
            " WHERE project_id = ? AND event_type = 'project.upstream_pushed'"
            " AND json_extract(event_json, '$.payload.branch') = ? ORDER BY seq DESC LIMIT 1", (project_id, branch),
        )
        return {"at": row["occurred_at"], "branch": branch, "commit": row["commit_id"]} if row else None

    def record_upstream_push(self, project_id: str, pushed: dict[str, Any], actor_id: str = "operator") -> None:
        """Also for a branch that had the commit already, unless that is what was recorded last."""
        last = self.last_upstream_push(project_id, pushed["branch"])
        if pushed["outcome"] == "up_to_date" and last and last["commit"] == pushed["commit"]:
            return
        with self.storage.transaction() as conn:
            event = self._emit_event(
                conn=conn, event_type="project.upstream_pushed", severity="INFO", project_id=project_id,
                actor_kind="human", actor_id=actor_id,
                summary=f"Pushed {pushed['commit'][:8]} to the upstream branch '{pushed['branch']}'",
                payload={key: pushed.get(key) for key in ("branch", "commit", "old_commit")},
            )
        self._broadcast_events([event], project_id)
