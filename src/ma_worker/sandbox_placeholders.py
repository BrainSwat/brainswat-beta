"""The empty files Claude Code's OS sandbox puts in the way of files a command may not create.

While a command runs, `.bashrc`, `.vscode`, `.claude/settings.json` and some twenty more exist in the working directory
as empty files that everyone may write (mode 0666). They go away with the command, but not when the run is killed, and
a stopped attempt's work is pushed: they must not end up in the project.
"""

from __future__ import annotations

import os
import stat
from contextlib import suppress
from pathlib import Path

from ma_git.worktree_manager import _git


def is_placeholder(path: Path) -> bool:
    if os.name == "nt" or not (path.name.startswith(".") or path.parent.name == ".claude"):
        return False
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == 0 and stat.S_IMODE(info.st_mode) == 0o666


def remove_placeholders(worktree: Path) -> None:
    """Delete the ones a killed run left behind; a file the project tracks stays."""
    found = []
    for directory in (worktree, worktree / ".claude"):
        with suppress(OSError):
            found += [path for path in directory.iterdir() if is_placeholder(path)]
    if not found:
        return
    names = [path.relative_to(worktree).as_posix() for path in found]
    listed = _git(worktree, "ls-files", "-z", "--", *names)
    if listed.returncode != 0:
        return
    tracked = set(listed.stdout.split("\0"))
    for path, name in zip(found, names):
        if name not in tracked:
            with suppress(OSError):
                path.unlink()
