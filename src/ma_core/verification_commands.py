"""Shared, platform-explicit command checks for dispatch and verification preflight.

Pass the target profile's ``host_os`` (windows, linux or macos) and the entry's
``shell`` flag (default False). Validate the original ``cmd`` string before any
trimming. An entry's full field path (e.g. ``verification.commands.0.cmd``) can
be passed as ``path`` for client errors; the message is in the requester's language (F39, English outside a
Studio request). These helpers do not consult the local
PATH, start a process or change the command payload.
"""

from __future__ import annotations

import re
import shlex

from ma_core.messages import tr


class VerificationCommandError(ValueError):
    """A client-correctable command error with the offending field's path."""

    def __init__(self, path: str, message: str) -> None:
        self.path = path
        super().__init__(f"{path}: {message}")


_PROSE = re.compile(
    r"(?i)\s*(?:please\s+)?(?:(?:run|execute)\s+(?:the|focused|targeted|relevant|unit|integration|all|smoke)"
    r"(?:\s+(?:the|focused|targeted|relevant|unit|integration|all|smoke))*\s+(?:tests?|checks?|suite)\b"
    r"|(?:run|execute)\s+(?:tests?|checks?)\s+(?:for|to|in|on)\b"
    r"|(?:verify|check|ensure|confirm|make sure)\s+that\b)"
)
_SH_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_ASSIGNMENT = re.compile(_SH_NAME + "=")
_CMD_EXPANSION = re.compile(r"%[^% \t]+%|![^! \t]+!|%[0-9*]|%~[A-Za-z]*[0-9]")
_POSIX_WORD = re.compile(r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^ \t'"\\])+""")
_POSIX_PART = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^'"\\]+|['"\\]""")
_SH_EXPANSION = r"\$[A-Za-z_0-9{(@*#?$!\-]"
_POSIX_SPECIAL = re.compile(r"[|&;<>()`*?]|\[[^\]]+\]|" + _SH_EXPANSION)
_SH_DOUBLE_QUOTED = re.compile(r"\\.|`|" + _SH_EXPANSION)
_WINDOWS_SPECIAL = re.compile(r"[|&<>()^]|" + _CMD_EXPANSION.pattern)
_CMD_QUOTED_EXPANSION = re.compile(r"%[^%]+%|![^!]+!|" + _CMD_EXPANSION.pattern)
_WINDOWS_ARG_PART = re.compile(r'(\\*)"|\\+|[ \t]+|[^"\\ \t]+')

_SH_TOKENS = re.compile(
    r"""(?P<comment>\#.*)|(?P<redirect>[0-9]*(?:<<-?|>>|<>|>&|<&|>\||[<>]))"""
    r"""|(?P<separator>&&|\|\||;;|[&|;()])"""
    r"""|(?P<word>(?:'[^']*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`|\\.|[^ \t'"`\\&|;()<>])+)"""
    r"""|(?P<invalid>[^ \t])"""
)
_CMD_TOKENS = re.compile(
    r'(?P<redirect>[0-9]*(?:>&|<&|>>|[<>]))|(?P<separator>&&|\|\||[&|()])'
    rf'|(?P<word>(?:"[^"]*"|\^.|{_CMD_EXPANSION.pattern}|[^ \t"^&|()<>])+)|(?P<invalid>[^ \t])'
)
_SH_FUNCTION_BODY = re.compile(r"[ \t]*\)[ \t]*(?:[({]|(?:if|for|while|until|case)\b)")
_GROUP_CLOSE = {"(": ")", "{": "}"}
_SH_BUILTINS = frozenset("""
    . : [ alias bg break cd command continue echo eval exec exit export false
    fg getopts hash jobs kill printf pwd read readonly return set shift test times
    trap true type ulimit umask unalias unset wait
""".split())
_SH_PREFIXES = frozenset("! time { if then elif else while until do".split())
_SH_KEYWORDS = frozenset("} fi for in done case esac".split())
_SH_RESERVED = (_SH_PREFIXES | _SH_KEYWORDS) - {"time"}
_CMD_BUILTINS = frozenset("""
    assoc break call cd chdir cls color copy date del dir echo else endlocal erase exit
    for ftype goto if md mkdir mklink move path pause popd prompt pushd rd rem ren
    rename rmdir set setlocal shift start time title type ver verify vol
""".split())


def _check_command(command: str, host_os: str, path: str) -> None:
    if not isinstance(command, str):
        raise VerificationCommandError(path, tr("verify.not_string"))
    if "\r" in command or "\n" in command:
        raise VerificationCommandError(path, tr("verify.multiline"))
    if "\0" in command:
        raise VerificationCommandError(path, tr("verify.nul"))
    if not command.strip():
        raise VerificationCommandError(path, tr("verify.empty"))
    if host_os not in ("windows", "linux", "macos"):
        raise VerificationCommandError(path, tr("verify.host_os"))
    if _PROSE.match(command):
        raise VerificationCommandError(path, tr("verify.prose"))


def _posix_argv(command: str, path: str) -> list[str]:
    argv = []
    position = 0
    if _ASSIGNMENT.match(command.lstrip(" \t")):
        raise VerificationCommandError(path, tr("verify.shell_syntax"))
    while position < len(command):
        if command[position] in " \t":
            position += 1
            continue
        word = _POSIX_WORD.match(command, position)
        if word is None:
            raise VerificationCommandError(path, tr("verify.unclosed_direct"))
        raw = word[0]
        if raw.startswith(("#", "~")) or (not argv and raw in _SH_RESERVED):
            raise VerificationCommandError(path, tr("verify.shell_syntax"))
        value = []
        for part in _POSIX_PART.findall(raw):
            if part.startswith("'"):
                value.append(part[1:-1])
            elif part.startswith('"'):
                value.append(re.sub(r'\\([\\"$`])', r'\1', part[1:-1]))
            elif part.startswith("\\"):
                value.append(part[1:])
            elif _POSIX_SPECIAL.search(part):
                raise VerificationCommandError(path, tr("verify.shell_syntax"))
            else:
                value.append(part)
        argv.append("".join(value))
        position = word.end()
    return argv


def _windows_argv(command: str, path: str) -> list[str]:
    # Windows uses double quotes and counts backslashes immediately before a quote.
    argv = []
    position = 0
    quoted = False
    value: list[str] = []
    started = False
    while position < len(command):
        part = _WINDOWS_ARG_PART.match(command, position)
        assert part is not None
        position = part.end()
        slashes = part[1]
        if slashes is not None:
            started = True
            value.append("\\" * (len(slashes) // 2))
            if len(slashes) % 2:
                value.append('"')
            elif quoted and command[position:position + 1] == '"':
                value.append('"')
                position += 1
            else:
                quoted = not quoted
        elif not quoted and part[0][0] in " \t":
            if started:
                argv.append("".join(value))
                value.clear()
                started = False
        else:
            if not quoted and (_WINDOWS_SPECIAL.search(part[0]) or (not started and not argv and part[0].startswith("@"))):
                raise VerificationCommandError(path, tr("verify.shell_syntax"))
            started = True
            value.append(part[0])
    if quoted:
        raise VerificationCommandError(path, tr("verify.unclosed_windows"))
    if started:
        argv.append("".join(value))
    return argv


def parse_verification_argv(command: str, *, host_os: str, path: str = "cmd") -> list[str]:
    """Validate a direct command and return argv for exec. Quotes group literal text."""
    _check_command(command, host_os, path)
    argv = _windows_argv(command, path) if host_os == "windows" else _posix_argv(command, path)
    if not argv or not argv[0].strip():
        raise VerificationCommandError(path, tr("verify.no_executable"))
    return argv


def verification_requires_direct_exec(command: str, *, host_os: str, shell: bool = False) -> bool:
    """Whether the legacy platform shell can change the interpretation of a direct check."""
    if shell is True:
        return False
    try:
        argv = parse_verification_argv(command, host_os=host_os)
    except VerificationCommandError:
        # Keep shell syntax out of the compatibility path. Preflight reports invalid commands.
        return True

    if host_os == "windows":
        program = argv[0].lower()
        if program in _CMD_BUILTINS or program.endswith((".bat", ".cmd")) or _CMD_QUOTED_EXPANSION.search(command):
            return True
        # cmd toggles quotes even after backslashes, which can expose an operator to the shell.
        return any(re.search(r"[|&<>()^]", part) for part in command.split('"')[::2])

    if argv[0] in _SH_BUILTINS or argv[0] in _SH_PREFIXES:
        return True
    # Direct mode preserves literal substitutions inside double quotes. sh expands them unless escaped.
    return any(
        not match[0].startswith("\\")
        for part in _POSIX_PART.findall(command)
        if part.startswith('"')
        for match in _SH_DOUBLE_QUOTED.finditer(part[1:-1])
    )


def _shell_segment_program(words: list[str], windows: bool) -> str | None:
    for index, word in enumerate(words):
        if windows:
            word = word.removeprefix("@")
            if _CMD_EXPANSION.search(word) or "^" in word:
                return None  # Resolution depends on cmd expansion or escaping.
            name = word.replace('"', "")
            return name if name and name.lower() not in _CMD_BUILTINS else None
        if word in _SH_PREFIXES or _ASSIGNMENT.match(word):
            continue
        if word == "-p" and index and words[index - 1] == "time":
            continue
        if word in _SH_KEYWORDS or any(char in word for char in "$`*?[~"):
            return None  # The shell may select the executable at runtime.
        name = shlex.split(word)[0]
        return name if name and name not in _SH_BUILTINS else None
    return None


def _shell_candidates(command: str, host_os: str, path: str) -> list[str]:
    windows = host_os == "windows"
    tokens = _CMD_TOKENS if windows else _SH_TOKENS
    candidates = []
    words: list[str] = []
    groups: list[tuple[str, int | None]] = []
    pending = ""
    word_count = 0
    word_end = -1
    has_operand = False
    defer_lookup = False
    opaque_groups = False
    for token in tokens.finditer(command):
        text = token[0]
        kind = token.lastgroup
        if kind == "invalid":
            raise VerificationCommandError(path, tr("verify.unclosed_shell"))
        if kind == "comment":
            break
        if windows:
            if text == "@" and not words and pending != "redirection target":
                continue
            if text == "(" and words:
                kind = "word"  # cmd treats opening parentheses after a command name as argument text.
            elif text == ")" and not groups and words:
                kind = "word"  # A closing parenthesis in an argument outside a block is literal.
        elif text in ("{", "}") and all(word in _SH_PREFIXES for word in words):
            kind = "separator"
        opening_group = kind == "separator" and text in _GROUP_CLOSE
        if pending and kind != "word" and not (pending == "command" and (opening_group or kind == "redirect")):
            raise VerificationCommandError(path, f"Expected a {pending} after the shell operator.")
        if kind == "separator":
            if text in ("&&", "||", "|"):
                if not has_operand:
                    raise VerificationCommandError(path, "Expected a command before the shell operator.")
                pending = "command"
            elif opening_group:
                pending = ""
                if not opaque_groups:
                    # A substitution or function signature can legally have empty parentheses.
                    substitution = not windows and text == "(" and command[token.start() - 1:token.start()] == "$"
                    signature = (
                        not windows and text == "(" and len(words) == 1
                        and re.fullmatch(_SH_NAME, words[0]) is not None
                        and _SH_FUNCTION_BODY.match(command, token.end()) is not None
                    )
                    allow_empty = substitution or signature
                    groups.append((_GROUP_CLOSE[text], None if allow_empty else word_count))
                    defer_lookup = defer_lookup or allow_empty
            elif text in (")", "}") and not opaque_groups:
                if not groups or groups[-1][0] != text:
                    raise VerificationCommandError(path, f"Unexpected shell group delimiter {text!r}.")
                _, start_word_count = groups.pop()
                if start_word_count == word_count:
                    raise VerificationCommandError(path, tr("verify.empty_group"))
            if program := _shell_segment_program(words, windows):
                candidates.append(program)
            words.clear()
            has_operand = text in (")", "}")
        elif kind == "redirect":
            pending = "redirection target"
        else:
            if pending != "redirection target":
                if windows and words and token.start() == word_end:
                    words[-1] += text
                else:
                    words.append(text)
                word_end = token.end()
                if windows:
                    opaque_groups = opaque_groups or words[0].removeprefix("@").lower() in ("if", "for")
                elif text == "case" and all(word in _SH_PREFIXES for word in words[:-1]):
                    opaque_groups = True
            word_count += 1
            has_operand = True
            pending = ""
    if pending:
        raise VerificationCommandError(path, f"Expected a {pending} after the shell operator.")
    if groups and not opaque_groups:
        raise VerificationCommandError(path, f"Unclosed shell group. Add the closing {groups[-1][0]!r}.")
    if not word_count:
        raise VerificationCommandError(path, tr("verify.empty_shell"))
    if program := _shell_segment_program(words, windows):
        candidates.append(program)
    return [] if defer_lookup or opaque_groups else list(dict.fromkeys(candidates))


def verification_program_candidates(
    command: str, *, host_os: str, shell: bool = False, path: str = "cmd",
) -> list[str]:
    """Validate and return program names or paths in command order for preflight.

    Direct mode returns argv[0]. Shell mode uses the target's cmd.exe or sh
    quoting and operators to identify simple external commands. Shell builtins
    and dynamic command names are omitted. Shell results are advisory because
    the shell can change PATH or decide which commands to run. The target shell
    evaluates compound forms such as cmd conditionals and sh case patterns. Use
    a complete ``verification_programs`` snapshot for bare names and apply the target's
    lookup rules (including Windows case and executable suffixes). Resolve
    explicit paths on the Worker, with relative paths based on the entry's cwd.
    """
    if not isinstance(shell, bool):
        raise VerificationCommandError(path, 'Expected a boolean "shell" flag.')
    if shell:
        _check_command(command, host_os, path)
        return _shell_candidates(command, host_os, path)
    return [parse_verification_argv(command, host_os=host_os, path=path)[0]]


def validate_verification_command(
    command: str, *, host_os: str, shell: bool = False, path: str = "cmd",
) -> None:
    """Raise VerificationCommandError for an invalid entry without changing it."""
    verification_program_candidates(command, host_os=host_os, shell=shell, path=path)
