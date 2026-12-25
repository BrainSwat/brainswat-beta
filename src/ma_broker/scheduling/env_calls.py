"""What this server asks of the computer that connects to an Env: a check, or a command relayed for an agent that runs
on another computer. Both travel as a node diagnostic (`probe_env`, `exec_env`).

A relayed command runs at most once:
- it is handed to a Worker once and never again (`get_worker_runtime_config` leaves a RUNNING one alone);
- whoever asked follows it (`_follow`). Not taken in time, or nobody waits any more: it is withdrawn in one statement
  that finds it PENDING or does nothing, so it cannot run later. Taken: it is waited for to its end, which is bounded;
- with a restart of the server the followers are gone: what was not taken is withdrawn at the start
  (`_start_env_calls`), and what was taken is ended by the watchdog (`end_lost_env_commands`).

What the command printed goes from the Worker's answer to the follower in memory and never into SQLite (invariant 4).

The Env's lock (`env_locks.py`): the diagnostic is noted on the hold it was asked under (`env_locks.relay_diag`) in the
same transaction, and the hold stays for as long as the diagnostic is open, whatever becomes of the agent.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ma_core.config import utc_now_iso
from ma_worker.env_remote import ENV_CHECK_SEC, RELAY_MAX_COMMAND_SEC, RELAY_PICKUP_SEC, relay_command_sec, relay_run_sec

from ma_broker.scheduling.common import PolicyViolationError, StateConflictError

# How Studio stores "the computer this server runs on" (the workbench, the classic view).
ENV_HERE = ("", "broker-local")
_POLL_SEC = 0.2
_KEPT_OF_A_COMMAND = (
    "ok", "env_id", "env_name", "permission", "exit_code", "duration_ms", "processes_ended", "note", "error", "ran",
)


def _ended(ran: str, summary: str) -> dict[str, Any]:
    return {"status": "FAILED", "ran": ran, "summary": summary, "checks": []}


_WITHDRAWN = _ended("no", "Withdrawn before a Worker took it: it was not run")
_LOST = _ended("maybe", "No result; it may have run")
_UNCHECKED = _ended("maybe", "No answer in time")


@dataclass
class EnvAnswer:
    """`ran`: "yes" with the Worker's result; "no": certain that nothing was run and nothing will be; "maybe"."""

    ran: str
    passed: bool = False
    result: dict[str, Any] = field(default_factory=dict)

    def part(self, name: str) -> dict[str, Any]:
        """`probe` or `exec_result` of the Worker's report; empty when the Worker could not do it at all."""
        checks = self.result.get("checks") or []
        found = checks[0].get(name) if checks and isinstance(checks[0], dict) else None
        return found if isinstance(found, dict) else {}


def without_output(result: dict[str, Any]) -> dict[str, Any]:
    """What is kept of a command's result: how it ended, not what it printed. A list of what stays, since a Worker of
    another version may send more."""

    def short(source: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
        return {
            name: value[:500] if isinstance(value, str) else value for name in names
            if isinstance(value := source.get(name), (str, int, float, bool))
        }

    checks = []
    for check in result.get("checks") or []:
        if isinstance(check, dict):
            kept = short(check, ("name", "passed", "detail"))
            if isinstance(check.get("exec_result"), dict):
                kept["exec_result"] = short(check["exec_result"], _KEPT_OF_A_COMMAND)
            checks.append(kept)
    return {**short(result, ("status", "ran", "duration_ms", "summary")), "checks": checks[:5]}


class EnvCallsMixin:
    # Set by the server: the node of the Worker inside it, None while there is none.
    embedded_node_id: Callable[[], str | None] = staticmethod(lambda: None)

    def _start_env_calls(self) -> None:
        self._env_answers: dict[str, EnvAnswer | None] = {}  # commands somebody waits for, and their results
        self._env_followers: set[asyncio.Task[EnvAnswer]] = set()
        now_iso = utc_now_iso()
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE node_diagnostics SET status = 'FAILED', result_json = ?, finished_at = ?"
                " WHERE kind = 'exec_env' AND status = 'PENDING'", (self.storage.dumps(_WITHDRAWN), now_iso),
            )
            # Versions before this one kept what a command printed.
            for row in conn.execute(
                "SELECT diag_id, result_json FROM node_diagnostics WHERE kind = 'exec_env' AND result_json LIKE '%\"stdout\"%'",
            ).fetchall():
                conn.execute(
                    "UPDATE node_diagnostics SET result_json = ? WHERE diag_id = ?",
                    (self.storage.dumps(without_output(self.storage.loads(row["result_json"], {}))), row["diag_id"]),
                )

    # --- where an Env is, and who may use it --------------------------------------------------------------------------

    def env_node_id(self, binding: Any) -> str | None:
        """The node that connects to an Env, from what its card stores; None: this server's own Worker, and there is none."""
        node_id = str(binding or "").strip()
        return self.embedded_node_id() if node_id in ENV_HERE else node_id

    def _env_with_its_node(self, env: dict[str, Any]) -> dict[str, Any]:
        """The Env as a Worker needs it: "this computer" means something else there, so the node is named."""
        return {**env, "worker_node_id": self.env_node_id(env.get("worker_node_id")) or env.get("worker_node_id") or ""}

    def env_of_lease(self, lease: dict[str, Any], env_id: str) -> dict[str, Any]:
        """The Env as the lease's agent holds it, `permission` included, in the current policy of the lease's project."""
        row = self.storage.query_one(
            "SELECT t.project_id, p.policy_json FROM tasks t LEFT JOIN topology_policies p ON p.project_id = t.project_id"
            " WHERE t.task_id = ?", (lease["task_id"],),
        ) or {}
        policy = self.storage.loads(row.get("policy_json"), {}) or {}
        for env in (policy.get("agent_envs") or {}).get(lease["agent_id"]) or []:
            if isinstance(env, dict) and env_id and env.get("id") == env_id and env.get("permission") in ("exec", "inspect-only"):
                return env
        raise PolicyViolationError(
            f"Agent '{lease['agent_id']}' may not use env '{env_id}' in project '{row.get('project_id')}'"
        )

    # --- asking -------------------------------------------------------------------------------------------------------

    def queue_env_call(
        self, *, node_id: str, kind: str, payload: dict[str, Any], hold: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """Queue it for the node. `hold`: the ID and the lease of the lock it runs under. Raises when that lease does
        not hold this Env's lock under this ID now, or has already used it: one hold is for one command."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            diag = self._insert_node_diagnostic(conn, node_id, kind, None, payload, utc_now_iso())
            if hold is not None and not conn.execute(
                "UPDATE env_locks SET relay_diag = ? WHERE hold_id = ? AND lease_id = ? AND env_id = ?"
                " AND state = 'HELD' AND expires_at >= ? AND relay_diag IS NULL",
                (diag["diag_id"], *hold, payload["env"]["id"], time.time()),
            ).rowcount:
                raise StateConflictError(f"This task does not hold the lock of env '{payload['env']['id']}'")
        if kind == "exec_env":
            self._env_answers[diag["diag_id"]] = None
        self._push_worker_signal(node_id, {"type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": kind})
        return diag

    def _end_env_call(self, diag_id: str, found: str, result: dict[str, Any]) -> bool:
        """End it if it still is in the state `found`; one statement, so a Worker takes it before this or never."""
        with self.storage.transaction() as conn:
            return bool(conn.execute(
                "UPDATE node_diagnostics SET status = 'FAILED', result_json = ?, finished_at = ?"
                " WHERE diag_id = ? AND status = ?", (self.storage.dumps(result), utc_now_iso(), diag_id, found),
            ).rowcount)

    async def _follow(
        self, diag_id: str, *, wait_sec: float, run_sec: float | None, left: asyncio.Event,
        gone: Callable[[], Awaitable[bool]] | None,
    ) -> EnvAnswer:
        clock = asyncio.get_running_loop().time
        limit, taken = clock() + wait_sec, False
        try:
            while True:
                row = self.storage.query_one("SELECT status, result_json FROM node_diagnostics WHERE diag_id = ?", (diag_id,))
                status = row["status"] if row else "FAILED"
                if status == "PENDING":
                    if (clock() >= limit or left.is_set() or (gone is not None and await gone())) and self._end_env_call(
                        diag_id, "PENDING", _WITHDRAWN,
                    ):
                        return EnvAnswer("no")
                elif status == "RUNNING":
                    if not taken and run_sec is not None:
                        limit = clock() + run_sec
                    taken = True
                    if clock() >= limit and self._end_env_call(
                        diag_id, "RUNNING", _LOST if run_sec is not None else _UNCHECKED,
                    ):
                        return EnvAnswer("maybe")
                else:
                    if (answer := self._env_answers.get(diag_id)) is not None:
                        return answer
                    result = self.storage.loads(row["result_json"], {}) if row else {}
                    return EnvAnswer(result.get("ran") or ("maybe" if run_sec is not None else "yes"), status == "PASSED", result)
                await asyncio.sleep(_POLL_SEC)
        finally:
            self._env_answers.pop(diag_id, None)

    async def ask_env_node(
        self, *, node_id: str, kind: str, payload: dict[str, Any], wait_sec: float, run_sec: float | None = None,
        hold: tuple[str, str] | None = None, gone: Callable[[], Awaitable[bool]] | None = None,
    ) -> EnvAnswer:
        """Ask the node and wait. `wait_sec` bounds the whole call or, with `run_sec`, the time until a Worker takes it;
        `run_sec` then bounds the rest. `gone` tells that the one who asked is not there any more."""
        diag = self.queue_env_call(node_id=node_id, kind=kind, payload=payload, hold=hold)
        left = asyncio.Event()
        # A task of its own: a request that is cut off must not leave the command without a follower.
        follower = asyncio.create_task(self._follow(diag["diag_id"], wait_sec=wait_sec, run_sec=run_sec, left=left, gone=gone))
        self._env_followers.add(follower)
        follower.add_done_callback(self._env_followers.discard)
        try:
            return await asyncio.shield(follower)
        except asyncio.CancelledError:
            left.set()
            raise

    async def probe_env_on_node(
        self, *, node_id: str, env: dict[str, Any], timeout_sec: float, gone: Callable[[], Awaitable[bool]] | None = None,
    ) -> EnvAnswer:
        return await self.ask_env_node(node_id=node_id, kind="probe_env", payload={"env": env}, wait_sec=timeout_sec, gone=gone)

    async def agent_probe(
        self, *, node_id: str, env: dict[str, Any], timeout_sec: float = ENV_CHECK_SEC,
        gone: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]:
        """A check for an agent: the English detail only (the message is for Studio, F39)."""
        answer = await self.probe_env_on_node(node_id=node_id, env=env, timeout_sec=timeout_sec, gone=gone)
        if own := answer.part("probe"):
            return {**{k: v for k, v in own.items() if k != "detail_i18n"}, "ok": answer.passed, "executed_via": node_id}
        return {"ok": False, "env_id": env.get("id") or "", "executed_via": node_id, "error": (
            f"The Env could not be checked now: node '{node_id}', which connects to it, "
            + (f"refused: {answer.result.get('summary')}" if answer.ran == "yes" else f"did not answer within {timeout_sec:g}s")
        )}

    async def run_on_env_node(
        self, *, node_id: str, env: dict[str, Any], command: str, permission: str, timeout_sec: Any,
        hold: tuple[str, str] | None = None, gone: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]:
        """Run the command there and return the answer for the agent: the command's own result, or `ok` false with
        `ran` "no" or "maybe" and a sentence that says the same."""
        command_sec = relay_command_sec(timeout_sec)
        answer = await self.ask_env_node(
            node_id=node_id, kind="exec_env", hold=hold, gone=gone,
            payload={"env": env, "command": command, "permission": permission, "timeout_sec": command_sec},
            wait_sec=RELAY_PICKUP_SEC, run_sec=relay_run_sec(command_sec),
        )
        if own := answer.part("exec_result"):
            return {**own, "executed_via": node_id}
        failed = {"ok": False, "env_id": env.get("id") or "", "executed_via": node_id}
        if answer.ran == "no":
            return {**failed, "ran": "no", "error": (
                f"The command was not run and will not be: node '{node_id}', which connects to this Env, did not take it "
                f"within {RELAY_PICKUP_SEC}s."
            )}
        if refusal := answer.result.get("refusal"):
            why = refusal.get("reason") if isinstance(refusal, dict) else refusal
            return {**failed, "ran": "no", "error": f"The command was not run: node '{node_id}' refused it: {why}"}
        checks = [check for check in answer.result.get("checks") or [] if isinstance(check, dict)]
        why = str(checks[0].get("detail") or "")[:300] if checks else ""
        return {**failed, "ran": "maybe", "error": (
            f"The command may have run, and may still be running: node '{node_id}' took it, but sent no result"
            + (f" ({why})" if why else "") + ". Check the Env before you run it again."
        )}

    # --- the Worker's side of it --------------------------------------------------------------------------------------

    def _take_env_answer(self, diag_id: str, passed: bool, result: dict[str, Any]) -> dict[str, Any]:
        """A command's result has come: give it to whoever waits, and return what may be stored."""
        if diag_id in self._env_answers:
            self._env_answers[diag_id] = EnvAnswer("yes", passed, result)
        return without_output(result)

    def end_lost_env_commands(self, *, now_ts: float | None = None) -> int:
        """Watchdog for a command nobody follows any more: one that was not taken is withdrawn, and one that was taken
        and must long be over is ended."""
        now = time.time() if now_ts is None else now_ts
        asked_before = datetime.fromtimestamp(now - 2 * RELAY_PICKUP_SEC, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        end = "UPDATE node_diagnostics SET status = 'FAILED', result_json = ?, finished_at = ? WHERE kind = 'exec_env' AND "
        with self.storage.transaction() as conn:
            return conn.execute(
                end + "status = 'PENDING' AND created_at < ?", (self.storage.dumps(_WITHDRAWN), utc_now_iso(), asked_before),
            ).rowcount + conn.execute(
                end + "status = 'RUNNING' AND COALESCE(dispatched_at, 0) < ?",
                (self.storage.dumps(_LOST), utc_now_iso(), now - relay_run_sec(RELAY_MAX_COMMAND_SEC) - 5),
            ).rowcount
