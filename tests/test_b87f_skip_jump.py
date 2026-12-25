"""B87 ⑥: pytest counts are read from verification output, and a jump in skipped tests is flagged for review."""

from __future__ import annotations

import httpx
import pytest

from helpers import NO_GAPS, make_report, passing_result, sample_project_cfg, sample_task
from ma_brain.handoff_policy import compact_event, compact_report
from ma_broker.scheduling.verification_counts import parse_pytest_counts, skip_jump_warnings
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app

PROJECT = "b87f"
AGENT = "local-mock-1"


@pytest.mark.parametrize(("output", "expected"), [
    ("1485 passed, 4 skipped in 262.88s (0:04:22)", {"passed": 1485, "skipped": 4}),
    ("==== 1590 passed, 5 skipped in 286.87s (0:04:46) ====", {"passed": 1590, "skipped": 5}),
    (
        "tests/a.py F\n== 3 failed, 10 passed, 2 xfailed, 1 xpassed, 7 deselected, 3 warnings, 1 error in 1.20s ==",
        {"passed": 10, "failed": 3, "xfailed": 2, "xpassed": 1, "deselected": 7, "warnings": 3, "errors": 1},
    ),
    ("== 2 errors in 0.3s ==", {"errors": 2}),
    ("6 workers [1590 items]\n...ss...\n1582 passed, 4 skipped in 77.22s (0:01:17)", {"passed": 1582, "skipped": 4}),
    ("\x1b[32m== 5 passed in 0.5s ==\x1b[0m", {"passed": 5}),
    ("== 1 passed, 2 skipped in 1s ==\nlater noise", {"passed": 1, "skipped": 2}),
    ("no tests ran in 0.01s", {}),
])
def test_summary_lines_parse_into_counts(output, expected):
    counts = parse_pytest_counts(output)
    assert counts is not None
    assert {key: value for key, value in counts.items() if value} == expected


@pytest.mark.parametrize("output", [None, "", "1 passed", "garbage\nmore", "FAILED x.py::t - assert 1 passed in 2s", 42])
def test_output_without_a_summary_line_gives_none(output):
    assert parse_pytest_counts(output) is None


def check(name, output):
    return {**passing_result(name), "output_tail": output}


def run(name="unit-tests", skipped=4, agent="desk-codex"):
    return {"agent_id": agent, "verification_results": [check(name, f"100 passed, {skipped} skipped in 2.0s")]}


@pytest.mark.parametrize(("before", "after", "warns"), [(4, 84, True), (4, 6, False), (0, 3, False), (0, 5, True), (84, 84, False)])
def test_warning_needs_a_real_jump(before, after, warns):
    warnings = skip_jump_warnings(run(skipped=after), [("t-prev", run(skipped=before))])
    if warns:
        assert warnings == [
            f"unit-tests: skipped {before} -> {after} (last accepted: t-prev); a tool may be missing on desk-codex"
        ]
    else:
        assert warnings == []


def test_warning_compares_with_the_most_recent_accepted_report_that_has_the_same_check():
    previous = [
        ("t-newest", run(name="lint", skipped=0)),
        ("t-newer", {"verification_results": [check("unit-tests", "no summary here")]}),
        ("t-older", run(skipped=80)),
        ("t-oldest", run(skipped=2)),
    ]
    assert skip_jump_warnings(run(skipped=84), previous) == []  # t-older is the baseline, not t-oldest.
    assert skip_jump_warnings(run(skipped=84), [("t-other", run(name="other", skipped=0))]) == []
    assert skip_jump_warnings(run(skipped=84), []) == []
    assert skip_jump_warnings({"verification_results": [check("unit-tests", "garbage")]}, previous) == []


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def live(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg(PROJECT))
    sched.register_worker({
        "schema_version": "1.0", "node_id": "node-a", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": AGENT, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": [], "max_concurrency": 1, "current_load": 0,
        }],
    })
    run_id = sched.create_or_update_run(project_id=PROJECT, goal="B87f")["run_id"]
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            yield sched, client, run_id
    finally:
        app.state.storage.close()


def finish(sched, run_id, task_id, skipped, *, accept):
    sched.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title=task_id),
    ])
    (claim,) = sched.claim_tasks(node_id="node-a", executor_ids=[AGENT])
    results = [check("unit-tests", f"== 200 passed, {skipped} skipped in 3.1s ==")]
    response = sched.submit_report(make_report(claim, idempotency_key=task_id, verification_results=results))
    assert response["task_status"] == "IN_REVIEW", response
    if accept:
        # No Git repository here; acceptance itself is covered elsewhere. The warning only reads the ACCEPTED state.
        with sched.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'ACCEPTED', updated_at = ? WHERE task_id = ?", (utc_now_iso(), task_id))
    return response


@pytest.mark.anyio
async def test_task_report_and_task_detail_carry_the_warning_only_when_skips_jump(live):
    sched, client, run_id = live
    finish(sched, run_id, "t-baseline", 4, accept=True)
    finish(sched, run_id, "t-steady", 5, accept=False)
    finish(sched, run_id, "t-jump", 84, accept=False)

    steady = sched.get_task_report(project_id=PROJECT, task_id="t-steady")
    assert "warnings" not in steady
    assert "warnings" not in compact_report(steady)

    jump = sched.get_task_report(project_id=PROJECT, task_id="t-jump")
    expected = [f"unit-tests: skipped 4 -> 84 (last accepted: t-baseline); a tool may be missing on {AGENT}"]
    assert jump["warnings"] == expected
    assert compact_report(jump)["warnings"] == expected
    brain = await client.get("/api/v1/brain/tasks/t-jump/report", params={"project_id": PROJECT})
    assert brain.status_code == 200, brain.text
    assert brain.json()["warnings"] == expected

    detail = (await client.get("/api/live/tasks/t-jump")).json()
    (attempt,) = detail["attempts"]
    assert attempt["verification_warnings"] == expected
    (attempt,) = (await client.get("/api/live/tasks/t-steady")).json()["attempts"]
    assert "verification_warnings" not in attempt

    # The baseline itself has nothing earlier to compare with.
    assert "warnings" not in sched.get_task_report(project_id=PROJECT, task_id="t-baseline")

    # The Brain decides from the review digest in await_events, so the digest carries it too.
    digests = {
        event["task_id"]: compact_event(event)["digest"]
        for event in sched.list_events_since(project_id=PROJECT) if event["event_type"] == "task.submitted"
    }
    assert digests["t-jump"]["warnings"] == expected
    assert "warnings" not in digests["t-steady"] and "warnings" not in digests["t-baseline"]
