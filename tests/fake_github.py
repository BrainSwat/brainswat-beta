"""A stand-in for github.com and api.github.com (F67): device login, token refresh with rotation, the user's
installations and repositories, and pull requests. `transport()` plugs it into httpx for unit tests; `serve()` puts
it on a loopback socket of this process, with git over HTTP beside it, so that one address is the whole GitHub: the
login, the API and the repositories git clones from and pushes to. Nothing here talks to the network."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_PULLS = re.compile(r"/repos/([^/]+)/([^/]+)/pulls(?:/(\d+))?")
_GIT = re.compile(r"/([^/]+)/([^/]+?)\.git/(info/refs|git-upload-pack|git-receive-pack)")


class FakeGitHub:
    def __init__(self, *, login: str = "octo-dev", expiring: bool = True) -> None:
        self.login = login
        self.expiring = expiring
        self.user_code = "WDJB-MJHT"
        self.verification_uri = "https://github.com/login/device"
        self.expires_in = 900
        self.interval = 5
        self.device_error: str | None = None  # the answer to "give me a code" when set
        self.poll_script: list[str | dict[str, Any]] = []  # answers given first, one per poll
        self.decision: str | None = None  # None (still waiting) | "approve" | an error code
        self.refresh_error: str | None = None
        self.installations: list[dict[str, Any]] = [{
            "id": 101, "account": {"login": login, "type": "User"}, "repository_selection": "selected",
            "repositories": [repo(f"{login}/api-server", private=True), repo(f"{login}/website")],
        }]
        self.device_codes: list[str] = []
        self.issued: list[str] = []  # every access and refresh token ever handed out
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self.refresh_count = 0
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.pulls: list[dict[str, Any]] = []  # every pull request opened, as it stands now
        self.pull_url = "https://github.com"  # what a pull request's page address starts with (never requested)
        self.git_seen: list[str] = []  # the Authorization header of every git request `serve()` received
        self._lock = threading.Lock()
        self._serial = 0

    # ----------------------------------------------------------------- tokens

    def _grant(self) -> dict[str, Any]:
        self._serial += 1
        tail = f"{self._serial:04d}" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7cF0xR"
        self.access_token = "ghu_" + tail
        self.issued.append(self.access_token)
        grant: dict[str, Any] = {"access_token": self.access_token, "token_type": "bearer", "scope": ""}
        if self.expiring:
            self.refresh_token = "ghr_" + tail + "uV3wX6yZ9aB2cD5eF8gH1jK4mN7pQ0rS"
            self.issued.append(self.refresh_token)
            grant.update(expires_in=28800, refresh_token=self.refresh_token, refresh_token_expires_in=15897600)
        else:
            self.refresh_token = None
        return grant

    # --------------------------------------------------------------- requests

    def handle(self, method: str, path: str, query: dict[str, str], form: dict[str, str],
               headers: dict[str, str], json_body: Any = None) -> tuple[int, Any]:
        with self._lock:
            self.requests.append((method, path, dict(form)))
            if path == "/login/device/code":
                if self.device_error:
                    return 200, {"error": self.device_error}
                code = f"dc{len(self.device_codes):02d}3f9a1c7e5b2d8f4a6c0e9b7d5f3a1c8e6b4d2f0a"
                self.device_codes.append(code)
                return 200, {
                    "device_code": code, "user_code": self.user_code, "verification_uri": self.verification_uri,
                    "expires_in": self.expires_in, "interval": self.interval,
                }
            if path == "/login/oauth/access_token":
                return 200, self._token(form)
            authorization = headers.get("authorization", "")
            if not self.access_token or authorization != f"Bearer {self.access_token}":
                return 401, {"message": "Bad credentials"}
            if path == "/user":
                return 200, {"login": self.login, "id": 1}
            if path == "/user/installations":
                return 200, self._page("installations", [
                    {k: v for k, v in inst.items() if k != "repositories"} for inst in self.installations
                ], query)
            for inst in self.installations:
                if path == f"/user/installations/{inst['id']}/repositories":
                    return 200, self._page("repositories", inst["repositories"], query)
            if pulls := _PULLS.fullmatch(path):
                return self._pull_request(method, pulls[1], pulls[2], pulls[3], query, json_body or {})
            return 404, {"message": "Not Found"}

    def repository(self, owner: str, name: str) -> dict[str, Any] | None:
        """The repository as the login reaches it through an installation; None when it does not."""
        for inst in self.installations:
            for item in inst["repositories"]:
                if item["full_name"] == f"{owner}/{name}":
                    return item
        return None

    def _pull_request(self, method: str, owner: str, name: str, number: str | None, query: dict[str, str],
                      body: dict[str, Any]) -> tuple[int, Any]:
        if self.repository(owner, name) is None:
            return 404, {"message": "Not Found"}  # as GitHub answers for a repository the token cannot reach
        mine = [pull for pull in self.pulls if (pull["owner"], pull["repo"]) == (owner, name)]
        if method == "GET" and number is None:
            return 200, [
                pull for pull in mine
                if pull["state"] == "open" and query.get("head") in (None, f"{owner}:{pull['head']}")
                and query.get("base") in (None, pull["base"])
            ]
        if method == "POST" and number is None:
            pull = {
                "owner": owner, "repo": name, "number": len(mine) + 1, "state": "open",
                "head": body["head"], "base": body["base"], "title": body["title"], "body": body["body"],
            }
            pull["html_url"] = f"{self.pull_url}/{owner}/{name}/pull/{pull['number']}"
            self.pulls.append(pull)
            return 201, pull
        found = next((pull for pull in mine if str(pull["number"]) == number), None)
        if method == "PATCH" and found:
            found.update({key: body[key] for key in ("title", "body") if key in body})
            return 200, found
        return 404, {"message": "Not Found"}

    def _token(self, form: dict[str, str]) -> dict[str, Any]:
        if form.get("grant_type") == "refresh_token":
            self.refresh_count += 1
            if self.refresh_error:
                return {"error": self.refresh_error}
            if not self.refresh_token or form.get("refresh_token") != self.refresh_token:
                return {"error": "bad_refresh_token", "error_description": "The refresh token passed is incorrect or expired."}
            return self._grant()
        if form.get("grant_type") != DEVICE_GRANT:
            return {"error": "unsupported_grant_type"}
        if not self.device_codes or form.get("device_code") != self.device_codes[-1]:
            return {"error": "incorrect_device_code"}
        step = self.poll_script.pop(0) if self.poll_script else self.decision
        if step is None:
            return {"error": "authorization_pending"}
        if isinstance(step, dict):
            return step
        if step == "approve":
            self.decision = None
            return self._grant()
        return {"error": step}

    @staticmethod
    def _page(key: str, items: list[dict[str, Any]], query: dict[str, str]) -> dict[str, Any]:
        per_page, page = int(query.get("per_page", 30)), int(query.get("page", 1))
        return {"total_count": len(items), key: items[(page - 1) * per_page: page * per_page]}

    def transport(self) -> httpx.MockTransport:
        def respond(request: httpx.Request) -> httpx.Response:
            url = urlsplit(str(request.url))
            form, json_body = _read_body(request.headers.get("content-type", ""), request.content)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            status, body = self.handle(request.method, url.path, query, form, dict(request.headers), json_body)
            return httpx.Response(status, content=json.dumps(body), headers={"content-type": "application/json"})

        return httpx.MockTransport(respond)

    @contextmanager
    def serve(self, git_root: Path | None = None,
              extra: Callable[[str, str], tuple[int, str] | None] | None = None) -> Iterator[str]:
        """This GitHub on a loopback socket of this process; yields its address (`http://127.0.0.1:<port>`), which
        is the web address, the API address and the host of every repository's git address at once.

        With `git_root` (a directory holding `<owner>/<repo>.git` bare repositories) git is served too, as GitHub
        serves it to a login: the Basic password must be the access token valid now (else 401, the answer a caller
        without a login gets for a private repository and for one that does not exist alike), the repository must
        be one the login reaches through an installation (else 404), and a push needs its `push` permission (else
        403). `extra(method, path)` may answer a request first with `(status, html)`: a browser check's own pages."""
        from ma_git.git_http_gateway import _parse_cgi_response, find_git_http_backend

        fake = self
        backend = find_git_http_backend() if git_root is not None else None

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, data: bytes, headers: dict[str, str]) -> None:
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _git(self, owner: str, name: str, service_path: str, query: str, body: bytes) -> None:
                auth = self.headers.get("Authorization", "")
                fake.git_seen.append(auth)
                token = fake.access_token
                expected = "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
                if not token or auth != expected:
                    return self._send(401, b"", {"WWW-Authenticate": 'Basic realm="GitHub"'})
                found = fake.repository(owner, name)
                if found is None:
                    return self._send(404, b"Repository not found.\n", {"Content-Type": "text/plain"})
                pushing = service_path == "git-receive-pack" or "service=git-receive-pack" in query
                if pushing and not found["permissions"]["push"]:
                    return self._send(403, b"", {})
                env = {
                    **os.environ, "GIT_PROJECT_ROOT": str(git_root), "GIT_HTTP_EXPORT_ALL": "1",
                    "REQUEST_METHOD": self.command, "PATH_INFO": f"/{owner}/{name}.git/{service_path}",
                    "QUERY_STRING": query, "REMOTE_USER": fake.login,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
                    "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                    "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                }
                status, headers, out = _parse_cgi_response(
                    subprocess.run([str(backend)], input=body, env=env, capture_output=True, check=False).stdout
                )
                self._send(status, out, dict(headers))

            def _do(self) -> None:
                url = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if extra and (page := extra(self.command, url.path)) is not None:
                    return self._send(page[0], page[1].encode("utf-8"), {"Content-Type": "text/html; charset=utf-8"})
                if backend and (git := _GIT.fullmatch(url.path)):
                    return self._git(git[1], git[2], git[3], url.query, body)
                form, json_body = _read_body(self.headers.get("Content-Type", ""), body)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                headers = {key.lower(): value for key, value in self.headers.items()}
                status, answer = fake.handle(self.command, url.path, query, form, headers, json_body)
                self._send(status, json.dumps(answer).encode("utf-8"), {"Content-Type": "application/json"})

            do_GET = do_POST = do_PATCH = _do

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}"
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(10)

    def secrets(self) -> list[str]:
        """Everything that must never leave the token file or the server's memory."""
        return [*self.issued, *self.device_codes]


def _read_body(content_type: str, content: bytes) -> tuple[dict[str, str], Any]:
    """(form fields, JSON body) of a request: the login endpoints take a form, the API takes JSON."""
    if "json" in content_type:
        try:
            return {}, json.loads(content or b"null")
        except ValueError:
            return {}, None
    return {k: v[0] for k, v in parse_qs(content.decode("utf-8")).items()}, None


def repo(full_name: str, *, private: bool = False, push: bool = True, default_branch: str = "main",
         host: str = "https://github.com") -> dict[str, Any]:
    return {
        "id": abs(hash(full_name)) % 10**8, "full_name": full_name, "name": full_name.split("/", 1)[1],
        "private": private, "default_branch": default_branch, "clone_url": f"{host}/{full_name}.git",
        "permissions": {"admin": False, "push": push, "pull": True},
    }
