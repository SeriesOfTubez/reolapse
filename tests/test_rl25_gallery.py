"""Tests for RL-19 + RL-25, the video sidecars (poster, hover sprite, frame clock)
and the Videos gallery's server side (stdlib unittest; no network).

    python -m unittest discover -s tests -v

ffmpeg is replaced in two ways. Most tests patch the subprocess transport
(`build_timelapse.subprocess.run`) with a recorder that writes a marker file at
the output path, so "the call was reached, with these arguments" is asserted on
what would have been started. The RealFfmpeg class runs the real thing and skips
itself when ffmpeg or ffprobe is not installed.
"""

import contextlib
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import build_timelapse as bt  # noqa: E402
import common  # noqa: E402
from webapp import app as webapp  # noqa: E402

from test_rl24_dashboard import cfg_for, make_mp4  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0JFIF"


class Recorder:
    """Stands in for subprocess.run: records each call and writes a marker file
    at the last argument (ffmpeg's output path), like the real thing would."""

    def __init__(self, fail=False, nokey_writes_nothing=False, keyframes=25):
        self.calls = []          # ffmpeg only
        self.probes = []         # ffprobe: the sprite's keyframe count
        self.fail = fail
        self.nokey_writes_nothing = nokey_writes_nothing
        self.keyframes = keyframes

    def __call__(self, cmd, **kwargs):
        if cmd[0] == "ffprobe":
            self.probes.append((list(cmd), kwargs))
            packets = "K__\n" * self.keyframes + "___\n" * 50
            return subprocess.CompletedProcess(cmd, 0, packets, "")
        self.calls.append((list(cmd), kwargs))
        if self.fail:
            raise subprocess.CalledProcessError(1, cmd, stderr=b"boom")
        # Real ffmpeg exits 0 and writes nothing when keyframes-only finds no frame.
        if not (self.nokey_writes_nothing and "nokey" in cmd):
            Path(cmd[-1]).write_bytes(JPEG)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    def outputs(self):
        return [Path(c[-1]).name for c, _ in self.calls]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "data"
        self.root.mkdir()
        self.cfg = cfg_for(self.root, cameras=("front", "back"))

    def video(self, camera, vtype, label, seconds=10.0, sidecars=(), size=2048):
        path = self.root / "videos" / camera / vtype / f"{label}.mp4"
        make_mp4(path, seconds, mdat_bytes=size)
        for suffix in sidecars:
            common.sidecar_path(path, suffix).write_bytes(
                b"{}" if suffix.endswith(".json") else JPEG)
        return path

    def client(self, cfg=None):
        return webapp.create_app(cfg or self.cfg, None).test_client()


# ---------------------------------------------------------------- sidecars

class MakeSidecars(Base):
    def test_poster_and_sprite_are_made_by_ffmpeg_argument_lists_from_the_video_path(self):
        video = self.video("front", "daily", "2026-12-01", seconds=20.0)
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.finish_sidecars(video, [], None)
        self.assertEqual(len(rec.calls), 2, "poster and sprite, nothing else (no frames file asked for)")
        (poster_cmd, poster_kw), (sprite_cmd, sprite_kw) = rec.calls
        for cmd, kw in ((poster_cmd, poster_kw), (sprite_cmd, sprite_kw)):
            self.assertEqual(cmd[0], "ffmpeg")
            self.assertIsInstance(cmd, list)
            self.assertFalse(kw.get("shell"), "never a shell")
            self.assertIn(str(video), cmd, "input is the validated video path")
            self.assertTrue(kw.get("timeout"), "a stuck ffmpeg must not hold the build lock forever")
        # Poster: the frame at 50 % (10 s of 20), 640 px wide.
        self.assertEqual(poster_cmd[poster_cmd.index("-ss") + 1], "10.000")
        self.assertEqual(poster_cmd[poster_cmd.index("-vf") + 1], "scale=640:-2")
        self.assertEqual(poster_cmd[-1], str(video.with_name("2026-12-01.jpg.part")))
        # Sprite: 12 frames evenly spaced over 20 s (0.6 fps), 240 px each, one row.
        vf = sprite_cmd[sprite_cmd.index("-vf") + 1]
        # tpad holds the last frame to the end, so fps never runs short and the
        # tile filter never pads the last tiles with black.
        self.assertEqual(vf, "tpad=stop_mode=clone:stop_duration=20.000,fps=0.600000,scale=240:-2,tile=12x1")
        self.assertEqual(sprite_cmd[-1], str(video.with_name("2026-12-01.sprite.jpg.part")))
        # Both ended up under their final names, via the .part rename.
        self.assertTrue((video.with_name("2026-12-01.jpg")).is_file())
        self.assertTrue((video.with_name("2026-12-01.sprite.jpg")).is_file())
        self.assertFalse(list(video.parent.glob("*.part")))

    def test_both_images_are_read_keyframes_only_first(self):
        # A long timelapse: decoding every frame took 119 s on the VM, keyframes 4 s.
        video = self.video("front", "daily", "2026-12-01", seconds=20.0)
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.finish_sidecars(video, [], None)
        self.assertEqual(len(rec.calls), 2, "keyframes-only worked: no second attempt")
        for cmd, _ in rec.calls:
            i = cmd.index("-skip_frame")
            self.assertEqual(cmd[i + 1], "nokey")
            self.assertLess(i, cmd.index("-i"), "an input option: before -i")

    def test_keyframes_only_that_writes_nothing_falls_back_to_a_full_decode(self):
        # Most event clips have ONE keyframe: ffmpeg exits 0 and writes nothing.
        video = self.video("front", "daily", "2026-12-01", seconds=20.0)
        rec = Recorder(nokey_writes_nothing=True)
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.finish_sidecars(video, [], None)
        self.assertEqual(["nokey" in cmd for cmd, _ in rec.calls], [True, False, True, False],
                         "each image: keyframes-only, then the full decode")
        self.assertEqual(len(rec.probes), 1, "keyframes counted once, from packet flags")
        self.assertIn("packet=flags", rec.probes[0][0])
        self.assertTrue(video.with_name("2026-12-01.jpg").is_file())
        self.assertTrue(video.with_name("2026-12-01.sprite.jpg").is_file())

    def test_a_sprite_from_few_keyframes_is_decoded_in_full(self):
        # Under 6 keyframes, keyframes-only would repeat one or two moments in most tiles.
        video = self.video("front", "events", "2026-12-01_storm", seconds=20.0)
        for count, nokey in ((5, False), (6, True)):
            rec = Recorder(keyframes=count)
            with mock.patch.object(bt.subprocess, "run", rec):
                self.assertTrue(bt.make_sprite(video))
            self.assertEqual(["nokey" in cmd for cmd, _ in rec.calls], [nokey], count)
            self.assertEqual(len(rec.probes), 1)

    def test_a_failing_ffmpeg_is_logged_and_never_raises(self):
        video = self.video("front", "daily", "2026-12-01")
        rec = Recorder(fail=True)
        with mock.patch.object(bt.subprocess, "run", rec), self.assertLogs("timelapse", "WARNING"):
            bt.finish_sidecars(video, [], None)
        self.assertEqual(len(rec.calls), 4, "both were attempted, each keyframes-only then in full")
        self.assertFalse(video.with_name("2026-12-01.jpg").exists())
        self.assertFalse(list(video.parent.glob("*.part")), "no half-written leftover")

    def test_a_rebuild_drops_the_old_sidecars_even_if_the_new_ones_fail(self):
        video = self.video("front", "daily", "2026-12-01",
                           sidecars=(".jpg", ".sprite.jpg", ".frames.json"))
        for side in common.sidecar_paths(video):
            self.assertTrue(side.exists(), side.name)             # precondition
        with mock.patch.object(bt.subprocess, "run", Recorder(fail=True)), \
                self.assertLogs("timelapse", "WARNING"):
            bt.finish_sidecars(video, [], None)
        for side in common.sidecar_paths(video):
            self.assertFalse(side.exists(), side.name + " would describe the OLD video")

    def test_an_unreadable_duration_skips_only_the_sprite(self):
        path = self.root / "videos" / "front" / "daily" / "2026-12-02.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"not an mp4 at all")
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec), self.assertLogs("timelapse", "WARNING"):
            bt.finish_sidecars(path, [], None)
        self.assertEqual(rec.outputs(), ["2026-12-02.jpg.part"])    # the poster (from 0 s) only
        self.assertEqual(rec.calls[0][0][rec.calls[0][0].index("-ss") + 1], "0.000")


def fake_encode(cmd, total=None, progress=None, interval=5.0):
    """run_ffmpeg stand-in for build_video: writes a real-looking mp4 at the .part path."""
    make_mp4(cmd[-1], 8.0)


class BuildVideoWiring(Base):
    def frames(self, names):
        d = self.tmp / "frames"
        d.mkdir(exist_ok=True)
        out = []
        for n in names:
            (d / n).write_bytes(JPEG)
            out.append(d / n)
        return out

    def build(self, names, frame_clock, sidecar_run, probe=None):
        frames = self.frames(names)
        out = self.root / "videos" / "front" / "daily" / "2026-12-01.mp4"
        with mock.patch.object(bt, "run_ffmpeg", fake_encode), \
                mock.patch.object(bt, "probe_frame_count", lambda p: len(frames) if probe is None else probe), \
                mock.patch.object(bt.subprocess, "run", sidecar_run):
            bt.build_video(frames, out, fps=30, crf=20, deflicker_size=0, frame_clock=frame_clock)
        return out

    def test_the_build_succeeds_when_every_sidecar_ffmpeg_fails(self):
        rec = Recorder(fail=True)
        with self.assertLogs("timelapse", "WARNING"):
            out = self.build(["080000.jpg", "080100.jpg", "080200.jpg"], None, rec)
        self.assertTrue(out.is_file(), "the video is published regardless")
        self.assertEqual(len(rec.calls), 4, "the sidecar step was REACHED (poster + sprite, each "
                                            "keyframes-only then in full), not skipped")
        self.assertFalse(out.with_name("2026-12-01.jpg").exists())

    def test_frames_file_has_one_time_per_encoded_frame_in_video_order(self):
        names = ["080000.jpg", "080030.jpg", "193512.jpg"]
        out = self.build(names, {"date": "2026-12-01", "tz": "America/Chicago"}, Recorder())
        data = json.loads(out.with_name("2026-12-01.frames.json").read_text())
        self.assertEqual(data, {"v": 1, "date": "2026-12-01", "tz": "America/Chicago",
                                "times": [8 * 3600, 8 * 3600 + 30, 19 * 3600 + 35 * 60 + 12]})
        self.assertEqual(len(data["times"]), len(names))

    def test_frames_file_keeps_video_order_even_when_the_clock_is_not_monotonic(self):
        # A night-mode folder sorts 02:00 before 23:59; the file mirrors the video.
        out = self.build(["020000.jpg", "235900.jpg"], {"date": "2026-12-01", "tz": None}, Recorder())
        times = json.loads(out.with_name("2026-12-01.frames.json").read_text())["times"]
        self.assertEqual(times, [7200, 86340])

    def test_no_frames_file_without_a_clock_or_when_names_carry_no_time(self):
        out = self.build(["080000.jpg", "080100.jpg"], None, Recorder())
        self.assertTrue(out.with_name("2026-12-01.jpg").is_file(), "precondition: sidecar step ran")
        self.assertFalse(out.with_name("2026-12-01.frames.json").exists())
        out = self.build(["12-01_080000.jpg", "12-02_080000.jpg"],
                         {"date": "2026-12-01", "tz": None}, Recorder())
        self.assertFalse(out.with_name("2026-12-01.frames.json").exists(),
                         "yearly-style names have no HHMMSS: nothing is guessed")

    def test_frame_times_rejects_a_list_with_any_odd_name(self):
        self.assertEqual(bt.frame_times([Path("010203.jpg")]), [3723])
        self.assertIsNone(bt.frame_times([Path("010203.jpg"), Path("x.jpg")]))


# ------------------------------------------------------------------ backfill

class Backfill(Base):
    def test_thumbs_makes_missing_files_and_a_second_run_does_nothing(self):
        a = self.video("front", "daily", "2026-12-01")
        b = self.video("front", "yearly", "2026", sidecars=(".jpg",))           # has a poster only
        c = self.video("back", "events", "2026-12-01_storm", sidecars=(".jpg", ".sprite.jpg"))  # complete
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            touched, made = bt.backfill_sidecars(self.cfg)
        self.assertEqual((touched, made), (2, 3))
        self.assertEqual(sorted(rec.outputs()), ["2026-12-01.jpg.part", "2026-12-01.sprite.jpg.part",
                                                 "2026.sprite.jpg.part"])
        for video in (a, b, c):
            self.assertTrue(common.sidecar_path(video, ".jpg").is_file(), video.name)
            self.assertTrue(common.sidecar_path(video, ".sprite.jpg").is_file(), video.name)
        before = len(rec.calls)
        self.assertGreater(before, 0)                       # the first run really called ffmpeg
        with mock.patch.object(bt.subprocess, "run", rec):
            self.assertEqual(bt.backfill_sidecars(self.cfg), (0, 0))
        self.assertEqual(len(rec.calls), before, "idempotent: nothing was started the second time")

    def test_backfill_never_makes_the_frames_file(self):
        v = self.video("front", "daily", "2026-12-01")
        with mock.patch.object(bt.subprocess, "run", Recorder()):
            bt.backfill_sidecars(self.cfg)
        self.assertFalse(common.sidecar_path(v, ".frames.json").exists())

    def test_one_camera_only(self):
        self.video("front", "daily", "2026-12-01")
        self.video("back", "daily", "2026-12-01")
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            self.assertEqual(bt.backfill_sidecars(self.cfg, "back"), (1, 2))
        self.assertTrue(all("/back/" in c[0][-1] for c in rec.calls))
        self.assertTrue(rec.calls)

    def test_thumbs_subcommand_runs_with_wait_before_or_after_it(self):
        seen = []

        @contextlib.contextmanager
        def lock(cfg, command, wait_seconds=None, poll_seconds=0):
            seen.append((command, wait_seconds))
            yield

        for argv in (["bt", "--wait", "thumbs"], ["bt", "thumbs", "--wait"]):
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(bt, "require_ffmpeg"), \
                    mock.patch.object(bt, "load_config", return_value=self.cfg), \
                    mock.patch.object(bt, "build_lock", lock), \
                    mock.patch.object(bt, "cleanup_stale_build_files"), \
                    mock.patch.object(bt, "cmd_thumbs") as thumbs:
                bt.main()
            self.assertEqual(thumbs.call_count, 1, argv)
        self.assertEqual([c for c, _ in seen], ["thumbs", "thumbs"])
        self.assertTrue(all(w and w > 0 for _, w in seen), "--wait took effect in both positions")


class NightlyMaintenance(Base):
    def run_daily(self, camera_day=None, maintenance=None):
        order = []

        def default_camera_day(*a, **k):
            order.append("daily")

        def default_events(*a, **k):
            order.append("events")

        def spy_maint(cfg):
            order.append("maintenance")
            if maintenance:
                maintenance(cfg)

        args = Namespace(date="2026-12-01", camera=None)
        with mock.patch.object(bt, "build_camera_day", camera_day or default_camera_day), \
                mock.patch.object(bt, "build_event_videos", default_events), \
                mock.patch.object(bt, "prune_daily_videos"), mock.patch.object(bt, "prune_event_videos"), \
                mock.patch.object(bt, "nightly_maintenance", spy_maint), \
                mock.patch("storage_stats.write_stats"), \
                mock.patch.object(bt, "build_timezone", return_value=None):
            try:
                bt.cmd_daily(self.cfg, args)
                error = None
            except Exception as exc:                      # noqa: BLE001
                error = exc
        return order, error

    def test_the_daily_command_ends_with_one_maintenance_step_after_the_build(self):
        order, error = self.run_daily()
        self.assertIsNone(error)
        self.assertEqual(order[-1], "maintenance")
        self.assertEqual(order.count("maintenance"), 1)
        self.assertLess(order.index("daily"), order.index("maintenance"))

    def test_maintenance_still_runs_when_a_camera_failed_and_the_failure_stays_a_failure(self):
        def boom(*a, **k):
            raise RuntimeError("encode died")
        with self.assertLogs("timelapse", "ERROR"):
            order, error = self.run_daily(camera_day=boom)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("maintenance", order)

    def test_a_backfill_failure_is_logged_and_never_changes_the_outcome(self):
        with mock.patch.object(bt, "backfill_sidecars", side_effect=RuntimeError("disk gone /secret")), \
                mock.patch.object(bt, "sweep_orphan_sidecars", return_value=0) as sweep, \
                self.assertLogs("timelapse", "ERROR"):
            bt.nightly_maintenance(self.cfg)                       # does not raise
        self.assertEqual(sweep.call_count, 1, "the sweep still ran after the backfill failed")

    def test_maintenance_backfills_and_sweeps(self):
        keep = self.video("front", "daily", "2026-12-01", sidecars=(".jpg",))
        orphan = self.root / "videos" / "front" / "daily" / "2026-11-01.jpg"
        orphan.write_bytes(JPEG)
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.nightly_maintenance(self.cfg)
        self.assertEqual(rec.outputs(), ["2026-12-01.sprite.jpg.part"])
        self.assertFalse(orphan.exists())
        self.assertTrue(keep.exists())


# ---------------------------------------------- deletion and the orphan sweep

class Deletion(Base):
    ALL = (".jpg", ".sprite.jpg", ".frames.json")

    def test_the_delete_route_removes_the_video_and_every_sidecar(self):
        v = self.video("front", "daily", "2026-12-01", sidecars=self.ALL)
        keep = self.video("front", "daily", "2026-12-02", sidecars=self.ALL)
        for f in [v] + common.sidecar_paths(v):
            self.assertTrue(f.exists(), f.name)
        res = self.client().delete("/api/videos/front/daily/2026-12-01.mp4")
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        for f in [v] + common.sidecar_paths(v):
            self.assertFalse(f.exists(), f.name)
        for f in [keep] + common.sidecar_paths(keep):
            self.assertTrue(f.exists(), "a neighbour's files are untouched: " + f.name)

    def test_a_failed_delete_says_nothing_about_the_cause(self):
        self.video("front", "daily", "2026-12-01", sidecars=self.ALL)
        with mock.patch.object(webapp, "remove_video_files", side_effect=OSError("denied /srv/secret/path")):
            with self.assertLogs("reolapse.web", "ERROR"):
                res = self.client().delete("/api/videos/front/daily/2026-12-01.mp4")
        self.assertEqual(res.status_code, 500)
        self.assertNotIn("secret", res.get_data(as_text=True))

    def test_every_retention_path_removes_the_sidecars(self):
        old_day = (dt.date.today() - dt.timedelta(days=40)).isoformat()
        new_day = dt.date.today().isoformat()
        old_year = str(dt.date.today().year - 5)
        self.cfg["daily_video"]["retention_days"] = 10
        self.cfg["yearly"]["retention_years"] = 1
        self.cfg["events_video"] = {"retention_days": 10}
        made = {
            "daily": self.video("front", "daily", old_day, sidecars=self.ALL),
            "yearly": self.video("front", "yearly", old_year, sidecars=self.ALL),
            "events": self.video("front", "events", f"{old_day}_storm", sidecars=self.ALL),
        }
        fresh = self.video("front", "daily", new_day, sidecars=self.ALL)
        for name, path in made.items():
            for f in [path] + common.sidecar_paths(path):
                self.assertTrue(f.exists(), name + " " + f.name)          # precondition
        bt.prune_daily_videos(self.cfg, "front")
        bt.prune_yearly_videos(self.cfg, "front")
        bt.prune_event_videos(self.cfg)
        for name, path in made.items():
            for f in [path] + common.sidecar_paths(path):
                self.assertFalse(f.exists(), name + " " + f.name)
        for f in [fresh] + common.sidecar_paths(fresh):
            self.assertTrue(f.exists(), f.name)

    def test_the_orphan_sweep_removes_only_sidecars_without_a_video(self):
        kept = self.video("front", "daily", "2026-12-01", sidecars=self.ALL)
        d = kept.parent
        orphans = [d / "2026-11-01.jpg", d / "2026-11-01.sprite.jpg", d / "2026-11-01.frames.json",
                   self.root / "videos" / "back" / "yearly" / "2020.jpg"]
        (self.root / "videos" / "back" / "yearly").mkdir(parents=True)
        for o in orphans:
            o.write_bytes(b"x")
            self.assertTrue(o.exists(), o.name)                              # precondition
        stranger = d / "notes.txt"
        stranger.write_text("keep")
        self.assertEqual(common.sweep_orphan_sidecars(self.cfg), 4)
        for o in orphans:
            self.assertFalse(o.exists(), o.name)
        for f in [kept] + common.sidecar_paths(kept) + [stranger]:
            self.assertTrue(f.exists(), f.name)
        self.assertEqual(common.sweep_orphan_sidecars(self.cfg), 0)

    def test_stale_sidecar_temp_files_are_cleaned_like_a_video_part(self):
        d = self.root / "videos" / "front" / "daily"
        d.mkdir(parents=True)
        part = d / "2026-12-01.jpg.part"
        part.write_bytes(b"x")
        old = 1_000_000_000
        os.utime(part, (old, old))
        removed, _ = bt.cleanup_stale_build_files(self.cfg)
        self.assertEqual(removed, 1)
        self.assertFalse(part.exists())


# --------------------------------------------------------- the served files

class ServedSidecars(Base):
    def setUp(self):
        super().setUp()
        self.v = self.video("front", "daily", "2026-12-01", sidecars=(".jpg", ".sprite.jpg", ".frames.json"))
        common.sidecar_path(self.v, ".jpg").write_bytes(JPEG + b"POSTER")
        common.sidecar_path(self.v, ".frames.json").write_text('{"v":1,"times":[1]}')
        (self.root / "videos" / "front" / "daily" / "stray.png").write_bytes(b"png")
        (self.root / "videos" / "front" / "daily" / "2026-12-01.mp4.part").write_bytes(b"part")
        (self.root / "secret.jpg").write_bytes(b"outside")
        self.c = self.client()

    def test_the_three_sidecars_are_served(self):
        res = self.c.get("/videos/front/daily/2026-12-01.jpg")
        self.assertEqual((res.status_code, res.mimetype), (200, "image/jpeg"))
        self.assertTrue(res.data.endswith(b"POSTER"))
        self.assertEqual(self.c.get("/videos/front/daily/2026-12-01.sprite.jpg").status_code, 200)
        res = self.c.get("/videos/front/daily/2026-12-01.frames.json")
        self.assertEqual((res.status_code, res.mimetype), (200, "application/json"))
        self.assertEqual(self.c.get("/videos/front/daily/2026-12-01.mp4").status_code, 200)

    def test_nothing_else_is_served(self):
        for name in ("stray.png", "2026-12-01.mp4.part", "2026-12-01.txt", "2026-12-01.sprite.png",
                     "2026-12-01.jpg.part", "2026-12-01.json", ".jpg", ".sprite.jpg"):
            self.assertEqual(self.c.get(f"/videos/front/daily/{name}").status_code, 404, name)

    def test_a_sidecar_without_its_video_is_not_served(self):
        orphan = self.root / "videos" / "front" / "daily" / "2026-11-30.jpg"
        orphan.write_bytes(JPEG)
        self.assertTrue(orphan.exists())
        self.assertEqual(self.c.get("/videos/front/daily/2026-11-30.jpg").status_code, 404)

    def test_traversal_and_unknown_parts_are_refused(self):
        for url in ("/videos/front/daily/..%2F..%2F..%2Fsecret.jpg",
                    "/videos/front/daily/%2e%2e%2f%2e%2e%2f%2e%2e%2fsecret.jpg",
                    "/videos/front/daily/../../../secret.jpg",
                    "/videos/front/other/2026-12-01.jpg",
                    "/videos/..%2Ffront/daily/2026-12-01.jpg",
                    "/videos/fr ont/daily/2026-12-01.jpg",
                    "/videos/back/daily/2026-12-01.jpg"):
            self.assertEqual(self.c.get(url).status_code, 404, url)

    def test_a_symlinked_sidecar_is_not_followed(self):
        link = common.sidecar_path(self.v, ".sprite.jpg")
        link.unlink()
        try:
            link.symlink_to(self.root / "secret.jpg")
        except OSError:
            self.skipTest("symlinks unavailable")
        self.assertEqual(self.c.get("/videos/front/daily/2026-12-01.sprite.jpg").status_code, 404)


# ------------------------------------------------------------- /api/videos

LEGACY_KEYS = {"camera", "type", "label", "url", "size_mb", "duration_s", "built_at"}


class VideosApi(Base):
    def setUp(self):
        super().setUp()
        self.today = dt.date.today()
        # front: 3 daily in Nov, 2 in Oct, an event clip in Nov, a 2026 yearly. back: 1 daily Nov.
        for d in ("2026-11-03", "2026-11-04", "2026-11-05"):
            self.video("front", "daily", d, sidecars=(".jpg",) if d == "2026-11-04" else ())
        for d in ("2026-10-30", "2026-10-31"):
            self.video("front", "daily", d)
        self.video("back", "daily", "2026-11-04")
        self.video("front", "events", "2026-11-04_storm", sidecars=(".jpg", ".sprite.jpg"))
        self.video("front", "events", "2026-11-05_snow-2")
        self.video("front", "yearly", "2026")
        self.video("back", "yearly", "2025")
        (self.root / "events.jsonl").write_text("\n".join(json.dumps(e) for e in [
            {"date": "2026-11-04", "tag": "storm", "camera": "front", "video": "front/events/2026-11-04_storm.mp4",
             "start": "17:35", "end": "17:45", "frames": 40},
            {"date": "2026-11-05", "tag": "snow", "camera": "front", "video": "front/events/2026-11-05_snow-2.mp4",
             "start": "08:00", "end": "08:20", "frames": 60}]) + "\n")
        self.c = self.client()

    def get(self, query=""):
        res = self.c.get("/api/videos" + ("?" + query if query else ""))
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    def labels(self, data, key="items"):
        return [(v["camera"], v["type"], v["label"]) for v in data[key]]

    def test_without_query_parameters_the_full_legacy_response_is_unchanged(self):
        data = self.get()
        self.assertEqual(set(data), {"cameras", "videos", "warnings", "version", "autoplay"})
        self.assertEqual(data["cameras"], ["back", "front"])
        self.assertEqual(len(data["videos"]), 10)
        self.assertNotIn("total", data)
        for v in data["videos"]:
            self.assertTrue(LEGACY_KEYS <= set(v), v)
        # Sorted exactly as before: (camera, type, label) descending.
        order = [(v["camera"], v["type"], v["label"]) for v in data["videos"]]
        self.assertEqual(order, sorted(order, reverse=True))
        # The sidecar URLs appear only for files that exist.
        by = {(v["camera"], v["type"], v["label"]): v for v in data["videos"]}
        self.assertEqual(by[("front", "daily", "2026-11-04")]["poster"], "/videos/front/daily/2026-11-04.jpg")
        self.assertNotIn("sprite", by[("front", "daily", "2026-11-04")])
        self.assertNotIn("poster", by[("front", "daily", "2026-11-03")])
        self.assertEqual(by[("front", "events", "2026-11-04_storm")]["sprite"],
                         "/videos/front/events/2026-11-04_storm.sprite.jpg")

    def test_paged_answer_shape_and_newest_first_order(self):
        data = self.get("type=all&page=1&per=48")
        self.assertEqual((data["total"], data["page"], data["pages"], data["per"]), (8, 1, 1, 48))
        self.assertEqual(self.labels(data), [
            ("front", "events", "2026-11-05_snow-2"), ("front", "daily", "2026-11-05"),
            ("front", "events", "2026-11-04_storm"), ("front", "daily", "2026-11-04"),
            ("back", "daily", "2026-11-04"), ("front", "daily", "2026-11-03"),
            ("front", "daily", "2026-10-31"), ("front", "daily", "2026-10-30")])
        # In "all" mode yearly videos are their own strip, not part of the paging,
        # and only the newest year is in it ("2026 so far"); 2025 is under Yearly.
        self.assertEqual(self.labels(data, "yearly"), [("front", "yearly", "2026")])
        self.assertNotIn(("back", "yearly", "2025"), self.labels(data))
        self.assertEqual(set(data["facets"]), {"months", "years", "cameras", "tags"})

    def test_filters_type_camera_tag(self):
        self.assertEqual(self.get("type=daily&per=24")["total"], 6)
        self.assertEqual(self.get("type=daily&camera=back")["total"], 1)
        self.assertEqual(self.get("type=events")["total"], 2)
        data = self.get("tag=storm")
        self.assertEqual(self.labels(data), [("front", "events", "2026-11-04_storm")])
        self.assertEqual(data["yearly"], [], "a tag filter excludes yearly videos")
        data = self.get("type=yearly")
        self.assertEqual(self.labels(data), [("front", "yearly", "2026"), ("back", "yearly", "2025")])
        self.assertEqual(data["yearly"], [])

    def test_when_month_and_whole_year(self):
        data = self.get("when=2026-10")
        self.assertEqual(self.labels(data), [("front", "daily", "2026-10-31"), ("front", "daily", "2026-10-30")])
        self.assertEqual(data["yearly"], [], "a month excludes yearly videos")
        data = self.get("when=2025")
        self.assertEqual(data["total"], 0)
        self.assertEqual(self.labels(data, "yearly"), [("back", "yearly", "2025")])
        data = self.get("when=2026")
        self.assertEqual(data["total"], 8)
        self.assertEqual(self.labels(data, "yearly"), [("front", "yearly", "2026")])
        self.assertEqual(self.get("when=garbage")["total"], 8, "an invalid `when` is `newest`, not an error")

    def test_facets_count_what_matches_the_other_filters(self):
        data = self.get("type=daily&camera=front")
        months = {m["ym"]: m["count"] for m in data["facets"]["months"]}
        self.assertEqual(months, {"2026-11": 3, "2026-10": 2})
        # Choosing a month does not shrink its own list of months.
        again = self.get("type=daily&camera=front&when=2026-10")
        self.assertEqual({m["ym"] for m in again["facets"]["months"]}, {"2026-11", "2026-10"})
        self.assertEqual(data["facets"]["cameras"], ["back", "front"])
        self.assertEqual(self.get()["videos"][0]["camera"], "front")        # legacy untouched
        facets = self.get("type=all")["facets"]
        self.assertEqual(facets["tags"], ["snow", "storm"])
        years = {y["year"]: y["count"] for y in facets["years"]}
        self.assertEqual(years, {"2026": 9, "2025": 1})                      # yearly videos count in their year
        self.assertEqual([m["ym"] for m in facets["months"]], ["2026-11", "2026-10"])    # newest first

    def test_paging_edges(self):
        for n in range(1, 29):
            self.video("front", "daily", f"2026-09-{n:02d}")
        first = self.get("type=daily&camera=front&per=24&page=1")
        self.assertEqual((first["total"], first["pages"], len(first["items"])), (33, 2, 24))
        last = self.get("type=daily&camera=front&per=24&page=2")
        self.assertEqual((last["page"], len(last["items"])), (2, 9))
        self.assertEqual(last["items"][-1]["label"], "2026-09-01")
        past = self.get("type=daily&camera=front&per=24&page=99")
        self.assertEqual(past["page"], 2, "a page past the end is clamped, not an empty page")
        self.assertEqual(len(past["items"]), 9)
        self.assertEqual(self.get("type=daily&page=0")["page"], 1)
        self.assertEqual(self.get("type=daily&page=abc")["page"], 1)
        self.assertEqual(self.get("per=7")["per"], 48, "only 24/48/96")
        self.assertEqual(self.get("per=96")["per"], 96)
        nothing = self.get("type=daily&camera=nobody")
        self.assertEqual((nothing["total"], nothing["page"], nothing["pages"], nothing["items"]), (0, 1, 1, []))

    def test_a_bad_type_is_a_400_with_a_fixed_message(self):
        res = self.c.get("/api/videos?type=../../etc")
        self.assertEqual(res.status_code, 400)
        self.assertNotIn("etc", res.get_data(as_text=True))

    def test_event_cards_carry_what_events_jsonl_recorded_and_days_carry_their_spans(self):
        data = self.get("type=events")
        storm = next(v for v in data["items"] if v["label"] == "2026-11-04_storm")
        self.assertEqual(storm["event"], {"tag": "storm", "start": "17:35", "end": "17:45", "frames": 40})
        self.assertEqual(storm["tag"], "storm")
        snow = next(v for v in data["items"] if v["label"] == "2026-11-05_snow-2")
        self.assertEqual(snow["tag"], "snow")
        day = next(v for v in self.get("type=daily&camera=front")["items"] if v["label"] == "2026-11-04")
        self.assertEqual(day["spans"], [{"tag": "storm", "start": "17:35", "end": "17:45"}])
        quiet = next(v for v in self.get("type=daily&camera=front")["items"] if v["label"] == "2026-11-03")
        self.assertNotIn("spans", quiet)

    def test_a_yearly_item_reports_the_days_it_has_frames_for(self):
        d = self.root / "yearly_frames" / "front" / "2026"
        d.mkdir(parents=True)
        for name in ("01-01_120000.jpg", "01-01_130000.jpg", "01-02_120000.jpg", "01-03.jpg", "x.txt"):
            (d / name).write_bytes(JPEG)
        data = self.get("type=yearly&camera=front")
        self.assertEqual(data["items"][0]["days_archived"], 3)

    def test_failed_builds_with_no_video_come_back_as_cards(self):
        # Another build of the same day, later, succeeded for front only.
        common.record_build_history(self.cfg, "daily", "2026-11-06", ["front", "back"], False, 5, "cameras_failed",
                                    now=dt.datetime(2026, 11, 7, 0, 10))
        common.record_build_history(self.cfg, "daily", "2026-11-05", ["front"], False, 5, "failed",
                                    now=dt.datetime(2026, 11, 6, 0, 10))
        common.record_build_history(self.cfg, "daily", "2026-11-03", ["front"], True, 5, None,
                                    now=dt.datetime(2026, 11, 4, 0, 10))
        failed = self.get("type=all")["failed"]
        keys = sorted((c["camera"], c["label"]) for c in failed)
        # 11-06 has no video for either camera; 11-05 failed for front but front's video exists now.
        self.assertEqual(keys, [("back", "2026-11-06"), ("front", "2026-11-06")])
        card = next(c for c in failed if c["camera"] == "front")
        self.assertEqual((card["type"], card["kind"], card["date"]), ("daily", "daily", "2026-11-06"))
        self.assertEqual(card["reason"], common.BUILD_REASONS["cameras_failed"])
        self.assertEqual(self.get("camera=back")["failed"][0]["camera"], "back")
        self.assertEqual([c["camera"] for c in self.get("camera=back")["failed"]], ["back"])
        self.assertEqual(self.get("tag=storm")["failed"], [])
        self.assertEqual(self.get("when=2026-10")["failed"], [])
        self.assertEqual(self.get("type=yearly")["failed"], [])

    def test_the_gallery_route_never_returns_exception_text(self):
        for query in ("?type=all", ""):
            with mock.patch.object(webapp, "scan_videos", side_effect=OSError("/srv/secret/dir unreadable")), \
                    self.assertLogs("reolapse.web", "ERROR"):
                res = self.c.get("/api/videos" + query)
            self.assertEqual(res.status_code, 500, query)
            self.assertNotIn("secret", res.get_data(as_text=True))


# ------------------------------------------------------------- source-level

class SourceChecks(unittest.TestCase):
    def setUp(self):
        self.js = (ROOT / "webapp/static/js/app.js").read_text(encoding="utf-8")
        self.model = (ROOT / "webapp/static/js/model.js").read_text(encoding="utf-8")

    def test_the_old_list_and_inline_player_views_are_gone(self):
        for gone in ("function renderList", "function makeVidItem", "function play(", "groupByYearMonth(list)",
                     "lastVideoView", "mountCameraPicker", "wantExplicit"):
            self.assertNotIn(gone, self.js, gone)

    def test_the_only_daily_yearly_events_view_code_left_is_the_redirect(self):
        self.assertIn("legacyVideosHash", self.js)
        self.assertRegex(self.model, r"#\(daily\|yearly\|events\)\$")
        for old in ('state.type === "daily"', 'state.type === "yearly"', 'state.type === "events"'):
            self.assertNotIn(old, self.js, old)

    def test_the_config_page_no_longer_has_the_autoplay_checkbox_but_keeps_the_setting(self):
        self.assertNotIn('checkboxField("webapp.autoplay"', self.js)
        self.assertIn("webapp_autoplay", (ROOT / "common.py").read_text(encoding="utf-8"))
        self.assertIn("autoplay", (ROOT / "config.example.yaml").read_text(encoding="utf-8"))

    def test_dynamic_styles_are_set_through_the_cssom_only(self):
        gallery = self.js[self.js.index("const G = {"):self.js.index("// What deleting each video type")]
        for line in gallery.splitlines():
            if "style" in line and not line.strip().startswith("//"):
                self.assertRegex(line, r"\.style\.\w+\s*=|\.style\.transformOrigin", line)
        self.assertNotRegex(gallery, r"setAttribute\(\"style\"|\.cssText|innerHTML")


# ------------------------------------------------------------- real ffmpeg

@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class RealFfmpeg(Base):
    def make_frames(self, count, size="320x180"):
        d = self.tmp / "frames"
        d.mkdir(exist_ok=True)
        for i in range(count):
            seconds = 8 * 3600 + i * 60
            name = f"{seconds // 3600:02d}{seconds % 3600 // 60:02d}00.jpg"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                            "-i", f"testsrc=size={size}:rate=1", "-frames:v", "1", "-vf",
                            f"hue=h={i * 20}", str(d / name)], check=True)
        return sorted(d.glob("*.jpg"))

    def image_size(self, path):
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height", "-of", "csv=p=0", str(path)],
                             check=True, capture_output=True, text=True).stdout.strip()
        return tuple(int(x) for x in out.split(","))

    def test_a_real_build_writes_poster_sprite_and_a_frames_file_that_matches_the_video(self):
        frames = self.make_frames(24)
        out = self.root / "videos" / "front" / "daily" / "2026-12-01.mp4"
        bt.build_video(frames, out, fps=12, crf=30, deflicker_size=0, preset="ultrafast",
                       frame_clock={"date": "2026-12-01", "tz": None})
        self.assertTrue(out.is_file())
        poster = out.with_name("2026-12-01.jpg")
        sprite = out.with_name("2026-12-01.sprite.jpg")
        for f in (poster, sprite):
            self.assertTrue(f.is_file(), f.name)
            self.assertEqual(f.read_bytes()[:3], b"\xff\xd8\xff", f.name + " is a JPEG")
        self.assertEqual(self.image_size(poster)[0], 640)
        w, h = self.image_size(sprite)
        self.assertEqual(w, 12 * 240, "12 frames, 240 px each, in one row")
        self.assertEqual(h, 136, "scale=240:-2 keeps the 16:9 shape, rounded to an even height")
        data = json.loads(out.with_name("2026-12-01.frames.json").read_text())
        self.assertEqual(len(data["times"]), common.probe_frame_count(out), "one time per encoded frame")
        self.assertEqual(data["times"][:2], [8 * 3600, 8 * 3600 + 60])

    def test_thumbs_backfill_on_a_real_video_is_idempotent(self):
        frames = self.make_frames(12)
        out = self.root / "videos" / "front" / "daily" / "2026-12-01.mp4"
        bt.build_video(frames, out, fps=12, crf=30, deflicker_size=0, preset="ultrafast")
        for f in common.sidecar_paths(out):     # as if built before sidecars existed
            f.unlink(missing_ok=True)
        self.assertGreater(common.mp4_duration_seconds(out) or 0, 0, "a real, readable mp4")
        self.assertEqual(bt.backfill_sidecars(self.cfg), (1, 2))
        poster = out.with_name("2026-12-01.jpg")
        stamp = poster.stat().st_mtime_ns
        self.assertEqual(bt.backfill_sidecars(self.cfg), (0, 0))
        self.assertEqual(poster.stat().st_mtime_ns, stamp)


# ------------------------------------------- G13: sprite detail setting and redo

OLD_SPRITE = b"\xff\xd8\xff\xe0OLD"


def sprite_calls(rec):
    return [c for c, _ in rec.calls if "sprite.jpg" in c[-1]]


class SpriteDetailSetting(Base):
    def test_the_setting_defaults_to_fast_and_unknown_values_fall_back_with_one_warning(self):
        warned = []
        self.assertEqual(common.sprite_detail({"storage": {}}, warn=warned.append), "fast")
        self.assertEqual(common.sprite_detail({}, warn=warned.append), "fast")
        self.assertEqual(common.sprite_detail({"storage": {"sprite_detail": "exact"}}), "exact")
        self.assertEqual(warned, [], "missing is not a warning")
        for bad in ("balanced", "", "EXACT", 3, True, ["exact"]):
            warned = []
            self.assertEqual(common.sprite_detail({"storage": {"sprite_detail": bad}},
                                                  warn=warned.append), "fast", bad)
            self.assertEqual(len(warned), 1, bad)

    def test_validation_accepts_fast_exact_and_missing_and_rejects_the_rest(self):
        def problems(**storage):
            cfg = {"storage": dict({"root": "./data"}, **storage),
                   "cameras": [{"name": "front", "host": "192.168.1.20", "channel": 0,
                                "username": "admin", "password": "x"}],
                   "capture": {"interval_seconds": 60}}
            return [p for p in webapp.validate_config(cfg) if "sprite_detail" in p]
        self.assertEqual(problems(), [])
        self.assertEqual(problems(sprite_detail="fast"), [])
        self.assertEqual(problems(sprite_detail="exact"), [])
        for bad in ("balanced", "", "Exact", 1, True, ["fast"]):
            self.assertTrue(problems(sprite_detail=bad), bad)

    def test_exact_decodes_every_frame_with_no_keyframe_probe_and_no_skip_frame(self):
        video = self.video("front", "daily", "2026-12-01", seconds=20.0)
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            self.assertTrue(bt.make_sprite(video, "exact"))
        calls = sprite_calls(rec)
        self.assertEqual(len(calls), 1, "the sprite call was REACHED, once")
        self.assertNotIn("-skip_frame", calls[0])
        self.assertEqual(rec.probes, [], "no keyframe count for an exact sprite")
        self.assertIn("tile=12x1", calls[0][calls[0].index("-vf") + 1])

    def test_fast_keeps_todays_behaviour_probe_then_keyframes_only(self):
        video = self.video("front", "daily", "2026-12-01", seconds=20.0)
        for argument in ("fast", None):
            rec = Recorder()
            with mock.patch.object(bt.subprocess, "run", rec):
                self.assertTrue(bt.make_sprite(video) if argument is None else bt.make_sprite(video, argument))
            self.assertEqual(len(rec.probes), 1, argument)
            calls = sprite_calls(rec)
            self.assertEqual(len(calls), 1, argument)
            self.assertEqual(calls[0][calls[0].index("-skip_frame") + 1], "nokey")

    def test_exact_does_not_change_the_poster(self):
        video = self.video("front", "daily", "2026-12-01", seconds=20.0)
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.finish_sidecars(video, [], None, "exact")
        poster = [c for c, _ in rec.calls if c[-1].endswith("2026-12-01.jpg.part")]
        self.assertEqual(len(poster), 1)
        self.assertIn("-skip_frame", poster[0], "the poster is still keyframes-first")
        self.assertNotIn("-skip_frame", sprite_calls(rec)[0])

    def test_backfill_uses_the_configured_detail(self):
        self.video("front", "daily", "2026-12-01", seconds=20.0)
        self.cfg["storage"]["sprite_detail"] = "exact"
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.backfill_sidecars(self.cfg)
        calls = sprite_calls(rec)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("-skip_frame", calls[0])
        self.assertEqual(rec.probes, [])

    def test_build_video_hands_the_detail_to_its_sidecar_step(self):
        frames = [self.tmp / "a.jpg", self.tmp / "b.jpg"]
        for f in frames:
            f.write_bytes(JPEG)
        out = self.root / "videos" / "front" / "daily" / "2026-12-01.mp4"
        for detail in ("exact", "fast"):
            with mock.patch.object(bt, "run_ffmpeg", fake_encode), \
                    mock.patch.object(bt, "probe_frame_count", lambda p: 2), \
                    mock.patch.object(bt, "finish_sidecars") as finish:
                bt.build_video(frames, out, fps=30, crf=20, deflicker_size=0, sprite_detail=detail)
            self.assertEqual(finish.call_count, 1, detail)
            self.assertEqual(finish.call_args.args[3], detail)

    def test_the_daily_event_and_yearly_callers_pass_the_setting_to_build_video(self):
        self.cfg["storage"]["sprite_detail"] = "exact"
        self.cfg["yearly"] = {"fps": 10, "crf": 30, "min_days_before_render": 0}
        self.cfg["daily_video"] = {"fps": 10, "crf": 30}
        frames = [self.tmp / "080000.jpg", self.tmp / "080100.jpg", self.tmp / "080200.jpg"]
        for f in frames:
            f.write_bytes(JPEG)
        date = dt.date(2026, 12, 1)
        seen = {}

        def spy(kind):
            def build(frames_, out, **kw):
                seen[kind] = kw.get("sprite_detail")
            return build

        cam = self.cfg["cameras"][0]
        with mock.patch.object(bt, "build_video", spy("daily")), \
                mock.patch.object(bt, "day_frames", return_value=frames), \
                mock.patch.object(bt, "usable_frames", side_effect=lambda f, _l: f), \
                mock.patch.object(bt, "daily_exclusion_tags", return_value=[]), \
                mock.patch.object(bt, "archive_yearly_frames"), \
                mock.patch.object(bt.events, "resolve_timezone", return_value=None):
            bt.build_camera_day(self.cfg, cam, date, None)
        with mock.patch.object(bt, "build_video", spy("events")), \
                mock.patch.object(bt, "day_frames", return_value=frames), \
                mock.patch.object(bt.events, "effective_tags", return_value=["storm"]), \
                mock.patch.object(bt, "tag_spans", return_value=[(dt.datetime(2026, 12, 1, 8, 0),
                                                                  dt.datetime(2026, 12, 1, 8, 2))]), \
                mock.patch.object(bt.events, "resolve_timezone", return_value=None), \
                mock.patch.object(bt, "season_metadata", return_value=None):
            bt.build_event_videos(self.cfg, date)
        archived = self.root / "yearly_frames" / "front" / "2026"
        archived.mkdir(parents=True)
        for name in ("12-01_080000.jpg", "12-01_080100.jpg", "12-01_080200.jpg"):
            (archived / name).write_bytes(JPEG)
        with mock.patch.object(bt, "build_video", spy("yearly")), \
                mock.patch.object(bt, "usable_frames", side_effect=lambda f, _l: f), \
                mock.patch.object(bt, "prune_yearly_videos"):
            bt.build_camera_year(self.cfg, cam, 2026, Namespace(force=True))
        self.assertEqual(seen, {"daily": "exact", "events": "exact", "yearly": "exact"},
                         "each caller REACHED build_video and passed the setting")


class SpriteRedo(Base):
    def made(self, camera="front", vtype="daily", label="2026-12-01", seconds=20.0):
        video = self.video(camera, vtype, label, seconds=seconds, sidecars=(".jpg",))
        sprite = common.sidecar_path(video, ".sprite.jpg")
        sprite.write_bytes(OLD_SPRITE)
        return video, sprite

    def test_redo_remakes_existing_sprites_and_leaves_the_posters_alone(self):
        v1, s1 = self.made("front", "daily", "2026-12-01")
        v2, s2 = self.made("back", "events", "2026-12-01_storm")
        poster_bytes = {v: common.sidecar_path(v, ".jpg").read_bytes() for v in (v1, v2)}
        self.assertEqual((s1.read_bytes(), s2.read_bytes()), (OLD_SPRITE, OLD_SPRITE), "they existed first")
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            self.assertEqual(bt.redo_sprites(self.cfg), (2, 2, 0))
        self.assertEqual(len(rec.calls), 2, "two sprites, nothing else was started")
        self.assertTrue(all("sprite.jpg" in c[-1] for c, _ in rec.calls), "no poster call")
        for s in (s1, s2):
            self.assertEqual(s.read_bytes(), JPEG, "content changed")
        for v in (v1, v2):
            self.assertEqual(common.sidecar_path(v, ".jpg").read_bytes(), poster_bytes[v])
            self.assertFalse(common.sidecar_path(v, ".frames.json").exists())
            self.assertFalse(common.sidecar_path(v, ".sprite.jpg.part").exists())

    def test_redo_also_makes_a_missing_poster_and_keeps_existing_ones(self):
        # Seen on the VM: a first "Redo previews now" made 311 sprites and 0 posters.
        kept, _ = self.made("front", "daily", "2026-12-01")
        bare = self.video("back", "daily", "2026-12-01")              # no sidecars at all
        bare_poster = common.sidecar_path(bare, ".jpg")
        self.assertFalse(bare_poster.exists())                         # precondition
        kept_bytes = common.sidecar_path(kept, ".jpg").read_bytes()
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            self.assertEqual(bt.redo_sprites(self.cfg), (2, 2, 0))
        self.assertEqual(bare_poster.read_bytes(), JPEG, "the missing poster was made")
        self.assertEqual(common.sidecar_path(kept, ".jpg").read_bytes(), kept_bytes, "kept")
        posters = [c for c, _ in rec.calls if c[-1].endswith(".jpg.part") and "sprite" not in c[-1]]
        self.assertEqual([Path(c[-1]).parent.parent.name for c in posters], ["back"], "only the missing one")

    def test_redo_uses_the_configured_detail(self):
        self.made()
        for detail, expect_skip in (("exact", False), ("fast", True)):
            self.cfg["storage"]["sprite_detail"] = detail
            rec = Recorder()
            with mock.patch.object(bt.subprocess, "run", rec):
                bt.redo_sprites(self.cfg)
            self.assertEqual(len(sprite_calls(rec)), 1, detail)
            self.assertEqual("-skip_frame" in sprite_calls(rec)[0], expect_skip, detail)

    def test_a_failing_ffmpeg_keeps_the_old_sprite(self):
        _, sprite = self.made()
        rec = Recorder(fail=True)
        with mock.patch.object(bt.subprocess, "run", rec), self.assertLogs("timelapse", "WARNING"):
            self.assertEqual(bt.redo_sprites(self.cfg), (1, 0, 1))
        self.assertGreaterEqual(len(rec.calls), 1, "ffmpeg was reached")
        self.assertEqual(sprite.read_bytes(), OLD_SPRITE)
        self.assertEqual([f.name for f in sprite.parent.glob("*.part")], [])

    def test_one_camera_only(self):
        _, front = self.made("front")
        _, back = self.made("back")
        with mock.patch.object(bt.subprocess, "run", Recorder()):
            self.assertEqual(bt.redo_sprites(self.cfg, "back"), (1, 1, 0))
        self.assertEqual((front.read_bytes(), back.read_bytes()), (OLD_SPRITE, JPEG))

    def test_thumbs_redo_runs_the_redo_and_plain_thumbs_does_not(self):
        _, sprite = self.made()
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.cmd_thumbs(self.cfg, Namespace(camera=None, redo=False))
        self.assertEqual(rec.calls, [], "plain thumbs with everything present starts nothing")
        self.assertEqual(sprite.read_bytes(), OLD_SPRITE)
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.cmd_thumbs(self.cfg, Namespace(camera=None, redo=True))
        self.assertEqual(len(rec.calls), 1)
        self.assertEqual(sprite.read_bytes(), JPEG)

    def test_the_redo_flag_parses_and_shows_in_the_lock_description(self):
        seen = []

        @contextlib.contextmanager
        def lock(cfg, command, wait_seconds=None, poll_seconds=0):
            seen.append(command)
            yield

        with mock.patch.object(sys, "argv", ["bt", "thumbs", "--redo", "--camera", "front"]), \
                mock.patch.object(bt, "require_ffmpeg"), \
                mock.patch.object(bt, "load_config", return_value=self.cfg), \
                mock.patch.object(bt, "build_lock", lock), \
                mock.patch.object(bt, "cleanup_stale_build_files"), \
                mock.patch.object(bt, "cmd_thumbs") as thumbs:
            bt.main()
        args = thumbs.call_args.args[1]
        self.assertTrue(args.redo)
        self.assertEqual(args.camera, "front")
        self.assertEqual(seen, ["thumbs --redo --camera front"], "it ran under the build lock")

    def test_a_redo_shows_progress_in_the_status_file_and_writes_no_history_line(self):
        self.made("front", "daily", "2026-12-01")
        self.made("front", "daily", "2026-12-02")
        status_path = common.build_status_path(self.cfg)
        snapshots = []

        class Spy(Recorder):
            def __call__(self, cmd, **kw):
                snapshots.append(json.loads(status_path.read_text()))
                return super().__call__(cmd, **kw)

        with mock.patch.object(bt.subprocess, "run", Spy()):
            bt.cmd_thumbs(self.cfg, Namespace(camera=None, redo=True))
        seen = list(dict.fromkeys((s["state"], s["kind"], s["detail"]) for s in snapshots))
        self.assertEqual(seen, [("running", "thumbs", "1 of 2 · front"), ("running", "thumbs", "2 of 2 · front")],
                         "the file said running with the position while ffmpeg was working")
        self.assertEqual(json.loads(status_path.read_text())["state"], "idle")
        self.assertFalse(common.build_history_path(self.cfg).exists(), "thumbs is not a video build")

    def test_a_successful_redo_does_not_hide_an_earlier_failed_build_but_a_failed_redo_reports_itself(self):
        status_path = common.build_status_path(self.cfg)
        failed_last = {"kind": "daily", "label": "2026-12-01", "ok": False, "seconds": 5,
                       "finished_at": "2026-12-02 03:00:00"}
        status_path.write_text(json.dumps({"state": "idle", "last": failed_last}))
        with mock.patch.object(bt.subprocess, "run", Recorder()):
            bt.cmd_thumbs(self.cfg, Namespace(camera=None, redo=True))
        self.assertEqual(json.loads(status_path.read_text())["last"], failed_last)
        with mock.patch.object(bt, "redo_sprites", side_effect=RuntimeError("boom")), \
                self.assertRaises(RuntimeError):
            bt.cmd_thumbs(self.cfg, Namespace(camera=None, redo=True))
        last = json.loads(status_path.read_text())["last"]
        self.assertEqual((last["kind"], last["ok"]), ("thumbs", False))
        self.assertFalse(common.build_history_path(self.cfg).exists(), "still no history line")


class QueuedSpriteRedo(Base):
    def made(self):
        video = self.video("front", "daily", "2026-12-01", sidecars=(".jpg",))
        sprite = common.sidecar_path(video, ".sprite.jpg")
        sprite.write_bytes(OLD_SPRITE)
        return sprite

    def queue(self, camera=None):
        common.write_sprite_redo_request(self.cfg, camera)
        return common.sprite_redo_request_path(self.cfg)

    def test_the_request_file_is_small_json_written_through_a_tmp_file(self):
        path = self.queue()
        data = json.loads(path.read_text())
        self.assertEqual((data["v"], data["camera"]), (1, None))
        self.assertTrue(dt.datetime.fromisoformat(data["requested_at"]))
        self.assertEqual(path.name, "sprite_redo.request")
        self.assertEqual([f.name for f in self.root.glob("*.tmp")], [])

    def test_nightly_with_a_request_runs_the_redo_and_removes_the_file(self):
        sprite = self.made()
        path = self.queue()
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.nightly_maintenance(self.cfg)
        self.assertEqual(len(rec.calls), 1, "the redo was REACHED")
        self.assertEqual(sprite.read_bytes(), JPEG)
        self.assertFalse(path.exists())

    def test_the_normal_backfill_runs_first(self):
        order = []
        self.queue()
        with mock.patch.object(bt, "backfill_sidecars", side_effect=lambda *a, **k: order.append("backfill") or (0, 0)), \
                mock.patch.object(bt, "redo_sprites", side_effect=lambda *a, **k: order.append("redo") or (0, 0, 0)), \
                mock.patch.object(bt, "sweep_orphan_sidecars", return_value=0):
            bt.nightly_maintenance(self.cfg)
        self.assertEqual(order, ["backfill", "redo"])

    def test_a_redo_failure_keeps_the_request_and_never_raises(self):
        path = self.queue()
        with mock.patch.object(bt, "redo_sprites", side_effect=RuntimeError("disk gone")) as redo, \
                mock.patch.object(bt, "sweep_orphan_sidecars", return_value=0) as sweep, \
                self.assertLogs("timelapse", "ERROR"):
            bt.nightly_maintenance(self.cfg)
        self.assertEqual(redo.call_count, 1, "the redo was reached")
        self.assertTrue(path.exists(), "a crash leaves the request for the next night")
        self.assertEqual(sweep.call_count, 1, "the rest of the maintenance still ran")

    def test_no_request_means_no_redo(self):
        sprite = self.made()
        rec = Recorder()
        with mock.patch.object(bt.subprocess, "run", rec):
            bt.nightly_maintenance(self.cfg)
        self.assertEqual(rec.calls, [])
        self.assertEqual(sprite.read_bytes(), OLD_SPRITE)

    def test_a_request_naming_one_camera_redoes_only_that_camera(self):
        self.made()
        other = self.video("back", "daily", "2026-12-01", sidecars=(".jpg",))
        other_sprite = common.sidecar_path(other, ".sprite.jpg")
        other_sprite.write_bytes(OLD_SPRITE)
        path = self.queue("back")
        with mock.patch.object(bt.subprocess, "run", Recorder()):
            bt.nightly_maintenance(self.cfg)
        self.assertEqual(other_sprite.read_bytes(), JPEG)
        self.assertEqual(common.sidecar_path(self.root / "videos/front/daily/2026-12-01.mp4",
                                             ".sprite.jpg").read_bytes(), OLD_SPRITE)
        self.assertFalse(path.exists())

    def test_one_unreadable_video_does_not_keep_the_request_alive_forever(self):
        self.made()
        self.video("back", "daily", "2026-12-01", sidecars=(".jpg", ".sprite.jpg"))  # nothing to backfill
        path = self.queue()
        done = []

        def sprite(video, detail):          # front remakes, back cannot be read
            done.append(video.parent.parent.name)
            return video.parent.parent.name == "front"
        with mock.patch.object(bt, "make_sprite", side_effect=sprite):
            bt.nightly_maintenance(self.cfg)
        self.assertEqual(sorted(done), ["back", "front"], "both were tried")
        self.assertFalse(path.exists(), "one video failing does not keep the request alive")
        self.assertIs(json.loads(common.build_status_path(self.cfg).read_text())["last"].get("ok", True), True)

    def test_a_redo_that_remakes_nothing_fails_and_keeps_the_request(self):
        # Every video failing is systematic (ffmpeg missing or broken), not one bad file.
        self.made()
        path = self.queue()
        with mock.patch.object(bt.subprocess, "run", Recorder(fail=True)), \
                self.assertLogs("timelapse", "WARNING"):
            bt.nightly_maintenance(self.cfg)
        self.assertTrue(path.exists(), "kept for the next night")
        last = json.loads(common.build_status_path(self.cfg).read_text())["last"]
        self.assertEqual((last["kind"], last["ok"]), ("thumbs", False), "the header shows the failure")
        self.assertFalse(common.read_build_history(self.cfg), "still never a history line")

    def test_the_cli_redo_exits_non_zero_when_nothing_was_remade(self):
        self.made()
        args = mock.Mock(redo=True, camera=None)
        with mock.patch.object(bt.subprocess, "run", Recorder(fail=True)), \
                self.assertLogs("timelapse", "WARNING"), self.assertRaises(SystemExit) as stop:
            bt.cmd_thumbs(self.cfg, args)
        self.assertEqual(stop.exception.code, 1)


class SpriteRedoWeb(Base):
    def setUp(self):
        super().setUp()
        self.cfg["webapp"] = {}

    def locked_client(self):
        cfg = cfg_for(self.root, cameras=("front", "back"),
                      webapp={"config_passcode_hash": webapp.hash_passcode("1234")})
        return self.client(cfg)

    def test_build_thumbs_redo_spawns_the_redo_command(self):
        with mock.patch.object(webapp.subprocess, "Popen") as popen:
            res = self.client().post("/api/build", json={"kind": "thumbs", "redo": True})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        argv = popen.call_args.args[0]
        self.assertIsInstance(argv, list, "an argument list, never a shell string")
        self.assertEqual(argv[1], str(webapp.APP_ROOT / "build_timelapse.py"))
        self.assertEqual(argv[2:4], ["thumbs", "--redo"])
        self.assertNotIn("--wait", argv)
        self.assertIs(popen.call_args.kwargs.get("shell"), None)
        self.assertEqual(res.get_json()["kind"], "thumbs")

    def test_build_thumbs_redo_with_a_camera(self):
        with mock.patch.object(webapp.subprocess, "Popen") as popen:
            res = self.client().post("/api/build", json={"kind": "thumbs", "redo": True, "camera": "back"})
        self.assertEqual(res.status_code, 200)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[argv.index("--camera") + 1], "back")
        with mock.patch.object(webapp.subprocess, "Popen") as popen:
            res = self.client().post("/api/build", json={"kind": "thumbs", "redo": True, "camera": "nope"})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(popen.call_count, 0)

    def test_build_thumbs_without_redo_is_refused(self):
        with mock.patch.object(webapp.subprocess, "Popen") as popen:
            res = self.client().post("/api/build", json={"kind": "thumbs"})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(popen.call_count, 0)

    def test_build_thumbs_needs_the_config_login(self):
        with mock.patch.object(webapp.subprocess, "Popen") as popen:
            res = self.locked_client().post("/api/build", json={"kind": "thumbs", "redo": True})
        self.assertEqual(res.status_code, 401)
        self.assertEqual(popen.call_count, 0)

    def test_build_thumbs_is_a_409_while_a_build_runs(self):
        running = {"state": "running", "kind": "daily", "label": "x"}
        with mock.patch.object(webapp.subprocess, "Popen") as popen, \
                mock.patch.object(webapp, "read_build_status", return_value=running):
            res = self.client().post("/api/build", json={"kind": "thumbs", "redo": True})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(popen.call_count, 0)

    def test_a_thumbs_launch_never_writes_a_history_line(self):
        with mock.patch.object(webapp.subprocess, "Popen"):
            self.client().post("/api/build", json={"kind": "thumbs", "redo": True})
        self.assertFalse(common.build_history_path(self.cfg).exists())

    def test_a_launch_failure_returns_a_fixed_message_without_the_exception_text(self):
        for body in ({"kind": "thumbs", "redo": True}, {"kind": "daily", "date": "2020-01-02"}):
            with mock.patch.object(webapp.subprocess, "Popen",
                                   side_effect=OSError("/srv/secret/venv/bin/python: denied")), \
                    self.assertLogs("reolapse.web", "ERROR"):
                res = self.client().post("/api/build", json=body)
            self.assertEqual(res.status_code, 500)
            text = res.get_data(as_text=True)
            self.assertNotIn("secret", text)
            self.assertNotIn("denied", text)
            self.assertIn("web service log", text)

    def test_queue_read_and_cancel_the_nightly_redo(self):
        client = self.client()
        path = common.sprite_redo_request_path(self.cfg)
        self.assertFalse(path.exists())
        res = client.post("/api/sprite-redo", json={})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertTrue(body["queued"])
        self.assertTrue(body["requested_at"])
        self.assertTrue(path.is_file())
        self.assertEqual(json.loads(path.read_text())["v"], 1)
        self.assertEqual([f.name for f in self.root.glob("*.tmp")], [])
        res = client.delete("/api/sprite-redo")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.get_json()["queued"])
        self.assertFalse(path.exists())
        self.assertEqual(client.delete("/api/sprite-redo").status_code, 200, "cancelling twice is fine")

    def test_the_config_data_carries_the_queued_state(self):
        cfg_path = self.tmp / "config.yaml"
        cfg_path.write_text("cameras: []\nstorage:\n  root: ./data\n", encoding="utf-8")
        client = webapp.create_app(self.cfg, cfg_path).test_client()
        self.assertEqual(client.get("/api/config").get_json()["sprite_redo"], {"queued": False})
        client.post("/api/sprite-redo", json={})
        queued = client.get("/api/config").get_json()["sprite_redo"]
        self.assertTrue(queued["queued"])
        self.assertTrue(queued["requested_at"])

    def test_a_camera_can_be_named_and_an_unknown_one_is_refused(self):
        client = self.client()
        self.assertEqual(client.post("/api/sprite-redo", json={"camera": "ghost"}).status_code, 400)
        self.assertFalse(common.sprite_redo_request_path(self.cfg).exists())
        self.assertEqual(client.post("/api/sprite-redo", json={"camera": "back"}).status_code, 200)
        self.assertEqual(json.loads(common.sprite_redo_request_path(self.cfg).read_text())["camera"], "back")

    def test_both_write_routes_need_the_config_login(self):
        client = self.locked_client()
        self.assertEqual(client.post("/api/sprite-redo", json={}).status_code, 401)
        self.assertFalse(common.sprite_redo_request_path(self.cfg).exists())
        common.write_sprite_redo_request(self.cfg)
        self.assertEqual(client.delete("/api/sprite-redo").status_code, 401)
        self.assertTrue(common.sprite_redo_request_path(self.cfg).exists(), "nothing was cancelled")

    def test_failures_return_a_fixed_message_without_exception_text(self):
        client = self.client()
        secret = OSError("/srv/secret/data: disk on fire")
        with mock.patch.object(webapp, "write_sprite_redo_request", side_effect=secret), \
                self.assertLogs("reolapse.web", "ERROR"):
            res = client.post("/api/sprite-redo", json={})
        self.assertEqual(res.status_code, 500)
        self.assertNotIn("secret", res.get_data(as_text=True))
        self.assertNotIn("fire", res.get_data(as_text=True))
        with mock.patch.object(webapp, "clear_sprite_redo_request", side_effect=secret), \
                self.assertLogs("reolapse.web", "ERROR"):
            res = client.delete("/api/sprite-redo")
        self.assertEqual(res.status_code, 500)
        self.assertNotIn("secret", res.get_data(as_text=True))
        self.assertNotIn("fire", res.get_data(as_text=True))



class BuildStatusStartedAt(Base):
    def test_started_at_is_when_the_build_started_not_the_last_heartbeat(self):
        # Seen on the VM: started_at moved 12:04 -> 12:06 during one redo (MQTT publishes it).
        start = dt.datetime(2026, 12, 7, 12, 4, 0).timestamp()
        clock = [start]
        path = common.build_status_path(self.cfg)
        with mock.patch.object(bt.time, "time", lambda: clock[0]):
            with bt.build_status(self.cfg, "thumbs", "all cameras", history=False) as beat:
                first = json.loads(path.read_text())
                clock[0] = start + 150                      # two and a half minutes later
                beat("141 of 311 · front-yard")
                later = json.loads(path.read_text())
        self.assertEqual(later["heartbeat_epoch"], start + 150, "the heartbeat itself did move")
        self.assertEqual(first["started_at"], "2026-12-07 12:04:00")
        self.assertEqual(later["started_at"], "2026-12-07 12:04:00")

if __name__ == "__main__":
    unittest.main()
