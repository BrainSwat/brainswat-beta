"""`/api/live/env/*`: Env nodes an agent may reach, and probe/exec on them through the owning worker."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI

from ma_broker.scheduler import BrokerScheduler
from ma_core.serve_routes._support import _env_worker_node_id, _unhosted_env_error, _wait_for_env_diagnostic

from ma_studio.models import StudioStore
from ma_studio.policy_compiler import compile_topology_policy
from ma_worker.env_remote import OVERRUN_SEC


def register_live_env_routes(
    app: FastAPI, *, store: StudioStore, sched: BrokerScheduler, get_embedded_node_id: Callable[[], str | None],
) -> None:
    def _broker_authorized_envs_for(agent_id: str) -> list[dict[str, Any]]:
        aid = (agent_id or "").strip()
        state = store.get_state()
        merged_by_id: dict[str, dict[str, Any]] = {}
        for c in state.get("canvases", []):
            try:
                pol = compile_topology_policy(state, canvas_id=c["id"])
            except Exception:
                continue
            if aid:
                for item in (pol.get("agent_envs") or {}).get(aid, []):
                    eid = str(item.get("id") or "")
                    if eid:
                        merged_by_id[eid] = item
            elif not state.get("inventory", {}).get("agents"):
                for eid, item in (pol.get("envs") or {}).items():
                    merged_by_id[eid] = {**item, "permission": "inspect-only"}
        return list(merged_by_id.values())

    @app.get("/api/live/env/authorized")
    async def live_env_authorized(agent_id: str = "") -> dict[str, Any]:
        envs = _broker_authorized_envs_for(agent_id)
        return {"agent_id": agent_id, "authorized_envs": envs}

    @app.post("/api/live/env/probe")
    async def live_env_probe(body: dict[str, Any]) -> dict[str, Any]:
        agent_id = str(body.get("agent_id") or "").strip()
        env_id = str(body.get("env_id") or "").strip()
        envs = _broker_authorized_envs_for(agent_id)
        target = next((e for e in envs if (e.get("id") or e.get("env_id")) == env_id or e.get("name") == env_id), None)
        if not target:
            return {
                "ok": False,
                "error": f"Topology policy on Broker denies '{agent_id or '<anonymous>'}' access to env '{env_id}'.",
            }
        wn = _env_worker_node_id(target.get("worker_node_id"), get_embedded_node_id)
        if not wn:
            return {"ok": False, "error": _unhosted_env_error(target.get("id") or env_id)}

        diag = await _wait_for_env_diagnostic(
            sched, node_id=wn, kind="probe_env", payload={"env": target},
            timeout_sec=float(body.get("timeout_sec", 12.0)),
        )
        if diag is not None:
            checks = (diag.get("result") or {}).get("checks") or []
            wp = (checks[0].get("probe") if checks and isinstance(checks[0], dict) else None) or {}
            # An agent's relayed call: the English detail only (the message is for Studio, F39).
            return {**{k: v for k, v in wp.items() if k != "detail_i18n"}, "ok": diag["status"] == "PASSED", "executed_via": wn}
        return {"ok": False, "env_id": env_id, "executed_via": wn, "error": f"Worker '{wn}' did not respond within timeout"}

    @app.post("/api/live/env/exec")
    async def live_env_exec(body: dict[str, Any]) -> dict[str, Any]:
        agent_id = str(body.get("agent_id") or "").strip()
        env_id = str(body.get("env_id") or "").strip()
        command = str(body.get("command") or "")
        timeout_sec = max(3, min(int(body.get("timeout_sec") or 30), 180))
        envs = _broker_authorized_envs_for(agent_id)
        target = next((e for e in envs if (e.get("id") or e.get("env_id")) == env_id or e.get("name") == env_id), None)
        if not target:
            return {
                "ok": False,
                "error": f"Topology policy on Broker denies '{agent_id or '<anonymous>'}' access to env '{env_id}'.",
            }
        perm = str(target.get("permission") or "inspect-only")
        wn = _env_worker_node_id(target.get("worker_node_id"), get_embedded_node_id)
        if not wn:
            return {"ok": False, "error": _unhosted_env_error(target.get("id") or env_id)}

        diag = await _wait_for_env_diagnostic(
            sched,
            node_id=wn,
            kind="exec_env",
            payload={"env": target, "command": command, "permission": perm, "timeout_sec": timeout_sec},
            # A command that runs out of time is first ended on its Env, and the Worker reports how that went.
            timeout_sec=timeout_sec + OVERRUN_SEC + 5.0,
        )
        if diag is not None:
            checks = (diag.get("result") or {}).get("checks") or []
            er = (checks[0].get("exec_result") if checks and isinstance(checks[0], dict) else None) or {}
            if er:
                return {**er, "executed_via": wn}
            return {"ok": diag["status"] == "PASSED", "env_id": env_id, "executed_via": wn}
        return {"ok": False, "env_id": env_id, "executed_via": wn, "error": f"Worker '{wn}' did not respond within timeout"}
