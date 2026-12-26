"""`<data-dir>/tailnet.json`: whether pairing over Tailscale and the workbench on a phone are switched on, and the random ID by which another BrainSwat
knows this one again; and what is saved of the computers joined before. None of it is a secret. Loaded at every start,
so it imports nothing else of the feature."""

from __future__ import annotations

import json
import re
import secrets
import threading
from pathlib import Path
from typing import Any

INSTANCE_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
_JOINED_FOLDER = re.compile(r"[0-9a-f]{8}")
_lock = threading.Lock()


def _path(config: Any) -> Path:
    return Path(config.data_dir) / "tailnet.json"


def _read(config: Any) -> dict[str, Any]:
    try:
        found = json.loads(_path(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _write(config: Any, settings: dict[str, Any]) -> None:
    path = _path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    temporary.replace(path)


def enabled(config: Any) -> bool:
    return _read(config).get("enabled") is True


def set_enabled(config: Any, on: bool) -> None:
    with _lock:
        _write(config, {**_read(config), "enabled": on})


def phones_enabled(config: Any) -> bool:
    return _read(config).get("phones") is True


def set_phones_enabled(config: Any, on: bool) -> None:
    with _lock:
        _write(config, {**_read(config), "phones": on})


def instance_id(config: Any) -> str:
    """This BrainSwat's ID, made the first time it is asked for."""
    with _lock:
        settings = _read(config)
        found = settings.get("instance_id")
        if not (isinstance(found, str) and INSTANCE_ID.fullmatch(found)):
            found = secrets.token_hex(16)
            _write(config, {**settings, "instance_id": found})
        return found


def saved_hosts(config: Any) -> list[dict[str, str]]:
    """The computers this one has joined, as `ma_core/joined.py` keeps them in `joined/<folder>/host.json`. `state` is
    there only for `leaving` and `removed`, which outlast a restart."""
    root = Path(config.data_dir) / "joined"
    try:
        folders = [f for f in root.iterdir() if _JOINED_FOLDER.fullmatch(f.name) and not f.is_symlink()]
    except OSError:
        return []
    hosts = []
    for folder in folders:
        try:
            kept = json.loads((folder / "host.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(kept, dict) and isinstance(kept.get("instance_id"), str):
            hosts.append({key: value for key, value in kept.items() if isinstance(value, str)})
    return sorted(hosts, key=lambda host: (host.get("joined_at", ""), host["instance_id"]))
