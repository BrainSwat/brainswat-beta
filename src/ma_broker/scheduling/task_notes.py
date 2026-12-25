"""What the operator says to an agent at work (docs/14 §9): kept here and passed on when its attempt has ended.

Nothing interrupts the executor. An attempt that passed its checks goes on with the words instead of to review; an
attempt that is tried again takes them along when it is claimed. When the task stopped for another reason (a question, no
tries left, a paused run) they stay here for the operator: a note never lifts a bound (invariant 7).
"""

from __future__ import annotations

import logging
from sqlite3 import Connection
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.messages import tr
from ma_core.schemas import validate_payload

from ma_broker.scheduling.common import StateConflictError

logger = logging.getLogger(__name__)

NOTE_LIMIT = 2000


class TaskNotesMixin:
    def add_task_note(self, *, project_id: str, task_id: str, note_id: str, text: str) -> dict[str, Any]:
        """Keep `text` for the agent working on the task. The same `note_id` sent twice is one note."""
        text, note_id = text.strip(), note_id.strip()
        if not text or not note_id or len(note_id) > 64:
            raise ValueError(tr("task_note.empty"))
        if len(text) > NOTE_LIMIT:
            raise ValueError(tr("task_note.too_long", limit=NOTE_LIMIT))
        now = utc_now_iso()
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = conn.execute(
                "SELECT status, spec_json FROM tasks WHERE task_id = ? AND project_id = ?", (task_id, project_id),
            ).fetchone()
            if not task:
                raise ValueError(f"Task '{task_id}' not found")
            if conn.execute("SELECT 1 FROM task_notes WHERE note_id = ? AND task_id = ?", (note_id, task_id)).fetchone():
                return {"notes": self._task_notes_in_tx(conn, task_id)}
            if task["status"] not in ("LEASED", "RUNNING"):
                raise StateConflictError(tr("task_note.not_working"))
            # The claim adds the words to the request, where they can no longer be refused: see that they fit now.
            spec = self.storage.loads(task["spec_json"])
            waiting = [note["text"] for note in self._task_notes_in_tx(conn, task_id)]
            self._amend_task_spec(spec, {"objective_append": "\n\n".join([*waiting, text])}, now)
            try:
                validate_payload("task-spec.schema.json", spec)
            except ValueError as exc:
                raise ValueError(tr("task_note.no_room")) from exc
            conn.execute(
                "INSERT INTO task_notes (note_id, task_id, text, created_at) VALUES (?, ?, ?, ?)",
                (note_id, task_id, text, now),
            )
            return {"notes": self._task_notes_in_tx(conn, task_id)}

    def withdraw_task_note(self, *, project_id: str, task_id: str, note_id: str) -> dict[str, Any]:
        """Take a note back that has not been passed on; returns its words."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            note = conn.execute(
                "SELECT n.text FROM task_notes n JOIN tasks t ON t.task_id = n.task_id"
                " WHERE n.note_id = ? AND n.task_id = ? AND t.project_id = ?", (note_id, task_id, project_id),
            ).fetchone()
            if note is None:
                raise StateConflictError(tr("task_note.passed_on"))
            conn.execute("DELETE FROM task_notes WHERE note_id = ?", (note_id,))
        return {"text": note["text"]}

    def task_notes(self, task_id: str) -> list[dict[str, Any]]:
        with self.storage.transaction() as conn:
            return self._task_notes_in_tx(conn, task_id)

    @staticmethod
    def _task_notes_in_tx(conn: Connection, task_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in conn.execute(
            "SELECT note_id, text, created_at FROM task_notes WHERE task_id = ? ORDER BY rowid", (task_id,),
        )]

    def _goes_on_with_notes_in_tx(self, conn: Connection, task_id: str, run_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM task_notes n JOIN runs r ON r.run_id = ? WHERE n.task_id = ? AND r.status = 'ACTIVE' LIMIT 1",
            (run_id, task_id),
        ).fetchone() is not None

    def _go_on_with_notes(self, project_id: str, task_id: str, submitted: dict[str, Any]) -> None:
        """The attempt passed its checks: go on with what the operator said meanwhile. Called with no await since the
        report was stored, so nobody has reviewed it. When it cannot go on, the reviewer is told after all."""
        notes = self.task_notes(task_id)
        try:
            self.continue_task_session(
                project_id=project_id, task_id=task_id, message="\n\n".join(note["text"] for note in notes),
            )
        except Exception:
            logger.warning("Task %s could not go on with the operator's note", task_id, exc_info=True)
            with self.storage.transaction() as conn:
                event = self._emit_event(
                    conn=conn, event_type="task.submitted", severity="INFO", project_id=project_id,
                    run_id=submitted["run_id"], task_id=task_id, attempt_no=submitted["attempt_no"],
                    actor_kind="broker", actor_id="broker", summary=submitted["summary"],
                    payload={key: value for key, value in submitted["payload"].items() if key != "goes_on"},
                )
            self._broadcast_events([event], project_id)
            return
        with self.storage.transaction() as conn:
            conn.executemany("DELETE FROM task_notes WHERE note_id = ?", [(note["note_id"],) for note in notes])

    def _take_notes_along_in_tx(
        self, conn: Connection, row: Any, spec: dict[str, Any], now: str, events: list[dict[str, Any]],
    ) -> bool:
        """The task is claimed again: its waiting notes become part of the request, in `spec` and in the stored one."""
        notes = self._task_notes_in_tx(conn, row["task_id"])
        if not notes:
            return False
        self._amend_task_spec(spec, {"objective_append": "\n\n".join(note["text"] for note in notes)}, now)
        conn.execute("UPDATE tasks SET spec_json = ? WHERE task_id = ?", (self.storage.dumps(spec), row["task_id"]))
        conn.execute("DELETE FROM task_notes WHERE task_id = ?", (row["task_id"],))
        events.append(self._emit_event(
            conn=conn, event_type="task.spec_amended", severity="INFO", project_id=row["project_id"],
            run_id=row["run_id"], task_id=row["task_id"], attempt_no=int(row["attempt_no"]),
            actor_kind="human", actor_id="studio",
            summary=f"Task '{row['task_id']}': the operator's words go into attempt #{row['attempt_no']}",
            payload={"objective_append": True},
        ))
        return True
