"""B65 step 1: notice a managed Claude background Brain that stopped waiting for events, and wake it by hand.

A `claude --bg` Brain loops on `await_events`. When one of its turns ends without a new `await_events` call (an API
error mid-response, a used-up quota), the process stays alive, the Worker keeps reporting RUNNING, and nobody handles
the Brain's work. The Broker records each `await_events` call (`last_await_at`) and the watchdog sweep marks a Brain
stalled (`stalled_since`) when:

- its managed driver is a Claude background session reported RUNNING,
- it has not called `await_events` for `brain_stall_sec` (counted from its last start or wake if that is later), and
- work is waiting for it: an operator message it has not answered, an actionable event after its last await, or a
  run it owns that is ACTIVE with zero tasks for longer than `brain_stall_sec`.

The operator sees a `brain_stalled` inbox item and can wake the Brain: the Worker stops the background session and
resumes the same session (`--resume`) with a short wake prompt. A wake counts toward the supervisor's restart cap and
is refused while an interactive session drives the Brain.

Step 2: the watchdog also wakes a stalled Brain once by itself, through the same `wake_brain` path (same resume,
restart cap and interactive refusal), and emits `brain.wakeup_started` for the operator (not actionable for the
Brain). One stall episode lasts until the Brain calls `await_events` again (`stall_woken_at` marks a wake already
sent, by the watchdog or the operator); within it there is no second automatic wake, and the inbox item stays. When
the Worker reports that the session's last message is a provider usage limit (`quota_detail`, `quota_resume_at`),
the item says `reason="quota"` with `resume_at`, and the automatic wake waits until that time (never without one).

A Brain that runs turn by turn (`brain_turns.py`) stops when its breaker opens. It gets the same item, with the reason
`stopped`, `limit` or `sign_in` and the CLI's own words, and the same wake: exactly one more turn, never an automatic one.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from sqlite3 import Connection
from typing import Any

from ma_broker.scheduling.brain_turns import INTERACTIVE_HEARTBEAT_SEC, stopped_reason
from ma_broker.scheduling.common import StateConflictError
from ma_broker.scheduling.inbox import _action, _q
from ma_core.config import utc_now_iso
from ma_core.messages import columns, msg


BRAIN_STALL_SEC = 600.0
# The Worker's supervisor enforces the same cap (`ma_worker.brain_supervisor`); a test pins them equal.
BRAIN_RESTART_WINDOW_SEC = 3600
BRAIN_MAX_RESTARTS = 3


def brain_stall_sec_from_env() -> float:
    raw = os.environ.get("MA_BRAIN_STALL_SEC", "").strip()
    try:
        value = float(raw) if raw else BRAIN_STALL_SEC
    except ValueError:
        return BRAIN_STALL_SEC
    return value if value > 0 else BRAIN_STALL_SEC


def epoch_iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _iso_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _brain_quota(quota: Any) -> tuple[str | None, float | None]:
    """(quota_detail, quota_resume_at) from a Worker's `quota` report: None, or {"detail", "resets_at"}."""
    if quota is None:
        return None, None
    if not isinstance(quota, dict) or not isinstance(quota.get("detail"), str) or not quota["detail"].strip():
        raise ValueError("Invalid Brain quota report")
    resets_at = quota.get("resets_at")
    resume_at = _iso_epoch(resets_at) if isinstance(resets_at, str) else None
    if resets_at is not None and resume_at is None:
        raise ValueError("Invalid Brain quota reset time")
    return quota["detail"].strip()[:200], resume_at


class BrainStallMixin:
    brain_stall_sec: float = BRAIN_STALL_SEC

    def record_brain_await(self, brain_id: str, *, last_event_seq: int | None = None) -> None:
        """An `await_events` call started (no cursor) or returned (with the cursor it scanned up to)."""
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute(
                """UPDATE brains SET last_await_at = ?, stalled_since = NULL, stall_woken_at = NULL,
                   last_await_seq = CASE WHEN ? IS NULL THEN last_await_seq
                                         ELSE MAX(COALESCE(last_await_seq, 0), ?) END
                   WHERE brain_id = ?""",
                (time.time(), last_event_seq, last_event_seq, brain_id),
            )
            if last_event_seq is None:
                self._complete_brain_runs_in_tx(conn, brain_id, events)
        for event in events:
            self._broadcast_events([event], event["project_id"])

    # --- detection ---------------------------------------------------------------------------------------------

    def _brain_stall_pending(self, conn: Connection, brain: dict[str, Any], now_ts: float) -> dict[str, Any] | None:
        """The first piece of work waiting for the Brain, as {"kind", "project_id", "run_id"}, or None."""
        brain_id = brain["brain_id"]
        project_ids = self.storage.loads(brain["project_ids_json"], []) or []
        # An operator message with no Brain message after it in the same thread (F54 conversation, else run).
        message = conn.execute(
            """
            SELECT m.project_id, m.run_id FROM brain_messages m
            WHERE m.brain_id = ? AND m.direction = 'to_brain' AND NOT EXISTS (
                SELECT 1 FROM brain_messages r
                WHERE r.brain_id = m.brain_id AND r.project_id = m.project_id
                  AND r.conversation_id IS m.conversation_id
                  AND (m.conversation_id IS NOT NULL OR r.run_id IS m.run_id)
                  AND r.direction = 'from_brain' AND (r.created_at, r.rowid) > (m.created_at, m.rowid)
            )
            ORDER BY m.created_at, m.rowid LIMIT 1
            """,
            (brain_id,),
        ).fetchone()
        if message is not None and message["project_id"] in project_ids:
            return {"kind": "operator_message", "project_id": message["project_id"], "run_id": message["run_id"]}
        upto = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
        backlog = self._brain_turn_backlog(conn, {**brain, "turn_seq": brain["last_await_seq"] or 0}, upto)
        if backlog:
            evt = backlog[0]
            return {"kind": "event", "project_id": evt.get("project_id"), "run_id": evt.get("run_id")}
        for run in conn.execute(
            """
            SELECT r.run_id, r.project_id, r.started_at FROM runs r
            WHERE r.owner_brain_id = ? AND r.status = 'ACTIVE' AND r.archived_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.run_id = r.run_id)
            ORDER BY r.started_at
            """,
            (brain_id,),
        ).fetchall():
            started = _iso_epoch(run["started_at"])
            if run["project_id"] in project_ids and started is not None and now_ts - started > self.brain_stall_sec:
                return {"kind": "empty_run", "project_id": run["project_id"], "run_id": run["run_id"]}
        return None

    def _brain_is_stalled(self, conn: Connection, brain: dict[str, Any], now_ts: float) -> dict[str, Any] | None:
        if not brain["managed"] or brain["turn_executor"] or brain["revoked_at"] or brain["driver_state"] != "RUNNING":
            return None
        if self.brain_awaiting[brain["brain_id"]]:
            return None
        reference = max(brain["last_await_at"] or 0.0, brain["last_wake_at"] or 0.0)
        if not reference or now_ts - reference <= self.brain_stall_sec:
            return None
        return self._brain_stall_pending(conn, brain, now_ts)

    @staticmethod
    def _brain_stall_woken(brain: dict[str, Any]) -> bool:
        """A stall episode in which a wake was already sent: it stays open until the Brain awaits again."""
        return (
            brain["stalled_since"] is not None and brain["stall_woken_at"] is not None
            and bool(brain["managed"]) and not brain["turn_executor"] and not brain["revoked_at"]
        )

    @staticmethod
    def _brain_auto_wake_due(brain: dict[str, Any], now_ts: float) -> bool:
        if brain["stall_woken_at"] is not None:
            return False  # one wake per episode
        if brain["quota_detail"]:
            # A provider limit: wake at its reset time, and never blindly when the reset time is unknown.
            return brain["quota_resume_at"] is not None and now_ts >= brain["quota_resume_at"]
        return True

    def detect_stalled_brains(self, now_ts: float | None = None) -> list[str]:
        """Watchdog sweep: set or clear `stalled_since` on every Brain, wake each newly stalled Brain once (B65 step 2),
        and return the IDs of stalled Brains."""
        now = time.time() if now_ts is None else now_ts
        stalled: list[str] = []
        due: list[tuple[str, dict[str, Any]]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute("SELECT * FROM brains").fetchall():
                brain = dict(row)
                pending = self._brain_is_stalled(conn, brain, now)
                if pending is not None or self._brain_stall_woken(brain):
                    stalled.append(brain["brain_id"])
                    if brain["stalled_since"] is None:
                        conn.execute("UPDATE brains SET stalled_since = ? WHERE brain_id = ?", (now, brain["brain_id"]))
                    if pending is not None and self._brain_auto_wake_due(brain, now):
                        due.append((brain["brain_id"], pending))
                elif brain["stalled_since"] is not None:
                    conn.execute("UPDATE brains SET stalled_since = NULL WHERE brain_id = ?", (brain["brain_id"],))
        for brain_id, pending in due:
            try:
                self.wake_brain(brain_id, now_ts=now, automatic=pending)
            except (LookupError, StateConflictError):
                # Refused like a manual wake would be (an interactive session, the restart cap, a start in progress):
                # the item stays for the operator and a later sweep tries again.
                continue
        return stalled

    def _inbox_brain_stalled_items(
        self, project_id: str, runs: dict[str, Any], now: float,
    ) -> list[dict[str, Any]]:
        """One `brain_stalled` item per stalled Brain that serves this project, while work is still waiting, and one per
        Brain whose turns are stopped: it takes nothing up until the operator wakes it."""
        out: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            for brain in map(dict, conn.execute(
                "SELECT * FROM brains WHERE turn_executor IS NOT NULL AND driver_state = 'CIRCUIT_OPEN'"
                " AND revoked_at IS NULL ORDER BY brain_id",
            ).fetchall()):
                stopped = stopped_reason(brain)
                if stopped is None or project_id not in (self.storage.loads(brain["project_ids_json"], []) or []):
                    continue
                at = epoch_iso(brain["turn_finished_at"])
                out.append({
                    "kind": "brain_stalled", "run_id": None, "task_id": None, "brain_id": brain["brain_id"],
                    "reason": "sign_in" if stopped["sign_in"] else "limit" if stopped["limit"] else "stopped",
                    "paused_reason": stopped["reason"], "resume_at": None, "last_await_at": at, "sort_at": at,
                    "action": {"kind": "wake_brain", "brain_id": brain["brain_id"]},
                    "actions": [_action("wake_brain", "POST", f"/api/live/brains/{_q(brain['brain_id'])}/wake")],
                })
            rows = conn.execute(
                "SELECT * FROM brains WHERE stalled_since IS NOT NULL AND revoked_at IS NULL ORDER BY brain_id",
            ).fetchall()
            for row in rows:
                brain = dict(row)
                if project_id not in (self.storage.loads(brain["project_ids_json"], []) or []):
                    continue
                pending = self._brain_is_stalled(conn, brain, now)
                if pending is None and self._brain_stall_woken(brain):
                    # Woken in this episode but not back in its loop yet: the item stays until it awaits again.
                    pending = self._brain_stall_pending(conn, brain, now) or {"project_id": None, "run_id": None}
                if pending is None:
                    continue
                run_id = pending["run_id"] if pending["project_id"] == project_id else None
                brain_id = brain["brain_id"]
                quota = bool(brain["quota_detail"])
                out.append({
                    "kind": "brain_stalled", "run_id": run_id if run_id in runs else None, "task_id": None,
                    "brain_id": brain_id, "reason": "quota" if quota else "idle",
                    "resume_at": epoch_iso(brain["quota_resume_at"]) if quota else None,
                    "last_await_at": epoch_iso(brain["last_await_at"]),
                    "action": {"kind": "wake_brain", "brain_id": brain_id},
                    "sort_at": epoch_iso(brain["stalled_since"]),
                    "actions": [_action("wake_brain", "POST", f"/api/live/brains/{_q(brain_id)}/wake")],
                })
        return out

    # --- manual wake -------------------------------------------------------------------------------------------

    def wake_brain(
        self, brain_id: str, now_ts: float | None = None, *, automatic: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Stop and resume a managed Claude background Brain's session with a wake prompt (one restart).

        A Brain that runs turn by turn and has stopped, or waits before its next try, gets one more turn at once.

        `automatic` is the pending work when the watchdog wakes the Brain: the stall episode then stays open (the
        inbox item remains until the Brain awaits again) and the operator gets a `brain.wakeup_started` event.
        """
        now = time.time() if now_ts is None else now_ts
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM brains WHERE brain_id = ?", (brain_id,)).fetchone()
            if row is None or row["revoked_at"]:
                raise LookupError(f"Brain '{brain_id}' not found")
            brain = dict(row)
            if brain["managed"] and brain["turn_executor"]:
                if brain["driver_state"] not in ("CIRCUIT_OPEN", "FAILED"):
                    raise StateConflictError(f"Brain '{brain_id}' has not stopped; nothing to wake")
                self._one_more_turn_in_tx(conn, brain_id, msg("brain.retry_operator"))
                return {"kind": "brain_turns", "brain_id": brain_id, "node_id": brain["managed_node_id"],
                        "status": "IDLE", "driver_state": "IDLE"}
            if not brain["managed"] or not brain["driver_diag_id"]:
                raise StateConflictError(f"Brain '{brain_id}' is not a managed Claude background session; nothing to wake")
            if not brain["session_id"]:
                raise StateConflictError(f"Brain '{brain_id}' has no recorded session to resume; restart it instead")
            seen = brain["last_seen_at"]
            if brain["driver_state"] == "INTERACTIVE_CONFLICT" or self.brain_awaiting[brain_id] or (
                seen is not None and now - seen <= INTERACTIVE_HEARTBEAT_SEC
            ):
                raise StateConflictError(
                    f"An interactive session is driving Brain '{brain_id}' (it called the Broker recently); "
                    "it is not woken"
                )
            if brain["driver_state"] in ("STARTING", "STOPPING"):
                raise StateConflictError(f"Brain '{brain_id}' is already starting or stopping")
            previous = self.get_diagnostic(brain["driver_diag_id"])
            previous_payload = (previous or {}).get("payload") or {}
            previous_result = (previous or {}).get("result") or {}
            attempts = [
                stamp for stamp in previous_result.get("restart_attempts", previous_payload.get("restart_attempts", []))
                if isinstance(stamp, (int, float)) and stamp > now - BRAIN_RESTART_WINDOW_SEC
            ]
            if len(attempts) >= BRAIN_MAX_RESTARTS:
                raise StateConflictError(
                    f"Brain '{brain_id}' was restarted {len(attempts)} times in the last hour "
                    f"(at most {BRAIN_MAX_RESTARTS}); try again after {epoch_iso(min(attempts) + BRAIN_RESTART_WINDOW_SEC)}"
                )
            activation = self._brain_activation(brain_id) or {}
            settings = self.storage.loads(activation.get("payload_json"), {}) or {}
            payload = {
                "action": "wake", "brain_id": brain_id, "workdir": brain["managed_workdir"],
                "broker_url": previous_payload.get("broker_url") or settings.get("broker_url"),
                "session_id": brain["session_id"], "short_id": brain["short_id"], "restart_attempts": attempts,
            }
            now_iso = utc_now_iso()
            if previous and previous["status"] == "PENDING":
                conn.execute(
                    "UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE diag_id = ?",
                    (now_iso, previous["diag_id"]),
                )
            agent_id = activation.get("agent_id") or brain_id
            node_id = brain["managed_node_id"]
            diag = self._insert_node_diagnostic(conn, node_id, "brain_session", agent_id, payload, now_iso)
            conn.execute(
                """UPDATE brains SET driver_diag_id = ?, driver_state = 'STARTING', driver_detail = ?,
                   driver_detail_i18n = ?, driver_updated_at = ?, last_wake_at = ?, stall_woken_at = ?,
                   stalled_since = CASE WHEN ? THEN stalled_since ELSE NULL END WHERE brain_id = ?""",
                (diag["diag_id"], *columns(msg("brain.waking_auto" if automatic is not None else "brain.waking")),
                 now_iso, now, now, automatic is not None, brain_id),
            )
            if automatic is not None:
                quota = bool(brain["quota_detail"])
                project_ids = self.storage.loads(brain["project_ids_json"], []) or []
                events.append(self._emit_event(
                    conn=conn, event_type="brain.wakeup_started", severity="WARN",
                    project_id=automatic.get("project_id") or (project_ids[0] if project_ids else "_global"),
                    run_id=automatic.get("run_id"), actor_kind="broker", actor_id="brain_watchdog",
                    summary=(
                        f"Brain '{brain_id}' stopped calling await_events"
                        + (" after a provider usage limit" if quota else "")
                        + "; it was woken automatically"
                    ),
                    payload={
                        "brain_id": brain_id, "diag_id": diag["diag_id"], "automatic": True,
                        "reason": "quota" if quota else "idle", "resume_at": epoch_iso(brain["quota_resume_at"]),
                        "stall_kind": automatic.get("kind"),
                    },
                ))
        self._broadcast_events(events)
        self._push_worker_signal(node_id, {"type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": diag["kind"]})
        return diag
