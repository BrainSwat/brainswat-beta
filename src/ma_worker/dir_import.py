"""Import a project from a directory on this node (F60).

The operator picks a node and a directory in Studio. This Worker previews it (read only), and after the operator
confirms, pushes exactly the previewed commit to the project's `import/<branch>` staging ref; the Broker adopts it.

- Only directories under the roots in `<local_root>/import.json` are read (default: this account's home
  directory). The file is read on every operation, so an edit applies without a restart. The Broker never sends
  roots or limits.
- The user's directory is never written. A git repository pushes its checked-out commit; any other directory is
  snapshotted into a repository in the Worker's own data directory (`GIT_DIR` there, the work tree on the user's
  directory), byte for byte: no line-ending conversion or filters.
- Only counts, sizes, relative paths and SHAs go back to the Broker (invariant 4).

The Broker uses the same snapshot and write-back for a plain directory on its own machine (`repository_top`,
`snapshot_directory`, `export_to_directory`, `in_the_way`), with its data directory in place of the Worker's.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import posixpath
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

IMPORT_SETTINGS_FILE = "import.json"
DEFAULT_MAX_FILES = 20_000
# The Broker's Git gateway holds a whole push in memory, so the cap is sized for the Broker's RAM.
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
LARGEST_SHOWN = 5
NESTED_SHOWN = 5
# Each Git call; an operation stays within the Broker's import deadline (IMPORT_OPERATION_DEADLINE_SEC, 30 min).
GIT_TIMEOUT_SEC = 600
# A push crosses the network, possibly a slow relay (a 171 MiB push at 70 KB/s takes 40 minutes): it gets hours,
# and git cuts it off once it stalls (below 1 KB/s for 10 minutes). The Broker allows an import 6 hours in all.
PUSH_TIMEOUT_SEC = 5 * 3600
PUSH_STALL_CONFIG = ("-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=600")
IMPORT_AUTHOR = ("BrainSwat import", "import@brainswat.invalid")
# Highest-precedence attributes for the snapshot repository: store every file's bytes as they are.
SNAPSHOT_ATTRIBUTES = "* -text -filter -ident -working-tree-encoding\n"
_GIT_LOCATION_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_PREFIX",
)


class ImportRefused(Exception):
    """A refusal Studio shows as is: `code` selects the translated text, `details` fill it in."""

    def __init__(self, code: str, reason: str, **details: Any) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.details = details

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "reason": self.reason[:1000], **self.details}


@dataclass(frozen=True)
class ImportSettings:
    roots: tuple[str, ...]
    max_files: int
    max_bytes: int
    settings_file: str


def load_import_settings(local_root: Path, *, home: str | None = None) -> ImportSettings:
    path = Path(local_root) / IMPORT_SETTINGS_FILE
    roots: list[str] = [home if home is not None else os.path.expanduser("~")]
    max_files, max_bytes = DEFAULT_MAX_FILES, DEFAULT_MAX_BYTES
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            if "roots" in data:
                roots = data["roots"]
                if not isinstance(roots, list) or not all(isinstance(r, str) and r.strip() for r in roots):
                    raise ValueError('"roots" must be a list of directory paths')
            for key in ("max_files", "max_bytes"):
                if key in data and (isinstance(data[key], bool) or not isinstance(data[key], int) or data[key] < 1):
                    raise ValueError(f'"{key}" must be a positive whole number')
            max_files = int(data.get("max_files", max_files))
            max_bytes = int(data.get("max_bytes", max_bytes))
        except (OSError, ValueError) as exc:
            raise ImportRefused(
                "settings_invalid", f"Import settings file {path} is not valid: {exc}", settings_file=str(path),
            ) from exc
    return ImportSettings(tuple(r.strip() for r in roots), max_files, max_bytes, str(path))


def _within(child: str, parent: str, sep: str) -> bool:
    return child == parent or child.startswith(parent if parent.endswith(sep) else parent + sep)


def check_import_path(
    raw: str, roots: tuple[str, ...] | list[str] | None, worker_root: str, *,
    pathmod: Any = os.path, realpath: Callable[[str], str] | None = None, settings_file: str = "",
) -> str:
    """Resolve `raw` (symlinks, junctions and `..` first) and return it if it lies under one of `roots`.

    Pure apart from `realpath`, so a table test covers both the POSIX and the Windows rules on any platform.
    Refuses relative paths, anything outside every root, and anything overlapping the Worker's own data
    directory (it holds the node's credentials and the snapshot repositories). `roots` None: no root applies (the
    Broker's own machine, where the operator already reaches every directory).
    """
    realpath = realpath or pathmod.realpath
    text = str(raw or "").strip()
    if not text or "\x00" in text or len(text) > 4096:
        raise ImportRefused("not_absolute", "Enter the full path of a directory on the node", path=text[:300])
    expanded = pathmod.expanduser(text)
    absolute = pathmod.isabs(expanded) and (pathmod is not ntpath or bool(ntpath.splitdrive(expanded)[0]))
    if not absolute:
        raise ImportRefused(
            "not_absolute", f"'{text}' is not a full path; enter it from the drive or root", path=text[:300],
        )
    resolved = realpath(expanded)

    def key(path: str) -> str:
        return pathmod.normcase(pathmod.normpath(path))

    target = key(resolved)
    worker = key(realpath(worker_root))
    if _within(target, worker, pathmod.sep) or _within(worker, target, pathmod.sep):
        raise ImportRefused(
            "worker_data",
            f"'{resolved}' overlaps this Worker's data directory {worker_root}, which holds its credentials",
            path=resolved, worker_root=worker_root,
        )
    if roots is not None and not any(
        _within(target, key(realpath(pathmod.expanduser(root))), pathmod.sep) for root in roots
    ):
        raise ImportRefused(
            "outside_roots",
            f"'{resolved}' is outside the directories this node allows importing from ({', '.join(roots)}). "
            f"To allow it, list a parent directory under \"roots\" in {settings_file or IMPORT_SETTINGS_FILE} "
            "on this node",
            path=resolved, roots=list(roots), settings_file=settings_file,
        )
    return resolved


# Windows' drives inside WSL, and the home folders on them.
_WSL_DRIVE = re.compile(r"/mnt/[a-z](?:/users(?:/[^/]+)?)?", re.IGNORECASE)


def too_wide(
    path: str, *, pathmod: Any = os.path, realpath: Callable[[str], str] | None = None, home: str | None = None,
) -> bool:
    """Whether `path` is the home folder, a folder above it or a whole drive. It holds everything a person has, their
    keys and sign-ins included, so it is never opened as one project; projects opened before this was refused go on."""
    def real(some: str) -> str:
        return pathmod.normcase(pathmod.normpath((realpath or pathmod.realpath)(pathmod.expanduser(some))))

    target = real(path)
    return (
        pathmod.dirname(target) == target or _within(real(home or "~"), target, pathmod.sep)
        or (pathmod is posixpath and _WSL_DRIVE.fullmatch(target) is not None)
    )


def _refuse_too_wide(path: str) -> None:
    if too_wide(path):
        raise ImportRefused(
            "too_wide", f"'{path}' is a home folder, a folder above one or a whole drive, not one project; choose the "
            "folder inside it that holds the code", path=path,
        )


# Keys and sign-ins, which no agent needs to read: folders of nothing else, what coding agents keep beside a project's
# own settings, and private keys by their usual names. A plain folder is taken without them; a commit is taken as it is.
KEY_FOLDERS = frozenset((".ssh", ".aws", ".gnupg"))
KEY_PLACES = {".claude": frozenset((".credentials.json", "projects")), ".codex": frozenset(("auth.json", "sessions"))}
_KEY_FILE = re.compile(r".*\.pem|id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?", re.IGNORECASE)
KEYS_SHOWN = 5


def key_file(rel: str) -> str | None:
    """The key file or folder of keys that `rel` ("/" between folders) is or lies in."""
    parts = rel.split("/")
    for depth, part in enumerate(parts, 1):
        name, inside = part.casefold(), depth < len(parts)
        if name in KEY_FOLDERS:
            return "/".join(parts[:depth]) + ("/" if inside else "")
        if inside and parts[depth].casefold() in KEY_PLACES.get(name, ()):
            return "/".join(parts[:depth + 1]) + ("/" if depth + 1 < len(parts) else "")
    return rel if _KEY_FILE.fullmatch(parts[-1]) else None


def key_files_in(path: str, *, seconds: float = 10) -> list[str]:
    """The key files and folders of keys in a folder, to say before it is opened that they stay out of the project.
    It stops looking after `seconds`: what it did not reach is left out all the same."""
    found: list[str] = []
    until = time.monotonic() + seconds
    level = [""]
    while level and time.monotonic() < until and len(found) < 50:
        below: list[str] = []
        for rel in level:
            try:
                with os.scandir(os.path.join(path, rel)) as entries:
                    for entry in entries:
                        folder = entry.is_dir(follow_symlinks=False)
                        if key_file(rel + entry.name):
                            found.append(f"{rel}{entry.name}{'/' if folder else ''}")
                        elif folder and entry.name != ".git" and f"{entry.name}/" not in SKIPPED_DIRS:
                            below.append(f"{rel}{entry.name}/")
            except OSError:
                continue  # not readable: the import itself says so
            if time.monotonic() > until:
                break
        level = below
    return sorted(found)


def _git_env(base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base if base is not None else os.environ)
    for name in _GIT_LOCATION_VARS:
        env.pop(name, None)
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0")
    return env


def _git(
    args: list[str], *, cwd: str | None = None, env: dict[str, str] | None = None, check: bool = True,
    timeout: int = GIT_TIMEOUT_SEC, stdin: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    try:
        proc = subprocess.run(
            ["git", "--no-replace-objects", *args], cwd=cwd, env=env or _git_env(), capture_output=True,
            timeout=timeout, check=False, **({"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}),
        )
    except subprocess.TimeoutExpired as exc:
        raise ImportRefused("git_error", f"git {args[0] if args else ''} took longer than {timeout}s") from exc
    except OSError as exc:
        raise ImportRefused("git_error", f"Could not run git: {exc}") from exc
    if check and proc.returncode:
        detail = proc.stderr.decode("utf-8", "replace").strip()[-500:]
        raise ImportRefused("git_error", f"git {' '.join(a for a in args if not a.startswith('-'))[:80]} failed: {detail}")
    return proc


def repository_top(path: str) -> str | None:
    """The top of the work tree `path` is in, or None for a directory outside any repository."""
    probe = _git(["rev-parse", "--show-toplevel"], cwd=path, check=False)
    if probe.returncode == 0:
        return os.path.realpath(os.fsdecode(probe.stdout.strip()))
    if os.path.lexists(os.path.join(path, ".git")):
        # A repository git refuses to read (another account's, or damaged): never fall back to copying its files.
        detail = probe.stderr.decode("utf-8", "replace").strip()[-500:]
        raise ImportRefused("git_error", f"git cannot read the repository at '{path}': {detail}", path=path)
    return None


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _over_limit(settings: ImportSettings, file_count: int, total_bytes: int, *, git: bool) -> None:
    if file_count <= settings.max_files and total_bytes <= settings.max_bytes:
        return
    hint = (
        "commit fewer files, or raise the limits" if git
        else "add the build output, dependencies and data to .gitignore, or raise the limits"
    )
    raise ImportRefused(
        "over_limit",
        f"{file_count} files, {total_bytes} bytes: over this node's limit of {settings.max_files} files and "
        f"{settings.max_bytes} bytes; {hint} (\"max_files\" / \"max_bytes\" in {settings.settings_file})",
        file_count=file_count, total_bytes=total_bytes, max_files=settings.max_files,
        max_bytes=settings.max_bytes, git=git, settings_file=settings.settings_file,
    )


def _largest(sizes: list[tuple[int, str]]) -> list[dict[str, Any]]:
    return [{"path": rel, "bytes": size} for size, rel in sorted(sizes, key=lambda s: (-s[0], s[1]))[:LARGEST_SHOWN]]


def snapshot_repo(local_root: Path, directory: str) -> Path:
    """Where this Worker keeps the snapshot repository of a directory that is not a git repository."""
    digest = hashlib.sha256(os.path.normcase(os.path.normpath(directory)).encode("utf-8")).hexdigest()[:20]
    return Path(local_root) / "imports" / f"{digest}.git"


def _preview_repository(path: str, settings: ImportSettings) -> dict[str, Any]:
    head = _git(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], cwd=path, check=False)
    if head.returncode:
        raise ImportRefused("no_commits", f"The repository at '{path}' has no commits yet; commit first", path=path)
    commit = head.stdout.decode("ascii").strip()
    branch = _git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=path, check=False)
    sizes: list[tuple[int, str]] = []
    # A subdirectory that is a repository of its own (a submodule, or one added with `git add` by mistake) is
    # only a link in the commit: its files are not imported, so the preview names it.
    nested: list[str] = []
    for entry in _git(["ls-tree", "-r", "-l", "-z", commit], cwd=path).stdout.split(b"\0"):
        if not entry:
            continue
        meta, _, name = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) >= 4 and fields[1] == b"blob":
            sizes.append((int(fields[3]), name.decode("utf-8", "replace")))
        elif len(fields) >= 2 and fields[1] == b"commit":
            nested.append(name.decode("utf-8", "replace") + "/")
    # --no-optional-locks: reading the status must not refresh (write) the repository's index.
    status = _git(
        ["--no-optional-locks", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=normal"], cwd=path,
    ).stdout
    uncommitted = sum(1 for item in status.split(b"\0") if item)
    objects = 0
    for line in _git(["count-objects", "-v"], cwd=path).stdout.decode("ascii", "replace").splitlines():
        name, _, value = line.partition(":")
        if name in ("size", "size-pack"):
            objects += int(value.strip() or 0) * 1024
    total = sum(size for size, _ in sizes)
    # The push carries the history, not only the checked-out files.
    _over_limit(settings, len(sizes), max(total, objects), git=True)
    return {
        "source": "git", "path": path, "commit": commit,
        "head_branch": branch.stdout.decode("utf-8", "replace").strip() or None if branch.returncode == 0 else None,
        "uncommitted": uncommitted, "nested_repos": nested[:NESTED_SHOWN], "nested_repo_count": len(nested),
        "file_count": len(sizes), "total_bytes": total, "history_bytes": objects, "largest": _largest(sizes),
    }


def _long_path(path: str) -> str:
    """Windows reads paths over 260 characters only in the extended form (git itself uses core.longpaths)."""
    if os.name == "nt" and len(path) >= 240 and not path.startswith("\\\\?\\"):
        path = os.path.normpath(path)  # the extended form takes backslashes only; git lists with "/"
        return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path
    return path


def _escape_exclude(rel: str) -> str:
    escaped = "".join("\\" + ch if ch in "\\*?[" else ch for ch in rel)
    stripped = escaped.rstrip(" ")
    return stripped + "\\ " * (len(escaped) - len(stripped))


# Installed or generated files that no one wants as project code: left out of a plain folder without a .gitignore too.
SKIPPED_DIRS = ("node_modules/", ".venv/", "venv/", "__pycache__/", ".tox/", ".mypy_cache/", ".pytest_cache/", ".gradle/",
                ".next/", ".nuxt/", ".DS_Store")
OPTIONS_TRAILER = "BrainSwat-Folder"


def repositories_in(path: str) -> list[str]:
    """The repositories inside a folder, up to three levels down, as relative paths with "/"; the folder's own `.git`
    is not one of them, and a repository inside a repository is not looked for."""
    found: list[str] = []
    level = [""]
    for _depth in range(3):
        below: list[str] = []
        for rel in level:
            try:
                with os.scandir(os.path.join(path, rel)) as entries:
                    folders = [entry for entry in entries if entry.is_dir(follow_symlinks=False)]
            except OSError:
                continue  # not readable: the import itself says so
            for entry in folders:
                name = f"{rel}{entry.name}/"
                if os.path.lexists(os.path.join(entry.path, ".git")):
                    found.append(name[:-1])
                elif f"{entry.name}/" not in SKIPPED_DIRS and not entry.name.startswith("."):
                    below.append(name)
        level = below[:2000]
    return sorted(found)


def _snapshot_options(repo: Path, parent: str | None, *, include_nested: bool) -> dict[str, bool]:
    """How this folder is read: decided at a project's import and written into that commit, so that every later sync
    of the project reads the same files, whatever other projects were opened from the folder. A project imported
    before this existed says nothing and is read as it was then."""
    if parent is None:
        return {"nested": include_nested, "skip": True, "keys": False}
    noted = _git(["--git-dir", str(repo), "log", "-1", "--format=%B", f"--grep=^{OPTIONS_TRAILER}:", parent, "--"]).stdout
    line = next((ln for ln in noted.decode("utf-8", "replace").splitlines() if ln.startswith(f"{OPTIONS_TRAILER}:")), "")
    words = line.partition(":")[2].split()
    return {"nested": "nested" in words, "skip": "skip-dependencies" in words, "keys": "skip-keys" not in words}


def _files_of_nested(path: str, nested: list[str]) -> list[str]:
    """The files of the repositories inside a folder, as they are on the disk, by each one's own ignore rules."""
    files: list[str] = []
    for prefix in nested:
        inner = os.path.join(path, prefix)
        listed = _git(["ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=inner).stdout
        for raw in dict.fromkeys(listed.split(b"\0")):
            rel = os.fsdecode(raw)
            full = _long_path(os.path.join(inner, rel))
            # A deleted file is still listed; a repository inside this one is listed as a directory.
            if rel and not rel.endswith("/") and (os.path.islink(full) or os.path.isfile(full)):
                files.append(prefix + rel)
    return files


def _add_nested(repo: Path, path: str, files: list[str]) -> None:
    """Put files of nested repositories in the index. `git add` would record each repository as a link instead."""
    lines: list[bytes] = []
    regular = []
    for rel in files:
        full = _long_path(os.path.join(path, rel))
        if os.path.islink(full):
            sha = _git(["--git-dir", str(repo), "hash-object", "-w", "--stdin"],
                       stdin=os.fsencode(os.readlink(full))).stdout.strip()
            lines.append(b"120000 " + sha + b"\t" + os.fsencode(rel))
        elif "\n" in rel:
            raise ImportRefused("git_error", f"A file name with a line break cannot be imported: {rel!r}")
        else:
            regular.append(rel)
    if regular:
        names = b"".join(os.fsencode(_long_path(os.path.join(path, rel))) + b"\n" for rel in regular)
        shas = _git(["--git-dir", str(repo), "hash-object", "-w", "--no-filters", "--stdin-paths"], stdin=names).stdout
        for rel, sha in zip(regular, shas.split(), strict=True):
            runs = os.name != "nt" and os.stat(os.path.join(path, rel)).st_mode & 0o100
            lines.append((b"100755 " if runs else b"100644 ") + sha + b"\t" + os.fsencode(rel))
    _git(["--git-dir", str(repo), "update-index", "-z", "--index-info"], stdin=b"".join(line + b"\0" for line in lines))


def snapshot_directory(
    path: str, settings: ImportSettings, local_root: Path, *, inside_repo: str | None, parent: str | None = None,
    parent_source: tuple[str, str] | None = None, parent_env: dict[str, str] | None = None, include_nested: bool = False,
) -> dict[str, Any]:
    """Snapshot the directory as a commit of the snapshot repository (`refs/heads/preview`). With `parent` (B136: a
    sync), the commit is a child of the commit the directory last held, fetched first from `parent_source` (remote,
    ref; `parent_env` for its credential) when the snapshot repository lacks it; `changed` says whether the files
    differ from that commit's. `include_nested` (at the import; a sync follows it): the files of the repositories
    inside the folder belong to the project too. Never writes the directory."""
    repo = snapshot_repo(local_root, path)
    if not (repo / "HEAD").is_file():
        repo.parent.mkdir(parents=True, exist_ok=True)
        _git(["init", "--quiet", "--bare", str(repo)])
        for key, value in (("core.autocrlf", "false"), ("core.longpaths", "true"), ("core.safecrlf", "false")):
            _git(["--git-dir", str(repo), "config", key, value])
    (repo / "info").mkdir(exist_ok=True)
    (repo / "info" / "attributes").write_text(SNAPSHOT_ATTRIBUTES, encoding="utf-8")
    if parent and _git(
        ["--git-dir", str(repo), "cat-file", "-e", f"{parent}^{{commit}}"], check=False,
    ).returncode and parent_source:
        _git(["--git-dir", str(repo), *PUSH_STALL_CONFIG, "fetch", "--no-tags", "--quiet", parent_source[0],
              f"+{parent_source[1]}:refs/heads/base"], env=_git_env(parent_env), timeout=PUSH_TIMEOUT_SEC)
    if parent and _git(["--git-dir", str(repo), "cat-file", "-e", f"{parent}^{{commit}}"], check=False).returncode:
        raise ImportRefused("git_error", f"The commit '{parent[:12]}' the directory last held is not available")
    options = _snapshot_options(repo, parent, include_nested=include_nested)
    skipped = "".join(f"{name}\n" for name in SKIPPED_DIRS) if options["skip"] else ""
    (repo / "info" / "exclude").write_text(skipped, encoding="utf-8")
    (repo / "index").unlink(missing_ok=True)  # every snapshot starts empty, so removed files drop out
    tree_args = ["--git-dir", str(repo), "--work-tree", path]
    listed = _git([*tree_args, "ls-files", "-z", "--others", "--exclude-standard"], cwd=path).stdout
    sizes: list[tuple[int, str]] = []
    outside: list[str] = []
    keys: dict[str, list[str]] = {}  # each key file or folder of keys, and its files
    gitignore = False
    base = os.path.normcase(os.path.normpath(path))
    entries = [os.fsdecode(raw) for raw in listed.split(b"\0") if raw]
    nested = [rel for rel in entries if rel.endswith("/")]  # repositories inside: git would record only a link to each
    of_nested = _files_of_nested(path, nested) if options["nested"] else []
    inside_nested: list[str] = []
    for index, rel in enumerate([*(rel for rel in entries if not rel.endswith("/")), *of_nested]):
        if not options["keys"] and (key := key_file(rel)):
            keys.setdefault(key, []).append(rel)
            continue
        real = os.path.normcase(os.path.normpath(os.path.realpath(os.path.join(path, rel))))
        if not _within(real, base, os.sep):
            outside.append(rel)  # reached through a symlink or junction: not inside the allowed directory
            continue
        try:
            size = os.lstat(_long_path(os.path.join(path, rel))).st_size
        except OSError:
            continue  # removed while listing; `add` below skips it too
        gitignore = gitignore or rel == ".gitignore" or rel.endswith("/.gitignore")
        sizes.append((size, rel))
        if index >= len(entries) - len(nested):
            inside_nested.append(rel)
    total = sum(size for size, _ in sizes)
    _over_limit(settings, len(sizes), total, git=False)
    if nested or outside or keys:
        (repo / "info" / "exclude").write_text(
            skipped + "".join(f"/{_escape_exclude(rel)}\n" for rel in (*nested, *outside, *keys)), encoding="utf-8",
        )
    _git([*tree_args, "add", "--all", "--", "."], cwd=path)
    if keys:  # a `.gitignore` that names one with "!" is stronger than the list above
        _git([*tree_args, "update-index", "--force-remove", "-z", "--stdin"], cwd=path,
             stdin=b"".join(os.fsencode(rel) + b"\0" for files in keys.values() for rel in files))
    if inside_nested:
        _add_nested(repo, path, inside_nested)
    tree = _git([*tree_args, "write-tree"], cwd=path).stdout.decode("ascii").strip()
    name, email = IMPORT_AUTHOR
    env = _git_env()
    env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    parents: list[str] = []
    changed = True
    if parent:
        known = _git(["--git-dir", str(repo), "rev-parse", "--verify", "--quiet", f"{parent}^{{tree}}"], check=False)
        if known.returncode:
            raise ImportRefused("git_error", f"The commit '{parent[:12]}' the directory last held is not available")
        parents = ["-p", parent]
        changed = known.stdout.decode("ascii").strip() != tree
    message = f"{'Snapshot' if parent else 'Import'} of {os.path.basename(path) or path}"
    if parent is None:
        message += f"\n\n{OPTIONS_TRAILER}: skip-dependencies{' nested' if options['nested'] else ''} skip-keys"
    commit = _git(
        ["--git-dir", str(repo), "commit-tree", tree, *parents, "-m", message], env=env,
    ).stdout.decode("ascii").strip()
    _git(["--git-dir", str(repo), "update-ref", "refs/heads/preview", commit])  # keep it until the push
    return {
        "source": "directory", "path": path, "commit": commit, "inside_repo": inside_repo, "changed": changed,
        "file_count": len(sizes), "total_bytes": total, "largest": _largest(sizes), "gitignore": gitignore,
        "nested_repos": nested[:NESTED_SHOWN], "nested_repo_count": len(nested),
        "outside_links": outside[:NESTED_SHOWN], "outside_link_count": len(outside),
        "key_files": sorted(keys)[:KEYS_SHOWN], "key_file_count": len(keys),
    }


def _resolve(raw_path: str, local_root: Path, *, new: bool = False) -> tuple[str, ImportSettings]:
    settings = load_import_settings(local_root)
    path = check_import_path(raw_path, settings.roots, str(local_root), settings_file=settings.settings_file)
    if new:
        _refuse_too_wide(path)
    if not os.path.isdir(path):
        raise ImportRefused("not_found", f"No directory at '{path}' on this node", path=path)
    return path, settings


def preview_import(raw_path: str, local_root: Path) -> dict[str, Any]:
    """Describe what an import of `raw_path` would push, and pin it as a commit. Never writes the directory."""
    path, settings = _resolve(raw_path, local_root, new=True)
    top = repository_top(path)
    if top is not None and _same_path(top, path):
        preview = _preview_repository(path, settings)
    else:
        preview = snapshot_directory(path, settings, local_root, inside_repo=top)
    return {**preview, "limits": {"max_files": settings.max_files, "max_bytes": settings.max_bytes}}


def push_import(
    raw_path: str, local_root: Path, *, commit: str, remote_url: str, ref: str, auth_env: dict[str, str],
) -> dict[str, Any]:
    """Push the commit the operator confirmed, and nothing else, to `ref` (the project's import staging ref)."""
    path, _settings = _resolve(raw_path, local_root, new=True)
    top = repository_top(path)
    if top is not None and _same_path(top, path):
        head = _git(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], cwd=path, check=False)
        if head.stdout.decode("ascii", "replace").strip() != commit:
            raise ImportRefused(
                "changed", f"The repository at '{path}' moved to another commit after the preview; preview again",
                path=path,
            )
        repo_args, source = ["-C", path], "git"
    else:
        repo = snapshot_repo(local_root, path)
        present = _git(["--git-dir", str(repo), "cat-file", "-e", f"{commit}^{{commit}}"], check=False)
        if present.returncode:
            raise ImportRefused("changed", f"The preview of '{path}' is no longer on this node; preview again", path=path)
        repo_args, source = ["--git-dir", str(repo)], "directory"
    _push_commit(repo_args, commit, remote_url, ref, auth_env)
    return {"commit": commit, "ref": ref, "path": path, "source": source}


def _push_commit(repo_args: list[str], commit: str, remote_url: str, ref: str, auth_env: dict[str, str]) -> None:
    # The Worker's own credential (GIT_ASKPASS, no credential helpers). None of the user repository's push settings
    # apply: no hooks, tags (push.followTags), signing (push.gpgSign), submodule pushes or push options.
    _git(
        [*repo_args, "-c", "push.pushOption=", *PUSH_STALL_CONFIG, "push", "--no-verify", "--quiet",
         "--no-follow-tags", "--no-signed", "--recurse-submodules=no", remote_url, f"+{commit}:{ref}"],
        env=_git_env(auth_env), timeout=PUSH_TIMEOUT_SEC,
    )


def sync_from_node_directory(
    raw_path: str, local_root: Path, *, base_commit: str, remote_url: str, ref: str, auth_env: dict[str, str],
    merge: bool = False, plain: bool = False, parent: str = "", integration_ref: str = "",
) -> dict[str, Any]:
    """Push the repository's checked-out commit when it builds on `base_commit` (the project's integration commit),
    so the Broker can fast-forward to it. Uncommitted changes stay behind; the repository is not changed.

    B136: with `merge`, a checked-out commit that does not build on it is pushed too (the Broker merges it, or reports
    the conflict), unless the integration branch already contains it. With `plain`, the directory is a plain folder:
    it is snapshotted as a child of `parent` (the commit it last held, fetched from `integration_ref` when missing)
    and that snapshot is pushed when its files changed. The folder is never written."""
    path, settings = _resolve(raw_path, local_root)
    top = repository_top(path)
    if plain:
        if top is not None and _same_path(top, path):
            raise ImportRefused("kind_changed", f"'{path}' is a git repository now; it was imported as plain files",
                                path=path)
        snapshot = snapshot_directory(
            path, settings, local_root, inside_repo=top, parent=parent,
            parent_source=(remote_url, integration_ref) if integration_ref else None, parent_env=auth_env,
        )
        if not snapshot["changed"]:
            return {"source": "directory", "commit": parent, "up_to_date": True, "commits": 0, "path": path}
        _push_commit(["--git-dir", str(snapshot_repo(local_root, path))], snapshot["commit"], remote_url, ref, auth_env)
        return {"source": "directory", "commit": snapshot["commit"], "up_to_date": False, "commits": 1, "path": path,
                "file_count": snapshot["file_count"]}
    if top is None or not _same_path(top, path):
        raise ImportRefused("kind_changed", f"'{path}' is no longer a git repository; nothing was synced", path=path)
    head = _git(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], cwd=path, check=False)
    commit = head.stdout.decode("ascii", "replace").strip()
    status = _git(
        ["--no-optional-locks", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=normal"], cwd=path,
    ).stdout
    uncommitted = sum(1 for item in status.split(b"\0") if item)
    if commit == base_commit:
        return {"source": "git", "commit": commit, "up_to_date": True, "commits": 0, "uncommitted": uncommitted, "path": path}
    if merge and not head.returncode:
        if _git(["merge-base", "--is-ancestor", commit, base_commit], cwd=path, check=False).returncode == 0:
            # The integration branch already contains the checked-out commit: nothing new here.
            return {"source": "git", "commit": commit, "up_to_date": True, "commits": 0, "uncommitted": uncommitted,
                    "path": path}
        _push_commit(["-C", path], commit, remote_url, ref, auth_env)
        return {"source": "git", "commit": commit, "up_to_date": False, "commits": None, "uncommitted": uncommitted,
                "path": path}
    if head.returncode or _git(
        ["merge-base", "--is-ancestor", base_commit, commit], cwd=path, check=False,
    ).returncode:
        # Also when the repository lacks the commit: the integration branch has work the node has not taken back.
        raise ImportRefused(
            "not_fast_forward",
            f"The commit checked out in '{path}' does not build on the integration branch ({base_commit[:12]}): take "
            "the integration branch back, merge agent/integration there, then sync",
            path=path,
        )
    count = _git(["rev-list", "--count", f"{base_commit}..{commit}"], cwd=path).stdout.decode("ascii").strip()
    _push_commit(["-C", path], commit, remote_url, ref, auth_env)
    return {
        "source": "git", "commit": commit, "up_to_date": False, "commits": int(count or 0),
        "uncommitted": uncommitted, "path": path,
    }


EXPORT_BRANCH = "agent/integration"
EXPORT_REF = f"refs/heads/{EXPORT_BRANCH}"


def _fetch_integration(
    repo_args: list[str], remote_url: str, remote_ref: str, commit: str, auth_env: dict[str, str],
) -> None:
    """Fetch the Broker's integration branch (its history included) and check it contains `commit`."""
    _git(
        [*repo_args, *PUSH_STALL_CONFIG, "fetch", "--no-tags", "--no-recurse-submodules", "--quiet", remote_url,
         remote_ref],
        env=_git_env(auth_env), timeout=PUSH_TIMEOUT_SEC,
    )
    if _git([*repo_args, "cat-file", "-e", f"{commit}^{{commit}}"], check=False).returncode:
        raise ImportRefused("git_error", f"The Broker's integration branch no longer contains {commit[:12]}")


def _export_to_repository(
    path: str, commit: str, remote_url: str, remote_ref: str, auth_env: dict[str, str],
) -> dict[str, Any]:
    """Update the repository's `agent/integration` branch to `commit` (fast-forward only); the checkout is not
    touched, as with the export to a repository on the Broker's machine."""
    if _git(["-C", path, "symbolic-ref", "--quiet", EXPORT_REF], check=False).returncode == 0:
        raise ImportRefused(
            "symbolic_ref", f"'{EXPORT_BRANCH}' in '{path}' points at another branch; it was not changed", path=path,
        )
    for line in _git(["worktree", "list", "--porcelain"], cwd=path).stdout.decode("utf-8", "replace").splitlines():
        if line == f"branch {EXPORT_REF}":
            raise ImportRefused(
                "checked_out", f"'{EXPORT_BRANCH}' is checked out in '{path}'; check out another branch first",
                path=path,
            )
    _fetch_integration(["-C", path], remote_url, remote_ref, commit, auth_env)
    old = _git(["-C", path, "rev-parse", "--verify", "--quiet", f"{EXPORT_REF}^{{commit}}"], check=False)
    old_commit = old.stdout.decode("ascii", "replace").strip() if old.returncode == 0 else None
    if old_commit and old_commit != commit and _git(
        ["-C", path, "merge-base", "--is-ancestor", old_commit, commit], check=False,
    ).returncode:
        raise ImportRefused(
            "diverged", f"'{EXPORT_BRANCH}' in '{path}' has commits of its own; it was not changed", path=path,
        )
    _git(["-C", path, "update-ref", "--no-deref", EXPORT_REF, commit, old_commit or ""])
    return {"source": "git", "branch": EXPORT_BRANCH, "old_commit": old_commit, "new_commit": commit}


def export_to_directory(
    path: str, local_root: Path, commit: str, base_commit: str, remote_url: str, remote_ref: str,
    auth_env: dict[str, str],
) -> dict[str, Any]:
    """Make the directory's project files match `commit`: every file of the commit is written as stored (local
    edits to them are overwritten), and files the project removed since `base_commit` (the last import or
    take-back) are deleted. Files the project never contained are left alone."""
    repo = snapshot_repo(local_root, path)
    if not (repo / "HEAD").is_file():
        repo.parent.mkdir(parents=True, exist_ok=True)
        _git(["init", "--quiet", "--bare", str(repo)])
        for key, value in (("core.autocrlf", "false"), ("core.longpaths", "true"), ("core.safecrlf", "false")):
            _git(["--git-dir", str(repo), "config", key, value])
    (repo / "info").mkdir(exist_ok=True)
    (repo / "info" / "attributes").write_text(SNAPSHOT_ATTRIBUTES, encoding="utf-8")
    _fetch_integration(["--git-dir", str(repo)], remote_url, remote_ref, commit, auth_env)
    files = _tree_files(repo, commit)
    removed: list[str] = []
    project_files: set[str] = set()
    if _git(["--git-dir", str(repo), "cat-file", "-e", f"{base_commit}^{{commit}}"], check=False).returncode == 0:
        project_files = set(_tree_files(repo, base_commit))
        diff = _git(["--git-dir", str(repo), "diff", "--name-only", "--no-renames", "--diff-filter=D", "-z",
                     base_commit, commit]).stdout
        removed = [os.fsdecode(raw) for raw in diff.split(b"\0") if raw]
    blocked = in_the_way(path, files, project_files)
    if blocked:
        raise ImportRefused(
            "in_the_way",
            f"Not the project's, but in the way of its files in '{path}': {', '.join(blocked[:NESTED_SHOWN])}; "
            "move them and take back again. Nothing was written",
            path=path, blocked=blocked[:NESTED_SHOWN], blocked_count=len(blocked),
        )
    tree_args = ["--git-dir", str(repo), "--work-tree", path]
    (repo / "index").unlink(missing_ok=True)
    # Writes every file of the commit; git refuses to write through a symlink or outside the work tree.
    _git([*tree_args, "checkout", "--quiet", commit, "--", "."], cwd=path)
    # Keep it referenced: the next take-back diffs against it, and git's gc drops unreferenced commits.
    _git(["--git-dir", str(repo), "update-ref", "refs/heads/exported", commit])
    base = os.path.normcase(os.path.normpath(path))
    by_fold: dict[str, list[str]] = {}
    for rel in files:
        by_fold.setdefault(rel.casefold(), []).append(rel)
    deleted = 0
    for rel in removed:
        target = os.path.join(path, rel)
        if any(_same_file(target, os.path.join(path, kept)) for kept in by_fold.get(rel.casefold(), ()) if kept != rel):
            continue  # renamed only in case: on a case-insensitive file system that is the file just written
        real = os.path.normcase(os.path.normpath(os.path.realpath(target)))
        if _within(real, base, os.sep) and os.path.isfile(target) and not os.path.islink(os.path.dirname(target)):
            os.remove(_long_path(target))
            deleted += 1
    return {"source": "directory", "new_commit": commit, "files": len(files), "deleted": deleted}


def _tree_files(repo: Path, commit: str) -> list[str]:
    listed = _git(["--git-dir", str(repo), "ls-tree", "-r", "-z", "--name-only", commit]).stdout
    return [os.fsdecode(raw) for raw in listed.split(b"\0") if raw]


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(_long_path(a), _long_path(b))
    except OSError:
        return False


def in_the_way(path: str, files: list[str], project_files: set[str]) -> list[str]:
    """What a forced checkout of `files` would remove although the project never had it: a directory where a file
    goes (with whatever the user keeps in it), a file or link where a directory goes, or a key file that was left out."""
    blocked: list[str] = []
    checked: set[str] = set()
    for rel in files:
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            prefix = "/".join(parts[:depth])
            if prefix in checked:
                continue
            checked.add(prefix)
            full = _long_path(os.path.join(path, *parts[:depth]))
            if os.path.lexists(full) and (os.path.islink(full) or not os.path.isdir(full)) and prefix not in project_files:
                blocked.append(prefix)
        full = _long_path(os.path.join(path, *parts))
        if (os.path.isdir(full) and not os.path.islink(full)) or (
            rel not in project_files and key_file(rel) and os.path.lexists(full)
        ):
            blocked.append(rel)
    return blocked


def export_to_node_directory(
    raw_path: str, local_root: Path, *, commit: str, base_commit: str, is_git: bool, remote_url: str,
    integration_branch: str, auth_env: dict[str, str],
) -> dict[str, Any]:
    """Take the project's integration branch back to the directory it was imported from (F60 point 6). In a
    repository it becomes the `agent/integration` branch, as with a repository on the Broker's machine."""
    remote_ref = f"refs/heads/{integration_branch}"
    path, _settings = _resolve(raw_path, local_root)
    top = repository_top(path)
    now_git = top is not None and _same_path(top, path)
    if now_git != is_git:
        raise ImportRefused(
            "kind_changed",
            f"'{path}' {'is' if now_git else 'is no longer'} a git repository; it was imported "
            f"{'as one' if is_git else 'as plain files'}, so nothing was written",
            path=path,
        )
    if is_git:
        return {**_export_to_repository(path, commit, remote_url, remote_ref, auth_env), "path": path}
    return {
        **export_to_directory(path, local_root, commit, base_commit, remote_url, remote_ref, auth_env), "path": path,
    }
