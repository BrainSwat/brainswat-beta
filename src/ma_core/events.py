"""Audit Event builder and daily-rolling JSONL ledger compliant with event-and-webhook.schema.json."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.schemas import validate_payload


def build_audit_event(
    *,
    event_type: str,
    severity: str,
    project_id: str,
    actor_kind: str,
    actor_id: str,
    summary: str,
    payload: dict[str, Any] | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
    attempt_no: int | None = None,
    links: dict[str, str] | None = None,
    event_id: str | None = None,
    validate: bool = True,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": event_id or f"evt-{uuid.uuid4().hex[:16]}",
        "occurred_at": utc_now_iso(),
        "event_type": event_type,
        "severity": severity,
        "project_id": project_id,
        "run_id": run_id,
        "task_id": task_id,
        "attempt_no": attempt_no,
        "actor": {"kind": actor_kind, "id": actor_id},
        "summary": summary[:500],
        "payload": payload or {},
    }
    if links:
        event["links"] = links
    if validate:
        validate_payload("event-and-webhook.schema.json", event)
    return event


class JsonlEventLedger:
    """Thread-safe append-only daily JSONL ledger per project_id."""

    def __init__(self, logs_dir: Path) -> None:
        self.logs_dir = logs_dir
        self._lock = threading.Lock()

    def append(self, event: dict[str, Any]) -> Path:
        project_id = event["project_id"]
        day_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        target_dir = self.logs_dir / project_id
        target_file = target_dir / f"events-{day_str}.jsonl"
        line = json.dumps(event, ensure_ascii=False) + "\n"
        with self._lock:
            target_dir.mkdir(parents=True, exist_ok=True)
            with target_file.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return target_file
