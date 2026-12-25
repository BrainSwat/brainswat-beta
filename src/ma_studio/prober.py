"""Connector-aware health probing for Agent cards (IDLE / FAULT + Split-Tunnel). Envs are probed from their
hosting Worker (`ma_worker.env_mcp.probe_env_from_worker`). Details are in the requester's language (F39)."""

from __future__ import annotations

import socket
import time
from datetime import datetime, timezone
from typing import Any

from ma_core.messages import tr
from ma_studio.models import utc_now_iso


def _probe_tcp(target: str, default_port: int = 80, timeout: float = 0.7) -> tuple[bool, str]:
    cleaned = target.strip()
    for prefix in ("https://", "http://", "wss://", "ws://", "ssh://"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
    cleaned = cleaned.split("/", 1)[0]
    if ":" in cleaned:
        host, port_str = cleaned.rsplit(":", 1)
        try:
            port = int(port_str)
        except ValueError:
            return False, tr("probe.bad_port", port=port_str)
    else:
        host, port = cleaned, default_port

    if not host:
        return False, tr("probe.no_host")
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, tr("probe.tcp_ok", host=host, port=port)
    except OSError as exc:
        return False, tr("probe.tcp_down", host=host, port=port, error=exc.__class__.__name__)


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return tr("probe.ago.seconds", n=seconds)
    if seconds < 7200:
        return tr("probe.ago.minutes", n=seconds // 60)
    if seconds < 172800:
        return tr("probe.ago.hours", n=seconds // 3600)
    return tr("probe.ago.days", n=seconds // 86400)


def _worker_node_for(agent: dict[str, Any], nodes: list[dict[str, Any]]) -> str:
    """The Worker node a tailscale_worker agent runs on: the endpoint `<node_id>://<agent_id>`, else the node that
    registers or configures its executor, else the node whose Tailscale IP is the probe target."""
    connector = agent.get("connector") or {}
    endpoint = str(connector.get("endpoint") or "").strip()
    if "://" in endpoint:
        node_id = endpoint.split("://", 1)[0].strip()
        if node_id:
            return node_id
    agent_ids = {str(a) for a in (agent.get("agent_id"), agent.get("id")) if a}
    for node in nodes:
        listed = list(node.get("executors") or []) + list(node.get("configured_executors") or [])
        if any(isinstance(ex, dict) and str(ex.get("agent_id") or "") in agent_ids for ex in listed):
            return str(node.get("node_id") or "")
    target = str(connector.get("probe_target") or "").strip()
    if target:
        for node in nodes:
            if node.get("tailscale_ip") and str(node["tailscale_ip"]) == target:
                return str(node.get("node_id") or "")
    return ""


def _probe_worker_node(
    agent: dict[str, Any], nodes: list[dict[str, Any]] | None, now_ts: float | None = None,
) -> tuple[bool, str]:
    """Reachability of a tailscale_worker agent from the Broker's heartbeat record of its Worker node (B71).

    A Worker only connects out to the Broker and listens on no port, so a TCP probe can never succeed.
    """
    if nodes is None:
        return False, tr("probe.nodes_unavailable")
    node_id = _worker_node_for(agent, nodes)
    if not node_id:
        return False, tr("probe.node_unknown")
    node = next((n for n in nodes if str(n.get("node_id") or "") == node_id), None)
    if node is None:
        return False, tr("probe.node_missing", node_id=node_id)
    now_ts = time.time() if now_ts is None else now_ts
    status = str(node.get("node_status") or "")
    last_seen = node.get("last_seen_at")
    seen_ts = float(last_seen) if isinstance(last_seen, (int, float)) and last_seen > 0 else None
    if status == "ONLINE" and seen_ts is not None:
        return True, tr("probe.node_online", node_id=node_id, ago=_ago(now_ts - seen_ts))
    label = tr("probe.state.retired" if status == "RETIRED" else "probe.state.offline")
    if seen_ts is None:
        return False, tr("probe.node_never_seen", node_id=node_id, state=label)
    seen_iso = datetime.fromtimestamp(seen_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return False, tr("probe.node_last_seen", node_id=node_id, state=label, seen=seen_iso, ago=_ago(now_ts - seen_ts))


def probe_agent(agent: dict[str, Any], worker_nodes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Probe an agent card's connector from the Studio server; returns the result without storing it on the card.

    `worker_nodes` is the Broker's node overview (`list_nodes_overview`); tailscale_worker agents are judged by it.
    """
    now = utc_now_iso()
    connector = agent.get("connector", {})
    conn_type = connector.get("type", "local")
    probe_target = (connector.get("probe_target") or connector.get("endpoint") or "").strip()

    if conn_type == "local":
        binary = probe_target or agent.get("provider", {}).get("type", "")
        if binary == "claude_code":
            binary = "claude"
        from ma_worker.discovery import find_program  # it also finds an agent that came with BrainSwat's own Node.js

        found = find_program(binary) if binary and "://" not in binary else None
        ok = bool(found)
        detail = tr("probe.binary_found", path=found) if found else tr("probe.binary_missing", binary=binary)
    elif conn_type == "ssh":
        ok, detail = _probe_tcp(probe_target, default_port=22)
    elif conn_type == "tailscale_worker":
        ok, detail = _probe_worker_node(agent, worker_nodes)
    elif conn_type == "http_mcp":
        ok, detail = _probe_tcp(probe_target, default_port=8443)
    else:
        ok, detail = False, tr("probe.unknown_connector", connector=conn_type)

    return {
        "agent_id": agent["id"],
        "state": "IDLE" if ok else "FAULT",
        "detail": detail,
        "last_probed_at": now,
    }


def probe_network_split_tunnel(peer_ip: str | None = None, allow_loopback_dev: bool = True) -> dict[str, Any]:
    """Delegate to ma_network.tailscale_doctor if available, otherwise report local baseline."""
    try:
        from ma_network.tailscale_doctor import check_tailscale_health

        report = check_tailscale_health(peer_ip=peer_ip, allow_loopback_dev=allow_loopback_dev)
        return report.to_dict()
    except ImportError:
        return {
            "public_route_preserved": True,
            "link_mode": "loopback",
            "rtt_ms": 0.1,
            "warnings": ["ma_network module not mounted; reporting standalone studio loopback mode."],
        }
