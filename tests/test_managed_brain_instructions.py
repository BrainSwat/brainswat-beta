"""Managed Brain instructions through the Studio and Worker claim APIs."""

import json
import tempfile
from pathlib import Path

import httpx
import pytest

from helpers import sample_project_cfg
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_core.serve_routes._support import brain_projects_from_canvases
from ma_studio.compiler import compile_agent_prompt
from ma_studio.sync_engine import compile_brain_file


BRAIN = "planner-a"
AGENT = "claude-agent"
NODE = "brain-node"
MANAGE = f"/api/live/brains/{BRAIN}/managed"
CLAIM = f"/api/v1/worker/config/{NODE}"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def tmp_path():
    # Match tests/test_token_efficiency.py and tests/studio/test_studio.py by avoiding pytest's shared
    # per-user basetemp directory, which fails with WinError 5 when Windows ACLs restrict pytest-of-<user>.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        yield Path(tmp)


@pytest.fixture
async def studio(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    store = app.state.studio_store
    state = store.get_state()
    state["inventory"]["agents"].append({
        "id": AGENT, "kind": "agent", "name": "Claude Agent", "role": "brain",
        "provider": {"type": "claude_code"}, "connector": {"type": "local"},
        "brain_dir": str(tmp_path / "studio-brain"),
    })
    state["inventory"]["projects"].append({
        "id": "dir-demo", "kind": "project", "name": "Demo", "project_id": "demo", "path": str(tmp_path),
    })
    canvas = state["canvases"][0]
    canvas["cards"].extend([{"kind": "agent", "entity_id": AGENT}, {"kind": "project", "entity_id": "dir-demo"}])
    canvas["edges"].append({"source": AGENT, "target": "dir-demo", "permission": "read-only"})
    store.replace_state(state)
    pairing = sched.create_pairing_token()
    credentials = sched.pair_worker_node(pairing_token=pairing["pairing_token"], node_id=NODE)
    worker_headers = {"Authorization": f"Bearer {credentials['worker_token']}", "X-MA-Worker-Node": NODE}
    sched.register_worker({
        "schema_version": "1.0", "node_id": NODE, "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": AGENT, "executor_type": "claude_code", "adapter_mode": "cli_exec",
            "health": "READY", "health_detail": "", "capabilities": ["static_review"],
            "max_concurrency": 1, "current_load": 0,
        }],
    })
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            headers={"Authorization": f"Bearer {app.state.operator_token}"},
        ) as client:
            activated = await client.post(f"/api/live/brains/{BRAIN}/activate", json={
                "node_id": NODE, "agent_id": AGENT, "cli_type": "claude",
                "project_dir": str(tmp_path / "activation-dir"), "project_ids": ["demo"],
            })
            assert activated.status_code == 200, activated.text
            sched.record_diagnostic_result(diag_id=activated.json()["diag_id"], result={"status": "PASSED"})
            yield client, sched, store, worker_headers
    finally:
        app.state.storage.close()


async def claim(client, headers):
    response = await client.get(CLAIM, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["pending_diagnostics"]


async def test_managed_instructions_claimed_before_start(studio, tmp_path):
    client, sched, store, worker_headers = studio
    manual = await client.post("/api/prompts/sync", json={"agent_ids": [AGENT]})
    assert manual.status_code == 200, manual.text
    manual_delivery = manual.json()["results"][0]
    assert manual_delivery["outcome"] == "SENT"
    manual_write, = await claim(client, worker_headers)
    assert manual_write["diag_id"] == manual_delivery["diag_id"]
    sched.record_diagnostic_result(diag_id=manual_write["diag_id"], result={"status": "PASSED"})

    workdir = str(tmp_path / "managed-brain")
    sched.post_operator_message(BRAIN, "demo", "There is work to do")
    enabled = await client.put(MANAGE, json={"enabled": True, "workdir": f"  {workdir}  "})
    assert enabled.status_code == 200, enabled.text
    started = enabled.json()
    write, = await claim(client, worker_headers)
    assert write["kind"] == "write_instructions"
    assert write["agent_id"] == AGENT
    assert write["payload"] == {**manual_write["payload"], "directory": workdir}
    assert "Broker project ID `demo`" in write["payload"]["markdown"]
    assert "`python -m pytest tests/test_example.py`" in write["payload"]["markdown"]
    assert "`git diff --check`" in write["payload"]["markdown"]
    assert "`shell: true`" in write["payload"]["markdown"]
    assert "interpreters given by absolute path" not in write["payload"]["markdown"]
    instructions = started["instructions"]
    assert instructions == {"outcome": "SENT", "diag_id": write["diag_id"], "path": f"{workdir}/CLAUDE.local.md"}
    agent, = store.get_state()["inventory"]["agents"]
    assert agent["sync_state"]["last_sent"] == {
        "prompt_hash": manual_delivery["prompt_hash"], "diag_id": write["diag_id"], "node_id": NODE,
        "path": instructions["path"], "sent_at": write["created_at"],
    }
    assert await claim(client, worker_headers) == []
    sched.record_diagnostic_result(diag_id=write["diag_id"], result={"status": "PASSED"})
    start, = await claim(client, worker_headers)
    assert (started["kind"], start["kind"]) == ("brain_turns", "brain_turn")
    assert (start["payload"]["cli"], start["payload"]["workdir"]) == ("claude_code", workdir)
    sched.record_diagnostic_result(diag_id=start["diag_id"], result={"status": "PASSED", "turn_state": "IDLE"})

    repeated = await client.put(MANAGE, json={"enabled": True, "workdir": workdir})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["driver_state"] == "IDLE"
    assert "instructions" not in repeated.json()
    assert await claim(client, worker_headers) == []
    assert store.get_state()["inventory"]["agents"][0]["sync_state"] == agent["sync_state"]


async def test_rejected_managed_request_does_not_queue_instructions(studio):
    client, sched, store, worker_headers = studio
    sched.revoke_brain(BRAIN)
    rejected = await client.put(MANAGE, json={"enabled": True})
    assert rejected.status_code == 409, rejected.text
    missing = await client.put("/api/live/brains/missing-brain/managed", json={"enabled": True})
    assert missing.status_code == 404, missing.text
    assert await claim(client, worker_headers) == []
    assert "last_sent" not in store.get_state()["inventory"]["agents"][0].get("sync_state", {})


async def test_managed_write_failure_is_reported_before_start(studio):
    client, sched, store, worker_headers = studio
    state = store.get_state()
    del state["inventory"]["agents"][0]["brain_dir"]
    store.replace_state(state)
    enabled = await client.put(MANAGE, json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    instructions = enabled.json()["instructions"]
    assert instructions["outcome"] == "SENT"
    write, = await claim(client, worker_headers)
    assert write["diag_id"] == instructions["diag_id"]
    reason = "Working directory does not exist on the node"
    sched.record_diagnostic_result(diag_id=write["diag_id"], result={"status": "FAILED", "summary": reason})
    sched.post_operator_message(BRAIN, "demo", "Does the Brain still start?")
    diagnostic = (await client.get(f"/api/live/diagnostics/{write['diag_id']}")).json()
    assert diagnostic["status"] == "FAILED"
    assert diagnostic["result"]["summary"] == reason
    start, = await claim(client, worker_headers)
    assert start["kind"] == "brain_turn"
    assert start["payload"]["workdir"] == write["payload"]["directory"]


async def test_a_brain_file_holds_a_section_per_canvas_whichever_canvas_studio_shows(studio):
    """F61: one file for all the Brain's canvases, the same from any canvas; one canvas keeps the old block."""
    client, sched, store, worker_headers = studio
    single, block = compile_brain_file(store.get_state(), AGENT), compile_agent_prompt(store.get_state(), AGENT)
    assert (single.markdown, single.prompt_hash) == (block.markdown, block.prompt_hash)
    sched.register_project(sample_project_cfg("other"))
    state = store.get_state()
    state["inventory"]["projects"].append({
        "id": "dir-other", "kind": "project", "name": "Other", "project_id": "other", "path": "",
    })
    state["canvases"] += [
        {"id": "canvas-b", "name": "Second", "description": "", "cards": [
            {"kind": "agent", "entity_id": AGENT}, {"kind": "project", "entity_id": "dir-other"},
        ], "edges": [{"source": AGENT, "target": "dir-other", "permission": "read-only"}]},
        {"id": "canvas-empty", "name": "Empty", "description": "", "cards": [], "edges": []},
    ]
    state["active_canvas_id"] = "canvas-empty"
    store.replace_state(state)

    enabled = await client.put(MANAGE, json={"enabled": True})
    assert enabled.json()["instructions"]["outcome"] == "SENT", enabled.text
    write, = await claim(client, worker_headers)
    first, second = write["payload"]["markdown"].split("## Multi-Agent Topology (canvas: Second)")
    assert first.startswith("> You are a Brain on 2 canvases") and "Broker project ID `demo`" in first
    assert "Broker project ID `other`" in second and "`demo`" not in second
    sent = store.get_state()["inventory"]["agents"][0]["sync_state"]["last_sent"]["prompt_hash"]
    for canvas_id in (state["canvases"][0]["id"], "canvas-b"):
        shown = (await client.get("/api/state")).json()
        shown.update(active_canvas_id=canvas_id, base_revision=shown["_computed"]["revision"])
        saved = await client.put("/api/state", json=shown)
        assert saved.json()["_computed"]["active_canvas_compiled"][AGENT]["prompt_hash"] == sent


async def test_a_canvas_that_does_not_govern_a_project_keeps_it_out_of_the_brain_file_and_scope(studio):
    """F61: on a copy of the canvas the project is still governed by the original, and the Brain is told so."""
    client, sched, store, worker_headers = studio
    sched.register_project(sample_project_cfg("other"))
    state = store.get_state()
    state["inventory"]["agents"][0]["brain_id"] = BRAIN
    state["inventory"]["projects"].append({"id": "dir-other", "kind": "project", "name": "Other", "project_id": "other", "path": ""})
    copy = {**json.loads(json.dumps(state["canvases"][0])), "id": "canvas-copy", "name": "Copy"}
    copy["cards"].append({"kind": "project", "entity_id": "dir-other"})
    copy["edges"].append({"source": AGENT, "target": "dir-other", "permission": "read-only"})
    state["canvases"].append(copy)
    saved = await client.put("/api/state", json={**state, "base_revision": state.pop("revision")})
    assert saved.json()["_computed"]["project_canvases"] == {
        "demo": {"canvas_ids": [state["canvases"][0]["id"], "canvas-copy"], "governing_canvas_id": state["canvases"][0]["id"]},
        "other": {"canvas_ids": ["canvas-copy"], "governing_canvas_id": "canvas-copy"},
    }
    first, second = compile_brain_file(store.get_state(), AGENT).markdown.split("## Multi-Agent Topology (canvas: Copy)")
    assert "Broker project ID `demo`" in first and "Broker project ID `other`" in second
    assert first.rstrip().endswith(
        "> Canvas `canvas-copy` does not currently govern these of its projects: `demo`. They are left out of the "
        "section below: do not plan, dispatch or review their work with this canvas's teammates and rules."
    )
    assert "demo" not in second

    # A Brain placed only on the copy does not get the project the original governs.
    only_on_copy = store.get_state()
    only_on_copy["canvases"][0]["cards"] = [c for c in only_on_copy["canvases"][0]["cards"] if c["kind"] != "agent"]
    assert brain_projects_from_canvases(only_on_copy) == {BRAIN: ["other"]}


async def test_switching_the_governing_canvas_waits_for_runs_and_turns_then_takes_effect_at_once(studio):
    """F61 ⑤: "use this canvas for this project" is refused while the project is busy; then permissions, the
    Brain's file and one event follow the new canvas."""
    client, sched, store, worker_headers = studio
    state = store.get_state()
    main_id = state["canvases"][0]["id"]
    state["inventory"]["agents"][0]["brain_id"] = BRAIN
    state["inventory"]["agents"].append({
        "id": "exec-b", "kind": "agent", "name": "Exec B", "role": "worker",
        "provider": {"type": "codex"}, "connector": {"type": "local"},
    })
    copy = {**json.loads(json.dumps(state["canvases"][0])), "id": "canvas-copy", "name": "Copy"}
    copy["cards"].append({"kind": "agent", "entity_id": "exec-b"})
    copy["edges"] += [
        {"source": AGENT, "target": "exec-b", "permission": "delegate", "direction": "directed"},
        {"source": "exec-b", "target": "dir-demo", "permission": "worktree-rw"},
    ]
    state["canvases"].append(copy)
    saved = await client.put("/api/state", json={**state, "base_revision": state.pop("revision")})
    assert saved.status_code == 200, saved.text
    assert sched.get_topology_policy("demo")["brain_dispatch"] == {BRAIN: []}

    async def switch(canvas_id="canvas-copy"):
        response = await client.post("/api/projects/demo/governing-canvas", json={"canvas_id": canvas_id})
        return response.status_code, response.json()

    run_id = sched.create_or_update_run(project_id="demo", goal="g")["run_id"]
    status, body = await switch()
    assert (status, body["detail"]["code"], body["detail"]["runs"]) == (409, "unfinished_runs", [run_id])
    sched.cancel_run(project_id="demo", run_id=run_id)

    sched.post_operator_message(BRAIN, "demo", "There is work to do")
    assert (await client.put(MANAGE, json={"enabled": True})).json()["instructions"]["outcome"] == "SENT"
    write, = await claim(client, worker_headers)
    sched.record_diagnostic_result(diag_id=write["diag_id"], result={"status": "PASSED"})
    turn, = await claim(client, worker_headers)
    assert turn["kind"] == "brain_turn"
    status, body = await switch()
    assert (status, body["detail"]["code"], body["detail"]["brains"]) == (409, "brain_turn_running", [BRAIN])
    assert store.get_state()["project_canvas"] == {"demo": main_id}
    assert (await client.put(MANAGE, json={"enabled": False})).status_code == 200
    sched.record_diagnostic_result(diag_id=turn["diag_id"], result={"status": "PASSED", "turn_state": "IDLE"})

    status, body = await switch()
    assert (status, body["changed"], body["from_canvas_id"]) == (200, True, main_id), body
    assert body["state"]["_computed"]["project_canvases"]["demo"]["governing_canvas_id"] == "canvas-copy"
    policy = sched.get_topology_policy("demo")
    assert (policy["canvas_id"], policy["brain_dispatch"]) == ("canvas-copy", {BRAIN: ["exec-b"]})
    sent, = body["brain_files"]
    assert (sent["agent_id"], sent["outcome"]) == (AGENT, "SENT")
    rewrite = next(d for d in await claim(client, worker_headers) if d["diag_id"] == sent["diag_id"])
    assert f"> Canvas `{main_id}` does not currently govern these of its projects: `demo`." in rewrite["payload"]["markdown"]
    assert (await switch())[1]["changed"] is False
    events = sched.storage.query_all("SELECT event_json FROM events WHERE event_type = 'project.canvas_switched'")
    assert [sched.storage.loads(e["event_json"])["payload"] for e in events] == [
        {"from_canvas_id": main_id, "canvas_id": "canvas-copy"},
    ]
    assert (await switch("canvas-missing"))[0] == 404


async def test_a_brains_projects_follow_its_canvases_but_wait_for_its_open_runs(studio):
    """F61: saving canvases gives the Brain the projects of every canvas it is a Brain on, without a new token."""
    client, sched, store, worker_headers = studio

    async def save(change) -> list[str]:
        shown = (await client.get("/api/state")).json()
        change(shown)
        saved = await client.put("/api/state", json={**shown, "base_revision": shown["_computed"]["revision"]})
        assert saved.status_code == 200, saved.text
        brain, = [b for b in (await client.get("/api/live/brains")).json()["brains"] if b["brain_id"] == BRAIN]
        return brain["project_ids"]

    sched.register_project(sample_project_cfg("other"))

    def place_other(state):
        state["inventory"]["agents"][0]["brain_id"] = BRAIN
        state["inventory"]["projects"].append({"id": "dir-other", "kind": "project", "name": "Other", "project_id": "other"})
        state["canvases"].append({"id": "canvas-b", "name": "B", "cards": [
            {"kind": "agent", "entity_id": AGENT}, {"kind": "project", "entity_id": "dir-other"},
        ], "edges": []})

    assert await save(place_other) == ["demo", "other"]
    reactivated = await client.post(f"/api/live/brains/{BRAIN}/activate", json={
        "node_id": NODE, "agent_id": AGENT, "cli_type": "claude", "project_ids": ["demo"],
    })
    assert reactivated.json()["project_ids"] == ["demo", "other"], reactivated.text
    run_id = sched.create_or_update_run(project_id="other", goal="g", brain_id=BRAIN)["run_id"]
    take_brain_off = lambda state: state["canvases"][1]["cards"].pop(0)  # noqa: E731
    assert await save(take_brain_off) == ["demo", "other"]
    sched.cancel_run(project_id="other", run_id=run_id)
    assert await save(lambda state: None) == ["demo"]


@pytest.mark.parametrize("problem", ["unplaced", "unsupported-cli", "no-canvases"])
async def test_managed_start_reports_when_instructions_cannot_be_planned(studio, problem):
    client, sched, store, worker_headers = studio
    state = store.get_state()
    if problem == "unplaced":
        state["canvases"][0]["cards"].clear()
        reason = f"No canvas has Agent '{AGENT}' as its Brain"
    elif problem == "unsupported-cli":
        state["inventory"]["agents"][0]["provider"]["type"] = "custom"
        reason = "This CLI has no known instruction file; nothing can be written"
    else:
        state["canvases"].clear()
        reason = f"No canvas has Agent '{AGENT}' as its Brain"
    store.replace_state(state)

    enabled = await client.put(MANAGE, json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["instructions"] == {"outcome": "NOT_SENT", "reason": reason}
    sched.post_operator_message(BRAIN, "demo", "There is work to do")
    start, = await claim(client, worker_headers)
    assert (enabled.json()["kind"], start["kind"]) == ("brain_turns", "brain_turn")
    assert start["payload"]["cli"] == "claude_code"
