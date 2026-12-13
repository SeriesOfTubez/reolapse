"""Tests for RL-36: GET /api/builds `nights` (Home "Build nights") and the retry
flag on nightly retry lines. Stdlib unittest; no network, every encode is a mock.

    python -m unittest discover -s tests -v

The node side (row building, source checks) is webapp/static/js/tests/nights.test.js.
"""

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import build_timelapse as bt  # noqa: E402
import common  # noqa: E402
from webapp import app as webapp  # noqa: E402
from test_rl24_dashboard import cfg_for  # noqa: E402

# A real (tiny) JPEG: the build reads each frame's size from its header (RL-46).
JPEG = (Path(__file__).resolve().parent / "fixtures" / "frame_64x48.jpg").read_bytes()
FAILED = common.BUILD_REASONS["cameras_failed"]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        self.root.mkdir()
        self.cfg = cfg_for(self.root, cameras=("front", "back"))
        self.cfg["capture"]["timezone"] = "UTC"
        self.cfg["storage"]["build_history_days"] = 3650        # fixed dates below must stay readable
        self.client = webapp.create_app(self.cfg, None).test_client()

    def times(self, *rows):
        """rows: (date, run_at, seconds)."""
        (self.root / "build_times.jsonl").write_text("".join(
            json.dumps({"date": d, "run_at": r, "seconds": s}) + "\n" for d, r, s in rows))

    def history(self, *entries):
        """entries: (label, finished_at, ok, extra)."""
        lines = []
        for label, finished, ok, extra in entries:
            e = {"kind": "daily", "label": label, "cameras": ["front"], "ok": ok, "seconds": 5.0,
                 "finished_at": finished, "reason": "" if ok else FAILED}
            e.update(extra)
            lines.append(json.dumps(e))
        common.build_history_path(self.cfg).write_text("\n".join(lines) + "\n")

    def nights(self):
        res = self.client.get("/api/builds")
        self.assertEqual(res.status_code, 200)
        return res.get_json()["nights"]


class NightsEndpoint(Base):
    def test_merge_order_cap_and_neutral_status(self):
        # 9 nights with a duration; history only for the newest three (it starts with 0.7.0).
        days = [dt.date(2026, 12, 1) + dt.timedelta(days=i) for i in range(9)]
        self.times(*[(d.isoformat(), f"{(d + dt.timedelta(days=1)).isoformat()} 00:40:00", 600 + i)
                     for i, d in enumerate(days)])
        self.history(("2026-12-09", "2026-12-10 00:40:00", True, {}),
                     ("2026-12-08", "2026-12-09 00:40:00", False, {}),
                     ("2026-12-07", "2026-12-08 00:40:00", True, {}))
        got = self.nights()
        self.assertEqual(len(got), 7, "capped at seven")
        self.assertEqual([n["date"] for n in got], [d.isoformat() for d in reversed(days[2:])])
        by = {n["date"]: n for n in got}
        self.assertEqual((by["2026-12-09"]["ok"], by["2026-12-09"]["seconds"]), (True, 608.0))
        self.assertEqual((by["2026-12-08"]["ok"], by["2026-12-08"]["reason"]), (False, FAILED))
        self.assertIsNone(by["2026-12-03"]["ok"], "no history line -> unknown, not failed")
        self.assertEqual(by["2026-12-03"]["reason"], "")
        self.assertEqual(by["2026-12-03"]["seconds"], 602.0)

    def test_a_date_with_only_a_history_line_appears_with_null_seconds(self):
        self.times(("2026-12-01", "2026-12-02 00:40:00", 700))
        self.history(("2026-12-05", "2026-12-06 00:40:00", True, {}))
        got = self.nights()
        self.assertEqual([n["date"] for n in got], ["2026-12-05", "2026-12-01"])    # both sources reached
        self.assertEqual((got[0]["seconds"], got[0]["ok"]), (None, True))
        self.assertEqual((got[1]["seconds"], got[1]["ok"]), (700.0, None))

    def test_nothing_recorded_gives_an_empty_list(self):
        self.assertFalse((self.root / "build_times.jsonl").exists())                # precondition
        self.assertEqual(self.nights(), [])

    def test_the_nights_own_line_is_the_earliest_non_retry_daily_line_only(self):
        self.times(("2026-12-05", "2026-12-06 00:40:00", 900))
        self.history(
            ("2026-12-05", "2026-12-06 00:40:00", False, {}),                          # the night's own
            ("2026-12-05", "2026-12-08 09:00:00", True, {}),                           # a later hand rebuild
            ("2026-12-05", "2026-12-06 01:00:00", True, {"retry": True}),              # a retry line
            ("2026-12-05", "2026-12-06 00:30:00", True, {"kind": "event"}))            # not a daily build
        (night,) = self.nights()
        self.assertEqual((night["ok"], night["reason"]), (False, FAILED))

    def test_retries_attach_to_the_night_they_ran_in(self):
        self.times(("2026-12-05", "2026-12-06 00:40:00", 1800),     # build 00:10 -> 00:40
                   ("2026-12-06", "2026-12-07 00:40:00", 1800))
        self.history(
            ("2026-12-05", "2026-12-06 00:40:00", True, {}),
            ("2026-12-06", "2026-12-07 00:40:00", True, {}),
            ("2026-11-26", "2026-12-06 02:00:00", True, {"retry": True}),               # inside night 1's window
            ("2026-11-27", "2026-12-06 03:00:00", False, {"retry": True, "reason": common.BUILD_REASONS["retry_failed"]}),
            ("2026-11-27", "2026-12-06 03:05:00", True, {"retry": True}),               # second camera, same day
            ("2026-11-20", "2026-12-06 12:00:00", True, {"retry": True}),               # after run_at + 6 h: nobody's
            ("2026-11-21", "2026-12-06 00:20:00", True, {"retry": True}))               # during the build itself
        by = {n["date"]: n for n in self.nights()}
        self.assertEqual(by["2026-12-06"]["retries"], [], "night 2 ran no retries")
        self.assertEqual(by["2026-12-05"]["retries"], [
            {"label": "2026-11-21", "ok": True},
            {"label": "2026-11-26", "ok": True},
            {"label": "2026-11-27", "ok": False}])                                       # one entry per day; any failure wins

    def test_a_night_without_a_build_time_line_uses_the_calendar_day_after(self):
        self.history(
            ("2026-12-05", "2026-12-06 00:40:00", True, {}),
            ("2026-11-26", "2026-12-06 23:30:00", True, {"retry": True}),
            ("2026-11-27", "2026-12-07 00:10:00", True, {"retry": True}))              # next day: not this night's
        (night,) = self.nights()
        self.assertIsNone(night["seconds"])
        self.assertEqual(night["retries"], [{"label": "2026-11-26", "ok": True}])

    def test_reasons_are_fixed_phrases_whatever_the_file_holds(self):
        leak = "ffmpeg failed reading /srv/secret/path password=hunter2"
        self.times(("2026-12-05", "2026-12-06 00:40:00", 60))
        self.history(("2026-12-05", "2026-12-06 00:40:00", False, {"reason": leak}))
        (night,) = self.nights()
        self.assertEqual(night["reason"], common.BUILD_REASONS["failed"])
        body = json.dumps(self.nights())            # the nights list only; `builds` is the file as written
        for needle in ("hunter2", "/srv/secret", str(self.root)):
            self.assertNotIn(needle, body)

    def test_garbage_lines_and_non_finite_durations_are_skipped(self):
        (self.root / "build_times.jsonl").write_text(
            "not json\n[1]\n"
            + json.dumps({"date": "bad", "run_at": "x", "seconds": 5}) + "\n"
            + '{"date": "2026-12-02", "run_at": "2026-12-03 00:40:00", "seconds": NaN}\n'
            + json.dumps({"date": "2026-12-03", "run_at": "garbled", "seconds": 120}) + "\n")
        got = self.nights()                                                            # still 200, valid JSON
        self.assertEqual([(n["date"], n["seconds"]) for n in got], [("2026-12-03", 120.0)])


class RetryFlag(Base):
    def lines(self):
        return [json.loads(ln) for ln in common.build_history_path(self.cfg).read_text().splitlines()]

    def test_retry_is_stored_only_when_set(self):
        common.record_build_history(self.cfg, "daily", "2026-12-01", ["front"], True, 1)
        common.record_build_history(self.cfg, "daily", "2026-12-02", ["front"], True, 1, retry=True)
        plain, flagged = self.lines()
        self.assertNotIn("retry", plain)
        self.assertIs(flagged["retry"], True)

    def test_the_retry_pass_marks_its_lines_and_the_nightly_build_does_not(self):
        day = self.root / "snapshots" / "front" / "2026-12-01"
        day.mkdir(parents=True)
        for i in range(4):
            (day / f"{10 + i:02d}0000.jpg").write_bytes(JPEG)
        self.cfg["daily_video"] = {"retention_days": 0}
        built = []

        def fake(cfg, cam, date, season, progress=None):
            built.append(date)
            path = self.root / "videos" / cam["name"] / "daily" / f"{date.isoformat()}.mp4"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"mp4")

        with mock.patch.object(bt, "build_camera_day", fake), \
                mock.patch.object(bt, "build_timezone", return_value=None):
            bt.retry_unbuilt_days(self.cfg, today=dt.date(2026, 12, 10))
        self.assertEqual(len(built), 1, "the retry build was reached")                  # precondition
        (line,) = self.lines()
        self.assertEqual((line["label"], line["ok"], line["retry"]), ("2026-12-01", True, True))
        # record_history's default is a plain (nightly) line.
        bt.record_history(self.cfg, "daily", "2026-12-09", ["front"], True, 2)
        self.assertNotIn("retry", self.lines()[-1])
        bt.record_history(self.cfg, "daily", "2026-12-08", ["front"], False, 2, "retry_failed", retry=True)
        self.assertTrue(self.lines()[-1]["retry"])


if __name__ == "__main__":
    unittest.main()
