"""F64: Studio shows a project's files. What an agent wrote never runs as a Studio page."""

from __future__ import annotations

import base64
import os

import pytest

from ma_core import integrations
from ma_core.file_preview import inline_page, page_headers
from ma_core.office_preview import OfficeError
from test_live_task_diff import INTEGRATION, anyio_backend, commit, diff_setup, git, report  # noqa: F401  (fixtures)

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
RAW, INFO, PAGE, TREE = (f"/api/live/files/{name}" for name in ("raw", "info", "page", "tree"))


def _task(**params):
    return {"project_id": "demo", "task_id": "task-1", **params}


@pytest.mark.anyio
@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
async def test_before_and_after_are_the_diffs_two_versions_even_after_a_rename(diff_setup):
    app, client, get, work, _, claim = diff_setup
    (work / "旧 图.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>\n" * 5, encoding="utf-8")
    base = commit(work, "start")
    (work / "旧 图.svg").rename(work / "new.svg")
    (work / "pic.png").write_bytes(PNG)
    head = commit(work, "change")
    report(app, work, claim, base_commit=base, head_commit=head)

    diff = (await get("/api/live/tasks/task-1/diff", params=_task())).json()
    renamed = next(item for item in diff["files"] if item["path"] == "new.svg")
    before = await get(RAW, params=_task(side="before", path=renamed["old_path"]))
    after = await get(RAW, params=_task(path="new.svg"))
    assert before.status_code == after.status_code == 200 and before.content == after.content
    assert after.headers["content-type"] == "image/svg+xml"
    assert after.headers["content-security-policy"].startswith("sandbox; default-src 'none'")  # opened in its own tab
    assert after.headers["x-content-type-options"] == "nosniff"
    assert (await get(RAW, params=_task(side="before", path="pic.png"))).status_code == 404
    saved = await get(RAW, params=_task(side="before", path=renamed["old_path"], download="true"))
    assert saved.headers["content-type"] == "application/octet-stream"
    assert saved.headers["content-disposition"] == "attachment; filename*=UTF-8''%E6%97%A7%20%E5%9B%BE.svg"
    # Same gate as every /api/live route.
    assert (await client.get(RAW, params=_task(path="pic.png"))).status_code == 401


@pytest.mark.anyio
async def test_paths_cannot_leave_the_commit_and_only_listed_types_are_served_inline(diff_setup):
    app, _, get, work, _, claim = diff_setup
    odd = ["-x.png"] + ([":(glob)y.png"] if os.name != "nt" else [])  # Windows has no file names with a colon
    for name, data in {"page.html": b"<b>x</b>", "run.js": b"1", "clip.mp4": b"0123456789", **dict.fromkeys(odd, PNG)}.items():
        (work / name).write_bytes(data)
    commit(work, "files")
    (work / "target").write_bytes(b"/etc/passwd")  # the link goes straight into git: making one on Windows needs a privilege
    git(work, "update-index", "--add", "--cacheinfo", f"120000,{git(work, 'hash-object', '-w', 'target')},link.png")
    git(work, "commit", "-q", "-m", "link")
    report(app, work, claim, head_commit=git(work, "rev-parse", "HEAD"))

    for name in ("../config", "/etc/passwd", "a/../../config", "", "page.html/", "nope.png"):
        assert (await get(RAW, params=_task(path=name))).status_code == 404, name
    for name in odd:
        assert (await get(RAW, params=_task(path=name))).content == PNG
    for name in ("page.html", "run.js", "link.png"):  # never as a document or script; a link is not followed
        answer = await get(RAW, params=_task(path=name))
        assert (answer.headers["content-type"], answer.headers["content-disposition"][:10]) == ("application/octet-stream", "attachment")
    assert answer.content == b"/etc/passwd"
    assert (await get(INFO, params=_task(path="link.png"))).json()["kind"] == "symlink"
    assert (await get(RAW, params={"project_id": "other", "path": "page.html"})).status_code == 404

    url = str(app.state.operator_token)
    part = await get(RAW, params=_task(path="clip.mp4"), headers={"Authorization": f"Bearer {url}", "Range": "bytes=2-4"})
    assert (part.status_code, part.content, part.headers["content-range"]) == (206, b"234", "bytes 2-4/10")
    tail = await get(RAW, params=_task(path="clip.mp4"), headers={"Authorization": f"Bearer {url}", "Range": "bytes=-3"})
    assert tail.content == b"789"
    past = await get(RAW, params=_task(path="clip.mp4"), headers={"Authorization": f"Bearer {url}", "Range": "bytes=10-"})
    assert past.status_code == 416


@pytest.mark.anyio
async def test_files_too_large_to_show_are_only_downloaded(diff_setup, monkeypatch):
    from ma_core import file_preview

    app, _, get, work, _, claim = diff_setup
    (work / "pic.png").write_bytes(PNG)
    (work / "big.bin").write_text("version https://git-lfs.github.com/spec/v1\noid sha256:1\n", encoding="utf-8")
    report(app, work, claim, head_commit=commit(work, "files"))
    monkeypatch.setattr(file_preview, "size_limit", lambda path: 60)
    assert (await get(INFO, params=_task(path="pic.png"))).json()["too_large"] is True
    assert (await get(RAW, params=_task(path="pic.png"))).status_code == 413
    assert (await get(RAW, params=_task(path="pic.png", download="true"))).content == PNG
    assert (await get(INFO, params=_task(path="big.bin"))).json()["kind"] == "lfs"


@pytest.mark.anyio
async def test_project_files_on_the_integration_branch_and_main(diff_setup):
    app, _, get, work, _, _ = diff_setup
    (work / "docs").mkdir()
    (work / "docs" / "note.md").write_text("# 笔记\n", encoding="utf-8")
    commit(work, "docs")
    git(work, "push", "origin", f"HEAD:refs/heads/{INTEGRATION}")
    root = (await get(TREE, params={"project_id": "demo"})).json()
    assert root["branch"] == INTEGRATION and root["entries"][0] == {"name": "docs", "type": "folder", "size": 0}
    inner = (await get(TREE, params={"project_id": "demo", "folder": "docs"})).json()
    assert [(item["name"], item["kind"]) for item in inner["entries"]] == [("note.md", "markdown")]
    info = (await get(INFO, params={"project_id": "demo", "path": "docs/note.md"})).json()
    assert info["text"] == "# 笔记\n"
    on_main = (await get(TREE, params={"project_id": "demo", "ref": "main"})).json()
    assert on_main["branch"] == "main" and "docs" not in [item["name"] for item in on_main["entries"]]
    assert (await get(TREE, params={"project_id": "demo", "folder": "../x"})).status_code == 404


@pytest.mark.anyio
async def test_a_runs_outputs_list_what_can_be_looked_at(diff_setup):
    app, _, get, work, _, claim = diff_setup
    changes = [{"path": path, "change_type": kind, "additions": 1, "deletions": 0}
               for path, kind in (("a.md", "A"), ("b.py", "A"), ("gone.png", "D"), ("c.png", "M"))]
    report(app, work, claim, changed_files=changes)
    run_id = app.state.storage.query_one("SELECT run_id FROM tasks WHERE task_id = 'task-1'")["run_id"]
    answer = (await get("/api/live/files/outputs", params={"project_id": "demo", "run_id": run_id})).json()
    assert [(item["path"], item["kind"]) for item in answer["files"]] == [("c.png", "image"), ("a.md", "markdown")]
    assert not answer["files"][0]["merged"]  # a name in the conversation opens the task's version until it is merged


@pytest.mark.anyio
async def test_a_page_is_shown_only_in_a_frame_and_its_rules_follow_the_mode(diff_setup):
    app, _, get, work, _, claim = diff_setup
    (work / "page.html").write_text("<img src=pic.png><script src='https://cdn.example/x.js'></script>", encoding="utf-8")
    (work / "pic.png").write_bytes(PNG)
    report(app, work, claim, head_commit=commit(work, "page"))
    page = await get(PAGE, params=_task(path="page.html"))
    assert "data:image/png;base64," in page.text and page.headers["content-security-policy"] == page_headers("offline")["Content-Security-Policy"]
    info = (await get(INFO, params=_task(path="page.html"))).json()
    assert (info["external"], info["missing"]) == (True, [])
    tab = {"Authorization": f"Bearer {app.state.operator_token}", "Sec-Fetch-Dest": "document"}
    assert (await get(PAGE, params=_task(path="page.html"), headers=tab)).status_code == 403
    # The page around the frame is what stops the frame from leaving for another address.
    assert "frame-src 'self'" in (await get("/index.html")).headers["content-security-policy"]


@pytest.mark.anyio
async def test_a_page_cannot_load_itself_again_with_the_network_on(diff_setup, monkeypatch):
    app, client, get, work, _, _ = diff_setup
    (work / "index.html").write_text("<p>hi</p>", encoding="utf-8")
    commit(work, "page")
    git(work, "push", "origin", f"HEAD:refs/heads/{INTEGRATION}")
    token = {"Authorization": f"Bearer {app.state.operator_token}", "Sec-Fetch-Dest": "iframe"}

    async def status(**headers):
        params = {"project_id": "demo", "path": "index.html", "mode": "online"}
        return (await client.get(PAGE, params=params, headers={**token, **headers})).status_code

    assert await status(**{"Sec-Fetch-Site": "same-origin"}) == 200  # Studio's own page
    assert await status(**{"Sec-Fetch-Site": "cross-site"}) == 403  # the sandboxed page itself


def test_page_rules_never_give_the_page_an_origin_and_only_online_reaches_out():
    rules = {mode: page_headers(mode)["Content-Security-Policy"] for mode in ("static", "offline", "online")}
    assert all("allow-same-origin" not in rule and rule.startswith("sandbox") for rule in rules.values())
    assert "allow-scripts" not in rules["static"] and "allow-scripts" in rules["offline"]
    assert "https:" not in rules["static"] + rules["offline"] and "'self'" not in rules["online"].replace("frame-ancestors 'self'", "")
    assert "http:" not in rules["online"]  # not a service on this machine or the local network


def test_a_page_carries_its_own_files_and_says_what_is_missing():
    files = {
        "site/css/a.css": b'@import "b.css"; body{background:url(../img/p.png)} i{background:url("#x")}',
        "site/css/b.css": b'@import "a.css"; p{color:red}',  # a loop
        "site/img/p.png": PNG, "site/app.js": b"go()",
    }
    source = (b'<!doctype html>\n<link rel="stylesheet" href="css/a.css"><link rel=preconnect href="https://x.example">'
              b'<style>u{background:url(img/p.png)}</style>\n<script>if (a < b) { x("<img src=q.png>") }</script>'
              b'<img alt="a &amp; b" src="/img/p.png?v=1" srcset="img/p.png 2x, gone.png 3x"><script src=app.js defer></script>'
              b'<a href="other.html">kept</a><img src="../../../etc/passwd">')
    page = inline_page(source, "site/index.html", files.get)
    png = "data:image/png;base64," + base64.b64encode(PNG).decode()
    assert page.html.count(png) == 3 and f'alt="a &amp; b" src="{png}"' in page.html
    assert '<script>if (a < b) { x("<img src=q.png>") }</script>' in page.html and '<a href="other.html">kept</a>' in page.html
    assert f'<script src="data:text/javascript;base64,{base64.b64encode(b"go()").decode()}" defer></script>' in page.html
    sheet = base64.b64decode(page.html.split("data:text/css;base64,")[1].split('"')[0]).decode()
    assert png in sheet and 'url("#x")' in sheet
    assert page.missing == ["gone.png", "../../../etc/passwd"] and page.external is False


@pytest.mark.anyio
async def test_an_office_document_is_shown_as_the_pdf_an_integration_makes(diff_setup, monkeypatch, tmp_path):
    app, _, get, work, _, _ = diff_setup
    (work / "plan.docx").write_bytes(b"PK doc")
    commit(work, "doc")
    git(work, "push", "origin", f"HEAD:refs/heads/{INTEGRATION}")
    file = {"project_id": "demo", "path": "plan.docx"}
    assert (await get(INFO, params=file)).json()["converted"] is False  # nothing is installed
    assert (await get("/api/live/files/office", params=file)).status_code == 409
    assert (await get(RAW, params=file)).headers["content-disposition"].startswith("attachment")

    pdf = tmp_path / "made.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    given = []
    monkeypatch.setattr(integrations, "document_preview", lambda config, data, suffix: given.append((data, suffix)) or pdf)
    assert (await get(INFO, params=file)).json()["converted"] is True
    shown = await get("/api/live/files/office", params=file)
    assert (shown.content, shown.headers["content-type"], given[-1]) == (b"%PDF-1.4", "application/pdf", (b"PK doc", "docx"))

    def refuse(config, data, suffix):
        raise OfficeError("not_converted", "damaged")

    monkeypatch.setattr(integrations, "document_preview", refuse)
    assert (await get(INFO, params=file)).json()["reason"] == "not_converted"
    assert (await get("/api/live/files/office", params=file)).status_code == 422
