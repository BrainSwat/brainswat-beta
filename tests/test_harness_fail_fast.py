"""Execution order and skipped results from the Worker verification Harness."""

from unittest.mock import AsyncMock

import pytest

from ma_broker.scheduling.common import _report_digest, _verification_gate_failures
from ma_broker.scheduling.recovery import RecoveryMixin
from ma_worker.harness import VerificationHarness
from tests.test_worker_verification_commands import command_line, run_checks


@pytest.mark.parametrize("failure_kind", ["nonzero", "spec-blocker"])
def test_required_failure_skips_later_process(tmp_path, failure_kind):
    fail_cmd = (command_line("python", "-c", "raise SystemExit(7)") if failure_kind == "nonzero"
                else "python -V\npython -V")
    later_cmd = command_line("python", "-c", "from pathlib import Path; Path('started').touch()")
    commands = [
        {"name": "first", "cmd": fail_cmd, "required": True},
        {"name": "later", "cmd": later_cmd, "required": True},
    ]
    outcome = run_checks(tmp_path, commands)

    assert not outcome.all_required_passed
    assert len(outcome.log_files) == 1
    assert not (tmp_path / "started").exists()
    assert bool(outcome.spec_blockers) == (failure_kind == "spec-blocker")
    failed, skipped = outcome.results
    assert not failed["passed"] and failed["exit_code"] != 0
    assert skipped == {
        **commands[1],
        "passed": False,
        "skipped": True,
        "exit_code": None,
        "duration_ms": 0,
        "output_tail": "Not run: required check 'first' failed first.",
    }

    spec = {"verification": {"commands": commands}}
    report = {"verification_results": outcome.results}
    failures = _verification_gate_failures(spec, report)
    assert failures == [
        f"required check 'first' failed (exit {failed['exit_code']})",
        "required check 'later' was not run",
    ]
    assert _report_digest(report, failures)["checks"][1] == {
        "name": "later", "passed": False, "skipped": True,
    }
    feedback = RecoveryMixin._retry_failure_feedback(spec, report, "FAILED_VERIFICATION")
    assert f"- first (exit {failed['exit_code']})" in feedback
    assert "Verification checks not run:\n- later" in feedback


def test_optional_failure_allows_later_process(tmp_path):
    outcome = run_checks(tmp_path, [
        {"name": "optional", "cmd": command_line("python", "-c", "raise SystemExit(7)"), "required": False},
        {"name": "required", "cmd": '''python -c "print('ran')"'''},
    ])

    assert outcome.all_required_passed
    assert [r["exit_code"] for r in outcome.results] == [7, 0]
    assert outcome.results[1]["output_tail"] == "ran"


@pytest.mark.parametrize("git_checks, expected_order", [
    ([{"name": "diff-check", "cmd": "git diff --check"}], ["diff-check", "test", "lint"]),
    ([
        {"name": "status", "cmd": '"git" status --short', "shell": True},
        {"name": "diff-check", "cmd": "git diff --check"},
    ], ["status", "diff-check", "test", "lint"]),
])
def test_git_checks_run_first_with_stable_order(tmp_path, monkeypatch, git_checks, expected_order):
    execute = AsyncMock(return_value=(0, "", False, None, 0))
    monkeypatch.setattr(VerificationHarness, "_run_check", execute)
    commands = [
        {"name": "test", "cmd": "python -m pytest git"},
        {"name": "lint", "cmd": "python -V"},
        *git_checks,
    ]
    outcome = run_checks(tmp_path, commands)

    by_name = {c["name"]: c["cmd"] for c in commands}
    assert [call.args[1] for call in execute.await_args_list] == [by_name[name] for name in expected_order]
    assert [r["name"] for r in outcome.results] == expected_order
