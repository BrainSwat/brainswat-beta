"""Finding the folder of a project the way people do it on their desktop.

- `POST /api/live/folder-dialog` `{start?}` -> `{path}`: open the system's own dialog on this computer and wait for the
  choice; null when it was cancelled. Only for a page on this computer (`folder_dialog` in the snapshot says so).
- `POST /api/live/folders/arrived` `{paths}` -> `{folders, file, found}`: which folders are meant by what was dropped on
  the application's window or opened from the file manager, and with one of them, what it holds: `{branch, uncommitted,
  repositories, error}`.

Neither opens a project: the page does, through the same route as for a typed path.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.projects import checked_out_branch, uncommitted_at
from ma_core.folder_dialog import DialogFailed, DialogOpen, FolderDialog, available
from ma_core.messages import tr
from ma_core.operator_auth import same_computer, same_origin
from ma_worker.dir_import import repositories_in, too_wide

LOOK_SEC = 20  # a disconnected network drive answers after minutes, if at all


class DialogRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: str = Field("", max_length=4096)


class ArrivedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paths: list[str] = Field(min_length=1, max_length=100)


def _here(request: Request) -> bool:
    return same_computer(request.client.host if request.client else "", dict(request.headers))


def can_choose_folder(request: Request) -> bool:
    return _here(request) and available() is not None


def meant(paths: list[str]) -> tuple[list[str], str | None]:
    """The folders meant by what arrived, each once, and the first file: the folder around a file is meant."""
    folders: dict[str, str] = {}
    file = None
    for path in paths:
        folder = Path(path)
        if folder.is_file():
            file = file or folder.name
            folder = folder.parent
        folders.setdefault(os.path.normcase(folder), str(folder))
    return list(folders.values()), file


def _look(path: str) -> dict[str, Any]:
    """What opening this folder will ask about or refuse. Everything is checked again when it is opened."""
    found: dict[str, Any] = {"branch": None, "uncommitted": 0, "repositories": [], "error": None}
    try:
        if not os.path.isabs(path) or not os.path.isdir(path):
            raise ValueError(tr("import.no_folder", path=path))
        if too_wide(path):
            raise ValueError(tr("import.too_wide"))
        found["branch"] = checked_out_branch(path)
        if found["branch"]:
            found["uncommitted"] = uncommitted_at(path)
        else:
            found["repositories"] = repositories_in(path)[:50]
    except subprocess.TimeoutExpired:
        found["error"] = tr("import.folder_slow")
    except (OSError, ValueError) as exc:
        found["error"] = str(exc)
    return found


def register_live_open_folder_routes(app: FastAPI, *, sched: BrokerScheduler) -> None:
    dialog = app.state.folder_dialog = FolderDialog()

    def beginning(asked: str) -> str:
        """What stands in the field, else beside the folder that was chosen or opened last."""
        newest = sched.storage.query_one(
            "SELECT path FROM project_sources WHERE kind = 'local_dir' AND path IS NOT NULL ORDER BY recorded_at DESC LIMIT 1",
        )
        for folder in (asked.strip(), dialog.last, str(Path(newest["path"]).parent) if newest else ""):
            # Not a network folder: one that is not connected holds the dialog up.
            if folder and not folder.startswith(("\\\\", "//")) and os.path.isabs(folder) and os.path.isdir(folder):
                return folder
        return ""

    @app.post("/api/live/folder-dialog")
    async def live_choose_folder(body: DialogRequest, request: Request) -> dict[str, Any]:
        if not same_origin(dict(request.headers), request.url.scheme):
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        if not _here(request):
            raise HTTPException(status_code=409, detail=tr("folder_dialog.remote"))
        if available() is None:
            raise HTTPException(status_code=409, detail=tr("folder_dialog.none"))
        try:
            return {"path": await dialog.ask(
                title=tr("folder_dialog.title"), button=tr("folder_dialog.choose"),
                start=await asyncio.to_thread(beginning, body.start), gone=request.is_disconnected,
            )}
        except DialogOpen as exc:
            raise HTTPException(status_code=409, detail=tr("folder_dialog.open")) from exc
        except DialogFailed as exc:
            raise HTTPException(status_code=409, detail=tr("folder_dialog.failed", error=str(exc))) from exc

    @app.post("/api/live/folders/arrived")
    async def live_folders_arrived(body: ArrivedRequest) -> dict[str, Any]:
        def look() -> dict[str, Any]:
            folders, file = meant(body.paths)
            return {"folders": folders, "file": file, "found": _look(folders[0]) if len(folders) == 1 else None}

        try:
            return await asyncio.wait_for(asyncio.to_thread(look), timeout=LOOK_SEC)
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail=tr("import.folder_slow")) from exc
