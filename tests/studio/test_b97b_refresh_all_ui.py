"""B97b: the node hub queues quota refreshes and renders the polled accounts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import ma_studio
from tests.studio.test_i18n_ui import _run_node
from tests.studio.test_theme_tokens import NODE_BIN


JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"


@pytest.mark.skipif(not NODE_BIN, reason="node binary required to execute Studio frontend scripts")
@pytest.mark.parametrize("lang, button, unsupported, summary, error, quota", [
    ("zh", "全部刷新额度", "不能主动刷新", "已发起 1 个，跳过 3 个：限流 1 个、离线 1 个、不能主动刷新 1 个",
     "刷新额度失败：Unavailable", "剩余 72%"),
    ("en", "Refresh all quotas", "No on-demand refresh",
     "Queued 1, skipped 3: 1 rate limited, 1 offline, 1 without on-demand refresh",
     "Could not refresh quotas: Unavailable", "72% left"),
])
def test_node_hub_refresh_all_uses_real_route_and_polled_quota(lang, button, unsupported, summary, error, quota):
    files = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "node-hub.js", "cards.js")]
    result = _run_node(f"""
const fs = require("fs"), vm = require("vm");
const stub = {{ classList: {{ toggle() {{}} }}, addEventListener() {{}} }};
let refreshButton;
const body = {{
  ...stub, dataset: {{}}, querySelectorAll: () => [],
  set innerHTML(markup) {{
    this.markup = markup;
    const props = markup.match(/<button id="btn-nh-refresh-all-quotas"([^>]*)>/)?.[1];
    refreshButton = props === undefined ? null : {{
      disabled: props.includes("disabled"),
      addEventListener(type, listener) {{ this[type] = () => listener({{ currentTarget: this }}); }},
    }};
  }},
}};
const account = (percent) => ({{
  auth_mode: "subscription", checked_at: new Date().toISOString(),
  windows: [{{ name: "5h", remaining_percent: percent }}],
}});
const nodes = [{{
  node_id: "worker-a", node_status: "ONLINE", configured_executors: [{{ agent_id: "codex-agent" }}],
  executors: [
    {{ agent_id: "codex-agent", executor_type: "codex", quota_refresh_supported: true, account: account(28) }},
    {{ agent_id: "claude-agent", executor_type: "claude_code", quota_refresh_supported: false, account: account(99) }},
  ],
}}];
const calls = [], toasts = [];
let finishPost;
const ctx = {{
  document: {{
    getElementById(id) {{
      if (id === "btn-nh-refresh-all-quotas") return refreshButton;
      return id === "node-hub-body" ? body : stub;
    }},
    addEventListener() {{}},
  }},
  isWorkerPlacedOnCanvas: () => false,
  fetch(url, options) {{
    calls.push([url, options.method || "GET"]);
    if (options.method === "POST") return new Promise((resolve) => {{ finishPost = resolve; }});
    return Promise.resolve({{ ok: true, json: async () => ({{ nodes }}) }});
  }},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
ctx.showToast = (message, kind = "info") => toasts.push([message, kind]);
vm.runInContext(`
  setLang({json.dumps(lang)}, {{ persist: false, rerender: false }});
  appState.nodeHub.open = true;
  appState.nodeHub.tab = "executors";
`, ctx);

(async () => {{
  await ctx.refreshNodeHubData();
  const initial = body.markup;
  const request = refreshButton.click();
  const disabled = refreshButton.disabled;
  await refreshButton.click();
  ctx.renderNodeHubModal();
  const stillDisabled = refreshButton.disabled;
  finishPost({{ ok: true, json: async () => ({{ results: [
    {{ agent_id: "codex-agent", node_id: "worker-a", status: "queued", diag_id: "diag-123" }},
    {{ agent_id: "claude-agent", node_id: "worker-a", status: "unsupported" }},
    {{ agent_id: "agy-agent", node_id: "worker-b", status: "rate_limited", retry_after: 30 }},
    {{ agent_id: "offline-agent", node_id: "worker-c", status: "offline" }},
  ] }}) }});
  await request;
  const enabled = !refreshButton.disabled;
  nodes[0].executors[0].account = account(72);
  await ctx.refreshNodeHubData();
  const refreshed = body.markup;
  const failing = refreshButton.click();
  finishPost({{ ok: false, status: 503, json: async () => ({{ detail: "Unavailable" }}) }});
  await failing;
  process.stdout.write(JSON.stringify({{
    initial, refreshed, disabled, stillDisabled, enabled, enabledAfterFailure: !refreshButton.disabled, calls, toasts,
  }}));
}})().catch((err) => {{ console.error(err); process.exitCode = 1; }});
""")
    assert button in result["initial"]
    assert "claude-agent" in result["initial"]
    assert unsupported in result["initial"]
    # Claude's quota cannot be refreshed on demand, but the value it reported is real and stays visible (B97).
    assert "99%" in result["initial"] and "99%" in result["refreshed"]
    assert "28%" in result["initial"] and "28%" not in result["refreshed"]
    assert quota in result["refreshed"]
    assert result["disabled"] and result["stillDisabled"]
    assert result["enabled"] and result["enabledAfterFailure"]
    assert result["calls"] == [
        ["/api/live/nodes", "GET"], ["/api/live/accounts/refresh-all", "POST"],
        ["/api/live/nodes", "GET"], ["/api/live/accounts/refresh-all", "POST"],
    ]
    assert result["toasts"] == [[summary, "info"], [error, "error"]]


@pytest.mark.skipif(not NODE_BIN, reason="node binary required to execute Studio frontend scripts")
@pytest.mark.parametrize("lang, note, percent", [("zh", "不能主动刷新", "剩余 99%"), ("en", "No on-demand refresh", "99% left")])
def test_quota_pill_keeps_real_claude_quota_and_notes_it_cannot_be_refreshed(lang, note, percent):
    files = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "cards.js")]
    result = _run_node(f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{ document: {{ getElementById: () => null, addEventListener() {{}} }} }};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
process.stdout.write(JSON.stringify(vm.runInContext(`
  setLang({json.dumps(lang)}, {{ persist: false, rerender: false }});
  const checked_at = new Date().toISOString();
  const sub = (windows) => ({{ auth_mode: "subscription", checked_at, windows }});
  ({{
    claudeWithData: renderExecutorQuotaPill({{ executor_type: "claude_code", quota_refresh_supported: false,
      account: sub([{{ name: "5h", remaining_percent: 99 }}]) }}),
    claudeEmpty: renderExecutorQuotaPill({{ executor_type: "claude_code", quota_refresh_supported: false, account: sub([]) }}),
    claudeNoAccount: renderExecutorQuotaPill({{ executor_type: "claude_code", quota_refresh_supported: false }}),
    codex: renderExecutorQuotaPill({{ executor_type: "codex", quota_refresh_supported: true,
      account: sub([{{ name: "5h", remaining_percent: 40 }}]) }}),
    api: renderExecutorQuotaPill({{ executor_type: "claude_code", quota_refresh_supported: false, account: {{ auth_mode: "api" }} }}),
    missing: renderExecutorQuotaPill(undefined),
  }})
`, ctx)));
""")
    assert percent in result["claudeWithData"] and note in result["claudeWithData"]
    for empty in ("claudeEmpty", "claudeNoAccount"):
        assert note in result[empty] and "%" not in result[empty], empty
        assert "quota-stale" in result[empty]
    assert "40%" in result["codex"] and note not in result["codex"]
    assert ">API<" in result["api"]
    assert result["missing"] == ""
