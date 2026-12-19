"""Live verification progress through the Harness, heartbeat and Broker."""

import asyncio
import json
import sys
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from ma_broker.scheduling.progress import progress_view, sanitize_progress
from ma_worker import win_job
from ma_worker.adapters.base import ExecutionInvocation
from ma_worker.harness import VerificationRunOutcome
from ma_worker.progress import ExecutionProgress
from tests.test_worker_verification_commands import command_line, make_worker, run_checks


def test_managed_verification_reports_bounded_tail_at_five_second_intervals(tmp_path):
    script = tmp_path / "emit.py"
    script.write_text(
        "from pathlib import Path\n"
        "import time\n"
        "print('older marker')\n"
        "for letter in 'ABCDE': print(letter * 220)\n"
        "print('   ')\n"
        "print('sk-', end='', flush=True)\n"
        "while not Path('first-update').exists(): time.sleep(0.02)\n"
        "print('x' * 25)\n"
        "for number in range(4): print(f'line {number}')\n"
        "while not Path('second-update').exists(): time.sleep(0.02)\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    updates = []

    def record(progress):
        updates.append((time.monotonic(), progress))
        if progress["name"] == "unit" and progress["tail"]:
            signal = "second-update" if "line 3" in progress["tail"] else "first-update"
            (tmp_path / signal).touch()

    outcome = run_checks(tmp_path, [
        {"name": "unit", "cmd": command_line("python", "-u", str(script)), "timeout_sec": 25},
        {"name": "git-version", "cmd": "git --version"},
        {"name": "skipped", "cmd": "python -V"},
    ], on_progress=record)

    assert [result["name"] for result in outcome.results] == ["git-version", "unit", "skipped"]
    assert outcome.results[1]["exit_code"] == 7
    assert outcome.results[2]["skipped"]
    assert [p["name"] for _, p in updates] == ["git-version", "unit", "unit", "unit"]
    assert [p["index"] for _, p in updates] == [1, 2, 2, 2]
    assert all(p["total"] == 3 and p["started_at"].endswith("Z") for _, p in updates)
    (_, git_start), (start, unit_start), (first, first_update), (second, second_update) = updates
    assert git_start["tail"] == unit_start["tail"] == ""
    assert unit_start["started_at"] == first_update["started_at"] == second_update["started_at"]
    # asyncio timers can run up to one clock-resolution early.
    assert first - start >= 4.98
    assert second - first >= 4.98
    tail = first_update["tail"]
    assert len(tail) == 600
    assert tail.splitlines()[-3:] == [letter * 160 for letter in "CDE"]
    assert "older marker" not in tail and "sk-" not in tail
    assert second_update["tail"].splitlines() == ["[REDACTED_SECRET]", "line 0", "line 1", "line 2", "line 3"]


@pytest.mark.parametrize("padding_size", [512 * 1024, 5 * 1024 * 1024])
def test_managed_command_bounds_live_output_before_decoding(tmp_path, monkeypatch, padding_size):
    monkeypatch.setattr(win_job, "_OUTPUT_PROGRESS_INTERVAL_SEC", 0.05)
    code = (
        "from pathlib import Path\n"
        "import sys, time\n"
        "sys.stdout.buffer.write(b'x' * int(sys.argv[1]) + b'\\n')\n"
        "sys.stdout.buffer.write(b'y' * (48 * 1024) + b'\\n')\n"
        "for i in range(5): sys.stdout.buffer.write(f'line {i}\\n'.encode('ascii'))\n"
        "sys.stdout.flush()\n"
        "while not Path('received').exists(): time.sleep(0.02)\n"
    )
    samples = []

    def record(sample):
        samples.append(sample)
        if sample.endswith("line 4\n"):
            (tmp_path / "received").touch()

    exit_code, output, timed_out = asyncio.run(win_job.run_managed_command(
        [sys.executable, "-c", code, str(padding_size)], cwd=tmp_path, timeout_sec=10, on_output=record,
    ))

    assert (exit_code, timed_out) == (0, False)
    assert all(len(sample.encode("utf-8")) <= 64 * 1024 for sample in samples)
    expected_lines = ["y" * (48 * 1024), *(f"line {i}" for i in range(5))]
    assert samples[-1].splitlines() == expected_lines
    assert output.splitlines()[-6:] == expected_lines
    if padding_size > win_job.MAX_CAPTURE_BYTES:
        assert output.startswith("[earlier output truncated]\n")
    else:
        assert output.startswith("x" * padding_size + "\n")


def verification_block(**values):
    return {"name": "unit", "index": 2, "total": 3, "started_at": "2026-12-11T01:02:03Z", "tail": "", **values}


def test_broker_keeps_valid_verification_and_bounds_long_tail():
    block = verification_block(tail="one\ntwo")
    assert sanitize_progress({"verification": block, "unknown": "ignored"}) == {"verification": block}

    oversized = verification_block(tail="\r\n".join(["older", "", *[letter * 200 for letter in "ABCDE"]]))
    clean = sanitize_progress({"verification": oversized})["verification"]
    assert set(clean) == set(block)
    assert len(clean["tail"]) == 600
    assert clean["tail"].splitlines()[-3:] == [letter * 160 for letter in "CDE"]
    assert all(0 < len(line) <= 160 for line in clean["tail"].splitlines())
    assert "older" not in clean["tail"]


@pytest.mark.parametrize("block", [
    [], {}, verification_block(name=""), verification_block(name="x" * 65),
    verification_block(index=True), verification_block(index=0), verification_block(index=4),
    verification_block(total=3.0), verification_block(total=10**10),
    verification_block(started_at="2026-12-11"), verification_block(started_at="2026-12-11T01:02:03+01:00"),
    verification_block(started_at="x" * 41), verification_block(tail=["line"]),
    verification_block(extra="unexpected"),
])
def test_broker_drops_malformed_verification_block(block):
    assert sanitize_progress({"verification": block, "last_action": "kept"}) == {"last_action": "kept"}


@pytest.mark.parametrize("fails", [False, True])
def test_worker_heartbeat_carries_verification_only_while_running(tmp_path, monkeypatch, fails):
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    worker = make_worker(tmp_path, respond)
    invocation = ExecutionInvocation(
        task_id="t1", attempt_no=1, lease_id="l1", worktree_path=tmp_path, prompt_file=tmp_path / "prompt.md",
        output_summary_path=tmp_path / "summary.json", artifact_dir=tmp_path / "artifacts",
    )
    tracker = ExecutionProgress(tmp_path, "HEAD")
    worker._progress["t1"] = tracker
    monkeypatch.setattr(tracker, "_diff_stats", AsyncMock(return_value=None))
    stamp = "2026-12-11T01:02:04Z"
    monkeypatch.setattr("ma_worker.progress.utc_now_iso", lambda: stamp)
    block = verification_block()
    with_output = {**block, "tail": "test output"}

    async def run_checks(*, on_progress, **kwargs):
        on_progress(block)
        assert tracker.last_output_at is None
        await worker._send_heartbeat("t1", "l1", "EXECUTING_AGENT")
        on_progress(with_output)
        assert tracker.last_output_at == stamp
        await worker._send_heartbeat("t1", "l1", "EXECUTING_AGENT")
        monkeypatch.setattr("ma_worker.progress.utc_now_iso", lambda: "2026-12-11T01:02:09Z")
        on_progress(with_output)
        assert tracker.last_output_at == stamp
        if fails:
            raise RuntimeError("verification failed unexpectedly")
        return VerificationRunOutcome(all_required_passed=True)

    monkeypatch.setattr(worker.harness, "run_checks", run_checks)

    async def run():
        if fails:
            with pytest.raises(RuntimeError, match="verification failed unexpectedly"):
                await worker._verify_task(invocation, "p1", [])
        else:
            await worker._verify_task(invocation, "p1", [])
        await worker._send_heartbeat("t1", "l1", "EXECUTING_AGENT")

    asyncio.run(run())
    assert [heartbeat["stage"] for heartbeat in sent] == ["VERIFYING", "VERIFYING", "VERIFYING", "EXECUTING_AGENT"]
    assert "verification" not in sent[0]["progress"]
    assert sent[1]["progress"]["verification"] == block
    assert sent[2]["progress"]["verification"] == with_output
    assert sent[2]["progress"]["last_output_at"] == stamp
    assert "verification" not in sent[3]["progress"]
    stored = json.dumps(sanitize_progress(sent[2]["progress"]))
    assert progress_view(stored, 600, stage="VERIFYING")["verification"] == with_output
    assert "verification" not in progress_view(stored, 600, stage="PUSHING")
