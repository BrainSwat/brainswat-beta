"""OBS-08: tell the operator when something starts waiting for them, on the phone and, with the Windows application, as
a notification of Windows. `_operator_news` decides for both what is new; each has its own memory of what was told.

What waits for the operator is the Studio inbox (`inbox.py`), so a message goes out exactly when an item appears
there, plus when a run finishes or a Brain stops for its quota. Everything found in one pass becomes one message.
Conditions that come and go by themselves (a node offline, an agent's quota, a quiet task) send nothing.

The message leaves this machine: it names projects, runs, tasks and agents, never file contents, paths, messages or
failure texts. `operator_notify` and `desktop_notify` in `broker_meta` remember what was already told, so a restart
repeats nothing.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, NamedTuple

from ma_core import integrations, phone_notify
from ma_core.messages import render

logger = logging.getLogger(__name__)

META_KEY = "operator_notify"
DESKTOP_KEY = "desktop_notify"
NOTIFY_KINDS = (
    "awaiting_approval", "review", "needs_decision", "merge_conflict", "failed_exhausted", "run_paused", "brain_message",
    "brain_stalled", "executor_paused", "pr_failed", "timer_rule_disabled", "timer_rule_blocked", "permission",
)
NOTIFY_EVENTS = ("run.completed", "brain.quota_waiting", "brain.turns_circuit_open")
MIN_GAP_SEC = 60
MAX_LINES = 8
DESKTOP_GAP_SEC = 20  # what comes sooner after the last notification is told together with what follows
DESKTOP_LINES = 3  # Windows shows four lines below the title
MAX_FAILED_SENDS = 5  # then the pending items are given up; Studio shows that messages do not get through
_ITEM_ID = ("kind", "run_id", "task_id", "attempt_no", "brain_id", "message_id", "agent_id", "node_id", "rule_id")
# These can happen again for the same run, agent or rule.
_REPEATABLE = ("awaiting_approval", "run_paused", "executor_paused", "pr_failed", "timer_rule_disabled", "timer_rule_blocked")


def _item_key(item: dict[str, Any]) -> str:
    parts = [str(item.get(name) or "") for name in _ITEM_ID]
    if item["kind"] in _REPEATABLE:
        parts.append(str(item.get("sort_at") or ""))
    return "|".join(parts)


class News(NamedTuple):
    project_id: str | None  # None: an agent or a Brain, which belongs to no single project
    project: str | None
    text: str

    @property
    def line(self) -> str:
        return self.text if self.project_id is None else f"[{self.project}] {self.text}"


class OperatorNotifyMixin:
    _phone_transport: Any = None  # tests replace the network
    _desktop_lock = threading.Lock()  # two watchers for a moment, around a restart, must not tell the same thing twice

    # --- what is new -------------------------------------------------------------------------------------------

    def _operator_news(self, state: dict[str, Any] | None, lang: str | None, now: float) -> tuple[list[News], dict[str, Any]]:
        """What the operator was not told yet according to `state`, and the state once they were. Without a state nothing
        is new: it starts from what waits now."""
        items: dict[str, News] = {}
        for project in self.storage.query_all("SELECT project_id, name FROM projects WHERE archived_at IS NULL"):
            for item in self.get_operator_inbox(project["project_id"], now_ts=now)["items"]:
                # A planner whose turns stopped is told by its event (`brain.turns_circuit_open`), once for all projects.
                if item["kind"] in NOTIFY_KINDS and not (item["kind"] == "brain_stalled" and item.get("paused_reason")):
                    subject = item.get("task_title") or item.get("run_title") or item.get("rule_name") \
                        or item.get("agent_id") or item.get("brain_id") or ""
                    growth = item.get("reason") if item["kind"] == "awaiting_approval" else None
                    text = render(
                        "notify.plan_growth" if growth else f"notify.{item['kind']}", lang, subject=str(subject)[:80],
                        **({name: growth[name] for name in ("planned", "added", "waiting")} if growth else {}),
                    )
                    everywhere = item["kind"] == "executor_paused"  # an agent is shown in every project's inbox
                    items.setdefault(_item_key(item), News(None, None, text) if everywhere else News(
                        project["project_id"], project["name"] or project["project_id"], text))
        last = self.storage.query_one("SELECT MAX(seq) AS seq FROM events")
        after = {"seen": sorted(items), "seq": int((last or {}).get("seq") or 0)}
        if not state:
            return [], after
        seen = set(state.get("seen", []))
        fresh = [news for key, news in items.items() if key not in seen]
        return fresh + self._event_news(int(state.get("seq", 0)), after["seq"], lang), after

    def _event_news(self, after_seq: int, upto_seq: int, lang: str | None) -> list[News]:
        marks = ", ".join("?" for _ in NOTIFY_EVENTS)
        rows = self.storage.query_all(
            "SELECT e.event_type, e.event_json, e.project_id, r.title, p.name FROM events e "
            "LEFT JOIN runs r ON r.run_id = e.run_id LEFT JOIN projects p ON p.project_id = e.project_id "
            f"WHERE e.seq > ? AND e.seq <= ? AND e.event_type IN ({marks}) ORDER BY e.seq",
            (after_seq, upto_seq, *NOTIFY_EVENTS),
        )
        found: dict[str, News] = {}
        for row in rows:
            payload = self.storage.loads(row["event_json"], {}).get("payload") or {}
            brain = str(payload.get("brain_id") or "")
            if row["event_type"] == "run.completed":
                news = News(row["project_id"], row["name"], render("notify.run_completed", lang, subject=str(row["title"] or "")[:80]))
            elif row["event_type"] == "brain.turns_circuit_open":
                news = News(None, None, render("notify.brain_stopped", lang, subject=brain))
            elif payload.get("waits") == 1:  # the first wait; the later ones of the same limit are not news
                news = News(None, None, render("notify.brain_quota", lang, subject=brain))
            else:
                continue
            found.setdefault(news.line, news)
        return list(found.values())

    # --- the phone ---------------------------------------------------------------------------------------------

    def notify_operator(self, *, now_ts: float | None = None) -> bool:
        """One pass: send what is new since the last one. Runs in a worker thread; returns whether a message went out."""
        settings = phone_notify.read_settings(self.config)
        state = self._notify_state(META_KEY)
        if not settings or not integrations.is_enabled(self.config, "phone_notify"):
            # Switched on again later, it starts from what is waiting then instead of sending the backlog.
            if state is not None:
                with self.storage.transaction() as conn:
                    conn.execute("DELETE FROM broker_meta WHERE key = ?", (META_KEY,))
            return False
        now = time.time() if now_ts is None else now_ts
        if state and now - state.get("sent_at", 0) < MIN_GAP_SEC:
            return False

        lang = settings.get("lang")
        fresh, after = self._operator_news(state, lang, now)
        if not state:
            self._save_notify_state(META_KEY, after)
            return False
        new_state = {**after, "sent_at": state.get("sent_at", 0)}
        if not fresh:
            if new_state != state:
                self._save_notify_state(META_KEY, new_state)
            return False
        title = render("notify.title", lang, count=len(fresh))
        lines = [news.line for news in fresh[:MAX_LINES]]
        if len(fresh) > MAX_LINES:
            lines.append(render("notify.more", lang, count=len(fresh) - MAX_LINES))
        # Only an address another device can open is worth sending.
        link = self.config.public_url if self.config.network_mode != "local" else None
        try:
            phone_notify.send(settings, title, lines, link=link, transport=self._phone_transport)
        except phone_notify.PhoneNotifyError as exc:
            failures = int(state.get("failures", 0)) + 1
            logger.warning("Phone notification not delivered (%s)", exc)
            phone_notify.record_delivery(self.config, settings, str(exc))
            self._save_notify_state(
                META_KEY, new_state if failures >= MAX_FAILED_SENDS else {**state, "failures": failures}
            )
            return False
        phone_notify.record_delivery(self.config, settings, None)
        self._save_notify_state(META_KEY, {**new_state, "sent_at": now})
        return True

    # --- the Windows application ---------------------------------------------------------------------------------

    def desktop_notifications_on(self) -> bool:
        return (self._notify_state(DESKTOP_KEY) or {}).get("on", True)

    def set_desktop_notifications(self, on: bool) -> None:
        """Switched on, it starts from what is waiting now instead of telling the backlog."""
        with self._desktop_lock:
            state = self._notify_state(DESKTOP_KEY) or {}
            if state.get("on", True) != on:
                self._save_notify_state(DESKTOP_KEY, {
                    "lang": state.get("lang"), "on": on, **(self._operator_news(None, None, time.time())[1] if on else {})})

    def set_desktop_language(self, lang: str) -> None:
        """The language of the workbench, as its page last had it."""
        with self._desktop_lock:
            state = self._notify_state(DESKTOP_KEY) or {}
            if state.get("lang") != lang:
                self._save_notify_state(DESKTOP_KEY, {**state, "lang": lang})

    def desktop_news(self, lang: str, *, now_ts: float | None = None) -> dict[str, Any] | None:
        """One pass: everything new since the last one as one notification, which counts as told. Whether it is shown is
        up to the window program: what comes up while one of its windows is in front was seen there. `lang` is for the
        time before the page has said its own."""
        now = time.time() if now_ts is None else now_ts
        with self._desktop_lock:
            saved = self._notify_state(DESKTOP_KEY) or {}
            if not saved.get("on", True) or 0 <= now - saved.get("sent_at", 0) < DESKTOP_GAP_SEC:
                return None
            lang = saved.get("lang") or lang
            fresh, after = self._operator_news(saved if "seen" in saved else None, lang, now)
            state = {**saved, **after, **({"sent_at": now} if fresh else {})}
            if state != saved:
                self._save_notify_state(DESKTOP_KEY, state)
        if not fresh:
            return None
        project = next((news.project_id for news in fresh if news.project_id), None)
        names = {news.project for news in fresh}
        same = _one_line(names.pop() or "") if len(names) == 1 else ""
        if len(fresh) == 1:
            return {"title": _one_line(fresh[0].text), "text": same, "project": project}
        lines = [_one_line(news.text if same else news.line) for news in fresh[:DESKTOP_LINES]]
        if len(fresh) > DESKTOP_LINES:
            lines.append(render("notify.desktop_more", lang, count=len(fresh) - DESKTOP_LINES))
        title = render("notify.desktop_title_in" if same else "notify.desktop_title", lang, count=len(fresh), **({"project": same} if same else {}))
        return {"title": title, "text": "\n".join(lines), "project": project}

    # --- what was told -------------------------------------------------------------------------------------------

    def _notify_state(self, key: str) -> dict[str, Any] | None:
        row = self.storage.query_one("SELECT value FROM broker_meta WHERE key = ?", (key,))
        return self.storage.loads(row["value"], None) if row else None

    def _save_notify_state(self, key: str, state: dict[str, Any]) -> None:
        with self.storage.transaction() as conn:
            conn.execute(
                "INSERT INTO broker_meta (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, self.storage.dumps(state)),
            )


def _one_line(text: str) -> str:
    """Names are free text: a line break or a control character in one must not reach the notification."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())
