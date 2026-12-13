"""RL-49: the storage forecast measured event clips over ~4 days (the snapshot
folders that survive keep_snapshots_days) and so saw them growing ~10x too
fast; a "shortage" verdict then reported runway_days 0, which the header banner
showed as "Storage runs out in about 1 day(s)"."""

import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import storage_stats  # noqa: E402

TODAY = dt.date(2026, 12, 12)

# The figures a real install reported (3 cameras, keep_snapshots_days 3, daily
# and event retention 45 days, 168.6 GB disk) when the banner said "1 day".
REPORTED_SYSTEM = {
    "snapshots_gb": 35.29, "snapshots_gb_per_day": 4.267,
    "daily_video_gb_total": 64.81, "daily_video_gb_per_day": 1.44,
    "events_gb_total": 14.29,
    "yearly_gb_per_day": 0.0711, "yearly_video_gb_total": 0.567,
    "disk_free_gb": 32.7,
}
REPORTED_RETENTION = {"storage": {"keep_snapshots_days": 3},
                      "daily_video": {"retention_days": 45},
                      "events_video": {"retention_days": 45},
                      "yearly": {"retention_years": 0}}


def write(path, size=1):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff" * size)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cfg = {"storage": {"root": self.root}}


class EarliestRecordedDay(Tmp):
    def test_snapshot_folders_alone_give_only_the_last_few_days(self):
        # The precondition of the bug: only recent snapshot folders exist.
        for day in ("2026-12-09", "2026-12-10", "2026-12-11", "2026-12-12"):
            write(self.root / "snapshots" / "cam" / day / "000000.jpg")
        self.assertEqual(storage_stats._history_days(self.cfg, today=TODAY), 4)

    def test_permanent_yearly_frames_give_the_true_first_day(self):
        write(self.root / "snapshots" / "cam" / "2026-12-10" / "000000.jpg")
        write(self.root / "yearly_frames" / "cam" / "2026" / "08-15_120000.jpg")
        self.assertEqual(storage_stats._earliest_recorded_day(self.cfg), dt.date(2026, 8, 15))
        self.assertEqual(storage_stats._history_days(self.cfg, today=TODAY), 120)

    def test_daily_videos_and_event_clips_count(self):
        write(self.root / "snapshots" / "cam" / "2026-12-10" / "000000.jpg")
        write(self.root / "videos" / "cam" / "daily" / "2026-10-28.mp4")
        write(self.root / "videos" / "cam" / "events" / "2026-10-20_storm-2.mp4")
        self.assertEqual(storage_stats._earliest_recorded_day(self.cfg), dt.date(2026, 10, 20))

    def test_names_that_are_not_dates_are_ignored(self):
        write(self.root / "videos" / "cam" / "daily" / "notes.mp4")
        write(self.root / "yearly_frames" / "cam" / "misc" / "08-15_120000.jpg")
        write(self.root / "yearly_frames" / "cam" / "2026" / "xx-yy.jpg")
        self.assertIsNone(storage_stats._earliest_recorded_day(self.cfg))
        self.assertEqual(storage_stats._history_days(self.cfg, today=TODAY), 1)


class MeasuredSnapshotRate(Tmp):
    def test_mean_of_complete_days_counts_burst_days_and_skips_today(self):
        cam = self.root / "snapshots" / "cam"
        write(cam / "2026-12-10" / "a.jpg", 100)
        write(cam / "2026-12-11" / "a.jpg", 100)
        write(cam / "2026-12-11" / "b.jpg", 200)       # a burst day: more frames
        write(cam / "2026-12-12" / "a.jpg", 10_000)    # today, still filling
        self.assertEqual(storage_stats._measured_snapshot_bytes_per_day(cam, today=TODAY), 200)

    def test_none_until_a_day_is_complete(self):
        cam = self.root / "snapshots" / "cam"
        write(cam / "2026-12-12" / "a.jpg", 100)
        self.assertIsNone(storage_stats._measured_snapshot_bytes_per_day(cam, today=TODAY))
        self.assertIsNone(storage_stats._measured_snapshot_bytes_per_day(self.root / "nope", today=TODAY))


class DaysUntilFull(unittest.TestCase):
    def test_tier_that_tops_out_stops_counting(self):
        # 10 GB free; a tier adds 1 GB/day for 4 days, then only 0.5 GB/day
        # of unbounded growth: 4 days use 6 GB, the last 4 GB take 8 more days.
        self.assertAlmostEqual(storage_stats._days_until_full(10, [(1.0, 4.0)], 0.5), 12.0)

    def test_each_tier_stops_when_it_tops_out(self):
        # Two tiers at 1 GB/day: one tops out after 2 days, the other after 10.
        # 4 GB in the first 2 days, then 1 GB/day: the last 6 GB take 6 days.
        self.assertAlmostEqual(storage_stats._days_until_full(10, [(1.0, 2.0), (1.0, 10.0)], 0), 8.0)

    def test_fills_before_the_tier_tops_out(self):
        self.assertAlmostEqual(storage_stats._days_until_full(3, [(1.0, 40.0)], 0.5), 2.0)

    def test_never_full_without_unbounded_growth(self):
        self.assertIsNone(storage_stats._days_until_full(10, [(1.0, 4.0)], 0))

    def test_already_full(self):
        self.assertEqual(storage_stats._days_until_full(0, [(1.0, 4.0)], 0.5), 0.0)


class ForecastOnReportedFigures(unittest.TestCase):
    def test_old_four_day_denominator_reproduces_the_false_shortage(self):
        # Control: the same input with the span the old code used.
        f = storage_stats._forecast(REPORTED_RETENTION, dict(REPORTED_SYSTEM), 4)
        self.assertEqual(f["verdict"], "shortage")

    def test_real_history_gives_a_long_runway_not_a_shortage(self):
        f = storage_stats._forecast(REPORTED_RETENTION, dict(REPORTED_SYSTEM), 46)
        self.assertEqual(f["verdict"], "runway")
        # Every bounded tier is at its ceiling; the free space goes to the
        # yearly archive's 71 MB/day: ~460 days.
        self.assertGreater(f["runway_days"], 365)
        self.assertLess(f["bounded_ceiling_gb"], 120)

    def test_events_rate_is_capped_by_events_retention(self):
        long_history = storage_stats._forecast(REPORTED_RETENTION, dict(REPORTED_SYSTEM), 400)
        at_retention = storage_stats._forecast(REPORTED_RETENTION, dict(REPORTED_SYSTEM), 45)
        self.assertEqual(long_history["bounded_ceiling_gb"], at_retention["bounded_ceiling_gb"])

    def test_snapshot_ceiling_counts_todays_folder(self):
        system = dict(REPORTED_SYSTEM, daily_video_gb_per_day=0, events_gb_total=0,
                      yearly_video_gb_total=0)
        f = storage_stats._forecast(REPORTED_RETENTION, system, 46)
        self.assertAlmostEqual(f["bounded_ceiling_gb"], round(4.267 * 4, 1))


class ShortageRunway(unittest.TestCase):
    def test_a_real_shortage_reports_days_until_full_not_zero(self):
        # Daily videos at 2 GB/day with 100 days of retention on a disk with
        # 50 GB free: 150 GB short at steady state, but full in ~25 days.
        cfg = {"storage": {"keep_snapshots_days": 0},
               "daily_video": {"retention_days": 100}, "events_video": {}, "yearly": {}}
        system = {"snapshots_gb": 0, "snapshots_gb_per_day": 0,
                  "daily_video_gb_total": 0, "daily_video_gb_per_day": 2.0,
                  "events_gb_total": 0, "yearly_gb_per_day": 0, "yearly_video_gb_total": 0,
                  "disk_free_gb": 50}
        f = storage_stats._forecast(cfg, system, 10)
        self.assertEqual(f["verdict"], "shortage")
        self.assertEqual(f["shortage_gb"], 150)
        self.assertAlmostEqual(f["runway_days"], 25.0)
        self.assertEqual(f["runway_label"], "disk full in ~25 days")

    def test_a_full_disk_is_zero(self):
        cfg = {"storage": {}, "daily_video": {"retention_days": 100}, "events_video": {}, "yearly": {}}
        system = {"snapshots_gb": 0, "snapshots_gb_per_day": 0, "daily_video_gb_total": 0,
                  "daily_video_gb_per_day": 2.0, "events_gb_total": 0, "yearly_gb_per_day": 0.1,
                  "yearly_video_gb_total": 0, "disk_free_gb": 0}
        f = storage_stats._forecast(cfg, system, 10)
        self.assertEqual((f["verdict"], f["runway_days"], f["runway_label"]),
                         ("shortage", 0, "the disk is full"))


class ComputeStatsUsesHistory(Tmp):
    def test_snapshot_rate_is_measured_not_derived_from_the_interval(self):
        self.cfg.update({"capture": {"interval_seconds": 60}, "cameras": [{"name": "cam"}],
                         "daily_video": {}, "events_video": {}, "yearly": {}})
        yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        # 2 frames of 64 MiB: the interval estimate would be 64 MiB x 1440 = 90 GB/day.
        for n in ("a", "b"):
            write(self.root / "snapshots" / "cam" / yesterday / f"{n}.jpg", 64 * 1024 ** 2)
        stats = storage_stats.compute_stats(self.cfg)
        self.assertEqual(stats["cameras"]["cam"]["snapshots_gb_per_day"], 0.125)

    def test_compute_stats_runs_end_to_end(self):
        self.cfg.update({"capture": {"interval_seconds": 60}, "cameras": [{"name": "cam"}],
                         "daily_video": {"retention_days": 45}, "events_video": {"retention_days": 45},
                         "yearly": {}})
        self.cfg["storage"]["keep_snapshots_days"] = 3
        write(self.root / "yearly_frames" / "cam" / "2026" / "01-01_120000.jpg")
        write(self.root / "videos" / "cam" / "events" / "2026-12-01_storm-1.mp4", 1024 ** 3)
        stats = storage_stats.compute_stats(self.cfg)
        f = stats["system"]["forecast"]
        # 1 GB of clips over 45 days (retention caps the long history), not over 1 day.
        self.assertLess(f["bounded_ceiling_gb"], 1.5)


if __name__ == "__main__":
    unittest.main()
