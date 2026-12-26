"""F76: memory in two layers. The operator's preferences hold for every project and only they write them; a project's
notes are also written by its Brain, which may only suggest that one holds everywhere. A Brain reads both in every
snapshot, so they outlast a compacted or replaced session."""

from __future__ import annotations

import json

import httpx
import pytest

from helpers import sample_project_cfg, sample_task
from ma_brain import mcp_server
from ma_brain.handoff_policy import build_compact_snapshot
from ma_broker.scheduling.memory import MEMORY_LIMITS, NOTE_MAX_CHARS
from ma_broker.scheduling.operator_notify import NOTIFY_KINDS
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app

pytestmark = pytest.mark.anyio
PID, OTHER, BRAIN = "demo", "other", "planner"
RPC = "/api/v1/brain"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def env(tmp_path):
    app = create_unified_app(
        BrokerConfig(data_dir=tmp_path / "broker", network_mode="lan", allow_loopback_dev=True), auto_seed_project=False,
    )
    sched = app.state.scheduler
    for project in (PID, OTHER):
        sched.register_project(sample_project_cfg(project))
    brain = {"Authorization": f"Bearer {sched.create_brain(BRAIN, 'Planner', [PID])}"}
    elsewhere = {"Authorization": f"Bearer {sched.create_brain('planner-b', 'Other planner', [OTHER])}"}
    operator = {"Authorization": f"Bearer {app.state.operator_token}"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as client:
            async def studio(method, path, lang="en", **body):
                return await client.request(method, f"/api/live/{path}", headers={**operator, "X-BSwat-Lang": lang},
                                            **({"json": body} if body else {}))

            async def remember(text, headers=brain, project=PID, **fields):
                return await client.post(f"{RPC}/projects/{project}/notes", headers=headers, json={"text": text, **fields})

            async def snapshot(headers=brain, project=PID):
                seen = await client.get(f"{RPC}/projects/{project}/snapshot", headers=headers)
                return build_compact_snapshot(seen.json())  # what the Brain's tool returns

            yield {"sched": sched, "client": client, "studio": studio, "remember": remember, "snapshot": snapshot,
                   "brain": brain, "elsewhere": elsewhere, "operator": operator}
    finally:
        app.state.storage.close()


async def layers(env, project=PID):
    seen = (await env["studio"]("GET", f"projects/{project}/memory")).json()
    return [note["text"] for note in seen["service"]], [note["text"] for note in seen["project"]]


async def test_each_layer_is_small_and_refuses_empty_long_and_repeated_notes(env):
    studio = env["studio"]
    add = lambda scope, text, **kw: studio("POST", f"projects/{PID}/memory", scope=scope, text=text, **kw)  # noqa: E731
    first = (await add("service", "  Do not wait idly:\n plan the next step.  ")).json()
    assert first["text"] == "Do not wait idly: plan the next step." and first["author"] == "operator"
    assert (await add("service", "Do not wait idly: plan the next step.")).json()["note_id"] == first["note_id"]
    assert (await add("project", " ")).status_code == 400
    too_long = await add("project", "长" * (NOTE_MAX_CHARS + 1), lang="zh")
    assert too_long.status_code == 400 and f"最多 {NOTE_MAX_CHARS} 个字" in too_long.json()["detail"]
    for index in range(1, MEMORY_LIMITS["service"]):
        assert (await add("service", f"preference {index}")).status_code == 200
    full = await add("service", "one too many", lang="zh")
    assert full.status_code == 409 and "到上限了" in full.json()["detail"]
    assert (await add("project", "the project layer has its own room")).status_code == 200
    repeat = await studio("PATCH", f"memory/{first['note_id']}", text="preference 1")
    assert repeat.status_code == 409 and len((await layers(env))[0]) == MEMORY_LIMITS["service"]
    assert (await studio("DELETE", f"memory/{first['note_id']}")).status_code == 200
    assert (await studio("PATCH", f"memory/{first['note_id']}", text="gone")).status_code == 404


async def test_a_brain_writes_project_notes_of_its_own_projects_and_never_what_the_operator_wrote(env):
    sched, client, remember, studio = env["sched"], env["client"], env["remember"], env["studio"]
    conversation = sched.create_conversation(project_id=PID, brain_id=BRAIN, title="Tuning")["conversation_id"]
    with sched.storage.transaction() as conn:  # a managed turn of that conversation is in flight
        conn.execute("UPDATE brains SET lease_holder = 'diag-1', turn_conversation_id = ? WHERE brain_id = ?",
                     (conversation, BRAIN))
    mine = (await remember("Profile on both servers first.", conversation_id="conv-made-up")).json()["note"]
    assert mine["by"] == "brain"
    again = (await remember("Profile on both servers first.")).json()
    assert again == {"note": mine, "unchanged": True}, "a retried turn does not write it twice"
    (shown,) = (await studio("GET", f"projects/{PID}/memory")).json()["project"]
    assert (shown["author_name"], shown["source"]["title"]) == ("Planner", "Tuning"), "from the turn, not from the Brain"

    assert (await remember("x", project=OTHER)).status_code == 403, "not its project"
    assert (await remember("x", headers=env["operator"])).status_code == 403, "the operator uses Studio"
    assert await layers(env) == ([], ["Profile on both servers first."]), "and there is no way to write a preference"

    theirs = (await studio("POST", f"projects/{PID}/memory", scope="project", text="One PR per change.")).json()
    forget = lambda note_id: client.post(f"{RPC}/projects/{PID}/notes/{note_id}/forget", headers=env["brain"])  # noqa: E731
    assert (await forget(theirs["note_id"])).status_code == 403
    assert (await remember("Two PRs.", replaces=theirs["note_id"])).status_code == 403
    assert (await studio("PATCH", f"memory/{mine['id']}", text="Profile on both servers, baseline first.")).status_code == 200
    assert (await remember("Never profile.", replaces=mine["id"])).status_code == 403, "an edited note is the operator's"

    for index in range(MEMORY_LIMITS["project"] - 2):
        last = (await remember(f"lesson {index}")).json()["note"]
    assert (await remember("one too many")).status_code == 409
    assert (await remember("a better lesson", replaces=last["id"])).status_code == 200
    assert (await forget((await remember("a better lesson")).json()["note"]["id"])).status_code == 200
    project_notes = (await layers(env))[1]
    assert len(project_notes) == MEMORY_LIMITS["project"] - 1 and "a better lesson" not in project_notes
    assert "One PR per change." in project_notes and "Profile on both servers, baseline first." in project_notes


async def test_a_suggestion_waits_in_the_inbox_until_the_operator_moves_the_note_up_or_keeps_it(env):
    sched, client, remember, studio = env["sched"], env["client"], env["remember"], env["studio"]
    inbox = lambda: [i for i in sched.get_operator_inbox(PID)["items"] if i["kind"] == "memory_suggestion"]  # noqa: E731
    note = (await remember("Report once per batch.", applies_everywhere=True)).json()["note"]
    (item,) = inbox()
    assert (item["note_id"], item["text"], item["brain_id"]) == (note["id"], "Report once per batch.", BRAIN)
    assert [action["id"] for action in item["actions"]] == ["promote_note", "keep_note"]
    assert "memory_suggestion" not in NOTIFY_KINDS, "a note's text never leaves the machine in a phone message"
    assert await layers(env) == ([], ["Report once per batch."]), "a suggestion is still only a project note"

    promote, keep = item["actions"]
    assert (await client.post(promote["path"], headers=env["operator"])).status_code == 200
    assert inbox() == [] and await layers(env) == (["Report once per batch."], []), "moved, not copied"
    assert (await env["snapshot"](env["elsewhere"], OTHER))["memory"] == {"preferences": ["Report once per batch."]}

    kept = (await remember("Benchmarks queue per server.", applies_everywhere=True)).json()["note"]
    assert (await client.post(inbox()[0]["actions"][1]["path"], headers=env["operator"])).status_code == 200
    assert (await remember("Benchmarks queue per server.", applies_everywhere=True)).json()["unchanged"]
    assert inbox() == [], "what the operator kept in the project is not suggested again"
    assert (await studio("POST", f"memory/{kept['id']}/keep")).status_code == 409

    for index in range(1, MEMORY_LIMITS["service"]):
        await studio("POST", f"projects/{PID}/memory", scope="service", text=f"preference {index}")
    full = await studio("POST", f"memory/{kept['id']}/promote", lang="zh")
    assert full.status_code == 409 and "到上限了" in full.json()["detail"]
    assert "Benchmarks queue per server." in (await layers(env))[1], "a refused move leaves the note where it was"
    moved = await studio("POST", f"memory/{promote['path'].split('/')[-2]}/demote", project_id=OTHER)
    assert moved.status_code == 200 and (await layers(env, OTHER))[1] == ["Report once per batch."]
    retake = await remember("Report twice.", headers=env["elsewhere"], project=OTHER, replaces=moved.json()["note_id"])
    assert retake.status_code == 403, "a preference the operator put into a project is theirs there"


async def test_a_deleted_or_moved_note_comes_back_as_it_was(env):
    sched, studio, remember = env["sched"], env["studio"], env["remember"]
    whole = lambda: sched.storage.query_all("SELECT * FROM memory_notes ORDER BY note_id")  # noqa: E731
    waiting = lambda: [i["note_id"] for i in sched.get_operator_inbox(PID)["items"] if i["kind"] == "memory_suggestion"]  # noqa: E731
    note = (await remember("Report once per batch.", applies_everywhere=True)).json()["note"]["id"]
    with sched.storage.transaction() as conn:  # an old note, of a conversation
        conn.execute("UPDATE memory_notes SET created_at = '2026-01-02T03:04:05Z', updated_at = '2026-02-03T04:05:06Z', source_conversation_id = 'c-1'")
    before = whole()
    for change in ("DELETE", "POST"):
        assert (await studio(change, f"memory/{note}" + ("/promote" if change == "POST" else ""))).status_code == 200
        assert "project" not in (await env["snapshot"]()).get("memory", {}) and waiting() == [], "gone at once for the planner"
        assert (await studio("POST", f"memory/{note}/restore")).status_code == 200
        assert whole() == before and waiting() == [note], "author, origin, times, layer and the open question"
        assert (await studio("POST", f"memory/{note}/restore")).status_code == 409, "once"

    # What says the same in the other layer took its place there; the undo brings back this one.
    await studio("POST", f"projects/{PID}/memory", scope="service", text="Report once per batch.")
    assert (await studio("POST", f"memory/{note}/promote")).json()["note_id"] != note
    assert (await studio("POST", f"memory/{note}/restore")).status_code == 200
    assert await layers(env) == (["Report once per batch."], ["Report once per batch."])


async def test_an_undo_never_overwrites_what_came_after(env):
    sched, studio, remember = env["sched"], env["studio"], env["remember"]
    add = lambda text, scope="project": studio("POST", f"projects/{PID}/memory", scope=scope, text=text)  # noqa: E731
    back = lambda note: studio("POST", f"memory/{note}/restore", lang="zh")  # noqa: E731

    moved = (await add("Ask first.")).json()["note_id"]
    await studio("POST", f"memory/{moved}/promote")
    await studio("PATCH", f"memory/{moved}", text="Always ask first.")
    assert (await back(moved)).status_code == 409 and await layers(env) == (["Always ask first."], [])

    said = (await add("Use cents.")).json()["note_id"]
    await studio("DELETE", f"memory/{said}")
    await remember("Use cents.")
    assert "内容相同" in (await back(said)).json()["detail"]
    for index in range(1, MEMORY_LIMITS["project"]):
        await add(f"rule {index}")
    last = (await studio("GET", f"projects/{PID}/memory")).json()["project"][-1]["note_id"]
    await studio("DELETE", f"memory/{last}")
    await add("in its place")
    assert "到上限了" in (await back(last)).json()["detail"] and len((await layers(env))[1]) == MEMORY_LIMITS["project"]

    with sched.storage.transaction() as conn:
        conn.execute("UPDATE memory_undo SET changed_at = '2026-01-01T00:00:00Z'")
    sched.reap_memory_undo()
    assert sched.storage.query_all("SELECT * FROM memory_undo") == [], "a deleted text is not kept"
    assert "撤销不了" in (await back(last)).json()["detail"]


async def test_what_the_operator_changes_is_in_the_planners_next_snapshot(env):
    note = (await env["remember"]("Round at the end.")).json()["note"]["id"]
    assert (await env["studio"]("PATCH", f"memory/{note}", text="Round each line.")).status_code == 200
    assert (await env["snapshot"]())["memory"]["project"] == [{"id": note, "text": "Round each line.", "by": "operator"}]


async def test_every_snapshot_carries_the_notes_without_taking_room_from_tasks_and_runs(env):
    sched, studio = env["sched"], env["studio"]
    sched.set_topology_policy(PID, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
    run_id = sched.create_or_update_run(project_id=PID, goal="g", brain_id=BRAIN)["run_id"]
    sched.submit_task_dag(project_id=PID, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PID, run_id=run_id, task_id=f"task-{index}", title=f"Task {index}") for index in range(12)
    ])  # a view that has room left for the run waiting to be planned, but not for 13 KB of notes
    sched.create_or_update_run(project_id=PID, title="Next", goal="plan me", planning_brain_id=BRAIN)
    before = await env["snapshot"]()
    assert "memory" not in before and before["pending_planning_runs"]

    for scope in ("service", "project"):
        for index in range(MEMORY_LIMITS[scope]):
            text = f"{index}" + "记" * (NOTE_MAX_CHARS - len(str(index)))
            assert (await studio("POST", f"projects/{PID}/memory", scope=scope, text=text)).status_code == 200
    after = await env["snapshot"]()
    memory = after.pop("memory")
    assert after == before, "the notes come on top of the bounded view"
    assert len(memory["preferences"]) == MEMORY_LIMITS["service"] and len(memory["project"]) == MEMORY_LIMITS["project"]
    assert set(memory["project"][0]) == {"id", "text", "by"}
    assert len(json.dumps(memory, ensure_ascii=False).encode("utf-8")) < 16_000, "the caps bound what every turn reads"
    assert "memory" not in sched.get_project_snapshot(PID), "the operator's view is not a Brain's"


async def test_every_snapshot_says_what_a_task_and_the_closing_check_run(env):
    """B179: the Brain leaves the whole suite to the closing check, so it must see whether there is one."""
    sched = env["sched"]
    sched.set_default_verification_commands(PID, [{"name": "fast", "cmd": "pytest -m fast", "required": True}])
    assert (await env["snapshot"]())["checks"] == {"task_default": ["pytest -m fast"], "closing_check": []}
    sched.set_land_verification_commands(PID, [{"name": "all", "cmd": "pytest " + "x" * 300, "required": True}])
    seen = await env["snapshot"]()
    assert seen["checks"]["closing_check"] == ["pytest " + "x" * 193]
    run_id = sched.create_or_update_run(project_id=PID, goal="g", brain_id=BRAIN)["run_id"]
    with sched.storage.transaction() as conn:  # a conversation may choose its own default for its run
        conn.execute("UPDATE runs SET verification_json = ? WHERE run_id = ?", ('[{"name": "own", "cmd": "own"}]', run_id))
    assert (await env["snapshot"]())["checks"]["task_default"] == ["own"]
    assert "checks" not in sched.get_project_snapshot(PID)


async def test_the_brains_tools_record_and_delete_a_note(env):
    sched = env["sched"]
    token = env["brain"]["Authorization"].removeprefix("Bearer ")
    mcp = mcp_server.create_mcp_server(mcp_server.BrokerBrainClient(scheduler=sched, token=token))
    note = (await mcp.call_tool("remember_note", {"project_id": PID, "text": "Tool note."})).structured_content["note"]
    assert (await layers(env))[1] == ["Tool note."]
    await mcp.call_tool("forget_note", {"project_id": PID, "note_id": note["id"]})
    assert (await layers(env))[1] == []
    with pytest.raises(Exception, match="access"):
        await mcp.call_tool("remember_note", {"project_id": OTHER, "text": "Not mine."})
