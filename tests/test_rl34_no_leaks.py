"""RL-34: no exception text or server path in a response; no home location
or camera password in a log line.

Each test forces the failure with a sentinel in the exception text (and, where
it matters, a sentinel path / password / coordinates), then asserts the fixed
response AND that the failure path was really reached (the cause was logged),
so a clean body can't come from a request that never failed.

    python -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import common  # noqa: E402
import events  # noqa: E402
from webapp import app as webapp  # noqa: E402

SENTINEL = "SENTINEL-EXC-7f3a"
SENTINEL_PW = "SENTINEL-PW-91c2"
LAT, LON = 41.8781, -87.6298           # the "home" a log line must not show
ZIP = "60601"


def coordinate_forms(lat=LAT, lon=LON):
    """Every way the old log lines printed the location."""
    out = [ZIP]
    for fmt in ("%.4f", "%.3f", "%.2f"):
        out += [fmt % lat, fmt % lon]
    out += [str(lat), str(lon)]
    return out


def base_config(root):
    return {
        "cameras": [{"name": "front", "host": "192.168.1.20", "channel": 0,
                     "username": "admin", "password": "${REOLINK_PASSWORD}"}],
        "capture": {"interval_seconds": 60},
        "storage": {"root": str(root)},
        "daily_video": {},
        "yearly": {},
        "webapp": {"host": "127.0.0.1", "port": 8080},
    }


class Web(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.data = self.tmp / "data"
        self.data.mkdir()
        state = self.tmp / "state"
        state.mkdir()
        self.config_path = self.tmp / "config.yaml"
        self.config_path.write_text(yaml.safe_dump(base_config(self.data), sort_keys=False),
                                    encoding="utf-8")
        env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(state),
                                           "REOLINK_PASSWORD": "x"})
        env.start()
        self.addCleanup(env.stop)

    def app(self):
        return webapp.create_app(common.load_config(str(self.config_path)), self.config_path)

    def assert_clean(self, res, *extra):
        body = res.get_data(as_text=True)
        for bad in (SENTINEL, str(self.tmp), "config.yaml", "Traceback") + extra:
            self.assertNotIn(bad, body, f"response leaks {bad!r}: {body}")
        return res.get_json()

    # -- POST /api/config --------------------------------------------------

    def test_config_save_write_failure(self):
        c = self.app().test_client()
        with mock.patch.object(webapp, "write_config_text",
                               side_effect=OSError(f"{SENTINEL} {self.config_path}")), \
                self.assertLogs("reolapse.web", "ERROR") as logs:
            res = c.post("/api/config", json=base_config(self.data))
        self.assertEqual(res.status_code, 500)
        body = self.assert_clean(res)
        self.assertEqual(body["error"], "could not save the config file; see the web service log")
        self.assertIn(SENTINEL, "\n".join(logs.output), "the cause is logged")

    # -- POST /api/auth/passcode -------------------------------------------

    def test_passcode_read_failure(self):
        c = self.app().test_client()
        with mock.patch.object(webapp, "read_config_text",
                               side_effect=OSError(f"{SENTINEL} {self.config_path}")), \
                self.assertLogs("reolapse.web", "ERROR") as logs:
            res = c.post("/api/auth/passcode", json={"passcode": "correct-horse"})
        self.assertEqual(res.status_code, 500)
        body = self.assert_clean(res)
        self.assertEqual(body["error"], "could not read the config file; see the web service log")
        self.assertIn(SENTINEL, "\n".join(logs.output))

    def test_passcode_unparseable_config(self):
        c = self.app().test_client()
        with mock.patch.object(webapp, "read_config_text",
                               return_value=f"a: [unclosed {SENTINEL}"), \
                self.assertLogs("reolapse.web", "ERROR"):
            res = c.post("/api/auth/passcode", json={"passcode": "correct-horse"})
        self.assertEqual(res.status_code, 500)
        self.assert_clean(res)

    def test_passcode_write_failure(self):
        c = self.app().test_client()
        before = self.config_path.read_bytes()
        with mock.patch.object(webapp, "write_config_text",
                               side_effect=OSError(f"{SENTINEL} {self.config_path}")), \
                self.assertLogs("reolapse.web", "ERROR") as logs:
            res = c.post("/api/auth/passcode", json={"passcode": "correct-horse"})
        self.assertEqual(res.status_code, 500)
        body = self.assert_clean(res)
        self.assertEqual(body["error"], "could not save the passcode; see the web service log")
        self.assertIn(SENTINEL, "\n".join(logs.output))
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_passcode_reload_failure(self):
        c = self.app().test_client()
        with mock.patch.object(webapp, "load_config",
                               side_effect=SystemExit(f"{SENTINEL} {self.config_path}")), \
                self.assertLogs("reolapse.web", "ERROR") as logs:
            res = c.post("/api/auth/passcode", json={"passcode": "correct-horse"})
        self.assertEqual(res.status_code, 500)
        body = self.assert_clean(res)
        self.assertEqual(body["error"], "saved, but this page could not reload the config; "
                                        "see the web service log")
        self.assertIn(SENTINEL, "\n".join(logs.output))
        # Reached past the write: the passcode really was saved.
        self.assertIn("config_passcode_hash",
                      yaml.safe_load(self.config_path.read_text(encoding="utf-8"))["webapp"])

    # -- POST /api/discover/identify ---------------------------------------

    def identify(self, **post):
        c = self.app().test_client()
        return c.post("/api/discover/identify",
                      json={"host": "192.168.1.50", "username": "admin",
                            "password": SENTINEL_PW, "https": False})

    def test_identify_network_error_leaks_neither_text_nor_password(self):
        url = (f"https://192.168.1.50/cgi-bin/api.cgi?cmd=Login&user=admin"
               f"&password={SENTINEL_PW}")
        err = requests.ConnectionError(f"{SENTINEL}: Max retries exceeded with url: {url}")
        with mock.patch.object(webapp.requests, "post", side_effect=err) as post, \
                self.assertLogs("reolapse.web", "WARNING") as logs:
            res = self.identify()
        self.assertEqual(post.call_count, 1, "the request was really attempted")
        self.assertEqual(res.status_code, 502)
        body = self.assert_clean(res, SENTINEL_PW, "api.cgi")
        self.assertEqual(body["error"], "could not identify the device; see the web service log")
        log_text = "\n".join(logs.output)
        self.assertIn("ConnectionError", log_text, "the cause class is logged")
        self.assertNotIn(SENTINEL_PW, log_text)
        self.assertNotIn(SENTINEL, log_text)

    def test_identify_login_refusal_still_shows_the_device_text(self):
        resp = mock.Mock()
        resp.json.return_value = [{"code": 1, "error": {"detail": "please check user name"}}]
        with mock.patch.object(webapp.requests, "post", return_value=resp):
            res = self.identify()
        self.assertEqual(res.status_code, 502)
        self.assertEqual(res.get_json()["error"], "please check user name")

    # -- DELETE /api/videos/... (events index sync fails) -------------------

    def test_delete_event_clip_index_failure(self):
        clip = self.data / "videos" / "front" / "events" / "2026-12-01_storm.mp4"
        clip.parent.mkdir(parents=True)
        clip.write_bytes(b"\0" * 16)
        import build_timelapse
        with mock.patch.object(build_timelapse, "sync_events_index",
                               side_effect=RuntimeError(f"{SENTINEL} {self.data}")) as sync, \
                self.assertLogs(level="ERROR") as logs:
            res = self.app().test_client().delete("/api/videos/front/events/2026-12-01_storm.mp4")
        self.assertEqual(sync.call_count, 1)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        body = self.assert_clean(res)
        self.assertEqual(body["warning"], "2026-12-01_storm.mp4 was deleted, but the events "
                                          "index could not be updated. It will self-heal on "
                                          "the next nightly build.")
        self.assertIn(SENTINEL, "\n".join(logs.output))
        self.assertFalse(clip.exists())

    # -- paths in other responses (F10) -------------------------------------

    def test_get_config_404_names_no_path(self):
        app = self.app()
        self.config_path.unlink()
        res = app.test_client().get("/api/config")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(self.assert_clean(res)["error"], "the config file does not exist")

    def test_state_database_503_names_no_path(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("not a directory")
        bad = blocker / "state"
        with mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(bad)}):
            app = self.app()
            with self.assertLogs("reolapse.web.state", "ERROR") as logs:
                res = app.test_client().post("/api/auth/passcode",
                                             json={"passcode": "correct-horse"})
        self.assertEqual(res.status_code, 503)
        self.assert_clean(res, str(bad))
        self.assertIn(str(bad), "\n".join(logs.output), "the path is logged instead")


class EventsLogs(unittest.TestCase):
    def setUp(self):
        events._ZIP_CACHE.clear()
        events._TZ_CACHE.clear()
        self.addCleanup(events._ZIP_CACHE.clear)
        self.addCleanup(events._TZ_CACHE.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def assert_no_location(self, output):
        text = "\n".join(output)
        for bad in coordinate_forms():
            self.assertNotIn(bad, text, f"log shows the location ({bad}): {text}")

    @staticmethod
    def http_error(url, status=404):
        resp = requests.Response()
        resp.status_code = status
        resp.url = url
        return requests.HTTPError(f"{status} Client Error: Not Found for url: {url}",
                                  response=resp)

    def test_zip_resolution_logs_no_zip_or_coordinates(self):
        resp = mock.Mock()
        resp.json.return_value = {"places": [{"latitude": str(LAT), "longitude": str(LON)}]}
        with mock.patch.object(events.requests, "get", return_value=resp), \
                self.assertLogs("events", "INFO") as logs:
            got = events.resolve_location({"zip": ZIP})
        self.assertEqual(got, (LAT, LON), "the lookup really ran")
        self.assertIn("resolved events.zip", "\n".join(logs.output))
        self.assert_no_location(logs.output)

    def test_timezone_detection_logs_no_coordinates(self):
        resp = mock.Mock()
        resp.json.return_value = {"timezone": "America/Chicago"}
        cfg = {"events": {"latitude": LAT, "longitude": LON}, "storage": {"root": str(self.root)}}
        with mock.patch.object(events.requests, "get", return_value=resp), \
                self.assertLogs("events", "INFO") as logs:
            self.assertEqual(events.detect_timezone(cfg), "America/Chicago")
        self.assertIn("America/Chicago", "\n".join(logs.output))
        self.assert_no_location(logs.output)

    def test_timezone_failure_logs_the_class_not_the_url(self):
        url = f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}"
        cfg = {"events": {"latitude": LAT, "longitude": LON}, "storage": {"root": str(self.root)}}
        with mock.patch.object(events.requests, "get", side_effect=self.http_error(url, 503)), \
                self.assertLogs("events", "WARNING") as logs:
            self.assertIsNone(events.detect_timezone(cfg))
        self.assertIn("HTTPError 503", "\n".join(logs.output))
        self.assert_no_location(logs.output)

    def test_unresolved_zip_logs_the_class_not_the_url(self):
        url = f"https://api.zippopotam.us/us/{ZIP}"
        with mock.patch.object(events.requests, "get", side_effect=self.http_error(url)), \
                self.assertLogs("events", "WARNING") as logs:
            events.poll_sources({"weather_enabled": True, "zip": ZIP}, cache_dir=self.root)
        self.assertIn("HTTPError 404", "\n".join(logs.output))
        self.assert_no_location(logs.output)

    def test_failed_sources_log_the_class_not_the_url(self):
        url = f"https://api.weather.gov/points/{LAT:.4f},{LON:.4f}"
        cfg = {"weather_enabled": True, "latitude": LAT, "longitude": LON}
        err = requests.ConnectionError(f"Max retries exceeded with url: {url}")
        with mock.patch.object(events.requests, "get", side_effect=err), \
                self.assertLogs("events", "DEBUG") as logs:
            res = events.poll_sources(cfg, cache_dir=self.root)
        self.assertTrue(res and not any(r["ok"] for r in res.values()), res)
        text = "\n".join(logs.output)
        self.assertIn("ConnectionError", text)
        self.assert_no_location(logs.output)

    def test_our_own_errors_keep_their_message(self):
        self.assertEqual(events._err_summary(RuntimeError("set events.zip")), "set events.zip")
        self.assertEqual(events._err_summary(requests.Timeout("u?latitude=1")), "Timeout")


class CaptureLogs(unittest.TestCase):
    """The camera API takes the password as a query parameter, so a requests
    error's text carries it, URL-encoded. Neither form may reach a log line or
    the capture-miss record."""

    PW = "p&ss w#rd+1/" + SENTINEL_PW

    def setUp(self):
        import capture
        self.capture = capture
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def forms(self):
        from urllib.parse import quote, quote_plus
        return [self.PW, quote_plus(self.PW), quote(self.PW, safe=""), SENTINEL_PW]

    def url_error(self):
        from urllib.parse import urlencode
        q = urlencode({"cmd": "Snap", "user": "admin", "password": self.PW})
        return requests.ConnectionError(
            f"HTTPSConnectionPool(host='192.168.1.20'): Max retries exceeded with "
            f"url: /cgi-bin/api.cgi?{q} (Caused by NewConnectionError)")

    def cam(self, **extra):
        return dict({"name": "front", "host": "192.168.1.20", "channel": 0,
                     "username": "admin", "password": self.PW}, **extra)

    def assert_no_password(self, text):
        for bad in self.forms():
            self.assertNotIn(bad, text, f"password form {bad!r} leaked: {text}")
        self.assertIn("***", text, "the redaction ran on text that had the password")

    def test_ptz_check_failure_logs_no_password(self):
        cam = self.cam(ptz_home={"pan": 0, "tilt": 0})
        with mock.patch.object(self.capture.requests, "post", side_effect=self.url_error()) as post, \
                self.assertLogs("capture", "WARNING") as logs:
            self.assertTrue(self.capture.ptz_at_home(cam, {}))
        self.assertEqual(post.call_count, 1)
        self.assert_no_password("\n".join(logs.output))

    def test_snapshot_failure_logs_and_records_no_password(self):
        cfg = {"capture": {}, "cameras": [self.cam()], "storage": {"root": self.root}}
        c = self.capture
        with mock.patch.object(c, "within_window", return_value=True), \
                mock.patch.object(c, "take_snapshot", side_effect=self.url_error()) as snap, \
                mock.patch.object(c.time, "sleep"), \
                mock.patch.object(c, "record_capture_miss") as miss, \
                self.assertLogs("capture", "WARNING") as logs:
            c.run_once(cfg)
        self.assertEqual(snap.call_count, 2, "both attempts failed")
        self.assertEqual(miss.call_count, 1)
        self.assert_no_password("\n".join(logs.output))
        self.assert_no_password(miss.call_args.kwargs["detail"])

    def test_redaction_edge_cases(self):
        r = self.capture.redact_password
        self.assertEqual(r("timed out", ""), "timed out", "an empty password changes nothing")
        self.assertEqual(r("timed out", None), "timed out")
        self.assertEqual(r("pw=a%2Bb a+b", "a+b"), "pw=*** ***")


if __name__ == "__main__":
    unittest.main()
