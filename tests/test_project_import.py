"""Project registration, source hosting and code import through Studio."""

from __future__ import annotations

import shlex
import subprocess

import httpx
import pytest
from types import SimpleNamespace

from helpers import sample_project_cfg, sample_studio_state, sample_task
from ma_broker.scheduler import StateConflictError
from ma_core.config import BrokerConfig
from ma_core.schemas import SchemaValidationError
from ma_core.serve import create_unified_app
from ma_core.serve_routes._support import _place_registered_projects
from ma_git.git_http_gateway import RefPolicyError, check_operator_ref_policy


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


async def place_shop(client, path, bindings=()):
    state = (await client.get("/api/state")).json()
    state["inventory"]["projects"] = [{
        "id": "dir-shop", "kind": "project", "name": "Shop", "project_id": "shop", "path": path,
    }]
    canvas = state["canvases"][0]
    canvas["cards"] = [{"entity_id": "dir-shop", "kind": "project"}]
    for index, binding in enumerate(bindings):
        env_id = f"env-{index}"
        state["inventory"]["envs"].append({
            "id": env_id, "kind": "env", "name": env_id, "worker_node_id": binding,
        })
        canvas["cards"].append({"entity_id": env_id, "kind": "env"})
        canvas["edges"].append({"source": "dir-shop", "target": env_id, "permission": "hosted-on"})
    assert (await client.put("/api/state", json=state)).status_code == 200


def record_node_source(sched, node_id="laptop", path="C:/Users/me/shop"):
    """As a finished import from a directory on another node leaves it (F60): the Broker's record of where the
    code came from."""
    with sched.storage.transaction() as conn:
        conn.execute(
            "INSERT INTO project_node_sources (project_id, node_id, path, is_git, \"commit\", imported_at)"
            " VALUES ('shop', ?, ?, 1, ?, '2026-12-14T00:00:00Z')", (node_id, path, "b" * 40),
        )
        conn.execute(
            "INSERT OR REPLACE INTO project_sources (project_id, kind, recorded_at)"
            " VALUES ('shop', 'node_dir', '2026-12-14T00:00:00Z')"
        )


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def server(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker")
    app = create_unified_app(config, auto_seed_project=False)
    source = tmp_path / "source"
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    git(source, "checkout", "-q", "-b", "trunk")
    (source / "app.py").write_text("print('hi')\n", encoding="utf-8")
    git(source, "add", "app.py")
    git(source, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "start")
    try:
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=transport, base_url="http://testserver",
        ) as client:
            yield app, client, source, git(source, "rev-parse", "HEAD")
    finally:
        app.state.storage.close()


@pytest.mark.anyio
async def test_path_import_starts_integration_at_the_users_code(server):
    app, client, source, head = server
    sched = app.state.scheduler
    created = await client.post("/api/live/projects", json={
        "project_id": "shop", "name": "Shop", "source": "path", "path": str(source), "branch": "trunk",
        "guardrails": {"max_total_attempts_per_run": 10, "max_retries_per_task": 1},
    })
    assert created.status_code == 200, created.text
    body = created.json()
    assert "import_error" not in body
    assert body["project"]["integration_commit"] == head
    project = sched.get_project("shop")
    assert project["config"]["guardrails"]["max_total_attempts_per_run"] == 10
    assert project["config"]["guardrails"]["max_retries_per_task"] == 1
    assert project["config"]["git"]["protected_branches"] == ["trunk"]
    assert project["config"]["workspace"] == {"kind": "git"}
    bare = app.state.scheduler.config.bare_repos_dir / "shop.git"
    integration = project["config"]["git"]["integration_branch"]
    assert git(bare, "rev-parse", f"refs/heads/{integration}") == head
    assert git(bare, "for-each-ref", "--format=%(refname)", "refs/heads/") == f"refs/heads/{integration}"
    assert git(bare, "symbolic-ref", "HEAD") == f"refs/heads/{integration}"
    (event,) = [e for e in sched.list_events_since(project_id="shop") if e["event_type"] == "project.imported"]
    assert event["payload"]["source"] == "path"
    # A second import is refused: later commits arrive by fast-forward.
    await place_shop(client, str(source), ["broker-local"])
    assert (await client.post("/api/live/projects/shop/import", json={"path": str(source), "branch": "trunk"})).status_code == 409
    assert (await client.post("/api/live/projects", json={"project_id": "shop", "source": "push"})).status_code == 409


@pytest.mark.parametrize("bindings", [None, ["remote-node"]])
@pytest.mark.anyio
async def test_push_import_waits_for_the_push_and_blocks_work_until_then(server, bindings):
    app, client, source, head = server
    sched = app.state.scheduler
    defaults = await client.get("/api/live/projects/defaults")
    assert defaults.status_code == 200, defaults.text
    created = await client.post("/api/live/projects", json={"project_id": "shop", "source": "push", "branch": "trunk"})
    assert created.status_code == 200, created.text
    limits = created.json()["project"]["config"]["guardrails"]
    assert defaults.json() == {"guardrails": {
        "max_total_attempts_per_run": limits["max_total_attempts_per_run"],
        "max_retries_per_task": limits["max_retries_per_task"],
    }}
    push = created.json()["push"]
    assert push["ref"] == "refs/heads/import/trunk"
    assert push["command"].endswith("HEAD:refs/heads/import/trunk")
    assert sched.get_project("shop")["integration_commit"] is None
    if bindings is not None:
        await place_shop(client, str(source), bindings)

    run_id = sched.create_or_update_run(project_id="shop", goal="g")["run_id"]
    with pytest.raises(StateConflictError, match="no code yet"):
        sched.submit_task_dag(project_id="shop", run_id=run_id, tasks=[sample_task(project_id="shop", run_id=run_id, task_id="t1", title="First task")])
    assert (await client.post("/api/live/runs", json={"title": "t", "project_id": "shop"})).status_code == 409
    assert (await client.post("/api/live/projects/shop/import", json={"branch": "trunk"})).status_code == 400  # not pushed

    bare = sched.config.bare_repos_dir / "shop.git"
    git(source, "push", "-q", str(bare), "trunk:refs/heads/import/trunk")
    imported = await client.post("/api/live/projects/shop/import", json={"branch": "trunk"})
    assert imported.status_code == 200, imported.text
    assert imported.json()["integration_commit"] == head
    assert git(bare, "for-each-ref", "refs/heads/import/trunk") == ""
    sched.submit_task_dag(project_id="shop", run_id=run_id, tasks=[sample_task(project_id="shop", run_id=run_id, task_id="t1", title="First task")])


@pytest.mark.anyio
async def test_failed_path_import_leaves_the_project_waiting(server):
    app, client, source, _ = server
    created = await client.post("/api/live/projects", json={
        "project_id": "shop", "source": "path", "path": str(source), "branch": "missing",
    })
    created = created.json()
    assert "Could not fetch branch 'missing'" in created["import_error"]
    assert created["project"]["integration_commit"] is None
    await place_shop(client, str(source), ["broker-local"])
    failed = await client.post("/api/live/projects/shop/import", json={"path": "relative/dir"})
    assert failed.status_code == 400
    assert "absolute directory" in failed.json()["detail"]


@pytest.mark.parametrize("binding", ["", "broker-local", None])
@pytest.mark.anyio
async def test_path_import_uses_builtin_host_on_the_bound_canvas(server, binding):
    """None: no env card at all, which means the Broker's own machine (B44)."""
    _, client, source, head = server
    assert (await client.post("/api/live/projects", json={"project_id": "shop", "source": "push", "branch": "trunk"})).status_code == 200
    await place_shop(client, str(source), [] if binding is None else [binding])
    state = (await client.get("/api/state")).json()
    state["canvases"].append({"id": "another-canvas", "name": "Another", "cards": [], "edges": []})
    state["active_canvas_id"] = "another-canvas"
    assert (await client.put("/api/state", json=state)).status_code == 200
    imported = await client.post("/api/live/projects/shop/import", json={"path": str(source), "branch": "trunk"})
    assert imported.status_code == 200, imported.text
    assert imported.json()["integration_commit"] == head
    assert (await client.get("/api/state")).json()["inventory"]["projects"][0]["path"] == str(source)


@pytest.mark.anyio
async def test_path_import_accepts_the_builtin_workers_real_node_id(server):
    """An env bound to the built-in Worker by its node id (as Studio records it) is local, not another node."""
    app, client, source, head = server
    app.state.embedded_worker = SimpleNamespace(config=SimpleNamespace(node_id="dev-laptop"))
    assert (await client.post("/api/live/projects", json={"project_id": "shop", "source": "push", "branch": "trunk"})).status_code == 200
    await place_shop(client, str(source), ["dev-laptop"])
    imported = await client.post("/api/live/projects/shop/import", json={"path": str(source), "branch": "trunk"})
    assert imported.status_code == 200, imported.text
    assert imported.json()["integration_commit"] == head


@pytest.mark.parametrize("binding", ["broker-local", "dev-laptop"])
@pytest.mark.anyio
async def test_integration_sync_fetches_hosted_branch_and_refuses_divergence(server, binding):
    app, client, source, head = server
    app.state.embedded_worker = SimpleNamespace(config=SimpleNamespace(node_id="dev-laptop"))
    created = await client.post("/api/live/projects", json={
        "project_id": "shop", "source": "path", "path": str(source), "branch": "trunk",
    })
    assert created.json()["project"]["integration_commit"] == head
    await place_shop(client, str(source), [binding])
    git(source, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "--allow-empty", "-m", "upstream")
    upstream = git(source, "rev-parse", "HEAD")
    url = "/api/live/projects/shop/integration/sync"

    token = app.state.scheduler.create_brain("shop-brain", "Shop Brain", ["shop"])
    denied = await client.post(url, json={"branch": "trunk"}, headers={"Authorization": f"Bearer {token}"})
    assert denied.status_code == 401

    synced = await client.post(url, json={"branch": "trunk"})
    assert synced.status_code == 200, synced.text
    assert synced.json() == {"project_id": "shop", "old_commit": head, "integration_commit": upstream}
    assert (await client.post(url, json={"branch": "trunk"})).status_code == 200
    bare = app.state.scheduler.config.bare_repos_dir / "shop.git"
    assert git(bare, "rev-parse", "refs/heads/ops/main-sync") == upstream
    assert (await client.post(url, json={"branch": "missing"})).status_code == 400

    git(source, "checkout", "-b", "divergent", head)
    git(source, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "--allow-empty", "-m", "divergent")
    refused = await client.post(url, json={"branch": "divergent"})
    assert refused.status_code == 409
    assert "not a fast-forward" in refused.json()["detail"]
    project = app.state.scheduler.get_project("shop")
    assert project["integration_commit"] == upstream
    assert git(bare, "rev-parse", f"refs/heads/{project['config']['git']['integration_branch']}") == upstream
    assert git(bare, "for-each-ref", "refs/heads/trunk") == ""
    events = app.state.scheduler.list_events_since(project_id="shop")
    assert [event["payload"] for event in events if event["event_type"] == "integration.synced"] == [
        {"old_commit": head, "new_commit": upstream},
    ]


@pytest.mark.anyio
async def test_integration_lag_says_how_far_main_is_ahead_and_whether_sync_can_catch_up(server):
    """B88: checked before starting work against the project's main (first protected) branch, here the imported
    `trunk`; read-only, and it offers a sync only where the sync succeeds."""
    app, client, source, head = server
    await client.post("/api/live/projects", json={
        "project_id": "shop", "source": "path", "path": str(source), "branch": "trunk",
    })
    await place_shop(client, str(source), ["broker-local"])
    url = "/api/live/projects/shop/integration/lag"
    assert (await client.get(url)).json() == {
        "available": True, "branch": "trunk", "integration_commit": head, "branch_commit": head, "behind": 0,
        "ahead": 0, "fast_forward": False,
    }
    for message in ("one", "two"):
        git(source, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", message)
    ahead = (await client.get(url)).json()
    assert (ahead["behind"], ahead["fast_forward"], ahead["branch_commit"]) == (2, True, git(source, "rev-parse", "HEAD"))
    bare = app.state.scheduler.config.bare_repos_dir / "shop.git"
    assert git(bare, "for-each-ref", "refs/ma-sync") == ""
    assert app.state.scheduler.get_project("shop")["integration_commit"] == head
    assert (await client.post("/api/live/projects/shop/integration/sync", json={"branch": "trunk"})).status_code == 200

    git(source, "reset", "-q", "--hard", head)
    git(source, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", "diverged")
    diverged = (await client.get(url)).json()
    assert (diverged["behind"], diverged["fast_forward"]) == (1, False)
    await place_shop(client, str(source), ["remote-node"])  # an edge to an env card changes nothing
    assert (await client.get(url)).json()["available"] is True
    record_node_source(app.state.scheduler)
    remote = (await client.get(url)).json()
    assert remote["available"] is False and remote["branch"] == "trunk"


@pytest.mark.anyio
async def test_integration_sync_gives_remote_hosts_the_manual_steps(server):
    app, client, source, _ = server
    created = await client.post("/api/live/projects", json={"project_id": "shop", "source": "push"})
    assert created.status_code == 200
    await place_shop(client, str(source))
    record_node_source(app.state.scheduler)
    refused = await client.post("/api/live/projects/shop/integration/sync", json={"branch": "trunk"})
    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert "trunk:refs/heads/ops/main-sync" in detail
    assert "POST /api/live/projects/shop/integration/fast-forward" in detail
    assert '"commit"' in detail


@pytest.mark.anyio
async def test_path_import_needs_no_card_and_records_its_source(server):
    """B135: the Broker records where the code came from; a Studio card plays no part in a path import."""
    app, client, source, head = server
    assert (await client.post("/api/live/projects", json={"project_id": "shop", "source": "push"})).status_code == 200
    imported = await client.post("/api/live/projects/shop/import", json={"path": str(source), "branch": "trunk"})
    assert imported.status_code == 200, imported.text
    assert app.state.scheduler.get_project("shop")["integration_commit"] == head
    assert app.state.scheduler.project_source("shop") == {
        "kind": "local_dir", "path": str(source.resolve()), "is_git": True, "commit": head,
    }


@pytest.mark.parametrize("bindings", [[], ["remote-node"], ["broker-local", "remote-node"]])
@pytest.mark.anyio
async def test_an_edge_between_a_project_and_an_env_means_nothing(server, bindings):
    """A canvas saved by an older version may hold hosted-on edges from a project to env cards: it saves, loads and
    compiles as if they were not there, and only the Broker's node-source record says the code is on another node."""
    _, client, source, head = server
    assert (await client.post("/api/live/projects", json={"project_id": "shop", "source": "push"})).status_code == 200
    await place_shop(client, str(source), bindings)
    stored = (await client.get("/api/state")).json()["canvases"][0]["edges"]
    assert [edge["permission"] for edge in stored] == ["hosted-on"] * len(bindings)  # kept as saved, not migrated
    compiled = await client.get("/api/policy/compile")
    assert compiled.status_code == 200
    assert compiled.json()["warnings"] == []
    published = await client.post("/api/policy/publish")
    assert published.status_code == 200
    assert published.json()["policy"]["warnings"] == []
    imported = await client.post("/api/live/projects/shop/import", json={"path": str(source), "branch": "trunk"})
    assert imported.status_code == 200, imported.text
    assert imported.json()["integration_commit"] == head


@pytest.mark.anyio
async def test_registration_defaults_to_git_workspace(server):
    app, _, _, _ = server
    cfg = sample_project_cfg("shop")
    sched = app.state.scheduler
    assert sched.register_project(cfg, seed_repo=False)["config"]["workspace"] == {"kind": "git"}
    with pytest.raises(SchemaValidationError, match="git"):
        sched.register_project({**cfg, "workspace": {"kind": "unknown"}}, seed_repo=False)


@pytest.mark.anyio
async def test_runs_need_a_registered_project(server):
    _, client, _, _ = server
    response = await client.post("/api/live/runs", json={"title": "t", "project_id": "nowhere"})
    assert response.status_code == 409
    assert "not registered" in response.json()["detail"]


@pytest.mark.anyio
async def test_live_project_selection_and_publication_across_canvases(server):

    app, client, source, head = server
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("first"))
    sched.register_project(sample_project_cfg("shop"), seed_repo=False)
    state = (await client.get("/api/state")).json()
    sample = sample_studio_state()["inventory"]
    agent, env = sample["agents"][0], {**sample["envs"][0], "worker_node_id": "broker-local"}
    directory = sample["projects"][0]
    state["inventory"] = {
        "agents": [agent],
        "envs": [env],
        "projects": [
            {**directory, "id": "dir-first", "project_id": "first"},
            {**directory, "id": "dir-shop", "project_id": "shop", "path": str(source)},
        ],
    }
    canvas = state["canvases"][0]
    canvas["cards"] = [
        {"entity_id": "dir-first", "kind": "project"},
        {"entity_id": "dir-shop", "kind": "project"},
        {"entity_id": agent["id"], "kind": "agent"},
        {"entity_id": env["id"], "kind": "env"},
    ]
    canvas["edges"] = [
        {"source": "dir-shop", "target": env["id"], "permission": "hosted-on"},
        {"source": agent["id"], "target": "dir-shop", "permission": "worktree-rw"},
    ]
    # F61: the first canvas governs both projects; the second one's edges give nothing.
    state["canvases"].append({
        **canvas, "id": "second-canvas",
        "edges": [{"source": agent["id"], "target": "dir-shop", "permission": "read-only"}],
    })
    saved = await client.put("/api/state", json=state)
    assert saved.status_code == 200
    assert [(c["id"], c["name"]) for c in saved.json()["canvases"]] == [
        (c["id"], c["name"]) for c in state["canvases"]
    ]
    imported = await client.post("/api/live/projects/shop/import", json={"path": str(source), "branch": "trunk"})
    assert imported.status_code == 200, imported.text
    assert sched.get_project("shop")["integration_commit"] == head

    governing = sched.get_topology_policy("shop")
    assert governing["agent_access"][agent["id"]]["directory_permission"] == "worktree-rw"
    scope = {"canvas_id": canvas["id"], "project_id": "shop"}
    published = await client.post("/api/policy/publish", json=scope)
    assert published.status_code == 200, published.text
    assert published.json()["policy"] == governing
    ambiguous = await client.post("/api/live/runs", json={"canvas_id": canvas["id"], "title": "Ambiguous"})
    assert ambiguous.status_code == 400
    off_canvas = await client.post("/api/live/runs", json={**scope, "canvas_id": "second-canvas", "title": "Shop run"})
    assert (off_canvas.status_code, "does not govern project 'shop'" in off_canvas.text) == (409, True)
    run = await client.post("/api/live/runs", json={**scope, "title": "Shop run"})
    assert run.status_code == 200, run.text
    assert run.json()["project_id"] == "shop"
    assert sched.get_topology_policy("shop") == governing

    default_view = (await client.get("/api/live/snapshot", params={"canvas_id": canvas["id"]})).json()
    selected_view = (await client.get("/api/live/snapshot", params=scope)).json()
    assert default_view["project_id"] == "first"
    assert default_view["snapshot"]["runs"] == []
    assert selected_view["project_id"] == "shop"
    assert len(selected_view["snapshot"]["runs"]) == 1


def test_operator_pushes_only_stage_code():
    check_operator_ref_policy(["refs/heads/import/main", "refs/heads/ops/main-sync"])
    for ref in ("refs/heads/main", "refs/heads/integration", "refs/heads/agent/p/t/w-a1", "refs/tags/v1"):
        with pytest.raises(RefPolicyError):
            check_operator_ref_policy([ref])


@pytest.mark.anyio
async def test_registered_projects_appear_on_a_blank_canvas(server):
    app, client, source, _ = server
    await client.post("/api/live/projects", json={"project_id": "shop", "source": "path", "path": str(source), "branch": "trunk"})
    store = app.state.studio_store
    _place_registered_projects(store, app.state.scheduler)
    _place_registered_projects(store, app.state.scheduler)  # idempotent
    state = store.get_state()
    (directory,) = state["inventory"]["projects"]
    assert (directory["id"], directory["project_id"]) == ("dir-shop", "shop")
    assert directory["path"] == ""
    canvas = state["canvases"][0]
    assert [n["entity_id"] for n in canvas["cards"] if n["kind"] == "project"] == ["dir-shop"]


@pytest.mark.parametrize("path", ["", "C:/ma/repos/project-shop"])
@pytest.mark.anyio
async def test_startup_preserves_a_project_card_path_when_broker_repos_exist(server, path):
    app, client, _, _ = server
    assert (await client.post("/api/live/projects", json={"project_id": "shop", "source": "push"})).status_code == 200
    await place_shop(client, path)
    cfg = app.state.scheduler.config
    assert (cfg.bare_repos_dir / "shop.git").is_dir()
    (cfg.remote_clones_dir / "shop").mkdir(parents=True)
    restarted = create_unified_app(cfg, auto_seed_project=False)
    try:
        assert restarted.state.studio_store.get_state()["inventory"]["projects"][0]["path"] == path
    finally:
        restarted.state.storage.close()


@pytest.mark.anyio
async def test_open_directory_does_not_substitute_the_broker_clone(server):
    app, client, source, _ = server
    missing = source.parent / "missing"
    await place_shop(client, str(missing), ["broker-local"])
    (app.state.scheduler.config.remote_clones_dir / "shop").mkdir(parents=True)
    opened = await client.post("/api/directories/dir-shop/open-explorer", json={"dry_run": True})
    assert opened.status_code == 200
    assert opened.json()["exists"] is False
    assert opened.json()["resolved_path"] == str(missing)
    assert (await client.get("/api/state")).json()["inventory"]["projects"][0]["path"] == str(missing)


def test_push_import_through_the_git_gateway(tmp_path):
    """The operator token pushes to import/* over Smart HTTP, but cannot write project branches (F1)."""
    import os
    import socket
    import threading
    import time

    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = BrokerConfig(data_dir=tmp_path / "broker", port=port)
    app = create_unified_app(config, auto_seed_project=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    source = tmp_path / "source"
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    git(source, "checkout", "-q", "-b", "trunk")
    git(source, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", "start")
    head = git(source, "rev-parse", "HEAD")
    env = {**os.environ, "NO_PROXY": "127.0.0.1", "GIT_TERMINAL_PROMPT": "0"}

    def push(refspec: str, token: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(source), "-c", "http.proxy=", "-c", "credential.helper=",
             "-c", f"http.extraHeader=Authorization: Bearer {token}", "push", f"{base}/git/shop.git", refspec],
            capture_output=True, text=True, env=env, timeout=60,
        )

    try:
        with httpx.Client(base_url=base, trust_env=False, timeout=30) as client:
            for _ in range(100):
                try:
                    client.get("/api/health")
                    break
                except httpx.TransportError:
                    time.sleep(0.05)
            # The checkout is on `trunk` and has no `main`: the command Studio shows pushes the checked-out commit (F60 ⑦).
            created = client.post("/api/live/projects", json={"project_id": "shop", "source": "push", "branch": "main"})
            assert created.status_code == 200, created.text
            token = app.state.operator_token
            command = created.json()["push"]["command"]
            assert f"Bearer {token}" in command  # local mode: ready to paste

            assert push("trunk:refs/heads/main", token).returncode != 0
            assert push("trunk:refs/heads/integration", token).returncode != 0
            assert push("trunk:refs/heads/import/main", "wrong-token").returncode != 0
            ok = subprocess.run(shlex.split(command), cwd=source, capture_output=True, text=True, env=env, timeout=60)
            assert ok.returncode == 0, ok.stderr

            bare = config.bare_repos_dir / "shop.git"
            refs = git(bare, "for-each-ref", "--format=%(refname)")
            assert "refs/heads/main" not in refs.split()
            imported = client.post("/api/live/projects/shop/import", json={"branch": "main"})
            assert imported.status_code == 200, imported.text
            assert imported.json()["integration_commit"] == head
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        app.state.storage.close()


@pytest.mark.anyio
async def test_a_project_from_a_node_directory_starts_its_push_and_host_only_actions_refuse_it(server):
    """F60: creating from a node queues the push of the previewed commit; once adopted, actions that work on a
    directory on the Broker's own machine refuse the project, even when the same path exists there."""
    app, client, source, head = server
    sched = app.state.scheduler
    token = sched.create_pairing_token(label="laptop")["pairing_token"]
    sched.pair_worker_node(pairing_token=token, node_id="laptop")
    sched.register_worker({
        "schema_version": "1.0", "node_id": "laptop", "host_os": "linux", "reported_at": "2026-12-14T00:00:00Z",
        "executors": [],
    })
    unknown = await client.post("/api/live/projects", json={
        "project_id": "other", "source": "node", "node_id": "desk", "path": "/p", "commit": head,
    })
    assert unknown.status_code == 404 and sched.get_project("other") is None

    created = await client.post("/api/live/projects", json={
        "project_id": "shop", "source": "node", "node_id": "laptop", "path": str(source), "commit": head,
        "branch": "trunk",
    })
    assert created.status_code == 200, created.text
    operation = created.json()["import_operation"]
    assert operation["kind"] == "import_push" and "import_error" not in created.json()
    git(source, "push", "-q", str(sched.config.bare_repos_dir / "shop.git"), "+HEAD:refs/heads/import/trunk")
    (claimed,) = sched.get_worker_runtime_config("laptop")["pending_diagnostics"]
    assert claimed["diag_id"] == operation["diag_id"]
    sched.record_diagnostic_result(
        diag_id=claimed["diag_id"], result={"status": "PASSED", "pushed": {"source": "git"}}, reporting_node_id="laptop",
    )
    assert sched.get_project("shop")["integration_commit"] == head
    listed = next(p for p in (await client.get("/api/live/status")).json()["projects"] if p["project_id"] == "shop")
    assert listed["node_source"] == {"node_id": "laptop", "path": str(source), "is_git": 1}

    await place_shop(client, str(source))  # no env card: it would read as the Broker's own machine
    exported = await client.post("/api/live/projects/shop/integration/export")
    assert exported.status_code == 400 and "imported from" in exported.json()["detail"]
    assert git(source, "branch", "--list", "agent/integration") == ""
    taken_back = await client.post("/api/live/projects/shop/integration/export-to-node")  # what it has instead
    assert taken_back.status_code == 200 and taken_back.json()["kind"] == "export_to_node", taken_back.text
    unknown = await client.post("/api/live/projects/no-such/integration/export-to-node")
    assert unknown.status_code == 404
    synced = await client.post("/api/live/projects/shop/integration/sync-from-node")  # a git repository: allowed
    assert synced.status_code == 200 and synced.json()["kind"] == "sync_from_node", synced.text
