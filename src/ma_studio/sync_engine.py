"""Where each Agent receives its compiled canvas topology, and the Brain deliveries Studio can start (U5).

Executors need nothing from Studio: saving the canvas publishes the topology policy, and the Worker writes each
Agent's block into the instruction file its CLI reads (AGENTS.md, GEMINI.md, CLAUDE.local.md) in the task's
worktree, or into the task prompt when that file is checked into the project. A Brain works in its own directory,
so Studio asks the Brain's node to write the block there (`write_instructions` diagnostic).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from ma_studio.compiler import _find_canvas, compile_agent_prompt, compile_canvas_prompts
from ma_studio.models import resolve_project_canvases

from ma_core.instruction_files import instruction_file_for_cli
from ma_core.messages import tr


def is_brain_agent(agent: dict[str, Any], canvas: dict[str, Any] | None, agent_ids: set[str]) -> bool:
    """Same rule as the Studio client (`getCanvasAgentRoleInfo`): explicit role, else a Claude agent or one that
    can hand work to another agent card (delegate/peer/review-only out, or such a bidirectional edge in)."""
    role = agent.get("role") or "auto"
    if role in ("brain", "worker"):
        return role == "brain"
    if (agent.get("provider") or {}).get("type") == "claude_code":
        return True
    aid = agent["id"]
    for edge in (canvas or {}).get("edges", []):
        if edge.get("permission") not in ("delegate", "peer", "review-only"):
            continue
        if edge.get("source") == aid and edge.get("target") in agent_ids and edge.get("target") != aid:
            return True
        if (
            edge.get("target") == aid and edge.get("direction") == "bidirectional"
            and edge.get("source") in agent_ids and edge.get("source") != aid
        ):
            return True
    return False


@dataclass(frozen=True)
class BrainFile:
    """What a Brain's instruction file holds: its block on each canvas where it is a Brain (F61)."""

    agent_id: str
    canvas_ids: list[str]
    markdown: str
    prompt_hash: str


def compile_brain_file(
    state: dict[str, Any], agent_id: str, *, brain_repo_hint: dict[str, str] | None = None,
) -> BrainFile | None:
    """The Brain's block on every canvas where it is a Brain, in canvas order; None when it is a Brain nowhere.

    An executor gets the block of the task's project with each task, but a Brain reads one file for all its
    canvases, so the file must not depend on which canvas Studio shows. With one canvas the file is exactly that
    canvas's block (same text, same hash), so a Brain written before F61 stays current. A canvas that fails to
    compile fails the whole file rather than leaving its section out. The file follows the governing canvases (the
    state's `project_canvas`), so it changes when a project's governing canvas is switched.
    """
    agents = {a["id"]: a for a in state.get("inventory", {}).get("agents", [])}
    agent = agents.get(agent_id)
    if agent is None:
        return None
    canvases = [
        canvas for canvas in state.get("canvases", [])
        if any(card.get("kind") == "agent" and card.get("entity_id") == agent_id for card in canvas.get("cards", []))
        and is_brain_agent(agent, canvas, set(agents))
    ]
    if not canvases:
        return None
    governing = resolve_project_canvases(state)
    entity_projects = {p["id"]: p.get("project_id") for p in state.get("inventory", {}).get("projects", [])}
    sections = []
    for canvas in canvases:
        # F61: a project on this canvas that another canvas governs (or none does) is not this section's business.
        # Its card and edges are left out and one line says so; otherwise the Brain would believe it manages it here.
        ungoverned = {
            card["entity_id"]: entity_projects[card["entity_id"]] for card in canvas.get("cards", [])
            if card.get("kind") == "project" and entity_projects.get(card["entity_id"])
            and governing.get(entity_projects[card["entity_id"]]) != canvas["id"]
        }
        section_state, note = state, ""
        if ungoverned:
            section_state = {**state, "canvases": [{
                **canvas,
                "cards": [card for card in canvas.get("cards", []) if card["entity_id"] not in ungoverned],
                "edges": [
                    edge for edge in canvas.get("edges", [])
                    if edge["source"] not in ungoverned and edge["target"] not in ungoverned
                ],
            }]}
            listed = ", ".join(f"`{project_id}`" for project_id in sorted(set(ungoverned.values())))
            note = (
                f"> Canvas `{canvas['id']}` does not currently govern these of its projects: {listed}. They are left "
                "out of the section below: do not plan, dispatch or review their work with this canvas's teammates "
                "and rules.\n\n"
            )
        block = compile_agent_prompt(section_state, agent_id, canvas["id"], brain_repo_hint=brain_repo_hint)
        sections.append(note + block.markdown)
    markdown = "\n".join(sections)
    if len(sections) > 1:
        markdown = (
            f"> You are a Brain on {len(sections)} canvases, one section each below. A section's projects, teammates "
            "and access rules apply only to the work of that canvas's projects; section numbers restart in each.\n\n"
            + markdown
        )
    return BrainFile(
        agent_id=agent_id,
        canvas_ids=[canvas["id"] for canvas in canvases],
        markdown=markdown,
        prompt_hash=hashlib.sha256(markdown.encode("utf-8")).hexdigest()[:12],
    )


def _delivery(agent: dict[str, Any], brain: bool, brain_workdir: str | None) -> dict[str, Any]:
    filename = instruction_file_for_cli((agent.get("provider") or {}).get("type"))
    if not brain:
        return {
            "kind": "task_worktree",
            "filename": filename,
            "label": tr("sync.exec_file", filename=filename) if filename else tr("sync.exec_prompt"),
        }
    directory = brain_workdir if brain_workdir is not None else str(agent.get("brain_dir") or "").strip()
    problem = None
    if not filename:
        problem = tr("sync.no_file")
    elif not directory:
        problem = tr("sync.no_dir")
    return {
        "kind": "brain_directory",
        "filename": filename,
        "directory": directory or None,
        "label": f"{directory}/{filename}" if directory and filename else tr("sync.cannot_write"),
        "problem": problem,
    }


def preview_canvas_sync(
    state: dict[str, Any], canvas_id: str | None = None, agent_ids: list[str] | None = None,
    *, brain_repo_hint: dict[str, str] | None = None, brain_workdir: str | None = None,
) -> list[dict[str, Any]]:
    """Each Agent's compiled block, where it is delivered, and (for Brains) whether the last write is current."""
    agent_map = {a["id"]: a for a in state.get("inventory", {}).get("agents", [])}
    canvas = next((c for c in state.get("canvases", []) if c.get("id") == (canvas_id or state.get("active_canvas_id"))), None)
    previews: list[dict[str, Any]] = []
    for item in compile_canvas_prompts(state, canvas_id, agent_ids, brain_repo_hint=brain_repo_hint):
        agent = agent_map[item.agent_id]
        brain = is_brain_agent(agent, canvas, set(agent_map))
        # A Brain's row shows its whole file, which also covers its other canvases.
        brain_file = compile_brain_file(state, item.agent_id, brain_repo_hint=brain_repo_hint) if brain else None
        prompt_hash = brain_file.prompt_hash if brain_file else item.prompt_hash
        last_sent = (agent.get("sync_state") or {}).get("last_sent") if brain else None
        previews.append({
            "agent_id": item.agent_id,
            "agent_name": item.agent_name,
            "canvas_id": item.canvas_id,
            "role": "brain" if brain else "executor",
            "delivery": _delivery(agent, brain, brain_workdir),
            "prompt_hash": prompt_hash,
            "file_canvas_ids": brain_file.canvas_ids if brain_file else [item.canvas_id],
            "last_sent": last_sent,
            "has_changes": bool(brain and (not last_sent or last_sent.get("prompt_hash") != prompt_hash)),
            "direct_neighbor_ids": item.direct_neighbor_ids,
            "indirect_neighbor_ids": item.indirect_neighbor_ids,
            "compiled_markdown": brain_file.markdown if brain_file else item.markdown,
        })
    return previews


def plan_brain_deliveries(
    state: dict[str, Any], canvas_id: str | None = None, agent_ids: list[str] | None = None,
    *, brain_repo_hint: dict[str, str] | None = None, brain_workdir: str | None = None,
) -> list[dict[str, Any]]:
    """Plan Brain writes, optionally using the resolved managed working directory.

    Named agents are planned wherever they are placed (a managed Brain need not be on the canvas Studio shows);
    without names, the agents placed on the canvas. Each plan carries the Brain's whole file.
    """
    agents = {a["id"]: a for a in state.get("inventory", {}).get("agents", [])}
    if agent_ids is None:
        canvas = _find_canvas(state, canvas_id)
        agent_ids = [card["entity_id"] for card in canvas.get("cards", []) if card.get("kind") == "agent"]
    plans = []
    for agent_id in dict.fromkeys(agent_ids):
        brain_file = compile_brain_file(state, agent_id, brain_repo_hint=brain_repo_hint)
        if brain_file is None:
            continue
        agent = agents[agent_id]
        delivery = _delivery(agent, True, brain_workdir)
        plans.append({
            "agent_id": agent_id,
            "agent_name": agent["name"],
            "prompt_hash": brain_file.prompt_hash,
            "directory": delivery.get("directory"),
            "filename": delivery.get("filename"),
            "markdown": brain_file.markdown,
            "problem": delivery.get("problem"),
        })
    return plans
