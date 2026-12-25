"""F59: project environment prepare commands, from project config through claims to the Worker and its Harness."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from helpers import NO_GAPS, sample_project_cfg, sample_task

from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.verification_commands import VerificationCommandError
from ma_worker.adapters.base import ExecutionEvent, ExecutionInvocation
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.harness import VerificationHarness, VerificationRunOutcome, _resolve_program, verification_env
from ma_worker.project_prepare import (
    CACHE_ENV, UV_ENV, ProjectEnv, ProjectSetup, _HostLock, prepare_commands, project_env, run_prepare,
)
from test_land_main import anyio_backend, project, server  # noqa: F401

PROJECT = "prep"
WORKER = "local-mock-1"
NODE = "linux-node"
POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="fake executables are POSIX shell scripts")
SYNC = {"name": "sync", "cmd": "uv sync --locked", "timeout_sec": 900}
PREPARE_CAPS = ["verification.direct_exec", "project.prepare_commands"]


@pytest.fixture
def broker(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    scheduler = BrokerScheduler(storage, config)
    scheduler.register_project(sample_project_cfg(PROJECT))
    try:
        yield scheduler
    finally:
        storage.close()


def run(broker):
    return broker.create_or_update_run(project_id=PROJECT, goal="prepare")["run_id"]


def task(run_id, task_id="t1", **kwargs):
    return sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title=f"Task {task_id}", **kwargs)


def register(broker, programs=None, *, capabilities=PREPARE_CAPS):
    broker.register_worker({
        "schema_version": "1.0", "node_id": NODE, "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": WORKER, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": [], "max_concurrency": 5, "current_load": 0,
        }],
        "worker_capabilities": list(capabilities),
        **({"verification_programs": programs} if programs is not None else {}),
    })


def claim(broker):
    return broker.claim_tasks(node_id=NODE, executor_ids=[WORKER], max_items=5)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "t@example.com")
    git(path, "config", "user.name", "t")
    (path / ".gitignore").write_text("build/\n", encoding="utf-8")
    (path / "README.md").write_text("x\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return path


def py(code: str) -> dict:
    """A prepare/verification command running the Worker's python on `code` (no double quotes inside)."""
    return {"name": "step", "cmd": f'python -c "{code}"', "required": True, "timeout_sec": 60}


def fake_venv_script(tmp_path: Path) -> Path:
    """A script that, run as a prepare command, fakes `uv sync`: a venv whose `python` and `f59-tool` echo their args."""
    script = tmp_path / "make_venv.py"
    script.write_text(
        "import os, pathlib\n"
        "bin_dir = pathlib.Path(os.environ['UV_PROJECT_ENVIRONMENT'], 'bin')\n"
        "bin_dir.mkdir(parents=True, exist_ok=True)\n"
        "for name in ('python', 'f59-tool'):\n"
        "    target = bin_dir / name\n"
        "    target.write_text('#!/bin/sh\\necho project-' + name + ' \"$@\"\\n')\n"
        "    target.chmod(0o755)\n",
        encoding="utf-8",
    )
    return script


# Broker: configuration, claims and admission


def test_setter_stores_validates_and_clears(broker):
    saved = broker.set_prepare_commands(PROJECT, [{**SYNC, "required": True}])
    assert saved == {"project_id": PROJECT, "prepare_commands": [SYNC]}
    for bad in ({"name": "two", "cmd": "uv sync\nnpm ci"}, {"name": "slow", "cmd": "uv sync", "timeout_sec": 3600},
                {"cmd": "uv sync"}):
        with pytest.raises(ValueError):
            broker.set_prepare_commands(PROJECT, [bad])
    assert broker.get_project(PROJECT)["config"]["prepare_commands"] == [SYNC]
    assert broker.set_prepare_commands(PROJECT, [])["prepare_commands"] is None
    assert "prepare_commands" not in broker.get_project(PROJECT)["config"]


@pytest.mark.anyio
async def test_route_is_operator_only_validates_and_clears(project):  # noqa: F811
    app, client, *_ = project
    sched = app.state.scheduler
    url = "/api/live/projects/shop/prepare-commands"
    token = sched.create_brain("shop-brain", "Shop Brain", ["shop"])
    denied = await client.put(url, json={"commands": [SYNC]}, headers={"Authorization": f"Bearer {token}"})
    assert denied.status_code == 401
    saved = await client.put(url, json={"commands": [{**SYNC, "required": True}]})
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"project_id": "shop", "prepare_commands": [SYNC]}
    for bad in ([{"name": "missing-cmd"}], "uv sync"):
        assert (await client.put(url, json={"commands": bad})).status_code == 400
    assert sched.get_project("shop")["config"]["prepare_commands"] == [SYNC]
    cleared = await client.put(url, json={"commands": []})
    assert cleared.json() == {"project_id": "shop", "prepare_commands": None}
    assert "prepare_commands" not in sched.get_project("shop")["config"]


def test_claims_carry_prepare_commands_only_when_configured(broker):
    register(broker)
    run_id = run(broker)
    broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, "plain")])
    (plain,) = claim(broker)
    assert "project_prepare_commands" not in plain

    broker.set_prepare_commands(PROJECT, [SYNC])
    broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, "prepared")])
    (prepared,) = claim(broker)
    assert prepared["project_prepare_commands"] == [SYNC]


def test_older_workers_do_not_claim_prepare_projects_and_the_wait_says_why(broker):
    """A Worker without F59 would ignore the commands and verify in its own environment."""
    register(broker, capabilities=["verification.direct_exec"])
    broker.set_prepare_commands(PROJECT, [SYNC])
    run_id = run(broker)
    broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id)])
    assert claim(broker) == []
    assert broker.get_task_waiting_reason("t1") == {
        "reason": "worker_upgrade_required", "agent_id": WORKER, "required_capability": "project.prepare_commands",
    }
    register(broker)
    assert broker.get_task_waiting_reason("t1") is None
    (item,) = claim(broker)
    assert item["task_spec"]["task_id"] == "t1"


def test_project_tools_pass_admission_only_with_prepare_commands(broker):
    """The Worker inventory lists its own PATH; a project's tools exist only after its prepare commands ran."""
    register(broker, ["python", "git"])
    run_id = run(broker)
    with pytest.raises(VerificationCommandError, match="'f59-tool'.*PATH"):
        broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, verify_cmd="f59-tool --check")])
    broker.set_prepare_commands(PROJECT, [SYNC])
    queued = broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, verify_cmd="f59-tool --check")])
    assert queued["queued_task_ids"] == ["t1"]
    with pytest.raises(VerificationCommandError, match="Split lines"):
        broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, "t2", verify_cmd="a\nb")])
    (item,) = claim(broker)
    assert item["task_spec"]["task_id"] == "t1"


# Worker: prepare runs


class FakeHarness:
    """Records overlapping runs; each command 'passes' after a short sleep."""

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.calls = 0

    async def run_checks(self, **kwargs):
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0.05)
        self.active -= 1
        return VerificationRunOutcome(all_required_passed=True, results=[])


def test_prepare_commands_normalise_to_required_with_a_longer_default_timeout():
    assert prepare_commands({"project_prepare_commands": [{"name": "a", "cmd": "npm ci"}, {"name": "b"}]}) == [
        {"timeout_sec": 600, "name": "a", "cmd": "npm ci", "required": True},
    ]
    assert prepare_commands({}) == [] and prepare_commands(None) == []


@POSIX_ONLY
def test_each_command_sees_the_cache_and_the_environment_once_it_exists(tmp_path):
    repo = init_repo(tmp_path / "wt")
    env = project_env(tmp_path / "worker", PROJECT)
    harness = VerificationHarness(tmp_path / "artifacts")
    commands = prepare_commands({"project_prepare_commands": [
        {"name": "venv", "cmd": f'python "{fake_venv_script(tmp_path)}"'},
        {"name": "check", "cmd": "python -m pip --version"},
        {"name": "cache", "cmd": f'sh -c "echo ${CACHE_ENV} ${UV_ENV}"'},
    ]})
    outcome = asyncio.run(run_prepare(
        harness, env, asyncio.Lock(), project_id=PROJECT, task_id="t1", attempt_no=1, worktree_path=repo,
        commands=commands,
    ))
    assert outcome.passed, outcome.summary
    assert env.python() == str(env.venv_dir / "bin" / "python")
    assert "project-python -m pip --version" in outcome.results[1]["output_tail"]
    assert f"{env.cache_dir} {env.venv_dir}" in outcome.results[2]["output_tail"]
    assert env.cache_dir == tmp_path / "worker" / "cache" / PROJECT


def test_failure_stops_at_the_first_command_and_names_it(tmp_path):
    repo = init_repo(tmp_path / "wt")
    harness = VerificationHarness(tmp_path / "artifacts")
    commands = prepare_commands({"project_prepare_commands": [
        {**py("import sys; print('lock file is stale'); sys.exit(3)"), "name": "sync"},
        {**py("open('never', 'w')"), "name": "after"},
    ]})
    outcome = asyncio.run(run_prepare(
        harness, project_env(tmp_path / "worker", PROJECT), asyncio.Lock(), project_id=PROJECT, task_id="t1",
        attempt_no=1, worktree_path=repo, commands=commands,
    ))
    assert not outcome.passed
    assert [r["name"] for r in outcome.results] == ["sync"]
    assert outcome.summary.startswith("Project prepare command 'sync' failed (exit 3): ")
    assert "lock file is stale" in outcome.summary
    assert not (repo / "never").exists()


@pytest.mark.parametrize(("path", "passed"), [("junk.txt", False), ("build/out.txt", True), ("README.md", False)])
def test_prepare_must_leave_the_worktree_unchanged(tmp_path, path, passed):
    """Whatever prepare leaves in the worktree would be committed with the task; ignored paths are fine."""
    repo = init_repo(tmp_path / "wt")
    harness = VerificationHarness(tmp_path / "artifacts")
    write = py(f"import pathlib; p = pathlib.Path('{path}'); p.parent.mkdir(exist_ok=True); p.write_text('generated')")
    outcome = asyncio.run(run_prepare(
        harness, project_env(tmp_path / "worker", PROJECT), asyncio.Lock(), project_id=PROJECT, task_id="t1",
        attempt_no=1, worktree_path=repo, commands=prepare_commands({"project_prepare_commands": [write]}),
    ))
    assert outcome.passed is passed
    if not passed:
        assert outcome.summary.startswith(f"Project prepare commands changed the worktree: {path}.")
        assert "uv sync --locked" in outcome.summary
        assert outcome.results[-1]["name"] == "prepare: worktree unchanged"


def test_runs_are_serialised_per_project(tmp_path):
    repo = init_repo(tmp_path / "wt")
    harness = FakeHarness()
    lock = asyncio.Lock()
    commands = prepare_commands({"project_prepare_commands": [SYNC, {**SYNC, "name": "npm"}]})

    async def scenario():
        env = project_env(tmp_path / "worker", PROJECT)
        await asyncio.gather(*(
            run_prepare(harness, env, lock, project_id=PROJECT, task_id=f"t{n}", attempt_no=1,
                        worktree_path=repo, commands=commands)
            for n in range(3)
        ))

    asyncio.run(scenario())
    assert harness.calls == 6 and harness.max_active == 1


def test_another_process_lock_is_waited_for_and_a_leftover_file_is_not(tmp_path):
    repo = init_repo(tmp_path / "wt")
    env = project_env(tmp_path / "worker", PROJECT)
    (env.cache_dir / ".prepare.lock").write_text("12345")  # Left by a Worker that died: no lock is held on it.
    harness = FakeHarness()

    async def scenario():
        held = _HostLock(env.cache_dir / ".prepare.lock")
        assert held.try_acquire()
        job = asyncio.create_task(run_prepare(
            harness, env, asyncio.Lock(), project_id=PROJECT, task_id="t1", attempt_no=1, worktree_path=repo,
            commands=prepare_commands({"project_prepare_commands": [SYNC]}),
        ))
        await asyncio.sleep(0.3)
        assert harness.calls == 0 and not job.done()
        held.release()
        return await asyncio.wait_for(job, 5)

    assert asyncio.run(scenario()).passed and harness.calls == 1


@POSIX_ONLY
def test_the_os_releases_the_lock_of_a_process_that_died(tmp_path):
    path = tmp_path / ".prepare.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, os, sys, time\n"
         f"fd = os.open({str(path)!r}, os.O_RDWR | os.O_CREAT)\n"
         "fcntl.flock(fd, fcntl.LOCK_EX)\n"
         "print('held', flush=True)\n"
         "time.sleep(60)\n"],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        assert not _HostLock(path).try_acquire()
    finally:
        holder.kill()
        holder.wait(10)
    lock = _HostLock(path)
    assert lock.try_acquire()
    lock.release()


# Harness and executor: the project's interpreter


def test_python_means_the_project_interpreter_only_when_one_is_given(tmp_path):
    interpreter = str(tmp_path / "venv" / "bin" / "python")
    env = verification_env(interpreter=interpreter)
    assert env["PATH"].split(os.pathsep)[0] == str(tmp_path / "venv" / "bin")
    for name in ("python", "python3"):
        assert _resolve_program(name, False, env, None, interpreter) == Path(interpreter)
    plain = verification_env()
    assert _resolve_program("python", False, plain, None) == Path(sys.executable)
    assert _resolve_program("python3", False, plain, None) != Path(interpreter)
    assert _resolve_program("python", True, env, None, interpreter) != Path(interpreter)


def test_windows_environment_layout(tmp_path, monkeypatch):
    env = ProjectEnv(tmp_path / "cache")
    exe = env.venv_dir / "Scripts" / "python.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(os, "name", "posix")
    assert env.python() is None  # The POSIX layout has no bin/python here.
    monkeypatch.setattr(os, "name", "nt")
    assert env.python() == str(exe)


@POSIX_ONLY
def test_harness_runs_checks_with_the_project_interpreter_and_variables(tmp_path):
    env = ProjectEnv(tmp_path / "cache")
    script = fake_venv_script(tmp_path)
    subprocess.run([sys.executable, str(script)], env={**os.environ, **env.env()}, check=True)
    repo = init_repo(tmp_path / "wt")
    outcome = asyncio.run(VerificationHarness(tmp_path / "artifacts").run_checks(
        project_id=PROJECT, task_id="t1", attempt_no=1, worktree_path=repo,
        commands=[
            {"name": "tests", "cmd": "python -m pytest -q", "required": True},
            {"name": "tool", "cmd": "f59-tool --check", "required": True},
            {"name": "uv", "cmd": f"echo ${UV_ENV}", "shell": True, "required": True},
        ],
        extra_env=env.env(), interpreter=env.python(),
    ))
    assert outcome.all_required_passed, outcome.results
    tails = [r["output_tail"] for r in outcome.results]
    assert "project-python -m pytest -q" in tails[0]
    assert "project-f59-tool --check" in tails[1]
    assert str(env.venv_dir) in tails[2]


def test_executor_launch_env_carries_the_project_environment(tmp_path):
    adapter = MockAdapter(WORKER)
    invocation = ExecutionInvocation(
        task_id="t1", attempt_no=1, lease_id="l1", worktree_path=tmp_path, prompt_file=tmp_path / "p.md",
        output_summary_path=tmp_path / "s.json", artifact_dir=tmp_path,
    )
    assert adapter._launch_env(invocation) == adapter._launch_env()
    invocation.project_env = ProjectEnv(tmp_path / "cache").env()
    invocation.project_python = str(tmp_path / "cache" / "venv" / "bin" / "python")
    env = adapter._launch_env(invocation)
    assert env[UV_ENV] == str(tmp_path / "cache" / "venv")
    assert env[CACHE_ENV] == str(tmp_path / "cache")
    assert env["PATH"].split(os.pathsep)[0] == str(tmp_path / "cache" / "venv" / "bin")
    assert env["MA_AGENT_ID"] == WORKER


# Worker daemon: whole attempts and merge checks


def daemon_for(broker, tmp_path) -> WorkerDaemon:
    register(broker)
    return WorkerDaemon(WorkerConfig(
        node_id="node", broker_url=broker.config.data_dir.as_uri(), local_root=tmp_path / "worker",
    ))


def execute(broker, daemon, item, edit):
    item["git_remote_path"] = f"/repos/{PROJECT}.git"
    adapter = MockAdapter(WORKER)
    daemon.adapters = {WORKER: adapter}
    with (
        patch.object(adapter, "stream_events", side_effect=edit),
        patch.object(daemon, "_send_heartbeat", AsyncMock()),
        patch.object(daemon, "_upload_artifacts_typed", AsyncMock(return_value=[])),
        patch.object(daemon, "_submit_report_with_spool", AsyncMock(side_effect=broker.submit_report)),
    ):
        return asyncio.run(daemon._process_claimed_task(item))


@POSIX_ONLY
def test_attempt_prepares_before_the_executor_and_verifies_with_the_project_tools(broker, tmp_path):
    broker.set_prepare_commands(PROJECT, [{"name": "venv", "cmd": f'python "{fake_venv_script(tmp_path)}"'}])
    run_id = run(broker)
    broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, verify_cmd="f59-tool --check")])
    daemon = daemon_for(broker, tmp_path)
    (item,) = claim(broker)
    seen = {}

    async def edit(handle):
        invocation = handle.invocation
        seen.update(python=invocation.project_python, env=invocation.project_env)
        target = invocation.worktree_path / "sample" / "t1" / "done.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("done\n", encoding="utf-8")
        yield ExecutionEvent(kind="finished", message="Finished")

    result = execute(broker, daemon, item, edit)
    report = result["report"]
    assert report["status"] == "SUCCESS", report["summary"]
    venv = tmp_path / "worker" / "cache" / PROJECT / "venv"
    assert seen["python"] == str(venv / "bin" / "python")
    assert seen["env"][UV_ENV] == str(venv)
    (check,) = report["verification_results"]
    assert "project-f59-tool --check" in check["output_tail"]


def test_failed_prepare_is_an_environment_failure_and_the_executor_never_starts(broker, tmp_path):
    broker.set_prepare_commands(PROJECT, [{**py("import sys; print('no lock'); sys.exit(3)"), "name": "sync"}])
    run_id = run(broker)
    broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, verify_cmd="f59-tool --check")])
    daemon = daemon_for(broker, tmp_path)
    (item,) = claim(broker)
    started = []

    async def edit(handle):
        started.append(handle)
        yield ExecutionEvent(kind="finished", message="Finished")

    result = execute(broker, daemon, item, edit)
    report = result["report"]
    assert not started
    assert report["status"] == "FAILED_ENVIRONMENT"
    assert report["summary"].startswith("Project prepare command 'sync' failed (exit 3): ")
    assert "no lock" in report["blockers"][0]
    assert result["broker_response"]["task_status"] == "QUEUED"  # An environment retry, not the task's retries.
    assert broker.storage.query_one("SELECT environment_retries FROM tasks WHERE task_id = 't1'") == {"environment_retries": 1}


def test_without_prepare_commands_nothing_changes(broker, tmp_path):
    run_id = run(broker)
    broker.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id, verify_cmd='python -c "print(1)"')])
    daemon = daemon_for(broker, tmp_path)
    (item,) = claim(broker)
    calls = []
    real = daemon.harness.run_checks

    async def spy(**kwargs):
        calls.append(kwargs)
        return await real(**kwargs)

    async def edit(handle):
        assert handle.invocation.project_env == {} and handle.invocation.project_python == ""
        yield ExecutionEvent(kind="finished", message="Finished")

    with patch.object(daemon.harness, "run_checks", side_effect=spy):
        report = execute(broker, daemon, item, edit)["report"]
    assert report["status"] == "SUCCESS", report["summary"]
    assert [(c.get("extra_env"), c.get("interpreter")) for c in calls] == [(None, None)]
    assert not (tmp_path / "worker" / "cache").exists()


def invocation_for(path: Path) -> ExecutionInvocation:
    return ExecutionInvocation(
        task_id="t1", attempt_no=2, lease_id="l1", worktree_path=path, prompt_file=path / "p.md",
        output_summary_path=path / "s.json", artifact_dir=path,
    )


def test_prepare_deferred_past_a_conflicted_merge_fails_like_a_check(tmp_path):
    """The executor resolved the conflict; if the commands still fail, that is the executor's to fix."""
    repo = init_repo(tmp_path / "wt")
    daemon = WorkerDaemon(WorkerConfig(node_id="node", broker_url="http://127.0.0.1:9", local_root=tmp_path / "worker"))
    failing = ProjectSetup(project_env(tmp_path / "worker", PROJECT), prepare_commands({"project_prepare_commands": [
        {**py("import sys; sys.exit(4)"), "name": "sync"},
    ]}))
    checks = [py("print('checked')")]
    with patch.object(daemon, "_send_heartbeat", AsyncMock()):
        outcome = asyncio.run(daemon._verify_task(invocation_for(repo), PROJECT, checks, project=failing))
        assert not outcome.all_required_passed
        assert [(r["name"], r["exit_code"]) for r in outcome.results] == [("prepare: sync", 4)]
        assert failing.pending

        passing = ProjectSetup(failing.env, prepare_commands({"project_prepare_commands": [py("print('ok')")]}))
        outcome = asyncio.run(daemon._verify_task(invocation_for(repo), PROJECT, checks, project=passing))
    assert outcome.all_required_passed and not passing.pending
    assert [r["name"] for r in outcome.results] == ["step"]


def test_merge_check_prepares_the_merge_result_first(tmp_path):
    repo = init_repo(tmp_path / "wt")
    daemon = WorkerDaemon(WorkerConfig(node_id="node", broker_url="http://127.0.0.1:9", local_root=tmp_path / "worker"))
    payload = {
        "project_id": PROJECT, "task_id": "t1", "attempt_no": 1,
        "commands": [{**py(f"import os, sys; sys.exit(0 if os.environ.get('{CACHE_ENV}') else 1)"), "name": "cache"}],
    }
    with (
        patch.object(daemon.workspace, "prepare_merge_check", AsyncMock(return_value=repo)),
        patch.object(daemon.workspace, "cleanup_worktree"),
    ):
        failed = asyncio.run(daemon._verify_merge({
            **payload, "project_prepare_commands": [{**py("import sys; sys.exit(2)"), "name": "sync"}],
        }))
        assert failed[0] is False and failed[1] == []
        assert failed[2]["environment_error"].startswith(
            "Project prepare failed on the merge result: Project prepare command 'sync' failed (exit 2)")
        passed = asyncio.run(daemon._verify_merge({**payload, "project_prepare_commands": [py("print('ok')")]}))
        assert passed[0] is True and passed[1][0]["name"] == "cache"
        plain = asyncio.run(daemon._verify_merge(payload))
    assert plain[0] is False  # Without prepare commands the cache variable is not set.
