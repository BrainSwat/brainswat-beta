"""Worker registration, task claims, leases, heartbeats and expired-lease reclaim."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from sqlite3 import Connection, Row
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.permission_levels import PERMISSION_CAPABILITY, gaps_of, level_of
from ma_core.schemas import validate_payload
from ma_core.security import redact_secrets
from ma_core.skills import SKILLS_CAPABILITY
from ma_core.verification_commands import VerificationCommandError

from ma_broker.scheduling.common import PolicyViolationError, StateConflictError, _parse_utc_dt
from ma_broker.scheduling.progress import PROGRESS_STATUSES, progress_view, sanitize_progress, stall_warn_sec
from ma_broker.scheduling.task_effort import TASK_MODEL_CAPABILITY, choose_effort
from ma_broker.scheduling.task_permission import (
    ANSWERABLE, NO_REGISTRATION, WORKER_OUTDATED, is_outdated, put_level,
)
from ma_broker.scheduling.task_scope import (
    earlier_scope_overlap, may_write, source_allowed_paths, source_forbidden_paths, source_scope_error,
)
from ma_broker.scheduling.balance import out_of_balance
from ma_broker.scheduling.shared_accounts import merge_shared_accounts
from ma_broker.scheduling.verification import (
    DIRECT_EXEC_CAPABILITY,
    PROJECT_PREPARE_CAPABILITY,
    queued_verification_error,
    direct_verification_hosts,
    validate_task_spec,
    validate_task_verification,
)


_WORKER_STALE_AFTER_SEC = 90.0
_ACTIVE_LEASES = """
    SELECT t.*, l.lease_id, l.node_id, l.last_heartbeat_at, p.config_json,
           l.attempt_no AS lease_attempt_no, n.last_seen_at AS node_last_seen
    FROM leases l
    JOIN tasks t ON t.task_id = l.task_id
    JOIN projects p ON p.project_id = t.project_id
    LEFT JOIN worker_nodes n ON n.node_id = l.node_id
    WHERE l.status = 'ACTIVE'
"""



def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _ts_to_utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utc_timestamp(value: Any) -> float | None:
    parsed = _parse_utc_dt(value)
    return parsed.timestamp() if parsed is not None else None


def _executor_fingerprint(registration: dict[str, Any]) -> frozenset[str]:
    # Load and account probes are telemetry. Compare the advertised executor profiles.
    profiles = []
    for executor in registration["executors"]:
        profile = {key: value for key, value in executor.items() if key not in ("current_load", "account")}
        for key in ("capabilities", "available_models", "supported_sandboxes"):
            if key in profile:
                profile[key] = sorted(profile[key])
        profiles.append(json.dumps(profile, sort_keys=True))
    return frozenset(profiles)



def account_exhausted_reset_at(windows: list[dict[str, Any]], now_ts: float) -> str | None:
    """Earliest ISO UTC reset time among windows causing quota exhaustion, or None if quota remains.

    An ungrouped window applies to every run. Grouped windows (B53) belong to model groups of which only one,
    unknown, applies: the executor is out only when every group has an exhausted window.
    """
    ungrouped_resets: list[tuple[float, str]] = []
    group_resets: dict[str, list[tuple[float, str]]] = {}
    for window in windows:
        remaining = window.get("remaining_percent")
        reset_dt = _parse_utc_dt(window.get("resets_at"))
        reset_ts = reset_dt.timestamp() if reset_dt is not None else None
        out = remaining is not None and remaining <= 0 and reset_ts is not None and reset_ts > now_ts
        group = window.get("group")
        if not group:
            if out and reset_dt is not None:
                ungrouped_resets.append((reset_ts, _utc_iso(reset_dt)))
            continue
        bucket = group_resets.setdefault(group, [])
        if out and reset_dt is not None:
            bucket.append((reset_ts, _utc_iso(reset_dt)))
    if ungrouped_resets:
        return min(ungrouped_resets, key=lambda item: item[0])[1]
    if group_resets and all(group_resets.values()):
        all_resets = [item for bucket in group_resets.values() for item in bucket]
        return min(all_resets, key=lambda item: item[0])[1]
    return None


def account_exhausted(windows: list[dict[str, Any]], now_ts: float) -> bool:
    """Whether an executor's reported limits leave it no quota until some window resets."""
    return account_exhausted_reset_at(windows, now_ts) is not None


def _node_allows_executor(
    node_id: str, executor_id: str, managed: bool, configs: dict[str, dict[str, bool]],
) -> bool:
    by_node = configs.get(executor_id, {})
    if node_id in by_node:
        return by_node[node_id]
    return not by_node and not managed


class DispatchMixin:
    def _verification_profiles_in_tx(
        self, conn: Connection, target_agent: str, *, node_id: str | None = None,
    ) -> list[dict[str, Any]]:
        nodes = conn.execute(
            """
            SELECT w.node_id, w.registration_json, a.executors_managed
            FROM worker_nodes w LEFT JOIN node_admin a ON a.node_id = w.node_id
            WHERE w.status = 'ONLINE' AND w.last_seen_at >= ? AND a.retired_at IS NULL
              AND (? IS NULL OR w.node_id = ?)
            ORDER BY w.node_id
            """,
            (time.time() - _WORKER_STALE_AFTER_SEC, node_id, node_id),
        ).fetchall()
        configs = {target_agent: {
            row["node_id"]: bool(row["enabled"])
            for row in conn.execute(
                "SELECT node_id, enabled FROM node_executor_configs WHERE agent_id = ?", (target_agent,),
            )
        }}
        profiles: list[dict[str, Any]] = []
        for node in nodes:
            if not _node_allows_executor(node["node_id"], target_agent, bool(node["executors_managed"]), configs):
                continue
            registration = self.storage.loads(node["registration_json"], {})
            if any(
                executor["agent_id"] == target_agent and executor["health"] != "OFFLINE"
                for executor in registration.get("executors", [])
            ):
                profiles.append(registration)
        return profiles

    def _project_prepares_in_tx(self, conn: Connection, project_id: str) -> bool:
        """F59: whether the project prepares its own environment, so its tools are not on the Workers' PATH."""
        row = conn.execute("SELECT config_json FROM projects WHERE project_id = ?", (project_id,)).fetchone()
        return bool(row and (self.storage.loads(row["config_json"], {}) or {}).get("prepare_commands"))

    def _check_recovery_verification_in_tx(self, conn: Connection, spec: dict[str, Any]) -> None:
        # Recovery validates the stored or amended check list, including an explicit empty replacement.
        validate_task_spec(spec)
        validate_task_verification(
            spec, self._verification_profiles_in_tx(conn, spec["target_agent"]),
            check_programs=not self._project_prepares_in_tx(conn, spec["project_id"]),
        )

    def register_worker(self, registration: dict[str, Any]) -> dict[str, Any]:
        validate_payload("worker-profile.schema.json", registration)
        node_id = registration["node_id"]
        cleanup_paths: list[str] = []
        events: list[dict[str, Any]] = []

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now_ts = time.time()
            retired = conn.execute(
                "SELECT retired_at FROM node_admin WHERE node_id = ? AND retired_at IS NOT NULL", (node_id,),
            ).fetchone()
            if retired:
                raise PolicyViolationError(
                    f"Worker node '{node_id}' was retired at {retired['retired_at']}; pair it again to reuse it"
                )
            previous = conn.execute("SELECT * FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
            registration = dict(registration)
            last_registration = self.storage.loads(previous["registration_json"], {}) if previous else None
            resend_programs = self._carry_verification_programs(registration, last_registration)
            self._take_balances_in_tx(conn, node_id, registration, last_registration, events)
            announce_online = (
                previous is None
                or previous["status"] != "ONLINE"
                or node_id not in self._nodes_online  # told as gone; a task's heartbeat may have come before this
                or now_ts - previous["last_seen_at"] > _WORKER_STALE_AFTER_SEC
                or _executor_fingerprint(self.storage.loads(previous["registration_json"]))
                != _executor_fingerprint(registration)
            )
            conn.execute(
                """
                INSERT INTO worker_nodes (node_id, registration_json, last_seen_at, status)
                VALUES (?, ?, ?, 'ONLINE')
                ON CONFLICT(node_id) DO UPDATE SET
                    registration_json = excluded.registration_json,
                    last_seen_at = excluded.last_seen_at,
                    status = 'ONLINE'
                """,
                (node_id, self.storage.dumps(registration), now_ts),
            )
            if "active_lease_ids" in registration:
                active_ids = set(registration["active_lease_ids"])
                for lease in conn.execute(_ACTIVE_LEASES + " AND l.node_id = ?", (node_id,)).fetchall():
                    if lease["lease_id"] not in active_ids:
                        self._reclaim_lease_in_tx(
                            conn, lease, now_ts, events,
                            environment_reason="Worker registered without the active lease.",
                        )

            # Reconcile active worktrees against valid ACTIVE leases
            for wt in registration.get("active_worktrees", []):
                lease_row = conn.execute(
                    "SELECT status FROM leases WHERE lease_id = ?", (wt["lease_id"],)
                ).fetchone()
                if not lease_row or lease_row["status"] != "ACTIVE":
                    cleanup_paths.append(wt["path"])

            if announce_online:
                events.append(
                    self._emit_event(
                        conn=conn,
                        event_type="worker.online",
                        severity="INFO",
                        project_id="_system",
                        actor_kind="local_worker",
                        actor_id=node_id,
                        summary=f"Worker node '{node_id}' registered ({len(registration['executors'])} executors)",
                        payload={"executors": [e["agent_id"] for e in registration["executors"]]},
                    )
                )
        self._broadcast_events(events)
        self._nodes_online.add(node_id)
        result = {"registered": True, "node_id": node_id, "cleanup_worktree_paths": cleanup_paths}
        if resend_programs:
            result["resend_verification_programs"] = True
        return result

    def list_workers(
        self, include_offline: bool = False, *, stale_after_sec: float = _WORKER_STALE_AFTER_SEC,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """With `project_id`, each executor carries its `ceiling` in that project; without one there is none to name."""
        rows = self.storage.query_all(
            "SELECT w.*, a.retired_at, EXISTS(SELECT 1 FROM leases l WHERE l.node_id = w.node_id AND l.status = 'ACTIVE')"
            " AS has_active_lease FROM worker_nodes w LEFT JOIN node_admin a ON a.node_id = w.node_id"
        )
        shared = self._shared_accounts()
        now_ts = time.time()
        out: list[dict[str, Any]] = []
        for r in rows:
            if r["retired_at"] and not r["has_active_lease"]:
                continue  # Retired and drained: kept in the database for audit, hidden from views (F07).
            reg = self.storage.loads(r["registration_json"])
            last_seen = float(r["last_seen_at"] or 0.0)
            is_stale = (now_ts - last_seen) > stale_after_sec
            effective_status = "OFFLINE" if (r["status"] != "ONLINE" or is_stale) else "ONLINE"
            if r["retired_at"]:
                effective_status = "RETIRED"
            if not include_offline and effective_status != "ONLINE":
                continue
            executors = list(reg.get("executors") or [])
            if effective_status != "ONLINE":
                executors = [
                    {
                        **ex, "health": "OFFLINE",
                        "health_detail": (
                            "Worker node retired" if r["retired_at"] else "Worker heartbeat timed out (node OFFLINE)"
                        ),
                    }
                    for ex in executors
                ]
            executors = [
                {
                    **ex, **shared.get((r["node_id"], ex.get("agent_id")), {}),
                    **({"ceiling": self.agent_ceiling(ex.get("agent_id"), project_id)} if project_id else {}),
                }
                for ex in executors
            ]
            out.append({**reg, "executors": executors, "node_status": effective_status, "last_seen_at": last_seen})
        return out

    def _shared_accounts(self, conn: Any = None) -> dict[tuple[str, str], dict[str, Any]]:
        """B76: what executors with the same account label share, by (node, agent); see `merge_shared_accounts`."""
        query = self.storage.query_all if conn is None else lambda sql: conn.execute(sql).fetchall()
        labels = {
            (c["node_id"], c["agent_id"]): c["account_label"]
            for c in query("SELECT node_id, agent_id, account_label FROM node_executor_configs WHERE account_label IS NOT NULL")
        }
        if len(labels) < 2:
            return {}
        nodes = {node_id for node_id, _ in labels}
        executors = {
            (row["node_id"], str(executor.get("agent_id"))): executor
            for row in query("SELECT node_id, registration_json FROM worker_nodes") if row["node_id"] in nodes
            for executor in (self.storage.loads(row["registration_json"], {}) or {}).get("executors") or []
        }
        return merge_shared_accounts(executors, labels)

    def _claimable_executors_in_tx(
        self, conn, node_id: str, executor_ids: list[str], now_ts: float,
    ) -> list[str]:
        """The subset of a node's requested executors that may take new work.

        - A retired node takes none (F07).
        - An executor configured on this node must be enabled; one configured only on another node, or missing
          from a node whose list the Broker manages, is refused (F05). Unmanaged nodes keep their local config.
        - Paused executors wait for an operator to resume them.
        - An executor whose last account probe shows a used-up quota window that has not reset is skipped (B18):
          claiming only produces a usage-limit failure per task. A window without a reset time does not block.
          The same holds for an account paid by use that is empty (`scheduling/balance.py`).
        """
        admin = conn.execute(
            "SELECT executors_managed, retired_at FROM node_admin WHERE node_id = ?", (node_id,),
        ).fetchone()
        if admin and admin["retired_at"]:
            return []
        managed = bool(admin and admin["executors_managed"])
        placeholders = ",".join("?" for _ in executor_ids)
        configs: dict[str, dict[str, bool]] = {}
        for cfg in conn.execute(
            f"SELECT node_id, agent_id, enabled FROM node_executor_configs WHERE agent_id IN ({placeholders})",
            executor_ids,
        ):
            configs.setdefault(cfg["agent_id"], {})[cfg["node_id"]] = bool(cfg["enabled"])
        paused = {
            row["agent_id"] for row in conn.execute(
                "SELECT agent_id FROM executor_recovery WHERE node_id = ? AND paused_at IS NOT NULL", (node_id,),
            )
        }
        executor_ids = [
            executor_id
            for executor_id in executor_ids
            if executor_id not in paused and _node_allows_executor(node_id, executor_id, managed, configs)
        ]

        row = conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
        if not row or not executor_ids:
            return executor_ids
        registration = self.storage.loads(row["registration_json"], {})
        shared = self._shared_accounts(conn)
        exhausted = set()
        for executor in registration.get("executors") or []:
            agent_id = str(executor.get("agent_id"))
            account = shared.get((node_id, agent_id), {}).get("account") or executor.get("account") or {}
            if account_exhausted(account.get("windows") or [], now_ts) or out_of_balance(account, now_ts):
                exhausted.add(agent_id)
        return [executor_id for executor_id in executor_ids if executor_id not in exhausted]

    def _executor_free_slots_in_tx(self, conn, node_id: str, executor_ids: list[str]) -> dict[str, int]:
        """Free lease slots per executor (B21): its max_concurrency minus the live leases it holds.

        The cap comes from the Broker-managed executor config on this node, else from the node's registration.
        An executor neither declares (no registration row, as in direct scheduler use) is not capped here.
        Live leases are ACTIVE leases that are still their task's current lease, on any node.
        """
        caps: dict[str, int] = {}
        row = conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
        registration = self.storage.loads(row["registration_json"], {}) if row else {}
        for executor in registration.get("executors") or []:
            caps[str(executor.get("agent_id"))] = executor.get("max_concurrency")
        placeholders = ",".join("?" for _ in executor_ids)
        for cfg in conn.execute(
            f"SELECT agent_id, config_json FROM node_executor_configs WHERE node_id = ? AND agent_id IN ({placeholders})",
            (node_id, *executor_ids),
        ):
            managed_cap = (self.storage.loads(cfg["config_json"], {}) or {}).get("max_concurrency")
            if managed_cap is not None:
                caps[cfg["agent_id"]] = managed_cap
        busy = {
            r["agent_id"]: int(r["n"])
            for r in conn.execute(
                f"""
                SELECT l.agent_id, COUNT(*) AS n
                FROM leases l JOIN tasks t ON t.current_lease_id = l.lease_id
                WHERE l.status = 'ACTIVE' AND l.agent_id IN ({placeholders})
                GROUP BY l.agent_id
                """,
                executor_ids,
            )
        }
        free: dict[str, int] = {}
        for executor_id in executor_ids:
            if executor_id not in caps:
                free[executor_id] = 1 << 30
                continue
            try:
                cap = max(1, int(caps[executor_id] or 1))
            except (TypeError, ValueError):
                cap = 1
            free[executor_id] = cap - busy.get(executor_id, 0)
        return free

    def _task_waiting_reasons_in_tx(
        self, conn: Connection, tasks: list[dict[str, Any] | Row], now_ts: float,
    ) -> dict[str, dict[str, Any] | None]:
        """Compute deterministic waiting reasons for QUEUED (and BLOCKED_DEPS) tasks.

        Uses the same node liveness, executor enablement and pause, Worker capability, quota, and concurrency rules as claim.
        """
        pending = [t for t in tasks if t["status"] in ("QUEUED", "BLOCKED_DEPS")]
        if not pending:
            return {}

        task_ids = [t["task_id"] for t in pending]
        placeholders = ",".join("?" for _ in task_ids)
        unaccepted_deps: dict[str, list[str]] = {}
        for row in conn.execute(
            f"""
            SELECT d.task_id, d.depends_on_task_id
            FROM task_deps d
            JOIN tasks t ON t.task_id = d.task_id
            LEFT JOIN tasks p ON p.task_id = d.depends_on_task_id AND p.project_id = t.project_id
            WHERE d.task_id IN ({placeholders}) AND (p.status IS NULL OR p.status != 'ACCEPTED')
            ORDER BY d.depends_on_task_id ASC
            """,
            task_ids,
        ):
            unaccepted_deps.setdefault(row["task_id"], []).append(row["depends_on_task_id"])

        # Snapshot and inbox rows may omit the stored spec and submission order used by claim.
        queued_rows = {
            row["task_id"]: row
            for row in conn.execute(
                f"""
                SELECT task_id, project_id, target_agent, permission_granted, created_at, rowid AS submission_rowid,
                       spec_json
                FROM tasks
                WHERE task_id IN ({placeholders}) AND status = 'QUEUED'
                """,
                task_ids,
            )
        }
        reasons: dict[str, dict[str, Any] | None] = {}
        check_agents: dict[str, tuple[str, frozenset[str], bool]] = {}
        specs: dict[str, dict[str, Any]] = {}
        prepares: dict[str, bool] = {}
        for task in pending:
            tid = task["task_id"]
            waiting_on = unaccepted_deps.get(tid)
            if waiting_on:
                reasons[tid] = {"reason": "dependencies", "waiting_on": waiting_on}
                continue
            if task["status"] != "QUEUED":
                reasons[tid] = None
                continue
            queued_row = queued_rows.get(tid)
            if queued_row is None:
                reasons[tid] = None
                continue
            specs[tid] = spec = self.storage.loads(queued_row["spec_json"])
            overlap = earlier_scope_overlap(conn, queued_row, spec) if isinstance(spec.get("scope"), dict) else None
            not_before = task["not_before"]
            if overlap:
                reasons[tid] = {
                    "reason": "scope_overlap",
                    "other_task_id": overlap["other_task_id"],
                    "other_run_id": overlap["other_run_id"],
                    "patterns": overlap["patterns"][:5],
                }
            elif not_before is not None and float(not_before) > now_ts:
                not_before_iso = _ts_to_utc_iso(float(not_before))
                last_evt = conn.execute(
                    """
                    SELECT event_type, event_json FROM events
                    WHERE task_id = ? AND event_type IN ('task.environment_retry', 'task.leased')
                    ORDER BY seq DESC LIMIT 1
                    """,
                    (tid,),
                ).fetchone()
                quota_dt = None
                if last_evt and last_evt["event_type"] == "task.environment_retry":
                    payload = (self.storage.loads(last_evt["event_json"], {}) or {}).get("payload") or {}
                    quota_dt = _parse_utc_dt(payload.get("quota_reset_at"))
                if quota_dt is not None:
                    reasons[tid] = {
                        "reason": "quota",
                        "agent_id": task["target_agent"],
                        "resets_at": _utc_iso(quota_dt),
                        "not_before": not_before_iso,
                    }
                else:
                    reasons[tid] = {"reason": "backoff", "not_before": not_before_iso}
            project_id = queued_row["project_id"]
            if project_id not in prepares:
                prepares[project_id] = self._project_prepares_in_tx(conn, project_id)
            check_agents[tid] = (task["target_agent"], direct_verification_hosts(spec), prepares[project_id])

        if not check_agents:
            return reasons

        agent_requirements = list(dict.fromkeys(check_agents.values()))
        target_agents = list(dict.fromkeys(agent_id for agent_id, _, _ in agent_requirements))
        agent_placeholders = ",".join("?" for _ in target_agents)
        configs: dict[str, dict[str, bool]] = {}
        for cfg in conn.execute(
            f"SELECT node_id, agent_id, enabled FROM node_executor_configs WHERE agent_id IN ({agent_placeholders})",
            target_agents,
        ):
            configs.setdefault(cfg["agent_id"], {})[cfg["node_id"]] = bool(cfg["enabled"])

        node_rows = conn.execute(
            "SELECT w.node_id, w.registration_json, w.last_seen_at, w.status, a.retired_at, a.executors_managed "
            "FROM worker_nodes w LEFT JOIN node_admin a ON a.node_id = w.node_id"
        ).fetchall()
        pauses: dict[str, dict[str, str]] = {}
        for row in conn.execute(
            f"""
            SELECT e.node_id, e.agent_id, e.paused_reason FROM executor_recovery e
            LEFT JOIN node_admin a ON a.node_id = e.node_id
            WHERE e.paused_at IS NOT NULL AND a.retired_at IS NULL AND e.agent_id IN ({agent_placeholders})
            ORDER BY e.paused_at, e.node_id
            """,
            target_agents,
        ):
            pauses.setdefault(row["agent_id"], {})[row["node_id"]] = row["paused_reason"]

        node_capabilities: dict[str, list[str]] = {}
        online_nodes: list[tuple[str, bool, str, bool, bool, dict[str, dict[str, Any]]]] = []
        # Every machine an agent is known on, online or not, each with its Worker's capabilities.
        known_executors: dict[str, list[tuple[dict[str, Any], list[str]]]] = {}
        shared = self._shared_accounts(conn)
        for r in node_rows:
            if r["retired_at"]:
                continue
            reg = self.storage.loads(r["registration_json"], {}) or {}
            for ex in reg.get("executors") or []:
                known_executors.setdefault(str(ex.get("agent_id")), []).append((ex, reg.get("worker_capabilities", [])))
            last_seen = float(r["last_seen_at"] or 0.0)
            if r["status"] != "ONLINE" or (now_ts - last_seen) > _WORKER_STALE_AFTER_SEC:
                continue
            node_capabilities[r["node_id"]] = reg.get("worker_capabilities", [])
            execs = {
                str(ex["agent_id"]): {**ex, **shared.get((r["node_id"], str(ex["agent_id"])), {})}
                for ex in reg.get("executors") or [] if ex.get("agent_id")
            }
            supports_direct = DIRECT_EXEC_CAPABILITY in reg.get("worker_capabilities", [])
            supports_prepare = PROJECT_PREPARE_CAPABILITY in reg.get("worker_capabilities", [])
            shell_host = "windows" if reg.get("host_os") == "windows" else "linux"
            online_nodes.append(
                (r["node_id"], bool(r["executors_managed"]), shell_host, supports_direct, supports_prepare, execs)
            )

        agent_reasons: dict[tuple[str, frozenset[str]], dict[str, Any] | None] = {}
        agent_executors: dict[tuple[str, frozenset[str]], list[tuple[dict[str, Any], list[str]]]] = {}
        for requirement in agent_requirements:
            agent_id, direct_hosts, needs_prepare = requirement
            eligible: list[tuple[str, dict[str, Any], bool]] = []
            missing_capabilities: list[str] = []
            for node_id, managed, shell_host, supports_direct, supports_prepare, execs in online_nodes:
                ex = execs.get(agent_id)
                if ex is None or ex.get("health") == "OFFLINE":
                    continue
                if not _node_allows_executor(node_id, agent_id, managed, configs):
                    continue
                direct_ok = supports_direct or shell_host not in direct_hosts
                prepare_ok = supports_prepare or not needs_prepare
                if not direct_ok:
                    missing_capabilities.append(DIRECT_EXEC_CAPABILITY)
                elif not prepare_ok:
                    missing_capabilities.append(PROJECT_PREPARE_CAPABILITY)
                eligible.append((node_id, ex, direct_ok and prepare_ok))
            compatible = [(node, ex) for node, ex, supports_checks in eligible if supports_checks]
            agent_pauses = pauses.get(agent_id, {})
            available = [(node, ex) for node, ex in compatible if node not in agent_pauses]
            agent_executors[requirement] = [
                (ex, node_capabilities[node])
                for node, ex in available or compatible or [(node, ex) for node, ex, _ in eligible]
            ] or known_executors.get(agent_id, [])
            if not available and (compatible or not eligible) and agent_pauses:
                node_id = compatible[0][0] if compatible else next(iter(agent_pauses))
                detail = agent_pauses[node_id]
                agent_reasons[requirement] = {
                    "reason": f"paused: {detail}", "agent_id": agent_id, "node_id": node_id,
                }
                continue
            if not eligible:
                agent_reasons[requirement] = {"reason": "agent_offline", "agent_id": agent_id}
                continue

            if not compatible:
                agent_reasons[requirement] = {
                    "reason": "worker_upgrade_required",
                    "agent_id": agent_id,
                    "required_capability": missing_capabilities[0] if missing_capabilities else DIRECT_EXEC_CAPABILITY,
                }
                continue

            exhausted_resets: list[tuple[float, str]] = []
            non_exhausted_nodes: list[str] = []
            for node_id, ex in available:
                if out_of_balance(ex.get("account"), now_ts):
                    continue
                reset_iso = account_exhausted_reset_at((ex.get("account") or {}).get("windows") or [], now_ts)
                if reset_iso is not None:
                    reset_ts = _utc_timestamp(reset_iso)
                    if reset_ts is not None:
                        exhausted_resets.append((reset_ts, reset_iso))
                else:
                    non_exhausted_nodes.append(node_id)

            if not non_exhausted_nodes and exhausted_resets:
                earliest_iso = min(exhausted_resets, key=lambda item: item[0])[1]
                agent_reasons[requirement] = {"reason": "quota", "agent_id": agent_id, "resets_at": earliest_iso}
                continue
            if not non_exhausted_nodes:
                agent_reasons[requirement] = {"reason": "balance", "agent_id": agent_id}
                continue

            has_free_slot = any(
                self._executor_free_slots_in_tx(conn, node_id, [agent_id]).get(agent_id, 0) > 0
                for node_id in non_exhausted_nodes
            )
            if not has_free_slot:
                agent_reasons[requirement] = {"reason": "agent_busy", "agent_id": agent_id}
                continue

            agent_reasons[requirement] = None

        for tid, requirement in check_agents.items():
            waiting = agent_reasons[requirement]
            stored = queued_rows[tid]
            _, wait = self._permission_gate_in_tx(
                conn, specs[tid], agent_id=requirement[0], project_id=stored["project_id"],
                executors=agent_executors[requirement],
                # What the operator allowed holds for the agent they allowed it for, not for one asked about instead.
                granted=stored["permission_granted"] if stored["target_agent"] == requirement[0] else None,
            )
            if wait and wait["cause"] not in ANSWERABLE and waiting and waiting["reason"] == "agent_offline":
                wait = None  # nothing to ask, and its machine may come back changed
            if wait and wait["cause"] == WORKER_OUTDATED:
                reasons[tid] = {
                    "reason": "worker_upgrade_required", "agent_id": requirement[0],
                    "required_capability": PERMISSION_CAPABILITY, **wait,
                }
            elif wait:
                reasons[tid] = {"reason": "permission", "agent_id": requirement[0], **wait}
            # A pause needs operator action even when the last failure also started a backoff.
            elif tid not in reasons or (
                waiting and waiting["reason"].startswith("paused: ") and reasons[tid]["reason"] != "scope_overlap"
            ):
                reasons[tid] = waiting
        return reasons

    def get_task_waiting_reason(
        self, task_id: str, *, now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Return why a QUEUED (or BLOCKED_DEPS) task is waiting, or None when ready or unknown."""
        current = now_ts if now_ts is not None else time.time()
        with self.storage.transaction() as conn:
            row = conn.execute(
                "SELECT task_id, run_id, target_agent, status, not_before FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if not row or row["status"] not in ("QUEUED", "BLOCKED_DEPS"):
                return None
            return self._task_waiting_reasons_in_tx(conn, [row], current).get(task_id)

    def _attach_waiting_reasons(self, tasks: list[dict[str, Any]], *, now_ts: float | None = None) -> None:
        if not any(t["status"] in ("QUEUED", "BLOCKED_DEPS") for t in tasks):
            return
        current = now_ts if now_ts is not None else time.time()
        with self.storage.transaction() as conn:
            reasons = self._task_waiting_reasons_in_tx(conn, tasks, current)
        for task in tasks:
            status = task["status"]
            if status == "QUEUED":
                task["waiting"] = reasons.get(task["task_id"])
            elif status == "BLOCKED_DEPS":
                waiting = reasons.get(task["task_id"])
                if waiting is not None:
                    task["waiting"] = waiting

    def _policy_in_tx(self, conn, project_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT policy_json FROM topology_policies WHERE project_id = ?", (project_id,)).fetchone()
        return (self.storage.loads(row["policy_json"], {}) or {}) if row else {}

    def _claim_policy_violation(self, row, spec: dict[str, Any], policy: dict[str, Any]) -> str | None:
        """B9: verify directory access and the recorded Brain's delegate edge before leasing."""
        try:
            self._check_topology_access(row["project_id"], spec, policy)
            dispatcher = row["dispatcher"]
            if dispatcher is not None and dispatcher != "operator":
                self._require_brain_dispatch(row["project_id"], row["target_agent"], dispatcher, policy)
        except PolicyViolationError as exc:
            return str(exc)
        return None

    def _note_policy_block_in_tx(self, conn, row, reason: str, node_id: str, events: list[dict[str, Any]]) -> None:
        """Leave the task QUEUED (it runs once the grant is restored) and tell the Brain once per reason."""
        last = conn.execute(
            """
            SELECT event_json FROM events
            WHERE task_id = ? AND event_type IN ('task.policy_blocked', 'task.leased')
            ORDER BY seq DESC LIMIT 1
            """,
            (row["task_id"],),
        ).fetchone()
        if last:
            prev = self.storage.loads(last["event_json"], {}) or {}
            if (
                prev.get("event_type") == "task.policy_blocked"
                and prev.get("attempt_no") == int(row["attempt_no"])
                and (prev.get("payload") or {}).get("reason") == reason
            ):
                return
        events.append(
            self._emit_event(
                conn=conn,
                event_type="task.policy_blocked",
                severity="WARN",
                project_id=row["project_id"],
                run_id=row["run_id"],
                task_id=row["task_id"],
                attempt_no=int(row["attempt_no"]),
                actor_kind="broker",
                actor_id="broker",
                summary=f"Task '{row['task_id']}' held in queue: {reason}",
                payload={"reason": reason, "agent_id": row["target_agent"], "node_id": node_id},
            )
        )

    def check_worker_push_refs(self, project_id: str, refs: list[str], node_id: str | None = None) -> None:
        """B20: a Worker may push only the branch of a lease it currently holds.

        Each ref must be `refs/heads/<worktree_branch>` of an ACTIVE, unexpired lease that is still its task's
        current lease, in this project, and held by `node_id` when the credential names a node (the shared
        built-in Worker token does not). Cancelled, dropped, reclaimed and superseded attempts are refused.
        Raises PolicyViolationError naming the first refused ref.
        """
        if any(ref.startswith("refs/heads/import/") for ref in refs):
            self.check_worker_import_refs(project_id, refs, node_id)  # F60: a node's directory import
            return
        now_ts = time.time()
        for ref in refs:
            branch = ref.removeprefix("refs/heads/")
            lease = self.storage.query_one(
                """
                SELECT l.node_id, l.expires_at
                FROM leases l JOIN tasks t ON t.current_lease_id = l.lease_id
                WHERE l.worktree_branch = ? AND l.status = 'ACTIVE' AND t.project_id = ?
                """,
                (branch, project_id),
            )
            if lease is None:
                raise PolicyViolationError(f"Worker push to '{ref}' rejected: no live lease owns this branch")
            if float(lease["expires_at"]) < now_ts:
                raise PolicyViolationError(f"Worker push to '{ref}' rejected: its lease has expired")
            if node_id is not None and lease["node_id"] != node_id:
                raise PolicyViolationError(f"Worker push to '{ref}' rejected: the lease belongs to another node")

    def _note_scope_wait_in_tx(self, conn, row, overlap: dict[str, Any], events: list[dict[str, Any]]) -> None:
        last = conn.execute(
            """
            SELECT event_type FROM events
            WHERE task_id = ? AND event_type IN ('task.scope_wait', 'task.leased')
            ORDER BY seq DESC LIMIT 1
            """,
            (row["task_id"],),
        ).fetchone()
        if last and last["event_type"] == "task.scope_wait":
            return
        events.append(self._emit_event(
            conn=conn,
            event_type="task.scope_wait",
            severity="INFO",
            project_id=row["project_id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            attempt_no=int(row["attempt_no"]),
            actor_kind="broker",
            actor_id="broker",
            summary=f"Task '{row['task_id']}' waiting for overlapping task '{overlap['other_task_id']}'",
            payload=overlap,
        ))

    def _hold_invalid_verification_in_tx(
        self, conn: Connection, task: Row, error: VerificationCommandError, now: str,
        events: list[dict[str, Any]],
    ) -> None:
        conn.execute(
            "UPDATE tasks SET status = 'NEEDS_DECISION', not_before = NULL, updated_at = ? WHERE task_id = ?",
            (now, task["task_id"]),
        )
        detail = redact_secrets(str(error))
        events.append(self._emit_event(
            conn=conn, event_type="task.needs_decision", severity="WARN",
            project_id=task["project_id"], run_id=task["run_id"], task_id=task["task_id"],
            attempt_no=task["attempt_no"], actor_kind="broker", actor_id="broker",
            summary=f"Task '{task['task_id']}' has invalid verification. {detail} Amend verification and retry.",
            payload={"kind": "invalid_verification", "field": error.path, "error": detail},
        ))

    def _source_folders(self, project_id: str) -> list[str]:
        """The folders of a project's code sources; [] when it has one source and so no such folders."""
        return [item["folder"] for item in self.source_items(project_id)]

    def _source_scope_error(self, project_id: str, spec: dict[str, Any], folders: list[str]) -> str | None:
        if source_scope_error(spec, folders) is None:
            return None
        every = self.source_items(project_id, include_removed=True)
        return source_scope_error(spec, folders, [item["folder"] for item in every if item["removed_at"]])

    def _require_source_scope(self, project_id: str, specs: list[dict[str, Any]]) -> None:
        """Refuse new tasks that could change nothing the project's sources hold."""
        folders = self._source_folders(project_id)
        for spec in specs if folders else ():
            if error := self._source_scope_error(project_id, spec, folders):
                raise PolicyViolationError(error)

    def _hold_scope_without_source_in_tx(
        self, conn: Connection, task: Row, error: str, now: str, events: list[dict[str, Any]],
    ) -> None:
        """Its sources changed while it waited. An empty `allowed_paths` would mean no limit to the Worker."""
        conn.execute(
            "UPDATE tasks SET status = 'NEEDS_DECISION', not_before = NULL, updated_at = ? WHERE task_id = ?",
            (now, task["task_id"]),
        )
        events.append(self._emit_event(
            conn=conn, event_type="task.needs_decision", severity="WARN",
            project_id=task["project_id"], run_id=task["run_id"], task_id=task["task_id"],
            attempt_no=task["attempt_no"], actor_kind="broker", actor_id="broker",
            summary=error, payload={"kind": "scope_without_source", "error": error},
        ))

    def claim_tasks(
        self,
        *,
        node_id: str,
        executor_ids: list[str],
        max_items: int = 1,
    ) -> list[dict[str, Any]]:
        if not executor_ids or max_items <= 0 or self.winding_down:
            return []

        now_ts = time.time()
        now_iso = utc_now_iso()
        claimed: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            executor_ids = self._claimable_executors_in_tx(conn, node_id, executor_ids, now_ts)
            if not executor_ids:
                return []
            worker = conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
            registration = self.storage.loads(worker["registration_json"], {}) if worker else {}
            supports_direct = DIRECT_EXEC_CAPABILITY in registration.get("worker_capabilities", [])
            supports_prepare = PROJECT_PREPARE_CAPABILITY in registration.get("worker_capabilities", [])
            supports_model_choice = TASK_MODEL_CAPABILITY in registration.get("worker_capabilities", [])
            card_efforts = {ex["agent_id"]: ex.get("reasoning_effort") or "" for ex in registration.get("executors", [])}
            capabilities = registration.get("worker_capabilities", [])
            profiles = {ex["agent_id"]: ex for ex in registration.get("executors", [])}
            placeholders = ",".join("?" for _ in executor_ids)
            rows = conn.execute(
                f"""
                SELECT t.*, t.rowid AS submission_rowid, p.config_json, p.integration_commit,
                       r.total_attempts - r.attempt_budget_baseline AS attempt_budget_used
                FROM tasks t
                JOIN projects p ON p.project_id = t.project_id
                JOIN runs r ON r.run_id = t.run_id
                WHERE t.status = 'QUEUED'
                  AND t.dag_approval_required = 0
                  AND (t.not_before IS NULL OR t.not_before <= ?)
                  AND t.target_agent IN ({placeholders})
                  AND p.circuit_state = 'CLOSED'
                  AND p.archived_at IS NULL
                  AND r.status = 'ACTIVE'
                ORDER BY t.priority DESC, t.created_at ASC, t.rowid ASC
                """,
                (now_ts, *executor_ids),
            ).fetchall()

            free_slots = self._executor_free_slots_in_tx(conn, node_id, executor_ids)
            policies: dict[str, dict[str, Any]] = {}
            profiles_by_agent: dict[str, list[dict[str, Any]]] = {}
            source_folders: dict[str, list[str]] = {}

            run_budget_usage: dict[str, int] = {}
            tripped_projects: set[str] = set()
            for row in rows:
                if len(claimed) >= max_items:
                    break
                if row["project_id"] in tripped_projects:
                    continue
                if free_slots.get(row["target_agent"], 0) <= 0:
                    # B21: the Broker enforces the executor's concurrency cap itself, not only the Worker's count.
                    continue
                spec = self.storage.loads(row["spec_json"])
                if row["project_id"] not in policies:
                    policies[row["project_id"]] = self._policy_in_tx(conn, row["project_id"])
                blocked = self._claim_policy_violation(row, spec, policies[row["project_id"]])
                if blocked:
                    self._note_policy_block_in_tx(conn, row, blocked, node_id, events)
                    continue
                agent_id = row["target_agent"]
                executor = profiles.get(agent_id, {}) if worker else NO_REGISTRATION
                level, wait = self._permission_gate_in_tx(
                    conn, spec, agent_id=agent_id, project_id=row["project_id"], granted=row["permission_granted"],
                    executors=[(executor, capabilities)],
                )
                if wait:
                    continue
                if agent_id not in profiles_by_agent:
                    profiles_by_agent[agent_id] = self._verification_profiles_in_tx(conn, agent_id, node_id=node_id)
                try:
                    validate_task_verification(
                        spec, profiles_by_agent[agent_id],
                        check_programs=not (self.storage.loads(row["config_json"]) or {}).get("prepare_commands"),
                    )
                except VerificationCommandError:
                    error = queued_verification_error(spec)
                    if error is not None:
                        self._hold_invalid_verification_in_tx(conn, row, error, now_iso, events)
                    continue
                if not supports_direct and direct_verification_hosts(spec, registration.get("host_os")):
                    continue
                # F59: an older Worker would ignore the prepare commands and verify in its own environment.
                if not supports_prepare and (self.storage.loads(row["config_json"]) or {}).get("prepare_commands"):
                    continue
                if row["project_id"] not in source_folders:
                    source_folders[row["project_id"]] = self._source_folders(row["project_id"])
                folders = source_folders[row["project_id"]]
                if folders and (scope_error := self._source_scope_error(row["project_id"], spec, folders)):
                    self._hold_scope_without_source_in_tx(conn, row, scope_error, now_iso, events)
                    continue
                overlap = earlier_scope_overlap(conn, row, spec)
                if overlap:
                    self._note_scope_wait_in_tx(conn, row, overlap, events)
                    continue
                run_id = row["run_id"]
                attempt_budget_used = run_budget_usage.setdefault(run_id, row["attempt_budget_used"])
                proj_cfg = self.storage.loads(row["config_json"])
                guardrails = proj_cfg["guardrails"]
                max_total = int(guardrails.get("max_total_attempts_per_run", 50))
                if attempt_budget_used >= max_total:
                    # An in-flight lease from this budget segment may still refund its slot.
                    active = conn.execute(
                        "SELECT 1 FROM tasks t JOIN leases l ON l.lease_id = t.current_lease_id "
                        "WHERE t.run_id = ? AND l.outside_attempt_budget = 0 LIMIT 1",
                        (run_id,),
                    ).fetchone()
                    if active:
                        continue
                    tripped_projects.add(row["project_id"])
                    self._trip_circuit_in_tx(
                        conn,
                        row["project_id"],
                        row["run_id"],
                        f"Run reached max_total_attempts_per_run ({max_total})",
                        events,
                    )
                    continue

                ttl = int(guardrails.get("lease_ttl_sec", 120))
                lease_id = f"lease-{uuid.uuid4().hex[:12]}"
                attempt_no = int(row["attempt_no"])
                attempt_id = f"{row['task_id']}-a{attempt_no}-{uuid.uuid4().hex[:6]}"
                base_commit = row["base_commit"] or row["integration_commit"] or "HEAD"
                branch = f"agent/{row['project_id']}/{row['task_id']}/{row['target_agent']}-a{attempt_no}"

                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'LEASED', current_lease_id = ?, base_commit = ?, updated_at = ?,
                        needs_operator = 0, escalation_reasons_json = '[]',
                        retry_context_json = CASE WHEN json_type(retry_context_json, '$.merge_base_update') = 'object'
                                                  THEN retry_context_json END
                    WHERE task_id = ?
                    """,
                    (lease_id, base_commit, now_iso, row["task_id"]),
                )
                conn.execute(
                    """
                    INSERT INTO leases (lease_id, task_id, attempt_no, agent_id, node_id, status, worktree_branch, expires_at, last_heartbeat_at, stage)
                    VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, 'LEASED')
                    """,
                    (lease_id, row["task_id"], attempt_no, row["target_agent"], node_id, branch, now_ts + ttl, now_ts),
                )
                conn.execute(
                    """
                    INSERT INTO attempts (attempt_id, task_id, project_id, run_id, attempt_no, agent_id, lease_id, status, started_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'LEASED', ?)
                    """,
                    (attempt_id, row["task_id"], row["project_id"], row["run_id"], attempt_no, row["target_agent"], lease_id, now_iso),
                )
                conn.execute(
                    "UPDATE runs SET total_attempts = total_attempts + 1 WHERE run_id = ?",
                    (row["run_id"],),
                )

                run_budget_usage[run_id] += 1
                free_slots[row["target_agent"]] -= 1

                amended = self._take_notes_along_in_tx(conn, row, spec, now_iso, events)  # stores the spec again
                # Only what the Worker gets, from here on. It gets the level beside the spec, like the effort below; a
                # task the ceiling lowered to `read` starts like any read-only one.
                requested = level_of(spec)
                put_level(spec, level)
                del spec["permission_level"]
                spec["base_commit"] = base_commit
                retry = self.storage.loads(row["retry_context_json"])
                task_context = self._apply_retry_context(spec, retry, node_id) if retry else {}
                if amended:
                    task_context["spec_amended"] = True  # a resumed session is sent the whole request again
                if folders and may_write(spec):
                    # Only what the Worker gets: the stored spec stays as it was, so the next claim sees the sources of then.
                    pack = spec.setdefault("context_pack", {})
                    pack["allowed_paths"] = source_allowed_paths(pack.get("allowed_paths") or [], folders)
                    pack["forbidden_paths"] = [*(pack.get("forbidden_paths") or []), *source_forbidden_paths(folders)]
                # The Worker gets the effort beside the spec: one that predates the field would refuse the spec.
                model_choice = choose_effort(
                    spec.pop("reasoning_effort", ""), card_effort=card_efforts.get(row["target_agent"], ""),
                    supported=supports_model_choice,
                )
                if model_choice:
                    conn.execute(
                        "UPDATE attempts SET model_choice_json = ? WHERE attempt_id = ?",
                        (self.storage.dumps(model_choice), attempt_id),
                    )
                permission = {
                    "level": level, "requested": requested, "gaps": gaps_of(executor, level),
                    **({"not_applied": WORKER_OUTDATED} if is_outdated(executor, capabilities) else {}),
                }
                conn.execute(
                    "UPDATE attempts SET permission_json = ? WHERE attempt_id = ?",
                    (self.storage.dumps(permission), attempt_id),
                )
                # U5: the Agent's compiled topology from the policy as it is now, not as it was at dispatch, so a
                # saved canvas reaches queued tasks too. The Worker writes it where the Agent's CLI reads it.
                topology_block = ((policies[row["project_id"]].get("agent_prompts") or {}).get(row["target_agent"]) or "").strip()
                # F56: older Workers ignore it; newer ones repeat it in the prompt and with each fix round's feedback.
                task_language = str(policies[row["project_id"]].get("task_language") or "")
                skills = (
                    self._skills_for_in_tx(conn, row["target_agent"], [row["project_id"]]) if SKILLS_CAPABILITY in capabilities else []
                )
                claimed.append(
                    {
                        "task_spec": spec,
                        "attempt_no": attempt_no,
                        "lease_id": lease_id,
                        "lease_ttl_sec": ttl,
                        "branch": branch,
                        "git_remote_path": f"/git/{row['project_id']}.git",
                        "project_guardrails": guardrails,
                        "report_details": True,  # this Broker takes a long report from a read-only task
                        # F59: older Workers ignore it and verify in their own environment, as before.
                        **({"project_prepare_commands": proj_cfg["prepare_commands"]} if proj_cfg.get("prepare_commands") else {}),
                        **({"task_context": task_context} if task_context else {}),
                        **({"topology_block": topology_block} if topology_block else {}),
                        **({"task_language": task_language} if task_language else {}),
                        **({"source_folders": folders} if folders else {}),  # older Workers ignore it
                        **({"skills": skills} if skills else {}),
                        **({"model_choice": model_choice} if model_choice and "not_applied" not in model_choice else {}),
                        **({"permission": {"level": level}} if "not_applied" not in permission else {}),
                    }
                )
                events.append(
                    self._emit_event(
                        conn=conn,
                        event_type="task.leased",
                        severity="INFO",
                        project_id=row["project_id"],
                        run_id=row["run_id"],
                        task_id=row["task_id"],
                        attempt_no=attempt_no,
                        actor_kind="local_worker",
                        actor_id=node_id,
                        summary=f"Task '{row['task_id']}' attempt #{attempt_no} leased to {row['target_agent']}",
                        payload={"lease_id": lease_id, "agent_id": row["target_agent"]},
                    )
                )

        self._broadcast_events(events)
        return claimed

    def heartbeat_task(
        self,
        *,
        task_id: str,
        lease_id: str,
        stage: str = "EXECUTING_AGENT",
        message: str = "",
        progress: Any = None,
    ) -> dict[str, Any]:
        now_ts = time.time()
        clean_progress = sanitize_progress(progress)
        now_iso = utc_now_iso()
        events: list[dict[str, Any]] = []

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            lease = conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
            if not lease or lease["task_id"] != task_id:
                raise StateConflictError(f"Lease '{lease_id}' not found for task '{task_id}'")
            if lease["status"] != "ACTIVE":
                raise StateConflictError(f"Lease '{lease_id}' is no longer ACTIVE ({lease['status']})")

            task = conn.execute(
                "SELECT t.*, p.config_json FROM tasks t JOIN projects p ON p.project_id = t.project_id WHERE t.task_id = ?",
                (task_id,),
            ).fetchone()
            proj_cfg = self.storage.loads(task["config_json"])
            ttl = int(proj_cfg["guardrails"].get("lease_ttl_sec", 120))

            conn.execute(
                "UPDATE leases SET expires_at = ?, last_heartbeat_at = ?, stage = ? WHERE lease_id = ?",
                (now_ts + ttl, now_ts, stage, lease_id),
            )
            if clean_progress is not None:
                # Older Workers send no progress: keep whatever was stored rather than clearing it.
                conn.execute(
                    "UPDATE leases SET progress_json = ? WHERE lease_id = ?",
                    (json.dumps(clean_progress, ensure_ascii=False), lease_id),
                )
            conn.execute(
                "UPDATE worker_nodes SET last_seen_at = ?, status = 'ONLINE' WHERE node_id = ?",
                (now_ts, lease["node_id"]),
            )
            if task["status"] == "LEASED":
                conn.execute(
                    "UPDATE tasks SET status = 'RUNNING', updated_at = ? WHERE task_id = ?",
                    (now_iso, task_id),
                )
                conn.execute(
                    "UPDATE attempts SET status = 'RUNNING' WHERE lease_id = ?",
                    (lease_id,),
                )
            if message:
                events.append(
                    self._record_attempt_progress(
                        conn,
                        project_id=task["project_id"],
                        run_id=task["run_id"],
                        task_id=task_id,
                        attempt_no=lease["attempt_no"],
                        node_id=lease["node_id"],
                        stage=stage,
                        message=message,
                    )
                )
        self._broadcast_events(events)
        return {"ok": True, "expires_at": now_ts + ttl, "stage": stage}

    def active_task_progress(
        self, *, project_id: str | None = None, task_id: str | None = None, now_ts: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Latest heartbeat progress of LEASED/RUNNING tasks, keyed by task ID (F38).

        Tasks whose Worker sent no progress are left out, so callers omit the field rather than fill defaults.
        `idle_sec` / `stalled` are present only while the lease is in the executor stage (see `progress_view`).
        """
        if project_id is None and task_id is None:
            raise ValueError("project_id or task_id is required")
        column, value = ("t.task_id", task_id) if task_id is not None else ("t.project_id", project_id)
        rows = self.storage.query_all(
            f"""
            SELECT t.task_id, l.progress_json, l.stage, p.config_json
            FROM tasks t
            JOIN leases l ON l.lease_id = t.current_lease_id
            JOIN projects p ON p.project_id = t.project_id
            WHERE {column} = ? AND l.status = 'ACTIVE' AND l.progress_json IS NOT NULL
              AND t.status IN ({", ".join("?" for _ in PROGRESS_STATUSES)})
            """,
            (value, *PROGRESS_STATUSES),
        )
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            guardrails = self.storage.loads(row["config_json"]).get("guardrails") or {}
            view = progress_view(
                row["progress_json"], stall_warn_sec(guardrails), now_ts=now_ts, stage=row["stage"],
            )
            if view is not None:
                out[row["task_id"]] = view
        # A task waiting for an Env's lock says so. Silence while it waits, or while its command runs, is no stall.
        for task_id, wait in self.env_lock_tasks(column, value, now_ts=now_ts).items():
            if wait is not None:
                out.setdefault(task_id, {})["env_wait"] = wait
            if out.get(task_id, {}).get("stalled"):
                out[task_id]["stalled"] = False
        return out

    def reap_expired_leases(self, *, now_ts: float | None = None) -> list[dict[str, Any]]:
        current = now_ts if now_ts is not None else time.time()
        reaped: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        requeued_ids: list[str] = []

        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            expired = conn.execute(_ACTIVE_LEASES + " AND l.expires_at < ?", (current,)).fetchall()
            for row in expired:
                guardrails = self.storage.loads(row["config_json"])["guardrails"]
                ttl = guardrails.get("lease_ttl_sec", 120)
                last_seen = row["node_last_seen"]
                if last_seen is None:
                    last_seen = row["last_heartbeat_at"]
                environment_reason = "Worker heartbeat stopped before lease expiry." if current - last_seen > ttl else None
                status = self._reclaim_lease_in_tx(conn, row, current, events, environment_reason=environment_reason)
                if status is None:
                    continue
                if status == "QUEUED" and environment_reason is None:
                    requeued_ids.append(row["task_id"])
                reaped.append({"task_id": row["task_id"], "lease_id": row["lease_id"], "new_status": status})

        self._broadcast_events(events)
        self._notify_workers_of_queued(requeued_ids)
        return reaped

    def _reclaim_lease_in_tx(
        self, conn: Connection, lease: Row, now_ts: float, events: list[dict[str, Any]],
        *, environment_reason: str | None,
    ) -> str | None:
        now_iso = utc_now_iso()
        lease_id = lease["lease_id"]
        guardrails = self.storage.loads(lease["config_json"])["guardrails"]
        conn.execute("UPDATE leases SET status = 'LEASE_EXPIRED' WHERE lease_id = ?", (lease_id,))
        attempt_status = "FAILED_ENVIRONMENT" if environment_reason else "LEASE_EXPIRED"
        conn.execute(
            "UPDATE attempts SET status = ?, finished_at = ? WHERE lease_id = ?",
            (attempt_status, now_iso, lease_id),
        )
        if lease["current_lease_id"] != lease_id or lease["lease_attempt_no"] != lease["attempt_no"]:
            # Retire superseded leases without changing whichever attempt now owns the task.
            return None
        if environment_reason:
            self._retry_environment_in_tx(
                conn, lease, guardrails, now_iso, now_ts, events,
                reason=environment_reason, actor_kind="broker", actor_id="watchdog",
            )
            return "QUEUED"

        status, _ = self._record_failure_in_tx(
            conn, lease, guardrails, now_iso, events,
            failure_status="LEASE_EXPIRED", actor_kind="broker", actor_id="watchdog",
        )
        events.append(self._emit_event(
            conn=conn, event_type="worker.lease_expired", severity="WARN",
            project_id=lease["project_id"], run_id=lease["run_id"], task_id=lease["task_id"],
            attempt_no=lease["attempt_no"], actor_kind="broker", actor_id="watchdog",
            summary=f"Lease '{lease_id}' expired for task '{lease['task_id']}' -> {status}",
            payload={"lease_id": lease_id, "node_id": lease["node_id"]},
        ))
        return status
