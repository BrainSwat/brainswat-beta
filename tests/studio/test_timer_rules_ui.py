"""F49: the timer rules block in the project's Settings, the label on a rule-opened conversation and the rules' inbox
items, from the pure renderers in static/js, run in Node."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio

from tests.studio.test_theme_tokens import NODE_BIN

STATIC = Path(ma_studio.__file__).resolve().parent / "static"
JS = STATIC / "js"
CJK = re.compile(r"[一-鿿]")

RULES = {
    "time_zone": "JST (UTC+09:00)",
    "rules": [
        {"rule_id": "rule-a", "name": "Nightly deps", "schedule": {"kind": "weekly", "days": [1, 3], "time": "09:00"},
         "goal": "g", "autonomy": "suggest", "failure_limit": 3, "enabled": True, "consecutive_failures": 1,
         "disabled_reason": None, "next_fire_local": "2026-12-21 09:00",
         "recent_fires": [{"outcome": "started", "run_result": "failed"}]},
        {"rule_id": "rule-b", "name": "Every six", "schedule": {"kind": "hours", "every": 6}, "goal": "g",
         "autonomy": "full", "failure_limit": 2, "enabled": False, "consecutive_failures": 2,
         "disabled_reason": "failure_limit", "next_fire_local": None, "recent_fires": []},
    ],
}


def run_js(expr: str, lang: str = "zh", scripts: tuple[str, ...] = (), **data: object) -> object:
    """Evaluate `expr` (a promise is awaited) with the Studio scripts loaded in `lang`; `data` is `__data`."""
    script = f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelectorAll: () => [] }},
  window: {{}}, localStorage: {{ getItem: () => {json.dumps(lang)}, setItem: () => {{}} }},
  navigator: {{ language: "zh-CN" }}, Date, Map, Set, URLSearchParams,
  setTimeout: () => 0, clearTimeout: () => {{}}, setInterval: () => 0, clearInterval: () => {{}}, setImmediate,
  __data: {json.dumps(data, ensure_ascii=False)},
}};
vm.createContext(ctx);
for (const name of ["i18n.js", "core.js", "live.js", "inbox.js", "markdown.js", "deliver.js", "chat.js", "timer-rules.js", ...{json.dumps(list(scripts))}]) {{
  vm.runInContext(fs.readFileSync({json.dumps(str(JS))} + "/" + name, "utf8"), ctx, {{ filename: name }});
}}
vm.runInContext("initI18n()", ctx);
Promise.resolve(vm.runInContext({json.dumps(expr)}, ctx)).then((value) => process.stdout.write(JSON.stringify(value)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", timeout=20, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"node failed:\n{proc.stderr}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class TimerRulesUiTests(unittest.TestCase):
    def test_the_block_lists_each_rule_with_schedule_level_next_run_and_last_outcome(self) -> None:
        zh = run_js("timerRulesBlockHtml({projectId: 'shop', data: __data.rules})", rules=RULES)
        for text in ("定时规则", "每周一、三 09:00", "下次 2026-12-21 09:00", "建议", "上次：已开工 · 批次失败",
                     "连续失败 1/3", "每 6 小时", "已停用", "全自动", "连续 2 批失败，已自动停用", "JST (UTC+09:00)",
                     "立即运行", "＋ 新建规则"):
            self.assertIn(text, zh)
        self.assertEqual(zh.count('role="switch"'), 2)
        self.assertEqual(zh.count("checked"), 1)  # only the rule that is on
        en = run_js("timerRulesBlockHtml({projectId: 'shop', data: __data.rules})", lang="en", rules=RULES)
        for text in ("Timer rules", "Every Mon, Wed at 09:00", "Next 2026-12-21 09:00", "Suggest",
                     "Last: Started · run failed", "Switched off after 2 failed runs in a row", "Run now"):
            self.assertIn(text, en)
        self.assertIsNone(CJK.search(re.sub(r"<[^>]+>", "", en)))
        empty = run_js("timerRulesBlockHtml({projectId: 'shop', data: {time_zone: 'UTC', rules: []}})")
        self.assertIn("还没有定时规则", empty)
        self.assertIn("正在读取", run_js("timerRulesBlockHtml({projectId: 'shop', data: null})"))

    def test_the_form_offers_the_three_existing_levels_and_the_defaults(self) -> None:
        html = run_js("timerRulesBlockHtml({projectId: 'shop', data: {time_zone: 'UTC', rules: []}, editing: 'new'})")
        levels = re.findall(r'<option value="(suggest|semi|full)" ?( selected)?>([^<]+)</option>', html)
        self.assertEqual([(v, label) for v, _, label in levels], [("suggest", "建议"), ("semi", "半自动"), ("full", "全自动")])
        self.assertEqual([v for v, selected, _ in levels if selected], ["suggest"])
        self.assertIn('name="failure_limit" min="1" max="20" step="1" value="3"', html)
        self.assertIn('<option value="daily" selected>每天</option>', html)
        self.assertNotIn("cron", html.lower())
        self.assertNotIn('data-act="add"', html)  # the form replaces the add button

    def test_a_rule_opened_conversation_is_labelled_and_its_inbox_items_read_plainly(self) -> None:
        tags = run_js(
            "[chatRuleTagHtml({rule_id: 'rule-a', rule_name: 'Nightly deps'}), chatRuleTagHtml({rule_id: 'rule-a'}),"
            " chatRuleTagHtml({conversation_id: 'c'})]",
        )
        self.assertIn("由定时规则「Nightly deps」开启", tags[0])
        self.assertIn("已删除", tags[1])
        self.assertEqual(tags[2], "")
        items = run_js(
            "[formatInboxItem({kind: 'timer_rule_disabled', rule_name: 'Nightly deps', reason: {code: 'failure_limit', failures: 3},"
            " actions: [{id: 'enable_rule', method: 'POST', path: '/api/live/timer-rules/r/enable'}]}),"
            " formatInboxItem({kind: 'timer_rule_blocked', rule_name: 'Nightly deps', reason: {code: 'sync_blocked', summary: 'conflict in a.py'},"
            " actions: [{id: 'run_rule_now', method: 'POST', path: '/x'}, {id: 'dismiss_fire', method: 'POST', path: '/y'}]})]",
            lang="en",
        )
        self.assertEqual((items[0]["title"], items[0]["desc"], items[0]["actions"][0]["label"]),
                         ("Timer rule “Nightly deps” switched itself off", "3 failed runs in a row", "Switch on again"))
        self.assertEqual(items[1]["title"], "Timer rule “Nightly deps” did not start this time")
        self.assertIn("conflict in a.py", items[1]["desc"])
        self.assertEqual([a["label"] for a in items[1]["actions"]], ["Try again", "Got it"])

    def test_keys_scripts_and_the_settings_slot(self) -> None:
        source = (JS / "i18n.js").read_text(encoding="utf-8")
        block = source.split("const I18N_TIMER_PAIRS = {", 1)[1].split("\n};", 1)[0]
        pairs = re.findall(r'"([\w.]+)":\s*\["([^"]*)",\s*"([^"]*)"\]', block)
        self.assertGreater(len(pairs), 50)
        for key, zh, en in pairs:
            if key not in ("timer.ranNow", "timer.daySep"):  # the outcome's own words; a separator
                self.assertTrue(CJK.search(zh), key)
            self.assertIsNone(CJK.search(en), key)
        used = set(re.findall(r't\("((?:timer|chat\.ruleTag|inbox\.timer)[\w.]*)"', (JS / "timer-rules.js").read_text(encoding="utf-8")
                              + (JS / "chat.js").read_text(encoding="utf-8") + (JS / "inbox.js").read_text(encoding="utf-8")))
        self.assertLessEqual(used, {key for key, _, _ in pairs})
        index = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertLess(index.index("/js/timer-rules.js"), index.index("/js/bootstrap.js"))
        inspector = (JS / "inspector-cards.js").read_text(encoding="utf-8")
        settings = inspector.split('<details id="project-settings"', 1)[1].split("</details>", 1)[0]
        self.assertIn('id="timer-rules-settings"', settings)
        core = (JS / "core.js").read_text(encoding="utf-8")
        for event_type in ("timer_rule.fired", "timer_rule.disabled"):
            self.assertIn(f'"{event_type}"', core)

    def test_the_block_is_read_when_the_inspector_opens_and_when_a_rule_event_arrives(self) -> None:
        script = """(async () => {
  const calls = [];
  const slot = { dataset: {}, innerHTML: "", addEventListener: () => {}, append: () => {} };
  document.getElementById = (id) => (id === "timer-rules-settings" ? slot : null);
  appState.live.connected = true;
  apiFetch = async (url) => { calls.push(url); return { time_zone: "UTC", rules: [] }; };
  const tick = () => new Promise((r) => setImmediate(r));
  renderTimerRules(slot, "shop", null); await tick();                      // the inspector opens: read
  const drawn = { dataset: { projectId: "shop" }, querySelector: () => null };
  renderTimerRules(slot, "shop", drawn); await tick();                     // a redraw of the open one: no read
  renderTimerRules(slot, "shop", null); await tick();                      // opened again: read
  refreshOpenTimerRules(); await tick();                                   // a rule fired: read
  return calls.length;
})()"""
        self.assertEqual(run_js(script), 3)
