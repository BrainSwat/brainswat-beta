"""What a phone gets of the answers that say more about the computer than it needs (F88): hosts, users, key files, folders,
sessions, settings and tools stay out. Fields are named one by one, so a new one stays out as well until somebody adds it."""

from __future__ import annotations

from typing import Any

from ma_core.phone_gate import offered

_WORKER = (
    "agent_id", "executor_type", "node_id", "node_status", "health", "health_detail", "model_hint", "default_model", "models_detail",
    "effort_levels", "current_load", "max_concurrency", "ceiling", "paused_at", "paused_reason",
)
_ACCOUNT = ("auth_mode", "windows", "observed_at", "checked_at", "balance", "error", "source")
_ENTITY = ("id", "kind", "name", "agent_id", "brain_id", "role", "project_id", "provider", "os", "env_type", "exclusive_only")
_TASK = (
    "task_id", "project_id", "run_id", "title", "task_type", "target_agent", "dispatcher", "status", "attempt_no", "max_retries",
    "needs_operator", "escalation_reasons", "merge_commit", "created_at", "updated_at", "archived_at", "spec", "waiting",
    "permission", "notes", "progress", "undo",
)
_ATTEMPT = (
    "attempt_no", "agent_id", "status", "started_at", "finished_at", "scope_outside", "verification_warnings", "permission",
    "model_choice",
)
_REPORT = (
    "status", "summary", "details", "needs_permission", "blockers", "model", "reasoning_effort", "metrics", "verification_results",
)
_TASK_EVENT = ("seq", "event_id", "occurred_at", "event_type", "summary", "attempt_no", "payload", "actor", "severity")
_EVENT = ("seq", "event_id", "event_type", "occurred_at", "project_id", "run_id", "task_id")
_BRAIN = (
    "brain_id", "name", "managed", "driver_state", "driver_detail", "allow_self_approve", "allow_effort_choice",
    "self_approve_after_review", "revoked_at", "project_ids", "lease_holder", "quota_resume_at", "files", "rests_since",
    "stood_down", "turn", "online", "stalled", "away",
)
_SOURCE = ("source_id", "folder", "kind", "branch", "delivery")


def _pick(row: dict[str, Any] | None, names: tuple[str, ...]) -> dict[str, Any]:
    return {name: row[name] for name in names if row and name in row}


def _worker(executor: dict[str, Any]) -> dict[str, Any]:
    account = executor.get("account")
    detail = {"health_detail": ""} if executor.get("health") == "READY" else {}  # where its program is
    return {**_pick(executor, _WORKER), **detail, **({"account": _pick(account, _ACCOUNT)} if isinstance(account, dict) else {})}


def _project(project: dict[str, Any]) -> dict[str, Any]:
    config = project.get("config") or {}
    return {**_pick(project, ("project_id", "name", "integration_commit", "archived_at", "circuit_state")), "config": {
        "git": _pick(config.get("git"), ("integration_branch", "protected_branches")),
        **_pick(config, ("default_verification_commands", "quota_policy")),
    }}


def state(_app: Any, answer: dict[str, Any]) -> dict[str, Any]:
    return {
        **_pick(answer, ("schema_version", "active_canvas_id", "project_canvas")),
        "inventory": {kind: [_pick(entity, _ENTITY) for entity in entities] for kind, entities in answer["inventory"].items()},
        "canvases": [{
            **_pick(canvas, ("id", "name")),
            "cards": [_pick(card, ("entity_id", "kind", "x", "y")) for card in canvas.get("cards") or []],
            "edges": [_pick(edge, ("id", "source", "target", "permission", "direction")) for edge in canvas.get("edges") or []],
        } for canvas in answer["canvases"]],
        "_computed": _pick(answer["_computed"], ("revision",)),
    }


def snapshot(_app: Any, answer: dict[str, Any]) -> dict[str, Any]:
    return {
        **_pick(answer, ("connected", "unified", "project_id", "project_registered", "canvas_revision", "winding_down")),
        "network_mode": "tailscale", "broker_url": "", "folder_dialog": False,
        "projects": [_project(project) for project in answer["projects"]],
        "project_index": [_project(project) for project in answer["project_index"]],
        "workers": [_worker(executor) for executor in answer["workers"]],
        "snapshot": answer["snapshot"] and _pick(answer["snapshot"], (
            "project_id", "name", "circuit_state", "consecutive_failures", "integration_branch", "integration_commit", "runs",
            "last_event_seq", "working_elsewhere", "max_total_attempts_per_run",
        )),
        "env_locks": {env_id: {side: [_pick(hold, ("task_id", "agent_id", "mode", "since")) for hold in held.get(side) or []]
                               for side in ("holders", "waiting")} for env_id, held in answer["env_locks"].items()},
    }


def nodes(_app: Any, answer: dict[str, Any]) -> dict[str, Any]:
    return {"nodes": [{
        **_pick(node, ("node_id", "node_status", "host_os", "is_embedded", "last_seen_at", "tailnet", "worker_version", "version_status")),
        "upgrade_available": False, "upgrade_unavailable_reason": None, "latest_upgrade": None,
        "executors": [_worker(executor) for executor in node["executors"]], "configured_executors": [], "discovered_tools": [],
    } for node in answer["nodes"]]}


def brains(_app: Any, answer: dict[str, Any]) -> dict[str, Any]:
    return {"brains": [_pick(brain, _BRAIN) for brain in answer["brains"]]}


def inbox(app: Any, answer: dict[str, Any]) -> dict[str, Any]:
    """Only the buttons a phone may press. `on_the_computer`: others were left out."""
    items = []
    for item in answer["items"]:
        if item["kind"] == "tailnet_request":  # it is answered where both computers' numbers can be compared
            continue
        actions = [action for action in item["actions"] if offered(app, action)]
        items.append({**item, "actions": actions, **({"on_the_computer": True} if len(actions) < len(item["actions"]) else {})})
    return {**answer, "items": items, "total": len(items)}


def task(_app: Any, answer: dict[str, Any]) -> dict[str, Any]:
    def attempt(row: dict[str, Any]) -> dict[str, Any]:
        report = row.get("report")
        return {**_pick(row, _ATTEMPT), "report": {
            **_pick(report, _REPORT), "git": _pick(report.get("git"), ("branch", "pushed", "changed_files")),
        } if report else None}

    return {
        "task": _pick(answer["task"], _TASK), "attempts": [attempt(row) for row in answer["attempts"]], "artifacts": [],
        "events": [_pick(_without_lease(event), _TASK_EVENT) for event in answer["events"]],
        # A prompt holds the whole team: hosts, users and folders of environments, and everybody's own prompt.
        "logs": [_pick(log, ("artifact_id", "attempt_no", "filename", "content", "truncated")) for log in answer["logs"]
                 if "prompt" not in log["filename"]],
    }


def _without_lease(event: dict[str, Any]) -> dict[str, Any]:
    """A lease is what the tools of a running task sign in with."""
    payload = event.get("payload")
    return {**event, "payload": {k: v for k, v in payload.items() if k != "lease_id"}} if isinstance(payload, dict) else event


def sources(_app: Any, answer: dict[str, Any]) -> dict[str, Any]:
    return {**answer, "sources": [
        {**_pick(source, _SOURCE), "path": None, "url": None, "node_id": None, "pull_request": None} for source in answer["sources"]]}


def event(_app: Any, answer: dict[str, Any]) -> dict[str, Any]:
    """What tells of the whole computer says only that something happened there: the page reads again."""
    return _pick(answer, _EVENT) if answer.get("project_id") in ("_global", "_system", None) else _without_lease(answer)


def diagnostic(_app: Any, answer: dict[str, Any]) -> dict[str, Any]:
    return {**_pick(answer, ("diag_id", "kind", "status")), "result": _pick(answer.get("result"), ("summary", "message", "error"))}
