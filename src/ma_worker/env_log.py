"""Local, bounded, owner-only JSONL log for `ma-env` commands and file transfers (B180).

Every `exec_on_env`, `upload_to_env`, `sync_dir_to_env` and `download_from_env` call writes a record on the machine
running `ma-env`, under `<policy_file.parent>/logs/env-commands/`, one file per `ma-env` process. Secrets are
redacted before any truncation; command stdout/stderr and file contents are never recorded.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.secret_files import open_secret_file, protect_secret_acl
from ma_core.security import redact_secrets
from ma_worker.env_lock import ENV_LOCK_CONTEXT_VAR

LOG_SUBDIR = Path("logs") / "env-commands"
MAX_TOTAL_BYTES = 20 * 1024 * 1024  # 20 MB across the entire log directory
MAX_FILE_BYTES = 5 * 1024 * 1024    # 5 MB per log file so one long task cannot crowd out others
MAX_COMMAND_CHARS = 4000
MAX_ERROR_CHARS = 1000
MAX_PATH_CHARS = 500
TRUNCATION_MARKER = "...[truncated]"

_WRITE_LOCK = threading.Lock()

_DIRECT_FIELDS = (
    "call_id",
    "phase",
    "ok",
    "outcome",
    "exit_code",
    "duration_ms",
    "exclusive",
    "relayed",
    "executed_via",
    "files_sent",
    "bytes_sent",
    "files_received",
    "bytes_received",
    "unchanged",
    "deleted",
    "skipped_non_regular",
    "manifest_sha256",
    "elapsed_ms",
)


def log_dir_for_policy(policy_file: Path | None) -> Path | None:
    """Return `<policy_file.parent>/logs/env-commands`, or None when no policy file is configured."""
    if policy_file is None:
        return None
    return policy_file.parent / LOG_SUBDIR


def sanitize_text(text: Any, *, max_chars: int) -> str:
    """Clean UTF-8, redact secrets FIRST, then truncate with a marker so no partial secret leaks."""
    clean = str(text).encode("utf-8", errors="replace").decode("utf-8")
    redacted = redact_secrets(clean)
    if len(redacted) <= max_chars:
        return redacted
    if max_chars <= len(TRUNCATION_MARKER):
        return redacted[:max_chars]
    return redacted[: max_chars - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


def read_task_context(lock_context: str | Path | None = None) -> tuple[str, int | None]:
    """Read `(task_id, attempt_no)` from the task's lock context file; never raises."""
    raw = lock_context or os.environ.get(ENV_LOCK_CONTEXT_VAR, "")
    if not raw:
        return "", None
    try:
        data = json.loads(Path(raw).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "", None
    except Exception:
        return "", None
    task_id = str(data.get("task_id") or "").strip()
    attempt_raw = data.get("attempt_no")
    attempt_no: int | None = None
    if attempt_raw is not None and not isinstance(attempt_raw, bool):
        try:
            attempt_no = int(attempt_raw)
        except (TypeError, ValueError):
            attempt_no = None
    return task_id, attempt_no


def _safe_name_part(value: str, fallback: str, max_len: int = 64) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in value).strip("._-")
    return (safe[:max_len] if safe else fallback)


def _ensure_log_dir(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(log_dir, 0o700)
    else:
        protect_secret_acl(log_dir, directory=True)


def _trim_file_if_needed(path: Path, line_text: str, line_bytes: int, max_file_bytes: int) -> bool:
    """Keep `path` within `max_file_bytes` by dropping oldest lines when needed. Returns True if written."""
    try:
        current_size = path.stat().st_size
    except FileNotFoundError:
        return False
    if current_size + line_bytes <= max_file_bytes:
        return False

    keep_budget = max(0, min(max_file_bytes // 2, max_file_bytes - line_bytes))
    kept = b""
    if keep_budget > 0:
        try:
            existing = path.read_bytes()
        except OSError:
            existing = b""
        if len(existing) <= keep_budget:
            kept = existing
        else:
            tail = existing[-keep_budget:]
            nl = tail.find(b"\n")
            kept = tail[nl + 1 :] if nl != -1 else b""

    kept_text = kept.decode("utf-8", errors="replace").replace("\r", "")
    with open_secret_file(path, flags=os.O_TRUNC) as handle:
        handle.write(kept_text + line_text)
    return True


def _prune_log_dir(log_dir: Path, *, keep_path: Path, max_total_bytes: int) -> None:
    """Delete oldest `*.jsonl` files in `log_dir` until total size is within `max_total_bytes`."""
    entries: list[tuple[float, str, int, Path]] = []
    total = 0
    try:
        candidates = list(log_dir.iterdir())
    except OSError:
        return
    for item in candidates:
        if item.suffix != ".jsonl":
            continue
        try:
            st = item.stat()
        except OSError:
            continue
        entries.append((st.st_mtime, item.name, st.st_size, item))
        total += st.st_size

    if total <= max_total_bytes:
        return

    entries.sort(key=lambda row: (row[0], row[1]))
    for _mtime, _name, size, item in entries:
        if total <= max_total_bytes:
            break
        if item == keep_path:
            continue
        try:
            item.unlink()
            total -= size
        except FileNotFoundError:
            total -= size
        except OSError:
            continue


def write_env_log(
    log_dir: Path | None,
    record: dict[str, Any],
    *,
    lock_context: str | Path | None = None,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
    pid: int | None = None,
) -> Path | None:
    """Append one sanitized JSONL record for a command or file transfer; never raises."""
    if log_dir is None:
        return None
    try:
        ctx_task_id, ctx_attempt_no = read_task_context(lock_context)
        task_id = str(record["task_id"]) if "task_id" in record and record["task_id"] is not None else ctx_task_id
        attempt_no = record["attempt_no"] if "attempt_no" in record else ctx_attempt_no

        at = utc_now_iso()
        entry: dict[str, Any] = {
            "at": at,
            "task_id": task_id,
            "attempt_no": attempt_no,
            "agent_id": str(record.get("agent_id") or ""),
            "env_id": sanitize_text(record.get("env_id") or "", max_chars=MAX_PATH_CHARS),
            "op": str(record.get("op") or ""),
        }
        if "command" in record and record["command"] is not None:
            entry["command"] = sanitize_text(record["command"], max_chars=MAX_COMMAND_CHARS)
        for key in _DIRECT_FIELDS:
            if key in record and record[key] is not None:
                entry[key] = record[key]
        for key in ("local_path", "remote_path"):
            if key in record and record[key] is not None:
                entry[key] = sanitize_text(record[key], max_chars=MAX_PATH_CHARS)
        if "error" in record and record["error"] is not None and str(record["error"]):
            entry["error"] = sanitize_text(record["error"], max_chars=MAX_ERROR_CHARS)

        line_text = json.dumps(entry, ensure_ascii=False).encode("utf-8", errors="replace").decode("utf-8") + "\n"
        line_bytes = len(line_text.encode("utf-8"))

        date_part = at[:10].replace("-", "")
        task_part = _safe_name_part(task_id, "no-task")
        attempt_part = f"-a{attempt_no}" if attempt_no is not None else ""
        proc_pid = os.getpid() if pid is None else pid
        file_path = log_dir / f"{date_part}-{task_part}{attempt_part}-pid{proc_pid}.jsonl"

        with _WRITE_LOCK:
            _ensure_log_dir(log_dir)
            if not _trim_file_if_needed(file_path, line_text, line_bytes, max_file_bytes):
                with open_secret_file(file_path, flags=os.O_APPEND) as handle:
                    handle.write(line_text)
            _prune_log_dir(log_dir, keep_path=file_path, max_total_bytes=max_total_bytes)
        return file_path
    except Exception:
        return None
