"""Event pub/sub: the audit ledger, SSE/await_events subscribers and worker wake-up signals."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterable
from typing import Any

from ma_core.events import build_audit_event

from ma_broker.scheduling.common import ACTIONABLE_EVENT_TYPES


# Both tables use AUTOINCREMENT. Allocate from their persisted high-water marks in the
# INSERT so SSE cursors keep one order across both tables, even after progress is pruned.
_NEXT_EVENT_SEQ = "(SELECT COALESCE(MAX(seq), 0) + 1 FROM sqlite_sequence WHERE name IN ('events', 'attempt_progress'))"
_PROGRESS_LIMIT = 1000


def matches_awaited_event(
    event: dict[str, Any], wanted: set[str] | frozenset[str] | None, brain_id: str | None,
) -> bool:
    event_type = event["event_type"]
    if wanted is not None and event_type not in wanted:
        return False
    payload = event.get("payload") or {}
    if event_type == "run.dag_rejected":
        return brain_id is not None and payload.get("target_brain_id") == brain_id
    if (target_brain_id := payload.get("target_brain_id")) is not None:
        return target_brain_id == brain_id
    if event_type == "run.planning_requested" and brain_id is not None:
        return payload["owner_brain_id"] == brain_id
    return True


class EventsMixin:
    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        return q

    def unsubscribe_events(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def worker_queue(self, node_id: str) -> asyncio.Queue[dict[str, Any]]:
        if node_id not in self._worker_queues:
            self._worker_queues[node_id] = asyncio.Queue(maxsize=128)
        return self._worker_queues[node_id]

    def _emit_event(
        self,
        *,
        conn,
        event_type: str,
        severity: str,
        project_id: str,
        actor_kind: str,
        actor_id: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        attempt_no: int | None = None,
    ) -> dict[str, Any]:
        evt = build_audit_event(
            event_type=event_type,
            severity=severity,
            project_id=project_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
            summary=summary,
            payload=payload,
            run_id=run_id,
            task_id=task_id,
            attempt_no=attempt_no,
        )
        cur = conn.execute(
            f"""
            INSERT INTO events (seq, event_id, project_id, run_id, task_id, event_type, severity, occurred_at, event_json)
            VALUES ({_NEXT_EVENT_SEQ}, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evt["event_id"],
                project_id,
                run_id,
                task_id,
                event_type,
                severity,
                evt["occurred_at"],
                self.storage.dumps(evt),
            ),
        )
        evt["seq"] = cur.lastrowid
        self.ledger.append(evt)
        return evt

    def _record_attempt_progress(
        self, conn, *, project_id: str, run_id: str, task_id: str, attempt_no: int,
        node_id: str, stage: str, message: str,
    ) -> dict[str, Any]:
        evt = build_audit_event(
            event_type="task.progress",
            severity="INFO",
            project_id=project_id,
            run_id=run_id,
            task_id=task_id,
            attempt_no=attempt_no,
            actor_kind="local_worker",
            actor_id=node_id,
            summary=message[:450],
            payload={"stage": stage},
        )
        cur = conn.execute(
            f"""
            INSERT INTO attempt_progress (seq, project_id, task_id, attempt_no, occurred_at, event_json)
            VALUES ({_NEXT_EVENT_SEQ}, ?, ?, ?, ?, ?)
            """,
            (project_id, task_id, attempt_no, evt["occurred_at"], self.storage.dumps(evt)),
        )
        evt["seq"] = cur.lastrowid
        conn.execute(
            """
            DELETE FROM attempt_progress
            WHERE task_id = ? AND attempt_no = ? AND seq <= (
                SELECT seq FROM attempt_progress WHERE task_id = ? AND attempt_no = ?
                ORDER BY seq DESC LIMIT 1 OFFSET ?
            )
            """,
            (task_id, attempt_no, task_id, attempt_no, _PROGRESS_LIMIT),
        )
        return evt

    def _broadcast_events(self, events: list[dict[str, Any]], project_id: str | None = None) -> None:
        # Callers broadcast after their transaction commits: the moment to wake Workers for checks queued in it.
        self._flush_merge_signals()
        for evt in events:
            for q in list(self._subscribers):
                try:
                    q.put_nowait(evt)
                except asyncio.QueueFull:
                    pass
        if project_id:
            proj = self.get_project(project_id)
            if proj:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop:
                    for evt in events:
                        loop.create_task(self.notifier.deliver_event(proj["config"], evt))
                elif proj["config"].get("notifications", {}).get("webhooks"):
                    # Events of work done in a thread (a reaper, a Git job) have no loop to be sent from.
                    async def deliver(config: dict[str, Any] = proj["config"]) -> None:
                        for evt in events:
                            await self.notifier.deliver_event(config, evt)

                    threading.Thread(target=lambda: asyncio.run(deliver()), name="webhooks", daemon=True).start()

    def _push_worker_signal(self, node_id: str, signal: dict[str, Any]) -> None:
        q = self._worker_queues.get(node_id)
        if q:
            try:
                q.put_nowait(signal)
            except asyncio.QueueFull:
                pass

    def list_events_since(self, *, project_id: str | None = None, after_seq: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        if project_id:
            rows = self.storage.query_all(
                "SELECT seq, event_json FROM event_stream WHERE project_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                (project_id, after_seq, limit),
            )
        else:
            rows = self.storage.query_all(
                "SELECT seq, event_json FROM event_stream WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (after_seq, limit),
            )
        return self._decode_event_rows(rows)

    def list_task_events(self, task_id: str, *, limit: int = 250) -> list[dict[str, Any]]:
        rows = self.storage.query_all(
            """
            SELECT seq, event_json FROM event_stream WHERE task_id = ?
            ORDER BY occurred_at DESC, seq DESC LIMIT ?
            """,
            (task_id, limit),
        )
        return self._decode_event_rows(reversed(rows))

    def _decode_event_rows(self, rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        events = []
        for row in rows:
            event = self.storage.loads(row["event_json"])
            event["seq"] = row["seq"]
            events.append(event)
        return events

    def scan_events(
        self,
        *,
        project_id: str,
        after_seq: int,
        event_types: list[str] | None = None,
        max_events: int = 50,
        brain_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Matching events after `after_seq`, and the cursor to resume from.

        With no `event_types`, only ACTIONABLE_EVENT_TYPES match. `["*"]` removes the type filter. The cursor
        advances past every event scanned (matching or not) but never past an unreturned match, so
        nothing is lost when more than `max_events` matches are pending.
        """
        requested = set(event_types or [])
        wanted = None if "*" in requested else (requested or ACTIONABLE_EVENT_TYPES)
        matched: list[dict[str, Any]] = []
        cursor = after_seq
        while True:
            page = self.list_events_since(project_id=project_id, after_seq=cursor, limit=200)
            if not page:
                return matched, cursor
            for evt in page:
                if matches_awaited_event(evt, wanted, brain_id):
                    if len(matched) >= max_events:
                        return matched, cursor
                    matched.append(evt)
                cursor = int(evt["seq"])
