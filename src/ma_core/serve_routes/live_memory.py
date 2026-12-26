"""F76: `/api/live` routes for memory (`ma_broker/scheduling/memory.py`): the operator's side.

Operator only, behind the serve middleware. A Brain reads notes in its snapshot and writes project notes through
its own two routes (`routes/brain.py`); nothing here is reachable with a Brain token.

- `GET  /api/live/projects/{id}/memory`: the preferences (for all projects) and this project's notes, with limits.
- `POST /api/live/projects/{id}/memory`: add a note to either layer.
- `PATCH /api/live/memory/{note_id}`, `DELETE ...`.
- `POST /api/live/memory/{note_id}/promote`: a project note becomes a preference (also settles a Brain's suggestion).
- `POST /api/live/memory/{note_id}/demote`: a preference becomes a note of the given project.
- `POST /api/live/memory/{note_id}/restore`: take back the last delete or move of a note, for a few minutes.
- `POST /api/live/memory/{note_id}/keep`: decline a Brain's suggestion; the note stays in its project.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StrictStr

from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.memory import MemoryConflict, MemoryInvalid
from ma_core.messages import tr


class AddNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: StrictStr
    text: StrictStr


class EditNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: StrictStr


class DemoteNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: StrictStr


@contextmanager
def _http_errors() -> Iterator[None]:
    try:
        yield
    except MemoryConflict as exc:
        raise HTTPException(status_code=409, detail=tr(exc.key, **exc.params)) from exc
    except MemoryInvalid as exc:
        status = 404 if exc.key == "memory.not_found" else 400
        raise HTTPException(status_code=status, detail=tr(exc.key, **exc.params)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def register_live_memory_routes(app: FastAPI, *, sched: BrokerScheduler) -> None:
    @app.get("/api/live/projects/{project_id}/memory")
    async def live_memory(project_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        with _http_errors():
            return sched.memory_overview(project_id)

    @app.post("/api/live/projects/{project_id}/memory")
    async def live_add_note(project_id: str, body: AddNoteRequest) -> dict[str, Any]:
        with _http_errors():
            return sched.add_memory_note(scope=body.scope, text=body.text, project_id=project_id)

    @app.patch("/api/live/memory/{note_id}")
    async def live_edit_note(note_id: str, body: EditNoteRequest) -> dict[str, Any]:
        with _http_errors():
            return sched.update_memory_note(note_id, body.text)

    @app.delete("/api/live/memory/{note_id}")
    async def live_delete_note(note_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.delete_memory_note(note_id)

    @app.post("/api/live/memory/{note_id}/promote")
    async def live_promote_note(note_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.move_memory_note(note_id, scope="service")

    @app.post("/api/live/memory/{note_id}/demote")
    async def live_demote_note(note_id: str, body: DemoteNoteRequest) -> dict[str, Any]:
        with _http_errors():
            return sched.move_memory_note(note_id, scope="project", project_id=body.project_id)

    @app.post("/api/live/memory/{note_id}/restore")
    async def live_restore_note(note_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.restore_memory_note(note_id)

    @app.post("/api/live/memory/{note_id}/keep")
    async def live_keep_note(note_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.decline_memory_suggestion(note_id)
