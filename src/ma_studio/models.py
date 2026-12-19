"""Studio topology state (blank by default) and its JSON persistence."""

from __future__ import annotations

import copy
import json
import re
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from ma_core.instruction_files import TASK_LANGUAGES


# `ma serve` passes <data-dir>/studio_state.json; this default matches BrokerConfig's default data dir.
STATE_FILE = Path.home() / ".ma" / "broker" / "studio_state.json"
SCHEMA_VERSION = "1.3"

# Placeholders older Studio versions wrote into new cards: exact text, or the node-hub one-liner with its node and
# agent ids. Anything the user edited no longer matches and is kept. On load, an empty string follows the Agent role
# (ma_studio.agent_prompts). Projects and envs get "".
LEGACY_DEFAULT_PROMPTS = frozenset({
    "请在此说明项目架构、核心命令与禁止修改区域。",
    "请在此配置该 Agent 的职责、能力特长与行为边界。",
    "请在此填写该环境的工具链、目录布局与安全约束。",
})
_LEGACY_AGENT_PROMPT_RE = re.compile(r"你是挂载在节点 \S+ 上的 Agent \S+。\n- 仅在分配的隔离 Worktree 内读写代码并遵守任务边界。")


def is_legacy_default_prompt(text: object) -> bool:
    if not isinstance(text, str) or not text:
        return False
    return text in LEGACY_DEFAULT_PROMPTS or bool(_LEGACY_AGENT_PROMPT_RE.fullmatch(text))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def build_empty_state() -> dict[str, Any]:
    """A blank workspace: one empty canvas, no cards or edges."""
    return {
        "schema_version": SCHEMA_VERSION,
        "active_canvas_id": "canvas-default",
        # F61: project ID -> the canvas that governs it. Kept by the store (`resolve_project_canvases`).
        "project_canvas": {},
        "inventory": {
            "agents": [],
            "projects": [],
            "envs": [],
        },
        "canvases": [
            {
                "id": "canvas-default",
                # English: the server does not know the interface language. Studio renames a canvas nobody has
                # touched to its language's default (core.js: localizeUntouchedCanvasName).
                "name": "Main Canvas",
                "description": "",
                "cards": [],
                "edges": [],
            }
        ],
    }


def canvases_by_project(state: dict[str, Any]) -> dict[str, list[str]]:
    """Each project's canvases (those holding a card of it), in canvas order. Keys are Broker project IDs."""
    projects = {
        entity.get("id"): entity.get("project_id")
        for entity in (state.get("inventory") or {}).get("projects") or [] if isinstance(entity, dict)
    }
    placed: dict[str, list[str]] = {}
    for canvas in state.get("canvases") or []:
        if not isinstance(canvas, dict) or not canvas.get("id"):
            continue
        for card in canvas.get("cards") or []:
            project_id = projects.get(card.get("entity_id")) if isinstance(card, dict) and card.get("kind") == "project" else None
            if isinstance(project_id, str) and project_id and canvas["id"] not in placed.setdefault(project_id, []):
                placed[project_id].append(canvas["id"])
    return placed


def resolve_project_canvases(state: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, str | None]:
    """The canvas that governs each placed project (F61): permissions are compiled from that canvas only.

    `previous` is the mapping so far (default: the state's own `project_canvas`). For each project on a canvas:
    - the recorded canvas stays while it still holds the project (so a copy never takes a project over);
    - on exactly one canvas, that canvas governs;
    - on several with nothing recorded (a state saved before F61, or a project first placed on several at once),
      the first in canvas order: copies are appended, so that is the original;
    - on several when the recorded canvas was deleted or lost the project, none (`None`): the project's
      permissions are withdrawn until the operator chooses.
    A project on no canvas has no entry.
    """
    recorded = state.get("project_canvas") if previous is None else previous
    recorded = recorded if isinstance(recorded, dict) else {}
    resolved: dict[str, str | None] = {}
    for project_id, canvas_ids in canvases_by_project(state).items():
        if recorded.get(project_id) in canvas_ids:
            resolved[project_id] = recorded[project_id]
        elif len(canvas_ids) == 1 or project_id not in recorded:
            resolved[project_id] = canvas_ids[0]
        else:
            resolved[project_id] = None
    return resolved


class StudioStateError(ValueError):
    """A posted Studio state has an invalid field."""


@lru_cache(maxsize=1)
def _state_validator():
    from jsonschema import Draft202012Validator

    from ma_core.schemas import load_schema

    # The export schema also constrains layout, presets and extension fields. Saves
    # only need the types consumed by prompt resolution and canvas compilation.
    schema = load_schema("topology-studio.schema.json")
    fields = {
        "inventory", "agents", "projects", "envs", "canvases", "active_canvas_id",
        "cards", "edges", "id", "entity_id", "kind", "name", "project_id", "agent_id",
        "provider", "connector", "type", "base_prompt", "canvas_prompt_override",
        "protected_branches", "source", "target", "permission", "direction",
    }

    def shape(node: dict[str, Any]) -> dict[str, Any]:
        if "$ref" in node:
            node = schema["$defs"][node["$ref"].split("/")[-1]]
        result = {"type": node["type"]}
        if "items" in node:
            result["items"] = shape(node["items"])
        if "properties" in node:
            result["properties"] = {k: shape(v) for k, v in node["properties"].items() if k in fields}
        return result

    state = shape(schema)
    state["required"] = ["inventory", "canvases"]
    inventory = state["properties"]["inventory"]
    inventory["required"] = schema["properties"]["inventory"]["required"]
    inventory["properties"]["projects"]["items"]["properties"]["task_language"] = {"enum": ["", *TASK_LANGUAGES]}
    return Draft202012Validator(state)


def _validate_state(state: dict[str, Any]) -> None:
    error = next(_state_validator().iter_errors(state), None)
    if error is None:
        return
    path = ".".join(map(str, error.path)) or "state"
    if error.validator == "required":
        raise StudioStateError(f"{path}: {error.message}")
    if error.validator == "enum":
        raise StudioStateError(f"{path} must be zh-CN, en or empty")
    raise StudioStateError(f"{path} must be of type {error.validator_value}")


class StudioRevisionConflict(Exception):
    def __init__(self, revision: int) -> None:
        super().__init__("Canvas was modified. Reload before saving.")
        self.revision = revision


class StudioStore:
    """Thread-safe JSON-backed state store for Visual Topology Studio."""

    def __init__(self, state_file: Path = STATE_FILE) -> None:
        self.state_file = state_file
        self._lock = threading.RLock()
        self._state = self._load_or_init()

    def _load_or_init(self) -> dict[str, Any]:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if self.state_file.exists():
            try:
                loaded = json.loads(self.state_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
            else:
                if isinstance(loaded, dict):
                    return self._upgrade_loaded_state(loaded)
        state = build_empty_state()
        state["revision"] = 1
        self._save_unlocked(state)
        return state

    def _upgrade_loaded_state(self, state: dict[str, Any]) -> dict[str, Any]:
        from ma_studio.agent_prompts import upgrade_legacy_prompts  # imports the compiler; keep it lazy

        try:
            upgraded = upgrade_legacy_prompts(state)
        except (KeyError, TypeError, AttributeError, OSError, RuntimeError):
            upgraded = False
        # F61: a state saved before projects had a governing canvas gets the default rules.
        project_canvas = resolve_project_canvases(state)
        if state.get("project_canvas") != project_canvas:
            state["project_canvas"] = project_canvas
            upgraded = True
        revision = state.get("revision")
        if type(revision) is not int or revision < 1:
            state["revision"] = 1
        elif upgraded:
            state["revision"] = revision + 1
        else:
            return state
        self._save_unlocked(state)
        return state

    def _save_unlocked(self, state: dict[str, Any]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_file.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(self.state_file)

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def get_revision(self) -> int:
        with self._lock:
            return self._state["revision"]

    def _commit_unlocked(self, state: dict[str, Any]) -> None:
        state["project_canvas"] = resolve_project_canvases(state)
        state["revision"] = self._state["revision"] + 1
        self._save_unlocked(state)
        self._state = state

    def replace_state(
        self, new_state: dict[str, Any], *, base_revision: int | None = None,
        check: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Save a whole new state. `check(current, new)` runs on a valid state under the lock and may refuse it.

        `project_canvas` (F61) is not taken from `new_state`: a save keeps the governing canvases the store has and
        only repairs them against the new canvases, so no client, old or new, changes them by saving. Changing one
        is `set_project_canvas`. `check` sees the new state with the repaired mapping.
        """
        with self._lock:
            if base_revision is not None and base_revision != self._state["revision"]:
                raise StudioRevisionConflict(self._state["revision"])
            from ma_studio.agent_prompts import upgrade_legacy_prompts

            _validate_state(new_state)
            state = copy.deepcopy(new_state)
            state["project_canvas"] = resolve_project_canvases(state, self._state.get("project_canvas"))
            if check is not None:
                check(copy.deepcopy(self._state), state)
            upgrade_legacy_prompts(state, agents_only=True)
            state["schema_version"] = SCHEMA_VERSION
            self._commit_unlocked(state)
            return copy.deepcopy(self._state)

    def set_project_canvas(self, project_id: str, canvas_id: str) -> dict[str, Any]:
        """Make `canvas_id` the governing canvas of the project (F61). The canvas must hold a card of the project."""
        with self._lock:
            if canvas_id not in canvases_by_project(self._state).get(project_id, ()):
                raise StudioStateError(f"Canvas '{canvas_id}' does not hold project '{project_id}'")
            state = copy.deepcopy(self._state)
            state["project_canvas"] = {**state.get("project_canvas", {}), project_id: canvas_id}
            self._commit_unlocked(state)
            return copy.deepcopy(self._state)

    def reset_empty(self) -> dict[str, Any]:
        with self._lock:
            self._commit_unlocked(build_empty_state())
            return copy.deepcopy(self._state)

    def mutate(self, fn):
        with self._lock:
            state = copy.deepcopy(self._state)
            result = fn(state)
            self._commit_unlocked(state)
            return result
