"""Smoke test: `ma serve` as a real OS process, driven over HTTP the way the planner Claude drives it.

Unlike test_broker_brain_and_e2e (which runs uvicorn in a thread and calls `daemon.run_once()` by hand),
this boots the unified server in a subprocess with its embedded Worker polling on its own, then uses the
MCP tool surface only: create a run, submit a one-task DAG with a minimal spec, long-wait on events,
read the report, accept & merge. It finally checks the bare repo: integration advanced, `main` untouched.

By default it uses the embedded mock executor and costs nothing. With MA_SMOKE_EXECUTOR=codex (or agy), it
hot-adds that real CLI to the embedded node through the Studio route, the way a user would, and gives it a
small real task (one paid run on the account the CLI is logged in to). MA_SMOKE_MODEL optionally pins the model.

Against a broker that is already running (e.g. with a Windows worker paired), set
MA_SMOKE_BROKER_URL and MA_SMOKE_TARGET_WORKER (an executor already registered there); outside `local` mode also
MA_SMOKE_TOKEN_REF (e.g. file:<data-dir>/secrets/dashboard_token). Verification then runs on that worker with
MA_SMOKE_VERIFY_CMD (default: `python -m pytest -q -p no:cacheprovider {test_file}`). A real executor gets
file names unique to the run (B54), so a second run against the same broker must still change the repo.

MA_SMOKE_INSTALLED=1 boots the `bswat` console script found next to the running interpreter, outside the source tree and
without PYTHONPATH: run this file with the Python of a virtual environment the wheel was installed into (F3).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import shutil

import httpx
import pytest

from helpers import DISCOVERED_EXECUTOR_CLIS

from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server

REPO_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ID = "multi-agent"  # registered by `ma serve --demo` from configs/project-demo.example.json
INTEGRATION_BRANCH = "agent/integration"
MOCK_WORKER_ID = "local-mock-1"
SMOKE_EXECUTOR = os.environ.get("MA_SMOKE_EXECUTOR", "mock").strip().lower()
REAL = SMOKE_EXECUTOR != "mock"
INSTALLED = os.environ.get("MA_SMOKE_INSTALLED", "").strip() == "1"
TARGET_WORKER_ID = f"smoke-{SMOKE_EXECUTOR}" if REAL else MOCK_WORKER_ID
EXTERNAL_URL = os.environ.get("MA_SMOKE_BROKER_URL", "").strip().rstrip("/")
if EXTERNAL_URL:
    REAL = True  # an existing broker's executor is driven like a real one: no mock-only title tags
    TARGET_WORKER_ID = os.environ.get("MA_SMOKE_TARGET_WORKER", "").strip()
STARTUP_TIMEOUT_SEC = 30
TASK_TIMEOUT_SEC = 600 if REAL else 90


def _operator_token() -> str | None:
    ref = os.environ.get("MA_SMOKE_TOKEN_REF", "").strip()
    if not ref:
        return None
    from ma_core.security import resolve_secret_ref

    return resolve_secret_ref(ref)


def _auth_headers() -> dict[str, str]:
    token = _operator_token()
    return {"Authorization": f"Bearer {token}"} if token else {}
CALL_TIMEOUT_SEC = 30


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _tool(mcp, name: str, args: dict) -> dict:
    # Bounded: a stalled server must fail this test, not hang it (the brain client itself waits up to 310s).
    res = await asyncio.wait_for(mcp.call_tool(name, args), timeout=CALL_TIMEOUT_SEC)
    return json.loads(res.content[0].text)


def _rev_count(bare_repo: Path, ref: str) -> int:
    out = subprocess.check_output(["git", "-C", str(bare_repo), "rev-list", "--count", ref], text=True)
    return int(out.strip())


@pytest.mark.slow
@unittest.skipUnless(SMOKE_EXECUTOR in ("mock", "codex", "agy"), "MA_SMOKE_EXECUTOR must be mock, codex or agy")
@unittest.skipIf(
    not EXTERNAL_URL and REAL and shutil.which(SMOKE_EXECUTOR) is None, f"{SMOKE_EXECUTOR} CLI not on PATH"
)
class ServeProcessSmokeTest(unittest.TestCase):
    """The local tests share one `ma serve` process (started only without MA_SMOKE_BROKER_URL).

    Each local test uses its own task_id (so its own files), sets post-merge verification explicitly and checks
    integration against the commit count it saw before it started, so they do not depend on order or each other.
    """

    _tmp: tempfile.TemporaryDirectory | None = None
    _proc: subprocess.Popen | None = None
    base_url = ""
    data_dir = Path()
    log_path = Path()

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if EXTERNAL_URL:
            return
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.data_dir = tmp / "data"
        cls.log_path = tmp / "serve.log"
        port = _free_port()
        cls.base_url = f"http://127.0.0.1:{port}"
        env = {
            **os.environ,
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        command = [sys.executable, "-m", "ma_core.serve"]
        cwd: Path = REPO_ROOT
        if INSTALLED:
            env.pop("PYTHONPATH")
            command = [str(Path(sys.executable).with_name("bswat.exe" if os.name == "nt" else "bswat")), "serve"]
            cwd = tmp
        # Local smoke runs discover the embedded node through its mock executor.
        env.pop("MA_DISABLE_MOCK", None)
        try:
            if not REAL:
                # Shadow host executor CLIs in the child while retaining git and other system tools.
                bin_dir = tmp / "bin"
                bin_dir.mkdir()
                for name in DISCOVERED_EXECUTOR_CLIS:
                    if os.name == "nt":
                        (bin_dir / f"{name}.cmd").write_text("@exit /b 1\n", encoding="utf-8")
                    else:
                        shim = bin_dir / name
                        shim.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
                        shim.chmod(0o755)
                env["PATH"] = os.pathsep.join((str(bin_dir), env.get("PATH", os.defpath)))
                # Nor the sign-ins they keep: an account paid by use is asked for its balance (ma_worker/balance.py).
                env.update(CLAUDE_CONFIG_DIR=str(tmp / "no-claude"), DSH_HOME=str(tmp / "no-dsh"))
            with open(cls.log_path, "w", encoding="utf-8") as log:
                cls._proc = subprocess.Popen(
                    [*command, "--port", str(port), "--data-dir", str(cls.data_dir), "--demo"],
                    cwd=cwd,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
        except BaseException:
            cls._tmp.cleanup()
            cls._tmp = None
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        proc, cls._proc = cls._proc, None
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if cls._tmp is not None:
            cls._tmp.cleanup()
            cls._tmp = None
        super().tearDownClass()

    @unittest.skipUnless(EXTERNAL_URL, "set MA_SMOKE_BROKER_URL to drive an already-running broker")
    def test_existing_broker_runs_task_to_merge(self) -> None:
        self.assertTrue(TARGET_WORKER_ID, "set MA_SMOKE_TARGET_WORKER to an executor registered on that broker")
        asyncio.run(self._drive(EXTERNAL_URL, task_id=f"smoke-{int(time.time())}"))

    @unittest.skipIf(EXTERNAL_URL, "MA_SMOKE_BROKER_URL is set: only the existing broker is driven")
    def test_serve_process_runs_task_to_merge_over_http(self) -> None:
        self._drive_shared_server(task_id="smoke-01", post_merge=False)

    @unittest.skipIf(EXTERNAL_URL or REAL, "the post-merge variant runs only against the local mock loop")
    def test_serve_process_verifies_the_merge_result_before_integration_moves(self) -> None:
        """B22 through the real process: the embedded Worker verifies the staged merge, then integration moves."""
        self._drive_shared_server(task_id="smoke-02", post_merge=True)

    def _drive_shared_server(self, *, task_id: str, post_merge: bool) -> None:
        self.assertIsNotNone(self._proc, "the shared `ma serve` process was not started")
        bare_repo = self.data_dir / "repos" / f"{PROJECT_ID}.git"
        try:
            self.assertIsNone(self._proc.poll(), "the shared `ma serve` process has exited")
            asyncio.run(self._wait_for_worker(self.base_url, MOCK_WORKER_ID))
            integration_before = _rev_count(bare_repo, f"refs/heads/{INTEGRATION_BRANCH}")
            asyncio.run(self._drive(self.base_url, task_id=task_id, post_merge=post_merge))
            self.assertEqual(_rev_count(bare_repo, "refs/heads/main"), 1, "main must never be written")
            self.assertGreater(_rev_count(bare_repo, f"refs/heads/{INTEGRATION_BRANCH}"), integration_before)
        except BaseException:
            log = self.log_path.read_text(encoding="utf-8", errors="replace") if self.log_path.is_file() else ""
            sys.stderr.write(f"\n--- ma serve log ---\n{log[-4000:]}\n")
            raise

    async def _drive(
        self, base_url: str, task_id: str = "smoke-01", *, post_merge: bool | None = None
    ) -> None:
        """post_merge None leaves the broker's post-merge setting alone (an existing broker is not ours to change)."""
        if EXTERNAL_URL:
            await self._wait_for_worker(base_url, TARGET_WORKER_ID)
        else:
            await self._wait_for_worker(base_url, MOCK_WORKER_ID)
            if REAL:
                await self._add_real_executor(base_url)
        mcp = create_mcp_server(BrokerBrainClient(broker_url=base_url, token=_operator_token()))

        run = await _tool(mcp, "create_or_update_run", {"project_id": PROJECT_ID, "goal": "Smoke-test the loop"})
        run_id = run["run_id"]

        # A minimal spec, as Claude would write it; the MCP layer fills in schema boilerplate.
        # [MOCK_FIX_ROUND] makes the mock fail verification once, exercising the worker's local fix loop.
        # B54: a real executor works on the shared integration branch, so fixed names would already exist on
        # the second run and an executor that changes nothing would still pass.
        suffix = task_id.rsplit("-", 1)[-1] if REAL else "01"
        # The mock executor names its files after the task (test_<task_id>.py), so each task has its own.
        module, test_file = (
            (f"smoke_add_{suffix}", f"test_smoke_{suffix}.py")
            if REAL
            else ("smoke_add", f"test_{task_id.replace('-', '_')}.py")
        )
        if REAL:
            title = "Build adder"
            objective = {
                "summary": (
                    f"Create `{module}.py` with `add(a, b)` returning a + b, and `{test_file}` with one pytest "
                    "test of it. Nothing else; no network access needed."
                ),
                "acceptance_criteria": [f"`pytest {test_file}` passes"],
            }
        else:
            title = "[MOCK_FIX_ROUND] Build adder"
            objective = {"summary": "Implement add(a, b)", "acceptance_criteria": ["pytest passes"]}
        # Verification runs on the worker, so an external one gets a plain `python` (its own, e.g. an activated venv).
        verify_cmd = (
            os.environ.get("MA_SMOKE_VERIFY_CMD", "python -m pytest -q -p no:cacheprovider {test_file}").format(
                test_file=test_file
            )
            if EXTERNAL_URL
            else f'"{sys.executable}" -m pytest -q -p no:cacheprovider {test_file}'
        )
        task = {
            "task_id": task_id,
            "target_agent": TARGET_WORKER_ID,
            "title": title,
            "objective": objective,
            "verification": {
                "commands": [
                    {
                        "name": "unit-tests",
                        "cmd": verify_cmd,
                        "required": True,
                        "timeout_sec": 60,
                    }
                ]
            },
        }
        if REAL:
            task["execution_limits"] = {"timeout_sec": TASK_TIMEOUT_SEC - 60}
        submitted = await _tool(mcp, "submit_task_dag", {"project_id": PROJECT_ID, "run_id": run_id, "tasks": [task]})
        self.assertNotEqual(submitted.get("ok"), False, submitted)

        report = await self._await_report(mcp, task_id)
        self.assertEqual(report["status"], "SUCCESS", report)
        if not REAL:
            self.assertEqual(report["local_fix_rounds_used"], 1)
        self.assertTrue(report["git"]["pushed"])
        if REAL:
            changed = {f["path"] for f in report["git"]["changed_files"]}
            self.assertTrue({f"{module}.py", test_file} <= changed, changed)
        self.assertTrue(all(v["exit_code"] == 0 for v in report["verification_results"] if v.get("required", True)))

        if post_merge is not None:
            # Set explicitly either way: the local tests share one server, and the setting is per project.
            commands = (
                [{"name": "merged-suite", "cmd": verify_cmd, "required": True, "timeout_sec": 60}] if post_merge else []
            )
            async with httpx.AsyncClient(base_url=base_url, headers=_auth_headers(), timeout=10.0) as client:
                resp = await client.put(
                    f"/api/live/projects/{PROJECT_ID}/post-merge-verification", json={"commands": commands}
                )
                self.assertEqual(resp.status_code, 200, resp.text)

        merged = await _tool(
            mcp, "accept_and_merge_task", {"project_id": PROJECT_ID, "task_id": task_id, "review_summary": "LGTM"}
        )
        if post_merge:
            self.assertEqual(merged.get("status"), "MERGE_VERIFYING", merged)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                snap = await _tool(mcp, "get_project_snapshot", {"project_id": PROJECT_ID, "run_id": run_id})
                if snap["active_run"]["status"] == "COMPLETED":
                    break
                await asyncio.sleep(1.0)
        else:
            self.assertTrue(merged["merged"], merged)

        snap = await _tool(mcp, "get_project_snapshot", {"project_id": PROJECT_ID, "run_id": run_id})
        self.assertEqual(snap["active_run"]["status"], "COMPLETED", snap)

    async def _wait_for_worker(self, base_url: str, agent_id: str) -> dict:
        deadline = time.monotonic() + STARTUP_TIMEOUT_SEC
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0, trust_env=False, headers=_auth_headers()) as client:
            while time.monotonic() < deadline:
                try:
                    resp = await client.get("/api/v1/brain/workers")
                    if resp.status_code == 200:
                        for node in resp.json().get("workers", []):
                            if any(ex.get("agent_id") == agent_id for ex in node.get("executors") or []):
                                return node
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.3)
        self.fail(f"executor '{agent_id}' did not register within {STARTUP_TIMEOUT_SEC}s")

    async def _add_real_executor(self, base_url: str) -> None:
        node = await self._wait_for_worker(base_url, MOCK_WORKER_ID)
        cfg = {"agent_id": TARGET_WORKER_ID, "executor_type": SMOKE_EXECUTOR, "reasoning_effort": "low"}
        if os.environ.get("MA_SMOKE_MODEL"):
            cfg["model_hint"] = os.environ["MA_SMOKE_MODEL"]
        async with httpx.AsyncClient(base_url=base_url, timeout=15.0, trust_env=False, headers=_auth_headers()) as client:
            resp = await client.post(f"/api/live/nodes/{node['node_id']}/executors", json=cfg)
            self.assertEqual(resp.status_code, 200, resp.text)
        await self._wait_for_worker(base_url, TARGET_WORKER_ID)

    async def _await_report(self, mcp, task_id: str) -> dict:
        deadline = time.monotonic() + TASK_TIMEOUT_SEC
        after_seq = 0
        while time.monotonic() < deadline:
            events = await _tool(
                mcp, "await_events", {"project_id": PROJECT_ID, "after_event_seq": after_seq, "timeout_sec": 5}
            )
            after_seq = max([after_seq, *(int(e.get("seq", 0)) for e in events.get("events", []))])
            try:
                report = await _tool(mcp, "get_task_report", {"project_id": PROJECT_ID, "task_id": task_id})
            except Exception:
                continue
            if report.get("status"):
                return report
        self.fail(f"no report for {task_id} within {TASK_TIMEOUT_SEC}s")


@pytest.mark.slow
@pytest.mark.skipif(bool(EXTERNAL_URL) or REAL, reason="`bswat demo` boots its own server with the mock executor")
def test_demo_command_runs_one_task_to_merge_and_exits(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """F46: `bswat demo` as a stranger runs it, with a verification command that needs no pytest."""
    if os.name == "nt":
        # Leave room for xdist and the nested demo worktree in Git for Windows' GIT_DIR.
        tmp_path = tmp_path_factory.mktemp("demo")
    data_dir = tmp_path / "data"
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    command = [sys.executable, "-m", "ma_core.serve"]
    cwd: Path = REPO_ROOT
    if INSTALLED:
        env.pop("PYTHONPATH")
        command = [str(Path(sys.executable).with_name("bswat.exe" if os.name == "nt" else "bswat"))]
        cwd = tmp_path
    def run_demo(*extra: str, temp_root: Path | None = None, expect_code: int = 0) -> str:
        run_env = dict(env)
        if temp_root is not None:
            temp_root.mkdir()
            run_env.update(TMPDIR=str(temp_root), TEMP=str(temp_root), TMP=str(temp_root))
        proc = subprocess.run(
            [*command, "demo", "--no-browser", "--exit-when-done", *extra],
            cwd=cwd,
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=TASK_TIMEOUT_SEC + STARTUP_TIMEOUT_SEC,
        )
        assert proc.returncode == expect_code, proc.stdout[-4000:]
        return proc.stdout

    out = run_demo("--data-dir", str(data_dir))
    assert f"Accepted and merged into {INTEGRATION_BRANCH} at commit " in out, out[-4000:]
    bare_repo = data_dir / "repos" / f"{PROJECT_ID}.git"
    assert _rev_count(bare_repo, "refs/heads/main") == 1, "main must never be written"
    assert _rev_count(bare_repo, f"refs/heads/{INTEGRATION_BRANCH}") > 1
    # Attempt 1 fails on the check's own assertion, as the Broker's report has it, not on a missing file.
    assert "'adder-test' exit code 1" in out and "AssertionError: add(2, 3) returned -1, expected 5" in out, out
    assert "ModuleNotFoundError" not in out and "No such file" not in out, out
    # The Worker's own lines go to the log file in the data directory, not between the steps.
    assert "[ma-worker]" not in out, out
    assert "[ma-worker] Claimed task" in (data_dir / "demo-server.log").read_text(encoding="utf-8")

    # Without --data-dir the demo makes a temporary directory and removes it on a clean exit.
    temp_root = tmp_path / "tmp"
    out = run_demo(temp_root=temp_root)
    assert "Data directory: " + str(temp_root / "bswat-demo-") in out, out
    # Only the demo's own directory: a host CLI probed at startup may leave files of its own in the temporary
    # directory (OpenCode's runtime unpacks a library there when asked for its version).
    assert list(temp_root.glob("bswat-demo-*")) == [], out

    # A server that cannot start: the reason is shown although the server's output goes to the log file,
    # and the temporary directory stays, with the log, for whoever reports the problem.
    failed_root = tmp_path / "tmp-failed"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        out = run_demo("--port", str(taken.getsockname()[1]), temp_root=failed_root, expect_code=1)
    (kept,) = failed_root.glob("bswat-demo-*")
    assert f"Data directory kept: {kept}" in out and f"Server and Worker log: {kept / 'demo-server.log'}" in out, out
    assert "error while attempting to bind" in out, out


if __name__ == "__main__":
    unittest.main()
