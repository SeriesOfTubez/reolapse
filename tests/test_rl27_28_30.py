"""Tests for RL-27 (storage.build_history_days), RL-28 (Home attention
thresholds) and RL-30 (retry camera-days that have frames but no daily video).
Stdlib unittest; no network, no real ffmpeg (every encode is a mock).

    python -m unittest discover -s tests -v

The node side of RL-28 is in webapp/static/js/tests/rl28.test.js.
"""

import datetime as dt
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import build_timelapse as bt  # noqa: E402
import capture  # noqa: E402
import common  # noqa: E402
import config_validation  # noqa: E402
from webapp import app as webapp  # noqa: E402
from test_rl24_dashboard import cfg_for  # noqa: E402
from test_webapp_fields import Env as WebEnv, base_config  # noqa: E402

# A real (tiny) JPEG: the build reads each frame's size from its header (RL-46).
JPEG = (Path(__file__).resolve().parent / "fixtures" / "frame_64x48.jpg").read_bytes()
APP_JS = (ROOT / "webapp" / "static" / "js" / "app.js").read_text(encoding="utf-8")
MODEL_JS = (ROOT / "webapp" / "static" / "js" / "model.js").read_text(encoding="utf-8")
EXAMPLE = (ROOT / "config.example.yaml").read_text(encoding="utf-8")


def valid_cfg(**sections):
    """A config validate_config accepts (precondition asserted where it matters)."""
    cfg = {"cameras": [{"name": "front", "host": "192.168.1.20", "channel": 0,
                        "username": "admin", "password": "${X}"}],
           "capture": {"interval_seconds": 60}, "storage": {"root": "/x"},
           "daily_video": {}, "yearly": {}}
    for name, values in sections.items():
        cfg.setdefault(name, {}).update(values)
    return cfg


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "data"
        self.root.mkdir()
        self.cfg = cfg_for(self.root, cameras=("front", "back"))
        self.cfg["capture"]["timezone"] = "UTC"
        self.cfg["yearly"] = {"archive_frames_per_day": 3}

    def history_lines(self):
        path = common.build_history_path(self.cfg)
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []

    def write_history(self, entries):
        path = common.build_history_path(self.cfg)
        path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")

    @staticmethod
    def entry(label, days_ago, ok=True, now=None, cameras=("front",)):
        finished = (now or dt.datetime.now()) - dt.timedelta(days=days_ago)
        return {"kind": "daily", "label": label, "cameras": list(cameras), "ok": ok, "seconds": 5.0,
                "finished_at": finished.strftime("%Y-%m-%d %H:%M:%S"),
                "reason": "" if ok else common.BUILD_REASONS["failed"]}


# ===================================================================== RL-27

class BuildHistoryDaysSetting(Base):
    def test_valid_values_bounds_and_types(self):
        v = common.build_history_days_valid
        self.assertEqual(common.BUILD_HISTORY_DAYS, (90, 7, 3650))
        for good in (7, 90, 3650):
            self.assertTrue(v(good), good)
        for bad in (6, 3651, 0, -1, 30.0, "30", True, False, None):
            self.assertFalse(v(bad), bad)

    def test_getter_default_value_and_warning_for_a_bad_one(self):
        warnings = []
        self.assertEqual(common.build_history_days({"storage": {}}, warn=warnings.append), 90)
        self.assertEqual(common.build_history_days({}, warn=warnings.append), 90)
        self.assertEqual(common.build_history_days({"storage": "oops"}, warn=warnings.append), 90)
        self.assertEqual(warnings, [], "absent is not a warning")
        self.assertEqual(common.build_history_days({"storage": {"build_history_days": 45}}), 45)
        for bad in (6, 3651, True, "30", 12.5):
            warnings.clear()
            got = common.build_history_days({"storage": {"build_history_days": bad}}, warn=warnings.append)
            self.assertEqual(got, 90, bad)
            self.assertEqual(len(warnings), 1, (bad, warnings))     # the warning fired, once
            self.assertIn("storage.build_history_days", warnings[0])
        # No warn callback: still a quiet fallback, never an exception.
        self.assertEqual(common.build_history_days({"storage": {"build_history_days": 2}}), 90)

    def test_validate_config_bounds_including_bool(self):
        self.assertEqual(config_validation.validate_config(valid_cfg()), [])      # precondition
        for good in (7, 3650):
            self.assertEqual(config_validation.validate_config(
                valid_cfg(storage={"build_history_days": good})), [], good)
        for bad in (6, 3651, True, 30.5, "90", 0):
            problems = config_validation.validate_config(valid_cfg(storage={"build_history_days": bad}))
            self.assertEqual(
                [p for p in problems if "storage.build_history_days" in p],
                ["storage.build_history_days must be a whole number of days between 7 and 3650"], bad)

    def test_the_write_prunes_to_the_setting_not_the_constant(self):
        now = dt.datetime(2026, 12, 7, 12, 0, 0)
        self.write_history([self.entry("old100", 100, now=now), self.entry("mid40", 40, now=now),
                            self.entry("new10", 10, now=now)])
        self.assertEqual(len(self.history_lines()), 3)                            # precondition: all on disk
        self.cfg["storage"]["build_history_days"] = 30
        common.record_build_history(self.cfg, "daily", "now", ["front"], True, 1, now=now)
        self.assertEqual(sorted(e["label"] for e in self.history_lines()), ["new10", "now"])
        # And the other direction: a larger setting keeps the 100-day line.
        self.write_history([self.entry("old100", 100, now=now), self.entry("new10", 10, now=now)])
        self.cfg["storage"]["build_history_days"] = 3650
        common.record_build_history(self.cfg, "daily", "now", ["front"], True, 1, now=now)
        self.assertEqual(sorted(e["label"] for e in self.history_lines()), ["new10", "now", "old100"])

    def test_a_bad_setting_on_write_falls_back_to_90_and_warns_in_the_log(self):
        now = dt.datetime(2026, 12, 7, 12, 0, 0)
        self.write_history([self.entry("mid40", 40, now=now), self.entry("old100", 100, now=now)])
        self.cfg["storage"]["build_history_days"] = 2          # hand-edited, below the minimum
        with self.assertLogs("timelapse", "WARNING") as logs:
            common.record_build_history(self.cfg, "daily", "now", ["front"], True, 1, now=now)
        self.assertTrue(any("build_history_days" in m for m in logs.output))
        self.assertEqual(sorted(e["label"] for e in self.history_lines()), ["mid40", "now"])

    def test_the_failed_retry_reason_is_a_fixed_phrase(self):
        entry = common.record_build_history(self.cfg, "daily", "2026-12-01", ["front"], False, 3,
                                            reason_key="retry_failed")
        self.assertEqual(entry["reason"], "A retry of a missed daily build failed")
        self.assertEqual(entry["reason"], common.BUILD_REASONS["retry_failed"])


class BuildHistoryReads(Base):
    """Reads honour the setting before any write trims the file."""

    def setUp(self):
        super().setUp()
        self.now = dt.datetime.now().replace(microsecond=0)
        self.write_history([self.entry("2026-12-01", 10, ok=False, now=self.now),
                            self.entry("2026-10-20", 40, ok=False, now=self.now),
                            self.entry("2026-09-01", 100, ok=True, now=self.now)])
        self.on_disk = common.build_history_path(self.cfg).read_text()
        self.assertEqual(len(self.on_disk.splitlines()), 3)                       # precondition

    def cards(self):
        return sorted(c["label"] for c in webapp.failed_build_cards(self.cfg, [], None, None, None, "newest"))

    def test_failed_cards_hide_lines_older_than_the_setting_at_once(self):
        self.cfg["storage"]["build_history_days"] = 3650
        self.assertEqual(self.cards(), ["2026-10-20", "2026-12-01"])              # both visible first
        self.cfg["storage"]["build_history_days"] = 30
        self.assertEqual(self.cards(), ["2026-12-01"])
        self.assertEqual(common.build_history_path(self.cfg).read_text(), self.on_disk, "reads never write")

    def test_api_builds_cap_and_read_follow_the_setting(self):
        c = webapp.create_app(self.cfg, None).test_client()
        self.assertEqual(c.get("/api/builds?days=9999").get_json()["days"], 90)    # default cap
        self.cfg["storage"]["build_history_days"] = 30
        body = c.get("/api/builds?days=9999").get_json()
        self.assertEqual(body["days"], 30)
        self.assertEqual([b["label"] for b in body["builds"]], ["2026-12-01"])    # the 40-day line is hidden
        self.assertEqual(c.get("/api/builds?days=7").get_json()["days"], 7)
        self.cfg["storage"]["build_history_days"] = 3650
        wide = c.get("/api/builds?days=9999").get_json()
        self.assertEqual(wide["days"], 3650)
        self.assertEqual(len(wide["builds"]), 3)
        self.assertEqual(common.build_history_path(self.cfg).read_text(), self.on_disk)


# ===================================================================== RL-28

ATTENTION_KEYS = ("attention_offline_intervals", "attention_gap_minutes",
                  "attention_disk_pct", "attention_disk_warn_pct")


class AttentionValidation(Base):
    def problems(self, **web):
        return config_validation.validate_config(valid_cfg(webapp=web))

    def test_table_has_the_four_keys_with_the_approved_limits(self):
        self.assertEqual(common.WEBAPP_SETTINGS["attention_offline_intervals"], (3, 1, 100))
        self.assertEqual(common.WEBAPP_SETTINGS["attention_gap_minutes"], (30, 5, 1440))
        self.assertEqual(common.WEBAPP_SETTINGS["attention_disk_pct"], (90, 51, 99))
        self.assertEqual(common.WEBAPP_SETTINGS["attention_disk_warn_pct"], (80, 50, 98))

    def test_bounds_and_types_are_enforced_per_key(self):
        self.assertEqual(self.problems(), [])                                       # precondition
        for key in ATTENTION_KEYS:
            _d, lo, hi = common.WEBAPP_SETTINGS[key]
            # The disk pair is cross-checked against the other's effective value,
            # so each end of one range is tried with the most permissive partner.
            partner = {"attention_disk_pct": {"attention_disk_warn_pct": 50},
                       "attention_disk_warn_pct": {"attention_disk_pct": 99}}.get(key, {})
            for good in (lo, hi):
                self.assertEqual(self.problems(**{key: good}, **partner), [], (key, good))
            for bad in (lo - 1, hi + 1, True, 3.5, "5"):
                got = self.problems(**{key: bad})
                self.assertEqual(
                    got, [f"webapp.{key} must be a whole number between {lo} and {hi}"], (key, bad))

    def test_warn_must_be_below_the_banner_level_when_both_are_set(self):
        for warn, full, ok in ((89, 90, True), (90, 90, False), (95, 90, False), (50, 51, True)):
            got = self.problems(attention_disk_warn_pct=warn, attention_disk_pct=full)
            if ok:
                self.assertEqual(got, [], (warn, full))
            else:
                self.assertEqual(len(got), 1, (warn, full, got))
                self.assertIn("webapp.attention_disk_warn_pct", got[0])             # names both keys
                self.assertIn("webapp.attention_disk_pct", got[0])
        # One alone is checked against the other's DEFAULT (warn 80, disk 90).
        for alone, ok in (({"attention_disk_warn_pct": 95}, False), ({"attention_disk_pct": 70}, False),
                          ({"attention_disk_pct": 80}, False), ({"attention_disk_pct": 81}, True),
                          ({"attention_disk_warn_pct": 89}, True)):
            got = self.problems(**alone)
            self.assertEqual(got == [], ok, (alone, got))
            if not ok:
                self.assertIn("counts as its default", got[0])
        # An out-of-range value reports its own range problem only, not a cross-check on top.
        self.assertEqual(len(self.problems(attention_disk_warn_pct=100, attention_disk_pct=60)), 1)


class AttentionPayload(WebEnv):
    """/api/availability carries the thresholds; a Config save reaches an open Home
    without a restart (same app instance, same client)."""

    def availability(self, client):
        res = client.get("/api/availability?days=1")
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        body = res.get_json()
        self.assertIn("days", body)                       # the real report, not an error body
        return body

    def test_defaults_when_unset_and_values_after_a_save_without_restart(self):
        c = self.authed_client()
        before = self.availability(c)["attention"]
        self.assertEqual(before, {"offline_intervals": 3, "gap_minutes": 30,
                                  "disk_pct": 90, "disk_warn_pct": 80,
                                  "disk_full_mb": 500, "heavy_day_pct": 100})
        cfg = base_config(self.data)
        del cfg["webapp"]["config_passcode_hash"]
        cfg["webapp"].update(attention_offline_intervals=6, attention_gap_minutes=45,
                             attention_disk_pct=95, attention_disk_warn_pct=70)
        res = c.post("/api/config", json=cfg)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertEqual(self.disk()["webapp"]["attention_gap_minutes"], 45)         # really saved
        self.assertEqual(self.availability(c)["attention"], {
            "offline_intervals": 6, "gap_minutes": 45, "disk_pct": 95, "disk_warn_pct": 70,
            "disk_full_mb": 500, "heavy_day_pct": 100})

    def test_a_hand_edited_bad_value_serves_that_keys_default(self):
        cfg = base_config(self.data, attention_gap_minutes=2, attention_disk_pct=95)
        del cfg["webapp"]["config_passcode_hash"]
        self.write_config(cfg)
        body = self.availability(self.client())
        self.assertEqual(self.disk()["webapp"]["attention_gap_minutes"], 2)           # really on disk
        self.assertEqual(body["attention"]["gap_minutes"], 30)
        self.assertEqual(body["attention"]["disk_pct"], 95)

    def test_a_save_with_an_inverted_pair_is_rejected_and_writes_nothing(self):
        c = self.authed_client()
        before = self.config_path.read_bytes()
        cfg = base_config(self.data)
        del cfg["webapp"]["config_passcode_hash"]
        cfg["webapp"].update(attention_disk_pct=60, attention_disk_warn_pct=70)
        res = c.post("/api/config", json=cfg)
        self.assertEqual(res.status_code, 400)
        self.assertTrue(any("attention_disk_warn_pct" in p and "attention_disk_pct" in p
                            for p in res.get_json()["problems"]))
        self.assertEqual(self.config_path.read_bytes(), before)


class AttentionSources(unittest.TestCase):
    """Drift guards between the Python table and the page (weak by nature; the
    behaviour is in rl28.test.js)."""

    def test_model_defaults_and_limits_match_the_server_table(self):
        defaults = re.search(r"const ATTENTION = \{([^}]*)\}", MODEL_JS).group(1)
        limits = re.search(r"const ATTENTION_LIMITS = \{([^}]*)\}", MODEL_JS).group(1)
        names = {"offlineIntervals": "attention_offline_intervals", "gapMinutes": "attention_gap_minutes",
                 "diskPct": "attention_disk_pct", "diskWarnPct": "attention_disk_warn_pct",
                 "diskFullMb": "attention_disk_full_mb", "heavyDayPct": "attention_heavy_day_pct"}
        for js, key in names.items():
            d, lo, hi = common.WEBAPP_SETTINGS[key]
            self.assertRegex(defaults, rf"\b{js}: {d}\b")
            self.assertRegex(limits, rf"\b{js}: \[{lo}, {hi}\]")

    def test_config_page_has_the_four_fields_in_the_web_section_and_home_passes_them_on(self):
        start = APP_JS.index("function buildWebSection()")
        end = APP_JS.index("function buildHomeAssistantSection()")
        section = APP_JS[start:end]
        for key in ATTENTION_KEYS:
            self.assertIn(f'intField("webapp.{key}", lim("{key}"))', section)
        # Home hands the served thresholds to every place that judges a camera or the disk.
        self.assertIn("attention: homeAttention()", APP_JS)
        self.assertGreaterEqual(APP_JS.count("homeAttention()"), 4)
        self.assertIn("M.cameraState(c.latest, c.today, homeAttention(),", APP_JS)

    def test_storage_fields_use_the_tuple_limits(self):
        for key, spec in (("storage.build_history_days", common.BUILD_HISTORY_DAYS),
                          ("daily_video.retry_attempts", common.DAILY_RETRY_ATTEMPTS),
                          ("daily_video.retry_per_night", common.DAILY_RETRY_PER_NIGHT)):
            m = re.search(rf'numberField\("{re.escape(key)}", \{{default: (\d+), min: (\d+), max: (\d+)\}}\)', APP_JS)
            self.assertIsNotNone(m, key)
            self.assertEqual(tuple(int(g) for g in m.groups()), spec, key)

    def test_the_example_config_documents_every_new_key(self):
        for key in ATTENTION_KEYS + ("build_history_days", "retry_attempts", "retry_per_night"):
            self.assertRegex(EXAMPLE, rf"(?m)^\s*#?\s*{key}:", key)


# ===================================================================== RL-30

class RetrySettings(Base):
    def test_getters_defaults_bounds_and_warning(self):
        self.assertEqual((common.DAILY_RETRY_ATTEMPTS, common.DAILY_RETRY_PER_NIGHT),
                         ((3, 1, 10), (1, 1, 10)))
        self.assertEqual(common.daily_retry_attempts({"daily_video": {}}), 3)
        self.assertEqual(common.daily_retry_per_night({}), 1)
        self.assertEqual(common.daily_retry_attempts({"daily_video": {"retry_attempts": 7}}), 7)
        self.assertEqual(common.daily_retry_per_night({"daily_video": {"retry_per_night": 10}}), 10)
        for fn, key in ((common.daily_retry_attempts, "retry_attempts"),
                        (common.daily_retry_per_night, "retry_per_night")):
            for bad in (0, 11, True, 2.5, "3"):
                warnings = []
                got = fn({"daily_video": {key: bad}}, warn=warnings.append)
                self.assertEqual(got, 3 if key == "retry_attempts" else 1, (key, bad))
                self.assertEqual(len(warnings), 1, (key, bad))
                self.assertIn(f"daily_video.{key}", warnings[0])

    def test_validate_config_bounds_including_bool(self):
        self.assertEqual(config_validation.validate_config(valid_cfg()), [])
        for key in ("retry_attempts", "retry_per_night"):
            for good in (1, 10):
                self.assertEqual(config_validation.validate_config(
                    valid_cfg(daily_video={key: good})), [], (key, good))
            for bad in (0, 11, True, 1.5, "2"):
                got = config_validation.validate_config(valid_cfg(daily_video={key: bad}))
                self.assertEqual(got, [f"daily_video.{key} must be a whole number between 1 and 10"], (key, bad))

    def test_attempts_file_round_trip_and_garbage_reads_as_empty(self):
        self.assertEqual(common.read_daily_retries(self.cfg), {})
        common.write_daily_retries(self.cfg, {"front/2026-11-26": 2})
        self.assertEqual(common.read_daily_retries(self.cfg), {"front/2026-11-26": 2})
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".")], [],
                         "the temp file is gone after the rename")
        path = common.daily_retries_path(self.cfg)
        for text in ("{not json", "[1, 2]", json.dumps({"a/b": "x", "c/d": True, "e/f": -1, "g/h": 4})):
            path.write_text(text)
            self.assertEqual(common.read_daily_retries(self.cfg),
                             {"g/h": 4} if text.startswith("{\"") else {}, text)


class RetryUnbuiltDays(Base):
    TODAY = dt.date(2026, 12, 10)       # yesterday = 12-09: the first day the retry may touch is 12-08

    def setUp(self):
        super().setUp()
        self.cfg["daily_video"] = {"retention_days": 0}

    def day(self, camera, date, frames=4, marker=False, video=False, good=True):
        d = self.root / "snapshots" / camera / date
        d.mkdir(parents=True, exist_ok=True)
        for i in range(frames):
            (d / f"{10 + i:02d}0000.jpg").write_bytes(JPEG if good else b"")
        if marker:
            (d / common.YEARLY_ARCHIVED_MARKER).write_text("")
        if video:
            p = self.root / "videos" / camera / "daily" / f"{date}.mp4"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")
        return d

    def video_path(self, camera, date):
        return self.root / "videos" / camera / "daily" / f"{date}.mp4"

    def run_retry(self, build=None, today=None):
        """Run the retry with the encode mocked. Returns (calls, result); each call is
        (camera, date, attempt-file contents seen INSIDE the call)."""
        calls = []

        def default_build(cfg, cam, date, season, progress=None):
            self.video_path(cam["name"], date.isoformat()).parent.mkdir(parents=True, exist_ok=True)
            self.video_path(cam["name"], date.isoformat()).write_bytes(b"mp4")

        def fake(cfg, cam, date, season, progress=None):
            calls.append((cam["name"], date.isoformat(), common.read_daily_retries(cfg)))
            return (build or default_build)(cfg, cam, date, season, progress)

        with mock.patch.object(bt, "build_camera_day", fake), \
                mock.patch.object(bt, "build_timezone", return_value=None):
            result = bt.retry_unbuilt_days(self.cfg, today=today or self.TODAY)
        return calls, result

    # -- in retention ----------------------------------------------------

    def test_an_unbuilt_day_is_built_with_the_attempt_written_down_before_the_call(self):
        self.day("front", "2026-12-01")
        calls, result = self.run_retry()
        self.assertEqual(len(calls), 1, "the build was reached")                      # precondition
        camera, date, seen = calls[0]
        self.assertEqual((camera, date), ("front", "2026-12-01"))
        self.assertEqual(seen, {"front/2026-12-01": 1}, "attempt is on disk inside the call")
        self.assertEqual(result, (1, 0))
        self.assertEqual(common.read_daily_retries(self.cfg), {}, "success drops the entry")
        self.assertTrue(self.video_path("front", "2026-12-01").exists())
        line = self.history_lines()[-1]
        self.assertEqual((line["kind"], line["label"], line["cameras"], line["ok"], line["reason"]),
                         ("daily", "2026-12-01", ["front"], True, ""))

    def test_a_raising_build_keeps_the_count_and_records_a_retry_failed_line_without_the_cause(self):
        self.day("front", "2026-12-01")

        def boom(*a, **k):
            raise RuntimeError("ffmpeg died at /secret/path password=hunter2")
        with self.assertLogs("timelapse", "ERROR"):
            calls, result = self.run_retry(build=boom)
        self.assertEqual(len(calls), 1, "the build was reached")
        self.assertEqual(result, (0, 0))
        self.assertEqual(common.read_daily_retries(self.cfg), {"front/2026-12-01": 1})
        lines = self.history_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["ok"], lines[0]["reason"], lines[0]["label"], lines[0]["cameras"]),
                         (False, common.BUILD_REASONS["retry_failed"], "2026-12-01", ["front"]))
        raw = common.build_history_path(self.cfg).read_text()
        for leaked in ("secret", "hunter2", "ffmpeg died"):
            self.assertNotIn(leaked, raw)

    def test_a_failed_retry_shows_as_a_gallery_card_and_a_success_does_not(self):
        self.day("front", "2026-12-01")
        with self.assertLogs("timelapse", "ERROR"):
            self.run_retry(build=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        cards = webapp.failed_build_cards(self.cfg, [], None, None, None, "newest")
        self.assertEqual([(c["camera"], c["label"], c["reason"]) for c in cards],
                         [("front", "2026-12-01", common.BUILD_REASONS["retry_failed"])])

    def test_a_build_that_returns_without_a_video_counts_as_a_failure(self):
        self.day("front", "2026-12-01")
        calls, result = self.run_retry(build=lambda *a, **k: None)     # e.g. every frame unusable
        self.assertEqual(len(calls), 1)
        self.assertEqual(result, (0, 0))
        self.assertEqual(common.read_daily_retries(self.cfg), {"front/2026-12-01": 1})
        self.assertFalse(self.history_lines()[0]["ok"])

    def test_the_limit_stops_attempts(self):
        self.day("front", "2026-12-01")
        common.write_daily_retries(self.cfg, {"front/2026-12-01": 3})
        calls, _ = self.run_retry()
        self.assertEqual(calls, [], "at the default limit of 3 it is no longer tried")
        self.cfg["daily_video"]["retry_attempts"] = 4                      # same day, one more allowed
        calls, _ = self.run_retry()
        self.assertEqual(len(calls), 1, "the day was a real candidate, only the limit stopped it")
        self.assertEqual(calls[0][2], {"front/2026-12-01": 4})

    def test_per_night_cap_is_honoured_oldest_first(self):
        for d in ("2026-11-03", "2026-11-01", "2026-11-02"):
            self.day("front", d)

        def fail(*a, **k):
            raise RuntimeError("x")
        with self.assertLogs("timelapse", "ERROR"):
            calls, _ = self.run_retry(build=fail)
        self.assertEqual([c[1] for c in calls], ["2026-11-01"])           # cap 1 (default), oldest
        self.cfg["daily_video"]["retry_per_night"] = 2
        with self.assertLogs("timelapse", "ERROR"):
            calls, _ = self.run_retry(build=fail)
        self.assertEqual([c[1] for c in calls], ["2026-11-01", "2026-11-02"])
        self.assertEqual(common.read_daily_retries(self.cfg),
                         {"front/2026-11-01": 2, "front/2026-11-02": 1})

    def test_days_that_are_not_candidates_are_skipped(self):
        """Each variant differs from a day that IS built in exactly one way, and the
        undo step proves it: reverse that one thing and the same day is built."""
        later = lambda days: {"today": self.TODAY + dt.timedelta(days=days)}      # noqa: E731

        def ghost_in_config():
            self.cfg["cameras"].append({"name": "ghost", "host": "h", "channel": 0,
                                        "username": "u", "password": "p"})
            return {}

        def add_frame():
            (self.root / "snapshots" / "front" / "2026-12-01" / "230000.jpg").write_bytes(JPEG)
            return {}

        def drop_video():
            self.video_path("front", "2026-12-01").unlink()
            return {}

        def drop_marker():
            (self.root / "snapshots" / "front" / "2026-12-01" / common.YEARLY_ARCHIVED_MARKER).unlink()
            return {}

        variants = {
            "yesterday": (lambda: self.day("front", "2026-12-09"), lambda: later(2), "2026-12-09"),
            "today": (lambda: self.day("front", "2026-12-10"), lambda: later(2), "2026-12-10"),
            "future": (lambda: self.day("front", "2026-12-20"), lambda: later(15), "2026-12-20"),
            "camera not in the config": (lambda: self.day("ghost", "2026-12-01"), ghost_in_config, "2026-12-01"),
            "one frame (below MIN_FRAMES)": (lambda: self.day("front", "2026-12-01", frames=1), add_frame,
                                             "2026-12-01"),
            "has a video": (lambda: self.day("front", "2026-12-01", video=True), drop_video, "2026-12-01"),
            "has the done-marker": (lambda: self.day("front", "2026-12-01", marker=True), drop_marker,
                                    "2026-12-01"),
        }
        self.assertEqual(bt.MIN_FRAMES, 2)
        for name, (make, undo, date) in variants.items():
            with self.subTest(name):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                self.root = Path(tmp.name)
                self.cfg["storage"]["root"] = self.root
                self.cfg["cameras"] = [c for c in self.cfg["cameras"] if c["name"] != "ghost"]
                make()
                (self.root / "snapshots" / "front" / "not-a-date").mkdir(parents=True, exist_ok=True)
                calls, result = self.run_retry()
                self.assertEqual(calls, [], name)
                self.assertEqual(result, (0, 0))
                self.assertFalse(common.daily_retries_path(self.cfg).exists())
                kwargs = undo()                                             # the one difference, reversed
                calls, _ = self.run_retry(**kwargs)
                self.assertEqual([(c[1]) for c in calls], [date], f"{name}: reversed, it is built")

    def test_a_day_boundary_one_before_yesterday_is_the_first_candidate(self):
        self.day("front", "2026-12-08")
        calls, _ = self.run_retry()
        self.assertEqual([c[1] for c in calls], ["2026-12-08"])

    def test_entries_for_gone_folders_or_existing_videos_are_dropped(self):
        self.day("front", "2026-12-01", video=True)          # has a video now
        common.write_daily_retries(self.cfg, {"front/2026-12-01": 2, "front/2026-11-01": 1,
                                              "front/2026-11-02": 1})
        self.day("front", "2026-11-02", frames=0)             # folder exists, no frames: still pending
        calls, _ = self.run_retry()
        self.assertEqual(calls, [])
        self.assertEqual(common.read_daily_retries(self.cfg), {"front/2026-11-02": 1})

    def test_the_two_cameras_are_independent(self):
        self.day("front", "2026-12-01")
        self.day("back", "2026-12-02")
        self.cfg["daily_video"]["retry_per_night"] = 5
        calls, result = self.run_retry()
        self.assertEqual([(c[0], c[1]) for c in calls], [("front", "2026-12-01"), ("back", "2026-12-02")])
        self.assertEqual(result, (2, 0))

    # -- past retention ----------------------------------------------------

    def test_past_retention_days_archive_the_yearly_frames_write_the_marker_and_never_build(self):
        self.cfg["daily_video"]["retention_days"] = 30            # cutoff: before 2026-11-10
        old = self.day("front", "2026-10-01")
        self.day("front", "2026-10-02")
        inside = self.day("front", "2026-12-05")
        calls, result = self.run_retry()
        self.assertEqual([c[1] for c in calls], ["2026-12-05"], "only the in-retention day is built")
        self.assertEqual(result, (1, 2))
        for date in ("10-01", "10-02"):
            archived = sorted((self.root / "yearly_frames" / "front" / "2026").glob(f"{date}_*.jpg"))
            self.assertEqual(len(archived), 3, date)                  # archive_frames_per_day = 3
        self.assertTrue((old / common.YEARLY_ARCHIVED_MARKER).is_file())
        self.assertFalse((inside / common.YEARLY_ARCHIVED_MARKER).exists())
        self.assertEqual(common.read_daily_retries(self.cfg), {}, "no attempts for archive-only days")
        self.assertEqual([(e["label"]) for e in self.history_lines()], ["2026-12-05"],
                         "archive-only days append no history line")

    def test_past_retention_is_not_counted_against_the_per_night_cap_and_runs_once(self):
        self.cfg["daily_video"]["retention_days"] = 30
        for d in ("2026-09-01", "2026-09-02", "2026-09-03"):
            self.day("front", d)
        self.day("front", "2026-12-01")
        calls, result = self.run_retry()                       # cap 1
        self.assertEqual((len(calls), result), (1, (1, 3)))
        with mock.patch.object(bt, "archive_yearly_frames") as archive:
            calls, result = self.run_retry()                   # markers stop a second archive
        self.assertEqual((archive.call_count, result[1]), (0, 0))

    def test_retention_zero_means_everything_is_in_retention(self):
        self.cfg["daily_video"]["retention_days"] = 0
        self.day("front", "2020-01-01")
        calls, result = self.run_retry()
        self.assertEqual([c[1] for c in calls], ["2020-01-01"])
        self.assertEqual(result, (1, 0))

    def test_a_failed_archive_leaves_no_marker_and_does_not_stop_other_days(self):
        self.cfg["daily_video"]["retention_days"] = 30
        first = self.day("front", "2026-09-01")
        second = self.day("front", "2026-09-02")
        real = bt.archive_yearly_frames

        def flaky(cfg, name, date, frames):
            if date.isoformat() == "2026-09-01":
                raise OSError("disk full /secret")
            return real(cfg, name, date, frames)
        with mock.patch.object(bt, "archive_yearly_frames", flaky), self.assertLogs("timelapse", "ERROR"):
            _calls, result = self.run_retry()
        self.assertEqual(result, (0, 1))
        self.assertFalse((first / common.YEARLY_ARCHIVED_MARKER).exists())
        self.assertTrue((second / common.YEARLY_ARCHIVED_MARKER).exists())


class CapturePruneGuard(Base):
    """capture.prune_old_snapshots: the marker lets a video-less day go; without it the guard holds."""

    def setUp(self):
        super().setUp()
        self.cfg["storage"]["keep_snapshots_days"] = 1

    def day(self, date, marker=False, camera="front"):
        d = self.root / "snapshots" / camera / date
        d.mkdir(parents=True, exist_ok=True)
        (d / "100000.jpg").write_bytes(JPEG)
        if marker:
            (d / common.YEARLY_ARCHIVED_MARKER).write_text("")
        return d

    def test_a_markered_day_is_pruned_and_an_unmarkered_one_is_kept_both_with_no_video(self):
        marked, plain = self.day("2026-01-01", marker=True), self.day("2026-01-02")
        self.assertFalse((self.root / "videos").exists(), "precondition: no video anywhere")
        with self.assertLogs("capture", "INFO") as logs:
            capture.prune_old_snapshots(self.cfg)
        self.assertFalse(marked.exists(), "marker present: pruned")
        self.assertTrue(plain.exists(), "marker absent: the guard is unchanged")
        text = "\n".join(logs.output)
        self.assertIn("pruning front/2026-01-01: past video retention, yearly frames archived", text)
        self.assertIn("not pruning front/2026-01-02: daily video was never built", text)
        self.assertNotIn("gave up", text)

    def test_the_gave_up_warning_appears_only_at_the_limit_and_names_the_retries(self):
        plain = self.day("2026-01-02")
        common.write_daily_retries(self.cfg, {"front/2026-01-02": 2})
        with self.assertLogs("capture", "WARNING") as logs:
            capture.prune_old_snapshots(self.cfg)
        self.assertNotIn("gave up", "\n".join(logs.output))                  # 2 of 3: not yet
        common.write_daily_retries(self.cfg, {"front/2026-01-02": 3})
        with self.assertLogs("capture", "WARNING") as logs:
            capture.prune_old_snapshots(self.cfg)
        self.assertIn("not pruning front/2026-01-02: daily video was never built "
                      "(gave up after 3 retries; rebuild it from the Capture health tab)", "\n".join(logs.output))
        self.assertTrue(plain.exists(), "giving up never deletes frames")
        # An unreadable attempts file falls back to the plain warning (best-effort read).
        common.daily_retries_path(self.cfg).write_text("{garbage")
        with self.assertLogs("capture", "WARNING") as logs:
            capture.prune_old_snapshots(self.cfg)
        self.assertNotIn("gave up", "\n".join(logs.output))

    def test_a_marker_never_beats_an_existing_video_check_for_a_young_day(self):
        young = self.day((dt.date.today()).isoformat(), marker=True)
        capture.prune_old_snapshots(self.cfg)
        self.assertTrue(young.exists(), "retention (keep_snapshots_days) still decides first")


class DeletedVideoMarker(WebEnv):
    """Deleting a daily video from the Videos page while its frames are still on
    disk marks the day: the nightly retry must not rebuild it, and capture prunes
    the frames on schedule instead of keeping them for a video that never comes."""

    DATE = "2026-12-01"

    def setUp(self):
        super().setUp()
        self.client = self.authed_client()
        self.snap = self.data / "snapshots" / "front" / self.DATE
        self.snap.mkdir(parents=True)
        for i in range(4):
            (self.snap / f"{10 + i:02d}0000.jpg").write_bytes(JPEG)
        self.mp4 = self.data / "videos" / "front" / "daily" / f"{self.DATE}.mp4"
        self.mp4.parent.mkdir(parents=True)
        self.mp4.write_bytes(b"mp4")

    def cfg(self):
        return common.load_config(str(self.config_path))

    def delete(self, vtype="daily", name=None):
        return self.client.delete(f"/api/videos/front/{vtype}/{name or self.DATE + '.mp4'}")

    def test_the_delete_marks_the_day_and_the_retry_then_skips_it(self):
        today = dt.date(2026, 12, 10)
        # Precondition: before the delete the day is no candidate (it has a video);
        # with the video gone and no marker it WOULD be one.
        self.assertEqual(bt._unbuilt_day_candidates(self.cfg(), today), [])
        res = self.delete()
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertNotIn("warning", res.get_json())
        self.assertFalse(self.mp4.exists(), "the video was deleted")
        self.assertTrue((self.snap / common.VIDEO_DELETED_MARKER).is_file())
        self.assertEqual(bt._unbuilt_day_candidates(self.cfg(), today), [])
        (self.snap / common.VIDEO_DELETED_MARKER).unlink()       # undo: now it is a candidate
        self.assertEqual([(d.isoformat(), c) for d, c, _ in bt._unbuilt_day_candidates(self.cfg(), today)],
                         [(self.DATE, "front")])

    def test_capture_prunes_a_deleted_videos_frames_on_schedule(self):
        self.assertEqual(self.delete().status_code, 200)
        cfg = self.cfg()
        cfg["storage"]["keep_snapshots_days"] = 1
        with self.assertLogs("capture", "INFO") as logs:
            capture.prune_old_snapshots(cfg)
        self.assertFalse(self.snap.exists())
        self.assertIn(f"pruning front/{self.DATE}: its daily video was deleted from the Videos page",
                      "\n".join(logs.output))

    def test_no_frames_folder_means_no_marker_and_no_folder_made(self):
        shutil.rmtree(self.snap)
        self.assertEqual(self.delete().status_code, 200)
        self.assertFalse(self.snap.exists())

    def test_other_video_types_write_no_marker(self):
        # Named with the bare date so its stem DOES match the frames folder: only
        # the type check keeps the marker out.
        ev = self.data / "videos" / "front" / "events" / f"{self.DATE}.mp4"
        ev.parent.mkdir(parents=True)
        ev.write_bytes(b"mp4")
        with mock.patch.object(bt, "sync_events_index", return_value=0):
            res = self.delete("events", ev.name)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertFalse(ev.exists(), "the clip was deleted")
        self.assertFalse((self.snap / common.VIDEO_DELETED_MARKER).exists())

    def test_a_failed_marker_write_still_deletes_and_warns_without_the_cause(self):
        real = Path.write_text

        def refuse(path, *a, **k):
            if path.name == common.VIDEO_DELETED_MARKER:
                raise OSError(f"SENTINEL-EXC {path}")
            return real(path, *a, **k)

        with mock.patch.object(Path, "write_text", refuse), \
                self.assertLogs("reolapse.web", "ERROR") as logs:
            res = self.delete()
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertFalse(self.mp4.exists())
        body = res.get_data(as_text=True)
        self.assertIn("could not be marked", res.get_json()["warning"])
        self.assertNotIn("SENTINEL", body)
        self.assertNotIn(str(self.data), body)
        self.assertIn("SENTINEL", "\n".join(logs.output), "the cause is logged")


class MaintenanceOrder(Base):
    def test_the_retry_runs_first_and_a_failing_retry_does_not_stop_the_other_steps(self):
        order = []
        with mock.patch.object(bt, "retry_unbuilt_days", side_effect=lambda cfg: order.append("retry") or (0, 0)), \
                mock.patch.object(bt, "backfill_sidecars", side_effect=lambda cfg: order.append("backfill") or (0, 0)), \
                mock.patch.object(bt, "run_requested_sprite_redo", side_effect=lambda cfg: order.append("redo")), \
                mock.patch.object(bt, "sweep_orphan_sidecars", side_effect=lambda cfg: order.append("sweep") or 0):
            bt.nightly_maintenance(self.cfg)
        self.assertEqual(order, ["retry", "backfill", "redo", "sweep"])

        order.clear()

        def boom(cfg):
            order.append("retry")
            raise RuntimeError("OOM /secret")
        with mock.patch.object(bt, "retry_unbuilt_days", side_effect=boom), \
                mock.patch.object(bt, "backfill_sidecars", side_effect=lambda cfg: order.append("backfill") or (0, 0)), \
                mock.patch.object(bt, "run_requested_sprite_redo", side_effect=lambda cfg: order.append("redo")), \
                mock.patch.object(bt, "sweep_orphan_sidecars", side_effect=lambda cfg: order.append("sweep") or 0), \
                self.assertLogs("timelapse", "ERROR") as logs:
            bt.nightly_maintenance(self.cfg)                              # does not raise
        self.assertEqual(order, ["retry", "backfill", "redo", "sweep"], "the other steps still ran")
        self.assertTrue(any("retry of unbuilt days failed" in m for m in logs.output))

    def test_cmd_daily_records_build_time_and_stats_before_the_maintenance(self):
        order = []
        args = Namespace(date="2026-12-01", camera=None)
        timings = {}

        def fake_time(cfg, date, seconds):
            order.append("build_time")
            timings["seconds"] = seconds

        def maint(cfg):
            order.append("maintenance")

        with mock.patch.object(bt, "build_camera_day", lambda *a, **k: order.append("daily")), \
                mock.patch.object(bt, "build_event_videos"), \
                mock.patch.object(bt, "prune_daily_videos"), mock.patch.object(bt, "prune_event_videos"), \
                mock.patch.object(bt, "record_build_time", fake_time), \
                mock.patch.object(bt, "nightly_maintenance", maint), \
                mock.patch("storage_stats.write_stats", side_effect=lambda cfg: order.append("stats")), \
                mock.patch.object(bt, "build_timezone", return_value=None), \
                self.assertLogs("timelapse", "INFO") as logs:
            bt.cmd_daily(self.cfg, args)
        self.assertEqual(order, ["daily", "daily", "build_time", "stats", "maintenance"])   # two cameras
        # The 'finished in' line stays before the maintenance (it is logged before the steps ran).
        self.assertTrue(any("finished in" in m for m in logs.output))

    def test_a_maintenance_that_is_killed_still_leaves_the_build_time_and_stats(self):
        # SystemExit stands in for the process dying inside the retry's encode.
        order = []
        args = Namespace(date="2026-12-01", camera=None)
        with mock.patch.object(bt, "build_camera_day"), mock.patch.object(bt, "build_event_videos"), \
                mock.patch.object(bt, "prune_daily_videos"), mock.patch.object(bt, "prune_event_videos"), \
                mock.patch.object(bt, "record_build_time", side_effect=lambda *a: order.append("build_time")), \
                mock.patch.object(bt, "nightly_maintenance", side_effect=SystemExit(9)), \
                mock.patch("storage_stats.write_stats", side_effect=lambda cfg: order.append("stats")), \
                mock.patch.object(bt, "build_timezone", return_value=None):
            with self.assertRaises(SystemExit):
                bt.cmd_daily(self.cfg, args)
        self.assertEqual(order, ["build_time", "stats"])


if __name__ == "__main__":
    unittest.main()
