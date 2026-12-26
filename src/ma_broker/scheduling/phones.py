"""The phones that may open the workbench over Tailscale (F88, `ma_core/phone_gate.py`).

A phone holds random bytes in a cookie; here is only their hash, with the Tailscale device it was given to: from any other
device it opens nothing. One phone may have several, one for each browser on it.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from ma_core.config import utc_now_iso

PHONE_DAYS = 90
PER_PHONE = 5


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", "replace")).hexdigest()


def _oldest() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=PHONE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")


class PhonesMixin:
    def add_phone(self, stable_id: str, name: str) -> str:
        """The secret for its cookie, which is nowhere else."""
        secret, now = secrets.token_urlsafe(32), utc_now_iso()
        with self.storage.transaction() as conn:
            conn.execute("DELETE FROM phones WHERE added_at < ?", (_oldest(),))
            conn.execute(
                "INSERT INTO phones (credential_hash, stable_id, name, added_at, last_seen_at) VALUES (?, ?, ?, ?, ?)",
                (_hash(secret), stable_id, name, now, now),
            )
            conn.execute(
                "DELETE FROM phones WHERE stable_id = ? AND rowid NOT IN"
                " (SELECT rowid FROM phones WHERE stable_id = ? ORDER BY rowid DESC LIMIT ?)", (stable_id, stable_id, PER_PHONE),
            )
        return secret

    def is_phone(self, secret: str, stable_id: str) -> bool:
        return self.storage.query_one(
            "SELECT 1 FROM phones WHERE credential_hash = ? AND stable_id = ? AND added_at >= ?",
            (_hash(secret), stable_id, _oldest()),
        ) is not None

    def saw_phone(self, stable_id: str, name: str) -> None:
        with self.storage.transaction() as conn:
            conn.execute("UPDATE phones SET last_seen_at = ?, name = ? WHERE stable_id = ?", (utc_now_iso(), name, stable_id))

    def list_phones(self) -> list[dict[str, Any]]:
        return self.storage.query_all(
            "SELECT stable_id AS id, MAX(name) AS name, MIN(added_at) AS added_at, MAX(last_seen_at) AS last_seen_at"
            " FROM phones WHERE added_at >= ? GROUP BY stable_id ORDER BY added_at, stable_id", (_oldest(),),
        )

    def remove_phone(self, stable_id: str) -> bool:
        with self.storage.transaction() as conn:
            return conn.execute("DELETE FROM phones WHERE stable_id = ?", (stable_id,)).rowcount > 0
