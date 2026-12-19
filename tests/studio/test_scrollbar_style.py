"""Tests for Studio global, theme-aware scrollbar styling in styles.css."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import ma_studio

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
STYLES_CSS = STUDIO_STATIC / "styles.css"

DARK_BLOCK_RE = re.compile(r':root\s*,\s*\[data-theme="dark"\]\s*\{([^}]*)\}', re.S)
LIGHT_BLOCK_RE = re.compile(r'\[data-theme="light"\]\s*\{([^}]*)\}', re.S)
DECL_RE = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:\s*([^;]+);")
HEX_COLOR_RE = re.compile(r"(?<=[:\s,(])#[0-9a-fA-F]{3,8}(?![0-9a-zA-Z_-])")
COLOR_FUNC_RE = re.compile(r"\b(?:rgba?|hsla?)\s*\(", re.I)


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _extract_rule_body(css: str, selector: str) -> str | None:
    pattern = re.compile(rf"(?:^|[\s}}]){re.escape(selector)}\s*\{{([^}}]*)\}}", re.S)
    match = pattern.search(css)
    return match.group(1) if match else None


def _parse_theme_vars(css: str) -> tuple[dict[str, str], dict[str, str]]:
    clean = _strip_comments(css)
    dark = DARK_BLOCK_RE.search(clean)
    light = LIGHT_BLOCK_RE.search(clean)
    assert dark is not None, "Dark theme block not found"
    assert light is not None, "Light theme block not found"
    dark_vars = {k: v.strip() for k, v in DECL_RE.findall(dark.group(1))}
    light_vars = {k: v.strip() for k, v in DECL_RE.findall(light.group(1))}
    return dark_vars, light_vars


class StudioScrollbarStyleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.css = _strip_comments(STYLES_CSS.read_text(encoding="utf-8"))
        self.dark_vars, self.light_vars = _parse_theme_vars(self.css)

    def test_webkit_scrollbar_rules_defined_globally(self) -> None:
        base = _extract_rule_body(self.css, "::-webkit-scrollbar")
        self.assertIsNotNone(base, "Global ::-webkit-scrollbar rule is missing")
        assert base is not None
        self.assertRegex(base, r"\bwidth\s*:\s*\d+px\s*;")
        self.assertRegex(base, r"\bheight\s*:\s*\d+px\s*;")

        track = _extract_rule_body(self.css, "::-webkit-scrollbar-track")
        self.assertIsNotNone(track, "::-webkit-scrollbar-track rule is missing")
        assert track is not None
        self.assertRegex(track, r"\bbackground(?:-color)?\s*:\s*transparent\s*;")

        thumb = _extract_rule_body(self.css, "::-webkit-scrollbar-thumb")
        self.assertIsNotNone(thumb, "::-webkit-scrollbar-thumb rule is missing")
        assert thumb is not None
        self.assertRegex(thumb, r"\bbackground-color\s*:\s*var\(--[a-zA-Z0-9_-]+\)\s*;")
        self.assertRegex(thumb, r"\bborder-radius\s*:")

        thumb_hover = _extract_rule_body(self.css, "::-webkit-scrollbar-thumb:hover")
        self.assertIsNotNone(thumb_hover, "::-webkit-scrollbar-thumb:hover rule is missing")
        assert thumb_hover is not None
        self.assertRegex(thumb_hover, r"\bbackground-color\s*:\s*var\(--[a-zA-Z0-9_-]+\)\s*;")

        thumb_active = _extract_rule_body(self.css, "::-webkit-scrollbar-thumb:active")
        self.assertIsNotNone(thumb_active, "::-webkit-scrollbar-thumb:active rule is missing")
        assert thumb_active is not None
        self.assertRegex(thumb_active, r"\bbackground-color\s*:\s*var\(--[a-zA-Z0-9_-]+\)\s*;")

        corner = _extract_rule_body(self.css, "::-webkit-scrollbar-corner")
        self.assertIsNotNone(corner, "::-webkit-scrollbar-corner rule is missing")
        assert corner is not None
        self.assertRegex(corner, r"\bbackground(?:-color)?\s*:\s*transparent\s*;")

    def test_standard_scrollbar_fallback_for_non_webkit_browsers(self) -> None:
        supports_match = re.search(
            r"@supports\s+not\s+selector\(::-webkit-scrollbar\)\s*\{(.*?)\}\s*\}",
            self.css,
            flags=re.S,
        )
        self.assertIsNotNone(
            supports_match,
            "Standard scrollbar-width/scrollbar-color fallback should be wrapped in @supports not selector(::-webkit-scrollbar)",
        )
        assert supports_match is not None
        block = supports_match.group(1)
        self.assertRegex(block, r"\bscrollbar-width\s*:\s*thin\s*;")
        self.assertRegex(block, r"\bscrollbar-color\s*:\s*var\(--[a-zA-Z0-9_-]+\)\s+transparent\s*;")

    def test_scrollbar_rules_are_theme_aware_and_use_no_hardcoded_colors(self) -> None:
        scrollbar_bodies = [
            _extract_rule_body(self.css, sel) or ""
            for sel in (
                "::-webkit-scrollbar",
                "::-webkit-scrollbar-track",
                "::-webkit-scrollbar-thumb",
                "::-webkit-scrollbar-thumb:hover",
                "::-webkit-scrollbar-thumb:active",
                "::-webkit-scrollbar-corner",
            )
        ]
        supports_match = re.search(
            r"@supports\s+not\s+selector\(::-webkit-scrollbar\)\s*\{(.*?)\}\s*\}",
            self.css,
            flags=re.S,
        )
        if supports_match:
            scrollbar_bodies.append(supports_match.group(1))

        combined = "\n".join(scrollbar_bodies)
        self.assertEqual(HEX_COLOR_RE.findall(combined), [], "Hardcoded hex colors are forbidden in scrollbar rules")
        self.assertEqual(COLOR_FUNC_RE.findall(combined), [], "Hardcoded rgb/hsl colors are forbidden in scrollbar rules")

        used_vars = set(re.findall(r"var\((--[a-zA-Z0-9_-]+)\)", combined))
        self.assertTrue(used_vars, "Scrollbar rules must reference theme CSS variables")
        for var_name in sorted(used_vars):
            self.assertIn(var_name, self.dark_vars, f"{var_name} missing from dark theme")
            self.assertIn(var_name, self.light_vars, f"{var_name} missing from light theme")
            self.assertNotEqual(
                self.dark_vars[var_name].lower(),
                self.light_vars[var_name].lower(),
                f"{var_name} should adapt between dark and light themes",
            )
            self.assertNotEqual(
                self.dark_vars[var_name].lower(),
                self.dark_vars["--panel"].lower(),
                f"{var_name} must contrast with dark --panel",
            )
            self.assertNotEqual(
                self.light_vars[var_name].lower(),
                self.light_vars["--panel"].lower(),
                f"{var_name} must contrast with light --panel",
            )


if __name__ == "__main__":
    unittest.main()
