"""Tests for the Studio mobile QR login button, modal states, polling, and vendored QR encoder."""

from __future__ import annotations

import json
import re
import unittest

from tests.studio.test_i18n_ui import INDEX_HTML, JS_DIR, NODE_BIN, _run_node

MOBILE_LOGIN_FILES = [
    str(JS_DIR / name)
    for name in ("i18n.js", "core.js", "vendor-qrcode.js", "mobile-login.js")
]


class MobileLoginStaticTests(unittest.TestCase):
    def test_topbar_button_placement_and_script_order(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        actions_match = re.search(r'<div class="topbar-actions">.*?</div>\s*</header>', html, re.S)
        self.assertIsNotNone(actions_match, ".topbar-actions block missing")
        actions_html = actions_match.group(0)

        btn_pos = actions_html.find('id="btn-mobile-login"')
        new_run_pos = actions_html.find('id="btn-new-run"')
        self.assertGreater(btn_pos, 0, "#btn-mobile-login must be inside .topbar-actions")
        self.assertGreater(new_run_pos, btn_pos, "#btn-mobile-login must appear before #btn-new-run")
        self.assertIn('data-i18n-title="topbar.mobileLoginTitle"', actions_html)
        self.assertIn('data-i18n-aria-label="topbar.mobileLoginTitle"', actions_html)
        self.assertIn("<svg", actions_html[btn_pos:new_run_pos])

        scripts = re.findall(r'<script\s+src="/js/([^"]+)"\s*></script>', html)
        self.assertIn("vendor-qrcode.js", scripts)
        self.assertIn("mobile-login.js", scripts)
        self.assertLess(scripts.index("vendor-qrcode.js"), scripts.index("mobile-login.js"))
        self.assertLess(scripts.index("mobile-login.js"), scripts.index("bootstrap.js"))

        vendor_src = (JS_DIR / "vendor-qrcode.js").read_text(encoding="utf-8")
        self.assertIn("Kazuhiko Arase", vendor_src)
        self.assertIn("MIT license", vendor_src)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class MobileLoginBehaviorTests(unittest.TestCase):
    def test_qr_ready_polling_used_expired_loopback_and_local_mode(self) -> None:
        script = r"""
const fs = require("fs"), vm = require("vm"), assert = require("node:assert/strict");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (c) => set.add(c),
    remove: (c) => set.delete(c),
    contains: (c) => set.has(c),
    toggle: (c, on) => (on === undefined ? (set.has(c) ? set.delete(c) : set.add(c)) : (on ? set.add(c) : set.delete(c))),
  };
}

const els = {};
const listeners = {};
function mkEl(id, initialClasses = []) {
  const el = {
    id,
    innerHTML: "",
    textContent: "",
    dataset: {},
    classList: makeClassList(initialClasses),
    setAttribute() {},
    getAttribute() { return null; },
    addEventListener(type, fn) { (listeners[id] ||= {})[type] = fn; },
    appendChild() {},
  };
  els[id] = el;
  return el;
}

mkEl("mobile-login-modal", ["modal-backdrop", "hidden"]);
mkEl("mobile-login-body");
mkEl("btn-mobile-login");
mkEl("btn-close-mobile-login");
mkEl("btn-done-mobile-login");
mkEl("btn-mobile-login-regen", ["hidden"]);
mkEl("btn-mobile-login-copy", ["hidden"]);
mkEl("toast-container");

let nextTimerId = 1;
const intervals = new Map();
const fetchLog = [];
const fetchQueue = [];
const copied = [];
const toasts = [];
let nowMs = 1700000000000;

const ctx = {
  assert,
  Date: { now: () => nowMs },
  Math, Number, String, Boolean, Array, Map, Set, JSON, Error, RegExp, encodeURIComponent,
  setInterval(fn, ms) {
    const id = nextTimerId++;
    intervals.set(id, { fn, ms });
    return id;
  },
  clearInterval(id) { intervals.delete(id); },
  setTimeout: () => 0,
  clearTimeout() {},
  navigator: {
    language: "zh-CN",
    clipboard: { writeText: async (text) => { copied.push(text); } },
  },
  localStorage: { getItem: () => null, setItem() {} },
  document: {
    documentElement: { setAttribute() {} },
    getElementById: (id) => els[id] || null,
    querySelectorAll: () => [],
    addEventListener() {},
    createElement: () => ({ className: "", textContent: "", style: {}, remove() {} }),
  },
  fetch: async (url, opts = {}) => {
    fetchLog.push({ url, method: opts.method || "GET" });
    const next = fetchQueue.shift();
    if (!next) throw new Error("unexpected fetch: " + url);
    return {
      ok: next.status >= 200 && next.status < 300,
      status: next.status,
      json: async () => next.body,
    };
  },
};

vm.createContext(ctx);
for (const file of FILES) {
  vm.runInContext(fs.readFileSync(file, "utf8"), ctx, { filename: file });
}
ctx.showToast = (msg, kind) => toasts.push({ msg, kind });

(async () => {
  vm.runInContext("bindMobileLoginEvents();", ctx);

  // 1. Ready state with loopback warning; URL must not appear in DOM text
  const secretUrl = "http://127.0.0.1:8443/?login_code=SECRET_TOKEN_XYZ";
  fetchQueue.push({
    status: 200,
    body: {
      ok: true,
      code_id: "cid-1",
      url: secretUrl,
      expires_at: nowMs / 1000 + 300,
      ttl_sec: 300,
      base_is_loopback: true,
    },
  });
  await vm.runInContext("openMobileLoginModal();", ctx);
  await new Promise((r) => setImmediate(r));

  assert.equal(els["mobile-login-modal"].classList.contains("hidden"), false);
  assert.ok(els["mobile-login-body"].innerHTML.includes("<svg"), "QR SVG should be rendered");
  assert.ok(els["mobile-login-body"].innerHTML.includes("05:00"), "Countdown should show 05:00");
  assert.ok(els["mobile-login-body"].innerHTML.includes("127.0.0.1"), "Loopback warning should show");
  assert.ok(els["mobile-login-body"].innerHTML.includes("--public-url"), "Loopback warning should mention --public-url");
  assert.ok(!els["mobile-login-body"].innerHTML.includes(secretUrl), "Credential URL must not appear in modal HTML");
  assert.ok(!els["mobile-login-body"].innerHTML.includes("SECRET_TOKEN_XYZ"), "Login code must not appear in modal HTML");
  assert.equal(els["btn-mobile-login-copy"].classList.contains("hidden"), false);
  assert.equal(intervals.size, 2, "Countdown and poll intervals should both be active");

  // Copy link copies credential without exposing it in DOM
  await vm.runInContext("copyMobileLoginLink();", ctx);
  assert.deepEqual(copied, [secretUrl]);

  // 2. Poll returns used -> shows 手机已登录 and stops polling
  fetchQueue.push({ status: 200, body: { ok: true, status: "used" } });
  const pollEntry = [...intervals.values()].find((i) => i.ms === 2000);
  assert.ok(pollEntry, "2s poll interval must exist");
  await pollEntry.fn();
  assert.ok(els["mobile-login-body"].innerHTML.includes("手机已登录"));
  assert.equal(intervals.size, 0, "Timers must stop once used");
  assert.equal(els["btn-mobile-login-copy"].classList.contains("hidden"), true);

  // 3. Regenerate -> countdown reaches 0 -> expired state
  fetchQueue.push({
    status: 200,
    body: {
      ok: true,
      code_id: "cid-2",
      url: "http://100.64.0.1:8443/?login_code=SECOND_CODE",
      expires_at: nowMs / 1000 + 2,
      ttl_sec: 300,
      base_is_loopback: false,
    },
  });
  await vm.runInContext("mintMobileLoginCode();", ctx);
  assert.ok(!els["mobile-login-body"].innerHTML.includes("127.0.0.1"), "Non-loopback should not show loopback warning");
  nowMs += 3000;
  const tickEntry = [...intervals.values()].find((i) => i.ms === 1000);
  tickEntry.fn();
  assert.ok(els["mobile-login-body"].innerHTML.includes("已过期"));
  assert.ok(els["mobile-login-body"].innerHTML.includes("is-expired"));
  assert.equal(intervals.size, 0, "Timers must stop when expired");

  // 4. Close stops polling immediately when active
  fetchQueue.push({
    status: 200,
    body: {
      ok: true,
      code_id: "cid-3",
      url: "http://100.64.0.1:8443/?login_code=THIRD_CODE",
      expires_at: nowMs / 1000 + 300,
      ttl_sec: 300,
      base_is_loopback: false,
    },
  });
  await vm.runInContext("mintMobileLoginCode();", ctx);
  assert.equal(intervals.size, 2);
  vm.runInContext("closeMobileLoginModal();", ctx);
  assert.equal(intervals.size, 0, "Timers must stop on close");
  assert.equal(els["mobile-login-modal"].classList.contains("hidden"), true);

  // 5. Local mode 409 explanation (zh and en)
  fetchQueue.push({
    status: 409,
    body: { ok: false, reason: "local_mode", error: "Local mode accepts only loopback clients" },
  });
  await vm.runInContext("openMobileLoginModal();", ctx);
  await new Promise((r) => setImmediate(r));
  assert.ok(!els["mobile-login-body"].innerHTML.includes("<svg"), "Local mode must not render a QR");
  assert.ok(els["mobile-login-body"].innerHTML.includes("--network-mode tailscale"));
  assert.equal(intervals.size, 0, "Local mode must not start polling");

  vm.runInContext('setLang("en", { persist: false });', ctx);
  assert.ok(els["mobile-login-body"].innerHTML.includes("Local mode only"));

  process.stdout.write(JSON.stringify({ ok: true, fetches: fetchLog.length }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""".replace("FILES", json.dumps(MOBILE_LOGIN_FILES))
        res = _run_node(script)
        self.assertTrue(res["ok"])


if __name__ == "__main__":
    unittest.main()
