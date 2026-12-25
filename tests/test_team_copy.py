"""Taking over another project's team instead of the automatic one (0.6.0)."""

from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from helpers import NO_GAPS, sample_project_cfg, sample_task
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_core.serve_routes._support import _publish_canvas_policies, project_card_entity

PLANNER, CODER, GONE = "local-claude-1", "local-codex-1", "old-laptop-agy"


def agent(agent_id: str, name: str, kind: str, role: str, **extra) -> dict:
    return {"id": agent_id, "kind": "agent", "agent_id": agent_id, "name": name, "role": role, "provider": {"type": kind},
            "connector": {"type": "local", "endpoint": f"pc://{agent_id}", "host_env_id": None}, "base_prompt": "", **extra}


def edge(source: str, target: str, permission: str, direction: str = "bidirectional") -> dict:
    return {"id": f"edge-{source}-{target}", "source": source, "target": target, "permission": permission,
            "direction": direction, "note": ""}


@pytest.fixture
def studio(tmp_path):
    """Project `shop` with a team of two agents, one that is gone and a test server; `blog` was opened just now."""
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "data", network_mode="local"), auto_seed_project=False)
    sched = app.state.scheduler
    for project_id in ("shop", "blog", "bare"):
        sched.register_project({**sample_project_cfg(project_id), "name": project_id.title()}, seed_repo=True)
    sched.register_worker({
        "schema_version": "1.0", "node_id": "pc", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": agent_id, "executor_type": kind, "adapter_mode": "cli_exec", "health": "READY",
            "permission_gaps": NO_GAPS,
            "health_detail": "", "capabilities": [], "max_concurrency": 1, "current_load": 0,
        } for agent_id, kind in ((PLANNER, "claude_code"), (CODER, "codex"))],
    })
    token = sched.create_brain(PLANNER, "Claude Code", ["shop"])

    def draw(state):
        state["inventory"]["agents"] += [
            agent(PLANNER, "Claude Code", "claude_code", "brain", brain_id=PLANNER, brain_ready=True),
            agent(CODER, "Codex", "codex", "worker"), agent(GONE, "Laptop AGY", "agy", "worker"),
        ]
        state["inventory"]["projects"].append(
            {**project_card_entity(sched.get_project("shop"), path="/srv/shop"), "task_language": "zh-CN"})
        state["inventory"]["envs"].append(
            {"id": "env-test", "kind": "env", "name": "Test server", "env_type": "ssh", "host": "me@10.0.0.10"})
        canvas = state["canvases"][0]
        canvas["cards"] = [
            {"entity_id": entity_id, "kind": kind, "x": x, "y": 100, "canvas_prompt_override": note}
            for entity_id, kind, x, note in (
                ("dir-shop", "project", 800, "Payments live in pay/"), (PLANNER, "agent", 80, ""),
                (CODER, "agent", 420, "You do the front end"), (GONE, "agent", 420, ""), ("env-test", "env", 800, ""),
            )
        ]
        canvas["edges"] = [
            edge(PLANNER, "dir-shop", "read-only"), edge(CODER, "dir-shop", "worktree-rw"), edge(GONE, "dir-shop", "worktree-rw"),
            edge(PLANNER, CODER, "delegate", "directed"), edge(PLANNER, GONE, "delegate", "directed"), edge(CODER, "env-test", "exec"),
        ]

    app.state.studio_store.mutate(draw)
    _publish_canvas_policies(app.state.studio_store.get_state(), sched)
    try:
        yield app, TestClient(app, client=("127.0.0.1", 50000)), token
    finally:
        app.state.storage.close()


def take_over(client, source: str, target: str = "blog", lang: str = "en"):
    return client.post(f"/api/live/projects/{target}/team/copy", json={"from_project_id": source}, headers={"X-BSwat-Lang": lang})


def canvas_of(state: dict, project_id: str) -> dict:
    return next(canvas for canvas in state["canvases"] if canvas["id"] == state["project_canvas"][project_id])


def test_a_new_project_works_in_the_language_studio_is_used_in(studio):
    """Without it nothing told a planner or an executor the language: reports for a Chinese user came in English."""
    app, client, _ = studio

    def language(project_id):
        return next(p for p in app.state.studio_store.get_state()["inventory"]["projects"] if p.get("project_id") == project_id).get("task_language")

    take_over(client, "shop", lang="en")
    assert language("blog") == "zh-CN"  # the other project's setting goes first
    app.state.studio_store.mutate(lambda state: [p.pop("task_language") for p in state["inventory"]["projects"] if "task_language" in p])
    assert take_over(client, "shop", target="bare", lang="zh").status_code == 200
    assert language("bare") == "zh-CN" and language("shop") is None
    assert app.state.scheduler.get_topology_policy("bare")["task_language"] == "zh-CN"


def test_the_copied_planner_can_give_work_to_the_copied_agents(studio):
    app, client, token = studio
    sched = app.state.scheduler
    auth = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/brain/projects/blog/snapshot", headers=auth).status_code in (403, 404)

    team = take_over(client, "shop").json()
    assert team["stage"] == "ready" and team["planner_id"] == PLANNER
    assert [m["agent_id"] for m in team["members"]] == [PLANNER, CODER]
    assert team["copied"] == {"from_project_id": "shop", "envs": ["Test server"], "missing": ["Laptop AGY"]}

    assert client.get("/api/v1/brain/projects/blog/snapshot", headers=auth).status_code == 200
    run_id = client.post("/api/v1/brain/runs", headers=auth, json={"project_id": "blog", "goal": "g", "autonomy": "full"}).json()["run_id"]
    sent = client.post(f"/api/v1/brain/runs/{run_id}/dag", headers=auth, json={"project_id": "blog", "tasks": [
        sample_task(project_id="blog", run_id=run_id, task_id="t-1", title="Do it", target_agent=CODER)]})
    assert sent.status_code == 200, sent.text
    (claim,) = sched.claim_tasks(node_id="pc", executor_ids=[CODER])
    assert claim["task_spec"]["task_id"] == "t-1"

    ours, theirs = (sched.get_topology_policy(project_id) for project_id in ("blog", "shop"))
    assert ours["brain_dispatch"] == {PLANNER: [CODER]}
    for agent_id in (PLANNER, CODER):  # what each may do, its environments included, is the same
        assert {k: v for k, v in ours["agent_access"][agent_id].items() if k != "can_delegate_to"} == {
            k: v for k, v in theirs["agent_access"][agent_id].items() if k != "can_delegate_to"}
        assert ours["agent_envs"][agent_id] == theirs["agent_envs"][agent_id]
    assert "You do the front end" in ours["agent_prompts"][CODER]


def test_the_other_project_stays_as_it_is_and_asking_again_adds_nothing(studio):
    app, client, _ = studio
    sched, store = app.state.scheduler, app.state.studio_store
    before, policy, config = store.get_state(), sched.get_topology_policy("shop"), copy.deepcopy(sched.get_project("shop")["config"])
    first = take_over(client, "shop").json()
    after = store.get_state()
    assert canvas_of(after, "shop") == canvas_of(before, "shop") and after["inventory"]["agents"] == before["inventory"]["agents"]
    assert sched.get_topology_policy("shop") == policy and sched.get_project("shop")["config"] == config
    ours = canvas_of(after, "blog")
    assert [card["entity_id"] for card in ours["cards"]] == ["dir-blog", PLANNER, CODER, "env-test"]
    assert ours["cards"][0]["canvas_prompt_override"] == ""  # a note about the other project's code
    assert len({item["id"] for item in ours["edges"]}) == len(ours["edges"]) == 4
    assert next(p for p in after["inventory"]["projects"] if p["id"] == "dir-blog")["task_language"] == "zh-CN"

    revision = store.get_revision()
    assert take_over(client, "shop").json() == first and store.get_revision() == revision
    app.state.scheduler.register_project(sample_project_cfg("third"), seed_repo=True)
    assert take_over(client, "blog", "third").status_code == 200  # a copy can be copied
    refused = take_over(client, "third")  # a project that has a team keeps it
    assert refused.status_code == 409 and "already has a team" in refused.json()["detail"]


def test_only_settings_about_how_the_team_works_are_copied(studio):
    app, client, _ = studio
    sched = app.state.scheduler
    checks = [{"name": "own", "cmd": "make own-check", "required": True}]
    sched.set_quota_policy("shop", "move")
    sched.set_run_duration_limit("shop", 7200)
    sched.set_default_task_timeout("shop", 1800)
    sched.set_protected_paths("shop", ["infra/**"])
    sched.set_cross_review("shop", ["pay/**"])
    for save in (sched.set_default_verification_commands, sched.set_prepare_commands, sched.set_land_verification_commands):
        save("shop", checks)
    sched.set_closing_check_node("shop", "pc")
    sched.set_scope_overlap_policy("blog", "reject")  # the other project's default replaces it
    before = copy.deepcopy(sched.get_project("blog")["config"])
    assert take_over(client, "shop").status_code == 200
    before["guardrails"].update(max_run_duration_sec=7200, default_task_timeout_sec=1800)
    del before["scope_overlap_policy"]
    assert sched.get_project("blog")["config"] == {**before, "quota_policy": "move"}


def test_a_project_without_a_team_is_refused_in_words(studio):
    app, client, _ = studio
    store = app.state.studio_store
    revision = store.get_revision()
    refused = take_over(client, "bare", lang="zh")
    assert refused.status_code == 409 and "「Bare」没有可以照搬的团队" in refused.json()["detail"]
    assert take_over(client, "blog").status_code == 400 and take_over(client, "nobody").status_code == 404
    assert store.get_revision() == revision and "blog" not in store.get_state()["project_canvas"]


def test_the_network_check_really_asks_and_changes_nothing(studio, monkeypatch):
    from ma_core.serve_routes import studio as routes
    from ma_network import tailscale_doctor

    ran: list[list[str]] = []

    def runner(cmd, **_):
        ran.append(cmd[1:])
        return 127, "", "not found"

    monkeypatch.setattr(tailscale_doctor, "_default_runner", runner)
    monkeypatch.setattr(routes, "tailscale_self_status", lambda: {"state": "not_installed", "detail": "", "restart_hint": ""})
    _, client, _ = studio
    seen = client.get("/api/network/health?allow_loopback_dev=false").json()
    assert (seen["network_mode"], seen["tailscale"]["state"]) == ("local", "not_installed")
    assert ran == [["status", "--json"]]
    assert "tailscale" not in client.get("/api/network/health").json()


def test_a_project_with_several_sources_takes_the_team_over_and_its_card_names_no_folder(studio, monkeypatch):
    app, client, _token = studio
    several = {"kind": "several", "sources": [{"folder": "api", "path": "/srv/api"}, {"folder": "web", "path": "/srv/web"}]}
    monkeypatch.setattr(app.state.scheduler, "project_source", lambda _id: several)
    assert take_over(client, "shop").status_code == 200
    card = next(p for p in app.state.studio_store.get_state()["inventory"]["projects"] if p["project_id"] == "blog")
    assert card["path"] == ""
