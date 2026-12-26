"""Studio routes: topology state, policy/prompt compile and sync, probes, local launchers."""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from ma_broker.scheduler import BrokerScheduler
from ma_core.config import utc_now_iso
from ma_core.instruction_files import INSTRUCTIONS_CLEANUP_CAPABILITY
from ma_core.messages import text, tr
from ma_core.operator_auth import is_loopback_bind, requires_operator_token
from ma_core.serve_routes._support import (
    _brain_repo_hints,
    canvas_removal_blockers,
    canvas_removal_message,
    for_phone,
    _governing_policies,
    _is_ssh_config_alias,
    _publish_canvas_policies,
    _unhosted_env_error,
    _windows_desktop_name,
)

from ma_network.tailscale_doctor import tailscale_self_status
from ma_studio.live_helpers import _attach_compiled_meta
from ma_studio.models import (
    StudioRevisionConflict, StudioStateError, StudioStore, canvases_by_project, resolve_project_canvases,
)
from ma_studio.policy_compiler import compile_project_policies, compile_topology_policy
from ma_studio.prober import probe_agent, probe_network_split_tunnel
from ma_studio.sync_engine import compile_brain_instructions, preview_canvas_sync, recorded_old_file
from ma_worker.env_remote import ENV_CHECK_SEC


logger = logging.getLogger(__name__)


def register_studio_routes(
    app: FastAPI,
    *,
    store: StudioStore,
    sched: BrokerScheduler,
    broker_url: str,
) -> None:
    warned_missing_revision = False

    def with_compiled_meta(state: dict[str, Any]) -> dict[str, Any]:
        revision = state.pop("revision")
        state = _attach_compiled_meta(
            state, broker_url=broker_url, brain_repo_hint=_brain_repo_hints(state, sched.config),
        )
        state["_computed"]["revision"] = revision
        return state

    def publish_canvas_edit(state: dict[str, Any]) -> dict[str, Any]:
        _publish_canvas_policies(state, sched)
        return with_compiled_meta(state)

    @app.post("/api/live/mobile-login")
    async def mint_mobile_login(request: Request) -> JSONResponse:
        cfg = sched.config
        if not requires_operator_token(cfg):
            return JSONResponse(
                {"ok": False, "reason": "local_mode", "error": "Local mode accepts only loopback clients"},
                status_code=409,
            )
        base = (cfg.public_url or f"{request.url.scheme}://{request.url.netloc}").rstrip("/")
        codes = app.state.login_codes
        code_id, code, expires_at = codes.mint()
        return JSONResponse({
            "ok": True, "code_id": code_id, "url": f"{base}/?login_code={code}",
            "expires_at": expires_at, "ttl_sec": codes.ttl_sec,
            "base_is_loopback": is_loopback_bind(urlsplit(base).hostname or ""),
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/live/mobile-login/{code_id}")
    async def mobile_login_status(code_id: str) -> JSONResponse:
        return JSONResponse(
            {"ok": True, "status": app.state.login_codes.status(code_id)}, headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/state")
    async def studio_get_state(request: Request) -> dict[str, Any]:
        return for_phone(request, "state", with_compiled_meta(store.get_state()))

    @app.put("/api/state", response_model=None)
    async def studio_put_state(body: dict[str, Any]) -> dict[str, Any] | JSONResponse:
        nonlocal warned_missing_revision
        base_revision = None
        if "base_revision" in body:
            base_revision = body.pop("base_revision")
            if type(base_revision) is not int or base_revision < 1:
                raise HTTPException(status_code=422, detail="base_revision must be a positive integer")
        elif not warned_missing_revision:
            warned_missing_revision = True
            logger.warning("Accepting legacy PUT /api/state without base_revision")
        body.pop("_computed", None)
        open_runs = sched.open_runs_by_project()

        blockers: dict[str, list[str]] = {}

        def refuse_removing_busy_canvases(current: dict[str, Any], new: dict[str, Any]) -> None:
            # F61. A 422, not a 409: Studio reads 409 as "changed elsewhere" and reloads the canvas.
            blockers.update(canvas_removal_blockers(current, new, open_runs))
            if blockers:
                raise StudioStateError(canvas_removal_message(blockers))

        try:
            state = store.replace_state(body, base_revision=base_revision, check=refuse_removing_busy_canvases)
        except StudioStateError as exc:
            # The same shape as the canvas DELETE, so Studio can say it in the operator's language.
            detail = {"code": "unfinished_runs", "projects": blockers, "message": str(exc)} if blockers else str(exc)
            raise HTTPException(status_code=422, detail=detail) from exc
        except StudioRevisionConflict as exc:
            return JSONResponse(status_code=409, content={"detail": str(exc), "revision": exc.revision})
        return publish_canvas_edit(state)

    @app.delete("/api/canvases/{canvas_id}", response_model=None)
    async def studio_delete_canvas(canvas_id: str, base_revision: int | None = None) -> dict[str, Any] | JSONResponse:
        """Delete one canvas (F61). Agents, projects and environments stay in the inventory.

        Refused for the last canvas, and while a project that would then be on no canvas has unfinished runs.
        """
        state = store.get_state()
        revision = state.pop("revision")
        canvases = state.get("canvases") or []
        if not any(canvas.get("id") == canvas_id for canvas in canvases):
            raise HTTPException(status_code=404, detail=f"Canvas '{canvas_id}' not found")
        remaining = [canvas for canvas in canvases if canvas.get("id") != canvas_id]
        if not remaining:
            raise HTTPException(status_code=409, detail={"code": "last_canvas", "message": "Keep at least one canvas"})
        new_state = {**state, "canvases": remaining}
        if state.get("active_canvas_id") == canvas_id:
            new_state["active_canvas_id"] = remaining[0]["id"]
        blockers: dict[str, list[str]] = {}
        open_runs = sched.open_runs_by_project()

        def refuse_if_busy(current: dict[str, Any], new: dict[str, Any]) -> None:
            blockers.update(canvas_removal_blockers(current, new, open_runs))
            if blockers:
                raise StudioStateError(canvas_removal_message(blockers))

        try:
            saved = store.replace_state(
                new_state, base_revision=revision if base_revision is None else base_revision, check=refuse_if_busy,
            )
        except StudioRevisionConflict as exc:
            return JSONResponse(status_code=409, content={"detail": str(exc), "revision": exc.revision})
        except StudioStateError as exc:
            detail = {"code": "unfinished_runs", "projects": blockers, "message": str(exc)} if blockers else str(exc)
            raise HTTPException(status_code=409 if blockers else 422, detail=detail) from exc
        return publish_canvas_edit(saved)

    @app.post("/api/projects/{project_id}/governing-canvas")
    async def studio_switch_governing_canvas(project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """"Use this canvas for this project" (F61): make `canvas_id` the canvas that governs the project.

        Refused while the project has an unfinished run or a managed Brain turn in progress: their tasks and
        decisions were made under the current canvas. On success the new canvas's permissions are published at
        once, the Brains whose instruction file changed and was written before get the new file (the others show
        as needing an update), and one `project.canvas_switched` event is recorded.
        """
        canvas_id = body.get("canvas_id")
        state = store.get_state()
        canvas = next((c for c in state.get("canvases") or [] if c.get("id") == canvas_id), None)
        placed = canvases_by_project(state).get(project_id)
        if not placed:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' is on no canvas")
        if not isinstance(canvas_id, str) or canvas is None:
            raise HTTPException(status_code=404, detail=f"Canvas '{canvas_id}' not found")
        if canvas_id not in placed:
            raise HTTPException(status_code=422, detail={
                "code": "project_not_on_canvas",
                "message": f"Canvas '{canvas_id}' does not hold project '{project_id}'",
            })
        previous = resolve_project_canvases(state).get(project_id)
        if previous == canvas_id:
            return {"changed": False, "project_id": project_id, "canvas_id": canvas_id, "from_canvas_id": previous,
                    "brains_updated": [], "state": with_compiled_meta(state)}
        # Read from the Broker before the store's lock is taken (see `canvas_removal_blockers`).
        open_runs = sched.open_runs_by_project().get(project_id) or []
        if open_runs:
            raise HTTPException(status_code=409, detail={
                "code": "unfinished_runs", "runs": open_runs,
                "message": f"Project '{project_id}' has unfinished runs ({', '.join(open_runs)}); finish or cancel "
                "them before another canvas governs it",
            })
        turns = sched.running_brain_turns_by_project().get(project_id) or []
        if turns:
            raise HTTPException(status_code=409, detail={
                "code": "brain_turn_running", "brains": turns,
                "message": f"A Brain turn is in progress for project '{project_id}' ({', '.join(turns)}); "
                "switch when it has finished",
            })
        hints = _brain_repo_hints(state, sched.config)
        switched = {**state, "project_canvas": {**(state.get("project_canvas") or {}), project_id: canvas_id}}
        if _governing_policies(switched, sched) is None:
            # Publishing would keep the old policies: the switch would be recorded without taking effect.
            raise HTTPException(status_code=422, detail={
                "code": "canvas_does_not_compile",
                "message": f"Canvas '{canvas_id}' cannot be compiled into permissions; fix it before switching",
            })
        brain_agents = [agent["id"] for agent in state.get("inventory", {}).get("agents", [])]

        def brain_hashes(of_state: dict[str, Any]) -> dict[str, str]:
            hashes = {}
            for agent_id in brain_agents:
                try:
                    found = compile_brain_instructions(of_state, agent_id, brain_repo_hint=hints)
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                if found is not None:
                    hashes[agent_id] = found.prompt_hash
            return hashes

        before = brain_hashes(state)
        try:
            saved = store.set_project_canvas(project_id, canvas_id)
        except StudioStateError as exc:  # the canvas lost the project since it was read
            raise HTTPException(status_code=422, detail={"code": "project_not_on_canvas", "message": str(exc)}) from exc
        _publish_canvas_policies(saved, sched, force_project_id=project_id)
        # The publish above gave the Broker each Brain's new instructions; its sessions get them with their next turn.
        after = brain_hashes(saved)
        names = {agent["id"]: agent.get("name") for agent in saved.get("inventory", {}).get("agents", [])}
        updated = [
            {"agent_id": agent_id, "agent_name": names.get(agent_id)}
            for agent_id in brain_agents if agent_id in after and before.get(agent_id) != after[agent_id]
        ]
        sched.record_project_canvas_switch(
            project_id, from_canvas_id=previous, canvas_id=canvas_id, canvas_name=str(canvas.get("name") or ""),
        )
        return {"changed": True, "project_id": project_id, "canvas_id": canvas_id, "from_canvas_id": previous,
                "brains_updated": updated, "state": with_compiled_meta(store.get_state())}

    @app.get("/api/network/health")
    async def studio_network_health(peer_ip: str | None = None, allow_loopback_dev: bool = True) -> dict[str, Any]:
        """`allow_loopback_dev=false` really looks at this computer: it asks Tailscale for its state and changes nothing."""
        report = await asyncio.to_thread(
            probe_network_split_tunnel, peer_ip=peer_ip, allow_loopback_dev=allow_loopback_dev,
        )
        if allow_loopback_dev:
            return report
        return {**report, "network_mode": sched.config.network_mode, "tailscale": await asyncio.to_thread(tailscale_self_status)}

    @app.get("/api/policy/compile")
    async def studio_compile_policy(canvas_id: str | None = None) -> dict[str, Any]:
        state = store.get_state()
        try:
            return compile_topology_policy(
                state, canvas_id=canvas_id, brain_repo_hint=_brain_repo_hints(state, sched.config),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/policy/publish")
    async def studio_publish_policy(body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        state = store.get_state()
        try:
            brain_repo_hint = _brain_repo_hints(state, sched.config)
            projects = compile_project_policies(state, canvas_id=req.get("canvas_id"), brain_repo_hint=brain_repo_hint)
            project_id = req.get("project_id") or next(iter(projects), None)
            if project_id is not None and project_id not in projects:
                raise ValueError(f"Project '{project_id}' is not placed on this canvas")
            published = _publish_canvas_policies(state, sched, force_project_id=project_id)
            if published is None:
                raise ValueError("Canvas policies could not be compiled")
            if project_id is None:
                return {
                    "published": False,
                    "policy": compile_topology_policy(state, canvas_id=req.get("canvas_id"), brain_repo_hint=brain_repo_hint),
                }
            res = published.get(project_id)
            if res is None:
                raise ValueError(f"Project '{project_id}' not found")
            return {"published": True, "broker_response": res, "policy": res["policy"]}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/prompts/preview")
    async def studio_preview_prompts_get(canvas_id: str | None = None, agent_id: str | None = None) -> dict[str, Any]:
        state = store.get_state()
        try:
            previews = preview_canvas_sync(
                state,
                canvas_id=canvas_id,
                agent_ids=[agent_id] if agent_id else None,
                brain_repo_hint=_brain_repo_hints(state, sched.config),
            )
            return {"previews": previews}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/prompts/preview")
    async def studio_preview_prompts_post(body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        state = store.get_state()
        try:
            previews = preview_canvas_sync(
                state,
                canvas_id=req.get("canvas_id"),
                agent_ids=req.get("agent_ids"),
                brain_repo_hint=_brain_repo_hints(state, sched.config),
            )
            return {"previews": previews}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/prompts/cleanup")
    async def studio_cleanup_instruction_files(body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Remove the topology block an older version wrote into an Agent's instruction file.

        Brains now get their instructions with their session, so such a file only misleads the other sessions that
        read it. The file's place comes from what Studio recorded when it was written, never from the request, and
        the node removes only the block between BrainSwat's markers.
        """
        wanted = (body or {}).get("agent_ids")
        capable = {
            str(node.get("node_id")) for node in sched.list_nodes_overview()
            if INSTRUCTIONS_CLEANUP_CAPABILITY in (node.get("worker_capabilities") or [])
        }
        results: list[dict[str, Any]] = []
        requested: dict[str, dict[str, Any]] = {}
        for agent in store.get_state().get("inventory", {}).get("agents", []):
            last_sent = recorded_old_file(agent)
            if not last_sent or (wanted is not None and agent["id"] not in wanted):
                continue
            outcome = {"agent_id": agent["id"], "agent_name": agent.get("name"), "path": last_sent["path"]}
            node_id = str(last_sent.get("node_id") or "")
            if node_id not in capable:
                results.append({**outcome, "outcome": "NOT_SENT", "reason": "node_too_old", "node_id": node_id})
                continue
            diag = sched.enqueue_node_diagnostic(
                node_id=node_id, kind="remove_instructions", agent_id=agent["id"], payload={"path": last_sent["path"]},
            )
            requested[agent["id"]] = {"diag_id": diag["diag_id"], "node_id": node_id, "requested_at": utc_now_iso()}
            results.append({**outcome, "outcome": "SENT", **requested[agent["id"]]})

        def record(state: dict[str, Any]) -> None:
            for agent in state.get("inventory", {}).get("agents", []):
                if agent.get("id") in requested:
                    agent.setdefault("sync_state", {})["cleanup"] = requested[agent["id"]]

        if requested:
            store.mutate(record)
        return {"results": results, "state": with_compiled_meta(store.get_state())}

    @app.post("/api/prompts/cleanup/settle")
    async def studio_settle_instruction_cleanups() -> dict[str, Any]:
        """Apply the node's answer to each requested cleanup: a removed file is forgotten, a failure is kept to show."""
        answers: dict[str, dict[str, Any]] = {}
        for agent in store.get_state().get("inventory", {}).get("agents", []):
            cleanup = (agent.get("sync_state") or {}).get("cleanup") or {}
            diag = sched.get_diagnostic(cleanup["diag_id"]) if cleanup.get("diag_id") and "status" not in cleanup else None
            if diag and diag["status"] in ("PASSED", "FAILED"):
                check = ((diag.get("result") or {}).get("checks") or [{}])[0]
                answers[agent["id"]] = {"status": diag["status"], "detail": str(check.get("detail") or "")[:300]}

        def record(state: dict[str, Any]) -> None:
            for agent in state.get("inventory", {}).get("agents", []):
                answer = answers.get(agent.get("id"))
                sync_state = agent.get("sync_state") or {}
                if not answer or "cleanup" not in sync_state:
                    continue
                if answer["status"] == "PASSED":
                    sync_state.pop("last_sent", None)
                    sync_state.pop("cleanup", None)
                else:
                    sync_state["cleanup"].update(answer)

        if answers:
            store.mutate(record)
        return {"changed": bool(answers), "state": with_compiled_meta(store.get_state())}

    @app.post("/api/probe-all")
    async def studio_probe_all() -> dict[str, Any]:
        nodes = sched.list_nodes_overview()
        results = store.mutate(lambda s: [probe_agent(a, nodes) for a in s.get("inventory", {}).get("agents", [])])
        return {"results": results, "state": with_compiled_meta(store.get_state())}

    @app.post("/api/directories/{dir_id}/open-explorer")
    async def studio_open_directory_explorer(dir_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        state = store.get_state()
        project = next((d for d in state.get("inventory", {}).get("projects", []) if d["id"] == dir_id), None)
        if not project:
            raise HTTPException(status_code=404, detail=f"Directory '{dir_id}' not found")
        raw_path = str(req.get("path") or project.get("path") or "").strip()
        if not raw_path:
            raise HTTPException(status_code=400, detail="Directory path is empty")

        is_win = platform.system().lower().startswith("win")
        resolved_str = raw_path
        if is_win and raw_path.startswith("/") and not raw_path.startswith("//"):
            wsl_exe = shutil.which("wsl") or shutil.which("wsl.exe")
            if wsl_exe:
                conv = subprocess.run([wsl_exe, "wslpath", "-w", raw_path], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5.0, check=False)
                if conv.returncode == 0 and conv.stdout.strip():
                    resolved_str = conv.stdout.strip()
        else:
            p = Path(raw_path).expanduser()
            if not p.is_absolute():
                p = p.resolve()
            resolved_str = str(p)

        target_path = Path(resolved_str)
        exists = target_path.exists()
        if not exists and req.get("create_if_missing"):
            target_path.mkdir(parents=True, exist_ok=True)
            exists = True

        if not exists:
            return {
                "ok": False,
                "exists": False,
                "resolved_path": resolved_str,
                "detail": tr("explorer.missing", path=resolved_str),
            }

        open_target = str(target_path if target_path.is_dir() else target_path.parent)
        desktop_warning = None
        if not req.get("dry_run"):
            if is_win:
                desk = _windows_desktop_name()
                if desk and desk.lower() != "default":
                    desktop_warning = tr("explorer.hidden_desktop", desktop=desk)
                try:
                    os.startfile(open_target)  # type: ignore[attr-defined]
                except Exception:
                    subprocess.Popen(["explorer.exe", open_target])
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", open_target])
            else:
                subprocess.Popen(["xdg-open", open_target])
        return {
            "ok": True,
            "exists": True,
            "opened_path": open_target,
            "desktop_warning": desktop_warning,
            "detail": desktop_warning or tr("explorer.opened", path=open_target),
        }

    @app.post("/api/envs/{env_id}/probe")
    async def studio_probe_env(env_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        state = store.get_state()
        env = next((e for e in state.get("inventory", {}).get("envs", []) if e["id"] == env_id), None)
        if not env:
            raise HTTPException(status_code=404, detail=f"Env '{env_id}' not found")

        binding = req.get("worker_node_id")
        worker_node_id = sched.env_node_id(binding if binding is not None else env.get("worker_node_id"))
        probe: dict[str, Any] = {
            "env_id": env_id,
            "ok": False,
            "checked": True,
            "state": "FAULT",
            "latency_ms": 0,
            "via_worker": worker_node_id,
        }
        if worker_node_id is None:
            probe["detail"] = _unhosted_env_error(env_id)
        else:
            timeout_sec = float(req.get("timeout_sec", ENV_CHECK_SEC))
            answer = await sched.probe_env_on_node(node_id=worker_node_id, env=env, timeout_sec=timeout_sec)
            if not (worker_probe := answer.part("probe")):
                # Nobody looked, which says nothing about the Env: what is stored of it stays, its time included. The
                # answer has the time of this try, and the workbench goes by the difference.
                last = env.get("status") or {}
                probe.update(
                    {key: last.get(key) for key in ("state", "latency_ms", "ssh_auth_ok")}, checked=False,
                    last_probed_at=utc_now_iso(),
                    detail=tr("probe.worker_failed", node_id=worker_node_id, reason=answer.result.get("summary") or "")
                    if answer.ran == "yes" else
                    tr("probe.worker_timeout", node_id=worker_node_id, seconds=f"{timeout_sec:g}"),
                )
                return {"probe": probe, "via_worker": worker_node_id, "state": with_compiled_meta(store.get_state())}
            probe.update(
                ok=answer.passed,
                state="IDLE" if answer.passed else "FAULT",
                ssh_auth_ok=worker_probe.get("ssh_auth_ok"),
                latency_ms=worker_probe.get("latency_ms", answer.result.get("duration_ms", 0)),
                # F39: a Worker sends the detail as a message too (older Workers: plain text only).
                detail=f"[via {worker_node_id}] " + text(
                    worker_probe.get("detail_i18n"),
                    fallback=worker_probe.get("detail") or answer.result.get("summary") or "",
                ),
            )
        probe["last_probed_at"] = utc_now_iso()

        def _save_probe(s: dict[str, Any]) -> None:
            target = next((e for e in s.get("inventory", {}).get("envs", []) if e["id"] == env_id), None)
            if target:
                target["status"] = {
                    key: probe.get(key)
                    for key in ("state", "detail", "latency_ms", "ssh_auth_ok", "via_worker", "last_probed_at")
                }

        store.mutate(_save_probe)
        return {"probe": probe, "via_worker": worker_node_id, "state": with_compiled_meta(store.get_state())}

    @app.post("/api/envs/{env_id}/open-terminal")
    async def studio_open_env_terminal(env_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        state = store.get_state()
        env = next((e for e in state.get("inventory", {}).get("envs", []) if e["id"] == env_id), None)
        if not env:
            raise HTTPException(status_code=404, detail=f"Env '{env_id}' not found")

        env_type = str(req.get("env_type") or env.get("env_type") or "local").strip().lower()
        raw_host = str(req.get("host") if req.get("host") is not None else (env.get("host") or "")).strip()
        port = req.get("port") if req.get("port") is not None else env.get("port")
        cred = str(req.get("credential_ref") if req.get("credential_ref") is not None else (env.get("credential_ref") or "")).strip()
        title = str(env.get("name") or env_id)[:40]

        cmd_args: list[str]
        if env_type == "wsl":
            distro = raw_host if raw_host and raw_host.lower() not in ("localhost", "127.0.0.1", "wsl", "local") else ""
            cmd_args = ["wsl.exe", "-d", distro] if distro else ["wsl.exe"]
        elif env_type in ("ssh", "tailscale", "cloud_sandbox"):
            if cred and _is_ssh_config_alias(cred):
                cmd_args = ["ssh", cred]
            else:
                target = raw_host
                for prefix in ("ssh://", "https://", "http://"):
                    if target.startswith(prefix):
                        target = target[len(prefix) :]
                target = target.split("/", 1)[0]
                if not target:
                    raise HTTPException(status_code=400, detail=tr("terminal.no_host"))
                if "@" not in target and cred.startswith("ssh:") and "@" in cred:
                    target = cred[4:].strip()
                cmd_args = ["ssh"]
                if port not in (None, ""):
                    cmd_args.extend(["-p", str(int(port))])
                cmd_args.append(target)
        elif env_type == "docker":
            if raw_host and raw_host.lower() not in ("localhost", "127.0.0.1", "local", "docker"):
                cmd_args = ["docker", "exec", "-it", raw_host, "sh"]
            else:
                cmd_args = ["docker", "ps"]
        elif env_type == "k8s":
            cmd_args = ["kubectl", "get", "pods", "-A"]
        else:
            cmd_args = ["powershell.exe"] if platform.system().lower().startswith("win") else [os.environ.get("SHELL", "bash")]

        display_cmd = " ".join(shlex.quote(a) for a in cmd_args)
        launcher = "dry_run"
        desktop_warning = None
        if not req.get("dry_run"):
            is_win = platform.system().lower().startswith("win")
            if is_win:
                import ctypes

                desk = _windows_desktop_name()
                if desk and desk.lower() != "default":
                    desktop_warning = tr("terminal.hidden_desktop", desktop=desk, command=display_cmd)
                ps_exe = shutil.which("pwsh") or shutil.which("powershell.exe") or "powershell.exe"
                wt_exe = shutil.which("wt.exe")
                if cmd_args[0].lower() in ("powershell.exe", "pwsh"):
                    ps_param = "-NoExit"
                else:
                    ps_cmd = "& " + " ".join("'" + a.replace("'", "''") + "'" for a in cmd_args)
                    ps_param = f'-NoExit -Command "{ps_cmd}"'
                if wt_exe:
                    launcher = "wt.exe"
                    wt_param = f'new-tab --title "{title}" -- "{ps_exe}" {ps_param}'
                    rc = ctypes.windll.shell32.ShellExecuteW(None, "open", wt_exe, wt_param, None, 1)
                    if rc <= 32:
                        subprocess.Popen([wt_exe, "new-tab", "--title", title, "--", ps_exe, "-NoExit"])
                else:
                    launcher = os.path.basename(ps_exe)
                    rc = ctypes.windll.shell32.ShellExecuteW(None, "open", ps_exe, ps_param, None, 1)
                    if rc <= 32:
                        creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
                        subprocess.Popen([ps_exe, "-NoExit"], creationflags=creationflags)
            elif platform.system() == "Darwin":
                launcher = "Terminal.app"
                subprocess.Popen(["open", "-a", "Terminal"])
            else:
                term = shutil.which("x-terminal-emulator") or shutil.which("gnome-terminal") or "xterm"
                launcher = os.path.basename(term)
                subprocess.Popen([term, "-e", *cmd_args])

        return {
            "ok": True,
            "env_id": env_id,
            "command": display_cmd,
            "launcher": launcher,
            "desktop_warning": desktop_warning,
            "detail": desktop_warning or tr("terminal.started", command=display_cmd),
        }

    @app.post("/api/reset-empty")
    async def studio_reset_empty() -> dict[str, Any]:
        return publish_canvas_edit(store.reset_empty())

    @app.post("/api/agents/{agent_id}/probe")
    async def studio_agent_probe(agent_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        nodes = sched.list_nodes_overview()

        def _probe(s: dict[str, Any]) -> dict[str, Any]:
            agent = next((a for a in s["inventory"]["agents"] if a["id"] == agent_id), None)
            if not agent:
                raise ValueError(f"Agent '{agent_id}' not found")
            res = probe_agent(agent, nodes)
            return {"probe": res}

        try:
            meta = store.mutate(_probe)
            return {**meta, "state": with_compiled_meta(store.get_state())}
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
