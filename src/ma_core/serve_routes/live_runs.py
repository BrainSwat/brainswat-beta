"""`/api/live/*` run and task routes backed by the in-process broker scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import uuid
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Literal

from fastapi import Body, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, StrictBool
from sse_starlette.sse import EventSourceResponse

from ma_broker.scheduler import BrokerScheduler, PolicyViolationError, StateConflictError
from ma_broker.scheduling.brains import IDENTIFIER_PATTERN
from ma_broker.scheduling.common import decode_task_escalation
from ma_broker.scheduling.cross_review import InvalidReviewReferenceError
from ma_broker.scheduling.explore import InvalidExplorationReferenceError
from ma_broker.scheduling.project_deletion import ProjectDeletionBlocked
from ma_broker.scheduling.projects import checked_out_branch, is_repository_at, uncommitted_at
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core import terminal_launch
from ma_core.operator_auth import LOOPBACK_HOSTS, from_phone, same_origin
from ma_core.schemas import SchemaValidationError
from ma_core.serve_routes._support import (
    _publish_brain_instructions,
    _publish_canvas_policies,
    for_phone,
    remove_project_from_studio,
    _require_registered_project,
    planner_refusal,
    load_project_template,
    new_project_manifest,
    queue_brain_activation,
)
from ma_core.land_jobs import LandJobBusy, LandJobs
from ma_core.messages import localize, msg, text, tr
from ma_core.serve_routes.live_files import with_task_commits
from ma_core.serve_routes.live_folder import register_live_folder_routes
from ma_core.serve_routes.live_open_folder import can_choose_folder, register_live_open_folder_routes
from ma_core.serve_routes.live_upstream import run_with_credential, upstream_http_error
from ma_git.upstream import RESULT_BRANCH_PREFIX, UpstreamError, normalize_upstream_url, probe_upstream
from ma_git.integration_export import EXPORT_BRANCH, EXPORT_REF, exported_commit
from ma_git.land_main import land_main
from ma_network.tailscale_doctor import tailscale_self_status
from ma_worker.dir_import import key_files_in, repositories_in, too_wide
from ma_worker.harness import VerificationHarness
from ma_git.task_diff import TaskDiff, read_task_diff

from ma_studio.compiler import _find_canvas
from ma_studio.live_helpers import _flatten_worker_executors, _resolve_live_project_id
from ma_studio.models import StudioStore, canvases_by_project, resolve_project_canvases
from ma_studio.policy_compiler import canvas_project_cards


logger = logging.getLogger(__name__)


class CreateBrainRequest(BaseModel):
    brain_id: str
    name: str
    project_ids: list[str]


class ManageBrainRequest(BaseModel):
    enabled: StrictBool
    workdir: str | None = None


class UpdateBrainConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow_self_edit: StrictBool | None = None
    allow_self_approve: StrictBool | None = None
    allow_effort_choice: StrictBool | None = None
    self_approve_after_review: StrictBool | None = None


class SetRunOwnerRequest(BaseModel):
    brain_id: str | None


class SetRunAutonomyRequest(BaseModel):
    autonomy: Literal["suggest", "semi", "full"]


class ApproveDagRequest(BaseModel):
    task_ids: list[str] | None = None


class RejectDagRequest(BaseModel):
    feedback: str


class TaskPermissionRequest(BaseModel):
    decision: Literal["allow", "lower"]


class AgentPermissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ceiling: str | None = None
    accept: str | None = None  # a level: what the agent cannot hold at it is accepted from now on
    withdraw: str | None = None  # a level: what was accepted at it is not any more, so its next task asks again
    confirm: StrictBool = False  # required with the ceiling `full`


class OperatorMessageRequest(BaseModel):
    project_id: str
    text: str
    run_id: str | None = None


def register_live_run_routes(
    app: FastAPI,
    *,
    cfg: BrokerConfig,
    store: StudioStore,
    sched: BrokerScheduler,
    broker_url: str,
    get_embedded_node_id: Callable[[], str | None] = lambda: None,
) -> None:
    tailscale_status: dict[str, str] | None = None
    tailscale_expires_at = 0.0
    tailscale_refresh: asyncio.Task[dict[str, str]] | None = None

    async def refresh_tailscale_status() -> dict[str, str]:
        nonlocal tailscale_status, tailscale_expires_at, tailscale_refresh
        try:
            tailscale_status = await asyncio.to_thread(tailscale_self_status)
            tailscale_expires_at = monotonic() + 30
            return tailscale_status
        finally:
            tailscale_refresh = None

    async def live_tailscale_status() -> dict[str, str] | None:
        nonlocal tailscale_refresh
        if cfg.network_mode != "tailscale":
            return None
        if tailscale_status is not None and monotonic() < tailscale_expires_at:
            return tailscale_status
        if tailscale_refresh is None:
            tailscale_refresh = asyncio.create_task(refresh_tailscale_status())
        # A cancelled request must leave the shared probe running for other polls.
        return await asyncio.shield(tailscale_refresh)

    @app.post("/api/live/brains")
    async def live_create_brain(body: CreateBrainRequest, response: Response) -> dict[str, str]:
        try:
            token = sched.create_brain(body.brain_id, body.name, body.project_ids)
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return {"brain_id": body.brain_id, "token": token}

    @app.get("/api/live/brains")
    async def live_list_brains(request: Request) -> dict[str, Any]:
        return for_phone(request, "brains", {"brains": sched.list_brains()})

    @app.put("/api/live/brains/{brain_id}/managed")
    async def live_manage_brain(brain_id: str, body: ManageBrainRequest) -> dict[str, Any]:
        try:
            diag = sched.set_brain_managed(brain_id, **body.model_dump())
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if body.enabled:
            # Its turns carry the instructions the Broker holds: make sure those are the current canvases'. False
            # when no canvas has its Agent as a Brain, so there are none.
            _publish_brain_instructions(store.get_state(), sched)
            diag["instructions_published"] = sched.brain_instructions(brain_id) is not None
        return diag

    @app.post("/api/live/brains/{brain_id}/wake")
    async def live_wake_brain(brain_id: str) -> dict[str, Any]:
        """B65: stop a stalled Claude background Brain and resume its session with a wake prompt."""
        try:
            return sched.wake_brain(brain_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/live/brains/{brain_id}/messages")
    async def live_list_brain_messages(
        brain_id: str, project_id: str | None = None, after: str | None = None, limit: int = 100,
    ) -> dict[str, Any]:
        """Read messages oldest first. Pass the last returned message ID as `after` for the next page."""
        try:
            return {"messages": sched.list_brain_messages(brain_id, project_id, after, limit)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/brains/{brain_id}/messages")
    async def live_post_brain_message(brain_id: str, body: OperatorMessageRequest) -> dict[str, Any]:
        try:
            return sched.post_operator_message(brain_id, **body.model_dump())
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/live/brains/{brain_id}")
    async def live_update_brain_config(brain_id: str, body: UpdateBrainConfigRequest) -> dict[str, Any]:
        try:
            return sched.update_brain_config(brain_id, **body.model_dump())
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/live/brains/{brain_id}/revoke")
    async def live_revoke_brain(brain_id: str) -> dict[str, Any]:
        try:
            cleanups = sched.revoke_brain(brain_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "brain_id": brain_id, "revoked": True,
            "cleanups": [{"diag_id": diag["diag_id"], "node_id": diag["node_id"]} for diag in cleanups],
        }

    @app.post("/api/live/brains/{brain_id}/activate")
    async def live_activate_brain(brain_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """One-click activation (F2): issue the Brain's own token and have the Worker register and test its MCP.

        The token goes to the Worker inside the diagnostic and is never returned to the browser.
        """
        node_id = str(body.get("node_id") or "").strip()
        if not node_id:
            raise HTTPException(status_code=400, detail="node_id is required")
        project_ids = body.get("project_ids") or []
        if not isinstance(project_ids, list) or not all(isinstance(p, str) for p in project_ids):
            raise HTTPException(status_code=400, detail="project_ids must be a list of project IDs")
        unknown = [p for p in project_ids if not sched.get_project(p)]
        if unknown:
            raise HTTPException(status_code=400, detail=f"Unknown project(s): {', '.join(unknown)}")
        try:
            return queue_brain_activation(
                store, sched, brain_id=brain_id, name=str(body.get("name") or brain_id), node_id=node_id,
                agent_id=str(body.get("agent_id") or "") or None, project_ids=project_ids,
                broker_url=str(body.get("broker_url") or broker_url), cli_type=str(body.get("cli_type") or ""),
                scope=str(body.get("scope") or "user"), project_dir=str(body.get("project_dir") or "") or None,
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/runs/{run_id}/reports")
    async def live_run_reports(run_id: str) -> dict[str, Any]:
        if sched.get_run(run_id) is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"reports": sched.list_milestone_reports(run_id)}

    @app.post("/api/live/runs/{run_id}/owner")
    async def live_set_run_owner(run_id: str, body: SetRunOwnerRequest) -> dict[str, Any]:
        try:
            return sched.set_run_owner(run_id, body.brain_id or None)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/status")
    async def live_status(include_archived: bool = False) -> dict[str, Any]:
        return {
            "connected": True,
            "unified": True,
            "network_mode": cfg.network_mode,
            "tailscale": await live_tailscale_status(),
            "broker_url": broker_url,
            "clones_dir": str(cfg.remote_clones_dir.resolve()).replace("\\", "/"),
            "projects": sched.list_projects(include_archived=include_archived),
            "workers": sched.list_workers(include_offline=True),
        }

    @app.get("/api/live/projects/defaults")
    async def live_project_defaults() -> dict[str, dict[str, int]]:
        limits = load_project_template()["guardrails"]
        return {"guardrails": {
            "max_total_attempts_per_run": limits["max_total_attempts_per_run"],
            "max_retries_per_task": limits["max_retries_per_task"],
        }}

    @app.get("/api/live/folders")
    async def live_folders(path: str = "") -> dict[str, Any]:
        """The folders inside one on this computer, for picking a project instead of typing its path: names and
        whether each is a Git repository, never files. Without `path`, the user's home folder."""
        def look() -> dict[str, Any]:
            folder = Path(path).expanduser() if path.strip() else Path.home()
            if not folder.is_absolute() or not folder.is_dir():
                raise ValueError(tr("import.no_folder", path=path))
            names = []
            with os.scandir(folder) as entries:
                for entry in entries:
                    with contextlib.suppress(OSError):
                        if not entry.name.startswith((".", "$")) and entry.is_dir():
                            names.append({"name": entry.name, "git": os.path.lexists(os.path.join(entry.path, ".git"))})
            drives = os.listdrives() if os.name == "nt" else []
            return {
                "path": str(folder), "parent": None if folder.parent == folder else str(folder.parent),
                "git": os.path.lexists(folder / ".git"), "drives": drives, "home": str(Path.home()),
                "wide": too_wide(str(folder)),  # to look through, never to open as a project
                "folders": sorted(names, key=lambda item: item["name"].casefold())[:1000],
            }

        try:
            return await asyncio.wait_for(asyncio.to_thread(look), timeout=8)
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail=tr("import.folder_slow")) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/projects")
    async def live_create_project(body: dict[str, Any]) -> dict[str, Any]:
        """Create a project for a directory node, then import its code from a Broker-host path or a push (F1), or
        from a directory on a Worker node whose preview the operator confirmed (F60), or from a git address the
        Broker clones itself (F67, `source: "url"`; poll GET /api/live/projects/{id}/upstream/job)."""
        project_id = str(body.get("project_id") or "").strip()
        branch = str(body.get("branch") or "main").strip()
        source = str(body.get("source") or "").strip()
        if source not in ("path", "push", "node", "url"):
            raise HTTPException(status_code=400, detail="source must be 'path', 'push', 'node' or 'url'")
        if sched.get_project(project_id):
            raise HTTPException(status_code=409, detail=f"Project '{project_id}' already exists; bind it instead")
        if gone := sched.deleted_project(project_id):
            raise HTTPException(status_code=409, detail={
                "code": "project_id_deleted", "name": gone["name"], "deleted_at": gone["deleted_at"],
                "message": f"Project ID '{project_id}' belonged to the deleted project '{gone['name']}' and cannot "
                "be used again; choose another ID",
            })
        node_id = str(body.get("node_id") or "").strip()
        if source == "node":
            try:  # refuse before creating anything; the push request below checks again
                sched.check_import_node(node_id, get_embedded_node_id())
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except StateConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        upstream: dict[str, str] | None = None
        if source == "url":
            # F67: ask the address first (off the loop), so an unreachable address, a missing token, an empty
            # repository or a missing branch creates nothing. No branch named means the upstream's default branch.
            # The host's credential is looked up on that thread too: a login may renew its token over the network.
            try:
                url, host = normalize_upstream_url(str(body.get("url") or ""))
                wanted = str(body.get("branch") or "").strip() or None
                probe = await asyncio.to_thread(
                    run_with_credential, sched, host, None,
                    lambda credential: probe_upstream(url, branch=wanted, credential=credential),
                )
            except UpstreamError as exc:
                raise upstream_http_error(exc) from None
            branch = probe["branch"]
            upstream = {"url": url, "branch": branch}
            if sched.get_project(project_id):  # created while the address was being asked
                raise HTTPException(status_code=409, detail=f"Project '{project_id}' already exists; bind it instead")
        nested = body.get("repositories")  # "together": the repositories inside the folder are one project
        folder_path = str(body.get("path") or "").strip() if source == "path" else ""
        if folder_path and str(body.get("branch") or "").strip() and await asyncio.to_thread(too_wide, folder_path):
            raise HTTPException(status_code=400, detail=tr("import.too_wide"))
        if source == "path" and not str(body.get("branch") or "").strip():
            # No branch named: the one checked out. Checked before anything is created, so a folder that cannot be
            # opened leaves no project behind.
            path = str(body.get("path") or "")

            def look() -> tuple[str | None, list[str], list[str]]:
                folder = Path(path).expanduser()
                if not folder.is_absolute() or not folder.is_dir():
                    raise ValueError(tr("import.no_folder", path=path))
                if too_wide(str(folder)):
                    raise ValueError(tr("import.too_wide"))
                found = checked_out_branch(str(folder))
                if found:
                    return found, [], []
                inside = repositories_in(str(folder))
                told = body.get("key_files") == "left_out" or (inside and nested != "together")
                return None, inside, [] if told else key_files_in(str(folder))

            try:
                found, inside, keys = await asyncio.wait_for(asyncio.to_thread(look), timeout=60)
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                raise HTTPException(status_code=504, detail=tr("import.folder_slow")) from exc
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if inside and nested != "together":
                raise HTTPException(status_code=409, detail={
                    "code": "several_repositories", "repositories": inside[:50],
                    "message": tr("import.several", count=len(inside)),
                })
            if keys:  # said once; they stay out of the project either way
                raise HTTPException(status_code=409, detail={
                    "code": "key_files", "files": keys, "message": tr("import.keys", names=", ".join(keys[:5])),
                })
            branch = found or branch
        try:
            manifest = new_project_manifest(
                project_id, name=str(body.get("name") or "").strip(), branch=branch,
                broker_base_url=broker_url, guardrails=body.get("guardrails") or {},
            )
            if upstream:
                manifest["upstream"] = upstream
            sched.register_project(manifest, seed_repo=False)
        except (SchemaValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if upstream:
            # The project exists from here on. The fetch runs as a job; a failed one is retried into this project.
            return {"project": sched.get_project(project_id), "upstream_job": app.state.start_upstream_import(project_id)}
        result: dict[str, Any] = {"project": sched.get_project(project_id)}
        git_url = f"{broker_url.rstrip('/')}/git/{project_id}.git"
        # Local mode serves loopback only with the fixed development token, so the command can carry it; elsewhere
        # the operator pastes the token from the Studio login URL.
        token = getattr(app.state, "operator_token", "") if cfg.network_mode == "local" else "<operator token>"
        result["push"] = {
            "url": git_url,
            "ref": f"refs/heads/import/{branch}",
            "command": (
                f'git -c http.extraHeader="Authorization: Bearer {token}" '
                # The checked-out commit: the checkout need not have a branch of the import branch's name (F60 ⑦).
                f"push {git_url} HEAD:refs/heads/import/{branch}"
            ),
        }
        if source == "path":
            try:
                path = str(body.get("path") or "")
                # Off the loop: a plain directory is snapshotted first, which reads every file (B135).
                staged = await asyncio.to_thread(
                    sched.stage_local_import, project_id, branch=branch, source_path=path,
                    include_nested=nested == "together",
                )
                result["import"] = sched.import_project_code(project_id, branch=branch, source_path=path, staged=staged)
                if staged["is_git"]:
                    result["uncommitted"] = await asyncio.to_thread(uncommitted_at, staged["path"])
            except (StateConflictError, ValueError) as exc:
                # The project stays, waiting for its code: retry the import or push instead.
                result["import_error"] = str(exc)
            result["project"] = sched.get_project(project_id)
        if source == "node":
            try:
                result["import_operation"] = sched.request_import_push(
                    project_id, node_id=node_id, path=str(body.get("path") or ""),
                    commit=str(body.get("commit") or ""), branch=branch, embedded_node_id=get_embedded_node_id(),
                )
            except (LookupError, StateConflictError, ValueError) as exc:
                result["import_error"] = str(exc)  # the project stays, waiting for its code: retry
        return result

    def require_local_source(project_id: str, remote_hint: Any, *, unbound_hint: str = "") -> dict[str, Any]:
        """The project's source directory on the Broker's machine, for an action on it (land, sync, export).

        Where the code came from is the Broker's own record, written when the code was imported
        (`project_source`); a Studio card's path is only shown. A node source (F60) means a directory on another
        machine, where the Broker host's paths mean nothing."""
        source = sched.project_source(project_id)
        if source and source["kind"] == "several":
            raise HTTPException(status_code=409, detail=tr("sources.one_only"))
        if source and source["kind"] == "node_dir":
            raise HTTPException(
                status_code=400,
                detail=tr("source.node_dir", path=source["path"], node_id=source["node_id"], hint=text(remote_hint)),
            )
        if not source or source["kind"] != "local_dir" or not source.get("path"):
            raise HTTPException(
                status_code=400, detail=tr("source.not_local", hint=text(remote_hint)) + unbound_hint,
            )
        return source

    def plain_files_detail(source: dict[str, Any], action: str) -> str:
        return tr("source.plain_files", path=source["path"], action=msg(action))

    @app.post("/api/live/projects/{project_id}/import")
    async def live_import_project(project_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        path = str(req.get("path") or "").strip() or None
        branch = str(req.get("branch") or "main")
        if req.get("source") == "url":
            # F67: fetch the project's recorded upstream again, after a fetch that failed or a restart.
            project = sched.get_project(project_id)
            if not project:
                raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
            if project["integration_commit"]:
                raise HTTPException(status_code=409, detail=f"Project '{project_id}' already has code")
            try:
                return {"upstream_job": app.state.start_upstream_import(project_id)}
            except StateConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except UpstreamError as exc:
                raise upstream_http_error(exc) from None
        if req.get("node_id"):
            # F60: retry an import from a directory on a node, with the commit of a fresh preview.
            try:
                return {"import_operation": sched.request_import_push(
                    project_id, node_id=str(req["node_id"]), path=path or "", commit=str(req.get("commit") or ""),
                    branch=branch, embedded_node_id=get_embedded_node_id(),
                )}
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except StateConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            staged = None
            if path is not None:
                staged = await asyncio.to_thread(sched.stage_local_import, project_id, branch=branch, source_path=path)
            return sched.import_project_code(project_id, branch=branch, source_path=path, staged=staged)
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/projects/{project_id}/integration/export-to-node")
    async def live_export_to_node(project_id: str) -> dict[str, Any]:
        """F60 point 6: take the integration branch back to the node directory the project was imported from;
        poll GET /api/live/diagnostics/{diag_id}."""
        try:
            return sched.request_node_export(project_id, embedded_node_id=get_embedded_node_id())
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/projects/{project_id}/integration/sync-from-node")
    async def live_sync_from_node(project_id: str) -> dict[str, Any]:
        """F60: fast-forward the integration branch to the commits made since in the node's repository;
        poll GET /api/live/diagnostics/{diag_id}."""
        try:
            return sched.request_node_sync(project_id, embedded_node_id=get_embedded_node_id())
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/projects/{project_id}/integration/fast-forward")
    async def live_fast_forward_integration(
        project_id: str, commit: str = Body(embed=True, min_length=1),
    ) -> dict[str, Any]:
        try:
            return sched.fast_forward_integration(project_id, commit, actor_id="operator")
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def upstream_main_source(project_id: str) -> str | None:
        """F67: for a project created from a git address, the main branch the integration branch is compared with
        and synced from is the Broker's own copy of the upstream branch (moved only by "sync from upstream"), so
        the source repository of these two routes is the project's bare repository itself."""
        source = sched.project_source(project_id)
        if source and source["kind"] == "upstream":
            return str(cfg.bare_repos_dir / f"{project_id}.git")
        return None

    @app.post("/api/live/projects/{project_id}/integration/sync")
    async def live_sync_integration(
        project_id: str, branch: str = Body(embed=True, min_length=1),
    ) -> dict[str, Any]:
        if own_copy := upstream_main_source(project_id):
            try:
                return sched.sync_integration(project_id, branch=branch, source_path=own_copy, actor_id="operator")
            except StateConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        local = require_local_source(project_id, msg("source.hint.sync", branch=branch, project_id=project_id))
        if not local["is_git"]:
            raise HTTPException(status_code=400, detail=plain_files_detail(local, "source.action.sync"))
        try:
            return sched.sync_integration(project_id, branch=branch, source_path=local["path"], actor_id="operator")
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/projects/{project_id}/integration/lag")
    async def live_integration_lag(project_id: str) -> dict[str, Any]:
        """B88: whether the project's main branch (its first protected branch) is ahead of integration and can be
        fast-forwarded, checked before starting work. `available` is false where one-step sync does not apply."""
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        main_branch = str((project["config"]["git"].get("protected_branches") or ["main"])[0]).removeprefix("refs/heads/")
        source_path = upstream_main_source(project_id) or ""
        if not source_path:
            try:
                local = require_local_source(project_id, msg("source.hint.lag"))
            except HTTPException as exc:
                return {"available": False, "branch": main_branch, "reason": str(exc.detail)}
            if not local["is_git"]:
                return {"available": False, "branch": main_branch,
                        "reason": plain_files_detail(local, "source.action.compare")}
            source_path = local["path"]
        try:
            lag = await asyncio.to_thread(
                sched.integration_lag, project_id, branch=main_branch, source_path=source_path,
            )
        except ValueError as exc:
            return {"available": False, "branch": main_branch, "reason": str(exc)}
        return {"available": True, **lag}

    write_backs: set[str] = set()

    def wait_for_undo(project_id: str) -> None:
        """F85: the code is about to change by itself, so nothing is delivered until an undo has ended."""
        with _task_errors_as_http():
            sched.require_no_open_undo(project_id)

    async def write_back_local(project_id: str) -> dict[str, Any]:
        """Delivery to a plain directory on the Broker's machine (B135): its project files become the integration
        branch's, as the take-back to a plain directory on a node does."""
        if project_id in write_backs:
            raise HTTPException(status_code=409, detail=f"Project '{project_id}' is already being written back")
        wait_for_undo(project_id)
        write_backs.add(project_id)
        try:
            result = await asyncio.to_thread(sched.write_back_local_directory, project_id)
            sched.record_local_write_back(project_id, result, actor_id="operator")
            return result
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            write_backs.discard(project_id)

    @app.post("/api/live/projects/{project_id}/integration/export")
    async def live_export_integration(request: Request, project_id: str) -> dict[str, Any]:
        """Export the integration branch to the source directory on the Broker's machine: a repository gets it as
        its `agent/integration` branch; plain files are written back (B135)."""
        project = sched.get_project(project_id)
        branch = project["config"]["git"].get("integration_branch", EXPORT_BRANCH) if project else EXPORT_BRANCH
        git_url = shlex.quote(f"{broker_url.rstrip('/')}/git/{project_id}.git")
        refspec = shlex.quote(f"refs/heads/{branch.removeprefix('refs/heads/')}:{EXPORT_REF}")
        # As for the import push command: local mode carries the fixed loopback token, other modes a placeholder.
        if cfg.network_mode == "local" and not from_phone(request):
            token, lead = getattr(app.state, "operator_token", ""), " In the source repository, run: "
        else:
            token, lead = "<operator token>", " In the source repository, replace <operator token> and run: "
        manual_hint = lead + f'git -c http.extraHeader="Authorization: Bearer {token}" fetch --no-tags {git_url} {refspec}'
        local = require_local_source(project_id, tr("source.hint.export") + manual_hint)
        if not local["is_git"]:
            return await write_back_local(project_id)
        wait_for_undo(project_id)
        try:
            return await sched.export_integration(project_id, source_path=local["path"], actor_id="operator")
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    land_jobs = LandJobs()
    app.state.land_jobs = land_jobs

    def delivery_running(project_id: str) -> bool:
        """What of a delivery only this process knows, for an undo (F85)."""
        jobs = (land_jobs.get(project_id), app.state.upstream_jobs.get(project_id))
        return project_id in write_backs or any(job and job["status"] == "running" for job in jobs)

    sched.delivery_running = delivery_running

    def land_commands(config: dict[str, Any]) -> list[dict[str, Any]] | None:
        return (
            config.get("land_verification_commands")
            or config.get("default_verification_commands")
            or (config.get("post_merge_verification") or {}).get("commands")
        )

    def land_preconditions(project_id: str, project: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        """What landing needs before its job starts, checked by the land route and by the delivery route alike:
        a git repository recorded as the source on the Broker's machine, and verification commands."""
        main_branch = str((project["config"]["git"].get("protected_branches") or ["main"])[0]).removeprefix("refs/heads/")
        local = require_local_source(project_id, msg("source.hint.land", branch=main_branch))
        if not local["is_git"]:
            raise HTTPException(status_code=400, detail=plain_files_detail(local, "source.action.land"))
        commands = land_commands(project["config"])
        if not commands:
            raise HTTPException(status_code=400, detail=tr("land.no_verification", branch=main_branch))
        return local["path"], commands

    @app.post("/api/live/projects/{project_id}/integration/land-main")
    async def live_land_main(project_id: str) -> dict[str, Any]:
        """F41: land the integration branch on the source repository's first protected branch in a background job.

        Merge onto a temporary branch, run the project's full verification, and fast-forward the target only on exit
        code 0. Poll GET on the same path for the job's step and result.
        """
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        config = project["config"]
        git_cfg = config["git"]
        protected = git_cfg.get("protected_branches") or ["main"]
        main_branch = str(protected[0]).removeprefix("refs/heads/")
        source_path, commands = land_preconditions(project_id, project)
        wait_for_undo(project_id)
        integration_branch = git_cfg.get("integration_branch", EXPORT_BRANCH)
        loop = asyncio.get_running_loop()

        async def sync_back() -> dict[str, Any]:
            return sched.sync_integration(
                project_id, branch=main_branch, source_path=source_path, actor_id="operator",
            )

        def runner(job_id: str, progress: Callable[[str], None]) -> dict[str, Any]:
            def verify(worktree: Path) -> tuple[bool, list[dict[str, Any]]]:
                harness = VerificationHarness(cfg.artifacts_dir / "land-main")
                outcome = asyncio.run(harness.run_checks(
                    project_id=project_id, task_id=job_id, attempt_no=1, worktree_path=worktree, commands=commands,
                ))
                return outcome.all_required_passed, outcome.results

            landed = land_main(
                cfg.bare_repos_dir / f"{project_id}.git",
                source_path=source_path, integration_branch=integration_branch, main_branch=main_branch,
                job_id=job_id, work_root=cfg.data_dir / "land-main", verify=verify, progress=progress,
                # Scheduler events go to asyncio queues, so the sync runs on the server's loop, not this thread.
                sync_back=lambda: asyncio.run_coroutine_threadsafe(sync_back(), loop).result(timeout=120),
            )
            if landed.get("outcome") == "landed":
                async def note() -> None:
                    sched.record_landing(project_id, branch=main_branch, path=source_path,
                                         commit=landed["main_commit"], actor_id="operator")

                try:  # before the job counts as done, so the page finds it; without it the landing is no less real
                    asyncio.run_coroutine_threadsafe(note(), loop).result(timeout=30)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("The landing of %s was not recorded: %r", project_id, exc)
            return landed

        try:
            return land_jobs.start(project_id, runner)
        except LandJobBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/live/projects/{project_id}/integration/land-main")
    async def live_land_main_status(project_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return {"project_id": project_id, "job": localize(land_jobs.get(project_id))}

    @app.get("/api/live/projects/{project_id}/merge-checks")
    async def live_project_merge_checks(project_id: str, response: Response) -> dict[str, Any]:
        result = sched.get_project_merge_checks(project_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        response.headers["Cache-Control"] = "no-store"
        return result

    def pr_source_path(project_id: str) -> str:
        source = sched.project_source(project_id)
        return str(source["path"] or "") if source and source["kind"] == "local_dir" and source["is_git"] else ""

    sched.pr_source_path = pr_source_path

    @app.get("/api/live/projects/{project_id}/github-pr")
    async def live_get_github_pr(project_id: str) -> dict[str, Any]:
        try:
            return sched.get_github_pr(project_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:  # several sources: each has its own setting (`.../sources/{id}/github-pr`)
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/github-pr")
    async def live_set_github_pr(project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return sched.set_github_pr(project_id, body)
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError:
            # Schema errors can quote an invalid literal credential.
            raise HTTPException(status_code=400, detail="Invalid GitHub PR settings. Use an env: or file: reference.") from None

    @app.post("/api/live/runs/{run_id}/pull-request")
    async def live_request_pr(run_id: str) -> dict[str, Any]:
        try:
            return sched.request_pull_request(run_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/runs/{run_id}/pull-request")
    async def live_get_pr(run_id: str) -> dict[str, Any]:
        row = sched.get_pull_request(run_id)
        if not row:
            raise HTTPException(status_code=404, detail="No pull request requested")
        return row

    def delivery_plan(project_id: str, run_id: str | None) -> dict[str, Any]:
        """B135: what "Deliver" does for this project now, decided from its source record alone. Reads only: each
        kind is checked with the precondition its own route applies, so a delivery offered here is one that route
        accepts. `kind` names the route the click calls (pull_request: POST runs/{run_id}/pull-request; land:
        POST integration/land-main; write_back: POST integration/export; node_export: POST
        integration/export-to-node), or is None when there is nowhere to deliver to. `details.own_branch`: where no
        pull request or landing is possible, the branch of its own that takes the result all the same. `ahead`, for a
        project from an address: what it lacks of the result, counted here without asking its host."""
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        source = sched.project_source(project_id)
        if source and source["kind"] == "several":  # the click calls POST projects/{id}/deliveries
            return sched.several_delivery_plan(project_id)
        kind = {"upstream": "pull_request", "local_dir": "land", "node_dir": "node_export"}.get((source or {}).get("kind"))
        if kind == "land" and not source["is_git"]:
            kind = "write_back"
        plan: dict[str, Any] = {"project_id": project_id, "kind": kind, "available": False, "reason_code": None,
                                "reason": None, "run_id": None, "details": {}}

        def refuse(code: str, reason: str) -> dict[str, Any]:
            return {**plan, "reason_code": code, "reason": str(reason)[:600]}

        if kind is None:
            return refuse("no_source", "The project's code was pushed to the Broker, not imported from a directory or "
                          "an address, so there is nowhere to deliver it to." if source else
                          "The project has no recorded source to deliver to.")
        if sched.undo_open(project_id):
            return refuse("undo_open", tr("undo.delivery_waits"))
        if kind == "pull_request":
            target = sched.pull_request_target(project)
            plan["details"] = {"host": target["host"], "repository": target["repository"], "base": target["base"]}
            if project["config"].get("upstream") and target["reason"] != "address":
                upstream = sched.project_upstream(project_id)
                plan["ahead"] = sched.baseline_counts(
                    project_id, sched.upstream_local_commit(project_id, upstream["local_branch"]))["ahead"]
            if target["reason"] in ("other_host", "local_upstream") and project["integration_commit"]:
                # No pull request there, but a branch of its own (POST upstream/push) can be merged by hand.
                last = sched.last_upstream_push(project_id, upstream["push_branch"])
                plan["details"]["own_branch"] = {
                    "branch": upstream["push_branch"], "base": upstream["branch"], "address": upstream["url"],
                    "up_to_date": bool(last and last["commit"] == project["integration_commit"]),
                }
                plan["last"] = last and {"at": last["at"], "kind": "push", "branch": last["branch"]}
            if not target["available"]:
                return refuse(f"pr_{target['reason']}", target["message"])
            if not target["enabled"]:
                return refuse("pr_off", "Pull requests are switched off in the project's GitHub PR settings.")
            credential = sched.get_github_pr(project_id)["credential"]
            if not (credential and credential.get("set")):
                return refuse("no_credential", f"No token for {target['host']}: connect GitHub in Integrations or "
                              "store a token for the host.")
            run_id = run_id or sched.latest_delivered_run(project_id)
            if not run_id:
                return refuse("no_run", "No finished run has merged work yet.")
            run = sched.get_run(run_id)
            if not run or run["project_id"] != project_id:
                raise HTTPException(status_code=404, detail="Run not found")
            plan["run_id"] = run_id
            plan["details"]["head"] = f"{RESULT_BRANCH_PREFIX}{run_id}"
            pr = sched.get_pull_request(run_id)
            if pr:
                plan["details"]["pull_request"] = {
                    "status": pr["status"], "pr_number": pr["pr_number"],
                    "pr_url": pr["pr_url"] if str(pr["pr_url"] or "").startswith("https://") else None,
                    "up_to_date": False,
                }
            try:
                with sched.storage.transaction() as conn:
                    commit = sched.pull_request_commit(conn, run_id)
            except StateConflictError as exc:
                return refuse("run_not_finished", exc)
            except ValueError as exc:
                return refuse("nothing_merged", exc)
            if pr:
                plan["details"]["pull_request"]["up_to_date"] = bool(
                    pr["status"] == "OPENED" and pr["commit"] == commit
                )
            if pr and pr["status"] in ("PENDING", "PUBLISHING"):
                return refuse("busy", "The pull request is being opened.")
            return {**plan, "available": True}
        if not project["integration_commit"]:
            return refuse("no_code", "The project has no code yet.")
        if kind == "node_export":
            plan["details"] = {"node_id": source["node_id"], "path": source["path"], "is_git": source["is_git"],
                               "branch": EXPORT_BRANCH}
            try:
                sched.check_node_export(project_id, embedded_node_id=get_embedded_node_id())
            except StateConflictError as exc:
                return refuse("busy" if "already" in str(exc) else "node", exc)
            except (LookupError, ValueError) as exc:
                return refuse("node", exc)
            return {**plan, "available": True}
        plan["details"] = {"path": source["path"]}
        if not Path(source["path"]).is_dir():
            return refuse("missing_dir", f"There is no directory at '{source['path']}' any more.")
        if kind == "write_back":
            try:
                now_git = is_repository_at(source["path"])
            except ValueError as exc:
                return refuse("kind_changed", exc)
            if now_git:
                return refuse("kind_changed", f"'{source['path']}' is a git repository now; it was imported as plain "
                              "files.")
            if project_id in write_backs:
                return refuse("busy", "The files are being written back.")
            if blocked := sched.local_write_back_blocked(project_id):
                plan["details"]["blocked"] = ", ".join(blocked[:5])
                return refuse("in_the_way", f"Not the project's, but in the way of its files in '{source['path']}': "
                              f"{plan['details']['blocked']}")
            return {**plan, "available": True}
        main_branch = str((project["config"]["git"].get("protected_branches") or ["main"])[0]).removeprefix("refs/heads/")
        plan["details"]["branch"] = main_branch
        try:
            land_preconditions(project_id, project)
        except HTTPException as exc:
            if land_commands(project["config"]):
                return refuse("land", exc.detail)
            # Nothing may go into the main branch unchecked, but a branch of its own takes nothing away from it
            # (POST integration/export). `up_to_date`: that branch has this result already.
            plan["details"]["own_branch"] = {
                "branch": EXPORT_BRANCH, "up_to_date": exported_commit(source["path"]) == project["integration_commit"],
            }
            return refuse("no_verification", exc.detail)
        job = land_jobs.get(project_id)
        if job and job.get("status") == "running":
            return refuse("busy", tr("land.already_running", branch=main_branch))
        return {**plan, "available": True}

    app.state.delivery_plan = delivery_plan

    @app.get("/api/live/projects/{project_id}/delivery")
    async def live_project_delivery(project_id: str, response: Response, run_id: str | None = None) -> dict[str, Any]:
        """B135: the one "Deliver" action's descriptor (`delivery_plan`), for its tooltip and its confirmation."""
        response.headers["Cache-Control"] = "no-store"
        def look() -> dict[str, Any]:
            plan = delivery_plan(project_id, run_id or None)
            return {**plan, "last": sched.last_delivery(project_id)} if plan.get("kind") in ("land", "write_back") else plan

        return await asyncio.to_thread(look)

    @app.put("/api/live/projects/{project_id}/post-merge-verification")
    async def live_set_post_merge_verification(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        """Enable post-merge verification with project commands or explicit inclusion of task commands."""
        try:
            return sched.set_post_merge_verification(project_id, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/default-verification")
    async def live_set_default_verification(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        try:
            return sched.set_default_verification_commands(project_id, body.get("commands", []))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/land-verification")
    async def live_set_land_verification(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        try:
            return sched.set_land_verification_commands(project_id, body.get("commands", []))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/closing-check-node")
    async def live_set_closing_check_node(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        raw = body.get("node_id")
        if raw is not None and not isinstance(raw, str):
            raise HTTPException(status_code=400, detail=tr("closing_check.node_invalid"))
        try:
            return sched.set_closing_check_node(project_id, raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/prepare-commands")
    async def live_set_prepare_commands(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        """F59: the project's environment prepare commands; an empty list clears them."""
        try:
            return sched.set_prepare_commands(project_id, body.get("commands", []))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/scope-overlap-policy")
    async def live_set_scope_overlap_policy(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        try:
            return sched.set_scope_overlap_policy(project_id, str(body.get("policy") or "queue"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/run-duration-limit")
    async def live_set_run_duration_limit(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        seconds = body.get("seconds")
        if isinstance(seconds, bool) or not isinstance(seconds, int):
            raise HTTPException(status_code=400, detail="'seconds' must be a whole number")
        try:
            return sched.set_run_duration_limit(project_id, seconds)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/default-task-timeout")
    async def live_set_default_task_timeout(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        seconds = body.get("seconds")
        if isinstance(seconds, bool) or not isinstance(seconds, int):
            raise HTTPException(status_code=400, detail="'seconds' must be a whole number")
        try:
            return sched.set_default_task_timeout(project_id, seconds)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/protected-paths")
    async def live_set_protected_paths(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        paths = body.get("paths")
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise HTTPException(status_code=400, detail="'paths' must be a list of strings")
        try:
            return sched.set_protected_paths(project_id, paths)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/quota-policy")
    async def live_set_quota_policy(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        """What happens to a task whose agent is out of quota: 'ask' the operator, 'move' it, or 'wait'."""
        try:
            return sched.set_quota_policy(project_id, body.get("policy"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/live/projects/{project_id}/cross-review")
    async def live_set_cross_review(body: dict[str, Any], project_id: str) -> dict[str, Any]:
        paths = body.get("paths", [])
        if not isinstance(paths, list):
            raise HTTPException(status_code=400, detail="'paths' must be a list of glob patterns")
        try:
            return sched.set_cross_review(project_id, paths)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    register_live_folder_routes(app, sched=sched, get_embedded_node_id=get_embedded_node_id)
    register_live_open_folder_routes(app, sched=sched)

    @app.post("/api/live/sessions/terminal")
    async def live_session_terminal(request: Request, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """F29: the resume / attach command for a session; with launch=true, open it in this machine's terminal.

        Launching needs a loopback browser, a same-origin request and the session on the Broker's own node;
        otherwise the command is only returned for copying, with the reason.
        """
        req = body or {}
        try:
            target = sched.session_terminal_target(
                brain_id=req.get("brain_id") or None,
                project_id=req.get("project_id") or None,
                task_id=req.get("task_id") or None,
                attempt_no=req.get("attempt_no"),
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        node = next((w for w in sched.list_workers(include_offline=True) if w["node_id"] == target["node_id"]), {})
        on_windows = str(node.get("host_os") or "").lower() == "windows"
        embedded = get_embedded_node_id()
        if req.get("task_id") and not req.get("brain_id") and target["node_id"] and target["node_id"] == embedded:
            # Claude Code finds a session only from the folder it ran in: the task's worktree, while it is there.
            worktree = app.state.embedded_worker.worktree_mgr.short_worktree_path(
                req["project_id"], req["task_id"], target["attempt_no"],
            )
            if worktree.is_dir():
                target["cwd"] = str(worktree)
        result: dict[str, Any] = {
            "command": terminal_launch.display_command(target["argv"], target["cwd"], windows=on_windows),
            "launched": False,
            "reason": "",
        }
        if req.get("launch") is not True:
            return result
        client = request.client.host if request.client else ""
        headers = {k.lower(): v for k, v in request.headers.items()}
        if not same_origin(headers, request.url.scheme):
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        if client not in LOOPBACK_HOSTS:
            result["reason"] = tr("terminal.remote_browser")
        elif not target["node_id"] or target["node_id"] != embedded:
            result["reason"] = tr("terminal.other_node")
        else:
            try:
                argv = terminal_launch.terminal_argv(target["argv"], target["cwd"])
                await asyncio.to_thread(terminal_launch.launch, argv)
                result["launched"] = True
            except terminal_launch.TerminalUnavailable as exc:
                result["reason"] = str(exc)
            except OSError as exc:
                result["reason"] = tr("terminal.launch_failed", error=str(exc))
        return result

    @app.get("/api/live/snapshot")
    async def live_snapshot(
        request: Request, canvas_id: str | None = None, project_id: str | None = None, include_archived: bool = False,
    ) -> dict[str, Any]:
        projects = sched.list_projects(include_archived=include_archived)
        pid = _resolve_live_project_id(store, canvas_id=canvas_id, explicit_project_id=project_id)
        project = next((p for p in projects if p["project_id"] == pid), None)
        worker_nodes = sched.list_workers(include_offline=True, project_id=pid if project is not None else None)
        nodes = {node["node_id"]: node for node in worker_nodes}
        embedded = get_embedded_node_id()
        overview = None
        if project is not None:
            overview = sched.get_project_runs_overview(pid, include_archived=include_archived)
            guardrails = project["config"]["guardrails"]
            overview["max_total_attempts_per_run"] = int(guardrails.get("max_total_attempts_per_run", 50))
        return for_phone(request, "snapshot", {
            "connected": True,
            "unified": True,
            "network_mode": cfg.network_mode,
            "tailscale": await live_tailscale_status(),
            "broker_url": broker_url,
            "project_id": pid,
            "project_registered": overview is not None,
            "projects": projects,
            # Without the list of every program on the machine: only the Broker reads it, and it can be thousands of names.
            "worker_nodes": [{k: v for k, v in node.items() if k != "verification_programs"} for node in worker_nodes],
            # `no_planner`: why the operator cannot make this agent a planner, before they try.
            "workers": [
                {**ex, "no_planner": planner_refusal(
                    nodes.get(ex["node_id"]), ex["executor_type"], here=ex["node_id"] == embedded,
                )} for ex in _flatten_worker_executors(worker_nodes)
            ],
            "snapshot": overview,
            # Every project, archived ones too: Studio lists the ones on no canvas and the archived ones from it.
            "project_index": sched.list_project_index(),
            "canvas_revision": store.get_revision(),
            # Env lock: who holds or waits for each Env now (the Env cards show it).
            "env_locks": sched.env_lock_view(),
            # The Windows application quits when the running work is done; nothing new starts until then.
            "winding_down": sched.winding_down,
            # Whether this page can have the system's own dialog for choosing a folder opened.
            "folder_dialog": can_choose_folder(request),
        })

    @app.get("/api/live/inbox")
    async def live_inbox(request: Request, response: Response, project_id: str) -> dict[str, Any]:
        """What needs the operator now (docs/13 §4.3): structured items with their actions, and the total."""
        try:
            result = sched.get_operator_inbox(project_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return for_phone(request, "inbox", result)

    @app.get("/api/live/inbox-totals")
    async def live_inbox_totals(response: Response) -> dict[str, Any]:
        """How many things wait for the operator in each project: a page shows one project, and names the others."""
        response.headers["Cache-Control"] = "no-store"
        return {"projects": sched.operator_inbox_totals()}

    @app.post("/api/live/inbox/brain-messages/{message_id}/read")
    async def live_read_brain_message(message_id: str) -> dict[str, Any]:
        """Mark a Brain message and the earlier ones of its conversation read, which clears its inbox item."""
        try:
            return sched.mark_brain_messages_read(message_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/live/tasks/{task_id}")
    async def live_task_detail(request: Request, task_id: str) -> dict[str, Any]:
        st = app.state.storage
        task = st.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        attempts = st.query_all("SELECT * FROM attempts WHERE task_id = ? ORDER BY attempt_no DESC", (task_id,))
        artifacts = st.query_all("SELECT * FROM artifacts WHERE task_id = ? ORDER BY created_at DESC", (task_id,))
        events = sched.list_task_events(task_id)
        logs: list[dict[str, Any]] = []
        for art in artifacts[:12]:
            fname = str(art.get("filename") or "")
            spath = Path(str(art.get("storage_path") or ""))
            if spath.is_file() and (
                fname.endswith((".log", ".md", ".txt", ".json"))
                or art.get("kind") in ("trace", "build_log", "test_report")
            ):
                try:
                    raw_text = spath.read_text(encoding="utf-8", errors="replace")
                    truncated = len(raw_text) > 24000
                    logs.append(
                        {
                            "artifact_id": art["artifact_id"],
                            "attempt_no": art["attempt_no"],
                            "kind": art["kind"],
                            "filename": fname,
                            "created_at": art["created_at"],
                            "content": raw_text[-24000:] if truncated else raw_text,
                            "truncated": truncated,
                        }
                    )
                except Exception:
                    continue

        task["spec"] = st.loads(task.pop("spec_json"))
        decode_task_escalation(task)
        task.pop("dag_approval_required")
        task.pop("plan_role")
        if task["status"] == "QUEUED":
            task["waiting"] = sched.get_task_waiting_reason(task_id)
        elif task["status"] == "BLOCKED_DEPS":
            waiting = sched.get_task_waiting_reason(task_id)
            if waiting is not None:
                task["waiting"] = waiting
        task.pop("permission_granted")
        sched.attach_permissions([task])
        task["notes"] = sched.task_notes(task_id)
        progress = sched.active_task_progress(task_id=task_id).get(task_id)
        if progress is not None:
            task["progress"] = progress
        for a in attempts:
            a["report"] = st.loads(a.pop("report_json"))
            a["model_choice"] = st.loads(a.pop("model_choice_json"))
            a["permission"] = st.loads(a.pop("permission_json"))
        # B87 ⑥: the latest report says when skipped tests jumped against the last accepted task.
        latest = next((a for a in attempts if isinstance(a["report"], dict)), None)
        if latest and (warnings := sched.verification_skip_warnings(
            task["project_id"], task_id, latest["report"], before=latest.get("finished_at"),
        )):
            latest["verification_warnings"] = warnings
        # B162: files the latest attempt changed outside the task's scope, by the accept gate's own rule.
        if latest:
            from ma_brain.handoff_policy import scope_outside_files

            if outside := scope_outside_files(task["spec"], latest["report"]):
                latest["scope_outside"] = outside
        if undo := sched.undo_views(task["project_id"]).get(task_id):  # F85
            task["undo"] = undo
        return for_phone(request, "task", {
            "task": task, "attempts": attempts, "artifacts": artifacts, "events": events, "logs": logs,
        })

    @app.get("/api/live/tasks/{task_id}/diff")
    def live_task_diff(
        task_id: str, project_id: str, response: Response, attempt_no: int | None = None,
    ) -> TaskDiff:
        # FastAPI runs this synchronous handler in a thread.
        result = with_task_commits(app, cfg, read_task_diff, project_id=project_id, task_id=task_id, attempt_no=attempt_no)
        response.headers["Cache-Control"] = "no-store"
        return result

    @app.get("/api/live/events")
    async def live_events(request: Request, project_id: str | None = None):
        last_id = request.headers.get("Last-Event-ID")
        after_seq = int(last_id) if last_id and last_id.isdigit() else 0
        q = sched.subscribe_events(page=True)

        async def _gen():
            try:
                for evt in sched.list_events_since(project_id=project_id, after_seq=after_seq, limit=200):
                    yield {"id": str(evt["seq"]), "event": evt["event_type"], "data": json.dumps(for_phone(request, "event", evt))}
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(q.get(), timeout=15.0)
                        if project_id and evt.get("project_id") not in (project_id, "_global", "_system"):
                            continue
                        # What only tells the page to read again has no place in the order of events to go on from.
                        yield {**({"id": str(evt["seq"])} if "seq" in evt else {}), "event": evt["event_type"],
                               "data": json.dumps(for_phone(request, "event", evt))}
                    except asyncio.TimeoutError:
                        yield {"event": "ping", "data": json.dumps({"time": utc_now_iso()})}
            finally:
                sched.unsubscribe_events(q)

        return EventSourceResponse(_gen())

    @app.post("/api/live/runs")
    async def live_create_run(body: dict[str, Any]) -> dict[str, Any]:

        title = (body.get("title") or "").strip()
        goal = (body.get("goal") or title).strip()
        if not title:
            raise HTTPException(status_code=400, detail=tr("run.no_title"))
        canvas_id = body.get("canvas_id")
        project_id = body.get("project_id")
        state = store.get_state()
        if not project_id:
            try:
                canvas = _find_canvas(state, canvas_id)
            except ValueError:
                pass
            else:
                projects = {card["project_id"] for card in canvas_project_cards(state, canvas) if card.get("project_id")}
                if len(projects) > 1:
                    raise HTTPException(status_code=400, detail=tr("run.no_project"))
        raw_pid = _resolve_live_project_id(store, canvas_id=canvas_id, explicit_project_id=project_id)
        pid = _require_registered_project(app, raw_pid)
        # F61: work starts under the project's governing canvas. A request from another canvas of the project is
        # refused rather than run with a team the operator is not looking at.
        governing = resolve_project_canvases(state).get(pid)
        if canvas_id in canvases_by_project(state).get(pid, ()) and governing != canvas_id:
            now = f"canvas '{governing}' governs it now" if governing else "no canvas governs it now"
            raise HTTPException(
                status_code=409,
                detail=f"Canvas '{canvas_id}' does not govern project '{pid}' ({now}). "
                f"Make '{canvas_id}' the project's governing canvas first",
            )

        # Publish the governing canvas's policy before dispatching work.
        try:
            _publish_canvas_policies(state, sched, only_project_id=pid)
        except Exception:
            # Run creation still uses the Broker's existing policy when the canvas cannot be synced.
            logger.debug("Could not sync the canvas policy for project %s", pid, exc_info=True)

        brain_agent_id = str(body.get("brain_agent_id") or "").strip() or None
        brain_id = None
        if brain_agent_id:
            agents = state.get("inventory", {}).get("agents", [])
            agent = next((agent for agent in agents if agent["id"] == brain_agent_id), {})
            brain_id = agent.get("brain_id") or brain_agent_id

        tasks_input = body.get("tasks")
        if tasks_input and not brain_agent_id:
            # B56: refuse bad tasks before the run exists, so a refusal leaves no empty run behind.
            with _task_errors_as_http():
                sched.validate_task_dag(project_id=pid, run_id=str(body.get("run_id") or ""), tasks=tasks_input)

        try:
            run_res = sched.create_or_update_run(
                project_id=pid,
                title=title,
                goal=goal,
                auto_merge_low_risk=bool(body.get("auto_merge_low_risk", False)),
                run_id=body.get("run_id"),
                planning_brain_id=brain_id,
                autonomy=body.get("autonomy"),
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if brain_agent_id:
            return {"project_id": pid, "run": run_res, "dag": None, "brain_agent_id": brain_agent_id}

        run_id = run_res["run_id"]
        dag_res = None
        if not tasks_input and body.get("scaffold_smoke_dag"):
            flat_workers = _flatten_worker_executors(sched.list_workers(include_offline=True))
            target_agent = body.get("target_agent")
            if not target_agent:
                ready = [w["agent_id"] for w in flat_workers if w.get("health") in ("READY", "BUSY")]
                target_agent = ready[0] if ready else "local-mock-1"
            smoke_id = f"smoke-{run_id[-6:].lower()}"
            tasks_input = [
                {
                    "schema_version": "1.0",
                    "project_id": pid,
                    "run_id": run_id,
                    "task_id": smoke_id,
                    "title": f"Smoke verify: {title[:60]}",
                    "task_type": "VERIFY",
                    "priority": 60,
                    "target_agent": target_agent,
                    "sandbox_mode": "read-only",
                    "objective": {
                        "summary": f"Verify workspace health and echo run goal: {goal[:200]}",
                        "acceptance_criteria": ["Smoke check finishes cleanly with exit code 0"],
                    },
                    "verification": {
                        "require_clean_git_diff": True,
                        "commands": [
                            {"name": "smoke-echo", "cmd": f'"{sys.executable}" -c "print(\'MA smoke OK\')"', "required": True}
                        ],
                    },
                }
            ]
        if tasks_input:
            with _task_errors_as_http():
                dag_res = sched.submit_task_dag(project_id=pid, run_id=run_id, tasks=tasks_input)
        return {"project_id": pid, "run": run_res, "dag": dag_res, "brain_agent_id": brain_agent_id}

    @app.put("/api/live/runs/{run_id}/autonomy")
    async def live_set_run_autonomy(run_id: str, body: SetRunAutonomyRequest) -> dict[str, Any]:
        try:
            return sched.set_run_autonomy(run_id, body.autonomy)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/live/runs/{run_id}/approve-dag")
    async def live_approve_dag(run_id: str, body: ApproveDagRequest | None = None) -> dict[str, Any]:
        try:
            return sched.approve_run_dag(run_id, body.task_ids if body else None)
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/live/runs/{run_id}/reject-dag")
    async def live_reject_dag(run_id: str, body: RejectDagRequest) -> dict[str, Any]:
        try:
            return sched.reject_run_dag(run_id, body.feedback)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @contextlib.contextmanager
    def _task_errors_as_http():
        """Task submission errors as client errors with the reason, not a bare 500 (B56)."""
        try:
            yield
        except (InvalidReviewReferenceError, InvalidExplorationReferenceError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PolicyViolationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (SchemaValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/runs/{run_id}/tasks")
    async def live_dispatch_task(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        run = sched.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        pid = run["project_id"]
        title = str(body.get("title") or "").strip()
        target_agent = str(body.get("target_agent") or "").strip()
        if len(title) < 3:
            raise HTTPException(status_code=400, detail=tr("dispatch.title_short"))
        if not target_agent:
            raise HTTPException(status_code=400, detail=tr("dispatch.no_agent"))

        raw_tid = str(body.get("task_id") or f"t-{uuid.uuid4().hex[:6]}").strip().lower()
        task_id = re.sub(r"[^a-z0-9_-]", "-", raw_tid).strip("-_")[:40]
        if not task_id or not task_id[0].isalnum():
            task_id = f"t-{uuid.uuid4().hex[:6]}"

        task_type = str(body.get("task_type") or "IMPLEMENT").upper()
        sandbox_mode = str(body.get("sandbox_mode") or ("read-only" if task_type in ("REVIEW", "VERIFY", "RESEARCH") else "workspace-write"))
        summary = str(body.get("objective_summary") or title).strip()
        criteria_raw = body.get("acceptance_criteria")
        if isinstance(criteria_raw, list) and criteria_raw:
            criteria = [str(c).strip() for c in criteria_raw if str(c).strip()]
        else:
            criteria = [f"Complete task: {title}"]

        verify_cmds: list[dict[str, Any]] = []
        raw_cmd = str(body.get("verify_cmd") or "").strip(" \t")
        if raw_cmd:
            verify_cmds.append({"name": "verify", "cmd": raw_cmd, "required": True, "timeout_sec": 180})
        verification = body.get("verification", {"commands": verify_cmds})
        if not isinstance(verification, dict) or not isinstance(verification.get("commands", []), list):
            raise HTTPException(status_code=400, detail=tr("dispatch.commands_not_list"))
        verification = {"commands": [], "require_clean_git_diff": False, **verification}
        if sandbox_mode == "read-only":
            verification["require_clean_git_diff"] = True
        if not verification["commands"] and body.get("allow_empty_verification") is True:
            verification["allow_empty"] = True  # persisted so the acceptance gate honours the explicit choice
        if not verification["commands"] and verification.get("allow_empty") is not True:
            raise HTTPException(status_code=400, detail=tr("dispatch.no_verification"))

        depends_on = [str(d).strip() for d in (body.get("depends_on") or []) if str(d).strip()]
        task_spec = {
            "schema_version": "1.0",
            "project_id": pid,
            "run_id": run_id,
            "task_id": task_id,
            "title": title[:140],
            "task_type": task_type,
            "priority": int(body.get("priority", 60)),
            "target_agent": target_agent,
            "depends_on": depends_on,
            "sandbox_mode": sandbox_mode,
            "objective": {
                "summary": summary[:7500],
                "acceptance_criteria": criteria,
            },
            "verification": verification,
        }
        if "review_of" in body:  # F31: a cross review of another task's current head
            task_spec["review_of"] = body["review_of"]
        if "scope" in body:
            task_spec["scope"] = body["scope"]
        if isinstance(body.get("execution_limits"), dict):  # the dispatch dialog's time limit
            task_spec["execution_limits"] = body["execution_limits"]
        if body.get("reasoning_effort"):  # F72: less effort than the Agent card's, for this task
            task_spec["reasoning_effort"] = str(body["reasoning_effort"])
        if body.get("permission_level"):  # picked by hand, which allows it for this task
            task_spec["permission_level"] = str(body["permission_level"])
        if body.get("explore") is True:  # F69: try an alternative on its own branch; never merged
            task_spec["explore"] = True
        if body.get("base_from_task"):  # F69: continue an accepted exploration
            task_spec["base_from_task"] = str(body["base_from_task"]).strip()
        with _task_errors_as_http():
            dag_res = sched.submit_task_dag(
                project_id=pid, run_id=run_id, tasks=[task_spec], granted=True, accept_gaps=body.get("accept_gaps") is True,
            )
        waiting = sched.permission_waiting(task_id)
        return {
            "project_id": pid, "run_id": run_id, "task": task_spec, "dag": dag_res, **({"waiting": waiting} if waiting else {}),
        }

    @app.post("/api/live/runs/{run_id}/resume")
    async def live_resume_run(run_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        pid = _resolve_live_project_id(store, canvas_id=req.get("canvas_id"), explicit_project_id=req.get("project_id"))
        try:
            return sched.resume_run(
                project_id=pid,
                run_id=run_id,
                reset_counters=bool(req.get("reset_counters", True)),
                note=req.get("note", "Resumed from Topology Studio"),
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def _owning_project(table: str, key: str, value: str, explicit: Any) -> str:
        """The project a run or task belongs to, from its own row; a given project_id must agree (F15)."""
        row = app.state.storage.query_one(f"SELECT project_id FROM {table} WHERE {key} = ?", (value,))
        if not row:
            raise HTTPException(status_code=404, detail=f"{key.split('_')[0].capitalize()} '{value}' not found")
        if explicit and explicit != row["project_id"]:
            raise HTTPException(status_code=409, detail=f"'{value}' belongs to project '{row['project_id']}'")
        return row["project_id"]

    def _archive_flag(req: dict[str, Any]) -> bool:
        archived = req.get("archived", True)
        if not isinstance(archived, bool):
            raise HTTPException(status_code=400, detail="'archived' must be true or false")
        return archived

    @app.post("/api/live/runs/{run_id}/cancel")
    async def live_cancel_run(run_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        pid = _owning_project("runs", "run_id", run_id, req.get("project_id"))
        try:
            return sched.cancel_run(
                project_id=pid, run_id=run_id, reason=str(req.get("reason") or "Cancelled in Topology Studio")[:500],
                stop_turn=True,
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/live/runs/{run_id}/finish")
    async def live_finish_run(run_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        pid = _owning_project("runs", "run_id", run_id, req.get("project_id"))
        try:
            return sched.finish_run(project_id=pid, run_id=run_id, reason=str(req.get("reason") or ""))
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/runs/{run_id}/archive")
    async def live_archive_run(run_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        pid = _owning_project("runs", "run_id", run_id, req.get("project_id"))
        try:
            return sched.set_run_archived(project_id=pid, run_id=run_id, archived=_archive_flag(req))
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/live/tasks/{task_id}/exploration-branch/delete")
    async def live_delete_exploration_branch(task_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """F69: delete an ended exploration's branches. Operator only: the Brain has no route or tool for it."""
        req = body or {}
        pid = _owning_project("tasks", "task_id", task_id, req.get("project_id"))
        try:
            # On the loop, as an accept is: it writes and broadcasts, and the Git call is local and short.
            return sched.delete_exploration_branch(project_id=pid, task_id=task_id)
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/live/tasks/{task_id}/archive")
    async def live_archive_task(task_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        pid = _owning_project("tasks", "task_id", task_id, req.get("project_id"))
        try:
            return sched.set_task_archived(project_id=pid, task_id=task_id, archived=_archive_flag(req))
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/live/projects/{project_id}/archive")
    async def live_archive_project(project_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        try:
            return sched.set_project_archived(project_id=project_id, archived=_archive_flag(req))
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def _landing_in_progress(project_id: str) -> list[dict[str, Any]]:
        job = land_jobs.get(project_id)
        if job and job.get("status") == "running":
            return [{"code": "landing_running", "message": "it is being landed on its protected branch"}]
        if sched.delivery_in_flight(project_id):  # of a cancelled one: an open one is a blocker of its own
            return [{"code": "delivery_running", "message": "a delivery to its sources is still stopping"}]
        # F67: a clone, sync or push job reads and writes the project's bare repository.
        upstream_jobs = getattr(app.state, "upstream_jobs", None)
        job = upstream_jobs.get(project_id) if upstream_jobs else None
        if job and job.get("status") == "running":
            return [{"code": "upstream_running", "message": "an operation with its upstream repository is running"}]
        return []

    @app.get("/api/live/projects/{project_id}/deletion")
    async def live_preview_project_deletion(project_id: str, response: Response) -> dict[str, Any]:
        """What deleting the project would remove (counts and names) and what stops it now. Changes nothing."""
        try:
            preview = sched.preview_project_deletion(project_id, also_running=lambda: _landing_in_progress(project_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        state = store.get_state()
        names = {canvas.get("id"): canvas.get("name") or canvas.get("id") for canvas in state.get("canvases") or []}
        preview["canvases"] = [
            {"id": canvas_id, "name": names.get(canvas_id, canvas_id)}
            for canvas_id in canvases_by_project(state).get(project_id, [])
        ]
        # Worker nodes are not told about a deletion: their mirror and worktrees of the project stay on their disks.
        preview["worker_files_kept"] = True
        response.headers["Cache-Control"] = "no-store"
        return preview

    @app.post("/api/live/projects/{project_id}/delete")
    async def live_delete_project(project_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Delete an archived, idle project for good. Operator only; the body repeats the project ID.

        Every condition is checked again inside the Broker's transaction, which also takes the project out of the
        Studio state. Then the canvases are published (permissions and Brain project lists follow) and the project's
        directories on the Broker are removed; one that could not be removed is named in `leftovers`.
        """
        if (body or {}).get("project_id") != project_id:
            raise HTTPException(status_code=400, detail="The request body must repeat the project_id being deleted")
        canvases: list[dict[str, str]] = []

        def clean_studio() -> None:
            canvases.extend(store.mutate(lambda state: remove_project_from_studio(state, project_id)))

        try:
            result = sched.delete_project(
                project_id, also_running=lambda: _landing_in_progress(project_id), before_commit=clean_studio,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ProjectDeletionBlocked as exc:
            raise HTTPException(
                status_code=409, detail={"code": "deletion_blocked", "blockers": exc.blockers, "message": str(exc)},
            ) from exc
        _publish_canvas_policies(store.get_state(), sched)
        return {**result, "canvases": canvases, "worker_files_kept": True, "canvas_revision": store.get_revision()}

    @app.post("/api/live/tasks/{task_id}/accept")
    async def live_accept_task(task_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        pid = _resolve_live_project_id(store, canvas_id=req.get("canvas_id"), explicit_project_id=req.get("project_id"))
        try:
            return sched.accept_and_merge_task(
                project_id=pid,
                task_id=task_id,
                attempt_no=req.get("attempt_no"),
                review_summary=req.get("review_summary", "Accepted in Topology Studio"),
                skip_cross_review=req.get("skip_cross_review") is True,
                scope_override_reason=req.get("scope_override_reason"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/tasks/{task_id}/reject")
    async def live_reject_task(task_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        pid = _resolve_live_project_id(store, canvas_id=req.get("canvas_id"), explicit_project_id=req.get("project_id"))
        with _task_errors_as_http():
            return sched.reject_and_requeue_task(
                project_id=pid,
                task_id=task_id,
                review_feedback=req.get("review_feedback", "Rejected in Topology Studio"),
                next_target_agent=req.get("next_target_agent"),
                fresh=req.get("fresh", False),
            )

    def _require_operator_for_spec_patch(request: Request, req: dict[str, Any]) -> None:
        auth = request.headers.get("authorization")
        if req.get("spec_patch") is not None and auth:
            scheme, _, token = auth.partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(
                token.strip().encode(), app.state.operator_token.encode(),
            ):
                raise HTTPException(status_code=401, detail="Task amendments from Studio require operator access")

    @app.post("/api/live/tasks/{task_id}/retry")
    async def live_retry_task(request: Request, task_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        _require_operator_for_spec_patch(request, req)
        pid = _resolve_live_project_id(store, canvas_id=req.get("canvas_id"), explicit_project_id=req.get("project_id"))
        with _task_errors_as_http():
            return sched.retry_failed_task(
                project_id=pid,
                task_id=task_id,
                next_target_agent=req.get("next_target_agent"),
                note=req.get("note", ""),
                resume_from_attempt=req.get("resume_from_attempt"),
                feedback=req.get("feedback"),
                fresh=req.get("fresh", False),
                from_base=req.get("from_base", False),
                spec_patch=req.get("spec_patch"),
                permission_level=req.get("permission_level"),
                granted=True,
                accept_gaps=req.get("accept_gaps") is True,
            )

    @app.post("/api/live/tasks/{task_id}/permission")
    async def live_decide_task_permission(task_id: str, body: TaskPermissionRequest) -> dict[str, Any]:
        """The operator's answer to a queued task that waits for them (`permission.waiting`)."""
        try:
            return sched.decide_task_permission(task_id, body.decision)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/live/agents/{agent_id}/permission")
    async def live_agent_permission(agent_id: str, project_id: str = "") -> dict[str, Any]:
        """What an agent may do in one project without asking, and what it cannot hold on its machine."""
        if not project_id:
            raise HTTPException(status_code=400, detail=tr("permission.which_project"))
        try:
            return sched.agent_permission(agent_id, project_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/live/agents/{agent_id}/permission")
    async def live_set_agent_permission(
        agent_id: str, body: AgentPermissionRequest, project_id: str = "",
    ) -> dict[str, Any]:
        """`ceiling` holds in this project only; `accept` and `withdraw` for the agent in every project."""
        if not project_id:
            raise HTTPException(status_code=400, detail=tr("permission.which_project"))
        if not IDENTIFIER_PATTERN.fullmatch(agent_id):
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")
        try:
            return sched.set_agent_permission(agent_id, project_id, **body.model_dump())
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/tasks/{task_id}/drop")
    async def live_drop_task(task_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        pid = _resolve_live_project_id(store, canvas_id=req.get("canvas_id"), explicit_project_id=req.get("project_id"))
        try:
            return sched.drop_task(
                project_id=pid,
                task_id=task_id,
                reason=str(req.get("reason") or "Dropped in Topology Studio"),
            )
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/tasks/{task_id}/notes")
    async def live_add_task_note(task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Say something to the agent at work: it gets it when this attempt has ended."""
        pid = _resolve_live_project_id(store, canvas_id=body.get("canvas_id"), explicit_project_id=body.get("project_id"))
        with _task_errors_as_http():
            return sched.add_task_note(
                project_id=pid, task_id=task_id, note_id=str(body.get("note_id") or ""), text=str(body.get("text") or ""),
            )

    @app.delete("/api/live/tasks/{task_id}/notes/{note_id}")
    async def live_withdraw_task_note(task_id: str, note_id: str, project_id: str) -> dict[str, Any]:
        with _task_errors_as_http():
            return sched.withdraw_task_note(project_id=project_id, task_id=task_id, note_id=note_id)

    @app.post("/api/live/tasks/{task_id}/continue")
    async def live_continue_task(request: Request, task_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        _require_operator_for_spec_patch(request, req)
        pid = _resolve_live_project_id(store, canvas_id=req.get("canvas_id"), explicit_project_id=req.get("project_id"))
        with _task_errors_as_http():
            return sched.continue_task_session(
                project_id=pid,
                task_id=task_id,
                message=str(req.get("message") or ""),
                next_target_agent=req.get("next_target_agent"),
                spec_patch=req.get("spec_patch"),
                permission_level=req.get("permission_level"),
                granted=True,
                accept_gaps=req.get("accept_gaps") is True,
            )
