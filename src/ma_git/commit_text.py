"""How the commits read that BrainSwat makes in the user's repository: the task's title first, as in any other commit, and
which task and agent it came from as trailers at the end."""

from __future__ import annotations

AUTHOR = "BrainSwat"
TASK_TRAILER = "BrainSwat-Task"
AGENT_TRAILER = "BrainSwat-Agent"
UNDO_TRAILER = "BrainSwat-Undo"


def _line(text: str) -> str:
    return " ".join(str(text or "").split())


def commit_message(title: str, *, task_id: str, agent_id: str, incomplete: str | None = None) -> str:
    subject = _line(title) or f"Task {_line(task_id)}"
    if incomplete:
        subject = f"[incomplete: {_line(incomplete)}] {subject}"
    return f"{subject}\n\n{TASK_TRAILER}: {_line(task_id)}\n{AGENT_TRAILER}: {_line(agent_id)}"


def undo_message(title: str, *, task_id: str) -> str:
    """For the commit that takes a task's change out. Without the task's own trailer: that names the commits that make it."""
    return f"Undo: {_line(title) or _line(task_id)}\n\n{UNDO_TRAILER}: {_line(task_id)}"
