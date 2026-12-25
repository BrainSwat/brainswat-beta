"""`/api/live/app`: what the window around the workbench (`ma_core/desktop.py`) asks this server."""

from __future__ import annotations

import asyncio
import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from ma_broker.scheduler import BrokerScheduler
from ma_core.desktop import INSTANCE_ENV, NEWS_WAIT_SEC, windows_shows_none
from ma_core.messages import LANG_HEADER, current_lang

SETTLE_SEC = 3.0  # what happens together becomes one notification, and a busy server does not look more often than this


class Switch(BaseModel):
    on: bool


class NewsRequest(BaseModel):
    instance: str
    lang: str = "en"


def register_live_app_routes(app: FastAPI, *, sched: BrokerScheduler) -> None:
    def state() -> dict[str, Any]:
        joined = getattr(app.state, "joined", None)  # the computers this one works for (`ma_core/joined.py`)
        landing = app.state.land_jobs.running() + app.state.upstream_jobs.running()
        work = sched.work_under_way()
        work["other"] += landing
        for kind, count in (joined.work() if joined is not None else {}).items():
            work[kind] += count
        busy = bool(work["busy"] or work["tasks"] or work["planning"] or work["other"])
        return {"instance": os.environ.get(INSTANCE_ENV), **work, "busy": busy}

    def notifications() -> dict[str, bool] | None:
        """None: this server belongs to no Windows application. `blocked`: Windows itself is set to show none."""
        if not os.environ.get(INSTANCE_ENV):
            return None
        return {"on": sched.desktop_notifications_on(), "blocked": windows_shows_none()}

    @app.get("/api/live/app")
    async def live_app_state(request: Request) -> dict[str, Any]:
        """Which start of the application this is (another server may answer on the same port), and what it is doing.
        `port` and `data_dir` are what a command that starts it otherwise has to repeat."""
        return {**state(), "port": request.url.port or 80, "data_dir": str(sched.config.data_dir.resolve())}

    @app.post("/api/live/app/winding-down")
    async def live_app_wind_down(body: Switch) -> dict[str, Any]:
        sched.wind_down(body.on)
        if (joined := getattr(app.state, "joined", None)) is not None:
            joined.hold(body.on)
        return state()

    @app.get("/api/live/app/notifications")
    async def live_app_notifications(request: Request) -> dict[str, Any]:
        """Read by every page when it opens and when its language changes, which the notifications follow."""
        if os.environ.get(INSTANCE_ENV) and request.headers.get(LANG_HEADER):
            await asyncio.to_thread(sched.set_desktop_language, current_lang())
        return {"notifications": notifications()}

    @app.post("/api/live/app/notifications")
    async def live_app_set_notifications(body: Switch) -> dict[str, Any]:
        await asyncio.to_thread(sched.set_desktop_notifications, body.on)
        return {"notifications": notifications()}

    @app.post("/api/live/app/news")
    async def live_app_news(body: NewsRequest, request: Request) -> dict[str, Any]:
        """What to tell the operator, once there is something; else nothing after `NEWS_WAIT_SEC`. What is handed over
        counts as told, so only the application this server belongs to gets it."""
        if body.instance != os.environ.get(INSTANCE_ENV):
            raise HTTPException(status_code=409, detail="This server belongs to another application")
        ends = asyncio.get_running_loop().time() + NEWS_WAIT_SEC
        events = sched.subscribe_events()  # before looking, so that nothing is missed in between
        try:
            while not await request.is_disconnected():
                if news := await asyncio.to_thread(sched.desktop_news, body.lang):
                    return {"news": news}
                try:
                    # An agent at work reports its progress all the time; that is never news.
                    while (await asyncio.wait_for(events.get(), ends - asyncio.get_running_loop().time()))["event_type"] == "task.progress":
                        pass
                except asyncio.TimeoutError:
                    break
                await asyncio.sleep(SETTLE_SEC)
                while not events.empty():
                    events.get_nowait()
        finally:
            sched.unsubscribe_events(events)
        return {"news": None}
