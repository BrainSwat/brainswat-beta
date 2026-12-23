"""The operator inbox (F37 step 3, docs/13 §4.3): what needs the operator's hands right now, as one Broker view.

Every item is derived from current state (task and run status, B55 waiting reasons, F38 progress, the Brain
conversation), so it disappears by itself once the operator, the Brain or the system has dealt with it. The view
returns structured fields only; the Studio writes the sentences.

Relation to the Brain's `ACTIONABLE_EVENT_TYPES` (`scheduling/common.py`): both list "something needs a decision",
one for the operator and one for the Brain. `INBOX_KIND_EVENTS` maps each inbox kind to the actionable events that
tell the Brain about the same thing. In a run the Brain owns, the Brain already gets those events and handles them,
so the operator sees such an item only when it is escalated to them (`needs_operator`). Kinds the Brain cannot
settle itself are `BRAIN_RUN_ESCALATED_KINDS` and always reach the operator: they have no Brain event (approval of
the Brain's own plan, the Brain's own messages, quota, offline nodes, a stalled executor or Brain) or, for a paused run, the
Brain is told but restoring the environment or lifting a bound (invariant 7) is the operator's call. A paused executor likewise needs the operator to restore service.
At the suggest level reviews are the operator's (docs/12 §5.1), so a review in such a run always reaches them.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

from ma_broker.scheduling.plan_growth import plan_growth
from ma_broker.scheduling.progress import PROGRESS_STATUSES


INBOX_KIND_EVENTS: dict[str, tuple[str, ...]] = {
    "pr_failed": (),
    "review": ("task.submitted",),
    "needs_decision": ("task.needs_decision",),
    "merge_conflict": ("task.merge_conflict",),
    "failed_exhausted": ("task.failed_exhausted",),
    "run_paused": ("run.paused_circuit_open", "run.paused_environment"),
    "executor_paused": ("executor.paused",),
    "awaiting_approval": (),  # the Brain proposed the tasks; only the operator approves them
    "brain_message": (),  # `brain.reply` goes to the operator; `brain.message` is the other direction
    "agent_quota": (),  # B55 waiting reason, no event
    "node_offline": (),  # B55 waiting reason, no event
    "task_stalled": (),  # F38 heartbeat progress, no event
    "brain_stalled": (),  # B65: the Brain itself stopped waiting for events; only the operator can wake it
    "timer_rule_disabled": (),  # F49: a timer rule stopped at its failure limit; only the operator switches it on
    "timer_rule_blocked": (),  # F49: a timer rule's fire opened no run (sync conflict, no Brain, an error)
    "memory_suggestion": (),  # F76: a Brain thinks a project note holds everywhere; only the operator writes preferences
}

BRAIN_RUN_ESCALATED_KINDS = frozenset(
    {"awaiting_approval", "brain_message", "run_paused", "agent_quota", "node_offline", "task_stalled",
     "brain_stalled", "executor_paused", "pr_failed", "timer_rule_disabled", "timer_rule_blocked",
     "memory_suggestion"}
)

_MAX_ACTIONS = 2
_LIST_CAP = 10
_TEXT_CAP = 300


def operator_sees(kind: str, *, brain_owned: bool, needs_operator: bool = False, autonomy: str | None = None) -> bool:
    """The one rule for which items reach the operator (see the module docstring)."""
    if kind == "review" and autonomy == "suggest":  # docs/12 §5.1: the suggest level leaves reviews to the operator
        return True
    return not brain_owned or needs_operator or kind in BRAIN_RUN_ESCALATED_KINDS


def _q(value: str) -> str:
    return quote(value, safe="")


def _action(
    action_id: str, method: str, path: str, *, body: dict[str, Any] | None = None,
    query: dict[str, Any] | None = None, input_field: str | None = None,
) -> dict[str, Any]:
    """A button: the existing `/api/live/*` route it calls, with the body to send.

    `input_field` names a body field the operator must fill in first (e.g. a reply text).
    """
    out: dict[str, Any] = {"id": action_id, "method": method, "path": path}
    if body is not None:
        out["body"] = body
    if query:
        out["query"] = query
    if input_field:
        out["input"] = input_field
    return out


def _open_task(task_id: str) -> dict[str, Any]:
    return _action("open_task", "GET", f"/api/live/tasks/{_q(task_id)}")


def _open_run(project_id: str) -> dict[str, Any]:
    return _action("open_run", "GET", "/api/live/snapshot", query={"project_id": project_id})


class InboxMixin:
    def get_operator_inbox(self, project_id: str, *, now_ts: float | None = None) -> dict[str, Any]:
        """Inbox items for one project's non-archived runs, oldest first, with their total."""
        if not self.get_project(project_id):
            raise LookupError(f"Project '{project_id}' not found")
        current = time.time() if now_ts is None else now_ts
        runs = {
            row["run_id"]: row
            for row in self.storage.query_all(
                "SELECT run_id, title, status, paused_reason, owner_brain_id, autonomy FROM runs "
                "WHERE project_id = ? AND archived_at IS NULL",
                (project_id,),
            )
        }
        tasks = [
            row for row in self.storage.query_all(
                "SELECT task_id, run_id, title, target_agent, status, attempt_no, not_before, needs_operator, "
                "escalation_reasons_json, updated_at, json_extract(spec_json, '$.explore') AS explore "
                "FROM tasks WHERE project_id = ? AND archived_at IS NULL "
                "ORDER BY created_at, rowid",
                (project_id,),
            )
            if row["run_id"] in runs
        ]
        items: list[dict[str, Any]] = []
        for failure in self._pr_failures(project_id):
            rid = failure["run_id"]
            if rid in runs:
                items.append({
                    "kind": "pr_failed", "run_id": rid, "sort_at": failure["updated_at"],
                    "reason": {"outcome": failure["outcome"], "summary": failure["error"]},
                    "actions": [_action("retry_pr", "POST", f"/api/live/runs/{_q(rid)}/pull-request")],
                })
        items += self._inbox_task_items(project_id, runs, tasks)
        items += self._inbox_run_items(project_id, runs, tasks)
        items += self._inbox_paused_executors()
        items += self._inbox_waiting_items(project_id, runs, tasks, current)
        items += self._inbox_stalled_items(project_id, runs, tasks, current)
        items += self._inbox_brain_messages(project_id, runs)
        items += self._inbox_brain_stalled_items(project_id, runs, current)
        items += self.timer_rule_inbox_items(project_id)
        items += self.memory_inbox_items(project_id)

        visible = []
        for item in items:
            run = runs.get(item["run_id"]) if item["run_id"] else None
            brain_owned = bool(run and run["owner_brain_id"])
            if not operator_sees(item["kind"], brain_owned=brain_owned, needs_operator=item.pop("_escalated", False),
                                 autonomy=run["autonomy"] if run else None):
                continue
            item["run_title"] = run["title"] if run else None
            item["owner_brain_id"] = run["owner_brain_id"] if run else None
            item["actions"] = item["actions"][:_MAX_ACTIONS]
            visible.append(item)
        visible.sort(key=lambda item: (item["sort_at"] or "", item["kind"], item.get("task_id") or ""))
        return {"project_id": project_id, "items": visible, "total": len(visible)}

    # --- per-source builders -------------------------------------------------------------------------------

    def _latest_task_event(self, task_id: str, event_type: str) -> dict[str, Any] | None:
        row = self.storage.query_one(
            "SELECT event_json FROM events WHERE task_id = ? AND event_type = ? ORDER BY seq DESC LIMIT 1",
            (task_id, event_type),
        )
        return self.storage.loads(row["event_json"], {}) if row else None

    def _inbox_task_items(
        self, project_id: str, runs: dict[str, Any], tasks: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for task in tasks:
            status, tid = task["status"], task["task_id"]
            base = {
                "run_id": task["run_id"],
                "task_id": tid,
                "task_title": task["title"],
                "agent_id": task["target_agent"],
                "attempt_no": task["attempt_no"],
                "needs_operator": bool(task["needs_operator"]),
                "escalation_reasons": self.storage.loads(task["escalation_reasons_json"], []) or [],
                "sort_at": task["updated_at"],
                "_escalated": bool(task["needs_operator"]),
                **({"explore": True} if task["explore"] else {}),  # F69: accepting it merges nothing
            }
            pid_body = {"project_id": project_id}
            if status == "IN_REVIEW":
                # B162: files outside the task's scope, named before the operator accepts.
                digest = ((self._latest_task_event(tid, "task.submitted") or {}).get("payload") or {}).get("digest") or {}
                if digest.get("attempt_no") == task["attempt_no"] and digest.get("scope_outside_files"):
                    base["scope_outside"] = {
                        "count": digest.get("scope_outside_count"), "files": list(digest["scope_outside_files"]),
                    }
                out.append({**base, "kind": "review", "actions": [
                    _action("accept", "POST", f"/api/live/tasks/{_q(tid)}/accept", body=pid_body),
                    _action("view_diff", "GET", f"/api/live/tasks/{_q(tid)}/diff", query=pid_body),
                ]})
            elif status == "NEEDS_DECISION":
                event = self._latest_task_event(tid, "task.needs_decision") or {}
                payload = event.get("payload") or {}
                digest = payload.get("digest") or {}
                out.append({**base, "kind": "needs_decision", "reason": {
                    "kind": payload.get("kind") or payload.get("reason") or ("executor_blocked" if digest else None),
                    "summary": str(event.get("summary") or "")[:_TEXT_CAP],
                    "blockers": list(digest.get("blockers") or [])[:5],
                    "executor_summary": str(digest.get("summary") or "")[:_TEXT_CAP],
                }, "actions": [_open_task(tid)]})
            elif status == "MERGE_CONFLICT":
                payload = (self._latest_task_event(tid, "task.merge_conflict") or {}).get("payload") or {}
                out.append({**base, "kind": "merge_conflict", "reason": {
                    "kind": payload.get("kind") or "merge",
                    "conflict_files": list(payload.get("conflict_files") or [])[:_LIST_CAP],
                    "failed_checks": [
                        str(check.get("name")) for check in (payload.get("failed_checks") or [])[:5]
                        if isinstance(check, dict)
                    ],
                }, "actions": [
                    _open_task(tid),
                    _action(
                        "redo", "POST", f"/api/live/tasks/{_q(tid)}/reject",
                        body={**pid_body, "review_feedback": ""}, input_field="review_feedback",
                    ),
                ]})
            elif status == "FAILED_EXHAUSTED":
                event = self._latest_task_event(tid, "task.failed_exhausted") or {}
                out.append({**base, "kind": "failed_exhausted", "reason": {
                    "summary": str(event.get("summary") or "")[:_TEXT_CAP],
                }, "actions": [
                    _action("retry", "POST", f"/api/live/tasks/{_q(tid)}/retry", body=pid_body),
                    _action("drop", "POST", f"/api/live/tasks/{_q(tid)}/drop", body=pid_body),
                ]})
        return out

    def _inbox_run_items(
        self, project_id: str, runs: dict[str, Any], tasks: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        awaiting: dict[str, list[dict[str, Any]]] = {}
        for task in tasks:
            if task["status"] == "AWAITING_APPROVAL":
                awaiting.setdefault(task["run_id"], []).append(task)
        for run_id, pending in awaiting.items():
            with self.storage.transaction() as conn:
                growth = plan_growth(conn, run_id)
            out.append({
                "kind": "awaiting_approval", "run_id": run_id, "task_id": None,
                "task_count": len(pending),
                "task_ids": [t["task_id"] for t in pending[:_LIST_CAP]],
                "task_titles": [t["title"] for t in pending[:_LIST_CAP]],
                "autonomy": runs[run_id]["autonomy"],
                **({"reason": {"kind": "plan_growth", **growth}} if growth else {}),
                "sort_at": max(t["updated_at"] for t in pending),
                "actions": [
                    _action("approve", "POST", f"/api/live/runs/{_q(run_id)}/approve-dag", body={}),
                    _open_run(project_id),
                ],
            })
        for run_id, run in runs.items():
            if run["status"] not in ("PAUSED_CIRCUIT_OPEN", "PAUSED_ENVIRONMENT"):
                continue
            event_type = "run.paused_circuit_open" if run["status"] == "PAUSED_CIRCUIT_OPEN" else "run.paused_environment"
            paused = self.storage.query_one(
                "SELECT occurred_at FROM events WHERE run_id = ? AND event_type = ? ORDER BY seq DESC LIMIT 1",
                (run_id, event_type),
            )
            out.append({
                "kind": "run_paused", "run_id": run_id, "task_id": None,
                "run_status": run["status"],
                "pause_kind": "circuit_open" if run["status"] == "PAUSED_CIRCUIT_OPEN" else "environment",
                "paused_reason": str(run["paused_reason"] or "")[:_TEXT_CAP * 2],
                "sort_at": paused["occurred_at"] if paused else None,
                "actions": [
                    _action("resume", "POST", f"/api/live/runs/{_q(run_id)}/resume", body={"project_id": project_id}),
                    _open_run(project_id),
                ],
            })
        return out

    def _inbox_paused_executors(self) -> list[dict[str, Any]]:
        return [
            {
                "kind": "executor_paused", "run_id": None, "task_id": None,
                "node_id": row["node_id"], "agent_id": row["agent_id"],
                "paused_reason": row["paused_reason"], "sort_at": row["paused_at"],
                "actions": [_action(
                    "resume", "POST", f"/api/live/nodes/{_q(row['node_id'])}/executors/{_q(row['agent_id'])}/resume",
                )],
            }
            for row in self.storage.query_all(
                "SELECT e.node_id, e.agent_id, e.paused_reason, e.paused_at FROM executor_recovery e LEFT JOIN node_admin a ON a.node_id = e.node_id "
                "WHERE e.paused_at IS NOT NULL AND a.retired_at IS NULL ORDER BY e.node_id, e.agent_id"
            )
        ]

    def _inbox_waiting_items(
        self, project_id: str, runs: dict[str, Any], tasks: list[dict[str, Any]], now_ts: float,
    ) -> list[dict[str, Any]]:
        """Quota and offline executors, one item per run and agent, from B55's waiting reasons."""
        queued = [t for t in tasks if t["status"] == "QUEUED"]
        if not queued:
            return []
        with self.storage.transaction() as conn:
            reasons = self._task_waiting_reasons_in_tx(conn, queued, now_ts)
        groups: dict[tuple[str, str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        for task in queued:
            waiting = reasons.get(task["task_id"]) or {}
            kind = {"quota": "agent_quota", "agent_offline": "node_offline"}.get(waiting.get("reason"))
            if kind:
                key = (kind, task["run_id"], waiting.get("agent_id") or task["target_agent"])
                groups.setdefault(key, []).append((task, waiting))
        if not groups:
            return []
        nodes_by_agent = self._nodes_by_agent() if any(k[0] == "node_offline" for k in groups) else {}
        out: list[dict[str, Any]] = []
        for (kind, run_id, agent_id), entries in groups.items():
            first = entries[0][0]
            item: dict[str, Any] = {
                "kind": kind, "run_id": run_id, "task_id": first["task_id"], "task_title": first["title"],
                "agent_id": agent_id,
                "task_count": len(entries),
                "task_ids": [task["task_id"] for task, _ in entries[:_LIST_CAP]],
                "sort_at": min(task["updated_at"] for task, _ in entries),
            }
            if kind == "agent_quota":
                resets = sorted(w["resets_at"] for _, w in entries if w.get("resets_at"))
                item["resets_at"] = resets[0] if resets else None
                item["actions"] = [
                    _action("refresh_account", "POST", f"/api/live/agents/{_q(agent_id)}/refresh-account"),
                    _open_task(first["task_id"]),
                ]
            else:
                item["node_ids"] = nodes_by_agent.get(agent_id, [])
                item["actions"] = [_action("open_nodes", "GET", "/api/live/nodes"), _open_task(first["task_id"])]
            out.append(item)
        return out

    def _nodes_by_agent(self) -> dict[str, list[str]]:
        """Nodes whose last registration lists each agent, online or not, for "which machine is down"."""
        out: dict[str, list[str]] = {}
        for row in self.storage.query_all(
            "SELECT w.node_id, w.registration_json FROM worker_nodes w "
            "LEFT JOIN node_admin a ON a.node_id = w.node_id WHERE a.retired_at IS NULL ORDER BY w.node_id"
        ):
            reg = self.storage.loads(row["registration_json"], {}) or {}
            for ex in reg.get("executors") or []:
                if ex.get("agent_id"):
                    out.setdefault(str(ex["agent_id"]), []).append(row["node_id"])
        return out

    def _inbox_stalled_items(
        self, project_id: str, runs: dict[str, Any], tasks: list[dict[str, Any]], now_ts: float,
    ) -> list[dict[str, Any]]:
        running = {t["task_id"]: t for t in tasks if t["status"] in PROGRESS_STATUSES}
        if not running:
            return []
        out: list[dict[str, Any]] = []
        for task_id, progress in self.active_task_progress(project_id=project_id, now_ts=now_ts).items():
            task = running.get(task_id)
            if task is None or not progress.get("stalled"):
                continue
            out.append({
                "kind": "task_stalled", "run_id": task["run_id"], "task_id": task_id, "task_title": task["title"],
                "agent_id": task["target_agent"], "attempt_no": task["attempt_no"],
                "idle_sec": progress.get("idle_sec"),
                "last_output_at": progress.get("last_output_at") or progress.get("started_at"),
                "last_action": progress.get("last_action"),
                "sort_at": progress.get("last_output_at") or progress.get("started_at") or task["updated_at"],
                "actions": [_open_task(task_id)],
            })
        return out

    def _inbox_brain_messages(self, project_id: str, runs: dict[str, Any]) -> list[dict[str, Any]]:
        """Unread Brain messages, one item per thread: an F54 conversation, or else (Brain, project, run).

        The item is the conversation's latest Brain message that asks for an answer (not `notify_only`), shown
        while it is unread. The operator reads it with the dismiss route, or by messaging the Brain, which marks
        everything the Brain said before as read. Conversations of revoked Brains or archived runs are left out,
        since a reply could not reach them.
        """
        rows = self.storage.query_all(
            """
            SELECT m.message_id, m.brain_id, m.run_id, m.conversation_id, m.text, m.created_at, m.read_at,
                   c.archived_at AS conversation_archived_at
            FROM brain_messages m JOIN brains b ON b.brain_id = m.brain_id AND b.revoked_at IS NULL
            LEFT JOIN conversations c ON c.conversation_id = m.conversation_id
            WHERE m.project_id = ? AND m.rowid = (
                SELECT m2.rowid FROM brain_messages m2
                WHERE m2.brain_id = m.brain_id AND m2.project_id = m.project_id
                  AND m2.conversation_id IS m.conversation_id
                  AND (m.conversation_id IS NOT NULL OR m2.run_id IS m.run_id)
                  AND m2.direction = 'from_brain' AND m2.notify_only = 0
                ORDER BY m2.created_at DESC, m2.rowid DESC LIMIT 1
            )
            """,
            (project_id,),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            if row["read_at"] is not None:
                continue
            conversation_id = row["conversation_id"]
            if conversation_id is not None:
                if row["conversation_archived_at"]:
                    continue
                reply = _action(
                    "reply", "POST", f"/api/live/conversations/{_q(conversation_id)}/messages",
                    body={"text": ""}, input_field="text",
                )
            else:
                if row["run_id"] is not None and row["run_id"] not in runs:
                    continue
                reply = _action(
                    "reply", "POST", f"/api/live/brains/{_q(row['brain_id'])}/messages",
                    body={"project_id": project_id, "run_id": row["run_id"], "text": ""}, input_field="text",
                )
            out.append({
                "kind": "brain_message", "run_id": row["run_id"], "task_id": None,
                "brain_id": row["brain_id"], "message_id": row["message_id"], "dismissible": True,
                **({"conversation_id": conversation_id} if conversation_id else {}),
                "text": row["text"][:_TEXT_CAP],
                "sort_at": row["created_at"],
                "actions": [
                    reply,
                    _action("dismiss", "POST", f"/api/live/inbox/brain-messages/{_q(row['message_id'])}/read"),
                ],
            })
        return out
