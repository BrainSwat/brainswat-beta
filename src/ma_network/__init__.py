"""Tailscale Split-Tunnel compliance verification, ACL/routing generation, and TLS tooling.

Re-exports resolve lazily (PEP 562), as in ``ma_core``: the Broker and the Worker need only the doctor, not the
certificate library behind ``ma_network.acl_and_routing_gen``.
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS = {
    "NetworkHealthReport": "ma_network.tailscale_doctor",
    "TailscaleComplianceError": "ma_network.tailscale_doctor",
    "check_tailscale_health": "ma_network.tailscale_doctor",
    "generate_internal_ca_and_node_cert": "ma_network.acl_and_routing_gen",
    "generate_private_subnet_routing_rules": "ma_network.acl_and_routing_gen",
    "generate_tailscale_acl": "ma_network.acl_and_routing_gen",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'ma_network' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
