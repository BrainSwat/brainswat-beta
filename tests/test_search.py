"""F87: the operator's search over a project's conversations and file names (`scheduling/search.py`, `live_search.py`)."""

from __future__ import annotations

import subprocess
import threading

import httpx
import pytest

from helpers import sample_project_cfg
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app

PROJECT, OTHER, BRAIN, WORKER = "talk", "other", "planner", "local-mock-1"
CHECKS = [{"name": "unit", "cmd": "python -m pytest -q", "required": True, "timeout_sec": 60}]

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, anyio_backend):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path), auto_seed_project=False)
    sched = app.state.scheduler
    for project in (PROJECT, OTHER):
        sched.register_project({**sample_project_cfg(project), "default_verification_commands": CHECKS})
    sched.create_brain(BRAIN, BRAIN, [PROJECT, OTHER])
    sched.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: [WORKER]}})
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            yield sched, client
    finally:
        app.state.storage.close()


async def _search(client, text, project=PROJECT):
    response = await client.post(f"/api/live/projects/{project}/search", json={"text": text})
    assert response.status_code == 200, response.text
    return response.json()


async def _shown(sched, hit) -> str:
    """What the conversation shows at the place a hit names."""
    cards = sched.conversation_feed(hit["conversation_id"])["cards"]
    (card,) = [c for c in cards if (c.get("message_id") == hit["message_id"] if hit["message_id"] else c["seq"] == hit["seq"])]
    return "\n".join(str(card.get(key) or "") for key in ("title", "goal", "text"))


async def test_every_kind_of_words_is_found_where_the_conversation_shows_them(broker):
    sched, client = broker
    talk = lambda project=PROJECT: sched.create_conversation(project_id=project, brain_id=BRAIN)["conversation_id"]
    asked, started, handed, elsewhere = talk(), talk(), talk(), talk(OTHER)
    message = sched.post_conversation_message(asked, "折扣怎么算，骆驼问的")
    sched.reply_from_brain(BRAIN, PROJECT, "长" * 3000 + "先算小计，骆驼答的", in_reply_to=message["message_id"])
    run_id = sched.start_conversation_run(started, goal="骆驼要的目标")["run"]["run_id"]
    sched.write_milestone_report(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, title="骆驼报告", summary_md="都好了")
    sched.dispatch_conversation_task(handed, agent_id=WORKER, text="请改掉骆驼" + "，" * 2500 + "藏在后面的话", idempotency_key="k1")
    sched.post_conversation_message(elsewhere, "别的项目里的骆驼")

    found = await _search(client, "骆驼")
    assert {(hit["conversation_id"], hit["mine"]) for hit in found["said"]} == {
        (asked, True), (asked, False), (started, True), (started, False), (handed, True)}
    for hit in found["said"]:
        assert "骆驼" in hit["text"] and "骆驼" in await _shown(sched, hit)
    ats = [hit["at"] for hit in found["said"]]
    assert ats == sorted(ats, reverse=True), "the newest first"
    # The first message, the goal and the request also became the titles.
    assert {one["conversation_id"] for one in found["conversations"]} == {asked, started, handed}
    assert (await _search(client, "藏在后面的话"))["said"] == [], "the feed cuts a long request before these words"
    assert [hit["conversation_id"] for hit in (await _search(client, "骆驼", OTHER))["said"]] == [elsewhere]


async def test_words_are_taken_literally_and_all_of_them_count(broker):
    sched, client = broker
    cid = sched.create_conversation(project_id=PROJECT, brain_id=BRAIN, title="Plain")["conversation_id"]
    for text in ("give 100% off", "give 100 off", "snake_case here", "snakeXcase here", "back\\slash", "Export rows, then CHECK them"):
        sched.post_conversation_message(cid, text)

    async def texts(query):
        return [hit["text"] for hit in (await _search(client, query))["said"]]

    assert await texts("100%") == ["give 100% off"]
    assert await texts("e_c") == ["snake_case here"]
    assert await texts("k\\s") == ["back\\slash"]
    assert await texts("check  EXPORT") == ["Export rows, then CHECK them"]
    assert await texts("check snake") == []
    assert await texts("100 off") == ["give 100 off", "give 100% off"], "where the words stand together comes first"
    assert await texts("   ") == []


async def test_archived_conversations_are_marked_and_what_the_page_folds_away_is_no_hit(broker):
    sched, client = broker
    cid = sched.create_conversation(project_id=PROJECT, brain_id=BRAIN, title="Old talk")["conversation_id"]
    asked = sched.post_conversation_message(cid, "camel one")
    said = sched.reply_from_brain(BRAIN, PROJECT, "camel two", in_reply_to=asked["message_id"])
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE brain_messages SET kind = 'turn_reply', steps_json = ? WHERE message_id = ?",
                     ('{"steps": [], "count": 1, "after_reply": true}', said["message_id"]))
    sched.archive_conversation(cid)
    found = await _search(client, "camel")
    assert [(hit["text"], hit["title"], hit["archived"]) for hit in found["said"]] == [("camel one", "Old talk", True)]
    (named,) = (await _search(client, "old"))["conversations"]
    assert (named["conversation_id"], named["archived"]) == (cid, True)


async def test_one_conversation_does_not_crowd_out_the_others(broker):
    sched, client = broker
    first, second = (sched.create_conversation(project_id=PROJECT, brain_id=BRAIN, title="t")["conversation_id"] for _ in "ab")
    sched.post_conversation_message(first, "camel, long ago")
    for n in range(8):
        sched.post_conversation_message(second, f"camel {n}")
    said = (await _search(client, "camel"))["said"]
    assert [hit["conversation_id"] for hit in said] == [second] * 5 + [first]


async def test_a_search_waits_for_no_lock_of_the_shared_connection(broker):
    sched, _ = broker
    cid = sched.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]
    sched.post_conversation_message(cid, "camel")
    found: list = []
    with sched.storage._lock:
        thread = threading.Thread(target=lambda: found.append(sched.search_conversations(PROJECT, "camel")), daemon=True)
        thread.start()
        thread.join(20)
    assert found and len(found[0]["said"]) == 1


async def test_files_are_found_by_name_at_the_newest_code(broker, tmp_path):
    sched, client = broker
    work, bare = tmp_path / "work", sched.config.bare_repos_dir / f"{PROJECT}.git"
    git = lambda *args, cwd=work: subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)
    work.mkdir()
    git("init")
    for name in ("app/pricing.py", "tests/test_pricing.py", "pricing/readme.md", "折扣说明.md"):
        (work / name).parent.mkdir(exist_ok=True)
        (work / name).write_text("x", encoding="utf-8")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "files")
    git("--git-dir", str(bare), "fetch", str(work), "+HEAD:refs/heads/agent/integration")
    assert (await _search(client, "pricing"))["files"] == ["app/pricing.py", "tests/test_pricing.py", "pricing/readme.md"]
    assert (await _search(client, "PRICING tests"))["files"] == ["tests/test_pricing.py"]
    assert (await _search(client, "折扣"))["files"] == ["折扣说明.md"]
    assert (await _search(client, "pricing", OTHER))["files"] == []


async def test_it_is_the_operators_alone(broker):
    _, client = broker
    assert (await client.post("/api/live/projects/none/search", json={"text": "x"})).status_code == 404
    refused = await client.post(f"/api/live/projects/{PROJECT}/search", json={"text": "x"}, headers={"Origin": "http://evil.example"})
    assert refused.status_code == 403

