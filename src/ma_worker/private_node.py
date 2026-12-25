"""A Node.js of BrainSwat's own, for the agents that come from npm where the computer has none that runs them.

"Install" gets it from nodejs.org: no administrator rights, nothing on the computer's PATH, nothing in the user's npm
folders. One copy serves every agent, in `<local_root>/tools/node` on the Worker's computer:

    current      the version in use, for example `v24.24.0`; written last, so a download that broke off never counts
    v24.24.0/    Node.js as nodejs.org packs it
    npm/         what npm installs with it
    bin/dsh      a launcher BrainSwat writes: it starts the agent with this Node.js

The launchers are the one place that knows about this Node.js. Whatever runs an agent only has to find it with
`discovery.find_program` instead of `shutil.which`; the Node.js is on the PATH of that process and its children, at the
end, so that a project's own commands go on using the computer's.

The version is the newest LTS release that nodejs.org lists for the line both agents are tested with. It is not pinned in
the code: DeepSeek Harness asks for Node's latest security release within days, and a pin would then break the button until
the next BrainSwat. The archive is checked against nodejs.org's `SHASUMS256.txt` before anything of it is unpacked.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from ma_worker.win_job import NO_WINDOW

DIST = "https://nodejs.org/dist"
LINE = 24  # BrainSwat runs both agents on it; it gets security fixes until April 2028
MIN_GLIBC = (2, 28)
MAX_ARCHIVE = 150 * 1024**2  # 27 to 38 MB in December 2026
MAX_UNPACKED = 800 * 1024**2  # about 210 MB
MAX_LIST = 8 * 1024**2
TIME_LIMIT_SEC = 600.0
ANSWER_TIMEOUT_SEC = 30.0

Version = tuple[int, int, int]
Report = Callable[..., None]  # (step, **numbers): what the page shows while it runs

_VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
_home: Path | None = None


class NodeUnavailable(Exception):
    """`reason` is a code the workbench has its own words for (`installText.ts`); the text is for everybody else."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# ---- where it is


def folder(local_root: Path) -> Path:
    return Path(local_root) / "tools" / "node"


def use(local_root: Path) -> None:
    """Called when a Worker starts. Without it there is no private copy and none is ever fetched."""
    global _home
    _home = folder(Path(local_root).resolve())


def _version_of(text: str) -> Version | None:
    match = _VERSION.fullmatch(text.strip())
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def _program(home: Path, name: str) -> Path:
    return home / name / ("node.exe" if os.name == "nt" else "bin/node")


def version() -> Version | None:
    """The private copy in use; None when there is none."""
    if _home is None:
        return None
    try:
        name = (_home / "current").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    found = _version_of(name)
    return found if found and _program(_home, name).is_file() else None


def _name(number: Version) -> str:
    return "v" + ".".join(map(str, number))


def launcher(cli: str) -> str | None:
    """The launcher of an agent that was installed with the private copy."""
    if _home is None or not re.fullmatch(r"[a-z]+", cli) or version() is None:
        return None
    path = _home / "bin" / (f"{cli}.cmd" if os.name == "nt" else cli)
    return str(path) if path.is_file() else None


def is_ours(program: str | None) -> bool:
    """Whether this is one of our launchers."""
    return program is not None and _home is not None and Path(program).parent == _home / "bin"


def package_folder(package: str) -> Path | None:
    if _home is None:
        return None
    return _home / "npm" / ("node_modules" if os.name == "nt" else "lib/node_modules") / package


# ---- which one to get


def _build() -> tuple[str, str] | None:
    """This computer's name in nodejs.org's list, and the end of its archive's name; None where there is no build for it."""
    machine = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower())
    if machine is None:
        return None
    if sys.platform == "win32":
        return f"win-{machine}-zip", f"win-{machine}.zip"
    try:
        import lzma  # noqa: F401 - some builds of Python come without it

        packed = "tar.xz"
    except ImportError:
        packed = "tar.gz"
    if sys.platform == "darwin":
        return f"osx-{machine}-tar", f"darwin-{machine}.{packed}"
    if sys.platform.startswith("linux"):
        libc, number = platform.libc_ver()
        if libc == "glibc" and tuple(int(part) for part in number.split(".")[:2]) >= MIN_GLIBC:
            return f"linux-{machine}", f"linux-{machine}.{packed}"
    return None


def can_fetch() -> bool:
    return _home is not None and _build() is not None


def _newest(releases: Any, listed: str, fits: Callable[[Version], bool]) -> Version | None:
    found = []
    for release in releases if isinstance(releases, list) else []:
        number = _version_of(str(release.get("version")))
        if number and release.get("lts") and listed in (release.get("files") or []) and fits(number):
            found.append(number)
    return max(found, key=lambda number: (number[0] == LINE, number), default=None)


def ensure(fits: Callable[[Version], bool], report: Report) -> None:
    """Have a private copy that `fits`, and the newest one there is: this is how it gets its security fixes.

    Raises `NodeUnavailable` when there is none in the end. The one that is there stays in use until the new one is ready.
    """
    build = _build()
    if _home is None or build is None:
        raise NodeUnavailable("unsupported", "nodejs.org has no Node.js for this computer")
    have, deadline = version(), time.monotonic() + TIME_LIMIT_SEC
    try:
        wanted = _newest(json.loads(_read(f"{DIST}/index.json", deadline)), build[0], fits)
        if wanted is None:
            raise NodeUnavailable("unsupported", "nodejs.org lists no Node.js that fits this computer and the agents")
        if have is None or not fits(have) or wanted > have:
            _fetch(_home, _name(wanted), build[1], deadline, report)
    except (NodeUnavailable, OSError, ValueError) as exc:
        if have and fits(have):
            return
        if isinstance(exc, NodeUnavailable):
            raise
        raise NodeUnavailable("disk" if isinstance(exc, OSError) else "archive", f"{type(exc).__name__}: {exc}") from exc


# ---- getting it


def _context() -> ssl.SSLContext:
    """The system's certificates, where a company's proxy has its own, and those that come with our HTTP library."""
    context = ssl.create_default_context()
    try:
        import certifi

        context.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    return context


def _chunks(url: str, deadline: float, limit: int) -> Iterator[tuple[bytes, int]]:
    """What `url` holds, piece by piece, each with the whole length (0: not said). Goes through the system's proxy."""
    request = urllib.request.Request(url, headers={"User-Agent": "BrainSwat"})
    try:
        with urllib.request.urlopen(request, timeout=ANSWER_TIMEOUT_SEC, context=_context()) as answer:
            if not answer.geturl().startswith(f"{DIST}/"):
                raise NodeUnavailable("refused", "nodejs.org sent us to another site")
            size, got = int(answer.headers.get("Content-Length") or 0), 0
            while chunk := answer.read1(1 << 18):
                got += len(chunk)
                if got > limit or size > limit:
                    raise NodeUnavailable("archive", f"{url} is larger than expected")
                if time.monotonic() > deadline:
                    raise NodeUnavailable("slow", f"The download was not done after {TIME_LIMIT_SEC / 60:.0f} minutes")
                yield chunk, size
            if got < size:
                raise NodeUnavailable("network", "The connection broke off during the download")
    except urllib.error.HTTPError as exc:
        raise NodeUnavailable("refused", f"nodejs.org answered {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError, ssl.SSLError) as exc:
        raise NodeUnavailable("network", f"nodejs.org cannot be reached: {getattr(exc, 'reason', exc)}") from exc


def _read(url: str, deadline: float) -> bytes:
    return b"".join(chunk for chunk, _ in _chunks(url, deadline, MAX_LIST))


def _fetch(home: Path, name: str, suffix: str, deadline: float, report: Report) -> None:
    top = f"node-{name}-{suffix}"
    report("node", percent=0)
    sums = _read(f"{DIST}/{name}/SHASUMS256.txt", deadline).decode("ascii", "replace")
    digest = re.search(rf"^([0-9a-f]{{64}}) [ *]{re.escape(top)}\s*$", sums, re.MULTILINE)
    if digest is None:
        raise NodeUnavailable("checksum", f"nodejs.org names no checksum for {top}")
    home.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".new-", dir=home))
    try:
        archive, found, got = stage / "archive", hashlib.sha256(), 0
        with archive.open("wb") as out:
            for chunk, size in _chunks(f"{DIST}/{name}/{top}", deadline, MAX_ARCHIVE):
                found.update(chunk)
                out.write(chunk)
                got += len(chunk)
                report("node", percent=min(99, got * 100 // size) if size else 0, mb=round(size / 1e6))
        if found.hexdigest() != digest[1]:
            raise NodeUnavailable("checksum", f"{top} does not have the checksum nodejs.org names")
        report("unpack")
        new = stage / "node"
        unpack(archive, new, re.sub(r"\.(zip|tar\.[gx]z)$", "", top))
        _try_it(_program(stage, "node"), name)
        _drop(home / name)
        _move(new, home / name)
        _write(home / "current", name + "\n")
    finally:
        _drop(stage)


def unpack(archive: Path, target: Path, top: str) -> None:
    """The archive's folder `top` as `target`. An entry that would land outside of it ends the whole thing."""
    left = MAX_UNPACKED

    def inside(name: str, size: int) -> PurePosixPath:
        nonlocal left
        path = PurePosixPath(name)
        left -= size
        if path.is_absolute() or path.parts[:1] != (top,) or ".." in path.parts or re.search(r'[\\:\x00-\x1f]', name):
            raise NodeUnavailable("archive", "The archive has a file outside its own folder")
        if left < 0:
            raise NodeUnavailable("archive", "The archive is larger than expected")
        return path.relative_to(top)

    target.mkdir()
    try:
        if zipfile.is_zipfile(archive):
            with zipfile.ZipFile(archive) as packed:
                for entry in packed.infolist():
                    path = Path(_long(target)) / inside(entry.filename, entry.file_size)
                    if entry.is_dir():
                        path.mkdir(parents=True, exist_ok=True)
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with packed.open(entry) as source, path.open("wb") as out:
                        shutil.copyfileobj(source, out, 1 << 20)
            return
        with tarfile.open(archive) as packed:
            for member in packed:
                path = inside(member.name, member.size)
                if member.islnk():
                    raise NodeUnavailable("archive", "The archive has a hard link, which Node.js never had")
                # The filter refuses devices, and links that lead out of `target`.
                packed.extract(member.replace(name=str(path)), target, filter="data")
    except (tarfile.TarError, zipfile.BadZipFile, EOFError, ValueError) as exc:
        raise NodeUnavailable("archive", f"The archive cannot be unpacked: {exc}") from exc


def _try_it(node: Path, name: str) -> None:
    try:
        said = subprocess.run(
            [str(node), "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NodeUnavailable("start", f"Node.js {name} does not start on this computer: {exc}") from exc
    if said.stdout.decode("utf-8", "replace").strip() != name:
        words = " ".join(said.stderr.decode("utf-8", "replace").split())[:200]
        raise NodeUnavailable("start", f"Node.js {name} does not run on this computer: {words or said.returncode}")


def _long(path: Path) -> str:
    """Windows takes paths over 260 characters only in this form, and npm makes such folders."""
    text = os.path.abspath(path)
    return f"\\\\?\\{text}" if os.name == "nt" and not text.startswith("\\\\") else text


def _drop(path: Path) -> None:
    shutil.rmtree(_long(path), ignore_errors=True)


def _move(source: Path, target: Path) -> None:
    for tries in range(20):
        try:
            os.replace(source, target)
            return
        except PermissionError:  # Windows, while a virus scanner still reads the new files
            if os.name != "nt" or tries == 19:
                raise
            time.sleep(0.5)


def _write(path: Path, text: str, *, runs: bool = False) -> None:
    part = path.with_name(path.name + ".new")
    part.write_bytes(text.encode("ascii"))
    if runs:
        part.chmod(0o755)
    _move(part, path)


# ---- installing an agent with it


def quoted(path: str) -> str:
    """A path in a command somebody reads or copies."""
    return f'"{path}"' if " " in path else path


def npm_install(package: str) -> tuple[list[str], dict[str, str]]:
    """The command that installs or updates `package` with the private copy, and its environment."""
    number = version()
    assert _home is not None and number is not None
    node = _program(_home, _name(number))
    npm = _home / _name(number) / ("node_modules" if os.name == "nt" else "lib/node_modules") / "npm" / "bin" / "npm-cli.js"
    env = dict(os.environ)
    path = next((key for key in env if key.upper() == "PATH"), "PATH")
    env[path] = os.pathsep.join(part for part in (str(node.parent), env.get(path)) if part)  # for the packages' scripts
    # npm does not look at the proxy set in Windows or macOS, which the download of Node.js went through.
    for scheme, address in urllib.request.getproxies().items():
        if scheme in ("http", "https") and "://" in address:
            env.setdefault(f"{scheme.upper()}_PROXY", address)
    return [
        str(node), str(npm), "install", "-g", "--prefix", str(_home / "npm"), "--cache", str(_home / "npm-cache"),
        "--no-fund", "--no-audit", "--no-update-notifier", package,
    ], env


def shown_command(package: str) -> str:
    """What the operator confirms: npm's part of it."""
    return f"npm install -g --prefix {quoted(str(_home / 'npm') if _home else '')} {package}"


def installed(cli: str, package: str) -> None:
    """After npm: write the agent's launcher, and drop npm's cache, which is about as large as the agent."""
    assert _home is not None
    _drop(_home / "npm-cache")
    place = package_folder(package)
    assert place is not None
    try:
        program = json.loads((place / "package.json").read_text(encoding="utf-8"))["bin"]
        program = PurePosixPath(program if isinstance(program, str) else program[cli])
    except (OSError, ValueError, KeyError, TypeError):
        return  # npm failed; a launcher that was there before stays
    if program.is_absolute() or not re.fullmatch(r"[A-Za-z0-9_./-]+", str(program)) or ".." in program.parts:
        return
    (_home / "bin").mkdir(exist_ok=True)
    if os.name == "nt":
        script = "\\".join(("npm", "node_modules", *package.split("/"), *program.parts))
        _write(_home / "bin" / f"{cli}.cmd", _WINDOWS.format(script=script))
    else:
        _write(_home / "bin" / cli, _POSIX.format(script=f"npm/lib/node_modules/{package}/{program}"), runs=True)


# They name no version, so a newer Node.js changes nothing in them: cmd goes on reading a file while its program runs.
_POSIX = """\
#!/bin/sh
# Written by BrainSwat. It starts this agent with BrainSwat's own Node.js, which nothing else on this computer uses.
here="${{0%/*}}/.."
read -r node < "$here/current"
node="$(cd "$here/$node/bin" && pwd)"
PATH="$PATH:$node"
export PATH
exec "$node/node" "$here/{script}" "$@"
"""
_WINDOWS = """\
@echo off\r
rem Written by BrainSwat. It starts this agent with BrainSwat's own Node.js, which nothing else on this computer uses.\r
setlocal\r
set /p BSWAT_NODE=<"%~dp0..\\current"\r
for %%I in ("%~dp0..\\%BSWAT_NODE%") do set "BSWAT_NODE=%%~fI"\r
set "PATH=%PATH%;%BSWAT_NODE%"\r
"%BSWAT_NODE%\\node.exe" "%~dp0..\\{script}" %*\r
"""


# ---- taking it away


def tidy() -> None:
    """What an interrupted download left, and the versions a newer one replaced. Only before any agent runs."""
    number = version()
    if _home is None or not _home.is_dir():
        return
    for path in _home.iterdir():
        if path.name.startswith(".new-") or path.name == "npm-cache" or (number and _version_of(path.name) and path.name != _name(number)):
            _drop(path)


def remove(local_root: Path) -> bool:
    """The private copy and every agent installed with it. True when nothing is left."""
    place = folder(local_root)
    _drop(place)
    return not place.exists()
