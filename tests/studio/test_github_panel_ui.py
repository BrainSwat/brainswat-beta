"""F67 part 2: the GitHub connection window shows what the server answered, in plain words, with all text escaped."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from ma_core.integrations import INTEGRATIONS, STATES
from ma_git.github_auth import REASONS

from tests.studio.test_theme_tokens import NODE_BIN

STATIC = Path(ma_studio.__file__).resolve().parent / "static"
JS = STATIC / "js"
LINKS = {"install_url": "https://github.com/apps/brainswat/installations/new",
         "revoke_url": "https://github.com/settings/apps/authorizations"}


def run_panel(expr: str, lang: str = "zh-CN", **data: object) -> object:
    """Evaluate `expr` (may be a promise) with the panel loaded over a minimal page and a recording `fetch`."""
    script = f"""
const fs = require("fs");
const vm = require("vm");
function el() {{
  const node = {{ classList: {{ add() {{}}, remove() {{}}, contains: () => false }}, dataset: {{}}, innerHTML: "", textContent: "",
    setAttribute() {{}}, addEventListener() {{}}, appendChild() {{}}, querySelector: (sel) => (parts[sel] ||= el()) }};
  const parts = {{}};
  return node;
}}
const modal = el();
const data = {json.dumps(data, ensure_ascii=False)};
const ctx = {{
  document: {{ getElementById: (id) => (id === "github-modal" || id === "integrations-modal" ? modal : null), addEventListener: () => {{}}, querySelectorAll: () => [],
    createElement: el, body: el() }},
  window: {{}}, localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  navigator: {{ language: {json.dumps(lang)} }}, Date, Map, Set, URLSearchParams, Promise,
  timers: [], calls: [], __data: data, settle: async () => {{ for (let i = 0; i < 10; i += 1) await new Promise((r) => setImmediate(r)); }},
  setTimeout: (fn, ms) => ctx.timers.push(ms), clearTimeout: () => {{}}, setInterval: () => 0, clearInterval: () => {{}},
  fetch: async (url, options = {{}}) => {{
    ctx.calls.push((options.method || "GET") + " " + url);
    const answer = (data.answers || {{}})[url] || {{ status: 200, body: {{}} }};
    return {{ ok: answer.status < 400, status: answer.status, json: async () => answer.body }};
  }},
  body: (id = "#github-modal-body") => modal.querySelector(id).innerHTML,
}};
vm.createContext(ctx);
for (const name of ["i18n.js", "core.js", "integrations.js", "github-panel.js"]) {{
  vm.runInContext(fs.readFileSync({json.dumps(str(JS))} + "/" + name, "utf8"), ctx, {{ filename: name }});
}}
Promise.resolve(vm.runInContext({json.dumps(expr)}, ctx)).then((value) => process.stdout.write(JSON.stringify(value)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", timeout=20, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"node failed:\n{proc.stderr}")
    return json.loads(proc.stdout)


def panel_html(status: dict | None, lang: str = "zh-CN", **state: object) -> str:
    full = {"status": {**LINKS, **status} if status else None, "statusError": "", "actionError": "", "busy": "",
            "repos": None, "reposError": "", "reposLoading": False, **state}
    return str(run_panel("githubPanelHtml(__data.state)", lang, state=full))


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class GithubPanelTests(unittest.TestCase):
    def test_waiting_shows_the_code_a_safe_link_and_cancel_and_nothing_about_being_connected(self) -> None:
        pending = {"state": "pending", "user_code": "WDJB-<b>", "verification_uri": "https://github.com/login/device",
                   "code_expires_at": "2026-12-16T10:15:00Z", "retrying": False}
        html = panel_html(pending)
        self.assertIn('<code id="github-user-code" class="github-code">WDJB-&lt;b&gt;</code>', html)
        self.assertIn('href="https://github.com/login/device" target="_blank" rel="noopener noreferrer"', html)
        self.assertIn('data-github-action="copy"', html)
        self.assertIn('data-github-action="cancel"', html)
        self.assertIn("正在等你在 GitHub 上授权", html)
        self.assertNotIn("已连接", html)
        self.assertNotIn('data-github-action="connect"', html)
        self.assertIn("GitHub could not be reached just now; trying again", panel_html({**pending, "retrying": True}, "en-US"))
        # An address that is not http(s) is shown as text, never as a link.
        unsafe = panel_html({**pending, "verification_uri": 'javascript:alert(1)//"><img src=x>'})
        self.assertNotIn("href=", unsafe)
        self.assertNotIn("<img", unsafe)
        self.assertIn("javascript:alert(1)", unsafe)

    def test_connected_lists_repositories_by_account_with_marks_and_says_what_disconnect_does_not_do(self) -> None:
        repos = {"total_count": 2, "truncated": False, "installations": [
            {"id": 1, "account": "octo<i>", "repository_selection": "selected", "total_count": 2, "truncated": False,
             "repositories": [
                 {"full_name": "octo/api<script>", "private": True, "default_branch": "main", "clone_url": "x", "can_push": True},
                 {"full_name": "octo/site", "private": False, "default_branch": "main", "clone_url": "x", "can_push": False}]},
            {"id": 2, "account": "big-org", "repository_selection": "all", "total_count": 1230, "truncated": True,
             "repositories": [{"full_name": "big-org/a", "private": True, "default_branch": "main", "clone_url": "x", "can_push": True}]},
        ]}
        status = {"state": "connected", "login": "octo<img src=x>", "connected_at": "2026-12-16T02:00:00Z"}
        html = panel_html(status, "en-US", repos=repos)
        self.assertIn('<span class="github-login">octo&lt;img src=x&gt;</span>', html)
        for raw in ("<img", "<script", "<i>"):
            self.assertNotIn(raw, html)
        self.assertIn("octo/api&lt;script&gt;", html)
        self.assertEqual(len(re.findall(r">Private</span>", html)), 2)
        self.assertEqual(len(re.findall(r">Public</span>", html)), 1)
        self.assertEqual(len(re.findall(r">Read-only</span>", html)), 1)
        self.assertIn("Selected repositories · 2 listed", html)
        self.assertIn("Too many repositories: the first 1 are listed, of 1230 on GitHub.", html)
        self.assertIn(f'href="{LINKS["install_url"]}"', html)
        self.assertIn(f'href="{LINKS["revoke_url"]}"', html)
        self.assertIn("it does not revoke the authorisation on GitHub", html)
        self.assertIn('data-github-action="disconnect"', html)
        # Until the list has been read the window says so, and a failed read gives the reason instead of an empty list.
        self.assertIn("Reading the repository list from GitHub", panel_html(status, "en-US", reposLoading=True))
        failed = panel_html(status, "en-US", reposError="Could not reach GitHub.")
        self.assertIn("Could not read the repository list: Could not reach GitHub.", failed)
        self.assertNotIn("github-account", failed)
        self.assertIn("BrainSwat is not installed on any account yet", panel_html(status, "en-US", repos={"installations": []}))

    def test_each_ending_is_said_in_plain_words_with_a_way_to_start_again(self) -> None:
        expired = panel_html({"state": "expired", "reason": "expired", "message": "x"})
        denied = panel_html({"state": "denied", "reason": "denied", "message": "x"})
        error = panel_html({"state": "error", "reason": "device_flow_disabled", "message": "x", "detail": "device_flow_<disabled>"})
        unknown = panel_html({"state": "error", "reason": "brand_new", "message": "The server's own words"})
        renew = panel_html({"state": "reconnect_needed", "reason": "refresh_rejected", "message": "x", "login": "octo"})
        fresh = panel_html({"state": "not_connected"})
        self.assertIn("验证码过期了", expired)
        self.assertIn("这次授权在 GitHub 上被取消了", denied)
        self.assertIn("这个 GitHub App 没有开启设备登录。 （GitHub 的原话：device_flow_&lt;disabled&gt;）", error)
        self.assertIn("The server's own words", unknown)
        self.assertIn("octo 的 GitHub 登录需要重新连接：GitHub 不再接受保存的登录", renew)
        self.assertIn(">删除保存的登录</button>", renew)
        for html in (expired, denied, error, renew):
            self.assertIn(">重新连接</button>", html)
            self.assertNotIn("已连接", html)
        self.assertIn(">连接 GitHub</button>", fresh)
        self.assertNotIn("github-notice", fresh)
        # Switched off on the Integrations page: no list, no new login; the saved login can still be deleted.
        off = panel_html({"state": "connected", "login": "octo", "enabled": False}, repos={"installations": []})
        self.assertIn("GitHub 集成已关闭", off)
        self.assertIn("octo 的登录还保存在这台机器上", off)
        self.assertIn('data-github-action="disconnect"', off)
        for absent in ("已连接", "github-repos", 'data-github-action="connect"'):
            self.assertNotIn(absent, off)
        # Before any answer the window claims nothing; a failed read says why.
        self.assertIn("正在读取连接状态", panel_html(None))
        self.assertIn("读不到连接状态：HTTP 500", panel_html(None, statusError="HTTP 500"))

    def test_the_window_polls_while_waiting_and_reads_the_repositories_once_connected(self) -> None:
        pending = {**LINKS, "state": "pending", "user_code": "WDJB-MJHT", "verification_uri": "https://github.com/login/device"}
        connected = {**LINKS, "state": "connected", "login": "octo"}
        waiting, done = run_panel(
            "(async () => {"
            " await openGithubPanel(); const first = { timers: [...timers], calls: [...calls], body: body() };"
            " timers.length = 0; calls.length = 0;"
            " githubApplyStatus(__data.connected); await settle();"
            " return [first, { timers: [...timers], calls: [...calls], body: body(), state: githubPanelState.status.state }];"
            "})()",
            answers={"/api/live/github/status": {"status": 200, "body": pending},
                     "/api/live/github/repositories": {"status": 409, "body": {
                         "error": "x", "detail": {"reason": "refresh_rejected", "message": "x"}}}},
            connected=connected)
        self.assertEqual(waiting["calls"], ["GET /api/live/github/status"])
        self.assertEqual(waiting["timers"], [2000])
        self.assertIn("WDJB-MJHT", waiting["body"])
        # Connected: the list is asked for; GitHub refusing the saved login is shown, and the status is read again.
        self.assertEqual(done["calls"], ["GET /api/live/github/repositories", "GET /api/live/github/status"])
        self.assertEqual(done["state"], "pending")
        # Opened again, it shows nothing from last time until the server has answered.
        reopened = run_panel(
            "githubPanelState.status = __data.connected; githubPanelState.repos = { installations: [] };"
            " openGithubPanel(); body()", connected=connected)
        self.assertIn("正在读取连接状态", reopened)
        self.assertNotIn("已连接", reopened)

    def test_the_new_project_picker_lists_what_the_login_reaches_and_is_not_there_when_github_is_off(self) -> None:
        """F67: the list is grouped by account, a repository the login cannot push to stays a choice with a mark, and
        where GitHub has more than was read the list says so."""
        repos = {"total_count": 3, "truncated": True, "installations": [
            {"id": 1, "account": "octo<i>", "total_count": 2, "truncated": False, "repositories": [
                {"full_name": "octo/api<script>", "private": True, "default_branch": "main", "clone_url": "x", "can_push": True},
                {"full_name": "octo/site", "private": False, "default_branch": "trunk", "clone_url": "y", "can_push": False}]},
            {"id": 2, "account": "big-org", "total_count": 1230, "truncated": True, "repositories": [
                {"full_name": "big-org/a", "private": True, "default_branch": "main", "clone_url": "z", "can_push": True}]},
        ]}

        def item(state: str, enabled: bool = True) -> dict:
            return {"id": "github", "enabled": enabled, "status": {"state": state, "account": "octo"}}

        views = {
            "unknown": {"item": None}, "off": {"item": item("connected", enabled=False), "open": True, "repos": repos},
            "not_connected": {"item": item("not_connected")}, "reconnect": {"item": item("needs_reconnect")},
            "closed": {"item": item("connected")},
            "open": {"item": item("connected"), "open": True, "repos": repos},
            "filtered": {"item": item("connected"), "open": True, "repos": repos, "filter": " SITE "},
            "no_match": {"item": item("connected"), "open": True, "repos": repos, "filter": "zzz"},
            "empty": {"item": item("connected"), "open": True, "repos": {"installations": []}},
            "failed": {"item": item("connected"), "open": True, "error": "GitHub 返回了错误。"},
            "picked": {"item": item("connected"), "picked": repos["installations"][0]["repositories"][1]},
        }
        html = run_panel("Object.fromEntries(Object.entries(__data.views).map(([name, view]) => [name, githubPickerHtml(view)]))", views=views)
        self.assertEqual((html["unknown"], html["off"]), ("", ""))
        for name in ("not_connected", "reconnect"):
            self.assertIn('data-github-pick="integrations"', html[name])
            self.assertNotIn('data-github-pick="open"', html[name])
        self.assertIn("还没有连接 GitHub", html["not_connected"])
        self.assertIn("octo 的 GitHub 登录需要重新连接", html["reconnect"])
        self.assertIn('data-github-pick="open"', html["closed"])
        self.assertIn("已用 octo 登录", html["closed"])
        self.assertNotIn("data-github-repo", html["closed"])

        opened = html["open"]
        for raw in ("<script", "<i>"):
            self.assertNotIn(raw, opened)
        self.assertEqual(re.findall(r'data-github-repo="([^"]+)"', opened), ["octo/api&lt;script&gt;", "octo/site", "big-org/a"])
        self.assertLess(opened.index("octo&lt;i&gt;"), opened.index("big-org</span>"))
        site = opened[opened.index('data-github-repo="octo/site"'):opened.index("big-org</span>")]
        self.assertIn(">公开</span>", site)
        self.assertIn("只读：结果推不回去", site)
        self.assertEqual(opened.count("只读：结果推不回去"), 1)
        self.assertEqual(opened.count(">私有</span>"), 2)
        self.assertIn("这里只列出前 1 个，GitHub 上共有 1230 个", opened)
        self.assertIn("账号太多：这里只列出前 2 个，GitHub 上共有 3 个", opened)
        for control in ('id="pd-github-filter"', 'data-github-pick="reload"'):
            self.assertIn(control, opened)

        self.assertEqual(re.findall(r'data-github-repo="([^"]+)"', html["filtered"]), ["octo/site"])
        self.assertIn("共有 1230 个", html["filtered"], "a cut list may hold the match: the note stays while filtering")
        self.assertNotIn("data-github-repo", html["no_match"])
        self.assertIn("没有名字里带「zzz」的仓库", html["no_match"])
        self.assertIn("把仓库选给 BrainSwat", html["empty"])
        self.assertIn("读不到仓库列表：GitHub 返回了错误。", html["failed"])
        self.assertIn("这个登录对它没有推送权限", html["picked"])

    def test_the_picker_reads_the_list_when_opened_and_a_choice_fills_only_what_is_still_empty(self) -> None:
        connected = {"id": "github", "enabled": True, "status": {"state": "connected", "account": "octo"}}
        repo = {"full_name": "Team/My Shop.JS", "private": True, "default_branch": "trunk",
                "clone_url": "https://github.com/Team/My-Shop.JS.git", "can_push": True}
        answers = {"/api/live/github/repositories": {"status": 200, "body": {"installations": [{"account": "Team", "repositories": [repo]}]}}}
        result = run_panel(
            "(async () => {"
            " const handlers = {}, part = { innerHTML: '', focus() {} }, picked = [];"
            " const slot = { innerHTML: '', classList: { toggle() {} }, addEventListener: (type, fn) => { handlers[type] = fn; }, querySelector: () => part };"
            " const picker = createGithubRepoPicker(slot, { onPick: (r) => picked.push(r.full_name), onStale() {} });"
            " const click = (attr, dataset) => handlers.click({ target: { closest: (sel) => (sel === '[' + attr + ']' ? { dataset } : null) } });"
            " picker.setItem(__data.connected); const before = calls.length;"
            " click('data-github-pick', { githubPick: 'open' }); await settle(); const opened = slot.innerHTML;"
            " click('data-github-pick', { githubPick: 'reload' }); await settle();"
            " click('data-github-repo', { githubRepo: __data.repo.full_name }); const chosen = slot.innerHTML;"
            " picker.addressChanged('https://example.test/other.git'); const retyped = slot.innerHTML;"
            " picker.setItem({ ...__data.connected, enabled: false });"
            " const told = []; CustomEvent = function (type) { this.type = type; }; document.dispatchEvent = (e) => told.push(e.type);"
            " closeIntegrationsPage();"
            " return { before, opened, calls, picked, chosen, retyped, off: slot.innerHTML, told,"
            "  fresh: githubPickedFields(__data.repo, {}, ['my-shop-js']), typed: githubPickedFields(__data.repo, { id: 'shop', name: 'Shop' }, []),"
            "  ids: ['a', '-xy-', 'ok', 'A.b c', 'x'.repeat(40)].map((name) => githubProposedProjectId('o/' + name, ['ok'])) }; })()",
            connected=connected, repo=repo, answers=answers)
        self.assertEqual(result["before"], 0, "nothing is read until the list is opened")
        self.assertEqual(result["calls"], ["GET /api/live/github/repositories"] * 2)
        self.assertIn('id="pd-github-filter"', result["opened"])
        self.assertEqual(result["picked"], ["Team/My Shop.JS"])
        self.assertIn("已选 Team/My Shop.JS", result["chosen"])
        self.assertNotIn("pd-github-filter", result["chosen"])
        self.assertNotIn("已选", result["retyped"], "an address typed over the choice is no longer that repository")
        self.assertEqual(result["off"], "")
        # Whatever shows what an integration offers (this dialog, the project in the inspector) reads it again then.
        self.assertEqual(result["told"], ["bswat:integrations-closed"])
        url = "https://github.com/Team/My-Shop.JS.git"
        self.assertEqual(result["fresh"], {"url": url, "branch": "trunk", "id": "my-shop-js-2", "name": "My Shop.JS"})
        self.assertEqual(result["typed"], {"url": url, "branch": "trunk", "id": "shop", "name": "Shop"})
        self.assertEqual(result["ids"], ["", "xy", "ok-2", "a-b-c", "x" * 32])  # the Broker's rule for an ID, or nothing

    def test_every_text_exists_in_both_languages_and_every_server_reason_has_its_own_words(self) -> None:
        messages, reason_keys, state_keys = run_panel("[I18N_MESSAGES, GITHUB_REASON_KEYS, INTEGRATION_STATE_KEYS]")
        source = (JS / "github-panel.js").read_text(encoding="utf-8") + (JS / "integrations.js").read_text(encoding="utf-8")
        used = set(re.findall(r'\bt\(\s*"([a-zA-Z0-9_.-]+)"', source)) | set(reason_keys.values()) | set(state_keys.values())
        for item in INTEGRATIONS:
            used |= {item.name_key, item.description_key}
        self.assertEqual(sorted(state_keys), sorted(STATES))
        self.assertGreater(len(used), 60)
        for key in sorted(used):
            self.assertTrue(messages["zh"].get(key), key)
            self.assertTrue(messages["en"].get(key), key)
        self.assertEqual(sorted(reason_keys), sorted(REASONS))
        self.assertFalse(re.search(r"[一-鿿]", re.sub(r"//.*|/\*.*?\*/", "", source, flags=re.S)))
        scripts = re.findall(r'<script\s+src="/js/([^"]+)"', (STATIC / "index.html").read_text(encoding="utf-8"))
        self.assertLess(scripts.index("github-panel.js"), scripts.index("bootstrap.js"))
        self.assertLess(scripts.index("core.js"), scripts.index("integrations.js"))
        self.assertLess(scripts.index("integrations.js"), scripts.index("github-panel.js"))

    def test_the_integrations_page_draws_a_card_per_listed_integration_and_off_claims_no_connection(self) -> None:
        def item(**over: object) -> dict:
            return {"id": "github", "name_key": "integration.github.name", "description_key": "integration.github.description",
                    "enabled": True, "capabilities": ["repositories"], "status": {"state": "not_connected", "account": None, "reason": None, "message": None}, **over}

        def status(state: str, **over: object) -> dict:
            return {"state": state, "account": None, "reason": None, "message": None, **over}

        cards = {
            "fresh": item(),
            "connected": item(status=status("connected", account="octo<b>")),
            "renew": item(status=status("needs_reconnect", account="octo", reason="refresh_rejected", message="x")),
            "unknown": item(id="other", name_key="integration.github.name", status=status("error", reason="odd", message="The server's <own> words")),
            "off": item(enabled=False, status=status("connected", account="octo")),
            "off_empty": item(enabled=False),
        }
        html = run_panel("Object.fromEntries(Object.entries(__data.cards).map(([k, v]) => [k, integrationCardHtml(v)]))", cards=cards)
        self.assertIn(">未连接</span>", html["fresh"])
        self.assertIn(">连接</button>", html["fresh"])
        self.assertIn('data-integration-toggle="github" checked', html["fresh"])
        self.assertIn('>已连接</span><span class="integration-account">octo&lt;b&gt;</span>', html["connected"])
        self.assertIn(">打开</button>", html["connected"])
        self.assertIn(">需要重新连接</span>", html["renew"])
        self.assertIn("GitHub 不再接受保存的登录", html["renew"])
        # An integration without a window of its own gets a card and a switch from the list alone.
        self.assertIn("The server's &lt;own&gt; words", html["unknown"])
        self.assertNotIn("data-integration-open", html["unknown"])
        self.assertIn('data-integration-toggle="other"', html["unknown"])
        self.assertIn(">已关闭</span>", html["off"])
        self.assertIn("octo 的登录还保存着", html["off"])
        self.assertNotIn("已连接", html["off"])
        self.assertNotIn(" checked", html["off"])
        self.assertNotIn("登录还保存着", html["off_empty"])

        page = run_panel(
            "(async () => { await openIntegrationsPage(); const first = body('#integrations-modal-body');"
            " await setIntegrationEnabled('github', false);"
            " return [first, body('#integrations-modal-body'), calls, integrationsPageHtml({ list: null, error: '', busy: '' })]; })()",
            "en-US",
            answers={"/api/live/integrations": {"status": 200, "body": {"integrations": [cards["connected"]]}},
                     "/api/live/integrations/github/enabled": {"status": 200, "body": {"integrations": [cards["off"]]}}})
        first, after, calls, loading = page
        self.assertIn(">Connected</span>", first)
        self.assertIn(">Off</span>", after)
        self.assertEqual(calls, ["GET /api/live/integrations", "POST /api/live/integrations/github/enabled"])
        # A connection being made is finished on the service's site: the page reads again until it is over.
        polls = run_panel(
            "(async () => { await openIntegrationsPage(); const waiting = [...timers]; timers.length = 0;"
            " integrationsState.list = [__data.done]; renderIntegrationsPage(); return [waiting, [...timers]]; })()",
            answers={"/api/live/integrations": {"status": 200, "body": {"integrations": [item(status=status("connecting"))]}}},
            done=cards["connected"])
        self.assertEqual(polls, [[3000], []])
        self.assertIn("Reading the integrations", loading)


if __name__ == "__main__":
    unittest.main()
