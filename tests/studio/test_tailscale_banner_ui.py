"""Studio displays the Broker's local Tailscale probe from live polling."""

import json

import pytest

from tests.studio.test_i18n_ui import INDEX_HTML, JS_DIR, NODE_BIN, _run_node


def test_tailscale_banner_is_shared_by_run_and_build_modes():
    html = INDEX_HTML.read_text(encoding="utf-8")
    banner = html.index('id="tailscale-banner"')
    assert html.index("</header>") < banner < html.index('id="run-workspace"')
    assert banner < html.index('id="build-workspace"')
    assert 'class="circuit-banner hidden" role="status"' in html[banner:html.index(">", banner)]


@pytest.mark.skipif(not NODE_BIN, reason="node binary required to execute Studio frontend scripts")
def test_tailscale_banner_and_popover_follow_live_snapshot():
    files = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "canvas.js", "live.js")]
    result = _run_node(
        f"""
const fs = require("fs"), vm = require("vm");
const bannerText = {{ textContent: "", innerHTML: "" }};
const banner = {{ hidden: true, classList: {{ toggle(_name, hidden) {{ banner.hidden = hidden; }} }} }};
const popover = {{ innerHTML: "", classList: {{ toggle() {{}} }} }};
const elements = {{
  "tailscale-banner": banner, "tailscale-banner-text": bannerText, "broker-conn-popover": popover,
}};
const ctx = {{ document: {{ getElementById: (id) => elements[id] || null }}, URLSearchParams }};
vm.createContext(ctx);
for (const file of {json.dumps(files)}) vm.runInContext(fs.readFileSync(file, "utf8"), ctx);

vm.runInContext(`
  appState.data = {{ canvases: [] }};
  appState.brokerPopoverOpen = true;
  let probe;
  let disconnected = false;
  apiFetch = async (path) => {{
    if (!path.startsWith("/api/live/snapshot?")) return {{}};
    if (disconnected) throw new Error("Disconnected");
    return {{ connected: true, tailscale: probe }};
  }};
  refreshLiveBrainStatus = refreshNodeHubData = refreshProjectMergeChecks = async () => {{}};
  connectLiveSse = disconnectLiveSse = () => {{}};
  renderAll = renderTopbar;
  async function poll(status) {{
    probe = status;
    await refreshLiveSnapshot({{ silent: true }});
  }}
`, ctx);

function view() {{
  return {{ hidden: banner.hidden, text: bannerText.textContent, html: bannerText.innerHTML, row: popover.innerHTML }};
}}

(async () => {{
  await vm.runInContext(`
    setLang("zh", {{ persist: false }});
    poll({{ state: "offline", detail: "<b>Self.Online=false</b>", restart_hint: "sudo systemctl restart tailscaled" }});
  `, ctx);
  const zh = view();
  vm.runInContext('setLang("en", {{ persist: false }});', ctx);
  const en = view();
  await vm.runInContext('poll({{ state: "unavailable", detail: "exit 1", restart_hint: "Reconnect in the Tailscale client or restart the Tailscale service." }});', ctx);
  const unavailable = view();
  await vm.runInContext('disconnected = true; poll(null);', ctx);
  const offlineBroker = view();
  await vm.runInContext('disconnected = false; poll({{ state: "online" }});', ctx);
  const online = view();
  await vm.runInContext('poll({{ state: "not_installed" }});', ctx);
  const missing = view();
  await vm.runInContext('poll(null);', ctx);
  const noStatus = view();
  process.stdout.write(JSON.stringify({{ zh, en, unavailable, offlineBroker, online, missing, noStatus }}));
}})().catch((err) => {{ console.error(err); process.exitCode = 1; }});
"""
    )
    assert not result["zh"]["hidden"]
    assert "本机 Tailscale 离线" in result["zh"]["text"]
    assert "<b>Self.Online=false</b>" in result["zh"]["text"]
    assert result["zh"]["html"] == ""
    assert "sudo systemctl restart tailscaled" in result["zh"]["text"]
    assert "本机 Tailscale</span><span>离线" in result["zh"]["row"]
    assert not result["en"]["hidden"]
    assert "Local Tailscale is offline" in result["en"]["text"]
    assert "Local Tailscale</span><span>Offline" in result["en"]["row"]
    assert not result["unavailable"]["hidden"]
    assert "Unable to check local Tailscale status" in result["unavailable"]["text"]
    assert "exit 1" in result["unavailable"]["text"]
    assert "Reconnect in the Tailscale client or restart the Tailscale service." in result["unavailable"]["text"]
    assert "Status unavailable" in result["unavailable"]["row"]
    assert result["online"]["hidden"]
    assert "Local Tailscale</span><span>Online" in result["online"]["row"]
    assert result["missing"]["hidden"]
    assert "Not installed" in result["missing"]["row"]
    assert result["noStatus"]["hidden"]
    assert "Local Tailscale" not in result["noStatus"]["row"]
    assert result["offlineBroker"]["hidden"]
