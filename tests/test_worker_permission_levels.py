"""Permission levels on the Worker: what a claim's level does to a run, its prompt and its report."""

from __future__ import annotations

import asyncio
import json
import subprocess
from unittest.mock import AsyncMock, patch

import pytest

from ma_core.config import utc_now_iso
from ma_core.permission_levels import PERMISSION_CAPABILITY
from ma_core.schemas import validate_payload
from ma_worker.adapters import (
    AgyCliOrSdkAdapter, ClaudeCodeCliAdapter, CodexCliAdapter, CustomCliAdapter, ExecutionInvocation, MockAdapter,
)
from ma_worker.adapters.acp_adapter import AcpAdapter
from ma_worker.adapters.base import ExecutionEvent, ExecutionHandle, permission_request
from ma_worker.callback_mcp import write_executor_summary
from ma_worker.daemon import permission_note
from ma_worker.discovery import worker_identity
from test_f59_project_prepare import PROJECT, WORKER, broker, claim, daemon_for, run, task  # noqa: F401

NEEDS_NET = {"level": "edit_net", "reason": "The package has to be downloaded."}


def execute(broker, daemon, item, level, edit=None):  # noqa: F811
    """One attempt through the Worker with the mock, or with `edit` in its place."""
    item["git_remote_path"] = f"/repos/{PROJECT}.git"
    if level:
        item["permission"] = {"level": level}
    adapter = daemon.adapters.setdefault(WORKER, MockAdapter(WORKER))
    with (
        patch.object(adapter, "stream_events", side_effect=edit or adapter.stream_events),
        patch.object(daemon, "_send_heartbeat", AsyncMock()),
        patch.object(daemon, "_upload_artifacts_typed", AsyncMock(return_value=[])) as uploaded,
        patch.object(daemon, "_submit_report_with_spool", AsyncMock(side_effect=broker.submit_report)),
    ):
        result = asyncio.run(daemon.process_claimed_task(item))
    traces = {path.name: path.read_text(encoding="utf-8") for path, _ in uploaded.await_args.args[-1]}
    return result["report"], traces


def files_of(broker, commit):  # noqa: F811
    repo = broker.config.bare_repos_dir / f"{PROJECT}.git"
    listed = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", commit], cwd=repo, capture_output=True, text=True, check=True,
    )
    return set(listed.stdout.split())


def test_a_stop_for_permission_keeps_the_work_and_the_next_attempt_goes_on_from_it(broker, tmp_path):  # noqa: F811
    run_id = run(broker)
    wanted = {**task(run_id), "title": "[MOCK_NEEDS_NET] Add a package", "scope": {"paths": ["*"]}}
    broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[wanted])
    daemon = daemon_for(broker, tmp_path)
    (item,) = claim(broker)
    stopped, traces = execute(broker, daemon, item, "edit")
    assert (stopped["status"], stopped["needs_permission"]["level"]) == ("BLOCKED_NEEDS_DECISION", "edit_net")
    # Neither the checks nor the fix rounds run on work that is unfinished on purpose.
    assert (stopped["local_fix_rounds_used"], stopped["verification_results"]) == (0, [])
    assert stopped["git"]["pushed"] and stopped["git"]["head_commit"] != stopped["git"]["base_commit"]
    assert "Permission level: edit\n" in traces["transcript.log"] + "\n"
    assert permission_note("edit") in traces["prompt.md"]
    (row,) = broker.storage.query_all("SELECT status FROM tasks WHERE task_id = 't1'")
    assert row["status"] == "NEEDS_DECISION"

    broker.retry_failed_task(project_id=PROJECT, task_id="t1")
    (item,) = claim(broker)
    finished, _ = execute(broker, daemon, item, "edit_net")
    assert finished["status"] == "SUCCESS", finished
    assert "needs_permission" not in finished
    assert {"t1_part.txt", "t1_impl.py"} <= files_of(broker, finished["git"]["head_commit"])


@pytest.mark.parametrize(("level", "asked", "sent"), [
    ("edit_net", "full", True), ("edit_net", "edit_net", False), ("full", "full", False), ("", "edit_net", False),
])
def test_only_a_level_above_the_run_s_own_is_a_request(broker, tmp_path, level, asked, sent):  # noqa: F811
    run_id = run(broker)
    broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, verify_cmd="git --version")])

    async def edit(handle):
        handle.invocation.output_summary_path.write_text(json.dumps({
            "executor_status": "BLOCKED_NEEDS_DECISION", "summary": "Stopped.",
            "needs_permission": {"level": asked, "reason": "It is needed."},
        }), encoding="utf-8")
        yield ExecutionEvent(kind="finished", message="Finished")

    daemon = daemon_for(broker, tmp_path)
    (item,) = claim(broker)
    report, traces = execute(broker, daemon, item, level, edit)
    assert report["status"] == "BLOCKED_NEEDS_DECISION"
    assert report.get("needs_permission") == ({"level": asked, "reason": "It is needed."} if sent else None)
    # Everything else is an ordinary question to the planner, and the checks run as before.
    assert bool(report["verification_results"]) is not sent
    assert ("## Permissions of This Run" in traces["prompt.md"]) is bool(level)


def test_a_resumed_session_reads_the_level_it_now_has(broker, tmp_path):  # noqa: F811
    run_id = run(broker)
    broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, verify_cmd="git --version")])
    daemon = daemon_for(broker, tmp_path)
    (item,) = claim(broker)
    item["task_spec"].setdefault("context_pack", {}).update(resume_session_id="s-1", followup_prompt="Go on.")
    seen = []

    async def edit(handle):
        seen.append(handle.invocation)
        yield ExecutionEvent(kind="finished", message="Finished")

    execute(broker, daemon, item, "edit_net", edit)
    (invocation,) = seen
    assert invocation.permission_level == "edit_net"
    assert invocation.followup_prompt == f"Go on.\n\n{permission_note('edit_net')}"


def test_the_note_offers_only_levels_above_the_run_s_own():
    assert permission_note("") == ""
    offered = {level: "needs_permission" in permission_note(level) for level in ("read", "edit", "edit_net", "full")}
    assert offered == {"read": False, "edit": True, "edit_net": True, "full": False}
    assert '"level": "edit_net"' in permission_note("edit") and '"level": "full"' in permission_note("edit_net")


@pytest.fixture
def invocation(tmp_path):
    paths = {"worktree_path": tmp_path, "artifact_dir": tmp_path, "prompt_file": tmp_path / "p.md"}
    return lambda **fields: ExecutionInvocation(
        task_id="t1", attempt_no=1, lease_id="l1", output_summary_path=tmp_path / "executor-summary.json", **paths,
        **fields,
    )


def test_the_lower_of_level_and_sandbox_mode_holds(invocation):
    for mode, level, expected in (
        ("read-only", "full", ("read-only", "read")), ("workspace-write", "read", ("read-only", "read")),
        ("workspace-write", "edit", ("workspace-write", "edit")), ("read-only", "", ("read-only", "")),
    ):
        made = invocation(sandbox_mode=mode, permission_level=level)
        assert (made.sandbox_mode, made.permission_level) == expected
    with pytest.raises(ValueError):
        invocation(permission_level="root")


def every_executor(test):
    return pytest.mark.parametrize("make", [
        CodexCliAdapter, ClaudeCodeCliAdapter, AgyCliOrSdkAdapter, MockAdapter,
        lambda agent: CustomCliAdapter(agent, command_template="tool"),
        lambda agent: AcpAdapter(agent, command=["tool"]),
    ], ids=["codex", "claude_code", "agy", "mock", "custom", "acp"])(test)


@every_executor
def test_a_worker_reports_what_each_executor_cannot_hold(make, monkeypatch):
    monkeypatch.setenv("PATH", "")  # none is installed: the answer must not wait for the program
    profile = {
        "schema_version": "1.0", "node_id": "node", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [asyncio.run(make("a1").probe()).to_registration_dict()], **worker_identity(),
    }
    validate_payload("worker-profile.schema.json", profile)
    assert {"read", "edit", "edit_net"} <= set(profile["executors"][0]["permission_gaps"])
    assert PERMISSION_CAPABILITY in profile["worker_capabilities"]


@every_executor
def test_every_executor_s_request_is_read(invocation, make):
    summary = {"executor_status": "BLOCKED_NEEDS_DECISION", "summary": "Stopped.", "needs_permission": NEEDS_NET}
    made = invocation(permission_level="edit")
    ref = {"session_id": "", "status": "SUCCESS", "summary_mtime": None}
    collect = make("a1").collect_summary
    if make in (CodexCliAdapter, ClaudeCodeCliAdapter, AgyCliOrSdkAdapter):  # their final message counts as well
        final = {**ref, "final_message": json.dumps(summary), "result": {"result": json.dumps(summary)}}
        assert asyncio.run(collect(ExecutionHandle("e", "a1", made, final))).needs_permission == NEEDS_NET
    made.output_summary_path.write_text(json.dumps(summary), encoding="utf-8")
    assert asyncio.run(collect(ExecutionHandle("e", "a1", made, ref))).needs_permission == NEEDS_NET


@pytest.mark.parametrize(("asked", "expected"), [
    ({"level": "full"}, {"level": "full", "reason": "Stopped."}),  # the summary stands in for a missing reason
    ({"level": "full", "reason": "x" * 400}, {"level": "full", "reason": "x" * 300}),
    ({"level": "read", "reason": "r"}, None), ({"level": "root", "reason": "r"}, None), ("full", None), (None, None),
])
def test_a_request_names_a_real_level(asked, expected):
    assert permission_request({"needs_permission": asked, "summary": "Stopped."}) == expected


def test_the_callback_tool_takes_a_request(tmp_path):
    target = tmp_path / "executor-summary.json"

    def submit(status, asked):
        write_executor_summary(
            output_summary_path=target, artifacts_root=tmp_path, executor_status=status, summary="Stopped.",
            needs_permission=asked,
        )

    submit("BLOCKED_NEEDS_DECISION", NEEDS_NET)
    assert json.loads(target.read_text(encoding="utf-8"))["needs_permission"] == NEEDS_NET
    for status, asked in (("SUCCESS", NEEDS_NET), ("BLOCKED_NEEDS_DECISION", {"level": "root", "reason": "r"})):
        with pytest.raises(ValueError):
            submit(status, asked)
