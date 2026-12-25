"""`/api/live/env/*`: Env nodes an agent may reach, and probe/exec on them through the owning worker."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request

from ma_broker.scheduler import BrokerScheduler
from ma_core.serve_routes._support import _unhosted_env_error

from ma_studio.models import StudioStore
from ma_studio.policy_compiler import compile_topology_policy
from ma_worker.env_remote import ENV_CHECK_SEC


def register_live_env_routes(app: FastAPI, *, store: StudioStore, sched: BrokerScheduler) -> None:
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

    def _target(body: dict[str, Any]) -> tuple[dict[str, Any], str | None, dict[str, Any] | None]:
        """The Env, the node that connects to it, and the refusal if there is one."""
        agent_id = str(body.get("agent_id") or "").strip()
        env_id = str(body.get("env_id") or "").strip()
        envs = _broker_authorized_envs_for(agent_id)
        target = next((e for e in envs if (e.get("id") or e.get("env_id")) == env_id or e.get("name") == env_id), None)
        if not target:
            return {}, None, {
                "ok": False,
                "error": f"Topology policy on Broker denies '{agent_id or '<anonymous>'}' access to env '{env_id}'.",
            }
        node_id = sched.env_node_id(target.get("worker_node_id"))
        if not node_id:
            return target, None, {"ok": False, "error": _unhosted_env_error(target.get("id") or env_id)}
        return target, node_id, None

    @app.get("/api/live/env/authorized")
    async def live_env_authorized(agent_id: str = "") -> dict[str, Any]:
        envs = _broker_authorized_envs_for(agent_id)
        return {"agent_id": agent_id, "authorized_envs": envs}

    @app.post("/api/live/env/probe")
    async def live_env_probe(body: dict[str, Any], request: Request) -> dict[str, Any]:
        target, node_id, refused = _target(body)
        if refused is not None:
            return refused
        return await sched.agent_probe(
            node_id=node_id, env=target, timeout_sec=float(body.get("timeout_sec", ENV_CHECK_SEC)), gone=request.is_disconnected,
        )

    @app.post("/api/live/env/exec")
    async def live_env_exec(body: dict[str, Any], request: Request) -> dict[str, Any]:
        target, node_id, refused = _target(body)
        if refused is not None:
            return refused
        return await sched.run_on_env_node(
            node_id=node_id, env=target, command=str(body.get("command") or ""),
            permission=str(target.get("permission") or "inspect-only"), timeout_sec=body.get("timeout_sec"),
            gone=request.is_disconnected,
        )
