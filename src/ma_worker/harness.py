"""Machine-verified Testing & Lint Harness executed independently by Local Worker."""

from __future__ import annotations

import errno
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ma_core.config import utc_now_iso
from ma_core.security import redact_secrets
from ma_core.verification_commands import (
    VerificationCommandError, parse_verification_argv, verification_program_candidates,
)
from ma_worker.discovery import _host_os_name, resolve_verification_program, verification_path_entries
from ma_worker.win_job import run_managed_command


_SHELL_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Find operators before shlex removes quotes, so e.g. echo '|' stays one segment.
_SHELL_BOUNDARIES = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|[<>][&|]|(&&|\|\||[;|])""")
_CMD_BOUNDARIES = re.compile(r'"[^"]*"|\^.|[<>]&|(&&|\|\||[;|])')


def verification_command_segments(command: str) -> list[str]:
    boundaries = _CMD_BOUNDARIES if os.name == "nt" else _SHELL_BOUNDARIES
    segments = []
    start = 0
    for match in boundaries.finditer(command):
        if match.group(1):
            segments.append(command[start:match.start()])
            start = match.end()
    segments.append(command[start:])
    return segments


@dataclass
class VerificationRunOutcome:
    all_required_passed: bool
    results: list[dict[str, Any]] = field(default_factory=list)
    log_files: list[Path] = field(default_factory=list)
    spec_blockers: list[str] = field(default_factory=list)


def _tail_lines(text: str, max_lines: int) -> str:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text.strip()
    return "\n".join(lines[-max_lines:]).strip()


def _live_tail(output: str) -> str:
    # Leave unfinished lines buffered so a token split across reads is redacted as a whole.
    end = max(output.rfind("\n"), output.rfind("\r"))
    if end == -1:
        return ""
    lines = [line for line in redact_secrets(output[:end]).splitlines() if line.strip()]
    return "\n".join(line[:160] for line in lines[-5:])[-600:].lstrip("\n")


# Verification commands get a clean environment (B4): what locates programs, the user, the locale, temp space and
# proxies, but not the Worker/`ma serve` process's own settings (MA_*, executor API keys, test switches). Commands
# that need more set it inline; an operator can pass extra names through with MA_VERIFY_ENV_PASSTHROUGH=A,B.
VERIFY_ENV_ALLOWLIST = frozenset({
    # POSIX
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TERM",
    # Windows
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "USERNAME",
    "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "COMPUTERNAME", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS",
    # Network
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
})
VERIFY_ENV_PREFIXES = ("LC_",)


def prepend_worker_python(
    env: dict[str, str], *, interpreter: str | None = None, preserve_existing_order: bool = False,
) -> dict[str, str]:
    """Put the Worker interpreter's directory first on PATH, optionally keeping its existing position."""
    bin_dir = str(Path(interpreter or sys.executable).parent)
    path_key = next((name for name in env if name.upper() == "PATH"), "PATH") if os.name == "nt" else "PATH"
    entries = env.get(path_key, "").split(os.pathsep)
    normalized_bin = os.path.normcase(os.path.normpath(bin_dir))
    normalized_entries = [os.path.normcase(os.path.normpath(entry)) if entry else "" for entry in entries]
    existing = normalized_entries if preserve_existing_order else normalized_entries[:1]
    if normalized_bin not in existing:
        other_entries = [
            entry for entry, normalized in zip(entries, normalized_entries) if entry and normalized != normalized_bin
        ]
        env[path_key] = os.pathsep.join([bin_dir, *other_entries])
    return env


def verification_env(source: dict[str, str] | None = None, *, interpreter: str | None = None) -> dict[str, str]:
    """The allow-listed subset of `source` (default: this process's environment) for verification commands.

    F3: the directory of the Worker's own interpreter (its virtual environment's bin/Scripts, where `[dev]` put pytest)
    goes in front of PATH unless PATH already lists it, so a plain `python -m pytest` means that environment even when
    `ma serve` / `ma-worker` was started by full path without activating it.
    """
    source = dict(os.environ if source is None else source)
    extra = {name.strip().upper() for name in source.get("MA_VERIFY_ENV_PASSTHROUGH", "").split(",") if name.strip()}
    allowed = VERIFY_ENV_ALLOWLIST | extra
    env = {
        name: value
        for name, value in source.items()
        if name.upper() in allowed or name.upper().startswith(VERIFY_ENV_PREFIXES)
    }
    return prepend_worker_python(env, interpreter=interpreter, preserve_existing_order=True)


def _check_path(index: int, item: dict[str, Any]) -> str:
    return f"verification.commands.{index}.cmd (check {item.get('name', index)!r})"


def _check_cwd(worktree: Path, item: dict[str, Any], path: str) -> Path:
    relative = item.get("cwd_relative") or "."
    cwd = (worktree / relative).resolve()
    if not cwd.is_relative_to(worktree):
        raise VerificationCommandError(path, f"Invalid cwd_relative escaping worktree: {relative}")
    return cwd


def _resolve_program(
    program: str, shell: bool, env: dict[str, str], cwd: Path | None, interpreter: str | None = None,
) -> Path | None:
    name = program.lower() if os.name == "nt" else program
    if not shell and interpreter and name in ("python", "python3"):
        return Path(interpreter)  # F59: the project's own environment, prepared by its prepare commands.
    if not shell and name == "python" and sys.executable:
        return Path(sys.executable)
    return resolve_verification_program(program, env=env, cwd=cwd)


def _check_direct_program(executable: Path, path: str) -> None:
    if os.name == "nt" and executable.suffix.lower() in (".bat", ".cmd"):
        raise VerificationCommandError(path, 'Windows batch files require "shell": true.')


def _preflight_issues(
    commands: list[dict[str, Any]], worktree: Path | None = None, *, interpreter: str | None = None,
) -> list[tuple[str, str | None]]:
    """Return descriptions and, for lookup issues, the missing program.

    `interpreter` is a prepared project environment's python (F59): `python` means it, and its directory leads PATH.
    """
    env = verification_env(interpreter=interpreter)
    host_os = _host_os_name()
    if worktree is not None:
        worktree = worktree.resolve()
    relative_path = any(not entry.is_absolute() for entry in verification_path_entries(env))
    issues = []
    for index, item in enumerate(commands):
        path = _check_path(index, item)
        shell = item.get("shell", False)
        try:
            programs = verification_program_candidates(item["cmd"], host_os=host_os, shell=shell, path=path)
            cwd = _check_cwd(worktree, item, path) if worktree is not None else None
            if not item.get("required", True):
                continue
            for program in programs:
                # Relative paths need the checkout and its command-specific cwd.
                if cwd is None and not os.path.isabs(program) and (os.path.dirname(program) or relative_path):
                    continue
                executable = _resolve_program(program, shell, env, cwd, interpreter)
                if executable is None:
                    issues.append((path, program))
                elif not shell:
                    _check_direct_program(executable, path)
        except VerificationCommandError as exc:
            issues.append((str(exc), None))
    return issues


def _missing_verification_programs(commands: list[dict[str, Any]]) -> list[str]:
    # The post-merge diagnostic uses this to detect missing programs before checkout.
    return list(dict.fromkeys(program for _, program in _preflight_issues(commands) if program is not None))


_SH_MISSING = re.compile(r"^(?:/bin/)?sh: (?:(?:line )?[0-9]+: )?(.+): (?:command )?not found\s*$", re.MULTILINE)
_CMD_MISSING = re.compile(
    r"^'([^'\r\n]+)' (?:is not recognized as an internal or external command,\s*operable program or batch file\."
    r"|不是内部或外部命令，也不是可运行的程序\s*或批处理文件。)",
    re.MULTILINE | re.IGNORECASE,
)
_SH_SYNTAX = re.compile(r"^(?:/bin/)?sh: (?:line )?[0-9]+: [Ss]yntax error", re.MULTILINE)
_CMD_SYNTAX = re.compile(r"^.+ was unexpected at this time\.\s*$", re.MULTILINE | re.IGNORECASE)


def _shell_spec_error(exit_code: int, output: str, path: str, *, required: bool) -> str | None:
    if os.name == "nt":
        missing = _CMD_MISSING.search(output) if exit_code in (1, 9009) else None
        syntax = exit_code in (1, 255) and _CMD_SYNTAX.search(output)
    else:
        missing = _SH_MISSING.search(output) if exit_code == 127 else None
        syntax = exit_code == 2 and _SH_SYNTAX.search(output)
    if missing and required:
        return f"{path}: shell could not find {missing[1]!r}. Use a program available on this Worker."
    if syntax:
        return f"{path}: invalid shell syntax for this Worker. Correct the single command line."
    return None


def _git_check_first(item: dict[str, Any], host_os: str) -> bool:
    cmd = item["cmd"]
    shell = item.get("shell", False)
    if shell is True and isinstance(cmd, str):
        cmd = verification_command_segments(cmd)[0]
    try:
        programs = verification_program_candidates(cmd, host_os=host_os, shell=shell)
    except VerificationCommandError:
        # Keep invalid commands in spec order so _run_check can report the original error.
        return False
    if not programs:
        return False
    program = os.path.basename(programs[0])
    return program.lower() in ("git", "git.exe") if host_os == "windows" else program == "git"


class VerificationHarness:
    """Executes TaskSpec.verification.commands[] in the isolated Worktree with objective exit codes."""

    def __init__(self, artifacts_root: Path) -> None:
        self.artifacts_root = artifacts_root
        self.artifacts_root.mkdir(parents=True, exist_ok=True)

    async def run_checks(
        self,
        *,
        project_id: str,
        task_id: str,
        attempt_no: int,
        worktree_path: Path,
        commands: list[dict[str, Any]],
        extra_env: dict[str, str] | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        interpreter: str | None = None,
    ) -> VerificationRunOutcome:
        """Run `commands` in order; `interpreter` is a prepared project environment's python (F59), else the Worker's."""
        task_art_dir = self.artifacts_root / project_id / task_id / f"a{attempt_no}"
        task_art_dir.mkdir(parents=True, exist_ok=True)

        env = verification_env(interpreter=interpreter)
        if extra_env:
            env.update(extra_env)

        results: list[dict[str, Any]] = []
        log_files: list[Path] = []
        spec_blockers: list[str] = []
        used_log_names: set[str] = set()
        wt_resolved = worktree_path.resolve()
        host_os = _host_os_name()
        ordered_commands = sorted(enumerate(commands), key=lambda entry: not _git_check_first(entry[1], host_os))
        skip_reason = None

        for run_index, (index, item) in enumerate(ordered_commands, start=1):
            name = item["name"]
            cmd = item["cmd"]
            required = bool(item.get("required", True))
            if skip_reason is not None:
                results.append({
                    "name": name,
                    "cmd": cmd,
                    "required": required,
                    "passed": False,
                    "skipped": True,
                    "exit_code": None,
                    "duration_ms": 0,
                    "output_tail": skip_reason,
                })
                continue
            timeout_sec = int(item.get("timeout_sec", 300))
            path = _check_path(index, item)
            exit_code, raw_output, timed_out, blocker, duration_ms = await self._run_check(
                item, cmd, path, wt_resolved, env, timeout_sec,
                on_progress=on_progress, run_index=run_index, total=len(commands), interpreter=interpreter,
            )
            if blocker:
                spec_blockers.append(redact_secrets(blocker))
            sanitized = redact_secrets(raw_output)

            stem = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name)
            safe_log_name = f"{stem}.log"
            if safe_log_name.casefold() in used_log_names:
                safe_log_name = f"{stem}.{index}.log"
            used_log_names.add(safe_log_name.casefold())
            log_path = task_art_dir / safe_log_name
            log_path.write_text(sanitized, encoding="utf-8")
            log_files.append(log_path)

            passed = exit_code == 0 and not timed_out and not blocker
            if required and not passed:
                skip_reason = redact_secrets(f"Not run: required check '{name}' failed first.")
            tail_limit = 20 if passed else 80
            if timed_out:
                header, _, captured = sanitized.partition("\n")
                remaining = 5800 - len(header) - 1
                captured_tail = _tail_lines(captured, tail_limit)
                tail = f"{header}\n{captured_tail[-remaining:]}"
            else:
                tail = _tail_lines(sanitized, tail_limit)[-5800:]
            results.append(
                {
                    "name": name,
                    "cmd": cmd,
                    "required": required,
                    "passed": passed,
                    "exit_code": exit_code,
                    "duration_ms": duration_ms,
                    "output_tail": tail,
                    "full_log_artifact_id": str(log_path.name),
                }
            )

        return VerificationRunOutcome(
            all_required_passed=not spec_blockers and all(r["passed"] for r in results if r["required"]),
            results=results,
            log_files=log_files,
            spec_blockers=spec_blockers,
        )

    @staticmethod
    async def _run_check(
        item: dict[str, Any],
        cmd: str,
        path: str,
        worktree: Path,
        env: dict[str, str],
        timeout_sec: int,
        *,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        run_index: int = 1,
        total: int = 1,
        interpreter: str | None = None,
    ) -> tuple[int, str, bool, str | None, int]:
        shell = item.get("shell", False)
        required = item.get("required", True)
        host_os = _host_os_name()
        t0 = time.monotonic()
        try:
            cwd = _check_cwd(worktree, item, path)
            if shell is False:
                argv = parse_verification_argv(cmd, host_os=host_os, path=path)
            else:
                verification_program_candidates(cmd, host_os=host_os, shell=shell, path=path)
        except VerificationCommandError as exc:
            return 126, str(exc), False, str(exc), 0

        command: str | list[str] = cmd
        try:
            if not cwd.is_dir():
                raise VerificationCommandError(path, f"cwd_relative {item.get('cwd_relative', '.')!r} does not exist as a directory.")
            if not shell:
                executable = _resolve_program(argv[0], shell, env, cwd, interpreter)
                if executable is None:
                    reason = f"{path}: program {argv[0]!r} not found in the verification environment. "
                    reason += 'Use an available executable or set "shell": true for a shell builtin.'
                    return 127, reason, False, reason if required else None, 0
                _check_direct_program(executable, path)
                command = [str(executable), *argv[1:]]
        except VerificationCommandError as exc:
            return 126, str(exc), False, str(exc) if required else None, 0

        report_output: Callable[[str], None] | None = None
        if on_progress is not None:
            progress = {
                "name": redact_secrets(item["name"])[:64],
                "index": run_index,
                "total": total,
                "started_at": utc_now_iso(),
            }

            def report(output: str) -> None:
                on_progress({**progress, "tail": _live_tail(output)})

            report("")
            report_output = report

        try:
            exit_code, output, timed_out = await run_managed_command(
                command, cwd=cwd, timeout_sec=timeout_sec, env=env, shell=shell, on_output=report_output,
            )
        except OSError as exc:
            if (exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EACCES, errno.ENOEXEC)
                    and getattr(exc, "winerror", None) not in (193, 216, 267)):
                raise
            program = "the platform shell" if shell else repr(argv[0])
            reason = f"{path}: could not start {program}: {exc.strerror}. Check the executable and its interpreter."
            exit_code = 127 if exc.errno == errno.ENOENT else 126
            return exit_code, reason, False, reason if required else None, int((time.monotonic() - t0) * 1000)

        blocker = _shell_spec_error(exit_code, output, path, required=required) if shell and not timed_out else None
        return exit_code, output, timed_out, blocker, int((time.monotonic() - t0) * 1000)
