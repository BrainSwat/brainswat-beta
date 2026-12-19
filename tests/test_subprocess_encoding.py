"""B78: text-mode subprocess output must be decoded as UTF-8, never with the locale codec.

On Chinese Windows the locale codec is GBK; a diff containing Chinese used to fail to decode, `_git()` returned
stdout=None and the hygiene scan crashed on `None.split`, losing the task.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
TEXT_MODE_KEYWORDS = ("text", "universal_newlines")


def _is_text_mode(call: ast.Call) -> bool:
    return any(
        kw.arg in TEXT_MODE_KEYWORDS and isinstance(kw.value, ast.Constant) and kw.value.value is True
        for kw in call.keywords
    )


def _text_mode_calls_without_encoding(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    missing: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_text_mode(node):
            continue
        if not any(kw.arg == "encoding" for kw in node.keywords):
            missing.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno}")
    return missing


def test_scanner_flags_text_mode_call_without_encoding() -> None:
    source = (
        "import subprocess\n"
        "subprocess.run(['git'], text=True)\n"
        "subprocess.run(['git'], universal_newlines=True, errors='replace')\n"
        "subprocess.run(['git'], text=True, encoding='utf-8', errors='replace')\n"
        "subprocess.run(['git'], text=False)\n"
    )
    tree = ast.parse(source)
    flagged = [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_text_mode(node)
        and not any(kw.arg == "encoding" for kw in node.keywords)
    ]
    assert sorted(flagged) == [2, 3]


def test_every_text_mode_subprocess_call_under_src_sets_encoding() -> None:
    missing: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        missing.extend(_text_mode_calls_without_encoding(path))
    assert not missing, (
        "text-mode subprocess calls must pass encoding=\"utf-8\", errors=\"replace\" (B78); "
        "the locale codec (e.g. GBK on Chinese Windows) breaks on non-ASCII output:\n  " + "\n  ".join(missing)
    )


_CHILD = r"""
import json, locale, subprocess, sys
from pathlib import Path
from ma_git.worktree_manager import WorktreeManager, _added_diff_lines, _git

root = Path(sys.argv[1])
repo = root / "repo"
repo.mkdir()
def git(*args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
git("init")
(repo / "notes.txt").write_bytes(b"base\n")
git("add", "-A")
git("commit", "-m", "base")
base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True).stdout.decode().strip()
# Build the fake credential at runtime so this test file itself never holds a literal secret-looking assignment.
fake_value = "x" * 16
fake_secret_line = "to" + "ken = '" + fake_value + "'\n"
(repo / "notes.txt").write_bytes(("base\n中文说明\n" + fake_secret_line).encode("utf-8"))

diff = _git(repo, "diff", "--unified=0", "--no-color", "--dst-prefix=b/", base)
added = list(_added_diff_lines(diff.stdout))
manager = WorktreeManager(root / "repos", root / "wt")
result = manager.run_hygiene_checks(wt_path=repo, base_commit=base)
print(json.dumps({
    "preferred": locale.getpreferredencoding(False),
    "stdout_type": type(diff.stdout).__name__,
    "added": added,
    "secret_hits": result.secret_findings_count,
}))
"""


def test_hygiene_diff_with_chinese_survives_non_utf8_locale(tmp_path: Path) -> None:
    env = dict(os.environ)
    for key in ("LANG", "LANGUAGE", "LC_CTYPE", "PYTHONIOENCODING"):
        env.pop(key, None)
    env.update({
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "LC_ALL": "C",
        "PYTHONPATH": str(SRC),
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(tmp_path),
    })
    # Python always reads source files as UTF-8, whatever the locale; a `-c` argument would go through it.
    child = tmp_path / "child.py"
    child.write_text(_CHILD, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(child), str(tmp_path)],
        capture_output=True, env=env, cwd=str(tmp_path), timeout=60, check=False,
    )
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, stderr
    out = json.loads(proc.stdout.decode("ascii"))
    if out["preferred"].lower().replace("-", "") in ("utf8", "utf_8"):
        pytest.skip("could not force a non-UTF-8 locale codec in the child")
    assert out["stdout_type"] == "str"
    added_text = [line for _, _, line in out["added"]]
    assert "中文说明" in added_text
    assert out["secret_hits"] == 1
