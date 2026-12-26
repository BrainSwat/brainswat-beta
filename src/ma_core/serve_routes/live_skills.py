"""F90: `/api/live` routes of the skills page (`ma_broker/scheduling/skills.py`, `ma_core/skills.py`). Operator only.

- `GET  /api/live/projects/{id}/skills`: the agents, the skills that were added with their ticks, and those the CLIs find
  by themselves with who reads them.
- `POST /api/live/projects/{id}/skills/look`: read a folder, a Git address or one of the found ones. Adds nothing.
- `GET  /api/live/projects/{id}/skills/files/{hash}`: every file of a skill that was looked at or added.
- `POST /api/live/projects/{id}/skills`: add what was looked at, by its hash.
- `PUT  .../skills/{skill_id}/agents/{agent_id}`: a tick. `DELETE .../skills/{skill_id}`.
- `POST .../skills/{skill_id}/check`: read its source again and say what is different; `.../replace` takes that version.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import tempfile
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.source_places import PlaceError, fetch_commits, inspect_place, parse_place
from ma_core.config import BrokerConfig
from ma_core.messages import tr
from ma_core.serve_routes._support import _require_registered_project
from ma_core.skills import (
    HANDED_TO, HOME_FOLDERS, PROJECT_FOLDERS, SKILLS_CAPABILITY, Files, Found, SkillRefused, describe, finds, place_name,
    read_commit, read_folder,
)
from ma_studio.auto_team import governing_team
from ma_studio.models import StudioStore
from ma_studio.sync_engine import is_brain_agent

FETCH_SEC = 300.0
KEPT_LOOKS = 120
TURN_CLIS = {"claude_code", "codex", "agy", "dsh"}


class LookRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["folder", "git", "home", "project"]
    place: StrictStr


class AddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hash: StrictStr
    agents: list[StrictStr] = []


class TickRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: StrictBool


class ReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hash: StrictStr


@contextmanager
def _http_errors() -> Iterator[None]:
    try:
        yield
    except (SkillRefused, PlaceError) as exc:
        gone = exc.i18n["key"] in ("skills.gone", "skills.look_again")
        raise HTTPException(status_code=404 if gone else 400, detail=exc.words()) from exc


def _cli(entity: dict[str, Any], executor: dict[str, Any] | None) -> str:
    kind = str((executor or {}).get("executor_type") or (entity.get("provider") or {}).get("type") or "")
    if kind != "acp":
        return kind
    names = " ".join(str(entity.get(key) or "") for key in ("id", "name", "agent_id")).lower()  # as the app's `productOf`
    return next((cli for cli, sign in (("opencode", "opencode"), ("workbuddy", r"workbuddy|codebuddy")) if re.search(sign, names)), "acp")


def _git_bytes(bare: Path) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    return lambda *args: subprocess.run(
        ["git", "--no-replace-objects", "--git-dir", str(bare), *args], capture_output=True, check=False,
        stdin=subprocess.DEVNULL, timeout=60,
    )


def register_live_skill_routes(
    app: FastAPI, *, cfg: BrokerConfig, store: StudioStore, sched: BrokerScheduler,
    get_embedded_node_id: Callable[[], str | None],
) -> None:
    looks: OrderedDict[str, tuple[Files, dict[str, Any]]] = OrderedDict()  # what the operator was shown and may add

    def keep(files: Files, source: dict[str, Any], digest: str) -> None:
        looks[digest] = (files, source)
        looks.move_to_end(digest)
        while len(looks) > KEPT_LOOKS:
            looks.popitem(last=False)

    def looked_at(digest: str) -> tuple[Files, dict[str, Any]]:
        if digest not in looks:
            raise SkillRefused("skills.look_again")
        return looks[digest]

    def team(project_id: str) -> list[dict[str, Any]]:
        """The agents on the project's canvas, and for each whether it can be given skills (`why` not)."""
        state = store.get_state()
        canvas = governing_team(state, project_id)
        if canvas is None:
            return []
        entities = {item["id"]: item for item in state["inventory"]["agents"]}
        places = {
            executor["agent_id"]: (worker, executor)
            for worker in sched.list_workers(include_offline=True) for executor in worker["executors"]
        }
        brains = {brain["brain_id"]: brain for brain in sched.list_brains()}
        here = get_embedded_node_id()
        found = []
        for card in canvas["cards"]:
            entity = entities.get(card["entity_id"]) if card["kind"] == "agent" else None
            if entity is None:
                continue
            agent_id = entity.get("agent_id") or entity["id"]
            worker, executor = places.get(agent_id, ({}, None))
            cli, planner = _cli(entity, executor), is_brain_agent(entity, canvas, set(entities))
            brain = brains.get(entity.get("brain_id") or "", {})
            why = None
            if cli not in HANDED_TO:
                why = "cli"
            elif worker and SKILLS_CAPABILITY not in (worker.get("worker_capabilities") or []):
                why = "old"
            elif planner and brain.get("managed") and not brain.get("turn_executor"):
                why = "window"
            elif planner and cli == "codex" and not _own_folder(brain.get("managed_workdir")):
                why = "folder"
            found.append({
                "agent_id": agent_id, "name": entity.get("name") or agent_id, "cli": cli, "planner": planner, "why": why,
                "here": not worker or worker["node_id"] == here,
            })
        return found

    def _own_folder(workdir: str | None) -> bool:
        """A planner's folder that BrainSwat made: always so on another computer, which names none."""
        worker = getattr(app.state, "embedded_worker", None)
        return not workdir or worker is None or Path(workdir).is_relative_to(worker.config.local_root / "brains")

    def reads(agents: list[dict[str, Any]], folder: str, *, in_home: bool) -> dict[str, bool | None]:
        return {
            agent["agent_id"]: False if in_home and not agent["here"]
            else finds(agent["cli"], folder, in_home=in_home, planner=agent["planner"])
            for agent in agents
        }

    def in_project(project_id: str) -> tuple[str, Found]:
        project = sched.get_project(project_id)
        commit = (project or {}).get("integration_commit")
        bare = cfg.bare_repos_dir / f"{project_id}.git"
        return (commit, read_commit(_git_bytes(bare), commit, PROJECT_FOLDERS)) if commit and bare.is_dir() else ("", {})

    def found_ones(project_id: str, agents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        listed = []
        places: list[tuple[str, str, Found]] = []
        try:
            _, inside = in_project(project_id)
        except (SkillRefused, subprocess.TimeoutExpired):
            inside = {}
        for base in PROJECT_FOLDERS:
            places.append(("project", base, {path: files for path, files in inside.items() if path.startswith(f"{base}/")}))
        for base in HOME_FOLDERS:
            folder = Path.home() / base
            here: Found = {}
            # Folders that begin with a dot are the CLI's own: its built-in skills, and its waste bin. The others are read
            # one by one, since the CLIs follow a link that stands here.
            for child in sorted(folder.iterdir()) if folder.is_dir() else []:
                if child.is_dir() and child.name[0] != ".":
                    try:
                        here |= {"/".join(filter(None, (base, child.name, path))): files for path, files in read_folder(child).items()}
                    except SkillRefused as exc:
                        here[f"{base}/{child.name}"] = exc
            places.append(("home", base, here))
        for kind, base, skills in places:
            readers = reads(agents, base, in_home=kind == "home")
            for path, files in skills.items():
                name, item = path.rsplit("/", 1)[-1], None
                if not isinstance(files, SkillRefused):
                    try:
                        about = describe(files, path)
                        name, item = about["name"], {"description": about["description"], "scripts": any(f["script"] for f in about["files"])}
                    except SkillRefused as exc:
                        files = exc
                listed.append({
                    "kind": kind, "place": path, "name": name, "agents": readers,
                    **(item or {"description": files.words() if isinstance(files, SkillRefused) else "", "scripts": False, "broken": True}),
                })
        return listed

    def read_source(source: dict[str, Any], project_id: str) -> tuple[dict[str, Any], Found]:
        """The skills at a source now, and what is written down about it: a Git source gets its branch and commit."""
        if source["kind"] == "git":
            with tempfile.TemporaryDirectory(prefix="skills-", dir=_scratch(), ignore_cleanup_errors=True) as scratch:
                bare = Path(scratch) / "look.git"
                subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True, timeout=60)
                place = inspect_place(sched, source["url"], source.get("branch"))
                if place["kind"] != "git_url":
                    raise PlaceError("sources.bad_place")
                commit = fetch_commits(sched, place, bare, "refs/heads/look", timeout=FETCH_SEC)
                return ({"kind": "git", "url": place["url"], "branch": place["branch"], "commit": commit},
                        read_commit(_git_bytes(bare), commit))
        if source["kind"] == "project":
            commit, inside = in_project(project_id)
            return {"kind": "project", "commit": commit}, inside
        return {"kind": "folder", "path": source["path"]}, read_folder(Path(source["path"]))

    def _scratch() -> str:
        folder = cfg.data_dir / "scratch"
        folder.mkdir(parents=True, exist_ok=True)
        return str(folder)

    def look(body: LookRequest, project_id: str) -> dict[str, Any]:
        only = None
        if body.kind == "git":
            place = parse_place(body.place)
            if "url" not in place:
                raise PlaceError("sources.bad_place")
            source = {"kind": "git", "url": place["url"]}
        elif body.kind == "project":
            source, only = {"kind": "project"}, body.place
        elif body.kind == "home":
            if not any(body.place.startswith(f"{base}/") for base in HOME_FOLDERS) or ".." in body.place.split("/"):
                raise SkillRefused("skills.none")
            source = {"kind": "folder", "path": str(Path.home() / body.place)}
        else:
            path = Path(body.place.strip()).expanduser()
            if not path.is_absolute():
                raise SkillRefused("skills.no_folder", path=body.place[:300])
            source = {"kind": "folder", "path": str(path)}
        source, found = read_source(source, project_id)
        listed = []
        for folder, files in found.items():
            if only is not None and folder != only:
                continue
            try:
                if isinstance(files, SkillRefused):
                    raise files
                origin = {**source, "folder": folder}
                about = describe(files, place_name(origin))
                keep(files, origin, about["hash"])
                listed.append({**about, "files": [{**file, "text": None} for file in about["files"]]})
            except SkillRefused as exc:
                listed.append({"folder": folder, "error": exc.words()})
        if not listed:
            raise SkillRefused("skills.none")
        return {"source": source, "skills": listed}

    def files_of(project_id: str, digest: str) -> Files:
        if digest in looks:
            return looks[digest][0]
        if not any(skill["hash"] == digest for skill in sched.project_skills(project_id)):
            raise SkillRefused("skills.look_again")
        return sched.skill_files(digest)

    def check(project_id: str, skill: dict[str, Any]) -> dict[str, Any]:
        """What is different at the source now. Nothing of it is used before the operator takes it."""
        source, found = read_source(skill["source"], project_id)
        new = found.get(skill["source"].get("folder") or "")
        if new is None:
            raise SkillRefused("skills.moved")
        if isinstance(new, SkillRefused):
            raise new
        about, old = describe(new, place_name(skill["source"])), sched.skill_files(skill["hash"])
        if about["hash"] == skill["hash"]:
            return {"hash": skill["hash"], "files": []}
        keep(new, {**source, "folder": skill["source"].get("folder") or ""}, about["hash"])
        before = {file["path"]: file for file in describe(old, skill["name"])["files"]}
        after = {file["path"]: file for file in about["files"]}
        return {"hash": about["hash"], "files": [
            {"path": path, "was": before.get(path), "now": after.get(path)}
            for path in sorted({*before, *after}, key=lambda path: (path != "SKILL.md", path)) if old.get(path) != new.get(path)
        ]}

    def can_have(project_id: str, agents: list[str]) -> None:
        able = {agent["agent_id"]: agent for agent in team(project_id)}
        for agent_id in agents:
            if agent_id not in able or able[agent_id]["why"]:
                raise SkillRefused("skills.not_for", agent=able.get(agent_id, {}).get("name", agent_id))

    @app.get("/api/live/projects/{project_id}/skills")
    async def live_skills(project_id: str, response: Response) -> dict[str, Any]:
        _require_registered_project(app, project_id)
        response.headers["Cache-Control"] = "no-store"
        agents = team(project_id)
        added = sched.project_skills(project_id)

        def with_scripts() -> list[dict[str, Any]]:
            listed = []
            for skill in added:
                try:
                    files = describe(sched.skill_files(skill["hash"]), skill["name"])["files"]
                    listed.append({**skill, "scripts": any(file["script"] for file in files)})
                except SkillRefused as exc:
                    listed.append({**skill, "scripts": False, "broken": True, "description": exc.words()})
            return listed

        return {
            "agents": agents, "added": await asyncio.to_thread(with_scripts),
            "found": await asyncio.to_thread(found_ones, project_id, agents),
        }

    @app.post("/api/live/projects/{project_id}/skills/look")
    async def live_look_at_skills(project_id: str, body: LookRequest) -> dict[str, Any]:
        _require_registered_project(app, project_id)
        with _http_errors():
            return await asyncio.to_thread(look, body, project_id)

    @app.get("/api/live/projects/{project_id}/skills/files/{digest}")
    async def live_skill_files(project_id: str, digest: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        with _http_errors():
            return describe(files_of(project_id, digest), "skill")

    @app.post("/api/live/projects/{project_id}/skills")
    async def live_add_skill(project_id: str, body: AddRequest) -> dict[str, Any]:
        _require_registered_project(app, project_id)
        with _http_errors():
            files, source = looked_at(body.hash)
            can_have(project_id, body.agents)
            return sched.add_skill(project_id, files, source, body.agents)

    @app.put("/api/live/projects/{project_id}/skills/{skill_id}/agents/{agent_id}")
    async def live_tick_skill(project_id: str, skill_id: str, agent_id: str, body: TickRequest) -> dict[str, Any]:
        with _http_errors():
            if body.on:
                can_have(project_id, [agent_id])
            return sched.tick_skill(project_id, skill_id, agent_id, body.on)

    @app.delete("/api/live/projects/{project_id}/skills/{skill_id}")
    async def live_remove_skill(project_id: str, skill_id: str) -> dict[str, Any]:
        with _http_errors():
            skill = sched.project_skill(project_id, skill_id)
            try:  # kept at hand, so that adding its hash again takes the removal back
                keep(sched.skill_files(skill["hash"]), skill["source"], skill["hash"])
            except SkillRefused:
                pass
            sched.remove_skill(project_id, skill_id)
            return {"hash": skill["hash"], "agents": skill["agents"]}

    @app.post("/api/live/projects/{project_id}/skills/{skill_id}/check")
    async def live_check_skill(project_id: str, skill_id: str) -> dict[str, Any]:
        with _http_errors():
            return await asyncio.to_thread(check, project_id, sched.project_skill(project_id, skill_id))

    @app.post("/api/live/projects/{project_id}/skills/{skill_id}/replace")
    async def live_replace_skill(project_id: str, skill_id: str, body: ReplaceRequest) -> dict[str, Any]:
        with _http_errors():
            files, source = looked_at(body.hash)
            return sched.replace_skill(project_id, skill_id, files, source)
