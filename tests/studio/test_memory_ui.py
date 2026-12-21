"""F76: the memory block in the project's Settings and a Brain's suggestion in the inbox, from the pure renderers in
static/js, run in Node."""

from __future__ import annotations

import re
import unittest

from tests.studio.test_theme_tokens import NODE_BIN
from tests.studio.test_timer_rules_ui import CJK, JS, STATIC, run_js

NOTE = {"created_at": "2026-12-21T02:00:00Z", "updated_at": "2026-12-21T02:00:00Z", "suggestion": None, "source": None}
DATA = {
    "project_id": "shop", "limits": {"service": 2, "project": 12}, "max_chars": 200,
    "service": [
        {**NOTE, "note_id": "n-1", "scope": "service", "text": "别干等着", "author": "operator"},
        {**NOTE, "note_id": "n-2", "scope": "service", "text": "<img src=x onerror=alert(1)>", "author": "planner",
         "author_name": "Planner", "source": {"conversation_id": "c-9", "project_id": "other", "title": "Elsewhere"}},
    ],
    "project": [
        {**NOTE, "note_id": "n-3", "scope": "project", "text": "先采 profile", "author": "planner", "author_name": "Planner",
         "suggestion": "pending", "source": {"conversation_id": "c-1", "project_id": "shop", "title": "调优"}},
    ],
}


def block(state: str = "{projectId: 'shop', data: __data.memory}", lang: str = "zh") -> str:
    return run_js(f"memoryBlockHtml({state})", lang=lang, scripts=("memory.js",), memory=DATA)


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class MemoryUiTests(unittest.TestCase):
    def test_the_block_shows_both_layers_with_who_wrote_each_note_and_where_it_came_from(self) -> None:
        zh = block()
        for text in ("偏好（所有项目）", "2/2", "项目笔记（本项目）", "1/12", "别干等着", "Brain（Planner）", "出自对话「调优」",
                     "Brain 建议把这条设为所有项目的偏好", "只留在本项目", "移到本项目"):
            self.assertIn(text, zh)
        self.assertEqual(zh.count('data-act="promote"'), 1)  # only a project note moves up
        self.assertEqual(zh.count('data-act="keep"'), 1)  # only the suggested one
        self.assertEqual(zh.count('data-act="source"'), 1, "another project's conversation is named, not linked")
        self.assertIn("出自对话「Elsewhere」", zh)
        service, project = zh.split('data-scope="project"', 1)[0], zh.split('class="memory-layer" data-scope="project"', 1)[1]
        self.assertRegex(service, r'data-act="add" disabled title="已有 2 条')  # a full layer takes no more
        self.assertRegex(project, r'data-act="add"\s+>')
        en = block(lang="en")
        for text in ("Preferences (all projects)", "Project notes (this project)", "Brain (Planner)", "Make a preference"):
            self.assertIn(text, en)
        self.assertIsNone(CJK.search(re.sub(r"<[^>]+>", "", en).replace("别干等着", "").replace("先采 profile", "").replace("调优", "")))

    def test_a_note_is_text_never_markup(self) -> None:
        html = block()
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html)
        self.assertNotIn("<img", html)

    def test_editing_shows_one_form_and_holds_every_other_button(self) -> None:
        editing = block("{projectId: 'shop', data: __data.memory, editing: {scope: 'project', noteId: 'n-3'}}")
        self.assertEqual(editing.count("<form"), 1)
        self.assertIn('maxlength="200"', editing)
        self.assertIn(">先采 profile</textarea>", editing)
        self.assertNotRegex(editing, r'data-act="(edit|delete|promote|demote|add)"(?! disabled)')
        adding = block("{projectId: 'shop', data: __data.memory, editing: {scope: 'project', noteId: null}}")
        self.assertEqual(adding.count("<form"), 1)
        self.assertIn("正在读取", block("{projectId: 'shop', data: null}"))
        self.assertIn("读取失败：boom", block("{projectId: 'shop', data: null, error: 'boom'}"))

    def test_the_suggestion_reads_plainly_in_the_inbox(self) -> None:
        item = run_js(
            "formatInboxItem({kind: 'memory_suggestion', note_id: 'n-3', text: 'Report once per batch.', brain_id: 'planner',"
            " actions: [{id: 'promote_note', method: 'POST', path: '/api/live/memory/n-3/promote'},"
            " {id: 'keep_note', method: 'POST', path: '/api/live/memory/n-3/keep'}]})", lang="en",
        )
        self.assertEqual((item["title"], item["desc"]),
                         ("The Brain suggests a project note as a preference for all projects", "Report once per batch."))
        self.assertEqual([a["label"] for a in item["actions"]], ["Make a preference", "Keep in this project"])

    def test_keys_scripts_and_the_settings_slot(self) -> None:
        source = (JS / "i18n.js").read_text(encoding="utf-8")
        pairs_block = source.split("const I18N_MEMORY_PAIRS = {", 1)[1].split("\n};", 1)[0]
        pairs = dict((key, (zh, en)) for key, zh, en in re.findall(r'"([\w.]+)":\s*\["([^"]*)",\s*"([^"]*)"\]', pairs_block))
        used = set(re.findall(r't\("((?:memory|inbox\.memorySuggestion|inbox\.action\.(?:promote|keep)_note)[\w.]*)"', "".join(
            (JS / name).read_text(encoding="utf-8") for name in ("memory.js", "inbox.js"))))
        used |= {f"memory.{kind}.{scope}" for kind in ("layer", "desc", "empty", "placeholder") for scope in ("service", "project")}
        used |= {"memory.promote", "memory.demote", "inspCard.row.memory"}
        self.assertEqual(used - set(pairs), set(), "every key the scripts use has both languages")
        for key, (zh, en) in pairs.items():
            self.assertTrue(zh and en, key)
            self.assertEqual(set(re.findall(r"{(\w+)}", zh)), set(re.findall(r"{(\w+)}", en)), key)
        index = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertLess(index.index("/js/timer-rules.js"), index.index("/js/memory.js"))
        self.assertLess(index.index("/js/memory.js"), index.index("/js/bootstrap.js"))
        self.assertIn('id="memory-settings"', (JS / "inspector-cards.js").read_text(encoding="utf-8"))
