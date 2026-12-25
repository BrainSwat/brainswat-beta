"""Cross-platform Git Smart HTTP Gateway wrapping `git http-backend` with branch write protection."""

from __future__ import annotations

import asyncio
import gzip
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable

from ma_git.commit_text import AUTHOR


class RefPolicyError(PermissionError):
    """Raised when a Worker attempts to push outside `refs/heads/agent/<project_id>/*`."""


@lru_cache(maxsize=1)
def find_git_http_backend() -> Path:
    exec_path = subprocess.check_output(["git", "--exec-path"], text=True, encoding="utf-8", errors="replace").strip()
    base = Path(exec_path)
    for name in ("git-http-backend.exe", "git-http-backend"):
        candidate = base / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"git-http-backend not found under {base}")


def _add_git_libraries(env: dict[str, str], backend: Path) -> None:
    """On Windows, let the program find its DLLs: the small Git the desktop app brings keeps them in <prefix>/bin,
    not beside <prefix>/libexec/git-core."""
    if os.name == "nt":
        env["PATH"] = os.pathsep.join([str(backend.parents[2] / "bin"), env.get("PATH", "")])


@lru_cache(maxsize=1)
def git_version() -> tuple[int, int]:
    """Return the installed git's (major, minor), or (0, 0) if unparseable."""
    out = subprocess.run(["git", "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False).stdout
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _conflict_style() -> str:
    # zdiff3 (git >= 2.35) gives tighter conflict hunks; diff3 is the closest older equivalent.
    return "zdiff3" if git_version() >= (2, 35) else "diff3"


def _set_initial_branch(repo: Path, branch: str) -> None:
    """Point HEAD of a fresh repo at `branch` (portable `git init --initial-branch`, which needs git >= 2.28)."""
    subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "HEAD", f"refs/heads/{branch}"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def configure_cross_platform_git_repo(repo_dir: Path, *, is_bare: bool = False) -> None:
    """Apply mandatory Windows/macOS cross-platform Git settings."""
    settings = [
        ("core.longpaths", "true"),
        ("core.autocrlf", "false"),
        ("merge.conflictstyle", _conflict_style()),
    ]
    if is_bare:
        settings.append(("http.receivepack", "true"))
    for key, val in settings:
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", key, val],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )


def init_bare_repo(
    bare_repos_dir: Path,
    project_id: str,
    *,
    default_branch: str = "main",
    integration_branch: str = "agent/integration",
    seed_initial_commit: bool = True,
) -> Path:
    """Create a bare repo with integration as HEAD and optionally seed the demo branches."""
    bare_repos_dir.mkdir(parents=True, exist_ok=True)
    bare_path = (bare_repos_dir / f"{project_id}.git").resolve()
    # Not `bare_path.exists()`: Windows may leave part of a deleted repository behind, which `git init` completes.
    if not (bare_path / "HEAD").exists():
        subprocess.run(
            ["git", "init", "--bare", str(bare_path)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        _set_initial_branch(bare_path, integration_branch)
    configure_cross_platform_git_repo(bare_path, is_bare=True)

    if seed_initial_commit:
        refs = subprocess.run(
            ["git", "-C", str(bare_path), "show-ref"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if not refs.stdout.strip():
            # Seed a clean initial commit via a temporary working tree
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                tmp_work = Path(tmp) / "seed"
                subprocess.run(
                    ["git", "init", str(tmp_work)],
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                _set_initial_branch(tmp_work, default_branch)
                configure_cross_platform_git_repo(tmp_work, is_bare=False)
                (tmp_work / ".gitattributes").write_text("* text=auto eol=lf\n", encoding="utf-8")
                (tmp_work / "README.md").write_text(f"# {project_id}\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(tmp_work), "add", "."], check=True, capture_output=True)
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(tmp_work),
                        "-c",
                        f"user.name={AUTHOR}",
                        "-c",
                        "user.email=broker@multi-agent.local",
                        "commit",
                        "-m",
                        "chore: initialize project repository",
                    ],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "-C", str(tmp_work), "push", str(bare_path), f"HEAD:refs/heads/{default_branch}"],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "-C", str(tmp_work), "push", str(bare_path), f"HEAD:refs/heads/{integration_branch}"],
                    check=True,
                    capture_output=True,
                )
    return bare_path


ZERO_SHA = "0" * 40


def _is_push_probe(raw_body: bytes, content_encoding: str = "") -> bool:
    """B128: before a push larger than `http.postBuffer` (1 MiB by default) git checks the credential with a
    receive-pack request that is a lone flush packet, then sends the real commands in a second, chunked request.
    The probe names no ref and updates nothing, so it passes; the request that follows is checked as usual."""
    try:
        data = gzip.decompress(raw_body) if "gzip" in content_encoding.lower() and raw_body else raw_body
    except (OSError, EOFError):
        return False
    return data == b"0000"


def extract_receive_pack_refs(raw_body: bytes, content_encoding: str = "") -> list[str]:
    """Parse target refnames from a `git-receive-pack` pkt-line request payload."""
    return [ref for _old, _new, ref in extract_receive_pack_commands(raw_body, content_encoding)]


def extract_receive_pack_commands(raw_body: bytes, content_encoding: str = "") -> list[tuple[str, str, str]]:
    """Parse `(old_sha, new_sha, refname)` commands from a `git-receive-pack` pkt-line request payload."""
    data = raw_body
    if "gzip" in content_encoding.lower() and data:
        data = gzip.decompress(data)

    commands: list[tuple[str, str, str]] = []
    idx = 0
    n = len(data)
    while idx + 4 <= n:
        header = data[idx : idx + 4]
        try:
            pkt_len = int(header.decode("ascii"), 16)
        except ValueError:
            break
        if pkt_len == 0:
            # Flush packet terminates the command section before the packfile starts
            break
        if pkt_len < 4 or idx + pkt_len > n:
            break
        payload = data[idx + 4 : idx + pkt_len]
        idx += pkt_len

        # Strip optional NUL-separated capabilities on first line
        cmd_part = payload.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
        parts = cmd_part.split()
        if len(parts) >= 3:
            commands.append((parts[0], parts[1], parts[2]))
    return commands


def check_worker_ref_policy(
    project_id: str,
    refs: Iterable[str],
    *,
    protected_branches: Iterable[str] = ("main", "master"),
    integration_branch: str = "agent/integration",
    allow_import: bool = False,
) -> None:
    """Enforce that Worker pushes only update `refs/heads/agent/<project_id>/*`.

    With `allow_import`, `refs/heads/import/*` passes this static check too: the Broker's guard then lets a node
    write one only while it runs the import into this project that the operator confirmed (F60).
    """
    allowed_prefix = f"refs/heads/agent/{project_id}/"
    protected_full = {
        *(f"refs/heads/{b.removeprefix('refs/heads/')}" for b in protected_branches),
        f"refs/heads/{integration_branch.removeprefix('refs/heads/')}",
    }

    ref_list = list(refs)
    if not ref_list:
        raise RefPolicyError("Empty or unparseable git-receive-pack ref list rejected by policy")

    for ref in ref_list:
        if ref in protected_full:
            raise RefPolicyError(f"Worker push to protected/integration ref '{ref}' is strictly forbidden")
        if allow_import and ref.startswith("refs/heads/import/"):
            continue
        if not ref.startswith(allowed_prefix):
            raise RefPolicyError(
                f"Worker push ref '{ref}' rejected; must stay under '{allowed_prefix}*'"
            )


OPERATOR_PUSH_PREFIXES = ("refs/heads/import/", "refs/heads/ops/")


def check_operator_ref_policy(refs: Iterable[str]) -> None:
    """Operator pushes only stage code for the Broker to adopt (`import/*`, `ops/*`), never project branches.

    Integration and protected branches move only through Broker operations (merge, import, fast-forward).
    """
    ref_list = list(refs)
    if not ref_list:
        raise RefPolicyError("Empty or unparseable git-receive-pack ref list rejected by policy")
    for ref in ref_list:
        if not ref.startswith(OPERATOR_PUSH_PREFIXES):
            raise RefPolicyError(
                f"Operator push ref '{ref}' rejected; push to refs/heads/import/<branch> or refs/heads/ops/<name>"
            )


def _parse_cgi_response(raw_stdout: bytes) -> tuple[int, dict[str, str], bytes]:
    """Split `git http-backend` CGI output into HTTP status, headers, and body."""
    sep = b"\r\n\r\n"
    idx = raw_stdout.find(sep)
    if idx == -1:
        sep = b"\n\n"
        idx = raw_stdout.find(sep)
    if idx == -1:
        return 500, {"Content-Type": "text/plain"}, raw_stdout

    header_bytes = raw_stdout[:idx]
    body = raw_stdout[idx + len(sep) :]
    status_code = 200
    headers: dict[str, str] = {}
    for line in header_bytes.decode("latin-1").splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k_clean = k.strip()
        v_clean = v.strip()
        if k_clean.lower() == "status":
            m = re.match(r"^(\d{3})", v_clean)
            if m:
                status_code = int(m.group(1))
        else:
            headers[k_clean] = v_clean
    return status_code, headers, body


class GitHttpGateway:
    """Async CGI bridge around `git http-backend` enforcing Worker branch isolation.

    Roles: `worker` pushes its leased task branches, `operator` pushes staging refs, `brain` only reads.
    """

    def __init__(self, bare_repos_dir: Path) -> None:
        self.bare_repos_dir = bare_repos_dir
        self.backend_exe = find_git_http_backend()

    async def handle_request(
        self,
        *,
        project_id: str,
        git_subpath: str,
        method: str,
        query_string: str,
        headers: dict[str, str],
        body: bytes,
        actor_role: str = "worker",
        protected_branches: Iterable[str] = ("main", "master"),
        integration_branch: str = "agent/integration",
        worker_ref_guard: Callable[[list[str]], None] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """Serve one Smart HTTP request.

        `worker_ref_guard`, when given, runs on a Worker push after the namespace checks and raises
        RefPolicyError for refs the caller does not currently own (the Broker checks live leases, B20).
        """
        bare_repo = self.bare_repos_dir / f"{project_id}.git"
        if not bare_repo.is_dir():
            return 404, {"Content-Type": "text/plain"}, b"Project bare repository not found"

        subpath_clean = "/" + git_subpath.lstrip("/")
        is_receive_pack = (
            subpath_clean == "/git-receive-pack"
            or (subpath_clean == "/info/refs" and "service=git-receive-pack" in query_string)
        )

        if actor_role not in ("worker", "operator"):
            # Any other credential reads only (a Brain's token, B103): exactly the two Smart HTTP fetch requests
            # pass, so it gets no push advertisement and no push. An unknown role gets nothing, so a new role
            # never inherits push rights by default.
            is_fetch = (
                (subpath_clean == "/info/refs" and method.upper() == "GET" and query_string == "service=git-upload-pack")
                or (subpath_clean == "/git-upload-pack" and method.upper() == "POST")
            )
            if actor_role != "brain" or not is_fetch:
                return 403, {"Content-Type": "text/plain; charset=utf-8"}, (
                    f"The '{actor_role}' credential is read-only on the Git gateway; pushes are refused".encode("utf-8")
                )

        # Enforce strict branch isolation for Worker credentials on actual push payloads
        if subpath_clean == "/git-receive-pack" and method.upper() == "POST" and not _is_push_probe(
            body, headers.get("content-encoding", ""),
        ):
            try:
                commands = extract_receive_pack_commands(body, headers.get("content-encoding", ""))
                refs = [ref for _old, _new, ref in commands]
                if actor_role == "worker":
                    check_worker_ref_policy(
                        project_id,
                        refs,
                        protected_branches=protected_branches,
                        integration_branch=integration_branch,
                        allow_import=worker_ref_guard is not None,
                    )
                    deleted = [ref for _old, new, ref in commands if new == ZERO_SHA]
                    if deleted:
                        raise RefPolicyError(f"Worker may not delete refs: {', '.join(deleted)}")
                    if worker_ref_guard is not None:
                        worker_ref_guard(refs)
                else:
                    check_operator_ref_policy(refs)
            except RefPolicyError as exc:
                return 403, {"Content-Type": "text/plain; charset=utf-8"}, str(exc).encode("utf-8")

        env = os.environ.copy()
        env.update(
            {
                "GIT_PROJECT_ROOT": str(self.bare_repos_dir.resolve()),
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": f"/{project_id}.git{subpath_clean}",
                "REQUEST_METHOD": method.upper(),
                "QUERY_STRING": query_string,
                "CONTENT_TYPE": headers.get("content-type", ""),
                "CONTENT_LENGTH": str(len(body)),
                "REMOTE_USER": actor_role,
                "REMOTE_ADDR": "127.0.0.1",
            }
        )
        if headers.get("content-encoding"):
            env["HTTP_CONTENT_ENCODING"] = headers["content-encoding"]
        if headers.get("git-protocol"):
            env["HTTP_GIT_PROTOCOL"] = headers["git-protocol"]
        if is_receive_pack:
            env["GIT_HTTP_EXPORT_ALL"] = "1"
        _add_git_libraries(env, self.backend_exe)

        proc = await asyncio.create_subprocess_exec(
            str(self.backend_exe),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await proc.communicate(input=body)
        if proc.returncode != 0 and not stdout:
            return 500, {"Content-Type": "text/plain"}, stderr or b"git-http-backend error"
        return _parse_cgi_response(stdout)
