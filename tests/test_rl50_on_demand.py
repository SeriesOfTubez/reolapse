"""Tests for RL-50: on-demand events (the tag choice, the opt-out override, one
event per camera, and a weather event starting during an on-demand one).

    python -m unittest discover -s tests -v

Each test first proves its precondition fired (the event was applied, the log
line was written, the busy check saw the automatic tag) and only then asserts the
outcome. Where a guard is the subject, the same call without its trigger is the
control.
"""

import datetime as dt
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_timelapse as bt  # noqa: E402
import capture  # noqa: E402
import control  # noqa: E402
import events  # noqa: E402
import mqtt_publisher as mp  # noqa: E402
from test_rl42_manual_events import DAY, NOW, Env, make_cfg, mqtt_cfg, write_log  # noqa: E402


def cfg_with(root, **over):
    cfg = make_cfg(root)
    cfg["cameras"].append({"name": "shed", "host": "cam.example", "channel": 3,
                           "username": "admin", "password": "${REOLINK_PASSWORD}",
                           "events_enabled": False})
    cfg["events"] = {"burst_interval_seconds": 10, "burst_tags": ["storm"]}
    cfg["events_video"] = {"tags": ["storm", "snow"], "min_frames": 1}
    cfg.update(over)
    return cfg


class Base(Env):
    def setUp(self):
        super().setUp()
        self.cfg = cfg_with(self.root)

    def fresh_frame(self, camera, age=0):
        """A frame for `camera` whose mtime is `age` seconds ago."""
        folder = self.root / "snapshots" / camera / dt.date.today().isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "101500.jpg"
        path.write_bytes(b"x")
        t = time.time() - age
        os.utime(path, (t, t))
        return path

    def log_lines(self):
        out = []
        for f in sorted((self.root / "conditions").glob("*.jsonl")):
            out += [json.loads(x) for x in f.read_text().splitlines()]
        return out


# ---------------------------------------------------------------------------
# control: tags, override
# ---------------------------------------------------------------------------

class Tags(Base):
    def test_event_tags_order_and_contents(self):
        self.assertEqual(control.event_tags(self.cfg), ["manual", "storm", "snow"])   # wind not in video_tags
        self.cfg["events_video"]["tags"] = ["snow", "wind", "storm", "full-moon"]
        self.assertEqual(control.event_tags(self.cfg), ["manual", "storm", "wind", "snow"])
        self.cfg["control"] = {"manual_event_clip": False}
        self.assertEqual(control.event_tags(self.cfg)[0], "manual")       # manual is always allowed
        self.cfg["events_video"]["tags"] = []
        self.assertEqual(control.event_tags(self.cfg), ["manual"])

    def test_start_validates_the_tag_and_never_falls_back(self):
        ok = control.start_event(self.cfg, ["front-yard"], 5, now=NOW, tag="storm")
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["event"]["tag"], "storm")
        self.assertEqual(control.load(self.cfg)["events"][0]["tag"], "storm")       # reached the file
        for bad in ("wind", "full-moon", "../x", "", "Storm", None, 5, ["storm"]):
            res = control.start_event(self.cfg, ["garden"], 5, now=NOW, tag=bad)
            self.assertEqual(res.get("code"), "bad_tag", bad)
        self.assertEqual(len(control.load(self.cfg)["events"]), 1)            # none of them wrote anything
        self.assertTrue(control.start_event(self.cfg, ["garden"], 5, now=NOW)["ok"])   # control: default is manual

    def test_a_file_written_before_tags_loads_as_manual(self):
        control.control_path(self.cfg).write_text(json.dumps({"version": 1, "events": [
            {"id": "0123456789ab", "cameras": None, "started": NOW, "expires": NOW + 600,
             "source": "web", "reason": "", "applied": None}], "paused": {}}), encoding="utf-8")
        self.assertEqual(control.read(self.cfg, NOW)["events"][0]["tag"], "manual")
        control.control_path(self.cfg).write_text(json.dumps({"version": 1, "events": [
            {"id": "0123456789ab", "tag": "../evil", "cameras": None, "started": NOW,
             "expires": NOW + 600}], "paused": {}}), encoding="utf-8")
        self.assertEqual(control.read(self.cfg, NOW)["events"][0]["tag"], "manual")


class Override(Base):
    def test_named_opted_out_camera_takes_part_and_all_does_not(self):
        res = control.start_event(self.cfg, ["hall"], 5, now=NOW)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["event"]["cameras"], ["hall"])
        self.assertEqual(res["skipped"], [])
        self.assertEqual(control.covered_cameras(self.cfg, control.read(self.cfg, NOW)["events"]), {"hall"})
        control.stop_events(self.cfg, now=NOW)
        everyone = control.start_event(self.cfg, "all", 5, now=NOW)
        self.assertIsNone(everyone["event"]["cameras"])
        self.assertEqual(control.covered_cameras(self.cfg, control.read(self.cfg, NOW)["events"]),
                         {"front-yard", "garden"})
        self.assertEqual(everyone["skipped"], ["hall", "shed"])

    def test_override_off_restores_the_old_rule(self):
        self.cfg["control"] = {"manual_event_overrides_opt_out": False}
        mixed = control.start_event(self.cfg, ["front-yard", "hall"], 5, now=NOW)
        self.assertEqual((mixed["ok"], mixed["skipped"], mixed["event"]["cameras"]),
                         (True, ["hall"], ["front-yard"]))
        control.stop_events(self.cfg, now=NOW)
        only = control.start_event(self.cfg, ["hall"], 5, now=NOW)
        self.assertEqual(only["code"], "no_eligible_camera")
        self.assertEqual(only["skipped"], ["hall"])

    def test_the_setting_is_validated_and_defaults_on(self):
        self.assertTrue(control.settings(self.cfg)["manual_event_overrides_opt_out"])
        self.assertEqual(control.validate_settings({"manual_event_overrides_opt_out": False}), [])
        self.assertTrue(control.validate_settings({"manual_event_overrides_opt_out": "no"}))


# ---------------------------------------------------------------------------
# capture: per-camera tag view
# ---------------------------------------------------------------------------

class CaptureScope(Base):
    def conditions(self):
        return capture.Conditions(self.cfg)

    def tags_on_frames(self, cond):
        with mock.patch.object(capture, "take_snapshot", return_value=(Path("x.jpg"), 4096)) as snap, \
                mock.patch.object(capture, "record_capture_miss"), \
                mock.patch.object(capture, "ptz_at_home", return_value=True):
            capture.run_once(self.cfg, cond, {}, None)
        return {c.args[0]["name"]: c.args[5] for c in snap.call_args_list}

    def test_an_on_demand_storm_for_one_camera_bursts_and_tags_only_that_camera(self):
        cond = self.conditions()
        res = control.start_event(self.cfg, ["front-yard"], 30, now=int(time.time()), tag="storm")
        self.assertTrue(res["ok"])
        cond.refresh()
        # preconditions: capture applied the event and wrote the log line
        self.assertIsNotNone(control.load(self.cfg)["events"][0]["applied"])
        self.assertEqual(len(self.log_lines()), 1)
        self.assertIn("storm", cond.tags)
        self.assertEqual(self.log_lines()[0]["scope"], {"storm": ["front-yard"]})
        self.assertEqual(self.log_lines()[0]["on_demand"], {"storm": ["front-yard"]})
        self.assertEqual(cond.interval(60, True, "front-yard"), 10)
        self.assertEqual(cond.interval(60, True, "garden"), 60)           # storm IS a burst tag, but not for garden
        self.assertEqual(cond.interval(60, False, "hall"), 60)
        frames = self.tags_on_frames(cond)
        self.assertEqual(frames["front-yard"], ["storm"])
        self.assertNotIn("storm", frames["garden"])
        self.assertNotIn("storm", frames["hall"])

    def test_an_all_cameras_on_demand_event_leaves_opted_out_cameras_untagged(self):
        cond = self.conditions()
        control.start_event(self.cfg, "all", 30, now=int(time.time()))
        cond.refresh()
        self.assertEqual(len(self.log_lines()), 1)
        self.assertNotIn("scope", self.log_lines()[0])                    # every participating camera: no scope
        frames = self.tags_on_frames(cond)
        self.assertEqual((frames["front-yard"], frames["garden"]), (["manual"], ["manual"]))
        self.assertEqual((frames["hall"], frames["shed"]), ([], []))     # the old manual-only filter, generalised

    def test_weather_storm_plus_an_on_demand_storm_naming_an_opted_out_camera(self):
        self.cfg["events"].update({"weather_enabled": True, "force_tags": ["storm"]})
        cond = self.conditions()
        with mock.patch.object(events, "poll_sources", return_value={}):
            cond.refresh()
            self.assertEqual(len(self.log_lines()), 1)
            self.assertNotIn("scope", self.log_lines()[0])                 # control: weather alone is unscoped
            self.assertEqual(cond.interval(60, False, "hall"), 60)         # opted-out: no weather burst
            control.start_event(self.cfg, ["hall"], 30, now=int(time.time()), tag="storm")
            cond.refresh()
        self.assertEqual(len(self.log_lines()), 2)                         # the change was logged
        entry = self.log_lines()[1]
        self.assertEqual(entry["scope"], {"storm": ["front-yard", "garden", "hall"]})
        self.assertEqual(entry["on_demand"], {"storm": ["hall"]})
        for cam in ("front-yard", "garden", "hall"):
            self.assertEqual(cond.interval(60, cam != "hall", cam), 10, cam)
        self.assertEqual(cond.interval(60, False, "shed"), 60)             # the other opted-out camera: no burst
        frames = self.tags_on_frames(cond)
        self.assertIn("storm", frames["hall"])
        self.assertNotIn("storm", frames["shed"])

    def test_a_scope_change_relogs_and_an_unchanged_one_does_not(self):
        cond = self.conditions()
        now = int(time.time())
        control.start_event(self.cfg, ["front-yard"], 30, now=now, tag="storm")
        cond.refresh()
        cond.refresh()
        self.assertEqual(len(self.log_lines()), 1)
        control.start_event(self.cfg, ["garden"], 30, now=now, tag="storm")
        cond.refresh()
        lines = self.log_lines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["scope"], {"storm": ["front-yard", "garden"]})

    def test_an_event_that_ends_closes_the_log_with_no_on_demand_record(self):
        cond = self.conditions()
        now = int(time.time())
        control.start_event(self.cfg, ["front-yard"], 1, now=now - 59, tag="storm")
        cond.refresh()
        with mock.patch.object(capture.time, "time", return_value=now + 5):
            cond.refresh()
        lines = self.log_lines()
        self.assertEqual([x["tags"] for x in lines], [["storm"], []])
        self.assertNotIn("on_demand", lines[1])
        self.assertEqual(cond.tags_for("front-yard"), [])


# ---------------------------------------------------------------------------
# D7: one event per camera
# ---------------------------------------------------------------------------

class OneEventPerCamera(Base):
    def auto_storm(self, scope=None, on_demand=None):
        entry = {"ts": "2026-12-01 10:00:00", "tags": ["storm"], "detail": {}}
        if scope:
            entry["scope"] = scope
        if on_demand:
            entry["on_demand"] = on_demand
        write_log(self.root, "2026-12-01", entry)
        return entry

    def test_a_named_camera_in_a_live_on_demand_event_is_refused(self):
        self.assertTrue(control.start_event(self.cfg, ["front-yard"], 5, now=NOW)["ok"])
        res = control.start_event(self.cfg, ["front-yard"], 5, now=NOW, tag="storm")
        self.assertEqual((res["code"], res["busy"]), ("event_active", {"front-yard": "on-demand"}))
        self.assertEqual(len(control.load(self.cfg)["events"]), 1)
        self.assertTrue(control.start_event(self.cfg, ["garden"], 5, now=NOW)["ok"])   # control: a free camera

    def test_an_automatic_storm_with_a_fresh_frame_blocks_and_a_stale_frame_does_not(self):
        self.auto_storm()
        self.fresh_frame("front-yard", age=60)
        busy = control.busy_cameras(self.cfg, self.auto_storm(), int(time.time()))
        self.assertEqual(busy, {"front-yard": "storm"})                    # precondition: the check saw the tag
        res = control.start_event(self.cfg, ["front-yard"], 5)
        self.assertEqual((res["code"], res["busy"]), ("event_active", {"front-yard": "storm"}))
        self.fresh_frame("front-yard", age=20 * 60)                         # newest frame is 20 minutes old
        self.assertEqual(control.busy_cameras(self.cfg, self.auto_storm(), int(time.time())), {})
        self.assertTrue(control.start_event(self.cfg, ["front-yard"], 5)["ok"])

    def test_a_camera_with_no_frames_is_never_busy_from_the_log(self):
        self.assertEqual(control.busy_cameras(self.cfg, self.auto_storm(), int(time.time())), {})

    def test_the_log_scope_is_honoured(self):
        self.fresh_frame("front-yard"), self.fresh_frame("garden")
        entry = self.auto_storm(scope={"storm": ["garden"]})
        self.assertEqual(control.busy_cameras(self.cfg, entry, int(time.time())), {"garden": "storm"})

    def test_only_automatic_tags_count(self):
        self.fresh_frame("front-yard")
        for tags, expect in ((["manual"], {}), (["full-moon"], {}), (["storm"], {"front-yard": "storm"})):
            entry = {"ts": "x", "tags": tags, "detail": {}}
            self.assertEqual(control.busy_cameras(self.cfg, entry, int(time.time())),
                             {"front-yard": expect["front-yard"]} if expect else {}, tags)

    def test_all_cameras_starts_on_the_free_ones_and_names_the_busy_ones(self):
        self.assertTrue(control.start_event(self.cfg, ["front-yard"], 5, now=NOW, tag="storm")["ok"])
        res = control.start_event(self.cfg, "all", 5, now=NOW)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["busy"], {"front-yard": "storm"})
        self.assertEqual(res["event"]["cameras"], ["garden"])              # NOT every camera: front-yard is taken
        self.assertEqual(control.covered_cameras(self.cfg, [res["event"]]), {"garden"})
        self.assertEqual(control.start_event(self.cfg, "all", 5, now=NOW)["code"], "event_active")

    def test_all_busy_is_refused(self):
        control.start_event(self.cfg, ["front-yard", "garden"], 5, now=NOW)
        res = control.start_event(self.cfg, "all", 5, now=NOW)
        self.assertEqual(res["code"], "event_active")
        self.assertEqual(set(res["busy"]), {"front-yard", "garden"})

    def test_an_opted_out_camera_named_during_a_weather_storm_is_allowed(self):
        self.fresh_frame("hall"), self.fresh_frame("front-yard")
        entry = self.auto_storm()                                            # unscoped weather storm
        self.assertEqual(control.busy_cameras(self.cfg, entry, int(time.time())),
                         {"front-yard": "storm"})                            # precondition: the storm IS seen...
        res = control.start_event(self.cfg, ["hall"], 5, tag="storm")
        self.assertTrue(res["ok"], res)                                      # ...but hall never has automatic tags
        self.assertEqual(control.start_event(self.cfg, ["front-yard"], 5)["code"], "event_active")

    def test_a_tag_only_an_on_demand_event_contributes_is_not_automatic(self):
        self.fresh_frame("front-yard")
        entry = self.auto_storm(scope={"storm": ["front-yard"]}, on_demand={"storm": ["front-yard"]})
        self.assertEqual(control.busy_cameras(self.cfg, entry, int(time.time()), live=[]), {})

    def test_the_busy_check_runs_inside_the_lock(self):
        # Two starts for the same camera: whichever the lock admits second must see the first.
        a = control.start_event(self.cfg, ["front-yard"], 5, now=NOW)
        with mock.patch.object(control, "busy_cameras", wraps=control.busy_cameras) as spy:
            b = control.start_event(self.cfg, ["front-yard"], 5, now=NOW)
        self.assertTrue(a["ok"])
        self.assertTrue(spy.called)                                          # the check was reached
        self.assertEqual(b["code"], "event_active")

    def test_web_message_names_the_camera_and_the_event(self):
        web = WebRoutesLike(self)
        web.post({"cameras": ["front-yard"], "tag": "storm"})
        res = web.post({"cameras": ["front-yard"]})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.get_json()["error"], "front-yard is already in a storm event")
        self.assertEqual(res.get_json()["code"], "event_active")


class WebRoutesLike:
    """The web test client from the RL-42 tests, reused for the new routes."""
    def __init__(self, case):
        self.case = case

    def __enter__(self):
        return self

    @property
    def client(self):
        if not hasattr(self.case, "_web"):
            case = self.case
            env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(case.root / "state"),
                                               "REOLINK_PASSWORD": "x"})
            env.start()
            case.addCleanup(env.stop)
            (case.root / "state").mkdir(exist_ok=True)
            from webapp import app as webapp
            case.cfg["webapp"] = {"config_passcode_hash": webapp.hash_passcode("pw")}
            case._web = webapp.create_app(case.cfg, None).test_client()
            assert case._web.post("/api/auth", json={"passcode": "pw"}).status_code == 200
        return self.case._web

    def post(self, body):
        return self.client.post("/api/control/event", json=body)


class WebAndMqtt(Base):
    def test_web_accepts_a_tag_refuses_a_bad_one_and_lists_the_allowed_tags(self):
        web = WebRoutesLike(self)
        ok = web.post({"cameras": ["front-yard"], "tag": "storm"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["event"]["tag"], "storm")
        self.assertEqual(control.load(self.cfg)["events"][0]["tag"], "storm")
        bad = web.post({"cameras": ["garden"], "tag": "wind"})                # not in video_tags
        self.assertEqual((bad.status_code, bad.get_json()["error"]), (400, "unknown event tag"))
        self.assertEqual(web.post({"cameras": ["garden"], "tag": 5}).status_code, 400)
        self.assertEqual(len(control.load(self.cfg)["events"]), 1)           # the refusals wrote nothing
        data = web.client.get("/api/control").get_json()
        self.assertEqual(data["event_tags"], ["manual", "storm", "snow"])
        self.assertEqual(data["events"][0]["tag"], "storm")
        self.assertTrue(data["settings"]["overrides_opt_out"])

    def test_web_still_needs_the_passcode(self):
        web = WebRoutesLike(self)
        web.client                                                            # builds the app
        anon = web.case._web.application.test_client()
        self.assertEqual(anon.post("/api/control/event", json={"tag": "storm"}).status_code, 401)
        self.assertEqual(control.load(self.cfg)["events"], [])

    def test_web_start_with_all_reports_what_was_left_out(self):
        web = WebRoutesLike(self)
        web.post({"cameras": ["front-yard"]})
        res = web.post({"cameras": "all"}).get_json()
        self.assertEqual(res["busy"], {"front-yard": "on-demand"})
        self.assertEqual(res["skipped"], ["hall", "shed"])


class Mqtt(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = mqtt_cfg(self.root)
        self.cfg["events"] = {"burst_interval_seconds": 10, "burst_tags": ["storm"]}
        self.cfg["events_video"] = {"tags": ["storm"]}
        self.settings, _ = mp.parse_settings(self.cfg["mqtt"])
        self.handler = mp.CommandHandler(lambda: self.cfg, lambda: None, lambda *a: None,
                                         lambda: None, clock=lambda: 1000.0)

    def send(self, payload):
        return self.handler.handle(self.settings, "reolapse/reolapse/cmd/event",
                                   json.dumps(payload).encode(), False)

    def test_tag_is_queued_with_the_right_tag(self):
        res = self.send({"camera": "back", "tag": "storm"})
        self.assertTrue(res["ok"], res)
        self.assertEqual([(e["tag"], e["cameras"]) for e in control.load(self.cfg)["events"]],
                         [("storm", ["back"])])

    def test_unknown_tag_gets_the_fixed_phrase_and_writes_nothing(self):
        for bad in ("wind", "nope", 5, None, ["storm"]):
            res = self.send({"tag": bad})
            self.assertEqual((res["ok"], res["message"]), (False, "unknown tag"), bad)
        self.assertEqual(control.load(self.cfg)["events"], [])
        self.assertTrue(self.send({"camera": "back"})["ok"])                  # control: no tag = manual
        self.assertEqual(control.load(self.cfg)["events"][0]["tag"], "manual")

    def test_a_busy_camera_gets_the_fixed_phrase(self):
        self.assertTrue(self.send({"camera": "back"})["ok"])
        res = self.send({"camera": "back", "tag": "storm"})
        self.assertEqual((res["ok"], res["message"]), (False, "event already active"))
        self.assertEqual(len(control.load(self.cfg)["events"]), 1)

    def test_discovery_and_attributes(self):
        d = mp.build_discovery(self.settings, mp.configured_cameras(self.cfg), "1")
        self.assertIn("homeassistant/button/reolapse/start_event/config", d)
        self.assertNotIn("homeassistant/button/reolapse/record_now/config", d)
        self.assertEqual(d["homeassistant/button/reolapse/start_event/config"]["name"],
                         "Start on-demand event")
        self.assertEqual(d["homeassistant/button/reolapse/stop_manual/config"]["name"],
                         "Stop on-demand events")
        self.assertEqual(d["homeassistant/binary_sensor/reolapse/manual_active/config"]["name"],
                         "On-demand event active")
        self.send({"camera": "back", "tag": "storm"})
        active, attrs = mp.manual_attributes(self.cfg)
        self.assertTrue(active)
        self.assertEqual(attrs["tags"], ["storm"])
        # The burst sensor is global: an on-demand storm turns it on (per-camera burst state is not published).
        states = mp.build_states(self.cfg, self.settings, None)
        self.assertEqual(states["reolapse/reolapse/burst_active"], "ON")
        self.assertIn("storm", states["reolapse/reolapse/conditions"])


# ---------------------------------------------------------------------------
# build: opted-out cameras (D4) and the hand-over (D8)
# ---------------------------------------------------------------------------

class Build(Base):
    def frames(self, *stems):
        return [Path(f"{s}.jpg") for s in stems]

    def build(self, frames, camera="front-yard"):
        """{(camera, clip name): [frame stems]} for the clips built."""
        built = {}
        with mock.patch.object(bt, "build_video",
                               side_effect=lambda fr, out, **kw: built.update(
                                   {(out.parent.parent.name, out.name): [f.stem for f in fr]})), \
                mock.patch.object(bt, "day_frames", return_value=frames), \
                mock.patch.object(bt, "usable_frames", side_effect=lambda fr, what: fr), \
                mock.patch.object(bt, "apply_resolution_policy",
                                  side_effect=lambda cfg, fr, what: (fr, None)), \
                mock.patch.object(bt, "season_metadata", return_value={}):
            bt.build_event_videos(self.cfg, DAY, camera)
        return built

    def minute_frames(self, hour, start, stop):
        return self.frames(*[f"{hour:02d}{m:02d}00" for m in range(start, stop)])

    # -- D4 ---------------------------------------------------------------

    def opted_out_log(self):
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 09:00:00", "tags": ["storm"], "detail": {}},
                  {"ts": "2026-12-01 09:30:00", "tags": [], "detail": {}},
                  {"ts": "2026-12-01 14:00:00", "tags": ["storm"], "detail": {},
                   "scope": {"storm": ["front-yard", "hall"]}, "on_demand": {"storm": ["hall"]}},
                  {"ts": "2026-12-01 14:30:00", "tags": [], "detail": {}})

    def test_an_opted_out_camera_gets_a_clip_for_the_explicit_span_only(self):
        self.opted_out_log()
        frames = self.minute_frames(9, 0, 30) + self.minute_frames(14, 0, 30)
        hall = self.build(frames, "hall")
        self.assertEqual(list(hall), [("hall", "2026-12-01_storm.mp4")])       # exactly one clip
        self.assertTrue(all(s.startswith("14") for s in hall[("hall", "2026-12-01_storm.mp4")]))
        # control: a participating camera gets both the weather span and the other one
        front = self.build(frames, "front-yard")
        self.assertEqual(sorted(front), [("front-yard", "2026-12-01_storm-2.mp4"),
                                         ("front-yard", "2026-12-01_storm.mp4")])
        # an opted-out camera the event did not name gets nothing
        self.assertEqual(self.build(frames, "shed"), {})

    def test_an_opted_out_camera_gets_no_clip_with_the_override_off(self):
        self.opted_out_log()
        self.cfg["control"] = {"manual_event_overrides_opt_out": False}
        self.assertEqual(self.build(self.minute_frames(14, 0, 30), "hall"), {})

    def test_the_daily_video_drops_only_the_explicit_span_of_an_opted_out_camera(self):
        self.opted_out_log()
        cam = self.cfg["cameras"][2]
        self.assertEqual(bt.daily_exclusion_tags(self.cfg, cam), [])           # unchanged helper
        tags, explicit, od = bt.daily_exclusion_plan(self.cfg, cam)
        self.assertEqual((tags, explicit), (["manual", "storm", "snow"], True))
        frames = self.minute_frames(9, 0, 30) + self.minute_frames(14, 0, 30) + self.frames("120000")
        kept = bt.frames_outside_spans(self.cfg, DAY, frames, tags, "hall", explicit, od)
        self.assertEqual(len(kept), 31)                                          # 09:xx weather kept, 14:xx gone
        self.assertTrue(all(not f.stem.startswith("14") for f in kept))
        self.assertTrue(any(f.stem.startswith("09") for f in kept))
        # control: a participating camera loses the weather span too
        tags, explicit, od = bt.daily_exclusion_plan(self.cfg, self.cfg["cameras"][0])
        self.assertFalse(explicit)
        out = bt.frames_outside_spans(self.cfg, DAY, frames, tags, "front-yard", explicit, od)
        self.assertEqual([f.stem for f in out], ["120000"])

    def test_an_on_demand_tag_that_is_not_a_burst_tag_still_leaves_the_daily_video(self):
        self.cfg["events"]["burst_tags"] = []                                    # snow is a clip tag, not a burst tag
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 10:00:00", "tags": ["snow"], "detail": {},
                   "scope": {"snow": ["front-yard"]}, "on_demand": {"snow": ["front-yard"]}},
                  {"ts": "2026-12-01 10:30:00", "tags": [], "detail": {}})
        cam = self.cfg["cameras"][0]
        tags, explicit, od = bt.daily_exclusion_plan(self.cfg, cam)
        self.assertNotIn("snow", tags)
        self.assertIn("snow", od)
        frames = self.minute_frames(10, 0, 30) + self.frames("120000")
        kept = bt.frames_outside_spans(self.cfg, DAY, frames, tags, "front-yard", explicit, od)
        self.assertEqual([f.stem for f in kept], ["120000"])

    # -- D8 ---------------------------------------------------------------

    def handover(self, od_tag, od_scope=True):
        """On-demand `od_tag` 10:00-10:30 on front-yard; a weather storm from 10:20 to 11:00."""
        first = {"ts": "2026-12-01 10:00:00", "tags": [od_tag], "detail": {},
                 "on_demand": {od_tag: ["front-yard"]}}
        if od_scope:
            first["scope"] = {od_tag: ["front-yard"]}
        both_tags = sorted({od_tag, "storm"})
        second = {"ts": "2026-12-01 10:20:00", "tags": both_tags, "detail": {},
                  "on_demand": {od_tag: ["front-yard"]}}
        if od_tag != "storm":
            second["scope"] = {od_tag: ["front-yard"]}
        entries = [first, second,
                   {"ts": "2026-12-01 10:30:00", "tags": ["storm"], "detail": {}},
                   {"ts": "2026-12-01 11:00:00", "tags": [], "detail": {}}]
        if od_tag == "storm":
            entries[2] = {"ts": "2026-12-01 10:30:00", "tags": ["storm"], "detail": {}}
        write_log(self.root, DAY.isoformat(), *entries)

    def test_a_weather_storm_during_an_on_demand_event_starts_its_clip_after_it_ends(self):
        self.handover("manual")
        frames = self.minute_frames(10, 0, 60)
        clips = self.build(frames)
        manual = clips[("front-yard", "2026-12-01_manual.mp4")]
        storm = clips[("front-yard", "2026-12-01_storm.mp4")]
        self.assertEqual((manual[0], manual[-1]), ("100000", "103000"))
        self.assertEqual(storm[-1], "105900")
        self.assertGreater(storm[0], "103000")                                    # starts after the manual clip ends
        self.assertEqual(set(manual) & set(storm), set())                         # no frame in both
        # control: camera garden (not covered) gets the whole weather storm, untrimmed
        garden = self.build(frames, "garden")[("garden", "2026-12-01_storm.mp4")]
        self.assertEqual(garden[0], "102000")
        self.assertNotIn(("garden", "2026-12-01_manual.mp4"), self.build(frames, "garden"))

    def test_a_weather_storm_wholly_inside_the_on_demand_event_gets_no_clip(self):
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 10:00:00", "tags": ["manual"], "detail": {},
                   "scope": {"manual": ["front-yard"]}, "on_demand": {"manual": ["front-yard"]}},
                  {"ts": "2026-12-01 10:05:00", "tags": ["manual", "storm"], "detail": {},
                   "scope": {"manual": ["front-yard"]}, "on_demand": {"manual": ["front-yard"]}},
                  {"ts": "2026-12-01 10:25:00", "tags": ["manual"], "detail": {},
                   "scope": {"manual": ["front-yard"]}, "on_demand": {"manual": ["front-yard"]}},
                  {"ts": "2026-12-01 10:30:00", "tags": [], "detail": {}})
        clips = self.build(self.minute_frames(10, 0, 60))
        self.assertEqual(sorted(clips), [("front-yard", "2026-12-01_manual.mp4")])
        # control: without the on_demand record (an old log) the storm clip IS built
        text = (self.root / "conditions" / f"{DAY}.jsonl").read_text()
        entries = [json.loads(x) for x in text.splitlines()]
        for e in entries:
            e.pop("on_demand", None)
        write_log(self.root, DAY.isoformat(), *entries)
        self.assertIn(("front-yard", "2026-12-01_storm.mp4"), self.build(self.minute_frames(10, 0, 60)))

    def test_the_same_tag_hands_over_to_one_continuous_clip(self):
        self.handover("storm")
        clips = self.build(self.minute_frames(10, 0, 60) + self.frames("110000"))
        self.assertEqual(sorted(clips), [("front-yard", "2026-12-01_storm.mp4")])   # one clip, no -2
        storm = clips[("front-yard", "2026-12-01_storm.mp4")]
        self.assertEqual((storm[0], storm[-1]), ("100000", "110000"))
        self.assertEqual(len(storm), 61)                                           # no gap at the hand-over

    def test_the_index_uses_the_trimmed_start(self):
        self.handover("manual")
        self.cfg["storage"]["root"].mkdir(exist_ok=True)
        self.build(self.minute_frames(10, 0, 60))
        entries = [json.loads(x) for x in (self.root / "events.jsonl").read_text().splitlines()]
        storm = [e for e in entries if e["tag"] == "storm"][0]
        self.assertEqual(storm["start"], "10:30")                                  # not 10:20
        self.assertGreater(storm["frames"], 0)

    def test_an_old_log_without_on_demand_builds_as_before(self):
        write_log(self.root, DAY.isoformat(),
                  {"ts": "2026-12-01 10:00:00", "tags": ["manual"], "detail": {}},
                  {"ts": "2026-12-01 10:20:00", "tags": ["manual", "storm"], "detail": {}},
                  {"ts": "2026-12-01 10:30:00", "tags": ["storm"], "detail": {}},
                  {"ts": "2026-12-01 11:00:00", "tags": [], "detail": {}})
        clips = self.build(self.minute_frames(10, 0, 60))
        self.assertEqual(clips[("front-yard", "2026-12-01_storm.mp4")][0], "102000")   # untrimmed
        self.assertEqual(clips[("front-yard", "2026-12-01_manual.mp4")][-1], "103000")


if __name__ == "__main__":
    unittest.main()
