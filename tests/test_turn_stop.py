"""F86: the operator stops a planner's running turn."""

import asyncio
import json
import os
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from helpers import python_cli, sample_task
from ma_core.config import WorkerConfig, utc_now_iso
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.brain_turns import TurnTranscript, run_brain_turn
from ma_worker.daemon import WorkerDaemon
from ma_worker.diagnostics import DiagnosticResult
from ma_worker.discovery import WORKER_CAPABILITIES
from ma_worker.joined_worker import CAPABILITIES
from test_brain_turns import BRAIN, _brain_row, _conversation, _conversation_session, _finish, _managed_turn_brain, _payload
from test_brain_turns import fake_cli  # noqa: F401
from test_brains import OTHER, PROJECT, bearer, create_brain
from test_brains import broker  # noqa: F401

pytestmark = pytest.mark.anyio
STOP = "brain.turn_stop"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _worker_says(scheduler, *capabilities):
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "brain-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "worker_capabilities": ["brain.code_copy", *capabilities],
        "executors": [{
            "agent_id": BRAIN, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }],
    })


@pytest.fixture
async def planner(broker, tmp_path):  # noqa: F811
    """A managed planner whose Worker can stop a turn."""
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex", projects=(PROJECT, OTHER))
    _worker_says(scheduler, STOP)
    return scheduler


def _begin(scheduler, talk, text):
    """The turn that answers `text`, handed out to its Worker."""
    scheduler.post_conversation_message(talk, text)
    (turn,) = scheduler.schedule_brain_turns()
    scheduler.get_worker_runtime_config("brain-node")
    return turn


def _stopped(scheduler, turn, **extra):
    """What the Worker reports of a turn that it ended."""
    scheduler.record_diagnostic_result(diag_id=turn["diag_id"], reporting_node_id="brain-node", result={
        "status": "PASSED", "turn_state": "STOPPED", "turn_detail": "You stopped it", "session_id": "conv-a", **extra,
    })


def _cards(scheduler, talk):
    return [(card["kind"], card.get("text")) for card in scheduler.conversation_feed(talk)["cards"]]


def _told(scheduler):
    return scheduler.get_worker_runtime_config("brain-node")["stopped_turns"]


def _asleep(scheduler):
    """Nothing is waiting for a turn, now or later."""
    return scheduler.schedule_brain_turns() == [] and scheduler.schedule_brain_turns(now_ts=time.time() + 3600) == []


# --- the Broker ---------------------------------------------------------------------------------------------------------

async def test_a_stop_ends_one_turn_for_good_and_what_was_said_stays(planner, broker):  # noqa: F811
    studio, operator = broker[1], broker[3]
    talk = _conversation(planner)
    turn = _begin(planner, talk, "看看登录为什么慢")
    assert planner.get_conversation(talk) and planner.conversation_feed(talk)["state"]["brain"]["turn_stop"] == "can"
    assert _told(planner) == []

    url = f"/api/live/conversations/{talk}/stop-turn"
    first, second = [(await studio.post(url, headers=operator)).json() for _ in range(2)]
    assert first == second == {"conversation_id": talk, "state": "stopping"}
    assert _told(planner) == [turn["diag_id"]] and _brain_row(planner)["lease_holder"] == turn["diag_id"]
    assert planner.conversation_feed(talk)["state"]["brain"]["turn_stop"] == "stopping"

    _stopped(planner, turn, turn_reply="我先看了日志", turn_steps=["读 app.log"], turn_step_count=1,
             turn_usage={"input_tokens": 1200, "output_tokens": 30})
    brain = _brain_row(planner)
    assert (brain["driver_state"], brain["lease_holder"], brain["turn_failures"], brain["turn_wake"]) == ("IDLE", None, 0, 0)
    assert _cards(planner, talk) == [
        ("operator_message", "看看登录为什么慢"), ("brain_reply", "我先看了日志"), ("turn_stopped", None)]
    assert _conversation_session(planner, talk) == "conv-a" and _told(planner) == []
    assert "input_tokens" in json.dumps(planner.storage.query_all("SELECT usage_json FROM brain_turn_usage"))
    assert planner.get_operator_inbox(PROJECT)["items"] == [], "the operator was there"
    assert planner.stop_conversation_turn(talk)["state"] == "idle"
    assert _asleep(planner), "the message is not taken up again"

    again = _begin(planner, talk, "只看数据库")
    payload = _payload(planner, again)
    assert payload["session_id"] == "conv-a"
    assert "stopped your last turn here before it ended" in payload["prompt"]
    assert "看看登录为什么慢" in payload["prompt"], "its session may never have read it"
    _finish(planner, again, session_id="conv-a")
    third = _begin(planner, talk, "好")
    assert "stopped your last turn" not in _payload(planner, third)["prompt"], "told once"


async def test_a_stop_reaches_no_other_conversation_of_the_planner(planner):
    talk, other = _conversation(planner), _conversation(planner)
    turn = _begin(planner, talk, "一")
    assert planner.stop_conversation_turn(other)["state"] == "idle"
    assert _told(planner) == []
    planner.post_conversation_message(other, "二")
    planner.stop_conversation_turn(talk)
    _stopped(planner, turn)
    (following,) = planner.schedule_brain_turns()
    assert _brain_row(planner)["turn_conversation_id"] == other
    assert "stopped" not in _payload(planner, following)["prompt"]


async def test_a_message_written_while_it_answered_is_answered_after_the_stop(planner):
    talk = _conversation(planner)
    turn = _begin(planner, talk, "一")
    planner.post_conversation_message(talk, "二")
    planner.stop_conversation_turn(talk)
    _stopped(planner, turn)
    (following,) = planner.schedule_brain_turns()
    prompt = _payload(planner, following)["prompt"]
    assert "二" in prompt and "stopped your last turn" in prompt


async def test_a_turn_that_was_not_handed_out_ends_at_once(planner):
    talk = _conversation(planner)
    planner.post_conversation_message(talk, "一")
    planner.schedule_brain_turns()
    assert planner.stop_conversation_turn(talk)["state"] == "stopped"
    handed = planner.get_worker_runtime_config("brain-node")
    assert handed["pending_diagnostics"] == [] and handed["stopped_turns"] == []
    assert _cards(planner, talk)[-1][0] == "turn_stopped" and _asleep(planner)


async def test_how_the_turn_ends_after_the_stop_decides_what_it_was(planner):
    talk = _conversation(planner)
    # It had finished by itself in the same moment.
    turn = _begin(planner, talk, "一")
    planner.stop_conversation_turn(talk)
    _finish(planner, turn, session_id="conv-a", turn_reply="做完了")
    assert _cards(planner, talk)[-1] == ("brain_reply", "做完了") and _brain_row(planner)["driver_state"] == "IDLE"
    # Its CLI failed because of the stop, its Worker started anew, and its lease ran out.
    for end in (
        lambda turn: _finish(planner, turn, ok=False, quota={"window": "5h", "resets_at": None}),
        lambda turn: planner.get_worker_runtime_config("brain-node", startup_env_probe=uuid4()),
        lambda turn: planner.schedule_brain_turns(now_ts=time.time() + 7200),
    ):
        turn = _begin(planner, talk, "又一件")
        planner.stop_conversation_turn(talk)
        end(turn)
        brain = _brain_row(planner)
        assert (brain["driver_state"], brain["lease_holder"], brain["turn_failures"], brain["turn_quota_waits"]) == ("IDLE", None, 0, 0)
        assert _cards(planner, talk)[-1][0] == "turn_stopped" and _asleep(planner)


async def test_a_worker_that_cannot_stop_or_is_away_is_said_to_be_so(planner):
    talk = _conversation(planner)
    turn = _begin(planner, talk, "一")
    _worker_says(planner)
    assert planner.stop_conversation_turn(talk)["state"] == "too_old"
    assert planner.conversation_feed(talk)["state"]["brain"]["turn_stop"] == "too_old" and _told(planner) == []
    _finish(planner, turn, ok=False)
    assert _brain_row(planner)["turn_failures"] == 1, "it was not stopped, so it is what it is"

    _worker_says(planner, STOP)
    (turn,) = planner.schedule_brain_turns(now_ts=time.time() + 3600)
    planner.get_worker_runtime_config("brain-node")
    with planner.storage.transaction() as conn:
        conn.execute("UPDATE worker_nodes SET last_seen_at = ? WHERE node_id = 'brain-node'", (time.time() - 3600,))
    assert planner.stop_conversation_turn(talk)["state"] == "away"
    assert _told(planner) == [turn["diag_id"]], "it hears of it once it is back"


async def test_a_session_of_the_operators_own_is_not_ended(planner):
    talk = _conversation(planner)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(planner, "_brain_interactive_alive", lambda brain, now: True)
        assert planner.stop_conversation_turn(talk)["state"] == "own_session"


async def test_a_turn_that_is_ending_changes_nothing_any_more(broker, tmp_path):  # noqa: F811
    app, studio, brains, operator = broker
    scheduler = app.state.scheduler
    token = await create_brain(studio, operator, "planner-two", [PROJECT])
    talk = scheduler.create_conversation(project_id=PROJECT, brain_id="planner-two")["conversation_id"]
    with scheduler.storage.transaction() as conn:
        conn.execute(
            "INSERT INTO node_diagnostics (diag_id, node_id, kind, status, payload_json, created_at) VALUES"
            " ('turn-x', 'n', 'brain_turn', 'RUNNING', ?, ?)",
            (json.dumps({"stop_requested_at": utc_now_iso()}), utc_now_iso()),
        )
        conn.execute("UPDATE brains SET lease_holder = 'turn-x', turn_conversation_id = ? WHERE brain_id = 'planner-two'", (talk,))
    body = {"project_id": PROJECT, "goal": "more"}
    refused = await brains.post("/api/v1/brain/runs", headers=bearer(token), json=body)
    assert refused.status_code == 409 and "stopped this turn" in refused.text
    assert scheduler.storage.query_all("SELECT 1 FROM runs") == []


async def test_stopping_a_batch_stops_its_planner_and_wakes_it_for_nothing(planner, broker):  # noqa: F811
    studio, operator = broker[1], broker[3]
    planner.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
    talk = _conversation(planner)
    run_id = planner.start_conversation_run(talk, goal="重构登录")["run"]["run_id"]
    (turn,) = planner.schedule_brain_turns()
    planner.get_worker_runtime_config("brain-node")
    planner.record_brain_turn_progress(diag_id=turn["diag_id"], progress={"code_ready": {
        item["project_id"]: item["integration_commit"] for item in _payload(planner, turn).get("code") or []}})
    planner.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id="t1", title="Log in")])
    done = await studio.post(f"/api/live/runs/{run_id}/cancel", headers=operator, json={"project_id": PROJECT})
    assert done.status_code == 200 and done.json()["planner"] == "stopping", done.text
    assert _told(planner) == [turn["diag_id"]]
    _stopped(planner, turn)
    assert _asleep(planner)
    kinds = [kind for kind, _ in _cards(planner, talk)]
    assert "run_aborted" in kinds and kinds[-1] == "turn_stopped"

    following = _begin(planner, talk, "换个办法")
    assert f"stopped the batch {run_id}" in _payload(planner, following)["prompt"]


async def test_stopping_only_the_answer_leaves_the_open_batch_to_be_carried_on(planner):
    """The events of the stopped turn wake nobody again, so the next turn has to hear that they are still to be done."""
    talk = _conversation(planner)
    run_id = planner.start_conversation_run(talk, goal="重构登录")["run"]["run_id"]
    (turn,) = planner.schedule_brain_turns()
    planner.get_worker_runtime_config("brain-node")
    planner.stop_conversation_turn(talk)
    _stopped(planner, turn, turn_steps=["读 app.log"], turn_step_count=1)
    assert planner.get_run(run_id)["status"] in ("ACTIVE", "PLANNING") and _asleep(planner)
    assert BRAIN in planner.turns_at_rest(), "the page says that the batch waits for the operator"
    assert ("brain_reply", "") in _cards(planner, talk), "steps without a word"

    following = _begin(planner, talk, "接着拆")
    prompt = _payload(planner, following)["prompt"]
    assert "undone" in prompt and f"- run.planning_requested {run_id}" in prompt
    assert "Do not go on with them" not in prompt, "nobody had asked it anything"
    # The same for a fresh session: the stand-in for a missing text is not shown to it as its own words.
    _finish(planner, following, session_id="conv-a")
    planner.update_conversation(talk, reset_session=True)
    fresh = _payload(planner, _begin(planner, talk, "好"))["prompt"]
    assert "接着拆" in fresh and "You: …" not in fresh


async def test_a_batch_outside_conversations_ends_only_a_turn_about_itself(planner):
    alone = planner.create_or_update_run(project_id=PROJECT, goal="a", planning_brain_id=BRAIN)["run_id"]
    planner.schedule_brain_turns()
    planner.get_worker_runtime_config("brain-node")
    assert planner.cancel_run(project_id=PROJECT, run_id=alone, stop_turn=True)["planner"] == "stopping"
    planner.schedule_brain_turns(now_ts=time.time() + 7200)  # ends it: the lease ran out

    one, two = (planner.create_or_update_run(project_id=PROJECT, goal=goal, planning_brain_id=BRAIN)["run_id"] for goal in "bc")
    (turn,) = planner.schedule_brain_turns()
    seqs = [row["seq"] for row in planner.storage.query_all(
        "SELECT seq FROM events WHERE run_id IN (?, ?) AND event_type = 'run.planning_requested'", (one, two))]
    with planner.storage.transaction() as conn:
        conn.execute("UPDATE node_diagnostics SET payload_json = json_set(payload_json, '$.event_seqs', json(?)) WHERE diag_id = ?",
                     (json.dumps(seqs), turn["diag_id"]))
    planner.get_worker_runtime_config("brain-node")
    assert planner.cancel_run(project_id=PROJECT, run_id=one, stop_turn=True)["planner"] == "other_work"
    assert _told(planner) == []
    # A planner that ends a batch itself is not stopped by that.
    assert "planner" not in planner.cancel_run(project_id=PROJECT, run_id=two)


# --- the Worker ---------------------------------------------------------------------------------------------------------

def test_every_worker_says_that_it_can_stop_a_turn():
    assert STOP in WORKER_CAPABILITIES and STOP in CAPABILITIES


def _alive(pid):
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return code.value == 259
        return False
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


async def test_the_whole_tree_ends_and_what_was_said_is_reported(tmp_path):
    script = tmp_path / "talks-and-hangs"
    child = tmp_path / "child.pid"
    script.write_text(f'''
import json, subprocess, sys, time
sys.stdin.read()
print(json.dumps({{"type": "thread.started", "thread_id": "sess-new"}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"id": "i", "type": "agent_message", "text": "I read the log"}}}}), flush=True)
below = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], start_new_session=True)  # a group of its own
open({str(child)!r}, "w").write(str(below.pid))
time.sleep(600)
''', encoding="utf-8")
    stop, transcript = asyncio.Event(), TurnTranscript()
    with python_cli(script):
        turn = asyncio.create_task(run_brain_turn(
            {"brain_id": BRAIN, "cli": "codex", "workdir": str(tmp_path), "prompt": "go", "timeout_sec": 60},
            CodexCliAdapter("p", codex_bin=str(script)), local_root=tmp_path / "worker", transcript=transcript, stop=stop,
        ))
        async with asyncio.timeout(30):
            while not (child.exists() and child.read_text()):
                assert not turn.done(), turn.result()
                await asyncio.sleep(0.02)
        pid = int(child.read_text())
        assert _alive(pid)
        stop.set()
        async with asyncio.timeout(15):
            result = await turn
    assert (result["turn_state"], result["session_id"], result["turn_reply"]) == ("STOPPED", "sess-new", "I read the log")
    assert not _alive(pid)


async def test_a_stop_before_the_cli_said_anything_leaves_no_new_session(fake_cli, tmp_path):  # noqa: F811
    script, workdir, respond, _, _ = fake_cli
    respond(lines=[json.dumps({"type": "thread.started", "thread_id": "sess-new"})], sleep=30)
    for given, kept in ((None, None), ("sess-old", "sess-old")):
        stop = asyncio.Event()
        stop.set()
        result = await run_brain_turn(
            {"brain_id": BRAIN, "cli": "codex", "workdir": str(workdir), "prompt": "go", "timeout_sec": 30, "session_id": given},
            CodexCliAdapter("p", codex_bin=str(script)), local_root=tmp_path / "worker", stop=stop,
        )
        assert (result["turn_state"], result["session_id"]) == ("STOPPED", kept)


@pytest.mark.parametrize("cli, said", [
    ("codex", "Error: thread/resume: thread/resume failed: no rollout found for thread id sess-old (code -32600)"),
    ("claude_code", json.dumps({"type": "result", "is_error": True, "errors": ["No conversation found with session ID: sess-old"]})),
])
async def test_a_session_that_is_gone_is_followed_by_a_new_one(tmp_path, cli, said):
    script = tmp_path / "forgets"
    fine = [{"type": "thread.started", "thread_id": "sess-new"}, {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
            {"type": "turn.completed"}] if cli == "codex" else [{"type": "result", "session_id": "sess-new", "result": "hi"}]
    script.write_text(f'''
import sys
if "sess-old" in sys.argv:
    print({said!r}, flush=True)
    sys.exit(1)
for line in {[json.dumps(line) for line in fine]!r}:
    print(line, flush=True)
''', encoding="utf-8")
    adapter = CodexCliAdapter("p", codex_bin=str(script)) if cli == "codex" else ClaudeCodeCliAdapter("p", claude_bin=str(script))
    with python_cli(script):
        result = await run_brain_turn(
            {"brain_id": BRAIN, "cli": cli, "workdir": str(tmp_path), "prompt": "go", "timeout_sec": 30, "session_id": "sess-old"},
            adapter, local_root=tmp_path / "worker",
        )
    assert (result["turn_state"], result["session_id"], result["context_compacted"]) == ("IDLE", "sess-new", True), result


async def test_the_worker_ends_the_turns_the_broker_names_also_while_it_prepares_them(tmp_path, monkeypatch):
    worker = WorkerDaemon(WorkerConfig(node_id="n", broker_url="http://broker", local_root=tmp_path / "w"),
                          adapters={"p": CodexCliAdapter("p")})
    answer = {"stopped_turns": []}

    async def get(*args, **kwargs):
        return httpx.Response(200, json=answer, request=httpx.Request("GET", "http://broker"))

    ready, prepared, ran = asyncio.Event(), [], []

    async def prepare(diag_id, payload, adapter, transcript):
        await ready.wait()
        prepared.append(diag_id)
        return payload, ()

    async def turn(payload, adapter, *, transcript, stop, **kwargs):
        ran.append(prepared[:])
        await stop.wait()
        return {"turn_state": "STOPPED", "turn_detail": "", "session_id": None}

    monkeypatch.setattr(worker, "_get_signed", get)
    monkeypatch.setattr(worker, "_prepare_turn", prepare)
    monkeypatch.setattr(worker, "_queue_account_probe", lambda *a, **k: None)
    monkeypatch.setattr("ma_worker.diagnostics.run_brain_turn", turn)

    async def stopped(diag_id):
        result = DiagnosticResult()
        job = asyncio.create_task(worker._diag_brain_turn(
            {"diag_id": diag_id, "agent_id": "p", "payload": {"brain_id": "b", "session_id": "s"}}, result))
        await asyncio.sleep(0)
        answer["stopped_turns"] = ["somebody-elses"]
        await worker.sync_remote_config_and_diagnostics()
        await asyncio.sleep(0)
        assert not job.done()
        async with asyncio.timeout(5):
            while ready.is_set() and not ran:
                await asyncio.sleep(0.01)
        answer["stopped_turns"] = [diag_id]
        await worker.sync_remote_config_and_diagnostics()
        async with asyncio.timeout(5):
            assert await job
        return result.extra

    first = await stopped("one")
    assert (first["turn_state"], first["session_id"]) == ("STOPPED", "s") and not ran, "the CLI was never started"
    ready.set()
    assert (await stopped("two"))["turn_state"] == "STOPPED"
    assert ran == [["one", "two"]], "a preparation under way ended before the next one began"
