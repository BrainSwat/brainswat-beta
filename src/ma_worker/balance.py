"""What is left on an account that is paid by use, where a subscription has a quota. DeepSeek is the only one so far.

Two ways to read it. DeepSeek Harness is asked itself (`adapters/dsh_adapter.py`, `dsh_balance.mjs`), so its key or
sign-in stays inside it. Claude Code has no such question, so for a Claude Code that is pointed at DeepSeek the Worker
asks DeepSeek's documented `GET /user/balance` with the key the CLI uses, read from its settings for this one request.

A key goes to the address below and to no other: not to another provider, a proxy service or a custom address, and not
along a redirect. It is never logged or reported, and an error here says nothing about what was sent or answered.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import urllib.request
from collections.abc import Awaitable, Callable, Iterable
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ma_core.config import utc_now_iso
from ma_worker.claude_provider import NoRedirect, provider_env

if TYPE_CHECKING:
    from ma_worker.adapters.account import Balance  # the adapters import this module

# The only hosts asked, one per kind of sign-in. No setting changes them; tests put a stand-in here.
API_ORIGIN = "https://api.deepseek.com"
PLATFORM_ORIGIN = "https://platform.deepseek.com"
REQUEST_TIMEOUT_SEC = 8.0
# Below this an account counts as low: a few more tasks, and time to top it up before one of them stops halfway.
LOW = {"CNY": Decimal(10), "USD": Decimal("1.5")}
_MAX_ANSWER = 65_536
_CENT = Decimal("0.01")


class BalanceUnread(Exception):
    """The balance could not be read this time. It carries no detail: the last reading stays, with its time."""


def balance_from(entries: Iterable[tuple[Any, Any]], available: bool | None = None) -> Balance:
    """A balance out of (currency, amount) pairs; several pairs of one currency are added up. `available` is the
    provider's own word on whether it still answers requests; without one, any money left counts."""
    totals: dict[str, Decimal] = {}
    for currency, amount in entries:
        try:
            value = Decimal(str(amount).strip())
        except InvalidOperation:
            raise BalanceUnread from None
        if currency not in LOW or not value.is_finite() or abs(value) >= Decimal(10) ** 12:
            raise BalanceUnread
        totals[currency] = totals.get(currency, Decimal(0)) + value
    if available is None:
        available = any(value > 0 for value in totals.values())
    elif available and not totals:
        raise BalanceUnread
    enough = any(value >= LOW[currency] for currency, value in totals.items())
    # The one with the most left comes first: it is what the card shows. Rounded down, never up.
    ordered = sorted(totals.items(), key=lambda item: item[1] / LOW[item[0]], reverse=True)
    return {
        "amounts": [
            {"currency": currency, "amount": str(value.quantize(_CENT, ROUND_FLOOR))} for currency, value in ordered
        ],
        "state": "empty" if not available else "ok" if enough else "low",
        "read_at": utc_now_iso(),
    }


def same_origin(url: str, origin: str) -> bool:
    try:
        ours, theirs = urlsplit(url.strip()), urlsplit(origin)
        ports = [part.port or {"https": 443, "http": 80}.get(part.scheme) for part in (ours, theirs)]
    except ValueError:
        return False
    return (
        (ours.scheme, ours.hostname, ports[0]) == (theirs.scheme, theirs.hostname, ports[1])
        and ours.username is None and ours.password is None
    )


def claude_code_key() -> str:
    """The key with which this computer's Claude Code talks to DeepSeek itself; "" when it talks to anybody else."""
    env = {**os.environ, **provider_env()}
    if not same_origin(env.get("ANTHROPIC_BASE_URL") or "", API_ORIGIN):
        return ""
    return (env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or "").strip()


def read_key_balance(key: str) -> Balance:
    """Ask DeepSeek for the balance behind an API key (blocking). Raises `BalanceUnread` for everything but an answer."""
    try:
        request = urllib.request.Request(f"{API_ORIGIN}/user/balance", headers={
            "Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": "BrainSwat",
        })
        with urllib.request.build_opener(NoRedirect).open(request, timeout=REQUEST_TIMEOUT_SEC) as answer:
            said = json.loads(answer.read(_MAX_ANSWER))
        available = said["is_available"]
        entries = [(item["currency"], item["total_balance"]) for item in said["balance_infos"]]
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        raise BalanceUnread from None  # `from None`: an error of the request may quote its headers
    if not isinstance(available, bool):
        raise BalanceUnread
    return balance_from(entries, available)


class LastBalance:
    """The last reading of one agent. A reading that fails keeps it; another sign-in or none drops it."""

    def __init__(self) -> None:
        self._value: Balance | None = None
        self._whose: object = None

    async def read(self, whose: object, ask: Callable[[], Awaitable[Balance | None]]) -> Balance | None:
        """`whose` stands for the sign-in, None for no such account; `ask` answers None when nothing applies."""
        if whose is None or whose != self._whose:
            self._value, self._whose = None, whose
        if whose is not None:
            try:
                self._value = await asyncio.wait_for(ask(), timeout=45)
            except (BalanceUnread, TimeoutError):
                pass
        return self._value
