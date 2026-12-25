"""Operator auth on the unified server's own routes (Studio UI, /api/live/*, /api/state).

These routes can dispatch tasks whose verification commands run on worker machines, run env commands and
mint pairing tokens, so off-localhost they must never be reachable without the operator token.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import os
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from ma_core.compression import CompressionMiddleware
from ma_core.config import BrokerConfig
from ma_core.operator_auth import COOKIE_NAME, LoginCodeStore, ensure_operator_secrets, is_loopback_bind
from ma_core.security import resolve_secret_ref
from ma_core.serve import create_unified_app, main

UNSET_ENV = "env:MA_TEST_DEFINITELY_UNSET_SECRET"
REMOTE_CLIENT = ("10.1.2.3", 50000)

# Operator-only actions and Studio state.
SENSITIVE_REQUESTS = [
    ("POST", "/api/live/mobile-login", None),
    ("GET", "/api/live/mobile-login/unknown", None),
    ("POST", "/api/live/runs/run-x/tasks", {"title": "t", "target_agent": "local-mock-1", "verify_cmd": "id"}),
    ("POST", "/api/live/env/exec", {"agent_id": "a", "env_id": "e", "command": "id"}),
    ("POST", "/api/live/nodes/pairing-tokens", {"suggested_node_id": "rogue"}),
    ("POST", "/api/live/projects/multi-agent/integration/fast-forward", {"commit": "HEAD"}),
    ("GET", "/api/live/projects/multi-agent/deletion", None),
    ("POST", "/api/live/projects/multi-agent/delete", {"project_id": "multi-agent"}),
    ("GET", "/api/state", None),
    ("GET", "/api/live/brain-status", None),
]


def _cfg(tmp: Path, mode: str) -> BrokerConfig:
    return BrokerConfig(
        host="127.0.0.1",
        port=8443,
        data_dir=tmp / "data",
        network_mode=mode,
        allow_loopback_dev=True,
        worker_token_ref=UNSET_ENV,
        hmac_secret_ref=UNSET_ENV,
        dashboard_token_ref=UNSET_ENV,
    )


def _send(client: TestClient, method: str, path: str, body: dict | None, **kw):
    return client.request(method, path, json=body, **kw)


class LanModeOperatorAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self._tmp.name), "lan")
        self.app = create_unified_app(self.cfg, auto_seed_project=True, start_local_worker=False)
        self.token = self.app.state.operator_token

    def tearDown(self) -> None:
        self.app.state.storage.close()
        self._tmp.cleanup()

    def test_startup_login_link_only_on_terminal(self) -> None:
        self.cfg.public_url = "https://studio.example"
        for ref in (self.cfg.dashboard_token_ref, "env:MA_DASHBOARD_TOKEN", f"literal:{self.token}"):
            self.cfg.dashboard_token_ref = ref
            for terminal in (False, True):
                output = io.StringIO()
                with (
                    patch("ma_core.serve.BrokerConfig", return_value=self.cfg),
                    patch("ma_core.serve.create_unified_app", return_value=self.app),
                    patch("ma_core.serve.uvicorn.run"),
                    patch("sys.stdout", output),
                    patch.object(output, "isatty", return_value=terminal),
                ):
                    main(["serve", "--network-mode", "lan"])
                banner = output.getvalue()
                if terminal:
                    self.assertIn(f"https://studio.example/?token={self.token}", banner)
                else:
                    self.assertNotIn(self.token, banner)
                    self.assertIn("https://studio.example", banner)
                    self.assertIn("dashboard_token_ref" if ref.startswith("literal:") else ref, banner)
                    self.assertIn("Authorization: Bearer", banner)

    def test_sensitive_routes_reject_unauthenticated_clients_remote_and_loopback(self) -> None:
        # Loopback is not trusted outside local mode: behind a reverse proxy every request is loopback.
        for client_addr in (REMOTE_CLIENT, ("127.0.0.1", 50000)):
            client = TestClient(self.app, client=client_addr)
            for method, path, body in SENSITIVE_REQUESTS:
                with self.subTest(client=client_addr, path=path):
                    resp = _send(client, method, path, body)
                    self.assertEqual(resp.status_code, 401, resp.text)
                    self.assertIn("error", resp.json())
            self.assertEqual(client.get("/").status_code, 401)

    def test_bearer_token_grants_access(self) -> None:
        client = TestClient(self.app, client=REMOTE_CLIENT)
        auth = {"Authorization": f"Bearer {self.token}"}
        self.assertEqual(client.get("/api/state", headers=auth).status_code, 200)
        issued = client.post("/api/live/nodes/pairing-tokens", json={"suggested_node_id": "box"}, headers=auth)
        self.assertEqual(issued.status_code, 200, issued.text)
        self.assertTrue(issued.json()["pairing_token"].startswith("map_"))
        bad = client.get("/api/state", headers={"Authorization": "Bearer nope"})
        self.assertEqual(bad.status_code, 401)

    def test_studio_assets_require_cache_revalidation(self) -> None:
        client = TestClient(self.app, client=REMOTE_CLIENT)
        auth = {"Authorization": f"Bearer {self.token}"}
        for path in ("/", "/index.html", "/js/core.js", "/js/bootstrap.js", "/styles.css"):
            with self.subTest(path=path):
                response = client.get(path, headers=auth)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-cache")
                if path != "/":  # a page this small is sent as it is
                    self.assertEqual(response.headers["Content-Encoding"], "gzip")
                unchanged = client.get(path, headers={**auth, "If-None-Match": response.headers["ETag"]})
                self.assertEqual(unchanged.status_code, 304)
                self.assertEqual(unchanged.headers["Cache-Control"], "no-cache")
                self.assertEqual(unchanged.headers["ETag"], response.headers["ETag"])

    def test_browser_gets_the_sign_in_page_and_programs_keep_json(self) -> None:
        client = TestClient(self.app, client=REMOTE_CLIENT)
        html = {"Accept": "text/html,*/*"}
        for path, reason in (("/", "token"), ("/?token=wrong", "bad_token"), ("/?login_code=old", "bad_code")):
            page = client.get(path, headers=html)
            self.assertEqual(page.status_code, 401)
            self.assertIn(f'data-reason="{reason}"', page.text)
            self.assertIn("bswat login", page.text)
        self.assertIn("error", client.get("/api/state").json())

    def test_sign_in_form(self) -> None:
        client = TestClient(self.app, client=REMOTE_CLIENT)
        self.assertEqual(client.get("/login").status_code, 401)
        for body in ({"token": "wrong"}, {"token": ""}, {"token": None}, {}, [], {"token": "x" * 5000}):
            refused = client.post("/login", json=body)
            self.assertEqual((refused.status_code, "set-cookie" in refused.headers), (401, False), body)
        self.assertEqual(client.post("/login", content=b"not json").status_code, 401)
        crossed = client.post("/login", json={"token": self.token}, headers={"Origin": "https://evil.example"})
        self.assertEqual(crossed.status_code, 403)
        signed_in = client.post("/login", json={"token": self.token}, headers={"Origin": "http://testserver"})
        self.assertEqual(signed_in.status_code, 204)
        self.assertIn("HttpOnly; SameSite=Strict", signed_in.headers["set-cookie"])
        self.assertEqual(client.get("/login").status_code, 204)
        self.assertEqual(client.get("/api/state").status_code, 200)

    def test_login_url_sets_strict_httponly_cookie_and_strips_token(self) -> None:
        client = TestClient(self.app, client=REMOTE_CLIENT)
        self.assertEqual(client.get("/?token=wrong", follow_redirects=False).status_code, 401)

        resp = client.get(f"/?token={self.token}&canvas=main", follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/?canvas=main")
        set_cookie = resp.headers["set-cookie"]
        self.assertIn(f"{COOKIE_NAME}=", set_cookie)
        self.assertIn("Max-Age=2592000", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)

        # The client now holds the cookie: UI and same-origin API calls work without a header.
        self.assertEqual(client.get("/").status_code, 200)
        self.assertEqual(client.get("/api/state").status_code, 200)
        same_origin = client.post(
            "/api/live/nodes/pairing-tokens", json={"suggested_node_id": "b1"}, headers={"Origin": "http://testserver"}
        )
        self.assertEqual(same_origin.status_code, 200, same_origin.text)

    def test_mobile_login_url_uses_public_base_and_only_a_short_lived_code(self) -> None:
        client = TestClient(self.app, base_url="http://[::1]:8443")
        client.cookies.set(COOKIE_NAME, self.token)
        local = client.post("/api/live/mobile-login").json()
        self.assertTrue(local["base_is_loopback"])
        self.assertTrue(local["url"].startswith("http://[::1]:8443/?login_code="))
        self.cfg.public_url = "https://studio.example/"
        data = client.post("/api/live/mobile-login").json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["base_is_loopback"])
        self.assertEqual(data["ttl_sec"], 300)
        self.assertRegex(data["url"], r"^https://studio\.example/\?login_code=[\w-]{32}$")
        self.assertNotIn(self.token, data["url"])
        self.assertNotIn(data["code_id"], data["url"])

    def test_mobile_login_sets_cookie_before_navigation_and_rejects_reuse(self) -> None:
        phone = TestClient(self.app, base_url="https://studio.example", client=REMOTE_CLIENT)
        auth = {"Authorization": f"Bearer {self.token}"}
        url = phone.post("/api/live/mobile-login", headers=auth).json()["url"]
        resp = phone.get(url + "&canvas=main", follow_redirects=False)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/html", resp.headers["content-type"])
        self.assertEqual(resp.headers["cache-control"], "no-store")
        self.assertEqual(resp.headers["referrer-policy"], "no-referrer")
        self.assertIn('location.replace("/?canvas=main")', resp.text)
        self.assertIn("<noscript>", resp.text)
        self.assertNotIn("login_code", resp.text)
        for flag in ("HttpOnly", "SameSite=Strict", "Secure"):
            self.assertIn(flag, resp.headers["set-cookie"])
        self.assertEqual(phone.get("/").status_code, 200)
        reused = phone.get(url)
        self.assertEqual(reused.status_code, 401)
        self.assertIn("already used", reused.json()["error"])

    def test_mobile_login_expires_at_five_minutes(self) -> None:
        now = 1000
        codes = self.app.state.login_codes = LoginCodeStore(clock=lambda: now)
        code_id, code, expiry = codes.mint()
        now += 300
        self.assertEqual(expiry, now)
        self.assertEqual(TestClient(self.app).get(f"/?login_code={code}").status_code, 401)
        self.assertEqual(codes.status(code_id), "expired")

    def test_mobile_login_status_tracks_redemption_without_disclosing_code(self) -> None:
        studio = TestClient(self.app)
        studio.cookies.set(COOKIE_NAME, self.token)
        data = studio.post("/api/live/mobile-login").json()
        path = "/api/live/mobile-login/" + data["code_id"]
        self.assertEqual(studio.get(path).json(), {"ok": True, "status": "pending"})
        self.assertEqual(TestClient(self.app).head(data["url"]).status_code, 200)
        self.assertEqual(studio.get(path).json(), {"ok": True, "status": "used"})
        self.assertEqual(studio.get(path + "-missing").json(), {"ok": True, "status": "unknown"})

    def test_mobile_login_evicts_oldest_outstanding_code(self) -> None:
        codes = LoginCodeStore()
        issued = [codes.mint() for _ in range(21)]
        self.assertFalse(codes.redeem(issued[0][1]))
        self.assertTrue(codes.redeem(issued[1][1]))

    def test_cookie_cannot_authorize_cross_origin_state_change(self) -> None:
        client = TestClient(self.app, client=REMOTE_CLIENT)
        client.cookies.set(COOKIE_NAME, self.token)
        resp = client.post(
            "/api/live/nodes/pairing-tokens", json={"suggested_node_id": "x"}, headers={"Origin": "http://evil.example"}
        )
        self.assertEqual(resp.status_code, 403)
        # Reads are not state changes; a foreign Origin on GET is not rejected by the CSRF check.
        self.assertEqual(client.get("/api/state", headers={"Origin": "http://evil.example"}).status_code, 200)

    def test_self_authenticated_broker_routes_are_left_to_their_own_auth(self) -> None:
        client = TestClient(self.app)  # loopback "testclient"
        self.assertEqual(client.get("/api/health").status_code, 200)
        # Brain RPC: loopback is not enough off localhost (proxied requests are all loopback); token required.
        self.assertEqual(client.get("/api/v1/brain/projects").status_code, 401)
        brain = client.get("/api/v1/brain/projects", headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(brain.status_code, 200)
        self.assertEqual(client.get("/api/v1/brain/projects", headers={"Authorization": "Bearer nope"}).status_code, 401)
        self.assertEqual(client.get("/api/v1/dashboard/projects").status_code, 401)  # its own token check
        dash = client.get("/api/v1/dashboard/projects", headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(dash.status_code, 200)
        self.assertEqual(client.get("/git/multi-agent.git/info/refs?service=git-upload-pack").status_code, 401)

    def test_mcp_brain_client_authenticates_with_operator_token(self) -> None:
        import asyncio
        import socket

        import httpx
        import uvicorn

        from ma_brain.mcp_server import BrokerBrainClient

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                threading.Event().wait(0.05)
            url = f"http://127.0.0.1:{port}"
            with self.assertLogs("uvicorn.access", level="INFO") as logs:
                _, code, _ = self.app.state.login_codes.mint()
                httpx.get(f"{url}/?login_code={code}", trust_env=False)
                login = httpx.get(f"{url}/?token={self.token}", trust_env=False)
            self.assertEqual(login.status_code, 303)
            self.assertNotIn(self.token, "\n".join(logs.output))
            self.assertNotIn(code, "\n".join(logs.output))
            projects = asyncio.run(BrokerBrainClient(broker_url=url, token=self.token).call("GET", "/api/v1/brain/projects"))
            self.assertIn("projects", projects)
            with self.assertRaisesRegex(RuntimeError, "401"):
                asyncio.run(BrokerBrainClient(broker_url=url).call("GET", "/api/v1/brain/projects"))
        finally:
            server.should_exit = True
            thread.join(timeout=5)

    def test_no_guessable_dev_secrets_outside_local_mode(self) -> None:
        for attr in ("worker_token_ref", "hmac_secret_ref", "dashboard_token_ref"):
            ref = getattr(self.cfg, attr)
            self.assertTrue(ref.startswith("file:"), ref)
            path = Path(ref[5:])
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            value = resolve_secret_ref(ref)
            self.assertNotIn(value, ("dev-worker-token", "dev-hmac-secret", "dev-dashboard-token"))
            self.assertGreaterEqual(len(value), 32)

        # A restart reuses the persisted secrets, so paired workers and the login URL keep working.
        again = _cfg(Path(self._tmp.name), "lan")
        ensure_operator_secrets(again)
        self.assertEqual(resolve_secret_ref(again.dashboard_token_ref), self.token)


class LocalModeOperatorAuthTests(unittest.TestCase):
    def test_local_mode_serves_loopback_only_without_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp), "local")
            app = create_unified_app(cfg, auto_seed_project=True, start_local_worker=False)
            try:
                self.assertEqual(cfg.dashboard_token_ref, UNSET_ENV, "local mode must not generate secrets")
                self.assertEqual(TestClient(app).get("/api/state").status_code, 200)
                mint = TestClient(app).post("/api/live/mobile-login")
                self.assertEqual(mint.status_code, 409)
                self.assertEqual(mint.json()["reason"], "local_mode")
                remote = TestClient(app, client=REMOTE_CLIENT)
                self.assertEqual(TestClient(app).get("/api/v1/brain/projects").status_code, 200)
                self.assertEqual(remote.get("/api/v1/brain/projects").status_code, 403)
                for method, path, body in SENSITIVE_REQUESTS:
                    with self.subTest(path=path):
                        self.assertEqual(_send(remote, method, path, body).status_code, 403)
            finally:
                app.state.storage.close()


    def test_local_mode_refuses_what_another_web_page_sends(self) -> None:
        """No sign-in guards local mode, and the pages of other sites run in the same browser."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = create_unified_app(_cfg(Path(tmp.name), "local"), start_local_worker=False)
        self.addCleanup(app.state.storage.close)
        ours = {"host": "127.0.0.1:8443"}
        cases = [  # method, path, headers, allowed
            ("GET", "/api/state", {}, True),  # a program
            ("GET", "/api/state", {**ours, "sec-fetch-site": "same-origin", "sec-fetch-mode": "cors"}, True),
            ("GET", "/api/state", {**ours, "sec-fetch-site": "none", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}, True),
            ("PUT", "/api/state", {**ours, "origin": "http://127.0.0.1:8443", "sec-fetch-site": "same-origin"}, True),
            ("GET", "/api/state", {"host": "localhost:8443"}, True), ("GET", "/api/state", {"host": "[::1]:8443"}, True),
            ("GET", "/api/state", {"host": "my-pc:8443"}, True), ("GET", "/api/state", {"host": "app.localhost:8443"}, True),
            # another site, another port here, a page without an origin of its own
            ("GET", "/api/live/folders", {**ours, "sec-fetch-site": "cross-site", "sec-fetch-mode": "no-cors"}, False),
            ("GET", "/api/live/folders", {**ours, "sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}, False),
            ("GET", "/api/state", {**ours, "sec-fetch-site": "same-site", "sec-fetch-mode": "cors"}, False),
            ("PUT", "/api/state", {**ours, "origin": "https://evil.example"}, False),
            ("PUT", "/api/state", {**ours, "origin": "http://127.0.0.1:3000"}, False),
            ("PUT", "/api/state", {**ours, "origin": "null"}, False),
            # its name pointed at this computer: then it is its own origin
            ("GET", "/api/state", {"host": "evil.example:8443"}, False),
            ("PUT", "/api/state", {"host": "evil.example:8443", "origin": "http://evil.example:8443"}, False),
            ("GET", "/api/v1/brain/projects", {"host": "evil.example:8443"}, False),
            # a link from elsewhere opens Studio, and nothing puts it into a frame
            ("GET", "/index.html", {**ours, "sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}, True),
            ("GET", "/index.html", {**ours, "sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate", "sec-fetch-dest": "iframe"}, False),
        ]
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            for method, path, headers, allowed in cases:
                with self.subTest(method=method, path=path, headers=headers):
                    response = client.request(method, path, headers=headers, **({"json": {}} if method == "PUT" else {}))
                    self.assertEqual("another web page" not in response.text, allowed, response.text[:200])
                    self.assertEqual(response.status_code == 403, not allowed)

class WindowsSecretAclTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows ACLs")
    def test_windows_secret_acls_on_create_and_restart(self) -> None:
        import pywintypes
        import win32api
        import win32con
        import win32security

        from ma_core.config import WorkerConfig, load_paired_credentials, save_paired_credentials
        from ma_worker.brain_provision import store_brain_token
        from ma_worker.daemon import WorkerDaemon

        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        finally:
            token.Close()

        def grant_users_read(path: Path, *, inherit: bool = False) -> None:
            flags = "(OI)(CI)" if inherit else ""
            subprocess.run(["icacls", str(path), "/grant", f"*S-1-5-32-545:{flags}R"], check=True, capture_output=True)

        def assert_private(path: Path) -> None:
            descriptor = win32security.GetNamedSecurityInfo(
                str(path), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION,
            )
            self.assertTrue(descriptor.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED, path)
            acl = descriptor.GetSecurityDescriptorDacl()
            self.assertEqual(acl.GetAceCount(), 1, path)
            (ace_type, ace_flags), _, sid = acl.GetAce(0)
            self.assertEqual(ace_type, win32security.ACCESS_ALLOWED_ACE_TYPE, path)
            self.assertFalse(ace_flags & win32security.INHERITED_ACE, path)
            self.assertEqual(sid, user, path)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grant_users_read(root, inherit=True)
            cfg = _cfg(root, "lan")
            ensure_operator_secrets(cfg)
            secrets_dir = cfg.data_dir / "secrets"
            dashboard = secrets_dir / "dashboard_token"
            creds = {"worker_token": "test-only-worker-token", "hmac_secret": "test-only-hmac-secret"}
            credentials = save_paired_credentials(root, creds)
            brain_token = store_brain_token(root, "planner", "test-only-brain-token")
            for path in (secrets_dir, *secrets_dir.iterdir(), credentials, brain_token.parent, brain_token):
                with self.subTest(created=path.name):
                    assert_private(path)

            for path in (dashboard, credentials, brain_token):
                grant_users_read(path)
            grant_users_read(secrets_dir, inherit=True)
            grant_users_read(brain_token.parent, inherit=True)
            ensure_operator_secrets(cfg)
            self.assertTrue(load_paired_credentials(root) == creds)
            WorkerDaemon(WorkerConfig(local_root=root))
            for path in (secrets_dir, dashboard, credentials, brain_token.parent, brain_token):
                with self.subTest(repaired=path.name):
                    assert_private(path)

            grant_users_read(dashboard)
            with patch.object(win32security, "SetNamedSecurityInfo", side_effect=pywintypes.error(5, "test", "denied")):
                with self.assertLogs("ma_core.secret_files", level="WARNING") as logs:
                    ensure_operator_secrets(cfg)
                    ensure_operator_secrets(cfg)
            self.assertEqual(len(logs.output), 1)
            self.assertIn(str(dashboard), logs.output[0])
            self.assertGreaterEqual(len(resolve_secret_ref(cfg.dashboard_token_ref)), 32)


class LoopbackBindTests(unittest.TestCase):
    def test_bind_address_classification(self) -> None:
        for host in ("127.0.0.1", "127.0.0.2", "::1", "localhost"):
            self.assertTrue(is_loopback_bind(host), host)
        for host in ("0.0.0.0", "", "::", "100.100.10.2", "192.168.1.5", "studio.example"):
            self.assertFalse(is_loopback_bind(host), host)


@pytest.mark.parametrize("path, client, headers, packed", [
    ("/api/live/snapshot", "10.0.0.9", {}, True),
    ("/app/assets/index-abc.js", "10.0.0.9", {}, True),
    ("/api/live/snapshot", "127.0.0.1", {}, False),  # the same computer
    ("/api/live/snapshot", "127.0.0.1", {"x-forwarded-for": "10.0.0.9"}, True),  # through a proxy on it
    ("/app/assets/index-abc.js", "10.0.0.9", {"range": "bytes=0-9"}, False),
    ("/api/live/events", "10.0.0.9", {}, False),
    ("/api/live/files/raw", "10.0.0.9", {}, False),
    ("/api/v1/worker/stream", "10.0.0.9", {}, False),
    ("/git/p.git/info/refs", "10.0.0.9", {}, False),
])
def test_only_pages_and_their_data_are_compressed_and_only_for_other_devices(path, client, headers, packed) -> None:
    body = b'{"a": 1}' * 1000

    async def inner(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), (b"etag", b'"v1"')]})
        await send({"type": "http.response.body", "body": body})

    sent: list[dict] = []

    async def send(message) -> None:
        sent.append(message)

    raw = {"host": "127.0.0.1:8443", "accept-encoding": "gzip, br", **headers}
    scope = {"type": "http", "method": "GET", "path": path, "client": (client, 5),
             "headers": [(name.encode(), value.encode()) for name, value in raw.items()]}
    asyncio.run(CompressionMiddleware(inner)(scope, None, send))
    answer = dict(sent[0]["headers"])
    assert (answer.get(b"content-encoding") == b"gzip", answer[b"etag"]) == (packed, b'W/"v1"' if packed else b'"v1"')
    assert int(answer[b"content-length"]) == len(sent[1]["body"])
    assert (gzip.decompress(sent[1]["body"]) if packed else sent[1]["body"]) == body


if __name__ == "__main__":
    unittest.main()
