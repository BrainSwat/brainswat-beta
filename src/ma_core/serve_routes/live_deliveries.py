"""Delivering a several-source project (`scheduling/deliveries.py`). What it would do now is the project's delivery plan
(`GET /api/live/projects/{id}/delivery`, kind `several`).

- `POST /api/live/projects/{id}/deliveries` `{idempotency_key}` -> `{delivery}`: starts it and returns at once; the same
  key is always the same delivery.
- `GET .../deliveries/{delivery_id}` -> `{delivery}`: its state, and that of each source, in words.
- `POST .../{delivery_id}/retry`: delivers what is missing of a PARTIAL one. `POST .../{delivery_id}/cancel`: ends an
  open one; what was sent stays.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Response

from ma_broker.scheduler import BrokerScheduler, StateConflictError


@contextmanager
def _in_words() -> Iterator[None]:
    try:
        yield
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StateConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def register_live_delivery_routes(app: FastAPI, *, sched: BrokerScheduler) -> None:
    under_way: set[asyncio.Task[None]] = set()

    def go_on() -> None:
        """Take the next step now instead of at the Broker's next pass."""
        task = asyncio.create_task(sched.advance_deliveries())
        under_way.add(task)
        task.add_done_callback(under_way.discard)

    @app.post("/api/live/projects/{project_id}/deliveries")
    async def live_start_delivery(project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        with _in_words():
            delivery = await sched.request_delivery(project_id, body.get("idempotency_key"))
        go_on()
        return {"delivery": delivery}

    @app.get("/api/live/projects/{project_id}/deliveries/{delivery_id}")
    async def live_get_delivery(project_id: str, delivery_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        with _in_words():
            return {"delivery": sched.get_delivery(project_id, delivery_id)}

    @app.post("/api/live/projects/{project_id}/deliveries/{delivery_id}/retry")
    async def live_retry_delivery(project_id: str, delivery_id: str) -> dict[str, Any]:
        with _in_words():
            delivery = sched.retry_delivery(project_id, delivery_id)
        go_on()
        return {"delivery": delivery}

    @app.post("/api/live/projects/{project_id}/deliveries/{delivery_id}/cancel")
    async def live_cancel_delivery(project_id: str, delivery_id: str) -> dict[str, Any]:
        with _in_words():
            delivery = sched.cancel_delivery(project_id, delivery_id)
        go_on()
        return {"delivery": delivery}
