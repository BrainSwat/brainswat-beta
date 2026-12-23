"""F54: the operator's conversations with a Brain about one project (docs/14).

A conversation is a message thread; the runs started in it belong to it. Its state is derived, never stored: without a
run it is `chat`, with an open run `active`, with only finished runs `done`. Runs started outside any conversation are
listed as read-only `run:<run_id>` entries, synthesized from the run and its messages rather than stored.

The feed is assembled by the Broker, like the inbox, so the client never infers what happened: cards built from the
conversation's messages and its runs' events, with the event sequence number as the only cursor, plus the current
state (the Brain's turn, the open run, and the tasks running or waiting for the operator).
"""

from __future__ import annotations

import json
import re
import uuid
from sqlite3 import Connection
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.messages import stored, text as message_text
from ma_core.schemas import validate_payload

from ma_broker.scheduling.brain_turns import shown_turn_steps
from ma_broker.scheduling.explore import is_explore
from ma_broker.scheduling.common import PolicyViolationError, StateConflictError, validate_autonomy
from ma_broker.scheduling.lifecycle import OPEN_RUN_STATUSES
from ma_broker.scheduling.plan_growth import plan_growth

LEGACY_PREFIX = "run:"
MESSAGE_EVENTS = ("brain.message", "brain.reply")
DEFAULT_TITLE = "New conversation"
TITLE_LIMIT = 60
FEED_TEXT_LIMIT = 2000
# A milestone report is shown whole: `write_milestone_report` already caps it at this length.
REPORT_TEXT_LIMIT = 4000
FEED_LIMIT = 200
# Consecutive events of these kinds in one run are shown as one card (`task.created` of a task that waits for the
# operator's approval becomes `plan_proposed`).
_MERGED_CARDS = {"task.created": "tasks_dispatched", "task.accepted": "accepted", "task.cancelled": "cancelled"}
_EVENT_CARDS = {
    "run.started": "run_started",
    "run.dag_rejected": "plan_rejected",
    "task.submitted": "review_ready",
    "task.rejected": "sent_back",
    "task.escalated": "escalated",
    "task.needs_decision": "needs_decision",
    "task.merge_conflict": "merge_conflict",
    "task.failed_exhausted": "task_failed",
    "run.paused_circuit_open": "paused",
    "run.paused_environment": "paused",
    "run.resumed": "resumed",
    "run.reopened": "reopened",
    "run.verifying": "closing_check",
    "run.verification_failed": "closing_check_failed",
    "run.completed": "run_completed",
    "run.aborted": "run_aborted",
    "run.milestone_report": "milestone_report",
    "run.pr_opened": "pr_opened",
    "run.pr_failed": "pr_failed",
}


FEED_EVENTS = (*MESSAGE_EVENTS, *_MERGED_CARDS, *_EVENT_CARDS)


def _title_from(text: str) -> str:
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return (first[: TITLE_LIMIT - 1] + "…") if len(first) > TITLE_LIMIT else first


def _derived_state(run_statuses: list[str]) -> str:
    if any(status in OPEN_RUN_STATUSES for status in run_statuses):
        return "active"
    return "done" if run_statuses else "chat"


_LIMIT_USED_UP = re.compile(r"hit your .{0,40}limit|usage limit|rate.?limit|quota|RESOURCE_EXHAUSTED|credit balance", re.I)


def _stopped_reason(brain: dict[str, Any]) -> dict[str, Any] | None:
    """Why a Brain whose breaker is open stopped: the CLI's own words of the last failure, and whether they name a
    used-up limit. None while it is not stopped."""
    if not brain["managed"] or brain["driver_state"] != "CIRCUIT_OPEN":
        return None
    try:
        last = json.loads(brain["driver_detail_i18n"])["params"]["detail"]
    except (TypeError, ValueError, KeyError):
        last = brain["driver_detail"] or ""
    reason = re.sub(r"^\w+ exited with code -?\d+: ", "", message_text(last))
    return {"reason": reason, "limit": bool(_LIMIT_USED_UP.search(reason))}


class ConversationsMixin:
    # ---- writes -------------------------------------------------------------------------------------------------

    def create_conversation(
        self, *, project_id: str, brain_id: str, title: str | None = None, autonomy: str | None = None,
        canvas_id: str | None = None, rule_id: str | None = None,
    ) -> dict[str, Any]:
        """F61: the conversation records the canvas it is created on: the one governing the project now. Naming
        another canvas is refused: its conversation could not receive a message. F49: `rule_id` is the timer rule
        opening it (no route passes it)."""
        if autonomy is not None:
            validate_autonomy(autonomy)
        title = (title or "").strip()[:200] or DEFAULT_TITLE
        now = utc_now_iso()
        conversation_id = f"conv-{uuid.uuid4().hex[:12]}"
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = conn.execute("SELECT archived_at FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if project is None:
                raise LookupError(f"Project '{project_id}' not found")
            if project["archived_at"]:
                raise StateConflictError(f"Project '{project_id}' is archived; unarchive it before starting a conversation")
            try:
                self._require_active_brain_for_project(conn, brain_id, project_id)
            except ValueError as exc:
                raise StateConflictError(str(exc)) from exc
            governing = self._governing_canvas_in_tx(conn, project_id)
            if canvas_id is not None and canvas_id != governing:
                raise StateConflictError(self._not_governing_reason(project_id, canvas_id, governing))
            conn.execute(
                "INSERT INTO conversations (conversation_id, project_id, brain_id, title, autonomy, created_at,"
                " updated_at, canvas_id, rule_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (conversation_id, project_id, brain_id, title, autonomy or "semi", now, now, governing, rule_id),
            )
            event = self._conversation_event(
                conn, "conversation.created", project_id, conversation_id, brain_id,
                {"rule_id": rule_id} if rule_id else None,
            )
        self._broadcast_events([event], project_id)
        return self.get_conversation(conversation_id)  # type: ignore[return-value]

    def update_conversation(
        self, conversation_id: str, *, title: str | None = None, autonomy: str | None = None,
        reset_session: bool = False, allowed_agents: list[str] | None = None,
        verification: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Rename a conversation, change its autonomy or reset its Brain session. Only the operator may (docs/14 §3.2).

        A conversation has one autonomy: a change also applies to its open run, in the same transaction.
        `reset_session` drops the conversation's CLI session, so its next turn opens a new one (for a session that
        can no longer be resumed). `allowed_agents` (agents its Brain may dispatch to) and `verification` (the
        default for tasks without their own commands) apply to the runs it starts and to its open run; an empty list
        restores the default (every agent of the Brain / the project's default verification).
        """
        if autonomy is not None:
            validate_autonomy(autonomy)
        if title is not None and not title.strip():
            raise ValueError("A conversation title must not be empty")
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._require_conversation_in_tx(conn, conversation_id, open_only=True)
            conn.execute(
                "UPDATE conversations SET title = COALESCE(?, title), autonomy = COALESCE(?, autonomy), updated_at = ?"
                " WHERE conversation_id = ?",
                (title.strip()[:200] if title is not None else None, autonomy, utc_now_iso(), conversation_id),
            )
            placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
            if autonomy is not None:
                conn.execute(
                    f"UPDATE runs SET autonomy = ? WHERE conversation_id = ? AND status IN ({placeholders})",
                    (autonomy, conversation_id, *OPEN_RUN_STATUSES),
                )
            choices: dict[str, Any] = {}
            if allowed_agents is not None:
                choices["allowed_agents"] = self._clean_allowed_agents(row, allowed_agents)
            if verification is not None:
                choices["verification"] = self._clean_verification(row["project_id"], verification)
            for key, value in choices.items():
                stored = self.storage.dumps(value) if value else None
                conn.execute(f"UPDATE conversations SET {key}_json = ? WHERE conversation_id = ?", (stored, conversation_id))
                conn.execute(
                    f"UPDATE runs SET {key}_json = ? WHERE conversation_id = ? AND status IN ({placeholders})",
                    (stored, conversation_id, *OPEN_RUN_STATUSES),
                )
            if reset_session:
                conn.execute("UPDATE conversations SET session_id = NULL WHERE conversation_id = ?", (conversation_id,))
            changes = {key: value for key, value in (("title", title), ("autonomy", autonomy)) if value is not None}
            changes.update(choices)
            event = self._conversation_event(
                conn, "conversation.updated", row["project_id"], conversation_id, row["brain_id"],
                {**changes, **({"session_reset": True} if reset_session else {})},
            )
        self._broadcast_events([event], row["project_id"])
        return self.get_conversation(conversation_id)  # type: ignore[return-value]

    def archive_conversation(self, conversation_id: str) -> dict[str, Any]:
        """Hide a conversation with its runs. Refused while one of its runs is still open."""
        if conversation_id.startswith(LEGACY_PREFIX):
            view = self.get_conversation(conversation_id)
            if view is None:
                raise LookupError(f"Conversation '{conversation_id}' not found")
            self.set_run_archived(project_id=view["project_id"], run_id=view["run_ids"][0], archived=True)
            return self.get_conversation(conversation_id, include_archived=True)  # type: ignore[return-value]
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._require_conversation_in_tx(conn, conversation_id, open_only=False)
            if row["archived_at"]:
                return self._conversation_view(conn, dict(row))
            placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
            open_run = conn.execute(
                f"SELECT run_id FROM runs WHERE conversation_id = ? AND status IN ({placeholders}) LIMIT 1",
                (conversation_id, *OPEN_RUN_STATUSES),
            ).fetchone()
            if open_run:
                raise StateConflictError(
                    f"Conversation '{conversation_id}' still has open run '{open_run['run_id']}'; stop it first"
                )
            now = utc_now_iso()
            conn.execute("UPDATE conversations SET archived_at = ? WHERE conversation_id = ?", (now, conversation_id))
            run_ids = [r["run_id"] for r in conn.execute(
                "SELECT run_id FROM runs WHERE conversation_id = ? AND archived_at IS NULL ORDER BY started_at",
                (conversation_id,),
            )]
            events = [
                self._archive_row_in_tx(
                    conn, "runs", "run_id", run_id, project_id=row["project_id"], stamp=now, label="Run",
                    event_run_id=run_id,
                )
                for run_id in run_ids
            ]
            events.append(self._conversation_event(
                conn, "conversation.archived", row["project_id"], conversation_id, row["brain_id"], {"run_ids": run_ids},
            ))
            view = self._conversation_view(conn, {**dict(row), "archived_at": now})
        self._broadcast_events(events, row["project_id"])
        return view

    def unarchive_conversation(self, conversation_id: str) -> dict[str, Any]:
        """Bring an archived conversation back with the runs archived together with it."""
        if conversation_id.startswith(LEGACY_PREFIX):
            view = self.get_conversation(conversation_id)
            if view is None:
                raise LookupError(f"Conversation '{conversation_id}' not found")
            self.set_run_archived(project_id=view["project_id"], run_id=view["run_ids"][0], archived=False)
            return self.get_conversation(conversation_id)  # type: ignore[return-value]
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._require_conversation_in_tx(conn, conversation_id, open_only=False)
            if not row["archived_at"]:
                return self._conversation_view(conn, dict(row))
            conn.execute("UPDATE conversations SET archived_at = NULL WHERE conversation_id = ?", (conversation_id,))
            # The runs its archiving hid, as that event recorded them (timestamps are only to the second); runs
            # archived on their own before stay archived.
            archived = conn.execute(
                "SELECT event_json FROM events WHERE project_id = ? AND event_type = 'conversation.archived'"
                " AND json_extract(event_json, '$.payload.conversation_id') = ? ORDER BY seq DESC LIMIT 1",
                (row["project_id"], conversation_id),
            ).fetchone()
            payload = (self.storage.loads(archived["event_json"], {}).get("payload") or {}) if archived else {}
            recorded = payload.get("run_ids") or []
            run_ids = [r["run_id"] for r in conn.execute(
                f"SELECT run_id FROM runs WHERE run_id IN ({', '.join('?' for _ in recorded)})"
                " AND archived_at IS NOT NULL ORDER BY started_at",
                recorded,
            )] if recorded else []
            events = [
                self._archive_row_in_tx(
                    conn, "runs", "run_id", run_id, project_id=row["project_id"], stamp=None, label="Run",
                    event_run_id=run_id,
                )
                for run_id in run_ids
            ]
            events.append(self._conversation_event(
                conn, "conversation.unarchived", row["project_id"], conversation_id, row["brain_id"],
                {"run_ids": run_ids},
            ))
            view = self._conversation_view(conn, {**dict(row), "archived_at": None})
        self._broadcast_events(events, row["project_id"])
        return view

    def archive_done_conversations(self, project_id: str) -> dict[str, Any]:
        """U39: archive a project's finished conversations with their runs, earlier runs included.

        One with an unread Brain reply stays listed, so archiving hides nothing the operator has not read; one that
        started a run meanwhile is skipped.
        """
        archived: list[str] = []
        unread: list[str] = []
        for view in self.list_conversations(project_id):
            if view["state"] != "done":
                continue
            if view["unread"]:
                unread.append(view["conversation_id"])
                continue
            try:
                self.archive_conversation(view["conversation_id"])
            except StateConflictError:
                continue
            archived.append(view["conversation_id"])
        return {"archived": archived, "kept_unread": unread}

    def post_conversation_message(self, conversation_id: str, text: str) -> dict[str, Any]:
        """The operator's message to the conversation's Brain; it wakes the Brain like any operator message."""
        row = self._writable_conversation(conversation_id)
        open_run = self.storage.query_one(
            f"SELECT run_id FROM runs WHERE conversation_id = ? AND status IN ({', '.join('?' for _ in OPEN_RUN_STATUSES)})"
            " ORDER BY started_at DESC LIMIT 1",
            (conversation_id, *OPEN_RUN_STATUSES),
        )
        message = self.post_operator_message(
            row["brain_id"], row["project_id"], text, run_id=open_run["run_id"] if open_run else None,
            conversation_id=conversation_id,
        )
        if row["title"] == DEFAULT_TITLE and _title_from(text):
            with self.storage.transaction() as conn:
                conn.execute(
                    "UPDATE conversations SET title = ? WHERE conversation_id = ? AND title = ?",
                    (_title_from(text), conversation_id, DEFAULT_TITLE),
                )
        return message

    def start_conversation_run(
        self, conversation_id: str, *, goal: str = "", title: str | None = None, autonomy: str | None = None,
        from_message_id: str | None = None, auto_merge_low_risk: bool = False,
    ) -> dict[str, Any]:
        """开工: a run in this conversation with `goal`, handed to the conversation's Brain to plan.

        A conversation has at most one open run. An autonomy chosen here is recorded on the conversation in the
        transaction that creates the run, so a refused start changes nothing. `from_message_id` starts a Brain's
        proposal (a reply with `propose_run`): its goal and title are the defaults, and a proposal starts one run.
        """
        if autonomy is not None:
            validate_autonomy(autonomy)
        row = self._writable_conversation(conversation_id)
        if from_message_id:
            proposal = self.storage.query_one(
                "SELECT proposal_json FROM brain_messages WHERE message_id = ?", (from_message_id,),
            )
            proposal = self.storage.loads(proposal["proposal_json"], {}) if proposal else {}
            goal, title = goal or proposal.get("goal", ""), title or proposal.get("title")
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("A run needs a goal")
        run = self.create_or_update_run(
            project_id=row["project_id"], title=(title or "").strip()[:200] or _title_from(goal) or DEFAULT_TITLE,
            goal=goal, planning_brain_id=row["brain_id"], autonomy=autonomy or row["autonomy"],
            conversation_id=conversation_id, from_message_id=from_message_id or None,
            auto_merge_low_risk=auto_merge_low_risk,
        )
        # A conversation that starts work before any message takes the run's title, as a first message would.
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE conversations SET title = ? WHERE conversation_id = ? AND title = ?",
                (run["title"], conversation_id, DEFAULT_TITLE),
            )
        return {"conversation": self.get_conversation(conversation_id), "run": run}

    # ---- reads --------------------------------------------------------------------------------------------------

    def get_conversation(self, conversation_id: str, *, include_archived: bool = True) -> dict[str, Any] | None:
        with self.storage.transaction() as conn:
            if conversation_id.startswith(LEGACY_PREFIX):
                run = conn.execute(
                    "SELECT * FROM runs WHERE run_id = ? AND conversation_id IS NULL",
                    (conversation_id[len(LEGACY_PREFIX):],),
                ).fetchone()
                if run is None or (run["archived_at"] and not include_archived):
                    return None
                return self._legacy_view(conn, dict(run))
            row = conn.execute("SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()
            if row is None or (row["archived_at"] and not include_archived):
                return None
            return self._conversation_view(conn, dict(row))

    def list_conversations(
        self, project_id: str, *, include_archived: bool = False, canvas_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Conversations and earlier runs of a project, most recent activity first. Clients group them by `state`.

        F61: `canvas_id` keeps those created on that canvas. Ones with no canvas recorded follow the project: they
        are listed with the canvas that governs it now.
        """
        archived = "" if include_archived else " AND archived_at IS NULL"
        params: tuple[Any, ...] = (project_id,)
        with self.storage.transaction() as conn:
            if canvas_id is not None:
                unrecorded = " OR canvas_id IS NULL" if self._governing_canvas_in_tx(conn, project_id) == canvas_id else ""
                archived += f" AND (canvas_id = ?{unrecorded})"
                params += (canvas_id,)
            views = [self._conversation_view(conn, dict(row)) for row in conn.execute(
                f"SELECT * FROM conversations WHERE project_id = ?{archived}", params,
            ).fetchall()]
            views += [self._legacy_view(conn, dict(row)) for row in conn.execute(
                f"SELECT * FROM runs WHERE project_id = ? AND conversation_id IS NULL{archived}", params,
            ).fetchall()]
        views.sort(key=lambda view: view["last_activity_at"], reverse=True)
        return views

    def conversation_feed(self, conversation_id: str, *, after_seq: int = 0, limit: int = FEED_LIMIT) -> dict[str, Any]:
        """Cards after `after_seq` (event sequence numbers) and the conversation's current state."""
        view = self.get_conversation(conversation_id)
        if view is None:
            raise LookupError(f"Conversation '{conversation_id}' not found")
        limit = max(1, min(int(limit), FEED_LIMIT))
        run_ids = view["run_ids"]
        if view["legacy"]:
            message_filter, message_params = "run_id = ? AND conversation_id IS NULL", [run_ids[0]]
        else:
            message_filter, message_params = "conversation_id = ?", [conversation_id]
        run_marks = ", ".join("?" for _ in run_ids)
        card_marks = ", ".join("?" for _ in FEED_EVENTS)
        message_marks = ", ".join("?" for _ in MESSAGE_EVENTS)
        runs_clause = f"run_id IN ({run_marks}) AND event_type IN ({card_marks}) OR " if run_ids else ""
        rows = self.storage.query_all(
            f"""
            SELECT seq, event_json FROM events
            WHERE project_id = ? AND seq > ? AND (
              {runs_clause}event_type IN ({message_marks}) AND json_extract(event_json, '$.payload.message_id') IN (
                SELECT message_id FROM brain_messages WHERE {message_filter}
              )
            )
            ORDER BY seq LIMIT ?
            """,
            (
                view["project_id"], int(after_seq), *(([*run_ids, *FEED_EVENTS]) if run_ids else []),
                *MESSAGE_EVENTS, *message_params, limit + 1,
            ),
        )
        more = len(rows) > limit
        events = []
        for row in rows[:limit]:
            event = self.storage.loads(row["event_json"])
            event["seq"] = row["seq"]
            events.append(event)
        return {
            "conversation": view,
            "cards": self._feed_cards(
                events, can_start=not view["read_only"] and not view["archived_at"] and view["active_run_id"] is None,
            ),
            "state": self._conversation_state(view),
            "next_seq": events[-1]["seq"] if events else int(after_seq),
            "more": more,
        }

    # ---- helpers ------------------------------------------------------------------------------------------------

    def _require_conversation_in_tx(self, conn: Connection, conversation_id: str, *, open_only: bool):
        row = conn.execute("SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()
        if row is None:
            raise LookupError(f"Conversation '{conversation_id}' not found")
        if open_only and row["archived_at"]:
            raise StateConflictError(f"Conversation '{conversation_id}' is archived")
        return row

    def _attach_run_to_conversation_in_tx(
        self, conn: Connection, conversation_id: str, *, project_id: str, brain_id: str | None, existing: bool,
        autonomy: str | None,
    ) -> None:
        """A run may start in a conversation of its project and Brain that has no other open run.

        Records the run's autonomy on the conversation, in the transaction that creates the run.
        """
        if existing:
            raise StateConflictError("Only a new run can be started in a conversation")
        row = self._require_conversation_in_tx(conn, conversation_id, open_only=True)
        if row["project_id"] != project_id or row["brain_id"] != brain_id:
            raise StateConflictError(
                f"Conversation '{conversation_id}' is with Brain '{row['brain_id']}' about project '{row['project_id']}'"
            )
        self._require_governed_conversation_in_tx(conn, row)
        placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        open_run = conn.execute(
            f"SELECT run_id FROM runs WHERE conversation_id = ? AND status IN ({placeholders}) LIMIT 1",
            (conversation_id, *OPEN_RUN_STATUSES),
        ).fetchone()
        if open_run:
            raise StateConflictError(
                f"Conversation '{conversation_id}' already has open run '{open_run['run_id']}'; one at a time"
            )
        conn.execute(
            "UPDATE conversations SET autonomy = COALESCE(?, autonomy), updated_at = ? WHERE conversation_id = ?",
            (autonomy, utc_now_iso(), conversation_id),
        )

    def _check_run_reopen_in_tx(
        self, conn: Connection, run_id: str, *, brain_id: str | None = None, recovering: bool = False,
    ) -> None:
        """A finished run of a conversation reopens only while the conversation is open and has no other open run.

        F54 pure chat: a Brain reopens one only to recover a task that failed (`recovering`: a retry or continuation
        of a FAILED_EXHAUSTED task of a COMPLETED run). New tasks for a finished run, or anything in a run the
        operator stopped, take a new run, which the Brain proposes (`reply_to_operator` with `propose_run`).
        """
        run = conn.execute("SELECT status, conversation_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run is None or not run["conversation_id"] or run["status"] in OPEN_RUN_STATUSES:
            return
        conversation_id = run["conversation_id"]
        if brain_id is not None and (run["status"] != "COMPLETED" or not recovering):
            raise PolicyViolationError(
                f"Run '{run_id}' of conversation '{conversation_id}' is {run['status']}: a Brain may only retry its "
                "failed tasks. To do more, set propose_run on reply_to_operator"
            )
        archived = conn.execute("SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()
        if archived is not None and archived["archived_at"]:
            raise StateConflictError(f"Run '{run_id}' belongs to archived conversation '{conversation_id}'; it cannot reopen")
        if archived is not None:
            self._require_governed_conversation_in_tx(conn, archived)
        placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        other = conn.execute(
            f"SELECT run_id FROM runs WHERE conversation_id = ? AND run_id <> ? AND status IN ({placeholders}) LIMIT 1",
            (conversation_id, run_id, *OPEN_RUN_STATUSES),
        ).fetchone()
        if other:
            raise StateConflictError(
                f"Run '{run_id}' cannot reopen: conversation '{conversation_id}' already has open run "
                f"'{other['run_id']}'; one at a time"
            )

    def _check_turn_scope_in_tx(self, conn: Connection, brain_id: str | None, run_id: str | None) -> None:
        """F54 pure chat: in a managed turn for a conversation, a Brain acts only on that conversation's runs and
        starts none itself; new work is proposed (`reply_to_operator` with `propose_run`). An interactive Brain holds
        no turn and is not limited here."""
        if brain_id is None:
            return
        brain = conn.execute(
            "SELECT lease_holder, turn_conversation_id FROM brains WHERE brain_id = ?", (brain_id,),
        ).fetchone()
        if brain is None or not brain["lease_holder"] or not brain["turn_conversation_id"]:
            return
        conversation_id = brain["turn_conversation_id"]
        run = conn.execute("SELECT conversation_id FROM runs WHERE run_id = ?", (run_id,)).fetchone() if run_id else None
        if run is not None and run["conversation_id"] == conversation_id:
            return
        raise PolicyViolationError(
            f"This turn answers conversation '{conversation_id}': act only on its runs. To start new work, set "
            "propose_run on reply_to_operator"
        )

    def _check_start_from_message_in_tx(
        self, conn: Connection, conversation_id: str, message_id: str, *, self_start_brain: str | None,
    ) -> None:
        """A run started from a Brain's proposal; a proposal starts one run.

        The Brain starts its own proposal (`self_start_brain`) only in a full-auto conversation, in the managed turn
        that answers an operator message there, and once per such message, so it never starts run after run on its
        own (invariant 7). An open run or an archived conversation is refused when the run is attached.
        """
        message = conn.execute(
            "SELECT conversation_id, direction, proposal_json FROM brain_messages WHERE message_id = ?", (message_id,),
        ).fetchone()
        if (message is None or message["conversation_id"] != conversation_id or message["direction"] != "from_brain"
                or not message["proposal_json"]):
            raise ValueError(f"Message '{message_id}' is no run proposal of conversation '{conversation_id}'")
        used = conn.execute("SELECT run_id FROM runs WHERE started_from_message_id = ?", (message_id,)).fetchone()
        if used:
            raise StateConflictError(f"Proposal '{message_id}' already started run '{used['run_id']}'")
        if self_start_brain is None:
            return
        conversation = conn.execute(
            "SELECT autonomy FROM conversations WHERE conversation_id = ?", (conversation_id,),
        ).fetchone()
        if conversation is None or conversation["autonomy"] != "full":
            raise StateConflictError("The conversation is not full-auto: the operator starts the proposal")
        brain = conn.execute(
            "SELECT lease_holder, turn_conversation_id FROM brains WHERE brain_id = ?", (self_start_brain,),
        ).fetchone()
        if brain is None or not brain["lease_holder"] or brain["turn_conversation_id"] != conversation_id:
            raise StateConflictError(
                "A Brain starts a run only in the managed turn of its conversation: the operator starts the proposal"
            )
        diag = conn.execute(
            "SELECT payload_json FROM node_diagnostics WHERE diag_id = ?", (brain["lease_holder"],),
        ).fetchone()
        seqs = [int(seq) for seq in self.storage.loads(diag["payload_json"] if diag else None, {}).get("event_seqs") or []]
        asked = conn.execute(
            f"SELECT MAX(seq) FROM events WHERE seq IN ({', '.join('?' for _ in seqs)}) AND event_type = 'brain.message'"
            " AND json_extract(event_json, '$.payload.conversation_id') = ?", (*seqs, conversation_id),
        ).fetchone()[0] if seqs else None
        if asked is None:
            raise StateConflictError("This turn answers no operator message: the operator starts the proposal")
        later = conn.execute(
            "SELECT run_id FROM events WHERE event_type = 'run.started' AND seq > ? AND run_id IN "
            "(SELECT run_id FROM runs WHERE conversation_id = ?) LIMIT 1", (asked, conversation_id),
        ).fetchone()
        if later:
            raise StateConflictError(
                f"Run '{later['run_id']}' already started after the operator's last message: the operator starts the next"
            )

    def _plan_empty_conversation_runs_in_tx(
        self, conn: Connection, brain_id: str, conversation_id: str,
    ) -> list[dict[str, Any]]:
        """A run the Brain started in its turn but gave no tasks gets one planning request at the end of the turn, so
        the next turn plans it instead of the empty run holding the conversation's only run slot."""
        placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        rows = conn.execute(
            f"""
            SELECT run_id, project_id, title, goal FROM runs
            WHERE conversation_id = ? AND owner_brain_id = ? AND status IN ({placeholders})
              AND NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.run_id = runs.run_id)
              AND NOT EXISTS (
                  SELECT 1 FROM events WHERE events.run_id = runs.run_id AND events.event_type = 'run.planning_requested'
              )
            """,
            (conversation_id, brain_id, *OPEN_RUN_STATUSES),
        ).fetchall()
        return [self._emit_run_planning_requested(
            conn, project_id=row["project_id"], run_id=row["run_id"], title=row["title"], goal=row["goal"],
            brain_id=brain_id, conversation_id=conversation_id,
        ) for row in rows]

    @staticmethod
    def _clean_proposal(proposal: Any) -> dict[str, str]:
        """`propose_run` of a Brain reply: a goal and an optional title (docs/14 §3.2)."""
        if not isinstance(proposal, dict) or set(proposal) - {"title", "goal"}:
            raise ValueError("propose_run takes a goal and an optional title")
        goal, title = str(proposal.get("goal") or "").strip(), str(proposal.get("title") or "").strip()
        if not goal:
            raise ValueError("propose_run needs a goal")
        if len(goal) > 4000 or len(title) > 200:
            raise ValueError("propose_run: the goal is at most 4000 characters and the title at most 200")
        return {"title": title or _title_from(goal) or DEFAULT_TITLE, "goal": goal}

    def _dispatch_targets(self, project_id: str, brain_id: str) -> list[str]:
        """The agents this Brain may dispatch to in this project now (the canvas policy): the choices offered."""
        policy = self.get_topology_policy(project_id) or {}
        allow_self_edit = self.get_brain_config(brain_id)["allow_self_edit"]
        return self._brain_dispatch_targets(policy, brain_id, self._brain_agent_id(brain_id), allow_self_edit)

    def _clean_allowed_agents(self, row: Any, agents: Any) -> list[str]:
        if not isinstance(agents, list) or not all(isinstance(agent, str) and agent.strip() for agent in agents):
            raise ValueError("allowed_agents must be a list of agent IDs")
        agents = list(dict.fromkeys(agent.strip() for agent in agents))
        targets = self._dispatch_targets(row["project_id"], row["brain_id"]) if agents else []
        unknown = [agent for agent in agents if agent not in targets]
        if unknown:
            raise ValueError(
                f"The conversation's Brain cannot dispatch to {', '.join(unknown)}; "
                f"it may use: {', '.join(targets) or 'no agent'}"
            )
        return agents

    def _clean_verification(self, project_id: str, commands: Any) -> list[dict[str, Any]]:
        """Commands in the shape of the project's default verification commands, checked by its schema."""
        if not isinstance(commands, list) or not all(isinstance(command, dict) for command in commands):
            raise ValueError("verification must be a list of commands")
        if commands:
            project = self.get_project(project_id) or {}
            validate_payload("project.schema.json", {**project["config"], "default_verification_commands": commands})
        return commands

    def _require_run_agent_in_tx(self, conn: Connection, run_id: str, target_agent: str, brain_id: str | None) -> None:
        """A Brain dispatches only to the agents the operator allowed for the run (the conversation's choice)."""
        if brain_id is None:
            return
        row = conn.execute("SELECT allowed_agents_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        allowed = self.storage.loads(row["allowed_agents_json"], None) if row else None
        if allowed and target_agent not in allowed:
            raise PolicyViolationError(
                f"Run '{run_id}' may dispatch only to {', '.join(allowed)} (the operator's choice for its "
                f"conversation); '{target_agent}' is not one of them"
            )

    def _writable_conversation(self, conversation_id: str) -> dict[str, Any]:
        if conversation_id.startswith(LEGACY_PREFIX):
            raise StateConflictError("An earlier run is read-only here; start a new conversation to continue")
        with self.storage.transaction() as conn:
            row = self._require_conversation_in_tx(conn, conversation_id, open_only=True)
            self._require_governed_conversation_in_tx(conn, row)
            return dict(row)

    @staticmethod
    def _not_governing_reason(project_id: str, canvas_id: str, governing: str | None) -> str:
        now = f"canvas '{governing}' governs it now" if governing else "no canvas governs it now"
        return (
            f"Canvas '{canvas_id}' does not govern project '{project_id}' ({now}). "
            f"Make '{canvas_id}' the project's governing canvas first"
        )

    def _require_governed_conversation_in_tx(self, conn: Connection, row) -> None:
        """F61 ⑥: a conversation takes messages and starts work only while its canvas governs its project.

        It stays readable. One with no canvas recorded (created while no canvas governed the project, or before
        canvases were recorded and never backfilled) follows the project and is not restricted.
        """
        canvas_id = row["canvas_id"]
        if not canvas_id:
            return
        governing = self._governing_canvas_in_tx(conn, row["project_id"])
        if governing != canvas_id:
            raise StateConflictError(
                f"Conversation '{row['conversation_id']}' can be read but not continued: "
                + self._not_governing_reason(row["project_id"], canvas_id, governing)
            )

    @staticmethod
    def _message_conversation_in_tx(
        conn: Connection, brain_id: str, project_id: str, in_reply_to: str | None, run_id: str | None,
        *, from_brain: bool = False,
    ) -> str | None:
        """The conversation a message belongs to: that of the message it answers, else that of its run.

        A Brain message that names neither belongs to the conversation of the managed turn the Brain is in, if any.
        """
        if in_reply_to:
            row = conn.execute(
                "SELECT m.conversation_id FROM brain_messages m JOIN conversations c"
                " ON c.conversation_id = m.conversation_id AND c.brain_id = m.brain_id"
                " WHERE m.message_id = ? AND m.brain_id = ? AND m.project_id = ?",
                (in_reply_to, brain_id, project_id),
            ).fetchone()
            if row:
                return row["conversation_id"]
        if run_id:
            row = conn.execute(
                "SELECT r.conversation_id FROM runs r JOIN conversations c ON c.conversation_id = r.conversation_id"
                " WHERE r.run_id = ? AND r.project_id = ? AND c.brain_id = ?",
                (run_id, project_id, brain_id),
            ).fetchone()
            if row:
                return row["conversation_id"]
        if from_brain and not in_reply_to and not run_id:
            row = conn.execute(
                "SELECT c.conversation_id FROM brains b JOIN conversations c ON c.conversation_id = b.turn_conversation_id"
                " WHERE b.brain_id = ? AND b.lease_holder IS NOT NULL AND c.project_id = ?",
                (brain_id, project_id),
            ).fetchone()
            if row:
                return row["conversation_id"]
        return None

    def _conversation_event(
        self, conn: Connection, event_type: str, project_id: str, conversation_id: str, brain_id: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._emit_event(
            conn=conn, event_type=event_type, severity="INFO", project_id=project_id,
            actor_kind="human", actor_id="operator",
            summary=f"Conversation '{conversation_id}' {event_type.split('.', 1)[1]}",
            payload={"conversation_id": conversation_id, "brain_id": brain_id, **(extra or {})},
        )

    @staticmethod
    def _last_event_at(conn: Connection, run_ids: list[str]) -> str | None:
        if not run_ids:
            return None
        row = conn.execute(
            "SELECT occurred_at FROM events WHERE seq = ("
            f"SELECT MAX(seq) FROM events WHERE run_id IN ({', '.join('?' for _ in run_ids)}))",
            run_ids,
        ).fetchone()
        return row["occurred_at"] if row else None

    def _conversation_view(self, conn: Connection, row: dict[str, Any]) -> dict[str, Any]:
        runs = conn.execute(
            "SELECT run_id, status FROM runs WHERE conversation_id = ? ORDER BY started_at", (row["conversation_id"],),
        ).fetchall()
        run_ids = [r["run_id"] for r in runs]
        unread = conn.execute(
            "SELECT COUNT(*) FROM brain_messages WHERE conversation_id = ? AND direction = 'from_brain'"
            " AND notify_only = 0 AND read_at IS NULL",
            (row["conversation_id"],),
        ).fetchone()[0]
        active = next((r["run_id"] for r in runs if r["status"] in OPEN_RUN_STATUSES), None)
        # F61: read-only while its canvas does not govern the project (`_require_governed_conversation_in_tx`).
        governing = self._governing_canvas_in_tx(conn, row["project_id"])
        return {
            "conversation_id": row["conversation_id"], "project_id": row["project_id"], "brain_id": row["brain_id"],
            "title": row["title"], "autonomy": row["autonomy"], "state": _derived_state([r["status"] for r in runs]),
            "run_ids": run_ids, "active_run_id": active, "unread": unread, "legacy": False,
            "read_only": bool(row.get("canvas_id")) and row["canvas_id"] != governing,
            "canvas_id": row.get("canvas_id"), "governing_canvas_id": governing,
            # F49: the timer rule that opened it, and that rule's name now (None once the rule is deleted).
            "rule_id": row.get("rule_id"),
            "rule_name": self.timer_rule_names([row["rule_id"]]).get(row["rule_id"]) if row.get("rule_id") else None,
            **self._run_choices(row),
            "created_at": row["created_at"], "archived_at": row["archived_at"],
            "last_activity_at": max(filter(None, (row["updated_at"], self._last_event_at(conn, run_ids)))),
        }

    def _run_choices(self, row: dict[str, Any]) -> dict[str, Any]:
        """The agents and default verification chosen for a conversation or run (None: the defaults)."""
        return {
            "allowed_agents": self.storage.loads(row.get("allowed_agents_json"), None),
            "verification": self.storage.loads(row.get("verification_json"), None),
        }

    def _legacy_view(self, conn: Connection, run: dict[str, Any]) -> dict[str, Any]:
        unread = conn.execute(
            "SELECT COUNT(*) FROM brain_messages WHERE run_id = ? AND conversation_id IS NULL"
            " AND direction = 'from_brain' AND notify_only = 0 AND read_at IS NULL",
            (run["run_id"],),
        ).fetchone()[0]
        return {
            "conversation_id": LEGACY_PREFIX + run["run_id"], "project_id": run["project_id"],
            "brain_id": run["owner_brain_id"], "title": run["title"], "autonomy": run["autonomy"],
            "state": _derived_state([run["status"]]), "run_ids": [run["run_id"]],
            "active_run_id": run["run_id"] if run["status"] in OPEN_RUN_STATUSES else None, "unread": unread,
            "legacy": True, "read_only": True, **self._run_choices(run),
            "canvas_id": run.get("canvas_id"), "governing_canvas_id": self._governing_canvas_in_tx(conn, run["project_id"]),
            "created_at": run["started_at"], "archived_at": run["archived_at"],
            "last_activity_at": self._last_event_at(conn, [run["run_id"]]) or run["started_at"],
        }

    def _feed_cards(self, events: list[dict[str, Any]], *, can_start: bool = False) -> list[dict[str, Any]]:
        """Cards for `events`. `can_start` says whether the conversation can start a run now (no open run, not
        archived): a proposal that has not started one is startable only then, so Studio never offers a refused start."""
        message_ids = [e["payload"]["message_id"] for e in events if e["event_type"] in ("brain.message", "brain.reply")]
        task_ids = sorted({e["task_id"] for e in events if e.get("task_id")})
        run_ids = sorted({e["run_id"] for e in events if e.get("run_id")})
        messages = self._rows_by("brain_messages", "message_id", message_ids)
        tasks = self._rows_by("tasks", "task_id", task_ids)
        runs = self._rows_by("runs", "run_id", run_ids)
        started = self._rows_by(
            "runs", "started_from_message_id", [mid for mid, m in messages.items() if m.get("proposal_json")],
        )
        ended = self._task_counts(sorted({
            e["run_id"] for e in events if e["event_type"] in ("run.completed", "run.aborted") and e.get("run_id")
        }))
        reports = self._rows_by("milestone_reports", "report_id", [
            e["payload"]["report_id"] for e in events
            if e["event_type"] == "run.milestone_report" and (e.get("payload") or {}).get("report_id") is not None
        ])

        def task_line(task_id: str) -> dict[str, Any]:
            task = tasks.get(task_id) or {}
            explore = is_explore(self.storage.loads(task.get("spec_json"), {}))
            return {"task_id": task_id, "title": task.get("title"), "target_agent": task.get("target_agent"),
                    **({"explore": True} if explore else {})}

        cards: list[dict[str, Any]] = []
        for event in events:
            event_type, payload = event["event_type"], event.get("payload") or {}
            base = {"seq": event["seq"], "at": event.get("occurred_at"), "run_id": event.get("run_id")}
            if event_type in ("brain.message", "brain.reply"):
                message = messages.get(payload["message_id"])
                if message is None:
                    continue
                text = message["text"]
                card = {**base, "kind": "operator_message" if event_type == "brain.message" else "brain_reply",
                        "message_id": message["message_id"], "text": text[:FEED_TEXT_LIMIT],
                        "truncated": len(text) > FEED_TEXT_LIMIT}
                if event_type == "brain.reply":
                    card.update(in_reply_to=message["in_reply_to"], notify_only=bool(message["notify_only"]))
                    if message.get("kind") == "turn_reply":
                        # F55: a managed turn's last message; `after_reply` when the Brain answered in this turn.
                        card["turn"] = shown_turn_steps(self.storage.loads(message.get("steps_json"), None)) or {
                            "steps": [], "count": 0, "after_reply": False,
                        }
                    if message.get("proposal_json"):
                        run_id = (started.get(message["message_id"]) or {}).get("run_id")
                        card["proposal"] = {
                            **self.storage.loads(message["proposal_json"], {}), "run_id": run_id,
                            "startable": run_id is None and can_start,
                        }
                cards.append(card)
            elif event_type in _MERGED_CARDS:
                kind = _MERGED_CARDS[event_type]
                if event_type == "task.created" and payload.get("status") == "AWAITING_APPROVAL":
                    kind = "plan_proposed"
                if payload.get("exploration"):
                    kind = "explored"  # F69: accepted without merging, so never shown among the merged tasks
                last = cards[-1] if cards else None
                if last and last["kind"] == kind and last["run_id"] == event.get("run_id"):
                    last["tasks"].append(task_line(event["task_id"]))
                else:
                    cards.append({**base, "kind": kind, "tasks": [task_line(event["task_id"])]})
                if event_type == "task.accepted" and payload.get("auto_merged_unreviewed"):
                    cards[-1]["auto_merged"] = True
            elif event_type in _EVENT_CARDS:
                card = {**base, "kind": _EVENT_CARDS[event_type], "summary": str(event.get("summary") or "")[:300]}
                if event.get("task_id"):
                    card["task"] = task_line(event["task_id"])
                if event_type == "run.started":
                    run = runs.get(event["run_id"]) or {}
                    card.update(title=run.get("title"), goal=str(run.get("goal") or "")[:FEED_TEXT_LIMIT],
                                autonomy=run.get("autonomy"), from_message_id=payload.get("from_message_id"),
                                **self._run_choices(run),
                                started_by="operator" if (event.get("actor") or {}).get("id") == "operator"
                                else "brain")
                elif event_type == "task.submitted":
                    card["digest"] = payload.get("digest")
                elif event_type in ("task.rejected", "run.dag_rejected"):
                    card["feedback"] = str(payload.get("feedback") or "")[:500]
                    card["by"] = (event.get("actor") or {}).get("id")
                elif event_type == "task.escalated" and payload.get("kind") == "scope_override":
                    # Not a hand-off: the record that the operator accepted changes outside the task's scope.
                    card["kind"] = "scope_override"
                    card["files"] = list(payload.get("files") or [])[:20]
                elif event_type == "task.escalated":
                    card["reasons"] = payload.get("reasons") or ([payload["kind"]] if payload.get("kind") else [])
                elif event_type == "task.failed_exhausted":
                    # Why it failed, as names only: the last report's status and the checks that did not pass.
                    card["report_status"] = payload.get("report_status")
                    card["failed_checks"] = [
                        str(check["name"])[:80] for check in ((payload.get("digest") or {}).get("checks") or [])
                        if check.get("name") and not check.get("passed") and not check.get("skipped")
                    ]
                elif event_type == "run.verifying":
                    if payload.get("node_id"):
                        card["node_id"] = payload["node_id"]
                    if payload.get("preferred_node_id") and payload.get("fallback_reason"):
                        card["preferred_node_id"] = payload["preferred_node_id"]
                        card["fallback_reason"] = payload["fallback_reason"]
                elif event_type == "run.verification_failed":
                    card["failed_checks"] = payload.get("failed_checks")
                elif event_type in ("run.completed", "run.aborted"):
                    # Plain-language outcome from the run's tasks as they stand (a retried task counts once).
                    card["counts"] = ended.get(event["run_id"], {"accepted": 0, "failed": 0, "cancelled": 0})
                    check = payload.get("closing_check") or {}
                    if event_type == "run.completed" and check and check.get("status") != "PASSED":
                        card["closing_check"] = {
                            "status": check.get("status"), "finished_by": check.get("finished_by"),
                            "reason": str(check.get("reason") or check.get("summary") or "")[:300],
                        }
                    if payload.get("closing_check_skipped"):
                        card["check_skipped"] = True  # B127: no task merged a commit, so there was nothing to verify
                    if event_type == "run.aborted":
                        card["by"] = (event.get("actor") or {}).get("id")
                        card["reason"] = str((runs.get(event["run_id"]) or {}).get("paused_reason") or "")[:300]
                elif event_type == "run.pr_opened":
                    # F45: a link only to GitHub's own page over https; the PR itself is the source of truth.
                    url = str(payload.get("pr_url") or "")
                    card.update(pr_number=payload.get("pr_number"), pr_url=url if url.startswith("https://") else "",
                                updated=bool(payload.get("updated")), head_branch=payload.get("head_branch"),
                                base_branch=payload.get("base_branch"))
                elif event_type == "run.pr_failed":
                    card.update(outcome=payload.get("outcome"), reason=str(payload.get("reason") or "")[:300])
                elif event_type == "run.milestone_report":
                    report = reports.get(payload.get("report_id")) or {}
                    card.update(title=report.get("title") or "",
                                text=str(report.get("summary_md") or "")[:REPORT_TEXT_LIMIT])
                cards.append(card)
        return cards

    def _task_counts(self, run_ids: list[str]) -> dict[str, dict[str, int]]:
        if not run_ids:
            return {}
        counts: dict[str, dict[str, int]] = {}
        groups = {"ACCEPTED": "accepted", "FAILED_EXHAUSTED": "failed", "CANCELLED": "cancelled", "DROPPED": "cancelled"}
        for row in self.storage.query_all(
            "SELECT run_id, status, COALESCE(json_extract(spec_json, '$.explore'), 0) AS explore, COUNT(*) AS n"
            f" FROM tasks WHERE run_id IN ({', '.join('?' for _ in run_ids)})"
            " GROUP BY run_id, status, explore", tuple(run_ids),
        ):
            line = counts.setdefault(row["run_id"], {"accepted": 0, "failed": 0, "cancelled": 0})
            if row["status"] == "ACCEPTED" and row["explore"]:
                line["explored"] = row["n"]  # F69: `accepted` means merged here
            elif row["status"] in groups:
                line[groups[row["status"]]] += row["n"]
        return counts

    def _rows_by(self, table: str, key: str, values: list[str]) -> dict[str, dict[str, Any]]:
        if not values:
            return {}
        rows = self.storage.query_all(
            f"SELECT * FROM {table} WHERE {key} IN ({', '.join('?' for _ in values)})", tuple(values),
        )
        return {row[key]: row for row in rows}

    def _conversation_state(self, view: dict[str, Any]) -> dict[str, Any]:
        brain = self.storage.query_one(
            "SELECT brain_id, driver_state, driver_detail, driver_detail_i18n, managed, lease_holder, turn_conversation_id,"
            " turn_steps_json"
            " FROM brains WHERE brain_id = ?", (view["brain_id"],),
        ) if view["brain_id"] else None
        # F54: whether the Brain's running turn is about this conversation (else it is busy elsewhere).
        turn_here = bool(brain and brain["lease_holder"]) and brain["turn_conversation_id"] == view["conversation_id"]
        state: dict[str, Any] = {
            "brain": {
                "brain_id": brain["brain_id"], "managed": bool(brain["managed"]), "driver_state": brain["driver_state"],
                "driver_detail": stored(brain["driver_detail"], brain["driver_detail_i18n"]), "turn_here": turn_here,
                "stopped": _stopped_reason(brain),
                # F55: that turn's latest steps as its Worker reports them (none from a Worker older than F55).
                "steps": shown_turn_steps(self.storage.loads(brain["turn_steps_json"], None)) if turn_here else None,
            } if brain else None,
            "run": None, "awaiting_approval": [], "in_review": [], "needs_decision": [], "running": [],
            # The agents the Brain may dispatch to now: what the operator can choose from for this conversation.
            "dispatch_targets": (
                self._dispatch_targets(view["project_id"], view["brain_id"]) if brain and not view["legacy"] else []
            ),
        }
        # F45: whether finished runs can become GitHub pull requests, and where each run's request stands now. Cards
        # are never fetched twice, so the run-end card's button reads this.
        # F67: a project created from a git address on another host has nowhere to open one; the card says so.
        project = self.get_project(view["project_id"])
        target = self.pull_request_target(project) if project else None
        state["github_pr"] = bool(target and target["available"] and target["enabled"])
        state["pull_request_unavailable"] = (
            {"reason": target["reason"], "host": target["host"]} if target and not target["available"] else None
        )
        state["pull_requests"] = {
            row["run_id"]: {
                **row, "pr_url": row["pr_url"] if str(row["pr_url"] or "").startswith("https://") else None,
            }
            for row in self.storage.query_all(
                f"SELECT run_id, status, pr_number, pr_url, outcome FROM run_pull_requests"
                f" WHERE run_id IN ({', '.join('?' for _ in view['run_ids'])})", tuple(view["run_ids"]),
            )
        } if view["run_ids"] else {}
        run_id = view["active_run_id"]
        if run_id is None:
            return state
        run = self.storage.query_one("SELECT run_id, title, status, autonomy FROM runs WHERE run_id = ?", (run_id,))
        tasks = self.storage.query_all(
            "SELECT task_id, title, target_agent, status, needs_operator, json_extract(spec_json, '$.explore') AS explore"
            " FROM tasks WHERE run_id = ?"
            " AND archived_at IS NULL ORDER BY created_at",
            (run_id,),
        )
        deps: dict[str, list[str]] = {}
        for dep in self.storage.query_all(
            "SELECT d.task_id, d.depends_on_task_id FROM task_deps d JOIN tasks t ON t.task_id = d.task_id"
            " WHERE t.run_id = ? ORDER BY d.depends_on_task_id",
            (run_id,),
        ):
            deps.setdefault(dep["task_id"], []).append(dep["depends_on_task_id"])
        counts: dict[str, int] = {}
        for task in tasks:
            counts[task["status"]] = counts.get(task["status"], 0) + 1
        explored = sum(1 for task in tasks if task["explore"] and task["status"] == "ACCEPTED")
        state["run"] = {**dict(run), "task_counts": counts, **({"explored": explored} if explored else {})}
        with self.storage.transaction() as conn:
            growth = plan_growth(conn, run_id)
        if growth:  # F57: tasks wait for the operator because the Brain added many to its plan
            state["plan_growth"] = growth
        progress = self.active_task_progress(project_id=view["project_id"])
        for task in tasks:
            line = {"task_id": task["task_id"], "title": task["title"], "target_agent": task["target_agent"],
                    **({"explore": True} if task["explore"] else {})}
            if task["status"] == "AWAITING_APPROVAL":
                state["awaiting_approval"].append({**line, "depends_on": deps.get(task["task_id"], [])})
            elif task["status"] == "IN_REVIEW":
                # An escalated task waits for the operator even where the Brain reviews (semi-auto).
                state["in_review"].append({**line, "needs_operator": bool(task["needs_operator"])})
            elif task["status"] in ("NEEDS_DECISION", "MERGE_CONFLICT"):
                state["needs_decision"].append({**line, "status": task["status"]})
            elif task["status"] in ("LEASED", "RUNNING", "MERGE_VERIFYING"):
                state["running"].append({**line, "status": task["status"], "progress": progress.get(task["task_id"])})
        return state
