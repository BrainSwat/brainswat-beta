"""F84: pictures and files that the operator adds to a message of a conversation.

The content lies as files under `<data-dir>/attachments/<project_id>/`; the database holds what is known about each one,
and an event or a turn only refers to it. Only the conversation's planner gets them, on the computer where it runs: its
Worker fetches them for a turn that it holds. They never enter the project's repository or a task.

They stay with an archived conversation and go with a deleted project. One that was never sent goes after a day.
"""

from __future__ import annotations

import hashlib
import re
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from ma_broker.scheduling.common import StateConflictError
from ma_core.config import utc_now_iso
from ma_core.messages import tr

TURN_FILES_CAPABILITY = "brain.turn_files"
FILES_PER_MESSAGE = 10
FILE_LIMIT = 20 * 1024 * 1024
# The newest ones of a conversation that its planner's computer keeps at hand.
TURN_FILES = 40
UNSENT_KEPT = timedelta(days=1)
_HEAD_BYTES = 16
_ID = re.compile(r"file-[0-9a-f]{32}")
# Models that look at pictures, as tried with their CLIs. Of any other one the page says that this is not known.
_SEES = {
    "codex": re.compile(r"gpt-(?!oss)|codex", re.I),
    "claude_code": re.compile(r"claude|opus|sonnet|haiku|fable", re.I),
}
# `message_files.given`: whether the conversation's session has been told of a file.
_NOT_YET, _KNOWN, _FORGOTTEN = 0, 1, 2


class FileTooLarge(ValueError):
    """The upload is over `FILE_LIMIT`."""


def picture_type(head: bytes) -> str | None:
    """The type of a picture that every planner CLI and browser knows, by its first bytes and never by its name."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def clean_name(name: str) -> str:
    """The name without folders and without characters that no one can see."""
    last = re.split(r"[\\/]", name)[-1]
    last = "".join(char for char in last if char.isprintable()).strip()
    return last[-200:] or "file"


def sees_pictures(executor: dict[str, Any]) -> bool:
    """Whether the agent is known to look at pictures with the models it may use."""
    cli = str(executor.get("executor_type"))
    known, hint, models = _SEES.get(cli), executor.get("model_hint"), executor.get("available_models") or []
    if cli != "claude_code":
        models = [hint] if hint else models
    elif hint and models:  # "opus" may stand for another provider's model, which only the list shows
        models = [hint, *models]
    if known is None or not models or "balance" in (executor.get("account") or {}):  # billed by another provider
        return False
    return all(known.search(str(model)) for model in models)


def shown_file(row: Any) -> dict[str, Any]:
    return {key: row[key] for key in ("file_id", "name", "kind", "size")}


class MessageFilesMixin:
    def _files_dir(self, project_id: str) -> Path:
        return self.config.data_dir / "attachments" / project_id

    def message_file_path(self, row: dict[str, Any]) -> Path:
        return self._files_dir(row["project_id"]) / row["file_id"]

    def message_file(self, file_id: str) -> dict[str, Any]:
        row = self.storage.query_one("SELECT * FROM message_files WHERE file_id = ?", (file_id,))
        if row is None:
            raise LookupError(tr("files.gone"))
        return row

    async def store_message_file(self, project_id: str, name: str, content: AsyncIterator[bytes]) -> dict[str, Any]:
        """Keep an upload until a message takes it along. It is measured while it arrives, and dropped when it grows too
        large or breaks off."""
        if self.get_project(project_id) is None:
            raise LookupError(f"Project '{project_id}' not found")
        file_id = f"file-{uuid.uuid4().hex}"
        folder = self._files_dir(project_id)
        folder.mkdir(parents=True, exist_ok=True)
        part = folder / f"{file_id}.part"
        digest, size, head = hashlib.sha256(), 0, b""
        try:
            with part.open("wb") as stream:
                async for chunk in content:
                    size += len(chunk)
                    if size > FILE_LIMIT:
                        raise FileTooLarge(tr("files.too_large", limit=FILE_LIMIT // 1024 // 1024))
                    if len(head) < _HEAD_BYTES:
                        head += chunk[:_HEAD_BYTES]
                    digest.update(chunk)
                    stream.write(chunk)
            if not size:
                raise ValueError(tr("files.empty"))
            media_type = picture_type(head)
            row = {
                "file_id": file_id, "project_id": project_id, "name": clean_name(name),
                "kind": "picture" if media_type else "file", "media_type": media_type or "application/octet-stream",
                "size": size, "sha256": digest.hexdigest(), "created_at": utc_now_iso(),
            }
            part.replace(folder / file_id)
        finally:
            part.unlink(missing_ok=True)
        with self.storage.transaction() as conn:
            conn.execute(
                "INSERT INTO message_files (file_id, project_id, name, kind, media_type, size, sha256, created_at)"
                " VALUES (:file_id, :project_id, :name, :kind, :media_type, :size, :sha256, :created_at)", row,
            )
        return shown_file(row)

    def drop_unsent_file(self, file_id: str) -> None:
        """Taken out of the box again. One that was sent stays."""
        row = self.message_file(file_id)
        with self.storage.transaction() as conn:
            if not conn.execute(
                "DELETE FROM message_files WHERE file_id = ? AND message_id IS NULL", (file_id,),
            ).rowcount:
                raise StateConflictError(tr("files.sent"))
        self.message_file_path(row).unlink(missing_ok=True)

    def reap_unsent_files(self, now: datetime | None = None) -> int:
        """Delete what was uploaded and not sent within a day, and what an upload that broke off left behind."""
        cutoff = (now or datetime.now(timezone.utc)) - UNSENT_KEPT
        rows = self.storage.query_all(
            "SELECT * FROM message_files WHERE message_id IS NULL AND created_at < ?", (cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )
        for row in rows:
            try:
                self.drop_unsent_file(row["file_id"])
            except (LookupError, StateConflictError):
                continue  # sent or taken out just now
        for part in (self.config.data_dir / "attachments").glob("*/*.part"):
            if part.stat().st_mtime < cutoff.timestamp():
                part.unlink(missing_ok=True)
        return len(rows)

    # ---- whether a planner can get them ----------------------------------------------------------------------------

    def planner_files(self, brain_id: str) -> dict[str, Any]:
        """For the page: `state` is `yes`, `too_old` (its Worker cannot fetch files) or `own_session` (the operator runs
        the planner as a session of their own, which no Worker brings files to); `pictures`: it is known to see them."""
        row = self.storage.query_one("SELECT * FROM brains WHERE brain_id = ?", (brain_id,))
        if row is None or not row["managed"] or not row["turn_executor"] or self._brain_interactive_alive(row, time.time()):
            return {"state": "own_session", "pictures": False}
        node = self.storage.query_one("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (row["managed_node_id"],))
        registration = self.storage.loads(node["registration_json"], {}) if node else {}
        agent_id = self._brain_agent_id(brain_id)
        executor = next((e for e in registration.get("executors") or [] if e.get("agent_id") == agent_id), {})
        able = TURN_FILES_CAPABILITY in (registration.get("worker_capabilities") or [])
        return {"state": "yes" if able else "too_old", "pictures": sees_pictures(executor)}

    def require_planner_files(self, brain_id: str) -> None:
        state = self.planner_files(brain_id)["state"]
        if state != "yes":
            raise StateConflictError(tr(f"files.{state}"))

    # ---- in a message and in a turn --------------------------------------------------------------------------------

    @staticmethod
    def _attach_files_in_tx(conn: Connection, message: dict[str, Any], file_ids: list[str]) -> None:
        for file_id in file_ids:
            if not conn.execute(
                "UPDATE message_files SET message_id = ?, conversation_id = ? WHERE file_id = ? AND project_id = ?"
                " AND message_id IS NULL",
                (message["message_id"], message["conversation_id"], file_id, message["project_id"]),
            ).rowcount:
                raise StateConflictError(tr("files.not_there"))

    def _files_of_messages(self, message_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        found: dict[str, list[dict[str, Any]]] = {}
        for row in self.storage.query_all(
            f"SELECT * FROM message_files WHERE message_id IN ({', '.join('?' for _ in message_ids)}) ORDER BY rowid",
            tuple(message_ids),
        ) if message_ids else ():
            found.setdefault(row["message_id"], []).append(shown_file(row))
        return found

    def _turn_files_in_tx(self, conn: Connection, conversation_id: str, *, fresh: bool, sees: bool) -> list[dict[str, Any]]:
        """The conversation's newest files, references only. `new`: this session does not know of it; `show`: a picture
        that goes to the model with the prompt, which happens once. Later it opens the file if it needs it again."""
        rows = conn.execute(
            "SELECT * FROM message_files WHERE conversation_id = ? ORDER BY rowid DESC LIMIT ?", (conversation_id, TURN_FILES),
        ).fetchall()
        return [{
            **{key: row[key] for key in ("file_id", "message_id", "name", "kind", "media_type", "size", "sha256")},
            "new": fresh or row["given"] != _KNOWN,
            "show": sees and row["kind"] == "picture" and row["given"] == _NOT_YET,
        } for row in reversed(rows)]

    @staticmethod
    def _files_given_in_tx(conn: Connection, conversation_id: str, file_ids: Any) -> None:
        """The conversation's session knows these from now on."""
        for file_id in file_ids if isinstance(file_ids, list) else ():
            if isinstance(file_id, str):
                conn.execute(
                    "UPDATE message_files SET given = ? WHERE file_id = ? AND conversation_id = ?",
                    (_KNOWN, file_id, conversation_id),
                )

    @staticmethod
    def _files_forgotten_in_tx(conn: Connection, conversation_id: str) -> None:
        """The session was compacted: it is told of its files again."""
        conn.execute(
            "UPDATE message_files SET given = ? WHERE conversation_id = ? AND given = ?",
            (_FORGOTTEN, conversation_id, _KNOWN),
        )

    def turn_file(self, diag_id: str, file_id: str, node_id: str | None) -> tuple[dict[str, Any], Path]:
        """A file for the Worker that runs this turn now, and for nobody else."""
        row = self.storage.query_one(
            "SELECT d.node_id, d.payload_json FROM node_diagnostics d JOIN brains b ON b.lease_holder = d.diag_id"
            " WHERE d.diag_id = ? AND d.kind = 'brain_turn' AND d.status = 'RUNNING'", (diag_id,),
        )
        if row is None:
            raise LookupError("This turn is not running")
        if node_id not in (None, row["node_id"]):
            raise PermissionError("This turn belongs to another node")
        listed = self.storage.loads(row["payload_json"], {}).get("files") or []
        if not _ID.fullmatch(file_id) or not any(item["file_id"] == file_id for item in listed):
            raise LookupError("This turn has no such file")
        found = self.message_file(file_id)
        return found, self.message_file_path(found)
