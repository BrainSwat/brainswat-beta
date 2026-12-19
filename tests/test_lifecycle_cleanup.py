"""F8 lifecycle fixes: revoked topology policies (F06) and worktree reclamation (F09)."""

from __future__ import annotations

import copy
import os
import subprocess
import time
from pathlib import Path

import pytest
from helpers import sample_project_cfg, sample_studio_state, sample_task

from ma_broker.scheduler import BrokerScheduler, PolicyViolationError
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig
from ma_core.serve_routes._support import _publish_canvas_policies
from ma_git.worktree_manager import WorktreeManager
from ma_worker.daemon import WorkerDaemon
from ma_studio.policy_compiler import compile_project_policies, compile_topology_policy  # noqa: E402

PID = "life"


@pytest.fixture
def sched(tmp_path):
    cfg = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(cfg.db_path)
    scheduler = BrokerScheduler(storage, cfg)
    scheduler.register_project(sample_project_cfg(PID))
    try:
        yield scheduler
    finally:
        storage.close()


def canvas_state(*agents: str) -> dict:
    """One canvas binding PID, with each agent given worktree-rw on its directory."""
    sample = sample_studio_state()["inventory"]
    agent_template, dir_template = sample["agents"][0], sample["projects"][0]
    return {
        "active_canvas_id": "c1",
        "inventory": {
            "agents": [{**copy.deepcopy(agent_template), "id": a, "name": a} for a in agents],
            "projects": [{**copy.deepcopy(dir_template), "id": "dir-life", "project_id": PID}],
            "envs": [],
        },
        "canvases": [{
            "id": "c1",
            "name": "c1",
            "cards": [{"entity_id": "dir-life", "kind": "project", "x": 0, "y": 0}]
            + [{"entity_id": a, "kind": "agent", "x": 0, "y": 0} for a in agents],
            "edges": [
                {"id": f"e-{a}", "source": a, "target": "dir-life", "direction": "bidirectional", "permission": "worktree-rw"}
                for a in agents
            ],
        }],
    }


def dispatch(sched: BrokerScheduler, task_id: str, target: str) -> None:
    run_id = sched.create_or_update_run(project_id=PID, goal="g")["run_id"]
    sched.submit_task_dag(
        project_id=PID, run_id=run_id,
        tasks=[sample_task(project_id=PID, run_id=run_id, task_id=task_id, title=f"Task {task_id}", target_agent=target)],
    )


def test_shared_canvas_publishes_independent_project_policies(sched):
    state = canvas_state("planner", "exec-a", "exec-b")
    state["inventory"]["agents"][0].update(role="brain", brain_id="planner")
    canvas = state["canvases"][0]
    env = sample_studio_state()["inventory"]["envs"][0]
    state["inventory"]["envs"].append(env)
    canvas["cards"].append({"entity_id": env["id"], "kind": "env"})
    canvas["edges"].extend([
        {"source": "planner", "target": "exec-a", "permission": "delegate", "direction": "directed"},
        {"source": "exec-a", "target": env["id"], "permission": "exec"},
    ])
    _publish_canvas_policies(state, sched)
    first = sched.get_topology_policy(PID)
    canvas_identity = canvas["id"], canvas["name"]

    sched.register_project(sample_project_cfg("second"))
    directory = state["inventory"]["projects"][0]
    state["inventory"]["projects"].append({**directory, "id": "dir-second", "project_id": "second"})
    canvas["cards"].append({"entity_id": "dir-second", "kind": "project", "x": 0, "y": 0})
    canvas["edges"].append({"source": "exec-a", "target": "dir-second", "permission": "read-only"})
    hints = {pid: str(sched.config.bare_repos_dir / f"{pid}.git") for pid in (PID, "second")}
    policies = compile_project_policies(state, canvas["id"], brain_repo_hint=hints)
    assert policies[PID] == compile_topology_policy(state, canvas["id"], brain_repo_hint=hints) == first
    assert hints[PID] in first["agent_prompts"]["planner"]
    assert hints["second"] not in first["agent_prompts"]["planner"]
    _publish_canvas_policies(state, sched)
    assert (canvas["id"], canvas["name"]) == canvas_identity
    assert sched.get_topology_policy(PID) == first
    second = sched.get_topology_policy("second")
    assert second["agent_access"]["exec-a"]["directory_permission"] == "read-only"
    assert second["agent_access"]["exec-b"]["directory_permission"] == "none"
    for policy in (first, second):
        assert policy["agent_access"]["exec-a"]["allowed_dispatchers"] == ["exec-a", "planner"]
        assert policy["agent_access"]["exec-a"]["authorized_env_ids"] == [env["id"]]
        assert policy["agent_access"]["exec-a"]["env_permission"] == "exec"
        assert policy["agent_access"]["planner"]["can_delegate_to"] == ["exec-a"]
        assert policy["brain_dispatch"] == {"planner": ["exec-a"]}


def test_only_the_governing_canvas_gives_a_project_its_permissions(sched):
    """F61: a project on two canvases with different teams takes nothing from the canvas that does not govern it."""
    state = canvas_state("planner", "exec-a", "exec-b")
    state["inventory"]["agents"][0].update(role="brain", brain_id="planner")
    first = state["canvases"][0]
    first["cards"] = [card for card in first["cards"] if card["entity_id"] != "exec-b"]
    first["edges"] = [edge for edge in first["edges"] if edge["source"] != "exec-b"] + [
        {"source": "planner", "target": "exec-a", "permission": "delegate", "direction": "directed"},
        {"source": "exec-a", "target": "dir-life", "permission": "read-only"},
    ]
    second = {"id": "c2", "name": "c2", "cards": [
        {"entity_id": entity, "kind": "project" if entity == "dir-life" else "agent"}
        for entity in ("dir-life", "planner", "exec-a", "exec-b")
    ], "edges": [
        {"source": "planner", "target": "exec-b", "permission": "delegate", "direction": "directed"},
        {"source": "exec-a", "target": "dir-life", "permission": "worktree-rw"},
        {"source": "exec-b", "target": "dir-life", "permission": "worktree-rw"},
    ]}
    first["edges"] = [edge for edge in first["edges"] if edge.get("id") != "e-exec-a"]
    state["canvases"].append(second)
    _publish_canvas_policies(state, sched)
    policy = sched.get_topology_policy(PID)
    assert policy["canvas_id"] == "c1"
    assert policy["agent_access"]["exec-a"]["directory_permission"] == "read-only"  # c2 says worktree-rw
    assert policy["brain_dispatch"] == {"planner": ["exec-a"]}
    assert policy["agent_access"]["exec-b"]["other_canvas"] is True
    with pytest.raises(PolicyViolationError, match="does not govern"):
        dispatch(sched, "t1", "exec-b")

    # The operator's choice is recorded in the state; then the other canvas alone counts.
    _publish_canvas_policies({**state, "project_canvas": {PID: "c2"}}, sched)
    policy = sched.get_topology_policy(PID)
    assert policy["canvas_id"] == "c2" and policy["brain_dispatch"] == {"planner": ["exec-b"]}
    assert policy["agent_access"]["exec-a"]["directory_permission"] == "worktree-rw"
    dispatch(sched, "t2", "exec-b")

    # The governing canvas loses the project: with one canvas left it takes over, with several nothing is granted.
    second["cards"] = [card for card in second["cards"] if card["entity_id"] != "dir-life"]
    _publish_canvas_policies({**state, "project_canvas": {PID: "c2"}}, sched)
    assert sched.get_topology_policy(PID)["canvas_id"] == "c1"
    state["canvases"].append({**first, "id": "c3"})
    _publish_canvas_policies({**state, "project_canvas": {PID: "c2"}}, sched)
    assert sched.get_topology_policy(PID)["revoked"] is True
    with pytest.raises(PolicyViolationError, match="no governing canvas"):
        dispatch(sched, "t3", "exec-a")


def test_removed_agent_loses_access(sched):
    _publish_canvas_policies(canvas_state("exec-a", "exec-b"), sched)
    dispatch(sched, "t1", "exec-b")
    _publish_canvas_policies(canvas_state("exec-a"), sched)
    assert sched.get_topology_policy(PID)["agent_access"]["exec-b"]["revoked"] is True
    with pytest.raises(PolicyViolationError, match="removed from the canvas"):
        dispatch(sched, "t2", "exec-b")
    dispatch(sched, "t3", "exec-a")
    # Placing it again restores its grant.
    _publish_canvas_policies(canvas_state("exec-a", "exec-b"), sched)
    dispatch(sched, "t4", "exec-b")


def test_project_without_a_canvas_is_revoked(sched):
    _publish_canvas_policies(canvas_state("exec-a"), sched)
    _publish_canvas_policies({"active_canvas_id": None, "inventory": {}, "canvases": []}, sched)
    policy = sched.get_topology_policy(PID)
    assert policy["revoked"] is True
    with pytest.raises(PolicyViolationError, match="permissions were revoked"):
        dispatch(sched, "t1", "exec-a")
    _publish_canvas_policies(canvas_state("exec-a"), sched)
    assert not sched.get_topology_policy(PID).get("revoked")
    dispatch(sched, "t2", "exec-a")


def test_a_canvas_that_fails_to_compile_revokes_nothing(sched):
    _publish_canvas_policies(canvas_state("exec-a"), sched)
    broken = canvas_state("exec-a")
    del broken["inventory"]["projects"][0]["path"]  # the compiler needs it
    _publish_canvas_policies(broken, sched)
    assert not sched.get_topology_policy(PID).get("revoked")
    dispatch(sched, "t1", "exec-a")


def test_never_placed_targets_keep_the_previous_behaviour(sched):
    _publish_canvas_policies(canvas_state("exec-a"), sched)
    dispatch(sched, "t1", "hot-added-exec")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def manager(tmp_path):
    mgr = WorktreeManager(tmp_path / "repos", tmp_path / "wt")
    base = mgr.repos_dir / "proj"
    base.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(base)], check=True)
    git(base, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", "start")
    mgr.worktrees_dir.mkdir(parents=True, exist_ok=True)
    return mgr


def add_worktree(mgr: WorktreeManager, task_id: str, attempt: int, *, age_sec: float = 0) -> Path:
    path = mgr.short_worktree_path("proj", task_id, attempt)
    git(mgr.repos_dir / "proj", "worktree", "add", "-q", "--detach", str(path))
    if age_sec:
        old = time.time() - age_sec
        os.utime(path, (old, old))
    return path


def test_earlier_attempts_are_removed(manager):
    first, second, third = (add_worktree(manager, "t1", n) for n in (1, 2, 3))
    other = add_worktree(manager, "t2", 1)
    assert manager.cleanup_task_worktrees("proj", "t1", below_attempt=3, keep=[second]) == 1
    assert not first.exists()
    assert second.exists() and third.exists() and other.exists()  # `second` is still running here


def test_stale_sweep_keeps_live_and_recent_worktrees(manager):
    stale = add_worktree(manager, "t1", 1, age_sec=7200)
    live = add_worktree(manager, "t2", 1, age_sec=7200)
    recent = add_worktree(manager, "t3", 1)
    removed = manager.prune_stale_worktrees(max_age_sec=3600, keep=[live])
    assert removed == [str(stale)]
    assert not stale.exists() and live.exists() and recent.exists()
    # deregistered, not just deleted (match the worktree directory name: the temp path is random and may contain "t1")
    assert stale.name not in git(manager.repos_dir / "proj", "worktree", "list")


def test_worker_sweeps_on_an_interval(tmp_path, monkeypatch):
    monkeypatch.setenv("MA_WORKTREE_RETENTION_HOURS", "1")
    daemon = WorkerDaemon(WorkerConfig(node_id="n1", local_root=tmp_path / "w", allow_loopback_dev=True))
    daemon.worktree_mgr.worktrees_dir.mkdir(parents=True, exist_ok=True)
    stale = daemon.worktree_mgr.worktrees_dir / "orphan"
    live = daemon.worktree_mgr.worktrees_dir / "running"
    for path in (stale, live):
        path.mkdir()
        os.utime(path, (time.time() - 7200, time.time() - 7200))
    daemon._live_worktrees["lease-1"] = live
    assert daemon._sweep_stale_worktrees(now=time.time()) == [str(stale)]
    assert live.exists()
    stale.mkdir()
    os.utime(stale, (time.time() - 7200, time.time() - 7200))
    assert daemon._sweep_stale_worktrees(now=time.time()) == []  # not again within the interval
