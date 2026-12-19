from __future__ import annotations

import asyncio
import shutil
import threading
import time

import pytest

from ma_worker.adapters import agy_adapter, claude_code_adapter, codex_adapter, custom_cli_adapter


@pytest.mark.parametrize(
    "adapter_module,adapter,slow_helper",
    [
        (agy_adapter, agy_adapter.AgyCliOrSdkAdapter(), "discover_cli_models"),
        (agy_adapter, agy_adapter.AgyCliOrSdkAdapter(), "discover_cli_version"),
        (claude_code_adapter, claude_code_adapter.ClaudeCodeCliAdapter(), "discover_cli_models"),
        (claude_code_adapter, claude_code_adapter.ClaudeCodeCliAdapter(), "discover_cli_version"),
        (codex_adapter, codex_adapter.CodexCliAdapter(), "discover_cli_version"),
        (custom_cli_adapter, custom_cli_adapter.CustomCliAdapter("test", command_template="cursor-agent"),
         "discover_cli_models"),
        (custom_cli_adapter, custom_cli_adapter.CustomCliAdapter("test", command_template="cursor-agent"),
         "discover_cli_version"),
    ],
)
def test_probe_keeps_event_loop_running_during_discovery(monkeypatch, adapter_module, adapter, slow_helper):
    monkeypatch.setattr(shutil, "which", lambda command: command)
    discovery_started = threading.Event()
    discovery_finished = threading.Event()
    ticks_during_discovery = 0

    def slow_discovery(*args):
        discovery_started.set()
        time.sleep(2)
        discovery_finished.set()
        return ["test-model"] if slow_helper == "discover_cli_models" else "test-version"

    async def codex_models(binary):
        return ["test-model"]

    monkeypatch.setattr(
        adapter_module, "discover_cli_version",
        slow_discovery if slow_helper == "discover_cli_version" else lambda path: "test-version",
    )
    if adapter_module is codex_adapter:
        monkeypatch.setattr(adapter_module, "discover_codex_cli_models", codex_models)
    else:
        monkeypatch.setattr(
            adapter_module, "discover_cli_models",
            slow_discovery if slow_helper == "discover_cli_models" else lambda executor, binary: ["test-model"],
        )

    async def exercise():
        nonlocal ticks_during_discovery
        probe = asyncio.create_task(adapter.probe())
        while not probe.done():
            if discovery_started.is_set() and not discovery_finished.is_set():
                ticks_during_discovery += 1
            await asyncio.sleep(0.01)
        return await probe

    profile = asyncio.run(exercise())
    assert ticks_during_discovery >= 2
    assert profile.health == "READY"
    assert profile.available_models == ["test-model"]
    assert profile.cli_version == "test-version"
