"""The TLS settings with which a Worker and a planner's MCP server call the Broker."""

from __future__ import annotations

import ssl
from functools import lru_cache

import httpx


@lru_cache(maxsize=1)
def broker_tls() -> ssl.SSLContext:
    """What httpx makes for each client with `trust_env=False`, made once: it reads the whole list of certificate
    authorities, also for an http address, and was the largest part of what an idle Worker cost.

    Only for clients with `trust_env=False`; another one follows SSL_CERT_FILE and SSL_CERT_DIR, and this does not.
    """
    return httpx.create_ssl_context(trust_env=False)
