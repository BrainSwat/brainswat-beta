"""B94: "Activate Brain" on a card whose Brain was revoked, or whose role is executor, run in Node against a small Broker."""

from __future__ import annotations

import json
import re
import subprocess
import unittest

from tests.studio.test_inspector_rerender_state import JS_DIR, MINI_DOM_JS, STUDIO_JS_FILES
from tests.studio.test_theme_tokens import NODE_BIN

# What the page talks to: the Broker's Brain rows with its rule that a revoked ID stays revoked, the diagnostic the
# activation starts, and the canvas save. Timers run only when a test says so.
FAKE_BROKER_JS = """
const broker = { brains: [], diag: "RUNNING", listFails: false, activateFails: false, requests: [], activated: [], saved: null };
const toasts = [], questions = [], timers = { interval: null, timeout: null };
let answer = true;
const reply = (status, body) => ({ ok: status < 400, status, json: async () => body });
async function fetch(url, options = {}) {
  broker.requests.push(`${options.method || "GET"} ${url}`);
  if (url === "/api/live/brains") {
    return broker.listFails ? reply(503, { detail: "list unavailable" }) : reply(200, { brains: JSON.parse(JSON.stringify(broker.brains)) });
  }
  const activate = url.match(/^\\/api\\/live\\/brains\\/([^/]+)\\/activate$/);
  if (activate) {
    if (broker.activateFails) return reply(500, { detail: "activation refused" });
    const row = broker.brains.find((b) => b.brain_id === activate[1]);
    if (row?.revoked_at) return reply(409, { detail: `Brain '${activate[1]}' was revoked; activate it under a new Brain ID` });
    if (!row) broker.brains.push({ brain_id: activate[1], revoked_at: null });
    broker.activated.push(activate[1]);
    return reply(200, { diag_id: "d1", kind: "provision_brain", status: "PENDING", brain_created: !row });
  }
  if (url === "/api/live/diagnostics/d1") return reply(200, { diag_id: "d1", kind: "provision_brain", status: broker.diag });
  if (url === "/api/state") {
    broker.saved = JSON.parse(options.body);
    return reply(200, { _computed: { revision: broker.saved.base_revision + 1 } });
  }
  throw new Error(`unexpected request ${url}`);
}
"""

PAGE_JS = """
renderTopbar = renderBuildToolbar = renderInventory = renderCanvas = () => {};
showToast = (message, kind) => toasts.push([kind, message]);
appState.studioMode = "build";
appState.live.connected = true;
appState.live.projectId = "p1";
appState.nodeHub.nodes = [{ node_id: "n1", node_status: "ONLINE", executors: [], configured_executors: [] }];
/** Put one Agent card (plus others in the inventory) on a canvas with a project, and select it. */
function show(card, others = []) {
  const agent = { kind: "agent", name: "Lead", role: "brain", provider: { type: "claude_code" }, connector: { type: "local" }, base_prompt: "", ...card };
  appState.data = {
    _computed: { revision: 1, default_agent_prompts: { executor: { "*": "EXECUTOR PRESET" }, brain: { "*": "BRAIN PRESET" } } },
    active_canvas_id: "c1",
    inventory: { agents: [agent, ...others], projects: [{ id: "dir-p1", kind: "project", name: "P", project_id: "p1" }], envs: [] },
    canvases: [{ id: "c1", name: "c", edges: [], cards: [{ entity_id: agent.id, kind: "agent" }, { entity_id: "dir-p1", kind: "project" }] }],
  };
  Object.assign(broker, { requests: [], activated: [], saved: null });
  toasts.length = questions.length = 0;
  appState.selection = { type: "card", id: agent.id };
  renderInspector();
  return agent;
}
const clickActivate = () => document.getElementById("btn-activate-brain").emit("click");
const poll = async (status) => { broker.diag = status; await timers.interval(); };
const save = async () => { const run = timers.timeout; timers.timeout = null; await run?.(); };
const savedAgent = () => broker.saved?.inventory.agents[0];
const note = () => document.getElementById("inspector-body").innerHTML.match(/<div id="brain-new-id-note"[^>]*>([^<]*)</)?.[1] ?? null;
"""


def _run_page(body_js: str) -> dict:
    files = [*STUDIO_JS_FILES, str(JS_DIR / "infra.js")]
    script = f"""
const fs = require("fs"), vm = require("vm");
{MINI_DOM_JS}
{FAKE_BROKER_JS}
const {{ document }} = createDom();
const ctx = {{
  document, fetch, broker, toasts, questions, timers,
  window: {{ location: {{ origin: "http://studio" }} }},
  confirm: (text) => {{ questions.push(text); return answer; }}, setAnswer: (value) => {{ answer = value; }},
  CSS: {{ escape: (s) => String(s) }}, Date, Math, Map, Set, Number, Array, JSON,
  setInterval: (fn) => {{ timers.interval = fn; return 1; }}, clearInterval: () => {{}},
  setTimeout: (fn) => {{ timers.timeout = fn; return 1; }}, clearTimeout: () => {{ timers.timeout = null; }},
  refreshNodeHubData: async () => {{}}, renderDiagnosticResultCard: () => "",
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext({json.dumps(f"(async () => {{{PAGE_JS}{body_js}}})()")}, ctx)
  .then((out) => process.stdout.write(JSON.stringify(out)), (err) => {{ console.error(err); process.exit(1); }});
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class BrainReactivateUiTests(unittest.TestCase):
    def test_revoked_brain_continues_under_a_free_id_with_a_lasting_note(self) -> None:
        res = _run_page(
            """
// The page has not heard of the revocation: appState.live.brains is empty.
broker.brains = [{ brain_id: "lead", revoked_at: "2026-12-01" }, { brain_id: "lead-2", revoked_at: null }, { brain_id: "lead-3", revoked_at: "2026-12-02" }];
const agent = show({ id: "lead" }, [{ id: "lead-4", kind: "agent" }, { id: "other", kind: "agent", brain_id: "lead-5" }]);
await clickActivate();
const out = { activated: [...broker.activated], brainId: agent.brain_id };
await save();
out.saved = savedAgent().brain_id;
await poll("RUNNING");
out.polledNote = note();
out.beforeAdvanced = document.getElementById("inspector-body").innerHTML.split("inspector-advanced-config")[0].includes("brain-new-id-note");
await poll("FAILED");
setLang("en", { persist: false });
renderInspector();
out.enNote = note();
// The failed attempt kept its identity: trying again does not make another one.
await clickActivate();
out.again = broker.activated;
return out;
""",
        )
        self.assertEqual(res["activated"], ["lead-6"])
        self.assertEqual((res["brainId"], res["saved"]), ("lead-6", "lead-6"))
        self.assertEqual(res["again"], ["lead-6", "lead-6"])
        self.assertTrue(res["beforeAdvanced"], "the note must be readable without opening the advanced settings")
        for text in ("新 ID lead-6", "「允许自改」", "「允许自批准」", "默认关闭", "批次和对话不会自动转过来"):
            self.assertIn(text, res["polledNote"])
        for text in ("new ID lead-6", "Allow self-edit", "Allow self-approve", "both are off", "Runs and conversations of lead do not move"):
            self.assertIn(text, res["enNote"])

    def test_new_id_of_a_32_character_card_stays_valid(self) -> None:
        res = _run_page(
            """
const id = "Agent." + "x".repeat(26), stem = id.toLowerCase().replace(".", "-");
broker.brains = [{ brain_id: stem, revoked_at: "2026-12-01" }];
for (let n = 2; n < 10; n += 1) broker.brains.push({ brain_id: `${stem.slice(0, 30)}-${n}`, revoked_at: "2026-12-01" });
show({ id });
await clickActivate();
return { id: broker.activated[0] };
""",
        )
        self.assertEqual(res["id"], "agent-" + "x" * 23 + "-10")
        self.assertRegex(res["id"], re.compile(r"\A[a-z0-9][a-z0-9_-]{1,31}\Z"))

    def test_first_activation_and_active_brain_keep_the_id_without_note_or_question(self) -> None:
        res = _run_page(
            """
const out = {};
for (const [name, rows] of [["first", []], ["active", [{ brain_id: "lead", revoked_at: null }]]]) {
  broker.brains = rows;
  const agent = show({ id: "lead", role: "auto" });
  await clickActivate();
  await poll("PASSED");
  out[name] = { activated: broker.activated, brainId: savedAgent().brain_id, role: agent.role, note: note(), questions: questions.length };
}
return out;
""",
        )
        expected = {"activated": ["lead"], "brainId": "lead", "role": "brain", "note": None, "questions": 0}
        self.assertEqual(res, {"first": expected, "active": expected})

    def test_failed_list_or_activation_request_changes_nothing(self) -> None:
        res = _run_page(
            """
const out = {};
broker.brains = [{ brain_id: "lead", revoked_at: "2026-12-01" }];
for (const failure of ["listFails", "activateFails"]) {
  broker[failure] = true;
  const agent = show({ id: "lead" });
  await clickActivate();
  out[failure] = { posts: broker.requests.filter((r) => r.startsWith("POST")).length, brainId: agent.brain_id ?? null, note: note(), toasts: [...toasts] };
  broker[failure] = false;
}
return out;
""",
        )
        self.assertEqual(res["listFails"], {"posts": 0, "brainId": None, "note": None, "toasts": [["error", "激活Brain失败：list unavailable"]]})
        self.assertEqual(res["activateFails"], {"posts": 1, "brainId": None, "note": None, "toasts": [["error", "激活Brain失败：activation refused"]]})

    def test_executor_card_becomes_a_brain_only_when_confirmed_and_passed(self) -> None:
        res = _run_page(
            """
const out = {};
for (const [name, yes, status] of [["declined", false], ["passed", true, "PASSED"], ["failed", true, "FAILED"]]) {
  broker.brains = [];
  setAnswer(yes);
  const agent = show({ id: "lead", role: "worker", base_prompt: "EXECUTOR PRESET" });
  await clickActivate();
  const roleBeforeResult = agent.role;
  if (status) await poll(status);
  out[name] = { requests: broker.requests.length > 0, questions: questions.length, roleBeforeResult, role: agent.role, prompt: agent.base_prompt, brainId: agent.brain_id ?? null, savedRole: savedAgent()?.role ?? null };
}
return out;
""",
        )
        unchanged = {"questions": 1, "roleBeforeResult": "worker", "role": "worker", "prompt": "EXECUTOR PRESET", "savedRole": None}
        self.assertEqual(res["declined"], {**unchanged, "requests": False, "brainId": None})
        self.assertEqual(res["failed"], {**unchanged, "requests": True, "brainId": "lead"})
        self.assertEqual(res["passed"], {**unchanged, "requests": True, "brainId": "lead", "role": "brain", "prompt": "", "savedRole": "brain"})


if __name__ == "__main__":
    unittest.main()
