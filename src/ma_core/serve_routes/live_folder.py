"""A project's folder on this computer, and opening it in the file manager.

- `GET  /api/live/projects/{id}/folder`: where the code came from, and whether this browser can have it opened.
- `POST /api/live/projects/{id}/folder/open`: open it.
- `POST /api/live/projects/{id}/folder/edit`: open one file of it, `{path, oid?}`, in the editor `GET` names
  (`editor`). `oid` is what the page shows; the answer says whether the folder has the `same`.

The folder is the one the Broker recorded when it imported the code, never a Studio card's path or one in a request.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ma_broker.scheduler import BrokerScheduler
from ma_core import folder_launch
from ma_core.messages import tr
from ma_core.operator_auth import same_computer, same_origin
from ma_core.serve_routes._support import _windows_desktop_name


class EditBody(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    oid: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")


def _name(editor: str) -> str:
    return tr("folder.notepad") if editor == folder_launch.NOTEPAD else editor


def _is_blob(path: str, oid: str) -> bool | None:
    """Whether the file holds that blob, also where Git wrote it out with Windows line ends; None: too large to say."""
    if os.path.getsize(path) > 20 * 1024 * 1024:
        return None
    with open(path, "rb") as file:
        data = file.read()
    kind = hashlib.sha1 if len(oid) == 40 else hashlib.sha256
    return any(kind(b"blob %d\0" % len(text) + text).hexdigest() == oid for text in (data, data.replace(b"\r\n", b"\n")))


def register_live_folder_routes(
    app: FastAPI, *, sched: BrokerScheduler, get_embedded_node_id: Callable[[], str | None],
) -> None:
    def look(project_id: str, request: Request) -> tuple[str | None, tuple[list[str], str] | None, str]:
        """The recorded folder, the command that opens it, and why there is none."""
        if not sched.get_project(project_id):
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        source = sched.project_source(project_id) or {}
        if source.get("kind") == "several":
            return None, None, tr("folder.several")
        path = source.get("path")
        if not path:
            return None, None, tr("folder.none")
        if source["kind"] != "local_dir" and source.get("node_id") != get_embedded_node_id():
            return path, None, tr("folder.other_computer")
        if not same_computer(request.client.host if request.client else "", dict(request.headers)):
            return path, None, tr("folder.remote_browser")
        if not os.path.isabs(path) or not os.path.isdir(path):
            return path, None, tr("folder.missing", path=path)
        desktop = _windows_desktop_name()
        command = None if desktop and desktop.lower() != "default" else folder_launch.open_command(path)
        return path, command, "" if command else tr("folder.no_file_manager")

    @app.get("/api/live/projects/{project_id}/folder")
    async def live_project_folder(project_id: str, request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        path, command, _ = await asyncio.to_thread(look, project_id, request)
        editor = await asyncio.to_thread(folder_launch.editor) if command else None
        return {"path": path, "can_open": command is not None, "editor": _name(editor[0]) if editor else None}

    @app.post("/api/live/projects/{project_id}/folder/open")
    async def live_open_project_folder(project_id: str, request: Request) -> dict[str, Any]:
        if not same_origin({k.lower(): v for k, v in request.headers.items()}, request.url.scheme):
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        path, command, reason = await asyncio.to_thread(look, project_id, request)
        if command is None:
            raise HTTPException(status_code=409, detail=reason)
        try:
            await asyncio.to_thread(folder_launch.launch, *command)
        except OSError as exc:
            raise HTTPException(status_code=409, detail=tr("folder.failed", error=str(exc))) from exc
        return {"opened": path}

    @app.post("/api/live/projects/{project_id}/folder/edit")
    def live_edit_project_file(project_id: str, body: EditBody, request: Request) -> dict[str, Any]:
        # FastAPI runs this synchronous handler in a thread.
        if not same_origin({k.lower(): v for k, v in request.headers.items()}, request.url.scheme):
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        folder, command, reason = look(project_id, request)
        if folder is None or command is None:
            raise HTTPException(status_code=409, detail=reason)
        editor = folder_launch.editor()
        if editor is None:
            raise HTTPException(status_code=409, detail=tr("folder.no_editor"))
        # A workspace file is no text to an editor: it opens what is written in it.
        file = None if body.path.lower().endswith(".code-workspace") else folder_launch.file_within(folder, body.path)
        if file is None:
            raise HTTPException(status_code=409, detail=tr("folder.no_file", path=body.path))
        try:
            same = _is_blob(file, body.oid) if body.oid else None
            folder_launch.launch([*editor[1], file], folder)
        except OSError as exc:
            raise HTTPException(status_code=409, detail=tr("folder.editor_failed", editor=_name(editor[0]), error=str(exc))) from exc
        return {"editor": _name(editor[0]), "same": same}
