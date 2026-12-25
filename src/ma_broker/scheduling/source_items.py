"""The places the code of a several-source project comes from: one `project_source_items` row each, and its own
top-level folder in the project's repository.

A project has such rows from its import on (`import_project_code(source_items=...)`) or never; `project_source` then
says `several`. What sync and delivery change goes through the `_in_tx` methods here, inside their own transaction.
A pull-request token is kept by reference only.

Sync (`sync_sources`, for the Sync action and timer rules) fetches every source, makes one commit of all of them
(`ma_git.compose`) and hands it to `bring_baseline_in`: one merge, one check, at most one conflict task. Refs in the
project's repository, none of which a Worker may write:

- `refs/bswat/sources/<source_id>/tip`: the newest commit fetched from the source;
- `refs/bswat/sources/sync`: the last sync commit that the integration branch contains, the one the next is made
  from. The record is `project_sources."commit"`, written with each source's `taken_commit` in the transaction that
  moves the integration branch; the ref follows it. After a crash in between, the next look at it
  (`last_source_sync`) moves the ref. A project that never synced has only the ref, from its import;
- `refs/bswat/sources/pending/*`: a sync commit being brought in, kept from Git's garbage collection.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import threading
import unicodedata
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from ma_core import integrations
from ma_core.config import utc_now_iso
from ma_core.messages import tr
from ma_core.schemas import validate_payload
from ma_git import compose
from ma_git.github_pr import parse_github_remote, repository_of_address
from ma_git.upstream import RESULT_BRANCH_PREFIX, UpstreamError, normalize_upstream_url, valid_branch_name

from ma_broker.scheduling.common import StateConflictError
from ma_broker.scheduling.projects import is_repository_at
from ma_broker.scheduling.source_places import PlaceError, Run, compose_refusal, fetch_commits, open_repository, take_folder


logger = logging.getLogger(__name__)
MAIN_SOURCE = "main"  # what the routes call the source of a one-source project; never a row's ID
MAX_FOLDER_NAME = 24
OPEN_DELIVERY_STATUSES = ("PREPARING", "CHECKING", "PUBLISHING", "PARTIAL")
GITHUB_HOST = "github.com"
SYNC_REF = f"{compose.REF_ROOT}sources/sync"
PENDING_REFS = f"{compose.REF_ROOT}sources/pending"
SYNC_FETCH_TIMEOUT_SEC = 600  # per source, while the operator waits for the answer
MADE_BY = ("BrainSwat", "brain@multi-agent.local")  # the address of the merges on the integration branch
LATEST_STAMP = 4102444800  # 2100: a source's commit may carry any date
_COMMIT = re.compile(r"[0-9a-f]{40}")
_SOURCE_ID = re.compile(r"src-[0-9a-f]{10}")
_FORBIDDEN = set('<>:"/\\|?*[]')  # Windows' own, and what a scope pattern (`<folder>/**`) would read as a wildcard
_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
             *(f"{port}{digit}" for port in ("COM", "LPT") for digit in "0123456789¹²³")}


# ------------------------------------------------------------------ folder names


def folder_key(name: str) -> str:
    """The name as a file system that ignores case, and how accents are written, compares it."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def _bad_character(character: str) -> bool:
    return character in _FORBIDDEN or not character.isprintable()


def _reserved(name: str) -> bool:
    lowered = name.casefold()
    return (name.split(".")[0].rstrip(" ").upper() in _RESERVED or lowered.startswith(".git")
            or re.fullmatch(r"git~\d+", lowered) is not None)


def check_folder_name(name: Any, taken: Iterable[str] = ()) -> str:
    """The name of a source's folder as it is stored, or ValueError in words. The same rules on every system, because
    a Worker on Windows checks the project out too. `taken`: the names of the project's other sources."""
    name = unicodedata.normalize("NFC", name) if isinstance(name, str) else ""
    if not name.strip():
        raise ValueError(tr("sources.name_empty"))
    if len(name) > MAX_FOLDER_NAME:
        raise ValueError(tr("sources.name_long", max=MAX_FOLDER_NAME))
    if bad := next((ch for ch in name if _bad_character(ch)), None):
        raise ValueError(tr("sources.name_characters", character=bad if bad.isprintable() else f"U+{ord(bad):04X}"))
    if name[0] in " -" or name[-1] in " .":
        raise ValueError(tr("sources.name_edge"))
    if _reserved(name):
        raise ValueError(tr("sources.name_reserved", name=name))
    if folder_key(name) in {folder_key(other) for other in taken}:
        raise ValueError(tr("sources.name_taken", name=name))
    return name


def propose_folder_name(place: str, taken: Iterable[str] = ()) -> str:
    """A name `check_folder_name` accepts, from the last part of a path (of any system) or a Git address."""
    name = ""
    for part in reversed(re.split(r"[/\\:]", unicodedata.normalize("NFC", str(place)))):
        part = part[:-4] if part.casefold().endswith(".git") else part
        part = re.sub("-{2,}", "-", "".join("-" if _bad_character(ch) else ch for ch in part))
        if name := part.lstrip(" -").rstrip(" .-"):
            break
    name = name or "source"
    if name.casefold().startswith(".git"):
        name = name[1:]
    if _reserved(name):
        name = f"src-{name}"
    used = {folder_key(other) for other in taken}
    number, suffix = 1, ""
    while folder_key(proposed := name[:MAX_FOLDER_NAME - len(suffix)].rstrip(" .-") + suffix) in used:
        number += 1
        suffix = f"-{number}"
    return proposed


def new_source_id() -> str:
    """An ID to fetch a source under before its project has code; it goes into the item as `source_id`."""
    return f"src-{uuid.uuid4().hex[:10]}"


# ------------------------------------------------------------------ made commits


def tip_ref(source_id: str) -> str:
    return f"{compose.REF_ROOT}sources/{source_id}/tip"


def made_by(when: int) -> compose.Stamp:
    """For a commit BrainSwat makes of several sources. `when` comes from what is recorded, never from the clock, so
    that a repeated step makes the same commit."""
    return compose.Stamp(*MADE_BY, min(max(int(when), 0), LATEST_STAMP))


def again(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """A `ma_git.compose` call, repeated when somebody else moved a ref in between: nothing was changed then."""
    for _ in range(4):
        try:
            return call(*args, **kwargs)
        except compose.RefMoved:
            continue
    return call(*args, **kwargs)


# ------------------------------------------------------------------ the mixin


class SourceItemsMixin:
    def source_items(self, project_id: str, *, include_removed: bool = False) -> list[dict[str, Any]]:
        """The project's sources in their order; [] for a one-source project. `github_pr` holds a token reference:
        what leaves the Broker goes through `source_view`."""
        rows = self.storage.query_all(
            "SELECT * FROM project_source_items WHERE project_id = ?"
            + ("" if include_removed else " AND removed_at IS NULL") + " ORDER BY position, source_id", (project_id,),
        )
        for row in rows:
            row["github_pr"] = self.storage.loads(row.pop("github_pr_json"))
            del row["folder_key"]
        return rows

    def source_item(self, project_id: str, source_id: str) -> dict[str, Any]:
        item = next((i for i in self.source_items(project_id) if i["source_id"] == source_id), None)
        if item is None:
            raise LookupError(tr("sources.not_found"))
        return item

    def open_delivery(self, project_id: str) -> dict[str, Any] | None:
        """The project's delivery that is still going, or that delivered only a part."""
        return self.storage.query_one(
            "SELECT * FROM project_deliveries WHERE project_id = ? AND status IN "
            f"({', '.join('?' for _ in OPEN_DELIVERY_STATUSES)})", (project_id, *OPEN_DELIVERY_STATUSES),
        )

    # ------------------------------------------------------------------ recording

    @staticmethod
    def _refuse_one_source_settings(config: dict[str, Any]) -> None:
        """An upstream, or pull-request settings, on the project would send the composed commits to one repository."""
        if config.get("upstream") or config.get("github_pr"):
            raise StateConflictError(tr("sources.one_only"))

    @staticmethod
    def check_source_items(items: list[dict[str, Any]], present: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
        """The items as they are recorded, or ValueError in words. Each: `folder`, `kind` (`git_dir`, `git_url`,
        `folder`), `path` or `url`, `branch` (Git only), `taken_commit`, and if wanted `target` (Git only) and the
        `source_id` it was fetched under (`new_source_id`). `present`: the sources the project already has."""
        present = list(present)
        ids = {item["source_id"] for item in present}
        names = [item["folder"] for item in present]
        places = {item["url"] or os.path.normcase(item["path"]) for item in present}
        checked = []
        for item in items:
            kind = item.get("kind")
            if kind not in ("git_dir", "git_url", "folder"):
                raise ValueError(f"Unknown kind of source: {kind!r}")
            path = url = None
            if kind == "git_url":
                try:
                    url, _host = normalize_upstream_url(item.get("url") or "")
                except UpstreamError:  # may hold a credential: not repeated
                    raise ValueError(tr("sources.bad_place")) from None
            else:
                path = str(item.get("path") or "")
                if not os.path.isabs(path):
                    raise ValueError(tr("sources.bad_place"))
                path = str(Path(path).resolve())
            # A delivery pushes the same branch name everywhere, so one repository cannot be there twice.
            place = url or os.path.normcase(path)
            if place in places:
                raise ValueError(tr("sources.same_place", place=url or path))
            places.add(place)
            branch = None if kind == "folder" else str(item.get("branch") or "")
            if branch is not None and not valid_branch_name(branch):
                raise ValueError(tr("sources.bad_branch", branch=branch))
            commit = str(item.get("taken_commit") or "")
            if not _COMMIT.fullmatch(commit):
                raise ValueError("Each source needs the full commit taken from it")
            target = item.get("target") or "auto"
            if target not in (("auto",) if kind == "folder" else ("auto", "pull_request", "branch")):
                raise ValueError(f"A source of kind '{kind}' cannot have the target {target!r}")
            source_id = item.get("source_id") or new_source_id()
            if not _SOURCE_ID.fullmatch(source_id) or source_id in ids:
                raise ValueError(f"Not a usable source ID: {source_id!r}")
            ids.add(source_id)
            folder = check_folder_name(item.get("folder"), names)
            names.append(folder)
            checked.append({"source_id": source_id, "folder": folder, "kind": kind, "path": path, "url": url,
                            "branch": branch, "taken_commit": commit, "target": target})
        return checked

    def _record_source_items_in_tx(self, conn, project_id: str, items: list[dict[str, Any]]) -> None:
        """The sources of a project that gets its first code in this transaction (`import_project_code`)."""
        if len(items) < 2:
            raise ValueError(tr("sources.at_least_two"))
        self._refuse_one_source_settings(self.get_project(project_id)["config"])
        now = utc_now_iso()
        for position, item in enumerate(self.check_source_items(items)):
            row = {**item, "project_id": project_id, "position": position, "folder_key": folder_key(item["folder"]),
                   "recorded_at": now}
            conn.execute(
                f"INSERT INTO project_source_items ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                tuple(row.values()),
            )

    def record_source_taken_in_tx(self, conn, project_id: str, source_id: str, commit: str) -> None:
        """The integration branch now contains this commit of the source."""
        self._update_source_in_tx(conn, project_id, source_id, taken_commit=commit)

    def record_source_delivered_in_tx(self, conn, project_id: str, source_id: str, commit: str) -> None:
        """The source has this commit (its pull request, its branch or its files). A plain folder holds it from now
        on, so the next snapshot builds on it, as `project_sources.commit` does for a one-folder project."""
        folder = self.source_item(project_id, source_id)["kind"] == "folder"
        self._update_source_in_tx(
            conn, project_id, source_id, delivered_commit=commit, **({"taken_commit": commit} if folder else {}),
        )

    def _update_source_in_tx(self, conn, project_id: str, source_id: str, **values: str) -> None:
        if not all(_COMMIT.fullmatch(commit) for commit in values.values()):
            raise ValueError("A full commit ID is needed")
        changed = conn.execute(
            f"UPDATE project_source_items SET {', '.join(f'{column} = ?' for column in values)}"
            " WHERE project_id = ? AND source_id = ? AND removed_at IS NULL",
            (*values.values(), project_id, source_id),
        )
        if not changed.rowcount:
            raise LookupError(tr("sources.not_found"))

    def remove_source_item_in_tx(self, conn, project_id: str, source_id: str) -> None:
        """Mark a source removed, in the transaction that takes its folder out of the integration branch; its folder
        name is free again. Whether work in the folder is undelivered or under way is for the caller to check."""
        self.source_item(project_id, source_id)
        if self.open_delivery(project_id):
            raise StateConflictError(tr("sources.delivery_open"))
        if len(self.source_items(project_id)) == 1:
            raise StateConflictError(tr("sources.last_one"))
        conn.execute("UPDATE project_source_items SET removed_at = ? WHERE source_id = ?", (utc_now_iso(), source_id))

    # ------------------------------------------------------------------ fetching

    async def fetch_sources(self, project_id: str) -> list[dict[str, Any]]:
        """Fetch every source now, off the event loop: `source_id`, `folder`, `tip` (its newest commit), `taken_commit`,
        `moved` (it has something the project has not taken), `error` (why it could not be read, in the requester's
        language), `new_commits` and `note`. Records nothing but the `tip` refs, and in memory what each Git address had."""
        return await asyncio.to_thread(self._fetch_sources, project_id)

    def _fetch_sources(self, project_id: str) -> list[dict[str, Any]]:
        lock = self.__dict__.setdefault("_source_fetches", {}).setdefault(project_id, threading.Lock())
        with lock:
            fetched = [self._fetch_source(project_id, item) for item in self.source_items(project_id)]
        self._last_looks().update({found["source_id"]: found for found in fetched if not found["error"]})
        return fetched

    def _last_looks(self) -> dict[str, dict[str, Any]]:
        """What each source had when it was last fetched. A restart forgets it; the next sync or delivery looks again."""
        return self.__dict__.setdefault("_source_looks", {})

    def _fetch_source(self, project_id: str, item: dict[str, Any]) -> dict[str, Any]:
        bare = self.config.bare_repos_dir / f"{project_id}.git"
        taken = item["taken_commit"]
        found = {"source_id": item["source_id"], "folder": item["folder"], "tip": None, "taken_commit": taken,
                 "moved": False, "error": None, "new_commits": 0, "note": ""}
        try:
            if item["kind"] == "folder":
                tip = take_folder(self, item["path"], bare, tip_ref(item["source_id"]), parent=taken,
                                  parent_ref=self._ref_holding(project_id, taken), timeout=SYNC_FETCH_TIMEOUT_SEC)
                return {**found, "tip": tip, "moved": tip != taken, "new_commits": int(tip != taken)}
            tip = fetch_commits(self, item, bare, tip_ref(item["source_id"]), timeout=SYNC_FETCH_TIMEOUT_SEC)
            return {**found, "tip": tip, **self._compare_with_taken(
                item, tip, lambda *args: self._bare_git(project_id, *args),
            )}
        except PlaceError as exc:
            return {**found, "error": exc.words()}

    @staticmethod
    def _compare_with_taken(item: dict[str, Any], tip: str, run: Run) -> dict[str, Any]:
        """What the source's `tip` has that the project lacks. A Git address whose history was rewritten is refused, as
        for a one-source project: its pull request would put the dropped commits back. A local repository's rewritten
        branch (an amended commit) is taken as it is now, also as today; one that went back has nothing new."""
        taken = item["taken_commit"]
        if tip == taken:
            return {"moved": False}
        if run("merge-base", "--is-ancestor", taken, tip).returncode == 0:
            count = run("rev-list", "--count", f"{taken}..{tip}").stdout.strip()
            return {"moved": True, "new_commits": int(count or 0)}
        if item["kind"] == "git_url":
            raise PlaceError("places.rewritten", branch=item["branch"])
        if run("merge-base", "--is-ancestor", tip, taken).returncode == 0:
            return {"moved": False, "note": tr("places.went_back", branch=item["branch"])}
        return {"moved": True, "new_commits": None, "note": tr("places.amended", branch=item["branch"])}

    def _ref_holding(self, project_id: str, commit: str) -> str:
        """A ref from which another repository can fetch the commit."""
        listed = self._bare_git(project_id, "for-each-ref", f"--contains={commit}", "--count=1", "--format=%(refname)",
                                compose.REF_ROOT.rstrip("/"))
        return listed.stdout.strip() if listed.returncode == 0 else ""

    # ------------------------------------------------------------------ syncing

    def last_source_sync(self, project_id: str) -> str | None:
        """The newest sync commit the integration branch contains; its ref is moved to it when it lags behind."""
        row = self.storage.query_one('SELECT "commit" FROM project_sources WHERE project_id = ?', (project_id,))
        recorded = row["commit"] if row else None
        ref = self._bare_git(project_id, "rev-parse", "--verify", "--quiet", f"{SYNC_REF}^{{commit}}").stdout.strip() or None
        if recorded and recorded != ref:
            try:
                compose.move_ref(self.config.bare_repos_dir / f"{project_id}.git", SYNC_REF, recorded, ref)
            except compose.ComposeError as exc:  # the record counts; the next look tries again
                logger.warning("Could not move %s of %s: %s", SYNC_REF, project_id, exc)
        return recorded or ref

    def _record_sync_in_tx(self, conn, project_id: str, folder: dict[str, Any], commit: str) -> None:
        """The integration branch contains the sync commit now, and with it each source's commit named in `folder`. A
        sync that is older than the last one recorded (its conflict was resolved later) says nothing new."""
        last = conn.execute("SELECT recorded_at FROM project_sources WHERE project_id = ?", (project_id,)).fetchone()
        if last and folder["made_at"] < last["recorded_at"]:
            return
        conn.execute('UPDATE project_sources SET "commit" = ?, recorded_at = ? WHERE project_id = ?',
                     (commit, folder["made_at"], project_id))
        present = {item["source_id"] for item in self.source_items(project_id)}
        for source in folder["sources"]:
            if source["source_id"] in present:
                self.record_source_taken_in_tx(conn, project_id, source["source_id"], source["commit"])

    async def sync_sources(self, project_id: str, *, actor_id: str = "operator") -> dict[str, Any]:
        """Bring what is new in every source into the integration branch, all or nothing: one source that cannot be
        read stops it. Answers as `bring_baseline_in` does, or `failed` with a `message`, always with `sources`."""
        syncing: set[str] = self.__dict__.setdefault("_syncing_sources", set())
        if project_id in syncing:
            raise StateConflictError(tr("sync.busy", project_id=project_id))
        # It publishes the commits it recorded, now or on "deliver the rest": what a sync takes in between, such as a plain
        # folder's newer files, must not meet them. It can always be finished or cancelled.
        if self.open_delivery(project_id):
            raise StateConflictError(tr("sources.delivery_open"))
        syncing.add(project_id)
        try:
            self.settle_baseline_syncs(project_id)
            if (self.latest_open_sync(project_id) or {}).get("status") == "VERIFYING":
                raise StateConflictError(tr("sync.verifying"))
            return await self._sync_sources(project_id, actor_id)
        finally:
            syncing.discard(project_id)

    async def _sync_sources(self, project_id: str, actor_id: str) -> dict[str, Any]:
        looked_at = utc_now_iso()
        fetched = await self.fetch_sources(project_id)
        answer: dict[str, Any] = {"kind": "several", "sources": [self._sync_entry(found) for found in fetched]}

        def integration_commit() -> str:
            project = self.get_project(project_id)
            if not project:
                raise LookupError(f"Project '{project_id}' not found")
            return project["integration_commit"]

        if failed := [found for found in fetched if found["error"]]:
            reasons = " ".join(tr("places.of_folder", folder=found["folder"], reason=found["error"]) for found in failed)
            return {**answer, "outcome": "failed", "message": tr("places.not_synced", reasons=reasons),
                    "integration_commit": integration_commit()}
        moved = [found for found in fetched if found["moved"]]
        if not moved:
            self.drop_past_source_conflicts(project_id, nothing_new=looked_at)
            return {**answer, "outcome": "up_to_date", "integration_commit": integration_commit()}
        for _ in range(3):
            integration = integration_commit()
            try:
                joined, commit = await asyncio.to_thread(self._make_sync_commit, project_id, integration, fetched)
            except compose.ComposeError as exc:
                logger.warning("Sync of %s failed: %s", project_id, exc)
                return {**answer, "outcome": "failed", "integration_commit": integration,
                        "message": tr("places.not_synced", reasons=compose_refusal(exc).words())}
            if integration_commit() != integration:
                continue  # work was merged meanwhile: what an upstream took of ours is said about that commit now
            try:
                if joined != integration:
                    self.fast_forward_integration(project_id, joined, actor_id)
                last = self.storage.query_one("SELECT recorded_at FROM project_sources WHERE project_id = ?", (project_id,))
                return {**answer, **self.bring_baseline_in(
                    project_id, commit, kind="several", actor_id=actor_id,
                    label="the newest code of " + ", ".join(found["folder"] for found in moved),
                    folder={"kind": "several", "made_at": max(utc_now_iso(), last["recorded_at"] if last else ""),
                            "sources": [{"source_id": found["source_id"], "commit": found["tip"]} for found in moved]},
                )}
            finally:
                try:
                    self._keep_pending(project_id, sync=None, integration=None)
                except compose.ComposeError as exc:  # the next sync replaces them
                    logger.warning("Could not remove %s of %s: %s", PENDING_REFS, project_id, exc)
        raise StateConflictError(tr("places.kept_moving"))

    def _make_sync_commit(self, project_id: str, integration: str, fetched: list[dict[str, Any]]) -> tuple[str, str]:
        """(integration commit, sync commit) of the fetched sources. The integration commit is another one, with the
        same files, when a source holds work we delivered: Git then knows that both sides have it, and does not report
        our own work as a conflict. May ask a host about a pull request; call it off the event loop."""
        bare = self.config.bare_repos_dir / f"{project_id}.git"
        previous = self.last_source_sync(project_id)
        if not previous:
            raise compose.ComposeError("sync_missing", f"{SYNC_REF} is not there")
        commits = {found["source_id"]: found["tip"] if found["moved"] else found["taken_commit"] for found in fetched}
        times = self._bare_git(project_id, "show", "-s", "--format=%ct", previous, *commits.values()).stdout.split()
        stamp = made_by(max((int(time) for time in times), default=0))
        items = {item["source_id"]: item for item in self.source_items(project_id)}
        heads, contained = {}, []
        for found in fetched:
            source, commit = compose.Source(found["source_id"], found["folder"]), commits[found["source_id"]]
            if (item := items.get(found["source_id"])) and item["delivered_commit"]:
                joined = self._join_delivered(project_id, item, source, integration, commit, stamp, moved=found["moved"])
                integration = joined.integration
                contained += [joined.contained] if joined.contained else []
            heads[source.folder] = again(compose.lift, bare, source, commit)
        names = ", ".join(found["folder"] for found in fetched if found["moved"])
        commit = compose.compose(bare, heads, stamp, f"Sync {names}", previous=previous, contained=contained)
        self._keep_pending(project_id, sync=commit, integration=integration)
        return integration, commit

    def _keep_pending(self, project_id: str, **commits: str | None) -> None:
        for name, commit in commits.items():
            ref = f"{PENDING_REFS}/{name}"
            held = self._bare_git(project_id, "rev-parse", "--verify", "--quiet", ref).stdout.strip() or None
            compose.move_ref(self.config.bare_repos_dir / f"{project_id}.git", ref, commit, held)

    def _join_delivered(
        self, project_id: str, item: dict[str, Any], source: compose.Source, integration: str, upstream: str,
        stamp: compose.Stamp, *, moved: bool,
    ) -> compose.Joined:
        """`compose.join_delivered`; what cannot be proven is `unknown`, and may end as an ordinary conflict. The host is
        asked for the merge commit only when the source moved and Git alone cannot tell."""
        def join(merge_commit: str | None = None) -> compose.Joined:
            return again(
                compose.join_delivered, self.config.bare_repos_dir / f"{project_id}.git", source, integration,
                item["delivered_commit"], upstream, stamp, f"{source.folder} has the delivered work", merge_commit=merge_commit,
            )

        try:
            joined = join()
            if joined.how == "unknown" and moved and item["kind"] != "folder":
                if merge_commit := self.source_merge_commit(project_id, item["source_id"]):
                    joined = join(merge_commit)
            return joined
        except compose.ComposeError as exc:
            # The agents deleted the folder, or the host names a commit of another branch.
            if exc.reason not in ("folder_missing", "not_from_source", "not_a_commit", "not_delivered"):
                raise
            logger.info("Nothing known about the delivery of %s in %s: %s", source.folder, project_id, exc)
            return compose.Joined("unknown", integration, None)

    @staticmethod
    def _sync_entry(found: dict[str, Any]) -> dict[str, Any]:
        state = "FAILED" if found["error"] else "CHANGED" if found["moved"] else "UNCHANGED"
        return {"source_id": found["source_id"], "folder": found["folder"], "state": state,
                "changed": None if found["error"] else found["moved"],
                "new_commits": None if found["error"] else found["new_commits"], "message": found["error"] or found["note"]}

    def source_sync_states(self, project_id: str) -> list[dict[str, Any]]:
        """What a sync would find at each source, as far as this computer can tell: `state` is `CHANGED`, `UNCHANGED`,
        `FAILED` (it cannot be read; `message` says why) or `UNKNOWN` (a Git address: its host is asked by a sync or a
        delivery only; what the last one saw there and nobody has brought in yet is `CHANGED`).
        Changes nothing in the project. Blocks on Git: call it off the event loop."""
        return [self._sync_state(project_id, item) for item in self.source_items(project_id)]

    def _sync_state(self, project_id: str, item: dict[str, Any]) -> dict[str, Any]:
        taken = item["taken_commit"]
        found = {"source_id": item["source_id"], "folder": item["folder"], "moved": False, "error": None,
                 "new_commits": 0, "note": ""}
        if item["kind"] == "git_url":
            last = self._last_looks().get(item["source_id"])
            if last and last["moved"] and last["taken_commit"] == taken:
                return self._sync_entry(last)  # new code was seen there and has not been brought in
            return {**self._sync_entry(found), "state": "UNKNOWN", "changed": None, "new_commits": None,
                    "message": tr("places.ask_host")}
        try:
            if item["kind"] == "folder":
                same = take_folder(self, item["path"], self.config.bare_repos_dir / f"{project_id}.git", None,
                                   parent=taken, parent_ref=self._ref_holding(project_id, taken))
                found.update(moved=not same, new_commits=int(not same))
            else:
                run = open_repository(item["path"])
                if run is None:
                    raise PlaceError("places.not_git", path=item["path"])
                tip = run("rev-parse", "--verify", "--quiet", f"refs/heads/{item['branch']}^{{commit}}").stdout.strip()
                if not tip:
                    raise PlaceError("places.no_branch", branch=item["branch"])
                found.update(self._compare_with_taken(item, tip, run))
        except PlaceError as exc:
            found["error"] = exc.words()
        except subprocess.TimeoutExpired:
            found["error"] = tr("import.folder_slow")
        return self._sync_entry(found)

    # ------------------------------------------------------------------ pull-request settings

    def set_source_github_pr(self, project_id: str, source_id: str, settings: dict[str, Any]) -> None:
        """One source's pull-request settings, by the rules of the project's own (`set_github_pr`, which
        `main` of a one-source project is); {} clears them. `source_github_pr` reads them back."""
        project = self.get_project(project_id)
        if not project:
            raise LookupError(f"Project '{project_id}' not found")
        if source_id == MAIN_SOURCE and not self.source_items(project_id):
            self.set_github_pr(project_id, settings)
            return
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            item = self.source_item(project_id, source_id)
            if item["kind"] == "folder":
                raise StateConflictError(tr("sources.folder_no_pr"))
            if settings and "token_ref" not in settings and (ref := (item["github_pr"] or {}).get("token_ref")):
                settings = {**settings, "token_ref": ref}  # the form never receives the reference
            validate_payload("project.schema.json", {**project["config"], **({"github_pr": settings} if settings else {})})
            conn.execute(
                "UPDATE project_source_items SET github_pr_json = ? WHERE source_id = ?",
                (self.storage.dumps(settings) if settings else None, source_id),
            )

    def source_github_pr(self, project_id: str, source_id: str) -> dict[str, Any]:
        """What `get_github_pr` says, for one source, and its `source_id`. Runs git in a local repository: call it off
        the event loop."""
        if source_id == MAIN_SOURCE and not self.source_items(project_id):
            return {**self.get_github_pr(project_id), "source_id": source_id}
        view = self.source_view(self.source_item(project_id, source_id))
        return {"project_id": project_id, "source_id": source_id, **view["pull_request"]}

    # ------------------------------------------------------------------ what a source is, and what delivery does there

    def source_view(self, item: dict[str, Any]) -> dict[str, Any]:
        """One source for the operator: where it is, what was last taken and delivered, and what a delivery does there
        (`delivery`: `kind` is `pull_request`, `branch`, `write_back`, or `unknown` when only the delivery itself
        can tell; `available` False when it could not go through now; `reason` says why). `pull_request` is what
        `get_github_pr` says for a one-source project; None for a plain folder. Runs git in a local repository, never
        the network: call it off the event loop."""
        view = {key: item[key] for key in (
            "source_id", "folder", "kind", "path", "url", "branch", "taken_commit", "delivered_commit",
        )}
        if item["kind"] == "folder":
            return {**view, "delivery": self._folder_delivery(item["path"]), "pull_request": None}
        settings = item["github_pr"] or {}
        host, repository, from_address = self._source_repository(item)
        if repository and settings.get("token_ref"):
            credential = {"host": host, "set": True, "source": "github_pr"}
        else:
            credential = self.upstream_credential_status(host)
        enabled = bool(settings.get("enabled", True)) and item["target"] != "branch"
        pull_request = {
            "github_pr": {
                "enabled": enabled, "auto": settings.get("auto", False), "repository": settings.get("repository", ""),
                "token_ref_configured": bool(settings.get("token_ref")),
            },
            "target": {"available": repository is not None, "reason": None if repository else "not_github",
                       "from_upstream": from_address, "host": host, "repository": repository or "",
                       "base": item["branch"]},
            "credential": credential,
        }
        return {**view, "pull_request": pull_request, "delivery": self._git_delivery(
            item, host, repository, enabled=enabled, connected=bool((credential or {}).get("set")),
        )}

    def _source_repository(self, item: dict[str, Any]) -> tuple[str | None, str | None, bool]:
        """(host, `owner/name` when pull requests can be opened there, whether the source is that address). Of a local
        repository's origin only these leave this method: the address may hold a credential."""
        settings = item["github_pr"] or {}
        if item["kind"] == "git_url":
            address = item["url"]
        else:
            if settings.get("repository"):
                return GITHUB_HOST, settings["repository"], False
            try:
                found = subprocess.run(
                    ["git", "-C", item["path"], "config", "--local", "--get", "remote.origin.url"], capture_output=True,
                    text=True, encoding="utf-8", errors="replace", check=False, stdin=subprocess.DEVNULL, timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                return None, None, False
            address = re.sub(r"(?<=://)[^/@\s]+@", "", found.stdout.strip()) if found.returncode == 0 else ""
            address = re.sub(r"^ssh://(?=github\.com/)", "https://", address)
            try:
                owner, name = parse_github_remote(address)
                return GITHUB_HOST, f"{owner}/{name}", False
            except ValueError:
                pass
        from_address = item["kind"] == "git_url"
        try:
            url, host = normalize_upstream_url(address)
            if host == GITHUB_HOST or integrations.pull_request_api(self.config, host):
                return host, "/".join(repository_of_address(url)), from_address
        except (UpstreamError, ValueError):
            return None, None, from_address
        return host, None, from_address

    def _git_delivery(
        self, item: dict[str, Any], host: str | None, repository: str | None, *, enabled: bool, connected: bool,
    ) -> dict[str, Any]:
        """The operator's rule: a pull request on GitHub, a new branch elsewhere. A local repository whose origin is on
        GitHub gets one only when GitHub is connected and already has the local branch's commits."""
        local = item["kind"] == "git_dir"
        head = f"{RESULT_BRANCH_PREFIX}{item['project_id']}"

        def says(kind: str, code: str, *, available: bool = True, **params: Any) -> dict[str, Any]:
            return {"kind": kind, "available": available, "reason_code": code, "reason": tr(f"sources.why.{code}", **params),
                    "repository": repository if kind != "branch" else None, "branch": head, "base": item["branch"]}

        if local and not os.path.isdir(item["path"]):
            return says("unknown", "missing", available=False, path=item["path"])
        # A push to another host needs its token too; a branch in a local repository needs none.
        reachable = local or not host or connected
        if not enabled or not repository:
            if not reachable:
                return says("branch", "no_credential", available=False, host=host)
            return says("branch", "not_github" if enabled else "pr_off")
        if local and item["target"] == "auto":
            if not connected:
                return says("branch", "not_connected")
            return says("unknown", "at_delivery", repository=repository)
        if not connected:
            return says("pull_request", "no_credential", available=False, host=host)
        return says("pull_request", "pull_request", repository=repository)

    @staticmethod
    def _folder_delivery(path: str) -> dict[str, Any]:
        code = "write_back"
        try:
            if not os.path.isdir(path):
                code = "missing"
            elif is_repository_at(path):
                code = "now_git"
        except (OSError, ValueError, subprocess.SubprocessError):
            code = "now_git"
        return {"kind": "write_back", "available": code == "write_back", "reason_code": code,
                "reason": tr(f"sources.why.{code}", **({} if code == "write_back" else {"path": path})),
                "repository": None, "branch": None, "base": None}
