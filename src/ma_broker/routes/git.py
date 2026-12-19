"""Git Smart HTTP gateway route."""

from __future__ import annotations

import base64
import hmac
from collections.abc import Callable

from fastapi import FastAPI, Header, HTTPException, Request, Response

from ma_broker.scheduler import BrokerScheduler, PolicyViolationError
from ma_git.git_http_gateway import GitHttpGateway, RefPolicyError


def register_git(
    app: FastAPI,
    *,
    sched: BrokerScheduler,
    gateway: GitHttpGateway,
    worker_token: str,
    dashboard_token: str,
    _resolve_worker_hmac_secret: Callable[[str], str | None],
) -> None:
    @app.api_route("/git/{project_id}.git/{git_path:path}", methods=["GET", "POST"])
    async def git_smart_http(
        project_id: str,
        git_path: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        auth_hdr = (authorization or "").strip()
        token = ""
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr[7:].strip()
        elif auth_hdr.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8", errors="replace")
                _, _, token = decoded.partition(":")
            except Exception:
                token = ""

        push_node_id: str | None = None
        if _resolve_worker_hmac_secret(token) is not None:
            actor_role = "worker"
            if token != worker_token:
                creds = sched.get_node_credentials(worker_token=token)
                push_node_id = str(creds["node_id"]) if creds else None
        elif token and hmac.compare_digest(token.encode(), dashboard_token.encode()):
            # The operator (or a Brain using the operator token) may read everything but push only to import/*
            # and ops/* staging refs (check_operator_ref_policy), from wherever the code lives.
            actor_role = "operator"
        elif token and (brain := sched.resolve_brain_token(token)) is not None:
            # B103: a Brain on another machine fetches task branches to review the real diff. Its own token
            # reads the projects it is scoped to and never pushes (the gateway refuses receive-pack for it).
            if project_id not in sched.storage.loads(brain["project_ids_json"]):
                raise HTTPException(status_code=403, detail="Brain does not have access to this project")
            actor_role = "brain"
        else:
            raise HTTPException(
                status_code=401,
                detail="Authentication required for Git Smart HTTP",
                headers={"WWW-Authenticate": 'Basic realm="ma-git"'},
            )
        proj = sched.get_project(project_id)
        if not proj:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        git_cfg = proj["config"]["git"]
        body = await request.body()

        def worker_ref_guard(refs: list[str]) -> None:
            try:
                sched.check_worker_push_refs(project_id, refs, push_node_id)
            except PolicyViolationError as exc:
                raise RefPolicyError(str(exc)) from exc

        status_code, resp_headers, resp_body = await gateway.handle_request(
            project_id=project_id,
            git_subpath=git_path,
            method=request.method,
            query_string=request.url.query,
            headers={k.lower(): v for k, v in request.headers.items()},
            body=body,
            actor_role=actor_role,
            protected_branches=git_cfg.get("protected_branches", ["main", "master"]),
            integration_branch=git_cfg.get("integration_branch", "agent/integration"),
            worker_ref_guard=worker_ref_guard,
        )
        return Response(content=resp_body, status_code=status_code, headers=resp_headers)
