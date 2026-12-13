"""Tests for RL-42 + RL-6 phase 2: manual events, pause/resume, "Build now" and
the MQTT command channel (stdlib unittest; no broker, no network, no real sleeping).

    python -m unittest discover -s tests -v

Where a test depends on something having actually happened (an event applied, a
frame skipped, a command rejected), it first asserts the control case: the same
call WITHOUT the guard's trigger does the thing. That is what keeps a guard test
from passing because its precondition never fired.
"""

import datetime as dt
import json
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import availability  # noqa: E402
import build_timelapse as bt  # noqa: E402
import capture  # noqa: E402
import common  # noqa: E402
import config_validation  # noqa: E402
import control  # noqa: E402
import events  # noqa: E402
import mqtt_publisher as mp  # noqa: E402
from webapp import app as webapp  # noqa: E402

NOW = 1_765_000_000          # a fixed "now" for the pure functions


def make_cfg(root, **over):
    cfg = {
        "cameras": [
            {"name": "front-yard", "host": "cam.example", "channel": 0,
             "username": "admin", "password": "${REOLINK_PASSWORD}"},
            {"name": "garden", "host": "cam.example", "channel": 1,
             "username": "admin", "password": "${REOLINK_PASSWORD}"},
            {"name": "hall", "host": "cam.example", "channel": 2,
             "username": "admin", "password": "${REOLINK_PASSWORD}",
             "events_enabled": False},
        ],
        "capture": {"interval_seconds": 60},
        "storage": {"root": Path(root)},
        "daily_video": {},
        "yearly": {},
        "events": {"burst_interval_seconds": 10, "burst_tags": []},
    }
    cfg.update(over)
    return cfg


class Env(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = make_cfg(self.root)

    def start(self, cameras="all", minutes=30, now=NOW, **kw):
        res = control.start_event(self.cfg, cameras, minutes, now=now, **kw)
        self.assertTrue(res["ok"], res)
        return res


# ---------------------------------------------------------------------------
# control.py
# ---------------------------------------------------------------------------

def _writer(args):
    root, n, tag = args
    cfg = make_cfg(root)
    for i in range(n):
        # One event per camera (RL-50), so write the events directly: this test
        # is about the lock, not about which camera is free.
        def add(state, i=i):
            state["events"].append({"id": f"{tag}{i:011x}"[:12], "tag": "manual", "cameras": None,
                                    "started": NOW, "expires": NOW + 300, "source": "web",
                                    "reason": tag, "applied": None})
        control.update(cfg, add, now=NOW)


class ControlFile(Env):
    def test_two_processes_lose_no_update(self):
        ctx = multiprocessing.get_context("fork")
        with ctx.Pool(2) as pool:
            pool.map(_writer, [(str(self.root), 20, "a"), (str(self.root), 20, "b")])
        events_ = control.load(self.cfg)["events"]
        self.assertEqual(len(events_), 40)
        self.assertEqual(len({e["id"] for e in events_}), 40)
        self.assertEqual({e["reason"] for e in events_}, {"a", "b"})   # both writers present

    def test_missing_empty_and_corrupt_read_as_nothing_active(self):
        path = control.control_path(self.cfg)
        self.assertEqual(control.read(self.cfg, NOW)["events"], [])      # missing
        path.write_text("", encoding="utf-8")
        self.assertEqual(control.read(self.cfg, NOW)["events"], [])      # empty
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(control.read(self.cfg, NOW)["events"], [])      # corrupt
        path.write_text("[1, 2]", encoding="utf-8")
        self.assertEqual(control.read(self.cfg, NOW)["paused"], {})      # wrong shape
        # ...and the next write replaces the corrupt file.
        path.write_text("{not json", encoding="utf-8")
        self.start()
        self.assertEqual(len(json.loads(path.read_text())["events"]), 1)

    def test_invalid_entries_are_dropped_not_fatal(self):
        control.control_path(self.cfg).write_text(json.dumps({
            "version": 1,
            "events": [{"id": "../../etc", "started": 1, "expires": NOW + 9},
                       {"id": "0123456789ab", "started": NOW, "expires": "soon"},
                       {"id": "0123456789ab", "started": NOW, "expires": NOW + 60,
                        "cameras": None, "source": "web", "reason": "ok", "applied": None}],
            "paused": {"front-yard": {"since": "x"}, "garden": {"since": NOW, "until": None}},
        }), encoding="utf-8")
        state = control.read(self.cfg, NOW)
        self.assertEqual([e["id"] for e in state["events"]], ["0123456789ab"])
        self.assertEqual(list(state["paused"]), ["garden"])

    def test_expiry_is_ignored_by_readers_and_removed_by_the_next_write(self):
        res = self.start(minutes=5)
        later = NOW + 5 * 60
        self.assertEqual(len(control.read(self.cfg, later - 1)["events"]), 1)   # control
        self.assertEqual(control.read(self.cfg, later)["events"], [])           # expired view
        self.assertEqual(len(control.load(self.cfg)["events"]), 1)              # still on disk
        control.update(self.cfg, lambda s: None, now=later)                     # housekeeping
        self.assertEqual(control.load(self.cfg)["events"], [])
        log_lines = [json.loads(x) for x in
                     (self.root / control.LOG_FILE).read_text().splitlines()]
        stop = [x for x in log_lines if x["event"] == "manual_stop"]
        self.assertEqual(stop[0]["ts"], later)                                   # logged at the end time
        self.assertEqual(stop[0]["id"], res["event"]["id"])

    def test_clamp_and_default(self):
        self.cfg["control"] = {"manual_event_max_minutes": 60, "manual_event_default_minutes": 90}
        ok = self.start(minutes=45)
        self.assertFalse(ok["clamped"])
        self.assertEqual(ok["event"]["expires"] - ok["event"]["started"], 45 * 60)
        control.stop_events(self.cfg, now=NOW)
        big = self.start(minutes=500)
        self.assertTrue(big["clamped"])
        self.assertEqual(big["event"]["expires"] - big["event"]["started"], 60 * 60)
        control.stop_events(self.cfg, now=NOW)
        dflt = self.start(minutes=None)       # default 90 is itself above the cap of 60
        self.assertEqual(dflt["event"]["expires"] - dflt["event"]["started"], 60 * 60)

    def test_bad_minutes_and_cameras_are_refused(self):
        for bad in (0, -5, True, 2.5, "10"):
            self.assertEqual(control.start_event(self.cfg, "all", bad, now=NOW)["code"],
                             "bad_minutes", bad)
        self.assertEqual(control.start_event(self.cfg, ["nope"], 5, now=NOW)["code"], "unknown_camera")
        self.assertEqual(control.start_event(self.cfg, [], 5, now=NOW)["code"], "bad_cameras")
        self.cfg["control"] = {"manual_event_overrides_opt_out": False}
        self.assertEqual(control.start_event(self.cfg, ["hall"], 5, now=NOW)["code"],
                         "no_eligible_camera")          # events_enabled: false, override off
        self.assertEqual(control.load(self.cfg)["events"], [])   # nothing was written

    def test_events_disabled_camera_is_skipped_not_covered(self):
        self.cfg["control"] = {"manual_event_overrides_opt_out": False}
        res = self.start(["front-yard", "hall"])
        self.assertEqual(res["skipped"], ["hall"])
        self.assertEqual(res["event"]["cameras"], ["front-yard"])
        control.stop_events(self.cfg, now=NOW)
        allres = self.start("all")
        self.assertIsNone(allres["event"]["cameras"])
        self.assertEqual(control.covered_cameras(self.cfg, control.read(self.cfg, NOW)["events"]),
                         {"front-yard", "garden"})

    def test_max_active(self):
        self.cfg["control"] = {"manual_event_max_active": 2}
        self.start(["front-yard"]), self.start(["garden"])
        res = control.start_event(self.cfg, ["hall"], 5, now=NOW)
        self.assertEqual(res["code"], "too_many_active")
        self.assertEqual(len(control.load(self.cfg)["events"]), 2)

    def test_sanitize(self):
        self.assertEqual(control.sanitize("lightning 8 km <b>x</b> \"q\" ; $(rm)"),
                         "lightning 8 km bx/b q  rm")   # "/" is allowed
        self.assertEqual(len(control.sanitize("a" * 500)), control.REASON_MAX)
        self.assertEqual(control.sanitize(None), "")
        self.assertEqual(control.sanitize({"a": 1}), "")
        res = self.start(reason="<script>alert(1)</script>")
        self.assertNotIn("<", res["event"]["reason"])
        self.assertNotIn(">", res["event"]["reason"])

    def test_a_leftover_temp_file_is_ignored(self):
        self.start()
        (self.root / "control.json.999.dead.tmp").write_text("{garbage", encoding="utf-8")
        self.assertEqual(len(control.read(self.cfg, NOW)["events"]), 1)

    def test_an_interrupted_write_keeps_the_old_file_and_leaves_no_temp(self):
        self.start(["front-yard"])
        before = control.control_path(self.cfg).read_text()
        with mock.patch.object(control.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                control.start_event(self.cfg, ["garden"], 5, now=NOW)
        self.assertEqual(control.control_path(self.cfg).read_text(), before)
        self.assertEqual([p.name for p in self.root.glob("*.tmp")], [])

    def test_stop_by_id_and_all(self):
        a, b = self.start(["front-yard"]), self.start(["garden"])
        self.assertEqual(control.stop_events(self.cfg, a["event"]["id"], now=NOW), 1)
        self.assertEqual([e["id"] for e in control.load(self.cfg)["events"]], [b["event"]["id"]])
        self.assertEqual(control.stop_events(self.cfg, "ffffffffffff", now=NOW), 0)
        self.assertEqual(control.stop_events(self.cfg, None, now=NOW), 1)

    def test_pause_defaults_clamps_and_resumes(self):
        res = control.pause_camera(self.cfg, "garden", None, now=NOW)
        self.assertEqual(res["until"], NOW + 24 * 3600)
        long = control.pause_camera(self.cfg, "garden", 99 * 60, now=NOW)
        self.assertTrue(long["clamped"])
        self.assertEqual(long["until"], NOW + 24 * 3600)
        self.cfg["control"] = {"pause_max_hours": 0}
        self.assertIsNone(control.pause_camera(self.cfg, "garden", None, now=NOW)["until"])
        self.assertEqual(control.pause_camera(self.cfg, "nope", None, now=NOW)["code"], "unknown_camera")
        self.assertIn("garden", control.read(self.cfg, NOW)["paused"])
        self.assertTrue(control.resume_camera(self.cfg, "garden", now=NOW))
        self.assertFalse(control.resume_camera(self.cfg, "garden", now=NOW))
        self.assertEqual(control.read(self.cfg, NOW)["paused"], {})
        self.cfg["control"] = {}
        control.pause_camera(self.cfg, "garden", 10, now=NOW)
        self.assertEqual(control.read(self.cfg, NOW + 11 * 60)["paused"], {})    # until passed

    def test_validate_settings(self):
        ok = {"control": {"manual_event_default_minutes": 30, "manual_event_max_minutes": 240,
                          "manual_event_max_active": 5, "manual_event_clip": True,
                          "pause_max_hours": 0}}
        self.assertEqual(control.validate_settings(ok["control"]), [])
        for bad in ({"manual_event_max_minutes": 1441}, {"manual_event_max_minutes": 0},
                    {"manual_event_max_active": True}, {"pause_max_hours": -1},
                    {"manual_event_clip": "yes"}, {"manual_event_default_minutes": 1.5}):
            self.assertTrue(control.validate_settings(bad), bad)
        msg = control.validate_settings({"manual_event_default_minutes": 90,
                                         "manual_event_max_minutes": 60})
        self.assertEqual(len(msg), 1)
        self.assertIn("must not be larger", msg[0])
        self.assertTrue(control.validate_settings("x"))

    def test_validate_config_reaches_control_and_mqtt_keys(self):
        base = yaml.safe_load("""
cameras: [{name: a, host: h, channel: 0, username: u, password: "${P}"}]
capture: {interval_seconds: 60}
storage: {root: /x}
daily_video: {}
yearly: {}
""")
        self.assertEqual(config_validation.validate_config(base), [])
        bad = dict(base, control={"manual_event_max_minutes": 5000},
                   mqtt={"commands_enabled": "yes", "command_rate_per_minute": 0})
        problems = config_validation.validate_config(bad)
        self.assertTrue(any("control.manual_event_max_minutes" in p for p in problems), problems)
        self.assertTrue(any("mqtt.commands_enabled" in p for p in problems), problems)
        self.assertTrue(any("command_rate_per_minute" in p for p in problems), problems)

    def test_poll_constant_matches_capture(self):
        self.assertEqual(control.CAPTURE_POLL_SECONDS, capture.CONFIG_POLL_SECONDS)

    def test_history_log_records_start_stop_pause_resume(self):
        res = self.start(["front-yard"], reason="x")
        control.pause_camera(self.cfg, "garden", None, now=NOW + 1)
        control.resume_camera(self.cfg, "garden", now=NOW + 2)
        control.stop_events(self.cfg, res["event"]["id"], now=NOW + 3)
        lines = [json.loads(x) for x in (self.root / control.LOG_FILE).read_text().splitlines()]
        self.assertEqual([x["event"] for x in lines],
                         ["manual_start", "pause", "resume", "manual_stop"])
        self.assertEqual(lines[0]["camera"], "front-yard")
        self.assertEqual([x["ts"] for x in lines], [NOW, NOW + 1, NOW + 2, NOW + 3])


# ---------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------

class ConditionsWithManual(Env):
    def conditions(self):
        return capture.Conditions(self.cfg)

    def log_lines(self):
        out = []
        for f in sorted((self.root / "conditions").glob("*.jsonl")):
            out += [json.loads(x) for x in f.read_text().splitlines()]
        return out

    def test_manual_works_with_every_tag_source_off(self):
        cond = self.conditions()
        self.assertFalse(cond.enabled)                      # precondition: no weather/lunar/season
        cond.refresh()
        self.assertEqual(cond.tags, {})
        self.assertEqual(self.log_lines(), [])              # legacy: nothing to say, nothing logged
        res = self.start(minutes=30, now=int(time.time()), reason="lightning")
        cond.refresh()
        self.assertEqual(set(cond.tags), {"manual"})
        self.assertEqual(cond.tags["manual"], "lightning")
        lines = self.log_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["tags"], ["manual"])
        self.assertNotIn("scope", lines[0])                 # all cameras: no scope
        applied = control.load(self.cfg)["events"][0]["applied"]
        self.assertIsNotNone(applied)                        # capture acknowledged it
        self.assertEqual(res["event"]["applied"], None)      # (and it was not before)

    def test_not_throttled_by_poll_minutes(self):
        self.cfg["events"].update({"weather_enabled": True, "poll_minutes": 60})
        cond = self.conditions()
        with mock.patch.object(events, "poll_sources", return_value={}) as poll:
            cond.refresh()
            self.assertEqual(poll.call_count, 1)
            self.start(minutes=30, now=int(time.time()))
            cond.refresh()
            self.assertEqual(poll.call_count, 1)             # throttled: no second poll...
            self.assertIn("manual", cond.tags)               # ...yet the event applied

    def test_a_failing_weather_poll_does_not_hold_back_a_manual_event(self):
        self.cfg["events"]["weather_enabled"] = True
        cond = self.conditions()
        self.start(minutes=30, now=int(time.time()))
        with mock.patch.object(events, "poll_sources", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                cond.refresh()
        self.assertIn("manual", cond.tags)

    def test_burst_interval_only_for_covered_cameras(self):
        cond = self.conditions()
        base = {"front-yard": 60, "garden": 60, "hall": 60}
        self.start(["front-yard"], now=int(time.time()))
        cond.refresh()

        def eff(name):
            return cond.interval(base[name], capture.camera_events_enabled(self.cfg, self.cfg["cameras"][
                ["front-yard", "garden", "hall"].index(name)]), name)

        self.assertEqual(eff("front-yard"), 10)              # covered: bursts
        self.assertEqual(eff("garden"), 60)                  # not covered
        self.assertEqual(eff("hall"), 60)                    # events_enabled: false
        # `manual` listed in burst_tags must not burst a camera it does not cover.
        self.cfg["events"]["burst_tags"] = ["manual"]
        self.assertEqual(eff("garden"), 60)
        self.assertEqual(eff("front-yard"), 10)

    def test_an_event_for_every_camera_still_spares_events_disabled_cameras(self):
        cond = self.conditions()
        self.start("all", now=int(time.time()))
        cond.refresh()
        self.assertEqual(cond.interval(60, True, "garden"), 10)
        self.assertEqual(cond.interval(60, False, "hall"), 60)
        self.assertEqual(cond.manual_cams, {"front-yard", "garden"})   # precondition: "all" is not hall
        self.assertEqual(cond.interval(60, False, "hall"), 60)
        # RL-50: a camera that IS in the covered set bursts even with events off
        # (a named opted-out camera); the covered set, not the flag, decides.
        cond.manual_cams = {"hall"}
        self.assertEqual(cond.interval(60, False, "hall"), 10)

    def test_expiry_clears_the_tag_and_logs_the_end(self):
        cond = self.conditions()
        now = int(time.time())
        self.start(minutes=1, now=now - 59)                  # one second left
        cond.refresh()
        self.assertIn("manual", cond.tags)
        with mock.patch.object(capture.time, "time", return_value=now + 5):
            cond.refresh()
        self.assertEqual(cond.tags, {})
        self.assertEqual([x["tags"] for x in self.log_lines()], [["manual"], []])
        self.assertEqual(control.load(self.cfg)["events"], [])   # capture removed it

    def test_restart_with_a_live_event_resumes_it(self):
        now = int(time.time())
        self.start(minutes=30, now=now)
        first = self.conditions()
        first.refresh()
        restarted = self.conditions()                        # fresh process: _known is None
        restarted.refresh()
        self.assertIn("manual", restarted.tags)
        self.assertTrue(restarted.interval(60, True, "garden") == 10)

    def test_restart_after_an_event_ended_while_capture_was_down_closes_the_log(self):
        now = int(time.time())
        self.start(minutes=1, now=now - 600)                 # ended 9 minutes ago
        # What the previous run logged while it was alive:
        d = self.root / "conditions"
        d.mkdir()
        (d / f"{dt.date.today().isoformat()}.jsonl").write_text(json.dumps(
            {"ts": "2026-12-01 10:00:00", "tags": ["manual"], "detail": {"manual": "x"}}) + "\n")
        cond = self.conditions()
        cond.refresh()
        self.assertEqual(cond.tags, {})
        self.assertEqual(self.log_lines()[-1]["tags"], [])   # the open span is closed

    def test_scope_change_logs_a_new_line(self):
        cond = self.conditions()
        now = int(time.time())
        self.start(["front-yard"], now=now)
        cond.refresh()
        cond.refresh()                                       # unchanged: no new line
        self.assertEqual(len(self.log_lines()), 1)
        self.assertEqual(self.log_lines()[0]["scope"], {"manual": ["front-yard"]})
        self.start(["garden"], now=now)
        cond.refresh()
        lines = self.log_lines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["scope"], {"manual": ["front-yard", "garden"]})
        control.stop_events(self.cfg, now=now)
        self.start("all", now=now)                           # now every camera: scope dropped
        cond.refresh()
        self.assertNotIn("scope", self.log_lines()[-1])
        self.assertEqual(len(self.log_lines()), 3)

    def test_weather_tags_and_manual_coexist_and_adopt_keeps_the_log_quiet(self):
        self.cfg["events"].update({"weather_enabled": True, "force_tags": ["storm"]})
        cond = self.conditions()
        with mock.patch.object(events, "poll_sources", return_value={}):
            self.start(minutes=30, now=int(time.time()))
            cond.refresh()
            self.assertEqual(set(cond.tags), {"storm", "manual"})
            n = len(self.log_lines())
            new = self.conditions()
            new.adopt(cond)
            new.refresh()
        self.assertEqual(len(self.log_lines()), n)           # a reload is not a change


class FakeClock:
    def __init__(self, start):
        self.t = float(start)
        self.hook = None
        self.slept = []

    def time(self):
        return self.t

    def sleep(self, secs):
        self.slept.append(secs)
        self.t += secs
        if self.hook:
            self.hook(len(self.slept))


class ControlPickup(Env):
    def test_a_new_event_is_noticed_within_one_poll_slice(self):
        clock = FakeClock(1_800_000_007)
        ctl = capture.ControlWatcher()
        ctl.prime(self.cfg)
        state = mock.Mock(rt=mock.Mock(cfg=self.cfg))
        started = {}

        def hook(n):
            if n == 2 and "t" not in started:
                started["t"] = clock.t
                control.start_event(self.cfg, "all", 5, now=int(clock.t))

        clock.hook = hook
        with mock.patch.object(capture, "time", clock):
            stopped = capture.wait_for_next_tick(60, lambda: capture.try_control(state, ctl))
        self.assertIn("t", started)                           # the hook fired (precondition)
        self.assertTrue(stopped)
        self.assertLessEqual(clock.t - started["t"], capture.CONFIG_POLL_SECONDS)

    def test_without_a_change_the_wait_runs_to_the_tick(self):
        clock = FakeClock(1_800_000_007)
        ctl = capture.ControlWatcher()
        ctl.prime(self.cfg)
        state = mock.Mock(rt=mock.Mock(cfg=self.cfg))
        with mock.patch.object(capture, "time", clock):
            self.assertFalse(capture.wait_for_next_tick(60, lambda: capture.try_control(state, ctl)))
        self.assertGreater(len(clock.slept), 3)

    def test_an_event_ending_is_noticed_without_a_file_change(self):
        now = int(time.time())
        self.start(minutes=1, now=now - 55)                   # five seconds left
        ctl = capture.ControlWatcher()
        ctl.prime(self.cfg)
        self.assertFalse(ctl.changed(self.cfg, now=now))
        self.assertTrue(ctl.changed(self.cfg, now=now + 6))

    def test_control_check_never_raises(self):
        ctl = mock.Mock()
        ctl.changed.side_effect = RuntimeError("boom")
        self.assertFalse(capture.try_control(mock.Mock(), ctl))


class PauseSkipsCapture(Env):
    def run_once(self, conditions=None):
        with mock.patch.object(capture, "take_snapshot",
                               return_value=(Path("x.jpg"), 4096)) as snap, \
                mock.patch.object(capture, "record_capture_miss") as miss, \
                mock.patch.object(capture, "ptz_at_home", return_value=True):
            capture.run_once(self.cfg, conditions, {}, None)
        return snap, miss

    def test_pause_skips_before_any_network_call_and_records_no_miss(self):
        snap, miss = self.run_once()
        self.assertEqual([c.args[0]["name"] for c in snap.call_args_list],
                         ["front-yard", "garden", "hall"])     # control: all three are captured
        control.pause_camera(self.cfg, "garden", None)
        snap, miss = self.run_once()
        self.assertEqual([c.args[0]["name"] for c in snap.call_args_list], ["front-yard", "hall"])
        miss.assert_not_called()

    def test_a_pause_that_fails_to_read_does_not_stop_capture(self):
        with mock.patch.object(control, "paused_cameras", side_effect=RuntimeError("x")):
            snap, _ = self.run_once()
        self.assertEqual(snap.call_count, 3)

    def test_manual_tag_is_on_the_frames_of_covered_cameras_only(self):
        cond = capture.Conditions(self.cfg)
        self.start(["front-yard"], now=int(time.time()))
        cond.refresh()
        snap, _ = self.run_once(cond)
        tags = {c.args[0]["name"]: c.args[5] for c in snap.call_args_list}
        self.assertEqual(tags["front-yard"], ["manual"])
        self.assertEqual(tags["garden"], [])


# ---------------------------------------------------------------------------
# spans, clips, daily video
# ---------------------------------------------------------------------------

def write_log(root, day, *entries):
    d = Path(root) / "conditions"
    d.mkdir(exist_ok=True)
    (d / f"{day}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


DAY = dt.date(2026, 12, 1)


class ScopedSpans(Env):
    def scoped(self):
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 10:00:00", "tags": ["manual"], "detail": {},
                   "scope": {"manual": ["front-yard"]}},
                  {"ts": "2026-12-01 10:30:00", "tags": [], "detail": {}})

    def test_scoped_entry_counts_only_for_listed_cameras(self):
        self.scoped()
        span = (dt.datetime(2026, 12, 1, 10, 0), dt.datetime(2026, 12, 1, 10, 30))
        self.assertEqual(bt.tag_spans(self.cfg, DAY, "manual", camera="front-yard"), [span])
        self.assertEqual(bt.tag_spans(self.cfg, DAY, "manual", camera="garden"), [])
        self.assertEqual(bt.tag_spans(self.cfg, DAY, "manual"), [span])   # no camera: scope ignored

    def test_legacy_lines_without_scope_cover_every_camera(self):
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 10:00:00", "tags": ["storm"], "detail": {}},
                  {"ts": "2026-12-01 10:30:00", "tags": [], "detail": {}})
        for cam in ("front-yard", "garden", None):
            self.assertEqual(len(bt.tag_spans(self.cfg, DAY, "storm", camera=cam)), 1, cam)

    def test_a_scope_for_one_tag_does_not_limit_another(self):
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 10:00:00", "tags": ["manual", "storm"], "detail": {},
                   "scope": {"manual": ["front-yard"]}},
                  {"ts": "2026-12-01 10:30:00", "tags": [], "detail": {}})
        self.assertEqual(len(bt.tag_spans(self.cfg, DAY, "storm", camera="garden")), 1)
        self.assertEqual(bt.tag_spans(self.cfg, DAY, "manual", camera="garden"), [])

    def test_a_span_open_at_midnight_carries_its_scope_into_the_next_day(self):
        write_log(self.root, "2026-11-30",
                  {"ts": "2026-11-30 23:50:00", "tags": ["manual"], "detail": {},
                   "scope": {"manual": ["front-yard"]}})
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 00:10:00", "tags": [], "detail": {}})
        self.assertEqual(len(bt.tag_spans(self.cfg, DAY, "manual", camera="front-yard")), 1)
        self.assertEqual(bt.tag_spans(self.cfg, DAY, "manual", camera="garden"), [])

    def test_frames_outside_spans_is_per_camera(self):
        self.scoped()
        frames = [Path(f"{h:02d}1500.jpg") for h in (9, 10, 11)]          # 10:15 is inside
        kept_front = bt.frames_outside_spans(self.cfg, DAY, frames, ["manual"], "front-yard")
        kept_garden = bt.frames_outside_spans(self.cfg, DAY, frames, ["manual"], "garden")
        self.assertEqual([f.stem for f in kept_front], ["091500", "111500"])
        self.assertEqual(len(kept_garden), 3)

    def test_daily_exclusion_includes_manual_under_the_same_rules(self):
        cam = self.cfg["cameras"][0]
        self.assertIn("manual", bt.daily_exclusion_tags(self.cfg, cam))
        self.assertEqual(bt.daily_exclusion_tags(self.cfg, self.cfg["cameras"][2]), [])   # events off
        self.cfg["cameras"][0]["include_events_in_daily"] = True
        self.assertEqual(bt.daily_exclusion_tags(self.cfg, cam), [])

    def test_clip_names_and_per_camera_scope(self):
        self.scoped()
        built = []
        frames = [Path(f"10{m:02d}00.jpg") for m in range(0, 30, 5)]
        with mock.patch.object(bt, "build_video",
                               side_effect=lambda fr, out, **kw: built.append(out)), \
                mock.patch.object(bt, "day_frames", return_value=frames), \
                mock.patch.object(bt, "usable_frames", side_effect=lambda fr, what: fr), \
                mock.patch.object(bt, "apply_resolution_policy",
                                  side_effect=lambda cfg, fr, what: (fr, None)), \
                mock.patch.object(bt, "season_metadata", return_value={}):
            bt.build_event_videos(self.cfg, DAY)
        self.assertEqual([(p.parent.parent.name, p.name) for p in built],
                         [("front-yard", "2026-12-01_manual.mp4")])    # not garden, not hall

    def test_second_span_gets_a_numbered_clip(self):
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 10:00:00", "tags": ["manual"], "detail": {}},
                  {"ts": "2026-12-01 10:05:00", "tags": [], "detail": {}},
                  {"ts": "2026-12-01 14:00:00", "tags": ["manual"], "detail": {}},
                  {"ts": "2026-12-01 14:05:00", "tags": [], "detail": {}})
        built = []
        frames = [Path("100100.jpg"), Path("140100.jpg")]
        with mock.patch.object(bt, "build_video",
                               side_effect=lambda fr, out, **kw: built.append(out.name)), \
                mock.patch.object(bt, "day_frames", return_value=frames), \
                mock.patch.object(bt, "usable_frames", side_effect=lambda fr, what: fr), \
                mock.patch.object(bt, "apply_resolution_policy",
                                  side_effect=lambda cfg, fr, what: (fr, None)), \
                mock.patch.object(bt, "season_metadata", return_value={}):
            bt.build_event_videos(self.cfg, DAY, "front-yard")
        self.assertEqual(built, ["2026-12-01_manual.mp4", "2026-12-01_manual-2.mp4"])

    def test_two_events_closer_than_the_gap_merge_into_one_clip(self):
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 10:00:00", "tags": ["manual"], "detail": {}},
                  {"ts": "2026-12-01 10:05:00", "tags": [], "detail": {}},
                  {"ts": "2026-12-01 10:15:00", "tags": ["manual"], "detail": {}},
                  {"ts": "2026-12-01 10:20:00", "tags": [], "detail": {}})
        self.assertEqual(len(bt.tag_spans(self.cfg, DAY, "manual", camera="garden")), 1)

    def test_clip_setting_off_removes_the_tag_from_the_clip_list_only(self):
        self.assertEqual(events.effective_tags(self.cfg, "video_tags"), ["manual"])
        self.cfg["control"] = {"manual_event_clip": False}
        self.assertEqual(events.effective_tags(self.cfg, "video_tags"), [])
        built = []
        self.scoped()
        with mock.patch.object(bt, "build_video", side_effect=lambda *a, **k: built.append(1)), \
                mock.patch.object(bt, "day_frames", return_value=[Path("101000.jpg")]), \
                mock.patch.object(bt, "season_metadata", return_value={}):
            bt.build_event_videos(self.cfg, DAY)
        self.assertEqual(built, [])
        # No clip, so the frames stay in the daily video (they'd be in no video otherwise).
        self.assertNotIn("manual", bt.daily_exclusion_tags(self.cfg, self.cfg["cameras"][0]))
        self.cfg["control"] = {"manual_event_clip": True}
        self.assertIn("manual", bt.daily_exclusion_tags(self.cfg, self.cfg["cameras"][0]))

    def test_manual_is_not_duplicated_when_already_listed(self):
        self.cfg["events_video"] = {"tags": ["storm", "manual"]}
        self.assertEqual(events.effective_tags(self.cfg, "video_tags"), ["storm", "manual"])


# ---------------------------------------------------------------------------
# availability
# ---------------------------------------------------------------------------

class PausedAvailability(Env):
    UTC = dt.timezone.utc

    def epoch(self, h, m=0):
        return int(dt.datetime(2026, 12, 1, h, m, tzinfo=self.UTC).timestamp())

    def frames(self, skip=range(10, 12)):
        d = self.root / "snapshots" / "garden" / "2026-12-01"
        d.mkdir(parents=True)
        for h in range(24):
            if h in skip:
                continue
            for m in range(60):
                (d / f"{h:02d}{m:02d}00.jpg").write_bytes(b"x")

    def report(self):
        return availability.camera_day_report(self.cfg, self.cfg["cameras"][1], DAY, self.UTC)

    def pause_two_hours(self):
        control.pause_camera(self.cfg, "garden", None, now=self.epoch(10))
        control.resume_camera(self.cfg, "garden", now=self.epoch(12))

    def test_a_paused_interval_is_not_expected(self):
        cam = self.cfg["cameras"][1]
        self.assertEqual(availability.expected_ticks(self.cfg, cam, DAY, self.UTC), 1440)   # control
        self.pause_two_hours()
        self.assertEqual(availability.expected_ticks(self.cfg, cam, DAY, self.UTC), 1320)

    def test_a_paused_day_reads_complete_and_an_unpaused_outage_still_reads_as_a_gap(self):
        self.frames()
        outage = self.report()                               # same frames, nothing paused
        self.assertEqual(len(outage["gaps"]), 1)             # precondition: the hole is seen
        self.assertLess(outage["availability_pct"], 100)
        self.pause_two_hours()
        paused = self.report()
        self.assertEqual(paused["gaps"], [])
        self.assertEqual(paused["availability_pct"], 100.0)
        self.assertEqual(paused["expected"], 1320)

    def test_a_pause_still_running_runs_to_now(self):
        control.pause_camera(self.cfg, "garden", None, now=self.epoch(10))
        spans = control.pause_epoch_spans(self.cfg, "garden", now=self.epoch(14))
        self.assertEqual(spans, [(self.epoch(10), self.epoch(14))])

    def test_a_pause_changes_a_closed_days_fingerprint(self):
        cam = self.cfg["cameras"][1]
        before = availability.fingerprint(self.cfg, cam, DAY)
        self.pause_two_hours()
        self.assertNotEqual(availability.fingerprint(self.cfg, cam, DAY)["paused"], before["paused"])


# ---------------------------------------------------------------------------
# MQTT
# ---------------------------------------------------------------------------

def mqtt_cfg(root, **mqtt):
    cfg = make_cfg(root)
    cfg["cameras"] = [{"name": "Front-Yard"}, {"name": "back"},
                      {"name": "hall", "events_enabled": False}]
    cfg["mqtt"] = dict({"enabled": True, "host": "broker.example", "node_id": "reolapse",
                        "commands_enabled": True}, **mqtt)
    return cfg


class Commands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = mqtt_cfg(self.root)
        self.settings, err = mp.parse_settings(self.cfg["mqtt"])
        self.assertIsNone(err)
        self.sent, self.woke, self.clock = [], [], [1000.0]
        self.handler = mp.CommandHandler(
            lambda: self.cfg, lambda: None,
            lambda topic, payload, retain: self.sent.append((topic, payload, retain)),
            lambda: self.woke.append(1), clock=lambda: self.clock[0])

    T = "reolapse/reolapse/cmd/"

    def send(self, leaf, payload, retain=False, settings=None):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload)
        if isinstance(payload, str):
            payload = payload.encode()
        return self.handler.handle(settings or self.settings, self.T + leaf, payload, retain)

    def events(self):
        return control.load(self.cfg)["events"]

    def queued(self):
        """The build requests on disk, as the runner would read them."""
        out = []
        for path in common.pending_build_requests(self.cfg):
            req, problem = common.read_build_request(self.cfg, path)
            self.assertIsNone(problem, path)
            out.append(req)
        return out

    # -- event ---------------------------------------------------------------

    def test_a_valid_event_starts_and_publishes_a_non_retained_result(self):
        res = self.send("event", {"minutes": 10, "camera": "all", "reason": "lightning 8 km"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0]["source"], "mqtt")
        self.assertEqual(self.events()[0]["reason"], "lightning 8 km")
        topic, payload, retain = self.sent[-1]
        self.assertEqual(topic, "reolapse/reolapse/cmd/result")
        self.assertFalse(retain)
        self.assertEqual(json.loads(payload)["command"], "event")
        self.assertEqual(json.loads(payload)["id"], res["id"])
        self.assertTrue(self.woke)

    def test_camera_by_name_or_slug_exactly(self):
        self.assertTrue(self.send("event", {"camera": "front_yard"})["ok"])      # the slug
        self.assertEqual(self.events()[0]["cameras"], ["Front-Yard"])
        self.assertTrue(self.send("event", {"camera": "back"})["ok"])            # the name
        for bad in ("front", "FRONT_YARD", "Front-Yard ", "*", "", None, 5, ["back"]):
            res = self.send("event", {"camera": bad})
            self.assertFalse(res["ok"], bad)
            self.assertEqual(res["message"], "unknown camera", bad)
        self.assertEqual(len(self.events()), 2)               # nothing else was created

    def test_rejections(self):
        base_count = len(self.events())
        cases = {
            "payload too large": b"{" + b" " * 600 + b"}",
            "payload is not valid UTF-8": b"\xff\xfe{}",
            "payload is not valid JSON": b"{nope",
            "payload must be a JSON object": b"[1]",
            "unknown key in payload": json.dumps({"minutes": 5, "evil": 1}).encode(),
            "minutes must be a whole number above zero": json.dumps({"minutes": True}).encode(),
        }
        for message, payload in cases.items():
            res = self.send("event", payload)
            self.assertFalse(res["ok"], message)
            self.assertEqual(res["message"], message)
        for bad in (True, False, 2.5, 10.0, "10", -3, 0, None, [5]):
            res = self.send("event", {"minutes": bad})
            self.assertFalse(res["ok"], bad)
            self.assertEqual(res["message"], "minutes must be a whole number above zero", bad)
        self.assertFalse(self.send("event", {"reason": 5})["ok"])
        self.assertFalse(self.send("event", b"")["ok"])                    # event needs an object
        self.assertEqual(len(self.events()), base_count)                   # none of them started
        self.assertTrue(self.send("event", {"minutes": 5})["ok"])          # control: a good one does

    def test_results_never_echo_the_payload(self):
        marker = "ZZ-secret-marker"
        for payload in ({"camera": marker}, {marker: 1}, {"reason": 5, "minutes": marker}):
            self.send("event", payload)
        self.send("event", marker.encode())
        self.assertTrue(self.sent)
        self.assertTrue(all(marker not in p for _t, p, _r in self.sent))

    def test_clamp_is_reported_not_rejected(self):
        self.cfg["control"] = {"manual_event_max_minutes": 60}
        res = self.send("event", {"minutes": 600})
        self.assertTrue(res["ok"])
        self.assertTrue(res["clamped"])
        self.assertEqual(self.events()[0]["expires"] - self.events()[0]["started"], 3600)
        self.assertFalse(self.send("event", {"minutes": 5}).get("clamped"))

    def test_events_disabled_camera_is_reported_skipped_or_refused(self):
        res = self.send("event", {"camera": "all"})
        self.assertTrue(res["ok"])
        self.assertIsNone(self.events()[0]["cameras"])                    # hall is just not covered
        self.cfg["control"] = {"manual_event_overrides_opt_out": False}
        refused = self.send("event", {"camera": "hall"})
        self.assertFalse(refused["ok"])

    def test_too_many_active(self):
        self.cfg["control"] = {"manual_event_max_active": 1}
        self.assertTrue(self.send("event", {"minutes": 5})["ok"])
        res = self.send("event", {"minutes": 5})
        self.assertFalse(res["ok"])
        self.assertIn("too many", res["message"])

    # -- the security boundary -----------------------------------------------

    def test_retained_messages_are_ignored(self):
        self.assertIsNone(self.send("event", {"minutes": 5}, retain=True))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.sent, [])                                    # no result either
        self.assertTrue(self.send("event", {"minutes": 5})["ok"])          # control: same message, not retained

    def test_unknown_topics_are_ignored(self):
        for topic in ("reolapse/reolapse/cmd/config", "reolapse/reolapse/cmd/event/extra",
                      "reolapse/other/cmd/event", "homeassistant/status", "#"):
            self.assertIsNone(self.handler.handle(self.settings, topic, b"{}", False), topic)
        self.assertEqual(self.sent, [])

    def test_rate_limit_drops_the_excess_and_logs_once_a_minute(self):
        settings = dict(self.settings, command_rate=3)
        results = [self.send("event_stop", b"", settings=settings) for _ in range(3)]
        self.assertTrue(all(r and r["ok"] for r in results))
        with self.assertLogs("reolapse.mqtt", "WARNING") as logs:
            dropped = [self.send("event_stop", b"", settings=settings) for _ in range(10)]
        self.assertEqual(dropped, [None] * 10)
        self.assertEqual(len(logs.records), 1)                             # ONE line, not ten
        self.assertEqual(len(self.sent), 3)                                # nothing published for drops
        self.clock[0] += 61                                                # the window moves on
        self.assertTrue(self.send("event_stop", b"", settings=settings)["ok"])

    def test_rejected_messages_count_against_the_rate(self):
        settings = dict(self.settings, command_rate=2)
        self.send("event", b"garbage", settings=settings)
        self.send("event", b"garbage", settings=settings)
        self.assertIsNone(self.send("event", {"minutes": 5}, settings=settings))

    # -- stop / build / pause ------------------------------------------------

    def test_event_stop(self):
        a = self.send("event", {"minutes": 5, "camera": "back"})
        self.assertTrue(self.send("event", {"minutes": 5, "camera": "Front-Yard"})["ok"])
        self.assertEqual(len(self.events()), 2)                            # precondition: both running
        self.assertTrue(self.send("event_stop", {"id": a["id"]})["ok"])
        self.assertEqual(len(self.events()), 1)
        self.assertFalse(self.send("event_stop", {"id": a["id"]})["ok"])   # already gone
        self.assertFalse(self.send("event_stop", {"id": "../x"})["ok"])
        self.assertFalse(self.send("event_stop", {"extra": 1})["ok"])
        self.assertTrue(self.send("event_stop", b"")["ok"])                # empty = stop all
        self.assertEqual(self.events(), [])

    def test_pause_switch(self):
        topic = "reolapse/reolapse/front_yard/cmd/pause"
        res = self.handler.handle(self.settings, topic, b"ON", False)
        self.assertTrue(res["ok"])
        self.assertIn("Front-Yard", control.read(self.cfg)["paused"])
        self.assertFalse(self.handler.handle(self.settings, topic, b"on", False)["ok"])
        self.assertFalse(self.handler.handle(self.settings, topic, b"MAYBE", False)["ok"])
        self.assertIn("Front-Yard", control.read(self.cfg)["paused"])      # a bad payload changed nothing
        self.assertTrue(self.handler.handle(self.settings, topic, b"OFF", False)["ok"])
        self.assertEqual(control.read(self.cfg)["paused"], {})
        self.assertIsNone(self.handler.handle(self.settings, topic, b"ON", True))   # retained

    def test_build_is_queued_once_when_idle_and_refused_when_busy(self):
        res = self.send("build", {})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["message"], "build queued")
        today = common.local_today(None).isoformat()
        self.assertEqual([(r["kind"], r["date"], r["camera"], r["source"]) for r in self.queued()],
                         [("daily", today, None, "mqtt")])
        again = self.send("build", {})                                      # same request
        self.assertEqual((again["ok"], again["message"]), (True, "build already queued"))
        self.assertEqual(len(self.queued()), 1)
        (self.root / "build_status.json").write_text(
            json.dumps({"state": "running", "heartbeat_epoch": time.time()}))
        busy = self.send("build", {"camera": "back"})
        self.assertFalse(busy["ok"])
        self.assertIn("busy", busy["message"])
        self.assertEqual(len(self.queued()), 1)                             # nothing added

    def test_build_for_one_camera_and_bad_camera(self):
        self.assertTrue(self.send("build", {"camera": "back"})["ok"])
        self.assertEqual([r["camera"] for r in self.queued()], ["back"])
        self.assertFalse(self.send("build", {"camera": "nope"})["ok"])
        self.assertFalse(self.send("build", {"x": 1})["ok"])
        self.assertEqual(len(self.queued()), 1)

    def test_build_never_runs_an_encode_in_capture(self):
        # RL-45: only the build runner encodes. A retained message is ignored.
        with mock.patch("subprocess.Popen") as popen:
            handler = mp.CommandHandler(lambda: self.cfg, lambda: None, lambda *a: None, lambda: None)
            self.assertTrue(handler.handle(self.settings, self.T + "build", b"{}", False)["ok"])
            self.assertIsNone(handler.handle(self.settings, self.T + "build", b"{}", True))
        popen.assert_not_called()
        self.assertEqual(len(self.queued()), 1)

    def test_a_full_queue_or_unwritable_queue_gives_a_fixed_phrase(self):
        with mock.patch.object(mp, "queue_build", side_effect=common.BuildQueueFull("200 queued")):
            res = self.send("build", {})
        self.assertEqual((res["ok"], res["message"]), (False, "busy: too many builds are already queued"))
        with mock.patch.object(mp, "queue_build", side_effect=OSError("/secret/path denied")), \
                self.assertLogs("reolapse.mqtt", "ERROR"):
            res = self.send("build", {})
        self.assertEqual((res["ok"], res["message"]), (False, "could not queue the build"))
        self.assertNotIn("secret", json.dumps(res))

    def test_an_unwritable_state_gives_a_fixed_failure_phrase(self):
        with mock.patch.object(control, "update", side_effect=OSError("/secret/path denied")):
            res = self.send("event", {"minutes": 5})
        self.assertFalse(res["ok"])
        self.assertNotIn("secret", json.dumps(res))

    # -- settings, topics, discovery -----------------------------------------

    def test_commands_default_off_and_only_the_birth_topic_is_subscribed(self):
        raw = dict(self.cfg["mqtt"])
        del raw["commands_enabled"]
        settings, _ = mp.parse_settings(raw)
        self.assertFalse(settings["commands_enabled"])
        discovery = mp.build_discovery(settings, mp.configured_cameras(self.cfg), "1")
        self.assertFalse([t for t in discovery if "/button/" in t or "/switch/" in t])
        self.assertFalse([t for t in discovery if "manual_active" in t])
        self.assertEqual(self.subscriptions(settings), ["homeassistant/status"])

    def test_non_true_values_do_not_enable_commands(self):
        for value in ("true", 1, "yes", None):
            settings, _ = mp.parse_settings(dict(self.cfg["mqtt"], commands_enabled=value))
            self.assertFalse(settings["commands_enabled"], value)

    def test_enabling_commands_changes_the_connection_signature(self):
        on = mp.conn_signature(self.settings)
        off, _ = mp.parse_settings(dict(self.cfg["mqtt"], commands_enabled=False))
        self.assertNotEqual(on, mp.conn_signature(off))

    def test_enabled_subscribes_to_exactly_the_command_topics(self):
        subs = self.subscriptions(self.settings)
        self.assertEqual(sorted(subs), sorted([
            "homeassistant/status",
            "reolapse/reolapse/cmd/event", "reolapse/reolapse/cmd/event_stop",
            "reolapse/reolapse/cmd/build",
            "reolapse/reolapse/front_yard/cmd/pause", "reolapse/reolapse/back/cmd/pause",
            "reolapse/reolapse/hall/cmd/pause"]))
        self.assertFalse([t for t in subs if "#" in t or "+" in t])

    def subscriptions(self, settings):
        """Run Publisher._open against a fake paho client and fire on_connect."""
        pub = mp.Publisher(lambda: self.cfg, lambda: None)
        fake = mock.MagicMock()
        client_mod = mock.MagicMock(Client=lambda **kw: fake)
        mqtt_mod = mock.MagicMock(client=client_mod)
        with mock.patch.dict(sys.modules, {"paho": mock.MagicMock(mqtt=mqtt_mod),
                                           "paho.mqtt": mqtt_mod,
                                           "paho.mqtt.client": client_mod}):
            pub._settings = settings
            pub._open(settings, mp.conn_signature(settings))
        reason = mock.Mock(is_failure=False)
        fake.on_connect(fake, None, {}, reason)
        self.fake = fake
        return [c.args[0] for c in fake.subscribe.call_args_list]

    def test_on_message_passes_the_retain_flag_to_the_handler(self):
        self.subscriptions(self.settings)
        msg = mock.Mock(topic=self.T + "event", payload=b'{"minutes": 5}', retain=True)
        self.fake.on_message(self.fake, None, msg)
        self.assertEqual(self.events(), [])
        msg.retain = False
        self.fake.on_message(self.fake, None, msg)
        self.assertEqual(len(self.events()), 1)

    def test_discovery_when_enabled(self):
        d = mp.build_discovery(self.settings, mp.configured_cameras(self.cfg), "1")
        by = {t.split("/", 2)[1]: [] for t in d}
        for t in d:
            by[t.split("/", 2)[1]].append(t)
        self.assertEqual(len(by["switch"]), 3)
        self.assertEqual(len(by["button"]), 3)
        sw = d["homeassistant/switch/reolapse/front_yard_paused/config"]
        self.assertEqual(sw["command_topic"], "reolapse/reolapse/front_yard/cmd/pause")
        self.assertEqual((sw["payload_on"], sw["payload_off"]), ("ON", "OFF"))
        self.assertFalse(sw["retain"])
        self.assertNotIn("homeassistant/button/reolapse/record_now/config", d)
        rec = d["homeassistant/button/reolapse/start_event/config"]
        self.assertEqual(rec["name"], "Start on-demand event")
        self.assertEqual(rec["command_topic"], "reolapse/reolapse/cmd/event")
        self.assertEqual(json.loads(rec["payload_press"]), {"camera": "all"})
        self.assertIn("homeassistant/binary_sensor/reolapse/manual_active/config", d)
        # The new entities are removable like the rest: their state topics are tracked.
        self.assertTrue(mp.owned_topics(sw))

    def test_states_and_the_burst_sensor_follow_a_manual_event(self):
        states = mp.build_states(self.cfg, self.settings, None)
        self.assertEqual(states["reolapse/reolapse/manual_active"], "OFF")
        self.assertEqual(states["reolapse/reolapse/burst_active"], "OFF")
        self.send("event", {"minutes": 5, "camera": "back"})
        control.pause_camera(self.cfg, "Front-Yard", None)
        states = mp.build_states(self.cfg, self.settings, None)
        self.assertEqual(states["reolapse/reolapse/manual_active"], "ON")
        self.assertEqual(states["reolapse/reolapse/burst_active"], "ON")      # no tag source enabled
        self.assertIn("manual", states["reolapse/reolapse/conditions"])
        attrs = json.loads(states["reolapse/reolapse/manual_active_attrs"])
        self.assertEqual(attrs["cameras"], ["back"])
        self.assertEqual(attrs["source"], "mqtt")
        self.assertEqual(states["reolapse/reolapse/camera/front_yard/paused"], "ON")
        self.assertEqual(states["reolapse/reolapse/camera/back/paused"], "OFF")

    def test_current_tags_ignore_a_stale_manual_line_in_the_log(self):
        self.cfg["events"] = {"weather_enabled": True, "burst_tags": []}
        write_log(self.root, "2026-12-01", {"ts": "2026-12-01 10:00:00", "tags": ["manual", "storm"],
                                            "detail": {"manual": "x", "storm": "s"}})
        cond = mp.current_tags(self.cfg)
        self.assertEqual(cond["tags"], ["storm"])                            # manual not live: dropped
        self.send("event", {"minutes": 5})
        self.assertEqual(mp.current_tags(self.cfg)["tags"], ["manual", "storm"])

    def test_state_topics_are_absent_when_commands_are_off(self):
        settings, _ = mp.parse_settings(dict(self.cfg["mqtt"], commands_enabled=False))
        states = mp.build_states(self.cfg, settings, None)
        self.assertFalse([t for t in states if "paused" in t or "manual_active" in t])


# ---------------------------------------------------------------------------
# web
# ---------------------------------------------------------------------------

class WebRoutes(Env):
    PASS = "pw-for-tests"

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.root / "state"),
                                           "REOLINK_PASSWORD": "x"})
        env.start()
        self.addCleanup(env.stop)
        (self.root / "state").mkdir()
        self.cfg["webapp"] = {"config_passcode_hash": webapp.hash_passcode(self.PASS)}
        self.app = webapp.create_app(self.cfg, None)
        self.anon = self.app.test_client()
        self.auth = self.app.test_client()
        res = self.auth.post("/api/auth", json={"passcode": self.PASS})
        self.assertEqual(res.status_code, 200)

    WRITES = (("/api/control/event", {"minutes": 5}), ("/api/control/event/stop", {}),
              ("/api/control/pause", {"camera": "garden"}), ("/api/control/resume", {"camera": "garden"}))

    def test_every_write_needs_the_passcode(self):
        for url, body in self.WRITES:
            self.assertEqual(self.anon.post(url, json=body).status_code, 401, url)
        self.assertEqual(control.load(self.cfg)["events"], [])
        self.assertEqual(control.load(self.cfg)["paused"], {})
        # control: with the session the same calls go through
        self.assertEqual(self.auth.post("/api/control/event", json={"minutes": 5}).status_code, 200)
        self.assertEqual(self.auth.post("/api/control/pause", json={"camera": "garden"}).status_code, 200)
        self.assertEqual(len(control.load(self.cfg)["events"]), 1)
        self.assertIn("garden", control.load(self.cfg)["paused"])

    def test_get_is_open_and_sanitised(self):
        self.auth.post("/api/control/event", json={"minutes": 5, "reason": "<img src=x onerror=1>"})
        res = self.anon.get("/api/control")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(len(data["events"]), 1)
        self.assertNotIn("<", data["events"][0]["reason"])
        self.assertEqual(data["events"][0]["state"], "waiting")      # capture has not acknowledged / seen
        self.assertEqual(data["settings"]["max_minutes"], 240)
        self.assertEqual([c["name"] for c in data["cameras"] if not c["events_enabled"]], ["hall"])
        # capture acknowledging it flips the state
        control.mark_applied(self.cfg, [data["events"][0]["id"]])
        self.assertEqual(self.anon.get("/api/control").get_json()["events"][0]["state"], "active")

    def test_validation_and_limits(self):
        post = lambda body: self.auth.post("/api/control/event", json=body)   # noqa: E731
        self.assertEqual(post({"minutes": 0}).status_code, 400)
        self.assertEqual(post({"minutes": "5"}).status_code, 400)
        self.assertEqual(post({"minutes": True}).status_code, 400)
        self.assertEqual(post({"cameras": ["nope"]}).status_code, 400)
        self.assertEqual(post({"cameras": ["hall"]}).status_code, 200)    # override on: named, taken part
        self.auth.post("/api/control/event/stop", json={})
        self.cfg["control"] = {"manual_event_overrides_opt_out": False}
        self.assertEqual(post({"cameras": ["hall"]}).status_code, 400)    # override off: skipped
        self.cfg["control"] = {}
        self.assertEqual(post({"reason": 5}).status_code, 400)
        big = post({"minutes": 9999, "cameras": ["front-yard"]})
        self.assertEqual(big.status_code, 200)
        self.assertTrue(big.get_json()["clamped"])
        default = post({"cameras": ["garden"]}).get_json()["event"]
        self.assertEqual(default["expires"] - default["started"], 30 * 60)
        self.cfg["control"] = {"manual_event_max_active": 2}
        self.assertEqual(post({"minutes": 5, "cameras": ["hall"]}).status_code, 409)   # 2 already running
        self.assertEqual(self.auth.post("/api/control/event/stop", json={"id": "nothex"}).status_code, 400)
        self.assertEqual(self.auth.post("/api/control/event/stop",
                                        json={"id": "0123456789ab"}).status_code, 404)
        self.assertEqual(self.auth.post("/api/control/event/stop", json={}).get_json()["stopped"], 2)
        self.assertEqual(self.auth.post("/api/control/pause", json={"camera": "nope"}).status_code, 400)
        self.assertEqual(self.auth.post("/api/control/resume", json={"camera": 5}).status_code, 400)

    def test_no_exception_text_reaches_the_response(self):
        with mock.patch.object(control, "update", side_effect=OSError("/very/secret/path")):
            for url, body in self.WRITES[:1] + self.WRITES[2:]:
                res = self.auth.post(url, json=body)
                self.assertEqual(res.status_code, 500, url)
                self.assertNotIn("secret", res.get_data(as_text=True))
        with mock.patch.object(control, "read", side_effect=RuntimeError("/very/secret/path")):
            res = self.anon.get("/api/control")
            self.assertEqual(res.status_code, 500)
            self.assertNotIn("secret", res.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
