"""`bswat demo`: one task through the whole loop on this machine, with the built-in mock executor.

It boots the same unified server as `bswat serve` (Broker + Studio + embedded Worker) on a free loopback
port with a fresh data directory, then does what a Brain does, through the same MCP tools: create a run,
dispatch one task, wait for the Worker's reports, accept and merge. Every line it prints is built from what
the Broker returned or from the bare repository; nothing here claims a result it did not read back.

The task allows no fix round inside the Worker (`local_fix_rounds: 0`), so the first attempt's failed check
reaches the Broker as a report of its own and the demo can print that check's real output. The Broker's
bounded retry then sends the task back, and the mock executor fixes its bug once it receives that feedback.

The verification command is plain `python -c`, so a plain install (no `dev` extra, no pytest) can run it.

The server and its embedded Worker print to this process's stdout and stderr. Unless `--verbose` is given,
those two streams point at a log file in the data directory while the server runs, and the demo's own lines
go to the real terminal; a failure prints the end of that log.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Any

PROJECT_ID = "multi-agent"  # the example project registered by auto_seed_project
MOCK_AGENT_ID = "local-mock-1"
TASK_TITLE = "[MOCK_FIX_ON_RETRY] Build adder"  # the mock writes a bug until the task comes back with feedback
LOG_NAME = "demo-server.log"
LOG_TAIL_LINES = 15
WORKER_THREAD_NAME = "ma-embedded-worker"  # set in ma_core.serve.create_unified_app
STARTUP_TIMEOUT_SEC = 60
TASK_TIMEOUT_SEC = 180
MERGE_TIMEOUT_SEC = 120
CALL_TIMEOUT_SEC = 30
STEPS = 6


class DemoError(Exception):
    """A failure with a message fit to print as one line."""


_terminal: Any = None  # the real stdout while sys.stdout points at the log file


def _say(text: str = "") -> None:
    print(text, file=_terminal or sys.stdout, flush=True)


def _step(number: int, text: str) -> None:
    _say(f"[{number}/{STEPS}] {text}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _one_line(value: Any, limit: int = 300) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _ref_sha(bare_repo: Path, ref: str) -> str | None:
    """The commit a ref of the Broker's bare repository points at, read with git itself."""
    proc = subprocess.run(
        ["git", "--git-dir", str(bare_repo), "rev-parse", "--verify", "--quiet", ref],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    return proc.stdout.strip() or None


async def _tool(mcp: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    res = await asyncio.wait_for(mcp.call_tool(name, args), timeout=CALL_TIMEOUT_SEC)
    content = res[0] if isinstance(res, tuple) else getattr(res, "content", res)
    return json.loads(content[0].text)


async def _wait_for_executor(base_url: str, stopping: threading.Event) -> dict[str, Any]:
    import httpx

    deadline = time.monotonic() + STARTUP_TIMEOUT_SEC
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0, trust_env=False) as client:
        while time.monotonic() < deadline and not stopping.is_set():
            try:
                resp = await client.get("/api/v1/brain/workers")
                if resp.status_code == 200:
                    for node in resp.json().get("workers", []):
                        if any(ex.get("agent_id") == MOCK_AGENT_ID for ex in node.get("executors") or []):
                            return node
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.3)
    raise DemoError(f"executor '{MOCK_AGENT_ID}' did not register within {STARTUP_TIMEOUT_SEC}s")


async def _await_report(mcp: Any, task_id: str, attempt_no: int, events_seen: list[dict[str, Any]]) -> dict[str, Any]:
    deadline = time.monotonic() + TASK_TIMEOUT_SEC
    after_seq = max([0, *(int(e.get("seq") or 0) for e in events_seen)])
    while time.monotonic() < deadline:
        try:
            report = await _tool(
                mcp, "get_task_report", {"project_id": PROJECT_ID, "task_id": task_id, "attempt_no": attempt_no}
            )
        except asyncio.TimeoutError:
            raise
        except Exception:  # no report yet
            report = {}
        if report.get("status"):
            return report
        events = await _tool(
            mcp, "await_events", {"project_id": PROJECT_ID, "after_event_seq": after_seq, "timeout_sec": 5}
        )
        events_seen.extend(events.get("events", []))
        after_seq = max([after_seq, *(int(e.get("seq") or 0) for e in events.get("events", []))])
    raise DemoError(f"no report for attempt {attempt_no} of task {task_id} within {TASK_TIMEOUT_SEC}s")


def _checks(report: dict[str, Any]) -> str:
    results = report.get("verification_results") or []
    return "; ".join(f"'{v.get('name')}' exit code {v.get('exit_code')}" for v in results) or "none reported"


def _passed(report: dict[str, Any]) -> bool:
    required = [v for v in report.get("verification_results") or [] if v.get("required", True)]
    return report.get("status") == "SUCCESS" and bool(required) and all(v.get("exit_code") == 0 for v in required)


async def _drive(base_url: str, data_dir: Path, stopping: threading.Event) -> None:
    from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server

    node = await _wait_for_executor(base_url, stopping)
    _step(1, f"Server is up at {base_url}. Executor '{MOCK_AGENT_ID}' registered on node '{node.get('node_id')}'.")
    _say("      It is a mock: no agent login, no subscription used. It is scripted to get the task wrong first.")

    bare_repo = data_dir / "repos" / f"{PROJECT_ID}.git"
    main_before = _ref_sha(bare_repo, "refs/heads/main")
    mcp = create_mcp_server(BrokerBrainClient(broker_url=base_url))
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request would bury the steps

    run = await _tool(mcp, "create_or_update_run", {"project_id": PROJECT_ID, "goal": "Demo: build an adder"})
    run_id = run.get("run_id")
    if not run_id:
        raise DemoError(f"the Broker did not create a run: {_one_line(run)}")

    task_id = f"demo-{uuid.uuid4().hex[:6]}"
    module = f"{task_id.replace('-', '_')}_impl"  # the mock executor names its module after the task
    # No shell and no test runner: the Harness splits this into argv and runs this interpreter directly.
    # -B keeps __pycache__ out of the task's worktree. No `%` or `!`: cmd.exe rules reject them on Windows.
    check = f"from {module} import add; got = add(2, 3); assert got == 5, 'add(2, 3) returned ' + str(got) + ', expected 5'"
    verify_cmd = f'"{sys.executable}" -B -c "{check}"'
    task = {
        "task_id": task_id,
        "target_agent": MOCK_AGENT_ID,
        "title": TASK_TITLE,
        "objective": {
            "summary": "Implement add(a, b)",
            "acceptance_criteria": [f"{module}.add(2, 3) returns 5"],
        },
        "verification": {
            "commands": [{"name": "adder-test", "cmd": verify_cmd, "required": True, "timeout_sec": 60}]
        },
        # No fix round inside the Worker: a failed check is reported to the Broker, which retries once.
        "execution_limits": {"local_fix_rounds": 0, "max_retries": 2},
    }
    submitted = await _tool(mcp, "submit_task_dag", {"project_id": PROJECT_ID, "run_id": run_id, "tasks": [task]})
    if submitted.get("ok") is False:
        raise DemoError(f"the Broker rejected the task: {_one_line(submitted)}")
    _step(2, f"Run {run_id} created; task '{task_id}' dispatched to '{MOCK_AGENT_ID}'.")
    _say("      The Worker will check the result itself, by running this with its own Python:")
    _say(f"      {check}")

    events_seen: list[dict[str, Any]] = []
    first = await _await_report(mcp, task_id, 1, events_seen)
    _step(3, f"Attempt 1. The executor said: \"{_one_line(first.get('summary'), 120)}\"")
    _say(f"      The Worker ran the check itself (the executor's own claim is not trusted): {_checks(first)}.")
    for result in first.get("verification_results") or []:
        lines = [line for line in str(result.get("output_tail") or "").splitlines() if line.strip()]
        if result.get("exit_code") != 0 and lines:
            _say(f"      {_one_line(lines[-1], 160)}")
    _say(f"      Report status: {first.get('status')}.")
    if _passed(first):
        raise DemoError("attempt 1 passed verification, so there is no failed check to show")

    second = await _await_report(mcp, task_id, 2, events_seen)
    # The reports can arrive before the event was read: fetch what is already there, without waiting.
    after_seq = max([0, *(int(e.get("seq") or 0) for e in events_seen)])
    late = await _tool(mcp, "await_events", {"project_id": PROJECT_ID, "after_event_seq": after_seq, "timeout_sec": 0})
    events_seen.extend(late.get("events", []))
    sent_back = next(
        (e for e in events_seen if e.get("task_id") == task_id and e.get("type") == "task.failed_retryable"), None
    )
    if sent_back:
        _step(4, f"Sent back by the Broker: {_one_line(sent_back.get('summary'), 160)}.")
    else:  # say only what the report itself shows
        _step(4, f"The task ran again as attempt {second.get('attempt_no')}.")
    _say(
        f"      Attempt 2 report: status {second.get('status')}, branch {(second.get('git') or {}).get('branch')}, "
        f"checks run by the Worker: {_checks(second)}."
    )
    if not _passed(second):
        raise DemoError(f"the task did not pass verification: {_one_line(second.get('summary') or second)}")

    merged = await _tool(
        mcp,
        "accept_and_merge_task",
        {"project_id": PROJECT_ID, "task_id": task_id, "review_summary": "bswat demo: Worker checks passed"},
    )
    deadline = time.monotonic() + MERGE_TIMEOUT_SEC
    snap = await _tool(mcp, "get_project_snapshot", {"project_id": PROJECT_ID, "run_id": run_id})
    # Only when the project has post-merge checks: the Worker verifies the staged merge before integration moves.
    while (
        merged.get("status") == "MERGE_VERIFYING"
        and (snap.get("active_run") or {}).get("status") != "COMPLETED"
        and time.monotonic() < deadline
    ):
        await asyncio.sleep(1.0)
        snap = await _tool(mcp, "get_project_snapshot", {"project_id": PROJECT_ID, "run_id": run_id})
    integration_branch = merged.get("integration_branch") or "agent/integration"
    integration_sha = _ref_sha(bare_repo, f"refs/heads/{integration_branch}")
    merge_commit = merged.get("integration_commit")
    if not merged.get("merged") and merged.get("status") != "MERGE_VERIFYING":
        raise DemoError(f"the merge did not happen: {_one_line(merged)}")
    if not integration_sha or (merge_commit and integration_sha != merge_commit):
        raise DemoError(
            f"{integration_branch} is at {integration_sha}, but the Broker reported merge commit {merge_commit}"
        )
    _step(5, f"Accepted and merged into {integration_branch} at commit {integration_sha[:12]}.")
    main_after = _ref_sha(bare_repo, "refs/heads/main")
    if main_after != main_before:
        raise DemoError(f"main moved from {main_before} to {main_after}; it must never be written")
    _say(f"      main was not written: still at {str(main_after)[:12]}, as before the run.")

    run_status = (snap.get("active_run") or {}).get("status")
    _step(6, f"Run {run_id} status: {run_status}.")
    if run_status != "COMPLETED":
        raise DemoError(f"the run ended as {run_status}, not COMPLETED")


def _log_tail(log_path: Path) -> list[str]:
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [line for line in lines if line.strip()][-LOG_TAIL_LINES:]


def _remove_tree(path: Path) -> bool:
    """Delete the demo's own temporary directory. False when something still holds a file in it."""

    def make_writable(func: Any, target: str, _exc: BaseException) -> None:
        os.chmod(target, stat.S_IWRITE)  # git writes its objects read-only; Windows refuses to delete those
        func(target)

    for pause in (0.0, 0.2, 0.5, 1.0, 2.0):  # Windows releases a closed file's handle a moment late
        time.sleep(pause)
        try:
            shutil.rmtree(path, onexc=make_writable)
        except OSError:
            continue
        return True
    return not path.exists()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bswat demo",
        description="Run one task through the whole loop (dispatch, execute, verify, send back, fix, merge) with "
        "the built-in mock executor. Free: no agent login and no test runner needed.",
    )
    parser.add_argument("--port", type=int, default=None, help="HTTP port (default: a free one)")
    parser.add_argument(
        "--data-dir", type=Path, default=None,
        help="Data directory (default: a new temporary one, removed when the demo ends without a failure). "
        "A directory given here is never removed",
    )
    parser.add_argument("--keep", action="store_true", help="Keep the temporary data directory when the demo ends")
    parser.add_argument(
        "--verbose", action="store_true",
        help=f"Show the server's and the Worker's own output between the steps instead of writing it to {LOG_NAME} "
        "in the data directory",
    )
    parser.add_argument("--no-browser", action="store_true", help="Do not open the Studio in a browser at the end")
    parser.add_argument("--exit-when-done", action="store_true", help="Stop the server once the task is merged")
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

    temporary = args.data_dir is None
    data_dir = Path(tempfile.mkdtemp(prefix="bswat-demo-")) if temporary else args.data_dir.resolve()
    remove_at_end = temporary and not args.keep
    log_path = None if args.verbose else data_dir / LOG_NAME

    _say("BrainSwat demo: one task through the whole loop, on this machine only.")
    _say(f"Data directory: {data_dir}" + (" (temporary; removed when the demo ends)" if remove_at_end else ""))

    global _terminal
    log_file = None
    streams = (sys.stdout, sys.stderr)
    if log_path is not None:
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            log_file = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
        except OSError as exc:
            _say(f"Demo failed: could not write {log_path}: {exc}")
            return 1
        # Before the server is built: uvicorn binds its log handler to sys.stderr when its Config is created.
        _terminal = sys.stdout
        sys.stdout = sys.stderr = log_file
    state: dict[str, Any] = {}
    try:
        code = _serve(args, data_dir, state)
    finally:
        if log_file is not None:
            sys.stdout, sys.stderr = streams
            _terminal = None
            log_file.close()

    # The server has stopped. Before deleting anything, wait for the Worker thread too: `bswat serve` gives its
    # shutdown 15 seconds and then moves on, and on Windows a file that is still open cannot be deleted.
    worker_stopped = True
    for thread in threading.enumerate():
        if thread.name == WORKER_THREAD_NAME:
            thread.join(30)
            worker_stopped = worker_stopped and not thread.is_alive()

    if code != 0:
        _say(f"Data directory kept: {data_dir}")
        if log_path is not None:
            _say(f"Server and Worker log: {log_path}")
            tail = _log_tail(log_path)
            if tail:
                _say(f"Last {len(tail)} line(s) of that log:")
                for line in tail:
                    _say(f"  {line}")
        return code
    if remove_at_end:
        storage = getattr(getattr(getattr(state.get("app"), "state", None), "scheduler", None), "storage", None)
        try:
            if storage is not None:
                storage.close()  # the Broker's SQLite file
        except Exception:
            pass
        if worker_stopped and _remove_tree(data_dir):
            _say("Temporary data directory removed.")
        else:
            _say(f"Could not remove the temporary data directory; delete it yourself: {data_dir}")
    elif temporary:
        _say(f"Data directory kept (--keep): {data_dir}")
    return code


def _serve(args: argparse.Namespace, data_dir: Path, state: dict[str, Any]) -> int:
    """Run the server and the driver until the server stops. Returns the demo's exit code."""
    import uvicorn

    from ma_core.config import BrokerConfig
    from ma_core.serve import create_unified_app

    port = args.port or _free_port()
    base_url = f"http://127.0.0.1:{port}"
    os.environ.pop("MA_DISABLE_MOCK", None)  # the demo is the mock executor

    def fail(reason: Any) -> int:
        _say(f"Demo failed: {_one_line(reason)}")
        return 1

    try:
        cfg = BrokerConfig()
        cfg.network_mode = "local"
        cfg.host = "127.0.0.1"
        cfg.port = port
        cfg.data_dir = data_dir
        cfg.allow_loopback_dev = True
        app = state["app"] = create_unified_app(cfg, auto_seed_project=True, start_local_worker=True)
    except Exception as exc:
        return fail(f"could not start the server: {exc}")

    server = uvicorn.Server(uvicorn.Config(app, host=cfg.host, port=port, log_level="warning"))
    stopping = threading.Event()  # set once the server has stopped, so a late driver stays quiet
    outcome: dict[str, Any] = {}

    def driver() -> None:
        try:
            asyncio.run(_drive(base_url, data_dir, stopping))
        except BaseException as exc:  # one readable line, never a traceback from this thread
            if not stopping.is_set() and not server.should_exit:  # not a Ctrl-C in the middle of the run
                reason = exc if isinstance(exc, DemoError) else f"{type(exc).__name__}: {exc}"
                if isinstance(exc, asyncio.TimeoutError):
                    reason = f"a Broker call did not answer within {CALL_TIMEOUT_SEC}s"
                outcome["code"] = fail(reason)
            server.should_exit = True
            return
        outcome["code"] = 0
        if args.exit_when_done:
            _say("Done. Stopping the server (--exit-when-done).")
            server.should_exit = True
            return
        _say()
        # The workbench follows the agents on a project's canvas, and the demo has none there; the classic view lists the run.
        _say(f"Done. The run, its task and the checks: {base_url}/index.html")
        _say("For a project of your own: stop this one and run `bswat serve`.")
        removes = args.data_dir is None and not args.keep
        _say("The server keeps running; press Ctrl-C to stop it" + (" and remove the data directory." if removes else "."))
        if not args.no_browser:
            try:
                webbrowser.open(f"{base_url}/index.html")
            except Exception:
                pass

    driver_thread = threading.Thread(target=driver, name="bswat-demo-driver", daemon=True)
    driver_thread.start()
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    except SystemExit:  # uvicorn exits this way when it cannot bind the port; it has logged the reason
        stopping.set()
        return fail(f"the server could not start on port {port}")
    stopping.set()
    driver_thread.join(10)  # it ends on its own once the server is gone; its lines must not trail the summary
    if "code" not in outcome:
        return fail("the server stopped before the demo finished")
    return outcome["code"]


if __name__ == "__main__":
    sys.exit(main())
