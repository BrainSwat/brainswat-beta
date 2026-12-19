"""Git host credentials (F67): one token per host, kept only in a file on the Broker host.

`<data-dir>/secrets/git-credentials.json` (mode 0600; on Windows an ACL for the current account) maps a host as it
appears in a git address (`github.com`, `git.example.com:8443`) to one entry:

    {"token": "...", "username": "x-access-token", "set_at": "...", "source": "operator",
     "expires_at": null, "refresh_token": null, "refresh_expires_at": null}

Nothing else stores a token: not SQLite, not a project's config, not an event. A caller that talks to a git host
reads the entry right before running git and hands it to git through the environment (`ma_git.upstream`).

`expires_at`, `refresh_token` and `refresh_expires_at` are for a login that issues expiring tokens: whoever renews
a token writes the new one with `set_host_credential` (the write replaces the entry atomically). This module never
contacts a host and never renews anything.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.secret_files import open_secret_file, protect_secret_acl


FILE_NAME = "git-credentials.json"
DEFAULT_USERNAME = "x-access-token"
_HOST = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?$")
_lock = threading.Lock()


class GitCredentialError(ValueError):
    """A host, user name or token that cannot be stored. The message never quotes the token."""


def normalize_host(host: str) -> str:
    cleaned = str(host or "").strip().lower()
    if not _HOST.fullmatch(cleaned):
        raise GitCredentialError("Expected a host name such as github.com, optionally with a port")
    return cleaned


def _check_secret(value: str, what: str) -> str:
    # git's credential protocol is line based: a line break in a value would inject another field.
    if not value or len(value) > 4096 or not value.isascii() or not value.isprintable() or value != value.strip():
        raise GitCredentialError(f"The {what} must be 1 to 4096 printable ASCII characters without spaces around it")
    return value


def _path(data_dir: Path) -> Path:
    return Path(data_dir) / "secrets" / FILE_NAME


def _read(data_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        loaded = json.loads(_path(data_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        # Never quote the file's content: it holds tokens.
        raise GitCredentialError(f"Cannot read the git credential file ({type(exc).__name__})") from None
    hosts = loaded.get("hosts") if isinstance(loaded, dict) else None
    return {h: e for h, e in (hosts or {}).items() if isinstance(e, dict) and isinstance(e.get("token"), str)}


def _write(data_dir: Path, hosts: dict[str, dict[str, Any]]) -> None:
    path = _path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        protect_secret_acl(path.parent, directory=True)
    else:
        os.chmod(path.parent, 0o700)
    staged = path.with_name(f"{FILE_NAME}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open_secret_file(staged, flags=os.O_TRUNC) as handle:
            json.dump({"hosts": hosts}, handle, indent=1, sort_keys=True)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def set_host_credential(
    data_dir: Path, host: str, token: str, *, username: str | None = None, source: str = "operator",
    expires_at: str | None = None, refresh_token: str | None = None, refresh_expires_at: str | None = None,
) -> dict[str, Any]:
    """Store or replace the host's entry; returns its public view (no token)."""
    host = normalize_host(host)
    entry = {
        "token": _check_secret(str(token or ""), "token"),
        "username": _check_secret(str(username or DEFAULT_USERNAME), "user name"),
        "set_at": utc_now_iso(), "source": str(source or "operator")[:40],
        "expires_at": expires_at,
        "refresh_token": _check_secret(refresh_token, "refresh token") if refresh_token else None,
        "refresh_expires_at": refresh_expires_at,
    }
    with _lock:
        hosts = _read(data_dir)
        hosts[host] = entry
        _write(data_dir, hosts)
    return _public(host, entry)


def remove_host_credential(data_dir: Path, host: str) -> bool:
    host = normalize_host(host)
    with _lock:
        hosts = _read(data_dir)
        if host not in hosts:
            return False
        del hosts[host]
        _write(data_dir, hosts)
    return True


def get_host_credential(data_dir: Path, host: str | None) -> dict[str, Any] | None:
    """The host's full entry, token included, for the code that is about to run git. Never return it to a client."""
    if not host:
        return None
    try:
        host = normalize_host(host)
    except GitCredentialError:
        return None
    with _lock:
        entry = _read(data_dir).get(host)
    return {"host": host, **entry} if entry else None


def _public(host: str, entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "host": host, "set": True, "username": entry.get("username") or DEFAULT_USERNAME,
        "set_at": entry.get("set_at"), "source": entry.get("source") or "operator",
        "expires_at": entry.get("expires_at"),
    }


def host_credential_status(data_dir: Path, host: str | None) -> dict[str, Any] | None:
    """Whether a token is stored for the host and since when; never the token."""
    entry = get_host_credential(data_dir, host)
    return _public(entry["host"], entry) if entry else None


def list_host_credentials(data_dir: Path) -> list[dict[str, Any]]:
    with _lock:
        hosts = _read(data_dir)
    return [_public(host, entry) for host, entry in sorted(hosts.items())]
