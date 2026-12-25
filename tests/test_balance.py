"""The balance of an account paid by use (DeepSeek), in the place of a quota. Everything here talks to a stand-in on this
machine: no request leaves it, and every key is made up."""

from __future__ import annotations

import asyncio
import http.server
import io
import json
import os
import shutil
import subprocess
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from helpers import NO_GAPS, make_report, python_cli, sample_project_cfg, sample_task

from ma_brain.handoff_policy import compact_capacity, compact_workers
from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.balance import EMPTY_COUNTS_SEC, NO_BALANCE
from ma_broker.scheduling.brain_turns import BRAIN_TURN_MAX_FAILURES
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig, utc_now_iso
from ma_core.diagnostics import build_bundle
from ma_core.messages import english, msg
from ma_core.schemas import validate_payload
from ma_worker import balance
from ma_worker.adapters.account import account_result
from ma_worker.adapters.base import cli_environment_reason, startup_environment_failure
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.dsh_adapter import DshAdapter, _balance_said
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon

KEY = "sk-" + "made-up-key-that-must-not-leak"


class StandIn:
    """`answer(path, headers)` gives (status, body, headers)."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, dict[str, str]]] = []
        self.wait = 0.0
        self.answer = lambda path, headers: (200, b"{}", {})
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                sent = {name.lower(): value for name, value in self.headers.items()}
                outer.seen.append((self.path, sent))
                time.sleep(outer.wait)
                status, body, headers = outer.answer(self.path, sent)
                try:
                    self.send_response(status)
                    for name, value in {"Content-Length": str(len(body)), **headers}.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # it stopped waiting

            do_POST = do_GET  # a model request would be one: a reading must never send any

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def says(self, *amounts, available=True):
        body = {"is_available": available, "balance_infos": [
            {"currency": currency, "total_balance": amount, "granted_balance": "0.00", "topped_up_balance": amount}
            for currency, amount in amounts]}
        self.answer = lambda path, headers: (200, json.dumps(body).encode(), {})


@pytest.fixture
def deepseek(monkeypatch):
    for name in [n for n in os.environ if n.lower().endswith("_proxy")]:
        monkeypatch.delenv(name)
    api = StandIn()
    monkeypatch.setattr(balance, "API_ORIGIN", api.url)
    monkeypatch.setattr(balance, "REQUEST_TIMEOUT_SEC", 0.5)
    yield api
    api.server.shutdown()
    api.server.server_close()


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """A Claude Code whose own user settings name a provider."""
    config = tmp_path / "claude-config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    async def signed_in(*args, **kwargs):
        return '{"loggedIn": true, "authMethod": "oauth_token"}', None

    monkeypatch.setattr("ma_worker.adapters.claude_code_adapter.read_account_cli", signed_in)

    def settings(base, key=KEY):
        (config / "settings.json").write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_AUTH_TOKEN": key}}), encoding="utf-8")

    return settings


def short(value):
    return value and (value["state"], [f"{one['currency']} {one['amount']}" for one in value["amounts"]])


@pytest.mark.parametrize(("entries", "available", "expected"), [
    ([("CNY", "110.00")], True, ("ok", ["CNY 110.00"])),
    ([("CNY", "9.999")], True, ("low", ["CNY 9.99"])),  # rounded down
    ([("CNY", "10")], True, ("ok", ["CNY 10.00"])),
    ([("USD", 1.49)], True, ("low", ["USD 1.49"])),
    # Never added up across currencies; the one with the most left first, and one is enough.
    ([("CNY", "0.00"), ("USD", "5.00")], True, ("ok", ["USD 5.00", "CNY 0.00"])),
    ([("CNY", "9"), ("USD", "1")], True, ("low", ["CNY 9.00", "USD 1.00"])),
    ([("CNY", "0.00")], False, ("empty", ["CNY 0.00"])),
    ([("CNY", "0.30")], False, ("empty", ["CNY 0.30"])),  # the provider's word counts
    ([], False, ("empty", [])),
    # The account route has no such word: purchased and granted money add up, and any of it counts.
    ([("CNY", "12.34"), ("CNY", "5")], None, ("ok", ["CNY 17.34"])),
    ([("CNY", "0"), ("CNY", "0.5")], None, ("low", ["CNY 0.50"])),
    ([("CNY", "-0.351")], None, ("empty", ["CNY -0.36"])),
    ([], None, ("empty", [])),
])
def test_what_an_answer_means(entries, available, expected):
    assert short(balance.balance_from(entries, available)) == expected


@pytest.mark.parametrize("entries", [
    [("CNY", "a lot")], [("CNY", "NaN")], [("CNY", "Infinity")], [("CNY", None)], [("EUR", "5")], [("CNY", "1e30")], [],
])
def test_an_answer_that_makes_no_sense_is_not_a_balance(entries):
    with pytest.raises(balance.BalanceUnread):
        balance.balance_from(entries, True)


def test_a_key_is_asked_at_the_documented_address(deepseek):
    deepseek.says(("USD", "2.50"), ("CNY", "110.00"))
    assert short(balance.read_key_balance(KEY)) == ("ok", ["CNY 110.00", "USD 2.50"])
    [(path, headers)] = deepseek.seen
    assert (path, headers["authorization"]) == ("/user/balance", f"Bearer {KEY}")


@pytest.mark.parametrize("answer", [
    (401, b'{"error": {"message": "Authentication Fails"}}', {}), (402, b"{}", {}), (500, b"", {}),
    (200, b"<html>", {}), (200, b"[]", {}), (200, b"{}", {}), (200, b'{"is_available": "yes", "balance_infos": []}', {}),
    (200, b'{"is_available": true, "balance_infos": [1]}', {}),
    (200, b'{"is_available": true, "balance_infos": ' + b" " * 70_000 + b"[]}", {}),
    (200, b"\xff\xfe", {}), (200, b"{}", {"Content-Length": "999"}),
])
def test_a_wrong_answer_is_no_balance_and_says_nothing(deepseek, answer):
    deepseek.answer = lambda path, headers: answer
    with pytest.raises(balance.BalanceUnread) as said:
        balance.read_key_balance(KEY)
    assert str(said.value) == "" and (said.value.__context__ is None or said.value.__suppress_context__)


def test_a_slow_answer_and_a_redirect(deepseek):
    other = StandIn()
    try:
        deepseek.answer = lambda path, headers: (302, b"", {"Location": f"{other.url}/user/balance"})
        with pytest.raises(balance.BalanceUnread):
            balance.read_key_balance(KEY)
        assert other.seen == []  # the key did not follow it
    finally:
        other.server.shutdown()
        other.server.server_close()
    deepseek.says(("CNY", "5"))
    deepseek.wait = 2
    started = time.monotonic()
    with pytest.raises(balance.BalanceUnread):
        balance.read_key_balance(KEY)
    assert time.monotonic() - started < 1.9


@pytest.mark.parametrize(("base", "asked"), [
    ("{api}/anthropic", True), ("{api}", True), ("https://api.deepseek.com.example.org/anthropic", False),
    ("https://relay.example.org/anthropic", False), ("http://user:pw@{host}/anthropic", False),
    ("https://{host}/anthropic", False), ("http://127.0.0.1:1/anthropic", False), ("", False), ("http://[", False),
])
def test_only_deepseeks_own_address_gets_the_key(deepseek, claude, base, asked):
    claude(base.format(api=deepseek.url, host=deepseek.url.removeprefix("http://")))
    assert balance.claude_code_key() == (KEY if asked else "")


def test_the_real_address_is_https_and_not_a_setting(tmp_path):
    source = Path(balance.__file__).read_text(encoding="utf-8")
    assert 'API_ORIGIN = "https://api.deepseek.com"' in source
    assert 'PLATFORM_ORIGIN = "https://platform.deepseek.com"' in source


def test_claude_code_on_deepseek_shows_its_balance_and_not_an_old_quota(deepseek, claude, caplog):
    adapter = ClaudeCodeCliAdapter()
    adapter._stream_quota = ([{"name": "5h", "remaining_percent": 3, "resets_at": None}], datetime.now(timezone.utc))

    def probe():
        account = asyncio.run(adapter.probe_account())
        assert KEY not in json.dumps(account)
        return account

    with caplog.at_level("DEBUG"):
        claude(f"{deepseek.url}/anthropic")
        deepseek.says(("CNY", "42.10"))
        first = probe()
        assert (short(first["balance"]), first["windows"]) == (("ok", ["CNY 42.10"]), [])
        # It fails now and then: the last reading stays, with its own time, and nothing looks broken.
        deepseek.answer = lambda path, headers: (500, b"", {})
        again = probe()
        assert again["balance"] == first["balance"] and "error" not in again
        # Another key is another account: the old amount says nothing about it.
        claude(f"{deepseek.url}/anthropic", "sk-" + "another-made-up-key")
        assert "balance" not in probe()
        # Back on a subscription: no request, and the quota is there again.
        claude("https://relay.example.org/anthropic")
        asked = len(deepseek.seen)
        back = probe()
        assert "balance" not in back and back["windows"] and len(deepseek.seen) == asked
    assert KEY not in caplog.text


# DeepSeek Harness: a fake one here, the real one against a stand-in below.


@pytest.fixture
def harness(tmp_path, monkeypatch):
    for name in [n for n in os.environ if n.startswith(("DEEPSEEK_", "DSH_"))]:
        monkeypatch.delenv(name)
    (tmp_path / "dsh-home").mkdir()
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh-home"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)
    monkeypatch.setenv("FAKE_DSH", str(tmp_path))
    monkeypatch.setattr("ma_worker.adapters.dsh_adapter.dsh_node_problem", lambda *_: None)
    monkeypatch.setattr("ma_worker.adapters.dsh_adapter.discover_cli_version", lambda *_: "0.3.0")
    script = tmp_path / "fake-dsh.py"
    script.write_text('''
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ["FAKE_DSH"])
(root / "call.json").write_text(json.dumps({
    "args": args, "pid": os.getpid(), "cwd": os.getcwd(), "tmp": os.environ["TMPDIR"], "files": os.listdir("."),
    "overlay": json.loads(Path(args[args.index("--patch") + 1]).read_text(encoding="utf-8"))}), encoding="utf-8")
said = json.loads((root / "says.json").read_text(encoding="utf-8"))
if said == "sleep":
    time.sleep(60)
print("some other line", flush=True)
print("a secret it might print", file=sys.stderr)
print(json.dumps(said), flush=True)
''', encoding="utf-8")

    class Fake:
        adapter = DshAdapter(dsh_bin="dsh", model_hint="deepseek-v4-pro")

        def probe(self, **said):
            (tmp_path / "says.json").write_text(json.dumps({"type": "bswat-balance", **said} if said else "sleep"), encoding="utf-8")
            with python_cli(script, name="dsh"):
                return asyncio.run(self.adapter.probe_account())

        def call(self):
            return json.loads((tmp_path / "call.json").read_text(encoding="utf-8"))

    return Fake()


def test_the_harness_is_asked_itself(harness, tmp_path, monkeypatch):
    account = harness.probe(state="key", available=True, amounts=[["CNY", "12.34"]])
    assert (account["auth_mode"], short(account["balance"])) == ("api", ("ok", ["CNY 12.34"]))
    call = harness.call()
    assert KEY not in json.dumps(call) and "error" not in account
    rows = {row.get("id"): row for row in call["overlay"]}
    assert rows["headless-runner"] == {"id": "headless-runner", "disabled": True}  # it runs no model
    assert rows["session-log-deepseek"]["config"]["enabled"] is False
    [plugin] = next(row["insert"] for row in call["overlay"] if "insert" in row)
    assert Path(plugin["name"]).is_file() and plugin["config"]["api"] == balance.API_ORIGIN
    assert "config" not in rows["deepseek-account"]  # another platform address there would end the user's sign-in
    # In an empty folder of its own, which is gone afterwards.
    assert call["files"] == ["dsh-overlay.json"] and Path(call["cwd"]).resolve() == Path(call["tmp"]).resolve()
    assert not Path(call["cwd"]).exists()

    # A failed or slow reading keeps the last one; an address of the user's own has none.
    first = account["balance"]
    assert harness.probe(state="failed")["balance"] == first
    monkeypatch.setattr("ma_worker.adapters.dsh_adapter.BALANCE_TIMEOUT_SEC", 1.0)
    started = time.monotonic()
    slow = harness.probe()
    assert slow["balance"] == first and "error" not in slow and time.monotonic() - started < 20
    if os.name != "nt":
        with pytest.raises(ProcessLookupError):
            os.kill(harness.call()["pid"], 0)  # it was ended, not left running
    monkeypatch.setattr("ma_worker.adapters.dsh_adapter.BALANCE_TIMEOUT_SEC", 20.0)
    assert "balance" not in harness.probe(state="none")
    assert short(harness.probe(state="account", amounts=[["CNY", "0"], ["CNY", "0"]])["balance"]) == ("empty", ["CNY 0.00"])


@pytest.mark.parametrize("said", [
    {"state": "key", "available": "yes", "amounts": []}, {"state": "key", "amounts": [["CNY", "1"]]},
    {"state": "account", "amounts": [["CNY"]]}, {"state": "account", "amounts": None}, {"state": "new"}, {},
])
def test_an_unexpected_line_of_the_harness_is_no_balance(said):
    with pytest.raises(balance.BalanceUnread):
        _balance_said("noise\n[1]\n" + json.dumps({"type": "bswat-balance", **said}))
    with pytest.raises(balance.BalanceUnread):
        _balance_said("")


# What the Broker makes of it.

PID, AGENT, NODE = "pay", "my-dsh", "laptop"


def left(state, *amounts, age=0.0):
    read = datetime.now(timezone.utc) - timedelta(seconds=age)
    return {"state": state, "read_at": read.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "amounts": [dict(zip(("currency", "amount"), one.split())) for one in amounts]}


class Desk:
    def __init__(self, tmp_path) -> None:
        self.config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
        self.storage = BrokerStorage(self.config.db_path)
        self.sched = BrokerScheduler(self.storage, self.config)
        self.sched.register_project(sample_project_cfg(PID))
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="spend")["run_id"]

    def register(self, value=None, *, account=True, agents=(AGENT,)):
        executors = [{
            "agent_id": agent, "executor_type": "dsh", "adapter_mode": "cli_exec", "permission_gaps": NO_GAPS,
            "health": "READY", "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0,
            **({"account": account_result("dsh credentials", "api", balance=value)} if account else {}),
        } for agent in agents]
        self.sched.register_worker({
            "schema_version": "1.0", "node_id": NODE, "host_os": "linux", "reported_at": utc_now_iso(), "executors": executors,
        })

    def submit(self, task_id="t1"):
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[
            sample_task(project_id=PID, run_id=self.run_id, task_id=task_id, title="Spend", target_agent=AGENT)])

    def claim(self):
        return [one["task_spec"]["task_id"] for one in self.sched.claim_tasks(node_id=NODE, executor_ids=[AGENT])]

    def waiting(self):
        snapshot = self.sched.get_project_snapshot(PID, run_id=self.run_id)
        return snapshot["tasks_summary"][0].get("waiting")

    def card(self):
        [worker] = self.sched.list_workers()
        return worker["executors"][0]

    def pause(self, reason):
        with self.storage.transaction() as conn:
            conn.execute(
                "INSERT INTO executor_recovery (node_id, agent_id, paused_at, paused_reason) VALUES (?, ?, ?, ?)",
                (NODE, AGENT, utc_now_iso(), reason))

    def paused(self):
        return bool(self.storage.query_all("SELECT 1 FROM executor_recovery WHERE paused_at IS NOT NULL"))


@pytest.fixture
def desk(tmp_path):
    made = Desk(tmp_path)
    yield made
    made.storage.close()


def test_an_empty_account_gets_no_new_work_until_there_is_money_again(desk):
    desk.register(left("empty", "CNY 0.00"))
    desk.submit()
    assert desk.claim() == []
    assert desk.waiting() == {"reason": "balance", "agent_id": AGENT}  # no time to wait for
    [item] = [one for one in desk.sched.get_operator_inbox(PID)["items"] if one["kind"] == "agent_quota"]
    assert (item["balance"], item["resets_at"]) == ("empty", None)
    desk.register(left("low", "CNY 3.00"))
    assert desk.claim() == ["t1"]
    assert not [one for one in desk.sched.get_operator_inbox(PID)["items"] if one["kind"] == "agent_quota"]


@pytest.mark.parametrize("value", [
    left("low", "CNY 0.40"), None, left("empty", "CNY 0.00", age=EMPTY_COUNTS_SEC + 60),
])
def test_low_unknown_and_old_readings_hold_nothing_back(desk, value):
    desk.register(value)
    desk.submit()
    assert desk.claim() == ["t1"]


def test_a_restarted_worker_keeps_the_last_reading(desk):
    value = left("empty", "CNY 0.00")
    desk.register(value)
    desk.register(account=False)  # it has asked nothing yet
    assert desk.card()["account"]["balance"] == value
    desk.register(None)  # it has looked, and there is none to read
    assert "balance" not in desk.card()["account"]


@pytest.mark.parametrize(("reason", "before", "after", "goes_on"), [
    (english(msg("dsh.balance")), "empty", "ok", True),
    (english(msg("dsh.balance")), "empty", "low", True),
    (english(msg("dsh.balance")), None, "ok", True),
    (english(msg("dsh.balance")), "low", "empty", True),  # now the reading holds the work back
    (english(msg("dsh.balance")), "ok", None, False),
    (english(msg("dsh.balance")), "low", "low", False),  # refused with money left: only the operator lifts it
    ("DeepSeek refused the sign-in", "empty", "ok", False),
])
def test_when_a_pause_over_an_empty_account_ends(desk, reason, before, after, goes_on):
    desk.register(before and left(before, "CNY 0.10"))
    desk.pause(reason)
    desk.register(after and left(after, "CNY 20.00"))
    assert desk.paused() is not goes_on
    said = [row["event_type"] for row in desk.storage.query_all("SELECT event_type FROM events")]
    assert said.count("executor.resumed") == int(goes_on)


def ran_out(claim):
    """What the Worker reports of a run that DeepSeek refused with 402."""
    detail = english(msg("dsh.balance"))
    return {
        **make_report(claim, idempotency_key=f"end-{claim['attempt_no']}", status="FAILED_ENVIRONMENT", summary=detail, verification_results=[]),
        "environment_failure": {"deterministic": True, "category": "executor_config", "detail": detail},
    }


def test_a_task_that_ran_out_of_money_goes_on_by_itself_after_a_top_up(desk):
    desk.register(left("low", "CNY 0.40"))
    desk.submit()
    [claim] = desk.sched.claim_tasks(node_id=NODE, executor_ids=[AGENT])
    said = desk.sched.submit_report(ran_out(claim))
    assert said["task_status"] == "QUEUED" and desk.paused()  # nothing for a planner to decide
    assert desk.claim() == []
    desk.register(left("empty", "CNY 0.00"))  # read after the run: one thing to say from here on
    assert not desk.paused() and desk.claim() == []
    assert desk.waiting() == {"reason": "balance", "agent_id": AGENT}
    assert [item["kind"] for item in desk.sched.get_operator_inbox(PID)["items"]] == ["agent_quota"]
    desk.register(left("ok", "CNY 50.00"))
    assert desk.claim() == ["t1"]


def test_a_run_that_keeps_ending_over_an_empty_account_stops_for_good(desk):
    desk.register(None)
    desk.submit()
    ends = 0
    while claims := desk.sched.claim_tasks(node_id=NODE, executor_ids=[AGENT]):
        ends += 1
        assert ends < 20, "it is not bounded"
        desk.sched.submit_report(ran_out(claims[0]))
        desk.sched.resume_node_executor(NODE, AGENT)  # as an operator might, again and again
    assert ends == 6 and desk.sched.get_run(desk.run_id)["status"] == "PAUSED_ENVIRONMENT"


def test_the_refresh_button_lifts_it_as_well(desk):
    desk.register(left("empty", "CNY 0.00"))
    desk.pause(english(msg("dsh.balance")))
    events = []
    with desk.storage.transaction() as conn:
        assert desk.sched._store_refreshed_account(
            conn, NODE, AGENT, account_result("dsh credentials", "api", balance=left("ok", "CNY 50.00")), events)
    assert not desk.paused() and [event["event_type"] for event in events] == ["executor.resumed"]


@pytest.mark.parametrize(("detail", "goes_on"), [
    (english(msg("dsh.balance")), True), ("The model is not known", False),
])
def test_a_planner_that_stopped_over_an_empty_account_gets_one_more_turn(desk, detail, goes_on):
    desk.register(left("empty", "CNY 0.00"))
    desk.sched.create_brain(AGENT, "Planner", [PID])
    with desk.storage.transaction() as conn:
        conn.execute(
            "UPDATE brains SET managed = 1, managed_node_id = ?, turn_executor = 'dsh', driver_state = 'CIRCUIT_OPEN',"
            " turn_failures = ?, driver_detail = ?",
            (NODE, BRAIN_TURN_MAX_FAILURES, english(msg("brain.turn_circuit", failures=BRAIN_TURN_MAX_FAILURES, detail=detail))))
    desk.register(left("ok", "CNY 20.00"))
    [brain] = desk.storage.query_all("SELECT driver_state, turn_failures FROM brains")
    # One: its next failure opens the breaker again.
    assert (brain["driver_state"], brain["turn_failures"]) == (
        ("IDLE", BRAIN_TURN_MAX_FAILURES - 1) if goes_on else ("CIRCUIT_OPEN", BRAIN_TURN_MAX_FAILURES))


def test_every_failure_over_an_empty_account_says_the_same_words():
    assert NO_BALANCE in english(msg("dsh.balance"))
    said = "API Error: 402 Insufficient Balance"
    assert NO_BALANCE in cli_environment_reason("Claude Code", said)
    failure = startup_environment_failure("Claude Code", said, 1)
    assert failure["deterministic"] and NO_BALANCE in failure["detail"]
    for other in ("the account balance page has a typo", "AssertionError: insufficient balance to withdraw 402"):
        assert cli_environment_reason("Claude Code", other) is None


def test_the_planner_hears_a_word_and_never_an_amount(desk):
    desk.register(left("low", "CNY 3.21"))
    raw = asyncio.run(desk.sched.get_capacity(None))
    workers = desk.sched.list_workers_for_brain()
    compact = compact_capacity(raw)
    assert compact["agents"][0]["quota"] == "api, balance low"
    assert "balance low" in json.dumps(compact_workers({"workers": workers}))
    for seen in (raw, workers, compact):
        assert "3.21" not in json.dumps(seen) and "amounts" not in json.dumps(seen)
    assert desk.card()["account"]["balance"]["amounts"] == [{"currency": "CNY", "amount": "3.21"}]  # Studio's own view
    desk.register(left("empty", "CNY 0.07"))
    assert desk.sched.dispatch_target_states([AGENT]) == {AGENT: "no_balance"}
    snapshot = json.dumps(desk.sched.get_project_snapshot(PID, run_id=desk.run_id))
    assert "0.07" not in snapshot


def test_an_amount_is_in_no_event_and_not_in_the_bug_report(desk):
    desk.register(left("empty", "CNY 3.21"))
    desk.pause(english(msg("dsh.balance")))
    desk.register(left("ok", "CNY 87654.32"))
    assert not [row for row in desk.storage.query_all("SELECT event_json FROM events") if "87654" in row["event_json"]]
    with zipfile.ZipFile(io.BytesIO(build_bundle(desk.config.data_dir))) as archive:
        whole = b"".join(archive.read(name) for name in archive.namelist())
    assert b"87654" not in whole and b"balance" not in whole


def test_the_schema_takes_it_and_nothing_else_in_it(desk):
    base = {"schema_version": "1.0", "node_id": NODE, "host_os": "linux", "reported_at": utc_now_iso()}
    executor = {"agent_id": AGENT, "executor_type": "dsh", "adapter_mode": "cli_exec", "permission_gaps": NO_GAPS, "health": "READY",
                "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0}
    for value, fine in [(left("empty"), True), (left("ok", "USD 5.00", "CNY -0.36"), True),
                        ({**left("ok"), "key": KEY}, False), (left("ok", "CNY much"), False), (left("rich"), False)]:
        payload = {**base, "executors": [{**executor, "account": account_result("dsh credentials", "api", balance=value)}]}
        if fine:
            validate_payload("worker-profile.schema.json", payload)
        else:
            with pytest.raises(Exception):
                validate_payload("worker-profile.schema.json", payload)


def test_a_worker_drops_the_balance_with_the_sign_in_and_keeps_it_on_other_errors(tmp_path):
    adapter = MockAdapter("a")
    daemon = WorkerDaemon(WorkerConfig(node_id="n", local_root=tmp_path), adapters={"a": adapter})
    value = left("ok", "CNY 20.00")

    async def after(error):
        daemon._accounts[adapter] = account_result("dsh credentials", "api", balance=value)

        async def probe():
            return account_result("dsh credentials", error=error)

        adapter.probe_account = probe
        await daemon._refresh_account(adapter)
        return daemon._accounts[adapter]

    assert asyncio.run(after("Account probe failed"))["balance"] == value
    assert "balance" not in asyncio.run(after("Not signed in"))


@pytest.mark.skipif(not os.environ.get("MA_TEST_DSH_BIN"), reason="set MA_TEST_DSH_BIN to a real dsh; it talks to a stand-in only")
def test_the_real_harness_against_a_stand_in(tmp_path, deepseek, monkeypatch):
    """`MA_TEST_DSH_BIN=/path/to/dsh`, with a Node.js it accepts first in PATH. Run it where nothing but this machine can
    be reached (`unshare -rn`): then a request to anywhere else would fail, not leave."""
    home = tmp_path / "dsh-home"
    (home / "profiles" / "headless").mkdir(parents=True)
    for name in [n for n in os.environ if n.startswith(("DEEPSEEK_", "DSH_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DSH_HOME", str(home))
    monkeypatch.setenv("DSH_TELEMETRY_MODE", "DISABLED")
    monkeypatch.setattr(balance, "REQUEST_TIMEOUT_SEC", 3.0)
    other = StandIn()
    seconds = []

    def probe():
        adapter = DshAdapter(dsh_bin=shutil.which(os.environ["MA_TEST_DSH_BIN"]), model_hint="deepseek-v4-pro")
        started = time.monotonic()
        account = asyncio.run(adapter.probe_account())
        seconds.append(round(time.monotonic() - started, 2))
        assert KEY not in json.dumps(account)
        return account

    try:
        # A key. The harness must be pointed at the stand-in as well, which stands for DeepSeek's own address here.
        monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)
        monkeypatch.setenv("DEEPSEEK_BASE_URL", deepseek.url)
        deepseek.says(("CNY", "110.00"), ("USD", "2.00"))
        assert short(probe()["balance"]) == ("ok", ["CNY 110.00", "USD 2.00"])
        [(path, headers)] = deepseek.seen
        assert (path, headers["authorization"]) == ("/user/balance", f"Bearer {KEY}")
        deepseek.says(("CNY", "0.00"), available=False)
        assert short(probe()["balance"]) == ("empty", ["CNY 0.00"])
        for answer in [(401, b"{}", {}), (200, b"<html>", {}), (302, b"", {"Location": other.url})]:
            deepseek.answer = lambda path, headers, answer=answer: answer
            account = probe()
            assert "balance" not in account and "error" not in account
        deepseek.says(("CNY", "5.00"))
        deepseek.wait = 6
        assert "balance" not in probe()
        deepseek.wait = 0
        assert other.seen == []
        # An address of the user's own: nobody is asked.
        deepseek.seen.clear()
        monkeypatch.setenv("DEEPSEEK_BASE_URL", other.url)
        assert "balance" not in probe()
        assert other.seen == [] and deepseek.seen == []

        # The account sign-in. The profile's own overlay moves its platform to the stand-in, which BrainSwat never does.
        (home / "profiles" / "headless" / "cordis.patch.yml").write_text(json.dumps([{"id": "deepseek-account", "config": {
            "platformOrigin": deepseek.url, "inferenceOrigin": deepseek.url, "allowLoopbackHttp": True}}]), encoding="utf-8")
        monkeypatch.setattr(balance, "PLATFORM_ORIGIN", deepseek.url)
        store = home / ".credentials.yaml"

        def sign_in():
            store.write_text(
                "version: 1\nrecords:\n  deepseek-account-platform/default:\n    kind: grant\n    payload:\n      version: 1\n"
                f"      token: made-up-token\n      issuer: {deepseek.url}\n", encoding="utf-8")
            store.chmod(0o600)

        def wallets(normal, bonus):
            said = {"normal_wallets": [{"currency": c, "balance": b, "token_estimation": "1"} for c, b in normal],
                    "bonus_wallets": [{"currency": c, "balance": b} for c, b in bonus]}
            body = json.dumps({"code": 0, "msg": "", "data": {"biz_code": 0, "biz_msg": "", "biz_data": said}}).encode()
            deepseek.answer = lambda path, headers: (200, body, {"Content-Type": "application/json"})

        sign_in()
        monkeypatch.setenv("DEEPSEEK_BASE_URL", deepseek.url)
        # Both a key and an account: the key is what the agent's runs use, so it is the key's balance.
        deepseek.says(("CNY", "7.00"))
        assert short(probe()["balance"]) == ("low", ["CNY 7.00"])
        assert {path for path, _ in deepseek.seen} == {"/user/balance"}
        monkeypatch.delenv("DEEPSEEK_API_KEY")
        deepseek.seen.clear()
        wallets([("CNY", "12.3400000")], [("CNY", "5")])
        account = probe()
        assert short(account["balance"]) == ("ok", ["CNY 17.34"]) and "made-up-token" not in json.dumps(account)
        assert {path.split("?")[0] for path, _ in deepseek.seen} == {"/api/v0/users/get_user_summary"}
        wallets([("CNY", "0"), ("USD", "0")], [])
        assert short(probe()["balance"])[0] == "empty"
        # A platform that is not DeepSeek's own is not asked.
        deepseek.seen.clear()
        monkeypatch.setattr(balance, "PLATFORM_ORIGIN", "https://platform.deepseek.com")
        assert "balance" not in probe() and deepseek.seen == []
        monkeypatch.setattr(balance, "PLATFORM_ORIGIN", deepseek.url)
        deepseek.answer = lambda path, headers: (500, b"{}", {})
        assert "balance" not in probe() and store.read_text(encoding="utf-8").count("made-up-token") == 1
        # Refused: the harness ends the sign-in itself, as it does when it is used in any other way.
        deepseek.answer = lambda path, headers: (401, b"{}", {})
        assert probe()["error"] == "Not signed in"
    finally:
        other.server.shutdown()
        other.server.server_close()
        print("seconds per reading:", seconds)


@pytest.mark.skipif(not os.environ.get("MA_TEST_DSH_BIN"), reason="set MA_TEST_DSH_BIN to a real dsh; it talks to a stand-in only")
def test_the_real_harness_can_be_asked_while_it_works(tmp_path, deepseek, monkeypatch):
    """The readings by the clock also come during a task, in a second start with the same `DSH_HOME`."""
    from dsh_standin import DeepSeekStandIn

    from ma_worker.adapters.base import ExecutionInvocation

    for name in [n for n in os.environ if n.startswith(("DEEPSEEK_", "DSH_"))]:
        monkeypatch.delenv(name)
    home = tmp_path / "dsh-home"
    worktree = tmp_path / "w"
    worktree.mkdir()
    subprocess.run(["git", "init", "-q", str(worktree)], check=True)
    (tmp_path / "prompt.md").write_text("THE WHOLE TASK", encoding="utf-8")
    task = ExecutionInvocation(
        task_id="t1", attempt_no=1, lease_id="l", worktree_path=worktree, prompt_file=tmp_path / "prompt.md",
        output_summary_path=tmp_path / "a" / "executor-summary.json", artifact_dir=tmp_path / "a", permission_level="edit_net",
    )
    monkeypatch.setattr(balance, "REQUEST_TIMEOUT_SEC", 3.0)
    adapter = DshAdapter(dsh_bin=shutil.which(os.environ["MA_TEST_DSH_BIN"]), model_hint="deepseek-v4-pro")
    told = {}

    class Slow(DeepSeekStandIn):
        def next(self, request):
            told["asked"] = time.monotonic()
            time.sleep(12)
            told["answered"] = time.monotonic()
            return '{"executor_status": "SUCCESS", "summary": "Not disturbed"}'

    def balance_too(handler):
        body = json.dumps({"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "33.00"}]}).encode()
        handler.send_response(200 if handler.path == "/user/balance" else 404)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def files():
        return {str(path.relative_to(home)) for path in home.rglob("*") if path.is_file()}

    async def both(api):
        handle = await adapter.start(task)

        async def run():
            return [event.kind async for event in adapter.stream_events(handle)][-1]

        running = asyncio.create_task(run())
        while "asked" not in told:
            await asyncio.sleep(0.1)
        before = files()
        account = await adapter.probe_account()
        told["read"] = time.monotonic()
        told["new files"] = files() - before
        return await running, (await adapter.collect_summary(handle)).summary, account

    with Slow() as api:
        api.server.RequestHandlerClass.do_GET = balance_too
        monkeypatch.setattr(balance, "API_ORIGIN", api.url)
        for name, value in {
            "HOME": str(tmp_path), "DSH_HOME": str(home), "DEEPSEEK_API_KEY": KEY, "DEEPSEEK_BASE_URL": api.url, "DSH_TELEMETRY_MODE": "DISABLED",
            "DSH_SESSION_LOG_ALLOW_CUSTOM_ENDPOINTS": "127.0.0.1",
        }.items():
            monkeypatch.setenv(name, value)
        kind, summary, account = asyncio.run(both(api))
    assert (kind, summary, short(account["balance"])) == ("finished", "Not disturbed", ("ok", ["CNY 33.00"]))
    assert told["asked"] < told["read"] < told["answered"], "the reading was not during the run"
    assert len(api.requests) == 1 and told["new files"] == set()
