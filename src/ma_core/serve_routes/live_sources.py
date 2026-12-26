"""Where a project's code comes from, in one form for a project with one source and one with several.

- `GET /api/live/projects/{id}/sources`: `{project_id, several, sources: [...]}`, each as
  `BrokerScheduler.source_view` describes it. A one-source project has a single entry, `main`, from what the Broker
  records today; its `kind` may also be `push` (the code was pushed here) or None (not recorded), its `node_id` names
  another computer, and its `delivery` is what the project's Deliver does now (`land` and `node_export` too).
- `PUT /api/live/projects/{id}/sources/{source_id}/github-pr`: that source's pull-request settings, with the body of
  `PUT .../github-pr`; `main` is that very setting.

Nothing here asks the network: what only GitHub can tell is "known only at delivery".
"""

from __future__ import annotations

import asyncio
import subprocess
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response

from ma_broker.scheduler import BrokerScheduler, StateConflictError
from ma_broker.scheduling.projects import _git_at
from ma_broker.scheduling.source_items import MAIN_SOURCE
from ma_core.messages import tr
from ma_core.serve_routes._support import for_phone


def register_live_source_routes(app: FastAPI, *, sched: BrokerScheduler) -> None:
    def main_delivery(project_id: str) -> dict[str, Any]:
        plan = app.state.delivery_plan(project_id, None)
        kind, details = plan["kind"], plan["details"]
        if kind == "pull_request" and (own := details.get("own_branch")):
            return {"kind": "branch", "available": True, "reason_code": "not_github", "reason": tr("sources.why.not_github"),
                    "repository": None, "branch": own["branch"], "base": own["base"]}
        repository, base = details.get("repository") or None, details.get("base")
        if kind == "land":
            base = details.get("branch")
        reason = plan["reason"]
        if kind is None:
            reason = tr("sources.why.nowhere" if sched.project_source(project_id) else "sources.why.no_record")
        elif plan["available"]:
            reason = tr(f"sources.why.{kind}", **{"land": {"branch": base}, "pull_request": {"repository": repository}}.get(kind, {}))
        return {"kind": kind, "available": plan["available"], "reason_code": plan["reason_code"] or kind, "reason": reason,
                "repository": repository, "branch": details.get("head"), "base": base}

    def main_commits(project: dict[str, Any], source: dict[str, Any], branch: str) -> tuple[str | None, str | None]:
        """What was last taken from the source and delivered to it; None: today's records do not say. `branch`: the
        project's main branch."""
        project_id, kind = project["project_id"], source.get("kind")
        if kind == "upstream":
            opened = sched.storage.query_one(
                'SELECT "commit" FROM run_pull_requests WHERE project_id = ? AND status = \'OPENED\''
                " ORDER BY updated_at DESC, rowid DESC LIMIT 1", (project_id,),
            )
            return sched.upstream_local_commit(project_id, branch), opened["commit"] if opened else None
        if kind == "node_dir" or (kind == "local_dir" and not source["is_git"]):
            written = sched.storage.query_one(
                "SELECT json_extract(event_json, '$.payload.new_commit') AS new_commit FROM events WHERE project_id = ?"
                " AND event_type = 'integration.synced' AND json_extract(event_json, '$.payload.direction') = 'write_back'"
                " ORDER BY seq DESC LIMIT 1", (project_id,),
            )
            return source["commit"], written["new_commit"] if written else None
        if kind == "local_dir" and project["integration_commit"]:
            # Later syncs and landings are not recorded against a local repository; what can be told is whether the
            # newest commit of its branch is in the project already.
            try:
                head = _git_at(source["path"], "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}")
            except (OSError, subprocess.SubprocessError):
                return None, None
            commit = head.stdout.strip() if head.returncode == 0 else ""
            if commit and sched._is_ancestor(project_id, commit, project["integration_commit"]):
                return commit, None
        return None, None

    def main_source(project: dict[str, Any]) -> dict[str, Any]:
        project_id = project["project_id"]
        source = sched.project_source(project_id) or {}
        kind = source.get("kind")
        if kind in ("local_dir", "node_dir"):
            kind = "git_dir" if source["is_git"] else "folder"
        branch = str((project["config"]["git"].get("protected_branches") or ["main"])[0]).removeprefix("refs/heads/")
        taken, delivered = main_commits(project, source, branch)
        settings = sched.get_github_pr(project_id)
        return {
            "source_id": MAIN_SOURCE, "folder": None, "kind": "git_url" if kind == "upstream" else kind,
            "path": source.get("path"), "url": source.get("url"),
            "branch": source.get("branch") or (branch if kind == "git_dir" else None),
            "node_id": source.get("node_id"), "taken_commit": taken, "delivered_commit": delivered,
            "delivery": main_delivery(project_id),
            "pull_request": {key: settings[key] for key in ("github_pr", "target", "credential")},
        }

    @app.get("/api/live/projects/{project_id}/sources")
    async def live_project_sources(request: Request, project_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")

        def look() -> dict[str, Any]:
            items = sched.source_items(project_id)
            sources = [{**sched.source_view(item), "node_id": None} for item in items] or [main_source(project)]
            return {"project_id": project_id, "several": bool(items), "sources": sources}

        return for_phone(request, "sources", await asyncio.to_thread(look))

    @app.put("/api/live/projects/{project_id}/sources/{source_id}/github-pr")
    async def live_set_source_github_pr(project_id: str, source_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            sched.set_source_github_pr(project_id, source_id, body)
            return await asyncio.to_thread(sched.source_github_pr, project_id, source_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError:
            # Schema errors can quote an invalid literal credential.
            raise HTTPException(status_code=400, detail="Invalid GitHub PR settings. Use an env: or file: reference.") from None
