"""OBS-08: tell the operator's phone when something starts waiting for them.

What waits for the operator is the Studio inbox (`inbox.py`), so a message goes out exactly when an item appears
there, plus when a run finishes or a Brain stops for its quota. Everything found in one pass becomes one message.
Conditions that come and go by themselves (a node offline, an agent's quota, a quiet task) send nothing.

The message leaves this machine: it names projects, runs, tasks and agents, never file contents, paths, messages or
failure texts. `broker_meta.operator_notify` remembers what was already told, so a restart repeats nothing.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from ma_core import integrations, phone_notify
from ma_core.messages import render

logger = logging.getLogger(__name__)

META_KEY = "operator_notify"
NOTIFY_KINDS = (
    "awaiting_approval", "review", "needs_decision", "merge_conflict", "failed_exhausted", "run_paused", "brain_message",
    "brain_stalled", "executor_paused", "pr_failed", "timer_rule_disabled", "timer_rule_blocked",
)
NOTIFY_EVENTS = ("run.completed", "brain.quota_waiting", "brain.turns_circuit_open")
MIN_GAP_SEC = 60
MAX_LINES = 8
MAX_FAILED_SENDS = 5  # then the pending items are given up; Studio shows that messages do not get through
_ITEM_ID = ("kind", "run_id", "task_id", "attempt_no", "brain_id", "message_id", "agent_id", "node_id", "rule_id")
# These can happen again for the same run, agent or rule.
_REPEATABLE = ("awaiting_approval", "run_paused", "executor_paused", "pr_failed", "timer_rule_disabled", "timer_rule_blocked")


def _item_key(item: dict[str, Any]) -> str:
    parts = [str(item.get(name) or "") for name in _ITEM_ID]
    if item["kind"] in _REPEATABLE:
        parts.append(str(item.get("sort_at") or ""))
    return "|".join(parts)


class OperatorNotifyMixin:
    _phone_transport: Any = None  # tests replace the network

    def notify_operator(self, *, now_ts: float | None = None) -> bool:
        """One pass: send what is new since the last one. Runs in a worker thread; returns whether a message went out."""
        settings = phone_notify.read_settings(self.config)
        row = self.storage.query_one("SELECT value FROM broker_meta WHERE key = ?", (META_KEY,))
        if not settings or not integrations.is_enabled(self.config, "phone_notify"):
            # Switched on again later, it starts from what is waiting then instead of sending the backlog.
            if row:
                with self.storage.transaction() as conn:
                    conn.execute("DELETE FROM broker_meta WHERE key = ?", (META_KEY,))
            return False
        now = time.time() if now_ts is None else now_ts
        state = self.storage.loads(row["value"], None) if row else None
        if state and now - state.get("sent_at", 0) < MIN_GAP_SEC:
            return False

        items: dict[str, str] = {}
        for project in self.storage.query_all("SELECT project_id, name FROM projects WHERE archived_at IS NULL"):
            for item in self.get_operator_inbox(project["project_id"], now_ts=now)["items"]:
                if item["kind"] in NOTIFY_KINDS:
                    subject = item.get("task_title") or item.get("run_title") or item.get("rule_name") \
                        or item.get("agent_id") or item.get("brain_id") or ""
                    growth = item.get("reason") if item["kind"] == "awaiting_approval" else None
                    line = render(
                        "notify.plan_growth" if growth else f"notify.{item['kind']}", settings.get("lang"),
                        subject=str(subject)[:80],
                        **({name: growth[name] for name in ("planned", "added", "waiting")} if growth else {}),
                    )
                    if item["kind"] != "executor_paused":  # an agent is shown in every project's inbox
                        line = f"[{project['name'] or project['project_id']}] {line}"
                    items.setdefault(_item_key(item), line)
        last = self.storage.query_one("SELECT MAX(seq) AS seq FROM events")
        last_seq = int((last or {}).get("seq") or 0)
        if not state:
            self._save_notify_state({"seen": sorted(items), "seq": last_seq})
            return False

        seen = set(state.get("seen", []))
        fresh = [line for key, line in items.items() if key not in seen]
        fresh += self._notify_event_lines(int(state.get("seq", 0)), last_seq, settings.get("lang"))
        new_state = {"seen": sorted(items), "seq": last_seq, "sent_at": state.get("sent_at", 0)}
        if not fresh:
            if new_state != state:
                self._save_notify_state(new_state)
            return False
        title = render("notify.title", settings.get("lang"), count=len(fresh))
        lines = fresh[:MAX_LINES]
        if len(fresh) > MAX_LINES:
            lines.append(render("notify.more", settings.get("lang"), count=len(fresh) - MAX_LINES))
        # Only an address another device can open is worth sending.
        link = self.config.public_url if self.config.network_mode != "local" else None
        try:
            phone_notify.send(settings, title, lines, link=link, transport=self._phone_transport)
        except phone_notify.PhoneNotifyError as exc:
            failures = int(state.get("failures", 0)) + 1
            logger.warning("Phone notification not delivered (%s)", exc)
            phone_notify.record_delivery(self.config, settings, str(exc))
            self._save_notify_state(
                new_state if failures >= MAX_FAILED_SENDS else {**state, "failures": failures}
            )
            return False
        phone_notify.record_delivery(self.config, settings, None)
        self._save_notify_state({**new_state, "sent_at": now})
        return True

    def _notify_event_lines(self, after_seq: int, upto_seq: int, lang: str | None) -> list[str]:
        marks = ", ".join("?" for _ in NOTIFY_EVENTS)
        rows = self.storage.query_all(
            "SELECT e.event_type, e.event_json, r.title, p.name FROM events e "
            "LEFT JOIN runs r ON r.run_id = e.run_id LEFT JOIN projects p ON p.project_id = e.project_id "
            f"WHERE e.seq > ? AND e.seq <= ? AND e.event_type IN ({marks}) ORDER BY e.seq",
            (after_seq, upto_seq, *NOTIFY_EVENTS),
        )
        lines: list[str] = []
        for row in rows:
            payload = self.storage.loads(row["event_json"], {}).get("payload") or {}
            if row["event_type"] == "run.completed":
                lines.append(f"[{row['name']}] " + render("notify.run_completed", lang, subject=str(row["title"] or "")[:80]))
            elif row["event_type"] == "brain.turns_circuit_open":
                lines.append(render("notify.brain_stopped", lang, subject=str(payload.get("brain_id") or "")))
            elif payload.get("waits") == 1:  # the first wait; the later ones of the same limit are not news
                lines.append(render("notify.brain_quota", lang, subject=str(payload.get("brain_id") or "")))
        return list(dict.fromkeys(lines))

    def _save_notify_state(self, state: dict[str, Any]) -> None:
        with self.storage.transaction() as conn:
            conn.execute(
                "INSERT INTO broker_meta (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (META_KEY, self.storage.dumps(state)),
            )
