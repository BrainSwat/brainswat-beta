"""Cross-platform process-tree governance (Win32 Job Object on Windows, process groups on POSIX)."""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


logger = logging.getLogger(__name__)
IS_WINDOWS = platform.system().lower().startswith("win")
# B132: `creationflags` for child processes. On Windows a child gets a hidden console, which the processes it starts
# inherit, so no window flashes up while a task runs. 0 (no effect) elsewhere.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# asyncio's default StreamReader limit is 64 KiB per line. Executor CLIs emit JSONL where one event
# (a command's captured output, a file read) can be far longer, and readline() then raises
# "Separator is found, but chunk is longer than limit", failing the attempt before any work lands.
STREAM_LINE_LIMIT = 32 * 1024 * 1024


TREE_EXIT_WAIT_SEC = 5.0
OUTPUT_DRAIN_WAIT_SEC = 2.0
MAX_CAPTURE_BYTES = 4 * 1024 * 1024
_OUTPUT_PROGRESS_MAX_BYTES = 64 * 1024
_OUTPUT_PROGRESS_INTERVAL_SEC = 5.0


def _job_active_processes(job: Any) -> int:
    import win32job

    info = win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)
    return int(info["ActiveProcesses"])


def _process_group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # A member exists but belongs to someone else: it can still be running.
    return True


def _process_table() -> dict[int, tuple[int, int, bool]]:
    """Every process on this POSIX machine as `pid: (parent, group, still running)`; empty when it cannot be read."""
    table: dict[int, tuple[int, int, bool]] = {}
    try:
        if Path("/proc/self/stat").exists():
            for entry in os.scandir("/proc"):
                if entry.name.isdigit():
                    try:  # The name in parentheses may hold spaces and parentheses of its own.
                        stat = Path(entry.path, "stat").read_bytes().rpartition(b")")[2].split()
                        table[int(entry.name)] = (int(stat[1]), int(stat[2]), stat[0] != b"Z")
                    except (OSError, IndexError, ValueError):
                        continue  # It has just ended.
            return table
        listed = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,stat="], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2.0)
        for line in listed.stdout.splitlines():
            pid, parent, group, state = line.split(None, 3)
            table[int(pid)] = (int(parent), int(group), not state.startswith("Z"))
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.debug("Could not list the processes of this machine", exc_info=True)
    return table


def _other_groups_below(pid: int) -> tuple[set[int], set[int]]:
    """The groups and the single processes that the process `pid` started, directly or not, outside its own group.

    Agent CLIs run each command in a session of its own, which killing the CLI's group does not reach.
    """
    table = _process_table()
    below, found = set(), {pid}
    while found:
        found = {child for child, (parent, _, _) in table.items() if parent in found} - below - {pid}
        below |= found
    groups = {table[one][1] for one in below} & below
    return groups, {one for one in below if table[one][1] not in groups | {pid}}


def _process_alive(pid: int) -> bool:
    return _process_table().get(pid, (0, 0, False))[2]


@dataclass
class ManagedProcess:
    proc: asyncio.subprocess.Process
    _job_handle: Any = None
    # Set by terminate_tree(): True once every process of the tree is confirmed gone (B57). A deliverable taken
    # while a child could still write to the worktree would not be the tree's final state.
    tree_exited: bool | None = None

    async def terminate_tree(self) -> None:
        """Cleanly terminate the entire spawned process tree (including nested builds/servers).

        Waits a bounded time (TREE_EXIT_WAIT_SEC) and records in `tree_exited` whether the whole tree is gone:
        on Windows every process in the Job Object, on POSIX every member of the process group and of the groups that
        the processes below it opened.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TREE_EXIT_WAIT_SEC
        tree_exited = False
        if IS_WINDOWS and self._job_handle is not None:
            try:
                import win32api
                import win32job

                win32job.TerminateJobObject(self._job_handle, 1)
                # TerminateJobObject returns before the processes are gone; wait until the job is empty.
                while _job_active_processes(self._job_handle) > 0 and loop.time() < deadline:
                    await asyncio.sleep(0.05)
                tree_exited = _job_active_processes(self._job_handle) == 0
                win32api.CloseHandle(self._job_handle)
            except Exception:
                # Continue to the bounded process wait even if Win32 cleanup fails.
                logger.debug("Could not terminate or close the Windows job for PID %s", self.proc.pid, exc_info=True)
            finally:
                self._job_handle = None
        elif not IS_WINDOWS:
            # start_new_session=True made the executor the leader of its own process group.
            pgid = self.proc.pid
            # Looked up first: once the executor is gone nothing links them to it. Not after it was reaped, when its
            # number may belong to a stranger.
            groups, singles = _other_groups_below(pgid) if self.proc.returncode is None else (set(), set())
            for kill, numbers in ((os.killpg, groups), (os.kill, singles)):
                for number in numbers:
                    try:
                        kill(number, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                if self.proc.returncode is None:
                    try:
                        self.proc.kill()
                    except ProcessLookupError:
                        pass
        else:
            # Windows without a Job Object: only the direct child can be stopped; its children are unknown.
            if self.proc.returncode is None:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=max(deadline - loop.time(), 0.1))
        except asyncio.TimeoutError:
            # Cleanup must return even if the process has not exited by the deadline.
            logger.debug("Timed out waiting for PID %s to exit", self.proc.pid, exc_info=True)
        if not IS_WINDOWS:
            def running() -> bool:
                return any(map(_process_group_alive, (pgid, *groups))) or any(map(_process_alive, singles))

            while running() and loop.time() < deadline:
                await asyncio.sleep(0.05)
            tree_exited = self.proc.returncode is not None and not running()
        # A later call (reap after a timeout) cannot see the closed job again; a confirmed exit stays confirmed.
        self.tree_exited = self.tree_exited is True or (tree_exited and self.proc.returncode is not None)

    async def reap(self) -> None:
        """End-of-stream cleanup: kill the tree if the process is still running, then release handles.

        A stream that ends without the process exiting (a read error, the consumer closing the generator)
        must not leave the executor running: it keeps spending tokens and breaks the concurrency limit.
        """
        if self.proc.returncode is None:
            await self.terminate_tree()
        self.close_handle()

    def close_handle(self) -> None:
        if IS_WINDOWS and self._job_handle is not None:
            try:
                import win32api

                win32api.CloseHandle(self._job_handle)
            except Exception:
                # Releasing an already-invalid Win32 handle must not mask the command result.
                logger.debug("Could not close the Windows job handle for PID %s", self.proc.pid, exc_info=True)
            self._job_handle = None


def _attach_windows_job(pid: int) -> Any:
    import win32api
    import win32con
    import win32job

    job = win32job.CreateJobObject(None, "")
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)

    proc_handle = win32api.OpenProcess(win32con.PROCESS_ALL_ACCESS, False, pid)
    try:
        win32job.AssignProcessToJobObject(job, proc_handle)
    finally:
        win32api.CloseHandle(proc_handle)
    return job


async def spawn_managed_process(
    cmd: list[str] | str,
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    shell: bool = False,
    stdin_pipe: bool = False,
    stderr: int = asyncio.subprocess.STDOUT,
) -> ManagedProcess:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": asyncio.subprocess.PIPE if stdin_pipe else asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": stderr,
        "limit": STREAM_LINE_LIMIT,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW
    else:
        kwargs["start_new_session"] = True

    if shell:
        shell_cmd = cmd if isinstance(cmd, str) else " ".join(cmd)
        proc = await asyncio.create_subprocess_shell(shell_cmd, **kwargs)
    else:
        arg_list = cmd.split() if isinstance(cmd, str) else cmd
        proc = await asyncio.create_subprocess_exec(*arg_list, **kwargs)

    job_handle = None
    if IS_WINDOWS:
        try:
            job_handle = _attach_windows_job(proc.pid)
        except Exception:
            job_handle = None
    return ManagedProcess(proc=proc, _job_handle=job_handle)


async def run_managed_command(
    cmd: list[str] | str,
    *,
    cwd: Path,
    timeout_sec: int = 300,
    env: dict[str, str] | None = None,
    shell: bool = False,
    on_output: Callable[[str], None] | None = None,
) -> tuple[int, str, bool]:
    """Run a verification command inside a managed process tree with hard timeout."""
    managed = await spawn_managed_process(cmd, cwd=cwd, env=env, shell=shell)
    proc = managed.proc
    stdout = proc.stdout
    assert stdout is not None
    captured = bytearray()
    truncated = False
    loop = asyncio.get_running_loop()
    next_update = loop.time() + _OUTPUT_PROGRESS_INTERVAL_SEC
    pending_update: asyncio.TimerHandle | None = None

    def decode_output(data: bytearray) -> str:
        # cmd.exe can mix OEM diagnostics with a program's UTF-8 output.
        if IS_WINDOWS and shell:
            try:
                return data.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                lines = []
                for line in data.splitlines(keepends=True):
                    try:
                        lines.append(line.decode("utf-8", errors="strict"))
                    except UnicodeDecodeError:
                        lines.append(line.decode("oem", errors="replace"))
                return "".join(lines)
        return data.decode("utf-8", errors="replace")

    def report_output() -> None:
        nonlocal next_update, pending_update
        pending_update = None
        next_update = loop.time() + _OUTPUT_PROGRESS_INTERVAL_SEC
        if on_output is not None:
            start = max(0, len(captured) - _OUTPUT_PROGRESS_MAX_BYTES)
            # A bounded or truncated capture can start in the middle of a line.
            if truncated or start:
                newline = captured.find(b"\n", start)
                if newline == -1:
                    return
                start = newline + 1
            on_output(decode_output(captured[start:]))

    async def read_output() -> None:
        nonlocal truncated, pending_update
        while chunk := await stdout.read(64 * 1024):
            overflow = len(captured) + len(chunk) - MAX_CAPTURE_BYTES
            if overflow > 0:
                del captured[:overflow]
                truncated = True
            captured.extend(chunk)
            if on_output is not None and pending_update is None:
                pending_update = loop.call_at(next_update, report_output)

    reader = asyncio.create_task(read_output())
    timed_out = False
    try:
        async with asyncio.timeout(timeout_sec):
            await asyncio.shield(reader)
            await proc.wait()
    except asyncio.TimeoutError:
        timed_out = True
    finally:
        on_output = None
        if pending_update is not None:
            pending_update.cancel()
        try:
            if timed_out or proc.returncode is None or (not IS_WINDOWS and _process_group_alive(proc.pid)):
                await managed.terminate_tree()
            if timed_out:
                await asyncio.wait({reader}, timeout=OUTPUT_DRAIN_WAIT_SEC)
        finally:
            managed.close_handle()
            if not reader.done():
                reader.cancel()
                # A descendant can keep the pipe open after cleanup. Release the read end too.
                transport = getattr(proc, "_transport", None)
                if transport is not None:
                    pipe = transport.get_pipe_transport(1)
                    if pipe is not None:
                        pipe.close()
            await asyncio.gather(reader, return_exceptions=True)

    output = decode_output(captured)
    if truncated:
        output = "[earlier output truncated]\n" + output
    if timed_out:
        return 124, f"Command timed out after {timeout_sec}s; output captured before the timeout follows:\n{output}", True
    return int(proc.returncode or 0), output, False
