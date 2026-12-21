"""Built-in integrations (F67): the services this Broker can be connected to, and what each one provides.

This is a fixed list in this file, not a plugin system: nothing is discovered or loaded from outside, and there is
no interface promise to third parties. Core code never names an integration; it asks for a capability:

    provider_for(config, "git_credentials", host="github.com")   # the integration, or None
    git_credentials(config, "github.com")                        # (username, token), or None
    git_login(config, "github.com")                              # whose login that is and its state; no token
    repositories(config)                                         # [{full_name, clone_url, ...}], [] when unavailable
    pull_request_api(config, "github.com")                       # the API address for pull requests, or None
    document_preview(config, data, "docx")                       # an office document as a PDF file, or None

A host is written as it appears in a git address and as `ma_git.upstream.normalize_upstream_url` returns it:
lower case, with the port when the address names one.

An integration the operator switched off keeps its saved login but provides nothing. `git_credentials` and
`repositories` may wait on the network (a token refresh, a listing): call them off the event loop and outside any
database transaction. The others read this machine's disk only.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ma_core import office_preview, phone_notify
from ma_git import github_auth

# The whole set. Core code asks for these by name; an integration provides zero or more.
#   git_credentials  a username and token for git over HTTPS on a host
#   repositories     the repositories the operator can create projects from
#   pull_requests    opening a pull request for a finished run on a host: the API address to open it at (the
#                    pull-request code reads the token through git_credentials)
#   document_preview an office document as PDF, made on this machine, for the file viewer
CAPABILITIES = ("git_credentials", "repositories", "pull_requests", "document_preview")
STATES = ("not_connected", "connecting", "connected", "needs_reconnect", "error")
SETTINGS_FILENAME = "integrations.json"


@dataclass(frozen=True)
class Integration:
    id: str
    name: str  # as the Broker's own (English) messages name it; Studio uses the keys below
    name_key: str  # Studio i18n keys
    description_key: str
    capabilities: frozenset[str]
    # Real state, read now from this machine alone: {"state": one of STATES, "account": str | None,
    # "since": when the account was connected (ISO time) | None, "reason": str | None, "message": str | None}
    status: Callable[[Any], dict[str, Any]]
    hosts: Callable[[Any], frozenset[str]] = lambda config: frozenset()  # the git hosts it speaks for
    git_credentials: Callable[[Any, str], tuple[str, str] | None] | None = None
    repositories: Callable[[Any], list[dict[str, Any]]] | None = None
    pull_requests: Callable[[Any, str], str] | None = None  # the API address pull requests on a host are opened at
    document_preview: Callable[[Any, bytes, str], Path] | None = None  # (document, file suffix) -> the PDF
    # The page where the operator lets the login reach more repositories; shown when it cannot reach one.
    access_url: Callable[[Any], str] | None = None
    on_disabled: Callable[[Any], None] | None = None  # stop what is under way; never deletes a saved login


# ------------------------------------------------------------------ GitHub

_GITHUB_STATES = {"pending": "connecting", "connected": "connected", "reconnect_needed": "needs_reconnect", "error": "error"}


def _github_status(config: Any) -> dict[str, Any]:
    raw = github_auth.connection_for(config).status()
    # A code that expired or was refused leaves nothing connected: "not connected", with what happened as the reason.
    return {
        "state": _GITHUB_STATES.get(raw["state"], "not_connected"),
        "account": raw["login"] if raw["state"] in ("connected", "reconnect_needed") else None,
        "since": raw["connected_at"] if raw["state"] in ("connected", "reconnect_needed") else None,
        "reason": raw["reason"],
        "message": raw["message"],
    }


def _github_hosts(config: Any) -> frozenset[str]:
    # With the port, when the address has one: the login's token goes to this host and port and to no other.
    try:
        parts = urlsplit(github_auth.connection_for(config).settings.web_url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return frozenset()
    if not host:
        return frozenset()
    host = f"[{host}]" if ":" in host else host
    return frozenset({f"{host}:{port}" if port is not None else host})


GITHUB = Integration(
    id="github",
    name="GitHub",
    name_key="integration.github.name",
    description_key="integration.github.description",
    capabilities=frozenset({"git_credentials", "repositories", "pull_requests"}),
    status=_github_status,
    hosts=_github_hosts,
    git_credentials=lambda config, host: github_auth.github_git_credentials(config),
    repositories=github_auth.github_repositories,
    pull_requests=lambda config, host: github_auth.connection_for(config).settings.api_url,
    access_url=lambda config: github_auth.connection_for(config).settings.install_url,
    # A login still waiting for its code would otherwise go on asking GitHub and save a token while off.
    on_disabled=lambda config: github_auth.connection_for(config).cancel_login() and None,
)

LIBREOFFICE = Integration(
    id="libreoffice",
    name="LibreOffice",
    name_key="integration.libreoffice.name",
    description_key="integration.libreoffice.description",
    capabilities=frozenset({"document_preview"}),
    status=office_preview.status,
    document_preview=office_preview.convert,
    on_disabled=office_preview.cancel_install,
)

# Sends for itself when something waits for the operator (ma_broker/scheduling/operator_notify.py): no capability.
PHONE_NOTIFY = Integration(
    id="phone_notify",
    name="Phone notifications",
    name_key="integration.phone_notify.name",
    description_key="integration.phone_notify.description",
    capabilities=frozenset(),
    status=phone_notify.status,
)

INTEGRATIONS: list[Integration] = [GITHUB, LIBREOFFICE, PHONE_NOTIFY]


def integration(integration_id: str) -> Integration | None:
    return next((item for item in INTEGRATIONS if item.id == integration_id), None)


# ---------------------------------------------------------------- on / off

_settings_lock = threading.Lock()


def _settings_path(config: Any) -> Path:
    return Path(getattr(config, "data_dir", config)) / SETTINGS_FILENAME


def _read_settings(config: Any) -> dict[str, Any]:
    try:
        data = json.loads(_settings_path(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_enabled(config: Any, integration_id: str) -> bool:
    """On unless the operator switched it off."""
    entry = _read_settings(config).get(integration_id)
    return not (isinstance(entry, dict) and entry.get("enabled") is False)


def set_enabled(config: Any, integration_id: str, enabled: bool) -> None:
    """Persist the switch in ``<data-dir>/integrations.json``. Switching off deletes nothing."""
    item = integration(integration_id)
    if item is None:
        raise KeyError(integration_id)
    path = _settings_path(config)
    with _settings_lock:
        settings = _read_settings(config)
        settings[integration_id] = {"enabled": bool(enabled)}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(settings, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    if not enabled and item.on_disabled is not None:
        item.on_disabled(config)


# ------------------------------------------------------------ for core code

def list_integrations(config: Any) -> list[dict[str, Any]]:
    """What Studio's Integrations page shows: every built-in integration with its switch and its real state."""
    return [
        {
            "id": item.id,
            "name_key": item.name_key,
            "description_key": item.description_key,
            "enabled": is_enabled(config, item.id),
            "status": item.status(config),
            "capabilities": sorted(item.capabilities),
            "git_hosts": sorted(item.hosts(config)),  # the git hosts its login is used for when it is on and connected
        }
        for item in INTEGRATIONS
    ]


def provider_for(config: Any, capability: str, host: str | None = None) -> Integration | None:
    """The switched-on, connected integration that provides ``capability`` (for ``host``, when given), or None."""
    if capability not in CAPABILITIES:
        raise ValueError(f"Unknown capability: {capability}")
    for item in INTEGRATIONS:
        if capability not in item.capabilities or not is_enabled(config, item.id):
            continue
        if host is not None and host.lower() not in item.hosts(config):
            continue
        if item.status(config)["state"] == "connected":
            return item
    return None


def git_credentials(config: Any, host: str) -> tuple[str, str] | None:
    """(username, token) for git over HTTPS on ``host``, or None when no switched-on integration is connected to it.
    May refresh the token over the network first."""
    provider = provider_for(config, "git_credentials", host)
    return provider.git_credentials(config, host) if provider and provider.git_credentials else None


def git_login(config: Any, host: str | None) -> dict[str, Any] | None:
    """The login a switched-on integration has for git on ``host``, connected or not: ``{"integration", "name",
    "state", "account", "since", "reason", "message", "access_url"}``. None when no switched-on integration speaks
    for the host. Reads this machine's disk only and never holds a token: this is what Studio may show, and what
    tells a refused git call apart ("this login cannot reach the repository", "connect again")."""
    if not host:
        return None
    for item in INTEGRATIONS:
        if "git_credentials" not in item.capabilities or not is_enabled(config, item.id):
            continue
        if host.lower() not in item.hosts(config):
            continue
        status = item.status(config)
        return {
            "integration": item.id, "name": item.name,
            **{key: status.get(key) for key in ("state", "account", "since", "reason", "message")},
            "access_url": item.access_url(config) if item.access_url else None,
        }
    return None


def pull_request_api(config: Any, host: str | None) -> str | None:
    """The API address pull requests on ``host`` are opened at, when a switched-on, connected integration opens
    them there; else None."""
    provider = provider_for(config, "pull_requests", host) if host else None
    return provider.pull_requests(config, host) if provider and provider.pull_requests else None


def document_preview(config: Any, document: bytes, suffix: str) -> Path | None:
    """An office document as a PDF file, or None when no switched-on integration can make one now. Takes seconds the
    first time; raises `office_preview.OfficeError` when the document cannot be converted."""
    provider = provider_for(config, "document_preview")
    return provider.document_preview(config, document, suffix) if provider and provider.document_preview else None


def repositories(config: Any) -> list[dict[str, Any]]:
    """Repositories the operator can create projects from, each with ``integration`` (its id); [] when no
    integration provides them now. May raise the provider's own error when its service cannot be reached."""
    provider = provider_for(config, "repositories")
    if provider is None or provider.repositories is None:
        return []
    return [{**repo, "integration": provider.id} for repo in provider.repositories(config)]
