"""Local Windows/macOS Worker Daemon, Verification Harness, Win32 Job governance, and Adapters.

Re-exports resolve lazily (PEP 562), as in ``ma_core``: an agent CLI starts ``ma_worker.env_mcp`` anew for each task with
an Env, and it needs neither the daemon nor the adapters.
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS = {
    "ManagedProcess": "ma_worker.win_job",
    "VerificationHarness": "ma_worker.harness",
    "WorkerDaemon": "ma_worker.daemon",
    "run_managed_command": "ma_worker.win_job",
    "spawn_managed_process": "ma_worker.win_job",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'ma_worker' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
