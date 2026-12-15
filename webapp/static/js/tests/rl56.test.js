// RL-56: Home says what is wrong when the disk is full: "Can't save" cameras, one
// disk item instead of N "no frame" lines, a live Disk tile, "Captured today" in
// scheduled slots, and the heavy-day warning. Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const ROOT = path.join(__dirname, "..", "..", "..", "..");
const APP_JS = fs.readFileSync(path.join(ROOT, "webapp/static/js/app.js"), "utf8");

const latest = (age, over) => Object.assign(
  {frame: "2026-12-14/120000.jpg", age_seconds: age, in_window: true, interval_seconds: 60}, over);
const cam = (name, age, over, today) => ({name, latest: latest(age, over), today: today || {}});
const FULL = {full: true};
const diskErr = {save_error: {reason: "write_failed", problem: "disk_full", since: "2026-12-14 13:50:00"}};
const sys = (free, pct, over) => ({system: Object.assign(
  {disk_free_gb: free, disk_used_pct: pct, disk_total_gb: 100}, over || {})});

test.describe("diskFull", () => {
  test("free space at or below the setting, or 100% used", () => {
    assert.equal(M.diskFull({disk_free_gb: 0.4, disk_used_pct: 99}), true);          // 410 MB, under the 500 MB default
    assert.equal(M.diskFull({disk_free_gb: 0.5, disk_used_pct: 99}), false);         // 512 MB (free space is reported to 0.1 GB)
    assert.equal(M.diskFull({disk_free_gb: 3, disk_used_pct: 100}), true);
    assert.equal(M.diskFull({disk_free_gb: 3, disk_used_pct: 50}), false);
  });
  test("the setting moves the line", () => {
    assert.equal(M.diskFull({disk_free_gb: 2, disk_used_pct: 90}, {disk_full_mb: 2048}), true);
    assert.equal(M.diskFull({disk_free_gb: 2, disk_used_pct: 90}, {disk_full_mb: 1024}), false);
    assert.equal(M.diskFull({disk_free_gb: 0.1, disk_used_pct: 90}, {disk_full_mb: 50}), false);
    // An out-of-range value falls back to the default (500 MB), under which 100 MB still is full.
    assert.equal(M.diskFull({disk_free_gb: 0.1, disk_used_pct: 90}, {disk_full_mb: 99999}), true);
  });
  test("no numbers is not full", () => {
    assert.equal(M.diskFull({}), false);
    assert.equal(M.diskFull(undefined), false);
    assert.equal(M.diskFull({disk_free_gb: null, disk_used_pct: null}), false);
  });
});

test.describe("cant_save", () => {
  test("a silent camera with a save error is Can't save, not Offline", () => {
    assert.equal(M.cameraState(latest(9000, diskErr), {}), "cant_save");
    assert.equal(M.cameraState(latest(9000, diskErr), {}, undefined, {full: false}), "cant_save");
  });
  test("a silent camera on a full disk is Can't save", () => {
    assert.equal(M.cameraState(latest(9000), {}, undefined, FULL), "cant_save");
  });
  test("precondition: the same silent camera is Offline with neither trigger", () => {
    assert.equal(M.cameraState(latest(9000), {}), "offline");
    assert.equal(M.cameraState(latest(9000), {}, undefined, {full: false}), "offline");
  });
  test("a camera that timed out (a save_error without a problem) is still Offline", () => {
    const timeout = {save_error: {reason: "timeout", since: "2026-12-14 13:50:00"}};
    assert.equal(M.cameraState(latest(9000, timeout), {}), "offline");
    // ...even on a full disk: capture said why, and it wasn't the disk.
    assert.equal(M.cameraState(latest(9000, timeout), {}, undefined, FULL), "offline");
    // Precondition: the same silence with no status entry does read Can't save.
    assert.equal(M.cameraState(latest(9000), {}, undefined, FULL), "cant_save");
  });
  test("not when the frame is fresh, outside the window, or absent", () => {
    assert.equal(M.cameraState(latest(30, diskErr), {}, undefined, FULL), "online");
    assert.equal(M.cameraState(latest(9000, Object.assign({in_window: false}, diskErr)), {}, undefined, FULL), "idle");
    assert.equal(M.cameraState(latest(null, Object.assign({frame: null}, diskErr)), {}, undefined, FULL), "none");
  });
  test("label and tone are defined and dangerous", () => {
    assert.equal(M.CAMERA_STATE_LABELS.cant_save, "Can't save");
    assert.equal(M.CAMERA_STATE_TONES.cant_save, "danger");
    assert.deepEqual(Object.keys(M.CAMERA_STATE_LABELS).sort(), Object.keys(M.CAMERA_STATE_TONES).sort());
  });
});

test.describe("attention items on a full disk", () => {
  const cams = [cam("front", 9000, diskErr), cam("back", 9000, diskErr), cam("garden", 9000, diskErr)];
  test("one disk item replaces the per-camera lines and the plain percentage", () => {
    const items = M.attentionItems({cameras: cams, storage: sys(0.01, 100)});
    assert.equal(items.length, 1);
    assert.deepEqual([items[0].rank, items[0].severity, items[0].action, items[0].key], [0, "danger", "storage", "disk"]);
    assert.equal(items[0].text, "The disk is full: frames can't be saved (3 cameras)");
  });
  test("the count follows the cameras, singular for one", () => {
    const items = M.attentionItems({cameras: [cams[0], cam("ok", 20)], storage: sys(0.01, 100)});
    assert.equal(items[0].text, "The disk is full: frames can't be saved (1 camera)");
  });
  test("a stale file with a full disk but live numbers still collapses (no save_error needed)", () => {
    const items = M.attentionItems({cameras: [cam("front", 9000), cam("back", 9000)], storage: sys(0.2, 99)});
    assert.deepEqual(items.map(i => i.key), ["disk"]);
    assert.match(items[0].text, /\(2 cameras\)/);
  });
  test("a camera that is offline for its own reasons keeps its line next to the disk item", () => {
    const timeout = {save_error: {reason: "timeout", since: "x"}};
    const items = M.attentionItems({cameras: [cam("front", 9000, diskErr), cam("lost", 9000, timeout)],
                                    storage: sys(40, 60)});
    assert.deepEqual(items.map(i => i.key), ["offline:lost", "disk"]);
  });
  test("a non-disk save problem is its own item with the reason", () => {
    const ro = {save_error: {reason: "write_failed", problem: "read_only", since: "x"}};
    const perm = {save_error: {reason: "write_failed", problem: "permission", since: "x"}};
    const other = {save_error: {reason: "write_failed", problem: "write_failed", since: "x"}};
    const items = M.attentionItems({cameras: [cam("a", 9000, ro), cam("b", 9000, perm), cam("c", 9000, other)],
                                    storage: sys(40, 60)});
    assert.deepEqual(items.map(i => [i.key, i.rank, i.action, i.text]), [
      ["cant_save:a", 0, "cameras", "a can't save frames: read-only file system"],
      ["cant_save:b", 0, "cameras", "b can't save frames: permission denied"],
      ["cant_save:c", 0, "cameras", "c can't save frames: a write error"]]);
  });
  test("precondition: without the disk, silent cameras keep today's text", () => {
    const items = M.attentionItems({cameras: [cam("front", 9000)], storage: sys(40, 60)});
    assert.deepEqual(items.map(i => i.text), ["front has sent no frame for 3 h"]);
  });
  test("a full disk with every camera fine keeps the plain percentage item", () => {
    const items = M.attentionItems({cameras: [cam("front", 20)], storage: sys(40, 95)});
    assert.deepEqual(items.map(i => i.text), ["The disk is 95% full"]);
  });
  test("no gap item for a camera that cannot save", () => {
    const items = M.attentionItems({cameras: [cam("front", 9000, diskErr, {longest_gap_seconds: 99999})],
                                    storage: sys(0.01, 100)});
    assert.deepEqual(items.map(i => i.key), ["disk"]);
  });
  test("the setting decides what counts as full", () => {
    const input = {cameras: [cam("front", 9000)], storage: sys(1.5, 60)};
    assert.deepEqual(M.attentionItems(input).map(i => i.key), ["offline:front"]);
    input.attention = {disk_full_mb: 2048};
    assert.deepEqual(M.attentionItems(input).map(i => i.key), ["disk"]);
  });
});

test.describe("home tiles", () => {
  const cams = [cam("front", 9000, diskErr), cam("back", 9000, diskErr), cam("garden", 20)];
  test("Can't save does not count as online, and the sub-text says why", () => {
    const tile = M.homeTiles({cameras: cams, storage: sys(0.01, 100)}).find(t => t.key === "cameras");
    assert.equal(tile.value, "1 of 3");
    assert.equal(tile.sub, "Frames can't be saved: disk full");
    assert.equal(tile.tone, "warning");
  });
  test("precondition: offline cameras keep 'Last frame' and are not counted either", () => {
    const tile = M.homeTiles({cameras: [cam("front", 9000), cam("garden", 20)], storage: sys(40, 60)})
      .find(t => t.key === "cameras");
    assert.equal(tile.value, "1 of 2");
    assert.match(tile.sub, /^Last frame /);
  });
  test("a non-disk problem does not claim the disk is full", () => {
    const ro = {save_error: {reason: "write_failed", problem: "read_only", since: "x"}};
    const tile = M.homeTiles({cameras: [cam("front", 9000, ro)], storage: sys(40, 60)}).find(t => t.key === "cameras");
    assert.equal(tile.value, "0 of 1");
    assert.match(tile.sub, /^Last frame /);
  });
  test("the Disk tile is danger on a full disk even under the percentage line", () => {
    const tile = M.homeTiles({storage: sys(0.2, 85)}).find(t => t.key === "disk");
    assert.equal(tile.tone, "danger");
    assert.equal(M.homeTiles({storage: sys(20, 85)}).find(t => t.key === "disk").tone, "warning");
  });
  test("Captured today counts scheduled slots covered, not frame files", () => {
    // The 12-14 shape: 5,050 burst frames against 1,179 slots, 347 of them with nothing.
    const today = {expected: 1179, captured: 5050, on_schedule: 832};
    const tile = M.homeTiles({cameras: [{name: "a", latest: latest(20), today}]}).find(t => t.key === "captured");
    assert.equal(tile.value, "70.6%");
    assert.equal(tile.sub, "832 of 1,179 scheduled frames");
    assert.equal(tile.tone, "danger");
  });
  test("an answer without on_schedule falls back to the frames due", () => {
    const tile = M.homeTiles({cameras: [{name: "a", latest: latest(20),
      today: {expected: 100, captured: 250}}]}).find(t => t.key === "captured");
    assert.equal(tile.value, "100%");
  });
  test("sums over cameras", () => {
    const tile = M.homeTiles({cameras: [
      {name: "a", latest: latest(20), today: {expected: 100, captured: 100, on_schedule: 100}},
      {name: "b", latest: latest(20), today: {expected: 100, captured: 500, on_schedule: 50}}]})
      .find(t => t.key === "captured");
    assert.equal(tile.value, "75%");
  });
});

test.describe("heavy-day warning", () => {
  // 12-14 00:47: 14.8 GB free; the heavy day 12-13 added ~25 GB of snapshots + 3.9 dailies + 3 events.
  const incident = {disk_free_gb: 14.8, heavy_day: {date: "2026-12-13", gb: 31.9}};
  test("the incident numbers warn, with the day and sizes", () => {
    const w = M.heavyDayWarning(incident);
    assert.equal(w.text, "A heavy day here adds about 32 GB (Dec 13) and only 15 GB is free.");
  });
  test("a normal day with twice its size free does not", () => {
    assert.equal(M.heavyDayWarning({disk_free_gb: 12, heavy_day: {date: "2026-12-10", gb: 5.2}}), null);
    assert.equal(M.heavyDayWarning({disk_free_gb: 63.8, heavy_day: {date: "2026-12-13", gb: 31.9}}), null);
  });
  test("the boundary: free equal to the day is enough, just under warns", () => {
    assert.equal(M.heavyDayWarning({disk_free_gb: 31.9, heavy_day: {date: "2026-12-13", gb: 31.9}}), null);
    assert.ok(M.heavyDayWarning({disk_free_gb: 31.8, heavy_day: {date: "2026-12-13", gb: 31.9}}));
  });
  test("the percentage scales the line and 0 turns the check off", () => {
    assert.equal(M.heavyDayWarning(incident, {heavy_day_pct: 40}), null);       // needs 12.8 GB: 14.8 is enough
    assert.ok(M.heavyDayWarning(incident, {heavy_day_pct: 60}));                // needs 19.1 GB
    assert.equal(M.heavyDayWarning(incident, {heavy_day_pct: 0}), null);
    assert.ok(M.heavyDayWarning(incident, {heavy_day_pct: 500}));
  });
  test("small sizes keep a decimal", () => {
    const w = M.heavyDayWarning({disk_free_gb: 2.4, heavy_day: {date: "2026-12-03", gb: 6.25}});
    assert.equal(w.text, "A heavy day here adds about 6.3 GB (Dec 3) and only 2.4 GB is free.");
  });
  test("missing data is no warning", () => {
    assert.equal(M.heavyDayWarning({disk_free_gb: 1}), null);
    assert.equal(M.heavyDayWarning({disk_free_gb: 1, heavy_day: null}), null);
    assert.equal(M.heavyDayWarning({heavy_day: {date: "2026-12-13", gb: 30}}), null);
    assert.equal(M.heavyDayWarning(undefined), null);
  });
  test("a Home attention item at rank 1, warning, to the storage page", () => {
    const items = M.attentionItems({cameras: [cam("front", 20)], storage: {system: incident}});
    assert.deepEqual(items.map(i => [i.key, i.rank, i.severity, i.action]), [["heavy-day", 1, "warning", "storage"]]);
    assert.match(items[0].text, /^A heavy day here adds about 32 GB/);
  });
  test("it sits under a full disk item, never replaces it", () => {
    const items = M.attentionItems({cameras: [cam("front", 9000, diskErr)],
      storage: {system: Object.assign({disk_used_pct: 100}, incident, {disk_free_gb: 0})}});
    assert.deepEqual(items.map(i => i.key), ["disk", "heavy-day"]);
  });
});

test.describe("settings", () => {
  test("defaults, limits and keys are known to the page and fall back per key", () => {
    const d = M.attentionSettings({});
    assert.equal(d.diskFullMb, 500);
    assert.equal(d.heavyDayPct, 100);
    assert.equal(M.attentionSettings({disk_full_mb: 49}).diskFullMb, 500);
    assert.equal(M.attentionSettings({disk_full_mb: 50}).diskFullMb, 50);
    assert.equal(M.attentionSettings({disk_full_mb: 50001}).diskFullMb, 500);
    assert.equal(M.attentionSettings({heavy_day_pct: 0}).heavyDayPct, 0);
    assert.equal(M.attentionSettings({heavy_day_pct: 501}).heavyDayPct, 100);
    assert.deepEqual(M.ATTENTION_LIMITS.diskFullMb, [50, 50000]);
    assert.deepEqual(M.ATTENTION_LIMITS.heavyDayPct, [0, 500]);
  });
  test("both keys are mapped as web settings that apply now", () => {
    for (const key of ["webapp.attention_disk_full_mb", "webapp.attention_heavy_day_pct"]) {
      const entry = M.appliesFor(key);
      assert.ok(entry, key);
      assert.equal(entry.when, "now");
      assert.deepEqual(entry.by, ["web"]);
    }
  });
});

test.describe("page source", () => {
  test("the header banner uses the setting, the live flag and the heavy-day tier", () => {
    const src = APP_JS.slice(APP_JS.indexOf("async function checkStorage()"), APP_JS.indexOf("function checkForUpdate()"));
    assert.match(src, /M\.diskFull\(s, attention\)/);
    assert.ok(!/freeGB <= 0\.5/.test(src), "the hardcoded 0.5 GB line is gone");
    assert.match(src, /tier = "heavy"/);
    assert.match(src, /warning-severe/);
    assert.match(src, /data\.attention/);
    assert.ok(!src.includes("day(s)"), "plural handled");
    assert.match(src, /days === 1 \? "day" : "days"/);
    assert.ok(!src.includes("only rewritten by a completed build"), "the stale comment is gone");
  });
  test("Home re-reads storage on its 60 s poll, and a camera card passes the disk to cameraState", () => {
    const poll = APP_JS.slice(APP_JS.indexOf("function homePoll()"), APP_JS.indexOf("function homeTick()"));
    assert.match(poll, /"storage"/);
    assert.match(APP_JS, /M\.cameraState\(c\.latest, c\.today, homeAttention\(\),\s*\{full: M\.diskFull\(/);
  });
  test("the Storage tab shows the heavy day", () => {
    assert.match(APP_JS, /s\.heavy_day \? h\("div"/);
    assert.match(APP_JS, /Heaviest of the last 14 complete days/);
  });
});
