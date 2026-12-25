"""Finishing what is under way and starting nothing new, for "quit when the work is done" (the Windows application).

The state lives in this process only: the next start works as usual, and what was queued goes on then.
"""

from __future__ import annotations

from typing import Any

# What runs on a Worker beside the tasks: the planner's turns, the checks around a merge or a delivery, installs.
_PLANNING = "brain_turn"
# Looking at a machine again; nothing is lost when it ends.
_PASSING = ("probe_node_env", "refresh_account", "refresh_models")


class WindingDownMixin:
    winding_down = False

    def wind_down(self, on: bool) -> dict[str, Any]:
        """While on, no task is claimed and no planner turn or timer rule starts. A closing check that is due still runs."""
        self.winding_down = on
        return self.work_under_way()

    def work_under_way(self) -> dict[str, Any]:
        """What would be cut off by stopping the server now. Checks of a delivery count until its last place is written."""
        one = self.storage.query_one
        tasks = one("SELECT COUNT(*) AS n FROM leases WHERE status = 'ACTIVE'")["n"]
        marks = ", ".join("?" for _ in _PASSING)
        kinds = {row["kind"]: row["n"] for row in self.storage.query_all(
            "SELECT d.kind, COUNT(*) AS n FROM node_diagnostics d JOIN worker_nodes w ON w.node_id = d.node_id"
            f" WHERE d.status IN ('PENDING', 'RUNNING') AND w.status = 'ONLINE' AND d.kind NOT IN ({marks}) GROUP BY d.kind",
            _PASSING,
        )}
        deliveries = one(
            "SELECT COUNT(*) AS n FROM project_deliveries WHERE status IN ('PREPARING', 'CHECKING', 'PUBLISHING')")["n"]
        turns = kinds.pop(_PLANNING, 0)
        other = sum(kinds.values()) + deliveries
        return {"winding_down": self.winding_down, "tasks": tasks, "planning": turns, "other": other,
                "busy": bool(tasks or turns or other)}
