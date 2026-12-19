"""F39: operator-facing server text follows the Studio UI language (header), stored and Worker messages are
rendered by the reader, and the catalog has both languages for every key."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx
import pytest

import ma_studio
from helpers import sample_project_cfg, sample_task
from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.messages import MESSAGES, msg, placeholders, text
from ma_core.serve import create_unified_app
from ma_worker.env_mcp import probe_env_from_worker
from tests.studio.test_theme_tokens import NODE_BIN

PROJECT = "f39"
WORKER = "local-mock-1"
JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"


def test_every_message_has_both_languages_with_the_same_placeholders():
    for key, pair in MESSAGES.items():
        assert isinstance(pair, tuple) and len(pair) == 2, key
        zh, en = pair
        assert zh.strip() and en.strip(), key
        assert placeholders(zh) == placeholders(en), key


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, anyio_backend):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path), auto_seed_project=False)
    app.state.scheduler.register_project(sample_project_cfg(PROJECT))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            yield app, client
    finally:
        app.state.storage.close()


@pytest.mark.anyio
async def test_dispatch_validation_error_follows_the_studio_language(broker):
    _, client = broker
    task = sample_task(project_id=PROJECT, run_id="r-lang", task_id="t-one", title="One task", target_agent=WORKER)
    task["verification"]["commands"][0]["cmd"] = "python -m pytest | tee out.txt"
    body = {"project_id": PROJECT, "run_id": "r-lang", "title": "Batch", "tasks": [task]}

    english = await client.post("/api/live/runs", json=body)
    chinese = await client.post("/api/live/runs", json=body, headers={"X-BSwat-Lang": "zh"})

    assert english.status_code == chinese.status_code == 400
    assert 'Shell syntax requires "shell": true' in english.json()["detail"]
    assert '请设置 "shell": true' in chinese.json()["detail"]


def test_worker_env_probe_sends_its_detail_as_a_message():
    probe = probe_env_from_worker({"id": "e1", "env_type": "teleporter"})
    assert probe["detail"] == "Unsupported environment type: teleporter"
    assert text(probe["detail_i18n"], "zh") == "暂不支持的环境类型: teleporter"


def test_studio_renders_a_worker_probe_message_and_agents_get_english(tmp_path, monkeypatch):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path), auto_seed_project=False)
    sched = app.state.scheduler
    enqueue = sched.enqueue_node_diagnostic
    parts = [msg("probe.tcp_ok", host="h", port=22), msg("probe.env.ssh_ok", via="h")]
    probes = iter([
        {"ok": True, "detail": "old Worker text"},  # a Worker older than F39: plain text, shown as it is
        {"ok": True, "detail": text(parts, "en"), "detail_i18n": parts},
        {"ok": True, "detail": text(parts, "en"), "detail_i18n": parts},
    ])

    def complete(*, node_id, kind, payload):
        diag = enqueue(node_id=node_id, kind=kind, payload=payload)
        sched.record_diagnostic_result(diag_id=diag["diag_id"], result={
            "status": "PASSED", "checks": [{"probe": next(probes)}],
        })
        return diag

    monkeypatch.setattr(sched, "enqueue_node_diagnostic", complete)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            state = (await client.get("/api/state")).json()
            state["inventory"]["envs"] = [{
                "id": "e1", "kind": "env", "name": "Env", "env_type": "ssh", "worker_node_id": "node-x",
            }]
            state["canvases"][0]["cards"].append({"entity_id": "e1", "kind": "env", "x": 0, "y": 0})
            assert (await client.put("/api/state", json=state)).status_code == 200
            zh = {"X-BSwat-Lang": "zh"}
            old = (await client.post("/api/envs/e1/probe", headers=zh)).json()["probe"]
            new = (await client.post("/api/envs/e1/probe", headers=zh)).json()["probe"]
            agent = (await client.post("/api/live/env/probe", json={"env_id": "e1"})).json()
            return old, new, agent

    try:
        old, new, agent = asyncio.run(run())
    finally:
        app.state.storage.close()
    assert old["detail"] == "[via node-x] old Worker text"
    assert new["detail"] == "[via node-x] TCP h:22 连通正常 · SSH 免密认证通过 (h)"
    assert agent["detail"] == "TCP h:22 is reachable · SSH key authentication works (h)"
    assert "detail_i18n" not in agent


def test_a_worker_brain_session_detail_is_stored_as_a_message(tmp_path):
    config = BrokerConfig(data_dir=tmp_path, allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    sched = BrokerScheduler(storage, config)
    try:
        sched.register_project(sample_project_cfg(PROJECT))
        sched.create_brain("planner", "Planner", [PROJECT])

        def report(**result):
            with storage.transaction() as conn:
                diag = sched._insert_node_diagnostic(
                    conn, "node-1", "brain_session", "planner", {"action": "start", "brain_id": "planner"}, utc_now_iso(),
                )
                conn.execute("UPDATE brains SET driver_diag_id = ? WHERE brain_id = 'planner'", (diag["diag_id"],))
            sched.record_diagnostic_result(diag_id=diag["diag_id"], result={
                "status": "FAILED", "driver_state": "NEEDS_TRUST", **result,
            })

        def detail(lang):
            from ma_core.messages import use_lang

            with use_lang(lang):
                return next(b for b in sched.list_brains() if b["brain_id"] == "planner")["driver_detail"]

        needs_trust = msg("brain.needs_trust", workdir="/w")
        report(driver_detail=text(needs_trust, "en"), driver_detail_i18n=needs_trust)
        assert (detail("en"), detail("zh")) == ("Run claude once in /w and accept the trust prompt", "在 /w 运行一次 claude 并接受信任")
        report(driver_detail="plain text from an older Worker")
        assert detail("zh") == "plain text from an older Worker"
    finally:
        storage.close()


@pytest.mark.skipif(not NODE_BIN, reason="node binary required")
def test_studio_sends_its_language_and_new_projects_start_in_it():
    script = f"""
const fs = require("fs"), vm = require("vm");
const calls = [];
const ctx = {{
  document: {{ getElementById: () => null, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {{}} }},
  window: {{ addEventListener: () => {{}} }}, localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  fetch: async (url, opts) => {{ calls.push(opts.headers); return {{ ok: true, json: async () => ({{}}) }}; }},
  JSON, Object, Array, Set, Map, Promise, String, Number, Boolean, Error, Math, Date, RegExp,
  setTimeout: () => 0, clearTimeout: () => {{}}, setInterval: () => 0, clearInterval: () => {{}},
}};
vm.createContext(ctx);
for (const name of ["i18n.js", "core.js", "project-dialog.js", "inspector-cards.js"]) {{
  vm.runInContext(fs.readFileSync({json.dumps(str(JS_DIR))} + "/" + name, "utf8"), ctx);
}}
// The palette's "+ Project" card, with the canvas helpers it calls stubbed out.
vm.runInContext(`appState.data = {{ inventory: {{ agents: [], projects: [], envs: [] }} }};
  getActiveCanvas = () => ({{ cards: [] }}); placeCardOnCanvas = () => {{}}; scheduleSave = () => {{}};
  renderAll = () => {{}}; showToast = () => {{}};`, ctx);
(async () => {{
  const out = {{}};
  for (const lang of ["en", "zh"]) {{
    vm.runInContext(`setLang("${{lang}}", {{ persist: false, rerender: false }})`, ctx);
    await vm.runInContext(`apiFetch("/api/x", {{ method: "POST", headers: {{ "X-Test": "1" }} }})`, ctx);
    const entity = vm.runInContext(`ensureProjectEntity({{ project_id: "p1", config: {{}} }}, "", {{ inventory: {{ projects: [] }} }})`, ctx);
    vm.runInContext(`addNewCard("project")`, ctx);
    const card = vm.runInContext("appState.data.inventory.projects.at(-1)", ctx);
    out[lang] = {{ headers: calls[calls.length - 1], taskLanguage: [entity.task_language, card.task_language] }};
  }}
  process.stdout.write(JSON.stringify(out));
}})();
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["en"]["headers"] == {"Content-Type": "application/json", "X-Test": "1", "X-BSwat-Lang": "en"}
    assert out["zh"]["headers"]["X-BSwat-Lang"] == "zh"
    assert (out["en"]["taskLanguage"], out["zh"]["taskLanguage"]) == (["en", "en"], ["zh-CN", "zh-CN"])
