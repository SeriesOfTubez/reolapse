"""Tests for RL-23: wind as its own event, honest forecast labels, effective
tag lists for pre-split configs (stdlib unittest, no network).

    python -m unittest discover -s tests -v
"""

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import build_timelapse as bt  # noqa: E402
import capture  # noqa: E402
import events  # noqa: E402
import forecast  # noqa: E402
import mqtt_publisher as mp  # noqa: E402
from webapp import app as webapp  # noqa: E402


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def live(current, cfg=None):
    """events.open_meteo_tags against one fake `current` block."""
    with mock.patch.object(events.requests, "get",
                           return_value=FakeResp({"current": current})) as get:
        tags = events.open_meteo_tags(1.0, 2.0, cfg=cfg)
    get.assert_called_once()        # the path under test was reached
    return tags


CALM = {"weather_code": 1, "precipitation": 0.0, "wind_gusts_10m": 5, "cape": 0,
        "snowfall": 0}


class LiveTags(unittest.TestCase):
    def test_gust_only_is_wind_not_storm(self):
        tags = live(dict(CALM, wind_gusts_10m=70))
        self.assertEqual(set(tags), {"wind"})
        self.assertIn("70 km/h", tags["wind"])

    def test_cape_with_rain_is_storm_only(self):
        self.assertEqual(set(live(dict(CALM, precipitation=1.0, cape=1200))), {"storm"})

    def test_both_gets_both_tags(self):
        tags = live(dict(CALM, precipitation=1.0, cape=1200, wind_gusts_10m=70))
        self.assertEqual(set(tags), {"storm", "wind"})

    def test_wmo_thunder_code_is_storm(self):
        self.assertEqual(set(live(dict(CALM, weather_code=95))), {"storm"})

    def test_threshold_new_key_then_legacy_then_default(self):
        gust = dict(CALM, wind_gusts_10m=50)
        self.assertEqual(set(live(gust, {"wind_gust_kmh": 45})), {"wind"})
        self.assertEqual(set(live(gust, {"wind_gust_kmh": 55})), set())
        # legacy key is the fallback when the new one is absent...
        self.assertEqual(set(live(gust, {"storm_gust_kmh": 45})), {"wind"})
        self.assertEqual(set(live(gust, {"storm_gust_kmh": 55})), set())
        # ...and the default (60) when neither is set
        self.assertEqual(set(live(gust, {})), set())
        self.assertEqual(set(live(dict(CALM, wind_gusts_10m=60), {})), {"wind"})
        # new key wins over the legacy one, in both directions
        self.assertEqual(set(live(gust, {"wind_gust_kmh": 45, "storm_gust_kmh": 90})), {"wind"})
        self.assertEqual(set(live(gust, {"wind_gust_kmh": 90, "storm_gust_kmh": 45})), set())

    def test_wind_gust_min_helper(self):
        self.assertEqual(events.wind_gust_min({}), 60.0)
        self.assertEqual(events.wind_gust_min({"storm_gust_kmh": 45}), 45.0)
        self.assertEqual(events.wind_gust_min({"wind_gust_kmh": 30, "storm_gust_kmh": 45}), 30.0)


class NwsMapping(unittest.TestCase):
    def alerts(self, *names):
        payload = {"features": [{"properties": {"event": n}} for n in names]}
        with mock.patch.object(events.requests, "get", return_value=FakeResp(payload)) as get:
            tags = events.nws_alert_tags(1.0, 2.0)
        get.assert_called_once()
        return tags

    def observed(self, text):
        payload = {"properties": {"textDescription": text}}
        with mock.patch.object(events, "_nws_station", return_value="KXXX"), \
                mock.patch.object(events.requests, "get", return_value=FakeResp(payload)) as get:
            tags = events.nws_observed_tags(1.0, 2.0)
        get.assert_called_once()
        return tags

    def test_wind_alerts_tag_wind(self):
        for name in ("Wind Advisory", "High Wind Warning", "Extreme Wind Warning"):
            with self.subTest(name=name):
                self.assertEqual(set(self.alerts(name)), {"wind"})

    def test_thunderstorm_alert_is_still_storm(self):
        self.assertEqual(set(self.alerts("Severe Thunderstorm Warning")), {"storm"})

    def test_observed_squall_is_wind_funnel_is_storm(self):
        self.assertEqual(set(self.observed("Squalls")), {"wind"})
        self.assertEqual(set(self.observed("Thunderstorm")), {"storm"})
        self.assertEqual(set(self.observed("Funnel Cloud")), {"storm"})


def legacy_cfg(**over):
    cfg = {"events": {"weather_enabled": True, "storm_gust_kmh": 60,
                      "burst_tags": ["storm", "snow"]},
           "events_video": {"tags": ["storm"]}}
    for k, v in over.items():
        cfg[k].update(v) if isinstance(v, dict) else cfg.__setitem__(k, v)
    return cfg


class EffectiveTags(unittest.TestCase):
    def test_legacy_config_gets_wind_next_to_storm(self):
        cfg = legacy_cfg()
        self.assertEqual(events.effective_tags(cfg, "burst_tags"), ["storm", "snow", "wind"])
        self.assertEqual(events.effective_tags(cfg, "video_tags"), ["storm", "wind", "manual"])

    def test_legacy_config_without_storm_in_a_list_adds_nothing(self):
        cfg = legacy_cfg(events={"burst_tags": ["snow"]})
        self.assertEqual(events.effective_tags(cfg, "burst_tags"), ["snow"])

    def test_migrated_config_is_exactly_what_is_listed(self):
        cfg = legacy_cfg()
        del cfg["events"]["storm_gust_kmh"]
        cfg["events"]["wind_gust_kmh"] = 60
        self.assertEqual(events.effective_tags(cfg, "burst_tags"), ["storm", "snow"])
        self.assertEqual(events.effective_tags(cfg, "video_tags"), ["storm", "manual"])

    def test_both_gust_keys_present_is_not_pre_split(self):
        cfg = legacy_cfg(events={"wind_gust_kmh": 45})      # storm_gust_kmh still there too
        self.assertEqual(events.effective_tags(cfg, "burst_tags"), ["storm", "snow"])

    def test_null_gust_keys_count_as_absent_like_model_js(self):
        cfg = legacy_cfg(events={"storm_gust_kmh": None})
        self.assertIn("storm_gust_kmh", cfg["events"])          # precondition: key present, null
        self.assertEqual(events.effective_tags(cfg, "burst_tags"), ["storm", "snow"])
        cfg = legacy_cfg(events={"wind_gust_kmh": None})        # null new key: still pre-split
        self.assertIn("wind_gust_kmh", cfg["events"])
        self.assertEqual(events.effective_tags(cfg, "burst_tags"), ["storm", "snow", "wind"])

    def test_wind_listed_without_storm_adds_no_storm(self):
        cfg = legacy_cfg(events={"burst_tags": ["wind"]}, events_video={"tags": ["wind"]})
        self.assertEqual(events.effective_tags(cfg, "burst_tags"), ["wind"])
        self.assertEqual(events.effective_tags(cfg, "video_tags"), ["wind", "manual"])

    def test_wind_in_either_list_ends_the_implicit_rule(self):
        cfg = legacy_cfg(events_video={"tags": ["storm", "wind"]})
        self.assertEqual(events.effective_tags(cfg, "burst_tags"), ["storm", "snow"])

    def test_fresh_config_without_either_gust_key_is_the_listed_tags(self):
        cfg = {"events": {"burst_tags": ["storm"]}, "events_video": {"tags": ["storm"]}}
        self.assertEqual(events.effective_tags(cfg, "burst_tags"), ["storm"])
        self.assertEqual(events.effective_tags(cfg, "video_tags"), ["storm", "manual"])
        self.assertEqual(events.effective_tags({}, "burst_tags"), [])

    def test_does_not_mutate_the_config(self):
        cfg = legacy_cfg()
        events.effective_tags(cfg, "burst_tags")
        self.assertEqual(cfg["events"]["burst_tags"], ["storm", "snow"])


class BurstDecisions(unittest.TestCase):
    """A legacy config + a wind-only condition must burst/report ON; a migrated
    config listing only storm must not. The legacy-vs-migrated pair is the
    precondition check: the same wind tag, different outcomes."""

    def conditions(self, cfg, tags):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = dict(cfg, storage={"root": Path(tmp)})
            cond = capture.Conditions(cfg)
            cond.tags = {t: "x" for t in tags}
            return cond.interval(60, True)

    def test_capture_bursts_on_wind_for_a_legacy_config_only(self):
        cfg = legacy_cfg()
        cfg["events"]["burst_interval_seconds"] = 10
        self.assertEqual(self.conditions(cfg, ["wind"]), 10)
        self.assertEqual(self.conditions(cfg, ["rain"]), 60)      # control: no burst tag
        migrated = legacy_cfg()
        migrated["events"].pop("storm_gust_kmh")
        migrated["events"]["wind_gust_kmh"] = 60
        migrated["events"]["burst_interval_seconds"] = 10
        self.assertEqual(self.conditions(migrated, ["wind"]), 60)

    def test_capture_uses_effective_tags(self):
        cfg = legacy_cfg()
        with mock.patch.object(events, "effective_tags", return_value=["wind"]) as spy:
            self.assertEqual(self.conditions(cfg, ["wind"]), 10)
        spy.assert_called_with(mock.ANY, "burst_tags")

    def test_mqtt_burst_active_uses_effective_tags(self):
        cfg = legacy_cfg()
        cond = {"tags": ["wind"], "detail": {}, "ts": None}
        self.assertTrue(mp.burst_state(cfg, cond)[0])
        migrated = legacy_cfg()
        migrated["events"].pop("storm_gust_kmh")
        migrated["events"]["wind_gust_kmh"] = 60
        self.assertFalse(mp.burst_state(migrated, cond)[0])
        self.assertTrue(mp.burst_state(migrated, {"tags": ["storm"], "detail": {}, "ts": None})[0])

    def test_event_clips_follow_effective_tags(self):
        cfg = legacy_cfg()
        asked = []
        with tempfile.TemporaryDirectory() as tmp:
            cfg["storage"] = {"root": Path(tmp)}
            cfg["cameras"] = [{"name": "front"}]
            cfg["daily_video"] = {}
            with mock.patch.object(bt, "tag_spans",
                                   side_effect=lambda c, d, t, camera=None, explicit_only=False: asked.append(t) or []), \
                    mock.patch.object(bt, "day_frames", return_value=[]), \
                    mock.patch.object(bt, "season_metadata", return_value={}):
                bt.build_event_videos(cfg, dt.date(2026, 12, 7))
        self.assertEqual(asked, ["storm", "wind", "manual"])

    def test_daily_exclusion_follows_effective_burst_tags(self):
        cfg = legacy_cfg()
        cfg["events"]["burst_interval_seconds"] = 10
        cfg["capture"] = {"interval_seconds": 60}
        cam = {"name": "front"}
        self.assertEqual(bt.daily_exclusion_tags(cfg, cam), ["storm", "snow", "wind", "manual"])


def hourly(day, **series):
    """A 24-hour Open-Meteo payload for `day`, calm unless overridden by
    {field: {hour: value}}."""
    times = [f"{day.isoformat()}T{h:02d}:00" for h in range(24)]
    fields = {"weather_code": 1, "precipitation": 0.0, "precipitation_probability": 5,
              "snowfall": 0.0, "wind_gusts_10m": 8.0, "cape": 0.0}
    out = {"time": times}
    for name, base in fields.items():
        vals = [base] * 24
        for hour, v in (series.get(name) or {}).items():
            vals[hour] = v
        out[name] = vals
    return {"timezone": "UTC", "hourly": out}


class ForecastEvents(unittest.TestCase):
    def build(self, payload, events_cfg=None):
        cfg = {"events": dict({"weather_enabled": True, "latitude": 1.0, "longitude": 2.0,
                               "forecast_days": 3}, **(events_cfg or {}))}
        with mock.patch.object(forecast, "fetch_open_meteo", return_value=payload) as om, \
                mock.patch.object(forecast, "fetch_nws", return_value=None):
            out = forecast.build_forecast(cfg, Path(tempfile.gettempdir()), days=3)
        om.assert_called_once()
        return out

    def day_events(self, out, offset=1):
        return out["days"][offset]["events"]

    def tomorrow(self):
        return dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=1)

    def test_gust_only_day_is_one_wind_event(self):
        day = self.tomorrow()
        out = self.build(hourly(day, wind_gusts_10m={0: 53.0, 1: 48.0, 2: 61.0, 4: 47.0}),
                         {"wind_gust_kmh": 45})
        evs = self.day_events(out)
        self.assertEqual([e["kind"] for e in evs], ["wind"])
        wind = evs[0]
        self.assertEqual(wind["headline"], "Windy")
        self.assertIsNone(wind["probability"])
        self.assertEqual(wind["peak_gust"], 61)
        self.assertEqual(wind["detail"], "Gusts up to 61 km/h · 00:00–04:00")
        self.assertEqual(wind["detail"].count("km/h"), 1)       # peak only once
        self.assertEqual(wind["sources"], ["open-meteo"])

    def test_thunder_code_day_is_a_storm_with_probability_of_rain(self):
        day = self.tomorrow()
        out = self.build(hourly(day, weather_code={15: 95}, precipitation_probability={15: 60}))
        evs = self.day_events(out)
        self.assertEqual([e["kind"] for e in evs], ["storm"])
        self.assertEqual(evs[0]["probability"], 60)
        self.assertEqual(evs[0]["probability_of"], "rain")
        self.assertIn("WMO 95", evs[0]["detail"])
        self.assertIsNone(evs[0]["peak_gust"])       # gusts never cleared the wind threshold

    def test_storm_quotes_peak_gust_only_when_it_cleared_the_wind_threshold(self):
        day = self.tomorrow()
        out = self.build(hourly(day, weather_code={15: 95}, wind_gusts_10m={15: 75.0}))
        kinds = {e["kind"]: e for e in self.day_events(out)}
        self.assertEqual(set(kinds), {"storm", "wind"})
        self.assertEqual(kinds["storm"]["peak_gust"], 75)

    def test_both_on_one_day_are_two_events_and_gusts_do_not_make_a_storm(self):
        day = self.tomorrow()
        out = self.build(hourly(day, weather_code={15: 95}, wind_gusts_10m={3: 70.0}))
        evs = self.day_events(out)
        self.assertEqual(sorted(e["kind"] for e in evs), ["storm", "wind"])
        storm = [e for e in evs if e["kind"] == "storm"][0]
        self.assertNotIn("gusts", storm["detail"])

    def test_snow_event_carries_hourly_snowfall(self):
        day = self.tomorrow()
        out = self.build(hourly(day, snowfall={6: 0.4, 7: 0.3}))
        evs = self.day_events(out)
        self.assertEqual([e["kind"] for e in evs], ["snow"])
        self.assertEqual(evs[0]["hourly_snow_cm"], [0.4, 0.3])

    def test_legacy_threshold_key_is_the_fallback_in_the_forecast(self):
        day = self.tomorrow()
        payload = hourly(day, wind_gusts_10m={3: 50.0})
        self.assertEqual(self.day_events(self.build(payload, {"storm_gust_kmh": 45}))[0]["kind"], "wind")
        self.assertEqual(self.day_events(self.build(payload, {})), [])
        self.assertEqual(self.day_events(self.build(payload, {"wind_gust_kmh": 90,
                                                              "storm_gust_kmh": 45})), [])

    def test_ha_next_event_text_for_wind(self):
        day = self.tomorrow()
        out = self.build(hourly(day, wind_gusts_10m={3: 70.0}))
        state, attrs = mp.summarize_forecast(out)
        self.assertEqual(state, f"Windy on {day.isoformat()}")
        self.assertEqual(attrs["kind"], "wind")
        self.assertNotIn("probability", attrs)


class Validation(unittest.TestCase):
    def problems(self, **events_cfg):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"cameras": [{"name": "front", "host": "192.168.1.20", "channel": 0,
                                "username": "admin", "password": "${REOLINK_PASSWORD}"}],
                   "capture": {"interval_seconds": 60}, "storage": {"root": tmp},
                   "daily_video": {}, "yearly": {}, "events": events_cfg}
            return webapp.validate_config(cfg)

    def test_both_keys_accepted(self):
        self.assertEqual(self.problems(wind_gust_kmh=45), [])
        self.assertEqual(self.problems(storm_gust_kmh=45), [])

    def test_negative_and_non_numbers_rejected_for_both_keys(self):
        for key in ("wind_gust_kmh", "storm_gust_kmh"):
            for bad in (-1, "fast", True):
                with self.subTest(key=key, bad=bad):
                    found = self.problems(**{key: bad})
                    self.assertTrue(any(key in p for p in found), found)


class RecordingView(unittest.TestCase):
    def test_slice_carries_what_the_chip_needs_and_nothing_else(self):
        cfg = legacy_cfg()
        cfg["events"]["latitude"] = 1.23
        cfg["events"]["storm_cape_min"] = 400
        cfg["cameras"] = [{"name": "front", "password": "x"},
                          {"name": "back", "events_enabled": False}]
        view = webapp.recording_view(cfg)
        self.assertEqual(view["events"]["storm_gust_kmh"], 60)
        self.assertNotIn("latitude", view["events"])
        self.assertEqual(view["events"]["storm_cape_min"], 400)
        self.assertEqual(view["events_video"], {"tags": ["storm"]})
        self.assertEqual(view["cameras"], [{"name": "front", "events_enabled": True},
                                           {"name": "back", "events_enabled": False}])
        self.assertNotIn("password", str(view))


# Raw fetch errors must not reach /api/forecast (no login): a requests error
# quotes the request URL, which carries the location.
SECRET_URL = "/v1/forecast?latitude=12.3456&longitude=-65.4321"


class ForecastErrorText(unittest.TestCase):
    cfg = {"events": {"weather_enabled": True, "latitude": 12.3456, "longitude": -65.4321}}

    def assertNoLeak(self, out):
        text = json.dumps(out)
        self.assertNotIn("12.3456", text)
        self.assertNotIn("65.4321", text)
        self.assertNotIn("12345", text)

    def test_open_meteo_and_nws_errors_are_summarised_not_quoted(self):
        conn = requests.ConnectionError(f"Max retries exceeded with url: {SECRET_URL}")
        resp = mock.Mock(status_code=503)
        http = requests.HTTPError(f"503 Server Error for url: {SECRET_URL}", response=resp)
        with mock.patch.object(forecast, "fetch_open_meteo", side_effect=conn) as om, \
                mock.patch.object(forecast, "fetch_nws", side_effect=http) as nws, \
                self.assertLogs("forecast", "WARNING") as logs:
            out = forecast.build_forecast(self.cfg, Path(tempfile.gettempdir()), days=3)
        om.assert_called_once()
        nws.assert_called_once()
        self.assertEqual(out["sources"]["open-meteo"], {"ok": False, "error": "could not connect"})
        self.assertEqual(out["sources"]["nws"]["error"], "HTTP 503")
        self.assertTrue(any("could not connect" in w for w in out["warnings"]))
        self.assertNoLeak(out)
        self.assertIn("12.3456", "\n".join(logs.output))    # the detail is in the log

    def test_location_error_is_summarised_not_quoted(self):
        cfg = {"events": {"weather_enabled": True, "zip": "12345"}}
        with mock.patch.object(events, "resolve_location",
                               side_effect=RuntimeError("no match for ZIP 12345")) as rl, \
                self.assertLogs("forecast", "WARNING"):
            out = forecast.build_forecast(cfg, Path(tempfile.gettempdir()), days=3)
        rl.assert_called()          # the path under test was reached
        self.assertTrue(any("Could not resolve the configured location" in w
                            for w in out["warnings"]))
        self.assertNoLeak(out)

    def test_timeout_wording(self):
        self.assertEqual(forecast._public_error(requests.Timeout(SECRET_URL)), "timed out")
        self.assertNotIn("12.3456", forecast._public_error(ValueError(SECRET_URL)))

    def test_route_503_does_not_quote_the_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"storage": {"root": Path(tmp)}, "events": {}, "cameras": []}
            app = webapp.create_app(cfg, None)
            with mock.patch.object(forecast, "get_forecast",
                                   side_effect=RuntimeError(f"boom {SECRET_URL}")) as gf, \
                    self.assertLogs("reolapse.web", "ERROR"):
                res = app.test_client().get("/api/forecast")
            gf.assert_called_once()
            self.assertEqual(res.status_code, 503)
            self.assertNotIn("12.3456", res.get_data(as_text=True))
            self.assertIn("forecast unavailable", res.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
