"""Opening a project whose code comes from several places.

- `POST /api/live/source-imports/check` `{places: [{place, branch?}]}`: what is at each place, in the same order:
  `{place, kind, path | url, folder (a proposed name), branch, branches?, repositories?, warnings, error}`. Creates
  nothing.
- `POST /api/live/source-imports` `{name, idempotency_key, sources: [{place, folder, branch?}]}` -> `{job}`. The same key
  gives the same job; for other sources it is refused.
- `GET /api/live/source-imports/{job_id}` -> `{job}`: `{job_id, status (RUNNING, DONE, FAILED), project_id (when DONE),
  message, sources: [{folder, state (WAITING, FETCHING, READY, FAILED), message}]}`.

All or nothing. A job fetches every source into a repository of its own under `<data-dir>/source_imports/`, on a thread,
and puts them together there (`ma_git.compose`). Only then, in one call on the server's loop, that repository becomes
the project's and the project gets its code and its sources. Until that call there is no project, and a failure in it
takes back what it made. A job is a `broker_meta` row, so it outlives the server: at the next start one that was
running either has its project already or is ended with nothing left of it (`recover_source_imports`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Response

from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.project_deletion import _remove_tree
from ma_broker.scheduling.source_items import SYNC_REF, again, check_folder_name, made_by, propose_folder_name, tip_ref
from ma_broker.scheduling.source_places import (
    PlaceError, compose_refusal, fetch_commits, git_in, inspect_place, parse_place, shown_place, take_folder,
    tree_warnings,
)
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.messages import msg, text, tr
from ma_core.serve_routes._support import new_project_manifest
from ma_git import compose
from ma_git.git_http_gateway import init_bare_repo
from ma_git.upstream import FETCH_TIMEOUT_SEC


logger = logging.getLogger(__name__)
JOB_KEY = "source_import:"  # broker_meta
MAX_SOURCES = 20
NAME_LIMIT = 120  # project.schema.json
CHECK_TIMEOUT_SEC = 60
IMPORT_DEADLINE_SEC = 2 * 3600
KEEP_JOBS_SEC = 7 * 86400
IMPORT_BRANCH = "main"


class JobEnded(Exception):
    """The job is not running any more: it took too long, or was ended at a start."""


# ------------------------------------------------------------------ the job's record


def _load(sched: BrokerScheduler, job_id: str) -> dict[str, Any] | None:
    row = sched.storage.query_one("SELECT value FROM broker_meta WHERE key = ?", (JOB_KEY + job_id,))
    return json.loads(row["value"]) if row else None


def _change(sched: BrokerScheduler, job_id: str, edit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    with sched.storage.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM broker_meta WHERE key = ?", (JOB_KEY + job_id,)).fetchone()
        job = json.loads(row["value"]) if row else {}
        if job.get("status") != "RUNNING":
            raise JobEnded(job_id)
        edit(job)
        conn.execute("UPDATE broker_meta SET value = ? WHERE key = ?", (json.dumps(job, ensure_ascii=False), JOB_KEY + job_id))
    return job


def _staging(sched: BrokerScheduler, job_id: str) -> Path:
    return sched.config.data_dir / "source_imports" / f"{job_id}.git"


def _discard(path: Path) -> None:
    if path.is_dir() and (error := _remove_tree(path)):
        logger.warning("Could not remove %s: %s", path, error)


def _end_job(sched: BrokerScheduler, job: dict[str, Any], reason: dict[str, Any]) -> None:
    """End a running job: done if its project has its code, otherwise failed, with nothing left of the project. On the
    server's loop, where the project is made."""
    project_id = job["project_id"]
    made = bool(project_id and (sched.get_project(project_id) or {}).get("integration_commit"))
    if project_id and not made:
        with sched.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            sched._delete_project_rows(conn, project_id)
        for left in sched._remove_project_files(project_id):
            logger.warning("Could not remove %s of an import that failed: %s", left["path"], left["error"])

    def end(job: dict[str, Any]) -> None:
        job.update(status="DONE" if made else "FAILED", finished_at=utc_now_iso())
        if not made:
            job["message_i18n"] = msg("places.not_opened", reason=reason)

    _change(sched, job["job_id"], end)


def recover_source_imports(sched: BrokerScheduler) -> None:
    """At a start, before a request is served: end the jobs a stopped server left running, and drop old records."""
    try:
        for row in sched.storage.query_all("SELECT key, value FROM broker_meta WHERE key LIKE ?", (JOB_KEY + "%",)):
            job = json.loads(row["value"])
            if job["status"] == "RUNNING":
                _end_job(sched, job, msg("places.stopped"))
            elif job["created_ts"] < time.time() - KEEP_JOBS_SEC:
                with sched.storage.transaction() as conn:
                    conn.execute("DELETE FROM broker_meta WHERE key = ?", (row["key"],))
        _discard(sched.config.data_dir / "source_imports")
    except Exception:  # keep the server starting; an expired job is ended when it is read
        logger.exception("Could not clean up interrupted source imports")


def _view(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job["job_id"], "status": job["status"],
        "project_id": job["project_id"] if job["status"] == "DONE" else None,
        "message": text(job["message_i18n"]),
        "sources": [{"folder": source["folder"], "state": source["state"],
                     "message": " ".join(text(message) for message in source["messages"])} for source in job["sources"]],
    }


# ------------------------------------------------------------------ the work


def _free_project_id(sched: BrokerScheduler, name: str) -> str:
    """An ID made of the name, as Studio makes one for a one-source project."""
    folded = unicodedata.normalize("NFKD", name.lower())
    base = re.sub(r"[^a-z0-9]+", "-", folded)[:28].strip("-") or "project"
    base = base if len(base) > 1 else f"{base}-1"

    def taken(project_id: str) -> bool:
        return bool(sched.get_project(project_id) or sched.deleted_project(project_id)) or any(
            os.path.lexists(path) for _kind, path in sched._project_files(project_id)
        )

    number, project_id = 1, base
    while taken(project_id):
        number += 1
        project_id = f"{base}-{number}"
    return project_id


def _move(source: Path, target: Path) -> None:
    for tries in range(20):
        try:
            os.replace(source, target)
            return
        except PermissionError:  # Windows: a scanner holds a file that was just written
            if tries == 19:
                raise
            time.sleep(0.1)


def _adopt(
    sched: BrokerScheduler, job_id: str, items: list[dict[str, Any]], commit: str, *, broker_url: str,
) -> None:
    """Make the project, in one call on the server's loop: nobody sees it before it has its code, and nobody else can
    take its ID before a failure here is taken back."""
    job = _load(sched, job_id)
    if not job or job["status"] != "RUNNING":
        raise JobEnded(job_id)
    if time.time() > job["deadline_ts"]:
        _end_job(sched, job, msg("places.too_slow"))
        return
    project_id = _free_project_id(sched, job["name"])
    # Written first: whatever stops this from here on, it is known what to take back.
    job = _change(sched, job_id, lambda job: job.update(project_id=project_id))
    try:
        sched.config.bare_repos_dir.mkdir(parents=True, exist_ok=True)
        _move(_staging(sched, job_id), sched.config.bare_repos_dir / f"{project_id}.git")
        sched.register_project(new_project_manifest(
            project_id, name=job["name"], branch=IMPORT_BRANCH, broker_base_url=broker_url,
        ), seed_repo=False)
        sched.import_project_code(project_id, branch=IMPORT_BRANCH, expected_commit=commit, source_items=items)
    except Exception as exc:  # noqa: BLE001 - ended below: the project is made or taken back
        logger.exception("Import %s could not make project %s", job_id, project_id)
        _end_job(sched, job, msg("places.internal", error=type(exc).__name__))
    else:
        _end_job(sched, job, {})


def _run_job(sched: BrokerScheduler, job_id: str, on_loop: Callable[..., Any], *, broker_url: str) -> None:
    staging = _staging(sched, job_id)
    at: int | None = None  # the source being read, which a failure names

    def set_source(index: int, **values: Any) -> dict[str, Any]:
        return _change(sched, job_id, lambda job: job["sources"][index].update(values))

    try:
        job = _load(sched, job_id)
        sources = job["sources"]
        places = set()
        for at, source in enumerate(sources):  # everything is looked at before anything is fetched
            found = inspect_place(sched, source["place"], source["branch"])
            place = found.get("url") or os.path.normcase(found["path"])
            if place in places:  # a delivery pushes the same branch name everywhere
                raise PlaceError("sources.same_place", place=found.get("url") or found["path"])
            places.add(place)
            source.update(kind=found["kind"], path=found.get("path"), url=found.get("url"), branch=found["branch"],
                          warnings=found["warnings"])
        at = None
        init_bare_repo(staging.parent, job_id, seed_initial_commit=False)
        git = git_in(staging)
        git("config", "gc.auto", "0")  # no collection in the background while it is moved
        items, heads = [], {}
        for at, source in enumerate(sources):
            set_source(at, state="FETCHING")
            dest = tip_ref(source["source_id"])
            timeout = min(FETCH_TIMEOUT_SEC, max(1, job["deadline_ts"] - time.time()))
            if source["kind"] == "folder":
                commit = take_folder(sched, source["path"], staging, dest, timeout=timeout)
            else:
                commit = fetch_commits(sched, source, staging, dest, timeout=timeout)
            if source["kind"] == "git_url":
                source["warnings"] = tree_warnings(git, commit)
            heads[source["folder"]] = compose.lift(staging, compose.Source(source["source_id"], source["folder"]), commit)
            items.append({**{key: source[key] for key in ("source_id", "folder", "kind", "path", "url", "branch")},
                          "taken_commit": commit})
            set_source(at, state="READY", messages=source["warnings"])
        at = None
        first = compose.compose(staging, heads, made_by(job["created_ts"]), "Put together " + ", ".join(heads))
        again(compose.move_ref, staging, SYNC_REF, first, None)
        git("update-ref", f"refs/heads/import/{IMPORT_BRANCH}", first)
        git("config", "--unset", "gc.auto")
        on_loop(_adopt, sched, job_id, items, first, broker_url=broker_url)
        return
    except JobEnded:
        return
    except PlaceError as exc:
        reason = exc.i18n
    except compose.ComposeError as exc:
        logger.warning("Import %s failed: %s", job_id, exc)
        reason = compose_refusal(exc).i18n
    except Exception as exc:  # noqa: BLE001 - the job must end, and says no more than the kind of error
        logger.exception("Import %s failed", job_id)
        reason = msg("places.internal", error=type(exc).__name__)
    finally:
        _discard(staging)
    try:
        if at is not None:
            job = set_source(at, state="FAILED", messages=[reason])
            reason = msg("places.of_folder", folder=job["sources"][at]["folder"], reason=reason)
        on_loop(lambda: _end_job(sched, _load(sched, job_id), reason))
    except JobEnded:
        pass
    except Exception:  # the server is stopping: its next start ends the job
        logger.exception("Could not record how import %s ended", job_id)


# ------------------------------------------------------------------ routes


def register_live_source_import_routes(
    app: FastAPI, *, cfg: BrokerConfig, sched: BrokerScheduler, broker_url: str,
    get_embedded_node_id: Callable[[], str | None],
) -> None:
    threads: dict[str, threading.Thread] = {}
    app.state.source_import_threads = threads

    def entries(body: dict[str, Any], key: str) -> list[dict[str, Any]]:
        listed = body.get(key)
        if not isinstance(listed, list) or not listed or not all(isinstance(entry, dict) for entry in listed):
            raise ValueError(tr("places.list_needed"))
        if len(listed) > MAX_SOURCES:
            raise ValueError(tr("places.too_many", max=MAX_SOURCES))
        return listed

    def refuse_other_computer(entry: dict[str, Any]) -> None:
        if entry.get("node_id") and entry["node_id"] != get_embedded_node_id():
            raise PlaceError("places.other_computer")

    @app.post("/api/live/source-imports/check")
    async def live_check_source_places(body: dict[str, Any], response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        try:
            listed = entries(body, "places")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        async def look(entry: dict[str, Any]) -> dict[str, Any]:
            answer = {"place": shown_place(entry.get("place")), "kind": None, "branch": None, "warnings": [], "error": None}
            try:
                refuse_other_computer(entry)
                found = await asyncio.wait_for(
                    asyncio.to_thread(inspect_place, sched, entry.get("place"), str(entry.get("branch") or "").strip()),
                    timeout=CHECK_TIMEOUT_SEC,
                )
                return {**answer, **found, "warnings": [text(warning) for warning in found["warnings"]]}
            except PlaceError as exc:
                return {**answer, "error": exc.words()}
            except TimeoutError:
                return {**answer, "error": tr("import.folder_slow")}

        answers = await asyncio.gather(*(look(entry) for entry in listed))
        folders: list[str] = []
        places: set[str] = set()
        for answer in answers:
            folders.append(propose_folder_name(answer.get("path") or answer.get("url") or answer["place"], folders))
            answer["folder"] = folders[-1]
            if place := answer.get("url") or os.path.normcase(answer.get("path") or ""):
                if place in places:
                    answer["error"] = tr("sources.same_place", place=answer["place"])
                places.add(place)
        return {"places": answers}

    def new_job(body: dict[str, Any]) -> dict[str, Any]:
        """The job as it is recorded, or ValueError in words. Holds each place in its checked form: an address with a
        credential in it is refused here, and appears nowhere."""
        key = str(body.get("idempotency_key") or "").strip()
        if not key:
            raise ValueError(tr("places.key_needed"))
        name = str(body.get("name") or "").strip()
        if not 0 < len(name) <= NAME_LIMIT:
            raise ValueError(tr("places.name_needed"))
        listed = entries(body, "sources")
        if len(listed) < 2:
            raise ValueError(tr("sources.at_least_two"))
        sources: list[dict[str, Any]] = []
        for entry in listed:
            folder = check_folder_name(entry.get("folder"), [source["folder"] for source in sources])
            try:
                refuse_other_computer(entry)
                place = parse_place(entry.get("place"))
            except PlaceError as exc:
                raise ValueError(tr("places.of_folder", folder=folder, reason=exc.words())) from None
            sources.append({"folder": folder, "place": place.get("url") or place["path"],
                            "branch": str(entry.get("branch") or "").strip() or None})
        asked = json.dumps([name, sources], ensure_ascii=False)
        now = time.time()
        return {
            "job_id": "imp-" + hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:16],
            "asked": hashlib.sha256(asked.encode("utf-8", "replace")).hexdigest(), "name": name, "status": "RUNNING",
            "project_id": None, "message_i18n": None, "created_ts": now, "deadline_ts": now + IMPORT_DEADLINE_SEC,
            "finished_at": None,
            "sources": [{**source, "source_id": f"src-{uuid.uuid4().hex[:10]}", "state": "WAITING", "messages": []}
                        for source in sources],
        }

    @app.post("/api/live/source-imports")
    async def live_start_source_import(body: dict[str, Any]) -> dict[str, Any]:
        try:
            job = new_job(body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        job_id = job["job_id"]
        with sched.storage.transaction() as conn:
            started = conn.execute(
                "INSERT OR IGNORE INTO broker_meta (key, value) VALUES (?, ?)",
                (JOB_KEY + job_id, json.dumps(job, ensure_ascii=False)),
            ).rowcount
        if not started:
            known = _load(sched, job_id)
            if known["asked"] != job["asked"]:
                raise HTTPException(status_code=409, detail=tr("places.key_used"))
            return {"job": _view(known)}
        loop = asyncio.get_running_loop()

        def on_loop(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            async def run() -> Any:
                return call(*args, **kwargs)

            return asyncio.run_coroutine_threadsafe(run(), loop).result()

        thread = threading.Thread(
            target=_run_job, args=(sched, job_id, on_loop), kwargs={"broker_url": broker_url},
            name=f"source-import-{job_id}", daemon=True,
        )
        threads[job_id] = thread
        thread.start()
        return {"job": _view(job)}

    @app.get("/api/live/source-imports/{job_id}")
    async def live_source_import(job_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        job = _load(sched, job_id)
        if job and job["status"] == "RUNNING" and time.time() > job["deadline_ts"]:
            _end_job(sched, job, msg("places.too_slow"))
            job = _load(sched, job_id)
        if not job:
            raise HTTPException(status_code=404, detail=tr("places.no_job"))
        return {"job": _view(job)}
