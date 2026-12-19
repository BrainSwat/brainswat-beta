"""Tests for BrainSwat brand SVG assets, Studio topbar/favicon wiring, and /brand & /fonts HTTP routes."""

from __future__ import annotations

import re
import tempfile
import tomllib
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from fastapi.testclient import TestClient

import ma_studio
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
BRAND_DIR = STUDIO_STATIC / "brand"
INDEX_HTML = STUDIO_STATIC / "index.html"


class BrandAssetsTests(unittest.TestCase):
    def test_static_brand_svgs_exist_and_parse(self) -> None:
        for name in ("brainswat-mark.svg", "brainswat-favicon.svg"):
            svg_path = BRAND_DIR / name
            self.assertTrue(svg_path.is_file(), f"Missing static brand SVG: {svg_path}")
            root = ET.fromstring(svg_path.read_text(encoding="utf-8"))
            self.assertTrue(root.tag.endswith("svg"), f"Unexpected root tag in {name}: {root.tag}")

    def test_index_html_favicon_and_inline_topbar_mark(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertRegex(
            html,
            r'<link\s+[^>]*rel="icon"[^>]*type="image/svg\+xml"[^>]*href="/brand/brainswat-favicon\.svg"',
        )

        match = re.search(r'<div\s+class="brand-logo"[^>]*>(.*?)</div>', html, re.S)
        self.assertIsNotNone(match, "Missing .brand-logo container in index.html")
        brand_logo_inner = match.group(1)

        self.assertIn("<svg", brand_logo_inner)
        self.assertNotIn(">MA<", brand_logo_inner)
        self.assertNotRegex(brand_logo_inner, r"\bMA\b")
        self.assertNotIn('id="bsm', brand_logo_inner)
        self.assertIn('id="brand-bsm0"', brand_logo_inner)
        self.assertIn('mask="url(#brand-bsm0)"', brand_logo_inner)
        self.assertIn('aria-label="BrainSwat"', brand_logo_inner)
        self.assertNotIn('fill="var(', brand_logo_inner)
        self.assertIn('style="fill: var(--head-signal)"', brand_logo_inner)

    def test_pyproject_package_data_includes_brand_svgs(self) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        studio_pkg_data = pyproject["tool"]["setuptools"]["package-data"]["ma_studio"]
        self.assertIn("static/brand/*.svg", studio_pkg_data)

    def test_http_serves_brand_and_fonts_with_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BrokerConfig(data_dir=Path(tmp), network_mode="local")
            app = create_unified_app(cfg, auto_seed_project=False, start_local_worker=False)
            try:
                with TestClient(app, base_url="http://127.0.0.1") as client:
                    fav = client.get("/brand/brainswat-favicon.svg")
                    self.assertEqual(fav.status_code, 200)
                    self.assertIn("svg", fav.headers.get("content-type", "").lower())
                    self.assertEqual(fav.headers.get("cache-control"), "no-cache")

                    mark = client.get("/brand/brainswat-mark.svg")
                    self.assertEqual(mark.status_code, 200)
                    self.assertIn("svg", mark.headers.get("content-type", "").lower())

                    font = client.get("/fonts/Geist-Variable.woff2")
                    self.assertEqual(font.status_code, 200)
                    self.assertGreater(len(font.content), 1024)
                    self.assertEqual(font.headers.get("cache-control"), "no-cache")

                    for bad_path in (
                        "/brand/nope.svg",
                        "/brand/%2e%2e/index.html",
                        "/brand/..%2findex.html",
                        "/fonts/nope.woff2",
                    ):
                        resp = client.get(bad_path)
                        self.assertEqual(resp.status_code, 404, f"Expected 404 for {bad_path}, got {resp.status_code}")
            finally:
                app.state.storage.close()


if __name__ == "__main__":
    unittest.main()
