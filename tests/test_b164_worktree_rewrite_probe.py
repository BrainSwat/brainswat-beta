"""B164: the node diagnostic checks that a file already in the worktree directory can be rewritten and replaced.

Failures are simulated by replacing the two small steps, not with file permissions, so the tests mean the same on
Windows and POSIX.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from ma_core.config import WorkerConfig
from ma_worker import discovery
from ma_worker.daemon import WorkerDaemon


def _denied(*_args):
    raise PermissionError(13, "Permission denied")


def test_a_normal_directory_passes_and_nothing_is_left_behind(tmp_path):
    ok, detail = discovery.probe_rewrite(tmp_path / "wt")
    assert (ok, detail) == (True, str(tmp_path / "wt"))
    assert list((tmp_path / "wt").iterdir()) == []


@pytest.mark.parametrize(("step", "words"), [
    ("_rewrite_in_place", "rewrite an existing file in place"),
    ("_replace_over", "replace an existing file"),
])
def test_a_directory_where_existing_files_cannot_be_changed_fails_with_the_step_named(tmp_path, monkeypatch, step, words):
    monkeypatch.setattr(discovery, step, _denied)
    ok, detail = discovery.probe_rewrite(tmp_path)
    assert ok is False
    assert detail.startswith(f"Could not {words} in {tmp_path}")
    assert "Permission denied" in detail
    assert list(tmp_path.iterdir()) == []  # the probe cleans up after a failure too


def test_a_write_that_silently_changes_nothing_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "_rewrite_in_place", lambda path: None)
    ok, detail = discovery.probe_rewrite(tmp_path)
    assert (ok, "kept its old content" in detail) == (False, True)


def test_creating_files_alone_no_longer_counts_as_a_usable_work_directory(tmp_path, monkeypatch):
    """What the tester met: new files can be written, existing ones cannot be changed."""
    monkeypatch.setattr(discovery, "_replace_over", _denied)
    env = discovery.probe_host_environment(tmp_path)
    assert env["local_root_writable"] is True
    assert env["worktree_rewrite"] is False
    assert str(tmp_path / "wt") in env["worktree_rewrite_detail"]


@pytest.mark.parametrize("kind", ["ping", "probe"])
def test_node_diagnostics_report_the_check_and_fail_on_it(tmp_path, monkeypatch, kind):
    worker = WorkerDaemon(WorkerConfig(
        node_id="node-a", local_root=tmp_path, broker_url="http://broker",
        worker_token_ref="literal:test", hmac_secret_ref="literal:test",
    ), transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    monkeypatch.setattr("ma_worker.diagnostics.discover_host_tools", lambda: [])

    def check(result: dict) -> dict:
        return next(c for c in result["checks"] if c["name"] == "worktree_rewrite")

    good = asyncio.run(worker.run_diagnostic({"diag_id": f"diag-{kind}-1", "kind": kind}))
    assert check(good) == {"name": "worktree_rewrite", "passed": True, "detail": str(worker.config.worktrees_dir)}

    monkeypatch.setattr(discovery, "_rewrite_in_place", _denied)
    bad = asyncio.run(worker.run_diagnostic({"diag_id": f"diag-{kind}-2", "kind": kind}))
    assert check(bad)["passed"] is False
    assert "rewrite an existing file in place" in check(bad)["detail"]
    assert bad["status"] == "FAILED"
