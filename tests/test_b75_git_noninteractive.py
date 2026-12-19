"""B75: every git child process of the test session runs without prompts and without credential helpers.

tests/conftest.py sets this up at session start; a test that spawns git with the inherited environment must
never pop a terminal prompt or the Git Credential Manager login window, nor consult the user's helpers.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _git(args: list[str], *, env: dict[str, str] | None = None, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, input=stdin, timeout=30, env=env,
    )


def test_git_child_sees_prompts_disabled() -> None:
    script = "import os; print(os.environ.get('GIT_TERMINAL_PROMPT')); print(os.environ.get('GCM_INTERACTIVE'))"
    # A git child process: `git -c alias.x=!cmd x` runs the shell command as git's child with git's environment.
    res = _git(["-c", f'alias.envdump=!"{Path(sys.executable).as_posix()}" -c "{script}"', "envdump"])
    assert res.returncode == 0, res.stderr
    assert res.stdout.split() == ["0", "never"]


def test_credential_helper_list_is_reset_for_git_children() -> None:
    # The developer's own config might set a helper; the session reset must come last and be empty.
    res = _git(["config", "--get-all", "credential.helper"])
    values = res.stdout.splitlines()
    assert values, "the session reset `credential.helper=` must be visible to git"
    assert values[-1].strip() == ""
    assert "credential.helper=" in os.environ["GIT_CONFIG_PARAMETERS"]


def test_host_store_helper_is_not_consulted(tmp_path: Path) -> None:
    """With a host `helper = store` holding a password, git neither replays it nor prompts: it just fails."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[credential]\n\thelper = store\n", encoding="utf-8")
    (home / ".git-credentials").write_text(
        "http://user:stored-secret@127.0.0.1%3a9\n", encoding="utf-8", newline="\n",
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "USERPROFILE": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",  # Exclude system helpers such as Git Credential Manager.
    }

    # Sanity: without the session reset the store helper would hand out the stored password.
    plain_env = {k: v for k, v in env.items() if k != "GIT_CONFIG_PARAMETERS"}
    plain = _git(["credential", "fill"], env=plain_env, stdin="protocol=http\nhost=127.0.0.1:9\n\n")
    assert "stored-secret" in plain.stdout

    res = _git(["credential", "fill"], env=env, stdin="protocol=http\nhost=127.0.0.1:9\n\n")
    assert res.returncode != 0
    assert "stored-secret" not in res.stdout
