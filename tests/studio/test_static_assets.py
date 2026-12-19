"""Tests verifying Studio static asset integrity: JS script references and bundled local fonts."""

from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

import ma_studio

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
INDEX_HTML = STUDIO_STATIC / "index.html"
STYLES_CSS = STUDIO_STATIC / "styles.css"
JS_DIR = STUDIO_STATIC / "js"
FONTS_DIR = STUDIO_STATIC / "fonts"


class StudioStaticAssetsTests(unittest.TestCase):
    def test_index_html_js_references_match_static_js_dir(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        referenced = re.findall(r'<script\s+src="/js/([^"]+)"\s*></script>', html)
        self.assertTrue(referenced, "index.html must reference Studio JS files")
        self.assertEqual(
            len(referenced),
            len(set(referenced)),
            f"Duplicate <script> tags in index.html: {referenced}",
        )

        # Every JS file referenced in index.html must exist on disk.
        missing_on_disk = [name for name in referenced if not (JS_DIR / name).is_file()]
        self.assertEqual(missing_on_disk, [], f"index.html references missing JS files: {missing_on_disk}")

        # Every JS file in static/js/ must be referenced by index.html.
        on_disk = sorted(p.name for p in JS_DIR.glob("*.js"))
        unreferenced = sorted(set(on_disk) - set(referenced))
        self.assertEqual(unreferenced, [], f"static/js/ has files not referenced by index.html: {unreferenced}")

        # bootstrap.js must load last.
        self.assertEqual(referenced[-1], "bootstrap.js")

    def test_bundled_fonts_are_local_and_registered_in_package_data(self) -> None:
        css = STYLES_CSS.read_text(encoding="utf-8")
        font_urls = re.findall(r'@font-face\s*\{[^}]*url\(["\']?([^"\')]+)["\']?\)', css, re.S)
        self.assertTrue(font_urls, "styles.css should declare local @font-face rules")
        for url in font_urls:
            self.assertFalse(
                url.startswith(("http://", "https://", "//")),
                f"External font URL is forbidden: {url}",
            )
            self.assertTrue(url.startswith("/fonts/"), f"Unexpected font URL path: {url}")
            font_file = FONTS_DIR / url.removeprefix("/fonts/")
            self.assertTrue(font_file.is_file(), f"Bundled font file missing: {font_file}")
            self.assertGreater(font_file.stat().st_size, 1024, f"Font file looks empty/invalid: {font_file}")

        ofl = FONTS_DIR / "OFL.txt"
        self.assertTrue(ofl.is_file(), "SIL OFL license text (OFL.txt) must be bundled with fonts")

        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        studio_pkg_data = pyproject["tool"]["setuptools"]["package-data"]["ma_studio"]
        self.assertIn("static/fonts/*", studio_pkg_data)


if __name__ == "__main__":
    unittest.main()
