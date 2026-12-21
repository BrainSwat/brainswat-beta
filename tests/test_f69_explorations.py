"""F69: explore tasks run and are verified like any task, are never merged, and can be carried forward."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

from helpers import make_report, sample_project_cfg, sample_task
from test_invariants import PID, WORKER, InvariantTestCase

from ma_brain.handoff_policy import build_compact_snapshot
from ma_brain.mcp_server import _DISPATCH_TASK_SPEC_GUIDANCE, BrokerBrainClient, create_mcp_server, normalize_task_spec
from ma_broker.scheduler import PolicyViolationError, StateConflictError
from ma_broker.scheduling.explore import InvalidExplorationReferenceError
from ma_core.operator_auth import decide
from ma_git.task_branches import branch_head
from ma_git.worktree_manager import WorktreeManager

LATER = 8 * 86400  # past the 7-day keep of the branch sweep


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "--git-dir", str(repo), *args], text=True).strip()


class ExplorationTests(InvariantTestCase):
    def setUp(self) -> None:
        super().setUp()
        root = Path(self._tmp.name)
        self.bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        self.manager = WorktreeManager(root / "author-repos", root / "author-wt")

    def spec(self, task_id: str, *, explore: bool = False, base_from_task: str | None = None, **kw) -> dict:
        spec = sample_task(project_id=PID, run_id=self.run_id, task_id=task_id, title=f"Task {task_id}", **kw)
        if explore:
            spec["explore"] = True
        if base_from_task:
            spec["base_from_task"] = base_from_task
        return spec

    def submit_specs(self, *specs: dict) -> dict:
        return self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=list(specs))

    def integration(self) -> str:
        return git(self.bare, "rev-parse", "refs/heads/agent/integration")

    def run_task(self, claim: dict, filename: str, *, reviewed: bool = True) -> tuple[Path, str]:
        """Check the claim out like a Worker, commit one file, push and report SUCCESS; returns (worktree, head)."""
        spec = claim["task_spec"]
        wt, branch = self.manager.prepare_worktree(
            project_id=PID, remote_url=str(self.bare), task_id=spec["task_id"], attempt_no=claim["attempt_no"],
            agent_id=WORKER, base_commit=spec["base_commit"],
        )
        (wt / filename).parent.mkdir(parents=True, exist_ok=True)
        (wt / filename).write_text(f"{spec['task_id']}\n", encoding="utf-8")
        head, pushed = self.manager.commit_and_push(
            wt_path=wt, branch=branch, task_id=spec["task_id"], agent_id=WORKER, title=spec["title"],
        )
        report = make_report(claim, idempotency_key=f"{spec['task_id']}-{claim['attempt_no']}")
        report["git"].update(
            base_commit=spec["base_commit"], head_commit=head, pushed=pushed,
            changed_files=[{"path": filename, "change_type": "A", "additions": 1, "deletions": 0}],
        )
        status = self.sched.submit_report(report)["task_status"]
        self.assertEqual(status, "IN_REVIEW" if reviewed else "ACCEPTED")
        return wt, head

    def explore_and_accept(self, task_id: str, filename: str) -> str:
        self.submit_specs(self.spec(task_id, explore=True))
        (claim,) = self.claim()
        _, head = self.run_task(claim, filename)
        result = self.sched.accept_and_merge_task(project_id=PID, task_id=task_id)
        self.assertEqual((result["merged"], result.get("exploration")), (False, True))
        return head

    # --- accept -------------------------------------------------------------------------------------------------

    def test_accepting_an_exploration_never_moves_integration_and_keeps_its_branch(self) -> None:
        before = self.integration()
        project_commit = self.sched.get_project(PID)["integration_commit"]
        self.submit_specs(self.spec("e1", explore=True))
        (claim,) = self.claim()
        _, head = self.run_task(claim, "idea.txt")

        result = self.sched.accept_and_merge_task(project_id=PID, task_id="e1", review_summary="option A")
        self.assertEqual(
            (result["merged"], result["exploration"], result["status"], result["head_commit"]),
            (False, True, "ACCEPTED", head),
        )
        self.assertEqual(self.integration(), before)
        self.assertEqual(self.sched.get_project(PID)["integration_commit"], project_commit)
        task = self.task("e1")
        self.assertEqual((task["status"], task["merge_commit"]), ("ACCEPTED", None))
        self.assertEqual(branch_head(self.bare, claim["branch"]), head)
        (event,) = [
            json.loads(r["event_json"]) for r in self.storage.query_all(
                "SELECT event_json FROM events WHERE event_type = 'task.accepted' AND task_id = 'e1'")
        ]
        self.assertEqual((event["payload"]["exploration"], event["payload"]["integration_commit"]), (True, None))
        self.assertIn("accepted as an exploration", event["summary"])
        replay = self.sched.accept_and_merge_task(project_id=PID, task_id="e1")
        self.assertEqual((replay["merged"], replay["exploration"], replay["already_accepted"]), (False, True, True))
        self.assertEqual(self.sched.get_task_report(project_id=PID, task_id="e1")["explore"], True)

    def test_auto_merge_runs_leave_explorations_for_review(self) -> None:
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="auto", auto_merge_low_risk=True)["run_id"]
        before = self.integration()
        self.submit_specs(self.spec("e1", explore=True))
        (claim,) = self.claim()
        self.run_task(claim, "idea.txt")
        self.assertEqual(self.task("e1")["status"], "IN_REVIEW")
        self.assertEqual(self.integration(), before)

    # --- overlap queue ------------------------------------------------------------------------------------------

    def test_explorations_skip_the_scope_overlap_queue_but_normal_tasks_still_queue(self) -> None:
        same = ["src/app.py"]
        self.submit_specs(
            self.spec("e1", explore=True, scope_paths=same), self.spec("e2", explore=True, scope_paths=same),
        )
        self.assertEqual(sorted(c["task_spec"]["task_id"] for c in self.claim(5)), ["e1", "e2"])
        # An exploration in flight does not hold up a normal task on the same files either.
        self.submit_specs(self.spec("n1", scope_paths=same), self.spec("n2", scope_paths=same))
        self.assertEqual([c["task_spec"]["task_id"] for c in self.claim(5)], ["n1"])
        self.assertEqual(self.sched.get_task_waiting_reason("n2")["reason"], "scope_overlap")
        self.assertEqual(self.sched.get_task_waiting_reason("n2")["other_task_id"], "n1")
        # Nor does a normal task in flight hold up a later exploration.
        self.submit_specs(self.spec("e3", explore=True, scope_paths=same))
        self.assertEqual([c["task_spec"]["task_id"] for c in self.claim(5)], ["e3"])

    # --- validation ---------------------------------------------------------------------------------------------

    def test_validation_of_explore_and_base_from_task(self) -> None:
        for task_type, sandbox in (("REVIEW", "workspace-write"), ("IMPLEMENT", "read-only")):
            with self.subTest(task_type=task_type), self.assertRaisesRegex(
                PolicyViolationError, "explorations are for code-changing tasks",
            ):
                self.submit_specs({**self.spec("r1", explore=True, sandbox_mode=sandbox), "task_type": task_type})
        self.submit("plain")
        (claim,) = self.claim()
        self.run_task(claim, "plain.txt")
        self.sched.accept_and_merge_task(project_id=PID, task_id="plain")
        with self.assertRaisesRegex(InvalidExplorationReferenceError, "not an exploration"):
            self.submit_specs(self.spec("f1", base_from_task="plain"))
        with self.assertRaisesRegex(InvalidExplorationReferenceError, "not in project"):
            self.submit_specs(self.spec("f2", base_from_task="elsewhere"))
        other_cfg = sample_project_cfg("other")
        self.sched.register_project(other_cfg)
        other_run = self.sched.create_or_update_run(project_id="other", goal="x")["run_id"]
        self.sched.submit_task_dag(project_id="other", run_id=other_run, tasks=[
            {**sample_task(project_id="other", run_id=other_run, task_id="oe", title="Other exploration"),
             "explore": True},
        ])
        with self.assertRaisesRegex(InvalidExplorationReferenceError, "not in project"):
            self.submit_specs(self.spec("f3", base_from_task="oe"))
        self.submit_specs(self.spec("e1", explore=True))
        with self.assertRaisesRegex(InvalidExplorationReferenceError, "accept it as an exploration"):
            self.submit_specs(self.spec("f4", base_from_task="e1"))
        self.assertIsNone(self.storage.query_one("SELECT 1 FROM tasks WHERE task_id LIKE 'f%'"))

    # --- carrying forward, sweep and delete ---------------------------------------------------------------------

    def test_continuing_an_exploration_starts_at_its_head_and_merges_it_into_integration(self) -> None:
        head = self.explore_and_accept("e1", "idea.txt")
        self.submit_specs(self.spec("f1", base_from_task="e1"))
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["base_commit"], head)
        wt, _ = self.run_task(claim, "polish.txt")
        self.assertEqual((wt / "idea.txt").read_text(encoding="utf-8"), "e1\n")
        result = self.sched.accept_and_merge_task(project_id=PID, task_id="f1")
        self.assertTrue(result["merged"])
        files = git(self.bare, "ls-tree", "--name-only", "refs/heads/agent/integration").split()
        self.assertIn("idea.txt", files)
        self.assertIn("polish.txt", files)
        # A replay of the same submission still succeeds after the exploration branch is gone (invariant 5).
        self.sched.delete_exploration_branch(project_id=PID, task_id="e1")
        self.submit_specs(self.spec("f1", base_from_task="e1"))
        with self.assertRaisesRegex(InvalidExplorationReferenceError, "was deleted"):
            self.submit_specs(self.spec("f2", base_from_task="e1"))

    def test_sweep_keeps_an_accepted_exploration_until_the_operator_deletes_it(self) -> None:
        self.explore_and_accept("e1", "idea.txt")
        explore_branch = self.storage.query_one("SELECT worktree_branch FROM leases WHERE task_id = 'e1'")["worktree_branch"]
        self.submit_specs(self.spec("f1", base_from_task="e1"))
        (claim,) = self.claim()
        self.run_task(claim, "polish.txt")
        with self.assertRaisesRegex(StateConflictError, "continues from exploration"):
            self.sched.delete_exploration_branch(project_id=PID, task_id="e1")
        self.sched.accept_and_merge_task(project_id=PID, task_id="f1")
        # The exploration's head is now on the integration branch, so only the F69 rule keeps it.
        self.assertEqual(git(self.bare, "merge-base", "--is-ancestor", branch_head(self.bare, explore_branch),
                             "refs/heads/agent/integration"), "")
        swept = self.sched.reap_task_branches(now_ts=time.time() + LATER, force=True)
        self.assertEqual(swept, {PID: 1})  # the follow-up's branch
        self.assertIsNotNone(branch_head(self.bare, explore_branch))
        self.assertEqual(self.sched.preview_task_branch_cleanup(now_ts=time.time() + LATER)[PID], {"exploration": 1})

        result = self.sched.delete_exploration_branch(project_id=PID, task_id="e1")
        self.assertEqual(result["deleted"], [explore_branch])
        self.assertIsNone(branch_head(self.bare, explore_branch))
        self.assertEqual(self.sched.delete_exploration_branch(project_id=PID, task_id="e1")["deleted"], [])

    def test_delete_is_for_ended_explorations_and_operator_only(self) -> None:
        self.submit_specs(self.spec("e1", explore=True), self.spec("n1"))
        with self.assertRaisesRegex(StateConflictError, "once it has ended"):
            self.sched.delete_exploration_branch(project_id=PID, task_id="e1")
        with self.assertRaisesRegex(StateConflictError, "not an exploration"):
            self.sched.delete_exploration_branch(project_id=PID, task_id="n1")
        path = "/api/live/tasks/e1/exploration-branch/delete"
        refused = decide(local_only=False, token="operator-token", method="POST", path=path, query_string="",
                         client_host="127.0.0.1", headers={"authorization": "Bearer brain-token"})
        self.assertEqual(refused.status, 401)
        allowed = decide(local_only=False, token="operator-token", method="POST", path=path, query_string="",
                         client_host="127.0.0.1", headers={"authorization": "Bearer operator-token"})
        self.assertTrue(allowed.allowed)
        tools = {tool.name for tool in asyncio.run(create_mcp_server(BrokerBrainClient()).list_tools())}
        self.assertFalse([name for name in tools if "branch" in name or "delete" in name])

    def test_what_merges_with_a_follow_up_is_checked_including_the_exploration(self) -> None:
        """The follow-up's own report starts at the exploration's head; the merge gates must see both diffs."""
        self.run_id = self.sched.create_or_update_run(project_id=PID, goal="auto", auto_merge_low_risk=True)["run_id"]
        before = self.integration()
        self.explore_and_accept("e1", ".github/workflows/ci.yml")  # high-risk path
        self.submit_specs(self.spec("e2", explore=True, base_from_task="e1"))  # explored further
        (claim,) = self.claim()
        self.run_task(claim, "more.txt")
        self.sched.accept_and_merge_task(project_id=PID, task_id="e2")
        self.submit_specs(self.spec("f1", base_from_task="e2"))
        (claim,) = self.claim()
        self.run_task(claim, "polish.txt")  # low risk on its own, so it would merge unreviewed
        self.assertEqual((self.task("f1")["status"], self.integration()), ("IN_REVIEW", before))
        # Control: the same small change on its own is merged automatically.
        self.submit_specs(self.spec("n1"))
        (claim,) = self.claim()
        self.run_task(claim, "small.txt", reviewed=False)
        self.assertEqual(self.task("n1")["status"], "ACCEPTED")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE projects SET config_json = json_set(config_json, '$.cross_review', json(?))",
                         ('{"paths": [".github/**"]}',))
        self.assertEqual(
            self.sched.accept_and_merge_task(project_id=PID, task_id="f1")["status"], "NEEDS_CROSS_REVIEW",
        )

    def test_a_session_follow_up_on_an_accepted_exploration_stays_an_exploration_on_its_head(self) -> None:
        head = self.explore_and_accept("e1", "idea.txt")
        child = self.sched.continue_task_session(project_id=PID, task_id="e1", message="try it with caching")["task_id"]
        task = self.task(child)
        spec = json.loads(task["spec_json"])
        self.assertEqual((spec["explore"], spec["base_from_task"], task["base_commit"]), (True, "e1", head))

    # --- what Studio reads ---------------------------------------------------------------------------------------

    def test_studio_payloads_mark_explorations_and_never_count_them_as_merged(self) -> None:
        self.submit_specs(self.spec("e1", explore=True), self.spec("e2", explore=True))
        for claim in self.claim(2):
            self.run_task(claim, f"{claim['task_spec']['task_id']}.txt")
        self.assertEqual([item.get("explore") for item in self.sched.get_operator_inbox(PID)["items"]], [True, True])
        self.sched.accept_and_merge_task(project_id=PID, task_id="e1")
        self.sched.delete_exploration_branch(project_id=PID, task_id="e1")
        (run,) = self.sched.get_project_runs_overview(PID)["runs"]
        self.assertEqual([(t["explore"], t["branch_deleted"]) for t in run["tasks"]], [(True, True), (True, False)])
        self.assertEqual(self.sched._task_counts([self.run_id])[self.run_id],
                         {"accepted": 0, "failed": 0, "cancelled": 0, "explored": 1})
        events = [json.loads(r["event_json"]) | {"seq": r["seq"]} for r in self.storage.query_all(
            "SELECT seq, event_json FROM events WHERE event_type = 'task.accepted'")]
        (card,) = self.sched._feed_cards(events, can_start=False)
        self.assertEqual((card["kind"], card["tasks"][0]["explore"]), ("explored", True))

    # --- closing check ------------------------------------------------------------------------------------------

    def test_a_run_of_only_explorations_skips_the_closing_check(self) -> None:
        self.sched.set_land_verification_commands(PID, [{"name": "full", "cmd": "python -m pytest -q", "required": True}])
        self.explore_and_accept("e1", "idea.txt")
        self.assertEqual(self.sched.get_run(self.run_id)["status"], "COMPLETED")
        self.assertIsNone(self.storage.query_one("SELECT 1 FROM run_checks WHERE run_id = ?", (self.run_id,)))
        completed = json.loads(self.storage.query_one(
            "SELECT event_json FROM events WHERE event_type = 'run.completed' AND run_id = ?", (self.run_id,),
        )["event_json"])
        self.assertEqual(completed["payload"]["closing_check_skipped"], "no_merged_commits")
        (card,) = self.sched._feed_cards([{**completed, "seq": 1}], can_start=False)
        self.assertTrue(card["check_skipped"])  # B131 ②: the conversation says so too

    # --- conflict redo ------------------------------------------------------------------------------------------

    def test_a_fresh_conflict_redo_merges_the_exploration_back_in(self) -> None:
        head = self.explore_and_accept("e1", "idea.txt")
        self.submit_specs(self.spec("f1", base_from_task="e1"))
        (claim,) = self.claim()
        self.run_task(claim, "polish.txt")
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'MERGE_CONFLICT' WHERE task_id = 'f1'")
        self.sched.reject_and_requeue_task(project_id=PID, task_id="f1", review_feedback="redo", fresh=True)
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["base_commit"], self.integration())
        update = claim["task_context"]["merge_base_update"]
        self.assertEqual((update["from_commit"], update["from_branch"].split("/")[2]), (head, "e1"))


class ExplorationBrainViewTests(InvariantTestCase):
    def test_brain_sees_the_flags_and_static_guidance(self) -> None:
        spec = normalize_task_spec(
            {"title": "Try A", "target_agent": WORKER, "explore": True, "base_from_task": "e0",
             "scope": {"paths": ["src/a.py"]}},
            project_id=PID, run_id=self.run_id,
        )
        self.assertEqual((spec["explore"], spec["base_from_task"]), (True, "e0"))
        self.assertNotIn("explore", normalize_task_spec({"title": "Plain", "target_agent": WORKER},
                                                        project_id=PID, run_id=self.run_id))
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[
            {**sample_task(project_id=PID, run_id=self.run_id, task_id="e1", title="Try A"), "explore": True},
        ])
        compact = build_compact_snapshot(self.sched.get_project_snapshot(PID))
        (task,) = compact["tasks"]
        self.assertTrue(task["explore"])
        for name in ("submit_task_dag", "dispatch_single_task"):
            tool = next(t for t in asyncio.run(create_mcp_server(BrokerBrainClient()).list_tools()) if t.name == name)
            self.assertIn(_DISPATCH_TASK_SPEC_GUIDANCE, tool.description)
        self.assertIn("`explore: true`", _DISPATCH_TASK_SPEC_GUIDANCE)
        self.assertIn("`base_from_task", _DISPATCH_TASK_SPEC_GUIDANCE)
        self.assertNotRegex(_DISPATCH_TASK_SPEC_GUIDANCE, r"\d")  # static: no counts, ids or times
