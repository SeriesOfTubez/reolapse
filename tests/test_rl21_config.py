"""RL-21 Phase 2 (Config page) tests that need Python: the server half of the
edit-in-place save, and source-level checks on the page code that the browser
checks depend on. The pure rules (section routing, dependent fields, hint
splitting, the unsaved count) are in webapp/static/js/tests/config.test.js.

    python -m unittest tests.test_rl21_config -v
"""

import re
import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_rl21_ui import APP_CSS, APP_JS, Env, css_blocks, declarations, strip_comments  # noqa: E402


def function_text(js, name):
    """The source of top-level `function name(...) { ... }` (brace matched, strings skipped)."""
    m = re.search(rf"^(?:async )?function {name}\(", js, re.M)
    assert m, f"function {name} not found"
    i = js.index("{", m.end())
    depth, j = 0, i
    while True:
        c = js[j]
        if c in "\"'`":
            q = c
            j += 1
            while js[j] != q:
                j += 2 if js[j] == "\\" else 1
        elif c == "/" and js[j:j + 2] == "//":
            j = js.index("\n", j)
            continue
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return js[m.start():j + 1]
        j += 1


class ServerSideEditInPlace(Env):
    """What the page does: GET the config, edit it in place, POST the same object.
    Keys the form has no control for must come back out of the file untouched."""

    UNKNOWN = {
        "cameras.0.ptz_home": {"preset": 3, "quarantine_minutes": 7},
        "events_video.force_tags": ["lunar-eclipse"],
        "events_video.deflicker_by_tag": {"snow": 10},
        "events_video.gap_minutes_by_tag": {"storm": 45, "snow": 90},
        "future_unknown_section": {"keep_me": [1, 2, 3]},
    }

    def _client_with_unknown_keys(self):
        client = self.client()
        cfg = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        cfg["cameras"][0]["ptz_home"] = self.UNKNOWN["cameras.0.ptz_home"]
        cfg["events"] = {"weather_enabled": True, "poll_minutes": 7, "burst_tags": ["storm", "wind"],
                         "wind_gust_kmh": 45, "zip": "12345"}
        cfg["events_video"] = {"tags": ["storm"], "fps": 30,
                               "force_tags": self.UNKNOWN["events_video.force_tags"],
                               "deflicker_by_tag": self.UNKNOWN["events_video.deflicker_by_tag"],
                               "gap_minutes_by_tag": self.UNKNOWN["events_video.gap_minutes_by_tag"]}
        cfg["mqtt"] = {"enabled": False, "host": "192.168.1.20", "tls": True, "tls_ca": "/etc/ssl/ca.pem"}
        cfg["future_unknown_section"] = self.UNKNOWN["future_unknown_section"]
        self.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        return client, cfg

    def _get(self, client):
        res = client.get("/api/config")
        self.assertEqual(res.status_code, 200)
        return res.get_json()["config"]

    def test_save_changes_what_was_edited_and_nothing_else(self):
        client, original = self._client_with_unknown_keys()
        edited = self._get(client)
        # The precondition: the unknown keys really reach the browser's copy.
        self.assertEqual(edited["cameras"][0]["ptz_home"], self.UNKNOWN["cameras.0.ptz_home"])
        self.assertEqual(edited["future_unknown_section"], {"keep_me": [1, 2, 3]})
        edited["capture"]["interval_seconds"] = 45          # what a Capture edit does
        edited["events"]["weather_enabled"] = False         # hides the weather fields in the UI
        res = client.post("/api/config", json=edited)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))

        saved = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        # Unknown keys survive, value for value.
        self.assertEqual(saved["cameras"][0]["ptz_home"], self.UNKNOWN["cameras.0.ptz_home"])
        for path in ("events_video.force_tags", "events_video.deflicker_by_tag",
                     "events_video.gap_minutes_by_tag", "future_unknown_section"):
            node = saved
            for part in path.split("."):
                node = node[part]
            self.assertEqual(node, self.UNKNOWN[path], path)
        # Fields hidden by a switch keep their values (weather off, MQTT off with TLS left on).
        self.assertEqual(saved["events"]["poll_minutes"], 7)
        self.assertEqual(saved["events"]["burst_tags"], ["storm", "wind"])
        self.assertEqual(saved["events"]["wind_gust_kmh"], 45)
        self.assertEqual(saved["mqtt"], original["mqtt"])
        # Exactly the two edits differ.
        expected = yaml.safe_load(yaml.safe_dump(original))
        expected["capture"]["interval_seconds"] = 45
        expected["events"]["weather_enabled"] = False
        self.assertEqual(saved, expected)

    def test_a_refused_save_leaves_the_file_alone_and_lists_the_problems(self):
        client, _ = self._client_with_unknown_keys()
        before = self.config_path.read_text(encoding="utf-8")
        edited = self._get(client)
        edited["webapp"]["accent_color"] = "not-a-colour"
        res = client.post("/api/config", json=edited)
        self.assertEqual(res.status_code, 400)
        body = res.get_json()
        self.assertEqual(body["error"], "validation failed")      # what the footer's notification shows
        self.assertTrue(body["problems"] and all(isinstance(p, str) for p in body["problems"]))
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)


class ConfigPageSource(unittest.TestCase):
    def setUp(self):
        self.js = APP_JS.read_text(encoding="utf-8")
        self.css = APP_CSS.read_text(encoding="utf-8")

    def test_save_is_the_pages_one_primary_button_and_starts_disabled(self):
        primaries = [m.start() for m in re.finditer(r"is-primary", self.js)]
        self.assertEqual(len(primaries), 3, "the Unlock button on the locked screen, Save, and the "
                                            "player's Download button (RL-25)")
        save = function_text(self.js, "renderConfigForm")
        self.assertEqual(save.count("is-primary"), 1)
        m = re.search(r'const saveBtn = h\("button", \{([^}]*)\}\)', save)
        self.assertTrue(m, "Save button not found")
        self.assertIn('id: "cfg-save"', m.group(1))
        self.assertIn("is-primary", m.group(1))
        self.assertIn("disabled: true", m.group(1))
        # ...and it follows the dirty count, so it is enabled only while there is something to save.
        self.assertRegex(function_text(self.js, "updateCfgDirty"), r"save\.disabled = M\.saveDisabled\(n, ")

    def test_validation_problems_go_in_a_danger_notification_above_the_buttons(self):
        form = function_text(self.js, "renderConfigForm")
        self.assertIn('class: "notification is-danger"', form)
        self.assertRegex(form, r"footer\.append\(problems, saveBtn, restartBtn")

    def test_nothing_of_the_old_tab_machinery_is_left(self):
        for gone in ("CONFIG_TABS", "cfg-tab-body", "renderConfigTab", "cfg-hint-block", "cfg-row",
                     "cfg-label", "buildCamerasTab", "state.configTab"):
            self.assertNotIn(gone, self.js, gone)
            self.assertNotIn(gone, self.css, gone)

    def test_dependent_fields_are_hidden_with_the_attribute_and_the_css_lets_it_win(self):
        css = strip_comments(self.css)
        self.assertRegex(css, r"\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}")
        # No inline display toggles are left in the Config code (CSP-safe either way, but one mechanism).
        for name in ("buildWeatherSection", "buildCameraScheduleSection", "buildCameraEventsSection"):
            self.assertNotIn(".style.display", function_text(self.js, name), name)

    def test_selected_menu_item_and_nav_link_use_the_quiet_wash_not_the_filled_accent(self):
        wanted = {".cfg-menu .menu-list a.is-active", '.main-nav a[aria-current="page"]'}
        found = set()
        for selector, body in css_blocks(self.css):
            if selector in wanted:
                found.add(selector)
                props = dict(declarations(body))
                bg = props.get("background", props.get("background-color", ""))
                self.assertIn("--accent-quiet", bg, selector)
                self.assertNotRegex(bg, r"var\(--accent\)", selector)
        self.assertEqual(found, wanted)

    def test_every_section_title_is_a_heading_with_a_docs_link_that_opens_safely(self):
        box = function_text(self.js, "sectionBox")
        self.assertIn('target: "_blank"', box)
        self.assertIn('rel: "noopener noreferrer"', box)
        self.assertIn("M.docsUrl(id)", box)
        # Every builder starts from sectionBox(<its own id>).
        builders = re.findall(r"^  (\w+): \(\) => (\w+)\(\),", self.js, re.M)
        self.assertEqual(len(builders), 9)
        for sec_id, fn in builders:
            self.assertIn(f'sectionBox("{sec_id}")', function_text(self.js, fn), fn)

    def test_the_section_menu_links_by_hash_and_a_phone_select_backs_it_up(self):
        self.assertIn('href: M.hashForSection(sec.id)', function_text(self.js, "buildSectionMenu"))
        form = function_text(self.js, "renderConfigForm")
        self.assertIn('"cfg-section-select"', form)
        self.assertIn("location.hash = M.hashForSection(phoneSelect.value)", form)
        css = strip_comments(self.css)
        self.assertRegex(css, r"@media \(max-width: 700px\) \{[^@]*#sidebar\.is-config \{ display: none; \}")

    def test_each_fold_is_named_after_its_field(self):
        """83 folds all called "More" are indistinguishable to a screen reader."""
        self.assertIn('"aria-label": `More about ${about}`', function_text(self.js, "explain"))
        self.assertIn("explain(hintText, \"\", labelText)", function_text(self.js, "fieldRow"))
        self.assertIn("explain(intro, \"\", title)", function_text(self.js, "groupBox"))

    def test_ids_and_hosts_are_set_in_the_mono_face(self):
        for needle in ('textField("webapp.host", {mono: true', 'textField("mqtt.host", {mono: true',
                       'textField("mqtt.tls_ca", {mono: true', 'textField(`cameras.${i}.host`, {mono: true'):
            self.assertIn(needle, self.js)
        self.assertRegex(strip_comments(self.css), r"\.input\.is-mono[^{]*\{[^}]*var\(--font-mono\)")


if __name__ == "__main__":
    unittest.main()
