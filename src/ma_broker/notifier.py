"""Pluggable Webhook Notifier (Feishu, DingTalk, WeCom, Telegram, Generic JSON)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from ma_core.phone_notify import chat_message
from ma_core.security import SecretResolutionError, resolve_secret_ref, sign_hmac_headers


DEFAULT_EVENT_FILTER = {
    "run.paused_circuit_open",
    "run.paused_environment",
    "run.completed",
    "run.milestone_completed",
    "worker.offline",
    "brain.wakeup_failed",
    "brain.turns_circuit_open",
    "task.failed_exhausted",
}


class WebhookNotifier:
    """Delivers audit events to configured webhook providers with retry backoff."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    @staticmethod
    def should_deliver(webhook_cfg: dict[str, Any], event: dict[str, Any]) -> bool:
        subscribed = webhook_cfg.get("events") or list(DEFAULT_EVENT_FILTER)
        etype = event.get("event_type", "")
        severity = event.get("severity", "INFO")
        return etype in subscribed or f"severity:{severity}" in subscribed or "*" in subscribed

    @staticmethod
    def format_payload(provider: str, event: dict[str, Any], secret: str | None = None) -> tuple[str, dict[str, str], dict[str, Any]]:
        """Return (query_params_suffix, headers, json_body) formatted for each platform."""
        title = f"[{event['severity']}] {event['project_id']} · {event['event_type']}"
        text_body = (
            f"**{title}**\n"
            f"- 摘要: {event['summary']}\n"
            f"- Run: `{event.get('run_id') or '-'}` | Task: `{event.get('task_id') or '-'}`\n"
            f"- 时间: `{event['occurred_at']}`"
        )
        headers: dict[str, str] = {"Content-Type": "application/json"}

        if provider != "generic_json":
            colors = {"CRITICAL": "red", "WARN": "orange", "SUCCESS": "green", "INFO": "blue"}
            if provider == "telegram":
                text_body = f"{title}\n{event['summary']}\nRun: {event.get('run_id') or '-'} | Task: {event.get('task_id') or '-'}"
            query_suffix, body = chat_message(
                provider, title, text_body, secret=secret, color=colors.get(event["severity"], "blue"),
            )
            return query_suffix, headers, body

        # generic_json (matches ma_core/schemas/event-and-webhook.schema.json)
        if secret:
            raw_bytes = json.dumps(event, ensure_ascii=False).encode("utf-8")
            headers.update(sign_hmac_headers(secret, "POST", "/webhook", raw_bytes))
        return "", headers, event

    async def deliver_event(self, project_config: dict[str, Any], event: dict[str, Any]) -> list[dict[str, Any]]:
        webhooks = project_config.get("notifications", {}).get("webhooks", [])
        if not webhooks:
            return []

        results: list[dict[str, Any]] = []
        async with httpx.AsyncClient(transport=self._transport, timeout=8.0) as client:
            for hook in webhooks:
                if not self.should_deliver(hook, event):
                    continue
                try:
                    url = resolve_secret_ref(f"env:{hook['url_env']}")
                except SecretResolutionError as exc:
                    results.append({"id": hook["id"], "delivered": False, "error": str(exc)})
                    continue

                secret: str | None = None
                if hook.get("secret_env"):
                    try:
                        secret = resolve_secret_ref(f"env:{hook['secret_env']}")
                    except SecretResolutionError:
                        secret = None

                qs, headers, payload = self.format_payload(hook["provider"], event, secret)
                target_url = f"{url}{'&' if '?' in url else '?'}{qs}" if qs else url

                delivered = False
                last_err = ""
                for attempt in range(3):
                    try:
                        resp = await client.post(target_url, headers=headers, json=payload)
                        if 200 <= resp.status_code < 300:
                            delivered = True
                            break
                        last_err = f"HTTP {resp.status_code}"
                    except httpx.HTTPError as exc:
                        last_err = str(exc)
                    await asyncio.sleep(0.2 * (attempt + 1))

                results.append({"id": hook["id"], "delivered": delivered, "error": last_err or None})
        return results
