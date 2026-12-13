"""Tests for RL-45: hardware (VAAPI) encoding and the build queue.

Stdlib unittest. Every ffmpeg call is mocked at the subprocess boundary and the
tests assert the ARGV, so nothing here needs a GPU. (The real-hardware check is
the reviewer's, on a machine with one.)

    python -m unittest discover -s tests -v
"""

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import build_timelapse as bt  # noqa: E402
import capture  # noqa: E402
import common  # noqa: E402
import config_validation  # noqa: E402
import scheduler  # noqa: E402
from webapp import app as webapp  # noqa: E402
from test_rl24_dashboard import cfg_for, make_mp4  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
J_64x48 = (FIX / "frame_64x48.jpg").read_bytes()
NODE = "/dev/dri/renderD128"
ENCODER_LIST = " V....D h264_vaapi           H.264/AVC (VAAPI) (codec h264)\n V....D libx264 x\n"


def vaapi(mode="qvbr"):
    return bt.VideoEncoder("h264_vaapi", NODE, mode)


class Settings(unittest.TestCase):
    def test_defaults_and_fallbacks(self):
        self.assertEqual(common.video_encoder({}), "auto")
        self.assertEqual(common.video_encoder({"daily_video": {"encoder": "software"}}), "software")
        self.assertEqual(common.vaapi_device({}), NODE)
        with self.assertLogs("t", "WARNING") as logs:
            log = __import__("logging").getLogger("t")
            self.assertEqual(common.video_encoder({"daily_video": {"encoder": "gpu"}}, warn=log.warning), "auto")
            self.assertEqual(common.vaapi_device({"daily_video": {"vaapi_device": "/etc/passwd"}},
                                                 warn=log.warning), NODE)
        self.assertEqual(len(logs.output), 2)

    def test_the_device_must_be_one_node_under_dev_dri(self):
        for good in ("/dev/dri/renderD128", "/dev/dri/renderD129", "/dev/dri/card0"):
            self.assertTrue(common.vaapi_device_valid(good), good)
        for bad in ("/dev/dri/", "/dev/dri/../sda", "/dev/sda", "dev/dri/renderD128", "/dev/dri/a b",
                    "/dev/dri/a/b", "", None, 5, "/dev/dri/renderD128\n-i"):
            self.assertFalse(common.vaapi_device_valid(bad), repr(bad))

    def test_validation_messages_name_the_key_and_the_choices(self):
        def problems(**dv):
            cfg = {"cameras": [], "capture": {}, "storage": {}, "daily_video": dv, "yearly": {}}
            return config_validation.validate_config(cfg)
        self.assertEqual(problems(encoder="auto", vaapi_device=NODE), [])
        [p] = problems(encoder="nvidia")
        self.assertIn("daily_video.encoder", p)
        self.assertIn("auto, software", p)
        [p] = problems(vaapi_device="/dev/sda")
        self.assertIn("daily_video.vaapi_device", p)
        self.assertIn("/dev/dri/", p)


class FakeFfmpeg:
    """subprocess.run for the probe: scripted per rate-control mode."""

    def __init__(self, qvbr=True, vbr=True, listing=ENCODER_LIST, stderr=b""):
        self.qvbr, self.vbr, self.listing, self.stderr = qvbr, vbr, listing, stderr
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if "-encoders" in cmd:
            return subprocess.CompletedProcess(cmd, 0, self.listing, "")
        mode = cmd[cmd.index("-rc_mode") + 1]
        if (mode == "QVBR" and self.qvbr) or (mode == "VBR" and self.vbr):
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        raise subprocess.CalledProcessError(1, cmd, stderr=self.stderr)

    @property
    def probes(self):
        return [c for c in self.calls if "-rc_mode" in c]


class Probe(unittest.TestCase):
    def setUp(self):
        bt.reset_encoder_state()
        self.addCleanup(bt.reset_encoder_state)

    def probe(self, fake, exists=True, access=True, container=False):
        env = {"REOLAPSE_CONTAINER": "1"} if container else {}
        with mock.patch.object(bt.os.path, "exists", return_value=exists), \
                mock.patch.object(bt.os, "access", return_value=access), \
                mock.patch.object(bt.subprocess, "run", fake), \
                mock.patch.dict(os.environ, env):
            if not container:
                os.environ.pop("REOLAPSE_CONTAINER", None)
            return bt.vaapi_probe(NODE)

    def test_a_missing_node(self):
        fake = FakeFfmpeg()
        self.assertEqual(self.probe(fake, exists=False), (None, "missing device"))
        self.assertEqual(fake.calls, [], "ffmpeg is not even started")

    def test_a_node_without_read_write_permission(self):
        fake = FakeFfmpeg()
        self.assertEqual(self.probe(fake, access=False), (None, "permission denied"))
        self.assertEqual(fake.calls, [])

    def test_ffmpeg_without_the_encoder(self):
        fake = FakeFfmpeg(listing=" V....D libx264 only\n")
        self.assertEqual(self.probe(fake), (None, "no h264_vaapi in ffmpeg"))
        self.assertEqual(fake.probes, [], "no test encode when the encoder is not there")

    def test_qvbr_works(self):
        fake = FakeFfmpeg()
        self.assertEqual(self.probe(fake), ("qvbr", None))
        self.assertEqual(len(fake.probes), 1, "QVBR is tried first and VBR is never needed")
        argv = fake.probes[0]
        self.assertEqual(argv[argv.index("-vaapi_device") + 1], NODE)
        self.assertIn("testsrc2=s=256x144:r=10", argv)
        self.assertEqual(argv[argv.index("-frames:v") + 1], "10")
        self.assertEqual(argv[-3:], ["-f", "null", "-"])
        self.assertLess(argv.index("-vaapi_device"), argv.index("-i"))

    def test_only_vbr_works(self):
        fake = FakeFfmpeg(qvbr=False)
        self.assertEqual(self.probe(fake), ("vbr", None))
        self.assertEqual([c[c.index("-rc_mode") + 1] for c in fake.probes], ["QVBR", "VBR"])

    def test_neither_works(self):
        fake = FakeFfmpeg(qvbr=False, vbr=False)
        self.assertEqual(self.probe(fake), (None, "probe encode failed"))
        self.assertEqual(len(fake.probes), 2)

    def test_a_missing_driver_is_named_differently_in_the_container(self):
        stderr = b"[AVHWDeviceContext] Failed to initialise VAAPI connection: -1 (unknown libva error)."
        native = self.probe(FakeFfmpeg(qvbr=False, vbr=False, stderr=stderr))
        bt.reset_encoder_state()
        container = self.probe(FakeFfmpeg(qvbr=False, vbr=False, stderr=stderr), container=True)
        self.assertEqual(container, (None, "no driver for this GPU (the image ships Intel's driver only)"))
        self.assertIn("no VA driver for this GPU", native[1])

    def test_the_result_is_cached_for_the_process(self):
        fake = FakeFfmpeg()
        self.probe(fake)
        n = len(fake.calls)
        self.assertGreater(n, 0)
        again = self.probe(fake, exists=False)          # would say "missing device" if it re-probed
        self.assertEqual(again, ("qvbr", None))
        self.assertEqual(len(fake.calls), n, "one probe per process")
        self.assertEqual(bt.vaapi_capability(NODE), "qvbr")


class ChoosingTheEncoder(unittest.TestCase):
    def setUp(self):
        bt.reset_encoder_state()
        self.addCleanup(bt.reset_encoder_state)
        self.cfg = {"daily_video": {}}

    def test_software_never_probes(self):
        self.cfg["daily_video"]["encoder"] = "software"
        with mock.patch.object(bt, "vaapi_probe") as probe, \
                mock.patch.object(bt.subprocess, "run") as run, \
                self.assertLogs("timelapse", "INFO") as logs:
            enc = bt.encoder_for(self.cfg)
        self.assertEqual(enc.name, "libx264")
        probe.assert_not_called()
        run.assert_not_called()
        self.assertIn("encoder: libx264 (daily_video.encoder is software)", logs.output[0])

    def test_auto_with_a_working_gpu_logs_one_line_per_process(self):
        with mock.patch.object(bt, "vaapi_probe", return_value=("qvbr", None)) as probe, \
                self.assertLogs("timelapse", "INFO") as logs:
            first = bt.encoder_for(self.cfg)
            second = bt.encoder_for(self.cfg)
        self.assertEqual((first.name, first.mode, first.device), ("h264_vaapi", "qvbr", NODE))
        self.assertEqual(second.name, "h264_vaapi")
        self.assertEqual(logs.output, ["INFO:timelapse:encoder: h264_vaapi (QVBR) on /dev/dri/renderD128"])
        self.assertEqual(probe.call_count, 2, "called per use, cached inside vaapi_probe")

    def test_auto_without_a_gpu_says_why_and_uses_libx264(self):
        with mock.patch.object(bt, "vaapi_probe", return_value=(None, "missing device")), \
                self.assertLogs("timelapse", "INFO") as logs:
            enc = bt.encoder_for(self.cfg)
        self.assertEqual(enc.name, "libx264")
        self.assertEqual(logs.output, ["INFO:timelapse:encoder: libx264 (VAAPI unavailable: missing device)"])

    def test_the_configured_device_is_the_one_probed(self):
        self.cfg["daily_video"]["vaapi_device"] = "/dev/dri/renderD129"
        with mock.patch.object(bt, "vaapi_probe", return_value=("vbr", None)) as probe:
            enc = bt.encoder_for(self.cfg)
        probe.assert_called_once_with("/dev/dri/renderD129")
        self.assertEqual((enc.device, enc.mode), ("/dev/dri/renderD129", "vbr"))


class Argv(unittest.TestCase):
    def cmd(self, encoder, size=(3840, 1440), crf=20, cap=30, max_height=0, deflicker=10, metadata=None):
        return bt.encode_command(Path("/tmp/w"), Path("/tmp/out.mp4.part"), encoder, size=size, fps=30,
                                 crf=crf, deflicker_size=deflicker, max_height=max_height,
                                 max_bitrate_mbps=cap, metadata=metadata, preset="slow")

    def after(self, cmd, flag):
        return cmd[cmd.index(flag) + 1]

    def test_qvbr_capped(self):
        c = self.cmd(vaapi("qvbr"))
        self.assertEqual(c[c.index("-c:v"):c.index("-movflags")],
                         ["-c:v", "h264_vaapi", "-rc_mode", "QVBR", "-global_quality", "20",
                          "-b:v", "30M", "-maxrate", "30M", "-bufsize", "60M"])
        self.assertEqual(self.after(c, "-vf"), "scale=3840:1440,deflicker=mode=pm:size=10,format=nv12,hwupload")

    def test_vbr_capped(self):
        c = self.cmd(vaapi("vbr"), cap=12)
        self.assertEqual(c[c.index("-c:v"):c.index("-movflags")],
                         ["-c:v", "h264_vaapi", "-rc_mode", "VBR", "-b:v", "12M",
                          "-maxrate", "12M", "-bufsize", "24M"])
        self.assertNotIn("-global_quality", c)

    def test_uncapped_is_cqp_with_the_crf_as_qp(self):
        for mode in ("qvbr", "vbr"):
            c = self.cmd(vaapi(mode), crf=23, cap=0)
            self.assertEqual(c[c.index("-c:v"):c.index("-movflags")],
                             ["-c:v", "h264_vaapi", "-rc_mode", "CQP", "-qp", "23"], mode)
            self.assertNotIn("-maxrate", c)

    def test_software_is_unchanged(self):
        c = self.cmd(bt.SOFTWARE_ENCODER, cap=30)
        self.assertEqual(c[c.index("-c:v"):c.index("-movflags")],
                         ["-c:v", "libx264", "-preset", "slow", "-crf", "20", "-maxrate", "30M", "-bufsize", "60M"])
        self.assertEqual(self.after(c, "-vf"), "scale=3840:1440,deflicker=mode=pm:size=10,format=yuv420p")
        self.assertNotIn("-vaapi_device", c)
        self.assertNotIn("hwupload", " ".join(c))
        c = self.cmd(bt.SOFTWARE_ENCODER, cap=0)
        self.assertNotIn("-maxrate", c)

    def test_vaapi_device_comes_before_the_input_and_there_is_no_preset(self):
        c = self.cmd(vaapi("qvbr"))
        self.assertEqual(self.after(c, "-vaapi_device"), NODE)
        self.assertLess(c.index("-vaapi_device"), c.index("-i"))
        self.assertNotIn("-preset", c)
        self.assertNotIn("libx264", c)

    def test_width_is_clamped_to_4096_for_vaapi_only(self):
        c = self.cmd(vaapi("qvbr"), size=(5120, 1920), max_height=0)
        self.assertTrue(self.after(c, "-vf").startswith("scale=4096:1536,"), self.after(c, "-vf"))
        c = self.cmd(bt.SOFTWARE_ENCODER, size=(5120, 1920), max_height=0)
        self.assertTrue(self.after(c, "-vf").startswith("scale=5120:1920,"))

    def test_max_height_applies_and_both_dimensions_stay_even(self):
        c = self.cmd(vaapi("qvbr"), size=(5120, 1920), max_height=1440)
        self.assertTrue(self.after(c, "-vf").startswith("scale=3840:1440,"))
        self.assertEqual(bt.encode_size((1919, 1081), 0, 0), (1918, 1080))
        w, h = bt.encode_size((4000, 3001), 721, 0)
        self.assertEqual((w % 2, h % 2, h <= 721), (0, 0, True))

    def test_metadata_and_muxer_are_unchanged(self):
        c = self.cmd(vaapi("qvbr"), metadata={"season": "winter"})
        self.assertEqual(self.after(c, "-metadata"), "season=winter")
        self.assertEqual(self.after(c, "-movflags"), "+faststart+use_metadata_tags")
        self.assertEqual(c[-3:], ["-f", "mp4", "/tmp/out.mp4.part"])


class BuildVideoEncode(unittest.TestCase):
    """build_video end to end with run_ffmpeg replaced: which encoder ran, what
    happened when it failed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.frames = []
        for i in range(5):
            p = self.tmp / f"{i:06d}.jpg"
            p.write_bytes(J_64x48)
            self.frames.append(p)
        self.out = self.tmp / "videos" / "front" / "daily" / "2026-12-01.mp4"
        self.calls = []

    def encode(self, script, encoder, counts=None, **kw):
        """`script` is a list of outcomes per run_ffmpeg call: None = write a video,
        an Exception = raise it."""
        outcomes = list(script)
        counts = list(counts or [])

        def fake(cmd, total=None, progress=None, interval=5.0):
            self.calls.append(list(cmd))
            outcome = outcomes.pop(0)
            if outcome is not None:
                raise outcome
            make_mp4(cmd[-1], 8.0)

        def count(_path):
            return counts.pop(0) if counts else len(self.frames)
        with mock.patch.object(bt, "run_ffmpeg", fake), mock.patch.object(bt, "probe_frame_count", count), \
                mock.patch.object(bt, "finish_sidecars"):
            return bt.build_video(self.frames, self.out, fps=10, crf=20, deflicker_size=0,
                                  max_bitrate_mbps=30, target_size=(64, 48), encoder=encoder, **kw)

    def codec(self, cmd):
        return cmd[cmd.index("-c:v") + 1]

    def test_vaapi_success_uses_the_gpu_once(self):
        used = self.encode([None], vaapi())
        self.assertEqual(used, "h264_vaapi")
        self.assertEqual([self.codec(c) for c in self.calls], ["h264_vaapi"])
        self.assertTrue(self.out.is_file())

    def test_no_encoder_means_software(self):
        self.assertEqual(self.encode([None], None), "libx264")
        self.assertEqual(self.codec(self.calls[0]), "libx264")

    def test_a_failing_vaapi_encode_is_retried_in_software_with_a_warning(self):
        failure = subprocess.CalledProcessError(1, ["ffmpeg"])
        with self.assertLogs("timelapse", "WARNING") as logs:
            used = self.encode([failure, None], vaapi())
        self.assertEqual(used, "libx264", "the caller is told the truth")
        self.assertEqual([self.codec(c) for c in self.calls], ["h264_vaapi", "libx264"])
        self.assertIn("hardware encode failed (ffmpeg exited with status 1); retrying with libx264", logs.output[0])
        self.assertTrue(self.out.is_file())
        self.assertEqual(list(self.out.parent.glob("*.part")), [])

    def test_a_vaapi_video_that_fails_the_frame_count_check_is_retried_too(self):
        with self.assertLogs("timelapse", "WARNING") as logs:
            used = self.encode([None, None], vaapi(), counts=[1, 5])
        self.assertEqual(used, "libx264")
        self.assertEqual([self.codec(c) for c in self.calls], ["h264_vaapi", "libx264"])
        self.assertIn("encoded only 1 of 5 frames", logs.output[0])

    def test_a_software_failure_after_the_fallback_still_raises_and_leaves_nothing(self):
        failure = subprocess.CalledProcessError(1, ["ffmpeg"])
        with self.assertLogs("timelapse", "WARNING"), self.assertRaises(subprocess.CalledProcessError):
            self.encode([failure, failure], vaapi())
        self.assertEqual(len(self.calls), 2, "exactly one retry")
        self.assertFalse(self.out.exists())
        self.assertEqual(list(self.out.parent.glob("*.part")), [])

    def test_software_has_no_retry(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.encode([subprocess.CalledProcessError(1, ["ffmpeg"])], bt.SOFTWARE_ENCODER)
        self.assertEqual(len(self.calls), 1)

    def test_an_interrupt_is_not_retried(self):
        with self.assertRaises(KeyboardInterrupt):
            self.encode([KeyboardInterrupt()], vaapi())
        self.assertEqual(len(self.calls), 1)

    def test_without_a_size_the_gpu_is_not_used(self):
        # Unreadable frames: no size can be computed, so no explicit scale for VAAPI.
        for p in self.frames:
            p.write_bytes(b"\xff\xd8\xff\xe0JFIF")
        outcomes = [None]

        def fake(cmd, total=None, progress=None, interval=5.0):
            self.calls.append(list(cmd))
            make_mp4(cmd[-1], 8.0)
        with mock.patch.object(bt, "run_ffmpeg", fake), \
                mock.patch.object(bt, "probe_frame_count", lambda p: 5), \
                mock.patch.object(bt, "finish_sidecars"):
            used = bt.build_video(self.frames, self.out, fps=10, crf=20, deflicker_size=0, encoder=vaapi())
        self.assertEqual(used, "libx264")
        self.assertEqual(outcomes, [None])


class HistoryRecordsTheEncoder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        self.root.mkdir()
        self.cfg = cfg_for(self.root, cameras=("front", "back"))
        self.cfg["daily_video"] = {"fps": 10, "crf": 30}

    def run_daily(self, results):
        args = mock.Mock(date="2026-12-01", camera=None)
        with mock.patch.object(bt, "build_camera_day", side_effect=results), \
                mock.patch.object(bt, "build_event_videos"), \
                mock.patch.object(bt, "nightly_maintenance"), \
                mock.patch.object(bt, "prune_daily_videos"), mock.patch.object(bt, "prune_event_videos"), \
                mock.patch.object(bt.events, "resolve_timezone", return_value=None), \
                mock.patch.object(bt, "season_metadata", return_value=None), \
                mock.patch("storage_stats.write_stats"):
            bt.cmd_daily(self.cfg, args)
        return common.read_build_history(self.cfg)

    def test_a_daily_build_records_each_cameras_encoder(self):
        [entry] = self.run_daily(["h264_vaapi", "libx264"])
        self.assertEqual(entry["encoders"], {"front": "h264_vaapi", "back": "libx264"})
        self.assertTrue(entry["ok"])

    def test_a_camera_with_no_video_is_not_listed(self):
        [entry] = self.run_daily(["h264_vaapi", None])
        self.assertEqual(entry["encoders"], {"front": "h264_vaapi"})

    def test_mixed_and_unknown_names(self):
        encoders = {}
        bt.note_encoder(encoders, "front", "h264_vaapi")
        bt.note_encoder(encoders, "front", "libx264")
        self.assertEqual(encoders, {"front": "mixed"})
        entry = common.record_build_history(self.cfg, "daily", "2026-12-02", ["x"], True, 1,
                                            encoders={"x": "h264_vaapi", "y": "rm -rf", "z": None})
        self.assertEqual(entry["encoders"], {"x": "h264_vaapi"}, "only known names are stored")

    def test_nights_carry_the_encoder_and_the_ui_row_labels_it(self):
        entry = common.record_build_history(self.cfg, "daily", "2026-12-01", ["front", "back"], True, 60,
                                            encoders={"front": "h264_vaapi", "back": "libx264"})
        self.assertEqual(webapp._night_encoder(entry), "mixed")
        self.assertEqual(webapp._night_encoder({"encoders": {"a": "libx264"}}), "libx264")
        self.assertIsNone(webapp._night_encoder({}))
        self.assertIsNone(webapp._night_encoder(None))
        self.assertIsNone(webapp._night_encoder({"encoders": {"a": "evil"}}))


# --------------------------------------------------------------- the build queue

class QueueBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "data"
        self.root.mkdir()
        self.cfg = cfg_for(self.root, cameras=("front", "back"))
        self.cfg["capture"]["timezone"] = "UTC"

    def client(self):
        state = self.tmp / "state"
        state.mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(state)}):
            return webapp.create_app(self.cfg, None).test_client()

    def put(self, name, body, raw=None):
        d = common.build_requests_dir(self.cfg)
        d.mkdir(parents=True, exist_ok=True)
        path = d / name
        path.write_bytes(raw if raw is not None else json.dumps(body).encode())
        return path

    def name(self, n=1):
        return f"2026121{n}T0000{n}0Z-{n:032x}.json"

    def valid(self, **over):
        body = {"kind": "daily", "date": "2026-12-05", "year": None, "camera": "front", "redo": False,
                "source": "web", "requested_at": "2026-12-12T10:00:00+00:00"}
        body.update(over)
        return body


class WebQueues(QueueBase):
    def post(self, client, **body):
        return client.post("/api/build", json=body)

    def test_a_build_request_writes_exactly_one_file_and_never_starts_a_process(self):
        client = self.client()
        with mock.patch.object(webapp.subprocess, "Popen") as popen, \
                mock.patch.object(webapp.subprocess, "run") as run:
            res = self.post(client, kind="daily", date="2026-12-05", camera="front")
        self.assertEqual(res.status_code, 202, res.get_data(as_text=True))
        popen.assert_not_called()
        run.assert_not_called()
        files = list(common.build_requests_dir(self.cfg).iterdir())
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0].name, common.BUILD_REQUEST_NAME_RE.pattern)
        body = json.loads(files[0].read_text())
        self.assertEqual({k: body[k] for k in ("kind", "date", "year", "camera", "redo", "source")},
                         {"kind": "daily", "date": "2026-12-05", "year": None, "camera": "front",
                          "redo": False, "source": "web"})
        self.assertTrue(body["requested_at"])
        data = res.get_json()
        self.assertTrue(data["queued"])
        self.assertFalse(data["already_queued"])

    def test_yearly_and_each_kind_queue_the_right_fields(self):
        client = self.client()
        res = self.post(client, kind="yearly", year=2025)
        self.assertEqual(res.status_code, 202)
        [req] = [common.read_build_request(self.cfg, p)[0] for p in common.pending_build_requests(self.cfg)]
        self.assertEqual((req["kind"], req["year"], req["date"]), ("yearly", 2025, None))

    def test_a_second_identical_request_returns_the_existing_one(self):
        client = self.client()
        first = self.post(client, kind="daily", date="2026-12-05")
        second = self.post(client, kind="daily", date="2026-12-05")
        self.assertEqual((first.status_code, second.status_code), (202, 200))
        self.assertTrue(second.get_json()["already_queued"])
        self.assertEqual(second.get_json()["requested_at"], first.get_json()["requested_at"])
        self.assertEqual(len(common.pending_build_requests(self.cfg)), 1)
        # Control: a different camera is a different request.
        third = self.post(client, kind="daily", date="2026-12-05", camera="back")
        self.assertEqual(third.status_code, 202)
        self.assertEqual(len(common.pending_build_requests(self.cfg)), 2)

    def test_409_while_a_build_runs_still_works(self):
        client = self.client()
        running = {"state": "running", "kind": "daily", "label": "2026-12-04"}
        with mock.patch.object(webapp, "read_build_status", return_value=running):
            res = self.post(client, kind="daily", date="2026-12-05")
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.get_json()["status"]["label"], "2026-12-04")
        self.assertFalse(common.build_requests_dir(self.cfg).exists() and
                         list(common.build_requests_dir(self.cfg).iterdir()))

    def test_invalid_input_is_refused_before_anything_is_written(self):
        client = self.client()
        for body in ({"kind": "daily", "date": "../../etc"}, {"kind": "daily", "date": "2999-01-01"},
                     {"kind": "yearly", "year": 1999}, {"kind": "rm"}, {"kind": "daily", "date": "2026-12-05",
                                                                        "camera": "../x"}):
            self.assertEqual(self.post(client, **body).status_code, 400, body)
        self.assertEqual(common.pending_build_requests(self.cfg), [])

    def test_the_queue_is_capped(self):
        client = self.client()
        with mock.patch.object(common, "BUILD_REQUEST_MAX_PENDING", 1):
            self.assertEqual(self.post(client, kind="daily", date="2026-12-05").status_code, 202)
            self.assertEqual(self.post(client, kind="daily", date="2026-12-06").status_code, 409)

    def test_build_status_lists_what_is_queued_without_paths(self):
        client = self.client()
        self.post(client, kind="daily", date="2026-12-05", camera="front")
        status = client.get("/api/build-status").get_json()
        self.assertEqual(len(status["queued"]), 1)
        item = status["queued"][0]
        self.assertEqual({k: item[k] for k in ("kind", "label", "camera")},
                         {"kind": "daily", "label": "2026-12-05", "camera": "front"})
        self.assertNotIn(str(self.root), json.dumps(status))

    def test_capture_queues_its_night_build_and_starts_no_process(self):
        with mock.patch.object(subprocess, "Popen") as popen, mock.patch.object(subprocess, "run") as run:
            capture.trigger_night_build(self.cfg, dt.date(2026, 12, 5), camera="front")
        popen.assert_not_called()
        run.assert_not_called()
        [req] = [common.read_build_request(self.cfg, p)[0] for p in common.pending_build_requests(self.cfg)]
        self.assertEqual((req["kind"], req["date"], req["camera"], req["source"]),
                         ("daily", "2026-12-05", "front", "capture"))

    def test_a_queueing_failure_in_capture_is_logged_not_raised(self):
        with mock.patch.object(capture, "queue_build", side_effect=OSError("disk full")), \
                self.assertLogs("capture", "ERROR"):
            capture.trigger_night_build(self.cfg, dt.date(2026, 12, 5), camera="front")


class RunnerValidation(QueueBase):
    """The runner treats every file as hostile: nothing invalid reaches a build."""

    def run_queue(self, run_build=None):
        calls = []

        def fake(argv):
            calls.append(list(argv))
            return 0
        with mock.patch.object(bt.time, "time", return_value=1_000_000.0):
            started = bt.run_build_requests(self.cfg, None, run_build or fake)
        return started, calls

    def test_a_valid_request_becomes_an_argv_from_validated_fields(self):
        self.put(self.name(), self.valid())
        started, calls = self.run_queue()
        self.assertEqual(started, 1)
        [argv] = calls
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1], str(ROOT / "build_timelapse.py"))
        self.assertEqual(argv[2:], ["daily", "--date", "2026-12-05", "--camera=front", "--wait"])
        self.assertEqual(common.pending_build_requests(self.cfg), [], "deleted after its build")

    def test_each_kind_builds_its_own_command(self):
        cases = [
            (self.valid(kind="yearly", date=None, year=2025, camera=None),
             ["yearly", "--year", "2025", "--force", "--wait"]),
            (self.valid(kind="thumbs", date=None, redo=True, camera="back"),
             ["thumbs", "--redo", "--camera=back", "--wait"]),
        ]
        for body, tail in cases:
            self.put(self.name(), body)
            _started, calls = self.run_queue()
            self.assertEqual(calls[0][2:], tail)

    def test_the_config_path_is_passed_on(self):
        self.put(self.name(), self.valid())
        calls = []
        bt.run_build_requests(self.cfg, "/srv/cfg.yaml", lambda argv: calls.append(argv) or 0)
        self.assertEqual(calls[0][-2:], ["--config", "/srv/cfg.yaml"])

    def test_tampered_files_are_deleted_with_a_warning_and_never_run(self):
        cases = {
            "unknown kind": self.valid(kind="shell"),
            "dotdot camera": self.valid(camera="../../etc/passwd"),
            "option-like camera": self.valid(camera="--config=/tmp/x"),
            "camera not configured": self.valid(camera="garage"),
            "bad date": self.valid(date="2026-13-45"),
            "date with text": self.valid(date="2026-12-05; rm -rf /"),
            "missing date": self.valid(date=None),
            "bad year": self.valid(kind="yearly", year="2025 --force"),
            "year out of range": self.valid(kind="yearly", year=1),
            "bool year": self.valid(kind="yearly", year=True),
            "thumbs without redo": self.valid(kind="thumbs", redo=False),
            "not an object": ["daily"],
        }
        for label, body in cases.items():
            self.put(self.name(), body)
            with self.assertLogs("timelapse", "WARNING") as logs:
                started, calls = self.run_queue()
            self.assertEqual((started, calls), (0, []), label)
            self.assertEqual(common.pending_build_requests(self.cfg), [], label)
            self.assertIn("discarding build request", logs.output[0], label)

    def test_invalid_json_oversize_and_a_symlink_are_deleted_and_never_run(self):
        self.put(self.name(1), None, raw=b"{not json")
        self.put(self.name(2), None, raw=json.dumps(self.valid(source="x" * 5000)).encode())
        target = self.tmp / "elsewhere.json"
        target.write_text(json.dumps(self.valid()))
        link = common.build_requests_dir(self.cfg) / self.name(3)
        link.symlink_to(target)
        with self.assertLogs("timelapse", "WARNING") as logs:
            started, calls = self.run_queue()
        self.assertEqual((started, calls), (0, []))
        self.assertEqual(sorted(p.name for p in common.build_requests_dir(self.cfg).iterdir()), [])
        self.assertTrue(target.exists(), "the symlink's target is never touched")
        self.assertEqual(len([l for l in logs.output if "discarding build request" in l]), 2,
                         "the bad JSON and the oversize file")
        self.assertEqual(len([l for l in logs.output if "removing unexpected entry" in l]), 1,
                         "the symlink is not even a request file")

    def test_a_file_swapped_for_a_symlink_after_the_type_check_is_still_not_followed(self):
        """The lstat check and the open are two steps; O_NOFOLLOW closes the gap."""
        regular = self.put(self.name(1), self.valid())
        target = self.tmp / "target.json"
        target.write_text(json.dumps(self.valid(date="2026-12-07")))
        link = common.build_requests_dir(self.cfg) / self.name(2)
        link.symlink_to(target)
        request, problem = common.read_build_request(self.cfg, regular)
        self.assertIsNotNone(request, "control: an ordinary request file reads fine")
        with mock.patch.object(common.os, "lstat", return_value=os.lstat(regular)):
            request, problem = common.read_build_request(self.cfg, link)
        self.assertIsNone(request)
        self.assertEqual(problem, "unreadable")

    def test_each_discard_is_a_history_line_with_a_fixed_reason(self):
        self.put(self.name(), self.valid(kind="shell"))
        with self.assertLogs("timelapse", "WARNING"):
            self.run_queue()
        [entry] = common.read_build_history(self.cfg)
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["reason"], common.BUILD_REASONS["invalid_request"])
        self.assertNotIn("shell", json.dumps(entry), "nothing from the file is copied into the history")

    def test_valid_requests_still_run_around_the_invalid_ones(self):
        """Control for the tests above: the runner is not simply refusing everything."""
        self.put(self.name(1), self.valid(kind="shell"))
        self.put(self.name(2), self.valid(date="2026-12-06"))
        with self.assertLogs("timelapse", "WARNING"):
            started, calls = self.run_queue()
        self.assertEqual((started, len(calls)), (1, 1))
        self.assertIn("2026-12-06", calls[0])

    def test_stray_files_are_removed_but_a_fresh_writer_temp_file_is_kept(self):
        d = common.build_requests_dir(self.cfg)
        d.mkdir(parents=True)
        (d / "notes.txt").write_text("x")
        fresh = d / f".{self.name()}.tmp"
        fresh.write_text("{}")
        old = d / f".{self.name(2)}.tmp"
        old.write_text("{}")
        os.utime(old, (1, 1))
        with self.assertLogs("timelapse", "WARNING"):
            self.run_queue()
        self.assertEqual(sorted(p.name for p in d.iterdir()), [fresh.name])

    def test_the_directory_is_created_when_missing(self):
        started, calls = self.run_queue()
        self.assertEqual((started, calls), (0, []))
        self.assertTrue(common.build_requests_dir(self.cfg).is_dir())


class RunnerLifecycle(QueueBase):
    def test_the_request_is_deleted_only_after_its_build_returns(self):
        path = self.put(self.name(), self.valid())
        seen = {}

        def build(argv):
            seen["during"] = path.exists()
            return 0
        bt.run_build_requests(self.cfg, None, build)
        self.assertTrue(seen["during"], "the file is still there while the build runs")
        self.assertFalse(path.exists())

    def test_a_failing_build_still_deletes_it(self):
        path = self.put(self.name(), self.valid())
        bt.run_build_requests(self.cfg, None, lambda argv: 1)
        self.assertFalse(path.exists())

    def test_a_raising_build_deletes_it_and_records_history(self):
        path = self.put(self.name(), self.valid())

        def boom(argv):
            raise OSError("cannot exec")
        with self.assertLogs("timelapse", "ERROR"):
            bt.run_build_requests(self.cfg, None, boom)
        self.assertFalse(path.exists())
        [entry] = common.read_build_history(self.cfg)
        self.assertEqual((entry["kind"], entry["label"], entry["ok"], entry["cameras"]),
                         ("daily", "2026-12-05", False, ["front"]))
        self.assertNotIn("cannot exec", json.dumps(entry))

    def test_a_crash_before_the_end_leaves_the_request_for_the_next_run(self):
        path = self.put(self.name(), self.valid())

        def die(argv):
            raise KeyboardInterrupt()           # the runner process is killed mid-build
        with self.assertRaises(KeyboardInterrupt):
            bt.run_build_requests(self.cfg, None, die)
        self.assertTrue(path.exists())
        calls = []
        bt.run_build_requests(self.cfg, None, lambda argv: calls.append(argv) or 0)
        self.assertEqual(len(calls), 1, "the next run picks it up")
        self.assertFalse(path.exists())

    def test_duplicates_pending_together_collapse_to_one_build(self):
        a = self.put(self.name(1), self.valid())
        b = self.put(self.name(2), self.valid())
        other = self.put(self.name(3), self.valid(date="2026-12-06"))
        calls = []
        bt.run_build_requests(self.cfg, None, lambda argv: calls.append(argv) or 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual([c[c.index("--date") + 1] for c in calls], ["2026-12-05", "2026-12-06"])
        self.assertFalse(any(p.exists() for p in (a, b, other)))

    def test_requests_run_oldest_first(self):
        self.put(self.name(2), self.valid(date="2026-12-02"))
        self.put(self.name(1), self.valid(date="2026-12-01"))
        calls = []
        bt.run_build_requests(self.cfg, None, lambda argv: calls.append(argv[argv.index("--date") + 1]) or 0)
        self.assertEqual(calls, ["2026-12-01", "2026-12-02"])

    def test_a_request_added_while_running_is_picked_up_in_the_same_run(self):
        self.put(self.name(1), self.valid(date="2026-12-01"))
        calls = []

        def build(argv):
            calls.append(argv[argv.index("--date") + 1])
            if len(calls) == 1:
                self.put(self.name(2), self.valid(date="2026-12-02"))
            return 0
        bt.run_build_requests(self.cfg, None, build)
        self.assertEqual(calls, ["2026-12-01", "2026-12-02"])

    def test_an_undeletable_entry_cannot_make_the_runner_loop_forever(self):
        path = self.put(self.name(), self.valid())
        calls = []
        real_unlink = Path.unlink

        def stubborn(self_, *a, **k):
            if self_.name == path.name:
                raise PermissionError("nope")
            return real_unlink(self_, *a, **k)
        with mock.patch.object(Path, "unlink", stubborn), self.assertLogs("timelapse", "WARNING"):
            bt.run_build_requests(self.cfg, None, lambda argv: calls.append(argv) or 0)
        self.assertEqual(len(calls), 1, "it ran once and gave up on the entry")

    def test_the_cli_subcommand_exists_and_exits_when_the_queue_is_empty(self):
        cfgfile = self.tmp / "config.yaml"
        cfgfile.write_text(yaml.safe_dump({
            "cameras": [{"name": "front", "host": "192.0.2.20", "channel": 0, "username": "a", "password": "x"}],
            "capture": {"interval_seconds": 60}, "storage": {"root": str(self.root)},
            "daily_video": {}, "yearly": {}}))
        bindir = self.tmp / "bin"
        bindir.mkdir()
        ffmpeg = bindir / "ffmpeg"
        ffmpeg.write_text("#!/bin/sh\nexit 0\n")
        ffmpeg.chmod(0o755)
        env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}")
        res = subprocess.run([sys.executable, str(ROOT / "build_timelapse.py"), "run-requests",
                              "--config", str(cfgfile)], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("0 queued build(s) run", res.stderr)
        self.assertTrue((self.root / "build_requests").is_dir())


class SchedulerPoll(QueueBase):
    def test_a_request_dropped_while_waiting_is_run_within_one_poll(self):
        target = dt.datetime(2026, 12, 12, 0, 10)
        clock = {"now": dt.datetime(2026, 12, 11, 23, 0)}
        sleeps, ran = [], []

        def sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += dt.timedelta(seconds=seconds)
            if len(sleeps) == 3:                          # someone clicks Rebuild
                self.put(self.name(), self.valid())

        def runner(*args):
            ran.append((args, len(sleeps)))
            for p in common.pending_build_requests(self.cfg):
                p.unlink()                                # what run-requests does

        def check():
            return scheduler.run_pending_requests(load=lambda: self.cfg, runner=runner)
        scheduler.wait_for(target, now=lambda: clock["now"], sleep=sleep, check=check)
        self.assertEqual(ran, [(("run-requests",), 3)], "run on the first poll after the drop (3 sleeps in)")
        self.assertTrue(all(s <= scheduler.REQUEST_POLL_SECONDS for s in sleeps))
        self.assertEqual(scheduler.REQUEST_POLL_SECONDS, 5)

    def test_nothing_queued_means_the_runner_is_not_started(self):
        ran = []
        self.assertFalse(scheduler.run_pending_requests(load=lambda: self.cfg, runner=lambda *a: ran.append(a)))
        self.assertEqual(ran, [])
        self.put(self.name(), self.valid())
        self.assertTrue(scheduler.run_pending_requests(load=lambda: self.cfg, runner=lambda *a: ran.append(a)))
        self.assertEqual(ran, [("run-requests",)])

    def test_a_config_that_cannot_be_read_does_not_stop_the_scheduler(self):
        def broken():
            raise SystemExit("config.yaml missing")
        self.assertFalse(scheduler.run_pending_requests(load=broken, runner=lambda *a: self.fail("ran")))

    def test_the_wait_ends_at_the_target(self):
        clock = {"now": dt.datetime(2026, 12, 12, 0, 9, 58)}
        slept = []
        scheduler.wait_for(dt.datetime(2026, 12, 12, 0, 10), now=lambda: clock["now"],
                           sleep=lambda s: (slept.append(s), clock.update(now=clock["now"] + dt.timedelta(seconds=s))),
                           check=lambda: None)
        self.assertEqual(slept, [2.0])


if __name__ == "__main__":
    unittest.main()
