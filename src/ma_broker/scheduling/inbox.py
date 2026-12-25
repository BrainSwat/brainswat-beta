"""The operator inbox (F37 step 3, docs/13 §4.3): what needs the operator's hands right now, as one Broker view.

Every item is derived from current state (task and run status, B55 waiting reasons, F38 progress, the Brain
conversation), so it disappears by itself once the operator, the Brain or the system has dealt with it. The view
returns structured fields only; the Studio writes the sentences.

Relation to the Brain's `ACTIONABLE_EVENT_TYPES` (`scheduling/common.py`): both list "something needs a decision",
one for the operator and one for the Brain. `INBOX_KIND_EVENTS` maps each inbox kind to the actionable events that
tell the Brain about the same thing. In a run the Brain owns, the Brain already gets those events and handles them,
so the operator sees such an item only when it is escalated to them (`needs_operator`). Kinds the Brain cannot
settle itself are `BRAIN_RUN_ESCALATED_KINDS` and always reach the operator: they have no Brain event (approval of
the Brain's own plan, the Brain's own messages, quota, offline nodes, a task's permission, a stalled executor or Brain) or,
for a paused run, the Brain is told but restoring the environment or lifting a bound (invariant 7) is the operator's call. A paused executor likewise needs the operator to restore service.
Work the operator dispatched from a conversation reaches them also while its Brain is away (`planner_away`).
At the suggest level reviews are the operator's (docs/12 §5.1), so a review in such a run always reaches them.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

from ma_broker.scheduling.balance import out_of_balance
from ma_broker.scheduling.plan_growth import plan_growth
from ma_broker.scheduling.progress import PROGRESS_STATUSES
from ma_broker.scheduling.quota_routing import remaining_quota_percent
from ma_broker.scheduling.task_permission import ANSWERABLE, can_lower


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
    "permission": (),  # a queued task asks for more than its agent may do; only the operator allows that
    "task_stalled": (),  # F38 heartbeat progress, no event
    "brain_stalled": (),  # B65: the Brain itself stopped waiting for events; only the operator can wake it
    "timer_rule_disabled": (),  # F49: a timer rule stopped at its failure limit; only the operator switches it on
    "timer_rule_blocked": (),  # F49: a timer rule's fire opened no run (sync conflict, no Brain, an error)
    "tailnet_request": (),  # another computer asks to work for this one; only the operator lets it
    "memory_suggestion": (),  # F76: a Brain thinks a project note holds everywhere; only the operator writes preferences
}

BRAIN_RUN_ESCALATED_KINDS = frozenset(
    {"awaiting_approval", "brain_message", "run_paused", "agent_quota", "node_offline", "task_stalled",
     "brain_stalled", "executor_paused", "pr_failed", "timer_rule_disabled", "timer_rule_blocked",
     "memory_suggestion", "permission", "tailnet_request"}
)

# A machine is taken as gone only after this long, so that a restart of its Worker shows the operator nothing.
PLANNER_OFFLINE_SEC = 180.0
# A planner that is not managed and has not been heard from for this long is not at work.
PLANNER_SILENT_SEC = 600.0

_MAX_ACTIONS = 3
_LIST_CAP = 10
_TEXT_CAP = 300


_PLANNER_DECIDES = ("IN_REVIEW", "NEEDS_DECISION", "MERGE_CONFLICT", "FAILED_EXHAUSTED")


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
                "SELECT run_id, title, status, paused_reason, owner_brain_id, autonomy, conversation_id FROM runs "
                "WHERE project_id = ? AND archived_at IS NULL",
                (project_id,),
            )
        }
        tasks = [
            row for row in self.storage.query_all(
                "SELECT task_id, run_id, title, target_agent, status, attempt_no, not_before, needs_operator, "
                "escalation_reasons_json, updated_at, plan_role, json_extract(spec_json, '$.explore') AS explore "
                # Finished work needs nobody, and after months it is nearly all there is.
                "FROM tasks WHERE project_id = ? AND archived_at IS NULL "
                "AND status NOT IN ('ACCEPTED', 'CANCELLED', 'DROPPED') "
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
        items += self._inbox_task_items(project_id, runs, tasks, current)
        items += self._inbox_run_items(project_id, runs, tasks)
        items += self._inbox_paused_executors()
        items += self._inbox_tailnet_requests()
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

    def operator_inbox_totals(self) -> dict[str, int]:
        """How much waits for the operator in each project that is not archived; only those where something does. An
        agent that is paused, or a computer that asks to join, belongs to no project, so it is not counted for each."""
        totals = {}
        for row in self.storage.query_all("SELECT project_id FROM projects WHERE archived_at IS NULL ORDER BY project_id"):
            items = self.get_operator_inbox(row["project_id"])["items"]
            if count := sum(item["kind"] not in ("executor_paused", "tailnet_request") for item in items):
                totals[row["project_id"]] = count
        return totals

    # --- per-source builders -------------------------------------------------------------------------------

    def _latest_task_event(self, task_id: str, event_type: str) -> dict[str, Any] | None:
        row = self.storage.query_one(
            "SELECT event_json FROM events WHERE task_id = ? AND event_type = ? ORDER BY seq DESC LIMIT 1",
            (task_id, event_type),
        )
        return self.storage.loads(row["event_json"], {}) if row else None

    def _inbox_task_items(
        self, project_id: str, runs: dict[str, Any], tasks: list[dict[str, Any]], now_ts: float,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        away: dict[str, str | None] = {}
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
            run = runs[task["run_id"]]
            if status in _PLANNER_DECIDES and run["owner_brain_id"] and run["conversation_id"] and task["plan_role"] == "none":
                # Work the operator dispatched from a conversation does not wait for a planner that is not there.
                if run["owner_brain_id"] not in away:
                    away[run["owner_brain_id"]] = self.planner_away(run["owner_brain_id"], now_ts)
                if away[run["owner_brain_id"]]:
                    base.update(planner_away=away[run["owner_brain_id"]], _escalated=True)
            pid_body = {"project_id": project_id}
            if status == "IN_REVIEW":
                # B162: files outside the task's scope, named before the operator accepts.
                digest = ((self._latest_task_event(tid, "task.submitted") or {}).get("payload") or {}).get("digest") or {}
                if digest.get("attempt_no") == task["attempt_no"] and digest.get("scope_outside_files"):
                    base["scope_outside"] = {
                        "count": digest.get("scope_outside_count"), "files": list(digest["scope_outside_files"]),
                    }
                if self._changed_nothing(tid, task["attempt_no"]):
                    base["no_changes"] = True
                if self._own_work_needs_operator(project_id, runs[task["run_id"]]["owner_brain_id"], task["target_agent"]):
                    base["own_work"] = base["_escalated"] = True
                out.append({**base, "kind": "review", "actions": [
                    _action("accept", "POST", f"/api/live/tasks/{_q(tid)}/accept", body=pid_body),
                    _action("view_diff", "GET", f"/api/live/tasks/{_q(tid)}/diff", query=pid_body),
                ]})
            elif status == "NEEDS_DECISION":
                event = self._latest_task_event(tid, "task.needs_decision") or {}
                payload = event.get("payload") or {}
                digest = payload.get("digest") or {}
                actions = [_open_task(tid)]
                if needs := digest.get("needs_permission"):
                    # The agent stopped because it may do too little: one click gives it that, and it goes on.
                    gaps = self.open_gaps(task["target_agent"], needs["level"])
                    base["needs_permission"] = {**needs, "gaps": gaps}
                    actions.insert(0, _action(
                        "allow_continue", "POST", f"/api/live/tasks/{_q(tid)}/retry",
                        body={**pid_body, "permission_level": needs["level"], **({"accept_gaps": True} if gaps else {})},
                    ))
                out.append({**base, "kind": "needs_decision", "reason": {
                    "kind": payload.get("kind") or payload.get("reason") or ("executor_blocked" if digest else None),
                    "summary": str(event.get("summary") or "")[:_TEXT_CAP],
                    "blockers": list(digest.get("blockers") or [])[:5],
                    "executor_summary": str(digest.get("summary") or "")[:_TEXT_CAP],
                }, "actions": actions})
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

    def planner_away(self, brain_id: str, now_ts: float) -> str | None:
        """Why this Brain reviews nothing now: "offline", "stopped" or "quota"; None while it does or soon will.

        Between two turns, and while a failed turn waits for its next try, it is not away.
        """
        brain = self.storage.query_one(
            "SELECT b.*, w.last_seen_at AS node_seen FROM brains b LEFT JOIN worker_nodes w ON w.node_id = b.managed_node_id"
            " WHERE b.brain_id = ?", (brain_id,),
        )
        if brain is None or brain["revoked_at"]:
            return "stopped"
        if self._brain_interactive_alive(brain, now_ts):
            return None
        if brain["managed"]:
            if brain["driver_state"] in ("CIRCUIT_OPEN", "STOPPED"):
                return "stopped"
            if brain["managed_node_id"] and now_ts - (brain["node_seen"] or 0) > PLANNER_OFFLINE_SEC:
                return "offline"
            waits = (brain["quota_resume_at"] or 0) > now_ts
            if brain["turn_executor"]:
                return "quota" if waits and brain["driver_state"] == "FAILED" else None
            return ("quota" if waits else "stopped") if brain["stalled_since"] is not None else None
        if brain["turn_executor"]:
            return "stopped"  # the operator switched its background work off
        seen = max(brain["last_seen_at"] or 0, brain["last_await_at"] or 0)
        return None if self.brain_awaiting[brain_id] > 0 or now_ts - seen <= PLANNER_SILENT_SEC else "offline"

    def _changed_nothing(self, task_id: str, attempt_no: int) -> bool:
        """A task that may write passed its checks without changing a file: worth a look before it is accepted."""
        row = self.storage.query_one(
            "SELECT a.report_json, t.spec_json FROM attempts a JOIN tasks t ON t.task_id = a.task_id "
            "WHERE a.task_id = ? AND a.attempt_no = ?", (task_id, attempt_no),
        )
        report = self.storage.loads(row["report_json"], None) if row and row["report_json"] else None
        return bool(report) and not report["git"].get("changed_files") \
            and self.storage.loads(row["spec_json"])["sandbox_mode"] != "read-only"

    def _own_work_needs_operator(self, project_id: str, brain_id: str | None, agent_id: str) -> bool:
        """The run's Brain did this task with its own agent and may not accept that, so the operator has to."""
        if brain_id is None or agent_id != self._brain_agent_id(brain_id):
            return False
        config = self.get_brain_config(brain_id)
        if config["allow_self_approve"]:
            return False
        return not (config["self_approve_after_review"] and self._other_agent_can_review(project_id, brain_id, agent_id))

    def _other_agent_can_review(self, project_id: str, brain_id: str, agent_id: str) -> bool:
        """Another agent the Brain may dispatch to is online with quota left, as far as known."""
        with self.storage.transaction() as conn:
            online = self._online_executors_in_tx(conn, time.time())
        for target in self._dispatch_targets(project_id, brain_id):
            for _, executor in online.get(target, []) if target != agent_id else []:
                left = remaining_quota_percent((executor.get("account") or {}).get("windows") or [])
                if (left is None or left > 0) and not out_of_balance(executor.get("account"), time.time()):
                    return True
        return False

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

    def _inbox_tailnet_requests(self) -> list[dict[str, Any]]:
        waiting = self.tailnet_requests  # it goes when the feature is switched off
        return [
            {
                "kind": "tailnet_request", "run_id": None, "task_id": None, "request_id": request["id"],
                "name": request["name"], "code": request["code"], "sort_at": request["asked_at"],
                "actions": [
                    _action(answer, "POST", f"/api/live/tailnet/requests/{_q(request['id'])}/{answer}")
                    for answer in ("approve", "deny")
                ],
            }
            for request in (waiting() if waiting is not None else [])
        ]

    def _inbox_waiting_items(
        self, project_id: str, runs: dict[str, Any], tasks: list[dict[str, Any]], now_ts: float,
    ) -> list[dict[str, Any]]:
        """Quota and offline executors, one item per run and agent, and each task that waits for permission, from
        B55's waiting reasons."""
        queued = [t for t in tasks if t["status"] == "QUEUED"]
        # `quota_policy: "wait"`: the operator already said what to do, so nothing is asked.
        config = (self.get_project(project_id) or {}).get("config") or {}
        quiet = config.get("quota_policy") == "wait"
        if not queued:
            return []
        with self.storage.transaction() as conn:
            reasons = self._task_waiting_reasons_in_tx(conn, queued, now_ts)
        groups: dict[tuple[str, str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        out: list[dict[str, Any]] = []
        for task in queued:
            waiting = reasons.get(task["task_id"]) or {}
            if waiting.get("reason") == "permission":
                out.append(self._inbox_permission_item(project_id, task, waiting))
            kind = {"quota": "agent_quota", "balance": "agent_quota", "agent_offline": "node_offline"}.get(waiting.get("reason"))
            if kind and not (kind == "agent_quota" and quiet and waiting.get("resets_at")):
                key = (kind, task["run_id"], waiting.get("agent_id") or task["target_agent"])
                groups.setdefault(key, []).append((task, waiting))
        if not groups:
            return out
        nodes_by_agent = self._nodes_by_agent() if any(k[0] == "node_offline" for k in groups) else {}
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
                if not resets and any(w["reason"] == "balance" for _, w in entries):
                    item["balance"] = "empty"  # nothing refills it but the operator
                item["actions"] = [
                    _action("refresh_account", "POST", f"/api/live/agents/{_q(agent_id)}/refresh-account"),
                    _open_task(first["task_id"]),
                ]
            else:
                item["node_ids"] = nodes_by_agent.get(agent_id, [])
                item["actions"] = [_action("open_nodes", "GET", "/api/live/nodes"), _open_task(first["task_id"])]
            out.append(item)
        return out

    @staticmethod
    def _inbox_permission_item(project_id: str, task: dict[str, Any], waiting: dict[str, Any]) -> dict[str, Any]:
        path, body = f"/api/live/tasks/{_q(task['task_id'])}", {"project_id": project_id}
        cause = waiting["cause"]
        answers = {"allow": cause in ANSWERABLE, "lower": can_lower(waiting)}
        return {
            "kind": "permission", "run_id": task["run_id"], "task_id": task["task_id"], "task_title": task["title"],
            "agent_id": waiting["agent_id"], "attempt_no": task["attempt_no"], "sort_at": task["updated_at"],
            "reason": {"reason": cause, **{key: waiting[key] for key in ("level", "ceiling", "gaps")}},
            "actions": [
                *(_action(decision, "POST", f"{path}/permission", body={**body, "decision": decision})
                  for decision, offered in answers.items() if offered),
                _action("drop", "POST", f"{path}/drop", body=body),
                *([] if answers["allow"] else [_open_task(task["task_id"])]),
            ],
        }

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
            SELECT m.message_id, m.brain_id, m.run_id, m.conversation_id, m.text, m.created_at,
                   c.archived_at AS conversation_archived_at
            FROM brain_messages m JOIN brains b ON b.brain_id = m.brain_id AND b.revoked_at IS NULL
            LEFT JOIN conversations c ON c.conversation_id = m.conversation_id
            WHERE m.project_id = ? AND m.direction = 'from_brain' AND m.notify_only = 0 AND m.read_at IS NULL
              AND m.rowid = (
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
