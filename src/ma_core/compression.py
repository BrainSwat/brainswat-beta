"""Compressed answers for a browser on another device: a phone over the network loads the workbench in a third of the bytes."""

from __future__ import annotations

import re
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware

from ma_core.operator_auth import same_computer

# Named one by one, because the rest must pass untouched: event streams (compressing would hold events back), the git
# gateway, Workers and Brains, and the bytes of a project's files.
_COMPRESSED = re.compile(
    r"/(api/(state|live/(?!events$|files/|diagnostics$).+)"
    r"|(app/)?(index\.html)?|styles\.css|(app/assets|js|brand)/[^/]+\.(js|css|svg))"
)


class CompressionMiddleware:
    """Pure ASGI. The computer the server runs on gets plain answers: there, packing costs more than it saves."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.packed = GZipMiddleware(app, minimum_size=1024, compresslevel=5)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "GET" or not _COMPRESSED.fullmatch(scope["path"]):
            return await self.app(scope, receive, send)
        headers = {name.decode("latin-1"): value.decode("latin-1") for name, value in scope["headers"]}
        if "gzip" not in headers.get("accept-encoding", "") or "range" in headers or same_computer(
            (scope.get("client") or ("", 0))[0], headers,
        ):
            return await self.app(scope, receive, send)

        async def send_packed(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                answer = MutableHeaders(raw=message["headers"])
                if "vary" not in answer:
                    answer["vary"] = "Accept-Encoding"
                if answer.get("etag", "").startswith('"'):  # the same file, not the same bytes; a 304 has to say so too
                    answer["etag"] = f"W/{answer['etag']}"
            await send(message)

        await self.packed(scope, receive, send_packed)
