"""Broker-side verification admission using the target's advertised environment."""

from __future__ import annotations

import ntpath
import posixpath
from typing import Any

from ma_core.messages import msg, tr
from ma_core.schemas import validate_payload
from ma_core.verification_commands import (
    VerificationCommandError,
    verification_program_candidates,
    verification_requires_direct_exec,
)


_WINDOWS_EXECUTABLE_SUFFIXES = (".com", ".exe", ".bat", ".cmd")
_SYNTAX_HOSTS = ("linux", "windows")  # macOS uses the same command rules as Linux.
DIRECT_EXEC_CAPABILITY = "verification.direct_exec"
# F59: the Worker runs a project's prepare commands and verifies in the prepared environment.
PROJECT_PREPARE_CAPABILITY = "project.prepare_commands"


def direct_verification_hosts(spec: dict[str, Any], host_os: str | None = None) -> frozenset[str]:
    """Shell families where the check list needs a Worker that can execute argv directly."""
    hosts = _SYNTAX_HOSTS if host_os is None else ("windows" if host_os == "windows" else "linux",)
    return frozenset(
        host for host in hosts
        if any(
            verification_requires_direct_exec(check["cmd"], host_os=host, shell=check.get("shell", False))
            for check in spec["verification"]["commands"]
        )
    )


def _command_path(spec: dict[str, Any], index: int, check: dict[str, Any], *, field_only: bool) -> str:
    field = f"verification.commands.{index}.cmd"
    if field_only:
        return field
    return tr("verify.where", task_id=str(spec.get("task_id")), check=str(check.get("name", index)), field=field)


def _check_single_line_commands(spec: dict[str, Any], *, field_only: bool) -> None:
    verification = spec.get("verification")
    checks = verification.get("commands") if isinstance(verification, dict) else None
    if isinstance(checks, list):
        for index, check in enumerate(checks):
            command = check.get("cmd") if isinstance(check, dict) else None
            if isinstance(command, str) and ("\n" in command or "\r" in command):
                path = _command_path(spec, index, check, field_only=field_only)
                verification_program_candidates(command, host_os="linux", path=path)


def validate_task_spec(spec: dict[str, Any]) -> None:
    # The schema also rejects newlines. Use the command contract's actionable error before that.
    _check_single_line_commands(spec, field_only=False)
    validate_payload("task-spec.schema.json", spec)


def _missing_program(program: str, inventory: set[str], *, windows: bool) -> bool:
    if (ntpath if windows else posixpath).dirname(program):
        return False  # Only the Worker can resolve paths in the verification cwd.
    if not windows:
        return program not in inventory
    name = program.lower()
    return name not in inventory and not any(name + suffix in inventory for suffix in _WINDOWS_EXECUTABLE_SUFFIXES)


def _check_commands(spec: dict[str, Any], profile: dict[str, Any]) -> None:
    host_os = profile["host_os"]
    windows = host_os == "windows"
    programs = profile.get("verification_programs")
    inventory = None if programs is None else {name.lower() if windows else name for name in programs}
    node_id = profile.get("node_id")
    for index, check in enumerate(spec["verification"]["commands"]):
        path = _command_path(spec, index, check, field_only=False)
        if node_id is not None:
            shell = "cmd.exe" if windows else "sh"
            environment = shell if check.get("shell", False) else msg("verify.direct")
            path = tr("verify.where_worker", where=path, node_id=node_id, agent=spec["target_agent"], host_os=host_os,
                      environment=environment)
        candidates = verification_program_candidates(
            check["cmd"], host_os=host_os, shell=check.get("shell", False), path=path,
        )
        if inventory is not None:
            for program in candidates:
                if _missing_program(program, inventory, windows=windows):
                    raise VerificationCommandError(path, tr("verify.missing_program", program=repr(program)))


def validate_task_verification(
    spec: dict[str, Any], profiles: list[dict[str, Any]], *, check_programs: bool = True,
) -> None:
    """Accept if at least one eligible Worker can run every check, or defer unresolved lookups.

    `check_programs=False` (F59: the project has prepare commands) keeps the syntax checks but skips the Worker
    program inventory: the project's own tools exist only after its prepare commands ran in the worktree.
    """
    if not spec["verification"]["commands"]:
        return
    if not check_programs:
        profiles = [{k: v for k, v in profile.items() if k != "verification_programs"} for profile in profiles]
    errors: list[VerificationCommandError] = []
    # With no reliable target profile, enforce common syntax and leave OS-specific checks to the Worker.
    for profile in profiles or [{"host_os": host_os} for host_os in _SYNTAX_HOSTS]:
        try:
            _check_commands(spec, profile)
        except VerificationCommandError as exc:
            errors.append(exc)
        else:
            return
    if len(errors) == 1 or not profiles:
        raise errors[0]
    raise VerificationCommandError(
        f"Task '{spec['task_id']}'",
        "No eligible Worker can run this task's verification. " + " ".join(map(str, errors)),
    )


def queued_verification_error(spec: dict[str, Any]) -> VerificationCommandError | None:
    """Diagnose check lists that no supported platform can parse in full."""
    try:
        # Prioritize the split hint even if an earlier command fails in one shell.
        _check_single_line_commands(spec, field_only=True)
    except VerificationCommandError as exc:
        return exc

    first_failure_by_host: dict[str, str] = {}
    for index, check in enumerate(spec["verification"]["commands"]):
        path = _command_path(spec, index, check, field_only=True)
        failures: list[VerificationCommandError] = []
        for host_os in _SYNTAX_HOSTS:
            try:
                verification_program_candidates(
                    check["cmd"], host_os=host_os, shell=check.get("shell", False), path=path,
                )
            except VerificationCommandError as exc:
                failures.append(exc)
                first_failure_by_host.setdefault(host_os, path)
        if len(failures) == len(_SYNTAX_HOSTS):
            return failures[0]

    if len(first_failure_by_host) == len(_SYNTAX_HOSTS):
        fields = ", ".join(f"{host_os}: {first_failure_by_host[host_os]}" for host_os in _SYNTAX_HOSTS)
        return VerificationCommandError(
            "verification.commands",
            f"No supported OS accepts all verification commands together. Incompatible fields by OS: {fields}. "
            "Use commands that can all run on the same OS.",
        )
    return None
