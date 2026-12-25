"""F49: timer rules. The operator writes a goal and a schedule on a project; at each slot of the schedule the Broker
opens a new conversation with the project's Brain and starts a run with that goal, as if the operator had pressed
开工 (`start_conversation_run`). Everything after that (planning, approval at the suggest level, budgets, the circuit
breaker) is the existing run machinery.

- Schedules: every day at HH:MM, every week on chosen weekdays at HH:MM, or every N hours counted from when the rule
  was created, enabled or rescheduled (`floor_at`). Times are the Broker machine's local zone (`timer_tz` None).
- A rule fires at most once per slot: the slot is claimed by inserting a `timer_rule_fires` row (unique per rule and
  slot) before anything else is done. A missed stretch (machine asleep, service down) fires once, for its latest slot.
- A fire is skipped while the project has any open run. Before a run is opened, the baseline's new commits are brought
  in by the code the Sync button uses; a conflict or failure opens nothing and tells the operator (inbox).
- When a rule's run finishes, success resets the rule's failure count and a failure raises it; at the rule's limit
  the rule switches itself off and tells the operator. A run the operator cancels counts as neither.

Only the operator creates, changes or fires rules (`/api/live/timer-rules`); there is no Brain route or MCP tool.
Delivery to the main branch, a pull request or a write-back is never started here (invariant 3).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import uuid
from collections.abc import Callable
from datetime import date, datetime, time as dtime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from ma_core.config import utc_now_iso
from ma_git.upstream import UpstreamError, fetch_upstream

from ma_broker.scheduling.common import TOKEN_ENDED, PolicyViolationError, StateConflictError, validate_autonomy
from ma_broker.scheduling.lifecycle import OPEN_RUN_STATUSES

logger = logging.getLogger(__name__)

NAME_LIMIT = 80
GOAL_LIMIT = 4000
FAILURE_LIMIT_MAX = 20
HOURS_MAX = 168
RECENT_FIRES = 5
# A fire that was claimed but never finished (the process stopped half-way) is closed after this long.
STALE_FIRE_SEC = 1800
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
# Fire outcomes the operator must act on: they stay in the inbox until a later fire goes through or they are dismissed.
NOTIFY_OUTCOMES = ("sync_blocked", "no_brain", "error")


# ---------------------------------------------------------------------------------------------- schedules


def validate_schedule(schedule: Any) -> dict[str, Any]:
    """The schedule in its stored form, or ValueError. No cron syntax: the three kinds Studio's picker offers."""
    if not isinstance(schedule, dict):
        raise ValueError("schedule must be an object")
    kind = schedule.get("kind")
    allowed = {"daily": {"kind", "time"}, "weekly": {"kind", "days", "time"}, "hours": {"kind", "every"}}
    if kind not in allowed:
        raise ValueError("schedule.kind must be 'daily', 'weekly' or 'hours'")
    extra = set(schedule) - allowed[kind]
    if extra:
        raise ValueError(f"Unknown schedule field(s): {', '.join(sorted(extra))}")
    if kind == "hours":
        every = schedule.get("every")
        if not isinstance(every, int) or isinstance(every, bool) or not 1 <= every <= HOURS_MAX:
            raise ValueError(f"schedule.every must be a whole number of hours from 1 to {HOURS_MAX}")
        return {"kind": "hours", "every": every}
    at = schedule.get("time")
    if not isinstance(at, str) or not _TIME.match(at):
        raise ValueError("schedule.time must be HH:MM (24-hour)")
    if kind == "daily":
        return {"kind": "daily", "time": at}
    days = schedule.get("days")
    if (not isinstance(days, list) or not days
            or any(not isinstance(d, int) or isinstance(d, bool) or not 1 <= d <= 7 for d in days)):
        raise ValueError("schedule.days must list weekdays 1 (Monday) to 7 (Sunday)")
    return {"kind": "weekly", "days": sorted(set(days)), "time": at}


def _local(day: date, at: dtime, tz: tzinfo | None) -> datetime:
    """`day` at `at` in the zone, as an aware UTC time. None: this machine's zone, daylight saving included."""
    naive = datetime.combine(day, at)
    aware = naive.astimezone() if tz is None else naive.replace(tzinfo=tz)
    return aware.astimezone(timezone.utc)


def _local_date(moment: datetime, tz: tzinfo | None) -> date:
    return (moment.astimezone() if tz is None else moment.astimezone(tz)).date()


def _day_slots(schedule: dict[str, Any], day: date, tz: tzinfo | None) -> datetime | None:
    if schedule["kind"] == "weekly" and day.isoweekday() not in schedule["days"]:
        return None
    hour, minute = (int(part) for part in schedule["time"].split(":"))
    return _local(day, dtime(hour, minute), tz)


def latest_slot(schedule: dict[str, Any], now: datetime, floor: datetime, tz: tzinfo | None = None) -> datetime | None:
    """The newest slot `s` with `floor < s <= now`, or None: the one slot a late check fires for."""
    if now <= floor:
        return None
    if schedule["kind"] == "hours":
        step = timedelta(hours=schedule["every"])
        count = int((now - floor) / step)
        return floor + count * step if count >= 1 else None
    today = _local_date(now, tz)
    for back in range(0, 9):
        slot = _day_slots(schedule, today - timedelta(days=back), tz)
        if slot is None:
            continue
        if slot <= floor:
            return None
        if slot <= now:
            return slot
    return None


def next_slot(schedule: dict[str, Any], now: datetime, floor: datetime, tz: tzinfo | None = None) -> datetime:
    """The first slot after both `now` and `floor`: when the rule fires next if it is on."""
    start = max(now, floor)
    if schedule["kind"] == "hours":
        step = timedelta(hours=schedule["every"])
        return floor + (int((start - floor) / step) + 1) * step
    today = _local_date(start, tz)
    for ahead in range(0, 9):
        slot = _day_slots(schedule, today + timedelta(days=ahead), tz)
        if slot is not None and slot > start:
            return slot
    raise ValueError("schedule has no slot in the coming week")  # unreachable for a validated schedule


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def local_zone_label(tz: tzinfo | None = None) -> str:
    """The zone the rules run in, as Studio shows it: its name and offset now, e.g. `JST (UTC+09:00)`."""
    moment = datetime.now(timezone.utc)
    local = moment.astimezone() if tz is None else moment.astimezone(tz)
    offset = local.utcoffset() or timedelta(0)
    sign = "-" if offset < timedelta(0) else "+"
    minutes = abs(int(offset.total_seconds())) // 60
    return f"{local.tzname() or 'local'} (UTC{sign}{minutes // 60:02d}:{minutes % 60:02d})"


def _sync_kind(source: dict[str, Any] | None) -> str | None:
    """As `serve_routes/live_sync.sync_kind`: the kind of "Sync" a recorded source has."""
    kind = (source or {}).get("kind")
    if kind in ("upstream", "several"):
        return kind
    if kind in ("local_dir", "node_dir"):
        return f"{'local' if kind == 'local_dir' else 'node'}_{'git' if source['is_git'] else 'folder'}"
    return None


# ---------------------------------------------------------------------------------------------- the mixin


class TimerRulesMixin:
    # Injectable for tests: the clock (aware UTC) and the zone slots are read in (None: this machine's).
    timer_clock: Callable[[], datetime] = staticmethod(lambda: datetime.now(timezone.utc))
    timer_tz: tzinfo | None = None
    # Set by `bswat serve`: publish the project's governing canvas policy before a rule starts a run, as the 开工
    # route does. Without it (a bare Broker) the Broker's stored policy applies, as when that publish fails.
    timer_rule_before_start: Callable[[str], None] | None = None

    # ---- operator writes -------------------------------------------------------------------------------------

    def create_timer_rule(
        self, *, project_id: str, name: str, schedule: Any, goal: str, autonomy: str = "suggest",
        failure_limit: int = 3, enabled: bool = True,
    ) -> dict[str, Any]:
        fields = self._clean_rule_fields(
            name=name, schedule=schedule, goal=goal, autonomy=autonomy, failure_limit=failure_limit,
        )
        project = self.get_project(project_id)
        if not project:
            raise LookupError(f"Project '{project_id}' not found")
        if project.get("archived_at"):
            raise StateConflictError(f"Project '{project_id}' is archived")
        rule_id = f"rule-{uuid.uuid4().hex[:10]}"
        now = _iso(self.timer_clock())
        with self.storage.transaction() as conn:
            conn.execute(
                "INSERT INTO timer_rules (rule_id, project_id, name, schedule_json, goal, autonomy, failure_limit,"
                " enabled, floor_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rule_id, project_id, fields["name"], json.dumps(fields["schedule"]), fields["goal"],
                 fields["autonomy"], fields["failure_limit"], int(bool(enabled)), now, now, now),
            )
        return self.get_timer_rule(rule_id)  # type: ignore[return-value]

    def update_timer_rule(self, rule_id: str, **changes: Any) -> dict[str, Any]:
        """Change any of name, schedule, goal, autonomy, failure_limit. A new schedule starts counting from now."""
        row = self._timer_rule_row(rule_id)
        merged = {
            "name": row["name"], "schedule": json.loads(row["schedule_json"]), "goal": row["goal"],
            "autonomy": row["autonomy"], "failure_limit": row["failure_limit"],
        }
        unknown = set(changes) - set(merged)
        if unknown:
            raise ValueError(f"Unknown field(s): {', '.join(sorted(unknown))}")
        merged.update({key: value for key, value in changes.items() if value is not None})
        fields = self._clean_rule_fields(**merged)
        rescheduled = fields["schedule"] != json.loads(row["schedule_json"])
        now = _iso(self.timer_clock())
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE timer_rules SET name = ?, schedule_json = ?, goal = ?, autonomy = ?, failure_limit = ?,"
                " floor_at = CASE WHEN ? THEN ? ELSE floor_at END, updated_at = ? WHERE rule_id = ?",
                (fields["name"], json.dumps(fields["schedule"]), fields["goal"], fields["autonomy"],
                 fields["failure_limit"], int(rescheduled), now, now, rule_id),
            )
        return self.get_timer_rule(rule_id)  # type: ignore[return-value]

    def set_timer_rule_enabled(self, rule_id: str, enabled: bool) -> dict[str, Any]:
        """Switch a rule on or off. Switching on starts afresh: no slot from before is fired and the failure count
        is cleared (this is how the operator re-enables a rule that stopped at its failure limit)."""
        self._timer_rule_row(rule_id)
        now = _iso(self.timer_clock())
        with self.storage.transaction() as conn:
            if enabled:
                conn.execute(
                    "UPDATE timer_rules SET enabled = 1, consecutive_failures = 0, disabled_reason = NULL,"
                    " floor_at = ?, updated_at = ? WHERE rule_id = ? AND enabled = 0",
                    (now, now, rule_id),
                )
            else:
                conn.execute(
                    "UPDATE timer_rules SET enabled = 0, disabled_reason = NULL, updated_at = ? WHERE rule_id = ?",
                    (now, rule_id),
                )
        return self.get_timer_rule(rule_id)  # type: ignore[return-value]

    def delete_timer_rule(self, rule_id: str) -> dict[str, Any]:
        """Delete the rule and its fire records; the conversations and runs it opened stay."""
        row = self._timer_rule_row(rule_id)
        with self.storage.transaction() as conn:
            conn.execute("DELETE FROM timer_rule_fires WHERE rule_id = ?", (rule_id,))
            conn.execute("DELETE FROM timer_rules WHERE rule_id = ?", (rule_id,))
        return {"rule_id": rule_id, "project_id": row["project_id"], "deleted": True}

    def dismiss_timer_rule_fire(self, rule_id: str, fire_id: str) -> dict[str, Any]:
        with self.storage.transaction() as conn:
            updated = conn.execute(
                "UPDATE timer_rule_fires SET dismissed_at = ? WHERE fire_id = ? AND rule_id = ?",
                (utc_now_iso(), fire_id, rule_id),
            )
        if not updated.rowcount:
            raise LookupError(f"Fire '{fire_id}' of rule '{rule_id}' not found")
        return self.get_timer_rule(rule_id)  # type: ignore[return-value]

    @staticmethod
    def _clean_rule_fields(
        *, name: Any, schedule: Any, goal: Any, autonomy: Any, failure_limit: Any,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A rule needs a name")
        if len(name.strip()) > NAME_LIMIT:
            raise ValueError(f"A rule's name is at most {NAME_LIMIT} characters")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("A rule needs a goal")
        if len(goal.strip()) > GOAL_LIMIT:
            raise ValueError(f"A rule's goal is at most {GOAL_LIMIT} characters")
        if not isinstance(autonomy, str):
            raise ValueError("autonomy must be 'suggest', 'semi', or 'full'")
        validate_autonomy(autonomy)
        if (not isinstance(failure_limit, int) or isinstance(failure_limit, bool)
                or not 1 <= failure_limit <= FAILURE_LIMIT_MAX):
            raise ValueError(f"failure_limit must be a whole number from 1 to {FAILURE_LIMIT_MAX}")
        return {"name": name.strip(), "schedule": validate_schedule(schedule), "goal": goal.strip(),
                "autonomy": autonomy, "failure_limit": failure_limit}

    # ---- reads -----------------------------------------------------------------------------------------------

    def _timer_rule_row(self, rule_id: str) -> dict[str, Any]:
        row = self.storage.query_one("SELECT * FROM timer_rules WHERE rule_id = ?", (rule_id,))
        if row is None:
            raise LookupError(f"Timer rule '{rule_id}' not found")
        return row

    def get_timer_rule(self, rule_id: str) -> dict[str, Any] | None:
        row = self.storage.query_one("SELECT * FROM timer_rules WHERE rule_id = ?", (rule_id,))
        return self._timer_rule_view(row) if row else None

    def list_timer_rules(self, project_id: str) -> dict[str, Any]:
        if not self.get_project(project_id):
            raise LookupError(f"Project '{project_id}' not found")
        self.settle_timer_rule_runs()
        rows = self.storage.query_all(
            "SELECT * FROM timer_rules WHERE project_id = ? ORDER BY created_at, rowid", (project_id,),
        )
        return {"project_id": project_id, "time_zone": local_zone_label(self.timer_tz),
                "rules": [self._timer_rule_view(row) for row in rows]}

    def _timer_rule_view(self, row: dict[str, Any]) -> dict[str, Any]:
        schedule = json.loads(row["schedule_json"])
        now = self.timer_clock()
        fires = self.storage.query_all(
            "SELECT fire_id, slot, trigger, fired_at, outcome, reason, sync_json, conversation_id, run_id, run_result,"
            " dismissed_at FROM timer_rule_fires WHERE rule_id = ? ORDER BY fired_at DESC, rowid DESC LIMIT ?",
            (row["rule_id"], RECENT_FIRES),
        )
        for fire in fires:
            fire["sync"] = json.loads(fire.pop("sync_json") or "null")
        upcoming = next_slot(schedule, now, _parse(row["floor_at"]), self.timer_tz) if row["enabled"] else None
        return {
            "rule_id": row["rule_id"], "project_id": row["project_id"], "name": row["name"], "schedule": schedule,
            "goal": row["goal"], "autonomy": row["autonomy"], "failure_limit": row["failure_limit"],
            "enabled": bool(row["enabled"]), "consecutive_failures": row["consecutive_failures"],
            "disabled_reason": row["disabled_reason"],
            "next_fire_at": _iso(upcoming) if upcoming else None,
            # In the Broker machine's zone, which is the one the schedule is read in (the browser's may differ).
            "next_fire_local": self._timer_local_text(upcoming) if upcoming else None,
            "last_slot": row["last_slot"], "created_at": row["created_at"], "updated_at": row["updated_at"],
            "recent_fires": fires,
        }

    def _timer_local_text(self, moment: datetime) -> str:
        local = moment.astimezone() if self.timer_tz is None else moment.astimezone(self.timer_tz)
        return local.strftime("%Y-%m-%d %H:%M")

    def timer_rule_names(self, rule_ids: list[str]) -> dict[str, str]:
        ids = [rule_id for rule_id in set(rule_ids) if rule_id]
        if not ids:
            return {}
        rows = self.storage.query_all(
            f"SELECT rule_id, name FROM timer_rules WHERE rule_id IN ({', '.join('?' for _ in ids)})", tuple(ids),
        )
        return {row["rule_id"]: row["name"] for row in rows}

    def timer_rule_inbox_items(self, project_id: str) -> list[dict[str, Any]]:
        """What the operator must act on: a rule that stopped at its failure limit, and a rule whose latest fire
        could not open a run (sync conflict, no Brain, an error). Derived from state, so each item goes away once
        the rule is switched on again, a later fire goes through, or the operator dismisses it."""
        items: list[dict[str, Any]] = []
        for rule in self.storage.query_all(
            "SELECT rule_id, name, enabled, disabled_reason, consecutive_failures, updated_at FROM timer_rules"
            " WHERE project_id = ? ORDER BY created_at, rowid", (project_id,),
        ):
            base = {"run_id": None, "task_id": None, "rule_id": rule["rule_id"], "rule_name": rule["name"]}
            rule_path = f"/api/live/timer-rules/{rule['rule_id']}"
            if not rule["enabled"] and rule["disabled_reason"] == "failure_limit":
                items.append({
                    **base, "kind": "timer_rule_disabled", "sort_at": rule["updated_at"],
                    "reason": {"code": "failure_limit", "failures": rule["consecutive_failures"]},
                    "actions": [{"id": "enable_rule", "method": "POST", "path": f"{rule_path}/enable"}],
                })
            latest = self.storage.query_one(
                "SELECT fire_id, fired_at, outcome, reason, dismissed_at FROM timer_rule_fires WHERE rule_id = ?"
                " AND outcome NOT IN ('firing', 'skipped_open_run', 'skipped_busy', 'skipped_sync_busy')"
                " ORDER BY fired_at DESC, rowid DESC LIMIT 1",
                (rule["rule_id"],),
            )
            if latest and latest["outcome"] in NOTIFY_OUTCOMES and not latest["dismissed_at"]:
                items.append({
                    **base, "kind": "timer_rule_blocked", "sort_at": latest["fired_at"], "fire_id": latest["fire_id"],
                    "reason": {"code": latest["outcome"], "summary": (latest["reason"] or "")[:300]},
                    "actions": [
                        {"id": "run_rule_now", "method": "POST", "path": f"{rule_path}/run-now"},
                        {"id": "dismiss_fire", "method": "POST",
                         "path": f"{rule_path}/fires/{latest['fire_id']}/dismiss"},
                    ],
                })
        return items

    # ---- firing ----------------------------------------------------------------------------------------------

    async def tick_timer_rules(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """One pass of the timer loop: settle finished rule runs, then fire each enabled rule whose newest due slot
        has not been handled (one fire per rule, however many slots were missed)."""
        current = now or self.timer_clock()
        self.settle_timer_rule_runs()
        self._close_stale_fires(current)
        fired: list[dict[str, Any]] = []
        if self.winding_down:
            return fired  # a slot that comes due now is handled at the next start
        for row in self.storage.query_all(
            "SELECT r.rule_id, r.schedule_json, r.floor_at, r.last_slot FROM timer_rules r"
            " JOIN projects p ON p.project_id = r.project_id"
            " WHERE r.enabled = 1 AND p.archived_at IS NULL ORDER BY r.created_at, r.rowid"
        ):
            floor = _parse(row["floor_at"])
            if row["last_slot"]:
                floor = max(floor, _parse(row["last_slot"]))
            slot = latest_slot(json.loads(row["schedule_json"]), current, floor, self.timer_tz)
            if slot is None:
                continue
            try:
                result = await self.fire_timer_rule(row["rule_id"], slot=slot, now=current)
            except Exception:  # one rule's trouble must not stop the others
                logger.exception("Timer rule %s failed to fire", row["rule_id"])
                continue
            if result is not None:
                fired.append(result)
        return fired

    async def fire_timer_rule(
        self, rule_id: str, *, slot: datetime | None = None, now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Fire a rule for `slot` (a scheduled slot) or, with no slot, as "run now" (a slot of its own, allowed on a
        switched-off rule). Returns the fire's record, or None when that slot was already handled."""
        current = now or self.timer_clock()
        trigger = "schedule" if slot is not None else "manual"
        slot_key = _iso(slot) if slot is not None else f"manual:{_iso(current)}:{uuid.uuid4().hex[:6]}"
        fire_id = f"fire-{uuid.uuid4().hex[:10]}"
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rule = conn.execute("SELECT * FROM timer_rules WHERE rule_id = ?", (rule_id,)).fetchone()
            if rule is None:
                raise LookupError(f"Timer rule '{rule_id}' not found")
            rule = dict(rule)
            if trigger == "schedule":
                if not rule["enabled"] or (rule["last_slot"] and _parse(rule["last_slot"]) >= slot):
                    return None
                conn.execute("UPDATE timer_rules SET last_slot = ? WHERE rule_id = ?", (slot_key, rule_id))
            try:
                conn.execute(
                    "INSERT INTO timer_rule_fires (fire_id, rule_id, project_id, slot, trigger, fired_at, outcome)"
                    " VALUES (?, ?, ?, ?, ?, ?, 'firing')",
                    (fire_id, rule_id, rule["project_id"], slot_key, trigger, _iso(current)),
                )
            except sqlite3.IntegrityError:
                return None  # this slot was already fired
        project_id = rule["project_id"]
        busy: set[str] = self.__dict__.setdefault("_timer_busy_projects", set())
        if project_id in busy:
            return self._finish_fire(rule, fire_id, "skipped_busy", "Another rule of this project is firing now.")
        busy.add(project_id)
        try:
            return await self._fire(rule, fire_id, current)
        except Exception as exc:  # recorded and shown to the operator; never left half-done
            logger.exception("Timer rule %s fire %s failed", rule_id, fire_id)
            return self._finish_fire(rule, fire_id, "error", f"Unexpected {type(exc).__name__}: {exc}"[:500])
        finally:
            busy.discard(project_id)

    async def _fire(self, rule: dict[str, Any], fire_id: str, now: datetime) -> dict[str, Any]:
        project_id = rule["project_id"]
        if self._project_has_open_run(project_id):
            return self._finish_fire(rule, fire_id, "skipped_open_run", "The project already has an open run.")
        if not (self.get_project(project_id) or {}).get("integration_commit"):
            return self._finish_fire(rule, fire_id, "error", "The project has no code yet; finish its import first.")
        brain_id = self._rule_brain(project_id)
        if brain_id is None:
            return self._finish_fire(rule, fire_id, "no_brain", "No active Brain works on this project.")
        sync = await self._timer_presync(project_id)
        if sync["status"] == "blocked":
            return self._finish_fire(rule, fire_id, "sync_blocked", sync["detail"], sync=sync)
        if sync["status"] == "wait":
            return self._finish_fire(rule, fire_id, "skipped_sync_busy", sync["detail"], sync=sync)
        if self._project_has_open_run(project_id):  # the sync took time; someone may have started work meanwhile
            return self._finish_fire(rule, fire_id, "skipped_open_run", "The project already has an open run.", sync=sync)
        if self.timer_rule_before_start is not None:
            try:
                self.timer_rule_before_start(project_id)
            except Exception:  # the Broker's stored policy stays in force, as when the 开工 route cannot publish
                logger.debug("Could not publish the canvas policy for project %s", project_id, exc_info=True)
        title = f"{rule['name']} · {self._timer_local_text(now)}"
        try:
            conversation = self.create_conversation(
                project_id=project_id, brain_id=brain_id, title=title, autonomy=rule["autonomy"], rule_id=rule["rule_id"],
            )
        except (LookupError, ValueError, StateConflictError, PolicyViolationError) as exc:
            return self._finish_fire(rule, fire_id, "error", str(exc), sync=sync)
        conversation_id = conversation["conversation_id"]
        try:
            started = self.start_conversation_run(
                conversation_id, goal=rule["goal"], title=rule["name"], autonomy=rule["autonomy"],
            )
        except (LookupError, ValueError, StateConflictError, PolicyViolationError) as exc:
            try:
                self.archive_conversation(conversation_id)  # an empty conversation would only be clutter
            except Exception:  # noqa: BLE001 - the fire's record names it either way
                pass
            return self._finish_fire(rule, fire_id, "error", str(exc), sync=sync, conversation_id=conversation_id)
        return self._finish_fire(
            rule, fire_id, "started", None, sync=sync, conversation_id=conversation_id, run_id=started["run"]["run_id"],
        )

    def _finish_fire(
        self, rule: dict[str, Any], fire_id: str, outcome: str, reason: str | None, *, sync: dict[str, Any] | None = None,
        conversation_id: str | None = None, run_id: str | None = None,
    ) -> dict[str, Any]:
        severity = "WARN" if outcome in NOTIFY_OUTCOMES else "INFO"
        words = {
            "started": "started a run", "skipped_open_run": "skipped: the project has an open run",
            "skipped_busy": "skipped: another rule is firing", "skipped_sync_busy": "skipped: a sync is being verified",
            "sync_blocked": "did not start: the sync could not bring the baseline in",
            "no_brain": "did not start: no Brain", "error": "did not start",
        }[outcome]
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE timer_rule_fires SET outcome = ?, reason = ?, sync_json = ?, conversation_id = ?, run_id = ?"
                " WHERE fire_id = ?",
                (outcome, (reason or None) and reason[:500], json.dumps(sync) if sync else None, conversation_id,
                 run_id, fire_id),
            )
            event = self._emit_event(
                conn=conn, event_type="timer_rule.fired", severity=severity, project_id=rule["project_id"],
                actor_kind="broker", actor_id=f"timer:{rule['rule_id']}",
                summary=f"Timer rule '{rule['name']}' {words}" + (f": {reason}" if reason else "")[:300],
                payload={"rule_id": rule["rule_id"], "fire_id": fire_id, "outcome": outcome,
                         "conversation_id": conversation_id, "run_id": run_id,
                         "sync": (sync or {}).get("status")},
            )
        self._broadcast_events([event], rule["project_id"])
        fire = self.storage.query_one("SELECT * FROM timer_rule_fires WHERE fire_id = ?", (fire_id,))
        fire["sync"] = json.loads(fire.pop("sync_json") or "null")
        return fire

    def _close_stale_fires(self, now: datetime) -> None:
        """A fire left `firing` by a stopped process: record it as an error the operator sees, never fire it again."""
        cutoff = _iso(now - timedelta(seconds=STALE_FIRE_SEC))
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE timer_rule_fires SET outcome = 'error', reason = 'Interrupted before it finished'"
                " WHERE outcome = 'firing' AND fired_at < ?", (cutoff,),
            )

    def _project_has_open_run(self, project_id: str) -> bool:
        placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        return self.storage.query_one(
            f"SELECT 1 FROM runs WHERE project_id = ? AND status IN ({placeholders}) LIMIT 1",
            (project_id, *OPEN_RUN_STATUSES),
        ) is not None

    def _rule_brain(self, project_id: str) -> str | None:
        """The Brain a new conversation on the project gets in Studio: the first active one (by ID) on the project."""
        for row in self.storage.query_all(
            "SELECT brain_id, project_ids_json, token_hash FROM brains WHERE revoked_at IS NULL ORDER BY brain_id"
        ):
            if not row["token_hash"].startswith(TOKEN_ENDED) and project_id in self.storage.loads(row["project_ids_json"], []):
                return row["brain_id"]
        return None

    # ---- pre-sync --------------------------------------------------------------------------------------------

    async def _timer_presync(self, project_id: str) -> dict[str, Any]:
        """Bring the baseline's new commits into the integration branch with the code the Sync button uses.

        `status`: `synced` (brought in), `up_to_date`, `skipped` (this kind of source is not synced by a rule; the run
        starts without it), `wait` (an earlier sync's merge is still being verified) or `blocked` (a conflict or a
        failure: no run). Git calls that may wait on a host run on a thread; scheduler writes stay on the loop."""
        source = self.project_source(project_id)
        kind = _sync_kind(source)
        result: dict[str, Any] = {"kind": kind}
        project = self.get_project(project_id)
        if kind is None or kind.startswith("node_"):
            why = ("only the node holding the source can tell what changed"
                   if kind else "the project has no recorded source to sync from")
            return {**result, "status": "skipped", "detail": f"Started without a sync: {why}."}
        self.settle_baseline_syncs(project_id)
        if (self.latest_open_sync(project_id) or {}).get("status") == "VERIFYING":
            return {**result, "status": "wait", "detail": "The last sync's merge is still being verified on a Worker."}
        failed = self._failed_sync_not_taken_in(project_id)
        if failed:  # the same merge would only fail its checks again: the operator decides, so no run is opened
            names = ", ".join(str(check.get("name")) for check in failed["checks"][:5])
            return {**result, "status": "blocked", "sync_id": failed["sync_id"],
                    "detail": f"The last sync's merge of {failed['label']} failed post-merge verification ({names}); "
                    "fix it or sync by hand first."}
        try:
            if kind == "local_git":
                branch = str((project["config"]["git"].get("protected_branches") or ["main"])[0])
                outcome = self.sync_local_baseline(
                    project_id, branch=branch.removeprefix("refs/heads/"), source_path=source["path"],
                    actor_id="operator",
                )
            elif kind == "local_folder":
                if not Path(source["path"]).is_dir():
                    raise ValueError(f"There is no directory at '{source['path']}' any more")
                snap = await asyncio.to_thread(self.take_folder_snapshot, project_id)
                if not snap["changed"]:
                    return {**result, "status": "up_to_date", "detail": "No new changes in the folder."}
                outcome = self.bring_baseline_in(
                    project_id, snap["commit"], kind=kind, label=f"the folder {snap['path']}",
                    folder={"kind": "local_dir"},
                )
            elif kind == "several":
                outcome = await self.sync_sources(project_id)
            else:
                outcome = await self._timer_upstream_sync(project_id)
        except UpstreamError as exc:
            return {**result, "status": "blocked", "detail": str(exc.as_dict().get("message") or exc)[:500]}
        except (LookupError, ValueError, StateConflictError, PolicyViolationError) as exc:
            return {**result, "status": "blocked", "detail": str(exc)[:500]}
        state = outcome.get("outcome")
        result["outcome"] = state
        if state == "up_to_date":
            return {**result, "status": "up_to_date", "detail": "The integration branch already had the baseline."}
        if state in ("fast_forward", "merged"):
            return {**result, "status": "synced", "detail": f"Brought the baseline in ({state.replace('_', '-')})."}
        if state == "verifying":
            return {**result, "status": "wait", "detail": "The baseline's merge is being verified on a Worker first."}
        if state == "conflict":
            files = ", ".join(outcome.get("conflict_files", [])[:5])
            return {**result, "status": "blocked", "sync_id": outcome.get("sync_id"),
                    "detail": f"The baseline conflicts with the integration branch in {files}; nothing was changed."}
        return {**result, "status": "blocked", "detail": str(outcome.get("message") or outcome.get("reason") or f"Sync ended as {state}.")[:500]}

    def _failed_sync_not_taken_in(self, project_id: str) -> dict[str, Any] | None:
        """The project's latest finished sync, when its merge failed post-merge verification and its baseline is
        still not in the integration branch."""
        row = self.storage.query_one(
            "SELECT sync_id, label, baseline_commit, status, result_json FROM baseline_syncs WHERE project_id = ?"
            " AND status NOT IN ('VERIFYING', 'CONFLICT') ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_id,),
        )
        if not row or row["status"] != "FAILED":
            return None
        checks = (self.storage.loads(row["result_json"], {}) or {}).get("failed_checks") or []
        integration = (self.get_project(project_id) or {}).get("integration_commit")
        if not checks or not integration or self._is_ancestor(project_id, row["baseline_commit"], integration):
            return None
        return {"sync_id": row["sync_id"], "label": row["label"], "checks": checks}

    async def _timer_upstream_sync(self, project_id: str) -> dict[str, Any]:
        """As the Sync button's upstream job (`live_upstream.start_baseline_sync`): fetch the upstream branch on a
        thread (the credential lookup may renew a login over the network), then on the loop fast-forward the
        Broker's copy of it and bring that commit in."""
        upstream = self.project_upstream(project_id)
        pin = f"refs/ma-upstream/{uuid.uuid4().hex}"

        def fetch() -> None:
            credential = self.upstream_credential(upstream["host"], project_id)
            try:
                fetch_upstream(
                    self.config.bare_repos_dir / f"{project_id}.git", upstream["url"], branch=upstream["branch"],
                    dest_ref=pin, credential=credential,
                )
            except UpstreamError as exc:
                raise self.explain_upstream_failure(exc, upstream["host"], credential) from None

        await asyncio.to_thread(fetch)
        mirrored = self.fast_forward_upstream(project_id, pin)
        return self.bring_baseline_in(
            project_id, mirrored["new_commit"], kind="upstream", label=f"{upstream['branch']} of {upstream['url']}",
        )

    # ---- run outcomes ----------------------------------------------------------------------------------------

    def settle_timer_rule_runs(self) -> None:
        """Record, once, how each rule-opened run ended, and keep each rule's count of consecutive failed runs.

        Success: completed with no exhausted task and no failed closing check. Failure: completed otherwise, ended
        by the Brain, or paused by the circuit breaker (counted when the pause is seen, or when a paused run is
        cancelled; the run stays the operator's to resume or cancel). A run the operator cancelled otherwise, or one
        deleted, counts as neither."""
        rows = self.storage.query_all(
            "SELECT f.fire_id, f.rule_id, f.run_id, r.status FROM timer_rule_fires f"
            " LEFT JOIN runs r ON r.run_id = f.run_id"
            " WHERE f.run_id IS NOT NULL AND f.run_result IS NULL ORDER BY f.fired_at, f.rowid"
        )
        for row in rows:
            result, why = self._rule_run_result(row["run_id"], row["status"])
            if result is None:
                continue
            events: list[dict[str, Any]] = []
            with self.storage.transaction() as conn:
                conn.execute("BEGIN IMMEDIATE")
                claimed = conn.execute(
                    "UPDATE timer_rule_fires SET run_result = ?, run_result_at = ? WHERE fire_id = ? AND run_result IS NULL",
                    (result, utc_now_iso(), row["fire_id"]),
                )
                rule = conn.execute("SELECT * FROM timer_rules WHERE rule_id = ?", (row["rule_id"],)).fetchone()
                if not claimed.rowcount or rule is None:
                    continue
                if result == "succeeded":
                    conn.execute("UPDATE timer_rules SET consecutive_failures = 0 WHERE rule_id = ?", (row["rule_id"],))
                elif result == "failed":
                    failures = rule["consecutive_failures"] + 1
                    stop = bool(rule["enabled"]) and failures >= rule["failure_limit"]
                    conn.execute(
                        "UPDATE timer_rules SET consecutive_failures = ?, enabled = CASE WHEN ? THEN 0 ELSE enabled END,"
                        " disabled_reason = CASE WHEN ? THEN 'failure_limit' ELSE disabled_reason END,"
                        " updated_at = CASE WHEN ? THEN ? ELSE updated_at END WHERE rule_id = ?",
                        (failures, int(stop), int(stop), int(stop), utc_now_iso(), row["rule_id"]),
                    )
                    if stop:
                        events.append(self._emit_event(
                            conn=conn, event_type="timer_rule.disabled", severity="WARN",
                            project_id=rule["project_id"], actor_kind="broker", actor_id=f"timer:{rule['rule_id']}",
                            summary=f"Timer rule '{rule['name']}' switched itself off after {failures} failed runs "
                            f"in a row (last: {why})"[:500],
                            payload={"rule_id": rule["rule_id"], "failures": failures, "run_id": row["run_id"]},
                        ))
            if events:
                self._broadcast_events(events, events[0]["project_id"])

    def _rule_run_result(self, run_id: str, status: str | None) -> tuple[str | None, str]:
        if status is None:
            return "cancelled", "the run was deleted"
        if status == "PAUSED_CIRCUIT_OPEN":
            return "failed", "the circuit breaker paused the run"
        if status == "ABORTED":
            if self.storage.query_one(
                "SELECT 1 FROM events WHERE run_id = ? AND event_type = 'run.paused_circuit_open' LIMIT 1", (run_id,),
            ):
                return "failed", "the circuit breaker paused the run"  # and it was then cancelled
            event = self.storage.query_one(
                "SELECT event_json FROM events WHERE run_id = ? AND event_type = 'run.aborted' ORDER BY seq DESC LIMIT 1",
                (run_id,),
            )
            actor = (self.storage.loads(event["event_json"]) if event else {}).get("actor", {})
            if actor.get("kind") == "human":
                return "cancelled", "the operator cancelled the run"
            return "failed", "the run was ended without finishing"
        if status != "COMPLETED":
            return None, ""
        payload = self._completion_payload(run_id)
        if payload.get("exhausted_task_ids"):
            return "failed", "tasks ran out of attempts"
        closing = payload.get("closing_check")
        if closing and closing.get("status") != "PASSED":
            return "failed", "the closing check did not pass"
        return "succeeded", ""
