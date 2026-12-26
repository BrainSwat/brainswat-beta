"""F54 conversation routes (docs/14 §5): the operator's conversations with a Brain, their messages, runs and feed.

All live under `/api/live/*`, so the operator token gate in `bswat serve` covers them.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Iterator

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from ma_broker.scheduler import BrokerScheduler, PolicyViolationError, StateConflictError
from ma_core.serve_routes._support import _publish_canvas_policies, _require_registered_project
from ma_studio.models import StudioStore, canvases_by_project

logger = logging.getLogger(__name__)


class CreateConversationRequest(BaseModel):
    project_id: str
    brain_id: str  # a Brain ID, or the canvas agent ID of a Brain (resolved as in run creation)
    title: str | None = None
    autonomy: str | None = None
    # F61: the canvas the operator is on. It must govern the project; omitted, the governing canvas is recorded.
    canvas_id: str | None = None


class UpdateConversationRequest(BaseModel):
    title: str | None = None
    autonomy: str | None = None
    reset_session: bool = False
    # Agents the conversation's runs may use, and their default verification; [] restores the default.
    allowed_agents: list[str] | None = None
    verification: list[dict[str, Any]] | None = None
    brain_id: str | None = None  # another planner for it from now on: a Brain ID or its canvas agent ID


class ConversationMessageRequest(BaseModel):
    text: str
    brain_id: str | None = None  # the planner this message goes to: another one takes the conversation over with it
    file_ids: list[str] = []  # uploads that go along (F84, `live_message_files.py`)


class StartConversationRunRequest(BaseModel):
    goal: str = ""  # may be empty when `from_message_id` names a Brain proposal: its goal is the default
    title: str | None = None
    autonomy: str | None = None
    from_message_id: str | None = None
    auto_merge_low_risk: bool = False  # as in `POST /api/live/runs`: the dispatch window's option


class DispatchConversationTaskRequest(BaseModel):
    agent_id: str
    text: str
    idempotency_key: str  # the same for every try of one message: a second one returns the first one's task
    allow_empty_verification: bool = False
    permission_level: str | None = None  # picked by hand, which allows it for this task
    accept_gaps: bool = False
    brain_id: str | None = None  # as in a message: the planner that reviews the result


@contextmanager
def _http_errors() -> Iterator[None]:
    try:
        yield
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StateConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PolicyViolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _resolve_brain_id(store: StudioStore, value: str) -> str:
    """A canvas agent ID maps to the Brain it was bound to; any other value is taken as a Brain ID."""
    value = value.strip()
    agents = store.get_state().get("inventory", {}).get("agents", [])
    agent = next((agent for agent in agents if agent.get("id") == value), {})
    return agent.get("brain_id") or value


def register_live_conversation_routes(app: FastAPI, *, store: StudioStore, sched: BrokerScheduler) -> None:
    def with_brain_id(body: BaseModel) -> dict[str, Any]:
        fields = body.model_dump()
        return {**fields, "brain_id": _resolve_brain_id(store, fields["brain_id"]) if fields["brain_id"] else None}

    @app.get("/api/live/conversations")
    async def live_list_conversations(
        project_id: str, include_archived: bool = False, canvas_id: str | None = None,
    ) -> dict[str, Any]:
        """Conversations and earlier runs of a project, most recent activity first, each with its derived state.

        F61: `canvas_id` keeps those created on that canvas (ones with no canvas recorded are listed with the
        project's governing canvas). Each carries `canvas_id`, `governing_canvas_id` and `read_only`.
        """
        return {"conversations": sched.list_conversations(
            project_id, include_archived=include_archived, canvas_id=canvas_id or None,
        )}

    @app.post("/api/live/conversations")
    async def live_create_conversation(body: CreateConversationRequest) -> dict[str, Any]:
        if body.canvas_id is not None and body.canvas_id not in canvases_by_project(store.get_state()).get(body.project_id, ()):
            raise HTTPException(
                status_code=400, detail=f"Canvas '{body.canvas_id}' does not hold project '{body.project_id}'",
            )
        with _http_errors():
            return sched.create_conversation(**{**body.model_dump(), "brain_id": _resolve_brain_id(store, body.brain_id)})

    @app.get("/api/live/conversations/{conversation_id}")
    async def live_get_conversation(conversation_id: str) -> dict[str, Any]:
        view = sched.get_conversation(conversation_id)
        if view is None:
            raise HTTPException(status_code=404, detail=f"Conversation '{conversation_id}' not found")
        return view

    @app.patch("/api/live/conversations/{conversation_id}")
    async def live_update_conversation(conversation_id: str, body: UpdateConversationRequest) -> dict[str, Any]:
        """Rename it, change its autonomy or reset its Brain session; only the operator can (no Brain route)."""
        with _http_errors():
            return sched.update_conversation(conversation_id, **with_brain_id(body))

    @app.post("/api/live/conversations/{conversation_id}/archive")
    async def live_archive_conversation(conversation_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.archive_conversation(conversation_id)

    @app.post("/api/live/conversations/{conversation_id}/unarchive")
    async def live_unarchive_conversation(conversation_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.unarchive_conversation(conversation_id)

    @app.post("/api/live/projects/{project_id}/conversations/archive-done")
    async def live_archive_done_conversations(project_id: str) -> dict[str, Any]:
        """U39: archive every finished conversation of the project; ones with an unread Brain reply stay."""
        with _http_errors():
            return sched.archive_done_conversations(project_id)

    @app.post("/api/live/conversations/{conversation_id}/messages")
    async def live_post_conversation_message(conversation_id: str, body: ConversationMessageRequest) -> dict[str, Any]:
        """With the `brain_id` of another planner, the conversation goes to it and the message is stored in one step:
        when either is refused, nothing changes."""
        with _http_errors():
            return sched.post_conversation_message(conversation_id, **with_brain_id(body))

    @app.post("/api/live/conversations/{conversation_id}/stop-turn")
    async def live_stop_conversation_turn(conversation_id: str) -> dict[str, Any]:
        """F86: end the planner's current answer; its batch goes on. `state` says what became of it."""
        with _http_errors():
            return sched.stop_conversation_turn(conversation_id)

    def sync_canvas(conversation_id: str) -> None:
        view = sched.get_conversation(conversation_id)
        if view is not None and not view["legacy"] and not view["archived_at"]:
            _require_registered_project(app, view["project_id"])
            # As in run creation (`POST /api/live/runs`): dispatch follows the current canvas topology; when the
            # canvas cannot be synced, the Broker's existing policy stays in force.
            try:
                _publish_canvas_policies(store.get_state(), sched, only_project_id=view["project_id"])
            except Exception:
                logger.debug("Could not sync the canvas policy for project %s", view["project_id"], exc_info=True)

    @app.post("/api/live/conversations/{conversation_id}/start")
    async def live_start_conversation_run(conversation_id: str, body: StartConversationRunRequest) -> dict[str, Any]:
        sync_canvas(conversation_id)
        with _http_errors():
            return sched.start_conversation_run(conversation_id, **body.model_dump())

    @app.post("/api/live/conversations/{conversation_id}/dispatch")
    async def live_dispatch_conversation_task(
        conversation_id: str, body: DispatchConversationTaskRequest,
    ) -> dict[str, Any]:
        """Hand one task to one agent without asking the planner for a plan; the planner reviews the result."""
        sync_canvas(conversation_id)
        with _http_errors():
            return sched.dispatch_conversation_task(conversation_id, **with_brain_id(body))

    @app.get("/api/live/conversations/{conversation_id}/feed")
    async def live_conversation_feed(conversation_id: str, after_seq: int = 0, limit: int = 200) -> dict[str, Any]:
        """Cards after `after_seq` plus the current state; pass `next_seq` back as `after_seq` for what follows."""
        with _http_errors():
            return sched.conversation_feed(conversation_id, after_seq=after_seq, limit=limit)
