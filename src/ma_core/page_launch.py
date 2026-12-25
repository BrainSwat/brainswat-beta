"""Open a web page in this computer's default browser. The caller decides whether that is allowed and for which address;
no shell is started."""

from __future__ import annotations

import ntpath
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, Mapping

WSL_RUNDLL = "/mnt/c/Windows/System32/rundll32.exe"  # a service's PATH has no Windows directories
OPENER_WAIT_SEC = 2.0


def page_command(url: str, env: Mapping[str, str] | None = None) -> list[str] | None:
    """The argv that shows `url` here, or None when this computer has no way to show a page."""
    env = os.environ if env is None else env
    system = platform.system()
    if system == "Windows":
        return [ntpath.join(env.get("SystemRoot") or "C:\\Windows", "System32", "rundll32.exe"), "url.dll,FileProtocolHandler", url]
    if system == "Darwin":
        return ["/usr/bin/open", url]
    if system != "Linux":
        return None
    if env.get("WSL_DISTRO_NAME") or "microsoft" in platform.release().lower():
        opener = shutil.which("rundll32.exe", path=env.get("PATH")) or shutil.which(WSL_RUNDLL)
        if opener:
            return [opener, "url.dll,FileProtocolHandler", url]
    opener = shutil.which("xdg-open", path=env.get("PATH"))
    return [opener, url] if opener and (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")) else None


def open_page(url: str) -> bool:
    """Whether the page was handed to a browser. An opener that says at once that it could not counts as no."""
    argv = page_command(url)
    if argv is None:
        return False
    try:
        if os.name == "nt":
            from ma_core.windows_service import popen_detached

            popen_detached(argv, cwd=str(Path.home()))
            return True
        quiet: dict[str, Any] = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
        opener = subprocess.Popen(argv, cwd=str(Path(argv[0]).parent), start_new_session=True, **quiet)
    except OSError:
        return False
    try:
        return opener.wait(OPENER_WAIT_SEC) == 0
    except subprocess.TimeoutExpired:  # some openers stay as long as the browser does
        return True
