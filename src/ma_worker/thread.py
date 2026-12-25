"""A Worker on a thread and an event loop of its own inside the server's process.

It blocks on subprocesses (git, verification commands) and fetches git from this same server, so on the server's own loop
it would wait for an answer that only that loop can give.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any

from ma_worker.daemon import WorkerDaemon

EXECUTOR_END_SEC = 5.0


class WorkerThread:
    def __init__(self, daemon: WorkerDaemon, *, name: str, on_end: Callable[[Exception | None], None]) -> None:
        """`on_end` hears, on the Worker's thread, that it ended, and of the error it ended with."""
        self.daemon = daemon
        self._on_end = on_end
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def call(self, func: Callable[..., Any], *args: Any) -> None:
        """Run `func` on the Worker's loop; nothing when it has ended."""
        try:
            self._loop.call_soon_threadsafe(func, *args)
        except RuntimeError:  # loop already closed: the Worker ended on its own
            pass

    def stop(self) -> None:
        self.call(self.daemon.stop)

    def join(self, timeout: float) -> bool:
        """Blocks: call it off the server's loop. Whether the thread has ended."""
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        error: Exception | None = None
        try:
            self._loop.run_until_complete(self._work())
            # A git command still running on a helper thread cannot be stopped: it is not waited for longer than this.
            self._loop.run_until_complete(self._loop.shutdown_default_executor(EXECUTOR_END_SEC))
        except Exception as exc:  # keep the server up; the caller surfaces the failure
            error = exc
        finally:
            self._loop.close()
            self._on_end(error)

    async def _work(self) -> None:
        try:
            await self.daemon.run_forever()
        finally:
            await self.daemon.end_work()
