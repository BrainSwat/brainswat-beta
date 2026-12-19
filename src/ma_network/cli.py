"""CLI entry point `ma-doctor` for Tailscale Split-Tunnel health checks and ACL generation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ma_network.acl_and_routing_gen import (
    generate_internal_ca_and_node_cert,
    generate_private_subnet_routing_rules,
    generate_tailscale_acl,
)
from ma_network.tailscale_doctor import check_tailscale_health


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-Agent Network Doctor & Generator")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Verify Tailscale Split-Tunnel compliance")
    p_check.add_argument("--peer-ip", default=None, help="Peer Tailscale IP to ping")
    p_check.add_argument("--allow-loopback-dev", action="store_true", help="Allow localhost dev mode")

    p_gen = sub.add_parser("gen-acl", help="Generate Tailscale ACL & routing rules")
    p_gen.add_argument("--remote-ip", default="100.100.10.1")
    p_gen.add_argument("--local-ip", default="100.100.10.2")
    p_gen.add_argument("--port", type=int, default=8443)

    p_tls = sub.add_parser("gen-tls", help="Generate internal CA and node TLS certificate")
    p_tls.add_argument("--out-dir", type=Path, required=True)
    p_tls.add_argument("--cn", default="ma-remote-brain")
    p_tls.add_argument("--san-ip", action="append", default=["127.0.0.1"])

    args = parser.parse_args(argv)
    if args.command == "check":
        report = check_tailscale_health(peer_ip=args.peer_ip, allow_loopback_dev=args.allow_loopback_dev)
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0 if report.public_route_preserved else 2

    if args.command == "gen-acl":
        payload = {
            "tailscale_acl": generate_tailscale_acl(brain_port=args.port),
            "routing_rules": generate_private_subnet_routing_rules(
                remote_tailscale_ip=args.remote_ip,
                local_tailscale_ip=args.local_ip,
            ),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "gen-tls":
        created = generate_internal_ca_and_node_cert(args.out_dir, node_cn=args.cn, san_ips=args.san_ip)
        print(json.dumps({k: str(v) for k, v in created.items()}, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
