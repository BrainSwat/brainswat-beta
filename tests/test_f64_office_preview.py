"""F64: Office documents as PDF. LibreOffice itself is replaced by a small program; the real one is checked by hand."""

from __future__ import annotations

import hashlib
import io
import os
import sys
import tarfile
import time
from pathlib import Path

import pytest

from ma_core import integrations, office_preview
from ma_core.office_preview import OfficeError

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the one-click install is for Linux")

# Writes a PDF naming the font it "used", plus what it was given; asks for a linked picture when told to.
FAKE = """#!{python}
import os, re, sys, urllib.request, zipfile
out, source = sys.argv[sys.argv.index("--outdir") + 1], sys.argv[-1]
data = open(source, "rb").read()
if data == b"broken": sys.exit(1)
if {loads_links}:
    link = re.search(rb'http://127[^"]+', zipfile.ZipFile(source).read("word/_rels/document.xml.rels")).group().decode()
    try: urllib.request.urlopen(link, timeout=0.2)
    except OSError: pass
profile = next(a for a in sys.argv if a.startswith("-env:UserInstallation=file://"))[len("-env:UserInstallation=file://"):]
safe = "BlockUntrustedRefererLinks" in open(profile + "/user/registrymodifications.xcu").read()
open(out + "/document.pdf", "wb").write(b"%%PDF-1.4 /FontName/ABCDEF+{font} safe=%d secret=%d" % (safe, "MA_WORKER_TOKEN" in os.environ))
"""


@pytest.fixture
def office(tmp_path, monkeypatch):
    monkeypatch.setenv("MA_WORKER_TOKEN", "t")
    monkeypatch.setattr(office_preview, "_system_soffice", lambda: None)
    monkeypatch.setattr(office_preview, "_missing_libraries", lambda program, libs: [])
    monkeypatch.setattr(office_preview, "_can_drop_network", lambda: False)
    monkeypatch.setattr(office_preview.platform, "libc_ver", lambda: ("glibc", "2.31"))
    fetched = []
    monkeypatch.setattr(office_preview, "_fetch_packages", lambda wanted, target: fetched.append(wanted))

    def serve(*, font="NSimSun", loads_links=False, digest=None):
        """Make the pinned download an archive that holds the small program."""
        program = FAKE.format(python=sys.executable, font=font, loads_links=loads_links).encode()

        def tar(files, mode):
            out = io.BytesIO()
            with tarfile.open(fileobj=out, mode=mode) as archive:
                for name, data, bits in files:
                    info = tarfile.TarInfo(name)
                    info.size, info.mode = len(data), bits
                    archive.addfile(info, io.BytesIO(data))
            return out.getvalue()

        inner = tar([("./opt/libreoffice9/program/soffice", program, 0o755), ("./usr/bin/elsewhere", b"x", 0o755)], "w:xz")
        deb = b"!<arch>\n" + b"".join(
            f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n".encode() + data + b"\n" * (len(data) % 2)
            for name, data in (("debian-binary", b"2.0\n"), ("data.tar.xz", inner)))
        archive = tar([("LO/DEBS/a.deb", deb, 0o644)], "w:gz")
        monkeypatch.setitem(office_preview._BUILDS, office_preview._machine(),
                            ("http://unused.invalid/lo", len(archive), digest or hashlib.sha256(archive).hexdigest()))
        real = office_preview._download

        def download(url, size, wanted, target, job):
            import httpx
            transport = httpx.MockTransport(lambda request: httpx.Response(200, content=archive))
            with httpx.Client(transport=transport) as client, monkeypatch.context() as patch:
                patch.setattr(httpx, "stream", client.stream)
                real(url, size, wanted, target, job)

        monkeypatch.setattr(office_preview, "_download", download)

    def install():
        office_preview.start_install(tmp_path)
        deadline = time.monotonic() + 30
        while office_preview.status(tmp_path)["state"] == "connecting":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        return office_preview.status(tmp_path)

    serve.install, serve.fetched, serve.root = install, fetched, tmp_path
    return serve


def test_install_converts_caches_and_removes(office):
    office()
    status = office.install()
    assert status["state"] == "connected", status
    assert status["install"]["chinese_font"] is True and office.fetched == []
    home = office.root / "tools" / "libreoffice"
    assert not (home / "usr").exists() and [path.name for path in home.parent.iterdir()] == ["libreoffice"]

    made = integrations.document_preview(office.root, b"one", "docx")
    assert made.read_bytes().endswith(b"safe=1 secret=0")  # links and macros off; the Broker's secrets not passed on
    stamp = made.stat().st_ino
    assert integrations.document_preview(office.root, b"one", "docx").stat().st_ino == stamp
    with pytest.raises(OfficeError) as failed:
        integrations.document_preview(office.root, b"broken", "docx")
    assert failed.value.reason == "not_converted"

    integrations.set_enabled(office.root, "libreoffice", False)
    assert integrations.document_preview(office.root, b"one", "docx") is None
    office_preview.remove(office.root)
    assert not home.exists() and office_preview.status(office.root)["state"] == "not_connected"


@pytest.mark.parametrize(("options", "reason"), [({"digest": "0" * 64}, "bad_checksum"), ({"loads_links": True}, "loads_links")])
def test_a_wrong_download_or_a_program_that_loads_links_is_not_put_into_use(office, options, reason):
    office(**options)
    status = office.install()
    assert (status["state"], status["reason"]) == ("error", reason)
    assert list((office.root / "tools").iterdir()) == []


def test_without_a_chinese_font_one_is_fetched_and_the_window_is_told_when_none_came(office):
    office(font="LiberationSerif")
    status = office.install()
    assert status["state"] == "connected" and status["install"]["chinese_font"] is False
    assert office.fetched == [((office_preview._FONT_PACKAGE,),)]


def test_a_conversion_that_hangs_is_killed_with_its_children(tmp_path, monkeypatch):
    monkeypatch.setattr(office_preview, "CONVERT_TIMEOUT", 0.5)
    program = tmp_path / "soffice"
    program.write_text(f"#!/bin/sh\nsleep 300 & echo $! > {tmp_path}/child\nwait\n")
    program.chmod(0o755)
    with pytest.raises(OfficeError) as failed:
        office_preview._run(tmp_path, program, b"x", "docx", no_network=False)
    assert failed.value.reason == "timeout"
    child = int(Path(tmp_path / "child").read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
            state = Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (ProcessLookupError, FileNotFoundError):
            return
        if state == "Z":
            return
        time.sleep(0.02)
    pytest.fail("the child is still running")
