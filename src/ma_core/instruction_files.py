"""Where each agent CLI reads its standing instructions, and the managed topology block written there (U5).

The Worker writes the block for an executor into its task's worktree. A Brain gets its instructions with its session
instead; a block that a version before that wrote into a Brain's working directory is removed on the operator's
request (`strip_topology_block`). Stdlib only: used by the Worker and by Studio (which shows where the block goes).
"""

from __future__ import annotations

import re

# The file each CLI loads from its working directory on its own. Claude gets the `.local` variant so the block
# never lands in a checked-in CLAUDE.md; AGY (verified 2026-12-05) reads both AGENTS.md and GEMINI.md, and GEMINI.md
# leaves a project's own AGENTS.md alone. OpenCode (an ACP agent) reads AGENTS.md. DeepSeek Harness reads AGENTS.md and
# AGENTS.local.md (verified with 0.3.0-rc.4). WorkBuddy's command line, `codebuddy`, reads AGENTS.md and CODEBUDDY.local.md
# (verified with 2.191.6).
INSTRUCTION_FILE_BY_CLI = {
    "claude": "CLAUDE.local.md",
    "codex": "AGENTS.md",
    "agy": "GEMINI.md",
    "opencode": "AGENTS.md",
    "dsh": "AGENTS.local.md",
    "codebuddy": "CODEBUDDY.local.md",
}

# A Worker that can remove such a block from a file (`remove_instructions` diagnostic).
INSTRUCTIONS_CLEANUP_CAPABILITY = "brain.instructions_cleanup"

# F56: a project's task language (Studio project card `task_language`), as named to agents.
TASK_LANGUAGES = {"zh-CN": "Simplified Chinese", "en": "English"}


def task_language_note(code: str | None) -> str:
    """One static sentence that keeps an executor in the project's task language, or "" when it has none.

    Repeated at the end of the task prompt and with each fix round's feedback: the Worker's English feedback
    otherwise pulls the executor back to English."""
    language = TASK_LANGUAGES.get(str(code or ""))
    if not language:
        return ""
    return (
        f"Language: write your summary, notes and replies for this project in {language}; leave commands, paths, "
        "code, identifiers, raw logs and quoted output unchanged."
    )


_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.md$")
BEGIN_RE = re.compile(r"<!--\s*MA:TOPOLOGY:BEGIN\b[^>]*-->")
END_RE = re.compile(r"<!--\s*MA:TOPOLOGY:END\s*-->")


def cli_name(cli: str | None) -> str:
    """The program a CLI name or path names: `codebuddy` for `C:\\npm\\codebuddy.cmd`."""
    return re.sub(r"\.(?:exe|cmd)$", "", re.split(r"[\\/]", str(cli or "").strip())[-1].lower())


def instruction_file_for_cli(cli: str | None) -> str | None:
    """Instruction file for a CLI name or binary path (`claude`, `/usr/bin/codex`, ...); None when unknown."""
    name = cli_name(cli)
    return INSTRUCTION_FILE_BY_CLI.get("claude" if name == "claude_code" else name)


def valid_instruction_filename(name: str | None) -> bool:
    """A plain Markdown file name in the working directory: no directories, no hidden files."""
    return bool(name) and bool(_FILENAME_RE.fullmatch(str(name)))


def render_topology_block(markdown: str) -> str:
    return f"<!-- MA:TOPOLOGY:BEGIN -->\n{markdown.rstrip()}\n<!-- MA:TOPOLOGY:END -->\n"


def strip_topology_block(existing_text: str) -> str | None:
    """The text without its managed block, everything outside the markers kept; None when it holds no such block."""
    begin, end = BEGIN_RE.search(existing_text), END_RE.search(existing_text)
    if not (begin and end and end.start() >= begin.end()):
        return None
    after = existing_text[end.end():]
    after = after[2:] if after.startswith("\r\n") else after[1:] if after.startswith("\n") else after
    return f"{existing_text[: begin.start()]}{after}"


def inject_topology_block(existing_text: str | None, block: str) -> str:
    """Replace the managed block in place, or append it; everything outside the markers is kept."""
    if not existing_text:
        return block
    begin, end = BEGIN_RE.search(existing_text), END_RE.search(existing_text)
    if begin and end and end.start() >= begin.end():
        after = existing_text[end.end():]
        after = after[2:] if after.startswith("\r\n") else after[1:] if after.startswith("\n") else after
        return f"{existing_text[: begin.start()]}{block}{after}"
    separator = "\n" if existing_text.endswith("\n") else "\n\n"
    return f"{existing_text}{separator}{block}"
