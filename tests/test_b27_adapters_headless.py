"""B73 / B80: headless executor permissions.

B187: what an AGY command may read outside the worktree.
B80: a read-only run cannot write the summary file outside the worktree, so it returns the summary as its final
message and the adapter saves it; Codex also gets its approval policy per run instead of from the user's config.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from ma_worker.adapters import AgyCliOrSdkAdapter, CodexCliAdapter, ExecutionInvocation
from ma_worker.adapters.agy_adapter import sandbox_read_dirs
from ma_worker.adapters.base import (
    READ_ONLY_SUMMARY_NOTE,
    ExecutionHandle,
    capture_message_summary,
    summary_from_message,
    summary_mtime,
)
from ma_worker.adapters import codex_adapter
from ma_worker.adapters.codex_adapter import APPROVAL_POLICY_OVERRIDE

FINAL = {
    "executor_status": "SUCCESS",
    "summary": "Reviewed the change.",
    "review_findings": [{"severity": "HIGH", "file": "a.py", "line_start": 3, "message": "bug", "suggestion": "fix"}],
    "blockers": [],
    "notes_for_orchestrator": "",
}


@pytest.fixture
def invocation(tmp_path: Path) -> ExecutionInvocation:
    worktree, artifacts = tmp_path / "wt", tmp_path / "art"
    worktree.mkdir()
    artifacts.mkdir()
    prompt = artifacts / "prompt.md"
    prompt.write_text("Original task instructions", encoding="utf-8")
    return ExecutionInvocation(
        "t-1", 1, "l-1", worktree, prompt, artifacts / "executor-summary.json", artifacts, sandbox_mode="read-only",
    )


def _pairs(cmd: list[str], flag: str) -> list[str]:
    return [cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg == flag]


# --- B190 ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("config,chosen", [
    (None, False), ("", False), ('model = "m"\n[features]\nprefer_mxc = true\n', False),
    ('[windows]\nsandbox = "elevated"\n', True), ("[features]\nelevated_windows_sandbox = true\n", True),
    ('[windows]\nsandbox = "unelevated"\n', True), ("not toml", True),
])
def test_codex_on_windows_can_write_when_the_user_chose_no_sandbox(tmp_path, monkeypatch, invocation, config, chosen):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    if config is not None:
        (tmp_path / "config.toml").write_text(config, encoding="utf-8")
    adapter, option = CodexCliAdapter("cx"), 'windows.sandbox="unelevated"'
    writing = replace(invocation, sandbox_mode="workspace-write")
    followup = replace(writing, resume_session_id="s-1", followup_prompt="fix it")
    monkeypatch.setattr(codex_adapter, "ON_WINDOWS", True)
    for run in (writing, followup):
        assert (option in _pairs(adapter.build_command(run), "-c")) is not chosen
    assert option not in adapter.build_command(invocation)  # read-only works without a choice
    # Only the elevated sandbox closes the network there.
    closed = config is not None and "elevated" in config and "unelevated" not in config
    assert codex_adapter.permission_gaps() == {
        "read": [], "edit": [] if closed else ["network"], "edit_net": [], "full": [],
    }
    monkeypatch.setattr(codex_adapter, "ON_WINDOWS", False)
    assert option not in adapter.build_command(writing)
    assert not any(codex_adapter.permission_gaps().values())


# --- B187 ------------------------------------------------------------------------------------------------------


def test_agy_commands_can_read_git_data_and_the_python_environment_but_not_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    repo, worktree = tmp_path / "repos" / "p", tmp_path / "wt"
    repo.mkdir(parents=True)
    for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
                 ["worktree", "add", "-q", str(worktree), "-b", "w"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    windows = os.name == "nt"
    python, venv = tmp_path / "python-3.12", tmp_path / "venv"
    python_home, scripts = (python if windows else python / "bin"), venv / ("Scripts" if windows else "bin")
    cache, tools = tmp_path / "cache", home / ".local" / "bin"
    for path in (python / "bin", python / "lib", scripts, cache, tools, home / "bin"):
        path.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(f"home = {python_home}\nversion_info = 3.12\n", encoding="utf-8")
    path = os.pathsep.join(map(str, [scripts, tools, home, home / "gone", "relative/bin", tmp_path / "elsewhere"]))

    dirs = sandbox_read_dirs(worktree, {"PATH": path, "BSWAT_PROJECT_CACHE": str(cache)})

    expected = {(repo / ".git").resolve(), cache, venv, python_home, tools} | (set() if windows else {python / "lib"})
    assert {p.resolve() for p in dirs} == {p.resolve() for p in expected}
    # A plain checkout has its git data inside the workspace.
    assert sandbox_read_dirs(repo, {}) == []
    # An agent can rewrite the pointer: a directory that is no repository stays hidden.
    private = tmp_path / "private"
    private.mkdir()
    (worktree / "fake").mkdir()
    (worktree / "fake" / "commondir").write_text(str(private), encoding="utf-8")
    (worktree / ".git").unlink()  # hidden on Windows, where a hidden file cannot be opened for writing
    (worktree / ".git").write_text(f"gitdir: {worktree / 'fake'}", encoding="utf-8")
    assert sandbox_read_dirs(worktree, {}) == []


# --- B80: command lines ---------------------------------------------------------------------------------------


def test_codex_passes_approval_policy_and_no_outside_root_when_read_only(invocation):
    adapter = CodexCliAdapter("c1", codex_bin="codex")
    summary_dir = str(invocation.output_summary_path.parent)
    resume = replace(invocation, resume_session_id="thread-1", followup_prompt="fix it")
    for inv in (invocation, resume):
        cmd = adapter.build_command(inv)
        assert APPROVAL_POLICY_OVERRIDE in _pairs(cmd, "-c")
        assert "--add-dir" not in cmd
        assert not any(value.startswith("sandbox_workspace_write.writable_roots") for value in _pairs(cmd, "-c"))
        assert summary_dir not in " ".join(cmd)
    assert _pairs(adapter.build_command(invocation), "--sandbox") == ["read-only"]
    assert 'sandbox_mode="read-only"' in _pairs(adapter.build_command(resume), "-c")


def test_codex_workspace_write_keeps_summary_root_and_approval_policy(invocation):
    adapter = CodexCliAdapter("c1", codex_bin="codex")
    writable = replace(invocation, sandbox_mode="workspace-write")
    summary_dir = str(invocation.output_summary_path.parent)
    cmd = adapter.build_command(writable)
    assert _pairs(cmd, "--sandbox") == ["workspace-write"]
    assert _pairs(cmd, "--add-dir") == [summary_dir]
    assert APPROVAL_POLICY_OVERRIDE in _pairs(cmd, "-c")
    resume = adapter.build_command(replace(writable, resume_session_id="thread-1", followup_prompt="fix it"))
    assert APPROVAL_POLICY_OVERRIDE in _pairs(resume, "-c")
    assert f"sandbox_workspace_write.writable_roots={json.dumps([summary_dir])}" in _pairs(resume, "-c")
    assert resume[-2:] == ["thread-1", "-"]


@pytest.mark.parametrize("resume", [False, True], ids=["first run", "resume"])
@pytest.mark.parametrize(("level", "mode", "network"), [
    ("read", "read-only", None), ("edit", "workspace-write", "false"), ("edit_net", "workspace-write", "true"),
    ("full", "danger-full-access", None),
])
def test_codex_states_what_a_level_means(invocation, tmp_path, level, mode, network, resume):
    cache = str(tmp_path / "cache")
    run = replace(invocation, sandbox_mode="workspace-write", permission_level=level,
                  project_env={"BSWAT_PROJECT_CACHE": cache})
    if resume:
        run = replace(run, resume_session_id="thread-1", followup_prompt="fix it")
    adapter = CodexCliAdapter("c1")
    cmd = adapter.build_command(run)
    options = dict(value.split("=", 1) for value in _pairs(cmd, "-c"))
    assert (json.loads(options["sandbox_mode"]) if resume else _pairs(cmd, "--sandbox")[0]) == mode
    assert options.get("sandbox_workspace_write.network_access") == network
    assert "--add-dir" not in cmd  # it would add to the directories the user's own configuration names
    # An install at `edit_net` may fill the project's prepared environment and keeps its downloads there.
    report = str(invocation.output_summary_path.parent)
    roots = {"edit": [report], "edit_net": [report, cache]}.get(level)
    assert json.loads(options.get("sandbox_workspace_write.writable_roots", "null")) == roots
    env = adapter._launch_env(run)
    packages = {"edit": run.worktree_path.resolve() / ".ma-tmp", "edit_net": Path(cache)}.get(level)
    if packages:
        assert env["npm_config_cache"] == str(packages / "packages" / "npm")
        assert env["UV_CACHE_DIR"] == str(packages / "packages" / "uv")
    else:
        assert env.get("UV_CACHE_DIR") == os.environ.get("UV_CACHE_DIR")


@pytest.mark.skipif(os.environ.get("MA_TEST_CODEX_SANDBOX", "").strip() != "1",
                    reason="uses the installed Codex CLI's sandbox (no model): set MA_TEST_CODEX_SANDBOX=1 to run")
@pytest.mark.parametrize("level", ["edit", "edit_net", "full"])
def test_the_real_codex_sandbox_holds_a_level(invocation, tmp_path, monkeypatch, level):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    script = tmp_path / "wt" / "try.py"
    script.write_text(f"""import json, socket
held = {{}}
for name, path in {{"in": "in.txt", "report": "../art/x", "outside": "../outside.txt"}}.items():
    try: open(path, "w").close(); held[name] = True
    except OSError: held[name] = False
try: socket.create_connection(("127.0.0.1", {server.server_port}), 5).close(); held["network"] = True
except OSError: held["network"] = False
print(json.dumps(held))
""", encoding="utf-8")
    run = replace(invocation, sandbox_mode="workspace-write", permission_level=level,
                  resume_session_id="thread-1", followup_prompt="fix it")  # there every option is a `-c`
    options = [part for value in _pairs(CodexCliAdapter("c1").build_command(run), "-c") for part in ("-c", value)]
    # Codex leaves the system's temporary directory writable, and this test lives there.
    options += [f"-csandbox_workspace_write.{key}=true" for key in ("exclude_slash_tmp", "exclude_tmpdir_env_var")]
    result = subprocess.run(["codex", "sandbox", *options, "--", sys.executable, "try.py"],
                            cwd=run.worktree_path, capture_output=True, text=True, timeout=60)
    server.shutdown()
    assert json.loads(result.stdout or "null") == {
        "in": True, "report": True, "outside": level == "full", "network": level != "edit",
    }, result.stderr


def test_agy_read_only_uses_plan_mode_without_outside_root(invocation):
    adapter = AgyCliOrSdkAdapter("a1", agy_bin="agy")
    cmd = adapter.build_command(invocation, "hi")
    assert _pairs(cmd, "--mode") == ["plan"]
    assert "--add-dir" not in cmd
    writable = adapter.build_command(replace(invocation, sandbox_mode="workspace-write"), "hi")
    assert _pairs(writable, "--mode") == ["accept-edits"]
    assert _pairs(writable, "--add-dir") == [str(invocation.output_summary_path.parent)]
    # build_command adds nothing to the prompt: Brain turns reuse it with a read-only invocation.
    assert _pairs(cmd, "-p") == ["hi"]


# --- B80: summary from the final message ----------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    json.dumps(FINAL),
    f"Done.\n```json\n{json.dumps(FINAL, indent=2)}\n```",
    f"Here is my summary: {json.dumps(FINAL)} Thanks.",
    f'Draft {{"summary": "old"}} then final {json.dumps(FINAL)}',
])
def test_summary_from_message(text):
    assert summary_from_message(text) == FINAL


@pytest.mark.parametrize("text", ["", "no json here", '{"status": "x"}', '{"summary": 3}', "{broken"])
def test_summary_from_message_rejects_non_summaries(text):
    assert summary_from_message(text) is None


def test_capture_only_for_read_only_and_never_over_a_fresh_file(invocation):
    path = invocation.output_summary_path
    writable = ExecutionHandle("e", "a", replace(invocation, sandbox_mode="workspace-write"), backend_ref={})
    assert not capture_message_summary(writable, json.dumps(FINAL))
    assert not path.exists()

    handle = ExecutionHandle("e", "a", invocation, backend_ref={"summary_mtime": None})
    assert not capture_message_summary(handle, "plain text")
    assert capture_message_summary(handle, json.dumps(FINAL))
    assert json.loads(path.read_text(encoding="utf-8")) == FINAL

    # The executor (e.g. through the callback MCP tool) wrote a fresh file during this run: keep it.
    path.write_text(json.dumps({"summary": "from the executor"}), encoding="utf-8")
    assert not capture_message_summary(handle, json.dumps(FINAL))
    assert json.loads(path.read_text(encoding="utf-8")) == {"summary": "from the executor"}

    # A stale file left by an earlier round is replaced.
    stale = ExecutionHandle("e", "a", invocation, backend_ref={"summary_mtime": summary_mtime(path)})
    assert capture_message_summary(stale, json.dumps(FINAL))
    assert json.loads(path.read_text(encoding="utf-8")) == FINAL


def _fake_cli(lines: list[str], prompt_log: Path | None = None) -> list[str]:
    code = "import sys\n"
    if prompt_log is not None:
        code += f"open({str(prompt_log)!r}, 'a', encoding='utf-8').write(sys.stdin.read() + '\\n<END>\\n')\n"
    code += f"print({chr(10).join(lines)!r})\n"
    return [sys.executable, "-c", code]


def test_codex_read_only_run_saves_summary_from_final_message(invocation, tmp_path):
    prompts = tmp_path / "prompts.log"
    lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Looking."}}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(FINAL)}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}),
    ]
    adapter = CodexCliAdapter("c1", codex_bin="codex")

    async def run(inv: ExecutionInvocation, followup: str = ""):
        with patch.object(adapter, "build_command", return_value=_fake_cli(lines, prompts)):
            handle = await adapter.start(inv)
            assert [e.kind async for e in adapter.stream_events(handle)][-1] == "finished"
            if followup:
                handle = await adapter.send_followup(handle, followup)
                assert [e.kind async for e in adapter.stream_events(handle)][-1] == "finished"
            return await adapter.collect_summary(handle)

    summary = asyncio.run(run(invocation, followup="Check module b too"))
    assert summary.summary == FINAL["summary"]
    assert summary.review_findings == FINAL["review_findings"]
    assert json.loads(invocation.output_summary_path.read_text(encoding="utf-8")) == FINAL
    sent = prompts.read_text(encoding="utf-8").split("\n<END>\n")[:-1]
    assert len(sent) == 2  # round 1 and the resumed fix round
    for prompt in sent:
        assert prompt.endswith(READ_ONLY_SUMMARY_NOTE)
        assert "overwrite the structured summary JSON" not in prompt
        assert "If writing structured summary JSON" not in prompt

    # Workspace-write: no note, and the adapter never writes the file for the executor.
    invocation.output_summary_path.unlink()
    prompts.unlink()
    writable = replace(invocation, sandbox_mode="workspace-write")
    asyncio.run(run(writable, followup="Fix it"))
    sent = prompts.read_text(encoding="utf-8").split("\n<END>\n")[:-1]
    assert all(READ_ONLY_SUMMARY_NOTE not in prompt for prompt in sent)
    assert "overwrite the structured summary JSON" in sent[1]
    assert not invocation.output_summary_path.exists()


def test_agy_read_only_run_saves_summary_from_final_message(invocation):
    lines = [
        json.dumps({"event": "init", "conversation_id": "conv-1"}),
        json.dumps({"event": "step_update", "step_update": {"step_index": 1, "text_delta": "Reviewing. "}}),
        json.dumps({"event": "result", "result": {"status": "DONE", "response": json.dumps(FINAL)}}),
    ]
    adapter = AgyCliOrSdkAdapter("a1", agy_bin="agy")
    prompts: list[str] = []

    def build(inv, prompt_text, **_):
        prompts.append(prompt_text)
        return _fake_cli(lines)

    async def run(inv: ExecutionInvocation, followup: str = ""):
        with patch.object(adapter, "build_command", side_effect=build):
            handle = await adapter.start(inv)
            assert [e.kind async for e in adapter.stream_events(handle)][-1] == "finished"
            if followup:
                handle = await adapter.send_followup(handle, followup)
                assert [e.kind async for e in adapter.stream_events(handle)][-1] == "finished"
            return await adapter.collect_summary(handle)

    summary = asyncio.run(run(invocation, followup="Check module b too"))
    assert summary.summary == FINAL["summary"]
    assert summary.review_findings == FINAL["review_findings"]
    assert json.loads(invocation.output_summary_path.read_text(encoding="utf-8")) == FINAL
    assert len(prompts) == 2
    for prompt in prompts:
        assert prompt.endswith(READ_ONLY_SUMMARY_NOTE)
        assert "Output Summary JSON Path" not in prompt

    invocation.output_summary_path.unlink()
    prompts.clear()
    asyncio.run(run(replace(invocation, sandbox_mode="workspace-write"), followup="Fix it"))
    assert all(READ_ONLY_SUMMARY_NOTE not in prompt for prompt in prompts)
    assert "Output Summary JSON Path" in prompts[1]
    assert not invocation.output_summary_path.exists()
