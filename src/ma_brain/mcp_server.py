"""Local MCP Server (`ma-mcp`) exposing Broker orchestration tools for Mode A Claude sessions."""

from __future__ import annotations

import argparse
import os
import re
import sys
import uuid
from typing import TYPE_CHECKING, Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ma_brain.handoff_policy import (
    build_compact_snapshot,
    compact_capacity,
    compact_events_response,
    compact_report,
    compact_workers,
)
from ma_broker.scheduling.common import (
    BRAIN_AWAIT_MAX_COALESCE_SEC,
    BRAIN_AWAIT_MAX_SEC,
    PolicyViolationError,
    StateConflictError,
)
from ma_core.broker_tls import broker_tls
from ma_core.permission_levels import READ
from ma_core.security import SecretResolutionError, resolve_secret_ref

if TYPE_CHECKING:  # importing it takes longer than everything else here, and a planner turn waits for this server
    from ma_broker.scheduler import BrokerScheduler

RefreshQuota = Annotated[bool, Field(
    description="Refresh executor quota first. Waits up to 20 seconds and is limited to once every 10 minutes.",
)]

VALID_TASK_TYPES = {"IMPLEMENT", "REFACTOR", "BUGFIX", "TEST", "REVIEW", "VERIFY", "RESEARCH", "CONFLICT_RESOLVE"}
ALLOWED_TASKSPEC_KEYS = {
    "schema_version",
    "review_of",
    "project_id",
    "run_id",
    "task_id",
    "title",
    "task_type",
    "priority",
    "target_agent",
    "routing_rationale",
    "depends_on",
    "scope",
    "base_commit",
    "reasoning_effort",
    "permission_level",
    "explore",
    "base_from_task",
    "sandbox_mode",
    "objective",
    "context_pack",
    "verification",
    "execution_limits",
}


_DISPATCH_TASK_SPEC_GUIDANCE = (
    "Schema boilerplate (`schema_version`, `project_id`, `run_id`) is auto-filled. "
    'Use specific `scope.paths` globs (for example `["src/pkg/**", "tests/test_example.py"]`; avoid `["**/*"]`). '
    "Set `scope.exclusive: false` to run in parallel despite minor scope overlaps. "
    "`verification.commands` accepts single-line command strings or "
    "`{name, cmd, required, timeout_sec, shell, cwd_relative}` objects: put one portable executable command per entry "
    "(no prose or newlines; put separate commands in separate entries), such as "
    "`python -m pytest tests/test_example.py` and `git diff --check`. "
    "Write `python` (the Worker runs it via its virtualenv) instead of host-specific absolute interpreter paths. "
    "Commands run directly without a shell by default; check `list_workers` for target `host_os` and `shell`, and "
    "set `shell: true` only when shell syntax is genuinely needed. When `verification.commands` is empty, the "
    "project's default verification commands are used unless `verification.allow_empty` is true. "
    "`explore: true` tries an alternative on its own branch: verified like any task, never merged when accepted, "
    "and not queued behind overlapping scopes. `base_from_task: <accepted exploration task_id>` starts a task "
    "from that exploration's head; it merges normally."
)


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def normalize_task_spec(raw: dict[str, Any], *, project_id: str, run_id: str) -> dict[str, Any]:
    """Normalize LLM-authored TaskSpec dicts to satisfy task-spec.schema.json cleanly."""
    src = dict(raw or {})
    raw_tid = str(src.get("task_id") or src.get("id") or f"t-{uuid.uuid4().hex[:6]}").strip().lower()
    tid = re.sub(r"[^a-z0-9_-]", "-", raw_tid).strip("-_")[:46]
    if not tid or not tid[0].isalnum():
        tid = f"t-{uuid.uuid4().hex[:6]}"

    target_agent = str(
        src.get("target_agent") or src.get("assignee") or src.get("agent_id") or ""
    ).strip()

    raw_type = str(src.get("task_type") or src.get("type") or "IMPLEMENT").strip().upper()
    type_aliases = {"CODE": "IMPLEMENT", "FEATURE": "IMPLEMENT", "FIX": "BUGFIX", "ANALYZE": "RESEARCH", "PLAN": "RESEARCH", "LOG": "IMPLEMENT"}
    task_type = type_aliases.get(raw_type, raw_type)
    if task_type not in VALID_TASK_TYPES:
        task_type = "IMPLEMENT"

    raw_sandbox = str(src.get("sandbox_mode") or src.get("sandbox") or "").strip().lower()
    if raw_sandbox not in ("workspace-write", "read-only"):
        sandbox_mode = "read-only" if task_type in ("REVIEW", "VERIFY", "RESEARCH") else "workspace-write"
    else:
        sandbox_mode = raw_sandbox
    permission_level = str(src.get("permission_level") or "").strip().lower()
    if permission_level == READ:
        sandbox_mode = "read-only"

    raw_obj = src.get("objective")
    if isinstance(raw_obj, str):
        summary = raw_obj.strip()
        criteria = _str_list(src.get("acceptance_criteria"))
        non_goals = _str_list(src.get("non_goals"))
        spec_doc_path = None
    elif isinstance(raw_obj, dict):
        summary = str(raw_obj.get("summary") or raw_obj.get("description") or src.get("summary") or src.get("description") or src.get("prompt") or src.get("title") or "").strip()
        criteria = _str_list(raw_obj.get("acceptance_criteria") or src.get("acceptance_criteria"))
        non_goals = _str_list(raw_obj.get("non_goals") or src.get("non_goals"))
        spec_doc_path = raw_obj.get("spec_doc_path")
    else:
        summary = str(src.get("summary") or src.get("description") or src.get("prompt") or src.get("goal") or src.get("title") or "").strip()
        criteria = _str_list(src.get("acceptance_criteria"))
        non_goals = _str_list(src.get("non_goals"))
        spec_doc_path = None

    # Context files have no slot on `objective`; surface them in the summary rather than dropping them.
    extra_files = _str_list(src.get("context_files"))
    if isinstance(raw_obj, dict):
        extra_files += _str_list(raw_obj.get("context_files"))
    if isinstance(src.get("context_pack"), dict) and "files" in src["context_pack"]:
        pack = dict(src["context_pack"])
        extra_files += _str_list(pack.pop("files"))
        src["context_pack"] = pack
    extra_files = list(dict.fromkeys(extra_files))

    title = str(src.get("title") or summary[:80] or tid).strip()[:140]
    if len(title) < 3:
        title = f"Task {tid}"
    if not summary:
        summary = title
    if extra_files:
        summary = summary[:6000] + "\n\nContext files: " + ", ".join(extra_files)
    if not criteria:
        criteria = [f"Complete task: {title}"]

    objective: dict[str, Any] = {
        "summary": summary[:7500],
        "acceptance_criteria": criteria,
    }
    if non_goals:
        objective["non_goals"] = non_goals
    if spec_doc_path:
        objective["spec_doc_path"] = str(spec_doc_path)

    raw_ver = src.get("verification") if isinstance(src.get("verification"), dict) else {}
    if "commands" in raw_ver:
        raw_commands = raw_ver["commands"]
        if not isinstance(raw_commands, list):
            raise ValueError(
                f"task {tid}: verification.commands must be an array of command strings or "
                f'{{"name", "cmd", ...}} objects (for example ["python -m pytest -q"] or []); '
                f"got {type(raw_commands).__name__}: {raw_commands!r:.80}"
            )
    else:
        raw_commands = []
    cmds: list[dict[str, Any]] = []
    for n, c in enumerate(raw_commands, start=1):
        if isinstance(c, str) and c.strip():
            cmds.append({"name": f"check-{n}", "cmd": c.strip(" \t"), "required": True, "timeout_sec": 300})
        elif isinstance(c, dict) and str(c.get("cmd") or "").strip():
            entry: dict[str, Any] = {
                "name": str(c.get("name") or "check")[:60],
                "cmd": str(c["cmd"]),
                "required": bool(c.get("required", True)),
                "timeout_sec": int(c.get("timeout_sec", 180)),
            }
            if "shell" in c and c["shell"] is not None:
                entry["shell"] = c["shell"]
            if "cwd_relative" in c and c["cwd_relative"] is not None:
                entry["cwd_relative"] = c["cwd_relative"]
            cmds.append(entry)
        else:
            raise ValueError(
                f"task {tid}: verification.commands[{n - 1}] must be a non-empty command string "
                f"or an object with a non-empty 'cmd'; got {c!r:.80}"
            )
    verification: dict[str, Any] = {
        "require_clean_git_diff": bool(raw_ver.get("require_clean_git_diff", sandbox_mode == "read-only")),
        "commands": cmds,
    }
    if "max_diff_lines_override" in raw_ver:
        verification["max_diff_lines_override"] = int(raw_ver["max_diff_lines_override"])
    if raw_ver.get("allow_empty") is True:
        verification["allow_empty"] = True

    normalized: dict[str, Any] = {
        "schema_version": "1.0",
        "project_id": project_id,
        "run_id": run_id,
        "task_id": tid,
        "title": title,
        "task_type": task_type,
        "priority": max(0, min(100, int(src.get("priority", 60)))),
        "target_agent": target_agent,
        "depends_on": [str(d).strip() for d in (src.get("depends_on") or []) if str(d).strip()],
        "sandbox_mode": sandbox_mode,
        "objective": objective,
        "verification": verification,
    }
    for opt in ("routing_rationale", "base_commit", "context_pack", "execution_limits", "review_of"):
        if opt in src and src[opt] is not None:
            normalized[opt] = src[opt]
    if src.get("reasoning_effort"):
        normalized["reasoning_effort"] = str(src["reasoning_effort"]).strip().lower()
    if permission_level:  # an unknown name is refused by the schema, not run at the default
        normalized["permission_level"] = permission_level
    if src.get("explore") is True or str(src.get("explore")).strip().lower() == "true":
        normalized["explore"] = True
    if src.get("base_from_task"):
        normalized["base_from_task"] = str(src["base_from_task"]).strip()
    if "scope" in src:
        normalized["scope"] = src["scope"]
    return {k: v for k, v in normalized.items() if k in ALLOWED_TASKSPEC_KEYS}



class _BrokerHTTPError(ToolError, RuntimeError):
    """Expose the rejection to MCP callers while preserving the direct client's exception type."""

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(f"Broker {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


PROBE_HEADER = "X-MA-Brain-Probe"


class BrokerBrainClient:
    """Adapter speaking either directly to in-process BrokerScheduler or via HTTP RPC."""

    def __init__(
        self,
        *,
        broker_url: str = "http://127.0.0.1:8443",
        scheduler: BrokerScheduler | None = None,
        token: str | None = None,
    ) -> None:
        self.broker_url = broker_url.rstrip("/")
        self.scheduler = scheduler
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        if os.environ.get("MA_BRAIN_PROBE") == "1":
            # Started by the Worker's activation handshake: authenticate, but don't count as the Brain being here.
            self.headers[PROBE_HEADER] = "1"

    async def call(self, method: str, path: str, *, params: dict[str, Any] | None = None, json_body: Any = None) -> Any:
        if self.scheduler is not None:
            return await self._dispatch_in_process(method, path, params=params, json_body=json_body)
        timeout = httpx.Timeout(
            310.0, read=BRAIN_AWAIT_MAX_SEC + BRAIN_AWAIT_MAX_COALESCE_SEC + 10
            if path == "/api/v1/brain/events/await" else 310.0,
        )
        async with httpx.AsyncClient(
            base_url=self.broker_url, timeout=timeout, trust_env=False, verify=broker_tls(), headers=self.headers
        ) as client:
            resp = await client.request(method, path, params=params, json=json_body)
            if resp.status_code >= 400:
                detail = resp.text
                try:
                    err_body = resp.json()
                except ValueError:
                    pass
                else:
                    if isinstance(err_body, dict):
                        detail = err_body.get("detail", err_body.get("error", detail))
                raise _BrokerHTTPError(resp.status_code, detail)
            return resp.json()

    async def reply_to_operator(
        self, project_id: str, text: str, in_reply_to: str | None = None, run_id: str | None = None,
        notify_only: bool = False, propose_run: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self.call(
            "POST", "/api/v1/brain/messages",
            json_body={
                "project_id": project_id, "text": text, "in_reply_to": in_reply_to, "run_id": run_id,
                "notify_only": notify_only, **({"propose_run": propose_run} if propose_run is not None else {}),
            },
        )

    async def retry_task(
        self,
        *,
        project_id: str,
        task_id: str,
        next_target_agent: str | None = None,
        note: str = "",
        resume_from_attempt: int | None = None,
        feedback: str | None = None,
        fresh: bool = False,
        spec_patch: dict[str, Any] | None = None,
        from_base: bool = False,
        permission_level: str | None = None,
    ) -> dict[str, Any]:
        try:
            return await self.call(
                "POST",
                f"/api/v1/brain/tasks/{task_id}/retry",
                json_body={
                    "project_id": project_id,
                    "next_target_agent": next_target_agent,
                    "note": note,
                    "resume_from_attempt": resume_from_attempt,
                    "feedback": feedback,
                    "fresh": fresh,
                    "from_base": from_base,
                    "spec_patch": spec_patch,
                    "permission_level": permission_level,
                },
            )
        except _BrokerHTTPError as exc:
            if exc.status_code in (400, 409):
                return {"error": exc.detail}
            raise

    async def _dispatch_in_process(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        assert self.scheduler is not None
        s = self.scheduler
        params = params or {}
        body = json_body or {}

        parts = [p for p in path.split("/") if p]

        if path == "/api/v1/brain/projects" and method == "GET":
            return {"projects": s.list_projects()}
        if path == "/api/v1/brain/instructions":
            brain = self._resolve_in_process_brain(s)
            return s.read_brain_instructions(brain["brain_id"] if brain else None)
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "projects"] and parts[5] == "snapshot":
            return s.get_project_snapshot(parts[4], run_id=params.get("run_id"))
        if len(parts) in (6, 8) and parts[:4] == ["api", "v1", "brain", "projects"] and parts[5] == "notes":
            brain = self._resolve_in_process_brain(s, parts[4])
            if brain is None:
                raise _BrokerHTTPError(403, "A Brain token is required to record or delete a note")
            try:
                if len(parts) == 8 and parts[7] == "forget":
                    return s.brain_forget(brain["brain_id"], parts[4], parts[6])
                return s.brain_remember(
                    brain["brain_id"], parts[4], body["text"],
                    applies_everywhere=bool(body.get("applies_everywhere", False)), replaces=body.get("replaces"),
                )
            except PolicyViolationError as exc:
                raise _BrokerHTTPError(403, str(exc)) from exc
            except StateConflictError as exc:
                raise _BrokerHTTPError(409, str(exc)) from exc
            except ValueError as exc:
                raise _BrokerHTTPError(400, str(exc)) from exc
        if path == "/api/v1/brain/capacity":
            brain = self._resolve_in_process_brain(s)
            return await s.get_capacity(
                brain["brain_id"] if brain else None, refresh_quota=bool(params.get("refresh_quota")),
            )
        if path == "/api/v1/brain/workers":
            note = None
            if params.get("refresh_quota"):
                brain = self._resolve_in_process_brain(s)
                note = await s.refresh_brain_quota(brain["brain_id"] if brain else None)
            workers = s.list_workers_for_brain(include_offline=bool(params.get("include_offline", False)))
            return {"workers": workers, **({"note": note} if note else {})}
        if path == "/api/v1/brain/runs" and method == "POST":
            return s.create_or_update_run(
                project_id=body["project_id"],
                title=body.get("title", "Automated Run"),
                goal=body["goal"],
                base_branch=body.get("base_branch"),
                auto_merge_low_risk=bool(body.get("auto_merge_low_risk", False)),
                run_id=body.get("run_id"),
                autonomy=body.get("autonomy"),
            )
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "runs"] and parts[5] == "dag":
            return s.submit_task_dag(project_id=body["project_id"], run_id=parts[4], tasks=body["tasks"])
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "tasks"] and parts[5] == "cancel":
            return s.cancel_task(project_id=body["project_id"], task_id=parts[4], reason=body.get("reason", ""))
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "tasks"] and parts[5] == "report":
            return s.get_task_report(project_id=params["project_id"], task_id=parts[4], attempt_no=params.get("attempt_no"))
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "tasks"] and parts[5] == "accept":
            brain = self._resolve_in_process_brain(s, body["project_id"])
            return s.accept_and_merge_task(
                project_id=body["project_id"],
                task_id=parts[4],
                brain_id=brain["brain_id"] if brain else None,
                attempt_no=body.get("attempt_no"),
                review_summary=body.get("review_summary", ""),
                merge_strategy=body.get("merge_strategy"),
                scope_override_reason=body.get("scope_override_reason"),
            )
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "tasks"] and parts[5] == "reject":
            return s.reject_and_requeue_task(
                project_id=body["project_id"],
                task_id=parts[4],
                review_feedback=body["review_feedback"],
                next_target_agent=body.get("next_target_agent"),
                fresh=body.get("fresh", False),
            )
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "tasks"] and parts[5] == "retry":
            try:
                return s.retry_failed_task(
                    project_id=body["project_id"],
                    task_id=parts[4],
                    next_target_agent=body.get("next_target_agent"),
                    note=body.get("note", ""),
                    resume_from_attempt=body.get("resume_from_attempt"),
                    feedback=body.get("feedback"),
                    fresh=body.get("fresh", False),
                    from_base=body.get("from_base", False),
                    spec_patch=body.get("spec_patch"),
                    permission_level=body.get("permission_level"),
                )
            except ValueError as exc:
                return {"error": str(exc)}
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "tasks"] and parts[5] == "continue":
            return s.continue_task_session(
                project_id=body["project_id"],
                task_id=parts[4],
                message=str(body.get("message") or ""),
                next_target_agent=body.get("next_target_agent"),
            )
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "runs"] and parts[5] == "reports":
            brain = self._resolve_in_process_brain(s, body["project_id"])
            if brain is None:
                raise _BrokerHTTPError(403, "A Brain token is required to write a report")
            return s.write_milestone_report(run_id=parts[4], brain_id=brain["brain_id"], **body)
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "runs"] and parts[5] == "finish":
            brain = self._resolve_in_process_brain(s, body["project_id"])
            return s.finish_run(
                project_id=body["project_id"], run_id=parts[4], reason=str(body.get("reason") or ""),
                brain_id=brain["brain_id"] if brain else None,
            )
        if len(parts) == 6 and parts[:4] == ["api", "v1", "brain", "runs"] and parts[5] == "circuit-trip":
            return s.trip_circuit_breaker(project_id=body["project_id"], run_id=parts[4], reason=body["reason"])
        if path in ("/api/v1/brain/events/await", "/api/v1/brain/messages") and method == "POST":
            brain = self._resolve_in_process_brain(s, body["project_id"])
            if path == "/api/v1/brain/messages":
                if brain is None:
                    raise _BrokerHTTPError(403, "A Brain token is required to reply")
                try:
                    return s.reply_from_brain(
                        brain["brain_id"], body["project_id"], body["text"],
                        in_reply_to=body.get("in_reply_to"), run_id=body.get("run_id"),
                        notify_only=bool(body.get("notify_only", False)), propose_run=body.get("propose_run"),
                    )
                except StateConflictError as exc:
                    raise _BrokerHTTPError(409, str(exc)) from exc
                except ValueError as exc:
                    raise _BrokerHTTPError(400, str(exc)) from exc
            # No waiting in-process: same filtering and cursor semantics as the Broker's long-wait.
            evts, cursor = s.scan_events(
                project_id=body["project_id"],
                after_seq=int(body.get("after_event_seq", 0)),
                event_types=body.get("event_types"),
                brain_id=brain["brain_id"] if brain else None,
            )
            return {"events": evts, "last_event_seq": cursor, "timed_out": not evts}

        raise ValueError(f"Unsupported in-process path: {method} {path}")

    def _resolve_in_process_brain(
        self, scheduler: BrokerScheduler, project_id: str | None = None,
    ) -> dict[str, Any] | None:
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        brain = scheduler.resolve_brain_token(token) if token else None
        if brain is None and token and scheduler.is_revoked_brain_token(token):
            raise _BrokerHTTPError(401, "Brain token has been revoked")
        if project_id is not None and brain is not None and project_id not in scheduler.storage.loads(brain["project_ids_json"]):
            raise _BrokerHTTPError(403, "Brain does not have access to this project")
        return brain


def create_mcp_server(client: BrokerBrainClient) -> MCPServer:
    """Create and register the Broker tools on an MCPServer (mcp 2.x)."""
    mcp = MCPServer(
        name="ma-broker",
        instructions=(
            "BrainSwat Broker tools for a Brain: the planner that dispatches tasks to executors and reviews their work. "
            "When the operator has you act as the Brain in this session, call get_brain_instructions once before any "
            "other tool and work as its result says; a managed turn's prompt says when that call is needed. In any "
            "other session these tools give you no role: use them only when the operator asks."
        ),
    )

    @mcp.tool(description=(
        "Your instructions as the Brain: your duties and the canvas topology (teammates, projects, access rules). "
        "An interactive session calls it once before any other tool; call it again when they are no longer in your "
        "context."
    ))
    async def get_brain_instructions() -> dict[str, Any]:
        return await client.call("GET", "/api/v1/brain/instructions")

    @mcp.tool(description="List all registered projects and their active run / circuit breaker states.")
    async def list_projects(status: str | None = None) -> dict[str, Any]:
        res = await client.call("GET", "/api/v1/brain/projects")
        projects = res.get("projects", [])
        if status:
            projects = [p for p in projects if p.get("config", {}).get("status", "ACTIVE") == status]
        return {"projects": projects}

    @mcp.tool(description=(
        "Get a compact <=4KB snapshot of project state, active run, DAG summary, "
        "runs awaiting planning, and tasks awaiting review, plus the notes in `memory`."
    ))
    async def get_project_snapshot(project_id: str, run_id: str | None = None, compact: bool = True) -> dict[str, Any]:
        params = {"run_id": run_id} if run_id else None
        snap = await client.call("GET", f"/api/v1/brain/projects/{project_id}/snapshot", params=params)
        return build_compact_snapshot(snap) if compact else snap

    @mcp.tool(
        description=(
            "List worker nodes (`host_os`, `shell`) and executors (Codex/AGY/...) with capabilities, health and load "
            "for routing. `verbose` adds registration and tool-discovery details."
        )
    )
    async def list_workers(
        include_offline: bool = False,
        verbose: bool = False,
        refresh_quota: RefreshQuota = False,
    ) -> dict[str, Any]:
        params = {"include_offline": include_offline}
        if refresh_quota:
            params["refresh_quota"] = True
        resp = await client.call("GET", "/api/v1/brain/workers", params=params)
        return resp if verbose else compact_workers(resp)

    @mcp.tool(description=(
        "Check agent availability, remaining quota by window and reset times once before planning a batch. "
        "`verbose` returns raw account probes."
    ))
    async def get_capacity(refresh_quota: RefreshQuota = False, verbose: bool = False) -> dict[str, Any]:
        resp = await client.call("GET", "/api/v1/brain/capacity", params={"refresh_quota": refresh_quota})
        return resp if verbose else compact_capacity(resp)

    @mcp.tool(description=(
        "Create a run for a project, or update the title and goal of one you own (pass its `run_id`). `autonomy` sets "
        "a new run's level (`suggest`, `semi` or `full`; `semi` when omitted); only the operator may change an "
        "existing run's level. `auto_merge_low_risk=true` lets the Broker accept small, in-scope changes whose checks "
        "passed without waiting for your review; pass it again when you update such a run."
    ))
    async def create_or_update_run(
        project_id: str,
        goal: str,
        title: str = "Automated Run",
        base_branch: str | None = None,
        auto_merge_low_risk: bool = False,
        run_id: str | None = None,
        autonomy: Literal["suggest", "semi", "full"] | None = None,
    ) -> dict[str, Any]:
        return await client.call(
            "POST",
            "/api/v1/brain/runs",
            json_body={
                "project_id": project_id,
                "title": title,
                "goal": goal,
                "base_branch": base_branch,
                "auto_merge_low_risk": auto_merge_low_risk,
                "run_id": run_id,
                "autonomy": autonomy,
            },
        )

    @mcp.tool(
        description=(
            "Submit a DAG of tasks to agents. Each task only needs `target_agent`, "
            "`title`, and `objective` (or `summary`). " + _DISPATCH_TASK_SPEC_GUIDANCE
        )
    )
    async def submit_task_dag(project_id: str, run_id: str, tasks: list[dict[str, Any]]) -> dict[str, Any]:
        try:
            norm_tasks = [normalize_task_spec(t, project_id=project_id, run_id=run_id) for t in (tasks or [])]
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        try:
            return await client.call(
                "POST",
                f"/api/v1/brain/runs/{run_id}/dag",
                json_body={"project_id": project_id, "tasks": norm_tasks},
            )
        except ToolError:
            raise
        except Exception as exc:
            return {"ok": False, "error": str(exc), "normalized_tasks": norm_tasks}

    @mcp.tool(
        description=(
            "Dispatch a single task to an agent (e.g., delegate to a teammate). "
            "Pass `task_spec` with `target_agent`, `title`, "
            "and `objective.summary` (or `summary`). " + _DISPATCH_TASK_SPEC_GUIDANCE
        )
    )
    async def dispatch_single_task(project_id: str, run_id: str, task_spec: dict[str, Any]) -> dict[str, Any]:
        try:
            norm = normalize_task_spec(task_spec, project_id=project_id, run_id=run_id)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        try:
            return await client.call(
                "POST",
                f"/api/v1/brain/runs/{run_id}/dag",
                json_body={"project_id": project_id, "tasks": [norm]},
            )
        except ToolError:
            raise
        except Exception as exc:
            return {"ok": False, "error": str(exc), "normalized_task": norm}

    @mcp.tool(description="Cancel an active or queued task and signal local Worker to terminate its process tree.")
    async def cancel_task(project_id: str, task_id: str, reason: str = "Cancelled by orchestrator") -> dict[str, Any]:
        try:
            return await client.call(
                "POST",
                f"/api/v1/brain/tasks/{task_id}/cancel",
                json_body={"project_id": project_id, "reason": reason},
            )
        except StateConflictError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        description=(
            "Long-wait until something needs a decision: a task submitted for review (with a report digest), "
            "failed or hit a merge conflict, a lease expired, the circuit opened, the run completed, "
            "or the operator sent you a message. Pass the returned `last_event_seq` as `after_event_seq` next time. "
            'A managed turn uses timeout_sec=0. An interactive wait can last up to an hour. If Claude Code '
            'moves the tool to the background, end the turn and let its result arrive before waiting again. '
            'event_types=["*"] includes bookkeeping; `verbose` returns full event envelopes.'
        )
    )
    async def await_events(
        project_id: str,
        after_event_seq: int = 0,
        timeout_sec: int = 120,
        coalesce_ms: int = 2000,
        event_types: list[str] | None = None,
        verbose: bool = False,
    ) -> dict[str, Any]:
        resp = await client.call(
            "POST",
            "/api/v1/brain/events/await",
            json_body={
                "project_id": project_id,
                "after_event_seq": after_event_seq,
                "timeout_sec": timeout_sec,
                "coalesce_ms": coalesce_ms,
                "event_types": event_types,
            },
        )
        return resp if verbose else compact_events_response(resp)

    @mcp.tool(
        description=(
            "Read a task attempt's report: status, verification exit codes with output tails, hygiene, diff overview. "
            "The digest in await_events is usually enough; use this to dig deeper. `verbose` returns the raw TaskReport."
        )
    )
    async def get_task_report(
        project_id: str, task_id: str, attempt_no: int | None = None, verbose: bool = False
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"project_id": project_id}
        if attempt_no is not None:
            params["attempt_no"] = attempt_no
        report = await client.call("GET", f"/api/v1/brain/tasks/{task_id}/report", params=params)
        return report if verbose else compact_report(report)

    @mcp.tool(description=(
        "Accept a reviewed task and merge its branch into agent/integration (returns conflicts if any); an "
        "explore task is recorded as an accepted exploration instead and nothing merges. "
        "If acceptance returns NEEDS_DECISION for out-of-scope changes, provide scope_override_reason to approve them."
    ))
    async def accept_and_merge_task(
        project_id: str,
        task_id: str,
        attempt_no: int | None = None,
        review_summary: str = "",
        merge_strategy: str | None = None,
        scope_override_reason: str | None = None,
    ) -> dict[str, Any]:
        return await client.call(
            "POST",
            f"/api/v1/brain/tasks/{task_id}/accept",
            json_body={
                "project_id": project_id,
                "attempt_no": attempt_no,
                "review_summary": review_summary,
                "merge_strategy": merge_strategy,
                "scope_override_reason": scope_override_reason,
            },
        )

    @mcp.tool(description=(
        "Reject a task and send it back for rework: `review_feedback` goes to the executor. Optionally reassign via "
        "`next_target_agent`. `fresh=true` redoes it from the task's base in a new executor session instead of "
        "continuing the rejected attempt's branch and session. The result's `start` says where the rework begins."
    ))
    async def reject_and_requeue_task(
        project_id: str,
        task_id: str,
        review_feedback: str,
        next_target_agent: str | None = None,
        fresh: bool = False,
    ) -> dict[str, Any]:
        return await client.call(
            "POST",
            f"/api/v1/brain/tasks/{task_id}/reject",
            json_body={
                "project_id": project_id,
                "review_feedback": review_feedback,
                "next_target_agent": next_target_agent,
                "fresh": fresh,
            },
        )

    @mcp.tool(description=(
        "Re-queue a failed, cancelled, or merge-conflicted task with an additional attempt. "
        "Optionally reassign via `next_target_agent`; `feedback` goes to the executor. By default the attempt "
        "continues the last one's pushed code and session. `fresh=true` starts a new executor session and keeps "
        "that code; `from_base=true` drops it too and redoes the task from its base (the old branch "
        "stays). `resume_from_attempt` continues from that attempt, which must have been claimed or have "
        "reported. The result's `start` says where the attempt begins. `permission_level` changes what the task may "
        "do from here on. A queued task nobody has claimed is revised in place instead (`next_target_agent`, "
        "`spec_patch`, `permission_level` or `feedback` only)."
    ))
    async def retry_task(
        project_id: str,
        task_id: str,
        next_target_agent: str | None = None,
        note: str = "",
        resume_from_attempt: int | None = None,
        feedback: str | None = None,
        fresh: bool = False,
        spec_patch: dict[str, Any] | None = None,
        from_base: bool = False,
        permission_level: str | None = None,
    ) -> dict[str, Any]:
        return await client.retry_task(
            project_id=project_id,
            task_id=task_id,
            next_target_agent=next_target_agent,
            note=note,
            resume_from_attempt=resume_from_attempt,
            feedback=feedback,
            fresh=fresh,
            spec_patch=spec_patch,
            from_base=from_base,
            permission_level=permission_level,
        )

    @mcp.tool(description=(
        "Write to the operator: an answer, a question, a risk or a changed plan. They see the state of every task "
        "without it. Use `in_reply_to` to reference their message ID, and `notify_only` when you need no answer. In a "
        "conversation without a running batch, set `propose_run` (`goal`, optional `title`) to begin what they asked "
        "for: the run starts at once when this answers their message in a managed turn; otherwise the operator starts it."
    ))
    async def reply_to_operator(
        project_id: str, text: str, in_reply_to: str | None = None, run_id: str | None = None,
        notify_only: bool = False, propose_run: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await client.reply_to_operator(
            project_id, text, in_reply_to=in_reply_to, run_id=run_id, notify_only=notify_only,
            propose_run=propose_run,
        )

    @mcp.tool(description=(
        "Record a rule or a lesson of a project (one or two sentences) so that every later session reads it in the "
        "snapshot's `memory`. `replaces` is the id of a note to put this one in place of. `applies_everywhere` also "
        "asks the operator to make it one of their preferences for all projects."
    ))
    async def remember_note(
        project_id: str, text: str, applies_everywhere: bool = False, replaces: str | None = None,
    ) -> dict[str, Any]:
        return await client.call(
            "POST", f"/api/v1/brain/projects/{project_id}/notes",
            json_body={"text": text, "applies_everywhere": applies_everywhere, "replaces": replaces},
        )

    @mcp.tool(description="Delete a project note from the snapshot's `memory` that a Brain recorded and that no longer holds.")
    async def forget_note(project_id: str, note_id: str) -> dict[str, Any]:
        return await client.call("POST", f"/api/v1/brain/projects/{project_id}/notes/{note_id}/forget")

    @mcp.tool(description=(
        "Write a run's report: what was done, what is open. The operator reads it in the conversation; it is the run's "
        "one result message, so do not repeat it with `reply_to_operator`."
    ))
    async def write_milestone_report(
        project_id: str, run_id: str, title: str, summary_md: str,
    ) -> dict[str, Any]:
        return await client.call(
            "POST", f"/api/v1/brain/runs/{run_id}/reports",
            json_body={"project_id": project_id, "title": title, "summary_md": summary_md},
        )

    @mcp.tool(description=(
        "Finish a run whose closing check failed (`run.verification_failed`) when the failure is unrelated to the "
        "run's changes. Give the reason; to fix the failure instead, submit fix tasks to the same run."
    ))
    async def finish_run(project_id: str, run_id: str, reason: str) -> dict[str, Any]:
        return await client.call(
            "POST",
            f"/api/v1/brain/runs/{run_id}/finish",
            json_body={"project_id": project_id, "reason": reason},
        )

    @mcp.tool(description="Manually open the circuit breaker to freeze dispatch and alert human operators.")
    async def trip_circuit_breaker(project_id: str, run_id: str, reason: str) -> dict[str, Any]:
        return await client.call(
            "POST",
            f"/api/v1/brain/runs/{run_id}/circuit-trip",
            json_body={"project_id": project_id, "reason": reason},
        )

    return mcp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Local MCP Server for Claude Code Mode A")
    parser.add_argument("--broker-url", default="http://127.0.0.1:8443")
    parser.add_argument("--transport", default="stdio", choices=["stdio", "streamable-http", "sse"])
    parser.add_argument(
        "--brain-token-ref",
        help="Scoped Brain token reference (env:VAR | file:PATH). Takes precedence over --broker-token-ref.",
    )
    parser.add_argument(
        "--broker-token-ref",
        default="env:MA_DASHBOARD_TOKEN",
        help=(
            "Operator token reference (env:VAR | file:PATH), required when the Broker runs outside local mode. "
            "`ma serve` keeps a generated one at file:<data-dir>/secrets/dashboard_token"
        ),
    )
    args = parser.parse_args(argv)

    if args.brain_token_ref is not None:
        if not args.brain_token_ref.startswith(("env:", "file:")):
            parser.error("--brain-token-ref requires an env: or file: secret reference")
        try:
            token = resolve_secret_ref(args.brain_token_ref)
        except SecretResolutionError as exc:
            parser.error(str(exc))
        if not token:
            parser.error("--brain-token-ref resolved to an empty token")
    else:
        token = resolve_secret_ref(args.broker_token_ref, default="") or None
    client = BrokerBrainClient(broker_url=args.broker_url, token=token)
    mcp = create_mcp_server(client)
    mcp.run(transport=args.transport)
    return 0


if __name__ == "__main__":
    sys.exit(main())
