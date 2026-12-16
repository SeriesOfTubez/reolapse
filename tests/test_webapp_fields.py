"""Tests for the RL-21 Config-page fields for the `webapp:` settings
(stdlib unittest).

    python -m unittest discover -s tests -v
"""

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import common  # noqa: E402
from webapp import app as webapp  # noqa: E402

HASH = "pbkdf2:fake-hash-for-tests"
VALID = {"workers": 3, "threads": 4, "session_hours": 24,
         "login_max_failures": 5, "login_window_seconds": 600,
         "attention_offline_intervals": 5, "attention_gap_minutes": 45,
         "attention_disk_pct": 95, "attention_disk_warn_pct": 70,
         "attention_disk_full_mb": 800, "attention_heavy_day_pct": 150}
KEYS = tuple(common.WEBAPP_SETTINGS)


def base_config(root, **webapp_extra):
    web = {"host": "127.0.0.1", "port": 8080, "accent_color": "amber",
           "config_passcode_hash": HASH}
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
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir()
        self.config_path = self.tmp / "config.yaml"
        env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.state_dir),
                                           "REOLINK_PASSWORD": "x"})
        env.start()
        self.addCleanup(env.stop)

    def write_config(self, cfg):
        self.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    def client(self):
        """A test client. The seeded config has a passcode hash, so sign in
        the way the page does: put a session in via the app's own endpoint is
        not possible without the plaintext; instead seed without auth when the
        test doesn't need the hash (see authed_client)."""
        app = webapp.create_app(common.load_config(str(self.config_path)), self.config_path)
        return app.test_client()

    def authed_client(self):
        """Seed a config WITHOUT a hash, set the passcode through the real
        endpoint (which also logs the client in), so the hash on disk is real."""
        cfg = base_config(self.data)
        del cfg["webapp"]["config_passcode_hash"]
        self.write_config(cfg)
        c = self.client()
        res = c.post("/api/auth/passcode", json={"passcode": "correct-horse"})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return c

    def disk(self):
        return yaml.safe_load(self.config_path.read_text(encoding="utf-8"))


class LimitsEndpoint(Env):
    def test_get_config_serves_limits_and_no_hash(self):
        c = self.authed_client()
        res = c.get("/api/config")
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        body = res.get_json()
        want = {k: {"default": d, "min": lo, "max": hi}
                for k, (d, lo, hi) in common.WEBAPP_SETTINGS.items()}
        self.assertEqual(len(want), 12)
        self.assertEqual(body["webapp_limits"], want)
        self.assertNotIn("config_passcode_hash", body["config"]["webapp"])
        # Precondition: the hash really is on disk, so its absence above means
        # it was stripped rather than never there.
        self.assertIn("config_passcode_hash", self.disk()["webapp"])


class SaveFields(Env):
    def payload(self, **overrides):
        cfg = base_config(self.data)
        del cfg["webapp"]["config_passcode_hash"]
        cfg["webapp"].update(overrides)
        return cfg

    def test_valid_values_are_saved_and_applied(self):
        c = self.authed_client()
        before_hash = self.disk()["webapp"]["config_passcode_hash"]
        res = c.post("/api/config", json=self.payload(**VALID))
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        on_disk = self.disk()
        for k, v in VALID.items():
            self.assertEqual(on_disk["webapp"][k], v)
        self.assertEqual(on_disk["webapp"]["config_passcode_hash"], before_hash)
        reloaded = common.load_config(str(self.config_path))
        for k, v in VALID.items():
            self.assertEqual(common.webapp_setting(reloaded, k), v)
            self.assertNotEqual(v, common.WEBAPP_SETTINGS[k][0])  # non-default

    def test_missing_keys_are_allowed_and_fall_back_to_defaults(self):
        # What the page sends when a field is emptied (cfgDelete).
        c = self.authed_client()
        res = c.post("/api/config", json=self.payload())
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        reloaded = common.load_config(str(self.config_path))
        for k in KEYS:
            self.assertNotIn(k, self.disk()["webapp"])
            self.assertEqual(common.webapp_setting(reloaded, k), common.WEBAPP_SETTINGS[k][0])

    def test_bad_values_are_rejected_before_anything_is_written(self):
        c = self.authed_client()
        bad = [("login_max_failures", 0), ("login_window_seconds", 29),
               ("workers", 17), ("threads", 2.5), ("session_hours", True)]
        for key, value in bad:
            with self.subTest(key=key, value=value):
                before = self.config_path.read_bytes()
                bak = self.config_path.with_suffix(".yaml.bak")
                bak_before = bak.read_bytes() if bak.exists() else None
                res = c.post("/api/config", json=self.payload(**{key: value}))
                self.assertEqual(res.status_code, 400, res.get_data(as_text=True))
                problems = res.get_json()["problems"]
                self.assertTrue(any(f"webapp.{key} " in p for p in problems), problems)
                self.assertEqual(self.config_path.read_bytes(), before)
                # The backup is untouched too: rejection came before the write path.
                self.assertEqual(bak.read_bytes() if bak.exists() else None, bak_before)


class LockoutGuard(Env):
    def test_hand_edited_zero_failures_falls_back_to_the_default(self):
        self.write_config(base_config(self.data, login_max_failures=0))
        cfg = common.load_config(str(self.config_path))
        self.assertEqual(cfg["webapp"]["login_max_failures"], 0)  # really on disk
        self.assertEqual(common.webapp_setting(cfg, "login_max_failures"), 10)


class PageSource(Env):
    """Weak by nature (string checks on the page source); the real check is a
    browser pass over the Config page."""

    def section(self):
        html = (ROOT / "webapp" / "static" / "js" / "app.js").read_text(encoding="utf-8")
        start = html.index("function buildWebSection()")
        end = html.index("function buildHomeAssistantSection()")
        self.assertLess(start, end)
        return html, html[start:end]

    def test_section_has_all_the_fields_and_reads_limits(self):
        html, sec = self.section()
        for k in KEYS:
            self.assertIn(f"webapp.{k}", sec)
        self.assertIn("data.webapp_limits", html)
        self.assertNotIn("0 = off", sec)
        # No range numbers typed into the section's intField calls.
        self.assertFalse(re.search(r"intField\([^)]*\b\d+\b[^)]*\)", sec), "hard-coded range")


if __name__ == "__main__":
    unittest.main()
