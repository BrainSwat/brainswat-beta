"""F85: undoing an accepted task whose change is on the integration branch and has not been delivered."""

from __future__ import annotations

import json
import subprocess
import time

import httpx
import pytest

from helpers import make_report, mock_executor, sample_project_cfg, sample_task
from ma_brain.handoff_policy import build_compact_snapshot
from ma_broker.scheduler import BrokerScheduler, StateConflictError
from ma_broker.scheduling.events import matches_awaited_event
from ma_broker.scheduling.common import ACTIONABLE_EVENT_TYPES
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_git.commit_text import commit_message
from ma_git.git_http_gateway import init_bare_repo
from test_project_import import git

PID, AGENT = "shop", "local-mock-1"
WHO = ("-c", "user.name=t", "-c", "user.email=t@example.test")
LIST = "".join(f"line {n}\n" for n in range(1, 31))
CHECK = [{"name": "all", "cmd": "make check", "required": True, "timeout_sec": 60}]
PASSED = {"status": "PASSED", "checks": [{"name": "all", "passed": True, "exit_code": 0}]}
FAILED = {"status": "FAILED", "checks": [{"name": "all", "passed": False, "exit_code": 2, "detail": "boom"}]}


class Shop:
    """A project with one file of thirty lines, and an agent that changes lines of it."""

    def __init__(self, root, sched, *, strategy="merge-no-ff", checks=(), config=None) -> None:
        self.root, self.sched = root, sched
        cfg = sample_project_cfg(PID)
        cfg["git"]["default_merge_strategy"] = strategy
        if checks:
            cfg["land_verification_commands"] = list(checks)
        cfg.update(config or {})
        sched.register_project(cfg)
        self.bare = sched.config.bare_repos_dir / f"{PID}.git"
        self.copy = root / "copy"
        subprocess.run(["git", "clone", "-q", str(self.bare), str(self.copy)], check=True, capture_output=True)
        git(self.copy, "checkout", "-q", "-B", "start")
        (self.copy / "list.txt").write_text(LIST, encoding="utf-8")
        git(self.copy, "add", "-A")
        git(self.copy, *WHO, "commit", "-q", "-m", "start")
        git(self.copy, "push", "-q", "--force", "origin", "HEAD:refs/heads/main", "HEAD:refs/heads/agent/integration")
        with sched.storage.transaction() as conn:
            conn.execute("UPDATE projects SET integration_commit = ?", (git(self.copy, "rev-parse", "HEAD"),))
        self.online()
        self.keys = 0

    def online(self) -> None:
        self.sched.register_worker({"schema_version": "1.0", "node_id": "node-1", "host_os": "linux",
                                    "reported_at": utc_now_iso(), "executors": [mock_executor(AGENT)]})

    def plan(self, *tasks, run="r1", brain=None, **values) -> None:
        self.sched.create_or_update_run(project_id=PID, run_id=run, title="Batch", goal="g", **values)
        self.sched.submit_task_dag(project_id=PID, run_id=run, tasks=[
            task if isinstance(task, dict) else sample_task(project_id=PID, run_id=run, task_id=task, title=f"Do {task}")
            for task in tasks
        ])

    def claim(self):
        (claim,) = self.sched.claim_tasks(node_id="node-1", executor_ids=[AGENT])
        return claim

    def work(self, claim, edits, *, accept=True):
        """What the Worker does: start where the claim says, change lines, commit, push, report."""
        spec = claim["task_spec"]
        git(self.copy, "fetch", "-q", "origin")
        again = (spec.get("context_pack") or {}).get("resume_from_branch")
        git(self.copy, "checkout", "-q", "-B", "task", f"origin/{again}" if again else spec["base_commit"])
        lines = (self.copy / "list.txt").read_text(encoding="utf-8").splitlines()
        for number, said in edits.items():
            lines[number - 1] = said
        (self.copy / "list.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        git(self.copy, "add", "-A")
        git(self.copy, *WHO, "commit", "-q", "--allow-empty", "-m",
            commit_message(spec["title"], task_id=spec["task_id"], agent_id=AGENT))
        git(self.copy, "push", "-q", "--force", "origin", f"HEAD:refs/heads/{claim['branch']}")
        self.keys += 1
        report = make_report(claim, idempotency_key=str(self.keys))
        report["git"].update(head_commit=git(self.copy, "rev-parse", "HEAD"), base_commit=spec["base_commit"])
        self.sched.submit_report(report)
        if accept:
            self.accept(spec["task_id"])
        return report

    def accept(self, task_id):
        done = self.sched.accept_and_merge_task(project_id=PID, task_id=task_id)
        assert done["merged"], done
        return done

    def three(self, *, close=True) -> None:
        self.plan("one", "two", "three")
        for number in range(3):
            claim = self.claim()
            place = {"one": 3, "two": 13, "three": 23}[claim["task_spec"]["task_id"]]
            self.work(claim, {place: f"from {claim['task_spec']['task_id']}"})
        if close and self.checks():
            self.answer(PASSED)

    def checks(self):
        return self.sched.storage.query_all("SELECT * FROM node_diagnostics WHERE status IN ('PENDING', 'RUNNING')")

    def told(self, diag_id, result):
        self.sched.record_diagnostic_result(diag_id=diag_id, result=result)

    def answer(self, result):
        """The Worker's answer to the one check that waits."""
        (check,) = self.checks()
        self.told(check["diag_id"], result)
        return json.loads(check["payload_json"])

    def lines(self, ref="agent/integration"):
        found = git(self.bare, "show", f"{ref}:list.txt").splitlines()
        return [line for line in found if line.startswith("from")]

    def head(self):
        return git(self.bare, "rev-parse", "agent/integration")

    def task(self, task_id):
        return self.sched.storage.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))

    def undo(self, task_id="two", **how):
        return self.sched.undo_task(PID, task_id, **how)

    def events(self, kind):
        return [json.loads(row["event_json"]) for row in self.sched.storage.query_all(
            "SELECT event_json FROM events WHERE event_type = ? ORDER BY seq", (kind,))]

    def seen(self, task_id="two"):
        runs = self.sched.get_project_runs_overview(PID)["runs"]
        return next(task for run in runs for task in run["tasks"] if task["task_id"] == task_id)

    def sent(self, kind, **payload):
        with self.sched.storage.transaction() as conn:
            self.sched._emit_event(conn=conn, event_type=kind, severity="INFO", project_id=PID, actor_kind="human",
                                   actor_id="operator", summary="sent", payload=payload)


@pytest.fixture
def make(tmp_path):
    stores = []

    def build(**how) -> Shop:
        config = BrokerConfig(data_dir=tmp_path / "broker")
        storage = BrokerStorage(config.db_path)
        stores.append(storage)
        init_bare_repo(config.bare_repos_dir, PID)
        return Shop(tmp_path, BrokerScheduler(storage, config), **how)

    yield build
    for storage in stores:
        storage.close()


@pytest.mark.parametrize("strategy", ["merge-no-ff", "squash"])
def test_undoing_the_middle_of_three_keeps_the_other_two(make, strategy):
    shop = make(strategy=strategy)
    shop.three()
    before, target = shop.head(), shop.task("two")["merge_commit"]
    done = shop.undo()
    assert (done["status"], shop.lines()) == ("DONE", ["from one", "from three"])
    assert git(shop.bare, "rev-parse", f"{shop.head()}^") == before, "one new commit on top, nothing rewritten"
    task = shop.task("two")
    assert (task["status"], task["merge_commit"]) == ("CANCELLED", None)
    assert shop.sched.get_project(PID)["integration_commit"] == shop.head()
    assert shop.lines("main") == [], "the user's branch is not touched"
    assert [e["task_id"] for e in shop.events("task.undone")] == ["two"]
    assert shop.seen()["undo"]["status"] == "DONE" and "undo" not in shop.seen("one")
    assert shop.undo()["undo_id"] == done["undo_id"], "pressed again it is the same one"
    # A sweep that looks for merges by their trailer does not find the task merged again.
    shop.sched._task_merge_commits(shop.bare, "agent/integration", {"two": None}, dry_run=False)
    assert target and shop.task("two")["merge_commit"] is None


@pytest.mark.parametrize("strategy", ["merge-no-ff", "squash"])
@pytest.mark.parametrize("how", ["retry", "continue"])
def test_done_again_after_an_undo_its_change_arrives(make, how, strategy):
    shop = make(strategy=strategy)
    shop.three()
    shop.undo()
    if how == "retry":
        start = shop.sched.retry_failed_task(project_id=PID, task_id="two", feedback="Say it louder")["start"]
        assert start == {"session": "new", "code": "integration"}
    else:
        shop.sched.continue_task_session(project_id=PID, task_id="two", message="Say it louder")
    claim = shop.claim()
    assert claim["task_spec"]["base_commit"] == shop.head()
    assert "resume_from_branch" not in claim["task_spec"]["context_pack"]
    assert "undone" in claim["task_spec"]["context_pack"]["followup_prompt"]
    shop.work(claim, {13: "from two again"})
    assert shop.lines() == ["from one", "from two again", "from three"]
    assert "undo" not in shop.seen()
    assert shop.undo()["status"] == "DONE", "and it can be undone once more"
    assert shop.lines() == ["from one", "from three"]


def test_nothing_goes_on_from_an_undone_attempt_and_no_branch_brings_it_along_unseen(make):
    shop = make()
    shop.three()
    old = shop.sched.storage.query_one("SELECT worktree_branch FROM leases WHERE task_id = 'two'")["worktree_branch"]
    shop.undo()
    with pytest.raises(StateConflictError, match="undone"):
        shop.sched.retry_failed_task(project_id=PID, task_id="two", resume_from_attempt=1)
    # An agent that goes on from the old commits all the same: git would take them for merged and drop them.
    shop.plan("four", run="r2")
    claim = shop.claim()
    claim["task_spec"].setdefault("context_pack", {})["resume_from_branch"] = old
    shop.work(claim, {28: "from four"}, accept=False)
    with pytest.raises(StateConflictError, match="undone"):
        shop.accept("four")
    # One that began at the merged result, or before it, is fine, and does not bring the change back.
    shop.plan("five", run="r3")
    claim = shop.claim()
    claim["task_spec"]["base_commit"] = git(shop.bare, "rev-parse", f"{shop.head()}^")
    shop.work(claim, {29: "from five"})
    assert shop.lines() == ["from one", "from three", "from five"]


def test_put_back_and_undone_again(make):
    shop = make()
    shop.three()
    first = shop.undo()
    back = shop.undo(restore=True)
    assert (back["action"], back["status"], shop.lines()) == ("RESTORE", "DONE", ["from one", "from two", "from three"])
    task = shop.task("two")
    assert (task["status"], task["merge_commit"]) == ("ACCEPTED", shop.head())
    assert "undo" not in shop.seen()
    again = shop.undo()
    assert again["undo_id"] != first["undo_id"] and shop.lines() == ["from one", "from three"]


def test_a_conflict_with_later_work_leaves_everything_as_it_was(make):
    shop = make()
    shop.three()
    shop.plan("later", run="r2")
    shop.work(shop.claim(), {13: "from later", 14: "and more"})
    before = (shop.head(), dict(shop.task("two")), git(shop.bare, "for-each-ref", "--format=%(refname)"))
    stopped = shop.undo()
    assert (stopped["status"], stopped["files"]) == ("CONFLICT", ["list.txt"])
    assert (shop.head(), dict(shop.task("two")), git(shop.bare, "for-each-ref", "--format=%(refname)")) == before
    assert shop.seen()["undo"]["status"] == "CONFLICT"
    clone = shop.sched.config.remote_clones_dir / PID
    assert git(clone, "status", "--porcelain") == ""


def test_an_agent_takes_it_out_after_a_conflict(make):
    shop = make()
    shop.three()
    shop.plan("later", run="r2")
    shop.work(shop.claim(), {13: "from later"})
    shop.undo()
    with pytest.raises(ValueError):
        shop.sched.dispatch_undo_task(PID, "two", target_agent="nobody")
    helper = shop.sched.dispatch_undo_task(PID, "two", target_agent=AGENT)["task_id"]
    with pytest.raises(StateConflictError):
        shop.undo()
    claim = shop.claim()
    spec = claim["task_spec"]
    assert spec["scope"]["paths"] == ["list.txt"] and shop.task("two")["merge_commit"] in spec["objective"]["summary"]
    assert shop.seen()["undo"]["helper"]["task_id"] == helper
    shop.work(claim, {13: "line 13, later"}, accept=False)
    assert shop.task("two")["status"] == "ACCEPTED", "its word alone settles nothing"
    shop.accept(helper)
    assert shop.task("two")["status"] == "CANCELLED" and shop.seen()["undo"]["status"] == "DONE"
    with pytest.raises(StateConflictError):
        shop.undo(restore=True)
    with pytest.raises(StateConflictError):
        shop.undo(helper)
    shop.sched.retry_failed_task(project_id=PID, task_id="two")
    shop.work(shop.claim(), {13: "from two again"})
    assert "from two again" in shop.lines()


def test_what_the_conversation_tells(make):
    shop = make()
    shop.three()
    sched = shop.sched
    sched.undo_task(PID, "two")
    sched.undo_task(PID, "two", restore=True)
    sched.undo_task(PID, "two")
    cards = [card for card in sched._feed_cards(sched.list_events_since(project_id=PID)) if card["kind"] in ("undone", "restored")]
    assert [(card["kind"], (card.get("task") or card["tasks"][0])["task_id"]) for card in cards] == [
        ("undone", "two"), ("restored", "two"), ("undone", "two")]
    assert sched._task_counts(["r1"])["r1"] == {"accepted": 2, "failed": 0, "cancelled": 1, "undone": 1}


def test_what_an_agent_is_handed_after_failed_checks(make):
    """What needs the change is in a file nobody knows, so no scope is named; the talk shows no words of ours as the operator's."""
    shop = make(checks=CHECK)
    shop.three()
    shop.undo()
    shop.answer(FAILED)
    helper = shop.sched.dispatch_undo_task(PID, "two", target_agent=AGENT)["task_id"]
    spec = json.loads(shop.task(helper)["spec_json"])
    assert not (spec.get("scope") or {}).get("paths") and "checks fail: all" in spec["objective"]["summary"]
    (card,) = [card for card in shop.sched._feed_cards(shop.sched.list_events_since(project_id=PID)) if card.get("by") == "operator"
               and card["tasks"][0]["task_id"] == helper]
    assert card["text"] == spec["title"]
    shop.sched.create_brain("planner", "planner", [PID])
    talk = shop.sched.create_conversation(project_id=PID, brain_id="planner")["conversation_id"]
    with shop.sched.storage.transaction() as conn:
        conn.execute("UPDATE runs SET conversation_id = ?", (talk,))
    assert shop.sched.search_conversations(PID, "checks fail: all")["said"] == [], "found is only what is shown"
    assert [hit["seq"] for hit in shop.sched.search_conversations(PID, spec["title"])["said"]] == [card["seq"]]


def test_with_checks_the_branch_moves_only_after_a_pass(make):
    shop = make(checks=CHECK)
    shop.three()
    before = shop.head()
    waiting = shop.undo()
    assert (waiting["status"], shop.head(), shop.task("two")["status"]) == ("VERIFYING", before, "ACCEPTED")
    assert shop.undo()["undo_id"] == waiting["undo_id"], "pressed twice"
    asked = shop.answer(FAILED)
    assert asked["commands"] == CHECK and asked["commit"] != before
    assert (shop.head(), shop.task("two")["status"]) == (before, "ACCEPTED")
    seen = shop.seen()["undo"]
    assert (seen["status"], seen["failed_checks"][0]["name"]) == ("FAILED", "all")
    shop.undo()
    shop.answer(PASSED)
    assert (shop.lines(), shop.seen()["undo"]["checked"]) == (["from one", "from three"], True)
    assert not git(shop.bare, "for-each-ref", "refs/heads/agent/shop/_verify"), "nothing is left behind"


def test_without_the_checks_when_the_operator_says_so_or_nobody_can_run_them(make):
    shop = make(checks=CHECK)
    shop.three()
    with shop.sched.storage.transaction() as conn:
        conn.execute("UPDATE worker_nodes SET status = 'OFFLINE'")
    assert shop.undo()["status"] == "ERROR" and shop.task("two")["status"] == "ACCEPTED"
    done = shop.undo(unchecked=True)
    assert (done["status"], done["checked"], shop.lines()) == ("DONE", False, ["from one", "from three"])


def test_a_merge_meanwhile_builds_the_undo_again_and_a_check_nobody_answers_ends(make):
    shop = make(checks=CHECK)
    shop.three()
    shop.undo()
    (old,) = shop.checks()
    shop.plan("four", run="r2")
    shop.work(shop.claim(), {28: "from four"})
    shop.told(old["diag_id"], PASSED)
    assert "from two" in shop.lines(), "what passed was not the code that is there now"
    payloads = [json.loads(row["payload_json"]) for row in shop.checks()]
    (rebuilt,) = [row for row in shop.checks() if "_verify" in json.loads(row["payload_json"])["branch"]]
    assert json.loads(old["payload_json"])["commit"] not in [p["commit"] for p in payloads]
    shop.told(rebuilt["diag_id"], PASSED)
    assert shop.lines() == ["from one", "from three", "from four"]
    shop.undo("one")
    shop.sched.reap_task_undos(now_ts=time.time() + 100_000)
    assert shop.seen("one")["undo"]["status"] == "ERROR" and "from one" in shop.lines()


@pytest.mark.parametrize("moved", [True, False])
def test_an_undo_that_a_crash_cut_short_is_finished(make, monkeypatch, moved):
    shop = make()
    shop.three()
    before = shop.head()
    monkeypatch.setattr(shop.sched, "_apply_undo", lambda undo_id: None)
    waiting = shop.undo()
    row = shop.sched._undo_row(waiting["undo_id"])
    assert (row["status"], shop.head()) == ("READY", before)
    if moved:  # it stopped between git and the database
        git(shop.bare, "update-ref", "refs/heads/agent/integration", row["commit"], before)
    monkeypatch.undo()
    shop.sched.reap_task_undos()
    assert (shop.lines(), shop.task("two")["status"]) == (["from one", "from three"], "CANCELLED")
    assert shop.sched.get_project(PID)["integration_commit"] == shop.head() == row["commit"]


def test_the_batch_closes_on_the_new_code(make):
    """Undone while the closing check runs: its answer is about code that is gone."""
    shop = make(checks=CHECK)
    shop.three(close=False)
    (closing,) = shop.checks()
    assert shop.sched.get_run("r1")["status"] == "VERIFYING"
    shop.undo()
    (undo,) = [row for row in shop.checks() if row["diag_id"] != closing["diag_id"]]
    shop.told(undo["diag_id"], PASSED)
    assert shop.sched.get_run("r1")["status"] == "COMPLETED", "what passed on this code need not run twice"
    (completed,) = shop.events("run.completed")
    assert (completed["payload"]["closing_check"]["commit"], completed["payload"]["closing_check"]["status"]) == (shop.head(), "PASSED")
    shop.told(closing["diag_id"], PASSED)
    assert len(shop.events("run.completed")) == 1


def test_undone_unchecked_the_open_batch_is_checked_before_it_ends(make):
    shop = make(checks=CHECK)
    shop.three(close=False)
    shop.undo(unchecked=True)
    (closing,) = shop.checks()
    assert json.loads(closing["payload_json"])["commit"] == shop.head()
    assert shop.sched.get_run("r1")["status"] == "VERIFYING"


def test_the_only_task_undone_leaves_a_finished_batch(make):
    shop = make()
    shop.plan("one")
    shop.work(shop.claim(), {3: "from one"})
    shop.undo("one")
    assert (shop.sched.get_run("r1")["status"], shop.lines()) == ("COMPLETED", [])
    assert shop.sched.latest_delivered_run(PID) is None


def test_who_builds_on_it_waits_again_and_only_then_the_planner_is_asked(make):
    shop = make()
    after = sample_task(project_id=PID, run_id="r1", task_id="after", title="Do after", depends_on=["two"])
    last = sample_task(project_id=PID, run_id="r1", task_id="last", title="Do last", depends_on=["after"])
    shop.plan("two", "other", after, last)
    for _ in range(2):
        claim = shop.claim()
        shop.work(claim, {13 if claim["task_spec"]["task_id"] == "two" else 3: f"from {claim['task_spec']['task_id']}"})
    assert shop.task("after")["status"] == "QUEUED"
    plan = shop.sched.undo_plan(PID, "two")
    assert plan["available"] and [task["task_id"] for task in plan["dependents"]] == ["after", "last"]
    shop.undo("two")
    assert shop.task("after")["status"] == "BLOCKED_DEPS"
    shop.undo("other")
    blocks, plain = shop.events("task.undone")
    assert matches_awaited_event(blocks, ACTIONABLE_EVENT_TYPES, "b1")
    assert not matches_awaited_event(plain, ACTIONABLE_EVENT_TYPES, "b1")
    shop.undo("two", restore=True)
    assert shop.task("after")["status"] == "QUEUED"
    seen = build_compact_snapshot(shop.sched.get_project_snapshot(PID))["undone_by_operator"]
    assert [task["task_id"] for task in seen["tasks"]] == ["other"] and "only when the operator asks" in seen["note"]


def test_a_planner_does_not_do_it_again_by_itself(make, monkeypatch):
    shop = make()
    shop.three()
    shop.undo()
    monkeypatch.setattr(shop.sched, "_require_brain_run_owner", lambda *a, **k: None)
    monkeypatch.setattr(shop.sched, "_require_brain_dispatch", lambda *a, **k: None)
    for again in (shop.sched.retry_failed_task, lambda **k: shop.sched.continue_task_session(message="go on", **k)):
        with pytest.raises(StateConflictError, match="operator"):
            again(project_id=PID, task_id="two", brain_id="b1")


@pytest.mark.parametrize(("kind", "payload", "key"), [
    ("integration.synced", {"direction": "land", "branch": "main", "new_commit": "HEAD"}, "branch main"),
    ("integration.synced", {"direction": "write_back", "new_commit": "HEAD"}, "folder"),
    ("project.upstream_pushed", {"branch": "bswat/x", "commit": "HEAD"}, "bswat/x"),
    ("run.pr_opened", {"commit": "HEAD"}, "pull request"),
    ("run.pr_failed", {"commit": "HEAD", "pushed": True}, "pull request"),
])
def test_what_was_delivered_stays(make, kind, payload, key):
    shop = make()
    shop.three()
    shop.sent(kind, **{name: shop.head() if value == "HEAD" else value for name, value in payload.items()})
    plan = shop.sched.undo_plan(PID, "two")
    assert not plan["available"] and key in plan["reason"]
    with pytest.raises(StateConflictError, match=key):
        shop.undo()
    assert "from two" in shop.lines()
    # What came after the delivery can be undone.
    shop.plan("four", run="r2")
    shop.work(shop.claim(), {28: "from four"})
    assert shop.undo("four")["status"] == "DONE"


def test_an_export_or_a_push_that_never_arrived_is_no_delivery(make):
    shop = make()
    shop.three()
    shop.sent("integration.synced", direction="export", branch="agent/integration", new_commit=shop.head())
    shop.sent("run.pr_failed", commit=shop.head(), pushed=False)
    assert shop.undo()["status"] == "DONE"


def test_the_users_own_repository_is_looked_at(make):
    shop = make()
    shop.three()
    theirs = shop.root / "theirs"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(shop.bare), str(theirs)], check=True, capture_output=True)
    git(theirs, "branch", "-r", "-d", "origin/agent/integration")
    git(theirs, "branch", "agent/integration", shop.head())
    with shop.sched.storage.transaction() as conn:
        conn.execute("INSERT INTO project_sources (project_id, kind, path, is_git, recorded_at) VALUES (?, 'local_dir', ?, 1, 'x')",
                     (PID, str(theirs)))
    assert shop.sched.undo_plan(PID, "two")["available"], "that branch is BrainSwat's own"
    git(theirs, "branch", "mine", "agent/integration")
    assert "mine" in shop.sched.undo_plan(PID, "two")["reason"]


def test_not_during_a_delivery_and_no_delivery_during_an_undo(make):
    shop = make(checks=CHECK, config={"github_pr": {"enabled": True, "repository": "team/shop"}})
    shop.three()
    shop.sched.delivery_running = lambda project_id: True
    with pytest.raises(StateConflictError, match="delivery"):
        shop.undo()
    shop.sched.delivery_running = None
    shop.undo()
    with pytest.raises(StateConflictError, match="being undone"):
        shop.sched.request_pull_request("r1")
    # It went out while the undo was being checked, by a way that does not ask: the undo gives up.
    shop.sent("integration.synced", direction="land", branch="main", new_commit=shop.head())
    shop.answer(PASSED)
    assert (shop.seen()["undo"]["status"], shop.task("two")["status"]) == ("FAILED", "ACCEPTED")


def test_what_has_nothing_to_undo_says_so(make):
    shop = make()
    look = sample_task(project_id=PID, run_id="r1", task_id="look", title="Look", sandbox_mode="read-only")
    look["task_type"] = "RESEARCH"
    shop.plan(look, {**sample_task(project_id=PID, run_id="r1", task_id="try", title="Try"), "explore": True}, "open")
    assert "changed nothing" in shop.sched.undo_plan(PID, "look")["reason"]
    assert "changed nothing" in shop.sched.undo_plan(PID, "try")["reason"]
    assert "not merged" in shop.sched.undo_plan(PID, "open")["reason"]
    with pytest.raises(LookupError):
        shop.sched.undo_plan(PID, "none")


def test_a_pull_request_asked_for_after_an_undo_carries_it(make):
    """Of the undone task's batch, and of a later one whose recorded commit still holds the change."""
    shop = make(checks=CHECK, config={"github_pr": {"enabled": True, "repository": "team/shop"}})
    shop.three()
    shop.plan("four", run="r2")
    shop.work(shop.claim(), {28: "from four"})
    shop.answer(PASSED)
    shop.undo()
    shop.answer(PASSED)
    for run in ("r1", "r2"):
        with shop.sched.storage.transaction() as conn:
            commit = shop.sched.pull_request_commit(conn, run)
        assert shop.lines(commit) == ["from one", "from three", "from four"]
        body = shop.sched._pr_body(shop.sched.get_run(run), commit)
        assert "Do two" not in body and f"Closing check at `{commit}` passed" in body
    shop.undo("two", restore=True, unchecked=True)
    with shop.sched.storage.transaction() as conn:
        commit = shop.sched.pull_request_commit(conn, "r2")
    assert "from two" in shop.lines(commit) and "not run" in shop.sched._pr_body(shop.sched.get_run("r2"), commit)


# ---- the routes ----------------------------------------------------------------------------------------------------


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_the_routes_and_what_a_delivery_shows(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            shop = Shop(tmp_path, app.state.scheduler)
            shop.three()
            theirs = tmp_path / "theirs"
            subprocess.run(["git", "clone", "-q", "-b", "main", str(shop.bare), str(theirs)], check=True, capture_output=True)
            with shop.sched.storage.transaction() as conn:
                conn.execute("INSERT INTO project_sources (project_id, kind, path, is_git, recorded_at)"
                             " VALUES (?, 'local_dir', ?, 1, 'x') ON CONFLICT(project_id) DO UPDATE SET kind = 'local_dir',"
                             " path = excluded.path, is_git = 1", (PID, str(theirs)))
            git(theirs, "branch", "-r", "-d", "origin/agent/integration")

            async def batch():
                body = (await client.get(f"/api/live/projects/{PID}/integration/diff")).json()
                return [task["task_id"] for task in body["tasks"]]

            url = "/api/live/tasks/two/undo"
            assert await batch() == ["one", "two", "three"]
            plan = (await client.get(url)).json()
            assert (plan["available"], plan["action"], plan["checks"], plan["dependents"]) == (True, "UNDO", False, [])
            assert (await client.post(url)).json()["status"] == "DONE"
            assert await batch() == ["one", "three"]
            assert (await client.get("/api/live/tasks/two")).json()["task"]["undo"]["status"] == "DONE"
            assert (await client.get(url)).json()["action"] == "RESTORE"
            assert (await client.post(url, json={"restore": True})).json()["status"] == "DONE"
            assert await batch() == ["one", "two", "three"]
            assert (await client.post(url + "/agent", json={"target_agent": AGENT})).status_code == 409
            assert (await client.get("/api/live/tasks/none/undo")).status_code == 404

            app.state.land_jobs._jobs[PID] = {"job_id": "x", "status": "running"}
            refused = await client.post(url, headers={"X-BSwat-Lang": "zh"})
            assert refused.status_code == 409 and refused.json()["detail"].startswith("正在交付")
            app.state.land_jobs._jobs.clear()
            with shop.sched.storage.transaction() as conn:
                conn.execute("INSERT INTO task_undos (undo_id, project_id, task_id, attempt_no, action, status, target_commit,"
                             " deadline_ts, created_at) VALUES ('u', ?, 'one', 1, 'UNDO', 'VERIFYING', 'x', 9e12, 'x')", (PID,))
            assert (await client.get(f"/api/live/projects/{PID}/delivery")).json()["reason_code"] == "undo_open"
            for way in ("land-main", "export"):
                assert (await client.post(f"/api/live/projects/{PID}/integration/{way}")).status_code in (400, 409)
            exported = await client.post(f"/api/live/projects/{PID}/integration/export")
            assert exported.status_code == 409 and "undone" in exported.json()["detail"]
    finally:
        app.state.storage.close()
