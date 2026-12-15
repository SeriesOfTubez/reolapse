// RL-28: the Home "Needs attention" thresholds come from the server's `attention`
// object instead of constants. Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const ROOT = path.join(__dirname, "..", "..", "..", "..");
const lines = file => fs.readFileSync(path.join(ROOT, file), "utf8").split("\n");

const DEFAULTS = {offlineIntervals: 3, gapMinutes: 30, diskPct: 90, diskWarnPct: 80, diskFullMb: 500, heavyDayPct: 100};
const latest = (age, over) => Object.assign(
  {frame: "2026-12-06/120000.jpg", age_seconds: age, in_window: true, interval_seconds: 60}, over);
const cam = (name, age, today) => ({name, latest: latest(age), today: today || {}});
const okStatus = {state: "idle", last: {kind: "daily", label: "2026-12-05", ok: true}};
const storage = pct => ({system: {disk_used_pct: pct, disk_free_gb: 10, disk_total_gb: 100}});

test.describe("attentionSettings", () => {
  test("no payload, or a payload that is not an object, gives the defaults", () => {
    for (const raw of [undefined, null, 5, "x", [], {}]) {
      assert.deepEqual(M.attentionSettings(raw), DEFAULTS, String(raw));
    }
    assert.deepEqual(M.ATTENTION, DEFAULTS);
  });

  test("valid values are used, key by key", () => {
    const got = M.attentionSettings({offline_intervals: 5, gap_minutes: 10, disk_pct: 95, disk_warn_pct: 70});
    assert.deepEqual(got, {offlineIntervals: 5, gapMinutes: 10, diskPct: 95, diskWarnPct: 70,
                           diskFullMb: 500, heavyDayPct: 100});
    // One key alone: the other three stay at their defaults.
    assert.deepEqual(M.attentionSettings({gap_minutes: 120}), Object.assign({}, DEFAULTS, {gapMinutes: 120}));
  });

  test("limits are inclusive and one outside falls back, per key", () => {
    const lim = M.ATTENTION_LIMITS;
    assert.deepEqual(lim, {offlineIntervals: [1, 100], gapMinutes: [5, 1440], diskPct: [51, 99], diskWarnPct: [50, 98],
                           diskFullMb: [50, 50000], heavyDayPct: [0, 500]});
    const key = {offlineIntervals: "offline_intervals", gapMinutes: "gap_minutes", diskPct: "disk_pct",
                 diskWarnPct: "disk_warn_pct", diskFullMb: "disk_full_mb", heavyDayPct: "heavy_day_pct"};
    for (const [name, [lo, hi]] of Object.entries(lim)) {
      // The two disk keys constrain each other (warn < disk), so their extremes are
      // taken from a sane pair: disk_pct 50 and warn_pct 99 can never be valid, which
      // is why the inclusive checks below use 51 / 98 beside the other key's own limit.
      const base = name === "diskWarnPct" ? {disk_pct: 99} : name === "diskPct" ? {disk_warn_pct: 50} : {};
      const okLo = name === "diskPct" ? lo + 1 : lo, okHi = name === "diskWarnPct" ? hi - 1 : hi;
      assert.equal(M.attentionSettings(Object.assign({}, base, {[key[name]]: okLo}))[name], okLo, name + " min");
      assert.equal(M.attentionSettings(Object.assign({}, base, {[key[name]]: okHi}))[name], okHi, name + " max");
      assert.equal(M.attentionSettings({[key[name]]: lo - 1})[name], DEFAULTS[name], name + " below");
      assert.equal(M.attentionSettings({[key[name]]: hi + 1})[name], DEFAULTS[name], name + " above");
    }
    // The extremes that are not a valid pair fall back together rather than half-apply.
    assert.deepEqual(M.attentionSettings({disk_pct: 50}).diskPct, 90);
    assert.deepEqual(M.attentionSettings({disk_warn_pct: 99}).diskWarnPct, 80);
  });

  test("garbage falls back per key and never throws, and a good key beside it survives", () => {
    for (const bad of ["7", true, false, null, NaN, Infinity, -Infinity, {}, [], [5]]) {
      const got = M.attentionSettings({offline_intervals: bad, gap_minutes: 60, disk_pct: bad, disk_warn_pct: bad});
      assert.equal(got.offlineIntervals, 3, String(bad));
      assert.equal(got.diskPct, 90, String(bad));
      assert.equal(got.diskWarnPct, 80, String(bad));
      assert.equal(got.gapMinutes, 60, "the one good value is kept: " + String(bad));
    }
  });

  test("an inverted or equal warn/disk pair falls back to both defaults together", () => {
    assert.deepEqual(M.attentionSettings({disk_pct: 70, disk_warn_pct: 75}),
                     {offlineIntervals: 3, gapMinutes: 30, diskPct: 90, diskWarnPct: 80,
                      diskFullMb: 500, heavyDayPct: 100});
    assert.deepEqual(M.attentionSettings({disk_pct: 70, disk_warn_pct: 70}).diskPct, 90);
    // Just below is a fine pair and is used as given.
    assert.deepEqual(M.attentionSettings({disk_pct: 70, disk_warn_pct: 69}),
                     {offlineIntervals: 3, gapMinutes: 30, diskPct: 70, diskWarnPct: 69,
                      diskFullMb: 500, heavyDayPct: 100});
    // One key given whose default would invert the pair (disk 70 < default warn 80).
    const lone = M.attentionSettings({disk_pct: 70});
    assert.equal(lone.diskPct, 90);
    assert.equal(lone.diskWarnPct, 80);
  });
});

test.describe("cameraState with custom thresholds", () => {
  test("offline fires just past the chosen number of intervals and not one second below", () => {
    const five = {offline_intervals: 5};
    assert.equal(M.cameraState(latest(300), {}, five), "online");        // exactly 5 x 60 is not past it
    assert.equal(M.cameraState(latest(301), {}, five), "offline");
    // The same ages under the default (3): 301 is offline, 180 is not.
    assert.equal(M.cameraState(latest(301), {}), "offline");
    assert.equal(M.cameraState(latest(181), {}, {offline_intervals: 3}), "offline");
    // One interval: strict.
    assert.equal(M.cameraState(latest(60), {}, {offline_intervals: 1}), "online");
    assert.equal(M.cameraState(latest(61), {}, {offline_intervals: 1}), "offline");
  });

  test("uses the camera's own interval times the setting", () => {
    const l = age => latest(age, {interval_seconds: 300});
    assert.equal(M.cameraState(l(1500), {}, {offline_intervals: 5}), "online");
    assert.equal(M.cameraState(l(1501), {}, {offline_intervals: 5}), "offline");
  });

  test("a garbage setting behaves as the default", () => {
    assert.equal(M.cameraState(latest(181), {}, {offline_intervals: "9"}), "offline");
    assert.equal(M.cameraState(latest(180), {}, {offline_intervals: NaN}), "online");
  });

  test("an idle camera is still never offline, whatever the setting", () => {
    assert.equal(M.cameraState(latest(99999, {in_window: false}), {}, {offline_intervals: 1}), "idle");
  });
});

test.describe("attentionItems with custom thresholds", () => {
  const items = (input, attention) => M.attentionItems(Object.assign({buildStatus: okStatus}, input, {attention}));

  test("the capture gap fires at the chosen minutes and not one second below", () => {
    const at = sec => items({cameras: [cam("a", 10, {longest_gap_seconds: sec})]}, {gap_minutes: 10});
    assert.deepEqual(at(599), []);
    const [item] = at(600);
    assert.equal(item.key, "gap:a");
    // Under the default (30 min) the same 10-minute gap is quiet.
    assert.deepEqual(items({cameras: [cam("a", 10, {longest_gap_seconds: 600})]}, undefined), []);
    // A larger value raises the bar.
    assert.deepEqual(items({cameras: [cam("a", 10, {longest_gap_seconds: 1800})]}, {gap_minutes: 60}), []);
  });

  test("the disk banner fires at the chosen percent and not 0.1 below", () => {
    assert.deepEqual(items({storage: storage(69.9)}, {disk_pct: 70, disk_warn_pct: 60}), []);
    const [item] = items({storage: storage(70)}, {disk_pct: 70, disk_warn_pct: 60});
    assert.equal(item.key, "disk");
    assert.equal(item.severity, "danger");
    // 90 is quiet once the bar is 95; and the default still fires at 90.
    assert.deepEqual(items({storage: storage(94.9)}, {disk_pct: 95}), []);
    assert.equal(items({storage: storage(90)}, undefined)[0].key, "disk");
  });

  test("the offline item follows the chosen interval count", () => {
    assert.deepEqual(items({cameras: [cam("a", 300)]}, {offline_intervals: 5}), []);
    const [item] = items({cameras: [cam("a", 301)]}, {offline_intervals: 5});
    assert.equal(item.key, "offline:a");
  });

  test("a camera that is offline raises no gap item (unchanged), with custom thresholds too", () => {
    const got = items({cameras: [cam("a", 400, {longest_gap_seconds: 4000})]}, {offline_intervals: 5, gap_minutes: 5});
    assert.deepEqual(got.map(i => i.key), ["offline:a"]);
  });

  test("garbage in the payload changes nothing", () => {
    const junk = {offline_intervals: "x", gap_minutes: null, disk_pct: {}, disk_warn_pct: NaN};
    assert.deepEqual(items({storage: storage(89.9), cameras: [cam("a", 10, {longest_gap_seconds: 1799})]}, junk), []);
    assert.equal(items({storage: storage(90)}, junk)[0].key, "disk");
  });
});

test.describe("homeTiles with custom thresholds", () => {
  const disk = (pct, attention) => M.homeTiles({storage: storage(pct), attention}).find(t => t.key === "disk");

  test("the Disk tile turns to a warning at the chosen level and to danger at the banner level", () => {
    const att = {disk_warn_pct: 60, disk_pct: 95};
    assert.equal(disk(59.9, att).tone, "success");
    assert.equal(disk(60, att).tone, "warning");
    assert.equal(disk(94.9, att).tone, "warning");
    assert.equal(disk(95, att).tone, "danger");
    // Defaults: 79.9 success, 80 warning, 90 danger.
    assert.equal(disk(79.9).tone, "success");
    assert.equal(disk(80).tone, "warning");
    assert.equal(disk(90).tone, "danger");
  });

  test("an inverted pair gives the defaults for both tones", () => {
    const att = {disk_warn_pct: 90, disk_pct: 60};
    assert.equal(disk(85, att).tone, "warning");
    assert.equal(disk(60, att).tone, "success");
  });

  test("the Cameras tile counts a camera online or offline by the chosen interval count", () => {
    const tile = (age, attention) => M.homeTiles({cameras: [cam("a", age)], attention}).find(t => t.key === "cameras");
    assert.equal(tile(250, {offline_intervals: 5}).value, "1 of 1");
    assert.equal(tile(250, undefined).value, "0 of 1");
  });
});

test.describe("applies-map entries for RL-27 / RL-28 / RL-30", () => {
  test("the attention keys apply now, on the web side", () => {
    for (const k of ["offline_intervals", "gap_minutes", "disk_pct", "disk_warn_pct"]) {
      const e = M.appliesFor("webapp.attention_" + k);
      assert.deepEqual([e.when, e.by], ["now", ["web"]], k);
    }
  });

  test("the build settings are 'next build' and cite the line that reads them", () => {
    const want = {"storage.build_history_days": /build_history_days\(cfg/,
                  "daily_video.retry_attempts": /daily_retry_attempts\(cfg/,
                  "daily_video.retry_per_night": /daily_retry_per_night\(cfg/};
    for (const [key, re] of Object.entries(want)) {
      const e = M.APPLIES[key];
      assert.equal(e.when, "build", key);
      const m = /^([\w.]+\.py):(\d+)$/.exec(e.consumer);
      assert.ok(m, key + " " + e.consumer);
      assert.match(lines(m[1])[Number(m[2]) - 1], re, `${key} -> ${e.consumer}`);
      assert.equal(M.appliesTag(key).text, "Next build");
    }
  });
});
