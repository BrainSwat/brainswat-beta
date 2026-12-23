"""B180: local, bounded, owner-only JSONL logging for `ma-env` commands and file transfers."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path
from unittest import mock

import pytest

from ma_worker import env_log, env_mcp
from ma_worker.env_lock import EnvLockBusy, EnvLockError, write_env_lock_context
from ma_worker.env_transfer import AUDIT_FILE_NAME

AGENT = "agent-a"
ENV = {
    "id": "env-1",
    "name": "Lab",
    "env_type": "local",
    "worker_node_id": "node-1",
    "permission": "exec",
}


@pytest.fixture(autouse=True)
def _clear_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MA_AGENT_ID", raising=False)
    monkeypatch.delenv("MA_ENV_LOCK_CONTEXT", raising=False)


def _write_policy(tmp_path: Path, *, node_id: str = "node-1", env_overrides: dict | None = None) -> Path:
    card = {**ENV, **(env_overrides or {})}
    policy = tmp_path / "env_policy.json"
    policy.write_text(
        json.dumps({"node_id": node_id, "broker_url": "http://broker", "envs": {"env-1": card}, "agent_envs": {AGENT: [card]}}),
        encoding="utf-8",
    )
    return policy


def _read_all_records(policy: Path) -> list[dict]:
    log_dir = env_log.log_dir_for_policy(policy)
    assert log_dir is not None and log_dir.is_dir()
    records: list[dict] = []
    for path in sorted(log_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            records.append(json.loads(line))
    return records


def test_exec_logs_start_and_end_for_ok_fail_timeout_and_relayed_without_stdout_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    policy = _write_policy(tmp_path)
    lock_ctx = write_env_lock_context(
        tmp_path, task_id="task-42", lease_id="lease-1", hmac_secret="secret", attempt_no=2,
    )
    monkeypatch.setattr(env_mcp, "env_lock_client", lambda *_a: None)

    responses = iter([
        {"ok": True, "exit_code": 0, "duration_ms": 12, "stdout": "SECRET_STDOUT", "stderr": "SECRET_STDERR"},
        {"ok": False, "exit_code": 7, "duration_ms": 25, "stdout": "OUT2", "stderr": "ERR2"},
        {"ok": False, "error": "Command timed out after 5s"},
    ])
    monkeypatch.setattr(env_mcp, "execute_on_env_from_worker", lambda *_a, **_kw: next(responses))

    server = env_mcp.create_env_mcp_server(policy, default_agent_id=AGENT, lock_context=lock_ctx)
    for cmd in ("echo ok", "false", "sleep 99"):
        asyncio.run(server.call_tool("exec_on_env", {"env_id": "env-1", "command": cmd}))

    # Also test relayed execution (success + relay error) from another node.
    relayed_policy = _write_policy(tmp_path, node_id="node-2")
    relay_responses = iter([
        {"ok": True, "exit_code": 0, "duration_ms": 33, "stdout": "RELAY_OUT", "executed_via": "node-1"},
        {"ok": False, "error": "Broker could not relay exec for env 'env-1': 502"},
    ])

    async def fake_relay(*_a, **_kw):
        return next(relay_responses)

    monkeypatch.setattr(env_mcp, "_relay_env_request", fake_relay)
    relayed_server = env_mcp.create_env_mcp_server(relayed_policy, default_agent_id=AGENT, lock_context=lock_ctx)
    asyncio.run(relayed_server.call_tool("exec_on_env", {"env_id": "env-1", "command": "uname -a"}))
    asyncio.run(relayed_server.call_tool("exec_on_env", {"env_id": "env-1", "command": "hostname"}))

    log_dir = env_log.log_dir_for_policy(policy)
    assert log_dir is not None
    files = list(log_dir.glob("*.jsonl"))
    assert len(files) == 1
    assert f"task-42-a2-pid{os.getpid()}.jsonl" in files[0].name

    raw = files[0].read_text(encoding="utf-8")
    for forbidden in ("SECRET_STDOUT", "SECRET_STDERR", "OUT2", "ERR2", "RELAY_OUT"):
        assert forbidden not in raw

    rows = [json.loads(line) for line in raw.splitlines()]
    assert len(rows) == 10
    expected_outcomes = ["ok", "failed", "timeout", "ok", "relay_error"]
    for idx, expected_outcome in enumerate(expected_outcomes):
        start, end = rows[idx * 2], rows[idx * 2 + 1]
        assert start["phase"] == "start" and end["phase"] == "end"
        assert start["call_id"] == end["call_id"]
        assert start["op"] == end["op"] == "exec"
        assert start["task_id"] == end["task_id"] == "task-42"
        assert start["attempt_no"] == end["attempt_no"] == 2
        assert start["agent_id"] == end["agent_id"] == AGENT
        assert start["env_id"] == end["env_id"] == "env-1"
        assert "command" in start and "stdout" not in end and "stderr" not in end
        assert end["outcome"] == expected_outcome
        assert isinstance(end["duration_ms"], int)
    assert rows[1]["exit_code"] == 0
    assert rows[3]["exit_code"] == 7
    assert rows[7]["relayed"] is True and rows[9]["relayed"] is True


def test_exec_not_run_writes_single_line_for_denied_busy_and_lock_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    policy = _write_policy(tmp_path, env_overrides={"permission": "inspect-only"})
    lock_ctx = write_env_lock_context(
        tmp_path, task_id="task-9", lease_id="lease-9", hmac_secret="secret", attempt_no=1,
    )
    server = env_mcp.create_env_mcp_server(policy, default_agent_id=AGENT, lock_context=lock_ctx)

    # 1. Unknown env -> denied (1 line)
    r1 = asyncio.run(server.call_tool("exec_on_env", {"env_id": "no-such-env", "command": "ls"})).structured_content
    assert not r1["ok"]

    # 2. Inspect-only blocked -> denied (1 line)
    r2 = asyncio.run(server.call_tool("exec_on_env", {"env_id": "env-1", "command": "rm -rf /tmp/x"})).structured_content
    assert not r2["ok"]

    # 3. Lock context unreadable -> lock_error (1 line)
    monkeypatch.setattr(env_mcp, "env_lock_client", mock.Mock(side_effect=EnvLockError("bad context")))
    r3 = asyncio.run(server.call_tool("exec_on_env", {"env_id": "env-1", "command": "ls"})).structured_content
    assert not r3["ok"]

    # 4. Env busy -> busy (1 line)
    busy = EnvLockBusy("env-1", "exclusive", 10.0, [{"task_id": "other", "state": "HELD"}])
    monkeypatch.setattr(env_mcp, "env_lock_client", lambda *_a: object())

    async def fake_run_with_lock(*_a, **_kw):
        return busy.result()

    monkeypatch.setattr(env_mcp, "run_with_env_lock", fake_run_with_lock)
    r4 = asyncio.run(server.call_tool("exec_on_env", {"env_id": "env-1", "command": "ls"})).structured_content
    assert not r4["ok"] and r4["busy"]

    rows = _read_all_records(policy)
    assert [row["outcome"] for row in rows] == ["denied", "denied", "lock_error", "busy"]
    assert all(row["phase"] == "end" and row["command"] for row in rows)


def test_start_line_exists_mid_run_and_cancelled_call_still_logs_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    policy = _write_policy(tmp_path)
    lock_ctx = write_env_lock_context(
        tmp_path, task_id="task-cancel", lease_id="lease-c", hmac_secret="secret", attempt_no=3,
    )
    entered = threading.Event()
    release = threading.Event()

    def slow_exec(*_a, **_kw):
        entered.set()
        release.wait(timeout=5)
        return {"ok": True, "exit_code": 0, "duration_ms": 50}

    monkeypatch.setattr(env_mcp, "execute_on_env_from_worker", slow_exec)

    # Provide a minimal fake lock client so run_with_env_lock runs the shielded task path.
    class _FakeLock:
        async def acquire(self, *_a, **_kw):
            return {"granted": True, "mode": "shared", "heartbeat_sec": 60.0}

        async def heartbeat(self, *_a, **_kw):
            return {"held": True}

        async def release(self, *_a, **_kw):
            return {"ok": True}

        def clock(self):
            return 0.0

        async def sleep(self, _s):
            await asyncio.sleep(60)

    monkeypatch.setattr(env_mcp, "env_lock_client", lambda *_a: _FakeLock())
    server = env_mcp.create_env_mcp_server(policy, default_agent_id=AGENT, lock_context=lock_ctx)

    async def scenario():
        call_task = asyncio.create_task(server.call_tool("exec_on_env", {"env_id": "env-1", "command": "long-job"}))
        while not entered.is_set():
            await asyncio.sleep(0.01)

        # Mid-run (if ma-env were killed right now), the start line is already on disk.
        mid_rows = _read_all_records(policy)
        assert len(mid_rows) == 1
        assert mid_rows[0]["phase"] == "start" and mid_rows[0]["command"] == "long-job"

        # Cancel the outer tool call while the command is still running.
        call_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call_task

        release.set()
        # Wait for the shielded work inside run_with_env_lock to finish and write the end line.
        for _ in range(200):
            if len(_read_all_records(policy)) >= 2:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    rows = _read_all_records(policy)
    assert len(rows) == 2
    assert rows[0]["phase"] == "start" and rows[1]["phase"] == "end"
    assert rows[0]["call_id"] == rows[1]["call_id"]
    assert rows[1]["outcome"] == "ok"


def test_redaction_happens_before_truncation_even_across_boundary(tmp_path: Path):
    log_dir = tmp_path / "logs" / "env-commands"
    fake_key = "-".join(("sk", "1234567890" + "abcdef1234567890"))
    fake_bearer = " ".join(("Bearer", "tok_" + "supersecretvalue12345"))
    cmd = "a" * (env_log.MAX_COMMAND_CHARS - 8) + fake_key + " tail"
    err = "b" * (env_log.MAX_ERROR_CHARS - 10) + fake_bearer

    path = env_log.write_env_log(
        log_dir,
        {"op": "exec", "phase": "start", "agent_id": AGENT, "env_id": "env-1", "command": cmd, "error": err},
    )
    assert path is not None
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert len(row["command"]) <= env_log.MAX_COMMAND_CHARS
    assert row["command"].endswith(env_log.TRUNCATION_MARKER)
    assert "1234567890" not in row["command"] and "abcdef" not in row["command"]
    assert len(row["error"]) <= env_log.MAX_ERROR_CHARS
    assert row["error"].endswith(env_log.TRUNCATION_MARKER)
    assert "supersecretvalue" not in row["error"]


def test_size_caps_trim_single_file_and_prune_oldest_files_safely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    log_dir = tmp_path / "logs" / "env-commands"
    log_dir.mkdir(parents=True)

    # Create two older log files totaling 1600 bytes.
    old1 = log_dir / "20260101-old1-pid1.jsonl"
    old2 = log_dir / "20260102-old2-pid2.jsonl"
    old1.write_text("x" * 800 + "\n", encoding="utf-8")
    old2.write_text("y" * 800 + "\n", encoding="utf-8")
    os.utime(old1, (1000, 1000))
    os.utime(old2, (2000, 2000))

    # Write several lines into current file with max_file_bytes=700 and max_total_bytes=1200.
    written: Path | None = None
    for i in range(8):
        written = env_log.write_env_log(
            log_dir,
            {"op": "exec", "phase": "end", "agent_id": AGENT, "env_id": "env-1", "command": f"cmd-{i}-" + "z" * 80},
            max_file_bytes=700,
            max_total_bytes=1200,
        )
    assert written is not None and written.exists()
    assert written.stat().st_size <= 700
    # Newest command is preserved after trimming.
    assert "cmd-7-" in written.read_text(encoding="utf-8")
    # Oldest file(s) pruned so total <= 1200.
    assert not old1.exists()
    total = sum(p.stat().st_size for p in log_dir.glob("*.jsonl"))
    assert total <= 1200

    # Concurrent deletion / Windows lock errors during pruning must never raise.
    locked = log_dir / "20260103-locked-pid3.jsonl"
    locked.write_text("k" * 900 + "\n", encoding="utf-8")
    os.utime(locked, (1500, 1500))
    orig_unlink = Path.unlink

    def flaky_unlink(self: Path, *args, **kwargs):
        if self == locked:
            raise PermissionError("in use")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    assert env_log.write_env_log(
        log_dir,
        {"op": "exec", "phase": "end", "agent_id": AGENT, "env_id": "env-1", "command": "ok"},
        max_total_bytes=500,
    ) is not None


def test_trim_does_not_duplicate_carriage_returns(tmp_path: Path):
    log_dir = tmp_path / "logs" / "env-commands"
    path: Path | None = None
    for i in range(3):
        path = env_log.write_env_log(
            log_dir,
            {"op": "exec", "phase": "end", "agent_id": AGENT, "env_id": "env-1", "command": f"cmd-{i}"},
            max_file_bytes=10_000,
        )
    assert path is not None

    # Normalize existing lines to Windows CRLF so both Linux and Windows exercise the CRLF trim path.
    crlf_bytes = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    path.write_bytes(crlf_bytes)

    # Trigger trimming while keeping at least one of the existing CRLF lines.
    trimmed = env_log.write_env_log(
        log_dir,
        {"op": "exec", "phase": "end", "agent_id": AGENT, "env_id": "env-1", "command": "cmd-3"},
        max_file_bytes=len(crlf_bytes) + 10,
    )
    assert trimmed == path

    raw = path.read_bytes()
    normalized = raw.replace(os.linesep.encode("ascii"), b"\n")
    assert b"\r" not in normalized
    lines = normalized.decode("utf-8").split("\n")
    assert lines[-1] == ""
    rows = [json.loads(line) for line in lines[:-1]]
    assert len(rows) >= 2
    assert rows[-1]["command"] == "cmd-3"


def test_permissions_old_context_and_no_policy_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1. No policy file -> log_dir is None -> nothing written.
    assert env_log.log_dir_for_policy(None) is None
    assert env_log.write_env_log(None, {"op": "exec", "command": "ls"}) is None

    # 2. Old lock context without attempt_no -> task_id recorded, attempt_no is None.
    old_ctx = tmp_path / "old-lock.json"
    old_ctx.write_text(json.dumps({"task_id": "legacy-task", "lease_id": "l1", "token": "tok"}), encoding="utf-8")
    log_dir = tmp_path / "logs" / "env-commands"

    acl_calls: list[tuple[Path, bool]] = []
    if os.name == "nt":
        real_acl = env_log.protect_secret_acl

        def spy_acl(path: Path, *, directory: bool = False, warning_path: Path | None = None):
            acl_calls.append((path, directory))
            return real_acl(path, directory=directory, warning_path=warning_path)

        monkeypatch.setattr(env_log, "protect_secret_acl", spy_acl)

    path = env_log.write_env_log(
        log_dir,
        {"op": "exec", "phase": "end", "agent_id": AGENT, "env_id": "env-1", "command": "ls"},
        lock_context=old_ctx,
    )
    assert path is not None
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert row["task_id"] == "legacy-task" and row["attempt_no"] is None

    if os.name != "nt":
        assert (log_dir.stat().st_mode & 0o777) == 0o700
        assert (path.stat().st_mode & 0o777) == 0o600
    else:
        assert (log_dir, True) in acl_calls

    # 3. No task context -> still logs with empty task_id and attempt_no=None.
    no_ctx_path = env_log.write_env_log(
        log_dir,
        {"op": "exec", "phase": "end", "agent_id": AGENT, "env_id": "env-1", "command": "pwd"},
    )
    assert no_ctx_path is not None and "no-task" in no_ctx_path.name
    no_ctx_row = json.loads(no_ctx_path.read_text(encoding="utf-8").splitlines()[0])
    assert no_ctx_row["task_id"] == "" and no_ctx_row["attempt_no"] is None


def test_unwritable_log_dir_does_not_affect_command_or_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    policy = _write_policy(tmp_path)
    # Block log_dir creation by placing a regular file where `logs` would be.
    (tmp_path / "logs").write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(env_mcp, "env_lock_client", lambda *_a: None)
    monkeypatch.setattr(
        env_mcp, "execute_on_env_from_worker", lambda *_a, **_kw: {"ok": True, "exit_code": 0, "stdout": "hi"},
    )
    server = env_mcp.create_env_mcp_server(policy, default_agent_id=AGENT)
    result = asyncio.run(server.call_tool("exec_on_env", {"env_id": "env-1", "command": "echo hi"})).structured_content
    assert result["ok"] is True and result["exit_code"] == 0 and result["stdout"] == "hi"


def test_transfer_tools_log_to_env_commands_and_leave_legacy_audit_untouched(tmp_path: Path):
    worktree = tmp_path / "wt"
    work_dir = tmp_path / "work"
    worktree.mkdir()
    work_dir.mkdir()
    (worktree / "src").mkdir()
    (worktree / "src" / "secret.txt").write_bytes(b"FILE-CONTENT-NEVER-LOGGED")

    legacy_audit = tmp_path / AUDIT_FILE_NAME
    legacy_audit.write_text("legacy-entry\n", encoding="utf-8")

    policy = _write_policy(tmp_path, env_overrides={"work_dir": str(work_dir)})
    lock_ctx = write_env_lock_context(
        tmp_path, task_id="task-xfer", lease_id="lease-x", hmac_secret="secret", attempt_no=4,
    )
    from ma_worker import env_lock

    with mock.patch.object(env_lock, "env_lock_client", return_value=None):
        server = env_mcp.create_env_mcp_server(
            policy, default_agent_id=AGENT, worktree=worktree, lock_context=lock_ctx,
        )
        up = asyncio.run(
            server.call_tool("upload_to_env", {"env_id": "env-1", "local_path": "src", "remote_path": "dst"}),
        ).structured_content
        sync = asyncio.run(
            server.call_tool("sync_dir_to_env", {"env_id": "env-1", "local_dir": "src", "remote_dir": "dst"}),
        ).structured_content
        down = asyncio.run(
            server.call_tool("download_from_env", {"env_id": "env-1", "remote_path": "dst", "local_dir": "got"}),
        ).structured_content

    assert up["ok"] and sync["ok"] and down["ok"], (up, sync, down)
    assert legacy_audit.read_text(encoding="utf-8") == "legacy-entry\n"

    # A denied transfer (never started) writes a single phase=end line.
    denied = asyncio.run(
        server.call_tool("upload_to_env", {"env_id": "unknown-env", "local_path": "src", "remote_path": "dst"}),
    ).structured_content
    assert not denied["ok"]

    rows = _read_all_records(policy)
    assert len(rows) == 7
    for idx, expected_op in enumerate(("upload", "sync", "download")):
        start, end = rows[idx * 2], rows[idx * 2 + 1]
        assert start["phase"] == "start" and end["phase"] == "end"
        assert start["call_id"] == end["call_id"]
        assert start["op"] == end["op"] == expected_op
        assert start["task_id"] == end["task_id"] == "task-xfer"
        assert start["attempt_no"] == end["attempt_no"] == 4
        assert start["local_path"] and start["remote_path"]
        assert end["outcome"] == "ok" and isinstance(end["duration_ms"], int)
    assert rows[1]["files_sent"] == 1 and rows[1]["manifest_sha256"] == down["manifest_sha256"]
    assert rows[3]["unchanged"] == 1
    assert rows[5]["files_received"] == 1
    assert rows[6]["phase"] == "end" and rows[6]["outcome"] == "denied"
    assert "FILE-CONTENT-NEVER-LOGGED" not in json.dumps(rows)


def test_transfer_logs_start_mid_run_end_after_cancel_and_duration_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    from ma_worker import env_lock, env_transfer

    worktree = tmp_path / "wt"
    work_dir = tmp_path / "work"
    worktree.mkdir()
    work_dir.mkdir()
    (worktree / "src").mkdir()
    (worktree / "src" / "a.txt").write_bytes(b"hello")

    policy = _write_policy(tmp_path, env_overrides={"work_dir": str(work_dir)})
    lock_ctx = write_env_lock_context(
        tmp_path, task_id="task-xfer-cancel", lease_id="lease-xc", hmac_secret="key", attempt_no=2,
    )

    entered = threading.Event()
    release = threading.Event()
    real_upload = env_transfer.upload

    def slow_upload(ctx, local_path: str, remote_path: str):
        entered.set()
        release.wait(timeout=5)
        return real_upload(ctx, local_path, remote_path)

    class _FakeLock:
        async def acquire(self, *_a, **_kw):
            return {"granted": True, "mode": "shared", "heartbeat_sec": 60.0}

        async def heartbeat(self, *_a, **_kw):
            return {"held": True}

        async def release(self, *_a, **_kw):
            return {"ok": True}

        def clock(self):
            return 0.0

        async def sleep(self, _s):
            await asyncio.sleep(60)

    monkeypatch.setattr(env_transfer, "upload", slow_upload)
    monkeypatch.setattr(env_lock, "env_lock_client", lambda *_a: _FakeLock())
    server = env_mcp.create_env_mcp_server(policy, default_agent_id=AGENT, worktree=worktree, lock_context=lock_ctx)

    async def scenario():
        call_task = asyncio.create_task(
            server.call_tool("upload_to_env", {"env_id": "env-1", "local_path": "src", "remote_path": "dst"}),
        )
        while not entered.is_set():
            await asyncio.sleep(0.01)

        # Mid-transfer: start line is already on disk with paths and call_id.
        mid_rows = _read_all_records(policy)
        assert len(mid_rows) == 1
        assert mid_rows[0]["phase"] == "start"
        assert mid_rows[0]["op"] == "upload"
        assert mid_rows[0]["local_path"] == "src" and mid_rows[0]["remote_path"] == "dst"

        # Cancel the outer tool call while the transfer is in flight.
        call_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call_task

        release.set()
        for _ in range(200):
            if len(_read_all_records(policy)) >= 2:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())

    # Also run a failing transfer (nonexistent local path -> TransferError) and verify duration_ms is recorded.
    monkeypatch.setattr(env_transfer, "upload", real_upload)
    failed = asyncio.run(
        server.call_tool("upload_to_env", {"env_id": "env-1", "local_path": "missing.txt", "remote_path": "dst"}),
    ).structured_content
    assert not failed["ok"]

    rows = _read_all_records(policy)
    assert len(rows) == 4
    assert rows[0]["phase"] == "start" and rows[1]["phase"] == "end"
    assert rows[0]["call_id"] == rows[1]["call_id"]
    assert rows[1]["outcome"] == "ok" and isinstance(rows[1]["duration_ms"], int)

    assert rows[2]["phase"] == "start" and rows[3]["phase"] == "end"
    assert rows[2]["call_id"] == rows[3]["call_id"]
    assert rows[3]["outcome"] == "failed" and isinstance(rows[3]["duration_ms"], int)
