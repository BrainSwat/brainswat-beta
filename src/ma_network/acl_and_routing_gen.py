"""Generators for Tailscale ACL JSON, private-CIDR direct routing rules, and internal TLS certs."""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def generate_tailscale_acl(
    *,
    brain_port: int = 8443,
    extra_ports: list[int] | None = None,
    brain_tag: str = "tag:ma-remote-brain",
    worker_tag: str = "tag:ma-local-worker",
) -> dict[str, Any]:
    """Generate least-privilege Tailscale ACL JSON permitting Worker -> Brain ports only."""
    ports = [brain_port, *(extra_ports or [])]
    dst_entries = [f"{brain_tag}:{p}" for p in dict.fromkeys(ports)]
    return {
        "tagOwners": {
            brain_tag: ["autogroup:admin"],
            worker_tag: ["autogroup:admin"],
        },
        "acls": [
            {
                "action": "accept",
                "src": [worker_tag],
                "dst": dst_entries,
            }
        ],
    }


def generate_private_subnet_routing_rules(
    *,
    remote_tailscale_ip: str = "100.100.10.1",
    local_tailscale_ip: str = "100.100.10.2",
) -> dict[str, Any]:
    """Generate Split-Tunnel private-CIDR direct-connect guidance and rule snippets."""
    return {
        "tailscale_command": (
            "tailscale up --accept-dns=false --accept-routes=false --advertise-exit-node=false"
        ),
        "private_cidr": "100.64.0.0/10",
        "nodes": {
            "remote_brain_ip": remote_tailscale_ip,
            "local_worker_ip": local_tailscale_ip,
        },
        "direct_cidr_rules": [
            "IP-CIDR,100.64.0.0/10,DIRECT",
            f"IP-CIDR,{remote_tailscale_ip}/32,DIRECT",
            f"IP-CIDR,{local_tailscale_ip}/32,DIRECT",
        ],
        "no_proxy_env": f"100.64.0.0/10,{remote_tailscale_ip},{local_tailscale_ip},localhost,127.0.0.1",
    }


def generate_internal_ca_and_node_cert(
    output_dir: Path,
    *,
    node_cn: str = "ma-remote-brain",
    san_ips: list[str] | None = None,
    valid_days: int = 365,
) -> dict[str, Path]:
    """Create a self-signed internal CA and a node TLS cert with IP SANs for Tailscale HTTPS."""
    output_dir.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc)

    # 1. Internal CA key & self-signed cert
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Multi-Agent Internal CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=valid_days * 3))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    # 2. Server / Node key & cert signed by CA
    node_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    node_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, node_cn)])
    san_entries: list[x509.GeneralName] = [x509.DNSName("localhost")]
    for raw_ip in san_ips or ["127.0.0.1"]:
        san_entries.append(x509.IPAddress(ipaddress.ip_address(raw_ip)))

    node_cert = (
        x509.CertificateBuilder()
        .subject_name(node_name)
        .issuer_name(ca_name)
        .public_key(node_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=valid_days))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    paths = {
        "ca_cert": output_dir / "ca.crt.pem",
        "ca_key": output_dir / "ca.key.pem",
        "node_cert": output_dir / f"{node_cn}.crt.pem",
        "node_key": output_dir / f"{node_cn}.key.pem",
    }
    paths["ca_cert"].write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    paths["ca_key"].write_bytes(
        ca_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    paths["node_cert"].write_bytes(node_cert.public_bytes(serialization.Encoding.PEM))
    paths["node_key"].write_bytes(
        node_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return paths


def format_acl_json(acl: dict[str, Any]) -> str:
    return json.dumps(acl, ensure_ascii=False, indent=2)
