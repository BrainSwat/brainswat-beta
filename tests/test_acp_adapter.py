"""F43: the ACP adapter against a scripted agent that replays a recorded OpenCode session."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.schemas import validate_payload
from ma_worker.adapters import AcpAdapter, ExecutionHandle, ExecutionInvocation
from ma_worker.adapters.acp_adapter import RECORD_ENV, _Round
from ma_worker.daemon import build_adapters_from_config
from ma_worker.discovery import discover_host_tools

TESTS = Path(__file__).parent
FIXTURE = TESTS / "fixtures" / "acp-opencode-session.jsonl"
MOCK_COMMAND = [sys.executable, str(TESTS / "acp_mock_agent.py")]
TASK = "The function add in calc.py subtracts instead of adding. Fix it."
FINAL_MESSAGE = "DONE. Fixed `add` in `calc.py` to return the sum (`a + b`)."


@pytest.fixture
def invocation(tmp_path):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    prompt = tmp_path / "prompt.md"
    prompt.write_text(TASK, encoding="utf-8")
    return ExecutionInvocation(
        task_id="t-acp", attempt_no=1, lease_id="lease-1", worktree_path=worktree, prompt_file=prompt,
        output_summary_path=artifacts / "summary.json", artifact_dir=artifacts, timeout_sec=120,
        task_spec={"scope": {"paths": ["calc.py", "src/**"]}},
    )


@pytest.fixture
def agent(tmp_path, monkeypatch):
    """Configure the mock agent's scenario; returns (make adapter, messages the agent received so far)."""
    log = tmp_path / "agent-received.jsonl"
    monkeypatch.setenv("MOCK_ACP_LOG", str(log))
    monkeypatch.delenv(RECORD_ENV, raising=False)

    def make(scenario: dict | None = None, **adapter_kwargs) -> AcpAdapter:
        monkeypatch.setenv("MOCK_ACP_SCENARIO", json.dumps(scenario or {}))
        return AcpAdapter("acp-1", command=MOCK_COMMAND, local_root=tmp_path / "worker", **adapter_kwargs)

    def received(method: str | None = None) -> list[dict]:
        messages = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []
        return [m for m in messages if method is None or m.get("method") == method]

    return make, received


async def run_round(adapter: AcpAdapter, handle: ExecutionHandle) -> list:
    return [event async for event in adapter.stream_events(handle)]


def prompt_text(request: dict) -> str:
    return request["params"]["prompt"][0]["text"]


def test_recording_fixture_holds_no_private_paths_or_ids():
    text = FIXTURE.read_text(encoding="utf-8")
    assert not re.search(r"/home/|/Users/|\\\\Users\\\\|/tmp/|ses_[A-Za-z0-9]{8}|msg_[A-Za-z0-9]{8}", text)


def test_recorded_session_runs_to_a_summary_with_progress_and_usage(invocation, agent, tmp_path, monkeypatch):
    make, received = agent
    adapter = make({"write": {"calc.py": "def add(a, b):\n    return a + b\n"}})

    async def run():
        handle = await adapter.start(invocation)
        events = await run_round(adapter, handle)
        return handle, events, await adapter.collect_summary(handle), await adapter.probe()

    handle, events, summary, profile = asyncio.run(run())

    assert [e.kind for e in events][::len(events) - 1] == ["started", "finished"]
    progress = [e.message for e in events if e.kind == "progress"]
    # One line per tool call and one per finished message: no chunk-by-chunk stream, no thoughts, and the
    # tool locations are worktree-relative.
    assert progress == ["🔧 read calc.py", "🔧 edit calc.py", f"💬 {FINAL_MESSAGE}"]
    assert (invocation.worktree_path / "calc.py").read_text(encoding="utf-8").endswith("a + b\n")
    assert (summary.executor_status, summary.summary) == ("SUCCESS", FINAL_MESSAGE)
    assert (summary.session_id, summary.model) == ("mock-session-1", "opencode/big-pickle")
    # The recorded cost is 0, so no cost is reported.
    assert handle.backend_ref["usage"] == {
        "input_tokens": 3193, "output_tokens": 115, "cache_read_tokens": 17408, "reasoning_tokens": 85, "num_turns": 1,
    }
    initialize, new_session = received("initialize")[0]["params"], received("session/new")[0]["params"]
    assert initialize["clientCapabilities"] == {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
    assert new_session == {"cwd": str(invocation.worktree_path), "mcpServers": []}
    assert prompt_text(received("session/prompt")[0]) == TASK
    assert "opencode/iceman-free" in profile.available_models and profile.supported_sandboxes == ["workspace-write"]
    assert not (tmp_path / "worker" / "acp-recordings").exists()  # recording is off unless asked for
    monkeypatch.setattr("ma_worker.discovery.shutil.which", lambda name: None)  # no real CLI is probed
    validate_payload("worker-profile.schema.json", {
        "schema_version": "1.0", "node_id": "node-1", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [profile.to_registration_dict()], "discovered_tools": discover_host_tools(include_mock=False),
    })


def test_configured_model_is_applied_through_the_session_option_or_refused(invocation, agent):
    make, received = agent

    async def run(model: str):
        adapter = make(model_hint=model)
        handle = await adapter.start(invocation)
        events = await run_round(adapter, handle)
        return handle, events[-1], await adapter.collect_summary(handle)

    _handle, last, summary = asyncio.run(run("opencode/iceman-free"))
    assert (last.kind, summary.model) == ("finished", "opencode/iceman-free")
    assert received("session/set_config_option")[0]["params"] == {
        "sessionId": "mock-session-1", "configId": "model", "value": "opencode/iceman-free",
    }

    handle, last, _summary = asyncio.run(run("no-such-model"))
    assert (last.kind, last.stage) == ("failed", "FAILED_ENVIRONMENT")
    assert handle.backend_ref["environment_failure"]["category"] == "executor_config"
    assert len(received("session/prompt")) == 1  # the refused model never reached a prompt


GLM, FLINT = "opencode/iceman-free", "opencode/flint-v1.1-free"  # two models of the recorded session


@pytest.mark.parametrize(("model", "card", "task", "scenario", "sent", "used", "note"), [
    (GLM, "high", "", {}, ["high"], "high", ""),
    (GLM, "high", "low", {}, ["low"], "low", ""),
    (GLM, "", "", {}, [], "", ""),
    (GLM, "max", "", {}, [], "", "offers no effort 'max'; it runs with its default"),
    (GLM, "high", "medium", {}, ["high"], "high", "offers no effort 'medium'; it runs with high"),
    (FLINT, "high", "", {}, [], "", "offers no effort 'high'; it runs with its default"),
    (GLM, "high", "", {"refuse_effort": True}, ["high"], "", "refused effort 'high'"),
])
def test_effort_is_set_only_when_the_model_offers_it_and_never_fails_a_task(
    invocation, agent, model, card, task, scenario, sent, used, note,
):
    make, received = agent
    adapter = make({"efforts": {GLM: ["low", "high"]}, **scenario}, model_hint=model, reasoning_effort=card)

    async def run():
        handle = await adapter.start(replace(invocation, reasoning_effort=task))
        return await run_round(adapter, handle), await adapter.collect_summary(handle)

    events, summary = asyncio.run(run())
    assert events[-1].kind == "finished"
    changes = [m["params"] for m in received("session/set_config_option")]
    assert [c["value"] for c in changes if c["configId"] == "effort"] == sent
    assert (summary.model, summary.reasoning_effort) == (model, used)
    notes = [e.message for e in events if "effort" in e.message]
    assert len(notes) == bool(note) and note in "".join(notes)


def test_fix_round_leaves_the_level_an_earlier_round_set(invocation, agent):
    make, received = agent
    adapter = make({"efforts": {GLM: ["low", "high"]}}, model_hint=GLM)
    state = _Round(invocation, asyncio.Queue(), session_id="s-1")

    class Connection:
        calls: list = []

        async def call(self, method, params, _timeout):
            self.calls.append((method, params["value"]))

    options = [{"id": "effort", "category": "thought_level", "currentValue": "low",
                "options": [{"value": v} for v in ("low", "high", "default")]}]
    assert asyncio.run(adapter._apply_effort(Connection(), state, options)) == ""
    assert Connection.calls == [("session/set_config_option", "default")]


def test_model_probe_reads_the_configured_models_effort_levels_and_puts_the_model_back(agent):
    make, received = agent
    scenario = {"efforts": {GLM: ["low", "high"]}}

    def probed(**kwargs):
        adapter = make(scenario, **kwargs)
        before = asyncio.run(adapter.probe()).to_registration_dict()
        assert "effort_levels" not in before and before["reasoning_effort"] == kwargs.get("reasoning_effort", "")
        asyncio.run(adapter.probe_models())
        return asyncio.run(adapter.probe()).to_registration_dict()

    profile = probed(model_hint=GLM, reasoning_effort="high")
    assert (profile["effort_levels"], profile["reasoning_effort"]) == (["low", "high"], "high")
    assert [m["params"]["value"] for m in received("session/set_config_option")] == [GLM, "opencode/big-pickle"]
    assert received()[-1]["method"] == "session/close" and not received("session/prompt")
    # A level the model lacks is not reported as the executor's effort: tasks do not run with it.
    assert probed(model_hint=GLM, reasoning_effort="max")["reasoning_effort"] == ""
    assert probed(model_hint=FLINT, reasoning_effort="high")["effort_levels"] == []
    assert "effort_levels" not in probed(model_hint="custom/unlisted")


def ask(kind: str, path: str) -> dict:
    options = [
        {"optionId": "always", "name": "Always", "kind": "allow_always"},
        {"optionId": "once", "name": "Allow", "kind": "allow_once"},
        {"optionId": "no", "name": "Reject", "kind": "reject_once"},
    ]
    call = {"toolCallId": "t1", "kind": kind, "locations": [{"path": path}]}
    return {"method": "session/request_permission", "params": {"toolCall": call, "options": options}}


@pytest.mark.parametrize(("level", "answers"), [
    ("", "once no once once"), ("read", "no no no once"), ("edit", "once no once no"),
    ("edit_net", "once no once once"), ("full", "once once once once"),
])
def test_permission_requests_are_answered_from_the_level(invocation, agent, level, answers):
    make, received = agent
    adapter = make({"requests": [
        ask("edit", str(invocation.worktree_path / "src" / "a.py")),
        ask("edit", str(invocation.worktree_path.parent / "elsewhere.txt")), ask("execute", ""), ask("fetch", ""),
    ]})

    async def run():
        return await run_round(adapter, await adapter.start(replace(invocation, permission_level=level)))

    assert asyncio.run(run())[-1].kind == "finished"
    given = [m["result"]["outcome"] for m in received() if str(m.get("id", "")).startswith("agent-")]
    assert [answer.get("optionId") for answer in given] == answers.split()
    # Nothing holds an agent to these answers, so the profile promises none of the limits.
    assert asyncio.run(adapter.probe()).permission_gaps == {
        "read": ["write"], "edit": ["write", "network"], "edit_net": ["write"], "full": [],
    }


def test_permission_requests_are_answered_from_the_task_scope(invocation, agent):
    make, received = agent
    worktree = invocation.worktree_path
    adapter = make({"requests": [
        ask("edit", str(worktree / "src" / "a.py")),              # inside scope.paths
        ask("edit", str(worktree / "README.md")),                 # in the worktree, outside scope.paths
        ask("edit", str(worktree.parent / "elsewhere.txt")),      # outside the worktree
        ask("edit", str(invocation.output_summary_path)),         # the summary file the task asks for
        ask("read", str(worktree.parent / "elsewhere.txt")),      # reading is not a scope matter
    ]})

    async def run():
        handle = await adapter.start(invocation)
        return await run_round(adapter, handle)

    events = asyncio.run(run())
    assert events[-1].kind == "finished"
    answers = [m["result"]["outcome"] for m in received() if str(m.get("id", "")).startswith("agent-")]
    assert [a.get("optionId") for a in answers] == ["once", "no", "no", "once", "once"]
    denied = [e.message for e in events if e.message.startswith("⛔")]
    assert denied == ["⛔ Denied edit: README.md is outside the task scope",
                      "⛔ Denied edit: elsewhere.txt is outside the task worktree"]


def test_unknown_agent_request_gets_method_not_found(invocation, agent):
    make, received = agent
    adapter = make({"requests": [{"method": "fs/read_text_file", "params": {"path": "/etc/hostname"}}]})

    async def run():
        handle = await adapter.start(invocation)
        return await run_round(adapter, handle)

    assert asyncio.run(run())[-1].kind == "finished"
    answer = next(m for m in received() if m.get("id") == "agent-0")
    assert answer["error"]["code"] == -32601 and "result" not in answer


def test_authentication_required_names_the_agents_login(invocation, agent):
    make, _received = agent
    adapter = make({"auth_required": True})

    async def run():
        handle = await adapter.start(invocation)
        events = await run_round(adapter, handle)
        return handle, events[-1], await adapter.probe()

    handle, last, profile = asyncio.run(run())
    assert (last.kind, last.stage) == ("failed", "FAILED_ENVIRONMENT")
    assert "requires login" in last.message and "opencode auth login" in last.message
    assert handle.backend_ref["environment_failure"] == {
        "deterministic": True, "category": "login", "detail": last.message,
    }
    assert (profile.health, profile.health_detail) == ("DEGRADED", last.message)


def test_agent_exiting_mid_turn_fails_the_round_and_keeps_its_stderr(invocation, agent):
    make, _received = agent
    adapter = make({"exit_mid_turn": 3})

    async def run():
        handle = await adapter.start(invocation)
        return (await run_round(adapter, handle))[-1]

    last = asyncio.run(run())
    assert (last.kind, last.stage) == ("failed", "FAILED_EXECUTOR")
    assert "exited (code 3) before finishing the turn" in last.message
    diagnostics = (invocation.artifact_dir / "acp-diagnostics.log").read_text(encoding="utf-8")
    assert "provider connection lost" in diagnostics


def test_cancel_sends_session_cancel_and_stops_the_agent(invocation, agent):
    make, received = agent
    adapter = make({"wait_for_cancel": True})

    async def run():
        handle = await adapter.start(invocation)
        kinds = []
        async for event in adapter.stream_events(handle):
            kinds.append(event.kind)
            if event.message.startswith("🔧"):  # the agent is inside the turn
                await adapter.cancel(handle, "operator cancelled")
        return handle, kinds, await adapter.collect_summary(handle)

    handle, kinds, summary = asyncio.run(run())
    assert kinds[-1] == "cancelled" and summary.executor_status == "CANCELLED"
    assert received("session/cancel")[0]["params"] == {"sessionId": "mock-session-1"}
    assert handle.backend_ref["managed"].proc.returncode is not None


def test_fix_round_resumes_the_earlier_session_with_the_feedback_only(invocation, agent):
    make, received = agent
    adapter = make()

    async def run():
        handle = await adapter.start(invocation)
        await run_round(adapter, handle)
        handle = await adapter.send_followup(handle, "The test still fails: 1 + 2 gave -1")
        events = await run_round(adapter, handle)
        return events[-1], await adapter.collect_summary(handle)

    last, summary = asyncio.run(run())
    assert (last.kind, summary.session_id) == ("finished", "mock-session-1")
    assert received("session/resume")[0]["params"]["sessionId"] == "mock-session-1"
    assert len(received("session/new")) == 1
    followup = prompt_text(received("session/prompt")[1])
    assert "1 + 2 gave -1" in followup and TASK not in followup


@pytest.mark.parametrize("scenario", [
    {"capabilities": {"loadSession": False}},  # the agent cannot resume
    {"resume_error": True},                    # it can, but this session is gone
])
def test_fix_round_without_a_resumable_session_resends_the_full_task(invocation, agent, scenario):
    make, received = agent
    adapter = make(scenario)

    async def run():
        # The handle the Worker builds for a later attempt: only the earlier session id is known.
        previous = ExecutionHandle("lease-1", "acp-1", invocation, backend_ref={"session_id": "gone-session"})
        handle = await adapter.send_followup(previous, "The test still fails: 1 + 2 gave -1")
        return (await run_round(adapter, handle))[-1], await adapter.collect_summary(handle)

    last, summary = asyncio.run(run())
    assert (last.kind, summary.session_id) == ("finished", "mock-session-1")
    sent = prompt_text(received("session/prompt")[0])
    assert TASK in sent and "1 + 2 gave -1" in sent


def test_non_protocol_output_is_ignored_and_recorded_when_asked(invocation, agent, tmp_path, monkeypatch):
    make, _received = agent
    monkeypatch.setenv(RECORD_ENV, "1")
    adapter = make({"noise": True})

    async def run():
        handle = await adapter.start(invocation)
        return (await run_round(adapter, handle))[-1], await adapter.collect_summary(handle)

    last, summary = asyncio.run(run())
    assert (last.kind, summary.summary) == ("finished", FINAL_MESSAGE)
    diagnostics = (invocation.artifact_dir / "acp-diagnostics.log").read_text(encoding="utf-8")
    assert "INFO service=acp starting" in diagnostics and "config file not found" in diagnostics
    (recording,) = (tmp_path / "worker" / "acp-recordings").glob("t-acp-a1-acp-*.jsonl")
    lines = [json.loads(line) for line in recording.read_text(encoding="utf-8").splitlines()]
    assert {"out", "in", "err"} == {entry["dir"] for entry in lines}
    assert json.loads(lines[0]["line"])["method"] == "initialize"
    assert str(tmp_path) not in summary.summary  # the recording's location never reaches a report


def test_agent_that_never_answers_the_handshake_fails_as_environment(invocation, agent):
    make, _received = agent
    adapter = make({"silent": True})
    adapter.handshake_timeout_sec = 0.2

    async def run():
        handle = await adapter.start(invocation)
        return (await run_round(adapter, handle))[-1]

    last = asyncio.run(run())
    assert (last.kind, last.stage) == ("failed", "FAILED_ENVIRONMENT")
    assert "did not answer initialize" in last.message


def test_acp_executor_is_configured_by_its_launch_command(tmp_path):
    cfg = BrokerConfig(data_dir=tmp_path / "broker")
    storage = BrokerStorage(cfg.db_path)
    try:
        scheduler = BrokerScheduler(storage, cfg)
        pairing = scheduler.create_pairing_token()
        scheduler.pair_worker_node(pairing_token=pairing["pairing_token"], node_id="node-1", discovered_tools=[])
        saved = scheduler.upsert_node_executor("node-1", {
            "agent_id": "opencode-1", "executor_type": "acp", "command": "opencode acp", "model_hint": "m1",
            "reasoning_effort": "Minimal",
        })["executor"]
        assert saved["reasoning_effort"] == "minimal"  # an ACP agent names its own levels
        assert (saved["command"], saved["binary"]) == (["opencode", "acp"], "opencode")
        with pytest.raises(ValueError, match="requires command"):
            scheduler.upsert_node_executor("node-1", {"agent_id": "acp-2", "executor_type": "acp"})
    finally:
        storage.close()

    (adapter,) = build_adapters_from_config(
        WorkerConfig(local_root=tmp_path / "worker", enabled_executors=[saved])
    ).values()
    assert isinstance(adapter, AcpAdapter)
    assert (adapter.command, adapter.model_hint, adapter.reasoning_effort) == (["opencode", "acp"], "m1", "minimal")
    assert adapter.instruction_file == "AGENTS.md"  # OpenCode reads AGENTS.md


def test_model_probe_lists_models_and_default_without_prompting(agent):
    make, received = agent
    adapter = make()
    assert adapter.model_probe_due()
    asyncio.run(adapter.probe_models())
    assert not adapter.model_probe_due()

    profile = asyncio.run(adapter.probe())
    assert profile.available_models[0] == "opencode/big-pickle" and len(profile.available_models) == 11
    assert profile.default_model == "opencode/big-pickle" and profile.models_detail == ""
    # No prompt, so no model call: the session is opened in an empty directory and closed.
    assert [m["method"] for m in received()] == ["initialize", "session/new", "session/close"]
    (new,) = received("session/new")
    assert new["params"]["mcpServers"] == [] and not any(Path(new["params"]["cwd"]).iterdir())
    assert received("session/close")[0]["params"] == {"sessionId": "mock-session-1"}
    # The same directory every time, so an agent that records each directory as a project records one.
    asyncio.run(make().probe_models())
    assert [m["params"]["cwd"] for m in received("session/new")] == [new["params"]["cwd"]] * 2


def test_a_reconfigured_executor_keeps_the_models_read_before_until_it_reads_them_again(tmp_path):
    from ma_worker.daemon import WorkerDaemon

    def entry(**fields):
        return {"agent_id": "acp-1", "executor_type": "acp", "command": MOCK_COMMAND, "enabled": True, **fields}

    daemon = WorkerDaemon(WorkerConfig(node_id="n-1", local_root=tmp_path, enabled_executors=[entry(model_hint="a")]))
    old = daemon.adapters["acp-1"]
    old._models, old._effort_levels = ["a", "b"], ["low"]
    seen = []
    for fields in ({"model_hint": "a", "reasoning_effort": "low"}, {"model_hint": "b"},
                   {"model_hint": "b", "command": [*MOCK_COMMAND, "--other"]}):
        assert daemon.apply_dynamic_executors([entry(**fields)], managed=True)
        adapter = daemon.adapters["acp-1"]
        assert adapter.model_probe_due()
        seen.append((adapter._models, adapter._effort_levels))
    # Another model has levels of its own, and another command is another agent.
    assert seen == [(["a", "b"], ["low"]), (["a", "b"], None), ([], None)]


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ({"silent": True}, "Timed out after 0.5s waiting for "),
        ({"auth_required": True}, "Not logged in"),
        ({"exit_on_new": 3}, "Exited (code 3) before answering session/new"),
        ({"no_model_option": True}, "The agent offers no model option"),
    ],
)
def test_model_probe_failure_gives_a_reason_and_keeps_the_executor_ready(agent, scenario, reason):
    make, _received = agent
    adapter = make(scenario)
    if scenario.get("silent"):
        adapter.model_probe_timeout_sec = 0.5  # only the agent that never answers waits for the limit
    adapter._models = ["kept/model"]  # read earlier: a failed refresh keeps it
    asyncio.run(adapter.probe_models())
    profile = asyncio.run(adapter.probe())
    assert profile.health == "READY" and profile.models_detail.startswith(reason)
    assert profile.available_models == ["kept/model"]
    assert profile.to_registration_dict()["models_detail"] == profile.models_detail


def test_worker_probes_models_on_registration_and_refreshes_them_on_request(agent, tmp_path, monkeypatch):
    import httpx

    from ma_core.serve import create_unified_app
    from ma_worker.daemon import WorkerDaemon

    make, received = agent
    monkeypatch.setattr("ma_worker.daemon.discover_host_tools", lambda: [])

    async def exercise():
        app = create_unified_app(
            BrokerConfig(data_dir=tmp_path / "broker", network_mode="local"),
            auto_seed_project=False, start_local_worker=False,
        )
        sched = app.state.scheduler
        transport = httpx.ASGITransport(app=app)
        adapter = make()
        daemon = WorkerDaemon(
            WorkerConfig(node_id="test-node", local_root=tmp_path / "worker", broker_url="http://localhost"),
            adapters={adapter.agent_id: adapter}, transport=transport,
        )
        try:
            await daemon.register_node()  # reports at once (no models yet) and starts the probe beside it
            assert sched.list_workers()[0]["executors"][0]["available_models"] == []
            for _ in range(400):  # the probe runs in the background and asks for a re-registration when done
                if daemon._reregister_due:
                    break
                await asyncio.sleep(0.05)
            assert daemon._reregister_due and not daemon._model_probes
            await daemon.register_node()
            (executor,) = sched.list_workers()[0]["executors"]
            assert (executor["default_model"], len(executor["available_models"])) == ("opencode/big-pickle", 11)
            assert len(received("session/new")) == 1

            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                request = asyncio.create_task(client.post(f"/api/live/agents/{adapter.agent_id}/refresh-models"))
                signal = await asyncio.wait_for(sched.worker_queue("test-node").get(), timeout=5)
                assert signal["kind"] == "refresh_models"
                await daemon.sync_remote_config_and_diagnostics()
                await asyncio.gather(*daemon._background_tasks)
                response = await asyncio.wait_for(request, timeout=20)
            assert response.status_code == 200, response.text
            assert response.json()["default_model"] == "opencode/big-pickle"
            assert response.json()["models_detail"] == ""
            assert len(received("session/new")) == 2 and not received("session/prompt")
        finally:
            app.state.storage.close()

    asyncio.run(exercise())
