"""F67: the built-in integrations list, its on/off switch, and the lookup core code uses to ask for a capability."""

from __future__ import annotations

import json
import unittest

from fastapi.testclient import TestClient

from ma_core import integrations
from ma_core.integrations import (
    CAPABILITIES, INTEGRATIONS, STATES, git_credentials, git_login, provider_for, pull_request_api, repositories,
)
from ma_git.github_auth import GitHubSettings, forget_connection, set_connection

from tests import test_github_auth


class IntegrationTests(test_github_auth.GitHubCase):
    def test_the_list_shows_each_integrations_real_state_as_it_changes(self) -> None:
        with TestClient(self.app()) as client:
            def github() -> dict:
                item, *_ = client.get("/api/live/integrations").json()["integrations"]
                return item

            first = github()
            self.assertEqual((first["id"], first["enabled"], first["status"]["state"]), ("github", True, "not_connected"))
            self.assertEqual(first["capabilities"], ["git_credentials", "pull_requests", "repositories"])
            self.assertEqual((first["name_key"], first["description_key"]), ("integration.github.name", "integration.github.description"))
            self.assertIsNone(provider_for(self.data_dir, "repositories"))

            client.post("/api/live/github/login")
            self.assertEqual(github()["status"], {"state": "connecting", "account": None, "since": None, "reason": None, "message": None})
            self.fake.decision = "access_denied"
            self.pollers.pop()()
            refused = github()["status"]  # nothing is connected, and the list says what happened
            self.assertEqual((refused["state"], refused["reason"]), ("not_connected", "denied"))

            saved = self.connect()
            self.assertEqual(github()["status"], {
                "state": "connected", "account": "octo-dev", "since": "2027-01-15T08:00:10Z", "reason": None, "message": None,
            })
            self.assertEqual(github()["git_hosts"], ["github.test"])
            self.assertIs(provider_for(self.data_dir, "repositories"), integrations.GITHUB)

            self.clock.now = saved["refresh_token_expires_at"] + 1
            expired = github()["status"]
            self.assertEqual((expired["state"], expired["account"], expired["reason"]), ("needs_reconnect", "octo-dev", "refresh_expired"))
            self.assertIn(expired["state"], STATES)
            self.assertIsNone(provider_for(self.data_dir, "repositories"))

    def test_switching_off_keeps_the_login_but_provides_nothing_until_switched_on_again(self) -> None:
        saved = self.connect()
        with TestClient(self.app()) as client:
            self.assertEqual(git_credentials(self.data_dir, "GitHub.test"), ("x-access-token", saved["access_token"]))
            self.assertIsNone(git_credentials(self.data_dir, "gitlab.example"))  # another host gets no GitHub token
            self.assertEqual([r["full_name"] for r in repositories(self.data_dir)], ["octo-dev/api-server", "octo-dev/website"])
            self.assertEqual(repositories(self.data_dir)[0]["integration"], "github")

            off = client.post("/api/live/integrations/github/enabled", json={"enabled": False}).json()["integrations"][0]
            self.assertEqual((off["enabled"], off["status"]["state"], off["status"]["account"]), (False, "connected", "octo-dev"))
            self.fake.requests.clear()
            for capability in CAPABILITIES:
                self.assertIsNone(provider_for(self.data_dir, capability), capability)
            self.assertIsNone(git_credentials(self.data_dir, "github.test"))
            self.assertEqual(repositories(self.data_dir), [])
            listing = client.get("/api/live/github/repositories")
            self.assertEqual((listing.status_code, listing.json()["detail"]["reason"]), (409, "disabled"))
            self.assertEqual(client.post("/api/live/github/login").json()["detail"]["reason"], "disabled")
            self.assertEqual(self.fake.requests, [])  # off means GitHub is not even asked
            status = client.get("/api/live/github/status").json()
            self.assertEqual((status["enabled"], status["state"], status["login"]), (False, "connected", "octo-dev"))
            # The login is untouched, and the switch is an ordinary settings file outside secrets/.
            self.assertEqual(json.loads(self.conn.path.read_text(encoding="utf-8")), saved)
            settings = self.data_dir / "integrations.json"
            self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), {"github": {"enabled": False}})
            self.assertNotIn(saved["access_token"], settings.read_text(encoding="utf-8"))

            on = client.post("/api/live/integrations/github/enabled", json={"enabled": True}).json()["integrations"][0]
            self.assertTrue(on["enabled"])
            self.assertIs(provider_for(self.data_dir, "git_credentials", "github.test"), integrations.GITHUB)
            self.assertEqual(git_credentials(self.data_dir, "github.test"), ("x-access-token", saved["access_token"]))
            self.assertEqual(client.get("/api/live/github/repositories").status_code, 200)

            # Switching off while a code is waiting stops the polling: nothing is saved behind the switch.
            self.conn.disconnect()
            client.post("/api/live/github/login")
            client.post("/api/live/integrations/github/enabled", json={"enabled": False})
            self.fake.decision = "approve"
            self.pollers.pop()()
            self.assertFalse(self.conn.path.exists())
            self.assertEqual(client.get("/api/live/github/status").json()["state"], "not_connected")

            self.assertEqual(client.post("/api/live/integrations/gitlab/enabled", json={"enabled": False}).status_code, 404)
            self.assertEqual(client.post("/api/live/integrations/github/enabled", json={"enabled": "no"}).status_code, 400)

    def test_a_login_speaks_for_its_own_host_and_port_and_says_where_it_stands_without_its_token(self) -> None:
        # The host as a git address names it: with the port, so the token never goes to another port of that host.
        self.conn.settings = GitHubSettings(client_id="Iv1.testclient", web_url="http://127.0.0.1:8080", api_url="https://api.github.test")
        set_connection(self.conn)
        self.addCleanup(forget_connection, self.data_dir)
        self.assertIsNone(git_login(self.data_dir, "gitlab.example"))
        self.assertEqual(git_login(self.data_dir, "127.0.0.1:8080")["state"], "not_connected")
        saved = self.connect()
        self.assertEqual(git_credentials(self.data_dir, "127.0.0.1:8080"), ("x-access-token", saved["access_token"]))
        for other in ("127.0.0.1", "127.0.0.1:9090", "github.com"):
            self.assertIsNone(git_credentials(self.data_dir, other), other)
            self.assertIsNone(pull_request_api(self.data_dir, other), other)
        self.assertEqual(pull_request_api(self.data_dir, "127.0.0.1:8080"), "https://api.github.test")
        self.fake.requests.clear()
        login = git_login(self.data_dir, "127.0.0.1:8080")
        self.assertEqual(login, {
            "integration": "github", "name": "GitHub", "state": "connected", "account": "octo-dev",
            "since": "2027-01-15T08:00:05Z", "reason": None, "message": None,
            "access_url": "http://127.0.0.1:8080/apps/brainswat/installations/new",
        })
        self.assertEqual(self.fake.requests, [])  # read from this machine: GitHub is not asked
        integrations.set_enabled(self.data_dir, "github", False)
        self.assertIsNone(git_login(self.data_dir, "127.0.0.1:8080"))
        self.assertIsNone(pull_request_api(self.data_dir, "127.0.0.1:8080"))

    def test_every_integration_declares_only_known_capabilities_and_can_fill_them(self) -> None:
        self.assertEqual(CAPABILITIES, ("git_credentials", "repositories", "pull_requests", "document_preview"))
        self.assertEqual(len({item.id for item in INTEGRATIONS}), len(INTEGRATIONS))
        for item in INTEGRATIONS:
            self.assertLessEqual(item.capabilities, set(CAPABILITIES), item.id)
            # A capability must have its function.
            self.assertEqual("git_credentials" in item.capabilities, item.git_credentials is not None, item.id)
            self.assertEqual("repositories" in item.capabilities, item.repositories is not None, item.id)
            self.assertEqual("pull_requests" in item.capabilities, item.pull_requests is not None, item.id)
            self.assertEqual("document_preview" in item.capabilities, item.document_preview is not None, item.id)
            self.assertIn(item.status(self.data_dir)["state"], STATES)
        with self.assertRaises(ValueError):
            provider_for(self.data_dir, "notifications")


if __name__ == "__main__":
    unittest.main()
