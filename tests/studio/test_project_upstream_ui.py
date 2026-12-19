"""F67: what Studio says about a project's upstream repository, its host token and a refusal from the Broker."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio

from tests.studio.test_theme_tokens import NODE_BIN

JS = Path(ma_studio.__file__).resolve().parent / "static" / "js"


def run_upstream(expr: str, lang: str = "zh-CN", setup: str = "", **data: object) -> object:
    """Evaluate `expr` with the upstream scripts loaded; `setup` is JavaScript run on `ctx` before they load."""
    script = f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelectorAll: () => [] }},
  window: {{}}, localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  navigator: {{ language: {json.dumps(lang)} }}, Date, Map, Set, URL, URLSearchParams,
  setTimeout: () => 0, clearTimeout: () => {{}}, setInterval: () => 0, clearInterval: () => {{}},
  __data: {json.dumps(data, ensure_ascii=False)},
}};
vm.createContext(ctx);
{setup}
for (const name of ["i18n.js", "core.js", "project-upstream.js", "project-dialog.js"]) {{
  vm.runInContext(fs.readFileSync({json.dumps(str(JS))} + "/" + name, "utf8"), ctx, {{ filename: name }});
}}
process.stdout.write(JSON.stringify(vm.runInContext({json.dumps(expr)}, ctx)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", timeout=20, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"node failed:\n{proc.stderr}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class ProjectUpstreamUiTests(unittest.TestCase):
    def test_a_refusal_reads_in_plain_words_in_both_languages(self) -> None:
        expr = (
            "[upstreamErrorText({ detail: { code: 'branch_not_found', message: 'x', detail: 'trunk, release' } }),"
            " upstreamErrorText({ code: 'not_fast_forward', message: 'x', detail: '' }),"
            " upstreamErrorText({ code: 'state', message: 'Project has no code yet' }),"
            " upstreamErrorText(new Error('HTTP 500'))]"
        )
        missing_branch, rewritten, other, plain = run_upstream(expr)
        self.assertEqual(missing_branch, "仓库里没有这个分支。现有的分支： trunk, release")
        self.assertEqual(rewritten, "上游分支的历史被改写了，不能快进同步；Broker 这边没有改动。")
        self.assertEqual((other, plain), ("Project has no code yet", "HTTP 500"))  # no known code: as the Broker wrote it
        english = run_upstream(expr, lang="en")
        self.assertEqual(english[0], "The repository has no such branch. It has: trunk, release")

    def test_a_login_is_named_where_it_is_used_and_connecting_is_offered_only_for_its_own_host(self) -> None:
        """F67: the token line says which of the three sources git uses, and a refusal that involves a login says
        whose it is and where its reach is changed; a host no integration speaks for hears nothing about GitHub."""
        login = {"integration": "github", "state": "connected", "account": "octo"}
        credentials = [
            {"host": "github.com", "set": True, "source": "integration", "set_at": "2027-01-15T08:00:05Z", "login": login},
            {"host": "github.com", "set": False, "source": None, "login": {**login, "state": "not_connected", "account": None}},
            {"host": "github.com", "set": False, "source": None, "login": {**login, "state": "needs_reconnect"}},
            {"host": "github.com", "set": True, "source": "operator", "set_at": "2026-12-16T08:00:00Z", "login": login},
        ]
        who = {"integration": "github", "account": "octo", "access_url": "https://github.com/apps/brainswat/installations/new"}
        errors = [
            {"code": "auth_required", "message": "x", "detail": ""},
            {"code": "auth_required", "message": "x", "detail": "", "integration": "github"},
            {"code": "login_no_access", "message": "x", "detail": "", **who},
            {"code": "login_reconnect", "message": "x", "detail": "", "integration": "github", "account": "octo"},
            {"code": "protocol_rewritten", "message": "x", "detail": "fatal: transport 'ssh' not allowed"},
        ]
        expr = ("[__data.credentials.map((c) => [upstreamTokenStateText(c.host, c), upstreamTokenRemovable(c)]),"
                " __data.errors.map((e) => upstreamErrorText({ detail: e }))]")
        states, refusals = run_upstream(expr, credentials=credentials, errors=errors)
        self.assertEqual(states, [
            ["github.com 用的是 GitHub 登录（octo，2027-01-15 连接）。在这里保存令牌的话，改用令牌。", False],
            ["github.com 还没有保存令牌，GitHub 也没有连接（公开仓库都不需要）。", False],
            ["github.com 没有保存令牌；GitHub 登录（octo）需要到「集成」里重新连接。", False],
            ["github.com 的令牌已保存（2026-12-16）。令牌不会再显示，只能替换或移除。", True],
        ])
        self.assertEqual(refusals, [
            "主机没有向未登录的访问显示这个仓库：它是私有的（请为这个主机保存令牌），或者地址写错了。",
            "主机没有向未登录的访问显示这个仓库：它是私有的（请在「集成」里连接 GitHub，或为这个主机保存令牌），或者地址写错了。",
            "GitHub 登录（octo）访问不了这个仓库。请到 GitHub 上把它加进这个 App 可以访问的仓库："
            "https://github.com/apps/brainswat/installations/new ；或者检查地址。",
            "GitHub 登录（octo）已过期或被撤销，请到「集成」里重新连接。",
            "运行 Broker 的账号的 git 配置把这个地址改写成了别的协议（url.<base>.insteadOf 规则，常见的是把 https://github.com/ 改成 SSH）。"
            "BrainSwat 只用 HTTPS 和保存的登录访问 git 主机：请去掉针对这个主机的那条规则。 fatal: transport 'ssh' not allowed",
        ])
        states, refusals = run_upstream(expr, lang="en", credentials=credentials, errors=errors)
        self.assertEqual(states[0][0], "github.com uses the GitHub login as octo (connected 2027-01-15). A token saved here is used instead.")
        self.assertEqual(refusals[:4], [
            "The host did not show this repository without a login: it is private (store a token for the host) or the address is wrong.",
            "The host did not show this repository without a login: it is private (connect GitHub in Integrations, or store a token"
            " for the host) or the address is wrong.",
            "The GitHub login as octo cannot reach this repository. Add it to the repositories the app may reach on GitHub:"
            " https://github.com/apps/brainswat/installations/new — or check the address.",
            "The GitHub login as octo has expired or was revoked. Connect it again in Integrations.",
        ])
        self.assertIn("url.<base>.insteadOf", refusals[4])

    def test_the_open_project_reads_its_upstream_again_when_the_integrations_window_closes(self) -> None:
        """A login connected, disconnected or switched off there changes what git uses for the host: the token
        line of the project in the inspector must not keep saying what held before."""
        setup = (
            'ctx.document.addEventListener = (type, fn) => { if (type === "bswat:integrations-closed") ctx.closed = fn; };'
            'ctx.document.getElementById = () => (ctx.shown ? { dataset: { projectId: ctx.shown }, textContent: "",'
            ' classList: { toggle() {}, add() {}, remove() {} } } : null);'
        )
        asked = run_upstream(
            "const asked = []; apiFetch = async (url) => { asked.push(url); return {}; };"
            "closed();"  # no project open: nothing to read
            "shown = 'web'; appState.live.upstreamView = { projectId: 'other', data: null }; closed();"  # another project's view
            "appState.live.upstreamView = { projectId: 'web', data: null }; closed(); asked", setup=setup)
        # B136: which token git uses now; whether the upstream has something new is the sync plan's to say.
        self.assertEqual(asked, ["/api/live/projects/web/upstream"])

    def test_the_inspector_block_escapes_the_address_and_never_holds_a_token(self) -> None:
        projects = [
            {"project_id": "web", "integration_commit": "ab" * 20,
             "config": {"upstream": {"url": "https://git.example.test/t/<b>x</b>.git", "branch": "main"}}},
            {"project_id": "local", "integration_commit": "ab" * 20, "config": {"upstream": {"url": "/srv/git/x.git", "branch": "main"}}},
            {"project_id": "waiting", "integration_commit": None, "config": {"upstream": {"url": "/srv/git/y.git", "branch": "main"}}},
            {"project_id": "plain", "integration_commit": "ab" * 20, "config": {}},
        ]
        credential = {"host": "git.example.test", "set": True, "set_at": "2026-12-16T08:00:00Z", "source": "operator"}
        web, web_token, local_token, plain, waiting, waiting_html, texts = run_upstream(
            "appState.live.projects = __data.projects;"
            "[upstreamBlockHtml('web') + upstreamPushHtml('web', true), upstreamTokenHtml('web', true), upstreamTokenHtml('local', true),"
            " upstreamBlockHtml('plain') + upstreamPushHtml('plain', true), projectCodeState('waiting'), projectCodeStateHtml('waiting'),"
            " [upstreamTokenStateText('git.example.test', __data.credential), upstreamTokenStateText('git.example.test', null),"
            "  upstreamTokenStateText('github.com', { set: true, source: 'github_pr' }), upstreamTokenStateText('', null),"
            "  upstreamHostOf(' https://Git.Example.test:8443/a/b.git '), upstreamHostOf('/srv/git/x.git'), upstreamHostOf('git@h:a/b')]]",
            projects=projects, credential=credential)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;.git", web)
        self.assertNotIn("<b>x", web)
        # B136: syncing is the inspector's one Sync ↓; only pushing the result branch stays (in Settings).
        self.assertIn('id="btn-upstream-push"', web)
        for control in ("btn-upstream-sync", "btn-upstream-check"):
            self.assertNotIn(f'id="{control}"', web)
        self.assertIn('type="password"', web_token)  # write-only: no value attribute, nothing to read back
        self.assertNotIn("value=", web_token)
        self.assertEqual((local_token, plain), ("", ""))  # a local path needs no token; no upstream, no block
        self.assertEqual(waiting["text"], "还没有代码：从 /srv/git/y.git 获取没有完成")
        self.assertIn('data-code-state-action="refetch"', waiting_html)
        self.assertEqual(texts, [
            "git.example.test 的令牌已保存（2026-12-16）。令牌不会再显示，只能替换或移除。",
            "git.example.test 还没有保存令牌（公开仓库不需要）。",
            "github.com 用的是「GitHub PR」设置里的令牌文件。", "本机路径不需要令牌。",
            "git.example.test:8443", "", "",
        ])
