"""Shared infrastructure, config, schema validation, security, and audit events.

Re-exports resolve lazily (PEP 562) so stdlib-only submodules such as ``ma_core.config``, ``ma_core.security``
and ``ma_core.operator_auth`` can be imported without the third-party deps of ``ma_core.schemas`` (jsonschema).
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS = {
    "BrokerConfig": "ma_core.config",
    "WorkerConfig": "ma_core.config",
    "default_local_root": "ma_core.config",
    "utc_now_iso": "ma_core.config",
    "JsonlEventLedger": "ma_core.events",
    "build_audit_event": "ma_core.events",
    "SchemaValidationError": "ma_core.schemas",
    "load_schema": "ma_core.schemas",
    "validate_payload": "ma_core.schemas",
    "SecretResolutionError": "ma_core.security",
    "hmac_body_digest": "ma_core.security",
    "redact_secrets": "ma_core.security",
    "resolve_secret_ref": "ma_core.security",
    "sign_hmac_headers": "ma_core.security",
    "verify_hmac_headers": "ma_core.security",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'ma_core' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
