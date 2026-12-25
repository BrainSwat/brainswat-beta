"""Node self-checks for the Worker Harness and each configured executor sandbox."""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import ipaddress
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from ma_core.broker_tls import broker_tls
from ma_core.security import redact_secrets
from ma_worker.adapters.codex_adapter import sandbox_writable_root_override, windows_sandbox_override
from ma_worker.discovery import resolve_verification_program
from ma_worker.harness import _resolve_program, prepend_worker_python, verification_env


_NODE_VERSION = re.compile(r"^v?(\d+)\.")
_WINDOWS_SANDBOX_ERROR = re.compile(r"^windows sandbox failed: ([A-Za-z][A-Za-z0-9]+ failed: \d+)\s*$", re.MULTILINE)
_CHECK_PREFIX = "BSWAT_ENV_CHECK"
_SANDBOX_NAMES = {"python", "node", "git", "temp_dir"}
# B112: use a task-shaped workspace and artifact folder.
_SANDBOX_DIR_NAMES = {"workspace_dir", "artifacts_dir"}
_ARTIFACTS_FALLBACK = "the executor cannot write its report file; the Worker falls back to its final message"

# Use the system shell so an interpreter that cannot start does not hide the other checks.
# Cmdlets only: on some machines PowerShell runs in constrained language mode inside the sandbox, where a call to a
# .NET method is an error (seen with codex-cli 0.180.0 on Windows 10).
_WINDOWS_PROBE = r"""
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch { }
function Report($Name, $Status, $Detail) {
    $Line = ([string]$Detail) -replace '[\r\n\t]+', ' '
    Write-Output "BSWAT_ENV_CHECK`t$Name`t$Status`t$Line"
}
function CheckFile($File) {
    Set-Content -LiteralPath $File -Value 'ok' -Encoding ASCII
    if ((Get-Content -LiteralPath $File) -ne 'ok') { throw 'file contents differed' }
    Remove-Item -LiteralPath $File
}
foreach ($Name in 'python', 'node', 'git') {
    try {
        $Program = (Get-Command $Name -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
        $Version = & $Program --version
        if ($LASTEXITCODE -ne 0) { throw "exit code $LASTEXITCODE" }
        Report $Name ok "$Program ($Version)"
    } catch { Report $Name fail "$Program $($_.Exception.Message)"; }
    $Program = $null
}
if ($env:TMP) { $Root = $env:TMP } else { $Root = $env:TEMP }
$Dir = "$Root\bswat-env-$(Get-Random)$(Get-Random)"
try {
    New-Item -ItemType Directory -Path $Dir | Out-Null
    try { CheckFile "$Dir\check" } finally { Remove-Item -LiteralPath $Dir -Recurse -Force }
    Report temp_dir ok $Root
} catch { Report temp_dir fail "$Root $($_.Exception.Message)" }
"""

# Appended after `$ArtifactDir = '...'` when the Worker passes its folders.
_WINDOWS_DIR_PROBE = r"""
function CheckDir($Name, $Dir) {
    try {
        CheckFile "$Dir\bswat-env-check"
        Report $Name ok $Dir
    } catch {
        $Why = $_.Exception.Message
        $Seen = 'not visible'
        try { if (Test-Path -LiteralPath $Dir -PathType Container) { $Seen = 'visible' } } catch { }
        Report $Name fail "$Dir (directory $Seen): $Why"
    }
}
CheckDir workspace_dir (Get-Location).Path
CheckDir artifacts_dir $ArtifactDir
"""

_POSIX_PROBE = r"""
report() { printf 'BSWAT_ENV_CHECK\t%s\t%s\t%s\n' "$1" "$2" "$(printf '%s' "$3" | tr '\r\n\t' '   ')"; }
for name in python node git; do
    if program=$(command -v "$name"); then
        if version=$("$program" --version 2>&1); then
            report "$name" ok "$program ($version)"
        else
            report "$name" fail "$program (exit code $?: $version)"
        fi
    else
        report "$name" fail 'Not found on PATH'
    fi
done
root=${TMPDIR:-/tmp}
if dir=$(mktemp -d "$root/bswat-env-XXXXXXXX" 2>&1); then
    file=$dir/check
    if error=$({ printf ok > "$file" && [ "$(cat "$file")" = ok ] && rm "$file" && rmdir "$dir"; } 2>&1); then
        report temp_dir ok "$root"
    else
        rm -f -- "$file"
        rmdir -- "$dir"
        report temp_dir fail "$root: ${error:-temporary file could not be read back}"
    fi
else
    report temp_dir fail "$root: $dir"
fi
"""

# Appended when the Worker passes its folders; the artifact folder is the script's first argument.
_POSIX_DIR_PROBE = r"""
check_dir() {
    if error=$({ printf ok > "$2/bswat-env-check" && [ "$(cat "$2/bswat-env-check")" = ok ] && rm "$2/bswat-env-check"; } 2>&1); then
        report "$1" ok "$2"
    else
        rm -f -- "$2/bswat-env-check" 2>/dev/null
        if [ -d "$2" ]; then seen=visible; else seen='not visible'; fi
        report "$1" fail "$2 (directory $seen): ${error:-file contents differed}"
    fi
}
check_dir workspace_dir "$(pwd)"
check_dir artifacts_dir "$1"
"""


def _check(name: str, passed: bool, detail: str, *, warning: bool = False) -> dict[str, Any]:
    check: dict[str, Any] = {"name": name, "passed": passed, "detail": redact_secrets(detail)}
    if warning:
        check["warning"] = True
    return check


def _run(argv: list[str], *, env: dict[str, str], cwd: Path, timeout: float = 4) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, env=env, cwd=cwd, timeout=timeout, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )


def _program_check(name: str, program: Path | None, env: dict[str, str], cwd: Path) -> dict[str, Any]:
    try:
        if program is None:
            raise FileNotFoundError("Not found on verification PATH")
        result = _run([str(program), "--version"], env=env, cwd=cwd)
        if result.returncode != 0:
            raise RuntimeError(f"exit code {result.returncode}")
        version = result.stdout.strip() or result.stderr.strip()
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        detail = f"{program}: {exc}" if program else str(exc)
        if name == "node":
            detail += ". Studio frontend tests will be skipped"
        return _check(name, False, detail, warning=name == "node")
    if name == "node":
        match = _NODE_VERSION.match(version)
        if match is None:
            return _check(name, False, f"{program} ({version}); could not determine Node.js major version", warning=True)
        if int(match[1]) < 16:
            return _check(name, False, f"{program} ({version}). Studio frontend tests will be skipped", warning=True)
    return _check(name, True, f"{program} ({version})")


def _temp_check() -> dict[str, Any]:
    root = "System temporary directory"
    try:
        root = tempfile.gettempdir()
        with tempfile.TemporaryDirectory(prefix="bswat-env-", dir=root) as directory:
            path = Path(directory) / "check"
            path.write_bytes(b"ok")
            if path.read_bytes() != b"ok":
                raise OSError("Temporary file contents differed")
            path.unlink()
    except OSError as exc:
        return _check("temp_dir", False, f"{root}: {exc}")
    return _check("temp_dir", True, root)


def _temp_git_check(git: Path | None, env: dict[str, str]) -> dict[str, Any]:
    root = "System temporary directory"
    try:
        if git is None:
            raise FileNotFoundError("Git not found on verification PATH")
        root = tempfile.gettempdir()
        with tempfile.TemporaryDirectory(prefix="bswat-git-", dir=root) as directory:
            for step, args in (
                ("init", ["init", "--template="]),
                ("commit", ["-c", "user.name=BrainSwat", "-c", "user.email=probe@example.invalid",
                            "-c", f"core.hooksPath={Path(directory) / 'disabled-hooks'}", "commit", "--no-gpg-sign",
                            "--allow-empty", "-m", "Node environment probe"]),
            ):
                result = _run([str(git), *args], env=env, cwd=Path(directory))
                if result.returncode != 0:
                    output = result.stderr.strip() or result.stdout.strip()
                    raise RuntimeError(f"git {step} exited {result.returncode}: {output}")
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        return _check("temp_git", False, f"{root}: {exc}")
    return _check("temp_git", True, f"Initialized, committed and removed a repository under {root}")


def _proxy_bypasses(host: str, port: int | None, value: str) -> bool:
    for entry in value.lower().split(","):
        entry = entry.strip()
        if entry == "*":
            return True
        if "/" in entry:
            try:
                if ipaddress.ip_address(host) in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
        elif entry:
            if entry.startswith("["):
                name, _, entry_port = entry[1:].partition("]")
                entry_port = entry_port.removeprefix(":")
            elif entry.count(":") <= 1:
                name, _, entry_port = entry.partition(":")
            else:
                name, entry_port = entry, ""
            if entry_port and entry_port != str(port):
                continue
            name = name.removeprefix("*.").lstrip(".")
            if name and (host == name or host.endswith(f".{name}")):
                return True
    return False


def _proxy_env_check(url: httpx.URL, env: Mapping[str, str]) -> dict[str, Any]:
    settings = {key.upper(): value for key, value in env.items() if value}
    active = [key for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY") if key in settings]
    port = url.port or {"http": 80, "https": 443}.get(url.scheme)
    covered = bool(url.host) and _proxy_bypasses(url.host.lower(), port, settings.get("NO_PROXY", ""))
    detail = f"Proxy variables set: {', '.join(active) or 'none'}. NO_PROXY covers Broker: {'yes' if covered else 'no'}"
    return _check("proxy_env", not active or covered, detail, warning=bool(active) and not covered)


def _read_wininet_proxy() -> tuple[bool, str, str]:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
        def read(name: str, default: Any) -> Any:
            try:
                return winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                return default

        return bool(read("ProxyEnable", 0)), str(read("ProxyServer", "")), str(read("ProxyOverride", ""))


def _wininet_check(host: str) -> dict[str, Any]:
    try:
        enabled, server, overrides = _read_wininet_proxy()
    except OSError as exc:
        return _check("wininet_proxy", False, str(exc), warning=True)
    patterns = [entry.strip().lower() for entry in overrides.split(";")]
    bypass = any(
        fnmatch.fnmatchcase("100.*", pattern)
        or (host and fnmatch.fnmatchcase(host.lower(), pattern))
        or (pattern == "<local>" and host and "." not in host and ":" not in host)
        for pattern in patterns
    )
    detail = f"ProxyEnable={'on' if enabled else 'off'}, ProxyServer={'set' if server else 'unset'}"
    detail += f". ProxyOverride covers 100.* or Broker: {'yes' if bypass else 'no'}"
    return _check("wininet_proxy", not enabled or bypass, detail, warning=enabled and not bypass)


def _sandbox_shell(artifact_dir: Path | None) -> list[str]:
    if sys.platform == "win32":
        script = _WINDOWS_PROBE
        if artifact_dir is not None:
            quoted = str(artifact_dir).replace("'", "''")
            script += f"$ArtifactDir = '{quoted}'\n{_WINDOWS_DIR_PROBE}"
        encoded = base64.b64encode(f"{script}exit 0\n".encode("utf-16-le")).decode("ascii")
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
    if artifact_dir is None:
        return ["/bin/sh", "-c", f"{_POSIX_PROBE}exit 0\n"]
    return ["/bin/sh", "-c", f"{_POSIX_PROBE}{_POSIX_DIR_PROBE}exit 0\n", "bswat-env-probe", str(artifact_dir)]


def _sandbox_checks(
    codex: str, cwd: Path, *, worktrees_dir: Path | None = None, artifacts_dir: Path | None = None,
) -> list[dict[str, Any]]:
    env = dict(os.environ)
    program = resolve_verification_program(codex, env=env, cwd=cwd)
    if program is None:
        return [_check("codex_sandbox", False, "Codex CLI not found on PATH", warning=True)]
    if worktrees_dir is None or artifacts_dir is None:
        return _run_sandbox_probe(program, env, cwd, None)
    # Created by the Worker before the sandbox starts, as for a task's worktree and artifact folder.
    probe_id = uuid.uuid4().hex[:12]
    workspace = worktrees_dir / f"_env_probe-{probe_id}"
    artifact_dir = artifacts_dir / "_env_probe" / probe_id
    try:
        try:
            workspace.mkdir(parents=True)
            artifact_dir.mkdir(parents=True)
        except OSError as exc:
            return [_check("codex_sandbox", False, f"Could not create the probe folders: {exc}", warning=True)]
        return _run_sandbox_probe(program, env, workspace, artifact_dir)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
        shutil.rmtree(artifact_dir, ignore_errors=True)
        try:
            artifact_dir.parent.rmdir()
        except OSError:
            pass  # Another probe is still using it, or it was never created.


def _probe_output(
    stage: str, result: subprocess.CompletedProcess[str] | Exception, details: list[str] | None,
) -> None:
    # Only the explicit test caller collects process output. Codex stderr can contain configuration.
    if details is None:
        return
    if isinstance(result, subprocess.TimeoutExpired):
        status = f"timeout: {result}"
    elif isinstance(result, Exception):
        details.append(f"{stage}: {result!r}")
        return
    else:
        status = f"exit={result.returncode}"
    details.append(f"{stage} {status} stdout={result.stdout!r} stderr={result.stderr!r}")


def _codex_sandbox_command(
    program: Path, env: dict[str, str], cwd: Path, details: list[str] | None = None,
) -> list[str]:
    command = [str(program), "sandbox"]
    help_result = _run([*command, "--help"], env=env, cwd=cwd)
    if help_result.returncode:
        _probe_output("codex sandbox --help", help_result, details)
        raise RuntimeError(f"codex sandbox --help exited {help_result.returncode}")
    platform_name = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
    if re.search(rf"^\s+{platform_name}\s+\S", help_result.stdout, re.MULTILINE):
        command.append(platform_name)
    return command


def _in_codex_read_only_sandbox(
    codex: str, cwd: Path, argv: list[str], timeout: float = 30, details: list[str] | None = None,
) -> str | None:
    """The output of a command run in Codex's read-only sandbox (no model runs); None when it failed. On Windows the
    sandbox is another account, which may not be allowed to read what the Worker wrote."""
    env = dict(os.environ)
    try:
        program = resolve_verification_program(codex, env=env, cwd=cwd)
        if program is None:
            raise FileNotFoundError(f"{codex} not found on verification PATH")
        command = _codex_sandbox_command(program, env, cwd, details)
        result = _run([*command, "-c", "sandbox_mode=read-only", "--", *argv], env=env, cwd=cwd, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        _probe_output("codex sandbox", exc, details)
        return None
    _probe_output(f"codex sandbox {argv}", result, details)
    return result.stdout if result.returncode == 0 else None


def codex_sandbox_reads_commits(codex: str, cwd: Path, git_dir: Path, commits: list[str]) -> bool:
    """B149: whether Codex's read-only sandbox can read these commits."""
    argv = ["git", "--git-dir", git_dir.as_posix(), "show", "-s", "--format=%H", *commits]
    return _in_codex_read_only_sandbox(codex, cwd, argv) is not None


def codex_sandbox_reads_file(
    codex: str, cwd: Path, git_dir: Path, file: Path, timeout: float = 30, *, details: list[str] | None = None,
) -> bool:
    """Whether Codex's read-only sandbox reads the same content from `file` as the Worker does. Git hashes it, because
    git is there on every platform; the commit check above opens no checked-out file."""
    # Repository discovery can fail on a parent of the Brain's cwd before Git even opens the file.
    argv = ["git", "--git-dir", git_dir.as_posix(), "hash-object", "--no-filters", "--", file.as_posix()]
    try:
        own = _run(argv, env=dict(os.environ), cwd=cwd, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _probe_output("Worker git hash-object", exc, details)
        return False
    _probe_output("Worker git hash-object", own, details)
    seen = _in_codex_read_only_sandbox(codex, cwd, argv, timeout, details)
    if own.returncode or seen is None:
        return False
    matches = own.stdout.strip() in seen.split()
    if not matches and details is not None:
        details.append("git hash-object output mismatch")
    return matches


def _run_sandbox_probe(
    program: Path, env: dict[str, str], cwd: Path, artifact_dir: Path | None,
) -> list[dict[str, Any]]:
    env = prepend_worker_python(env)
    try:
        command = _codex_sandbox_command(program, env, cwd)
        command.extend(["-c", "sandbox_mode=workspace-write", *windows_sandbox_override()])
        if artifact_dir is not None:
            command.extend(sandbox_writable_root_override(artifact_dir))
        # New probe folders each time: the Windows sandbox sets up their permissions before it starts.
        result = _run([*command, "--", *_sandbox_shell(artifact_dir)], env=env, cwd=cwd, timeout=30)
        if result.returncode:
            # Codex may include configuration data in stderr. Report only a recognized system call and error code.
            system_error = _WINDOWS_SANDBOX_ERROR.search(result.stderr)
            detail = f": {system_error[1]}" if system_error else ""
            raise RuntimeError(f"codex sandbox exited {result.returncode}{detail}")
        expected = _SANDBOX_NAMES | (_SANDBOX_DIR_NAMES if artifact_dir is not None else set())
        checks = {}
        for line in result.stdout.splitlines():
            fields = line.split("\t", 3)
            if len(fields) == 4 and fields[0] == _CHECK_PREFIX and fields[1] in expected:
                _, name, status, detail = fields
                if name == "artifacts_dir" and status != "ok":
                    # Tasks still finish (B111 parses the final message), so this degrades rather than blocks.
                    checks[name] = _check(name, False, f"{detail}; {_ARTIFACTS_FALLBACK}", warning=True)
                elif name == "artifacts_dir" and sys.platform == "win32":
                    checks[name] = _check(
                        name, True,
                        "This free check exercises the fix-round writable_roots override, "
                        "leaving first-round codex exec --add-dir access untested.",
                    )
                else:
                    checks[name] = _check(name, status == "ok", detail)
        if checks.keys() != expected:
            raise RuntimeError("codex sandbox did not return all probe results")
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        detail = "codex sandbox timed out" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        return [_check("codex_sandbox", False, detail, warning=True)]
    return list(checks.values())


def _local_checks(
    executors: Mapping[str, str | None], cwd: Path, url: httpx.URL, *,
    worktrees_dir: Path | None = None, artifacts_dir: Path | None = None,
) -> list[dict[str, Any]]:
    env = verification_env()
    programs = {name: _resolve_program(name, False, env, cwd) for name in ("python", "node", "git")}
    checks = [_program_check(name, program, env, cwd) for name, program in programs.items()]
    checks.extend((_temp_check(), _temp_git_check(programs["git"], env), _proxy_env_check(url, env)))
    if sys.platform == "win32":
        checks.append(_wininet_check(url.host))
    for check in checks:
        check["scope"] = "harness"
    sandbox_results: dict[str, list[dict[str, Any]]] = {}
    for agent_id, codex in executors.items():
        if codex is None:
            sandbox = [_check("sandbox", True, "Executor sandbox probe is not supported yet")]
        else:
            if codex not in sandbox_results:
                sandbox_results[codex] = _sandbox_checks(
                    codex, cwd, worktrees_dir=worktrees_dir, artifacts_dir=artifacts_dir,
                )
            sandbox = sandbox_results[codex]
        checks.extend({**check, "scope": "sandbox", "agent_id": agent_id} for check in sandbox)
    return checks


async def _broker_check(broker_url: str, transport: httpx.AsyncBaseTransport | None) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(base_url=broker_url, transport=transport, trust_env=False, verify=broker_tls(), timeout=3.0) as client:
            response = await client.get("/api/health")
        return _check("broker", response.status_code == 200, f"GET /api/health: HTTP {response.status_code}")
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        # Client errors may contain a URL with credentials or query parameters.
        return _check("broker", False, f"GET /api/health: {type(exc).__name__}")


async def probe_node_env(
    broker_url: str, *, executors: Mapping[str, str | None], cwd: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    worktrees_dir: Path | None = None, artifacts_dir: Path | None = None,
) -> list[dict[str, Any]]:
    try:
        url = httpx.URL(broker_url)
    except httpx.InvalidURL:
        url = httpx.URL("")
    checks, broker = await asyncio.gather(
        asyncio.to_thread(
            _local_checks, executors, cwd or Path.cwd(), url,
            worktrees_dir=worktrees_dir, artifacts_dir=artifacts_dir,
        ),
        _broker_check(broker_url, transport),
    )
    return [{"scope": "harness", **broker}, *checks]
