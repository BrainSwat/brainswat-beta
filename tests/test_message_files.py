"""F84: pictures and files that the operator adds to a message, from the upload to the planner's CLI."""

import asyncio
import json
import os
import shutil
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from helpers import python_cli
from ma_broker.scheduling import message_files
from ma_broker.scheduling.message_files import FILES_PER_MESSAGE, TURN_FILES_CAPABILITY, clean_name, picture_type
from ma_core.config import WorkerConfig, utc_now_iso
from ma_core.tailnet_gate import _NODE_CALLS
from ma_worker import brain_turns, turn_files
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.diagnostics import DiagnosticResult
from ma_worker.discovery import WORKER_CAPABILITIES
from ma_worker.joined_worker import CAPABILITIES
from test_brain_turns import BRAIN, _conversation, _finish, _managed_turn_brain, _payload
from test_brains import OTHER, PROJECT
from test_brains import broker  # noqa: F401

pytestmark = pytest.mark.anyio
PNG = b"\x89PNG\r\n\x1a\n" + b"what-the-screen-shows" * 9
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _worker_says(scheduler, *capabilities, **executor):
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "brain-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "worker_capabilities": ["brain.code_copy", *capabilities],
        "executors": [{
            "agent_id": BRAIN, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
            "available_models": ["gpt-5.6"], **executor,
        }],
    })


@pytest.fixture
async def planner(broker, tmp_path):  # noqa: F811
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex", projects=(PROJECT, OTHER))
    _worker_says(scheduler, TURN_FILES_CAPABILITY)
    return scheduler


async def _upload(broker, name, content, project=PROJECT):  # noqa: F811
    answer = await broker[1].post(
        f"/api/live/projects/{project}/message-files", params={"name": name}, content=content, headers=broker[3],
    )
    return answer.json() if answer.status_code == 200 else answer


async def _send(broker, talk, text, *files):  # noqa: F811
    return await broker[1].post(
        f"/api/live/conversations/{talk}/messages", headers=broker[3],
        json={"text": text, "file_ids": [file["file_id"] for file in files]},
    )


def _on_disk(scheduler):
    return sorted(path.name for path in (scheduler.config.data_dir / "attachments").rglob("*") if path.is_file())


def _files(scheduler, turn):
    return [(item["name"], item["new"], item["show"]) for item in _payload(scheduler, turn).get("files") or []]


# --- the upload -----------------------------------------------------------------------------------------------------

def test_a_picture_is_one_by_its_content():
    assert picture_type(PNG) == "image/png" and picture_type(b"\xff\xd8\xff\xe0") == "image/jpeg"
    assert picture_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp" and picture_type(b"GIF89a") == "image/gif"
    assert picture_type(SVG) is picture_type(b"<!doctype html>") is picture_type(b"RIFF\0\0\0\0WAVE") is None


def test_a_name_loses_its_folders_and_what_cannot_be_seen():
    assert clean_name("..\\..\\a/b/错误 1.png") == "错误 1.png"
    assert clean_name("a\u202egnp.exe\n") == "agnp.exe" and clean_name("/") == "file"


async def test_only_a_picture_is_shown_and_everything_else_is_a_download(planner, broker):  # noqa: F811
    picture, vector = await _upload(broker, "../截图.txt", PNG), await _upload(broker, "logo.png", SVG)
    assert (picture["name"], picture["kind"], vector["kind"]) == ("截图.txt", "picture", "file")
    studio, operator = broker[1], broker[3]
    seen = await studio.get(f"/api/live/message-files/{picture['file_id']}", headers=operator)
    assert seen.content == PNG and seen.headers["content-type"] == "image/png"
    assert seen.headers["content-disposition"].startswith("inline")
    kept = await studio.get(f"/api/live/message-files/{vector['file_id']}", headers=operator)
    assert kept.headers["content-type"] == "application/octet-stream"
    assert kept.headers["content-disposition"].startswith("attachment")
    for answer in (seen, kept):
        assert answer.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in answer.headers["content-security-policy"] and "default-src 'none'" in answer.headers["content-security-policy"]
    assert (await studio.get(f"/api/live/message-files/{picture['file_id']}")).status_code == 401
    assert (await studio.get("/api/live/message-files/..%2f..%2fbroker.db", headers=operator)).status_code == 404


async def test_an_upload_is_measured_while_it_arrives_and_leaves_nothing_when_refused(planner, broker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(message_files, "FILE_LIMIT", 100)
    sent = []

    async def endless():
        while True:
            sent.append(1)
            yield b"x" * 60

    with pytest.raises(message_files.FileTooLarge):
        await planner.store_message_file(PROJECT, "big", endless())
    assert len(sent) == 2
    assert (await _upload(broker, "big", b"x" * 101)).status_code == 413
    assert (await _upload(broker, "none", b"")).status_code == 400
    assert (await _upload(broker, "a", b"x", project="nowhere")).status_code == 404

    async def broken():
        yield b"x"
        raise ConnectionError

    with pytest.raises(ConnectionError):
        await planner.store_message_file(PROJECT, "half", broken())
    assert _on_disk(planner) == [] and planner.storage.query_all("SELECT * FROM message_files") == []


async def test_what_was_not_sent_can_be_taken_out_and_goes_after_a_day(planner, broker):  # noqa: F811
    talk = _conversation(planner)
    out, left, sent = [await _upload(broker, name, PNG) for name in ("out", "left", "sent")]
    assert (await _send(broker, talk, "看", sent)).status_code == 200
    drop = lambda file: broker[1].delete(f"/api/live/message-files/{file['file_id']}", headers=broker[3])
    assert [(await drop(out)).status_code, (await drop(out)).status_code, (await drop(sent)).status_code] == [200, 404, 409]
    part = planner.config.data_dir / "attachments" / PROJECT / "file-x.part"
    part.write_bytes(b"x")
    assert planner.reap_unsent_files() == 0 and part.exists()
    old = time.time() - 2 * 24 * 3600
    os.utime(part, (old, old))
    assert planner.reap_unsent_files(datetime.now(timezone.utc) + timedelta(hours=25)) == 1
    assert _on_disk(planner) == [sent["file_id"]], "what was sent stays with its conversation"


# --- the message ----------------------------------------------------------------------------------------------------

async def test_a_message_of_files_alone_names_the_conversation_and_no_event_holds_the_content(planner, broker):  # noqa: F811
    talk = _conversation(planner)
    picture = await _upload(broker, "登录报错.png", PNG)
    answer = await _send(broker, talk, "  ", picture)
    assert answer.status_code == 200 and answer.json()["text"] == ""
    (card,) = planner.conversation_feed(talk)["cards"]
    assert (card["kind"], card["text"], card["attached"]) == ("operator_message", "", [picture])
    assert planner.get_conversation(talk)["title"] == "登录报错.png"
    events = json.dumps([planner.storage.loads(row["event_json"]) for row in planner.storage.query_all(
        "SELECT event_json FROM events WHERE event_type = 'brain.message' ORDER BY seq DESC LIMIT 1")], ensure_ascii=False)
    assert '"files": 1' in events and "登录报错" not in events and "what-the-screen" not in events


async def test_a_message_takes_its_files_whole_or_is_not_stored(planner, broker):  # noqa: F811
    talk, other = _conversation(planner), _conversation(planner)
    first, second = await _upload(broker, "1", PNG), await _upload(broker, "2", PNG)
    foreign = await _upload(broker, "3", PNG, project=OTHER)
    assert (await _send(broker, talk, "一", first)).status_code == 200
    for files in ((second, first), (second, foreign), (second, second), (second, {"file_id": "file-unknown"})):
        assert (await _send(broker, other, "二", *files)).status_code == 409
    assert (await _send(broker, other, "二", *[second] * (FILES_PER_MESSAGE + 1))).status_code == 400
    assert planner.conversation_feed(other)["cards"] == []
    assert (await _send(broker, other, "二", second)).status_code == 200


async def test_files_are_refused_with_the_reason_when_the_planner_cannot_get_them(planner, broker):  # noqa: F811
    talk = _conversation(planner)
    picture = await _upload(broker, "1.png", PNG)
    shown = lambda: next(b for b in planner.list_brains() if b["brain_id"] == BRAIN)["files"]
    assert shown() == {"state": "yes", "pictures": True}
    _worker_says(planner)
    assert shown()["state"] == "too_old"
    refused = await _send(broker, talk, "看", picture)
    assert refused.status_code == 409 and "too old" in refused.text
    _worker_says(planner, TURN_FILES_CAPABILITY)
    planner.set_brain_managed(BRAIN, enabled=False, workdir=None)
    assert shown()["state"] == "own_session"
    assert (await _send(broker, talk, "看", picture)).status_code == 409
    assert planner.conversation_feed(talk)["cards"] == []


@pytest.mark.parametrize("executor, known", [
    ({"model_hint": "gpt-5.6-codex"}, True), ({"model_hint": "deepseek-v4"}, False), ({"available_models": []}, False),
    ({"model_hint": "gpt-oss-120b"}, False),
    ({"executor_type": "claude_code", "available_models": ["fable", "opus", "sonnet", "haiku"]}, True),
    ({"executor_type": "claude_code", "available_models": ["opus", "haiku"], "model_hint": "opus"}, True),
    ({"executor_type": "claude_code", "available_models": ["glm-5"], "model_hint": "opus"}, False),
    ({"executor_type": "claude_code", "available_models": ["glm-5", "opus"]}, False),
    ({"executor_type": "agy", "available_models": ["gemini-3-pro"]}, False),
])
async def test_the_page_learns_whether_the_model_is_known_to_see_pictures(planner, executor, known):
    _worker_says(planner, TURN_FILES_CAPABILITY, **executor)
    assert planner.planner_files(BRAIN)["pictures"] is known


# --- the turn -------------------------------------------------------------------------------------------------------

async def test_a_session_gets_a_file_once_and_a_new_session_hears_of_it_again(planner, broker):  # noqa: F811
    talk = _conversation(planner)
    picture, text = await _upload(broker, "a.png", PNG), await _upload(broker, "app.log", b"line")
    await _send(broker, talk, "看看", picture, text)
    told = {"files_told": [picture["file_id"], text["file_id"]]}

    (turn,) = planner.schedule_brain_turns()
    assert _files(planner, turn) == [("a.png", True, True), ("app.log", True, False)]
    assert "what-the-screen" not in json.dumps(_payload(planner, turn))
    planner.get_worker_runtime_config("brain-node")
    planner.stop_conversation_turn(talk)
    planner.record_diagnostic_result(diag_id=turn["diag_id"], reporting_node_id="brain-node", result={
        "status": "PASSED", "turn_state": "STOPPED", "turn_detail": "", "session_id": "conv-a", **told})

    planner.post_conversation_message(talk, "再看")
    (turn,) = planner.schedule_brain_turns()
    assert _files(planner, turn) == [("a.png", True, True), ("app.log", True, False)], "the stopped turn may not have seen them"
    _finish(planner, turn, session_id="conv-a", **told)

    planner.post_conversation_message(talk, "好")
    (turn,) = planner.schedule_brain_turns()
    assert _files(planner, turn) == [("a.png", False, False), ("app.log", False, False)]
    _finish(planner, turn, session_id="conv-a", context_compacted=True)

    planner.post_conversation_message(talk, "好")
    (turn,) = planner.schedule_brain_turns()
    assert _files(planner, turn) == [("a.png", True, False), ("app.log", True, False)], "compacted: named again, not shown"
    _finish(planner, turn, session_id="conv-a", **told)

    with planner.storage.transaction() as conn:
        conn.execute("UPDATE conversations SET session_id = NULL WHERE conversation_id = ?", (talk,))
    planner.post_conversation_message(talk, "好")
    (turn,) = planner.schedule_brain_turns()
    assert _files(planner, turn) == [("a.png", True, False), ("app.log", True, False)]
    planner.get_worker_runtime_config("brain-node")
    planner.stop_conversation_turn(talk)
    planner.record_diagnostic_result(diag_id=turn["diag_id"], reporting_node_id="brain-node", result={
        "status": "PASSED", "turn_state": "STOPPED", "turn_detail": "", "session_id": "conv-b", **told})
    planner.post_conversation_message(talk, "好")
    (turn,) = planner.schedule_brain_turns()
    assert _payload(planner, turn)["session_id"] == "conv-b"
    assert _files(planner, turn) == [("a.png", True, False), ("app.log", True, False)], "the new session was stopped at once"


async def test_a_picture_is_only_named_when_a_turn_is_tried_again(planner, broker):  # noqa: F811
    talk = _conversation(planner)
    await _send(broker, talk, "看", await _upload(broker, "a.png", PNG))
    (turn,) = planner.schedule_brain_turns()
    _finish(planner, turn, ok=False, session_id="conv-a")
    (again,) = planner.schedule_brain_turns(now_ts=time.time() + 3600)
    assert _files(planner, again) == [("a.png", True, False)]


async def test_a_worker_that_went_back_to_an_old_version_gets_no_files_and_the_planner_knows(planner, broker):  # noqa: F811
    talk = _conversation(planner)
    await _send(broker, talk, "看", await _upload(broker, "a.png", PNG))
    _worker_says(planner)
    (turn,) = planner.schedule_brain_turns()
    payload = _payload(planner, turn)
    assert "files" not in payload and '["a.png"]' in payload["prompt"] and "too old" in payload["prompt"]


# --- the Worker -----------------------------------------------------------------------------------------------------

@pytest.fixture
def worker(planner, broker, tmp_path):  # noqa: F811
    """The planner's own Worker, paired, on the other end of the real routes."""
    def pair(node):
        keys = planner.pair_worker_node(pairing_token=planner.create_pairing_token(label=node)["pairing_token"], node_id=node)
        with planner.storage.transaction() as conn:  # the node registered before it was paired, so it was given another ID
            conn.execute("UPDATE node_credentials SET node_id = ? WHERE node_id = ?", (node, keys["node_id"]))
        return keys

    def daemon(node, keys):
        return WorkerDaemon(
            WorkerConfig(node_id=node, broker_url="http://broker", local_root=tmp_path / node,
                         worker_token_ref=f"literal:{keys['worker_token']}", hmac_secret_ref=f"literal:{keys['hmac_secret']}"),
            adapters={BRAIN: CodexCliAdapter(BRAIN)}, transport=httpx.ASGITransport(app=broker[0], client=("100.64.0.9", 40000)),
        )
    made = daemon("brain-node", pair("brain-node"))
    _worker_says(planner, TURN_FILES_CAPABILITY)
    made.stranger = daemon("other-node", pair("other-node"))
    return made


async def _running(planner, broker, *files):  # noqa: F811
    talk = _conversation(planner)
    await _send(broker, talk, "看", *files)
    (turn,) = planner.schedule_brain_turns()
    planner.get_worker_runtime_config("brain-node")
    return turn, _payload(planner, turn)["files"]


async def test_the_worker_of_the_running_turn_gets_its_files_and_nobody_else(planner, broker, worker):  # noqa: F811
    picture = await _upload(broker, "错误, 1:2.txt", PNG)
    unsent = await _upload(broker, "b", b"private")
    turn, items = await _running(planner, broker, picture)
    paths, came, missing = await turn_files.fetch_turn_files(worker, turn["diag_id"], BRAIN, items)
    path = paths[picture["file_id"]]
    assert path.read_bytes() == PNG and came == {picture["file_id"]} and missing == {}
    assert path.name == "错误_1_2.txt.png" and worker.config.local_root / "brain_files" / BRAIN in path.parents
    assert [p.name for p in path.parent.iterdir()] == [path.name], "nothing half is left"
    assert (await turn_files.fetch_turn_files(worker, turn["diag_id"], BRAIN, items))[1:] == (set(), {}), "it is here"

    refused = (await turn_files.fetch_turn_files(worker.stranger, turn["diag_id"], BRAIN, items))[2]
    assert refused == {picture["file_id"]: "HTTP 403"}
    other = {**items[0], "file_id": unsent["file_id"]}
    assert (await turn_files.fetch_turn_files(worker, turn["diag_id"], BRAIN, [other]))[2] == {unsent["file_id"]: "HTTP 404"}
    route = f"/api/v1/worker/diagnostics/{turn['diag_id']}/files/{picture['file_id']}"
    assert (await broker[2].get(route)).status_code == 401
    assert any(method == "GET" and pattern.fullmatch(route) for method, pattern in _NODE_CALLS)
    _finish(planner, turn, session_id="conv-a")
    shutil.rmtree(worker.config.local_root)
    assert (await turn_files.fetch_turn_files(worker, turn["diag_id"], BRAIN, items))[2] == {picture["file_id"]: "HTTP 404"}


async def test_a_file_that_is_not_what_was_sent_is_not_given_to_the_planner(planner, broker, worker):  # noqa: F811
    picture = await _upload(broker, "a.png", PNG)
    turn, items = await _running(planner, broker, picture)
    planner.message_file_path(planner.message_file(picture["file_id"])).write_bytes(PNG[:-1] + b"!")
    paths, _, missing = await turn_files.fetch_turn_files(worker, turn["diag_id"], BRAIN, items)
    assert paths == {} and missing == {picture["file_id"]: "it did not arrive whole"}
    said = turn_files.files_prompt(items, paths, missing, shown=True)
    assert "NOT here (it did not arrive whole)" in said and "attached to this prompt" not in said


async def test_the_turn_is_given_the_files_and_reports_which_it_was_told_of(planner, broker, worker, monkeypatch):  # noqa: F811
    picture, text = await _upload(broker, "a.png", PNG), await _upload(broker, "app.log", b"line")
    turn, _ = await _running(planner, broker, picture, text)
    ran = []

    async def prepare(diag_id, payload, adapter, transcript):
        return payload, ()

    async def cli(payload, adapter, **kwargs):
        ran.append((payload, kwargs))
        return {"turn_state": "IDLE", "turn_detail": "ok", "session_id": "conv-a"}

    monkeypatch.setattr(worker, "_prepare_turn", prepare)
    monkeypatch.setattr("ma_worker.diagnostics.run_brain_turn", cli)
    result = DiagnosticResult()
    diag = {**turn, "agent_id": BRAIN, "payload": _payload(planner, turn)}
    assert await worker._diag_brain_turn(diag, result)
    ((payload, given),) = ran
    (shown,) = given["pictures"]
    assert shown.read_bytes() == PNG and f"`{shown.as_posix()}` (it is attached to this prompt)" in payload["prompt"]
    assert "app.log" in payload["prompt"] and given["files"] in shown.parents and payload["earlier_files"] == ""
    assert result.extra["files_told"] == [picture["file_id"], text["file_id"]]


async def test_a_stop_ends_the_download(planner, broker, worker, monkeypatch):  # noqa: F811
    turn, _ = await _running(planner, broker, await _upload(broker, "a.png", PNG))
    fetching, cut = asyncio.Event(), []

    async def slow(*args):
        fetching.set()
        try:
            await asyncio.Event().wait()
        finally:
            cut.append(1)

    async def prepare(diag_id, payload, adapter, transcript):
        return payload, ()

    async def cli(payload, adapter, *, stop, **kwargs):
        assert stop.is_set()
        return {"turn_state": "STOPPED", "turn_detail": "", "session_id": None}

    monkeypatch.setattr(worker, "_prepare_turn", prepare)
    monkeypatch.setattr("ma_worker.diagnostics.fetch_turn_files", slow)
    monkeypatch.setattr("ma_worker.diagnostics.run_brain_turn", cli)
    result = DiagnosticResult()
    diag = {**turn, "agent_id": BRAIN, "payload": _payload(planner, turn)}
    running = asyncio.create_task(worker._diag_brain_turn(diag, result))
    await fetching.wait()
    worker._turn_stops[turn["diag_id"]].set()
    assert await asyncio.wait_for(running, 10) and cut == [1]
    assert result.extra["turn_state"] == "STOPPED" and "files_told" not in result.extra


@pytest.mark.parametrize("name, media_type, wanted", [
    ("CON.png", "image/png", "_CON.png"), ("图 1.JPEG", "image/jpeg", "图_1.JPEG"), ("..", "application/octet-stream", "file"),
    ("-rf.log", "application/octet-stream", "rf.log"), ("a" * 300 + ".txt", "application/octet-stream", "a" * 60 + ".txt"),
])
def test_a_file_gets_a_name_that_every_system_takes(name, media_type, wanted):
    assert turn_files.local_name({"name": name, "media_type": media_type}) == wanted


def test_files_that_no_turn_listed_for_a_week_are_deleted(tmp_path):
    for name, days in (("old", 8), ("new", 6)):
        folder = turn_files.files_dir(tmp_path, BRAIN) / name
        folder.mkdir(parents=True)
        (folder / "a.png").write_bytes(PNG)
        at = time.time() - days * 24 * 3600
        os.utime(folder, (at, at))
    turn_files.drop_old_files(tmp_path)
    assert [folder.name for folder in turn_files.files_dir(tmp_path, BRAIN).iterdir()] == ["new"]


@pytest.mark.parametrize("cli", ["codex", "claude_code", "agy"])
async def test_each_cli_gets_the_files_in_its_own_way(tmp_path, cli):
    script, folder = tmp_path / "cli", tmp_path / "files"
    script.write_text("import json, sys\nprint(json.dumps({'args': sys.argv[1:]}))\n", encoding="utf-8")
    picture = folder / "file-1" / "a,b.png"
    adapter = {"codex": lambda: CodexCliAdapter("p", codex_bin=str(script)), "agy": lambda: AgyCliOrSdkAdapter("p", agy_bin=str(script)),
               "claude_code": lambda: ClaudeCodeCliAdapter("p", claude_bin=str(script))}[cli]()
    seen = []
    build = brain_turns.turn_command

    def spy(*args, **kwargs):
        seen.append(build(*args, **kwargs)[0])
        return build(*args, **kwargs)

    with python_cli(script), pytest.MonkeyPatch.context() as patch:
        patch.setattr(brain_turns, "turn_command", spy)
        await brain_turns.run_brain_turn(
            {"brain_id": BRAIN, "cli": cli, "workdir": str(tmp_path), "prompt": "go", "timeout_sec": 30, "session_id": "sess-1"},
            adapter, local_root=tmp_path / "worker", pictures=(picture,), files=folder,
        )
    command = seen[0]
    if cli == "codex":
        assert command.index(f"--image={picture}") > command.index("resume")
    elif cli == "agy":
        assert str(folder) in command[command.index("--add-dir") + 1:]
    else:
        assert not any(str(folder) in str(arg) for arg in command), "Claude Code reads it by its path"


def test_every_worker_says_that_it_gets_files():
    assert TURN_FILES_CAPABILITY in WORKER_CAPABILITIES and TURN_FILES_CAPABILITY in CAPABILITIES
