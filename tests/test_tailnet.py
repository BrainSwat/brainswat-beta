"""Tailscale as BrainSwat reads it, who is calling, and the sign-in, against a fake `tailscale` program."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

from ma_core import tailnet
from ma_core.tailnet import Tailscale

# Answers from files in its folder, notes what it was asked, and lets a sign-in wait until the test ends it.
FAKE = '''
import json, os, sys, time
from pathlib import Path
home = Path(__file__).parent
args = sys.argv[1:]
(home / "calls").mkdir(exist_ok=True)  # a file for each call: on Windows, two that add to one file at once spoil it
(home / "calls" / f"{time.time_ns()}-{os.getpid()}").write_text(json.dumps(args))
if args[0] == "login":
    said = home / "login_says"
    if said.exists():
        sys.stderr.write(said.read_text())
        sys.exit(1)
    (home / "asked").touch()
    while not (home / "signed_in").exists():
        time.sleep(0.02)
    sys.exit(0)
answer = home / {"status": "status", "debug": "prefs", "whois": "whois"}[args[0]]
if not answer.exists():
    sys.stderr.write("failed to connect to local tailscaled; it does not appear to be running")
    sys.exit(1)
found = json.loads(answer.read_text())
if args[0] == "status" and (home / "signed_in").exists():
    found["BackendState"] = "Running"
elif args[0] == "status" and (home / "asked").exists():
    found["AuthURL"] = (home / "address").read_text()
print(json.dumps(found))
'''
ADDRESS = "https://login.tailscale.com/a/0123456789ab"
FRESH = {"ControlURL": "https://controlplane.tailscale.com", "RouteAll": True, "CorpDNS": True, "NetfilterMode": 2,
         "Config": {"UserProfile": {"LoginName": ""}}}


def device(name: str, user: int = 7, **more) -> dict:
    return {"ID": f"n{name}", "HostName": "same-for-all", "DNSName": f"{name}.net.example.", "OS": "windows", "UserID": user,
            "TailscaleIPs": ["fd00::1", "100.64.0.1"], "Online": True, **more}


def running(**more) -> dict:
    return {"BackendState": "Running", "TUN": True, "AuthURL": "", "Self": device("laptop"), "Peer": None,
            "User": {"7": {"ID": 7, "LoginName": "name@example.com"}}, **more}


class Fake:
    def __init__(self, home: Path) -> None:
        self.home = home
        (home / "tailscale.py").write_text(FAKE, encoding="utf-8")
        self.put("address", ADDRESS)
        self.put("prefs", FRESH)
        self.tailscale = Tailscale([sys.executable, str(home / "tailscale.py")])

    def put(self, name: str, value) -> None:
        (self.home / name).write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")

    def logins(self) -> list[list[str]]:
        calls = [json.loads(call.read_text(encoding="utf-8")) for call in sorted((self.home / "calls").iterdir())]
        return [call for call in calls if call[0] == "login"]

    def sign_in(self) -> threading.Thread:
        self.tailscale.start_login()
        return next(thread for thread in threading.enumerate() if thread.name == "tailscale-login")


@pytest.fixture
def fake(tmp_path):
    fake = Fake(tmp_path)
    yield fake
    fake.tailscale.cancel_login()


def test_status_knows_nothing_until_it_is_read(fake):
    fake.put("status", running())
    assert fake.tailscale.status().state == "starting" and not (fake.home / "calls").exists()
    found = fake.tailscale.refresh()
    assert fake.tailscale.status() is found
    assert (found.state, found.ip, found.computer, found.user_id, found.account) == ("online", "100.64.0.1", "laptop", 7, "name@example.com")


@pytest.mark.parametrize(("answer", "state"), [
    ({"TUN": False}, "userspace"),
    ({"TUN": None}, "userspace"),  # an old version that does not say: refused as well
    ({"Self": device("laptop", Online=False)}, "offline"),
    ({"BackendState": "NeedsMachineAuth"}, "needs_approval"),
    ({"BackendState": "Stopped"}, "stopped"),
    ({"BackendState": "Starting", "Self": None, "User": None}, "starting"),
    ({"BackendState": "SomethingNew"}, "error"),
])
def test_states(fake, answer, state):
    fake.put("status", running(**answer))
    assert fake.tailscale.refresh().state == state


def test_a_service_that_does_not_answer_and_a_missing_program(fake, monkeypatch):
    found = fake.tailscale.refresh()
    assert (found.state, found.detail) == ("error", "service")
    monkeypatch.setattr(tailnet, "find_program", lambda: None)
    assert Tailscale().refresh().state == "not_installed"


def test_only_own_untagged_devices_are_the_same_user(fake):
    peers = [device("own"), device("other", user=8), device("tagged", Tags=["tag:server"]), device("shared", AltSharerUserID=9),
             device("phone", OS="iOS"), device("sharee", ShareeNode=True), {"OS": "linux"}]
    fake.put("status", running(Peer={str(index): peer for index, peer in enumerate(peers)}))
    found = fake.tailscale.refresh()
    assert {peer.name: peer.same_user for peer in found.peers} == {"own": True, "other": False, "tagged": False, "shared": False}
    # All tagged devices have one made-up user in common, which must not make them this computer's.
    fake.put("status", running(Self=device("laptop", Tags=["tag:ci"]), Peer={"a": device("tagged", Tags=["tag:server"]), "b": device("own")}))
    found = fake.tailscale.refresh()
    assert found.user_id == 0 and not any(peer.same_user for peer in found.peers)


def test_whois_refuses_whatever_is_not_certain(fake):
    node = {"StableID": "nown", "Name": "own.net.example.", "User": 7}
    fake.put("whois", {"Node": node, "UserProfile": {"ID": 7, "LoginName": "name@example.com"}})
    caller = fake.tailscale.whois("100.64.0.2", 5000)
    assert (caller.stable_id, caller.name, caller.user_id, caller.account, caller.tagged) == ("nown", "own", 7, "name@example.com", False)
    assert fake.tailscale.whois("--help", 1) is None
    for wrong in ({"Node": node, "UserProfile": {"ID": 8}}, {"Node": {**node, "Sharer": 9}, "UserProfile": {"ID": 7}}, {"Node": node}, [], {}):
        fake.put("whois", wrong)
        assert fake.tailscale.whois("100.64.0.2", 5000) is None
    (fake.home / "whois").unlink()
    assert fake.tailscale.whois("100.64.0.2", 5000) is None


def test_sign_in_shows_the_address_and_ends_with_a_new_reading(fake):
    fake.put("status", running(BackendState="NeedsLogin"))
    fake.tailscale.start_login()  # not read yet: nothing says that a sign-in is needed
    fake.tailscale.refresh()
    thread = fake.sign_in()
    while fake.tailscale.refresh().login_url is None:
        assert thread.is_alive()
    assert fake.tailscale.status().login_url == ADDRESS and ADDRESS not in repr(fake.tailscale.status())
    fake.tailscale.start_login()  # one at a time
    fake.put("signed_in", "")
    thread.join(30)
    assert fake.tailscale.status().state == "online"
    assert fake.logins() == [["login", "--accept-dns=false", "--accept-routes=false", "--timeout=600s"]]


def test_a_cancelled_sign_in_stops_its_process_and_the_next_one_keeps_the_settings(fake):
    """The first one has already moved Tailscale to an empty profile, so its settings can no longer be read."""
    fake.put("status", running(BackendState="NeedsLogin"))
    fake.put("prefs", {**FRESH, "RouteAll": False, "OperatorUser": "name", "Config": {"UserProfile": {"LoginName": "name@example.com"}}})
    fake.tailscale.refresh()
    thread = fake.sign_in()
    while fake.tailscale.refresh().login_url is None:
        assert thread.is_alive()
    process = fake.tailscale._login.process
    fake.tailscale.cancel_login()
    assert fake.tailscale.status().login_url is None
    thread.join(30)
    assert process.poll() is not None and fake.tailscale.refresh().login_url is None
    fake.put("prefs", FRESH)
    fake.put("login_says", "backend error")
    fake.sign_in().join(30)
    assert fake.tailscale.status().detail == "login_failed"
    first, second = fake.logins()
    assert first == second == ["login", "--accept-dns=true", "--accept-routes=false", "--operator=name", "--timeout=600s"]


def test_settings_a_new_sign_in_would_drop_are_left_to_tailscale(fake):
    fake.put("status", running(BackendState="NeedsLogin"))
    fake.put("prefs", {**FRESH, "AdvertiseRoutes": ["10.0.0.0/8"]})
    fake.tailscale.refresh()
    fake.sign_in().join(30)
    found = fake.tailscale.status()
    assert fake.logins() == [] and found.state == "needs_login"
    assert (found.detail, found.command) == (("own_settings", "sudo tailscale up") if sys.platform.startswith("linux") else ("open_tailscale", None))


@pytest.mark.parametrize(("prefs", "command"), [
    ({}, "sudo tailscale up --accept-dns=false --accept-routes=false --operator=$USER"),
    ({"RouteAll": False, "Hostname": "a b", "OperatorUser": "name", "Config": {"UserProfile": {"LoginName": "name@example.com"}}},
     "sudo tailscale up --accept-dns=true --accept-routes=false '--hostname=a b' --operator=name"),
])
def test_without_the_right_to_sign_in_the_command_keeps_the_settings_and_the_address_stays_unsaid(fake, monkeypatch, caplog, prefs, command):
    monkeypatch.setattr(sys, "platform", "linux")
    fake.put("status", running(BackendState="NeedsLogin"))
    fake.put("prefs", {**FRESH, **prefs})
    fake.put("login_says", f"To authenticate, visit {ADDRESS}\nAccess denied: profiles access denied")
    fake.tailscale.refresh()
    fake.sign_in().join(30)
    found = fake.tailscale.status()
    assert (found.detail, found.command) == ("permission", command)
    assert ADDRESS not in repr(found) + caplog.text


@pytest.mark.parametrize(("address", "control", "good"), [
    (ADDRESS, "", True),
    ("http://login.tailscale.com/a/1", "", False),
    ("https://login.tailscale.com.example.com/a/1", "", False),
    ("https://login.tailscale.com@example.com/a/1", "", False),
    ("https://example.com\\@login.tailscale.com/a/1", "", False),
    ("https://headscale.example.com/register/1", "https://headscale.example.com", True),
    ("https://headscale.example.com/register/1", "", False),
    ("javascript:alert(1)", "https://headscale.example.com", False),
])
def test_only_the_own_sign_in_page_is_handed_on(address, control, good):
    assert tailnet._login_address(address, control) is good


def test_a_reading_that_began_before_the_question_does_not_answer_it(fake, monkeypatch):
    """Four threads that ask while one reading runs get one more between them."""
    began, go, asked, reads = threading.Event(), threading.Event(), threading.Semaphore(0), []

    class Lock:
        """Tells when somebody is about to wait."""

        inner = threading.Lock()

        def __enter__(self):
            asked.release()
            self.inner.acquire()

        def __exit__(self, *_):
            self.inner.release()

    def read():
        reads.append(1)
        began.set()
        assert go.wait(30)
        return tailnet.TailscaleStatus("offline"), ""

    monkeypatch.setattr(fake.tailscale, "_read", read)
    monkeypatch.setattr(fake.tailscale, "_reading", Lock())
    threads = [threading.Thread(target=fake.tailscale.refresh) for _ in range(5)]
    threads[0].start()
    assert began.wait(30)
    for thread in threads[1:]:
        thread.start()
    for _ in threads:
        assert asked.acquire(timeout=30)
    go.set()
    for thread in threads:
        thread.join(30)
    assert len(reads) == 2
