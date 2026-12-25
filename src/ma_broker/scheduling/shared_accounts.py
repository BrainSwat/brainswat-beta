"""B76: executors the operator marked with the same account label share one subscription, so they share its quota.

Each executor is probed on its own, on its own machine and at its own time. For the windows both report, the latest
reading is the true one for all of them.
"""

from __future__ import annotations

from typing import Any

from ma_broker.scheduling.common import _parse_utc_dt


def _observed(account: dict[str, Any]) -> float:
    parsed = _parse_utc_dt(account.get("observed_at") or account.get("checked_at"))
    return parsed.timestamp() if parsed is not None else 0.0


def _key(window: dict[str, Any]) -> tuple[str, str]:
    return str(window.get("group") or ""), str(window.get("name") or "")


def merge_shared_accounts(
    executors: dict[tuple[str, str], dict[str, Any]], labels: dict[tuple[str, str], str],
) -> dict[tuple[str, str], dict[str, Any]]:
    """For executors that share an account: `{(node, agent): {"account", "shares_account_with"}}`, others left out."""
    groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for key, executor in executors.items():
        if labels.get(key):
            groups.setdefault((str(executor.get("executor_type")), labels[key]), []).append(key)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        latest: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        balance: dict[str, Any] | None = None  # `read_at` is always whole seconds in UTC, so text compares as time
        for member in members:
            account = executors[member].get("account") or {}
            if account.get("balance") and account["balance"]["read_at"] > (balance or {}).get("read_at", ""):
                balance = account["balance"]
            for window in account.get("windows") or []:
                if _key(window) not in latest or _observed(account) > latest[_key(window)][0]:
                    latest[_key(window)] = (_observed(account), window)
        for member in members:
            entry: dict[str, Any] = {
                "shares_account_with": sorted({agent for _, agent in members} - {member[1]}),
            }
            account = executors[member].get("account")
            if account and (account.get("windows") or account.get("balance")):
                # Only windows this executor has itself: another model group's quota is not what it runs on.
                entry["account"] = {**account, "windows": [latest[_key(w)][1] for w in account["windows"]]}
                if account.get("balance"):
                    entry["account"]["balance"] = balance
            if entry["shares_account_with"]:
                out[member] = entry
    return out
