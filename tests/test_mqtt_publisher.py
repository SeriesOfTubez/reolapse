"""Tests for the Home Assistant MQTT publisher (stdlib unittest, no broker).

    python -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import common  # noqa: E402
import mqtt_publisher as mp  # noqa: E402

PASSWORD = "s3cret-Pw-do-not-leak"
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


def touch(path, mtime, data=JPEG):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (mtime, mtime))
    return path


class Env(unittest.TestCase):
    """A temp storage root plus a config dict pointing at it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cfg = {
            "storage": {"root": self.root},
            "cameras": [{"name": "Front-Yard"}, {"name": "back"}],
            "events": {"weather_enabled": True, "burst_tags": ["storm", "snow"]},
            "mqtt": {"enabled": True, "host": "broker.invalid", "port": 1883,
                     "username": "ha", "password": PASSWORD, "node_id": "reolapse",
                     "base_url": "http://192.168.1.20:8080",
                     "publish_interval_seconds": 30},
        }
        self.now = time.time()

    def settings(self, **over):
        raw = dict(self.cfg["mqtt"], **over)
        settings, err = mp.parse_settings(raw)
        self.assertIsNone(err)
        return settings

    def snap(self, cam, day, name, mtime):
        return touch(self.root / "snapshots" / cam / day / name, mtime)


class LatestFrame(Env):
    def test_picks_by_mtime_not_name_in_a_night_folder(self):
        # Noon-to-noon bucket: 23:59 is EARLIER than 02:00 in real time, but
        # sorts after it by name.
        late_name_old = self.snap("back", "2026-01-10", "235900.jpg", self.now - 3 * 3600)
        early_name_new = self.snap("back", "2026-01-10", "020000.jpg", self.now - 60)
        self.assertGreater("235900.jpg", "020000.jpg")        # the trap exists
        self.assertGreater(early_name_new.stat().st_mtime, late_name_old.stat().st_mtime)
        self.assertEqual(common.newest_frame(self.cfg, "back"), early_name_new)

    def test_ignores_offposition_and_part_files(self):
        good = self.snap("back", "2026-01-10", "120000.jpg", self.now - 600)
        self.snap("back", "2026-01-10/offposition", "120500.jpg", self.now - 10)
        touch(self.root / "snapshots/back/2026-01-10/120600.jpg.part", self.now - 5)
        self.assertEqual(common.newest_frame(self.cfg, "back"), good)

    def test_only_offposition_and_part_means_none(self):
        self.snap("back", "2026-01-10/offposition", "120500.jpg", self.now)
        touch(self.root / "snapshots/back/2026-01-10/120600.jpg.part", self.now)
        self.assertIsNone(common.newest_frame(self.cfg, "back"))

    def test_none_when_empty_or_missing(self):
        self.assertIsNone(common.newest_frame(self.cfg, "back"))
        (self.root / "snapshots/back/2026-01-10").mkdir(parents=True)
        self.assertIsNone(common.newest_frame(self.cfg, "back"))

    def test_a_new_frame_is_seen_and_an_unchanged_folder_is_not_rescanned(self):
        first = self.snap("back", "2026-01-10", "120000.jpg", self.now - 120)
        self.assertEqual(common.newest_frame(self.cfg, "back"), first)
        with mock.patch("common.os.scandir", side_effect=AssertionError("rescanned")):
            self.assertEqual(common.newest_frame(self.cfg, "back"), first)   # folder unchanged: memo
        newer = self.snap("back", "2026-01-10", "120100.jpg", self.now - 60)  # lands: folder changes
        day = self.root / "snapshots/back/2026-01-10"
        st = day.stat()
        os.utime(day, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))       # coarse-clock filesystems
        self.assertEqual(common.newest_frame(self.cfg, "back"), newer)

    def test_spans_two_newest_day_folders(self):
        old = self.snap("back", "2026-01-09", "235900.jpg", self.now - 7200)
        (self.root / "snapshots/back/2026-01-10").mkdir(parents=True)   # fresh, empty
        self.assertEqual(common.newest_frame(self.cfg, "back"), old)


class CaptureProblem(Env):
    def test_pure_logic(self):
        self.assertFalse(mp.capture_problem(100.0, None))          # no misses
        self.assertTrue(mp.capture_problem(None, 50.0))            # miss, never a frame
        self.assertTrue(mp.capture_problem(100.0, 200.0))          # miss after frame
        self.assertFalse(mp.capture_problem(200.0, 100.0))         # frame recovered it

    def states(self):
        return mp.build_states(self.cfg, self.settings(), None)

    def test_on_when_miss_is_newer_than_frame_and_off_when_older(self):
        frame_time = self.now - 600
        self.snap("back", "2026-01-10", "120000.jpg", frame_time)
        # Older miss: frame recovered it -> OFF.
        common.record_capture_miss(self.cfg, "back", "timeout",
                                   when=datetime.fromtimestamp(frame_time - 120))
        topic = mp.cam_topic("reolapse", "back", "capture_problem")
        self.assertEqual(self.states()[topic], "OFF")
        # Newer miss: PRECONDITION reached (the miss really is after the frame).
        miss_at = datetime.fromtimestamp(frame_time + 120)
        common.record_capture_miss(self.cfg, "back", "unreachable", when=miss_at)
        misses = common.read_capture_misses(self.cfg)
        self.assertGreater(max(mp._miss_epoch(m["ts"]) for m in misses),
                           int(frame_time))
        states = self.states()
        self.assertEqual(states[topic], "ON")
        attrs = json.loads(states[mp.cam_topic("reolapse", "back", "capture_problem_attrs")])
        self.assertEqual(attrs["last_miss_reason"], "unreachable")
        self.assertTrue(attrs["last_miss_at"])

    def test_misses_are_per_camera(self):
        self.snap("back", "2026-01-10", "120000.jpg", self.now - 600)
        common.record_capture_miss(self.cfg, "Front-Yard", "timeout",
                                   when=datetime.fromtimestamp(self.now))
        s = self.states()
        self.assertEqual(s[mp.cam_topic("reolapse", "back", "capture_problem")], "OFF")
        self.assertEqual(s[mp.cam_topic("reolapse", "front_yard", "capture_problem")], "ON")

    def test_misses_today_counts_only_today(self):
        today = datetime.now()
        common.record_capture_miss(self.cfg, "back", "timeout", when=today)
        common.record_capture_miss(self.cfg, "back", "timeout", when=today)
        common.record_capture_miss(self.cfg, "back", "timeout",
                                   when=datetime.fromtimestamp(self.now - 3 * 86400))
        self.assertEqual(self.states()[mp.cam_topic("reolapse", "back", "misses_today")], "2")


class Burst(Env):
    def write(self, name, lines):
        d = self.root / "conditions"
        d.mkdir(exist_ok=True)
        (d / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_uses_newest_file_and_skips_garbage_last_line(self):
        self.write("2026-01-01.jsonl", [json.dumps(
            {"ts": "2026-01-01 08:00:00", "tags": [], "detail": {}})])
        self.write("2026-01-05.jsonl", [
            json.dumps({"ts": "2026-01-05 09:00:00", "tags": ["rain"], "detail": {}}),
            json.dumps({"ts": "2026-01-05 10:00:00", "tags": ["storm"],
                        "detail": {"storm": "CAPE"}}),
            '{"ts": "2026-01-05 11:0',                      # interrupted append
        ])
        # No file for "today" exists: the newest one on disk is what counts.
        active, tags, since = mp.burst_state(self.cfg)
        self.assertTrue(active)
        self.assertEqual(tags, ["storm"])
        self.assertIn("2026-01-05T10:00:00", since)
        states = mp.build_states(self.cfg, self.settings(), None)
        self.assertEqual(states["reolapse/reolapse/burst_active"], "ON")
        self.assertEqual(states["reolapse/reolapse/conditions"], "storm")
        self.assertEqual(json.loads(states["reolapse/reolapse/conditions_attrs"]),
                         {"storm": "CAPE"})

    def test_newest_file_clear_beats_older_storm(self):
        self.write("2026-01-01.jsonl", [json.dumps(
            {"ts": "2026-01-01 08:00:00", "tags": ["storm"], "detail": {}})])
        self.write("2026-01-02.jsonl", [json.dumps(
            {"ts": "2026-01-02 08:00:00", "tags": [], "detail": {}})])
        self.assertFalse(mp.burst_state(self.cfg)[0])
        states = mp.build_states(self.cfg, self.settings(), None)
        self.assertEqual(states["reolapse/reolapse/conditions"], "clear")

    def test_non_burst_tag_is_off_and_no_log_is_clear(self):
        self.write("2026-01-02.jsonl", [json.dumps(
            {"ts": "2026-01-02 08:00:00", "tags": ["full_moon"], "detail": {}})])
        self.assertFalse(mp.burst_state(self.cfg)[0])
        self.assertEqual(mp.burst_state({"storage": {"root": self.root / "none"},
                                         "events": {"weather_enabled": True}})[1], [])

    def test_stale_log_ignored_when_no_tag_source_enabled(self):
        self.write("2026-01-02.jsonl", [json.dumps(
            {"ts": "2026-01-02 08:00:00", "tags": ["storm"], "detail": {}})])
        self.assertTrue(mp.burst_state(self.cfg)[0])          # precondition
        self.cfg["events"]["weather_enabled"] = False
        self.assertFalse(mp.burst_state(self.cfg)[0])


class VideoDiff(Env):
    def mp4(self, cam, vtype, stem):
        touch(self.root / "videos" / cam / vtype / f"{stem}.mp4", self.now, b"x")

    def test_baseline_is_silent_and_new_video_fires_once(self):
        self.mp4("back", "daily", "2026-01-01")
        self.mp4("back", "events", "2026-01-01_storm")
        baseline = mp.list_videos(self.cfg)
        self.assertEqual(len(baseline), 2)                      # precondition
        self.assertEqual(mp.new_videos(None, baseline), [])     # no baseline yet
        self.assertEqual(mp.new_videos(baseline, mp.list_videos(self.cfg)), [])
        self.mp4("back", "daily", "2026-01-02")
        touch(self.root / "videos/back/daily/2026-01-03.mp4.part", self.now)  # in flight
        current = mp.list_videos(self.cfg)
        self.assertEqual(mp.new_videos(baseline, current), [("back", "daily", "2026-01-02")])
        self.assertEqual(mp.new_videos(current, mp.list_videos(self.cfg)), [])  # once only

    def test_event_payload(self):
        p = mp.video_event_payload(("back", "events", "2026-01-01_storm"),
                                   "http://192.168.1.20:8080")
        self.assertEqual(p["event_type"], "events")
        self.assertEqual(p["url"], "http://192.168.1.20:8080/videos/back/events/2026-01-01_storm.mp4")
        self.assertNotIn("url", mp.video_event_payload(("back", "daily", "x"), ""))


class Discovery(Env):
    def test_unique_ids_unique_and_device_shared(self):
        disc = mp.build_discovery(self.settings(), mp.configured_cameras(self.cfg), "9.9.9")
        ids = [p["unique_id"] for p in disc.values()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreater(len(ids), 10)
        self.assertEqual(len({json.dumps(p["device"], sort_keys=True) for p in disc.values()}), 1)
        self.assertIn("homeassistant/sensor/reolapse/front_yard_last_capture/config", disc)
        for p in disc.values():
            self.assertEqual(p["availability_topic"], "reolapse/reolapse/status")
            self.assertTrue(p["has_entity_name"])

    def test_image_only_with_base_url(self):
        cams = mp.configured_cameras(self.cfg)
        with_url = mp.build_discovery(self.settings(), cams, "1")
        without = mp.build_discovery(self.settings(base_url=""), cams, "1")
        self.assertTrue(any("/image/" in t for t in with_url))     # precondition
        self.assertFalse(any("/image/" in t for t in without))
        self.assertTrue(all("configuration_url" in p["device"] for p in with_url.values()))
        self.assertFalse(any("configuration_url" in p["device"] for p in without.values()))

    def test_password_never_in_any_payload(self):
        settings = self.settings()
        self.assertEqual(settings["password"], PASSWORD)           # precondition
        self.snap("back", "2026-01-10", "120000.jpg", self.now)
        cams = mp.configured_cameras(self.cfg)
        blobs = [json.dumps(mp.build_discovery(settings, cams, "1"))]
        blobs += list(mp.build_states(self.cfg, settings, None).values())
        blobs += [json.dumps(mp.update_state({"latest_version": "2.0.0"}, "1.0.0")),
                  json.dumps(mp.video_event_payload(("back", "daily", "x"), settings["base_url"]))]
        self.assertGreater(len(blobs), 20)
        for blob in blobs:
            self.assertNotIn(PASSWORD, blob)

    def test_latest_frame_url_has_cache_buster(self):
        self.snap("Front-Yard", "2026-01-10", "120000.jpg", 1_700_000_000)
        states = mp.build_states(self.cfg, self.settings(), None)
        self.assertEqual(states["reolapse/reolapse/camera/front_yard/latest_frame_url"],
                         "http://192.168.1.20:8080/api/cameras/Front-Yard/latest.jpg?t=1700000000")

    def test_unsafe_or_duplicate_camera_names_skipped(self):
        self.cfg["cameras"] = [{"name": "ok"}, {"name": "bad/../name"}, {"name": "OK"}]
        self.assertEqual(mp.configured_cameras(self.cfg), [("ok", "ok")])


class Settings(unittest.TestCase):
    def test_validation(self):
        self.assertEqual(mp.parse_settings({"enabled": False}), (None, None))
        self.assertIsNotNone(mp.parse_settings({"enabled": True, "host": ""})[1])
        self.assertIsNotNone(mp.parse_settings({"enabled": True, "host": "h", "node_id": "Bad Id"})[1])
        self.assertIsNotNone(mp.parse_settings({"enabled": True, "host": "h", "base_url": "ftp://x"})[1])
        s, err = mp.parse_settings({"enabled": True, "host": "h", "publish_interval_seconds": 1})
        self.assertIsNone(err)
        self.assertEqual(s["interval"], 10)                      # clamped
        self.assertEqual(s["port"], 1883)
        self.assertEqual(s["discovery_prefix"], "homeassistant")


class FakeClient:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, payload, retain))

        class Info:
            def wait_for_publish(self, timeout=None):
                pass
        return Info()

    def disconnect(self):
        pass

    def loop_stop(self):
        pass


class PublisherBehaviour(Env):
    """Drive tick() with a fake paho client already 'connected'."""

    def make(self):
        pub = mp.Publisher(lambda: self.cfg, update_fn=lambda: {"latest_version": None})
        settings = self.settings()
        pub._client = FakeClient()
        pub._sig = mp.conn_signature(settings)
        pub._settings = settings
        pub._connected.set()
        pub._need_full.set()
        return pub

    def test_publish_only_on_change_then_full_on_birth(self):
        self.snap("back", "2026-01-10", "120000.jpg", self.now)
        pub = self.make()
        pub.tick()
        first = len(pub._client.sent)
        self.assertGreater(first, 20)
        self.assertIn(("reolapse/reolapse/status", "online", True), pub._client.sent)
        pub.tick()
        self.assertEqual(len(pub._client.sent), first)            # nothing changed
        pub._need_full.set()                                      # HA birth
        pub.tick()
        self.assertEqual(len(pub._client.sent), 2 * first)        # everything again

    def test_video_event_only_for_videos_after_start(self):
        touch(self.root / "videos/back/daily/old.mp4", self.now, b"x")
        pub = self.make()
        pub.tick()
        evt = "reolapse/reolapse/event/video_built"
        self.assertEqual([m for m in pub._client.sent if m[0] == evt], [])
        touch(self.root / "videos/back/daily/new.mp4", self.now, b"x")
        pub.tick()
        pub.tick()
        events = [m for m in pub._client.sent if m[0] == evt]
        self.assertEqual(len(events), 1)
        self.assertFalse(events[0][2])                            # not retained
        self.assertEqual(json.loads(events[0][1])["label"], "new")

    def test_removed_camera_is_cleared(self):
        pub = self.make()
        pub.tick()
        self.cfg["cameras"] = [{"name": "Front-Yard"}]
        pub._client.sent.clear()
        pub.tick()
        cleared = {t for t, p, r in pub._client.sent if p == "" and r}
        self.assertIn("homeassistant/sensor/reolapse/back_last_capture/config", cleared)
        self.assertIn("reolapse/reolapse/camera/back/last_capture", cleared)
        self.assertNotIn("homeassistant/sensor/reolapse/front_yard_last_capture/config", cleared)

    def test_disabling_publishes_offline_and_drops_client(self):
        pub = self.make()
        client = pub._client
        pub.tick()
        self.cfg["mqtt"]["enabled"] = False
        pub.tick()
        self.assertIn(("reolapse/reolapse/status", "offline", True), client.sent)
        self.assertIsNone(pub._client)

    def test_double_start_is_guarded(self):
        pub = mp.Publisher(lambda: {"storage": {"root": self.root}})
        self.assertTrue(pub.start())
        self.addCleanup(pub.stop)
        self.assertFalse(pub.start())

    def test_forecast_none_when_weather_and_lunar_off(self):
        self.cfg["events"] = {"weather_enabled": False, "lunar_enabled": False}
        calls = []
        pub = self.make()
        pub._forecast_fn = lambda cfg: calls.append(1) or {}
        pub.tick()
        self.assertEqual(calls, [])
        self.assertIn(("reolapse/reolapse/next_forecast_event", "none", True), pub._client.sent)

    def test_forecast_called_at_most_every_30_minutes(self):
        calls = []
        pub = self.make()
        payload = {"days": [{"date": "2026-01-12", "lead_days": 2, "events": [
            {"kind": "storm", "headline": "Thunderstorms", "agreement": "both",
             "probability": 60}]}]}
        pub._forecast_fn = lambda cfg: calls.append(1) or payload
        pub.tick()
        pub.tick()
        self.assertEqual(len(calls), 1)
        state = [p for t, p, r in pub._client.sent if t.endswith("next_forecast_event")][-1]
        self.assertEqual(state, "Thunderstorms on 2026-01-12")

    def test_connection_setting_change_reconnects(self):
        pub = self.make()
        pub.tick()
        old = pub._client
        opened = []
        pub._open = lambda settings, sig: (opened.append(settings["host"]),
                                           setattr(pub, "_client", FakeClient()),
                                           setattr(pub, "_sig", sig))
        self.cfg["mqtt"]["host"] = "other.invalid"
        pub.tick()
        self.assertEqual(opened, ["other.invalid"])
        self.assertIn(("reolapse/reolapse/status", "offline", True), old.sent)


class HaInternalHost(unittest.TestCase):
    def test_detects_ha_only_names(self):
        for h in ("core-mosquitto", "Core-Mosquitto", " core-mosquitto ",
                  "core-mosquitto.local.hass.io", "core-mosquitto."):
            self.assertTrue(mp.ha_internal_host(h), h)

    def test_ordinary_hosts_pass(self):
        for h in ("192.168.1.20", "homeassistant.local", "mosquitto", "my-core-mosquitto-box", ""):
            self.assertFalse(mp.ha_internal_host(h), h)

    def test_config_warning_only_when_enabled(self):
        from webapp.app import config_warnings
        cfg = {"mqtt": {"enabled": True, "host": "core-mosquitto"}}
        warns = config_warnings(cfg)
        self.assertEqual(len(warns), 1)
        self.assertIn("core-mosquitto", warns[0])
        cfg["mqtt"]["enabled"] = False
        self.assertEqual(config_warnings(cfg), [])
        cfg["mqtt"].update(enabled=True, host="192.168.1.20")
        self.assertEqual(config_warnings(cfg), [])


class Route(Env):
    def setUp(self):
        super().setUp()
        from webapp.app import create_app
        self.cfg["mqtt"]["enabled"] = False          # never start a thread in tests
        self.client = create_app(self.cfg).test_client()

    def test_serves_newest_frame_no_store(self):
        self.snap("back", "2026-01-10", "120000.jpg", self.now - 100)
        touch(self.root / "snapshots/back/2026-01-10/010000.jpg", self.now - 10, b"\xff\xd8NEWEST")
        r = self.client.get("/api/cameras/back/latest.jpg")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertEqual(r.mimetype, "image/jpeg")
        self.assertEqual(r.data, b"\xff\xd8NEWEST")
        r.close()

    def test_404s(self):
        self.snap("back", "2026-01-10", "120000.jpg", self.now)
        self.snap("stranger", "2026-01-10", "120000.jpg", self.now)   # on disk, not configured
        for url in ("/api/cameras/nope/latest.jpg",
                    "/api/cameras/stranger/latest.jpg",
                    "/api/cameras/..%2f..%2fetc/latest.jpg",
                    "/api/cameras/..%5c..%5cetc/latest.jpg",
                    "/api/cameras/back%00x/latest.jpg",
                    "/api/cameras/Front-Yard/latest.jpg"):          # configured, no frames
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def test_symlink_escaping_snapshots_is_404(self):
        outside = touch(self.root / "outside.jpg", self.now + 100, b"SECRET")
        day = self.root / "snapshots/back/2026-01-10"
        day.mkdir(parents=True)
        (day / "999999.jpg").symlink_to(outside)
        self.assertEqual(self.client.get("/api/cameras/back/latest.jpg").status_code, 404)


if __name__ == "__main__":
    unittest.main()
