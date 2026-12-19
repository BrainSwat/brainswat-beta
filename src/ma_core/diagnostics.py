"""The diagnostics file a user attaches to a bug report: `bswat diagnostics` and Studio's "Report a problem".

It is built from a fixed list of fields, never by copying whole records: no task titles, instructions, diffs, file
contents, project names or account details. Known secrets and secret-looking text are masked. Nothing is sent anywhere.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import platform
import re
import sqlite3
import sys
import time
import zipfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from ma_core import version
from ma_core.config import BrokerConfig
from ma_core.security import redact_secrets, redact_url_tokens

NEW_ISSUE_URL = "https://github.com/BrainSwat/brainswat-beta/issues/new"
LOG_TAIL_BYTES = 512 * 1024
MAX_FAILURES = 30
README = """BrainSwat diagnostics

Created on this machine; nothing was sent anywhere. Look through the files before you attach this to a report.

system.json    BrainSwat version, operating system, Python, and each machine's agents with their versions and health
failures.json  The most recent failed attempts: status, agent, and each check's exit code and time
serve.log      The last part of the server's log

Left out on purpose: task titles and instructions, code, diffs, check output, project names and accounts.
Tokens are masked and your home directory is shown as ~. The log can still contain paths and machine names.
"""


def about() -> dict[str, Any]:
    system = platform.system()
    if os.environ.get("WSL_DISTRO_NAME") or "microsoft" in platform.release().lower():
        system = f"WSL ({os.environ.get('WSL_DISTRO_NAME') or 'Linux'})"
    return {
        "version": version.package_version() or "dev",
        "build": version.build_id(),
        "system": f"{system} {platform.release()} {platform.machine()}".strip(),
        "python": platform.python_version(),
        "new_issue_url": NEW_ISSUE_URL,
    }


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _known_secrets(data_dir: Path) -> list[str]:
    """Every long value stored under secrets/, so it is masked whatever it looks like."""
    found: set[str] = set()
    for path in (data_dir / "secrets").glob("*"):
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        try:
            values = list(_strings(json.loads(text)))
        except ValueError:
            values = text.split()
        found.update(value for value in values if len(value) >= 12)
    return sorted(found, key=len, reverse=True)


def _pick(row: Any, *keys: str) -> dict[str, Any]:
    return {key: row[key] for key in keys if isinstance(row, dict) and row.get(key) is not None}


def _nodes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    nodes = []
    for row in conn.execute("SELECT status, last_seen_at, registration_json FROM worker_nodes ORDER BY node_id"):
        info = json.loads(row["registration_json"] or "{}")
        nodes.append({
            "status": row["status"], "last_seen_at": row["last_seen_at"],
            **_pick(info, "host_os", "worker_version", "worker_build"),
            "executors": [
                _pick(item, "executor_type", "health", "health_detail", "cli_version", "model_hint")
                for item in info.get("executors") or []
            ],
        })
    return nodes


def _failures(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT task_id, attempt_no, status, report_json, started_at, finished_at FROM attempts "
        "WHERE status NOT IN ('SUCCESS', 'RUNNING', 'CANCELLED') ORDER BY started_at DESC LIMIT ?", (MAX_FAILURES,),
    )
    failures = []
    for row in rows:
        report = json.loads(row["report_json"] or "{}")
        checks = report.get("verification_results") or []
        failures.append({
            **{key: row[key] for key in ("task_id", "attempt_no", "status", "started_at", "finished_at")},
            "checks": [_pick(check, "exit_code", "duration_ms", "required", "passed") for check in checks],
        })
    return failures


def _log_tail(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - LOG_TAIL_BYTES))
            return stream.read().decode("utf-8", "replace")
    except OSError:
        return "No log file yet.\n"


def build_bundle(data_dir: Path) -> bytes:
    system: dict[str, Any] = {key: value for key, value in about().items() if key != "new_issue_url"}
    failures: list[dict[str, Any]] = []
    database = data_dir / "broker.db"
    if database.exists():
        # A broken database is itself worth reporting, so it must not stop the file from being made.
        try:
            with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                system["nodes"] = _nodes(conn)
                failures = _failures(conn)
        except (sqlite3.Error, ValueError) as exc:
            system["database_error"] = f"{type(exc).__name__}: {exc}"
    secrets, home = _known_secrets(data_dir), str(Path.home())

    def clean(text: str) -> str:
        text = redact_url_tokens(redact_secrets(text, secrets)).replace(home, "~")
        return re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "[EMAIL]", text)

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.txt", README)
        archive.writestr("system.json", clean(json.dumps(system, indent=2, ensure_ascii=False)))
        archive.writestr("failures.json", clean(json.dumps(failures, indent=2, ensure_ascii=False)))
        archive.writestr("serve.log", clean(_log_tail(data_dir / "logs" / "serve.log")))
    return out.getvalue()


def bundle_name() -> str:
    return f"brainswat-diagnostics-{time.strftime('%Y%m%d-%H%M%S')}.zip"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="bswat diagnostics", description="Write a diagnostics file to attach to a bug report. Nothing is sent.",
    )
    parser.add_argument("--data-dir", type=Path, default=BrokerConfig().data_dir,
                        help="The server's data directory (default: %(default)s)")
    parser.add_argument("--out", type=Path, default=None, help="File to write (default: in the current directory)")
    args = parser.parse_args(argv)
    if not args.data_dir.is_dir():
        print(f"No data directory at {args.data_dir}. Pass the --data-dir the server runs with.", file=sys.stderr)
        return 1
    target = args.out or Path(bundle_name())
    target.write_bytes(build_bundle(args.data_dir))
    print(f"Wrote {target.resolve()}\nLook through it, then attach it to your report: {NEW_ISSUE_URL}")
    return 0
