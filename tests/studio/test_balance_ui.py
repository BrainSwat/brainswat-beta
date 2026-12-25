"""The classic Studio shows a plain amount where an account paid by use has one (the workbench shows the rest)."""

import json
import subprocess

import pytest

from tests.studio.test_chat_quota_ui import NODE_BIN, STUDIO_STATIC


@pytest.mark.skipif(NODE_BIN is None, reason="needs Node.js 16 or newer")
def test_the_amount_stands_where_the_quota_would(tmp_path):
    js = STUDIO_STATIC / "js"
    source = (js / "cards.js").read_text(encoding="utf-8")
    parts = [source[source.index(start):source.index(end)] for start, end in (
        ("function balanceText", "/* B97"), ("function renderExecutorQuotaPill", "/** The quota ring"),
        ("function renderAgentQuotaRingHtml", "/** B76"),
    )]
    script = tmp_path / "run.js"
    script.write_text("""
const esc = (s) => String(s).replace(/</g, "&lt;");
const t = (key, values = {}) => key === "cards.balance" ? "Balance " + values.amount : key === "common.listSep" ? ", " : key;
const formatLocalDateTime = () => "14:05";
const accountForExecutor = (executor) => executor.account;
const appState = { live: { connected: true } };
let shown;
const resolveAgentLiveAccount = () => shown;
""" + "\n".join(parts) + """
const at = (...amounts) => ({ auth_mode: "api", windows: [], balance: { state: "ok", read_at: "2026-12-24T14:05:00Z",
  amounts: amounts.map((one) => ({ currency: one.split(" ")[0], amount: one.split(" ")[1] })) } });
const both = (account) => { shown = account; return [renderExecutorQuotaPill({ account, quota_refresh_supported: true }), renderAgentQuotaRingHtml("x")]; };
console.log(JSON.stringify([both(at("CNY 12.34", "USD 5.00")), both(at()), both({ auth_mode: "api", windows: [] })]));
""", encoding="utf-8")
    ran = subprocess.run([NODE_BIN, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert ran.returncode == 0, ran.stderr
    amounts, nothing, unknown = json.loads(ran.stdout)
    assert all("Balance ¥12.34, $5.00<" in html for html in amounts) and all("Balance 0<" in html for html in nothing)
    assert ">API<" in unknown[0] and unknown[1] == ""
