"""Folders of the user's computers in what a phone is told (F88). By itself, because it stands in the application's way of every
answer, and the rest of what phones need is loaded only when they are switched on."""

from __future__ import annotations

import json
from pathlib import Path, PureWindowsPath
from typing import Any

from ma_core.operator_auth import PHONE_KEY

# What was changed or written is shown as it is: file contents, and changes to them.
_CONTENTS = ("/api/live/files/", "/api/live/message-files/")


class ShortFolders:
    """Pure ASGI. In what a phone is told, errors and events among it, a folder of the user's computers goes by its last name:
    where it lies says who the user is and is of no use there. Everything the application answers passes here, so that a new
    text with a folder in it needs no thought."""

    def __init__(self, app: Any, sched: Any, data_dir: Path) -> None:
        self.app = app
        self._sched = sched
        self._data_dir = data_dir

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        if PHONE_KEY not in scope or not path.startswith("/api/"):
            return await self.app(scope, receive, send)
        contents = path.startswith(_CONTENTS) or path.endswith("/diff")
        names = self._names()
        start: dict[str, Any] | None = None
        parts = b""

        async def sending(message: dict[str, Any]) -> None:
            nonlocal start, names, parts
            if message["type"] == "http.response.start":
                if contents and message["status"] < 400:
                    names = []
                if names and any(key.lower() == b"content-length" for key, _ in message["headers"]):
                    start = message  # its length is known when all of it is there
                    return
                return await send(message)
            body = message.get("body", b"")
            if start is not None:
                parts += body
                if message.get("more_body"):
                    return
                body = parts
            for folder, name in names:
                body = body.replace(folder, name)
            if start is not None:
                first, start = start, None
                first["headers"] = [(key, str(len(body)).encode() if key.lower() == b"content-length" else value)
                                    for key, value in first["headers"]]
                await send(first)
            await send({**message, "body": body})

        await self.app(scope, receive, sending)

    def _names(self) -> list[tuple[bytes, bytes]]:
        """As they stand in JSON, which writes letters outside ASCII in two ways."""
        names = {folder: PureWindowsPath(folder).name for folder in self._sched.source_folders()}
        for own, name in ((self._data_dir.resolve(), self._data_dir.name), (Path.home(), "~")):
            names |= {str(own): name, own.as_posix(): name}
        return list(dict.fromkeys(
            (json.dumps(folder, ensure_ascii=ascii_only)[1:-1].encode(), json.dumps(name, ensure_ascii=ascii_only)[1:-1].encode())
            for folder, name in sorted(names.items(), key=lambda one: -len(one[0])) if name and len(PureWindowsPath(folder).parts) > 1
            for ascii_only in (False, True)
        ))
