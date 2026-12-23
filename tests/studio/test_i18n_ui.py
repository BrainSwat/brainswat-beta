"""Tests for F39b: Studio zh/en i18n framework, dictionary parity, script order, and UI switching."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
INDEX_HTML = STUDIO_STATIC / "index.html"
JS_DIR = STUDIO_STATIC / "js"
I18N_JS = JS_DIR / "i18n.js"

STEP1_JS_FILES = (
    "bootstrap.js",
    "core.js",
    "modes.js",
    "run-mode.js",
    "inbox.js",
    "task-drawer.js",
    "task-status.js",
    "brain-chat.js",
    "dispatch-modal.js",
    "theme.js",
)

STEP2_JS_FILES = (
    "canvas.js",
    "chat.js",
    "cards.js",
    "dag.js",
    "deliver.js",
    "baseline-sync.js",
    "infra.js",
    "inspector.js",
    "inspector-agent.js",
    "inspector-cards.js",
    "inspector-diff.js",
    "inspector-infra.js",
    "interactions.js",
    "live.js",
    "live-task.js",
    "mobile-login.js",
    "node-hub.js",
    "project-dialog.js",
    "project-shelf.js",
    "prompt-editor.js",
    "sync.js",
    "topology-actions.js",
)

ALL_STUDIO_JS_FILES = STEP1_JS_FILES + STEP2_JS_FILES


def _run_node(script: str) -> dict:
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


class StudioI18nStaticTests(unittest.TestCase):
    def test_i18n_js_in_index_html_loaded_first_and_bootstrap_last(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        scripts = re.findall(r'<script\s+src="/js/([^"]+)"\s*></script>', html)
        self.assertIn("i18n.js", scripts, "i18n.js must be referenced in index.html")
        self.assertEqual(scripts[0], "i18n.js", f"i18n.js must load first, got: {scripts[:3]}")
        self.assertEqual(scripts[-1], "bootstrap.js", f"bootstrap.js must load last, got: {scripts[-1]}")

        i18n_idx = scripts.index("i18n.js")
        for name in ALL_STUDIO_JS_FILES:
            self.assertIn(name, scripts)
            self.assertLess(i18n_idx, scripts.index(name), f"i18n.js must load before {name}")

        # Language toggle button must exist in the topbar
        header_match = re.search(r'<header class="topbar">.*?</header>', html, re.S)
        self.assertIsNotNone(header_match)
        self.assertIn('id="btn-lang-toggle"', header_match.group(0))

    @unittest.skipUnless(NODE_BIN, "node binary required to inspect I18N_MESSAGES")
    def test_zh_and_en_key_sets_and_placeholders_match_and_all_used_keys_exist(self) -> None:
        data = _run_node(
            f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
process.stdout.write(JSON.stringify(vm.runInContext("I18N_MESSAGES", ctx)));
"""
        )
        zh = data["zh"]
        en = data["en"]
        zh_keys = set(zh.keys())
        en_keys = set(en.keys())
        self.assertTrue(zh_keys, "zh dictionary must not be empty")
        self.assertEqual(
            zh_keys,
            en_keys,
            f"zh/en key mismatch: zh-only={sorted(zh_keys - en_keys)}, en-only={sorted(en_keys - zh_keys)}",
        )

        # Every entry must be a non-empty string and preserve the same {placeholder} names
        ph_re = re.compile(r"\{(\w+)\}")
        for key in sorted(zh_keys):
            self.assertIsInstance(zh[key], str)
            self.assertIsInstance(en[key], str)
            self.assertTrue(zh[key].strip(), f"Empty zh value for key {key}")
            self.assertTrue(en[key].strip(), f"Empty en value for key {key}")
            zh_phs = set(ph_re.findall(zh[key]))
            en_phs = set(ph_re.findall(en[key]))
            self.assertEqual(
                zh_phs,
                en_phs,
                f"Placeholder mismatch for {key}: zh={sorted(zh_phs)} vs en={sorted(en_phs)}",
            )

        # Every data-i18n* attribute in index.html must exist in I18N_MESSAGES
        html = INDEX_HTML.read_text(encoding="utf-8")
        html_keys = set(re.findall(r'data-i18n(?:-(?:html|title|aria-label|placeholder))?="([^"]+)"', html))
        self.assertTrue(html_keys, "index.html must contain data-i18n attributes")
        missing_html = sorted(html_keys - zh_keys)
        self.assertEqual(missing_html, [], f"index.html references missing i18n keys: {missing_html}")

        # Every static t("...") call across all Studio JS files must exist in I18N_MESSAGES
        js_keys: set[str] = set()
        for name in ALL_STUDIO_JS_FILES:
            src = (JS_DIR / name).read_text(encoding="utf-8")
            js_keys.update(re.findall(r'\bt\(\s*"([a-zA-Z0-9_.-]+)"', src))
        self.assertTrue(js_keys, "Studio JS files must call t(...)")
        missing_js = sorted(js_keys - zh_keys)
        self.assertEqual(missing_js, [], f"JS files reference missing i18n keys: {missing_js}")

    @unittest.skipUnless(NODE_BIN, "node binary required to inspect I18N_MESSAGES")
    def test_activation_text_does_not_ask_to_sync_prompts_and_names_supported_clis(self) -> None:
        data = _run_node(
            f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
process.stdout.write(JSON.stringify(vm.runInContext("I18N_MESSAGES", ctx)));
"""
        )
        for key in ("inspAgent.provisionNextStep", "live.brainActivatedToast"):
            for lang in ("zh", "en"):
                message = data[lang][key]
                for obsolete in ("同步 Prompt", "Sync Prompts", "claude --continue"):
                    self.assertNotIn(obsolete, message, f"{lang} {key} still mentions {obsolete!r}")
                for cli in ("Claude Code", "Codex", "AGY"):
                    self.assertIn(cli, message, f"{lang} {key} should name {cli}")

    def test_step2_js_files_have_no_unlocalized_chinese_literals(self) -> None:
        cjk_re = re.compile(r"[\u4e00-\u9fff]")
        offenders: list[str] = []
        for name in STEP2_JS_FILES:
            for lineno, line in enumerate((JS_DIR / name).read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith(("//", "*", "/*")):
                    continue
                code = re.sub(r"//.*$", "", line)
                if cjk_re.search(code):
                    offenders.append(f"{name}:{lineno}: {stripped}")
        self.assertEqual(offenders, [], "Found unlocalized Chinese text in Step 2 JS files:\n" + "\n".join(offenders))


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class StudioI18nBehaviorTests(unittest.TestCase):
    def test_default_browser_language_localstorage_persistence_and_fallback(self) -> None:
        res = _run_node(
            f"""
const fs = require("fs"), vm = require("vm");
const code = fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8");

function runCase({{ navLang, stored, throwStorage }}) {{
  const store = new Map();
  if (stored !== null && stored !== undefined) store.set("bswat-lang", stored);
  const attrs = {{}};
  const btnAttrs = {{}};
  const listeners = [];
  const btn = {{
    textContent: "",
    dataset: {{}},
    setAttribute(k, v) {{ btnAttrs[k] = String(v); }},
    addEventListener(type, fn) {{ if (type === "click") listeners.push(fn); }},
  }};
  const ctx = {{
    navigator: navLang === undefined ? undefined : {{ language: navLang }},
    localStorage: throwStorage
      ? {{ getItem() {{ throw new Error("blocked"); }}, setItem() {{ throw new Error("blocked"); }} }}
      : {{
          getItem(k) {{ return store.has(k) ? store.get(k) : null; }},
          setItem(k, v) {{ store.set(k, String(v)); }},
        }},
    document: {{
      documentElement: {{ setAttribute(k, v) {{ attrs[k] = String(v); }} }},
      getElementById(id) {{ return id === "btn-lang-toggle" ? btn : null; }},
      querySelectorAll: () => [],
    }},
  }};
  vm.createContext(ctx);
  vm.runInContext(code, ctx);
  // Second initI18n() must not duplicate click listeners
  vm.runInContext("initI18n();", ctx);
  const initialLang = vm.runInContext("getLang()", ctx);
  const initialBtn = btn.textContent;
  const initialDocLang = attrs.lang;

  // Test fallback when key missing in en
  vm.runInContext(`
    I18N_MESSAGES.zh["__only_zh_test__"] = "仅中文回落";
    delete I18N_MESSAGES.en["__only_zh_test__"];
  `, ctx);
  const fallbackToZh = vm.runInContext(`setLang("en", {{ persist: false, rerender: false }}); t("__only_zh_test__")`, ctx);
  const fallbackToKey = vm.runInContext(`t("__missing_everywhere__")`, ctx);

  // Restore initial lang and click toggle button
  vm.runInContext(`setLang(${{JSON.stringify(initialLang)}}, {{ persist: false, rerender: false }});`, ctx);
  for (const fn of listeners) fn();
  const afterToggle = vm.runInContext("getLang()", ctx);
  const afterToggleBtn = btn.textContent;
  const savedAfterToggle = store.has("bswat-lang") ? store.get("bswat-lang") : null;

  return {{
    initialLang, initialBtn, initialDocLang, listenerCount: listeners.length,
    fallbackToZh, fallbackToKey, afterToggle, afterToggleBtn, savedAfterToggle,
  }};
}}

process.stdout.write(JSON.stringify({{
  zhBrowser: runCase({{ navLang: "zh-CN", stored: null, throwStorage: false }}),
  enBrowser: runCase({{ navLang: "en-US", stored: null, throwStorage: false }}),
  otherBrowser: runCase({{ navLang: "ja-JP", stored: null, throwStorage: false }}),
  storedOverridesBrowser: runCase({{ navLang: "zh-CN", stored: "en", throwStorage: false }}),
  storageThrows: runCase({{ navLang: "en-GB", stored: null, throwStorage: true }}),
}}));
"""
        )
        self.assertEqual(res["zhBrowser"]["initialLang"], "zh")
        self.assertEqual(res["zhBrowser"]["initialBtn"], "EN")
        self.assertEqual(res["zhBrowser"]["initialDocLang"], "zh-CN")
        self.assertEqual(res["zhBrowser"]["listenerCount"], 1)
        self.assertEqual(res["zhBrowser"]["fallbackToZh"], "仅中文回落")
        self.assertEqual(res["zhBrowser"]["fallbackToKey"], "__missing_everywhere__")
        self.assertEqual(res["zhBrowser"]["afterToggle"], "en")
        self.assertEqual(res["zhBrowser"]["afterToggleBtn"], "中文")
        self.assertEqual(res["zhBrowser"]["savedAfterToggle"], "en")

        self.assertEqual(res["enBrowser"]["initialLang"], "en")
        self.assertEqual(res["enBrowser"]["initialBtn"], "中文")
        self.assertEqual(res["enBrowser"]["initialDocLang"], "en")
        self.assertEqual(res["enBrowser"]["afterToggle"], "zh")
        self.assertEqual(res["enBrowser"]["savedAfterToggle"], "zh")

        self.assertEqual(res["otherBrowser"]["initialLang"], "en")
        self.assertEqual(res["storedOverridesBrowser"]["initialLang"], "en")
        self.assertEqual(res["storageThrows"]["initialLang"], "en")
        self.assertEqual(res["storageThrows"]["afterToggle"], "zh")

    def test_switching_language_updates_core_theme_inbox_task_status_and_run_mode(self) -> None:
        files = [
            str(JS_DIR / n)
            for n in ("i18n.js", "core.js", "live.js", "task-status.js", "inbox.js", "theme.js", "run-mode.js")
        ]
        res = _run_node(
            f"""
const fs = require("fs"), vm = require("vm");
const els = {{}};
function mkEl(id) {{
  const attrs = {{}}, classes = new Set();
  return {{
    id, innerHTML: "", textContent: "", title: "", dataset: {{}},
    setAttribute(k, v) {{ attrs[k] = String(v); }},
    getAttribute(k) {{ return attrs[k] ?? null; }},
    classList: {{
      add(c) {{ classes.add(c); }},
      remove(c) {{ classes.delete(c); }},
      toggle(c, f) {{ (f === undefined ? !classes.has(c) : Boolean(f)) ? classes.add(c) : classes.delete(c); }},
      contains(c) {{ return classes.has(c); }},
    }},
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }};
}}
const getEl = (id) => (els[id] ||= mkEl(id));
const ctx = {{
  document: {{
    documentElement: {{ setAttribute: () => {{}}, getAttribute: () => null }},
    getElementById: getEl,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);

function snapshot() {{
  return vm.runInContext(`(() => {{
    const status = statusText("IN_REVIEW");
    const taskLine = taskStatusLine({{ status: "IN_REVIEW", title: "Demo" }});
    const inbox = formatInboxItem({{ kind: "review", task_title: "Demo", agent_id: "agy-1", actions: [{{ id: "accept" }}] }});
    const elapsed = formatElapsedHuman(125);
    const themeLabel = document.getElementById("btn-theme-toggle").getAttribute("aria-label");
    return {{ status, taskLine, inboxTitle: inbox.title, inboxAction: inbox.actions[0].label, elapsed, themeLabel }};
  }})()`, ctx);
}}

vm.runInContext(`setLang("zh", {{ persist: false }});`, ctx);
const zhSnap = snapshot();
vm.runInContext(`setLang("en", {{ persist: false }});`, ctx);
const enSnap = snapshot();
process.stdout.write(JSON.stringify({{ zhSnap, enSnap }}));
"""
        )
        self.assertEqual(res["zhSnap"]["status"], "待审查")
        self.assertEqual(res["zhSnap"]["taskLine"]["phase"], "等你验收")
        self.assertEqual(res["zhSnap"]["inboxTitle"], "「Demo」可以验收了")
        self.assertEqual(res["zhSnap"]["inboxAction"], "验收合入")
        self.assertEqual(res["zhSnap"]["elapsed"], "2 分钟")
        self.assertEqual(res["zhSnap"]["themeLabel"], "切换到白天模式")

        self.assertEqual(res["enSnap"]["status"], "In Review")
        self.assertEqual(res["enSnap"]["taskLine"]["phase"], "Review")
        self.assertEqual(res["enSnap"]["inboxTitle"], '"Demo" is ready for review')
        self.assertEqual(res["enSnap"]["inboxAction"], "Accept & merge")
        self.assertEqual(res["enSnap"]["elapsed"], "2m")
        self.assertEqual(res["enSnap"]["themeLabel"], "Switch to light mode")

    def test_switching_language_updates_step2_modules(self) -> None:
        files = [
            str(JS_DIR / n)
            for n in (
                "i18n.js",
                "core.js",
                "live.js",
                "live-task.js",
                "cards.js",
                "inspector-diff.js",
                "topology-actions.js",
            )
        ]
        res = _run_node(
            f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);

function snapshot() {{
  return vm.runInContext(`(() => {{
    const timeoutLabel = formatTaskTimeoutLabel(300);
    const waitText = formatTaskWaitingText({{ raw_status: "QUEUED", target_agent: "codex-1", waiting: {{ reason: "agent_busy", agent_id: "codex-1" }} }});
    const autonomyLabel = RUN_AUTONOMY_META.semi.label;
    const diffStatus = DIFF_STATUS_TITLES.A;
    const ageLabel = formatAgeAgo(new Date(Date.now() - 5 * 60000).toISOString());
    const checksHtml = renderStudioChecksHtml();
    return {{ timeoutLabel, waitText, autonomyLabel, diffStatus, ageLabel, checksHtml }};
  }})()`, ctx);
}}

vm.runInContext(`setLang("zh", {{ persist: false, rerender: false }});`, ctx);
const zhSnap = snapshot();
vm.runInContext(`setLang("en", {{ persist: false, rerender: false }});`, ctx);
const enSnap = snapshot();
process.stdout.write(JSON.stringify({{ zhSnap, enSnap }}));
"""
        )
        self.assertEqual(res["zhSnap"]["timeoutLabel"], "5 分钟（300 秒）")
        self.assertEqual(res["zhSnap"]["waitText"], "排队：codex-1 正在忙")
        self.assertEqual(res["zhSnap"]["autonomyLabel"], "半自动")
        self.assertEqual(res["zhSnap"]["diffStatus"], "新增")
        self.assertEqual(res["zhSnap"]["ageLabel"], "5 分钟前")
        self.assertIn("尚未运行", res["zhSnap"]["checksHtml"])

        self.assertEqual(res["enSnap"]["timeoutLabel"], "5 min (300s)")
        self.assertEqual(res["enSnap"]["waitText"], "Queued: codex-1 is busy")
        self.assertEqual(res["enSnap"]["autonomyLabel"], "Semi-auto")
        self.assertEqual(res["enSnap"]["diffStatus"], "Added")
        self.assertEqual(res["enSnap"]["ageLabel"], "5m ago")
        self.assertIn("Not run yet", res["enSnap"]["checksHtml"])
        self.assertIsNone(re.search(r"[\u4e00-\u9fff]", res["enSnap"]["checksHtml"]))

    def test_english_interface_gets_english_sync_targets_edge_notes_and_first_canvas_name(self) -> None:
        """B122: these three reached the English interface, and the compiled block, in Chinese."""
        from ma_studio.models import build_empty_state
        from ma_studio.sync_engine import _delivery

        deliveries = [
            _delivery({"provider": {"type": "mock"}}, False),
            _delivery({"provider": {"type": "codex"}}, False),
            _delivery({"provider": {"type": "claude_code"}}, True),
        ]
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "sync.js")]
        res = _run_node(
            f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{ Date, Math, Map, Set, Number, Array, JSON, clearTimeout: () => {{}}, setTimeout: () => 0 }};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
ctx.deliveries = {json.dumps(deliveries)};
ctx.fresh = () => ({json.dumps(build_empty_state())});
process.stdout.write(JSON.stringify(vm.runInContext(`(() => {{
  const kinds = ["agent", "project", "env"].map((kind) => ({{ kind }}));
  const snapshot = (lang) => {{
    setLang(lang, {{ persist: false, rerender: false }});
    const untouched = fresh(), used = fresh();
    used.canvases[0].name = "主工作画布";
    used.canvases[0].cards.push({{ entity_id: "a1", kind: "agent" }});
    localizeUntouchedCanvasName(untouched);
    localizeUntouchedCanvasName(used);
    return {{
      sync: deliveries.map((d) => syncDeliveryLabel(d)),
      notes: kinds.flatMap((a) => kinds.map((b) => defaultEdgeConfig(a, b)?.note)).filter(Boolean),
      // A project and an environment are not connected; an agent and an environment still are.
      projectEnv: [[kinds[1], kinds[2]], [kinds[2], kinds[1]]].map(([a, b]) =>
        [defaultEdgeConfig(a, b), getAllowedEdgePermissions(a, b).options.length]),
      agentEnv: getAllowedEdgePermissions(kinds[0], kinds[2]).options.map((o) => o.value),
      untouched: untouched.canvases[0].name, used: used.canvases[0].name,
    }};
  }};
  return {{ serverDefault: fresh().canvases[0].name, en: snapshot("en"), zh: snapshot("zh") }};
}})()`, ctx)));
"""
        )
        en = res["en"]
        self.assertIsNone(re.search(r"[\u4e00-\u9fff]", json.dumps([res["serverDefault"], en["sync"], en["notes"], en["untouched"]], ensure_ascii=False)))
        self.assertTrue(en["sync"][2].startswith("With the Brain's session"), en["sync"])
        self.assertEqual(en["projectEnv"], [[None, 0], [None, 0]])
        self.assertEqual(en["agentEnv"], ["exec", "inspect-only", "hosted-on"])
        self.assertEqual(en["used"], "主工作画布", "a canvas the user has put cards on keeps its stored name")
        self.assertEqual(res["zh"]["untouched"], "主工作画布")
        self.assertIn("隔离 Worktree 读写", res["zh"]["notes"])
        self.assertEqual(res["zh"]["sync"][0], "经任务说明（该 CLI 没有已知的说明文件）")

        # The compiled block is English: untouched Chinese defaults compile as the English ones, other text as written.
        from ma_studio.compiler import compile_agent_prompt

        starters = _run_node(
            f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
process.stdout.write(JSON.stringify(vm.runInContext(`["zh", "en"].map((lang) => {{
  setLang(lang, {{ persist: false, rerender: false }});
  return [t("live.starterDelegateNote"), t("live.starterWorktreeNote")];
}})`, ctx)));
"""
        )
        zh_notes = [*dict.fromkeys(res["zh"]["notes"]), *starters[0], "我自己写的备注"]
        en_notes = [*dict.fromkeys(en["notes"]), *starters[1], "我自己写的备注"]
        state = build_empty_state()
        agent = {"id": "a0", "kind": "agent", "name": "A", "provider": {"type": "mock"}, "connector": {"type": "local"}, "base_prompt": ""}
        state["inventory"]["agents"].append(agent)
        canvas = state["canvases"][0]
        canvas["name"] = res["zh"]["untouched"]
        canvas["cards"].append({"entity_id": "a0", "kind": "agent", "x": 0, "y": 0})
        for i, note in enumerate(zh_notes, start=1):
            state["inventory"]["projects"].append({"id": f"p{i}", "kind": "project", "name": f"P{i}", "project_id": f"p{i}", "path": f"/p{i}"})
            canvas["cards"].append({"entity_id": f"p{i}", "kind": "project", "x": 0, "y": 0})
            canvas["edges"].append({"id": f"e{i}", "source": "a0", "target": f"p{i}", "direction": "bidirectional", "permission": "worktree-rw", "note": note})
        markdown = compile_agent_prompt(state, "a0").markdown
        self.assertIn(f"(canvas: {en['untouched']})", markdown)
        self.assertEqual(re.findall(r"\| Note: (.+)", markdown), en_notes)


if __name__ == "__main__":
    unittest.main()
