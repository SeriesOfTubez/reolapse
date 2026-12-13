"""Tests for RL-46: builds that survive frames of more than one resolution (#73).

Stdlib unittest. The pure-Python parts run everywhere; the regression for #73
drives a real ffmpeg and is skipped when ffmpeg/ffprobe are absent.

    python -m unittest discover -s tests -v
"""

import datetime as dt
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import build_timelapse as bt  # noqa: E402
import common  # noqa: E402
from test_rl24_dashboard import cfg_for, make_mp4  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
J_64x48 = (FIX / "frame_64x48.jpg").read_bytes()
J_96x72 = (FIX / "frame_96x72.jpg").read_bytes()
J_36x64 = (FIX / "frame_36x64.jpg").read_bytes()
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def progressive(data):
    """The same JPEG with its SOF0 marker rewritten to SOF2 (progressive). The
    scan data is not a real progressive stream; the header reader never looks
    at it, which is exactly what this fixture is for."""
    i = data.index(b"\xff\xc0")
    return data[:i] + b"\xff\xc2" + data[i + 2:]


def jpeg_with_padding(pad):
    """Baseline JPEG with `pad` bytes of COM segments in front of the frame header."""
    sof = J_64x48.index(b"\xff\xc0")
    segments, left = b"", pad
    while left > 0:
        n = min(left, 60000)
        segments += b"\xff\xfe" + (n + 2).to_bytes(2, "big") + b"x" * n
        left -= n
    return J_64x48[:sof] + segments + J_64x48[sof:]


class JpegSize(unittest.TestCase):
    def test_baseline_and_progressive_fixtures(self):
        self.assertEqual(common.jpeg_size(FIX / "frame_64x48.jpg"), (64, 48))
        self.assertEqual(common.jpeg_size(FIX / "frame_96x72.jpg"), (96, 72))
        self.assertEqual(common.jpeg_size(FIX / "frame_36x64.jpg"), (36, 64))
        self.assertEqual(common.jpeg_size(progressive(J_64x48)), (64, 48))
        self.assertEqual(common.jpeg_size(str(FIX / "frame_64x48.jpg")), (64, 48))

    def test_bytes_and_path_agree(self):
        self.assertEqual(common.jpeg_size(J_96x72), (96, 72))

    def test_unparseable_input_is_none(self):
        self.assertIsNone(common.jpeg_size(b""))
        self.assertIsNone(common.jpeg_size(b"\xff\xd8"))
        self.assertIsNone(common.jpeg_size(b"not a jpeg at all"))
        self.assertIsNone(common.jpeg_size(b'{"error": "login failed"}'))
        self.assertIsNone(common.jpeg_size(J_64x48[:30]), "cut off before the frame header")
        self.assertIsNone(common.jpeg_size(b"\xff\xd8\xff\xda\x00\x02"), "scan data and no frame header")
        self.assertIsNone(common.jpeg_size(J_64x48.replace(b"\x00\x30\x00\x40", b"\x00\x00\x00\x00", 1)),
                          "a zero width/height is not a size")

    def test_missing_and_empty_files_are_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.jpg"
            empty.write_bytes(b"")
            self.assertIsNone(common.jpeg_size(empty))
            self.assertIsNone(common.jpeg_size(Path(tmp) / "missing.jpg"))

    def test_the_read_is_capped(self):
        # A header that starts after the cap is not found, however valid it is:
        # proof that a corrupt file cannot make the check read a whole image.
        far = jpeg_with_padding(common.JPEG_SIZE_READ_CAP + 100)
        self.assertIsNone(common.jpeg_size(far))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "far.jpg"
            path.write_bytes(far)
            self.assertIsNone(common.jpeg_size(path))
        # Control: the same file with less padding (still past the first small
        # read, so the second read of the path version is exercised) is found.
        near = jpeg_with_padding(20000)
        self.assertEqual(common.jpeg_size(near), (64, 48))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "near.jpg"
            path.write_bytes(near)
            self.assertEqual(common.jpeg_size(path), (64, 48))

    def test_path_reads_at_most_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "big.jpg"
            path.write_bytes(jpeg_with_padding(200000))
            asked = []
            real_open = open

            def spy_open(file, *a, **kw):
                f = real_open(file, *a, **kw)
                if str(file) == str(path):
                    inner = f.read

                    def read(n=-1):
                        asked.append(n)
                        return inner(n)
                    f.read = read
                return f
            with mock.patch("builtins.open", spy_open):
                self.assertIsNone(common.jpeg_size(path))
            self.assertTrue(asked, "the file was read")
            self.assertLessEqual(sum(asked), common.JPEG_SIZE_READ_CAP)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "data"
        self.root.mkdir()
        self.cfg = cfg_for(self.root)
        self.cfg["daily_video"] = {"fps": 10, "crf": 30}
        self.cfg["yearly"] = {"fps": 10, "crf": 30, "min_days_before_render": 0}
        self.date = dt.date(2026, 12, 1)

    def day_dir(self, camera="front"):
        d = self.root / "snapshots" / camera / self.date.isoformat()
        d.mkdir(parents=True, exist_ok=True)
        return d

    def put(self, count, data, start=0, directory=None):
        d = directory or self.day_dir()
        out = []
        for i in range(start, start + count):
            p = d / f"{8 + i // 3600:02d}{(i // 60) % 60:02d}{i % 60:02d}.jpg"
            p.write_bytes(data)
            out.append(p)
        return out


class SplitByResolution(Base):
    def test_the_modal_size_is_the_target_and_order_is_kept(self):
        a = self.put(3, J_64x48, start=0)
        b = self.put(1, J_96x72, start=3)
        c = self.put(2, J_64x48, start=4)
        target, matching, mismatched = bt.split_by_resolution(a + b + c)
        self.assertEqual(target, (64, 48))
        self.assertEqual(matching, a + c)
        self.assertEqual(mismatched, b)

    def test_a_tie_goes_to_the_larger_area(self):
        small = self.put(2, J_64x48, start=0)
        big = self.put(2, J_96x72, start=2)
        target, matching, mismatched = bt.split_by_resolution(small + big)
        self.assertEqual(target, (96, 72))
        self.assertEqual((matching, mismatched), (big, small))
        # Control: the order of the input does not decide it.
        self.assertEqual(bt.split_by_resolution(big + small)[0], (96, 72))

    def test_an_unreadable_frame_is_removed_by_usable_frames_first(self):
        good = self.put(2, J_64x48, start=0)
        bad = self.put(1, b"\xff\xd8\xff\xe0JFIF", start=2)       # a JPEG magic and nothing else
        empty = self.put(1, b"", start=3)
        self.assertFalse(bt.usable_frame(bad[0]), "magic alone is no longer enough")
        with self.assertLogs("timelapse", "WARNING") as logs:
            kept = bt.usable_frames(good + bad + empty, "front 2026-12-01")
        self.assertEqual(kept, good)
        self.assertIn("unreadable or not a JPEG", logs.output[0])
        self.assertEqual(bt.split_by_resolution(kept)[0], (64, 48))

    def test_no_frames(self):
        self.assertEqual(bt.split_by_resolution([]), (None, [], []))


class DailyPolicy(Base):
    """build_camera_day with build_video and the archive mocked: what each frame
    list and target size is handed on."""

    def run_day(self, max_mismatched=None):
        if max_mismatched is not None:
            self.cfg["daily_video"]["max_mismatched_frames"] = max_mismatched
        seen = {}

        def build(frames, out, **kw):
            seen["built"] = list(frames)
            seen["target"] = kw.get("target_size")

        def archive(cfg, cam, date, frames):
            seen["archived"] = list(frames)

        with mock.patch.object(bt, "build_video", build), \
                mock.patch.object(bt, "archive_yearly_frames", archive), \
                mock.patch.object(bt.events, "resolve_timezone", return_value=None), \
                mock.patch.object(bt, "daily_exclusion_tags", return_value=[]):
            with self.assertLogs("timelapse", "WARNING") as logs:
                bt.build_camera_day(self.cfg, self.cfg["cameras"][0], self.date, None)
        seen["logs"] = logs.output
        return seen

    def test_few_mismatched_frames_are_skipped_and_not_archived(self):
        good = self.put(10, J_64x48, start=0)
        odd = self.put(2, J_96x72, start=10)
        seen = self.run_day()
        self.assertEqual(seen["built"], good)
        self.assertEqual(seen["target"], (64, 48))
        self.assertEqual(seen["archived"], good, "a skipped frame must not reach the yearly archive")
        self.assertTrue(set(odd).isdisjoint(seen["archived"]))
        self.assertTrue(any("skipping 2 frame(s) at 96x72 (the day is 64x48)" in line
                            for line in seen["logs"]), seen["logs"])

    def test_more_than_the_limit_is_resized_not_skipped(self):
        good = self.put(10, J_64x48, start=0)
        odd = self.put(4, J_96x72, start=10)
        seen = self.run_day(max_mismatched=3)
        self.assertEqual(seen["built"], good + odd)
        self.assertEqual(seen["target"], (64, 48))
        self.assertEqual(seen["archived"], good + odd, "resized-case frames are archived as they are")
        self.assertTrue(any("more than daily_video.max_mismatched_frames (3): resizing them to 64x48 "
                            "instead of skipping" in line for line in seen["logs"]), seen["logs"])

    def test_exactly_the_limit_still_skips(self):
        good = self.put(10, J_64x48, start=0)
        self.put(3, J_96x72, start=10)
        seen = self.run_day(max_mismatched=3)
        self.assertEqual(seen["built"], good)

    def test_zero_always_resizes(self):
        good = self.put(10, J_64x48, start=0)
        odd = self.put(1, J_96x72, start=10)
        seen = self.run_day(max_mismatched=0)
        self.assertEqual(seen["built"], good + odd)

    def test_a_day_of_one_size_passes_through_and_warns_of_nothing(self):
        good = self.put(5, J_64x48)
        seen = {}
        with mock.patch.object(bt, "build_video", lambda f, o, **kw: seen.update(frames=list(f), t=kw["target_size"])), \
                mock.patch.object(bt, "archive_yearly_frames"), \
                mock.patch.object(bt.events, "resolve_timezone", return_value=None), \
                mock.patch.object(bt, "daily_exclusion_tags", return_value=[]):
            with self.assertNoLogs("timelapse", "WARNING"):
                bt.build_camera_day(self.cfg, self.cfg["cameras"][0], self.date, None)
        self.assertEqual((seen["frames"], seen["t"]), (good, (64, 48)))


class EventsPath(Base):
    def test_events_filter_unreadable_frames_and_apply_the_same_policy(self):
        good = self.put(8, J_64x48, start=0)
        broken = self.put(1, b"\xff\xd8\xff\xe0JFIF", start=8)
        odd = self.put(1, J_96x72, start=9)
        seen = {}

        def build(frames, out, **kw):
            seen["frames"] = list(frames)
            seen["target"] = kw.get("target_size")
        start = dt.datetime(2026, 12, 1, 8, 0, 0)
        with mock.patch.object(bt, "build_video", build), \
                mock.patch.object(bt.events, "effective_tags", return_value=["storm"]), \
                mock.patch.object(bt, "tag_spans", return_value=[(start, start + dt.timedelta(seconds=9))]), \
                mock.patch.object(bt.events, "resolve_timezone", return_value=None), \
                mock.patch.object(bt, "season_metadata", return_value=None):
            with self.assertLogs("timelapse", "WARNING") as logs:
                bt.build_event_videos(self.cfg, self.date)
        # padded to min_frames from the day's remaining frames, but never the bad ones
        self.assertEqual(seen["frames"], good)
        self.assertEqual(seen["target"], (64, 48))
        self.assertNotIn(broken[0], seen["frames"])
        self.assertNotIn(odd[0], seen["frames"])
        text = "\n".join(logs.output)
        self.assertIn("unreadable or not a JPEG", text)
        self.assertIn("skipping 1 frame(s) at 96x72", text)


class YearlyPolicy(Base):
    def archive(self):
        d = self.root / "yearly_frames" / "front" / "2026"
        d.mkdir(parents=True)
        out = []
        for day in range(1, 6):
            p = d / f"12-{day:02d}_120000.jpg"
            p.write_bytes(J_96x72 if day == 3 else J_64x48)
            out.append(p)
        self.cfg["yearly"]["video_frames_per_day"] = 1
        return out

    def run_year(self, mode=None):
        if mode:
            self.cfg["yearly"]["mismatched_resolution"] = mode
        seen = {}
        with mock.patch.object(bt, "build_video",
                               lambda f, o, **kw: seen.update(frames=list(f), target=kw["target_size"])), \
                mock.patch.object(bt, "prune_yearly_videos"):
            with self.assertLogs("timelapse", "WARNING") as logs:
                bt.build_camera_year(self.cfg, self.cfg["cameras"][0], 2026, mock.Mock(force=True))
        seen["logs"] = "\n".join(logs.output)
        return seen

    def test_resize_is_the_default_and_keeps_every_frame(self):
        files = self.archive()
        seen = self.run_year()
        self.assertEqual(seen["frames"], files)
        self.assertEqual(seen["target"], (64, 48))
        self.assertIn("resizing 1 archived frame(s) at 96x72 to 64x48", seen["logs"])

    def test_drop_leaves_the_odd_frame_out_and_says_so(self):
        files = self.archive()
        seen = self.run_year("drop")
        self.assertEqual(seen["frames"], [f for f in files if "12-03" not in f.name])
        self.assertIn("dropping 1 archived frame(s) at 96x72", seen["logs"])


class PrescaleFilter(unittest.TestCase):
    def test_within_two_percent_stretches(self):
        self.assertEqual(bt.prescale_filter((3840, 2160), (3840, 2160)), "scale=3840:2160")
        # 1.5% off the target aspect: stretched
        self.assertEqual(bt.prescale_filter((1920, 1090), (1920, 1080)), "scale=1920:1080")

    def test_beyond_two_percent_letterboxes(self):
        vf = bt.prescale_filter((640, 480), (1920, 1080))
        self.assertIn("force_original_aspect_ratio=decrease", vf)
        self.assertIn("pad=1920:1080:(ow-iw)/2:(oh-ih)/2", vf)
        # 2.5% off: just past the threshold
        self.assertIn("pad=", bt.prescale_filter((1920, 1053), (1920, 1080)))


def fake_encode(cmd, total=None, progress=None, interval=5.0):
    make_mp4(cmd[-1], 8.0)


class Staging(Base):
    """build_video's staging, with ffmpeg replaced by recorders (the real thing
    is in RealFfmpeg below)."""

    def stage(self, frames, target, prescale):
        out = self.root / "videos" / "front" / "daily" / "2026-12-01.mp4"
        staged = {}

        def encode(cmd, total=None, progress=None, interval=5.0):
            tmpdir = Path(cmd[cmd.index("-i") + 1]).parent
            staged["files"] = sorted(p.name for p in tmpdir.iterdir())
            staged["sizes"] = [common.jpeg_size(p) for p in sorted(tmpdir.iterdir())]
            staged["total"] = total
            make_mp4(cmd[-1], 8.0)

        with mock.patch.object(bt, "run_ffmpeg", encode), \
                mock.patch.object(bt, "prescale_frame", prescale), \
                mock.patch.object(bt, "probe_frame_count", lambda p: staged["total"]), \
                mock.patch.object(bt, "finish_sidecars") as finish:
            bt.build_video(frames, out, fps=10, crf=30, deflicker_size=0, target_size=target)
        staged["sidecar_frames"] = list(finish.call_args.args[1])
        return staged

    def test_an_odd_frame_is_staged_as_a_prescaled_copy_of_exactly_target_size(self):
        good = self.put(2, J_64x48, start=0)
        odd = self.put(1, J_96x72, start=2)
        calls = []

        def prescale(src, dst, src_size, target):
            calls.append((src, src_size, target))
            Path(dst).write_bytes(J_64x48)          # stands in for the scaled copy
            return True
        staged = self.stage(good + odd, (64, 48), prescale)
        self.assertEqual(calls, [(odd[0], (96, 72), (64, 48))], "only the odd frame is scaled")
        self.assertEqual(staged["sizes"], [(64, 48)] * 3)
        self.assertEqual(staged["files"], ["000000.jpg", "000001.jpg", "000002.jpg"])
        self.assertEqual(odd[0].read_bytes(), J_96x72, "the original frame is untouched")
        self.assertEqual(staged["sidecar_frames"], good + odd)

    def test_a_failing_prescale_skips_that_frame_and_keeps_the_numbering_contiguous(self):
        good = self.put(2, J_64x48, start=0)
        odd = self.put(1, J_96x72, start=2)
        tail = self.put(1, J_64x48, start=3)
        with self.assertLogs("timelapse", "WARNING") as logs:
            staged = self.stage(good + odd + tail, (64, 48), lambda *a: False)
        self.assertEqual(staged["files"], ["000000.jpg", "000001.jpg", "000002.jpg"])
        self.assertEqual(staged["total"], 3)
        self.assertEqual(staged["sidecar_frames"], good + tail)
        self.assertIn("skipping 080002.jpg", "\n".join(logs.output))

    def test_without_a_target_size_nothing_is_scaled(self):
        good = self.put(2, J_64x48, start=0)
        odd = self.put(1, J_96x72, start=2)
        called = []
        staged = self.stage(good + odd, None, lambda *a: called.append(a) or True)
        self.assertEqual(called, [])
        self.assertEqual(staged["sizes"], [(64, 48), (64, 48), (96, 72)])


class PrescaleCommand(Base):
    def test_argv_and_failure_reporting(self):
        src = self.put(1, J_96x72)[0]
        dst = self.tmp / "out.jpg"
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            Path(cmd[-1]).write_bytes(J_64x48)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        with mock.patch.object(bt.subprocess, "run", run):
            self.assertTrue(bt.prescale_frame(src, dst, (96, 72), (64, 48)))
        argv = calls[0]
        self.assertEqual(argv[0], "ffmpeg")
        self.assertEqual(argv[argv.index("-i") + 1], str(src))
        self.assertEqual(argv[argv.index("-vf") + 1], "scale=64:48")
        self.assertEqual(argv[argv.index("-q:v") + 1], "2")
        self.assertEqual(argv[-1], str(dst))

        def boom(cmd, **kw):
            raise subprocess.CalledProcessError(1, cmd, stderr=b"Invalid data found")
        with mock.patch.object(bt.subprocess, "run", boom), \
                self.assertLogs("timelapse", "WARNING") as logs:
            self.assertFalse(bt.prescale_frame(src, self.tmp / "x.jpg", (96, 72), (64, 48)))
        self.assertIn("Invalid data found", logs.output[0])


class PostEncodeMessage(Base):
    def test_the_count_check_names_both_causes(self):
        frames = self.put(5, J_64x48)
        out = self.root / "videos" / "front" / "daily" / "x.mp4"
        with mock.patch.object(bt, "run_ffmpeg", fake_encode), \
                mock.patch.object(bt, "probe_frame_count", lambda p: 1):
            with self.assertRaises(RuntimeError) as ctx:
                bt.build_video(frames, out, fps=10, crf=30, deflicker_size=0, target_size=(64, 48))
        msg = str(ctx.exception)
        self.assertIn("encoded only 1 of 5 frames", msg)
        self.assertIn("ffmpeg stopped early or dropped frames (an unreadable frame, or the resolution "
                      "changed mid-sequence)", msg)
        self.assertFalse(out.exists())


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg and ffprobe")
class RealFfmpeg(Base):
    """The #73 regression and the pre-scale, against the real encoder."""

    def frames_with_odd(self, odd_count, total=300):
        frames = []
        d = self.day_dir()
        for i in range(total):
            odd = i in set(range(100, 100 + odd_count))
            p = d / f"{8 + i // 3600:02d}{(i // 60) % 60:02d}{i % 60:02d}.jpg"
            p.write_bytes(J_96x72 if odd else J_64x48)
            frames.append(p)
        return frames

    def build(self, frames, target):
        out = self.root / "videos" / "front" / "daily" / "2026-12-01.mp4"
        bt.build_video(frames, out, fps=30, crf=30, deflicker_size=10, preset="ultrafast",
                       target_size=target)
        return common.probe_frame_count(out)

    def test_skip_keeps_297_frames_and_resize_keeps_300(self):
        frames = self.frames_with_odd(3)
        # Precondition: this input really is mixed, and it is what #73 broke.
        self.assertEqual(len({common.jpeg_size(f) for f in frames}), 2)
        target, matching, mismatched = bt.split_by_resolution(frames)
        self.assertEqual((len(matching), len(mismatched)), (297, 3))
        self.assertEqual(self.build(matching, target), 297)
        self.assertEqual(self.build(frames, target), 300)

    def test_without_the_fix_the_same_input_loses_frames(self):
        """Control: handing ffmpeg the mixed sequence untouched (no target size)
        is the failure #73 reports, so the two results above mean something."""
        frames = self.frames_with_odd(3)
        out = self.root / "videos" / "front" / "daily" / "control.mp4"
        with self.assertRaises(RuntimeError):
            bt.build_video(frames, out, fps=30, crf=30, deflicker_size=10, preset="ultrafast")

    def test_prescale_makes_exact_size_and_pads_only_beyond_the_threshold(self):
        src = self.put(1, J_36x64)[0]                       # portrait into a landscape target
        dst = self.tmp / "padded.jpg"
        self.assertTrue(bt.prescale_frame(src, dst, (36, 64), (64, 48)))
        self.assertEqual(common.jpeg_size(dst), (64, 48))
        # Letterboxed: the left edge column is black (pad), the middle is not.
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(dst), "-vf", "format=gray",
                              "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
        self.assertEqual(len(raw), 64 * 48)
        left = [raw[y * 64] for y in range(48)]
        centre = [raw[y * 64 + 32] for y in range(48)]
        self.assertLess(max(left), 40, "the pad bar is black")
        self.assertGreater(max(centre), 60, "the picture is not")
        near = self.put(1, J_96x72, start=1)[0]             # same aspect as 64x48 -> stretch
        dst2 = self.tmp / "stretched.jpg"
        self.assertTrue(bt.prescale_frame(near, dst2, (96, 72), (64, 48)))
        raw2 = subprocess.run(["ffmpeg", "-v", "error", "-i", str(dst2), "-vf", "format=gray",
                               "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
        self.assertGreater(max(raw2[y * 64] for y in range(48)), 20, "no bar at the edge when stretched")


if __name__ == "__main__":
    unittest.main()
