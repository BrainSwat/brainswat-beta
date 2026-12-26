"""Delivering a several-source project: all of its places are checked together, or nothing leaves this machine.

`request_delivery` records the delivery and `advance_deliveries`, called from its own loop in the Broker's lifespan,
takes it through its steps:

- PREPARING: every source is as it was at the last sync, every folder is there and nothing lies outside them; each
  source's commit is made (`compose.project`) and pinned, where it goes is decided once, and each place is tried
  without writing (`_preflight_source`);
- CHECKING: a Worker runs the project's commands on that very commit (the `verify_merge` diagnostic). Only real exit
  codes let the delivery go on (invariant 2), and a check that could not run ends it;
- PUBLISHING: the places are tried once more, then written: every branch, then every pull request, then the plain
  folders. A failure before anything was sent ends the delivery as FAILED; after that it is PARTIAL, and a retry does
  only what is missing, at the same commits.

What was sent is never undone, and nothing is forced, deleted or tagged (invariant 3: `push_commit`, and
`_require_free_branch` for a repository on this machine). Before a place is written it is marked, so that after a
crash the delivery knows that it may have been. Every step has a deadline (`reap_deliveries`), and the operator can
cancel at any time: a step under way finishes the one place it is at, and records it.

Git and the network run on threads, outside any transaction; `delivery_http` is there for tests alone.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import stat
import time
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

import httpx

from ma_core import integrations
from ma_core.config import utc_now_iso
from ma_core.messages import msg, text, tr
from ma_git import compose
from ma_git.github_pr import (
    DEFAULT_API_BASE, branch_contains, build_delivery_body, merge_commit_of, open_pull_request, repository_facts,
)
from ma_git.upstream import FETCH_TIMEOUT_SEC, RESULT_BRANCH_PREFIX, UpstreamError, probe_upstream, push_commit
from ma_worker import dir_import

from ma_broker.scheduling.common import StateConflictError
from ma_broker.scheduling.lifecycle import OPEN_RUN_STATUSES
from ma_broker.scheduling.merge_checks import (
    DEFAULT_COMMAND_TIMEOUT_SEC, DEFAULT_PREPARE_TIMEOUT_SEC, MERGE_CHECK_GRACE_SEC, stage_branch_for,
)
from ma_broker.scheduling.projects import _git_at, is_repository_at
from ma_broker.scheduling.source_items import OPEN_DELIVERY_STATUSES


logger = logging.getLogger(__name__)

SYNC_REF = "refs/bswat/sources/sync"
PREPARE_DEADLINE_SEC = FETCH_TIMEOUT_SEC + 900
PUBLISH_DEADLINE_SEC = 1800  # for one place; each one starts it again
NAMES_SHOWN = 5
DETAIL_CHARS = 200
_KEY = re.compile(r"[\x21-\x7e]{1,200}")
# A home directory in a title: `/home/alice`, `/Users/alice`, `/mnt/c/Users/alice`, `C:\Users\User Lee`.
_HOMES = (
    re.compile(r"(?i)(?<![\w.~-])(?:[a-z]:[\\/]+|\\+)users[\\/]+(?:[^\\/\n\"'`<>|:*?]+(?=[\\/])|[^\\/\s\"'`<>|:*?)\]]+)"),
    re.compile(r"(?i)(?<![\w.~-])(?:/mnt/[a-z])?/(?:home|users)/[^/\s\"'`<>|:*?)\]]+"),
)


class _Refused(Exception):
    """Why a delivery cannot go on (`msg()`), and what is wrong at which source."""

    def __init__(self, reason: Any, errors: dict[str, Any] | None = None) -> None:
        super().__init__("delivery refused")
        self.reason = reason
        self.errors = errors or {}


class _PlaceFailed(Exception):
    """One place cannot be written, or was not. `uncertain`: it may have been written all the same."""

    def __init__(self, reason: Any, *, uncertain: bool = False) -> None:
        super().__init__("place failed")
        self.reason = reason
        self.uncertain = uncertain


def delivery_refs(delivery_id: str) -> str:
    return f"refs/bswat/deliveries/{delivery_id}/"


def delivered_ref(source_id: str) -> str:
    return f"refs/bswat/sources/delivered/{source_id}"


def delivery_commands(config: dict[str, Any]) -> list[dict[str, Any]]:
    """What must pass before a delivery: the landing commands, else the project's default ones. Commands of which none
    is required check nothing."""
    commands = list(config.get("land_verification_commands") or config.get("default_verification_commands") or [])
    return commands if any(command.get("required", True) for command in commands) else []


def _shown(names: Iterable[str]) -> str:
    names = list(names)
    return ", ".join(names[:NAMES_SHOWN]) + (" …" if len(names) > NAMES_SHOWN else "")


def _places_refused(folders: dict[str, str], errors: dict[str, Any]) -> _Refused:
    """`errors`: what is wrong at each source."""
    if len(errors) == 1:
        ((source_id, reason),) = errors.items()
        return _Refused(msg("delivery.source", folder=folders[source_id], reason=reason), errors)
    return _Refused(msg("delivery.some_not_ready", folders=_shown(folders[sid] for sid in errors)), errors)


def _needs_sync(reason: Any) -> bool:
    """The delivery stopped at code that is newer than what the last sync took: only a sync helps."""
    if not isinstance(reason, dict):
        return False
    return reason.get("key") in ("delivery.sources_moved", "delivery.folder_changed") or _needs_sync(
        (reason.get("params") or {}).get("reason"))


def without_home_paths(value: str, places: Iterable[tuple[str, str]]) -> str:
    """Text for a pull request: the sources' own paths become their folder names, any home directory becomes `~`."""
    known = [*sorted(places, key=lambda place: -len(place[0])), (str(Path.home()), "~")]
    for path, name in known:
        if len(path) > 1:
            value = re.sub(rf"(?<![\w.~-]){re.escape(path)}(?![\w-])", lambda _found, name=name: name, value)
    for pattern in _HOMES:
        value = pattern.sub("~", value)
    return value


# ------------------------------------------------------------------ plain folders


def _tree_states(bare: Path, commit: str) -> dict[str, tuple[str, str]]:
    """Path to (mode, blob) of a commit's files."""
    listed = dir_import._git(["--git-dir", str(bare), "ls-tree", "-r", "-z", commit]).stdout
    states = {}
    for entry in listed.split(b"\0"):
        head, _, name = entry.partition(b"\t")
        if name:
            mode, kind, sha = head.decode("ascii").split()
            if kind == "blob":
                states[os.fsdecode(name)] = (mode, sha)
    return states


def _disk_state(path: str) -> tuple[str, str] | None:
    full = dir_import._long_path(path)
    try:
        found = os.lstat(full)
        if stat.S_ISLNK(found.st_mode):
            target = os.readlink(full)
            mode, data = "120000", os.fsencode(target.replace("\\", "/") if os.name == "nt" else target)
        elif stat.S_ISREG(found.st_mode):
            mode, data = "100755" if found.st_mode & 0o100 else "100644", Path(full).read_bytes()
        else:
            return "other", ""
    except (FileNotFoundError, NotADirectoryError):
        return None
    return mode, hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def changed_since(bare: Path, path: str, base: str, commit: str) -> list[str]:
    """The project's files in a plain folder that hold neither what `base` has nor what `commit` has: somebody changed
    them. What a write-back that was cut off had already written counts as unchanged, so it can be repeated. Unlike a
    snapshot this sees files the folder's own .gitignore hides, which a write-back would replace as well."""
    before, after = _tree_states(bare, base), _tree_states(bare, commit)
    same_name: dict[str, list[str]] = {}
    for name in before.keys() | after.keys():
        same_name.setdefault(name.casefold(), []).append(name)

    def equal(found: tuple[str, str] | None, wanted: tuple[str, str] | None) -> bool:
        if os.name == "nt" and found and wanted:  # no executable bit, and a link may be a plain file there
            return found[1] == wanted[1]
        return found == wanted

    changed = []
    for name in sorted(before.keys() | after.keys()):
        full = os.path.join(path, name)
        found = _disk_state(full)
        # On a system that ignores case a file renamed only in case is one file under both names.
        names = [other for other in same_name[name.casefold()]
                 if other == name or dir_import._same_file(full, os.path.join(path, other))]
        if not any(equal(found, side.get(other)) for other in names for side in (before, after)):
            changed.append(name)
    return changed


# ------------------------------------------------------------------ the mixin


class DeliveriesMixin:
    delivery_http: httpx.BaseTransport | None = None

    # ---- the plan --------------------------------------------------------------------------------------------------

    def several_delivery_plan(self, project_id: str) -> dict[str, Any]:
        """What "Deliver" does for a several-source project now, in the shape of the one-source plan. Reads this
        machine only, never the network; runs git: call it off the event loop."""
        project = self.get_project(project_id)
        items = self.source_items(project_id)
        open_row = self.open_delivery(project_id)
        details: dict[str, Any] = {"items": [], "warnings": [], "open": self._delivery_view(open_row) if open_row else None}
        plan = {"project_id": project_id, "kind": "several", "available": False, "reason_code": None, "reason": None,
                "run_id": None, "details": details}

        def refuse(code: str, reason: Any) -> dict[str, Any]:
            return {**plan, "reason_code": code, "reason": text(reason)[:600]}

        views = {item["source_id"]: self.source_view(item)["delivery"] for item in items}
        refused = self._delivery_blocker(project, items)
        named: list[str] = []  # the kinds of the places that pull requests will name and link
        for item in items:
            entry = {"source_id": item["source_id"], "folder": item["folder"], **views[item["source_id"]], "files": None,
                     "commits": None}
            details["items"].append(entry)
            if refused is None:
                try:
                    work = self._source_work(project, item)
                except compose.ComposeError as exc:
                    logger.warning("Delivery plan of %s: %s", project_id, exc.reason)
                    refused = ("unreadable", msg("delivery.unreadable"))
                    continue
                entry.update(files=work["files"], commits=work["commits"])
                if work["unchanged"]:
                    entry.update(kind="unchanged", available=True, reason_code="unchanged", reason=tr("delivery.unchanged"))
                    continue
                if work["rewritten"]:
                    details["warnings"].append(tr("delivery.warn_rewritten", folder=item["folder"]))
            if item["kind"] == "git_url" or entry["kind"] in ("pull_request", "unknown"):
                named.append(entry["kind"])
        if len(named) > 1 and set(named) != {"branch"}:
            details["warnings"].append(tr("delivery.warn_names"))
        if open_row:
            return refuse("delivery_open", msg("sources.delivery_open"))
        if self.delivery_in_flight(project_id):
            return refuse("stopping", msg("delivery.stopping"))
        if refused:
            return refuse(*refused)
        if same := self._same_repository(items, {source_id: view["kind"] for source_id, view in views.items()}):
            return refuse("same_repository", same)
        changed = [entry for entry in details["items"] if entry["kind"] != "unchanged"]
        if not changed:
            return refuse("nothing", msg("delivery.nothing"))
        if closed := next((entry for entry in changed if not entry["available"]), None):
            return refuse("source", msg("delivery.source", folder=closed["folder"], reason=closed["reason"]))
        return {**plan, "available": True}

    def _delivery_blocker(self, project: dict[str, Any], items: list[dict[str, Any]]) -> tuple[str, Any] | None:
        """What keeps the project as a whole from being delivered: (code, message). Local git and SQLite only."""
        project_id, commit = project["project_id"], project["integration_commit"]
        if not commit:
            return "no_code", msg("delivery.no_code")
        if blocked := self._delivery_waits_for(project):
            return blocked
        if not delivery_commands(project["config"]):
            return "no_verification", msg("delivery.no_checks")
        folders = [item["folder"] for item in items]
        try:
            missing = compose.missing_folders(self._delivery_repo(project_id), commit, folders)
        except compose.ComposeError as exc:
            logger.warning("Delivery of %s: %s", project_id, exc.reason)
            return "unreadable", msg("delivery.unreadable")
        if missing:
            return "missing_folder", msg("delivery.missing_folder", folders=_shown(missing))
        # The first composed commit holds the folders alone, so anything else at the top was put there since.
        root = self._bare_git(project_id, "ls-tree", "--name-only", "-z", commit).stdout.split("\0")
        if stray := sorted({name for name in root if name} - set(folders)):
            return "stray", msg("delivery.stray", paths=_shown(stray))
        return None

    def _delivery_waits_for(self, project: dict[str, Any]) -> tuple[str, Any] | None:
        """What must end first: SQLite only, so it is asked again inside the transaction that starts a delivery."""
        project_id = project["project_id"]
        if project.get("archived_at"):
            return "archived", msg("delivery.archived")
        marks = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        # A batch without a task yet has nothing in the project's code.
        run = self.storage.query_one(
            f"SELECT run_id, title FROM runs r WHERE project_id = ? AND status IN ({marks})"
            " AND EXISTS (SELECT 1 FROM tasks t WHERE t.run_id = r.run_id) ORDER BY started_at LIMIT 1",
            (project_id, *OPEN_RUN_STATUSES),
        )
        if run:
            return "run_open", msg("delivery.work_open", title=run["title"] or run["run_id"])
        # A merge under verification changes the code by itself. An unsolved conflict means that a source moved, so a
        # delivery would only be refused at its end; fetching again ends one that is settled.
        syncs = {row["status"] for row in self.storage.query_all(
            "SELECT DISTINCT status FROM baseline_syncs WHERE project_id = ? AND status IN ('VERIFYING', 'CONFLICT')", (project_id,),
        )}
        if "VERIFYING" in syncs:
            return "sync_open", msg("delivery.sync_open")
        if self.undo_open(project_id):
            return "undo_open", msg("undo.delivery_waits")
        if syncs:
            return "sync_conflict", msg("delivery.sync_conflict")
        return None

    def _source_work(self, project: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        """`_make_source_work`, remembered until the code or the source moves: a plan is read often."""
        known = (project["integration_commit"], item["taken_commit"], item["delivered_commit"])
        slot = (project["project_id"], item["source_id"])
        kept = self._delivery_work.get(slot)
        if not kept or kept[0] != known:
            kept = self._delivery_work[slot] = (known, self._make_source_work(project, item))
        return kept[1]

    def _make_source_work(self, project: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        """The source's commit for the project's present code and what it brings: `{commit, files, commits, unchanged,
        rewritten}`; `rewritten`: it stands on history that the source itself has replaced since."""
        project_id, taken, delivered = project["project_id"], item["taken_commit"], item["delivered_commit"]
        source = compose.Source(item["source_id"], item["folder"])
        commit = compose.project(self._delivery_repo(project_id), project["integration_commit"], source)
        taken_in = not delivered or self._was_taken_in(project_id, item, delivered)
        base = taken if taken_in else delivered
        names = self._bare_git(project_id, "diff", "--name-only", "--no-renames", "-z", base, commit).stdout
        files = len([name for name in names.split("\0") if name])
        # Equal files end it only when no earlier delivery waits at the source: taking that work back changes it too.
        unchanged = commit in (taken, delivered) or (taken_in and not files)
        new = self._bare_git(project_id, "rev-list", "--count", commit, f"^{taken}", *([f"^{delivered}"] if delivered else []))
        ours = {row["commit"] for row in self.storage.query_all(
            'SELECT "commit" FROM project_delivery_items WHERE project_id = ? AND source_id = ?', (project_id, item["source_id"]),
        )}
        tips = self._bare_git(
            project_id, "for-each-ref", "--format=%(objectname)", f"refs/bswat/compose/{item['source_id']}/source",
        ).stdout.split()
        rewritten = any(
            tip not in ours and not self._is_ancestor(project_id, tip, taken) and self._is_ancestor(project_id, tip, commit)
            for tip in tips
        )
        return {"commit": commit, "unchanged": unchanged, "rewritten": rewritten, "files": 0 if unchanged else files,
                "commits": 0 if unchanged else int(new.stdout.strip() or 0)}

    def _was_taken_in(self, project_id: str, item: dict[str, Any], delivered: str) -> bool:
        """Whether the source has a commit we delivered: its history does, or the last sync proved it for a squash
        (`compose.join_delivered`, which then puts the delivered commit under the sync commit)."""
        if self._is_ancestor(project_id, delivered, item["taken_commit"]):
            return True
        sync = self._ref_commit(project_id, SYNC_REF)
        source = compose.Source(item["source_id"], item["folder"])
        lifted = compose.source_map(self._delivery_repo(project_id), source).to_lifted.get(delivered)
        return bool(sync and lifted and self._is_ancestor(project_id, lifted, sync))

    def _same_repository(self, items: list[dict[str, Any]], kinds: dict[str, str]) -> Any | None:
        """Two sources whose branches would go to one repository."""
        seen: dict[str, str] = {}
        for item in items:
            if item["kind"] == "folder":
                continue
            host, repository, _ = self._source_repository(item)
            if repository and (item["kind"] == "git_url" or kinds[item["source_id"]] in ("pull_request", "unknown")):
                shown = place = f"{host}/{repository}".casefold()
            elif path := self._local_repository(item):
                found = _git_at(path, "rev-parse", "--git-common-dir") if os.path.isdir(path) else None
                if found is None or found.returncode:
                    continue  # said where the place itself is looked at
                shown, place = path, os.path.normcase(os.path.realpath(os.path.join(path, found.stdout.strip())))
            else:
                shown = place = item["url"].partition("://")[2].removesuffix("/").removesuffix(".git")
            if place in seen:
                return msg("delivery.same_repository", one=seen[place], other=item["folder"], repository=shown)
            seen[place] = item["folder"]
        return None

    # ---- small helpers ---------------------------------------------------------------------------------------------

    @staticmethod
    def _local_repository(item: dict[str, Any]) -> str | None:
        """The path of a source that is a repository on this machine; an address can name one too."""
        if item["kind"] == "git_dir":
            return item["path"]
        parts = urlsplit(item["url"] or "")
        if parts.scheme == "file":
            return url2pathname(parts.path)
        return None if parts.scheme in ("http", "https") else item["url"]

    def _delivery_repo(self, project_id: str) -> Path:
        return self.config.bare_repos_dir / f"{project_id}.git"

    def _ref_commit(self, project_id: str, ref: str) -> str | None:
        found = self._bare_git(project_id, "rev-parse", "--verify", "--quiet", ref)
        return found.stdout.strip() if found.returncode == 0 else None

    def _set_delivery_ref(self, project_id: str, ref: str, commit: str | None) -> None:
        """Point one of our refs at the commit (None: remove it), whatever it was."""
        for attempt in range(3):
            old = self._ref_commit(project_id, ref)
            if old == commit:
                return
            try:
                return compose.move_ref(self._delivery_repo(project_id), ref, commit, old)
            except compose.RefMoved:
                if attempt == 2:
                    raise

    def delivery_in_flight(self, project_id: str) -> bool:
        """A step of a delivery still runs, of a cancelled one too: it finishes the place it is at."""
        return project_id in self._busy_deliveries.values()

    def _delivery_row(self, delivery_id: str) -> dict[str, Any] | None:
        row = self.storage.query_one("SELECT * FROM project_deliveries WHERE delivery_id = ?", (delivery_id,))
        if row:
            row["result"] = self.storage.loads(row.pop("result_json"), {}) or {}
        return row

    def _delivery_items(self, delivery_id: str) -> list[dict[str, Any]]:
        return self.storage.query_all(
            "SELECT i.*, s.folder FROM project_delivery_items i JOIN project_source_items s ON s.source_id = i.source_id"
            " WHERE i.delivery_id = ? ORDER BY s.position, s.source_id", (delivery_id,),
        )

    def _update_delivery_in_tx(self, conn, delivery_id: str, expected: Iterable[str], **changes: Any) -> bool:
        """Change a delivery only while it is in one of the expected states: a cancel, a deadline or a restart may have
        come first. `result` is merged into what is there."""
        row = self._delivery_row(delivery_id)
        if not row or row["status"] not in expected:
            return False
        if "result" in changes:
            changes["result_json"] = self.storage.dumps({**row["result"], **changes.pop("result")})
        changes["updated_at"] = utc_now_iso()
        if changes.get("status") in ("DELIVERED", "FAILED", "CANCELLED"):
            changes["finished_at"] = changes["updated_at"]
        conn.execute(
            f"UPDATE project_deliveries SET {', '.join(f'{name} = ?' for name in changes)} WHERE delivery_id = ?",
            (*changes.values(), delivery_id),
        )
        return True

    def _end_delivery_in_tx(
        self, conn, row: dict[str, Any], status: str, *, expected: Iterable[str], reason: Any = None, by_operator: bool = False,
    ) -> list[dict[str, Any]] | None:
        """Close a delivery, or leave it PARTIAL. None: it was no longer in an expected state."""
        if not self._update_delivery_in_tx(
            conn, row["delivery_id"], expected, status=status, deadline_ts=None, result={"reason": reason},
        ):
            return None
        conn.execute(
            "UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE diag_id = ?"
            " AND status IN ('PENDING', 'RUNNING')", (utc_now_iso(), row["diag_id"]),
        )
        sent = [item for item in self._delivery_items(row["delivery_id"]) if item["state"] in ("DONE", "PUSHED")]
        return [self._emit_event(
            conn=conn, event_type="integration.synced", project_id=row["project_id"],
            severity={"DELIVERED": "SUCCESS", "CANCELLED": "INFO"}.get(status, "WARN"),
            actor_kind="human" if by_operator else "broker", actor_id="operator" if by_operator else "scheduler",
            summary=f"Delivery {status.lower()}: {_shown(item['folder'] for item in sent) or 'nothing sent'}",
            payload={"direction": "delivery", "outcome": status.lower(), "delivery_id": row["delivery_id"],
                     "integration_commit": row["integration_commit"],
                     "sources": [{key: item[key] for key in ("source_id", "folder", "state", "commit", "pr_url")}
                                 for item in sent]},
        )]

    def _stop_delivery(self, delivery_id: str, reason: Any, errors: dict[str, Any] | None = None) -> None:
        """The present step cannot go on: PARTIAL when something was sent or may have been, else FAILED."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._delivery_row(delivery_id)
            if not row:
                return
            for source_id, error in (errors or {}).items():
                conn.execute(
                    "UPDATE project_delivery_items SET error = ?, state = CASE state WHEN 'PENDING' THEN 'FAILED' ELSE state END"
                    " WHERE delivery_id = ? AND source_id = ?", (self.storage.dumps(error), delivery_id, source_id),
                )
            sent = row["result"].get("uncertain") or any(
                item["state"] in ("PUSHED", "DONE") for item in self._delivery_items(delivery_id)
            )
            events = self._end_delivery_in_tx(
                conn, row, "PARTIAL" if sent else "FAILED", expected=("PREPARING", "CHECKING", "PUBLISHING"), reason=reason,
            )
        self._broadcast_events(events or [], row["project_id"])

    # ---- what the operator sees and does ---------------------------------------------------------------------------

    def _delivery_view(self, row: dict[str, Any]) -> dict[str, Any]:
        """The delivery for the operator, in the reader's language."""
        row = self._delivery_row(row["delivery_id"])
        status, result, items = row["status"], row["result"], self._delivery_items(row["delivery_id"])
        targets, uncertain = result.get("targets") or {}, result.get("uncertain") or []
        shown = []
        for item in items:
            target = targets.get(item["source_id"]) or {}
            url = str(item["pr_url"] or "")
            shown.append({
                "source_id": item["source_id"], "folder": item["folder"], "state": item["state"],
                "kind": "unchanged" if item["state"] == "UNCHANGED" else target.get("kind"),
                "reason": text(target.get("reason")) or None, "repository": target.get("repository"),
                "base": target.get("base"), "head_branch": item["head_branch"], "pr_number": item["pr_number"],
                "pr_url": url if url.startswith("https://") else None,
                "error": text(self.storage.loads(item["error"])) or None,
            })
        done = _shown(item["folder"] for item in items if item["state"] in ("DONE", "PUSHED"))
        left = _shown(item["folder"] for item in items if item["state"] in ("PENDING", "FAILED", "PUSHED"))
        unsure = _shown(item["folder"] for item in items if item["source_id"] in uncertain)
        reason = [result["reason"]] if result.get("reason") else []
        if status == "PARTIAL":
            message = [msg("delivery.partial", done=done, left=left) if done else msg("delivery.partial_unknown", left=unsure),
                       *reason]
        elif status == "CANCELLED":
            message = [msg("delivery.cancelled_some", done=done)] if done else [] if unsure else [msg("delivery.cancelled")]
            message += [msg("delivery.cancelled_unknown", names=unsure)] if unsure else []
        elif status == "FAILED":
            message = [*reason, msg("delivery.nothing_sent")]
        else:
            message = [msg(f"delivery.{status.lower()}")]
        return {
            "delivery_id": row["delivery_id"], "project_id": row["project_id"], "status": status, "message": text(message),
            "reason_code": "sources_moved" if status == "FAILED" and _needs_sync(result.get("reason")) else None,
            "items": shown, "warnings": [text(warning) for warning in result.get("warnings") or []],
            "integration_commit": row["integration_commit"], "created_at": row["created_at"],
            "finished_at": row["finished_at"], "can_retry": status == "PARTIAL", "can_cancel": status in OPEN_DELIVERY_STATUSES,
        }

    def get_delivery(self, project_id: str, delivery_id: str) -> dict[str, Any]:
        row = self._delivery_row(delivery_id)
        if not row or row["project_id"] != project_id:
            raise LookupError(tr("delivery.not_found"))
        return self._delivery_view(row)

    async def request_delivery(self, project_id: str, idempotency_key: Any) -> dict[str, Any]:
        """Start a delivery of the project's present code. The same key always means the same delivery, also after it
        ended; another key is refused while one is open."""
        if not isinstance(idempotency_key, str) or not _KEY.fullmatch(idempotency_key):
            raise ValueError(tr("delivery.bad_key"))
        project = self.get_project(project_id)
        if not project:
            raise LookupError(f"Project '{project_id}' not found")
        if not self.source_items(project_id):
            raise StateConflictError(tr("delivery.not_several"))
        delivery_id = "dlv-" + hashlib.sha256(f"{project_id}\0{idempotency_key}".encode()).hexdigest()[:16]
        if row := self._delivery_row(delivery_id):
            return self._delivery_view(row)
        plan = await asyncio.to_thread(self.several_delivery_plan, project_id)
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if row := self._delivery_row(delivery_id):  # the other click of a double click
                return self._delivery_view(row)
            if not plan["available"]:
                raise StateConflictError(plan["reason"])
            if self.open_delivery(project_id):
                raise StateConflictError(tr("sources.delivery_open"))
            now = self.get_project(project_id)
            if blocked := self._delivery_waits_for(now):
                raise StateConflictError(text(blocked[1]))
            if now["integration_commit"] != project["integration_commit"]:
                raise StateConflictError(tr("delivery.moved"))
            stamp, entries = utc_now_iso(), plan["details"]["items"]
            conn.execute(
                "INSERT INTO project_deliveries (delivery_id, project_id, run_id, integration_commit, status, deadline_ts,"
                " result_json, created_at, updated_at) VALUES (?, ?, ?, ?, 'PREPARING', ?, ?, ?, ?)",
                (delivery_id, project_id, self.latest_delivered_run(project_id), now["integration_commit"],
                 time.time() + PREPARE_DEADLINE_SEC,
                 # `pinned`: it has refs of its own, which go once it has ended (`_drop_delivery_refs`).
                 self.storage.dumps({"pinned": True, "targets": {
                     entry["source_id"]: {"kind": entry["kind"]} for entry in entries
                 }}), stamp, stamp),
            )
            conn.executemany(
                "INSERT INTO project_delivery_items (delivery_id, source_id, project_id, state) VALUES (?, ?, ?, ?)",
                [(delivery_id, entry["source_id"], project_id, "UNCHANGED" if entry["kind"] == "unchanged" else "PENDING")
                 for entry in entries],
            )
        return self.get_delivery(project_id, delivery_id)

    def retry_delivery(self, project_id: str, delivery_id: str) -> dict[str, Any]:
        """Deliver what is missing of a PARTIAL delivery, at the commits it recorded."""
        view = self.get_delivery(project_id, delivery_id)
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self._update_delivery_in_tx(
                conn, delivery_id, ("PARTIAL",), status="PUBLISHING", deadline_ts=time.time() + PUBLISH_DEADLINE_SEC,
                result={"reason": None},
            ):
                conn.execute(
                    "UPDATE project_delivery_items SET error = NULL, state = CASE state WHEN 'FAILED' THEN 'PENDING' ELSE state"
                    " END WHERE delivery_id = ?", (delivery_id,),
                )
            elif view["status"] != "PUBLISHING":  # a second click finds it going
                raise StateConflictError(tr("delivery.not_partial"))
        return self.get_delivery(project_id, delivery_id)

    def cancel_delivery(self, project_id: str, delivery_id: str) -> dict[str, Any]:
        """End an open delivery. What was sent stays; the answer names it."""
        view = self.get_delivery(project_id, delivery_id)
        if view["status"] == "CANCELLED":
            return view
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            events = self._end_delivery_in_tx(
                conn, self._delivery_row(delivery_id), "CANCELLED", expected=OPEN_DELIVERY_STATUSES, by_operator=True,
            )
            if events is None:
                raise StateConflictError(tr("delivery.ended"))
        self._broadcast_events(events, project_id)
        return self.get_delivery(project_id, delivery_id)

    # ---- the steps -------------------------------------------------------------------------------------------------

    async def advance_deliveries(self) -> None:
        """One pass over the deliveries that wait for this process: safe to call at any time and again after a restart.
        A pass that finds a delivery's step still running leaves it alone."""
        marks = ", ".join("?" for _ in OPEN_DELIVERY_STATUSES)
        rows = self.storage.query_all(
            "SELECT delivery_id, project_id FROM project_deliveries WHERE status IN ('PREPARING', 'PUBLISHING')"
            f" OR (status NOT IN ({marks}) AND json_extract(result_json, '$.pinned'))", OPEN_DELIVERY_STATUSES,
        )
        await asyncio.gather(*(self._advance_delivery(row["delivery_id"], row["project_id"]) for row in rows))

    async def _advance_delivery(self, delivery_id: str, project_id: str) -> None:
        if delivery_id in self._busy_deliveries:
            return
        self._busy_deliveries[delivery_id] = project_id
        try:
            for _ in range(4):  # prepare, publish, tidy up: each step leaves another state behind
                row = self._delivery_row(delivery_id)
                if not row:
                    return
                try:
                    if row["status"] == "PREPARING":
                        await self._prepare_delivery(row)
                    elif row["status"] == "PUBLISHING":
                        await self._publish_delivery(row)
                    else:
                        if row["status"] not in OPEN_DELIVERY_STATUSES and row["result"].get("pinned"):
                            await asyncio.to_thread(self._drop_delivery_refs, row)
                        return
                except _Refused as exc:
                    self._stop_delivery(delivery_id, exc.reason, exc.errors)
                except Exception as exc:
                    # Never the text: an exception of a transport or of git may quote what it was given.
                    logger.error("Delivery %s: %s while %s", delivery_id, type(exc).__name__, row["status"])
                    if row["status"] not in OPEN_DELIVERY_STATUSES:
                        return
                    self._stop_delivery(delivery_id, msg("delivery.unexpected"))
        finally:
            self._busy_deliveries.pop(delivery_id, None)

    def _drop_delivery_refs(self, row: dict[str, Any]) -> None:
        """An ended delivery needs its commits no longer: what arrived is kept by the source's `delivered` ref."""
        project_id, delivery_id = row["project_id"], row["delivery_id"]
        refs = self._bare_git(project_id, "for-each-ref", "--format=%(refname)", delivery_refs(delivery_id)).stdout.split()
        for ref in refs:
            self._set_delivery_ref(project_id, ref, None)
        self._bare_git(project_id, "update-ref", "-d", f"refs/heads/{stage_branch_for(project_id, delivery_id)}")
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._update_delivery_in_tx(conn, delivery_id, (row["status"],), result={"pinned": False})

    async def _prepare_delivery(self, row: dict[str, Any]) -> None:
        project_id, delivery_id = row["project_id"], row["delivery_id"]
        folders = {item["source_id"]: item["folder"] for item in self.source_items(project_id)}
        found = {source["source_id"]: source for source in await self.fetch_sources(project_id)}
        if failed := {
            source_id: msg("delivery.look_failed", folder=folder, reason=(found.get(source_id) or {}).get("error") or "?")
            for source_id, folder in folders.items() if source_id not in found or found[source_id]["error"]
        }:
            raise _Refused(list(failed.values()), failed)
        if moved := {source_id: folder for source_id, folder in folders.items() if found[source_id]["moved"]}:
            raise _Refused(msg("delivery.sources_moved", folders=_shown(moved.values())),
                           {source_id: msg("delivery.source_moved") for source_id in moved})
        made = await asyncio.to_thread(self._make_delivery, row)
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = self.get_project(project_id)
            if project["integration_commit"] != row["integration_commit"]:
                raise _Refused(msg("delivery.moved"))
            if not self._update_delivery_in_tx(
                conn, delivery_id, ("PREPARING",), result={"targets": made["targets"], "warnings": made["warnings"]},
            ):
                return
            for source_id, entry in made["items"].items():
                conn.execute(
                    'UPDATE project_delivery_items SET "commit" = ?, base_commit = ?, head_branch = ?, state = ?'
                    " WHERE delivery_id = ? AND source_id = ?",
                    (entry["commit"], entry["base_commit"], entry["head_branch"], entry["state"], delivery_id, source_id),
                )
            events = self._start_delivery_check_in_tx(conn, row, project)
        self._broadcast_events(events, project_id)

    def _make_delivery(self, row: dict[str, Any]) -> dict[str, Any]:
        """On a thread: every source's commit, pinned; where it goes, which stays decided; and each place tried."""
        project_id, delivery_id = row["project_id"], row["delivery_id"]
        project, sources = self.get_project(project_id), self.source_items(project_id)
        if project["integration_commit"] != row["integration_commit"]:
            raise _Refused(msg("delivery.moved"))
        if blocked := self._delivery_blocker(project, sources):
            raise _Refused(blocked[1])
        targets: dict[str, Any] = {}
        entries: dict[str, dict[str, Any]] = {}
        errors: dict[str, Any] = {}
        for item in sources:
            source_id = item["source_id"]
            try:
                work = self._make_source_work(project, item)
                self._set_delivery_ref(project_id, delivery_refs(delivery_id) + source_id, work["commit"])
            except compose.ComposeError as exc:
                logger.warning("Delivery %s: %s", delivery_id, exc.reason)
                raise _Refused(msg("delivery.unreadable")) from None
            entries[source_id] = entry = {"commit": work["commit"], "base_commit": item["taken_commit"], "head_branch": None,
                                          "state": "UNCHANGED" if work["unchanged"] else "PENDING"}
            if work["unchanged"]:
                targets[source_id] = {"kind": "unchanged"}
                continue
            try:
                targets[source_id] = target = self._delivery_target(item)
                if target["kind"] != "write_back":
                    entry["head_branch"] = RESULT_BRANCH_PREFIX + project_id
                self._preflight_source(project, item, target, entry)
            except _PlaceFailed as exc:
                errors[source_id] = exc.reason
        if errors:
            raise _places_refused({item["source_id"]: item["folder"] for item in sources}, errors)
        if all(entry["state"] == "UNCHANGED" for entry in entries.values()):
            raise _Refused(msg("delivery.nothing"))
        if same := self._same_repository(sources, {source_id: target["kind"] for source_id, target in targets.items()}):
            raise _Refused(same)
        self._bare_git(
            project_id, "update-ref", "--no-deref", f"refs/heads/{stage_branch_for(project_id, delivery_id)}",
            row["integration_commit"],
        )
        return {"targets": targets, "items": entries, "warnings": self._name_warnings(targets)}

    @staticmethod
    def _name_warnings(targets: dict[str, dict[str, Any]]) -> list[Any]:
        named = [target for target in targets.values() if target.get("named")]
        requests = [target for target in named if target["kind"] == "pull_request"]
        if len(named) < 2 or not requests:
            return []
        private = [target["repository"] for target in named if target["private"]]
        if private and any(target["private"] is False for target in requests):
            return [msg("delivery.warn_mixed", private=_shown(private))]
        return [msg("delivery.warn_names")] if any(target["private"] is None for target in named) else []

    # ---- the check -------------------------------------------------------------------------------------------------

    @staticmethod
    def _passed_checks(result: dict[str, Any], commands: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        """The checks when they prove the commit good: the harness said PASSED and every required command ended with
        exit code 0. None otherwise (invariant 2)."""
        checks = [{key: check.get(key) for key in ("name", "exit_code", "passed")} for check in result.get("checks") or []]
        passed = {check["name"] for check in checks if check["passed"] is True and check["exit_code"] == 0}
        needed = {command.get("name") for command in commands if command.get("required", True)}
        return checks if str(result.get("status", "")).upper() == "PASSED" and needed and needed <= passed else None

    def _start_delivery_check_in_tx(self, conn, row: dict[str, Any], project: dict[str, Any]) -> list[dict[str, Any]]:
        """Have a Worker check the delivery's very commit, or take the same check that passed before (a batch ends with
        it). Returns events."""
        project_id, delivery_id, config = row["project_id"], row["delivery_id"], project["config"]
        commands, prepare = delivery_commands(config), config.get("prepare_commands") or []
        for old in conn.execute(
            "SELECT payload_json, result_json FROM node_diagnostics WHERE kind = 'verify_merge' AND status = 'PASSED'"
            " AND json_extract(payload_json, '$.project_id') = ? AND json_extract(payload_json, '$.commit') = ?",
            (project_id, row["integration_commit"]),
        ).fetchall():
            payload = self.storage.loads(old["payload_json"], {})
            if payload.get("commands") == commands and (payload.get("project_prepare_commands") or []) == prepare and (
                checks := self._passed_checks(self.storage.loads(old["result_json"], {}) or {}, commands)
            ):
                self._update_delivery_in_tx(conn, delivery_id, ("PREPARING",), status="PUBLISHING",
                                            deadline_ts=time.time() + PUBLISH_DEADLINE_SEC, result={"checks": checks})
                return []
        node_id, _why = self._pick_closing_check_node_in_tx(
            conn, preferred_node_id=str(config.get("closing_check_node_id") or "").strip() or None, require_prepare=bool(prepare),
        )
        if not node_id:
            return self._end_delivery_in_tx(conn, row, "FAILED", expected=("PREPARING",), reason=msg("delivery.no_computer")) or []
        diag_id = f"diag-{uuid.uuid4().hex[:10]}"
        payload = {
            "check_id": delivery_id, "project_id": project_id, "task_id": delivery_id, "attempt_no": 1,
            "branch": stage_branch_for(project_id, delivery_id), "commit": row["integration_commit"], "commands": commands,
            **({"project_prepare_commands": prepare} if prepare else {}),
        }
        conn.execute(
            "INSERT INTO node_diagnostics (diag_id, node_id, agent_id, kind, status, payload_json, created_at)"
            " VALUES (?, ?, NULL, 'verify_merge', 'PENDING', ?, ?)",
            (diag_id, node_id, self.storage.dumps(payload), utc_now_iso()),
        )
        deadline = time.time() + MERGE_CHECK_GRACE_SEC + sum(
            int(command.get("timeout_sec") or DEFAULT_COMMAND_TIMEOUT_SEC) for command in commands
        ) + sum(int(command.get("timeout_sec") or DEFAULT_PREPARE_TIMEOUT_SEC) for command in prepare)
        self._update_delivery_in_tx(
            conn, delivery_id, ("PREPARING",), status="CHECKING", diag_id=diag_id, deadline_ts=deadline, result={"node_id": node_id},
        )
        self._pending_merge_signals.append((node_id, diag_id))
        return []

    def complete_delivery_check(self, *, diag_id: str, result: dict[str, Any]) -> None:
        """A Worker's `verify_merge` result, when a delivery waits for it: only a pass lets it go on."""
        row = self.storage.query_one(
            "SELECT d.delivery_id, n.payload_json FROM project_deliveries d JOIN node_diagnostics n ON n.diag_id = d.diag_id"
            " WHERE d.diag_id = ? AND d.status = 'CHECKING'", (diag_id,),
        )
        if not row:
            return  # another kind of check, or a delivery that was cancelled or given up
        if checks := self._passed_checks(result, self.storage.loads(row["payload_json"], {})["commands"]):
            with self.storage.transaction() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._update_delivery_in_tx(conn, row["delivery_id"], ("CHECKING",), status="PUBLISHING",
                                            deadline_ts=time.time() + PUBLISH_DEADLINE_SEC, result={"checks": checks})
            return
        if result.get("environment_error"):
            reason = msg("delivery.check_not_run", detail=str(result["environment_error"])[:DETAIL_CHARS])
        else:
            failed = [str(check.get("name")) for check in result.get("checks") or []
                      if not check.get("passed") and check.get("exit_code") is not None]
            reason = msg("delivery.check_failed", names=_shown(failed)) if failed else msg("delivery.check_empty")
        self._stop_delivery(row["delivery_id"], reason)

    def reap_deliveries(self, *, now_ts: float | None = None) -> None:
        """Bound every step (invariant 7). A step still running then finds that the delivery has gone on without it."""
        for late in self.storage.query_all(
            "SELECT delivery_id FROM project_deliveries WHERE status IN ('PREPARING', 'CHECKING', 'PUBLISHING')"
            " AND deadline_ts < ?", (now_ts if now_ts is not None else time.time(),),
        ):
            row = self._delivery_row(late["delivery_id"])
            self._stop_delivery(row["delivery_id"], msg("delivery.check_timeout", node=row["result"].get("node_id") or "?")
                                if row["status"] == "CHECKING" else msg("delivery.timeout"))

    # ---- one place: where, whether, and the writing ----------------------------------------------------------------

    def _delivery_target(self, item: dict[str, Any]) -> dict[str, Any]:
        """Where the source's work goes and why (`reason`), asking GitHub when only it can tell: a pull request for a
        local repository only if GitHub's branch has the commit the work stands on. May wait on the network."""
        view = self.source_view(item)
        plan, host = view["delivery"], ((view["pull_request"] or {}).get("target") or {}).get("host")
        kind, code = plan["kind"], plan["reason_code"]
        repository = self._source_repository(item)[1] if item["kind"] != "folder" else None

        def why() -> Any:
            return msg(f"sources.why.{code}", path=item["path"], host=host, repository=repository, branch=item["branch"])

        if not plan["available"]:
            raise _PlaceFailed(why())
        if kind == "unknown":
            kind, code = self._ask_github_for_target(item, host, repository)
        linked = kind == "pull_request" or item["kind"] == "git_url"
        return {
            "kind": kind, "reason": why(), "host": host, "base": item["branch"], "repository": repository if linked else None,
            # Whether the delivery's pull requests name and link it; a local place is named by its folder alone.
            "named": linked, "private": None,
        }

    def _ask_github_for_target(self, item: dict[str, Any], host: str, repository: str) -> tuple[str, str]:
        token, api = self._github_access(item, host)
        asked = {"token": token, "api_base": api, "http": self.delivery_http}
        owner, name = repository.split("/")
        facts = repository_facts(owner, name, **asked)
        if facts["outcome"] in ("auth_failed", "not_found"):
            return "branch", "no_access"
        if facts["outcome"] == "ok":
            facts = branch_contains(owner, name, item["branch"], item["taken_commit"], **asked)
        if facts["outcome"] != "ok":  # not known is no reason to choose another place
            raise _PlaceFailed(msg("delivery.unreachable", host=host))
        return ("pull_request", "pull_request") if facts["contains"] else ("branch", "not_there")

    def _place_credential(self, item: dict[str, Any], host: str | None) -> dict[str, Any] | None:
        """The credential for the source's host, resolved right before it is used and never kept."""
        if not host:
            return None
        ref = (item["github_pr"] or {}).get("token_ref") if self._source_repository(item)[1] else None
        credential, refused = self._pr_credential(host, item["project_id"], ref)
        if refused or not credential.get("token"):
            raise _PlaceFailed(msg("delivery.no_login", host=host))
        return credential

    def _github_access(self, item: dict[str, Any], host: str) -> tuple[str, str]:
        return self._place_credential(item, host)["token"], integrations.pull_request_api(self.config, host) or DEFAULT_API_BASE

    def _delivery_remote(self, item: dict[str, Any], target: dict[str, Any]) -> str:
        """Built from the names, never read from a local repository's origin: that address may hold a credential."""
        if item["kind"] == "git_url":
            return item["url"]
        if target["kind"] == "pull_request":
            return f"https://{target['host']}/{target['repository']}.git"
        return item["path"]

    @staticmethod
    def _require_free_branch(path: str, branch: str) -> list[str]:
        """The branches a local repository has checked out. Refuses when ours is one of them, or a symbolic ref: a push
        there would write the branch it points at."""
        listed = _git_at(path, "worktree", "list", "--porcelain")
        if listed.returncode:
            raise _PlaceFailed(msg("delivery.git_failed", detail=listed.stderr.strip()[-DETAIL_CHARS:]))
        used = {line.removeprefix("branch refs/heads/") for line in listed.stdout.splitlines() if line.startswith("branch ")}
        head = _git_at(path, "symbolic-ref", "--quiet", "HEAD")  # a bare repository's too
        used |= {head.stdout.strip().removeprefix("refs/heads/")} if head.returncode == 0 else set()
        if branch.casefold() in {name.casefold() for name in used}:
            raise _PlaceFailed(msg("delivery.checked_out", branch=branch))
        if _git_at(path, "symbolic-ref", "--quiet", f"refs/heads/{branch}").returncode == 0:
            raise _PlaceFailed(msg("delivery.linked_branch", branch=branch))
        return sorted(used)

    def _preflight_source(
        self, project: dict[str, Any], item: dict[str, Any], target: dict[str, Any], entry: dict[str, Any],
    ) -> None:
        """Everything that could stop this place, without writing: the login, the branches it must not write, the push
        itself as a dry run, the files of a plain folder. Notes whether the repository is private."""
        if target["kind"] == "write_back":
            self._require_same_folder(project["project_id"], item, entry)
            return
        if target["kind"] == "pull_request":
            token, api = self._github_access(item, target["host"])
            facts = repository_facts(*target["repository"].split("/"), token=token, api_base=api, http=self.delivery_http)
            if facts["outcome"] != "ok":
                raise _PlaceFailed(self._place_words(facts, target, entry["head_branch"]))
            target["private"] = facts["private"]
            if entry["head_branch"].casefold() == str(facts["default_branch"]).casefold():
                raise _PlaceFailed(msg("delivery.protected", branch=entry["head_branch"]))
        if entry["state"] != "PUSHED":  # a reviewer may add to a branch that has arrived
            self._push_source(project, item, target, entry, dry_run=True)

    def _push_source(
        self, project: dict[str, Any], item: dict[str, Any], target: dict[str, Any], entry: dict[str, Any], *, dry_run: bool,
    ) -> None:
        remote, head = self._delivery_remote(item, target), entry["head_branch"]
        local = self._local_repository(item) if target["kind"] == "branch" else None
        host = None if local else target["host"]
        credential = self._place_credential(item, host)
        never = [item["branch"], *(project["config"]["git"].get("protected_branches") or [])]
        if local:
            never += self._require_free_branch(local, head)
        else:
            try:
                never.append(probe_upstream(remote, branch=item["branch"], credential=credential)["default_branch"] or "")
            except UpstreamError as exc:
                raise _PlaceFailed(self._place_words({"code": exc.code, "reason": exc.detail or exc.message}, target, head)) from None
        pushed = push_commit(
            self._delivery_repo(project["project_id"]), remote=remote, commit=entry["commit"], branch=head,
            refuse_branches=never, credential=credential, host=host, dry_run=dry_run,
        )
        if pushed["outcome"] not in ("pushed", "up_to_date"):
            # A push that broke off may have arrived; one that was answered has not.
            raise _PlaceFailed(self._place_words(pushed, target, head), uncertain=not dry_run and pushed["outcome"] == "error")

    @staticmethod
    def _place_words(failure: dict[str, Any], target: dict[str, Any], head: str) -> Any:
        """A refusal of git or GitHub in the operator's words. What git said is redacted already."""
        outcome, code, detail = failure.get("outcome"), failure.get("code"), str(failure.get("reason") or "")
        place = target.get("repository") or target.get("host") or ""
        if outcome == "refused":
            return msg("delivery.protected", branch=head)
        if outcome == "push_rejected":
            if any(word in detail for word in ("non-fast-forward", "fetch first")):
                return msg("delivery.foreign_commits", branch=head, base=target["base"])
            return msg("delivery.push_refused", detail=detail[:DETAIL_CHARS])
        if outcome in ("auth_failed", "not_found") or code in ("auth_failed", "auth_required", "not_found"):
            return msg("delivery.no_access", host=target.get("host") or "", repository=place)
        if code in ("unreachable", "timeout"):
            return msg("delivery.unreachable", host=target.get("host") or place)
        if code in ("branch_not_found", "empty_repository"):
            return msg("delivery.base_gone", repository=place, branch=target["base"])
        return msg("delivery.git_failed" if code else "delivery.github_failed", detail=detail[:DETAIL_CHARS])

    def _require_same_folder(self, project_id: str, item: dict[str, Any], entry: dict[str, Any]) -> None:
        """The plain folder is still one, and writing would replace nothing but the project's own unchanged files."""
        path, bare = item["path"], self._delivery_repo(project_id)
        if not os.path.isdir(path):
            raise _PlaceFailed(msg("sources.why.missing", path=path))
        try:
            now_git = is_repository_at(path)
        except ValueError:
            now_git = True
        if now_git:
            raise _PlaceFailed(msg("sources.why.now_git", path=path))
        try:
            if changed := changed_since(bare, path, entry["base_commit"], entry["commit"]):
                raise _PlaceFailed(msg("delivery.folder_changed", paths=_shown(changed)))
            files, before = (_tree_states(bare, commit) for commit in (entry["commit"], entry["base_commit"]))
            if blocked := dir_import.in_the_way(path, list(files), set(before)):
                raise _PlaceFailed(msg("delivery.folder_blocked", paths=_shown(blocked)))
        except (OSError, dir_import.ImportRefused) as exc:
            raise _PlaceFailed(msg("delivery.look_failed", folder=item["folder"], reason=str(exc)[:DETAIL_CHARS])) from None

    def _write_place(self, row: dict[str, Any], item: dict[str, Any], entry: dict[str, Any], phase: str) -> dict[str, Any]:
        """On a thread: one step at one place. Returns its new `state` (and the pull request's number and address)."""
        project_id, source_id = row["project_id"], item["source_id"]
        project, target = self.get_project(project_id), row["result"]["targets"][source_id]
        done: dict[str, Any] = {"state": "DONE"}
        if phase == "branch":
            self._push_source(project, item, target, entry, dry_run=False)
            if target["kind"] == "pull_request":
                return {"state": "PUSHED"}
        elif phase == "pull_request":
            token, api = self._github_access(item, target["host"])
            owner, name = target["repository"].split("/")
            title, body = self._delivery_text(row, project, item)
            opened = open_pull_request(
                head=entry["head_branch"], base=target["base"], owner=owner, repo=name, token=token, title=title, body=body,
                api_base=api, http=self.delivery_http,
            )
            # Nothing to compare: the base has the commit already, so somebody merged it in the meantime.
            if opened["outcome"] not in ("opened", "updated", "nothing_to_compare"):
                raise _PlaceFailed(self._place_words(opened, target, entry["head_branch"]))
            done.update(pr_number=opened.get("number"), pr_url=opened.get("html_url"))
        else:
            self._require_same_folder(project_id, item, entry)  # again, right before writing
            try:
                self.write_back_folder(
                    project_id, item["path"], commit=entry["commit"], base_commit=entry["base_commit"],
                    ref=delivery_refs(row["delivery_id"]) + source_id,
                )
            except (OSError, ValueError, StateConflictError):
                raise _PlaceFailed(msg("delivery.write_failed"), uncertain=True) from None
        # Before the database says so: a commit that arrived must not lose its last ref.
        self._set_delivery_ref(project_id, delivered_ref(source_id), entry["commit"])
        return done

    # ---- publishing ------------------------------------------------------------------------------------------------

    async def _publish_delivery(self, row: dict[str, Any]) -> None:
        delivery_id, project_id, targets = row["delivery_id"], row["project_id"], row["result"]["targets"]
        sources = {item["source_id"]: item for item in self.source_items(project_id)}
        folders = {source_id: item["folder"] for source_id, item in sources.items()}

        def left() -> list[dict[str, Any]]:
            return [entry for entry in self._delivery_items(delivery_id) if entry["state"] not in ("DONE", "UNCHANGED")]

        def preflight() -> dict[str, Any]:
            project, errors = self.get_project(project_id), {}
            for entry in left():
                source_id = entry["source_id"]
                try:
                    self._preflight_source(project, sources[source_id], dict(targets[source_id]), entry)
                except _PlaceFailed as exc:
                    errors[source_id] = exc.reason
            return errors

        if errors := await asyncio.to_thread(preflight):
            raise _places_refused(folders, errors)
        for phase, kinds in (("branch", ("branch", "pull_request")), ("pull_request", ("pull_request",)),
                             ("write_back", ("write_back",))):
            for entry in left():
                source_id = entry["source_id"]
                if targets[source_id]["kind"] not in kinds or (phase == "branch" and entry["state"] == "PUSHED"):
                    continue
                if not self._mark_place(delivery_id, source_id):
                    return  # cancelled, or out of time
                try:
                    done = await asyncio.to_thread(self._write_place, row, sources[source_id], entry, phase)
                except _PlaceFailed as exc:
                    self._record_place(delivery_id, source_id, None, uncertain=exc.uncertain)
                    raise _places_refused(folders, {source_id: exc.reason}) from None
                self._record_place(delivery_id, source_id, done)
        events = None
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not left():  # PARTIAL: its time ran out while the last place was being written
                events = self._end_delivery_in_tx(conn, row, "DELIVERED", expected=("PUBLISHING", "PARTIAL"))
        self._broadcast_events(events or [], project_id)

    def _mark_place(self, delivery_id: str, source_id: str) -> bool:
        """This place may be written from now on. False when the delivery must not go on."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._delivery_row(delivery_id)
            uncertain = sorted({*(row["result"].get("uncertain") or []), source_id}) if row else []
            if not self._update_delivery_in_tx(conn, delivery_id, ("PUBLISHING",), deadline_ts=time.time() + PUBLISH_DEADLINE_SEC,
                                               result={"uncertain": uncertain}):
                return False
            conn.execute(
                "UPDATE project_delivery_items SET attempts = attempts + 1 WHERE delivery_id = ? AND source_id = ?",
                (delivery_id, source_id),
            )
        return True

    def _record_place(
        self, delivery_id: str, source_id: str, done: dict[str, Any] | None, *, uncertain: bool = False,
    ) -> None:
        """What happened at a place is recorded whatever became of the delivery meanwhile."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._delivery_row(delivery_id)
            if not row:
                return  # cancelled, and its project deleted
            if not uncertain:
                rest = [other for other in row["result"].get("uncertain") or [] if other != source_id]
                self._update_delivery_in_tx(conn, delivery_id, (row["status"],), result={"uncertain": rest})
            if not done:
                return
            conn.execute(
                "UPDATE project_delivery_items SET state = ?, error = NULL, pr_number = COALESCE(?, pr_number),"
                " pr_url = COALESCE(?, pr_url) WHERE delivery_id = ? AND source_id = ?",
                (done["state"], done.get("pr_number"), done.get("pr_url"), delivery_id, source_id),
            )
            if done["state"] == "DONE":
                entry = next(item for item in self._delivery_items(delivery_id) if item["source_id"] == source_id)
                try:
                    self.record_source_delivered_in_tx(conn, row["project_id"], source_id, entry["commit"])
                except LookupError:
                    pass  # the delivery was cancelled and the source removed while it was being written

    # ---- the text of a pull request --------------------------------------------------------------------------------

    def _delivery_text(self, row: dict[str, Any], project: dict[str, Any], item: dict[str, Any]) -> tuple[str, str]:
        """Title and body: the tasks that changed this source, the other places of the delivery, the checks."""
        sources = {source["source_id"]: source for source in self.source_items(row["project_id"])}
        places = [(source["path"], source["folder"]) for source in sources.values() if source["path"]]

        def clean(value: Any) -> str:
            return without_home_paths(" ".join(str(value or "").split()), places)

        others = []
        for entry in self._delivery_items(row["delivery_id"]):
            source, target = sources[entry["source_id"]], row["result"]["targets"][entry["source_id"]]
            if entry["state"] == "UNCHANGED" or entry["source_id"] == item["source_id"]:
                continue
            if target["repository"]:
                others.append((target["repository"], f"https://{target['host']}/{target['repository']}"))
            else:
                url = str(source["url"] or "")
                others.append((source["folder"], url if url.startswith("https://") else None))
        run = self.get_run(row["run_id"]) if row["run_id"] else None
        body = build_delivery_body(
            tasks=[clean(title) for title in self._delivered_task_titles(row, item)], others=others,
            checks=[{**check, "name": clean(check["name"])} for check in row["result"]["checks"] if check["exit_code"] is not None],
        )
        return clean(run["title"] if run else project["name"]) or "BrainSwat", body

    def _delivered_task_titles(self, row: dict[str, Any], item: dict[str, Any]) -> list[str]:
        """The tasks in the delivered code that changed the source's folder and that the source has not taken in yet:
        the pull request of an earlier delivery may still be open, and then it is the same one."""
        project_id = row["project_id"]
        earlier = self.storage.query_all(
            'SELECT i."commit", d.integration_commit FROM project_delivery_items i JOIN project_deliveries d'
            " ON d.delivery_id = i.delivery_id WHERE i.source_id = ? AND i.state = 'DONE' AND d.delivery_id <> ?"
            " ORDER BY d.rowid DESC", (item["source_id"], row["delivery_id"]),
        )
        since = next((old["integration_commit"] for old in earlier if self._was_taken_in(project_id, item, old["commit"])), None)
        inside = set(self._bare_git(
            project_id, "rev-list", row["integration_commit"], *([f"^{since}"] if since else []),
        ).stdout.split())
        tasks = self.storage.query_all(
            "SELECT title, merge_commit FROM tasks WHERE project_id = ? AND status = 'ACCEPTED' AND merge_commit IS NOT NULL"
            " ORDER BY rowid", (project_id,),
        )
        return [
            task["title"] for task in tasks if task["merge_commit"] in inside and self._bare_git(
                project_id, "diff", "--quiet", "--no-renames", f"{task['merge_commit']}^1", task["merge_commit"], "--",
                f"{item['folder']}/",
            ).returncode == 1
        ]

    # ---- for a sync ------------------------------------------------------------------------------------------------

    def source_merge_commit(self, project_id: str, source_id: str) -> str | None:
        """The commit that the source's last delivered pull request became when it was merged; None when it was not,
        there is none, or GitHub cannot be asked. Waits on the network: call it from a thread."""
        found = self.storage.query_one(
            "SELECT i.pr_number, d.delivery_id FROM project_delivery_items i JOIN project_deliveries d"
            " ON d.delivery_id = i.delivery_id WHERE i.project_id = ? AND i.source_id = ? AND i.state = 'DONE'"
            " ORDER BY d.rowid DESC LIMIT 1", (project_id, source_id),
        )
        if not found or not found["pr_number"]:
            return None
        try:
            target = self._delivery_row(found["delivery_id"])["result"]["targets"][source_id]
            token, api = self._github_access(self.source_item(project_id, source_id), target["host"])
            return merge_commit_of(
                *target["repository"].split("/"), found["pr_number"], token=token, api_base=api, http=self.delivery_http,
            )
        except Exception as exc:  # an answer that is missing costs a sync one proof, never the sync
            logger.info("Merge commit of %s/%s is not known: %s", project_id, source_id, type(exc).__name__)
            return None
