"""Tests for build_timelapse.cleanup_stale_build_files (stdlib unittest only).

Run: python -m unittest discover -s tests
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_timelapse as bt  # noqa: E402

HOUR = 3600


class Cleanup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = {"storage": {"root": self.root}}
        self.now = time.time()
        self.daily = self.root / "videos/front-yard/daily"
        self.daily.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def age(self, path, hours):
        t = self.now - hours * HOUR
        os.utime(path, (t, t), follow_symlinks=False)
        return path

    def workdir(self, parent, name, hours, payload=b"x" * 1000):
        d = parent / name
        d.mkdir(parents=True)
        (d / "000001.jpg").write_bytes(payload)
        self.age(d / "000001.jpg", hours)
        return self.age(d, hours)

    def file(self, path, hours, payload=b"data"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return self.age(path, hours)

    def run_cleanup(self):
        return bt.cleanup_stale_build_files(self.cfg, now=self.now)

    def test_removes_old_leftovers_keeps_everything_else(self):
        old_dir = self.workdir(self.daily, "timelapse_old1", 48)
        old_part = self.file(self.daily / "2026-08-16.mp4.part", 48)
        old_jpart = self.file(self.root / "yearly_frames/front-yard/2026/08-16_120000.jpg.part", 48)
        fresh_dir = self.workdir(self.daily, "timelapse_fresh", 1)
        fresh_part = self.file(self.daily / "2026-12-04.mp4.part", 1)
        finished = self.file(self.daily / "2026-08-16.mp4", 48)           # a real video, old
        other_dir = self.workdir(self.daily, "keepme", 48)                # not our prefix
        archived = self.file(self.root / "yearly_frames/front-yard/2026/08-16_120000.jpg", 48)

        removed, freed = self.run_cleanup()

        self.assertEqual(removed, 3)
        self.assertGreaterEqual(freed, 1000)
        for p in (old_dir, old_part, old_jpart):
            self.assertFalse(p.exists(), p)
        for p in (fresh_dir, fresh_part, finished, other_dir, archived):
            self.assertTrue(p.exists(), p)

    def test_skips_entirely_while_a_build_is_running(self):
        old_dir = self.workdir(self.daily, "timelapse_old1", 48)
        (self.root / "build_status.json").write_text(json.dumps(
            {"state": "running", "started_epoch": self.now - 60, "heartbeat_epoch": time.time()}))
        self.assertEqual(self.run_cleanup(), (0, 0))
        self.assertTrue(old_dir.exists())
        # Precondition proven reachable: the same leftover IS removed once the
        # build is idle, so the skip above came from the running guard.
        (self.root / "build_status.json").write_text(json.dumps({"state": "idle"}))
        self.assertEqual(self.run_cleanup()[0], 1)
        self.assertFalse(old_dir.exists())

    def test_dead_build_with_stale_heartbeat_does_not_block(self):
        old_dir = self.workdir(self.daily, "timelapse_old1", 48)
        (self.root / "build_status.json").write_text(json.dumps(
            {"state": "running", "started_epoch": time.time() - 30 * HOUR,
             "heartbeat_epoch": time.time() - 30 * HOUR}))
        self.assertEqual(self.run_cleanup()[0], 1)
        self.assertFalse(old_dir.exists())

    def test_zero_hours_disables(self):
        old_dir = self.workdir(self.daily, "timelapse_old1", 48)
        self.cfg["storage"]["stale_build_cleanup_hours"] = 0
        self.assertEqual(self.run_cleanup(), (0, 0))
        self.assertTrue(old_dir.exists())

    def test_threshold_is_configurable(self):
        d = self.workdir(self.daily, "timelapse_mid", 5)
        self.assertEqual(self.run_cleanup()[0], 0)                       # default 24h: too young
        self.cfg["storage"]["stale_build_cleanup_hours"] = 4
        self.assertEqual(self.run_cleanup()[0], 1)
        self.assertFalse(d.exists())

    def test_never_follows_a_symlinked_workdir(self):
        outside = self.root / "outside"
        outside.mkdir()
        precious = self.file(outside / "precious.jpg", 48)
        link = self.daily / "timelapse_link"
        link.symlink_to(outside, target_is_directory=True)
        self.age(link, 48)
        self.run_cleanup()
        self.assertTrue(precious.exists())
        self.assertTrue(outside.is_dir())

    def test_missing_dirs_are_fine(self):
        cfg = {"storage": {"root": self.root / "does-not-exist"}}
        self.assertEqual(bt.cleanup_stale_build_files(cfg, now=self.now), (0, 0))


class Validation(unittest.TestCase):
    def test_validate_config_rejects_bad_values(self):
        from webapp.app import validate_config
        for bad in (-1, "24", True):
            problems = validate_config({"storage": {"root": "./data",
                                                    "stale_build_cleanup_hours": bad}})
            self.assertTrue(any("stale_build_cleanup_hours" in p for p in problems), bad)
        for ok in (0, 6, 24, 1.5):
            problems = validate_config({"storage": {"root": "./data",
                                                    "stale_build_cleanup_hours": ok}})
            self.assertFalse(any("stale_build_cleanup_hours" in p for p in problems), ok)


if __name__ == "__main__":
    unittest.main()
