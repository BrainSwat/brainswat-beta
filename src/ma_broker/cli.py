"""CLI entry point `ma-broker`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import uvicorn

from ma_broker.server import create_broker_app
from ma_core.operator_auth import mcp_brain_hint
from ma_core.config import VALID_NETWORK_MODES, BrokerConfig, self_url


def register_projects_from_paths(app: object, project_paths: list[Path]) -> list[dict]:
    """Load JSON project manifests and idempotently register them with BrokerScheduler."""
    registered: list[dict] = []
    sched = app.state.scheduler  # type: ignore[attr-defined]
    for path in project_paths:
        cfg_data = json.loads(path.read_text(encoding="utf-8"))
        registered.append(sched.register_project(cfg_data))
    return registered


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the BrainSwat Broker")
    parser.add_argument("--config", type=Path, default=None, help="Path to broker config (.toml/.json)")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--network-mode", choices=VALID_NETWORK_MODES, default=None)
    parser.add_argument("--public-url", default=None, help="Advertised URL for zero-config node pairing commands")
    parser.add_argument("--allow-loopback-dev", action="store_true")
    parser.add_argument(
        "--register-project",
        action="append",
        type=Path,
        default=[],
        help="Path to project manifest JSON to register at startup (repeatable)",
    )
    args = parser.parse_args(argv)

    cfg = BrokerConfig.from_file(args.config) if args.config else BrokerConfig()
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    if args.network_mode:
        cfg.network_mode = args.network_mode
    if args.public_url:
        cfg.public_url = args.public_url.rstrip("/")
    if args.allow_loopback_dev:
        cfg.allow_loopback_dev = True

    app = create_broker_app(cfg)
    if args.register_project:
        register_projects_from_paths(app, args.register_project)

    print(mcp_brain_hint(cfg, self_url(cfg)), flush=True)
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
