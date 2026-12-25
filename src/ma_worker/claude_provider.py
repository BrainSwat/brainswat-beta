"""Where the user's Claude Code sends its requests, when that is set in the CLI's own user settings.

Switchers such as CC Switch, and the set-up guides of other providers, write the address, the key and the model names
into the `env` block of `~/.claude/settings.json`. An executor run leaves the user settings out on purpose (B40: no
hooks, permissions or plugins of the user), which also left out the sign-in: `claude auth status` said signed in and
every task failed with "Not logged in". So a run gets these variables, and only these, in its own environment.

The values hold a key: they go into the child process and to the provider's own address, never into a log, a report
or a command line.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

_PROVIDER_VARS = re.compile(
    r"ANTHROPIC_[A-Z0-9_]+|AWS_[A-Z0-9_]+|CLAUDE_CODE_USE_[A-Z0-9_]+|CLAUDE_CODE_SKIP_[A-Z0-9_]+_AUTH|CLOUD_ML_REGION"
    r"|CLAUDE_CODE_(OAUTH_TOKEN|SUBAGENT_MODEL|EFFORT_LEVEL|MAX_CONTEXT_TOKENS|MAX_OUTPUT_TOKENS|AUTO_COMPACT_WINDOW"
    r"|DISABLE_EXPERIMENTAL_BETAS|ATTRIBUTION_HEADER)|API_TIMEOUT_MS|(HTTPS?|NO)_PROXY|NODE_EXTRA_CA_CERTS"
)
_MODEL_VARS = (
    "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
)
_LIST_TIMEOUT_SEC = 6.0
_MAX_MODELS = 100


def provider_env() -> dict[str, str]:
    """The provider variables of the user's Claude Code settings, read anew for every run so that a switch counts
    from the next task. Empty when there are none."""
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Could not read the user's Claude Code settings (%s)", type(exc).__name__)
        return {}
    env = settings.get("env") if isinstance(settings, dict) else None
    return {
        key: str(value) for key, value in (env.items() if isinstance(env, dict) else ())
        if _PROVIDER_VARS.fullmatch(key) and isinstance(value, (str, int)) and str(value).strip()
    }


def run_env() -> dict[str, str]:
    """What a run of Claude Code, a task's or the planner's, gets on top of its environment. Another provider also gets
    every tool up front: tools that load on demand need a protocol which compatible APIs may lack, and the planner
    would then never find its dispatch tools."""
    env = provider_env()
    base = env.get("ANTHROPIC_BASE_URL") or os.environ.get("ANTHROPIC_BASE_URL") or ""
    host = urlsplit(base).hostname or ""
    if host and host != "anthropic.com" and not host.endswith(".anthropic.com") and "ENABLE_TOOL_SEARCH" not in os.environ:
        env["ENABLE_TOOL_SEARCH"] = "false"
    return env


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # the key goes to the configured address only


def _list_urls(base: str) -> list[str]:
    """Where a provider with an Anthropic-compatible address lists its models: beside that API, or at its root
    (DeepSeek: `https://api.deepseek.com/models`)."""
    parts = urlsplit(base.rstrip("/"))
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return []
    root = parts.path.removesuffix("/anthropic")
    paths = [f"{parts.path}/v1/models", *([f"{root}/models", f"{root}/v1/models"] if root != parts.path else [])]
    return [urlunsplit((parts.scheme, parts.netloc, path, "", "")) for path in paths]


def provider_models(env: dict[str, str]) -> list[str]:
    """The model names of another provider: those the settings name, then the ones the provider lists. Empty when
    Claude Code talks to Anthropic, whose own names the CLI knows."""
    base = env.get("ANTHROPIC_BASE_URL", "").strip()
    if not base:
        return []
    models = [env[name].strip() for name in _MODEL_VARS if env.get(name)]
    key = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or ""
    opener = urllib.request.build_opener(NoRedirect)
    for url in _list_urls(base) if key else []:
        request = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {key}", "x-api-key": key, "anthropic-version": "2023-06-01",
            "Accept": "application/json",
        })
        try:
            with opener.open(request, timeout=_LIST_TIMEOUT_SEC) as answer:
                listed = json.loads(answer.read(2_000_000))
            found = [str(item["id"]) for item in listed["data"] if isinstance(item, dict) and item.get("id")]
        except urllib.error.HTTPError:
            continue  # not this path
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.debug("The provider did not list its models (%s)", type(exc).__name__)
            break
        if found:
            models += found
            break
    return [name for name in dict.fromkeys(models) if len(name) <= 80][:_MAX_MODELS]
