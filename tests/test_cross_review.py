"""F31: tasks whose changes hit cross-review paths merge only after another executor's passing REVIEW."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from helpers import make_report, passing_result, sample_task
from test_invariants import PID, WORKER, InvariantTestCase

from ma_broker.scheduling.common import PolicyViolationError
from ma_git.worktree_manager import WorktreeManager

REVIEWER = "reviewer-agent"


class CrossReviewTests(InvariantTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sched.set_cross_review(PID, ["src/core/**"])

    def implement(self, task_id: str = "impl", path: str = "src/core/a.py") -> dict:
        self.submit(task_id)
        (claim,) = self.claim()
        root = Path(self._tmp.name)
        manager = WorktreeManager(root / "repos", root / "worktrees")
        spec = claim["task_spec"]
        wt, branch = manager.prepare_worktree(
            project_id=PID, remote_url=str(self.sched.config.bare_repos_dir / f"{PID}.git"),
            task_id=task_id, attempt_no=claim["attempt_no"], agent_id=WORKER, base_commit=spec["base_commit"],
        )
        (wt / path).parent.mkdir(parents=True, exist_ok=True)
        (wt / path).write_text("x = 1\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(wt_path=wt, branch=branch, task_id=task_id, agent_id=WORKER, title="x")
        report = make_report(claim, idempotency_key=f"{task_id}-{claim['attempt_no']}")
        report["git"].update(
            head_commit=head, pushed=pushed,
            changed_files=[{"path": path, "change_type": "A", "additions": 1, "deletions": 0}],
            diff_stats={"files_changed": 1, "total_additions": 1, "total_deletions": 0},
        )
        self.sched.submit_report(report)
        return report

    def review_spec(self, head: str, *, task_id: str = "review", target: str = REVIEWER, reviewed: str = "impl"):
        spec = sample_task(project_id=PID, run_id=self.run_id, task_id=task_id, title="Review", target_agent=target,
                           sandbox_mode="read-only")
        spec["task_type"] = "REVIEW"
        spec["review_of"] = {"task_id": reviewed, "head_commit": head[:12]}
        return spec

    def run_review(self, head: str, findings: list[dict] | None = None, task_id: str = "review") -> dict:
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[self.review_spec(head, task_id=task_id)])
        (claim,) = self.sched.claim_tasks(node_id="node-2", executor_ids=[REVIEWER])
        report = make_report(claim, idempotency_key=f"{task_id}-report")
        report["review_findings"] = findings or []
        self.sched.submit_report(report)
        return claim

    def accept(self, task_id: str = "impl", **kw) -> dict:
        return self.sched.accept_and_merge_task(project_id=PID, task_id=task_id, **kw)

    def test_hit_waits_for_review_of_the_current_head_then_merges(self) -> None:
        report = self.implement()
        head = report["git"]["head_commit"]
        blocked = self.accept(brain_id=None, actor_id="operator")
        self.assertEqual(blocked["status"], "NEEDS_CROSS_REVIEW")
        self.assertIn(head[:12], blocked["reasons"][0])
        self.assertEqual(self.task("impl")["status"], "IN_REVIEW")

        claim = self.run_review(head)
        # The reviewer starts from the reviewed commit and must leave it untouched.
        self.assertEqual(claim["task_spec"]["base_commit"], head)
        self.assertTrue(claim["task_spec"]["verification"]["require_clean_git_diff"])
        self.assertTrue(self.accept("review")["merged"])
        self.assertTrue(self.accept()["merged"])
        bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        self.assertEqual(subprocess.check_output(
            ["git", "-C", str(bare), "show", "agent/integration:src/core/a.py"], text=True), "x = 1\n")

    def test_a_brain_accepts_its_own_agents_work_after_another_one_reviewed_it(self) -> None:
        self.sched.set_cross_review(PID, [])
        self.sched.create_brain("planner", "Planner", [PID])
        self.sched.set_run_owner(self.run_id, "planner")
        head = self.implement()["git"]["head_commit"]
        turn = {"_brain_agent_id": lambda _: WORKER, "_turn_could_read_in_tx": lambda *_: True}
        with patch.multiple(self.sched, **turn):
            def asked() -> list[str]:
                return [i["kind"] for i in self.sched.get_operator_inbox(PID)["items"]]

            self.assertEqual(asked(), ["review"], "nobody else can accept it, so the operator is told at once")
            with self.assertRaises(PolicyViolationError):  # the default: the operator accepts it
                self.accept(brain_id="planner", actor_id="planner")
            self.sched.update_brain_config("planner", self_approve_after_review=True)
            self.assertEqual(asked(), ["review"], "no other agent is there to review it")
            for left, items in ((0, ["review"]), (40, []), (None, [])):
                windows = [{"name": "5h", "remaining_percent": left}]
                online = {REVIEWER: [("linux", {"account": {"windows": windows}})]}
                with patch.multiple(self.sched, _dispatch_targets=lambda *_: [WORKER, REVIEWER],
                                    _online_executors_in_tx=lambda *_, online=online: online):
                    self.assertEqual(asked(), items, left)
            blocked = self.accept(brain_id="planner", actor_id="planner")
            self.assertEqual((blocked["merged"], blocked["status"]), (False, "NEEDS_CROSS_REVIEW"))
            self.run_review(head)
            self.assertTrue(self.accept("review", brain_id="planner", actor_id="planner")["merged"])
            self.assertTrue(self.accept(brain_id="planner", actor_id="planner")["merged"])

    def test_the_operator_is_told_when_a_task_that_may_write_changed_nothing(self) -> None:
        self.implement("impl")
        self.submit("empty")
        (claim,) = self.claim()
        report = make_report(claim, idempotency_key="empty")
        report["git"].update(
            changed_files=[], diff_stats={"files_changed": 0, "total_additions": 0, "total_deletions": 0},
        )
        self.sched.submit_report(report)
        items = {i["task_id"]: i.get("no_changes", False) for i in self.sched.get_operator_inbox(PID)["items"]}
        self.assertEqual(items, {"impl": False, "empty": True})

    def test_blocking_findings_or_a_newer_head_do_not_count(self) -> None:
        head = self.implement()["git"]["head_commit"]
        self.run_review(head, findings=[{"severity": "HIGH", "file": "src/core/a.py", "message": "bug"}])
        self.accept("review")
        self.assertEqual(self.accept()["status"], "NEEDS_CROSS_REVIEW")

        self.sched.reject_and_requeue_task(project_id=PID, task_id="impl", review_feedback="fix it")
        report = self.implement_retry()
        new_head = report["git"]["head_commit"]
        self.assertNotEqual(new_head, head)
        self.run_review(new_head, task_id="review-2")
        self.accept("review-2")
        self.assertTrue(self.accept()["merged"])

    def implement_retry(self) -> dict:
        (claim,) = self.claim()
        root = Path(self._tmp.name)
        manager = WorktreeManager(root / "repos", root / "worktrees")
        wt, branch = manager.prepare_worktree(
            project_id=PID, remote_url=str(self.sched.config.bare_repos_dir / f"{PID}.git"), task_id="impl",
            attempt_no=claim["attempt_no"], agent_id=WORKER, base_commit=claim["task_spec"]["base_commit"],
        )
        (wt / "src/core").mkdir(parents=True, exist_ok=True)
        (wt / "src/core/a.py").write_text("x = 2\n", encoding="utf-8")
        head, pushed = manager.commit_and_push(wt_path=wt, branch=branch, task_id="impl", agent_id=WORKER, title="y")
        report = make_report(claim, idempotency_key=f"impl-{claim['attempt_no']}")
        report["git"].update(
            head_commit=head, pushed=pushed,
            changed_files=[{"path": "src/core/a.py", "change_type": "A", "additions": 1, "deletions": 0}],
        )
        self.sched.submit_report(report)
        return report

    def test_review_spec_is_validated(self) -> None:
        head = self.implement()["git"]["head_commit"]
        submit = lambda spec: self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[spec])  # noqa: E731
        with self.assertRaisesRegex(PolicyViolationError, "another executor"):
            submit(self.review_spec(head, target=WORKER))
        with self.assertRaisesRegex(PolicyViolationError, "not the current head"):
            submit(self.review_spec("deadbeefcafe"))
        with self.assertRaisesRegex(PolicyViolationError, "not in project"):
            submit(self.review_spec(head, reviewed="missing"))
        writable = self.review_spec(head)
        writable["sandbox_mode"] = "workspace-write"
        with self.assertRaisesRegex(PolicyViolationError, "read-only"):
            submit(writable)

    def test_only_the_operator_can_skip_and_the_skip_is_recorded(self) -> None:
        self.implement()
        brain_skip = self.accept(skip_cross_review=True, auto_merge=True)
        self.assertEqual(brain_skip["status"], "NEEDS_CROSS_REVIEW")
        self.assertTrue(self.accept(skip_cross_review=True)["merged"])
        events = [e["event_type"] for e in self.sched.list_task_events("impl")]
        self.assertIn("task.cross_review_skipped", events)

    def test_changes_outside_the_rules_merge_without_review(self) -> None:
        self.implement(path="docs/readme.md")
        self.assertTrue(self.accept()["merged"])

    def test_review_never_replaces_harness_verification(self) -> None:
        """Invariant 2: an accepted REVIEW cannot make a task with a failing required check acceptable."""
        self.submit("impl")
        (claim,) = self.claim()
        failing = make_report(claim, idempotency_key="impl-fail", status="FAILED_VERIFICATION",
                              verification_results=[{**passing_result(), "passed": False, "exit_code": 1}])
        failing["git"]["changed_files"] = [{"path": "src/core/a.py", "change_type": "A", "additions": 1, "deletions": 0}]
        self.sched.submit_report(failing)
        with self.assertRaises(Exception):
            self.accept()


def test_mcp_normalization_keeps_review_of() -> None:
    from ma_brain.mcp_server import normalize_task_spec

    spec = normalize_task_spec(
        {"task_id": "rv", "title": "Review impl", "task_type": "REVIEW", "target_agent": REVIEWER,
         "objective": "review it", "review_of": {"task_id": "impl", "head_commit": "abcdef012345"}},
        project_id=PID, run_id="run-1",
    )
    assert spec["review_of"] == {"task_id": "impl", "head_commit": "abcdef012345"}
    assert spec["sandbox_mode"] == "read-only"
