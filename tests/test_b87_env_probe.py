"""B87: node environment diagnostics across the Worker, Broker and Studio API."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_worker import env_probe
from ma_worker.adapters import CodexCliAdapter, ExecutionInvocation
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon


BROKER = "http://100.100.20.30:8443"


@pytest.fixture
def fake_harness(tmp_path, monkeypatch):
    programs = {name: tmp_path / name for name in ("python", "node", "git")}
    versions = {"python": "Python 3.12.0", "node": "v20.0.0", "git": "git version 2.45.0"}
    env = {"PATH": str(tmp_path)}
    calls = []

    def resolve(name, shell, child_env, cwd):
        assert not shell and child_env == env and cwd == tmp_path
        return programs.get(name)

    def run(argv, *, env: dict, cwd: Path):
        calls.append((argv, cwd))
        name = Path(argv[0]).name
        if argv[1] == "--version":
            return subprocess.CompletedProcess(argv, 0, versions[name], "")
        assert name == "git" and cwd.parent == tmp_path and cwd.is_dir()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(env_probe, "verification_env", lambda: env)
    monkeypatch.setattr(env_probe, "_resolve_program", resolve)
    monkeypatch.setattr(env_probe, "_run", run)
    monkeypatch.setattr(env_probe.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(env_probe, "_read_wininet_proxy", lambda: (False, "", ""))
    return SimpleNamespace(programs=programs, versions=versions, env=env, calls=calls)


def probe(cwd, responder, *, executors=None):
    def checked_request(request):
        assert request.method == "GET" and str(request.url) == f"{BROKER}/api/health"
        return responder(request)

    checks = asyncio.run(env_probe.probe_node_env(
        BROKER, cwd=cwd, executors=executors or {}, transport=httpx.MockTransport(checked_request),
    ))
    return {check["name"]: check for check in checks}


def test_harness_programs_temp_and_git(tmp_path, fake_harness):
    checks = probe(tmp_path, lambda request: httpx.Response(200))
    assert all(check["scope"] == "harness" and check["passed"] for check in checks.values())
    assert checks["python"]["detail"] == f"{fake_harness.programs['python']} (Python 3.12.0)"
    assert checks["temp_dir"]["detail"] == str(tmp_path)
    init, commit = fake_harness.calls[-2:]
    assert init[1] == commit[1]
    assert init[0][1:] == ["init", "--template="]
    assert {"user.name=BrainSwat", "user.email=probe@example.invalid", "commit", "--no-gpg-sign"} <= set(commit[0])
    assert list(tmp_path.iterdir()) == []


def test_unsupported_executor_sandbox_is_neutral(tmp_path, fake_harness, monkeypatch):
    def unexpected(*args):
        pytest.fail("Only Codex executors run a sandbox probe")

    monkeypatch.setattr(env_probe, "_sandbox_checks", unexpected)
    checks = probe(tmp_path, lambda request: httpx.Response(200), executors={"claude-a": None})
    assert checks["sandbox"] == {
        "scope": "sandbox", "agent_id": "claude-a", "name": "sandbox", "passed": True,
        "detail": "Executor sandbox probe is not supported yet",
    }
    assert all(check["passed"] and not check.get("warning") for check in checks.values())


@pytest.mark.parametrize("node_version", [None, "v10.24.1"])
def test_harness_reports_node_temp_broker_and_proxy_problems(tmp_path, monkeypatch, fake_harness, node_version):
    if node_version is None:
        del fake_harness.programs["node"]
    else:
        fake_harness.versions["node"] = node_version
    fake_harness.env["HtTp_PrOxY"] = "http://user:proxy-password@proxy.test"

    def deny_temp(*args, **kwargs):
        raise PermissionError(13, "Access denied", str(tmp_path))

    def unreachable(request):
        raise httpx.ConnectTimeout("unreachable")

    monkeypatch.setattr(env_probe.tempfile, "TemporaryDirectory", deny_temp)
    checks = probe(tmp_path, unreachable)
    assert checks["node"]["warning"] and "Studio frontend tests will be skipped" in checks["node"]["detail"]
    for name in ("temp_dir", "temp_git"):
        assert not checks[name]["passed"] and "Access denied" in checks[name]["detail"]
        assert str(tmp_path) in checks[name]["detail"]
    assert not checks["broker"]["passed"] and "ConnectTimeout" in checks["broker"]["detail"]
    assert checks["proxy_env"]["warning"]
    assert checks["proxy_env"]["detail"] == "Proxy variables set: HTTP_PROXY. NO_PROXY covers Broker: no"


def test_temp_git_commit_failure_removes_repo(tmp_path, monkeypatch, fake_harness):
    run = env_probe._run

    def fail_commit(argv, **kwargs):
        if "commit" in argv:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: cannot create lock file")
        return run(argv, **kwargs)

    monkeypatch.setattr(env_probe, "_run", fail_commit)
    checks = probe(tmp_path, lambda request: httpx.Response(503))
    assert not checks["temp_git"]["passed"] and "git commit exited 128" in checks["temp_git"]["detail"]
    assert "cannot create lock file" in checks["temp_git"]["detail"]
    assert not checks["broker"]["passed"] and "HTTP 503" in checks["broker"]["detail"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("no_proxy,covered", [("*", True), ("100.64.0.0/10", True), ("100.100.20.30:80", False)])
def test_no_proxy_coverage(no_proxy, covered):
    check = env_probe._proxy_env_check(httpx.URL(BROKER), {"all_proxy": "configured", "no_proxy": no_proxy})
    assert check["passed"] is covered
    assert check.get("warning", False) is not covered


@pytest.mark.parametrize("overrides,covered", [("<local>;*.example.com", False), ("100.*;<local>", True), ("100.100.20.30", True)])
def test_windows_registry_check(tmp_path, fake_harness, monkeypatch, overrides, covered):
    monkeypatch.setattr(env_probe, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(env_probe, "_read_wininet_proxy", lambda: (True, "private-proxy.test:8080", overrides))
    check = probe(tmp_path, lambda request: httpx.Response(200))["wininet_proxy"]
    assert check["passed"] is covered
    assert check.get("warning", False) is not covered
    assert "ProxyServer=set" in check["detail"] and "private-proxy" not in check["detail"]


def test_no_registry_read_on_non_windows(tmp_path, fake_harness, monkeypatch):
    def unexpected():
        pytest.fail("WinINet is only checked on Windows")

    monkeypatch.setattr(env_probe, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(env_probe, "_read_wininet_proxy", unexpected)
    assert "wininet_proxy" not in probe(tmp_path, lambda request: httpx.Response(200))


@pytest.mark.parametrize("mode", ["missing", "unsupported", "timeout", "windows_error", "works"])
def test_codex_sandbox_probe(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(env_probe, "windows_sandbox_override", list)
    argv_history = []

    def run(argv, **kwargs):
        argv_history.append(argv)
        if argv[-1] == "--help":
            return subprocess.CompletedProcess(argv, int(mode == "unsupported"), "Usage: codex sandbox", "")
        if mode == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if mode == "windows_error":
            error = "Unrelated config output\nwindows sandbox failed: CreateRestrictedToken failed: 87\n"
            return subprocess.CompletedProcess(argv, 1, "", error)
        output = "\n".join(
            f"BSWAT_ENV_CHECK\t{name}\t{status}\t{detail}" for name, status, detail in (
                ("python", "fail", "exit code 103"), ("node", "ok", "Node.js v20"),
                ("git", "ok", "Git 2.45"), ("temp_dir", "ok", "system temp"),
            )
        )
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(env_probe, "resolve_verification_program", lambda *args, **kw:
                        None if mode == "missing" else tmp_path / "codex")
    monkeypatch.setattr(env_probe, "_run", run)
    result = env_probe._sandbox_checks("codex", tmp_path)
    if mode == "works":
        assert argv_history[0][1:] == ["sandbox", "--help"]
        assert argv_history[1][1:5] == ["sandbox", "-c", "sandbox_mode=workspace-write", "--"]
        assert [(check["name"], check["passed"]) for check in result] == [
            ("python", False), ("node", True), ("git", True), ("temp_dir", True),
        ]
        assert result[0]["detail"] == "exit code 103"
    else:
        assert len(result) == 1 and result[0]["warning"] and not result[0]["passed"]
        if mode == "windows_error":
            assert result[0]["detail"] == "codex sandbox exited 1: CreateRestrictedToken failed: 87"


BASE_SANDBOX_ROWS = (
    ("python", "ok", "Python 3.12"), ("node", "ok", "Node.js v20"), ("git", "ok", "Git 2.45"), ("temp_dir", "ok", "temp"),
)


def sandbox_output(*rows):
    return "\n".join(f"BSWAT_ENV_CHECK\t{name}\t{status}\t{detail}" for name, status, detail in rows)


def probe_rows(stdout):
    fields = (line.split("\t", 3) for line in stdout.splitlines())
    return {row[1]: (row[2], row[3]) for row in fields if len(row) == 4 and row[0] == "BSWAT_ENV_CHECK"}


@pytest.mark.parametrize("mode", ["writable", "unwritable", "missing_results"])
def test_codex_sandbox_probe_writes_like_a_task(tmp_path, monkeypatch, mode):
    """B112: use task-shaped folders and the same writable root override as Codex fix rounds."""
    worktrees, artifacts = tmp_path / "wt", tmp_path / "artifacts"
    seen = {}

    def run(argv, **kwargs):
        if argv[-1] == "--help":
            return subprocess.CompletedProcess(argv, 0, "Usage: codex sandbox", "")
        separator = argv.index("--")
        roots = [arg for arg in argv[:separator] if arg.startswith("sandbox_workspace_write.writable_roots=")]
        assert len(roots) == 1
        artifact_dir = Path(json.loads(roots[0].split("=", 1)[1])[0])
        cwd = kwargs["cwd"]
        # Both folders exist before the sandbox starts, as a task's worktree and artifact folder do.
        assert cwd.parent == worktrees and cwd.name.startswith("_env_probe-") and cwd.is_dir()
        assert artifact_dir.parent == artifacts / "_env_probe" and artifact_dir.is_dir()
        invocation = ExecutionInvocation(
            "task", 2, "lease", cwd, artifact_dir / "prompt.md", artifact_dir / "executor-summary.json", artifact_dir,
            resume_session_id="thread", followup_prompt="fix it",
        )
        resume = CodexCliAdapter().build_command(invocation)
        root_arg = roots[0]
        probe_index = argv.index(root_arg)
        resume_index = resume.index(root_arg)
        assert argv[probe_index - 1:probe_index + 1] == resume[resume_index - 1:resume_index + 1] == ["-c", root_arg]
        seen.update(artifact_dir=artifact_dir, shell=argv[separator + 1:])
        rows = list(BASE_SANDBOX_ROWS)
        if mode != "missing_results":
            status = "ok" if mode == "writable" else "fail"
            rows += [("workspace_dir", "ok", str(cwd)), ("artifacts_dir", status, f"{artifact_dir} (directory not visible)")]
        return subprocess.CompletedProcess(argv, 0, sandbox_output(*rows), "")

    monkeypatch.setattr(env_probe, "resolve_verification_program", lambda *args, **kw: tmp_path / "codex")
    monkeypatch.setattr(env_probe, "_run", run)
    result = env_probe._sandbox_checks("codex", tmp_path, worktrees_dir=worktrees, artifacts_dir=artifacts)
    checks = {check["name"]: check for check in result}
    if sys.platform != "win32":
        assert seen["shell"][-1] == str(seen["artifact_dir"])
    if mode == "missing_results":
        assert list(checks) == ["codex_sandbox"] and checks["codex_sandbox"]["warning"]
    else:
        assert checks["workspace_dir"]["passed"]
        artifact_check = checks["artifacts_dir"]
        if mode == "writable":
            assert artifact_check["passed"] and "warning" not in artifact_check
            if sys.platform == "win32":
                assert "fix-round writable_roots override" in artifact_check["detail"]
                assert "first-round codex exec --add-dir access untested" in artifact_check["detail"]
        else:
            # Tasks still finish through the final-message fallback, so this is a warning, not a failure.
            assert not artifact_check["passed"] and artifact_check["warning"]
            assert artifact_check["detail"].endswith("the Worker falls back to its final message")
    assert list(worktrees.iterdir()) == [] and list(artifacts.iterdir()) == []


def test_codex_sandbox_probe_reports_unusable_probe_folders(tmp_path, monkeypatch):
    artifacts = tmp_path / "artifacts"
    artifacts.write_text("not a folder", encoding="utf-8")
    monkeypatch.setattr(env_probe, "resolve_verification_program", lambda *args, **kw: tmp_path / "codex")
    monkeypatch.setattr(env_probe, "_run", lambda *args, **kw: pytest.fail("the sandbox must not start"))
    result = env_probe._sandbox_checks("codex", tmp_path, worktrees_dir=tmp_path / "wt", artifacts_dir=artifacts)
    assert len(result) == 1 and result[0]["warning"]
    assert result[0]["detail"].startswith("Could not create the probe folders")
    assert list((tmp_path / "wt").iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX probe script")
@pytest.mark.parametrize("case", ["writable", "read_only", "missing"])
def test_posix_folder_probe_script(tmp_path, case):
    workspace, artifact_dir = tmp_path / "wt", tmp_path / "art"
    workspace.mkdir()
    if case != "missing":
        artifact_dir.mkdir()
    if case == "read_only":
        if os.geteuid() == 0:
            pytest.skip("root ignores folder permissions")
        artifact_dir.chmod(0o555)
    try:
        result = subprocess.run(
            env_probe._sandbox_shell(artifact_dir), cwd=workspace, capture_output=True, text=True, timeout=60,
        )
    finally:
        if case == "read_only":
            artifact_dir.chmod(0o755)
    rows = probe_rows(result.stdout)
    assert result.returncode == 0 and rows.keys() == env_probe._SANDBOX_NAMES | env_probe._SANDBOX_DIR_NAMES
    assert rows["workspace_dir"][0] == "ok" and Path(rows["workspace_dir"][1]).resolve() == workspace.resolve()
    assert list(workspace.iterdir()) == []
    status, detail = rows["artifacts_dir"]
    if case == "writable":
        assert status == "ok" and list(artifact_dir.iterdir()) == []
    else:
        assert status == "fail"
        assert ("(directory not visible)" if case == "missing" else "(directory visible)") in detail


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell probe script")
def test_windows_folder_probe_script(tmp_path):
    workspace, artifact_dir = tmp_path / "wt", tmp_path / "it's art"
    workspace.mkdir()
    artifact_dir.mkdir()
    for folder, expected in ((artifact_dir, "ok"), (tmp_path / "missing" / "art", "fail")):
        result = subprocess.run(
            env_probe._sandbox_shell(folder), cwd=workspace, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120,
        )
        rows = probe_rows(result.stdout)
        assert rows.keys() == env_probe._SANDBOX_NAMES | env_probe._SANDBOX_DIR_NAMES
        assert rows["workspace_dir"][0] == "ok" and rows["artifacts_dir"][0] == expected
        assert str(folder) in rows["artifacts_dir"][1]
    assert list(workspace.iterdir()) == [] and list(artifact_dir.iterdir()) == []


@pytest.fixture
def app(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker", network_mode="local")
    app = create_unified_app(config, auto_seed_project=False, start_local_worker=False)
    try:
        yield app
    finally:
        app.state.scheduler.storage.close()


def test_live_nodes_summary_and_diagnostic_route(app):
    sched = app.state.scheduler
    for node_id in ("node-a", "node-b", "node-c", "node-d"):
        sched.register_worker({
            "schema_version": "1.0", "node_id": node_id, "host_os": "windows",
            "reported_at": utc_now_iso(), "executors": [],
        })

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BROKER) as client:
            async def enqueue(node_id):
                response = await client.post(f"/api/live/nodes/{node_id}/diagnostics", json={"kind": "probe_node_env"})
                assert response.status_code == 200
                return response.json()["diag_id"]

            warnings = [{"name": "node", "scope": "harness", "passed": False, "warning": True, "detail": "Node 10\nTests skipped"}]
            finished = sched.record_diagnostic_result(diag_id=await enqueue("node-a"), result={"status": "PASSED", "checks": warnings})
            # A newer pending check and many unrelated diagnostics leave the previous probe visible.
            await enqueue("node-a")
            for _ in range(9):
                sched.enqueue_node_diagnostic(node_id="node-a", kind="ping")
            failures = [{"name": "python", "scope": "sandbox", "agent_id": "codex-a", "passed": False, "detail": "exit code 103"}]
            sched.record_diagnostic_result(diag_id=await enqueue("node-b"), result={"status": "FAILED", "checks": failures})
            sched.record_diagnostic_result(diag_id=await enqueue("node-c"), result={"status": "PASSED", "checks": []})

            response = await client.get("/api/live/nodes")
            assert response.status_code == 200
            summaries = {node["node_id"]: node["env_probe"] for node in response.json()["nodes"]}
            assert summaries["node-a"] == {
                "status": "warn", "checked_at": finished["finished_at"],
                "issues": [{"name": "harness.node", "severity": "warn", "detail": "Node 10 Tests skipped"}],
            }
            assert summaries["node-b"]["status"] == "fail"
            assert summaries["node-b"]["issues"] == [{"name": "sandbox.codex-a.python", "severity": "fail", "detail": "exit code 103"}]
            assert summaries["node-c"]["status"] == "ok" and summaries["node-c"]["issues"] == []
            assert summaries["node-d"] is None

    asyncio.run(exercise())


def test_startup_probe_runs_once_in_background_and_uploads_result(tmp_path, app, monkeypatch):
    adapter = MockAdapter("mock-a")
    worker = WorkerDaemon(
        WorkerConfig(node_id="node-a", broker_url=BROKER, local_root=tmp_path / "worker"),
        adapters={adapter.agent_id: adapter}, transport=httpx.ASGITransport(app=app),
    )
    monkeypatch.setattr(worker, "_verification_programs", AsyncMock(return_value=None))
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])

    async def exercise():
        started, release = asyncio.Event(), asyncio.Event()

        async def probe_mock(url, *, executors, cwd, transport, worktrees_dir, artifacts_dir):
            assert url == BROKER and executors == {"mock-a": None} and cwd == worker.config.local_root
            assert (worktrees_dir, artifacts_dir) == (worker.config.worktrees_dir, worker.config.artifacts_dir)
            assert transport is worker._transport
            started.set()
            await release.wait()
            return [{"name": "sandbox", "scope": "sandbox", "passed": True, "detail": "not supported yet"}]

        monkeypatch.setattr("ma_worker.daemon.probe_node_env", probe_mock)
        assert await worker.register_initial()
        # The queue hands out the startup probe once, even if the same config request is repeated.
        startup_token = worker._startup_env_probe
        await asyncio.wait_for(worker.sync_remote_config_and_diagnostics(), timeout=2)
        await asyncio.wait_for(started.wait(), timeout=2)
        worker._startup_env_probe = startup_token
        await worker.sync_remote_config_and_diagnostics()
        claimed = asyncio.Event()

        async def claim():
            claimed.set()
            return []

        monkeypatch.setattr(worker, "claim_available_tasks", claim)
        single_pass = asyncio.create_task(worker.run_once())
        try:
            await asyncio.wait_for(claimed.wait(), timeout=2)
            assert not single_pass.done()
        finally:
            release.set()
            await asyncio.wait_for(single_pass, timeout=2)

        await worker.register_node()  # heartbeat
        await worker.sync_remote_config_and_diagnostics()
        diagnostics = app.state.scheduler.list_node_diagnostics("node-a")
        assert len(diagnostics) == 1 and diagnostics[0]["kind"] == "probe_node_env"
        assert diagnostics[0]["status"] == "PASSED"
        assert app.state.scheduler.latest_node_env_probe("node-a")["result"]["checks"][0]["passed"]

    asyncio.run(exercise())
