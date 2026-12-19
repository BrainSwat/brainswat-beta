"""B111: decode executor summary files as UTF-8 and recover damaged summary text."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ma_worker.adapters import AgyCliOrSdkAdapter, ClaudeCodeCliAdapter, CodexCliAdapter, CustomCliAdapter
from ma_worker.adapters.base import (
    ExecutionHandle,
    ExecutionInvocation,
    has_damaged_summary_text,
    has_fresh_result,
)


FINAL_MESSAGE = "已完成修改并运行测试。"
DAMAGED_SUMMARY = (
    "??? B87 ???????Worker ??????????Studio ??? Harness ? Codex ??????????????????????????????????? "
    "node_diagnostics?F58 ???????Windows ????? pytest ???? 33 ?? 49 ??git diff --check ???Studio ?????? GBK ??"
)
DAMAGED_BLOCKERS = (
    "?????? Broker ?? http://127.0.0.1:8443?GET /api/health ?? ConnectError?",
    "???????? Codex CLI ?????????CreateRestrictedToken failed: 87?????????????",
)


@pytest.fixture(params=["codex", "agy", "claude", "custom"])
def execution(request, tmp_path):
    invocation = ExecutionInvocation(
        "task", 1, "lease", tmp_path, tmp_path / "prompt.md", tmp_path / "executor-summary.json", tmp_path,
    )
    state = {"session_id": "session", "summary_mtime": None}
    if request.param == "codex":
        adapter = CodexCliAdapter(model_hint="configured-model")
        state["last_message"] = FINAL_MESSAGE
    elif request.param == "agy":
        adapter = AgyCliOrSdkAdapter()
        state.update(final_message=FINAL_MESSAGE, last_line=FINAL_MESSAGE)
    elif request.param == "claude":
        adapter = ClaudeCodeCliAdapter()
        state.update(status="SUCCESS", result={"result": FINAL_MESSAGE})
    else:
        adapter = CustomCliAdapter("custom", command_template="example-cli")
        state["last_line"] = FINAL_MESSAGE
    return adapter, ExecutionHandle("execution", "worker", invocation, state)


def test_bom_preserves_structured_fields(execution):
    adapter, handle = execution
    payload = {
        "executor_status": "BLOCKED_NEEDS_DECISION",
        "summary": "需要决定下一步。",
        "review_findings": [{"severity": "INFO", "file": "a.py", "line_start": 3,
                             "message": "需要确认。", "suggestion": "核对输出。"}],
        "blockers": ["需要选择格式。"],
        "notes_for_orchestrator": "请确认。",
        "produced_artifacts": [{"path": "结果.json"}],
    }
    handle.invocation.output_summary_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8-sig")

    assert has_fresh_result(handle)
    output = asyncio.run(adapter.collect_summary(handle))
    assert output.session_id == "session"
    assert output.executor_status == payload["executor_status"]
    assert output.summary == payload["summary"]
    assert output.review_findings == payload["review_findings"]
    assert output.blockers == payload["blockers"]
    if not isinstance(adapter, CustomCliAdapter):
        assert output.notes_for_orchestrator == payload["notes_for_orchestrator"]
    if isinstance(adapter, AgyCliOrSdkAdapter):
        assert output.produced_artifacts == payload["produced_artifacts"]


@pytest.mark.parametrize(("contents", "reason"), [
    ('{"summary":"中文摘要"}'.encode("gbk"), "UnicodeDecodeError"),
    (b'["private summary text"]', "expected a JSON object"),
    (b'{"summary":"private summary text"', "JSONDecodeError"),
])
def test_invalid_summary_falls_back(execution, caplog, contents, reason):
    adapter, handle = execution
    handle.invocation.output_summary_path.write_bytes(contents)

    output = asyncio.run(adapter.collect_summary(handle))
    assert output.summary == FINAL_MESSAGE
    assert output.executor_status == "SUCCESS"
    assert caplog.messages == [f"Ignoring executor summary file ({reason})"]


def test_summary_read_error_falls_back(execution, monkeypatch, caplog):
    adapter, handle = execution
    handle.invocation.output_summary_path.touch()

    def fail_read(_path):
        raise PermissionError("private file path")

    monkeypatch.setattr(Path, "read_bytes", fail_read)
    assert asyncio.run(adapter.collect_summary(handle)).summary == FINAL_MESSAGE
    assert caplog.messages == ["Ignoring executor summary file (PermissionError)"]


@pytest.mark.parametrize("execution", ["codex", "agy", "claude"], indirect=True)
@pytest.mark.parametrize("file_contents", [None, b"\xff"], ids=["missing", "invalid-utf8"])
@pytest.mark.parametrize("fenced", [False, True], ids=["json", "fenced-json"])
def test_structured_final_message_fallback(execution, file_contents, fenced):
    adapter, handle = execution
    payload = {
        "executor_status": "BLOCKED_NEEDS_DECISION",
        "summary": FINAL_MESSAGE,
        "review_findings": [{"severity": "INFO", "file": "a.py", "line_start": 3,
                             "message": "Check output.", "suggestion": "Confirm format."}],
        "blockers": ["Choose an output format."],
        "notes_for_orchestrator": "The executor could not write the file.",
        "produced_artifacts": [{"path": "report.json"}],
    }
    message = json.dumps(payload, ensure_ascii=False)
    if fenced:
        message = f"```json\n{message}\n```"
    if isinstance(adapter, CodexCliAdapter):
        handle.backend_ref.update(final_message=message, last_message=message[:100])
    elif isinstance(adapter, AgyCliOrSdkAdapter):
        handle.backend_ref.update(final_message=message, last_line=message[:100])
    else:
        handle.backend_ref["result"]["result"] = message
    if file_contents is not None:
        handle.invocation.output_summary_path.write_bytes(file_contents)

    output = asyncio.run(adapter.collect_summary(handle))
    assert output.session_id == "session"
    for field, value in payload.items():
        assert getattr(output, field) == value


def test_damaged_summary_and_blockers(execution):
    adapter, handle = execution
    payload = {
        "executor_status": "BLOCKED_NEEDS_DECISION",
        "summary": DAMAGED_SUMMARY,
        "blockers": [*DAMAGED_BLOCKERS, "Which format?"],
        "notes_for_orchestrator": "Existing note.",
    }
    handle.invocation.output_summary_path.write_text(json.dumps(payload), encoding="utf-8")

    output = asyncio.run(adapter.collect_summary(handle))
    assert output.executor_status == payload["executor_status"]
    assert output.blockers == payload["blockers"]
    assert "lost non-ASCII text" in output.notes_for_orchestrator
    assert "blockers" in output.notes_for_orchestrator
    if isinstance(adapter, CustomCliAdapter):
        # Its last line is arbitrary stdout/stderr, with no distinct final-message event.
        assert output.summary == DAMAGED_SUMMARY
        assert "final message" not in output.notes_for_orchestrator
    else:
        assert output.summary == FINAL_MESSAGE
        assert output.notes_for_orchestrator.startswith("Existing note. ")
        assert "final message was used" in output.notes_for_orchestrator


@pytest.mark.parametrize("blockers", [[], *([blocker] for blocker in DAMAGED_BLOCKERS)])
def test_normal_summary_is_unchanged(execution, blockers):
    adapter, handle = execution
    summary = "The build passed. Could you confirm the next step?"
    handle.invocation.output_summary_path.write_text(
        json.dumps({"summary": summary, "blockers": blockers}), encoding="utf-8",
    )

    output = asyncio.run(adapter.collect_summary(handle))
    assert output.summary == summary
    assert output.blockers == blockers
    if blockers:
        assert "lost non-ASCII text in its blockers" in output.notes_for_orchestrator
    else:
        assert output.notes_for_orchestrator == ""


@pytest.mark.parametrize(("text", "damaged"), [
    (DAMAGED_SUMMARY, True),
    *((blocker, True) for blocker in DAMAGED_BLOCKERS),
    ("???\n\t 123", True),
    ("？？？", False),
    ("? ? ? ?", False),
    ("??", False),
    ("Is this really the expected result???", False),
    ("The check passed yesterday. Why??? The new run completed with the same configuration.", False),
    ("The build passed. Could you confirm the next step?", False),
    ("Who? What? When?", False),
    ("已完成修改。", False),
    ("", False),
])
def test_has_damaged_summary_text(text, damaged):
    assert has_damaged_summary_text(text) is damaged


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell")
def test_windows_powershell_pipeline_replaces_non_ascii(tmp_path):
    path = tmp_path / "powershell-pipeline.txt"
    python = sys.executable.replace("'", "''")
    destination = str(path).replace("'", "''")
    script = "from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
    command = f"'执行者摘要中的中文字符' | & '{python}' -c '{script}' '{destination}'"
    subprocess.run(["powershell.exe", "-NoProfile", "-Command", command], check=True, timeout=30)
    assert has_damaged_summary_text(path.read_bytes().decode("utf-8"))
