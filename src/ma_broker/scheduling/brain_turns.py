"""F35/B81: event-driven managed turns for Codex, AGY and Claude Brains.

docs/12-brain.md §3.3. One session is driven by one party at a time:

- An interactive process takes over by waiting for events (`await_events`) after the last managed turn ended, and is
  alive while its MCP calls keep the Brain's heartbeat (`last_seen_at`) fresh. One that only looks something up
  takes nothing over. While it is alive the Broker starts no turn, and the events meanwhile belong to it.
- A managed turn holds the Brain lease (`lease_holder` = the turn's diagnostic ID) from start to result. Handover
  happens only between turns. A lease past `lease_expires_at` is reclaimed and counts as a failed turn.
- Turns are bounded (invariant 7): a per-turn timeout enforced by the Worker and by the lease, and a consecutive
  failure count that opens the Brain's circuit breaker (`CIRCUIT_OPEN`) until the operator re-enables it or
  gives its Agent another model (one more turn then).
- F54: a turn handles one thread, the events of one operator conversation (its runs and messages) or the Brain's
  events outside conversations. Each conversation resumes its own CLI session (`conversations.session_id`); the
  Brain's session (`brains.session_id`, with the B92 fresh session per new batch) serves the other events only.
- F72, fewer tokens: every request reads the session's whole context again, so a turn is worth saving. Reviews wait
  for each other while more work of their run is under way (`_holds_reviews_in_tx`), a run whose report is written
  does not wake the Brain when it completes, and a conversation starts a new batch in a fresh session once its
  context is large (`SESSION_CONTEXT_LIMIT`), with what was said carried over.
- The Brain's instructions (its duties and the canvas topology, `brain_instructions`) travel with the session, not
  in a file in its working directory: a turn's prompt carries them when its session has not read the current
  version. The Brain's own session and each conversation's are separate slots (`instructions_hash`); a fresh
  session always gets them, and only a turn that succeeded records them as read.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property
from sqlite3 import Connection
from typing import Any

from ma_broker.scheduling.common import ACTIONABLE_EVENT_TYPES, StateConflictError, event_decision_fields
from ma_broker.scheduling.events import matches_awaited_event
from ma_broker.scheduling.lifecycle import OPEN_RUN_STATUSES
from ma_broker.scheduling.task_scope import review_blocks_queued_in_tx
from ma_core.config import utc_now_iso
from ma_core.messages import columns, english, msg
from ma_core.usage import CONTEXT_DROP_RATIO, add_usage


TURN_EXECUTORS = frozenset({"codex", "agy", "claude_code"})
BRAIN_TURN_TIMEOUT_SEC = 900
# The lease outlives the Worker's own timeout by enough to report a killed turn before it is reclaimed.
BRAIN_TURN_LEASE_GRACE_SEC = 120
BRAIN_TURN_MAX_FAILURES = 3
BRAIN_TURN_RETRY_BACKOFF_SEC = 60
# A turn that ended on a used-up provider limit does not count as a failure: the Brain waits for the reset time the
# provider named, else tries again after these delays, the last one repeated. Invariant 7: at most so many waits in a
# row, then the breaker opens like after other failures.
QUOTA_RETRY_SEC = (900, 1800, 3600)
QUOTA_MAX_WAITS = 24
QUOTA_RESET_MARGIN_SEC = 60
QUOTA_LONGEST_RESET_SEC = 8 * 86400  # weekly windows are the longest; a later time was misread
# An in-flight await keeps the interactive session alive independently of this heartbeat window.
INTERACTIVE_HEARTBEAT_SEC = 330
TURN_EVENT_LIMIT = 20
BRAIN_QUOTA_REFRESH_TIMEOUT_SEC = 20
_SESSION_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
# F55: what the Broker keeps of a turn's last message and steps (the Worker cuts them the same way).
TURN_REPLY_LIMIT = 2000
TURN_STEPS_KEPT = 40
TURN_STEP_CHARS = 160
TURN_LIVE_STEPS = 5
# B149: at most this many changes are prepared on the Brain's machine for one turn.
TURN_REVIEW_LIMIT = 20
# F72: a finished task waits at most this long for the run's other tasks, so the Brain reviews them in one turn.
REVIEW_HOLD_SEC = 600
# F72: a conversation's new batch gets a fresh session when the old one's context is larger than this.
SESSION_CONTEXT_LIMIT = 100_000
CARRIED_MESSAGES = 12
CARRIED_MESSAGE_CHARS = 500
CARRIED_REPORT_CHARS = 1500
REVIEW_FETCH_CAPABILITY = "brain.review_fetch"
# How a turn's prompt gives the Brain its instructions: the whole text ("inline"), a pointer to the tool that returns
# it ("tool": AGY takes its prompt as a command-line argument, which Windows limits), or nothing new ("read").
INSTRUCTIONS_TOOL_EXECUTORS = frozenset({"agy"})
_SUPERSEDES = (
    "replace any earlier copy in this conversation and any 'Multi-Agent Topology' block that an older version wrote "
    "into an instruction file (CLAUDE.local.md, AGENTS.md, GEMINI.md) in this directory"
)
UNREAD_REVIEW_REASON = (
    "The change could not be fetched to the Brain's machine, so the Brain cannot have read it: the operator reviews it"
)


def _utc_minute(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")


def _turn_quota(raw: Any) -> tuple[str, float | None] | None:
    """A Worker's report that the turn ended on a used-up limit; None without one or when it cannot be read."""
    from ma_broker.scheduling.brain_stall import _brain_quota

    try:
        detail, resume_at = _brain_quota(raw)
    except ValueError:
        return None
    return (detail, resume_at) if detail else None


@dataclass
class _TurnQuotaRefresh:
    brain_id: str
    node_id: str
    event_seq: int
    deadline: float
    diag_ids: list[str]
    queued: list[dict[str, Any]]


def brain_turn_prompt(
    project_ids: list[str], events: list[dict[str, Any]], last_event_seq: int, *, wake: bool,
    conversation_id: str | None = None, chat: str | None = None, carried: str = "",
    instructions: str | None = None, instructions_delivery: str = "read", turn_project: str | None = None,
) -> str:
    """Build a managed turn prompt with pending event summaries, decision details, and the cursor.

    `turn_project`: the one project this turn is about (its conversation's, or the only project of its events), so
    the turn reads that project's snapshot and not every project's.

    `chat` is set for a conversation without an open run: "full" when the turn may start a proposal itself (a
    full-auto conversation, answering an operator message), otherwise "propose". `carried`: what a fresh session
    needs to know of its conversation. `instructions_delivery`: "inline" (with the text in `instructions`), "tool",
    "read" (this session has the current version) or "none" (no canvas has the Brain's Agent as a Brain).
    """
    lines = ["BrainSwat managed Brain turn. You are the Brain here: work as your Brain instructions say."]
    if instructions_delivery == "inline":
        lines += [
            f"Your Brain instructions are between the <brain-instructions> tags below. They {_SUPERSEDES}.",
            "<brain-instructions>", str(instructions or "").strip(), "</brain-instructions>",
        ]
    elif instructions_delivery == "tool":
        lines.append(
            "Call get_brain_instructions before anything else: its result is your Brain instructions (your duties and "
            f"the canvas topology). They {_SUPERSEDES}."
        )
    elif instructions_delivery == "none":
        lines.append("No canvas has your Agent as a Brain, so no Brain instructions are published for you.")
    else:
        lines.append(
            "You read them earlier in this conversation. If they are no longer in your context, call "
            "get_brain_instructions."
        )
    lines.append(f"Broker project IDs: {', '.join(project_ids)}.")
    if conversation_id:
        lines.append(
            f"This turn belongs to operator conversation {conversation_id}; answer its messages with reply_to_operator."
        )
        if chat == "full":
            lines.append(
                "It has no running batch and is full-auto: answer, or set propose_run on your reply to start a run at "
                "once, then submit its tasks in this turn."
            )
        elif chat:
            lines.append(
                "It has no running batch: do not start runs or add tasks; to start new work, set propose_run on your "
                "reply and the operator starts it. Reviews, retrying a failed task of its last run, and recording a note "
                "(remember_note) stay yours."
            )
    if carried:
        lines.append(carried)
    if events:
        lines.append("Events waiting for your decision (seq, type, run/task, summary, and any details):")
        for evt in events:
            where = "/".join(part for part in (evt.get("run_id"), evt.get("task_id")) if part) or "-"
            lines.append(f"- #{evt['seq']} {evt['event_type']} {where}: {str(evt.get('summary') or '')[:200]}")
            details = event_decision_fields(evt, message_text_limit=1000)
            details.pop("run_id", None)
            details.pop("owner_brain_id", None)
            if details:
                lines.append(f"  {json.dumps(details, ensure_ascii=False)}")
    elif wake:
        lines.append("Check your owned runs for planning or unfinished decisions, and handle pending operator messages.")
    first = (
        f"Call get_project_snapshot for {turn_project} first: this turn is about that project, and another project's "
        "snapshot is needed only when its work is." if turn_project in project_ids and len(project_ids) > 1
        else "Call get_project_snapshot first."
    )
    lines += [
        f"{first} Then act with the ma-broker tools (review, accept, reject, dispatch, reply_to_operator). Do not "
        "edit files.",
    ]
    if not chat:  # B158: a turn with a run to drive; a conversation without one may not add tasks
        lines.append(
            "Before you end the turn, look at the whole run and not only at these events: when the snapshot's "
            "agents_now shows a free executor and the run has work that does not depend on what is running, dispatch "
            "it now."
        )
    lines += [
        "When you accept the last open task of a run, write its milestone report in this turn and report to the operator "
        "once: no further turn comes for a run that then completes without problems.",
        f"Do not wait for new events: when you have acted, end this turn. The Broker wakes you for the next ones. "
        f"If you call await_events, pass after_event_seq={last_event_seq} and timeout_sec=0.",
        # F55: the turn's last words reach the chat too; after a sent reply they only repeated it (and stay in the
        # session for every later turn to read).
        "When you have told the operator the result with reply_to_operator in this turn, end with one short line "
        "and do not repeat it.",
    ]
    return "\n".join(lines)


class BrainTurnsMixin:
    @staticmethod
    def _turn_project_in_tx(conn: Connection, conversation_id: str | None, shown: list[dict[str, Any]]) -> str | None:
        """The one project a turn is about: its conversation's, else the project all its events belong to."""
        if conversation_id is not None:
            row = conn.execute(
                "SELECT project_id FROM conversations WHERE conversation_id = ?", (conversation_id,),
            ).fetchone()
            return row["project_id"] if row else None
        projects = {evt.get("project_id") for evt in shown} - {None, "_global"}
        return projects.pop() if len(projects) == 1 else None

    @cached_property
    def _turn_quota_refreshes(self) -> dict[str, _TurnQuotaRefresh]:
        return {}

    def _watch_turn_quota_refreshes(self, batches: list[_TurnQuotaRefresh]) -> None:
        for batch in batches:
            self._turn_quota_refreshes[batch.brain_id] = batch
            self._signal_quota_refreshes(batch.queued)
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                continue  # Synchronous callers can advance scheduling on their next pass.
            loop.create_task(self._resume_turn_after_quota_refresh(batch))

    async def _resume_turn_after_quota_refresh(self, batch: _TurnQuotaRefresh) -> None:
        await self._wait_for_quota_refreshes(batch.diag_ids, batch.deadline)
        if self._turn_quota_refreshes.get(batch.brain_id) is batch:
            self.schedule_brain_turns(batch.node_id)
            if self._turn_quota_refreshes.get(batch.brain_id) is batch:
                self._turn_quota_refreshes.pop(batch.brain_id)

    def _brain_interactive_alive(self, brain: dict[str, Any], now_ts: float) -> bool:
        seen = brain["last_seen_at"]
        if brain["lease_holder"] or seen is None:
            return False
        # A managed turn's own MCP calls all happen before its end; a later call comes from another process.
        finished = brain["turn_finished_at"]
        waited = brain["last_await_at"]
        if waited is None or (finished is not None and waited <= finished):
            return False
        return (finished is None or seen > finished) and (
            now_ts - seen <= INTERACTIVE_HEARTBEAT_SEC or self.brain_awaiting[brain["brain_id"]] > 0
        )

    def _brain_turn_backlog(
        self, conn: Connection, brain: dict[str, Any], upto: int,
    ) -> list[dict[str, Any]]:
        """Actionable events after the Brain's turn cursor that are addressed to it or concern a run it owns."""
        brain_id = brain["brain_id"]
        owners: dict[str, Any] = {}
        backlog: list[dict[str, Any]] = []
        for project_id in self.storage.loads(brain["project_ids_json"], []):
            rows = conn.execute(
                "SELECT seq, event_json FROM events WHERE project_id = ? AND seq > ? AND seq <= ? ORDER BY seq",
                (project_id, brain["turn_seq"], upto),
            ).fetchall()
            for row in rows:
                evt = self.storage.loads(row["event_json"])
                evt["seq"] = row["seq"]
                if not matches_awaited_event(evt, ACTIONABLE_EVENT_TYPES, brain_id):
                    continue
                payload = evt.get("payload") or {}
                if brain_id not in (payload.get("target_brain_id"), payload.get("owner_brain_id")):
                    run_id = evt.get("run_id")
                    if not run_id:
                        continue
                    if run_id not in owners:
                        run = conn.execute("SELECT owner_brain_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
                        owners[run_id] = run["owner_brain_id"] if run else None
                    if owners[run_id] != brain_id:
                        continue
                if evt["event_type"] == "run.completed" and self._completion_reported_in_tx(conn, evt, brain_id):
                    continue
                backlog.append(evt)
        backlog.sort(key=lambda evt: evt["seq"])
        return backlog

    @staticmethod
    def _completion_reported_in_tx(conn: Connection, evt: dict[str, Any], brain_id: str) -> bool:
        """F72: the run ended well and this Brain wrote its report after the last acceptance: nothing is left to do.
        Work the operator accepted, or a closing check that did not pass, still wakes the Brain."""
        return evt.get("severity") == "SUCCESS" and conn.execute(
            """SELECT 1 FROM milestone_reports m WHERE m.run_id = ? AND m.brain_id = ? AND m.created_at >= COALESCE(
                   (SELECT MAX(occurred_at) FROM events WHERE run_id = m.run_id AND event_type = 'task.accepted'), '')
               LIMIT 1""", (evt["run_id"], brain_id),
        ).fetchone() is not None

    @staticmethod
    def _holds_reviews_in_tx(conn: Connection, events: list[dict[str, Any]], now_ts: float) -> bool:
        """F72: whether a turn about finished tasks only can wait for the other tasks being worked on in their runs.

        Never when a queued task waits for one of them (it depends on it, or touches the same files), and never longer
        than REVIEW_HOLD_SEC after the first."""
        if not events or any(evt["event_type"] != "task.submitted" for evt in events):
            return False
        first = datetime.fromisoformat(events[0]["occurred_at"].replace("Z", "+00:00")).timestamp()
        if now_ts - first >= REVIEW_HOLD_SEC:
            return False
        tasks = [evt["task_id"] for evt in events]
        runs = list({evt["run_id"] for evt in events})
        if conn.execute(
            f"SELECT 1 FROM task_deps d JOIN tasks t ON t.task_id = d.task_id WHERE t.status = 'BLOCKED_DEPS'"
            f" AND d.depends_on_task_id IN ({', '.join('?' for _ in tasks)}) LIMIT 1", tasks,
        ).fetchone() or review_blocks_queued_in_tx(conn, tasks):
            return False
        return conn.execute(
            f"SELECT 1 FROM leases l JOIN tasks t ON t.task_id = l.task_id WHERE l.status = 'ACTIVE'"
            f" AND t.run_id IN ({', '.join('?' for _ in runs)}) LIMIT 1", runs,
        ).fetchone() is not None

    def _carried_context_in_tx(self, conn: Connection, conversation_id: str) -> str:
        """F72: what a fresh session of a conversation starts from: its latest messages and its last run's report."""
        rows = conn.execute(
            "SELECT direction, text FROM brain_messages WHERE conversation_id = ? AND text != ''"
            " ORDER BY created_at DESC, rowid DESC LIMIT ?", (conversation_id, CARRIED_MESSAGES),
        ).fetchall()
        report = conn.execute(
            "SELECT m.title, m.summary_md, m.run_id FROM milestone_reports m JOIN runs r ON r.run_id = m.run_id"
            " WHERE r.conversation_id = ? ORDER BY m.report_id DESC LIMIT 1", (conversation_id,),
        ).fetchone()
        if not rows and not report:
            return ""
        lines = [
            "This is a fresh session: you do not remember the earlier part of this conversation. Its latest messages, "
            "oldest first and shortened, are below; the Broker has the runs and tasks. If something you need was said "
            "earlier, ask the operator instead of guessing."
        ]
        for row in reversed(rows):
            text = " ".join(row["text"].split())
            cut = text if len(text) <= CARRIED_MESSAGE_CHARS else text[: CARRIED_MESSAGE_CHARS - 1] + "…"
            lines.append(f"- {'Operator' if row['direction'] == 'to_brain' else 'You'}: {cut}")
        if report:
            lines.append(f"Your last report ({report['run_id']}): {report['title']}\n"
                         f"{report['summary_md'][:CARRIED_REPORT_CHARS]}")
        return "\n".join(lines)

    @staticmethod
    def _event_conversation(conn: Connection, evt: dict[str, Any], runs: dict[str, str | None]) -> str | None:
        """F54: the conversation an event belongs to: its run's, else the one its payload names, else none."""
        run_id = evt.get("run_id")
        if run_id:
            if run_id not in runs:
                row = conn.execute("SELECT conversation_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
                runs[run_id] = row["conversation_id"] if row else None
            return runs[run_id]
        return (evt.get("payload") or {}).get("conversation_id") or None

    def schedule_brain_turns(self, node_id: str | None = None, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Reclaim expired turn leases and start due turns; return the started turn diagnostics."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            started, events, quota_batches = self._schedule_brain_turns(
                conn, node_id, time.time() if now_ts is None else now_ts,
            )
        self._broadcast_events(events)
        self._watch_turn_quota_refreshes(quota_batches)
        for diag in started:
            self._push_worker_signal(diag["node_id"], {"type": "diagnostic.run", "diag_id": diag["diag_id"],
                                                       "kind": "brain_turn"})
        return started

    def _schedule_brain_turns(
        self, conn: Connection, node_id: str | None, now_ts: float,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[_TurnQuotaRefresh]]:
        sql = "SELECT * FROM brains WHERE turn_executor IS NOT NULL AND revoked_at IS NULL"
        params: tuple[Any, ...] = ()
        if node_id is not None:
            sql += " AND managed_node_id = ?"
            params = (node_id,)
        started: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        quota_batches: list[_TurnQuotaRefresh] = []
        for row in conn.execute(sql, params).fetchall():
            brain = dict(row)
            if brain["lease_holder"]:
                if (brain["lease_expires_at"] or 0) > now_ts:
                    continue
                # Lease expired: the turn's result never came. Reclaim it as a failed turn.
                diag_id = brain["lease_holder"]
                summary = msg("brain.turn_timeout")
                conn.execute(
                    "UPDATE node_diagnostics SET status = 'FAILED', result_json = ?, finished_at = ?"
                    " WHERE diag_id = ? AND status IN ('PENDING', 'RUNNING')",
                    (self.storage.dumps({"status": "FAILED", "summary": english(summary), "checks": []}), utc_now_iso(), diag_id),
                )
                events += self._finish_brain_turn(
                    conn, brain, diag_id, ok=False, detail=summary, session_id=None, upto=None, now_ts=now_ts,
                )
                brain = dict(conn.execute("SELECT * FROM brains WHERE brain_id = ?", (brain["brain_id"],)).fetchone())
            if not brain["managed"] or brain["driver_state"] == "CIRCUIT_OPEN":
                continue
            upto = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
            if self._brain_interactive_alive(brain, now_ts):
                # The interactive session handles the events while it is alive.
                conn.execute(
                    "UPDATE brains SET turn_seq = MAX(turn_seq, ?), turn_wake = 0, driver_state = 'INTERACTIVE',"
                    " driver_detail = ?, driver_detail_i18n = ?, driver_updated_at = CASE WHEN driver_state = 'INTERACTIVE'"
                    " THEN driver_updated_at ELSE ? END WHERE brain_id = ?",
                    (upto, *columns(msg("brain.interactive")), utc_now_iso(), brain["brain_id"]),
                )
                continue
            if brain["driver_state"] == "FAILED" and brain["quota_resume_at"] is not None \
                    and now_ts < brain["quota_resume_at"]:
                continue  # waiting for a provider limit to lift; its events stay queued
            if brain["driver_state"] == "FAILED" and brain["turn_finished_at"] is not None and (
                now_ts - brain["turn_finished_at"] < BRAIN_TURN_RETRY_BACKOFF_SEC * max(1, brain["turn_failures"])
            ):
                continue
            backlog = self._brain_turn_backlog(conn, brain, upto)
            if not backlog and not brain["turn_wake"]:
                if brain["driver_state"] == "INTERACTIVE":
                    conn.execute(
                        "UPDATE brains SET driver_state = 'IDLE', driver_detail = ?, driver_detail_i18n = ?,"
                        " driver_updated_at = ? WHERE brain_id = ?",
                        (*columns(msg("brain.idle")), utc_now_iso(), brain["brain_id"]),
                    )
                conn.execute("UPDATE brains SET turn_seq = MAX(turn_seq, ?) WHERE brain_id = ?", (upto, brain["brain_id"]))
                continue
            shown = backlog[:TURN_EVENT_LIMIT]
            # F54: one turn, one thread (a conversation, or the events outside conversations), each with its own
            # session. The turn ends where the thread changes; later events stay queued in order.
            runs: dict[str, str | None] = {}
            conversation_id = self._event_conversation(conn, shown[0], runs) if shown else None
            for index, event in enumerate(shown):
                if index and self._event_conversation(conn, event, runs) != conversation_id:
                    shown = shown[:index]
                    break
            if conversation_id is None:
                # B92: give each new batch its own turn boundary and leave its event queued. A conversation keeps its
                # session when it starts a run, so its planning request needs no boundary.
                for index, event in enumerate(shown):
                    if index and event["event_type"] == "run.planning_requested":
                        shown = shown[:index]
                        break
            if not brain["turn_wake"] and len(shown) == len(backlog) and self._holds_reviews_in_tx(conn, shown, now_ts):
                holding = columns(msg("brain.holding", minutes=REVIEW_HOLD_SEC // 60))
                conn.execute(
                    "UPDATE brains SET driver_state = 'IDLE', driver_detail = ?, driver_detail_i18n = ?, driver_updated_at = ?"
                    " WHERE brain_id = ? AND driver_detail IS NOT ?",
                    (*holding, utc_now_iso(), brain["brain_id"], holding[0]),
                )
                continue
            refresh_event = next(
                (event for event in shown if event["event_type"] in ("run.planning_requested", "brain.message")),
                None,
            )
            if refresh_event:
                brain_id = brain["brain_id"]
                batch = self._turn_quota_refreshes.get(brain_id)
                if batch is not None and batch.event_seq == refresh_event["seq"]:
                    if time.monotonic() < batch.deadline and self._quota_refreshes_pending(batch.diag_ids):
                        continue
                    self._turn_quota_refreshes.pop(brain_id)
                else:
                    deadline = time.monotonic() + BRAIN_QUOTA_REFRESH_TIMEOUT_SEC
                    diag_ids, queued = self._queue_brain_quota_refreshes(conn, brain, now_ts, stale_only=True)
                    if diag_ids:
                        quota_batches.append(_TurnQuotaRefresh(
                            brain_id, brain["managed_node_id"], refresh_event["seq"], deadline, diag_ids, queued,
                        ))
                        continue
            cursor = upto if len(backlog) == len(shown) else shown[-1]["seq"]
            diag = self._start_brain_turn(conn, brain, shown, cursor, now_ts, events, conversation_id=conversation_id)
            started.append(diag)
            events.append(self._emit_event(
                conn=conn, event_type="brain.turn_started", severity="INFO", project_id="_global",
                actor_kind="broker", actor_id="brain_turns",
                summary=f"Brain '{brain['brain_id']}' managed turn started ({len(backlog)} pending events)",
                payload={"brain_id": brain["brain_id"], "diag_id": diag["diag_id"], "node_id": diag["node_id"]},
            ))
        return started, events, quota_batches

    def _release_turns_of_restarted_worker(self, conn: Connection, node_id: str, now_ts: float) -> list[dict[str, Any]]:
        """Fail the turns that were handed to this node's previous Worker process (status RUNNING): that process is
        gone, so their results will never come. A turn not yet handed out (PENDING) goes to the new process."""
        events: list[dict[str, Any]] = []
        rows = conn.execute(
            """SELECT b.* FROM brains b JOIN node_diagnostics d ON d.diag_id = b.lease_holder
               WHERE d.node_id = ? AND d.kind = 'brain_turn' AND d.status = 'RUNNING'""",
            (node_id,),
        ).fetchall()
        summary = msg("brain.worker_restarted")
        for row in rows:
            brain = dict(row)
            diag_id = brain["lease_holder"]
            conn.execute(
                "UPDATE node_diagnostics SET status = 'FAILED', result_json = ?, finished_at = ? WHERE diag_id = ?",
                (self.storage.dumps({"status": "FAILED", "summary": english(summary), "checks": []}), utc_now_iso(), diag_id),
            )
            events += self._finish_brain_turn(
                conn, brain, diag_id, ok=False, detail=summary, session_id=None, upto=None, now_ts=now_ts,
                counts=False,
            )
        return events

    def _start_brain_turn(
        self, conn: Connection, brain: dict[str, Any], shown: list[dict[str, Any]], cursor: int, now_ts: float,
        events: list[dict[str, Any]], *, conversation_id: str | None = None,
    ) -> dict[str, Any]:
        project_ids = self.storage.loads(brain["project_ids_json"], [])
        carried = ""
        if conversation_id is not None:
            # F54: the conversation's own session, also when it starts a run; the Brain's session is left alone.
            row = conn.execute(
                "SELECT session_id, autonomy, context_tokens, instructions_hash FROM conversations"
                " WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            session_id = row["session_id"] if row else None
            read_hash = row["instructions_hash"] if row else None
            if session_id and (row["context_tokens"] or 0) > SESSION_CONTEXT_LIMIT and not brain["turn_failures"] \
                    and any(evt["event_type"] == "run.planning_requested" for evt in shown):
                session_id = None  # F72: the new session replaces the old one when the Worker reports it
            if session_id is None:
                carried = self._carried_context_in_tx(conn, conversation_id)
            brain_session = brain["session_id"]
            open_run = conn.execute(
                f"SELECT 1 FROM runs WHERE conversation_id = ? AND status IN ({', '.join('?' for _ in OPEN_RUN_STATUSES)})"
                " LIMIT 1", (conversation_id, *OPEN_RUN_STATUSES),
            ).fetchone()
            asked = any(evt["event_type"] == "brain.message" for evt in shown)
            chat = None if open_run else ("full" if asked and row and row["autonomy"] == "full" else "propose")
        else:
            chat = None
            session_id = brain["session_id"]
            if shown and shown[0]["event_type"] == "run.planning_requested" and not brain["turn_failures"]:
                session_id = None  # B92: new batches start fresh. Retries continue the session the failed turn opened.
            brain_session = session_id
            read_hash = brain["instructions_hash"]
        # A session reads the instructions once per version: a fresh one always, a resumed one when they changed.
        current = self.brain_instructions(brain["brain_id"], conn=conn)
        if current is None:
            delivery = "none"
        elif session_id is not None and read_hash == current["prompt_hash"]:
            delivery = "read"
        else:
            delivery = "tool" if brain["turn_executor"] in INSTRUCTIONS_TOOL_EXECUTORS else "inline"
        delivered_hash = current["prompt_hash"] if current and delivery != "read" else None
        activation = self._brain_activation(brain["brain_id"]) or {}
        settings = self.storage.loads(activation.get("payload_json"), {})
        payload = {
            "brain_id": brain["brain_id"], "cli": brain["turn_executor"], "workdir": brain["managed_workdir"],
            "session_id": session_id, "timeout_sec": BRAIN_TURN_TIMEOUT_SEC, "last_event_seq": cursor,
            "event_seqs": [evt["seq"] for evt in shown], "broker_url": settings.get("broker_url"),
            # F55: events after this one happened during the turn (its `reply_to_operator` calls).
            "event_mark": int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]),
            "prompt": brain_turn_prompt(
                project_ids, shown, cursor, wake=bool(brain["turn_wake"]), conversation_id=conversation_id, chat=chat,
                carried=carried, instructions=current["markdown"] if delivery == "inline" else None,
                instructions_delivery=delivery, turn_project=self._turn_project_in_tx(conn, conversation_id, shown),
            ),
        }
        worker = conn.execute(
            "SELECT registration_json FROM worker_nodes WHERE node_id = ?", (brain["managed_node_id"],),
        ).fetchone()
        # Without it (a Worker older than B149, during an upgrade) the turn reviews as it did before.
        if worker and REVIEW_FETCH_CAPABILITY in (
            self.storage.loads(worker["registration_json"], {}).get("worker_capabilities") or []
        ):
            payload["review"] = self._review_items_in_tx(conn, brain["brain_id"], project_ids)
        agent_id = activation.get("agent_id") or brain["brain_id"]
        if brain_session != brain["session_id"]:
            events.append(self._session_changed_event(conn, brain, brain_session, "new_run"))
        diag = self._insert_node_diagnostic(conn, brain["managed_node_id"], "brain_turn", agent_id, payload, utc_now_iso())
        conn.execute(
            """UPDATE brains SET lease_holder = ?, lease_expires_at = ?, driver_state = 'TURN_RUNNING',
               driver_detail = ?, driver_detail_i18n = ?, driver_updated_at = ?, session_id = ?, turn_conversation_id = ?,
               turn_instructions_hash = ?, turn_steps_json = NULL WHERE brain_id = ?""",
            (diag["diag_id"], now_ts + BRAIN_TURN_TIMEOUT_SEC + BRAIN_TURN_LEASE_GRACE_SEC,
             # B91: Studio puts its own "turn running" label in front of this detail.
             *columns(msg("brain.turn_events", count=len(shown)) if shown else msg("brain.first_check")),
             utc_now_iso(), brain_session, conversation_id, delivered_hash, brain["brain_id"]),
        )
        return diag

    def _review_items_in_tx(self, conn: Connection, brain_id: str, project_ids: list[str]) -> list[dict[str, Any]]:
        """B149: the changes this Brain may review in the turn, which its Worker fetches before the CLI starts:
        pushed work waiting for review, then merged work the Brain has not seen. Commits only, never code."""
        if not project_ids:
            return []
        rows = conn.execute(
            f"""SELECT t.task_id, t.project_id, t.status, t.needs_operator, t.merge_commit, a.report_json FROM tasks t
                JOIN runs r ON r.run_id = t.run_id
                JOIN attempts a ON a.task_id = t.task_id AND a.project_id = t.project_id AND a.attempt_no = t.attempt_no
                WHERE r.owner_brain_id = ? AND t.project_id IN ({', '.join('?' for _ in project_ids)})
                  AND t.archived_at IS NULL AND a.report_json IS NOT NULL
                  AND (t.status IN ('IN_REVIEW', 'NEEDS_DECISION', 'MERGE_CONFLICT')
                       OR (t.status = 'ACCEPTED' AND t.merge_commit IS NOT NULL AND (
                           SELECT json_extract(e.event_json, '$.payload.auto_merged_unreviewed') FROM events e
                           WHERE e.task_id = t.task_id AND e.event_type = 'task.accepted'
                           ORDER BY e.seq DESC LIMIT 1) = 1))
                ORDER BY t.status = 'ACCEPTED', t.updated_at DESC LIMIT ?""",
            (brain_id, *project_ids, TURN_REVIEW_LIMIT),
        ).fetchall()
        items = []
        for row in rows:
            git = self.storage.loads(row["report_json"])["git"]
            if row["status"] == "ACCEPTED":
                base, head = f"{row['merge_commit']}~1", row["merge_commit"]
            elif git["pushed"] and git["head_commit"]:
                base, head = git["base_commit"], git["head_commit"]
            else:
                continue
            items.append({"project_id": row["project_id"], "task_id": row["task_id"], "base": base, "head": head,
                          "git_remote_path": f"/git/{row['project_id']}.git",
                          **({"with_operator": True} if row["needs_operator"] else {})})
        return items

    def _turn_could_read_in_tx(self, conn: Connection, brain_id: str, task_id: str, head: str) -> bool:
        """B149: whether the code of a change was on the machine where this Brain's managed turn runs.

        True without a running turn: an interactive Brain fetches by itself. Raises StateConflictError for a change
        that came in after the turn started; its event wakes the Brain again, with the code in place.
        """
        row = conn.execute(
            "SELECT d.payload_json FROM brains b JOIN node_diagnostics d ON d.diag_id = b.lease_holder"
            " WHERE b.brain_id = ?", (brain_id,),
        ).fetchone()
        if row is None:
            return True
        payload = self.storage.loads(row["payload_json"], {})
        if "review" not in payload:
            return True  # the Worker, or this turn's start, is older than B149
        if not any(item["task_id"] == task_id and item["head"] == head for item in payload["review"]):
            raise StateConflictError(
                f"Task '{task_id}' reached review after this turn started, so its code is not on this machine yet. "
                "End this turn: the Broker wakes you for it with the code in place."
            )
        return head in (payload.get("review_ready") or [])

    def _retry_stopped_brains_in_tx(self, conn: Connection, node_id: str, agent_id: str) -> None:
        """The operator gave the Agent another model: a Brain stopped by its breaker (often a used-up limit of the old
        model) gets one more turn. A failure opens the breaker again, so this stays bounded (invariant 7). The Worker
        applies the new configuration before it starts a turn handed out with it."""
        for brain in conn.execute(
            "SELECT brain_id FROM brains WHERE managed = 1 AND revoked_at IS NULL AND turn_executor IS NOT NULL"
            " AND (driver_state = 'CIRCUIT_OPEN' OR (driver_state = 'FAILED' AND quota_resume_at IS NOT NULL))"
            " AND managed_node_id = ?", (node_id,),
        ).fetchall():
            if self._brain_agent_id(brain["brain_id"]) == agent_id:
                conn.execute(
                    "UPDATE brains SET driver_state = 'IDLE', turn_failures = ?, driver_detail = ?, driver_detail_i18n = ?,"
                    " driver_updated_at = ?, quota_detail = NULL, quota_resume_at = NULL WHERE brain_id = ?",
                    (BRAIN_TURN_MAX_FAILURES - 1, *columns(msg("brain.retry_model")), utc_now_iso(), brain["brain_id"]),
                )

    def _finish_brain_turn(
        self, conn: Connection, brain: dict[str, Any], diag_id: str, *, ok: bool, detail: str | dict[str, Any],
        session_id: str | None, upto: int | None, now_ts: float, counts: bool = True,
        quota: tuple[str, float | None] | None = None,
    ) -> list[dict[str, Any]]:
        """Release the lease held by `diag_id` and record the outcome; a stale holder changes nothing. A failure
        that is not the Brain's (`counts=False`: its Worker restarted) leaves the consecutive-failure count alone.
        `quota` (the provider's words, and when its limit lifts) makes the Brain wait for that time instead."""
        if brain["lease_holder"] != diag_id:
            return []
        if session_id is not None and not _SESSION_ID.fullmatch(session_id):
            session_id = None
        quota_waits = 0 if ok else brain["turn_quota_waits"] + (1 if quota else 0)
        waiting = quota is not None and not ok and quota_waits <= QUOTA_MAX_WAITS
        resume_at: float | None = None
        if waiting:
            counts = False
            named = quota[1]
            if named is not None and now_ts < named <= now_ts + QUOTA_LONGEST_RESET_SEC:
                resume_at = named + QUOTA_RESET_MARGIN_SEC
            else:
                resume_at = now_ts + QUOTA_RETRY_SEC[min(quota_waits, len(QUOTA_RETRY_SEC)) - 1]
            detail = msg("brain.turn_quota", at=_utc_minute(resume_at), detail=quota[0])
        failures = 0 if ok else brain["turn_failures"] + (1 if counts else 0)
        if quota is not None and not ok and not waiting:
            failures = max(failures, BRAIN_TURN_MAX_FAILURES)
        if not brain["managed"]:
            state = "STOPPED"
        elif ok:
            state = "IDLE"
        else:
            state = "CIRCUIT_OPEN" if failures >= BRAIN_TURN_MAX_FAILURES else "FAILED"
        # F39: `detail` is a Worker's own text or a message; the shown text is stored as a message too.
        if ok:
            shown: str | dict[str, Any] = msg("brain.idle")
        elif not counts:
            shown = detail
        elif state == "CIRCUIT_OPEN":
            shown = msg("brain.turn_circuit", failures=failures, detail=detail)
        else:
            shown = msg("brain.turn_failed", failures=failures, limit=BRAIN_TURN_MAX_FAILURES, detail=detail)
        events: list[dict[str, Any]] = []
        conversation_id = brain.get("turn_conversation_id")
        brain_session = session_id
        if brain.get("turn_instructions_hash") is not None:
            # The turn was given the instructions: read when it succeeded, otherwise the next turn gives them again.
            table, key, slot = ("conversations", "conversation_id", conversation_id) if conversation_id is not None \
                else ("brains", "brain_id", brain["brain_id"])
            conn.execute(
                f"UPDATE {table} SET instructions_hash = ? WHERE {key} = ?",
                (brain["turn_instructions_hash"] if ok else None, slot),
            )
        if conversation_id is not None:
            # F54: the session belongs to the conversation, also after a failure, so a retry continues it. The breaker
            # keeps it too (a provider limit fails the same way as a dead session); the operator can reset it.
            brain_session = None
            row = conn.execute("SELECT session_id FROM conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()
            old = row["session_id"] if row else None
            current = session_id or old
            if session_id is not None and session_id != old:
                events.append(self._session_changed_event(
                    conn, brain, session_id, "worker_reported", conversation_id=conversation_id, old=old,
                ))
            conn.execute("UPDATE conversations SET session_id = ? WHERE conversation_id = ?", (current, conversation_id))
            events += self._plan_empty_conversation_runs_in_tx(conn, brain["brain_id"], conversation_id)
        elif session_id is not None and session_id != brain["session_id"]:
            events.append(self._session_changed_event(conn, brain, session_id, "worker_reported"))
        conn.execute(
            """UPDATE brains SET lease_holder = NULL, lease_expires_at = NULL, turn_failures = ?,
               turn_seq = MAX(turn_seq, ?), turn_finished_at = ?, driver_state = ?, driver_detail = ?,
               driver_detail_i18n = ?, driver_updated_at = ?, session_id = COALESCE(?, session_id),
               quota_detail = ?, quota_resume_at = ?, turn_quota_waits = ?, turn_conversation_id = NULL,
               turn_instructions_hash = NULL,
               turn_wake = CASE WHEN ? THEN 0 ELSE turn_wake END WHERE brain_id = ?""",
            (failures, upto if ok and upto is not None else 0, now_ts, state, *columns(shown), utc_now_iso(),
             brain_session, quota[0] if waiting else None, resume_at, quota_waits, ok, brain["brain_id"]),
        )
        if ok:
            self._complete_brain_runs_in_tx(conn, brain["brain_id"], events)
            return events
        if waiting:
            return events + [self._emit_event(
                conn=conn, event_type="brain.quota_waiting", severity="WARN", project_id="_global", actor_kind="broker",
                actor_id="brain_turns", summary=f"Brain '{brain['brain_id']}': {english(detail)}"[:450],
                payload={"brain_id": brain["brain_id"], "diag_id": diag_id, "resume_at": resume_at,
                         "waits": quota_waits},
            )]
        event_type = "brain.turns_circuit_open" if state == "CIRCUIT_OPEN" else "brain.turn_failed"
        return events + [self._emit_event(
            conn=conn, event_type=event_type, severity="WARN", project_id="_global", actor_kind="broker",
            actor_id="brain_turns", summary=f"Brain '{brain['brain_id']}' managed turn failed: {english(detail)}"[:450],
            payload={"brain_id": brain["brain_id"], "diag_id": diag_id, "consecutive_failures": failures},
        )]

    def _session_changed_event(
        self, conn: Connection, brain: dict[str, Any], new: str | None, reason: str,
        *, conversation_id: str | None = None, old: str | None = None,
    ) -> dict[str, Any]:
        """B92 bookkeeping: not actionable, so it wakes no Brain. Only ID prefixes leave the Broker.

        For a conversation's session (F54) the caller passes the conversation and its previous session.
        """
        if conversation_id is None:
            old = brain["session_id"]
        return self._emit_event(
            conn=conn, event_type="brain.session_changed", severity="INFO", project_id="_global",
            actor_kind="broker", actor_id="brain_turns",
            summary=f"Brain '{brain['brain_id']}' session changed ({reason})",
            payload={"brain_id": brain["brain_id"], "old_session_prefix": old[:8] if old else None,
                     "new_session_prefix": new[:8] if new else None, "reason": reason,
                     **({"conversation_id": conversation_id} if conversation_id else {})},
        )

    def _record_brain_turn_result(
        self, conn: Connection, row: dict[str, Any], result: dict[str, Any], passed: bool,
    ) -> list[dict[str, Any]]:
        brain = conn.execute("SELECT * FROM brains WHERE lease_holder = ?", (row["diag_id"],)).fetchone()
        if brain is None:
            return []  # the lease was reclaimed already: a late result changes nothing
        payload = self.storage.loads(row["payload_json"], {})
        session_id = result.get("session_id")
        ok = passed and result.get("turn_state") == "IDLE"
        reply = result.get("turn_reply")
        # F55: a Worker older than F55 sends no reply. A malformed one is dropped: it must not fail the turn.
        events = self._record_turn_reply_in_tx(conn, dict(brain), row, reply.strip()[:TURN_REPLY_LIMIT], result) \
            if ok and isinstance(reply, str) and reply.strip() else []
        compacted = self._turn_compacted_in_tx(conn, dict(brain), payload, result)
        self._record_turn_usage_in_tx(conn, dict(brain), row["diag_id"], payload, result)
        events += self._finish_brain_turn(
            conn, dict(brain), row["diag_id"], ok=ok,
            detail=str(result.get("turn_detail") or result.get("summary") or "")[:300],
            session_id=session_id if isinstance(session_id, str) and session_id else None,
            upto=payload.get("last_event_seq"), now_ts=time.time(), quota=_turn_quota(result.get("quota")),
        )
        if compacted:  # after the finish, which records what this turn delivered as read
            if brain["turn_conversation_id"] is None:
                conn.execute("UPDATE brains SET instructions_hash = NULL WHERE brain_id = ?", (brain["brain_id"],))
            else:
                conn.execute(
                    "UPDATE conversations SET instructions_hash = NULL WHERE conversation_id = ?",
                    (brain["turn_conversation_id"],),
                )
        return events

    def _turn_compacted_in_tx(
        self, conn: Connection, brain: dict[str, Any], payload: dict[str, Any], result: dict[str, Any],
    ) -> bool:
        """B157: whether the CLI compacted the turn's session, so the Brain instructions it read may be gone from it
        and its next turn carries them again. Either the Worker saw it happen during the turn, or the turn resumed a
        session and started with a much smaller context than the slot's last turn ended with. A CLI that reports no
        context size (AGY) is not covered; a Worker older than this reports only the size at the turn's end."""
        if result.get("context_compacted") is True:
            return True
        if not payload.get("session_id"):
            return False  # a fresh session has nothing to lose yet
        start = result.get("context_start_tokens") or result.get("context_tokens")
        if type(start) is not int or start <= 0:
            return False
        conversation_id = brain["turn_conversation_id"]
        before = conn.execute(
            "SELECT context_tokens FROM brains WHERE brain_id = ?" if conversation_id is None
            else "SELECT context_tokens FROM conversations WHERE conversation_id = ?",
            (brain["brain_id"] if conversation_id is None else conversation_id,),
        ).fetchone()
        return bool(before and before["context_tokens"]) and start < before["context_tokens"] * CONTEXT_DROP_RATIO

    def _record_turn_usage_in_tx(
        self, conn: Connection, brain: dict[str, Any], diag_id: str, payload: dict[str, Any], result: dict[str, Any],
    ) -> None:
        """F72: keep what the turn used, failed turns included, under the run it worked on: the one run of its events,
        else the open run of its conversation. A Worker older than F72 reports nothing."""
        conversation_id = brain["turn_conversation_id"]
        context = result.get("context_tokens")
        context = context if type(context) is int and context > 0 else None
        if conversation_id is not None and context is not None:
            conn.execute(
                "UPDATE conversations SET context_tokens = ? WHERE conversation_id = ?", (context, conversation_id),
            )
        elif context is not None:
            conn.execute("UPDATE brains SET context_tokens = ? WHERE brain_id = ?", (context, brain["brain_id"]))
        raw = result.get("turn_usage")
        usage = add_usage({}, raw if isinstance(raw, dict) else None)
        if not usage:
            return
        seqs = [seq for seq in payload.get("event_seqs") or [] if type(seq) is int]
        runs = [row["run_id"] for row in conn.execute(
            f"SELECT DISTINCT run_id FROM events WHERE run_id IS NOT NULL AND seq IN ({', '.join('?' for _ in seqs)})",
            seqs,
        )]
        if not runs and conversation_id is not None:
            runs = [row["run_id"] for row in conn.execute(
                f"SELECT run_id FROM runs WHERE conversation_id = ? AND status IN ({', '.join('?' for _ in OPEN_RUN_STATUSES)})",
                (conversation_id, *OPEN_RUN_STATUSES),
            )]
        conn.execute(
            "INSERT OR REPLACE INTO brain_turn_usage (diag_id, brain_id, run_id, conversation_id, usage_json,"
            " context_tokens, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (diag_id, brain["brain_id"], runs[0] if len(runs) == 1 else None, conversation_id,
             self.storage.dumps(usage), context, utc_now_iso()),
        )

    def record_brain_turn_progress(
        self, *, diag_id: str, progress: dict[str, Any], reporting_node_id: str | None = None,
    ) -> dict[str, Any]:
        """F55: the running turn's latest steps, which its conversation shows until the turn ends.

        Raises LookupError for an unknown turn, PermissionError for another node's, and StateConflictError once the
        turn is over (its lease was released or reclaimed), which tells the Worker to stop reporting.
        """
        raw = progress.get("steps") if isinstance(progress, dict) else None
        steps = [
            " ".join(step.split())[:TURN_STEP_CHARS] for step in (raw if isinstance(raw, list) else [])
            if isinstance(step, str) and step.strip()
        ][-TURN_LIVE_STEPS:]
        count = progress.get("count") if isinstance(progress, dict) else None
        live = {"steps": steps, "count": count if type(count) is int and count >= len(steps) else len(steps),
                "at": utc_now_iso()}
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT node_id, kind FROM node_diagnostics WHERE diag_id = ?", (diag_id,)).fetchone()
            if row is None or row["kind"] != "brain_turn":
                raise LookupError(f"Brain turn '{diag_id}' not found")
            if reporting_node_id is not None and reporting_node_id != row["node_id"]:
                raise PermissionError("Brain turn progress must come from its assigned Worker node")
            if isinstance(progress, dict) and "review_ready" in progress:
                # B149: sent once, before the CLI starts: the commits the Worker really has.
                ready = progress["review_ready"]
                ready = [sha for sha in ready if isinstance(sha, str)][:TURN_REVIEW_LIMIT] if isinstance(ready, list) else []
                updated = conn.execute(
                    "UPDATE node_diagnostics SET payload_json = json_set(payload_json, '$.review_ready', json(?))"
                    " WHERE diag_id = ? AND EXISTS (SELECT 1 FROM brains WHERE lease_holder = ?)",
                    (self.storage.dumps(ready), diag_id, diag_id),
                ).rowcount
                if not updated:
                    raise StateConflictError(f"Brain turn '{diag_id}' is over")
                return {"diag_id": diag_id, "review_ready": len(ready)}
            updated = conn.execute(
                "UPDATE brains SET turn_steps_json = ? WHERE lease_holder = ?", (self.storage.dumps(live), diag_id),
            ).rowcount
        if not updated:
            raise StateConflictError(f"Brain turn '{diag_id}' is over")
        return {"diag_id": diag_id, "steps": len(steps)}

    def _record_turn_reply_in_tx(
        self, conn: Connection, brain: dict[str, Any], diag: dict[str, Any], text: str, result: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """F55: the turn's last message joins its thread as a Brain message, with the turn's steps folded under it.

        The thread is the turn's conversation, else the one run its events were about, else the Brain's own thread of
        the project outside runs (the Brain chat panel). The reply asks for the operator's attention
        (unread, inbox) only when the turn handled an operator message and the Brain did not answer it with
        `reply_to_operator` already (a notice does not count); then the reply's text and steps fold together.
        """
        payload = self.storage.loads(diag["payload_json"], {})
        seqs = [seq for seq in payload.get("event_seqs") or [] if type(seq) is int]
        shown = conn.execute(
            f"SELECT event_type, project_id, run_id, event_json FROM events WHERE seq IN ({', '.join('?' for _ in seqs)})"
            " ORDER BY seq", seqs,
        ).fetchall() if seqs else []
        run_ids = sorted({row["run_id"] for row in shown if row["run_id"]})
        run_id = run_ids[0] if len(run_ids) == 1 else None
        conversation_id = brain["turn_conversation_id"]
        projects = self.storage.loads(brain["project_ids_json"], [])
        if conversation_id is not None:
            row = conn.execute("SELECT project_id FROM conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()
            project_id = row["project_id"] if row else None
        else:
            # Its one run (a run outside conversations), else the Brain's own thread of the project outside runs: the
            # Brain chat panel and the inbox show both. A run of a conversation always gives its turn that conversation.
            # The project is the run's, else the first event's; a turn without events (a wake-up check) is not stored.
            if run_id is not None:
                project_id = next(row["project_id"] for row in shown if row["run_id"] == run_id)
            else:
                project_id = next((row["project_id"] for row in shown if row["project_id"] in projects), None)
        if project_id not in projects:
            return []
        asked = [
            (json.loads(row["event_json"]).get("payload") or {}).get("message_id")
            for row in shown if row["event_type"] == "brain.message"
        ]
        mark = payload.get("event_mark")
        replied = type(mark) is int and conn.execute(
            "SELECT 1 FROM events e JOIN brain_messages m ON m.message_id = json_extract(e.event_json, '$.payload.message_id')"
            " WHERE e.seq > ? AND e.event_type = 'brain.reply' AND m.brain_id = ? AND m.project_id = ? AND m.kind = 'reply'"
            " AND m.notify_only = 0 AND m.conversation_id IS ? AND (? IS NOT NULL OR m.run_id IS ?) LIMIT 1",
            (mark, brain["brain_id"], project_id, conversation_id, conversation_id, run_id),
        ).fetchone() is not None
        raw_steps = result.get("turn_steps")
        steps = [
            " ".join(step.split())[:TURN_STEP_CHARS] for step in (raw_steps if isinstance(raw_steps, list) else [])
            if isinstance(step, str) and step.strip()
        ][-TURN_STEPS_KEPT:]
        count = result.get("turn_step_count")
        count = count if type(count) is int and count >= len(steps) else len(steps)
        if conversation_id is not None:
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?", (utc_now_iso(), conversation_id),
            )
        return [self._insert_brain_message_in_tx(conn, {
            "message_id": f"msg-{uuid.uuid4().hex}", "brain_id": brain["brain_id"], "project_id": project_id,
            "run_id": run_id, "direction": "from_brain", "text": text,
            "in_reply_to": next((mid for mid in reversed(asked) if isinstance(mid, str)), None),
            "created_at": utc_now_iso(), "notify_only": 0 if asked and not replied else 1,
            "conversation_id": conversation_id, "kind": "turn_reply", "proposal_json": None,
            "steps_json": self.storage.dumps({"steps": steps, "count": count, "after_reply": replied})
            if steps or replied else None,
        })]

    def _enable_turn_brain(
        self, conn: Connection, brain: dict[str, Any], *, enabled: bool, node_id: str | None, agent_id: str,
        executor_type: str | None, workdir: str | None, same_location: bool,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        if not enabled:
            state = "STOPPING" if brain["lease_holder"] else "STOPPED"
            conn.execute(
                "UPDATE brains SET managed = 0, driver_state = ?, driver_detail = NULL, driver_detail_i18n = NULL,"
                " driver_updated_at = ?,"
                " turn_wake = 0 WHERE brain_id = ?", (state, now, brain["brain_id"]),
            )
        elif brain["managed"] and brain["driver_state"] not in ("FAILED", "CIRCUIT_OPEN", "STOPPED", "STOPPING"):
            state = brain["driver_state"]
        else:
            # (Re)starting closes the breaker. The first turn opens a new session unless one is recorded here.
            state = "TURN_RUNNING" if brain["lease_holder"] else "IDLE"
            claude = executor_type == "claude_code"
            wake = not claude
            cursor = brain["turn_seq"]
            if claude and not brain["turn_executor"]:
                # Include work queued after activation, even if it arrived before managed mode was enabled.
                created = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM events WHERE project_id = '_global'"
                    " AND event_type = 'brain.created'"
                    " AND json_extract(event_json, '$.payload.brain_id') = ?", (brain["brain_id"],),
                ).fetchone()[0]
                cursor = max(cursor, brain["last_await_seq"] or created)
                if brain["managed"] and brain["driver_diag_id"]:
                    # A legacy await may have delivered a decision that its process had not yet handled.
                    wake = self._brain_stall_pending(conn, brain, time.time()) is not None or conn.execute(
                        "SELECT 1 FROM runs r JOIN tasks t ON t.run_id = r.run_id"
                        " WHERE r.owner_brain_id = ? AND r.archived_at IS NULL AND t.archived_at IS NULL"
                        " AND r.project_id IN (SELECT value FROM json_each(?))"
                        " AND t.status IN ('IN_REVIEW', 'NEEDS_DECISION', 'MERGE_CONFLICT') LIMIT 1",
                        (brain["brain_id"], brain["project_ids_json"]),
                    ).fetchone() is not None
            elif not claude and not cursor:
                cursor = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
            if not same_location:
                # CLI sessions live on the node in the working directory: the conversations' sessions go with it.
                conn.execute("UPDATE conversations SET session_id = NULL WHERE brain_id = ?", (brain["brain_id"],))
            conn.execute(
                """UPDATE brains SET managed = 1, managed_workdir = ?, managed_node_id = ?, turn_executor = ?,
                   driver_diag_id = NULL, driver_state = ?, driver_detail = ?, driver_detail_i18n = ?, driver_updated_at = ?,
                   turn_failures = 0,
                   turn_wake = ?, session_id = ?, short_id = NULL, turn_seq = ?,
                   last_seen_at = CASE WHEN ? THEN NULL ELSE last_seen_at END,
                   stalled_since = NULL, stall_woken_at = NULL, quota_detail = NULL, quota_resume_at = NULL,
                   turn_quota_waits = 0
                   WHERE brain_id = ?""",
                (workdir, node_id, executor_type, state, *columns(msg("brain.idle" if claude else "brain.waiting_first_turn")),
                 now, wake, brain["session_id"] if same_location else None, cursor,
                 claude and bool(brain["driver_diag_id"]), brain["brain_id"]),
            )
        return {
            "kind": "brain_turns", "brain_id": brain["brain_id"], "agent_id": agent_id, "node_id": node_id,
            "status": state, "driver_state": state,
        }
