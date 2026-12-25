"""Build the Windows installer, on Linux or WSL: `python packaging/windows/build.py [--out DIR] [--cache DIR]`.

Needs `uv`, `npm`, `makensis` (NSIS 3) and, for the window program, Rust with the target `x86_64-pc-windows-gnullvm`
and llvm-mingw on PATH; `--shell EXE` takes a window program built before. Everything else is fetched from the
addresses below and compared with the checksums written here. See README.md in this folder.
"""

from __future__ import annotations

import argparse
import compileall
import fnmatch
import hashlib
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
TARGET = "x86_64-pc-windows-gnullvm"
PLATFORM = ["--python-platform", "x86_64-pc-windows-msvc", "--python-version", "3.12", "--only-binary", ":all:"]
GIT = "https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/"
FETCH = {  # file name: address, SHA-256
    "python.tar.gz": (
        "https://github.com/astral-sh/python-build-standalone/releases/download/20261201/"
        "cpython-3.12.16%2B20261201-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
        "952f83b16f7e8023bac5e1c48dba9e4c1b9a14d63341eb5433c05869093acb97"),
    "mingit.zip": (GIT + "MinGit-2.56.1.2-64-bit.zip", "e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28"),
    # MinGit lacks the one program that serves a repository over HTTP; it is taken from the full package.
    "git.tar.bz2": (GIT + "Git-2.56.1.2-64-bit.tar.bz2", "72af905d9b890c0d3f9d5107dad790cc9a6218d9fd66514556cb790e5ea91875"),
}
HTTP_BACKEND = "ucrt64/libexec/git-core/git-http-backend.exe"
LEFT_OUT = {
    "python": [
        "Lib/test", "Lib/idlelib", "Lib/tkinter", "Lib/turtledemo", "Lib/ensurepip", "Lib/lib2to3", "Scripts", "tcl", "include", "libs",
        "share", "DLLs/_tkinter.pyd", "DLLs/tcl86t.dll", "DLLs/tk86t.dll", "*.pdb", "*/__pycache__",
        "Lib/site-packages/PyWin32.chm", "Lib/site-packages/bin", "Lib/site-packages/pythonwin", "Lib/site-packages/adodbapi",
        "Lib/site-packages/isapi",
    ],
    "git": [
        "ucrt64/doc", "ucrt64/share/doc", "ucrt64/bin/git-credential-manager.exe", "ucrt64/bin/libSkiaSharp.dll",
        "ucrt64/bin/libHarfBuzzSharp.dll", "ucrt64/bin/av_libglesv2.dll", "ucrt64/bin/msalruntime.dll",
    ],
}


def run(*command: object, cwd: Path = ROOT, env: dict[str, str] | None = None) -> None:
    print("+", *(str(part) for part in command[:4]), "…" if len(command) > 4 else "", flush=True)
    subprocess.run([str(part) for part in command], cwd=cwd, env=env, check=True)


def fetch(cache: Path) -> dict[str, Path]:
    cache.mkdir(parents=True, exist_ok=True)
    files = {}
    for name, (address, wanted) in FETCH.items():
        path = files[name] = cache / f"{wanted[:12]}-{name}"
        if not path.is_file():
            print("fetching", name, flush=True)
            part = path.with_suffix(".part")
            with urllib.request.urlopen(address, timeout=60) as source, part.open("wb") as target:
                shutil.copyfileobj(source, target, 1 << 20)
            part.replace(path)
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != wanted:
                sys.exit(f"{path} does not match its checksum; delete it and try again")
    return files


def without(folder: Path, patterns: list[str]) -> None:
    for path in sorted(folder.rglob("*"), reverse=True):
        if any(fnmatch.fnmatch(path.relative_to(folder).as_posix(), pattern) for pattern in patterns):
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink(missing_ok=True)


def lay_out_python(stage: Path, archive: Path, wheel: Path) -> None:
    with tarfile.open(archive) as tar:
        tar.extractall(stage, filter="data")  # holds one folder, `python`
    packages = stage / "python/Lib/site-packages"
    shutil.rmtree(packages)
    run("uv", "pip", "install", "-q", "--target", packages, *PLATFORM, "--require-hashes", "-r", HERE / "requirements.txt")
    run("uv", "pip", "install", "-q", "--target", packages, *PLATFORM, "--no-deps", wheel)
    for note in packages.glob("*.dist-info/direct_url.json"):
        note.unlink()  # says where on this machine the wheel lay
    (stage / "python/Lib/EXTERNALLY-MANAGED").unlink(missing_ok=True)
    without(stage / "python", LEFT_OUT["python"])
    # Compiled now, or the first start takes 20 seconds. Not checked against the sources' times, which unpacking changes.
    if not compileall.compile_dir(stage / "python/Lib", quiet=2, workers=0, stripdir=str(stage), force=True,
                                  invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH):
        print("some files of the packages are not Python 3.12 (templates); they are left as they are")


def lay_out_git(stage: Path, small: Path, full: Path) -> None:
    git = stage / "git"
    with zipfile.ZipFile(small) as archive:
        archive.extractall(git)
    without(git, LEFT_OUT["git"])
    with tarfile.open(full, "r|bz2") as tar:
        member = next(entry for entry in tar if entry.name.removeprefix("./") == HTTP_BACKEND and entry.isfile())
        (git / HTTP_BACKEND).write_bytes(tar.extractfile(member).read())
    settings = git / "etc/gitconfig"
    text = settings.read_text(encoding="utf-8")
    # The credential manager is not here to ask, and another Git's settings are not ours to read.
    settings.write_text(re.sub(r"(?ms)^\[(credential|include)\]\n(?:[ \t]+[^\n]*\n)*", "", text), encoding="utf-8", newline="\n")


def build_shell(cache: Path, version: str) -> Path:
    """The window program. No path of this machine may end up in it: Tauri writes the source folder into it, so it is
    built from a copy in the system's temporary folder."""
    home = os.environ.get("CARGO_HOME") or str(Path.home() / ".cargo")
    rust = os.environ.get("RUSTUP_HOME") or str(Path.home() / ".rustup")
    out = cache / "target"
    env = {
        **os.environ, "CARGO_TARGET_DIR": str(out), "CARGO_TARGET_X86_64_PC_WINDOWS_GNULLVM_LINKER": "x86_64-w64-mingw32-clang",
        "RUSTFLAGS": " ".join(f"--remap-path-prefix={old}={new}" for old, new in (
            (Path.home(), "/home"), (ROOT, "/brainswat"), (out, "/target"), (rust, "/rust"), (home, "/cargo"))),
        "TAURI_CONFIG": json.dumps({"version": re.sub(r"(?<=\d)(a|b|rc)(\d+)$", r"-\1\2", version)}),
    }
    with tempfile.TemporaryDirectory(prefix="brainswat-") as place:
        source = shutil.copytree(ROOT / "desktop", Path(place) / "desktop", ignore=shutil.ignore_patterns("target", "gen"))
        run("cargo", "build", "--release", "--locked", "--target", TARGET, cwd=source, env=env)
    return out / TARGET / "release/brainswat.exe"


def licences(stage: Path) -> None:
    folder = stage / "licenses"
    folder.mkdir()
    shutil.copy(ROOT / "LICENSE", folder / "BrainSwat.txt")
    shutil.copy(HERE / "THIRD-PARTY.txt", folder)
    for source, name in ((stage / "python/LICENSE.txt", "Python.txt"), (stage / "git/LICENSE.txt", "Git.txt")):
        if source.is_file():
            shutil.copy(source, folder / name)


def check(stage: Path) -> None:
    """What must be there, and that nothing says on which machine or for whom it was built."""
    for name in ("BrainSwat.exe", "BrainSwat.png", "WebView2Loader.dll", "python/pythonw.exe", "git/cmd/git.exe", f"git/{HTTP_BACKEND}",
                 "python/Lib/site-packages/ma_studio/static/app/index.html", "python/Lib/site-packages/win32/win32job.pyd"):
        if not (stage / name).is_file():
            sys.exit(f"missing: {name}")
    private = {text.encode() for text in (str(Path.home()), str(ROOT), str(stage)) if len(text) > 3}
    for path in stage.rglob("*"):
        if not path.name.isascii():
            sys.exit(f"the list of installed files is plain ASCII: {path}")
        if path.is_file() and any(text in path.read_bytes() for text in private):
            sys.exit(f"{path.relative_to(stage)} holds a path of this machine")


def write_list(stage: Path) -> None:
    """What the uninstaller takes away again: files, then folders from the inside out."""
    paths = sorted((path for path in stage.rglob("*") if path.name != "files.txt" or path.parent != stage), key=lambda path: (path.is_dir(), -len(path.parts), str(path)))
    lines = [str(path.relative_to(stage)).replace("/", "\\") + ("\\" if path.is_dir() else "") for path in paths]
    (stage / "files.txt").write_text("".join(f"{line}\r\n" for line in lines), encoding="ascii", newline="")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache/brainswat-windows-build")
    parser.add_argument("--wheel", type=Path, help="a wheel built before; its version must be the one in pyproject.toml")
    parser.add_argument("--shell", type=Path, help="a window program built before (WebView2Loader.dll beside it)")
    parser.add_argument("--stage-only", action="store_true", help="lay the files out, make no installer")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12):
        sys.exit("run this with Python 3.12: it compiles the bundled Python's modules")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    files = fetch(args.cache.resolve())
    wheel = args.wheel
    if wheel is None:
        run("npm", "ci", "--no-audit", "--no-fund", cwd=ROOT / "app")
        run("npm", "run", "build", cwd=ROOT / "app")
        # setuptools adds to what an earlier build left there, so files that are gone would come along
        shutil.rmtree(ROOT / "build" / "lib", ignore_errors=True)
        run("uv", "build", "--wheel", "-q", "--out-dir", out)
        wheel = out / f"brainswat-{version}-py3-none-any.whl"
    if f"-{version}-" not in wheel.name:
        sys.exit(f"{wheel.name} is not version {version}")
    shell = (args.shell or build_shell(args.cache.resolve(), version)).resolve()

    stage = out / f"windows-{version}"
    if stage.exists():
        if not (stage / "files.txt").is_file():  # written first, so an attempt that failed is known too
            sys.exit(f"{stage} is there and was not made by this script")
        shutil.rmtree(stage)
    stage.mkdir()
    (stage / "files.txt").touch()
    lay_out_python(stage, files["python.tar.gz"], wheel.resolve())
    lay_out_git(stage, files["mingit.zip"], files["git.tar.bz2"])
    shutil.copy(shell, stage / "BrainSwat.exe")
    shutil.copy(shell.with_name("WebView2Loader.dll"), stage)
    shutil.copy(ROOT / "desktop/icons/icon.png", stage / "BrainSwat.png")  # the icon on its notifications
    licences(stage)
    check(stage)
    write_list(stage)
    size = sum(path.stat().st_size for path in stage.rglob("*") if path.is_file())
    print(f"laid out {size >> 20} MB in {stage}", flush=True)
    if args.stage_only:
        return
    setup = out / f"BrainSwat-{version}-setup.exe"
    run("makensis", "-V2", "-INPUTCHARSET", "UTF8", f"-DVERSION={version}", f"-DSTAGE={stage}", f"-DOUT={setup}",
        f"-DSIZE_KB={size >> 10}", f"-DICON={ROOT / 'desktop/icons/icon.ico'}", HERE / "installer.nsi")
    digest = hashlib.sha256(setup.read_bytes()).hexdigest()
    print(f"{digest}  {setup.name}  {setup.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
