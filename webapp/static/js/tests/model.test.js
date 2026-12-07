// Run with: node --test webapp/static/js/tests/
// Uses only Node's built-in test runner; no package.json, no installs.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const M = require("../model.js");

// A config shaped like the one GET /api/config returns, including keys the
// Config page has no control for. A save must carry every one of them back.
function sampleConfig() {
  return {
    cameras: [
      {name: "front-yard", host: "10.0.0.5", channel: 0, username: "admin",
       password: "${REOLINK_PASSWORD}", https: true, verify_ssl: false,
       ptz_home: {preset: 3, quarantine_minutes: 7},
       daylight_window: {enabled: true}},
      {name: "driveway", host: "10.0.0.6", channel: 1, username: "admin",
       password: "${REOLINK_PASSWORD_NVR}", https: true, verify_ssl: false},
    ],
    capture: {interval_seconds: 60, timezone: "", daylight_window: {enabled: false, mode: "day"}},
    daily_video: {fps: 30, crf: 20, max_height: 1440, max_bitrate_mbps: 30},
    events: {weather_enabled: true, burst_tags: ["storm", "snow"],
             storm_cape_min: 800, storm_precip_mm: 0.1, storm_gust_kmh: 60, snow_cm_min: 0},
    events_video: {tags: ["storm"], min_seconds: 5, fps: 30,
                   force_tags: ["lunar-eclipse"],
                   deflicker_by_tag: {snow: 10},
                   gap_minutes_by_tag: {storm: 45, snow: 90}},
    webapp: {host: "0.0.0.0", port: 8080, accent_color: "indigo",
             config_passcode_hash: "pbkdf2:abc$def"},
  };
}

test.describe("cfgGet / cfgSet / cfgDelete", () => {
  test("get walks dotted paths and returns the default for anything missing or null", () => {
    const cfg = sampleConfig();
    assert.equal(M.cfgGet(cfg, "capture.interval_seconds", 1), 60);
    assert.equal(M.cfgGet(cfg, "capture.daylight_window.mode", "x"), "day");
    assert.equal(M.cfgGet(cfg, "capture.nope.deeper", "dflt"), "dflt");
    assert.equal(M.cfgGet(cfg, "nope", 7), 7);
    cfg.capture.start_time = null;
    assert.equal(M.cfgGet(cfg, "capture.start_time", "05:30"), "05:30");
    // falsy-but-real values are values, not "missing"
    assert.equal(M.cfgGet(cfg, "events.snow_cm_min", 9), 0);
    assert.equal(M.cfgGet(cfg, "capture.timezone", "UTC"), "");
    assert.equal(M.cfgGet(cfg, "capture.daylight_window.enabled", true), false);
  });

  test("get indexes into arrays by number", () => {
    const cfg = sampleConfig();
    assert.equal(M.cfgGet(cfg, "cameras.1.name", ""), "driveway");
    assert.equal(M.cfgGet(cfg, "cameras.0.daylight_window.enabled", false), true);
    assert.equal(M.cfgGet(cfg, "cameras.5.name", "none"), "none");
  });

  test("set creates intermediate objects and overwrites in place", () => {
    const cfg = sampleConfig();
    M.cfgSet(cfg, "capture.interval_seconds", 30);
    assert.equal(cfg.capture.interval_seconds, 30);
    M.cfgSet(cfg, "mqtt.tls", true);
    assert.deepEqual(cfg.mqtt, {tls: true});
    M.cfgSet(cfg, "cameras.1.daylight_window.mode", "night");
    assert.equal(cfg.cameras[1].daylight_window.mode, "night");
  });

  test("set replaces a scalar that is in the way of a deeper path", () => {
    const cfg = {a: 5};
    M.cfgSet(cfg, "a.b", 1);
    assert.deepEqual(cfg, {a: {b: 1}});
  });

  test("delete removes the key (rather than leaving null) and ignores a missing path", () => {
    const cfg = sampleConfig();
    M.cfgDelete(cfg, "daily_video.crf");
    assert.ok(!("crf" in cfg.daily_video));
    assert.ok(!JSON.stringify(cfg).includes('"crf":null'));
    const before = JSON.stringify(cfg);
    M.cfgDelete(cfg, "nope.deeper.still");
    M.cfgDelete(cfg, "capture.interval_seconds.too.deep");
    assert.equal(JSON.stringify(cfg), before);
  });
});

test.describe("edit-in-place save keeps keys the form has no control for", () => {
  const UNKNOWN = [
    ["cameras.0.ptz_home", {preset: 3, quarantine_minutes: 7}],
    ["events_video.force_tags", ["lunar-eclipse"]],
    ["events_video.deflicker_by_tag", {snow: 10}],
    ["events_video.gap_minutes_by_tag", {storm: 45, snow: 90}],
    ["webapp.config_passcode_hash", "pbkdf2:abc$def"],
  ];

  test("the POST body differs from the original in the edited values only", () => {
    const original = sampleConfig();
    const originalJson = JSON.stringify(original);

    // What the page does: fetch, mutate in place through cfgSet, POST the same object.
    const cfg = JSON.parse(originalJson);
    M.cfgSet(cfg, "capture.interval_seconds", 30);
    M.cfgSet(cfg, "cameras.1.host", "10.0.0.99");
    M.cfgSet(cfg, "events.burst_tags", ["storm"]);
    const body = JSON.stringify(cfg);

    const expected = originalJson
      .replace('"interval_seconds":60', '"interval_seconds":30')
      .replace('"host":"10.0.0.6"', '"host":"10.0.0.99"')
      .replace('"burst_tags":["storm","snow"]', '"burst_tags":["storm"]');
    assert.notEqual(expected, originalJson);
    assert.equal(body, expected);          // byte for byte, apart from the three edits
  });

  for (const [path, value] of UNKNOWN) {
    test(`${path} survives edits elsewhere, a migration and a delete`, () => {
      const cfg = sampleConfig();
      assert.deepEqual(M.cfgGet(cfg, path, "MISSING"), value);   // fixture really has it
      M.cfgSet(cfg, "capture.interval_seconds", 45);
      M.cfgSet(cfg, "events_video.min_seconds", 8);
      M.cfgDelete(cfg, "daily_video.crf");
      M.migrateConfig(cfg);
      assert.deepEqual(JSON.parse(JSON.stringify(M.cfgGet(cfg, path, "MISSING"))), value);
    });
  }

  test("the dirty check sees an edit but not a re-save of the same values", () => {
    const cfg = sampleConfig();
    const snap = M.snapshotConfig(cfg);
    M.cfgSet(cfg, "capture.interval_seconds", 60);   // same value
    assert.equal(M.isDirty(snap, cfg), false);
    M.cfgSet(cfg, "cameras.0.ptz_home.preset", 4);   // inside a key the form does not render
    assert.equal(M.isDirty(snap, cfg), true);
  });
});

test.describe("dirty tracking", () => {
  test("a fresh snapshot is clean; null snapshot (no Config page) is never dirty", () => {
    const cfg = sampleConfig();
    assert.equal(M.isDirty(M.snapshotConfig(cfg), cfg), false);
    assert.equal(M.isDirty(null, cfg), false);
  });

  test("any change makes it dirty and putting the value back makes it clean again", () => {
    const cfg = sampleConfig();
    const snap = M.snapshotConfig(cfg);
    M.cfgSet(cfg, "daily_video.fps", 24);
    assert.equal(M.isDirty(snap, cfg), true);
    M.cfgSet(cfg, "daily_video.fps", 30);
    assert.equal(M.isDirty(snap, cfg), false);
  });

  test("adding, removing and deleting count", () => {
    const cfg = sampleConfig();
    const snap = M.snapshotConfig(cfg);
    cfg.cameras.push({name: "new-camera"});
    assert.equal(M.isDirty(snap, cfg), true);
    cfg.cameras.pop();
    assert.equal(M.isDirty(snap, cfg), false);
    M.cfgDelete(cfg, "webapp.port");
    assert.equal(M.isDirty(snap, cfg), true);
  });

  test("changedPaths names each differing leaf, walks objects, compares arrays whole", () => {
    const cfg = sampleConfig();
    const snap = M.snapshotConfig(cfg);
    assert.deepEqual(M.changedPaths(snap, cfg), []);
    M.cfgSet(cfg, "capture.interval_seconds", 90);
    M.cfgSet(cfg, "events.burst_tags", ["storm"]);
    M.cfgSet(cfg, "mqtt.enabled", true);
    M.cfgDelete(cfg, "webapp.port");
    assert.deepEqual(M.changedPaths(snap, cfg).sort(),
      ["capture.interval_seconds", "events.burst_tags", "mqtt.enabled", "webapp.port"]);
  });

  test("migrations run before the snapshot, so opening the page is not a change", () => {
    const cfg = sampleConfig();
    delete cfg.capture.timezone;
    cfg.webapp.accent_color = "amber";
    cfg.events_video = {tags: ["storm"], fps: 30, min_frames: 150};
    M.migrateConfig(cfg);
    const snap = M.snapshotConfig(cfg);
    assert.equal(M.isDirty(snap, cfg), false);
    // ...and running them again changes nothing (idempotent).
    M.migrateConfig(cfg);
    assert.equal(M.isDirty(snap, cfg), false);
  });
});

test.describe("migrateConfig", () => {
  test("an unset time zone becomes '' (auto); a set one is left alone", () => {
    const a = sampleConfig(); delete a.capture.timezone;
    assert.equal(M.migrateConfig(a).capture.timezone, "");
    const b = sampleConfig(); b.capture.timezone = "Europe/Paris";
    assert.equal(M.migrateConfig(b).capture.timezone, "Europe/Paris");
  });

  test("min_frames becomes min_seconds using the clip fps, and the old key goes", () => {
    const cfg = sampleConfig();
    cfg.events_video = {fps: 25, min_frames: 100};
    M.migrateConfig(cfg);
    assert.equal(cfg.events_video.min_seconds, 4);
    assert.ok(!("min_frames" in cfg.events_video));
    const noFps = sampleConfig();
    noFps.events_video = {min_frames: 45};
    M.migrateConfig(noFps);
    assert.equal(noFps.events_video.min_seconds, 1.5);       // 45 frames at the default 30 fps
  });

  test("min_seconds already present wins; min_frames is left for the build to ignore", () => {
    const cfg = sampleConfig();
    cfg.events_video = {min_seconds: 9, min_frames: 30};
    M.migrateConfig(cfg);
    assert.equal(cfg.events_video.min_seconds, 9);
    assert.equal(cfg.events_video.min_frames, 30);
  });

  test("legacy accent names are rewritten to the new ones; new names and absence untouched", () => {
    for (const [from, to] of [["amber", "tangerine"], ["purple", "violet"], ["red", "tangerine"], ["green", "teal"], ["yellow", "lime"]]) {
      const cfg = sampleConfig(); cfg.webapp.accent_color = from;
      assert.equal(M.migrateConfig(cfg).webapp.accent_color, to, from);
    }
    const cfg = sampleConfig(); cfg.webapp.accent_color = "orchid";
    assert.equal(M.migrateConfig(cfg).webapp.accent_color, "orchid");
    const none = sampleConfig(); delete none.webapp.accent_color;
    assert.ok(!("accent_color" in M.migrateConfig(none).webapp));
  });
});

test.describe("accent map", () => {
  test("the nine current accents map to themselves", () => {
    assert.deepEqual(Object.keys(M.ACCENT_HEX).sort(),
      ["blue", "graphite", "indigo", "lime", "orchid", "rose", "tangerine", "teal", "violet"]);
    for (const name of Object.keys(M.ACCENT_HEX)) assert.equal(M.resolveAccent(name), name);
  });

  test("legacy names map as designed", () => {
    assert.deepEqual(M.LEGACY_ACCENTS, {
      purple: "violet", amber: "tangerine", green: "teal", red: "tangerine", yellow: "lime"});
    assert.equal(M.resolveAccent("purple"), "violet");
    assert.equal(M.resolveAccent("amber"), "tangerine");
  });

  test("unknown, missing and inherited-property names fall back to the default", () => {
    for (const bad of ["pink", "", null, undefined, 3, "toString", "__proto__", "constructor"]) {
      assert.equal(M.resolveAccent(bad), "indigo", String(bad));
    }
    assert.equal(M.DEFAULT_ACCENT, "indigo");
  });

  test("every legacy target is a current accent", () => {
    for (const to of Object.values(M.LEGACY_ACCENTS)) assert.ok(to in M.ACCENT_HEX, to);
  });
});

test.describe("preset matching", () => {
  const defaultIndex = 1;                                   // "Balanced"
  const fromCfg = (cfg, presets, di = defaultIndex, defaults) =>
    M.matchPresetIndex(presets, M.presetCurrentValues(cfg, presets, di, defaults));

  test("each storm tier is recognised from its own numbers", () => {
    M.STORM_SENSITIVITY_PRESETS.forEach((preset, i) => {
      const cfg = {};
      for (const [path, v] of Object.entries(preset.values)) M.cfgSet(cfg, path, v);
      assert.equal(fromCfg(cfg, M.STORM_SENSITIVITY_PRESETS), i, preset.name);
    });
  });

  test("hand-tuned numbers are Custom (-1), never the nearest tier", () => {
    const cfg = {events: {storm_cape_min: 801, storm_precip_mm: 0.1}};
    assert.equal(fromCfg(cfg, M.STORM_SENSITIVITY_PRESETS), -1);
    const one = {events: {storm_cape_min: 1500, storm_precip_mm: 0.4}};
    assert.equal(fromCfg(one, M.STORM_SENSITIVITY_PRESETS), -1);   // one of two match
    const wind = {events: {wind_gust_kmh: 79}};
    assert.equal(fromCfg(wind, M.WIND_SENSITIVITY_PRESETS), -1);
  });

  test("keys absent from the config read as the default tier", () => {
    assert.equal(fromCfg({}, M.STORM_SENSITIVITY_PRESETS), 1);
    assert.equal(fromCfg({}, M.SNOW_SENSITIVITY_PRESETS), 1);
  });

  test("snow tiers, including the zero (Aggressive) value that is falsy but real", () => {
    assert.equal(fromCfg({events: {snow_cm_min: 0.5}}, M.SNOW_SENSITIVITY_PRESETS), 0);
    assert.equal(fromCfg({events: {snow_cm_min: 0.1}}, M.SNOW_SENSITIVITY_PRESETS), 1);
    assert.equal(fromCfg({events: {snow_cm_min: 0}}, M.SNOW_SENSITIVITY_PRESETS), 2);
    assert.equal(fromCfg({events: {snow_cm_min: 0.3}}, M.SNOW_SENSITIVITY_PRESETS), -1);
  });

  test("video quality: High is the shipped tier; an empty config is Custom, not High", () => {
    const high = M.VIDEO_QUALITY_PRESETS.findIndex(p => p.name === "High");
    const defaults = {"daily_video.max_height": 0, "daily_video.max_bitrate_mbps": 30};
    assert.equal(fromCfg({daily_video: {max_height: 1440, max_bitrate_mbps: 30}},
                         M.VIDEO_QUALITY_PRESETS, high, defaults), high);
    // neither key set: full resolution with a 30 Mbps cap, which no tier is
    assert.equal(fromCfg({}, M.VIDEO_QUALITY_PRESETS, high, defaults), -1);
    // Original is 0/0 and must not be confused with "unset"
    assert.equal(fromCfg({daily_video: {max_height: 0, max_bitrate_mbps: 0}},
                         M.VIDEO_QUALITY_PRESETS, high, defaults), 3);
    assert.equal(fromCfg({daily_video: {max_height: 720, max_bitrate_mbps: 8}},
                         M.VIDEO_QUALITY_PRESETS, high, defaults), 0);
  });

  test("numbers typed as strings still match (inputs report strings)", () => {
    const values = {"events.snow_cm_min": "0.5"};
    assert.equal(M.matchPresetIndex(M.SNOW_SENSITIVITY_PRESETS, values), 0);
  });

  test("every preset table is internally consistent", () => {
    for (const table of [M.STORM_SENSITIVITY_PRESETS, M.WIND_SENSITIVITY_PRESETS, M.SNOW_SENSITIVITY_PRESETS, M.VIDEO_QUALITY_PRESETS]) {
      const keys = Object.keys(table[0].values).sort();
      for (const p of table) {
        assert.deepEqual(Object.keys(p.values).sort(), keys, p.name);
        assert.ok(p.blurb && p.blurb.length > 10, p.name);
      }
      const names = table.map(p => p.name);
      assert.equal(new Set(names).size, names.length);
    }
  });
});

test.describe("video grouping and event labels", () => {
  const vid = label => ({camera: "c", type: "daily", label, size_mb: 1});

  test("daily labels group by year then month, keeping first-seen order", () => {
    const groups = M.groupByYearMonth([
      vid("2026-12-05"), vid("2026-12-04"), vid("2026-11-30"), vid("2025-12-31")]);
    assert.deepEqual(groups.map(g => [g.year, g.count]), [["2026", 3], ["2025", 1]]);
    assert.deepEqual(groups[0].months.map(m => [m.month, m.name, m.videos.length]),
      [["12", "Dec", 2], ["11", "Nov", 1]]);
  });

  test("a label with no date goes to Other / Undated rather than being dropped", () => {
    const groups = M.groupByYearMonth([vid("weird")]);
    assert.equal(groups[0].year, "Other");
    assert.equal(groups[0].months[0].name, "Undated");
    assert.equal(groups[0].count, 1);
  });

  test("event labels: date, tag, nth span of the day, optional start time", () => {
    assert.deepEqual(M.parseEventLabel("2026-11-18_storm"),
      {date: "2026-11-18", tag: "storm", index: 1, time: null});
    assert.deepEqual(M.parseEventLabel("2026-11-18_storm-2"),
      {date: "2026-11-18", tag: "storm", index: 2, time: null});
    assert.deepEqual(M.parseEventLabel("2026-11-18_storm_1432"),
      {date: "2026-11-18", tag: "storm", index: 1, time: "14:32"});
  });

  test("hyphenated tags keep their hyphen; the numeric suffix is only the span number", () => {
    assert.deepEqual(M.parseEventLabel("2026-11-18_full-moon"),
      {date: "2026-11-18", tag: "full-moon", index: 1, time: null});
    assert.deepEqual(M.parseEventLabel("2026-11-18_lunar-eclipse-3"),
      {date: "2026-11-18", tag: "lunar-eclipse", index: 3, time: null});
  });

  test("anything else is null, not a guess", () => {
    for (const bad of ["", null, undefined, "2026-11-18", "storm", "2026-11-18_", "2026-11-18_Storm",
                       "2026-11-18_storm_14", "x2026-11-18_storm"]) {
      assert.equal(M.parseEventLabel(bad), null, String(bad));
    }
  });
});

// ---- RL-23: wind ------------------------------------------------------------

// A config as it was before the split: storm_gust_kmh, no `wind` anywhere.
function preSplit() {
  const cfg = sampleConfig();
  cfg.events.storm_cape_min = 400;
  cfg.events.storm_gust_kmh = 45;          // the Aggressive storm tier
  cfg.events.burst_tags = ["storm", "snow"];
  cfg.events_video.tags = ["storm"];
  return cfg;
}

test.describe("migrateConfig: wind split", () => {
  test("renames storm_gust_kmh to wind_gust_kmh and puts wind next to storm in both lists", () => {
    const cfg = M.migrateConfig(preSplit());
    assert.equal(cfg.events.wind_gust_kmh, 45);
    assert.ok(!("storm_gust_kmh" in cfg.events));
    assert.deepEqual(cfg.events.burst_tags, ["storm", "wind", "snow"]);
    assert.deepEqual(cfg.events_video.tags, ["storm", "wind"]);
  });

  test("a list without storm gets no wind", () => {
    const cfg = preSplit();
    cfg.events.burst_tags = ["snow"];
    M.migrateConfig(cfg);
    assert.deepEqual(cfg.events.burst_tags, ["snow"]);
    assert.deepEqual(cfg.events_video.tags, ["storm", "wind"]);
  });

  test("wind already listed means it is not pre-split: lists untouched, key still renamed", () => {
    const cfg = preSplit();
    cfg.events_video.tags = ["wind"];
    M.migrateConfig(cfg);
    assert.deepEqual(cfg.events.burst_tags, ["storm", "snow"]);
    assert.deepEqual(cfg.events_video.tags, ["wind"]);
    assert.equal(cfg.events.wind_gust_kmh, 45);
  });

  test("an existing wind_gust_kmh wins over the legacy key, which is dropped", () => {
    const cfg = preSplit();
    cfg.events.wind_gust_kmh = 80;
    M.migrateConfig(cfg);
    assert.equal(cfg.events.wind_gust_kmh, 80);
    assert.ok(!("storm_gust_kmh" in cfg.events));
    assert.deepEqual(cfg.events.burst_tags, ["storm", "snow"]);   // new key present: not pre-split
  });

  test("a fresh config (neither key) is left alone", () => {
    const cfg = sampleConfig();
    delete cfg.events.storm_gust_kmh;
    const before = M.snapshotConfig(cfg);
    M.migrateConfig(cfg);
    assert.ok(!("wind_gust_kmh" in cfg.events));
    assert.equal(M.snapshotConfig(cfg), before);
  });

  test("idempotent, and the page is not dirty after migration", () => {
    const cfg = M.migrateConfig(preSplit());
    const snap = M.snapshotConfig(cfg);
    assert.equal(M.isDirty(snap, cfg), false);
    M.migrateConfig(cfg);
    assert.equal(M.snapshotConfig(cfg), snap);
    // Saving what the page now shows is what the rule used to imply.
    assert.deepEqual(M.effectiveTags(cfg, "burst_tags"), cfg.events.burst_tags);
    assert.deepEqual(M.effectiveTags(cfg, "video_tags"), cfg.events_video.tags);
  });

  test("effectiveTags agrees before and after migration (behaviour preserved)", () => {
    const before = preSplit();
    const want = {burst: M.effectiveTags(before, "burst_tags"), video: M.effectiveTags(before, "video_tags")};
    assert.deepEqual(want, {burst: ["storm", "snow", "wind"], video: ["storm", "wind"]});
    const after = M.migrateConfig(preSplit());
    assert.deepEqual(M.effectiveTags(after, "burst_tags").sort(), want.burst.slice().sort());
    assert.deepEqual(M.effectiveTags(after, "video_tags").sort(), want.video.slice().sort());
  });
});

test.describe("wind and storm presets", () => {
  const idx = (presets, cfg) =>
    M.matchPresetIndex(presets, M.presetCurrentValues(cfg, presets, 1));

  test("storm presets carry no gust key", () => {
    for (const p of M.STORM_SENSITIVITY_PRESETS) {
      assert.deepEqual(Object.keys(p.values).sort(), ["events.storm_cape_min", "events.storm_precip_mm"], p.name);
    }
    assert.deepEqual(M.STORM_SENSITIVITY_PRESETS.map(p => p.values["events.storm_cape_min"]), [1500, 800, 400]);
    assert.deepEqual(M.STORM_SENSITIVITY_PRESETS.map(p => p.values["events.storm_precip_mm"]), [0.5, 0.1, 0.1]);
  });

  test("wind presets are 80 / 60 / 45 with the approved blurbs", () => {
    assert.deepEqual(M.WIND_SENSITIVITY_PRESETS.map(p => [p.name, p.values["events.wind_gust_kmh"]]),
      [["Conservative", 80], ["Balanced", 60], ["Aggressive", 45]]);
    assert.deepEqual(M.WIND_SENSITIVITY_PRESETS.map(p => p.blurb), [
      "Only strong gust fronts and squalls.",
      "Gusty days that move clouds and trees noticeably.",
      "Breezy days too; expect more clips."]);
  });

  test("an existing Aggressive storm config maps to Aggressive/Aggressive after migration", () => {
    const cfg = M.migrateConfig(preSplit());
    assert.equal(idx(M.STORM_SENSITIVITY_PRESETS, cfg), 2);
    assert.equal(idx(M.WIND_SENSITIVITY_PRESETS, cfg), 2);
  });

  test("each old tier lands on the same named tier for both sliders", () => {
    [[1500, 0.5, 80, 0], [800, 0.1, 60, 1], [400, 0.1, 45, 2]].forEach(([cape, precip, gust, want]) => {
      const cfg = {events: {storm_cape_min: cape, storm_precip_mm: precip, storm_gust_kmh: gust}};
      M.migrateConfig(cfg);
      assert.equal(idx(M.STORM_SENSITIVITY_PRESETS, cfg), want);
      assert.equal(idx(M.WIND_SENSITIVITY_PRESETS, cfg), want);
    });
  });
});

test.describe("wouldRecord", () => {
  const cams = [{name: "driveway", events_enabled: true}, {name: "back-garden"},
                {name: "indoor", events_enabled: false}];
  const base = (over = {}) => Object.assign({
    events: {weather_enabled: true, burst_tags: ["storm", "wind", "snow"], wind_gust_kmh: 45,
             burst_interval_seconds: 10, snow_cm_min: 0.1},
    events_video: {tags: ["wind", "storm"]},
  }, over);
  const wind = {kind: "wind", peak_gust: 53};

  test("the approved sentence for wind, cameras listed, opted-out one dropped", () => {
    const r = M.wouldRecord(base(), wind, cams);
    assert.equal(r.records, true);
    assert.deepEqual(r.actions, ["burst", "clip"]);
    assert.deepEqual(r.cameras, ["driveway", "back-garden"]);
    assert.equal(r.reason,
      "If the forecast holds, this would trigger a wind recording: gusts up to 53 km/h, "
      + "at or above your 45 km/h (Aggressive). Capture speeds up to every 10 s and a wind clip is built. "
      + "Cameras: driveway, back-garden.");
  });

  test("an NWS-only wind event (no peak_gust) never says \"null km/h\"", () => {
    const r = M.wouldRecord(base(), {kind: "wind", peak_gust: null, agreement: "nws-only"}, cams);
    assert.equal(r.records, true);                       // precondition: the chip is shown
    assert.ok(!/null|undefined/.test(r.reason), r.reason);
    assert.match(r.reason, /National Weather Service expects high wind/);
  });

  test("tag in burst_tags only / clip tags only / both / neither", () => {
    const only = (burst, clip) => M.wouldRecord(
      base({events: Object.assign(base().events, {burst_tags: burst}), events_video: {tags: clip}}), wind, cams);
    assert.deepEqual(only(["wind"], []).actions, ["burst"]);
    assert.deepEqual(only([], ["wind"]).actions, ["clip"]);
    assert.deepEqual(only(["wind"], ["wind"]).actions, ["burst", "clip"]);
    const neither = only(["storm"], ["storm"]);
    assert.equal(neither.records, false);
    assert.deepEqual(neither.actions, []);
    assert.match(only(["wind"], []).reason, /Capture speeds up/);
    assert.doesNotMatch(only(["wind"], []).reason, /clip is built/);
    assert.match(only([], ["wind"]).reason, /clip is built/);
    assert.doesNotMatch(only([], ["wind"]).reason, /Capture speeds up/);
  });

  test("weather tagging off means no chip", () => {
    const cfg = base();
    cfg.events.weather_enabled = false;
    assert.equal(M.wouldRecord(cfg, wind, cams).records, false);
    assert.equal(M.wouldRecord(base(), wind, cams).records, true);   // control
  });

  test("camera opt-outs drop cameras; no willing camera means no chip", () => {
    assert.deepEqual(M.wouldRecord(base(), wind, cams).cameras, ["driveway", "back-garden"]);
    const none = M.wouldRecord(base(), wind, [{name: "indoor", events_enabled: false}]);
    assert.equal(none.records, false);
    assert.deepEqual(none.cameras, []);
  });

  test("the legacy rule applies: a pre-split storm entry records wind too", () => {
    const legacy = {events: {weather_enabled: true, burst_tags: ["storm"], storm_gust_kmh: 45},
                    events_video: {tags: []}};
    const r = M.wouldRecord(legacy, wind, cams);
    assert.equal(r.records, true);
    assert.deepEqual(r.actions, ["burst"]);
    assert.match(r.reason, /at or above your 45 km\/h \(Aggressive\)/);
  });

  test("snow applies snow_cm_min to each forecast hour", () => {
    const snow = hours => ({kind: "snow", hourly_snow_cm: hours});
    assert.equal(M.wouldRecord(base(), snow([0.05, 0.09]), cams).records, false);   // below 0.1
    const yes = M.wouldRecord(base(), snow([0.05, 0.3]), cams);
    assert.equal(yes.records, true);
    assert.match(yes.reason, /up to 0.3 cm of snow in an hour/);
    assert.match(yes.reason, /approximate/);
    assert.equal(M.wouldRecord(base(), snow([]), cams).records, false);
    const strict = base();
    strict.events.snow_cm_min = 0.5;
    assert.equal(M.wouldRecord(strict, snow([0.3]), cams).records, false);
    const trace = base();
    trace.events.snow_cm_min = 0;
    assert.equal(M.wouldRecord(trace, snow([0]), cams).records, false);   // nothing measurable
  });

  test("storm records on its tag; moon events never do", () => {
    assert.equal(M.wouldRecord(base(), {kind: "storm"}, cams).records, true);
    for (const kind of ["full-moon", "blue-moon", "harvest-moon", "blood-moon", "lunar-eclipse"]) {
      const cfg = base();
      cfg.events.burst_tags.push(kind);
      cfg.events_video.tags.push(kind);
      // Carry wind- and snow-shaped fields too, so only the kind can say no.
      const r = M.wouldRecord(cfg, {kind, certain: true, peak_gust: 99, hourly_snow_cm: [5]}, cams);
      assert.equal(r.records, false, kind);
    }
  });

  test("always 'would', never 'will'", () => {
    for (const ev of [wind, {kind: "storm"}, {kind: "snow", hourly_snow_cm: [1]}]) {
      const r = M.wouldRecord(base(), ev, cams);
      assert.equal(r.records, true, ev.kind);
      assert.match(r.reason, /would trigger/);
      assert.doesNotMatch(r.reason, /\bwill\b/);
    }
  });
});

test.describe("tagIconName", () => {
  test("wind, storm, snow and moon tags have icons; others do not", () => {
    assert.equal(M.tagIconName("wind"), "wind-cloud");
    assert.equal(M.tagIconName("storm"), "cloud-bolt");
    assert.equal(M.tagIconName("snow"), "snowflake");
    assert.equal(M.tagIconName("blood-moon"), "moon");
    assert.equal(M.tagIconName("rain"), null);
  });
});

test.describe("save confirmation (RL-26)", () => {
  const key = "1796608659898634011:1553:3264965";
  const status = {signature_key: key, loaded_at: "2026-12-06T19:57:42-06:00"};

  test("matching signature confirms with the server's clock time", () => {
    assert.deepEqual(M.captureConfirm(key, status, 3000), {done: true, ok: true, at: "19:57:42"});
  });

  test("an older signature or no status keeps waiting, then times out", () => {
    const old = {signature_key: "1:2:3", loaded_at: "2026-12-06T19:50:00-06:00"};
    assert.deepEqual(M.captureConfirm(key, old, 3000), {done: false});
    assert.deepEqual(M.captureConfirm(key, null, 3000), {done: false});
    assert.deepEqual(M.captureConfirm(key, {}, M.CAPTURE_CONFIRM_TIMEOUT_MS), {done: true, ok: false});
    assert.equal(M.captureConfirm(key, old, M.CAPTURE_CONFIRM_TIMEOUT_MS - 1).done, false);
  });

  test("no saved key never confirms", () => {
    assert.equal(M.captureConfirm(null, {signature_key: null}, 1000).done, false);
  });

  test("messages: short, restart only when named, a warning on timeout", () => {
    assert.deepEqual(M.savedMessage([], null), {cls: "ok", text: "Saved."});
    assert.deepEqual(M.savedMessage([], {done: true, ok: true, at: "19:57:42"}),
                     {cls: "ok", text: "Saved · capture applied it at 19:57:42"});
    assert.equal(M.savedMessage(["webapp.workers"], null).text,
                 "Saved · restart needed for: webapp.workers");
    const late = M.savedMessage([], {done: true, ok: false});
    assert.equal(late.cls, "error");
    assert.match(late.text, /hasn't picked it up after 20 s\. Is reolapse-capture running\?/);
  });
});
