"""F58 step 3: node cards offer a one-click Worker upgrade and show its progress only from Broker state."""

from __future__ import annotations

import inspect
import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from ma_broker.scheduling.nodes import NodesMixin
from ma_core import release
from tests.studio.test_theme_tokens import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "node-hub.js", "task-status.js", "chat.js")]
UPGRADE_KEYS = (
    "nh.upgrade.button", "nh.upgrade.inProgress", "nh.upgrade.passed", "nh.upgrade.failed", "nh.upgrade.confirm",
    "nh.upgrade.requestedToast", "nh.upgrade.refusedToast", "nh.upgrade.authRequired",
    "nh.upgrade.reason.builtIn", "nh.upgrade.reason.offline", "nh.upgrade.reason.current", "nh.upgrade.reason.busy",
    "nh.upgrade.reason.inProgress", "nh.upgrade.reason.tooOld", "nh.upgrade.reason.noRelease",
    "nh.upgrade.lost", "nh.upgrade.lostHint",
)
CJK = re.compile(r"[一-鿿]")


def _run_node(body: str) -> dict:
    script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams, Promise, Error, Object,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(FILES)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
Promise.resolve(vm.runInContext(`(async () => {{ {body} }})()`, ctx))
  .then((out) => process.stdout.write(JSON.stringify(out)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


class NodeUpgradeStaticTests(unittest.TestCase):
    def test_upgrade_keys_have_zh_and_en_entries(self) -> None:
        source = (JS_DIR / "i18n.js").read_text(encoding="utf-8")
        for key in UPGRADE_KEYS:
            match = re.search(r'"' + re.escape(key) + r'":\s*\["([^"]+)",\s*"([^"]+)"\]', source)
            self.assertIsNotNone(match, f"missing zh/en pair for {key}")
            self.assertTrue(CJK.search(match.group(1)), key)
            self.assertIsNone(CJK.search(match.group(2)), key)

    def test_every_broker_refusal_reason_is_translated(self) -> None:
        node_hub = (JS_DIR / "node-hub.js").read_text(encoding="utf-8")
        table = node_hub.split("const NODE_UPGRADE_REASON_KEYS = {", 1)[1].split("};", 1)[0]
        translated = set(re.findall(r'^\s*"([^"]+)":', table, re.M))
        broker = set(re.findall(r'return "([^"]+)"', inspect.getsource(NodesMixin.worker_upgrade_unavailable_reason)))
        self.assertEqual(len(broker), 6)
        self.assertEqual(broker - translated, set())
        self.assertIn("Broker releases directory is missing", inspect.getsource(release))
        self.assertEqual(translated - broker, {"Broker releases directory is missing"})

    def test_cards_render_and_bind_the_upgrade_block_and_listen_for_upgrade_events(self) -> None:
        infra = (JS_DIR / "infra.js").read_text(encoding="utf-8")
        node_hub = (JS_DIR / "node-hub.js").read_text(encoding="utf-8")
        core = (JS_DIR / "core.js").read_text(encoding="utf-8")
        self.assertIn("renderNodeUpgradeCard(h.nhNode)", infra)
        self.assertIn("bindNodeUpgradeButtons(nodeLayer)", infra)
        self.assertIn("renderNodeUpgradeCard(selectedNode)", node_hub)
        self.assertIn("bindNodeUpgradeButtons(bodyEl)", node_hub)
        sse = core.split("const BROKER_SSE_EVENT_TYPES = [", 1)[1].split("];", 1)[0]
        for event_type in ("node.upgrade_requested", "node.upgrade_finished", "node.upgrade_failed"):
            self.assertIn(f'"{event_type}"', sse)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class NodeUpgradeCardTests(unittest.TestCase):
    def test_card_states_in_zh_and_en(self) -> None:
        res = _run_node("""
  appState.nodeHub.brokerVersion = "0.4.1";
  appState.nodeHub.brokerBuild = "1111222233334444";
  const now = Date.parse("2026-12-12T10:00:00Z");
  const base = { node_id: "desk", node_status: "ONLINE", worker_version: "0.4.0", worker_build: "9999", version_status: "outdated" };
  const nodes = {
    ready: { ...base, upgrade_available: true, upgrade_unavailable_reason: null },
    busy: { ...base, upgrade_available: false, upgrade_unavailable_reason: "Worker has an active lease. Wait until idle." },
    strange: { ...base, upgrade_available: false, upgrade_unavailable_reason: "Some <new> reason" },
    legacy: { node_id: "old", node_status: "ONLINE", upgrade_available: false,
      upgrade_unavailable_reason: "Worker is too old to upgrade itself. Install the new version by hand once." },
    legacyOffline: { node_id: "old", node_status: "OFFLINE", upgrade_available: false },
    current: { ...base, version_status: "current", upgrade_available: false },
    builtIn: { ...base, is_embedded: true, upgrade_available: false },
    running: { ...base, upgrade_available: false, upgrade_unavailable_reason: "Worker upgrade is in progress",
      latest_upgrade: { state: "in_progress", to_version: "0.4.1", to_build: "1111222233334444", finished_at: null } },
    waiting: { ...base, upgrade_available: false,
      latest_upgrade: { state: "in_progress", waiting_idle: true, to_version: "0.4.1", to_build: "1111222233334444", finished_at: null } },
    neverStarted: { ...base, upgrade_available: true,
      latest_upgrade: { state: "failed", to_version: "0.4.1", to_build: "1111222233334444",
        finished_at: "2026-12-12T09:30:00Z", detail: "Worker stayed busy for 10 min; the upgrade did not start" } },
    passed: { ...base, version_status: "current", upgrade_available: false,
      latest_upgrade: { state: "passed", to_version: "0.4.1", to_build: "1111222233334444", finished_at: "2026-12-12T09:00:00Z" } },
    passedLongAgo: { ...base, version_status: "current", upgrade_available: false,
      latest_upgrade: { state: "passed", to_version: "0.4.1", to_build: "1111", finished_at: "2026-12-10T09:00:00Z" } },
    lost: { ...base, node_status: "OFFLINE", upgrade_available: false, upgrade_unavailable_reason: "Worker upgrade is in progress",
      latest_upgrade: { state: "lost", to_version: "0.4.1", to_build: "1111222233334444", finished_at: null,
        requested_at: "2026-12-12T09:00:00Z", detail: "No word from the Worker 60 min after the upgrade request" } },
    failed: { ...base, upgrade_available: true,
      latest_upgrade: { state: "failed", to_version: "0.4.1", to_build: "1111222233334444",
        finished_at: "2026-12-12T09:30:00Z", detail: "new Worker <did not> come up; rolled back" } },
  };
  const render = () => Object.fromEntries(Object.entries(nodes).map(([k, n]) => [k, renderNodeUpgradeCard(n, now)]));
  setLang("zh", { persist: false });
  const zh = render();
  setLang("en", { persist: false });
  const en = render();
  return { zh, en };
""")
        zh, en = res["zh"], res["en"]
        self.assertIn('data-upgrade-node="desk"', zh["ready"])
        self.assertIn("升级到 0.4.1 · 111122223333", zh["ready"])
        self.assertNotIn("disabled", zh["ready"])

        self.assertIn("disabled", zh["busy"])
        self.assertIn("有任务在跑，空闲后再升级", zh["busy"])
        self.assertIn("Some &lt;new&gt; reason", zh["strange"])
        self.assertIn("手动安装一次新版本", zh["legacy"])
        self.assertIn("disabled", zh["legacy"])
        for empty in ("legacyOffline", "current", "builtIn", "passedLongAgo"):
            self.assertEqual(zh[empty], "", empty)

        self.assertIn("升级中：正在升级到 0.4.1 · 111122223333", zh["running"])
        self.assertNotIn("data-upgrade-node", zh["running"])
        self.assertIn("等这台机器做完手上的任务", zh["waiting"])  # B131 ①
        self.assertIn("等了 10 分钟任务还没做完", zh["neverStarted"])
        self.assertIn("已升级到 0.4.1 · 111122223333", zh["passed"])
        self.assertIn("var(--ok-bg)", zh["passed"])
        self.assertNotIn("data-upgrade-node", zh["passed"])
        self.assertIn("升级到 0.4.1 · 111122223333 失败", zh["failed"])
        self.assertIn("new Worker &lt;did not&gt; come up; rolled back", zh["failed"])
        self.assertIn('data-upgrade-node="desk"', zh["failed"])  # Still behind, so it can be retried.

        self.assertIn("Upgrade to 0.4.1 · 111122223333", en["ready"])
        self.assertIn("A task is running", en["busy"])
        self.assertIn("Upgrading to 0.4.1", en["running"])
        self.assertIn("Upgraded to 0.4.1", en["passed"])
        self.assertIn("Upgrade to 0.4.1 · 111122223333 failed", en["failed"])
        self.assertIn("升级到 0.4.1 · 111122223333 后节点没有回来", zh["lost"])
        self.assertIn("手动启动", zh["lost"])
        self.assertNotIn("data-upgrade-node", zh["lost"])
        self.assertIn("did not come back", en["lost"])
        for key, html in en.items():
            self.assertIsNone(CJK.search(html), key)

    def test_click_confirms_then_posts_and_explains_refusals(self) -> None:
        res = _run_node("""
  appState.nodeHub.brokerVersion = "0.4.1";
  appState.nodeHub.brokerBuild = "1111222233334444";
  const calls = [], toasts = [], prompts = [];
  let answer = false, failure = null;
  apiFetch = async (url, options = {}) => {
    calls.push([url, options.method || "GET"]);
    if (options.method === "POST" && failure) throw failure;
    return { nodes: [], diag_id: "diag-1" };
  };
  showToast = (message, kind) => toasts.push([message, kind]);
  confirm = (text) => { prompts.push(text); return answer; };
  refreshLiveSnapshot = async () => null;
  setLang("zh", { persist: false });
  const declined = await requestNodeUpgrade("desk");
  const callsAfterDecline = calls.length;
  answer = true;
  await requestNodeUpgrade("desk");
  failure = Object.assign(new Error("Worker has an active lease. Wait until idle."), { status: 409 });
  await requestNodeUpgrade("desk");
  failure = Object.assign(new Error("Operator token required"), { status: 401 });
  await requestNodeUpgrade("desk");
  setLang("en", { persist: false });
  failure = null;
  await requestNodeUpgrade("desk");
  return { declined, callsAfterDecline, calls, toasts, prompts };
""")
        self.assertFalse(res["declined"])
        self.assertEqual(res["callsAfterDecline"], 0)
        posts = [call for call in res["calls"] if call[1] == "POST"]
        self.assertEqual(posts, [["/api/live/nodes/desk/upgrade", "POST"]] * 4)
        zh_prompt, en_prompt = res["prompts"][0], res["prompts"][-1]
        for text in ("desk", "0.4.1 · 111122223333", "下载", "核对哈希", "自行重启", "退回旧版本", "不会被打断"):
            self.assertIn(text, zh_prompt)
        for text in ("checks its hash", "restarts itself", "goes back to the old one", "never interrupted"):
            self.assertIn(text, en_prompt)
        toasts = res["toasts"]
        self.assertEqual(toasts[0], ["已请求升级节点 desk，等它重启后回报结果", "info"])
        self.assertEqual(toasts[1], ["节点 desk 没有升级：有任务在跑，空闲后再升级", "error"])
        self.assertIn("没有登录", toasts[2][0])
        self.assertEqual(toasts[3][1], "info")
        self.assertIsNone(CJK.search(toasts[3][0]))


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class PlainStatusTextTests(unittest.TestCase):
    def test_pairing_command_hides_its_token_until_asked(self) -> None:
        res = _run_node("""
  const pr = { pairing_token: "s3cret", commands: { bash: "bswat-worker join --token s3cret --url http://b" } };
  const hidden = pairingCommandHtml(pr, "bash");
  appState.nodeHub.pairingRevealed = true;
  return { hidden, shown: pairingCommandHtml(pr, "bash") };
""")
        self.assertNotIn("s3cret", res["hidden"])
        self.assertIn("--url http://b", res["hidden"])
        self.assertIn("--token s3cret", res["shown"])

    def test_skipped_check_quota_moves_and_short_waits_are_said_in_words(self) -> None:
        res = _run_node("""
  setLang("zh", { persist: false });
  return {
    end: chatRunEndText({ kind: "run_completed", counts: { accepted: 1 }, check_skipped: true }),
    merging: taskStatusLine({ status: "MERGE_VERIFYING", merge_check: { started_at: 1000 } }, { now: 31000 }).text,
    moved: translateTaskEventsToTimeline([
      { event_type: "task.quota_rerouted", payload: { from_agent: "a1", target_agent: "a2" } },
      { event_type: "task.quota_stuck", payload: { agent_id: "a1", suggested_agent: "a3" } },
    ]).map((item) => item.text),
  };
""")
        self.assertIn("没有跑收尾检查", res["end"])
        self.assertIn("不到 1 分钟", res["merging"])
        self.assertEqual(res["moved"], [
            "a1 的额度用完了，改由 a2 来做", "a1 的额度用完了，任务在等重置；已建议 Brain 改派给 a3",
        ])


if __name__ == "__main__":
    unittest.main()
