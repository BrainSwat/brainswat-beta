"""Executors paid by use (DeepSeek): one whose account is empty gets no new work, like one whose quota is used up.

There is no reset to wait for. The Worker reads the balance again every few minutes, after a run and on the refresh
button; as soon as a reading shows money again, work goes on. A run that ends over the empty account pauses the executor
and puts its task back in the queue (at most `max_environment_retries` times); the next reading ends the pause.

A balance is the operator's own business: Studio shows it, a planner is told only `ok`, `low` or `empty`.
"""

from __future__ import annotations

from sqlite3 import Connection
from typing import Any

from ma_broker.scheduling.common import _parse_utc_dt
from ma_core.messages import msg

# How long a reading of "empty" keeps work away. The Worker reads every 5 minutes, so an older one means that reading
# fails: the account may have been topped up since, and a run finds out.
EMPTY_COUNTS_SEC = 15 * 60
# In the words of every failure over an empty account (`dsh.balance` in ma_core/messages.py, `CLI_NO_BALANCE` in
# ma_worker/adapters/base.py): what a pause or a stopped planner is recognised by.
NO_BALANCE = "no balance left"


def _balance(executor: dict[str, Any] | None) -> dict[str, Any]:
    return ((executor or {}).get("account") or {}).get("balance") or {}


def out_of_balance(account: dict[str, Any] | None, now_ts: float) -> bool:
    balance = (account or {}).get("balance") or {}
    read = _parse_utc_dt(balance.get("read_at"))
    return balance.get("state") == "empty" and read is not None and now_ts - read.timestamp() < EMPTY_COUNTS_SEC


def without_amounts(executor: dict[str, Any]) -> dict[str, Any]:
    """The executor as a planner may see it."""
    balance = _balance(executor)
    if not balance:
        return executor
    known = {key: value for key, value in balance.items() if key != "amounts"}
    return {**executor, "account": {**executor["account"], "balance": known}}


class BalanceMixin:
    def list_workers_for_brain(self, include_offline: bool = False) -> list[dict[str, Any]]:
        return [
            {**worker, "executors": [without_amounts(executor) for executor in worker["executors"]]}
            for worker in self.list_workers(include_offline=include_offline)
        ]

    def _take_balances_in_tx(
        self, conn: Connection, node_id: str, registration: dict[str, Any], previous: dict[str, Any] | None,
        events: list[dict[str, Any]],
    ) -> None:
        """Compare a Worker's new registration with its last one. A Worker that has just started has read nothing yet:
        the last reading stays, with its time, so that a restart neither blanks the card nor forgets that it was empty."""
        before = {executor.get("agent_id"): executor for executor in (previous or {}).get("executors") or []}
        executors = []
        for executor in registration["executors"]:
            last = before.get(executor["agent_id"])
            if _balance(last) and "account" not in executor and last["executor_type"] == executor["executor_type"]:
                executor = {**executor, "account": last["account"]}
            executors.append(executor)
            self._balance_was_read_in_tx(conn, node_id, last, executor, events)
        registration["executors"] = executors

    def _balance_was_read_in_tx(
        self, conn: Connection, node_id: str, before: dict[str, Any] | None, after: dict[str, Any],
        events: list[dict[str, Any]],
    ) -> None:
        """End a pause over an empty account: from here on the reading decides. While it says empty no work goes out, and
        with money again the queued tasks and a planner that stopped go on. The pause stays when two readings in a row
        show money: DeepSeek then refuses an account that is not empty, and task after task would run into that."""
        was, now = (_balance(executor).get("state") for executor in (before, after))
        if now is None or (was in ("ok", "low") and now in ("ok", "low")):
            return
        agent_id = after["agent_id"]
        resumed = conn.execute(
            "DELETE FROM executor_recovery WHERE node_id = ? AND agent_id = ? AND paused_at IS NOT NULL"
            " AND instr(paused_reason, ?) > 0",
            (node_id, agent_id, NO_BALANCE),
        )
        if resumed.rowcount:
            events.append(self._emit_event(
                conn=conn, event_type="executor.resumed", severity="INFO", project_id="_global",
                actor_kind="broker", actor_id="broker",
                summary=f"Executor '{agent_id}' on '{node_id}' is no longer paused: "
                + ("its account is empty and it waits for a top-up" if now == "empty" else "its account has a balance again"),
                payload={"node_id": node_id, "agent_id": agent_id},
            ))
        if now != "empty":
            self._retry_stopped_brains_in_tx(conn, node_id, agent_id, why=msg("brain.retry_balance"), stopped_over=NO_BALANCE)
