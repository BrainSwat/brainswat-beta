"""U5: the canvas topology goes into the file each agent CLI reads, never into checked-in files."""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ma_core.config import WorkerConfig
from ma_core.instruction_files import (
    inject_topology_block,
    instruction_file_for_cli,
    render_topology_block,
    valid_instruction_filename,
)
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon
from ma_worker.diagnostics import DiagnosticResult
from ma_worker.workspace_git import PreparedWorktree, write_instruction_file
from tests.helpers import sample_task

TOPOLOGY = "## Canvas Topology\n- you may delegate to local-agy-1"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def make_repo(root: Path, files: dict[str, str] | None = None) -> Path:
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for name, text in {"README.md": "hello\n", **(files or {})}.items():
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return repo


class InstructionFileNamesTests(unittest.TestCase):
    def test_each_cli_has_its_own_file(self) -> None:
        self.assertEqual(instruction_file_for_cli("claude"), "CLAUDE.local.md")
        self.assertEqual(instruction_file_for_cli("claude_code"), "CLAUDE.local.md")
        self.assertEqual(instruction_file_for_cli("/usr/local/bin/codex"), "AGENTS.md")
        self.assertEqual(instruction_file_for_cli(r"C:\tools\agy.exe"), "GEMINI.md")
        self.assertIsNone(instruction_file_for_cli("cursor"))
        self.assertEqual(CodexCliAdapter("c").instruction_file, "AGENTS.md")
        self.assertEqual(AgyCliOrSdkAdapter("a").instruction_file, "GEMINI.md")
        self.assertIsNone(MockAdapter("m").instruction_file)

    def test_custom_cli_uses_configured_or_known_file(self) -> None:
        self.assertEqual(CustomCliAdapter("x", command_template="claude -p {prompt_file}").instruction_file, "CLAUDE.local.md")
        self.assertIsNone(CustomCliAdapter("x", command_template="mytool {prompt_file}").instruction_file)
        configured = CustomCliAdapter("x", command_template="mytool {prompt_file}", instruction_file="TOOL.md")
        self.assertEqual(configured.instruction_file, "TOOL.md")
        unsafe = CustomCliAdapter("x", command_template="mytool {prompt_file}", instruction_file="../escape.md")
        self.assertIsNone(unsafe.instruction_file)

    def test_file_names_are_plain_markdown_names(self) -> None:
        for good in ("AGENTS.md", "CLAUDE.local.md", "GEMINI.md"):
            self.assertTrue(valid_instruction_filename(good))
        for bad in ("", "../AGENTS.md", "a/b.md", ".hidden.md", "AGENTS.txt", None):
            self.assertFalse(valid_instruction_filename(bad))

    def test_block_replaces_itself_and_keeps_user_text(self) -> None:
        first = inject_topology_block("my notes\n", render_topology_block("v1"))
        second = inject_topology_block(first + "more notes\n", render_topology_block("v2"))
        self.assertIn("my notes", second)
        self.assertIn("more notes", second)
        self.assertIn("v2", second)
        self.assertNotIn("v1", second)
        self.assertEqual(second.count("MA:TOPOLOGY:BEGIN"), 1)


class WriteInstructionFileTests(unittest.TestCase):
    def test_untracked_file_is_written_and_ignored_by_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp))
            delivery = write_instruction_file(repo, "GEMINI.md", TOPOLOGY, git_required=True)
            self.assertTrue(delivery.written, delivery.reason)
            self.assertIn(TOPOLOGY, (repo / "GEMINI.md").read_text(encoding="utf-8"))
            self.assertEqual(git(repo, "status", "--porcelain", "--untracked-files=all"), "")
            git(repo, "add", "-A")
            self.assertEqual(git(repo, "diff", "--cached", "--name-only"), "")
            again = write_instruction_file(repo, "GEMINI.md", TOPOLOGY + " (v2)", git_required=True)
            self.assertTrue(again.written)
            exclude = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertEqual(exclude.splitlines().count("/GEMINI.md"), 1)

    def test_linked_worktree_shares_the_exclude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp))
            wt = Path(tmp) / "wt"
            git(repo, "worktree", "add", "-q", "-b", "agent/x", str(wt))
            self.assertTrue(write_instruction_file(wt, "AGENTS.md", TOPOLOGY, git_required=True).written)
            self.assertEqual(git(wt, "status", "--porcelain", "--untracked-files=all"), "")

    def test_tracked_file_is_never_modified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp), {"agents.md": "project rules\n"})
            delivery = write_instruction_file(repo, "AGENTS.md", TOPOLOGY, git_required=True)
            self.assertFalse(delivery.written)
            self.assertIn("checked into the repository", delivery.reason)
            self.assertEqual((repo / "agents.md").read_text(encoding="utf-8"), "project rules\n")
            self.assertEqual(git(repo, "status", "--porcelain", "--untracked-files=all"), "")

    def test_plain_directory_needs_no_git_unless_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "CLAUDE.local.md").write_text("keep me\n", encoding="utf-8")
            self.assertFalse(write_instruction_file(root, "CLAUDE.local.md", TOPOLOGY, git_required=True).written)
            self.assertTrue(write_instruction_file(root, "CLAUDE.local.md", TOPOLOGY).written)
            text = (root / "CLAUDE.local.md").read_text(encoding="utf-8")
            self.assertIn("keep me", text)
            self.assertIn(TOPOLOGY, text)

    def test_rejects_unsafe_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp))
            self.assertFalse(write_instruction_file(repo, "../AGENTS.md", TOPOLOGY).written)
            self.assertFalse(write_instruction_file(Path("relative"), "AGENTS.md", TOPOLOGY).written)
            (repo / "sub").mkdir()
            self.assertFalse(write_instruction_file(repo / "sub", "AGENTS.md", TOPOLOGY).written)


class DeliverTopologyTests(unittest.TestCase):
    def _deliver(self, root: Path, repo: Path, adapter) -> tuple[str | None, str]:
        daemon = WorkerDaemon(WorkerConfig(node_id="n", local_root=root / "w"), adapters={})
        spec = sample_task(project_id="p", run_id="r", task_id="t1", title="Title t1")
        claim = {"task_spec": spec, "lease_id": "l1", "topology_block": TOPOLOGY}
        with mock.patch.object(daemon, "_send_heartbeat", mock.AsyncMock()):
            topology = asyncio.run(daemon._deliver_topology(claim, adapter, PreparedWorktree(repo, "agent/x", {})))
        prompt = daemon._render_prompt_file(
            task_spec=spec, executor_type="codex", worktree_path=repo,
            artifact_dir=root, output_summary_path=root / "s.json", topology_block=topology,
        )
        return topology, prompt.read_text(encoding="utf-8")

    def test_file_delivery_keeps_topology_out_of_the_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = make_repo(root)
            topology, prompt = self._deliver(root, repo, CodexCliAdapter("c"))
            self.assertIsNone(topology)
            self.assertNotIn(TOPOLOGY, prompt)
            self.assertIn(TOPOLOGY, (repo / "AGENTS.md").read_text(encoding="utf-8"))

    def test_falls_back_to_the_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = make_repo(root, {"AGENTS.md": "project rules\n"})
            topology, prompt = self._deliver(root, repo, CodexCliAdapter("c"))
            self.assertEqual(topology, TOPOLOGY)
            self.assertIn(TOPOLOGY, prompt)
            self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), "project rules\n")
            _, prompt = self._deliver(root, repo, MockAdapter("m"))
            self.assertIn(TOPOLOGY, prompt)


class WriteInstructionsDiagnosticTests(unittest.TestCase):
    """The Brain's node writes the block into the Brain's working directory and reports the real outcome."""

    def _run(self, root: Path, payload: dict) -> tuple[bool, DiagnosticResult]:
        daemon = WorkerDaemon(WorkerConfig(node_id="n", local_root=root / "w"), adapters={})
        result = DiagnosticResult()
        passed = asyncio.run(daemon._diag_write_instructions({"kind": "write_instructions", "payload": payload}, result))
        return passed, result

    def test_writes_into_brain_repo_without_dirtying_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = make_repo(root, {"CLAUDE.md": "checked-in rules\n"})
            passed, result = self._run(root, {"directory": str(repo), "filename": "CLAUDE.local.md", "markdown": TOPOLOGY})
            self.assertTrue(passed, result.checks)
            self.assertIn(TOPOLOGY, (repo / "CLAUDE.local.md").read_text(encoding="utf-8"))
            self.assertEqual((repo / "CLAUDE.md").read_text(encoding="utf-8"), "checked-in rules\n")
            self.assertEqual(git(repo, "status", "--porcelain", "--untracked-files=all"), "")
            self.assertEqual(result.extra["path"], str(repo / "CLAUDE.local.md"))

    def test_reports_failure_for_tracked_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = make_repo(root, {"CLAUDE.local.md": "tracked\n"})
            passed, result = self._run(root, {"directory": str(repo), "filename": "CLAUDE.local.md", "markdown": TOPOLOGY})
            self.assertFalse(passed)
            self.assertIn("checked into the repository", result.checks[0]["detail"])
            self.assertEqual((repo / "CLAUDE.local.md").read_text(encoding="utf-8"), "tracked\n")


def test_executor_run_keeps_the_file_out_of_the_pushed_commit(tmp_path):
    """End to end: the claim carries the policy's topology, the Worker writes it into the worktree's AGENTS.md, the
    prompt omits it, and the pushed task branch contains only the executor's own change."""
    import sys

    from ma_broker.scheduler import BrokerScheduler
    from ma_broker.storage import BrokerStorage
    from ma_core.config import BrokerConfig
    from ma_worker.adapters.base import ExecutionEvent
    from tests.helpers import sample_project_cfg

    project, worker = "u5", "local-mock-1"
    config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    broker = BrokerScheduler(storage, config)
    try:
        broker.register_project(sample_project_cfg(project))
        broker.set_topology_policy(project, {"agent_prompts": {worker: TOPOLOGY}})
        run_id = broker.create_or_update_run(project_id=project, goal="u5")["run_id"]
        spec = sample_task(project_id=project, run_id=run_id, task_id="t1", title="Task t1",
                           verify_cmd=f'"{sys.executable}" -c "print(1)"')
        broker.submit_task_dag(project_id=project, run_id=run_id, tasks=[spec])
        (item,) = broker.claim_tasks(node_id="node", executor_ids=[worker], max_items=1)
        assert item["topology_block"] == TOPOLOGY
        item["git_remote_path"] = f"/repos/{project}.git"

        daemon = WorkerDaemon(WorkerConfig(node_id="node", broker_url=config.data_dir.as_uri(), local_root=tmp_path / "w"))
        adapter = MockAdapter(worker)
        adapter.instruction_file = "AGENTS.md"
        seen: dict[str, str] = {}

        async def edit(handle):
            root = handle.invocation.worktree_path
            seen["file"] = (root / "AGENTS.md").read_text(encoding="utf-8")
            seen["prompt"] = handle.invocation.prompt_file.read_text(encoding="utf-8")
            (root / "feature.txt").write_text("done\n", encoding="utf-8")
            yield ExecutionEvent(kind="finished", message="Finished")

        with (
            mock.patch.object(adapter, "stream_events", side_effect=edit),
            mock.patch.object(daemon, "_send_heartbeat", mock.AsyncMock()),
            mock.patch.object(daemon, "_upload_artifacts_typed", mock.AsyncMock(return_value=[])),
            mock.patch.object(daemon, "_submit_report_with_spool", mock.AsyncMock(side_effect=broker.submit_report)),
        ):
            report = asyncio.run(daemon._execute_claimed_task(item, adapter))["report"]
        assert report["status"] == "SUCCESS", report["summary"]
        assert TOPOLOGY in seen["file"]
        assert TOPOLOGY not in seen["prompt"]
        bare = config.data_dir / "repos" / f"{project}.git"
        files = git(bare, "ls-tree", "-r", "--name-only", report["git"]["head_commit"]).split()
        assert "feature.txt" in files
        assert "AGENTS.md" not in files
        assert not any(f["path"] == "AGENTS.md" for f in report["hygiene_checks"].get("findings", []))
    finally:
        storage.close()


def test_task_language_reaches_the_prompt_and_every_fix_round(tmp_path):
    """F56: the claim carries the project's task language; the Worker repeats it after the task and with the
    (English) feedback of each fix round, so the executor does not drift back to English."""
    import sys

    from ma_broker.scheduler import BrokerScheduler
    from ma_broker.storage import BrokerStorage
    from ma_core.config import BrokerConfig
    from ma_core.instruction_files import task_language_note
    from ma_worker.adapters.base import ExecutionEvent
    from tests.helpers import sample_project_cfg

    project, worker = "f56", "local-mock-1"
    config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    broker = BrokerScheduler(storage, config)
    try:
        broker.register_project(sample_project_cfg(project))
        broker.set_topology_policy(project, {"task_language": "zh-CN"})
        run_id = broker.create_or_update_run(project_id=project, goal="f56")["run_id"]
        check = "import pathlib, sys; sys.exit(0 if pathlib.Path('fixed.txt').is_file() else 1)"
        spec = sample_task(project_id=project, run_id=run_id, task_id="t1", title="Task t1",
                           verify_cmd=f'"{sys.executable}" -c "{check}"')
        broker.submit_task_dag(project_id=project, run_id=run_id, tasks=[spec])
        (item,) = broker.claim_tasks(node_id="node", executor_ids=[worker], max_items=1)
        assert item["task_language"] == "zh-CN"
        item["git_remote_path"] = f"/repos/{project}.git"
        # A retry that resumes the executor's session: the resumed session reads only the follow-up text.
        item["task_spec"].setdefault("context_pack", {}).update(resume_session_id="sess-1", followup_prompt="Fix it.")

        daemon = WorkerDaemon(WorkerConfig(node_id="node", broker_url=config.data_dir.as_uri(), local_root=tmp_path / "w"))
        adapter = MockAdapter(worker)
        seen: dict[str, str] = {}

        async def edit(handle):
            if "feedback" in handle.backend_ref:
                seen["feedback"] = handle.backend_ref["feedback"]
                (handle.invocation.worktree_path / "fixed.txt").write_text("fixed\n", encoding="utf-8")
            else:
                seen["prompt"] = handle.invocation.prompt_file.read_text(encoding="utf-8")
                seen["resumed"] = handle.invocation.followup_prompt
            yield ExecutionEvent(kind="finished", message="Finished")

        with (
            mock.patch.object(adapter, "stream_events", side_effect=edit),
            mock.patch.object(daemon, "_send_heartbeat", mock.AsyncMock()),
            mock.patch.object(daemon, "_upload_artifacts_typed", mock.AsyncMock(return_value=[])),
            mock.patch.object(daemon, "_submit_report_with_spool", mock.AsyncMock(side_effect=broker.submit_report)),
        ):
            report = asyncio.run(daemon._execute_claimed_task(item, adapter))["report"]
        note = task_language_note("zh-CN")
        assert "Simplified Chinese" in note
        assert report["status"] == "SUCCESS", report["summary"]
        assert seen["prompt"].rstrip().endswith(note)
        assert seen["feedback"].rstrip().endswith(note)
        assert seen["resumed"] == f"Fix it.\n\n{note}"
    finally:
        storage.close()


if __name__ == "__main__":
    unittest.main()


class RemoveInstructionsDiagnosticTests(unittest.TestCase):
    """The node removes the block an older version wrote into a Brain's working directory, and nothing else."""

    def _run(self, root: Path, path: Path | str) -> tuple[bool, str]:
        daemon = WorkerDaemon(WorkerConfig(node_id="n", local_root=root / "w"), adapters={})
        result = DiagnosticResult()
        passed = asyncio.run(daemon._diag_remove_instructions({"kind": "remove_instructions", "payload": {"path": str(path)}}, result))
        return passed, result.checks[0]["detail"]

    def test_removes_only_the_marked_block_and_never_touches_other_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = make_repo(root, {"AGENTS.md": f"checked in\n{render_topology_block(TOPOLOGY)}"})
            mixed, only, plain = repo / "CLAUDE.local.md", repo / "GEMINI.md", root / "CLAUDE.local.md"
            mixed.write_text(f"my notes\n{render_topology_block(TOPOLOGY)}after\n", encoding="utf-8")
            only.write_text(render_topology_block(TOPOLOGY), encoding="utf-8")
            plain.write_text("no block here\n", encoding="utf-8")
            (repo / "notes.md").write_text(render_topology_block(TOPOLOGY), encoding="utf-8")

            self.assertTrue(self._run(root, mixed)[0])
            self.assertEqual(mixed.read_text(encoding="utf-8"), "my notes\nafter\n")
            self.assertTrue(self._run(root, only)[0])
            self.assertFalse(only.exists(), "a file that held only the block is removed")
            for untouched in (plain, repo / "missing" / "AGENTS.md"):
                passed, detail = self._run(root, untouched)
                self.assertTrue(passed, detail)  # nothing of ours is there: the record can be dropped
            self.assertEqual(plain.read_text(encoding="utf-8"), "no block here\n")
            for refused in (repo / "AGENTS.md", repo / "notes.md", "CLAUDE.local.md"):
                passed, detail = self._run(root, refused)
                self.assertFalse(passed, detail)  # checked in, not an instruction file, not an absolute path
            self.assertIn(TOPOLOGY, (repo / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertIn(TOPOLOGY, (repo / "notes.md").read_text(encoding="utf-8"))
