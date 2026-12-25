"""Claude Brain execution through a fake executable and the signed Worker API."""

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import pytest

from helpers import python_cli, sample_project_cfg
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.messages import text
from ma_core.serve import create_unified_app
from ma_worker import brain_supervisor
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
from ma_worker.brain_provision import store_brain_token
from ma_worker.brain_supervisor import RESUME_WAKE_PROMPT, WAKE_PROMPT, supervise_brain
from ma_worker.daemon import WorkerDaemon


SESSION = "f1644042-19d8-4c07-a059-dc29355f29a7"
SHORT = "f1644042"
BRAIN = "planner-a"
BACKGROUND = {"kind": "background", "name": f"ma-brain-{BRAIN}", "sessionId": SESSION, "shortId": SHORT}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text('''
import json
import os
import sys
from pathlib import Path

root = Path(os.environ["FAKE_CLAUDE_STATE"])
state = json.loads((root / "responses.json").read_text())
args = sys.argv[1:]
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps({"args": args, "cwd": os.getcwd()}) + "\\n")
if args == ["agents", "--json"]:
    launch_marker = root / "launched"
    entries = state["agents"]
    if launch_marker.exists():
        query = int(launch_marker.read_text())
        launch_marker.write_text(str(query + 1))
        responses = state.get("after_launch_queries", [])
        entries = responses[query] if query < len(responses) else state["after_launch"]
    print(json.dumps(entries))
elif args[0] == "--bg":
    (root / "launched").write_text("0")
    print(state["launch_output"], file=sys.stderr if state.get("launch_code") else sys.stdout)
    sys.exit(state.get("launch_code", 0))
elif args[0] == "stop":
    print(state.get("stop_output", "Stopped"))
    sys.exit(state.get("stop_code", 0))
elif args[0] == "-p":
    with (root / "prompts.jsonl").open("a") as log:
        log.write(json.dumps(sys.stdin.read()) + "\\n")
    print(json.dumps({"type": "result", "session_id": state["turn_session_id"],
                      "is_error": bool(state.get("launch_code")), "result": state["launch_output"]}))
    sys.exit(state.get("launch_code", 0))
else:
    sys.exit(99)
''', encoding="utf-8")
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))  # never read the real transcripts
    workdir = tmp_path / "Brain folder"
    workdir.mkdir()

    def responses(**overrides):
        (tmp_path / "launched").unlink(missing_ok=True)
        state = {
            "agents": [],
            "turn_session_id": SESSION,
            "launch_output": f"Started background session {SESSION}\nAttach with: claude attach {SHORT}",
            "after_launch": [{
                **BACKGROUND, "id": SHORT, "cwd": str(workdir),
                "startedAt": time.time_ns() // 1_000_000, "status": "idle",
            }],
            **overrides,
        }
        (tmp_path / "responses.json").write_text(json.dumps(state))

    def calls():
        path = tmp_path / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    async def run(action, **fields):
        return await supervise_brain(
            {"action": action, "brain_id": BRAIN, "workdir": str(workdir), **fields},
            local_root=tmp_path / "worker", broker_url="http://broker",
        )

    responses()
    with python_cli(claude, name="claude"):
        yield workdir, responses, calls, run


@pytest.mark.anyio
async def test_launch_uses_workdir_and_restricted_tools(fake_claude):
    workdir, _, calls, run = fake_claude
    local_root = workdir.parent / "worker"
    token_file = store_brain_token(local_root, BRAIN, os.urandom(32).hex())
    config = workdir / ".mcp.json"
    config.write_text(json.dumps({"mcpServers": {"other": {"command": "other"}}}))
    outcome = await run("start")
    assert outcome["driver_state"] == "RUNNING"
    assert (outcome["session_id"], outcome["short_id"]) == (SESSION, SHORT)
    assert next(call for call in calls() if call["args"][0] == "--bg") == {
        "cwd": str(workdir),
        "args": [
            "--bg", "--name", f"ma-brain-{BRAIN}", "--mcp-config", str(config), "--strict-mcp-config",
            "--permission-mode", "dontAsk",
            "--allowedTools", "mcp__ma-broker", "Read", "Grep", "Glob", "WebSearch", "Bash(git fetch:*)",
            "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
            "--disallowedTools", "Edit", "Write", "NotebookEdit", "--", WAKE_PROMPT,
        ],
    }
    servers = json.loads(config.read_text())["mcpServers"]
    assert servers["other"] == {"command": "other"}
    assert f"file:{token_file}" in servers["ma-broker"]["args"]
    assert token_file.read_text() not in config.read_text()


@pytest.mark.anyio
async def test_start_waits_for_session_visibility_without_relaunching(fake_claude, monkeypatch):
    workdir, responses, calls, run = fake_claude
    monkeypatch.setattr(brain_supervisor, "SESSION_DISCOVERY_INTERVAL_SEC", 0.01)
    alias = workdir.with_name("alias")
    try:
        alias.symlink_to(workdir, target_is_directory=True)
        reported_cwd = str(alias)
    except OSError:
        # Windows without symlink privileges (WinError 1314): still exercise non-canonical cwd resolution.
        reported_cwd = f"{workdir}{os.sep}..{os.sep}{workdir.name}"
    entry = {
        "kind": "background", "name": f"ma-brain-{BRAIN}", "cwd": reported_cwd,
        "startedAt": time.time_ns() // 1_000_000, "sessionId": SESSION, "id": SHORT, "status": "idle",
    }
    responses(launch_output="Started", after_launch_queries=[[], [], [entry]])

    outcome = await run("start")

    assert outcome["driver_state"] == "RUNNING"
    assert (outcome["session_id"], outcome["short_id"]) == (SESSION, SHORT)
    assert [call["args"][0] for call in calls()] == ["agents", "--bg", "agents", "agents", "agents"]


@pytest.mark.timing
@pytest.mark.anyio
async def test_start_times_out_when_only_unrelated_sessions_are_visible(fake_claude, monkeypatch):
    workdir, responses, calls, run = fake_claude
    monkeypatch.setattr(brain_supervisor, "SESSION_DISCOVERY_TIMEOUT_SEC", 0.5)
    monkeypatch.setattr(brain_supervisor, "SESSION_DISCOVERY_INTERVAL_SEC", 0.01)
    now_ms = time.time_ns() // 1_000_000
    entry = {**BACKGROUND, "status": "idle", "cwd": str(workdir), "id": SHORT}
    entries = [
        {**entry, "startedAt": now_ms, "cwd": str(workdir.parent)},
        {**entry, "startedAt": now_ms - 60_000},
    ]
    responses(agents=entries, after_launch=entries)

    outcome = await run("start")

    assert outcome["driver_state"] == "FAILED"
    assert "after waiting 0.5s" in outcome["driver_detail"]
    assert (outcome["session_id"], outcome["short_id"]) == (None, None)
    assert [call["args"][0] for call in calls()][:3] == ["agents", "--bg", "agents"]
    assert sum(call["args"][0] == "--bg" for call in calls()) == 1


@pytest.mark.anyio
async def test_reconcile_recovers_session_by_name_in_workdir(fake_claude):
    workdir, responses, calls, run = fake_claude
    entry = {**BACKGROUND, "status": "idle"}
    responses(agents=[
        {**entry, "cwd": str(workdir.parent), "sessionId": "other-session", "shortId": "other"},
        {**entry, "cwd": str(workdir)},
    ])

    outcome = await run("reconcile")

    assert outcome["driver_state"] == "RUNNING"
    assert (outcome["session_id"], outcome["short_id"]) == (SESSION, SHORT)
    assert [call["args"] for call in calls()] == [["agents", "--json"]]


@pytest.mark.anyio
@pytest.mark.parametrize(("entries", "state"), [
    ([{**BACKGROUND, "status": "idle"}], "RUNNING"),
    ([BACKGROUND, {"kind": "interactive", "sessionId": SESSION}], "INTERACTIVE_CONFLICT"),
    ([{**BACKGROUND, "status": "idle"}, {"kind": "interactive", "sessionId": SESSION}], "INTERACTIVE_CONFLICT"),
])
async def test_reconcile_running_and_conflict(fake_claude, entries, state):
    _, responses, calls, run = fake_claude
    responses(agents=entries)
    result = await run("reconcile", session_id=SESSION, short_id=SHORT)
    assert result["driver_state"] == state
    assert [call["args"] for call in calls()] == [["agents", "--json"]]
    if state == "INTERACTIVE_CONFLICT":
        assert result["driver_detail"] == f"Another terminal has the Brain session open; use claude attach {SHORT} instead"


@pytest.mark.anyio
@pytest.mark.parametrize("agents", [[], [BACKGROUND]])
async def test_reconcile_caps_resumes_and_expires_window(fake_claude, monkeypatch, agents):
    _, responses, calls, run = fake_claude
    monkeypatch.setattr("ma_worker.brain_supervisor.time.time", lambda: 8000)
    previous = {"session_id": SESSION, "short_id": SHORT, "restart_attempts": [4000]}
    for count in range(1, 4):
        responses(agents=agents)
        previous = await run("reconcile", **previous)
        assert previous["driver_state"] == "RUNNING"
        assert len(previous["restart_attempts"]) == count
        args = [call["args"] for call in calls() if call["args"][0] == "--bg"][-1]
        assert args[:3] == ["--bg", "--resume", SESSION]
        permission = args.index("--permission-mode")
        assert args[permission + 1] == "dontAsk"
        disallowed = args.index("--disallowedTools")
        assert args[disallowed + 1:args.index("--")] == ["Edit", "Write", "NotebookEdit"]
    responses(agents=agents)
    previous = await run("reconcile", **previous)
    assert previous["driver_state"] == "FAILED"
    assert sum(call["args"][0] == "--bg" for call in calls()) == 3
    monkeypatch.setattr("ma_worker.brain_supervisor.time.time", lambda: 11601)
    assert (await run("reconcile", **previous))["driver_state"] == "RUNNING"


@pytest.mark.anyio
async def test_wake_stops_then_resumes_the_same_session_with_a_wake_prompt(fake_claude):
    _, responses, calls, run = fake_claude
    responses(agents=[{**BACKGROUND, "status": "idle"}])
    outcome = await run("wake", session_id=SESSION, short_id=SHORT, restart_attempts=[])
    assert (outcome["driver_state"], outcome["session_id"], outcome["short_id"]) == ("RUNNING", SESSION, SHORT)
    assert len(outcome["restart_attempts"]) == 1
    args = [call["args"] for call in calls()]
    assert args[:2] == [["agents", "--json"], ["stop", SHORT]]
    launch = next(a for a in args if a[0] == "--bg")
    assert launch[:3] == ["--bg", "--resume", SESSION]
    assert launch[-1] == RESUME_WAKE_PROMPT
    assert "get_project_snapshot" in RESUME_WAKE_PROMPT and "await_events" in RESUME_WAKE_PROMPT


@pytest.mark.anyio
async def test_wake_without_a_live_process_resumes_it(fake_claude):
    _, responses, calls, run = fake_claude
    responses(agents=[])
    outcome = await run("wake", session_id=SESSION, short_id=SHORT)
    assert outcome["driver_state"] == "RUNNING"
    assert [call["args"][0] for call in calls()][:2] == ["agents", "--bg"]


@pytest.mark.anyio
async def test_stop_for_migration_can_discover_a_legacy_process_and_be_retried(fake_claude):
    workdir, responses, calls, run = fake_claude
    responses(agents=[{**BACKGROUND, "status": "idle", "cwd": str(workdir)}])
    stopped = await run("stop", migrate_to_turns=True)
    assert (stopped["driver_state"], stopped["session_id"]) == ("STOPPED", SESSION)
    assert [call["args"] for call in calls()] == [["agents", "--json"], ["stop", SHORT]]
    responses(agents=[BACKGROUND])
    stopped = await run("stop", migrate_to_turns=True, session_id=SESSION, short_id=SHORT)
    assert stopped["driver_state"] == "STOPPED"
    assert [call["args"] for call in calls()].count(["stop", SHORT]) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(("entries", "attempts", "state"), [
    ([{**BACKGROUND, "status": "idle"}], [time.time()] * 3, "FAILED"),
    ([{**BACKGROUND, "status": "idle"}, {"kind": "interactive", "sessionId": SESSION}], [], "INTERACTIVE_CONFLICT"),
])
async def test_wake_refused_leaves_the_session_alone(fake_claude, entries, attempts, state):
    _, responses, calls, run = fake_claude
    responses(agents=entries)
    outcome = await run("wake", session_id=SESSION, short_id=SHORT, restart_attempts=attempts)
    assert outcome["driver_state"] == state
    assert [call["args"] for call in calls()] == [["agents", "--json"]], "nothing stopped or launched"


LOCAL_9AM = datetime(2026, 12, 4, 9, 0, tzinfo=timezone(timedelta(hours=9)))


def _knows_zone(name: str) -> bool:
    """Windows has no time zone database of its own, and the package does not bring one."""
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return False
    return True


@pytest.mark.parametrize(("text", "synthetic", "resets_at"), [
    ("You've hit your 5-hour limit · resets 3pm (Asia/Tokyo)", True, "2026-12-04T06:00:00Z"),
    ("5-hour limit reached ∙ resets 3:30am", True, "2026-12-04T18:30:00Z"),  # already past today: tomorrow
    ("You've hit your limit · resets at 14:05", False, "2026-12-04T05:05:00Z"),
    ("Claude AI usage limit reached|1765000000", True, "2025-12-06T05:46:40Z"),
    ("You've hit your usage limit. Try again in 2 hours.", True, "2026-12-04T02:00:00Z"),
    ("You've hit your limit", True, None),
    # A limit that lifts on another day, with and without a zone other than the machine's.
    ("You've hit your weekly limit · resets Dec 20, 6pm", True, "2026-12-20T09:00:00Z"),
    pytest.param(
        "You've hit your weekly limit · resets Dec 20 at 6:30pm (Asia/Shanghai)", True, "2026-12-20T10:30:00Z",
        marks=pytest.mark.skipif(not _knows_zone("Asia/Shanghai"), reason="no time zone database on this machine"),
    ),
    ("You've hit your weekly limit · resets Jan 2, 9am", True, "2027-01-02T00:00:00Z"),
])
def test_quota_reset_time_from_the_last_message(text, synthetic, resets_at):
    assert brain_supervisor.quota_from_text(text, synthetic, LOCAL_9AM) == {"detail": text, "resets_at": resets_at}


def test_a_named_zone_is_read_as_the_machines_time_without_a_zone_database(monkeypatch):
    """The CLI prints the machine's own zone, so local time is the right reading where the name cannot be resolved."""
    def unknown(name):
        raise ZoneInfoNotFoundError(name)

    monkeypatch.setattr(brain_supervisor, "ZoneInfo", unknown)
    text = "You've hit your weekly limit · resets Dec 20 at 6:30pm (Asia/Shanghai)"
    assert brain_supervisor.quota_from_text(text, True, LOCAL_9AM) == {"detail": text, "resets_at": "2026-12-20T09:30:00Z"}


@pytest.mark.parametrize(("text", "synthetic"), [
    ("Waiting for events again.", True),
    ("", True),
    ("I reviewed the rate limiter; the limit reached its cap in tests. " * 10, False),  # a long normal answer
])
def test_not_a_quota_message(text, synthetic):
    assert brain_supervisor.quota_from_text(text, synthetic, LOCAL_9AM) is None


def _transcript(config_dir, session_id, *entries):
    path = config_dir / "projects" / "-home-brain" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries) + "not json\n", encoding="utf-8")


@pytest.mark.anyio
async def test_reconcile_reports_the_quota_of_the_last_turn(fake_claude):
    workdir, responses, _, run = fake_claude
    config_dir = workdir.parent / "claude-config"
    responses(agents=[{**BACKGROUND, "status": "idle"}])
    outcome = await run("reconcile", session_id=SESSION, short_id=SHORT)
    assert outcome["driver_state"] == "RUNNING"
    assert "quota" not in outcome, "no transcript: nothing known, the Broker keeps what it had"

    limit = {
        "type": "assistant", "isApiErrorMessage": True,
        "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "You've hit your 5-hour limit · resets 3pm"}]},
    }
    _transcript(config_dir, SESSION, {"type": "user", "message": {"content": "go"}}, limit, {"type": "system"})
    outcome = await run("reconcile", session_id=SESSION, short_id=SHORT)
    assert outcome["quota"]["detail"] == "You've hit your 5-hour limit · resets 3pm"
    assert outcome["quota"]["resets_at"].endswith("Z")

    tool_use = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__ma-broker__await_events"}]}}
    _transcript(config_dir, SESSION, limit, tool_use)
    assert (await run("reconcile", session_id=SESSION, short_id=SHORT))["quota"] is None

    _transcript(config_dir, SESSION, limit)
    assert "quota" not in await run("stop", session_id=SESSION, short_id=SHORT)


@pytest.mark.anyio
async def test_wake_needs_a_session(fake_claude):
    _, _, calls, run = fake_claude
    outcome = await run("wake")
    assert outcome["driver_state"] == "FAILED"
    assert "session" in outcome["driver_detail"]
    assert calls() == []


@pytest.mark.anyio
async def test_trust_and_stop_errors(fake_claude):
    workdir, responses, calls, run = fake_claude
    responses(launch_code=1, launch_output="Workspace not trusted. Run claude once and accept the trust prompt.")
    untrusted = await run("start")
    assert untrusted["driver_state"] == "NEEDS_TRUST"
    assert untrusted["driver_detail"] == f"Run claude once in {workdir} and accept the trust prompt"
    # F39: the Worker sends the message too, for Studio to show in its own language.
    assert text(untrusted["driver_detail_i18n"], "zh") == f"在 {workdir} 运行一次 claude 并接受信任"
    responses(stop_code=3, stop_output="Session could not be stopped")
    failed = await run("stop", short_id=SHORT)
    assert failed["driver_state"] == "FAILED"
    assert "Session could not be stopped" in failed["driver_detail"]
    responses()
    assert (await run("stop", short_id=SHORT))["driver_state"] == "STOPPED"
    assert calls()[-1]["args"] == ["stop", SHORT]


def register(sched, node_id, executor_type, health_detail=""):
    sched.register_worker({
        "schema_version": "1.0", "node_id": node_id, "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": "claude-agent", "executor_type": executor_type, "adapter_mode": "cli_exec",
            "health": "READY", "health_detail": health_detail, "capabilities": ["static_review"],
            "max_concurrency": 1, "current_load": 0,
        }],
    })


@pytest.mark.anyio
@pytest.mark.parametrize("executor_type", ["claude_code", "custom"])
async def test_broker_worker_lifecycle(tmp_path, monkeypatch, fake_claude, executor_type):
    workdir, responses, calls, _ = fake_claude
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    store = app.state.studio_store
    state = store.get_state()
    state["inventory"]["agents"].append({
        "id": "claude-agent", "kind": "agent", "name": "Claude Agent", "role": "brain",
        "provider": {"type": "claude_code"}, "connector": {"type": "local"},
    })
    state["canvases"][0]["cards"].append({"kind": "agent", "entity_id": "claude-agent"})
    store.replace_state(state)
    transport = httpx.ASGITransport(app=app)
    node_id = "brain-node"
    pairing = sched.create_pairing_token()
    credentials = sched.pair_worker_node(pairing_token=pairing["pairing_token"], node_id=node_id)
    monkeypatch.setenv("BRAIN_TEST_WORKER_TOKEN", credentials["worker_token"])
    monkeypatch.setenv("BRAIN_TEST_HMAC_SECRET", credentials["hmac_secret"])
    worker_cfg = WorkerConfig(
        node_id=node_id, broker_url="http://localhost", local_root=tmp_path / "worker",
        worker_token_ref="env:BRAIN_TEST_WORKER_TOKEN", hmac_secret_ref="env:BRAIN_TEST_HMAC_SECRET",
    )
    worker = WorkerDaemon(worker_cfg, transport=transport)
    worker.adapters["claude-agent"] = (
        ClaudeCodeCliAdapter("claude-agent") if executor_type == "claude_code"
        else CustomCliAdapter("claude-agent", command_template="claude")
    )
    monkeypatch.setattr(worker, "apply_dynamic_executors", lambda *args, **kwargs: False)
    monkeypatch.setattr(worker, "_sync_env_policy_and_mcp", lambda policy: None)
    headers = {"Authorization": f"Bearer {app.state.operator_token}"}
    brain_url = f"/api/live/brains/{BRAIN}"
    manage = f"{brain_url}/managed"
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost", headers=headers) as client:
            missing = await client.put(manage, json={"enabled": True})
            assert missing.status_code == 404
            activated = await client.post(f"{brain_url}/activate", json={
                "node_id": node_id, "agent_id": "claude-agent", "project_dir": str(workdir), "cli_type": "claude",
                "project_ids": ["demo"],
            })
            assert activated.status_code == 200, activated.text
            # Simulate successful activation without invoking the real MCP provisioning subprocess.
            sched.get_worker_runtime_config(node_id)
            sched.record_diagnostic_result(diag_id=activated.json()["diag_id"], result={"status": "PASSED"})
            offline = await client.put(manage, json={"enabled": True})
            assert offline.status_code == 409
            assert "online Worker" in offline.json()["detail"]
            register(sched, node_id, "mock")
            wrong_cli = await client.put(manage, json={"enabled": True})
            assert wrong_cli.status_code == 409
            assert "Claude Code, Codex, AGY or DeepSeek Harness" in wrong_cli.json()["detail"]
            register(sched, node_id, executor_type, "Resolved: /mock/bin/claude")
            started = await client.put(manage, json={"enabled": True})
            assert started.status_code == 200, started.text
            assert (started.json()["kind"], started.json()["driver_state"]) == ("brain_turns", "IDLE")
            other_pairing = sched.create_pairing_token()
            other_credentials = sched.pair_worker_node(pairing_token=other_pairing["pairing_token"], node_id="other-node")
            spoofed = await client.get(f"/api/v1/worker/config/{node_id}", headers={
                "Authorization": f"Bearer {other_credentials['worker_token']}",
                "X-MA-Worker-Node": node_id,
            })
            assert spoofed.status_code == 403
            # Nothing is written into the Brain's working directory: its instructions come with the turn's prompt.
            assert await worker.sync_remote_config_and_diagnostics() == []
            assert not (workdir / "CLAUDE.local.md").exists()
            assert calls() == []

            async def get_brain():
                listing = await client.get("/api/live/brains")
                return listing.json()["brains"][0]

            brain = await get_brain()
            assert brain["managed"] is True
            assert brain["managed_workdir"] == str(workdir)
            assert brain["driver_state"] == "IDLE"
            assert brain["session_id"] is None
            assert brain["short_id"] is None
            assert brain["attach_command"] is None
            assert brain["driver_detail"]
            assert brain["driver_updated_at"]
            assert sched.schedule_brain_turns(now_ts=time.time() + 3600) == []
            assert calls() == []

            async def handle_pending_turn():
                await worker.sync_remote_config_and_diagnostics()
                await asyncio.gather(*worker._background_tasks)
                # B97: after each turn the Worker refreshes the Agent's account (`claude auth status`, no model call).
                await asyncio.gather(*worker._account_probes.values())

            def turn_calls():
                return [call for call in calls() if call["args"][:2] != ["auth", "status"]]

            sched.post_operator_message(BRAIN, "demo", "Status?")
            await handle_pending_turn()
            (first,) = turn_calls()
            assert first["args"][0] == "-p"
            assert "--resume" not in first["args"]
            assert first["cwd"] == str(workdir)
            brain = await get_brain()
            assert (brain["driver_state"], brain["session_id"]) == ("IDLE", SESSION)

            sched.post_operator_message(BRAIN, "demo", "One follow-up")
            await handle_pending_turn()
            first, second = turn_calls()
            assert second["args"][-2:] == ["--resume", SESSION]
            # The CLI gets the Brain's instructions in the first prompt of a session; the resumed one has read them.
            opening, resumed = [json.loads(line) for line in (tmp_path / "prompts.jsonl").read_text().splitlines()]
            assert "#### Brain Duties" in opening and "</brain-instructions>" in opening
            assert "</brain-instructions>" not in resumed and "get_brain_instructions" in resumed
            assert second["args"][0] == "-p"
            assert (await client.post("/api/live/brains/nobody/wake")).status_code == 404

            stopped = await client.put(manage, json={"enabled": False})
            assert stopped.status_code == 200
            await worker.sync_remote_config_and_diagnostics()
            brain = await get_brain()
            assert brain["managed"] is False
            assert brain["driver_state"] == "STOPPED"
            assert brain["attach_command"] is None
            sched.post_operator_message(BRAIN, "demo", "Work while stopped")
            await handle_pending_turn()
            assert turn_calls() == [first, second]

            responses(launch_code=1, launch_output="Workspace not trusted")
            other_dir = tmp_path / "other"
            other_dir.mkdir()
            enabled = await client.put(manage, json={"enabled": True, "workdir": str(other_dir)})
            assert enabled.status_code == 200, enabled.text
            await handle_pending_turn()
            assert not (other_dir / "CLAUDE.local.md").exists()
            assert turn_calls()[-1]["cwd"] == str(other_dir)
            assert "--resume" not in turn_calls()[-1]["args"]
            brain = await get_brain()
            assert brain["driver_state"] == "FAILED"
            assert "Workspace not trusted" in brain["driver_detail"]
            assert await worker.sync_remote_config_and_diagnostics() == []
    finally:
        app.state.storage.close()
