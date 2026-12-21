"""F64: the file viewer. File content reaches Studio's page only as escaped text; everything else is in a frame or a media tag."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import ma_studio
from ma_core.file_preview import KINDS, PAGE_MODES
from tests.studio.test_theme_tokens import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "markdown.js", "file-viewer.js", "integrations.js", "github-panel.js", "office-panel.js", "notify-panel.js")]


def _run(expression: str):
    script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelector: () => null }},
  localStorage: {{ getItem: () => "en", setItem: () => {{}} }}, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(FILES)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
process.stdout.write(JSON.stringify(vm.runInContext({json.dumps(expression)}, ctx)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_viewer_and_server_agree_on_kinds_and_page_modes():
    suffixes = {kind: " ".join(types) for kind, (_, types) in KINDS.items()}
    shown = _run("FILE_KIND_SUFFIXES")
    assert {kind: set(text.split()) for kind, text in shown.items()} == {kind: set(text.split()) for kind, text in suffixes.items()}
    assert set(_run("FILE_PAGE_MODES")) == set(PAGE_MODES)
    assert _run("fileKindOf('a.b/Makefile') + fileKindOf('X.PNG')") == "otherimage"


def test_a_page_is_framed_without_an_origin_in_every_mode():
    html = _run("""FILE_PAGE_MODES.map((mode) => fileContentHtml({ projectId: "p", taskId: "t", attemptNo: 2, path: "a&b.html" },
      "after", { kind: "page", size: 1 }, mode))""")
    assert all("sandbox=" in item and "allow-same-origin" not in item for item in html)
    assert 'sandbox=""' in html[1] and "mode=static" in html[1]
    assert "attempt_no=2" in html[0] and "path=a%26b.html" in html[0]


def test_text_and_names_are_escaped_and_markdown_loads_only_project_pictures():
    source = '{ projectId: "p", ref: "main", path: "docs/<b>.md" }'
    text = "![in](../img/a%20b.png) ![up](../../../x.png) ![out](https://x.example/y.png) <img src=x onerror=1>"
    html = _run(f'fileContentHtml({source}, "after", {{ kind: "markdown", text: {json.dumps(text)} }}, "offline")')
    assert html.count("<img") == 1 and "path=img%2Fa+b.png" in html and "ref=main" in html
    assert 'href="https://x.example/y.png"' in html and "&lt;img src=x" in html
    assert "<b>" not in _run(f'fileViewerHtml({{ source: {source}, side: "after", mode: "offline", info: {{ kind: "text", text: "<b>", size: 3 }}, list: [] }})')
    assert "<img" not in _run(f"renderMarkdown({json.dumps(text)})")  # a Brain's reply still loads nothing


def test_a_changed_picture_is_compared_and_a_new_or_deleted_file_has_one_side():
    view = """(status) => fileViewerHtml({ source: { projectId: "p", taskId: "t", attemptNo: 1, path: "n.png", oldPath: "o.png", status },
      side: fileSides({ taskId: "t", status }).length === 2 ? "both" : fileSides({ taskId: "t", status })[0], mode: "offline",
      info: { kind: "image", size: 2048 }, list: [] })"""
    renamed, added, deleted = _run(f"['R', 'A', 'D'].map({view})")
    assert renamed.count("<img") == 2 and "side=before&amp;path=o.png" in renamed and "side=after&amp;path=n.png" in renamed
    assert added.count("<img") == 1 and "side=after" in added and "data-fv-side" not in added
    assert deleted.count("<img") == 1 and "side=before" in deleted


def test_a_runs_outputs_line_shows_a_few_and_counts_the_rest():
    files = [{"path": f"d/{n}.png", "kind": "image", "title": "T"} for n in range(8)]
    html = _run(f"runOutputsHtml('run-1', {json.dumps({'files': files, 'total': 8})})")
    assert html.count("data-run-output=") == 7 and "2 more" in html
    assert _run("runOutputsHtml('run-1', { files: [], total: 0 })") == ""


def test_only_whole_known_names_in_a_text_become_links():
    parts = _run("""[
      splitMentions("看chart.png，和 docs/a/chart.png。不是 other/chart.png、chart.png.bak 或 t-1-x；t-1 完成", ["chart.png", "docs/a/chart.png", "t-1"]),
      splitMentions("git show t-1", ["t-1"], true), splitMentions("t-1", ["t-1"], true), splitMentions("a+b", []),
    ]""")
    assert [part["name"] for part in parts[0] if isinstance(part, dict)] == ["chart.png", "docs/a/chart.png", "t-1"]
    assert parts[1:] == [["git show t-1"], [{"name": "t-1"}], ["a+b"]]


def test_an_office_file_shows_its_pdf_only_when_one_was_made():
    html = _run("""[{ converted: true }, { converted: false }, { converted: false, reason: "not_converted" }].map((info) =>
      fileContentHtml({ projectId: "p", path: "a.docx" }, "after", { kind: "office", size: 1, ...info }, "offline"))""")
    assert "/api/live/files/office?" in html[0]
    assert "<iframe" not in html[1] and "data-fv-integrations" in html[1]
    assert "<iframe" not in html[2] and "could not be converted" in html[2]


def test_the_office_window_follows_the_install_and_every_failure_has_its_own_words():
    def body(state: str, enabled: bool = True, **install) -> str:
        status = {"state": state, "reason": install.pop("reason", None), "message": "<x>", "install": {"download_bytes": 5, "folder": "/d", **install}}
        return _run(f"officePanelHtml({json.dumps({'item': {'id': 'libreoffice', 'enabled': enabled, 'status': status}, 'error': ''})})")

    assert 'data-office-action="install"' in body("not_connected")
    assert "data-office-action" not in body("not_connected", enabled=False)
    assert "Downloading 42%" in body("connecting", step="download", percent=42)
    ready = body("connected", own_copy=True, version="1.2", chinese_font=False, no_network=True)
    assert "LibreOffice 1.2" in ready and "no Chinese font" in ready and 'data-office-action="remove"' in ready
    assert "&lt;x&gt;" in body("error", reason="failed")
    source = (Path(ma_studio.__file__).resolve().parents[1] / "ma_core" / "office_preview.py").read_text(encoding="utf-8")
    codes = set(re.findall(r'OfficeError\(\s*"(\w+)"', source)) - {"busy", "not_connected"}  # those two never end an install
    for lang in ("zh", "en"):
        assert not [code for code in sorted(codes) if not _run(f"I18N_MESSAGES.{lang}")[f"libreoffice.reason.{code}"]]


def test_phone_notify_window_asks_for_an_address_and_never_shows_a_saved_one():
    def panel(status, **state):
        item = {"id": "phone_notify", "enabled": True, "status": status}
        return _run(f"notifyPanelHtml({json.dumps({'item': item, 'error': '', 'provider': 'feishu', **state})})")

    form = panel({"state": "not_connected"})
    assert 'type="password"' in form and 'name="secret"' in form
    assert 'name="secret"' not in panel({"state": "not_connected"}, provider="wecom")
    failed = panel({"state": "error", "provider": "wecom", "reason": "not_delivered", "message": "HTTP 404"})
    assert "HTTP 404" in failed and "<input" not in failed and 'data-notify-action="test"' in failed
