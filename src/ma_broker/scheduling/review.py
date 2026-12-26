"""Reports and the review gate: submit, read, accept-and-merge, reject, artifacts."""

from __future__ import annotations

import hashlib
import logging
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.messages import tr
from ma_core.schemas import validate_payload
from ma_git.integration_merger import accept_and_merge_branch

from ma_broker.scheduling.balance import NO_BALANCE
from ma_broker.scheduling.cross_review import matched_review_paths, passing_review_in_tx
from ma_broker.scheduling.branch_cleanup import read_only_spec
from ma_broker.scheduling.explore import is_explore, with_carried_changes
from ma_broker.scheduling.verification_counts import parse_pytest_counts, skip_jump_warnings
from ma_broker.scheduling.brain_turns import UNREAD_REVIEW_REASON
from ma_broker.scheduling.recovery import AMENDMENT_HEADING, TOPOLOGY_HEADING, retry_start
from ma_broker.scheduling.task_permission import needed_permission
from ma_broker.scheduling.task_scope import files_outside_sources
from ma_broker.scheduling.common import (
    PolicyViolationError,
    StateConflictError,
    _budgeted_attempt_no,
    _report_digest,
    _report_gate_failures,
    scope_outside_summary,
)


logger = logging.getLogger(__name__)


# Why a Brain's accept in a suggest-level run goes to the operator instead (docs/12 §5.1).
SUGGEST_REVIEW_REASON = "The run is at the suggest level: the operator reviews and merges its work"

# States a reviewer can act on: accept, or reject back to the queue.
REVIEWABLE_STATUSES = ("IN_REVIEW", "NEEDS_DECISION", "MERGE_CONFLICT")
# Report statuses an accepted attempt may have: the Worker finished, or stopped to ask for a decision.
ACCEPTABLE_REPORT_STATUSES = ("SUCCESS", "BLOCKED_NEEDS_DECISION")
# The staged merge persists actor_id until verification finishes. This ID cannot be a Brain ID.
AUTO_MERGE_ACTOR_ID = "broker:integration-merger"

class ReviewMixin:
    def submit_report(self, report: dict[str, Any]) -> dict[str, Any]:
        validate_payload("task-report.schema.json", report)
        idem_key = report["idempotency_key"]
        task_id = report["task_id"]
        lease_id = report["lease_id"]
        now_iso = utc_now_iso()
        events: list[dict[str, Any]] = []
        project_id = report["project_id"]

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            dup = conn.execute(
                "SELECT response_json FROM idempotency_keys WHERE idempotency_key = ?", (idem_key,)
            ).fetchone()
            if dup:
                return self.storage.loads(dup["response_json"])

            lease = conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
            if not lease or lease["task_id"] != task_id or lease["status"] != "ACTIVE":
                raise StateConflictError(
                    f"Cannot accept report for expired/invalid lease '{lease_id}'"
                )
            if lease["attempt_no"] != report["attempt_no"]:
                raise StateConflictError(f"Report attempt #{report['attempt_no']} does not match lease '{lease_id}'")

            task = conn.execute(
                "SELECT t.*, p.config_json, r.consecutive_failures AS run_failures, r.auto_merge_low_risk "
                "FROM tasks t JOIN projects p ON p.project_id = t.project_id "
                "JOIN runs r ON r.run_id = t.run_id WHERE t.task_id = ?",
                (task_id,),
            ).fetchone()
            if not task:
                raise ValueError(f"Task '{task_id}' not found")
            if task["current_lease_id"] != lease_id or task["attempt_no"] != lease["attempt_no"]:
                raise StateConflictError(f"Cannot accept report for superseded lease '{lease_id}'")

            proj_cfg = self.storage.loads(task["config_json"])
            guardrails = proj_cfg["guardrails"]

            # Close lease & record report
            closed_lease = conn.execute(
                "UPDATE leases SET status = 'COMPLETED', stage = 'SUBMITTED' WHERE lease_id = ? AND status = 'ACTIVE'",
                (lease_id,),
            )
            if closed_lease.rowcount == 0:
                raise StateConflictError(f"Cannot accept report for expired/invalid lease '{lease_id}'")
            conn.execute(
                "UPDATE attempts SET status = ?, report_json = ?, finished_at = ? WHERE lease_id = ?",
                (report["status"], self.storage.dumps(report), now_iso, lease_id),
            )

            spec = self.storage.loads(task["spec_json"])
            gate_failures = _report_gate_failures(spec, report)
            succeeded = report["status"] == "SUCCESS" and not gate_failures
            needs_decision = report["status"] == "BLOCKED_NEEDS_DECISION"
            # Nothing to decide and no delay: the pause, then the empty balance, holds the task until the top-up.
            out_of_money = NO_BALANCE in (report.get("environment_failure") or {}).get("detail", "")
            ran = self.storage.loads(conn.execute(
                "SELECT permission_json FROM attempts WHERE lease_id = ?", (lease_id,),
            ).fetchone()["permission_json"], None)

            goes_on = succeeded and self._goes_on_with_notes_in_tx(conn, task_id, task["run_id"])
            submitted: dict[str, Any] = {}

            self._record_executor_result_in_tx(conn, task, lease, report, now_iso, events)
            if succeeded or needs_decision:
                status = "NEEDS_DECISION" if needs_decision else "IN_REVIEW"
                conn.execute(
                    "UPDATE tasks SET status = ?, current_lease_id = NULL, updated_at = ? WHERE task_id = ?",
                    (status, now_iso, task_id),
                )
                outside_count = scope_outside_summary(spec, report)[0] if succeeded else 0
                if succeeded:
                    conn.execute("UPDATE runs SET consecutive_failures = 0 WHERE run_id = ?", (task["run_id"],))
                    conn.execute("UPDATE projects SET consecutive_failures = 0 WHERE project_id = ?", (project_id,))
                events.append(
                    self._emit_event(
                        conn=conn,
                        event_type="task.needs_decision" if needs_decision else "task.submitted",
                        severity="WARN" if needs_decision else "INFO",
                        project_id=project_id,
                        run_id=task["run_id"],
                        task_id=task_id,
                        attempt_no=report["attempt_no"],
                        actor_kind="local_worker",
                        actor_id=report["agent_id"],
                        summary=(
                            f"Task '{task_id}' is blocked and awaiting a decision"
                            if needs_decision
                            else f"Task '{task_id}' passed its checks; {outside_count} changed file(s) are outside "
                            "its declared scope; awaiting review"
                            if outside_count
                            else f"Task '{task_id}' submitted with all gates green; awaiting review"
                        ),
                        payload={
                            "branch": report["git"]["branch"],
                            "head_commit": report["git"]["head_commit"],
                            "digest": self._review_digest_in_tx(
                                conn, project_id, task_id, report, gate_failures, spec if succeeded else None,
                                needed_permission(spec, report, ran) if needs_decision else None,
                            ),
                            **({"explore": True} if is_explore(spec) else {}),
                            **({"goes_on": True} if goes_on else {}),
                        },
                    )
                )
                submitted = events[-1]
                resp = {"accepted_report": True, "task_status": status, "attempt_no": report["attempt_no"]}
                # Publish the report and its operator review requirement together.
                if succeeded and task["auto_merge_low_risk"] and not goes_on:
                    from ma_brain.handoff_policy import scope_escalation_reason, scope_outside_files

                    if outside := scope_outside_files(spec, report):
                        reasons = [scope_escalation_reason(outside)]
                        self._escalate_merge_in_tx(
                            conn, task, report["attempt_no"], reasons,
                            actor_kind="broker", actor_id="integration-merger", events=events,
                        )
                        resp.update(needs_operator=True, reasons=reasons)
                if gate_failures:
                    resp["gate_failures"] = gate_failures
            elif report["status"] == "FAILED_ENVIRONMENT" and report.get("environment_failure") and not out_of_money:
                self._hold_deterministic_environment_failure_in_tx(conn, task, report, now_iso, events)
                resp = {"accepted_report": True, "task_status": "NEEDS_DECISION", "attempt_no": report["attempt_no"]}
            elif report["status"] == "FAILED_ENVIRONMENT" and (
                repeated := self._repeated_worker_exception_in_tx(conn, task, report)
            ):
                # B79: the same Worker exception twice in a row will fail again; ask the Brain instead.
                self._hold_repeated_worker_exception_in_tx(conn, task, report, repeated, now_iso, events)
                resp = {"accepted_report": True, "task_status": "NEEDS_DECISION", "attempt_no": report["attempt_no"]}
            elif report["status"] == "FAILED_ENVIRONMENT":
                next_attempt = self._retry_environment_in_tx(
                    conn, task, guardrails, now_iso, time.time(), events,
                    reason=report["summary"].strip()[:300] or "Worker reported an environment failure.",
                    actor_kind="local_worker", actor_id=report["agent_id"],
                    retry_not_before=report.get("retry_not_before"), wait=not out_of_money,
                )
                resp = {"accepted_report": True, "task_status": "QUEUED", "next_attempt_no": next_attempt}
            else:
                new_status, next_attempt = self._record_failure_in_tx(
                    conn, task, guardrails, now_iso, events,
                    failure_status=report["status"], actor_kind="local_worker", actor_id=report["agent_id"],
                    gate_failures=gate_failures, digest=_report_digest(report, gate_failures),
                    # B133: a task that changes no code has nothing to fix; its failed checks are its result.
                    may_retry=not (report["status"] == "FAILED_VERIFICATION" and read_only_spec(spec)),
                )
                resp = {"accepted_report": True, "task_status": new_status, "next_attempt_no": next_attempt}
                if gate_failures:
                    resp["gate_failures"] = gate_failures

            conn.execute(
                "INSERT INTO idempotency_keys (idempotency_key, endpoint, response_json, created_at) VALUES (?, 'report', ?, ?)",
                (idem_key, self.storage.dumps(resp), now_iso),
            )

        self._broadcast_events(events, project_id)
        if goes_on:
            self._go_on_with_notes(project_id, task_id, submitted)
        elif resp.get("task_status") == "QUEUED" and report["status"] != "FAILED_ENVIRONMENT":
            self._notify_workers_of_queued([task_id])
        elif (
            resp.get("task_status") == "IN_REVIEW" and task["auto_merge_low_risk"] and not resp.get("needs_operator")
            and not is_explore(spec)  # F69: an exploration is compared and accepted by a reviewer, never automatically
        ):
            # Optional deterministic auto-merge when the Run has auto_merge_low_risk enabled
            run_row = self.get_run(task["run_id"])
            if run_row and run_row.get("auto_merge_low_risk"):
                try:
                    from ma_brain.handoff_policy import evaluate_low_risk_auto_merge

                    read_only_ok = spec.get("sandbox_mode") == "read-only" and spec.get("task_type") in (
                        "RESEARCH",
                        "VERIFY",
                        "REVIEW",
                    )
                    with self.storage.transaction() as conn:
                        merging = with_carried_changes(conn, project_id, spec, report)  # F69
                    decision = evaluate_low_risk_auto_merge(
                        run=run_row, task_spec=spec, report=merging, folders=self._source_folders(project_id),
                    )
                    if decision.eligible or read_only_ok:
                        merge_res = self.accept_and_merge_task(
                            project_id=project_id,
                            task_id=task_id,
                            attempt_no=report["attempt_no"],
                            review_summary=f"Auto-merged ({decision.reason if decision.eligible else 'read-only task'})",
                            auto_merge=True,
                        )
                        if merge_res.get("merged") or read_only_ok:
                            resp["task_status"] = "ACCEPTED"
                            resp["auto_merged"] = True
                except PolicyViolationError:
                    # The task stays in review for the operator or another Brain.
                    pass
                except Exception:
                    # The report is already committed and remains available for manual review.
                    logger.debug("Auto-merge failed for task %s", task_id, exc_info=True)
        return resp

    def get_task_report(self, *, project_id: str, task_id: str, attempt_no: int | None = None) -> dict[str, Any]:
        row = self._get_task_report_row(project_id, task_id, attempt_no)
        report = self.storage.loads(row["report_json"])
        warnings = self.verification_skip_warnings(project_id, task_id, report, before=row.get("finished_at"))
        if warnings:
            report = {**report, "warnings": warnings}
        task = self.storage.query_one(
            "SELECT status, attempt_no, merge_commit, plan_role, json_extract(spec_json, '$.explore') AS explore,"
            " json_extract(spec_json, '$.objective.summary') AS objective "
            "FROM tasks WHERE task_id = ? AND project_id = ?",
            (task_id, project_id),
        )
        if task:
            # A planner wrote the requests of its own tasks. What the operator handed to an agent directly, and what
            # was added to a task later, it can read only here.
            text, _, added = (task["objective"] or "").partition(AMENDMENT_HEADING)
            asked = [text.split(TOPOLOGY_HEADING)[0]] if text and task["plan_role"] == "none" else []
            if added:
                asked.append(f"{AMENDMENT_HEADING}{added}".strip())
            if asked:
                report = {**report, "request": "\n\n".join(asked)}
        if task and task["explore"]:
            report = {**report, "explore": True}  # F69: accepting it records an exploration; nothing merges
        if task and task["merge_commit"] and task["status"] == "ACCEPTED" and row.get("attempt_no") == task["attempt_no"]:
            report = {**report, "merge_commit": task["merge_commit"]}  # B107 ③: readable after the branch is gone
        return report

    def _review_digest_in_tx(
        self, conn, project_id: str, task_id: str, report: dict[str, Any], gate_failures: list[str],
        spec: dict[str, Any] | None = None, needs_permission: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        digest = _report_digest(report, gate_failures)
        if needs_permission:
            digest["needs_permission"] = needs_permission
        if warnings := self.verification_skip_warnings(project_id, task_id, report, conn=conn):
            digest["warnings"] = warnings
        if spec is not None and (outside := scope_outside_summary(spec, report))[0]:
            # B162: names, capped, so a reviewer sees them before accepting. Paths only (invariant 4).
            digest["scope_outside_count"], digest["scope_outside_files"] = outside
        return digest

    def verification_skip_warnings(
        self, project_id: str, task_id: str, report: dict[str, Any], *, before: str | None = None, conn=None,
    ) -> list[str]:
        """B87 ⑥: checks whose skipped-test count jumped against the last accepted task with the same check.

        Advisory only: a Harness missing a tool still passes while groups of tests skip themselves. Compared with
        tasks accepted before `before` (the attempt's finish time), so an old report is judged against its own past.
        """
        if not any(parse_pytest_counts(v.get("output_tail")) for v in report.get("verification_results") or []):
            return []
        sql = """
            SELECT t.task_id, a.report_json FROM tasks t
            JOIN attempts a ON a.task_id = t.task_id AND a.project_id = t.project_id AND a.attempt_no = t.attempt_no
            WHERE t.project_id = ? AND t.status = 'ACCEPTED' AND t.task_id != ? AND a.report_json IS NOT NULL
              AND (? IS NULL OR t.updated_at <= ?)
            ORDER BY t.updated_at DESC, a.started_at DESC LIMIT 30
        """
        params = (project_id, task_id, before, before)
        rows = conn.execute(sql, params).fetchall() if conn is not None else self.storage.query_all(sql, params)
        previous = ((row["task_id"], self.storage.loads(row["report_json"], {}) or {}) for row in rows)
        return skip_jump_warnings(report, previous)

    def _get_task_report_row(self, project_id: str, task_id: str, attempt_no: int | None) -> dict[str, Any]:
        if attempt_no is not None:
            row = self.storage.query_one(
                "SELECT report_json, agent_id, finished_at, attempt_no FROM attempts WHERE project_id = ? AND task_id = ? AND attempt_no = ? ORDER BY started_at DESC LIMIT 1",
                (project_id, task_id, attempt_no),
            )
        else:
            row = self.storage.query_one(
                "SELECT report_json, agent_id, finished_at, attempt_no FROM attempts WHERE project_id = ? AND task_id = ? AND report_json IS NOT NULL ORDER BY attempt_no DESC LIMIT 1",
                (project_id, task_id),
            )
        if not row or not row.get("report_json"):
            raise ValueError(f"No submitted report found for task '{task_id}'")
        return row

    def accept_and_merge_task(
        self,
        *,
        project_id: str,
        task_id: str,
        attempt_no: int | None = None,
        review_summary: str = "",
        merge_strategy: str | None = None,
        actor_id: str = "operator",
        brain_id: str | None = None,
        auto_merge: bool = False,
        skip_cross_review: bool = False,
        scope_override_reason: str | None = None,
    ) -> dict[str, Any]:
        if scope_override_reason is not None and not isinstance(scope_override_reason, str):
            raise ValueError("scope_override_reason must be a string")
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            # Reserve the write before checking eligibility and keep it through the Git merge.
            # A cancel or drop must observe either the state before acceptance or its committed result.
            conn.execute("BEGIN IMMEDIATE")
            self._require_brain_run_owner(conn, project_id, brain_id, task_id=task_id)
            response = self._accept_and_merge_in_tx(
                conn,
                project_id=project_id,
                task_id=task_id,
                attempt_no=attempt_no,
                review_summary=review_summary,
                merge_strategy=merge_strategy,
                actor_id=brain_id or actor_id,
                brain_id=brain_id,
                auto_merge=auto_merge,
                skip_cross_review=skip_cross_review,
                scope_override_reason=(scope_override_reason or "").strip(),
                events=events,
            )
        if events:
            self._broadcast_events(events, project_id)
        self._notify_workers_of_queued(response.get("unlocked_task_ids", []))
        self._flush_merge_signals()
        return response

    def _require_changes_inside_sources(
        self, project: dict[str, Any], task_id: str, branch: str, folders: list[str],
    ) -> None:
        """A file outside every source folder can be delivered nowhere. Read from the branch that would be merged, not
        from the report (invariant 2), and nobody can wave it through."""
        integration = project["config"]["git"].get("integration_branch", "agent/integration")
        ends = [f"refs/heads/{name.removeprefix('refs/heads/')}" for name in (integration, branch)]
        changed = subprocess.run(
            ["git", "--git-dir", str(self.config.bare_repos_dir / f"{project['project_id']}.git"), "diff", "--name-only",
             "-z", "--no-renames", "--no-ext-diff", "--ignore-submodules=none", "...".join(ends), "--"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, stdin=subprocess.DEVNULL,
        )
        if changed.returncode:
            raise StateConflictError(tr("review.sources_unreadable", task_id=task_id, branch=branch))
        if outside := files_outside_sources(filter(None, changed.stdout.split("\0")), folders):
            files = ", ".join(path[:200] for path in outside[:5])
            raise StateConflictError(tr(
                "review.outside_sources", task_id=task_id, count=len(outside), folders=", ".join(folders),
                files=files + (", …" if len(outside) > 5 else ""),
            ))

    def _accept_and_merge_in_tx(
        self,
        conn,
        *,
        project_id: str,
        task_id: str,
        attempt_no: int | None,
        review_summary: str,
        merge_strategy: str | None,
        actor_id: str,
        brain_id: str | None,
        auto_merge: bool,
        scope_override_reason: str,
        events: list[dict[str, Any]],
        skip_cross_review: bool = False,
    ) -> dict[str, Any]:
        from ma_brain.handoff_policy import merge_escalation_reasons, scope_escalation_reason, scope_outside_files

        proj = self.get_project(project_id)
        if not proj:
            raise ValueError(f"Project '{project_id}' not found")
        task = self.storage.query_one("SELECT * FROM tasks WHERE task_id = ? AND project_id = ?", (task_id, project_id))
        if not task:
            raise ValueError(f"Task '{task_id}' not found")
        if task["status"] == "ACCEPTED":
            if attempt_no is not None or brain_id is not None:
                event = conn.execute(
                    "SELECT event_json FROM events WHERE project_id = ? AND task_id = ? "
                    "AND event_type = 'task.accepted' ORDER BY seq DESC LIMIT 1",
                    (project_id, task_id),
                ).fetchone()
                acceptance = self.storage.loads(event["event_json"]) if event else {}
                accepted_attempt = acceptance.get("attempt_no", task["attempt_no"])
                if attempt_no is not None and attempt_no != accepted_attempt:
                    raise StateConflictError(f"Task '{task_id}' was already accepted from attempt #{accepted_attempt}")
                accepted_payload = acceptance.get("payload", {})
                if brain_id is not None and not auto_merge and accepted_payload.get("auto_merged_unreviewed"):
                    events.append(self._emit_event(
                        conn=conn, event_type="task.accepted", severity="INFO", project_id=project_id,
                        run_id=task["run_id"], task_id=task_id, attempt_no=accepted_attempt,
                        actor_kind="claude_brain", actor_id=brain_id,
                        summary=f"Brain reviewed auto-merged task '{task_id}'",
                        payload={
                            "review_summary": review_summary,
                            "integration_commit": accepted_payload.get("integration_commit"),
                            "auto_merged_unreviewed": False,
                        },
                    ))
            if is_explore(self.storage.loads(task["spec_json"])):
                return {
                    "merged": False, "exploration": True, "status": "ACCEPTED", "integration_commit": None,
                    "conflict_files": [], "unlocked_task_ids": [], "already_accepted": True,
                }
            return {
                "merged": True,
                "integration_commit": proj["integration_commit"],
                "conflict_files": [],
                "unlocked_task_ids": [],
                "already_accepted": True,
            }
        if task["status"] == "MERGE_VERIFYING":  # B22: replay of an accept whose merge is still being verified
            pending = self._merge_check_response(conn, task_id)
            if pending and (attempt_no is None or attempt_no == pending["attempt_no"]):
                return pending
        if task["status"] not in REVIEWABLE_STATUSES:
            raise StateConflictError(
                f"Task '{task_id}' is {task['status']}; acceptance requires IN_REVIEW, NEEDS_DECISION, or MERGE_CONFLICT"
            )
        if attempt_no is None:
            attempt_no = task["attempt_no"]

        spec = self.storage.loads(task["spec_json"])
        try:
            attempt = self._get_task_report_row(project_id, task_id, attempt_no)
        except ValueError as exc:
            raise StateConflictError(f"Task '{task_id}' attempt #{attempt_no} has no submitted report") from exc

        report = self.storage.loads(attempt["report_json"])
        attempt_no = report["attempt_no"]
        if report["status"] == "FAILED_ENVIRONMENT":
            raise StateConflictError(f"Task '{task_id}' attempt #{attempt_no} was interrupted by an environment failure")
        if report["status"] not in ACCEPTABLE_REPORT_STATUSES:
            # Invariant 2: a pushed branch is not a deliverable. Timed-out and failed attempts push unfinished work
            # for the next attempt to continue from (B57); only the attempt's status says whether it is done.
            raise StateConflictError(
                f"Task '{task_id}' attempt #{attempt_no} ended {report['status']}; only a SUCCESS or "
                "BLOCKED_NEEDS_DECISION attempt can be accepted"
            )
        read_only_task = spec["sandbox_mode"] == "read-only" or spec["task_type"] in ("REVIEW", "VERIFY", "RESEARCH")
        gate_failures = _report_gate_failures(spec, report)
        if not read_only_task and not (report["git"]["pushed"] and report["git"]["branch"]):
            gate_failures.append("branch was not pushed")
        if gate_failures:
            raise StateConflictError(f"Task '{task_id}' attempt #{attempt_no} cannot be accepted: {'; '.join(gate_failures)}")

        folders = self._source_folders(project_id)
        if folders and not read_only_task:
            self._require_changes_inside_sources(proj, task_id, report["git"]["branch"], folders)

        if not read_only_task and not is_explore(spec):
            self.require_nothing_undone(project_id, report["git"]["branch"])

        outside = scope_outside_files(spec, report)
        actor_kind = "claude_brain" if brain_id is not None else "human"
        if outside and (auto_merge or (brain_id is not None and not scope_override_reason)):
            reasons = [scope_escalation_reason(outside)]
            self._escalate_merge_in_tx(
                conn, task, attempt_no, reasons, events=events,
                actor_kind="broker" if auto_merge else actor_kind,
                actor_id="integration-merger" if auto_merge else actor_id,
            )
            return {"merged": False, "status": "NEEDS_DECISION", "reasons": reasons}

        run = self.get_run(task["run_id"])
        reviewing_brain = run["owner_brain_id"] if auto_merge else brain_id
        if reviewing_brain is not None and attempt["agent_id"] == self._brain_agent_id(reviewing_brain):
            own = self.get_brain_config(reviewing_brain)
            reviewed = own["self_approve_after_review"] and passing_review_in_tx(conn, project_id, task_id, report)
            if own["self_approve_after_review"] and not own["allow_self_approve"] and not reviewed:
                head = report["git"]["head_commit"]
                return {
                    "merged": False,
                    "status": "NEEDS_CROSS_REVIEW",
                    "reasons": [
                        f"Your own Agent did task '{task_id}', so another executor must review it first. Dispatch a "
                        f"read-only REVIEW task to another executor with review_of {{task_id: '{task_id}', "
                        f"head_commit: '{head[:12]}'}}, accept it when it passes, then accept this task again."
                    ],
                }
            if not own["allow_self_approve"] and not reviewed:
                raise PolicyViolationError(
                    f"Brain '{reviewing_brain}' cannot accept task '{task_id}' executed by its own Agent "
                    "with self-approval disabled. An operator or another Brain must accept it."
                )

        explore = is_explore(spec)
        # F69: an exploration merges nothing, so it needs no cross review; a task continuing one merges the
        # exploration's changes too, so they count in the checks below.
        merging = with_carried_changes(conn, project_id, spec, report)
        review_hits = [] if read_only_task or explore else matched_review_paths(proj["config"], merging)
        if review_hits and not passing_review_in_tx(conn, project_id, task_id, report):
            # F31: only the operator may skip, and only on purpose; Brains and auto-merge wait for the review.
            if not skip_cross_review or brain_id is not None or auto_merge:
                head = report["git"]["head_commit"]
                return {
                    "merged": False,
                    "status": "NEEDS_CROSS_REVIEW",
                    "reasons": [
                        f"Changed files {', '.join(review_hits[:5])} hit the project's cross-review paths. Dispatch a "
                        f"read-only REVIEW task to another executor with review_of {{task_id: '{task_id}', "
                        f"head_commit: '{head[:12]}'}}, accept it when it passes, then accept this task again."
                    ],
                }
            events.append(self._emit_event(
                conn=conn, event_type="task.cross_review_skipped", severity="WARN", project_id=project_id,
                run_id=task["run_id"], task_id=task_id, attempt_no=attempt_no,
                actor_kind="human", actor_id=actor_id,
                summary=f"Operator accepted '{task_id}' without cross review",
                payload={"files": review_hits[:20]},
            ))

        if brain_id is not None and not read_only_task and not explore and run["autonomy"] != "suggest" \
                and not self._turn_could_read_in_tx(conn, brain_id, task_id, report["git"]["head_commit"]):
            # B149: at every level that lets a Brain merge. At the suggest level the operator reviews anyway.
            reasons = [UNREAD_REVIEW_REASON]
            self._escalate_merge_in_tx(
                conn, task, attempt_no, reasons, actor_kind=actor_kind, actor_id=actor_id, events=events,
            )
            return {"merged": False, "status": "NEEDS_OPERATOR", "reasons": reasons}

        if brain_id is not None and not read_only_task and run["autonomy"] != "full":
            reasons = merge_escalation_reasons(
                merging, escalate_lines=proj["config"]["guardrails"].get("escalate_lines", 400),
                folders=folders,
            )
            if run["autonomy"] == "suggest":  # docs/12 §5.1: at this level the operator reviews and merges
                reasons = [SUGGEST_REVIEW_REASON, *reasons]
            if reasons:
                self._escalate_merge_in_tx(
                    conn, task, attempt_no, reasons, actor_kind=actor_kind, actor_id=actor_id, events=events,
                )
                return {"merged": False, "status": "NEEDS_OPERATOR", "reasons": reasons}

        if outside:
            events.append(self._emit_event(
                conn=conn, event_type="task.escalated", severity="WARN", project_id=project_id,
                run_id=task["run_id"], task_id=task_id, attempt_no=attempt_no,
                actor_kind=actor_kind, actor_id=actor_id,
                summary=f"Scope override approved for task '{task_id}'",
                payload={"kind": "scope_override", "reason": scope_override_reason or "operator", "files": outside},
            ))

        if explore:
            # F69: accepted as an exploration. Nothing merges and nothing is staged: the integration branch and the
            # project's integration commit stay as they are, and the pushed branch is kept for comparison.
            unlocked_ids = self._finalize_acceptance_in_tx(
                conn, project_id=project_id, task=task, attempt_no=attempt_no, merged_commit=None,
                review_summary=review_summary, actor_id=actor_id, events=events,
                payload_extra={
                    "exploration": True, "branch": report["git"]["branch"],
                    "head_commit": report["git"]["head_commit"],
                },
            )
            return {
                "merged": False, "exploration": True, "status": "ACCEPTED", "integration_commit": None,
                "branch": report["git"]["branch"], "head_commit": report["git"]["head_commit"],
                "conflict_files": [], "unlocked_task_ids": unlocked_ids,
            }

        git_cfg = proj["config"]["git"]
        integration_branch = git_cfg.get("integration_branch", "agent/integration")
        protected = git_cfg.get("protected_branches", ["main", "master"])
        strategy = merge_strategy or git_cfg.get("default_merge_strategy", "merge-no-ff")
        if self.is_sync_conflict_task(spec):
            # B136: the task brings a sync's baseline commit in; a squash would leave that commit out.
            strategy = merge_strategy = "merge-no-ff"

        merged_commit = proj["integration_commit"]
        if auto_merge and brain_id is None and not read_only_task:
            actor_id = AUTO_MERGE_ACTOR_ID

        post_merge = proj["config"].get("post_merge_verification") or {}
        if not read_only_task and (
            post_merge.get("commands")
            or (post_merge.get("include_task_commands") and spec["verification"]["commands"])
        ):
            # B22: merge into a staging branch and verify the result on a Worker before integration moves.
            return self._stage_merge_in_tx(
                conn, project=proj, task=task, spec=spec, report=report, review_summary=review_summary,
                merge_strategy=merge_strategy, actor_id=actor_id, events=events,
            )

        if not read_only_task:
            task_branch = report["git"]["branch"]
            bare_repo = self.config.bare_repos_dir / f"{project_id}.git"
            outcome = accept_and_merge_branch(
                remote_clones_dir=self.config.remote_clones_dir,
                bare_repo_path=bare_repo,
                project_id=project_id,
                task_branch=task_branch,
                task_id=task_id,
                agent_id=report["agent_id"],
                title=task["title"],
                integration_branch=integration_branch,
                protected_branches=protected,
                merge_strategy=strategy,
            )
            if not outcome.merged:
                conn.execute(
                    "UPDATE tasks SET status = 'MERGE_CONFLICT', updated_at = ? WHERE task_id = ?",
                    (utc_now_iso(), task_id),
                )
                events.append(
                    self._emit_event(
                        conn=conn,
                        event_type="task.merge_conflict",
                        severity="WARN",
                        project_id=project_id,
                        run_id=task["run_id"],
                        task_id=task_id,
                        attempt_no=attempt_no,
                        actor_kind="broker",
                        actor_id="integration-merger",
                        summary=f"Merge conflict for '{task_id}': {', '.join(outcome.conflict_files)}",
                        payload={"conflict_files": outcome.conflict_files, "error": outcome.error_message},
                    )
                )
                return {
                    "merged": False,
                    "integration_commit": None,
                    "conflict_files": outcome.conflict_files,
                    "error": outcome.error_message,
                }
            merged_commit = outcome.integration_commit
            # A merge with nothing to add makes no commit: the head is then the one it was built on.
            own_merge = bool(merged_commit) and merged_commit != outcome.base_commit
        else:
            own_merge = False

        unlocked_ids = self._finalize_acceptance_in_tx(
            conn, project_id=project_id, task=task, attempt_no=attempt_no, merged_commit=merged_commit,
            review_summary=review_summary, actor_id=actor_id, events=events, own_merge=own_merge,
        )
        return {
            "merged": True,
            "integration_commit": merged_commit,
            "conflict_files": [],
            "unlocked_task_ids": unlocked_ids,
        }

    def _escalate_merge_in_tx(
        self, conn, task, attempt_no: int, reasons: list[str], *,
        actor_kind: str, actor_id: str, events: list[dict[str, Any]],
    ) -> None:
        reasons_json = self.storage.dumps(reasons)
        if task["needs_operator"] and reasons_json == task["escalation_reasons_json"]:
            return
        conn.execute(
            "UPDATE tasks SET needs_operator = 1, escalation_reasons_json = ?, updated_at = ? WHERE task_id = ?",
            (reasons_json, utc_now_iso(), task["task_id"]),
        )
        events.append(self._emit_event(
            conn=conn, event_type="task.escalated", severity="WARN", project_id=task["project_id"],
            run_id=task["run_id"], task_id=task["task_id"], attempt_no=attempt_no,
            actor_kind=actor_kind, actor_id=actor_id,
            summary=f"Task '{task['task_id']}' needs operator acceptance",
            payload={"reasons": reasons},
        ))

    def _finalize_acceptance_in_tx(
        self, conn, *, project_id: str, task, attempt_no: int, merged_commit: str | None, review_summary: str,
        actor_id: str, events: list[dict[str, Any]], payload_extra: dict[str, Any] | None = None,
        own_merge: bool = False,
    ) -> list[str]:
        """Mark the task ACCEPTED at `merged_commit`, unlock its dependents and settle the run.

        `own_merge` means `merged_commit` is the commit this task's merge made (not just the integration head a
        read-only task was accepted at); it stays readable after the task branch is cleaned up (B107 ③).
        """
        task_id = task["task_id"]
        now = utc_now_iso()
        auto_merged = actor_id == AUTO_MERGE_ACTOR_ID
        summary = f"Task '{task_id}' accepted" + (f" & merged ({merged_commit[:8]})" if merged_commit else "")
        if (payload_extra or {}).get("exploration"):
            summary = f"Task '{task_id}' accepted as an exploration (not merged)"
        if auto_merged:
            summary = f"Task '{task_id}' auto-merged; Brain review pending"
        conn.execute(
            "UPDATE tasks SET status = 'ACCEPTED', updated_at = ?, needs_operator = 0, "
            "escalation_reasons_json = '[]', merge_commit = ? WHERE task_id = ?",
            (now, merged_commit if own_merge else None, task_id),
        )
        if merged_commit:
            conn.execute(
                "UPDATE projects SET integration_commit = ?, updated_at = ? WHERE project_id = ?",
                (merged_commit, now, project_id),
            )
        events.append(
            self._emit_event(
                conn=conn,
                event_type="task.accepted",
                severity="INFO",
                project_id=project_id,
                run_id=task["run_id"],
                task_id=task_id,
                attempt_no=attempt_no,
                actor_kind="broker" if auto_merged else "claude_brain",
                actor_id=actor_id,
                summary=summary,
                payload={
                    "review_summary": review_summary,
                    "integration_commit": merged_commit,
                    **(payload_extra or {}),
                    **({"auto_merged_unreviewed": True} if auto_merged else {}),
                },
            )
        )
        if own_merge:
            self._settle_undo_helper_in_tx(conn, task_id, merged_commit, events)
        unlocked_ids = self._unlock_downstream_in_tx(conn, project_id, now)
        self._complete_run_if_settled_in_tx(
            conn,
            project_id=project_id,
            run_id=task["run_id"],
            now=now,
            events=events,
            summary=f"Run '{task['run_id']}' completed",
            payload={"integration_commit": merged_commit},
        )
        return unlocked_ids


    def _unlock_downstream_in_tx(self, conn, project_id: str, now_iso: str) -> list[str]:
        """Queue the tasks whose dependencies are all accepted now. A dependency may belong to another run of the project."""
        unlocked = [row["task_id"] for row in conn.execute(
            """
            SELECT t.task_id FROM tasks t WHERE t.project_id = ? AND t.status = 'BLOCKED_DEPS' AND NOT EXISTS (
                SELECT 1 FROM task_deps d LEFT JOIN tasks p ON p.task_id = d.depends_on_task_id AND p.project_id = t.project_id
                WHERE d.task_id = t.task_id AND p.status IS NOT 'ACCEPTED'
            ) ORDER BY t.rowid
            """, (project_id,),
        ).fetchall()]
        conn.executemany("UPDATE tasks SET status = 'QUEUED', updated_at = ? WHERE task_id = ?", [(now_iso, task_id) for task_id in unlocked])
        return unlocked

    def reject_and_requeue_task(
        self,
        *,
        project_id: str,
        task_id: str,
        review_feedback: str,
        next_target_agent: str | None = None,
        fresh: bool = False,
        brain_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(fresh, bool):
            raise ValueError("fresh must be a boolean")
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_brain_run_owner(conn, project_id, brain_id, task_id=task_id)
            task = self.storage.query_one("SELECT * FROM tasks WHERE task_id = ? AND project_id = ?", (task_id, project_id))
            if not task:
                raise ValueError(f"Task '{task_id}' not found")
            if task["status"] not in REVIEWABLE_STATUSES:
                # A task still leased, already merged or closed has nothing to reject (F12).
                raise StateConflictError(
                    f"Task '{task_id}' is {task['status']}; rejection requires {', '.join(REVIEWABLE_STATUSES)}"
                )

            attempt_no = int(task["attempt_no"])
            spec = self.storage.loads(task["spec_json"])
            target_agent = (next_target_agent or task["target_agent"]).strip()
            self._require_brain_dispatch(project_id, target_agent, brain_id)
            self._require_run_agent_in_tx(conn, task["run_id"], target_agent, brain_id)
            conflict = task["status"] == "MERGE_CONFLICT"
            retry_context = None
            spec["target_agent"] = target_agent
            spec.pop("reasoning_effort", None)  # F72: rework runs with the card's own effort
            restart_attempt = None
            conflict_credit = 0
            if conflict:
                result = self._merge_conflict_payload_in_tx(conn, task_id)
                if not fresh and result.get("kind") != "post_merge_verification" and task["conflict_retries"] < 2:
                    conflict_credit = 1
                retry = self._merge_conflict_retry_context_in_tx(
                    conn, task, feedback=review_feedback, fresh=fresh, result=result,
                )
                self._apply_retry_context(spec, retry, (retry.get("previous_attempt") or {}).get("node_id", ""))
                if "merge_base_update" in retry:
                    retry_context = self.storage.dumps(retry)
                else:
                    spec["context_pack"].pop("followup_prompt", None)
                if fresh:
                    restart_attempt = attempt_no + 1  # B163: given up, like any other fresh reject
                start = retry_start(spec, retry, None, on_integration=True)
            elif fresh:
                self._apply_resume_context(spec, {}, target_agent=target_agent, message=review_feedback)
                # B163: the rejected attempt is given up; no later attempt goes back to its branch.
                restart_attempt = attempt_no + 1
                start = retry_start(spec, None, task["base_commit"])
            else:
                # Continue the rejected attempt instead of redoing it: its branch and, on the same worker, its session.
                att = self.storage.query_one(
                    "SELECT report_json FROM attempts WHERE task_id = ? AND attempt_no = ? AND report_json IS NOT NULL",
                    (task_id, attempt_no),
                )
                prev_report = self.storage.loads(att["report_json"], {}) if att else {}
                self._apply_resume_context(spec, prev_report, target_agent=target_agent, message=review_feedback)
                prev_git = prev_report.get("git") or {}
                start = retry_start(spec, {
                    "previous_attempt": {"branch": prev_git.get("branch")},
                    "previous_head": prev_git.get("head_commit"),
                    "previous_files": (prev_git.get("diff_stats") or {}).get("files_changed"),
                }, task["base_commit"])

            events: list[dict[str, Any]] = []
            now = utc_now_iso()
            if _budgeted_attempt_no(conn, task_id, attempt_no) >= int(task["max_retries"]) + conflict_credit:
                new_status = "FAILED_EXHAUSTED"
                next_attempt = attempt_no
            else:
                new_status = "QUEUED"
                next_attempt = attempt_no + 1
                self._check_recovery_verification_in_tx(conn, spec)

            # Apply only to the state reviewed above: a concurrent accept, cancel or drop wins (F12).
            updated = conn.execute(
                """
                UPDATE tasks
                SET status = ?, attempt_no = ?, target_agent = ?, dispatcher = ?, spec_json = ?, updated_at = ?,
                    permission_granted = CASE WHEN target_agent = ? THEN permission_granted END,
                    base_commit = CASE WHEN ? THEN NULL ELSE base_commit END, retry_context_json = ?,
                    restart_attempt = COALESCE(?, restart_attempt),
                    conflict_retries = conflict_retries + ?, max_retries = max_retries + ?
                WHERE task_id = ? AND status = ? AND attempt_no = ?
                """,
                (
                    new_status, next_attempt, spec["target_agent"], brain_id or "operator", self.storage.dumps(spec), now,
                    spec["target_agent"], conflict, retry_context, restart_attempt if new_status == "QUEUED" else None,
                    conflict_credit, conflict_credit,
                    task_id, task["status"], attempt_no,
                ),
            )
            if not updated.rowcount:
                raise StateConflictError(f"Task '{task_id}' changed while it was being rejected; review it again")
            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="task.rejected",
                    severity="WARN",
                    project_id=project_id,
                    run_id=task["run_id"],
                    task_id=task_id,
                    attempt_no=attempt_no,
                    actor_kind="claude_brain",
                    actor_id=brain_id or "operator",
                    summary=f"Task '{task_id}' rejected -> {new_status} ({spec['target_agent']})",
                    payload={"feedback": review_feedback[:500], **({"start": start} if new_status == "QUEUED" else {})},
                )
            )
        self._broadcast_events(events, project_id)
        if new_status == "QUEUED":
            self._notify_workers_of_queued([task_id])
        return {
            "new_attempt_no": next_attempt, "status": new_status, "target_agent": spec["target_agent"],
            **({"start": start} if new_status == "QUEUED" else {}),
        }

    def store_artifact(
        self,
        *,
        project_id: str,
        task_id: str,
        attempt_no: int,
        kind: str,
        filename: str,
        content: bytes,
    ) -> dict[str, Any]:
        safe_name = Path(filename).name
        art_id = f"art-{uuid.uuid4().hex[:12]}"
        dest_dir = self.config.artifacts_dir / project_id / task_id / f"a{attempt_no}"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / safe_name
        dest_path.write_bytes(content)
        sha256 = hashlib.sha256(content).hexdigest()
        now = utc_now_iso()

        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO artifacts (artifact_id, project_id, task_id, attempt_no, kind, filename, storage_path, size_bytes, sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (art_id, project_id, task_id, attempt_no, kind, safe_name, str(dest_path), len(content), sha256, now),
            )
        return {
            "artifact_id": art_id,
            "kind": kind,
            "filename": safe_name,
            "size_bytes": len(content),
            "sha256": sha256,
        }
