"""A stand-in for WorkBuddy's command line (`codebuddy`) for tests: what version 2.191.6 answered over ACP, written by hand.

`install()` puts it into a directory for PATH, laid out as npm does. Like the real one it reads who is signed in from
its files or `CODEBUDDY_API_KEY`, asks before every write and command, names the file in `rawInput` only, ends the turn
when it is refused, reports its tokens twice, and opens an empty session for one that was made in another directory.

`WORKBUDDY_STANDIN` is a JSON object: `turns`, one list of steps per prompt (the last one repeats). A step is a tool with
its input (`["Write", {"file_path": "a.txt", "content": "x"}]`, relative paths are taken from the session's directory),
a text (the agent's message), `{"error": {...}}` for a JSON-RPC error, or "wait" until the turn is cancelled. `mode` is the
permission mode a session starts in. `WORKBUDDY_STANDIN_LOG` receives what the client sent and the environment.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

VERSION = "2.191.6"
SCENARIO = json.loads(os.environ.get("WORKBUDDY_STANDIN") or "{}")
LOG = os.environ.get("WORKBUDDY_STANDIN_LOG")
SIGN_IN = Path(".local/share/CodeBuddyExtension/Data/Public/auth/Tencent-Cloud.coding-copilot.info")
MODELS = ["default-model", "hy3", "glm-5.3"]
EFFORTS = ["disabled", "low", "medium", "high", "enabled"]
KINDS = {"Write": "edit", "Edit": "edit", "Bash": "execute", "WebFetch": "fetch"}


def install(directory: Path) -> Path:
    """The program as npm installs it, for this system; returns the directory to put on PATH."""
    package = directory / "lib" / "node_modules" / "@tencent-ai" / "codebuddy-code" / "bin"
    package.mkdir(parents=True, exist_ok=True)
    bin_dir = directory / "bin"
    bin_dir.mkdir(exist_ok=True)
    if os.name == "nt":
        (bin_dir / "codebuddy.cmd").write_text(
            f'@rem node_modules\\@tencent-ai\\codebuddy-code\r\n@"{sys.executable}" -X utf8 "{Path(__file__)}" %*\r\n', "utf-8",
        )
    else:
        launcher = package / "codebuddy"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__)}" "$@"\n', "utf-8")
        launcher.chmod(0o755)
        if not (bin_dir / "codebuddy").exists():
            (bin_dir / "codebuddy").symlink_to(launcher)
    return bin_dir


def log(entry: dict[str, Any]) -> None:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as out:
            out.write(json.dumps(entry) + "\n")


def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    sys.stdout.flush()


def receive() -> dict[str, Any] | None:
    line = sys.stdin.readline()
    if not line:
        return None
    message = json.loads(line)
    log(message)
    return message


def signed_in() -> bool:
    file = Path.home() / SIGN_IN
    return bool(os.environ.get("CODEBUDDY_API_KEY")) or (
        file.exists() and not file.with_name(f"{file.name}.logged-out").exists()
    )


class Session:
    def __init__(self, session_id: str, cwd: str) -> None:
        self.id, self.cwd = session_id, Path(cwd)
        self.file = Path.home() / ".codebuddy" / "projects" / self.cwd.name / f"{session_id}.json"
        self.history: list[str] = json.loads(self.file.read_text("utf-8")) if self.file.exists() else []
        self.chosen = {"mode": SCENARIO.get("mode", "default"), "model": MODELS[0], "thought_level": "enabled"}
        self.refused_before, self.calls = False, 0

    def save(self) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(json.dumps(self.history), "utf-8")

    def options(self) -> list[dict[str, Any]]:
        def select(option_id: str, category: str, values: list[str]) -> dict[str, Any]:
            return {"type": "select", "id": option_id, "name": option_id, "category": category,
                    "currentValue": self.chosen[option_id], "options": [{"value": v, "name": v} for v in values]}
        return [
            select("mode", "mode", ["default", "acceptEdits", "plan", "bypassPermissions"]),
            select("model", "model", MODELS), select("thought_level", "thought_level", EFFORTS),
        ]

    def update(self, what: str, **fields: Any) -> None:
        send({"method": "session/update", "params": {"sessionId": self.id, "update": {"sessionUpdate": what, **fields}}})

    def spend(self) -> None:
        """One model response: 1000 tokens read, 600 of them from the cache, and 20 written, told in two notations."""
        self.calls += 1
        self.update("usage_update", used=1000, size=100000, _meta={
            "codebuddy.ai/messageId": f"chatcmpl-{self.id}-{self.calls}",
            "usage": {"inputTokens": 1000, "outputTokens": 20, "totalTokens": 1020, "inputTokensDetails": {"cached_tokens": 600}},
        })
        self.update("usage_update", used=1000, size=100000, _meta={
            "codebuddy.ai/messageId": uuid.uuid4().hex,
            "usage": {"prompt_tokens": 1000, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 600}},
        })

    def tool(self, name: str, given: dict[str, Any], denied: list[str]) -> bool:
        """Whether the turn goes on."""
        given = dict(given)
        if "file_path" in given:
            given["file_path"] = str(self.cwd / given["file_path"])
        call = f"call_{uuid.uuid4().hex}"
        kind = KINDS.get(name, "other")
        self.update("tool_call", toolCallId=call, title=name, kind="other", status="in_progress", input={}, rawInput={})
        self.update("tool_call_update", toolCallId=call, rawInput=given)
        if name in denied:
            self.update("tool_call_update", toolCallId=call, status="failed")
            return True
        title = f"`{given['command']}`" if "command" in given else " ".join([name, given.get("file_path", "")]).strip()
        self.update("tool_call", toolCallId=call, status="pending", rawInput=given, title=title, kind=kind,
                    locations=[{"path": given["file_path"]}] if "file_path" in given else [])
        ask = f"ask-{call}"
        send({"id": ask, "method": "session/request_permission", "params": {
            "sessionId": self.id,
            "options": [{"kind": k, "name": k, "optionId": o} for k, o in (
                ("allow_always", "allow_always"), ("allow_once", "allow"), ("reject_once", "reject"))],
            "toolCall": {"toolCallId": call, "rawInput": given, "_meta": {"codebuddy.ai/toolName": name}},
        }})
        while (answer := receive()) is not None and answer.get("id") != ask:
            pass
        if (answer or {}).get("result", {}).get("outcome", {}).get("optionId") not in ("allow", "allow_always"):
            return False
        if name == "Write":
            Path(given["file_path"]).parent.mkdir(parents=True, exist_ok=True)
            Path(given["file_path"]).write_text(given["content"], "utf-8")
        elif name == "Bash":
            subprocess.run(given["command"], shell=True, cwd=self.cwd, check=False, capture_output=True)
        self.update("tool_call_update", toolCallId=call, status="completed", content=[])
        return True

    def prompt(self, request: dict[str, Any], turn: list[Any], denied: list[str]) -> None:
        self.history.append(request["params"]["prompt"][0]["text"])
        self.save()
        for step in turn:
            if isinstance(step, dict):
                send({"id": request["id"], "error": step["error"]})
                return
            self.spend()
            if step == "wait":
                while (message := receive()) is not None and message.get("method") != "session/cancel":
                    pass
                send({"id": request["id"], "result": {"stopReason": "cancelled", "_meta": {}}})
                return
            if isinstance(step, str):
                self.update("agent_message_chunk", messageId=uuid.uuid4().hex, content={"type": "text", "text": step})
            elif not self.tool(step[0], step[1], denied):
                self.refused_before = True
                send({"id": request["id"], "result": {"stopReason": "cancelled", "_meta": {
                    "codebuddy.ai/finishReason": "tool_calls", "codebuddy.ai/outcome": "PERMISSION_DENIED"}}})
                return
        send({"id": request["id"], "result": {
            "stopReason": "cancelled" if self.refused_before else "end_turn", "_meta": {"codebuddy.ai/finishReason": "stop"}}})


def serve(denied: list[str]) -> None:
    sessions: dict[str, Session] = {}
    turns = SCENARIO.get("turns") or [["Nothing to do."]]
    done = 0
    while (message := receive()) is not None:
        method, params, request_id = message.get("method"), message.get("params") or {}, message.get("id")
        if request_id is None:
            continue
        if method == "initialize":
            send({"id": request_id, "result": {
                "protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                "authMethods": [{"id": "external", "name": "Google/Github", "description": None}],
            }})
        elif method in ("session/new", "session/load"):
            if not signed_in():
                send({"id": request_id, "error": {
                    "code": -32000, "message": "Authentication required", "data": {"category": "auth"}}})
                continue
            session = Session(params.get("sessionId") or uuid.uuid4().hex, params["cwd"])
            sessions[session.id] = session
            session.update("config_option_update", configOptions=session.options())
            for text in session.history if method == "session/load" else []:
                session.update("user_message_chunk", messageId=uuid.uuid4().hex, content={"type": "text", "text": text})
            send({"id": request_id, "result": {"sessionId": session.id, "configOptions": session.options()}})
        elif method == "session/set_config_option":
            session = sessions[params["sessionId"]]
            session.chosen[params["configId"]] = params["value"]
            send({"id": request_id, "result": {"configOptions": session.options()}})
        elif method == "session/prompt":
            sessions[params["sessionId"]].prompt(message, turns[min(done, len(turns) - 1)], denied)
            done += 1
        else:
            send({"id": request_id, "error": {"code": -32601, "message": "Method not found"}})


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["--version"]:
        print(VERSION)
        return
    settings = json.loads(Path(args[args.index("--settings") + 1]).read_text("utf-8")) if "--settings" in args else {}
    log({"started": args, "instructions": Path("CODEBUDDY.local.md").exists(), "env": {k: v for k, v in os.environ.items() if k.startswith(("CODEBUDDY_", "DISABLE_"))}})
    serve(settings.get("permissions", {}).get("deny", []))


if __name__ == "__main__":
    main()
