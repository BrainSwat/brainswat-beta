from __future__ import annotations

import subprocess
from copy import deepcopy

import pytest

from helpers import sample_project_cfg, sample_task
from ma_core.schemas import SchemaValidationError, load_schema, validate_payload
from ma_core.verification_commands import (
    VerificationCommandError,
    parse_verification_argv,
    validate_verification_command,
    verification_program_candidates,
)


@pytest.mark.parametrize("host_os", ["windows", "linux", "macos"])
@pytest.mark.parametrize(
    ("command", "argv"),
    [
        ("python -m pytest -q tests/test_core_and_network.py", ["python", "-m", "pytest", "-q", "tests/test_core_and_network.py"]),
        ("  git\tdiff --check ", ["git", "diff", "--check"]),
        ("make test", ["make", "test"]),
        ("verify ./dist", ["verify", "./dist"]),
        ("./tools/check --quiet", ["./tools/check", "--quiet"]),
        ('"./tools/my check" --label="two words" ""', ["./tools/my check", "--label=two words", ""]),
        ('''python -c "print('a; b | c && d > e ($VAR %VAR%)')"''', ["python", "-c", "print('a; b | c && d > e ($VAR %VAR%)')"]),
    ],
)
def test_direct_commands(host_os, command, argv):
    validate_verification_command(command, host_os=host_os)
    assert parse_verification_argv(command, host_os=host_os) == argv
    assert verification_program_candidates(command, host_os=host_os) == argv[:1]


@pytest.mark.parametrize(
    ("host_os", "command", "argv"),
    [
        ("windows", r'C:\bswat-venv\Scripts\python.exe -m pytest .\tests\test_core.py',
         [r"C:\bswat-venv\Scripts\python.exe", "-m", "pytest", r".\tests\test_core.py"]),
        ("windows", r'"C:\Program Files\Python\python.exe" "C:\work trees\case.py"',
         [r"C:\Program Files\Python\python.exe", r"C:\work trees\case.py"]),
        ("windows", r'.\tools\check.exe \\build-server\share\case.py',
         [r".\tools\check.exe", r"\\build-server\share\case.py"]),
        ("windows", "tool 'two words' item;other $HOME", ["tool", "'two", "words'", "item;other", "$HOME"]),
        ("linux", r"python 'tests/my file.py' path\ with\ spaces literal\& %PATH%",
         ["python", "tests/my file.py", "path with spaces", "literal&", "%PATH%"]),
        ("linux", r'''tool 'two'" words" "\$value" "a\qb" "C:\Program Files\tool"''',
         ["tool", "two words", "$value", r"a\qb", r"C:\Program Files\tool"]),
        ("macos", "'./test tools/check' argument#suffix", ["./test tools/check", "argument#suffix"]),
    ],
)
def test_platform_argv(host_os, command, argv):
    assert parse_verification_argv(command, host_os=host_os) == argv


def test_windows_backslashes_and_literal_double_quotes():
    argv = [r"C:\Program Files\Python\python.exe", "", 'a "literal quote"', "C:\\a dir\\", r"a\b\\c", 'x\"y']
    assert parse_verification_argv(subprocess.list2cmdline(argv), host_os="windows") == argv
    assert parse_verification_argv('tool "a""b"', host_os="windows") == ["tool", 'a"b']


@pytest.mark.parametrize(
    ("host_os", "command"),
    [
        ("windows", "pytest&&git diff --check"),
        ("windows", "echo hi | findstr hi"),
        ("windows", "tool > output.txt"),
        ("windows", "pytest 2>&1"),
        ("windows", "echo hi^&bye"),
        ("windows", "pytest %TEMP%"),
        ("windows", "echo !TEMP!"),
        ("windows", "@echo hi"),
        ("windows", "echo 'hi|bye'"),
        ("linux", "pytest; git diff --check"),
        ("linux", "pytest&"),
        ("linux", "pytest || python -V"),
        ("linux", "pytest | tee log"),
        ("linux", "pytest < input"),
        ("linux", "echo $(uname)"),
        ("linux", "echo `uname`"),
        ("linux", "echo $HOME"),
        ("linux", "pytest tests/test_*.py"),
        ("linux", "pytest ~/tests"),
        ("linux", "pytest # test suite"),
        ("linux", "FOO=bar pytest"),
        ("linux", 'FOO="with space" pytest'),
        ("macos", "(pytest)"),
        ("macos", "! pytest"),
    ],
)
def test_unquoted_shell_syntax_requires_opt_in(host_os, command):
    with pytest.raises(VerificationCommandError, match='"shell": true'):
        validate_verification_command(command, host_os=host_os)
    validate_verification_command(command, host_os=host_os, shell=True)


@pytest.mark.parametrize(
    ("host_os", "command", "programs"),
    [
        ("linux", "test ! -e x && ! grep -rn y src", ["grep"]),
        ("linux", "if grep -q a f; then echo ok; fi", ["grep"]),
        ("linux", "FOO=1 ! time python -V; git diff --check", ["python", "git"]),
        ("linux", "time -p pytest && git diff --check", ["pytest", "git"]),
        ("linux", "'/opt/tool dir/check' 'a|b' 2>&1 | grep ok # ignore && fake", ["/opt/tool dir/check", "grep"]),
        ("linux", "echo 'literal | text' >out && ./tools/check", ["./tools/check"]),
        ("linux", "pytest | (grep ok && other)", ["pytest", "grep", "other"]),
        ("linux", "{ pytest; (git diff --check); }", ["pytest", "git"]),
        ("linux", "echo {literal} } && pytest", ["pytest"]),
        ("linux", "<input pytest >out", ["pytest"]),
        ("linux", ">emptyfile", []),
        ("linux", '"$tool" arg', []),
        ("linux", '"$(find-tool)" arg', []),
        ("linux", '$(find-tool) arg', []),
        ("linux", 'echo $()', []),
        ("linux", 'case "$x" in a|b) pytest;; esac', []),
        ("linux", 'if true; then case "$x" in a) pytest;; esac; fi', []),
        ("linux", "check() { pytest; }; check", []),
        ("macos", "pytest; pytest; git diff", ["pytest", "git"]),
        ("windows", "DIR /B & PYTEST && git diff --check", ["PYTEST", "git"]),
        ("windows", "python -V; pytest", ["python"]),
        ("windows", "echo (ok)", []),
        ("windows", "python -c print(1)", ["python"]),
        ("windows", r"tools\check(1).exe arg && pytest", [r"tools\check(1).exe", "pytest"]),
        ("windows", "echo left( & echo right) & pytest", ["pytest"]),
        ("windows", "echo () & (pytest && (git diff --check))", ["pytest", "git"]),
        ("windows", "@(echo ^(ok^) & pytest)", ["pytest"]),
        ("windows", "if 1==1 (echo ok) else (echo other)", []),
        ("windows", "echo 'a|b'", ["b'"]),
        ("windows", r'"C:\tool dir\check.exe" "a|b" 2>&1 | findstr ok', [r"C:\tool dir\check.exe", "findstr"]),
        ("windows", r'.\check.cmd a^|b & python -V', [r".\check.cmd", "python"]),
        ("windows", ">out pytest", ["pytest"]),
        ("windows", 'python "%ProgramFiles(x86)%" && pytest', ["python", "pytest"]),
        ("windows", r'%ProgramFiles(x86)%\tool.exe arg', []),
    ],
)
def test_shell_preflight_candidates_follow_target_shell(host_os, command, programs):
    assert verification_program_candidates(command, host_os=host_os, shell=True) == programs


@pytest.mark.parametrize("shell", [False, True])
@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("", "executable command"),
        (" \t ", "executable command"),
        ("python\0 --version", "NUL"),
        ("Run focused tests for the affected backend behavior…", "prose"),
        ("Please run tests for the backend.", "prose"),
        ("Verify that the backend accepts the change.", "prose"),
    ],
)
def test_common_rejections_include_caller_path(command, message, shell):
    path = "post_merge_verification.commands.2.cmd"
    with pytest.raises(VerificationCommandError, match=message) as error:
        validate_verification_command(command, host_os="windows", shell=shell, path=path)
    assert error.value.path == path
    assert str(error.value).startswith(f"{path}: ")


LINE_BREAKS = ["\n", "\r\n", "\r"]


# Every line break in every position, on every host_os and both shell modes. The loops run in one test item: the
# checks take microseconds, so the full product costs nothing while separate items would cost collection time (B96).
@pytest.mark.parametrize("line_break", LINE_BREAKS)
def test_multiline_commands_are_rejected_before_parsing(line_break):
    for template in ("{}pytest", "pytest{}", 'pytest "before{}after"'):
        for host_os in ("windows", "linux", "macos"):
            for shell in (False, True):
                with pytest.raises(VerificationCommandError, match="one command per entry"):
                    validate_verification_command(template.format(line_break), host_os=host_os, shell=shell)


@pytest.mark.parametrize(
    ("host_os", "shell", "command", "message"),
    [
        ("linux", False, "python 'missing", "Unclosed quote"),
        ("linux", False, "python trailing\\", "incomplete escape"),
        ("windows", False, 'python "missing', "Unclosed double quote"),
        ("windows", False, '"" -m pytest', "first argument"),
        ("windows", True, 'pytest "missing', "Unclosed quote"),
        ("windows", True, "echo trailing^", "incomplete shell escape"),
        ("linux", True, "pytest 'missing", "Unclosed quote"),
        ("linux", True, "pytest &&", "Expected a command"),
        ("windows", True, "pytest ||", "Expected a command"),
        ("linux", True, "pytest || | grep foo", "Expected a command"),
        ("linux", True, "pytest ; | grep foo", "Expected a command"),
        ("windows", True, "pytest >", "redirection target"),
        ("linux", True, "# run pytest", "executable shell command"),
        ("linux", True, "(pytest", "Unclosed shell group"),
        ("linux", True, "pytest)", "Unexpected shell group delimiter"),
        ("linux", True, "pytest && ( )", "Empty shell group"),
        ("linux", True, "{ pytest;", "Unclosed shell group"),
        ("linux", True, "pytest; }", "Unexpected shell group delimiter"),
        ("linux", True, "{ }", "Empty shell group"),
        ("linux", True, "{ (pytest; }", "Unexpected shell group delimiter"),
        ("windows", True, "(pytest", "Unclosed shell group"),
        ("windows", True, "(pytest))", "Unexpected shell group delimiter"),
        ("windows", True, "echo ready & ()", "Empty shell group"),
    ],
)
def test_malformed_command(host_os, shell, command, message):
    with pytest.raises(VerificationCommandError, match=message):
        validate_verification_command(command, host_os=host_os, shell=shell)


def test_explicit_platform_and_boolean_mode_required():
    with pytest.raises(VerificationCommandError, match="target host_os"):
        validate_verification_command("pytest", host_os="unknown")
    with pytest.raises(VerificationCommandError, match="boolean"):
        validate_verification_command("pytest", host_os="linux", shell="true")


COMMAND_LOCATIONS = [
    ("task-spec.schema.json", "verification.commands"),
    ("project.schema.json", "default_verification_commands"),
    ("project.schema.json", "post_merge_verification.commands"),
]


def _payload_with_command(location, entry):
    if location == "verification.commands":
        payload = sample_task(project_id="demo", run_id="r1", task_id="t1", title="Check contract")
        payload["verification"]["commands"] = [entry]
        return payload
    payload = sample_project_cfg()
    if location == "default_verification_commands":
        payload[location] = [entry]
    else:
        payload["post_merge_verification"] = {"commands": [entry]}
    return payload


@pytest.mark.parametrize(("schema", "location"), COMMAND_LOCATIONS)
@pytest.mark.parametrize("options", [{}, {"shell": False}, {"shell": True}])
def test_command_schemas_accept_existing_entries_and_boolean_shell(schema, location, options):
    entry = {"name": "check", "cmd": '  python -c "print(1)"  ', "required": True, **options}
    payload = _payload_with_command(location, entry)
    original = deepcopy(payload)
    validate_payload(schema, payload)
    assert payload == original


SHELL_OPTIONS = [{}, {"shell": False}, {"shell": True}]
SCHEMA_TEMPLATES = ["{}pytest", "pytest{}", "pytest{}git diff"]
# Pairwise (an L9 orthogonal array): every pair of values from any two of the four parameters occurs exactly once.
MULTILINE_SCHEMA_CASES = [
    (*COMMAND_LOCATIONS[i], SHELL_OPTIONS[j], LINE_BREAKS[(i + j) % 3], SCHEMA_TEMPLATES[(i + 2 * j) % 3])
    for i in range(3)
    for j in range(3)
]


@pytest.mark.parametrize(("schema", "location", "options", "line_break", "template"), MULTILINE_SCHEMA_CASES)
def test_command_schemas_report_multiline_error_at_cmd(schema, location, options, line_break, template):
    entry = {"name": "check", "cmd": template.format(line_break), "required": True, **options}
    payload = _payload_with_command(location, entry)
    with pytest.raises(SchemaValidationError, match="one command per entry") as error:
        validate_payload(schema, payload)
    assert f"'{location}.0.cmd'" in str(error.value)


@pytest.mark.parametrize(("schema", "location"), COMMAND_LOCATIONS)
def test_command_schemas_reject_nonboolean_shell(schema, location):
    payload = _payload_with_command(location, {"name": "check", "cmd": "pytest", "required": True, "shell": "false"})
    with pytest.raises(SchemaValidationError, match=rf"{location}\.0\.shell.*boolean"):
        validate_payload(schema, payload)


@pytest.fixture
def worker_profile():
    return {
        "schema_version": "1.0",
        "node_id": "win-local-01",
        "host_os": "windows",
        "reported_at": "2026-12-10T00:00:00Z",
        "executors": [],
    }


@pytest.mark.parametrize("snapshot", [{}, {"verification_programs": []}, {"verification_programs": ["git.exe", "My Tool.exe", "python"]}])
def test_worker_profile_accepts_unknown_and_complete_snapshots(worker_profile, snapshot):
    payload = {**worker_profile, **snapshot}
    expected = deepcopy(payload)
    validate_payload("worker-profile.schema.json", payload)
    assert payload == expected


@pytest.mark.parametrize(
    "programs", [None, [""], [" "], [".."], ["tools/check"], [r"C:check.exe"], [r".\check.exe"], ["bad\nname"], ["git", "git"]],
)
def test_worker_profile_rejects_invalid_snapshots(worker_profile, programs):
    with pytest.raises(SchemaValidationError, match="verification_programs"):
        validate_payload("worker-profile.schema.json", {**worker_profile, "verification_programs": programs})


def test_worker_profile_bounds_snapshot(worker_profile):
    schema = "worker-profile.schema.json"
    snapshot_schema = load_schema(schema)["properties"]["verification_programs"]
    count = snapshot_schema["maxItems"]
    length = snapshot_schema["items"]["maxLength"]
    with pytest.raises(SchemaValidationError, match="verification_programs"):
        validate_payload(schema, {**worker_profile, "verification_programs": [f"tool-{i}" for i in range(count + 1)]})
    with pytest.raises(SchemaValidationError, match="verification_programs"):
        validate_payload(schema, {**worker_profile, "verification_programs": ["a" * (length + 1)]})
