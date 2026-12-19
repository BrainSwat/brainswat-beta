"""B67/B85/B89: the MCP normalizer keeps what the planner wrote and surfaces Broker warnings/errors."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server, normalize_task_spec
from ma_core.schemas import SchemaValidationError, validate_payload
from ma_core.verification_commands import VerificationCommandError, validate_verification_command


def norm(**raw):
    spec = normalize_task_spec({"task_id": "t1", "title": "Task one", "target_agent": "a", **raw}, project_id="p1", run_id="r1")
    validate_payload("task-spec.schema.json", spec)
    return spec


def test_plain_string_commands_are_kept_and_dict_entries_keep_their_fields():
    spec = norm(verification={"commands": ["pytest -q", {"name": "lint", "cmd": "ruff .", "required": False, "timeout_sec": 60}]})
    assert spec["verification"]["commands"] == [
        {"name": "check-1", "cmd": "pytest -q", "required": True, "timeout_sec": 300},
        {"name": "lint", "cmd": "ruff .", "required": False, "timeout_sec": 60},
    ]
    assert "allow_empty" not in spec["verification"]
    assert norm(verification={"commands": [], "allow_empty": True})["verification"]["allow_empty"] is True


def test_dict_command_entries_preserve_shell_and_cwd_relative():
    spec = norm(
        verification={
            "commands": [
                {"name": "shell-check", "cmd": "python -m pytest -q && git diff --check", "shell": True, "cwd_relative": "subdir"},
                {"name": "direct-check", "cmd": "python -m pytest -q", "shell": False, "cwd_relative": "."},
            ]
        }
    )
    assert spec["verification"]["commands"] == [
        {
            "name": "shell-check",
            "cmd": "python -m pytest -q && git diff --check",
            "required": True,
            "timeout_sec": 180,
            "shell": True,
            "cwd_relative": "subdir",
        },
        {
            "name": "direct-check",
            "cmd": "python -m pytest -q",
            "required": True,
            "timeout_sec": 180,
            "shell": False,
            "cwd_relative": ".",
        },
    ]


@pytest.mark.parametrize(
    "raw_cmd",
    [
        "python -m pytest\n",
        "\npython -m pytest",
        "python -m pytest\r\n",
        "python -m pytest\ngit diff --check",
    ],
)
def test_raw_string_command_preserves_newlines_until_validation(raw_cmd):
    spec = normalize_task_spec(
        {"task_id": "t1", "title": "Task one", "target_agent": "a", "verification": {"commands": [raw_cmd]}},
        project_id="p1",
        run_id="r1",
    )
    preserved = spec["verification"]["commands"][0]["cmd"]
    assert preserved == raw_cmd
    with pytest.raises(SchemaValidationError):
        validate_payload("task-spec.schema.json", spec)
    with pytest.raises(VerificationCommandError, match="Use one command per entry"):
        validate_verification_command(preserved, host_os="linux")


@pytest.mark.parametrize("bad", ["  ", "\n", {"name": "x"}, {"cmd": ""}, 42, None])
def test_malformed_verification_entries_raise(bad):
    with pytest.raises(ValueError, match=r"verification.commands\[1\]"):
        norm(verification={"commands": ["pytest -q", bad]})


def test_omitted_and_empty_verification_commands_remain_compatible():
    omitted_ver = norm()
    assert omitted_ver["verification"]["commands"] == []
    assert "allow_empty" not in omitted_ver["verification"]

    omitted_cmds = norm(verification={})
    assert omitted_cmds["verification"]["commands"] == []
    assert "allow_empty" not in omitted_cmds["verification"]

    omitted_cmds_allow_empty = norm(verification={"allow_empty": True})
    assert omitted_cmds_allow_empty["verification"]["commands"] == []
    assert omitted_cmds_allow_empty["verification"]["allow_empty"] is True

    explicit_empty = norm(verification={"commands": []})
    assert explicit_empty["verification"]["commands"] == []
    assert "allow_empty" not in explicit_empty["verification"]

    explicit_empty_allow = norm(verification={"commands": [], "allow_empty": True})
    assert explicit_empty_allow["verification"]["commands"] == []
    assert explicit_empty_allow["verification"]["allow_empty"] is True


@pytest.mark.parametrize("bad_commands", ["pytest", "", {"cmd": "pytest"}, {}, 42, 0, True, False, None])
def test_non_array_verification_commands_raise_actionable_error(bad_commands):
    with pytest.raises(ValueError) as exc_info:
        normalize_task_spec(
            {"task_id": "t1", "title": "Task one", "target_agent": "a", "verification": {"commands": bad_commands}},
            project_id="p1",
            run_id="r1",
        )
    msg = str(exc_info.value)
    assert "verification.commands" in msg
    assert "array" in msg
    assert '["python -m pytest -q"]' in msg
    assert "[]" in msg


def test_top_level_criteria_non_goals_and_context_files_are_lifted_into_a_dict_objective():
    spec = norm(
        objective={"summary": "Do it", "context_files": ["b.py"]},
        acceptance_criteria=["works"], non_goals=["no UI"], context_files=["a.py", "b.py"],
        context_pack={"files": ["c.py"], "allowed_paths": ["src/**"]},
    )
    assert spec["objective"]["acceptance_criteria"] == ["works"]
    assert spec["objective"]["non_goals"] == ["no UI"]
    assert spec["objective"]["summary"] == "Do it\n\nContext files: a.py, b.py, c.py"
    assert spec["context_pack"] == {"allowed_paths": ["src/**"]}


def test_objective_fields_win_over_top_level_and_string_objective_lifts_too():
    spec = norm(objective={"summary": "Do it", "acceptance_criteria": ["inner"]}, acceptance_criteria=["outer"])
    assert spec["objective"]["acceptance_criteria"] == ["inner"]
    spec = norm(objective="Do it", acceptance_criteria=["works"], non_goals=["no UI"])
    assert spec["objective"] == {"summary": "Do it", "acceptance_criteria": ["works"], "non_goals": ["no UI"]}


def test_mcp_dispatch_tools_share_verification_and_scope_guidance():
    mcp = create_mcp_server(BrokerBrainClient())
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    submit_desc = tools["submit_task_dag"].description or ""
    single_desc = tools["dispatch_single_task"].description or ""
    for phrase in (
        "python -m pytest tests/test_example.py",
        "git diff --check",
        '["src/pkg/**", "tests/test_example.py"]',
        "separate commands in separate entries",
        "shell: true",
        "list_workers",
        "host_os",
        "virtualenv",
    ):
        assert phrase in submit_desc
        assert phrase in single_desc
    assert "host_os" in (tools["list_workers"].description or "")
    assert "shell" in (tools["list_workers"].description or "")


def test_mcp_dispatch_surfaces_broker_warnings_and_errors(monkeypatch):
    real_async_client = httpx.AsyncClient

    def run_with_response(status_code: int, payload: dict):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, json=payload)

        monkeypatch.setattr(
            "ma_brain.mcp_server.httpx.AsyncClient",
            lambda *args, **kwargs: real_async_client(*args, transport=httpx.MockTransport(handler), **kwargs),
        )
        mcp = create_mcp_server(BrokerBrainClient(broker_url="http://testserver"))
        submit = mcp._tool_manager.get_tool("submit_task_dag").fn
        single = mcp._tool_manager.get_tool("dispatch_single_task").fn
        return submit, single

    submit, single = run_with_response(
        200,
        {"task_ids": ["t1"], "queued_task_ids": ["t1"], "dag_valid": True, "warnings": ["scope.paths uses '**/*'"]},
    )
    task = {"task_id": "t1", "title": "Task one", "target_agent": "a", "objective": "Do work"}
    res_dag = asyncio.run(submit(project_id="p1", run_id="r1", tasks=[task]))
    res_single = asyncio.run(single(project_id="p1", run_id="r1", task_spec=task))
    assert res_dag["warnings"] == ["scope.paths uses '**/*'"]
    assert res_single["warnings"] == ["scope.paths uses '**/*'"]

    submit, single = run_with_response(400, {"detail": "verification.commands.0.cmd: Use one command per entry."})
    with pytest.raises(ToolError, match="Use one command per entry"):
        asyncio.run(submit(project_id="p1", run_id="r1", tasks=[task]))
    with pytest.raises(ToolError, match="Use one command per entry"):
        asyncio.run(single(project_id="p1", run_id="r1", task_spec=task))


@pytest.mark.parametrize("bad_commands", ["pytest", "", {"cmd": "pytest"}, {}, 42, 0, True, False, None])
def test_mcp_dispatch_rejects_non_array_verification_commands_before_broker_call(monkeypatch, bad_commands):
    real_async_client = httpx.AsyncClient
    requests_made: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests_made.append(request)
        return httpx.Response(200, json={"task_ids": ["t1"], "queued_task_ids": ["t1"], "dag_valid": True})

    monkeypatch.setattr(
        "ma_brain.mcp_server.httpx.AsyncClient",
        lambda *args, **kwargs: real_async_client(*args, transport=httpx.MockTransport(handler), **kwargs),
    )
    mcp = create_mcp_server(BrokerBrainClient(broker_url="http://testserver"))
    submit = mcp._tool_manager.get_tool("submit_task_dag").fn
    single = mcp._tool_manager.get_tool("dispatch_single_task").fn

    valid_task = {
        "task_id": "t0",
        "title": "Valid task",
        "target_agent": "a",
        "objective": "Do work",
        "verification": {"commands": ["python -m pytest -q"]},
    }
    bad_task = {
        "task_id": "t1",
        "title": "Bad task",
        "target_agent": "a",
        "objective": "Do work",
        "verification": {"commands": bad_commands},
    }

    with pytest.raises(ToolError) as dag_exc:
        asyncio.run(submit(project_id="p1", run_id="r1", tasks=[valid_task, bad_task]))
    with pytest.raises(ToolError) as single_exc:
        asyncio.run(single(project_id="p1", run_id="r1", task_spec=bad_task))

    for exc_info in (dag_exc, single_exc):
        msg = str(exc_info.value)
        assert "verification.commands" in msg
        assert "array" in msg
        assert '["python -m pytest -q"]' in msg
    assert requests_made == []
