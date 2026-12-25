"""What the Broker knows of computers that joined over Tailscale, and who may use the entrance on that network
(`ma_core/tailnet_gate.py`). Also the nodes that go away, told to the pages."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from sqlite3 import Connection
from typing import Any, Literal

from ma_broker.scheduling.dispatch import _WORKER_STALE_AFTER_SEC
from ma_core.config import utc_now_iso

NODE_ID_MAX = 32
Standing = Literal["ok", "node_retired", "credentials_revoked", "unknown"]


class TailnetMixin:
    # Set while the entrance is there: the computers that ask to join, as the inbox shows them.
    tailnet_requests: Callable[[], list[dict[str, Any]]] | None = None
    _nodes_online: set[str]
    _started_at: float

    # --- node IDs ---------------------------------------------------------------------------------------------------

    def _free_node_id_in_tx(self, conn: Connection, wanted: str, reserved: frozenset[str] = frozenset()) -> str:
        """`wanted`, or with a number when any node, past or present, has it."""
        number = 1
        while True:
            suffix = f"-{number}" if number > 1 else ""
            candidate = wanted[:NODE_ID_MAX - len(suffix)].rstrip("-_") + suffix
            if candidate not in reserved and not any(
                conn.execute(f"SELECT 1 FROM {table} WHERE node_id = ? LIMIT 1", (candidate,)).fetchone()
                for table in ("worker_nodes", "node_credentials", "node_executor_configs", "tailnet_nodes")
            ):
                return candidate
            number += 1

    def reserve_tailnet_node(
        self, *, instance_id: str, stable_id: str, name: str, reserved: frozenset[str] = frozenset(),
    ) -> str:
        """The node ID of the computer that may join now. An instance ID is no secret, so a computer gets its former node
        back only on the same Tailscale device."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT node_id FROM tailnet_nodes WHERE instance_id = ? AND stable_id = ?", (instance_id, stable_id),
            ).fetchone()
            if row is not None:
                conn.execute("UPDATE tailnet_nodes SET name = ? WHERE node_id = ?", (name, row["node_id"]))
                return str(row["node_id"])
            wanted = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
            node_id = self._free_node_id_in_tx(conn, wanted if len(wanted) > 1 else "computer", reserved)
            conn.execute(
                "INSERT INTO tailnet_nodes (node_id, instance_id, stable_id, name) VALUES (?, ?, ?, ?)",
                (node_id, instance_id, stable_id, name),
            )
        return node_id

    def is_tailnet_node(self, node_id: str) -> bool:
        return self.storage.query_one(
            "SELECT 1 FROM tailnet_nodes WHERE node_id = ? AND joined_at IS NOT NULL", (node_id,)) is not None

    def tailnet_node_ids(self) -> set[str]:
        return {row["node_id"] for row in self.storage.query_all(
            "SELECT node_id FROM tailnet_nodes WHERE joined_at IS NOT NULL")}

    def tailnet_helpers(self) -> list[dict[str, Any]]:
        """The computers that work for this one."""
        return self.storage.query_all(
            "SELECT t.node_id, t.instance_id, t.stable_id, t.name FROM tailnet_nodes t"
            " JOIN node_credentials c ON c.node_id = t.node_id AND c.revoked_at IS NULL"
            " LEFT JOIN node_admin a ON a.node_id = t.node_id"
            " WHERE t.joined_at IS NOT NULL AND a.retired_at IS NULL ORDER BY t.joined_at, t.node_id"
        )

    def void_pairing_token(self, node_id: str) -> None:
        """A pairing that was approved but is not wanted any more: its token must not work later."""
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE pairing_tokens SET used_at = ? WHERE suggested_node_id = ? AND fixed_node = 1 AND used_at IS NULL",
                (utc_now_iso(), node_id),
            )

    def leave_node(self, node_id: str) -> dict[str, Any]:
        """The computer itself ends it: no more work for it, and its credentials stop working."""
        self.retire_worker_node(node_id, reason="This computer left", actor_kind="local_worker", actor_id=node_id)
        self.revoke_node_credentials(node_id, actor_kind="local_worker", actor_id=node_id)
        return {"left": True, "node_id": node_id}

    # --- who may use the entrance -----------------------------------------------------------------------------------

    def _node_standing(self, node_id: str) -> Standing:
        row = self.storage.query_one(
            "SELECT c.revoked_at, a.retired_at FROM node_credentials c LEFT JOIN node_admin a ON a.node_id = c.node_id"
            " WHERE c.node_id = ?", (node_id,),
        )
        if row is None:
            return "unknown"
        return "credentials_revoked" if row["revoked_at"] else "node_retired" if row["retired_at"] else "ok"

    def credential_node(self, token: str) -> tuple[str | None, Standing]:
        """The one paired node this credential was issued to. The shared Worker token belongs to none."""
        row = self.storage.query_one("SELECT node_id FROM node_credentials WHERE worker_token = ?", (token,))
        return (row["node_id"], self._node_standing(row["node_id"])) if row else (None, "unknown")

    def remote_brain(self, token: str) -> str | None:
        """The Brain with this token, if it works on a paired computer that has not been removed: one that is managed
        there, or is being set up there now (its first call comes before it is managed)."""
        brain = self.resolve_brain_token(token)
        if brain is None:
            return None
        nodes = [brain["managed_node_id"]] if brain["managed"] and brain["managed_node_id"] else []
        nodes += [row["node_id"] for row in self.storage.query_all(
            "SELECT node_id FROM node_diagnostics WHERE kind = 'provision_brain' AND status = 'RUNNING'"
            " AND json_extract(payload_json, '$.brain_id') = ?", (brain["brain_id"],),
        )]
        return brain["brain_id"] if any(self._node_standing(node_id) == "ok" for node_id in nodes) else None

    def lease_node(self, lease_id: str) -> str | None:
        row = self.storage.query_one("SELECT node_id FROM leases WHERE lease_id = ?", (lease_id,))
        return row["node_id"] if row else None

    def node_has_attempt(self, node_id: str, *, project_id: str, task_id: str, attempt_no: int) -> bool:
        return self.storage.query_one(
            "SELECT 1 FROM leases l JOIN tasks t ON t.task_id = l.task_id"
            " WHERE l.node_id = ? AND l.task_id = ? AND l.attempt_no = ? AND t.project_id = ?",
            (node_id, task_id, attempt_no, project_id),
        ) is not None

    # --- computers that go away --------------------------------------------------------------------------------------

    def _start_node_states(self) -> None:
        self._started_at = time.time()
        self._nodes_online = self._nodes_seen_since(self._started_at - _WORKER_STALE_AFTER_SEC)

    def _nodes_seen_since(self, since: float) -> set[str]:
        return {row["node_id"] for row in self.storage.query_all(
            "SELECT node_id FROM worker_nodes WHERE status = 'ONLINE' AND last_seen_at >= ?", (since,))}

    def tell_nodes_gone(self, *, now_ts: float | None = None) -> None:
        """`worker.offline`, once, for each node that was online and has been silent for too long; `register_worker` tells
        when one comes. After a restart of this server they get the time to come back first."""
        now = time.time() if now_ts is None else now_ts
        if not self._nodes_online or now - self._started_at < _WORKER_STALE_AFTER_SEC:
            return
        self._tell_gone(sorted(self._nodes_online - self._nodes_seen_since(now - _WORKER_STALE_AFTER_SEC)), actor="watchdog")

    def node_away(self, node_id: str) -> None:
        """The computer says that it stops, so nobody waits for it to have been silent for long."""
        with self.storage.transaction() as conn:
            conn.execute("UPDATE worker_nodes SET status = 'OFFLINE' WHERE node_id = ?", (node_id,))
        self._tell_gone([node_id], actor="node")

    def _tell_gone(self, gone: list[str], *, actor: str) -> None:
        if not gone:
            return
        self._nodes_online.difference_update(gone)
        with self.storage.transaction() as conn:
            retired = {row["node_id"] for row in conn.execute("SELECT node_id FROM node_admin WHERE retired_at IS NOT NULL")}
            events = [
                self._emit_event(
                    conn=conn, event_type="worker.offline", severity="INFO", project_id="_system",
                    actor_kind="broker", actor_id=actor, summary=f"Worker node '{node_id}' is offline",
                    payload={"node_id": node_id},
                )
                for node_id in gone if node_id not in retired  # those were told as `node.retired`
            ]
        self._broadcast_events(events)
