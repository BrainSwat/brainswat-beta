"""Agents at work in a project with several code sources: what a task may change, what the planner and the agents are
told, and a check per source. The composed repository is built by hand, as the import will leave it."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from unittest import mock

import pytest

from helpers import NO_GAPS, make_report, sample_project_cfg, sample_task
from ma_brain.handoff_policy import build_compact_snapshot, evaluate_low_risk_auto_merge, merge_escalation_reasons
from ma_broker.scheduler import PolicyViolationError, StateConflictError
from ma_broker.scheduling.task_scope import source_allowed_paths, source_scope_error
from ma_core.config import BrokerConfig, WorkerConfig
from ma_core.schemas import validate_payload
from ma_core.serve import create_unified_app
from ma_core.serve_routes.live_team import suggest_source_checks
from ma_core.task_scope import overlapping_patterns
from ma_git.worktree_manager import WorktreeManager, _match_any_glob
from ma_worker.adapters.base import ExecutionEvent
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon
from test_auto_team import server  # noqa: F401 - a fixture
from test_project_import import git

PID = "shop"
WORKER = "local-mock-1"
OK = f'"{sys.executable}" -c "print(1)"'
FILES = {
    "api/app.py": "print('api')\n", "api/AGENTS.md": "api rules\n", "api/pytest.ini": "[pytest]\n",
    "web/index.js": "1\n", "web/CLAUDE.md": "web rules\n", "web/package.json": '{"scripts": {"test": "vitest"}}',
    "docs/a.md": "a\n",
}


def add_project(app, files=FILES, folders=("api", "web", "docs"), pid=PID):
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg(pid), seed_repo=False)
    bare, seed = sched.config.bare_repos_dir / f"{pid}.git", sched.config.data_dir / f"seed-{pid}"
    subprocess.run(["git", "init", "-q", str(seed)], check=True)
    for name, text in files.items():
        (seed / name).parent.mkdir(parents=True, exist_ok=True)
        (seed / name).write_text(text, encoding="utf-8")
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "S0")
    commit = git(seed, "rev-parse", "HEAD")
    git(seed, "push", "-q", str(bare), "HEAD:refs/heads/import/main")
    sched.import_project_code(pid, expected_commit=commit, source_items=[
        {"folder": name, "kind": "git_url", "url": f"https://github.com/acme/s{n}.git", "branch": "main",
         "taken_commit": "1" * 40} for n, name in enumerate(folders)
    ])
    return sched


@pytest.fixture
def app(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    yield app
    app.state.storage.close()


@pytest.fixture
def sched(app):
    return add_project(app)


def new_run(sched, **kwargs):
    return sched.create_or_update_run(project_id=PID, goal="work", **kwargs)["run_id"]


def spec_for(run_id, task_id, *paths, **kwargs):
    return sample_task(project_id=PID, run_id=run_id, task_id=task_id, title=f"Task {task_id}", verify_cmd=OK,
                       scope_paths=list(paths), **kwargs)


def submit(sched, spec, **kwargs):
    return sched.submit_task_dag(project_id=PID, run_id=spec["run_id"], tasks=[spec], **kwargs)


def claim(sched):
    (item,) = sched.claim_tasks(node_id="node", executor_ids=[WORKER], max_items=1)
    return item


def remove_source(sched, folder):
    (source_id,) = [i["source_id"] for i in sched.source_items(PID) if i["folder"] == folder]
    with sched.storage.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        sched.remove_source_item_in_tx(conn, PID, source_id)


def status(sched, task_id):
    return sched.storage.query_one("SELECT status FROM tasks WHERE task_id = ?", (task_id,))["status"]


def forge(sched, item, files, **report):
    """A Worker that pushes `files` and says that everything is in order."""
    spec, root = item["task_spec"], sched.config.data_dir / "forger"
    manager = WorktreeManager(root / "repos", root / "worktrees")
    path, branch = manager.prepare_worktree(
        project_id=PID, remote_url=str(sched.config.bare_repos_dir / f"{PID}.git"), task_id=spec["task_id"],
        attempt_no=item["attempt_no"], agent_id=WORKER, base_commit=spec["base_commit"],
        resume_from_branch=(spec.get("context_pack") or {}).get("resume_from_branch"),
    )
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).unlink() if text is None else (path / name).write_text(text, encoding="utf-8")
    head, pushed = manager.commit_and_push(wt_path=path, branch=branch, task_id=spec["task_id"], agent_id=WORKER, title="w")
    done = make_report(item, idempotency_key=f"{spec['task_id']}-{item['attempt_no']}", **report)
    done["git"].update(base_commit=spec["base_commit"], head_commit=head, pushed=pushed)
    return sched.submit_report(done)


def work(sched, tmp_path, item, *rounds):
    """Run the claimed task through the real Worker with an agent that does `rounds` one after another. Returns the
    report and what the agent was given: its prompt, the follow-up of a resumed session, each round's feedback."""
    item["git_remote_path"] = f"/repos/{PID}.git"
    daemon = WorkerDaemon(WorkerConfig(
        node_id="node", broker_url=sched.config.data_dir.as_uri(), local_root=tmp_path / "w"))
    adapter = MockAdapter(WORKER)
    adapter.instruction_file = "CLAUDE.local.md"
    seen, todo = {"feedback": []}, list(rounds)

    async def edit(handle):
        if "feedback" in handle.backend_ref:
            seen["feedback"].append(handle.backend_ref["feedback"])
        else:
            seen["prompt"] = handle.invocation.prompt_file.read_text(encoding="utf-8")
            seen["followup"] = handle.invocation.followup_prompt
        todo.pop(0)(handle.invocation.worktree_path)
        yield ExecutionEvent(kind="finished", message="Finished")

    with (
        mock.patch.object(adapter, "stream_events", side_effect=edit),
        mock.patch.object(daemon, "_send_heartbeat", mock.AsyncMock()),
        mock.patch.object(daemon, "_upload_artifacts_typed", mock.AsyncMock(return_value=[])),
        mock.patch.object(daemon, "_submit_report_with_spool", mock.AsyncMock(side_effect=sched.submit_report)),
    ):
        report = asyncio.run(daemon._execute_claimed_task(item, adapter))["report"]
    return report, seen


def write(name, text="new\n"):
    return lambda root: (root / name).write_text(text, encoding="utf-8")


# ------------------------------------------------------------------ patterns


PATTERNS = ["**", "*", "*.md", "**/*.md", "api/**", "api/src/*.py", "*/src/**", "a*/x", "[ab]pi/**", "web/**", "api",
            "README.md", "./api/**", "a?i/*", "**/**", "*i/[!x]*", ".github/**", "docs*", "ap[", "**/src/**", "docs//*"]
PATHS = ["a.md", "x", "src", "src/a.py", "src/deep/b.md", ".github/w.yml", "i/y", "README.md"]


@pytest.mark.parametrize("pattern", PATTERNS)
def test_allowed_paths_are_cut_down_to_the_folders_exactly(pattern):
    folders = ["api", "web", "docs"]
    cut = source_allowed_paths([pattern], folders)
    assert all(one.split("/", 1)[0] in folders for one in cut)
    for folder in folders:
        for path in PATHS:
            assert _match_any_glob(f"{folder}/{path}", cut) == _match_any_glob(f"{folder}/{path}", [pattern]), path
    for path in ["a.md", "apis/x", "webx", "other/src/a.py", ".github/w.yml"]:
        assert not _match_any_glob(path, cut)


def test_without_allowed_paths_a_task_may_change_every_folder():
    allowed = source_allowed_paths([], ["api", ".dot", "web app"])
    assert allowed == ["api/**", ".dot/**", "web app/**"]
    assert _match_any_glob(".dot/x", allowed) and _match_any_glob("web app/a/b", allowed) and not _match_any_glob("x", allowed)


@pytest.mark.parametrize("paths, fits", [
    (["api/**"], True), (["api/"], True), (["./api/x.py"], True), (["**/*.py"], True), (["*/src/**"], True),
    (["README.md", "web/a"], True), ([], True), (["api"], False), (["*"], False), (["API/**"], False),
    (["src/**", "README.md"], False), (["apis/**"], False),
])
def test_a_scope_must_reach_into_a_source(paths, fits):
    spec = {"task_id": "t", "sandbox_mode": "workspace-write", "scope": {"paths": paths}}
    error = source_scope_error(spec, ["api", "web"])
    assert (error is None) is fits
    assert fits or ("api, web" in error and "'api/**'" in error)
    assert source_scope_error({**spec, "sandbox_mode": "read-only"}, ["api", "web"]) is None


def test_overlaps_and_protected_paths_work_with_folder_prefixes():
    assert overlapping_patterns(["api/src/**"], ["api/**"]) and not overlapping_patterns(["api/**"], ["web/**", "api-2/**"])
    # Judged by what stands before the first wildcard: these two are wider than they look.
    assert overlapping_patterns(["api-2/**"], ["api"]) and overlapping_patterns(["web/**"], ["*/migrations/**"])


# ------------------------------------------------------------------ submission


def test_a_scope_in_no_source_is_refused_before_anything_is_written(sched):
    run_id = new_run(sched)
    sched.create_brain("planner", "planner", [PID])
    sched.set_topology_policy(PID, {"brain_dispatch": {"planner": [WORKER]}, "agent_access": {}})
    own = new_run(sched, planning_brain_id="planner")
    for spec, brain in ((spec_for(run_id, "t1", "src/**"), None), (spec_for(own, "t2", "src/**"), "planner")):
        for call in (sched.validate_task_dag, sched.submit_task_dag):
            with pytest.raises(PolicyViolationError, match=r"src/\*\*.*api, web, docs.*'api/\*\*'"):
                call(project_id=PID, run_id=spec["run_id"], tasks=[spec], brain_id=brain)
    limited = spec_for(run_id, "t3")
    limited["context_pack"] = {"allowed_paths": ["README.md"]}
    with pytest.raises(PolicyViolationError, match="README.md"):
        submit(sched, limited)
    assert sched.storage.query_all("SELECT task_id FROM tasks") == []
    sched.set_protected_paths(PID, ["api/migrations/**"])
    with pytest.raises(PolicyViolationError, match="protected_paths"):
        submit(sched, spec_for(own, "t4", "api/**"), brain_id="planner")
    submit(sched, spec_for(own, "t5", "web/**"), brain_id="planner")


def test_a_repeated_submission_still_succeeds_after_its_source_is_gone(sched):
    spec = spec_for(new_run(sched), "t1", "docs/**")
    submit(sched, spec)
    remove_source(sched, "docs")
    assert submit(sched, spec)["task_ids"] == ["t1"]


def test_direct_dispatch_is_limited_and_a_refused_one_leaves_no_run(sched):
    sched.set_default_verification_commands(PID, [{"name": "ok", "cmd": OK, "required": True}])
    sched.create_brain("planner", "planner", [PID])
    sched.set_topology_policy(PID, {"brain_dispatch": {"planner": [WORKER]},
                                    "agent_access": {WORKER: {"directory_permission": "worktree-rw"}}})
    cid = sched.create_conversation(project_id=PID, brain_id="planner")["conversation_id"]

    def send(key):
        return sched.dispatch_conversation_task(cid, agent_id=WORKER, text="Add a page", idempotency_key=key)

    # Such a task declares no scope, so nothing real refuses it here: only where a refusal lands is checked.
    with mock.patch.object(sched, "_source_scope_error", return_value="in no source"):
        with pytest.raises(PolicyViolationError, match="in no source"):
            send("k1")
    assert not sched.storage.query_all("SELECT run_id FROM runs") + sched.storage.query_all("SELECT task_id FROM tasks")
    send("k1")
    assert claim(sched)["task_spec"]["context_pack"]["allowed_paths"] == ["api/**", "web/**", "docs/**"]


# ------------------------------------------------------------------ claims


def test_a_claim_carries_the_sources_of_now_and_the_stored_task_does_not(sched):
    run_id = new_run(sched)
    spec = spec_for(run_id, "t1", "docs/**", "api/**")
    spec["context_pack"] = {"allowed_paths": ["*.md", "api/**"], "forbidden_paths": ["api/secret/**"]}
    submit(sched, spec)
    remove_source(sched, "docs")
    item = claim(sched)
    pack = item["task_spec"]["context_pack"]
    assert item["source_folders"] == ["api", "web"]
    assert pack["allowed_paths"] == ["api/*.md", "web/*.md", "api/**"]
    assert pack["forbidden_paths"][0] == "api/secret/**" and "web/.collab/DECISIONS.md" in pack["forbidden_paths"]
    validate_payload("task-spec.schema.json", item["task_spec"])
    stored = json.loads(sched.storage.query_one("SELECT spec_json FROM tasks WHERE task_id = 't1'")["spec_json"])
    assert stored["context_pack"] == spec["context_pack"]


def test_a_task_whose_source_is_gone_waits_for_a_decision_and_says_why(sched):
    submit(sched, spec_for(new_run(sched), "t1", "docs/**"))
    remove_source(sched, "docs")
    assert sched.claim_tasks(node_id="node", executor_ids=[WORKER], max_items=1) == []
    assert status(sched, "t1") == "NEEDS_DECISION"
    (event,) = [e for e in sched.scan_events(project_id=PID, after_seq=0)[0] if e["event_type"] == "task.needs_decision"]
    assert "removed from this project: docs" in event["summary"] and "api, web" in event["summary"]


def test_a_task_that_only_reads_is_told_the_folders_and_not_limited(sched):
    spec = spec_for(new_run(sched), "t1", "anything/**", sandbox_mode="read-only")
    spec["task_type"] = "RESEARCH"
    submit(sched, spec)
    item = claim(sched)
    assert item["source_folders"] == ["api", "web", "docs"] and "context_pack" not in item["task_spec"]
    assert forge(sched, item, {})["task_status"] == "IN_REVIEW"
    assert sched.accept_and_merge_task(project_id=PID, task_id="t1")["merged"]


def test_a_project_with_one_source_sees_none_of_this(app):
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg(PID))
    submit(sched, spec_for(new_run(sched), "t1", "src/**"))
    item = claim(sched)
    assert "source_folders" not in item and "context_pack" not in item["task_spec"]
    assert "sources" not in sched.get_project_snapshot(PID)
    assert forge(sched, item, {"top.txt": "x\n"})["task_status"] == "IN_REVIEW"
    assert sched.accept_and_merge_task(project_id=PID, task_id="t1")["merged"]


# ------------------------------------------------------------------ the agent's side, through the real Worker


def test_the_agent_is_told_and_a_stray_file_goes_back_to_it_in_words(sched, tmp_path):
    sched.set_topology_policy(PID, {"agent_prompts": {WORKER: "the topology"},
                                    "agent_access": {WORKER: {"directory_permission": "worktree-rw"}}})
    submit(sched, spec_for(new_run(sched), "t1", "api/**"))

    def first(root):
        assert "the topology" in (root / "CLAUDE.local.md").read_text(encoding="utf-8")
        write("api/new.py")(root)
        write("notes.txt")(root)

    report, seen = work(sched, tmp_path, claim(sched), first, lambda root: (root / "notes.txt").unlink())
    assert report["status"] == "SUCCESS", report["summary"]
    assert "`api/`, `web/`, `docs/`" in seen["prompt"] and "cannot be delivered" in seen["prompt"]
    assert "anything in it:\n- `api/AGENTS.md`\n- `web/CLAUDE.md`\n\n### Expected" in seen["prompt"]
    (feedback,) = seen["feedback"]
    assert "Only `api/`, `web/`, `docs/` can be delivered" in feedback and "notes.txt" in feedback
    assert sched.accept_and_merge_task(project_id=PID, task_id="t1")["merged"]
    bare = sched.config.bare_repos_dir / f"{PID}.git"
    assert git(bare, "ls-tree", "--name-only", "agent/integration").split() == ["api", "docs", "web"]


def test_work_left_outside_fails_and_the_retry_continues_with_the_limits(sched, tmp_path):
    submit(sched, spec_for(new_run(sched), "t1", "api/**"))
    report, _ = work(sched, tmp_path, claim(sched), write("notes.txt"), write("api/x.py"), write("api/y.py"))
    assert report["status"] == "FAILED_HYGIENE"
    item = claim(sched)
    pack = item["task_spec"]["context_pack"]
    assert item["attempt_no"] == 2 and pack["allowed_paths"] == ["api/**", "web/**", "docs/**"]
    assert "notes.txt" in pack["followup_prompt"]

    def clean(root):
        (root / "notes.txt").unlink(missing_ok=True)
        write("api/z.py")(root)

    report, seen = work(sched, tmp_path, item, clean)
    assert report["status"] == "SUCCESS", report["summary"]
    assert "## Source Folders" in seen["prompt"]
    assert "Only changes inside `api/`, `web/`, `docs/` can be delivered." in seen["followup"]
    assert sched.accept_and_merge_task(project_id=PID, task_id="t1")["merged"]


def test_a_merge_conflict_is_resolved_inside_the_folders(sched, tmp_path):
    run_id = new_run(sched)
    for task_id, scope in (("t1", "api/a*"), ("t2", "api/a*")):
        spec = spec_for(run_id, task_id, scope)
        spec["scope"]["exclusive"] = False
        submit(sched, spec)
    first, second = claim(sched), claim(sched)
    forge(sched, first, {"api/app.py": "first\n"})
    forge(sched, second, {"api/app.py": "second\n"})
    assert sched.accept_and_merge_task(project_id=PID, task_id="t1")["merged"]
    assert sched.accept_and_merge_task(project_id=PID, task_id="t2")["conflict_files"] == ["api/app.py"]
    sched.reject_and_requeue_task(project_id=PID, task_id="t2", review_feedback="Resolve it")
    item = claim(sched)
    assert item["task_context"]["merge_base_update"] and item["task_spec"]["context_pack"]["allowed_paths"][0] == "api/**"
    report, seen = work(sched, tmp_path, item, write("api/app.py", "both\n"))
    assert report["status"] == "SUCCESS", report["summary"]
    assert "## Source Folders" in seen["prompt"] and "Resolve any conflicts" in seen["prompt"]
    assert sched.accept_and_merge_task(project_id=PID, task_id="t2")["merged"]


def test_a_syncs_conflict_task_is_limited_and_accepted(sched, tmp_path):
    sched.set_default_verification_commands(PID, [{"name": "ok", "cmd": OK, "required": True}])
    sched.set_topology_policy(PID, {"agent_access": {WORKER: {"directory_permission": "worktree-rw"}}})
    sched.register_worker({
        "schema_version": "1.0", "node_id": "node", "host_os": "linux", "reported_at": "2026-12-24T00:00:00Z",
        "executors": [{"agent_id": WORKER, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
                       "capabilities": ["code_edit"], "max_concurrency": 1, "current_load": 0}],
    })
    submit(sched, spec_for(new_run(sched), "t1", "api/**"))
    forge(sched, claim(sched), {"api/app.py": "ours\n"})
    sched.accept_and_merge_task(project_id=PID, task_id="t1")
    seed, bare = sched.config.data_dir / f"seed-{PID}", sched.config.bare_repos_dir / f"{PID}.git"
    (seed / "api/app.py").write_text("theirs\n", encoding="utf-8")
    (seed / "web/more.js").write_text("2\n", encoding="utf-8")
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "S1")
    git(seed, "push", "-q", str(bare), "HEAD:refs/heads/import/s1")
    synced = sched.bring_baseline_in(PID, git(seed, "rev-parse", "HEAD"), kind="several", label="the sources")
    assert synced["outcome"] == "conflict", synced
    sent = sched.dispatch_sync_conflict_task(PID, synced["sync_id"], target_agent=WORKER)
    item = claim(sched)
    assert item["task_spec"]["context_pack"]["allowed_paths"] == ["api/**", "web/**", "docs/**"]
    report, _ = work(sched, tmp_path, item, write("api/app.py", "both\n"))
    assert report["status"] == "SUCCESS", report["summary"]
    assert sched.accept_and_merge_task(project_id=PID, task_id=sent["task_id"])["merged"]


def test_a_follow_up_of_merged_work_is_limited_or_refused_with_the_reason(sched):
    submit(sched, spec_for(new_run(sched), "t1", "docs/**"))
    forge(sched, claim(sched), {"docs/b.md": "b\n"})
    sched.accept_and_merge_task(project_id=PID, task_id="t1")
    child = sched.continue_task_session(project_id=PID, task_id="t1", message="Say more")
    item = claim(sched)
    assert item["task_spec"]["task_id"] == child["task_id"]
    assert item["task_spec"]["context_pack"]["allowed_paths"] == ["api/**", "web/**", "docs/**"]
    sched.cancel_task(project_id=PID, task_id=child["task_id"])
    remove_source(sched, "docs")
    with pytest.raises(PolicyViolationError, match="removed from this project: docs"):
        sched.continue_task_session(project_id=PID, task_id="t1", message="And more")


# ------------------------------------------------------------------ acceptance


STRAY = [{"notes.txt": "x\n"}, {"api/ok.py": "x\n", "other/a.py": "x\n"}, {"apix": "x\n"}]


@pytest.mark.parametrize("files", STRAY)
def test_the_broker_looks_at_the_branch_itself(sched, files):
    submit(sched, spec_for(new_run(sched), "t1", "api/**"))
    before = sched.get_project(PID)["integration_commit"]
    assert forge(sched, claim(sched), files)["task_status"] == "IN_REVIEW"  # the report names no file at all
    with pytest.raises(StateConflictError, match="Reject it.*api, web, docs"):
        sched.accept_and_merge_task(project_id=PID, task_id="t1", scope_override_reason="fine", skip_cross_review=True)
    assert status(sched, "t1") == "IN_REVIEW" and sched.get_project(PID)["integration_commit"] == before
    sched.reject_and_requeue_task(project_id=PID, task_id="t1", review_feedback="Only in api")
    forge(sched, claim(sched), {name: None for name in files if not name.startswith("api/")} | {"api/z.py": "z\n"})
    assert sched.accept_and_merge_task(project_id=PID, task_id="t1")["merged"]


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")
def test_a_link_in_the_place_of_a_folder_is_outside(sched, tmp_path):
    submit(sched, spec_for(new_run(sched), "t1", "docs/**"))
    item = claim(sched)

    def swap(root):
        (root / "docs" / "a.md").unlink()
        (root / "docs").rmdir()
        (root / "docs").symlink_to("api")

    with mock.patch("ma_git.worktree_manager._match_any_glob", side_effect=lambda path, globs: "api/**" in globs):
        report, _ = work(sched, tmp_path, item, swap)  # a Worker whose own check lets it through
    assert report["status"] == "SUCCESS", report["summary"]
    with pytest.raises(StateConflictError, match="outside every code source: 1 .docs."):
        sched.accept_and_merge_task(project_id=PID, task_id="t1")


def test_neither_auto_merge_nor_a_checked_merge_takes_it(sched):
    submit(sched, spec_for(new_run(sched, auto_merge_low_risk=True), "t1", "api/**"))
    assert forge(sched, claim(sched), {"notes.txt": "x\n"})["task_status"] == "IN_REVIEW"
    assert status(sched, "t1") == "IN_REVIEW"
    submit(sched, spec_for(new_run(sched), "t2", "web/**"))
    forge(sched, claim(sched), {"notes.txt": "x\n"})
    sched.set_post_merge_verification(PID, {"commands": [{"name": "ok", "cmd": OK, "required": True}]})
    with pytest.raises(StateConflictError, match="outside every code source"):
        sched.accept_and_merge_task(project_id=PID, task_id="t2")
    assert sched.storage.query_all("SELECT * FROM merge_checks") == []


def test_an_unreadable_branch_is_not_accepted(sched):
    submit(sched, spec_for(new_run(sched), "t1", "api/**"))
    sched.submit_report(make_report(claim(sched), idempotency_key="t1"))
    with pytest.raises(StateConflictError, match="could not be read"):
        sched.accept_and_merge_task(project_id=PID, task_id="t1")


def test_explorations_are_checked_and_so_is_what_continues_one(sched):
    run_id = new_run(sched)
    for task_id in ("e1", "e2"):
        submit(sched, {**spec_for(run_id, task_id, "api/**"), "explore": True})
    stray, good = claim(sched), claim(sched)
    assert good["task_spec"]["context_pack"]["allowed_paths"][0] == "api/**"
    forge(sched, stray, {"notes.txt": "x\n"})
    forge(sched, good, {"api/e.py": "x\n"})
    with pytest.raises(StateConflictError, match="outside every code source"):
        sched.accept_and_merge_task(project_id=PID, task_id="e1")
    assert sched.accept_and_merge_task(project_id=PID, task_id="e2")["exploration"]
    submit(sched, {**spec_for(run_id, "t1", "api/**"), "base_from_task": "e2"})
    forge(sched, claim(sched), {"api/f.py": "x\n"})
    # Had an earlier version accepted a stray file in the exploration, its continuation would carry it.
    with mock.patch.object(sched, "_source_folders", return_value=["web", "docs"]), pytest.raises(StateConflictError, match="api/e.py"):
        sched.accept_and_merge_task(project_id=PID, task_id="t1")
    assert sched.accept_and_merge_task(project_id=PID, task_id="t1")["merged"]


def test_a_cross_review_reads_every_folder_and_changes_none(sched):
    sched.set_cross_review(PID, ["api/**"])
    submit(sched, spec_for(new_run(sched), "t1", "api/**"))
    item = claim(sched)
    forge(sched, item, {"api/n.py": "x\n"})
    head = sched.get_task_report(project_id=PID, task_id="t1")["git"]["head_commit"]
    review = {**spec_for(item["task_spec"]["run_id"], "r1", target_agent="other", sandbox_mode="read-only"),
              "task_type": "REVIEW", "review_of": {"task_id": "t1", "head_commit": head}}
    submit(sched, review)
    (got,) = sched.claim_tasks(node_id="node", executor_ids=["other"], max_items=1)
    assert got["task_spec"]["base_commit"] == head and got["source_folders"] and "context_pack" not in got["task_spec"]


def test_a_sources_own_manifest_counts_as_high_risk():
    git_part = {"changed_files": [{"path": "api/package.json", "change_type": "M"}],
                "diff_stats": {"total_additions": 1, "total_deletions": 0}}
    assert merge_escalation_reasons({"git": git_part}, escalate_lines=400) == []
    assert merge_escalation_reasons({"git": git_part}, escalate_lines=400, folders=["api"])
    decision = evaluate_low_risk_auto_merge(
        run={"auto_merge_low_risk": True}, task_spec={"task_type": "IMPLEMENT"}, folders=["api"],
        report={"status": "SUCCESS", "git": git_part, "hygiene_checks": dict.fromkeys(
            ("path_policy_passed", "secret_scan_passed", "diff_size_passed"), True)})
    assert not decision.eligible and "api/package.json" in decision.reason


# ------------------------------------------------------------------ the planner's snapshot


def test_the_planner_sees_folder_kind_and_branch_and_nothing_else_moves(sched):
    snapshot = sched.get_project_snapshot(PID)
    assert snapshot["sources"][0] == {"folder": "api", "kind": "git_url", "branch": "main"}
    tasks = [{"task_id": f"t{n}", "title": "x" * 60, "target_agent": "a", "status": "ACCEPTED", "attempt_no": 1} for n in range(40)]
    many = [{"folder": f"folder-{n:02d}-{'f' * 14}", "kind": "folder" if n % 2 else "git_dir",
             "branch": None if n % 2 else "b" * 200} for n in range(60)]
    without = build_compact_snapshot({**{k: v for k, v in snapshot.items() if k != "sources"}, "tasks_summary": tasks})
    seen = build_compact_snapshot({**snapshot, "tasks_summary": tasks, "sources": many})
    sources = seen.pop("sources")
    assert seen == without
    assert len(sources["folders"]) == 20 and sources["not_shown"] == 40
    assert len(json.dumps(sources)) < 2600 and "github.com" not in json.dumps(build_compact_snapshot(snapshot))


# ------------------------------------------------------------------ checks per source


def test_each_folder_gets_the_check_its_own_files_name_and_it_runs_there(app, tmp_path):
    here = "[pytest]\n"
    files = {"web app/pytest.ini": here, "文档/pytest.ini": here, "文档/test_x.py": "from here import y\ndef test_x(): assert y\n",
             "文档/here.py": "y = 1\n", "plain/a.txt": "a\n", "js/package.json": '{"scripts": {"test": "vitest"}}'}
    sched = add_project(app, files, ("web app", "文档", "plain", "js"))
    bare, commit = sched.config.bare_repos_dir / f"{PID}.git", sched.get_project(PID)["integration_commit"]
    checks = suggest_source_checks(bare, commit, ["web app", "文档", "plain", "js"])
    assert [(c["folder"], c["source"], c["command"]["name"]) for c in checks] == [
        ("web app", "web app/pytest.ini", "web app: pytest"), ("文档", "文档/pytest.ini", "文档: pytest"),
        ("js", "js/package.json", "js: npm test")]
    sched.set_default_verification_commands(PID, [c["command"] for c in checks])
    spec = spec_for(new_run(sched), "t1", "文档/**")
    spec["verification"]["commands"] = [checks[1]["command"]]
    submit(sched, spec)
    report, _ = work(sched, tmp_path, claim(sched), write("文档/b.md"))
    assert report["status"] == "SUCCESS", report["verification_results"]
    assert "1 passed" in report["verification_results"][0]["output_tail"]


@pytest.mark.slow
def test_setting_the_team_up_takes_the_checks_of_every_source(server):  # noqa: F811
    app, client = server
    sched = add_project(app)
    team = client.post(f"/api/live/projects/{PID}/team", json={"include_mock": True}).json()
    assert team["verification"]["source"] == "api/pytest.ini" and [c["folder"] for c in team["source_checks"]] == ["api", "web"]
    commands = sched.get_project(PID)["config"]["default_verification_commands"]
    assert [(c["name"], c["cwd_relative"]) for c in commands] == [("api: pytest", "api"), ("web: npm test", "web")]
    # A team taken over from another project says the same about this project's own places: the page lists them all.
    add_project(app, pid="second")
    copied = client.post("/api/live/projects/second/team/copy", json={"from_project_id": PID}).json()
    assert copied["copied"]["from_project_id"] == PID and [c["folder"] for c in copied["source_checks"]] == ["api", "web"]


def test_words_kept_for_the_next_attempt_do_not_store_the_claims_narrower_scope(sched):
    """The claim cuts the paths for the Worker only. Storing the request with the operator's words must not store that
    cut too, or a source added later would stay out of reach."""
    run_id = new_run(sched)
    submit(sched, spec_for(run_id, "t1", "api/**"))
    first = claim(sched)
    sched.add_task_note(project_id=PID, task_id="t1", note_id="n", text="Mind the empty name")
    sched.submit_report(make_report(first, idempotency_key="r1", status="FAILED_VERIFICATION"))
    again = claim(sched)
    assert "Mind the empty name" in again["task_spec"]["objective"]["summary"]
    assert again["task_spec"]["context_pack"]["allowed_paths"]
    stored = json.loads(sched.storage.query_one("SELECT spec_json FROM tasks WHERE task_id = 't1'")["spec_json"])
    assert "Mind the empty name" in stored["objective"]["summary"]
    pack = stored.get("context_pack") or {}
    assert not pack.get("allowed_paths") and not pack.get("forbidden_paths")


def test_the_planner_sees_in_which_folder_a_check_runs(sched):
    def command(folder):
        return {"name": f"{folder}: npm test", "cmd": "npm test", "required": True, "timeout_sec": 60, "cwd_relative": folder}

    sched.set_default_verification_commands(PID, [command("api"), command("web")])
    sched.create_brain("planner", "planner", [PID])
    new_run(sched)
    assert sched.get_project_snapshot(PID, brain_id="planner")["checks"]["task_default"] == ["npm test (in api/)", "npm test (in web/)"]
