"""B136: `/api/live` routes for the one "Sync" action of a project: bring the baseline's new changes into the
integration branch, decided from the project's recorded source (`sched.project_source`), never from a Studio card.

- `GET /api/live/projects/{id}/sync`: what a click does now, read-only, like `.../delivery`: `{kind, available,
  reason_code, reason, behind, ahead, changed, details, open_sync, integration_branch, merge_verified}`. `behind`: baseline commits the integration
  branch lacks (None: not known without asking a node, or the check failed); `ahead`: integration commits the
  baseline lacks, which is what Deliver would bring there (0 when both hold the same files). A plain folder on the Broker's machine has `changed`
  instead of `behind`, from a snapshot compared with what it last held.
- `GET /api/live/projects/{id}/integration/diff`: what Deliver would bring there, file by file, bounded like a task's
  diff (`ma_git/task_diff.py`), with the tasks each file was changed by. Read-only; it asks no Git host.
- `POST /api/live/projects/{id}/sync`: the click. Per kind: `local_git` answers at once; `upstream` starts a job
  (GET `.../upstream/job`); `local_folder` snapshots then answers; `node_git` / `node_folder` start a node operation
  (GET `/api/live/diagnostics/{diag_id}`, its result carries `sync`); `several` (a project with several sources)
  fetches them all and answers when it is done, with `sources`: one entry each. Its GET has the same `sources` and
  asks no Git host, so a source at an address is `UNKNOWN` there.
- `POST /api/live/projects/{id}/sync/conflict-task`: after a conflict, the operator's confirmed CONFLICT_RESOLVE task.
- `GET /api/live/projects/{id}/sync/{sync_id}`: one sync's record (a merge being verified, a conflict, its task).

Operator only (Studio routes behind the serve middleware). The older routes (`integration/sync`, `upstream/sync`,
`integration/sync-from-node`, `integration/lag`) keep working as they did.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Response

from ma_broker.scheduler import BrokerScheduler, PolicyViolationError, StateConflictError
from ma_broker.scheduling.baseline_sync import post_merge_commands
from ma_broker.scheduling.projects import is_repository_at, uncommitted_at
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.land_jobs import LandJobBusy
from ma_core.messages import tr
from ma_core.serve_routes._support import _publish_canvas_policies
from ma_core.serve_routes.live_upstream import CHECK_TIMEOUT_SEC, run_with_credential
from ma_git.task_diff import TaskDiffUnavailable, read_batch
from ma_git.upstream import UpstreamError, fetch_upstream
from ma_studio.models import StudioStore, canvases_by_project, resolve_project_canvases


def sync_kind(source: dict[str, Any] | None) -> str | None:
    """The kind of "Sync" a recorded source has; None: nowhere to sync from (pushed code, or nothing recorded)."""
    kind = (source or {}).get("kind")
    if kind in ("upstream", "several"):
        return kind
    if kind in ("local_dir", "node_dir"):
        return f"{'local' if kind == 'local_dir' else 'node'}_{'git' if source['is_git'] else 'folder'}"
    return None


def main_branch(project: dict[str, Any]) -> str:
    return str((project["config"]["git"].get("protected_branches") or ["main"])[0]).removeprefix("refs/heads/")


def batch_base(sched: BrokerScheduler, project: dict[str, Any]) -> str | None:
    """What is delivered already: the commit the newest code is compared with. A repository on this machine is asked
    for its branch now; the Broker's own copy of the project need not have one. Raises ValueError; blocks on Git."""
    project_id = project["project_id"]
    source = sched.project_source(project_id)
    kind = sync_kind(source)
    if kind == "local_git":
        return sched.integration_lag(project_id, branch=main_branch(project), source_path=source["path"])["branch_commit"]
    if kind == "upstream":  # the Broker's own copy of the branch, as it was fetched last
        return sched.upstream_local_commit(project_id, sched.project_upstream(project_id)["local_branch"])
    return sched.last_source_sync(project_id) if kind == "several" else (source or {}).get("commit")


def register_live_sync_routes(
    app: FastAPI, *, cfg: BrokerConfig, store: StudioStore, sched: BrokerScheduler,
    get_embedded_node_id: Callable[[], str | None],
) -> None:
    def sync_plan(project_id: str, *, changes: bool = False) -> dict[str, Any]:
        """Decided from the source record and the existing checks; blocks on git (and, for an upstream, the
        network): call it on a thread."""
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        source = sched.project_source(project_id)
        kind = sync_kind(source)
        plan: dict[str, Any] = {"project_id": project_id, "kind": kind, "available": False, "reason_code": None,
                                "reason": None, "behind": None, "ahead": None, "changed": None, "details": {},
                                "open_sync": None, "integration_branch": str(project["config"]["git"].get("integration_branch") or "agent/integration").removeprefix("refs/heads/"),
                                # A merge (diverged history) is verified first when task merges are (B22).
                                "merge_verified": bool(post_merge_commands(project["config"]))}

        def refuse(code: str, reason: Any) -> dict[str, Any]:
            return {**plan, "reason_code": code, "reason": str(reason)[:600]}

        def unknown(code: str, reason: Any) -> dict[str, Any]:
            """Enabled, the number hidden: a click asks again and says what it finds."""
            return {**plan, "available": True, "reason_code": code, "reason": str(reason)[:600]}

        if kind is None:
            return refuse("no_source", "The project's code was pushed to the Broker, so there is no source to sync "
                          "from." if source else "The project has no recorded source to sync from.")
        if not project["integration_commit"]:
            return refuse("no_code", "The project has no code yet.")
        sched.settle_baseline_syncs(project_id)
        plan["open_sync"] = sched.latest_open_sync(project_id)
        if (plan["open_sync"] or {}).get("status") == "VERIFYING":
            return refuse("busy", "The last sync's merge is being verified on a Worker.")
        if kind == "several":
            looked_at = utc_now_iso()
            states = plan["sources"] = sched.source_sync_states(project_id)
            plan["ahead"] = sched.baseline_counts(project_id, sched.last_source_sync(project_id))["ahead"]
            known = [state["changed"] for state in states]
            plan["changed"] = True if any(known) else None if None in known else False
            if plan["changed"] is False:
                sched.drop_past_source_conflicts(project_id, nothing_new=looked_at)
                plan["open_sync"] = sched.latest_open_sync(project_id)
            if failed := [state for state in states if state["state"] == "FAILED"]:
                return refuse("check_failed", " ".join(
                    tr("places.of_folder", folder=state["folder"], reason=state["message"]) for state in failed
                ))
            if plan["changed"] is None:
                return unknown("ask_host", tr("places.ask_host"))
            return {**plan, "available": True} if plan["changed"] else refuse("up_to_date", tr("places.up_to_date"))
        if kind == "local_git":
            branch = main_branch(project)
            plan["details"] = {"path": source["path"], "branch": branch}
            if not Path(source["path"]).is_dir():
                return refuse("missing_dir", f"There is no directory at '{source['path']}' any more.")
            try:
                lag = sched.integration_lag(project_id, branch=branch, source_path=source["path"])
            except ValueError as exc:
                return unknown("check_failed", exc)
            plan.update(behind=lag["behind"], ahead=lag["ahead"])
            if changes:
                plan["details"]["uncommitted"] = uncommitted_at(source["path"])
        elif kind == "upstream":
            try:
                upstream = sched.project_upstream(project_id)
            except (LookupError, StateConflictError, UpstreamError) as exc:
                return refuse("upstream", exc)
            plan["details"] = {"url": upstream["url"], "branch": upstream["branch"], "host": upstream["host"],
                               "local_branch": upstream["local_branch"]}
            pin = f"refs/ma-upstream/{uuid.uuid4().hex}"
            try:
                commit = run_with_credential(sched, upstream["host"], project_id, lambda credential: fetch_upstream(
                    cfg.bare_repos_dir / f"{project_id}.git", upstream["url"], branch=upstream["branch"], dest_ref=pin,
                    credential=credential, timeout=CHECK_TIMEOUT_SEC,
                ))
                plan["details"]["upstream_commit"] = commit
                plan.update(sched.baseline_counts(project_id, commit))
            except UpstreamError as exc:
                return unknown("check_failed", exc)
            finally:
                sched._bare_git(project_id, "update-ref", "--no-deref", "-d", pin)
        elif kind == "local_folder":
            plan["details"] = {"path": source["path"]}
            if not Path(source["path"]).is_dir():
                return refuse("missing_dir", f"There is no directory at '{source['path']}' any more.")
            try:
                if is_repository_at(source["path"]):
                    return refuse("kind_changed", f"'{source['path']}' is a git repository now; it was imported as "
                                  "plain files.")
                snap = sched.take_folder_snapshot(project_id, pin=False)
            except (ValueError, StateConflictError) as exc:
                return unknown("check_failed", exc)
            plan["changed"] = snap["changed"]
            plan["ahead"] = sched.baseline_counts(project_id, sched.project_source(project_id)["commit"])["ahead"]
            if not plan["changed"]:
                return {**refuse("up_to_date", f"The files in '{source['path']}' are those the project last took."),
                        "changed": False}
        else:
            plan["details"] = {"node_id": source["node_id"], "path": source["path"]}
            recorded = sched.project_source(project_id)["commit"]
            plan["ahead"] = sched.baseline_counts(project_id, recorded)["ahead"] if recorded else None
            try:
                sched.check_import_node(source["node_id"], get_embedded_node_id())
            except (LookupError, ValueError, StateConflictError) as exc:
                return unknown("node", exc)
            if kind == "node_folder" and not sched.node_supports_baseline_sync(source["node_id"]):
                return refuse("worker_too_old", f"The Worker on node '{source['node_id']}' is too old to snapshot a "
                              "plain folder again; upgrade it first.")
            return unknown("ask_node", f"Only node '{source['node_id']}' can tell what changed; a click asks it.")
        if plan["behind"] == 0:
            return refuse("up_to_date", "The integration branch already has every commit of the baseline.")
        return {**plan, "available": True}

    @app.get("/api/live/projects/{project_id}/sync")
    async def live_project_sync_plan(project_id: str, response: Response, changes: bool = False) -> dict[str, Any]:
        """`changes`: also count what the repository has not committed (`details.uncommitted`), which reads every file's state."""
        response.headers["Cache-Control"] = "no-store"
        return await asyncio.to_thread(sync_plan, project_id, changes=changes)

    @app.get("/api/live/projects/{project_id}/integration/diff")
    def live_batch_diff(project_id: str, response: Response) -> dict[str, Any]:
        # FastAPI runs this synchronous handler in a thread.
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        integration = project["integration_commit"]
        try:
            target = batch_base(sched, project)
            if not integration or not target:
                raise TaskDiffUnavailable(tr("batch.no_base"))
            diff = read_batch(cfg.bare_repos_dir / f"{project_id}.git", target=target, integration=integration)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)[:600]) from exc
        titles = {task["task_id"]: task["title"] for task in sched.storage.query_all(
            "SELECT task_id, title FROM tasks WHERE project_id = ?", (project_id,),
        )}
        undone = sched.undone_tasks(project_id)  # their commits are in the history, not in what is delivered
        response.headers["Cache-Control"] = "no-store"
        return {**diff, "tasks": [{**task, "title": titles.get(task["task_id"], task["task_id"])} for task in diff["tasks"]
                                  if task["task_id"] not in undone]}

    @app.get("/api/live/projects/{project_id}/sync/{sync_id}")
    async def live_project_sync_record(project_id: str, sync_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        record = sched.get_baseline_sync(project_id, sync_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Sync '{sync_id}' not found")
        return record

    syncing: set[str] = set()

    @app.post("/api/live/projects/{project_id}/sync")
    async def live_project_sync(project_id: str) -> dict[str, Any]:
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        source = sched.project_source(project_id)
        kind = sync_kind(source)
        if kind is None:
            raise HTTPException(status_code=400, detail=tr("sync.no_source"))
        if not project["integration_commit"]:
            raise HTTPException(status_code=409, detail=tr("sync.no_code", project_id=project_id))
        if project_id in syncing:
            raise HTTPException(status_code=409, detail=tr("sync.busy", project_id=project_id))
        syncing.add(project_id)
        try:
            sched.settle_baseline_syncs(project_id)
            if (sched.latest_open_sync(project_id) or {}).get("status") == "VERIFYING":
                raise StateConflictError(tr("sync.verifying"))
            if kind == "several":
                return await sched.sync_sources(project_id)
            if kind == "local_git":
                if not Path(source["path"]).is_dir():
                    raise ValueError(tr("sync.dir_gone", path=source["path"]))
                return {"kind": kind, **sched.sync_local_baseline(
                    project_id, branch=main_branch(project), source_path=source["path"], actor_id="operator",
                )}
            if kind == "upstream":
                return {"kind": kind, "job": app.state.start_baseline_sync(project_id)}
            if kind == "local_folder":
                snap = await asyncio.to_thread(sched.take_folder_snapshot, project_id)
                if not snap["changed"]:
                    return {"kind": kind, "outcome": "up_to_date", "path": snap["path"],
                            "integration_commit": project["integration_commit"]}
                return {"kind": kind, **sched.bring_baseline_in(
                    project_id, snap["commit"], kind=kind, label=f"the folder {snap['path']}",
                    folder={"kind": "local_dir"},
                )}
            return {"kind": kind, "operation": sched.request_node_sync(
                project_id, embedded_node_id=get_embedded_node_id(),
            )}
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (StateConflictError, LandJobBusy) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except UpstreamError as exc:
            raise HTTPException(status_code=400, detail=exc.as_dict()) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            syncing.discard(project_id)

    @app.post("/api/live/projects/{project_id}/sync/conflict-task")
    async def live_project_sync_conflict_task(project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Dispatch the CONFLICT_RESOLVE task of a sync that conflicted, to the agent the operator picked, in the
        project's open run (`run_id`) or a new one. The governing canvas's policy is published first, as for any
        run Studio starts, and the Broker checks it again at dispatch."""
        sync_id = str(body.get("sync_id") or "").strip()
        target_agent = str(body.get("target_agent") or "").strip()
        run_id = str(body.get("run_id") or "").strip() or None
        if not sync_id or not target_agent:
            raise HTTPException(status_code=400, detail="sync_id and target_agent are required")
        state = store.get_state()
        canvas_id = body.get("canvas_id")
        governing = resolve_project_canvases(state).get(project_id)
        if canvas_id and canvas_id in canvases_by_project(state).get(project_id, ()) and governing != canvas_id:
            raise HTTPException(status_code=409, detail=f"Canvas '{canvas_id}' does not govern project '{project_id}'. "
                                "Make it the project's governing canvas first")
        try:
            _publish_canvas_policies(state, sched, only_project_id=project_id)
        except Exception:  # noqa: BLE001 - the Broker's current policy still applies at dispatch
            pass
        try:
            return sched.dispatch_sync_conflict_task(project_id, sync_id, target_agent=target_agent, run_id=run_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/projects/{project_id}/sync-agents")
    async def live_project_sync_agents(project_id: str) -> dict[str, Any]:
        """Who a conflict task may go to: the project's agents that may write its code under its governing canvas."""
        if not sched.get_project(project_id):
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        return {"project_id": project_id, "agents": sched.sync_conflict_agents(project_id)}
