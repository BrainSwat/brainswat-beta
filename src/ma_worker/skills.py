"""F90: hands the skills the operator ticked for an agent to one run of its CLI.

The set is made anew for every run, in this Worker's own directory, and given with that run's options; the user's own
skills and settings are never touched. Codex has no such option: it reads folders in the directory it works in, so there
the set lies in `.agents/skills/bswat-*`, kept out of Git like an instruction file. What an earlier run left there is
deleted before any agent starts, whichever it is.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from ma_core.instruction_files import cli_name
from ma_core.messages import english, msg
from ma_core.skills import HANDED_TO, PREFIX, Files, files_for_agent, is_script, unpack
from ma_worker.workspace_git import _git, exclude_from_git

PLUGIN = PREFIX.rstrip("-")  # Claude Code shows a skill of the set as `bswat:<name>`
IN_WORKDIR = Path(".agents") / "skills"


class SkillsNotFetched(RuntimeError):
    """The ticked skills could not be had, and nothing starts without them."""


def skill_cli(adapter: Any) -> str:
    """Which of the CLIs a set can be given to this adapter starts; "" for the others."""
    kind = str(getattr(adapter, "executor_type", ""))
    if kind == "acp":
        kind = cli_name(adapter.command[0])
    return kind if kind in HANDED_TO else ""


async def fetch_skills(items: list[dict[str, str]], download: Callable[[str], Awaitable[bytes]]) -> dict[str, Files]:
    """The files of each skill, by name. Raises when one cannot be had. No copy is kept: a removed skill leaves none."""
    return {item["name"]: unpack(item["hash"], await download(item["hash"])) for item in items}


def _remove(path: Path) -> None:
    def writable(function: Callable[[str], Any], failed: str, _error: BaseException) -> None:
        os.chmod(failed, stat.S_IWRITE | stat.S_IREAD)
        function(failed)

    if path.is_symlink() or path.is_junction():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path, onexc=writable)


def _write(root: Path, name: str, files: Files) -> None:
    for relative, content in files_for_agent(files, name).items():
        target = root / name / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        if is_script(relative, content):
            target.chmod(0o755)


def _checked_in(directory: Path, git: bool) -> set[str]:
    """The project's own skills whose names begin like ours. They are its files: neither deleted nor written over."""
    if not git:
        return set()
    listed = _git(directory, "ls-files", "-z", "--", f"{IN_WORKDIR.as_posix()}/{PREFIX}*")
    return {path.split("/")[2].lower() for path in listed.stdout.split("\0") if path}


def clear_workdir(directory: Path, git: bool = True) -> None:
    """Delete what an earlier run was given in `directory`. An agent may have put a link where a folder was."""
    skills = directory / IN_WORKDIR
    if any(path.is_symlink() or path.is_junction() for path in (directory / IN_WORKDIR.parts[0], skills)) or not skills.is_dir():
        return
    left = [entry for entry in skills.iterdir() if entry.name.startswith(PREFIX)]
    own = _checked_in(directory, git) if left else set()
    for entry in left:
        if entry.name.lower() not in own:
            _remove(entry)


def lay_out(cli: str, skills: Mapping[str, Files], *, run_dir: Path, workdir: Path | None, git: bool = True) -> Path | None:
    """Write the set for one run of `cli` and return the directory its options name; None when there is nothing to name.

    Before every round, not only the first: an agent that may write there could have added a hook, which its CLI would
    start itself the next time. `workdir`: where the run works, None when that is a folder of the operator's. `git`: it is
    a worktree, and what is put there must stay out of its commits.
    """
    _remove(run_dir)
    if workdir is not None:
        clear_workdir(workdir, git)
    if not skills:
        return None
    if cli not in HANDED_TO or (cli == "codex" and workdir is None):
        raise LookupError(english(msg("skills.not_here" if cli == "codex" else "skills.not_for", **({} if cli == "codex" else {"agent": cli}))))
    if cli == "codex":
        assert workdir is not None
        root = workdir / IN_WORKDIR
        if any(path.is_symlink() or path.is_junction() for path in (root.parent, root)):
            raise OSError(english(msg("skills.link", path=IN_WORKDIR.as_posix())))
        if taken := sorted(_checked_in(workdir, git) & {PREFIX + name for name in skills}):
            raise OSError(english(msg("skills.in_project", path=f"{IN_WORKDIR.as_posix()}/{taken[0]}")))
        if git:
            exclude_from_git(workdir, f"/{IN_WORKDIR.as_posix()}/{PREFIX}*/")
        for name, files in skills.items():
            _write(root, PREFIX + name, files)
        return root
    if cli == "claude_code":
        manifest = run_dir / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"name": PLUGIN, "version": "1.0.0", "description": "Skills of this task"}), encoding="utf-8")
        for name, files in skills.items():
            _write(run_dir / "skills", name, files)
        return run_dir
    root = run_dir / IN_WORKDIR if cli == "agy" else run_dir
    for name, files in skills.items():
        _write(root, PREFIX + name, files)
    return run_dir


# ---- the options of each CLI --------------------------------------------------------------------------------------------

CODEX_OPTIONS = ("-c", "features.omit_skill_descriptions=false")  # else it lists names only
# A skill's text may hold `!`command``, which the CLI would run before the agent reads it.
CLAUDE_SETTINGS = {"disableSkillShellExecution": True}


def claude_read_rule(root: Path) -> str:
    """Lets a task read the files beside a `SKILL.md`. No rule names the `Skill` tool itself: without one, the CLI refuses a
    skill that asks for tools or hooks."""
    path = root.resolve().as_posix()
    return f"Read(//{path.replace(':', '', 1).lstrip('/')}/**)"


def opencode_env(root: Path, given: str | None) -> dict[str, str]:
    """`OPENCODE_CONFIG_CONTENT` with the set added to what the variable holds already."""
    try:
        config = json.loads(given) if given else {}
    except ValueError:
        config = {}
    config = config if isinstance(config, dict) else {}
    skills = config.get("skills") if isinstance(config.get("skills"), dict) else {}
    paths = skills.get("paths") if isinstance(skills.get("paths"), list) else []
    return {"OPENCODE_CONFIG_CONTENT": json.dumps({**config, "skills": {**skills, "paths": [*paths, str(root)]}})}
