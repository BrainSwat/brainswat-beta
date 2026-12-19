"""File permissions for application-managed secrets."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import TextIO

if os.name == "nt":
    try:
        import ntsecuritycon
        import pywintypes
        import win32api
        import win32con
        import win32security
    except ImportError:
        win32security = None

logger = logging.getLogger(__name__)


@cache
def _warn_acl(path: Path) -> None:
    logger.warning(
        "Could not restrict Windows permissions on %s. Check the ACL manually or move the data to "
        "a private directory on a drive that supports Windows ACLs.",
        path,
    )


def protect_secret_acl(path: Path, *, directory: bool = False, warning_path: Path | None = None) -> None:
    """Give the current account sole access to an existing Windows file or dedicated directory."""
    if os.name != "nt":
        return
    if win32security is None:
        _warn_acl((warning_path or path).absolute())
        return

    try:
        _set_windows_acl(path, directory)
    except (OSError, pywintypes.error):
        _warn_acl((warning_path or path).absolute())


def _set_windows_acl(path: Path, directory: bool) -> None:
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()
    inheritance = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE if directory else 0
    acl = win32security.ACL()
    acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, inheritance, ntsecuritycon.FILE_ALL_ACCESS, user)
    info = win32security.DACL_SECURITY_INFORMATION | win32security.OWNER_SECURITY_INFORMATION
    descriptor = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, info)
    existing = descriptor.GetSecurityDescriptorDacl()
    owner = descriptor.GetSecurityDescriptorOwner()

    if (
        owner == user
        and descriptor.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED
        and existing is not None
        and existing.GetAceCount() == 1
        and existing.GetAce(0) == acl.GetAce(0)
    ):
        return

    flags = win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION
    # A different owner could still change the DACL even without an access entry.
    if owner != user:
        flags |= win32security.OWNER_SECURITY_INFORMATION
    win32security.SetNamedSecurityInfo(
        str(path), win32security.SE_FILE_OBJECT, flags, user if owner != user else None, None, acl, None,
    )


@contextmanager
def open_secret_file(path: Path, *, flags: int) -> Iterator[TextIO]:
    """Apply ACLs while the file is open and before the caller writes the secret."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        protect_secret_acl(path)
        yield handle
