"""Tailscale Split-Tunnel compliance doctor (verifies public-route preservation & peer reachability)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Callable


CommandRunner = Callable[[list[str]], tuple[int, str, str]]


class TailscaleComplianceError(RuntimeError):
    """Raised when Tailscale configuration violates Split-Tunnel public-route preservation."""


@dataclass
class NetworkHealthReport:
    public_route_preserved: bool
    link_mode: str  # "direct" | "derp" | "loopback" | "unreachable" | "unavailable"
    rtt_ms: float | None = None
    self_ips: list[str] = field(default_factory=list)
    peer_ip: str | None = None
    exit_node_active: bool = False
    accept_dns_enabled: bool = False
    accept_routes_enabled: bool = False
    warnings: list[str] = field(default_factory=list)
    remediation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _default_runner(cmd: list[str], *, timeout: float = 8) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def tailscale_self_status(
    runner: CommandRunner | None = None, tailscale_bin: str | None = None,
) -> dict[str, str]:
    """Read the local node's control-plane status without changing Tailscale settings."""
    restart_hint = (
        "sudo systemctl restart tailscaled" if sys.platform == "linux"
        else "Reconnect in the Tailscale client or restart the Tailscale service."
    )

    def result(state: str, detail: str) -> dict[str, str]:
        detail = " ".join(detail.split())
        if len(detail) > 200:
            detail = detail[:197] + "..."
        return {"state": state, "detail": detail, "restart_hint": restart_hint}

    exe = tailscale_bin or shutil.which("tailscale")
    if exe is None:
        return result("not_installed", "Tailscale CLI executable not found")

    cmd = [exe, "status", "--json"]
    try:
        rc, stdout, stderr = _default_runner(cmd, timeout=5) if runner is None else runner(cmd)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return result("unavailable", f"tailscale status --json failed: {exc}")
    if rc != 0:
        reason = stderr.strip().partition("\n")[0]
        return result("unavailable", f"tailscale status --json exited with code {rc}. {reason}")

    try:
        status = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return result("unavailable", f"Invalid JSON from tailscale status: {exc}")

    status = status if isinstance(status, dict) else {}
    backend = status.get("BackendState")
    self_status = status.get("Self")
    self_online = self_status.get("Online") if isinstance(self_status, dict) else None
    online = self_online is True
    detail = f"BackendState={backend if isinstance(backend, str) else 'missing'}"
    if backend == "Running":
        online_detail = str(self_online).lower() if isinstance(self_online, bool) else "missing or invalid"
        detail += f", Self.Online={online_detail}"
    return result("online" if backend == "Running" and online else "offline", detail)


def _parse_ping_output(stdout: str) -> tuple[str, float | None]:
    """Extract direct vs DERP mode and RTT ms from `tailscale ping` output."""
    rtts = [float(m.group(1)) for m in re.finditer(r"in\s+([0-9]+(?:\.[0-9]+)?)\s*ms", stdout)]
    rtt = min(rtts) if rtts else None
    if "pong from" in stdout.lower() and "via derp" not in stdout.lower():
        return "direct", rtt
    if "via derp" in stdout.lower():
        return "derp", rtt
    if rtt is not None:
        return "direct", rtt
    return "unreachable", None


def check_tailscale_health(
    *,
    peer_ip: str | None = None,
    allow_loopback_dev: bool = False,
    runner: CommandRunner | None = None,
    tailscale_bin: str | None = None,
) -> NetworkHealthReport:
    """Verify Split-Tunnel compliance (no Exit Node, --accept-dns=false, --accept-routes=false)."""
    if allow_loopback_dev and not peer_ip:
        return NetworkHealthReport(
            public_route_preserved=True,
            link_mode="loopback",
            rtt_ms=0.1,
            self_ips=["127.0.0.1"],
            peer_ip="127.0.0.1",
            warnings=["Running in loopback development mode without cross-machine Tailscale check."],
        )

    cmd_runner = runner or _default_runner
    exe = tailscale_bin or shutil.which("tailscale") or "tailscale"

    rc_status, out_status, err_status = cmd_runner([exe, "status", "--json"])
    if rc_status != 0:
        if allow_loopback_dev:
            return NetworkHealthReport(
                public_route_preserved=True,
                link_mode="loopback",
                rtt_ms=0.1,
                self_ips=["127.0.0.1"],
                peer_ip=peer_ip or "127.0.0.1",
                warnings=[f"Tailscale CLI unavailable ({err_status or 'not running'}); using loopback dev fallback."],
            )
        return NetworkHealthReport(
            public_route_preserved=False,
            link_mode="unavailable",
            peer_ip=peer_ip,
            warnings=[f"tailscale status --json failed: {err_status.strip() or out_status.strip()}"],
            remediation="Ensure Tailscale is installed, logged in, and running with: tailscale up --accept-dns=false --accept-routes=false --advertise-exit-node=false",
        )

    try:
        status_json = json.loads(out_status)
    except json.JSONDecodeError as exc:
        return NetworkHealthReport(
            public_route_preserved=False,
            link_mode="unavailable",
            peer_ip=peer_ip,
            warnings=[f"Invalid JSON from tailscale status: {exc}"],
        )

    self_block = status_json.get("Self", {}) or {}
    self_ips = list(self_block.get("TailscaleIPs") or [])
    warnings: list[str] = []

    exit_node_status = status_json.get("ExitNodeStatus") or {}
    exit_node_id = str(exit_node_status.get("ID") or "").strip()
    exit_node_active = bool(exit_node_id)

    # Check preferences via `tailscale debug prefs`
    rc_prefs, out_prefs, _ = cmd_runner([exe, "debug", "prefs"])
    accept_dns = False
    accept_routes = False
    if rc_prefs == 0:
        try:
            prefs = json.loads(out_prefs)
            accept_dns = bool(prefs.get("CorpDNS", False))
            accept_routes = bool(prefs.get("RouteAll", False))
            if prefs.get("ExitNodeID"):
                exit_node_active = True
            adv_routes = prefs.get("AdvertiseRoutes") or []
            if any(r in ("0.0.0.0/0", "::/0") for r in adv_routes):
                exit_node_active = True
                warnings.append("This node advertises a default exit route (0.0.0.0/0 or ::/0).")
        except json.JSONDecodeError:
            warnings.append("Could not parse tailscale debug prefs output.")

    if exit_node_active:
        warnings.append("Exit Node is active; default public routing may be altered.")
    if accept_dns:
        warnings.append("CorpDNS (--accept-dns=true) is enabled; host DNS resolution may be altered.")
    if accept_routes:
        warnings.append("RouteAll (--accept-routes=true) is enabled; extra subnet routes accepted.")

    public_route_preserved = not (exit_node_active or accept_dns or accept_routes)

    link_mode = "direct" if self_ips else "unavailable"
    rtt_ms: float | None = None
    if peer_ip and peer_ip not in ("127.0.0.1", "localhost"):
        rc_ping, out_ping, err_ping = cmd_runner([exe, "ping", "--c", "2", peer_ip])
        # B49: relayed pongs still exit 1 with "direct connection not established" (tailscale 1.106).
        link_mode, rtt_ms = _parse_ping_output(out_ping) if "pong from" in out_ping.lower() else ("unreachable", None)
        if link_mode == "unreachable":
            warnings.append(f"Peer {peer_ip} unreachable via tailscale ping: {err_ping.strip() or out_ping.strip()}")
        elif link_mode == "derp":
            warnings.append(f"Peer {peer_ip} answers only through a DERP relay (no direct connection); expect higher latency.")
    elif peer_ip in ("127.0.0.1", "localhost"):
        link_mode = "loopback"
        rtt_ms = 0.1

    remediation = None
    if not public_route_preserved:
        remediation = "tailscale up --accept-dns=false --accept-routes=false --advertise-exit-node=false --exit-node="

    return NetworkHealthReport(
        public_route_preserved=public_route_preserved,
        link_mode=link_mode,
        rtt_ms=rtt_ms,
        self_ips=self_ips,
        peer_ip=peer_ip,
        exit_node_active=exit_node_active,
        accept_dns_enabled=accept_dns,
        accept_routes_enabled=accept_routes,
        warnings=warnings,
        remediation=remediation,
    )
