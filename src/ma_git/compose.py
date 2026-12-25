"""One Git repository made of several sources, each in its own folder, and the way back.

A source's history is *lifted*: every commit is copied with its tree moved under the source's folder, so that log,
blame and merges work inside that folder. A *sync commit* puts the lifted sources side by side. Work happens on an
integration branch that merges the sync commits. *Projecting* turns an integration commit back into a commit of one
source, on top of that source's original history.

This module knows only Git: no Broker, no storage, no network. Every function takes the path of a bare repository whose
objects already contain the source commits (fetching them is the caller's work) and full 40-character commit IDs. It
writes objects, refs under ``refs/bswat/`` (always compare-and-swap) and one cache file per source, and nothing else.

What survives ``git gc``: ``lift`` keeps the original and the lifted history of a source in
``refs/bswat/compose/<source_id>/{source,lifted}/<source commit>``. When a source's history is rewritten the old one
stays too, because delivered work stands on it. These refs must live as long as the project. The commits that
``compose``, ``add_source``, ``remove_source``, ``join_delivered`` and ``project`` return have no ref: until a ref of
the caller reaches them (the integration branch does so after the merge), keep them with ``move_ref``. A delivered
commit needs its own ref until the project ends; a lost one is made again, with the same ID, by projecting the same
integration commit.

The same input always gives the same commit IDs, so any step can be repeated after a crash.
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
import subprocess
import tempfile
import threading
import unicodedata
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

REF_ROOT = "refs/bswat/"
_KEPT = REF_ROOT + "compose/"
_COMMIT, _TREE = 1, 2
_KIND = {_COMMIT: b"commit", _TREE: b"tree"}
_FILES = (b"100644", b"100755")
_ABSENT = (b"000000", "0" * 40)
_MAP_MAGIC = b"bswat-lift 1\n"
_SHA = re.compile(r"[0-9a-f]{40}")
_SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_RESERVED = re.compile(r"(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9¹²³])\s*(\..*)?", re.IGNORECASE)
_GIT_NAMES = {".git", "git~1", ".gitmodules", ".gitattributes", ".gitignore"}
# These would point Git at another repository, or change what a commit's parents are.
_FOREIGN_ENV = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_REPLACE_REF_BASE",
}


class ComposeError(Exception):
    """``reason`` is a short stable code; the text is for a log."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class UnsupportedRepository(ComposeError):
    """The repository's history is cut off, altered or in a format this module does not read."""


class FolderNameError(ComposeError):
    """A folder name that some system cannot store, or that is taken."""


class RefMoved(ComposeError):
    """Somebody else changed a ref in between. Nothing was changed; the whole call can be repeated."""


class GitFailed(ComposeError):
    """A Git command failed, usually because an object is missing or damaged."""


class Source(NamedTuple):
    source_id: str
    folder: str


class Stamp(NamedTuple):
    """Who and when, for a commit this module makes; given by the caller so that a repeated call gives the same ID."""

    name: str
    email: str
    when: int


class SourceMap(NamedTuple):
    to_lifted: dict[str, str]
    to_source: dict[str, str]


class Changed(NamedTuple):
    sync: str
    integration: str


class Joined(NamedTuple):
    """``how`` is ``merged``, ``squashed``, ``squashed_after_move`` or ``unknown``.

    ``contained`` goes into the next ``compose`` call; it is None when nothing was proven.
    """

    how: str
    integration: str
    contained: str | None


# --- Git ---------------------------------------------------------------------------------------------------------


def _env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() not in _FOREIGN_ENV}
    return {**env, "LC_ALL": "C", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}


def _run(repo: Path, *args: str, lines: Iterable[str] | None = None, data: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    if lines is not None:
        data = "".join(f"{line}\n" for line in lines).encode()
    return subprocess.run(["git", f"--git-dir={repo}", *args], input=data, capture_output=True, env=_env(), check=False)


def _git(repo: Path, *args: str, lines: Iterable[str] | None = None, data: bytes = b"") -> bytes:
    done = _run(repo, *args, lines=lines, data=data)
    if done.returncode:
        raise GitFailed("git_failed", f"git {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()[-500:]}")
    return done.stdout


def _open(repo: Path | str) -> Path:
    path = Path(repo).absolute()
    if not (path / "objects").is_dir() or not (path / "config").is_file():
        raise UnsupportedRepository("not_a_repository", "not a bare Git repository")
    # Read as a plain file: Git 2.25 cannot open a SHA-256 repository at all.
    settings = subprocess.run(
        ["git", "config", "--file", str(path / "config"), "--get-regexp", r"^(extensions|remote)\."],
        capture_output=True, env=_env(), check=False,
    ).stdout.decode("utf-8", "replace").lower()
    if re.search(r"^extensions\.objectformat (?!sha1$)", settings, re.MULTILINE):
        raise UnsupportedRepository("object_format", "only SHA-1 repositories are supported")
    if re.search(r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter)) ", settings, re.MULTILINE):
        raise UnsupportedRepository("partial_clone", "the repository does not hold all of its objects")
    if any((path / name).is_file() and (path / name).stat().st_size for name in ("shallow", "info/grafts")):
        raise UnsupportedRepository("cut_history", "the history is shallow or grafted")
    if _refs(path, "refs/replace"):
        raise UnsupportedRepository("cut_history", "the repository replaces objects")
    return path


def _refs(repo: Path, prefix: str) -> dict[str, str]:
    out = _git(repo, "for-each-ref", "--format=%(objectname) %(refname)", prefix).decode()
    return {name: sha for sha, name in (line.split(" ", 1) for line in out.splitlines())}


def _move_refs(repo: Path, moves: Iterable[tuple[str, str | None, str | None]]) -> None:
    """All of ``(ref, new, expected old)`` or none; None means that the ref does not exist."""
    commands = b""
    for ref, new, old in moves:
        if not ref.startswith(REF_ROOT):
            raise ComposeError("ref_not_allowed", f"only refs under {REF_ROOT} may be written")
        if new is None:
            if old is not None:
                commands += f"delete {ref}\0{old}\0".encode()
        elif old is None:
            commands += f"create {ref}\0{new}\0".encode()
        else:
            commands += f"update {ref}\0{new}\0{old}\0".encode()
    done = _run(repo, "update-ref", "--stdin", "-z", data=commands)
    if done.returncode:
        raise RefMoved("ref_moved", done.stderr.decode("utf-8", "replace").strip()[-500:])


def _lookup(repo: Path, names: Sequence[str]) -> list[tuple[str, str] | None]:
    """(type, ID) of each object name, None for one that does not exist."""
    if not names:
        return []
    out = _git(repo, "cat-file", "--batch-check", "--buffer", lines=names).split(b"\n")
    found = [None if line.endswith((b" missing", b" ambiguous")) else line.decode().split(" ") for line in out[: len(names)]]
    return [(item[1], item[0]) if item else None for item in found]


def _folder_trees(repo: Path, commits: Sequence[str], folder: str) -> list[str | None]:
    # With the slash only a folder is found, and no name can be read as something else ("x-gabc1234").
    return [found[1] if found else None for found in _lookup(repo, [f"{commit}:{folder}/" for commit in commits])]


def _read(repo: Path, shas: Sequence[str]) -> Iterator[bytes]:
    """The content of each object, one at a time."""
    if not shas:
        return
    process = subprocess.Popen(
        ["git", f"--git-dir={repo}", "cat-file", "--batch", "--buffer"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_env(),
    )
    assert process.stdin and process.stdout

    def ask() -> None:
        try:
            with process.stdin as pipe:  # type: ignore[union-attr]
                for at in range(0, len(shas), 1000):
                    pipe.write("".join(f"{sha}\n" for sha in shas[at : at + 1000]).encode())
        except (OSError, ValueError):
            pass  # The reader sees the end of the output and says so.

    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    try:
        for sha in shas:
            header = process.stdout.readline().split()
            if len(header) != 3:
                raise GitFailed("object_missing", f"object {sha} cannot be read")
            size = int(header[2])
            body = process.stdout.read(size + 1)
            if len(body) != size + 1:
                raise GitFailed("object_missing", f"object {sha} cannot be read")
            yield body[:-1]
    finally:
        process.kill()
        process.wait()
        asking.join()
        process.stdout.close()


def _object_id(kind: bytes, data: bytes) -> str:
    return hashlib.sha1(b"%s %d\0" % (kind, len(data)) + data).hexdigest()


@contextmanager
def _pack(repo: Path, count: int) -> Iterator[Callable[[int, bytes], None]]:
    """Write exactly ``count`` objects as one pack, without holding them in memory."""
    if not count:
        yield lambda _kind, _data: None
        return
    with tempfile.TemporaryFile() as said:
        process = subprocess.Popen(
            ["git", f"--git-dir={repo}", "index-pack", "--stdin"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=said, env=_env(),
        )
        assert process.stdin
        pipe, checksum, broken = process.stdin, hashlib.sha1(), False

        def write(data: bytes) -> None:
            checksum.update(data)
            pipe.write(data)

        def add(kind: int, data: bytes) -> None:
            size = len(data)
            byte, size, head = kind << 4 | size & 15, size >> 4, bytearray()
            while size:
                head.append(byte | 128)
                byte, size = size & 127, size >> 7
            head.append(byte)
            write(bytes(head) + zlib.compress(data, 1))

        try:
            write(struct.pack(">4sII", b"PACK", 2, count))
            yield add
            pipe.write(checksum.digest())
            pipe.close()
        except OSError:
            broken = True  # It ended early; its message says why.
        except BaseException:
            process.kill()
            raise
        finally:
            try:
                pipe.close()
            except OSError:
                pass
            process.wait()
        if process.returncode or broken:
            said.seek(0)
            raise GitFailed("git_failed", f"git index-pack: {said.read().decode('utf-8', 'replace').strip()[-500:]}")


def _store(repo: Path, objects: Mapping[str, tuple[int, bytes]]) -> None:
    names = list(objects)
    missing = [name for name, found in zip(names, _lookup(repo, names)) if not found]
    with _pack(repo, len(missing)) as add:
        for name in missing:
            add(*objects[name])


def _need_commits(repo: Path, *shas: str) -> None:
    for sha in shas:
        if not _SHA.fullmatch(sha):
            raise ComposeError("not_a_commit", f"{sha[:60]!r} is not a full commit ID")
    for sha, found in zip(shas, _lookup(repo, shas)):
        if not found or found[0] != "commit":
            raise ComposeError("not_a_commit", f"{sha} is not a commit of this repository")


def _is_ancestor(repo: Path, old: str, new: str) -> bool:
    done = _run(repo, "merge-base", "--is-ancestor", old, new)
    if done.returncode not in (0, 1):
        raise GitFailed("git_failed", f"git merge-base: {done.stderr.decode('utf-8', 'replace').strip()[-500:]}")
    return done.returncode == 0


def _new_commits(repo: Path, tips: Iterable[str], known: Iterable[str]) -> list[tuple[str, str]]:
    """(commit, tree) of everything the tips reach and the known commits do not, parents first."""
    out = _git(repo, "rev-list", "--topo-order", "--reverse", "--format=%T", "--stdin", lines=[*tips, *(f"^{sha}" for sha in known)])
    words = out.decode().split()  # commit <id> <tree>
    return list(zip(words[1::3], words[2::3]))


# --- Commits and trees -------------------------------------------------------------------------------------------


class _Commit(NamedTuple):
    parents: list[str]
    kept: list[bytes]  # The author, committer and encoding lines.
    dropped: bool
    rest: bytes  # From the end of the last header line on.


def _parse(body: bytes) -> _Commit:
    head, blank, message = body.partition(b"\n\n")
    rest = blank + message
    if not blank and head.endswith(b"\n"):
        head, rest = head[:-1], b"\n"
    lines = head.split(b"\n")
    at = 1
    while at < len(lines) and lines[at].startswith(b"parent "):
        at += 1
    kept = [line for line in lines[at:] if line.startswith((b"author ", b"committer ", b"encoding "))]
    return _Commit([line[7:].decode() for line in lines[1:at]], kept, len(kept) != len(lines) - at, rest)


def _commit(tree: str, parents: Iterable[str], lines: Iterable[bytes], rest: bytes) -> bytes:
    return b"\n".join([b"tree " + tree.encode(), *(b"parent " + parent.encode() for parent in parents), *lines]) + rest


def _stamped(tree: str, parents: Iterable[str], stamp: Stamp, message: str) -> bytes:
    name, email = (re.sub(r"[<>\r\n\0]", "", text).strip() for text in (stamp.name, stamp.email))
    who = f"{name} <{email}> {int(stamp.when)} +0000".encode()
    return _commit(tree, parents, [b"author " + who, b"committer " + who], b"\n\n" + message.rstrip("\n").encode() + b"\n")


class _Entry(NamedTuple):
    mode: bytes
    name: bytes
    sha: str


def _tree(entries: Iterable[_Entry]) -> bytes:
    ordered = sorted(entries, key=lambda entry: entry.name + b"/" * (entry.mode == b"40000"))
    return b"".join(entry.mode + b" " + entry.name + b"\0" + bytes.fromhex(entry.sha) for entry in ordered)


def _root(repo: Path, commit: str) -> list[_Entry]:
    found = _lookup(repo, [f"{commit}^{{tree}}"])[0]
    if not found:
        raise GitFailed("object_missing", f"the tree of {commit} cannot be read")
    (data,), entries, at = _read(repo, [found[1]]), [], 0
    while at < len(data):
        end = data.index(b"\0", at)
        mode, _, name = data[at:end].partition(b" ")
        entries.append(_Entry(mode, name, data[end + 1 : end + 21].hex()))
        at = end + 21
    return entries


# --- Names -------------------------------------------------------------------------------------------------------


def check_folders(names: Iterable[str]) -> None:
    """Refuse a set of folder names that Git, Linux and Windows could not all store side by side."""
    seen: set[str] = set()
    for name in names:
        if not name or len(name) > 24:
            raise FolderNameError("length", "a folder name has 1 to 24 characters")
        if name[-1] in ". " or name[0] == " ":
            raise FolderNameError("dot_or_space", f"{name!r} ends with a dot or a space, or starts with a space")
        if any(char in '<>:"/\\|?*' or unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") for char in name):
            raise FolderNameError("character", f"{name!r} contains a character that is not allowed")
        if _RESERVED.fullmatch(name) or name.lower() in _GIT_NAMES:
            raise FolderNameError("reserved", f"{name!r} is a reserved name")
        if _same_name(name) in seen:
            raise FolderNameError("taken", f"{name!r} is there twice (upper and lower case do not count)")
        seen.add(_same_name(name))


def _same_name(name: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def _check_source(source: Source) -> None:
    if not _SOURCE_ID.fullmatch(source.source_id):
        raise ComposeError("source_id", f"{source.source_id!r} cannot be used as a source ID")
    check_folders([source.folder])


# --- Lifting -----------------------------------------------------------------------------------------------------


def _lifted_tree(folder: str, tree: str) -> bytes:
    return _tree([_Entry(b"40000", folder.encode(), tree)])


def _lift_commits(
    repo: Path, folder: str, commits: Sequence[tuple[str, str]], known: dict[str, str], add: Callable[[int, bytes], None]
) -> None:
    """Copy the commits, parents first, and enter them into ``known``."""
    trees: dict[str, str] = {}
    for (sha, tree), body in zip(commits, _read(repo, [sha for sha, _ in commits]), strict=True):
        if tree not in trees:
            data = _lifted_tree(folder, tree)
            trees[tree] = _object_id(b"tree", data)
            add(_TREE, data)
        commit = _parse(body)
        # A commit that loses a header (a signature) names its original. Otherwise a commit and its signed twin would
        # become one lifted commit, and the way back would be a guess.
        lines = [*commit.kept, b"bswat-source " + sha.encode()] if commit.dropped else commit.kept
        data = _commit(trees[tree], [known[parent] for parent in commit.parents], lines, commit.rest)
        known[sha] = _object_id(b"commit", data)
        add(_COMMIT, data)


def _kept(repo: Path, source: Source) -> dict[str, str]:
    """The source tips this repository keeps, with their lifted commits."""
    prefix = f"{_KEPT}{source.source_id}/lifted"
    return {ref.rsplit("/", 1)[1]: sha for ref, sha in _refs(repo, prefix).items()}


def _map_file(repo: Path, source: Source) -> Path:
    return repo / "bswat" / "compose" / f"{source.source_id}.map"


def _read_map(path: Path, folder: str) -> dict[str, str]:
    try:
        data = path.read_bytes()
    except OSError:
        return {}
    head, data, digest = _MAP_MAGIC + folder.encode() + b"\n", data[:-32], data[-32:]
    if not data.startswith(head) or hashlib.sha256(data).digest() != digest or (len(data) - len(head)) % 40:
        return {}
    text = data[len(head) :].hex()
    return {text[at : at + 40]: text[at + 40 : at + 80] for at in range(0, len(text), 80)}


def _write_map(path: Path, folder: str, known: Mapping[str, str]) -> None:
    data = _MAP_MAGIC + folder.encode() + b"\n" + bytes.fromhex("".join(old + new for old, new in known.items()))
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name, delete=False) as file:
            temporary = file.name
            file.write(data + hashlib.sha256(data).digest())
        os.replace(temporary, path)
    except OSError:  # Only a cache; on Windows a reader may hold the old one open.
        if temporary:
            Path(temporary).unlink(missing_ok=True)


def _load_map(repo: Path, source: Source, kept: Mapping[str, str]) -> dict[str, str]:
    """Source commit to lifted commit, for everything the kept tips reach.

    The cache is a file inside the bare repository, so it is moved and deleted together with the objects it speaks of,
    and it is far too large for a database row (4 MB for 100,000 commits). It is believed only when its checksum is
    right and it agrees with the kept refs. It always holds a commit together with all its ancestors, so a stale one
    is completed from its newest known tips, and a missing or wrong one is made again from the source commits.
    """
    path = _map_file(repo, source)
    known = _read_map(path, source.folder)
    if any(known.get(tip, lifted) != lifted for tip, lifted in kept.items()):
        known = {}
    missing = [tip for tip in kept if tip not in known]
    if missing:
        commits = _new_commits(repo, missing, [tip for tip in kept if tip in known])
        _lift_commits(repo, source.folder, commits, known, lambda _kind, _data: None)
        if any(known[tip] != lifted for tip, lifted in kept.items()):
            raise ComposeError("folder_changed", f"source {source.source_id} was lifted into another folder before")
        _write_map(path, source.folder, known)
    return known


def source_map(repo: Path | str, source: Source) -> SourceMap:
    """Which lifted commit stands for which source commit, both ways, for all that was lifted so far."""
    repo = _open(repo)
    _check_source(source)
    known = _load_map(repo, source, _kept(repo, source))
    return SourceMap(known, {lifted: sha for sha, lifted in known.items()})


def lift(repo: Path | str, source: Source, tip: str) -> str:
    """Copy the history of ``tip`` into the source's folder and return the lifted commit of ``tip``.

    Only commits that were not lifted before are read and written. Author, committer, dates, encoding and message stay
    byte for byte; signatures and other headers are left out. A source keeps its folder for life.
    """
    repo = _open(repo)
    _check_source(source)
    _need_commits(repo, tip)
    kept = _kept(repo, source)
    known = _load_map(repo, source, kept)
    commits = _new_commits(repo, [tip], kept)
    if not commits:
        return known[tip]
    with _pack(repo, len(commits) + len({tree for _, tree in commits})) as add:
        _lift_commits(repo, source.folder, commits, known, add)
    base = f"{_KEPT}{source.source_id}"
    moves: list[tuple[str, str | None, str | None]] = [
        (f"{base}/source/{tip}", tip, None), (f"{base}/lifted/{tip}", known[tip], None),
    ]
    for old in kept:
        if _is_ancestor(repo, old, tip):
            moves += [(f"{base}/source/{old}", None, old), (f"{base}/lifted/{old}", None, kept[old])]
    _move_refs(repo, moves)
    _write_map(_map_file(repo, source), source.folder, known)
    return known[tip]


# --- Composing ---------------------------------------------------------------------------------------------------


def _lifted_entry(repo: Path, folder: str, lifted: str) -> _Entry:
    root = _root(repo, lifted)
    if len(root) != 1 or root[0][:2] != (b"40000", folder.encode()):
        raise ComposeError("not_lifted", f"{lifted} is not a lifted commit of folder {folder!r}")
    if root[0].sha == _object_id(b"tree", b""):
        raise ComposeError("empty_source", f"the source for {folder!r} has no files")  # Git would lose the folder.
    return root[0]


def compose(
    repo: Path | str, heads: Mapping[str, str], stamp: Stamp, message: str, *,
    previous: str | None = None, contained: Iterable[str] = (),
) -> str:
    """Make a sync commit: all sources side by side, exactly as they are at ``heads`` (folder to lifted commit).

    The first one has all lifted heads as parents. A later one has the ``previous`` sync commit and the heads that are
    new since then. ``contained`` takes what ``join_delivered`` proved about the same upstream commits. Returns
    ``previous`` when nothing changed. Merge the result into the integration branch.
    """
    repo = _open(repo)
    check_folders(heads)
    if not heads:
        raise ComposeError("no_sources", "there is nothing to put together")
    contained = list(contained)
    _need_commits(repo, *heads.values(), *contained, *([previous] if previous else []))
    order = sorted(heads)
    tree = _tree(_lifted_entry(repo, folder, heads[folder]) for folder in order)
    before = {entry.name for entry in _root(repo, previous)} if previous else set()
    parents = [previous] if previous else []
    # A folder that is new here needs its history as a parent even when an earlier sync already reached it.
    parents += [
        heads[folder] for folder in order
        if folder.encode() not in before or not _is_ancestor(repo, heads[folder], str(previous))
    ]
    for commit in contained:
        if not any(_is_ancestor(repo, commit, parent) for parent in parents):
            parents.append(commit)
    tree_id = _object_id(b"tree", tree)
    if previous and parents == [previous] and _lookup(repo, [f"{previous}^{{tree}}"]) == [("tree", tree_id)]:
        return previous
    data = _stamped(tree_id, dict.fromkeys(parents), stamp, message)
    commit_id = _object_id(b"commit", data)
    _store(repo, {tree_id: (_TREE, tree), commit_id: (_COMMIT, data)})
    return commit_id


def _change_folder(
    repo: Path, integration: str, sync: str, folder: str, entry: _Entry | None, history: list[str], stamp: Stamp, message: str
) -> Changed:
    """The same change on both lines, joined, so that a later merge of the two sees nothing to do."""
    if not _is_ancestor(repo, sync, integration):
        raise ComposeError("sync_not_merged", "the last sync commit is not part of the integration commit")
    objects: dict[str, tuple[int, bytes]] = {}
    made: list[str] = []
    for old, parents in ((sync, [sync, *history]), (integration, [integration])):
        entries = [item for item in _root(repo, old) if item.name != folder.encode()]
        tree = _tree([*entries, entry] if entry else entries)
        tree_id = _object_id(b"tree", tree)
        data = _stamped(tree_id, [*parents, *made], stamp, message)
        made.append(_object_id(b"commit", data))
        objects.update({tree_id: (_TREE, tree), made[-1]: (_COMMIT, data)})
    _store(repo, objects)
    return Changed(*made)


def add_source(repo: Path | str, integration: str, sync: str, folder: str, lifted: str, stamp: Stamp, message: str) -> Changed:
    """Add a source to an integration commit. ``sync`` is the last sync commit, already merged into it.

    Returns a new sync commit, the ``previous`` of the next ``compose``, and the new integration commit. The trees are
    built, not merged: merging a source that was removed before would leave its files out.
    """
    repo = _open(repo)
    _need_commits(repo, integration, sync, lifted)
    names = [entry.name.decode("utf-8", "surrogateescape") for old in (integration, sync) for entry in _root(repo, old)]
    check_folders([folder])
    if _same_name(folder) in map(_same_name, names):
        raise FolderNameError("taken", f"{folder!r} is already there")
    return _change_folder(repo, integration, sync, folder, _lifted_entry(repo, folder, lifted), [lifted], stamp, message)


def remove_source(repo: Path | str, integration: str, sync: str, folder: str, stamp: Stamp, message: str) -> Changed:
    """Take a source's folder out; the counterpart of ``add_source``. Undelivered work in it is the caller's question."""
    repo = _open(repo)
    _need_commits(repo, integration, sync)
    names = {entry.name for entry in _root(repo, integration)}
    if folder.encode() not in names:
        raise ComposeError("folder_missing", f"there is no folder {folder!r}")
    if len(names) == 1:
        raise ComposeError("no_sources", "the last source cannot be removed")
    return _change_folder(repo, integration, sync, folder, None, [], stamp, message)


# --- Projecting --------------------------------------------------------------------------------------------------


class _Ancestry:
    """Which projected commit contains which, although the new ones are not in the repository yet.

    A commit of the source's own history never descends from a new one, so there are two parts: the source's graph,
    read only when it is needed, and one bit per new commit.
    """

    def __init__(self, repo: Path, tips: Iterable[str], own: Mapping[str, str]) -> None:
        self.repo, self.tips, self.own = repo, tips, own
        self.graph: dict[str, tuple[int, list[str]]] | None = None
        self.asked: dict[tuple[str, str], bool] = {}
        self.new: dict[str, tuple[int, int, list[str]]] = {}  # own bit, bits of all ancestors, newest source commits

    def add(self, sha: str, parents: list[str]) -> None:
        if sha in self.own or sha in self.new:
            return
        bit = 1 << len(self.new)
        bits, reached = bit, []
        for parent in parents:
            if parent in self.new:
                bits |= self.new[parent][1]
                reached += self.new[parent][2]
            else:
                reached.append(parent)
        self.new[sha] = (bit, bits, self.newest(reached))

    def newest(self, commits: Iterable[str]) -> list[str]:
        """Without duplicates and without commits that another one contains."""
        unique = list(dict.fromkeys(commits))
        return [old for old in unique if not any(old != new and self.contains(new, old) for new in unique)]

    def contains(self, new: str, old: str) -> bool:
        if new == old:
            return True
        if old in self.new:
            return new in self.new and bool(self.new[new][1] & self.new[old][0])
        if new in self.new:
            return any(self.contains(commit, old) for commit in self.new[new][2])
        if (new, old) not in self.asked:
            self.asked[new, old] = self._walk(new, old)
        return self.asked[new, old]

    def _walk(self, new: str, old: str) -> bool:
        if self.graph is None:
            out = _git(self.repo, "rev-list", "--topo-order", "--reverse", "--parents", "--stdin", lines=self.tips).decode()
            self.graph = {line[:40]: (at, line[41:].split()) for at, line in enumerate(out.splitlines())}
        graph = self.graph
        if new not in graph or old not in graph:
            return False
        stop, todo, seen = graph[old][0], [new], {new}
        while todo:
            for parent in graph[todo.pop()][1]:
                if parent == old:
                    return True
                if parent not in seen and graph[parent][0] > stop:
                    seen.add(parent)
                    todo.append(parent)
        return False


def project(repo: Path | str, head: str, source: Source) -> str:
    """The commit of this source alone that stands for the integration commit ``head``, on the source's own history.

    Its tree is exactly the source's folder. Every integration commit that changed the folder becomes one commit with
    the same author, committer, dates and message; the others vanish, so an untouched source gives its original commit.
    Projecting a later integration commit gives a descendant of this one.
    """
    repo = _open(repo)
    _check_source(source)
    _need_commits(repo, head)
    kept = _kept(repo, source)
    own = _load_map(repo, source, kept)
    back = {lifted: sha for sha, lifted in own.items()}
    if head in back:
        return back[head]
    lifted = {sha for ref, sha in _refs(repo, _KEPT.rstrip("/")).items() if "/lifted/" in ref}
    walked = _git(
        repo, "rev-list", "--topo-order", "--reverse", "--parents", "--stdin", lines=[head, *(f"^{sha}" for sha in lifted)]
    ).decode().splitlines()
    order = [line[:40] for line in walked]
    folder_trees = _folder_trees(repo, order, source.folder)
    if not order or not folder_trees[-1]:
        raise ComposeError("folder_missing", f"there is no folder {source.folder!r} in {head}")
    entered = list(dict.fromkeys(back[parent] for line in walked for parent in line[41:].split() if parent in back))
    trees = {sha: found[1] for sha, found in zip(entered, _lookup(repo, [f"{sha}^{{tree}}" for sha in entered])) if found}
    ancestry = _Ancestry(repo, [*kept, *entered], own)
    # Integration commit to its commit in the source. Several, or none, where the folder is absent: such a commit has
    # nothing to deliver, but what comes after it still stands on what came before. Commits that do not descend from
    # this source's history (of a removed source that had the same folder) stay empty.
    done: dict[str, list[str]] = {}
    objects: dict[str, tuple[int, bytes]] = {}
    for sha, tree, body in zip(order, folder_trees, _read(repo, order), strict=True):
        commit = _parse(body)
        parents = ancestry.newest(
            found for parent in commit.parents for found in ([back[parent]] if parent in back else done.get(parent, []))
        )
        if not tree or not parents or (len(parents) == 1 and trees[parents[0]] == tree):
            done[sha] = parents
            continue
        data = _commit(tree, parents, commit.kept, commit.rest)
        made = _object_id(b"commit", data)
        ancestry.add(made, parents)
        trees[made] = tree
        objects[made] = (_COMMIT, data)
        done[sha] = [made]
    if not done[head]:
        raise ComposeError("not_from_source", f"{head} does not contain the history of source {source.source_id}")
    _store(repo, objects)
    return done[head][0]


# --- After an upstream took our work -----------------------------------------------------------------------------


def join_delivered(
    repo: Path | str, source: Source, integration: str, delivered: str, upstream: str, stamp: Stamp, message: str, *,
    merge_commit: str | None = None,
) -> Joined:
    """Tell Git that ``upstream`` contains the commit we delivered, if that can be proven.

    Without it, the next sync compares both sides with the state before our work and reports our own changes as a
    conflict. Two statements are needed: the integration branch contains the delivered commit (the returned
    ``integration``, with an unchanged tree; fast-forward to it first), and so does the upstream (the returned
    ``contained``, for the next ``compose``). The merge then starts from the delivered files.

    Upstream changes cannot get lost: integration is only ever said to contain our own delivered commit, which is
    checked against its projection, never an upstream commit. What a wrong statement about the upstream would lose is
    our work, so it is made only when

    - the delivered commit is part of the upstream history (``merged``);
    - an upstream commit has exactly the delivered files and stands on everything that both sides have in common
      (``squashed``); the same files on an older side branch are not our work;
    - ``merge_commit``, the commit the host reports for the pull request, is part of the upstream history, stands on
      the same commits, and has exactly the files that merging the delivered commit into its first parent gives
      (``squashed_after_move``).

    Otherwise ``unknown``: nothing changes, and the next sync may be an ordinary conflict. That is also the answer when
    somebody edited the work while squashing it, or when the merge needed rename detection.
    """
    projected = project(repo, integration, source)
    repo = _open(repo)
    _need_commits(repo, delivered, upstream)
    if not _is_ancestor(repo, delivered, projected):
        raise ComposeError("not_delivered", f"{delivered} is not a delivery of this integration commit")
    if _is_ancestor(repo, delivered, upstream):
        how = "merged"
    elif _was_squashed(repo, delivered, upstream):
        how = "squashed"
    elif merge_commit and _is_squash_of(repo, delivered, upstream, merge_commit):
        how = "squashed_after_move"
    else:
        return Joined("unknown", integration, None)
    lifted = lift(repo, source, delivered)
    if _is_ancestor(repo, lifted, integration):
        return Joined(how, integration, lifted)
    tree = _lookup(repo, [f"{integration}^{{tree}}"])[0]
    assert tree
    data = _stamped(tree[1], [integration, lifted], stamp, message)
    commit = _object_id(b"commit", data)
    _store(repo, {commit: (_COMMIT, data)})
    return Joined(how, commit, lifted)


def _merge_bases(repo: Path, one: str, other: str) -> list[str]:
    return _run(repo, "merge-base", "--all", one, other).stdout.decode().split()


def _stands_on_common(repo: Path, commit: str, delivered: str, upstream: str) -> bool:
    bases = _merge_bases(repo, delivered, upstream)
    return bool(bases) and all(_is_ancestor(repo, base, commit) for base in bases)


def _was_squashed(repo: Path, delivered: str, upstream: str) -> bool:
    tree = _lookup(repo, [f"{delivered}^{{tree}}"])[0]
    return any(
        tree and found == tree[1] and _stands_on_common(repo, sha, delivered, upstream)
        for sha, found in _new_commits(repo, [upstream], [delivered])
    )


def _is_squash_of(repo: Path, delivered: str, upstream: str, merge_commit: str) -> bool:
    _need_commits(repo, merge_commit)
    if not _is_ancestor(repo, merge_commit, upstream) or not _stands_on_common(repo, merge_commit, delivered, upstream):
        return False
    parents = _parse(next(_read(repo, [merge_commit]))).parents
    if not parents:
        return False
    bases = _merge_bases(repo, delivered, parents[0])
    return len(bases) == 1 and _is_clean_merge(repo, bases[0], delivered, parents[0], merge_commit)


def _changes(repo: Path, base: str, commit: str) -> dict[bytes, tuple[tuple[bytes, str], tuple[bytes, str]]]:
    """Path to (mode, ID) before and after."""
    out = _git(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", "--ignore-submodules=none", base, commit)
    parts = out.split(b"\0")
    changes = {}
    for head, path in zip(parts[::2], parts[1::2]):
        old_mode, new_mode, old, new, _ = head[1:].split(b" ")
        changes[path] = ((old_mode, old.decode()), (new_mode, new.decode()))
    return changes


def _is_clean_merge(repo: Path, base: str, ours: str, theirs: str, result: str) -> bool:
    """Is ``result`` what a merge without conflicts gives? Compared path by path; Git 2.25 cannot merge without files."""
    our, their, got = (_changes(repo, base, commit) for commit in (ours, theirs, result))
    if got.keys() - our.keys() - their.keys():
        return False
    both = []
    for path in our.keys() | their.keys():
        before = (our.get(path) or their[path])[0]
        mine, other, actual = (side[path][1] if path in side else before for side in (our, their, got))
        if mine == other or other == before:
            expected = mine
        elif mine == before:
            expected = other
        else:
            both.append((before, mine, other, actual))
            continue
        if actual != expected:
            return False
    return all(_is_clean_file_merge(repo, *sides) for sides in both)


def _is_clean_file_merge(
    repo: Path, base: tuple[bytes, str], ours: tuple[bytes, str], theirs: tuple[bytes, str], result: tuple[bytes, str]
) -> bool:
    if any(mode not in _FILES for mode, _ in (base, ours, theirs, result)):
        return False
    if result[0] != (theirs[0] if ours[0] == base[0] else ours[0]):
        return False
    with tempfile.TemporaryDirectory() as folder:
        names = ("ours", "base", "theirs")
        for name, data in zip(names, _read(repo, [ours[1], base[1], theirs[1]]), strict=True):
            (Path(folder) / name).write_bytes(data)
        done = subprocess.run(["git", "merge-file", "-p", *names], cwd=folder, capture_output=True, env=_env(), check=False)
    return done.returncode == 0 and _object_id(b"blob", done.stdout) == result[1]


# --- Checks and refs ---------------------------------------------------------------------------------------------


def stray_paths(repo: Path | str, base: str, commit: str, folders: Iterable[str]) -> list[str]:
    """Paths that ``commit`` changed since ``base`` outside every source folder: there is nowhere to deliver them.

    For display: bytes that are not UTF-8 are escaped.
    """
    repo = _open(repo)
    _need_commits(repo, base, commit)
    inside = tuple(folder.encode() + b"/" for folder in folders)
    out = _git(repo, "diff-tree", "-r", "-z", "--name-only", "--no-renames", "--ignore-submodules=none", base, commit)
    return [path.decode("utf-8", "backslashreplace") for path in out.split(b"\0") if path and not path.startswith(inside)]


def missing_folders(repo: Path | str, commit: str, folders: Sequence[str]) -> list[str]:
    """The source folders that are not in ``commit``, or are something else than a folder there."""
    repo = _open(repo)
    _need_commits(repo, commit)
    return [
        folder for folder, found in zip(folders, _lookup(repo, [f"{commit}:{folder}/" for folder in folders]))
        if not found or found[0] != "tree"
    ]


def move_ref(repo: Path | str, ref: str, new: str | None, old: str | None) -> None:
    """Create (``old`` None), move or delete (``new`` None) a ref under ``refs/bswat/``, only if it is still ``old``."""
    repo = _open(repo)
    if new:
        _need_commits(repo, new)
    if ref.startswith(_KEPT) or not ref.startswith(REF_ROOT) or _run(repo, "check-ref-format", ref).returncode:
        raise ComposeError("ref_not_allowed", f"{ref!r} is not a ref that may be written here")
    _move_refs(repo, [(ref, new, old)])
