"""Open a folder in this computer's file manager, or a file in a code editor.

The caller decides whether that is allowed at all and where the folder is; nothing here comes from a request, no shell
is started and nothing is created.
"""

from __future__ import annotations

import ntpath
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, Mapping

WSL_EXPLORER = "/mnt/c/Windows/explorer.exe"  # a service's PATH has no Windows directories


def open_command(folder: str, env: Mapping[str, str] | None = None) -> tuple[list[str], str] | None:
    """The argv and working directory that show `folder` here, or None when no file manager can be opened."""
    env = os.environ if env is None else env
    system = platform.system()
    if system == "Windows":
        # Explorer reads commas and quotes in its arguments its own way, so the folder is the working directory.
        return [ntpath.join(env.get("SystemRoot") or "C:\\Windows", "explorer.exe"), "."], folder
    if system == "Darwin":
        return ["open", "-a", "Finder", folder], str(Path.home())
    if system != "Linux":
        return None
    if env.get("WSL_DISTRO_NAME") or "microsoft" in platform.release().lower():
        explorer = shutil.which("explorer.exe", path=env.get("PATH")) or shutil.which(WSL_EXPLORER)
        if explorer:
            return [explorer, "."], folder
    opener = shutil.which("xdg-open", path=env.get("PATH"))
    if opener and (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        return [opener, folder], str(Path.home())
    return None


# Only editors known by name, never whatever the system starts for a file of that kind: agents write these files, and a
# script would run. (name, folder on Windows, program on Windows, command, program on a Mac)
EDITORS = (
    ("VS Code", "Microsoft VS Code", "Code.exe", "code", "Visual Studio Code"),
    ("Cursor", "cursor", "Cursor.exe", "cursor", "Cursor"),
)

NOTEPAD = "Notepad"


def editor(env: Mapping[str, str] | None = None) -> tuple[str, list[str]] | None:
    """The first editor this computer has: its name, and the argv a file's path is added to."""
    env = os.environ if env is None else env
    system = platform.system()
    for name, folder, program, command, mac in EDITORS:
        if system == "Windows":
            # `code` on PATH is a batch file, which reads its arguments a second time: the program itself is started.
            homes = [(env.get("LOCALAPPDATA"), "Programs"), (env.get("ProgramFiles"), "")]
            places = [Path(home, below, folder, program) for home, below in homes if home]
            if found := shutil.which(command, path=env.get("PATH")):
                places.append(Path(found).resolve().parent.parent / program)
            for place in places:
                if place.is_file():
                    return name, [str(place)]
        elif system == "Darwin":
            if any((home / "Applications" / f"{mac}.app").is_dir() for home in (Path("/"), Path.home())):
                return name, ["open", "-a", mac]
        elif system == "Linux" and (found := shutil.which(command, path=env.get("PATH"))):
            if "microsoft" in platform.release().lower():
                # The command of a Windows editor; the first time in this WSL it would download its server part.
                if (Path.home() / f".{'vscode' if command == 'code' else command}-server").is_dir():
                    return name, [found]
            elif env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
                return name, [found]
    if system == "Windows":  # what every Windows has
        notepad = Path(env.get("SystemRoot") or "C:\\Windows", "System32", "notepad.exe")
        if notepad.is_file():
            return NOTEPAD, [str(notepad)]
    return None


def file_within(folder: str, path: str) -> str | None:
    """The file at `path`, as the repository names it, in `folder`; None when it is not there, or a link leads out."""
    parts = path.split("/")
    if "\0" in path or any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts) or parts[0].lower() == ".git":
        return None
    root = os.path.realpath(folder)
    real = os.path.realpath(os.path.join(root, *parts))
    try:
        inside = os.path.commonpath([root, real]) == root
    except ValueError:  # another drive
        return None
    return real if inside and os.path.isfile(real) else None


def launch(argv: list[str], cwd: str) -> None:
    """Start the program detached. Its exit code says nothing: Explorer always ends with 1."""
    if os.name == "nt":
        from ma_core.windows_service import popen_detached

        popen_detached(argv, cwd=cwd)
        return
    quiet: dict[str, Any] = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    subprocess.Popen(argv, cwd=cwd, start_new_session=True, **quiet)
