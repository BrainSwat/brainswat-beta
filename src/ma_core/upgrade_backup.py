"""Copy the database and the Studio state before a new build opens them for the first time."""

from __future__ import annotations

import re
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from ma_core import version

KEEP = 3
STAMP = "last_build"


def current_build() -> str | None:
    parts = [part for part in (version.package_version(), version.build_id()) if part]
    return "+".join(parts) or None


def backup_before_upgrade(data_dir: Path, build: str | None) -> Path | None:
    """The backup's directory, or None when the data was last opened by this same build or there is no data.

    The stamp is written only after the copy succeeded, so a failed backup is tried again at the next start.
    """
    if build is None:  # a source checkout: every start would look like an upgrade, or none would
        return None
    root = data_dir / "backups"
    stamp = root / STAMP
    database = data_dir / "broker.db"
    previous = stamp.read_text(encoding="utf-8").strip() if stamp.exists() else None
    if previous == build:
        return None
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = None
    if database.exists():
        label = re.sub(r"[^A-Za-z0-9.+-]", "_", previous or "unknown")[:40]
        target = root / f"{time.strftime('%Y%m%d-%H%M%S')}-from-{label}"
        partial = root / f".partial-{target.name}"
        shutil.rmtree(partial, ignore_errors=True)
        partial.mkdir(mode=0o700)
        try:
            # SQLite's own backup: a plain file copy would miss what is still in the write-ahead log.
            with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(partial / "broker.db")) as copy:
                source.backup(copy)
            state = data_dir / "studio_state.json"
            if state.exists():
                shutil.copy2(state, partial / state.name)
            partial.rename(target)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        backups = [path for path in root.glob("*-from-*") if path.is_dir() and not path.name.startswith(".")]
        for old in sorted(backups, key=lambda path: path.stat().st_mtime_ns)[:-KEEP]:
            shutil.rmtree(old, ignore_errors=True)
    stamp.write_text(build + "\n", encoding="utf-8")
    return target
