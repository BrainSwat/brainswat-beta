"""Test-session setup shared by every test module."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from ma_worker import balance, private_node
from ma_worker.workspace_git import without_git_credential_helpers

# B75: every git child process of the test session must be non-interactive. Tests start throwaway brokers on
# random ports and fetch/clone from them, sometimes with credentials in the URL; a prompt (terminal or the
# Git Credential Manager login window on Windows) would hang the run, and the developer's helpers (e.g.
# `store`) would save those test tokens into ~/.git-credentials and later replay stale ones. This runs at
# conftest import, before any test spawns git, and every subprocess inherits os.environ.
#
# The helper reset goes through GIT_CONFIG_PARAMETERS (what `git -c credential.helper=` sets; honoured by
# every git we support, including the dev machine's 2.25), appended to any existing entries. GIT_CONFIG_COUNT
# (2.31+) and GIT_CONFIG_GLOBAL (2.32+) would not work on 2.25, and swapping HOME would hide the developer's
# user.name/email and other settings the tests rely on.
os.environ["GIT_CONFIG_PARAMETERS"] = without_git_credential_helpers(os.environ.get("GIT_CONFIG_PARAMETERS", ""))
os.environ["GIT_TERMINAL_PROMPT"] = "0"
os.environ["GCM_INTERACTIVE"] = "never"
# Never inherit a task's env lock context; tests must not read the caller's current task lock.
os.environ.pop("MA_ENV_LOCK_CONTEXT", None)
# Adapters under test read the developer's own CLI settings. Without this, a developer whose Claude Code or DeepSeek
# Harness is signed in to DeepSeek would send the real key there with every probe. Nothing listens on this port.
balance.API_ORIGIN = balance.PLATFORM_ORIGIN = "http://127.0.0.1:9"
# No test downloads a Node.js.
private_node.DIST = "http://127.0.0.1:9/dist"


@pytest.fixture(autouse=True)
def _no_private_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Worker that a test starts says where its own Node.js would be; the next test begins without."""
    monkeypatch.setattr(private_node, "_home", None)


def pytest_configure(config: pytest.Config) -> None:
    # Stop git discovery at the system temp directory, including when it is under the user's home on Windows.
    temp_root = str(Path(tempfile.gettempdir()).resolve())
    existing_ceiling = os.environ.get("GIT_CEILING_DIRECTORIES", "")
    ceiling_parts = [part for part in existing_ceiling.split(os.pathsep) if part]
    if temp_root not in ceiling_parts:
        ceiling_parts.append(temp_root)
    env = pytest.MonkeyPatch()
    env.setenv("GIT_CEILING_DIRECTORIES", os.pathsep.join(ceiling_parts))
    # The shared pytest-of-* directory can have ACLs from another Windows security context.
    if os.name == "nt" and config.getoption("basetemp") is None and not os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        pytest_temp = tempfile.TemporaryDirectory(prefix="ma-pytest-", ignore_cleanup_errors=True)
        config.add_cleanup(pytest_temp.cleanup)
        env.setenv("PYTEST_DEBUG_TEMPROOT", pytest_temp.name)
    config.add_cleanup(env.undo)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep one slice of the suite when `MA_TEST_SHARD` is "i/n" (CI splits the slow Windows run into n jobs).

    A test's slice comes from a checksum of its node id, so every process (xdist workers included) agrees and the
    n slices together are exactly the whole suite. Unset, nothing changes.

    Tests marked `timing` are skipped unless `MA_TEST_TIMING=1`.
    """
    if os.environ.get("MA_TEST_TIMING", "").strip() != "1":
        # `timing` tests wait on real processes against the clock; on a busy machine they fail without a defect.
        # They run where the machine is quiet and the result is read by a person: CI, or on purpose.
        skip_timing = pytest.mark.skip(reason="time-sensitive: set MA_TEST_TIMING=1 to run")
        for item in items:
            if item.get_closest_marker("timing"):
                item.add_marker(skip_timing)
    shard = os.environ.get("MA_TEST_SHARD", "").strip()
    if not shard:
        return
    import zlib

    index, count = (int(part) for part in shard.split("/"))
    if not 1 <= index <= count:
        raise pytest.UsageError(f"MA_TEST_SHARD must be i/n with 1 <= i <= n, got {shard!r}")
    kept, dropped = [], []
    for item in items:
        (kept if zlib.crc32(item.nodeid.encode("utf-8")) % count == index - 1 else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept
