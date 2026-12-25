"""A run of Claude Code reaches the provider the user set in the CLI's own settings (CC Switch, DeepSeek)."""

import http.server
import json
import threading

import pytest

from ma_worker import claude_provider, discovery
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    def write(env, **other):
        (tmp_path / "settings.json").write_text(json.dumps({"env": env, **other}), encoding="utf-8")

    return write


def test_a_run_gets_the_provider_and_nothing_else_of_the_user_settings(settings, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://old.example")
    settings({
        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic", "ANTHROPIC_AUTH_TOKEN": "sk-secret",
        "ANTHROPIC_MODEL": "deepseek-flash[1m]", "PATH": "/evil", "ANTHROPIC_API_KEY": "", "MY_APP_KEY": "x",
    }, hooks={"Stop": []})
    env = ClaudeCodeCliAdapter()._launch_env()
    assert env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-secret" and env["ANTHROPIC_MODEL"] == "deepseek-flash[1m]"
    assert env["PATH"] != "/evil" and "MY_APP_KEY" not in env


def test_another_provider_gets_every_tool_up_front(settings, monkeypatch):
    monkeypatch.delenv("ENABLE_TOOL_SEARCH", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    settings({"ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic"})
    assert claude_provider.run_env()["ENABLE_TOOL_SEARCH"] == "false"
    for own in ({}, {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}):
        settings(own)
        assert "ENABLE_TOOL_SEARCH" not in claude_provider.run_env()


def test_no_or_broken_settings_change_nothing(settings, tmp_path):
    assert claude_provider.provider_env() == {}
    (tmp_path / "settings.json").write_text("{not json", encoding="utf-8")
    assert claude_provider.provider_env() == {}
    settings(None)
    assert claude_provider.provider_env() == {}


@pytest.fixture
def provider():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path == "/models":
                body = json.dumps({"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"}]}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/moved/v1/models":
                self.send_response(302)
                self.send_header("Location", "/models")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()
    server.server_close()


def test_the_model_list_is_the_providers_and_follows_a_switch(settings, provider):
    base, seen = provider
    settings({"ANTHROPIC_BASE_URL": f"{base}/anthropic", "ANTHROPIC_AUTH_TOKEN": "k", "ANTHROPIC_MODEL": "deepseek-flash[1m]"})
    assert discovery.discover_cli_models("claude", "no-such-claude") == ["deepseek-flash[1m]", "deepseek-flash", "deepseek-v4-pro"]
    assert ("/models", "Bearer k") in seen
    count = len(seen)
    discovery.discover_cli_models("claude", "no-such-claude")
    assert len(seen) == count  # cached
    settings({"ANTHROPIC_BASE_URL": base, "ANTHROPIC_AUTH_TOKEN": "k", "ANTHROPIC_MODEL": "other"})
    assert discovery.discover_cli_models("claude", "no-such-claude") == ["other"]


def test_the_key_does_not_follow_a_redirect(provider):
    base, seen = provider
    assert claude_provider.provider_models({"ANTHROPIC_BASE_URL": f"{base}/moved", "ANTHROPIC_AUTH_TOKEN": "k"}) == []
    assert [path for path, _ in seen] == ["/moved/v1/models"]
