// RL-24: the Home dashboard's logic (camera state, what needs attention, the stat
// tiles, the Latest builds rows, coming up) and source-level checks that the page
// keeps its rules. Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const STATIC = path.join(__dirname, "..", "..");
const APP_JS = fs.readFileSync(path.join(STATIC, "js", "app.js"), "utf8");
const APP_CSS = fs.readFileSync(path.join(STATIC, "css", "app.css"), "utf8");

const latest = (age, over) => Object.assign(
  {frame: "2026-12-06/120000.jpg", age_seconds: age, in_window: true, interval_seconds: 60}, over);

test.describe("camera state", () => {
  test("a fresh frame in the window is online", () => {
    assert.equal(M.cameraState(latest(30), {}), "online");
    assert.equal(M.cameraState(latest(180), {}), "online");        // exactly 3 intervals is not past them
  });
  test("offline means more than three intervals with no frame, while it should be capturing", () => {
    assert.equal(M.cameraState(latest(181), {}), "offline");
    assert.equal(M.cameraState(latest(500, {interval_seconds: 300}), {}), "online");   // its own interval
    assert.equal(M.cameraState(latest(1000, {interval_seconds: 300}), {}), "offline");
  });
  test("outside its capture window a quiet camera is idle, never offline", () => {
    assert.equal(M.cameraState(latest(40000, {in_window: false}), {}), "idle");
    assert.equal(M.cameraState(latest(null, {in_window: false, frame: null}), {}), "idle");
  });
  test("no frame at all while it should be capturing is 'none', not online", () => {
    assert.equal(M.cameraState(latest(null, {frame: null}), {}), "none");
    assert.equal(M.cameraState(undefined, undefined), "none");
  });
  test("a long gap today earns the badge, a short one does not", () => {
    assert.equal(M.cameraState(latest(10), {longest_gap_seconds: 299}), "online");
    assert.equal(M.cameraState(latest(10), {longest_gap_seconds: 300}), "gap");
    // three intervals if that is longer than five minutes
    assert.equal(M.cameraState(latest(10, {interval_seconds: 300}), {longest_gap_seconds: 600}), "online");
    assert.equal(M.cameraState(latest(10, {interval_seconds: 300}), {longest_gap_seconds: 900}), "gap");
  });
  test("badge labels and tones use only neutral, success, warning and danger", () => {
    assert.deepEqual(Object.keys(M.CAMERA_STATE_LABELS).sort(), Object.keys(M.CAMERA_STATE_TONES).sort());
    for (const tone of Object.values(M.CAMERA_STATE_TONES)) {
      assert.ok(["neutral", "success", "warning", "danger"].includes(tone), tone);
    }
    assert.equal(M.CAMERA_STATE_LABELS.online, "Online");
    assert.equal(M.CAMERA_STATE_LABELS.gap, "Gap today");
    assert.equal(M.CAMERA_STATE_LABELS.offline, "Offline");
  });
});

const cam = (name, age, today, over) => ({name, latest: latest(age, over), today: today || {}});
const okStatus = {state: "idle", last: {kind: "daily", label: "2026-12-05", ok: true}};
const storage = pct => ({system: {disk_used_pct: pct, disk_free_gb: 10, disk_total_gb: 100}});

test.describe("needs attention", () => {
  test("nothing needs attention when all is well", () => {
    assert.deepEqual(M.attentionItems({
      cameras: [cam("a", 20), cam("b", 40, {longest_gap_seconds: 600})],
      storage: storage(60), buildStatus: okStatus}), []);
  });
  test("an offline camera, with how long", () => {
    const [item] = M.attentionItems({cameras: [cam("front", 900)], storage: storage(10), buildStatus: okStatus});
    assert.equal(item.severity, "danger");
    assert.equal(item.action, "cameras");
    assert.match(item.text, /^front has sent no frame for 15 min$/);
  });
  test("a camera outside its window is not offline", () => {
    assert.deepEqual(M.attentionItems({cameras: [cam("night", 30000, {}, {in_window: false})],
      storage: storage(10), buildStatus: okStatus}), []);
  });
  test("a gap of 30 minutes or more today", () => {
    const none = M.attentionItems({cameras: [cam("a", 10, {longest_gap_seconds: 1799})], buildStatus: okStatus});
    assert.deepEqual(none, []);
    const [item] = M.attentionItems({cameras: [cam("a", 10, {longest_gap_seconds: 1800})], buildStatus: okStatus});
    assert.equal(item.action, "cameras");
    assert.match(item.text, /a had a 30 min gap today/);
  });
  test("a camera that is both offline and gappy is reported once, as offline", () => {
    const items = M.attentionItems({cameras: [cam("a", 900, {longest_gap_seconds: 4000})], buildStatus: okStatus});
    assert.deepEqual(items.map(i => i.key), ["offline:a"]);
  });
  test("disk at 90% and above, not below", () => {
    assert.deepEqual(M.attentionItems({storage: storage(89.9)}), []);
    const [item] = M.attentionItems({storage: storage(90)});
    assert.equal(item.action, "storage");
    assert.equal(item.text, "The disk is 90% full");
  });
  test("a failed last build, but not while another is running or when it succeeded", () => {
    const failed = {state: "idle", last: {kind: "daily", label: "2026-12-05", ok: false}};
    const [item] = M.attentionItems({buildStatus: failed});
    assert.equal(item.action, "build-failure");
    assert.equal(item.text, "The last daily build (2026-12-05) failed");
    assert.deepEqual(M.attentionItems({buildStatus: Object.assign({}, failed, {state: "running"})}), []);
    assert.deepEqual(M.attentionItems({buildStatus: okStatus}), []);
  });
  test("worst first: offline, then disk, then build, then gaps", () => {
    const items = M.attentionItems({
      cameras: [cam("gappy", 10, {longest_gap_seconds: 4000}), cam("dead", 5000)],
      storage: storage(95),
      buildStatus: {state: "idle", last: {kind: "yearly", label: "2026", ok: false}}});
    assert.deepEqual(items.map(i => i.key), ["offline:dead", "disk", "build", "gap:gappy"]);
    assert.deepEqual(items.map(i => i.severity), ["danger", "danger", "warning", "warning"]);
  });
  test("missing inputs never throw (a panel that has not loaded yet)", () => {
    assert.deepEqual(M.attentionItems({}), []);
    assert.deepEqual(M.attentionItems(undefined), []);
    assert.deepEqual(M.attentionItems({cameras: [], storage: {}, buildStatus: {}}), []);
  });
});

test.describe("stat tiles", () => {
  const byKey = tiles => Object.fromEntries(tiles.map(t => [t.key, t]));
  test("the four tiles, in order", () => {
    assert.deepEqual(M.homeTiles({}).map(t => t.label),
      ["Cameras online", "Captured today", "Disk", "Builds, last 7 days"]);
  });
  test("a tile whose data has not arrived has a null value, not a made-up one", () => {
    for (const t of M.homeTiles({})) assert.equal(t.value, null, t.key);
  });
  test("cameras online and captured today, from the availability answer", () => {
    const t = byKey(M.homeTiles({cameras: [
      cam("a", 30, {captured: 600, expected: 600}), cam("b", 90, {captured: 570, expected: 600}),
      cam("c", 5000, {captured: 100, expected: 600})]}));
    assert.equal(t.cameras.value, "2 of 3");
    assert.equal(t.cameras.sub, "Last frame 30 s ago");
    assert.equal(t.cameras.tone, "warning");
    assert.equal(t.captured.value, "70.6%");
    assert.equal(t.captured.sub, "1,270 of 1,800 scheduled frames");
    assert.equal(t.captured.tone, "danger");
  });
  test("burst frames never push captured past expected in the tile", () => {
    const t = byKey(M.homeTiles({cameras: [
      cam("a", 30, {captured: 5833, expected: 1415}), cam("b", 30, {captured: 1400, expected: 1415})]}));
    assert.equal(t.captured.sub, "2,815 of 2,830 scheduled frames");
    assert.equal(t.captured.value, "99.5%");
  });
  test("all online is success, none online is danger", () => {
    assert.equal(byKey(M.homeTiles({cameras: [cam("a", 30)]})).cameras.tone, "success");
    assert.equal(byKey(M.homeTiles({cameras: [cam("a", 5000)]})).cameras.tone, "danger");
  });
  test("an idle camera counts as online; one with no frames at all does not", () => {
    const t = byKey(M.homeTiles({cameras: [cam("a", 9e5, {}, {in_window: false}),
                                           cam("b", null, {}, {frame: null})]}));
    assert.equal(t.cameras.value, "1 of 2");
  });
  test("captured today has no number before anything was scheduled", () => {
    const t = byKey(M.homeTiles({cameras: [cam("a", 30, {captured: 0, expected: 0})]}));
    assert.equal(t.captured.value, "—");
    assert.equal(t.captured.tone, "neutral");
  });
  test("disk tone follows the same 90% line as the banner", () => {
    const tone = pct => byKey(M.homeTiles({storage: storage(pct)})).disk.tone;
    assert.deepEqual([tone(50), tone(80), tone(89), tone(90)], ["success", "warning", "warning", "danger"]);
    assert.equal(byKey(M.homeTiles({storage: storage(42)})).disk.sub, "10 GB free of 100 GB");
    assert.equal(byKey(M.homeTiles({storage: {system: {}}})).disk.value, "—");
  });
  test("builds: ok of total, and the tone follows failures", () => {
    const b = (built, failed, builds) => byKey(M.homeTiles({builds: {built, failed, builds, recorded: true}})).builds;
    const good = {kind: "daily", label: "2026-12-05", ok: true, seconds: 600};
    assert.equal(b(7, 0, [good]).value, "7 of 7");
    assert.equal(b(7, 0, [good]).tone, "success");
    assert.equal(b(6, 1, [good]).tone, "warning");                         // a failure, but the last one was fine
    assert.equal(b(6, 1, [Object.assign({}, good, {ok: false})]).tone, "danger");
    assert.equal(b(0, 0, []).value, "—");
    assert.equal(b(0, 0, []).sub, "No builds in 7 days");
    const none = byKey(M.homeTiles({builds: {built: 0, failed: 0, builds: [], recorded: false}})).builds;
    assert.equal(none.sub, "None recorded yet");
  });
  test("bars carry a percentage, never a colour", () => {
    for (const t of M.homeTiles({cameras: [cam("a", 30, {captured: 5, expected: 10})], storage: storage(50),
                                 builds: {built: 1, failed: 1, builds: [], recorded: true}})) {
      assert.ok(t.pct == null || (t.pct >= 0 && t.pct <= 100), t.key);
      assert.ok(["neutral", "success", "warning", "danger"].includes(t.tone), t.key);
    }
  });
});

test.describe("latest builds rows", () => {
  const vid = (n, built, over) => Object.assign({camera: "front", type: "daily", label: `2026-11-${n}`,
    size_mb: 10, duration_s: 20, built_at: built}, over);
  const fail = (finished, over) => Object.assign({kind: "daily", label: "2026-12-04", cameras: ["front"],
    ok: false, seconds: 5, finished_at: finished, reason: "The build failed"}, over);
  const iso = h => new Date(Date.UTC(2026, 11, 6, h)).toISOString();

  test("the newest six videos by built time, across cameras and types", () => {
    const videos = [];
    for (let i = 0; i < 9; i++) videos.push(vid(String(10 + i), iso(i), {camera: i % 2 ? "a" : "b"}));
    const rows = M.buildRows(videos, [], 6);
    assert.equal(rows.length, 6);
    assert.deepEqual(rows.map(r => r.video.label), ["2026-11-18", "2026-11-17", "2026-11-16", "2026-11-15",
                                                    "2026-11-14", "2026-11-13"]);
  });
  test("a failed build is merged in by time when it is newer than the oldest row shown", () => {
    const videos = [vid("01", iso(1)), vid("02", iso(5)), vid("03", iso(9))];
    const local = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} `
      + `${String(d.getHours()).padStart(2, "0")}:00:00`;
    const rows = M.buildRows(videos, [fail(local(new Date(iso(7))))], 6);
    assert.deepEqual(rows.map(r => r.kind), ["video", "failed", "video", "video"]);
  });
  test("a failure older than the oldest of a full table is left out; never counted against the six", () => {
    const videos = Array.from({length: 6}, (_, i) => vid(String(10 + i), iso(10 + i)));
    const old = fail("2026-01-01 00:00:00");
    const recent = fail("2026-12-08 00:00:00");
    const rows = M.buildRows(videos, [old, recent], 6);
    assert.equal(rows.filter(r => r.kind === "video").length, 6);
    assert.deepEqual(rows.filter(r => r.kind === "failed").map(r => r.build.finished_at), ["2026-12-08 00:00:00"]);
  });
  test("successful history lines are not rows (the video is the evidence)", () => {
    const rows = M.buildRows([vid("01", iso(1))], [Object.assign(fail("2026-12-06 00:00:00"), {ok: true})], 6);
    assert.deepEqual(rows.map(r => r.kind), ["video"]);
  });
  test("videos without a readable built time are skipped, not shown as 1970", () => {
    assert.deepEqual(M.buildRows([vid("01", undefined), vid("02", "garbage")], [], 6), []);
  });
  test("time parsing and labels", () => {
    assert.ok(Number.isFinite(M.parseWhen("2026-12-06 00:12:01")));
    assert.ok(Number.isFinite(M.parseWhen("2026-12-06T00:12:01-06:00")));
    assert.ok(Number.isNaN(M.parseWhen(undefined)));
    const now = new Date(2026, 11, 6, 15, 0).getTime();
    assert.equal(M.builtLabel(new Date(2026, 11, 6, 0, 12).getTime(), now), "Today 00:12");
    assert.equal(M.builtLabel(new Date(2026, 11, 5, 0, 10).getTime(), now), "Yesterday 00:10");
    assert.equal(M.builtLabel(new Date(2026, 10, 28, 9, 5).getTime(), now), "Nov 28 09:05");
    assert.equal(M.builtLabel(NaN, now), "—");
  });
  test("length and age labels", () => {
    assert.equal(M.lengthLabel(12.4), "12 s");
    assert.equal(M.lengthLabel(300), "5 min");
    assert.equal(M.lengthLabel(7200), "2.0 h");
    assert.equal(M.lengthLabel(null), "—");
    assert.equal(M.ageLabel(5), "5 s ago");
    assert.equal(M.ageLabel(300), "5 min ago");
    assert.equal(M.ageLabel(7200), "2 h ago");
    assert.equal(M.ageLabel(3 * 86400), "3 d ago");
    assert.equal(M.ageLabel(null), "");
  });
});

test.describe("coming up and storage", () => {
  test("the next four days with something expected", () => {
    const day = (n, events) => ({date: `2026-12-${String(n).padStart(2, "0")}`, lead_days: n, events});
    const days = [day(6, []), day(7, [{kind: "storm"}]), day(8, []), day(9, [{kind: "snow"}]),
                  day(10, [{kind: "full-moon"}]), day(11, [{kind: "wind"}]), day(12, [{kind: "storm"}])];
    assert.deepEqual(M.noteworthyDays(days, 4).map(d => d.date),
      ["2026-12-07", "2026-12-09", "2026-12-10", "2026-12-11"]);
    assert.deepEqual(M.noteworthyDays([day(6, [])], 4), []);
    assert.deepEqual(M.noteworthyDays(undefined, 4), []);
  });
  test("next daily build: the clock, or when the night ends, or nothing when unknown", () => {
    assert.equal(M.nextBuildLabel({daily_build_at: "00:10", cameras: 2, night_cameras: 0}), "00:10");
    assert.equal(M.nextBuildLabel({daily_build_at: "00:10", cameras: 2, night_cameras: 2}), "when the night ends");
    assert.match(M.nextBuildLabel({daily_build_at: "00:10", cameras: 2, night_cameras: 1}), /^00:10 \(night cameras/);
    assert.equal(M.nextBuildLabel(null), null);
    assert.equal(M.nextBuildLabel({cameras: 1, night_cameras: 0}), null);
  });
  test("storage bar: four parts, shares of their sum", () => {
    const segs = M.storageSegments({daily_video_gb_total: 6, yearly_frames_gb: 2, snapshots_gb: 1, events_gb_total: 1});
    assert.deepEqual(segs.map(s => s.key), ["daily", "yearly", "snapshots", "events"]);
    assert.deepEqual(segs.map(s => s.pct), [60, 20, 10, 10]);
    assert.equal(segs.reduce((t, s) => t + s.pct, 0), 100);
    assert.deepEqual(M.storageSegments({}).map(s => s.pct), [0, 0, 0, 0]);
  });
  test("day-strip levels use the Capture health cut-offs", () => {
    assert.deepEqual([null, 0, 79.9, 80, 97.9, 98, 100].map(M.dayLevel),
      ["none", "bad", "bad", "warn", "warn", "ok", "ok"]);
  });
});

test.describe("the page keeps its rules", () => {
  const homeCss = APP_CSS.slice(APP_CSS.indexOf("/* ------------------------------------------------------------------ home */"));
  test("the Home block of the stylesheet exists and never uses the accent", () => {
    assert.ok(homeCss.length > 500);
    assert.ok(!/var\(--accent|--bulma-primary|--bulma-link/.test(homeCss.split("/* ---")[0]));
    assert.ok(!/var\(--accent/.test(homeCss));
  });
  const home = APP_JS.slice(APP_JS.indexOf("// Home (RL-24)"), APP_JS.indexOf("// Poll for video-build activity"))
    .split("\n").map(l => l.replace(/^\s*\/\/.*$/, "")).join("\n");     // code only, no comments
  test("Home code is found, and writes no markup", () => {
    assert.ok(home.length > 3000);
    assert.ok(!/insertAdjacentHTML|outerHTML/.test(home));
    const writes = [...home.matchAll(/innerHTML\s*(\+?=)\s*(.*)/g)].map(m => m[1] + m[2].trim());
    assert.deepEqual(writes, ['="";'], "only the static clear of the sidebar");
  });
  test("every panel has its own placeholder and error line, and there is no page-wide spinner", () => {
    for (const panel of ["banner", "tiles", "cams", "builds", "coming", "storage"]) {
      assert.match(home, new RegExp(`\\b${panel}\\(\\) \\{`), panel);
    }
    assert.match(home, /function homeError\(/);
    assert.match(home, /text: "Retry"/);
    assert.ok(!/Loading home|spinner/i.test(home));
  });
  test("polling is every 60 s, only while the tab is visible", () => {
    assert.equal(M.HOME_POLL_MS, 60000);
    assert.match(home, /visibilityState === "visible"/);
    assert.match(home, /setInterval\(homeTick, M\.HOME_POLL_MS\)/);
    assert.match(home, /\["today", "status", "builds", "control", "storage"\]\.forEach\(homeFetch\)/);   // the cheap ones (RL-42 adds control; RL-56 storage, whose disk numbers are live)
  });
  test("thumbnails are cache-busted by the frame name only", () => {
    assert.match(home, /latest\.jpg\?w=480&f=\$\{encodeURIComponent\(frame\)\}/);
    assert.match(home, /frame !== card\.frame/);
  });
  test("Home is reached at / and from the brand; the Config hash still works", () => {
    assert.match(APP_JS, /type: "home"/);
    assert.match(APP_JS, /state\.type = "config"; state\.configSection = section;/);
    assert.deepEqual(M.NAV_ITEMS[0], {type: "home", label: "Home"});
  });
  test("failure details from Home are read-only", () => {
    assert.equal((home.match(/readOnly: true/g) || []).length, 3,
      "the banner, the Latest builds table and the Build nights chip all open it read-only");
    assert.match(APP_JS, /const rebuildable = !readOnly &&/);
  });
});
