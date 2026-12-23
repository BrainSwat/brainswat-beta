"""F57 ②: a semi-autonomous run whose plan grows a lot asks the operator before the new tasks start.

The original plan is what the Brain dispatched in the managed turn of its first dispatch (`runs.plan_turn`), or in
that one submission when it was in no managed turn. Tasks it adds later are counted, and the submission that brings
them over the limit waits for the operator as a whole (`AWAITING_APPROVAL`). Tasks already dispatched go on.

`tasks.plan_role` is written at submission; an approval turns the additions that no longer wait into plan. Additions
at the suggest level are recorded the same way, so what nobody approved does not raise the limit when the run is
switched to semi. Every number is read from the tasks as they stand, so the inbox, the conversation, the phone and the
Brain agree.
"""

from __future__ import annotations

import time
from sqlite3 import Connection
from typing import Any

PLANNED = "planned"
ADDED = "added"
UNCOUNTED = "none"  # dispatched by the operator

# The operator is asked when the additions are more than this many and more than half of the original plan.
MAX_ADDED_WITHOUT_ASKING = 3

# Rejected, or withdrawn by the Brain, before anyone approved it. A task that was dispatched and then cancelled still
# counts: otherwise cancelling one would make room for the next.
_NEVER_APPROVED = "(dag_approval_required = 1 AND status IN ('DROPPED', 'CANCELLED'))"


def _counts(conn: Connection, run_id: str) -> dict[str, int]:
    return dict(conn.execute(
        f"""
        SELECT COUNT(CASE WHEN plan_role = '{PLANNED}' THEN 1 END) AS planned,
               COUNT(CASE WHEN plan_role = '{ADDED}' AND status != 'AWAITING_APPROVAL' THEN 1 END) AS added,
               COUNT(CASE WHEN plan_role = '{ADDED}' AND status = 'AWAITING_APPROVAL' THEN 1 END) AS waiting
        FROM tasks WHERE run_id = ? AND NOT {_NEVER_APPROVED}
        """,
        (run_id,),
    ).fetchone())


def place_submission_in_tx(
    conn: Connection, *, run_id: str, autonomy: str, brain_id: str | None, new_tasks: int,
) -> tuple[str, bool]:
    """The `plan_role` of a submission's new tasks, and whether they must wait because the plan grew too much."""
    if brain_id is None:
        return UNCOUNTED, False
    counts = _counts(conn, run_id)
    brain = conn.execute(  # an expired lease that was not reclaimed yet is no running turn
        "SELECT lease_holder FROM brains WHERE brain_id = ? AND COALESCE(lease_expires_at, 0) > ?",
        (brain_id, time.time()),
    ).fetchone()
    turn = brain["lease_holder"] if brain else None
    if not counts["planned"]:  # the first dispatch, or the first after the whole plan was rejected
        conn.execute("UPDATE runs SET plan_turn = ? WHERE run_id = ?", (turn, run_id))
        return PLANNED, False
    if autonomy == "full":  # the operator left the decision to the Brain
        return PLANNED, False
    plan_turn = conn.execute("SELECT plan_turn FROM runs WHERE run_id = ?", (run_id,)).fetchone()["plan_turn"]
    if turn is not None and turn == plan_turn:
        return PLANNED, False
    if autonomy == "suggest":  # every task waits there anyway; the approval is what makes it plan
        return ADDED, False
    added = counts["added"] + counts["waiting"] + new_tasks
    return ADDED, added > MAX_ADDED_WITHOUT_ASKING and 2 * added > counts["planned"]


def absorb_additions_in_tx(conn: Connection, run_id: str) -> None:
    """After an approval, what is approved or already dispatched is the plan, and the count starts again."""
    conn.execute(
        f"UPDATE tasks SET plan_role = '{PLANNED}' WHERE run_id = ? AND plan_role = '{ADDED}'"
        " AND dag_approval_required = 0",
        (run_id,),
    )


def plan_growth(conn: Connection, run_id: str) -> dict[str, int] | None:
    """`planned`, `added` (dispatched) and `waiting` while additions wait for the operator, else None.

    None at the suggest level too: there every task waits, however little the plan grew."""
    if conn.execute("SELECT autonomy FROM runs WHERE run_id = ?", (run_id,)).fetchone()["autonomy"] == "suggest":
        return None
    counts = _counts(conn, run_id)
    return counts if counts["waiting"] else None


def submission_awaiting_approval(conn: Connection, run_id: str, task_ids: list[str]) -> dict[str, Any] | None:
    """For the Brain: which of its submitted tasks wait because the plan grew, and what to do meanwhile."""
    counts = plan_growth(conn, run_id)
    if counts is None:
        return None
    marks = ", ".join("?" for _ in task_ids)
    waiting = [row["task_id"] for row in conn.execute(
        f"SELECT task_id FROM tasks WHERE run_id = ? AND plan_role = '{ADDED}' AND status = 'AWAITING_APPROVAL'"
        f" AND task_id IN ({marks}) ORDER BY rowid",
        (run_id, *task_ids),
    )]
    if not waiting:
        return None
    return {"task_ids": waiting, "reason": (
        f"The plan of this run grew (tasks in the original plan: {counts['planned']}, added since: {counts['added']}, "
        f"waiting now: {counts['waiting']}). The waiting tasks start only when the operator approves them. Do not submit "
        "them again and do not split them into smaller submissions; go on with work that does not depend on them."
    )}
