"""Persist the console output of the standalone Worker and of `bswat serve`."""

from __future__ import annotations

import logging
import os
import sys
import threading
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO


# Keep about 20 MiB of recent output on long-running Workers.
MAX_LOG_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3


def _console_write(stream: TextIO | None, text: str, *, flush: bool = False) -> bool:
    if stream is not None:
        try:
            stream.write(text)
            if flush:
                stream.flush()
            return True
        except (OSError, ValueError):
            pass  # A detached or closed console must not stop the Worker.
    return False


def _points_to_log(stream: TextIO | None, path: Path) -> bool:
    if stream is None:
        return False
    try:
        return os.path.samestat(os.fstat(stream.fileno()), path.stat())
    except (OSError, ValueError):
        return False


class _RotatingLog(RotatingFileHandler):
    def __init__(self, path: Path, warn: Callable[[], None]):
        super().__init__(path, maxBytes=MAX_LOG_BYTES, backupCount=LOG_BACKUP_COUNT,
                         encoding="utf-8", errors="backslashreplace")
        self.failed = False
        self.warn = warn
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))

    def disable(self) -> None:
        if not self.failed:
            self.failed = True
            self.warn()

    def handleError(self, record: logging.LogRecord) -> None:
        self.disable()


class _Tee:
    def __init__(self, console: TextIO | None, log: _RotatingLog | None, lock: threading.RLock, shared_file: bool,
                 clean: Callable[[str], str] | None = None):
        self.clean = clean
        self.console = console
        self.log = log
        self.lock = lock
        self.shared_file = shared_file
        self.pending: dict[threading.Thread, str] = {}

    def __getattr__(self, name: str):
        return getattr(self.console, name)

    def isatty(self) -> bool:
        try:
            return self.console is not None and self.console.isatty()
        except (OSError, ValueError):
            return False

    def _log_line(self, line: str) -> None:
        if self.log is not None and not self.log.failed:
            self.log.handle(logging.makeLogRecord({"msg": self.clean(line) if self.clean else line}))

    def write(self, text: str) -> int:
        with self.lock:
            if not self.shared_file or self.log is None or self.log.failed:
                _console_write(self.console, text)
            if self.log is not None and not self.log.failed:
                thread = threading.current_thread()
                *lines, tail = (self.pending.pop(thread, "") + text).split("\n")
                for line in lines:
                    self._log_line(line.removesuffix("\r"))
                if tail:
                    self.pending[thread] = tail
        return len(text)

    def flush(self) -> None:
        with self.lock:
            tail = self.pending.pop(threading.current_thread(), "")
            if tail:
                self._log_line(tail)
            if self.console is not None:
                try:
                    self.console.flush()
                except (OSError, ValueError):
                    pass

    def finish(self) -> None:
        with self.lock:
            for tail in self.pending.values():
                self._log_line(tail)
            self.pending.clear()
            self.log = None


@contextmanager
def worker_log(local_root: Path) -> Iterator[None]:
    with console_log(local_root / "logs" / "worker.log", tag="ma-worker", name="Worker"):
        yield


@contextmanager
def console_log(path: Path, *, tag: str, name: str, clean: Callable[[str], str] | None = None) -> Iterator[None]:
    """Copy stdout and stderr to a rotating file. `clean` rewrites a line for the file only."""
    stdout, stderr = sys.stdout, sys.stderr

    def warn() -> None:
        message = f"[{tag}] Could not write {name} log at {path}; continuing with console output.\n"
        if not _console_write(stderr, message, flush=True):
            _console_write(stdout, message, flush=True)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        log = _RotatingLog(path, warn)
    except OSError:
        log = None
        warn()

    lock = threading.RLock()
    # The Linux upgrade helper already redirects both streams to this file.
    # Let the rotating writer own it instead of appending each line twice.
    out = _Tee(stdout, log, lock, _points_to_log(stdout, path), clean)
    err = _Tee(stderr, log, lock, _points_to_log(stderr, path), clean)
    sys.stdout, sys.stderr = out, err
    try:
        if log is not None:
            print(f"[{tag}] {name} log at {path}", flush=True)
        yield
    except SystemExit:
        raise
    except BaseException as exc:
        if log is not None and not log.failed:
            with lock:
                for line in "".join(traceback.format_exception(exc)).splitlines():
                    err._log_line(line)
            if err.shared_file and not log.failed:
                # Python's default traceback would append a second copy to the inherited file.
                raise SystemExit(130 if isinstance(exc, KeyboardInterrupt) else 1) from None
        raise
    finally:
        with lock:
            sys.stdout, sys.stderr = stdout, stderr
            out.finish()
            err.finish()
            if log is not None:
                try:
                    log.close()
                except OSError:
                    log.disable()
