"""Reading one place that code comes from: what is there, and fetching it into a bare repository. The import of a
several-source project and its later syncs share this.

A place is a Git repository or a plain folder on the Broker's machine, or a Git address. It is only read. A
repository gives its committed work; a folder is snapshotted as a one-source import does it (`ma_worker.dir_import`).

Everything here may wait on Git, a slow drive or a Git host: call it off the event loop and outside any transaction.
A refusal is a `PlaceError` with words in both languages; none of them holds a credential.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ma_core.messages import english, msg, text
from ma_git.compose import ComposeError
from ma_git.upstream import (
    FETCH_TIMEOUT_SEC, UpstreamError, fetch_upstream, normalize_upstream_url, probe_upstream, redact, run_remote,
    valid_branch_name,
)
from ma_worker import dir_import

from ma_broker.scheduling.projects import LOCAL_IMPORTS_DIR, _git_at, is_repository_at


BRANCHES_SHOWN = 200
NAMES_SHOWN = 5
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
Run = Callable[..., subprocess.CompletedProcess[str]]  # git in one repository
_snapshot_locks: dict[str, threading.Lock] = {}  # one snapshot repository per folder, and one index in it

_ADDRESS_REFUSALS = {
    "invalid_address", "credential_in_address", "auth_required", "auth_failed", "login_no_access", "login_reconnect",
    "not_found", "unreachable", "timeout", "empty_repository", "branch_required", "protocol_rewritten",
}
_HISTORY_REFUSALS = {
    "empty_source": "places.empty", "cut_history": "places.shallow", "partial_clone": "places.partial",
    "object_format": "places.sha256",
}


class PlaceError(ValueError):
    """Why a place cannot be read. `i18n` is the message to store; `words()` is it in the reader's language."""

    def __init__(self, key: str, **params: Any) -> None:
        self.i18n = msg(key, **params)
        super().__init__(english(self.i18n))

    def words(self) -> str:
        return text(self.i18n)


def compose_refusal(exc: ComposeError) -> PlaceError:
    if key := _HISTORY_REFUSALS.get(exc.reason):
        return PlaceError(key)
    return PlaceError("places.git_failed", detail=str(exc)[-300:])


def _address_refusal(exc: UpstreamError, host: str | None, branch: str | None) -> PlaceError:
    if exc.code == "branch_not_found":
        return PlaceError("places.no_branch", branch=branch or "")
    if exc.code == "invalid_branch":
        return PlaceError("sources.bad_branch", branch=(branch or "")[:100])
    if exc.code in _ADDRESS_REFUSALS:
        return PlaceError(f"places.{exc.code}", host=host or msg("places.this_address"))
    return PlaceError("places.git_failed", detail=exc.detail or exc.message)


def _folder_refusal(exc: dir_import.ImportRefused) -> PlaceError:
    if exc.code == "over_limit":
        return PlaceError("places.too_big", files=exc.details["file_count"], max_files=exc.details["max_files"],
                          megabytes=round(exc.details["total_bytes"] / 1048576),
                          max_megabytes=round(exc.details["max_bytes"] / 1048576))
    if exc.code == "worker_data":
        return PlaceError("places.own_data")
    return PlaceError("places.unreadable", error=exc.reason[:300])


def git_in(bare: Path) -> Run:
    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "--no-replace-objects", "--git-dir", str(bare), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, env=dir_import._git_env(), stdin=subprocess.DEVNULL,
        )
    return run


# ------------------------------------------------------------------ what a place is


def parse_place(place: Any) -> dict[str, Any]:
    """`{"path"}` or `{"url", "host"}`, from what the operator typed; reads nothing."""
    typed = place.strip() if isinstance(place, str) else ""
    if not typed or len(typed) > 4096 or "\0" in typed:
        raise PlaceError("sources.bad_place")
    try:
        path = Path(typed).expanduser()
        if path.is_absolute():
            return {"path": str(path)}
    except (RuntimeError, ValueError):
        raise PlaceError("sources.bad_place") from None
    try:
        url, host = normalize_upstream_url(typed)
    except UpstreamError as exc:
        raise _address_refusal(exc, None, None) from None
    return {"url": url, "host": host}


def shown_place(place: Any) -> str:
    """What was typed, for an answer: an address that was refused may hold a credential."""
    typed = place.strip()[:4096] if isinstance(place, str) else ""
    try:
        parse_place(typed)
        return typed
    except PlaceError:
        return re.split(r"[?#]", typed.rsplit("@", 1)[-1])[0]


def open_repository(path: str) -> Run | None:
    """Git in the repository at `path`, or None for a plain folder. Refuses a history that is not whole: what is
    lifted from it could not be turned back into the commits its other copies have."""
    if not os.path.isdir(path):
        raise PlaceError("sources.why.missing", path=path)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return _git_at(path, *args)

    try:
        if not is_repository_at(path):
            return None
    except ValueError as exc:
        kind = subprocess.run(  # an older Git cannot open a SHA-256 repository at all
            ["git", "config", "--file", os.path.join(path, ".git", "config"), "--get", "extensions.objectformat"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, stdin=subprocess.DEVNULL,
        ).stdout.strip().lower()
        if kind and kind != "sha1":
            raise PlaceError("places.sha256") from None
        raise PlaceError("places.unreadable", error=str(exc)[-300:]) from None
    settings = run("config", "--local", "--get-regexp", r"^(extensions|remote)\.").stdout.lower()
    if re.search(r"^extensions\.objectformat (?!sha1$)", settings, re.MULTILINE):
        raise PlaceError("places.sha256")
    if re.search(r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter)) ", settings, re.MULTILINE):
        raise PlaceError("places.partial")
    if run("rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        raise PlaceError("places.shallow")
    grafts = Path(path, run("rev-parse", "--git-common-dir").stdout.strip(), "info", "grafts")
    if run("for-each-ref", "--count=1", "refs/replace").stdout.strip() or (grafts.is_file() and grafts.stat().st_size):
        raise PlaceError("places.replaced")
    return run


def tree_warnings(run: Run, commit: str) -> list[dict[str, Any]]:
    """What of this commit will not work, or not be there, once its files lie in a folder of the project. A commit
    without files is refused."""
    if run("rev-parse", f"{commit}^{{tree}}").stdout.strip() == EMPTY_TREE:
        raise PlaceError("places.empty")
    warnings = []
    links = [line.split("\t", 1)[-1] for line in run("ls-tree", "-r", commit).stdout.splitlines() if line.startswith("160000 ")]
    if links:
        warnings.append(msg("places.submodules", count=len(links), names=", ".join(links[:NAMES_SHOWN])))
    if run("grep", "-l", "-E", "filter=lfs", commit, "--", ":(glob)**/.gitattributes").stdout.strip():
        warnings.append(msg("places.lfs"))
    if run("grep", "-l", "-E", r"^\[attr\]", commit, "--", ".gitattributes").stdout.strip():
        warnings.append(msg("places.macros"))
    return warnings


def _inspect_repository(path: str, run: Run, branch: str | None) -> dict[str, Any]:
    if not branch:
        if run("rev-parse", "--verify", "--quiet", "HEAD^{commit}").returncode:
            raise PlaceError("import.no_commits")
        branch = run("symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
        if not branch:
            raise PlaceError("import.detached")
    if not valid_branch_name(branch):
        raise PlaceError("sources.bad_branch", branch=branch[:100])
    commit = run("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}").stdout.strip()
    if not commit:
        raise PlaceError("places.no_branch", branch=branch)
    warnings = tree_warnings(run, commit)
    if run("rev-parse", "--is-bare-repository").stdout.strip() != "true":
        status = run("--no-optional-locks", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=normal")
        if uncommitted := sum(1 for entry in status.stdout.split("\0") if entry):
            warnings.insert(0, msg("places.uncommitted", count=uncommitted))
    listed = run("for-each-ref", "--sort=-committerdate", f"--count={BRANCHES_SHOWN}", "--format=%(refname)", "refs/heads/")
    names = [line.removeprefix("refs/heads/") for line in listed.stdout.splitlines()]
    return {"kind": "git_dir", "path": path, "branch": branch, "branches": [n for n in names if valid_branch_name(n)],
            "warnings": warnings}


def _checked_folder(sched: Any, path: str) -> tuple[str, dir_import.ImportSettings]:
    settings = dir_import.load_import_settings(sched.config.data_dir / LOCAL_IMPORTS_DIR)
    return dir_import.check_import_path(
        path, None, str(sched.config.data_dir), settings_file=settings.settings_file,
    ), settings


def _inspect_folder(sched: Any, path: str) -> dict[str, Any]:
    _checked_folder(sched, path)
    with os.scandir(path) as entries:
        if next(entries, None) is None:
            raise PlaceError("places.empty")
    inside = dir_import.repositories_in(path)
    warnings = [msg("places.nested", count=len(inside), names=", ".join(inside[:NAMES_SHOWN]))] if inside else []
    if keys := dir_import.key_files_in(path):
        warnings.append(msg("places.keys", names=", ".join(keys[:NAMES_SHOWN]) + (" …" if len(keys) > NAMES_SHOWN else "")))
    return {"kind": "folder", "path": path, "branch": None, "repositories": inside[:50], "warnings": warnings}


def _with_credential(sched: Any, host: str | None, branch: str | None, call: Callable[[dict[str, Any] | None], Any]) -> Any:
    credential = sched.upstream_credential(host)
    try:
        return call(credential)
    except UpstreamError as exc:
        raise _address_refusal(sched.explain_upstream_failure(exc, host, credential), host, branch) from None


def inspect_place(sched: Any, place: Any, branch: str | None = None) -> dict[str, Any]:
    """What is there now, without taking anything: `kind` (`git_dir`, `git_url`, `folder`), `path` or `url`, `branch`
    (the one asked for, else the one checked out or the host's default; None for a folder), `warnings` (messages),
    and `branches` or `repositories` (inside a folder) where this computer can tell. Raises PlaceError."""
    found = parse_place(place)
    branch = branch or None
    if "url" in found:
        probe = _with_credential(sched, found["host"], branch, lambda credential: probe_upstream(
            found["url"], branch=branch, credential=credential,
        ))
        if len(probe["commit"]) != 40:
            raise PlaceError("places.sha256")
        return {"kind": "git_url", "url": found["url"], "branch": probe["branch"], "warnings": []}
    if not os.path.isdir(found["path"]):
        raise PlaceError("import.no_folder", path=found["path"])
    try:
        path = str(Path(found["path"]).resolve())
        if dir_import.too_wide(path):
            raise PlaceError("import.too_wide")
        run = open_repository(path)
        return _inspect_repository(path, run, branch) if run else _inspect_folder(sched, path)
    except dir_import.ImportRefused as exc:
        raise _folder_refusal(exc) from None
    except subprocess.TimeoutExpired:
        raise PlaceError("import.folder_slow") from None
    except OSError as exc:
        raise PlaceError("places.unreadable", error=str(exc)[:300]) from None


# ------------------------------------------------------------------ taking it


def fetch_commits(sched: Any, source: dict[str, Any], bare: Path, dest: str, *, timeout: float = FETCH_TIMEOUT_SEC) -> str:
    """Fetch a Git source's branch into `dest` and return its commit."""
    branch = source["branch"]
    if source["kind"] == "git_url":
        url, host = normalize_upstream_url(source["url"])
        return _with_credential(sched, host, branch, lambda credential: fetch_upstream(
            bare, url, branch=branch, dest_ref=dest, credential=credential, timeout=timeout,
        ))
    try:
        if open_repository(source["path"]) is None:
            raise PlaceError("places.not_git", path=source["path"])
    except subprocess.TimeoutExpired:
        raise PlaceError("import.folder_slow") from None
    return _fetch_local(bare, source["path"], f"refs/heads/{branch}", dest, timeout, branch=branch)


def _fetch_local(bare: Path, path: str, ref: str, dest: str, timeout: float, *, branch: str = "") -> str:
    env = dir_import._git_env()
    try:
        fetched = run_remote(
            ["git", "--no-replace-objects", "--git-dir", str(bare), "fetch", "--no-tags", "--recurse-submodules=no",
             "--quiet", "--", path, f"+{ref}:{dest}"], env=env, timeout=timeout,
        )
    except UpstreamError as exc:
        if exc.code == "timeout":
            raise PlaceError("import.timeout", minutes=max(1, round(timeout / 60))) from None
        raise PlaceError("places.git_failed", detail=exc.message) from None
    if fetched.returncode:
        if "couldn't find remote ref" in fetched.stderr.lower():
            raise PlaceError("places.no_branch", branch=branch)
        raise PlaceError("places.git_failed", detail=redact(fetched.stderr)[-300:])
    return dir_import._git(["--git-dir", str(bare), "rev-parse", "--verify", f"{dest}^{{commit}}"]).stdout.decode().strip()


def take_folder(
    sched: Any, path: str, bare: Path, dest: str | None, *, parent: str | None = None, parent_ref: str = "",
    timeout: float = FETCH_TIMEOUT_SEC,
) -> str | None:
    """Snapshot a plain folder into `dest` and return the commit. The first one decides how the folder is read, as at
    any import, and says so in its trailer. With `parent`, the commit the folder last held and which `parent_ref` of
    `bare` contains, the snapshot is its child, or `parent` itself when the files are the same; without `dest` nothing
    is kept and None says that they differ. The same files as in the snapshot `dest` holds give that one again."""
    root = sched.config.data_dir / LOCAL_IMPORTS_DIR
    try:
        if not os.path.isdir(path):
            raise PlaceError("sources.why.missing", path=path)
        if is_repository_at(path):
            raise PlaceError("sources.why.now_git", path=path)
        path, settings = _checked_folder(sched, path)
        repo = dir_import.snapshot_repo(root, path)
        with _snapshot_locks.setdefault(str(repo), threading.Lock()):
            snapshot = dir_import.snapshot_directory(
                path, settings, root, inside_repo=dir_import.repository_top(path), parent=parent,
                parent_source=(str(bare), parent_ref) if parent_ref else None, include_nested=True,
            )
            commit = snapshot["commit"]
            if parent and not snapshot["changed"]:
                return parent
            if not dest:
                return None
            tree = dir_import._git(["--git-dir", str(repo), "rev-parse", f"{commit}^{{tree}}"]).stdout.decode().strip()
            if tree == EMPTY_TREE:
                raise PlaceError("places.empty")
            held = dir_import._git(["--git-dir", str(bare), "show", "-s", "--format=%H %T %P", dest, "--"], check=False)
            if parent and held.returncode == 0 and held.stdout.decode().split()[1:] == [tree, parent]:
                return held.stdout.decode().split()[0]
            return _fetch_local(bare, str(repo), "refs/heads/preview", dest, timeout)
    except dir_import.ImportRefused as exc:
        raise _folder_refusal(exc) from None
    except subprocess.TimeoutExpired:
        raise PlaceError("import.folder_slow") from None
    except PlaceError:
        raise
    except (OSError, ValueError) as exc:
        raise PlaceError("places.unreadable", error=str(exc)[:300]) from None
