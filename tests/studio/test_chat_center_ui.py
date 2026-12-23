"""F54 chat run center (docs/14): the pure renderers and rules of static/js/chat.js, run in Node."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio

from tests.studio.test_theme_tokens import NODE_BIN

JS = Path(ma_studio.__file__).resolve().parent / "static" / "js"


def run_chat(expr: str, **data: object) -> object:
    """Evaluate `expr` (a promise is awaited) after loading i18n.js, core.js and chat.js; `data` is `__data`."""
    script = f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelectorAll: () => [] }},
  window: {{}}, localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  navigator: {{ language: "zh-CN" }}, Date, Map, Set, URLSearchParams,
  setTimeout: () => 0, clearTimeout: () => {{}}, setInterval: () => 0, clearInterval: () => {{}},
  __data: {json.dumps(data, ensure_ascii=False)},
}};
vm.createContext(ctx);
for (const name of ["i18n.js", "core.js", "markdown.js", "deliver.js", "chat.js"]) {{
  vm.runInContext(fs.readFileSync({json.dumps(str(JS))} + "/" + name, "utf8"), ctx, {{ filename: name }});
}}
Promise.resolve(vm.runInContext({json.dumps(expr)}, ctx)).then((value) => process.stdout.write(JSON.stringify(value)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", timeout=20, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"node failed:\n{proc.stderr}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class ChatCenterRenderTests(unittest.TestCase):
    def test_cards_split_across_feed_pages_merge_into_one_without_repeating_tasks(self) -> None:
        first = [{"kind": "tasks_dispatched", "run_id": "r1", "seq": 3, "tasks": [{"task_id": "a"}]}]
        second = [
            {"kind": "tasks_dispatched", "run_id": "r1", "seq": 4, "tasks": [{"task_id": "a"}, {"task_id": "b"}]},
            {"kind": "tasks_dispatched", "run_id": "r2", "seq": 5, "tasks": [{"task_id": "c"}]},
        ]
        merged = run_chat("mergeChatCards(__data.first, __data.second)", first=first, second=second)
        self.assertEqual([(c["run_id"], c["seq"], [t["task_id"] for t in c["tasks"]]) for c in merged],
                         [("r1", 4, ["a", "b"]), ("r2", 5, ["c"])])

    def test_a_proposal_can_start_only_while_its_conversation_is_free_and_it_has_not_started(self) -> None:
        card = {"kind": "brain_reply", "message_id": "m1", "proposal": {"title": "加乘法", "goal": "g"}}
        free = {"conversation": {"conversation_id": "c1"}, "cards": [card]}
        busy = {"conversation": {"conversation_id": "c1", "active_run_id": "r1"}, "cards": [card]}
        archived = {"conversation": {"conversation_id": "c1", "archived_at": "2026-12-13T00:00:00Z"}, "cards": [card]}
        started = {"conversation": {"conversation_id": "c1"},
                   "cards": [card, {"kind": "run_started", "run_id": "r1", "from_message_id": "m1"}]}
        result = run_chat(
            "[__data.free, __data.busy, __data.archived, __data.started].map((feed) => chatProposalStartable(__data.card, feed))",
            card=card, free=free, busy=busy, archived=archived, started=started,
        )
        self.assertEqual(result, [True, False, False, False])

    def test_cards_escape_text_and_show_the_start_button_only_on_a_startable_proposal(self) -> None:
        card = {"kind": "brain_reply", "seq": 1, "message_id": "m1", "text": "<img src=x onerror=alert(1)>",
                "proposal": {"title": "加乘法", "goal": "改 calc.py"}}
        feed = {"conversation": {"conversation_id": "c1"}, "cards": [card]}
        busy = {"conversation": {"conversation_id": "c1", "active_run_id": "r1"}, "cards": [card]}
        open_html, busy_html = run_chat(
            "[chatCardHtml(__data.card, { feed: __data.feed }), chatCardHtml(__data.card, { feed: __data.busy })]",
            card=card, feed=feed, busy=busy,
        )
        self.assertNotIn("<img", open_html)
        self.assertIn("&lt;img src=x", open_html)
        self.assertIn('data-chat-start-proposal="m1"', open_html)
        self.assertNotIn("data-chat-start-proposal", busy_html)

    def test_list_groups_conversations_and_bulk_archive_leaves_unread_ones(self) -> None:
        convs = [
            {"conversation_id": "c1", "title": "在做", "state": "active"},
            {"conversation_id": "c2", "title": "做完已读", "state": "done", "unread": 0},
            {"conversation_id": "c3", "title": "做完未读", "state": "done", "unread": 2},
            {"conversation_id": "c4", "title": "New conversation", "state": "chat"},
        ]
        html = run_chat("chatListHtml(__data.convs, { selectedId: 'c1' })", convs=convs)
        self.assertIn("新对话", html)  # the Broker's default title reads in the UI language
        self.assertNotIn("New conversation", html)
        self.assertLess(html.index("进行中"), html.index("在做"))
        self.assertLess(html.index("已完成"), html.index("做完已读"))
        self.assertIn('data-chat-archive-done="1"', html)

    def test_an_approved_scope_override_is_not_shown_as_a_hand_off(self) -> None:
        card = {"kind": "scope_override", "seq": 7, "run_id": "r1", "task": {"task_id": "ui", "title": "登录页"},
                "files": ["docs/notes.md"]}
        html = run_chat("chatCardHtml(__data.card, { feed: { cards: [], state: {} } })", card=card)
        self.assertRegex(html, "「<button[^>]*>登录页</button>」改了范围外的 1 个文件，你同意了")
        self.assertIn("docs/notes.md", html)
        self.assertNotIn("转给你处理", html)

    def test_a_run_end_reads_as_task_outcomes_with_a_skipped_check_and_a_brain_stop_reason(self) -> None:
        done = {"kind": "run_completed", "seq": 5, "run_id": "r1", "summary": "Run 'r1' finished",
                "counts": {"accepted": 2, "failed": 1, "cancelled": 0},
                "closing_check": {"status": "FAILED", "finished_by": "b1", "reason": "测试不稳定"}}
        stopped = {"kind": "run_aborted", "seq": 6, "run_id": "r2", "summary": "Run 'r2' cancelled: 范围不对",
                   "counts": {"accepted": 0, "failed": 0, "cancelled": 3}, "by": "b1", "reason": "范围不对"}
        mine = {**stopped, "by": "operator"}
        html_done, html_stopped, html_mine = run_chat(
            "[__data.done, __data.stopped, __data.mine].map((card) => chatCardHtml(card, { feed: { cards: [], state: {} } }))",
            done=done, stopped=stopped, mine=mine,
        )
        self.assertIn("合入 2 个任务 · 1 个失败\n收尾检查没通过，Brain 结束了批次：测试不稳定", html_done)
        self.assertIn("tone-warn", html_done)
        self.assertIn("3 个取消\nBrain 停止了批次：范围不对", html_stopped)
        self.assertNotIn("范围不对", html_mine)  # the operator stopped it and knows why
        self.assertNotIn("Run '", html_done + html_stopped)

    def test_a_milestone_report_card_shows_its_title_and_whole_text_escaped(self) -> None:
        card = {"kind": "milestone_report", "seq": 9, "run_id": "r1", "title": "登录页",
                "text": "做完了 <b>两栏</b>\n没验证：手机宽度"}
        html = run_chat("chatCardHtml(__data.card, { feed: { cards: [], state: {} } })", card=card)
        self.assertIn("Brain 的批次报告：登录页", html)
        self.assertIn("<p>做完了 &lt;b&gt;两栏&lt;/b&gt;<br>没验证：手机宽度</p>", html)

    def test_a_turn_reply_folds_its_steps_and_after_a_reply_only_the_steps_show(self) -> None:
        turn = {"steps": ["💬 先看 <快照>", "🔧 MCP `ma-broker.submit_task_dag`"], "count": 7, "after_reply": False}
        own = {"kind": "brain_reply", "seq": 4, "message_id": "m1", "text": "派了 2 个任务", "turn": turn}
        folded = {**own, "seq": 5, "text": "已回复操作员", "notify_only": True, "turn": {**turn, "after_reply": True}}
        html_own, html_folded = run_chat(
            "[__data.own, __data.folded].map((card) => chatCardHtml(card, { feed: { cards: [], state: {} } }))",
            own=own, folded=folded,
        )
        self.assertIn('<div class="chat-msg-body md-body"><p>派了 2 个任务</p></div>', html_own)
        self.assertIn("思考过程（7 步） · 只列出最后 2 步", html_own)
        self.assertIn("<li>💬 先看 &lt;快照&gt;</li>", html_own)
        self.assertNotIn("chat-msg-brain", html_folded)  # the answer is the reply card before it
        self.assertIn('这一轮最后说：</span><div class="chat-turn-last-body md-body"><p>已回复操作员</p></div>', html_folded)
        self.assertIn("<li>🔧 MCP `ma-broker.submit_task_dag`</li>", html_folded)

    def test_a_running_turn_shows_its_last_three_steps_and_thinking_before_the_first(self) -> None:
        def feed(steps: list[str] | None) -> dict:
            brain = {"brain_id": "b1", "managed": True, "driver_state": "TURN_RUNNING", "turn_here": True,
                     "steps": {"steps": steps, "count": 9} if steps is not None else None}
            return {"conversation": {"conversation_id": "c1"}, "state": {"brain": brain}, "cards": []}

        live, waiting = run_chat(
            "[chatBrainStatusText(__data.live), chatBrainStatusText(__data.waiting)]",
            live=feed(["💬 先看快照", "🔧 `git log`", "🔧 MCP `ma-broker.get_project_snapshot`", "🔧 `" + "x" * 80 + "`"]),
            waiting=feed(None),
        )
        self.assertEqual(live, "Brain 正在：🔧 `git log` → 🔧 MCP `ma-broker.get_project_snapshot` → 🔧 `" + "x" * 56 + "…")
        self.assertEqual(waiting, "Brain 正在思考…")

    def test_a_stopped_brain_says_so_with_its_reason_and_a_button(self) -> None:
        def feed(**conversation) -> dict:
            brain = {"brain_id": "b1", "managed": True, "driver_state": "CIRCUIT_OPEN",
                     "stopped": {"reason": "<limit> resets 6pm", "limit": True}}
            return {"conversation": {"conversation_id": "c1", **conversation}, "state": {"brain": brain},
                    "cards": [{"kind": "operator_message"}]}

        html, archived = run_chat("[chatLiveHtml(__data.open), chatLiveHtml(__data.archived)]",
                                  open=feed(), archived=feed(archived_at="x"))
        self.assertIn("额度用完", html)
        self.assertIn("&lt;limit&gt; resets 6pm", html)
        self.assertIn('data-chat-restart-brain="b1"', html)
        self.assertNotIn("等它回复", html)
        self.assertNotIn("data-chat-restart-brain", archived)

    def test_the_task_named_in_a_card_title_opens_it(self) -> None:
        card = {"kind": "sent_back", "seq": 1, "run_id": "r1", "feedback": "x", "task": {"task_id": "t-1", "title": "A <b> $& 页"}}
        html = run_chat("chatCardHtml(__data.card, { feed: { cards: [], state: {} } })", card=card)
        self.assertRegex(html, r'data-chat-task="t-1" data-chat-run="r1"[^>]*>A &lt;b&gt; \$&amp; 页</button>')

    def test_reviews_wait_for_the_operator_only_in_the_suggest_level(self) -> None:
        def feed(autonomy: str, escalated: bool = False) -> dict:
            return {"conversation": {"conversation_id": "c1", "brain_id": "b1"},
                    "state": {"run": {"run_id": "r1", "autonomy": autonomy},
                              "in_review": [{"task_id": "a", "needs_operator": escalated}]}}

        suggest, semi, semi_escalated = run_chat(
            "[chatPendingHtml(__data.suggest), chatPendingHtml(__data.semi), chatPendingHtml(__data.esc)]",
            suggest=feed("suggest"), semi=feed("semi"), esc=feed("semi", escalated=True),
        )
        self.assertIn("1 个任务待验收", suggest)
        self.assertNotIn("待验收", semi)
        self.assertIn("Brain 正在验收 1 个任务", semi)
        self.assertIn("1 个任务待验收", semi_escalated)  # escalated: the operator's, whatever the level
        self.assertNotIn("Brain 正在验收", semi_escalated)

    def test_reading_a_conversation_marks_its_newest_reply_and_skips_notices(self) -> None:
        cards = [
            {"kind": "brain_reply", "message_id": "m1"},
            {"kind": "brain_reply", "message_id": "m2"},
            {"kind": "brain_reply", "message_id": "m3", "notify_only": True},
            {"kind": "operator_message", "message_id": "m4"},
        ]
        self.assertEqual(run_chat("chatLatestReplyId({ cards: __data.cards })", cards=cards), "m2")

    def test_plan_buttons_approve_only_the_tasks_still_waiting_and_vanish_once_approved(self) -> None:
        card = {"kind": "plan_proposed", "run_id": "r1", "seq": 5, "tasks": [{"task_id": "a"}, {"task_id": "b"}]}
        conv = {"conversation_id": "c1", "brain_id": "b1"}
        waiting = {"conversation": conv, "state": {"run": {"run_id": "r1"}, "awaiting_approval": [{"task_id": "b"}]}}
        approved = {"conversation": conv, "state": {"run": {"run_id": "r1"}, "awaiting_approval": []}}
        open_html, done_html = run_chat(
            "[chatCardActionsHtml(__data.card, __data.waiting), chatCardActionsHtml(__data.card, __data.approved)]",
            card=card, waiting=waiting, approved=approved,
        )
        self.assertIn('data-chat-approve="r1" data-chat-task-ids="b"', open_html)
        self.assertIn('data-chat-reject-plan="r1"', open_html)
        self.assertEqual(done_html, "")

    def test_accept_buttons_follow_who_reviews_and_an_escalation_always_comes_to_the_operator(self) -> None:
        def feed(autonomy: str) -> dict:
            return {"conversation": {"conversation_id": "c1", "brain_id": "b1"},
                    "state": {"run": {"run_id": "r1", "autonomy": autonomy}, "in_review": [{"task_id": "a"}]}}

        review = {"kind": "review_ready", "run_id": "r1", "task": {"task_id": "a"}}
        escalated = {"kind": "escalated", "run_id": "r1", "task": {"task_id": "a"}}
        suggest, semi, semi_escalated = run_chat(
            "[chatCardActionsHtml(__data.review, __data.suggest), chatCardActionsHtml(__data.review, __data.semi),"
            " chatCardActionsHtml(__data.escalated, __data.semi)]",
            review=review, escalated=escalated, suggest=feed("suggest"), semi=feed("semi"),
        )
        self.assertIn('data-chat-accept="a"', suggest)
        self.assertNotIn("data-chat-accept", semi)
        self.assertIn('data-chat-task="a"', semi)
        self.assertIn('data-chat-accept="a"', semi_escalated)

    def test_resume_shows_only_on_a_paused_run_and_delivery_only_on_the_latest_finished_run(self) -> None:
        paused_card = {"kind": "paused", "run_id": "r1", "seq": 3}
        paused = {"conversation": {"conversation_id": "c1"}, "state": {"run": {"run_id": "r1", "status": "PAUSED_CIRCUIT_OPEN"}}}
        running = {"conversation": {"conversation_id": "c1"}, "state": {"run": {"run_id": "r1", "status": "RUNNING"}}}
        first = {"kind": "run_completed", "run_id": "r1", "seq": 4}
        latest = {"kind": "run_completed", "run_id": "r2", "seq": 9}
        done = {"conversation": {"conversation_id": "c1", "project_id": "p1"}, "cards": [first, latest], "state": {}}
        busy = {"conversation": {"conversation_id": "c1", "project_id": "p1", "active_run_id": "r3"}, "cards": [first, latest], "state": {}}
        result = run_chat(
            "deliveryPlans.set('p1|r2', { at: Date.now(), plan: { kind: 'land', available: true,"
            " details: { path: '/src/calc', branch: 'trunk' } } });"
            "[chatCardActionsHtml(__data.paused_card, __data.paused), chatCardActionsHtml(__data.paused_card, __data.running),"
            " chatCardActionsHtml(__data.first, __data.done), chatCardActionsHtml(__data.latest, __data.done),"
            " chatCardActionsHtml(__data.latest, __data.busy)]",
            paused_card=paused_card, paused=paused, running=running, first=first, latest=latest, done=done, busy=busy,
        )
        self.assertIn('data-chat-resume="r1"', result[0])
        self.assertEqual(result[1], "")
        self.assertEqual(result[2], "")
        self.assertIn('data-chat-deliver="r2"', result[3])
        self.assertIn(">交付</span></button>", result[3])
        self.assertIn("先跑完整验收，通过后合进 /src/calc 的 trunk", result[3])
        self.assertEqual(result[4], "")

    def test_a_finished_run_offers_one_deliver_button_whose_sentence_is_the_brokers_and_shows_its_pr(self) -> None:
        """B135: the run-end card has one "Deliver" button; what it does (or why it cannot) is the Broker's delivery
        descriptor for this run, shown on hover; a pull request once asked for shows where it stands beside it."""
        done = {"kind": "run_completed", "run_id": "r1", "seq": 4, "counts": {"accepted": 2}}
        url = "https://github.com/o/calc/pull/12"

        def feed(pr=None):
            return {"conversation": {"conversation_id": "c1", "project_id": "p1"}, "cards": [done],
                    "state": {"pull_requests": {"r1": pr} if pr else {}}}

        plans = {
            "pr": {"kind": "pull_request", "available": True, "run_id": "r1",
                   "details": {"host": "github.com", "repository": "o/calc", "head": "bswat/r1", "base": "main"}},
            "files": {"kind": "write_back", "available": True, "details": {"path": "/home/me/<notes>"}},
            "other": {"kind": "pull_request", "available": False, "reason_code": "pr_other_host",
                      "details": {"host": "git.example.test"}},
            "pushed": {"kind": None, "available": False, "reason_code": "no_source", "details": {}},
        }
        result = run_chat(
            "const out = {};"
            "for (const [name, plan] of Object.entries(__data.plans)) {"
            "  deliveryPlans.set('p1|r1', { at: Date.now(), plan });"
            "  out[name] = chatCardActionsHtml(__data.done, __data.feed);"
            "}"
            "deliveryPlans.set('p1|r1', { at: Date.now(), plan: __data.plans.pr });"
            "out.publishing = chatCardActionsHtml(__data.done, __data.publishing);"
            "out.opened = chatCardActionsHtml(__data.done, __data.opened);"
            "deliveryPlans.clear(); out.loading = chatCardActionsHtml(__data.done, __data.feed);"
            "out",
            done=done, feed=feed(), plans=plans, publishing=feed({"status": "PUBLISHING"}),
            opened=feed({"status": "OPENED", "pr_number": 12, "pr_url": url}),
        )
        for html in result.values():
            self.assertEqual(html.count("data-chat-deliver"), 1)
            for old in ("data-chat-pr", "data-chat-land", "合入 main", "开 PR</button>"):
                self.assertNotIn(old, html)
        self.assertIn('aria-describedby="chat-deliver-tip-c4"', result["pr"])
        self.assertIn('id="chat-deliver-tip-c4">在 GitHub 上开 PR：o/calc，bswat/r1 → main</span>', result["pr"])
        self.assertNotIn("disabled", result["pr"])
        self.assertIn("把成果写回 /home/me/&lt;notes&gt;（只覆盖项目里的文件）", result["files"])
        self.assertRegex(result["other"], r"<button[^>]*disabled><svg[^>]*>.*?</svg><span class=\"sync-label\">交付</span></button>")
        self.assertIn("现在不能交付：项目代码来自 git.example.test，只能在 GitHub 上开 PR", result["other"])
        self.assertIn("现在不能交付：项目的代码是推送进来的", result["pushed"])
        self.assertIn("正在开 PR…", result["publishing"])
        self.assertIn(f'href="{url}" target="_blank" rel="noopener noreferrer"', result["opened"])
        self.assertIn("PR #12", result["opened"])
        self.assertRegex(result["loading"], r'<button[^>]*data-loading="1"[^>]*disabled><svg[^>]*>.*?</svg><span class="sync-label">交付</span></button>')

    def test_up_to_date_pr_on_run_card_renders_single_pr_link_without_deliver_button(self) -> None:
        done = {"kind": "run_completed", "run_id": "r1", "seq": 4, "counts": {"accepted": 2}}
        url = "https://github.com/o/calc/pull/12"
        feed = {
            "conversation": {"conversation_id": "c1", "project_id": "p1"},
            "cards": [done],
            "state": {"pull_requests": {"r1": {"status": "OPENED", "pr_number": 12, "pr_url": url}}},
        }
        plan = {
            "kind": "pull_request", "available": True, "run_id": "r1",
            "details": {
                "host": "github.com", "repository": "o/calc", "head": "bswat/r1", "base": "main",
                "pull_request": {"status": "OPENED", "pr_number": 12, "pr_url": url, "up_to_date": True},
            },
        }
        html = run_chat(
            "deliveryPlans.set('p1|r1', { at: Date.now(), plan: __data.plan });"
            "chatCardActionsHtml(__data.done, __data.feed)",
            done=done, feed=feed, plan=plan,
        )
        self.assertNotIn("data-chat-deliver", html)
        self.assertEqual(html.count(f'href="{url}"'), 1)
        self.assertIn("在 GitHub 上看 PR #12", html)
        self.assertIn("PR #12 已是这个批次的最新结果", html)

    def test_chat_deliver_refetches_plan_once_when_pr_becomes_opened(self) -> None:
        done = {"kind": "run_completed", "run_id": "r1", "seq": 4, "counts": {"accepted": 2}}
        url = "https://github.com/o/calc/pull/12"
        opened_feed = {
            "conversation": {"conversation_id": "c1", "project_id": "p1"},
            "cards": [done],
            "state": {"pull_requests": {"r1": {"status": "OPENED", "pr_number": 12, "pr_url": url}}},
        }
        busy_plan = {
            "kind": "pull_request", "available": False, "reason_code": "busy", "run_id": "r1",
            "details": {"pull_request": {"status": "PUBLISHING", "pr_number": None, "pr_url": None, "up_to_date": False}},
        }
        fresh_plan = {
            "kind": "pull_request", "available": True, "run_id": "r1",
            "details": {
                "host": "github.com", "repository": "o/calc", "head": "bswat/r1", "base": "main",
                "pull_request": {"status": "OPENED", "pr_number": 12, "pr_url": url, "up_to_date": True},
            },
        }
        res = run_chat(
            """(async () => {
              const calls = [];
              let nextPlan = __data.busy_plan;
              globalThis.apiFetch = async (u) => { calls.push(u); return nextPlan; };
              globalThis.chatDeliveryLoaded = () => {};
              deliveryPlans.set("p1|r1", { at: Date.now(), loading: false, plan: __data.busy_plan });
              chatCardActionsHtml(__data.done, __data.opened_feed);
              await Promise.resolve();
              await Promise.resolve();
              chatCardActionsHtml(__data.done, __data.opened_feed);
              await Promise.resolve();
              const callsAfterStaleRetry = calls.length;

              nextPlan = __data.fresh_plan;
              deliveryPlans.set("p1|r2", { at: Date.now(), loading: false, plan: __data.busy_plan });
              const done2 = { ...__data.done, run_id: "r2" };
              const opened2 = {
                ...__data.opened_feed,
                cards: [done2],
                state: { pull_requests: { r2: { status: "OPENED", pr_number: 12, pr_url: __data.url } } },
              };
              chatCardActionsHtml(done2, opened2);
              await Promise.resolve();
              await Promise.resolve();
              const htmlAfterRefresh = chatCardActionsHtml(done2, opened2);
              return { calls, callsAfterStaleRetry, htmlAfterRefresh };
            })()""",
            done=done, opened_feed=opened_feed, busy_plan=busy_plan, fresh_plan=fresh_plan, url=url,
        )
        self.assertEqual(res["callsAfterStaleRetry"], 1)
        self.assertEqual(res["calls"], [
            "/api/live/projects/p1/delivery?run_id=r1",
            "/api/live/projects/p1/delivery?run_id=r2",
        ])
        self.assertNotIn("data-chat-deliver", res["htmlAfterRefresh"])
        self.assertEqual(res["htmlAfterRefresh"].count(f'href="{url}"'), 1)

    def test_pr_failure_outcomes_say_what_to_do(self) -> None:
        said = run_chat("[prOutcomeText('login_no_access'), prOutcomeText('login_reconnect')]")
        self.assertIn("把它选给 BrainSwat", said[0])
        self.assertIn("到「集成」里重新连接", said[1])

    def test_pr_cards_link_only_to_https_and_a_failure_reads_plainly(self) -> None:
        opened = {"kind": "pr_opened", "run_id": "r1", "seq": 7, "pr_number": 12, "updated": True,
                  "pr_url": "https://github.com/o/calc/pull/12", "head_branch": "bswat/r1", "base_branch": "main"}
        odd = {**opened, "seq": 8, "pr_url": "javascript:alert(1)"}
        old = {"kind": "pr_failed", "run_id": "r1", "seq": 9, "outcome": "push_rejected", "reason": "x"}
        failed = {"kind": "pr_failed", "run_id": "r1", "seq": 10, "outcome": "auth_failed",
                  "reason": "Cannot resolve GitHub token reference"}
        cards = [opened, odd, old, failed]
        still = {"conversation": {"conversation_id": "c1"}, "cards": cards,
                 "state": {"github_pr": True, "pull_requests": {"r1": {"status": "FAILED"}}}}
        fixed = {**still, "state": {"github_pr": True, "pull_requests": {"r1": {"status": "OPENED"}}}}
        off = {**still, "state": {**still["state"], "github_pr": False}}
        reopened = {**still, "conversation": {"conversation_id": "c1", "active_run_id": "r1"}}
        odd_failure = {**failed, "outcome": "something_new", "reason": ""}
        result = run_chat(
            "[chatCardHtml(__data.opened, { feed: __data.still }), chatCardHtml(__data.odd, { feed: __data.still }),"
            " chatCardHtml(__data.failed, { feed: __data.still }), chatCardActionsHtml(__data.old, __data.still),"
            " chatCardActionsHtml(__data.failed, __data.fixed), chatCardActionsHtml(__data.failed, __data.off),"
            " chatCardActionsHtml(__data.failed, __data.reopened), chatCardHtml(__data.odd_failure, { feed: __data.fixed })]",
            opened=opened, odd=odd, old=old, failed=failed, still=still, fixed=fixed, off=off, reopened=reopened,
            odd_failure=odd_failure,
        )
        self.assertIn("已更新 GitHub 上的 PR #12", result[0])
        self.assertIn("bswat/r1 → main", result[0])
        self.assertIn('href="https://github.com/o/calc/pull/12"', result[0])
        self.assertNotIn("href", result[1])
        self.assertIn("GitHub 令牌无效、没设置，或者没有这个仓库的权限", result[2])
        self.assertIn("Cannot resolve GitHub token reference", result[2])
        # B135: trying again is the run card's one "Deliver" button, not a second button here.
        self.assertNotIn("data-chat-pr", result[2])
        self.assertEqual(result[3:7], ["", "", "", ""])
        self.assertIn("开 PR 时出错", result[7])

    def test_the_behind_main_hint_offers_a_sync_only_when_it_can_fast_forward_and_work_can_start(self) -> None:
        behind = {"available": True, "branch": "main", "behind": 3, "fast_forward": True}
        diverged = {"available": True, "branch": "main", "behind": 3, "fast_forward": False}
        current = {"available": True, "branch": "main", "behind": 0, "fast_forward": False}
        sync, split, none, busy = run_chat(
            "[chatLagHtml(__data.behind, true), chatLagHtml(__data.diverged, true), chatLagHtml(__data.current, true),"
            " chatLagHtml(__data.behind, false)]",
            behind=behind, diverged=diverged, current=current,
        )
        self.assertIn("落后 main 3 个提交", sync)
        self.assertIn("data-chat-sync-start", sync)
        self.assertIn("分叉", split)
        self.assertNotIn("data-chat-sync", split)
        self.assertEqual((none, busy), ("", ""))

    def test_the_pinned_strip_lists_two_running_tasks_behind_a_toggle_and_skips_the_run_the_runs_tab_shows(self) -> None:
        brain = {"brain_id": "b1", "managed": True, "driver_state": "TURN_RUNNING", "turn_here": True, "steps": None}
        feed = {"conversation": {"conversation_id": "c1", "brain_id": "b1"}, "cards": [],
                "state": {"brain": brain, "run": {"run_id": "r1", "autonomy": "semi"},
                          "needs_decision": [{"task_id": "d"}],
                          "running": [{"task_id": f"t{i}", "title": f"任务{i}", "status": "RUNNING"} for i in range(4)]}}
        idle = {"conversation": {"conversation_id": "c1", "brain_id": "b1"}, "cards": [], "state": {"run": None}}
        folded, expanded, on_its_run, on_other_run, nothing = run_chat(
            "[chatLiveHtml(__data.feed), chatLiveHtml(__data.feed, { expanded: true }),"
            " chatLiveHtml(__data.feed, { shownRunId: 'r1' }), chatLiveHtml(__data.feed, { shownRunId: 'r0' }),"
            " chatLiveHtml(__data.idle)]",
            feed=feed, idle=idle,
        )
        self.assertEqual(folded.count('class="chat-task-line"'), 2)
        self.assertIn('data-chat-live-more aria-expanded="false">还有 2 个在执行<', folded)
        self.assertEqual(expanded.count('class="chat-task-line"'), 4)
        self.assertIn('aria-expanded="true">收起<', expanded)
        # One short pending line whose only button opens the run; the accept/approve buttons stay on the run card.
        self.assertIn("需要你：</strong> 1 个任务待决定", folded)
        self.assertEqual(folded.count("<button"), 4)  # view run, two task lines, the toggle
        self.assertIn('data-chat-open-run="r1"', folded)
        # The Runs tab showing this run has all of it already: only the Brain's live line stays.
        self.assertIn("Brain 正在思考…", on_its_run)
        self.assertNotIn("<button", on_its_run)
        self.assertEqual(on_other_run, folded)
        self.assertEqual(nothing, "")

    def test_a_draft_stays_with_its_conversation_and_a_sent_message_clears_only_that_one(self) -> None:
        result = run_chat("""(async () => {
          const input = { value: "" };
          const posted = [];
          document.getElementById = (id) => (id === "chat-input" ? input : null);
          apiFetch = async (path, options) => { posted.push([path, JSON.parse(options.body)]); return {}; };
          syncChatData = async () => {};
          showToast = () => {};
          const open = (id) => { chatState.selectedId = id; chatShowDraft(input); return input.value; };
          const type = (text) => { input.value = text; chatSaveDraft(text); };
          chatState.projectId = "p1";
          const seen = [];
          open("c1"); type("给 c1 的半句话");
          open(CHAT_NEW); type("新对话的目标");
          seen.push(open("c2"));
          type("c2 的草稿");
          seen.push(open("c1"));
          chatShowDraft(input);  // a refresh of the same conversation leaves the input alone
          type("给 c1 的一整句");
          await submitChatComposer(false);
          seen.push(input.value, open("c2"), open(CHAT_NEW), open("c1"));
          return { seen, posted };
        })()""")
        self.assertEqual(result["seen"], ["", "给 c1 的半句话", "", "c2 的草稿", "新对话的目标", ""])
        self.assertEqual(result["posted"], [["/api/live/conversations/c1/messages", {"text": "给 c1 的一整句"}]])

    def test_a_run_dispatched_straight_to_an_agent_is_not_called_an_earlier_run(self) -> None:
        direct, earlier, still_open = run_chat(
            "[chatListItemHtml(__data.direct, false), chatListItemHtml(__data.earlier, false),"
            " chatListItemHtml(__data.still_open, false)]",
            direct={"conversation_id": "run:r1", "legacy": True, "brain_id": None, "title": "补测试"},
            earlier={"conversation_id": "run:r2", "legacy": True, "brain_id": "b1", "title": "旧批次"},
            still_open={"conversation_id": "run:r3", "legacy": True, "brain_id": "b1", "title": "新批次", "active_run_id": "r3"},
        )
        self.assertIn("直接派活", direct)
        self.assertIn("以前的批次", earlier)
        self.assertIn("对话外的批次", still_open)
        self.assertNotIn("以前的批次", still_open)

    def test_an_open_run_from_outside_conversations_keeps_its_autonomy_select_and_is_not_called_earlier(self) -> None:
        open_run = {"conversation_id": "run:r1", "legacy": True, "read_only": True, "brain_id": "b1", "project_id": "p1",
                    "autonomy": "semi", "active_run_id": "r1"}
        done = {**open_run, "conversation_id": "run:r2", "active_run_id": None}
        other_canvas = {**open_run, "canvas_id": "cv1", "governing_canvas_id": "cv2"}
        feed = {"state": {"run": {"run_id": "r1", "autonomy": "full"}}}
        result = run_chat("""(() => {
          appState.live.connected = true;
          chatState.projectId = "p1";
          chatState.selectedId = "run:r1";
          const control = (conv) => chatAutonomyControl(conv, __data.feed, { block: chatComposerBlock(conv) });
          return { open: [chatComposerBlock(__data.open), control(__data.open)],
                   done: [chatComposerBlock(__data.done), control(__data.done)], other: control(__data.other) };
        })()""", open=open_run, done=done, other=other_canvas, feed=feed)
        self.assertEqual(result["open"], ["这个批次不是从对话里开的：可以在这里查看和操作，但不能发消息",
                                          {"runId": "r1", "disabled": False, "value": "full"}])  # the run's own level
        self.assertEqual(result["done"], ["以前的批次只读：要继续，开一个新对话", {"runId": None, "disabled": True, "value": "semi"}])
        self.assertEqual(result["other"]["disabled"], True)  # a canvas that does not govern the project changes nothing

    def test_runs_tab_selector_defaults_to_active_run_or_newest_and_dag_threshold(self) -> None:
        conv_done = {"conversation_id": "c1", "run_ids": ["r1", "r2"], "active_run_id": None}
        conv_active = {"conversation_id": "c1", "run_ids": ["r1", "r2", "r3"], "active_run_id": "r2"}
        mapped = [
            {"id": "r1", "title": "第一批", "raw_status": "COMPLETED", "started_at": "2026-12-14T01:00:00Z", "tasks": [{"status": "ACCEPTED"}]},
            {"id": "r2", "title": "第二批", "raw_status": "ACTIVE", "started_at": "2026-12-14T02:00:00Z", "tasks": [{"status": "RUNNING"}] * 9},
            {"id": "r3", "title": "第三批", "raw_status": "COMPLETED", "started_at": "2026-12-14T03:00:00Z", "tasks": [{"status": "ACCEPTED"}] * 8},
        ]
        res = run_chat(
            """(() => {
              const doneRuns = chatConversationRuns(__data.conv_done, { cards: [], state: {} }, __data.mapped);
              const activeRuns = chatConversationRuns(__data.conv_active, { cards: [], state: {} }, __data.mapped);
              return {
                doneOrder: doneRuns.map((r) => r.runId),
                doneDefault: chatDefaultSelectedRunId(__data.conv_done, doneRuns),
                activeDefault: chatDefaultSelectedRunId(__data.conv_active, activeRuns),
                selectorHtml: chatRunsSelectorHtml(doneRuns, "r2"),
                view8: chatDefaultRunDetailView(__data.mapped[2]),
                view9: chatDefaultRunDetailView(__data.mapped[1]),
              };
            })()""",
            conv_done=conv_done, conv_active=conv_active, mapped=mapped,
        )
        self.assertEqual(res["doneOrder"], ["r2", "r1"])
        self.assertEqual(res["doneDefault"], "r2")
        self.assertEqual(res["activeDefault"], "r2")
        self.assertIn('data-chat-select-run="r2" aria-pressed="true"', res["selectorHtml"])
        self.assertIn("已合入 1/1", res["selectorHtml"])
        self.assertEqual(res["view8"], "list")
        self.assertEqual(res["view9"], "dag")

    def test_feed_folds_run_progress_into_one_in_place_card_and_keeps_messages_reports_and_prs_separate(self) -> None:
        cards = [
            {"kind": "operator_message", "seq": 1, "text": "做登录"},
            {"kind": "run_started", "seq": 2, "run_id": "r1", "title": "登录功能", "started_by": "operator"},
            {"kind": "plan_proposed", "seq": 3, "run_id": "r1", "tasks": [{"task_id": "t1"}]},
            {"kind": "tasks_dispatched", "seq": 4, "run_id": "r1", "tasks": [{"task_id": "t1"}]},
            {"kind": "accepted", "seq": 5, "run_id": "r1", "tasks": [{"task_id": "t1"}]},
            {"kind": "run_completed", "seq": 6, "run_id": "r1", "counts": {"accepted": 1, "failed": 0, "cancelled": 0}},
            {"kind": "milestone_report", "seq": 7, "run_id": "r1", "title": "完成报告", "text": "已交付"},
            {"kind": "pr_opened", "seq": 8, "run_id": "r1", "pr_number": 9, "pr_url": "https://github.com/o/r/pull/9"},
            {"kind": "pr_failed", "seq": 9, "run_id": "r1", "outcome": "push_rejected", "reason": "rejected"},
            {"kind": "brain_reply", "seq": 10, "message_id": "m2", "text": "下一批？"},
            {"kind": "run_started", "seq": 11, "run_id": "r2", "title": "注册功能", "started_by": "brain"},
            {"kind": "plan_proposed", "seq": 12, "run_id": "r2", "tasks": [{"task_id": "t2"}]},
        ]
        feed = {
            "conversation": {"conversation_id": "c1", "project_id": "p1", "run_ids": ["r1", "r2"], "active_run_id": "r2"},
            "cards": cards,
            "state": {
                "run": {"run_id": "r2", "title": "注册功能", "status": "ACTIVE", "autonomy": "suggest", "task_counts": {"AWAITING_APPROVAL": 1}},
                "awaiting_approval": [{"task_id": "t2", "title": "注册表单"}],
                "in_review": [], "needs_decision": [], "running": [], "github_pr": False, "pull_requests": {},
            },
        }
        res = run_chat(
            """(() => {
              const entries = buildChatFeedEntries(__data.feed);
              const r1Entry = entries.find((e) => e.kind === "run_card" && e.run_id === "r1");
              const r2Entry = entries.find((e) => e.kind === "run_card" && e.run_id === "r2");
              return {
                shape: entries.map((e) => e.kind === "run_card" ? `run:${e.run_id}@${e.seq}` : e.card.kind),
                r1Html: chatRunCardHtml(r1Entry, { feed: __data.feed, mappedRuns: [] }),
                r2Html: chatRunCardHtml(r2Entry, { feed: __data.feed, mappedRuns: [] }),
              };
            })()""",
            feed=feed,
        )
        self.assertEqual(
            res["shape"],
            ["operator_message", "run:r1@2", "milestone_report", "pr_opened", "pr_failed", "brain_reply", "run:r2@11"],
        )
        self.assertIn("登录功能", res["r1Html"])
        self.assertIn("已完成", res["r1Html"])
        self.assertIn("已合入 1/1", res["r1Html"])
        self.assertIn('data-chat-open-run="r1"', res["r1Html"])
        self.assertIn("注册功能", res["r2Html"])
        self.assertIn('data-chat-approve="r2"', res["r2Html"])
        self.assertIn('data-chat-reject-plan="r2"', res["r2Html"])
        self.assertIn('data-chat-open-run="r2"', res["r2Html"])

    def test_read_only_conversation_disables_mutating_actions_on_run_card_and_runs_tab_only(self) -> None:
        base_conv = {"conversation_id": "c1", "project_id": "p1", "brain_id": "b1", "run_ids": ["r1"], "active_run_id": "r1"}
        cards = [
            {"kind": "run_started", "seq": 1, "run_id": "r1", "title": "修复", "started_by": "operator"},
            {"kind": "paused", "seq": 2, "run_id": "r1", "summary": "熔断"},
        ]
        state = {
            "run": {"run_id": "r1", "title": "修复", "status": "PAUSED_CIRCUIT_OPEN", "autonomy": "suggest", "task_counts": {"IN_REVIEW": 1, "AWAITING_APPROVAL": 1}},
            "awaiting_approval": [{"task_id": "t1", "title": "任务1"}],
            "in_review": [{"task_id": "t2", "title": "任务2", "needs_operator": True}],
            "needs_decision": [], "running": [], "github_pr": False, "pull_requests": {},
        }
        ro_feed = {"conversation": {**base_conv, "read_only": True}, "cards": cards, "state": state}
        rw_feed = {"conversation": {**base_conv, "read_only": False}, "cards": cards, "state": state}
        res = run_chat(
            """(() => {
              const roEntry = buildChatFeedEntries(__data.ro_feed)[0];
              const rwEntry = buildChatFeedEntries(__data.rw_feed)[0];
              const roSummary = chatRunSummary("r1", __data.ro_feed.conversation, __data.ro_feed, []);
              const rwSummary = chatRunSummary("r1", __data.rw_feed.conversation, __data.rw_feed, []);
              return {
                roCard: chatRunCardHtml(roEntry, { feed: __data.ro_feed, mappedRuns: [] }),
                rwCard: chatRunCardHtml(rwEntry, { feed: __data.rw_feed, mappedRuns: [] }),
                roExtra: chatRunExtraActionsHtml(roSummary, __data.ro_feed, { readOnly: chatIsReadOnly(__data.ro_feed.conversation) }),
                rwExtra: chatRunExtraActionsHtml(rwSummary, __data.rw_feed, { readOnly: chatIsReadOnly(__data.rw_feed.conversation) }),
              };
            })()""",
            ro_feed=ro_feed, rw_feed=rw_feed,
        )
        for attr in ('data-chat-approve="r1" data-chat-task-ids="t1"', 'data-chat-accept="t2"', 'data-chat-resume="r1"'):
            self.assertIn(f"{attr} disabled>", res["roCard"])
            self.assertIn(f"{attr}>", res["rwCard"])
        # Viewing buttons remain enabled even in read-only conversations.
        self.assertIn('data-chat-open-run="r1">', res["roCard"])
        self.assertNotIn('data-chat-open-run="r1" disabled', res["roCard"])
        self.assertIn('data-chat-resume="r1" disabled>', res["roExtra"])
        self.assertIn('data-chat-resume="r1">', res["rwExtra"])

    def test_markdown_security_escapes_html_blocks_unsafe_links_and_keeps_operator_plain(self) -> None:
        md = "\n\n".join([
            "<script>alert(1)</script> and <img src=x onerror=alert(1)>",
            "[js](javascript:alert(1)) [data](data:text/html,hi) [rel](/etc/passwd)",
            '![pic](https://example.com/a.png) and [quoted](https://example.com/a"onclick="x)',
        ])
        op = {"kind": "operator_message", "seq": 1, "text": "## **not bold** `code`"}
        brain = {"kind": "brain_reply", "seq": 2, "message_id": "m1", "text": md}
        op_html, brain_html = run_chat(
            "[chatCardHtml(__data.op, { feed: { cards: [], state: {} } }),"
            " chatCardHtml(__data.brain, { feed: { cards: [], state: {} } })]",
            op=op, brain=brain,
        )
        # Raw HTML renders as visible escaped text, never executable tags.
        self.assertNotIn("<script", brain_html)
        self.assertNotIn("<img", brain_html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", brain_html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", brain_html)
        # Unsafe link schemes and relative paths stay plain text without <a>.
        self.assertNotIn('href="javascript:', brain_html)
        self.assertNotIn('href="data:', brain_html)
        self.assertNotIn('href="/etc/passwd', brain_html)
        self.assertIn("[js](javascript:alert(1))", brain_html)
        self.assertIn("[data](data:text/html,hi)", brain_html)
        self.assertIn("[rel](/etc/passwd)", brain_html)
        # Images become safe links (never <img>); quotes in URL stay escaped inside href.
        self.assertIn('<a href="https://example.com/a.png" target="_blank" rel="noopener noreferrer">pic</a>', brain_html)
        self.assertIn('<a href="https://example.com/a&quot;onclick=&quot;x" target="_blank" rel="noopener noreferrer">quoted</a>', brain_html)
        self.assertNotIn('onclick="x"', brain_html)
        # Operator messages stay plain text without Markdown tags.
        self.assertNotIn("<h2>", op_html)
        self.assertNotIn("<strong>", op_html)
        self.assertIn("## **not bold** `code`", op_html)

    def test_markdown_renders_representative_formatting_with_table_and_nested_list(self) -> None:
        md = "\n".join([
            "## 交付摘要",
            "",
            "更新了 **核心渲染**、*样式* 和 `submit_task_dag`（保留 snake_case）。",
            "详见 [设计稿](https://example.com/docs?a=1&b=2)。",
            "",
            "> 引用说明",
            "",
            "---",
            "",
            "- 一级项",
            "  - 嵌套子项 `inline`",
            "- 第二项",
            "",
            "| 文件 | 状态 |",
            "| --- | --- |",
            "| `chat.js` | **通过** |",
            "",
            "```js",
            "const tag = \"<b>raw</b>\";",
            "```",
        ])
        card = {"kind": "milestone_report", "seq": 3, "run_id": "r1", "title": "**纯文本标题**", "text": md}
        html = run_chat("chatCardHtml(__data.card, { feed: { cards: [], state: {} } })", card=card)
        # Title stays plain text while body renders full Markdown.
        self.assertIn("Brain 的批次报告：**纯文本标题**", html)
        self.assertIn("<h2>交付摘要</h2>", html)
        self.assertIn("<strong>核心渲染</strong>", html)
        self.assertIn("<em>样式</em>", html)
        self.assertIn("<code>submit_task_dag</code>", html)
        self.assertIn("snake_case", html)
        self.assertNotIn("<em>case</em>", html)
        self.assertIn('<a href="https://example.com/docs?a=1&amp;b=2" target="_blank" rel="noopener noreferrer">设计稿</a>', html)
        self.assertIn("<blockquote><p>引用说明</p></blockquote>", html)
        self.assertIn("<hr>", html)
        self.assertIn("<ul><li>一级项<ul><li>嵌套子项 <code>inline</code></li></ul></li><li>第二项</li></ul>", html)
        self.assertIn('<div class="md-table-wrap"><table><thead><tr><th>文件</th><th>状态</th></tr></thead><tbody><tr><td><code>chat.js</code></td><td><strong>通过</strong></td></tr></tbody></table></div>', html)
        # One dash per column is a table too, and a list line is still a list.
        short = run_chat("renderMarkdown(__data.src)", src="| a | b |\n|:-:|-|\n| 1 | 2 |\n\n- item")
        self.assertIn("<table>", short)
        self.assertIn("<ul><li>item</li></ul>", short)
        self.assertIn('<pre><code>const tag = &quot;&lt;b&gt;raw&lt;/b&gt;&quot;;</code></pre>', html)

    def test_markdown_malformed_input_does_not_throw_or_drop_text(self) -> None:
        malformed = "\n".join([
            "未闭合 **粗体 和 *斜体 和 `代码",
            "",
            "| A | B |",
            "| --- | --- |",
            "| 缺一列 |",
            "| 一 | 二 | 多一列 |",
            "",
            "```python",
            "print('unclosed fence')",
        ])
        html = run_chat("renderMarkdown(__data.src)", src=malformed)
        for expected in ("未闭合 **粗体 和 *斜体 和 `代码", "缺一列", "多一列", "print(&#39;unclosed fence&#39;)"):
            self.assertIn(expected, html)
        self.assertIn("<pre><code>print(&#39;unclosed fence&#39;)</code></pre>", html)
        self.assertIn("<table>", html)

    def test_task_drawer_renders_report_summary_as_markdown_and_keeps_title_plain(self) -> None:
        summary_md = "### 完成项\n\n- 支持 **Markdown**\n- <script>x</script>"
        script = f"""
const fs = require("fs"), vm = require("vm");
const box = {{ dataset: {{}}, classList: {{ add() {{}}, remove() {{}} }}, querySelector: () => null, querySelectorAll: () => [] }};
const task = {{ id: "t1", title: "**Plain Title**", status: "IN_REVIEW", _live: true }};
const run = {{ id: "r1", tasks: [task] }};
const summaryMd = {json.dumps(summary_md, ensure_ascii=False)};
const ctx = vm.createContext({{ box, run, task, summaryMd, findRunAndTask: () => ({{ run, task }}),
  document: {{ getElementById: (id) => id === "btn-lang-toggle" ? null : box }},
}});
for (const name of ["i18n.js", "core.js", "markdown.js", "task-status.js", "task-drawer.js"]) {{
  vm.runInContext(fs.readFileSync({json.dumps(str(JS))} + "/" + name, "utf8"), ctx, {{ filename: name }});
}}
const html = vm.runInContext(`(() => {{
  Object.assign(taskDrawerState, {{ open: true, runId: run.id, taskId: task.id }});
  appState.live.selectedTaskDetail = {{
    taskId: task.id,
    data: {{
      task: {{ status: "IN_REVIEW" }},
      attempts: [{{ attempt_no: 1, report: {{ summary: summaryMd }} }}],
      events: [],
    }},
  }};
  renderTaskDrawer({{ force: true }});
  return box.innerHTML;
}})()`, ctx);
process.stdout.write(JSON.stringify(html));
"""
        proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", timeout=20, check=False)
        if proc.returncode != 0:
            raise AssertionError(f"node failed:\n{proc.stderr}")
        html = json.loads(proc.stdout)
        self.assertIn('<h2 id="task-drawer-title" class="task-drawer-title">**Plain Title**</h2>', html)
        self.assertIn("<h3>完成项</h3>", html)
        self.assertIn("<li>支持 <strong>Markdown</strong></li>", html)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", html)
        self.assertNotIn("<script>", html)


def _run_feed(cards: list[dict], *, status: str | None = "ACTIVE", task_counts: dict | None = None) -> dict:
    """A one-run conversation feed: `cards` get the run ID and a sequence number; `status` None means the run ended."""
    cards = [{"kind": "run_started", "title": "登录功能", "started_by": "operator"}, *cards]
    live = {"run_id": "r1", "title": "登录功能", "status": status, "task_counts": task_counts or {}} if status else None
    return {
        "conversation": {"conversation_id": "c1", "project_id": "p1", "run_ids": ["r1"],
                         "active_run_id": "r1" if status else None},
        "cards": [{**card, "run_id": "r1", "seq": seq} for seq, card in enumerate(cards, start=1)],
        "state": {"run": live, "awaiting_approval": [], "in_review": [], "needs_decision": [], "running": [],
                  "github_pr": False, "pull_requests": {}},
    }


def _run_card(feed: dict, mapped: list[dict] | None = None) -> str:
    return run_chat(
        """chatRunCardHtml(buildChatFeedEntries(__data.feed).find((e) => e.kind === "run_card"),
                           { feed: __data.feed, mappedRuns: __data.mapped })""",
        feed=feed, mapped=mapped or [],
    )


def _task(task_id: str, title: str) -> dict:
    return {"task_id": task_id, "title": title, "target_agent": "w1"}


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class ChatRunCardStateTests(unittest.TestCase):
    """F63: the run card says what is wrong now and why, and nothing that has since been resolved."""

    def test_a_failed_task_is_a_line_with_the_checks_that_did_not_pass_and_opens_its_drawer(self) -> None:
        tasks = [_task(f"t{n}", f"任务 {n} <b>") for n in range(1, 6)]
        feed = _run_feed(
            [{"kind": "tasks_dispatched", "tasks": tasks}]
            + [{"kind": "task_failed", "task": task, "summary": "Task 't' attempt #2 failed -> FAILED_EXHAUSTED",
                "report_status": "FAILED_VERIFICATION", "failed_checks": ["unit-tests"]} for task in tasks],
            task_counts={"FAILED_EXHAUSTED": 5},
        )
        html = _run_card(feed)
        self.assertIn("tone-danger", html)
        self.assertIn('class="chat-task-line chat-run-problem" data-chat-task="t1" data-chat-run="r1"', html)
        self.assertIn("任务 1 &lt;b&gt;", html)
        self.assertNotIn("<b>", html)
        self.assertIn("验收没通过：unit-tests", html)
        self.assertNotIn("FAILED_EXHAUSTED", html.replace('title="', ""), "the Broker's log line is not a reason")
        # The first three, then how many more.
        self.assertEqual(html.count("chat-run-problem\""), 3)
        self.assertIn("还有 2 个任务失败或被打回", html)
        # The snapshot knows the task's last report: its failed check wins over the card's.
        mapped = [{"id": "r1", "raw_status": "ACTIVE", "tasks": [
            {"id": "t1", "title": "任务 1", "raw_status": "FAILED_EXHAUSTED", "report_status": "FAILED_VERIFICATION",
             "verification": [{"name": "lint", "passed": True}, {"name": "e2e", "passed": False, "exit_code": 2}]},
        ]}]
        self.assertIn("验收没通过：e2e", _run_card(feed, mapped))

    def test_a_sent_back_task_shows_the_first_line_of_the_feedback_until_it_is_resubmitted(self) -> None:
        task = _task("t1", "订单分页")
        feedback = "分页参数没有校验上限" + "长" * 200 + "\n第二行不上卡片"
        sent_back = [
            {"kind": "tasks_dispatched", "tasks": [task]}, {"kind": "review_ready", "task": task},
            {"kind": "sent_back", "task": task, "feedback": feedback, "by": "operator"},
        ]
        html = _run_card(_run_feed(sent_back, task_counts={"QUEUED": 1}))
        self.assertIn('data-chat-task="t1"', html)
        self.assertIn("已打回", html)
        self.assertIn("分页参数没有校验上限", html)
        self.assertIn("…", html)
        self.assertNotIn("长" * 150, html)
        self.assertNotIn("第二行不上卡片", html)
        self.assertNotIn("tone-danger", html)
        again = _run_card(_run_feed([*sent_back, {"kind": "review_ready", "task": task}], task_counts={"IN_REVIEW": 1}))
        self.assertNotIn("已打回", again)

    def test_a_failed_closing_check_names_the_failed_command(self) -> None:
        task = _task("t1", "搜索")
        cards = [
            {"kind": "tasks_dispatched", "tasks": [task]}, {"kind": "accepted", "tasks": [task]},
            {"kind": "closing_check"},
            {"kind": "closing_check_failed", "failed_checks": [{"name": "full-suite", "exit_code": 1, "detail": ""}]},
        ]
        html = _run_card(_run_feed(cards, task_counts={"ACCEPTED": 1}))
        self.assertIn("tone-danger", html)
        self.assertIn('<div class="chat-run-problem-check">收尾检查失败：full-suite</div>', html)
        # Without live state the cards say the same: the check is over, the run is back at work.
        feed = _run_feed(cards, task_counts={"ACCEPTED": 1})
        feed["state"]["run"] = None
        self.assertEqual(run_chat("chatRunSummary('r1', __data.feed.conversation, __data.feed, []).status", feed=feed), "ACTIVE")

    def test_a_failure_without_a_recorded_reason_shows_its_status_only(self) -> None:
        task = _task("t1", "头像上传")

        def card(report_status: str | None) -> str:
            # As the Broker sends it for an attempt that never reported: a log line, a status, no checks.
            return _run_card(_run_feed(
                [{"kind": "tasks_dispatched", "tasks": [task]},
                 {"kind": "task_failed", "task": task, "report_status": report_status, "failed_checks": [],
                  "summary": f"Task 't1' attempt #1 failed ({report_status}) -> FAILED_EXHAUSTED"},
                 {"kind": "closing_check_failed"}],
                task_counts={"FAILED_EXHAUSTED": 1},
            ))

        html = card("SOME_NEW_STATUS")
        self.assertIn('<span class="pill pill-tone-danger">失败</span>', html)
        self.assertIn("头像上传", html)
        self.assertNotIn("chat-run-problem-reason", html)
        self.assertNotIn("SOME_NEW_STATUS", html)
        self.assertIn('<div class="chat-run-problem-check">收尾检查失败</div>', html)
        # A status the Broker does use is said in words, never as the raw value.
        expired = card("LEASE_EXPIRED")
        self.assertIn('<span class="chat-run-problem-reason">执行中断：节点没有按时回报</span>', expired)
        self.assertNotIn("LEASE_EXPIRED", expired)

    def test_a_closing_check_that_failed_and_then_passed_leaves_the_card_completed(self) -> None:
        first, fix = _task("t1", "搜索"), _task("t2", "修全量测试")
        html = _run_card(_run_feed([
            {"kind": "tasks_dispatched", "tasks": [first]}, {"kind": "accepted", "tasks": [first]},
            {"kind": "closing_check"},
            {"kind": "closing_check_failed", "failed_checks": [{"name": "full-suite", "exit_code": 1}]},
            {"kind": "tasks_dispatched", "tasks": [fix]}, {"kind": "accepted", "tasks": [fix]},
            {"kind": "closing_check"},
            {"kind": "run_completed", "counts": {"accepted": 2, "failed": 0, "cancelled": 0}},
        ], status=None))
        self.assertIn("tone-ok", html)
        self.assertNotIn("tone-danger", html)
        self.assertNotIn("chat-run-problem", html)

    def test_a_failed_task_that_was_retried_and_accepted_is_not_listed(self) -> None:
        task = _task("t1", "头像上传")
        html = _run_card(_run_feed([
            {"kind": "tasks_dispatched", "tasks": [task]},
            {"kind": "task_failed", "task": task, "failed_checks": ["unit-tests"]},
            {"kind": "tasks_dispatched", "tasks": [task]}, {"kind": "review_ready", "task": task},
            {"kind": "accepted", "tasks": [task]},
            {"kind": "run_completed", "counts": {"accepted": 1, "failed": 0, "cancelled": 0}},
        ], status=None))
        self.assertIn("tone-ok", html)
        self.assertNotIn("chat-run-problem", html)

    def test_a_resumed_run_is_not_shown_as_paused(self) -> None:
        task = _task("t1", "支付回调")
        cards = [
            {"kind": "tasks_dispatched", "tasks": [task]},
            {"kind": "paused", "summary": "Circuit breaker OPEN for 'p1': worker offline"},
        ]
        paused = _run_card(_run_feed(cards, status="PAUSED_ENVIRONMENT", task_counts={"QUEUED": 1}))
        self.assertIn("tone-warn", paused)
        self.assertIn("data-chat-resume", paused)
        resumed = _run_card(_run_feed([*cards, {"kind": "resumed"}], task_counts={"QUEUED": 1}))
        self.assertIn("tone-start", resumed)
        self.assertNotIn("data-chat-resume", resumed)
        self.assertNotIn("worker offline", resumed)

    def test_plan_growth_reason_shown_in_chat_run_operator_block_zh_and_en(self) -> None:
        base = _run_feed([{"kind": "plan_proposed", "tasks": [_task("a1", "追加1"), _task("a2", "追加2")]}],
                         task_counts={"AWAITING_APPROVAL": 2})
        base["state"]["awaiting_approval"] = [_task("a1", "追加1"), _task("a2", "追加2")]
        growth_feed = {
            **base,
            "state": {**base["state"], "plan_growth": {"planned": 6, "added": 3, "waiting": 2}},
        }
        res = run_chat(
            """(() => {
              const entry = (f) => buildChatFeedEntries(f).find((e) => e.kind === "run_card");
              setLang("zh");
              const zhGrowth = chatRunCardHtml(entry(__data.growth), { feed: __data.growth, mappedRuns: [] });
              const zhSuggest = chatRunCardHtml(entry(__data.suggest), { feed: __data.suggest, mappedRuns: [] });
              setLang("en");
              const enGrowth = chatRunCardHtml(entry(__data.growth), { feed: __data.growth, mappedRuns: [] });
              const enSuggest = chatRunCardHtml(entry(__data.suggest), { feed: __data.suggest, mappedRuns: [] });
              return { zhGrowth, zhSuggest, enGrowth, enSuggest };
            })()""",
            growth=growth_feed, suggest=base,
        )
        self.assertIn("2 个任务待批准 · 原计划 6 个任务，已追加 3 个，这次再加 2 个", res["zhGrowth"])
        self.assertIn('data-chat-approve="r1"', res["zhGrowth"])
        self.assertIn('data-chat-reject-plan="r1"', res["zhGrowth"])
        self.assertNotIn("原计划", res["zhSuggest"])
        self.assertIn("2 个任务待批准", res["zhSuggest"])
        self.assertIn("2 tasks to approve · Original plan: 6 task(s), 3 added, 2 more now", res["enGrowth"])
        self.assertIn('data-chat-approve="r1"', res["enGrowth"])
        self.assertNotIn("Original plan", res["enSuggest"])
        self.assertIn("2 tasks to approve", res["enSuggest"])


if __name__ == "__main__":
    unittest.main()
