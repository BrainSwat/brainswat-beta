"""The code copy of a managed Brain turn: what the Worker checks out, what the prompt says, what the Broker refuses."""

import contextlib
import io
import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from helpers import sample_project_cfg, sample_task
from ma_broker.scheduler import StateConflictError
from ma_broker.scheduling.brain_turns import shown_turn_steps
from ma_core.config import WorkerConfig
from ma_core.messages import use_lang
from ma_git import worktree_manager
from ma_worker import diagnostics, env_probe
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.brain_turns import TURN_STEPS_KEPT, TurnTranscript
from ma_worker.daemon import WorkerDaemon
from ma_worker.diagnostics import DiagnosticResult
from ma_worker.env_probe import codex_sandbox_reads_file
from test_b103_brain_review import create_run, start_turn, submit_change
from test_b103_brain_review import scheduler  # noqa: F401


@pytest.fixture
def anyio_backend():
    return "asyncio"


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True,
        capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()


class Rig:
    """A real Broker scheduler and a real Worker workspace, joined without a network; the CLI itself is not started."""

    def __init__(self, sched, tmp_path, monkeypatch):
        self.sched, self.tmp_path = sched, tmp_path
        self.local_root = tmp_path / "brain worker"
        self.adapter = ClaudeCodeCliAdapter("planner", claude_bin="claude")
        self.worker = WorkerDaemon(WorkerConfig(
            node_id="brain-node", broker_url=str(sched.config.bare_repos_dir), local_root=self.local_root,
        ), adapters={"planner": self.adapter})
        self.report_errors = []
        self.ran = []

        async def post(client, path, body, **kwargs):
            if self.report_errors and not body.get("code_ready"):
                raise self.report_errors.pop(0)
            sched.record_brain_turn_progress(diag_id=path.split("/")[-2], progress=body, reporting_node_id="brain-node")
            if self.report_errors:  # The Broker recorded readiness but the response was lost.
                raise self.report_errors.pop(0)
            return httpx.Response(200, request=httpx.Request("POST", "http://broker"))

        async def cli(payload, adapter, *, transcript, review_dirs, **kwargs):
            self.ran.append(SimpleNamespace(prompt=payload["prompt"], payload=payload, dirs=review_dirs))
            transcript.say("done")
            return {"turn_state": "IDLE", "turn_detail": "ok", "session_id": payload["session_id"] or "sess-1",
                    **transcript.fields(finished=True)}

        monkeypatch.setattr(self.worker, "_post_signed", post)
        monkeypatch.setattr(self.worker, "_queue_account_probe", lambda *args, **kwargs: None)
        monkeypatch.setattr(self.worker.workspace, "auth_env", lambda: None)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: contextlib.nullcontext())
        monkeypatch.setattr(diagnostics, "run_brain_turn", cli)

    def copy(self, project_id="demo", brain_id="planner"):
        return self.local_root.resolve() / "brain_code" / brain_id / project_id

    def advance(self, files, project_id="demo"):
        """Merge something into the integration branch; return its new commit."""
        clone = self.tmp_path / f"advance-{time.monotonic_ns()}"
        git(self.tmp_path, "clone", str(self.sched.config.bare_repos_dir / f"{project_id}.git"), str(clone))
        git(clone, "checkout", "-B", "work", "origin/agent/integration")
        for name, text in files.items():
            (clone / name).write_text(text, encoding="utf-8")
        git(clone, "add", "-A")
        git(clone, "commit", "-m", "advance")
        git(clone, "push", "origin", "work:agent/integration")
        commit = git(clone, "rev-parse", "HEAD")
        with self.sched.storage.transaction() as conn:
            conn.execute("UPDATE projects SET integration_commit = ? WHERE project_id = ?", (commit, project_id))
        return commit

    def start(self, **options):
        diag_id, _ = start_turn(self.sched, self.tmp_path, **options)
        return diag_id

    def wake(self, project_id="demo"):
        self.sched.post_operator_message("planner", project_id, "go on")
        (turn,) = self.sched.schedule_brain_turns()
        return turn["diag_id"]

    def payload(self, diag_id):
        return self.sched.get_diagnostic(diag_id)["payload"]

    async def prepare(self, diag_id, **changes):
        """Run the Worker's side of the turn; return what the CLI was started with and the turn's result."""
        payload = {**self.payload(diag_id), **changes}
        for item in payload.get("code") or []:  # a directory instead of the Git gateway
            item["git_remote_path"] = f"/{item['project_id']}.git"
        result = DiagnosticResult()
        assert await self.worker._diag_brain_turn(
            {"diag_id": diag_id, "agent_id": "planner", "payload": payload}, result,
        )
        return self.ran[-1], result.extra

    def finish(self, diag_id, session_id="sess-1", ok=True, **extra):
        self.sched.record_diagnostic_result(diag_id=diag_id, result={
            "status": "PASSED" if ok else "FAILED", "turn_state": "IDLE" if ok else "FAILED", "session_id": session_id,
            **extra,
        })

    async def whole_turn(self, diag_id, session_id="sess-1"):
        ran, extra = await self.prepare(diag_id)
        self.finish(diag_id, **{**extra, "session_id": session_id})
        return ran

    def dispatch(self, run_id, task_id, brain_id="planner", project_id="demo"):
        return self.sched.submit_task_dag(project_id=project_id, run_id=run_id, brain_id=brain_id, tasks=[
            sample_task(project_id=project_id, run_id=run_id, task_id=task_id, title=task_id),
        ])


@pytest.fixture
def rig(scheduler, tmp_path, monkeypatch, request):  # noqa: F811
    if os.name == "nt" and getattr(request, "param", None) == "worker_checkout":
        # Keep the Worker copy accessible independently of the Brain's pytest working directory.
        # Use ordinary mkdir to inherit the checkout's permissions. TemporaryDirectory restricts access.
        tmp_path = Path(__file__).resolve().parents[1] / ".ma-tmp" / uuid4().hex
        tmp_path.mkdir(parents=True)

        def remove_readonly(func, path, exc):
            # Git stores read-only objects on Windows.
            if func is not os.unlink or not isinstance(exc, PermissionError):
                raise exc
            os.chmod(path, stat.S_IWRITE)
            func(path)

        request.addfinalizer(lambda: shutil.rmtree(tmp_path, onexc=remove_readonly))
    scheduler.set_topology_policy("demo", {"brain_dispatch": {"planner": ["local-mock-1"]}})
    return Rig(scheduler, tmp_path, monkeypatch)


@pytest.mark.anyio
@pytest.mark.parametrize("cli", ["claude_code", "agy"])
async def test_a_planning_turn_gets_the_exact_integration_commit_and_may_dispatch(rig, cli):
    commit = rig.advance({"app.py": "print('one')\n"})
    run_id = create_run(rig.sched, brain_id="planner")
    diag_id = rig.start()
    assert "review" not in rig.payload(diag_id) or rig.payload(diag_id)["review"] == []
    with pytest.raises(StateConflictError, match="reply_to_operator"):
        rig.dispatch(run_id, "too-early")
    ran, _ = await rig.prepare(diag_id, cli=cli)
    (line,) = [line for line in ran.prompt.splitlines() if line.startswith("- demo: ")]
    assert f"`{rig.copy().as_posix()}`, branch agent/integration, commit {commit}." in line
    assert git(rig.copy(), "rev-parse", "HEAD^{tree}") == git(rig.copy(), "write-tree")
    assert (rig.copy() / "app.py").read_text(encoding="utf-8") == "print('one')\n"
    git_dir = rig.local_root.resolve() / "repos" / "demo" / ".git"
    if cli == "agy":  # it reads the copy itself: no repository cache, no git command, and it is told so
        assert ran.dirs == (rig.copy(),) and git_dir.as_posix() not in ran.prompt and "--git-dir" not in ran.prompt
        assert "This turn has no terminal" in ran.prompt
        assert "never inside a `.git` directory" in ran.prompt
    else:
        assert ran.dirs == (git_dir,) and f"{git_dir.as_posix()}" in line  # what Claude's allow rules are made from
        assert "no terminal" not in ran.prompt
    assert rig.dispatch(run_id, "impl")["queued_task_ids"] == ["impl"]
    with pytest.raises(ValueError, match="commits this turn was given"):
        rig.sched.record_brain_turn_progress(diag_id=diag_id, progress={"code_ready": {"demo": "0" * 40}})


@pytest.mark.anyio
async def test_agy_reviews_whole_diffs_from_files_written_anew_for_each_turn(rig, monkeypatch):
    sched = rig.sched
    run_id = create_run(sched, brain_id="planner", autonomy="full")
    base, good = submit_change(sched, rig.tmp_path, run_id, "good")
    _, lost = submit_change(sched, rig.tmp_path, run_id, "lost")
    root = rig.local_root.resolve() / "brain_review" / "planner"
    write = rig.worker.workspace.write_review_file

    async def fail_one(project_id, target, base, head, *, deadline):
        # What git leaves at the time limit: no complete file, so none at all.
        return await write(project_id, target, base, head, deadline=0 if head == lost else deadline)

    monkeypatch.setattr(rig.worker.workspace, "write_review_file", fail_one)
    first = rig.start()
    review = rig.payload(first)["review"]
    for item in review:
        item["git_remote_path"] = "/demo.git"
    held = {**review[0], "task_id": "held", "head": base, "with_operator": True}
    ran, _ = await rig.prepare(first, cli="agy", review=[*review, held])
    (file,) = root.iterdir()
    text = file.read_text(encoding="utf-8")
    assert f"commit {good}" in text and "+changed by good\n" in text and f"{base}..{good}" in text
    assert f"- good: `{file.as_posix()}` ({len(text.splitlines())} lines)" in ran.prompt
    assert "Not available on this machine: lost." in ran.prompt and "- held: already passed to the operator" in ran.prompt
    assert "--git-dir" not in ran.prompt and ran.dirs == (rig.copy(), root)
    assert rig.payload(first)["review_ready"] == [good]
    accepted = sched.accept_and_merge_task(project_id="demo", task_id="good", brain_id="planner", review_summary="ok")
    assert accepted["merged"] is True
    rig.finish(first)

    async def reported(diag_id, ready):
        pass

    monkeypatch.setattr(rig.worker, "_report_turn_ready", reported)
    # A task ID cannot lead out of the directory, and nothing of the last turn is left in it.
    odd = [{**review[0], "task_id": name, "head": good, "base": base} for name in ("../../up", "..\\up", "a/b")]
    await rig.worker._prepare_turn("diag", {"brain_id": "planner", "cli": "agy", "review": odd}, None, TurnTranscript())
    assert sorted(path.name for path in root.iterdir()) == ["01-_up.diff", "02-_up.diff", "03-a_b.diff"]

    # Old files that cannot be deleted: nothing is prepared, nothing is given to AGY.
    monkeypatch.setattr(rig.worker.workspace, "clear_review_files", lambda brain_id: False)
    prepared, dirs = await rig.worker._prepare_turn(
        "diag", {"brain_id": "planner", "cli": "agy", "review": odd[:1]}, None, TurnTranscript(),
    )
    assert dirs == () and "Not available on this machine: ../../up." in prepared["prompt"]
    monkeypatch.undo()
    await rig.worker._prepare_turn("diag", {"brain_id": "planner", "cli": "agy"}, None, TurnTranscript())
    assert not root.exists()  # also without a review in the turn


@pytest.mark.anyio
async def test_the_next_turn_restores_the_copy_at_the_new_commit(rig):
    old = rig.advance({"app.py": "one\n", ".gitignore": "*.log\n", "gone.py": "x\n"})
    await rig.whole_turn(rig.start())
    (rig.copy() / "app.py").write_text("edited by somebody\n", encoding="utf-8")
    (rig.copy() / "left.txt").write_text("untracked\n", encoding="utf-8")
    (rig.copy() / "left.log").write_text("ignored\n", encoding="utf-8")
    (rig.copy() / "gone.py").unlink()
    pinned = rig.advance({"new.py": "two\n"})
    diag_id = rig.wake()
    rig.advance({"later.py": "merged while the Worker fetches\n"})
    ran, _ = await rig.prepare(diag_id)
    assert git(rig.copy(), "rev-parse", "HEAD") == pinned
    assert git(rig.copy(), "status", "--porcelain", "--ignored") == ""
    assert (rig.copy() / "app.py").read_text(encoding="utf-8") == "one\n"
    assert not (rig.copy() / "later.py").exists()
    assert f"{old} → {pinned}" in ran.prompt


@pytest.mark.anyio
async def test_a_commit_already_here_is_not_fetched(rig, monkeypatch):
    rig.advance({"app.py": "one\n"})
    await rig.whole_turn(rig.start())
    monkeypatch.setattr(rig.worker.workspace.manager, "ensure_base_repo", lambda *a, **k: pytest.fail("fetched"))
    ran, _ = await rig.prepare(rig.wake())
    assert rig.copy().as_posix() in ran.prompt


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["fetch", "gone", "report", "sandbox", "checkout", "agy-report"])
async def test_without_a_copy_the_turn_runs_and_says_why(rig, monkeypatch, failure):
    rig.advance({"app.py": "one\n"})
    await rig.whole_turn(rig.start())
    assert rig.copy().is_dir()
    run_id = create_run(rig.sched, brain_id="planner")
    rig.advance({"app.py": "two\n"})
    diag_id = rig.wake()
    if failure == "fetch":
        def refuse(*args, **kwargs):
            raise RuntimeError(f"git fetch failed: http://worker:s3cret@broker/x into {rig.copy()}")
        monkeypatch.setattr(rig.worker.workspace.manager, "ensure_base_repo", refuse)
        reason = "git fetch failed: http://broker/x into <copy>"
    elif failure == "gone":
        monkeypatch.setattr("sys.stdout", io.TextIOWrapper(io.BytesIO(), encoding="gbk", errors="strict"))
        monkeypatch.setattr(rig.worker.workspace.manager, "ensure_base_repo", lambda *a, **k: rig.local_root / "repos/demo")
        reason = "is not there after fetching"
    elif failure.endswith("report"):
        rig.report_errors = [httpx.ConnectError("http://worker:s3cret@broker refused"), httpx.ReadTimeout("lost")]
        reason = "the Broker could not be told that the copy is ready (ConnectError)"
    elif failure == "checkout":
        original = worktree_manager._git

        def fail_checkout(repo, *args, **kwargs):
            if "checkout" in args:
                error = "http://worker:s3cret@broker/" + "x" * 280
                return subprocess.CompletedProcess(args, 1, "", error)
            return original(repo, *args, **kwargs)

        monkeypatch.setattr(worktree_manager, "_git", fail_checkout)
        reason = "git checkout failed: http://broker/"
    else:
        rig.worker.adapters["planner"] = CodexCliAdapter("planner", codex_bin="codex")
        monkeypatch.setattr(diagnostics, "codex_sandbox_reads_file", lambda *args: False)
        reason = "Codex's sandbox cannot read the files of the copy"
    ran, extra = await rig.prepare(diag_id, **({"cli": "agy"} if failure == "agy-report" else {}))
    assert not rig.report_errors and rig.payload(diag_id)["code_ready"] == {} and ran.dirs == ()
    assert reason in ran.prompt and "NO code copy" in ran.prompt
    assert rig.copy().as_posix() not in ran.prompt and "s3cret" not in ran.prompt
    assert not rig.copy().exists()
    (step,) = [step for step in extra["turn_steps"] if step.startswith("⚠️ No code copy of demo in this turn: ")]
    assert "s3cret" not in step
    with pytest.raises(StateConflictError, match="No new tasks for project 'demo' in this turn"):
        rig.dispatch(run_id, "impl")


@pytest.mark.anyio
async def test_unconfirmed_clear_stops_the_turn_before_the_cli(rig):
    commit = rig.advance({"app.py": "one\n"})
    diag_id = rig.start()
    payload = rig.payload(diag_id)
    payload["code"][0]["git_remote_path"] = "/demo.git"
    rig.report_errors = [httpx.ReadTimeout("lost") for _ in range(4)]
    result = DiagnosticResult()
    assert not await rig.worker._diag_brain_turn(
        {"diag_id": diag_id, "agent_id": "planner", "payload": payload}, result,
    )
    assert not rig.report_errors and rig.payload(diag_id)["code_ready"] == {"demo": commit}
    assert not rig.ran and not rig.copy().exists()
    assert result.extra["turn_state"] == "FAILED" and "clearing code_ready" in result.extra["turn_detail"]


@pytest.mark.skipif(os.name != "nt", reason="Windows junction")
@pytest.mark.anyio
async def test_deleting_and_refreshing_a_junction_leave_the_other_copy_alone(rig):
    commit = rig.advance({"app.py": "one\n"})
    await rig.whole_turn(rig.start())
    workspace = rig.worker.workspace
    target = rig.copy()
    marker = target / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    link = rig.copy(brain_id="reviewer")
    link.parent.mkdir()

    def junction():
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], check=True)

    junction()
    assert workspace.remove_code_copy("reviewer", "demo") and not os.path.lexists(link)
    assert marker.read_text(encoding="utf-8") == "keep"
    junction()
    await workspace.refresh_code_copy("reviewer", "demo", commit, deadline=time.monotonic() + 60)
    assert marker.read_text(encoding="utf-8") == "keep"
    assert not link.samefile(target) and git(link, "rev-parse", "HEAD") == commit


@pytest.mark.anyio
async def test_a_fetch_that_outlives_its_time_limit_never_brings_the_copy_back(rig, monkeypatch):
    rig.advance({"app.py": "one\n"})
    await rig.whole_turn(rig.start())
    rig.advance({"app.py": "two\n"})
    release, finished = threading.Event(), threading.Event()
    fetch = rig.worker.workspace.manager.ensure_base_repo

    def slow(*args, **kwargs):
        release.wait(30)
        try:
            return fetch(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(rig.worker.workspace.manager, "ensure_base_repo", slow)
    monkeypatch.setattr(diagnostics, "TURN_REVIEW_FETCH_SEC", 0.2)
    try:
        ran, _ = await rig.prepare(rig.wake())
        assert "it was not ready within the time limit" in ran.prompt and not rig.copy().exists()
    finally:
        release.set()
    assert finished.wait(30)
    with rig.worker.workspace._repo_lock("demo"):  # the thread has ended its work on the repository
        assert not rig.copy().exists()


@pytest.mark.anyio
async def test_an_old_copy_that_cannot_be_deleted_is_declared_unusable(rig, monkeypatch):
    rig.advance({"app.py": "one\n"})
    await rig.whole_turn(rig.start())
    monkeypatch.setattr("ma_worker.workspace_git.remove_tree", lambda path: False)
    monkeypatch.setattr(diagnostics, "TURN_REVIEW_FETCH_SEC", 0)
    ran, _ = await rig.prepare(rig.wake())
    assert "an old copy could not be deleted, and its content must not be used" in ran.prompt
    assert rig.copy().as_posix() not in ran.prompt


def test_only_new_tasks_of_the_turn_are_refused(rig):
    sched = rig.sched
    run_id = create_run(sched, brain_id="planner", autonomy="full")
    _, good = submit_change(sched, rig.tmp_path, run_id, "good")
    submit_change(sched, rig.tmp_path, run_id, "poor")
    rig.dispatch(run_id, "impl")  # no managed turn runs: an interactive Brain dispatches as before
    diag_id = rig.start()
    sched.record_brain_turn_progress(diag_id=diag_id, progress={"review_ready": [good], "code_ready": {}})
    with pytest.raises(StateConflictError, match="its current code is not on this machine"):
        rig.dispatch(run_id, "more")
    assert rig.dispatch(run_id, "impl")["queued_task_ids"] == []  # a replay
    accepted = sched.accept_and_merge_task(project_id="demo", task_id="good", brain_id="planner", review_summary="ok")
    assert accepted["merged"] is True
    sched.reject_and_requeue_task(project_id="demo", task_id="poor", brain_id="planner", review_feedback="Add a test")
    sched.retry_failed_task(project_id="demo", task_id="impl", brain_id="planner", feedback="Mind the edge case")
    assert sched.reply_from_brain("planner", "demo", "no code here")["message_id"]
    assert rig.dispatch(run_id, "by-operator", brain_id=None)["queued_task_ids"] == ["by-operator"]
    with sched.storage.transaction() as conn:  # a turn that started before the upgrade
        conn.execute("UPDATE node_diagnostics SET payload_json = json_remove(payload_json, '$.code_ready')"
                     " WHERE diag_id = ?", (diag_id,))
    assert rig.dispatch(run_id, "more")["queued_task_ids"] == ["more"]


@pytest.mark.anyio
async def test_the_prompt_says_which_projects_have_no_code_copy(rig, monkeypatch):
    sched = rig.sched
    sched.register_project(sample_project_cfg("other"))
    sched.register_project(sample_project_cfg("empty"))
    with sched.storage.transaction() as conn:
        conn.execute("UPDATE projects SET integration_commit = NULL WHERE project_id = 'empty'")
        conn.execute("""UPDATE brains SET project_ids_json = '["demo", "other", "empty"]'""")
    first = rig.start()  # a wake-up without events is about all of them
    assert [item["project_id"] for item in rig.payload(first)["code"]] == ["demo", "other"]
    assert "- empty: it has no code yet (no integration commit)." in rig.payload(first)["prompt"]
    rig.finish(first)

    second = rig.wake()
    assert [item["project_id"] for item in rig.payload(second)["code"]] == ["demo"]
    assert "- other, empty: this turn is not about it." in rig.payload(second)["prompt"]
    monkeypatch.setattr(diagnostics, "TURN_REVIEW_FETCH_SEC", 0)
    ran, _ = await rig.prepare(second)
    assert "- demo: NO code copy in this turn: it was not ready within the time limit" in ran.prompt
    rig.finish(second)

    sched.post_operator_message("planner", "demo", "go on")
    old = rig.payload(rig.start(capabilities=()))
    assert "code" not in old and old["code_ready"] == {}
    assert "- demo: the Worker on this machine is too old to prepare code" in old["prompt"]


@pytest.mark.anyio
async def test_the_change_is_told_against_what_the_same_session_got(rig):
    sched = rig.sched
    one = rig.advance({"app.py": "one\n"})
    await rig.whole_turn(rig.start())
    first = sched.create_conversation(project_id="demo", brain_id="planner")["conversation_id"]
    second = sched.create_conversation(project_id="demo", brain_id="planner")["conversation_id"]

    def talk(conversation):
        sched.post_conversation_message(conversation, "go on")
        (turn,) = sched.schedule_brain_turns()
        return turn["diag_id"]

    await rig.whole_turn(talk(first), session_id="sess-first")
    two = rig.advance({"app.py": "two\n"})
    ran = await rig.whole_turn(talk(second), session_id="sess-second")
    assert "→" not in ran.prompt and "out of date" not in ran.prompt  # a fresh session has read nothing
    # The shared copy is at the second commit already; the first conversation last read the first one.
    ran = await rig.whole_turn(talk(first), session_id="sess-first")
    assert f"{one} → {two}" in ran.prompt

    # A turn that failed may not have been read by its session: then nothing is claimed about what it knows.
    rig.advance({"app.py": "three\n"})
    diag_id = talk(second)
    await rig.prepare(diag_id)
    rig.finish(diag_id, session_id="sess-second", ok=False)
    (turn,) = sched.schedule_brain_turns(now_ts=time.time() + 3600)
    ran, _ = await rig.prepare(turn["diag_id"])
    assert "→" not in ran.prompt and "What you read of it earlier in this session may be out of date." in ran.prompt


@pytest.mark.anyio
async def test_copies_outlive_the_stale_worktree_sweep_and_belong_to_one_brain(rig):
    commit = rig.advance({"app.py": "one\n"})
    await rig.whole_turn(rig.start())
    workspace = rig.worker.workspace
    other = await workspace.refresh_code_copy("reviewer", "demo", commit, deadline=time.monotonic() + 60)
    assert workspace.prune_stale_worktrees([], max_age_sec=-1) == []
    (rig.copy() / "app.py").write_text("changed\n", encoding="utf-8")
    assert (other / "app.py").read_text(encoding="utf-8") == "one\n"
    # A project the Brain no longer has: its copy goes at the next turn, another Brain's stays.
    await workspace.refresh_code_copy("planner", "demo", commit, deadline=time.monotonic() + 60)
    await rig.worker._prepare_turn(
        "diag", {"brain_id": "planner", "project_ids": ["other"], "code": []}, rig.adapter, TurnTranscript(),
    )
    assert not rig.copy().exists() and other.is_dir()


def test_the_note_about_a_missing_copy_stays_and_speaks_the_operators_language():
    transcript = TurnTranscript()
    note = diagnostics.msg("brain.code_missing", project="demo", reason=diagnostics.msg("brain.code_timeout"))
    transcript.step(diagnostics.english(note), note)
    for number in range(TURN_STEPS_KEPT + 5):
        transcript.step(f"step {number}")
    fields = transcript.fields(finished=False)
    assert (len(fields["turn_steps"]), fields["turn_step_count"]) == (TURN_STEPS_KEPT, TURN_STEPS_KEPT + 6)
    stored = {"steps": fields["turn_steps"], "count": 1, "messages": fields["turn_step_messages"]}
    with use_lang("zh"):
        shown = shown_turn_steps(stored)
    assert shown["steps"][0] == "⚠️ 本回合没有 demo 的代码副本：在时限内没有准备好"
    assert shown["steps"][-1] == f"step {TURN_STEPS_KEPT + 4}" and "messages" not in shown


def test_file_probe_ignores_cwd_repository(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    git(tmp_path, "init", str(cache))
    file = cache / "app.py"
    file.write_text("one\n", encoding="utf-8")
    # Discovery fails deterministically, even without Windows sandbox account restrictions.
    (tmp_path / ".git").write_text("invalid gitfile\n", encoding="utf-8")

    def run_locally(codex, cwd, argv, timeout, details):
        assert cwd == tmp_path
        return git(cwd, *argv[1:])

    monkeypatch.setattr(env_probe, "_in_codex_read_only_sandbox", run_locally)
    assert codex_sandbox_reads_file("codex", tmp_path, cache / ".git", file)


@pytest.mark.skipif(os.environ.get("MA_TEST_CODEX_SANDBOX", "").strip() != "1",
                    reason="uses the installed Codex CLI's sandbox (no model): set MA_TEST_CODEX_SANDBOX=1 to run")
@pytest.mark.parametrize("rig", ["worker_checkout"], indirect=True)
@pytest.mark.anyio
async def test_the_real_codex_sandbox_reads_a_file_of_the_copy(rig, tmp_path):
    commit = rig.advance({"app.py": "one\n"})
    await rig.whole_turn(rig.start())
    workspace = rig.worker.workspace
    copy = await workspace.refresh_code_copy("planner", "demo", commit, deadline=time.monotonic() + 60)
    workdir = tmp_path / "brain dir"
    workdir.mkdir()
    details = []
    git_dir = rig.local_root.resolve() / "repos" / "demo" / ".git"
    readable = codex_sandbox_reads_file("codex", workdir, git_dir, workspace.a_tracked_file(copy), details=details)
    if not readable:
        env_probe._in_codex_read_only_sandbox("codex", workdir, ["git", "--version"], details=details)
    assert readable, "\n".join(details)
    assert not codex_sandbox_reads_file("codex", workdir, git_dir, copy / "no such file")
