"""F49: timer rules. At each slot of its schedule a rule opens a conversation and a run with the operator's goal, as if
the operator had pressed 开工; one fire per slot, one catch-up fire after a missed stretch, a skip while the project has
an open run, a pre-sync of the baseline first, and a failure limit that switches the rule off. Operator only."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from helpers import sample_task
from ma_broker.scheduling.timer_rules import latest_slot, next_slot, validate_schedule
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
import subprocess

from test_baseline_sync import commit_file, local_project, make_repo, wait_job
from test_delivery import commit_change, make_folder
from test_project_import import git

pytestmark = pytest.mark.anyio
PID = "shop"
BRAIN = "planner"
WORKER = "local-mock-1"
RPC = "/api/v1/brain"
UTC = timezone.utc
DAY1 = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)  # a Monday


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def env(tmp_path):
    cfg = BrokerConfig(data_dir=tmp_path / "broker", network_mode="lan", allow_loopback_dev=True)
    app = create_unified_app(cfg, auto_seed_project=False)
    sched = app.state.scheduler
    clock = Clock(DAY1)
    sched.timer_clock, sched.timer_tz = clock, UTC
    operator = {"Authorization": f"Bearer {app.state.operator_token}"}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://broker", headers=operator,
        ) as client:
            repo = make_repo(tmp_path / "repo")
            await local_project(client, repo, PID)
            token = sched.create_brain(BRAIN, BRAIN, [PID])
            sched.set_topology_policy(PID, {"brain_dispatch": {BRAIN: [WORKER]}})
            yield {"app": app, "sched": sched, "client": client, "clock": clock, "repo": repo,
                   "brain": {"Authorization": f"Bearer {token}"}, "tmp": tmp_path}
    finally:
        app.state.storage.close()


async def create_rule(client, **body):
    payload = {"name": "Nightly deps", "schedule": {"kind": "daily", "time": "09:00"},
               "goal": "Upgrade the dependencies and keep the tests green", **body}
    response = await client.post(f"/api/live/projects/{PID}/timer-rules", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def fires(sched, rule_id):
    return sched.storage.query_all(
        "SELECT * FROM timer_rule_fires WHERE rule_id = ? ORDER BY fired_at, rowid", (rule_id,),
    )


def open_runs(sched):
    return sched.storage.query_all(
        "SELECT * FROM runs WHERE project_id = ? AND status NOT IN ('COMPLETED', 'ABORTED')", (PID,),
    )


def inbox_kinds(sched):
    return [item["kind"] for item in sched.get_operator_inbox(PID)["items"]]


def finish_run(sched, run_id, *, ok: bool):
    """As `_complete_run_if_settled_in_tx` leaves a run: COMPLETED with its `run.completed` event."""
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE runs SET status = 'COMPLETED', finished_at = '2026-12-14T00:00:00Z' WHERE run_id = ?",
                     (run_id,))
        sched._emit_event(conn=conn, event_type="run.completed", severity="SUCCESS" if ok else "WARN",
                          project_id=PID, run_id=run_id, actor_kind="broker", actor_id="broker", summary="done",
                          payload={} if ok else {"exhausted_task_ids": ["t1"]})


# ---------------------------------------------------------------------------------------------- schedules


def test_slots_follow_the_schedule_and_a_late_check_sees_only_the_latest():
    daily = validate_schedule({"kind": "daily", "time": "09:00"})
    floor = DAY1  # Monday 08:00
    assert latest_slot(daily, DAY1 + timedelta(minutes=30), floor, UTC) is None
    assert latest_slot(daily, DAY1 + timedelta(hours=1), floor, UTC) == datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
    # Three days asleep: only the latest slot is due.
    assert latest_slot(daily, DAY1 + timedelta(days=3, hours=2), floor, UTC) == datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
    assert next_slot(daily, DAY1 + timedelta(hours=2), floor, UTC) == datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    # A rule created after today's slot does not fire for it.
    assert latest_slot(daily, DAY1 + timedelta(hours=3), DAY1 + timedelta(hours=2), UTC) is None
    weekly = validate_schedule({"kind": "weekly", "days": [3, 5], "time": "18:30"})  # Wednesday, Friday
    assert next_slot(weekly, DAY1, floor, UTC) == datetime(2026, 12, 16, 18, 30, tzinfo=UTC)
    assert latest_slot(weekly, datetime(2026, 12, 21, 7, 0, tzinfo=UTC), floor, UTC) == datetime(
        2026, 12, 18, 18, 30, tzinfo=UTC)
    hours = validate_schedule({"kind": "hours", "every": 6})
    assert latest_slot(hours, DAY1 + timedelta(hours=13), floor, UTC) == DAY1 + timedelta(hours=12)
    assert next_slot(hours, DAY1 + timedelta(hours=13), floor, UTC) == DAY1 + timedelta(hours=18)
    # The zone is the Broker machine's: 09:00 in UTC+9 is 00:00 UTC.
    tokyo = timezone(timedelta(hours=9))
    assert next_slot(daily, DAY1, floor, tokyo) == datetime(2026, 12, 15, 0, 0, tzinfo=UTC)


async def test_rules_are_validated_strictly(env):
    client = env["client"]
    path = f"/api/live/projects/{PID}/timer-rules"
    good = {"name": "n", "schedule": {"kind": "daily", "time": "09:00"}, "goal": "g"}
    cases = [
        ({"name": "  "}, 400), ({"name": "x" * 81}, 400), ({"goal": ""}, 400), ({"autonomy": "yolo"}, 400),
        ({"failure_limit": 0}, 400), ({"failure_limit": 21}, 400), ({"failure_limit": "3"}, 422),
        ({"schedule": {"kind": "cron", "expr": "* * * * *"}}, 400), ({"schedule": {"kind": "daily", "time": "9:00"}}, 400),
        ({"schedule": {"kind": "daily", "time": "24:00"}}, 400), ({"schedule": {"kind": "weekly", "days": [], "time": "09:00"}}, 400),
        ({"schedule": {"kind": "weekly", "days": [0], "time": "09:00"}}, 400), ({"schedule": {"kind": "hours", "every": 0}}, 400),
        ({"schedule": {"kind": "hours", "every": 1.5}}, 400), ({"schedule": {"kind": "daily", "time": "09:00", "tz": "x"}}, 400),
        ({"extra": 1}, 422),
    ]
    for change, status in cases:
        response = await client.post(path, json={**good, **change})
        assert response.status_code == status, (change, response.text)
    assert (await client.post("/api/live/projects/nope/timer-rules", json=good)).status_code == 404
    rule = await create_rule(client)
    assert (rule["autonomy"], rule["failure_limit"], rule["enabled"]) == ("suggest", 3, True)  # the defaults
    assert rule["next_fire_at"] == "2026-12-14T09:00:00Z"
    bad = await client.patch(f"/api/live/timer-rules/{rule['rule_id']}", json={"schedule": {"kind": "hours", "every": 999}})
    assert bad.status_code == 400
    listed = (await client.get(path)).json()
    assert listed["time_zone"].startswith("UTC") and [r["rule_id"] for r in listed["rules"]] == [rule["rule_id"]]


# ---------------------------------------------------------------------------------------------- firing


async def test_a_rule_fires_once_per_slot_and_once_after_a_missed_stretch(env):
    sched, client, clock = env["sched"], env["client"], env["clock"]
    rule = await create_rule(client)
    clock.now = DAY1 + timedelta(minutes=59)
    assert await sched.tick_timer_rules() == []
    clock.now = DAY1 + timedelta(hours=1, minutes=1)
    (fired,) = await sched.tick_timer_rules()
    assert (fired["outcome"], fired["slot"]) == ("started", "2026-12-14T09:00:00Z")
    assert await sched.tick_timer_rules() == []  # the same slot again
    assert await sched.fire_timer_rule(rule["rule_id"], slot=datetime(2026, 12, 14, 9, 0, tzinfo=UTC)) is None
    sched.cancel_run(project_id=PID, run_id=fired["run_id"])
    # Asleep for three days: one fire, for the latest slot.
    clock.now = DAY1 + timedelta(days=3, hours=4)
    (late,) = await sched.tick_timer_rules()
    assert (late["outcome"], late["slot"]) == ("started", "2026-12-17T09:00:00Z")
    assert [f["slot"] for f in fires(sched, rule["rule_id"])] == ["2026-12-14T09:00:00Z", "2026-12-17T09:00:00Z"]


async def test_an_open_run_skips_the_slot_without_counting_a_failure(env):
    sched, client, clock = env["sched"], env["client"], env["clock"]
    rule = await create_rule(client)
    other = sched.create_or_update_run(project_id=PID, title="By hand", goal="Something else")
    clock.now = DAY1 + timedelta(hours=2)
    (fired,) = await sched.tick_timer_rules()
    assert (fired["outcome"], fired["conversation_id"], fired["run_id"]) == ("skipped_open_run", None, None)
    assert [run["run_id"] for run in open_runs(sched)] == [other["run_id"]]
    assert sched.get_timer_rule(rule["rule_id"])["consecutive_failures"] == 0
    assert not [k for k in inbox_kinds(sched) if k.startswith("timer_rule")]


async def test_a_fire_opens_a_conversation_and_run_at_the_rules_level_with_its_goal(env):
    sched, client, clock = env["sched"], env["client"], env["clock"]
    rule = await create_rule(client)  # suggest, by default
    clock.now = DAY1 + timedelta(hours=1)
    (fired,) = await sched.tick_timer_rules()
    run = sched.storage.query_one("SELECT * FROM runs WHERE run_id = ?", (fired["run_id"],))
    assert (run["autonomy"], run["goal"], run["owner_brain_id"], run["conversation_id"]) == (
        "suggest", "Upgrade the dependencies and keep the tests green", BRAIN, fired["conversation_id"])
    conversation = (await client.get(f"/api/live/conversations/{fired['conversation_id']}")).json()
    assert (conversation["title"], conversation["autonomy"], conversation["rule_id"], conversation["rule_name"]) == (
        "Nightly deps · 2026-12-14 09:00", "suggest", rule["rule_id"], "Nightly deps")
    # The Brain plans; at the suggest level its tasks wait for the operator's approval.
    task = sample_task(project_id=PID, run_id=run["run_id"], task_id="bump", title="Bump", sandbox_mode="read-only")
    submitted = await client.post(f"{RPC}/runs/{run['run_id']}/dag", headers=env["brain"],
                                  json={"project_id": PID, "tasks": [task]})
    assert submitted.status_code == 200, submitted.text
    status = sched.storage.query_one("SELECT status FROM tasks WHERE task_id = 'bump'")["status"]
    assert status == "AWAITING_APPROVAL"
    assert "awaiting_approval" in inbox_kinds(sched)
    (event,) = [e for e in sched.list_events_since(project_id=PID) if e["event_type"] == "timer_rule.fired"]
    assert (event["payload"]["outcome"], event["actor"]["kind"]) == ("started", "broker")


async def test_presync_brings_the_baseline_in_and_a_conflict_blocks_and_tells_the_operator(env):
    sched, client, clock, repo = env["sched"], env["client"], env["clock"], env["repo"]
    rule = await create_rule(client)
    newer = commit_file(repo, "lib.txt", "new\n")
    clock.now = DAY1 + timedelta(hours=1)
    (fired,) = await sched.tick_timer_rules()
    assert (fired["outcome"], fired["sync"]["status"], fired["sync"]["outcome"]) == ("started", "synced", "fast_forward")
    assert sched.get_project(PID)["integration_commit"] == newer
    run = sched.storage.query_one("SELECT base_commit FROM runs WHERE run_id = ?", (fired["run_id"],))
    assert run["base_commit"] == newer  # the run starts from the synced baseline
    sched.cancel_run(project_id=PID, run_id=fired["run_id"])

    # The integration branch and main both change the same file: nothing is merged and no run is opened.
    commit_change(sched, PID, env["tmp"], lambda work: (work / "shared.txt").write_text("ours\n", encoding="utf-8"))
    commit_file(repo, "shared.txt", "theirs\n")
    before = sched.get_project(PID)["integration_commit"]
    clock.now = DAY1 + timedelta(days=1, hours=1)
    (blocked,) = await sched.tick_timer_rules()
    assert (blocked["outcome"], blocked["run_id"], blocked["sync"]["status"]) == ("sync_blocked", None, "blocked")
    assert "shared.txt" in blocked["reason"]
    assert sched.get_project(PID)["integration_commit"] == before and open_runs(sched) == []
    assert sched.get_timer_rule(rule["rule_id"])["consecutive_failures"] == 0  # not a run failure
    (item,) = [i for i in sched.get_operator_inbox(PID)["items"] if i["kind"] == "timer_rule_blocked"]
    assert (item["rule_id"], item["reason"]["code"]) == (rule["rule_id"], "sync_blocked")
    dismissed = await client.post(f"/api/live/timer-rules/{rule['rule_id']}/fires/{item['fire_id']}/dismiss")
    assert dismissed.status_code == 200
    assert "timer_rule_blocked" not in inbox_kinds(sched)


async def test_presync_from_an_upstream_and_a_plain_folder_brings_their_changes_in(env):
    sched, client, clock, tmp = env["sched"], env["client"], env["clock"], env["tmp"]
    work = make_repo(tmp / "up-work")
    bare = tmp / "up.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    assert (await client.post("/api/live/projects", json={"project_id": "up", "source": "url", "url": str(bare)})).status_code == 200
    await wait_job(client, "up")
    folder = make_folder(tmp / "files")
    assert (await client.post("/api/live/projects", json={"project_id": "files", "source": "path", "path": str(folder)})).status_code == 200
    sched.create_brain("other-planner", "other", ["up", "files"])
    rules = {}
    for pid in ("up", "files"):
        created = await client.post(f"/api/live/projects/{pid}/timer-rules", json={
            "name": pid, "schedule": {"kind": "hours", "every": 1}, "goal": "Keep it green"})
        rules[pid] = created.json()["rule_id"]
    newer = commit_file(work, "lib.txt", "new\n")
    git(work, "push", "-q", str(bare), "main")
    (folder / "notes.txt").write_text("edited\n", encoding="utf-8")
    clock.now = DAY1 + timedelta(hours=1)
    fired = {fire["rule_id"]: fire for fire in await sched.tick_timer_rules()}
    up, files = fired[rules["up"]], fired[rules["files"]]
    assert (up["outcome"], up["sync"]["kind"], up["sync"]["status"]) == ("started", "upstream", "synced")
    assert sched.get_project("up")["integration_commit"] == newer
    assert (files["outcome"], files["sync"]["kind"], files["sync"]["status"]) == ("started", "local_folder", "synced")
    snapshot = sched.project_source("files")["commit"]
    assert sched._is_ancestor("files", snapshot, sched.get_project("files")["integration_commit"])


async def test_a_sync_that_failed_its_merge_checks_blocks_the_rule_until_the_baseline_is_in(env):
    sched, client, clock, repo = env["sched"], env["client"], env["clock"], env["repo"]
    rule = await create_rule(client, schedule={"kind": "hours", "every": 1})
    newer = commit_file(repo, "lib.txt", "new\n")
    git(sched.config.bare_repos_dir / f"{PID}.git", "fetch", "-q", str(repo), "main:refs/heads/agent/shop/_sync/x")
    with sched.storage.transaction() as conn:
        conn.execute(
            "INSERT INTO baseline_syncs (sync_id, project_id, kind, label, baseline_commit, pin_branch, status,"
            " result_json, created_at) VALUES ('sync-1', ?, 'local_git', 'main of the repo', ?, 'p', 'FAILED', ?,"
            " '2026-12-14T00:00:00Z')", (PID, newer, '{"failed_checks": [{"name": "tests", "exit_code": 1}]}'),
        )
    clock.now = DAY1 + timedelta(hours=1)
    (blocked,) = await sched.tick_timer_rules()
    assert (blocked["outcome"], blocked["run_id"]) == ("sync_blocked", None)
    assert "failed post-merge verification (tests)" in blocked["reason"]
    assert "timer_rule_blocked" in inbox_kinds(sched)
    # Once the baseline is in (here: the operator's own sync), the rule goes on.
    sched.sync_local_baseline(PID, branch="main", source_path=str(repo), actor_id="operator")
    clock.now += timedelta(hours=1)
    (started,) = await sched.tick_timer_rules()
    assert started["outcome"] == "started"
    assert "timer_rule_blocked" not in inbox_kinds(sched)


async def test_consecutive_failed_runs_switch_the_rule_off_at_its_limit_and_a_success_resets(env):
    sched, client, clock = env["sched"], env["client"], env["clock"]
    rule = await create_rule(client, failure_limit=2, schedule={"kind": "hours", "every": 1})
    rid = rule["rule_id"]

    async def fire_next():
        clock.now += timedelta(hours=1)
        (fired,) = await sched.tick_timer_rules()
        assert fired["outcome"] == "started", fired
        return fired["run_id"]

    finish_run(sched, await fire_next(), ok=False)
    sched.settle_timer_rule_runs()
    assert sched.get_timer_rule(rid)["consecutive_failures"] == 1
    finish_run(sched, await fire_next(), ok=True)
    sched.settle_timer_rule_runs()
    assert sched.get_timer_rule(rid)["consecutive_failures"] == 0
    sched.cancel_run(project_id=PID, run_id=await fire_next(), brain_id=BRAIN)  # the Brain ended it: a failure
    sched.cancel_run(project_id=PID, run_id=await fire_next())  # the operator cancelled: neither
    sched.settle_timer_rule_runs()
    assert sched.get_timer_rule(rid)["consecutive_failures"] == 1
    finish_run(sched, await fire_next(), ok=False)
    await sched.tick_timer_rules()  # settles, then finds the rule off: nothing fires
    stopped = sched.get_timer_rule(rid)
    assert (stopped["enabled"], stopped["disabled_reason"], stopped["consecutive_failures"]) == (False, "failure_limit", 2)
    assert len(fires(sched, rid)) == 5
    (event,) = [e for e in sched.list_events_since(project_id=PID) if e["event_type"] == "timer_rule.disabled"]
    assert event["payload"]["failures"] == 2
    assert "timer_rule_disabled" in inbox_kinds(sched)
    enabled = (await client.post(f"/api/live/timer-rules/{rid}/enable")).json()
    assert (enabled["enabled"], enabled["consecutive_failures"]) == (True, 0)
    assert "timer_rule_disabled" not in inbox_kinds(sched)


async def test_run_now_fires_a_slot_of_its_own_even_when_the_rule_is_off(env):
    sched, client = env["sched"], env["client"]
    rule = await create_rule(client, autonomy="semi", enabled=False)
    response = await client.post(f"/api/live/timer-rules/{rule['rule_id']}/run-now")
    assert response.status_code == 200, response.text
    fire = response.json()["fire"]
    assert (fire["outcome"], fire["trigger"]) == ("started", "manual") and fire["slot"].startswith("manual:")
    assert sched.storage.query_one("SELECT autonomy FROM runs WHERE run_id = ?", (fire["run_id"],))["autonomy"] == "semi"
    assert sched.get_timer_rule(rule["rule_id"])["last_slot"] is None  # scheduled slots are unaffected
    again = (await client.post(f"/api/live/timer-rules/{rule['rule_id']}/run-now")).json()["fire"]
    assert again["outcome"] == "skipped_open_run"
    assert (await client.post("/api/live/timer-rules/nope/run-now")).status_code == 404


async def test_only_the_operator_reaches_timer_rules(env):
    app, client = env["app"], env["client"]
    rule = await create_rule(client)
    paths = [
        ("get", f"/api/live/projects/{PID}/timer-rules", None),
        ("post", f"/api/live/projects/{PID}/timer-rules", {"name": "x", "schedule": {"kind": "hours", "every": 1}, "goal": "g"}),
        ("patch", f"/api/live/timer-rules/{rule['rule_id']}", {"autonomy": "full"}),
        ("post", f"/api/live/timer-rules/{rule['rule_id']}/enable", None),
        ("post", f"/api/live/timer-rules/{rule['rule_id']}/run-now", None),
        ("delete", f"/api/live/timer-rules/{rule['rule_id']}", None),
    ]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as anonymous:
        for method, path, body in paths:
            kwargs = {"json": body} if body is not None else {}
            for headers in ({}, env["brain"]):
                response = await anonymous.request(method.upper(), path, headers=headers, **kwargs)
                assert response.status_code == 401, (method, path, headers, response.status_code)
    assert env["sched"].get_timer_rule(rule["rule_id"])["autonomy"] == "suggest"
    # No Brain RPC route and no MCP tool names a rule.
    brain_paths = [r.path for r in app.routes if getattr(r, "path", "").startswith("/api/v1/brain")]
    assert brain_paths and not [p for p in brain_paths if "rule" in p or "timer" in p]
    from ma_brain import mcp_server
    source = open(mcp_server.__file__, encoding="utf-8").read()
    assert "timer" not in source and "timer-rules" not in source


async def test_inbox_actions_of_timer_rules_name_existing_routes(env):
    sched, client, app = env["sched"], env["client"], env["app"]
    rule = await create_rule(client)
    for brain in sched.list_brains():
        sched.revoke_brain(brain["brain_id"])
    fire = (await client.post(f"/api/live/timer-rules/{rule['rule_id']}/run-now")).json()["fire"]
    assert fire["outcome"] == "no_brain"
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE timer_rules SET enabled = 0, disabled_reason = 'failure_limit' WHERE rule_id = ?",
                     (rule["rule_id"],))
    items = [i for i in sched.get_operator_inbox(PID)["items"] if i["kind"].startswith("timer_rule")]
    assert sorted(i["kind"] for i in items) == ["timer_rule_blocked", "timer_rule_disabled"]
    routes = [r for r in app.routes if getattr(r, "path", "").startswith("/api/live/")]
    for action in [a for item in items for a in item["actions"]]:
        assert any(r.path_regex.match(action["path"]) and action["method"] in r.methods for r in routes), action


async def test_the_brokers_own_loop_fires_a_due_rule(env):
    """The lifespan starts the timer loop (`ma_broker/server.py`); its first pass fires a rule that is due."""
    app, sched, clock = env["app"], env["sched"], env["clock"]
    rule = await create_rule(env["client"])
    clock.now = DAY1 + timedelta(hours=1)
    async with app.router.lifespan_context(app):
        for _ in range(3000):  # the first pass runs at once; the bound only covers a busy machine
            if fires(sched, rule["rule_id"]):
                break
            await asyncio.sleep(0.02)
    (fired,) = fires(sched, rule["rule_id"])
    assert (fired["trigger"], fired["outcome"]) == ("schedule", "started")
