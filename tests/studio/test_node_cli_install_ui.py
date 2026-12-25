"""Node Center CLI install/update buttons, diagnostic progress, and login state UI."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "agent-icons.js", "node-hub.js")]
CLI_KEYS = (
    "nh.cli.installBtn", "nh.cli.updateBtn", "nh.cli.notInstalled",
    "nh.cli.unsupportedInstall", "nh.cli.unsupportedUpdate", "nh.cli.officialDocs",
    "nh.cli.statusPending", "nh.cli.statusRunning", "nh.cli.actionInstall", "nh.cli.actionUpdate",
    "nh.cli.result.installed", "nh.cli.result.updated", "nh.cli.result.already_current",
    "nh.cli.result.installed_not_on_path", "nh.cli.result.missing_prerequisite",
    "nh.cli.result.unsupported", "nh.cli.result.failed", "nh.cli.outputTail",
    "nh.cli.disabled.offline", "nh.cli.disabled.inProgress", "nh.cli.disabled.busy",
    "nh.cli.requestedToast", "nh.cli.refusedToast", "nh.cli.authRequired",
    "nh.cli.login.logged_in", "nh.cli.login.logged_out", "nh.cli.login.unknown",
    "nh.cli.login.hint", "nh.cli.login.copyBtn", "nh.cli.login.copyLabel", "nh.cli.login.recheckBtn",
)
CJK = re.compile(r"[\u4e00-\u9fff]")


def _run_node(body: str) -> dict:
    runner = json.dumps(f"(async () => {{\n{body}\n}})()")
    script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams, Promise, Error, Object,
  clearInterval: () => {{}}, setInterval: () => 1, clearTimeout: () => {{}}, setTimeout: () => 1,
}};
vm.createContext(ctx);
for (const p of {json.dumps(FILES)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
Promise.resolve(vm.runInContext({runner}, ctx))
  .then((out) => process.stdout.write(JSON.stringify(out)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


class NodeCliInstallStaticTests(unittest.TestCase):
    def test_cli_keys_have_zh_and_en_entries_with_required_guidance(self) -> None:
        source = (JS_DIR / "i18n.js").read_text(encoding="utf-8")
        pairs: dict[str, tuple[str, str]] = {}
        for key in CLI_KEYS:
            match = re.search(r'"' + re.escape(key) + r'":\s*\["([^"]+)",\s*"([^"]+)"\]', source)
            self.assertIsNotNone(match, f"missing zh/en pair for {key}")
            zh_text, en_text = match.group(1), match.group(2)
            self.assertTrue(CJK.search(zh_text), key)
            self.assertIsNone(CJK.search(en_text), key)
            pairs[key] = (zh_text, en_text)

        not_on_path_zh, not_on_path_en = pairs["nh.cli.result.installed_not_on_path"]
        self.assertIn("重启 Worker", not_on_path_zh)
        self.assertIn("Restart the Worker", not_on_path_en)

        login_hint_zh, login_hint_en = pairs["nh.cli.login.hint"]
        self.assertIn("运行 Worker 的用户", login_hint_zh)
        self.assertIn("user who runs the Worker", login_hint_en)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class NodeCliInstallUiTests(unittest.TestCase):
    def test_lists_all_three_products_with_icons_install_update_and_unsupported(self) -> None:
        res = _run_node("""
  const node = {
    node_id: "desk",
    node_status: "ONLINE",
    discovered_tools: [
      {
        name: "Claude Code CLI", executor_type: "claude_code", available: true, version: "1.0.12",
        recommended_agent_id: "local-claude-1", install_supported: true, update_supported: true,
        docs_url: "https://code.claude.com/docs/en/overview",
        login_state: "logged_in", login_command: "claude auth login",
      },
      {
        name: "Codex CLI", executor_type: "codex", available: false, version: null,
        recommended_agent_id: "local-codex-1", install_supported: true, update_supported: true,
        docs_url: "https://learn.chatgpt.com/docs/codex/cli.md",
        login_state: "unknown", login_command: "codex login",
      },
      {
        name: "AGY CLI / SDK", executor_type: "agy", available: false, version: null,
        recommended_agent_id: "local-agy-1", install_supported: false, update_supported: false,
        docs_url: "https://antigravity.google/docs/cli/getting-started",
        login_state: "unknown", login_command: "agy login",
      },
    ],
    recent_diagnostics: [],
  };
  const tools = buildNodeHubToolList(node);
  const render = () => tools.map((tool, idx) => renderDiscoveredToolCard(node, tool, idx, [], []));
  setLang("zh", { persist: false });
  const zh = render();
  setLang("en", { persist: false });
  const en = render();
  return { count: tools.length, zh, en };
""")
        self.assertEqual(res["count"], 3)
        zh_claude, zh_codex, zh_agy = res["zh"]
        en_claude, en_codex, en_agy = res["en"]

        # Installed Claude Code: icon, version, Update button, enable input
        self.assertIn('data-agent-icon="claude_code"', zh_claude)
        self.assertIn("1.0.12", zh_claude)
        self.assertIn('data-cli-action="update" data-cli-name="claude_code"', zh_claude)
        self.assertIn('data-enable-tool="0"', zh_claude)
        self.assertIn("Update", en_claude)

        # Missing Codex: icon, Install button, no enable input
        self.assertIn('data-agent-icon="codex"', zh_codex)
        self.assertIn('data-cli-action="install" data-cli-name="codex"', zh_codex)
        self.assertNotIn("data-enable-tool", zh_codex)
        self.assertIn("Install", en_codex)

        # Unsupported AGY: icon, reason + official docs link, NO install button
        self.assertIn('data-agent-icon="agy"', zh_agy)
        self.assertNotIn("data-cli-action", zh_agy)
        self.assertIn("https://antigravity.google/docs/cli/getting-started", zh_agy)
        self.assertIn("当前系统不支持一键安装", zh_agy)
        self.assertIn("not supported on this OS", en_agy)
        for html in res["en"]:
            self.assertIsNone(CJK.search(html))

    def test_workbuddy_is_installed_by_its_program_and_other_acp_agents_are_not(self) -> None:
        res = _run_node("""
const tool = (binary, available) => ({ name: binary, executor_type: "acp", binary, available, install_command: "npm install -g x" });
const node = { node_id: "n1", node_status: "ONLINE", discovered_tools: [tool("codebuddy", false), tool("opencode", false), tool("grok", true)] };
const list = buildNodeHubToolList(node).filter((x) => x.executor_type === "acp");
return { names: list.map((x) => x.binary), cards: list.map((x, i) => renderDiscoveredToolCard(node, x, i)) };
""")
        self.assertEqual(res["names"], ["codebuddy", "grok"])
        self.assertIn('data-cli-name="codebuddy"', res["cards"][0])
        self.assertIn('data-agent-icon="workbuddy"', res["cards"][0])
        self.assertNotIn("data-cli-name", res["cards"][1])

    def test_progress_disabled_tooltips_and_result_statuses(self) -> None:
        res = _run_node("""
  const runningNode = {
    node_id: "desk",
    node_status: "ONLINE",
    recent_diagnostics: [
      { diag_id: "d-run", kind: "install_cli", status: "RUNNING", payload: { cli: "codex" } },
    ],
  };
  const busyNode = { node_id: "desk", node_status: "ONLINE", recent_diagnostics: [] };
  const busyExecutors = [{ agent_id: "local-claude-1", executor_type: "claude_code", current_load: 1, health: "READY" }];
  const claudeTool = {
    name: "Claude Code CLI", executor_type: "claude_code", available: true, version: "1.0.12",
    install_supported: true, update_supported: true, login_state: "logged_in",
  };
  const codexTool = {
    name: "Codex CLI", executor_type: "codex", available: false,
    install_supported: true, update_supported: true, login_state: "unknown",
  };
  const notOnPathDiag = {
    diag_id: "d-path", kind: "install_cli", status: "FAILED", payload: { cli: "codex" },
    result: { summary: "installed_not_on_path: restart Worker or add codex to PATH", output_log: "npm added codex\\nPATH missing" },
  };
  const missingPrereqDiag = {
    diag_id: "d-pre", kind: "install_cli", status: "FAILED", payload: { cli: "codex" },
    result: { summary: "missing_prerequisite: node not on PATH", output_log: "" },
  };

  setLang("zh", { persist: false });
  const zh = {
    runningCodex: renderCliMaintenanceHtml(runningNode, codexTool, []),
    runningBlocksClaude: renderCliMaintenanceHtml(runningNode, claudeTool, []),
    busyClaude: renderCliMaintenanceHtml(busyNode, claudeTool, busyExecutors),
    notOnPath: renderCliDiagnosticStatusHtml(notOnPathDiag),
    missingPrereq: renderCliDiagnosticStatusHtml(missingPrereqDiag),
  };
  setLang("en", { persist: false });
  const en = {
    runningCodex: renderCliMaintenanceHtml(runningNode, codexTool, []),
    runningBlocksClaude: renderCliMaintenanceHtml(runningNode, claudeTool, []),
    busyClaude: renderCliMaintenanceHtml(busyNode, claudeTool, busyExecutors),
    notOnPath: renderCliDiagnosticStatusHtml(notOnPathDiag),
    missingPrereq: renderCliDiagnosticStatusHtml(missingPrereqDiag),
  };
  return { zh, en };
""")
        zh, en = res["zh"], res["en"]
        self.assertIn('data-cli-diag-status="RUNNING"', zh["runningCodex"])
        self.assertIn("disabled", zh["runningCodex"])
        self.assertIn("disabled", zh["runningBlocksClaude"])
        self.assertIn("disabled", zh["busyClaude"])
        self.assertIn("local-claude-1", zh["busyClaude"])
        self.assertIn("重启 Worker", zh["notOnPath"])
        self.assertIn("<details", zh["notOnPath"])
        self.assertIn("npm added codex", zh["notOnPath"])
        self.assertIn("node not on PATH", zh["missingPrereq"])

        self.assertIn("Restart the Worker", en["notOnPath"])
        self.assertIn("Missing prerequisite: node not on PATH", en["missingPrereq"])
        for key, html in en.items():
            self.assertIsNone(CJK.search(html), key)

    def test_login_states_command_copy_and_recheck(self) -> None:
        res = _run_node("""
  const node = { node_id: "desk", node_status: "ONLINE" };
  const make = (state) => ({
    name: "Claude Code CLI", executor_type: "claude_code", available: true, version: "1.0.12",
    login_state: state, login_command: "claude auth login",
  });
  setLang("zh", { persist: false });
  const zh = {
    in: renderCliLoginHtml(node, make("logged_in")),
    out: renderCliLoginHtml(node, make("logged_out")),
    unk: renderCliLoginHtml(node, make("unknown")),
  };
  setLang("en", { persist: false });
  const en = {
    in: renderCliLoginHtml(node, make("logged_in")),
    out: renderCliLoginHtml(node, make("logged_out")),
    unk: renderCliLoginHtml(node, make("unknown")),
  };
  return { zh, en };
""")
        zh, en = res["zh"], res["en"]
        self.assertIn('data-cli-login-state="logged_in"', zh["in"])
        self.assertIn("已登录", zh["in"])
        self.assertIn("Logged in", en["in"])

        self.assertIn('data-cli-login-state="logged_out"', zh["out"])
        self.assertIn("claude auth login", zh["out"])
        self.assertIn('data-copy-login-cmd="claude auth login"', zh["out"])
        self.assertIn('data-recheck-cli-login="claude_code"', zh["out"])
        self.assertIn("运行 Worker 的用户", zh["out"])
        self.assertIn("user who runs the Worker", en["out"])

        self.assertIn('data-cli-login-state="unknown"', zh["unk"])
        self.assertIn("Login unknown", en["unk"])
        for key, html in en.items():
            self.assertIsNone(CJK.search(html), key)

    def test_install_update_routes_and_diagnostics_polling(self) -> None:
        res = _run_node("""
  const calls = [], toasts = [];
  let failure = null;
  let polledDiags = [
    { diag_id: "diag-2", kind: "update_cli", status: "PASSED", payload: { cli: "claude_code" },
      result: { summary: "updated: 1.0.0 -> 1.0.1", output_log: "ok" } },
  ];
  apiFetch = async (url, options = {}) => {
    calls.push([url, options.method || "GET"]);
    if (options.method === "POST" && failure) throw failure;
    if (url.endsWith("/diagnostics")) return { node_id: "desk", diagnostics: polledDiags };
    if (url.endsWith("/install")) return { diag_id: "diag-1", kind: "install_cli", status: "PENDING" };
    if (url.endsWith("/update")) return { diag_id: "diag-2", kind: "update_cli", status: "PENDING" };
    return { nodes: [] };
  };
  showToast = (message, kind) => toasts.push([message, kind]);
  refreshLiveSnapshot = async () => null;
  setLang("en", { persist: false });
  const confirms = [];
  confirm = (text) => { confirms.push(text); return confirms.length > 1; };

  // The first one is declined: nothing is queued.
  await requestNodeCliAction("desk", "codex", "install", "npm install -g @openai/codex");
  await requestNodeCliAction("desk", "codex", "install");
  await requestNodeCliAction("desk", "claude_code", "update");
  await pollNodeCliDiagnosticsOnce("desk");

  failure = Object.assign(new Error("codex executor local-codex-1 is busy"), { status: 409 });
  await requestNodeCliAction("desk", "codex", "update");

  failure = Object.assign(new Error("Operator token required"), { status: 401 });
  await requestNodeCliAction("desk", "agy", "install");

  return { calls, toasts, confirms };
""")
        self.assertIn("npm install -g @openai/codex", res["confirms"][0])
        self.assertIn("desk", res["confirms"][0])
        posts = [c for c in res["calls"] if c[1] == "POST"]
        self.assertEqual(
            posts,
            [
                ["/api/live/nodes/desk/cli/codex/install", "POST"],
                ["/api/live/nodes/desk/cli/claude_code/update", "POST"],
                ["/api/live/nodes/desk/cli/codex/update", "POST"],
                ["/api/live/nodes/desk/cli/agy/install", "POST"],
            ],
        )
        self.assertIn(["/api/live/nodes/desk/diagnostics", "GET"], res["calls"])
        self.assertEqual(res["toasts"][0][1], "info")
        self.assertEqual(res["toasts"][2][1], "error")
        self.assertIn("busy", res["toasts"][2][0])
        self.assertIn("Not signed in", res["toasts"][3][0])


if __name__ == "__main__":
    unittest.main()


class AgentIdTypeConflictTests(unittest.TestCase):
    def test_enabling_refuses_an_id_held_by_another_type(self) -> None:
        # A node paired before Cursor moved to ACP still holds a custom local-cursor-1.
        res = _run_node("""
const configured = [{ agent_id: "local-cursor-1", executor_type: "custom" }];
const live = [{ agent_id: "local-codex-1", executor_type: "codex" }];
return {
  other: agentIdTypeConflict("local-cursor-1", "acp", configured, live),
  same: agentIdTypeConflict("local-codex-1", "codex", configured, live),
  free: agentIdTypeConflict("local-cursor-2", "acp", configured, live),
  text: t("nh.agentIdTakenOtherType", { id: "local-cursor-1", type: "custom" }),
};
""")
        self.assertEqual((res["other"], res["same"], res["free"]), ("custom", "", ""))
        self.assertIn("local-cursor-1", res["text"])

    def test_every_studio_path_that_creates_an_executor_checks_the_id_first(self) -> None:
        # Each click handler that POSTs a new executor (enable a discovered tool, add a CLI, rename) refuses an ID
        # another executor holds. The Agent card's own save updates its executor in place and is not one of these.
        handlers = 0
        for name in ("node-hub.js", "inspector-infra.js"):
            source = (JS_DIR / name).read_text(encoding="utf-8")
            for chunk in source.split('addEventListener("click"')[1:]:
                chunk = chunk.split("addEventListener(")[0]
                if '/executors`, {' in chunk and 'method: "POST"' in chunk:
                    handlers += 1
                    self.assertTrue(
                        "agentIdTypeConflict(" in chunk or "agentIdTakenOtherType" in chunk,
                        f"{name}: a handler creates an executor without checking its Agent ID",
                    )
        self.assertEqual(handlers, 4)
