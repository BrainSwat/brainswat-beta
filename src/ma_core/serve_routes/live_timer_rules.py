"""F49: `/api/live` routes for a project's timer rules (`ma_broker/scheduling/timer_rules.py`).

Operator only: these are Studio routes behind the serve middleware, and no Brain RPC route or MCP tool reaches
timer rules, so only the operator can create, change, switch on or fire a rule (and so choose its autonomy level).

- `GET  /api/live/projects/{id}/timer-rules`: the rules, each with its next fire time and latest fires, and the zone.
- `POST /api/live/projects/{id}/timer-rules`: create one.
- `PATCH /api/live/timer-rules/{rule_id}`, `DELETE ...`, `POST .../enable`, `POST .../disable`.
- `POST /api/live/timer-rules/{rule_id}/run-now`: fire now as a slot of its own (same checks as a scheduled fire).
- `POST /api/live/timer-rules/{rule_id}/fires/{fire_id}/dismiss`: take a blocked fire out of the inbox.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, StrictStr

from ma_broker.scheduler import BrokerScheduler, PolicyViolationError, StateConflictError
from ma_core.serve_routes._support import _publish_canvas_policies
from ma_studio.models import StudioStore


class CreateTimerRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: StrictStr
    schedule: dict[str, Any]
    goal: StrictStr
    autonomy: StrictStr = "suggest"
    failure_limit: StrictInt = 3
    enabled: StrictBool = True


class UpdateTimerRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: StrictStr | None = None
    schedule: dict[str, Any] | None = None
    goal: StrictStr | None = None
    autonomy: StrictStr | None = None
    failure_limit: StrictInt | None = None


@contextmanager
def _http_errors() -> Iterator[None]:
    try:
        yield
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StateConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PolicyViolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def register_live_timer_rule_routes(app: FastAPI, *, store: StudioStore, sched: BrokerScheduler) -> None:
    # A rule's run follows the current canvas topology, as a run started with 开工 does (`live_conversations`).
    sched.timer_rule_before_start = lambda project_id: _publish_canvas_policies(
        store.get_state(), sched, only_project_id=project_id,
    )

    @app.get("/api/live/projects/{project_id}/timer-rules")
    async def live_list_timer_rules(project_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        with _http_errors():
            return sched.list_timer_rules(project_id)

    @app.post("/api/live/projects/{project_id}/timer-rules")
    async def live_create_timer_rule(project_id: str, body: CreateTimerRuleRequest) -> dict[str, Any]:
        with _http_errors():
            return sched.create_timer_rule(project_id=project_id, **body.model_dump())

    @app.patch("/api/live/timer-rules/{rule_id}")
    async def live_update_timer_rule(rule_id: str, body: UpdateTimerRuleRequest) -> dict[str, Any]:
        with _http_errors():
            return sched.update_timer_rule(rule_id, **body.model_dump(exclude_none=True))

    @app.post("/api/live/timer-rules/{rule_id}/enable")
    async def live_enable_timer_rule(rule_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.set_timer_rule_enabled(rule_id, True)

    @app.post("/api/live/timer-rules/{rule_id}/disable")
    async def live_disable_timer_rule(rule_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.set_timer_rule_enabled(rule_id, False)

    @app.delete("/api/live/timer-rules/{rule_id}")
    async def live_delete_timer_rule(rule_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.delete_timer_rule(rule_id)

    @app.post("/api/live/timer-rules/{rule_id}/run-now")
    async def live_run_timer_rule_now(rule_id: str) -> dict[str, Any]:
        """Fire the rule now. Answers once the fire is decided: `fire.outcome` is `started` (with the conversation
        and run), a `skipped_*` reason, `sync_blocked`, `no_brain` or `error`."""
        with _http_errors():
            fire = await sched.fire_timer_rule(rule_id)
            return {"fire": fire, "rule": sched.get_timer_rule(rule_id)}

    @app.post("/api/live/timer-rules/{rule_id}/fires/{fire_id}/dismiss")
    async def live_dismiss_timer_rule_fire(rule_id: str, fire_id: str) -> dict[str, Any]:
        with _http_errors():
            return sched.dismiss_timer_rule_fire(rule_id, fire_id)
