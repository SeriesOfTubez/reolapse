"""Tests for RL-56: Home misreported a full disk (stale Disk tile, cameras
"Offline" that could not save, "Captured today 100%" with hours missing).
Stdlib unittest; no network, no real disk-full (the full disk is simulated at
the open() call, see InPlaceUpdate for what that hides).

    python -m unittest discover -s tests -v

The node side (cameraState, attention items, tiles, heavy-day text) is in
webapp/static/js/tests/rl56.test.js.
"""

import collections
import datetime as dt
import errno
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import availability  # noqa: E402
import capture  # noqa: E402
import common  # noqa: E402
import config_validation  # noqa: E402
import control  # noqa: E402
import storage_stats  # noqa: E402
from webapp import app as webapp  # noqa: E402
from test_rl24_dashboard import cfg_for  # noqa: E402
from test_rl26_capture_reload import Env as ReloadEnv, cfg_dict  # noqa: E402
from test_webapp_fields import Env as WebEnv, base_config  # noqa: E402

UTC = dt.timezone.utc
GB = 1024 ** 3
Usage = collections.namedtuple("Usage", "total used free")


def disk(total_gb, free_gb):
    return mock.patch.object(storage_stats.shutil, "disk_usage",
                             return_value=Usage(int(total_gb * GB), int((total_gb - free_gb) * GB),
                                                int(free_gb * GB)))


def sparse(path, size):
    """A file that reports `size` bytes without using them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(int(size))


class Tmp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "data"
        self.root.mkdir()


# ===================================================================== D1

class LiveDisk(WebEnv):
    def get(self):
        self.write_config(base_config(self.data))
        res = self.client().get("/api/storage")
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    def write_stats(self, free_gb, drop=()):
        cfg = common.load_config(str(self.config_path))
        with disk(100, free_gb):
            stats = storage_stats.write_stats(cfg)
        path = self.data / "storage_stats.json"
        if drop:
            doc = json.loads(path.read_text())
            for key in drop:
                del doc["system"][key]
            path.write_text(json.dumps(doc))
        return stats

    def test_a_stale_stats_file_gets_the_live_disk_numbers(self):
        self.write_config(base_config(self.data))
        self.write_stats(50.0)
        on_disk = json.loads((self.data / "storage_stats.json").read_text())["system"]
        self.assertEqual(on_disk["disk_free_gb"], 50.0)             # precondition: the file is stale
        with disk(100, 2.0):
            body = self.get()
        sysd = body["system"]
        self.assertEqual(sysd["disk_free_gb"], 2.0)
        self.assertEqual(sysd["disk_used_pct"], 98)
        self.assertEqual(sysd["disk_total_gb"], 100.0)
        self.assertTrue(sysd["disk_live"])
        self.assertTrue(sysd["disk_checked_at"])
        self.assertEqual(body["generated_at"], json.loads((self.data / "storage_stats.json").read_text())["generated_at"])
        self.assertEqual(body["attention"], {"disk_full_mb": 500, "heavy_day_pct": 100})

    def test_the_forecast_is_redone_with_the_live_free_space(self):
        self.write_config(base_config(self.data))
        self.write_stats(50.0)
        file_forecast = json.loads((self.data / "storage_stats.json").read_text())["system"]["forecast"]
        self.assertEqual(file_forecast["verdict"], "excess")
        self.assertEqual(file_forecast["excess_gb"], 50.0)          # precondition: built on 50 GB free
        with disk(100, 2.0):
            forecast = self.get()["system"]["forecast"]
        self.assertEqual(forecast["excess_gb"], 2.0)

    def test_without_a_stats_file_the_disk_tile_still_has_numbers(self):
        self.assertFalse((self.data / "storage_stats.json").exists())
        with disk(100, 30.0):
            body = self.get()
        self.assertIsNone(body["generated_at"])
        self.assertEqual(body["cameras"], {})
        self.assertEqual(body["system"]["disk_free_gb"], 30.0)
        self.assertEqual(body["system"]["disk_used_pct"], 70)
        self.assertNotIn("forecast", body["system"])                # nothing to redo it from

    def test_a_file_from_an_older_build_keeps_its_stored_forecast(self):
        self.write_config(base_config(self.data))
        self.write_stats(50.0, drop=("history_days",))
        stored = json.loads((self.data / "storage_stats.json").read_text())["system"]["forecast"]
        self.assertNotIn("history_days", json.loads((self.data / "storage_stats.json").read_text())["system"])
        with disk(100, 2.0):
            body = self.get()
        self.assertEqual(body["system"]["forecast"], stored)
        self.assertEqual(body["system"]["disk_free_gb"], 2.0)       # the disk part is still live

    def test_an_overlay_failure_returns_the_file_as_it_was(self):
        self.write_config(base_config(self.data))
        self.write_stats(50.0)
        written = json.loads((self.data / "storage_stats.json").read_text())
        with mock.patch.object(storage_stats, "live_disk", side_effect=OSError("boom /secret/path")), \
                self.assertLogs(webapp.log, "ERROR"):
            res = self.client().get("/api/storage")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), written)
        self.assertNotIn("disk_live", res.get_json()["system"])
        self.assertNotIn("secret", res.get_data(as_text=True))

    def test_a_forecast_failure_keeps_the_live_disk_and_the_stored_forecast(self):
        self.write_config(base_config(self.data))
        self.write_stats(50.0)
        stored = json.loads((self.data / "storage_stats.json").read_text())["system"]["forecast"]
        with disk(100, 2.0), mock.patch.object(storage_stats, "_forecast", side_effect=KeyError("x")):
            res = self.client().get("/api/storage")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["system"]["forecast"], stored)
        self.assertEqual(res.get_json()["system"]["disk_free_gb"], 2.0)

    def test_mqtt_free_space_is_live_and_used_and_runway_are_the_files(self):
        import mqtt_publisher
        cfg = cfg_for(self.data)
        with disk(100, 50.0):
            storage_stats.write_stats(cfg)
        with disk(100, 3.0):
            free, used, runway = mqtt_publisher.read_storage(cfg)
        self.assertEqual(free, 3.0)
        self.assertEqual(used, 0.0)                                  # grand_total_gb from the file
        with disk(100, 3.0):
            free2, used2, runway2 = mqtt_publisher.read_storage(cfg_for(self.tmp / "nowhere"))
        self.assertEqual((free2, used2, runway2), (3.0, None, None))   # no file: free is still live


# ===================================================================== D2

class StatusBase(Tmp):
    def setUp(self):
        super().setUp()
        self.cfg = cfg_for(self.root, cameras=("front", "back"))
        for cam in self.cfg["cameras"]:
            cam["password"] = "hunter2"
        self.cfg["capture"]["timezone"] = "UTC"

    def doc(self):
        return json.loads(common.capture_status_path(self.cfg).read_text())

    def run_once(self, status, fail=None):
        """One capture tick for both cameras; `fail` is the exception every
        snapshot raises (None: every snapshot saves)."""
        def snap(cam, *a, **kw):
            if fail is not None:
                raise fail
            return (self.root / "snapshots" / cam["name"] / "d" / "000000.jpg"), 10_000
        with mock.patch.object(capture, "take_snapshot", side_effect=snap) as spy, \
                mock.patch.object(capture.time, "sleep"):
            capture.run_once(self.cfg, tz=UTC, status=status)
        return spy


class StatusFile(StatusBase):
    def test_a_full_disk_on_the_frame_write_says_disk_full_and_the_next_save_clears_it(self):
        status = common.CaptureStatus(self.cfg, ["front", "back"])
        self.assertTrue(common.capture_status_path(self.cfg).is_file())      # created at start
        self.assertEqual(self.doc()["cameras"]["front"], {"state": "ok"})
        spy = self.run_once(status, OSError(errno.ENOSPC, "No space left on device"))
        self.assertEqual(spy.call_count, 4)                                   # 2 cameras x (try + retry): the failing path ran
        front = self.doc()["cameras"]["front"]
        self.assertEqual((front["state"], front["reason"], front["problem"]),
                         ("failing", "write_failed", "disk_full"))
        self.assertTrue(front["since"])
        self.assertEqual(common.read_capture_status(self.cfg)["back"]["problem"], "disk_full")
        self.run_once(status, None)
        self.assertEqual(self.doc()["cameras"], {"front": {"state": "ok"}, "back": {"state": "ok"}})
        self.assertEqual(common.read_capture_status(self.cfg), {})

    def test_it_writes_only_on_a_state_change(self):
        status = common.CaptureStatus(self.cfg, ["front", "back"])
        base = status.writes
        self.assertGreaterEqual(base, 1)
        self.run_once(status, None)
        self.run_once(status, None)
        self.assertEqual(status.writes, base)                                 # ok -> ok: nothing
        self.run_once(status, OSError(errno.ENOSPC, "x"))
        failing = status.writes
        self.assertEqual(failing, base + 2)                                   # two cameras went ok -> failing
        since = self.doc()["cameras"]["front"]["since"]
        self.run_once(status, OSError(errno.ENOSPC, "x"))
        self.run_once(status, OSError(errno.ENOSPC, "x"))
        self.assertEqual(status.writes, failing)                              # failing -> same failing: nothing
        self.assertEqual(self.doc()["cameras"]["front"]["since"], since)
        self.run_once(status, OSError(errno.EROFS, "x"))
        self.assertEqual(status.writes, failing + 2)                          # the problem changed: written
        self.assertEqual(self.doc()["cameras"]["front"]["problem"], "read_only")
        self.assertEqual(self.doc()["cameras"]["front"]["since"], since)      # still the same run of failures

    def test_a_paused_or_skipped_camera_changes_nothing(self):
        status = common.CaptureStatus(self.cfg, ["front", "back"])
        self.run_once(status, OSError(errno.ENOSPC, "x"))
        before = (status.writes, self.doc())
        control.pause_camera(self.cfg, "front", None)
        self.assertIn("front", control.paused_cameras(self.cfg))             # precondition
        spy = self.run_once(status, None)
        self.assertEqual([c.args[0]["name"] for c in spy.call_args_list], ["back"])   # front skipped
        self.assertEqual(self.doc()["cameras"]["front"], before[1]["cameras"]["front"])   # untouched
        self.assertEqual(self.doc()["cameras"]["back"], {"state": "ok"})      # the other one recovered

    def test_errno_mapping(self):
        for code, want in ((errno.ENOSPC, "disk_full"), (errno.EDQUOT, "disk_full"),
                           (errno.EROFS, "read_only"), (errno.EACCES, "permission"),
                           (errno.EPERM, "permission"), (errno.EIO, "write_failed")):
            self.assertEqual(common.classify_save_problem(OSError(code, "x")), want, code)
        self.assertEqual(common.classify_save_problem(ValueError("no errno")), "write_failed")
        # classify_capture_failure is unchanged: availability and the miss log use it.
        self.assertEqual(common.classify_capture_failure(OSError(errno.ENOSPC, "x")), "write_failed")

    def test_a_camera_that_is_down_has_no_problem_field(self):
        import requests
        status = common.CaptureStatus(self.cfg, ["front", "back"])
        self.run_once(status, requests.exceptions.ConnectTimeout("t"))
        front = self.doc()["cameras"]["front"]
        self.assertEqual(front["state"], "failing")
        self.assertEqual(front["reason"], "timeout")
        self.assertNotIn("problem", front)

    def test_detail_is_redacted_and_never_served(self):
        status = common.CaptureStatus(self.cfg, ["front", "back"])
        exc = OSError(errno.ENOSPC, "No space http://admin:hunter2@cam.example/snap")
        self.assertIn("hunter2", str(exc))                                    # precondition
        self.run_once(status, exc)
        raw = common.capture_status_path(self.cfg).read_text()
        self.assertNotIn("hunter2", raw)
        self.assertIn("detail", self.doc()["cameras"]["front"])               # it WAS recorded, redacted
        self.assertNotIn("detail", common.read_capture_status(self.cfg)["front"])

    def test_creation_failure_never_raises_and_is_retried_when_space_returns(self):
        full = mock.Mock(side_effect=OSError(errno.ENOSPC, "No space left on device"))
        with mock.patch.object(common, "open", full, create=True), \
                self.assertLogs("capture_status", "WARNING") as logs:
            status = common.CaptureStatus(self.cfg, ["front", "back"])
            status.failed("front", "write_failed", OSError(errno.ENOSPC, "x"), "x")
            status.ok("back")
        self.assertGreaterEqual(full.call_count, 1)                           # the failing path ran
        self.assertEqual(len(logs.records), 1)                                # warned once, not per call
        self.assertFalse(common.capture_status_path(self.cfg).exists())
        status.ok("back")                                                     # space is back: a dirty status retries
        self.assertEqual(self.doc()["cameras"]["front"]["problem"], "disk_full")

    def test_an_oversized_document_never_grows_the_file(self):
        names = ["c" * 1300 + str(i) for i in range(3)]
        self.cfg["cameras"] = [dict(self.cfg["cameras"][0], name=n) for n in names]
        status = common.CaptureStatus(self.cfg, names)
        size = common.capture_status_size(3)
        self.assertEqual(os.path.getsize(common.capture_status_path(self.cfg)), size)
        for n in names:
            status.failed(n, "write_failed", OSError(errno.ENOSPC, "x"), "d" * 300)
        full_doc = json.dumps(status._document())
        self.assertGreater(len(full_doc.encode()), size)                      # precondition: it would not fit
        self.assertEqual(os.path.getsize(common.capture_status_path(self.cfg)), size)
        self.doc()                                                            # still valid JSON
        self.assertTrue(set(self.doc()["cameras"]) <= set(names))

    def test_size_is_whole_blocks_and_scales_with_cameras(self):
        self.assertEqual(common.capture_status_size(1), 4096)
        self.assertEqual(common.capture_status_size(0), 4096)
        self.assertEqual(common.capture_status_size(8), 4096)
        self.assertEqual(common.capture_status_size(9), 8192)

    def test_readers_tolerate_a_missing_corrupt_or_foreign_file(self):
        path = common.capture_status_path(self.cfg)
        self.assertFalse(path.exists())
        self.assertEqual(common.read_capture_status(self.cfg), {})
        for junk in ("{nope", "[]", json.dumps({"version": 99, "cameras": {"front": {"state": "failing"}}}), ""):
            path.write_text(junk)
            self.assertEqual(common.read_capture_status(self.cfg), {}, junk)


class InPlaceUpdate(StatusBase):
    """The point of the file: once created, an update needs no free space.

    A test cannot fill a disk, so the full disk is simulated at open(): anything
    that could allocate (create, truncate, append) raises ENOSPC, and a write
    that would extend the file raises too. WHAT THIS HIDES: it proves the code
    only ever overwrites existing bytes in a file of fixed size; it cannot prove
    the filesystem accepts that overwrite at zero free blocks (true on ext4 and
    xfs, not on a copy-on-write filesystem)."""

    def test_an_update_succeeds_when_nothing_can_be_allocated(self):
        status = common.CaptureStatus(self.cfg, ["front", "back"])
        path = common.capture_status_path(self.cfg)
        size = os.path.getsize(path)
        self.assertEqual(size, common.capture_status_size(2))                 # precondition: it existed, preallocated
        real_open = open
        seen = {"in_place_writes": 0, "refused": 0}

        class Guard:
            def __init__(self, f):
                self.f, self.start = f, os.fstat(f.fileno()).st_size

            def write(self, data):
                if self.f.tell() + len(data) > self.start:
                    seen["refused"] += 1
                    raise OSError(errno.ENOSPC, "No space left on device")
                seen["in_place_writes"] += 1
                return self.f.write(data)

            def __getattr__(self, name):
                return getattr(self.f, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.f.close()

        def full_open(file, mode="r", *a, **kw):
            if Path(file) != path:
                return real_open(file, mode, *a, **kw)
            if mode != "r+b":                                   # create / truncate / append
                seen["refused"] += 1
                raise OSError(errno.ENOSPC, "No space left on device")
            return Guard(real_open(file, mode, *a, **kw))

        with mock.patch.object(common, "open", full_open, create=True):
            with self.assertRaises(OSError):                    # the simulation really refuses to allocate
                common.open(path, "wb")
            self.assertEqual(seen["refused"], 1)
            status.failed("front", "write_failed", OSError(errno.ENOSPC, "x"), "no space")
            status.failed("back", "write_failed", OSError(errno.ENOSPC, "x"), "no space")
        self.assertEqual(seen["in_place_writes"], 2)                          # both updates really wrote
        self.assertEqual(seen["refused"], 1)                                  # and neither tried to grow it
        self.assertEqual(os.path.getsize(path), size)
        self.assertEqual(common.read_capture_status(self.cfg)["front"]["problem"], "disk_full")
        self.assertEqual(common.read_capture_status(self.cfg)["back"]["problem"], "disk_full")

    def test_removing_cameras_on_a_full_disk_keeps_the_file_writable(self):
        # Nine cameras need two blocks; two need one. Shrinking would truncate,
        # which a full disk turns into an empty, unwritable file.
        names = [f"cam{i}" for i in range(9)]
        status = common.CaptureStatus(self.cfg, names)
        path = common.capture_status_path(self.cfg)
        big = os.path.getsize(path)
        self.assertEqual(big, common.capture_status_size(9))
        self.assertGreater(big, common.capture_status_size(2))              # precondition: it would shrink
        real_open = open
        refused = []

        def full_open(file, mode="r", *a, **kw):
            if Path(file) == path and mode != "r+b":
                refused.append(mode)
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_open(file, mode, *a, **kw)

        with mock.patch.object(common, "open", full_open, create=True):
            status.reconfigure(names[:2])
            status.failed("cam0", "write_failed", OSError(errno.ENOSPC, "x"), "no space")
        self.assertEqual(refused, [])                                        # never tried to truncate
        self.assertEqual(os.path.getsize(path), big)
        self.assertEqual(set(common.read_capture_status(self.cfg)), {"cam0"})

    def test_an_oversized_stray_file_is_not_adopted(self):
        path = common.capture_status_path(self.cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b" " * (common.CAPTURE_STATUS_MAX_BYTES + 4096))
        common.CaptureStatus(self.cfg, ["front"])
        self.assertEqual(os.path.getsize(path), common.capture_status_size(1))


class HotReload(ReloadEnv):
    def test_a_reload_that_changes_the_cameras_recreates_the_file_and_keeps_state(self):
        self.write(cfg_dict(self.data))
        state, watcher = self.started()
        path = common.capture_status_path(state.rt.cfg)
        self.assertTrue(path.is_file())                                       # precondition: created at start
        state.status.failed("front", "write_failed", OSError(errno.ENOSPC, "x"), "x")
        writes = state.status.writes
        new = cfg_dict(self.data)
        new["cameras"] = new["cameras"] + [dict(new["cameras"][0], name="back")]
        self.write(new)
        self.assertTrue(self.reload(state, watcher))
        self.assertEqual(sorted(json.loads(path.read_text())["cameras"]), ["back", "front"])
        self.assertEqual(json.loads(path.read_text())["cameras"]["front"]["problem"], "disk_full")
        self.assertGreater(state.status.writes, writes)
        # A reload that does not change the camera list rewrites nothing.
        writes = state.status.writes
        newer = cfg_dict(self.data, capture={"interval_seconds": 30})
        newer["cameras"] = new["cameras"]
        self.write(newer)
        self.assertTrue(self.reload(state, watcher))
        self.assertEqual(state.status.writes, writes)

    def test_a_removed_camera_leaves_the_file(self):
        both = cfg_dict(self.data)
        both["cameras"] = both["cameras"] + [dict(both["cameras"][0], name="back")]
        self.write(both)
        state, watcher = self.started()
        state.status.failed("back", "write_failed", OSError(errno.ENOSPC, "x"), "x")
        path = common.capture_status_path(state.rt.cfg)
        self.assertIn("back", common.read_capture_status(state.rt.cfg))      # precondition
        self.write(cfg_dict(self.data))
        self.assertTrue(self.reload(state, watcher))
        self.assertEqual(list(json.loads(path.read_text())["cameras"]), ["front"])


# ===================================================================== D3

class SaveErrorInAvailability(WebEnv):
    def test_latest_carries_the_save_error_without_detail(self):
        cfg = base_config(self.data)
        del cfg["webapp"]["config_passcode_hash"]
        self.write_config(cfg)
        loaded = common.load_config(str(self.config_path))
        status = common.CaptureStatus(loaded, ["front"])
        status.failed("front", "write_failed", OSError(errno.ENOSPC, "x"), "secret detail /tmp/x")
        self.assertIn("detail", json.loads(common.capture_status_path(loaded).read_text())["cameras"]["front"])
        body = self.client().get("/api/availability?days=1").get_json()
        err = body["latest"]["front"]["save_error"]
        self.assertEqual(set(err), {"reason", "problem", "since"})
        self.assertEqual((err["reason"], err["problem"]), ("write_failed", "disk_full"))
        self.assertNotIn("secret", json.dumps(body))
        self.assertEqual(body["attention"]["disk_full_mb"], 500)
        self.assertEqual(body["attention"]["heavy_day_pct"], 100)

    def test_no_status_file_means_no_save_error_and_no_error(self):
        cfg = base_config(self.data)
        del cfg["webapp"]["config_passcode_hash"]
        self.write_config(cfg)
        self.assertFalse((self.data / "capture_status.json").exists())
        res = self.client().get("/api/availability?days=1")
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("save_error", res.get_json()["latest"]["front"])

    def test_a_corrupt_or_old_version_file_is_ignored(self):
        cfg = base_config(self.data)
        del cfg["webapp"]["config_passcode_hash"]
        self.write_config(cfg)
        (self.data / "capture_status.json").write_text(
            json.dumps({"version": 0, "cameras": {"front": {"state": "failing", "reason": "write_failed",
                                                            "problem": "disk_full", "since": "x"}}}))
        res = self.client().get("/api/availability?days=1")
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("save_error", res.get_json()["latest"]["front"])
        (self.data / "capture_status.json").write_text("{corrupt")
        res = self.client().get("/api/availability?days=1")
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("save_error", res.get_json()["latest"]["front"])


class NewSettings(unittest.TestCase):
    def problems(self, **web):
        cfg = {"cameras": [{"name": "front", "host": "h", "channel": 0, "username": "u", "password": "${X}"}],
               "capture": {"interval_seconds": 60}, "storage": {"root": "/x"},
               "daily_video": {}, "yearly": {}, "webapp": web}
        return config_validation.validate_config(cfg)

    def test_defaults_and_limits(self):
        self.assertEqual(common.WEBAPP_SETTINGS["attention_disk_full_mb"], (500, 50, 50000))
        self.assertEqual(common.WEBAPP_SETTINGS["attention_heavy_day_pct"], (100, 0, 500))

    def test_validation_accepts_the_edges_and_rejects_outside(self):
        for key, (_d, lo, hi) in (("attention_disk_full_mb", (0, 50, 50000)),
                                  ("attention_heavy_day_pct", (0, 0, 500))):
            for ok in (lo, hi):
                self.assertEqual(self.problems(**{key: ok}), [], (key, ok))
            for bad in (lo - 1, hi + 1, "5", True, 1.5):
                self.assertTrue(any(key in p for p in self.problems(**{key: bad})), (key, bad))

    def test_a_hand_edited_bad_value_serves_the_default(self):
        cfg = {"webapp": {"attention_disk_full_mb": 1, "attention_heavy_day_pct": 9999}}
        self.assertEqual(common.webapp_setting(cfg, "attention_disk_full_mb"), 500)
        self.assertEqual(common.webapp_setting(cfg, "attention_heavy_day_pct"), 100)
        self.assertEqual(common.webapp_setting({"webapp": {"attention_heavy_day_pct": 0}},
                                               "attention_heavy_day_pct"), 0)      # off is a valid value

    def test_documented_in_the_example_config_and_the_page(self):
        example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
        app_js = (ROOT / "webapp/static/js/app.js").read_text(encoding="utf-8")
        for key in ("attention_disk_full_mb", "attention_heavy_day_pct"):
            self.assertIn(f"# {key}:", example)
            self.assertIn(f'intField("webapp.{key}", lim("{key}"))', app_js)


# ===================================================================== D4

class CapturedToday(Tmp):
    NOW = dt.datetime(2026, 12, 14, 19, 39)
    DAY = NOW.date()

    def setUp(self):
        super().setUp()
        self.cfg = cfg_for(self.root, cameras=("front",))
        self.cfg["capture"]["timezone"] = "UTC"
        self.cam = self.cfg["cameras"][0]

    def frames(self, seconds, date=None):
        d = self.root / "snapshots" / "front" / (date or self.DAY).isoformat()
        d.mkdir(parents=True, exist_ok=True)
        for sec in seconds:
            (d / f"{sec // 3600:02d}{sec % 3600 // 60:02d}{sec % 60:02d}.jpg").write_bytes(b"J")

    def report(self, now=None, date=None):
        return availability.camera_day_report(self.cfg, self.cam, date or self.DAY, UTC, now)

    def test_the_incident_shape_does_not_read_100_percent(self):
        # 10 s burst frames until 13:50, then the disk filled: nothing until 19:39.
        self.frames(range(0, 13 * 3600 + 50 * 60 + 1, 10))
        rep = self.report(self.NOW)
        self.assertEqual(rep["expected"], 1179)
        self.assertGreater(rep["captured"], rep["expected"])                  # precondition: bursts outnumber the schedule
        self.assertEqual(len(rep["gaps"]), 1)                                 # precondition: the hole was found
        self.assertEqual(rep["gaps"][0]["start"], 13 * 3600 + 51 * 60)
        self.assertEqual(rep["missed"], rep["gaps"][0]["missed"])
        self.assertEqual(rep["on_schedule"], rep["expected"] - rep["missed"])
        self.assertAlmostEqual(rep["availability_pct"], 70.6, delta=1.0)
        # What the old formula said, for the record: min(captured, expected) / expected.
        self.assertEqual(round(100 * min(rep["captured"], rep["expected"]) / rep["expected"], 1), 100.0)

    def test_a_stretch_of_only_burst_frames_counts_as_covered(self):
        self.frames(range(0, 19 * 3600 + 39 * 60, 10))                        # a frame every 10 s all day
        rep = self.report(self.NOW)
        self.assertEqual(rep["gaps"], [])                                     # precondition
        self.assertEqual(rep["availability_pct"], 100.0)
        self.assertEqual(rep["missed"], 0)

    def test_a_pause_is_not_missing(self):
        self.frames(range(0, 13 * 3600 + 50 * 60 + 1, 10))
        ep = lambda h, m: int(dt.datetime(2026, 12, 14, h, m, tzinfo=UTC).timestamp())  # noqa: E731
        control.pause_camera(self.cfg, "front", None, now=ep(13, 51))
        control.resume_camera(self.cfg, "front", now=ep(19, 25))
        rep = self.report(self.NOW)
        self.assertEqual(len(rep["gaps"]), 1)                                 # precondition: only the unpaused tail is a gap
        self.assertEqual(rep["gaps"][0]["start"], 19 * 3600 + 25 * 60)
        self.assertLess(rep["expected"], 1179)                                # the pause came out of the schedule too
        self.assertEqual(rep["on_schedule"], rep["expected"] - rep["missed"])
        self.assertGreater(rep["availability_pct"], 97.0)

    def test_a_day_with_no_frames_at_all_is_zero(self):
        (self.root / "snapshots" / "front" / self.DAY.isoformat()).mkdir(parents=True)
        rep = self.report(self.NOW)
        self.assertEqual(rep["captured"], 0)
        self.assertEqual(rep["availability_pct"], 0.0)

    def test_video_source_days_are_unchanged(self):
        old = self.DAY - dt.timedelta(days=9)
        video = self.root / "videos" / "front" / "daily" / f"{old.isoformat()}.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"x")
        with mock.patch.object(availability, "probe_frame_count", return_value=100):
            rep = self.report(date=old)
            self.assertEqual(rep["source"], "video")                          # precondition
            self.assertEqual((rep["captured"], rep["on_schedule"], rep["missed"]), (100, 100, 1340))
            self.assertEqual(rep["availability_pct"], round(100 * 100 / 1440, 1))
        with mock.patch.object(availability, "probe_frame_count", return_value=5000):
            self.assertEqual(self.report(date=old)["availability_pct"], 100.0)   # the old clamp still holds

    def test_an_unknown_day_stays_unknown(self):
        rep = self.report(date=self.DAY - dt.timedelta(days=30))
        self.assertEqual((rep["captured"], rep["on_schedule"], rep["missed"], rep["availability_pct"]),
                         (None, None, None, None))

    def test_entries_cached_by_the_old_formula_are_recomputed_once(self):
        today = self.DAY
        yesterday = today - dt.timedelta(days=1)
        self.frames(range(0, 12 * 3600, 60), date=yesterday)
        first = availability.report(self.cfg, days=2, tz=UTC, today=today)
        key = f"{yesterday.isoformat()}|front"
        path = availability.cache_path(self.cfg)
        entries = json.loads(path.read_text())["entries"]
        self.assertEqual(entries[key]["fp"]["v"], availability.CACHE_SCHEMA)
        # Rewrite the entry as the old build wrote it: no version, and the old answer.
        old_fp = {k: v for k, v in entries[key]["fp"].items() if k != "v"}
        stale = dict(entries[key]["report"], availability_pct=100.0)
        path.write_text(json.dumps({"entries": {key: {"fp": old_fp, "report": stale}}}))
        again = availability.report(self.cfg, days=2, tz=UTC, today=today)
        self.assertNotEqual(again["days"][1]["cameras"][0]["availability_pct"], 100.0)   # recomputed
        self.assertEqual(again["days"][1], first["days"][1])
        self.assertEqual(json.loads(path.read_text())["entries"][key]["fp"]["v"], availability.CACHE_SCHEMA)
        # And a current entry is a hit (the version does not defeat the cache).
        marked = dict(json.loads(path.read_text())["entries"][key])
        marked["report"] = dict(marked["report"], interval_seconds=12345)
        path.write_text(json.dumps({"entries": {key: marked}}))
        self.assertEqual(availability.report(self.cfg, days=2, tz=UTC, today=today)["days"][1]["cameras"][0]
                         ["interval_seconds"], 12345)


# ===================================================================== D5

class HeavyDay(Tmp):
    TODAY = dt.date(2026, 12, 14)

    def setUp(self):
        super().setUp()
        self.cfg = cfg_for(self.root, cameras=("front", "back", "garden"))

    def day(self, date, snap_gb=None, daily_gb=0.0, event_gb=0.0, cams=3):
        for cam in self.cfg["cameras"][:cams]:
            name = cam["name"]
            if snap_gb is not None:
                sparse(self.root / "snapshots" / name / date / "120000.jpg", snap_gb / 3 * GB)
            if daily_gb:
                sparse(self.root / "videos" / name / "daily" / f"{date}.mp4", daily_gb / 3 * GB)
            if event_gb:
                sparse(self.root / "videos" / name / "events" / f"{date}_storm-1.mp4", event_gb / 3 * GB)

    def test_the_heaviest_complete_day_is_found_with_clips_dailies_and_snapshots(self):
        self.day("2026-12-11", snap_gb=9.0, daily_gb=1.0)
        self.day("2026-12-12", snap_gb=12.0, daily_gb=1.5, event_gb=0.5)
        self.day("2026-12-13", snap_gb=25.0, daily_gb=3.9, event_gb=3.0)
        self.day("2026-12-14", snap_gb=40.0)                                  # today: still filling, not counted
        heavy = storage_stats._heavy_day(self.cfg, today=self.TODAY)
        self.assertEqual(heavy["date"], "2026-12-13")
        self.assertAlmostEqual(heavy["gb"], 31.9, places=1)

    def test_a_day_without_a_snapshot_folder_does_not_count_and_the_window_is_14_days(self):
        self.day("2026-12-12", snap_gb=5.0)
        self.day("2026-12-10", daily_gb=50.0, event_gb=50.0)                  # frames pruned: not a measure
        self.day("2026-11-20", snap_gb=80.0)                                  # older than 14 days
        heavy = storage_stats._heavy_day(self.cfg, today=self.TODAY)
        self.assertEqual(heavy["date"], "2026-12-12")                         # precondition: both traps exist on disk
        self.assertAlmostEqual(heavy["gb"], 5.0, places=1)
        self.assertIsNone(storage_stats._heavy_day(cfg_for(self.tmp / "empty", cameras=("front",)), today=self.TODAY))

    def test_compute_stats_stores_it_with_the_history_days(self):
        self.day((dt.date.today() - dt.timedelta(days=1)).isoformat(), snap_gb=2.0)
        with disk(100, 50.0):
            stats = storage_stats.compute_stats(self.cfg)
        self.assertEqual(stats["system"]["heavy_day"]["date"], (dt.date.today() - dt.timedelta(days=1)).isoformat())
        self.assertIn("history_days", stats["system"])
        self.assertEqual(stats["system"]["disk_free_gb"], 50.0)               # one implementation: live_disk

    def test_singular_and_plural_durations(self):
        self.assertEqual(storage_stats._human_duration(1.0), "~1 day")
        self.assertEqual(storage_stats._human_duration(1.2), "~1 day")
        self.assertEqual(storage_stats._human_duration(2.0), "~2 days")
        self.assertEqual(storage_stats._human_duration(1 / 24), "~1 hour")
        self.assertEqual(storage_stats._human_duration(0.5), "~12 hours")
        self.assertEqual(storage_stats._human_duration(0.0), "~0 hours")
        self.assertEqual(storage_stats._human_duration(90), "~3 months")
        self.assertEqual(storage_stats._human_duration(1000), "~2.7 years")


if __name__ == "__main__":
    unittest.main()
