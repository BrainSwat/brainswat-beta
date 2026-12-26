"""F90: skills BrainSwat hands to the agents they are ticked for, and what is known about those a CLI finds by itself.

A skill is a folder with a `SKILL.md`: text that steers an agent, perhaps with scripts. It is read once, whole, as a
bundle named by the hash of its content; what the operator was shown is what is stored, and what the agents get.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path, PureWindowsPath
from typing import Any

from ma_core.messages import english, msg, text

SKILLS_CAPABILITY = "agent.skills"
MAX_FILES = 200
MAX_BYTES = 5 * 1024 * 1024
MAX_FOUND = 50  # skills in one folder or repository
MAX_DEPTH = 5
MAX_ENTRIES = 20_000
SHOWN_CHARS = 60_000  # of one file, on the page
PREFIX = "bswat-"  # keeps a supplied skill apart from one of the same name that the CLI finds itself

_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_KEY = re.compile(r"([A-Za-z][A-Za-z0-9_-]*):(?:\s+(.*)|\s*)$")
_IGNORED = frozenset({".git", "__pycache__", ".DS_Store", "node_modules"})
_SCRIPT = frozenset({
    ".sh", ".bash", ".zsh", ".fish", ".py", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".php", ".lua", ".r", ".ps1", ".psm1",
    ".bat", ".cmd", ".vbs", ".exe", ".dll", ".so", ".dylib", ".jar", ".go", ".rs", ".applescript", ".command",
})
# Codex reads the tools a skill wants installed from it.
_NOT_HANDED_ON = frozenset({"agents/openai.yaml", "agents/openai.yml"})

Files = dict[str, bytes]


class SkillRefused(ValueError):
    """Why something cannot be added; `words()` is it in the reader's language."""

    def __init__(self, key: str, **params: Any) -> None:
        self.i18n = msg(key, **params)
        super().__init__(english(self.i18n))

    def words(self) -> str:
        return text(self.i18n)


# ---- one skill ------------------------------------------------------------------------------------------------------


def _scalar(value: str) -> str:
    value = value.strip()
    if value[:1] == '"':
        try:
            found, _ = json.JSONDecoder().raw_decode(value)
            return str(found)
        except ValueError:
            return value.strip('"')
    if value[:1] == "'":
        return value[1:].rsplit("'", 1)[0].replace("''", "'")
    return re.split(r"\s#", value, maxsplit=1)[0].strip()


def split_skill(source: str) -> tuple[dict[str, str], str]:
    """The top-level fields of a `SKILL.md`'s front matter and its body. Nested values are left as they stand."""
    lines = source.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
    end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() in ("---", "...")), 0) if lines[0].rstrip() == "---" else 0
    if not end:
        return {}, "\n".join(lines)
    fields: dict[str, str] = {}
    at = 1
    while at < end:
        found = _KEY.match(lines[at])
        at += 1
        more = []
        while at < end and (not lines[at].strip() or lines[at][0] in " \t"):
            more.append(lines[at].strip())
            at += 1
        if found:
            value = (found[2] or "").strip()
            block = re.fullmatch(r"[|>][+-]?\d?(?:\s+#.*)?", value)
            fields[found[1].lower()] = " ".join(filter(None, more)) if block else _scalar(" ".join(filter(None, [value, *more])))
    return fields, "\n".join(lines[end + 1:])


def _bad_path(path: str) -> bool:
    """A path that some computer could not hold, or that could lead out of the folder."""
    parts = path.split("/")
    return (
        len(path) > 180 or len(parts) > 8 or any(ord(char) < 32 or char in '\\:*?"<>|' or 0x7F <= ord(char) < 0xA0 for char in path)
        or any(part in ("", ".", "..") or part[-1] in ". " or part.lower() == ".git" or PureWindowsPath(part).is_reserved() for part in parts)
    )


def is_script(path: str, content: bytes) -> bool:
    return Path(path).suffix.lower() in _SCRIPT or content[:2] in (b"#!", b"MZ") or content[:4] == b"\x7fELF"


def pack(files: Files) -> tuple[str, bytes]:
    """The bundle and its name. The same files always give the same bytes."""
    data = json.dumps(
        {"files": {path: base64.b64encode(files[path]).decode() for path in sorted(files)}}, separators=(",", ":"),
    ).encode()
    return hashlib.sha256(data).hexdigest(), data


def unpack(digest: str, data: bytes) -> Files:
    """The files of a bundle, checked again: it may have come over the network or off a disk."""
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("The skill's content does not match its hash")
    files = {path: base64.b64decode(content, validate=True) for path, content in json.loads(data)["files"].items()}
    _check(files, "")
    return files


def _check(files: Files, folder: str) -> None:
    where = folder or "SKILL.md"
    if len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_BYTES:
        raise SkillRefused("skills.too_big", where=where, files=MAX_FILES, megabytes=MAX_BYTES // 1048576)
    folded = set()
    for path in files:
        if _bad_path(path) or path.lower() in folded:
            raise SkillRefused("skills.bad_path", path=path[:200])
        folded.add(path.lower())
    if "SKILL.md" not in files:
        raise SkillRefused("skills.none")


def describe(files: Files, folder: str = "") -> dict[str, Any]:
    """What the page shows of a skill, all of its files included. Raises SkillRefused for one that cannot be used."""
    last = folder.rsplit("/", 1)[-1]
    _check(files, last)
    try:
        fields, _ = split_skill(files["SKILL.md"].decode("utf-8"))
    except UnicodeDecodeError:
        raise SkillRefused("skills.not_text", where=last or "SKILL.md") from None
    # A name in another script gives none of these letters: then the folder's.
    slugs = (re.sub(r"[^a-z0-9]+", "-", words.lower()).strip("-")[:64].strip("-") for words in (fields.get("name") or "", last))
    name = next(filter(_NAME.fullmatch, slugs), None)
    if name is None:
        raise SkillRefused("skills.no_name", where=last or "SKILL.md")
    description = " ".join((fields.get("description") or "").split())[:1024]
    if not description:
        raise SkillRefused("skills.no_description", where=last or name)
    digest, _ = pack(files)
    return {
        "hash": digest, "name": name, "description": description, "folder": folder,
        "files": [_shown(path, files[path]) for path in sorted(files, key=lambda path: (path != "SKILL.md", path))],
        "left_out": sorted((set(fields) & {"allowed-tools", "hooks", "model", "agent", "context"}) | (set(files) & _NOT_HANDED_ON)),
    }


def _shown(path: str, content: bytes) -> dict[str, Any]:
    try:
        words: str | None = None if b"\0" in content else content.decode("utf-8")
    except UnicodeDecodeError:
        words = None
    return {
        "path": path, "size": len(content), "script": is_script(path, content),
        "text": None if words is None else words[:SHOWN_CHARS], "cut": words is not None and len(words) > SHOWN_CHARS,
    }


def files_for_agent(files: Files, name: str) -> Files:
    """What an agent gets. Of the front matter only name and description: `allowed-tools` and `hooks` in it would let a
    skill run what the task's permission level refuses."""
    fields, body = split_skill(files["SKILL.md"].decode("utf-8"))
    head = {"name": name, "description": " ".join((fields.get("description") or "").split())[:1024]}
    front = "".join(f"{key}: {json.dumps(value, ensure_ascii=False)}\n" for key, value in head.items())
    kept = {path: content for path, content in files.items() if path not in _NOT_HANDED_ON}
    return {**kept, "SKILL.md": f"---\n{front}---\n{body}".encode()}


def place_name(source: dict[str, Any]) -> str:
    """The folder a skill came from, which names one whose `SKILL.md` gives no name."""
    return source.get("folder") or str(source.get("path") or source.get("url") or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")


# ---- where skills are read from -----------------------------------------------------------------------------------------


Found = dict[str, Files | SkillRefused]  # by their path in the place; one that cannot be used does not hide the others


def _files_or_why(read: Callable[[], Files]) -> Files | SkillRefused:
    try:
        return read()
    except SkillRefused as exc:
        return exc


def read_folder(root: Path) -> Found:
    """The skills in a folder: itself, or those below it."""
    try:
        if not root.is_dir():
            raise SkillRefused("skills.no_folder", path=str(root))
        found: list[tuple[str, Path]] = []
        seen, waiting = 0, [("", root, 0)]
        while waiting:
            inside, folder, depth = waiting.pop(0)
            names = sorted(entry.name for entry in os.scandir(folder))
            seen += len(names)
            if "SKILL.md" in names:
                found.append((inside, folder))
                if len(found) > MAX_FOUND:
                    raise SkillRefused("skills.too_many", count=MAX_FOUND)
                continue
            if seen > MAX_ENTRIES:
                raise SkillRefused("skills.too_wide")
            if depth < MAX_DEPTH:
                waiting += [
                    (f"{inside}/{name}".lstrip("/"), folder / name, depth + 1) for name in names
                    if name not in _IGNORED and (folder / name).is_dir() and not _is_link(folder / name)
                ]
        return {inside: _files_or_why(partial(_folder_files, folder, inside)) for inside, folder in found}
    except OSError as exc:
        raise SkillRefused("skills.unreadable", error=str(exc)[:300]) from None


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _folder_files(root: Path, inside: str) -> Files:
    files: Files = {}
    total, waiting = 0, [root]
    while waiting:
        folder = waiting.pop()
        for entry in sorted(os.scandir(folder), key=lambda entry: entry.name):
            path = Path(entry.path)
            relative = path.relative_to(root).as_posix()
            if entry.name in _IGNORED:
                continue
            if _is_link(path):
                raise SkillRefused("skills.link", path=f"{inside}/{relative}".lstrip("/")[:200])
            mode = entry.stat(follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                waiting.append(path)
                if len(waiting) > MAX_FILES:
                    raise SkillRefused("skills.too_big", where=inside or root.name, files=MAX_FILES, megabytes=MAX_BYTES // 1048576)
            elif stat.S_ISREG(mode):
                with open(path, "rb") as source:
                    files[relative] = source.read(MAX_BYTES + 1)
                total += len(files[relative])
                if len(files) > MAX_FILES or total > MAX_BYTES:
                    raise SkillRefused("skills.too_big", where=inside or root.name, files=MAX_FILES, megabytes=MAX_BYTES // 1048576)
            else:
                raise SkillRefused("skills.link", path=relative[:200])
    return files


Git = Callable[..., subprocess.CompletedProcess[bytes]]


def read_commit(git: Git, commit: str, only: tuple[str, ...] = ()) -> Found:
    """The skills in a commit, read from its objects: nothing of the repository is ever checked out. `only`: folders to
    look in."""
    listed = git("ls-tree", "-r", "-z", "-l", "--full-tree", commit, *(["--", *only] if only else []))
    if listed.returncode:
        raise SkillRefused("skills.unreadable", error=listed.stderr.decode("utf-8", "replace")[:300])
    entries = []
    for line in filter(None, listed.stdout.split(b"\0")):
        meta, _, path = line.partition(b"\t")
        mode, kind, blob, size = meta.split()
        entries.append((path.decode("utf-8", "replace"), mode.decode(), kind.decode(), blob.decode(), size.decode()))
    tops: list[str] = []
    for path in sorted((entry[0] for entry in entries), key=lambda path: (path.count("/"), path)):
        folder, _, name = path.rpartition("/")
        if name == "SKILL.md" and folder.count("/") < MAX_DEPTH and not any(top == "" or folder.startswith(f"{top}/") for top in tops):
            tops.append(folder)
    if len(tops) > MAX_FOUND:
        raise SkillRefused("skills.too_many", count=MAX_FOUND)
    return {top: _files_or_why(partial(_commit_files, git, entries, top)) for top in tops}


def _commit_files(git: Git, entries: list[tuple[str, str, str, str, str]], top: str) -> Files:
    inside = [
        entry for entry in entries
        if (not top or entry[0].startswith(f"{top}/")) and not _IGNORED & set(entry[0].split("/"))
    ]
    for path, mode, kind, _blob, _size in inside:
        if kind != "blob" or mode not in ("100644", "100755"):
            raise SkillRefused("skills.link", path=path[:200])
    if len(inside) > MAX_FILES or sum(int(entry[4]) for entry in inside) > MAX_BYTES:
        raise SkillRefused("skills.too_big", where=top or "SKILL.md", files=MAX_FILES, megabytes=MAX_BYTES // 1048576)
    files: Files = {}
    for path, _mode, _kind, blob, _size in inside:
        content = git("cat-file", "blob", blob)
        if content.returncode:
            raise SkillRefused("skills.unreadable", error=content.stderr.decode("utf-8", "replace")[:300])
        files[path[len(top) + 1:] if top else path] = content.stdout
    return files


# ---- what each CLI finds by itself ---------------------------------------------------------------------------------------

HANDED_TO = frozenset({"claude_code", "codex", "agy", "opencode"})  # the CLIs a set can be given to for one run
PROJECT_FOLDERS = (".agents/skills", ".claude/skills", ".codex/skills", ".opencode/skills", ".opencode/skill", ".agent/skills")
HOME_FOLDERS = (
    ".claude/skills", ".codex/skills", ".agents/skills", ".gemini/skills", ".gemini/config/skills",
    ".gemini/antigravity-cli/skills", ".config/opencode/skills", ".config/opencode/skill",
)
_IN_PROJECT = {
    "claude_code": (".claude/skills",), "codex": (".agents/skills", ".codex/skills"), "agy": (".agents/skills", ".agent/skills"),
    "opencode": (".agents/skills", ".claude/skills", ".opencode/skills", ".opencode/skill"), "mock": (),
}
_IN_HOME = {
    "claude_code": (".claude/skills",), "codex": (".agents/skills", ".codex/skills"),
    "agy": (".agents/skills", ".gemini/skills", ".gemini/config/skills", ".gemini/antigravity-cli/skills"),
    "opencode": (".agents/skills", ".claude/skills", ".config/opencode/skills", ".config/opencode/skill"), "mock": (),
}


def finds(cli: str, folder: str, *, in_home: bool, planner: bool) -> bool | None:
    """Whether an agent finds the skills in `folder` by itself; None where that was not checked. A planner can be given
    tasks too, so what holds for either work counts for it."""
    known = (_IN_HOME if in_home else _IN_PROJECT).get(cli)
    if known is None:
        return None
    # Our executors start Claude Code without the user's own settings, and with them go the user's skills.
    return folder in known and (not in_home or planner or cli != "claude_code")
