"""Integration tests for Git Smart HTTP branch protection, Worktree hygiene, and Integration Merger."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

import pytest
import uvicorn
from helpers import sample_project_cfg, sample_task

from ma_broker.scheduler import BrokerScheduler
from ma_broker.server import create_broker_app
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, WorkerConfig
from ma_git.git_http_gateway import (
    RefPolicyError,
    check_worker_ref_policy,
    extract_receive_pack_refs,
    init_bare_repo,
)
from ma_git.integration_merger import accept_and_merge_branch
from ma_git.worktree_manager import WorktreeManager
from ma_worker.brain_provision import install_gateway_credential, provision_brain
from ma_worker.daemon import WorkerDaemon
from ma_worker.workspace_git import GitWorkspace


def _pkt(line: bytes) -> bytes:
    total = len(line) + 4
    return f"{total:04x}".encode("ascii") + line


def test_base_repo_logs_failure_to_discover_an_empty_remotes_head(tmp_path, caplog):
    bare = init_bare_repo(tmp_path / "bare", "empty", seed_initial_commit=False)
    manager = WorktreeManager(tmp_path / "repos", tmp_path / "worktrees")
    clone = manager.ensure_base_repo("empty", str(bare))

    assert manager.ensure_base_repo("empty", str(bare)) == clone
    assert "Could not update origin/HEAD for empty" in caplog.text


@pytest.mark.timing
def test_brain_token_fetches_its_projects_and_never_pushes(tmp_path):
    """B103: a Brain on another machine reads task branches through the gateway with its own token, using the
    credential activation installs; the same credential pushes nowhere and reads no other project."""
    cfg = BrokerConfig(
        host="127.0.0.1", port=0, data_dir=tmp_path / "broker", worker_token_ref="literal:tok-worker",
        hmac_secret_ref="literal:hmac-sec", dashboard_token_ref="literal:tok-dash", allow_loopback_dev=True,
    )
    storage = BrokerStorage(cfg.db_path)
    sched = BrokerScheduler(storage, cfg)
    for project_id in ("gitdemo", "other"):
        sched.register_project(sample_project_cfg(project_id))
    token = sched.create_brain("planner", "Planner", ["gitdemo"])
    server = uvicorn.Server(uvicorn.Config(
        create_broker_app(cfg, storage=storage, scheduler=sched), host="127.0.0.1", port=0, log_level="warning",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        base_url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        clone = tmp_path / "brain_workdir"
        subprocess.run(["git", "init", str(clone)], check=True, capture_output=True)
        # Activation on the Brain's machine stores the token file and, for a Broker on another machine, a git
        # credential in the working directory's repository; for a Broker on this machine it writes none.
        def activate(gateway_url: str) -> tuple[str, str]:
            provisioned = provision_brain(
                cli_type="cursor", broker_url=base_url, scope="project", project_dir=str(clone), brain_id="planner",
                brain_token=token, gateway_url=gateway_url, local_root=tmp_path / "worker",
            )
            assert provisioned.passed, provisioned.checks
            config = (clone / ".git" / "config").read_text(encoding="utf-8")
            assert token not in config
            return config, next(line for line in provisioned.logs if line.startswith("[provision] git:"))

        config, logged = activate(base_url)
        assert "credential" not in config and "no Git credential written" in logged
        config, logged = activate("http://broker.example:8443")
        assert '[credential "http://brain@broker.example:8443"]' in config
        assert "wrote credential.http://brain@broker.example:8443.helper" in logged and "config" in logged
        token_file = tmp_path / "worker" / "brain_tokens" / "planner"
        assert install_gateway_credential(clone, base_url, token_file)[0]  # the same entry for the test server

        # The test session resets every credential helper (B75); a Brain's shell has no such reset.
        home = tmp_path / "home"
        home.mkdir()
        env = {k: v for k, v in os.environ.items() if k != "GIT_CONFIG_PARAMETERS"}
        env.update(HOME=str(home), USERPROFILE=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")

        def git(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True, env=env)

        gateway = f"{base_url.replace('://', '://brain@')}/git/gitdemo.git"  # the form the Brain's duties print
        fetched = git("fetch", gateway, "agent/integration")
        assert fetched.returncode == 0, fetched.stderr
        assert git("log", "--oneline", "FETCH_HEAD").stdout.strip()
        git("checkout", "-q", "FETCH_HEAD")
        for ref in ("refs/heads/import/x", "refs/heads/ops/x", "refs/heads/agent/gitdemo/t-1/codex-a1", "refs/heads/main"):
            pushed = git("push", gateway, f"HEAD:{ref}")
            assert pushed.returncode != 0 and "403" in pushed.stderr, (ref, pushed.stderr)
        # The credential answers for `brain@` only: without a user name the same checkout gets nothing from it,
        # and the operator's own push (the command Studio shows) still goes through.
        assert git("fetch", f"{base_url}/git/gitdemo.git", "agent/integration").returncode != 0
        operator_push = git(
            "-c", "http.extraHeader=Authorization: Bearer tok-dash", "push", f"{base_url}/git/gitdemo.git",
            "HEAD:refs/heads/import/x",
        )
        assert operator_push.returncode == 0, operator_push.stderr
        outside = git("fetch", gateway.replace("gitdemo", "other"), "agent/integration")
        assert outside.returncode != 0 and "403" in outside.stderr
        sched.revoke_brain("planner")
        assert git("fetch", gateway, "agent/integration").returncode != 0
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        storage.close()


def test_a_push_larger_than_the_post_buffer_goes_through_and_is_still_checked(tmp_path):
    """B128: above `http.postBuffer` git first sends a lone flush packet to check the credential; the gateway lets
    it through, and the request with the real commands is checked as before."""
    cfg = BrokerConfig(
        host="127.0.0.1", port=0, data_dir=tmp_path / "broker", worker_token_ref="literal:tok-worker",
        hmac_secret_ref="literal:hmac-sec", dashboard_token_ref="literal:tok-dash", allow_loopback_dev=True,
    )
    storage = BrokerStorage(cfg.db_path)
    sched = BrokerScheduler(storage, cfg)
    sched.register_project(sample_project_cfg("gitdemo"))
    server = uvicorn.Server(uvicorn.Config(
        create_broker_app(cfg, storage=storage, scheduler=sched), host="127.0.0.1", port=0, log_level="warning",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/git/gitdemo.git"
        repo = tmp_path / "big"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "blob.bin").write_bytes(os.urandom(3 * 1024 * 1024))  # incompressible: the pack stays > 1 MiB
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test"]
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "big"], check=True)

        def push(ref: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [*git, "-c", "http.postBuffer=1048576", "-c", "http.extraHeader=Authorization: Bearer tok-dash",
                 "push", url, f"HEAD:{ref}"], capture_output=True, text=True,
            )

        pushed = push("refs/heads/import/main")
        assert pushed.returncode == 0, pushed.stderr
        bare = sched.config.bare_repos_dir / "gitdemo.git"
        head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        assert subprocess.run(["git", "--git-dir", str(bare), "rev-parse", "refs/heads/import/main"],
                              capture_output=True, text=True).stdout.strip() == head
        refused = push("refs/heads/feature/x")  # a new ref: the commands request is checked and refused
        assert refused.returncode != 0 and "403" in refused.stderr, refused.stderr
        # Only a lone flush packet is a probe: a body without commands that carries anything else is refused.
        import urllib.error
        import urllib.request
        sneak = urllib.request.Request(f"{url}/git-receive-pack", data=b"0000PACK", method="POST", headers={
            "Authorization": "Bearer tok-dash", "Content-Type": "application/x-git-receive-pack-request",
        })
        try:
            status = urllib.request.urlopen(sneak, timeout=10).status
        except urllib.error.HTTPError as exc:
            status = exc.code
        assert status == 403
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        storage.close()


class GitGatewayAndWorktreeTests(unittest.TestCase):
    def test_pkt_line_parser_and_branch_policy(self) -> None:
        payload = (
            _pkt(b"0" * 40 + b" " + b"1" * 40 + b" refs/heads/main\x00report-status")
            + b"0000PACK..."
        )
        refs = extract_receive_pack_refs(payload)
        self.assertEqual(refs, ["refs/heads/main"])
        with self.assertRaises(RefPolicyError):
            check_worker_ref_policy("proj1", refs)

        with self.assertRaises(RefPolicyError):
            check_worker_ref_policy("proj1", ["refs/heads/agent/integration"])

        # Valid task branch passes
        check_worker_ref_policy("proj1", ["refs/heads/agent/proj1/t-01/codex-a1"])

    def test_http_push_to_main_blocked_with_403_and_task_branch_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = BrokerConfig(
                host="127.0.0.1",
                port=0,
                data_dir=tmp_path / "broker",
                worker_token_ref="literal:tok-worker",
                hmac_secret_ref="literal:hmac-sec",
                dashboard_token_ref="literal:tok-dash",
                allow_loopback_dev=True,
            )
            storage = BrokerStorage(cfg.db_path)
            sched = BrokerScheduler(storage, cfg)
            sched.register_project(
                {
                    "schema_version": "1.0",
                    "project_id": "gitdemo",
                    "name": "Git Demo",
                    "git": {
                        "bare_repo_url": "http://127.0.0.1/git/gitdemo.git",
                        "protected_branches": ["main", "master"],
                        "integration_branch": "agent/integration",
                    },
                    "guardrails": {
                        "default_task_timeout_sec": 300,
                        "max_retries_per_task": 3,
                        "max_consecutive_failures": 3,
                        "max_total_attempts_per_run": 20,
                        "max_run_duration_sec": 3600,
                    },
                }
            )
            app = create_broker_app(cfg, storage=storage, scheduler=sched)

            # Bind real ephemeral port via socket + uvicorn Server
            import socket

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()

            uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
            server = uvicorn.Server(uv_cfg)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            for _ in range(50):
                if server.started:
                    break
                time.sleep(0.05)

            try:
                git_env = dict(os.environ)  # non-interactive for the whole session (tests/conftest.py, B75)
                remote_url = f"http://worker:tok-worker@127.0.0.1:{port}/git/gitdemo.git"
                clone_dir = tmp_path / "worker_clone"
                subprocess.run(["git", "clone", remote_url, str(clone_dir)], check=True, capture_output=True, env=git_env)
                subprocess.run(["git", "-C", str(clone_dir), "checkout", "main"], check=True, capture_output=True, env=git_env)
                (clone_dir / "file.txt").write_text("hello\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(clone_dir), "add", "."], check=True, capture_output=True, env=git_env)
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(clone_dir),
                        "-c",
                        "user.name=W",
                        "-c",
                        "user.email=w@local",
                        "commit",
                        "-m",
                        "test change",
                    ],
                    check=True,
                    capture_output=True,
                    env=git_env,
                )

                # Attempt push to main -> MUST fail (403)
                push_main = subprocess.run(
                    ["git", "-C", str(clone_dir), "push", "origin", "HEAD:refs/heads/main"],
                    capture_output=True,
                    text=True,
                    env=git_env,
                )
                self.assertNotEqual(push_main.returncode, 0)
                self.assertIn("403", push_main.stderr + push_main.stdout)

                # Attempt push to agent/integration -> MUST fail (403)
                push_int = subprocess.run(
                    ["git", "-C", str(clone_dir), "push", "origin", "HEAD:refs/heads/agent/integration"],
                    capture_output=True,
                    text=True,
                    env=git_env,
                )
                self.assertNotEqual(push_int.returncode, 0)

                def push(refspec: str) -> subprocess.CompletedProcess:
                    return subprocess.run(
                        ["git", "-C", str(clone_dir), "push", "origin", refspec],
                        capture_output=True,
                        text=True,
                        env=git_env,
                    )

                # B20: a task branch nobody holds a lease on -> 403
                unleased = push("HEAD:refs/heads/agent/gitdemo/t-1/codex-a1")
                self.assertNotEqual(unleased.returncode, 0)
                self.assertIn("403", unleased.stderr + unleased.stdout)

                # Lease t-1 to `codex`; its branch agent/gitdemo/t-1/codex-a1 -> MUST succeed!
                run_id = sched.create_or_update_run(project_id="gitdemo", goal="push")["run_id"]
                sched.submit_task_dag(project_id="gitdemo", run_id=run_id, tasks=[
                    sample_task(project_id="gitdemo", run_id=run_id, task_id="t-1", title="t-1", target_agent="codex"),
                ])
                (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["codex"], max_items=1)
                self.assertEqual(claim["branch"], "agent/gitdemo/t-1/codex-a1")
                push_task = push("HEAD:refs/heads/agent/gitdemo/t-1/codex-a1")
                self.assertEqual(push_task.returncode, 0, push_task.stderr)

                # Another attempt's branch and a branch delete stay refused while the lease is live
                self.assertNotEqual(push("HEAD:refs/heads/agent/gitdemo/t-1/codex-a2").returncode, 0)
                self.assertNotEqual(push(":refs/heads/agent/gitdemo/t-1/codex-a1").returncode, 0)

                # After cancel the old attempt can no longer push its own branch
                sched.cancel_task(project_id="gitdemo", task_id="t-1")
                (clone_dir / "file.txt").write_text("after cancel\n", encoding="utf-8")
                subprocess.run(
                    ["git", "-C", str(clone_dir), "-c", "user.name=W", "-c", "user.email=w@local",
                     "commit", "-am", "late change"],
                    check=True, capture_output=True, env=git_env,
                )
                late = push("HEAD:refs/heads/agent/gitdemo/t-1/codex-a1")
                self.assertNotEqual(late.returncode, 0)
                self.assertIn("403", late.stderr + late.stdout)
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                storage.close()

    def test_worker_git_ignores_host_credential_helpers(self) -> None:
        """A host `credential.helper store` must neither replay a stale token nor save the worker's token."""
        # Unlike any other test's: a credential manager on the machine may still hold one for the same port.
        token_ref = f"literal:tok-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = BrokerConfig(
                host="127.0.0.1",
                port=0,
                data_dir=tmp_path / "broker",
                worker_token_ref=token_ref,
                hmac_secret_ref="literal:hmac-sec",
                dashboard_token_ref="literal:tok-dash",
                allow_loopback_dev=True,
            )
            storage = BrokerStorage(cfg.db_path)
            sched = BrokerScheduler(storage, cfg)
            sched.register_project(
                {
                    "schema_version": "1.0",
                    "project_id": "creddemo",
                    "name": "Cred Demo",
                    "git": {
                        "bare_repo_url": "http://127.0.0.1/git/creddemo.git",
                        "protected_branches": ["main", "master"],
                        "integration_branch": "agent/integration",
                    },
                    "guardrails": {
                        "default_task_timeout_sec": 300,
                        "max_retries_per_task": 3,
                        "max_consecutive_failures": 3,
                        "max_total_attempts_per_run": 20,
                        "max_run_duration_sec": 3600,
                    },
                }
            )
            app = create_broker_app(cfg, storage=storage, scheduler=sched)
            import socket

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            for _ in range(50):
                if server.started:
                    break
                time.sleep(0.05)

            # The host user's git setup: a `store` helper holding a stale token for this very host:port.
            home = tmp_path / "home"
            home.mkdir()
            (home / ".gitconfig").write_text("[credential]\n\thelper = store\n", encoding="utf-8")
            creds = home / ".git-credentials"
            creds.write_text(f"http://worker:stale-token@127.0.0.1%3a{port}\n", encoding="utf-8")
            host_env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "USERPROFILE": str(home)}
            try:
                with mock.patch.dict(os.environ, host_env):
                    os.environ.pop("GIT_CONFIG_PARAMETERS", None)  # undo the test-session reset from conftest
                    daemon = WorkerDaemon(
                        WorkerConfig(local_root=tmp_path / "worker", worker_token_ref=token_ref),
                        adapters={},
                    )
                    git_env = daemon._git_auth_env()
                    remote = f"http://127.0.0.1:{port}/git/creddemo.git"
                    # Sanity: with the host's helpers in play, the stale token is what git sends.
                    plain = subprocess.run(
                        ["git", "clone", remote, str(tmp_path / "plain")],
                        capture_output=True, text=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                    )
                    self.assertNotEqual(plain.returncode, 0, "the stale stored token should be rejected")
                    creds.write_text(f"http://worker:stale-token@127.0.0.1%3a{port}\n", encoding="utf-8")

                    res = subprocess.run(
                        ["git", "clone", remote, str(tmp_path / "wc")], capture_output=True, text=True, env=git_env
                    )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(
                    creds.read_text(encoding="utf-8"),
                    f"http://worker:stale-token@127.0.0.1%3a{port}\n",
                    "the worker's token must not be saved into the user's credential store",
                )
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                storage.close()

    def test_worktree_cleanup_matches_exact_task_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mgr = WorktreeManager(tmp_path / "repos", tmp_path / "wt")
            project_id = "on1204-f7"
            task_id = "on1204-f7-ui-inventory"
            first = mgr.short_worktree_path(project_id, task_id, 1)
            retry = mgr.short_worktree_path(project_id, task_id, 12)
            other_task = mgr.short_worktree_path(project_id, f"{task_id}-b", 1)
            other_project = mgr.short_worktree_path(f"{project_id}-b", task_id, 1)
            self.assertNotEqual(first, other_task)
            self.assertNotEqual(first, other_project)
            self.assertRegex(first.name, r"^on1204-f-on1204-f7-ui-inv\.[0-9a-f]{8}-a1$")

            legacy = first.with_name("on1204-f-on1204-f7-ui-inv-a1")
            malformed = first.with_name(f"{first.name}-backup")
            for path in (first, retry, other_task, other_project, legacy, malformed):
                path.mkdir()

            self.assertEqual(mgr.cleanup_task_worktrees(project_id, task_id), 2)
            self.assertEqual(set(mgr.worktrees_dir.iterdir()), {other_task, other_project, legacy, malformed})

    def test_worktree_cleanup_excludes_failed_removal_from_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mgr = WorktreeManager(tmp_path / "repos", tmp_path / "wt")
            blocked = mgr.short_worktree_path("project", "task", 1)
            removable = mgr.short_worktree_path("project", "task", 2)
            # With a hyphen before the digest, this could be a legacy name for a longer task ID.
            legacy = removable.with_name(removable.name.replace(".", "-"))
            blocked.mkdir()
            removable.mkdir()
            legacy.mkdir()

            rmtree = shutil.rmtree

            def remove(path: Path, *, ignore_errors: bool) -> None:
                if path != blocked:
                    rmtree(path, ignore_errors=ignore_errors)
                elif not ignore_errors:
                    raise PermissionError(path)

            with (
                mock.patch("ma_git.worktree_manager.shutil.rmtree", side_effect=remove),
                mock.patch("ma_git.worktree_manager.time.sleep"),
            ):
                self.assertEqual(mgr.cleanup_task_worktrees("project", "task"), 1)
            self.assertTrue(blocked.is_dir())
            self.assertFalse(removable.exists())
            self.assertTrue(legacy.is_dir())

    def test_worktree_hygiene_and_integration_merge_conflict_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bare_dir = init_bare_repo(tmp_path / "bare", "mergetest")
            base_sha = subprocess.check_output(
                ["git", "-C", str(bare_dir), "rev-parse", "refs/heads/agent/integration"],
                text=True,
            ).strip()

            mgr = WorktreeManager(tmp_path / "repos", tmp_path / "wt")

            # Task 1 edits shared.txt and forbids .collab/ARCHITECTURE.md
            wt1, br1 = mgr.prepare_worktree(
                project_id="mergetest",
                remote_url=str(bare_dir),
                task_id="t-1",
                attempt_no=1,
                agent_id="codex",
                base_commit=base_sha,
            )
            (wt1 / "shared.txt").write_text("branch 1 line\n", encoding="utf-8")
            hyg1 = mgr.run_hygiene_checks(wt_path=wt1, base_commit=base_sha, allowed_paths=["shared.txt"])
            self.assertTrue(hyg1.all_passed)
            mgr.commit_and_push(wt_path=wt1, branch=br1, task_id="t-1", agent_id="codex", title="T1")

            # Task 2 also edits shared.txt from the same base_sha + tries touching forbidden secret
            wt2, br2 = mgr.prepare_worktree(
                project_id="mergetest",
                remote_url=str(bare_dir),
                task_id="t-2",
                attempt_no=1,
                agent_id="agy",
                base_commit=base_sha,
            )
            (wt2 / ".collab").mkdir(parents=True, exist_ok=True)
            (wt2 / ".collab/ARCHITECTURE.md").write_text("unauthorized edit\n", encoding="utf-8")
            api_key = "sk-ant-" + "1234567890abcdef1234"
            leak_file = wt2 / "leak é.py"
            leak_file.write_text(f"\nAPI_KEY = {api_key!r}\n", encoding="utf-8")
            hyg_bad = mgr.run_hygiene_checks(
                wt_path=wt2, base_commit=base_sha, max_file_bytes=30, max_diff_lines=1,
            )
            self.assertFalse(hyg_bad.path_policy_passed)
            self.assertFalse(hyg_bad.secret_scan_passed)
            self.assertFalse(hyg_bad.diff_size_passed)
            findings = GitWorkspace.hygiene_report(hyg_bad)["findings"]
            self.assertIn({"path": ".collab/ARCHITECTURE.md", "reason": "forbidden_path"}, findings)
            self.assertIn(
                {"path": leak_file.name, "size_bytes": leak_file.stat().st_size, "limit_bytes": 30},
                findings,
            )
            self.assertIn({"path": leak_file.name, "line": 2, "rule": "anthropic_api_key"}, findings)
            self.assertEqual(hyg_bad.secret_findings_count, 1)
            self.assertIn({"total_additions": 3, "total_deletions": 0, "limit_lines": 1}, findings)
            self.assertNotIn(api_key, str(findings))

            # Reset forbidden/secret files and create real conflicting edit
            (wt2 / ".collab/ARCHITECTURE.md").unlink()
            leak_file.unlink()
            (wt2 / "shared.txt").write_text("branch 2 conflicting line\n", encoding="utf-8")
            mgr.commit_and_push(wt_path=wt2, branch=br2, task_id="t-2", agent_id="agy", title="T2")

            # Merge T1 -> succeeds cleanly
            res1 = accept_and_merge_branch(
                remote_clones_dir=tmp_path / "clones",
                bare_repo_path=bare_dir,
                project_id="mergetest",
                task_branch=br1,
                task_id="t-1",
                agent_id="codex",
                title="T1",
            )
            self.assertTrue(res1.merged)
            self.assertIsNotNone(res1.integration_commit)

            # Merge T2 -> conflict detected & cleanly aborted
            res2 = accept_and_merge_branch(
                remote_clones_dir=tmp_path / "clones",
                bare_repo_path=bare_dir,
                project_id="mergetest",
                task_branch=br2,
                task_id="t-2",
                agent_id="agy",
                title="T2",
            )
            self.assertFalse(res2.merged)
            self.assertIn("shared.txt", res2.conflict_files)

            mgr.cleanup_worktree("mergetest", wt1)
            mgr.cleanup_worktree("mergetest", wt2)


if __name__ == "__main__":
    unittest.main()
