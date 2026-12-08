"""Tests for RL-24, the Home dashboard's server side (stdlib unittest; no
network, no real ffmpeg needed): the MP4 duration reader, the closed-day
availability cache, build history, /api/builds, the downscaled latest frame,
and the next solstice/equinox.

    python -m unittest discover -s tests -v

ffmpeg is replaced by a small shell script on PATH that records how it was
called and writes a marker file, so "made once per frame" is checked on the
transport (the process that was started), not on a wrapper.
"""

import datetime as dt
import json
import logging
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import availability  # noqa: E402
import build_timelapse  # noqa: E402
import common  # noqa: E402
import events  # noqa: E402
import forecast  # noqa: E402
from webapp import app as webapp  # noqa: E402


# --------------------------------------------------------------- fixtures

def box(kind, payload):
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def mvhd(seconds, timescale=1000, version=0):
    if version == 1:
        body = (b"\x01\x00\x00\x00" + struct.pack(">QQIQ", 0, 0, timescale, int(seconds * timescale))
                + b"\x00" * 80)
    else:
        body = (b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, timescale, int(seconds * timescale))
                + b"\x00" * 80)
    return box(b"mvhd", body)


def make_mp4(path, seconds, timescale=1000, version=0, moov_first=True, mdat_bytes=2048,
             wide_mdat=False):
    """A small, well-formed MP4: ftyp, moov(mvhd) and an mdat of padding. With
    moov_first False the movie box comes AFTER the media data (what ffmpeg writes
    without faststart), so the reader has to seek over mdat to find it."""
    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
    moov = box(b"moov", mvhd(seconds, timescale, version))
    if wide_mdat:   # a 64-bit box size: size field 1, then the real size
        mdat = struct.pack(">I", 1) + b"mdat" + struct.pack(">Q", 16 + mdat_bytes) + b"\x00" * mdat_bytes
    else:
        mdat = box(b"mdat", b"\x00" * mdat_bytes)
    data = ftyp + (moov + mdat if moov_first else mdat + moov)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(data)
    return data


FAKE_FFMPEG = """#!/bin/sh
# Test double for ffmpeg: logs its arguments, writes a marker thumbnail.
echo "$@" >> "$FAKE_FFMPEG_LOG"
sleep "${FAKE_FFMPEG_SLEEP:-0}"
case "$FAKE_FFMPEG_MODE" in
  fail) echo "boom /secret/path" >&2; exit 1 ;;
  empty) for last; do :; done; : > "$last"; exit 0 ;;
esac
for last; do :; done
printf 'THUMB' > "$last"
"""


def cfg_for(root, cameras=("front",), **over):
    cfg = {
        "cameras": [{"name": n, "host": "192.168.1.20", "channel": 0,
                     "username": "admin", "password": "${REOLINK_PASSWORD}"} for n in cameras],
        "capture": {"interval_seconds": 60},
        "storage": {"root": Path(root)},
        "daily_video": {}, "yearly": {}, "events": {},
    }
    cfg.update(over)
    return cfg


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "data"
        self.root.mkdir()
        self.cfg = cfg_for(self.root)

    def frames(self, camera, date, seconds, mtime=None):
        """Empty .jpg files named HHMMSS for the given seconds-of-day."""
        d = self.root / "snapshots" / camera / date.isoformat()
        d.mkdir(parents=True, exist_ok=True)
        for sec in seconds:
            f = d / f"{sec // 3600:02d}{sec % 3600 // 60:02d}{sec % 60:02d}.jpg"
            f.write_bytes(b"JPEG")
            if mtime:
                os.utime(f, (mtime, mtime))
        return d


# ------------------------------------------------------------- mp4 duration

class Mp4Duration(Base):
    def test_reads_version_0_and_1_headers_with_moov_before_or_after_the_media(self):
        cases = [(12.5, 1000, 0, True), (90.0, 600, 0, False), (3725.25, 1000, 1, True),
                 (7.0, 90000, 1, False)]
        for seconds, scale, version, moov_first in cases:
            path = self.tmp / f"v{version}-{moov_first}-{scale}.mp4"
            make_mp4(path, seconds, scale, version, moov_first)
            self.assertEqual(common.mp4_duration_seconds(path), round(seconds, 2),
                             (seconds, scale, version, moov_first))

    def test_a_64_bit_media_box_is_skipped_over(self):
        path = self.tmp / "wide.mp4"
        make_mp4(path, 33.0, moov_first=False, wide_mdat=True)
        self.assertEqual(common.mp4_duration_seconds(path), 33.0)

    def test_truncated_or_foreign_files_give_none_not_a_crash(self):
        good = make_mp4(self.tmp / "good.mp4", 10.0, moov_first=False)
        self.assertEqual(common.mp4_duration_seconds(self.tmp / "good.mp4"), 10.0)   # precondition
        for name, data in {
            "cut-in-moov.mp4": good[:-30],      # the movie box runs past the end
            "cut-in-header.mp4": good[:20],
            "empty.mp4": b"",
            "text.mp4": b"this is not a video at all, just text padding" * 4,
            "zero-timescale.mp4": None,
        }.items():
            path = self.tmp / name
            if data is None:
                make_mp4(path, 5.0, timescale=0)
            else:
                path.write_bytes(data)
            self.assertIsNone(common.mp4_duration_seconds(path), name)
        self.assertIsNone(common.mp4_duration_seconds(self.tmp / "missing.mp4"))

    def test_a_box_that_claims_to_be_huge_does_not_loop_or_read_the_world(self):
        path = self.tmp / "liar.mp4"
        path.write_bytes(struct.pack(">I", 2 ** 31) + b"moov" + b"\x00" * 64)
        self.assertIsNone(common.mp4_duration_seconds(path))

    def test_cached_by_path_mtime_and_size(self):
        path = self.tmp / "c.mp4"
        make_mp4(path, 10.0)
        real = common._mp4_duration_uncached
        with mock.patch.object(common, "_mp4_duration_uncached", side_effect=real) as spy:
            self.assertEqual(common.mp4_duration_seconds(path), 10.0)
            self.assertEqual(spy.call_count, 1)                    # the read happened
            self.assertEqual(common.mp4_duration_seconds(path), 10.0)
            self.assertEqual(spy.call_count, 1)                    # and was not repeated
            make_mp4(path, 20.0, mdat_bytes=4096)                  # a rebuild: new size and mtime
            self.assertEqual(common.mp4_duration_seconds(path), 20.0)
            self.assertEqual(spy.call_count, 2)


class VideosApi(Base):
    def test_videos_list_carries_duration_and_built_time(self):
        make_mp4(self.root / "videos" / "front" / "daily" / "2026-12-05.mp4", 42.0)
        (self.root / "videos" / "front" / "daily" / "2026-12-04.mp4").write_bytes(b"not an mp4")
        client = webapp.create_app(self.cfg, None).test_client()
        videos = {v["label"]: v for v in client.get("/api/videos").get_json()["videos"]}
        self.assertEqual(set(videos), {"2026-12-05", "2026-12-04"})
        self.assertEqual(videos["2026-12-05"]["duration_s"], 42.0)
        self.assertIsNone(videos["2026-12-04"]["duration_s"])
        built = dt.datetime.fromisoformat(videos["2026-12-05"]["built_at"])
        self.assertIsNotNone(built.utcoffset())
        self.assertLess(abs(built.timestamp() - time.time()), 60)


# ------------------------------------------------------------ availability

class AvailabilityCache(Base):
    TODAY = dt.date(2026, 12, 6)

    def setUp(self):
        super().setUp()
        self.mtime = time.time() - 5 * 86400
        for back in (1, 2, 3):
            self.frames("front", self.TODAY - dt.timedelta(days=back),
                        range(8 * 3600, 9 * 3600, 60), mtime=self.mtime)
        self.frames("front", self.TODAY, range(0, 600, 60))

    def report(self, days=4):
        return availability.report(self.cfg, days=days, today=self.TODAY)

    def spy(self):
        calls = []
        real = availability.camera_day_report

        def wrapper(cfg, cam, date, *a, **kw):
            calls.append(date)
            return real(cfg, cam, date, *a, **kw)
        return calls, mock.patch.object(availability, "camera_day_report", wrapper)

    def cached_keys(self):
        return set(json.loads(availability.cache_path(self.cfg).read_text())["entries"])

    def test_closed_days_are_cached_and_today_never(self):
        first = self.report()
        self.assertTrue(availability.cache_path(self.cfg).is_file())       # the write happened
        self.assertEqual(self.cached_keys(),
                         {f"{(self.TODAY - dt.timedelta(days=b)).isoformat()}|front" for b in (1, 2, 3)})
        calls, patch = self.spy()
        with patch:
            second = self.report()
        self.assertEqual([d for d in calls if d < self.TODAY], [])          # no closed day recomputed
        self.assertEqual(calls, [self.TODAY])                               # today was
        self.assertEqual(second["days"], first["days"])
        self.assertEqual(first["days"][1]["cameras"][0]["captured"], 60)    # real numbers, not empty

    def test_today_reflects_new_frames_immediately(self):
        self.report()
        before = self.report()["days"][0]["cameras"][0]["captured"]
        self.frames("front", self.TODAY, [3600, 3660])
        self.assertEqual(self.report()["days"][0]["cameras"][0]["captured"], before + 2)
        self.assertNotIn(f"{self.TODAY.isoformat()}|front", self.cached_keys())

    def test_a_changed_snapshot_folder_is_a_miss(self):
        self.report()
        yesterday = self.TODAY - dt.timedelta(days=1)
        d = self.frames("front", yesterday, [9 * 3600 + 5])                  # one more frame
        os.utime(d, (self.mtime + 99, self.mtime + 99))                     # a distinct mtime
        calls, patch = self.spy()
        with patch:
            out = self.report()
        self.assertIn(yesterday, calls)
        self.assertNotIn(self.TODAY - dt.timedelta(days=2), calls)          # only that day
        self.assertEqual(out["days"][1]["cameras"][0]["captured"], 61)
        self.assertEqual(self.report()["days"][1]["cameras"][0]["captured"], 61)   # and now cached

    def test_a_changed_daily_video_is_a_miss(self):
        old = self.TODAY - dt.timedelta(days=9)         # frames pruned: only the video is left
        video = self.root / "videos" / "front" / "daily" / f"{old.isoformat()}.mp4"
        make_mp4(video, 5.0)
        with mock.patch.object(availability, "probe_frame_count", return_value=100) as probe:
            first = availability.report(self.cfg, days=10, today=self.TODAY)
            self.assertEqual(probe.call_count, 1)                           # counted once ...
            again = availability.report(self.cfg, days=10, today=self.TODAY)
            self.assertEqual(probe.call_count, 1)                           # ... and not again
            make_mp4(video, 5.0, mdat_bytes=5000)                           # rebuilt
            availability.report(self.cfg, days=10, today=self.TODAY)
            self.assertEqual(probe.call_count, 2)
        self.assertEqual(first["days"][9]["cameras"][0]["captured"], 100)
        self.assertEqual(again["days"], first["days"])

    def test_a_schedule_change_is_a_miss(self):
        self.report()
        self.cfg["capture"]["interval_seconds"] = 30
        calls, patch = self.spy()
        with patch:
            out = self.report()
        self.assertEqual(sorted(d for d in calls if d < self.TODAY),
                         sorted(self.TODAY - dt.timedelta(days=b) for b in (1, 2, 3)))
        self.assertEqual(out["days"][1]["cameras"][0]["interval_seconds"], 30)

    def test_an_unreadable_cache_is_a_miss_that_gets_rewritten(self):
        expected = self.report()
        path = availability.cache_path(self.cfg)
        for junk in ("{not json", json.dumps(["wrong", "shape"]), ""):
            path.write_text(junk)
            with self.assertLogs("availability", "WARNING"):
                out = self.report()
            self.assertEqual(out["days"], expected["days"])
            self.assertEqual(len(self.cached_keys()), 3, junk)              # rewritten, valid

    def test_a_cache_that_cannot_be_written_does_not_fail_the_report(self):
        with mock.patch.object(availability.os, "replace", side_effect=PermissionError("denied")), \
                self.assertLogs("availability", "WARNING"):
            out = self.report()
        self.assertEqual(len(out["days"]), 4)
        self.assertFalse(availability.cache_path(self.cfg).exists())
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.endswith(".tmp")], [])

    def test_two_writers_merge_instead_of_overwriting(self):
        self.report(days=2)                                                 # worker A: yesterday only
        only_a = self.cached_keys()
        other = {"2026-12-03|front": {"fp": {}, "report": {}}}              # worker B's entry
        availability._write_cache(self.cfg, other, self.TODAY)
        self.assertEqual(self.cached_keys(), only_a | set(other))

    def test_old_entries_are_dropped_on_write(self):
        stale = (self.TODAY - dt.timedelta(days=availability.CACHE_KEEP_DAYS + 5)).isoformat()
        availability._write_cache(self.cfg, {f"{stale}|front": {"fp": {}, "report": {}}}, self.TODAY)
        availability._write_cache(self.cfg, {}, self.TODAY)
        self.assertNotIn(f"{stale}|front", self.cached_keys())

    def test_latest_frames_age_and_window(self):
        self.root = self.tmp / "own"                # frames older than setUp's would not be the newest
        self.cfg = cfg_for(self.root)
        newest = time.time() - 200
        self.frames("front", dt.date.today(), [3600], mtime=newest)
        now = dt.datetime.fromtimestamp(newest + 200)
        info = availability.latest_frames(self.cfg, now=now)["front"]
        self.assertAlmostEqual(info["age_seconds"], 200, delta=1)    # file times are rounded
        self.assertTrue(info["frame"].endswith("/010000.jpg"))
        self.assertTrue(info["in_window"])
        self.assertEqual(info["interval_seconds"], 60)
        # Outside a configured capture window the camera is not expected to be capturing.
        self.cfg["capture"].update(start_time="08:00", end_time="09:00")
        noon = dt.datetime.combine(now.date(), dt.time(12, 0))
        self.assertFalse(availability.latest_frames(self.cfg, now=noon)["front"]["in_window"])

    def test_the_window_is_judged_on_the_capture_timezone_clock(self):
        # A window of 08:00-09:00 and a moment that is 08:30 in UTC+14 but 06:30
        # in UTC-12: only the capture timezone's clock may decide (a UTC
        # container judging by its own clock would get it wrong).
        from datetime import timezone
        self.cfg["capture"].update(start_time="08:00", end_time="09:00")
        moment = dt.datetime(2026, 12, 6, 18, 30, tzinfo=timezone.utc)
        ahead, behind = timezone(dt.timedelta(hours=14)), timezone(dt.timedelta(hours=-12))
        with mock.patch("common.datetime") as fake:
            fake.now.side_effect = lambda tz=None: moment.astimezone(tz) if tz else moment.replace(tzinfo=None)
            self.assertTrue(availability.latest_frames(self.cfg, tz=ahead)["front"]["in_window"])
            self.assertFalse(availability.latest_frames(self.cfg, tz=behind)["front"]["in_window"])
            self.assertTrue(fake.now.called)                # the clock was the one consulted

    def test_a_camera_with_no_frames_reports_none(self):
        cfg = cfg_for(self.root, cameras=("front", "empty"))
        info = availability.latest_frames(cfg)["empty"]
        self.assertIsNone(info["age_seconds"])
        self.assertIsNone(info["frame"])

    def test_the_route_serves_the_latest_map_and_never_exception_text(self):
        client = webapp.create_app(self.cfg, None).test_client()
        body = client.get("/api/availability?days=1").get_json()
        self.assertIn("front", body["latest"])
        self.assertEqual(len(body["days"]), 1)
        with mock.patch.object(availability, "report", side_effect=RuntimeError("SECRET-DETAIL /x/y")), \
                self.assertLogs("reolapse.web", "ERROR"):
            res = client.get("/api/availability")
        self.assertEqual(res.status_code, 500)
        self.assertNotIn("SECRET-DETAIL", res.get_data(as_text=True))


# ----------------------------------------------------------- build history

class BuildHistory(Base):
    NOW = dt.datetime(2026, 12, 6, 12, 0, 0)

    def lines(self):
        return [json.loads(x) for x in common.build_history_path(self.cfg).read_text().splitlines()]

    def test_append_keeps_recent_lines_and_prunes_old_ones(self):
        common.record_build_history(self.cfg, "daily", "2026-08-01", ["front"], True, 5,
                                    now=self.NOW - dt.timedelta(days=100))
        common.record_build_history(self.cfg, "daily", "2026-11-20", ["front"], True, 6,
                                    now=self.NOW - dt.timedelta(days=16))
        self.assertEqual([x["label"] for x in self.lines()], ["2026-08-01", "2026-11-20"])  # not pruned yet
        common.record_build_history(self.cfg, "yearly", "2026", ["front", "back"], True, 90, now=self.NOW)
        got = self.lines()
        self.assertEqual([x["label"] for x in got], ["2026-11-20", "2026"])               # the 100-day line went
        self.assertEqual(got[1], {"kind": "yearly", "label": "2026", "cameras": ["front", "back"],
                                  "ok": True, "seconds": 90.0, "finished_at": "2026-12-06 12:00:00",
                                  "reason": ""})

    def test_a_failure_carries_only_a_fixed_phrase(self):
        for key in ("cameras_failed", "interrupted", "events_failed", "no-such-key", None):
            entry = common.record_build_history(self.cfg, "daily", "d", [], False, 1,
                                                reason_key=key, now=self.NOW)
            self.assertIn(entry["reason"], common.BUILD_REASONS.values())
        self.assertEqual(entry["reason"], common.BUILD_REASONS["failed"])
        self.assertEqual(common.record_build_history(self.cfg, "daily", "d", [], True, 1,
                                                     reason_key="cameras_failed", now=self.NOW)["reason"], "")

    def test_a_damaged_line_costs_only_itself(self):
        common.record_build_history(self.cfg, "daily", "a", [], True, 1, now=self.NOW)
        with open(common.build_history_path(self.cfg), "a") as f:
            f.write("{cut off\n[1, 2]\n")
        common.record_build_history(self.cfg, "daily", "b", [], True, 1,
                                    now=self.NOW + dt.timedelta(seconds=1))
        self.assertEqual([x["label"] for x in common.read_build_history(self.cfg, now=self.NOW)], ["b", "a"])

    def run_status(self, body, camera_list=("front", "back")):
        """Run `body(heartbeat)` inside build_status and return the history lines."""
        try:
            with build_timelapse.build_status(self.cfg, "daily", "2026-12-05") as beat:
                beat.cameras = list(camera_list)
                body(beat)
        except BaseException:      # the build's own error still propagates
            pass
        return self.lines()

    def test_an_exception_never_reaches_the_history_file(self):
        def body(beat):
            raise RuntimeError("ffmpeg died: /home/someone/secret.jpg token=abc123")
        (line,) = self.run_status(body)
        self.assertFalse(line["ok"])
        self.assertEqual(line["reason"], common.BUILD_REASONS["interrupted"])
        text = common.build_history_path(self.cfg).read_text()
        for leak in ("ffmpeg died", "secret.jpg", "abc123"):
            self.assertNotIn(leak, text)
        self.assertEqual(line["cameras"], ["front", "back"])

    def test_cameras_that_failed_are_a_different_fixed_phrase(self):
        def body(beat):
            beat.failed.append("back")
            raise RuntimeError("daily build failed for: back")
        (line,) = self.run_status(body)
        self.assertEqual(line["reason"], common.BUILD_REASONS["cameras_failed"])

    def test_a_good_build_is_recorded_ok(self):
        (line,) = self.run_status(lambda beat: None)
        self.assertTrue(line["ok"])
        self.assertEqual((line["kind"], line["label"], line["reason"]), ("daily", "2026-12-05", ""))

    def test_a_history_write_failure_does_not_fail_the_build(self):
        with mock.patch.object(build_timelapse, "record_build_history", side_effect=OSError("disk full")), \
                self.assertLogs("timelapse", "ERROR"):
            with build_timelapse.build_status(self.cfg, "daily", "2026-12-05"):
                pass                       # no exception escapes
        status = json.loads((self.root / "build_status.json").read_text())
        self.assertTrue(status["last"]["ok"])

    def test_cmd_daily_records_one_line_with_the_failed_cameras_reason(self):
        self.cfg = cfg_for(self.root, cameras=("front", "back"))
        args = mock.Mock(date="2026-12-05", camera=None)

        def build(cfg, cam, date, season, progress=None):
            if cam["name"] == "back":
                raise RuntimeError("SECRET-FRAME-ERROR")
        with mock.patch.object(build_timelapse, "build_camera_day", side_effect=build) as bcd, \
                mock.patch.object(build_timelapse, "build_timezone", return_value=None), \
                mock.patch.object(build_timelapse, "season_metadata", return_value=None), \
                mock.patch.object(build_timelapse, "build_event_videos"), \
                mock.patch.object(build_timelapse, "prune_daily_videos"), \
                mock.patch.object(build_timelapse, "prune_event_videos"), \
                mock.patch("storage_stats.write_stats"), \
                self.assertLogs("timelapse", "ERROR"):
            with self.assertRaises(RuntimeError):
                build_timelapse.cmd_daily(self.cfg, args)
        self.assertEqual(bcd.call_count, 2)                                  # the loop reached both cameras
        (line,) = self.lines()
        self.assertEqual((line["kind"], line["label"], line["ok"]), ("daily", "2026-12-05", False))
        self.assertEqual(line["cameras"], ["front", "back"])
        self.assertEqual(line["reason"], common.BUILD_REASONS["cameras_failed"])
        self.assertNotIn("SECRET-FRAME-ERROR", common.build_history_path(self.cfg).read_text())

    def test_event_builds_are_recorded_ok_and_failed(self):
        args = mock.Mock(date="2026-12-05", camera=None)
        with mock.patch.object(build_timelapse, "build_timezone", return_value=None), \
                mock.patch.object(build_timelapse, "build_event_videos") as bev:
            build_timelapse.cmd_events(self.cfg, args)
            bev.side_effect = RuntimeError("SECRET-EVENT-ERROR")
            with self.assertRaises(RuntimeError):
                build_timelapse.cmd_events(self.cfg, args)
        ok, failed = self.lines()
        self.assertEqual((ok["kind"], ok["ok"]), ("event", True))
        self.assertEqual((failed["kind"], failed["ok"], failed["reason"]),
                         ("event", False, common.BUILD_REASONS["failed"]))
        self.assertNotIn("SECRET-EVENT-ERROR", common.build_history_path(self.cfg).read_text())


class BuildsApi(Base):
    def setUp(self):
        super().setUp()
        now = dt.datetime.now().replace(microsecond=0)
        for days_ago, ok, seconds, label in ((20, True, 999, "old"), (3, True, 60, "a"),
                                             (2, False, 5, "b"), (1, True, 120, "c")):
            common.record_build_history(self.cfg, "daily", label, ["front"], ok, seconds,
                                        reason_key=None if ok else "cameras_failed",
                                        now=now - dt.timedelta(days=days_ago))
        self.client = webapp.create_app(self.cfg, None).test_client()

    def test_totals_and_order(self):
        body = self.client.get("/api/builds?days=7").get_json()
        self.assertEqual([b["label"] for b in body["builds"]], ["c", "b", "a"])   # newest first, no "old"
        self.assertEqual((body["built"], body["failed"], body["days"]), (2, 1, 7))
        self.assertEqual(body["avg_seconds"], 90.0)                              # ok builds only
        self.assertTrue(body["recorded"])
        self.assertEqual(body["builds"][1]["reason"], common.BUILD_REASONS["cameras_failed"])

    def test_default_window_is_seven_days_and_bad_values_fall_back(self):
        self.assertEqual(self.client.get("/api/builds").get_json()["days"], 7)
        self.assertEqual(self.client.get("/api/builds?days=abc").get_json()["days"], 7)
        wide = self.client.get("/api/builds?days=30").get_json()
        self.assertEqual(wide["built"], 3)                                       # "old" is back
        self.assertEqual(self.client.get("/api/builds?days=9999").get_json()["days"], common.BUILD_HISTORY_DAYS[0])

    def test_no_history_says_so_rather_than_claiming_zero_builds(self):
        common.build_history_path(self.cfg).unlink()
        body = self.client.get("/api/builds").get_json()
        self.assertEqual((body["built"], body["failed"], body["avg_seconds"], body["recorded"]),
                         (0, 0, None, False))

    def test_history_older_than_the_window_still_counts_as_recorded(self):
        common.build_history_path(self.cfg).write_text(json.dumps(
            {"kind": "daily", "label": "x", "cameras": [], "ok": True, "seconds": 1,
             "finished_at": (dt.datetime.now() - dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S"),
             "reason": ""}) + "\n")
        body = self.client.get("/api/builds?days=7").get_json()
        self.assertEqual((body["built"], body["recorded"]), (0, True))

    def test_a_read_error_is_a_fixed_phrase(self):
        with mock.patch.object(webapp, "read_build_history", side_effect=RuntimeError("SECRET-HIST /a/b")), \
                self.assertLogs("reolapse.web", "ERROR"):
            res = self.client.get("/api/builds")
        self.assertEqual(res.status_code, 503)
        self.assertNotIn("SECRET-HIST", res.get_data(as_text=True))

    def test_storage_refresh_failure_is_a_fixed_phrase(self):
        with mock.patch("storage_stats.write_stats", side_effect=RuntimeError("SECRET-STATS /a/b")), \
                self.assertLogs("reolapse.web", "ERROR"):
            res = self.client.post("/api/storage/refresh")
        self.assertEqual(res.status_code, 500)
        self.assertNotIn("SECRET-STATS", res.get_data(as_text=True))


# -------------------------------------------------------------- thumbnails

class Thumbnails(Base):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        exe = self.bin / "ffmpeg"
        exe.write_text(FAKE_FFMPEG)
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        self.log = self.tmp / "ffmpeg.log"
        env = mock.patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                                           "FAKE_FFMPEG_LOG": str(self.log), "FAKE_FFMPEG_MODE": "ok",
                                           "FAKE_FFMPEG_SLEEP": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.day = dt.date(2026, 12, 6)
        self.src = self.new_frame("120000", b"FULLSIZE-ONE", mtime=time.time() - 100)
        self.app = webapp.create_app(self.cfg, None)
        self.client = self.app.test_client()

    def new_frame(self, stem, data, mtime):
        d = self.root / "snapshots" / "front" / self.day.isoformat()
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{stem}.jpg"
        f.write_bytes(data)
        os.utime(f, (mtime, mtime))
        return f

    def runs(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def thumb(self):
        return self.root / "thumbs" / "latest" / "front.jpg"

    def test_made_once_per_frame_and_served_from_the_copy(self):
        first = self.client.get("/api/cameras/front/latest.jpg?w=480")
        self.assertEqual((first.status_code, first.data), (200, b"THUMB"))
        self.assertTrue(self.thumb().is_file())                            # the cache path was written
        self.assertEqual(len(self.runs()), 1)
        self.assertIn("scale='min(480,iw)':-2", self.runs()[0])
        self.assertIn(str(self.src.resolve()), self.runs()[0])
        self.assertEqual(first.mimetype, "image/jpeg")
        self.assertEqual(first.headers["Cache-Control"], "no-cache")

        again = self.client.get("/api/cameras/front/latest.jpg?w=480&f=whatever")
        self.assertEqual(again.data, b"THUMB")
        self.assertEqual(len(self.runs()), 1)                              # a hit: ffmpeg not started

        self.new_frame("120100", b"FULLSIZE-TWO", mtime=time.time() - 50)  # a new newest frame
        self.assertEqual(self.client.get("/api/cameras/front/latest.jpg?w=480").data, b"THUMB")
        self.assertEqual(len(self.runs()), 2)
        self.assertIn("120100.jpg", self.runs()[1])

        self.assertIn("min(480,iw)", self.runs()[1])
        self.assertEqual([p.name for p in (self.root / "thumbs" / "latest").iterdir()
                          if ".tmp" in p.name], [])

    def test_without_w_the_full_frame_is_served_exactly_as_before(self):
        res = self.client.get("/api/cameras/front/latest.jpg")
        self.assertEqual((res.status_code, res.data), (200, b"FULLSIZE-ONE"))
        self.assertEqual(res.headers["Cache-Control"], "no-store")
        self.assertEqual(self.runs(), [])
        self.assertFalse(self.thumb().exists())

    def test_any_width_but_480_and_unknown_cameras_are_refused_before_ffmpeg(self):
        # Public route: only the Home cards' width, so alternating values can't
        # keep the server re-encoding.
        for w in ("64", "320", "479", "481", "960", "0", "-5", "abc", "", "480.5", "1e3", "0480"):
            res = self.client.get(f"/api/cameras/front/latest.jpg?w={w}")
            self.assertEqual(res.status_code, 400, w)
        for name in ("nobody", "..", "front%2F..%2Ffront"):
            self.assertEqual(self.client.get(f"/api/cameras/{name}/latest.jpg?w=480").status_code, 404, name)
        self.assertEqual(self.runs(), [])                                  # nothing reached ffmpeg
        self.assertEqual(self.client.get("/api/cameras/front/latest.jpg?w=480").data, b"THUMB")
        self.assertEqual(len(self.runs()), 1)                              # the allowed width did reach it

    def test_a_failing_ffmpeg_falls_back_to_the_full_frame_and_leaves_nothing_behind(self):
        with mock.patch.dict(os.environ, {"FAKE_FFMPEG_MODE": "fail"}), \
                self.assertLogs("reolapse.web", "WARNING") as logs:
            res = self.client.get("/api/cameras/front/latest.jpg?w=480")
        self.assertEqual(len(self.runs()), 1)                              # ffmpeg really ran
        self.assertEqual((res.status_code, res.data), (200, b"FULLSIZE-ONE"))
        self.assertFalse(self.thumb().exists())
        self.assertNotIn("/secret/path", res.get_data(as_text=True))
        self.assertIn("/secret/path", "\n".join(logs.output))              # the detail is in the log
        self.assertEqual([p.name for p in (self.root / "thumbs" / "latest").iterdir()], [])

    def test_an_empty_output_is_a_failure_too(self):
        with mock.patch.dict(os.environ, {"FAKE_FFMPEG_MODE": "empty"}), \
                self.assertLogs("reolapse.web", "WARNING"):
            res = self.client.get("/api/cameras/front/latest.jpg?w=480")
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(res.data, b"FULLSIZE-ONE")
        self.assertFalse(self.thumb().exists())

    def test_no_ffmpeg_at_all_falls_back(self):
        with mock.patch.object(webapp.shutil, "which", return_value=None), \
                self.assertLogs("reolapse.web", "WARNING"):
            res = self.client.get("/api/cameras/front/latest.jpg?w=480")
        self.assertEqual((res.status_code, res.data), (200, b"FULLSIZE-ONE"))
        self.assertEqual(self.runs(), [])

    def test_a_camera_with_no_frames_is_a_404_not_a_thumbnail(self):
        shutil.rmtree(self.root / "snapshots")
        self.assertEqual(self.client.get("/api/cameras/front/latest.jpg?w=480").status_code, 404)
        self.assertEqual(self.runs(), [])

    def test_threads_asking_together_start_one_ffmpeg(self):
        results = []

        def ask():
            results.append(self.app.test_client().get("/api/cameras/front/latest.jpg?w=480").data)
        with mock.patch.dict(os.environ, {"FAKE_FFMPEG_SLEEP": "0.4"}):   # long enough to overlap
            threads = [threading.Thread(target=ask) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(results, [b"THUMB"] * 6)
        self.assertEqual(len(self.runs()), 1)


# ------------------------------------------------------------- next season

# Equinox/solstice instants (UTC) from the published almanac tables.
SEASON_TABLE = {
    2026: [(0, (3, 20, 14, 46)), (1, (6, 21, 8, 24)), (2, (9, 23, 0, 5)), (3, (12, 21, 20, 50))],
    2027: [(0, (3, 20, 20, 25)), (1, (6, 21, 14, 11)), (2, (9, 23, 6, 2)), (3, (12, 22, 2, 42))],
    2028: [(0, (3, 20, 2, 17)), (1, (6, 20, 20, 2)), (2, (9, 22, 11, 45)), (3, (12, 21, 8, 20))],
}


class NextSeason(unittest.TestCase):
    """Selection, naming and day arithmetic against the published instants. The
    instants are fed in as Skyfield times so no ephemeris download is needed; the
    ephemeris itself is Skyfield's, already used by season tagging."""

    @classmethod
    def setUpClass(cls):
        from skyfield.api import load
        cls.ts = load.timescale()

    def fake_boundaries(self, year, cache_dir):
        return [(code, self.ts.utc(year, m, d, hh, mm)) for code, (m, d, hh, mm) in SEASON_TABLE[year]]

    def setUp(self):
        patch = mock.patch.object(events, "_season_boundaries", side_effect=self.fake_boundaries)
        self.spy = patch.start()
        self.addCleanup(patch.stop)
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        time.tzset()

        def restore():
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()
        self.addCleanup(restore)

    def nxt(self, y, m, d, lat=None):
        return events.next_season_boundary(dt.date(y, m, d), Path("."), lat)

    def test_northern_sequence_around_2026_2027(self):
        cases = [
            ((2026, 12, 6), ("Winter solstice", "2026-12-21", 15)),
            ((2026, 12, 21), ("Winter solstice", "2026-12-21", 0)),     # the day itself counts
            ((2026, 12, 22), ("Spring equinox", "2027-03-20", 88)),
            ((2027, 3, 21), ("Summer solstice", "2027-06-21", 92)),
            ((2027, 6, 22), ("Fall equinox", "2027-09-23", 93)),
            ((2027, 9, 24), ("Winter solstice", "2027-12-22", 89)),
            ((2027, 12, 23), ("Spring equinox", "2028-03-20", 88)),
        ]
        for today, (name, date, away) in cases:
            got = self.nxt(*today)
            self.assertEqual((got["name"], got["date"], got["days_away"]), (name, date, away), today)
        self.assertEqual(self.nxt(2026, 12, 6)["kind"], "solstice")
        self.assertEqual(self.nxt(2026, 12, 22)["kind"], "equinox")

    def test_southern_hemisphere_names_the_season_that_starts(self):
        cases = [
            ((2026, 12, 6), "Summer solstice", "2026-12-21"),
            ((2027, 3, 1), "Fall equinox", "2027-03-20"),
            ((2027, 6, 1), "Winter solstice", "2027-06-21"),
            ((2027, 9, 1), "Spring equinox", "2027-09-23"),
        ]
        for today, name, date in cases:
            got = self.nxt(*today, lat=-33.9)
            self.assertEqual((got["name"], got["date"]), (name, date), today)
        self.assertEqual(self.nxt(2026, 12, 6, lat=0.0)["name"], "Winter solstice")   # the equator is "north"

    def test_the_date_is_the_local_one(self):
        os.environ["TZ"] = "America/Chicago"
        time.tzset()
        got = self.nxt(2026, 9, 1)                  # 2026-09-23 00:05 UTC is 19:05 on the 22nd there
        self.assertEqual((got["name"], got["date"]), ("Fall equinox", "2026-09-22"))
        self.assertTrue(self.spy.called)            # the patched path was the one exercised

    def test_forecast_asks_only_when_lunar_or_season_tagging_is_on(self):
        marker = {"date": "2026-12-21", "name": "Winter solstice", "kind": "solstice", "days_away": 15}
        for events_cfg, expected in (({}, None),
                                     ({"lunar_enabled": False, "season_enabled": False}, None),
                                     ({"season_enabled": True}, marker),
                                     ({"lunar_enabled": True}, marker)):
            with mock.patch.object(events, "next_season_boundary", return_value=marker) as nsb, \
                    mock.patch.object(events, "full_moon_dates", return_value=[]), \
                    mock.patch.object(events, "moon_tags", return_value={}):
                out = forecast.build_forecast({"events": dict(events_cfg)},
                                              Path(tempfile.gettempdir()), days=2)
            self.assertEqual(out["next_season"], expected, events_cfg)
            self.assertEqual(nsb.called, expected is not None, events_cfg)

    def test_forecast_passes_the_configured_latitude_for_the_hemisphere(self):
        marker = {"date": "2026-12-21", "name": "Summer solstice", "kind": "solstice", "days_away": 15}
        for events_cfg, lat in (({"season_enabled": True, "latitude": -33.9, "longitude": 151.2}, -33.9),
                                ({"season_enabled": True}, None),
                                ({"season_enabled": True, "latitude": True}, None)):
            with mock.patch.object(events, "next_season_boundary", return_value=marker) as nsb:
                forecast.build_forecast({"events": dict(events_cfg)}, Path(tempfile.gettempdir()), days=2)
            nsb.assert_called_once()
            self.assertEqual(nsb.call_args.args[2], lat, events_cfg)

    def test_a_lookup_failure_leaves_next_season_empty(self):
        with mock.patch.object(events, "next_season_boundary", side_effect=RuntimeError("no ephemeris")), \
                self.assertLogs("forecast", "WARNING"):
            out = forecast.build_forecast({"events": {"season_enabled": True}},
                                          Path(tempfile.gettempdir()), days=2)
        self.assertIsNone(out["next_season"])


class ForecastRoute(Base):
    def test_schedule_summary(self):
        cfg = cfg_for(self.root, cameras=("day-cam", "night-cam"))
        cfg["cameras"][1]["daylight_window"] = {"enabled": True, "mode": "night"}
        cfg["events_video"] = {"tags": ["storm"]}
        with mock.patch.object(forecast, "get_forecast", return_value={"days": [], "warnings": []}):
            body = webapp.create_app(cfg, None).test_client().get("/api/forecast").get_json()
        self.assertEqual(body["schedule"], {"daily_build_at": "00:10", "cameras": 2,
                                            "night_cameras": 1, "event_clips": True})

    def test_a_failing_schedule_summary_costs_only_itself(self):
        with mock.patch.object(forecast, "get_forecast", return_value={"days": [], "warnings": []}), \
                mock.patch.object(webapp, "build_schedule_view", side_effect=RuntimeError("x")), \
                self.assertLogs("reolapse.web", "ERROR"):
            res = webapp.create_app(self.cfg, None).test_client().get("/api/forecast")
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.get_json()["schedule"])


if __name__ == "__main__":
    unittest.main()
