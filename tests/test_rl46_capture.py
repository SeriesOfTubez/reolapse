"""Tests for RL-46's capture side: the snapshot resolution check (GetEnc), the
offsize/ folder, and its wiring (reload, availability, the setting).

The transport is what is mocked (requests.get for Snap, requests.post for
GetEnc), never the capture functions, so the real request construction runs.

    python -m unittest discover -s tests -v
"""

import datetime as dt
import logging
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import capture  # noqa: E402
import common  # noqa: E402
import config_validation  # noqa: E402
from test_rl26_capture_reload import Env as ReloadEnv  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
J_64x48 = (FIX / "frame_64x48.jpg").read_bytes()
J_96x72 = (FIX / "frame_96x72.jpg").read_bytes()
J_36x64 = (FIX / "frame_36x64.jpg").read_bytes()
PASSWORD = "Pa55&w0rd/x+y"


def enc_reply(main="64*48", sub="36*64", code=0):
    if code != 0:
        return [{"cmd": "GetEnc", "code": code, "error": {"rspCode": -6, "detail": "login failed"}}]
    return [{"cmd": "GetEnc", "code": 0,
             "value": {"Enc": {"channel": 0, "mainStream": {"size": main}, "subStream": {"size": sub}}}}]


class Resp:
    def __init__(self, content=b"", body=None):
        self.content, self._body = content, body

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


class Camera:
    """Stands in for requests.get (Snap) and requests.post (GetEnc)."""

    def __init__(self, snaps, getenc=None):
        self.snaps = list(snaps)            # bytes, or an Exception to raise
        self.getenc = list(getenc if getenc is not None else [enc_reply()])
        self.gets, self.posts = [], []
        self.sleep = mock.MagicMock()       # the pause between a Snap and its retry

    def get(self, url, params=None, timeout=None, verify=None):
        self.gets.append((url, params))
        item = self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]
        if isinstance(item, Exception):
            raise item
        return Resp(content=item)

    def post(self, url, params=None, json=None, timeout=None, verify=None):
        self.posts.append((url, params, json))
        item = self.getenc.pop(0) if len(self.getenc) > 1 else self.getenc[0]
        if isinstance(item, Exception):
            raise item
        return Resp(body=item)

    def patched(self):
        stack = mock.patch.object(capture.requests, "get", self.get)
        stack2 = mock.patch.object(capture.requests, "post", self.post)
        sleep = mock.patch.object(capture.time, "sleep", self.sleep)
        return _All(stack, stack2, sleep)


class _All:
    def __init__(self, *patches):
        self.patches = patches

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cam = {"name": "front", "host": "192.0.2.10", "https": True, "verify_ssl": False,
                    "channel": 0, "username": "admin", "password": PASSWORD}
        self.cfg = {"cameras": [self.cam], "capture": {"interval_seconds": 60},
                    "storage": {"root": self.root}, "daily_video": {}, "yearly": {}}
        self.now = dt.datetime(2026, 12, 12, 10, 0, 0)
        self.day = self.root / "snapshots" / "front" / "2026-12-12"

    def sizes(self):
        return {"front": capture.ExpectedSize((64, 48), (36, 64))}

    def snap(self, camera, sizes=None, quarantine=False):
        sizes = self.sizes() if sizes is None else sizes
        expected = sizes.get("front")
        extra = {"expected": expected} if expected else {}
        with camera.patched():
            return capture.take_snapshot(self.cam, self.cfg["capture"], self.root / "snapshots",
                                         self.now, quarantine, None, **extra)


class ParseAndQuery(Base):
    def test_stream_sizes_parse(self):
        self.assertEqual(capture.parse_stream_size("3840*2160"), (3840, 2160))
        for bad in ("", "3840x2160", "3840*", "*2160", None, 5, "3840*2160*1", "-3*4"):
            self.assertIsNone(capture.parse_stream_size(bad), bad)

    def test_get_enc_is_sent_to_the_cameras_own_endpoint_and_channel(self):
        """A direct camera with no channel key -> 0; a direct multi-lens camera at
        channel 1 -> 1 (not 0); an NVR channel -> 2. Always the camera's own host
        and scheme, never ptz_home.host."""
        cases = [
            ({"name": "a", "host": "192.0.2.10", "username": "u", "password": "p"}, 0, "http://192.0.2.10/"),
            ({"name": "b", "host": "192.0.2.11", "https": True, "channel": 1, "username": "u",
              "password": "p"}, 1, "https://192.0.2.11/"),
            ({"name": "c", "host": "192.0.2.12", "channel": 2, "username": "u", "password": "p",
              "ptz_home": {"host": "192.0.2.99", "pan": 1, "channel": 7}}, 2, "http://192.0.2.12/"),
        ]
        for cam, channel, prefix in cases:
            fake = Camera([J_64x48])
            with fake.patched():
                got = capture.query_expected_size(cam, {"timeout_seconds": 3})
            self.assertEqual(len(fake.posts), 1, cam["name"])
            url, params, body = fake.posts[0]
            self.assertTrue(url.startswith(prefix), url)
            self.assertNotIn("192.0.2.99", url)
            self.assertEqual(params["cmd"], "GetEnc")
            self.assertEqual(body[0]["cmd"], "GetEnc")
            self.assertEqual(body[0]["param"], {"channel": channel}, cam["name"])
            self.assertEqual((got.main, got.sub), ((64, 48), (36, 64)))

    def test_a_non_zero_code_or_a_missing_field_raises(self):
        for reply in (enc_reply(code=1), [{"code": 0, "value": {"Enc": {}}}],
                      enc_reply(main="nonsense"), [], [{"code": 0}]):
            with Camera([J_64x48], [reply]).patched():
                with self.assertRaises(Exception):
                    capture.query_expected_size(self.cam, {})


class Loading(Base):
    def test_a_reachable_camera_is_loaded(self):
        fake = Camera([J_64x48])
        with fake.patched():
            sizes = capture.load_expected_sizes(self.cfg)
        self.assertEqual(sizes["front"].main, (64, 48))
        self.assertEqual(len(fake.posts), 1)

    def test_a_failure_turns_that_cameras_check_off_with_one_warning_and_no_password(self):
        other = dict(self.cam, name="back", host="192.0.2.11")
        self.cfg["cameras"].append(other)
        boom = requests.ConnectionError(
            f"HTTPSConnectionPool(host='192.0.2.10'): Max retries exceeded with url: "
            f"/cgi-bin/api.cgi?cmd=GetEnc&user=admin&password={requests.utils.quote(PASSWORD, safe='')} "
            f"(raw {PASSWORD})")
        # front fails with the password in the exception text; back answers.
        fake = Camera([J_64x48], [boom, enc_reply()])
        with fake.patched(), self.assertLogs("capture", "WARNING") as logs:
            sizes = capture.load_expected_sizes(self.cfg)
        self.assertEqual(sorted(sizes), ["back"], "front's check is off, back's is on")
        self.assertEqual(len(logs.output), 1, "exactly one warning")
        text = "\n".join(logs.output)
        self.assertIn("front", text)
        self.assertIn("off for it until capture restarts or reloads", text)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn(requests.utils.quote(PASSWORD, safe=""), text)
        self.assertNotIn(urllib.parse.quote_plus(PASSWORD), text)
        self.assertIn("***", text, "the redaction ran")

    def test_a_bad_code_fails_open_too(self):
        with Camera([J_64x48], [enc_reply(code=1)]).patched(), self.assertLogs("capture", "WARNING") as logs:
            self.assertEqual(capture.load_expected_sizes(self.cfg), {})
        self.assertEqual(len(logs.output), 1)

    def test_the_setting_off_means_no_getenc_call_at_all(self):
        self.cfg["capture"]["resolution_check"] = False
        fake = Camera([J_64x48])
        with fake.patched():
            self.assertEqual(capture.load_expected_sizes(self.cfg), {})
            with mock.patch.object(capture, "within_window", return_value=True):
                capture.run_once(self.cfg, None, {}, None, None, {})
        self.assertEqual(fake.posts, [], "requests.post (GetEnc) was never called")
        self.assertEqual(len(fake.gets), 1, "control: the Snap itself still happened")

    def test_the_setting_defaults_to_on_and_ignores_junk(self):
        self.assertTrue(common.capture_resolution_check({}))
        self.assertTrue(common.capture_resolution_check({"capture": {"resolution_check": None}}))
        self.assertFalse(common.capture_resolution_check({"capture": {"resolution_check": False}}))
        self.assertTrue(common.capture_resolution_check({"capture": {"resolution_check": "no"}}))


class Checking(Base):
    def test_a_matching_snapshot_is_saved_as_today(self):
        fake = Camera([J_64x48])
        path, size = self.snap(fake)
        self.assertEqual(path.parent, self.day)
        self.assertEqual(path.read_bytes(), J_64x48)
        self.assertEqual(fake.posts, [], "a match needs no GetEnc")

    def test_a_mismatch_with_a_changed_camera_setting_is_saved_and_the_expectation_updated(self):
        sizes = self.sizes()
        fake = Camera([J_96x72], [enc_reply(main="96*72", sub="36*64")])
        with self.assertLogs("capture", "INFO") as logs:
            path, _ = self.snap(fake, sizes)
        self.assertEqual(path.parent, self.day)
        self.assertEqual(sizes["front"].main, (96, 72))
        self.assertEqual(len(fake.posts), 1, "the camera was asked again")
        self.assertEqual(len(fake.gets), 1, "and no retry was needed")
        self.assertIn("main stream is now 96x72", "\n".join(logs.output))

    def test_a_mismatch_whose_retry_matches_saves_the_retry(self):
        fake = Camera([J_36x64, J_64x48])         # first Snap wrong, second right
        path, _ = self.snap(fake)
        self.assertEqual(path.parent, self.day)
        self.assertEqual(path.read_bytes(), J_64x48, "the retried frame, not the first one")
        self.assertEqual(len(fake.gets), 2)
        fake.sleep.assert_called_once_with(2)
        self.assertEqual(len(fake.posts), 1, "GetEnc was re-asked once before the retry")

    def test_a_mismatch_twice_goes_to_offsize_and_the_warning_names_the_substream(self):
        fake = Camera([J_36x64, J_36x64])          # both Snaps are 36x64 == the sub-stream size
        with self.assertLogs("capture", "WARNING") as logs:
            path, _ = self.snap(fake)
        self.assertEqual(path.parent, self.day / "offsize")
        self.assertEqual(list(self.day.glob("*.jpg")), [], "nothing in the day folder itself")
        self.assertEqual(len(fake.gets), 2, "retried exactly once")
        self.assertEqual(logs.output[-1].split(":", 2)[2],
                         "front: snapshot is 36x64, camera is set to 64x48 (that is its sub-stream size)"
                         " — kept in offsize/")

    def test_the_substream_clause_only_when_the_size_is_the_substream_size(self):
        fake = Camera([J_96x72, J_96x72])          # wrong, and not the sub-stream's 36x64
        with self.assertLogs("capture", "WARNING") as logs:
            path, _ = self.snap(fake)
        self.assertEqual(path.parent.name, "offsize")
        msg = logs.output[-1]
        self.assertIn("snapshot is 96x72, camera is set to 64x48 — kept in offsize/", msg)
        self.assertNotIn("sub-stream", msg)

    def test_offsize_is_a_capture_miss_with_its_own_reason(self):
        fake = Camera([J_36x64, J_36x64])
        with fake.patched(), mock.patch.object(capture, "within_window", return_value=True), \
                self.assertLogs("capture", "WARNING"):
            capture.run_once(self.cfg, None, {}, None, None, self.sizes())
        [miss] = common.read_capture_misses(self.cfg)
        self.assertEqual((miss["camera"], miss["reason"]), ("front", "wrong_size"))
        self.assertEqual(list(self.root.glob("snapshots/front/*/*.jpg")), [], "no frame for the builds")
        self.assertEqual(len(list(self.root.glob("snapshots/front/*/offsize/*.jpg"))), 1)

    def test_a_good_frame_is_not_a_miss(self):
        with Camera([J_64x48]).patched(), mock.patch.object(capture, "within_window", return_value=True):
            capture.run_once(self.cfg, None, {}, None, None, self.sizes())
        self.assertEqual(common.read_capture_misses(self.cfg), [])
        self.assertEqual(len(list(self.root.glob("snapshots/front/*/*.jpg"))), 1)

    def test_an_unreadable_jpeg_is_set_aside_too(self):
        junk = b"\xff\xd8\xff\xe0JFIF"             # starts like a JPEG, has no frame header
        fake = Camera([junk, junk])
        with self.assertLogs("capture", "WARNING") as logs:
            path, _ = self.snap(fake)
        self.assertEqual(path.parent.name, "offsize")
        self.assertIn("an unreadable size", logs.output[-1])

    def test_a_quarantined_off_position_frame_skips_the_check(self):
        fake = Camera([J_36x64])
        path, _ = self.snap(fake, quarantine=True)
        self.assertEqual(path.parent.name, "offposition")
        self.assertEqual(fake.posts, [])
        self.assertEqual(len(fake.gets), 1)

    def test_without_an_expectation_nothing_is_checked(self):
        fake = Camera([J_36x64])
        path, _ = self.snap(fake, sizes={})
        self.assertEqual(path.parent, self.day)
        self.assertEqual(fake.posts, [])

    def test_the_check_runs_through_run_once_only_for_cameras_that_have_an_expectation(self):
        fake = Camera([J_36x64])
        with fake.patched(), mock.patch.object(capture, "within_window", return_value=True):
            capture.run_once(self.cfg, None, {}, None, None, {})        # no expectation: saved as is
        self.assertEqual(len(list(self.root.glob("snapshots/front/*/*.jpg"))), 1)


class PruneAndLabels(Base):
    def test_offsize_leaves_with_its_day_folder(self):
        day = self.root / "snapshots" / "front" / "2026-01-01"
        (day / "offsize").mkdir(parents=True)
        (day / "offsize" / "100000.jpg").write_bytes(J_36x64)
        (day / "100000.jpg").write_bytes(J_64x48)
        (day / common.YEARLY_ARCHIVED_MARKER).write_text("")
        self.cfg["storage"]["keep_snapshots_days"] = 1
        with self.assertLogs("capture", "INFO"):
            capture.prune_old_snapshots(self.cfg, None)
        self.assertFalse(day.exists(), "the whole day folder, offsize/ included, was pruned")

    def test_a_day_with_only_offsize_frames_has_no_newest_frame(self):
        day = self.root / "snapshots" / "front" / "2026-12-12" / "offsize"
        day.mkdir(parents=True)
        (day / "100000.jpg").write_bytes(J_36x64)
        self.assertIsNone(common.newest_frame(self.cfg, "front"))

    def test_the_ui_has_a_label_for_the_reason(self):
        js = (ROOT / "webapp" / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertRegex(js, r'wrong_size: "[^"]+offsize/')


class Wiring(ReloadEnv):
    def test_expected_sizes_are_read_at_start_and_after_a_reload(self):
        calls = []

        def spy(cfg):
            calls.append(cfg["capture"]["interval_seconds"])
            return {"front": capture.ExpectedSize((64, 48))}
        with mock.patch.object(capture, "load_expected_sizes", spy):
            state, watcher = self.started()
            self.assertEqual(state.rt.sizes, {}, "build_runtime itself asks nobody")
            self.write(self.cfg_with(interval=30))
            self.assertTrue(self.reload(state, watcher))
        self.assertEqual(calls, [30], "asked once, with the NEW config, on reload")
        self.assertEqual(state.rt.sizes["front"].main, (64, 48))

    def cfg_with(self, interval):
        from test_rl26_capture_reload import cfg_dict
        return cfg_dict(self.data, capture={"interval_seconds": interval})

    def test_the_loop_reads_them_at_startup_and_hands_them_to_run_once(self):
        from test_rl26_capture_reload import FakeClock, StopLoop
        seen = {}

        def on_sleep(clock, n):
            if n >= 11:
                raise StopLoop
        clock = FakeClock(60_000 * 60 + 10, on_sleep)
        sizes = {"front": capture.ExpectedSize((64, 48))}
        with mock.patch.object(capture, "load_expected_sizes", return_value=sizes) as load, \
                mock.patch.object(capture, "run_once",
                                  side_effect=lambda *a, **k: seen.setdefault("args", a)), \
                mock.patch.object(capture, "prune_old_snapshots"), \
                mock.patch.object(capture, "time", clock), \
                mock.patch.object(capture, "start_mqtt"), \
                self.assertRaises(StopLoop):
            capture.loop(common.load_config(str(self.path)), str(self.path),
                         common.config_signature(self.path))
        self.assertEqual(load.call_count, 1)
        self.assertIs(seen["args"][5], sizes, "run_once got the loaded expectations")


class Validation(unittest.TestCase):
    def problems(self, **sections):
        base = {"cameras": [], "capture": {}, "storage": {}, "daily_video": {}, "yearly": {}}
        for key, value in sections.items():
            base[key].update(value)
        return config_validation.validate_config(base)

    def test_resolution_check_must_be_a_boolean(self):
        self.assertEqual(self.problems(capture={"resolution_check": False}), [])
        self.assertTrue(any("capture.resolution_check" in p for p in self.problems(capture={"resolution_check": "yes"})))

    def test_max_mismatched_frames_range(self):
        for good in (0, 360, 100000):
            self.assertEqual(self.problems(daily_video={"max_mismatched_frames": good}), [], good)
        for bad in (-1, 100001, 1.5, True, "5"):
            self.assertTrue(any("daily_video.max_mismatched_frames" in p
                                for p in self.problems(daily_video={"max_mismatched_frames": bad})), bad)

    def test_yearly_mismatch_mode(self):
        for good in ("resize", "drop"):
            self.assertEqual(self.problems(yearly={"mismatched_resolution": good}), [])
        problem = self.problems(yearly={"mismatched_resolution": "ignore"})
        self.assertTrue(problem and "resize, drop" in problem[0])


if __name__ == "__main__":
    unittest.main()
