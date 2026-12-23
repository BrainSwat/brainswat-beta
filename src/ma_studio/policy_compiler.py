"""Compiles Visual Topology Studio canvas edges into Broker EffectiveAccessPolicy (Topology-as-Access)."""

from __future__ import annotations

from typing import Any

from ma_studio.compiler import _find_canvas, compile_agent_prompt
from ma_studio.sync_engine import is_brain_agent


def canvas_project_cards(state: dict[str, Any], canvas: dict[str, Any]) -> list[dict[str, Any]]:
    """Return placed project cards in canvas order."""
    projects = {d["id"]: d for d in state.get("inventory", {}).get("projects", [])}
    return [
        projects[card["entity_id"]] for card in canvas.get("cards", [])
        if card.get("kind") == "project" and card["entity_id"] in projects
    ]


def compile_topology_policy(
    state: dict[str, Any], canvas_id: str | None = None, *, brain_repo_hint: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Preview the first project policy, or the canvas topology when there is no project."""
    canvas = _find_canvas(state, canvas_id)
    projects = _project_card_ids(state, canvas)
    project_id = next(iter(projects), canvas["id"])
    return _compile_policy(state, canvas, project_id, projects.get(project_id, set()), brain_repo_hint=brain_repo_hint)


def compile_project_policies(
    state: dict[str, Any], canvas_id: str | None = None, *, brain_repo_hint: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compile each project placed on a canvas, with shared agent and environment links."""
    canvas = _find_canvas(state, canvas_id)
    return {
        project_id: _compile_policy(state, canvas, project_id, card_ids, brain_repo_hint=brain_repo_hint)
        for project_id, card_ids in _project_card_ids(state, canvas).items()
    }


def _project_card_ids(state: dict[str, Any], canvas: dict[str, Any]) -> dict[str, set[str]]:
    projects: dict[str, set[str]] = {}
    for card in canvas_project_cards(state, canvas):
        project_id = card.get("project_id")
        if isinstance(project_id, str) and project_id:
            projects.setdefault(project_id, set()).add(card["id"])
    return projects


def _compile_policy(
    state: dict[str, Any], canvas: dict[str, Any], project_id: str, card_ids: set[str],
    *, brain_repo_hint: dict[str, str] | None,
) -> dict[str, Any]:
    inv = state.get("inventory", {})
    inv_map = {item["id"]: item for b in ("agents", "projects", "envs") for item in inv.get(b, [])}

    # Keep the policy's prompts scoped to its project too.
    other_project_entities = {d["id"] for d in inv.get("projects", [])} - card_ids
    canvas = {
        **canvas,
        "cards": [card for card in canvas.get("cards", []) if card.get("kind") != "project" or card["entity_id"] in card_ids],
        "edges": [
            edge for edge in canvas.get("edges", [])
            if edge["source"] not in other_project_entities and edge["target"] not in other_project_entities
        ],
    }
    prompt_state = {**state, "canvases": [canvas]}
    placed_agents = [card["entity_id"] for card in canvas.get("cards", []) if card.get("kind") == "agent"]
    placed_projects = [card["entity_id"] for card in canvas.get("cards", []) if card.get("kind") == "project"]
    placed_envs = [card["entity_id"] for card in canvas.get("cards", []) if card.get("kind") == "env"]

    # No canvas check produces a warning now. An edge between a project and an env card says nothing (code lives in
    # the Broker's repository, executors work in worktrees on their own node), so it is ignored, whatever a canvas
    # saved by an older version stored on it. The key stays for the stored policy's readers.
    warnings: list[str] = []

    envs_catalog: dict[str, dict[str, Any]] = {}
    for eid in placed_envs:
        e = inv_map.get(eid)
        if not e:
            continue
        envs_catalog[eid] = {
            "id": e["id"],
            "name": e.get("name", eid),
            "env_type": e.get("env_type", "ssh"),
            "host": e.get("host", ""),
            "port": e.get("port"),
            "os": e.get("os", "unknown"),
            "credential_ref": e.get("credential_ref", ""),
            "summary_hint": e.get("summary_hint", ""),
            "worker_node_id": str(e.get("worker_node_id") or "").strip(),
            # F62: where transfer tools may write on the Env, and their per-call bounds (empty means the defaults).
            "work_dir": str(e.get("work_dir") or "").strip(),
            "transfer_max_files": e.get("transfer_max_files"),
            "transfer_max_mb": e.get("transfer_max_mb"),
            # Env lock: every command on this Env holds it exclusively (the card's 独占 / Exclusive setting).
            "exclusive_only": bool(e.get("exclusive_only")),
        }

    agent_access: dict[str, dict[str, Any]] = {}
    agent_prompts: dict[str, str] = {}
    agent_envs: dict[str, list[dict[str, Any]]] = {}
    brain_dispatch: dict[str, set[str]] = {}
    placed_agent_ids = set(placed_agents)
    agent_ids = {item["id"] for item in inv.get("agents", [])}
    for aid in placed_agents:
        agent = inv_map.get(aid, {})
        dispatch_targets = None
        if agent and is_brain_agent(agent, canvas, agent_ids):  # B177: the rule Studio shows the card by
            dispatch_targets = set()
        allowed_dispatchers: set[str] = {aid}
        can_delegate_to: set[str] = set()
        dir_perm = "none"
        env_perm = "none"
        direct_env_perms: dict[str, str] = {}

        for edge in canvas.get("edges", []):
            src, dst = edge["source"], edge["target"]
            direction = edge.get("direction", "bidirectional")
            perm = edge.get("permission", "")

            # Inbound dispatch capability
            if dst == aid and src in inv_map and inv_map[src]["kind"] == "agent":
                if perm in ("peer", "delegate"):
                    allowed_dispatchers.add(src)
            if src == aid and direction == "bidirectional" and dst in inv_map and inv_map[dst]["kind"] == "agent":
                if perm in ("peer", "delegate"):
                    allowed_dispatchers.add(dst)

            # Outbound delegation capability (Brain -> teammates)
            if src == aid and dst in inv_map and inv_map[dst]["kind"] == "agent":
                if perm in ("peer", "delegate", "review-only"):
                    can_delegate_to.add(dst)
            if dst == aid and direction == "bidirectional" and src in inv_map and inv_map[src]["kind"] == "agent":
                if perm in ("peer", "delegate", "review-only"):
                    can_delegate_to.add(src)

            # Outbound project/env permission
            neighbor_id = None
            if src == aid:
                neighbor_id = dst
            elif dst == aid and direction == "bidirectional":
                neighbor_id = src
            if neighbor_id and neighbor_id in inv_map:
                neighbor = inv_map[neighbor_id]
                n_kind = neighbor["kind"]
                if (
                    dispatch_targets is not None and perm == "delegate" and n_kind == "agent"
                    and neighbor_id != aid and neighbor_id in placed_agent_ids
                ):
                    dispatch_targets.add(neighbor.get("agent_id") or neighbor_id)
                if n_kind == "project" and neighbor_id in card_ids:
                    if perm in ("worktree-rw", "read-write"):
                        dir_perm = "worktree-rw"
                    elif perm == "read-only" and dir_perm == "none":
                        dir_perm = "read-only"
                elif n_kind == "env":
                    if perm == "exec":
                        env_perm = "exec"
                        direct_env_perms[neighbor_id] = "exec"
                    elif perm in ("inspect-only", "hosted-on") and env_perm == "none":
                        env_perm = "inspect-only"
                    if perm in ("inspect-only", "hosted-on") and direct_env_perms.get(neighbor_id) != "exec":
                        direct_env_perms[neighbor_id] = "inspect-only"

        # An "auto" card without a delegate edge is no planner here: every Claude Code executor would be listed.
        if dispatch_targets or (dispatch_targets is not None and agent.get("role") == "brain"):
            brain_dispatch.setdefault(agent.get("brain_id") or aid, set()).update(dispatch_targets)
        authorized_env_list = [
            {**envs_catalog[eid], "permission": eperm}
            for eid, eperm in sorted(direct_env_perms.items())
            if eid in envs_catalog
        ]
        agent_envs[aid] = authorized_env_list
        agent_access[aid] = {
            "allowed_dispatchers": sorted(allowed_dispatchers),
            "can_delegate_to": sorted(can_delegate_to),
            "directory_permission": dir_perm,
            "env_permission": env_perm,
            "authorized_env_ids": [e["id"] for e in authorized_env_list],
        }
        try:
            compiled = compile_agent_prompt(prompt_state, aid, canvas["id"], brain_repo_hint=brain_repo_hint)
            md = compiled.markdown.strip()
            # Delivered with every claim into the Agent's instruction file (U5), so not squeezed into the summary.
            agent_prompts[aid] = md[:8000] + ("\n...(truncated)" if len(md) > 8000 else "")
        except ValueError:
            pass

    # F56: the project's task language travels with each claim, so a Worker's fix rounds can repeat it.
    task_language = next(
        (str(inv_map[cid].get("task_language")) for cid in sorted(card_ids)
         if cid in inv_map and inv_map[cid].get("task_language")), "",
    )
    return {
        "schema_version": "1.0",
        "project_id": project_id,
        "canvas_id": canvas["id"],
        **({"task_language": task_language} if task_language else {}),
        "warnings": warnings,
        "brain_dispatch": {brain_id: sorted(targets) for brain_id, targets in sorted(brain_dispatch.items())},
        "agent_access": agent_access,
        "agent_prompts": agent_prompts,
        "envs": envs_catalog,
        "agent_envs": agent_envs,
    }
