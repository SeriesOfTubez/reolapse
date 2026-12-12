"""Mixed-resolution NVR snapshots in daily builds."""
import datetime
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_timelapse as bt  # noqa: E402


class DailyResolution(unittest.TestCase):
    def test_substream_first_and_midday(self):
        with tempfile.TemporaryDirectory() as tmp:
            frames = []
            for n, width in enumerate([640, 1920, 1920, 640, 1920]):
                path = Path(tmp) / f"{n}.jpg"
                # A comment containing a marker byte pair precedes the frame header.
                path.write_bytes(b"\xff\xd8\xff\xfe\x00\x04\xff\xc0\xff\xc0" +
                                 struct.pack(">HBHH", 11, 8, width * 9 // 16, width) +
                                 b"\x01\x01\x11\x00")
                frames.append(path)
            cfg = {"storage": {"root": Path(tmp)}, "daily_video": {"fps": 30, "crf": 28, "deflicker_size": 10}}
            with patch.object(bt, "day_frames", return_value=frames), \
                    patch.object(bt, "daily_exclusion_tags", return_value=[]), \
                    patch.object(bt, "build_video") as encode, \
                    patch.object(bt, "archive_yearly_frames") as archive, \
                    self.assertLogs("timelapse", "WARNING") as logs:
                bt.build_camera_day(cfg, {"name": "door"}, datetime.date(2026, 12, 1), {})
            self.assertEqual(encode.call_args.args[0], [frames[1], frames[2], frames[4]])
            self.assertEqual(archive.call_args.args[-1], frames)
            self.assertIn("skipping 2", logs.output[0])
            self.assertIn("1920x1080", logs.output[0])
