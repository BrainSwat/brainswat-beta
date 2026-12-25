"""B107 ③: finished task branches are cleaned up from the bare repository, and what they showed stays readable."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from helpers import make_report, passing_result, sample_task
from test_invariants import PID, WORKER, InvariantTestCase

from ma_brain.handoff_policy import compact_report
from ma_broker.scheduling.branch_cleanup import ENDED_TASK_STATUSES
from ma_broker.scheduling.cross_review import InvalidReviewReferenceError
from ma_broker.scheduling.recovery import BRANCH_CLEANED_NOTE
from ma_git.commit_text import commit_message
from ma_git.task_branches import branch_head, task_merge_commits
from ma_git.task_diff import read_task_diff
from ma_git.worktree_manager import WorktreeManager

REVIEWER = "reviewer-agent"
LATER = 8 * 86400  # past the 7 days a failed or cancelled task keeps its branches


def git(repo: Path, *args: str) -> str:
    if args and args[0] == "-c":  # config overrides go before --git-dir's subcommand, not after it
        return subprocess.check_output(["git", *args[:4], "--git-dir", str(repo), *args[4:]], text=True).strip()
    return subprocess.check_output(["git", "--git-dir", str(repo), *args], text=True).strip()


class BranchCleanupTests(InvariantTestCase):
    def setUp(self) -> None:
        super().setUp()
        root = Path(self._tmp.name)
        self.bare = self.sched.config.bare_repos_dir / f"{PID}.git"
        self.manager = WorktreeManager(root / "author-repos", root / "author-wt")

    def push(self, claim: dict, filename: str) -> tuple[dict, str, str]:
        """Commit one new file on the claim's task branch and push it; returns (report, branch, head)."""
        spec = claim["task_spec"]
        wt, branch = self.manager.prepare_worktree(
            project_id=PID, remote_url=str(self.bare), task_id=spec["task_id"], attempt_no=claim["attempt_no"],
            agent_id=WORKER, base_commit=spec["base_commit"],
        )
        self.assertEqual(branch, claim["branch"])
        (wt / filename).write_text(f"{filename}\n", encoding="utf-8")
        head, pushed = self.manager.commit_and_push(
            wt_path=wt, branch=branch, task_id=spec["task_id"], agent_id=WORKER, title=filename,
        )
        report = make_report(claim, idempotency_key=f"{spec['task_id']}-{claim['attempt_no']}")
        report["git"].update(base_commit=spec["base_commit"], head_commit=head, pushed=pushed)
        return report, branch, head

    def implement(self, task_id: str, filename: str | None = None) -> tuple[str, str]:
        self.submit(task_id)
        (claim,) = self.claim()
        report, branch, head = self.push(claim, filename or f"{task_id}.txt")
        report["session_id"] = "old-session"
        self.assertEqual(self.sched.submit_report(report)["task_status"], "IN_REVIEW")
        return branch, head

    def sweep(self, *, after_sec: float = 0) -> dict[str, int]:
        return self.sched.reap_task_branches(now_ts=time.time() + after_sec, force=True)

    def kept(self, *, after_sec: float = 0) -> dict[str, int]:
        return self.sched.preview_task_branch_cleanup(now_ts=time.time() + after_sec).get(PID, {})

    def deleted_at(self, branch: str) -> str | None:
        row = self.storage.query_one("SELECT branch_deleted_at FROM leases WHERE worktree_branch = ?", (branch,))
        return row["branch_deleted_at"]

    def test_ended_statuses_are_the_terminal_ones_other_than_accepted(self) -> None:
        self.assertEqual(set(ENDED_TASK_STATUSES), {"CANCELLED", "DROPPED", "FAILED_EXHAUSTED"})

    def test_a_merge_made_before_0_6_0_is_still_found(self) -> None:
        def commit(message: str) -> str:
            tree = git(self.bare, "rev-parse", "agent/integration^{tree}")
            made = git(self.bare, "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit-tree", tree, "-p", "agent/integration", "-m", message)
            git(self.bare, "update-ref", "refs/heads/agent/integration", made)
            return made

        old = commit("[task:t-old][worker:w] Add it")
        new = commit(commit_message("Add  it\nBrainSwat-Task: t-old", task_id="t-new", agent_id="w"))
        self.assertEqual(task_merge_commits(self.bare, "agent/integration", ["t-old", "t-new", "t-none"]), {"t-old": old, "t-new": new})
        self.assertEqual(git(self.bare, "log", "-1", "--format=%s", new), "Add it BrainSwat-Task: t-old")

    def test_merged_branch_goes_and_what_it_merged_stays_readable(self) -> None:
        for strategy in ("merge-no-ff", "squash"):
            with self.subTest(strategy=strategy):
                task_id = f"t-{strategy}"
                branch, head = self.implement(task_id)
                merged = self.sched.accept_and_merge_task(project_id=PID, task_id=task_id, merge_strategy=strategy)
                merge = self.task(task_id)["merge_commit"]
                self.assertEqual(merge, merged["integration_commit"])
                self.assertEqual(task_merge_commits(self.bare, "agent/integration", [task_id]), {task_id: merge})
                self.assertEqual(git(self.bare, "log", "-1", "--format=%an|%(trailers:key=BrainSwat-Task,valueonly,separator=)", merge), f"BrainSwat|{task_id}")
                report = self.sched.get_task_report(project_id=PID, task_id=task_id)
                self.assertEqual(compact_report(report)["merge_commit"], merge)

                self.assertEqual(self.kept(), {"would_delete": 1})
                self.assertEqual(self.sweep(), {PID: 1})
                self.assertIsNone(branch_head(self.bare, branch))
                self.assertIsNotNone(self.deleted_at(branch))
                self.assertEqual(self.sweep(), {})

                diff = read_task_diff(
                    self.bare, branch=branch, head_commit=head, base_commits=(report["git"]["base_commit"],),
                    integration_branch="agent/integration", merge_commit=merge,
                )
                self.assertEqual(diff["source"], "head_commit")
                self.assertEqual([f["path"] for f in diff["files"]], [f"{task_id}.txt"])

        # A squash merge leaves the task's own commit unreachable: once Git prunes it, the merge commit remains.
        subprocess.run(["git", "--git-dir", str(self.bare), "gc", "-q", "--prune=now"], check=True)
        squash = self.task("t-squash")
        diff = read_task_diff(
            self.bare, branch="gone", head_commit=self.storage.loads(
                self.storage.query_one("SELECT report_json FROM attempts WHERE task_id = 't-squash'")["report_json"]
            )["git"]["head_commit"], base_commits=(None,), integration_branch="agent/integration",
            merge_commit=squash["merge_commit"],
        )
        self.assertEqual(diff["source"], "merge_commit")
        self.assertEqual([f["path"] for f in diff["files"]], ["t-squash.txt"])
        # The Brain's command for a cleaned-up task (compiled into its duties) reads the same change.
        merge = squash["merge_commit"]
        self.assertIn("+t-squash.txt", git(self.bare, "diff", merge + "^1", merge))

    def test_unfinished_tasks_keep_their_branches_past_the_week(self) -> None:
        branch, _ = self.implement("t1")
        for status in ("IN_REVIEW", "NEEDS_DECISION", "MERGE_CONFLICT", "MERGE_VERIFYING", "QUEUED"):
            with self.subTest(status=status):
                with self.storage.transaction() as conn:
                    conn.execute("UPDATE tasks SET status = ?, updated_at = '2026-01-01T00:00:00Z' WHERE task_id = 't1'",
                                 (status,))
                self.assertEqual(self.kept(after_sec=LATER), {"task_open": 1})
                self.assertEqual(self.sweep(after_sec=LATER), {})
        self.assertIsNotNone(branch_head(self.bare, branch))

    def test_a_retry_racing_the_sweep_keeps_the_branch(self) -> None:
        from ma_broker.scheduling import branch_cleanup

        branch, _ = self.implement("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="stop")
        real_head = branch_cleanup.branch_head

        def head_then_retry(bare, name):
            self.sched.retry_failed_task(project_id=PID, task_id="t1", feedback="Again")  # after the rows were read
            return real_head(bare, name)

        with patch.object(branch_cleanup, "branch_head", head_then_retry):
            self.assertEqual(self.sweep(after_sec=LATER), {})
        self.assertIsNotNone(branch_head(self.bare, branch))
        self.assertIsNone(self.deleted_at(branch))
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["context_pack"]["resume_from_branch"], branch)

    def test_a_carried_merge_update_naming_a_cleaned_branch_is_dropped(self) -> None:
        first_branch, first_head = self.implement("t1")
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="Fix it")
        (second,) = self.claim()
        report = make_report(second, idempotency_key="t1-2", verification_results=[{**passing_result(), "passed": False,
                                                                                  "exit_code": 1}])
        report["git"]["pushed"] = False
        self.sched.submit_report(report)
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="stop")
        self.assertEqual(self.sweep(after_sec=LATER), {PID: 1})
        self.assertIsNotNone(self.deleted_at(first_branch))
        carried = {"merge_base_update": {"from_branch": first_branch, "from_commit": first_head}}
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET retry_context_json = ? WHERE task_id = 't1'", (json.dumps(carried),))
        self.sched.retry_failed_task(project_id=PID, task_id="t1", feedback="Again")
        (claim,) = self.claim()
        self.assertNotIn("merge_base_update", claim["task_context"])

    def test_merge_commit_is_recorded_only_for_a_merge_the_task_made(self) -> None:
        verify = sample_task(project_id=PID, run_id=self.run_id, task_id="verify", title="Verify", sandbox_mode="read-only")
        verify["task_type"] = "VERIFY"
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[verify])
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key="verify"))
        self.sched.accept_and_merge_task(project_id=PID, task_id="verify")
        self.assertIsNone(self.task("verify")["merge_commit"])

        # A branch with nothing new merges without a commit of its own.
        self.submit("empty")
        (claim,) = self.claim()
        base = claim["task_spec"]["base_commit"]
        git(self.bare, "update-ref", f"refs/heads/{claim['branch']}", base)
        report = make_report(claim, idempotency_key="empty")
        report["git"].update(base_commit=base, head_commit=base)
        self.sched.submit_report(report)
        self.assertTrue(self.sched.accept_and_merge_task(project_id=PID, task_id="empty")["merged"])
        self.assertIsNone(self.task("empty")["merge_commit"])
        self.assertEqual(self.sweep(), {PID: 1})  # its head is the base, which is on the integration branch

    def test_tasks_merged_before_recording_are_found_by_their_subject(self) -> None:
        branch, _ = self.implement("old", "old.txt")
        self.sched.accept_and_merge_task(project_id=PID, task_id="old", merge_strategy="squash")
        merge = self.task("old")["merge_commit"]
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET merge_commit = NULL WHERE task_id = 'old'")
        # Syncing the integration branch to `main` puts earlier task merges on a side branch.
        before = git(self.bare, "rev-parse", merge + "^1")
        sync = git(
            self.bare, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit-tree",
            "-p", before, "-p", merge, "-m", "Land the batch", git(self.bare, "rev-parse", merge + "^{tree}"),
        )
        self.assertNotIn(merge, git(self.bare, "rev-list", "--first-parent", sync).split())
        git(self.bare, "update-ref", "refs/heads/agent/integration", sync)
        self.assertEqual(task_merge_commits(self.bare, "agent/integration", ["old", "missing"]), {"old": merge})
        self.assertEqual(self.sweep(), {PID: 1})
        self.assertEqual(self.task("old")["merge_commit"], merge)
        self.assertIsNone(branch_head(self.bare, branch))

    def test_a_merge_no_longer_on_the_integration_branch_keeps_its_branch(self) -> None:
        branch, _ = self.implement("t1")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1", merge_strategy="squash")
        merge = self.task("t1")["merge_commit"]
        git(self.bare, "update-ref", "refs/heads/agent/integration", git(self.bare, "rev-parse", merge + "^1"))
        self.assertEqual(self.kept(), {"not_on_integration": 1})
        self.assertEqual(self.sweep(), {})
        self.assertIsNotNone(branch_head(self.bare, branch))
        self.assertIsNone(self.deleted_at(branch))

    def test_an_integration_branch_configured_as_a_full_ref_is_cleaned_the_same(self) -> None:
        branch, _ = self.implement("t1")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1", merge_strategy="squash")
        merge = self.task("t1")["merge_commit"]
        with self.storage.transaction() as conn:
            conn.execute("UPDATE tasks SET merge_commit = NULL WHERE task_id = 't1'")
            row = conn.execute("SELECT config_json FROM projects WHERE project_id = ?", (PID,)).fetchone()
            config = json.loads(row["config_json"])
            config["git"]["integration_branch"] = "refs/heads/agent/integration"
            conn.execute("UPDATE projects SET config_json = ? WHERE project_id = ?", (json.dumps(config), PID))
        self.assertEqual(task_merge_commits(self.bare, "refs/heads/agent/integration", ["t1"]), {"t1": merge})
        self.assertEqual(self.sweep(), {PID: 1})
        self.assertIsNone(branch_head(self.bare, branch))

    def test_earlier_attempts_go_with_the_accepted_task(self) -> None:
        self.submit("t1")
        (first,) = self.claim()
        report, first_branch, _ = self.push(first, "first.txt")
        self.sched.submit_report(report)
        self.sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="Redo it", fresh=True)
        (second,) = self.claim()
        report, second_branch, _ = self.push(second, "second.txt")
        self.sched.submit_report(report)
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1", merge_strategy="squash")
        self.assertEqual(self.sweep(), {PID: 2})
        self.assertIsNone(branch_head(self.bare, first_branch))
        self.assertIsNone(branch_head(self.bare, second_branch))

    def test_open_review_holds_the_branch_and_a_cleaned_task_takes_no_new_review(self) -> None:
        branch, head = self.implement("impl")
        self.sched.accept_and_merge_task(project_id=PID, task_id="impl")
        review = sample_task(project_id=PID, run_id=self.run_id, task_id="review", title="Review",
                             target_agent=REVIEWER, sandbox_mode="read-only")
        review["task_type"] = "REVIEW"
        review["review_of"] = {"task_id": "impl", "head_commit": head[:12]}
        self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[review])
        self.assertEqual(self.kept(), {"review_open": 1})
        self.assertEqual(self.sweep(), {})
        self.assertIsNotNone(branch_head(self.bare, branch))

        self.sched.cancel_task(project_id=PID, task_id="review", reason="not needed")
        self.assertEqual(self.sweep(), {PID: 1})
        again = {**review, "task_id": "review-2"}
        with self.assertRaisesRegex(InvalidReviewReferenceError, "cleaned up"):
            self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, tasks=[again])

    def test_open_merge_check_holds_the_branch(self) -> None:
        branch, _ = self.implement("t1")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        with self.storage.transaction() as conn:
            conn.execute(
                "INSERT INTO merge_checks (check_id, project_id, run_id, task_id, attempt_no, status, task_branch, "
                "created_at) VALUES ('mc-1', ?, ?, 't1', 1, 'PENDING', ?, '2026-12-12T00:00:00Z')",
                (PID, self.run_id, branch),
            )
        self.assertEqual(self.kept(), {"merge_check_open": 1})
        with self.storage.transaction() as conn:
            conn.execute("UPDATE merge_checks SET status = 'PASSED' WHERE check_id = 'mc-1'")
        self.assertEqual(self.sweep(), {PID: 1})

    def test_ended_task_keeps_its_branch_a_week_then_a_retry_starts_from_the_base(self) -> None:
        branch, _ = self.implement("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="stop")
        self.assertEqual(self.sweep(), {})
        self.assertEqual(self.kept(), {"recently_ended": 1})
        self.assertEqual(self.sweep(after_sec=LATER), {PID: 1})
        self.assertIsNone(branch_head(self.bare, branch))

        self.sched.retry_failed_task(project_id=PID, task_id="t1", feedback="Try again")
        (claim,) = self.claim()
        ctx = claim["task_spec"]["context_pack"]
        self.assertNotIn("resume_from_branch", ctx)
        self.assertNotIn("resume_session_id", ctx)
        self.assertTrue(ctx["previous_attempt_feedback"].startswith(BRANCH_CLEANED_NOTE))
        self.assertFalse(claim["task_context"]["reuse_worktree"])

    def test_a_run_paused_by_its_circuit_breaker_keeps_its_branches(self) -> None:
        self.implement("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="stop")
        self.submit("t2")  # keeps the run open so it can be paused
        self.sched.trip_circuit_breaker(project_id=PID, run_id=self.run_id, reason="look at the failures")
        self.assertEqual(self.kept(after_sec=LATER), {"run_paused": 1})
        self.assertEqual(self.sweep(after_sec=LATER), {})
        self.sched.resume_run(project_id=PID, run_id=self.run_id, note="seen")
        self.assertEqual(self.sweep(after_sec=LATER), {PID: 1})

    def test_retrying_within_the_week_resumes_the_pushed_branch(self) -> None:
        branch, _ = self.implement("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="stop")
        self.sched.retry_failed_task(project_id=PID, task_id="t1", feedback="Try again")
        self.assertEqual(self.sweep(after_sec=LATER), {})  # a reopened task is not ended any more
        (claim,) = self.claim()
        self.assertEqual(claim["task_spec"]["context_pack"]["resume_from_branch"], branch)

    def test_continuing_a_cleaned_task_starts_from_the_base_with_the_full_task(self) -> None:
        self.implement("t1")
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="stop")
        self.assertEqual(self.sweep(after_sec=LATER), {PID: 1})
        self.sched.continue_task_session(project_id=PID, task_id="t1", message="Add the docs too")
        (claim,) = self.claim()
        ctx = claim["task_spec"]["context_pack"]
        self.assertNotIn("resume_from_branch", ctx)
        self.assertNotIn("resume_session_id", ctx)
        self.assertTrue(ctx["followup_prompt"].startswith(BRANCH_CLEANED_NOTE))
        self.assertIn("Add the docs too", ctx["followup_prompt"])

    def test_a_branch_never_pushed_is_left_alone(self) -> None:
        self.submit("t1")
        (claim,) = self.claim()
        report = make_report(claim, idempotency_key="t1", verification_results=[{**passing_result(), "passed": False,
                                                                                "exit_code": 1}])
        report["git"]["pushed"] = False
        self.sched.submit_report(report)
        self.sched.cancel_task(project_id=PID, task_id="t1", reason="stop")
        self.assertEqual(self.sweep(after_sec=LATER), {})
        self.assertEqual(self.kept(after_sec=LATER), {"not_in_repo": 1})
        self.assertIsNone(self.deleted_at(claim["branch"]))

    def test_sweeps_are_throttled(self) -> None:
        self.implement("t1")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t1")
        now = time.time()
        self.assertEqual(self.sched.reap_task_branches(now_ts=now - 1), {PID: 1})
        self.implement("t2")
        self.sched.accept_and_merge_task(project_id=PID, task_id="t2")
        self.assertEqual(self.sched.reap_task_branches(now_ts=now), {})
        self.assertEqual(self.sched.reap_task_branches(now_ts=now + 600), {PID: 1})
