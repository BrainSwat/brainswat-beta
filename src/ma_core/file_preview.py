"""What Studio may show of a project file in the browser, and under which rules (F64).

The files are written by agents, so nothing here may run as a Studio page: in local mode a script in Studio's origin
is the operator. A web page is shown only in a sandboxed frame without an origin, with a policy that also bounds where
it may connect. Such a frame does not send the sign-in cookie, so the files a page refers to are put into the page
itself (``inline_page``) instead of being fetched one by one; that keeps every `/api/live` route behind the gate.
"""

from __future__ import annotations

import base64
import html
import posixpath
import re
from collections.abc import Callable
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

_MB = 1024 * 1024
# kind -> (largest size shown, {suffix: content type})
KINDS: dict[str, tuple[int, dict[str, str]]] = {
    "image": (50 * _MB, {
        "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
        "avif": "image/avif", "bmp": "image/bmp", "ico": "image/x-icon", "svg": "image/svg+xml",
    }),
    "pdf": (100 * _MB, {"pdf": "application/pdf"}),
    "page": (5 * _MB, {"html": "text/html", "htm": "text/html"}),
    "markdown": (2 * _MB, {"md": "text/plain", "markdown": "text/plain"}),
    "audio": (500 * _MB, {
        "mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg", "oga": "audio/ogg", "m4a": "audio/mp4",
        "flac": "audio/flac", "aac": "audio/aac",
    }),
    "video": (2048 * _MB, {"mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm", "mov": "video/quicktime", "ogv": "video/ogg"}),
    # Shown as the PDF an integration makes of it; without one, download only.
    "office": (50 * _MB, dict.fromkeys(("docx", "doc", "xlsx", "xls", "pptx", "ppt", "odt", "ods", "odp", "rtf"), "application/octet-stream")),
}
_BY_SUFFIX = {suffix: (kind, limit, ctype) for kind, (limit, types) in KINDS.items() for suffix, ctype in types.items()}
TEXT_LIMIT = _MB
LFS_PREFIX = b"version https://git-lfs.github.com/spec/"
PAGE_MODES = ("static", "offline", "online")
INLINE_LIMIT = 25 * _MB


def suffix_of(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def file_kind(path: str) -> str:
    """image, pdf, page, markdown, audio, video or office; "other" for the rest (shown as text when it is short text)."""
    return _BY_SUFFIX.get(suffix_of(path), ("other", 0, ""))[0]


def size_limit(path: str) -> int:
    return _BY_SUFFIX.get(suffix_of(path), ("other", TEXT_LIMIT, ""))[1]


def content_type(path: str) -> str | None:
    """The type a file is served inline as; None for what is only ever downloaded (web pages and office documents among them)."""
    kind, _, ctype = _BY_SUFFIX.get(suffix_of(path), ("other", 0, ""))
    if kind in ("other", "page", "office"):
        return None
    return "text/plain; charset=utf-8" if ctype == "text/plain" else ctype


def file_headers(path: str) -> dict[str, str]:
    """For a file served as itself. An SVG opened on its own is a document, so it gets a policy that runs nothing."""
    headers = {
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
        "Cross-Origin-Resource-Policy": "same-origin", "X-Frame-Options": "SAMEORIGIN",
    }
    if suffix_of(path) != "pdf":  # browsers do not start their PDF viewer in a sandbox
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; media-src 'self'"
    return headers


def page_headers(mode: str) -> dict[str, str]:
    """The rules of one web page preview. `online` reaches https addresses only, so never a Studio or another service
    on this machine or the local network over plain http."""
    if mode not in PAGE_MODES:
        raise ValueError(mode)
    net = " https:" if mode == "online" else ""
    policy = [
        "sandbox" + ("" if mode == "static" else " allow-scripts"),
        "default-src 'none'",
        f"img-src data: blob:{net}", f"media-src data: blob:{net}", f"font-src data:{net}",
        f"style-src 'unsafe-inline' data:{net}",
        "form-action 'none'", "base-uri 'none'", "frame-ancestors 'self'",
    ]
    if mode != "static":
        policy += [f"script-src 'unsafe-inline' 'unsafe-eval' data: blob:{net}",
                   f"connect-src data: blob:{net}{' wss:' if net else ''}", "worker-src blob: data:"]
    if mode == "offline":
        policy.append("webrtc 'block'")
    return {
        "Content-Security-Policy": "; ".join(policy), "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer", "X-DNS-Prefetch-Control": "off", "Cross-Origin-Resource-Policy": "same-origin",
    }


# ------------------------------------------------------------- web pages

_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^"')\s]+))\s*\)""", re.I)
_CSS_IMPORT = re.compile(r"""(@import\s+)(?:"([^"]*)"|'([^']*)')""", re.I)
_ASSET_TYPES = {
    "css": "text/css", "js": "text/javascript", "mjs": "text/javascript", "json": "application/json",
    "woff": "font/woff", "woff2": "font/woff2", "ttf": "font/ttf", "otf": "font/otf",
}
_URL_ATTRS = {
    "img": ("src",), "source": ("src",), "video": ("src", "poster"), "audio": ("src",), "script": ("src",),
    "input": ("src",), "image": ("href", "xlink:href"), "track": ("src",),
}


class PageResult:
    def __init__(self) -> None:
        self.html = ""
        self.missing: list[str] = []  # files the page names that are not in the project, or did not fit
        self.external = False  # it names something on another site


def inline_page(source: bytes, path: str, read: Callable[[str], bytes | None]) -> PageResult:
    """The page with the project files it names put in as data: addresses.

    ``read(path)`` gives a project file, or None. A page that loads more files from a script, or a module that imports
    another by its relative path, cannot be made whole this way; those stay missing.
    """
    result = PageResult()
    text = source.decode("utf-8", errors="replace").removeprefix("\ufeff")
    left = [INLINE_LIMIT]
    cache: dict[str, str | None] = {}

    def locate(url: str, folder: str) -> tuple[str, bytes] | None:
        name = unquote(urlsplit(url).path)
        # "/x" means the root of a site: the folder the page is in, or the project's own root.
        tries = [posixpath.join(posixpath.dirname(path), name.lstrip("/")), name.lstrip("/")] if name.startswith("/") \
            else [posixpath.join(folder, name)]
        for candidate in tries:
            candidate = posixpath.normpath(candidate)
            if candidate.startswith("..") or candidate in (".", ""):
                continue
            data = read(candidate)
            if data is not None:
                return candidate, data
        return None

    def asset(url: str, folder: str, depth: int = 0) -> str | None:
        """The data: address for a project file, or None to leave ``url`` as it is."""
        url = url.strip()
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        if parts.scheme or url.startswith("//"):
            result.external = result.external or parts.scheme in ("http", "https", "ws", "wss") or url.startswith("//")
            return None
        if not parts.path:  # "#icon": something in the page itself
            return None
        key = f"{folder}\0{url}"
        if key in cache:
            return cache[key]
        cache[key] = None  # also ends a stylesheet that imports itself
        found = locate(url, folder)
        if found is not None and len(found[1]) <= left[0]:
            name, data = found
            left[0] -= len(data)
            suffix = suffix_of(name)
            if suffix == "css":
                data = css(data.decode("utf-8", errors="replace"), posixpath.dirname(name), depth + 1).encode("utf-8")
            kind = _ASSET_TYPES.get(suffix) or _BY_SUFFIX.get(suffix, ("", 0, ""))[2] or "application/octet-stream"
            cache[key] = f"data:{kind};base64,{base64.b64encode(data).decode('ascii')}"
        else:
            result.missing.append(url)
        return cache[key]

    def css(sheet: str, folder: str, depth: int = 0) -> str:
        if depth > 5:
            return sheet

        def put(match: re.Match[str]) -> str:
            url = next((group for group in match.groups() if group is not None), "")
            data = asset(url, folder, depth)
            return f'url("{data}")' if data else match.group(0)

        def put_import(match: re.Match[str]) -> str:
            data = asset(match.group(2) or match.group(3) or "", folder, depth)
            return f'{match.group(1)}"{data}"' if data else match.group(0)

        return _CSS_IMPORT.sub(put_import, _CSS_URL.sub(put, sheet))

    folder = posixpath.dirname(path)
    edits: list[tuple[int, int, str]] = []
    line_starts = [0, *(match.end() for match in re.finditer("\n", text))]

    class Rewriter(HTMLParser):
        in_style = False

        def _at(self) -> int:
            line, column = self.getpos()
            return line_starts[line - 1] + column

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.handle_starttag(tag, attrs)
            self.in_style = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.in_style = tag == "style"
            names = _URL_ATTRS.get(tag, ())
            if tag == "link":
                rel = (dict(attrs).get("rel") or "").lower().split()
                names = ("href",) if "stylesheet" in rel or "icon" in rel else ()
            changed, out = False, []
            for name, value in attrs:
                new = value
                if value and name in names:
                    new = asset(value, folder) or value
                elif value and name == "srcset":
                    candidates = [item.strip().split(None, 1) for item in value.split(",") if item.strip()]
                    if "data:" not in value:
                        new = ", ".join(" ".join([asset(item[0], folder) or item[0], *item[1:]]) for item in candidates)
                elif value and name == "style":
                    new = css(value, folder)
                changed = changed or new != value
                out.append(name if new is None else f'{name}="{html.escape(new)}"')
            raw = self.get_starttag_text() or ""
            if changed and raw:
                start = self._at()
                edits.append((start, start + len(raw), f"<{' '.join([tag, *out])}{' /' if raw.endswith('/>') else ''}>"))

        def handle_endtag(self, tag: str) -> None:
            self.in_style = False

        def handle_data(self, data: str) -> None:
            if self.in_style:
                new = css(data, folder)
                if new != data:
                    start = self._at()
                    edits.append((start, start + len(data), new))

    rewriter = Rewriter(convert_charrefs=False)
    rewriter.feed(text)
    rewriter.close()
    for start, end, new in reversed(edits):
        text = text[:start] + new + text[end:]
    result.html = text
    return result
