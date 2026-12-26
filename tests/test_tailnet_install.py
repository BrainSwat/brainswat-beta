"""Installing Tailscale on Windows and the firewall rule, with the download, Windows' answers and the prompt faked."""

from __future__ import annotations

import datetime
import hashlib
import json
import threading

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from ma_core import tailnet, tailnet_install

MSI = b"the installer" * 1000
NAME = "tailscale-setup-1.2.3-amd64.msi"
PROGRAM = r"C:\Program Files (x86)\BrainSwat & co\python.exe"
OURS = (f"v2.30|Action=Allow|Active=TRUE|Dir=In|Protocol=6|LPort2_10=47610-47613|LPort2_10=47620-47623|RA4=100.64.0.0/255.192.0.0"
        f"|App={PROGRAM}|Name={tailnet_install.RULE}|")
OLDER = OURS.replace("LPort2_10=47620-47623|", "")  # as written before phones had an entrance
BLOCK = f"v2.30|Action=Block|Active=TRUE|Dir=In|Protocol=6|Profile=Public|App={PROGRAM.upper()}|Name=Python|Desc=Python|"


def certificate(organization: str, name: str = "Tailscale Inc.") -> bytes:
    key, now = ec.generate_private_key(ec.SECP256R1()), datetime.datetime(2026, 1, 1)
    who = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name), x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization)])
    return (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(key.public_key()).serial_number(1)
            .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256())
            .public_bytes(serialization.Encoding.DER))


class Windows:
    """What the internet and Windows answer, and what BrainSwat had run as administrator."""

    def __init__(self, folder, monkeypatch) -> None:
        self.folder, self.elevated, self.code, self.rules = folder, [], 0, []
        self.files = {"/stable/": json.dumps({"MSIs": {"amd64": NAME}}).encode(), f"/stable/{NAME}": MSI,
                      f"/stable/{NAME}.sha256": hashlib.sha256(MSI).hexdigest().encode()}
        self.signature = ("Valid", certificate("Tailscale Inc."))
        self.installed = None
        client = httpx.Client(transport=httpx.MockTransport(self.answer))
        monkeypatch.setattr(httpx, "stream", client.stream)
        monkeypatch.setattr(tailnet, "find_program", lambda: self.installed)
        for name, value in {
            "_windows": lambda: True, "_machine": lambda: "amd64", "_system_folder": lambda: r"C:\Windows\system32",
            "_program_path": lambda: PROGRAM, "_signature": lambda file: self.signature, "_run_elevated": self.run,
            "_rules": lambda: [tailnet_install._parse(rule) for rule in self.rules], "_firewall": dict.fromkeys(tailnet_install._firewall, "missing"), "_jobs": {},
        }.items():
            monkeypatch.setattr(tailnet_install, name, value)

    def answer(self, request: httpx.Request) -> httpx.Response:
        found = self.files.get(request.url.path)
        return found if isinstance(found, httpx.Response) else httpx.Response(200 if found else 404, content=found or b"")

    def run(self, program: str, arguments: str) -> int:
        file = next(iter(self.folder.glob("tools/tailscale-setup/*")), None)
        self.elevated.append((program, arguments, file and file.read_bytes()))
        return self.code

    def finish(self, begin=tailnet_install.start) -> dict:
        begin(self.folder)
        for thread in threading.enumerate():
            if thread.name == "tailscale-install":
                thread.join(30)
        return tailnet_install.status(self.folder)


@pytest.fixture
def windows(tmp_path, monkeypatch):
    return Windows(tmp_path.resolve(), monkeypatch)


def test_one_prompt_sets_the_rule_and_installs_the_checked_file(windows):
    found = windows.finish()
    assert (found["running"], found["reason"], found["download_bytes"]) == (False, None, len(MSI))
    [(program, arguments, content)] = windows.elevated
    assert program == r"C:\Windows\system32\cmd.exe" and content == MSI
    assert arguments.startswith('/d /e:on /v:off /s /c "') and arguments.endswith('& exit"')
    deleted, added, installed, _ = arguments.replace("BrainSwat & co", "BrainSwat").split(" & ")
    assert 'delete rule name="BrainSwat (Tailscale)"' in deleted
    assert "action=allow protocol=TCP localport=47610-47613,47620-47623 remoteip=100.64.0.0/10" in added
    # Last, because the exit code of the step is the one of its last command.
    assert installed.startswith(r'start "" /wait "C:\Windows\system32\msiexec.exe" /i "') and NAME in installed
    assert not list(windows.folder.glob("tools/*"))


@pytest.mark.parametrize(("change", "reason"), [
    (lambda w: w.files.update({f"/stable/{NAME}": MSI + b"."}), "bad_checksum"),
    (lambda w: w.files.update({"/stable/": json.dumps({"MSIs": {"amd64": f"../{NAME}"}}).encode()}), "download_failed"),
    (lambda w: w.files.update({"/stable/": b'{"MSIs": {}}'}), "unsupported"),
    (lambda w: w.files.update({f"/stable/{NAME}": httpx.Response(302, headers={"location": "http://example.com/"})}), "download_failed"),
    (lambda w: setattr(w, "signature", ("HashMismatch", w.signature[1])), "bad_signature"),
    (lambda w: setattr(w, "signature", ("Valid", certificate("Somebody", name="x, O=Tailscale Inc."))), "bad_signature"),
    (lambda w: setattr(w, "signature", ("Valid", b"")), "bad_signature"),
])
def test_nothing_unchecked_reaches_the_administrator(windows, change, reason):
    change(windows)
    assert windows.finish()["reason"] == reason
    assert windows.elevated == [] and not list(windows.folder.glob("tools/*"))


@pytest.mark.parametrize(("code", "reason"), [(3010, None), (1602, "declined"), (1603, "failed")])
def test_how_the_installer_ended(windows, code, reason):
    windows.code = code
    assert windows.finish()["reason"] == reason


def test_a_cancelled_download_leaves_nothing_and_is_no_error(windows):
    def chunks():
        yield MSI
        tailnet_install.cancel(windows.folder)
        yield MSI

    windows.files[f"/stable/{NAME}"] = httpx.Response(200, content=chunks())
    found = windows.finish()
    assert (found["running"], found["reason"], windows.elevated) == (False, None, [])
    assert not list(windows.folder.glob("tools/*"))


def test_with_tailscale_there_only_the_rule_is_set_and_the_answer_is_read_from_windows(windows):
    windows.installed = r"C:\Program Files\Tailscale\tailscale.exe"
    windows.files.clear()
    assert tailnet_install.firewall(windows.folder) == "missing"
    assert windows.finish()["reason"] == "failed"  # exit code 0, and still no rule
    windows.rules = [OURS]
    assert windows.finish(tailnet_install.allow)["reason"] is None
    assert tailnet_install.firewall(windows.folder) == "ok"
    assert len(windows.elevated) == 2 and not any("msiexec" in arguments for _, arguments, _ in windows.elevated)


@pytest.mark.parametrize(("rules", "found"), [
    ([OURS], "ok"),
    ([OURS.replace("LPort2_10=47610-47613|", "LPort=47610|")], "missing"),
    ([OURS.replace("BrainSwat & co", "an older folder")], "missing"),
    ([OURS.replace("Active=TRUE", "Active=FALSE")], "missing"),
    ([OURS, BLOCK], "missing"),  # what blocks wins
    ([OURS, BLOCK.replace("Protocol=6", "Protocol=17"), BLOCK.replace("PYTHON.EXE", "OTHER.EXE")], "ok"),
])
def test_the_rule_counts_only_as_written_and_unblocked(rules, found):
    assert tailnet_install._judge([tailnet_install._parse(rule) for rule in rules], PROGRAM) == found


def test_an_older_rule_still_does_for_pairing_and_not_for_phones(windows):
    windows.rules = [OLDER]
    assert tailnet_install.check_firewall(windows.folder) == "ok"
    assert tailnet_install.firewall(windows.folder, (47620, 47621, 47622, 47623)) == "missing"


def test_only_block_rules_of_this_program_are_removed_and_their_names_cannot_add_a_command(windows):
    windows.rules = [BLOCK, BLOCK.replace("Action=Block", "Action=Allow").replace("Public", "Private"),
                     BLOCK.replace("Name=Python", 'Name=x" & calc & "').replace("Protocol=6|Profile=Public|", "")]
    first, second, *_ = tailnet_install._rule_commands(PROGRAM, tailnet_install._rules())
    app = f'dir=in program="{PROGRAM}"'
    assert first.endswith(f'delete rule name="Python" {app} protocol=tcp profile=public')
    assert second.endswith(f"delete rule name=all {app} protocol=any")
    for path in (r"C:\%TEMP%\python.exe", 'C:\\a" & calc & "\\python.exe'):
        with pytest.raises(tailnet_install.InstallError):
            tailnet_install._rule_commands(path, [])


def test_elsewhere_nothing_is_installed(windows, monkeypatch):
    monkeypatch.setattr(tailnet_install, "_windows", lambda: False)
    assert windows.finish()["reason"] == "unsupported" and windows.elevated == []
    assert tailnet_install.status(windows.folder)["supported"] is False
    assert tailnet_install.firewall(windows.folder) == tailnet_install.check_firewall(windows.folder) == "not_needed"
