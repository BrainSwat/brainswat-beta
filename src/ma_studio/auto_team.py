"""The team BrainSwat sets up by itself for a project (0.6.0): which agents of a node to use, the canvas that connects
them, and the verification command the project's own files suggest.

Pure functions. The route (`ma_core/serve_routes/live_team.py`) enables the executors, saves the canvas through the
Studio store like any other edit, and activates the planner.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# A planner must be a CLI the Broker can drive turn by turn, in order of preference. Claude Code and Codex get the
# Brain's tools with each turn; AGY keeps a registration in the user's own configuration, so it comes after them, and
# DeepSeek Harness is paid by use, so it plans only when no other can.
PLANNER_TYPES = ("claude_code", "codex", "agy", "dsh")
PLANNER_CLI = {"claude_code": "claude", "codex": "codex", "agy": "agy", "dsh": "dsh"}
# ACP agents BrainSwat knows the ways of, joined only when the operator agrees: OpenCode's free models send the code to
# the model's provider, and WorkBuddy uses the account's credits. The operator adds other ACP agents by hand.
CONSENT_ACP_BINARIES = frozenset({"opencode", "codebuddy"})
COLUMN_X = {"planner": 80, "executor": 420, "project": 780}
ROW_HEIGHT = 204


@dataclass(frozen=True)
class TeamPlan:
    """`members` are executor configs for `upsert_node_executor`, plus `name` and `configured` (already enabled on the
    node). `planner_id` is the member that plans; it is an executor too and may give tasks to itself."""

    members: list[dict[str, Any]]
    planner_id: str | None


def _member(tool: dict[str, Any], agent_id: str) -> dict[str, Any]:
    member = {
        "agent_id": agent_id, "executor_type": tool["executor_type"], "binary": tool.get("binary") or "",
        "adapter_mode": tool.get("adapter_mode") or "", "enabled": True,
        "name": str(tool.get("name") or agent_id).removesuffix(" (ACP)").split(" / ")[0].removesuffix(" CLI"),
    }
    if tool.get("command"):
        member["command"] = list(tool["command"])
    return member


def usable_tools(
    tools: list[dict[str, Any]], *, include_mock: bool = False, agreed: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Installed agents that can take work now, in the order they were found. An agent known to be signed out is left
    out; one whose sign-in state its CLI does not tell is kept."""
    usable = []
    for tool in tools:
        kind = tool.get("executor_type")
        if not tool.get("available") or tool.get("login_state") == "logged_out":
            continue
        if kind in PLANNER_TYPES or (kind == "acp" and tool.get("binary") in CONSENT_ACP_BINARIES & agreed) or (
            kind == "mock" and include_mock
        ):
            usable.append(tool)
    return usable


def offers(tools: list[dict[str, Any]], *, agreed: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """Agents that could join: they need the operator's agreement, an install or a sign-in first."""
    found = []
    for tool in tools:
        kind, binary = tool.get("executor_type"), str(tool.get("binary") or "")
        if kind == "acp" and binary in CONSENT_ACP_BINARIES and binary not in agreed:
            signed_out = tool.get("login_state") == "logged_out"
            need = "install" if not tool.get("available") else "login" if signed_out else "consent"
        elif kind in PLANNER_TYPES and not tool.get("available"):
            need = "install"
        elif kind in PLANNER_TYPES and tool.get("login_state") == "logged_out":
            need = "login"
        else:
            continue
        found.append({"binary": binary, "name": _member(tool, "")["name"], "executor_type": kind, "need": need})
    return found


def plan_team(
    tools: list[dict[str, Any]], configured: list[dict[str, Any]], *, include_mock: bool = False,
    executor_only: frozenset[str] = frozenset(), agreed: frozenset[str] = frozenset(),
) -> TeamPlan:
    """One member per usable agent, one of which also plans (one card each, decided 2026-12-23).

    `configured` are the node's executors: one of the same CLI is used as it is instead of adding a second.
    `executor_only` are agents the operator made plain executors; none of them becomes the planner.
    """
    members = []
    for tool in usable_tools(tools, include_mock=include_mock, agreed=agreed):
        held = next((
            ex for ex in configured
            if ex.get("executor_type") == tool["executor_type"] and ex.get("enabled", True)
            and (tool["executor_type"] != "acp" or (ex.get("command") or [""])[0] == tool.get("binary"))
        ), None)
        member = _member(tool, held["agent_id"] if held else tool["recommended_agent_id"])
        members.append({**member, "configured": held is not None})
    planner = next((
        member for kind in PLANNER_TYPES for member in members
        if member["executor_type"] == kind and member["agent_id"] not in executor_only
    ), None)
    return TeamPlan(members=members, planner_id=planner["agent_id"] if planner else None)


def _agent_entity(member: dict[str, Any], *, node_id: str, role: str) -> dict[str, Any]:
    return {
        "id": member["agent_id"], "kind": "agent", "agent_id": member["agent_id"], "name": member["name"], "role": role,
        "provider": {"type": "custom_cli" if member["executor_type"] == "mock" else member["executor_type"]},
        "connector": {"type": "local", "endpoint": f"{node_id}://{member['agent_id']}", "host_env_id": None}, "visibility_depth": "2",
        "summary_hint": "", "base_prompt": "",
    }


def governing_team(state: dict[str, Any], project_id: str) -> dict[str, Any] | None:
    """The canvas that governs the project, when it already has an agent on it."""
    canvas_id = (state.get("project_canvas") or {}).get(project_id)
    canvas = next((item for item in state.get("canvases") or [] if item.get("id") == canvas_id), None)
    if canvas and any(card.get("kind") == "agent" for card in canvas.get("cards") or []):
        return canvas
    return None


def _own_canvas(
    state: dict[str, Any], project_id: str, project_entity: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The project's entity and the canvas its team goes on.

    The project's own canvas is filled when it has no agent yet, else an empty active canvas, else a new one: a
    canvas the operator arranged is never changed.
    """
    inventory = state["inventory"]
    entity = next((item for item in inventory["projects"] if item.get("project_id") == project_id), None)
    if entity is None:
        inventory["projects"].append(project_entity)
        entity = project_entity
    canvases = state["canvases"]
    governing = (state.get("project_canvas") or {}).get(project_id)
    canvas = next((item for item in canvases if item["id"] == governing), None)
    if canvas is not None and any(card["entity_id"] != entity["id"] for card in canvas["cards"]):
        # Shared with another project or an environment: leave it, and move this project to its own canvas.
        canvas["cards"] = [card for card in canvas["cards"] if card["entity_id"] != entity["id"]]
        canvas["edges"] = [edge for edge in canvas["edges"] if entity["id"] not in (edge["source"], edge["target"])]
        canvas = None
    if canvas is None:
        canvas = next((
            item for item in canvases if item["id"] == state.get("active_canvas_id") and not item["cards"]
        ), None)
    if canvas is None:
        base = "canvas-" + (re.sub(r"[^a-z0-9_-]+", "-", project_id.lower()).strip("-") or "project")[:34]
        taken, canvas_id, count = {item["id"] for item in canvases}, base, 2
        while canvas_id in taken:
            canvas_id, count = f"{base}-{count}", count + 1
        canvas = {"id": canvas_id, "name": "", "description": "", "cards": [], "edges": []}
        canvases.append(canvas)
    canvas["name"] = str(entity.get("name") or project_id)[:80]
    return entity, canvas


def place_team(
    state: dict[str, Any], *, project_id: str, project_entity: dict[str, Any], plan: TeamPlan, node_id: str,
    task_language: str = "",
) -> str:
    """Put the project and its team on a canvas (`_own_canvas`), connected, in place. Returns the canvas ID."""
    inventory = state["inventory"]
    entity, canvas = _own_canvas(state, project_id, project_entity)
    if task_language:
        entity.setdefault("task_language", task_language)

    known = {item["id"] for item in inventory["agents"]}
    for member in plan.members:
        if member["agent_id"] not in known:
            role = "brain" if member["agent_id"] == plan.planner_id else "worker"
            inventory["agents"].append(_agent_entity(member, node_id=node_id, role=role))
        elif member["agent_id"] == plan.planner_id:
            next(item for item in inventory["agents"] if item["id"] == plan.planner_id)["role"] = "brain"

    others = [member["agent_id"] for member in plan.members if member["agent_id"] != plan.planner_id]
    middle = 100 + max(0, len(others) - 1) * ROW_HEIGHT // 2
    canvas["cards"], canvas["edges"] = [], []

    def card(entity_id: str, kind: str, x: int, y: int) -> None:
        canvas["cards"].append({"entity_id": entity_id, "kind": kind, "x": x, "y": y, "canvas_prompt_override": ""})

    def connect(source: str, target: str, permission: str, direction: str, note: str) -> None:
        canvas["edges"].append({
            "id": f"edge-team-{len(canvas['edges'])}", "source": source, "target": target,
            "permission": permission, "direction": direction, "note": note,
        })

    card(entity["id"], "project", COLUMN_X["project"], middle)
    if plan.planner_id:
        # The planner works on the project too: the Broker lets it give tasks to itself (`allow_self_edit`).
        card(plan.planner_id, "agent", COLUMN_X["planner"], middle)
        connect(plan.planner_id, entity["id"], "worktree-rw", "bidirectional", "Isolated Worktree RW")
    for row, agent_id in enumerate(others):
        card(agent_id, "agent", COLUMN_X["executor"], 100 + row * ROW_HEIGHT)
        connect(agent_id, entity["id"], "worktree-rw", "bidirectional", "Isolated Worktree RW")
        if plan.planner_id:
            connect(plan.planner_id, agent_id, "delegate", "directed", "Brain dispatches tasks to this teammate")
    state["active_canvas_id"] = canvas["id"]
    return canvas["id"]


def copy_team(
    state: dict[str, Any], *, from_project_id: str, project_id: str, project_entity: dict[str, Any], usable: set[str],
    task_language: str = "",
) -> dict[str, Any] | None:
    """Give the project the team of another one, in place: the same agents and environments (shared, not duplicated),
    where they stand, what each may do and the notes on their cards. None when the other project has no team, or none
    of its agents is in `usable`; nothing is changed then.

    What belongs to the other project's code stays behind: its own card's note and other projects on that canvas.
    """
    source = governing_team(state, from_project_id)
    if source is None:
        return None
    inventory = state["inventory"]
    agents = {item["id"]: item for item in inventory["agents"]}
    envs = {item["id"]: item for item in inventory["envs"]}
    kept = [card for card in source["cards"] if card["entity_id"] in envs or card["entity_id"] in usable & set(agents)]
    members = [agents[card["entity_id"]] for card in kept if card["entity_id"] in agents]
    if not members:
        return None
    missing = [
        str((agents.get(card["entity_id"]) or {}).get("name") or card["entity_id"]) for card in source["cards"]
        if card["kind"] != "project" and card not in kept
    ]
    theirs = {item["id"]: item for item in inventory["projects"] if item.get("project_id") == from_project_id}
    spot = next(card for card in source["cards"] if card["entity_id"] in theirs)
    edges = source["edges"]
    entity, canvas = _own_canvas(state, project_id, project_entity)
    if not entity.get("task_language") and (language := theirs[spot["entity_id"]].get("task_language")):
        entity["task_language"] = language
    if task_language:
        entity.setdefault("task_language", task_language)
    canvas["cards"] = [{**spot, "entity_id": entity["id"], "canvas_prompt_override": ""}, *(dict(card) for card in kept)]
    placed = {card["entity_id"] for card in kept} | set(theirs)
    canvas["edges"] = [
        {**edge, "id": f"edge-team-{index}", **{
            end: entity["id"] if edge[end] in theirs else edge[end] for end in ("source", "target")
        }}
        for index, edge in enumerate(edge for edge in edges if edge["source"] in placed and edge["target"] in placed)
    ]
    state["active_canvas_id"] = canvas["id"]
    return {
        "canvas_id": canvas["id"], "missing": missing,
        "members": [{
            "agent_id": agent["id"], "name": str(agent.get("name") or agent["id"]),
            "executor_type": (agent.get("provider") or {}).get("type") or "",
        } for agent in members],
        "envs": [str(envs[card["entity_id"]].get("name") or card["entity_id"]) for card in kept if card["entity_id"] in envs],
    }


def add_members(state: dict[str, Any], canvas_id: str, project_id: str, members: list[dict[str, Any]], *, node_id: str) -> None:
    """Add agents the operator agreed to below the others on the team's canvas; nothing already there changes."""
    canvas = next(item for item in state["canvases"] if item["id"] == canvas_id)
    inventory = state["inventory"]
    project = next(item for item in inventory["projects"] if item.get("project_id") == project_id)
    on_canvas = {card["entity_id"] for card in canvas["cards"]}
    planners = {edge["source"] for edge in canvas["edges"] if edge["permission"] == "delegate"}
    known = {item["id"] for item in inventory["agents"]}
    for member in members:
        agent_id = member["agent_id"]
        if agent_id in on_canvas:
            continue
        if agent_id not in known:
            inventory["agents"].append(_agent_entity(member, node_id=node_id, role="worker"))
        column = [card for card in canvas["cards"] if card["kind"] == "agent" and card["entity_id"] not in planners]
        spot = max(column, key=lambda card: card["y"], default={"x": COLUMN_X["executor"], "y": 100 - ROW_HEIGHT})
        canvas["cards"].append({
            "entity_id": agent_id, "kind": "agent", "x": spot["x"], "y": spot["y"] + ROW_HEIGHT,
            "canvas_prompt_override": "",
        })
        links = [(agent_id, project["id"], "worktree-rw", "bidirectional", "Isolated Worktree RW")] + [
            (planner, agent_id, "delegate", "directed", "Brain dispatches tasks to this teammate")
            for planner in sorted(planners)
        ]
        for source, target, permission, direction, note in links:
            canvas["edges"].append({
                "id": f"edge-{source}-{target}", "source": source, "target": target,
                "permission": permission, "direction": direction, "note": note,
            })


def let_plan(state: dict[str, Any], canvas_id: str, agent_id: str) -> None:
    """Make an agent of the canvas a planner beside any other: it may hand tasks to every agent there. Nothing moves."""
    canvas = next(item for item in state["canvases"] if item["id"] == canvas_id)
    next(item for item in state["inventory"]["agents"] if item["id"] == agent_id)["role"] = "brain"
    known = {(edge["source"], edge["target"]) for edge in canvas["edges"] if edge["permission"] == "delegate"}
    taken = {edge["id"] for edge in canvas["edges"]}
    for card in canvas["cards"]:
        target = card["entity_id"]
        if card["kind"] != "agent" or target == agent_id or (agent_id, target) in known:
            continue
        edge_id = f"edge-{agent_id}-plans-{target}"
        canvas["edges"].append({
            "id": edge_id if edge_id not in taken else f"{edge_id}-{len(canvas['edges'])}", "source": agent_id,
            "target": target, "permission": "delegate", "direction": "directed",
            "note": "Brain dispatches tasks to this teammate",
        })


def stop_planning(state: dict[str, Any], agent_id: str) -> None:
    """Make a planner a plain executor. An agent has one role on every canvas, so it stops planning on all of them."""
    next(item for item in state["inventory"]["agents"] if item["id"] == agent_id)["role"] = "worker"
    for canvas in state["canvases"]:
        canvas["edges"] = [
            edge for edge in canvas["edges"] if not (edge["permission"] == "delegate" and edge["source"] == agent_id)
        ]


def suggest_verification(read: Callable[[str], str | None], names: set[str]) -> dict[str, Any] | None:
    """A verification command the project's own files name, with the file it came from, or None.

    `names` are the entries of the project's root, `read` returns a root file's text. Nothing is guessed from the
    language alone: a command is suggested only where the project says it has tests, because a command that cannot
    pass would fail every task.
    """
    def found(name: str, cmd: str, source: str) -> dict[str, Any]:
        return {"command": {"name": name, "cmd": cmd, "required": True}, "source": source}

    if "package.json" in names:
        try:
            scripts = json.loads(read("package.json") or "{}").get("scripts") or {}
            script = scripts.get("test") if isinstance(scripts, dict) else None
        except (json.JSONDecodeError, AttributeError):
            script = None
        if isinstance(script, str) and script.strip() and "no test specified" not in script:
            return found("npm test", "npm test", "package.json")
    if "pytest.ini" in names:
        return found("pytest", "python -m pytest -q", "pytest.ini")
    if "pyproject.toml" in names:
        try:
            tools = tomllib.loads(read("pyproject.toml") or "").get("tool") or {}
        except tomllib.TOMLDecodeError:
            tools = {}
        if "pytest" in tools:
            return found("pytest", "python -m pytest -q", "pyproject.toml")
    if "Cargo.toml" in names:
        return found("cargo test", "cargo test", "Cargo.toml")
    if "go.mod" in names:
        return found("go test", "go test ./...", "go.mod")
    if "Makefile" in names and re.search(r"(?m)^test\s*:(?!=)", read("Makefile") or ""):
        return found("make test", "make test", "Makefile")
    return None
