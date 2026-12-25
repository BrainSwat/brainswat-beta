"""ma_git/compose.py against real Git. Test histories are written as raw objects, so they may hold anything."""

import hashlib
import os
import random
import subprocess
import zlib
from pathlib import Path

import pytest

from ma_git import compose as c

ME = c.Stamp("BrainSwat", "bswat@example.invalid", 1_700_000_000)
WHO = b"A <a@example.invalid> 1600000000 +0200"
API, WEB = c.Source("s1", "api"), c.Source("s2", "web")
FILE, EXE, LINK, SUB = b"100644", b"100755", b"120000", b"160000"
LINES = b"".join(b"line %d\n" % n for n in range(40))


class Lab:
    def __init__(self, folder: Path) -> None:
        self.folder, self.repo = folder, folder / "composed.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.repo)], check=True)
        self.git("config", "core.autocrlf", "false")

    def git(self, *args: str, ok: bool = True) -> str:
        done = subprocess.run(["git", "--git-dir", str(self.repo), *args], capture_output=True)
        assert not ok or done.returncode == 0, done.stderr.decode()
        return done.stdout.decode("utf-8", "replace").strip()

    def write(self, kind: str, body: bytes) -> str:
        data = b"%s %d\0" % (kind.encode(), len(body)) + body
        sha = hashlib.sha1(data).hexdigest()
        path = self.repo / "objects" / sha[:2] / sha[2:]
        if not path.exists():
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(zlib.compress(data, 1))
        return sha

    def tree(self, files: dict) -> str:
        """Path to content, or to (mode, content); a submodule's content is its commit ID."""
        entries, folders = [], {}
        for path, value in files.items():
            path = path.encode() if isinstance(path, str) else path
            mode, data = value if isinstance(value, tuple) else (FILE, value)
            top, slash, rest = path.partition(b"/")
            if slash:
                folders.setdefault(top, {})[rest] = (mode, data)
            else:
                entries.append((top, mode, data.decode() if mode == SUB else self.write("blob", data)))
        entries += [(name, b"40000", self.tree(inner)) for name, inner in folders.items()]
        entries.sort(key=lambda entry: entry[0] + b"/" * (entry[1] == b"40000"))
        return self.write("tree", b"".join(mode + b" " + name + b"\0" + bytes.fromhex(sha) for name, mode, sha in entries))

    def commit(self, tree, parents=(), message: bytes = b"work\n", who: bytes = WHO, headers: bytes = b"") -> str:
        tree = tree if isinstance(tree, str) else self.tree(tree)
        lines = [b"tree " + tree.encode(), *(b"parent " + parent.encode() for parent in parents)]
        return self.write("commit", b"\n".join([*lines, b"author " + who, b"committer " + who]) + b"\n" + headers + b"\n" + message)

    def body(self, sha: str) -> bytes:
        return subprocess.run(["git", "--git-dir", str(self.repo), "cat-file", "commit", sha], capture_output=True, check=True).stdout

    def show(self, name: str) -> bytes:
        return subprocess.run(["git", "--git-dir", str(self.repo), "cat-file", "blob", name], capture_output=True, check=True).stdout

    def is_ancestor(self, old: str, new: str) -> bool:
        return subprocess.run(["git", "--git-dir", str(self.repo), "merge-base", "--is-ancestor", old, new]).returncode == 0

    def merge(self, into: str, other: str) -> str | None:
        """What ``git merge`` in a work tree gives; None for a conflict."""
        work = self.folder / "work"
        if not work.exists():
            self.git("worktree", "add", "-q", "--detach", str(work), into)
        git = ["git", "-C", str(work), "-c", "user.name=T", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "reset", "-q", "--hard"], check=True)
        subprocess.run([*git, "checkout", "-q", "--detach", into], check=True)
        done = subprocess.run([*git, "merge", "-q", "--no-ff", "-m", "merge", other], capture_output=True)
        if done.returncode:
            return None
        return subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, check=True, text=True).stdout.strip()


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def start(lab: Lab, api: str, web: str) -> str:
    return c.compose(lab.repo, {"api": c.lift(lab.repo, API, api), "web": c.lift(lab.repo, WEB, web)}, ME, "Start")


def two_sources(lab: Lab) -> tuple[str, str, str]:
    api = lab.commit({"a.txt": LINES}, message=b"api\n")
    web = lab.commit({"w.txt": LINES, "gone.txt": b"x\n"}, [lab.commit({"w.txt": b"old\n"})], message=b"web\n")
    return api, web, start(lab, api, web)


def awkward(lab: Lab) -> str:
    files = {
        "crlf.txt": b"one\r\ntwo\r\n", "run.sh": (EXE, b"x\n"), "link": (LINK, b"crlf.txt"), "sub": (SUB, b"1" * 40),
        "big.bin": b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 5\n",
        ".gitattributes": b"*.bin filter=lfs\n", "a b.txt": b"1", 'quote".txt': b"2", "new\nline": b"3", b"\xff\xfe": b"4",
        "deep/er/x": b"5", "deep.txt": b"6",
    }
    signature = b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n abc\n -----END PGP SIGNATURE-----\n"
    tip = lab.commit(files, message="café\n".encode("latin-1"), headers=b"encoding ISO-8859-1\n")
    base = tip
    for who, message, headers in [
        (b"No Mail <> 0 +0000", b"epoch\n", b""), (b"Odd <a@b> 1700000000 +0545", b"no newline at the end", b""),
        (b"Far <a@b> 4102444800 -1200", b"\n\nleading blank\n\n\n", b""), (b"Zone <a@b> 1500000000 +51800", b"bad zone\n", b""),
        (b"No date <a@b>", b"no date\n", b""), (b"\xe9 <a@b> 1 +0000", b"\xff raw bytes \xfe\n", b""), (b"Signed <a@b> 2 +0000", b"signed\n", signature),
        (b"Empty <a@b> 3 +0000", b"", b""),
        (b"Tag <a@b> 4 +0000", b"merged a tag\n", b"mergetag object " + b"1" * 40 + b"\n type commit\n" + signature),
    ]:
        tip = lab.commit(files, [tip], message, who, headers)
    # No blank line after the headers at all.
    tip = lab.write("commit", f"tree {lab.tree(files)}\nparent {tip}\n".encode() + b"author " + WHO + b"\ncommitter " + WHO + b"\n")
    root = lab.commit({"other": b"root\n"}, message=b"second root\n")
    left = lab.commit(files, [tip, root, base], b"octopus\n")
    right = lab.commit(files, [root, tip], b"other way\n")
    return lab.commit({**files, "end": b"1"}, [lab.commit(files, [left, right], b"x\n"), lab.commit(files, [right, left], b"y\n")], b"criss-cross\n")


def test_lift_keeps_everything_but_signatures_and_can_be_repeated(lab: Lab, tmp_path: Path) -> None:
    tip = awkward(lab)
    before = {line.split()[-1] for line in lab.git("fsck", "--no-dangling", ok=False).splitlines()}
    lifted = c.lift(lab.repo, API, tip)
    known = c.source_map(lab.repo, API)
    originals = lab.git("rev-list", tip).split()
    assert set(known.to_lifted) == set(originals) and known.to_lifted[tip] == lifted
    assert {known.to_source[new] for new in lab.git("rev-list", lifted).split()} == set(originals)  # One to one.

    def parts(sha: str) -> tuple:
        head, _, message = lab.body(sha).partition(b"\n\n")
        lines = head.split(b"\n")
        return ([line[7:].decode() for line in lines if line.startswith(b"parent ")],
                [line for line in lines if line.startswith((b"author", b"committer", b"encoding"))], message)

    for old in originals:
        new = known.to_lifted[old]
        parents, lines, message = parts(old)
        assert parts(new) == ([known.to_lifted[parent] for parent in parents], lines, message)
        assert lab.git("rev-parse", f"{new}:api") == lab.git("rev-parse", f"{old}^{{tree}}")
        assert lab.git("ls-tree", "--name-only", new) == "api" and b"PGP" not in lab.body(new)
    assert {line.split()[-1] for line in lab.git("fsck", "--no-dangling", ok=False).splitlines()} <= before | set(known.to_source)
    assert c.project(lab.repo, lifted, API) == tip
    assert lab.git("for-each-ref", "refs/heads") == ""
    # Another repository, the same commits.
    (tmp_path / "again").mkdir()
    other = Lab(tmp_path / "again")
    assert c.lift(other.repo, API, awkward(other)) == lifted


def test_a_commit_and_its_signed_twin_stay_two_commits(lab: Lab) -> None:
    root = lab.commit({"a": b"1"})
    plain = lab.commit({"a": b"2"}, [root])
    signed = lab.commit({"a": b"2"}, [root], headers=b"gpgsig x\n")
    assert c.lift(lab.repo, API, plain) != c.lift(lab.repo, API, signed)
    for tip in (plain, signed):
        assert c.project(lab.repo, start(lab, tip, root), API) == tip


def test_lift_is_incremental_and_keeps_rewritten_history(lab: Lab) -> None:
    root = lab.commit({"a": b"1"})
    old = lab.commit({"a": b"2"}, [root])
    c.lift(lab.repo, API, root)
    lifted_old = c.lift(lab.repo, API, old)
    assert len(lab.git("for-each-ref", "refs/bswat").splitlines()) == 2  # The first tip is part of the second.
    objects = lab.git("count-objects", "-v")
    assert c.lift(lab.repo, API, root) == c.source_map(lab.repo, API).to_lifted[root]
    assert c.lift(lab.repo, API, old) == lifted_old and lab.git("count-objects", "-v") == objects
    rewritten = lab.commit({"a": b"3"}, [root])
    integration = start(lab, old, root)
    c.lift(lab.repo, API, rewritten)
    c.move_ref(lab.repo, "refs/bswat/test", integration, None)
    lab.git("reflog", "expire", "--expire=now", "--all")
    lab.git("gc", "-q", "--prune=now")
    for source in (API, WEB):
        (lab.repo / "bswat/compose" / f"{source.source_id}.map").unlink()
    assert c.project(lab.repo, integration, API) == old and lab.git("fsck", "--connectivity-only") == ""


def test_the_map_cache_may_be_missing_damaged_stale_or_foreign(lab: Lab) -> None:
    first = lab.commit({"a": b"1"})
    tip = lab.commit({"a": b"2"}, [first])
    c.lift(lab.repo, API, first)
    path = lab.repo / "bswat/compose/s1.map"
    stale = path.read_bytes()
    c.lift(lab.repo, API, tip)
    good, expected = path.read_bytes(), c.source_map(lab.repo, API)
    c.lift(lab.repo, WEB, tip)
    foreign = (path.parent / "s2.map").read_bytes()
    body = good[:-52] + b"\0" * 20  # The right checksum over a wrong lifted commit.
    for content in (None, b"", good[:-1], good[:60] + b"\0" + good[61:], stale, foreign, body + hashlib.sha256(body).digest()):
        path.unlink(missing_ok=True)
        if content is not None:
            path.write_bytes(content)
        assert c.source_map(lab.repo, API) == expected
        assert path.read_bytes() == good
    with pytest.raises(c.ComposeError) as error:
        c.lift(lab.repo, c.Source("s1", "elsewhere"), tip)
    assert error.value.reason == "folder_changed"


def test_blame_inside_the_folder_is_the_blame_of_the_source(lab: Lab) -> None:
    first = lab.commit({"f": LINES})
    left = lab.commit({"f": LINES.replace(b"line 3\n", b"left\n")}, [first], b"left\n")
    right = lab.commit({"f": LINES.replace(b"line 30\n", b"right\n")}, [first], b"right\n")
    tip = lab.commit({"f": LINES.replace(b"line 3\n", b"left\n").replace(b"line 30\n", b"right\n")}, [left, right])
    head = start(lab, tip, first)
    back = c.source_map(lab.repo, API).to_source

    def blame(commit: str, path: str) -> list[str]:
        return [line.split()[0] for line in lab.git("blame", "-s", "--line-porcelain", commit, "--", path).splitlines()
                if line[:40].isalnum() and len(line.split()[0]) == 40]

    assert [back[sha] for sha in blame(head, "api/f")] == blame(tip, "f") and len(set(blame(tip, "f"))) == 3


def test_compose_and_sync(lab: Lab) -> None:
    api, web, first = two_sources(lab)
    heads = {"api": c.lift(lab.repo, API, api), "web": c.lift(lab.repo, WEB, web)}
    assert lab.git("log", "-1", "--format=%P|%an|%at|%s", first) == f"{heads['api']} {heads['web']}|BrainSwat|1700000000|Start"
    assert lab.git("ls-tree", "--name-only", first).split() == ["api", "web"]
    assert c.compose(lab.repo, heads, ME, "Sync", previous=first) == first
    api2 = lab.commit({"a.txt": LINES + b"more\n"}, [lab.commit({"a.txt": b"between\n"}, [api])])
    heads["api"] = c.lift(lab.repo, API, api2)
    second = c.compose(lab.repo, heads, ME, "Sync", previous=first)
    assert lab.git("log", "-1", "--format=%P", second).split() == [first, heads["api"]]
    assert c.project(lab.repo, second, API) == api2
    task = lab.commit({"api/a.txt": b"top\n" + LINES, "web/w.txt": LINES, "web/gone.txt": b"x\n"}, [first], b"task\n")
    merged = lab.merge(task, second)
    assert merged and lab.show(f"{merged}:api/a.txt") == b"top\n" + LINES + b"more\n"
    assert c.project(lab.repo, merged, WEB) == web and lab.is_ancestor(api2, c.project(lab.repo, merged, API))
    # The upstream went back to its first commit: the sync goes back too.
    heads["api"] = c.lift(lab.repo, API, api)
    back = c.compose(lab.repo, heads, ME, "Sync", previous=second)
    assert lab.git("rev-parse", f"{back}^{{tree}}") == lab.git("rev-parse", f"{first}^{{tree}}") and back != second
    for wrong, reason in (({"api": api}, "not_lifted"), ({"web": heads["api"]}, "not_lifted"), ({}, "no_sources")):
        with pytest.raises(c.ComposeError) as error:
            c.compose(lab.repo, wrong, ME, "x")
        assert error.value.reason == reason
    with pytest.raises(c.ComposeError, match="no files"):
        c.compose(lab.repo, {"api": c.lift(lab.repo, API, lab.commit({}, [api2]))}, ME, "x")


def test_two_sources_with_the_same_history(lab: Lab) -> None:
    tip = lab.commit({"f": b"2"}, [lab.commit({"f": b"1"})])
    first = start(lab, tip, tip)
    task = lab.commit({"api/f": b"3", "web/f": b"2"}, [first], b"only api\n")
    assert c.project(lab.repo, task, WEB) == tip
    delivered = c.project(lab.repo, task, API)
    assert lab.git("log", "-1", "--format=%P %s", delivered) == f"{tip} only api" and lab.show(f"{delivered}:f") == b"3"


def test_projected_commits(lab: Lab) -> None:
    api, web, first = two_sources(lab)
    base = {"api/a.txt": LINES, "web/w.txt": LINES, "web/gone.txt": b"x\n"}
    task_api = lab.commit({**base, "api/a.txt": (EXE, b"new\n")}, [first], "tâche\n".encode("latin-1"), b"X <x@y> 5 -0330", b"encoding latin-1\ngpgsig x\n")
    one = lab.commit({**base, "api/a.txt": (EXE, b"new\n")}, [first, task_api], b"Merge api task\n")
    files = {"api/a.txt": (EXE, b"new\n"), "web/w.txt": LINES, "web/link": (LINK, b"w.txt"), "web/sub": (SUB, b"2" * 40), b"web/\xff \"\n": b"\r\n"}
    task_web = lab.commit({**files, "api/a.txt": LINES}, [first], b"web task\n")
    two = lab.commit(files, [one, task_web], b"Merge web task\n")
    delivered = c.project(lab.repo, two, API)
    assert lab.body(delivered) == (
        f"tree {lab.git('rev-parse', two + ':api')}\nparent {api}\n".encode()
        + b"author X <x@y> 5 -0330\ncommitter X <x@y> 5 -0330\nencoding latin-1\n\nt\xe2che\n"
    )
    web_delivered = c.project(lab.repo, two, WEB)
    assert lab.git("log", "--format=%s", f"{web}..{web_delivered}") == "web task"
    assert lab.git("rev-parse", f"{web_delivered}^{{tree}}") == lab.git("rev-parse", f"{two}:web")
    # The next delivery stands on this one; an empty commit does not show.
    three = lab.commit({**files, "api/b": b"b"}, [lab.commit(files, [two], b"nothing\n")], b"later\n")
    later = c.project(lab.repo, three, API)
    assert lab.git("log", "--format=%s", f"{delivered}..{later}") == "later" and lab.is_ancestor(delivered, later)
    assert c.project(lab.repo, three, WEB) == web_delivered
    # A task deletes the whole folder, the next one brings it back.
    gone = lab.commit({name: value for name, value in files.items() if str(name)[:4] != "api/"}, [three], b"oops\n")
    assert c.missing_folders(lab.repo, gone, ["api", "web"]) == ["api"]
    with pytest.raises(c.ComposeError) as error:
        c.project(lab.repo, gone, API)
    assert error.value.reason == "folder_missing"
    assert c.project(lab.repo, lab.commit({**files, "api/b": b"b"}, [gone], b"back\n"), API) == later
    with pytest.raises(c.ComposeError) as error:
        c.project(lab.repo, lab.commit({"api/x": b"x"}), API)
    assert error.value.reason == "not_from_source"


def test_add_remove_and_add_again(lab: Lab) -> None:
    api, web, first = two_sources(lab)
    task = lab.commit({"api/a.txt": b"task\n" + LINES, "web/w.txt": LINES, "web/gone.txt": b"x\n"}, [first], b"task\n")
    docs, tools = c.Source("s3", "docs"), lab.commit({"t": LINES})
    lifted = c.lift(lab.repo, docs, tools)
    added = c.add_source(lab.repo, task, first, "docs", lifted, ME, "Add docs")
    assert lab.git("ls-tree", "--name-only", added.integration).split() == ["api", "docs", "web"]
    assert c.project(lab.repo, added.integration, docs) == c.project(lab.repo, added.sync, docs) == tools
    assert c.project(lab.repo, added.integration, API) == c.project(lab.repo, task, API)
    removed = c.remove_source(lab.repo, added.integration, added.sync, "web", ME, "Remove web")
    assert lab.git("ls-tree", "--name-only", removed.integration).split() == ["api", "docs"]
    # The next sync does not bring it back, and it can come back with all of its files.
    heads = {"api": c.lift(lab.repo, API, lab.commit({"a.txt": LINES + b"end\n"}, [api])), "docs": lifted}
    sync = c.compose(lab.repo, heads, ME, "Sync", previous=removed.sync)
    merged = lab.merge(removed.integration, sync)
    assert merged and lab.git("ls-tree", "--name-only", merged).split() == ["api", "docs"]
    again = c.add_source(lab.repo, merged, sync, "web", c.lift(lab.repo, WEB, web), ME, "Add web")
    assert lab.git("rev-parse", f"{again.integration}:web") == lab.git("rev-parse", f"{web}^{{tree}}")
    assert c.project(lab.repo, again.integration, WEB) == web
    heads["web"] = c.lift(lab.repo, WEB, lab.commit({"w.txt": LINES + b"end\n", "gone.txt": b"x\n"}, [web]))
    merged = lab.merge(again.integration, c.compose(lab.repo, heads, ME, "Sync", previous=again.sync))
    assert merged and lab.show(f"{merged}:web/w.txt") == LINES + b"end\n" and lab.show(f"{merged}:web/gone.txt") == b"x\n"
    # Another source in a folder that was used before does not inherit the old one's commits.
    removed = c.remove_source(lab.repo, merged, sync, "api", ME, "Remove api")
    other = c.Source("s4", "api")
    added = c.add_source(lab.repo, removed.integration, removed.sync, "api", c.lift(lab.repo, other, tools), ME, "Add other")
    assert c.project(lab.repo, added.integration, other) == tools

    lift_docs = (lifted, ME, "x")
    for call, reason in (
        (lambda: c.add_source(lab.repo, task, first, "WEB", *lift_docs), "taken"),
        (lambda: c.add_source(lab.repo, first, added.sync, "docs", *lift_docs), "taken"),
        (lambda: c.add_source(lab.repo, web, api, "docs", *lift_docs), "sync_not_merged"),
        (lambda: c.remove_source(lab.repo, first, first, "docs", ME, "x"), "folder_missing"),
    ):
        with pytest.raises(c.ComposeError) as error:
            call()
        assert error.value.reason == reason


# --- After an upstream took our work ---


def edit(text: bytes, **changes: str) -> bytes:
    for line, new in changes.items():
        text = text.replace(b"line %s\n" % line[1:].encode(), new.encode() + b"\n")
    return text


def delivered_work(lab: Lab) -> tuple[str, str, str, str]:
    """A delivery that changes line 5, and later work on line 20 that is not delivered."""
    _, web, first = two_sources(lab)
    done = lab.commit({"api/a.txt": LINES, "web/w.txt": edit(LINES, n5="ours"), "web/gone.txt": b"x\n"}, [first], b"task\n")
    later = lab.commit({"api/a.txt": LINES, "web/w.txt": edit(LINES, n5="ours", n20="later"), "web/gone.txt": b"x\n"}, [done], b"later\n")
    return web, first, later, c.project(lab.repo, done, WEB)


def sync_after(lab: Lab, first: str, integration: str, delivered: str, upstream: str, merge_commit: str | None) -> tuple[str, str | None]:
    joined = c.join_delivered(lab.repo, WEB, integration, delivered, upstream, ME, "Delivered", merge_commit=merge_commit)
    heads = {"api": c.source_map(lab.repo, API).to_lifted[c.project(lab.repo, first, API)], "web": c.lift(lab.repo, WEB, upstream)}
    contained = [joined.contained] if joined.contained else []
    sync = c.compose(lab.repo, heads, ME, "Sync", previous=first, contained=contained)
    assert lab.git("rev-parse", f"{joined.integration}^{{tree}}") == lab.git("rev-parse", f"{integration}^{{tree}}")
    return joined.how, lab.merge(joined.integration, sync)


@pytest.mark.parametrize("kind", ["merged", "squashed", "squashed_after_move"])
def test_sync_after_our_work_was_merged(lab: Lab, kind: str) -> None:
    web, first, later, delivered = delivered_work(lab)
    moved = web
    if kind != "squashed":
        moved = lab.commit({"w.txt": edit(LINES, n30="theirs"), "gone.txt": b"x\n", "new.txt": b"theirs\n"}, [web], b"upstream moved\n")
    files = {"w.txt": edit(LINES, n5="ours"), "gone.txt": b"x\n"}
    if moved != web:
        files |= {"w.txt": edit(LINES, n5="ours", n30="theirs"), "new.txt": b"theirs\n"}
    taken = lab.commit(files, [moved, delivered] if kind == "merged" else [moved], b"our pull request\n")
    # The upstream goes on: next to our line, and it deletes a file.
    upstream = lab.commit({**{k: v for k, v in files.items() if k != "gone.txt"}, "w.txt": files["w.txt"].replace(b"line 6\n", b"upstream\n")}, [taken], b"goes on\n")

    how, merged = sync_after(lab, first, later, delivered, upstream, taken)
    assert how == kind and merged
    expected = edit(LINES, n5="ours", n6="upstream", n20="later")
    assert lab.show(f"{merged}:web/w.txt") == (expected if moved == web else edit(expected, n30="theirs"))
    names = lab.git("ls-tree", "--name-only", f"{merged}:web").split()
    assert "gone.txt" not in names and ("new.txt" in names) == (moved != web)
    following = c.project(lab.repo, merged, WEB)
    assert lab.is_ancestor(delivered, following) and lab.is_ancestor(upstream, following)
    assert lab.git("diff", "--stat", upstream, following).splitlines()[0].split()[0] == "w.txt"
    # Without the statement the same sync is a conflict, so the join is what makes it clean.
    plain = c.compose(lab.repo, {"api": c.source_map(lab.repo, API).to_lifted[c.project(lab.repo, first, API)],
                                 "web": c.lift(lab.repo, WEB, upstream)}, ME, "Sync", previous=first)
    assert lab.merge(later, plain) is None
    # Asking again changes nothing.
    again = c.join_delivered(lab.repo, WEB, merged, delivered, upstream, ME, "Delivered", merge_commit=taken)
    assert again.how == kind and again.integration == merged


def test_joining_to_the_merge_commit_itself_would_lose_upstream_changes(lab: Lab) -> None:
    """Why ``join_delivered`` never says that integration contains an upstream commit with other files."""
    web, first, later, delivered = delivered_work(lab)
    moved = lab.commit({"w.txt": edit(LINES, n30="theirs"), "gone.txt": b"x\n"}, [web])
    taken = lab.commit({"w.txt": edit(LINES, n5="ours", n30="theirs"), "gone.txt": b"x\n"}, [moved])
    lifted = c.lift(lab.repo, WEB, taken)
    naive = lab.commit(lab.git("rev-parse", f"{later}^{{tree}}"), [later, lifted])
    sync = c.compose(lab.repo, {"api": c.lift(lab.repo, API, c.project(lab.repo, first, API)), "web": lifted}, ME, "Sync", previous=first)
    lost = lab.merge(naive, sync)
    assert lost and b"theirs" not in lab.show(f"{lost}:web/w.txt")
    how, merged = sync_after(lab, first, later, delivered, taken, taken)
    assert how == "squashed_after_move" and merged and b"theirs" in lab.show(f"{merged}:web/w.txt")


def test_nothing_is_said_about_an_upstream_that_does_not_have_our_work(lab: Lab) -> None:
    web, first, later, delivered = delivered_work(lab)
    base = {"w.txt": LINES, "gone.txt": b"x\n"}
    moved = lab.commit({**base, "w.txt": edit(LINES, n30="theirs")}, [web])
    edited = lab.commit({**base, "w.txt": edit(LINES, n5="ours, edited", n30="theirs")}, [moved])
    dropped = lab.commit({**base, "w.txt": edit(LINES, n5="ours")}, [moved])  # Squashed, but the upstream change is undone.
    extra = lab.commit({**base, "w.txt": edit(LINES, n5="ours", n30="theirs"), "more": b"1"}, [moved])
    mode = lab.commit({**base, "w.txt": (EXE, edit(LINES, n5="ours", n30="theirs"))}, [moved])
    clash = lab.commit({**base, "w.txt": edit(LINES, n5="both")}, [web])
    solved = lab.commit({**base, "w.txt": edit(LINES, n5="ours")}, [clash])
    elsewhere = lab.commit({**base, "w.txt": edit(LINES, n5="ours", n30="theirs")}, [moved])
    root = lab.commit({**base, "w.txt": edit(LINES, n5="ours")})
    for upstream, merge_commit in ((moved, None), (moved, moved), (edited, edited), (extra, extra), (mode, mode), (moved, elsewhere), (web, web), (root, root)):
        assert c.join_delivered(lab.repo, WEB, later, delivered, upstream, ME, "x", merge_commit=merge_commit) == ("unknown", later, None)
    # The delivered files are there exactly: their line 30 is a decision the upstream undid itself.
    for upstream in (dropped, solved):
        assert c.join_delivered(lab.repo, WEB, later, delivered, upstream, ME, "x").how == "squashed"
    # An unknown one never loses anything: upstream changes elsewhere arrive, changes to the same line are a conflict.
    how, merged = sync_after(lab, first, later, delivered, moved, moved)
    assert merged and lab.show(f"{merged}:web/w.txt") == edit(LINES, n5="ours", n20="later", n30="theirs")
    assert sync_after(lab, first, later, delivered, edited, edited) == ("unknown", None)
    with pytest.raises(c.ComposeError) as error:
        c.join_delivered(lab.repo, WEB, later, edited, edited, ME, "x")
    assert error.value.reason == "not_delivered"


def test_the_same_files_on_an_older_side_branch_are_not_our_work(lab: Lab) -> None:
    """Our task goes back to the files of the source's first commit; the upstream merges an old branch that has them."""
    _, web, first = two_sources(lab)
    oldest = lab.git("rev-parse", f"{web}^")
    integration = lab.commit({"api/a.txt": LINES, "web/w.txt": b"old\n"}, [first], b"task\n")
    delivered = c.project(lab.repo, integration, WEB)
    side = lab.commit({"w.txt": b"old\n"}, [oldest], b"side\n")
    upstream = lab.commit(lab.git("rev-parse", f"{web}^{{tree}}"), [web, side], b"merge side\n")
    for merge_commit in (None, side):
        how, merged = sync_after(lab, first, integration, delivered, upstream, merge_commit)
        assert how == "unknown" and merged and lab.show(f"{merged}:web/w.txt") == b"old\n"


def test_an_upstream_that_reverts_our_work_after_taking_it_wins(lab: Lab) -> None:
    web, first, later, delivered = delivered_work(lab)
    taken = lab.commit(lab.git("rev-parse", f"{delivered}^{{tree}}"), [web])
    reverted = lab.commit(lab.git("rev-parse", f"{web}^{{tree}}"), [taken])
    how, merged = sync_after(lab, first, later, delivered, reverted, None)
    assert how == "squashed" and merged and lab.show(f"{merged}:web/w.txt") == edit(LINES, n20="later")


# --- Random histories ---


def random_history(lab: Lab, seed: int, count: int) -> list[str]:
    """Commits without empty ones and without parents that another parent contains, so that projecting can give them back."""
    rng, commits, above, files = random.Random(seed), [], {}, {}
    for number in range(count):
        parents: list[str] = []
        for candidate in rng.sample(commits, min(len(commits), rng.choice((1, 1, 1, 2, 2, 3)))) if rng.random() > 0.05 else []:
            if not any(candidate in above[p] or p in above[candidate] for p in parents):
                parents.append(candidate)
        now = dict(files[rng.choice(parents)]) if parents else {}
        for name in rng.sample(sorted(now), min(len(now), rng.choice((0, 0, 1)))):
            del now[name]
        now[f"{rng.choice('abc')}/{rng.randrange(6)}"] = (rng.choice((FILE, EXE)), b"%d\n" % number)
        sha = lab.commit(now, parents, b"commit %d\n" % number, b"R <r@b> %d +0100" % rng.randrange(2_000_000_000),
                         rng.choice((b"", b"", b"encoding x\n")))
        above[sha] = {sha}.union(*(above[parent] for parent in parents))
        files[sha] = now
        commits.append(sha)
    # One head for everything.
    heads = [sha for sha in commits if not any(sha != other and sha in above[other] for other in commits)]
    return [*commits, lab.commit({**files[heads[0]], "end": b"end\n"}, heads, b"end\n")]


@pytest.mark.parametrize("seed", range(6))
def test_work_projects_to_the_commits_it_would_have_been_in_the_source(lab: Lab, seed: int) -> None:
    """Split a history: the first part is the source, the rest is replayed as integration commits. Project undoes it."""
    history, rng = random_history(lab, seed, 60), random.Random(seed)
    known, web = 25, lab.commit({"w": b"0"})
    base = lab.commit({"start": b"%d" % seed}, history[:known], b"all of the source\n")
    continued = {}
    # Rewrite the rest onto the source tip: roots and links into the first part start there.
    for sha in history[known:]:
        head, _, message = lab.body(sha).partition(b"\n\n")
        lines = head.split(b"\n")
        parents = list(dict.fromkeys(continued.get(line[7:].decode(), base) for line in lines if line.startswith(b"parent "))) or [base]
        parents = [p for p in parents if len(parents) == 1 or p != base]
        rest = b"\n".join(line for line in lines[1:] if not line.startswith(b"parent "))
        continued[sha] = lab.write("commit", lines[0] + b"\n" + b"".join(b"parent %s\n" % p.encode() for p in parents) + rest + b"\n\n" + message)
    replayed = {base: start(lab, base, web)}
    for sha in continued.values():
        head, _, message = lab.body(sha).partition(b"\n\n")
        lines = head.split(b"\n")
        parents = [replayed[line[7:].decode()] for line in lines if line.startswith(b"parent ")]
        tree = lab.write("tree", b"40000 api\0" + bytes.fromhex(lines[0][5:].decode())
                         + b"40000 web\0" + bytes.fromhex(lab.tree({"w": b"%d" % rng.randrange(3)})))
        rest = b"\n".join(line for line in lines[1:] if not line.startswith(b"parent "))
        made = lab.write("commit", b"tree %s\n" % tree.encode() + b"".join(b"parent %s\n" % p.encode() for p in parents) + rest + b"\n\n" + message)
        # Work that does not touch this source, in between, is not visible in it.
        replayed[sha] = lab.commit(tree, [made], b"nothing\n") if rng.random() < 0.3 else made
    for sha in rng.sample(list(continued.values()), 5) + [continued[history[-1]]]:
        assert c.project(lab.repo, replayed[sha], API) == sha
    last = replayed[continued[history[-1]]]
    delivered = c.project(lab.repo, last, WEB)
    assert lab.git("rev-parse", f"{delivered}^{{tree}}") == lab.git("rev-parse", f"{last}:web")
    for line in lab.git("rev-list", "--parents", "--min-parents=2", f"{web}..{delivered}").splitlines():
        parents = line.split()[1:]
        assert set(lab.git("merge-base", "--independent", *parents).split()) == set(parents)


@pytest.mark.parametrize("seed", range(4))
def test_random_rounds_of_tasks_syncs_and_deliveries(lab: Lab, seed: int) -> None:
    rng, number = random.Random(seed), iter(range(10_000))

    def files() -> dict:
        return {f"{name}": b"%d\n" % next(number) for name in rng.sample("abcdef", 3)}

    def tree_of(name: str) -> bytes:
        return bytes.fromhex(lab.git("rev-parse", name))

    def side_by_side(api: bytes, web: bytes) -> str:
        return lab.write("tree", b"40000 api\0" + api + b"40000 web\0" + web)

    upstream, web = [lab.commit(files())], lab.commit(files())
    sync = integration = start(lab, upstream[0], web)
    lines, delivered = [integration], upstream[0]
    heads = {"web": c.lift(lab.repo, WEB, web)}
    for _ in range(14):
        kind = rng.choice(("task", "task", "upstream", "sync", "deliver"))
        if kind == "task":  # From some earlier state; it may leave the source alone.
            base = rng.choice(lines[-4:])
            api = bytes.fromhex(lab.tree(files())) if rng.random() < 0.6 else tree_of(f"{base}:api")
            task = lab.commit(side_by_side(api, bytes.fromhex(lab.tree(files()))), [base], b"task %d\n" % next(number))
            integration = lab.commit(side_by_side(rng.choice((api, tree_of(f"{integration}:api"))), tree_of(f"{task}:web")), [integration, task])
        elif kind == "upstream":  # Goes on, merges a branch of its own or our delivery, or is rewritten.
            other = rng.choice((None, delivered, rng.choice(upstream)))
            parents = [rng.choice((upstream[-1], upstream[-1], upstream[0]))]
            upstream.append(lab.commit(files(), [*parents, *([other] if other and other not in parents else [])], b"up %d\n" % next(number)))
        elif kind == "sync":
            contained = []
            if lab.is_ancestor(delivered, upstream[-1]):
                joined = c.join_delivered(lab.repo, API, integration, delivered, upstream[-1], ME, "Delivered")
                integration, contained = joined.integration, [joined.contained]
            heads["api"] = c.lift(lab.repo, API, upstream[-1])
            sync = c.compose(lab.repo, heads, ME, f"Sync {next(number)}", previous=sync, contained=contained)
            api = rng.choice((tree_of(f"{sync}:api"), tree_of(f"{integration}:api"), bytes.fromhex(lab.tree(files()))))
            integration = lab.commit(side_by_side(api, tree_of(f"{integration}:web")), [integration, sync])
        else:
            following = c.project(lab.repo, integration, API)
            assert lab.is_ancestor(delivered, following)
            delivered = following
            assert tree_of(f"{delivered}^{{tree}}") == tree_of(f"{integration}:api")
        lines.append(integration)
    delivered = c.project(lab.repo, integration, API)
    synced = c.source_map(lab.repo, API).to_source[heads["api"]] if "api" in heads else upstream[0]
    assert lab.is_ancestor(synced, delivered)
    for line in lab.git("rev-list", "--parents", delivered, "--not", *upstream).splitlines():
        parents = line.split()[1:]
        assert sorted(lab.git("merge-base", "--independent", *parents).split()) == sorted(parents)


# --- Checks ---


def test_folder_names() -> None:
    c.check_folders(["api", "Web 2", ".github", "文档", "a" * 24, "console", "com", "x-gabc1234"])
    for reason, names in {
        "length": ["", "a" * 25], "dot_or_space": ["a.", "a ", " a", ".", ".."],
        "character": ["a/b", "a\\b", "a:b", "a\nb", "a\0b", "a*", "a\u200bb", "\udcff"],
        "reserved": [".git", ".GIT", "git~1", "con", "NUL", "aux.txt", "Com1", "LPT9.x", ".gitmodules"],
    }.items():
        for name in names:
            with pytest.raises(c.FolderNameError) as error:
                c.check_folders([name])
            assert error.value.reason == reason, name
    for pair in (["api", "API"], ["caf\u00e9", "CAFE\u0301"]):
        with pytest.raises(c.FolderNameError) as error:
            c.check_folders(pair)
        assert error.value.reason == "taken"


def test_paths_outside_every_source(lab: Lab) -> None:
    _, _, first = two_sources(lab)
    head = lab.commit({"api": b"now a file", "api2/x": b"1", "README": b"1", b"\xff": b"1", "web/new": b"1"}, [first])
    assert sorted(c.stray_paths(lab.repo, first, head, ["api", "web"])) == ["README", "\\xff", "api", "api2/x"]
    assert c.missing_folders(lab.repo, head, ["api", "web"]) == ["api"]
    assert c.stray_paths(lab.repo, first, first, ["api", "web"]) == []


def test_refused_repositories(lab: Lab) -> None:
    tip = lab.commit({"a": b"1"})
    config = (lab.repo / "config").read_text()

    def reason() -> str:
        with pytest.raises(c.UnsupportedRepository) as error:
            c.lift(lab.repo, API, tip)
        return error.value.reason

    for file in ("shallow", "info/grafts"):
        (lab.repo / file).parent.mkdir(exist_ok=True)
        (lab.repo / file).write_text(tip + "\n")
        assert reason() == "cut_history"
        (lab.repo / file).unlink()
    lab.git("update-ref", f"refs/replace/{tip}", lab.commit({"a": b"2"}))
    assert reason() == "cut_history"
    lab.git("update-ref", "-d", f"refs/replace/{tip}")
    for extra, expected in (("[extensions]\n\tobjectFormat = sha256\n", "object_format"), ('[remote "o"]\n\tpromisor = true\n', "partial_clone")):
        (lab.repo / "config").write_text(config + extra)
        assert reason() == expected
    (lab.repo / "config").write_text(config)
    with pytest.raises(c.UnsupportedRepository):
        c.lift(lab.folder, API, tip)
    for wrong in ("HEAD", "--all", "1" * 40, lab.tree({"a": b"1"})):
        with pytest.raises(c.ComposeError) as error:
            c.lift(lab.repo, API, wrong)
        assert error.value.reason == "not_a_commit"
    with pytest.raises(c.GitFailed):
        c.lift(lab.repo, API, lab.commit({"a": b"1"}, ["1" * 40]))
    assert lab.git("for-each-ref") == ""
    assert c.lift(lab.repo, API, tip)


def test_refs_move_only_from_the_expected_commit(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    one, two = lab.commit({"a": b"1"}), lab.commit({"a": b"2"})
    ref = "refs/bswat/delivered/s1"
    c.move_ref(lab.repo, ref, one, None)
    for old in (None, two):
        with pytest.raises(c.RefMoved):
            c.move_ref(lab.repo, ref, two, old)
    c.move_ref(lab.repo, ref, two, one)
    assert lab.git("rev-parse", ref) == two
    c.move_ref(lab.repo, ref, None, two)
    for wrong in ("refs/heads/main", "refs/bswat/../heads/main", "refs/bswat/compose/s1/source/x", "refs/bswat/a b"):
        with pytest.raises(c.ComposeError) as error:
            c.move_ref(lab.repo, wrong, one, None)
        assert error.value.reason == "ref_not_allowed"
    assert lab.git("for-each-ref") == ""
    # Another process lifts the same tip while we do.
    before = c._kept
    c.lift(lab.repo, API, one)
    monkeypatch.setattr(c, "_kept", lambda *_args: {})
    with pytest.raises(c.RefMoved):
        c.lift(lab.repo, API, one)
    monkeypatch.setattr(c, "_kept", before)
    assert c.project(lab.repo, c.lift(lab.repo, API, one), API) == one


def test_another_git_environment_does_not_matter(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    api, web, first = two_sources(lab)
    monkeypatch.setenv("GIT_DIR", os.devnull)
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", os.devnull)
    assert start(lab, api, web) == first and c.project(lab.repo, first, API) == api
