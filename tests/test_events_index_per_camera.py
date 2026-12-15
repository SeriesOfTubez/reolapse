"""A one-camera event build must not drop other cameras' events.jsonl entries.

Before the fix, build_event_videos dropped EVERY entry for the date and
re-added only the cameras it had just built, so a --camera build (a queued
per-camera build, an MQTT build for one camera, a daily retry) removed the
other cameras' clips from the gallery while their files stayed on disk.
"""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import build_timelapse as bt  # noqa: E402

DAY = dt.date(2026, 12, 1)
OTHER_DAY = dt.date(2026, 11, 30)


def make_cfg(root):
    return {
        "cameras": [
            {"name": "front-yard", "host": "cam.example", "channel": 0},
            {"name": "garden", "host": "cam.example", "channel": 1},
        ],
        "capture": {"interval_seconds": 60},
        "storage": {"root": Path(root)},
        "daily_video": {},
        "yearly": {},
        "events": {"burst_interval_seconds": 10, "burst_tags": ["storm"]},
        "events_video": {"tags": ["storm"]},
    }


def entry(day, camera, tag="storm"):
    return {"date": day.isoformat(), "tag": tag, "camera": camera,
            "video": f"{camera}/events/{day.isoformat()}_{tag}.mp4",
            "start": "10:00", "end": "10:30", "frames": 100}


class OneCameraBuildKeepsOtherCameras(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = make_cfg(self.root)
        cond = self.root / "conditions"
        cond.mkdir()
        (cond / f"{DAY.isoformat()}.jsonl").write_text("\n".join(json.dumps(e) for e in [
            {"ts": f"{DAY} 10:00:00", "tags": ["storm"], "detail": {}},
            {"ts": f"{DAY} 10:30:00", "tags": [], "detail": {}},
        ]) + "\n", encoding="utf-8")
        self.index = self.root / "events.jsonl"
        self.index.write_text("\n".join(json.dumps(e) for e in [
            entry(DAY, "front-yard"), entry(DAY, "garden"), entry(OTHER_DAY, "garden"),
        ]) + "\n", encoding="utf-8")

    def build(self, camera):
        built = []
        frames = [Path(f"10{m:02d}00.jpg") for m in range(0, 30, 5)]
        with mock.patch.object(bt, "build_video",
                               side_effect=lambda fr, out, **kw: built.append(out)), \
                mock.patch.object(bt, "day_frames", return_value=frames), \
                mock.patch.object(bt, "usable_frames", side_effect=lambda fr, what: fr), \
                mock.patch.object(bt, "apply_resolution_policy",
                                  side_effect=lambda cfg, fr, what: (fr, None)), \
                mock.patch.object(bt, "season_metadata", return_value={}):
            bt.build_event_videos(self.cfg, DAY, camera)
        return built

    def entries(self):
        return [json.loads(line) for line in self.index.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def test_one_camera_build_keeps_the_other_cameras_entries_for_the_date(self):
        built = self.build("front-yard")
        # Precondition: the build really ran for front-yard (a clip was made).
        self.assertEqual([(p.parent.parent.name, p.name) for p in built],
                         [("front-yard", "2026-12-01_storm.mp4")])
        got = sorted((e["date"], e["camera"]) for e in self.entries())
        self.assertEqual(got, [("2026-11-30", "garden"), ("2026-12-01", "front-yard"),
                               ("2026-12-01", "garden")])

    def test_the_rebuilt_cameras_entry_is_replaced_not_duplicated(self):
        self.build("front-yard")
        front = [e for e in self.entries()
                 if e["camera"] == "front-yard" and e["date"] == DAY.isoformat()]
        self.assertEqual(len(front), 1)
        self.assertEqual(front[0]["frames"], 6)        # the new entry, not the seeded 100

    def test_an_all_camera_build_still_replaces_every_cameras_entries(self):
        built = self.build(None)
        self.assertEqual(len(built), 2)
        today = [e for e in self.entries() if e["date"] == DAY.isoformat()]
        self.assertEqual(sorted(e["camera"] for e in today), ["front-yard", "garden"])
        self.assertTrue(all(e["frames"] == 6 for e in today))
        self.assertIn(("2026-11-30", "garden"),
                      [(e["date"], e["camera"]) for e in self.entries()])

    def test_a_stale_entry_for_the_rebuilt_camera_is_dropped_when_it_has_no_span_now(self):
        # The day's log no longer has a span: rebuilding front-yard removes its
        # entry (rebuild-safe), and garden's stays.
        (self.root / "conditions" / f"{DAY.isoformat()}.jsonl").write_text(
            json.dumps({"ts": f"{DAY} 00:00:01", "tags": [], "detail": {}}) + "\n",
            encoding="utf-8")
        built = self.build("front-yard")
        self.assertEqual(built, [])
        got = sorted((e["date"], e["camera"]) for e in self.entries())
        self.assertEqual(got, [("2026-11-30", "garden"), ("2026-12-01", "garden")])


if __name__ == "__main__":
    unittest.main()
