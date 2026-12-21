"""Phone notifications (OBS-08): one chat-bot address that gets a message when something waits for the operator.

`<data-dir>/secrets/phone-notify.json` (mode 0600; on Windows an ACL for the current account) holds the address,
which anyone could post to, so it is a secret: it never goes into SQLite, an event, a log or a response, and no
error here quotes it. What is worth a message is decided in `ma_broker/scheduling/operator_notify.py`.

`send` waits on the network: call it off the event loop and outside any database transaction.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ma_core.config import utc_now_iso
from ma_core.secret_files import open_secret_file, protect_secret_acl

FILE_NAME = "phone-notify.json"
PROVIDERS = ("feishu", "dingtalk", "wecom", "telegram", "generic_json")
SEND_TIMEOUT_SEC = 8.0
_lock = threading.Lock()


class PhoneNotifyError(ValueError):
    """Why an address cannot be used or a message was not taken. Never quotes the address."""


def _path(config: Any) -> Path:
    return Path(getattr(config, "data_dir", config)) / "secrets" / FILE_NAME


def read_settings(config: Any) -> dict[str, Any] | None:
    """The saved address with its secret, for sending only; None when there is none."""
    try:
        saved = json.loads(_path(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return saved if isinstance(saved, dict) and saved.get("url") and saved.get("provider") in PROVIDERS else None


def _write(config: Any, settings: dict[str, Any]) -> None:
    path = _path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        protect_secret_acl(path.parent, directory=True)
    else:
        os.chmod(path.parent, 0o700)
    staged = path.with_name(f"{FILE_NAME}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open_secret_file(staged, flags=os.O_TRUNC) as handle:
            json.dump(settings, handle, indent=1, sort_keys=True)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def checked_settings(provider: Any, url: Any, secret: Any = None, *, lang: str = "en") -> dict[str, Any]:
    if provider not in PROVIDERS:
        raise PhoneNotifyError("Unknown service")
    url = str(url or "").strip()
    try:
        parts = urlsplit(url)
        valid = parts.hostname and len(url) <= 2000 and url.isascii() and url.isprintable() and " " not in url
    except ValueError:
        valid = False
    # A home server may speak plain http; the chat services' addresses carry their token and are always https.
    if not valid or parts.scheme not in (("https", "http") if provider == "generic_json" else ("https",)):
        raise PhoneNotifyError("Not a usable address: expected the full https:// address the service gave you")
    secret = str(secret or "").strip()
    if len(secret) > 500:
        raise PhoneNotifyError("The signing secret is too long")
    return {"provider": provider, "url": url, "secret": secret or None, "lang": lang, "set_at": utc_now_iso()}


def save_settings(config: Any, settings: dict[str, Any]) -> None:
    with _lock:
        _write(config, {**settings, "error": None})


def remove_settings(config: Any) -> None:
    with _lock:
        _path(config).unlink(missing_ok=True)


def record_delivery(config: Any, settings: dict[str, Any], error: str | None) -> None:
    """Keep whether the last message got through, for Studio; writes only when that changed."""
    with _lock:
        saved = read_settings(config)
        if saved and saved.get("url") == settings["url"] and saved.get("error") != error:
            _write(config, {**saved, "error": error})


def status(config: Any) -> dict[str, Any]:
    saved = read_settings(config)
    base = {"state": "not_connected", "account": None, "since": None, "reason": None, "message": None}
    if not saved:
        return base
    base.update(state="connected", since=saved.get("set_at"), provider=saved["provider"])
    if saved.get("error"):
        base.update(state="error", reason="not_delivered", message=saved["error"])
    return base


# ------------------------------------------------------------------ messages

def chat_message(
    provider: str, title: str, text: str, *, secret: str | None = None, color: str = "blue",
) -> tuple[str, dict[str, Any]]:
    """(query suffix, JSON body) of one message in a chat service's own format."""
    if provider == "feishu":
        body: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
                "elements": [{"tag": "markdown", "content": text}],
            },
        }
        if secret:
            ts = str(int(time.time()))
            key = f"{ts}\n{secret}".encode("utf-8")
            body["timestamp"] = ts
            body["sign"] = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode("ascii")
        return "", body
    if provider == "dingtalk":
        query = {}
        if secret:
            ts = str(int(time.time() * 1000))
            sign = hmac.new(secret.encode("utf-8"), f"{ts}\n{secret}".encode("utf-8"), hashlib.sha256).digest()
            query = {"timestamp": ts, "sign": base64.b64encode(sign).decode("ascii")}
        return str(httpx.QueryParams(query)), {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
    if provider == "wecom":
        return "", {"msgtype": "markdown", "markdown": {"content": text}}
    return "", {"text": text}


def _refusal(response: httpx.Response) -> str | None:
    """These services answer HTTP 200 and put a refusal (bad signature, missing keyword) in the body."""
    if not 200 <= response.status_code < 300:
        return f"HTTP {response.status_code}"
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    code = next((body[key] for key in ("errcode", "code", "StatusCode") if key in body), 0)
    if code in (0, None) and body.get("ok") is not False:
        return None
    words = body.get("errmsg") or body.get("msg") or body.get("description") or ""
    return f"{code}: {words}"[:200] if words else f"code {code}"


def send(
    settings: dict[str, Any], title: str, lines: list[str], *, link: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Post one message; raises PhoneNotifyError when the service did not take it."""
    provider = settings["provider"]
    if provider == "generic_json":
        query, body = "", {"title": title, "text": "\n".join(lines), "lines": lines, "url": link}
    else:
        mark = "" if provider == "telegram" else "**"
        bullets = [f"- {line}" for line in lines]
        text = "\n".join([f"{mark}{title}{mark}", "", *bullets, *(["", link] if link else [])])
        query, body = chat_message(provider, title, text, secret=settings.get("secret"), color="orange")
    url = settings["url"]
    if query:
        url = f"{url}{'&' if '?' in url else '?'}{query}"
    try:
        with httpx.Client(transport=transport, timeout=SEND_TIMEOUT_SEC) as client:
            error = _refusal(client.post(url, json=body))
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        error = type(exc).__name__  # the message may carry the address
    if error:
        # A service may repeat what it was sent to.
        raise PhoneNotifyError(error.replace(settings["url"], "***"))
