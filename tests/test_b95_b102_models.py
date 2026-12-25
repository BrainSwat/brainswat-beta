from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve_routes.live_nodes import register_live_node_routes
from ma_worker import discovery
from ma_worker.adapters.base import WorkerCapabilityProfile


CLAUDE_HELP = """Usage: claude [options] [command] [prompt]

Options:
  --fallback-model <model>                          Enable automatic fallback to 'haiku'
  --model <model>                                   Model for the current session. Provide an alias for the latest model
                                                    (e.g. 'fable', 'opus', or 'sonnet') or a model's full name (e.g. 'claude-sonnet-4-6').
  --output-format <format>                          Output format (choices: "text", "json", "stream-json")
"""


@pytest.mark.parametrize("help_text,expected", [
    (CLAUDE_HELP, ["fable", "opus", "sonnet"]),
    ("  --model <model>   Choose a model (e.g. 'claude-sonnet-4-6').", []),
    ("  --fallback-model <model>  Use an alias (e.g. 'haiku').", []),
])
def test_claude_help_aliases(help_text, expected):
    assert discovery._parse_claude_model_aliases(help_text) == expected


FAKE_APP_SERVER = """import json
import sys

def read():
    return json.loads(sys.stdin.readline())

def send(response):
    print(json.dumps(response), flush=True)

assert sys.argv[1:] == ["app-server"]
request = read()
assert request["method"] == "initialize" and request["params"]["clientInfo"]["name"]
send({"id": request["id"], "result": {"userAgent": "codex-cli/test"}})
assert read() == {"method": "initialized"}
request = read()
assert request["method"] == "model/list"
scenario = "SCENARIO"
if scenario == "timeout":
    sys.stdin.read()
elif scenario == "error":
    send({"id": request["id"], "error": {"code": -32601, "message": "Method not found"}})
elif scenario == "empty":
    send({"id": request["id"], "result": {"data": [], "nextCursor": None}})
else:
    send({"method": "account/updated", "params": {}})
    send({"id": request["id"], "result": {
        "data": [{"id": "gpt-test", "model": "gpt-test"}, {"id": "hidden-test", "hidden": True}],
        "nextCursor": "page-2",
    }})
    request = read()
    assert request["method"] == "model/list" and request["params"]["cursor"] == "page-2"
    send({"id": request["id"], "result": {"data": [{"id": "gpt-other"}], "nextCursor": None}})
sys.stdin.read()
"""


@pytest.mark.parametrize("scenario,expected", [
    ("success", ["gpt-test", "gpt-other"]),
    ("empty", []),
    ("error", ["cached-model"]),
    ("timeout", ["cached-model"]),
])
def test_codex_models_prefer_app_server_and_fall_back_to_cache(tmp_path, monkeypatch, scenario, expected):
    script = tmp_path / "fake_app_server.py"
    script.write_text(FAKE_APP_SERVER.replace("SCENARIO", scenario), encoding="utf-8")
    (tmp_path / "models_cache.json").write_text('{"models": [{"slug": "cached-model"}]}', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(discovery, "_MODEL_CACHE", {})
    if scenario == "timeout":
        monkeypatch.setattr(discovery, "_CLI_DISCOVERY_TIMEOUT_SEC", 0.5)
    spawn = discovery.spawn_managed_process
    servers = []

    async def launch(command, **kwargs):
        assert command == [sys.executable, "app-server"]
        server = await spawn([command[0], str(script), *command[1:]], **kwargs)
        servers.append(server)
        return server

    monkeypatch.setattr(discovery, "spawn_managed_process", launch)

    async def exercise():
        assert await discovery.discover_codex_cli_models(sys.executable) == expected
        assert await discovery.discover_codex_cli_models(sys.executable) == expected
        assert discovery.discover_cli_models("codex", sys.executable) == ["cached-model"]

    asyncio.run(exercise())
    assert len(servers) == 1
    assert servers[0].proc.returncode is not None


def test_cli_version_is_short_and_cached(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="v1.0 " + "x" * 50 + "\nsecond line", stderr="")

    monkeypatch.setattr(discovery.subprocess, "run", run)
    monkeypatch.setattr(discovery, "_CLI_VERSION_CACHE", {})
    assert discovery.discover_cli_version("example-cli") == "v1.0 " + "x" * 35
    assert discovery.discover_cli_version("example-cli") == "v1.0 " + "x" * 35
    assert calls == [["example-cli", "--version"]]
    monkeypatch.setattr(discovery.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1))
    assert discovery.discover_cli_version("unknown-cli") == ""


def test_registering_again_does_not_start_every_cli_again_until_one_is_updated(tmp_path, monkeypatch):
    program, started = tmp_path / "opencode", []
    program.write_text("1.2.3")

    def probe(path, *args, **kwargs):
        started.append(path)
        return program.read_text()

    monkeypatch.setattr(discovery.shutil, "which", {"opencode": str(program)}.get)
    monkeypatch.setattr(discovery, "_probe_version", probe)

    def version():
        return next(t["version"] for t in discovery.discover_host_tools(include_mock=False) if t["binary"] == "opencode")

    assert [version(), version()] == ["1.2.3", "1.2.3"]
    assert started == [str(program)]
    program.write_text("1.2.40")  # by the user, in a terminal: the page must not go on offering the update
    assert version() == "1.2.40"


@pytest.mark.parametrize("legacy", [False, True])
def test_live_executor_save_validates_reported_models_and_returns_version(tmp_path, legacy):
    cfg = BrokerConfig(data_dir=tmp_path)
    storage = BrokerStorage(cfg.db_path)
    try:
        sched = BrokerScheduler(storage, cfg)
        codex = WorkerCapabilityProfile("test-codex", "codex", "cli_exec", "READY", [])
        codex.available_models = ["gpt-test", "gpt-other"]
        codex.cli_version = "codex-cli 1.2.3"
        codex_registration = codex.to_registration_dict()
        assert codex_registration["models_exhaustive"] is True
        if legacy:
            del codex_registration["models_exhaustive"]
        claude = WorkerCapabilityProfile(
            "test-claude", "claude_code", "cli_exec", "READY", [],
            available_models=["opus", "sonnet"], models_exhaustive=False,
        )
        mock = WorkerCapabilityProfile("test-mock", "mock", "mock", "READY", [])
        sched.register_worker({
            "schema_version": "1.0", "node_id": "test-node", "host_os": "linux", "reported_at": utc_now_iso(),
            "executors": [codex_registration, claude.to_registration_dict(), mock.to_registration_dict()],
        })
        app = FastAPI()
        register_live_node_routes(app, cfg=cfg, sched=sched, get_embedded_node_id=lambda: None)

        async def exercise():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                path = "/api/live/nodes/test-node/executors"
                body = {"agent_id": "test-codex", "executor_type": "codex"}
                accepted = await client.post(path, json={**body, "model_hint": "gpt-other"})
                assert accepted.status_code == 200
                invalid = await client.post(path, json={**body, "model_hint": "gpt-unknown"})
                assert invalid.status_code == 400
                assert all(word in invalid.json()["detail"] for word in ("test-codex", "gpt-test", "gpt-other"))
                overview = (await client.get("/api/live/nodes")).json()["nodes"][0]
                assert overview["executors"][0]["cli_version"] == "codex-cli 1.2.3"
                assert overview["executors"][1]["cli_version"] == ""
                assert overview["executors"][1]["models_exhaustive"] is False
                configured = next(e for e in overview["configured_executors"] if e["agent_id"] == "test-codex")
                assert configured["model_hint"] == "gpt-other"

                default = await client.post(path, json={**body, "model_hint": ""})
                assert default.status_code == 200
                custom = await client.post(path, json={
                    "agent_id": "test-claude", "executor_type": "claude_code", "model_hint": "claude-opus-5-5",
                })
                assert custom.status_code == 200
                assert custom.json()["executor"]["model_hint"] == "claude-opus-5-5"
                no_list = await client.post(path, json={
                    "agent_id": "test-mock", "executor_type": "mock", "model_hint": "custom-model",
                })
                assert no_list.status_code == 200
                assert no_list.json()["executor"]["model_hint"] == "custom-model"

        asyncio.run(exercise())
    finally:
        storage.close()


def test_a_refresh_asks_the_cli_again_and_a_failed_one_keeps_the_list(monkeypatch):
    answers = [(0, "model-a"), (0, "model-a\nmodel-b"), (1, "")]
    monkeypatch.setattr(discovery, "_MODEL_CACHE", {})
    monkeypatch.setattr(discovery.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        discovery.subprocess, "run",
        lambda *_a, **_k: SimpleNamespace(**dict(zip(("returncode", "stdout"), answers.pop(0)))),
    )
    assert discovery.discover_cli_models("agy") == discovery.discover_cli_models("agy") == ["model-a"]
    discovery.expire_cli_models("codex")  # another CLI's list
    assert discovery.discover_cli_models("agy") == ["model-a"]
    for _ in range(2):
        discovery.expire_cli_models("agy")
        assert discovery.discover_cli_models("agy") == ["model-a", "model-b"]
    assert answers == []
