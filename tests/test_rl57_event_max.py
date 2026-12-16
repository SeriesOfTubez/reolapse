"""Tests for RL-57: the optional maximum length for weather-event clips.

    python -m unittest discover -s tests -v

Each test proves its precondition fired (the span really had more frames than the
cap, the on-demand stretch was really found) before asserting the outcome.
"""

import datetime as dt
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_timelapse as bt  # noqa: E402
import common  # noqa: E402
import config_validation  # noqa: E402
from test_rl42_manual_events import DAY, Env, make_cfg, write_log  # noqa: E402


def second_frames(count, step=10):
    """`count` frames `step` seconds apart from 00:00:00."""
    out = []
    for i in range(count):
        s = i * step
        out.append(Path(f"{s // 3600:02d}{s % 3600 // 60:02d}{s % 60:02d}.jpg"))
    return out


class SubsampleEvenly(unittest.TestCase):
    def test_fits_returns_same_list(self):
        frames = list(range(10))
        self.assertIs(bt.subsample_evenly(frames, 10), frames)
        self.assertIs(bt.subsample_evenly(frames, 50), frames)

    def test_one_is_the_first_frame(self):
        self.assertEqual(bt.subsample_evenly(list(range(10)), 1), [0])

    def test_two_is_first_and_last(self):
        self.assertEqual(bt.subsample_evenly(list(range(10)), 2), [0, 9])

    def test_exact_length_ends_kept_ordered_no_duplicates(self):
        for length, n in ((8500, 1800), (100, 7), (101, 100), (10, 3), (1000, 999)):
            frames = list(range(length))
            self.assertGreater(length, n)                      # precondition: it condenses
            got = bt.subsample_evenly(frames, n)
            self.assertEqual(len(got), n, (length, n))
            self.assertEqual((got[0], got[-1]), (0, length - 1))
            self.assertEqual(got, sorted(set(got)))            # ordered, no duplicates


class EventMaxFrames(unittest.TestCase):
    def cfg(self, **ev):
        return {"events_video": ev}

    def test_off_by_default_and_when_zero(self):
        self.assertIsNone(common.event_max_frames({}, "snow"))
        self.assertIsNone(common.event_max_frames(self.cfg(fps=30), "snow"))
        self.assertIsNone(common.event_max_frames(self.cfg(max_seconds=0), "snow"))

    def test_global_value(self):
        self.assertEqual(common.event_max_frames(self.cfg(max_seconds=60, fps=30), "snow"), 1800)
        self.assertEqual(common.event_max_frames(self.cfg(max_seconds=60, fps=24), "snow"), 1440)
        self.assertEqual(common.event_max_frames(self.cfg(max_seconds=10.5, fps=30), "snow"), 315)

    def test_by_tag_overrides_global(self):
        cfg = self.cfg(max_seconds=60, max_seconds_by_tag={"storm": 20}, fps=30)
        self.assertEqual(common.event_max_frames(cfg, "storm"), 600)
        self.assertEqual(common.event_max_frames(cfg, "snow"), 1800)

    def test_by_tag_zero_disables_that_tag(self):
        cfg = self.cfg(max_seconds=60, max_seconds_by_tag={"snow": 0}, fps=30)
        self.assertIsNone(common.event_max_frames(cfg, "snow"))
        self.assertEqual(common.event_max_frames(cfg, "storm"), 1800)

    def test_never_below_the_floor(self):
        cfg = self.cfg(max_seconds=2, min_seconds=5, fps=30)
        self.assertEqual(common.event_max_frames(cfg, "snow"), 150)
        cfg = self.cfg(max_seconds=2, min_frames=200, fps=30)
        self.assertEqual(common.event_max_frames(cfg, "snow"), 200)

    def test_invalid_values_are_off(self):
        for bad in ("x", True, -5, float("nan"), float("inf"), [1], {}):
            self.assertIsNone(common.event_max_frames(self.cfg(max_seconds=bad), "snow"), bad)
            self.assertIsNone(common.event_max_frames(
                self.cfg(max_seconds_by_tag={"snow": bad}), "snow"), bad)
        # a non-mapping by-tag falls back to the global value
        self.assertEqual(common.event_max_frames(
            self.cfg(max_seconds=60, max_seconds_by_tag=["snow"], fps=30), "snow"), 1800)


class Validation(unittest.TestCase):
    def problems(self, **ev):
        cfg = make_cfg("/nonexistent")
        cfg["events_video"] = ev
        return [p for p in config_validation.validate_config(cfg) if "max_seconds" in p]

    def test_good_values_pass(self):
        self.assertEqual(self.problems(), [])
        self.assertEqual(self.problems(max_seconds=0), [])
        self.assertEqual(self.problems(max_seconds=60, min_seconds=5), [])
        self.assertEqual(self.problems(max_seconds=5, min_seconds=5), [])
        self.assertEqual(self.problems(max_seconds_by_tag={"snow": 0, "storm": 30}), [])

    def test_bad_values_each_have_a_message(self):
        self.assertIn("events_video.max_seconds must be a number", self.problems(max_seconds="x"))
        self.assertIn("events_video.max_seconds must be a number", self.problems(max_seconds=True))
        self.assertIn("events_video.max_seconds must not be negative", self.problems(max_seconds=-1))
        low = self.problems(max_seconds=2, min_seconds=5)
        self.assertEqual(low, ["events_video.max_seconds must be 0 (off) or at least min_seconds"])
        self.assertIn("events_video.max_seconds_by_tag must be a mapping",
                      self.problems(max_seconds_by_tag=["snow"]))
        self.assertIn("events_video.max_seconds_by_tag['snow'] must be a number",
                      self.problems(max_seconds_by_tag={"snow": "x"}))
        self.assertIn("events_video.max_seconds_by_tag['snow'] must not be negative",
                      self.problems(max_seconds_by_tag={"snow": -3}))
        self.assertEqual(self.problems(max_seconds_by_tag={"snow": 1}, min_seconds=5),
                         ["events_video.max_seconds_by_tag['snow'] must be 0 (off) or at least min_seconds"])

    def test_unset_min_seconds_uses_the_default_floor(self):
        # No min_seconds and no legacy min_frames: the build floor is the
        # 5 s default, so a 2 s cap would be silently raised. Flag it.
        self.assertEqual(self.problems(max_seconds=2),
                         ["events_video.max_seconds must be 0 (off) or at least min_seconds"])
        self.assertEqual(self.problems(max_seconds=5), [])

    def test_legacy_min_frames_skips_the_floor_check(self):
        # min_frames is in frames, not seconds: no seconds floor to compare with.
        self.assertEqual(self.problems(max_seconds=2, min_frames=10), [])


class BuildEvents(Env):
    """build_event_videos with build_video stubbed: spy on the frames it is given."""

    def setUp(self):
        super().setUp()
        self.cfg["events_video"] = {"tags": ["snow"], "min_seconds": 1, "fps": 30}
        self.cfg["daily_video"] = {}
        self.cfg["storage"]["root"].mkdir(exist_ok=True)

    def snow_all_day(self, on_demand=False):
        first = {"ts": f"{DAY} 00:00:00", "tags": ["snow"], "detail": {}}
        if on_demand:
            first["on_demand"] = {"snow": ["front-yard"]}
        write_log(self.root, DAY.isoformat(), first,
                  {"ts": f"{DAY} 23:30:00", "tags": [], "detail": {}})

    def build(self, frames, camera="front-yard"):
        calls = []

        def spy(fr, out, **kw):
            calls.append(list(fr))
            return "libx264"

        with mock.patch.object(bt, "build_video", side_effect=spy), \
                mock.patch.object(bt, "day_frames", return_value=frames), \
                mock.patch.object(bt, "usable_frames", side_effect=lambda fr, what: fr), \
                mock.patch.object(bt, "apply_resolution_policy",
                                  side_effect=lambda cfg, fr, what: (fr, None)), \
                mock.patch.object(bt, "season_metadata", return_value={}):
            bt.build_event_videos(self.cfg, DAY, camera)
        index = [json.loads(x) for x in (self.root / "events.jsonl").read_text().splitlines()]
        return calls, index

    def test_an_over_cap_event_is_condensed_across_the_whole_event(self):
        self.snow_all_day()
        self.cfg["events_video"]["max_seconds"] = 60
        frames = second_frames(8500)                       # 00:00:00 .. 23:38:10
        cap = common.event_max_frames(self.cfg, "snow")
        self.assertEqual(cap, 1800)
        # precondition: the span really has more frames than the cap
        in_span = [f for f in frames if f.stem <= "233000"]
        self.assertGreater(len(in_span), cap)
        calls, index = self.build(frames)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), 1800)
        self.assertEqual(calls[0][0], in_span[0])
        self.assertEqual(calls[0][-1], in_span[-1])
        self.assertEqual(calls[0], sorted(calls[0]))
        entry = index[0]
        self.assertEqual(entry["frames"], 1800)
        self.assertEqual(entry["source_frames"], len(in_span))

    def test_an_under_cap_event_is_unchanged_and_has_no_source_frames(self):
        self.snow_all_day()
        self.cfg["events_video"]["max_seconds"] = 60
        frames = second_frames(1000)
        self.assertLess(len(frames), 1800)                 # precondition
        calls, index = self.build(frames)
        self.assertEqual(calls[0], frames)
        self.assertNotIn("source_frames", index[0])

    def test_default_config_never_condenses(self):
        self.snow_all_day()
        frames = second_frames(8500)
        self.assertIsNone(common.event_max_frames(self.cfg, "snow"))
        calls, index = self.build(frames)
        self.assertEqual(len(calls[0]), len([f for f in frames if f.stem <= "233000"]))
        self.assertNotIn("source_frames", index[0])

    def test_by_tag_zero_leaves_that_tag_alone(self):
        self.snow_all_day()
        self.cfg["events_video"].update(max_seconds=60, max_seconds_by_tag={"snow": 0})
        calls, index = self.build(second_frames(8500))
        self.assertGreater(len(calls[0]), 1800)
        self.assertNotIn("source_frames", index[0])

    def test_an_on_demand_event_over_the_cap_is_not_condensed(self):
        self.snow_all_day(on_demand=True)
        self.cfg["events_video"]["max_seconds"] = 60
        frames = second_frames(8500)
        # the exemption path is reached: the on-demand stretch is found for this tag/camera
        self.assertTrue(bt.on_demand_spans(self.cfg, DAY, "snow", "front-yard"))
        in_span = [f for f in frames if f.stem <= "233000"]
        self.assertGreater(len(in_span), common.event_max_frames(self.cfg, "snow"))
        calls, index = self.build(frames)
        self.assertEqual(len(calls[0]), len(in_span))
        self.assertNotIn("source_frames", index[0])
        # control: the same day for a camera the on-demand event did not name IS condensed
        calls, index = self.build(frames, "garden")
        self.assertEqual(len(calls[0]), 1800)
        self.assertIn("source_frames", [e for e in index if e["camera"] == "garden"][0])


if __name__ == "__main__":
    unittest.main()
