"""Scope lookups shared by submission and claim transactions."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from fnmatch import fnmatchcase
from sqlite3 import Connection, Row
from typing import Any

from ma_core.messages import tr
from ma_core.task_scope import overlapping_patterns
from ma_git.worktree_manager import GLOBAL_FORBIDDEN_PATHS

from ma_broker.scheduling.branch_cleanup import read_only_spec
from ma_broker.scheduling.common import PolicyViolationError


_IN_FLIGHT_SCOPES = """
    SELECT task_id, run_id, spec_json
    FROM tasks
    WHERE project_id = ?
      AND status IN ('AWAITING_APPROVAL', 'QUEUED', 'LEASED', 'RUNNING', 'IN_REVIEW', 'NEEDS_DECISION',
                     'MERGE_VERIFYING', 'MERGE_CONFLICT')
      AND json_type(spec_json, '$.scope.paths') = 'array'
"""

# Older rows have second precision. Strip the UTC suffix so timestamps with
# fractional seconds sort after the corresponding whole second. Tasks submitted
# in one batch share a timestamp and are inserted in submission order.
_DISPATCH_ORDER = "rtrim(created_at, 'Z'), rowid"


def _scope_paths(spec: dict[str, Any]) -> list[str]:
    """An empty list exempts tasks from scope queuing because explorations never merge and read-only tasks change no files."""
    if spec.get("explore") or read_only_spec(spec):
        return []
    return spec.get("scope", {}).get("paths", [])


def dispatch_scope_overlaps(
    conn: Connection, project_id: str, specs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Pairs of submitted and in-flight tasks whose scopes overlap, with the other task's run and owner (F30)."""
    scoped = [spec for spec in specs if _scope_paths(spec)]
    if not scoped:
        return []
    existing = [
        (row["task_id"], row["run_id"], paths)
        for row in conn.execute(_IN_FLIGHT_SCOPES + f" ORDER BY {_DISPATCH_ORDER}", (project_id,))
        if (paths := _scope_paths(json.loads(row["spec_json"])))
    ]
    owners: dict[str, str | None] = {}
    overlaps = []
    seen = set()
    for spec in scoped:
        task_id = spec["task_id"]
        for other_id, other_run_id, other_paths in existing:
            pair = frozenset((task_id, other_id))
            if task_id == other_id or pair in seen:
                continue
            patterns = overlapping_patterns(spec["scope"]["paths"], other_paths)
            if patterns:
                seen.add(pair)
                if other_run_id not in owners:
                    row = conn.execute(
                        "SELECT owner_brain_id FROM runs WHERE run_id = ?", (other_run_id,),
                    ).fetchone()
                    owners[other_run_id] = row["owner_brain_id"] if row else None
                overlaps.append({
                    "task_id": task_id,
                    "other_task_id": other_id,
                    "other_run_id": other_run_id,
                    "other_run_owner": owners[other_run_id] or "operator",
                    "same_run": other_run_id == spec.get("run_id"),
                    "patterns": patterns,
                })
    return overlaps


def cross_run_conflicts(overlaps: list[dict[str, Any]], specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Overlaps that the project's `scope_overlap_policy: reject` refuses: another run, exclusive scope."""
    exclusive = {spec["task_id"] for spec in specs if spec.get("scope", {}).get("exclusive", True)}
    return [o for o in overlaps if not o["same_run"] and o["task_id"] in exclusive]


DEFAULT_MAX_TASKS_PER_SUBMIT = 12
DEFAULT_MAX_TASKS_PER_RUN = 40
# Statuses of tasks that never ran or were withdrawn; they do not count toward the Brain's task budgets.
_WITHDRAWN_STATUSES = ("CANCELLED", "DROPPED")


def is_writable_spec(spec: dict[str, Any]) -> bool:
    return spec.get("task_type") != "REVIEW" and spec.get("sandbox_mode") != "read-only"


def covers_whole_repo(pattern: str) -> bool:
    """`**`, `**/*`, `*`, `.`, `./**` and the like: no literal path component at all."""
    parts = [part for part in pattern.strip().split("/") if part not in ("", ".")]
    return all(part in ("*", "**") for part in parts)


def check_brain_guardrails_in_tx(
    conn: Connection, project_cfg: dict[str, Any], run_id: str, specs: list[dict[str, Any]],
) -> None:
    """F57: framework checks on a Brain's submission, like those on an executor's self-report.

    Raises PolicyViolationError naming the rule, the numbers and the fix. Only tasks not yet stored are checked, so an idempotent replay of an accepted submission still succeeds.
    """
    new_specs = [
        spec for spec in specs
        if conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (spec["task_id"],)).fetchone() is None
    ]
    if not new_specs:
        return
    guardrails = project_cfg.get("guardrails") or {}
    protected = [p for p in guardrails.get("protected_paths") or [] if p]

    for spec in new_specs:
        if not is_writable_spec(spec):
            continue
        task_id = spec["task_id"]
        paths = (spec.get("scope") or {}).get("paths") or []
        if not paths:
            raise PolicyViolationError(tr("scope.missing", task_id=task_id))
        whole = [p for p in paths if covers_whole_repo(p)]
        if whole:
            raise PolicyViolationError(tr("scope.whole_repo", task_id=task_id, paths=str(whole)))
        if protected:
            hit = overlapping_patterns(paths, protected)
            if hit:
                raise PolicyViolationError(tr(
                    "scope.protected", task_id=task_id, scope=hit[0], path=hit[1], protected=str(protected),
                ))

    max_submit = int(guardrails.get("max_tasks_per_submit", DEFAULT_MAX_TASKS_PER_SUBMIT))
    if len(new_specs) > max_submit:
        raise PolicyViolationError(
            f"Guardrail max_tasks_per_submit: this submission adds {len(new_specs)} new tasks, over the limit of "
            f"{max_submit}. Submit the first steps now and the rest after they land, or merge small tasks."
        )
    placeholders = ",".join("?" * len(_WITHDRAWN_STATUSES))
    existing = conn.execute(
        f"SELECT COUNT(*) AS n FROM tasks WHERE run_id = ? AND status NOT IN ({placeholders})",
        (run_id, *_WITHDRAWN_STATUSES),
    ).fetchone()["n"]
    max_run = int(guardrails.get("max_tasks_per_run", DEFAULT_MAX_TASKS_PER_RUN))
    if existing + len(new_specs) > max_run:
        raise PolicyViolationError(
            f"Guardrail max_tasks_per_run: run '{run_id}' already has {existing} tasks and this submission adds "
            f"{len(new_specs)}, over the limit of {max_run}. Cancel tasks that are no longer needed, merge small "
            "tasks, or ask the operator to raise the limit."
        )

    reviews: dict[str, list[str]] = {}
    for spec in new_specs:
        reviewed = (spec.get("review_of") or {}).get("task_id")
        if spec.get("task_type") == "REVIEW" and reviewed:
            reviews.setdefault(reviewed, []).append(spec["task_id"])
    for reviewed, review_ids in reviews.items():
        rows = conn.execute(
            f"SELECT task_id FROM tasks WHERE run_id = ? AND task_type = 'REVIEW' AND status NOT IN ({placeholders}) "
            "AND json_extract(spec_json, '$.review_of.task_id') = ?",
            (run_id, *_WITHDRAWN_STATUSES, reviewed),
        ).fetchall()
        all_ids = [row["task_id"] for row in rows] + review_ids
        if len(all_ids) > 1:
            raise PolicyViolationError(
                f"Guardrail one_review_per_task: task '{reviewed}' would have {len(all_ids)} REVIEW tasks "
                f"({', '.join(all_ids)}), over the limit of 1. Keep one review, or cancel the earlier one first."
            )


def _earlier_scope_overlaps(
    conn: Connection, task: Row, spec: dict[str, Any],
) -> Iterator[dict[str, Any]]:
    paths = _scope_paths(spec)
    if not paths or not spec["scope"].get("exclusive", True):
        return
    earlier = conn.execute(
        _IN_FLIGHT_SCOPES + f" AND ({_DISPATCH_ORDER}) < (?, ?) ORDER BY {_DISPATCH_ORDER}",
        (task["project_id"], task["created_at"].removesuffix("Z"), task["submission_rowid"]),
    )
    for other in earlier:
        other_paths = _scope_paths(json.loads(other["spec_json"]))
        if other_paths and (patterns := overlapping_patterns(paths, other_paths)):
            yield {"other_task_id": other["task_id"], "other_run_id": other["run_id"], "patterns": patterns}


def earlier_scope_overlap(conn: Connection, task: Row, spec: dict[str, Any]) -> dict[str, Any] | None:
    return next(_earlier_scope_overlaps(conn, task, spec), None)


def dispatch_scope_waits(conn: Connection, specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Report current queue blockers in claim order, including on idempotent replay."""
    ids = [spec["task_id"] for spec in specs]
    marks = ", ".join("?" for _ in ids)
    queued = conn.execute(
        "SELECT task_id, project_id, created_at, rowid AS submission_rowid, spec_json FROM tasks "
        f"WHERE status = 'QUEUED' AND task_id IN ({marks}) ORDER BY {_DISPATCH_ORDER}", ids,
    )
    waits = []
    for task in queued:
        spec = json.loads(task["spec_json"])
        for overlap in _earlier_scope_overlaps(conn, task, spec):
            other = overlap["other_task_id"]
            if other in spec.get("depends_on", []):
                continue
            tid = task["task_id"]
            patterns = overlap["patterns"]
            shared = ", ".join(dict.fromkeys(patterns))
            waits.append({
                "task_id": tid, "waits_for": other, "patterns": patterns,
                "note": f"Task {tid} must wait for {other} to finish before starting because their scopes overlap on {shared}.",
            })
    return waits


def review_blocks_queued_in_tx(conn: Connection, task_ids: list[str]) -> bool:
    """Whether a queued task of the same project can start only once one of these submitted tasks is merged."""
    marks = ", ".join("?" for _ in task_ids)
    submitted = [_scope_paths(json.loads(row["spec_json"])) for row in conn.execute(
        f"SELECT spec_json FROM tasks WHERE task_id IN ({marks})", task_ids)]
    queued = [_scope_paths(json.loads(row["spec_json"])) for row in conn.execute(
        "SELECT spec_json FROM tasks WHERE status = 'QUEUED'"
        f" AND project_id IN (SELECT project_id FROM tasks WHERE task_id IN ({marks}))", task_ids)]
    return any(overlapping_patterns(wanted, held) for wanted in queued for held in submitted if wanted and held)


# ------------------------------------------------------------------ several code sources: one top-level folder each


def _within_folder(pattern: str, folder: str) -> list[str]:
    """What an `allowed_paths` glob still allows inside `folder`: patterns that all start with it. For the Worker
    (`_match_any_glob`) a `*` may cross "/", so `*.md` becomes `api/*.md`."""
    pattern = pattern.replace("\\", "/").removeprefix("./")
    tokens = re.findall(r"\[!?\]?[^\]]*\]|.", pattern, re.DOTALL)

    def skipping(states: set[int]) -> set[int]:
        """Also the positions reached when a `*` matches nothing (more)."""
        reached = set(states)
        for at in states:
            while at < len(tokens) and tokens[at] == "*":
                at += 1
                reached.add(at)
        return reached

    states = {0}
    for char in folder + "/":
        states = {
            at if tokens[at] == "*" else at + 1
            for at in skipping(states) if at < len(tokens) and (tokens[at] == "*" or fnmatchcase(char, tokens[at]))
        }
    implied = {at for state in states for at in skipping({state}) - {state}}
    return [f"{folder}/{''.join(tokens[at:])}" for at in sorted(states - implied) if at < len(tokens)]


def source_allowed_paths(allowed: Iterable[str], folders: list[str]) -> list[str]:
    """The task's `allowed_paths` limited to the source folders, never wider; [] when they leave nothing."""
    allowed = list(allowed)
    if not allowed:
        return [f"{folder}/**" for folder in folders]
    return list(dict.fromkeys(p for pattern in allowed for folder in folders for p in _within_folder(pattern, folder)))


def source_forbidden_paths(folders: list[str]) -> list[str]:
    """The paths no executor may change, as they are called in each source's folder."""
    return [f"{folder}/{path}" for folder in folders for path in GLOBAL_FORBIDDEN_PATHS]


def _reaches_into(pattern: str, folder: str) -> bool:
    """Whether a scope pattern can match a file in `folder`."""
    parts = [part for part in (pattern + "**" if pattern.endswith("/") else pattern).split("/") if part not in ("", ".")]
    return bool(parts) and (parts[0] == "**" or (len(parts) > 1 and fnmatchcase(folder, parts[0])))


def may_write(spec: dict[str, Any]) -> bool:
    return spec.get("sandbox_mode") != "read-only"


def source_scope_error(spec: dict[str, Any], folders: list[str], removed: Iterable[str] = ()) -> str | None:
    """Why a task that may write cannot run in a project with these source folders, in words; None when it can.
    `removed`: the folders of sources the project no longer has."""
    if not may_write(spec):
        return None
    paths = (spec.get("scope") or {}).get("paths") or []
    allowed = (spec.get("context_pack") or {}).get("allowed_paths") or []
    if (not paths or any(_reaches_into(path, folder) for path in paths for folder in folders)) \
            and source_allowed_paths(allowed, folders):
        return None
    declared = paths or allowed
    gone = [folder for folder in dict.fromkeys(removed)
            if folder not in folders and any(_reaches_into(path, folder) for path in declared)]
    said = {"task_id": spec["task_id"], "paths": ", ".join(declared[:5]), "folders": ", ".join(folders)}
    if gone:
        return tr("scope.source_removed", removed=", ".join(gone), **said)
    return tr("scope.no_source", example=f"{folders[0]}/**", **said)


def files_outside_sources(paths: Iterable[str], folders: Iterable[str]) -> list[str]:
    """The changed files that lie in no source folder. A file or link in the place of a folder is outside too."""
    names = set(folders)
    return [path for path in paths if "/" not in path or path.split("/", 1)[0] not in names]
