"""F44 ①: a task that has not started and waits on an executor that is out of quota may go to an equivalent one.

The rule, run by the Broker's watchdog:

- It looks only at tasks that never ran: QUEUED, no back-off, and no lease or attempt in their history. A task that
  already started stays where it is: its fix rounds resume the first executor's session.
- The task's waiting reason must be `quota` (B18: every online copy of its target executor reports a used-up
  window) and the reset must be at least `QUOTA_REROUTE_MIN_WAIT_SEC` away.
- A substitute is another executor that the project's topology already grants (an Agent of the project with the
  same directory and environment grants, and a delegate target of the Brain that dispatched the task), of the same executor
  type and default model, with at least the target's capabilities, the task's sandbox, the same host OS, valid
  verification commands, able to claim now, and with at least `QUOTA_REROUTE_MIN_REMAINING_PERCENT` left.
  Among several the one with the most remaining quota wins.
- Same account (B76): compare each candidate copy with every exhausted target copy. When both have operator
  labels, equal labels rule out the substitute and different labels allow an older or missing observation time.
  If either label is missing, both observation times must be known and the candidate must have been observed
  no earlier than the target. Unknown remaining quota never qualifies: a label cannot establish the minimum.
- A run with `full` autonomy moves the task (`task.quota_rerouted`), at most once per task. Otherwise the Brain is
  told once per task and executor (`task.quota_stuck`) and moves it with `retry_task`.

B181: a task that did run and hit the limit waits in `not_before` for the reset its executor reported. The provider
may give quota back earlier, so `release_quota_waits` ends that wait when a later reading shows quota left:

- The reading is the one of the executor that failed, on the node where it failed (the same Agent ID elsewhere may be
  another account), observed after the failure. Every window must report more than 0%, also after merging the readings
  of executors with the same account label. Anything unclear leaves the wait as it is.
- An attempt that began with such a release and hit the limit again shows that the readings and the provider disagree:
  the wait that follows is served in full. So a wrong reading costs one extra attempt, not the environment retries.

Executors keep the account their CLI is logged into: this chooses between executors, it never switches accounts.
"""

from __future__ import annotations

import copy
import time
from sqlite3 import Connection, Row
from typing import Any

from ma_core.config import utc_now_iso

from ma_broker.scheduling.common import PolicyViolationError, StateConflictError
from ma_broker.scheduling.dispatch import (
    _WORKER_STALE_AFTER_SEC,
    _node_allows_executor,
    _utc_timestamp,
    account_exhausted_reset_at,
)


# A task takes minutes to tens of minutes, and Workers probe quota every 5 minutes: below half an hour the wait is
# of the same order as the work, and the Brain's choice of executor is worth more than the time gained.
QUOTA_REROUTE_MIN_WAIT_SEC = 30 * 60
# A substitute about to run out would strand the task a second time, after its only move.
QUOTA_REROUTE_MIN_REMAINING_PERCENT = 10.0


def remaining_quota_percent(windows: list[dict[str, Any]]) -> float | None:
    """Remaining quota of an executor: its tightest window governs. None when no window reports a number.

    Grouped windows (B53) belong to model groups of which one, unknown, applies. As in `account_exhausted_reset_at`
    the executor has what its best group has.
    """
    ungrouped: list[float] = []
    groups: dict[str, list[float]] = {}
    for window in windows:
        remaining = window.get("remaining_percent")
        if remaining is None:
            continue
        if window.get("group"):
            groups.setdefault(window["group"], []).append(float(remaining))
        else:
            ungrouped.append(float(remaining))
    tightest = ungrouped + ([max(min(values) for values in groups.values())] if groups else [])
    return min(tightest) if tightest else None


def _observed_ts(executor: dict[str, Any]) -> float | None:
    # `checked_at` is the time of the probe; windows read from a cache or an old session are older than that.
    return _utc_timestamp((executor.get("account") or {}).get("observed_at"))


def _every_window_has_quota(account: dict[str, Any]) -> bool:
    """Stricter than `not account_exhausted(...)`, which also holds without windows or with one model group left."""
    windows = account.get("windows") or []
    return bool(windows) and all((window.get("remaining_percent") or 0) > 0 for window in windows)


def _different_account(candidate: dict[str, Any], target: dict[str, Any]) -> bool:
    if candidate.get("account_label") and target.get("account_label"):
        return candidate["account_label"] != target["account_label"]
    observed, exhausted = _observed_ts(candidate), _observed_ts(target)
    return observed is not None and exhausted is not None and observed >= exhausted


def _covers_grants(rule: dict[str, Any], target_rule: dict[str, Any]) -> bool:
    """Whether an Agent's project grants cover the target's: the stored spec and the task rely on them."""
    return (
        rule.get("directory_permission") == target_rule.get("directory_permission")
        and rule.get("env_permission") == target_rule.get("env_permission")
        and set(target_rule.get("authorized_env_ids") or []) <= set(rule.get("authorized_env_ids") or [])
    )


class QuotaRoutingMixin:
    def route_quota_stuck_tasks(self, *, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Apply the rule in the module docstring once. Returns what it did, one entry per task."""
        current = now_ts if now_ts is not None else time.time()
        results: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT t.*, r.autonomy FROM tasks t
                JOIN runs r ON r.run_id = t.run_id
                JOIN projects p ON p.project_id = t.project_id
                WHERE t.status = 'QUEUED' AND t.current_lease_id IS NULL AND t.not_before IS NULL
                  AND t.dag_approval_required = 0
                  AND r.status = 'ACTIVE' AND p.circuit_state = 'CLOSED' AND p.archived_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.task_id = t.task_id)
                  AND NOT EXISTS (SELECT 1 FROM leases l WHERE l.task_id = t.task_id)
                ORDER BY t.priority DESC, t.created_at ASC, t.rowid ASC
                """
            ).fetchall()
            if not rows:
                return []
            reasons = self._task_waiting_reasons_in_tx(conn, rows, current)
            executors: dict[str, list[tuple[str, dict[str, Any]]]] | None = None
            for row in rows:
                waiting = reasons.get(row["task_id"]) or {}
                reset_ts = _utc_timestamp(waiting.get("resets_at")) if waiting.get("reason") == "quota" else None
                if reset_ts is None or reset_ts - current < QUOTA_REROUTE_MIN_WAIT_SEC:
                    continue
                target = row["target_agent"]
                earlier = [
                    self.storage.loads(evt["event_json"], {}) or {}
                    for evt in conn.execute(
                        "SELECT event_json FROM events WHERE task_id = ? AND event_type IN "
                        "('task.quota_rerouted', 'task.quota_stuck')",
                        (row["task_id"],),
                    )
                ]
                automatic = row["autonomy"] == "full"
                if any(
                    evt.get("event_type") == "task.quota_rerouted"  # one automatic move per task, ever
                    or (not automatic and (evt.get("payload") or {}).get("agent_id") == target)
                    for evt in earlier
                ):
                    continue
                if executors is None:
                    executors = self._online_executors_in_tx(conn, current)
                substitute = self._quota_substitute_in_tx(conn, row, executors, current)
                if substitute is None:
                    continue
                agent_id, remaining, spec = substitute
                payload = {
                    "reason": "quota", "agent_id": target, "resets_at": waiting["resets_at"],
                    "remaining_percent": remaining,
                }
                event_fields = {
                    "conn": conn, "project_id": row["project_id"], "run_id": row["run_id"],
                    "task_id": row["task_id"], "attempt_no": int(row["attempt_no"]),
                    "actor_kind": "broker", "actor_id": "broker",
                }
                waits = f"Task '{row['task_id']}' waits for the quota of '{target}' until {waiting['resets_at']}"
                if not automatic:
                    events.append(self._emit_event(
                        event_type="task.quota_stuck", severity="WARN", **event_fields,
                        summary=f"{waits}; equivalent executor '{agent_id}' is free ({remaining:.0f}% quota left). "
                        f"To move it, call retry_task with next_target_agent='{agent_id}'; otherwise it waits.",
                        payload={**payload, "suggested_agent": agent_id},
                    ))
                    results.append({"task_id": row["task_id"], "action": "suggested", "from": target, "to": agent_id})
                    continue
                moved = conn.execute(
                    """
                    UPDATE tasks SET target_agent = ?, spec_json = ?, updated_at = ?, permission_granted = NULL
                    WHERE task_id = ? AND status = 'QUEUED' AND current_lease_id IS NULL
                      AND target_agent = ? AND attempt_no = ?
                    """,
                    (agent_id, self.storage.dumps(spec), utc_now_iso(), row["task_id"], target, row["attempt_no"]),
                )
                if moved.rowcount == 0:
                    continue
                events.append(self._emit_event(
                    event_type="task.quota_rerouted", severity="INFO", **event_fields,
                    summary=f"{waits}: moved to equivalent executor '{agent_id}' ({remaining:.0f}% quota left)",
                    payload={**payload, "from_agent": target, "target_agent": agent_id},
                ))
                results.append({"task_id": row["task_id"], "action": "moved", "from": target, "to": agent_id})
        for project_id in dict.fromkeys(evt["project_id"] for evt in events):
            self._broadcast_events([evt for evt in events if evt["project_id"] == project_id], project_id)
        moved_ids = [result["task_id"] for result in results if result["action"] == "moved"]
        if moved_ids:
            self._notify_workers_of_queued(moved_ids)
        return results

    def move_quota_waits(self, *, now_ts: float | None = None) -> list[dict[str, Any]]:
        """`quota_policy: "move"`: the operator's standing answer to "its agent is out of quota".

        Unlike `route_quota_stuck_tasks` it also moves a task that already ran, to any kind of agent the project's
        topology and the run allow: what the click on "give it to ..." does. The new agent starts from the last
        pushed commit, without the first one's session. A task never returns to an agent it was moved away from.
        """
        current = now_ts if now_ts is not None else time.time()
        chosen: list[tuple[dict[str, Any], str, str]] = []
        with self.storage.transaction() as conn:
            rows = conn.execute(
                """
                SELECT t.*, r.owner_brain_id FROM tasks t
                JOIN runs r ON r.run_id = t.run_id
                JOIN projects p ON p.project_id = t.project_id
                WHERE t.status = 'QUEUED' AND t.current_lease_id IS NULL AND t.dag_approval_required = 0
                  AND r.status = 'ACTIVE' AND p.circuit_state = 'CLOSED' AND p.archived_at IS NULL
                  AND json_extract(p.config_json, '$.quota_policy') = 'move'
                ORDER BY t.priority DESC, t.created_at ASC, t.rowid ASC
                """
            ).fetchall()
            if not rows:
                return []
            reasons = self._task_waiting_reasons_in_tx(conn, rows, current)
            executors = self._online_executors_in_tx(conn, current)
            taken: set[str] = set()
            for row in rows:
                waiting = reasons.get(row["task_id"]) or {}
                reset_ts = _utc_timestamp(waiting.get("resets_at")) if waiting.get("reason") == "quota" else None
                # An empty account has no reset, so there is no short wait to sit out.
                if waiting.get("reason") != "balance" and (
                    reset_ts is None or reset_ts - current < QUOTA_REROUTE_MIN_WAIT_SEC
                ):
                    continue
                target = self._quota_takeover_in_tx(conn, row, executors, taken, current)
                if target is not None:
                    taken.add(target)
                    chosen.append((dict(row), target, waiting.get("resets_at")))
        results = []
        for row, target, resets_at in chosen:
            try:
                self.retry_failed_task(
                    project_id=row["project_id"], task_id=row["task_id"], next_target_agent=target, actor_id="quota-policy",
                )
            except (PolicyViolationError, StateConflictError, ValueError):
                continue  # it changed meanwhile, or the run does not allow this agent
            with self.storage.transaction() as conn:
                event = self._emit_event(
                    conn=conn,
                    event_type="task.quota_rerouted", severity="INFO", project_id=row["project_id"], run_id=row["run_id"],
                    task_id=row["task_id"], attempt_no=int(row["attempt_no"]), actor_kind="broker", actor_id="broker",
                    summary=f"Task '{row['task_id']}' waited for the "
                    + (f"quota of '{row['target_agent']}' until {resets_at}" if resets_at else f"account of '{row['target_agent']}' to be topped up")
                    + f": given to '{target}', as the project's quota policy says",
                    payload={"reason": "quota" if resets_at else "balance", "agent_id": row["target_agent"], "from_agent": row["target_agent"],
                             "target_agent": target, "resets_at": resets_at},
                )
            self._broadcast_events([event], row["project_id"])
            self._notify_workers_of_queued([row["task_id"]])
            results.append({"task_id": row["task_id"], "from": row["target_agent"], "to": target})
        return results

    def _quota_takeover_in_tx(
        self, conn: Connection, row: Row, executors: dict[str, list[tuple[str, dict[str, Any]]]], taken: set[str],
        now_ts: float,
    ) -> str | None:
        """An agent that can start this task now; the one with the most known quota first."""
        left_already = {row["target_agent"]} | {
            (self.storage.loads(event["event_json"], {}).get("payload") or {}).get("from_agent")
            for event in conn.execute(
                "SELECT event_json FROM events WHERE task_id = ? AND event_type = 'task.quota_rerouted'", (row["task_id"],),
            )
        }
        policy = self._policy_in_tx(conn, row["project_id"])
        access = policy.get("agent_access") or {}
        spec = self.storage.loads(row["spec_json"])
        home = executors.get(row["target_agent"]) or []
        ranked: list[tuple[float, str]] = []
        for agent_id, profiles in sorted(executors.items()):
            if agent_id in left_already or agent_id in taken or not _covers_grants(
                access.get(agent_id) or {}, access.get(row["target_agent"]) or {},
            ):
                continue
            known = []
            for _, executor in profiles:
                windows = (executor.get("account") or {}).get("windows") or []
                left = remaining_quota_percent(windows)
                same_kind = [other for _, other in home if other.get("executor_type") == executor.get("executor_type")]
                if (left is not None and left < QUOTA_REROUTE_MIN_REMAINING_PERCENT) \
                        or executor.get("executor_type") == "mock" \
                        or not all(_different_account(executor, other) for other in same_kind):
                    break
                known.append(-1.0 if left is None else left)
            else:
                moved = {**spec, "target_agent": agent_id}
                try:
                    self._check_topology_access(row["project_id"], moved, policy, brain_id=row["owner_brain_id"])
                except (PolicyViolationError, ValueError):
                    continue
                probe = {"task_id": row["task_id"], "status": "QUEUED", "not_before": None, "target_agent": agent_id}
                if self._task_waiting_reasons_in_tx(conn, [probe], now_ts).get(row["task_id"]) is None:
                    ranked.append((min(known), agent_id))
        return max(ranked, key=lambda item: item[0])[1] if ranked else None

    def release_quota_waits(self, *, now_ts: float | None = None) -> list[str]:
        """B181: end the quota waits that a newer reading shows to be over. Returns the released task IDs."""
        current = now_ts if now_ts is not None else time.time()
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT t.task_id, t.project_id, t.run_id, t.attempt_no, t.target_agent FROM tasks t
                JOIN runs r ON r.run_id = t.run_id
                JOIN projects p ON p.project_id = t.project_id
                WHERE t.status = 'QUEUED' AND t.current_lease_id IS NULL AND t.not_before > ?
                  AND r.status = 'ACTIVE' AND p.circuit_state = 'CLOSED' AND p.archived_at IS NULL
                ORDER BY t.priority DESC, t.created_at ASC, t.rowid ASC
                """,
                (current,),
            ).fetchall()
            for row in rows:
                failure = self._releasable_quota_failure_in_tx(conn, row["task_id"])
                if failure is None:
                    continue
                lease = conn.execute(
                    "SELECT node_id, agent_id FROM leases WHERE task_id = ? AND attempt_no = ? ORDER BY rowid DESC LIMIT 1",
                    (row["task_id"], failure["attempt_no"]),
                ).fetchone()
                if lease is None or lease["agent_id"] != row["target_agent"]:  # reassigned while it waited
                    continue
                node_id, agent_id = lease["node_id"], lease["agent_id"]
                observed_at = self._quota_seen_since_in_tx(
                    conn, node_id, agent_id, _utc_timestamp(failure["occurred_at"]), current,
                )
                if observed_at is None:
                    continue
                conn.execute(
                    "UPDATE tasks SET not_before = NULL, updated_at = ? WHERE task_id = ?",
                    (utc_now_iso(), row["task_id"]),
                )
                reset_at = failure["payload"]["quota_reset_at"]
                events.append(self._emit_event(
                    conn=conn, event_type="task.quota_wait_released", severity="INFO",
                    project_id=row["project_id"], run_id=row["run_id"], task_id=row["task_id"],
                    attempt_no=int(row["attempt_no"]), actor_kind="broker", actor_id="broker",
                    summary=f"Task '{row['task_id']}' no longer waits until {reset_at}: '{agent_id}' on '{node_id}' "
                    f"has quota left (observed at {observed_at})",
                    payload={
                        "agent_id": agent_id, "node_id": node_id, "quota_reset_at": reset_at, "observed_at": observed_at,
                    },
                ))
        for project_id in dict.fromkeys(evt["project_id"] for evt in events):
            self._broadcast_events([evt for evt in events if evt["project_id"] == project_id], project_id)
        released = [evt["task_id"] for evt in events]
        self._notify_workers_of_queued(released)
        return released

    def _releasable_quota_failure_in_tx(self, conn: Connection, task_id: str) -> dict[str, Any] | None:
        """The `task.environment_retry` event that began the task's current quota wait.

        None for any other back-off, and for a wait that must be served in full: the attempt before it began with an
        early release. An ordinary environment interruption in between does not make that attempt a new one.
        """
        failure: dict[str, Any] | None = None
        newer = ""
        for row in conn.execute(
            """
            SELECT event_type, event_json FROM events
            WHERE task_id = ? AND event_type IN ('task.environment_retry', 'task.leased', 'task.quota_wait_released')
            ORDER BY seq DESC
            """,
            (task_id,),
        ):
            kind = row["event_type"]
            event = self.storage.loads(row["event_json"], {}) or {}
            # The same test as in `_task_waiting_reasons_in_tx`: only a quota wait records a reset time.
            quota_wait = (
                kind == "task.environment_retry"
                and _utc_timestamp((event.get("payload") or {}).get("quota_reset_at")) is not None
            )
            if failure is None:
                if not quota_wait:
                    return None
                failure = event
            elif kind == "task.quota_wait_released":
                return None
            elif quota_wait or kind == newer == "task.leased":
                break  # the attempt followed a wait served in full, or one that ended in some other way
            newer = kind
        return failure

    def _quota_seen_since_in_tx(
        self, conn: Connection, node_id: str, agent_id: str, failed_ts: float, now_ts: float,
    ) -> str | None:
        """When this executor, able to claim now, was seen with quota in every window after `failed_ts`; else None."""
        node = conn.execute(
            "SELECT registration_json FROM worker_nodes WHERE node_id = ? AND status = 'ONLINE' AND last_seen_at >= ?",
            (node_id, now_ts - _WORKER_STALE_AFTER_SEC),
        ).fetchone()
        if node is None or not self._claimable_executors_in_tx(conn, node_id, [agent_id], now_ts):
            return None
        for executor in (self.storage.loads(node["registration_json"], {}) or {}).get("executors") or []:
            if executor.get("agent_id") != agent_id or executor.get("health") == "OFFLINE":
                continue
            observed = _observed_ts(executor)
            # Event times are whole seconds: a reading from the second of the failure may be older than the failure.
            if observed is None or int(observed) <= failed_ts:
                return None
            account = executor["account"]
            merged = self._shared_accounts(conn).get((node_id, agent_id), {}).get("account") or account
            if _every_window_has_quota(account) and _every_window_has_quota(merged):
                return account["observed_at"]
        return None

    def _online_executors_in_tx(self, conn: Connection, now_ts: float) -> dict[str, list[tuple[str, dict[str, Any]]]]:
        """Per Agent ID, its (host OS, executor profile) on every node that may claim for it now."""
        managed, configs, labels = self._quota_configs(conn)
        shared = self._shared_accounts(conn)
        out: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for node in conn.execute(
            """
            SELECT w.node_id, w.registration_json
            FROM worker_nodes w LEFT JOIN node_admin a ON a.node_id = w.node_id
            WHERE w.status = 'ONLINE' AND w.last_seen_at >= ? AND a.retired_at IS NULL
            ORDER BY w.node_id
            """,
            (now_ts - _WORKER_STALE_AFTER_SEC,),
        ):
            registration = self.storage.loads(node["registration_json"], {}) or {}
            for executor in registration.get("executors") or []:
                agent_id = str(executor.get("agent_id") or "")
                if not agent_id or executor.get("health") == "OFFLINE":
                    continue
                if _node_allows_executor(node["node_id"], agent_id, node["node_id"] in managed, configs):
                    executor.update(shared.get((node["node_id"], agent_id), {}))
                    executor["account_label"] = labels.get((node["node_id"], agent_id))
                    out.setdefault(agent_id, []).append((str(registration.get("host_os") or ""), executor))
        return out

    def _quota_substitute_in_tx(
        self, conn: Connection, row: Row, executors: dict[str, list[tuple[str, dict[str, Any]]]], now_ts: float,
    ) -> tuple[str, float, dict[str, Any]] | None:
        """The best substitute for the task's exhausted target: (Agent ID, remaining percent, moved spec)."""
        target = row["target_agent"]
        target_profiles = executors.get(target) or []
        kinds = {(executor.get("executor_type"), executor.get("model_hint") or "") for _, executor in target_profiles}
        if len(kinds) != 1:
            return None
        hosts = {host_os for host_os, _ in target_profiles}
        capabilities = {cap for _, executor in target_profiles for cap in executor.get("capabilities") or []}
        policy = self._policy_in_tx(conn, row["project_id"])
        access = policy.get("agent_access") or {}
        if target not in access:
            return None
        spec = self.storage.loads(row["spec_json"])
        dispatcher = row["dispatcher"] if row["dispatcher"] not in (None, "operator") else None
        best: tuple[float, str, dict[str, Any]] | None = None
        for agent_id in sorted(executors):
            profiles = executors[agent_id]
            if agent_id == target or agent_id not in access:
                continue
            if not _covers_grants(access[agent_id], access[target]):
                continue
            remaining: float | None = None
            for host_os, executor in profiles:
                windows = (executor.get("account") or {}).get("windows") or []
                left = remaining_quota_percent(windows)
                if (
                    (executor.get("executor_type"), executor.get("model_hint") or "") not in kinds
                    or host_os not in hosts
                    or not capabilities <= set(executor.get("capabilities") or [])
                    or spec.get("sandbox_mode") not in executor.get("supported_sandboxes", [spec.get("sandbox_mode")])
                    or left is None or left < QUOTA_REROUTE_MIN_REMAINING_PERCENT
                    or account_exhausted_reset_at(windows, now_ts) is not None
                    or not all(_different_account(executor, profile) for _, profile in target_profiles)
                ):
                    remaining = None
                    break
                remaining = left if remaining is None else min(remaining, left)
            if remaining is None or (best is not None and best[0] >= remaining):
                continue
            moved = copy.deepcopy(spec)
            moved["target_agent"] = agent_id
            moved.get("context_pack", {}).pop("resume_session_id", None)
            try:
                self._check_topology_access(row["project_id"], moved, policy, brain_id=dispatcher)
                self._check_recovery_verification_in_tx(conn, moved)
            except (PolicyViolationError, ValueError):
                continue
            # Claimable now: the same liveness, pause, Worker capability, quota and free-slot rules as a claim.
            probe = {"task_id": row["task_id"], "status": "QUEUED", "not_before": None, "target_agent": agent_id}
            if self._task_waiting_reasons_in_tx(conn, [probe], now_ts).get(row["task_id"]) is not None:
                continue
            best = (remaining, agent_id, moved)
        return (best[1], best[0], best[2]) if best else None
