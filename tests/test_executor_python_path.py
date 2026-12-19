from __future__ import annotations

import asyncio
import ntpath
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ma_worker import harness
from ma_worker.adapters import agy_adapter, base, claude_code_adapter, codex_adapter, custom_cli_adapter


@pytest.fixture
def windows_python(tmp_path, monkeypatch):
    interpreter = tmp_path / "Worker venv" / "Scripts" / "python.exe"
    monkeypatch.setattr(harness, "os", SimpleNamespace(name="nt", path=ntpath, pathsep=";"))
    monkeypatch.setattr(harness, "sys", SimpleNamespace(executable=str(interpreter)))
    return str(interpreter.parent)


@pytest.fixture
def invocation(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Task instructions", encoding="utf-8")
    return base.ExecutionInvocation("task", 1, "lease", tmp_path, prompt, tmp_path / "summary.json", tmp_path)


def fake_process(exit_code=0):
    proc = SimpleNamespace(
        stdin=Mock(drain=AsyncMock()),
        stdout=SimpleNamespace(readline=AsyncMock(return_value=b"")),
        wait=AsyncMock(return_value=exit_code),
    )
    return SimpleNamespace(proc=proc, close_handle=Mock(), reap=AsyncMock())


@pytest.mark.parametrize("module,adapter_type,options", [
    (claude_code_adapter, claude_code_adapter.ClaudeCodeCliAdapter, {}),
    (codex_adapter, codex_adapter.CodexCliAdapter, {}),
    (agy_adapter, agy_adapter.AgyCliOrSdkAdapter, {}),
    (custom_cli_adapter, custom_cli_adapter.CustomCliAdapter, {"command_template": "custom-cli"}),
], ids=["claude", "codex", "agy", "custom"])
@pytest.mark.parametrize("path_key", ["Path", "PATH"])
@pytest.mark.parametrize("placement", ["absent", "first", "later"])
def test_executor_launch_prefers_worker_python(
    module, adapter_type, options, path_key, placement, windows_python, invocation, monkeypatch,
):
    system_dir = r"C:\other-python"
    tools_dir = r"C:\tools"
    bin_dir = windows_python
    existing = bin_dir.swapcase()
    paths = {
        "absent": [system_dir, tools_dir],
        "first": [existing, system_dir, tools_dir],
        "later": [system_dir, existing, tools_dir],
    }
    original = {path_key: ";".join(paths[placement]), "MA_AGENT_ID": "inherited", "TEST_SETTING": "keep"}
    parent_env = original.copy()
    monkeypatch.setattr(base, "os", SimpleNamespace(environ=parent_env))
    launch = AsyncMock(return_value=fake_process())
    monkeypatch.setattr(module, "spawn_managed_process", launch)

    adapter = adapter_type(agent_id="executor", **options)
    asyncio.run(adapter.start(invocation))

    launch.assert_awaited_once()
    expected_first = existing if placement == "first" else bin_dir
    assert launch.await_args.kwargs["env"] == {
        **original, path_key: ";".join([expected_first, system_dir, tools_dir]), "MA_AGENT_ID": adapter.agent_id,
    }
    assert parent_env == original


def test_agy_retry_uses_worker_python_when_path_is_missing(windows_python, invocation, monkeypatch):
    monkeypatch.setattr(base, "os", SimpleNamespace(environ={"TEST_SETTING": "keep"}))
    launch = AsyncMock(side_effect=[fake_process(exit_code=1), fake_process()])
    monkeypatch.setattr(agy_adapter, "spawn_managed_process", launch)
    adapter = agy_adapter.AgyCliOrSdkAdapter(agent_id="executor")

    async def run():
        handle = await adapter.start(replace(invocation, resume_session_id="previous", followup_prompt="Retry"))
        return [event.kind async for event in adapter.stream_events(handle)]

    assert asyncio.run(run())[-1] == "finished"
    resumed, fresh = launch.await_args_list
    assert "--resume" in resumed.args[0]
    assert "--resume" not in fresh.args[0]
    expected = {"PATH": windows_python, "MA_AGENT_ID": "executor", "TEST_SETTING": "keep"}
    assert resumed.kwargs["env"] == fresh.kwargs["env"] == expected


def test_verification_preserves_path_order_when_worker_python_is_listed(windows_python):
    env = {"Path": ";".join([r"C:\other-python", windows_python.swapcase()])}
    assert harness.verification_env(env) == env
