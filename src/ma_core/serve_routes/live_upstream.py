"""`/api/live` routes for a project's upstream repository and for git host tokens (F67). Operator only: these are
Studio routes behind the serve middleware; no MCP tool or Brain RPC calls them. A timer rule (F49), which acts
for the operator, syncs the same way before it opens a run (`TimerRulesMixin._timer_upstream_sync`).

Anything that waits on a git host runs on a job thread (or `to_thread` for the short probes), never on the
server's event loop and never inside a database transaction; the job then adopts the result on the loop in one
short scheduler call. That includes looking up the host's credential (`run_with_credential`): a login may renew
its token over the network first. A job's step and result are read from GET
`/api/live/projects/{id}/upstream/job`; like a landing job, the latest one of each project is kept until the
process restarts.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from typing import Any, TypeVar

from fastapi import FastAPI, HTTPException, Response

from ma_broker.scheduler import BrokerScheduler, StateConflictError
from ma_core.config import BrokerConfig
from ma_core.git_credentials import (
    GitCredentialError, list_host_credentials, normalize_host, remove_host_credential, set_host_credential,
)
from ma_core.land_jobs import LandJobBusy, LandJobs
from ma_core.messages import tr
from ma_git.upstream import (
    UpstreamError, fetch_upstream, normalize_upstream_url, probe_upstream, push_commit, valid_branch_name,
)


logger = logging.getLogger(__name__)
CHECK_TIMEOUT_SEC = 120
RESULT_PUSH_TIMEOUT_SEC = 600
ADOPT_TIMEOUT_SEC = 120


T = TypeVar("T")


def upstream_http_error(exc: UpstreamError, status_code: int = 400) -> HTTPException:
    return HTTPException(status_code=status_code, detail=exc.as_dict())


def run_with_credential(
    sched: BrokerScheduler, host: str | None, project_id: str | None, call: Callable[[dict[str, Any] | None], T],
) -> T:
    """Look up the host's credential right before git runs, run `call(credential)`, and put a refusal in the
    operator's terms when a login is involved (`explain_upstream_failure`). Call it on a thread: the lookup may
    renew a login's token over the network."""
    credential = sched.upstream_credential(host, project_id)
    try:
        return call(credential)
    except UpstreamError as exc:
        raise sched.explain_upstream_failure(exc, host, credential) from None


def register_live_upstream_routes(app: FastAPI, *, cfg: BrokerConfig, sched: BrokerScheduler) -> None:
    jobs = app.state.upstream_jobs = LandJobs()
    app.state.upstream_jobs = jobs

    def start_job(project_id: str, action: str, work: Callable[[Callable[[str], None], Callable[..., Any]], dict[str, Any]]) -> dict[str, Any]:
        """Run `work(progress, on_loop)` on a thread. `on_loop(fn, *args)` runs a scheduler call on the server's
        loop: scheduler events go to asyncio queues. A failure becomes the job's result, in words that hold no
        credential (an UpstreamError's message, or only the type of anything unexpected)."""
        loop = asyncio.get_running_loop()

        def on_loop(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            async def call() -> Any:
                return fn(*args, **kwargs)

            return asyncio.run_coroutine_threadsafe(call(), loop).result(timeout=ADOPT_TIMEOUT_SEC)

        def runner(job_id: str, progress: Callable[[str], None]) -> dict[str, Any]:
            try:
                return {"action": action, **work(progress, on_loop)}
            except UpstreamError as exc:
                outcome = "refused" if exc.code in ("not_fast_forward", "protected_target") else "failed"
                return {"action": action, "outcome": outcome, **exc.as_dict()}
            except (StateConflictError, LookupError, ValueError) as exc:
                return {"action": action, "outcome": "failed", "code": "state", "message": str(exc)[:300]}
            except Exception as exc:  # noqa: BLE001 - the job's result must say it failed, without quoting anything
                logger.warning("Upstream %s job for %s failed: %s", action, project_id, type(exc).__name__)
                return {"action": action, "outcome": "failed", "code": "internal", "message": f"Unexpected {type(exc).__name__}"}

        try:
            return jobs.start(project_id, runner)
        except LandJobBusy:
            raise HTTPException(
                status_code=409,
                detail=tr("upstream.busy", project_id=project_id),
            ) from None

    def start_import(project_id: str) -> dict[str, Any]:
        """Fetch the upstream branch into the staging ref a pushed import uses, then adopt it the same way."""
        upstream = sched.project_upstream(project_id)
        bare_repo = cfg.bare_repos_dir / f"{project_id}.git"

        def work(progress: Callable[[str], None], on_loop: Callable[..., Any]) -> dict[str, Any]:
            progress("fetch")
            branch = upstream["branch"]
            commit = run_with_credential(sched, upstream["host"], project_id, lambda credential: fetch_upstream(
                bare_repo, upstream["url"], branch=branch, dest_ref=f"refs/heads/import/{branch}", credential=credential,
            ))
            progress("adopt")
            on_loop(sched.adopt_upstream_import, project_id, branch=branch, commit=commit)
            return {"outcome": "imported", "branch": branch, "commit": commit}

        return start_job(project_id, "import", work)

    app.state.start_upstream_import = start_import

    def start_baseline_sync(project_id: str) -> dict[str, Any]:
        """B136, one operator action: fetch the upstream branch, fast-forward the Broker's copy of it (refused, with
        nothing changed, when the upstream's history was rewritten), then bring that commit into the integration
        branch (`bring_baseline_in`: fast-forward, merge, or a conflict that changes nothing)."""
        upstream = sched.project_upstream(project_id)
        if not upstream["integration_commit"]:
            raise StateConflictError(f"Project '{project_id}' has no code yet")
        label = f"{upstream['branch']} of {upstream['url']}"

        def work(progress: Callable[[str], None], on_loop: Callable[..., Any]) -> dict[str, Any]:
            progress("fetch")
            pin = f"refs/ma-upstream/{uuid.uuid4().hex}"
            run_with_credential(sched, upstream["host"], project_id, lambda credential: fetch_upstream(
                cfg.bare_repos_dir / f"{project_id}.git", upstream["url"], branch=upstream["branch"], dest_ref=pin,
                credential=credential,
            ))
            progress("update")
            mirrored = on_loop(sched.fast_forward_upstream, project_id, pin)
            progress("merge")
            outcome = on_loop(sched.bring_baseline_in, project_id, mirrored["new_commit"], kind="upstream", label=label)
            return {**outcome, "upstream": mirrored}

        return start_job(project_id, "sync_baseline", work)

    app.state.start_baseline_sync = start_baseline_sync

    def upstream_or_http(project_id: str) -> dict[str, Any]:
        try:
            return sched.project_upstream(project_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except UpstreamError as exc:
            raise upstream_http_error(exc) from exc

    # ---------------------------------------------------------------- host tokens

    @app.get("/api/live/git-credentials")
    async def live_list_git_credentials(response: Response) -> dict[str, Any]:
        """Which hosts have a token, and since when. Never a token."""
        response.headers["Cache-Control"] = "no-store"
        try:
            return {"hosts": list_host_credentials(cfg.data_dir)}
        except GitCredentialError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None

    @app.put("/api/live/git-credentials")
    async def live_set_git_credential(body: dict[str, Any]) -> dict[str, Any]:
        """Store or replace the token for a host, named directly (`host`) or by a git address (`url`). The body is
        read as a plain dict so no validation error can echo the token back."""
        try:
            host = str(body.get("host") or "").strip()
            if not host and body.get("url"):
                host = normalize_upstream_url(str(body["url"]))[1] or ""
            if not host:
                raise GitCredentialError("Name the host the token is for; a local path needs no token")
            token, username = body.get("token"), body.get("username")
            if not isinstance(token, str) or (username is not None and not isinstance(username, str)):
                raise GitCredentialError("The token must be text")
            return {"credential": set_host_credential(cfg.data_dir, host, token.strip(), username=(username or "").strip() or None)}
        except UpstreamError as exc:
            raise upstream_http_error(exc) from None
        except GitCredentialError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.delete("/api/live/git-credentials/{host}")
    async def live_remove_git_credential(host: str) -> dict[str, Any]:
        try:
            return {"host": normalize_host(host), "removed": remove_host_credential(cfg.data_dir, host)}
        except GitCredentialError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    # ---------------------------------------------------------------- a project's upstream

    @app.get("/api/live/projects/{project_id}/upstream/job")
    async def live_upstream_job(project_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return {"project_id": project_id, "job": jobs.get(project_id)}

    @app.get("/api/live/projects/{project_id}/upstream")
    async def live_project_upstream(project_id: str, response: Response, check: bool = False) -> dict[str, Any]:
        """The project's upstream as the Broker records it. With `check=true` the Broker also asks the upstream
        now (a fetch pinned under a temporary ref) and says how many commits it has that the Broker's copy lacks.
        Nothing polls this: Studio asks when the operator opens the project or presses the button."""
        response.headers["Cache-Control"] = "no-store"
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        if not project["config"].get("upstream"):
            return {"project_id": project_id, "upstream": None}
        upstream = upstream_or_http(project_id)
        result: dict[str, Any] = {
            "project_id": project_id,
            "upstream": {key: upstream[key] for key in ("url", "branch", "host", "local_branch", "push_branch")},
            "credential": sched.upstream_credential_status(upstream["host"], project_id),
            "local_commit": sched.upstream_local_commit(project_id, upstream["local_branch"]),
            "integration_commit": upstream["integration_commit"],
            "job": jobs.get(project_id),
        }
        if check and upstream["integration_commit"]:
            pin = f"refs/ma-upstream/{uuid.uuid4().hex}"

            def look() -> dict[str, Any]:
                run_with_credential(sched, upstream["host"], project_id, lambda credential: fetch_upstream(
                    cfg.bare_repos_dir / f"{project_id}.git", upstream["url"], branch=upstream["branch"], dest_ref=pin,
                    credential=credential, timeout=CHECK_TIMEOUT_SEC,
                ))
                return sched.upstream_status(project_id, pin)

            try:
                result["check"] = await asyncio.to_thread(look)
            except UpstreamError as exc:
                result["check"] = {"error": exc.as_dict()}
            # Looking may have found out that a login must be connected again: say what holds now.
            result["credential"] = sched.upstream_credential_status(upstream["host"], project_id)
        return result

    @app.post("/api/live/projects/{project_id}/upstream/sync")
    async def live_upstream_sync(project_id: str) -> dict[str, Any]:
        """Fetch the upstream branch and fast-forward the Broker's copy of it; refused when that is not a
        fast-forward. The integration branch is not touched: the existing "integration is behind the main branch"
        check then offers that step."""
        upstream = upstream_or_http(project_id)
        if not upstream["integration_commit"]:
            raise HTTPException(status_code=409, detail=f"Project '{project_id}' has no code yet")

        def work(progress: Callable[[str], None], on_loop: Callable[..., Any]) -> dict[str, Any]:
            progress("fetch")
            pin = f"refs/ma-upstream/{uuid.uuid4().hex}"
            run_with_credential(sched, upstream["host"], project_id, lambda credential: fetch_upstream(
                cfg.bare_repos_dir / f"{project_id}.git", upstream["url"], branch=upstream["branch"], dest_ref=pin,
                credential=credential,
            ))
            progress("update")
            return on_loop(sched.fast_forward_upstream, project_id, pin)

        return {"job": start_job(project_id, "sync", work)}

    @app.post("/api/live/projects/{project_id}/upstream/push")
    async def live_upstream_push(project_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Push the integration branch's commit to the upstream under a branch of its own (default
        `bswat/<integration branch>`). Never to a protected branch, the branch the project follows or the
        upstream's default branch; never forced; no tags; no deletion."""
        upstream = upstream_or_http(project_id)
        commit = upstream["integration_commit"]
        if not commit:
            raise HTTPException(status_code=409, detail=f"Project '{project_id}' has no code yet")
        if sched.undo_open(project_id):
            raise HTTPException(status_code=409, detail=tr("undo.delivery_waits"))
        target = str((body or {}).get("branch") or "").strip().removeprefix("refs/heads/") or upstream["push_branch"]
        refuse = [*upstream["protected_branches"], upstream["branch"], upstream["local_branch"], "main", "master"]
        if not valid_branch_name(target):
            raise upstream_http_error(UpstreamError("invalid_branch", f"'{target[:100]}' is not a valid branch name"))
        if target.casefold() in {name.casefold() for name in refuse}:
            raise upstream_http_error(UpstreamError(
                "protected_target", f"'{target}' is a protected branch. The result is pushed to a branch of its own.",
            ))

        def push(progress: Callable[[str], None], credential: dict[str, Any] | None) -> dict[str, Any]:
            progress("check")
            try:
                default_branch = probe_upstream(upstream["url"], credential=credential)["default_branch"]
            except UpstreamError as exc:
                if exc.code not in ("empty_repository", "branch_required"):
                    raise
                default_branch = None
            if default_branch and target.casefold() == default_branch.casefold():
                raise UpstreamError(
                    "protected_target", f"'{target}' is the upstream's default branch. The result is pushed to a branch of its own.",
                )
            progress("push")
            pushed = push_commit(
                cfg.bare_repos_dir / f"{project_id}.git", remote=upstream["url"], commit=commit, branch=target,
                refuse_branches=[*refuse, default_branch], credential=credential, host=upstream["host"],
                timeout=RESULT_PUSH_TIMEOUT_SEC,
            )
            if pushed.get("code"):
                # Git itself failed: the same codes, and the same words about a login, as a fetch that failed.
                raise UpstreamError(pushed["code"], "The push to the upstream failed.", pushed["reason"])
            return pushed

        def work(progress: Callable[[str], None], on_loop: Callable[..., Any]) -> dict[str, Any]:
            pushed = run_with_credential(sched, upstream["host"], project_id, lambda credential: push(progress, credential))
            if pushed["outcome"] in ("pushed", "up_to_date"):
                on_loop(sched.record_upstream_push, project_id, pushed)
                return pushed
            outcome = {"push_rejected": "rejected", "refused": "refused"}.get(pushed["outcome"], "failed")
            return {"outcome": outcome, "code": pushed["outcome"], "message": pushed["reason"], "branch": target, "commit": commit}

        return {"job": start_job(project_id, "push", work)}
