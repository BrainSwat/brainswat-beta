"""Review instructions and the Brain's post-merge review queue (B103)."""

import contextlib
import shlex
import subprocess
from types import SimpleNamespace

import httpx
import pytest

from helpers import make_report, mock_executor, sample_project_cfg, sample_studio_state, sample_task
from ma_brain.handoff_policy import build_compact_snapshot, compact_event, compact_report
from ma_broker.scheduler import BrokerScheduler, StateConflictError
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, VALID_NETWORK_MODES, WorkerConfig, utc_now_iso
from ma_core.serve_routes._support import _brain_repo_hints
from ma_git.integration_merger import MergeOutcome
from ma_git.task_branches import branch_head
from ma_git.worktree_manager import WorktreeManager
from ma_studio.compiler import compile_agent_prompt
from ma_worker import diagnostics
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.brain_turns import turn_command
from ma_worker.daemon import WorkerDaemon
from ma_worker.discovery import WORKER_CAPABILITIES


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("network_mode", VALID_NETWORK_MODES)
def test_compiled_brain_duties_link_broker_repos_and_stay_static(tmp_path, network_mode):
    config = BrokerConfig(data_dir=tmp_path / "broker", network_mode=network_mode)
    state = sample_studio_state()
    agent = state["inventory"]["agents"][0]
    agent["role"] = "brain"
    canvas = state["canvases"][0]
    projects = state["inventory"]["projects"]
    assert len(projects) >= 2
    for project in projects:
        if not any(card["entity_id"] == project["id"] for card in canvas["cards"]):
            canvas["cards"].append({"kind": "project", "entity_id": project["id"]})
        canvas["edges"].append({"source": agent["id"], "target": project["id"], "permission": "read-only"})

    compiled = compile_agent_prompt(state, agent["id"], brain_repo_hint=_brain_repo_hints(state, config))
    duties = compiled.markdown.split("#### Brain Duties\n", 1)[1].split("\n### ", 1)[0]
    for project in projects:
        project_id = project["project_id"]
        repo = config.bare_repos_dir / f"{project_id}.git"
        assert f"Broker project ID `{project_id}`; review repository: `{repo}`" in duties
    for command in (
        "git fetch <repo> <task-branch>",
        "git diff <base>...FETCH_HEAD",
        "git log --oneline <base>..FETCH_HEAD",
        "git --git-dir <repo> diff <base> <task-branch>",
    ):
        assert f"`{command}`" in duties
    assert "when this path exists on your machine" in duties
    assert "`git --git-dir <repo> diff <merge_commit>^1 <merge_commit>`" in duties  # B107 ③: after cleanup
    # B139: a Claude Code Brain may run only commands starting with these (brain_supervisor's allow list), so the
    # instructions after cleanup start with them too, and say not to wrap them.
    assert "then run `git fetch <repo> <integration-branch>` and `git diff <merge_commit>^1 <merge_commit>`" in duties
    assert "no `-C`, no `cd`, no pipes or `&&`" in duties
    agent["status"]["state"] = "NEEDS_DECISION"
    assert compiled == compile_agent_prompt(state, agent["id"], brain_repo_hint=_brain_repo_hints(state, config))

    # A Brain on another machine: outside local mode the block adds the Git gateway address and its commands.
    assert "Git gateway" not in duties
    config.public_url = "http://broker.example:8443/"
    secret = "s3cret-token-value"
    config.dashboard_token_ref = config.worker_token_ref = config.hmac_secret_ref = f"literal:{secret}"
    remote = compile_agent_prompt(state, agent["id"], brain_repo_hint=_brain_repo_hints(state, config)).markdown
    if network_mode == "local":
        assert remote == compiled.markdown
        return
    remote_duties = remote.split("#### Brain Duties\n", 1)[1].split("\n### ", 1)[0]
    assert remote.replace(remote_duties, "") == compiled.markdown.replace(duties, "")  # only the duties change
    for project in projects:
        project_id = project["project_id"]
        assert (
            f"review repository: `{config.bare_repos_dir / f'{project_id}.git'}`; "
            f"Git gateway: `http://brain@broker.example:8443/git/{project_id}.git`."
        ) in remote
    for command in ("git fetch <gateway> <task-branch>", "git fetch <gateway> <integration-branch>"):
        assert f"`{command}`" in remote
    assert "when this path exists on your machine" in remote
    assert secret not in remote and "a user name" not in remote


@pytest.fixture
def scheduler(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker")
    storage = BrokerStorage(config.db_path)
    try:
        sched = BrokerScheduler(storage, config)
        sched.register_project(sample_project_cfg("demo"))
        sched.create_brain("planner", "Planner", ["demo"])
        yield sched
    finally:
        storage.close()


def create_run(sched, **options):
    return sched.create_or_update_run(project_id="demo", goal="Review after integration", **options)["run_id"]


def claim_task(sched, run_id, task_id, **options):
    spec = sample_task(project_id="demo", run_id=run_id, task_id=task_id, title=task_id, **options)
    sched.submit_task_dag(project_id="demo", run_id=run_id, tasks=[spec])
    claim, = sched.claim_tasks(node_id="node-1", executor_ids=[spec["target_agent"]], max_items=1)
    return claim


def unreviewed_tasks(sched, run_id=None):
    snapshot = sched.get_project_snapshot("demo", run_id=run_id, brain_id="planner")
    return build_compact_snapshot(snapshot).get("auto_merged_unreviewed", [])


@pytest.mark.parametrize("post_merge_check", [False, True])
def test_auto_merge_is_pending_until_the_owning_brain_reviews(scheduler, tmp_path, post_merge_check):
    sched = scheduler
    if post_merge_check:
        sched.set_post_merge_verification("demo", {"include_task_commands": True})
        sched.register_worker({
            "schema_version": "1.0", "node_id": "node-1", "host_os": "windows",
            "reported_at": utc_now_iso(), "executors": [mock_executor()],
        })
    run_id = create_run(sched, brain_id="planner", autonomy="full", auto_merge_low_risk=True)
    claim = claim_task(sched, run_id, "impl", scope_paths=["change.txt"])
    spec = claim["task_spec"]
    bare_repo = sched.config.bare_repos_dir / "demo.git"
    manager = WorktreeManager(tmp_path / "repos", tmp_path / "worktrees")
    worktree, branch = manager.prepare_worktree(
        project_id="demo", remote_url=str(bare_repo), task_id="impl", attempt_no=claim["attempt_no"],
        agent_id=spec["target_agent"], base_commit=spec["base_commit"],
    )
    (worktree / "change.txt").write_text("review this change\n", encoding="utf-8")
    head, pushed = manager.commit_and_push(
        wt_path=worktree, branch=branch, task_id="impl", agent_id=spec["target_agent"], title=spec["title"],
    )
    report = make_report(claim, idempotency_key="impl")
    report["git"].update(base_commit=spec["base_commit"], branch=branch, head_commit=head, pushed=pushed)
    report["git"]["changed_files"] = [{"path": "change.txt", "change_type": "A", "additions": 1, "deletions": 0}]
    report["git"]["diff_stats"].update(files_changed=1, total_additions=1)
    result = sched.submit_report(report)
    if post_merge_check:
        assert unreviewed_tasks(sched) == []
        assert sched.get_project("demo")["integration_commit"] == spec["base_commit"]
        check = sched.storage.query_one("SELECT diag_id FROM merge_checks WHERE task_id = 'impl'")
        sched.record_diagnostic_result(diag_id=check["diag_id"], result={
            "status": "PASSED", "checks": [{"name": "unit-tests", "passed": True, "exit_code": 0}],
        })
    else:
        assert result["auto_merged"] is True

    accepted, = [event for event in sched.list_task_events("impl") if event["event_type"] == "task.accepted"]
    assert compact_event(accepted)["auto_merged_unreviewed"] is True
    assert unreviewed_tasks(sched) == ["impl"]
    # B107 ③: the merge is recorded, and the branch stays until the Brain has reviewed it.
    merge_commit = sched.storage.query_one("SELECT merge_commit FROM tasks WHERE task_id = 'impl'")["merge_commit"]
    assert merge_commit == sched.get_project("demo")["integration_commit"] != spec["base_commit"]
    assert sched.preview_task_branch_cleanup()["demo"] == {"awaiting_brain_review": 1}
    assert sched.reap_task_branches(force=True) == {}

    git = compact_report(sched.get_task_report(project_id="demo", task_id="impl"))["git"]
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()

    def brain_git(*args):
        return subprocess.check_output(["git", *args], cwd=brain_dir, text=True)

    brain_git("init")
    brain_git("fetch", str(bare_repo), git["branch"])
    diff = brain_git("diff", f"{git['base_commit']}...FETCH_HEAD")
    assert "+review this change" in diff
    entry, = brain_git("log", "--oneline", f"{git['base_commit']}..FETCH_HEAD").splitlines()
    assert head.startswith(entry.split()[0])
    assert brain_git("--git-dir", str(bare_repo), "diff", git["base_commit"], git["branch"]) == diff

    assert sched.accept_and_merge_task(project_id="demo", task_id="impl")["already_accepted"]
    with pytest.raises(StateConflictError, match="already accepted from attempt"):
        sched.accept_and_merge_task(project_id="demo", task_id="impl", brain_id="planner", attempt_no=2)
    assert unreviewed_tasks(sched) == ["impl"]

    integration_commit = sched.get_project("demo")["integration_commit"]
    for _ in range(2):
        reviewed = sched.accept_and_merge_task(
            project_id="demo", task_id="impl", brain_id="planner", review_summary="Checked the diff",
        )
        assert reviewed["already_accepted"]
        assert reviewed["integration_commit"] == integration_commit
        assert unreviewed_tasks(sched) == []
    original, review = [event for event in sched.list_task_events("impl") if event["event_type"] == "task.accepted"]
    assert review["payload"]["review_summary"] == "Checked the diff"
    assert "auto_merged_unreviewed" not in compact_event(review)
    assert original == accepted
    assert sched.reap_task_branches(force=True) == {"demo": 1}
    assert branch_head(bare_repo, branch) is None
    assert compact_report(sched.get_task_report(project_id="demo", task_id="impl"))["merge_commit"] == merge_commit
    # The compiled duties' command for a cleaned-up task, run as the Brain would from its own directory.
    after_cleanup = brain_git("--git-dir", str(bare_repo), "diff", f"{merge_commit}^1", merge_commit)
    assert "+review this change" in after_cleanup


def test_review_queue_only_lists_ten_recently_auto_merged_tasks_from_the_selected_run(scheduler, monkeypatch):
    sched = scheduler
    monkeypatch.setattr("ma_broker.scheduling.review.accept_and_merge_branch", lambda **_: MergeOutcome(
        merged=True, integration_commit="merged-head",
    ))
    run_id = create_run(sched, auto_merge_low_risk=True)
    verify = sample_task(project_id="demo", run_id=run_id, task_id="verify", title="verify", sandbox_mode="read-only")
    verify["task_type"] = "VERIFY"
    ids = [f"impl-{n}" for n in range(11)]
    tasks = [verify] + [
        sample_task(project_id="demo", run_id=run_id, task_id=task_id, title=task_id, depends_on=[previous])
        for previous, task_id in zip(["verify", *ids], ids)
    ]
    sched.submit_task_dag(project_id="demo", run_id=run_id, tasks=tasks)
    claim, = sched.claim_tasks(node_id="node-1", executor_ids=[verify["target_agent"]], max_items=1)
    assert sched.submit_report(make_report(claim, idempotency_key="verify"))["auto_merged"]
    assert unreviewed_tasks(sched, run_id) == []

    for task_id in ids:
        claim, = sched.claim_tasks(node_id="node-1", executor_ids=[verify["target_agent"]], max_items=1)
        assert claim["task_spec"]["task_id"] == task_id
        assert sched.submit_report(make_report(claim, idempotency_key=task_id))["auto_merged"]

    other_run = create_run(sched)
    claim = claim_task(sched, other_run, "manual")
    sched.submit_report(make_report(claim, idempotency_key="manual"))
    sched.accept_and_merge_task(project_id="demo", task_id="manual")
    assert unreviewed_tasks(sched, other_run) == []
    assert unreviewed_tasks(sched, run_id) == ids[:0:-1]


# B149: a managed turn gets the code under review from its Worker; what could not be fetched the Brain cannot merge.


def submit_change(sched, tmp_path, run_id, task_id):
    """A task whose branch is really in the bare repository, waiting for review. Returns (base, head)."""
    claim = claim_task(sched, run_id, task_id, scope_paths=[f"{task_id}.txt"])
    spec = claim["task_spec"]
    manager = WorktreeManager(tmp_path / "repos", tmp_path / "worktrees")
    worktree, branch = manager.prepare_worktree(
        project_id="demo", remote_url=str(sched.config.bare_repos_dir / "demo.git"), task_id=task_id,
        attempt_no=claim["attempt_no"], agent_id=spec["target_agent"], base_commit=spec["base_commit"],
    )
    (worktree / f"{task_id}.txt").write_text(f"changed by {task_id}\n", encoding="utf-8")
    head, pushed = manager.commit_and_push(
        wt_path=worktree, branch=branch, task_id=task_id, agent_id=spec["target_agent"], title=spec["title"],
    )
    report = make_report(claim, idempotency_key=task_id)
    report["git"].update(base_commit=spec["base_commit"], branch=branch, head_commit=head, pushed=pushed)
    report["git"]["changed_files"] = [{"path": f"{task_id}.txt", "change_type": "A", "additions": 1, "deletions": 0}]
    report["git"]["diff_stats"].update(files_changed=1, total_additions=1)
    sched.submit_report(report)
    return spec["base_commit"], head


def start_turn(sched, tmp_path, capabilities=WORKER_CAPABILITIES):
    sched.register_worker({
        "schema_version": "1.0", "node_id": "brain-node", "host_os": "windows", "reported_at": utc_now_iso(),
        "worker_capabilities": list(capabilities),
        "executors": [{
            "agent_id": "planner", "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }],
    })
    # Started again after a stop, a planner looks around once, whether or not anything waits for it.
    for enabled in (True, False, True):
        sched.set_brain_managed("planner", enabled=enabled, workdir=str(tmp_path))
    (turn,) = sched.schedule_brain_turns()
    return turn["diag_id"], sched.get_diagnostic(turn["diag_id"])["payload"]


@pytest.mark.parametrize("autonomy", ["semi", "full"])
def test_a_managed_brain_merges_only_code_its_worker_fetched(scheduler, tmp_path, autonomy):
    sched = scheduler
    run_id = create_run(sched, brain_id="planner", autonomy=autonomy)
    base, head = submit_change(sched, tmp_path, run_id, "seen")
    _, unseen = submit_change(sched, tmp_path, run_id, "unseen")
    diag_id, payload = start_turn(sched, tmp_path)
    assert {item["task_id"]: (item["base"], item["head"]) for item in payload["review"]} == {
        "seen": (base, head), "unseen": (base, unseen),
    }
    submit_change(sched, tmp_path, run_id, "late")
    sched.record_brain_turn_progress(diag_id=diag_id, progress={"review_ready": [head]})

    def accept(task_id):
        return sched.accept_and_merge_task(project_id="demo", task_id=task_id, brain_id="planner", review_summary="ok")

    assert accept("seen")["merged"] is True
    refused = accept("unseen")
    assert (refused["merged"], refused["status"]) == (False, "NEEDS_OPERATOR")
    with pytest.raises(StateConflictError, match="after this turn started"):
        accept("late")
    assert sched.accept_and_merge_task(project_id="demo", task_id="unseen", review_summary="read")["merged"] is True


@pytest.mark.anyio
async def test_the_worker_fetches_the_code_and_the_prompt_reads_it(scheduler, tmp_path, monkeypatch):
    sched = scheduler
    run_id = create_run(sched, brain_id="planner", autonomy="semi")
    _, head = submit_change(sched, tmp_path, run_id, "impl")
    _, payload = start_turn(sched, tmp_path)
    # The Worker clones `<broker_url><git_remote_path>`: here a directory instead of the Git gateway.
    for item in payload["review"]:
        item["git_remote_path"] = "/demo.git"
    payload["review"].append({**payload["review"][0], "task_id": "lost", "head": "0" * 40})
    worker = WorkerDaemon(WorkerConfig(
        node_id="brain-node", broker_url=str(sched.config.bare_repos_dir), local_root=tmp_path / "brain worker",
    ), adapters={})
    posts = []

    async def post(client, path, body, **kwargs):
        posts.append((path, body))
        return httpx.Response(200, request=httpx.Request("POST", "http://broker"))

    monkeypatch.setattr(worker, "_post_signed", post)
    monkeypatch.setattr(worker.workspace, "auth_env", lambda: None)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: contextlib.nullcontext())
    prepared, dirs = await worker._prepare_turn_review("diag-1", payload, None)
    assert posts == [("/api/v1/worker/diagnostics/diag-1/progress", {"review_ready": [head]})]
    assert prepared["prompt"].startswith(payload["prompt"]) and "Not available on this machine: lost." in prepared["prompt"]
    (line,) = [line for line in prepared["prompt"].splitlines() if line.startswith("- impl: ")]
    elsewhere = tmp_path / "not a repository"
    elsewhere.mkdir()
    command = line.split("`")[1]
    shown = subprocess.run(shlex.split(command), cwd=elsewhere, capture_output=True, text=True, check=True)
    assert "+changed by impl" in shown.stdout

    claude, _ = turn_command(
        ClaudeCodeCliAdapter("planner", claude_bin="claude"), "claude_code", SimpleNamespace(resume_session_id="", skills_dir=None), "",
        claude_config=tmp_path / "mcp.json", review_dirs=dirs,
    )
    allowed = claude[claude.index("--allowedTools") + 1:claude.index("--disallowedTools")]
    assert f"Bash({command.split(' diff ')[0]} diff:*)" in allowed and "WebSearch" in allowed

    # Fetched but out of reach of the Brain's own sandbox counts as not available, and nothing is reported.
    posts.clear()
    monkeypatch.setattr(diagnostics, "codex_sandbox_reads_commits", lambda *args: False)
    unreadable, _ = await worker._prepare_turn_review(
        "diag-1", {**payload, "cli": "codex"}, CodexCliAdapter("planner", codex_bin="codex"),
    )
    assert "Not available on this machine: impl, lost." in unreadable["prompt"]
    assert posts == []


def test_a_worker_without_the_fetch_keeps_the_old_review(scheduler, tmp_path):
    """During an upgrade the server is newer than its Workers: their Brains must not stop merging."""
    run_id = create_run(scheduler, brain_id="planner", autonomy="semi")
    submit_change(scheduler, tmp_path, run_id, "impl")
    _, payload = start_turn(scheduler, tmp_path, capabilities=())
    assert "review" not in payload
    assert scheduler.accept_and_merge_task(project_id="demo", task_id="impl", brain_id="planner")["merged"] is True


def test_a_turn_names_the_skills_ticked_for_its_planner(scheduler, tmp_path):
    files = {"SKILL.md": b"---\nname: money\ndescription: How money is kept\n---\n"}
    added = scheduler.add_skill("demo", files, {"kind": "folder", "path": "/money"}, ["planner"])
    scheduler.add_skill("demo", {"SKILL.md": files["SKILL.md"].replace(b"money\n", b"other\n", 1)}, {"kind": "folder", "path": "/other"}, [])
    create_run(scheduler, brain_id="planner")
    _, payload = start_turn(scheduler, tmp_path)
    assert payload["skills"] == [{"name": "money", "hash": added["hash"]}]


def test_a_turn_on_an_older_worker_names_no_skills(scheduler, tmp_path):
    create_run(scheduler, brain_id="planner")
    assert "skills" not in start_turn(scheduler, tmp_path, [name for name in WORKER_CAPABILITIES if name != "agent.skills"])[1]
