"""`/api/live/.../message-files` (F84): what the operator adds to a message. Operator only, like every `/api/live` route.

The body of an upload is the file itself, so it is measured while it arrives. A picture is one by its content and is served
as one; anything else, SVG and web pages among them, is only ever downloaded.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.requests import ClientDisconnect

from ma_broker.scheduler import BrokerScheduler, StateConflictError
from ma_broker.scheduling.message_files import FileTooLarge
from ma_core.file_preview import file_headers
from ma_core.messages import tr


def register_message_file_routes(app: FastAPI, *, sched: BrokerScheduler) -> None:
    @app.post("/api/live/projects/{project_id}/message-files")
    async def live_add_message_file(project_id: str, name: str, request: Request) -> dict[str, Any]:
        try:
            return await sched.store_message_file(project_id, name, request.stream())
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileTooLarge as exc:
            # The rest of the body is still on its way; what is left of this connection is not a request.
            raise HTTPException(status_code=413, detail=str(exc), headers={"Connection": "close"}) from exc
        except ClientDisconnect as exc:
            raise HTTPException(status_code=400, detail="The upload broke off") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/live/message-files/{file_id}")
    async def live_drop_message_file(file_id: str) -> dict[str, Any]:
        try:
            sched.drop_unsent_file(file_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"file_id": file_id}

    @app.get("/api/live/message-files/{file_id}")
    async def live_message_file(file_id: str, download: bool = False) -> FileResponse:
        try:
            row = sched.message_file(file_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        path = sched.message_file_path(row)
        if not path.is_file():
            raise HTTPException(status_code=404, detail=tr("files.gone"))
        shown = row["kind"] == "picture" and not download
        return FileResponse(path, media_type=row["media_type"] if shown else "application/octet-stream", headers={
            **file_headers("picture"),
            "Cache-Control": "private, max-age=3600",  # an ID never gets another content
            "Content-Disposition": f"{'inline' if shown else 'attachment'}; filename*=UTF-8''{quote(row['name'], safe='')}",
        })
