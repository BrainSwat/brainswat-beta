"""Let whoever sits at this computer choose a folder in the system's own dialog.

The caller decides who may ask (`operator_auth.same_computer`). The dialog runs in a process of its own: what other
programs add to the system's dialogs is loaded into it, and must neither stop nor slow the server. There is one at a
time, and it closes when whoever asked for it is gone.

On Windows that process is this module (`python -m ma_core.folder_dialog`). It and the PowerShell one of WSL end when
their standard input closes, so a server that stops leaves no dialog behind.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

WSL_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"  # a service's PATH has no Windows directories
POLL_SEC = 0.1
END_SEC = 5.0


class DialogOpen(Exception):
    """There is one on the screen already."""


class DialogFailed(Exception):
    """It could not be shown, or its answer is no folder this server can read."""


# ---------------------------------------------------------------- which dialog


def find(env: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    """The kind of dialog this computer can show and the program behind it, or None when there is no screen for it."""
    env = os.environ if env is None else env
    system = platform.system()
    if system == "Windows":
        return ("windows", sys.executable) if _on_a_screen() else None
    if system == "Darwin":
        return "mac", "/usr/bin/osascript"
    if system != "Linux":
        return None
    path = env.get("PATH")
    if env.get("WSL_DISTRO_NAME") or "microsoft" in platform.release().lower():
        if powershell := shutil.which("powershell.exe", path=path) or shutil.which(WSL_POWERSHELL):
            return "wsl", powershell
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        names = ["zenity", "kdialog"]
        if "KDE" in env.get("XDG_CURRENT_DESKTOP", "").upper():
            names.reverse()
        for name in names:
            if program := shutil.which(name, path=path):
                return name, program
    return None


@functools.cache
def available() -> tuple[str, str] | None:
    """`find`, looked up once: the page asks with every refresh."""
    return find()


def _on_a_screen() -> bool:
    """Windows shows windows of the signed-in session only; those of a service or of a session over SSH appear nowhere."""
    import ctypes
    from ctypes import wintypes

    class Flags(ctypes.Structure):
        _fields_ = [("inherit", wintypes.BOOL), ("reserved", wintypes.BOOL), ("flags", wintypes.DWORD)]

    user32 = ctypes.WinDLL("user32")
    user32.GetProcessWindowStation.restype = wintypes.HANDLE
    user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
    flags = Flags()
    station = user32.GetProcessWindowStation()
    return bool(user32.GetUserObjectInformationW(station, 1, ctypes.byref(flags), ctypes.sizeof(flags), None) and flags.flags & 1)


# ---------------------------------------------------------------- its command, and what its end says


def command(kind: str, program: str, *, title: str, button: str, start: str, owner: int = 0) -> list[str]:
    """`start`: the folder it begins in, "" for the system's own choice. `owner`: the window it belongs in front of."""
    if kind == "windows":
        # -P: the folder the server runs in must not be searched for modules.
        return [program, "-P", "-m", "ma_core.folder_dialog", str(owner), title, button, start]
    if kind == "wsl":
        values = ",".join(f"$u.GetString([Convert]::FromBase64String('{_base64(text)}'))" for text in (title, button, start))
        return [program, "-NoProfile", "-NonInteractive", "-Sta", "-WindowStyle", "Hidden", "-Command",
                f"$ErrorActionPreference='Stop';$u=[Text.Encoding]::UTF8;Add-Type -TypeDefinition '{_SHARP}';"
                f"[BrainSwatFolder]::Choose({values})"]
    if kind == "mac":
        where = " default location (POSIX file (item 2 of argv))" if start else ""
        return [program, "-e", "on run argv", "-e", "activate",
                "-e", f"POSIX path of (choose folder with prompt (item 1 of argv){where})", "-e", "end run", title, start]
    if kind == "kdialog":
        return [program, "--title", title, "--getexistingdirectory", start or str(Path.home())]
    begin = [f"--filename={start.rstrip('/')}/"] if start else []
    return [program, "--file-selection", "--directory", f"--title={title}", *begin]


def chosen(kind: str, code: int, out: bytes, err: bytes) -> str | None:
    """The folder that was chosen, as that dialog names it; None when it was cancelled."""
    said = err.decode("utf-8", "replace").strip()
    try:
        if kind == "windows" and code == 0:
            return json.loads(out)["path"]
        if kind == "wsl" and code == 0:
            return base64.b64decode(out.strip(), validate=True).decode("utf-8") or None
    except (ValueError, KeyError, TypeError) as exc:
        raise DialogFailed(f"{type(exc).__name__}: {exc}") from None
    if kind in ("mac", "zenity", "kdialog"):
        if code == 0 and (path := os.fsdecode(out).removesuffix("\n")):
            return path if path == "/" else path.rstrip("/")
        # They end with 1 for a cancelled dialog and for one that never came up.
        if code == 1 and ("-128" in said if kind == "mac" else "display" not in said.lower()):
            return None
    raise DialogFailed(said.splitlines()[-1][:300] if said else f"exit code {code}")


def _base64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _wslpath(way: str, path: str) -> str:
    """`-w`: as Windows names it; `-u`: as this Linux does. "" when the other side cannot reach it."""
    try:
        done = subprocess.run(["wslpath", way, path], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.removesuffix("\n") if done.returncode == 0 else ""


# ---------------------------------------------------------------- showing it


class _Shown:
    """One dialog on the screen."""

    def __init__(self, found: tuple[str, str], *, title: str, button: str, start: str, owner: int) -> None:
        self.kind, program = found
        self.owner = owner
        if self.kind == "wsl" and start:
            start = _wslpath("-w", start)
        self.out, self.err = tempfile.TemporaryFile(), tempfile.TemporaryFile()  # nobody reads while it is open
        options: dict[str, Any] = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        self.process = subprocess.Popen(
            command(self.kind, program, title=title, button=button, start=start, owner=owner),
            stdin=subprocess.PIPE, stdout=self.out, stderr=self.err, **options,
        )

    def answer(self) -> str | None:
        texts = []
        for stream in (self.out, self.err):
            stream.seek(0)
            texts.append(stream.read())
            stream.close()
        path = chosen(self.kind, self.process.returncode, *texts)
        if path and self.kind == "wsl" and not (path := _wslpath("-u", there := path)):
            raise DialogFailed(there)
        return path

    def close(self) -> None:
        """Never waits. The dialog has ended already, or is told to."""
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        if self.process.poll() is None:
            threading.Thread(target=self._end, daemon=True).start()
        else:
            enable(self.owner)

    def _end(self) -> None:
        if self.kind not in ("windows", "wsl"):
            self.process.terminate()
        try:
            self.process.wait(END_SEC)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        enable(self.owner)


class FolderDialog:
    """The folder dialog of this server: one at a time."""

    def __init__(self) -> None:
        self.last = ""  # the folder around the one that was chosen last
        self._open = False

    async def ask(self, *, title: str, button: str, start: str, gone: Callable[[], Awaitable[bool]]) -> str | None:
        """The chosen folder; None when it was cancelled, or when `gone` says that nobody waits for it any more."""
        found = available()
        if found is None:
            raise DialogFailed("no dialog")
        if self._open:
            raise DialogOpen
        self._open = True
        try:
            owner = window_in_front()  # now: whoever clicked has it in front of them
            for _ in range(20 if os.name == "nt" and not owner else 0):  # between two windows there is none for a moment
                await asyncio.sleep(0.05)
                if owner := window_in_front():
                    break
            shown = await asyncio.to_thread(_Shown, found, title=title, button=button, start=start, owner=owner)
            try:
                while shown.process.poll() is None:
                    if await gone():
                        return None
                    await asyncio.sleep(POLL_SEC)
            finally:
                shown.close()
            path = await asyncio.to_thread(shown.answer)
        except OSError as exc:
            raise DialogFailed(str(exc)) from exc
        finally:
            self._open = False
        if path:
            self.last = str(Path(path).parent)
        return path


def window_in_front() -> int:
    if os.name != "nt":
        return 0
    import ctypes

    ctypes.windll.user32.GetForegroundWindow.restype = ctypes.c_void_p
    return ctypes.windll.user32.GetForegroundWindow() or 0


def enable(window: int) -> None:
    """A dialog switches the window it belongs to off while it is open. One that crashed left it so."""
    if window and os.name == "nt":
        import ctypes

        ctypes.windll.user32.EnableWindow(ctypes.c_void_p(window), True)


# ---------------------------------------------------------------- the dialog process on Windows

# folders, only in the file system, one that exists; not among the recent files, and no change of the working directory
OPTIONS = 0x20 | 0x40 | 0x800 | 0x02000000 | 0x08
CANCELLED = 0x800704C7


def _choose(owner: int, title: str, button: str, start: str) -> str | None:
    """IFileOpenDialog through its function table: pywin32 has no wrapper for it."""
    import ctypes
    import uuid
    from ctypes import wintypes

    ole32, shell32, user32 = ctypes.OleDLL("ole32"), ctypes.OleDLL("shell32"), ctypes.WinDLL("user32")
    user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetThreadDpiAwarenessContext(-4)  # sharp on every screen

    def iid(text: str) -> Any:
        return ctypes.create_string_buffer(uuid.UUID(text).bytes_le, 16)

    def call(this: Any, index: int, *values: Any, checked: bool = True) -> int:
        table = ctypes.cast(this, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        kind = ctypes.WINFUNCTYPE(ctypes.HRESULT if checked else wintypes.DWORD, ctypes.c_void_p, *(type(value) for value in values))
        return kind(table[index])(this, *values)

    text = ctypes.c_wchar_p
    ole32.CoInitializeEx(None, 2 | 4)  # a thread with windows of its own
    dialog, item, name = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    ole32.CoCreateInstance(iid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7"), None, 1, iid("D57C7288-D4AD-4768-BE02-9D969532D960"),
                           ctypes.byref(dialog))
    call(dialog, 9, wintypes.DWORD(OPTIONS))
    call(dialog, 17, text(title))
    call(dialog, 18, text(button))
    if start:
        with contextlib.suppress(OSError):  # gone meanwhile: the dialog begins where it likes
            shell32.SHCreateItemFromParsingName(text(start), None, iid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), ctypes.byref(item))
            call(dialog, 12, item)
    result = call(dialog, 3, wintypes.HWND(owner), checked=False)
    if result not in (0, CANCELLED) and owner:  # a window it may not belong to, such as an administrator's
        result = call(dialog, 3, wintypes.HWND(0), checked=False)
    if result == CANCELLED:
        return None
    if result:
        raise ctypes.WinError(result - (1 << 32) if result >> 31 else result)
    call(dialog, 20, ctypes.pointer(item))
    call(item, 5, wintypes.DWORD(0x80058000), ctypes.pointer(name))  # its path in the file system
    path = ctypes.wstring_at(name.value)
    ole32.CoTaskMemFree(name)
    return path


def _end_with_the_server(owner: int) -> None:
    while os.read(0, 4096):
        pass
    enable(owner)
    os._exit(3)


def main(argv: list[str]) -> int:
    owner, title, button, start = int(argv[0]), *argv[1:4]
    threading.Thread(target=_end_with_the_server, args=(owner,), daemon=True).start()
    try:
        print(json.dumps({"path": _choose(owner, title, button, start)}), flush=True)
    except OSError as exc:
        print(ascii(str(exc)), file=sys.stderr, flush=True)
        return 2
    return 0


# ---------------------------------------------------------------- and the one that shows Windows' dialog from WSL

# Compiled by PowerShell, which knows C# 5. No single quotes: the whole text stands in a pair of them.
_SHARP = """
using System; using System.Runtime.InteropServices; using System.Text; using System.Threading;
public static class BrainSwatFolder {
  [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern bool EnableWindow(IntPtr window, bool on);
  [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);
  [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
  static extern void SHCreateItemFromParsingName(string path, IntPtr context, ref Guid id, out IShellItem item);
  [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IShellItem {
    void BindToHandler(IntPtr a, ref Guid b, ref Guid c, out IntPtr d); void GetParent(out IShellItem a);
    void GetDisplayName(uint form, [MarshalAs(UnmanagedType.LPWStr)] out string name);
  }
  [ComImport, Guid("D57C7288-D4AD-4768-BE02-9D969532D960"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IFileOpenDialog {
    [PreserveSig] uint Show(IntPtr owner);
    void SetFileTypes(uint a, IntPtr b); void SetFileTypeIndex(uint a); void GetFileTypeIndex(out uint a);
    void Advise(IntPtr a, out uint b); void Unadvise(uint a); void SetOptions(uint a); void GetOptions(out uint a);
    void SetDefaultFolder(IShellItem a); void SetFolder(IShellItem a); void GetFolder(out IShellItem a);
    void GetCurrentSelection(out IShellItem a); void SetFileName(IntPtr a); void GetFileName(out IntPtr a);
    void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string a); void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string a);
    void SetFileNameLabel(IntPtr a); void GetResult(out IShellItem a);
  }
  [ComImport, Guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")] class Dialog {}
  static void End(int code) { Console.Out.Flush(); Environment.Exit(code); }
  public static void Choose(string title, string button, string start) {
    IntPtr owner = GetForegroundWindow();
    var watch = new Thread(delegate() {
      var input = Console.OpenStandardInput(); var some = new byte[16];
      while (input.Read(some, 0, 16) > 0) {}
      EnableWindow(owner, true); System.Diagnostics.Process.GetCurrentProcess().Kill();
    });
    watch.IsBackground = true; watch.Start();
    SetThreadDpiAwarenessContext(new IntPtr(-4));
    var dialog = (IFileOpenDialog) new Dialog(); IShellItem item;
    dialog.SetOptions(OPTIONSu); dialog.SetTitle(title); dialog.SetOkButtonLabel(button);
    if (start != "") try {
      var id = typeof(IShellItem).GUID; SHCreateItemFromParsingName(start, IntPtr.Zero, ref id, out item); dialog.SetFolder(item);
    } catch (Exception) {}
    uint result = dialog.Show(owner);
    if (result != 0 && result != CANCELLEDu) result = dialog.Show(IntPtr.Zero);
    if (result == CANCELLEDu) End(0);
    if (result != 0) { Console.Error.Write("0x" + result.ToString("X8")); End(2); }
    string path; dialog.GetResult(out item); item.GetDisplayName(0x80058000, out path);
    Console.Out.Write(Convert.ToBase64String(Encoding.UTF8.GetBytes(path))); End(0);
  }
}
""".replace("OPTIONSu", f"{OPTIONS}u").replace("CANCELLEDu", f"{CANCELLED}u")

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
