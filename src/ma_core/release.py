"""Discover the operator-staged wheel for the Broker's running build (F58)."""

from __future__ import annotations

import ast
import hashlib
import zlib
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path
from typing import Any, BinaryIO
from zipfile import BadZipFile, ZipFile

from ma_core import version


class ReleaseUnavailable(LookupError):
    """The Broker cannot offer a wheel. The message is safe to return to clients."""


@dataclass(frozen=True)
class Release:
    path: Path
    version: str
    build: str
    sha256: str
    size: int
    requires_dist: tuple[str, ...]

    def upgrade_payload(self) -> dict[str, Any]:
        """The upgrade_worker diagnostic pins the build, version, wheel digest/size and dependencies."""
        return {
            "version": self.version,
            "build": self.build,
            "sha256": self.sha256,
            "size": self.size,
            "requires_dist": list(self.requires_dist),
        }


def _read_release(wheel: BinaryIO, path: Path, installed: str, build: str) -> Release | None:
    with ZipFile(wheel) as archive:
        names = archive.namelist()
        build_info = "ma_core/_build_info.py"
        metadata_files = [
            name for name in names
            if name.startswith("brainswat-") and name.endswith(".dist-info/METADATA") and name.count("/") == 1
        ]
        if names.count(build_info) != 1 or len(metadata_files) != 1:
            return None
        tree = ast.parse(archive.read(build_info))
        # setup.py generates a literal assignment after an optional module docstring.
        statements = tree.body[1:] if ast.get_docstring(tree) is not None else tree.body
        match statements:
            case [ast.Assign(targets=[ast.Name(id="BUILD_COMMIT")], value=ast.Constant(value=commit))] if commit == build:
                pass
            case _:
                return None
        metadata = BytesParser().parsebytes(archive.read(metadata_files[0]), headersonly=True)
        if metadata.get_all("Version") != [installed]:
            return None
    wheel.seek(0)
    sha256 = hashlib.file_digest(wheel, "sha256").hexdigest()
    size = wheel.tell()
    wheel.seek(0)
    return Release(path, installed, build, sha256, size, tuple(metadata.get_all("Requires-Dist", [])))


def open_release(data_dir: Path) -> tuple[Release, BinaryIO]:
    """Find a matching wheel in releases/ and return its metadata and open handle at byte zero.

    The caller owns the handle. Keeping it open through download ensures an atomic replacement
    of the path cannot swap the validated wheel out from under the response.
    """
    directory = data_dir / "releases"
    try:
        candidates = sorted(path for path in directory.iterdir() if path.match("brainswat-*.whl"))
    except FileNotFoundError as exc:
        raise ReleaseUnavailable("Broker releases directory is missing") from exc
    except OSError as exc:
        raise ReleaseUnavailable("Broker releases directory is unreadable") from exc

    installed, build = version.package_version(), version.build_id()
    if not installed or not build:
        raise ReleaseUnavailable("Broker package version or build is unknown")

    for path in candidates:
        if path.is_symlink() or not path.is_file():
            continue
        release = None
        try:
            wheel = path.open("rb")
        except OSError:
            continue
        try:
            release = _read_release(wheel, path, installed, build)
            if release is not None:
                return release, wheel
        except (BadZipFile, OSError, RuntimeError, SyntaxError, ValueError, zlib.error):
            continue
        finally:
            if release is None:
                wheel.close()
    raise ReleaseUnavailable(f"No release wheel matches Broker version {installed} and build {build}")


def find_release(data_dir: Path) -> Release:
    """Return metadata for the current release, or raise ReleaseUnavailable with a reason."""
    release, wheel = open_release(data_dir)
    wheel.close()
    return release
