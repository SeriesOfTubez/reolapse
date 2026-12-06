"""Tests for running the Home Assistant publisher inside capture (#45) and for
the shared update_check module (stdlib unittest, no broker, no network).

    python -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import capture  # noqa: E402
import mqtt_publisher  # noqa: E402
import update_check  # noqa: E402

MQTT_CFG = {"mqtt": {"enabled": True, "host": "192.168.1.20"}}


class StartMqtt(unittest.TestCase):
    def test_enabled_starts_publisher_once_with_cfg_tz_and_update_fn(self):
        tz = object()
        with mock.patch.object(mqtt_publisher, "ensure_started") as es:
            capture.start_mqtt(MQTT_CFG, tz)
        es.assert_called_once()
        get_cfg, tz_fn, update_fn = es.call_args.args
        self.assertIs(get_cfg(), MQTT_CFG)
        self.assertIs(tz_fn(), tz)
        self.assertIs(update_fn, update_check.check_for_update)

    def test_disabled_or_missing_does_not_start_or_import(self):
        for cfg in ({"mqtt": {"enabled": False}}, {"mqtt": {}}, {"mqtt": None}, {}):
            with self.subTest(cfg=cfg):
                with mock.patch.object(mqtt_publisher, "ensure_started") as es, \
                        mock.patch.dict(sys.modules):
                    del sys.modules["mqtt_publisher"]
                    capture.start_mqtt(cfg, None)
                    self.assertNotIn("mqtt_publisher", sys.modules)
                es.assert_not_called()

    def test_failure_is_logged_and_never_raised(self):
        with mock.patch.object(mqtt_publisher, "ensure_started",
                               side_effect=RuntimeError("boom")) as es, \
                self.assertLogs("capture", level="ERROR") as logs:
            capture.start_mqtt(MQTT_CFG, None)   # must not raise
        es.assert_called_once()
        self.assertIn("could not start the MQTT publisher", logs.output[0])


class WebAppDoesNotPublish(unittest.TestCase):
    def test_create_app_with_mqtt_enabled_never_starts_publisher(self):
        from webapp import app as webapp_app
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"storage": {"root": Path(tmp)}, "cameras": [], **MQTT_CFG}
            with mock.patch.object(mqtt_publisher, "ensure_started") as es:
                app = webapp_app.create_app(cfg, None)
                # Positive control: the same cfg DOES start it via capture.
                es.assert_not_called()
                capture.start_mqtt(cfg, None)
                es.assert_called_once()
        self.assertIsNotNone(app)
        self.assertFalse(hasattr(webapp_app, "start_mqtt"))


class FakeResp:
    def __init__(self, tag, url="https://github.com/SeriesOfTubez/reolapse/releases/tag/x"):
        self._d = {"tag_name": tag, "html_url": url}

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


class UpdateCheck(unittest.TestCase):
    def setUp(self):
        self._saved = dict(update_check._update_cache)
        update_check._update_cache.update(checked_at=0.0, latest_version=None,
                                          release_url=None)
        p = mock.patch.object(update_check, "APP_VERSION", "1.2.3")
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: update_check._update_cache.update(self._saved))

    def check(self, tag):
        update_check._update_cache["checked_at"] = 0.0
        with mock.patch("update_check.requests.get", return_value=FakeResp(tag)):
            return update_check.check_for_update()

    def test_newer_release_is_available(self):
        r = self.check("v1.3.0")
        self.assertTrue(r["update_available"])
        self.assertEqual(r["latest_version"], "1.3.0")
        self.assertTrue(r["release_url"].startswith("https://github.com/SeriesOfTubez/"))

    def test_equal_older_prerelease_garbage_are_not_updates(self):
        for tag in ("1.2.3", "1.2.2", "0.9.9", "1.3.0-rc1", "garbage", ""):
            with self.subTest(tag=tag):
                r = self.check(tag)
                self.assertFalse(r["update_available"])
                self.assertIsNone(r["release_url"])

    def test_network_error_is_swallowed_and_cached(self):
        with mock.patch("update_check.requests.get",
                        side_effect=OSError("offline")) as get, \
                self.assertLogs("reolapse.update", level="WARNING"):
            r1 = update_check.check_for_update()
            r2 = update_check.check_for_update()
        self.assertFalse(r1["update_available"])
        self.assertFalse(r2["update_available"])
        self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
