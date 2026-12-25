"""F62: move files between a task worktree and an Env's declared work directory (`ma-env` transfer tools).

The `ma-env` tool process runs outside the executor's sandbox, so it does the transfer with the user's existing SSH
setup (the same runner `exec_on_env` resolves, Windows `ssh.exe` included) and no key ever enters the sandbox.

Rules:
- local side: only paths inside the task worktree the Worker launched this server for (symlinks resolved, `..` and
  `.git` refused);
- Env side: only under the card's `work_dir`, with symlinks resolved on the Env (an agent with `exec` can still run any
  command there, so this keeps transfers where the operator expects them; it is not a sandbox);
- the agent must hold `exec` on the Env, and the Env must be hosted by this Worker: files never pass through the
  Broker (invariant 4);
- every call is bounded by a file count and a byte total, adjustable on the Env card;
- the audit line records paths, counts, sizes and hashes, never file contents.

SSH transfers stream a tar archive that Python builds or reads (`tarfile`), so no local `tar` binary is needed;
the remote side needs POSIX `sh`, `tar`, `find`, `stat`, `sha256sum` and `xargs` (GNU or BusyBox).
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, Any

from ma_core.security import redact_secrets
from ma_worker.env_log import write_env_log

DEFAULT_MAX_FILES = 20000
DEFAULT_MAX_MB = 512
DEFAULT_TIMEOUT_SEC = 600
# Codex waits up to `tool_timeout_sec` (900) for an MCP tool; stay below it.
MAX_TIMEOUT_SEC = 840
# The task worktree for a `ma-env` its CLI starts from a global registration (AGY hands its environment on to it);
# CLIs that take `ma-env` per task get `--worktree` instead.
ENV_WORKTREE_VAR = "MA_ENV_WORKTREE"
AUDIT_FILE_NAME = "env-transfer-audit.jsonl"
SSH_ENV_TYPES = ("ssh", "tailscale", "cloud_sandbox")
_MANIFEST_OUTPUT_CAP = 64 * 1024 * 1024
_STDERR_CAP = 16 * 1024


class TransferError(Exception):
    """A transfer was refused or failed; the message is meant for the agent."""


@dataclass(frozen=True)
class FileEntry:
    rel: str  # POSIX path relative to the transferred root
    path: Path  # where to read it on this machine
    size: int
    sha256: str
    executable: bool


@dataclass(frozen=True)
class Limits:
    max_files: int
    max_bytes: int

    def check(self, files: int, total: int) -> None:
        if files > self.max_files:
            raise TransferError(
                f"Transfer exceeds the Env's limit of {self.max_files} files per call; transfer a smaller directory "
                "or raise the limit on the Env card"
            )
        if total > self.max_bytes:
            raise TransferError(
                f"Transfer exceeds the Env's limit of {self.max_bytes // (1024 * 1024)} MB per call; transfer less "
                "or raise the limit on the Env card"
            )


def _positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def limits_for(env: dict[str, Any]) -> Limits:
    return Limits(
        max_files=_positive_int(env.get("transfer_max_files"), DEFAULT_MAX_FILES),
        max_bytes=_positive_int(env.get("transfer_max_mb"), DEFAULT_MAX_MB) * 1024 * 1024,
    )


def manifest_sha256(entries: list[tuple[str, int, str]]) -> str:
    digest = hashlib.sha256()
    for rel, size, sha in sorted(entries):
        digest.update(f"{rel}\0{size}\0{sha}\n".encode("utf-8", errors="surrogateescape"))
    return digest.hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inside(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def _in_git_dir(parts: tuple[str, ...]) -> bool:
    return any(part.lower() == ".git" for part in parts)  # Windows and macOS ignore case


# --- path confinement ----------------------------------------------------------------------------------------------


def confine_local(root: Path, raw: str, *, what: str = "path", forbid_git: bool = True) -> Path:
    """Resolve `raw` (relative to `root`, or absolute inside it) and refuse anything that lands outside `root`."""
    text = (raw or "").strip()
    if not text:
        raise TransferError(f"The {what} is empty")
    pure = Path(text)
    if ".." in pure.parts:
        raise TransferError(f"The {what} '{text}' contains '..'; give a path inside the task worktree")
    root_r = root.resolve()
    resolved = (pure if pure.is_absolute() else root_r / pure).resolve()
    if not _inside(resolved, root_r):
        raise TransferError(f"The {what} '{text}' resolves outside {root_r} (symlinks are followed)")
    if forbid_git and _in_git_dir(resolved.relative_to(root_r).parts):
        raise TransferError(f"The {what} '{text}' is inside .git, which transfer tools do not touch")
    return resolved


def confine_remote(work_dir: str, raw: str) -> str:
    """The absolute POSIX path for `raw` under `work_dir` (relative paths are taken from `work_dir`)."""
    base = (work_dir or "").strip()
    if not base.startswith("/"):
        raise TransferError(
            f"The Env's work directory '{base}' is not an absolute POSIX path (such as /home/me/work); fix it on the Env card"
        )
    base = posixpath.normpath(base)
    text = (raw or "").strip() or "."
    if ".." in PurePosixPath(text).parts:
        raise TransferError(f"The Env path '{text}' contains '..'; give a path under the work directory {base}")
    full = posixpath.normpath(text if text.startswith("/") else posixpath.join(base, text))
    if full != base and not full.startswith(base.rstrip("/") + "/"):
        raise TransferError(f"The Env path '{text}' is outside the Env's work directory {base}")
    return full


# --- local trees ---------------------------------------------------------------------------------------------------


def scan_tree(
    src: Path, confine_root: Path, *, limits: Limits | None, skip_escaping_links: bool = False,
    skipped: list[str] | None = None,
) -> list[FileEntry]:
    """Files under `src` (or `src` itself), leaving out `.git`.

    A symlink that resolves outside `confine_root` is refused; one to a file inside is read as that file. Linked
    directories and special files are left out and named in `skipped`.
    """
    root_r = confine_root.resolve()
    entries: list[FileEntry] = []
    total = 0
    left_out = skipped if skipped is not None else []

    def add(path: Path, rel: str) -> None:
        nonlocal total
        real = path
        if path.is_symlink():
            real = path.resolve()
            if _inside(real, root_r):
                if _in_git_dir(real.relative_to(root_r).parts):
                    raise TransferError(f"'{rel}' is a symlink into .git; transfer refused")
            else:
                if skip_escaping_links:
                    return
                raise TransferError(f"'{rel}' is a symlink that points outside {root_r}; transfer refused")
        if not real.is_file():
            left_out.append(rel)
            return
        stat = real.stat()
        total += stat.st_size
        if limits is not None:
            limits.check(len(entries) + 1, total)
        entries.append(FileEntry(rel, real, stat.st_size, _sha256_file(real), bool(stat.st_mode & 0o111)))

    if not src.is_dir():
        add(src, src.name)
        return entries
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d.lower() != ".git")
        for name in list(dirnames):
            link = here / name
            if link.is_symlink():
                dirnames.remove(name)  # never descend into linked directories
                if not _inside(link.resolve(), root_r) and not skip_escaping_links:
                    raise TransferError(
                        f"'{link.relative_to(src).as_posix()}' is a symlink that points outside {root_r}; transfer refused"
                    )
                left_out.append(link.relative_to(src).as_posix())
        for name in sorted(filenames):
            if name.lower() == ".git":
                continue
            path = here / name
            add(path, path.relative_to(src).as_posix())
    return entries


def write_entries(entries: list[FileEntry], dest: Path, confine_root: Path, *, forbid_git: bool) -> None:
    """Copy entries into `dest/<rel>`, checking every target stays inside `confine_root` after symlinks resolve."""
    root_r = confine_root.resolve()
    for entry in entries:
        target = dest / Path(*PurePosixPath(entry.rel).parts)
        resolved = target.parent.resolve() / target.name
        if target.is_symlink():
            resolved = target.resolve()
        if not _inside(resolved, root_r):
            raise TransferError(f"'{entry.rel}' would be written outside {root_r}; transfer refused")
        if forbid_git and _in_git_dir(resolved.relative_to(root_r).parts):
            raise TransferError(f"'{entry.rel}' would be written inside .git; transfer refused")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(entry.path, resolved)
        if entry.executable and os.name != "nt":
            resolved.chmod(resolved.stat().st_mode | 0o111)


def write_tar(stream: IO[bytes], entries: list[FileEntry]) -> None:
    with tarfile.open(fileobj=stream, mode="w|", format=tarfile.PAX_FORMAT) as archive:
        for entry in entries:
            info = tarfile.TarInfo(entry.rel)
            info.size = entry.size
            info.mode = 0o755 if entry.executable else 0o644
            info.mtime = int(time.time())
            with entry.path.open("rb") as fh:
                archive.addfile(info, fh)


def read_tar(stream: IO[bytes], dest: Path, top: str, limits: Limits) -> tuple[int, int, int]:
    """Extract regular files and directories under `top/` into `dest`; returns (files, bytes, skipped members)."""
    files = total = skipped = 0
    root = dest.resolve()
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            name = posixpath.normpath(member.name)
            parts = PurePosixPath(name).parts
            if name.startswith("/") or ".." in parts or not parts or parts[0] != top or _in_git_dir(parts):
                raise TransferError(f"The Env sent an unexpected archive member '{member.name}'; download refused")
            if member.isdir():
                continue
            if not member.isfile():
                skipped += 1  # symlinks, devices and the like are not downloaded
                continue
            files += 1
            total += member.size
            limits.check(files, total)
            target = root / Path(*parts)
            if not _inside(target.resolve(), root):  # a name that only Windows reads as a path, such as `a\\..\\..\\b`
                raise TransferError(f"The Env sent an unexpected archive member '{member.name}'; download refused")
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            assert source is not None
            with target.open("wb") as out:
                shutil.copyfileobj(source, out)
            if member.mode & 0o111 and os.name != "nt":
                target.chmod(0o755)
    return files, total, skipped


# --- the SSH runner --------------------------------------------------------------------------------------------------


def ssh_argv_for(env: dict[str, Any]) -> list[str]:
    """`ssh ... <target>` for the Env, resolved exactly as `exec_on_env` does (Windows `ssh.exe` from WSL included)."""
    from ma_worker.env_mcp import _resolve_ssh_runner_and_target

    ssh_exe, target, port = _resolve_ssh_runner_and_target(env)
    if not ssh_exe:
        raise TransferError("Worker host has no `ssh` binary in PATH")
    if not target:
        raise TransferError("Env has no host / SSH alias configured")
    argv = [
        ssh_exe, "-T",
        "-o", "BatchMode=yes",
        "-o", "GSSAPIAuthentication=no",
        "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new",
    ]
    if port:
        argv.extend(["-p", str(port)])
    argv.append(target)
    return argv


class SshRunner:
    """Runs one remote command per call with binary stdin/stdout, draining stderr on a thread, bounded by a deadline."""

    def __init__(self, argv: list[str], deadline: float) -> None:
        self.argv = argv
        self.deadline = deadline

    def run(
        self,
        script: str,
        *,
        feed: Callable[[IO[bytes]], Any] | None = None,
        consume: Callable[[IO[bytes]], Any] | None = None,
    ) -> Any:
        """Run a POSIX `sh` script on the Env. Returns what `consume` returns, or the collected stdout bytes."""
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TransferError("Transfer timed out")
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            # Through `sh`, whatever the account's login shell is.
            [*self.argv, f"sh -c {shlex.quote(script)}"],
            stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
        stdout_buf, stderr_buf = bytearray(), bytearray()
        timed_out, too_large = threading.Event(), threading.Event()

        def drain_stderr() -> None:
            for chunk in iter(lambda: proc.stderr.read1(65536), b""):
                stderr_buf.extend(chunk)
                del stderr_buf[:-_STDERR_CAP]

        def drain_stdout() -> None:
            for chunk in iter(lambda: proc.stdout.read1(65536), b""):
                stdout_buf.extend(chunk)
                if len(stdout_buf) > _MANIFEST_OUTPUT_CAP:
                    too_large.set()
                    proc.kill()
                    return

        def on_timeout() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(remaining, on_timeout)
        timer.daemon = True
        threads = [threading.Thread(target=drain_stderr, daemon=True)]
        if consume is None:
            threads.append(threading.Thread(target=drain_stdout, daemon=True))
        timer.start()
        for thread in threads:
            thread.start()
        result: Any = None
        failure: Exception | None = None
        try:
            if feed is not None:
                feed(proc.stdin)
                proc.stdin.close()
            if consume is not None:
                result = consume(proc.stdout)
                while proc.stdout.read(65536):  # archive padding
                    pass
        except Exception as exc:  # noqa: BLE001 - stop the child, then report below
            failure = exc
            try:  # when the far side ended first (a broken pipe, an empty archive), its exit code and stderr say why
                proc.wait(timeout=0 if isinstance(exc, TransferError) else 2)
            except subprocess.TimeoutExpired:
                proc.kill()
        finally:
            proc.wait()
            timer.cancel()
            for thread in threads:
                thread.join(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if timed_out.is_set():
            raise TransferError("Transfer timed out; files already sent stay on the Env, so a repeated sync sends only the rest")
        if too_large.is_set():
            raise TransferError("The Env's file listing is too large")
        if isinstance(failure, TransferError):
            raise failure
        detail = redact_secrets(bytes(stderr_buf).decode("utf-8", errors="replace")).strip()[-1000:]
        if proc.returncode != 0 or failure is not None:
            raise TransferError(f"Transfer command on the Env failed (exit {proc.returncode}): {detail or failure}")
        return bytes(stdout_buf) if consume is None else result


def _under_work_dir(work_dir: str, path: str) -> str:
    """Shell that stops unless `path` (or its nearest existing parent) really is under `work_dir`, links resolved."""
    return (
        f"w=$(cd {shlex.quote(posixpath.normpath(work_dir))} && pwd -P) || exit 3; p={shlex.quote(path)}; "
        'while test ! -d "$p"; do p=$(dirname "$p"); done; p=$(cd "$p" && pwd -P) || exit 3; '
        'case "${p%/}/" in "${w%/}"/*) ;; '
        "*) echo \"$p is outside the work directory $w (symlinks are followed)\" >&2; exit 3;; esac; "
    )


def _remote_manifest(runner: SshRunner, work_dir: str, remote_dir: str) -> dict[str, tuple[int, str]]:
    q = shlex.quote(remote_dir)
    find = "find . -name .git -prune -o -type f"
    out = runner.run(
        f"test -d {q} || exit 0; {_under_work_dir(work_dir, remote_dir)}"
        f"cd {q} && {find} -exec stat -c 'S %s %n' {{}} + && {find} -exec sha256sum {{}} +"
    )
    sizes: dict[str, int] = {}
    hashes: dict[str, str] = {}
    # sha256sum escapes a name with a newline or backslash; such a file never matches, so it is sent again and kept.
    for line in out.decode("utf-8", errors="surrogateescape").split("\n"):
        if line.startswith("S "):
            size, _, name = line[2:].partition(" ")
            if name.startswith("./") and size.isdigit():
                sizes[name[2:]] = int(size)
        elif line[64:68] in ("  ./", " *./"):
            hashes[line[68:]] = line[:64]
    return {rel: (sizes[rel], sha) for rel, sha in hashes.items() if rel in sizes}


def _nul_list(names: list[str]) -> bytes:
    return b"".join(f"./{name}".encode("utf-8", errors="surrogateescape") + b"\0" for name in names)


def _send_ssh(runner: SshRunner, work_dir: str, dest: str, entries: list[FileEntry]) -> None:
    q = shlex.quote(dest)
    parents = sorted({p.as_posix() for e in entries for p in PurePosixPath(e.rel).parents if p.as_posix() != "."})
    if parents:
        # tar writes through a linked directory that is already there, so refuse those first.
        check = 'for d; do if test -h "$d"; then echo "$d is a symlink on the Env" >&2; exit 255; fi; done'
        runner.run(
            # A new destination has no links; read the list anyway, or writing it fails on a closed pipe.
            f"if cd {q} 2>/dev/null; then xargs -0 sh -c {shlex.quote(check)} sh; else cat >/dev/null; fi",
            feed=lambda stdin: stdin.write(_nul_list(parents)),
        )
    runner.run(
        f"mkdir -p {shlex.quote(posixpath.normpath(work_dir))} && {_under_work_dir(work_dir, dest)}"
        f"mkdir -p {q} && tar -x -f - -C {q}",
        feed=lambda stdin: write_tar(stdin, entries),
    )


# --- operations ------------------------------------------------------------------------------------------------------


@dataclass
class TransferContext:
    env: dict[str, Any]
    worktree: Path
    timeout_sec: int = DEFAULT_TIMEOUT_SEC

    @property
    def env_type(self) -> str:
        return str(self.env.get("env_type") or "local").strip().lower()

    @property
    def work_dir(self) -> str:
        return str(self.env.get("work_dir") or "").strip()

    @property
    def limits(self) -> Limits:
        return limits_for(self.env)

    def runner(self) -> SshRunner:
        timeout = max(10, min(int(self.timeout_sec), MAX_TIMEOUT_SEC))
        return SshRunner(ssh_argv_for(self.env), time.monotonic() + timeout)

    def local_work_dir(self) -> Path:
        path = Path(self.work_dir).expanduser()
        if not path.is_absolute():
            raise TransferError(f"The Env's work directory '{self.work_dir}' is not an absolute path; fix it on the Env card")
        return path.resolve()

    def rel_to_worktree(self, path: Path) -> str:
        rel = path.relative_to(self.worktree.resolve()).as_posix()
        return rel or "."


def _summary(op: str, ctx: TransferContext, local: str, remote: str, started: float, **fields: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "op": op,
        "env_id": ctx.env.get("id") or ctx.env.get("env_id") or "",
        "local_path": local,
        "remote_path": remote,
        **fields,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


def _source_entries(ctx: TransferContext, local_path: str, *, want_dir: bool) -> tuple[Path, list[FileEntry], int]:
    src = confine_local(ctx.worktree, local_path, what="local path")
    if not src.exists():
        raise TransferError(f"Local path '{local_path}' does not exist in the task worktree")
    if want_dir and not src.is_dir():
        raise TransferError(f"Local path '{local_path}' is not a directory")
    skipped: list[str] = []
    return src, scan_tree(src, ctx.worktree, limits=ctx.limits, skipped=skipped), len(skipped)


def upload(ctx: TransferContext, local_path: str, remote_path: str) -> dict[str, Any]:
    started = time.perf_counter()
    src, entries, skipped = _source_entries(ctx, local_path, want_dir=False)
    is_dir = src.is_dir()
    if ctx.env_type == "local":
        root = ctx.local_work_dir()
        dest = confine_local(root, remote_path or ".", what="Env path", forbid_git=False)
        if not is_dir and dest == root:
            raise TransferError("Give a file path under the work directory as the destination of a file upload")
        if not is_dir:
            entries = [FileEntry(dest.name, e.path, e.size, e.sha256, e.executable) for e in entries]
            dest = dest.parent
        write_entries(entries, dest, root, forbid_git=False)
        remote_shown = str(dest if is_dir else dest / entries[0].rel)
    else:
        full = confine_remote(ctx.work_dir, remote_path or ".")
        base = posixpath.normpath(ctx.work_dir)
        if not is_dir:
            if full == base:
                raise TransferError("Give a file path under the work directory as the destination of a file upload")
            entries = [FileEntry(posixpath.basename(full), e.path, e.size, e.sha256, e.executable) for e in entries]
            dest = posixpath.dirname(full)
        else:
            dest = full
        _send_ssh(ctx.runner(), ctx.work_dir, dest, entries)
        remote_shown = full
    manifest = [(e.rel, e.size, e.sha256) for e in entries]
    return _summary(
        "upload", ctx, ctx.rel_to_worktree(src), remote_shown, started,
        files_sent=len(entries), bytes_sent=sum(e.size for e in entries), skipped_non_regular=skipped, manifest_sha256=manifest_sha256(manifest),
    )


def sync_dir(ctx: TransferContext, local_dir: str, remote_dir: str, *, delete_extra: bool = False) -> dict[str, Any]:
    started = time.perf_counter()
    src, entries, skipped = _source_entries(ctx, local_dir, want_dir=True)
    local_set = {e.rel for e in entries}
    if ctx.env_type == "local":
        root = ctx.local_work_dir()
        dest = confine_local(root, remote_dir or ".", what="Env path", forbid_git=False)
        existing = {
            e.rel: (e.size, e.sha256)
            for e in (scan_tree(dest, root, limits=None, skip_escaping_links=True) if dest.is_dir() else [])
        }
        changed = [e for e in entries if existing.get(e.rel) != (e.size, e.sha256)]
        write_entries(changed, dest, root, forbid_git=False)
        extra = sorted(rel for rel in existing if rel not in local_set)
        if delete_extra:
            for rel in extra:
                target = dest / Path(*PurePosixPath(rel).parts)
                if _inside(target.parent.resolve(), root):
                    target.unlink(missing_ok=True)
        remote_shown = str(dest)
    else:
        full = confine_remote(ctx.work_dir, remote_dir or ".")
        runner = ctx.runner()
        existing = _remote_manifest(runner, ctx.work_dir, full)
        changed = [e for e in entries if existing.get(e.rel) != (e.size, e.sha256)]
        if changed:
            _send_ssh(runner, ctx.work_dir, full, changed)
        extra = sorted(rel for rel in existing if rel not in local_set)
        if delete_extra and extra:
            runner.run(
                f"{_under_work_dir(ctx.work_dir, full)}cd {shlex.quote(full)} && xargs -0 rm -f --",
                feed=lambda stdin: stdin.write(_nul_list(extra)),
            )
        remote_shown = full
    return _summary(
        "sync", ctx, ctx.rel_to_worktree(src), remote_shown, started,
        files_sent=len(changed), bytes_sent=sum(e.size for e in changed), unchanged=len(entries) - len(changed), skipped_non_regular=skipped,
        deleted=len(extra) if delete_extra else 0, extra_on_env=0 if delete_extra else len(extra),
        manifest_sha256=manifest_sha256([(e.rel, e.size, e.sha256) for e in entries]),
    )


def download(ctx: TransferContext, remote_path: str, local_dir: str) -> dict[str, Any]:
    started = time.perf_counter()
    dest_dir = confine_local(ctx.worktree, local_dir or ".", what="local directory")
    if dest_dir.exists() and not dest_dir.is_dir():
        raise TransferError(f"Local directory '{local_dir}' is a file")
    skipped = 0
    with tempfile.TemporaryDirectory(prefix="ma-env-dl-") as staging_raw:
        staging = Path(staging_raw)
        if ctx.env_type == "local":
            root = ctx.local_work_dir()
            src = confine_local(root, remote_path, what="Env path", forbid_git=False)
            if src == root:
                raise TransferError("Name a file or directory under the work directory to download")
            if not src.exists():
                raise TransferError(f"Env path '{remote_path}' does not exist")
            name = src.name
            left_out: list[str] = []
            entries = scan_tree(src, root, limits=ctx.limits, skipped=left_out)
            skipped = len(left_out)
            if not src.is_dir():
                entries = [FileEntry(name, e.path, e.size, e.sha256, e.executable) for e in entries]
                landed_root = dest_dir
            else:
                landed_root = dest_dir / name
            remote_shown = str(src)
        else:
            full = confine_remote(ctx.work_dir, remote_path)
            if full == posixpath.normpath(ctx.work_dir):
                raise TransferError("Name a file or directory under the work directory to download")
            name = posixpath.basename(full)
            parent = posixpath.dirname(full)
            runner = ctx.runner()
            _, _, skipped = runner.run(
                f"{_under_work_dir(ctx.work_dir, parent)}cd {shlex.quote(parent)} && tar -c -f - -- {shlex.quote(name)}",
                consume=lambda stdout: read_tar(stdout, staging, name, ctx.limits),
            )
            staged = staging / name
            if not staged.exists():
                raise TransferError(f"Env path '{remote_path}' held no regular files")
            entries = scan_tree(staged, staging, limits=ctx.limits)
            landed_root = dest_dir if staged.is_file() else dest_dir / name
            remote_shown = full
        write_entries(entries, landed_root, ctx.worktree, forbid_git=True)
    manifest = [(e.rel, e.size, e.sha256) for e in entries]
    return _summary(
        "download", ctx, ctx.rel_to_worktree(dest_dir / name), remote_shown, started,
        files_received=len(entries), bytes_received=sum(e.size for e in entries), skipped_non_regular=skipped,
        manifest_sha256=manifest_sha256(manifest),
    )


# --- MCP tools -------------------------------------------------------------------------------------------------------


def register_transfer_tools(
    mcp: Any, reader: Any, *, worktree: Path | None, log_dir: Path | None = None, lock_context: Path | None = None,
) -> None:
    """Add the three transfer tools to the `ma-env` server. Descriptions are static (cached prompt prefix).

    A transfer holds the Env's lock (F70, shared) like a command does, so it never disturbs an exclusive benchmark."""
    import asyncio

    from mcp.types import ToolAnnotations

    from ma_worker.env_lock import EnvLockError, env_lock_client, run_with_env_lock
    from ma_worker.env_mcp import _should_route_via_broker

    def gate(env_id: str, aid: str) -> dict[str, Any]:
        envs = reader.authorized_envs_for(aid)
        target = next((e for e in envs if (e.get("id") or e.get("env_id")) == env_id or e.get("name") == env_id), None)
        if not target:
            raise TransferError(
                f"Topology policy denies access to env '{env_id}'. Call list_authorized_envs to inspect allowed Envs."
            )
        if str(target.get("permission") or "inspect-only") != "exec":
            raise TransferError(f"Env '{env_id}' is granted read-only inspection; file transfer needs the exec permission")
        if worktree is None:
            raise TransferError(
                "This ma-env server was not started for a task worktree (the CLI registers it globally), so file "
                "transfer is unavailable here"
            )
        if _should_route_via_broker(target, reader.node_id()):
            raise TransferError(
                f"Env '{env_id}' is not hosted by the Worker running this task; files are never relayed through the "
                "Broker. Bind the Env to this Worker on the canvas, or run the task on the Env's Worker"
            )
        env_type = str(target.get("env_type") or "local").strip().lower()
        if env_type != "local" and env_type not in SSH_ENV_TYPES:
            raise TransferError(f"File transfer supports local and SSH Envs, not '{env_type}'")
        if not str(target.get("work_dir") or "").strip():
            raise TransferError(
                f"Env '{env_id}' has no work directory; the operator sets it on the Env card before files can be transferred"
            )
        return target

    async def run(op: str, env_id: str, call: Callable[[TransferContext], dict[str, Any]], timeout_sec: int, **paths: str) -> dict[str, Any]:
        # No agent_id argument on these tools: the agent is the one the Worker launched this server for.
        aid = reader.resolve_agent_id(None)
        call_id = uuid.uuid4().hex[:12]
        try:
            target = gate(env_id, aid)
        except TransferError as exc:
            err = str(exc).encode("utf-8", errors="replace").decode("utf-8")
            result = {"ok": False, "op": op, "env_id": env_id, **paths, "error": err}
            write_env_log(
                log_dir,
                {**result, "phase": "end", "call_id": call_id, "agent_id": aid, "outcome": "denied"},
                lock_context=lock_context,
            )
            return result

        lock_env_id = str(target.get("id") or target.get("env_id") or env_id)
        try:
            lock = env_lock_client(lock_context, reader.broker_url())
        except EnvLockError as exc:
            err = str(exc).encode("utf-8", errors="replace").decode("utf-8")
            result = {"ok": False, "op": op, "env_id": env_id, **paths, "error": err}
            write_env_log(
                log_dir,
                {**result, "env_id": lock_env_id, "phase": "end", "call_id": call_id, "agent_id": aid, "outcome": "lock_error"},
                lock_context=lock_context,
            )
            return result

        ctx = TransferContext(target, worktree, timeout_sec)  # type: ignore[arg-type]
        ran = False

        async def work() -> dict[str, Any]:
            nonlocal ran
            ran = True
            started = time.perf_counter()
            write_env_log(
                log_dir,
                {"op": op, "phase": "start", "call_id": call_id, "agent_id": aid, "env_id": lock_env_id, **paths},
                lock_context=lock_context,
            )
            try:
                res = await asyncio.to_thread(call, ctx)
            except TransferError as exc:
                msg_text = str(exc).encode("utf-8", errors="replace").decode("utf-8")
                outcome = "timeout" if "timed out" in msg_text.lower() else "failed"
                duration_ms = int((time.perf_counter() - started) * 1000)
                res = {"ok": False, "op": op, "env_id": env_id, **paths, "error": msg_text}
                write_env_log(
                    log_dir,
                    {
                        **res,
                        "env_id": lock_env_id,
                        "phase": "end",
                        "call_id": call_id,
                        "agent_id": aid,
                        "outcome": outcome,
                        "duration_ms": duration_ms,
                    },
                    lock_context=lock_context,
                )
                return res
            except (OSError, ValueError) as exc:  # a local disk error, or a path no file system accepts
                msg_text = f"Transfer failed: {exc}".encode("utf-8", errors="replace").decode("utf-8")
                duration_ms = int((time.perf_counter() - started) * 1000)
                res = {"ok": False, "op": op, "env_id": env_id, **paths, "error": msg_text}
                write_env_log(
                    log_dir,
                    {
                        **res,
                        "env_id": lock_env_id,
                        "phase": "end",
                        "call_id": call_id,
                        "agent_id": aid,
                        "outcome": "failed",
                        "duration_ms": duration_ms,
                    },
                    lock_context=lock_context,
                )
                return res
            except BaseException as exc:
                duration_ms = int((time.perf_counter() - started) * 1000)
                write_env_log(
                    log_dir,
                    {
                        "op": op,
                        "phase": "end",
                        "call_id": call_id,
                        "agent_id": aid,
                        "env_id": lock_env_id,
                        **paths,
                        "ok": False,
                        "outcome": "error",
                        "duration_ms": duration_ms,
                        "error": str(exc),
                    },
                    lock_context=lock_context,
                )
                raise

            duration_ms = res.get("elapsed_ms")
            if not isinstance(duration_ms, int):
                duration_ms = int((time.perf_counter() - started) * 1000)
            write_env_log(
                log_dir,
                {
                    **res,
                    "env_id": lock_env_id,
                    "phase": "end",
                    "call_id": call_id,
                    "agent_id": aid,
                    "outcome": "ok",
                    "duration_ms": duration_ms,
                },
                lock_context=lock_context,
            )
            return res

        result = await run_with_env_lock(lock, lock_env_id, work, exclusive=bool(target.get("exclusive_only")))
        if not ran:
            result = {"op": op, **paths, **result}
            if not result.get("ok") and "error" in result:
                result["error"] = str(result["error"]).encode("utf-8", errors="replace").decode("utf-8")
            outcome = "busy" if result.get("busy") else "lock_error"
            write_env_log(
                log_dir,
                {**result, "env_id": lock_env_id, "phase": "end", "call_id": call_id, "agent_id": aid, "outcome": outcome},
                lock_context=lock_context,
            )
            return result
        return {**result, "executed_via": reader.node_id() or "local"} if result.get("ok") else result

    annotations = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

    @mcp.tool(
        description=(
            "Copy a file or directory from your task worktree to a path under an authorized Env's work directory "
            "(needs the exec permission; not for a `relayed` Env). Relative Env paths are taken from the work directory. "
            "Use this, or sync_dir_to_env, to move code; never paste file contents through exec_on_env."
        ),
        annotations=annotations,
    )
    async def upload_to_env(env_id: str, local_path: str, remote_path: str, timeout_sec: int = DEFAULT_TIMEOUT_SEC) -> dict[str, Any]:
        return await run(
            "upload", env_id, lambda ctx: upload(ctx, local_path, remote_path), timeout_sec,
            local_path=local_path, remote_path=remote_path,
        )

    @mcp.tool(
        description=(
            "Make a directory under an authorized Env's work directory match a directory in your task worktree, "
            "sending only files whose size or SHA-256 differ (needs the exec permission; not for a `relayed` Env). Files on "
            "the Env that are not in the source are kept unless delete_extra is true. The .git directory is never sent."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False,
        ),
    )
    async def sync_dir_to_env(
        env_id: str, local_dir: str, remote_dir: str, delete_extra: bool = False, timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        return await run(
            "sync", env_id, lambda ctx: sync_dir(ctx, local_dir, remote_dir, delete_extra=delete_extra), timeout_sec,
            local_path=local_dir, remote_path=remote_dir,
        )

    @mcp.tool(
        description=(
            "Copy a file or directory under an authorized Env's work directory into a directory of your task worktree "
            "(needs the exec permission; not for a `relayed` Env). Downloaded files become part of your change and are "
            "committed unless they are git-ignored, so download what is not part of the change into .ma-tmp/, which is never committed."
        ),
        annotations=annotations,
    )
    async def download_from_env(env_id: str, remote_path: str, local_dir: str, timeout_sec: int = DEFAULT_TIMEOUT_SEC) -> dict[str, Any]:
        return await run(
            "download", env_id, lambda ctx: download(ctx, remote_path, local_dir), timeout_sec,
            local_path=local_dir, remote_path=remote_path,
        )
