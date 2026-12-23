"""F62: the `ma-env` file transfer tools, through the MCP server with a fake ssh that runs the far side locally."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sys
import tarfile
from pathlib import Path

import httpx
import pytest

from ma_worker import env_lock, env_mcp, env_transfer
from ma_worker.env_mcp import create_env_mcp_server

AGENT = "agent-a"
# The far side of an SSH Env is a Linux server: the fake runs its sh, tar, find, stat and sha256sum on this machine.
needs_linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the Linux side of the transfer")

FAKE_SSH = """#!{python}
import pathlib, subprocess, sys
log = pathlib.Path({log!r})
n = len(list(log.iterdir()))
stdin = sys.stdin.buffer.read()
(log / f"{{n:03d}}").write_bytes(stdin)
sys.exit(subprocess.run(["sh", "-c", sys.argv[-1]], input=stdin).returncode)
"""


class Lab:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.worktree, self.work_dir, self.outside, self.log = tmp / "wt", tmp / "work dir", tmp / "outside", tmp / "log"
        for path in (self.worktree, self.work_dir, self.outside, self.log):
            path.mkdir()
        self.policy = tmp / "env_policy.json"
        self.audit = tmp / env_transfer.AUDIT_FILE_NAME
        fake = tmp / "ssh"
        fake.write_text(FAKE_SSH.format(python=sys.executable, log=str(self.log)), encoding="utf-8")
        fake.chmod(0o755)
        monkeypatch.setattr(env_mcp, "_resolve_ssh_runner_and_target", lambda env: (str(fake), "fakehost", None))

    def call(self, tool: str, *, env: dict | None = None, worktree: bool = True, **args) -> dict:
        card = {
            "id": "env-1", "name": "Lab", "env_type": "ssh", "host": "lab", "permission": "exec",
            "worker_node_id": "n1", "work_dir": str(self.work_dir), **(env or {}),
        }
        self.policy.write_text(
            json.dumps({"node_id": "n1", "envs": {"env-1": card}, "agent_envs": {AGENT: [card]}}), encoding="utf-8",
        )
        server = create_env_mcp_server(
            self.policy, default_agent_id=AGENT, worktree=self.worktree if worktree else None,
        )
        return asyncio.run(server.call_tool(tool, {"env_id": "env-1", **args})).structured_content

    def ssh_calls(self) -> int:
        return len(list(self.log.iterdir()))

    def sent(self) -> list[str]:
        """Names in the tar archives the Env received."""
        names: list[str] = []
        for path in sorted(self.log.iterdir()):
            if tarfile.is_tarfile(path):
                with tarfile.open(path) as archive:
                    names.extend(archive.getnames())
        return names


@pytest.fixture(autouse=True)
def _clear_ma_agent_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MA_AGENT_ID", raising=False)
    monkeypatch.delenv(env_lock.ENV_LOCK_CONTEXT_VAR, raising=False)


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Lab:
    return Lab(tmp_path, monkeypatch)


def _tree(root: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@needs_linux
def test_upload_and_download_round_trip_keeps_bytes_names_and_exec_bit(lab: Lab):
    files = {"run me.sh": b"#!/bin/sh\r\n\x00\xff", "深/a'b $x.txt": b"", "big.bin": os.urandom(300_000)}
    _tree(lab.worktree / "src", {**files, ".git/config": b"secret"})
    (lab.worktree / "src/run me.sh").chmod(0o755)
    up = lab.call("upload_to_env", local_path="src", remote_path="build/it's here")
    assert up["ok"], up
    assert _files(lab.work_dir / "build/it's here") == files
    assert os.access(lab.work_dir / "build/it's here/run me.sh", os.X_OK)
    assert (up["files_sent"], up["bytes_sent"]) == (3, sum(map(len, files.values())))

    down = lab.call("download_from_env", remote_path="build/it's here", local_dir="results")
    assert down["ok"], down
    assert down["local_path"] == "results/it's here"
    assert _files(lab.worktree / "results/it's here") == files
    assert os.access(lab.worktree / "results/it's here/run me.sh", os.X_OK)
    assert (down["files_received"], down["manifest_sha256"]) == (3, up["manifest_sha256"])


@needs_linux
def test_first_upload_to_a_new_directory_works_when_the_env_reads_stdin_itself(lab: Lab):
    # A real ssh hands stdin straight to the far side; more directory names than a pipe holds must still all be read.
    Path(env_mcp._resolve_ssh_runner_and_target({})[0]).write_text(
        '#!/bin/sh\nfor last; do :; done\nexec sh -c "$last"\n', encoding="utf-8",
    )
    files = {f"{'d' * 200}{n}/{'e' * 200}/f": b"1" for n in range(400)}
    _tree(lab.worktree / "src", files)
    result = lab.call("upload_to_env", local_path="src", remote_path="new")
    assert result["ok"], result
    assert _files(lab.work_dir / "new") == files


@needs_linux
def test_single_file_goes_to_the_named_path_and_back(lab: Lab):
    _tree(lab.worktree, {"a.txt": b"one"})
    assert lab.call("upload_to_env", local_path="a.txt", remote_path="sub/b.txt")["ok"]
    assert _files(lab.work_dir) == {"sub/b.txt": b"one"}
    assert lab.call("download_from_env", remote_path=str(lab.work_dir / "sub/b.txt"), local_dir=".")["ok"]
    assert (lab.worktree / "b.txt").read_bytes() == b"one"


@needs_linux
def test_sync_sends_only_changed_files_and_deletes_only_when_asked(lab: Lab):
    _tree(lab.worktree / "src", {"same": b"1", "pkg/same size": b"new", "added": b"2"})
    _tree(lab.work_dir / "src", {"same": b"1", "pkg/same size": b"old", "left over": b"x", ".git/HEAD": b"h"})
    first = lab.call("sync_dir_to_env", local_dir="src", remote_dir="src")
    assert first["ok"], first
    assert sorted(lab.sent()) == ["added", "pkg/same size"]
    assert (first["files_sent"], first["unchanged"], first["deleted"], first["extra_on_env"]) == (2, 1, 0, 1)
    assert (lab.work_dir / "src/left over").exists()

    second = lab.call("sync_dir_to_env", local_dir="src", remote_dir="src", delete_extra=True)
    assert (second["files_sent"], second["deleted"]) == (0, 1)
    assert sorted(lab.sent()) == ["added", "pkg/same size"]  # nothing sent twice
    assert _files(lab.work_dir / "src") == {"same": b"1", "pkg/same size": b"new", "added": b"2", ".git/HEAD": b"h"}


@needs_linux
@pytest.mark.parametrize("path", ["../outside/key", "{outside}/key", "link_file", "link_dir/key", "tree", "tree2", ".git/config"])
def test_local_paths_stay_inside_the_worktree(lab: Lab, path: str):
    _tree(lab.outside, {"key": b"private"})
    _tree(lab.worktree, {"tree/ok": b"1", "tree2/ok": b"1", ".git/config": b"c"})
    (lab.worktree / "link_file").symlink_to(lab.outside / "key")
    (lab.worktree / "link_dir").symlink_to(lab.outside)
    (lab.worktree / "tree/inner").symlink_to(lab.outside / "key")
    (lab.worktree / "tree2/inner").symlink_to(lab.outside)
    result = lab.call("upload_to_env", local_path=path.format(outside=lab.outside), remote_path="x")
    assert not result["ok"]
    assert any(reason in result["error"] for reason in ("'..'", "resolves outside", "points outside", "inside .git")), result
    assert lab.ssh_calls() == 0


@needs_linux
@pytest.mark.parametrize("path", ["../outside", "{outside}", "{work}-evil/x", "link", "link/new/deep"])
def test_env_paths_stay_under_the_work_directory(lab: Lab, path: str):
    _tree(lab.worktree / "src", {"f": b"1"})
    _tree(lab.outside, {"keep": b"k"})
    (lab.work_dir / "link").symlink_to(lab.outside)
    path = path.format(outside=lab.outside, work=lab.work_dir)
    for tool in ("upload_to_env", "sync_dir_to_env"):
        key = "path" if tool == "upload_to_env" else "dir"
        extra = {} if key == "path" else {"delete_extra": True}
        result = lab.call(tool, **{f"local_{key}": "src", f"remote_{key}": path}, **extra)
        assert not result["ok"] and ("outside" in result["error"] or "'..'" in result["error"]), result
    assert not lab.call("download_from_env", remote_path=f"{path}/keep", local_dir="got")["ok"]
    assert _files(lab.outside) == {"keep": b"k"}
    assert not (lab.worktree / "got").exists()
    if not path.startswith("link"):
        assert lab.ssh_calls() == 0  # refused here, without asking the Env


@needs_linux
def test_upload_does_not_write_through_a_linked_directory_inside_the_destination(lab: Lab):
    _tree(lab.worktree / "src", {"pkg/f": b"1"})
    (lab.work_dir / "src").mkdir()
    (lab.work_dir / "src/pkg").symlink_to(lab.outside)
    result = lab.call("sync_dir_to_env", local_dir="src", remote_dir="src")
    assert not result["ok"] and "symlink" in result["error"]
    assert _files(lab.outside) == {}


@needs_linux
def test_download_stays_in_the_worktree_and_leaves_links_out(lab: Lab):
    _tree(lab.work_dir / "out", {"perf.txt": b"42"})
    (lab.work_dir / "out/link").symlink_to("/etc/hostname")
    (lab.worktree / "away").symlink_to(lab.outside)
    for local_dir in ("../outside", "away", str(lab.outside), ".git/hooks"):
        assert not lab.call("download_from_env", remote_path="out", local_dir=local_dir)["ok"]
    assert lab.ssh_calls() == 0 and _files(lab.outside) == {}
    result = lab.call("download_from_env", remote_path="out", local_dir="perf")
    assert result["ok"] and result["skipped_non_regular"] == 1
    assert _files(lab.worktree / "perf") == {"out/perf.txt": b"42"}


@pytest.mark.parametrize("name", ["../evil", "/evil", "out/../../evil", "other/x", "out/.git/hooks/post-commit"])
def test_download_refuses_unexpected_archive_members(tmp_path: Path, name: str):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        info = tarfile.TarInfo(name)
        info.size = 1
        archive.addfile(info, io.BytesIO(b"x"))
    stream.seek(0)
    staging = tmp_path / "staging"
    staging.mkdir()
    with pytest.raises(env_transfer.TransferError, match="unexpected archive member"):
        env_transfer.read_tar(stream, staging, "out", env_transfer.limits_for({}))
    assert _files(tmp_path) == {}


def test_download_limit_stops_the_stream_before_the_file_is_written(tmp_path: Path):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name in ("out/a", "out/b"):
            archive.addfile(tarfile.TarInfo(name))
    stream.seek(0)
    with pytest.raises(env_transfer.TransferError, match="limit of 1 files"):
        env_transfer.read_tar(stream, tmp_path, "out", env_transfer.Limits(max_files=1, max_bytes=10))
    assert _files(tmp_path) == {"out/a": b""}


@needs_linux
@pytest.mark.parametrize("card", [{"transfer_max_files": 2}, {"transfer_max_mb": 1}])
def test_limits_on_the_card_stop_both_directions(lab: Lab, card: dict):
    files = {"a": b"x" * 600_000, "b": b"x" * 600_000, "c": b"x"}
    _tree(lab.worktree / "src", files)
    _tree(lab.work_dir / "out", files)
    up = lab.call("upload_to_env", env=card, local_path="src", remote_path="src")
    assert not up["ok"] and "limit" in up["error"]
    assert lab.ssh_calls() == 0
    down = lab.call("download_from_env", env=card, remote_path="out", local_dir="got")
    assert not down["ok"] and "limit" in down["error"]
    assert not (lab.worktree / "got").exists()


@pytest.mark.parametrize(("env", "worktree", "reason"), [
    ({"permission": "inspect-only"}, True, "exec permission"),
    ({"permission": None}, True, "exec permission"),
    ({"worker_node_id": "n2"}, True, "never relayed"),
    ({"worker_node_id": ""}, True, "never relayed"),
    ({"work_dir": ""}, True, "no work directory"),
    ({"work_dir": "~/work"}, True, "not an absolute"),
    ({"env_type": "docker"}, True, "supports local and SSH"),
    ({}, False, "not started for a task worktree"),
])
def test_transfer_is_refused_before_anything_moves(lab: Lab, env: dict, worktree: bool, reason: str):
    _tree(lab.worktree / "src", {"f": b"1"})
    for tool, args in (
        ("upload_to_env", {"local_path": "src", "remote_path": "x"}),
        ("sync_dir_to_env", {"local_dir": "src", "remote_dir": "x"}),
        ("download_from_env", {"remote_path": "x", "local_dir": "got"}),
    ):
        result = lab.call(tool, env=env, worktree=worktree, **args)
        assert not result["ok"] and reason in result["error"], result
    assert lab.ssh_calls() == 0


def test_local_env_copies_under_the_same_rules(lab: Lab):
    local = {"env_type": "local", "host": ""}
    _tree(lab.worktree / "src", {"same": b"1", "new": b"2"})
    _tree(lab.work_dir / "src", {"same": b"1", "old": b"3"})
    synced = lab.call("sync_dir_to_env", env=local, local_dir="src", remote_dir="src", delete_extra=True)
    assert (synced["files_sent"], synced["unchanged"], synced["deleted"]) == (1, 1, 1), synced
    assert _files(lab.work_dir) == {"src/same": b"1", "src/new": b"2"}
    assert lab.call("upload_to_env", env=local, local_path="src/new", remote_path="one")["ok"]
    assert lab.call("download_from_env", env=local, remote_path="one", local_dir="got")["ok"]
    assert (lab.worktree / "got/one").read_bytes() == b"2"
    for path in ("../outside/x", str(lab.outside / "x")):
        assert not lab.call("upload_to_env", env=local, local_path="src", remote_path=path)["ok"]
    assert _files(lab.outside) == {}
    assert lab.ssh_calls() == 0


@needs_linux
def test_audit_lines_and_replies_hold_paths_sizes_and_hashes_but_no_contents(lab: Lab):
    from ma_worker.env_log import log_dir_for_policy

    secret = b"TOP-SECRET-LINE"
    _tree(lab.worktree / "src", {"f.txt": secret})
    replies = [
        lab.call("upload_to_env", local_path="src", remote_path="src"),
        lab.call("download_from_env", remote_path="src", local_dir="got"),
        lab.call("upload_to_env", local_path="../x", remote_path="src"),
    ]
    assert secret.decode() not in json.dumps(replies)
    assert not lab.audit.exists()
    log_dir = log_dir_for_policy(lab.policy)
    assert log_dir is not None
    (log_file,) = list(log_dir.glob("*.jsonl"))
    raw = log_file.read_text(encoding="utf-8")
    assert secret.decode() not in raw
    records = [json.loads(line) for line in raw.splitlines()]
    assert len(records) == 6
    up, down, refused = (r for r in records if r["phase"] == "end")
    sha = hashlib.sha256(secret).hexdigest()
    manifest = hashlib.sha256(f"f.txt\0{len(secret)}\0{sha}\n".encode()).hexdigest()
    assert (up["agent_id"], up["op"], up["env_id"], up["local_path"], up["files_sent"], up["bytes_sent"]) == (
        AGENT, "upload", "env-1", "src", 1, len(secret))
    assert up["manifest_sha256"] == down["manifest_sha256"] == manifest
    assert (refused["ok"], refused["agent_id"]) == (False, AGENT)
    assert isinstance(refused["duration_ms"], int)


@needs_linux
def test_a_failure_on_the_env_is_reported_with_its_own_message(lab: Lab):
    missing = lab.call("download_from_env", remote_path="nope", local_dir="got")
    assert not missing["ok"] and "nope" in missing["error"]
    _tree(lab.worktree / "src", {"f": os.urandom(3_000_000)})
    (lab.work_dir / "taken").write_bytes(b"")  # a file where the directory should go: tar never reads the archive
    blocked = lab.call("upload_to_env", local_path="src", remote_path="taken")
    # The Env's own mkdir words it: GNU names the path and says "File exists", newer Ubuntu says "Already exists".
    assert not blocked["ok"] and "exists" in blocked["error"]


def test_worker_launch_argument_sets_the_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from unittest import mock

    from ma_worker.adapters.base import env_mcp_server

    create = mock.Mock()
    monkeypatch.setattr(env_mcp, "create_env_mcp_server", create)
    spec = env_mcp_server(tmp_path / "p.json", agent_id=AGENT, worktree=tmp_path / "wt")
    env_mcp.main(list(spec.args[2:]))
    assert create.call_args.kwargs["worktree"] == tmp_path / "wt"

    # AGY registers `ma-env` globally, without the argument: the worktree arrives in the environment it hands on.
    monkeypatch.setenv(env_transfer.ENV_WORKTREE_VAR, str(tmp_path / "wt2"))
    env_mcp.main(list(env_mcp_server(tmp_path / "p.json").args[2:]))
    assert create.call_args.kwargs["worktree"] == tmp_path / "wt2"


def test_work_directory_and_limits_reach_the_policy_and_the_agents_instructions():
    from ma_core.schemas import load_schema
    from ma_studio.policy_compiler import compile_topology_policy

    fields = {"work_dir": "/srv/work", "transfer_max_files": 5, "transfer_max_mb": 7}
    env = {"id": "env-1", "kind": "env", "name": "Lab", "env_type": "ssh", "host": "lab", "base_prompt": "", **fields}
    agent = {
        "id": AGENT, "kind": "agent", "name": "A", "provider": {"type": "codex"},
        "connector": {"type": "local", "endpoint": "local://a"}, "visibility_depth": "1", "base_prompt": "",
    }
    state = {
        "inventory": {"agents": [agent], "projects": [], "envs": [env]},
        "canvases": [{
            "id": "c1", "name": "Main",
            "cards": [{"entity_id": AGENT, "kind": "agent", "x": 0, "y": 0}, {"entity_id": "env-1", "kind": "env", "x": 0, "y": 0}],
            "edges": [{"id": "e1", "source": AGENT, "target": "env-1", "direction": "outbound", "permission": "exec"}],
        }],
        "active_canvas_id": "c1",
    }
    policy = compile_topology_policy(state, canvas_id="c1")
    (held,) = policy["agent_envs"][AGENT]
    assert {k: held[k] for k in fields} == fields
    assert "Work directory: `/srv/work`" in policy["agent_prompts"][AGENT]
    assert "`sync_dir_to_env`" in policy["agent_prompts"][AGENT]
    assert fields.keys() <= load_schema("topology-studio.schema.json")["$defs"]["EnvEntity"]["properties"].keys()


@needs_linux
def test_a_transfer_waits_for_the_env_lock_and_moves_nothing_while_a_benchmark_holds_it(lab: Lab, monkeypatch):
    """F70: transfers share the Env's lock with commands, so an exclusive benchmark is not disturbed."""
    _tree(lab.worktree, {"src/a.c": b"a"})
    now, asked, granted = [0.0], [], [False]

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/acquire"):
            asked.append(json.loads(request.content)["mode"])
        holder = {"state": "HELD", "mode": "exclusive", "task_id": "bench", "agent_id": "a2", "since": 0}
        return httpx.Response(200, json={"granted": granted[0], "blocked_by": [] if granted[0] else [holder], "held": True})

    async def sleep(seconds: float) -> None:
        now[0] += seconds
        await asyncio.sleep(0)

    client = env_lock.EnvLockClient(
        "http://broker", "t1", "l1", "tok", transport=httpx.MockTransport(answer), sleep=sleep, clock=lambda: now[0],
    )
    monkeypatch.setattr(env_lock, "env_lock_client", lambda *_args: client)

    busy = lab.call("sync_dir_to_env", local_dir="src", remote_dir="src")
    assert (busy["ok"], busy["busy"], busy["op"], lab.ssh_calls()) == (False, True, "sync", 0)
    assert "bench" in busy["error"] and set(asked) == {"shared"}

    granted[0] = True
    assert lab.call("sync_dir_to_env", local_dir="src", remote_dir="src")["files_sent"] == 1
