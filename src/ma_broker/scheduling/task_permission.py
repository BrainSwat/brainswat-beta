"""How much a task's agent may do: its ceiling in the project, and whether a task may start at the level it asks for.

A task spec may name a `permission_level` (`ma_core/permission_levels.py`). A task that names none runs at the default
of its type or at its agent's ceiling, whichever is lower, and never waits for that; only work on code asks for `edit` at
least, since an agent that may only look would spend an attempt on it for nothing. A level above the ceiling waits until
the operator allows it for that task (`tasks.permission_granted`). At any level a task also waits until the operator
accepted what the agent cannot hold on the machine it would run on (`agent_permissions.accepted_json`). That is about
the machine and holds in every project; the ceiling is set for each project (`agent_project_permissions`).
A task that may not start stays QUEUED. That it waits is computed from these rows whenever somebody asks
(`permission_wait`) and stored nowhere, so an answer counts at once everywhere.

Only the routes the operator uses may grant or accept anything (`granted=True`, `accept_gaps=True`): a planner's calls
may carry the same credentials as the operator's, so who calls decides nothing.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from sqlite3 import Connection, Row
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.messages import tr
from ma_core.permission_levels import (
    DEFAULT_CEILING, EDIT, EDIT_NET, FULL, GAPS, LEVELS, PERMISSION_CAPABILITY, READ, gaps_of, level_of, lower, rank,
    sandbox_mode_of, uncovered,
)

from ma_broker.scheduling.common import PolicyViolationError, StateConflictError

# What a planner is told, in every project snapshot: constant, so a cached prompt stays valid.
PERMISSION_GUIDANCE = (
    "A task spec may name a `permission_level`: `read` (changes no file), `edit` (changes code, its commands have no "
    "network), `edit_net` (the same with network) or `full` (no limits on that machine). Mostly leave it out: work on "
    "code then runs with network, and reviews, checks and research read-only. Name `edit` for work that needs no "
    "network, and a higher level only when the work cannot be done without it. At a level listed for an agent in "
    "`asks_first` the task waits for the user first, because that agent cannot hold the level's limits on its machine: "
    "name it there only when the limit matters. Above an agent's `max_permission` (given "
    "here when it is not `edit_net`) the task waits until the user allows it; an agent at `read` only looks, so give it "
    "no code to change. When an agent stopped with `needs_permission`, `retry_task` with `permission_level` lets it go "
    "on from where it was."
)

# Why a task may not start. The operator can answer the first two; the others end when the agent's machine changes.
ABOVE_CEILING, NOT_GUARANTEED, WORKER_OUTDATED, NOT_SUPPORTED = CAUSES = (
    "above_ceiling", "not_guaranteed", "worker_outdated", "not_supported",
)
ANSWERABLE = (ABOVE_CEILING, NOT_GUARANTEED)

# The executor of a node the Broker has no registration of, as in direct scheduler use: nothing is known to be missing,
# and `full`, which needs a Worker that says it can, is not given to it.
NO_REGISTRATION = {"permission_gaps": {level: [] for level in LEVELS if level != FULL}}


def put_level(spec: dict[str, Any], level: str) -> None:
    """Name `level` in a spec, with what goes with it: `sandbox_mode`, and no file changes in what becomes read-only."""
    if level == READ and spec.get("sandbox_mode") != "read-only" and isinstance(spec.get("verification"), dict):
        spec["verification"]["require_clean_git_diff"] = True
    spec.update(permission_level=level, sandbox_mode=sandbox_mode_of(level))


def settle_level(spec: dict[str, Any]) -> None:
    """Make a named level and `sandbox_mode` agree; the lower one holds. A spec that names no level gets none."""
    if spec.get("permission_level") in LEVELS:
        put_level(spec, level_of(spec))


def level_under(spec: Mapping[str, Any], ceiling: str) -> str:
    """The level a task asks for: the one it names, else its default as far as the ceiling allows. Work on code cannot
    be done by looking, so it asks for `edit` where the ceiling is `read`."""
    level = level_of(spec)
    if spec.get("permission_level") or level == READ:
        return level
    return EDIT if ceiling == READ else lower(level, ceiling)


def is_outdated(executor: Mapping[str, Any], worker_capabilities: Iterable[str]) -> bool:
    """Its Worker cannot run a task at a named level, or cannot say which limits it holds."""
    return "permission_gaps" not in executor or PERMISSION_CAPABILITY not in worker_capabilities


def joint_gaps(executors: Iterable[tuple[Mapping[str, Any], Any]], level: str) -> list[str] | None:
    """What an agent cannot hold at `level` on one or more of its machines; None when none of them runs that level."""
    reported = [found for executor, _ in executors if (found := gaps_of(executor, level)) is not None]
    return sorted({gap for found in reported for gap in found}, key=GAPS.index) if reported else None


def permission_wait(
    level: str, *, ceiling: str, granted: str | None, accepted: Iterable[str], gaps: Iterable[str] | None,
    outdated: bool = False,
) -> dict[str, Any] | None:
    """Why a task may not start at `level` on one executor, or None. `gaps`: what `gaps_of` says of the executor;
    `accepted`: the gaps the operator accepted for this agent at this level."""
    open_gaps = uncovered(gaps or [], accepted)
    if rank(level) > rank(ceiling) and (granted is None or rank(level) > rank(granted)):
        cause = ABOVE_CEILING
    elif level == FULL and outdated:  # never run lower in silence
        cause = WORKER_OUTDATED
    elif gaps is None:
        cause = NOT_SUPPORTED
    elif open_gaps:
        cause = NOT_GUARANTEED
    else:
        return None
    return {"cause": cause, "level": level, "ceiling": ceiling, "gaps": open_gaps}


def can_lower(wait: Mapping[str, Any]) -> bool:
    """Whether the ceiling is an answer: work on code that waits above `read` could not be done there."""
    return wait["cause"] == ABOVE_CEILING and wait["ceiling"] != READ


def least_wait(waits: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    """Of the waits on an agent's machines: none when one of them may start the task, else the easiest to end."""
    if None in waits:
        return None
    return min(waits, key=lambda wait: (CAUSES.index(wait["cause"]), len(wait["gaps"])))


def needed_permission(
    spec: Mapping[str, Any], report: Mapping[str, Any] | None, ran: Mapping[str, Any] | None,
) -> dict[str, str] | None:
    """The level the agent stopped for, when it is above the one its attempt ran with (`ran`, the attempt's
    `permission_json`). Any other stop is an ordinary decision, and a read-only task is never given more."""
    needs = (report or {}).get("needs_permission")
    if not needs or not ran or level_of(spec) == READ or rank(needs["level"]) <= rank(ran["level"]):
        return None
    return {"level": needs["level"], "reason": needs["reason"]}


class TaskPermissionMixin:
    def agent_ceiling(self, agent_id: str, project_id: str) -> str:
        """The highest level an agent's tasks run at in a project without asking. Nothing else reads it, and the project
        is that of the task's row wherever there is a task."""
        row = self.storage.query_one(
            "SELECT ceiling FROM agent_project_permissions WHERE agent_id = ? AND project_id = ?", (agent_id, project_id),
        )
        return row["ceiling"] if row else DEFAULT_CEILING

    def _accepted_gaps_in_tx(self, conn: Connection, agent_id: str) -> dict[str, list[str]]:
        """Per level, the gaps the operator accepted for an agent, in whatever project."""
        row = conn.execute("SELECT accepted_json FROM agent_permissions WHERE agent_id = ?", (agent_id,)).fetchone()
        return self.storage.loads(row["accepted_json"], {}) if row else {}

    def _save_accepted_gaps_in_tx(self, conn: Connection, agent_id: str, accepted: dict[str, list[str]]) -> None:
        conn.execute(
            "INSERT INTO agent_permissions (agent_id, accepted_json, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(agent_id) DO UPDATE SET accepted_json = excluded.accepted_json, updated_at = excluded.updated_at",
            (agent_id, self.storage.dumps(accepted), utc_now_iso()),
        )

    def _accept_gaps_in_tx(self, conn: Connection, agent_id: str, level: str, gaps: Iterable[str]) -> None:
        accepted = self._accepted_gaps_in_tx(conn, agent_id)
        new = uncovered(gaps, accepted.get(level, []))
        if new:
            accepted[level] = sorted({*accepted.get(level, []), *new}, key=GAPS.index)
            self._save_accepted_gaps_in_tx(conn, agent_id, accepted)

    def _permission_gate_in_tx(
        self, conn: Connection, spec: Mapping[str, Any], *, agent_id: str, project_id: str, granted: str | None,
        executors: Iterable[tuple[Mapping[str, Any], Iterable[str]]],
    ) -> tuple[str, dict[str, Any] | None]:
        """The gate: the level this task asks for as a task of `agent_id`, and why it may not start on any of these
        executors (each with its Worker's capabilities), or None. With no executor given, only the ceiling counts."""
        ceiling = self.agent_ceiling(agent_id, project_id)
        level = level_under(spec, ceiling)
        accepted = self._accepted_gaps_in_tx(conn, agent_id).get(level, [])
        rules = {"ceiling": ceiling, "granted": granted, "accepted": accepted}
        return level, least_wait([
            permission_wait(level, gaps=gaps_of(executor, level), outdated=is_outdated(executor, capabilities), **rules)
            for executor, capabilities in executors
        ] or [permission_wait(level, gaps=[], **rules)])

    def _change_level_in_tx(
        self, conn: Connection, task: Row, spec: dict[str, Any], level: str, *, granted: bool,
    ) -> dict[str, str] | None:
        """Put the level a retry names into `spec`; what changed, or None. A task runs on from where it stopped, so it
        stays read-only or not. A planner raises a task to the same level once: when the operator then has it run lower,
        or the agent asks for that level again all the same, the next answer is the operator's."""
        if level not in LEVELS:
            raise ValueError(f"Unknown permission level '{level}'; use one of {', '.join(LEVELS)}")
        if (level_of(spec) == READ) != (level == READ):
            raise PolicyViolationError(tr("permission.stays_read_only" if level_of(spec) == READ else "permission.stays_writable"))
        current = level_under(spec, self.agent_ceiling(spec["target_agent"], task["project_id"]))
        if rank(level) > rank(current) and not granted and conn.execute(
            "SELECT 1 FROM events WHERE task_id = ? AND event_type = 'task.spec_amended'"
            " AND json_extract(event_json, '$.payload.permission_level.to') = ? LIMIT 1", (task["task_id"], level),
        ).fetchone():
            raise StateConflictError(
                f"Task '{task['task_id']}' was already raised to permission level '{level}' once. Whether it gets it again "
                "is the user's decision: tell them why, or have the task done without it"
            )
        put_level(spec, level)
        return {"from": current, "to": level} if level != current else None

    def _level_change_event_in_tx(
        self, conn: Connection, task: Row, change: dict[str, str], *, attempt_no: int, actor_kind: str, actor_id: str,
    ) -> dict[str, Any]:
        """The bound in `_change_level_in_tx` counts these."""
        return self._emit_event(
            conn=conn, event_type="task.spec_amended", severity="INFO", project_id=task["project_id"],
            run_id=task["run_id"], task_id=task["task_id"], attempt_no=attempt_no, actor_kind=actor_kind, actor_id=actor_id,
            summary=f"Permission level of task '{task['task_id']}' changed from {change['from']} to {change['to']}",
            payload={"permission_level": change},
        )

    @staticmethod
    def _grant_level_in_tx(conn: Connection, task_id: str, level: str) -> None:
        granted = conn.execute("SELECT permission_granted FROM tasks WHERE task_id = ?", (task_id,)).fetchone()[0]
        if granted is None or rank(level) > rank(granted):
            conn.execute("UPDATE tasks SET permission_granted = ? WHERE task_id = ?", (level, task_id))

    def decide_task_permission(self, task_id: str, decision: str) -> dict[str, Any]:
        """The operator's answer to a task that waits for them. `allow`: this task may run at the level it names, and
        what its agent cannot hold there is accepted from now on. `lower`: it runs at the agent's ceiling there."""
        if decision not in ("allow", "lower"):
            raise ValueError("decision must be 'allow' or 'lower'")
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not task:
                raise LookupError(f"Task '{task_id}' not found")
            wait = self._task_waiting_reasons_in_tx(conn, [task], time.time()).get(task_id) or {}
            if wait.get("cause") not in ANSWERABLE:
                raise StateConflictError(tr("permission.not_waiting"))
            if decision == "allow":
                if wait["cause"] == ABOVE_CEILING:
                    self._grant_level_in_tx(conn, task_id, wait["level"])
                self._accept_gaps_in_tx(conn, task["target_agent"], wait["level"], wait["gaps"])
                events.append(self._emit_event(
                    conn=conn, event_type="task.permission_granted", severity="INFO", project_id=task["project_id"],
                    run_id=task["run_id"], task_id=task_id, attempt_no=task["attempt_no"], actor_kind="human", actor_id="studio",
                    summary=f"The operator allowed task '{task_id}' to run at permission level '{wait['level']}'",
                    payload={"level": wait["level"], "ceiling": wait["ceiling"], "gaps": wait["gaps"]},
                ))
            elif not can_lower(wait):
                raise StateConflictError(tr(
                    "permission.stays_writable" if wait["cause"] == ABOVE_CEILING else "permission.at_ceiling",
                ))
            else:
                spec = self.storage.loads(task["spec_json"])
                put_level(spec, wait["ceiling"])
                conn.execute(
                    "UPDATE tasks SET spec_json = ?, updated_at = ? WHERE task_id = ?",
                    (self.storage.dumps(spec), utc_now_iso(), task_id),
                )
                events.append(self._level_change_event_in_tx(
                    conn, task, {"from": wait["level"], "to": wait["ceiling"]}, attempt_no=task["attempt_no"],
                    actor_kind="human", actor_id="studio",
                ))
        self._broadcast_events(events, task["project_id"])
        self._notify_workers_of_queued([task_id])
        return {"task_id": task_id, "decision": decision, "waiting": self.permission_waiting(task_id)}

    def permission_waiting(self, task_id: str) -> dict[str, Any] | None:
        """What a dispatch or a retry tells its caller: the queue reason, when that is the task's permission."""
        waiting = self.get_task_waiting_reason(task_id) or {}
        return waiting if "cause" in waiting else None

    def other_ceilings(self, project_id: str, agent_ids: Iterable[str]) -> dict[str, str]:
        """For the planner's snapshot of a project: the ceilings there that are not the default one."""
        found = {agent_id: self.agent_ceiling(agent_id, project_id) for agent_id in agent_ids}
        return {agent_id: ceiling for agent_id, ceiling in found.items() if ceiling != DEFAULT_CEILING}

    def levels_that_ask(self, project_id: str, agent_ids: Iterable[str]) -> dict[str, list[str]]:
        """For the planner's snapshot of a project: the levels within an agent's ceiling there that it cannot hold on any
        of its machines and the operator has not accepted, so that a task at one of them waits for the operator."""
        found: dict[str, list[str]] = {}
        for agent_id in agent_ids:
            executors = [executor for executor, _ in self._agent_executors(agent_id)]
            ceiling = self.agent_ceiling(agent_id, project_id)
            with self.storage.transaction() as conn:
                accepted = self._accepted_gaps_in_tx(conn, agent_id)
            asks = [
                level for level in (READ, EDIT, EDIT_NET) if executors and rank(level) <= rank(ceiling)
                and all(uncovered(gaps_of(executor, level) or [], accepted.get(level, [])) for executor in executors)
            ]
            if asks:
                found[agent_id] = asks
        return found

    def attach_permissions(self, tasks: list[dict[str, Any]]) -> None:
        """`permission` of each task: the level it stands at, what it waits for (from its `waiting`), what its agent
        stopped for, and what its last started attempt ran with."""
        ceilings: dict[tuple[str, str], str] = {}
        with self.storage.transaction() as conn:
            for start in range(0, len(tasks), 400):
                batch = {task["task_id"]: task for task in tasks[start:start + 400]}
                for row in map(dict, conn.execute(
                    f"""
                    SELECT t.task_id, t.project_id, t.target_agent, t.status, t.attempt_no, t.task_type, a.permission_json,
                           json_extract(t.spec_json, '$.sandbox_mode') AS sandbox_mode,
                           json_extract(t.spec_json, '$.permission_level') AS permission_level,
                           a.attempt_no AS ran_no,
                           CASE WHEN t.status = 'NEEDS_DECISION'  -- the only state that reads it; reports are large
                                THEN json_extract(a.report_json, '$.needs_permission') END AS needs_json
                    FROM tasks t LEFT JOIN attempts a ON a.rowid = (
                        SELECT rowid FROM attempts WHERE task_id = t.task_id AND permission_json IS NOT NULL
                        ORDER BY attempt_no DESC, rowid DESC LIMIT 1)
                    WHERE t.task_id IN ({', '.join('?' for _ in batch)})
                    """, list(batch),
                )):
                    held = (row["target_agent"], row["project_id"])
                    if held not in ceilings:
                        ceilings[held] = self.agent_ceiling(*held)
                    ran = self.storage.loads(row["permission_json"], None)
                    current = ran if row["ran_no"] == row["attempt_no"] else None
                    waiting = batch[row["task_id"]].get("waiting") or {}
                    batch[row["task_id"]]["permission"] = {
                        "level": current["level"] if current else level_under(row, ceilings[held]),
                        "waiting": {
                            "reason": waiting["cause"], **{key: waiting[key] for key in ("level", "ceiling", "gaps")},
                        } if "cause" in waiting else None,
                        "needs": needed_permission(
                            row, {"needs_permission": self.storage.loads(row["needs_json"], None)}, current,
                        ) if row["status"] == "NEEDS_DECISION" else None,
                        "ran": {
                            "level": ran["level"], "gaps": ran["gaps"], "not_applied": ran.get("not_applied"),
                        } if ran else None,
                    }

    def _agent_executors(self, agent_id: str) -> list[tuple[dict[str, Any], list[str]]]:
        """The agent on each machine that is online, or on all it is known on when none is."""
        known = [
            (worker["node_status"] == "ONLINE", executor, worker.get("worker_capabilities") or [])
            for worker in self.list_workers(include_offline=True)
            for executor in worker["executors"] if executor["agent_id"] == agent_id
        ]
        online = [entry for entry in known if entry[0]]
        return [(executor, capabilities) for _, executor, capabilities in online or known]

    def open_gaps(self, agent_id: str, level: str) -> list[str]:
        """What the agent cannot hold at `level` and the operator has not accepted yet."""
        with self.storage.transaction() as conn:
            accepted = self._accepted_gaps_in_tx(conn, agent_id)
        return uncovered(joint_gaps(self._agent_executors(agent_id), level) or [], accepted.get(level, []))

    def _accept_dispatch_in_tx(self, conn: Connection, spec: Mapping[str, Any], project_id: str) -> None:
        """The operator dispatched this task having read what its agent cannot hold: remember that as accepted."""
        agent_id = spec["target_agent"]
        level = level_under(spec, self.agent_ceiling(agent_id, project_id))
        self._accept_gaps_in_tx(conn, agent_id, level, joint_gaps(self._agent_executors(agent_id), level) or [])

    def _require_ceiling_project(self, project_id: str) -> None:
        """Also what keeps a ceiling from being stored for a project that is made later."""
        if not self.storage.query_one("SELECT 1 FROM projects WHERE project_id = ?", (project_id,)):
            raise LookupError(tr("permission.unknown_project", project_id=project_id))

    def agent_permission(self, agent_id: str, project_id: str) -> dict[str, Any]:
        """What the agent's card shows in a project: `ceiling` is the one there, the rest is the same in every project.
        A level missing from `gaps` is one the agent cannot run at on its machine."""
        self._require_ceiling_project(project_id)
        executors = self._agent_executors(agent_id)
        with self.storage.transaction() as conn:
            accepted = self._accepted_gaps_in_tx(conn, agent_id)
        return {
            "ceiling": self.agent_ceiling(agent_id, project_id),
            "gaps": {level: gaps for level in LEVELS if (gaps := joint_gaps(executors, level)) is not None},
            "accepted": {level: accepted[level] for level in LEVELS if accepted.get(level)},
            "worker_outdated": any(is_outdated(executor, capabilities) for executor, capabilities in executors),
        }

    def set_agent_permission(
        self, agent_id: str, project_id: str, *, ceiling: str | None = None, accept: str | None = None,
        withdraw: str | None = None, confirm: bool = False,
    ) -> dict[str, Any]:
        """The operator's settings of one agent: its ceiling in this project, and in every project the gaps it has now at
        the level `accept`, and a level whose acceptance is taken back (`withdraw`). That holds from the next claim on: a
        queued task that needs it asks again, and one that is running is left alone."""
        if ceiling is None and accept is None and withdraw is None:
            raise ValueError("Pass ceiling, accept or withdraw")
        if accept is not None and accept == withdraw:
            raise ValueError("A level cannot be accepted and withdrawn at once")
        for level in (ceiling, accept, withdraw):
            if level is not None and level not in LEVELS:
                raise ValueError(f"Unknown permission level '{level}'; use one of {', '.join(LEVELS)}")
        if ceiling == FULL and confirm is not True:
            raise ValueError(tr("permission.full_needs_confirm"))
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_ceiling_project(project_id)
            if ceiling is not None:
                conn.execute(
                    "INSERT INTO agent_project_permissions (agent_id, project_id, ceiling, updated_at) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(agent_id, project_id) DO UPDATE SET ceiling = excluded.ceiling,"
                    " updated_at = excluded.updated_at",
                    (agent_id, project_id, ceiling, utc_now_iso()),
                )
            if accept is not None:
                gaps = joint_gaps(self._agent_executors(agent_id), accept) or []
                self._accept_gaps_in_tx(conn, agent_id, accept, gaps)
            if withdraw is not None:
                accepted = self._accepted_gaps_in_tx(conn, agent_id)
                if accepted.pop(withdraw, None):
                    self._save_accepted_gaps_in_tx(conn, agent_id, accepted)
            queued = [row["task_id"] for row in conn.execute(
                "SELECT task_id FROM tasks WHERE target_agent = ? AND status = 'QUEUED'", (agent_id,),
            )]
        self._notify_workers_of_queued(queued)
        return self.agent_permission(agent_id, project_id)
