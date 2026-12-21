"""F72 step 2: one task run with less effort than its executor's card sets.

A task spec may carry `reasoning_effort`. A Brain hears of it only while the operator has switched that on for it
(`allow_effort_choice`, off by default): `EFFORT_GUIDANCE` is then in its project snapshot, which every turn reads first. While it is
off, nothing the Brain reads mentions it, and a value it sends anyway is left out. The card's effort is the ceiling:
the Broker compares the two when a Worker claims the task, and a value that is not lower changes nothing. Work that is
sent back or retried runs with the card's effort again, in the same session, since the model is always the card's own
(in paired runs a lower-priced model did not save subscription quota).
"""

from __future__ import annotations

from typing import Any

# The Worker can run one task with another effort than its executor's own. Older Workers are sent none.
TASK_MODEL_CAPABILITY = "task.model_choice"

EFFORT_GUIDANCE = (
    "You may give a small, fully specified task whose checks prove it (wording, config, a mechanical edit, a routine "
    "check) a lower `reasoning_effort` (`low`, `medium`, `high`, `xhigh` or `max`) in its task spec than its "
    "executor's own, which `list_workers` shows and which is the ceiling. Say why in `routing_rationale`. Leave it out "
    "when unsure and for anything that needs design. Work you send back runs with the executor's own effort again."
)

EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")


def choose_effort(requested: str, *, card_effort: str, supported: bool) -> dict[str, Any] | None:
    """What a claim runs with, as stored on the attempt: `reasoning_effort`, or why the request was `not_applied`.
    None when the task asks for nothing or for what the card sets anyway."""
    if not requested or requested == card_effort:
        return None
    if card_effort not in EFFORTS:  # no ceiling known: the card leaves it to the CLI, or the CLI has no such setting
        return {"requested": requested, "not_applied": "no_card_effort"}
    if EFFORTS.index(requested) > EFFORTS.index(card_effort):
        return {"requested": requested, "not_applied": "above_card"}
    if not supported:
        return {"requested": requested, "not_applied": "worker_outdated"}
    return {"requested": requested, "reasoning_effort": requested}
