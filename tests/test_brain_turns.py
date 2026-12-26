"""Managed Brain prompts on the Broker and Worker turns through fake CLIs and real adapters."""

import json
import os
import sys
import time
import tomllib
from pathlib import Path

import pytest

from helpers import NO_GAPS, make_report, python_cli, sample_task
from ma_brain import mcp_server
from ma_broker.scheduling.brain_turns import OPERATOR_WORDS, OWN_WORK_WAITS, WHEN_TO_SPEAK, brain_turn_prompt
from ma_broker.scheduling.common import ACTIONABLE_EVENT_TYPES
from ma_core.config import utc_now_iso
from ma_core.messages import use_lang
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.adapters.dsh_adapter import DshAdapter
from ma_worker.brain_provision import store_brain_token
from ma_worker.brain_turns import run_brain_turn
from test_brains import OTHER, PROJECT, create_brain
from test_brains import broker  # noqa: F401


pytestmark = pytest.mark.anyio
BRAIN = "planner-t"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("message_text", ['请确认进度\n"需要帮助吗？"', "进" * 1000 + "超出上限"], ids=["multiline", "long"])
async def test_operator_can_receive_a_reply_using_the_message_in_the_turn_prompt(broker, tmp_path, message_text):
    app, studio, _, operator = broker
    scheduler = app.state.scheduler
    token = await create_brain(studio, operator, BRAIN, [PROJECT])
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "brain-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": BRAIN, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }],
    })
    scheduler.set_brain_managed(BRAIN, enabled=True, workdir=str(tmp_path))

    messages_url = f"/api/live/brains/{BRAIN}/messages"
    sent = await studio.post(messages_url, headers=operator, json={"project_id": PROJECT, "text": message_text})
    assert sent.status_code == 200, sent.text
    (turn,) = scheduler.schedule_brain_turns()
    payload = scheduler.get_diagnostic(turn["diag_id"])["payload"]
    lines = payload["prompt"].splitlines()
    (event_index,) = [i for i, line in enumerate(lines) if line.startswith("- #") and " brain.message " in line]
    message = json.loads(lines[event_index + 1])
    assert message["message_id"] == sent.json()["message_id"]
    assert message["text"] == message_text[:1000]

    mcp = mcp_server.create_mcp_server(mcp_server.BrokerBrainClient(scheduler=scheduler, token=token))
    waited = await mcp.call_tool("await_events", {
        "project_id": PROJECT, "after_event_seq": payload["last_event_seq"], "timeout_sec": 0,
    })
    assert not waited.is_error
    assert waited.structured_content["events"] == []
    reply = await mcp.call_tool("reply_to_operator", {
        "project_id": PROJECT, "text": "已收到", "in_reply_to": message["message_id"],
    })
    assert not reply.is_error
    history = await studio.get(messages_url, headers=operator)
    assert history.json()["messages"] == [sent.json(), reply.structured_content]
    assert reply.structured_content["in_reply_to"] == sent.json()["message_id"]


def test_turn_prompt_includes_planning_goals_and_rejection_feedback():
    events = [
        {"seq": 1, "event_type": "run.planning_requested", "run_id": "plan", "summary": "Planning requested",
         "payload": {"run_id": "plan", "owner_brain_id": BRAIN, "goal": "Verify recovery after a restart"}},
        {"seq": 2, "event_type": "run.dag_rejected", "run_id": "revise", "summary": "DAG rejected",
         "payload": {"feedback": "Add a separate verification task"}},
    ]
    lines = brain_turn_prompt([PROJECT], events, 2, wake=False).splitlines()
    details = [json.loads(line) for line in lines if line.startswith("  {")]
    assert details == [{"goal": "Verify recovery after a restart"}, {"feedback": "Add a separate verification task"}]


def test_turn_prompt_names_the_project_the_turn_is_about_and_asks_for_a_short_end():
    """A status question about one project read every project's snapshot; and a turn's last words, which reach the
    chat, repeated the reply it had just sent."""
    one = brain_turn_prompt([PROJECT], [], 7, wake=True, turn_project=PROJECT)
    assert "Call get_project_snapshot first. Then act" in one  # one project: nothing to choose
    several = brain_turn_prompt([PROJECT, "other"], [], 7, wake=True, conversation_id="conv-1", turn_project="other")
    assert "Call get_project_snapshot for other first" in several
    unknown = brain_turn_prompt([PROJECT, "other"], [], 7, wake=True, turn_project="gone")
    assert "Call get_project_snapshot first. Then act" in unknown  # never a project the Brain does not hold
    for prompt in (one, several, unknown):
        assert prompt.splitlines()[-1].endswith("end with one short line and do not repeat it.")


def test_a_turn_says_how_to_write_to_the_operator_and_what_waits_for_them():
    """After an event turn planners answered a Chinese user in English and in this system's own terms, and tried to
    accept their own agent's work, which the Broker refuses."""
    for prompt in (brain_turn_prompt([PROJECT], [], 7, wake=True), brain_turn_prompt([PROJECT], [], 7, wake=False, direct=True),
                   brain_turn_prompt([PROJECT], [], 7, wake=True, conversation_id="conv-1", chat="propose")):
        assert OPERATOR_WORDS in prompt.splitlines() and OWN_WORK_WAITS not in prompt
        assert (WHEN_TO_SPEAK in prompt) == ("directly to the agents" not in prompt), "a direct task gets no report"
    assert OWN_WORK_WAITS in brain_turn_prompt([PROJECT], [], 7, wake=True, own_work_waits=True).splitlines()


async def test_a_turn_knows_whether_its_own_agents_work_waits_for_the_operator(broker, tmp_path, monkeypatch):
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    monkeypatch.setattr(scheduler, "_queue_brain_quota_refreshes", lambda *_, **__: ([], []))  # no reading to wait for

    def waits():
        with scheduler.storage.transaction() as conn:
            brain = dict(conn.execute("SELECT * FROM brains WHERE brain_id = ?", (BRAIN,)).fetchone())
            return scheduler._own_work_waits_in_tx(conn, brain, [PROJECT])

    scheduler.set_topology_policy(PROJECT, {
        "brain_dispatch": {BRAIN: ["other"]}, "agent_access": {BRAIN: {"directory_permission": "worktree-rw"}}})
    assert not waits()  # it may only give work to others
    scheduler.update_brain_config(BRAIN, allow_self_edit=True)
    assert waits()
    scheduler.post_operator_message(BRAIN, PROJECT, "Do it")
    (turn,) = scheduler.schedule_brain_turns()
    assert OWN_WORK_WAITS in _payload(scheduler, turn)["prompt"]
    scheduler.update_brain_config(BRAIN, self_approve_after_review=True)
    assert not waits()  # another agent's review is the way there
    scheduler.update_brain_config(BRAIN, self_approve_after_review=False, allow_self_approve=True)
    assert not waits()


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    script = tmp_path / "fake-cli"
    script.write_text('''
import json
import os
import sys
import time
from pathlib import Path

root = Path(os.environ["FAKE_TURN_STATE"])
state = json.loads((root / "responses.json").read_text())
stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps({"args": sys.argv[1:], "cwd": os.getcwd(), "stdin": stdin,
                         "advisor_off": os.environ.get("CLAUDE_CODE_DISABLE_ADVISOR_TOOL")}) + "\\n")
time.sleep(state.get("sleep", 0))
for line in state.get("lines", []):
    print(line, flush=True)
sys.exit(state.get("code", 0))
''', encoding="utf-8")
    monkeypatch.setenv("FAKE_TURN_STATE", str(tmp_path))
    workdir = tmp_path / "brain dir"
    workdir.mkdir()

    def respond(**state):
        (tmp_path / "responses.json").write_text(json.dumps(state))

    def calls():
        path = tmp_path / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    async def turn(adapter, cli, review_dirs=(), **fields):
        payload = {"brain_id": BRAIN, "cli": cli, "workdir": str(workdir), "prompt": "handle #7", "timeout_sec": 30,
                   **fields}
        return await run_brain_turn(payload, adapter, local_root=tmp_path / "worker", review_dirs=review_dirs)

    respond()
    with python_cli(script):
        yield script, workdir, respond, calls, turn


async def test_codex_first_turn_opens_a_read_only_session(fake_cli):
    script, workdir, respond, calls, turn = fake_cli
    respond(lines=[json.dumps({"type": "thread.started", "thread_id": "thread-1"}), json.dumps({"type": "turn.completed"})])
    result = await turn(CodexCliAdapter(BRAIN, codex_bin=str(script)), "codex")
    assert result == {"turn_state": "IDLE", "turn_detail": "Brain turn finished", "session_id": "thread-1"}
    (call,) = calls()
    assert call["args"][:3] == ["exec", "--skip-git-repo-check", "-c"]
    assert not any("command=" in arg for arg in call["args"])  # set up by hand: its own configuration has the server
    assert 'mcp_servers.ma-broker.default_tools_approval_mode="approve"' in call["args"]
    assert call["args"][call["args"].index("--sandbox") + 1] == "read-only"
    assert call["args"][call["args"].index("-C") + 1] == str(workdir)
    assert "resume" not in call["args"]
    assert (call["cwd"], call["stdin"]) == (str(workdir), "handle #7")


async def test_codex_later_turn_resumes_the_session(fake_cli):
    script, _, respond, calls, turn = fake_cli
    respond(lines=[json.dumps({"type": "thread.started", "thread_id": "thread-1"})])
    result = await turn(CodexCliAdapter(BRAIN, codex_bin=str(script)), "codex", session_id="thread-1")
    assert result["turn_state"] == "IDLE"
    (call,) = calls()
    assert call["args"][:5] == [
        "exec", "resume", "--skip-git-repo-check", "-c", 'mcp_servers.ma-broker.default_tools_approval_mode="approve"',
    ]
    assert call["args"][-2:] == ["thread-1", "-"]
    assert 'sandbox_mode="read-only"' in call["args"]
    assert call["stdin"] == "handle #7"


@pytest.mark.parametrize("session_id", ["", "thread-1"])
async def test_codex_turn_brings_its_own_server_whatever_codex_reads_from_the_directory(fake_cli, tmp_path, session_id):
    """B176: Codex ignores the project configuration of a directory the user has not trusted."""
    script, _, _, calls, turn = fake_cli
    token = store_brain_token(tmp_path / "worker", BRAIN, "secret-token")
    await turn(CodexCliAdapter(BRAIN, codex_bin=str(script)), "codex", session_id=session_id, broker_url="http://b:1")
    (call,) = calls()
    given = [value for flag, value in zip(call["args"], call["args"][1:]) if flag == "-c"]
    server = tomllib.loads("\n".join(v for v in given if v.startswith("mcp_servers.")))["mcp_servers"]["ma-broker"]
    assert server["command"] == sys.executable and server["args"][-2:] == ["--brain-token-ref", f"file:{token}"]
    assert "http://b:1" in server["args"] and server["env"]["PYTHONPATH"]
    assert server["default_tools_approval_mode"] == "approve" and server["tool_timeout_sec"] == 330
    assert "secret-token" not in json.dumps(call)


async def test_a_failed_turn_shows_the_last_line_even_after_long_warnings(fake_cli):
    script, _, respond, _, turn = fake_cli
    respond(lines=["warning: " + "w" * 400, "Not inside a trusted directory"], code=1)
    result = await turn(CodexCliAdapter(BRAIN, codex_bin=str(script)), "codex")
    assert result["turn_detail"].startswith("codex exited with code 1: …")
    assert result["turn_detail"].endswith("Not inside a trusted directory") and len(result["turn_detail"]) <= 300


def _claude_retry(attempt, status):
    return json.dumps({"type": "system", "subtype": "api_retry", "attempt": attempt, "max_retries": 10,
                       "error_status": status, "error": "authentication_failed"})


# The Claude Code lines were recorded with 2.1.358 against a stand-in that answers 401 and 403, and without a sign-in.
_CLAUDE_REFUSED = [
    json.dumps({"type": "assistant", "error": "authentication_failed", "is_api_error_message": True,
                "message": {"content": [{"type": "text", "text": "API Error: 403 Request not allowed"}]}}),
    json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 403 Request not allowed"}),
]


@pytest.mark.parametrize("cli, lines, code, sign_in", [
    ("claude_code", _CLAUDE_REFUSED, 1, True),
    ("claude_code", [_claude_retry(n, 401) for n in range(1, 11)], 1, True),
    ("claude_code", [_claude_retry(1, 401), json.dumps({"type": "result", "result": "ok"})], 0, None),  # renewed by itself
    ("claude_code", [_claude_retry(n, 529) for n in range(1, 11)], 1, None),
    ("codex", [json.dumps({"type": "error", "message": "unexpected status 401 Unauthorized: Missing bearer"})], 1, True),
    ("codex", ["Not logged in"], 1, True),
    ("codex", ["error: test_login expects 'authentication failed' " + "x" * 300], 1, None),  # a program's own output
    ("codex", ["stream disconnected"], 1, None),
], ids=["claude-403", "claude-401", "claude-renewed", "claude-busy", "codex-401", "codex-signed-out", "codex-long", "codex-other"])
async def test_a_turn_reports_that_its_sign_in_was_not_accepted(fake_cli, cli, lines, code, sign_in):
    script, _, respond, _, turn = fake_cli
    adapter = (CodexCliAdapter(BRAIN, codex_bin=str(script)) if cli == "codex"
               else ClaudeCodeCliAdapter(BRAIN, claude_bin=str(script)))
    respond(lines=lines, code=code)
    result = await turn(adapter, cli)
    assert (result["turn_state"], result.get("sign_in")) == ("FAILED" if code else "IDLE", sign_in)


async def test_agy_turn_resumes_with_the_prompt_argument(fake_cli):
    script, _, respond, calls, turn = fake_cli
    respond(lines=[json.dumps({"event": "init", "conversation_id": "conv-9"}), json.dumps({"event": "result"})])
    result = await turn(AgyCliOrSdkAdapter(BRAIN, agy_bin=str(script)), "agy", session_id="conv-1")
    assert (result["turn_state"], result["session_id"]) == ("IDLE", "conv-9")
    (call,) = calls()
    assert call["args"][:2] == ["-p", "handle #7"]
    assert call["args"][call["args"].index("--resume") + 1] == "conv-1"
    assert call["args"][call["args"].index("--mode") + 1] == "plan"


@pytest.mark.parametrize("session_id", [None, "conv-1"])
async def test_agy_turn_may_use_mcp_tools_and_read_what_was_prepared_but_run_no_command(fake_cli, tmp_path, session_id):
    script, _, _, calls, turn = fake_cli
    prepared = (tmp_path / "copy", tmp_path / "review files")
    await turn(AgyCliOrSdkAdapter(BRAIN, agy_bin=str(script)), "agy", session_id=session_id, review_dirs=prepared)
    (call,) = calls()
    args = call["args"]
    assert json.loads(args[args.index("--settings") + 1]) == {
        "permissions": {"allow": ["mcp(ma-env/*)", "mcp(ma-broker/*)"]},
    }
    assert "--sandbox" in args
    assert [args[at + 1] for at, arg in enumerate(args) if arg == "--add-dir"] == [str(path) for path in prepared]


_AGY_DENIED_LINE = (
    'jetski: no output produced — a tool required the "mcp" permission that headless mode cannot prompt for, so it was '
    "auto-denied. To allow it, rerun with --dangerously-skip-permissions."
)


def _agy_result(**result):
    return json.dumps({"event": "result", "result": {"status": "SUCCESS", **result}})


def _agy_step(index, kind, state="DONE", **fields):
    return json.dumps({"event": "step_update", "step_update": {
        "step_index": index, "step_type": kind, "state": state, **fields,
    }})


# Recorded with agy 1.6.1: the text before the refused command is the whole `response`, and no notice follows.
_AGY_SPOKE_THEN_REFUSED = [
    _agy_step(5, "user_input"),
    _agy_step(6, "system_message"),
    _agy_step(7, "agent_response", "ACTIVE", text_delta="I will try it now."),
    _agy_step(7, "agent_response", text_delta="\n"),
    _agy_step(8, "tool", "ACTIVE", tool_name="run_command"),
    _agy_step(8, "tool", tool_name="run_command"),
]
_AGY_COMMAND_REFUSED = [{"action": "command", "display_name": "Bash"}]


@pytest.mark.parametrize("lines, code, permission", [
    ([*_AGY_SPOKE_THEN_REFUSED, _agy_result(response="I will try it now.\n", denied_actions=_AGY_COMMAND_REFUSED)],
     0, "command"),
    ([_agy_result(response=""), _AGY_DENIED_LINE], 0, "mcp"),
    ([_agy_result(response="", denied_actions=[{"action": "write_file"}])], 0, "write_file"),
    ([_AGY_DENIED_LINE], 1, "mcp"),
], ids=["spoke-first", "notice", "denied-actions", "nonzero-exit"])
async def test_agy_turn_stopped_by_a_refusal_fails_and_names_the_permission(fake_cli, lines, code, permission):
    script, _, respond, _, turn = fake_cli
    respond(lines=lines, code=code)
    result = await turn(AgyCliOrSdkAdapter(BRAIN, agy_bin=str(script)), "agy")
    assert result["turn_state"] == "FAILED"
    assert f"denied permission for: {permission}" in result["turn_detail"]
    assert "--dangerously-skip-permissions" not in json.dumps(result)


@pytest.mark.parametrize("before", [[], [
    *_AGY_SPOKE_THEN_REFUSED,
    _agy_step(9, "agent_response", "ACTIVE", text_delta="完成"),
    _agy_step(8, "tool", tool_name="run_command"),  # a late update of the refused step, not a new one
    _agy_step(10, "system_message"),
]], ids=["result-only", "steps"])
async def test_agy_turn_that_answers_after_a_refusal_finishes_with_a_step_about_it(fake_cli, before):
    script, _, respond, _, turn = fake_cli
    respond(lines=[*before, _agy_result(response="完成", denied_actions=_AGY_COMMAND_REFUSED * 2)])
    result = await turn(AgyCliOrSdkAdapter(BRAIN, agy_bin=str(script)), "agy")
    assert (result["turn_state"], result["turn_reply"]) == ("IDLE", "完成")
    assert result["turn_steps"][-1] == "⚠️ AGY was denied permission for: command"


@pytest.mark.parametrize("cli, line", [
    ("agy", _agy_result(response=_AGY_DENIED_LINE)),
    ("agy", _agy_result(response=_AGY_DENIED_LINE)[:-1]),  # cut off: still not a line of AGY's own
    ("codex", _AGY_DENIED_LINE),
    ("agy", _agy_result(response="", denied_actions="mcp")),
    ("agy", _agy_result(response="", denied_actions=["mcp", {}, {"action": []}])),
], ids=["answer", "cut-answer", "codex", "not-a-list", "bad-items"])
async def test_only_a_readable_agy_refusal_counts(fake_cli, cli, line):
    script, _, respond, _, turn = fake_cli
    adapter = (CodexCliAdapter(BRAIN, codex_bin=str(script)) if cli == "codex"
               else AgyCliOrSdkAdapter(BRAIN, agy_bin=str(script)))
    respond(lines=[line])
    result = await turn(adapter, cli)
    assert result["turn_state"] == "IDLE" and "turn_steps" not in result


_TURN_STREAMS = {
    "codex": [
        {"type": "thread.started", "thread_id": "t-1"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "先看快照"}},
        {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "ma-broker", "tool": "get_project_snapshot"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "派了 2 个任务\n见批次"}},
        {"type": "turn.completed"},
    ],
    "claude_code": [
        {"type": "system", "subtype": "init", "session_id": "c-1"},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "先看快照"},
            {"type": "tool_use", "id": "u1", "name": "mcp__ma-broker__get_project_snapshot", "input": {}},
        ]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u1"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "派了 2 个任务\n见批次"}]}},
        {"type": "result", "subtype": "success", "result": "派了 2 个任务\n见批次", "session_id": "c-1"},
    ],
    "agy": [
        {"event": "init", "conversation_id": "a-1"},
        {"event": "step_update", "step_update": {"step_index": 0, "step_type": "agent_response", "text_delta": "先看"}},
        {"event": "step_update", "step_update": {"step_index": 0, "step_type": "agent_response", "text_delta": "快照"}},
        {"event": "step_update", "step_update": {"step_index": 1, "step_type": "mcp", "state": "ACTIVE",
                                                 "tool_name": "ma-broker.get_project_snapshot"}},
        {"event": "step_update", "step_update": {"step_index": 1, "step_type": "mcp", "state": "DONE",
                                                 "tool_name": "ma-broker.get_project_snapshot"}},
        {"event": "step_update", "step_update": {"step_index": 2, "step_type": "agent_response",
                                                 "text_delta": "派了 2 个任务\n见批次"}},
        # A line the parser cannot read is skipped, never failing the turn.
        {"event": "step_update", "step_update": {"step_index": 3, "step_type": "mcp", "state": "DONE", "tool_call": "?"}},
        {"event": "result", "result": {"status": "DONE", "response": "派了 2 个任务\n见批次"}},
    ],
    "dsh": [  # recorded from dsh 0.3.0-rc.4 with a stand-in for DeepSeek's API
        {"type": "session", "sessionId": "session-1", "cwd": "/w"},
        {"type": "text", "text": "先看快照"},
        {"type": "tool_call", "callId": "toolu_1", "tool": "mcp__ma-broker__get_project_snapshot", "input": {"project_id": "shop"}},
        {"type": "tool_result", "callId": "toolu_1", "status": "completed", "result": "{}"},
        {"type": "text", "text": "派了 2 个任务\n见批次"},
        {"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}},
        {"type": "final", "sessionId": "session-1", "reason": {"kind": "completed"}, "text": "派了 2 个任务\n见批次"},
    ],
}


@pytest.mark.parametrize("cli", sorted(_TURN_STREAMS))
async def test_a_turn_reports_its_last_message_with_the_steps_before_it(fake_cli, tmp_path, cli):
    """F55: the turn's last message is its reply; earlier messages and tool calls are its steps, one line each."""
    script, _, respond, _, turn = fake_cli
    adapter = {"codex": CodexCliAdapter(BRAIN, codex_bin=str(script)),
               "claude_code": ClaudeCodeCliAdapter(BRAIN, claude_bin=str(script)),
               "agy": AgyCliOrSdkAdapter(BRAIN, agy_bin=str(script)),
               "dsh": DshAdapter(BRAIN, dsh_bin=str(script))}[cli]
    if cli == "dsh":
        store_brain_token(tmp_path / "worker", BRAIN, "secret-token")
    respond(lines=[json.dumps(evt) for evt in _TURN_STREAMS[cli]])
    result = await turn(adapter, cli)
    tool = "🔧 ma-broker.get_project_snapshot" if cli == "agy" else "🔧 MCP `ma-broker.get_project_snapshot`"
    assert (result["turn_state"], result["turn_reply"]) == ("IDLE", "派了 2 个任务\n见批次")
    assert (result["turn_steps"], result["turn_step_count"]) == (["💬 先看快照", tool], 2)

    respond(lines=[json.dumps(evt) for evt in _TURN_STREAMS[cli][:2]], code=1)
    failed = await turn(adapter, cli)
    assert failed["turn_state"] == "FAILED" and "turn_reply" not in failed, "only a finished turn has a reply"


@pytest.mark.parametrize("cli, set_by_user, expected", [("claude_code", None, "1"), ("claude_code", "0", "0"), ("codex", None, None)])
async def test_a_claude_planner_runs_without_the_advisor_unless_the_environment_says_otherwise(
    fake_cli, tmp_path, monkeypatch, cli, set_by_user, expected,
):
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", raising=False)
    if set_by_user is not None:
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", set_by_user)
    script, _, _, calls, turn = fake_cli
    await turn(ClaudeCodeCliAdapter(BRAIN, claude_bin=str(script)) if cli == "claude_code" else CodexCliAdapter(BRAIN, codex_bin=str(script)), cli)
    assert calls()[-1]["advisor_off"] == expected


def test_a_turn_report_keeps_one_line_steps_the_last_ones_and_a_reply_cut_like_a_card():
    from ma_worker.brain_turns import TURN_REPLY_LIMIT, TURN_STEPS_KEPT, TurnTranscript

    transcript = TurnTranscript()
    for index in range(TURN_STEPS_KEPT + 5):
        transcript.step(f"🔧 `{index}`\n" + "x" * 200)
    transcript.say("长" * (TURN_REPLY_LIMIT + 500))
    fields = transcript.fields(finished=True)
    assert len(fields["turn_reply"]) == TURN_REPLY_LIMIT and fields["turn_reply"].endswith("…")
    assert (fields["turn_step_count"], len(fields["turn_steps"])) == (TURN_STEPS_KEPT + 5, TURN_STEPS_KEPT)
    assert fields["turn_steps"][0].startswith("🔧 `5` x") and {len(step) for step in fields["turn_steps"]} == {160}


@pytest.mark.parametrize("session_id", [None, "claude-1"])
async def test_claude_turn_uses_scoped_mcp_and_resumes_only_when_given_a_session(fake_cli, session_id):
    script, workdir, respond, calls, turn = fake_cli
    token_file = store_brain_token(workdir.parent / "worker", BRAIN, "test-only-brain-token")
    respond(lines=[json.dumps({"type": "system", "subtype": "init", "session_id": "claude-1"}),
                   json.dumps({"type": "result", "subtype": "success"})])
    adapter = ClaudeCodeCliAdapter(BRAIN, claude_bin=str(script), model_hint="sonnet", reasoning_effort="high")
    result = await turn(adapter, "claude_code", session_id=session_id, broker_url="http://broker")
    assert (result["turn_state"], result["session_id"]) == ("IDLE", "claude-1")
    (call,) = calls()
    args = call["args"]
    assert args[:4] == ["-p", "--output-format", "stream-json", "--verbose"]
    assert "--bg" not in args and "--strict-mcp-config" in args
    config = workdir / ".mcp.json"
    assert args[args.index("--mcp-config") + 1] == str(config)
    shared = json.loads(config.read_text())["mcpServers"]["ma-broker"]
    assert f"file:{token_file}" in shared["args"]
    # The turn's own copy, named after the project's, keeps the planner's tools out of the tool search; other sessions
    # in this directory read the project's file and must not get twenty tool definitions up front.
    own = json.loads(Path(args[args.index("--mcp-config") + 2]).read_text())
    assert own == {"mcpServers": {"ma-broker": {**shared, "alwaysLoad": True}}} and "alwaysLoad" not in shared
    assert args[args.index("--permission-mode") + 1] == "dontAsk"
    assert args[args.index("--allowedTools") + 1] == "mcp__ma-broker"
    assert args[args.index("--disallowedTools") + 1:][:3] == ["Edit", "Write", "NotebookEdit"]
    assert args[args.index("--model") + 1] == "sonnet"
    assert args[args.index("--effort") + 1] == "high"
    if session_id:
        assert args[args.index("--resume") + 1] == session_id
    else:
        assert "--resume" not in args
    assert call["stdin"] == "handle #7"


@pytest.fixture
def dsh_turn(fake_cli, tmp_path, monkeypatch):
    script, _, respond, _, turn = fake_cli
    for name in [n for n in os.environ if n.startswith("DEEPSEEK_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh-home"))
    token = store_brain_token(tmp_path / "worker", BRAIN, "secret-token")

    async def run(lines, code=0, **fields):
        respond(lines=[line if isinstance(line, str) else json.dumps(line) for line in lines], code=code)
        return await turn(DshAdapter(BRAIN, dsh_bin=str(script)), "dsh", broker_url="http://b:1", **fields)

    return token, run


@pytest.mark.parametrize("session_id", ["", "session-1"])
async def test_a_deepseek_harness_turn_is_read_only_and_brings_its_own_server(fake_cli, tmp_path, dsh_turn, session_id):
    token, run = dsh_turn
    result = await run(_TURN_STREAMS["dsh"], session_id=session_id)
    assert (result["turn_state"], result["session_id"]) == ("IDLE", "session-1")
    (call,) = fake_cli[3]()
    overlay = tmp_path / "worker" / "brain_turns" / BRAIN / "dsh-overlay.json"
    assert call["args"] == [
        "--profile", "headless", "--patch", str(overlay.resolve()), "--json", "--permission-mode", "read-only",
        "--approval-policy", "never", *(["--session-id", session_id] if session_id else []), "-",
    ]
    assert call["stdin"] == "handle #7"
    rows = json.loads(overlay.read_text(encoding="utf-8"))
    ((server,),) = [row["insert"] for row in rows if "insert" in row]
    config = server["config"]
    assert config["command"] == sys.executable and config["args"][-2:] == ["--brain-token-ref", f"file:{token}"]
    assert "http://b:1" in config["args"] and config["env"]["PYTHONPATH"]
    assert config["toolCallTimeoutMs"] == 330_000  # longer than the longest wait for events
    # Agents of its own would use the account without showing in any usage it reports.
    off = {row["id"] for row in rows if row.get("disabled")}
    assert {"tool-subagent", "tool-subagent-fork", "tool-workflow"} <= off
    assert "secret-token" not in json.dumps(call) + overlay.read_text(encoding="utf-8")


async def test_a_deepseek_harness_turn_reports_its_tokens_and_a_compaction(dsh_turn):
    _, run = dsh_turn

    def step(read, cached):
        return {"type": "status", "phase": "step_end", "usage": {
            "inputTokens": read, "outputTokens": 5, "cacheReadTokens": cached, "cacheWriteTokens": 100}}

    final = _TURN_STREAMS["dsh"][-1]
    result = await run([step(1000, 70000), step(2000, 71000), final])
    assert (result["context_start_tokens"], result["context_tokens"]) == (71100, 73100)
    assert result["turn_usage"] == {"input_tokens": 3000, "cache_read_tokens": 141000, "cache_write_tokens": 200, "output_tokens": 10, "num_turns": 1}
    assert "context_compacted" not in result
    assert (await run([step(1000, 70000), step(9000, 0), final]))["context_compacted"] is True


@pytest.mark.parametrize("lines, detail", [
    (["dsh: warning: 1 entry did not activate", "mcp-ma-broker (@deepseek-ai/dsh-mcp-client): Error: mcp-client(ma-broker): "
      "initial connection or tool synchronization failed", *_TURN_STREAMS["dsh"]], "ma-broker"),
    ([{"type": "final", "sessionId": "session-1", "text": "", "reason": {
        "kind": "error", "error": {"message": "Insufficient Balance", "code": "QUOTA", "status": 402}}}], "Top it up"),
    ([{"type": "final", "sessionId": "session-1", "text": "", "reason": {
        "kind": "error", "error": {"message": "bad key", "code": "AUTH", "status": 401}}}], "dsh web"),
    ([{"type": "tool_result", "callId": "c", "status": "error", "result": "Error: no sandbox backend is usable",
       "error": {"name": "SandboxUnavailableError", "code": "SANDBOX_UNAVAILABLE"}}, _TURN_STREAMS["dsh"][-1]], "let another agent plan"),
], ids=["no tools", "balance", "login", "sandbox"])
async def test_a_deepseek_harness_turn_that_could_not_work_fails_and_says_why(dsh_turn, lines, detail):
    """Without its tools or its shell the harness goes on and ends as completed; a balance has no reset to wait for."""
    _, run = dsh_turn
    result = await run(lines)
    assert result["turn_state"] == "FAILED" and detail in result["turn_detail"]
    assert "quota" not in result and "turn_reply" not in result


async def test_a_deepseek_harness_turn_whose_session_is_gone_goes_on_in_a_new_one(fake_cli, tmp_path, dsh_turn):
    """Otherwise every later turn would fail on the same session until the operator resets it."""
    script, _, _, calls, _ = fake_cli
    gone = {"type": "error", "message": 'session "session-0" does not exist; omit --session-id to start a new Session'}
    script.write_text(script.read_text(encoding="utf-8").replace(
        'for line in state.get("lines", []):',
        f"if '--session-id' in sys.argv:\n    print({json.dumps(gone)!r})\n    sys.exit(1)\nfor line in state.get(\"lines\", []):",
    ), encoding="utf-8")
    result = await dsh_turn[1](_TURN_STREAMS["dsh"], session_id="session-0")
    assert (result["turn_state"], result["session_id"]) == ("IDLE", "session-1")
    assert [("--session-id" in call["args"], call["stdin"]) for call in calls()] == [(True, "handle #7"), (False, "handle #7")]
    assert result["context_compacted"] is True  # so the Broker gives the new session the Brain instructions
    assert "cannot be continued" in result["turn_steps"][0] and result["turn_step_messages"]


async def test_a_deepseek_harness_turn_without_an_activation_on_this_computer_does_not_start(fake_cli, dsh_turn):
    token, run = dsh_turn
    token.unlink()
    result = await run(_TURN_STREAMS["dsh"])
    assert result["turn_state"] == "FAILED" and "activate it first" in result["turn_detail"] and not fake_cli[3]()


async def test_claude_turn_keeps_the_quota_it_reports(fake_cli):
    """B97: a managed Claude Brain's quota is read from its turn's stream, as for a task run, at no extra cost."""
    script, _, respond, calls, turn = fake_cli
    limits = {
        "type": "rate_limit_event", "timestamp": "2026-12-12T03:00:00Z",
        "rate_limit_info": {"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": 0.25, "resetsAt": 3600}, "seven_day": {"utilization": 0.5, "resetsAt": 86400},
        }},
    }
    respond(lines=[
        json.dumps({"type": "system", "subtype": "init", "session_id": "claude-1"}),
        json.dumps(limits),
        json.dumps({"type": "rate_limit_event", "rate_limit_info": "unreadable"}),
        json.dumps({"type": "result", "subtype": "success"}),
    ])
    adapter = ClaudeCodeCliAdapter(BRAIN, claude_bin=str(script))
    assert (await turn(adapter, "claude_code"))["turn_state"] == "IDLE"
    assert len(calls()) == 1  # Only the turn itself: reading the quota costs no extra CLI call.
    account = await adapter.probe_account()
    assert account["source"] == "claude stream"
    assert account["observed_at"] == "2026-12-12T03:00:00Z"
    assert account["windows"] == [
        {"name": "5h", "remaining_percent": 75.0, "resets_at": "1970-01-01T01:00:00Z"},
        {"name": "weekly", "remaining_percent": 50.0, "resets_at": "1970-01-02T00:00:00Z"},
    ]


async def test_claude_error_result_or_missing_result_does_not_complete_the_turn(fake_cli):
    script, _, respond, _, turn = fake_cli
    adapter = ClaudeCodeCliAdapter(BRAIN, claude_bin=str(script))
    respond(lines=[json.dumps({"type": "result", "is_error": True, "errors": ["stream disconnected"],
                               "session_id": "claude-1"})])
    failed = await turn(adapter, "claude_code")
    assert (failed["turn_state"], failed["session_id"]) == ("FAILED", "claude-1")
    assert "stream disconnected" in failed["turn_detail"]
    respond()
    assert (await turn(adapter, "claude_code"))["turn_state"] == "FAILED"


async def test_failed_turn_reports_reason_and_keeps_the_session(fake_cli):
    script, _, respond, _, turn = fake_cli
    respond(lines=["usage limit reached"], code=1)
    result = await turn(CodexCliAdapter(BRAIN, codex_bin=str(script)), "codex", session_id="thread-1")
    assert result["turn_state"] == "FAILED"
    assert "code 1" in result["turn_detail"] and "usage limit reached" in result["turn_detail"]
    assert result["session_id"] == "thread-1"
    assert result["quota"] == {"detail": "usage limit reached", "resets_at": None}
    respond(lines=[json.dumps({"type": "turn.failed", "error": {"message": "stream disconnected"}})])
    failed = await turn(CodexCliAdapter(BRAIN, codex_bin=str(script)), "codex")
    assert "quota" not in failed
    assert (failed["turn_state"], failed["turn_detail"]) == ("FAILED", "codex exited with code 0: stream disconnected")


async def test_turn_is_bounded_by_its_timeout(fake_cli):
    script, _, respond, _, turn = fake_cli
    respond(sleep=30)
    result = await turn(CodexCliAdapter(BRAIN, codex_bin=str(script)), "codex", timeout_sec=1)
    assert result == {"turn_state": "FAILED", "turn_detail": "Brain turn timed out after 1s", "session_id": None}


async def test_invalid_requests_fail_without_running_anything(fake_cli, tmp_path):
    script, _, _, calls, turn = fake_cli
    codex = CodexCliAdapter(BRAIN, codex_bin=str(script))
    assert (await turn(codex, "agy"))["turn_state"] == "FAILED"
    assert (await turn(codex, "codex", workdir=str(tmp_path / "missing")))["turn_state"] == "FAILED"
    assert (await turn(codex, "codex", session_id="../x"))["turn_state"] == "FAILED"
    assert calls() == []


@pytest.mark.parametrize("cli", ["codex", "agy"])
async def test_new_session_turn_sends_the_full_prompt_without_resuming(fake_cli, cli):
    script, _, respond, calls, turn = fake_cli
    respond(lines=[json.dumps({"type": "thread.started", "thread_id": "thread-2"}),
                   json.dumps({"event": "init", "conversation_id": "conv-2"})])
    adapter = (CodexCliAdapter(BRAIN, codex_bin=str(script)) if cli == "codex"
               else AgyCliOrSdkAdapter(BRAIN, agy_bin=str(script)))
    prompt = brain_turn_prompt([PROJECT], [], 7, wake=True)
    for session_id in (None, ""):
        assert (await turn(adapter, cli, session_id=session_id, prompt=prompt))["turn_state"] == "IDLE"
    sent_calls = calls()
    assert len(sent_calls) == 2
    for call in sent_calls:
        assert "resume" not in call["args"] and "--resume" not in call["args"]
        sent = call["stdin"] if cli == "codex" else call["args"][call["args"].index("-p") + 1]
        assert sent == prompt


# B92: every turn executor opens a new session for a new batch, cuts the turn before a later batch's planning
# request, and records a session change as bookkeeping that wakes no Brain.

async def _managed_turn_brain(broker, tmp_path, executor, projects=(PROJECT,)):
    app, studio, _, operator = broker
    scheduler = app.state.scheduler
    await create_brain(studio, operator, BRAIN, list(projects))
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "brain-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "worker_capabilities": ["brain.code_copy"],
        "executors": [{
            "agent_id": BRAIN, "executor_type": executor, "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }],
    })
    scheduler.set_brain_managed(BRAIN, enabled=True, workdir=str(tmp_path))
    # Establish a session through a first, non-planning turn.
    scheduler.post_operator_message(BRAIN, PROJECT, "hello")
    (first,) = scheduler.schedule_brain_turns()
    assert _payload(scheduler, first)["session_id"] is None
    _finish(scheduler, first, session_id="sess-1")
    return scheduler


def _finish(scheduler, diag, *, ok=True, session_id=None, **turn):
    scheduler.record_diagnostic_result(diag_id=diag["diag_id"], reporting_node_id="brain-node", result={
        "status": "PASSED" if ok else "FAILED", "turn_state": "IDLE" if ok else "FAILED",
        "turn_detail": "ok" if ok else "exited with code 1", "session_id": session_id, **turn,
    })


def _payload(scheduler, diag):
    return scheduler.get_diagnostic(diag["diag_id"])["payload"]


def _code_is_ready(scheduler, diag):
    """What the Worker reports before the CLI starts; without it the turn may add no tasks."""
    scheduler.record_brain_turn_progress(diag_id=diag["diag_id"], progress={"code_ready": {
        item["project_id"]: item["integration_commit"] for item in _payload(scheduler, diag)["code"]
    }})


def _session_changes(scheduler):
    events, _ = scheduler.scan_events(project_id="_global", after_seq=0, event_types=["brain.session_changed"])
    return [(evt["payload"]["old_session_prefix"], evt["payload"]["new_session_prefix"], evt["payload"]["reason"])
            for evt in events]


def _plan(scheduler):
    return scheduler.create_or_update_run(project_id=PROJECT, goal="plan me", planning_brain_id=BRAIN)["run_id"]


def test_session_changed_is_bookkeeping_only():
    assert "brain.session_changed" not in ACTIONABLE_EVENT_TYPES


@pytest.mark.parametrize("executor", ["codex", "agy", "claude_code", "dsh"])
async def test_planning_request_first_opens_a_new_session(broker, tmp_path, executor):
    scheduler = await _managed_turn_brain(broker, tmp_path, executor)
    assert _session_changes(scheduler) == [(None, "sess-1", "worker_reported")]

    scheduler.post_operator_message(BRAIN, PROJECT, "status?")
    (resumed,) = scheduler.schedule_brain_turns()
    assert _payload(scheduler, resumed)["session_id"] == "sess-1", "non-planning events resume the session"
    _finish(scheduler, resumed, session_id="sess-1")

    run_id = _plan(scheduler)
    (planning,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, planning)
    assert (payload["cli"], payload["session_id"]) == (executor, None)
    assert f"run.planning_requested {run_id}" in payload["prompt"]
    _finish(scheduler, planning, session_id="sess-2")
    assert _session_changes(scheduler) == [
        (None, "sess-1", "worker_reported"), ("sess-1", None, "new_run"), (None, "sess-2", "worker_reported"),
    ]
    assert scheduler.schedule_brain_turns() == [], "session bookkeeping does not wake the Brain"


@pytest.mark.parametrize("executor", ["codex", "agy", "claude_code", "dsh"])
async def test_planning_request_after_other_events_waits_for_the_next_turn(broker, tmp_path, executor):
    scheduler = await _managed_turn_brain(broker, tmp_path, executor)
    scheduler.post_operator_message(BRAIN, PROJECT, "status?")
    run_id = _plan(scheduler)
    (cut,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, cut)
    assert payload["session_id"] == "sess-1"
    assert "brain.message" in payload["prompt"] and run_id not in payload["prompt"]
    (message_seq,) = payload["event_seqs"]
    assert payload["last_event_seq"] == message_seq, "the cursor covers only the included events"
    _finish(scheduler, cut, session_id="sess-1")

    (next_batch,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, next_batch)
    assert payload["session_id"] is None
    assert f"run.planning_requested {run_id}" in payload["prompt"]


@pytest.mark.parametrize("executor", ["codex", "agy", "claude_code", "dsh"])
async def test_retry_after_a_failed_planning_turn_keeps_its_session(broker, tmp_path, executor):
    scheduler = await _managed_turn_brain(broker, tmp_path, executor)
    _plan(scheduler)
    (planning,) = scheduler.schedule_brain_turns()
    assert _payload(scheduler, planning)["session_id"] is None
    _finish(scheduler, planning, ok=False, session_id="sess-new")
    assert scheduler.schedule_brain_turns() == [], "backs off after a failure"
    (retry,) = scheduler.schedule_brain_turns(now_ts=time.time() + 120)
    assert _payload(scheduler, retry)["session_id"] == "sess-new", "a retry continues the failed turn's session"
    assert "run.planning_requested" in _payload(scheduler, retry)["prompt"]


async def test_a_planner_rests_only_after_a_turn_that_ended_well_with_nothing_left_to_read(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "claude_code")

    def rests() -> bool:
        (brain,) = scheduler.list_brains()
        return brain["rests_since"] is not None

    assert not rests(), "no batch is open"
    _plan(scheduler)
    assert not rests(), "it has not read the goal"
    (planning,) = scheduler.schedule_brain_turns()
    assert not rests()
    _finish(scheduler, planning, ok=False, session_id="sess-2")
    assert not rests()
    (retry,) = scheduler.schedule_brain_turns(now_ts=time.time() + 120)
    _finish(scheduler, retry, session_id="sess-2")
    assert rests(), "it asked back instead of handing out work"
    scheduler.post_operator_message(BRAIN, PROJECT, "the start page")
    assert not rests()


# F54: one session per conversation. A turn handles one conversation's events (or the Brain's events outside
# conversations) and resumes that thread's session; the Brain's own session and the B92 rule stay with the rest.

def _brain_row(scheduler):
    return scheduler.storage.query_one("SELECT * FROM brains WHERE brain_id = ?", (BRAIN,))


def _conversation_session(scheduler, conversation_id):
    return scheduler.storage.query_one(
        "SELECT session_id FROM conversations WHERE conversation_id = ?", (conversation_id,),
    )["session_id"]


def _conversation(scheduler):
    return scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]


async def test_a_conversation_goes_on_with_another_planner_which_knows_what_was_said(broker, tmp_path):
    app, studio, _, operator = broker
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    other = "planner-two"
    await create_brain(studio, operator, other, [PROJECT])
    talk = _conversation(scheduler)
    kinds = lambda: [(c["kind"], c.get("brain_id"), c.get("text")) for c in scheduler.conversation_feed(talk)["cards"]]
    url = f"/api/live/conversations/{talk}"

    scheduler.post_conversation_message(talk, "能加折扣吗")
    (turn,) = scheduler.schedule_brain_turns()
    refused = await studio.patch(url, headers=operator, json={"brain_id": other})
    assert refused.status_code == 409 and scheduler.get_conversation(talk)["brain_id"] == BRAIN, "it is answering"
    _finish(scheduler, turn, session_id="conv-old", turn_reply="能，改 2 个文件", turn_steps=STEPS, turn_step_count=2)
    reply = next(c for c in scheduler.conversation_feed(talk)["cards"] if c["kind"] == "brain_reply")

    scheduler.post_conversation_message(talk, "那就按这个做")  # its planner never gets to read this one
    changed = await studio.patch(url, headers=operator, json={"brain_id": other})
    assert changed.status_code == 200 and changed.json()["brain_id"] == other, changed.text
    assert kinds() == [
        ("operator_message", None, "能加折扣吗"), ("brain_reply", BRAIN, "能，改 2 个文件"),
        ("operator_message", None, "那就按这个做"), ("planner_changed", other, None),
    ], "said once, by whom, and where it changed hands"
    assert scheduler.schedule_brain_turns() == [], "the planner before it does not answer any more"
    row = scheduler.storage.query_one("SELECT session_id, instructions_hash FROM conversations WHERE conversation_id = ?", (talk,))
    assert tuple(row) == (None, None) or (row["session_id"], row["instructions_hash"]) == (None, None)
    with scheduler.storage.transaction() as conn:
        brain = dict(conn.execute("SELECT * FROM brains WHERE brain_id = ?", (other,)).fetchone())
        (event,) = scheduler._brain_turn_backlog(conn, brain, 10**9)
        told = scheduler._carried_context_in_tx(conn, talk)
    assert event["event_type"] == "brain.message" and event["payload"]["text"] == "那就按这个做"
    assert "- The planner before you: 能，改 2 个文件" in told and "- Operator: 那就按这个做" in told
    answer = scheduler.reply_from_brain(other, PROJECT, "好，我来", in_reply_to=event["payload"]["message_id"])
    assert answer["conversation_id"] == talk and kinds()[-1] == ("brain_reply", other, "好，我来")
    scheduler.mark_brain_messages_read(answer["message_id"])
    assert scheduler.get_conversation(talk)["unread"] == 0, "what the planner before it said is read too"
    assert reply["brain_id"] == BRAIN

    run = scheduler.start_conversation_run(talk, goal="加折扣")["run"]
    assert run["owner_brain_id"] == other
    assert (await studio.patch(url, headers=operator, json={"brain_id": BRAIN})).status_code == 409, "its batch is open"
    unchanged = await studio.patch(url, headers=operator, json={"title": "折扣", "brain_id": other})
    assert unchanged.status_code == 200 and [k for k, *_ in kinds()].count("planner_changed") == 1


async def test_a_batch_goes_to_another_planner_only_while_the_computer_of_its_own_one_is_gone(broker, tmp_path):
    app, studio, _, operator = broker
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    other = "planner-two"
    await create_brain(studio, operator, other, [PROJECT])
    talk = _conversation(scheduler)
    run_id = scheduler.start_conversation_run(talk, goal="加折扣")["run"]["run_id"]
    (turn,) = scheduler.schedule_brain_turns()
    busy = lambda: scheduler.conversation_feed(talk)["state"]["brain"]["turn_here"]
    send = lambda: studio.post(f"/api/live/conversations/{talk}/messages", headers=operator, json={"text": "接着做", "brain_id": other})
    assert busy() and (await send()).status_code == 409

    scheduler.node_away("brain-node")
    assert not busy(), "nobody knows whether it still runs"
    assert (await send()).status_code == 200
    assert (scheduler.get_run(run_id)["owner_brain_id"], scheduler.get_run(run_id)["status"]) == (other, "ACTIVE")
    row = _brain_row(scheduler)
    assert (row["lease_holder"], row["turn_failures"], row["driver_state"]) == (None, 0, "IDLE"), "no failure of its own"
    with scheduler.storage.transaction() as conn:
        brain = dict(conn.execute("SELECT * FROM brains WHERE brain_id = ?", (other,)).fetchone())
        woken = [event["event_type"] for event in scheduler._brain_turn_backlog(conn, brain, 10**9)]
    assert woken == ["run.planning_requested", "brain.message"]

    # Its computer is back: what it still says of that turn changes nothing, and it goes on with none of it.
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE worker_nodes SET status = 'ONLINE'")
    _finish(scheduler, turn, session_id="conv-old", turn_reply="拆好了")
    assert scheduler.get_conversation(talk)["brain_id"] == other and _conversation_session(scheduler, talk) is None
    assert scheduler.schedule_brain_turns() == []
    with pytest.raises(PermissionError):
        scheduler.create_or_update_run(project_id=PROJECT, run_id=run_id, goal="x", brain_id=BRAIN)
    back = await studio.patch(f"/api/live/conversations/{talk}", headers=operator, json={"brain_id": BRAIN})
    assert back.status_code == 409, "the new one has the batch, and is not gone"


async def test_each_conversation_resumes_its_own_session(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    first, second = _conversation(scheduler), _conversation(scheduler)

    scheduler.post_conversation_message(first, "第一个对话")
    (turn,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, turn)
    assert payload["session_id"] is None, "a new conversation opens a new session"
    assert f"operator conversation {first}" in payload["prompt"]
    assert (_brain_row(scheduler)["turn_conversation_id"], _brain_row(scheduler)["session_id"]) == (first, "sess-1")
    _finish(scheduler, turn, session_id="conv-a")
    assert (_conversation_session(scheduler, first), _brain_row(scheduler)["session_id"]) == ("conv-a", "sess-1")
    assert _brain_row(scheduler)["turn_conversation_id"] is None

    scheduler.post_conversation_message(second, "第二个对话")
    (turn,) = scheduler.schedule_brain_turns()
    assert _payload(scheduler, turn)["session_id"] is None
    _finish(scheduler, turn, session_id="conv-b")

    scheduler.post_conversation_message(first, "回到第一个")
    (turn,) = scheduler.schedule_brain_turns()
    assert _payload(scheduler, turn)["session_id"] == "conv-a"
    _finish(scheduler, turn, session_id="conv-a")

    scheduler.post_operator_message(BRAIN, PROJECT, "对话之外")
    (turn,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, turn)
    assert payload["session_id"] == "sess-1", "the Brain's own session is untouched by conversation turns"
    assert "operator conversation" not in payload["prompt"]
    _finish(scheduler, turn, session_id="sess-1")
    assert _session_changes(scheduler) == [
        (None, "sess-1", "worker_reported"), (None, "conv-a", "worker_reported"), (None, "conv-b", "worker_reported"),
    ]


async def test_a_turn_ends_where_the_conversation_changes(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    first, second = _conversation(scheduler), _conversation(scheduler)
    scheduler.post_conversation_message(first, "一")
    scheduler.post_conversation_message(first, "一（补充）")
    scheduler.post_conversation_message(second, "二")
    scheduler.post_operator_message(BRAIN, PROJECT, "对话之外")

    (turn,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, turn)
    assert len(payload["event_seqs"]) == 2 and payload["last_event_seq"] == payload["event_seqs"][-1]
    assert "二" not in payload["prompt"] and "对话之外" not in payload["prompt"]
    _finish(scheduler, turn, session_id="conv-a")

    (turn,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, turn)
    assert f"operator conversation {second}" in payload["prompt"] and len(payload["event_seqs"]) == 1
    _finish(scheduler, turn, session_id="conv-b")

    (turn,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, turn)
    assert (payload["session_id"], len(payload["event_seqs"])) == ("sess-1", 1)
    assert "对话之外" in payload["prompt"]
    _finish(scheduler, turn, session_id="sess-1")
    assert scheduler.schedule_brain_turns() == []


async def test_starting_a_run_and_its_events_stay_in_the_conversation_session(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    conversation = _conversation(scheduler)
    scheduler.post_conversation_message(conversation, "要改登录页")
    (turn,) = scheduler.schedule_brain_turns()
    _finish(scheduler, turn, session_id="conv-a")

    run_id = scheduler.start_conversation_run(conversation, goal="改登录页", autonomy="suggest")["run"]["run_id"]
    (planning,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, planning)
    assert payload["session_id"] == "conv-a", "开工 keeps the conversation's session (no B92 reset)"
    assert f"run.planning_requested {run_id}" in payload["prompt"]
    _finish(scheduler, planning, session_id="conv-a")

    # An event of the conversation's run (the operator turned the plan down) resumes the same session.
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id="f54-task", title="Review the login page"),
    ])
    scheduler.reject_run_dag(run_id, "换个做法")
    (rejected,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, rejected)
    assert payload["session_id"] == "conv-a" and "run.dag_rejected" in payload["prompt"]
    assert f"operator conversation {conversation}" in payload["prompt"]
    _finish(scheduler, rejected, session_id="conv-a")
    assert _brain_row(scheduler)["session_id"] == "sess-1"

    # A message and a new start in the same conversation are one turn: no B92 boundary inside a conversation.
    scheduler.cancel_run(project_id=PROJECT, run_id=run_id)
    scheduler.post_conversation_message(conversation, "换个做法重来")
    again = scheduler.start_conversation_run(conversation, goal="重做登录页")["run"]["run_id"]
    (turn,) = scheduler.schedule_brain_turns()
    payload = _payload(scheduler, turn)
    assert payload["session_id"] == "conv-a" and len(payload["event_seqs"]) == 2
    assert "brain.message" in payload["prompt"] and f"run.planning_requested {again}" in payload["prompt"]


async def test_a_failing_conversation_keeps_its_session_until_the_operator_resets_it(broker, tmp_path):
    from ma_broker.scheduling.brain_turns import BRAIN_TURN_MAX_FAILURES

    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    conversation = _conversation(scheduler)
    scheduler.post_conversation_message(conversation, "你好")
    now = time.time()
    (turn,) = scheduler.schedule_brain_turns(now_ts=now)
    _finish(scheduler, turn, ok=False, session_id="conv-x")
    assert (_conversation_session(scheduler, conversation), _brain_row(scheduler)["session_id"]) == ("conv-x", "sess-1")
    for attempt in range(1, BRAIN_TURN_MAX_FAILURES):
        (turn,) = scheduler.schedule_brain_turns(now_ts=now + 1000 * attempt)
        assert _payload(scheduler, turn)["session_id"] == "conv-x", "a retry continues the failed turn's session"
        _finish(scheduler, turn, ok=False)
    brain = _brain_row(scheduler)
    assert (brain["driver_state"], brain["session_id"], brain["turn_conversation_id"]) == ("CIRCUIT_OPEN", "sess-1", None)
    stopped = scheduler.conversation_feed(conversation)["state"]["brain"]["stopped"]
    assert stopped["reason"] and stopped["limit"] is False  # the conversation says why nobody answers
    limit = {"key": "brain.turn_circuit", "params": {"failures": 3, "detail": "claude_code exited with code 1: You've hit your X limit"}}
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE brains SET driver_detail_i18n = ? WHERE brain_id = ?", (json.dumps(limit), BRAIN))
    assert scheduler.conversation_feed(conversation)["state"]["brain"]["stopped"] == {
        "reason": "You've hit your X limit", "limit": True, "sign_in": False}
    # A provider limit fails like a dead session, so the breaker keeps the conversation's context.
    assert _conversation_session(scheduler, conversation) == "conv-x"

    scheduler.set_brain_managed(BRAIN, enabled=True, workdir=str(tmp_path))
    (turn,) = scheduler.schedule_brain_turns(now_ts=now + 10_000)
    assert _payload(scheduler, turn)["session_id"] == "conv-x"
    _finish(scheduler, turn, ok=False)
    # A session that cannot be resumed heals when the operator resets it.
    scheduler.update_conversation(conversation, reset_session=True)
    assert _conversation_session(scheduler, conversation) is None
    (turn,) = scheduler.schedule_brain_turns(now_ts=now + 20_000)
    assert _payload(scheduler, turn)["session_id"] is None


async def test_moving_the_brain_drops_the_conversation_sessions(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    conversation = _conversation(scheduler)
    scheduler.post_conversation_message(conversation, "你好")
    (turn,) = scheduler.schedule_brain_turns()
    _finish(scheduler, turn, session_id="conv-a")
    scheduler.set_brain_managed(BRAIN, enabled=False, workdir=None)
    scheduler.set_brain_managed(BRAIN, enabled=True, workdir=str(tmp_path))
    assert _conversation_session(scheduler, conversation) == "conv-a", "restarting in place keeps it"
    scheduler.set_brain_managed(BRAIN, enabled=False, workdir=None)
    moved = tmp_path / "elsewhere"
    moved.mkdir()
    scheduler.set_brain_managed(BRAIN, enabled=True, workdir=str(moved))
    assert (_conversation_session(scheduler, conversation), _brain_row(scheduler)["session_id"]) == (None, None)


async def test_a_reply_naming_nothing_joins_the_conversation_of_the_running_turn(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    conversation, other = _conversation(scheduler), _conversation(scheduler)
    scheduler.create_or_update_run(project_id=PROJECT, title="loose", goal="g", run_id="run-loose")
    scheduler.post_conversation_message(conversation, "在吗")
    (turn,) = scheduler.schedule_brain_turns()
    assert scheduler.conversation_feed(conversation)["state"]["brain"]["turn_here"] is True
    assert scheduler.conversation_feed(other)["state"]["brain"]["turn_here"] is False

    assert scheduler.reply_from_brain(BRAIN, PROJECT, "在")["conversation_id"] == conversation
    assert scheduler.reply_from_brain(BRAIN, PROJECT, "批次外", run_id="run-loose")["conversation_id"] is None
    _finish(scheduler, turn, session_id="conv-a")
    assert scheduler.reply_from_brain(BRAIN, PROJECT, "轮次之后")["conversation_id"] is None
    assert scheduler.conversation_feed(conversation)["state"]["brain"]["turn_here"] is False


STEPS = ["💬 先看快照", "🔧 MCP `ma-broker.get_project_snapshot`"]


def _inbox_messages(scheduler):
    return [item["message_id"] for item in scheduler.get_operator_inbox(PROJECT)["items"] if item["kind"] == "brain_message"]


async def test_a_turns_last_message_answers_the_operator_in_its_conversation(broker, tmp_path):
    """F55: the reply reaches the conversation with the turn's steps; it asks for the operator only if it answers."""
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    conversation = _conversation(scheduler)
    asked = scheduler.post_conversation_message(conversation, "登录页能改吗")
    (turn,) = scheduler.schedule_brain_turns()
    assert _brain_row(scheduler)["driver_detail"] == "1 pending event(s)", "B91: Studio adds its own 'turn running' label"
    # F39: stored as a message, so each reader gets it in its own language; the plain column stays English.
    with use_lang("zh"):
        assert next(b for b in scheduler.list_brains() if b["brain_id"] == BRAIN)["driver_detail"] == "1 个待处理事件"
    assert next(b for b in scheduler.list_brains() if b["brain_id"] == BRAIN)["driver_detail"] == "1 pending event(s)"
    _finish(scheduler, turn, session_id="conv-a", turn_reply="能，改 2 个文件", turn_steps=STEPS, turn_step_count=2)
    card = scheduler.conversation_feed(conversation)["cards"][-1]
    assert (card["kind"], card["text"], card["in_reply_to"], card["notify_only"]) == (
        "brain_reply", "能，改 2 个文件", asked["message_id"], False,
    )
    assert card["turn"] == {"steps": STEPS, "count": 2, "after_reply": False}
    assert _inbox_messages(scheduler) == [card["message_id"]]

    # The same Brain answers with reply_to_operator in the next turn: its last message folds in with the steps.
    scheduler.post_conversation_message(conversation, "那先改登录页")
    (turn,) = scheduler.schedule_brain_turns()
    answer = scheduler.reply_from_brain(BRAIN, PROJECT, "好，建议开工")
    _finish(scheduler, turn, session_id="conv-a", turn_reply="已回复操作员", turn_steps=STEPS, turn_step_count=9)
    *_, reply, folded = scheduler.conversation_feed(conversation)["cards"]
    assert (reply["message_id"], reply["notify_only"]) == (answer["message_id"], False)
    assert (folded["text"], folded["notify_only"], folded["turn"]) == (
        "已回复操作员", True, {"steps": STEPS, "count": 9, "after_reply": True},
    )
    assert _inbox_messages(scheduler) == [answer["message_id"]]

    # A turn woken by its run's events, not by the operator, leaves a notice.
    run_id = scheduler.start_conversation_run(conversation, goal="改登录页", autonomy="semi")["run"]["run_id"]
    (turn,) = scheduler.schedule_brain_turns()
    _finish(scheduler, turn, session_id="conv-a", turn_reply="派了 2 个任务")
    card = scheduler.conversation_feed(conversation)["cards"][-1]
    assert (card["text"], card["run_id"], card["notify_only"], card["turn"]) == (
        "派了 2 个任务", run_id, True, {"steps": [], "count": 0, "after_reply": False},
    )

    # A notice sent during the turn is not an answer: the last message still answers the operator.
    scheduler.post_conversation_message(conversation, "进度如何")
    (turn,) = scheduler.schedule_brain_turns()
    scheduler.reply_from_brain(BRAIN, PROJECT, "任务 1 失败了，在重试", notify_only=True, run_id=run_id)
    _finish(scheduler, turn, session_id="conv-a", turn_reply="1 个失败，正在重试")
    card = scheduler.conversation_feed(conversation)["cards"][-1]
    assert (card["text"], card["notify_only"], card["turn"]["after_reply"]) == ("1 个失败，正在重试", False, False)


async def test_a_turn_reply_goes_to_its_run_or_the_brains_own_thread_and_never_fails_the_turn(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    run_id = _plan(scheduler)
    (turn,) = scheduler.schedule_brain_turns()
    _finish(scheduler, turn, session_id="sess-2", turn_reply="长" * 5000, turn_steps=["步" * 200] * 45, turn_step_count=3)
    (message,) = [m for m in scheduler.list_brain_messages(BRAIN, PROJECT) if m["kind"] == "turn_reply"]
    assert (message["run_id"], message["conversation_id"], message["notify_only"]) == (run_id, None, 1)
    # What an older or faulty Worker sends is cut to the Broker's bounds (invariant 4), never refused.
    steps = json.loads(message["steps_json"])
    assert (len(message["text"]), len(steps["steps"]), steps["count"]) == (2000, 40, 40)
    assert {len(step) for step in steps["steps"]} == {160}

    # No conversation and no run: the Brain's own thread of the project, which the Brain chat panel shows.
    asked = scheduler.post_operator_message(BRAIN, PROJECT, "对话之外")
    (turn,) = scheduler.schedule_brain_turns()
    _finish(scheduler, turn, session_id="sess-2", turn_reply="收到")
    (answer,) = [m for m in scheduler.list_brain_messages(BRAIN, PROJECT) if m["text"] == "收到"]
    assert (answer["run_id"], answer["conversation_id"], answer["in_reply_to"], answer["notify_only"]) == (
        None, None, asked["message_id"], 0,
    )
    scheduler.post_operator_message(BRAIN, PROJECT, "再问一次", run_id=run_id)
    (turn,) = scheduler.schedule_brain_turns()
    _finish(scheduler, turn, session_id="sess-2", turn_reply=42, turn_steps="not a list")
    assert _brain_row(scheduler)["driver_state"] == "IDLE"
    scheduler.post_operator_message(BRAIN, PROJECT, "第三次", run_id=run_id)
    (turn,) = scheduler.schedule_brain_turns()
    _finish(scheduler, turn, ok=False, turn_reply="半截")  # a failed turn's last words are not its answer
    assert [m["text"] for m in scheduler.list_brain_messages(BRAIN, PROJECT) if m["kind"] == "turn_reply"] == [
        "长" * 2000, "收到",
    ]


async def test_a_turn_reply_about_another_projects_run_is_filed_under_that_project(broker, tmp_path):
    """A Brain with two projects: the reply goes with the run the turn was about, never across projects."""
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex", projects=(PROJECT, OTHER))
    scheduler.create_or_update_run(project_id=OTHER, title="t", goal="g", run_id="run-other")
    scheduler.post_operator_message(BRAIN, PROJECT, "这边呢")
    scheduler.post_operator_message(BRAIN, OTHER, "那边呢", run_id="run-other")
    (turn,) = scheduler.schedule_brain_turns()
    assert len(_payload(scheduler, turn)["event_seqs"]) == 2
    _finish(scheduler, turn, session_id="sess-2", turn_reply="两边都看了")
    (message,) = [m for m in scheduler.list_brain_messages(BRAIN) if m["kind"] == "turn_reply"]
    assert (message["project_id"], message["run_id"]) == (OTHER, "run-other")


async def test_a_conversation_turn_acts_only_on_the_runs_of_its_conversation(broker, tmp_path):
    from ma_broker.scheduler import PolicyViolationError

    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
    scheduler.create_or_update_run(project_id=PROJECT, title="loose", goal="g", run_id="run-loose", brain_id=BRAIN)
    scheduler.submit_task_dag(project_id=PROJECT, run_id="run-loose", brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id="run-loose", task_id="loose-0", title="Review the login page"),
        sample_task(project_id=PROJECT, run_id="run-loose", task_id="loose-open", title="Review the signup page"),
    ])
    scheduler.cancel_task(project_id=PROJECT, task_id="loose-0")
    conversation = _conversation(scheduler)
    scheduler.post_conversation_message(conversation, "登录页能改成两栏吗？")
    (turn,) = scheduler.schedule_brain_turns()
    assert "agents_now" not in _payload(scheduler, turn)["prompt"] and "agents_now" in _first_prompt(scheduler), \
        "only a turn that may add tasks is pointed to the free executors"
    with pytest.raises(PolicyViolationError, match="propose_run"):
        scheduler.create_or_update_run(project_id=PROJECT, title="t", goal="g", brain_id=BRAIN)
    with pytest.raises(PolicyViolationError, match="propose_run"):
        scheduler.submit_task_dag(project_id=PROJECT, run_id="run-loose", brain_id=BRAIN, tasks=[
            sample_task(project_id=PROJECT, run_id="run-loose", task_id="loose-1", title="Review the login page"),
        ])
    with pytest.raises(PolicyViolationError, match="propose_run"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="loose-0", brain_id=BRAIN)
    with pytest.raises(PolicyViolationError, match="propose_run"):
        scheduler.continue_task_session(project_id=PROJECT, task_id="loose-0", message="继续", brain_id=BRAIN)


@pytest.mark.parametrize("autonomy, status", [("suggest", "AWAITING_APPROVAL"), ("semi", "QUEUED"), ("full", "QUEUED")])
async def test_a_message_that_asks_for_work_is_begun_in_its_own_turn_once_at_every_level(broker, tmp_path, autonomy, status):
    """There is no start button: the planner decides what a message calls for. The level decides what happens then."""
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
    conversation = _conversation(scheduler)
    scheduler.update_conversation(conversation, autonomy=autonomy)
    scheduler.post_conversation_message(conversation, "登录页改两栏")
    (turn,) = scheduler.schedule_brain_turns()
    prompt = _payload(scheduler, turn)["prompt"]
    assert "you decide what the message calls for" in prompt and "do not start runs or add tasks" not in prompt
    assert ("The operator approves the tasks you submit" in prompt) == (autonomy == "suggest")
    run_id = scheduler.reply_from_brain(BRAIN, PROJECT, "开工", propose_run={"goal": "登录页改两栏"})["proposal"]["run_id"]
    run = scheduler.get_run(run_id)
    assert (run["autonomy"], run["owner_brain_id"], run["status"]) == (autonomy, BRAIN, "ACTIVE")
    assert scheduler.reply_from_brain(BRAIN, PROJECT, "再开一个", propose_run={"goal": "别的"})["proposal"]["run_id"] is None
    (begun,) = [c for c in scheduler.conversation_feed(conversation)["cards"] if c["kind"] == "run_started"]
    assert (begun["started_by"], begun["autonomy"]) == ("brain", autonomy)
    first, second = [c for c in scheduler.conversation_feed(conversation)["cards"] if c["kind"] == "brain_reply"]
    assert (first["notify_only"], second["notify_only"]) == (True, False), "only what waits for a click asks for you"
    assert _inbox_messages(scheduler) == [second["message_id"]]

    # The turn ends before it plans the run: one planning request wakes the next turn, which may dispatch into it.
    def planned():
        return scheduler.storage.query_one(
            "SELECT COUNT(*) AS n FROM events WHERE event_type = 'run.planning_requested' AND run_id = ?", (run_id,),
        )["n"]

    _finish(scheduler, turn, session_id="conv-a")
    assert planned() == 1
    (planning,) = scheduler.schedule_brain_turns()
    assert f"run.planning_requested {run_id}" in _payload(scheduler, planning)["prompt"]
    _finish(scheduler, planning, session_id="conv-a")
    assert (planned(), scheduler.schedule_brain_turns()) == (1, []), "one request per run, never a loop of them"
    scheduler.post_conversation_message(conversation, "开始吧")
    (turn,) = scheduler.schedule_brain_turns()
    prompt = _payload(scheduler, turn)["prompt"]
    assert "Its batch is still open" in prompt and "agents_now" in prompt and "you decide what" not in prompt
    assert ("The operator approves the tasks you submit" in prompt) == (autonomy == "suggest")
    _code_is_ready(scheduler, turn)
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id="f54-columns", title="Build the two-column login page"),
    ])
    assert scheduler.storage.query_one("SELECT status FROM tasks WHERE task_id = 'f54-columns'")["status"] == status
    _finish(scheduler, turn, session_id="conv-a")
    scheduler.cancel_run(project_id=PROJECT, run_id=run_id)  # the operator's 「停止」 frees the conversation
    assert scheduler.get_conversation(conversation)["active_run_id"] is None

    # A turn that answers no message may only propose: the operator starts that one from its card.
    planned = scheduler.start_conversation_run(conversation, goal="由你点开工")["run"]["run_id"]
    with scheduler.storage.transaction() as conn:  # over, with an event of it still to be read
        conn.execute("UPDATE runs SET status = 'COMPLETED' WHERE run_id = ?", (planned,))
    (turn,) = scheduler.schedule_brain_turns()
    prompt = _payload(scheduler, turn)["prompt"]
    assert "do not start runs or add tasks" in prompt and "you decide what the message calls for" not in prompt
    assert "remember_note" in prompt, "notes stay allowed"
    proposed = scheduler.reply_from_brain(BRAIN, PROJECT, "还可以做这个", propose_run={"goal": "更多"})["proposal"]
    assert proposed["run_id"] is None and "answers no operator message" in proposed["note"]


async def test_the_last_words_of_a_turn_fold_away_when_the_conversation_shows_what_it_did(broker, tmp_path):
    """After one task a planner had said twice that it handed it out, and told the same result three times."""
    scheduler = await _managed_turn_brain(broker, tmp_path, "claude_code")
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
    conversation = _conversation(scheduler)
    run_id = scheduler.start_conversation_run(conversation, goal="登录页改两栏")["run"]["run_id"]

    def ends(words, act=lambda: None):
        """What the page shows of a turn's last words: whether they are folded away, and whether they ask for you."""
        (turn,) = scheduler.schedule_brain_turns(now_ts=time.time() + 3600)
        _code_is_ready(scheduler, turn)
        act()
        _finish(scheduler, turn, session_id="conv-a", turn_reply=words)
        card = [c for c in scheduler.conversation_feed(conversation)["cards"] if c["kind"] == "brain_reply"][-1]
        assert card["text"] == words
        return card["turn"]["after_reply"], not card["notify_only"]

    def submit(*task_ids):
        scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
            sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title="Build the login page")
            for task_id in task_ids
        ])

    def happens(event_type, task_id=None):
        with scheduler.storage.transaction() as conn:
            scheduler._emit_event(conn=conn, event_type=event_type, severity="INFO", project_id=PROJECT, run_id=run_id,
                                  task_id=task_id, actor_kind="local_worker", actor_id="local-mock-1", summary="done")

    assert ends("派了 2 个任务", lambda: submit("columns", "styles")) == (True, False)
    happens("task.submitted", "columns")
    assert ends("取消了，页面已经是两栏", lambda: scheduler.cancel_task(
        project_id=PROJECT, task_id="columns", brain_id=BRAIN)) == (True, False)
    happens("task.submitted", "columns")
    assert ends("发现数据库没有备份") == (False, False), "it did nothing that shows: its words are all there is"
    happens("task.submitted", "columns")
    assert ends("说过了", lambda: scheduler.reply_from_brain(
        BRAIN, PROJECT, "数据库没有备份", notify_only=True, run_id=run_id)) == (True, False)
    with scheduler.storage.transaction() as conn:  # its own agent's work: it leaves that for the operator, as it is told
        conn.execute("UPDATE tasks SET status = 'IN_REVIEW', target_agent = ? WHERE task_id = 'styles'", (BRAIN,))
    happens("task.submitted", "styles")
    assert ends("没问题，等你确认") == (True, False), "it stands in their inbox already"
    scheduler.post_conversation_message(conversation, "也支持手机吗？")
    assert ends("支持，加了一个任务", lambda: submit("phone")) == (False, True), "nothing else answers the operator"
    happens("run.completed")
    assert ends("报告写好了", lambda: scheduler.write_milestone_report(
        project_id=PROJECT, run_id=run_id, brain_id=BRAIN, title="完成", summary_md="登录页是两栏了")) == (True, False)
    scheduler.cancel_run(project_id=PROJECT, run_id=run_id)
    scheduler.post_conversation_message(conversation, "再加一个注册页")
    assert ends("开始了", lambda: scheduler.reply_from_brain(
        BRAIN, PROJECT, "我来加注册页", propose_run={"goal": "注册页"})) == (True, False), "it said so, and began"
    assert len(_inbox_messages(scheduler)) == 0, "an opening sentence is no question"


@pytest.mark.parametrize("executor", ["codex", "agy", "claude_code", "dsh"])
async def test_a_new_planner_starts_no_turn_until_something_waits_for_it(broker, tmp_path, executor):
    """Making an agent a planner cost a model turn of 56 seconds although nobody had asked it anything."""
    app, studio, _, operator = broker
    scheduler = app.state.scheduler
    names = {"idle": None, "asked": "message", "owner": "batch", "read": "await"}
    for name in names:
        await create_brain(studio, operator, name, [PROJECT])
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "brain-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": name, "executor_type": executor, "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        } for name in names],
    })
    enable = lambda name, on=True: scheduler.set_brain_managed(name, enabled=on, workdir=str(tmp_path))

    def turns():
        started = scheduler.schedule_brain_turns(now_ts=time.time() + 3600)
        for turn in started:
            _finish(scheduler, turn, session_id="sess-1")
        return [(_payload(scheduler, turn)["brain_id"], len(_payload(scheduler, turn)["event_seqs"])) for turn in started]

    enable("idle")
    assert turns() == [], "nobody asked it anything"

    talk = scheduler.create_conversation(project_id=PROJECT, brain_id="asked")["conversation_id"]
    scheduler.post_conversation_message(talk, "在吗")  # while it was still being connected
    enable("asked")
    assert turns() == [("asked", 1)] and turns() == []

    scheduler.create_or_update_run(project_id=PROJECT, title="t", goal="g", brain_id="owner")
    enable("owner")
    assert turns() == [("owner", 0)] and turns() == [], "its open batch gets one look"

    # Its own terminal session read everything up to here and answered the first message, not the second.
    scheduler.post_operator_message("read", PROJECT, "first")
    scheduler.reply_from_brain("read", PROJECT, "done")
    scheduler.post_operator_message("read", PROJECT, "second")
    scheduler.record_brain_await("read", last_event_seq=scheduler.storage.query_one("SELECT MAX(seq) AS n FROM events")["n"])
    enable("read")
    assert turns() == [("read", 0)] and turns() == [], "not a turn for all it read before"

    enable("idle", False)
    enable("idle")
    assert turns() == [("idle", 0)] and turns() == [], "started again by the operator: exactly one"
    scheduler.post_operator_message("idle", PROJECT, "status?")
    (turn,) = scheduler.schedule_brain_turns(now_ts=time.time() + 3600)
    _finish(scheduler, turn, ok=False, sign_in=True)
    assert turns() == [], "stopped"
    scheduler.wake_brain("idle")
    assert turns() == [("idle", 1)] and turns() == [], "woken by the operator: exactly one, with what it left undone"


async def test_a_message_and_another_planner_for_it_are_one_step(broker, tmp_path):
    app, studio, _, operator = broker
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    other, hand = "planner-two", "local-mock-1"
    await create_brain(studio, operator, other, [PROJECT])
    scheduler.set_topology_policy(PROJECT, {
        "brain_dispatch": {BRAIN: [hand, "local-mock-2"], other: [hand]},
        "agent_access": {hand: {"directory_permission": "worktree-rw"}, "local-mock-2": {"directory_permission": "worktree-rw"}},
    })

    def shown(talk):
        return [(c["kind"], c.get("brain_id") or c.get("text")) for c in scheduler.conversation_feed(talk)["cards"]
                if c["kind"] != "run_started"]

    async def send(talk, what, **body):
        return await studio.post(f"/api/live/conversations/{talk}/{what}", headers=operator, json=body)

    talk = _conversation(scheduler)
    before = lambda: (scheduler.get_conversation(talk), shown(talk))
    was = before()
    for refused, status in (({"text": " ", "brain_id": other}, 400), ({"text": "x" * 4001, "brain_id": other}, 400),
                            ({"text": "加折扣", "brain_id": "nobody"}, 409)):
        assert (await send(talk, "messages", **refused)).status_code == status and before() == was
    sent = await send(talk, "messages", text="加折扣", brain_id=other)
    assert sent.status_code == 200 and sent.json()["brain_id"] == other, sent.text
    assert shown(talk) == [("planner_changed", other), ("operator_message", "加折扣")]
    assert (await send(talk, "messages", text="八折", brain_id=other)).status_code == 200, "the planner it has: no change"
    assert [kind for kind, _ in shown(talk)].count("planner_changed") == 1
    assert scheduler.schedule_brain_turns() == [], "the planner before it is not asked"

    # The same for work handed straight to an agent.
    direct = scheduler.create_conversation(project_id=PROJECT, brain_id=BRAIN)["conversation_id"]
    scheduler.update_conversation(direct, allowed_agents=["local-mock-2", hand])
    order = {"agent_id": hand, "text": "写 hello.txt", "idempotency_key": "k1", "brain_id": other}
    for refused in ({"brain_id": "nobody"}, {"agent_id": "local-mock-2"}, {"agent_id": "stranger"}, {"text": " "}):
        answer = await send(direct, "dispatch", **{**order, "allow_empty_verification": True, **refused})
        assert answer.status_code in (400, 403, 409), answer.text
        assert (scheduler.get_conversation(direct)["brain_id"], shown(direct)) == (BRAIN, [])
    for already in (False, True):
        answer = await send(direct, "dispatch", **order, allow_empty_verification=True)
        assert answer.status_code == 200 and answer.json()["already_sent"] is already, answer.text
        assert shown(direct) == [("planner_changed", other), ("tasks_dispatched", "写 hello.txt")]
    run = scheduler.get_run(answer.json()["run_id"])
    assert (run["owner_brain_id"], scheduler.get_conversation(direct)["allowed_agents"]) == (other, [hand])
    again = await send(direct, "dispatch", **{**order, "idempotency_key": "k2", "brain_id": BRAIN},
                       allow_empty_verification=True)
    assert again.status_code == 409 and scheduler.get_conversation(direct)["brain_id"] == other, "its batch is open"
    assert (await send(direct, "messages", text="还有", brain_id=BRAIN)).status_code == 409
    assert len(shown(direct)) == 2


async def test_worker_refreshes_the_brain_agents_account_after_each_turn(tmp_path, monkeypatch):
    """B97: the account goes to the Broker after a turn, so the Brain card and list_workers show the new quota."""
    from ma_core.config import WorkerConfig
    from ma_worker import diagnostics
    from ma_worker.daemon import WorkerDaemon
    from ma_worker.diagnostics import DiagnosticResult

    adapter = ClaudeCodeCliAdapter(BRAIN, claude_bin="claude-not-installed")
    worker = WorkerDaemon(WorkerConfig(local_root=tmp_path), adapters={BRAIN: adapter})
    probes = []
    monkeypatch.setattr(worker, "_queue_account_probe", lambda adp, **kwargs: probes.append((adp, kwargs)))

    async def fake_turn(payload, adp, **kwargs):
        return {"turn_state": "IDLE", "turn_detail": "Brain turn finished", "session_id": "claude-1"}

    monkeypatch.setattr(diagnostics, "run_brain_turn", fake_turn)
    diag = {"diag_id": "diag-1", "agent_id": BRAIN, "payload": {"brain_id": BRAIN}}
    assert await worker._diag_brain_turn(diag, DiagnosticResult()) is True
    assert probes == [(adapter, {"after_task": True})]
    assert await worker._diag_brain_turn({"diag_id": "diag-2", "agent_id": "missing", "payload": {}}, DiagnosticResult()) is False
    assert len(probes) == 1

    # A used-up limit reaches the Broker with the turn's result; without a named reset, the account's is used.
    async def out_of_quota(payload, adp, **kwargs):
        return {"turn_state": "FAILED", "turn_detail": "limit", "session_id": None,
                "quota": {"detail": "limit", "resets_at": None}}

    monkeypatch.setattr(diagnostics, "run_brain_turn", out_of_quota)
    worker._accounts[adapter] = {"windows": [{"remaining_percent": 0, "resets_at": "2026-12-21T05:00:00Z"}]}
    result = DiagnosticResult()
    assert await worker._diag_brain_turn(diag, result) is False
    assert result.extra["quota"] == {"detail": "limit", "resets_at": "2026-12-21T05:00:00Z"}


@pytest.mark.parametrize("refusal", [409, 403])
async def test_a_running_turn_sends_its_latest_steps_when_they_change_until_the_broker_refuses_them(
    tmp_path, monkeypatch, refusal,
):
    """F55: the Worker reports the running turn's steps while it runs; a refusal (409: the turn is over) stops it."""
    import asyncio

    import httpx

    from ma_core.config import WorkerConfig
    from ma_worker import diagnostics
    from ma_worker.daemon import WorkerDaemon
    from ma_worker.diagnostics import DiagnosticResult

    worker = WorkerDaemon(WorkerConfig(local_root=tmp_path), adapters={BRAIN: CodexCliAdapter(BRAIN, codex_bin="no-codex")})
    monkeypatch.setattr(worker, "_queue_account_probe", lambda adp, **kwargs: None)
    monkeypatch.setattr(diagnostics, "TURN_PROGRESS_INTERVAL_SEC", 0.01)
    posts, statuses = [], iter([200, 200, refusal])

    async def fake_post(client, path, payload, **kwargs):
        posts.append((path, payload))
        return httpx.Response(next(statuses))

    async def sent(count):
        while len(posts) < count:
            await asyncio.sleep(0.005)

    async def fake_turn(payload, adp, *, transcript, **kwargs):
        actions = (lambda: transcript.step("🔧 MCP `ma-broker.get_project_snapshot`"),
                   lambda: transcript.say("先看快照"), lambda: transcript.step("🔧 `git log`"),
                   lambda: transcript.step("🔧 `git diff`"))
        for done, action in enumerate(actions, 1):
            action()
            # The reporter sends whatever the turn has reached when it wakes, so steps that arrive between two sends
            # go out together. Add the next step only once this one went out (a slow clock, as on Windows, sends later).
            if done < len(actions):
                await asyncio.wait_for(sent(done), timeout=10)
            await asyncio.sleep(0.05)  # several report intervals: an unchanged turn is not sent again
        return {"turn_state": "IDLE", "turn_detail": "Brain turn finished", "session_id": "t-1"}

    monkeypatch.setattr(worker, "_post_signed", fake_post)
    monkeypatch.setattr(diagnostics, "run_brain_turn", fake_turn)
    assert await worker._diag_brain_turn({"diag_id": "diag-7", "agent_id": BRAIN, "payload": {}}, DiagnosticResult())
    assert {path for path, _ in posts} == {"/api/v1/worker/diagnostics/diag-7/progress"}
    assert [payload for _, payload in posts] == [
        {"steps": ["🔧 MCP `ma-broker.get_project_snapshot`"], "count": 1},
        {"steps": ["🔧 MCP `ma-broker.get_project_snapshot`", "💬 先看快照"], "count": 2},
        {"steps": ["🔧 MCP `ma-broker.get_project_snapshot`", "💬 先看快照", "🔧 `git log`"], "count": 3},
    ], "the fourth step is not sent: the Broker refused the third"


async def test_a_running_turn_shows_its_latest_steps_in_its_conversation_until_it_ends(broker, tmp_path):
    from test_f58_release_channel import pair, signed

    app, studio, _, _ = broker
    node, other = pair(app.state.scheduler, "brain-node"), pair(app.state.scheduler, "other-node")
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    assert node["node_id"] == "brain-node"
    conversation, elsewhere = _conversation(scheduler), _conversation(scheduler)
    scheduler.post_conversation_message(conversation, "在吗")
    (turn,) = scheduler.schedule_brain_turns()

    async def report(diag_id, steps, credentials=node):
        path = f"/api/v1/worker/diagnostics/{diag_id}/progress"
        body = json.dumps({"steps": steps, "count": 9}).encode()
        headers = {**signed(credentials, "POST", path, body), "Content-Type": "application/json"}
        return (await studio.post(path, content=body, headers=headers)).status_code

    def live(conversation_id):
        return scheduler.conversation_feed(conversation_id)["state"]["brain"]["steps"]

    assert live(conversation) is None, "nothing reported yet (or a Worker older than F55)"
    assert await report(turn["diag_id"], ["x"], credentials=other) == 403
    long_step = "🔧 " + "f" * 300
    page, planner = scheduler.subscribe_events(page=True), scheduler.subscribe_events()
    for _ in range(2):  # the second time nothing is new
        assert await report(turn["diag_id"], ["💬 a", "🔧 b", "🔧 c", "🔧 d", "🔧 e", long_step]) == 200
    assert page.get_nowait() == {"event_type": "brain.steps", "project_id": PROJECT} and page.empty()
    assert planner.empty(), "it only has the page read again: nobody else hears of it"
    scheduler.unsubscribe_events(page)
    shown = live(conversation)
    assert (shown["steps"], shown["count"]) == (["🔧 b", "🔧 c", "🔧 d", "🔧 e", long_step[:160]], 9)
    assert live(elsewhere) is None, "only the conversation the turn is about"
    _finish(scheduler, turn, session_id="conv-a")
    assert live(conversation) is None
    assert await report(turn["diag_id"], ["迟到"]) == 409, "the turn is over: the Worker stops reporting"
    assert await report("diag-unknown", ["?"]) == 404
    scheduler.post_conversation_message(conversation, "还在吗")
    (turn,) = scheduler.schedule_brain_turns()
    assert live(conversation) is None, "a new turn does not show the last one's steps"


async def test_a_restarted_worker_releases_the_turn_its_old_process_held(broker, tmp_path):
    """The turn handed to a Worker process dies with it: the next process's first request frees the Brain at once
    (not after the lease expires) and does not count as a failure of the Brain."""
    import uuid

    app, studio, _, operator = broker
    scheduler = app.state.scheduler
    await create_brain(studio, operator, BRAIN, [PROJECT])
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "brain-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": BRAIN, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }],
    })
    scheduler.set_brain_managed(BRAIN, enabled=True, workdir=str(tmp_path))
    sent = await studio.post(
        f"/api/live/brains/{BRAIN}/messages", headers=operator, json={"project_id": PROJECT, "text": "hello"},
    )
    assert sent.status_code == 200, sent.text

    def brain() -> dict:
        return scheduler.storage.query_one("SELECT * FROM brains WHERE brain_id = ?", (BRAIN,))

    # The old process takes the turn (PENDING -> RUNNING) and then dies.
    handed = scheduler.get_worker_runtime_config("brain-node")
    (turn_id,) = [d["diag_id"] for d in handed["pending_diagnostics"] if d["kind"] == "brain_turn"]
    assert brain()["lease_holder"] == turn_id

    # A request that is not a new process's first one changes nothing.
    scheduler.get_worker_runtime_config("brain-node")
    assert brain()["lease_holder"] == turn_id

    probe = uuid.uuid4()
    scheduler.get_worker_runtime_config("brain-node", startup_env_probe=probe)
    released = brain()
    assert scheduler.get_diagnostic(turn_id)["status"] == "FAILED"
    assert released["turn_failures"] == 0
    assert released["lease_holder"] is None

    # A retry of that first request must not kill the turn the new process runs by then.
    import time

    (retried,) = scheduler.schedule_brain_turns(now_ts=time.time() + 3600)
    scheduler.get_worker_runtime_config("brain-node")
    scheduler.get_worker_runtime_config("brain-node", startup_env_probe=probe)
    assert brain()["lease_holder"] == retried["diag_id"]


# F72: fewer and smaller turns.

async def test_a_turn_reports_its_own_tokens_and_the_sessions_context(fake_cli, tmp_path, monkeypatch):
    script, _, respond, _, turn = fake_cli
    call = {"input_tokens": 2, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 10, "output_tokens": 5}
    respond(lines=[
        json.dumps({"type": "assistant", "message": {"content": [], "usage": call}}),
        json.dumps({"type": "assistant", "parent_tool_use_id": "x", "message": {"content": [], "usage": {"input_tokens": 1}}}),
        json.dumps({"type": "result", "subtype": "success", "result": "ok", "total_cost_usd": 9, "usage": call}),
    ])
    result = await turn(ClaudeCodeCliAdapter(BRAIN, claude_bin=str(script)), "claude_code")
    assert result["context_tokens"] == 102
    assert result["turn_usage"] == {
        "input_tokens": 2, "output_tokens": 5, "cache_read_tokens": 90, "cache_write_tokens": 10,
    }, "a resumed session's cost covers earlier turns, so it is left out"

    # Codex counts the whole thread: the total before the turn is subtracted.
    sessions = tmp_path / "codex" / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    info = {"total_token_usage": {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 4},
            "last_token_usage": {"input_tokens": 70}}
    (sessions / "rollout-thread-1.jsonl").write_text(
        json.dumps({"payload": {"type": "token_count", "info": info}}) + "\n", encoding="utf-8")
    respond(lines=[json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 250, "cached_input_tokens": 180, "output_tokens": 10}})])
    result = await turn(CodexCliAdapter(BRAIN, codex_bin=str(script)), "codex", session_id="thread-1")
    assert (result["turn_usage"]["input_tokens"], result["turn_usage"]["cache_read_tokens"]) == (30, 120)
    assert (result["turn_usage"]["output_tokens"], result["context_tokens"]) == (6, 70)
    assert "context_compacted" not in result


@pytest.mark.parametrize("stream, compacted", [
    ([300, 320, 100, 130], True),  # a request much smaller than the one before it
    ([300, {"type": "system", "subtype": "compact_boundary"}, 290], True),  # Claude Code says so itself
    ([300, 320, 310], False),
])
async def test_a_turn_reports_that_the_cli_compacted_its_session(fake_cli, stream, compacted):
    script, _, respond, _, turn = fake_cli
    respond(lines=[json.dumps(
        item if isinstance(item, dict)
        else {"type": "assistant", "message": {"content": [], "usage": {"cache_read_input_tokens": item}}}
    ) for item in stream])
    result = await turn(ClaudeCodeCliAdapter(BRAIN, claude_bin=str(script)), "claude_code")
    assert (result["context_start_tokens"], result["context_tokens"]) == (300, stream[-1])
    assert result.get("context_compacted", False) is compacted


async def test_a_new_batch_replaces_a_large_session_and_carries_the_conversation_over(broker, tmp_path):
    from ma_broker.scheduling.brain_turns import SESSION_CONTEXT_LIMIT

    scheduler = await _managed_turn_brain(broker, tmp_path, "claude_code")
    conversation = _conversation(scheduler)

    def start(text, context):
        scheduler.post_conversation_message(conversation, text)
        (turn,) = scheduler.schedule_brain_turns()
        _finish(scheduler, turn, session_id="conv-a", turn_reply="记住了", context_tokens=context,
                turn_usage={"input_tokens": 7, "nonsense": "x"})
        run_id = scheduler.start_conversation_run(conversation, goal="做")["run"]["run_id"]
        (planning,) = scheduler.schedule_brain_turns()
        return run_id, planning

    run_id, planning = start("按钮要用蓝色", SESSION_CONTEXT_LIMIT)
    assert _payload(scheduler, planning)["session_id"] == "conv-a", "a session within the limit is kept"
    assert "fresh session" not in _payload(scheduler, planning)["prompt"]
    _finish(scheduler, planning, session_id="conv-a", turn_usage={"input_tokens": 5, "output_tokens": 1})
    run = next(r for r in scheduler.get_project_runs_overview(PROJECT)["runs"] if r["run_id"] == run_id)
    assert run["brain_usage"] == {"input_tokens": 5, "output_tokens": 1}, "only this run's turns"
    scheduler.cancel_run(project_id=PROJECT, run_id=run_id)

    _, planning = start("再改一版", SESSION_CONTEXT_LIMIT + 1)
    payload = _payload(scheduler, planning)
    assert payload["session_id"] is None
    assert "- Operator: 按钮要用蓝色" in payload["prompt"] and "- You: 记住了" in payload["prompt"]
    _finish(scheduler, planning, session_id="conv-b", context_tokens=30_000)
    assert _conversation_session(scheduler, conversation) == "conv-b"


def _review_event(scheduler, conn, run_id, event_type, **payload):
    scheduler._emit_event(
        conn=conn, event_type=event_type, severity="INFO", project_id=PROJECT, run_id=run_id, task_id="check-0",
        actor_kind="claude_brain", actor_id=BRAIN, summary="review", payload=payload,
    )


async def test_midrun_session_carries_progress_and_forgets_the_old_size(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    _instructions(scheduler, "DUTIES")
    conversation = _conversation(scheduler)
    run_id = scheduler.start_conversation_run(conversation, goal="Check every link", title="Links")["run"]["run_id"]
    planning, prompt = _turn(scheduler)
    assert prompt.count("Check every link") == 1
    assert "## Run goal" not in prompt and "## Task status" not in prompt
    _finish(scheduler, planning, session_id="conv-a", context_tokens=200_000)
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id="check-0", title="Scan links"),
    ])
    with scheduler.storage.transaction() as conn:
        _review_event(scheduler, conn, run_id, "task.rejected", feedback="Include redirects")
        _review_event(scheduler, conn, run_id, "task.accepted", review_summary="All links verified")
        _review_event(scheduler, conn, "other-run", "task.rejected", feedback="Unrelated feedback")
        carried = scheduler._carried_context_in_tx(conn, conversation)
        assert "Check every link" in carried and "Include redirects" in carried  # no messages or reports
        assert "## Last report" not in carried and "## Recent messages" not in carried
        status = conn.execute("SELECT status FROM tasks WHERE task_id = 'check-0'").fetchone()["status"]

    scheduler.write_milestone_report(
        project_id=PROJECT, run_id=run_id, brain_id=BRAIN, title="Links report", summary_md="- Scanned links",
    )
    scheduler.post_conversation_message(conversation, "Continue")
    turn, prompt = _turn(scheduler)
    assert _payload(scheduler, turn)["session_id"] == "conv-a" and "DUTIES" not in prompt
    _finish(scheduler, turn, session_id="conv-a", context_tokens=200_001)
    scheduler.post_conversation_message(conversation, "Progress?")
    turn, prompt = _turn(scheduler)
    assert _payload(scheduler, turn)["session_id"] is None
    assert "DUTIES" in prompt and "Call get_project_snapshot first" in prompt
    assert run_id in prompt and "Check every link" in prompt
    assert f"check-0 {status} (local-mock-1, attempt 1): Scan links" in prompt
    assert "## Run goal\nCheck every link\n\n## Task status\n- check-0" in prompt
    assert (
        "## Recent acceptances and rejections (oldest first)\n"
        "- check-0 task.rejected: Include redirects\n"
        "- check-0 task.accepted: All links verified\n\n## Last report\n"
    ) in prompt
    assert (
        "- Scanned links\n\n## Recent messages (oldest first)\n- Operator: Continue\n- Operator: Progress?"
    ) in prompt
    assert "Unrelated feedback" not in prompt
    _finish(scheduler, turn, session_id="conv-b")
    scheduler.post_conversation_message(conversation, "Next?")
    turn, prompt = _turn(scheduler)
    assert _payload(scheduler, turn)["session_id"] == "conv-b" and "DUTIES" not in prompt


@pytest.mark.parametrize("failure", ["ordinary", "quota", "restart"])
async def test_midrun_retry_keeps_a_large_session(broker, tmp_path, failure):
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    conversation = _conversation(scheduler)
    scheduler.start_conversation_run(conversation, goal="Check links")
    planning, _ = _turn(scheduler)
    _finish(scheduler, planning, session_id="conv-a", context_tokens=200_000)
    scheduler.post_conversation_message(conversation, "Progress?")
    turn, _ = _turn(scheduler)
    if failure == "restart":
        with scheduler.storage.transaction() as conn:
            conn.execute("UPDATE conversations SET context_tokens = 200001 WHERE conversation_id = ?", (conversation,))
            scheduler._finish_brain_turn(
                conn, dict(_brain_row(scheduler)), turn["diag_id"], ok=False, detail="restart", session_id=None,
                upto=None, now_ts=time.time(), counts=False,
            )
    else:
        quota = {"detail": "limit", "resets_at": None} if failure == "quota" else None
        _finish(scheduler, turn, session_id="conv-a", ok=False, context_tokens=200_001, quota=quota)
    brain = _brain_row(scheduler)
    assert brain["driver_state"] == "FAILED" and brain["turn_failures"] == int(failure == "ordinary")
    assert brain["turn_quota_waits"] == int(failure == "quota")
    retry, _ = _turn(scheduler, now_ts=time.time() + 86400)
    assert _payload(scheduler, retry)["session_id"] == "conv-a"


async def test_carried_context_prioritizes_goal_and_tasks_over_old_history(broker, tmp_path):
    from ma_broker.scheduling.brain_turns import CARRIED_CONTEXT_CHARS, CARRIED_GOAL_CHARS, CARRIED_TASKS

    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    conversation = _conversation(scheduler)
    goal = "长" * CARRIED_GOAL_CHARS + "tail"
    run_id = scheduler.start_conversation_run(conversation, goal=goal)["run"]["run_id"]
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
    tasks = [
        sample_task(project_id=PROJECT, run_id=run_id, task_id=f"check-{i}", title="Scan " + "x" * 100)
        for i in range(CARRIED_TASKS + 3)
    ]
    for offset in range(0, len(tasks), 10):
        scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=tasks[offset:offset + 10])
    for i in range(12):
        scheduler.post_conversation_message(conversation, f"message-{i} " + "y" * 500)
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE tasks SET status = 'ACCEPTED' WHERE task_id IN ('check-0', 'check-1', 'check-2', 'check-3')")
        for i in range(20):
            _review_event(scheduler, conn, run_id, "task.rejected", feedback=f"reason-{i} " + "z" * 500)
        carried = scheduler._carried_context_in_tx(conn, conversation)
    assert len(carried) <= CARRIED_CONTEXT_CHARS
    assert goal[:-4] in carried and "truncated" in carried
    assert f"get_project_snapshot(run_id={run_id}, compact=false)" in carried
    assert f"check-{CARRIED_TASKS - 1}" in carried and "3 more tasks omitted" in carried
    assert f"- check-{CARRIED_TASKS + 2} " in carried
    assert carried.count(" ACCEPTED (local-mock-1,") == 1
    assert "reason-19 " in carried and "reason-0 " not in carried
    assert "message-11 " in carried and "message-0 " not in carried


async def test_carried_messages_are_cut_only_when_the_limit_is_reached(broker, tmp_path):
    """B175: a promise at the end of a long message went missing although there was room for it."""
    from ma_broker.scheduling.brain_turns import CARRIED_CONTEXT_CHARS

    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    conversation = _conversation(scheduler)
    scheduler.post_conversation_message(conversation, "p" * 3000 + " promise-A")
    scheduler.post_conversation_message(conversation, "short one")
    with scheduler.storage.transaction() as conn:
        carried = scheduler._carried_context_in_tx(conn, conversation)
    assert "promise-A" in carried and "…" not in carried
    for i in range(3):
        scheduler.post_conversation_message(conversation, f"long-{i} " + "q" * 3900)
    with scheduler.storage.transaction() as conn:
        carried = scheduler._carried_context_in_tx(conn, conversation)
    assert CARRIED_CONTEXT_CHARS - 10 < len(carried) <= CARRIED_CONTEXT_CHARS
    assert "promise-A" in carried and "short one" in carried and carried.count("…") == 3  # the longest share the cut


async def test_reviews_wait_for_the_runs_other_work_but_hold_nothing_up(broker, tmp_path):
    from ma_broker.scheduling.brain_turns import REVIEW_HOLD_SEC

    scheduler = await _managed_turn_brain(broker, tmp_path, "claude_code")
    run_id = _plan(scheduler)
    (planning,) = scheduler.schedule_brain_turns()
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
    _code_is_ready(scheduler, planning)
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id=name, title=name, depends_on=deps)
        for name, deps in (("t-a", []), ("t-b", []), ("t-c", []), ("t-d", ["t-b"]))
    ])
    _finish(scheduler, planning, session_id="sess-2")
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "work-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": "local-mock-1", "executor_type": "mock", "adapter_mode": "cli_exec", "health": "READY",
            "permission_gaps": NO_GAPS,
            "health_detail": "", "capabilities": ["code_edit", "unit_test"], "max_concurrency": 3, "current_load": 0,
        }],
    })
    claims = {claim["task_spec"]["task_id"]: claim for claim in scheduler.claim_tasks(
        node_id="work-node", executor_ids=["local-mock-1"], max_items=3)}
    assert set(claims) == {"t-a", "t-b", "t-c"}

    def submit(task_id):
        scheduler.submit_report(make_report(claims[task_id], idempotency_key=f"key-{task_id}"))

    submit("t-a")
    assert scheduler.schedule_brain_turns() == [], "t-b and t-c are still being worked on"
    assert "reviewed together" in _brain_row(scheduler)["driver_detail"]
    (late,) = scheduler.schedule_brain_turns(now_ts=time.time() + REVIEW_HOLD_SEC + 1)
    assert len(_payload(scheduler, late)["event_seqs"]) == 1, "but not longer than the limit"
    _finish(scheduler, late, session_id="sess-2")
    submit("t-b")
    (needed,) = scheduler.schedule_brain_turns()
    assert len(_payload(scheduler, needed)["event_seqs"]) == 1, "t-d waits for t-b, so its review does not wait"
    _finish(scheduler, needed, session_id="sess-2")


async def test_a_review_does_not_wait_while_a_queued_task_needs_the_same_files(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "claude_code")
    run_id = _plan(scheduler)
    (planning,) = scheduler.schedule_brain_turns()
    _finish(scheduler, planning, session_id="sess-2")
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[
        sample_task(project_id=PROJECT, run_id=run_id, task_id=name, title=name, scope_paths=[path])
        for name, path in (("t-a", "src/a/**"), ("t-b", "src/b/**"), ("t-next", "src/a/x.py"))
    ])
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "work-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": "local-mock-1", "executor_type": "mock", "adapter_mode": "cli_exec", "health": "READY",
            "permission_gaps": NO_GAPS,
            "health_detail": "", "capabilities": ["code_edit"], "max_concurrency": 3, "current_load": 0,
        }],
    })
    claims = {claim["task_spec"]["task_id"]: claim for claim in scheduler.claim_tasks(
        node_id="work-node", executor_ids=["local-mock-1"], max_items=3)}
    assert set(claims) == {"t-a", "t-b"}, "t-next waits for t-a to be merged"
    scheduler.submit_report(make_report(claims["t-a"], idempotency_key="key-a"))
    assert len(scheduler.schedule_brain_turns()) == 1


async def test_a_finished_run_wakes_the_brain_only_when_its_report_is_missing(broker, tmp_path):
    scheduler = await _managed_turn_brain(broker, tmp_path, "claude_code")

    def complete(run_id, severity="SUCCESS"):
        with scheduler.storage.transaction() as conn:
            scheduler._emit_event(
                conn=conn, event_type="run.completed", severity=severity, project_id=PROJECT, run_id=run_id,
                actor_kind="broker", actor_id="scheduler", summary="completed",
            )

    run_id = _plan(scheduler)
    (planning,) = scheduler.schedule_brain_turns()
    _finish(scheduler, planning, session_id="sess-2")
    complete(run_id)
    (turn,) = scheduler.schedule_brain_turns()
    _finish(scheduler, turn, session_id="sess-2")
    scheduler.write_milestone_report(project_id=PROJECT, run_id=run_id, brain_id=BRAIN, title="done", summary_md="done")
    complete(run_id)
    assert scheduler.schedule_brain_turns() == [], "the report is written: nothing is left to do"
    complete(run_id, "WARN")
    assert len(scheduler.schedule_brain_turns()) == 1, "a problem at the end still needs the Brain"


# The Brain's instructions travel with the session: a turn's prompt carries them when its session has not read the
# current version. Nothing is written into the Brain's working directory.

def _instructions(scheduler, text):
    scheduler.set_brain_instructions({BRAIN: {"markdown": text, "prompt_hash": f"hash-{text}"}})


def _turn(scheduler, **schedule):
    (turn,) = scheduler.schedule_brain_turns(**schedule)
    return turn, _payload(scheduler, turn)["prompt"]


def _first_prompt(scheduler):
    row = scheduler.storage.query_one("SELECT payload_json FROM node_diagnostics WHERE kind = 'brain_turn' ORDER BY rowid")
    return json.loads(row["payload_json"])["prompt"]


async def test_a_session_reads_the_brain_instructions_once_per_version_and_each_conversation_separately(broker, tmp_path):
    app = broker[0]
    _instructions(app.state.scheduler, "DUTIES-1")
    scheduler = await _managed_turn_brain(broker, tmp_path, "codex")
    assert "<brain-instructions>\nDUTIES-1\n</brain-instructions>" in _first_prompt(scheduler), "a fresh session gets them"
    assert scheduler.storage.query_all("SELECT 1 FROM node_diagnostics WHERE kind = 'write_instructions'") == []

    scheduler.post_operator_message(BRAIN, PROJECT, "again")
    turn, prompt = _turn(scheduler)
    assert "DUTIES-1" not in prompt and "You read them earlier in this conversation" in prompt
    _finish(scheduler, turn, session_id="sess-1")

    _instructions(scheduler, "DUTIES-2")
    conversation = _conversation(scheduler)
    scheduler.post_conversation_message(conversation, "对话")
    turn, prompt = _turn(scheduler)
    assert "<brain-instructions>\nDUTIES-2\n</brain-instructions>" in prompt, "a conversation's session is its own slot"
    _finish(scheduler, turn, session_id="conv-a")

    scheduler.post_operator_message(BRAIN, PROJECT, "after the canvas changed")
    turn, prompt = _turn(scheduler)
    assert "DUTIES-2" in prompt and "replace any earlier copy in this conversation" in prompt, "a change is sent again"
    _finish(scheduler, turn, session_id="sess-1")
    for post in (lambda: scheduler.post_operator_message(BRAIN, PROJECT, "once more"),
                 lambda: scheduler.post_conversation_message(conversation, "再来")):
        post()
        turn, prompt = _turn(scheduler)
        assert "DUTIES" not in prompt, "once per version and session"
        _finish(scheduler, turn)


async def test_a_turn_that_failed_is_given_the_brain_instructions_again(broker, tmp_path):
    _instructions(broker[0].state.scheduler, "DUTIES")
    scheduler = await _managed_turn_brain(broker, tmp_path, "claude_code")
    _plan(scheduler)
    planning, prompt = _turn(scheduler)
    assert "DUTIES" in prompt, "a new batch opens a fresh session"
    _finish(scheduler, planning, ok=False, session_id="sess-new")
    retry, prompt = _turn(scheduler, now_ts=time.time() + 120)
    assert _payload(scheduler, retry)["session_id"] == "sess-new" and "DUTIES" in prompt
    _finish(scheduler, retry, session_id="sess-new")
    scheduler.post_operator_message(BRAIN, PROJECT, "next")
    assert "DUTIES" not in _turn(scheduler)[1]


async def test_a_session_the_cli_compacted_is_given_the_brain_instructions_again(broker, tmp_path):
    _instructions(broker[0].state.scheduler, "DUTIES")
    scheduler = await _managed_turn_brain(broker, tmp_path, "claude_code")
    conversation = _conversation(scheduler)
    posts = {"sess-1": lambda: scheduler.post_operator_message(BRAIN, PROJECT, "more"),
             "conv-a": lambda: scheduler.post_conversation_message(conversation, "更多")}

    def given(session, **reported):
        """Whether the slot's next turn carries the text; the turn then ends reporting `reported`."""
        posts[session]()
        turn, prompt = _turn(scheduler)
        _finish(scheduler, turn, session_id=session, **reported)
        return "<brain-instructions>" in prompt

    for session in posts:  # the Brain's own session and a conversation's are separate slots
        given(session, context_tokens=300_000)
        assert not given(session, context_start_tokens=310_000, context_tokens=320_000), "a session that grew"
        assert not given(session, context_tokens=120_000), "the turn that shrank had read them"
        assert given(session, context_start_tokens=130_000, context_tokens=140_000), "sent again after it shrank"
        assert not given(session, context_tokens=150_000, context_compacted=True)
        assert given(session, context_tokens=160_000, context_compacted=True), "the Worker saw it compact"
        assert given(session, context_tokens=170_000), "also when it compacted in the turn that carried them"
        assert not given(session, context_tokens=180_000)

    _plan(scheduler)
    planning, prompt = _turn(scheduler)
    assert _payload(scheduler, planning)["session_id"] is None and "<brain-instructions>" in prompt
    _finish(scheduler, planning, session_id="sess-new", context_start_tokens=20_000, context_tokens=25_000)
    posts["sess-new"] = posts["sess-1"]
    assert not given("sess-new", context_tokens=30_000), "a fresh session starts small: that is not a compaction"


@pytest.mark.parametrize("executor, published, expected", [
    # AGY takes its prompt as a command-line argument, which Windows limits: it fetches the text with the tool.
    ("agy", True, "Call get_brain_instructions before anything else"),
    ("codex", False, "No canvas has your Agent as a Brain"),
])
async def test_a_brain_that_is_not_given_the_text_is_told_where_it_is(broker, tmp_path, executor, published, expected):
    if published:
        _instructions(broker[0].state.scheduler, "DUTIES")
    scheduler = await _managed_turn_brain(broker, tmp_path, executor)
    assert expected in _first_prompt(scheduler) and "DUTIES" not in _first_prompt(scheduler)


async def test_a_brain_reads_only_its_own_instructions_and_reading_them_takes_nothing_over(broker):
    app, studio, _, operator = broker
    scheduler = app.state.scheduler
    token = await create_brain(studio, operator, BRAIN, [PROJECT])
    mine = "MINE " * 8000  # the size of a real two-canvas Brain: the tool returns all of it, not a compact view
    scheduler.set_brain_instructions({
        BRAIN: {"markdown": mine, "prompt_hash": "h1"}, "someone-else": {"markdown": "THEIRS", "prompt_hash": "h2"},
    })
    read = await studio.get("/api/v1/brain/instructions", headers={"Authorization": f"Bearer {token}"})
    assert read.json() == {"instructions": mine, "prompt_hash": "h1"}
    assert _brain_row(scheduler)["last_seen_at"] is None, "reading is not an interactive session taking the events"
    mcp = mcp_server.create_mcp_server(mcp_server.BrokerBrainClient(scheduler=scheduler, token=token))
    assert (await mcp.call_tool("get_brain_instructions", {})).structured_content == read.json()
    scheduler.set_brain_instructions({BRAIN: None})
    assert (await mcp.call_tool("get_brain_instructions", {})).structured_content["instructions"] is None
    assert scheduler.brain_instructions("someone-else")["markdown"] == "THEIRS", "an Agent not named keeps its row"


async def test_only_what_somebody_waits_for_wakes_the_planners_machine(broker, tmp_path):
    """The signal brings the Worker's next poll forward; the poll decides about a turn, as before."""
    scheduler = await _managed_turn_brain(broker, tmp_path, "claude_code")
    signals, others = scheduler.worker_queue("brain-node"), scheduler.worker_queue("other-node")

    def woken():
        found = []
        while not signals.empty():
            found.append(signals.get_nowait()["type"])
        return found

    scheduler.post_operator_message(BRAIN, PROJECT, "How is it going?")
    assert woken() == ["brain.wake"]
    (turn,) = scheduler.get_worker_runtime_config("brain-node")["pending_diagnostics"]
    assert turn["kind"] == "brain_turn" and woken() == [], "the poll that starts the turn asks for no other"

    # A message during the turn waits for its end, which wakes the machine again.
    scheduler.post_operator_message(BRAIN, PROJECT, "And the tests?")
    assert woken() == ["brain.wake"] and scheduler.get_worker_runtime_config("brain-node")["pending_diagnostics"] == []
    _finish(scheduler, turn, session_id="sess-1")
    assert "brain.wake" in woken()
    (turn,) = scheduler.get_worker_runtime_config("brain-node")["pending_diagnostics"]
    _finish(scheduler, turn, session_id="sess-1")
    woken()

    scheduler.set_brain_managed(BRAIN, enabled=False, workdir=None)
    woken()
    scheduler.post_operator_message(BRAIN, PROJECT, "Nobody is there")
    assert woken() == [] and others.empty()
