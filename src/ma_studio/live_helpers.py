"""Shared Studio helpers for the unified server."""

from __future__ import annotations

from typing import Any

from ma_studio.agent_prompts import default_agent_prompts
from ma_studio.compiler import _find_canvas, compile_canvas_prompts
from ma_studio.models import StudioStore, canvases_by_project, resolve_project_canvases
from ma_studio.policy_compiler import canvas_project_cards
from ma_studio.sync_engine import compile_brain_instructions


def _attach_compiled_meta(
    state: dict[str, Any], broker_url: str | None = None, *, brain_repo_hint: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Attach computed prompt hashes, staleness flags, and live broker metadata.

    A Brain's hash is that of its whole instruction file (all its canvases, F61), so the "instructions need
    updating" hint follows an edit on any of them, whichever canvas is shown.
    """
    active_canvas_id = state.get("active_canvas_id")
    compiled_by_agent: dict[str, dict[str, Any]] = {}
    try:
        for item in compile_canvas_prompts(state, active_canvas_id, brain_repo_hint=brain_repo_hint):
            brain_file = compile_brain_instructions(state, item.agent_id, brain_repo_hint=brain_repo_hint)
            compiled_by_agent[item.agent_id] = {
                "prompt_hash": brain_file.prompt_hash if brain_file else item.prompt_hash,
                "direct_count": len(item.direct_neighbor_ids),
                "indirect_count": len(item.indirect_neighbor_ids),
            }
    except (ValueError, KeyError, TypeError, AttributeError):
        compiled_by_agent = {}
    governing = resolve_project_canvases(state)
    state["_computed"] = {
        "active_canvas_compiled": compiled_by_agent,
        # F61: each placed project's canvases and the one that governs it (None: the operator must choose).
        "project_canvases": {
            project_id: {"canvas_ids": canvas_ids, "governing_canvas_id": governing.get(project_id)}
            for project_id, canvas_ids in canvases_by_project(state).items()
        },
        "broker_url": broker_url,
        "default_agent_prompts": default_agent_prompts(),
    }
    return state


def _flatten_worker_executors(worker_nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten Broker worker_nodes registrations into per-executor records with node_id metadata."""
    flat: list[dict[str, Any]] = []
    for node in worker_nodes or []:
        executors = node.get("executors")
        if isinstance(executors, list):
            for ex in executors:
                flat.append(
                    {
                        **ex,
                        "node_id": node.get("node_id"),
                        "node_status": node.get("node_status", "ONLINE"),
                        "last_seen_at": node.get("last_seen_at"),
                    }
                )
        elif node.get("agent_id"):
            flat.append(node)
    return flat


def _resolve_live_project_id(
    store: StudioStore,
    *,
    canvas_id: str | None = None,
    explicit_project_id: str | None = None,
) -> str:
    if explicit_project_id:
        return str(explicit_project_id)
    try:
        state = store.get_state()
        canvas = _find_canvas(state, canvas_id)
        return next(
            (card["project_id"] for card in canvas_project_cards(state, canvas) if card.get("project_id")),
            canvas["id"],
        )
    except ValueError:
        return "multi-agent"
