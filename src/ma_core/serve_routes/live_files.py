"""`/api/live/files/*` (F64): look at a project's files in Studio. Operator only, like every `/api/live` route.

File bytes go from the Broker's own repository straight to the operator's browser. They never enter an event, the
database, a Brain's tools or a Worker's report (invariant 4).

A request names a file by task, attempt and side (before / after), or by project and branch: `integration` is the newest
code (with the side `before`: as it was before the batch that waits to be delivered), `main` what is delivered already.
The commit is always worked out here; a request cannot name one.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ma_broker.scheduler import BrokerScheduler
from ma_core import file_preview, integrations
from ma_core.config import BrokerConfig
from ma_core.office_preview import OfficeError
from ma_core.operator_auth import from_phone
from ma_core.serve_routes.live_sync import batch_base, main_branch
from ma_git.repo_files import Blob, RepoFileError, branch_head, find_blob, list_folder, merge_base, read_blob, stream_blob
from ma_git.task_diff import TaskDiffUnavailable, resolve_task_commits

T = TypeVar("T")
Side = Literal["before", "after"]
Ref = Literal["integration", "main"]


def with_task_commits(
    app: FastAPI, cfg: BrokerConfig, read: Callable[..., T], *, project_id: str, task_id: str, attempt_no: int | None,
) -> T:
    """Call ``read`` (the task diff, or just its two commits) for an attempt's submitted report. Blocks on Git."""
    # Fetch the report and base in one snapshot and release the storage lock before calling Git.
    st = app.state.storage
    row = st.query_one(
        """
        SELECT t.base_commit, t.attempt_no AS current_attempt_no, t.status AS task_status, t.merge_commit,
               p.config_json, a.report_json, a.attempt_no, l.worktree_branch, l.branch_deleted_at
        FROM tasks t
        JOIN projects p ON p.project_id = t.project_id
        LEFT JOIN attempts a ON a.attempt_id = (
            SELECT attempt_id FROM attempts
            WHERE task_id = t.task_id AND project_id = t.project_id
              AND report_json IS NOT NULL AND (? IS NULL OR attempt_no = ?)
            ORDER BY attempt_no DESC, started_at DESC LIMIT 1
        )
        LEFT JOIN leases l ON l.lease_id = a.lease_id
        WHERE t.task_id = ? AND t.project_id = ?
        """,
        (attempt_no, attempt_no, task_id, project_id),
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")
    report = st.loads(row["report_json"])
    if not report:
        raise HTTPException(status_code=409, detail="No submitted report found for the requested attempt")
    git = report.get("git") or {}
    # The task's stored base can change during a retry. Only use it for
    # the current attempt when its report lacks a usable base commit.
    task_base = row["base_commit"] if row["attempt_no"] == row["current_attempt_no"] else None
    project_git = st.loads(row["config_json"])["git"]
    try:
        return read(
            cfg.bare_repos_dir / f"{project_id}.git",
            branch=git.get("branch") or row["worktree_branch"] or "",
            head_commit=git.get("head_commit"),
            base_commits=(git.get("base_commit"), task_base),
            integration_branch=project_git.get("integration_branch", "agent/integration"),
            # Only the accepted attempt's diff is what its merge commit shows.
            merge_commit=row["merge_commit"] if (
                row["task_status"] == "ACCEPTED" and row["attempt_no"] == row["current_attempt_no"]
            ) else None,
        )
    except TaskDiffUnavailable as exc:
        if row["branch_deleted_at"]:
            raise HTTPException(status_code=409, detail={
                "code": "branch_cleaned",
                "message": "The task branch was cleaned up after the task finished and this attempt's commits "
                           "are no longer in the repository",
            }) from exc
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _byte_range(header: str, size: int) -> tuple[int, int] | None:
    """(first, last) of a single byte range, None to send the whole file; ValueError when nothing of it exists."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    start = int(first) if first else max(size - int(last), 0)
    end = min(int(last), size - 1) if first and last else size - 1
    if start > end:
        raise ValueError(header)
    return start, end


def register_live_file_routes(app: FastAPI, *, cfg: BrokerConfig, sched: BrokerScheduler) -> None:
    def project_commit(project_id: str, ref: str, side: str = "after") -> tuple[Path, str, str]:
        """The project's repository, the branch as it is called, and its commit; 404 when there is none. Blocks on Git."""
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        repo = cfg.bare_repos_dir / f"{project_id}.git"
        main, newest = main_branch(project), str(project["config"]["git"].get("integration_branch", "agent/integration")).removeprefix("refs/heads/")
        branch = main if ref == "main" else newest
        if ref == "integration" and side == "after":
            commit = branch_head(repo, branch)
        else:
            # The Broker's own copy need not have the branch the code came from, and what it has may be old.
            try:
                commit = batch_base(sched, project)
            except (ValueError, OSError):  # its folder is gone, or its branch
                commit = None
            commit = commit or branch_head(repo, main)
            head = branch_head(repo, newest)
            if commit and head and ref == "integration":
                commit = merge_base(repo, commit, head)
        if commit is None:
            raise HTTPException(status_code=404, detail={"code": "no_branch", "branch": branch, "message": f"The project has no branch {branch}"})
        return repo, branch, commit

    def open_commit(project_id: str, task_id: str | None, attempt_no: int | None, side: str, ref: str) -> tuple[Path, str]:
        if task_id:
            commits = with_task_commits(
                app, cfg, resolve_task_commits, project_id=project_id, task_id=task_id, attempt_no=attempt_no)
            return cfg.bare_repos_dir / f"{project_id}.git", commits["base" if side == "before" else "head"]
        repo, _, commit = project_commit(project_id, ref, side)
        return repo, commit

    def open_file(repo: Path, commit: str, path: str) -> Blob:
        try:
            return find_blob(repo, commit, path)
        except RepoFileError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def build_page(repo: Path, commit: str, path: str, blob: Blob) -> file_preview.PageResult:
        def read(name: str) -> bytes | None:
            try:
                found = find_blob(repo, commit, name)
            except RepoFileError:
                return None
            return None if found.symlink or found.size > file_preview.INLINE_LIMIT else read_blob(repo, found.oid)

        return file_preview.inline_page(read_blob(repo, blob.oid), path, read)

    @app.get("/api/live/files/info")
    def live_file_info(
        project_id: str, path: str, task_id: str | None = None, attempt_no: int | None = None,
        side: Side = "after", ref: Ref = "integration",
    ) -> JSONResponse:
        """What Studio needs before showing a file: its kind, its size, and short text itself."""
        repo, commit = open_commit(project_id, task_id, attempt_no, side, ref)
        blob = open_file(repo, commit, path)
        kind, limit = file_preview.file_kind(path), file_preview.size_limit(path)
        info: dict[str, Any] = {"path": path, "kind": kind, "size": blob.size, "commit": commit, "oid": blob.oid, "limit": limit}
        if blob.symlink:
            info["kind"] = "symlink"
        elif blob.size > limit:
            info["too_large"] = True
        elif blob.size < 1024 and read_blob(repo, blob.oid).startswith(file_preview.LFS_PREFIX):
            info["kind"] = "lfs"  # the repository holds a pointer; the file itself is on a Git LFS server
        elif kind in ("other", "markdown"):
            data = read_blob(repo, blob.oid)
            if b"\0" not in data[:8192]:
                info["kind"] = "text" if kind == "other" else kind
                info["text"] = data.decode("utf-8", errors="replace")
        elif kind == "page":
            page = build_page(repo, commit, path, blob)
            info.update(missing=page.missing[:20], external=page.external)
        elif kind == "office":
            # Converted here, so that what the viewer says is known before it shows a frame; the PDF is then cached.
            try:
                info["converted"] = integrations.document_preview(cfg, read_blob(repo, blob.oid), file_preview.suffix_of(path)) is not None
            except OfficeError as exc:
                info.update(converted=False, reason=exc.reason)
        return JSONResponse(info, headers={"Cache-Control": "no-store"})

    @app.get("/api/live/files/raw")
    def live_file_raw(
        request: Request, project_id: str, path: str, task_id: str | None = None, attempt_no: int | None = None,
        side: Side = "after", ref: Ref = "integration", download: bool = False,
    ) -> Response:
        repo, commit = open_commit(project_id, task_id, attempt_no, side, ref)
        blob = open_file(repo, commit, path)
        ctype = None if blob.symlink or download else file_preview.content_type(path)
        headers = file_preview.file_headers(path)
        name = quote(path.rsplit("/", 1)[-1], safe="", errors="replace")
        headers["Content-Disposition"] = f"{'attachment' if ctype is None else 'inline'}; filename*=UTF-8''{name}"
        if ctype is None:
            ctype = "application/octet-stream"
        elif blob.size > file_preview.size_limit(path):
            raise HTTPException(status_code=413, detail="The file is too large to show; download it instead")
        headers["Accept-Ranges"] = "bytes"
        try:
            wanted = _byte_range(request.headers.get("range", ""), blob.size)
        except ValueError:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{blob.size}"})
        start, end = wanted or (0, blob.size - 1)
        headers["Content-Length"] = str(end - start + 1)
        if wanted:
            headers["Content-Range"] = f"bytes {start}-{end}/{blob.size}"
        return StreamingResponse(
            stream_blob(repo, blob.oid, start, end - start + 1), status_code=206 if wanted else 200,
            media_type=ctype, headers=headers)

    @app.get("/api/live/files/page")
    def live_file_page(
        request: Request, project_id: str, path: str, task_id: str | None = None, attempt_no: int | None = None,
        side: Side = "after", ref: Ref = "integration", mode: Literal["static", "offline", "online"] = "offline",
    ) -> Response:
        """A web page for Studio's sandboxed frame. Opened as a tab of its own it could leave for any address, which
        the frame's owner prevents, so that is refused."""
        if request.headers.get("sec-fetch-dest", "iframe") != "iframe":
            raise HTTPException(status_code=403, detail="Web pages are only shown inside Studio")
        # The frame may go to any address of this server, so a page could ask for itself again with mode=online. Only
        # Studio's own page loads the frame as "same-origin". Browsers leave the header out on plain http to another
        # machine; there the frame's request lacks the sign-in cookie and is refused before it gets here.
        if request.headers.get("sec-fetch-site", "" if cfg.network_mode == "local" and not from_phone(request) else "same-origin") != "same-origin":
            raise HTTPException(status_code=403, detail="Only Studio may open a page preview")
        if file_preview.file_kind(path) != "page":
            raise HTTPException(status_code=415, detail="Not a web page")
        repo, commit = open_commit(project_id, task_id, attempt_no, side, ref)
        blob = open_file(repo, commit, path)
        if blob.symlink or blob.size > file_preview.size_limit(path):
            raise HTTPException(status_code=413, detail="The page is too large to show; download it instead")
        page = build_page(repo, commit, path, blob)
        return Response(
            page.html.encode("utf-8"), media_type="text/html; charset=utf-8", headers=file_preview.page_headers(mode))

    @app.get("/api/live/files/office")
    def live_file_office(
        project_id: str, path: str, task_id: str | None = None, attempt_no: int | None = None,
        side: Side = "after", ref: Ref = "integration",
    ) -> Response:
        """An office document as PDF, made on this machine."""
        if file_preview.file_kind(path) != "office":
            raise HTTPException(status_code=415, detail="Not an office document")
        repo, commit = open_commit(project_id, task_id, attempt_no, side, ref)
        blob = open_file(repo, commit, path)
        if blob.symlink or blob.size > file_preview.size_limit(path):
            raise HTTPException(status_code=413, detail="The document is too large to show; download it instead")
        try:
            pdf = integrations.document_preview(cfg, read_blob(repo, blob.oid), file_preview.suffix_of(path))
        except OfficeError as exc:
            raise HTTPException(status_code=422, detail={"code": exc.reason, "message": str(exc)}) from exc
        if pdf is None:
            raise HTTPException(status_code=409, detail="No switched-on integration can show office documents")
        name = quote(path.rsplit("/", 1)[-1] + ".pdf", safe="", errors="replace")
        return Response(pdf.read_bytes(), media_type="application/pdf", headers={
            **file_preview.file_headers("x.pdf"), "Content-Disposition": f"inline; filename*=UTF-8''{name}"})

    @app.get("/api/live/files/tree")
    def live_file_tree(project_id: str, folder: str = "", ref: Ref = "integration") -> JSONResponse:
        repo, branch, commit = project_commit(project_id, ref)
        try:
            entries, truncated = list_folder(repo, commit, folder)
        except RepoFileError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        for entry in entries:
            if entry["type"] == "file":
                entry["kind"] = file_preview.file_kind(str(entry["name"]))
        return JSONResponse(
            {"branch": branch, "commit": commit, "folder": folder, "entries": entries, "truncated": truncated},
            headers={"Cache-Control": "no-store"})

    @app.get("/api/live/files/outputs")
    def live_run_outputs(project_id: str, run_id: str) -> JSONResponse:
        """The files a run's tasks made or changed that can be looked at, from each task's newest successful report."""
        rows = app.state.storage.query_all(
            """
            SELECT t.task_id, t.title, t.merge_commit, a.attempt_no, a.report_json FROM tasks t
            JOIN attempts a ON a.attempt_id = (
                SELECT attempt_id FROM attempts
                WHERE task_id = t.task_id AND project_id = t.project_id AND status = 'SUCCESS' AND report_json IS NOT NULL
                ORDER BY attempt_no DESC, started_at DESC LIMIT 1
            )
            WHERE t.project_id = ? AND t.run_id = ? AND t.status NOT IN ('CANCELLED', 'DROPPED')
            ORDER BY t.created_at, t.task_id
            """,
            (project_id, run_id),
        )
        files = []
        for row in rows:
            for change in (app.state.storage.loads(row["report_json"]).get("git") or {}).get("changed_files") or []:
                kind = file_preview.file_kind(change["path"])
                if kind != "other" and change.get("change_type") != "D":
                    files.append({"task_id": row["task_id"], "title": row["title"], "attempt_no": row["attempt_no"],
                                  "path": change["path"], "kind": kind, "change_type": change.get("change_type"), "merged": bool(row["merge_commit"])})
        files.sort(key=lambda item: item["kind"] == "markdown")  # text notes last: every run writes some
        return JSONResponse({"files": files[:50], "total": len(files)}, headers={"Cache-Control": "no-store"})
