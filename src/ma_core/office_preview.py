"""Show Word, Excel and PowerPoint files as PDF with LibreOffice on the Broker's own machine (F64).

The operator installs it with one click on the Integrations page. Everything goes into ``<data-dir>/tools/libreoffice``:
no administrator rights, nothing outside that folder, and removing the integration deletes it. The archive is the
official one, pinned by version and SHA-256. Libraries LibreOffice needs and the system lacks come from the system's
own apt sources (signed, as any apt download) and are unpacked beside it, not installed.

"Connected" means a real conversion passed: after installing, a small Chinese document that also names a picture on a
local test address is converted, and the address must not be asked for it. The documents are written by agents, so a
conversion runs with macros and linked content off, without a network where the system allows that, in a new profile,
one at a time, and is killed with its children when it takes too long. The files never leave the machine.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VERSION = "25.8.7.3"  # the newest official build that runs on glibc 2.28; 26.2 and later need 2.34
MIN_GLIBC = (2, 28)
_ARCHIVE = "https://downloadarchive.documentfoundation.org/libreoffice/old/{v}/deb/{folder}/LibreOffice_{v}_Linux_{arch}_deb.tar.gz"
_BUILDS = {  # machine -> (address, size, SHA-256)
    "x86_64": (_ARCHIVE.format(v=VERSION, folder="x86_64", arch="x86-64"), 212886122,
               "7f4d7b2e36921eec5122c655249a24cc88935ee357e8261fd3bccd15aa1f7b9f"),
    "aarch64": (_ARCHIVE.format(v=VERSION, folder="aarch64", arch="aarch64"), 201339344,
                "67e9b7dcdeae72c7aa1357345307e67376fc2b729a7f9ebfafb372b010e22ffa"),
}
DISK_NEEDED = 2 * 1024**3  # while installing; about 750 MB stay
# What the program needs from the system, as apt packages (the first name that exists is taken).
_LIBRARY_PACKAGES = (("libcairo2",), ("libcups2t64", "libcups2"), ("libnss3",), ("libnspr4",), ("libavahi-client3",))
_FONT_PACKAGE = "fonts-wqy-microhei"
_CHECKED_FILES = ("soffice.bin", "libmergedlo.so", "libswlo.so", "libsclo.so", "libsdlo.so", "libpdfiumlo.so")
# Fonts that come with LibreOffice; none has Chinese characters.
_OWN_FONTS = re.compile(r"liberation|dejavu|opens|carlito|caladea|gentium|linux|noto(sans|serif)-|karla|reem|rubik|amiri|alef", re.I)

CONVERT_TIMEOUT = 120
CACHE_LIMIT = 500 * 1024**2
_MAX_OUTPUT_BLOCKS = 1024**3 // 512  # `ulimit -f`: no file over 1 GB


class OfficeError(Exception):
    """``reason`` is a code Studio has its own words for; the text is for the log and as a fallback."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class _Cancelled(Exception):
    pass


@dataclass
class _Job:
    """One install under way, or how the last one ended. Lives in memory: a restarted server has none."""

    running: bool = False
    step: str = ""  # download, unpack, libraries, check
    percent: int | None = None
    reason: str | None = None
    message: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)


_jobs: dict[str, _Job] = {}
_jobs_lock = threading.Lock()
_convert_lock = threading.Lock()  # LibreOffice runs once at a time


def _home(config: Any) -> Path:
    return Path(getattr(config, "data_dir", config)).resolve() / "tools" / "libreoffice"


def _installed(home: Path) -> dict[str, Any] | None:
    """What the last successful check wrote, while the program is still there."""
    try:
        data = json.loads((home / "installed.json").read_text(encoding="utf-8"))
        return data if Path(data["soffice"]).is_file() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def status(config: Any) -> dict[str, Any]:
    """For `integrations`: the common fields, and ``install`` for this integration's own window."""
    home = _home(config)
    with _jobs_lock:
        job = _jobs.get(str(home)) or _Job()
        running, step, percent, reason, message = job.running, job.step, job.percent, job.reason, job.message
    done = _installed(home)
    if running:
        state, reason, message = "connecting", None, None
    elif done:
        state = "connected"
    else:
        state = "error" if reason else "not_connected"
    build = _BUILDS.get(_machine()) if sys.platform.startswith("linux") else None
    return {
        "state": state, "account": None, "since": (done or {}).get("since"), "reason": reason, "message": message,
        "install": {
            "step": step if running else None, "percent": percent if running else None,
            "version": (done or {}).get("version"), "own_copy": bool(done and done.get("own_copy")),
            "chinese_font": (done or {}).get("chinese_font"), "no_network": (done or {}).get("no_network"),
            "download_bytes": build[1] if build else None, "folder": str(home),
        },
    }


# --------------------------------------------------------------- install

def _machine() -> str:
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(platform.machine().lower(), platform.machine().lower())


def _system_soffice() -> Path | None:
    """A LibreOffice the operator already has."""
    if sys.platform == "darwin":
        found = [Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")]
    elif os.name == "nt":
        found = [Path(os.environ.get(name, "")) / "LibreOffice" / "program" / "soffice.com"
                 for name in ("ProgramFiles", "ProgramFiles(x86)") if os.environ.get(name)]
    else:
        found = [Path(path) for path in (shutil.which("soffice"), shutil.which("libreoffice")) if path]
    return next((path for path in found if path.is_file()), None)


def start_install(config: Any) -> None:
    """Install in a thread of its own; `status` tells how far it is. Does nothing while one runs."""
    home = _home(config)
    with _jobs_lock:
        job = _jobs.get(str(home))
        if job and job.running:
            return
        job = _jobs[str(home)] = _Job(running=True, step="check")

    def run() -> None:
        reason = message = None
        try:
            _install(home, job)
        except _Cancelled:
            pass
        except OfficeError as exc:
            reason, message = exc.reason, str(exc)
        except Exception as exc:  # disk full, a lost connection: the operator sees it and can try again
            reason, message = "failed", f"{type(exc).__name__}: {exc}"
        with _jobs_lock:
            job.running, job.reason, job.message = False, reason, message

    threading.Thread(target=run, name="office-install", daemon=True).start()


def cancel_install(config: Any) -> None:
    with _jobs_lock:
        job = _jobs.get(str(_home(config)))
    if job:
        job.cancel.set()


def remove(config: Any) -> None:
    """Delete the copy installed here and every converted file. A LibreOffice of the system is only forgotten."""
    home = _home(config)
    with _jobs_lock:
        job = _jobs.get(str(home))
        if job and job.running:
            raise OfficeError("busy", "An installation is running")
        _jobs.pop(str(home), None)
    with _convert_lock:
        if home.exists():
            shutil.rmtree(home)


def _install(home: Path, job: _Job) -> None:
    home.parent.mkdir(parents=True, exist_ok=True)
    for left in home.parent.glob(".libreoffice-*"):  # of an install the server did not live to finish
        shutil.rmtree(left, ignore_errors=True)
    stage = home.parent / f".libreoffice-{uuid.uuid4().hex[:8]}"
    stage.mkdir()
    try:
        record = _use_system_copy(stage) or _own_copy(stage, job)
        if job.cancel.is_set():
            raise _Cancelled
        record["since"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        record["soffice"] = record["soffice"].replace(str(stage), str(home))
        with _convert_lock:
            if home.exists():
                shutil.rmtree(home)
            os.replace(stage, home)
            _write_fonts_conf(home)  # it names its own folder
            (home / "installed.json").write_text(json.dumps(record, indent=1), encoding="utf-8")
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _use_system_copy(stage: Path) -> dict[str, Any] | None:
    soffice = _system_soffice()
    if soffice is None:
        return None
    try:
        _write_fonts_conf(stage)
        return {"soffice": str(soffice), "own_copy": False, "version": None, **_check(stage, soffice)}
    except OfficeError:
        if sys.platform.startswith("linux"):
            return None  # too old, or a package that may not read our folder: install our own
        raise


def _own_copy(stage: Path, job: _Job) -> dict[str, Any]:
    build = _BUILDS.get(_machine())
    if not sys.platform.startswith("linux") or build is None:
        raise OfficeError("not_found", "LibreOffice was not found. Install it from libreoffice.org, then check again")
    libc, version = platform.libc_ver()
    if libc != "glibc" or tuple(int(part) for part in version.split(".")[:2]) < MIN_GLIBC:
        raise OfficeError("system_too_old", f"LibreOffice {VERSION} needs glibc 2.28 or newer; this system has {libc or 'another C library'} {version}".strip())
    if shutil.disk_usage(stage).free < DISK_NEEDED:
        raise OfficeError("disk_full", "Installing needs 2 GB of free disk space")
    url, size, digest = build
    archive = stage / "download.tar.gz"
    _set(job, "download", 0)
    _download(url, size, digest, archive, job)
    _set(job, "unpack")
    _unpack(archive, stage, job)
    archive.unlink()
    program = next(iter(sorted((stage / "opt").glob("*/program"))), None)
    if program is None:
        raise OfficeError("failed", "The archive does not hold the program")
    _set(job, "libraries")
    libs = stage / "libs"
    if _missing_libraries(program, libs):
        _fetch_packages(_LIBRARY_PACKAGES, libs)
        missing = _missing_libraries(program, libs)
        if missing:
            raise OfficeError("libraries_missing", ", ".join(missing))
    _set(job, "check")
    _write_fonts_conf(stage)
    checked = _check(stage, program / "soffice")
    if not checked["chinese_font"]:
        with contextlib.suppress(OfficeError):  # Studio says so when there is still none
            _fetch_packages(((_FONT_PACKAGE,),), stage / "fonts")
            checked = _check(stage, program / "soffice")
    return {"soffice": str(program / "soffice"), "own_copy": True, "version": VERSION, **checked}


def _set(job: _Job, step: str, percent: int | None = None) -> None:
    if job.cancel.is_set():
        raise _Cancelled
    with _jobs_lock:
        job.step, job.percent = step, percent


def _download(url: str, size: int, digest: str, target: Path, job: _Job) -> None:
    import httpx

    found, done = hashlib.sha256(), 0
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=60) as answer, target.open("wb") as out:
            answer.raise_for_status()
            for chunk in answer.iter_bytes(1 << 20):
                done += len(chunk)
                if done > size:
                    break
                found.update(chunk)
                out.write(chunk)
                _set(job, "download", done * 100 // size)
    except httpx.HTTPError as exc:
        raise OfficeError("download_failed", f"{type(exc).__name__}: {exc}") from exc
    if done != size or found.hexdigest() != digest:
        raise OfficeError("bad_checksum", "The downloaded file is not the expected one")


def _ar_member(deb: bytes, prefix: str) -> bytes:
    at = 8
    while at + 60 <= len(deb):
        name, length = deb[at:at + 16].decode("ascii").strip().rstrip("/"), int(deb[at + 48:at + 58])
        if name.startswith(prefix):
            return deb[at + 60:at + 60 + length]
        at += 60 + length + length % 2
    raise OfficeError("failed", "A package in the archive has no content")


def _unpack(archive: Path, stage: Path, job: _Job) -> None:
    """The archive's .deb packages, only what they put under /opt. The checksum was verified before this."""
    with tarfile.open(archive) as outer:
        for member in outer:
            if not member.isfile() or not member.name.endswith(".deb"):
                continue
            _set(job, "unpack")
            with tarfile.open(fileobj=io.BytesIO(_ar_member(outer.extractfile(member).read(), "data.tar"))) as inner:
                inner.extractall(stage, members=[item for item in inner if item.name.startswith("./opt/")], filter="data")


def _library_path(libs: Path) -> str:
    folders = {str(path.parent) for path in libs.rglob("*.so*")} if libs.is_dir() else set()
    return os.pathsep.join(sorted(folders))


def _missing_libraries(program: Path, libs: Path) -> list[str]:
    env = {**_environment(program.parent, libs), "LD_LIBRARY_PATH": os.pathsep.join(filter(None, [str(program), _library_path(libs)]))}
    missing: set[str] = set()
    for name in _CHECKED_FILES:
        if not (program / name).is_file():
            continue
        out = subprocess.run(["ldd", str(program / name)], capture_output=True, encoding="utf-8", errors="replace", env=env, timeout=60).stdout
        missing.update(re.findall(r"^\s*(\S+) => not found", out, re.M))
    return sorted(missing)


def _fetch_packages(wanted: tuple[tuple[str, ...], ...], target: Path) -> None:
    """Download the packages (and what they need that the system lacks) with apt, as a normal user, and unpack them."""
    if not all(shutil.which(name) for name in ("apt-get", "apt-cache", "dpkg-deb")):
        raise OfficeError("libraries_missing", ", ".join(names[-1] for names in wanted))
    with tempfile.TemporaryDirectory(prefix="bswat-apt-") as tmp:
        folder = Path(tmp)
        for name in ("lists/partial", "cache/archives/partial", "get"):
            (folder / name).mkdir(parents=True)
        base = ["-o", f"Dir::Cache={folder / 'cache'}", "-o", "Debug::NoLocking=1"]
        own_lists = ["-o", f"Dir::State::Lists={folder / 'lists'}"]
        env = {**os.environ, "LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive"}

        def apt(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(args, cwd=folder / "get", env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=600)

        error = ""
        # The system's package lists first; when they are missing or out of date, lists of our own.
        for options in (base, [*base, *own_lists]):
            if options is not base:
                apt("apt-get", *options, "update")
            names = [next((name for name in group if apt("apt-cache", *options, "show", "--no-all-versions", name).returncode == 0), None) for group in wanted]
            if None in names:
                error = "the package lists do not name " + ", ".join(group[-1] for group, name in zip(wanted, names, strict=True) if name is None)
                continue
            plan = apt("apt-get", *options, "-s", "--no-install-recommends", "install", *names)
            packages = re.findall(r"^Inst (\S+)", plan.stdout, re.M)
            if plan.returncode or not packages:
                error = plan.stderr.strip()[-300:] or "nothing to download"
                continue
            got = apt("apt-get", *options, "download", *packages)
            if got.returncode == 0:
                break
            error = got.stderr.strip()[-300:]
        else:
            raise OfficeError("packages_failed", error)
        target.mkdir(parents=True, exist_ok=True)
        for deb in sorted((folder / "get").glob("*.deb")):
            subprocess.run(["dpkg-deb", "-x", str(deb), str(target)], check=True, capture_output=True, timeout=120)


def _write_fonts_conf(home: Path) -> None:
    if not sys.platform.startswith("linux"):
        return
    folders = [home / "fonts", Path("/mnt/c/Windows/Fonts")]  # under WSL, the fonts Windows has
    lines = "".join(f"<dir>{str(path).replace('&', '&amp;').replace('<', '&lt;')}</dir>" for path in folders)
    (home / "fonts").mkdir(exist_ok=True)
    (home / "fonts.conf").write_text(
        '<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "fonts.dtd"><fontconfig>'
        f'<include ignore_missing="yes">/etc/fonts/fonts.conf</include>{lines}'
        f"<cachedir>{str(home / 'font-cache').replace('&', '&amp;').replace('<', '&lt;')}</cachedir></fontconfig>", encoding="utf-8")


# --------------------------------------------------------------- convert

# Macros, scripts and anything a document links to (a picture on a server, another file) stay off.
_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
""" + "".join(
    f'<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="{name}" oor:op="fuse"><value>true</value></prop></item>\n'
    for name in ("BlockUntrustedRefererLinks", "DisableMacrosExecution", "DisableActiveContent")) + "</oor:items>\n"


def _environment(home: Path, libs: Path) -> dict[str, str]:
    """Nothing of the Broker's own environment (it may hold tokens) beyond what a program needs to start."""
    keep = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TMPDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    if sys.platform.startswith("linux"):
        env.update(LC_ALL="C.UTF-8", FONTCONFIG_FILE=str(home / "fonts.conf"))
        if path := _library_path(libs):
            env["LD_LIBRARY_PATH"] = path
    return env


def _can_drop_network() -> bool:
    if not sys.platform.startswith("linux") or not shutil.which("unshare"):
        return False
    try:
        return subprocess.run(["unshare", "-rn", "true"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _run(home: Path, soffice: Path, document: bytes, suffix: str, *, no_network: bool) -> bytes:
    """The document as PDF. The caller holds `_convert_lock`, or works on a copy nobody else uses yet."""
    with tempfile.TemporaryDirectory(prefix="bswat-office-", ignore_cleanup_errors=True) as tmp:
        work = Path(tmp).resolve()
        (work / "profile" / "user").mkdir(parents=True)
        (work / "profile" / "user" / "registrymodifications.xcu").write_text(_PROFILE, encoding="utf-8")
        (work / "out").mkdir()
        source = work / f"document.{suffix}"
        source.write_bytes(document)
        argv = [str(soffice), f"-env:UserInstallation={(work / 'profile').as_uri()}", "--headless", "--norestore",
                "--nolockcheck", "--convert-to", "pdf", "--outdir", str(work / "out"), str(source)]
        if no_network:
            argv = ["unshare", "-rn", *argv]
        if os.name != "nt":
            argv = ["/bin/sh", "-c", f'ulimit -f {_MAX_OUTPUT_BLOCKS}; exec "$@"', "sh", *argv]
        env = {**_environment(home, home / "libs"), "HOME": str(work)}
        group: dict[str, Any] = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        with (work / "log").open("wb") as log:
            process = subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **group)
            try:
                process.wait(CONVERT_TIMEOUT)
            except subprocess.TimeoutExpired as exc:
                raise OfficeError("timeout", f"The conversion took longer than {CONVERT_TIMEOUT} seconds") from exc
            finally:
                _kill_tree(process)
        output = work / "out" / "document.pdf"
        if not output.is_file() or output.stat().st_size == 0:
            said = (work / "log").read_bytes()[-400:].decode("utf-8", errors="replace").strip()
            raise OfficeError("not_converted", said.replace(str(work), "") or f"LibreOffice ended with code {process.returncode}")
        return output.read_bytes()


def _kill_tree(process: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        if process.poll() is None:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, timeout=30)
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)  # soffice starts soffice.bin, which may outlive it
    process.wait()


def _test_document(address: str) -> bytes:
    """A .docx with one Chinese line and a picture linked from ``address``."""
    ns = "http://schemas.openxmlformats.org"
    rels = f'<Relationships xmlns="{ns}/package/2006/relationships">%s</Relationships>'
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{ns}/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                               '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels": rels % f'<Relationship Id="r1" Type="{ns}/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>',
        "word/_rels/document.xml.rels": rels % f'<Relationship Id="r1" Type="{ns}/officeDocument/2006/relationships/image" Target="{address}" TargetMode="External"/>',
        "word/document.xml": f'<w:document xmlns:w="{ns}/wordprocessingml/2006/main" xmlns:r="{ns}/officeDocument/2006/relationships" xmlns:wp="{ns}/drawingml/2006/wordprocessingDrawing" '
                             f'xmlns:a="{ns}/drawingml/2006/main" xmlns:pic="{ns}/drawingml/2006/picture"><w:body><w:p><w:r><w:t>中文预览</w:t></w:r></w:p><w:p><w:r><w:drawing><wp:inline>'
                             f'<wp:extent cx="900000" cy="900000"/><wp:docPr id="1" name="p"/><a:graphic><a:graphicData uri="{ns}/drawingml/2006/picture"><pic:pic><pic:nvPicPr><pic:cNvPr id="1" name="p"/>'
                             '<pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip r:link="r1"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill><pic:spPr/></pic:pic></a:graphicData></a:graphic>'
                             "</wp:inline></w:drawing></w:r></w:p></w:body></w:document>",
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as package:
        for name, text in parts.items():
            package.writestr(name, '<?xml version="1.0" encoding="UTF-8"?>' + text)
    return out.getvalue()


def _check(home: Path, soffice: Path) -> dict[str, Any]:
    """Convert the test document for real, with the linked address reachable, so a setting that does not work shows."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        address = f"http://127.0.0.1:{listener.getsockname()[1]}/picture.png"
        pdf = _run(home, soffice, _test_document(address), "docx", no_network=False)
        listener.settimeout(0.2)
        try:
            listener.accept()[0].close()
        except TimeoutError:
            pass
        else:
            raise OfficeError("loads_links", "LibreOffice loaded a picture a document linked to")
    if not pdf.startswith(b"%PDF-"):
        raise OfficeError("not_converted", "The result is not a PDF")
    no_network = _can_drop_network()
    if no_network:
        _run(home, soffice, _test_document(address), "docx", no_network=True)
    fonts = [name.decode("latin-1") for name in re.findall(rb"/FontName\s*/(?:[A-Z]{6}\+)?([^\s/<>\[\]()]+)", pdf)]
    return {"chinese_font": any(not _OWN_FONTS.search(name) for name in fonts), "no_network": no_network}


def convert(config: Any, document: bytes, suffix: str) -> Path:
    """The document as a PDF file in the cache, converting it first when it is not there."""
    home = _home(config)
    cached = home / "cache" / f"{hashlib.sha256(document).hexdigest()}-{suffix}.pdf"
    if not _convert_lock.acquire(timeout=CONVERT_TIMEOUT + 30):
        raise OfficeError("busy", "Other documents are being converted")
    try:
        record = _installed(home)
        if record is None:
            raise OfficeError("not_connected", "LibreOffice is not installed")
        if cached.is_file():
            os.utime(cached)
            return cached
        pdf = _run(home, Path(record["soffice"]), document, suffix, no_network=bool(record.get("no_network")))
        cached.parent.mkdir(exist_ok=True)
        part = cached.with_suffix(".part")
        part.write_bytes(pdf)
        os.replace(part, cached)
        _trim_cache(cached)
        return cached
    finally:
        _convert_lock.release()


def _trim_cache(newest: Path) -> None:
    files = sorted(newest.parent.glob("*.pdf"), key=lambda path: path.stat().st_mtime, reverse=True)
    total = 0
    for path in files:
        total += path.stat().st_size
        if total > CACHE_LIMIT and path != newest:
            path.unlink(missing_ok=True)
