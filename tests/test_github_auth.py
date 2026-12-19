"""F67 part 2: GitHub App device login, the token file, refresh, and the repository list, against a stand-in GitHub."""

from __future__ import annotations

import io
import json
import logging
import os
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_git import github_auth
from ma_git.github_auth import (
    GitHubConnection, GitHubError, GitHubSettings, forget_connection, github_access_token, github_repositories,
    redact_github_tokens, set_connection,
)

from tests.fake_github import FakeGitHub, repo

UNSET_ENV = "env:MA_TEST_DEFINITELY_UNSET_SECRET"
REMOTE_CLIENT = ("10.1.2.3", 50000)
SETTINGS = GitHubSettings(client_id="Iv1.testclient", web_url="https://github.test", api_url="https://api.github.test")


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class GitHubCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name) / "data"
        self.fake = FakeGitHub()
        self.clock = Clock()
        self.waits: list[float] = []
        self.pollers: list = []
        self.conn = self.connection()

    def connection(self, transport: httpx.BaseTransport | None = None) -> GitHubConnection:
        def wait(cancel: threading.Event, seconds: float) -> bool:
            # Stands in for sleeping: time passes at once, and the wait is on record.
            self.waits.append(seconds)
            self.clock.now += seconds
            return cancel.is_set()

        return GitHubConnection(
            self.data_dir, settings=SETTINGS, transport=transport or self.fake.transport(), clock=self.clock,
            wait=wait, spawn=self.pollers.append,
        )

    def app(self, mode: str = "local"):
        """The whole server on this data directory, talking to the stand-in GitHub."""
        cfg = BrokerConfig(
            host="127.0.0.1", port=8443, data_dir=self.data_dir, network_mode=mode, allow_loopback_dev=True,
            worker_token_ref=UNSET_ENV, hmac_secret_ref=UNSET_ENV, dashboard_token_ref=UNSET_ENV,
        )
        app = create_unified_app(cfg, auto_seed_project=True, start_local_worker=False)
        self.addCleanup(app.state.storage.close)
        set_connection(self.conn)
        self.addCleanup(forget_connection, self.data_dir)
        return app

    def connect(self) -> dict:
        """A finished login: start, GitHub approves, the poller runs to its end."""
        self.fake.decision = "approve"
        self.conn.start_login()
        self.pollers.pop()()
        self.waits.clear()
        return json.loads(self.conn.path.read_text(encoding="utf-8"))


class DeviceLoginTests(GitHubCase):
    def test_login_waits_slows_down_when_told_and_saves_the_token_with_the_account_name(self) -> None:
        self.fake.poll_script = ["authorization_pending", {"error": "slow_down", "interval": 10}, "approve"]
        started = self.conn.start_login()
        self.assertEqual((started["state"], started["user_code"]), ("pending", "WDJB-MJHT"))
        self.assertEqual(started["verification_uri"], "https://github.com/login/device")
        self.assertEqual(started["code_expires_at"], "2027-01-15T08:15:00Z")
        self.assertFalse(self.conn.path.exists())

        self.pollers.pop()()

        self.assertEqual(self.waits, [5, 5, 10])
        status = self.conn.status()
        self.assertEqual((status["state"], status["login"], status["user_code"]), ("connected", "octo-dev", None))
        saved = json.loads(self.conn.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["access_token"], self.fake.access_token)
        self.assertEqual(saved["refresh_token"], self.fake.refresh_token)
        connected = int(self.clock.now)
        self.assertEqual(saved["access_token_expires_at"], connected + 28800)
        self.assertEqual(saved["refresh_token_expires_at"], connected + 15897600)
        self.assertEqual((saved["login"], saved["connected_at"]), ("octo-dev", connected))
        self.assertEqual(self.conn.access_token(), self.fake.access_token)

    def test_a_code_nobody_entered_expires_by_githubs_word_or_by_the_clock(self) -> None:
        self.fake.decision = "expired_token"
        self.conn.start_login()
        self.pollers.pop()()
        status = self.conn.status()
        self.assertEqual((status["state"], status["reason"]), ("expired", "expired"))

        self.fake.decision = None
        self.fake.expires_in = 12
        self.conn.start_login()
        self.waits.clear()
        self.pollers.pop()()
        self.assertEqual(self.waits, [5, 5, 5])  # two polls, then the code's own lifetime is over
        self.assertEqual(self.conn.status()["state"], "expired")
        self.assertFalse(self.conn.path.exists())

    def test_a_request_refused_on_github_ends_as_denied_and_saves_nothing(self) -> None:
        self.fake.decision = "access_denied"
        self.conn.start_login()
        self.pollers.pop()()
        status = self.conn.status()
        self.assertEqual((status["state"], status["reason"]), ("denied", "denied"))
        self.assertIn("cancelled on GitHub", status["message"])
        self.assertFalse(self.conn.path.exists())

    def test_device_login_turned_off_is_said_so_at_the_start_and_while_polling(self) -> None:
        self.fake.device_error = "device_flow_disabled"
        with self.assertRaises(GitHubError) as raised:
            self.conn.start_login()
        self.assertEqual(raised.exception.reason, "device_flow_disabled")
        self.assertEqual(self.pollers, [])

        self.fake.device_error = None
        self.fake.decision = "device_flow_disabled"
        self.conn.start_login()
        self.pollers.pop()()
        status = self.conn.status()
        self.assertEqual((status["state"], status["reason"]), ("error", "device_flow_disabled"))

    def test_a_second_start_returns_the_login_already_waiting(self) -> None:
        first = self.conn.start_login()
        second = self.conn.start_login()
        self.assertEqual(first["user_code"], second["user_code"])
        self.assertEqual(len(self.fake.device_codes), 1)
        self.assertEqual(len(self.pollers), 1)

    def test_cancel_stops_the_polling_and_a_late_approval_is_not_saved(self) -> None:
        self.conn.start_login()
        self.assertTrue(self.conn.cancel_login())
        self.assertEqual(self.conn.status()["state"], "not_connected")
        self.pollers.pop()()
        self.assertEqual([r for r in self.fake.requests if r[1] == "/login/oauth/access_token"], [])

        # Cancelled while the approving answer was on its way: the token is dropped, not written.
        self.fake.decision = "approve"
        self.conn.start_login()
        login = self.conn._login
        self.conn.cancel_login()
        self.assertFalse(self.conn._poll_once(login))
        self.assertFalse(self.conn.path.exists())
        self.assertEqual(self.conn.status()["state"], "not_connected")

    def test_the_poller_keeps_going_when_github_cannot_be_reached(self) -> None:
        inner = self.fake.transport()
        failures = [httpx.ConnectError("no route to host"), httpx.ReadTimeout("timed out")]

        def flaky(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/login/oauth/access_token" and failures:
                raise failures.pop(0)
            return inner.handle_request(request)

        self.conn = self.connection(httpx.MockTransport(flaky))
        self.fake.decision = "approve"
        self.conn.start_login()
        login = self.conn._login
        self.assertTrue(self.conn._poll_once(login))
        self.assertTrue(self.conn.status()["retrying"])
        self.pollers.pop()()
        self.assertEqual(self.conn.status()["state"], "connected")

    def test_a_token_that_never_expires_is_saved_without_expiry_and_never_refreshed(self) -> None:
        self.fake.expiring = False
        saved = self.connect()
        self.assertEqual(saved["access_token"], self.fake.access_token)
        for key in ("access_token_expires_at", "refresh_token", "refresh_token_expires_at"):
            self.assertIsNone(saved[key], key)
        self.clock.now += 10 * 365 * 86400
        self.assertEqual(self.conn.access_token(), self.fake.access_token)
        self.assertEqual(self.conn.status()["state"], "connected")
        self.assertEqual(self.fake.refresh_count, 0)


class TokenFileTests(GitHubCase):
    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_the_token_file_is_private_and_a_failed_write_leaves_the_old_file_whole(self) -> None:
        self.connect()
        self.assertEqual(self.conn.path, self.data_dir / "secrets" / "github-app-login.json")
        self.assertEqual(stat.S_IMODE(self.conn.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.conn.path.parent.stat().st_mode), 0o700)

        before = self.conn.path.read_bytes()
        modes: list[int] = []
        real_replace = os.replace

        def failing_replace(src: str, dst: str) -> None:
            # The new content is complete in a private file beside the target before the swap.
            modes.append(stat.S_IMODE(os.stat(src).st_mode))
            self.assertEqual(json.loads(Path(src).read_text(encoding="utf-8"))["login"], "someone-else")
            self.assertEqual(Path(src).parent, self.conn.path.parent)
            raise OSError("disk full")

        with patch.object(github_auth.os, "replace", failing_replace), self.assertRaises(OSError):
            self.conn._save({"login": "someone-else"})
        self.assertEqual(modes, [0o600])
        self.assertEqual(self.conn.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.conn.path.parent.iterdir()], ["github-app-login.json"])
        self.assertIs(github_auth.os.replace, real_replace)

    def test_disconnect_deletes_the_file_and_stops_a_login_in_progress(self) -> None:
        self.connect()
        self.conn.start_login()
        self.assertTrue(self.conn.disconnect())
        self.assertFalse(self.conn.path.exists())
        self.assertEqual(self.conn.status()["state"], "not_connected")
        self.assertEqual(self.conn.access_token_result().reason, "not_connected")
        self.pollers.pop()()
        self.assertFalse(self.conn.path.exists())


class RefreshTests(GitHubCase):
    def test_a_token_is_refreshed_only_within_five_minutes_of_its_expiry(self) -> None:
        saved = self.connect()
        first = saved["access_token"]
        self.clock.now = saved["access_token_expires_at"] - 301
        self.assertEqual(self.conn.access_token(), first)
        self.assertEqual(self.fake.refresh_count, 0)

        self.clock.now = saved["access_token_expires_at"] - 299
        second = self.conn.access_token()
        self.assertEqual(self.fake.refresh_count, 1)
        self.assertNotEqual(second, first)
        self.assertEqual(second, self.fake.access_token)
        after = json.loads(self.conn.path.read_text(encoding="utf-8"))
        self.assertEqual((after["access_token"], after["refresh_token"]), (self.fake.access_token, self.fake.refresh_token))
        self.assertEqual(after["access_token_expires_at"], int(self.clock.now) + 28800)
        self.assertEqual((after["login"], after["connected_at"]), (saved["login"], saved["connected_at"]))

    def test_a_refreshed_pair_that_cannot_be_written_is_not_handed_out(self) -> None:
        saved = self.connect()
        self.clock.now = saved["access_token_expires_at"] - 10
        with patch.object(github_auth.os, "replace", side_effect=OSError("read-only file system")):
            result = self.conn.access_token_result()
        self.assertEqual(self.fake.refresh_count, 1)
        self.assertEqual((result.token, result.reason), (None, "store_unwritable"))

    def test_many_callers_at_once_cause_one_refresh(self) -> None:
        saved = self.connect()
        self.clock.now = saved["access_token_expires_at"] - 10
        callers = 8
        inner = self.fake.transport()
        inside = threading.Semaphore(0)
        entered: list[int] = []

        def slow_refresh(request: httpx.Request) -> httpx.Response:
            # Hold the first refresh open briefly so that, without the lock, the other callers would start theirs.
            entered.append(1)
            if len(entered) < callers:
                inside.acquire(timeout=0.3)
            return inner.handle_request(request)

        # Two connection objects on one file, as two unrelated callers of github_access_token() would have.
        set_connection(self.connection(httpx.MockTransport(slow_refresh)))
        self.addCleanup(forget_connection, self.data_dir)
        other = self.connection(httpx.MockTransport(slow_refresh))
        tokens: list[str | None] = []
        threads = [
            threading.Thread(target=lambda i=i: tokens.append(
                github_access_token(self.data_dir) if i % 2 else other.access_token()))
            for i in range(callers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(self.fake.refresh_count, 1)
        self.assertEqual(tokens, [self.fake.access_token] * callers)

    def test_an_expired_or_rejected_refresh_token_means_connect_again(self) -> None:
        saved = self.connect()
        self.clock.now = saved["refresh_token_expires_at"] + 1
        self.assertEqual(self.conn.status()["state"], "reconnect_needed")
        result = self.conn.access_token_result()
        self.assertEqual((result.token, result.reason), (None, "refresh_expired"))
        self.assertEqual(self.fake.refresh_count, 0)  # known from the file; GitHub was not asked

        self.conn.disconnect()
        saved = self.connect()
        self.fake.refresh_token = "ghr_" + "x" * 40  # revoked on GitHub, or already used by something else
        self.clock.now = saved["access_token_expires_at"] - 10
        result = self.conn.access_token_result()
        self.assertEqual((result.token, result.reason), (None, "refresh_rejected"))
        self.assertIn("Connect again", result.message)
        status = self.conn.status()
        self.assertEqual((status["state"], status["reason"], status["login"]), ("reconnect_needed", "refresh_rejected", "octo-dev"))
        dead = json.loads(self.conn.path.read_text(encoding="utf-8"))
        self.assertEqual((dead["access_token"], dead["refresh_token"]), (None, None))
        self.assertIsNone(self.conn.access_token())
        self.assertEqual(self.fake.refresh_count, 1)

    def test_github_out_of_reach_during_a_refresh_is_not_a_reason_to_connect_again(self) -> None:
        saved = self.connect()

        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("network is unreachable")

        offline = self.connection(httpx.MockTransport(down))
        self.clock.now = saved["access_token_expires_at"] - 10
        self.assertEqual(offline.access_token(), saved["access_token"])  # still good for ten seconds
        self.clock.now = saved["access_token_expires_at"] + 10
        result = offline.access_token_result()
        self.assertEqual((result.token, result.reason), (None, "network"))
        self.assertEqual(json.loads(self.conn.path.read_text(encoding="utf-8")), saved)
        self.assertEqual(self.conn.access_token(), self.fake.access_token)  # back online: refreshed
        self.assertEqual(self.conn.status()["state"], "connected")

        # A wrong client ID in this start's settings is refused by GitHub, but the saved login is not thrown away.
        self.fake.refresh_error = "incorrect_client_credentials"
        self.clock.now += 28800
        result = self.conn.access_token_result()
        self.assertEqual((result.token, result.reason), (None, "bad_client"))
        self.assertIsNotNone(json.loads(self.conn.path.read_text(encoding="utf-8"))["refresh_token"])

    def test_a_token_github_rejects_gets_one_refresh_and_then_means_connect_again(self) -> None:
        saved = self.connect()
        self.fake.access_token = "ghu_" + "y" * 36  # the saved one no longer works, long before its expiry
        self.assertEqual([r["full_name"] for r in self.conn.list_repositories()], ["octo-dev/api-server", "octo-dev/website"])
        self.assertEqual(self.fake.refresh_count, 1)
        self.assertNotEqual(self.conn.access_token(), saved["access_token"])

        self.fake.access_token = self.fake.refresh_token = None  # authorisation revoked on GitHub
        with self.assertRaises(GitHubError) as raised:
            self.conn.list_repositories()
        self.assertEqual(raised.exception.reason, "refresh_rejected")
        self.assertEqual(self.conn.status()["state"], "reconnect_needed")


class ListingTests(GitHubCase):
    def test_every_page_is_read_and_a_list_past_the_cap_says_it_is_cut(self) -> None:
        many = [repo(f"big-org/service-{i:03d}", private=i % 2 == 0, push=i != 7) for i in range(230)]
        self.fake.installations.append(
            {"id": 202, "account": {"login": "big-org", "type": "Organization"}, "repository_selection": "all", "repositories": many})
        self.connect()
        set_connection(self.conn)
        self.addCleanup(forget_connection, self.data_dir)
        self.fake.requests.clear()

        listing = self.conn.list_installations()
        own, org = listing["installations"]
        self.assertEqual((own["account"], own["repository_selection"], len(own["repositories"])), ("octo-dev", "selected", 2))
        self.assertEqual(own["repositories"][0], {
            "full_name": "octo-dev/api-server", "private": True, "default_branch": "main",
            "clone_url": "https://github.com/octo-dev/api-server.git", "can_push": True,
        })
        self.assertEqual((org["account"], org["total_count"], org["truncated"]), ("big-org", 230, False))
        self.assertEqual([r["full_name"] for r in org["repositories"]], [r["full_name"] for r in many])
        self.assertFalse(org["repositories"][7]["can_push"])
        self.assertEqual(len([r for r in self.fake.requests if r[1].endswith("/202/repositories")]), 3)

        flat = github_repositories(self.data_dir)
        self.assertEqual(len(flat), 232)
        self.assertEqual((flat[-1]["account"], flat[-1]["installation_id"]), ("big-org", 202))

        with patch.object(github_auth, "MAX_PAGES", 2):
            org = self.conn.list_installations()["installations"][1]
        self.assertEqual((len(org["repositories"]), org["total_count"], org["truncated"]), (200, 230, True))

    def test_listing_without_a_login_says_not_connected(self) -> None:
        with self.assertRaises(GitHubError) as raised:
            self.conn.list_repositories()
        self.assertEqual(raised.exception.reason, "not_connected")
        self.assertEqual(self.fake.requests, [])


class RedactionTests(GitHubCase):
    def test_tokens_and_the_device_code_are_removed_from_error_text(self) -> None:
        text = redact_github_tokens("bad ghu_short1 and ghr_AAAAbbbb1234 with dc-secret-code-123", "dc-secret-code-123")
        self.assertEqual(text, "bad [REDACTED_SECRET] and [REDACTED_SECRET] with [REDACTED_SECRET]")
        self.assertNotIn("ghu_", str(GitHubError("http_error", "GitHub said ghu_Zz9 is bad", detail="ghr_Qq8")))
        self.assertNotIn("ghr_", GitHubError("http_error", detail="ghr_Qq8").detail)

        saved = self.connect()

        def echoing(request: httpx.Request) -> httpx.Response:
            # A transport error that quotes what was sent, as a proxy or a TLS library might.
            raise httpx.ConnectError(f"failed sending {request.content.decode()} {request.headers.get('authorization')}")

        leaky = self.connection(httpx.MockTransport(echoing))
        with self.assertRaises(GitHubError) as raised:
            leaky.list_repositories()
        self.assertIn("ConnectError", raised.exception.detail)
        self.clock.now = saved["access_token_expires_at"] + 1
        with self.assertRaises(GitHubError) as refresh_raised:
            leaky._post_form("/login/oauth/access_token", {"refresh_token": saved["refresh_token"]})
        leaky._transport = httpx.MockTransport(lambda request: (_ for _ in ()).throw(httpx.ConnectError(request.content.decode())))
        with self.assertRaises(GitHubError) as device_raised:
            leaky._post_form("/login/oauth/access_token", {"device_code": "dc-not-token-shaped"})
        shown = " ".join(f"{e} {e.detail}" for e in (raised.exception, refresh_raised.exception, device_raised.exception))
        for secret in (saved["access_token"], saved["refresh_token"], "dc-not-token-shaped"):
            self.assertNotIn(secret, shown)


class GitHubRouteTests(GitHubCase):
    def test_the_routes_need_the_operator_token_off_this_machine(self) -> None:
        app = self.app("lan")
        requests = [
            ("GET", "/api/live/github/status"), ("POST", "/api/live/github/login"),
            ("POST", "/api/live/github/login/cancel"), ("GET", "/api/live/github/repositories"),
            ("POST", "/api/live/github/disconnect"), ("GET", "/api/live/integrations"),
            ("POST", "/api/live/integrations/github/enabled"),
        ]
        with TestClient(app, client=REMOTE_CLIENT) as client:
            for method, path in requests:
                self.assertEqual(client.request(method, path, json={"enabled": False}).status_code, 401, path)
        with TestClient(app) as client:  # outside local mode, loopback needs it too
            for method, path in requests:
                self.assertEqual(client.request(method, path, json={"enabled": False}).status_code, 401, path)
        self.assertEqual(self.fake.requests, [])
        self.assertFalse((self.data_dir / "integrations.json").exists())
        with TestClient(app, client=REMOTE_CLIENT) as client:
            ok = client.get("/api/live/github/status", headers={"Authorization": f"Bearer {app.state.operator_token}"})
        self.assertEqual((ok.status_code, ok.json()["state"]), (200, "not_connected"))

    def test_the_device_code_never_leaves_the_server(self) -> None:
        with TestClient(self.app()) as client:
            started = client.post("/api/live/github/login")
            status = client.get("/api/live/github/status")
        self.assertEqual(started.status_code, 200)
        self.assertEqual((started.json()["user_code"], status.json()["state"]), ("WDJB-MJHT", "pending"))
        self.assertEqual(sorted(started.json()), sorted(status.json()))
        self.assertNotIn("device_code", started.text + status.text)
        self.assertNotIn(self.fake.device_codes[0], started.text + status.text)

    def test_failures_reach_studio_with_a_reason_and_plain_words(self) -> None:
        with TestClient(self.app()) as client:
            unlisted = client.get("/api/live/github/repositories")
            self.fake.device_error = "incorrect_client_credentials"
            refused = client.post("/api/live/github/login")
        self.assertEqual((unlisted.status_code, unlisted.json()["detail"]["reason"]), (409, "not_connected"))
        self.assertEqual((refused.status_code, refused.json()["detail"]["reason"]), (502, "bad_client"))
        self.assertEqual(refused.json()["error"], "GitHub does not recognise this App's client ID.")

    def test_after_a_whole_flow_no_token_is_anywhere_but_the_token_file(self) -> None:
        captured = io.StringIO()
        handler = logging.StreamHandler(captured)
        handler.setLevel(logging.DEBUG)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        bodies: list[str] = []
        try:
            with redirect_stdout(captured), redirect_stderr(captured):
                app = self.app()
                with TestClient(app) as client:
                    def call(method: str, path: str) -> dict:
                        response = client.request(method, path)
                        bodies.append(response.text + json.dumps(dict(response.headers)))
                        return response.json()

                    call("POST", "/api/live/github/login")
                    self.pollers.pop()()  # nobody approves: this first code runs out
                    self.assertEqual(call("GET", "/api/live/github/status")["state"], "expired")
                    self.fake.decision = "approve"
                    call("POST", "/api/live/github/login")
                    self.pollers.pop()()
                    self.assertEqual(call("GET", "/api/live/github/status")["login"], "octo-dev")
                    self.assertEqual(len(call("GET", "/api/live/github/repositories")["installations"]), 1)
                    self.clock.now += 28800  # the next use refreshes: a second pair of tokens exists
                    call("GET", "/api/live/github/repositories")
                    self.fake.refresh_error = "bad_refresh_token"
                    self.clock.now += 28800
                    self.assertEqual(call("GET", "/api/live/github/repositories")["detail"]["reason"], "refresh_rejected")
                    call("GET", "/api/state")
                    call("GET", "/api/live/snapshot")
                    self.fake.refresh_error = None
                    self.fake.decision = "approve"
                    call("POST", "/api/live/github/login")
                    self.pollers.pop()()
                    self.assertEqual(call("GET", "/api/live/github/status")["state"], "connected")
                    token_file = self.conn.path.read_text(encoding="utf-8")
                    self.assertEqual(call("POST", "/api/live/github/disconnect")["state"], "not_connected")
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)

        secrets = self.fake.secrets()
        self.assertEqual((len(self.fake.issued), len(self.fake.device_codes), self.fake.refresh_count), (6, 3, 2))
        self.assertIn(self.fake.access_token, token_file)  # the scan below looks for the real strings
        files = [p for p in self.data_dir.rglob("*") if p.is_file()]
        self.assertIn(self.data_dir / "broker.db", files)
        self.assertIn(self.data_dir / "studio_state.json", files)
        haystacks = {str(p): p.read_bytes() for p in files}
        haystacks["server log and output"] = captured.getvalue().encode()
        haystacks["http responses"] = "\n".join(bodies).encode()
        self.assertIn(b"api.github.test", haystacks["server log and output"])  # the capture really saw the requests
        for where, content in haystacks.items():
            for secret in secrets:
                self.assertNotIn(secret.encode(), content, f"{secret[:8]}... found in {where}")
            self.assertNotIn(b"ghu_", content, where)
            self.assertNotIn(b"ghr_", content, where)


if __name__ == "__main__":
    unittest.main()
