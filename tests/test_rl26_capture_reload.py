"""Tests for RL-26: capture picks up config.yaml changes without a restart
(stdlib unittest; no network, no real sleeping, no broker).

    python -m unittest discover -s tests -v

The loop runs against a fake clock: sleeping advances it, and a hook can edit
the config file at a chosen sleep, so "within one slice" is measured in
simulated seconds rather than waited for.
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import capture  # noqa: E402
import common  # noqa: E402
import config_validation  # noqa: E402
import events  # noqa: E402
import mqtt_publisher  # noqa: E402
from webapp import app as webapp  # noqa: E402


def cfg_dict(root, **over):
    cfg = {
        "cameras": [{"name": "front", "host": "192.168.1.20", "channel": 0,
                     "username": "admin", "password": "${REOLINK_PASSWORD}"}],
        "capture": {"interval_seconds": 60},
        "storage": {"root": str(root)},
        "daily_video": {},
        "yearly": {},
    }
    cfg.update(over)
    return cfg


class StopLoop(BaseException):
    """Raised from the fake clock to leave capture.loop's `while True`."""


class Env(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.path = self.tmp / "config.yaml"
        self._n = 0
        env = mock.patch.dict(os.environ, {"REOLINK_PASSWORD": "x"})
        env.start()
        self.addCleanup(env.stop)
        # The snapshot resolution check (RL-46) asks each camera for its stream
        # sizes at start and on reload; these tests have no camera to ask.
        sizes = mock.patch.object(capture, "load_expected_sizes", return_value={})
        sizes.start()
        self.addCleanup(sizes.stop)
        self.write(cfg_dict(self.data))

    def write(self, cfg, text=None):
        """Write config.yaml with a strictly newer mtime each time, so two quick
        writes never share a signature."""
        self._n += 1
        self.path.write_text(text if text is not None
                             else yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        ns = 1_700_000_000_000_000_000 + self._n * 10_000_000_000
        os.utime(self.path, ns=(ns, ns))

    def started(self):
        """(state, watcher) as capture.loop builds them at startup."""
        cfg = common.load_config(str(self.path))
        state = capture.LoopState(capture.build_runtime(cfg))
        watcher = capture.ConfigWatcher(self.path, common.config_signature(self.path))
        return state, watcher

    def reload(self, state, watcher):
        with mock.patch.object(capture, "start_mqtt"), mock.patch.object(capture, "stop_mqtt"):
            return capture.reload_config(state, watcher)


class FakeClock:
    """Stands in for the `time` module inside capture."""

    def __init__(self, start, on_sleep=None):
        self.now = start
        self.sleeps = []
        self.on_sleep = on_sleep

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if self.on_sleep:
            self.on_sleep(self, len(self.sleeps))
        self.now += seconds


class Build(Env):
    """build_runtime is the one path from config to working state."""

    def test_startup_and_reload_both_go_through_build_runtime(self):
        edit_at = {}

        def on_sleep(clock, n):
            if n == 2:
                edit_at["t"] = clock.now
                self.write(cfg_dict(self.data, capture={"interval_seconds": 30}))
            if n == 5:
                raise StopLoop

        clock = FakeClock(60_000 * 60 + 10, on_sleep)
        with mock.patch.object(capture, "build_runtime",
                               wraps=capture.build_runtime) as spy, \
                mock.patch.object(capture, "run_once"), \
                mock.patch.object(capture, "prune_old_snapshots"), \
                mock.patch.object(capture, "time", clock), \
                self.assertRaises(StopLoop):
            capture.loop(common.load_config(str(self.path)), str(self.path),
                         common.config_signature(self.path))
        # Startup, then exactly one reload: both built through the same function.
        self.assertEqual(spy.call_count, 2)
        self.assertEqual(spy.call_args_list[0].args[0]["capture"]["interval_seconds"], 60)
        self.assertEqual(spy.call_args_list[1].args[0]["capture"]["interval_seconds"], 30)
        # The status file reflects the reload (startup wrote it first).
        self.assertEqual(common.read_capture_config({"storage": {"root": self.data}})["event"],
                         "reload")

    def test_startup_writes_the_status_file_with_the_loaded_signature(self):
        sig = common.config_signature(self.path)

        def on_sleep(clock, n):
            raise StopLoop

        with mock.patch.object(capture, "time", FakeClock(60_000, on_sleep)), \
                mock.patch.object(capture, "start_mqtt"), \
                self.assertRaises(StopLoop):
            capture.loop(common.load_config(str(self.path)), str(self.path), sig)
        status = common.read_capture_config({"storage": {"root": self.data}})
        self.assertEqual(status["event"], "startup")
        self.assertEqual(status["signature"], list(sig))
        self.assertEqual(status["changed_sections"], [])

    def test_same_config_gives_equal_derived_state(self):
        cfg = common.load_config(str(self.path))
        cfg["cameras"].append({"name": "back", "host": "192.168.1.21", "channel": 0,
                               "username": "admin", "password": "x", "interval_seconds": 30,
                               "events_enabled": False,
                               "daylight_window": {"enabled": True, "mode": "night"}})
        a, b = capture.build_runtime(cfg), capture.build_runtime(cfg)
        self.assertEqual(a.intervals, {"front": 60, "back": 30})   # reached, not empty
        self.assertEqual(a.intervals, b.intervals)
        self.assertEqual(a.events_on, {"front": True, "back": False})
        self.assertEqual(a.events_on, b.events_on)
        self.assertEqual({n: w.mode for n, w in a.windows.items()},
                         {n: w.mode for n, w in b.windows.items()})
        self.assertTrue(a.windows["back"].night)
        self.assertEqual(a.tz_key, b.tz_key)


class Latency(Env):
    def run_loop(self, start, edit_on_sleep, stop_on_sleep, new_interval=30):
        captures, edit_at, reload_at = [], {}, {}
        real_reload = capture.reload_config

        def spy_reload(state, watcher):
            changed = real_reload(state, watcher)
            if changed:
                reload_at["t"] = clock.now
            return changed

        def on_sleep(c, n):
            if n == edit_on_sleep:
                edit_at["t"] = c.now
                self.write(cfg_dict(self.data, capture={"interval_seconds": new_interval}))
            if n == stop_on_sleep:
                raise StopLoop

        clock = FakeClock(start, on_sleep)
        with mock.patch.object(capture, "run_once",
                               side_effect=lambda cfg, cond, win, tz, due, sizes=None, status=None:
                               captures.append((clock.now, cfg["capture"]["interval_seconds"]))), \
                mock.patch.object(capture, "prune_old_snapshots"), \
                mock.patch.object(capture, "reload_config", spy_reload), \
                mock.patch.object(capture, "time", clock), \
                mock.patch.object(capture, "start_mqtt"), \
                self.assertRaises(StopLoop):
            capture.loop(common.load_config(str(self.path)), str(self.path),
                         common.config_signature(self.path))
        return captures, edit_at, reload_at, clock

    def test_a_change_is_picked_up_within_one_slice_and_the_next_slot_uses_it(self):
        base = 1_000 * 60            # a minute boundary
        captures, edit_at, reload_at, clock = self.run_loop(
            base + 10, edit_on_sleep=2, stop_on_sleep=9)
        self.assertIn("t", reload_at, "the reload was never reached")
        self.assertLessEqual(reload_at["t"] - edit_at["t"], capture.CONFIG_POLL_SECONDS)
        # Slots stay on the wall clock: the first frame after the edit is the
        # next 30 s boundary (60 s would have been base + 60).
        self.assertEqual(captures[0], (base + 30, 30))
        self.assertTrue(all(t % 30 == 0 for t, _ in captures), captures)
        self.assertTrue(all(s <= capture.CONFIG_POLL_SECONDS for s in clock.sleeps),
                        clock.sleeps)

    def test_sleep_slicing_does_not_shift_capture_times(self):
        base = 1_000 * 60
        captures, _, _, _ = self.run_loop(base + 7, edit_on_sleep=99, stop_on_sleep=40)
        self.assertGreaterEqual(len(captures), 2)       # reached
        self.assertTrue(all(t % 60 == 0 for t, _ in captures), captures)

    def test_a_change_landing_in_the_final_slice_does_not_cost_a_frame(self):
        base = 1_000 * 60
        # base+57 -> slices of 3 s to base+60: the edit lands as the last slice runs.
        captures, _, reload_at, _ = self.run_loop(base + 57, edit_on_sleep=1, stop_on_sleep=6)
        self.assertEqual(captures[0][0], base + 60)          # the frame was still taken
        # ...and the change is picked up straight after it, not a slice later.
        self.assertEqual(reload_at["t"], base + 60)
        self.assertEqual(captures[0][1], 60)                 # that frame ran on the old config


class BadConfig(Env):
    def test_startup_runs_on_an_invalid_config_but_warns_with_the_problems(self):
        bad = cfg_dict(self.data)
        bad["cameras"][0]["password"] = "literal-secret"     # validate_config refuses this
        self.write(bad)
        with self.assertLogs("capture", "WARNING") as logs:
            cfg = capture.load_startup_config(str(self.path))
        self.assertEqual(cfg["cameras"][0]["name"], "front")  # still started on it
        text = "\n".join(logs.output)
        self.assertIn("live reloads are refused", text)
        self.assertIn("cameras[0].password", text)            # names the actual problem

    def test_startup_on_a_valid_config_is_quiet(self):
        with mock.patch.object(capture.log, "warning") as warn:
            capture.load_startup_config(str(self.path))
        self.assertFalse([c for c in warn.call_args_list if "problem" in str(c)])

    def test_main_loads_through_load_startup_config(self):
        self.assertIn("cfg = load_startup_config(config_path)",
                      Path(capture.__file__).read_text(encoding="utf-8"))

    def test_bad_file_keeps_old_runtime_logs_once_per_signature_and_recovers(self):
        state, watcher = self.started()
        old = state.rt
        good_sig = watcher.sig

        def attempt():
            with self.assertLogs("capture", "ERROR") as logs:
                changed = self.reload(state, watcher)
                # assertLogs needs one record; pad so a quiet call doesn't fail it
                capture.log.error("sentinel")
            return changed, [r for r in logs.records if r.getMessage() != "sentinel"]

        self.write(None, text="cameras: [\n  not closed")
        changed, recs = attempt()
        self.assertFalse(changed)
        self.assertEqual(len(recs), 1)                       # reached, logged once
        self.assertIs(state.rt, old)
        self.assertNotEqual(watcher.bad_sig, None)
        self.assertEqual(watcher.sig, good_sig)
        changed, recs = attempt()                            # same bad signature
        self.assertFalse(changed)
        self.assertEqual(recs, [])                           # not logged again

        # A different bad file (fails validation, not YAML) is a new signature.
        self.write(cfg_dict(self.data, capture={"interval_seconds": 5}))
        changed, recs = attempt()
        self.assertFalse(changed)
        self.assertEqual(len(recs), 1)
        self.assertIn("at least", recs[0].getMessage())
        self.assertIs(state.rt, old)

        # A literal camera password fails validation: validate runs on the RAW
        # yaml (a loaded one would have the ${VAR} already swapped for the secret).
        bad = cfg_dict(self.data)
        bad["cameras"][0]["password"] = "hunter2"
        self.write(bad)
        changed, recs = attempt()
        self.assertFalse(changed)
        self.assertEqual(len(recs), 1)

        # An unset ${VAR} is SystemExit inside load_config; it is caught too.
        gone = cfg_dict(self.data)
        gone["cameras"][0]["password"] = "${RL26_NOT_SET}"
        self.write(gone)
        changed, recs = attempt()
        self.assertFalse(changed)
        self.assertEqual(len(recs), 1)
        self.assertIs(state.rt, old)

        # Fixed: loads, and is a real change.
        self.write(cfg_dict(self.data, capture={"interval_seconds": 20}))
        self.assertTrue(self.reload(state, watcher))
        self.assertIsNot(state.rt, old)
        self.assertEqual(state.rt.intervals, {"front": 20})
        self.assertIsNone(watcher.bad_sig)

    def test_missing_file_is_not_a_change(self):
        state, watcher = self.started()
        self.path.unlink()
        self.assertFalse(self.reload(state, watcher))
        self.assertIsNone(watcher.bad_sig)


@unittest.skipIf(common.fcntl is None, "flock is POSIX-only")
class HalfWritten(Env):
    def test_reader_waits_for_a_writer_and_never_sees_the_partial_file(self):
        import fcntl
        state, watcher = self.started()
        full = yaml.safe_dump(cfg_dict(self.data, capture={"interval_seconds": 20}),
                              sort_keys=False)
        holder = open(self.path, "r+")
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        holder.truncate(0)
        holder.write("cameras: [\n  half")      # what an unlocked reader would see
        holder.flush()
        result, done = {}, threading.Event()

        def reader():
            result["polled"] = watcher.poll()
            done.set()

        t = threading.Thread(target=reader)
        try:
            t.start()
            self.assertFalse(done.wait(0.5), "poll returned while the writer held the lock")
            holder.seek(0)
            holder.truncate(0)
            holder.write(full)
            holder.flush()
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            holder.close()
        self.assertTrue(done.wait(5))
        t.join()
        self.assertIsNotNone(result["polled"], "reader gave up on the half-written file")
        self.assertEqual(result["polled"][0]["capture"]["interval_seconds"], 20)
        self.assertIsNone(watcher.bad_sig)


class CarryOver(Env):
    def cams(self, *names, **per):
        out = []
        for n in names:
            cam = {"name": n, "host": "192.168.1.20", "channel": 0, "username": "admin",
                   "password": "${REOLINK_PASSWORD}"}
            cam.update(per.get(n, {}))
            out.append(cam)
        return out

    def test_surviving_camera_keeps_state_removed_is_dropped_added_starts_fresh(self):
        night = {"daylight_window": {"enabled": True, "mode": "night"}}
        self.write(cfg_dict(self.data, cameras=self.cams("a", "b", a=night, b=night)))
        state, watcher = self.started()
        due = (capture.local_now(None), capture.local_now(None))
        state.pending_build = {"a": ("2026-01-01", due[0]), "b": ("2026-01-02", due[1])}
        state.last_slot = {"a": 11, "b": 22}
        state.was_in_window = {"a": True, "b": True}
        state.last_prune_day = "keep-me"

        self.write(cfg_dict(self.data, cameras=self.cams("a", "d", a=night)))
        with self.assertLogs("capture", "WARNING") as logs:
            self.assertTrue(self.reload(state, watcher))
        self.assertEqual(state.pending_build, {"a": ("2026-01-01", due[0])})
        self.assertEqual(state.last_slot, {"a": 11})
        self.assertEqual(state.was_in_window, {"a": True})
        self.assertNotIn("d", state.last_slot)                   # added: fresh
        self.assertEqual(state.last_prune_day, "keep-me")
        self.assertEqual(set(state.rt.intervals), {"a", "d"})
        dropped = [m for m in logs.output if "pending night build" in m]
        self.assertEqual(len(dropped), 1)
        self.assertIn("b:", dropped[0])
        self.assertIn("dropped", dropped[0])

    def test_camera_that_leaves_night_mode_forgets_was_in_window_keeps_pending(self):
        night = {"daylight_window": {"enabled": True, "mode": "night"}}
        self.write(cfg_dict(self.data, cameras=self.cams("a", a=night)))
        state, watcher = self.started()
        self.assertTrue(state.rt.windows["a"].night)             # precondition
        state.was_in_window = {"a": True}
        state.pending_build = {"a": ("2026-01-01", capture.local_now(None))}
        self.write(cfg_dict(self.data, cameras=self.cams("a")))
        self.assertTrue(self.reload(state, watcher))
        self.assertFalse(state.rt.windows["a"].night)
        self.assertEqual(state.was_in_window, {})
        self.assertIn("a", state.pending_build)


class Weather(Env):
    """Conditions across a reload. poll_sources is faked: the gust is a fixed
    60 km/h, so whether `wind` is tagged depends only on the configured threshold."""

    def weather_cfg(self, wind_threshold, **extra):
        events_cfg = {"weather_enabled": True, "latitude": 1.0, "longitude": 2.0,
                      "poll_minutes": 5, "wind_gust_kmh": wind_threshold,
                      "burst_tags": ["wind", "storm"], "burst_interval_seconds": 10}
        events_cfg.update(extra)
        return cfg_dict(self.data, events=events_cfg)

    @staticmethod
    def fake_poll(wcfg, ephem_dir):
        tags = {"wind": "gust 60"} if 60 >= wcfg.get("wind_gust_kmh", 1e9) else {}
        return {"weather": {"ok": True, "tags": tags}}

    def test_lowered_wind_threshold_tags_on_the_immediate_refresh(self):
        self.write(self.weather_cfg(80))
        with mock.patch.object(events, "poll_sources", side_effect=self.fake_poll) as poll:
            state, watcher = self.started()
            capture.refresh_conditions(state.rt.conditions)
            self.assertEqual(state.rt.conditions.tags, {})
            self.assertEqual(poll.call_count, 1)
            self.assertEqual(state.rt.conditions.interval(60), 60)
            self.write(self.weather_cfg(40))
            self.assertTrue(self.reload(state, watcher))
            # Straight away: not after the 5-minute poll throttle.
            self.assertEqual(poll.call_count, 2)
            self.assertEqual(set(state.rt.conditions.tags), {"wind"})
            self.assertEqual(state.rt.conditions.interval(60), 10)

    def test_active_burst_survives_a_reload_when_the_source_is_briefly_down(self):
        self.write(self.weather_cfg(40))
        answers = [lambda w, d: self.fake_poll(w, d),
                   lambda w, d: {"weather": {"ok": False, "tags": {}}}]
        with mock.patch.object(events, "poll_sources",
                               side_effect=lambda w, d: answers.pop(0)(w, d)):
            state, watcher = self.started()
            capture.refresh_conditions(state.rt.conditions)
            self.assertEqual(set(state.rt.conditions.tags), {"wind"})   # burst on
            self.write(self.weather_cfg(40, poll_minutes=6))              # unrelated edit
            self.assertTrue(self.reload(state, watcher))
        self.assertEqual(answers, [])                                    # refresh ran
        # The unreachable source is bridged from its carried last answer.
        self.assertEqual(set(state.rt.conditions.tags), {"wind"})
        self.assertEqual(state.rt.conditions.interval(60), 10)

    def test_active_tags_survive_even_if_the_refresh_itself_fails(self):
        self.write(self.weather_cfg(40))
        calls = []

        def poll(w, d):
            calls.append(1)
            if len(calls) > 1:
                raise OSError("disk full")
            return self.fake_poll(w, d)

        with mock.patch.object(events, "poll_sources", side_effect=poll):
            state, watcher = self.started()
            capture.refresh_conditions(state.rt.conditions)
            self.write(self.weather_cfg(40, poll_minutes=6))
            with self.assertLogs("capture", "ERROR"):
                self.assertTrue(self.reload(state, watcher))
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(state.rt.conditions.tags), {"wind"})

    def test_turning_weather_off_does_not_leave_a_burst_stuck_on(self):
        self.write(self.weather_cfg(40))
        with mock.patch.object(events, "poll_sources", side_effect=self.fake_poll):
            state, watcher = self.started()
            capture.refresh_conditions(state.rt.conditions)
            self.assertEqual(set(state.rt.conditions.tags), {"wind"})
            self.write(cfg_dict(self.data, events={"weather_enabled": False}))
            self.assertTrue(self.reload(state, watcher))
        self.assertEqual(state.rt.conditions.tags, {})


class Mqtt(Env):
    def setUp(self):
        super().setUp()
        self.es = mock.patch.object(mqtt_publisher, "ensure_started")
        self.stop = mock.patch.object(mqtt_publisher, "stop_instance")
        self.es, self.stop = self.es.start(), self.stop.start()
        self.addCleanup(mock.patch.stopall)

    def cfg(self, **over):
        c = cfg_dict(self.data, mqtt={"enabled": True, "host": "192.168.1.20"},
                     events={"wind_gust_kmh": 50})
        c.update(over)
        return c

    def go(self, new_cfg, old_cfg=None):
        self.write(old_cfg or self.cfg())
        state, watcher = self.started()
        self.es.reset_mock(), self.stop.reset_mock()
        self.write(new_cfg)
        self.assertTrue(capture.reload_config(state, watcher))   # reached
        return state

    def test_threshold_change_leaves_the_connection_alone(self):
        self.go(self.cfg(events={"wind_gust_kmh": 30}))
        self.stop.assert_not_called()
        self.es.assert_not_called()

    def test_interval_change_leaves_the_connection_alone(self):
        self.go(self.cfg(capture={"interval_seconds": 30}))
        self.stop.assert_not_called()
        self.es.assert_not_called()

    def test_host_change_stops_once_and_starts_once_on_the_new_config(self):
        state = self.go(self.cfg(mqtt={"enabled": True, "host": "192.168.1.21"}))
        self.stop.assert_called_once()
        self.es.assert_called_once()
        get_cfg, get_tz, _ = self.es.call_args.args
        self.assertEqual(get_cfg()["mqtt"]["host"], "192.168.1.21")
        # The getter follows later reloads too, not just this one.
        self.assertIs(get_cfg(), state.rt.cfg)

    def test_camera_rename_restarts(self):
        new = self.cfg()
        new["cameras"][0]["name"] = "porch"
        self.go(new)
        self.stop.assert_called_once()
        self.es.assert_called_once()

    def test_timezone_change_restarts(self):
        self.go(self.cfg(capture={"interval_seconds": 60, "timezone": "America/Chicago"}))
        self.stop.assert_called_once()
        self.es.assert_called_once()

    def test_disabling_stops_without_starting(self):
        self.go(self.cfg(mqtt={"enabled": False, "host": "192.168.1.20"}))
        self.stop.assert_called_once()
        self.es.assert_not_called()

    def test_enabling_starts_without_stopping(self):
        self.go(self.cfg(), old_cfg=self.cfg(mqtt={"enabled": False, "host": "192.168.1.20"}))
        self.stop.assert_not_called()
        self.es.assert_called_once()


class StorageRoot(Env):
    def test_root_change_is_not_applied_warned_and_recorded(self):
        state, watcher = self.started()
        other = self.tmp / "elsewhere"
        self.write(cfg_dict(other, capture={"interval_seconds": 30}))
        with self.assertLogs("capture", "WARNING") as logs:
            self.assertTrue(self.reload(state, watcher))
        self.assertEqual(state.rt.intervals, {"front": 30})        # the rest applied
        self.assertEqual(state.rt.cfg["storage"]["root"], self.data)
        self.assertEqual(state.rt.conditions.log_dir, self.data / "conditions")
        self.assertTrue(any("storage.root changed" in m and "upgrade.sh" in m
                            for m in logs.output), logs.output)
        status = common.read_capture_config(state.rt.cfg)
        self.assertTrue(status["storage_root_pending_restart"])
        self.assertFalse(other.exists())
        # Setting it back clears the flag on the next reload.
        self.write(cfg_dict(self.data, capture={"interval_seconds": 30}))
        self.assertTrue(self.reload(state, watcher))
        self.assertFalse(common.read_capture_config(state.rt.cfg)["storage_root_pending_restart"])


class StatusFile(Env):
    def test_carries_the_loaded_signature_sections_and_time(self):
        state, watcher = self.started()
        self.write(cfg_dict(self.data, capture={"interval_seconds": 30}))
        sig_on_disk = common.config_signature(self.path)
        self.assertTrue(self.reload(state, watcher))
        status = common.read_capture_config(state.rt.cfg)
        self.assertEqual(status["signature"], list(sig_on_disk))
        self.assertEqual(status["changed_sections"], ["capture"])
        self.assertEqual(status["event"], "reload")
        self.assertFalse(status["storage_root_pending_restart"])
        self.assertRegex(status["loaded_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")
        self.assertEqual(watcher.sig, sig_on_disk)
        self.assertEqual([p.name for p in self.data.iterdir() if p.suffix == ".tmp"], [])

    def test_touching_the_file_reloads_and_says_nothing_changed(self):
        state, watcher = self.started()
        self.write(cfg_dict(self.data))
        with self.assertLogs("capture", "INFO") as logs:
            self.assertTrue(self.reload(state, watcher))
        self.assertTrue(any("config reloaded: no section changed" in m for m in logs.output))
        self.assertEqual(common.read_capture_config(state.rt.cfg)["changed_sections"], [])

    def test_log_line_names_the_changed_sections(self):
        state, watcher = self.started()
        self.write(cfg_dict(self.data, capture={"interval_seconds": 30},
                            events={"wind_gust_kmh": 50}))
        with self.assertLogs("capture", "INFO") as logs:
            self.assertTrue(self.reload(state, watcher))
        self.assertTrue(any("config reloaded: capture, events" in m for m in logs.output),
                        logs.output)

    def test_write_failure_never_raises_and_leaves_no_temp_file(self):
        cfg = {"storage": {"root": self.data}}
        with mock.patch.object(common.os, "replace", side_effect=OSError("nope")), \
                self.assertLogs("reolapse.storage", "WARNING"):
            self.assertFalse(common.write_capture_config(cfg, (1, 2, 3), []))
        self.assertEqual(list(self.data.iterdir()), [])
        self.assertIsNone(common.read_capture_config(cfg))

    def test_reader_tolerates_missing_and_garbled_files(self):
        cfg = {"storage": {"root": self.data}}
        self.assertIsNone(common.read_capture_config(cfg))
        (self.data / common.CAPTURE_CONFIG_NAME).write_text("{not json")
        self.assertIsNone(common.read_capture_config(cfg))
        (self.data / common.CAPTURE_CONFIG_NAME).write_text("[1]")
        self.assertIsNone(common.read_capture_config(cfg))


class Shared(Env):
    def test_web_and_capture_share_one_signature_and_one_validator(self):
        self.assertIs(webapp._config_signature, common.config_signature)
        self.assertIs(webapp.validate_config, config_validation.validate_config)
        self.assertIs(capture.validate_config, config_validation.validate_config)
        sig = common.config_signature(self.path)
        self.assertEqual(sig, (self.path.stat().st_mtime_ns, self.path.stat().st_size,
                               self.path.stat().st_ino))
        self.assertIsNone(common.config_signature(self.tmp / "missing.yaml"))

    def test_load_config_without_validate_is_unchanged(self):
        bad = cfg_dict(self.data)
        bad["cameras"][0]["password"] = "hunter2"
        self.write(bad)
        self.assertEqual(common.load_config(str(self.path))["cameras"][0]["password"], "hunter2")
        with self.assertRaises(common.ConfigInvalid):
            common.load_config(str(self.path), validate=config_validation.validate_config)


# ------------------------------------------------ save feedback on the page

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_rl21_ui import Env as WebEnv  # noqa: E402


class SaveFeedback(WebEnv):
    """The old save note was too wordy and nothing said capture had applied
    the change. Now: "Saved.", a restart named only when
    one is needed, and a signature the page polls /api/capture-config for."""

    def save(self, client, edit):
        cfg = client.get("/api/config").get_json()["config"]
        edit(cfg)
        res = client.post("/api/config", json=cfg)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    def test_ordinary_save_is_short_and_names_no_restart(self):
        client = self.client()
        body = self.save(client, lambda c: c["capture"].__setitem__("interval_seconds", 45))
        self.assertEqual(body["note"], "Saved.")
        self.assertEqual(body["restart_needed"], [])
        self.assertEqual(body["signature_key"],
                         webapp.signature_key(common.config_signature(self.config_path)))

    def test_restart_only_settings_are_named(self):
        client = self.client()
        body = self.save(client, lambda c: c["webapp"].__setitem__("workers", 3))
        self.assertEqual(body["restart_needed"], ["webapp.workers"])
        body = self.save(client, lambda c: c["storage"].__setitem__("root", str(self.tmp / "new")))
        # The workers change is still pending: nothing has restarted since.
        self.assertEqual(body["restart_needed"], ["storage.root", "webapp.workers"])
        self.assertIn("upgrade.sh", body["note"])

    def test_pending_restart_survives_a_later_unrelated_save(self):
        # Before: the cue compared with the previous FILE, so the second save
        # reported nothing although the server still ran with the old value.
        client = self.client()
        body = self.save(client, lambda c: c["webapp"].__setitem__("workers", 3))
        self.assertEqual(body["restart_needed"], ["webapp.workers"])
        body = self.save(client, lambda c: c["capture"].__setitem__("interval_seconds", 45))
        self.assertEqual(body["restart_needed"], ["webapp.workers"])

    def test_reverting_to_the_running_value_needs_no_restart(self):
        client = self.client()
        running = client.get("/api/config").get_json()["config"]["webapp"].get("workers")
        self.save(client, lambda c: c["webapp"].__setitem__("workers", 3))
        def revert(c):
            if running is None:
                c["webapp"].pop("workers", None)   # the fixture leaves it unset
            else:
                c["webapp"]["workers"] = running
        body = self.save(client, revert)
        self.assertEqual(body["restart_needed"], [])

    def test_gunicorn_master_values_win_over_the_file(self):
        # A worker respawned after a save reads the NEW file at start; the
        # master's bound values (env) must still be the baseline.
        env = {webapp.RUNNING_WEB_ENV: json.dumps(
            {"host": "127.0.0.1", "port": 8080, "workers": 5, "threads": 4})}
        with mock.patch.dict(os.environ, env):
            client = self.client()
            body = self.save(client, lambda c: c["capture"].__setitem__("interval_seconds", 45))
        self.assertIn("webapp.workers", body["restart_needed"])


    def test_capture_config_endpoint_reports_what_capture_loaded(self):
        client = self.client()
        self.assertEqual(client.get("/api/capture-config").get_json(), {})   # none written yet
        cfg = common.load_config(str(self.config_path))
        sig = common.config_signature(self.config_path)
        self.assertTrue(common.write_capture_config(cfg, sig, ["events"], event="reload"))
        data = client.get("/api/capture-config").get_json()
        self.assertEqual(data["signature_key"], webapp.signature_key(sig))
        self.assertEqual(data["changed_sections"], ["events"])

    def test_capture_config_needs_the_config_login_when_a_passcode_is_set(self):
        client = self.client(config_passcode_hash=webapp.hash_passcode("1234"))
        res = client.get("/api/capture-config")
        self.assertEqual(res.status_code, 401)

    def test_a_failed_reload_after_save_logs_the_reason_but_does_not_return_it(self):
        client = self.client()
        cfg = client.get("/api/config").get_json()["config"]
        with mock.patch.object(webapp, "load_config",
                               side_effect=SystemExit("missing env var SECRET_PATH_/etc/x")) as lc, \
                self.assertLogs("reolapse.web", "ERROR") as logs:
            res = client.post("/api/config", json=cfg)
        lc.assert_called()                                        # the failing reload was reached
        body = res.get_json()
        self.assertIn("could not reload", body["warning"])
        self.assertNotIn("SECRET_PATH", res.get_data(as_text=True))
        self.assertIn("SECRET_PATH", "\n".join(logs.output))

    def test_signature_key_is_a_string_safe_for_javascript(self):
        key = webapp.signature_key((1796608659898634011, 1553, 3264965))
        self.assertEqual(key, "1796608659898634011:1553:3264965")
        self.assertIsNone(webapp.signature_key(None))


class AccentAppliesOnSave(unittest.TestCase):
    """The accent is stamped into <html data-accent> when the page is served,
    so the save handler must switch it itself or the change needs a reload."""

    def setUp(self):
        self.js = (ROOT / "webapp/static/js/app.js").read_text(encoding="utf-8")

    def test_save_applies_the_saved_accent_through_the_shared_mapping(self):
        i = self.js.index("state.cfgSnapshot = M.snapshotConfig(state.configData);\n"
                          "        applyAccent(")
        self.assertGreater(i, self.js.index('saveBtn.onclick'))          # inside the save handler
        self.assertIn('setAttribute("data-accent", M.resolveAccent(name))', self.js)

    def test_hint_no_longer_says_next_page_load(self):
        self.assertNotIn("applies on next page load", self.js)


class MqttDeliberateDisconnect(unittest.TestCase):
    def pub(self, closing):
        pub = mqtt_publisher.Publisher.__new__(mqtt_publisher.Publisher)
        pub._closing = closing
        pub._connected = threading.Event()
        pub._connected.set()
        pub._conn_logged = None
        return pub

    def test_hanging_up_on_purpose_is_info_not_a_warning(self):
        pub = self.pub(closing=True)
        with mock.patch.object(mqtt_publisher.log, "warning") as warn, \
                mock.patch.object(mqtt_publisher.log, "info") as info:
            pub._on_disconnect("192.168.1.20", 1883, "Normal disconnection")
        self.assertFalse(pub._connected.is_set())            # reached
        warn.assert_not_called()
        self.assertTrue(any("settings changed or stopping" in str(c) for c in info.call_args_list))

    def test_an_unexpected_drop_still_warns(self):
        pub = self.pub(closing=False)
        with mock.patch.object(mqtt_publisher.log, "warning") as warn:
            pub._on_disconnect("192.168.1.20", 1883, "Connection lost")
        warn.assert_called_once()

    def test_the_client_callback_goes_through_on_disconnect(self):
        src = Path(mqtt_publisher.__file__).read_text(encoding="utf-8")
        self.assertIn("self._on_disconnect(host, port, reason)", src)

    def test_disconnect_marks_the_hang_up_as_deliberate(self):
        pub = self.pub(closing=False)
        pub._client = mock.MagicMock()
        pub._settings = None
        pub._sig = "x"
        pub._disconnect(publish_offline=False)
        self.assertTrue(pub._closing)


class RunningBaseline(unittest.TestCase):
    def test_env_wins_and_file_fills_in(self):
        raw = {"storage": {"root": "/data"}, "webapp": {"port": 8080, "workers": 2}}
        self.assertEqual(webapp.running_baseline(raw, environ={}),
                         {"storage": {"root": "/data"},
                          "webapp": {"host": None, "port": 8080, "workers": 2, "threads": None}})
        env = {webapp.RUNNING_WEB_ENV: json.dumps({"host": "0.0.0.0", "port": 9000,
                                                   "workers": 4, "threads": 8})}
        got = webapp.running_baseline(raw, environ=env)
        self.assertEqual(got["webapp"]["port"], 9000)
        self.assertEqual(got["storage"]["root"], "/data")

    def test_bad_env_falls_back_and_nothing_known_is_none(self):
        raw = {"webapp": {"port": 8080}}
        self.assertEqual(webapp.running_baseline(raw, environ={webapp.RUNNING_WEB_ENV: "{nope"})
                         ["webapp"]["port"], 8080)
        self.assertIsNone(webapp.running_baseline(None, environ={}))
