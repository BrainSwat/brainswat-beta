"""Background jobs for Studio's one-click landing on `main` (F41).

A landing runs the project's full verification, which can take minutes, so it runs on its own thread: the server's
event loop must stay free (the built-in Worker fetches Git from this same server). One job per project at a time;
the latest job of each project stays queryable until the process restarts.
"""

from __future__ import annotations

import threading
import uuid
from typing import Any, Callable

from ma_core.config import utc_now_iso
from ma_core.messages import tr
from ma_git.land_main import LandRefused


class LandJobBusy(Exception):
    pass


Runner = Callable[[str, Callable[[str], None]], dict[str, Any]]


class LandJobs:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._threads: dict[str, threading.Thread] = {}

    def get(self, project_id: str) -> dict[str, Any] | None:
        """The project's latest job; its messages stay keyed (`*_i18n`) for the reader to render (F39)."""
        with self._lock:
            job = self._jobs.get(project_id)
            return dict(job) if job else None

    def running(self) -> int:
        with self._lock:
            return sum(job["status"] == "running" for job in self._jobs.values())

    def start(self, project_id: str, runner: Runner) -> dict[str, Any]:
        """Start `runner(job_id, progress)` on a thread; LandJobBusy if this project already has a running job."""
        with self._lock:
            current = self._jobs.get(project_id)
            if current and current["status"] == "running":
                raise LandJobBusy(tr("land.job_busy", project_id=project_id, job_id=current["job_id"]))
            job_id = uuid.uuid4().hex[:12]
            job = {
                "job_id": job_id, "project_id": project_id, "status": "running", "step": "start",
                "started_at": utc_now_iso(), "finished_at": None, "result": None,
            }
            self._jobs[project_id] = job

        def progress(step: str) -> None:
            with self._lock:
                job["step"] = step

        def run() -> None:
            try:
                result = runner(job_id, progress)
            except LandRefused as exc:
                result = {"outcome": "refused", "message": str(exc), "message_i18n": exc.i18n}
            except Exception as exc:  # noqa: BLE001 - surface any failure as the job's result.
                result = {"outcome": "error", "message": f"{type(exc).__name__}: {exc}"}
            with self._lock:
                job.update(status="done", step="done", finished_at=utc_now_iso(), result=result)

        thread = threading.Thread(target=run, name=f"land-main-{project_id}", daemon=True)
        self._threads[project_id] = thread
        thread.start()
        return dict(job)

    def join(self, project_id: str, timeout: float | None = None) -> None:
        """For tests and shutdown: wait for the project's current job thread."""
        thread = self._threads.get(project_id)
        if thread is not None:
            thread.join(timeout)
