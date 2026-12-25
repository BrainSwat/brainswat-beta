"""A scripted ACP agent for tests: newline-delimited JSON-RPC on stdio, driven by a scenario.

`MOCK_ACP_SCENARIO` is a JSON object (all keys optional) and `MOCK_ACP_LOG` a file that receives every message the
client sent, one JSON object per line. Its answers are those of the recorded OpenCode session in
`fixtures/acp-opencode-session.jsonl`, with the recording's `/workspace` replaced by the session's cwd.

Scenario keys:
  noise             print a log line on stdout and one on stderr before answering `initialize`
  silent            never answer `initialize`
  auth_required     answer `session/new` with the "authentication required" error
  exit_on_new       exit with this code when `session/new` arrives
  no_model_option   leave the `model` option out of the `session/new` answer
  efforts           {model: [effort levels]}: offer an `effort` option (plus "default") for these models only
  refuse_effort     answer a change of the effort with an error
  capabilities      replace the advertised `agentCapabilities`
  resume_error      answer `session/resume` with an error
  write             {relative path: text} written into the cwd during the prompt (the agent's own edit)
  requests          agent-to-client requests sent during the prompt: [{"method", "params"}]; answers are logged
  exit_mid_turn     exit with this code after the first update of the prompt
  wait_for_cancel   announce a tool call, then hold the prompt open until `session/cancel` arrives
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SCENARIO = json.loads(os.environ.get("MOCK_ACP_SCENARIO") or "{}")
LOG = os.environ.get("MOCK_ACP_LOG")
RECORDING = Path(__file__).parent / "fixtures" / "acp-opencode-session.jsonl"


def recorded() -> tuple[dict[int, dict], list[dict]]:
    """The recorded answers by request id, and the recorded `session/update` notifications."""
    cwd = json.dumps(os.getcwd())[1:-1]
    answers, updates = {}, []
    for raw in RECORDING.read_text(encoding="utf-8").splitlines():
        entry = json.loads(raw)
        if entry["dir"] != "in":
            continue
        message = json.loads(entry["line"].replace("/workspace", cwd))
        if "method" in message:
            updates.append(message)
        else:
            answers[message["id"]] = message["result"]
    return answers, updates


def send(message: dict) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    sys.stdout.flush()


def receive() -> dict | None:
    line = sys.stdin.readline()
    if not line:
        return None
    message = json.loads(line)
    if LOG:
        with open(LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps(message) + "\n")
    return message


def prompt(request: dict, answers: dict[int, dict], updates: list[dict]) -> None:
    session_id = request["params"]["sessionId"]
    for update in updates:
        update["params"]["sessionId"] = session_id
    send(updates[0])
    if "exit_mid_turn" in SCENARIO:
        print("fatal: provider connection lost", file=sys.stderr, flush=True)
        sys.exit(SCENARIO["exit_mid_turn"])
    for index, ask in enumerate(SCENARIO.get("requests", [])):
        send({"id": f"agent-{index}", "method": ask["method"], "params": {"sessionId": session_id, **ask["params"]}})
        while (answer := receive()) is not None and answer.get("id") != f"agent-{index}":
            pass
    if SCENARIO.get("wait_for_cancel"):
        send(next(u for u in updates if u["params"]["update"].get("status") == "in_progress"))
        while (message := receive()) is not None:
            if message.get("method") == "session/cancel":
                send({"id": request["id"], "result": {"stopReason": "cancelled"}})
                return
        sys.exit(0)
    for relative, text in SCENARIO.get("write", {}).items():
        Path(relative).write_text(text, encoding="utf-8")
    for update in updates[1:]:
        send(update)
    send({"id": request["id"], "result": answers[3]})


def options(answers: dict[int, dict], chosen: dict[str, str]) -> list[dict]:
    """The recorded session options, with the chosen model and, as in OpenCode, the effort levels of that model."""
    result = json.loads(json.dumps(answers[2]["configOptions"]))
    model = next(o for o in result if o.get("category") == "model")
    model["currentValue"] = chosen.setdefault("model", model["currentValue"])
    if "efforts" in SCENARIO:
        result = [o for o in result if o.get("category") != "thought_level"]
        if levels := SCENARIO["efforts"].get(model["currentValue"]):
            result.append({
                "id": "effort", "name": "Effort", "category": "thought_level", "type": "select",
                "currentValue": chosen.get("effort", "default"),
                "options": [{"value": level, "name": level} for level in (*levels, "default")],
            })
    return result


def main() -> None:
    answers, updates = recorded()
    sessions = 0
    chosen: dict[str, str] = {}
    while (message := receive()) is not None:
        method, request_id = message.get("method"), message.get("id")
        if request_id is None:
            continue
        if method == "initialize":
            if SCENARIO.get("noise"):
                print("INFO service=acp starting", flush=True)
                print("warning: config file not found", file=sys.stderr, flush=True)
            if SCENARIO.get("silent"):
                continue
            result = dict(answers[1])
            if "capabilities" in SCENARIO:
                result["agentCapabilities"] = SCENARIO["capabilities"]
            send({"id": request_id, "result": result})
        elif method == "session/new":
            if SCENARIO.get("auth_required"):
                send({"id": request_id, "error": {"code": -32000, "message": "Authentication required"}})
                continue
            if "exit_on_new" in SCENARIO:
                sys.exit(SCENARIO["exit_on_new"])
            sessions += 1
            result = {**answers[2], "sessionId": f"mock-session-{sessions}", "configOptions": options(answers, chosen)}
            if SCENARIO.get("no_model_option"):
                result["configOptions"] = [o for o in result["configOptions"] if o.get("category") != "model"]
            send({"id": request_id, "result": result})
        elif method == "session/resume":
            if SCENARIO.get("resume_error"):
                send({"id": request_id, "error": {"code": -32002, "message": "Resource not found"}})
            else:
                send({"id": request_id, "result": {"configOptions": options(answers, chosen)} if "efforts" in SCENARIO else {}})
        elif method == "session/close":
            send({"id": request_id, "result": {}})
        elif method == "session/set_config_option":
            option, value = message["params"]["configId"], message["params"]["value"]
            if option == "effort" and SCENARIO.get("refuse_effort"):
                send({"id": request_id, "error": {"code": -32602, "message": "Invalid params: effort not found"}})
                continue
            if option == "model":
                chosen.pop("effort", None)
            chosen[option] = value
            send({"id": request_id, "result": {"configOptions": options(answers, chosen)}})
        elif method == "session/prompt":
            prompt(message, answers, updates)
        else:
            send({"id": request_id, "error": {"code": -32601, "message": "Method not found"}})


if __name__ == "__main__":
    main()
