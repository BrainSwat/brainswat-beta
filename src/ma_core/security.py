"""Zero-plaintext credential resolution, HMAC-SHA256 anti-replay auth, and log redaction."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from pathlib import Path


class SecretResolutionError(RuntimeError):
    """Raised when a configured secret reference cannot be resolved."""


NAMED_SECRET_PATTERNS = (
    ("api_key_prefix", re.compile(r"(?i)(?<![A-Za-z0-9])(sk-[a-z0-9_-]{16,})")),
    ("anthropic_api_key", re.compile(r"(?i)(?<![A-Za-z0-9])(sk-ant-[a-z0-9_-]{16,})")),
    ("github_token", re.compile(r"(?i)(?<![A-Za-z0-9])(gh[pousr]_[A-Za-z0-9]{20,})")),
    ("bearer_token", re.compile(r"(?i)(?<![A-Za-z0-9])(Bearer\s+[A-Za-z0-9._\-=/+]{12,})")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("credential_assignment", re.compile(
        r"(?i)(api[_-]?key|secret|password|token)\s*[:=]\s*(?:"
        r"(?P<quote>['\"])[A-Za-z0-9._\-=/+]{12,}(?P=quote)|"
        # Unquoted candidates need a digit and must end before any call or subscript.
        r"(?![a-z_]\w*(?:[ \t]*\.[ \t]*[a-z_]\w*)+(?![A-Za-z0-9._\-=/+]))"
        r"(?=[A-Za-z0-9._\-=/+]*[0-9])[A-Za-z0-9._\-=/+]{12,}"
        r"(?![A-Za-z0-9._\-=/+]|\s*[(\[])"
        r")"
    )),
)
SECRET_PATTERNS = [pattern for _, pattern in NAMED_SECRET_PATTERNS]


def resolve_secret_ref(ref: str, *, default: str | None = None) -> str:
    """Resolve non-plaintext credential references (`env:NAME`, `file:/path`, `literal:val`)."""
    cleaned = (ref or "").strip()
    if not cleaned:
        if default is not None:
            return default
        raise SecretResolutionError("Empty secret reference")

    if cleaned.startswith("env:"):
        var_name = cleaned[4:].strip()
        val = os.environ.get(var_name)
        if val:
            return val
        if default is not None:
            return default
        raise SecretResolutionError(f"Environment variable '{var_name}' is not set")

    if cleaned.startswith("file:"):
        secret_path = Path(cleaned[5:].strip()).expanduser()
        if secret_path.is_file():
            return secret_path.read_text(encoding="utf-8").strip()
        if default is not None:
            return default
        raise SecretResolutionError(f"Secret file '{secret_path}' does not exist")

    if cleaned.startswith("literal:"):
        # Explicit literal prefix intended strictly for local tests / ephemeral fixtures.
        return cleaned[8:]

    if default is not None:
        return default
    raise SecretResolutionError(
        f"Unsupported secret reference '{cleaned}'; expected env:<VAR>, file:<PATH>, or literal:<VAL>"
    )


def hmac_body_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def sign_hmac_headers(
    secret: str,
    method: str,
    path: str,
    body: bytes = b"",
    *,
    timestamp: int | None = None,
) -> dict[str, str]:
    ts = str(timestamp if timestamp is not None else int(time.time()))
    canonical = f"{method.upper()}\n{path}\n{ts}\n{hmac_body_digest(body)}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return {
        "X-MA-Timestamp": ts,
        "X-MA-Signature": f"hmac-sha256={sig}",
    }


def verify_hmac_headers(
    secret: str,
    method: str,
    path: str,
    body: bytes,
    timestamp_header: str | None,
    signature_header: str | None,
    *,
    max_skew_sec: int = 60,
    now: int | None = None,
) -> tuple[bool, str]:
    if not timestamp_header or not signature_header:
        return False, "Missing X-MA-Timestamp or X-MA-Signature"

    try:
        ts_val = int(timestamp_header.strip())
    except ValueError:
        return False, "Invalid X-MA-Timestamp"

    current = now if now is not None else int(time.time())
    if abs(current - ts_val) > max_skew_sec:
        return False, f"Timestamp outside ±{max_skew_sec}s replay window"

    sig_clean = signature_header.strip()
    if sig_clean.startswith("hmac-sha256="):
        sig_clean = sig_clean[len("hmac-sha256=") :]

    canonical = f"{method.upper()}\n{path}\n{ts_val}\n{hmac_body_digest(body)}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig_clean.lower(), expected.lower()):
        return False, "HMAC signature mismatch"

    return True, "ok"


def env_lock_token(secret: str, task_id: str, lease_id: str) -> str:
    """The token a task's `ma-env` process shows to take Env locks: scoped to one task lease, derived from the
    Worker's HMAC secret, so the agent never sees the Worker's own credentials."""
    message = f"env-lock\n{task_id}\n{lease_id}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


_URL_TOKEN = re.compile(r"""([?&](?:token|login_code)=)[^&\s"'<>]+""")


def redact_url_tokens(text: str) -> str:
    """Mask the operator token or sign-in code of a Studio login link."""
    return _URL_TOKEN.sub(r"\1[REDACTED]", text)


def redact_secrets(text: str, extra_secrets: list[str] | None = None) -> str:
    """Mask potential tokens/keys and any known runtime secrets from text/logs."""
    out = text
    for pat in SECRET_PATTERNS:
        out = pat.sub("[REDACTED_SECRET]", out)
    for sec in extra_secrets or []:
        if sec and len(sec) >= 6:
            out = out.replace(sec, "[REDACTED_SECRET]")
    return out
