"""B87 ⑥: test counts from a verification check's output, and a warning when the skipped count jumps.

A Harness that lacks a tool (an old Node, a missing CLI) still passes while whole groups of tests skip themselves.
The report format stays as it is: the counts are read from pytest's final summary line in `output_tail`, and the
comparison with the last accepted task is made when a report is read, so nothing new is stored and older Workers work.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_SUMMARY = re.compile(r"^(?:\d+ [a-z]+(?:, )?)+ in \d+(?:\.\d+)?s\b|^no tests ran in \d+(?:\.\d+)?s\b")
_COUNT = re.compile(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?|rerun)\b")
_KEYS = {"error": "errors", "errors": "errors", "warning": "warnings", "warnings": "warnings"}
COUNT_KEYS = ("passed", "failed", "skipped", "errors", "xfailed", "xpassed", "deselected", "warnings", "rerun")

# A jump is worth a warning when at least this many more tests skipped and the count at least doubled.
SKIP_JUMP_MIN = 5
SKIP_JUMP_FACTOR = 2


def parse_pytest_counts(output: Any) -> dict[str, int] | None:
    """Counts from the last pytest summary line in `output` (`-q`, `=== ... ===` and xdist forms), else None."""
    if not isinstance(output, str) or not output:
        return None
    for raw in reversed(_ANSI.sub("", output).splitlines()):
        line = raw.strip().strip("=").strip()
        if not _SUMMARY.match(line):
            continue
        counts = dict.fromkeys(COUNT_KEYS, 0)
        for number, word in _COUNT.findall(line.split(" in ", 1)[0]):
            counts[_KEYS.get(word, word)] += int(number)
        return counts
    return None


def skip_jump_warnings(
    report: dict[str, Any], previous: Iterable[tuple[str, dict[str, Any]]],
) -> list[str]:
    """Warnings for checks whose skipped count jumped against the most recent accepted report with that check.

    `previous` yields (task_id, report) of accepted tasks, most recent first.
    """
    current = {
        str(check.get("name")): counts
        for check in report.get("verification_results") or []
        if (counts := parse_pytest_counts(check.get("output_tail"))) is not None
    }
    if not current:
        return []
    baseline: dict[str, tuple[str, int]] = {}
    for task_id, earlier in previous:
        for check in earlier.get("verification_results") or []:
            name = str(check.get("name"))
            if name not in current or name in baseline:
                continue
            counts = parse_pytest_counts(check.get("output_tail"))
            if counts is not None:
                baseline[name] = (task_id, counts["skipped"])
        if len(baseline) == len(current):
            break
    where = report.get("agent_id") or "this executor"
    warnings = []
    for name, counts in current.items():
        if name not in baseline:
            continue
        task_id, before = baseline[name]
        now = counts["skipped"]
        if now - before >= SKIP_JUMP_MIN and now >= SKIP_JUMP_FACTOR * before:
            warnings.append(
                f"{name}: skipped {before} -> {now} (last accepted: {task_id}); a tool may be missing on {where}"
            )
    return warnings
