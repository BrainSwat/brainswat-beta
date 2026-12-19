"""CLI entry point `ma-worker`."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import signal
import sys
import threading
from contextlib import ExitStack
from pathlib import Path

import httpx

from ma_core.config import VALID_NETWORK_MODES, WorkerConfig, default_local_root, load_paired_credentials
from ma_worker.daemon import BrokerStartupError, WorkerDaemon, broker_error_reason, broker_origin, pair_with_broker
from ma_worker.worker_log import worker_log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Local Multi-Agent Worker Daemon")
    parser.add_argument("--config", type=Path, default=None, help="Optional path to worker config (.toml/.json)")
    parser.add_argument("--broker-url", default=None, help="Broker URL (e.g. http://127.0.0.1:8443)")
    parser.add_argument("--join", dest="join_token", default=None, help="One-time pairing token from Studio UI (zero-config)")
    parser.add_argument("--node-id", default=None, help="Optional node identifier override")
    parser.add_argument("--local-root", type=Path, default=None, help="Override local worker workspace root")
    parser.add_argument("--network-mode", choices=VALID_NETWORK_MODES, default=None)
    parser.add_argument("--no-mock", action="store_true", help="Disable built-in mock executor discovery and fallback")
    parser.add_argument("--allow-loopback-dev", action="store_true")
    parser.add_argument("--once", action="store_true", help="Register, claim and process one wave, then exit")
    argv = list(sys.argv[1:] if argv is None else argv)
    options_end = argv.index("--") if "--" in argv else len(argv)
    # A raw 24-byte URL-safe token encodes to 32 characters and can look like an option.
    for index in reversed(range(1, options_end)):
        if argv[index - 1] == "--join" and re.fullmatch(r"-[A-Za-z0-9_-]{31}", argv[index]):
            argv[index - 1:index + 1] = [f"--join={argv[index]}"]
    args = parser.parse_args(argv)

    root = (args.local_root or default_local_root()).resolve()
    if args.join_token and not args.broker_url:
        parser.error("--broker-url is required when using --join")

    with ExitStack() as stack:
        cfg = None
        try:
            if args.config and not args.join_token:
                cfg = WorkerConfig.from_file(args.config)
        finally:
            # A broken config can still be diagnosed under the CLI/default root.
            log_root = cfg.local_root if cfg is not None and not args.local_root else root
            stack.enter_context(worker_log(log_root))
        return _run_worker(args, argv, root, cfg)


def _run_worker(args: argparse.Namespace, argv: list[str], root: Path, cfg: WorkerConfig | None) -> int:
    if args.no_mock:
        os.environ["MA_DISABLE_MOCK"] = "1"

    if args.join_token:
        try:
            cfg = asyncio.run(
                pair_with_broker(
                    broker_url=args.broker_url,
                    pairing_token=args.join_token,
                    node_id=args.node_id,
                    local_root=root,
                    network_mode=args.network_mode or ("local" if args.allow_loopback_dev else "lan"),
                )
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            reason = broker_error_reason(exc, [args.join_token])
            address = broker_origin(args.broker_url)
            print(
                f"[ma-worker] Broker pairing failed at {address}: {reason}. "
                "Check the Broker address and generate a fresh pairing command in Studio.",
                file=sys.stderr, flush=True,
            )
            return 1
        print(
            f"Paired node '{cfg.node_id}' with {broker_origin(cfg.broker_url)} "
            f"(credentials saved to {cfg.credentials_path})",
        )
    elif cfg is None:
        paired = load_paired_credentials(root)
        if paired:
            cfg = WorkerConfig(
                node_id=paired["node_id"],
                broker_url=paired["broker_url"],
                local_root=root,
                worker_token_ref=f"literal:{paired['worker_token']}",
                hmac_secret_ref=f"literal:{paired['hmac_secret']}",
                network_mode=paired.get("network_mode", "local"),
                allow_loopback_dev=paired.get("network_mode", "local") != "tailscale",
            )
        else:
            cfg = WorkerConfig(local_root=root)

    if args.broker_url:
        cfg.broker_url = args.broker_url.rstrip("/")
    if args.node_id and not args.join_token:
        cfg.node_id = args.node_id
    if args.local_root:
        cfg.local_root = root
    if args.network_mode:
        cfg.network_mode = args.network_mode
    if args.allow_loopback_dev:
        cfg.allow_loopback_dev = True
    if args.no_mock:
        cfg.enabled_executors = [e for e in cfg.enabled_executors if e.get("executor_type") != "mock"]

    print(
        f"[ma-worker] Starting node='{cfg.node_id}' broker='{broker_origin(cfg.broker_url)}' "
        f"root='{cfg.local_root}' mode='{cfg.network_mode}'",
        flush=True,
    )
    restart_args = list(argv)
    if args.join_token:
        # Pairing is complete. Reopen the saved credentials without recording or replaying the one-time token.
        restart_args = ["--local-root", str(root)]
        if args.network_mode:
            restart_args.extend(["--network-mode", args.network_mode])
        if args.allow_loopback_dev:
            restart_args.append("--allow-loopback-dev")
        if args.no_mock:
            restart_args.append("--no-mock")
        if args.once:
            restart_args.append("--once")
    daemon = WorkerDaemon(cfg)
    daemon.restart_argv = [sys.executable, "-m", "ma_worker.cli", *restart_args]

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        running = asyncio.current_task()
        assert running is not None

        def stop_worker(_signum, _frame) -> None:
            loop.call_soon_threadsafe(running.cancel)

        stop_signals = [signal.SIGTERM]
        if hasattr(signal, "SIGBREAK"):
            stop_signals.append(signal.SIGBREAK)
        previous_handlers = {}
        try:
            if threading.current_thread() is threading.main_thread():
                for sig in stop_signals:
                    previous_handlers[sig] = signal.signal(sig, stop_worker)
            if args.once:
                daemon.verify_network_baseline()
                if await daemon.register_initial():
                    await daemon.run_once()
            else:
                await daemon.run_forever()
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)

    try:
        asyncio.run(_run())
    except (KeyboardInterrupt, asyncio.CancelledError):
        daemon.stop()
    except BrokerStartupError as exc:
        print(f"[ma-worker] {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
