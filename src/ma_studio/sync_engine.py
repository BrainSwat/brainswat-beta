"""Where each Agent receives its compiled canvas topology (U5). Saving the canvas is all an operator does.

An executor gets its block with every task: the Worker writes it into the instruction file its CLI reads (AGENTS.md,
GEMINI.md, CLAUDE.local.md) in the task's worktree, or into the task prompt when that file is checked into the
project. A Brain gets its instructions with its session: the Broker stores what is compiled here at every canvas
publish and hands it to the Brain's sessions (`ma_broker/scheduling/brain_turns.py`). Nothing is written into the
directory a Brain works in, where every other session of the same CLI would read it too.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from ma_studio.compiler import _default_in_english, compile_agent_prompt, compile_canvas_prompts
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
class BrainInstructions:
    """A Brain's instructions: its block on each canvas where it is a Brain (F61)."""

    agent_id: str
    canvas_ids: list[str]
    markdown: str
    prompt_hash: str


def compile_brain_instructions(
    state: dict[str, Any], agent_id: str, *, brain_repo_hint: dict[str, str] | None = None,
) -> BrainInstructions | None:
    """The Brain's block on every canvas where it is a Brain, in canvas order; None when it is a Brain nowhere.

    An executor gets the block of the task's project with each task, but a Brain reads one text for all its
    canvases, so the text must not depend on which canvas Studio shows. With one canvas it is exactly that canvas's
    block (same text, same hash). A canvas that fails to compile fails the whole text rather than leaving its
    section out. The text follows the governing canvases (the state's `project_canvas`), so it changes when a
    project's governing canvas is switched.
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
        # The role text and the duties do not depend on the canvas: the first section carries them, the others
        # point to it. Repeated, they were close to half of a two-canvas Brain's text.
        block = compile_agent_prompt(
            section_state, agent_id, canvas["id"], brain_repo_hint=brain_repo_hint,
            duties_in=str(_default_in_english(canvases[0]["name"])) if sections else None, as_brain=True,
        )
        sections.append(note + block.markdown)
    markdown = "\n".join(sections)
    if len(sections) > 1:
        markdown = (
            f"> You are a Brain on {len(sections)} canvases, one section each below. A section's projects, teammates "
            "and access rules apply only to the work of that canvas's projects; section numbers restart in each.\n\n"
            + markdown
        )
    return BrainInstructions(
        agent_id=agent_id,
        canvas_ids=[canvas["id"] for canvas in canvases],
        markdown=markdown,
        prompt_hash=hashlib.sha256(markdown.encode("utf-8")).hexdigest()[:12],
    )


def _delivery(agent: dict[str, Any], brain: bool) -> dict[str, Any]:
    if brain:
        return {"kind": "brain_session", "filename": None, "label": tr("sync.brain_session")}
    filename = instruction_file_for_cli((agent.get("provider") or {}).get("type"))
    return {
        "kind": "task_worktree",
        "filename": filename,
        "label": tr("sync.exec_file", filename=filename) if filename else tr("sync.exec_prompt"),
    }


def recorded_old_file(agent: dict[str, Any]) -> dict[str, Any]:
    """Where a version before session delivery wrote this Agent's block, as Studio recorded it then; empty when no
    usable record is stored (versions before that recorded only a time)."""
    sync_state = agent.get("sync_state")
    last_sent = sync_state.get("last_sent") if isinstance(sync_state, dict) else None
    return last_sent if isinstance(last_sent, dict) and last_sent.get("path") else {}


def preview_canvas_sync(
    state: dict[str, Any], canvas_id: str | None = None, agent_ids: list[str] | None = None,
    *, brain_repo_hint: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Each Agent's compiled block and how it reaches the Agent. `old_file`: the instruction file a version before
    session delivery wrote for the Agent, as recorded then (`sync_state.last_sent`), until the operator removes it."""
    agent_map = {a["id"]: a for a in state.get("inventory", {}).get("agents", [])}
    canvas = next((c for c in state.get("canvases", []) if c.get("id") == (canvas_id or state.get("active_canvas_id"))), None)
    previews: list[dict[str, Any]] = []
    for item in compile_canvas_prompts(state, canvas_id, agent_ids, brain_repo_hint=brain_repo_hint):
        agent = agent_map[item.agent_id]
        brain = is_brain_agent(agent, canvas, set(agent_map))
        # A Brain's row shows all its instructions, which also cover its other canvases.
        brain_file = compile_brain_instructions(state, item.agent_id, brain_repo_hint=brain_repo_hint) if brain else None
        prompt_hash = brain_file.prompt_hash if brain_file else item.prompt_hash
        last_sent = recorded_old_file(agent)
        previews.append({
            "agent_id": item.agent_id,
            "agent_name": item.agent_name,
            "canvas_id": item.canvas_id,
            "role": "brain" if brain else "executor",
            "delivery": _delivery(agent, brain),
            "prompt_hash": prompt_hash,
            "file_canvas_ids": brain_file.canvas_ids if brain_file else [item.canvas_id],
            "old_file": {
                "path": last_sent["path"], "node_id": last_sent.get("node_id"),
                "cleanup": agent["sync_state"].get("cleanup"),
            } if last_sent else None,
            "direct_neighbor_ids": item.direct_neighbor_ids,
            "indirect_neighbor_ids": item.indirect_neighbor_ids,
            "compiled_markdown": brain_file.markdown if brain_file else item.markdown,
        })
    return previews
