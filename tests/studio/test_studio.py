"""Automated unit & HTTP integration tests for BrainSwat Studio."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from helpers import sample_project_cfg
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app

from ma_studio.agent_prompts import default_agent_prompt
from ma_studio.compiler import compile_agent_prompt, compile_canvas_prompts
from ma_studio.models import StudioStore, build_empty_state
from ma_studio.policy_compiler import compile_project_policies, compile_topology_policy
from ma_studio.sync_engine import compile_brain_instructions, is_brain_agent, preview_canvas_sync

SAMPLE_STATE = Path(__file__).resolve().parents[1] / "fixtures" / "studio_sample_state.json"


def build_sample_state() -> dict:
    """The hand-built test topology shared with tests/helpers.py (sample_studio_state)."""
    return json.loads(SAMPLE_STATE.read_text(encoding="utf-8"))


def build_legacy_export() -> dict:
    state = build_sample_state()
    state["schema_version"] = "1.2"
    inventory = state["inventory"]
    inventory["directories"] = inventory.pop("projects")
    for project in inventory["directories"]:
        project["kind"] = "directory"
    for canvas in state["canvases"]:
        canvas["nodes"] = canvas.pop("cards")
        for card in canvas["nodes"]:
            card["node_id"] = card.pop("entity_id")
            if card["kind"] == "project":
                card["kind"] = "directory"
    return state


def with_executor_roles(state: dict) -> dict:
    """local-codex and local-agy are peers in the fixture, which the auto rule counts as Brains; pin them."""
    for agent in state["inventory"]["agents"]:
        if agent["id"] in ("local-codex", "local-agy"):
            agent["role"] = "worker"
    return state


def build_brain_state() -> dict:
    state = with_executor_roles(build_sample_state())
    claude = next(agent for agent in state["inventory"]["agents"] if agent["id"] == "remote-claude")
    claude.update(role="brain", brain_dir="/srv/brain")
    state["canvases"][0]["edges"].append({
        "source": "remote-claude", "target": "dir-multi-agent", "permission": "worktree-rw", "direction": "directed",
    })
    return state


class StudioStoreTests(unittest.TestCase):
    def test_legacy_revision_is_persisted_and_every_writer_increments_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "studio_state.json"
            path.write_text(json.dumps(build_sample_state()), encoding="utf-8")
            store = StudioStore(path)

            def assert_revision(revision: int) -> None:
                self.assertEqual(store.get_revision(), revision)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), store.get_state())
                self.assertEqual(StudioStore(path).get_state(), store.get_state())

            assert_revision(1)
            self.assertEqual(store.replace_state({**store.get_state(), "revision": 100})["revision"], 2)
            assert_revision(2)
            name = store.get_state()["canvases"][0]["name"]
            self.assertEqual(store.mutate(lambda state: state["canvases"][0].pop("name")), name)
            assert_revision(3)
            self.assertEqual(store.reset_empty()["revision"], 4)
            assert_revision(4)

    def test_failed_mutation_keeps_both_state_and_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "studio_state.json"
            store = StudioStore(path)
            initial = store.get_state()
            self.assertEqual(initial["revision"], 1)

            def fail(state: dict) -> None:
                state["canvases"].clear()
                raise ValueError("Mutation failed")

            with self.assertRaisesRegex(ValueError, "Mutation failed"):
                store.mutate(fail)
            self.assertEqual(store.get_state(), initial)
            self.assertEqual(StudioStore(path).get_state(), initial)

    def test_a_project_keeps_its_governing_canvas_until_that_canvas_loses_it(self) -> None:
        """F61: a file saved before `project_canvas` gets the defaults; a save never switches, it only repairs."""
        def canvas(canvas_id: str, placed: bool = True) -> dict:
            cards = [{"kind": "project", "entity_id": "dir-demo"}] if placed else []
            return {"id": canvas_id, "name": canvas_id, "description": "", "cards": cards, "edges": []}

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "studio_state.json"
            state = build_empty_state()
            del state["project_canvas"]
            state["inventory"]["projects"].append({
                "id": "dir-demo", "kind": "project", "name": "Demo", "project_id": "demo", "path": "",
            })
            path.write_text(json.dumps({**state, "canvases": [canvas("a"), canvas("b")]}), encoding="utf-8")
            store = StudioStore(path)
            self.assertEqual(store.get_state()["project_canvas"], {"demo": "a"}, "the first canvas is the original")
            self.assertEqual(StudioStore(path).get_state(), store.get_state(), "the upgrade is saved once")

            def save(*canvases: dict, **extra: dict) -> dict:
                return store.replace_state({**state, "canvases": list(canvases), **extra})["project_canvas"]

            self.assertEqual(save(canvas("a"), canvas("b"), canvas("c")), {"demo": "a"}, "a copy takes nothing over")
            self.assertEqual(save(canvas("b"), canvas("a"), project_canvas={"demo": "b"}), {"demo": "a"})
            self.assertEqual(save(canvas("a", placed=False), canvas("b")), {"demo": "b"}, "the only one left governs")
            self.assertEqual(save(canvas("a"), canvas("b", placed=False), canvas("c")), {"demo": None})
            self.assertEqual(save(canvas("a", placed=False), canvas("c")), {"demo": "c"})
            self.assertEqual(save(canvas("a", placed=False)), {})



class CompilerTests(unittest.TestCase):
    def test_task_language_is_scoped_to_each_direct_project(self) -> None:
        state = build_brain_state()
        reviewer = next(a for a in state["inventory"]["agents"] if a["id"] == "local-agy")
        reviewer["base_prompt"] = default_agent_prompt("reviewer")
        project, other = state["inventory"]["projects"]
        canvas = state["canvases"][0]
        canvas["cards"].append({"entity_id": other["id"], "kind": "project"})
        canvas["edges"].append({
            "source": "remote-claude", "target": other["id"], "permission": "read-only", "direction": "directed",
        })

        def prompts() -> dict[str, str]:
            return {aid: compile_agent_prompt(state, aid).markdown
                    for aid in ("remote-claude", "local-codex", "local-agy")}

        legacy = prompts()
        project["task_language"] = ""
        self.assertEqual(prompts(), legacy)
        sentence = (
            "  For this project, write task descriptions, review comments, reports, plan summaries, run and milestone "
            "reports, {} in {}, and leave commands, paths, code, identifiers, raw logs and quoted output unchanged."
        )
        # A Brain turn's last words reach the operator's chat as well (F55); an executor has no such words.
        replies = {"remote-claude": "replies to the operator and the last words of your turn"}
        for code, name in (("zh-CN", "Simplified Chinese"), ("en", "English")):
            project["task_language"] = code
            for aid, text in prompts().items():
                line = sentence.format(replies.get(aid, "and replies to the operator"), name) + "\n"
                self.assertIn(line, text)
                self.assertEqual(text.replace(line, "", 1), legacy[aid])

        english = prompts()
        other["task_language"] = "zh-CN"
        mixed = prompts()
        for aid in ("local-codex", "local-agy"):
            self.assertEqual(mixed[aid], english[aid])
        first, second = mixed["remote-claude"].split("(`dir-web-demo`) | Path:")
        self.assertIn(sentence.format(replies["remote-claude"], "English"), first)
        self.assertIn(sentence.format(replies["remote-claude"], "Simplified Chinese"), second)
        self.assertEqual(mixed["remote-claude"].count("For this project, write"), 2)
        # F56: each project's policy carries its own task language for the claims (none when unset).
        for entity in (project, other):
            entity.setdefault("project_id", entity["id"])
        policies = compile_project_policies(state)
        self.assertEqual(policies[project["project_id"]]["task_language"], "en")
        self.assertEqual(policies[other["project_id"]]["task_language"], "zh-CN")
        project["task_language"] = ""
        self.assertNotIn("task_language", compile_project_policies(state)[project["project_id"]])

    def test_b131_a_project_without_a_path_gets_no_empty_path_field(self) -> None:
        state = build_brain_state()
        self.assertIn(" | Path: `", compile_agent_prompt(state, "remote-claude").markdown)
        for project in state["inventory"]["projects"]:
            project["path"] = ""
        self.assertNotIn("Path: ``", compile_agent_prompt(state, "remote-claude").markdown)

    def test_brain_role_lists_connected_broker_projects_and_review_instructions(self) -> None:
        state = build_brain_state()
        unregistered = {"id": "dir-unregistered", "kind": "project", "name": "草稿项目", "path": "/draft"}
        state["inventory"]["projects"].append(unregistered)
        canvas = state["canvases"][0]
        canvas["cards"].append({"entity_id": "dir-unregistered", "kind": "project"})
        canvas["edges"].append({
            "source": "remote-claude", "target": "dir-unregistered", "permission": "read-only", "direction": "directed",
        })
        hints = {"multi-agent": "/custom/broker/repos/multi-agent.git", "web-dashboard": "/other/repo.git"}
        compiled = compile_agent_prompt(state, "remote-claude", brain_repo_hint=hints)
        role = compiled.markdown.split("#### Brain Duties\n", 1)[1].split("\n### ", 1)[0]
        for text in (
            "You own the batch", "section 2 that you hold `delegate` permission on", "send work back with feedback",
            "`main` / `master`", "This section overrides", "`ma-broker`", "`get_project_snapshot`",
            "`brain.message`", "`reply_to_operator`", "`in_reply_to`",
            "Broker project ID `multi-agent`", "草稿项目**: not registered with the Broker", hints["multi-agent"],
            "`git fetch <repo> <task-branch>`",
        ):
            self.assertIn(text, role)
        # Whether to wait is said per situation (a managed turn's prompt says not to), and how to write a spec is in
        # the default role text, which the Broker's submission checks back up: the duties repeat neither.
        for text in ("`await_events`", "`scope.paths`", "`verification.commands`"):
            self.assertNotIn(text, role)
        default_role = default_agent_prompt("brain")
        for text in (
            "`scope.paths`", "`dir/**`", "`src/pkg/**`", "`verification.commands`",
            "put separate commands in separate entries", "`python -m pytest tests/test_example.py`",
            "`git diff --check`", "`list_workers`", "`host_os`", "`shell: true`",
        ):
            self.assertIn(text, default_role)
        self.assertNotIn("interpreters given by absolute path", role)
        self.assertNotIn("dir-multi-agent", role)
        self.assertNotIn("web-dashboard", role)
        self.assertEqual(compiled, compile_agent_prompt(state, "remote-claude", brain_repo_hint=hints))
        self.assertEqual(compile_canvas_prompts(state, agent_ids=["remote-claude"], brain_repo_hint=hints), [compiled])

    def test_static_brain_template_has_portable_command_and_scope_examples(self) -> None:
        template = (Path(__file__).resolve().parents[2] / "src" / "ma_worker" / "templates" / "BRAIN.md").read_text(
            encoding="utf-8"
        )
        for text in (
            "`src/pkg/**`",
            "`tests/test_example.py`",
            "`python -m pytest tests/test_example.py`",
            "`git diff --check`",
            "separate commands in separate entries",
            "virtualenv",
            "`shell: true`",
            "`list_workers`",
            "`host_os`",
        ):
            self.assertIn(text, template)
        self.assertNotIn("interpreters given by absolute path", template)

    def test_a_saved_project_to_env_edge_is_left_out_of_the_compiled_block(self) -> None:
        state = build_sample_state()
        edge = next(e for e in state["canvases"][0]["edges"] if e["id"] == "edge-dir-win")
        self.assertEqual((edge["source"], edge["target"], edge["permission"]), ("dir-multi-agent", "env-local-win", "hosted-on"))
        with_edge = compile_agent_prompt(state, "local-codex", "canvas-main").markdown
        self.assertIn("(`dir-multi-agent`) | Path: ", with_edge)
        self.assertNotIn("Host env", with_edge)
        self.assertEqual(compile_topology_policy(state, "canvas-main")["warnings"], [])
        state["canvases"][0]["edges"].remove(edge)
        self.assertEqual(with_edge, compile_agent_prompt(state, "local-codex", "canvas-main").markdown)

    def test_brain_review_falls_back_to_report_without_a_repo_hint(self) -> None:
        compiled = compile_agent_prompt(build_brain_state(), "remote-claude")
        self.assertIn("read the change summary with `get_task_report`", compiled.markdown)
        self.assertNotIn("review repository", compiled.markdown)

    def test_repo_hint_does_not_change_executor_prompt(self) -> None:
        state = build_brain_state()
        executor = compile_agent_prompt(state, "local-codex")
        self.assertNotIn("Brain Duties", executor.markdown)
        self.assertEqual(executor, compile_agent_prompt(state, "local-codex", brain_repo_hint={"multi-agent": "/repo.git"}))

    def test_brain_dispatch_uses_only_delegate_edges_between_placed_agents(self) -> None:
        state = build_sample_state()
        canvas = next(c for c in state["canvases"] if c["id"] == "canvas-web-ops")
        agents = {agent["id"]: agent for agent in state["inventory"]["agents"]}
        agents["remote-claude"].update(role="brain", brain_id="planner")
        agents["local-agy"].update(role="brain", agent_id="worker-z")
        canvas["edges"].extend([
            {"source": "remote-claude", "target": "local-agy", "permission": "delegate", "direction": "directed"},
            {"source": "remote-claude", "target": "local-codex", "permission": "delegate", "direction": "directed"},
            {"source": "remote-claude", "target": "remote-claude", "permission": "delegate", "direction": "directed"},
            {"source": "local-agy", "target": "ops-ssh-agent", "permission": "peer", "direction": "directed"},
            {"source": "local-agy", "target": "remote-claude", "permission": "review-only", "direction": "directed"},
        ])
        self.assertEqual(compile_topology_policy(state, canvas["id"])["brain_dispatch"], {
            "local-agy": [],
            "planner": ["ops-ssh-agent", "worker-z"],
        })

    def test_an_auto_card_shown_as_a_brain_may_dispatch_and_is_told_its_duties(self) -> None:
        """B177: Studio showed the card as a Brain and the Broker refused its first dispatch."""
        state = build_sample_state()
        canvas = next(c for c in state["canvases"] if c["id"] == "canvas-web-ops")
        agents = {agent["id"]: agent for agent in state["inventory"]["agents"]}
        canvas["edges"].append(
            {"source": "local-agy", "target": "ops-ssh-agent", "permission": "delegate", "direction": "directed"},
        )
        agents["local-agy"].update(role="auto", brain_id="planner")
        agents["ops-ssh-agent"].update(role="auto")
        dispatch = compile_topology_policy(state, canvas["id"])["brain_dispatch"]
        self.assertEqual(dispatch["planner"], ["ops-ssh-agent"])
        self.assertNotIn("ops-ssh-agent", dispatch)
        self.assertIn("#### Brain Duties", compile_brain_instructions(state, "local-agy").markdown)
        agents["local-agy"]["role"] = "worker"
        self.assertNotIn("planner", compile_topology_policy(state, canvas["id"])["brain_dispatch"])

    def test_hierarchical_1hop_and_2hop_for_remote_claude(self) -> None:
        state = build_sample_state()
        compiled = compile_agent_prompt(state, "remote-claude", "canvas-main")

        # 1-Hop direct neighbors of remote-claude: env-remote-pc, local-codex, local-agy
        self.assertEqual(compiled.direct_neighbor_ids, ["env-remote-pc", "local-agy", "local-codex"])
        # 2-Hop indirect neighbors via local-codex / local-agy: dir-multi-agent, env-local-win
        self.assertEqual(compiled.indirect_neighbor_ids, ["dir-multi-agent", "env-local-win"])

        self.assertIn("Local Codex", compiled.markdown)
        self.assertIn("Local AGY", compiled.markdown)
        self.assertIn("### 3. Indirect Access", compiled.markdown)
        self.assertIn("### 4. Access Boundary Rules", compiled.markdown)
        self.assertIn("multi-agent (主仓库)", compiled.markdown)
        self.assertIn("Local Windows PC", compiled.markdown)

    def test_depth_1_hides_indirect_neighbors(self) -> None:
        state = build_sample_state()
        claude = next(a for a in state["inventory"]["agents"] if a["id"] == "remote-claude")
        claude["visibility_depth"] = "1"
        compiled = compile_agent_prompt(state, "remote-claude", "canvas-main")
        self.assertEqual(compiled.indirect_neighbor_ids, [])
        self.assertNotIn("Indirect Access", compiled.markdown)
        self.assertIn("### 3. Access Boundary Rules", compiled.markdown)
        self.assertNotIn("### 4.", compiled.markdown)
        self.assertNotIn("section 3 resources", compiled.markdown)

    def test_depth_2_without_indirect_resources_keeps_section_numbers_continuous(self) -> None:
        state = build_sample_state()
        state["canvases"][0]["edges"] = [
            edge for edge in state["canvases"][0]["edges"] if edge["id"] == "edge-codex-dir"
        ]
        compiled = compile_agent_prompt(state, "local-codex")
        self.assertEqual(compiled.visibility_depth, "2")
        self.assertEqual(compiled.indirect_neighbor_ids, [])
        self.assertIn("### 3. Access Boundary Rules", compiled.markdown)
        self.assertNotIn("### 4.", compiled.markdown)

    def test_directed_edge_blocks_reverse_outbound_but_notes_inbound_dispatcher(self) -> None:
        state = build_sample_state()
        # On canvas-web-ops: remote-claude -> local-agy is directed (delegate)
        agy_compiled = compile_agent_prompt(state, "local-agy", "canvas-web-ops")
        self.assertNotIn("remote-claude", agy_compiled.direct_neighbor_ids)
        self.assertIn("dir-web-demo", agy_compiled.direct_neighbor_ids)
        self.assertIn("### 1.5 Inbound Dispatchers", agy_compiled.markdown)
        self.assertIn("Remote Claude Code", agy_compiled.markdown)


class SyncEngineTests(unittest.TestCase):
    """U5: Studio shows how each Agent receives its topology; it writes nothing itself."""

    def test_preview_shows_real_delivery_per_role_and_a_recorded_old_file(self) -> None:
        state = with_executor_roles(build_sample_state())
        codex = next(a for a in state["inventory"]["agents"] if a["id"] == "local-codex")
        # Written by a version before session delivery, when this Agent was a Brain: still listed for removal.
        codex["sync_state"] = {"last_sent": {"prompt_hash": "h", "diag_id": "d", "node_id": "n", "path": "/srv/brain/AGENTS.md"}}
        # Versions before that recorded only a time: no location, so nothing to remove.
        next(a for a in state["inventory"]["agents"] if a["id"] == "remote-claude")["sync_state"] = {"last_sent": "2026-12-08T00:00:00Z"}
        previews = {p["agent_id"]: p for p in preview_canvas_sync(state, "canvas-main")}
        self.assertEqual(previews["remote-claude"]["role"], "brain")
        self.assertEqual(previews["remote-claude"]["delivery"]["kind"], "brain_session")
        self.assertIsNone(previews["remote-claude"]["old_file"])
        for executor, filename in (("local-codex", "AGENTS.md"), ("local-agy", "GEMINI.md")):
            self.assertEqual(previews[executor]["role"], "executor")
            self.assertEqual(previews[executor]["delivery"]["kind"], "task_worktree")
            self.assertEqual(previews[executor]["delivery"]["filename"], filename)
        self.assertEqual(previews["local-codex"]["old_file"], {"path": "/srv/brain/AGENTS.md", "node_id": "n", "cleanup": None})
        self.assertNotIn("has_changes", previews["remote-claude"])

    def test_each_role_reads_only_its_own_text_and_every_broker_tool_it_names_exists(self) -> None:
        """Whatever the way a text reaches an Agent, a Brain's duties go to Brains only and name real tools."""
        import asyncio

        from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
        from ma_broker.scheduling.brain_turns import brain_turn_prompt
        from ma_studio.sync_engine import compile_brain_instructions

        state = build_brain_state()
        server = create_mcp_server(BrokerBrainClient())
        tools = {tool.name for tool in asyncio.run(server.list_tools())}
        # The card in this state has its own text: the default Brain text is checked beside what is compiled.
        brain_texts = [server.instructions, default_agent_prompt("brain", "claude_code")]
        for item in compile_canvas_prompts(state, "canvas-main"):
            agent, block = {"id": item.agent_id}, item.markdown
            held = compile_brain_instructions(state, agent["id"])
            self.assertEqual(block.count("### 1. Your Identity and Role"), 1, agent["id"])
            if agent["id"] == "remote-claude":
                self.assertIn("#### Brain Duties", held.markdown)
                brain_texts += [held.markdown] + [
                    brain_turn_prompt(["demo"], [], 1, wake=True, instructions=held.markdown, instructions_delivery=mode)
                    for mode in ("inline", "tool", "read", "none")
                ]
            else:
                self.assertIsNone(held, "the Broker holds Brain instructions for Brains only")
                for brain_only in ("Brain Duties", "submit_task_dag", "accept_and_merge_task", "get_brain_instructions"):
                    self.assertNotIn(brain_only, block, agent["id"])
        verbs = "get|list|submit|await|accept|reject|write|finish|reply|trip|cancel|retry|create|dispatch"
        named = {name for text in brain_texts for name in re.findall(rf"\b(?:{verbs})_[a-z]+(?:_[a-z]+)*\b", text)}
        self.assertGreater(len(named), 8)
        self.assertEqual(named - tools, set(), "a Brain is told to call a tool that the ma-broker server does not have")

    def test_brain_rule_matches_the_client(self) -> None:
        agents = {"a", "b"}
        canvas = {"edges": [{"source": "b", "target": "a", "permission": "peer", "direction": "bidirectional"}]}
        self.assertTrue(is_brain_agent({"id": "a", "provider": {"type": "codex"}}, canvas, agents))
        self.assertFalse(is_brain_agent({"id": "a", "role": "worker", "provider": {"type": "claude_code"}}, canvas, agents))
        self.assertFalse(is_brain_agent({"id": "a", "provider": {"type": "codex"}}, {"edges": []}, agents))


class PromptRoutesTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_broker_repo_hint_reaches_preview_policy_and_the_brokers_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = BrokerConfig(data_dir=Path(tmp) / "custom broker")
            store = StudioStore(config.data_dir / "studio_state.json")
            store.replace_state(build_brain_state())
            app = create_unified_app(config, studio_store=store, auto_seed_project=False)
            scheduler = app.state.scheduler
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    selection = {"canvas_id": "canvas-main", "agent_ids": ["remote-claude"]}
                    response = await client.post("/api/prompts/preview", json=selection)
                    self.assertEqual(response.status_code, 200)
                    preview = response.json()["previews"][0]
                    repo = str(config.bare_repos_dir / "multi-agent.git")
                    self.assertIn(repo, preview["compiled_markdown"])
                    get_preview = await client.get("/api/prompts/preview", params={"agent_id": "remote-claude"})
                    self.assertEqual(get_preview.json()["previews"], [preview])

                    response = await client.get("/api/policy/compile")
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(repo, response.json()["agent_prompts"]["remote-claude"])

                    # The Broker holds the same text for the Brain's sessions; no route writes it anywhere.
                    held = scheduler.brain_instructions("remote-claude")
                    self.assertEqual((held["markdown"], held["prompt_hash"]), (preview["compiled_markdown"], preview["prompt_hash"]))
                    self.assertEqual((await client.post("/api/prompts/sync", json=selection)).status_code, 404)
                    meta = (await client.get("/api/state")).json()["_computed"]["active_canvas_compiled"]
                    self.assertEqual(meta["remote-claude"]["prompt_hash"], preview["prompt_hash"])
            finally:
                app.state.storage.close()


class CanvasRevisionRoutesTests(unittest.IsolatedAsyncioTestCase):
    async def test_state_put_rejects_malformed_fields_without_saving(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = BrokerConfig(data_dir=Path(tmp))
            store = StudioStore(config.data_dir / "studio_state.json")
            app = create_unified_app(config, studio_store=store, auto_seed_project=False)
            try:
                transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    original = store.get_state()
                    for path, value in (
                        (("inventory", "agents", 0, "provider"), "codex"),
                        (("inventory",), []),
                        (("inventory", "projects"), {}),
                        (("inventory", "projects", 0), "project"),
                        (("canvases", 0, "cards"), {}),
                        (("canvases", 0, "edges", 0), None),
                        (("inventory", "agents", 0, "base_prompt"), 42),
                    ):
                        with self.subTest(path=path):
                            state = build_brain_state()
                            state["base_revision"] = original["revision"]
                            parent = state
                            for key in path[:-1]:
                                parent = parent[key]
                            parent[path[-1]] = value
                            response = await client.put("/api/state", json=state)
                            self.assertIn(response.status_code, (400, 422))
                            self.assertIn(".".join(map(str, path)), response.json()["detail"])
                            self.assertEqual(store.get_state(), original)
            finally:
                app.state.storage.close()

    async def test_a_canvas_is_deleted_unless_it_is_the_last_or_strands_a_project_with_open_runs(self) -> None:
        """F61: deleting a canvas keeps one, and waits while a project left on no canvas has unfinished runs."""
        with tempfile.TemporaryDirectory() as tmp:
            config = BrokerConfig(data_dir=Path(tmp))
            store = StudioStore(config.data_dir / "studio_state.json")
            app = create_unified_app(config, studio_store=store, auto_seed_project=False)
            sched = app.state.scheduler
            sched.register_project(sample_project_cfg("demo"))
            state = store.get_state()
            main = state["canvases"][0]
            state["inventory"]["projects"].append({
                "id": "dir-demo", "kind": "project", "name": "Demo", "project_id": "demo", "path": "",
            })
            main["cards"].append({"kind": "project", "entity_id": "dir-demo"})
            state["canvases"].append({**json.loads(json.dumps(main)), "id": "canvas-copy", "name": "Copy"})
            state["active_canvas_id"] = "canvas-copy"
            store.replace_state(state)
            run_id = sched.create_or_update_run(project_id="demo", goal="g")["run_id"]
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    # The project's card leaves the canvas that governs it: the copy would take over mid-run.
                    shown = store.get_state()
                    shown["canvases"][0]["cards"] = []
                    moved = await client.put("/api/state", json={**shown, "base_revision": shown.pop("revision")})
                    self.assertEqual(moved.status_code, 422, moved.text)
                    self.assertEqual(
                        (moved.json()["detail"]["code"], moved.json()["detail"]["projects"]),
                        ("unfinished_runs", {"demo": [run_id]}),
                    )
                    self.assertIn(f"demo ({run_id})", moved.json()["detail"]["message"])
                    self.assertEqual(store.get_state()["project_canvas"], {"demo": main["id"]})
                    deleted = await client.delete("/api/canvases/canvas-copy")
                    self.assertEqual(deleted.status_code, 200, deleted.text)
                    self.assertEqual([c["id"] for c in deleted.json()["canvases"]], [main["id"]])
                    self.assertEqual(deleted.json()["active_canvas_id"], main["id"])
                    last = await client.delete(f"/api/canvases/{main['id']}")
                    self.assertEqual((last.status_code, last.json()["detail"]["code"]), (409, "last_canvas"))

                    store.mutate(lambda s: s["canvases"].append({"id": "canvas-empty", "name": "E", "cards": [], "edges": []}))
                    before = store.get_state()
                    busy = await client.delete(f"/api/canvases/{main['id']}")
                    self.assertEqual(busy.status_code, 409)
                    self.assertEqual(busy.json()["detail"]["projects"], {"demo": [run_id]})
                    put = {**before, "canvases": before["canvases"][1:], "base_revision": before.pop("revision")}
                    self.assertEqual((await client.put("/api/state", json=put)).status_code, 422)
                    self.assertEqual(store.get_state(), {**before, "revision": put["base_revision"]})

                    sched.cancel_run(project_id="demo", run_id=run_id)
                    self.assertEqual((await client.delete(f"/api/canvases/{main['id']}")).status_code, 200)
            finally:
                app.state.storage.close()

    async def test_project_task_language_persists_only_valid_choices(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = BrokerConfig(data_dir=Path(tmp))
            store = StudioStore(config.data_dir / "studio_state.json")
            store.replace_state(build_brain_state())
            app = create_unified_app(config, studio_store=store, auto_seed_project=False)
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    for language in ("zh-CN", "en", "fr", None, ""):
                        state = (await client.get("/api/state")).json()
                        state["base_revision"] = state["_computed"]["revision"]
                        state["inventory"]["projects"][0]["task_language"] = language
                        response = await client.put("/api/state", json=state)
                        if language in ("fr", None):
                            self.assertEqual(response.status_code, 422)
                            self.assertEqual(store.get_revision(), state["base_revision"])
                            continue
                        self.assertEqual(response.status_code, 200)
                        current = (await client.get("/api/state")).json()
                        for saved in (current, StudioStore(store.state_file).get_state()):
                            self.assertEqual(saved["inventory"]["projects"][0]["task_language"], language)
            finally:
                app.state.storage.close()

    async def test_state_put_conflicts_and_legacy_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = BrokerConfig(data_dir=Path(tmp))
            store = StudioStore(config.data_dir / "studio_state.json")
            app = create_unified_app(config, studio_store=store, auto_seed_project=False)
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    original = (await client.get("/api/state")).json()
                    base = original["_computed"]["revision"]
                    self.assertEqual(base, 1)

                    original["canvases"][0]["name"] = "First edit"
                    response = await client.put("/api/state", json={**original, "base_revision": base})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["_computed"]["revision"], base + 1)
                    self.assertNotIn("base_revision", store.get_state())

                    store.mutate(lambda state: state["canvases"][0].update(name="Server edit"))
                    latest = store.get_state()
                    response = await client.get("/api/live/snapshot")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["canvas_revision"], latest["revision"])
                    with patch("ma_core.serve_routes.studio._publish_canvas_policies") as publish:
                        response = await client.put("/api/state", json={**original, "base_revision": base + 1})
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(response.json()["revision"], latest["revision"])
                    self.assertTrue(response.json()["detail"])
                    publish.assert_not_called()
                    self.assertEqual(store.get_state(), latest)

                    for invalid in (None, True, "3", 3.0, 0):
                        with self.subTest(base_revision=invalid):
                            response = await client.put("/api/state", json={**original, "base_revision": invalid})
                            self.assertEqual(response.status_code, 422)
                            self.assertEqual(store.get_state(), latest)

                    with self.assertLogs("ma_core.serve_routes.studio", level="WARNING") as logs:
                        for revision in (latest["revision"] + 1, latest["revision"] + 2):
                            response = await client.put("/api/state", json=original)
                            self.assertEqual(response.status_code, 200)
                            self.assertEqual(response.json()["_computed"]["revision"], revision)
                    self.assertEqual(len(logs.records), 1)
                    self.assertIn("without base_revision", logs.records[0].getMessage())
                    self.assertEqual(store.get_state()["canvases"][0]["name"], "First edit")
            finally:
                app.state.storage.close()


class HttpApiIntegrationTests(unittest.TestCase):
    def test_studio_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "studio_state.json").write_text(json.dumps(build_sample_state()), encoding="utf-8")
            app = create_unified_app(
                BrokerConfig(data_dir=Path(tmp)),
                auto_seed_project=True,
            )
            try:
                with TestClient(app) as client:
                    health = client.get("/api/health")
                    self.assertEqual(health.status_code, 200)
                    self.assertTrue(health.json()["ok"])

                    for path in ("/", "/index.html", "/js/core.js", "/js/bootstrap.js", "/styles.css"):
                        with self.subTest(path=path):
                            response = client.get(path)
                            self.assertEqual(response.status_code, 200)
                            if path == "/":
                                self.assertIn("BrainSwat Studio", response.text)
                            self.assertEqual(response.headers["Cache-Control"], "no-cache")
                            etag = response.headers["ETag"]
                            self.assertTrue(etag)

                            unchanged = client.get(path, headers={"If-None-Match": etag})
                            self.assertEqual(unchanged.status_code, 304)
                            self.assertEqual(unchanged.headers["Cache-Control"], "no-cache")
                            self.assertEqual(unchanged.headers["ETag"], etag)

                    state = client.get("/api/state")
                    self.assertEqual(state.status_code, 200)
                    self.assertIn("remote-claude", state.json()["_computed"]["active_canvas_compiled"])

                    canvas = {"canvas_id": "canvas-main"}
                    preview = client.post("/api/prompts/preview", json=canvas)
                    self.assertEqual(preview.status_code, 200)
                    self.assertEqual(len(preview.json()["previews"]), 3)

                    policy = client.get("/api/policy/compile", params=canvas)
                    self.assertEqual(policy.status_code, 200)
                    self.assertEqual(policy.json()["project_id"], "multi-agent")
                    self.assertEqual(policy.json()["agent_access"]["local-codex"]["directory_permission"], "worktree-rw")

                    live = client.get("/api/live/status")
                    self.assertEqual(live.status_code, 200)
                    self.assertTrue(live.json()["connected"])
                    self.assertTrue(live.json()["unified"])
                    self.assertIn("multi-agent", [project["project_id"] for project in live.json()["projects"]])

                    network = client.get("/api/network/health")
                    self.assertEqual(network.status_code, 200)
                    self.assertTrue(network.json()["public_route_preserved"])
            finally:
                app.state.storage.close()


if __name__ == "__main__":
    unittest.main()
