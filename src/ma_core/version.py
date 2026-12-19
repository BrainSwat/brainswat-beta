"""Package version and build identity (B82).

Both come from the installed package only: the distribution metadata and the `_build_info` module written at build
time. Nothing here reads the source checkout or its git directory; an unknown value is `None`.
"""

from __future__ import annotations

import importlib
from importlib.metadata import PackageNotFoundError, version

DISTRIBUTION = "brainswat"


def package_version() -> str | None:
    """The installed `brainswat` version, or None when running from an uninstalled source tree."""
    try:
        return version(DISTRIBUTION) or None
    except PackageNotFoundError:
        return None


def build_id() -> str | None:
    """The git commit the installed package was built from, or None when the build did not record one."""
    try:
        module = importlib.import_module("ma_core._build_info")
    except ImportError:
        return None
    value = getattr(module, "BUILD_COMMIT", None)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:64]  # worker-profile.schema.json bounds worker_build


def version_status(node_version: str | None, node_build: str | None, *,
                   reference_version: str | None, reference_build: str | None) -> str:
    """Compare a Worker's version and build with the Broker's: `unknown`, `outdated` or `current`.

    A Worker that reports no version is `unknown` (an older Worker). It is `outdated` when the Broker knows its own
    version and it differs, or when both builds are known and differ (a dev build and a release share a version).
    """
    if not node_version:
        return "unknown"
    if reference_version and node_version != reference_version:
        return "outdated"
    if reference_build and node_build and node_build != reference_build:
        return "outdated"
    return "current"
