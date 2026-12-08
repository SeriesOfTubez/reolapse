"""Tests for the RL-21 UI foundation (stdlib unittest): response security
headers, the no-inline rule that the CSP depends on, vendored-file integrity, the
accent palette rules, the legacy accent names, the spacing/type/radius scales and
the storage-runway wording.

The page's JavaScript logic is tested separately, with `node --test`, in
webapp/static/js/tests/ (CI job `ui-tests`).

    python -m unittest discover -s tests -v
"""

import colorsys
import hashlib
import math
import os
import re
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import common  # noqa: E402
import storage_stats  # noqa: E402
from webapp import app as webapp  # noqa: E402

STATIC = ROOT / "webapp" / "static"
INDEX = STATIC / "index.html"
APP_CSS = STATIC / "css" / "app.css"
APP_JS = STATIC / "js" / "app.js"
MODEL_JS = STATIC / "js" / "model.js"
VENDOR = STATIC / "vendor"

EXPECTED_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "media-src 'self'; connect-src 'self'; font-src 'self'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'")


def base_config(root, **webapp_extra):
    web = {"host": "127.0.0.1", "port": 8080}
    web.update(webapp_extra)
    return {
        "cameras": [{"name": "front", "host": "192.168.1.20", "channel": 0,
                     "username": "admin", "password": "${REOLINK_PASSWORD}"}],
        "capture": {"interval_seconds": 60},
        "storage": {"root": str(root)},
        "daily_video": {},
        "yearly": {},
        "webapp": web,
    }


class Env(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.data = self.tmp / "data"
        self.data.mkdir()
        (self.tmp / "state").mkdir()
        self.config_path = self.tmp / "config.yaml"
        env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.tmp / "state"),
                                           "REOLINK_PASSWORD": "x"})
        env.start()
        self.addCleanup(env.stop)

    def client(self, **webapp_extra):
        cfg = base_config(self.data, **webapp_extra)
        self.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        app = webapp.create_app(common.load_config(str(self.config_path)), self.config_path)
        return app.test_client()


# ---------------------------------------------------------------- colour maths

def hex_rgb(h):
    return [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]


def oklch_hue(h):
    r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in hex_rgb(h)]
    lc = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    lc, m, s = lc ** (1 / 3), m ** (1 / 3), s ** (1 / 3)
    a = 1.9779984951 * lc - 2.4285922050 * m + 0.4505937099 * s
    b2 = 0.0259040371 * lc + 0.7827717662 * m - 0.8086757660 * s
    return math.degrees(math.atan2(b2, a)) % 360


def hue_distance(a, b):
    d = abs(a - b) % 360
    return min(d, 360 - d)


def luminance(rgb):
    c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in rgb]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def contrast(rgb_a, rgb_b):
    hi, lo = sorted([luminance(rgb_a), luminance(rgb_b)], reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def hsl_rgb(h_deg, s_pct, l_pct):
    r, g, b = colorsys.hls_to_rgb(h_deg / 360, l_pct / 100, s_pct / 100)
    return [r, g, b]


# ------------------------------------------------------------------- css parse

def strip_comments(css):
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def css_blocks(css):
    """[(selector, body)] for the flat (non-nested) rules of the file. The
    @media / @font-face wrappers are walked into, which is all app.css needs."""
    css = strip_comments(css)
    out = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        out.append((m.group(1).strip(), m.group(2)))
    return out


def declarations(body):
    for part in body.split(";"):
        if ":" in part:
            prop, _, value = part.partition(":")
            yield prop.strip(), value.strip()


def custom_props(body):
    return {p: v for p, v in declarations(body) if p.startswith("--")}


def accent_blocks():
    """name -> custom properties, for each [data-accent="name"] rule."""
    out = {}
    for selector, body in css_blocks(APP_CSS.read_text(encoding="utf-8")):
        m = re.fullmatch(r':root\[data-theme="dark"\]\[data-accent="([a-z]+)"\]', selector)
        if m:
            out[m.group(1)] = custom_props(body)
    return out


def root_props():
    for selector, body in css_blocks(APP_CSS.read_text(encoding="utf-8")):
        if selector == ":root":
            return custom_props(body)
    raise AssertionError("no :root block in app.css")


def semantic_colours():
    props = root_props()
    return {k: props[f"--{k}"] for k in ("danger", "warning", "success", "info")}


# ================================================================== headers

class SecurityHeaders(Env):
    def check(self, resp, what):
        self.assertEqual(resp.headers.get("Content-Security-Policy"), EXPECTED_CSP, what)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff", what)
        self.assertEqual(resp.headers.get("Referrer-Policy"), "same-origin", what)

    def test_page_api_static_and_error_responses_all_carry_them(self):
        c = self.client()
        page = c.get("/")
        self.assertEqual(page.status_code, 200)
        self.check(page, "/")
        api = c.get("/api/videos")
        self.assertEqual(api.status_code, 200)
        self.check(api, "/api/videos")
        for path in ("/static/css/app.css", "/static/js/app.js", "/static/js/model.js",
                     "/static/logo.svg"):
            res = c.get(path)
            self.addCleanup(res.close)   # static files stream from an open handle
            self.assertEqual(res.status_code, 200, path)
            self.check(res, path)
        self.check(c.get("/no-such-route"), "404")

    def test_policy_has_no_unsafe_directive_and_no_wildcard(self):
        self.assertNotIn("unsafe", EXPECTED_CSP)
        self.assertNotIn("*", EXPECTED_CSP)
        self.assertEqual(webapp.SECURITY_HEADERS["Content-Security-Policy"], EXPECTED_CSP)



class _ScriptCollector(HTMLParser):
    """Collects every <script> with its attributes and body. A real HTML parser,
    so `</script >` and other end-tag spellings browsers accept are handled."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.scripts, self._cur = [], None

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._cur = [dict(attrs), ""]

    def handle_data(self, data):
        if self._cur is not None:
            self._cur[1] += data

    def handle_endtag(self, tag):
        if tag == "script" and self._cur is not None:
            self.scripts.append(tuple(self._cur))
            self._cur = None

    def close(self):
        super().close()
        if self._cur is not None:          # unterminated <script>: still count it
            self.scripts.append(tuple(self._cur))
            self._cur = None


def _scripts(html):
    p = _ScriptCollector()
    p.feed(html)
    p.close()
    return p.scripts


# ============================================================ no inline code

class NoInlineCode(Env):
    def test_index_html_is_markup_only(self):
        html = INDEX.read_text(encoding="utf-8")
        self.assertNotIn("<style", html)
        scripts = _scripts(html)
        self.assertEqual(len(scripts), 2)   # model.js + app.js; proves the parser saw them
        for attrs, body in scripts:
            self.assertEqual(body.strip(), "", "inline script body")
            self.assertTrue(attrs.get("src"), "script without src")
        self.assertNotRegex(html, r"\sstyle\s*=")
        self.assertNotRegex(html, r"\son[a-z]+\s*=", "inline event handler")
        self.assertNotIn("javascript:", html.lower())

    def test_served_page_is_markup_only_too(self):
        html = self.client().get("/").get_data(as_text=True)
        self.assertNotIn("<style", html)
        self.assertNotRegex(html, r"\sstyle\s*=")
        self.assertNotRegex(html, r"\son[a-z]+\s*=")

    def test_assets_are_versioned_and_exist(self):
        raw = INDEX.read_text(encoding="utf-8")
        self.assertEqual(raw.count("?v=__ASSET_VERSION__"), 4)
        served = self.client().get("/").get_data(as_text=True)
        self.assertNotIn("__ASSET_VERSION__", served)
        self.assertNotIn("__ACCENT__", served)
        urls = re.findall(r'(?:href|src)="(/static/[^"?]+)\?v=([^"]+)"', served)
        self.assertEqual(len(urls), 4)
        order = [u for u, _ in urls]
        self.assertEqual([Path(u).name for u in order],
                         ["bulma-no-helpers.min.css", "app.css", "model.js", "app.js"])
        for url, version in urls:
            self.assertEqual(version, common.APP_VERSION)
            self.assertTrue((ROOT / "webapp" / url.lstrip("/")).is_file(), url)

    def test_app_js_builds_no_inline_handlers_or_styles(self):
        js = APP_JS.read_text(encoding="utf-8")
        self.assertNotRegex(js, r'\son[a-z]+=["\']', "on*= attribute in a markup string")
        self.assertNotRegex(js, r'style\s*=\s*["\\]', 'style="..." in a markup string')
        self.assertNotIn("setAttribute(\"style\"", js)
        self.assertNotIn(".cssText", js)

    def test_innerhtml_only_gets_static_strings(self):
        """innerHTML is for fixed markup. Anything with server or config data
        (errors, camera names, labels, forecast text) goes through textContent
        or createElement."""
        for path in (APP_JS, MODEL_JS):
            js = path.read_text(encoding="utf-8")
            for m in re.finditer(r"\.(?:innerHTML|outerHTML)\s*(\+?=)\s*(.*)", js):
                value = m.group(2).strip()
                line = js[:m.start()].count("\n") + 1
                self.assertEqual(m.group(1), "=", f"{path.name}:{line} appends markup")
                self.assertRegex(value, r'^(""|`[^`$]*`);?$|^`[^`$]*$',
                                 f"{path.name}:{line} innerHTML is not a static string: {value[:60]}")
            self.assertNotIn("insertAdjacentHTML", js)
            self.assertNotIn("document.write", js)

    def test_multiline_innerhtml_templates_have_no_interpolation(self):
        js = APP_JS.read_text(encoding="utf-8")
        for m in re.finditer(r"\.innerHTML\s*=\s*`([^`]*)`", js):
            self.assertNotIn("${", m.group(1),
                             f"line {js[:m.start()].count(chr(10)) + 1}: interpolated innerHTML")


# ============================================================ vendored files

class Vendor(unittest.TestCase):
    def table(self):
        rows = {}
        text = (VENDOR / "VENDOR.md").read_text(encoding="utf-8")
        for line in text.splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 5 and cells[0].startswith("`") and re.fullmatch(r"`[0-9a-f]{64}`", cells[4]):
                rows[cells[0].strip("`")] = cells[4].strip("`")
        return rows

    def test_every_vendored_file_matches_its_recorded_hash(self):
        rows = self.table()
        self.assertGreaterEqual(len(rows), 5)
        for rel, expected in rows.items():
            path = VENDOR / rel
            self.assertTrue(path.is_file(), f"{rel} listed in VENDOR.md but missing")
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), expected, rel)

    def test_no_vendored_file_is_missing_from_the_table(self):
        rows = set(self.table())
        on_disk = {p.relative_to(VENDOR).as_posix() for p in VENDOR.rglob("*")
                   if p.is_file() and p.name != "VENDOR.md"}
        self.assertEqual(on_disk, rows)

    def test_each_package_ships_its_licence(self):
        rows = set(self.table())
        self.assertIn("bulma-1.0.4/LICENSE", rows)
        self.assertIn("geist-1.9.2/LICENSE.txt", rows)

    def test_each_vendored_file_is_referenced_by_the_page_or_the_css(self):
        used = INDEX.read_text(encoding="utf-8") + APP_CSS.read_text(encoding="utf-8")
        for rel in self.table():
            if "LICENSE" in rel:
                continue
            self.assertIn(Path(rel).name, used, f"{rel} is vendored but nothing loads it")


# ===================================================================== accent

class AccentPalette(unittest.TestCase):
    def test_css_has_exactly_the_accents_the_server_offers(self):
        self.assertEqual(set(accent_blocks()), set(webapp.ACCENT_COLORS))
        self.assertEqual(len(webapp.ACCENT_COLORS), 9)
        self.assertEqual(webapp.DEFAULT_ACCENT, "indigo")

    def test_semantic_hues_are_the_ones_the_design_was_measured_against(self):
        sem = semantic_colours()
        expected = {"danger": 27, "warning": 87, "success": 159, "info": 213}
        for name, hue in expected.items():
            self.assertLess(hue_distance(oklch_hue(sem[name]), hue), 1.0, name)

    def test_every_accent_is_at_least_25_degrees_from_every_semantic_hue(self):
        sem = {k: oklch_hue(v) for k, v in semantic_colours().items()}
        for name, props in accent_blocks().items():
            hue = oklch_hue(props["--accent"])
            for sname, shue in sem.items():
                self.assertGreaterEqual(
                    hue_distance(hue, shue), 25,
                    f"accent {name} (hue {hue:.0f}) is too close to {sname} ({shue:.0f})")

    def test_text_on_every_accent_is_readable(self):
        for name, props in accent_blocks().items():
            ratio = contrast(hex_rgb(props["--accent-on"]), hex_rgb(props["--accent"]))
            self.assertGreaterEqual(ratio, 4.5, f"{name}: {ratio:.2f}")

    def test_css_server_and_js_agree_on_each_accent_colour(self):
        js = MODEL_JS.read_text(encoding="utf-8")
        js_hex = dict(re.findall(r'(\w+):\s*"(#[0-9a-f]{6})"',
                                 re.search(r"const ACCENT_HEX = \{(.*?)\};", js, re.S).group(1)))
        self.assertEqual(js_hex, webapp.ACCENT_COLORS)
        for name, props in accent_blocks().items():
            self.assertEqual(props["--accent"], webapp.ACCENT_COLORS[name], name)

    def test_bulma_primary_and_link_are_the_accent_in_hsl(self):
        for name, props in accent_blocks().items():
            target = hex_rgb(props["--accent"])
            for role in ("primary", "link"):
                h = float(props[f"--bulma-{role}-h"].removesuffix("deg"))
                s = float(props[f"--bulma-{role}-s"].removesuffix("%"))
                lt = float(props[f"--bulma-{role}-l"].removesuffix("%"))
                got = hsl_rgb(h, s, lt)
                for a, b in zip(got, target):
                    self.assertLess(abs(a - b) * 255, 1.5, f"{name} {role}")

    def test_bulma_semantic_colours_match_the_tokens(self):
        dark = {}
        for selector, body in css_blocks(APP_CSS.read_text(encoding="utf-8")):
            if selector == ':root[data-theme="dark"]':
                dark = custom_props(body)
        for role, hexv in semantic_colours().items():
            target = hex_rgb(hexv)
            h = float(dark[f"--bulma-{role}-h"].removesuffix("deg"))
            s = float(dark[f"--bulma-{role}-s"].removesuffix("%"))
            lt = float(dark[f"--bulma-{role}-l"].removesuffix("%"))
            for a, b in zip(hsl_rgb(h, s, lt), target):
                self.assertLess(abs(a - b) * 255, 1.5, role)

    def test_hint_text_is_readable_on_every_surface_for_every_accent(self):
        props = root_props()
        sat = float(props["--sat"].removesuffix("%"))

        def lightness(token):
            return float(re.search(r"(\d+(?:\.\d+)?)%\)$", props[token]).group(1))

        for name, block in accent_blocks().items():
            hue = float(block["--hue"])
            fg = hsl_rgb(hue, sat, lightness("--text-3"))
            for surface in ("--surface-0", "--surface-1", "--surface-2"):
                bg = hsl_rgb(hue, sat, lightness(surface))
                ratio = contrast(fg, bg)
                self.assertGreaterEqual(ratio, 4.5, f"{name}: hint on {surface} = {ratio:.2f}")

    def test_accent_hue_tint_matches_the_accent(self):
        for name, props in accent_blocks().items():
            h, _, _ = colorsys.rgb_to_hls(*hex_rgb(props["--accent"]))
            self.assertLess(hue_distance(float(props["--hue"]), h * 360), 1.0, name)


class LegacyAccents(Env):
    def test_every_old_name_still_validates_and_maps_to_a_current_accent(self):
        old = {"purple": "violet", "amber": "tangerine", "green": "teal",
               "red": "tangerine", "yellow": "lime", "blue": "blue"}
        for name, expected in old.items():
            cfg = base_config(self.data, accent_color=name)
            problems = [p for p in webapp.validate_config(cfg) if "accent" in p]
            self.assertEqual(problems, [], name)
            self.assertEqual(webapp.resolve_accent(name), expected, name)
            self.assertIn(webapp.resolve_accent(name), webapp.ACCENT_COLORS)
        self.assertEqual(webapp.LEGACY_ACCENTS,
                         {k: v for k, v in old.items() if k != "blue"})

    def test_each_old_name_maps_to_the_current_accent_nearest_in_hue(self):
        """Old accent names remap to the closest match. The old
        hexes are the pre-0.7.0 palette; the nearest current accent by OKLCH
        hue must be the one LEGACY_ACCENTS names (graphite has no hue and is
        never a target)."""
        old_hex = {"amber": "#f2a94e", "green": "#6fcf97", "red": "#f2705b",
                   "purple": "#b18cf2", "yellow": "#e8d44a"}
        hued = {n: oklch_hue(h) for n, h in webapp.ACCENT_COLORS.items() if n != "graphite"}
        for name, hexv in old_hex.items():
            hue = oklch_hue(hexv)
            nearest = min(hued, key=lambda n: hue_distance(hue, hued[n]))
            self.assertEqual(webapp.LEGACY_ACCENTS[name], nearest, name)

    def test_current_names_validate(self):
        for name in webapp.ACCENT_COLORS:
            cfg = base_config(self.data, accent_color=name)
            self.assertEqual([p for p in webapp.validate_config(cfg) if "accent" in p], [])

    def test_unknown_names_are_still_rejected(self):
        for name in ("pink", "sky", "coral", "#ff0000", "Indigo", "<b>"):
            cfg = base_config(self.data, accent_color=name)
            problems = [p for p in webapp.validate_config(cfg) if "accent" in p]
            self.assertEqual(len(problems), 1, name)

    def test_js_legacy_map_matches_the_server(self):
        js = MODEL_JS.read_text(encoding="utf-8")
        body = re.search(r"const LEGACY_ACCENTS = \{(.*?)\};", js, re.S).group(1)
        self.assertEqual(dict(re.findall(r"(\w+):\s*\"(\w+)\"", body)), webapp.LEGACY_ACCENTS)

    def test_config_endpoint_lists_the_new_names(self):
        c = self.client()
        res = c.get("/api/config")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["accent_colors"], list(webapp.ACCENT_COLORS))

    def served(self, **webapp_extra):
        html = self.client(**webapp_extra).get("/").get_data(as_text=True)
        return re.search(r'<html[^>]* data-accent="([^"]*)"', html).group(1)

    def test_data_accent_for_new_legacy_and_missing_values(self):
        self.assertEqual(self.served(accent_color="blue"), "blue")
        self.assertEqual(self.served(accent_color="orchid"), "orchid")
        self.assertEqual(self.served(accent_color="purple"), "violet")
        self.assertEqual(self.served(accent_color="amber"), "tangerine")
        self.assertEqual(self.served(accent_color="green"), "teal")
        self.assertEqual(self.served(accent_color="graphite"), "graphite")
        self.assertEqual(self.served(), "indigo")                      # key absent
        self.assertEqual(self.served(accent_color=None), "indigo")      # key present, empty

    def test_data_accent_never_echoes_raw_config_text(self):
        """validate_config rejects a bad name on save, but a hand-edited file or
        an older release could still hold one; it must not reach the HTML."""
        cfg = base_config(self.data, accent_color='"><script>alert(1)</script>')
        app = webapp.create_app(cfg, None)
        html = app.test_client().get("/").get_data(as_text=True)
        self.assertEqual(re.search(r'<html[^>]* data-accent="([^"]*)"', html).group(1), "indigo")
        self.assertNotIn("alert(1)", html)

    def test_page_has_no_injected_style_block_any_more(self):
        html = self.client(accent_color="blue").get("/").get_data(as_text=True)
        self.assertNotIn("<style", html)
        self.assertNotIn("--accent:", html)


# =================================================================== scales

# (property, value) pairs allowed off the scale, each with the reason.
OFF_SCALE_ALLOWLIST = {
    # 24 hour-cells share a strip about 600px wide; a 4px gap would eat 92px of it.
    ("gap", "1px"),
}

SPACING = {0, 4, 8, 12, 16, 24, 32}
FONT_SIZES = {12, 13, 15, 20}
RADII = {0, 4, 6, 8, 12}

SPACING_PROPS = re.compile(r"^(padding|margin)(-(top|right|bottom|left|inline|block)(-(start|end))?)?$"
                           r"|^(gap|row-gap|column-gap)$")
RADIUS_PROPS = re.compile(r"^border(-(top|bottom)-(left|right))?-radius$")


def px_values(value):
    return [float(x) for x in re.findall(r"(-?\d+(?:\.\d+)?)px", value)]


class Scales(unittest.TestCase):
    def test_no_off_scale_px_in_spacing_type_or_radius(self):
        problems = []
        for selector, body in css_blocks(APP_CSS.read_text(encoding="utf-8")):
            if selector.startswith("@font-face"):
                continue
            for prop, value in declarations(body):
                if SPACING_PROPS.match(prop):
                    allowed = SPACING
                elif prop == "font-size":
                    allowed = FONT_SIZES
                elif RADIUS_PROPS.match(prop):
                    allowed = RADII
                else:
                    continue
                if (prop, value) in OFF_SCALE_ALLOWLIST:
                    continue
                for px in px_values(value):
                    if px not in allowed:
                        problems.append(f"{selector} {{ {prop}: {value} }}")
        self.assertEqual(problems, [])

    def test_allowlist_entries_are_all_in_use(self):
        text = strip_comments(APP_CSS.read_text(encoding="utf-8"))
        for prop, value in OFF_SCALE_ALLOWLIST:
            self.assertRegex(text, rf"{re.escape(prop)}:\s*{re.escape(value)}\s*;",
                             "stale allowlist entry")

    def test_tokens_are_on_the_scale(self):
        props = root_props()
        tokens = {"space": SPACING, "fs": FONT_SIZES, "radius": RADII}
        for name, value in props.items():
            m = re.match(r"--(space|fs|radius)-(?!pill)", name)
            if m:
                self.assertIn(px_values(value)[0], tokens[m.group(1)], f"{name}: {value}")
        self.assertNotIn("--space-5", props, "20px spacing step was dropped")
        self.assertNotIn("--space-5", APP_CSS.read_text(encoding="utf-8"))

    def test_no_text_below_12px_and_weights_are_400_500_600(self):
        text = re.sub(r"@font-face\s*\{[^}]*\}", "", strip_comments(APP_CSS.read_text(encoding="utf-8")))
        for px in re.findall(r"font-size:\s*(\d+(?:\.\d+)?)px", text):
            self.assertGreaterEqual(float(px), 12)
        for w in re.findall(r"font-weight:\s*(\d+)", text):
            self.assertIn(int(w), (400, 500, 600))

    def test_font_faces_are_swap_and_point_at_vendored_files(self):
        css = strip_comments(APP_CSS.read_text(encoding="utf-8"))
        faces = re.findall(r"@font-face\s*\{([^}]*)\}", css)
        self.assertEqual(len(faces), 2)
        for face in faces:
            self.assertIn("font-display: swap", face)
            url = re.search(r'url\("\.\./(vendor/[^"]+)"\)', face).group(1)
            self.assertTrue((STATIC / url).is_file(), url)


# ================================================================ duration

class Phase3Shell(Env):
    """RL-21 phase 3: the dialog, the toast stack, the nav and the motion rules."""

    def test_served_page_has_the_dialog_the_toast_stack_and_one_main_nav(self):
        html = self.client().get("/").get_data(as_text=True)
        # The shared confirm dialog, plus the video player (RL-25), which has to
        # stay open underneath a confirm (Delete asks first).
        self.assertEqual(html.count("<dialog"), 2)
        self.assertIn('<dialog id="player-dialog"', html)
        self.assertIn('id="toasts"', html)
        self.assertIn('role="region"', html)
        self.assertEqual(len(re.findall(r'<nav[^>]*aria-label="Main"', html)), 1)
        self.assertNotIn('id="view-select"', html)

    def test_the_dialog_is_labelled_and_has_both_buttons(self):
        html = INDEX.read_text(encoding="utf-8")
        self.assertRegex(html, r'<dialog id="dialog"[^>]*aria-labelledby="dialog-title"')
        self.assertIn('id="dialog-ok"', html)
        self.assertIn('id="dialog-cancel"', html)

    def test_no_native_confirm_or_alert_is_left(self):
        code = re.sub(r"//[^\n]*", "", APP_JS.read_text(encoding="utf-8"))
        self.assertEqual(re.findall(r"(?<![\w.])(?:confirm|alert)\(", code), [])

    def test_dialog_and_toast_motion_has_a_reduced_motion_escape(self):
        css = APP_CSS.read_text(encoding="utf-8")
        for name in ("dialog-in", "dialog-out", "toast-in", "toast-out"):
            self.assertIn("@keyframes " + name, css)
        self.assertRegex(css, r"\.dialog\[open\]\s*\{[^}]*animation:\s*dialog-in 180ms ease-out")
        self.assertRegex(css, r"\.dialog\.is-closing\s*\{[^}]*animation:\s*dialog-out 120ms")
        reduced = css[css.index("prefers-reduced-motion: reduce"):]
        self.assertIn("animation-duration: 0.01ms !important", reduced)
        # JS skips its own timers too.
        self.assertIn("prefers-reduced-motion: reduce", APP_JS.read_text(encoding="utf-8"))

    def test_nav_below_1024px_scrolls_and_never_wraps(self):
        css = APP_CSS.read_text(encoding="utf-8")
        block = css[css.index("@media (max-width: 1023px)"):]
        block = block[:block.index("}\n}") + 3]
        self.assertIn("overflow-x: auto", block)
        self.assertRegex(css, r"\.main-nav a\s*\{[^}]*white-space:\s*nowrap")

    def test_the_accent_is_not_used_for_forecast_or_storage_decoration(self):
        css = APP_CSS.read_text(encoding="utf-8")
        for selector in (".forecast-success", ".forecast-warning", ".forecast-danger",
                         ".fc-meter > span", ".fc-rec-btn"):
            m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
            self.assertTrue(m, selector)
            self.assertNotRegex(m.group(1), r"var\(--accent\)", selector)

    def test_wiki_and_changelog_no_longer_say_mqtt_needs_a_capture_restart(self):
        for rel in ("CHANGELOG.md", "config.example.yaml", "wiki/Home-Assistant.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"take effect after capture restarts", rel)


class HumanDuration(unittest.TestCase):
    def test_short_spans(self):
        self.assertEqual(storage_stats._human_duration(0.5), "~12 hours")
        self.assertEqual(storage_stats._human_duration(3), "~3 days")
        self.assertEqual(storage_stats._human_duration(59), "~59 days")
        self.assertEqual(storage_stats._human_duration(90), "~3 months")
        self.assertEqual(storage_stats._human_duration(729), "~24 months")

    def test_years_keep_one_decimal_below_ten(self):
        self.assertEqual(storage_stats._human_duration(730), "~2.0 years")
        self.assertEqual(storage_stats._human_duration(1000), "~2.7 years")
        self.assertEqual(storage_stats._human_duration(3000), "~8.2 years")

    def test_ten_years_and_up_are_whole_years(self):
        self.assertEqual(storage_stats._human_duration(3650), "~10 years")
        self.assertEqual(storage_stats._human_duration(5000), "~14 years")
        self.assertEqual(storage_stats._human_duration(1558.1 * 365), "~1,558 years")
        self.assertNotIn(".", storage_stats._human_duration(100000))


if __name__ == "__main__":
    unittest.main()
