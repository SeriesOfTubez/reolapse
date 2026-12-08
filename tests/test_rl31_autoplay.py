"""Tests for RL-31, the `webapp.autoplay` setting (stdlib unittest): its
default, validation, the never-raising reader, and its delivery on the public
GET /api/videos.

    python -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import common  # noqa: E402
import config_validation  # noqa: E402
from webapp import app as webapp  # noqa: E402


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


class Reader(unittest.TestCase):
    def test_default_is_false_and_true_only_for_a_real_true(self):
        self.assertIs(common.webapp_autoplay({"webapp": {}}), False)
        self.assertIs(common.webapp_autoplay({}), False)
        self.assertIs(common.webapp_autoplay(None), False)
        self.assertIs(common.webapp_autoplay({"webapp": None}), False)
        self.assertIs(common.webapp_autoplay({"webapp": {"autoplay": True}}), True)
        self.assertIs(common.webapp_autoplay({"webapp": {"autoplay": False}}), False)

    def test_a_non_boolean_reads_as_false_and_never_raises(self):
        for bad in ("true", "yes", 1, 2, 0.5, [True], {"a": 1}, ""):
            cfg = {"webapp": {"autoplay": bad}}
            self.assertEqual(cfg["webapp"]["autoplay"], bad)   # the value really is there
            self.assertIs(common.webapp_autoplay(cfg), False, repr(bad))
        self.assertIs(common.webapp_autoplay({"webapp": "nope"}), False)

    def test_the_setting_is_not_in_the_numeric_table(self):
        # webapp_limits and the numeric validation loop iterate that table.
        self.assertNotIn("autoplay", common.WEBAPP_SETTINGS)


class Validation(unittest.TestCase):
    def problems(self, **web):
        cfg = base_config("/tmp/x", **web)
        return config_validation.validate_config(cfg)

    def test_baseline_has_no_problem_mentioning_autoplay(self):
        out = self.problems()
        self.assertFalse([p for p in out if "autoplay" in p], out)

    def test_true_and_false_validate(self):
        for val in (True, False):
            out = self.problems(autoplay=val)
            self.assertFalse([p for p in out if "autoplay" in p], (val, out))

    def test_a_non_boolean_is_a_problem(self):
        for bad in ("true", 1, 0, "", [True], {"a": 1}):
            out = self.problems(autoplay=bad)
            self.assertIn("webapp.autoplay must be true or false", out, repr(bad))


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
        loaded = common.load_config(str(self.config_path))
        app = webapp.create_app(loaded, self.config_path)
        return app.test_client(), loaded


class VideosEndpoint(Env):
    def test_default_is_false(self):
        c, loaded = self.client()
        self.assertNotIn("autoplay", loaded["webapp"])   # precondition: nothing set
        body = c.get("/api/videos").get_json()
        self.assertIn("autoplay", body)
        self.assertIs(body["autoplay"], False)

    def test_true_and_false_reach_the_response(self):
        for val in (True, False):
            c, loaded = self.client(autoplay=val)
            self.assertIs(loaded["webapp"]["autoplay"], val)   # the config really held it
            self.assertIs(c.get("/api/videos").get_json()["autoplay"], val)

    def test_a_hand_edited_non_boolean_serves_false(self):
        c, loaded = self.client(autoplay="yes")
        self.assertEqual(loaded["webapp"]["autoplay"], "yes")
        res = c.get("/api/videos")
        self.assertEqual(res.status_code, 200)
        self.assertIs(res.get_json()["autoplay"], False)

    def test_no_login_is_needed_even_with_a_passcode_set(self):
        c, loaded = self.client(autoplay=True, config_passcode_hash="scrypt$fake$fake$fake")
        self.assertIn("config_passcode_hash", loaded["webapp"])   # auth really is on
        # Same anonymous client: the gated route refuses, the video list doesn't.
        self.assertEqual(c.get("/api/config").status_code, 401)
        res = c.get("/api/videos")
        self.assertEqual(res.status_code, 200)
        self.assertIs(res.get_json()["autoplay"], True)


if __name__ == "__main__":
    unittest.main()
