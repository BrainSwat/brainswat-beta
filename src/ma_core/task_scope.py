"""Repository-relative glob matching for task change scopes."""

from __future__ import annotations

import re
from fnmatch import fnmatchcase


def _parts(path: str) -> list[str]:
    return [part for part in path.split("/") if part not in ("", ".")]


def _pattern_parts(pattern: str) -> list[str]:
    return _parts(pattern + "**" if pattern.endswith("/") else pattern)


def scope_matches(path: str, pattern: str) -> bool:
    """Match path components case-sensitively; a ** component spans zero or more."""
    parts = _parts(path)
    positions = {0}
    for component in _pattern_parts(pattern):
        if component == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {
                pos + 1 for pos in positions if pos < len(parts) and fnmatchcase(parts[pos], component)
            }
        if not positions:
            return False
    return len(parts) in positions


def overlapping_patterns(paths: list[str], other_paths: list[str]) -> list[str]:
    """Return one witness pair based on the literal prefixes, or an empty list."""
    prefixes = [(pattern, _literal_prefix(pattern)) for pattern in other_paths]
    for pattern in paths:
        prefix = _literal_prefix(pattern)
        for other, other_prefix in prefixes:
            if prefix.startswith(other_prefix) or other_prefix.startswith(prefix):
                return [pattern, other]
    return []


def _literal_prefix(pattern: str) -> str:
    return re.split(r"[*?\[]", "/".join(_pattern_parts(pattern)), maxsplit=1)[0]
