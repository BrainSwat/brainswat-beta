"""Tests for Studio theme tokens (dark/light CSS variables, no hardcoded colors, toggle button & persistence)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import ma_studio

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
STYLES_CSS = STUDIO_STATIC / "styles.css"
INDEX_HTML = STUDIO_STATIC / "index.html"
JS_DIR = STUDIO_STATIC / "js"
I18N_JS = JS_DIR / "i18n.js"
THEME_JS = JS_DIR / "theme.js"

REQUIRED_TOKENS = {
    "--bg",
    "--panel",
    "--sunk",
    "--hover",
    "--ink",
    "--ink2",
    "--line",
    "--line2",
    "--rule",
    "--track",
    "--solid",
    "--on-solid",
    "--signal",
    "--signal-ink",
    "--ok",
    "--ok-bg",
    "--ok-ink",
    "--warn-bg",
    "--warn-ink",
    "--warn-line",
    "--danger",
    "--danger-bg",
    "--danger-ink",
    "--scrim",
    "--head",
    "--edge",
    "--agent",
    "--project",
    "--env",
}

DYNAMIC_CSS_VARS = {"--run-color", "--focus-color", "--visible-height", "--visible-top"}

DARK_BLOCK_RE = re.compile(r':root\s*,\s*\[data-theme="dark"\]\s*\{([^}]*)\}', re.S)
LIGHT_BLOCK_RE = re.compile(r'\[data-theme="light"\]\s*\{([^}]*)\}', re.S)
DECL_RE = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:\s*([^;]+);")
HEX_IN_CSS_VALUE_RE = re.compile(r"(?<=[:\s,(])#[0-9a-fA-F]{3,8}(?![0-9a-zA-Z_-])")
HEX_IN_JS_RE = re.compile(r"""(?<=[:\s"'`(,=])#[0-9a-fA-F]{3,8}(?![0-9a-zA-Z_-])""")
COLOR_FUNC_RE = re.compile(r"\b(?:rgba?|hsla?)\s*\(", re.I)


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _extract_theme_blocks(css: str) -> tuple[re.Match[str], re.Match[str]]:
    clean = _strip_css_comments(css)
    dark = DARK_BLOCK_RE.search(clean)
    light = LIGHT_BLOCK_RE.search(clean)
    assert dark is not None, "Dark theme block (:root, [data-theme=\"dark\"]) not found in styles.css"
    assert light is not None, "Light theme block ([data-theme=\"light\"]) not found in styles.css"
    return dark, light


def _parse_vars(block: str) -> dict[str, str]:
    return {name: val.strip() for name, val in DECL_RE.findall(block)}


def _relative_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = (int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))

    def channel(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _contrast_ratio(fg: str, bg: str) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def _find_modern_node() -> str | None:
    candidates: list[str] = []
    which_node = shutil.which("node")
    if which_node:
        candidates.append(which_node)
    try:
        import playwright  # type: ignore[import-not-found]

        driver_dir = Path(playwright.__file__).resolve().parent / "driver"
        bundled = driver_dir / ("node.exe" if sys.platform == "win32" else "node")
        if bundled.exists():
            candidates.append(str(bundled))
    except Exception:
        pass

    for path in candidates:
        try:
            proc = subprocess.run([path, "-v"], capture_output=True, text=True, check=False, timeout=5)
            m = re.match(r"v(\d+)\.", (proc.stdout or "").strip())
            if proc.returncode == 0 and m and int(m.group(1)) >= 16:
                return path
        except Exception:
            continue
    return None


NODE_BIN = _find_modern_node()


class ThemeTokensCssTests(unittest.TestCase):
    def test_dark_and_light_variable_sets_match_and_include_required_tokens(self) -> None:
        css = STYLES_CSS.read_text(encoding="utf-8")
        dark_match, light_match = _extract_theme_blocks(css)
        dark_vars = _parse_vars(dark_match.group(1))
        light_vars = _parse_vars(light_match.group(1))

        self.assertEqual(
            set(dark_vars.keys()),
            set(light_vars.keys()),
            f"Theme variable mismatch: dark-only={set(dark_vars) - set(light_vars)}, "
            f"light-only={set(light_vars) - set(dark_vars)}",
        )
        missing = REQUIRED_TOKENS - set(dark_vars.keys())
        self.assertFalse(missing, f"Missing required theme tokens: {sorted(missing)}")

        self.assertEqual(dark_vars["--signal"].lower(), "#ff6b00")
        self.assertEqual(light_vars["--signal"].lower(), "#ff6b00")
        self.assertEqual(dark_vars["--head-signal"].lower(), "#ff6b00")
        self.assertEqual(light_vars["--head-signal"].lower(), "#ff6b00")

        # Danger text vs danger background must meet WCAG AA (>= 4.5:1) in both themes
        for label, theme_vars in (("dark", dark_vars), ("light", light_vars)):
            ratio = _contrast_ratio(theme_vars["--danger-ink"], theme_vars["--danger-bg"])
            self.assertGreaterEqual(
                ratio,
                4.5,
                f"{label} danger contrast too low: {ratio:.2f}:1 "
                f"({theme_vars['--danger-ink']} on {theme_vars['--danger-bg']})",
            )

    def test_no_hardcoded_color_literals_outside_theme_blocks_in_styles_css(self) -> None:
        css = STYLES_CSS.read_text(encoding="utf-8")
        clean = _strip_css_comments(css)
        dark_match, light_match = _extract_theme_blocks(css)
        dark_vars = set(_parse_vars(dark_match.group(1)).keys())

        spans = sorted([dark_match.span(), light_match.span()])
        rest = clean[: spans[0][0]] + clean[spans[0][1] : spans[1][0]] + clean[spans[1][1] :]

        offenders: list[str] = []
        for idx, line in enumerate(rest.splitlines(), 1):
            for match in COLOR_FUNC_RE.finditer(line):
                offenders.append(f"L{idx}: {match.group(0)} in {line.strip()}")
            for match in HEX_IN_CSS_VALUE_RE.finditer(line):
                offenders.append(f"L{idx}: {match.group(0)} in {line.strip()}")

        self.assertEqual(offenders, [], "Found hardcoded color literals outside theme blocks:\n" + "\n".join(offenders))

        used_vars = set(re.findall(r"var\((--[a-zA-Z0-9_-]+)", rest))
        undefined = used_vars - dark_vars - DYNAMIC_CSS_VARS
        self.assertEqual(undefined, set(), f"Undefined CSS variables in styles.css: {sorted(undefined)}")

    def test_no_hardcoded_hex_or_rgb_colors_in_static_js(self) -> None:
        offenders: list[str] = []
        for js_path in sorted(JS_DIR.glob("*.js")):
            if js_path.name.startswith("vendor-"):
                continue
            for idx, line in enumerate(js_path.read_text(encoding="utf-8").splitlines(), 1):
                for match in HEX_IN_JS_RE.finditer(line):
                    offenders.append(f"{js_path.name}:L{idx}: {match.group(0)} in {line.strip()}")
                for match in COLOR_FUNC_RE.finditer(line):
                    offenders.append(f"{js_path.name}:L{idx}: {match.group(0)} in {line.strip()}")
        self.assertEqual(offenders, [], "Found hardcoded color literals in static/js/*.js:\n" + "\n".join(offenders))

    def test_index_html_has_theme_toggle_before_node_hub_and_no_color_literals(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        toggle_pos = html.find('id="btn-theme-toggle"')
        new_run_pos = html.find('id="btn-new-run"')
        self.assertGreater(toggle_pos, 0, "Theme toggle button (#btn-theme-toggle) missing from index.html")
        self.assertGreater(new_run_pos, toggle_pos, "Theme toggle button must be placed to the left of ＋ 派活")
        self.assertIn('aria-label="切换到白天模式"', html)
        self.assertIn("theme-icon-sun", html)
        self.assertIn("theme-icon-moon", html)

        theme_script_pos = html.find('src="/js/theme.js"')
        bootstrap_script_pos = html.find('src="/js/bootstrap.js"')
        self.assertGreater(theme_script_pos, 0, "/js/theme.js script tag missing from index.html")
        self.assertGreater(bootstrap_script_pos, theme_script_pos, "/js/theme.js must be loaded before /js/bootstrap.js")

        html_offenders: list[str] = []
        for idx, line in enumerate(html.splitlines(), 1):
            for match in HEX_IN_JS_RE.finditer(line):
                html_offenders.append(f"index.html:L{idx}: {match.group(0)} in {line.strip()}")
            for match in COLOR_FUNC_RE.finditer(line):
                html_offenders.append(f"index.html:L{idx}: {match.group(0)} in {line.strip()}")
        self.assertEqual(html_offenders, [], "Found hardcoded color literals in index.html:\n" + "\n".join(html_offenders))


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class ThemeToggleBehaviorTests(unittest.TestCase):
    def _run_theme_scenario(self, initial_stored: str | None, clicks: int) -> dict:
        script = f"""
const fs = require("fs");
const vm = require("vm");

const store = new Map();
const initial = {json.dumps(initial_stored)};
if (initial !== null) store.set("bswat-theme", initial);

const rootAttrs = {{}};
const btnAttrs = {{}};
const listeners = [];
const btn = {{
  dataset: {{}},
  setAttribute(k, v) {{ btnAttrs[k] = String(v); }},
  getAttribute(k) {{ return btnAttrs[k] ?? null; }},
  addEventListener(type, fn) {{ if (type === "click") listeners.push(fn); }},
}};

const sandbox = {{
  localStorage: {{
    getItem(k) {{ return store.has(k) ? store.get(k) : null; }},
    setItem(k, v) {{ store.set(k, String(v)); }},
  }},
  document: {{
    documentElement: {{
      setAttribute(k, v) {{ rootAttrs[k] = String(v); }},
      getAttribute(k) {{ return rootAttrs[k] ?? null; }},
    }},
    getElementById(id) {{ return id === "btn-theme-toggle" ? btn : null; }},
  }},
}};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(THEME_JS))}, "utf8"), sandbox);
// Calling initTheme() again (as bootstrap() does) must not duplicate click listeners
vm.runInContext("initTheme();", sandbox);

for (let i = 0; i < {clicks}; i++) {{
  for (const fn of listeners) fn();
}}

console.log(JSON.stringify({{
  dataTheme: rootAttrs["data-theme"] || null,
  ariaLabel: btnAttrs["aria-label"] || null,
  stored: store.has("bswat-theme") ? store.get("bswat-theme") : null,
  listenerCount: listeners.length,
}}));
"""
        proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
        if proc.returncode != 0:
            raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
        return json.loads(proc.stdout)

    def test_defaults_to_dark_and_toggles_with_localstorage_persistence(self) -> None:
        initial = self._run_theme_scenario(None, clicks=0)
        self.assertEqual(initial["dataTheme"], "dark")
        self.assertEqual(initial["ariaLabel"], "切换到白天模式")
        self.assertIsNone(initial["stored"])
        self.assertEqual(initial["listenerCount"], 1)

        after_one = self._run_theme_scenario(None, clicks=1)
        self.assertEqual(after_one["dataTheme"], "light")
        self.assertEqual(after_one["ariaLabel"], "切换到夜间模式")
        self.assertEqual(after_one["stored"], "light")

        after_two = self._run_theme_scenario(None, clicks=2)
        self.assertEqual(after_two["dataTheme"], "dark")
        self.assertEqual(after_two["ariaLabel"], "切换到白天模式")
        self.assertEqual(after_two["stored"], "dark")

    def test_restores_saved_light_theme_and_falls_back_on_invalid_value(self) -> None:
        restored = self._run_theme_scenario("light", clicks=0)
        self.assertEqual(restored["dataTheme"], "light")
        self.assertEqual(restored["ariaLabel"], "切换到夜间模式")
        self.assertEqual(restored["stored"], "light")

        fallback = self._run_theme_scenario("sepia", clicks=0)
        self.assertEqual(fallback["dataTheme"], "dark")
        self.assertEqual(fallback["ariaLabel"], "切换到白天模式")

    def test_follows_system_prefers_color_scheme_when_unset(self) -> None:
        script = f"""
const fs = require("fs"), vm = require("vm");
const rootAttrs = {{}};
const sandbox = {{
  window: {{ matchMedia: (q) => ({{ matches: q.includes("light") }}) }},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  document: {{
    documentElement: {{ setAttribute: (k, v) => {{ rootAttrs[k] = String(v); }}, getAttribute: (k) => rootAttrs[k] ?? null }},
    getElementById: () => null,
  }},
}};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(THEME_JS))}, "utf8"), sandbox);
console.log(JSON.stringify({{ dataTheme: rootAttrs["data-theme"] || null }}));
"""
        proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["dataTheme"], "light")

    def test_workspace_marker_for_an_empty_inbox_has_no_rule_of_its_own(self) -> None:
        # The marker goes on the whole run workspace: a class that also styles an element (as `.inbox-empty`
        # does: centred, small, grey) would restyle every conversation.
        inbox_js = (STUDIO_STATIC / "js" / "inbox.js").read_text(encoding="utf-8")
        marker = re.search(r'workspaceEl\?\.classList\.toggle\("([a-z-]+)"', inbox_js)
        self.assertIsNotNone(marker)
        css = STYLES_CSS.read_text(encoding="utf-8")
        self.assertIsNone(re.search(rf"(?m)^\.{re.escape(marker.group(1))}\s*[{{,]", css))
        self.assertIn(f".run-workspace.{marker.group(1)} .run-inbox-pane", css)


if __name__ == "__main__":
    unittest.main()
