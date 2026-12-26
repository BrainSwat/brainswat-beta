"""F76: memory in two layers, kept in the Broker so every session of every Brain reads the same notes.

- `service`: the operator's preferences, for all projects. Only the operator writes them.
- `project`: the rules and lessons of one project. The operator writes them, and so does a Brain of that project.

A Brain gets both layers in its project snapshot (`memory`), so a compacted or fresh session has them at its next
turn; they are never part of the compiled instruction block, which stays a pure function of the topology. A Brain
may replace or delete a project note only while no operator wrote or edited it. It cannot write a preference: it
marks a project note as one that holds everywhere (`suggestion`), the operator's inbox shows that, and the
operator moves the note up or keeps it in the project.

Each layer is small on purpose: the notes ride in every turn. Executors never read them.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from sqlite3 import Connection
from typing import Any

from ma_broker.scheduling.common import PolicyViolationError, StateConflictError
from ma_core.config import utc_now_iso

MEMORY_LIMITS = {"service": 10, "project": 12}
NOTE_MAX_CHARS = 200
UNDO_MINUTES = 10  # longer than the page offers it
OPERATOR = "operator"
_COLUMNS = "note_id, scope, project_id, text, author, source_conversation_id, suggestion, created_at, updated_at"


class MemoryConflict(StateConflictError):
    """A rule of the layers refused the change. `key` (in `ma_core/messages.py`) and `params` let a Studio route say
    it in the operator's language; the text itself is English, for a Brain."""

    def __init__(self, key: str, text: str, **params: Any) -> None:
        super().__init__(text)
        self.key, self.params = key, params


class MemoryInvalid(ValueError):
    def __init__(self, key: str, text: str, **params: Any) -> None:
        super().__init__(text)
        self.key, self.params = key, params


def clean_note_text(text: Any) -> str:
    """One paragraph of at most NOTE_MAX_CHARS characters; raises MemoryInvalid otherwise."""
    cleaned = " ".join(text.split()) if isinstance(text, str) else ""
    if not cleaned:
        raise MemoryInvalid("memory.empty", "A note cannot be empty")
    if len(cleaned) > NOTE_MAX_CHARS:
        raise MemoryInvalid(
            "memory.too_long", f"A note has at most {NOTE_MAX_CHARS} characters; this one has {len(cleaned)}",
            limit=NOTE_MAX_CHARS, count=len(cleaned),
        )
    return cleaned


class MemoryMixin:
    # --- shared -------------------------------------------------------------------------------------------------

    def _memory_note_in_tx(self, conn: Connection, note_id: str) -> dict[str, Any]:
        row = conn.execute(f"SELECT {_COLUMNS} FROM memory_notes WHERE note_id = ?", (note_id,)).fetchone()
        if row is None:
            raise MemoryInvalid("memory.not_found", f"Note '{note_id}' not found")
        return dict(row)

    @staticmethod
    def _memory_layer_in_tx(conn: Connection, scope: str, project_id: str | None) -> list[dict[str, Any]]:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM memory_notes WHERE scope = ? AND project_id IS ? ORDER BY created_at, rowid",
            (scope, project_id if scope == "project" else None),
        ).fetchall()
        return [dict(row) for row in rows]

    def _insert_memory_note_in_tx(
        self, conn: Connection, *, scope: str, project_id: str | None, text: str, author: str,
        conversation_id: str | None = None, suggestion: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Add a note to a layer and return it, or the note that already says the same there (then `True`)."""
        layer = self._memory_layer_in_tx(conn, scope, project_id)
        same = next((note for note in layer if note["text"] == text), None)
        if same is not None:
            return same, True
        if len(layer) >= MEMORY_LIMITS[scope]:
            raise MemoryConflict(
                "memory.full",
                f"This layer holds {MEMORY_LIMITS[scope]} notes, which is its limit: replace or delete one first",
                limit=MEMORY_LIMITS[scope],
            )
        now = utc_now_iso()
        note_id = f"n-{secrets.token_hex(4)}"
        conn.execute(
            f"INSERT INTO memory_notes ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (note_id, scope, project_id if scope == "project" else None, text, author, conversation_id, suggestion,
             now, now),
        )
        return self._memory_note_in_tx(conn, note_id), False

    def _keep_for_undo_in_tx(self, conn: Connection, before: dict[str, Any], after: dict[str, Any] | None) -> None:
        self._drop_old_undo_in_tx(conn)
        conn.execute(
            "INSERT OR REPLACE INTO memory_undo (note_id, project_id, before_json, after_json, changed_at) VALUES (?, ?, ?, ?, ?)",
            (before["note_id"], before["project_id"] or (after or {}).get("project_id"), self.storage.dumps(before),
             self.storage.dumps(after) if after else None, utc_now_iso()),
        )

    @staticmethod
    def _drop_old_undo_in_tx(conn: Connection) -> None:
        """What the operator deleted does not stay in the database for longer than it can be taken back."""
        oldest = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=UNDO_MINUTES)
        conn.execute("DELETE FROM memory_undo WHERE changed_at < ?", (oldest.isoformat().replace("+00:00", "Z"),))

    def reap_memory_undo(self) -> None:
        if self.storage.query_one("SELECT 1 FROM memory_undo LIMIT 1"):  # hardly ever: no write at every tick
            with self.storage.transaction() as conn:
                self._drop_old_undo_in_tx(conn)

    def _require_memory_project(self, project_id: Any) -> str:
        if not isinstance(project_id, str) or not self.get_project(project_id):
            raise ValueError(f"Project '{project_id}' not found")
        return project_id

    # --- the operator -------------------------------------------------------------------------------------------

    def memory_overview(self, project_id: str) -> dict[str, Any]:
        """Both layers as the operator manages them: every note with who wrote it and where it came from."""
        self._require_memory_project(project_id)
        with self.storage.transaction() as conn:
            layers = {
                "service": self._memory_layer_in_tx(conn, "service", None),
                "project": self._memory_layer_in_tx(conn, "project", project_id),
            }
            names = {row["brain_id"]: row["name"] for row in conn.execute("SELECT brain_id, name FROM brains")}
            for notes in layers.values():
                for note in notes:
                    conversation = note.pop("source_conversation_id")
                    found = conn.execute(
                        "SELECT conversation_id, project_id, title FROM conversations WHERE conversation_id = ?",
                        (conversation,),
                    ).fetchone() if conversation else None
                    note["source"] = dict(found) if found else None
                    if note["author"] != OPERATOR:
                        note["author_name"] = names.get(note["author"]) or note["author"]
        return {
            "project_id": project_id, "service": layers["service"], "project": layers["project"],
            "limits": dict(MEMORY_LIMITS), "max_chars": NOTE_MAX_CHARS,
        }

    def add_memory_note(self, *, scope: str, text: str, project_id: str | None = None) -> dict[str, Any]:
        if scope not in MEMORY_LIMITS:
            raise ValueError("scope must be 'service' or 'project'")
        cleaned = clean_note_text(text)
        if scope == "project":
            self._require_memory_project(project_id)
        with self.storage.transaction() as conn:
            note, _ = self._insert_memory_note_in_tx(
                conn, scope=scope, project_id=project_id, text=cleaned, author=OPERATOR,
            )
        return note

    def update_memory_note(self, note_id: str, text: str) -> dict[str, Any]:
        """The operator's wording replaces the note's, and the note is theirs from then on: a Brain cannot change
        it back."""
        cleaned = clean_note_text(text)
        with self.storage.transaction() as conn:
            note = self._memory_note_in_tx(conn, note_id)
            layer = self._memory_layer_in_tx(conn, note["scope"], note["project_id"])
            if any(other["text"] == cleaned and other["note_id"] != note_id for other in layer):
                raise MemoryConflict("memory.duplicate", "Another note in this layer already says this")
            conn.execute(
                "UPDATE memory_notes SET text = ?, author = ?, updated_at = ? WHERE note_id = ?",
                (cleaned, OPERATOR, utc_now_iso(), note_id),
            )
            return self._memory_note_in_tx(conn, note_id)

    def delete_memory_note(self, note_id: str) -> dict[str, Any]:
        with self.storage.transaction() as conn:
            note = self._memory_note_in_tx(conn, note_id)
            conn.execute("DELETE FROM memory_notes WHERE note_id = ?", (note_id,))
            self._keep_for_undo_in_tx(conn, note, None)
        return note

    def restore_memory_note(self, note_id: str) -> dict[str, Any]:
        """Take back the operator's last delete or move of a note: the same note, with its author, origin, times and
        an open suggestion. Refused when the note changed since, or when its layer has no room for it any more."""
        with self.storage.transaction() as conn:
            self._drop_old_undo_in_tx(conn)
            kept = conn.execute("SELECT before_json, after_json FROM memory_undo WHERE note_id = ?", (note_id,)).fetchone()
            row = conn.execute(f"SELECT {_COLUMNS} FROM memory_notes WHERE note_id = ?", (note_id,)).fetchone()
            if kept is None or (dict(row) if row else None) != self.storage.loads(kept["after_json"], None):
                raise MemoryConflict("memory.no_undo", "This can no longer be undone")
            before = self.storage.loads(kept["before_json"], {})
            layer = self._memory_layer_in_tx(conn, before["scope"], before["project_id"])
            if any(other["text"] == before["text"] for other in layer):
                raise MemoryConflict("memory.duplicate", "Another note in this layer already says this")
            if len(layer) >= MEMORY_LIMITS[before["scope"]]:
                raise MemoryConflict(
                    "memory.full", f"That layer holds {MEMORY_LIMITS[before['scope']]} notes, which is its limit: delete one first",
                    limit=MEMORY_LIMITS[before["scope"]],
                )
            conn.execute(
                f"INSERT OR REPLACE INTO memory_notes ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(before[name] for name in _COLUMNS.split(", ")),
            )
            conn.execute("DELETE FROM memory_undo WHERE note_id = ?", (note_id,))
            return self._memory_note_in_tx(conn, note_id)

    def move_memory_note(self, note_id: str, *, scope: str, project_id: str | None = None) -> dict[str, Any]:
        """Move a note to the other layer: a project note becomes a preference for all projects (this also settles
        a Brain's suggestion), or a preference becomes a note of one project. Moved, never copied. A preference the
        operator puts into a project is theirs there, as an edited note is: a Brain does not change it."""
        if scope not in MEMORY_LIMITS:
            raise ValueError("scope must be 'service' or 'project'")
        if scope == "project":
            self._require_memory_project(project_id)
        with self.storage.transaction() as conn:
            note = self._memory_note_in_tx(conn, note_id)
            if note["scope"] == scope:
                raise MemoryConflict("memory.same_layer", "The note is in that layer already")
            target = self._memory_layer_in_tx(conn, scope, project_id)
            if any(other["text"] == note["text"] for other in target):
                conn.execute("DELETE FROM memory_notes WHERE note_id = ?", (note_id,))  # it is there already
                self._keep_for_undo_in_tx(conn, note, None)
                return next(other for other in target if other["text"] == note["text"])
            if len(target) >= MEMORY_LIMITS[scope]:
                raise MemoryConflict(
                    "memory.full", f"That layer holds {MEMORY_LIMITS[scope]} notes, which is its limit: delete one first",
                    limit=MEMORY_LIMITS[scope],
                )
            conn.execute(
                "UPDATE memory_notes SET scope = ?, project_id = ?, suggestion = NULL, updated_at = ?,"
                " author = CASE WHEN ? = 'project' THEN ? ELSE author END WHERE note_id = ?",
                (scope, project_id if scope == "project" else None, utc_now_iso(), scope, OPERATOR, note_id),
            )
            moved = self._memory_note_in_tx(conn, note_id)
            self._keep_for_undo_in_tx(conn, note, moved)
            return moved

    def decline_memory_suggestion(self, note_id: str) -> dict[str, Any]:
        """The operator keeps the note in its project. It stays recorded, so the same note is not suggested again."""
        with self.storage.transaction() as conn:
            note = self._memory_note_in_tx(conn, note_id)
            if note["suggestion"] != "pending":
                raise MemoryConflict("memory.no_suggestion", "This note has no open suggestion")
            conn.execute(
                "UPDATE memory_notes SET suggestion = 'declined', updated_at = ? WHERE note_id = ?",
                (utc_now_iso(), note_id),
            )
            return self._memory_note_in_tx(conn, note_id)

    def memory_inbox_items(self, project_id: str) -> list[dict[str, Any]]:
        """A Brain's suggestion to make a project note a preference waits for the operator. Derived from the flag
        on the note, so the item goes away once they move the note up, keep it in the project, or delete it."""
        rows = self.storage.query_all(
            "SELECT note_id, text, author, updated_at FROM memory_notes"
            " WHERE scope = 'project' AND project_id = ? AND suggestion = 'pending' ORDER BY created_at, rowid",
            (project_id,),
        )
        path = "/api/live/memory/"
        return [{
            "kind": "memory_suggestion", "run_id": None, "task_id": None, "note_id": row["note_id"],
            "text": row["text"], "brain_id": row["author"], "sort_at": row["updated_at"],
            "actions": [
                {"id": "promote_note", "method": "POST", "path": f"{path}{row['note_id']}/promote"},
                {"id": "keep_note", "method": "POST", "path": f"{path}{row['note_id']}/keep"},
            ],
        } for row in rows]

    # --- a Brain ------------------------------------------------------------------------------------------------

    def _memory_brain_in_tx(self, conn: Connection, brain_id: str, project_id: str) -> dict[str, Any]:
        brain = conn.execute(
            "SELECT brain_id, project_ids_json, lease_holder, turn_conversation_id FROM brains"
            " WHERE brain_id = ? AND revoked_at IS NULL", (brain_id,),
        ).fetchone()
        if brain is None or project_id not in self.storage.loads(brain["project_ids_json"], []):
            raise PolicyViolationError("Brain does not have access to this project")
        return dict(brain)

    def brain_remember(
        self, brain_id: str, project_id: str, text: str, *, applies_everywhere: bool = False,
        replaces: str | None = None,
    ) -> dict[str, Any]:
        """A Brain records a rule or lesson of one of its projects, optionally in place of a note no operator
        wrote. `applies_everywhere` only asks the operator; the note is a project note either way. Where it came
        from is the conversation of the Brain's turn in flight, not something the Brain states."""
        cleaned = clean_note_text(text)
        self._require_memory_project(project_id)
        with self.storage.transaction() as conn:
            brain = self._memory_brain_in_tx(conn, brain_id, project_id)
            if replaces is not None:
                old = self._brain_owned_note_in_tx(conn, replaces, project_id)
                if old["text"] != cleaned:
                    conn.execute("DELETE FROM memory_notes WHERE note_id = ?", (replaces,))
            note, existed = self._insert_memory_note_in_tx(
                conn, scope="project", project_id=project_id, text=cleaned, author=brain_id,
                conversation_id=brain["turn_conversation_id"] if brain["lease_holder"] else None,
                suggestion="pending" if applies_everywhere else None,
            )
            # A note that says this already (a retried turn wrote it, or the operator did) is not written twice;
            # it can still be suggested once. What the operator declined stays declined.
            if existed and applies_everywhere and note["suggestion"] is None:
                conn.execute("UPDATE memory_notes SET suggestion = 'pending' WHERE note_id = ?", (note["note_id"],))
        return {"note": _brain_view(note), **({"unchanged": True} if existed else {})}

    def brain_forget(self, brain_id: str, project_id: str, note_id: str) -> dict[str, Any]:
        self._require_memory_project(project_id)
        with self.storage.transaction() as conn:
            self._memory_brain_in_tx(conn, brain_id, project_id)
            note = self._brain_owned_note_in_tx(conn, note_id, project_id)
            conn.execute("DELETE FROM memory_notes WHERE note_id = ?", (note_id,))
        return {"deleted": _brain_view(note)}

    def _brain_owned_note_in_tx(self, conn: Connection, note_id: str, project_id: str) -> dict[str, Any]:
        note = self._memory_note_in_tx(conn, note_id)
        if note["scope"] != "project" or note["project_id"] != project_id:
            raise ValueError(f"Note '{note_id}' is not a note of project '{project_id}'")
        if note["author"] == OPERATOR:
            raise PolicyViolationError("The operator wrote or edited this note: only they change or delete it")
        return note

    def memory_for_brain(self, project_id: str) -> dict[str, Any]:
        """The snapshot's `memory`: the preferences as text, and the project's notes with the id a Brain needs to
        replace one. Empty layers are left out."""
        with self.storage.transaction() as conn:
            preferences = [note["text"] for note in self._memory_layer_in_tx(conn, "service", None)]
            notes = [_brain_view(note) for note in self._memory_layer_in_tx(conn, "project", project_id)]
        return {**({"preferences": preferences} if preferences else {}), **({"project": notes} if notes else {})}


def _brain_view(note: dict[str, Any]) -> dict[str, Any]:
    return {"id": note["note_id"], "text": note["text"], "by": "operator" if note["author"] == OPERATOR else "brain"}
