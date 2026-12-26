"""Read single files and folders at a commit of the Broker's bare repository (F64). Read only; no working copy."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple


CHUNK = 256 * 1024
MAX_TREE_ENTRIES = 2000


class RepoFileError(ValueError):
    """No such file or folder there, or a path that cannot name one."""


class Blob(NamedTuple):
    oid: str
    size: int
    symlink: bool


def _git(bare_repo: Path) -> list[str]:
    return ["git", "--no-replace-objects", "--literal-pathspecs", "--git-dir", str(bare_repo)]


def check_path(path: str) -> str:
    """A path relative to the repository root, as git stores it. No `..`, no absolute path, no empty part."""
    if not path or "\0" in path or any(part in ("", ".", "..") for part in path.split("/")):
        raise RepoFileError("Not a file path in this repository")
    return path


def _ls_tree(bare_repo: Path, *args: str) -> list[tuple[str, str, str, int, str]]:
    result = subprocess.run([*_git(bare_repo), "ls-tree", "-z", "-l", *args], capture_output=True, check=False, timeout=30)
    if result.returncode != 0:
        raise RepoFileError("No such file or folder at this version")
    entries = []
    for line in result.stdout.split(b"\0"):
        if not line:
            continue
        meta, _, name = line.partition(b"\t")
        mode, kind, oid, size = meta.decode("ascii").split()
        entries.append((mode, kind, oid, int(size) if size != "-" else 0, os.fsdecode(name)))
    return entries


def branch_head(bare_repo: Path, branch: str) -> str | None:
    result = subprocess.run(
        [*_git(bare_repo), "show-ref", "--verify", "--hash", "refs/heads/" + branch.removeprefix("refs/heads/")],
        capture_output=True, check=False, timeout=30,
    )
    return result.stdout.decode("ascii").strip() if result.returncode == 0 else None


def merge_base(bare_repo: Path, one: str, other: str) -> str | None:
    """Where two commits this server resolved parted; None when they have nothing in common, or one is not here."""
    result = subprocess.run([*_git(bare_repo), "merge-base", one, other], capture_output=True, check=False, timeout=30)
    return result.stdout.decode("ascii").strip() or None if result.returncode == 0 else None


def find_blob(bare_repo: Path, commit: str, path: str) -> Blob:
    """The file at ``path``. ``commit`` is a full commit ID this server resolved, never text from a request."""
    check_path(path)
    for mode, kind, oid, size, name in _ls_tree(bare_repo, "--full-tree", commit, "--", path):
        if name == path and kind == "blob":
            return Blob(oid, size, mode == "120000")
    raise RepoFileError("No such file at this version")


def list_folder(bare_repo: Path, commit: str, folder: str) -> tuple[list[dict[str, object]], bool]:
    """The entries of a folder ("" is the root), folders first, and whether there were more than the limit."""
    entries = [
        {"name": os.fsencode(name).decode("utf-8", errors="replace"), "type": "folder" if kind == "tree" else "file", "size": size}
        for mode, kind, _, size, name in _ls_tree(bare_repo, f"{commit}:{check_path(folder) if folder else ''}")
        if kind in ("tree", "blob")
    ]
    entries.sort(key=lambda entry: (entry["type"] != "folder", str(entry["name"]).casefold()))
    return entries[:MAX_TREE_ENTRIES], len(entries) > MAX_TREE_ENTRIES


@lru_cache(maxsize=4)
def list_files(bare_repo: Path, commit: str) -> tuple[str, ...]:
    """The path of every file at a commit, which never changes."""
    result = subprocess.run([*_git(bare_repo), "ls-tree", "-r", "-z", commit], capture_output=True, check=False, timeout=30)
    if result.returncode != 0:
        raise RepoFileError("No such version")
    lines = (line.partition(b"\t") for line in result.stdout.split(b"\0") if line)
    return tuple(name.decode("utf-8", errors="replace") for meta, _, name in lines if b" blob " in meta)


def stream_blob(bare_repo: Path, oid: str, start: int = 0, length: int | None = None) -> Iterator[bytes]:
    """The blob's bytes from ``start``. Git cannot seek, so earlier bytes are read and dropped."""
    with subprocess.Popen([*_git(bare_repo), "cat-file", "blob", oid], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        assert process.stdout is not None
        try:
            while start > 0:
                dropped = process.stdout.read(min(CHUNK, start))
                if not dropped:
                    return
                start -= len(dropped)
            while length is None or length > 0:
                chunk = process.stdout.read(CHUNK if length is None else min(CHUNK, length))
                if not chunk:
                    return
                if length is not None:
                    length -= len(chunk)
                yield chunk
        finally:
            process.kill()  # a reader that stopped early would leave Git blocked on a full pipe


def read_blob(bare_repo: Path, oid: str) -> bytes:
    """The whole blob. The caller has checked its size."""
    return b"".join(stream_blob(bare_repo, oid))
