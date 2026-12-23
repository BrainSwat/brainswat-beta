"""Worker-side verification for claims that can outlive Broker admission."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import shlex
import subprocess
import sys
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from ma_core.config import WorkerConfig
from ma_core.schemas import validate_payload
from ma_git.worktree_manager import HygieneResult
from ma_worker import discovery, win_job
from ma_worker.adapters.base import ExecutorOutputSummary
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.discovery import discover_verification_programs, resolve_verification_program
from ma_worker.harness import VerificationHarness
from ma_worker.progress import ExecutionProgress
from ma_worker.workspace_git import PreparedWorktree


def command_line(*argv: str) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def run_checks(tmp_path, commands, **kwargs):
    return asyncio.run(VerificationHarness(tmp_path / "artifacts").run_checks(
        project_id="p1", task_id="t1", attempt_no=1, worktree_path=tmp_path, commands=commands, **kwargs,
    ))


def test_managed_command_keeps_output_on_timeout(tmp_path):
    code = "import time; print('first marker', flush=True); print('last marker', flush=True); time.sleep(30)"
    exit_code, output, timed_out = asyncio.run(win_job.run_managed_command(
        [sys.executable, "-c", code], cwd=tmp_path, timeout_sec=2,
    ))

    assert exit_code == 124
    assert timed_out is True
    assert output.startswith("Command timed out after 2s; output captured before the timeout follows:\n")
    assert output.splitlines()[-2:] == ["first marker", "last marker"]


def test_managed_command_keeps_only_last_four_mib(tmp_path):
    code = "import sys; sys.stdout.buffer.write(b'early marker' + b'x' * (5 * 1024 * 1024) + b'last marker\\n')"
    exit_code, output, timed_out = asyncio.run(win_job.run_managed_command(
        [sys.executable, "-c", code], cwd=tmp_path,
    ))

    assert (exit_code, timed_out) == (0, False)
    note, tail = output.split("\n", 1)
    assert note == "[earlier output truncated]"
    assert len(tail) == 4 * 1024 * 1024
    assert "early marker" not in tail
    assert tail.endswith("last marker\n")


def test_managed_command_preserves_normal_output(tmp_path):
    code = r"import sys; sys.stdout.buffer.write(b'first\r\n\xff '); sys.stderr.buffer.write(b'last\n'); sys.exit(7)"
    result = asyncio.run(win_job.run_managed_command([sys.executable, "-u", "-c", code], cwd=tmp_path))

    assert result == (7, "first\r\n\ufffd last\n", False)


@pytest.mark.parametrize("pipe_open", [True, False])
def test_managed_command_stops_draining_a_pipe_without_eof(tmp_path, monkeypatch, pipe_open):
    async def run():
        stdout = asyncio.StreamReader()
        transport = Mock()
        pipe = Mock() if pipe_open else None
        transport.get_pipe_transport.return_value = pipe
        proc = SimpleNamespace(stdout=stdout, returncode=None, _transport=transport)
        managed = SimpleNamespace(proc=proc, close_handle=Mock())

        async def terminate_tree():
            stdout.feed_data(b"final output during cleanup\n")

        managed.terminate_tree = AsyncMock(side_effect=terminate_tree)
        monkeypatch.setattr(win_job, "spawn_managed_process", AsyncMock(return_value=managed))
        monkeypatch.setattr(win_job, "OUTPUT_DRAIN_WAIT_SEC", 0.05)
        result = await asyncio.wait_for(win_job.run_managed_command(
            [sys.executable], cwd=tmp_path, timeout_sec=0,
        ), timeout=5)

        managed.terminate_tree.assert_awaited_once()
        transport.get_pipe_transport.assert_called_once_with(1)
        if pipe is not None:
            pipe.close.assert_called_once()
        return result

    exit_code, output, timed_out = asyncio.run(run())
    assert (exit_code, timed_out) == (124, True)
    assert output.endswith("final output during cleanup\n")


def test_direct_argv_uses_worker_python_and_preserves_literals(tmp_path, monkeypatch):
    child_cwd = tmp_path / "check directory"
    child_cwd.mkdir()
    other_bin = tmp_path / "other bin"
    other_bin.mkdir()
    name = "python.exe" if os.name == "nt" else "python"
    shadow = other_bin / name
    shadow.write_text("This is not the Worker interpreter.", encoding="utf-8")
    shadow.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(other_bin), str(Path(sys.executable).parent))))
    monkeypatch.setenv("MA_PRIVATE_VERIFICATION_TEST", "excluded")

    code = "import json, os, sys; print(json.dumps([sys.executable, os.getcwd(), sys.argv[1:], os.getenv('MA_PRIVATE_VERIFICATION_TEST')]))"
    args = ["with spaces", "a|b&c", ""]
    # Windows' CRT quoting leaves some metacharacters unquoted when the argument has no spaces.
    cmd = command_line("python", "-c", code, args[0]) + ' "a|b&c" ""'
    outcome = run_checks(tmp_path, [{"name": "argv", "cmd": cmd, "cwd_relative": child_cwd.name}])

    assert outcome.all_required_passed, outcome.results
    exe, cwd, received, excluded = json.loads(outcome.results[0]["output_tail"])
    assert os.path.normcase(exe) == os.path.normcase(sys.executable)
    assert Path(cwd).resolve() == child_cwd.resolve()
    assert received == args
    assert excluded is None


def test_direct_program_lookup_uses_verification_path(tmp_path, monkeypatch):
    bin_dir = tmp_path / "tools"
    bin_dir.mkdir()
    executable = bin_dir / ("ma-check-runtime.exe" if os.name == "nt" else "ma-check-runtime")
    executable.touch()
    executable.chmod(0o755)
    # CreateProcess would use the parent's PATH if passed a bare name. Inspect the actual launch argv.
    launch = AsyncMock(return_value=(0, "launched", False))
    monkeypatch.setattr("ma_worker.harness.run_managed_command", launch)
    outcome = run_checks(
        tmp_path, [{"name": "path", "cmd": "ma-check-runtime -V"}],
        extra_env={"PATH": str(bin_dir)},
    )
    launch.assert_awaited_once()
    assert launch.await_args.args == ([str(executable), "-V"],)
    assert launch.await_args.kwargs["shell"] is False
    assert outcome.all_required_passed


@pytest.mark.parametrize("shell", [False, True])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_multiline_old_record_fails_even_if_last_line_would_pass(tmp_path, shell, newline):
    fail = command_line("python", "-c", "raise SystemExit(7)")
    succeed = "echo reached-last-line"
    outcome = run_checks(tmp_path, [{"name": "legacy", "cmd": fail + newline + succeed, "shell": shell}])

    assert not outcome.all_required_passed
    assert len(outcome.results) == 1
    assert outcome.results[0]["exit_code"] != 0
    assert "Split lines into separate entries" in outcome.spec_blockers[0]
    assert "reached-last-line" not in outcome.log_files[0].read_text(encoding="utf-8")


def test_shell_opt_in_and_separate_exit_results(tmp_path):
    cmd = "echo first && echo second"
    fail = command_line("python", "-c", "raise SystemExit(7)")
    blocked = run_checks(tmp_path, [{"name": "first", "cmd": cmd}])
    assert blocked.results[0]["exit_code"] == 126
    assert '"shell": true' in blocked.results[0]["output_tail"]
    assert len(blocked.spec_blockers) == 1
    assert not blocked.all_required_passed

    outcome = run_checks(tmp_path, [
        {"name": "second", "cmd": cmd, "shell": True},
        {"name": "third", "cmd": fail},
    ])
    assert [result["exit_code"] for result in outcome.results] == [0, 7]
    assert outcome.results[0]["output_tail"].splitlines()[-1] == "second"
    assert not outcome.spec_blockers
    assert not outcome.all_required_passed


def test_cwd_escape_is_a_spec_error(tmp_path):
    outcome = run_checks(tmp_path, [{"name": "escape", "cmd": "python -V", "cwd_relative": ".."}])
    assert not outcome.all_required_passed
    assert "escaping worktree" in outcome.spec_blockers[0]


@pytest.mark.parametrize(("command", "cwd", "reason"), [
    ("python -V\npython -V", "missing", "Split lines into separate entries"),
    ("python -V", "..", "escaping worktree"),
])
def test_optional_structural_error_still_blocks(tmp_path, command, cwd, reason):
    outcome = run_checks(tmp_path, [{"name": "invalid", "cmd": command, "cwd_relative": cwd, "required": False}])
    assert not outcome.all_required_passed
    assert reason in outcome.spec_blockers[0]


def test_missing_optional_cwd_keeps_failed_result_without_blocking(tmp_path):
    outcome = run_checks(tmp_path, [
        {"name": "optional", "cmd": "python -V", "cwd_relative": "missing", "required": False},
    ])
    assert outcome.all_required_passed
    assert not outcome.spec_blockers
    (result,) = outcome.results
    assert not result["passed"]
    assert "does not exist as a directory" in result["output_tail"]


def test_missing_optional_shell_keeps_failed_result_without_blocking(tmp_path, monkeypatch):
    launch = AsyncMock(side_effect=FileNotFoundError(errno.ENOENT, "shell missing"))
    monkeypatch.setattr("ma_worker.harness.run_managed_command", launch)
    outcome = run_checks(tmp_path, [{"name": "optional", "cmd": "echo check", "required": False, "shell": True}])
    assert outcome.all_required_passed
    assert not outcome.spec_blockers
    (result,) = outcome.results
    assert not result["passed"]
    assert "could not start the platform shell" in result["output_tail"]


@pytest.mark.skipif(os.name != "nt", reason="Windows batch files use cmd.exe")
def test_windows_batch_requires_shell_opt_in(tmp_path):
    (tmp_path / "check.cmd").write_text("@exit /b 9\n", encoding="utf-8")
    direct = run_checks(tmp_path, [{"name": "direct", "cmd": r".\check.cmd"}])
    assert direct.results[0]["exit_code"] == 126
    assert 'Windows batch files require "shell": true' in direct.spec_blockers[0]

    shell = run_checks(tmp_path, [{"name": "shell", "cmd": r".\check.cmd", "shell": True}])
    assert shell.results[0]["exit_code"] == 9
    assert not shell.spec_blockers


@pytest.mark.skipif(os.name != "nt", reason="Windows batch files use cmd.exe")
def test_optional_windows_batch_without_shell_keeps_failed_result(tmp_path):
    (tmp_path / "check.cmd").write_text("@exit /b 9\n", encoding="utf-8")
    outcome = run_checks(tmp_path, [{"name": "optional", "cmd": r".\check.cmd", "required": False}])
    assert outcome.all_required_passed
    assert not outcome.spec_blockers
    (result,) = outcome.results
    assert not result["passed"]
    assert 'Windows batch files require "shell": true' in result["output_tail"]


@pytest.mark.parametrize("indeterminate", [False, True])
def test_registration_inventory_uses_verification_path(tmp_path, monkeypatch, indeterminate):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if os.name == "nt":
        available = {"Runner.EXE", "BUILD.CMD", "custom.VERIFY"}
        expected = {"runner.exe", "runner", "build.cmd", "build", "custom.verify", "custom"}
        monkeypatch.setenv("PATHEXT", ".EXE;.CMD;.VERIFY")
    else:
        available = expected = {"runner", "build.sh"}
        (bin_dir / "non-executable.txt").write_text("", encoding="utf-8")
    for name in available:
        file = bin_dir / name
        file.touch()
        file.chmod(0o755)
    (bin_dir / "directory.exe").mkdir()

    path = os.pathsep.join((str(bin_dir), "relative/bin")) if indeterminate else str(bin_dir)
    if os.name == "nt":
        path = f";;{path};;"
    monkeypatch.setenv("PATH", path)
    # Isolate the PATH enumeration from binaries installed beside pytest's interpreter.
    from ma_worker import daemon as daemon_module

    env = daemon_module.verification_env(interpreter=str(bin_dir / "python"))
    monkeypatch.setattr(daemon_module, "verification_env", lambda: env)
    monkeypatch.setattr(daemon_module, "discover_host_tools", lambda: [])
    regs = []

    def respond(request):
        regs.append(json.loads(request.content))
        return httpx.Response(200, json={})

    worker = make_worker(tmp_path, respond)
    asyncio.run(worker.register_node())

    if indeterminate:
        assert "verification_programs" not in regs[0]
    else:
        assert set(regs[0]["verification_programs"]) == expected | {"python"}


def test_heartbeats_reuse_the_path_scan_until_path_changes(tmp_path, monkeypatch):
    from ma_worker import daemon as daemon_module

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    suffix = ".exe" if os.name == "nt" else ""
    monkeypatch.setenv("PATH", str(bin_dir))
    env = daemon_module.verification_env(interpreter=str(bin_dir / "python"))
    env["PATHEXT"] = ".EXE"
    monkeypatch.setattr(daemon_module, "verification_env", lambda: env)
    monkeypatch.setattr(daemon_module, "discover_host_tools", lambda: [])
    scans = count_directory_scans(monkeypatch, bin_dir)
    now = 1000.0
    monkeypatch.setattr(discovery, "monotonic", lambda: now)
    regs = []

    def respond(request):
        regs.append(json.loads(request.content))
        return httpx.Response(200, json={})

    worker = make_worker(tmp_path, respond)
    asyncio.run(worker.register_node())
    asyncio.run(worker.register_node())
    assert scans == {bin_dir: 1}
    # B82: an unchanged snapshot travels as its digest only.
    assert "verification_programs" not in regs[1]
    assert regs[1]["verification_programs_digest"] == regs[0]["verification_programs_digest"]

    tool = bin_dir / f"newtool{suffix}"
    tool.touch()
    tool.chmod(0o755)
    stamp = bin_dir.stat().st_mtime_ns + 1_000_000_000
    os.utime(bin_dir, ns=(stamp, stamp))  # Coarse directory timestamps must not hide the new file.
    asyncio.run(worker.register_node())
    assert scans == {bin_dir: 2}
    assert "newtool" in regs[2]["verification_programs"]

    now += discovery._VERIFICATION_PROGRAMS_MAX_AGE_SEC + 1
    asyncio.run(worker.register_node())
    assert scans == {bin_dir: 3}


def count_directory_scans(monkeypatch, *directories):
    scans = Counter()
    actual_scandir = os.scandir

    def scandir(path):
        if not isinstance(path, int):
            directory = Path(os.fsdecode(path))
            if directory in directories:
                scans[directory] += 1
        return actual_scandir(path)

    monkeypatch.setattr(discovery.os, "scandir", scandir)
    return scans


def test_verification_scans_reuse_shared_directories_across_paths(tmp_path, monkeypatch):
    first_bin, second_bin, shared = (tmp_path / name for name in ("first", "second", "shared"))
    for directory in (first_bin, second_bin, shared):
        directory.mkdir()
    scans = count_directory_scans(monkeypatch, first_bin, second_bin, shared)

    base = {"PATH": os.pathsep.join(map(str, (first_bin, tmp_path / "missing", shared)))}
    extended = {"PATH": os.pathsep.join((str(second_bin), base["PATH"]))}
    names = discover_verification_programs(base)
    assert names is not None
    assert scans == {first_bin: 1, shared: 1}
    assert discover_verification_programs(base) == names
    assert scans == {first_bin: 1, shared: 1}
    assert discover_verification_programs(extended) == names
    assert scans == {first_bin: 1, second_bin: 1, shared: 1}


def test_verification_scans_refresh_changed_and_expired_directories_independently(tmp_path, monkeypatch):
    changed, stable = tmp_path / "changed", tmp_path / "stable"
    changed.mkdir()
    stable.mkdir()
    env = {"PATH": os.pathsep.join(map(str, (changed, stable))), "PATHEXT": ".EXE"}
    scans = count_directory_scans(monkeypatch, changed, stable)
    started = now = 1000.0
    monkeypatch.setattr(discovery, "monotonic", lambda: now)

    assert discover_verification_programs(env) == ["python"]
    assert scans == {changed: 1, stable: 1}

    now += 10
    filename = "newtool.exe" if os.name == "nt" else "newtool"
    tool = changed / filename
    tool.touch()
    tool.chmod(0o755)
    stamp = changed.stat().st_mtime_ns + 1_000_000_000
    os.utime(changed, ns=(stamp, stamp))
    expected = sorted({"python", "newtool", filename})
    assert discover_verification_programs(env) == expected
    assert scans == {changed: 2, stable: 1}

    now = started + discovery._VERIFICATION_PROGRAMS_MAX_AGE_SEC + 1
    assert discover_verification_programs(env) == expected
    assert scans == {changed: 2, stable: 2}


def test_verification_python_alias_is_computed_on_cache_hits(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    env = {"PATH": str(bin_dir)}
    scans = count_directory_scans(monkeypatch, bin_dir)

    assert discover_verification_programs(env) == ["python"]
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing-python"))
    assert discover_verification_programs(env) == []
    assert scans == {bin_dir: 1}


def test_verification_scans_distinguish_pathext(tmp_path, monkeypatch):
    executable = tmp_path / "Runner.EXE"
    executable.touch()
    scans = count_directory_scans(monkeypatch, tmp_path)
    # Exercise Windows suffix handling without changing the host's os.name or Path class.
    monkeypatch.setattr(discovery, "os", SimpleNamespace(
        name="nt", pathsep=os.pathsep, defpath=os.defpath, scandir=os.scandir,
    ))

    env = {"PATH": str(tmp_path), "PATHEXT": ".CMD"}
    assert discover_verification_programs(env) == ["python", "runner.exe"]
    assert discover_verification_programs({**env, "PATHEXT": ".EXE"}) == ["python", "runner", "runner.exe"]
    assert discover_verification_programs(env) == ["python", "runner.exe"]
    assert scans == {tmp_path: 2}


def test_verification_program_limit_applies_to_union(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    limit = 16384
    suffix = ".exe" if os.name == "nt" else ""
    names = [f"tool{i}{suffix}" for i in range(limit - 1)]
    monkeypatch.setattr(discovery, "_is_verification_program", lambda path: True)
    actual_scandir = os.scandir
    directory_names = {first: names, second: [names[0], f"extra{suffix}"]}

    def scandir(path):
        if path in directory_names:
            return nullcontext(SimpleNamespace(name=name) for name in directory_names[path])
        return actual_scandir(path)

    monkeypatch.setattr(discovery.os, "scandir", scandir)
    # Keep Windows' executable names, with no PATHEXT aliases for this count.
    env = {"PATH": str(first), "PATHEXT": ".verify"}
    programs = discover_verification_programs(env)
    assert programs is not None
    assert len(programs) == limit
    assert discover_verification_programs({**env, "PATH": os.pathsep.join(map(str, (first, second)))}) is None


def test_empty_path_entries_follow_platform_lookup(tmp_path):
    filename = "ma-cwd-check.exe" if os.name == "nt" else "ma-cwd-check"
    executable = tmp_path / filename
    executable.touch()
    executable.chmod(0o755)
    path = os.pathsep.join(("", str(tmp_path / "missing"), "", ""))
    resolved = resolve_verification_program("ma-cwd-check", env={"PATH": path}, cwd=tmp_path)
    assert resolved == (None if os.name == "nt" else executable)


@pytest.mark.parametrize("error", [PermissionError, ValueError])
def test_incomplete_scan_omits_entire_inventory(tmp_path, monkeypatch, error):
    accessible = tmp_path / "accessible"
    accessible.mkdir()
    denied = tmp_path / "denied"
    denied.mkdir()
    actual_scandir = os.scandir

    def scandir(path):
        if Path(path) == denied:
            raise error("directory enumeration failed")
        return actual_scandir(path)

    monkeypatch.setattr("ma_worker.discovery.os.scandir", scandir)
    assert discover_verification_programs({"PATH": os.pathsep.join((str(accessible), str(denied)))}) is None


def test_unreportable_verification_name_omits_entire_inventory(tmp_path):
    executable = tmp_path / "bad\x7fname.exe"
    executable.touch()
    executable.chmod(0o755)
    assert discover_verification_programs({"PATH": str(tmp_path)}) is None


def make_worker(tmp_path, respond):
    cfg = WorkerConfig(
        node_id="node-test", broker_url="http://broker.test", local_root=tmp_path,
        worker_token_ref="literal:tok", hmac_secret_ref="literal:hmac", allow_loopback_dev=True,
    )
    return WorkerDaemon(cfg, adapters={"mock-1": MockAdapter("mock-1")}, transport=httpx.MockTransport(respond))


def prepare_worker_for_claim(worker, tmp_path, monkeypatch):
    adapter = worker.adapters["mock-1"]
    monkeypatch.setattr(adapter, "start", AsyncMock(wraps=adapter.start))
    monkeypatch.setattr(adapter, "send_followup", AsyncMock(wraps=adapter.send_followup))
    monkeypatch.setattr(worker, "_queue_account_probe", Mock())
    worktree = tmp_path / "checkout"
    worktree.mkdir()
    # This stand-in checkout has no Git metadata for heartbeat progress statistics.
    monkeypatch.setattr(ExecutionProgress, "_diff_stats", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_prepare_workspace", AsyncMock(return_value=PreparedWorktree(worktree, "task-branch", {})))
    monkeypatch.setattr(worker.workspace, "merge_failure", Mock(return_value=None))
    monkeypatch.setattr(worker.workspace, "check_hygiene", Mock(return_value=HygieneResult(True, [], True, 0, True)))
    monkeypatch.setattr(worker.workspace, "publish", AsyncMock(return_value=("a" * 40, False)))
    monkeypatch.setattr(worker.workspace, "cleanup_after_report", Mock())
    return worktree


@pytest.mark.parametrize("scenario", [
    "invalid", "missing", "relative", "late-missing", "shell-missing", "test-failure",
    "optional-missing", "test-failure-with-optional-shell-missing", "timeout",
])
def test_worker_reports_spec_blocks_without_local_fix_rounds(tmp_path, monkeypatch, scenario):
    reports, uploads = [], []
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent))

    def respond(request):
        if request.url.path.endswith("/report"):
            reports.append(json.loads(request.content))
        if request.url.path.endswith("/artifacts"):
            uploads.append(request.content)
            is_log = b"probe.log" in request.content
            return httpx.Response(200, json={
                "artifact_id": "build-log" if is_log else "trace-file",
                "kind": "build_log" if is_log else "trace",
                "filename": "probe.log" if is_log else "prompt.md",
                "size_bytes": len(request.content),
            })
        return httpx.Response(200, json={})

    worker = make_worker(tmp_path, respond)
    worktree = prepare_worker_for_claim(worker, tmp_path, monkeypatch)
    adapter = worker.adapters["mock-1"]

    tool = "ma-test-missing-check"
    missing_shell_cmd = f"if 1==1 {tool}" if os.name == "nt" else f'check={tool}; command "$check"'
    cmd = tool
    shell = scenario == "shell-missing"
    fixable = scenario.startswith("test-failure") or scenario == "timeout"
    if scenario == "invalid":
        cmd = "python -V\npython -V"
    elif scenario == "relative":
        (worktree / "suite").mkdir()
        cmd = f"./{tool}"
    elif shell:
        cmd = missing_shell_cmd
    elif scenario.startswith("test-failure"):
        cmd = command_line("python", "-c", "raise SystemExit(127)")
    elif scenario == "timeout":
        code = (
            "import time; print(('progress line ' * 6 + '\\n') * 199, end=''); "
            "print('last line before hang', flush=True); time.sleep(30)"
        )
        cmd = command_line("python", "-c", code)
    elif scenario == "optional-missing":
        cmd = "python -V"
    elif scenario == "late-missing":
        runtime = tmp_path / "path"
        runtime.mkdir()
        executable = runtime / (f"{tool}.exe" if os.name == "nt" else tool)
        executable.touch()
        executable.chmod(0o755)
        monkeypatch.setenv("PATH", str(runtime))
        start = adapter.start

        async def remove_program(invocation):
            executable.unlink()
            return await start(invocation)

        monkeypatch.setattr(adapter, "start", AsyncMock(side_effect=remove_program))

    claim = {
        "lease_id": "lease-1", "attempt_no": 1, "branch": "task-branch",
        "task_spec": {
            "project_id": "p1", "task_id": "t1", "run_id": "r1", "target_agent": "mock-1",
            "title": "Verify Worker behavior", "objective": {"summary": "Run the verification check"},
            "base_commit": "a" * 40,
            "sandbox_mode": "workspace-write" if fixable else "read-only",
            "execution_limits": {"local_fix_rounds": 1},
            "verification": {"commands": [{
                "name": "probe", "cmd": cmd, "required": True, "shell": shell,
                "cwd_relative": "suite" if scenario == "relative" else ".",
            }]},
        },
    }
    checks = claim["task_spec"]["verification"]["commands"]
    if scenario == "timeout":
        checks[0]["timeout_sec"] = 2
        checks.append({"name": "after-timeout", "cmd": "python -V", "required": True})
    elif scenario == "optional-missing":
        checks.append({"name": "optional", "cmd": tool, "required": False})
    elif scenario == "test-failure-with-optional-shell-missing":
        checks.append({"name": "optional", "cmd": missing_shell_cmd, "required": False, "shell": True})

    result = asyncio.run(worker.process_claimed_task(claim))
    (report,) = reports
    assert result["report"] == report

    if scenario == "optional-missing":
        optional = report["verification_results"][1]
        assert not optional["required"]
        assert not optional["passed"]
        assert tool in optional["output_tail"]
        assert not report["blockers"]
        assert report["status"] == "SUCCESS"
        assert report["local_fix_rounds_used"] == 0
        assert report["verification_results"][0]["passed"]
        adapter.send_followup.assert_not_awaited()
        return

    if fixable:
        assert report["status"] == "FAILED_VERIFICATION"
        assert report["local_fix_rounds_used"] == 1
        adapter.send_followup.assert_awaited_once()
        verification = report["verification_results"][0]
        assert verification["exit_code"] == (124 if scenario == "timeout" else 127)
        feedback = adapter.send_followup.await_args.args[1]
        if len(checks) > 1:
            skipped = report["verification_results"][1]
            assert skipped["required"] == checks[1]["required"]
            assert skipped["skipped"] and not skipped["passed"]
            assert skipped["exit_code"] is None
            assert not report["blockers"]
            assert f"[{skipped['name']}] not run" in feedback
            assert "exit=None" not in feedback
        if scenario == "timeout":
            tail = verification["output_tail"]
            assert tail.startswith("Command timed out after 2s; output captured before the timeout follows:\n")
            assert len(tail) <= 5800
            assert tail.splitlines()[-1] == "last line before hang"
            assert tail in feedback
        return

    assert report["status"] == "BLOCKED_NEEDS_DECISION"
    assert report["local_fix_rounds_used"] == 0
    assert ("Split lines into separate entries" if scenario == "invalid" else tool) in report["blockers"][0]
    adapter.send_followup.assert_not_awaited()
    if scenario in ("invalid", "missing", "relative"):
        adapter.start.assert_not_awaited()
        assert report["verification_results"] == []
        assert worker._prepare_workspace.await_count == int(scenario == "relative")
    else:
        adapter.start.assert_awaited_once()
        (verification,) = report["verification_results"]
        assert verification["exit_code"] != 0
        assert verification["full_log_artifact_id"] == "build-log"
        assert any(b"probe.log" in upload and tool.encode() in upload for upload in uploads)


@pytest.mark.parametrize(("sandbox_mode", "limits", "expected_rounds"), [
    ("read-only", {"local_fix_rounds": 2}, 0),
    ("read-only", {}, 0),
    ("workspace-write", {"local_fix_rounds": 2}, 2),
])
def test_worker_verification_fix_rounds_respect_sandbox_mode(tmp_path, monkeypatch, sandbox_mode, limits, expected_rounds):
    worker = make_worker(tmp_path, lambda request: httpx.Response(200, json={}))
    prepare_worker_for_claim(worker, tmp_path, monkeypatch)
    monkeypatch.setattr(worker, "_upload_artifacts_typed", AsyncMock(return_value=[]))
    adapter = worker.adapters["mock-1"]
    summary = ExecutorOutputSummary("SUCCESS", "Inspected the failing check.", review_findings=[{
        "severity": "LOW", "file": "check.py", "line_start": 1,
        "message": "The check exits early.", "suggestion": "Inspect the exit condition.",
    }])
    monkeypatch.setattr(adapter, "collect_summary", AsyncMock(return_value=summary))
    verify = AsyncMock(wraps=worker.harness.run_checks)
    monkeypatch.setattr(worker.harness, "run_checks", verify)
    command = {"name": "probe", "cmd": command_line("python", "-c", "raise SystemExit(7)"), "required": True}
    claim = {
        "lease_id": "lease-1", "attempt_no": 1, "branch": "task-branch",
        "project_guardrails": {"local_fix_rounds": 3},
        "task_spec": {
            "project_id": "p1", "task_id": "t1", "run_id": "r1", "target_agent": "mock-1",
            "title": "Verify Worker behavior", "objective": {"summary": "Run the verification check"},
            "base_commit": "a" * 40, "sandbox_mode": sandbox_mode, "execution_limits": limits,
            "verification": {"commands": [command]},
        },
    }

    report = asyncio.run(worker.process_claimed_task(claim))["report"]

    adapter.start.assert_awaited_once()
    assert adapter.send_followup.await_count == expected_rounds
    assert verify.await_count == expected_rounds + 1
    assert report["status"] == "FAILED_VERIFICATION"
    assert report["local_fix_rounds_used"] == expected_rounds
    (verification,) = report["verification_results"]
    assert verification["exit_code"] == 7
    assert report["summary"] == summary.summary
    assert report["review_findings"] == summary.review_findings


def test_a_read_only_tasks_full_report_goes_along_only_to_a_broker_that_takes_it(tmp_path, monkeypatch):
    worker = make_worker(tmp_path, lambda request: httpx.Response(200, json={}))
    prepare_worker_for_claim(worker, tmp_path, monkeypatch)
    monkeypatch.setattr(worker, "_upload_artifacts_typed", AsyncMock(return_value=[]))
    adapter = worker.adapters["mock-1"]
    written = {"summary": "Short.", "details": "# Findings\n" + "x" * 30_000}

    async def collect(handle):
        handle.invocation.output_summary_path.write_text(json.dumps(written), encoding="utf-8")
        return ExecutorOutputSummary("SUCCESS", written["summary"])

    monkeypatch.setattr(adapter, "collect_summary", collect)

    def run(attempt, task_type="RESEARCH", **claim):
        return asyncio.run(worker.process_claimed_task({
            "lease_id": f"lease-{attempt}", "attempt_no": attempt, "branch": "task-branch",
            "task_spec": {
                "project_id": "p1", "task_id": "t1", "run_id": "r1", "target_agent": "mock-1", "task_type": task_type,
                "title": "Look", "objective": {"summary": "Look around"}, "base_commit": "a" * 40,
                "sandbox_mode": "read-only", "verification": {"commands": []},
            },
            **claim,
        }))["report"]

    report = run(1, report_details=True)
    assert report["summary"] == "Short."
    assert len(report["details"]) == 20_000
    validate_payload("task-report.schema.json", report)
    assert "details" not in run(2)
    assert "details" not in run(3, task_type="IMPLEMENT", report_details=True)


def test_failed_check_keeps_trailing_output_when_last_lines_exceed_limit(tmp_path):
    code = (
        "import sys; "
        "[print(f'line {i:02d} ' + 'x' * 120) for i in range(60)]; "
        "print('FAILED tests/test_example.py::test_trailing_failure'); "
        "print('1 failed in 1.23s'); "
        "sys.exit(1)"
    )
    outcome = run_checks(tmp_path, [{"name": "pytest", "cmd": command_line("python", "-c", code)}])
    assert not outcome.all_required_passed
    (result,) = outcome.results
    tail = result["output_tail"]
    assert len(tail) <= 5800
    assert "FAILED tests/test_example.py::test_trailing_failure" in tail
    assert tail.endswith("1 failed in 1.23s")
