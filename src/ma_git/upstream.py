"""Talk to a project's upstream repository with plain git (F67): probe, fetch, push a result branch.

Every function here may wait on the network. Call them off the event loop and outside any SQLite transaction.

Credentials: a token never appears in an address, an argument list or a config file. Git asks a credential helper
given on the command line; the helper is a shell function that reads the user name and token from this process's
environment and answers only for the host the token was stored for, so a redirect to another host gets nothing.
Git never prompts (no terminal prompt, no askpass program) and every call has a time limit.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ma_core.security import redact_secrets


PROBE_TIMEOUT_SEC = 30
FETCH_TIMEOUT_SEC = 3600  # a first clone over a slow link; git itself gives up once an HTTP transfer stalls
PUSH_TIMEOUT_SEC = 120
# The one prefix for branches BrainSwat pushes to a repository it does not own: a run's pull request head
# (`bswat/<run id>`, F45) and a project's result branch (`bswat/<integration branch>`, F67).
RESULT_BRANCH_PREFIX = "bswat/"
BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_SHA = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
# Git appends get/store/erase. Answer `get` only, and only for the host the token belongs to; never persist.
_HELPER = (
    'credential.helper=!f() { test "$1" = get || exit 0; ok=; while IFS= read -r line; do '
    'test "$line" = "host=$BSWAT_GIT_HOST" && ok=1; done; test -n "$ok" || exit 0; '
    'echo "username=$BSWAT_GIT_USERNAME"; echo "password=$BSWAT_GIT_PASSWORD"; }; f'
)
_ENV_KEYS = ("BSWAT_GIT_HOST", "BSWAT_GIT_USERNAME", "BSWAT_GIT_PASSWORD")


class UpstreamError(Exception):
    """A refusal or failure with a stable `code` for the UI, a plain message and, apart from it, what git itself
    said (`detail`, already redacted). `info` adds what the UI needs to say it in its own words (an account name,
    a page to open). None of them holds a credential."""

    def __init__(self, code: str, message: str, detail: str = "", info: Mapping[str, str] | None = None) -> None:
        super().__init__(f"{message} ({detail})" if detail else message)
        self.code = code
        self.message = message
        self.detail = detail
        self.info = {key: str(value) for key, value in (info or {}).items() if value}

    def as_dict(self) -> dict[str, str]:
        return {**self.info, "code": self.code, "message": str(self), "detail": self.detail}


def valid_branch_name(name: str) -> bool:
    return bool(BRANCH_NAME.fullmatch(name)) and ".." not in name and "//" not in name \
        and not name.endswith((".lock", "/", "."))


def normalize_upstream_url(url: str) -> tuple[str, str | None]:
    """The address as it is stored and given to git, and the host a token is looked up by (None for a local one).

    Accepts `https://host/path`, `http://` on this machine only, `file://` and an absolute path on the Broker host.
    An address that carries a user name or password is refused before it is stored, logged or run.
    """
    cleaned = str(url or "").strip()
    if not cleaned or len(cleaned) > 2000 or any(ch.isspace() or not ch.isprintable() for ch in cleaned):
        raise UpstreamError("invalid_address", "Enter the repository's git address, for example https://host/owner/repo.git")
    if cleaned.startswith("-"):
        raise UpstreamError("invalid_address", "A git address cannot start with '-'")
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", cleaned):
        try:
            parts = urlsplit(cleaned)
            port = parts.port
        except ValueError:
            raise UpstreamError("invalid_address", "The git address is not a valid URL") from None
        scheme = parts.scheme.lower()
        if scheme == "file":
            if parts.netloc not in ("", "localhost") or not parts.path.startswith("/") or parts.query or parts.fragment:
                raise UpstreamError("invalid_address", "A file:// address must be an absolute path on the Broker's machine")
            return f"file://{parts.path}", None
        if scheme not in ("https", "http"):
            raise UpstreamError("invalid_address", "Use an HTTPS address (https://host/owner/repo.git); SSH addresses are not supported")
        if parts.username is not None or parts.password is not None:
            # Never echo the address back: it holds a credential.
            raise UpstreamError(
                "credential_in_address",
                "Leave the user name and token out of the address, and set the token for the host instead",
            )
        host = (parts.hostname or "").lower()
        if not host or parts.query or parts.fragment or not parts.path.strip("/"):
            raise UpstreamError("invalid_address", "The git address needs a host and a repository path, without ? or #")
        if scheme == "http" and host not in _LOOPBACK:
            raise UpstreamError("invalid_address", "Plain http:// is accepted for this machine only; use https://")
        netloc = f"[{host}]" if ":" in host else host
        if port is not None:
            netloc += f":{port}"
        return f"{scheme}://{netloc}{parts.path}", netloc
    if "::" in cleaned or re.match(r"^[^/\\]+@[^/\\]+:", cleaned) or re.match(r"^[A-Za-z0-9.-]{2,}:(?![\\/])", cleaned):
        raise UpstreamError("invalid_address", "Use an HTTPS address (https://host/owner/repo.git); SSH addresses are not supported")
    if not Path(cleaned).expanduser().is_absolute():
        raise UpstreamError("invalid_address", "Enter an HTTPS git address or an absolute path on the Broker's machine")
    return str(Path(cleaned).expanduser()), None


def redact(text: str, credential: Mapping[str, Any] | None = None) -> str:
    """Git output as it may be shown or logged: no stored secret, no credential embedded in an address."""
    out = str(text or "")
    for key in ("token", "refresh_token"):
        secret = (credential or {}).get(key)
        if secret:
            out = out.replace(str(secret), "[REDACTED]")
    out = re.sub(r"(?<=://)[^/@\s]+@", "", out)
    out = re.sub(r"(?i)(authorization:\s*\w+\s+)\S+", r"\1[REDACTED]", out)  # a traced request header
    return redact_secrets(out).strip()


def _git_args(credential: Mapping[str, Any] | None) -> list[str]:
    args = [
        "git", "--no-replace-objects", "-c", "credential.helper=", "-c", "core.askPass=",
        "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60", "-c", "protocol.ext.allow=never",
    ]
    if credential:
        args += ["-c", _HELPER]
    return args


def _git_env(host: str | None, credential: Mapping[str, Any] | None) -> dict[str, str]:
    # Git's trace switches print request headers, the Basic credential among them, into the output shown to people.
    env = {
        key: value for key, value in os.environ.items()
        if key not in _ENV_KEYS and not key.startswith("GIT_TRACE") and key != "GIT_CURL_VERBOSE"
    }
    env.update(
        LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="", GCM_INTERACTIVE="never",
        GIT_ALLOW_PROTOCOL="http:https:file",
    )
    if credential and host:
        env.update(
            BSWAT_GIT_HOST=host, BSWAT_GIT_USERNAME=str(credential.get("username") or "x-access-token"),
            BSWAT_GIT_PASSWORD=str(credential["token"]),
        )
    return env


def run_remote(args: list[str], *, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run git with its helpers in a process group of their own, and stop the whole group at the time limit:
    killing `git` alone would leave `git-remote-https` running with the token in its environment."""
    own_group: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    )
    try:
        process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", env=env, **own_group,
        )
    except OSError as exc:
        raise UpstreamError("git_error", f"Could not run git ({type(exc).__name__})") from None
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        raise UpstreamError("timeout", f"Git did not finish within {int(timeout)} seconds and was stopped") from None
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def _kill_group(process: subprocess.Popen[str]) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False, timeout=15,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        process.kill()
    try:
        process.communicate(timeout=10)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass  # A helper that outlived the kill still holds the pipes; do not wait for it.


_AUTH_MISSING = ("could not read username", "could not read password", "terminal prompts disabled")
_AUTH_REFUSED = (
    "authentication failed", "invalid username", "invalid credentials", "returned error: 401", "returned error: 403",
    "http basic: access denied",
)
_NOT_FOUND = ("repository not found", "returned error: 404", "does not appear to be a git repository", "not found")
_UNREACHABLE = (
    "could not resolve host", "failed to connect", "connection refused", "connection timed out", "timed out",
    "unable to access", "ssl", "network is unreachable", "no such file or directory", "does not exist",
    "transfer closed", "the remote end hung up",
)


# Git refused to use a protocol outside GIT_ALLOW_PROTOCOL. The address itself was checked to be http(s) or a
# path, so something rewrote it: a `url.<base>.insteadOf` rule in the git configuration of the Broker's account
# (commonly https://github.com/ -> git@github.com:).
_PROTOCOL_REFUSED = re.compile(r"transport '([a-z0-9+.-]+)' not allowed")
# The same answer for "private" and "no such repository": a host does not say which to a caller without a login.
AUTH_REQUIRED_TEXT = (
    "The host did not show this repository without a login: it is private ({how}) or the address is wrong."
)


def failure(process: subprocess.CompletedProcess[str], credential: Mapping[str, Any] | None) -> UpstreamError:
    """Why a git call against the upstream failed, in plain words, with git's own last lines (redacted)."""
    detail = redact(process.stderr, credential)[-300:]
    lower = detail.lower()
    if rewritten := _PROTOCOL_REFUSED.search(lower):
        return UpstreamError(
            "protocol_rewritten",
            f"The git configuration of the Broker's account rewrites this address to another protocol "
            f"({rewritten[1]}) with a url.<base>.insteadOf rule. BrainSwat reaches a git host over HTTPS with the "
            f"stored login and uses no other protocol: remove that rule for this host.", detail,
        )
    if any(text in lower for text in _AUTH_REFUSED) or any(text in lower for text in _AUTH_MISSING):
        if credential:
            return UpstreamError("auth_failed", "The host refused the stored token: it is wrong, expired, or has no "
                                 "access to this repository.", detail)
        return UpstreamError("auth_required", AUTH_REQUIRED_TEXT.format(how="store a token for the host"), detail)
    if any(text in lower for text in _UNREACHABLE[:5]):
        return UpstreamError("unreachable", "Could not reach the address.", detail)
    if any(text in lower for text in _NOT_FOUND):
        return UpstreamError("not_found", "No repository at this address, or the token has no access to it.", detail)
    if any(text in lower for text in _UNREACHABLE):
        return UpstreamError("unreachable", "Could not reach the address.", detail)
    return UpstreamError("git_error", "Git failed.", detail or f"exit code {process.returncode}")


def probe_upstream(
    url: str, *, branch: str | None = None, credential: Mapping[str, Any] | None = None,
    timeout: float = PROBE_TIMEOUT_SEC,
) -> dict[str, Any]:
    """What the upstream has, without fetching: `{branch, commit, default_branch}` for the named branch, or for
    the default branch when none is named. Raises UpstreamError for an unreachable address, missing or refused
    credentials, an empty repository and a branch that is not there."""
    url, host = normalize_upstream_url(url)
    if branch is not None and not valid_branch_name(branch):
        raise UpstreamError("invalid_branch", f"'{branch[:100]}' is not a valid branch name")
    process = run_remote(
        [*_git_args(credential), "ls-remote", "--symref", "--", url, "HEAD", "refs/heads/*"],
        env=_git_env(host, credential), timeout=timeout,
    )
    if process.returncode:
        raise failure(process, credential)
    default_branch: str | None = None
    heads: dict[str, str] = {}
    for line in process.stdout.splitlines():
        left, _, name = line.partition("\t")
        if left.startswith("ref: refs/heads/") and name == "HEAD":
            default_branch = left.removeprefix("ref: refs/heads/")
        elif name.startswith("refs/heads/") and _SHA.fullmatch(left):
            heads[name.removeprefix("refs/heads/")] = left.lower()
    if not heads:
        raise UpstreamError("empty_repository", "The repository has no branches yet. Push a first commit to it, then try again")
    if default_branch not in heads:
        default_branch = None
    wanted = branch or default_branch or (next(iter(heads)) if len(heads) == 1 else None)
    if wanted is None:
        raise UpstreamError("branch_required", "The repository names no default branch. Enter the branch to use.",
                            ", ".join(sorted(heads)[:8]))
    if wanted not in heads:
        raise UpstreamError("branch_not_found", f"The repository has no branch '{wanted}'.", ", ".join(sorted(heads)[:8]))
    return {"url": url, "host": host, "branch": wanted, "commit": heads[wanted], "default_branch": default_branch}


def fetch_upstream(
    bare_repo: Path, url: str, *, branch: str, dest_ref: str, credential: Mapping[str, Any] | None = None,
    timeout: float = FETCH_TIMEOUT_SEC,
) -> str:
    """Fetch the upstream branch into `dest_ref` of the Broker's bare repository (no tags) and return its commit."""
    url, host = normalize_upstream_url(url)
    if not valid_branch_name(branch):
        raise UpstreamError("invalid_branch", f"'{branch[:100]}' is not a valid branch name")
    process = run_remote(
        [*_git_args(credential), "--git-dir", str(bare_repo), "fetch", "--no-tags", "--recurse-submodules=no",
         "--", url, f"+refs/heads/{branch}:{dest_ref}"],
        env=_git_env(host, credential), timeout=timeout,
    )
    if process.returncode:
        if "couldn't find remote ref" in process.stderr.lower():
            raise UpstreamError("branch_not_found", f"The repository has no branch '{branch}'")
        raise failure(process, credential)
    resolved = subprocess.run(
        ["git", "--no-replace-objects", "--git-dir", str(bare_repo), "rev-parse", "--verify", "--quiet",
         f"{dest_ref}^{{commit}}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if resolved.returncode:
        raise UpstreamError("git_error", f"The fetched branch '{branch}' holds no commit")
    return resolved.stdout.strip()


def push_commit(
    bare_repo: Path, *, remote: str, commit: str, branch: str, refuse_branches: Iterable[str],
    credential: Mapping[str, Any] | None = None, host: str | None = None, timeout: float = PUSH_TIMEOUT_SEC,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Push one commit to one branch of a repository BrainSwat does not own. `remote` is a normalized address
    (or a path) and `host` the host the credential belongs to.

    Enforced here, for every caller: the target is a branch (never a tag) and none of `refuse_branches`, `main`
    or `master`; the source is a full, nonzero commit SHA, so the refspec can neither force (`+`) nor delete (an
    empty source); `--force` is never passed and tags are never followed. A push that is not a fast-forward of
    the remote branch is rejected by git and reported as such. `dry_run`: everything but the transfer itself, so the
    same refusals and outcomes ("pushed" then means that it would be).

    Returns `{"outcome": "pushed" | "up_to_date", "branch", "commit", "old_commit"}` or
    `{"outcome": "refused" | "push_rejected" | "auth_failed" | "not_found" | "error", "reason"}`; a failure of git
    itself also has `code`, the UpstreamError code `failure()` gave it.
    """
    head = str(branch or "").removeprefix("refs/heads/")
    refused = {str(name).removeprefix("refs/heads/").casefold() for name in refuse_branches if name}
    if not valid_branch_name(head) or head.casefold() in refused | {"main", "master"}:
        return {"outcome": "refused", "reason": "Empty, invalid or protected target branch"}
    # Never accept a refspec modifier, or an empty/null source that could delete a ref.
    if not _SHA.fullmatch(commit or "") or not int(commit, 16):
        return {"outcome": "refused", "reason": "Expected a nonzero commit SHA"}
    refspec = f"{commit}:refs/heads/{head}"
    args = [
        *_git_args(credential), "--git-dir", str(bare_repo), "-c", f"core.abbrev={len(commit)}",
        "push", *(["--dry-run"] if dry_run else []), "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
        "--no-verify", "--", remote, refspec,
    ]
    try:
        process = run_remote(args, env=_git_env(host, credential), timeout=timeout)
    except UpstreamError as exc:
        return {"outcome": "error", "reason": str(exc)}
    flag = summary = ""
    for line in process.stdout.splitlines():
        fields = line.split("\t", 2)
        if len(fields) == 3 and fields[1] == refspec:
            flag, _, summary = fields
    if process.returncode == 0 and flag in ("", " ", "*", "="):
        old = {"*": None, "=": commit}.get(flag, summary.split("..", 1)[0] if ".." in summary else None)
        return {"outcome": "up_to_date" if flag == "=" else "pushed", "branch": head, "commit": commit,
                "old_commit": old}
    detail = redact(process.stderr, credential)
    if flag == "!" or "[rejected]" in process.stdout or "non-fast-forward" in detail.lower() or "fetch first" in detail.lower():
        reason = redact(summary, credential) or detail[-300:] or "The remote rejected the push"
        return {"outcome": "push_rejected", "reason": reason[:400]}
    error = failure(process, credential)
    outcome = {"auth_failed": "auth_failed", "auth_required": "auth_failed", "not_found": "not_found"}.get(error.code, "error")
    return {"outcome": outcome, "code": error.code, "reason": (detail or "Git push failed")[:400]}
