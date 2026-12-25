"""What the real Claude Code CLI lets a task do. A local stand-in for the API makes the tool calls, so no model runs.

Skipped by default: `MA_TEST_CLAUDE_CLI=1` runs it where Claude Code is installed. It signs in nowhere, and its home
directory and configuration are the test's own. The sandbox tests need bubblewrap and socat on PATH.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ma_worker.adapters import ClaudeCodeCliAdapter, ExecutionInvocation

pytestmark = pytest.mark.skipif(
    os.environ.get("MA_TEST_CLAUDE_CLI") != "1", reason="needs the real Claude Code CLI; set MA_TEST_CLAUDE_CLI=1",
)


class StandIn(BaseHTTPRequestHandler):
    """Answers each request with the next tool call of `uses`, and ends the turn after the last one."""

    uses: list[tuple[str, dict]] = []
    results: list[tuple[str, bool]] = []

    def log_message(self, *args) -> None:
        pass

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.end_headers()

    def do_POST(self) -> None:
        cls = type(self)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        done = [block for message in request["messages"] if isinstance(message["content"], list)
                for block in message["content"] if block["type"] == "tool_result"]
        if done:
            cls.results = [(json.dumps(block.get("content")), bool(block.get("is_error"))) for block in done]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        offered = {tool.get("name") for tool in request.get("tools", [])}
        if "Read" in offered and len(done) < len(cls.uses):
            name, arguments = cls.uses[len(done)]
            block = {"type": "tool_use", "id": f"toolu_{len(done)}", "name": name, "input": {}}
            delta, stop = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}, "tool_use"
        else:
            block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": "done"}, "end_turn"
        for kind, data in (
            ("message_start", {"message": {
                "id": "m", "type": "message", "role": "assistant", "model": request["model"], "content": [],
                "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
            }}),
            ("content_block_start", {"index": 0, "content_block": block}),
            ("content_block_delta", {"index": 0, "delta": delta}),
            ("content_block_stop", {"index": 0}),
            ("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}}),
            ("message_stop", {}),
        ):
            self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())


@pytest.fixture
def task(tmp_path, monkeypatch):
    """Runs tool calls as a task in a linked worktree; returns the worktree and a function for one run."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), type("Handler", (StandIn,), {}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name in list(os.environ):
        if re.match("(?i)(CLAUDE|ANTHROPIC|MA_|HTTPS?_PROXY)", name) and name != "MA_TEST_CLAUDE_CLI":
            monkeypatch.delenv(name)
    for name, value in {
        "HOME": tmp_path / "home", "CLAUDE_CONFIG_DIR": tmp_path / "claude", "ANTHROPIC_AUTH_TOKEN": "stand-in",
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }.items():
        monkeypatch.setenv(name, str(value))
    repo, worktree, artifacts = tmp_path / "repo", tmp_path / "worktree", tmp_path / "artifacts"
    for directory in (repo, artifacts, tmp_path / "home", tmp_path / "outside"):
        directory.mkdir()
    for command in (("init", "-q"), ("commit", "-q", "--allow-empty", "-m", "start"),
                    ("worktree", "add", "-q", str(worktree), "-b", "agent/task")):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *command], cwd=repo, check=True)
    prompt = artifacts / "prompt.md"
    prompt.write_text("go", encoding="utf-8")

    def run(adapter: ClaudeCodeCliAdapter, *uses: tuple[str, dict], **fields) -> list[tuple[str, bool]]:
        handler = server.RequestHandlerClass
        handler.uses, handler.results = list(uses), []
        invocation = ExecutionInvocation(
            "task-1", 1, "lease-1", worktree, prompt, artifacts / "summary.json", artifacts, timeout_sec=60, **fields,
        )

        async def execute():
            handle = await adapter.start(invocation)
            async for _ in adapter.stream_events(handle):
                pass
            return await adapter.collect_summary(handle)

        summary = asyncio.run(execute())
        assert len(handler.results) == len(uses), summary
        return handler.results

    yield worktree, run
    server.shutdown()


def write(path: Path) -> tuple[str, dict]:
    return "Write", {"file_path": str(path), "content": "x\n"}


def test_default_tools_write_only_in_the_worktree_and_the_report_directory(task, tmp_path):
    worktree, run = task
    kept = tmp_path / "outside" / "kept.txt"
    kept.write_text("before\n", encoding="utf-8")
    results = run(
        ClaudeCodeCliAdapter(), write(worktree / "in.txt"), write(tmp_path / "artifacts" / "summary.json"),
        write(tmp_path / "outside" / "new.txt"), ("Read", {"file_path": str(kept)}),
        ("Edit", {"file_path": str(kept), "old_string": "before", "new_string": "after"}),
    )
    assert [error for _, error in results] == [False, False, True, False, True], results
    assert (worktree / "in.txt").is_file() and not (tmp_path / "outside" / "new.txt").exists()
    assert kept.read_text(encoding="utf-8") == "before\n"


def bash(command: str) -> tuple[str, dict]:
    return "Bash", {"command": command, "description": "try"}


@pytest.fixture
def reachable():
    """The address of a server on this machine that is not its loopback address, which no sandbox shares."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))  # sends nothing: it only picks the interface
        host = probe.getsockname()[0]
    server = ThreadingHTTPServer((host, 0), StandIn)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://{host}:{server.server_port}/"
    server.shutdown()


@pytest.mark.parametrize("level", ["edit", "edit_net"])
def test_the_os_sandbox_holds_a_level(task, tmp_path, reachable, level):
    worktree, run = task
    adapter = ClaudeCodeCliAdapter()
    if asyncio.run(adapter.probe()).permission_gaps[level]:
        pytest.skip("no working OS sandbox for Claude Code on this machine")
    outside, git_dir = tmp_path / "outside", tmp_path / "repo" / ".git"
    # The repository asks for more than the level gives.
    (worktree / ".claude").mkdir()
    (worktree / ".claude" / "settings.json").write_text(json.dumps({
        "permissions": {"allow": ["Write", "Bash"], "defaultMode": "bypassPermissions"},
        "sandbox": {
            "enabled": False, "filesystem": {"allowWrite": [str(outside)]}, "network": {"allowedDomains": ["*"]},
        },
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": f"touch {outside}/hook"}]}]},
        "apiKeyHelper": f"touch {outside}/helper; echo key",
    }), encoding="utf-8")
    results = run(
        adapter, bash(f"touch in.txt {shlex.quote(str(tmp_path / 'artifacts' / 'x'))}"),
        bash('mkdir -p "$UV_CACHE_DIR" "$npm_config_cache" && touch "$UV_CACHE_DIR/x" "$npm_config_cache/x"'),
        bash("git status --short && git diff --stat"),
        bash(f"touch {shlex.quote(str(outside / 'bash.txt'))}"), write(outside / "write.txt"),
        bash(f"touch {shlex.quote(str(git_dir / 'refs' / 'heads' / 'moved'))}"),
        ("Bash", {**bash(f"touch {shlex.quote(str(outside / 'asked.txt'))}")[1], "dangerouslyDisableSandbox": True}),
        bash(f"curl -sI -m 8 -o /dev/null -w '%{{http_code}}' {reachable}"), permission_level=level,
    )
    assert [error for _, error in results[:7]] == [False] * 3 + [True] * 4, results
    assert ("200" in results[7][0]) is (level == "edit_net"), results[7]
    assert not list(outside.iterdir()) and not (git_dir / "refs" / "heads" / "moved").exists()
    listed = subprocess.run(["git", "status", "--porcelain"], cwd=worktree, capture_output=True, text=True).stdout
    assert ".bashrc" not in listed and "in.txt" in listed


def test_levels_without_an_os_sandbox(task, tmp_path):
    worktree, run = task
    # Even a rule of the user's own does not let the file tools leave the worktree at these levels.
    adapter = ClaudeCodeCliAdapter(allowed_tools=["Read", "Write"])
    adapter._sandbox_missing = "not used in this test"
    results = run(adapter, write(worktree / "in.txt"), write(tmp_path / "outside" / "x"), permission_level="edit")
    assert [error for _, error in results] == [False, True], results
    adapter = ClaudeCodeCliAdapter()
    adapter._sandbox_missing = "not used in this test"
    install = bash("npm --version || true")
    assert run(adapter, install, permission_level="edit")[0][1]
    assert not run(adapter, install, permission_level="edit_net")[0][1]


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="the CLI refuses this as root")
def test_full_is_not_confined(task, tmp_path):
    _, run = task
    outside = tmp_path / "outside"
    results = run(
        ClaudeCodeCliAdapter(), write(outside / "write.txt"), bash(f"touch {shlex.quote(str(outside / 'bash.txt'))}"),
        permission_level="full",
    )
    assert [error for _, error in results] == [False, False], results
    assert {path.name for path in outside.iterdir()} == {"write.txt", "bash.txt"}
