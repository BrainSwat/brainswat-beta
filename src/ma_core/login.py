"""`bswat login`: print the link and the token that sign a browser in to Studio."""

from __future__ import annotations

import argparse
import shlex
import sys

from ma_core import service
from ma_core.config import BrokerConfig
from ma_core.operator_auth import operator_login_url
from ma_core.security import SecretResolutionError, resolve_secret_ref


def service_serve_args(name: str) -> list[str] | None:
    """The `bswat serve` options the installed background service runs with (the reverse of `service.render_unit`)."""
    path = service.unit_path(name)
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("ExecStart="):
            words = [word.replace("$$", "$").replace("%%", "%") for word in shlex.split(line.partition("=")[2])]
            return words[words.index("serve") + 1:] if "serve" in words else None
    return None


def _token(cfg: BrokerConfig, *, own_env: bool) -> str | None:
    """The same lookup the server does: the configured reference, then the file it generated."""
    refs = [f"file:{cfg.data_dir / 'secrets' / 'dashboard_token'}"]
    # A background service does not see this terminal's variables.
    if own_env or not cfg.dashboard_token_ref.startswith("env:"):
        refs.insert(0, cfg.dashboard_token_ref)
    for ref in refs:
        try:
            return resolve_secret_ref(ref)
        except SecretResolutionError:
            continue
    return None


def main(argv: list[str]) -> int:
    from ma_core.serve import parse_serve_args, resolve_config, self_url

    parser = argparse.ArgumentParser(
        prog="bswat login",
        description="Print the link and the token that sign a browser in to Studio.",
        epilog="It finds a server installed with `bswat service install` by itself. For one started by hand, pass the "
               "options it was started with, for example: bswat login --data-dir ~/ma-data --port 8443",
        allow_abbrev=False,
    )
    parser.add_argument("--name", default=service.DEFAULT_NAME, help="Service name (default: bswat)")
    args, given = parser.parse_known_args(argv)
    installed = None if given else service_serve_args(args.name)
    cfg = resolve_config(parse_serve_args(installed if installed is not None else given))
    url = (cfg.public_url or self_url(cfg)).rstrip("/")
    if not cfg.db_path.is_file():
        print(f"No server data in {cfg.data_dir}. Pass the --data-dir the server runs with.", file=sys.stderr)
        return 1
    token = None if installed is not None and cfg.network_mode == "local" else _token(cfg, own_env=installed is None)
    if token is None:
        print(f"This server runs in local mode, which needs no sign-in. On this computer, open {url}/")
        return 0
    print(f"Open this link to sign in:\n  {operator_login_url(url, token)}\n")
    print(f"Or enter this token on the sign-in page:\n  {token}\n")
    print("Keep both private: whoever has them can run commands on your machines.")
    return 0
