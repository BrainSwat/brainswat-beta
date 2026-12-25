"""`/api/live/projects/{id}/team`: set up a project's team without drawing anything (0.6.0).

POST enables the agents installed on this machine, puts them on a canvas connected to the project, fills in a
verification command the project's own files name, and activates the planner. Connections are permissions, so the
canvas is saved and published exactly like the operator's own edit. `/team/copy` takes another project's team over
instead. Bringing agents online and connecting the
planner takes seconds: that part is a background job, read with GET.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StrictBool

from ma_broker.scheduler import BrokerScheduler, StateConflictError
from ma_core.config import BrokerConfig
from ma_core.messages import localize, msg, tr
from ma_core.serve_routes._support import (
    _publish_brain_instructions, _publish_canvas_policies, _require_registered_project, operator_task_language,
    planner_refusal, project_card_entity, queue_brain_activation,
)
from ma_studio.auto_team import (
    PLANNER_CLI, TeamPlan, add_members, copy_team, governing_team, let_plan, offers, place_team, plan_team, stop_planning,
    suggest_verification,
)
from ma_studio.models import StudioStore
from ma_studio.sync_engine import is_brain_agent

logger = logging.getLogger(__name__)
AGENTS_ONLINE_TIMEOUT_SEC = 60.0
PLANNER_TIMEOUT_SEC = 90.0
POLL_SEC = 0.2


class SetUpTeamRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agreed: list[str] = []  # agents that need the operator's agreement to join (`offers`), e.g. "opencode"
    include_mock: StrictBool = False  # the built-in executor that calls no model: tests and demonstrations


class CopyTeamRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_project_id: str


class PlannerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str
    plans: StrictBool


def read_project_files(repo: Path, commit: str, folder: str = "") -> dict[str, Any] | None:
    """`suggest_verification` on the project's root at `commit`, or on one of its top-level folders."""
    def git(*args: str) -> str | None:
        done = subprocess.run(
            ["git", "--git-dir", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30, check=False,
        )
        return done.stdout if done.returncode == 0 else None

    names = set((git("ls-tree", "--name-only", "-z", f"{commit}:{folder}") or "").split("\0")) - {""}
    return suggest_verification(lambda name: git("show", f"{commit}:{folder}/{name}" if folder else f"{commit}:{name}"), names)


def suggest_source_checks(repo: Path, commit: str, folders: Iterable[str]) -> list[dict[str, Any]]:
    """For a project with several sources: the check each source's own files name, to run in its folder. `repo` is the
    git directory that holds the composed `commit`; nothing needs to be checked out. A folder that names no check is
    left out. Each: `folder`, `command` (as `default_verification_commands` stores it) and `source`. Runs git."""
    checks = []
    for folder in folders:
        if found := read_project_files(repo, commit, folder):
            command = found["command"]
            checks.append({
                "folder": folder, "source": f"{folder}/{found['source']}",
                "command": {**command, "name": f"{folder}: {command['name']}", "cwd_relative": folder},
            })
    return checks


def register_live_team_routes(
    app: FastAPI, *, cfg: BrokerConfig, store: StudioStore, sched: BrokerScheduler, broker_url: str,
) -> None:
    jobs: dict[str, dict[str, Any]] = {}  # project ID -> its latest set-up; kept until the process restarts
    running: set[asyncio.Task[None]] = set()
    switching: set[str] = set()  # projects whose new planner is being activated

    def view(project_id: str) -> dict[str, Any]:
        job, canvas = jobs.get(project_id), governing_team(store.get_state(), project_id)
        node = local_node()
        joined = frozenset(
            (ex.get("command") or [""])[0] for ex in (node["configured_executors"] if node and canvas else [])
            if ex.get("executor_type") == "acp" and any(card["entity_id"] == ex["agent_id"] for card in canvas["cards"])
        )
        found = offers(node["discovered_tools"], agreed=joined) if node else []
        if job is not None:
            return {**localize(job), "offers": found}
        return {"project_id": project_id, "stage": "ready" if canvas else "none", "canvas_id": canvas and canvas["id"],
                "offers": found}

    def local_node() -> dict[str, Any] | None:
        daemon = getattr(app.state, "embedded_worker", None)
        return next((
            node for node in sched.list_nodes_overview()
            if daemon is not None and node["node_id"] == daemon.config.node_id and node["node_status"] == "ONLINE"
        ), None)

    def planner_place(agent_id: str) -> tuple[dict[str, Any] | None, str | None, bool]:
        """The computer that has this agent, what kind of agent it is, and whether that is this computer. This one comes
        first, then one that is connected."""
        daemon = getattr(app.state, "embedded_worker", None)
        own = daemon.config.node_id if daemon is not None else None
        found = [
            (node, config["executor_type"]) for node in sched.list_nodes_overview()
            for config in node["configured_executors"] if config["agent_id"] == agent_id
        ]
        found.sort(key=lambda item: (item[0]["node_id"] != own, item[0]["node_status"] != "ONLINE"))
        node, executor_type = found[0] if found else (None, None)
        return node, executor_type, node is not None and node["node_id"] == own

    def at_work(brain_id: Any, brains: dict[str, dict[str, Any]]) -> bool:
        """Whether the Brain can still plan: not revoked, and its background work not stopped."""
        brain = brains.get(str(brain_id))
        return brain is not None and not brain["revoked_at"] and not brain["stood_down"] and (brain["managed"] or not brain["turn_executor"])

    def start(project_id: str, canvas_id: str, plan: TeamPlan, node: dict[str, Any], planner: dict[str, Any] | None,
              members: list[dict[str, Any]]) -> dict[str, Any]:
        job = jobs[project_id] = {
            "project_id": project_id, "stage": "starting_agents", "canvas_id": canvas_id, "planner_id": plan.planner_id,
            "members": [{key: member[key] for key in ("agent_id", "name", "executor_type")} for member in members],
            "verification": None, "error": None,
        }
        task = asyncio.create_task(finish(job, planner, node["node_id"], app.state.embedded_worker.config.local_root))
        running.add(task)
        task.add_done_callback(running.discard)
        return job

    async def wait_online(agent_ids: list[str]) -> list[str]:
        """The agents still offline when the time is up."""
        deadline = asyncio.get_running_loop().time() + AGENTS_ONLINE_TIMEOUT_SEC
        while True:
            online = {ex["agent_id"] for node in sched.list_workers() for ex in node["executors"]}
            missing = [agent_id for agent_id in agent_ids if agent_id not in online]
            if not missing or asyncio.get_running_loop().time() >= deadline:
                return missing
            await asyncio.sleep(POLL_SEC)

    async def activate(project_id: str, planner: dict[str, Any], node_id: str, home: Path | None, brain_id: str) -> str | None:
        agent_id = planner["agent_id"]
        folder = str(home) if home is not None else f"brains/{brain_id}"  # there: only its name, for the operator
        if home is not None:
            home.mkdir(parents=True, exist_ok=True)
        diag = queue_brain_activation(
            store, sched, brain_id=brain_id, name=planner["name"], node_id=node_id, agent_id=agent_id,
            project_ids=[project_id], broker_url=broker_url, cli_type=PLANNER_CLI[planner["executor_type"]],
            scope="project", project_dir=folder,
        )
        deadline = asyncio.get_running_loop().time() + PLANNER_TIMEOUT_SEC
        while (diag := sched.get_diagnostic(diag["diag_id"])) and diag["status"] not in ("PASSED", "FAILED"):
            if asyncio.get_running_loop().time() >= deadline:
                return tr("team.timeout")
            await asyncio.sleep(POLL_SEC)
        if not diag or diag["status"] == "FAILED":
            return str(((diag or {}).get("result") or {}).get("summary") or "")

        def remember(state: dict[str, Any]) -> None:
            for agent in state["inventory"]["agents"]:
                if agent["id"] == agent_id:
                    agent.update(brain_id=brain_id, brain_ready=True, brain_scope="project", brain_dir=folder)

        store.mutate(remember)
        # One card per agent: the planner is an executor too and may give itself tasks. Accepting its own work
        # stays off, so the operator approves those.
        sched.update_brain_config(brain_id, allow_self_edit=True)
        sched.set_brain_managed(brain_id, enabled=True, workdir=folder)
        return None

    async def connect_planner(project_id: str, planner: dict[str, Any], node_id: str, home: Path | None) -> str | None:
        """Activate the planner and let the Broker drive it. Returns why it failed, or None.

        It runs in a directory of its own, registered for that directory only, so nothing is written into the user's
        CLI configuration or project; it reads the code from the copy each turn brings. `home` is None on another
        computer, whose Worker chooses the directory.
        """
        agent_id = planner["agent_id"]
        entity = next(a for a in store.get_state()["inventory"]["agents"] if a["id"] == agent_id)
        brain_id = str(entity.get("brain_id") or agent_id)
        brains = {brain["brain_id"]: brain for brain in sched.list_brains()}
        if brain_id in brains and brains[brain_id].get("revoked_at"):  # a revoked identity never works again
            brain_id = next(name for n in range(2, 1000) if (name := f"{brain_id[:28]}-{n}") not in brains)
        known = brains.get(brain_id)
        if known and known["managed"] and known["managed_node_id"] not in (None, node_id):
            sched.stand_down_brain(brain_id)  # its agent is on another computer now
            known = None
        if not (known and known.get("managed") and not known.get("revoked_at")):
            connected = False
            try:
                reason = await activate(project_id, planner, node_id, home, brain_id)
                if reason is not None:
                    return reason
                connected = True
            finally:
                if not connected and home is None:  # its token may be there, or still on the way
                    sched.stand_down_brain(brain_id)
        _publish_canvas_policies(store.get_state(), sched)
        _publish_brain_instructions(store.get_state(), sched)
        return None

    async def finish(job: dict[str, Any], planner: dict[str, Any] | None, node_id: str, root: Path) -> None:
        def fail(key: str, **params: Any) -> None:
            job.update(stage="failed", error=tr(key, **params), error_i18n=msg(key, **params))

        try:
            missing = await wait_online([member["agent_id"] for member in job["members"]])
            if missing:
                fail("team.agents_offline", agents=", ".join(missing))
                return
            if planner is not None:
                job["stage"] = "connecting_planner"
                reason = await connect_planner(
                    job["project_id"], planner, node_id, root / "brains" / planner["agent_id"],
                )
                if reason is not None:
                    fail("team.planner_failed", agent=planner["name"], reason=reason)
                    return
            job["stage"] = "ready"
        except (StateConflictError, LookupError, ValueError, OSError) as exc:
            fail("team.planner_failed", agent=(planner or {}).get("name", ""), reason=str(exc)[:300])
        except Exception as exc:  # noqa: BLE001 - the job must end in a state the operator can see
            logger.exception("Setting up the team of %s failed", job["project_id"])
            fail("team.planner_failed", agent=(planner or {}).get("name", ""), reason=type(exc).__name__)

    @app.put("/api/live/projects/{project_id}/planner")
    async def live_set_planner(project_id: str, body: PlannerRequest) -> dict[str, Any]:
        """Let an agent of the project's team plan, or make a planner a plain executor. A new planner is activated
        before this answers. A run stays with the planner that started it, so one with open runs cannot step back. One on
        another computer that steps back everywhere also loses its token (`sync_brain_projects`)."""
        _require_registered_project(app, project_id)
        if (jobs.get(project_id) or {}).get("stage") in ("starting_agents", "connecting_planner") or project_id in switching:
            raise HTTPException(status_code=409, detail=tr("team.busy"))
        state = store.get_state()
        canvas = governing_team(state, project_id)
        on_canvas = {card["entity_id"] for card in (canvas or {}).get("cards", []) if card["kind"] == "agent"}
        agents = {agent["id"]: agent for agent in state["inventory"]["agents"]}
        entity = agents.get(body.agent_id)
        if canvas is None or entity is None or body.agent_id not in on_canvas:
            raise HTTPException(status_code=404, detail=f"Agent '{body.agent_id}' is not on this project's canvas")
        name = str(entity.get("name") or body.agent_id)

        if not body.plans:
            brain_id = str(entity.get("brain_id") or body.agent_id)
            brains = {brain["brain_id"]: brain for brain in sched.list_brains()}
            if not any(
                agent_id != body.agent_id and agents[agent_id].get("brain_ready")
                and at_work(agents[agent_id].get("brain_id"), brains) and is_brain_agent(agents[agent_id], canvas, set(agents))
                for agent_id in on_canvas & set(agents)
            ):
                raise HTTPException(status_code=409, detail=tr("team.last_planner"))
            if sched.open_runs_of_brain(brain_id):
                raise HTTPException(status_code=409, detail=tr("team.planner_has_runs", agent=name))
            store.mutate(lambda draft: stop_planning(draft, body.agent_id))
            _publish_canvas_policies(store.get_state(), sched)
            _publish_brain_instructions(store.get_state(), sched)
            if brain_id in sched.joined_brains():  # publishing does it, unless a canvas does not compile
                sched.stand_down_brain(brain_id)
            return {"agent_id": body.agent_id, "plans": False}

        node, executor_type, here = planner_place(body.agent_id)
        if refusal := planner_refusal(node, executor_type or (entity.get("provider") or {}).get("type") or "", here=here):
            raise HTTPException(status_code=409, detail=refusal["text"])
        assert node is not None and executor_type is not None
        home = app.state.embedded_worker.config.local_root / "brains" / body.agent_id if here else None
        role = entity.get("role") or "auto"
        edges = {edge["id"] for edge in canvas["edges"]}

        def undo(draft: dict[str, Any]) -> None:
            for agent in draft["inventory"]["agents"]:
                if agent["id"] == body.agent_id:
                    agent["role"] = role
            for item in draft["canvases"]:
                if item["id"] == canvas["id"]:
                    item["edges"] = [
                        edge for edge in item["edges"] if edge["id"] in edges or edge["source"] != body.agent_id
                        or edge["permission"] != "delegate"
                    ]

        switching.add(project_id)
        try:
            store.mutate(lambda draft: let_plan(draft, canvas["id"], body.agent_id))
            try:
                reason = await connect_planner(
                    project_id, {"agent_id": body.agent_id, "name": name, "executor_type": executor_type},
                    node["node_id"], home,
                )
            except (StateConflictError, LookupError, ValueError, OSError) as exc:
                reason = str(exc)[:300]
            if reason is not None:
                store.mutate(undo)
                raise HTTPException(status_code=409, detail=tr("team.planner_failed", agent=name, reason=reason))
        finally:
            switching.discard(project_id)
        return {"agent_id": body.agent_id, "plans": True}

    @app.get("/api/live/projects/{project_id}/team")
    async def live_team(project_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        if not sched.get_project(project_id):
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        return view(project_id)

    @app.post("/api/live/projects/{project_id}/team")
    async def live_set_up_team(project_id: str, body: SetUpTeamRequest | None = None) -> dict[str, Any]:
        """Set the team up. A project whose canvas already has an agent is left alone, except after a failed set-up,
        which this finishes, and for an agent in `agreed`, which joins the others."""
        _require_registered_project(app, project_id)
        previous = jobs.get(project_id)
        if previous and previous["stage"] not in ("ready", "failed"):
            raise HTTPException(status_code=409, detail=tr("team.busy"))
        state = store.get_state()
        existing = governing_team(state, project_id)
        joining = bool(existing) and not (previous and previous["stage"] == "failed")
        if joining and not (body and body.agreed):
            return view(project_id)

        node = local_node()
        if node is None:
            raise HTTPException(status_code=409, detail={"code": "no_node", "message": tr("team.no_node")})
        agreed = frozenset(body.agreed if body else ())
        plan = plan_team(
            sched.with_free_names(node["node_id"], node["discovered_tools"]), node["configured_executors"] or node["executors"],
            include_mock=bool(body and body.include_mock), agreed=agreed,
            executor_only=frozenset(a["id"] for a in state["inventory"]["agents"] if a.get("role") == "worker"),
        )
        if not plan.members:
            raise HTTPException(status_code=409, detail={
                "code": "no_agents", "message": tr("team.no_agents"), "offers": offers(node["discovered_tools"], agreed=agreed),
            })
        if joining:
            present = {card["entity_id"] for card in existing["cards"]}
            members = [m for m in plan.members if m["binary"] in agreed and m["agent_id"] not in present]
            if not members:
                return view(project_id)
        else:
            members = plan.members
        for member in members:
            if not member["configured"]:
                sched.upsert_node_executor(node["node_id"], member)

        project = sched.get_project(project_id)
        if joining:
            canvas_id = existing["id"]
            store.mutate(lambda draft: add_members(draft, canvas_id, project_id, members, node_id=node["node_id"]))
            _publish_canvas_policies(store.get_state(), sched)
            start(project_id, canvas_id, plan, node, None, members)
            return view(project_id)
        if existing:
            canvas_id = existing["id"]
        else:
            source = sched.project_source(project_id) or {}
            entity = project_card_entity(project, path=str(source.get("path") or ""))
            canvas_id = store.mutate(lambda draft: place_team(
                draft, project_id=project_id, project_entity=entity, plan=plan, node_id=node["node_id"],
                task_language=operator_task_language(),
            ))
            _publish_canvas_policies(store.get_state(), sched)

        # The job exists before the first wait, so a second request finds the set-up already running.
        planner = next((member for member in members if member["agent_id"] == plan.planner_id), None)
        job = start(project_id, canvas_id, plan, node, planner, members)
        await find_verification(job, project)
        return view(project_id)

    async def find_verification(job: dict[str, Any], project: dict[str, Any]) -> None:
        if project["config"].get("default_verification_commands"):
            return
        repo = cfg.bare_repos_dir / f"{project['project_id']}.git"
        folders = [item["folder"] for item in sched.source_items(project["project_id"])]
        if folders:
            checks = await asyncio.to_thread(suggest_source_checks, repo, project["integration_commit"], folders)
            if checks:
                job["verification"] = {"command": checks[0]["command"], "source": checks[0]["source"]}
                job["source_checks"] = checks
                sched.set_default_verification_commands(project["project_id"], [check["command"] for check in checks])
        else:
            job["verification"] = found = await asyncio.to_thread(
                read_project_files, repo, project["integration_commit"],
            )
            if found:
                sched.set_default_verification_commands(project["project_id"], [found["command"]])

    @app.post("/api/live/projects/{project_id}/team/copy")
    async def live_copy_team(project_id: str, body: CopyTeamRequest) -> dict[str, Any]:
        """Take over another project's team and the way it works, instead of the automatic team. The agents are the
        same ones, so nothing is started; repeating the request returns what the first one did.

        The check command is not copied: like the automatic team's, it comes from this project's own files.
        """
        _require_registered_project(app, project_id)
        source_id = body.from_project_id
        if source_id == project_id:
            raise HTTPException(status_code=400, detail=tr("team.copy_same"))
        source = sched.get_project(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail=tr("team.copy_missing"))
        previous = jobs.get(project_id)
        if previous and previous["stage"] not in ("ready", "failed"):
            raise HTTPException(status_code=409, detail=tr("team.busy"))
        if previous and (previous.get("copied") or {}).get("from_project_id") == source_id and governing_team(
            store.get_state(), project_id,
        ):
            return view(project_id)

        # Read before the store's lock is taken. An agent exists while a computer has it or it holds a planner's identity.
        brains = {brain["brain_id"]: brain for brain in sched.list_brains()}
        live_brains = {brain_id for brain_id in brains if at_work(brain_id, brains)}
        executors = {
            ex["agent_id"] for node in sched.list_nodes_overview() for ex in [*node["executors"], *node["configured_executors"]]
        }
        usable = {
            agent["id"] for agent in store.get_state()["inventory"]["agents"]
            if (agent.get("agent_id") or agent["id"]) in executors or agent.get("brain_id") in live_brains
        }
        project = sched.get_project(project_id)
        path = str((sched.project_source(project_id) or {}).get("path") or "")

        def place(draft: dict[str, Any]) -> dict[str, Any]:
            if governing_team(draft, project_id):
                raise HTTPException(status_code=409, detail=tr("team.copy_has_team"))
            placed = copy_team(
                draft, from_project_id=source_id, project_id=project_id,
                project_entity=project_card_entity(project, path=path), usable=usable,
                task_language=operator_task_language(),
            )
            if placed is None:  # raising leaves the store as it was
                raise HTTPException(status_code=409, detail=tr("team.copy_no_team", project=source["name"]))
            return placed

        placed = store.mutate(place)
        sched.copy_working_settings(source_id, project_id)
        state = store.get_state()
        _publish_canvas_policies(state, sched)
        canvas = governing_team(state, project_id)
        agents = {agent["id"]: agent for agent in state["inventory"]["agents"]}
        planner_id = next((
            member["agent_id"] for member in placed["members"]
            if agents[member["agent_id"]].get("brain_id") in live_brains
            and is_brain_agent(agents[member["agent_id"]], canvas, set(agents))
        ), None)
        job = jobs[project_id] = {
            "project_id": project_id, "stage": "ready", "canvas_id": placed["canvas_id"], "planner_id": planner_id,
            "members": placed["members"], "verification": None, "error": None,
            "copied": {"from_project_id": source_id, "envs": placed["envs"], "missing": placed["missing"]},
        }
        await find_verification(job, project)
        return view(project_id)
