"""F31 cross review: tasks whose changes hit the project's review paths need a passing REVIEW by another executor.

A REVIEW task names what it reviews with `review_of: {task_id, head_commit}`. It runs read-only on that commit,
and counts only while the reviewed task still points at the same head (a fix round needs a new review). A review
can only hold a merge back; it never replaces the Harness verification gate (invariant 2).
"""

from __future__ import annotations

import json
from typing import Any

from ma_core.task_scope import scope_matches

from ma_broker.scheduling.common import PolicyViolationError

BLOCKING_SEVERITIES = ("CRITICAL", "HIGH")
MIN_HEAD_PREFIX = 7


class InvalidReviewReferenceError(PolicyViolationError):
    """Raised when `review_of` names a task or commit that cannot be resolved in the project."""


def _latest_report(conn, project_id: str, task_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT report_json FROM attempts WHERE project_id = ? AND task_id = ? AND report_json IS NOT NULL "
        "ORDER BY attempt_no DESC LIMIT 1",
        (project_id, task_id),
    ).fetchone()
    return json.loads(row["report_json"]) if row else None


def check_review_spec_in_tx(conn, project_id: str, spec: dict[str, Any]) -> str | None:
    """Validate a REVIEW task's `review_of`; return the commit it must start from, or None without `review_of`."""
    review_of = spec.get("review_of")
    if not review_of:
        return None
    if spec["task_type"] != "REVIEW" or spec["sandbox_mode"] != "read-only":
        raise PolicyViolationError(
            f"Task '{spec['task_id']}' sets review_of, so it must be task_type REVIEW with sandbox_mode read-only"
        )
    reviewed_id = review_of["task_id"]
    reviewed = conn.execute(
        "SELECT target_agent FROM tasks WHERE task_id = ? AND project_id = ?", (reviewed_id, project_id),
    ).fetchone()
    if reviewed is None:
        raise InvalidReviewReferenceError(
            f"review_of names task '{reviewed_id}', which is not in project '{project_id}'"
        )
    report = _latest_report(conn, project_id, reviewed_id)
    if report is None:
        raise InvalidReviewReferenceError(f"Task '{reviewed_id}' has no report yet; review it after it is submitted")
    cleaned = conn.execute(
        "SELECT 1 FROM attempts a JOIN leases l ON l.lease_id = a.lease_id WHERE a.project_id = ? AND a.task_id = ? "
        "AND a.report_json IS NOT NULL AND l.branch_deleted_at IS NOT NULL "
        "AND a.attempt_no = (SELECT MAX(attempt_no) FROM attempts WHERE project_id = ? AND task_id = ? "
        "AND report_json IS NOT NULL)",
        (project_id, reviewed_id, project_id, reviewed_id),
    ).fetchone()
    if cleaned:
        # B107 ③: a reviewer starts from the reviewed head, which may no longer be fetchable without the branch.
        raise InvalidReviewReferenceError(
            f"Task '{reviewed_id}' has finished and its branch was cleaned up; review its merge commit instead"
        )
    head = report["git"]["head_commit"]
    wanted = review_of["head_commit"]
    if len(wanted) < MIN_HEAD_PREFIX or not head.startswith(wanted):
        raise InvalidReviewReferenceError(
            f"review_of.head_commit '{wanted}' is not the current head of '{reviewed_id}' ({head[:12]})"
        )
    implementer = report.get("agent_id") or reviewed["target_agent"]
    if spec.get("target_agent") == implementer:
        raise PolicyViolationError(
            f"Cross review of '{reviewed_id}' must go to another executor than its implementer '{implementer}'"
        )
    # The reviewer only reads: any change it leaves behind fails its own gate.
    spec.setdefault("verification", {})["require_clean_git_diff"] = True
    return head


def matched_review_paths(project_cfg: dict[str, Any], report: dict[str, Any]) -> list[str]:
    """Changed files (from the report, not the declared scope) that hit the project's cross-review paths."""
    patterns = (project_cfg.get("cross_review") or {}).get("paths") or []
    if not patterns:
        return []
    hits = []
    for changed in report["git"]["changed_files"]:
        paths = [changed["path"]] + ([changed["previous_path"]] if changed.get("previous_path") else [])
        if any(scope_matches(path, pattern) for path in paths for pattern in patterns):
            hits.append(changed["path"])
    return hits


def passing_review_in_tx(conn, project_id: str, task_id: str, report: dict[str, Any]) -> str | None:
    """The id of an accepted REVIEW of this exact head by another executor without blocking findings."""
    head = report["git"]["head_commit"]
    rows = conn.execute(
        "SELECT task_id, spec_json FROM tasks WHERE project_id = ? AND task_type = 'REVIEW' AND status = 'ACCEPTED' "
        "AND json_extract(spec_json, '$.review_of.task_id') = ?",
        (project_id, task_id),
    ).fetchall()
    for row in rows:
        wanted = json.loads(row["spec_json"])["review_of"]["head_commit"]
        if len(wanted) < MIN_HEAD_PREFIX or not head.startswith(wanted):
            continue
        review = _latest_report(conn, project_id, row["task_id"])
        if not review or review["status"] != "SUCCESS" or review.get("agent_id") == report.get("agent_id"):
            continue
        if any(f.get("severity") in BLOCKING_SEVERITIES for f in review.get("review_findings", [])):
            continue
        return row["task_id"]
    return None
