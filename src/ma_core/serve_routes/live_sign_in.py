"""Signing in the agents' CLIs of this computer from the workbench (`ma_worker/sign_in.py`).

- `GET  /api/live/sign-in`: how each CLI signs in, and how a sign-in under way is getting on.
- `POST /api/live/sign-in/{cli}`: start one, on its web page or in a terminal window.
- `POST /api/live/sign-in/{cli}/page`: open the page once more.
- `POST /api/live/sign-in/{cli}/cancel`: stop it.

A request names a CLI of a fixed list and nothing else: no command, path or address. It starts a program on this
computer that opens a page in its browser, so it takes a click in a browser on this computer.
"""

from __future__ import annotations

from typing import Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, StrictBool

from ma_broker.scheduler import BrokerScheduler
from ma_core.config import BrokerConfig
from ma_core.messages import tr
from ma_core.operator_auth import LOOPBACK_HOSTS, same_origin
from ma_core.serve_routes._support import _windows_desktop_name, require_operator
from ma_worker.sign_in import SIGN_INS, SignIns

REPORT_WAIT_SEC = 20.0  # after a sign-in the computer reports its CLIs again within a few seconds


class SignInRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    way: Literal["page", "terminal"] = "page"
    again: StrictBool = False  # signed in, but the service refuses it


def register_live_sign_in_routes(
    app: FastAPI, *, cfg: BrokerConfig, sched: BrokerScheduler, get_embedded_node_id: Callable[[], str | None],
) -> None:
    def signed_in(cli: str) -> None:
        daemon = getattr(app.state, "embedded_worker", None)
        if daemon is not None:
            daemon.signed_in(cli)

    running = app.state.sign_ins = SignIns(signed_in, cfg.data_dir / "sign-in" / "empty-folder")

    def not_here(request: Request) -> str:
        """Why a page or window cannot be shown to whoever asks; empty when it can."""
        if get_embedded_node_id() is None or (request.client.host if request.client else "") not in LOOPBACK_HOSTS:
            return tr("sign_in.elsewhere")
        desktop = _windows_desktop_name()
        return tr("sign_in.hidden_desktop") if desktop and desktop.lower() != "default" else ""

    def known(cli: str, request: Request) -> str:
        require_operator(app, cfg, request)
        if not same_origin({k.lower(): v for k, v in request.headers.items()}, request.url.scheme):
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        if cli not in SIGN_INS:
            raise HTTPException(status_code=404, detail="Unknown CLI")
        return cli

    def reported_signed_out(cli: str) -> bool:
        node = next((n for n in sched.list_nodes_overview() if n["node_id"] == get_embedded_node_id()), None)
        return any(
            cli == (t.get("binary") if t.get("executor_type") == "acp" else t.get("executor_type")) and t.get("login_state") == "logged_out"
            for t in (node or {}).get("discovered_tools") or []
        )

    def view(cli: str) -> dict[str, Any] | None:
        now = running.view(cli)
        # The team set-up goes by what the computer reported, so "done" waits for that report.
        if now and now["state"] == "done" and running.age(cli) < REPORT_WAIT_SEC and reported_signed_out(cli):
            now["state"] = "checking"
        return now

    @app.get("/api/live/sign-in")
    async def live_sign_ins(request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        why_not = not_here(request)
        return {
            "here": not why_not, "why_not": why_not,
            "clis": {cli: {
                "command": spec.command, "without_browser": spec.without_browser,
                "terminal_only": not spec.hosts and not spec.serves, "now": None if why_not else view(cli),
                "signed_in_at": running.signed_in_at.get(cli),
            } for cli, spec in SIGN_INS.items()},
        }

    @app.post("/api/live/sign-in/{cli}")
    async def live_start_sign_in(cli: str, request: Request, body: SignInRequest | None = None) -> dict[str, Any]:
        known(cli, request)
        if why_not := not_here(request):
            raise HTTPException(status_code=409, detail=why_not)
        await running.start(cli, body.way if body else "page", again=bool(body and body.again))
        return {"now": view(cli)}

    @app.post("/api/live/sign-in/{cli}/page")
    async def live_reopen_sign_in(cli: str, request: Request) -> dict[str, Any]:
        known(cli, request)
        if why_not := not_here(request):
            raise HTTPException(status_code=409, detail=why_not)
        if not await running.reopen(cli):
            raise HTTPException(status_code=409, detail=tr("sign_in.no_browser"))
        return {"now": view(cli)}

    @app.post("/api/live/sign-in/{cli}/cancel")
    async def live_cancel_sign_in(cli: str, request: Request) -> dict[str, Any]:
        known(cli, request)
        await running.cancel(cli)
        return {"now": None}
