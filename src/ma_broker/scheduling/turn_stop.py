"""F86: the operator stops a planner's running turn.

A stop is asked for, not done here: the turn keeps the Brain's lease until its Worker says that the CLI has ended, or a
second one could start on the same session beside it. The request stands in the turn's payload (`stop_requested_at`), the
Worker reads it with its next poll (`stopped_turns`), ends the process tree and reports what the turn had said so far. A
turn that was never handed out ends at once. However a turn ends after the request (the Worker's report, its restart, the
lease that ran out), it ends as stopped: no failure is counted, nothing is tried again, and what it was started for is
done with. Only a turn that had finished by itself in the same moment counts as finished.

One stop ends one turn. A turn belongs to one conversation, so another conversation of the same planner goes on. A turn
outside conversations may be about several runs; stopping one of them ends it only when it is about that run alone.
"""

from __future__ import annotations

import time
from sqlite3 import Connection
from typing import Any

from ma_broker.scheduling.common import event_decision_fields
from ma_broker.scheduling.dispatch import _WORKER_STALE_AFTER_SEC
from ma_broker.scheduling.lifecycle import OPEN_RUN_STATUSES
from ma_core.config import utc_now_iso
from ma_core.messages import msg

TURN_STOP_CAPABILITY = "brain.turn_stop"
TURN_STOPPED = "brain.turn_stopped"
# How many stops the next turn of a conversation is told about.
STOPS_KEPT = 5


class TurnStopMixin:
    def stop_conversation_turn(self, conversation_id: str, now_ts: float | None = None) -> dict[str, Any]:
        """End the planner's current answer in this conversation, and nothing else. `state` says what became of it:

        `stopping`: its Worker ends it now. `stopped`: it had not begun. `away`: its computer is not there; it ends when
        that is back. `too_old`: its Worker cannot, so it goes on to its end. `own_session`: the planner is a session the
        operator runs. `idle`: nothing runs here (any more)."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._require_conversation_in_tx(conn, conversation_id, open_only=False)
            state, events, node_id = self._stop_turn_in_tx(
                conn, time.time() if now_ts is None else now_ts, conversation_id=conversation_id, brain_id=row["brain_id"],
            )
        self._after_turn_stop(events, node_id, row["project_id"])
        return {"conversation_id": conversation_id, "state": state}

    def _after_turn_stop(self, events: list[dict[str, Any]], node_id: str | None, project_id: str) -> None:
        self._broadcast_events(events, project_id)
        self._tell_pages("brain.steps", project_id)
        if node_id:
            self._push_worker_signal(node_id, {"type": "brain.turn_stop"})

    def _stop_turn_in_tx(
        self, conn: Connection, now_ts: float, *, conversation_id: str | None, brain_id: str | None, run_id: str | None = None,
    ) -> tuple[str, list[dict[str, Any]], str | None]:
        """What became of the turn (as in `stop_conversation_turn`, or `other_work`), the events, and the node to wake."""
        if conversation_id is not None:
            row = conn.execute(
                "SELECT * FROM brains WHERE turn_conversation_id = ? AND lease_holder IS NOT NULL", (conversation_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM brains WHERE brain_id = ? AND lease_holder IS NOT NULL AND turn_conversation_id IS NULL",
                (brain_id,),
            ).fetchone()
        if row is None:
            own = conn.execute("SELECT * FROM brains WHERE brain_id = ?", (brain_id,)).fetchone()
            alive = own is not None and own["revoked_at"] is None and self._brain_interactive_alive(dict(own), now_ts)
            return ("own_session" if alive else "idle"), [], None
        brain = dict(row)
        diag = conn.execute(
            "SELECT d.diag_id, d.node_id, d.status, d.payload_json, w.status AS node_status, w.last_seen_at, w.registration_json"
            " FROM node_diagnostics d LEFT JOIN worker_nodes w ON w.node_id = d.node_id WHERE d.diag_id = ?",
            (brain["lease_holder"],),
        ).fetchone()
        payload = self.storage.loads(diag["payload_json"], {})
        if conversation_id is None and not self._turn_is_only_about_in_tx(conn, payload, run_id):
            return "other_work", [], None
        capabilities = self.storage.loads(diag["registration_json"], {}).get("worker_capabilities") or []
        if diag["status"] != "PENDING" and TURN_STOP_CAPABILITY not in capabilities:
            return "too_old", [], None  # it goes on to its end, and counts as what it is then
        if not payload.get("stop_requested_at"):
            conn.execute(
                "UPDATE node_diagnostics SET payload_json = json_set(payload_json, '$.stop_requested_at', ?) WHERE diag_id = ?",
                (utc_now_iso(), diag["diag_id"]),
            )
        if diag["status"] == "PENDING":
            return "stopped", self._drop_turn_in_tx(conn, brain, msg("brain.turn_stopped"), now_ts), diag["node_id"]
        there = diag["node_status"] != "OFFLINE" and now_ts - (diag["last_seen_at"] or 0) <= _WORKER_STALE_AFTER_SEC
        return ("stopping" if there else "away"), [], diag["node_id"]

    @staticmethod
    def _turn_is_only_about_in_tx(conn: Connection, payload: dict[str, Any], run_id: str | None) -> bool:
        seqs = payload.get("event_seqs") or []
        runs = {row["run_id"] for row in conn.execute(
            f"SELECT run_id FROM events WHERE seq IN ({', '.join('?' for _ in seqs)})", seqs,
        )}
        return run_id is not None and runs == {run_id}

    def _turn_stop_asked_in_tx(self, conn: Connection, diag_id: str) -> dict[str, Any] | None:
        """The turn's payload when the operator asked to stop it."""
        row = conn.execute("SELECT payload_json FROM node_diagnostics WHERE diag_id = ?", (diag_id,)).fetchone()
        payload = self.storage.loads(row["payload_json"], {}) if row else {}
        return payload if payload.get("stop_requested_at") else None

    def turn_stopping(self, brain_id: str) -> bool:
        """The Brain's running turn is to end: nothing it still asks for is done."""
        return self.storage.query_one(
            "SELECT 1 FROM brains b JOIN node_diagnostics d ON d.diag_id = b.lease_holder WHERE b.brain_id = ?"
            " AND json_extract(d.payload_json, '$.stop_requested_at') IS NOT NULL", (brain_id,),
        ) is not None

    def stopped_turns(self, node_id: str) -> list[str]:
        """The turns that the node's Worker has to end."""
        return [row["diag_id"] for row in self.storage.query_all(
            "SELECT d.diag_id FROM brains b JOIN node_diagnostics d ON d.diag_id = b.lease_holder WHERE d.node_id = ?"
            " AND d.status = 'RUNNING' AND json_extract(d.payload_json, '$.stop_requested_at') IS NOT NULL", (node_id,),
        )]

    def turn_stop_view(self, diag_id: str) -> str:
        """For the page, about a turn that runs on a computer that is there: `can`, `too_old` or `stopping`."""
        row = self.storage.query_one(
            "SELECT json_extract(d.payload_json, '$.stop_requested_at') AS asked, d.status, w.registration_json"
            " FROM node_diagnostics d JOIN worker_nodes w ON w.node_id = d.node_id WHERE d.diag_id = ?", (diag_id,),
        ) or {}
        if row.get("asked"):
            return "stopping"
        capabilities = self.storage.loads(row.get("registration_json"), {}).get("worker_capabilities") or []
        return "can" if row.get("status") == "PENDING" or TURN_STOP_CAPABILITY in capabilities else "too_old"

    # ---- what the next turn of the conversation is told -----------------------------------------------------------

    def _note_stop_in_tx(
        self, conn: Connection, conversation_id: str, *, diag_id: str | None = None, run_id: str | None = None,
    ) -> None:
        row = conn.execute("SELECT stops_json FROM conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()
        if row is None:
            return
        seq = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
        stops = [*self.storage.loads(row["stops_json"], []), {
            "seq": seq, **({"diag_id": diag_id} if diag_id else {}), **({"run_id": run_id} if run_id else {}),
        }]
        conn.execute(
            "UPDATE conversations SET stops_json = ? WHERE conversation_id = ?",
            (self.storage.dumps(stops[-STOPS_KEPT:]), conversation_id),
        )

    def _forget_stops_in_tx(self, conn: Connection, conversation_id: str, diag_id: str) -> None:
        """A turn ended by itself: the stops it was told about are dealt with."""
        row = conn.execute(
            "SELECT c.stops_json, json_extract(d.payload_json, '$.event_mark') AS mark FROM conversations c, node_diagnostics d"
            " WHERE c.conversation_id = ? AND d.diag_id = ? AND c.stops_json IS NOT NULL", (conversation_id, diag_id),
        ).fetchone()
        if row is not None:
            left = [stop for stop in self.storage.loads(row["stops_json"], []) if stop["seq"] > (row["mark"] or 0)]
            conn.execute(
                "UPDATE conversations SET stops_json = ? WHERE conversation_id = ?",
                (self.storage.dumps(left) if left else None, conversation_id),
            )

    def _stops_prompt_in_tx(self, conn: Connection, conversation_id: str, shown: list[dict[str, Any]]) -> str:
        """What the operator stopped here since the planner's last finished turn. Its session may have been cut off before
        it read what that turn was about, so the messages are said again."""
        row = conn.execute("SELECT stops_json FROM conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()
        stops = self.storage.loads(row["stops_json"], []) if row else []
        if not stops:
            return ""
        lines: list[str] = []
        if batches := [stop["run_id"] for stop in stops if stop.get("run_id")]:
            lines.append(f"The operator stopped the batch {', '.join(batches)}: it is over, and its tasks are cancelled.")
        about: list[str] = []
        left: list[str] = []
        for stop in stops:
            if not stop.get("diag_id"):
                continue
            diag = conn.execute("SELECT payload_json FROM node_diagnostics WHERE diag_id = ?", (stop["diag_id"],)).fetchone()
            seqs = (self.storage.loads(diag["payload_json"], {}) if diag else {}).get("event_seqs") or []
            for event in conn.execute(
                "SELECT e.event_type, e.task_id, e.run_id, e.event_json, r.status FROM events e LEFT JOIN runs r USING (run_id)"
                f" WHERE seq IN ({', '.join('?' for _ in seqs)}) ORDER BY seq", seqs,
            ):
                if event["event_type"] == "brain.message":
                    fields = event_decision_fields(self.storage.loads(event["event_json"]), message_text_limit=1000)
                    about.append(f"- operator message {fields['message_id']}: {self.storage.dumps(fields['text'])}")
                elif event["status"] in OPEN_RUN_STATUSES:
                    left.append(f"- {event['event_type']} {event['task_id'] or event['run_id']}")
        if any(stop.get("diag_id") for stop in stops):
            lines.append(
                "The operator stopped your last turn here before it ended, so what you had begun may be half done."
            )
        if about:
            lines += ["That turn answered these messages. Do not go on with them by yourself:", *about]
        if left:
            lines += ["It left this of an open batch undone. Do it now, unless the operator wants something else:", *left]
        last = max((stop["seq"] for stop in stops if stop.get("run_id")), default=0)
        if early := [f"#{evt['seq']}" for evt in shown if evt["event_type"] == "brain.message" and evt["seq"] <= last]:
            lines.append(
                f"The operator wrote {', '.join(early)} before stopping the batch: answer it, but start no work because of it."
            )
        return "\n".join(lines)
