"""A stand-in for DeepSeek's API on this machine, for the tests that run the real `dsh` (its Messages requests only)."""

from __future__ import annotations

import http.server
import json
import threading
import time
from typing import Any


class DeepSeekStandIn:
    """Answers each model request with the next entry of `script`: `(tool, input)` for a tool call, text to end with."""

    def __init__(self) -> None:
        self.script: list[Any] = []
        self.requests: list[dict[str, Any]] = []
        self.refuse: tuple[int, str] | None = None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(request)
                if outer.refuse:
                    status, message = outer.refuse
                    body = json.dumps({"type": "error", "error": {"type": "error", "message": message}}).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for kind, data in outer.answer(request):
                    self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def next(self, request: dict[str, Any]) -> Any:
        return self.script.pop(0) if self.script else "done"

    def answer(self, request: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        say = self.next(request)
        call = not isinstance(say, str)
        block = {"type": "tool_use", "id": f"toolu_{time.time_ns()}", "name": say[0], "input": {}} if call else {"type": "text", "text": ""}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(say[1])} if call else {"type": "text_delta", "text": say}
        usage = {"input_tokens": 1100, "cache_read_input_tokens": 70000, "cache_creation_input_tokens": 0, "output_tokens": 1}
        return [
            ("message_start", {"message": {
                "id": "m1", "type": "message", "role": "assistant", "model": request["model"], "content": [],
                "stop_reason": None, "stop_sequence": None, "usage": usage}}),
            ("content_block_start", {"index": 0, "content_block": block}),
            ("content_block_delta", {"index": 0, "delta": delta}),
            ("content_block_stop", {"index": 0}),
            ("message_delta", {"delta": {"stop_reason": "tool_use" if call else "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 5}}),
            ("message_stop", {}),
        ]

    def __enter__(self) -> "DeepSeekStandIn":
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
