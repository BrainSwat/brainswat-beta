"""Env lock: a reader-writer lock per Env, so a benchmark on a shared server runs alone.

Every `exec_on_env` call holds its Env's lock while its command runs: `shared` by default (compiles run side by side),
`exclusive` when the agent asks for it or the Env card has `exclusive_only` on (then the call waits until nothing
else runs on that Env, and everything else waits for it).

- The queue is first come, first served (`seq`): a request is granted when it is compatible with every row that holds
  the lock and every row queued before it. Shared is compatible only with shared. So a waiting exclusive request is
  not overtaken by shared requests that come after it.
- The caller (the Worker-side `ma-env` process, `ma_worker/env_lock.py`) polls while it waits; each poll refreshes
  its WAITING row. Once granted it heartbeats the HELD row at the Worker heartbeat cadence and releases it when the
  command ends, however it ends. Waiting is bounded by the caller's `wait_sec`; a caller that gives up deletes its row.
- Every row is leased (invariant 6): a row past `expires_at`, or whose task lease is no longer ACTIVE, is reclaimed
  in the next acquire on that Env and by the watchdog (`reap_env_locks`).
- A hold under which a relayed command runs (`relay_diag`, `env_calls.py`) stays until that command has ended or is
  certain not to run, also when it is released or its task lease ends before that: the command is on another computer,
  which learns of neither. That time is bounded, since every relayed command is.
- Each call is tied to an ACTIVE task lease; the route checks a token derived from that lease (`env_lock_token`).
"""

from __future__ import annotations

import time
from sqlite3 import Connection
from typing import Any

from ma_core.config import WorkerConfig

from ma_broker.scheduling.common import PolicyViolationError, StateConflictError

# The holder heartbeats at the Worker's heartbeat cadence; a hold not heartbeated for ENV_LOCK_TTL_SEC is reclaimed.
ENV_LOCK_HEARTBEAT_SEC = float(WorkerConfig.heartbeat_interval_sec)
ENV_LOCK_TTL_SEC = 120.0
# A waiter polls every few seconds; one that stops polling (crashed, or its tool call was abandoned) drops out fast.
ENV_LOCK_WAIT_TTL_SEC = 30.0
ENV_LOCK_MODES = ("shared", "exclusive")
_RELAYING = (
    "EXISTS (SELECT 1 FROM node_diagnostics d WHERE d.diag_id = env_locks.relay_diag AND d.finished_at IS NULL)"
)


def _holder_view(row: Any) -> dict[str, Any]:
    return {
        "mode": row["mode"],
        "state": row["state"],
        "task_id": row["task_id"],
        "agent_id": row["agent_id"],
        "node_id": row["node_id"],
        "since": row["acquired_at"] if row["state"] == "HELD" else row["requested_at"],
    }


class EnvLocksMixin:
    def env_lock_lease(self, *, task_id: str, lease_id: str) -> dict[str, Any]:
        """The ACTIVE lease an env lock call belongs to (its node and agent); raises when it is not active."""
        row = self.storage.query_one(
            "SELECT lease_id, task_id, node_id, agent_id, status FROM leases WHERE lease_id = ?", (lease_id,),
        )
        if not row or row["task_id"] != task_id:
            raise StateConflictError(f"Lease '{lease_id}' not found for task '{task_id}'")
        if row["status"] != "ACTIVE":
            raise StateConflictError(f"Lease '{lease_id}' is no longer ACTIVE ({row['status']})")
        return dict(row)

    def _env_lock_policy(self, env_id: str, agent_id: str) -> tuple[bool, bool]:
        """`(authorized, exclusive_only)` for `agent_id` on `env_id`, over every project's policy (as the Worker's
        env policy unions them)."""
        authorized = exclusive_only = False
        for row in self.storage.query_all("SELECT policy_json FROM topology_policies"):
            policy = self.storage.loads(row["policy_json"], {}) or {}
            env = (policy.get("envs") or {}).get(env_id)
            if isinstance(env, dict) and env.get("exclusive_only"):
                exclusive_only = True
            for item in (policy.get("agent_envs") or {}).get(agent_id) or []:
                if isinstance(item, dict) and str(item.get("id") or "") == env_id:
                    authorized = True
                    if item.get("exclusive_only"):
                        exclusive_only = True
        return authorized, exclusive_only

    @staticmethod
    def _prune_env_locks_in_tx(conn: Connection, now_ts: float, env_id: str | None = None) -> int:
        """Delete rows past their lease or whose task lease is gone or no longer ACTIVE, but for a relayed command."""
        where = (
            "(expires_at < ? OR NOT EXISTS (SELECT 1 FROM leases l WHERE l.lease_id = env_locks.lease_id AND l.status = 'ACTIVE'))"
            f" AND NOT {_RELAYING}"
        )
        params: list[Any] = [now_ts]
        if env_id is not None:
            where += " AND env_id = ?"
            params.append(env_id)
        return conn.execute(f"DELETE FROM env_locks WHERE {where}", params).rowcount

    def acquire_env_lock(
        self,
        *,
        hold_id: str,
        env_id: str,
        mode: str,
        task_id: str,
        lease_id: str,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Queue or refresh the request `hold_id`; grant it when nothing it conflicts with holds or is ahead of it.

        Returns `granted`, the effective `mode` (exclusive when the Env is `exclusive_only`), the rows in the way
        (`blocked_by`: holders, and requests queued first), and the lease timings for the caller.
        """
        if mode not in ENV_LOCK_MODES:
            raise ValueError(f"mode must be one of {ENV_LOCK_MODES}")
        if not hold_id or not env_id:
            raise ValueError("hold_id and env_id are required")
        now = time.time() if now_ts is None else now_ts
        lease = self.env_lock_lease(task_id=task_id, lease_id=lease_id)
        authorized, exclusive_only = self._env_lock_policy(env_id, lease["agent_id"])
        if not authorized:
            raise PolicyViolationError(f"Agent '{lease['agent_id']}' holds no access to env '{env_id}'")
        if exclusive_only:
            mode = "exclusive"
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._prune_env_locks_in_tx(conn, now, env_id)
            mine = conn.execute("SELECT * FROM env_locks WHERE hold_id = ?", (hold_id,)).fetchone()
            if mine is not None and (mine["env_id"] != env_id or mine["lease_id"] != lease_id):
                raise StateConflictError(f"Env lock '{hold_id}' belongs to another call")
            if mine is None:
                conn.execute(
                    "INSERT INTO env_locks (hold_id, env_id, mode, state, task_id, lease_id, agent_id, node_id,"
                    " requested_at, expires_at) VALUES (?, ?, ?, 'WAITING', ?, ?, ?, ?, ?, ?)",
                    (hold_id, env_id, mode, task_id, lease_id, lease["agent_id"], lease["node_id"], now,
                     now + ENV_LOCK_WAIT_TTL_SEC),
                )
                mine = conn.execute("SELECT * FROM env_locks WHERE hold_id = ?", (hold_id,)).fetchone()
            others = conn.execute(
                "SELECT * FROM env_locks WHERE env_id = ? AND hold_id != ? ORDER BY seq", (env_id, hold_id),
            ).fetchall()
            blocking = [] if mine["state"] == "HELD" else [
                r for r in others
                if (r["state"] == "HELD" or r["seq"] < mine["seq"]) and "exclusive" in (mine["mode"], r["mode"])
            ]
            granted = not blocking
            if granted:
                conn.execute(
                    "UPDATE env_locks SET state = 'HELD', acquired_at = COALESCE(acquired_at, ?), expires_at = ?"
                    " WHERE hold_id = ?",
                    (now, now + ENV_LOCK_TTL_SEC, hold_id),
                )
            else:
                conn.execute(
                    "UPDATE env_locks SET expires_at = ? WHERE hold_id = ?", (now + ENV_LOCK_WAIT_TTL_SEC, hold_id),
                )
        return {
            "granted": granted,
            "hold_id": hold_id,
            "env_id": env_id,
            "mode": mine["mode"],
            "blocked_by": [_holder_view(r) for r in blocking],
            "heartbeat_sec": ENV_LOCK_HEARTBEAT_SEC,
            "ttl_sec": ENV_LOCK_TTL_SEC,
        }

    def heartbeat_env_lock(self, *, hold_id: str, lease_id: str, now_ts: float | None = None) -> dict[str, Any]:
        """Extend a HELD row's lease. `held` False means it was reclaimed (expired, or its task lease ended)."""
        now = time.time() if now_ts is None else now_ts
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._prune_env_locks_in_tx(conn, now)
            updated = conn.execute(
                "UPDATE env_locks SET expires_at = ? WHERE hold_id = ? AND lease_id = ? AND state = 'HELD'",
                (now + ENV_LOCK_TTL_SEC, hold_id, lease_id),
            ).rowcount
        return {"held": bool(updated), "expires_at": now + ENV_LOCK_TTL_SEC if updated else None}

    def release_env_lock(self, *, hold_id: str, lease_id: str) -> dict[str, Any]:
        """Drop a held or waiting row. Releasing a row that is already gone is not an error. While a relayed command
        runs under it, it only expires: it goes when that command is over."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            removed = conn.execute(
                f"DELETE FROM env_locks WHERE hold_id = ? AND lease_id = ? AND NOT {_RELAYING}", (hold_id, lease_id),
            ).rowcount
            if not removed:
                conn.execute("UPDATE env_locks SET expires_at = 0 WHERE hold_id = ? AND lease_id = ?", (hold_id, lease_id))
        return {"released": bool(removed)}

    def reap_env_locks(self, *, now_ts: float | None = None) -> int:
        """Watchdog: reclaim rows past their lease or whose task lease is no longer ACTIVE (invariant 6)."""
        now = time.time() if now_ts is None else now_ts
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._prune_env_locks_in_tx(conn, now)

    def env_lock_view(self, *, now_ts: float | None = None) -> dict[str, dict[str, Any]]:
        """Each Env's live lock state for Studio: who holds it (task, agent, mode, since) and how many wait."""
        now = time.time() if now_ts is None else now_ts
        rows = self.storage.query_all(
            "SELECT env_locks.* FROM env_locks LEFT JOIN leases l ON l.lease_id = env_locks.lease_id AND l.status = 'ACTIVE'"
            f" WHERE (l.lease_id IS NOT NULL AND env_locks.expires_at >= ?) OR {_RELAYING} ORDER BY env_locks.seq",
            (now,),
        )
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            entry = out.setdefault(row["env_id"], {"holders": [], "waiting": []})
            entry["holders" if row["state"] == "HELD" else "waiting"].append(_holder_view(row))
        return out

    def env_lock_tasks(self, column: str, value: str, *, now_ts: float | None = None) -> dict[str, dict[str, Any] | None]:
        """Tasks (of a project, `t.project_id`, or one, `t.task_id`) with a live row: the Env a task waits for, or
        None when all its calls hold their lock."""
        if column not in ("t.project_id", "t.task_id"):
            raise ValueError("column must be t.project_id or t.task_id")
        rows = self.storage.query_all(
            "SELECT e.task_id, e.env_id, e.mode, e.state, e.requested_at FROM env_locks e"
            " JOIN tasks t ON t.task_id = e.task_id"
            " JOIN leases l ON l.lease_id = e.lease_id AND l.status = 'ACTIVE'"
            f" WHERE {column} = ? AND e.expires_at >= ? ORDER BY e.state DESC, e.seq",  # WAITING first
            (value, time.time() if now_ts is None else now_ts),
        )
        out: dict[str, dict[str, Any] | None] = {}
        for row in rows:
            waiting = row["state"] == "WAITING"
            out.setdefault(row["task_id"], {
                "env_id": row["env_id"], "mode": row["mode"], "since": row["requested_at"],
            } if waiting else None)
        return out
