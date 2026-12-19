"""F67: GitHub App device login on the Broker's machine: the token file, refresh, and the repository list.

The token lives in one file under ``<data-dir>/secrets/`` and nowhere else: not in SQLite, Studio state, events,
logs, HTTP responses, or anything sent to a Worker or a Brain. Other code asks for it with
``github_access_token(config)``. Every function here blocks on the network or the disk: call them off the event loop.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from ma_core.secret_files import open_secret_file, protect_secret_acl
from ma_core.security import redact_secrets

# The registered GitHub App. A client ID is public; device login and refresh need no client secret.
DEFAULT_CLIENT_ID = "Iv23linVde2ZK7nLxSuc"
DEFAULT_APP_SLUG = "brainswat"
DEFAULT_WEB_URL = "https://github.com"
DEFAULT_API_URL = "https://api.github.com"

TOKEN_FILENAME = "github-app-login.json"
GIT_USERNAME = "x-access-token"
REFRESH_MARGIN_SEC = 300  # refresh an access token this long before it expires
HTTP_TIMEOUT_SEC = 15.0
PER_PAGE = 100
MAX_PAGES = 10  # per list: at most 1000 installations, and 1000 repositories per installation

_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_TOKEN_SHAPE = re.compile(r"(?<![A-Za-z0-9])(?:gh[a-z]_|github_pat_)[A-Za-z0-9_]+")

# Reason codes and their plain-English text. Studio shows its own wording per code and falls back to this text.
REASONS = {
    "not_connected": "GitHub is not connected.",
    "expired": "The code expired before it was entered on GitHub. Start again to get a new code.",
    "denied": "The request was cancelled on GitHub. Nothing was connected.",
    "device_flow_disabled": "Device login is turned off for this GitHub App.",
    "bad_client": "GitHub does not recognise this App's client ID.",
    "login_rejected": "GitHub rejected the login request.",
    "network": "Could not reach GitHub.",
    "http_error": "GitHub answered with an error.",
    "bad_response": "GitHub sent an answer that could not be read.",
    "user_lookup_failed": "GitHub approved the login, but the account name could not be read. Nothing was saved; start again.",
    "refresh_expired": "The GitHub login has expired. Connect again.",
    "refresh_rejected": "GitHub no longer accepts the saved login (it was revoked or already replaced). Connect again.",
    "token_expired": "The GitHub token has expired and cannot be renewed. Connect again.",
    "token_rejected": "GitHub no longer accepts the saved token (it was revoked). Connect again.",
    "store_unreadable": "The saved GitHub login file could not be read. Disconnect and connect again.",
    "store_unwritable": "The GitHub login could not be saved to this machine's disk.",
    "disabled": "The GitHub integration is off.",
}
_RECONNECT_REASONS = ("refresh_expired", "refresh_rejected", "token_expired", "token_rejected", "store_unreadable")
_LOGIN_ERRORS = {
    "expired_token": ("expired", "expired"),
    "access_denied": ("denied", "denied"),
    "device_flow_disabled": ("error", "device_flow_disabled"),
    "incorrect_client_credentials": ("error", "bad_client"),
}


def redact_github_tokens(text: str, *secrets: str | None) -> str:
    """Remove GitHub tokens (any ``gh?_`` prefix) and the given exact values from a text."""
    out = redact_secrets(str(text), [s for s in secrets if s])
    return _TOKEN_SHAPE.sub("[REDACTED_SECRET]", out)


class GitHubError(Exception):
    """A failure with a reason code and a text that is safe to show: it never holds a token or a device code."""

    def __init__(self, reason: str, message: str | None = None, *, detail: str = "") -> None:
        self.reason = reason
        self.detail = redact_github_tokens(detail)[:200]
        super().__init__(redact_github_tokens(message or REASONS.get(reason, reason)))


@dataclass(frozen=True)
class GitHubSettings:
    client_id: str = DEFAULT_CLIENT_ID
    web_url: str = DEFAULT_WEB_URL
    api_url: str = DEFAULT_API_URL
    app_slug: str = DEFAULT_APP_SLUG

    @classmethod
    def from_env(cls) -> "GitHubSettings":
        """Forks and tests point at their own App or a stand-in server with ``BSWAT_GITHUB_*``."""
        def env(name: str, default: str) -> str:
            return os.environ.get(name, "").strip() or default

        return cls(
            client_id=env("BSWAT_GITHUB_CLIENT_ID", DEFAULT_CLIENT_ID),
            web_url=env("BSWAT_GITHUB_URL", DEFAULT_WEB_URL).rstrip("/"),
            api_url=env("BSWAT_GITHUB_API_URL", DEFAULT_API_URL).rstrip("/"),
            app_slug=env("BSWAT_GITHUB_APP_SLUG", DEFAULT_APP_SLUG),
        )

    @property
    def install_url(self) -> str:
        """Where the user chooses which repositories the App may reach. We only link to it."""
        return f"{self.web_url}/apps/{self.app_slug}/installations/new"

    @property
    def revoke_url(self) -> str:
        """The user's list of authorised GitHub Apps: the only place the login can be revoked."""
        return f"{self.web_url}/settings/apps/authorizations"


@dataclass(frozen=True)
class TokenResult:
    token: str | None
    reason: str | None = None  # a key of REASONS when there is no token

    @property
    def message(self) -> str | None:
        return REASONS.get(self.reason, self.reason) if self.reason else None


@dataclass
class _Login:
    device_code: str
    user_code: str
    verification_uri: str
    expires_at: float
    interval: float
    cancel: threading.Event = field(default_factory=threading.Event)
    state: str = "pending"  # pending | expired | denied | error
    reason: str | None = None
    detail: str = ""
    retrying: bool = False  # the last poll could not reach GitHub; the next one tries again


# One lock per token file, shared by every connection object on it: a refresh replaces both tokens on GitHub's side,
# so two at once would leave one caller with a pair that is already dead.
_file_locks: dict[str, threading.RLock] = {}
_file_locks_guard = threading.Lock()


def _file_lock(path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(path))
    with _file_locks_guard:
        return _file_locks.setdefault(key, threading.RLock())


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(int(epoch), timezone.utc).isoformat().replace("+00:00", "Z")


def _default_wait(cancel: threading.Event, seconds: float) -> bool:
    return cancel.wait(seconds)


def _default_spawn(run: Callable[[], None]) -> threading.Thread:
    thread = threading.Thread(target=run, name="bswat-github-login", daemon=True)
    thread.start()
    return thread


class GitHubConnection:
    """The device login in progress (in memory only) and the saved login (the token file) of one data directory."""

    def __init__(
        self,
        data_dir: Path,
        *,
        settings: GitHubSettings | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        wait: Callable[[threading.Event, float], bool] = _default_wait,
        spawn: Callable[[Callable[[], None]], Any] = _default_spawn,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "secrets" / TOKEN_FILENAME
        self.settings = settings or GitHubSettings.from_env()
        self._transport = transport
        self._clock = clock
        self._wait = wait
        self._spawn = spawn
        self._file_lock = _file_lock(self.path)
        self._lock = threading.Lock()  # guards self._login
        self._start_lock = threading.Lock()
        self._login: _Login | None = None
        self.poller: Any = None  # what `spawn` returned for the current login (a thread by default)

    # ------------------------------------------------------------------ HTTP

    def _request(self, method: str, url: str, *, secrets: tuple[str | None, ...] = (), **kwargs: Any) -> httpx.Response:
        try:
            with httpx.Client(transport=self._transport, timeout=HTTP_TIMEOUT_SEC) as client:
                return client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise GitHubError("network", detail=redact_github_tokens(f"{type(exc).__name__}: {exc}", *secrets)) from None

    def _post_form(self, path: str, form: dict[str, str]) -> dict[str, Any]:
        """POST to the web host. GitHub reports OAuth errors as HTTP 200 with an ``error`` field: returned as is."""
        response = self._request(
            "POST", f"{self.settings.web_url}{path}", data=form, headers={"Accept": "application/json"},
            secrets=tuple(form.get(k) for k in ("device_code", "refresh_token")),
        )
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            if response.status_code != 200:
                raise GitHubError("http_error", f"GitHub returned HTTP {response.status_code}")
            raise GitHubError("bad_response")
        if response.status_code != 200 and "error" not in data:
            raise GitHubError("http_error", f"GitHub returned HTTP {response.status_code}")
        return data

    def _api_get(self, path: str, params: dict[str, Any] | None = None, *, token: str | None = None) -> Any:
        """GET on the API with the saved token. A 401 gets one refresh and one more try, then "connect again"."""
        fixed = token is not None
        for attempt in (1, 2):
            if not fixed:
                result = self.access_token_result()
                if result.token is None:
                    raise GitHubError(result.reason or "not_connected")
                token = result.token
            response = self._request(
                "GET", f"{self.settings.api_url}{path}", params=params, secrets=(token,),
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            )
            if response.status_code == 401 and not fixed and attempt == 1:
                self._token_was_rejected(token)
                continue
            if response.status_code == 401:
                raise GitHubError("token_rejected")
            if response.status_code != 200:
                raise GitHubError("http_error", f"GitHub returned HTTP {response.status_code}")
            try:
                return response.json()
            except ValueError:
                raise GitHubError("bad_response") from None
        raise GitHubError("token_rejected")  # pragma: no cover - the loop always returns or raises

    # ------------------------------------------------------------ token file

    def _load(self) -> dict[str, Any] | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            return {"reconnect_reason": "store_unreadable"}
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        return data if isinstance(data, dict) else {"reconnect_reason": "store_unreadable"}

    def _save(self, record: dict[str, Any]) -> None:
        """Write the whole file to a private temporary file beside it, then replace: a reader never sees half."""
        directory = self.path.parent
        created = not directory.is_dir()
        directory.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            protect_secret_acl(directory, directory=True)
        elif created:
            os.chmod(directory, 0o700)
        tmp = directory / f".{TOKEN_FILENAME}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        try:
            with open_secret_file(tmp, flags=os.O_EXCL) as handle:
                json.dump(record, handle, indent=1)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _mark_reconnect(self, record: dict[str, Any], reason: str) -> TokenResult:
        """Drop the dead tokens and keep who was connected, so Studio can say whose login needs renewing."""
        try:
            self._save({
                "version": 1,
                "login": record.get("login"),
                "connected_at": record.get("connected_at"),
                "access_token": None,
                "access_token_expires_at": None,
                "refresh_token": None,
                "refresh_token_expires_at": None,
                "refreshed_at": record.get("refreshed_at"),
                "reconnect_reason": reason,
            })
        except OSError:
            pass  # the answer is the same; the next call finds the dead tokens and gets here again
        return TokenResult(None, reason)

    def _record_from_grant(self, grant: dict[str, Any], now: float, *, login: Any, connected_at: Any,
                           refreshed_at: float | None) -> dict[str, Any]:
        """``expires_in`` and the refresh token are absent when the App's tokens do not expire."""
        def until(key: str) -> int | None:
            value = grant.get(key)
            return int(now + float(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        refresh = grant.get("refresh_token")
        return {
            "version": 1,
            "login": login,
            "connected_at": connected_at,
            "access_token": str(grant["access_token"]),
            "access_token_expires_at": until("expires_in"),
            "refresh_token": str(refresh) if refresh else None,
            "refresh_token_expires_at": until("refresh_token_expires_in") if refresh else None,
            "refreshed_at": refreshed_at,
            "reconnect_reason": None,
        }

    # ---------------------------------------------------------- access token

    def access_token_result(self) -> TokenResult:
        """A token that is good for at least a few more minutes, refreshed first when needed, or why there is none."""
        with self._file_lock:
            record = self._load()
            if record is None:
                return TokenResult(None, "not_connected")
            if record.get("reconnect_reason") or not record.get("access_token"):
                return TokenResult(None, str(record.get("reconnect_reason") or "store_unreadable"))
            expires_at = record.get("access_token_expires_at")
            if expires_at is None or self._clock() < float(expires_at) - REFRESH_MARGIN_SEC:
                return TokenResult(str(record["access_token"]))
            return self._refresh(record)

    def access_token(self) -> str | None:
        return self.access_token_result().token

    def _refresh(self, record: dict[str, Any]) -> TokenResult:
        """Caller holds the file lock. The new pair is on disk before anyone can use it: GitHub has already
        cancelled the old pair by the time it answers."""
        now = self._clock()
        expires_at = record.get("access_token_expires_at")
        still_valid = expires_at is None or now < float(expires_at)
        refresh_token = record.get("refresh_token")
        if not refresh_token:
            return TokenResult(str(record["access_token"])) if still_valid else self._mark_reconnect(record, "token_expired")
        refresh_expires_at = record.get("refresh_token_expires_at")
        if refresh_expires_at is not None and now >= float(refresh_expires_at):
            return self._mark_reconnect(record, "refresh_expired")
        try:
            grant = self._post_form("/login/oauth/access_token", {
                "client_id": self.settings.client_id, "grant_type": "refresh_token", "refresh_token": str(refresh_token),
            })
        except GitHubError as exc:
            # GitHub could not be reached or failed: the saved pair is untouched, so this is not "connect again".
            return TokenResult(str(record["access_token"])) if still_valid else TokenResult(None, exc.reason)
        if grant.get("error") in ("incorrect_client_credentials", "unsupported_grant_type"):
            # GitHub refused the request itself (a wrong client ID in this start's settings), not the saved login.
            return TokenResult(str(record["access_token"])) if still_valid else TokenResult(None, "bad_client")
        if grant.get("error") or not grant.get("access_token"):
            return self._mark_reconnect(record, "refresh_rejected")
        fresh = self._record_from_grant(
            grant, now, login=record.get("login"), connected_at=record.get("connected_at"), refreshed_at=int(now),
        )
        try:
            self._save(fresh)
        except OSError:
            # Not on disk means not usable: after a restart nobody would know this pair, and the old one is dead.
            return TokenResult(None, "store_unwritable")
        return TokenResult(fresh["access_token"])

    def _token_was_rejected(self, used_token: str) -> None:
        """GitHub answered 401 to ``used_token``: refresh once, unless another caller already replaced it."""
        with self._file_lock:
            record = self._load()
            if not record or record.get("reconnect_reason") or record.get("access_token") != used_token:
                return
            if not record.get("refresh_token"):
                self._mark_reconnect(record, "token_rejected")
                return
            result = self._refresh({**record, "access_token_expires_at": 0})
            if result.token is None and result.reason not in _RECONNECT_REASONS:
                raise GitHubError(result.reason or "network")

    # ------------------------------------------------------------ device login

    def start_login(self) -> dict[str, Any]:
        """Ask GitHub for a code and start polling in the background. A login already waiting is returned as is."""
        with self._start_lock:
            with self._lock:
                waiting = self._login is not None and self._login.state == "pending"
            if waiting:
                return self.status()
            grant = self._post_form("/login/device/code", {"client_id": self.settings.client_id})
            if grant.get("error"):
                code = str(grant["error"])
                raise GitHubError(_LOGIN_ERRORS.get(code, ("error", "login_rejected"))[1], detail=code)
            try:
                login = _Login(
                    device_code=str(grant["device_code"]),
                    user_code=str(grant["user_code"]),
                    verification_uri=str(grant["verification_uri"]),
                    expires_at=self._clock() + float(grant.get("expires_in") or 900),
                    interval=max(1.0, float(grant.get("interval") or 5)),
                )
            except (KeyError, TypeError, ValueError):
                raise GitHubError("bad_response") from None
            with self._lock:
                self._login = login
            self.poller = self._spawn(lambda: self._poll_loop(login))
            return self.status()

    def cancel_login(self) -> bool:
        """Stop polling. The code stays valid on GitHub until it expires, but nothing will be saved from it."""
        with self._lock:
            login, self._login = self._login, None
        if login is None:
            return False
        login.cancel.set()
        return login.state == "pending"

    def _poll_loop(self, login: _Login) -> None:
        try:
            while not self._wait(login.cancel, login.interval):
                if self._clock() >= login.expires_at:
                    self._finish(login, "expired", "expired")
                    return
                if not self._poll_once(login):
                    return
        except Exception as exc:  # never let the thread die silently with the status stuck on "waiting"
            self._finish(login, "error", "bad_response", redact_github_tokens(repr(exc), login.device_code))

    def _poll_once(self, login: _Login) -> bool:
        """One request to the token endpoint. True: keep polling."""
        try:
            grant = self._post_form("/login/oauth/access_token", {
                "client_id": self.settings.client_id, "device_code": login.device_code, "grant_type": _DEVICE_GRANT,
            })
        except GitHubError:
            login.retrying = True
            return True
        login.retrying = False
        error = grant.get("error")
        if error == "authorization_pending":
            return True
        if error == "slow_down":
            asked = grant.get("interval")
            login.interval = float(asked) if isinstance(asked, (int, float)) and asked > 0 else login.interval + 5
            return True
        if error:
            state, reason = _LOGIN_ERRORS.get(str(error), ("error", "login_rejected"))
            self._finish(login, state, reason, str(error))
            return False
        token = grant.get("access_token")
        if not token:
            self._finish(login, "error", "bad_response")
            return False
        try:
            user = self._api_get("/user", token=str(token))
            name = user.get("login") if isinstance(user, dict) else None
            if not name:
                raise GitHubError("bad_response")
        except GitHubError as exc:
            self._finish(login, "error", "user_lookup_failed", exc.detail or str(exc))
            return False
        now = self._clock()
        record = self._record_from_grant(grant, now, login=str(name), connected_at=int(now), refreshed_at=None)
        with self._file_lock:
            # Checked under the lock disconnect and cancel use, so a cancelled login can never write the file.
            with self._lock:
                if login.cancel.is_set() or self._login is not login:
                    return False
            try:
                self._save(record)
            except OSError:
                self._finish(login, "error", "store_unwritable")
                return False
            with self._lock:
                if self._login is login:
                    self._login = None
        return False

    def _finish(self, login: _Login, state: str, reason: str, detail: str = "") -> None:
        with self._lock:
            if self._login is login and not login.cancel.is_set():
                login.state, login.reason = state, reason
                login.detail = redact_github_tokens(detail, login.device_code)[:200]

    # ----------------------------------------------------------------- status

    def status(self) -> dict[str, Any]:
        """What Studio may show. Built field by field: no token and no device code can get in."""
        out: dict[str, Any] = {
            "state": "not_connected", "login": None, "connected_at": None, "reason": None, "message": None,
            "detail": None, "user_code": None, "verification_uri": None, "code_expires_at": None, "retrying": False,
            "install_url": self.settings.install_url, "revoke_url": self.settings.revoke_url,
        }
        with self._lock:
            login = self._login
            pending = login is not None and login.state == "pending"
            if pending and self._clock() >= login.expires_at:
                login.state, login.reason, pending = "expired", "expired", False
            if pending:
                out.update(
                    state="pending", user_code=login.user_code, verification_uri=login.verification_uri,
                    code_expires_at=_iso(login.expires_at), retrying=login.retrying,
                )
                return out
            failed = (login.state, login.reason, login.detail) if login is not None else None
        record = self._load()
        if record is not None:
            reason = record.get("reconnect_reason")
            if not reason and not record.get("access_token"):
                reason = "store_unreadable"
            if not reason:
                # Known from the file alone, without asking GitHub: the refresh token's own expiry has passed.
                access_until, refresh_until = record.get("access_token_expires_at"), record.get("refresh_token_expires_at")
                now = self._clock()
                if access_until is not None and now >= float(access_until):
                    if not record.get("refresh_token"):
                        reason = "token_expired"
                    elif refresh_until is not None and now >= float(refresh_until):
                        reason = "refresh_expired"
            login_name = record.get("login")
            out.update(
                state="reconnect_needed" if reason else "connected",
                login=str(login_name) if login_name else None,
                connected_at=_iso(record.get("connected_at")) if isinstance(record.get("connected_at"), (int, float)) else None,
            )
            if reason:
                out.update(reason=str(reason), message=REASONS.get(str(reason), str(reason)))
        if failed is not None and (record is None or out["state"] == "reconnect_needed"):
            state, reason, detail = failed
            out.update(state=state, reason=reason, message=REASONS.get(reason or "", reason), detail=detail or None)
        return out

    def disconnect(self) -> bool:
        """Delete the local file. This cannot revoke the login on GitHub (that needs a client secret): the user
        does that on the page ``settings.revoke_url``."""
        self.cancel_login()
        with self._file_lock:
            try:
                self.path.unlink()
            except FileNotFoundError:
                return False
            return True

    # ---------------------------------------------------------------- listing

    def _paged(self, path: str, key: str) -> tuple[list[dict[str, Any]], int, bool]:
        """All items of a paged list up to the cap. Returns (items, GitHub's total, whether the cap cut it short)."""
        items: list[dict[str, Any]] = []
        total = 0
        for page in range(1, MAX_PAGES + 1):
            data = self._api_get(path, {"per_page": PER_PAGE, "page": page})
            if not isinstance(data, dict) or not isinstance(data.get(key), list):
                raise GitHubError("bad_response")
            batch = [item for item in data[key] if isinstance(item, dict)]
            items.extend(batch)
            total = max(int(data.get("total_count") or 0), len(items))
            if len(data[key]) < PER_PAGE or len(items) >= total:
                return items, total, False
        return items, total, len(items) < total

    def list_installations(self) -> dict[str, Any]:
        """The accounts the App is installed on, each with the repositories this user can reach through it."""
        found, total, truncated = self._paged("/user/installations", "installations")
        installations = []
        for item in found:
            account = item.get("account") if isinstance(item.get("account"), dict) else {}
            repos, repo_total, repos_truncated = self._paged(f"/user/installations/{int(item['id'])}/repositories", "repositories")
            installations.append({
                "id": int(item["id"]),
                "account": str(account.get("login") or ""),
                "account_type": str(account.get("type") or ""),
                "repository_selection": str(item.get("repository_selection") or ""),
                "total_count": repo_total,
                "truncated": repos_truncated,
                "repositories": [
                    {
                        "full_name": str(repo.get("full_name") or ""),
                        "private": bool(repo.get("private")),
                        "default_branch": str(repo.get("default_branch") or ""),
                        "clone_url": str(repo.get("clone_url") or ""),
                        "can_push": bool((repo.get("permissions") or {}).get("push")),
                    }
                    for repo in repos
                ],
            })
        return {"installations": installations, "total_count": total, "truncated": truncated, "page_cap": PER_PAGE * MAX_PAGES}

    def list_repositories(self) -> list[dict[str, Any]]:
        """Every reachable repository as one flat list, each with the account it is installed on."""
        return [
            {**repo, "account": inst["account"], "installation_id": inst["id"]}
            for inst in self.list_installations()["installations"]
            for repo in inst["repositories"]
        ]


# --------------------------------------------------------------- for other code

_connections: dict[str, GitHubConnection] = {}
_connections_guard = threading.Lock()


def _data_dir(config: Any) -> Path:
    return Path(getattr(config, "data_dir", config))


def connection_for(config: Any) -> GitHubConnection:
    """The one connection object of a data directory (``config`` is a BrokerConfig or the directory itself)."""
    data_dir = _data_dir(config)
    key = os.path.normcase(os.path.abspath(data_dir))
    with _connections_guard:
        if key not in _connections:
            _connections[key] = GitHubConnection(data_dir)
        return _connections[key]


def set_connection(connection: GitHubConnection) -> GitHubConnection:
    """Use this object for its data directory from now on (tests, with a stand-in transport and clock)."""
    with _connections_guard:
        _connections[os.path.normcase(os.path.abspath(connection.data_dir))] = connection
    return connection


def forget_connection(config: Any) -> None:
    with _connections_guard:
        connection = _connections.pop(os.path.normcase(os.path.abspath(_data_dir(config))), None)
    if connection is not None:
        connection.cancel_login()


def github_access_token_result(config: Any) -> TokenResult:
    """The token, or the reason there is none (``.reason`` is a key of REASONS, ``.message`` its text)."""
    return connection_for(config).access_token_result()


def github_access_token(config: Any) -> str | None:
    """A valid GitHub token for this Broker, refreshed first when it is about to expire; None when GitHub is not
    connected or the login must be renewed. Blocks (disk, maybe one request). Never store or log the result."""
    return github_access_token_result(config).token


def github_git_credentials(config: Any) -> tuple[str, str] | None:
    """(username, password) for git over HTTPS, or None."""
    token = github_access_token(config)
    return (GIT_USERNAME, token) if token else None


def github_repositories(config: Any) -> list[dict[str, Any]]:
    """The repositories the connected user can reach through the App: ``full_name``, ``private``,
    ``default_branch``, ``clone_url``, ``can_push``, ``account``, ``installation_id``. Raises GitHubError
    (``.reason``) when GitHub is not connected or cannot be reached."""
    return connection_for(config).list_repositories()
