"""Helpers shared by `ma serve` and its route groups."""

from __future__ import annotations

import json
import platform
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.brain_turns import OWN_FOLDER_CAPABILITY
import ma_studio
from ma_core.config import PROJECT_TEMPLATE_FILE, BrokerConfig
from ma_core.messages import current_lang, tr
from ma_core.operator_auth import decide, from_local_studio_page, from_phone


STUDIO_DIR = Path(ma_studio.__file__).resolve().parent
STATIC_DIR = STUDIO_DIR / "static"

from ma_studio.auto_team import PLANNER_CLI  # noqa: E402
from ma_studio.compiler import GATEWAY_HINT_KEY, compile_agent_prompt  # noqa: E402
from ma_studio.models import StudioStore, canvases_by_project, resolve_project_canvases  # noqa: E402
from ma_studio.policy_compiler import canvas_project_cards, compile_project_policies  # noqa: E402
from ma_studio.sync_engine import compile_brain_instructions, is_brain_agent  # noqa: E402


def require_operator(app: FastAPI, cfg: BrokerConfig, request: Request) -> None:
    """Stricter than the rest of Studio, which trusts loopback: local mode accepts only the Studio page itself."""
    if from_phone(request):
        raise HTTPException(status_code=403, detail=tr("phone.on_the_computer"))
    if from_local_studio_page(cfg, dict(request.headers), request.url.scheme):
        return
    auth = decide(
        local_only=False, token=app.state.operator_token, method=request.method, path=request.url.path,
        query_string="", client_host="", headers=dict(request.headers), scheme=request.url.scheme,
    )
    if not auth.allowed:
        raise HTTPException(status_code=auth.status, detail=auth.message)


def for_phone(request: Request, view: str, answer: dict[str, Any]) -> dict[str, Any]:
    """The answer, cut down when a phone asks (`ma_core/phone_views.py`)."""
    if not from_phone(request):
        return answer
    from ma_core import phone_views

    return getattr(phone_views, view)(request.app, answer)


def _brain_gateway_url(config: BrokerConfig) -> str | None:
    """The address a Brain on another machine fetches from: set outside `local` mode when the Broker has one."""
    return config.public_url.rstrip("/") if config.network_mode != "local" and config.public_url else None


def _brain_repo_hints(state: dict[str, Any], config: BrokerConfig) -> dict[str, str]:
    """Where a Brain finds each project's repository: the bare repository path, and the Git gateway address
    for a Brain on another machine (B103)."""
    repos_dir = config.bare_repos_dir
    hints = {
        project_id: str(repos_dir / f"{project_id}.git")
        for project in state.get("inventory", {}).get("projects", [])
        if isinstance(project_id := project.get("project_id"), str) and project_id
    }
    if gateway := _brain_gateway_url(config):
        hints[GATEWAY_HINT_KEY] = gateway
    return hints


def _publish_brain_instructions(state: dict[str, Any], sched: BrokerScheduler) -> None:
    """Give the Broker each Agent's current Brain instructions (None: a Brain on no canvas), which it hands to that
    Brain's sessions. An Agent whose canvas does not compile keeps what the Broker has, like its policies."""
    hints = _brain_repo_hints(state, sched.config)
    compiled: dict[str, dict[str, str] | None] = {}
    for agent in state.get("inventory", {}).get("agents", []):
        try:
            found = compile_brain_instructions(state, agent["id"], brain_repo_hint=hints)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        compiled[agent["id"]] = {"markdown": found.markdown, "prompt_hash": found.prompt_hash} if found else None
    sched.set_brain_instructions(compiled)


def _agents_on_other_canvases(state: dict[str, Any], project_id: str, governing_canvas_id: str) -> set[str]:
    """Agents placed on the project's other canvases (the ones that do not govern it)."""
    other = set(canvases_by_project(state).get(project_id, ())) - {governing_canvas_id}
    return {
        card["entity_id"] for canvas in state.get("canvases") or [] if canvas.get("id") in other
        for card in canvas.get("cards", []) if card.get("kind") == "agent"
    }


def _governing_policies(state: dict[str, Any], sched: BrokerScheduler) -> dict[str, dict[str, Any]] | None:
    """Each placed project's policy, compiled from the canvas that governs it and from no other (F61).

    Edges on a project's other canvases give nothing. An agent placed only on those gets an explicit no-access rule:
    an agent the policy does not name is not constrained by it. None when a governing canvas fails to compile.
    """
    policies: dict[str, dict[str, Any]] = {}
    uncompiled: list[str] = []
    brain_repo_hint = _brain_repo_hints(state, sched.config)
    governing = resolve_project_canvases(state)
    for canvas in state.get("canvases") or []:
        try:
            canvas_id = canvas["id"]
            governed = {project_id for project_id, governed_by in governing.items() if governed_by == canvas_id}
            if not canvas_id or not governed:
                continue
            canvas_policies = compile_project_policies(
                {**state, "canvases": [canvas]}, canvas_id=canvas_id, brain_repo_hint=brain_repo_hint,
            )
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            uncompiled.append(f"{canvas.get('id') if isinstance(canvas, dict) else canvas!r}: {exc!r}")
            continue
        for project_id in governed & set(canvas_policies):
            policy = canvas_policies[project_id]
            for agent_id in sorted(_agents_on_other_canvases(state, project_id, canvas_id) - set(policy["agent_access"])):
                policy["agent_access"][agent_id] = {**REVOKED_RULE, "other_canvas": True}
            policies[project_id] = policy
    if uncompiled:
        # Publishing the rest would revoke the grants of the projects these canvases govern.
        print(f"[ma-serve] Kept existing policies: canvases failed to compile: {'; '.join(uncompiled)}", flush=True)
        return None
    return policies


def project_card_paths(state: dict[str, Any]) -> dict[str, str]:
    """Each project's Studio card path, the card chosen as the routes chose it before the Broker recorded project
    sources (the last canvas holding the project first). Read only by the one-time backfill of those records."""
    paths: dict[str, str] = {}
    for canvas in reversed(state.get("canvases", [])):
        for card in canvas_project_cards(state, canvas):
            pid = card.get("project_id")
            if pid and pid not in paths:
                paths[pid] = str(card.get("path") or "").strip()
    # A project whose card is on no canvas (its canvas was deleted) still has its path in the inventory.
    for entry in state.get("inventory", {}).get("projects", []):
        pid = entry.get("project_id")
        if pid and pid not in paths and str(entry.get("path") or "").strip():
            paths[pid] = str(entry["path"]).strip()
    return paths


def _publish_canvas_policies(
    state: dict[str, Any], sched: BrokerScheduler, *,
    only_project_id: str | None = None, force_project_id: str | None = None,
) -> dict[str, dict[str, Any]] | None:
    """Publish changed policies for the registered projects represented in Studio, each from its governing canvas.

    The first call on a database also records its earlier conversations and runs on the canvas governing their
    project (F61 ⑥); `create_unified_app` publishes at start, before anything new is created.
    """
    sched.backfill_canvas_ids(resolve_project_canvases(state))
    # Every publish: a Brain's instructions depend on all its canvases, not on the one project published here.
    _publish_brain_instructions(state, sched)
    policies = _governing_policies(state, sched)
    if policies is None:
        return None

    published = {}
    for project_id, policy in policies.items():
        if only_project_id is not None and project_id != only_project_id:
            continue
        if not sched.get_project(project_id):
            continue
        current = sched.get_topology_policy(project_id)
        policy = with_removed_agents_revoked(policy, current)
        if current != policy or project_id == force_project_id:
            published[project_id] = sched.set_topology_policy(project_id, policy)

    # A project no canvas governs (on none, or on several with none chosen) must lose any grants from its previous
    # policy (F06, F61). With `only_project_id`, only that project when it is placed but ungoverned: an unplaced
    # project keeps its policy on that path, as before.
    if only_project_id is not None:
        ungoverned = [only_project_id] if only_project_id in resolve_project_canvases(state) else []
    else:
        ungoverned = [project["project_id"] for project in sched.list_projects(include_archived=True)]
    for project_id in ungoverned:
        if project_id in policies:
            continue
        current = sched.get_topology_policy(project_id)
        if current and not current.get("revoked"):
            sched.set_topology_policy(project_id, revoked_policy(project_id, current))
    if only_project_id is None:
        # A planner on another computer that is on no canvas any more keeps nothing, not even its token.
        sched.sync_brain_projects({**dict.fromkeys(sched.joined_brains(), []), **brain_projects_from_canvases(state)})
    return published


def brain_projects_from_canvases(state: dict[str, Any], extra: dict[str, str] | None = None) -> dict[str, list[str]]:
    """Each activated Brain's projects: the projects governed by a canvas where its agent is a Brain (F61).

    Brains are the agents' `brain_id`s (set when Studio activates them) plus `extra` (Brain ID -> agent ID, for an
    activation not yet saved on the agent). The topology policy already lets the Brain on a canvas dispatch for the
    projects that canvas governs; this gives its Broker identity the same projects. A project on one of its canvases
    that another canvas governs is not its project.
    """
    agents = {agent["id"]: agent for agent in state.get("inventory", {}).get("agents", [])}
    owners = [(str(agent["brain_id"]), agent_id) for agent_id, agent in agents.items() if agent.get("brain_id")]
    owners += list((extra or {}).items())
    governing = resolve_project_canvases(state)
    projects: dict[str, set[str]] = {}
    for brain_id, agent_id in owners:
        agent = agents.get(agent_id)
        if agent is None:
            continue
        covered = projects.setdefault(brain_id, set())
        for canvas in state.get("canvases") or []:
            placed = any(card.get("kind") == "agent" and card.get("entity_id") == agent_id for card in canvas.get("cards", []))
            if placed and is_brain_agent(agent, canvas, set(agents)):
                covered.update(project_id for project_id, governed_by in governing.items() if governed_by == canvas.get("id"))
    return {brain_id: sorted(project_ids) for brain_id, project_ids in projects.items()}


def projects_losing_governing_canvas(old_state: dict[str, Any], new_state: dict[str, Any]) -> list[str]:
    """Projects a canvas governs now that the new state gives to another canvas or to none (F61).

    That is a switch of the governing canvas (or the end of all the project's grants) made by an edit: deleting the
    canvas, removing the project's card from it, or changing that card to another project.
    """
    after = resolve_project_canvases(new_state)
    return sorted(
        project_id for project_id, canvas_id in resolve_project_canvases(old_state).items()
        if canvas_id is not None and after.get(project_id) != canvas_id
    )


def canvas_removal_blockers(
    old_state: dict[str, Any], new_state: dict[str, Any], open_runs: dict[str, list[str]],
) -> dict[str, list[str]]:
    """Projects the new state takes from their governing canvas that still have unfinished runs, with those runs.

    `open_runs` is read from the Broker before the Studio store's lock is taken: a managed Brain's start reads the
    store inside a Broker transaction, so querying the Broker under the store lock would invert the lock order.
    `new_state` must carry the repaired `project_canvas` (`StudioStore.replace_state` passes it to its check).
    """
    return {
        project_id: open_runs[project_id]
        for project_id in projects_losing_governing_canvas(old_state, new_state) if open_runs.get(project_id)
    }


def canvas_removal_message(blockers: dict[str, list[str]]) -> str:
    listed = "; ".join(f"{project_id} ({', '.join(runs)})" for project_id, runs in blockers.items())
    return (
        f"This change would take projects with unfinished runs away from the canvas that governs them, so their "
        f"tasks would lose or change their permissions: {listed}. Finish or cancel those runs first."
    )


def remove_project_from_studio(state: dict[str, Any], project_id: str) -> list[dict[str, str]]:
    """Take a deleted project out of a Studio state, in place: its inventory entry, its cards on every canvas and
    the edges to them. Returns the canvases that held a card (id and name). The store repairs `project_canvas`
    when it saves."""
    inventory = state.setdefault("inventory", {})
    entity_ids = {entity.get("id") for entity in inventory.get("projects") or [] if entity.get("project_id") == project_id}
    inventory["projects"] = [entity for entity in inventory.get("projects") or [] if entity.get("project_id") != project_id]
    held: list[dict[str, str]] = []
    for canvas in state.get("canvases") or []:
        cards = canvas.get("cards") or []
        if any(card.get("entity_id") in entity_ids for card in cards):
            held.append({"id": str(canvas.get("id")), "name": str(canvas.get("name") or canvas.get("id"))})
        canvas["cards"] = [card for card in cards if card.get("entity_id") not in entity_ids]
        canvas["edges"] = [
            edge for edge in canvas.get("edges") or []
            if edge.get("source") not in entity_ids and edge.get("target") not in entity_ids
        ]
    if isinstance(state.get("project_canvas"), dict):
        state["project_canvas"].pop(project_id, None)
    return held


REVOKED_RULE = {"directory_permission": "none", "env_permission": "none", "revoked": True}


def with_removed_agents_revoked(policy: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    """Keep explicit revoked rules for agents removed from all canvases of this project (F06).

    Agents a canvas never placed are not constrained by it, so dropping an agent's rule would widen its access.
    """
    removed = sorted(set((previous or {}).get("agent_access") or {}) - set(policy.get("agent_access") or {}))
    if not removed:
        return policy
    access = dict(policy.get("agent_access") or {})
    access.update({agent_id: dict(REVOKED_RULE) for agent_id in removed})
    return {**policy, "agent_access": access}


def revoked_policy(project_id: str, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """The policy of a project no canvas covers: no agent may receive its tasks."""
    agents = sorted((previous or {}).get("agent_access") or {})
    return {
        "project_id": project_id,
        "revoked": True,
        "agent_access": {agent_id: dict(REVOKED_RULE) for agent_id in agents},
        "agent_prompts": {},
    }


def _unhosted_env_error(env_id: str) -> str:
    return tr("probe.unhosted", env_id=env_id)


def _seed_default_project(app: FastAPI, broker_base_url: str) -> None:
    sched = app.state.scheduler
    if sched.list_projects():
        return
    demo_path = PROJECT_TEMPLATE_FILE
    if demo_path.is_file():
        manifest = json.loads(demo_path.read_text(encoding="utf-8"))
        manifest["git"]["bare_repo_url"] = f"{broker_base_url.rstrip('/')}/git/{manifest['project_id']}.git"
    else:
        manifest = {
            "schema_version": "1.0",
            "project_id": "multi-agent",
            "name": "Multi-Agent Orchestrator",
            "git": {
                "bare_repo_url": f"{broker_base_url.rstrip('/')}/git/multi-agent.git",
                "protected_branches": ["main"],
                "integration_branch": "agent/integration",
            },
            "guardrails": {
                "default_task_timeout_sec": 900,
                "max_retries_per_task": 2,
                "max_consecutive_failures": 3,
                "max_total_attempts_per_run": 24,
                "max_run_duration_sec": 28800,
                "max_tasks_per_submit": 12,
                "max_tasks_per_run": 40,
            },
        }
    if sched.deleted_project(manifest["project_id"]):
        return  # the operator deleted the example project; its ID is not used again
    sched.register_project(manifest)


def _compile_topology_brief(
    store: StudioStore, canvas_id: str | None, agent_id: str, *, config: BrokerConfig | None = None,
) -> tuple[str, list[str]]:
    """Compile an agent's visible canvas topology summary and its directly reachable teammate agent IDs."""
    state = store.get_state()
    canvases = state.get("canvases", [])
    cid = canvas_id or state.get("active_canvas_id") or (canvases[0]["id"] if canvases else None)
    canvas = next((c for c in canvases if c["id"] == cid), None)
    if not canvas:
        return "", []
    inv_agents = {a["id"]: a for a in state.get("inventory", {}).get("agents", [])}
    teammates: list[str] = []
    for edge in canvas.get("edges", []):
        src, dst = edge.get("source"), edge.get("target")
        direction = edge.get("direction", "bidirectional")
        perm = edge.get("permission", "")
        if perm not in ("delegate", "peer", "review-only"):
            continue
        if src == agent_id and dst in inv_agents and dst != agent_id and dst not in teammates:
            teammates.append(dst)
        elif dst == agent_id and direction == "bidirectional" and src in inv_agents and src != agent_id and src not in teammates:
            teammates.append(src)
    try:
        compiled = compile_agent_prompt(
            state, agent_id, cid, brain_repo_hint=_brain_repo_hints(state, config) if config else None,
        )
        md = compiled.markdown.strip()
        if len(md) > 2400:
            md = md[:2400] + "\n...(truncated)"
        return md, teammates
    except ValueError:
        return "", teammates


def _require_registered_project(app: FastAPI, project_id: str) -> str:
    """The selected project must already be registered and imported in the Broker (F1, B3).

    Runs used to auto-register an empty project with default limits, so work silently went to a repository
    without the user's code. Create or bind the project from the directory node instead.
    """
    project = app.state.scheduler.get_project(project_id)
    if not project:
        raise HTTPException(
            status_code=409,
            detail=f"Project '{project_id}' is not registered. Add a registered project card to the canvas, "
            "or create one and import its code, before starting a run.",
        )
    if not project.get("integration_commit"):
        raise HTTPException(status_code=409, detail=f"Project '{project_id}' has no code yet; finish its import first")
    return project_id


PROJECT_TEMPLATE = PROJECT_TEMPLATE_FILE


def load_project_template() -> dict[str, Any]:
    return json.loads(PROJECT_TEMPLATE.read_text(encoding="utf-8"))


def new_project_manifest(
    project_id: str, *, name: str, branch: str, broker_base_url: str, guardrails: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A project config from the template, for a project created from Studio."""
    template = load_project_template()
    limits = dict(template["guardrails"])
    for key in ("max_total_attempts_per_run", "max_retries_per_task", "escalate_lines"):
        if guardrails and guardrails.get(key) not in (None, ""):
            limits[key] = int(guardrails[key])
    return {
        "schema_version": "1.0",
        "project_id": project_id,
        "name": name or project_id,
        "git": {
            "bare_repo_url": f"{broker_base_url.rstrip('/')}/git/{project_id}.git",
            "protected_branches": [branch],
            "integration_branch": template["git"]["integration_branch"],
        },
        "guardrails": limits,
    }


def _windows_desktop_name() -> str | None:
    if not platform.system().lower().startswith("win"):
        return None
    try:
        import ctypes

        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        hdesk = u32.GetThreadDesktop(k32.GetCurrentThreadId())
        buf = ctypes.create_unicode_buffer(256)
        needed = ctypes.c_uint(0)
        if u32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value
    except Exception:
        return None
    return None


def _is_ssh_config_alias(alias: str) -> bool:
    alias = (alias or "").strip()
    if not alias or any(ch.isspace() for ch in alias):
        return False
    cfg_path = Path.home() / ".ssh" / "config"
    if not cfg_path.is_file():
        return False
    try:
        for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s.lower().startswith("host "):
                tokens = s.split()[1:]
                if alias in tokens:
                    return True
    except Exception:
        return False
    return False


def operator_task_language() -> str:
    """The task language a project starts with: the one the operator uses Studio in. Its card can change it."""
    return "zh-CN" if current_lang() == "zh" else "en"


def project_card_entity(project: dict[str, Any], *, path: str = "") -> dict[str, Any]:
    """The Studio inventory entry of a project registered in the Broker."""
    pid, git_cfg = project["project_id"], project["config"]["git"]
    return {
        "id": f"dir-{pid}",
        "kind": "project",
        "name": project.get("name") or pid,
        "summary_hint": project["config"].get("description") or "Project registered in Broker",
        "project_id": pid,
        "path": path,
        "git_remote": git_cfg.get("bare_repo_url", ""),
        "integration_branch": git_cfg.get("integration_branch", "agent/integration"),
        "protected_branches": list(git_cfg.get("protected_branches", ["main"])),
        "worktree_mode": True,
        "base_prompt": "",
    }


def planner_refusal(node: dict[str, Any] | None, executor_type: str, *, here: bool) -> dict[str, str] | None:
    """Why the operator cannot make this agent a planner, as a code and a text; None when they can. `node` is its computer
    as `list_workers` or `list_nodes_overview` has it, `here`: it is this one."""
    code = None
    if executor_type not in PLANNER_CLI:
        code = "cannot_plan"
    elif not here and executor_type == "agy":  # one set of planner tools per computer, for that computer's own projects
        code = "cannot_plan_elsewhere"
    elif node is None or node["node_status"] != "ONLINE":
        code = "planner_offline"
    elif not here and OWN_FOLDER_CAPABILITY not in (node.get("worker_capabilities") or []):
        code = "planner_elsewhere"  # its Worker needs a folder that exists there and an address, and nobody here knows them
    elif any(tool.get("executor_type") == executor_type and tool.get("login_state") == "logged_out"
             for tool in node.get("discovered_tools") or []):
        code = "planner_signed_out"
    return {"code": code, "text": tr(f"team.{code}")} if code else None


def queue_brain_activation(
    store: StudioStore, sched: BrokerScheduler, *, brain_id: str, name: str, node_id: str, agent_id: str | None,
    project_ids: list[str], broker_url: str, cli_type: str, scope: str, project_dir: str | None,
) -> dict[str, Any]:
    """Issue the Brain's own token and have the Worker register and test its MCP server (F2). The token travels inside
    the diagnostic and is not in the returned view. Raises StateConflictError or ValueError."""
    token, created = sched.issue_brain_token(brain_id, name[:80], project_ids)
    # F61: once its agent is a Brain on a canvas, the Brain covers the projects of all those canvases.
    covered = brain_projects_from_canvases(store.get_state(), {brain_id: agent_id}).get(brain_id) if agent_id else None
    if covered:
        project_ids = sched.sync_brain_projects({brain_id: covered}).get(brain_id, project_ids)
    diag = sched.enqueue_node_diagnostic(
        node_id=node_id,
        kind="provision_brain",
        agent_id=agent_id,
        payload={
            "broker_url": broker_url,
            "cli_type": cli_type,
            "scope": scope,
            "project_dir": project_dir,
            "brain_id": brain_id,
            "brain_token": token,
            # B103: the address the Brain's duties print for fetching from another machine, if any.
            "gateway_url": _brain_gateway_url(sched.config),
        },
    )
    return {**diag, "brain_id": brain_id, "brain_created": created, "project_ids": project_ids}


def _place_registered_projects(store: StudioStore, sched: Any) -> None:
    """Show the Broker's projects on a blank-slate canvas (F1).

    New project cards start with an empty source path until the operator configures their environment and directory.
    Existing entries and placements are preserved.
    """
    projects = sched.list_projects()
    if not projects:
        return

    def _place(state: dict[str, Any]) -> bool:
        changed = False
        project_entities = state.setdefault("inventory", {}).setdefault("projects", [])
        by_project = {str(d.get("project_id") or ""): d for d in project_entities}
        for project in projects:
            pid = project["project_id"]
            if pid in by_project:
                continue
            entry = project_card_entity(project)
            if any(d.get("id") == entry["id"] for d in project_entities):
                continue
            project_entities.append(entry)
            by_project[pid] = entry
            changed = True
        canvases = state.get("canvases", [])
        canvas = next((c for c in canvases if c.get("id") == state.get("active_canvas_id")), canvases[0] if canvases else None)
        if canvas is not None and not any(card.get("kind") == "project" for card in canvas.get("cards", [])):
            project_entity = by_project[projects[0]["project_id"]]
            canvas.setdefault("cards", []).append({
                "entity_id": project_entity["id"], "kind": "project", "x": 760, "y": 120, "canvas_prompt_override": "",
            })
            changed = True
        return changed

    store.mutate(_place)
