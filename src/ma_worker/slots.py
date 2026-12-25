"""Places per agent CLI, shared by every Worker of this process.

The built-in Worker and the ones that work for other computers start the same CLIs under the same accounts, so what the
operator allowed at once counts for all of them: the built-in Worker's number for a CLI is the limit, and where it has no
agent with that CLI, the asking Worker's own.

A Worker reserves places before it claims and gives back at once what brought no task. Whoever found none is woken when one
comes free, so that nobody waits for the next poll while the other side claims again and again.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import Any


class Slots:
    """Thread-safe: every Worker runs on a thread of its own. A Worker is any object; `wake` may be called from any thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._own: dict[Any, dict[str, int]] = {}  # each Worker's own places per CLI
        self._wake: dict[Any, Callable[[], None]] = {}
        self._home: Any = None
        self._taken: dict[Any, dict[str, int]] = {}
        self._waiting: dict[str, list[Any]] = {}
        self._closed: set[str] = set()

    def offer(self, worker: Any, places: Mapping[str, int], wake: Callable[[], None], *, home: bool = False) -> None:
        """What `worker` may run at once by its own settings. `home`: the built-in Worker, whose number binds all."""
        with self._lock:
            self._own[worker], self._wake[worker] = dict(places), wake
            if home:
                self._home = worker

    def alone(self, worker: Any) -> bool:
        """Whether nobody else shares the places, so that `worker` need not count."""
        with self._lock:
            return not self._closed and set(self._own) | set(self._taken) <= {worker}

    def reserve(self, worker: Any, cli: str, wanted: int) -> int:
        """Take up to `wanted` places; the answer is how many. Each one is given back with `give_back` or `leave`."""
        with self._lock:
            limit = self._own.get(self._home, {}).get(cli) or self._own.get(worker, {}).get(cli, 0)
            free = 0 if cli in self._closed else limit - sum(taken.get(cli, 0) for taken in self._taken.values())
            got = max(0, min(wanted, free))
            if got:
                mine = self._taken.setdefault(worker, {})
                mine[cli] = mine.get(cli, 0) + got
            # Only who got nothing waits: two Workers that each got a part would wake each other without end, since a
            # place that brought no task is given back at once.
            waiting = self._waiting.setdefault(cli, [])
            if wanted > 0 and not got and worker not in waiting:
                waiting.append(worker)
            return got

    def give_back(self, worker: Any, cli: str, count: int = 1) -> None:
        with self._lock:
            mine = self._taken.get(worker, {})
            count = min(count, mine.get(cli, 0))
            if count <= 0:
                return
            mine[cli] -= count
            calls = self._called_in(cli, but=worker)
        for wake in calls:
            wake()

    def leave(self, worker: Any) -> None:
        """A Worker that has ended holds nothing, however its tasks ended."""
        with self._lock:
            held = [cli for cli, count in self._taken.pop(worker, {}).items() if count]
            self._own.pop(worker, None)
            self._wake.pop(worker, None)
            for waiting in self._waiting.values():
                if worker in waiting:
                    waiting.remove(worker)
            if self._home is worker:
                self._home = None
            calls = [wake for cli in held for wake in self._called_in(cli, but=worker)]
        for wake in calls:
            wake()

    def close(self, cli: str) -> bool:
        """Keep everybody from starting `cli` while it is installed or updated; False while somebody runs it."""
        with self._lock:
            if any(taken.get(cli) for taken in self._taken.values()):
                return False
            self._closed.add(cli)
            return True

    def open(self, cli: str) -> None:
        with self._lock:
            self._closed.discard(cli)
            calls = self._called_in(cli, but=None)
        for wake in calls:
            wake()

    def _called_in(self, cli: str, *, but: Any) -> list[Callable[[], None]]:
        waiting = self._waiting.get(cli, [])
        called = [worker for worker in waiting if worker is not but]
        self._waiting[cli] = [worker for worker in waiting if worker is but]
        return [self._wake[worker] for worker in called if worker in self._wake]
