"""Prepare an authenticated Worker upgrade and report its outcome after restart."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
from importlib import metadata
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

import httpx

from ma_core import version
from ma_core.broker_tls import broker_tls
from ma_core.security import sign_hmac_headers

if TYPE_CHECKING:
    from ma_worker.daemon import WorkerDaemon
    from ma_worker.diagnostics import DiagnosticResult


logger = logging.getLogger(__name__)
RELEASE_PATH = "/api/v1/worker/release"
BUILD_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
WHEEL_NAME = re.compile(r"brainswat-[a-zA-Z0-9_.+-]+\.whl")
DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_RETRY_PAUSE_SEC = 1.0
# Bound each socket read so three stalls finish well before the Broker's 600s redispatch window.
DOWNLOAD_IO_TIMEOUT_SEC = 30.0
# Upgrades block redispatch polling, so reserve 300s for the helper and 60s slack before Broker lost status at 900s.
DOWNLOAD_TIMEOUT_SEC = 540.0
# B126: an upgrade asked for while work is in flight waits this long for the Worker to become idle, claiming nothing
# new. With the download (540s) and the helper (300s) it stays inside the Broker's 1800s limit for an upgrade.
BUSY_WAIT_SEC = 600.0


def _safe_build(value: Any) -> bool:
    return isinstance(value, str) and bool(BUILD_NAME.fullmatch(value)) and not PureWindowsPath(value).is_reserved()


def _spawn_helper(plan_path: Path) -> None:
    options = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt" else {"start_new_session": True}
    )
    with (plan_path.parent / "upgrade.log").open("ab") as log:
        subprocess.Popen(
            [sys.executable, "-m", "ma_worker.upgrade_helper", str(plan_path)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **options,
        )


def _has_pip() -> bool:
    """The upgrade helper installs with pip, and an environment made by uv has none unless it was asked for."""
    return importlib.util.find_spec("pip") is not None


class WorkerUpgrade:
    def __init__(self, worker: WorkerDaemon) -> None:
        self.worker = worker
        self.directory = worker.config.local_root.resolve() / "upgrades"
        self.plan = self.directory / "plan.json"
        self.result = self.directory / "result.json"
        self._waiting_logged = False
        self._queued: dict[str, Any] | None = None
        self._queue_deadline = 0.0
        self._clock = time.monotonic

    def queue_if_busy(self, diag: dict[str, Any]) -> bool:
        """Hold an upgrade request until in-flight work is done (B126). True: held, do not run it now."""
        if self._queued is not None and self._queued["diag_id"] == diag["diag_id"]:
            return True  # The Broker hands an unanswered request out again; it is already waiting here.
        if self.worker.restart_argv is None or not self._busy():
            self._queued = None
            return False
        self._queued = diag
        self._queue_deadline = self._clock() + BUSY_WAIT_SEC
        print(
            f"[ma-worker] Upgrade {diag['diag_id']} waits for in-flight work to finish"
            f" (limit: {int(BUSY_WAIT_SEC)}s); not claiming new tasks",
            flush=True,
        )
        return True

    def waiting_for_idle(self) -> bool:
        return self._queued is not None

    def take_queued(self) -> dict[str, Any] | None:
        """The held request once the Worker is idle, or once its wait is over (it then fails with that reason)."""
        if self._queued is None or (self._busy() and self._clock() < self._queue_deadline):
            return None
        diag, self._queued = {**self._queued, "waited_for_idle": True}, None
        return diag

    def awaiting_helper(self) -> bool:
        if self.worker.restart_argv is None or self.result.exists():
            self._waiting_logged = False
            return False

        try:
            with self.plan.open(encoding="utf-8") as stream:
                plan = json.load(stream)
                created_at = plan.get("created_at")
                if type(created_at) not in (int, float) or not 0 < created_at < float("inf"):
                    created_at = os.fstat(stream.fileno()).st_mtime
        except FileNotFoundError:
            self._waiting_logged = False
            return False
        except (OSError, ValueError, AttributeError):
            if not self._waiting_logged:
                logger.warning("Could not read Worker upgrade plan. Resuming work without a verified result.")
                self._waiting_logged = True
            return False

        from ma_worker.upgrade_helper import HELPER_TIMEOUT, _wait_for_exit, plan_expired, write_json

        helper_pid = plan.get("helper_pid")
        reason = None
        if plan_expired(created_at):
            reason = "plan expired"
        elif type(helper_pid) is int and helper_pid > 0:
            try:
                if _wait_for_exit(helper_pid, 0):
                    reason = "helper process exited"
            except OSError:
                pass  # The plan deadline still applies if the process cannot be inspected.

        # The helper may have published its result just before exiting.
        if self.result.exists():
            self._waiting_logged = False
            return False
        if reason is None:
            if not self._waiting_logged:
                print(f"[ma-worker] Waiting for the Worker upgrade helper (limit: {HELPER_TIMEOUT}s)", flush=True)
                self._waiting_logged = True
            return True

        detail = f"upgrade helper did not finish ({reason}); installation state was not verified"
        try:
            write_json(self.result, {
                "diag_id": plan["diag_id"], "from_build": plan["from_build"], "to_build": plan["to_build"],
                "status": "FAILED", "summary": detail, "detail": detail,
            })
        except (OSError, KeyError):
            logger.warning("Could not save the interrupted Worker upgrade result", exc_info=True)
        else:
            print(f"[ma-worker] {detail}", flush=True)
        self._waiting_logged = False
        return False

    def _busy(self) -> bool:
        return bool(self.worker._active_lease_ids or self.worker._background_tasks)

    async def prepare(self, diag: dict[str, Any], result: DiagnosticResult) -> bool | None:
        def finish(passed: bool, detail: str) -> bool:
            detail = " ".join(detail.splitlines())
            result.extra.update(summary=detail, detail=detail)
            result.checks.append({"name": "upgrade_worker", "passed": passed, "detail": detail})
            return passed

        if self.worker.restart_argv is None:
            return finish(False, "built-in Worker cannot self-upgrade; upgrade the Broker instead")
        if self._busy():
            if diag.get("waited_for_idle"):
                return finish(False, f"Worker stayed busy for {int(BUSY_WAIT_SEC // 60)} min; the upgrade did not start")
            return finish(False, "Worker is busy; wait for in-flight work to finish")

        payload = diag.get("payload") or {}
        target = payload.get("build")
        current = version.build_id()
        if not _safe_build(target):
            return finish(False, "invalid upgrade build")
        if current == target:
            return finish(True, f"already running {target}")
        if not _has_pip():
            return finish(False, "pip is missing from this Worker's environment; reinstall BrainSwat with the install script")
        if self.plan.exists() or self.result.exists():
            return finish(False, "a previous Worker upgrade is still pending")
        requirements = payload.get("requires_dist")
        size = payload.get("size")
        digest = payload.get("sha256")
        if not isinstance(requirements, list) or not all(isinstance(item, str) for item in requirements):
            return finish(False, "invalid upgrade dependencies")
        if type(size) is not int or size <= 0 or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return finish(False, "invalid wheel size or SHA-256")

        try:
            installed = metadata.distribution(version.DISTRIBUTION)
            if sorted(requirements) != sorted(installed.requires or []):
                return finish(False, "dependencies changed; upgrade manually with pip")
            wheel = await self._download(payload)
            if self._busy():
                return finish(False, "Worker is busy; wait for in-flight work to finish")

            from ma_worker.upgrade_helper import write_json

            write_json(self.plan, {
                "diag_id": diag["diag_id"], "from_build": current if _safe_build(current) else "unknown",
                "to_build": target,
                "wheel": str(wheel), "argv": self.worker.restart_argv, "cwd": os.getcwd(),
                "interpreter": sys.executable, "pid": os.getpid(), "created_at": time.time(),
            })
            try:
                _spawn_helper(self.plan)
            except OSError:
                self.plan.unlink(missing_ok=True)
                raise
        except metadata.PackageNotFoundError:
            return finish(False, "installed brainswat distribution was not found")
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            return finish(False, f"wheel download failed: {self.worker._broker_error_reason(exc)}")
        except (OSError, ValueError) as exc:
            return finish(False, str(exc))

        self.worker.stop()
        return None

    def _get_headers(self, path: str) -> dict[str, str]:
        return {
            **self.worker._worker_headers(),
            **sign_hmac_headers(self.worker._hmac_secret, "GET", path, b""),
        }

    async def _download(self, payload: dict[str, Any]) -> Path:
        attempt = 0
        try:
            async with asyncio.timeout(DOWNLOAD_TIMEOUT_SEC):
                for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
                    try:
                        return await self._download_once(payload)
                    except httpx.TransportError:
                        if attempt == DOWNLOAD_ATTEMPTS:
                            raise
                    await asyncio.sleep(DOWNLOAD_RETRY_PAUSE_SEC)
        except (httpx.TransportError, TimeoutError) as exc:
            reason = self.worker._broker_error_reason(exc)
            if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
                reason = f"timed out ({reason})"
            label = "attempt" if attempt == 1 else "attempts"
            raise ValueError(f"wheel download failed after {attempt} {label}: {reason}") from None

    async def _download_once(self, payload: dict[str, Any]) -> Path:
        async with httpx.AsyncClient(
            base_url=self.worker.config.broker_url, transport=self.worker._transport,
            timeout=DOWNLOAD_IO_TIMEOUT_SEC, trust_env=False, verify=broker_tls(),
        ) as client:
            release = await client.get(RELEASE_PATH, headers=self._get_headers(RELEASE_PATH))
            release.raise_for_status()
            filename = release.json().get("filename")
            if not isinstance(filename, str) or not WHEEL_NAME.fullmatch(filename):
                raise ValueError("invalid wheel filename")
            wheel = self.directory / payload["build"] / filename
            wheel.parent.mkdir(parents=True, exist_ok=True)
            partial = wheel.with_suffix(".part")
            path = f"{RELEASE_PATH}/wheel"
            digest = hashlib.sha256()
            size = 0
            try:
                async with client.stream("GET", path, headers=self._get_headers(path)) as response:
                    response.raise_for_status()
                    with partial.open("wb") as stream:
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > payload["size"]:
                                raise ValueError("wheel size mismatch")
                            digest.update(chunk)
                            stream.write(chunk)
                if size != payload["size"]:
                    raise ValueError("wheel size mismatch")
                if digest.hexdigest() != payload["sha256"]:
                    raise ValueError("wheel SHA-256 mismatch")
                partial.replace(wheel)
            finally:
                partial.unlink(missing_ok=True)
        return wheel

    def keep_result(self, diag: dict[str, Any], outcome: dict[str, Any]) -> None:
        """Save a verdict the Broker did not receive where `report_result` finds it, also after a restart (B126)."""
        if self.worker.restart_argv is None or self.plan.exists() or self.result.exists():
            return  # An earlier upgrade's verdict is still waiting; this request was refused because of it.
        from ma_worker.upgrade_helper import write_json

        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            write_json(self.result, {
                "diag_id": diag["diag_id"], "status": outcome["status"],
                "summary": outcome.get("detail") or outcome["summary"],
                "detail": outcome.get("detail") or outcome["summary"],
            })
        except OSError:
            logger.warning("Could not save the unreported Worker upgrade result", exc_info=True)

    def mark_healthy(self, build: str | None) -> None:
        if self.worker.restart_argv is None or not _safe_build(build):
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            (self.directory / f"healthy-{build}").touch()
        except OSError:
            logger.warning("Could not write Worker upgrade health marker", exc_info=True)

    async def wait_for_result(self) -> None:
        # The helper writes its result after seeing the marker. Hold off on diagnostics while it does so.
        deadline = asyncio.get_running_loop().time() + 5
        while self.awaiting_helper() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
        await self.report_result()

    async def report_result(self) -> bool:
        if self.worker.restart_argv is None:
            return True
        if self.awaiting_helper():
            return False
        try:
            result = json.loads(self.result.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return not self.plan.exists()
        except (OSError, ValueError):
            logger.warning("Could not read Worker upgrade result", exc_info=True)
            return False

        summary = result.get("summary")
        if not summary and result["status"] == "PASSED":
            summary = f"upgraded {result['from_build']} -> {result['to_build']}"
        elif not summary:
            summary = f"rolled back: {result['detail']}"
        uploaded = await self.worker._upload_diagnostic_result(result["diag_id"], {
            "status": result["status"], "summary": summary, "detail": result["detail"],
        })
        if uploaded is None:
            # The Broker refused it for good (it no longer knows this request). Keeping it would block later upgrades.
            logger.warning("Dropping the Worker upgrade result the Broker refused: %s", summary)
        if uploaded is not False:
            try:
                self.plan.unlink(missing_ok=True)
                self.result.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove reported Worker upgrade files", exc_info=True)
                return False
        return uploaded is not False
