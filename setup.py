"""Build hook (B82): record the git commit a wheel is built from in `ma_core/_build_info.py`.

All project metadata lives in pyproject.toml. This only extends `build_py`, so the built package can tell a release
from a dev build of the same version without reading git at runtime. `BRAINSWAT_BUILD_COMMIT` overrides the commit;
without git or that variable the build stays unknown (`None`).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUILD_INFO_RELPATH = Path("ma_core") / "_build_info.py"


def resolve_build_commit(root: Path = ROOT) -> str | None:
    override = os.environ.get("BRAINSWAT_BUILD_COMMIT", "").strip()
    if override:
        return override
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = proc.stdout.strip()
    return commit if proc.returncode == 0 and commit else None


def render_build_info(commit: str | None) -> str:
    return (
        '"""Build identity of this package, written by setup.py at build time."""\n\n'
        f"BUILD_COMMIT = {commit!r}\n"
    )


def write_build_info(build_lib: str | Path, commit: str | None) -> Path:
    target = Path(build_lib) / BUILD_INFO_RELPATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_build_info(commit), encoding="utf-8")
    return target


if __name__ == "__main__":
    # setuptools is needed only when building; the helpers above stay importable without it (tests).
    from setuptools import setup
    from setuptools.command.build_py import build_py

    class BuildPyWithBuildInfo(build_py):
        def run(self) -> None:
            super().run()
            write_build_info(self.build_lib, resolve_build_commit())

    setup(cmdclass={"build_py": BuildPyWithBuildInfo})
