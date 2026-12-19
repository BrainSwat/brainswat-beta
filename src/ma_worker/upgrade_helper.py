"""Detached, standard-library installer for a verified Worker wheel."""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from importlib import metadata
from pathlib import Path
from typing import Any


IS_WINDOWS = os.name == "nt"
EXIT_TIMEOUT = 60
HEALTH_TIMEOUT = 90
HELPER_TIMEOUT = EXIT_TIMEOUT + HEALTH_TIMEOUT + 150


def write_json(path: Path, data: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(data), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _wait_for_exit(pid: int, timeout: float) -> bool:
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: the PID no longer exists.
                return True
            raise ctypes.WinError(error)
        try:
            result = kernel.WaitForSingleObject(handle, int(timeout * 1000))
            if result in (0, 258):  # WAIT_OBJECT_0 / WAIT_TIMEOUT
                return result == 0
            raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)

    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _record_paths(dist: metadata.Distribution) -> set[Path]:
    record = dist.read_text("RECORD")
    if not record:
        return set()
    # Script entries are relative to site-packages, e.g. ../../Scripts/bswat-worker.exe.
    return {Path(os.path.abspath(dist.locate_file(row[0]))) for row in csv.reader(record.splitlines()) if row}


def _backup(paths: set[Path], backup: Path) -> dict[Path, Path]:
    if not paths:
        raise ValueError("installed brainswat has no RECORD to back up")
    base = Path(os.path.commonpath([path.parent for path in paths]))
    saved = {path: path.relative_to(base) for path in paths if path.is_file()}
    if not saved:
        raise ValueError("installed brainswat RECORD lists no files to back up")

    staging = Path(tempfile.mkdtemp(prefix=".backup-", dir=backup.parent))
    try:
        for path, relative in saved.items():
            copy = staging / relative
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, copy)
        if backup.exists():
            shutil.rmtree(backup)
        staging.replace(backup)
    finally:
        if staging.exists():
            shutil.rmtree(staging)

    for previous in backup.parent.glob("backup-*"):
        if previous != backup and previous.is_dir():
            shutil.rmtree(previous)
    return {path: backup / relative for path, relative in saved.items()}


def _rename_launchers(paths: set[Path], renamed: dict[Path, Path]) -> None:
    if not IS_WINDOWS:
        return
    scripts = Path(sysconfig.get_path("scripts")).resolve()
    timestamp = time.time_ns()
    for path in sorted(paths):
        if path.parent == scripts and path.suffix.lower() == ".exe" and path.name.lower().startswith(("bswat", "ma")):
            moved = path.with_name(f"{path.name}.old-{timestamp}")
            path.rename(moved)
            renamed[path] = moved


def _restore(site_packages: Path, saved: dict[Path, Path], renamed: dict[Path, Path]) -> None:
    installed = set()
    for dist in metadata.distributions(name="brainswat", path=[str(site_packages)]):
        installed.update(_record_paths(dist))
    for path in installed.difference(saved):
        path.unlink(missing_ok=True)
    for path, copy in saved.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if path in renamed:
            renamed[path].replace(path)
        else:
            shutil.copy2(copy, path)


def _install(plan: dict[str, Any]) -> None:
    subprocess.run([
        plan["interpreter"], "-m", "pip", "install", "--no-deps", "--force-reinstall", "--no-index", plan["wheel"],
    ], check=True, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # B132


def _start_worker(plan: dict[str, Any], local_root: Path) -> subprocess.Popen:
    if IS_WINDOWS:
        options: dict[str, Any] = {}
        if plan["argv"][0] == sys.executable and sys.executable != sys._base_executable:
            # Use the interpreter directly so the process handle can stop it even in a Windows venv.
            options["executable"] = sys._base_executable
            options["env"] = {**os.environ, "__PYVENV_LAUNCHER__": sys.executable}
        return subprocess.Popen(plan["argv"], cwd=plan["cwd"], creationflags=subprocess.CREATE_NEW_CONSOLE, **options)
    logs = local_root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / "worker.log").open("ab") as log:
        return subprocess.Popen(
            plan["argv"], cwd=plan["cwd"], start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        )


def _wait_for_health(worker: subprocess.Popen, marker: Path) -> None:
    deadline = time.monotonic() + HEALTH_TIMEOUT
    while time.monotonic() < deadline:
        if worker.poll() is not None:
            raise RuntimeError(f"replacement Worker exited with code {worker.returncode}")
        if marker.is_file():
            return
        time.sleep(0.1)
    raise RuntimeError("replacement Worker did not register before the health check timed out")


def _stop_worker(worker: subprocess.Popen) -> None:
    if worker.poll() is None:
        worker.kill()
        worker.wait(timeout=10)


def plan_expired(created_at: float) -> bool:
    return time.time() - created_at >= HELPER_TIMEOUT


def _check_plan_age(plan: dict[str, Any]) -> None:
    if plan_expired(plan["created_at"]):
        raise TimeoutError("Worker upgrade plan expired")


def _upgrade(plan: dict[str, Any], directory: Path) -> str:
    if not _wait_for_exit(plan["pid"], EXIT_TIMEOUT):
        raise RuntimeError("old Worker did not exit before the upgrade timed out")
    _check_plan_age(plan)

    marker = directory / f"healthy-{plan['to_build']}"
    renamed: dict[Path, Path] = {}
    candidate = None
    install_attempted = False
    try:
        dist = metadata.distribution("brainswat")
        site_packages = Path(dist.locate_file("")).resolve()
        saved = _backup(_record_paths(dist), directory / f"backup-{plan['from_build'] or 'unknown'}")
        _check_plan_age(plan)
        marker.unlink(missing_ok=True)
        _rename_launchers(set(saved), renamed)
        install_attempted = True
        _install(plan)
        _check_plan_age(plan)
        candidate = _start_worker(plan, directory.parent)
        _wait_for_health(candidate, marker)
    except Exception as error:
        _check_plan_age(plan)  # A restarted Worker may have resumed after the deadline.
        try:
            if candidate is not None:
                _stop_worker(candidate)
            if install_attempted:
                _restore(site_packages, saved, renamed)
            else:
                for path, moved in renamed.items():
                    moved.replace(path)
        except Exception as restore_error:
            raise RuntimeError(f"{error}; rollback failed: {restore_error}") from restore_error
        _check_plan_age(plan)
        try:
            _start_worker(plan, directory.parent)
        except OSError as restart_error:
            raise RuntimeError(f"{error}; restored files but could not restart old Worker: {restart_error}") from restart_error
        raise

    for moved in renamed.values():
        try:
            moved.unlink(missing_ok=True)
        except OSError as error:
            print(f"Could not remove old launcher {moved}: {error}", file=sys.stderr, flush=True)
    return "replacement Worker registered with the Broker"


def run_upgrade(plan_path: Path) -> bool:
    with plan_path.open(encoding="utf-8") as stream:
        plan = json.load(stream)
        plan.setdefault("created_at", os.fstat(stream.fileno()).st_mtime)
    result_path = plan_path.parent / "result.json"
    if plan_expired(plan["created_at"]) or result_path.exists():
        return False
    plan["helper_pid"] = os.getpid()
    write_json(plan_path, plan)
    result = {key: plan[key] for key in ("diag_id", "from_build", "to_build")}
    try:
        result.update(status="PASSED", detail=_upgrade(plan, plan_path.parent))
    except Exception as error:
        result.update(status="FAILED", detail=" ".join(str(error).splitlines()))
        print(result["detail"], file=sys.stderr, flush=True)
    if plan_expired(plan["created_at"]) or result_path.exists():
        return False
    write_json(result_path, result)
    return result["status"] == "PASSED"


if __name__ == "__main__":
    sys.exit(0 if run_upgrade(Path(sys.argv[1])) else 1)
