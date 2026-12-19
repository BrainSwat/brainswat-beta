"""F39a (English agent-facing text) and F40 (preset prompts for new Agent cards, legacy placeholder upgrade)."""

from __future__ import annotations

import copy
import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from helpers import sample_studio_state

import ma_studio
from ma_studio import agent_prompts
from ma_core.instruction_files import render_topology_block
from ma_studio.agent_prompts import ROLES, default_agent_prompt, default_agent_prompts, upgrade_legacy_prompts
from ma_studio.compiler import compile_agent_prompt, compile_canvas_prompts
from ma_studio.live_helpers import _attach_compiled_meta
from ma_studio.models import LEGACY_DEFAULT_PROMPTS, StudioStore, build_empty_state, is_legacy_default_prompt

CJK = re.compile(r"[　-〿一-鿿＀-￯]")
JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
TEMPLATES = Path(ma_studio.__file__).resolve().parents[1] / "ma_worker" / "templates"
LEGACY_ONE_LINER = "你是挂载在节点 laptop-1 上的 Agent codex-a。\n- 仅在分配的隔离 Worktree 内读写代码并遵守任务边界。"


def _english_user_text(value: Any) -> Any:
    """The sample state with every user-written string made ASCII, so only compiler text can be Chinese."""
    if isinstance(value, dict):
        return {k: _english_user_text(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_english_user_text(v) for v in value]
    if isinstance(value, str) and CJK.search(value):
        return "user text"
    return value


class TopologyBlockTests(unittest.TestCase):
    def test_compiler_text_is_english_at_every_depth_and_role(self) -> None:
        state = _english_user_text(sample_studio_state())
        for agent in state["inventory"]["agents"]:
            agent["role"] = "brain" if agent["id"] == "remote-claude" else agent.get("role", "auto")
        checked = 0
        for depth in ("1", "2", "full"):
            for agent in state["inventory"]["agents"]:
                agent["visibility_depth"] = depth
            for canvas in state["canvases"]:
                for compiled in compile_canvas_prompts(state, canvas["id"], brain_repo_hint={"multi-agent": "/r.git"}):
                    self.assertIsNone(CJK.search(compiled.markdown), (compiled.agent_id, depth, compiled.markdown))
                    checked += 1
        self.assertGreater(checked, 6)

    def test_same_topology_gives_byte_identical_block(self) -> None:
        state = sample_studio_state()
        first = [render_topology_block(p.markdown) for p in compile_canvas_prompts(state, "canvas-main")]
        again = [render_topology_block(p.markdown) for p in compile_canvas_prompts(copy.deepcopy(state), "canvas-main")]
        self.assertEqual([b.encode("utf-8") for b in first], [b.encode("utf-8") for b in again])
        # Card order and unrelated bookkeeping do not change the block either.
        shuffled = copy.deepcopy(state)
        shuffled["canvases"][0]["cards"].reverse()
        shuffled["inventory"]["agents"].reverse()
        for agent in shuffled["inventory"]["agents"]:
            agent["sync_state"] = {"last_sent": "2026-12-08T00:00:00Z"}
        self.assertEqual(first, [render_topology_block(p.markdown) for p in sorted(
            compile_canvas_prompts(shuffled, "canvas-main"),
            key=lambda p: [c["entity_id"] for c in state["canvases"][0]["cards"]].index(p.agent_id),
        )])

    def test_shipped_brain_prompt_follows_default_but_one_edit_is_preserved(self) -> None:
        state = sample_studio_state()
        brain = next(a for a in state["inventory"]["agents"] if a["id"] == "remote-claude")
        brain["role"] = "brain"
        current = (TEMPLATES / "BRAIN.md").read_text(encoding="utf-8").strip()
        old = "Brain: coordinate the release.\n- Review every change before dispatch."
        shipped = agent_prompts._SHIPPED_DIGESTS
        agent_prompts._preset_digests.cache_clear()
        self.addCleanup(agent_prompts._preset_digests.cache_clear)
        with patch.dict(shipped, brain=shipped["brain"] | {agent_prompts._digest(old)}):
            brain["base_prompt"] = "  " + old.replace("\n", "\r\n") + "\r\n"
            self.assertIn(current, compile_agent_prompt(state, brain["id"], "canvas-main").markdown)
            edited = old.replace("Review every change before dispatch.", "Ask the operator before dispatch.")
            brain["base_prompt"] = edited
            self.assertIn(edited, compile_agent_prompt(state, brain["id"], "canvas-main").markdown)

    def test_user_text_is_kept_verbatim(self) -> None:
        state = sample_studio_state()
        codex = next(a for a in state["inventory"]["agents"] if a["id"] == "local-codex")
        codex["base_prompt"] = "负责后端接口。\n- 先写测试。"
        card = next(c for c in state["canvases"][0]["cards"] if c["entity_id"] == "local-codex")
        card["canvas_prompt_override"] = "本画布只改 docs。"
        markdown = compile_agent_prompt(state, "local-codex", "canvas-main").markdown
        self.assertIn("负责后端接口。\n- 先写测试。\n\n[Canvas-specific instructions]\n本画布只改 docs。", markdown)


class PresetPromptTests(unittest.TestCase):
    def test_presets_are_english_and_per_role_and_product(self) -> None:
        presets = default_agent_prompts()
        self.assertEqual(set(presets), set(ROLES))
        for by_provider in presets.values():
            for text in by_provider.values():
                self.assertTrue(text.strip())
                self.assertIsNone(CJK.search(text))
                self.assertFalse(is_legacy_default_prompt(text))
        self.assertEqual(presets["brain"]["*"], (TEMPLATES / "BRAIN.md").read_text(encoding="utf-8").strip())
        self.assertTrue(default_agent_prompt("executor", "codex").startswith("Executor:"))
        self.assertIn("Codex", default_agent_prompt("executor", "codex"))
        self.assertIn("AGY", default_agent_prompt("executor", "agy"))
        self.assertNotEqual(default_agent_prompt("executor", "codex"), default_agent_prompt("executor", "custom_cli"))
        self.assertTrue(default_agent_prompt("reviewer").startswith("Reviewer:"))

    def test_current_presets_are_in_shipped_digests(self) -> None:
        for role, providers in default_agent_prompts().items():
            for provider, text in providers.items():
                with self.subTest(role=role, provider=provider):
                    digest = agent_prompts._digest(text)
                    self.assertIn(
                        digest, agent_prompts._SHIPPED_DIGESTS[role],
                        f'Append "{digest}" to _SHIPPED_DIGESTS["{role}"] in src/ma_studio/agent_prompts.py.',
                    )

    def test_templates_are_english(self) -> None:
        for path in TEMPLATES.glob("*.md"):
            self.assertIsNone(CJK.search(path.read_text(encoding="utf-8")), path.name)

    def test_executor_templates_ask_for_one_revert_failing_test(self) -> None:
        # B117: the old wording ("including error and edge cases") grew the suite fourfold in a week.
        for name in ("CLAUDE.md", "AGENTS.md", "AGY-WORKER-SKILL.md"):
            text = (TEMPLATES / name).read_text(encoding="utf-8")
            self.assertIn("one test that would fail if your change were reverted", text, name)
            self.assertNotIn("including error and edge cases", text, name)

    def test_state_carries_presets_for_the_client(self) -> None:
        state = _attach_compiled_meta(build_empty_state())
        self.assertEqual(state["_computed"]["default_agent_prompts"], default_agent_prompts())

    def test_new_cards_use_the_presets(self) -> None:
        live = (JS_DIR / "live.js").read_text(encoding="utf-8")
        cards = (JS_DIR / "inspector-cards.js").read_text(encoding="utf-8")
        core = (JS_DIR / "core.js").read_text(encoding="utf-8")
        self.assertNotIn("仅在分配的隔离 Worktree 内读写代码并遵守任务边界", live)
        self.assertIn('base_prompt: "",', live)
        self.assertNotIn("agent.base_prompt = defaultAgentPrompt", live)
        self.assertIn('base_prompt: "",', cards.split('kind: "agent",')[-1].split("};")[0])
        self.assertIn("_computed?.default_agent_prompts", core)


class LegacyPromptTests(unittest.TestCase):
    def test_recognises_old_placeholders_only(self) -> None:
        self.assertTrue(is_legacy_default_prompt(LEGACY_ONE_LINER))
        for text in LEGACY_DEFAULT_PROMPTS:
            self.assertTrue(is_legacy_default_prompt(text))
        for text in ("", None, f"{LEGACY_ONE_LINER}\n- 只做前端。", " " + next(iter(LEGACY_DEFAULT_PROMPTS)), "Custom."):
            self.assertFalse(is_legacy_default_prompt(text))

    def test_store_upgrades_legacy_prompts_on_load_and_persists(self) -> None:
        state = build_empty_state()
        canvas = state["canvases"][0]
        state["inventory"]["agents"] = [
            {"id": "codex-a", "kind": "agent", "name": "Codex", "provider": {"type": "codex"},
             "connector": {"type": "local"}, "base_prompt": LEGACY_ONE_LINER},
            {"id": "cc", "kind": "agent", "name": "Claude", "provider": {"type": "claude_code"},
             "connector": {"type": "local"}, "role": "brain", "base_prompt": LEGACY_ONE_LINER.replace("codex-a", "cc")},
            {"id": "kept", "kind": "agent", "name": "Kept", "provider": {"type": "agy"},
             "connector": {"type": "local"}, "base_prompt": f"{LEGACY_ONE_LINER}\n- 只做前端。"},
            # Generic executor preset from 25f2649, now on a provider with its own default.
            {"id": "moved", "kind": "agent", "name": "Moved", "provider": {"type": "codex"},
             "connector": {"type": "local"}, "base_prompt": (
                 "Executor: implements the tasks dispatched to it and hands back verified changes.\n"
                 "- Works only inside the isolated worktree of each task and within its scope; never touches protected branches.\n"
                 "- Proves each change: runs the relevant tests before finishing; the Worker's verification decides acceptance.\n"
                 "- Reports blockers and decisions it cannot make instead of guessing."
             )},
        ]
        state["inventory"]["projects"] = [
            {"id": "dir-a", "kind": "project", "name": "A", "base_prompt": "请在此说明项目架构、核心命令与禁止修改区域。"},
        ]
        canvas["cards"] = [{"entity_id": a["id"], "kind": "agent"} for a in state["inventory"]["agents"]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "studio_state.json"
            path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            loaded = StudioStore(state_file=path).get_state()
            agents = {a["id"]: a for a in loaded["inventory"]["agents"]}
            self.assertEqual(agents["codex-a"]["base_prompt"], "")
            self.assertIn(default_agent_prompt("executor", "codex"), compile_agent_prompt(loaded, "codex-a").markdown)
            self.assertEqual(agents["moved"]["base_prompt"], "")
            self.assertIn(default_agent_prompt("executor", "codex"), compile_agent_prompt(loaded, "moved").markdown)
            self.assertEqual(agents["cc"]["base_prompt"], "")
            self.assertIn(default_agent_prompt("brain", "claude_code"), compile_agent_prompt(loaded, "cc").markdown)
            self.assertEqual(agents["kept"]["base_prompt"], f"{LEGACY_ONE_LINER}\n- 只做前端。")
            self.assertEqual(loaded["inventory"]["projects"][0]["base_prompt"], "")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), loaded)
            self.assertFalse(upgrade_legacy_prompts(copy.deepcopy(loaded)))
            saved = StudioStore(path).replace_state(loaded)
            self.assertEqual(StudioStore(path).get_state(), saved)
            self.assertEqual(saved["inventory"]["agents"][2]["base_prompt"], agents["kept"]["base_prompt"])


if __name__ == "__main__":
    unittest.main()
