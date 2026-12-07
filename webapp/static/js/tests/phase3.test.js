// RL-21 Phase 3: the "when it applies" map and the save message built from it,
// toasts, the header nav, the Forecast and Storage rules, event labels, and
// source-level checks that app.js uses them (no native confirm/alert left).
// Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const APP_JS = fs.readFileSync(path.join(__dirname, "..", "app.js"), "utf8");
const INDEX = fs.readFileSync(path.join(__dirname, "..", "..", "index.html"), "utf8");

// Every config path app.js renders a control for, scraped from the source:
// the field helpers (textField(...), numberField(...), ...), cfgSet("...") and
// the slider presets. `${i}` (a camera index) becomes `*`.
function renderedPaths() {
  const found = new Set();
  const helper = /\b(?:textField|numberField|intField|selectField|labelledSelectField|checkboxField|passwordField|tagCheckGroup)\(\s*[`"]([^`"]+)[`"]/g;
  const setter = /\bcfgSet\(\s*"([^"]+)"/g;
  for (const re of [helper, setter]) {
    for (const m of APP_JS.matchAll(re)) found.add(m[1].replace(/\$\{i\}/g, "*"));
  }
  for (const presets of [M.STORM_SENSITIVITY_PRESETS, M.WIND_SENSITIVITY_PRESETS,
                         M.SNOW_SENSITIVITY_PRESETS, M.VIDEO_QUALITY_PRESETS]) {
    Object.keys(presets[0].values).forEach(p => found.add(p));
  }
  return found;
}

test.describe("applies-map (P3-4)", () => {
  test("the scrape reaches the fields (guards the tests below against an empty match)", () => {
    const paths = renderedPaths();
    assert.ok(paths.size >= 80, "scraped " + paths.size);
    for (const p of ["capture.interval_seconds", "cameras.*.host", "daily_video.max_height",
                     "webapp.port", "mqtt.tls_ca", "events.wind_gust_kmh"]) assert.ok(paths.has(p), p);
  });

  test("every field the Config page renders is in the map", () => {
    const missing = [...renderedPaths()].filter(p => M.appliesFor(p) === null);
    assert.deepEqual(missing, []);
  });

  test("the map names nothing the page does not render (except storage.root, which only restarts)", () => {
    const rendered = renderedPaths();
    // webapp.autoplay: RL-25 hid its Config checkbox; the key and its rule stay (see the RL-31 tests).
    const stale = Object.keys(M.APPLIES).filter(p => !rendered.has(p) && p !== "storage.root" && p !== "cameras.*"
      && p !== "webapp.autoplay");
    assert.deepEqual(stale, []);
  });

  test("only the five RESTART_ONLY keys are restart, with their service", () => {
    const restart = Object.entries(M.APPLIES).filter(([, e]) => e.when === "restart")
      .map(([p, e]) => [p, e.service]).sort();
    assert.deepEqual(restart, [["storage.root", "capture"], ["webapp.host", "web"], ["webapp.port", "web"],
                               ["webapp.threads", "web"], ["webapp.workers", "web"]]);
    // ...and that list is the server's: RESTART_ONLY in webapp/app.py.
    const py = fs.readFileSync(path.join(__dirname, "..", "..", "..", "app.py"), "utf8");
    const block = /RESTART_ONLY = \(([\s\S]*?\))\)/.exec(py)[1];
    const server = [...block.matchAll(/\("(\w+)", "(\w+)"\)/g)].map(m => m[1] + "." + m[2]).sort();
    assert.deepEqual(server, restart.map(r => r[0]).sort());
  });

  test("every 'next build' entry names the file:line that reads it, and the line exists", () => {
    const root = path.join(__dirname, "..", "..", "..", "..");
    const builds = Object.entries(M.APPLIES).filter(([, e]) => e.when === "build");
    assert.ok(builds.length >= 28, String(builds.length));
    for (const [p, e] of builds) {
      const m = /^([\w.]+\.py):(\d+)$/.exec(e.consumer || "");
      assert.ok(m, p + " has no consumer");
      const lines = fs.readFileSync(path.join(root, m[1]), "utf8").split("\n");
      assert.ok(Number(m[2]) <= lines.length, p + " -> " + e.consumer);
      // The cited line mentions the key's last segment (or the helper that reads it).
      const key = p.split(".").pop();
      const window = lines.slice(Math.max(0, Number(m[2]) - 6), Number(m[2]) + 2).join("\n");
      assert.ok(window.includes(key) || /ev\.get|d\[|y\[|d\.get|y\.get|cam\.get|event_|effective_tags|max_bitrate/.test(window),
                `${p} -> ${e.consumer} does not look like a read of ${key}`);
    }
  });

  test("classification: now / next build / restart for named examples", () => {
    const tagOf = p => (M.appliesFor(p) || {}).when;
    assert.equal(tagOf("capture.interval_seconds"), "now");
    assert.equal(tagOf("cameras.2.host"), "now");
    assert.equal(tagOf("cameras.0.include_events_in_daily"), "build");
    assert.equal(tagOf("storage.keep_snapshots_days"), "now");       // capture prunes snapshots
    assert.equal(tagOf("daily_video.retention_days"), "build");
    assert.equal(tagOf("mqtt.host"), "now");                         // RL-26: MQTT reconnects live
    assert.equal(tagOf("webapp.accent_color"), "now");
    assert.equal(tagOf("webapp.workers"), "restart");
    assert.equal(M.appliesFor("nope.nope"), null);
  });

  test("only 'next build' and 'restart' get a tag, and a restart names its service", () => {
    assert.equal(M.appliesTag("capture.interval_seconds"), null);
    assert.equal(M.appliesTag("webapp.accent_color"), null);
    assert.equal(M.appliesTag("daily_video.fps").text, "Next build");
    assert.equal(M.appliesTag("cameras.1.include_events_in_daily").kind, "build");
    assert.equal(M.appliesTag("webapp.port").text, "Web restart");
    assert.equal(M.appliesTag("storage.root").text, "Capture restart");
    assert.equal(M.appliesTag("not.a.field"), null);
  });

  test("fields are tagged in the page: fieldRow reads data-path, the helpers set it", () => {
    assert.match(APP_JS, /M\.appliesTag\(pathEl\.dataset\.path\)/);
    for (const fn of ["textField", "numberField", "intField", "selectField", "checkboxField",
                      "passwordField", "tagCheckGroup", "timezoneField"]) {
      const body = new RegExp(`function ${fn}\\([\\s\\S]*?\\n\\}`).exec(APP_JS);
      assert.ok(body, fn);
      assert.match(body[0], /dataset\.path = /, fn);
    }
  });
});

test.describe("classifying a save (P3-2)", () => {
  const base = () => M.migrateConfig({
    cameras: [{name: "a", host: "1.2.3.4", interval_seconds: 60}, {name: "b", host: "1.2.3.5"}],
    capture: {interval_seconds: 60}, daily_video: {fps: 30}, webapp: {accent_color: "indigo", port: 8080},
    events: {burst_tags: ["storm"]}, mqtt: {enabled: false},
  });
  const classify = edit => { const c = base(); const snap = M.snapshotConfig(c); edit(c); return M.classifyChanges(snap, c); };

  test("capture-affecting", () => {
    const r = classify(c => { c.capture.interval_seconds = 30; });
    assert.deepEqual([r.capture, r.build, r.web, r.restart], [true, false, false, []]);
  });
  test("a camera field is classified per camera, not as one blob", () => {
    assert.deepEqual(M.changedFields(M.snapshotConfig(base()), Object.assign(base(), {})), []);
    const c = base(); const snap = M.snapshotConfig(c); c.cameras[1].host = "9.9.9.9";
    assert.deepEqual(M.changedFields(snap, c), ["cameras.1.host"]);
    const d = base(); const snap2 = M.snapshotConfig(d); d.cameras[0].include_events_in_daily = true;
    const r = M.classifyChanges(snap2, d);
    assert.deepEqual([r.capture, r.build], [false, true]);
  });
  test("a camera added or removed is a live capture change", () => {
    const r = classify(c => { c.cameras.push({name: "c"}); });
    assert.equal(r.capture, true);
    assert.equal(classify(c => { c.cameras.splice(0, 1); }).capture, true);
  });
  test("build-only", () => {
    const r = classify(c => { c.daily_video.fps = 24; });
    assert.deepEqual([r.capture, r.build, r.web], [false, true, false]);
  });
  test("both", () => {
    const r = classify(c => { c.daily_video.fps = 24; c.capture.interval_seconds = 20; });
    assert.deepEqual([r.capture, r.build], [true, true]);
  });
  test("web-only (accent) needs neither a capture poll nor a build", () => {
    const r = classify(c => { c.webapp.accent_color = "blue"; });
    assert.deepEqual([r.capture, r.build, r.web], [false, false, true]);
    assert.equal(M.needsCaptureConfirm(r), false);
  });
  test("a restart-only key reports the service, not the key", () => {
    assert.deepEqual(classify(c => { c.webapp.port = 9000; }).restart, ["web"]);
  });
  test("an unmapped path counts as a live capture change (the safe reading)", () => {
    const r = classify(c => { c.something_new = {x: 1}; });
    assert.equal(r.capture, true);
  });
  test("nothing changed: nothing flagged", () => {
    const r = classify(() => {});
    assert.deepEqual([r.capture, r.build, r.web, r.restart], [false, false, false, []]);
  });
});

test.describe("save message (P3-2, P3-3)", () => {
  const ok = {done: true, ok: true, at: "19:57:42"};
  const cap = {capture: true, build: false, web: false};
  const bld = {capture: false, build: true, web: false};
  const both = {capture: true, build: true, web: false};
  const webOnly = {capture: false, build: false, web: true};

  test("capture-affecting keeps the existing wording", () => {
    assert.equal(M.savedMessage([], ok, cap).text, "Saved · capture applied it at 19:57:42");
    assert.equal(M.savedMessage([], null, cap).text, "Saved.");
  });
  test("build-only says so and never waits for capture", () => {
    assert.equal(M.savedMessage([], null, bld).text, "Saved · applies at the next build");
  });
  test("both: the capture confirmation, then the build tail", () => {
    assert.equal(M.savedMessage([], ok, both).text,
      "Saved · capture applied it at 19:57:42 · video settings apply at the next build");
    assert.equal(M.savedMessage([], null, both).text, "Saved · video settings apply at the next build");
  });
  test("web-only is just 'Saved.'", () => {
    assert.deepEqual(M.savedMessage([], null, webOnly), {cls: "ok", text: "Saved."});
  });
  test("the restart cue names the service(s)", () => {
    assert.equal(M.restartCue(["webapp.port"]), " · needs a web restart");
    assert.equal(M.restartCue(["storage.root"]), " · needs a capture restart");
    assert.equal(M.restartCue(["storage.root", "webapp.workers"]), " · needs a restart of both services");
    assert.equal(M.restartCue([]), "");
    assert.equal(M.restartCue(["not.a.key"]), "");
    assert.equal(M.savedMessage(["webapp.port"], null, webOnly).text, "Saved · needs a web restart");
    assert.equal(M.savedMessage(["storage.root"], ok, cap).text,
      "Saved · capture applied it at 19:57:42 · needs a capture restart");
    assert.equal(M.savedMessage(["webapp.port", "storage.root"], null, bld).text,
      "Saved · applies at the next build · needs a restart of both services");
  });
  test("the 20 s timeout warning stays for capture-affecting saves and carries the cues", () => {
    const late = M.savedMessage(["webapp.port"], {done: true, ok: false}, both);
    assert.equal(late.cls, "error");
    assert.match(late.text, /Is reolapse-capture running\?.*video settings apply at the next build.*needs a web restart/);
    // A build-only save is never told capture is missing.
    assert.equal(M.savedMessage([], {done: true, ok: false}, bld).cls, "ok");
  });
  test("restartServices only counts restart-only keys, once each", () => {
    assert.deepEqual(M.restartServices(["webapp.port", "webapp.host"]), ["web"]);
    assert.deepEqual(M.restartServices(["capture.interval_seconds"]), []);
  });
});

test.describe("toasts (P3-1)", () => {
  test("errors stay until closed and are announced as alerts; the rest leave after 5 s", () => {
    assert.deepEqual(M.toastPlan("error"), {autoDismissMs: null, role: "alert"});
    for (const kind of ["success", "info", "warning"]) {
      assert.deepEqual(M.toastPlan(kind), {autoDismissMs: 5000, role: "status"});
    }
  });
});

test.describe("header nav (D9, P3-6)", () => {
  test("six plain views in order, Home first; Videos is the one video view (RL-25)", () => {
    assert.deepEqual(M.NAV_ITEMS.map(i => i.label),
      ["Home", "Videos", "Forecast", "Storage", "Capture health", "Config"]);
    assert.deepEqual(M.NAV_ITEMS.filter(i => M.isVideoView(i.type)).map(i => i.type), ["videos"]);
    assert.ok(!M.isVideoView("home"));
    for (const old of ["daily", "yearly", "events"]) assert.ok(!M.isVideoView(old), old);
    assert.ok(!INDEX.includes("camera-group"), "the header camera picker is gone: the gallery has its own");
  });
  test("the page has one <nav aria-label=Main> and no leftover pills or view select", () => {
    assert.match(INDEX, /<nav class="main-nav" id="types" aria-label="Main">/);
    assert.ok(!/view-select|class="pills"|pill/.test(INDEX));
    assert.match(APP_JS, /setAttribute\("aria-current", "page"\)/);
  });
});

test.describe("no native dialogs (Phase 3 done-when)", () => {
  test("no confirm( or alert( call is left in app.js", () => {
    const calls = APP_JS.split("\n").filter(l => /(^|[^\w.])(confirm|alert)\(/.test(l.replace(/\/\/.*$/, "")));
    assert.deepEqual(calls.filter(l => !/confirmDialog\(|confirm =>|const show = confirm/.test(l)), []);
  });
  test("dialogs are the native <dialog>, built with textContent", () => {
    assert.match(INDEX, /<dialog id="dialog"/);
    const fn = /function confirmDialog\([\s\S]*?\n\}\n/.exec(APP_JS)[0];
    assert.match(fn, /showModal\(\)/);
    assert.match(fn, /textContent = opts\.title/);
    assert.ok(!/innerHTML/.test(fn));
  });
  test("the unsaved-changes guard is async and every caller awaits it", () => {
    assert.match(APP_JS, /async function confirmDiscardConfig/);
    const calls = [...APP_JS.matchAll(/^.*confirmDiscardConfig\(.*$/gm)].map(m => m[0])
      .filter(l => !/function confirmDiscardConfig/.test(l));
    assert.ok(calls.length >= 5, String(calls.length));
    for (const l of calls) assert.match(l, /await confirmDiscardConfig/, l);
  });
});

test.describe("Forecast (P3-8)", () => {
  test("the day chip says what the percentage is a chance of", () => {
    assert.equal(M.chanceLabel({probability: 60, probability_of: "rain"}), "60% chance of rain");
    assert.equal(M.chanceLabel({probability: 35}), "35% chance of precipitation");
    assert.equal(M.chanceLabel({probability: 0, probability_of: "snow"}), "0% chance of snow");
    assert.equal(M.chanceLabel({}), "");
    assert.match(APP_JS, /text: M\.chanceLabel\(ev\)/);
  });
  const day = (date, n) => ({date, events: Array.from({length: n}, () => ({kind: "storm"}))});
  test("runs of quiet days collapse into one line", () => {
    const items = M.collapseQuietDays([day("2026-12-06", 1), day("2026-12-07", 0), day("2026-12-08", 0),
                                       day("2026-12-09", 0), day("2026-12-10", 2), day("2026-12-11", 0)]);
    assert.deepEqual(items.map(i => i.type), ["day", "quiet", "day", "quiet"]);
    assert.deepEqual([items[1].from, items[1].to, items[1].count], ["2026-12-07", "2026-12-09", 3]);
    assert.equal(M.quietRunLabel(items[1]), "Nothing expected · Dec 7 – Dec 9");
    assert.equal(M.quietRunLabel(items[3]), "Nothing expected · Dec 11");
  });
  test("ten quiet days are one item; no days is no items; event days are kept whole", () => {
    const ten = Array.from({length: 10}, (_, i) => day("2026-12-" + String(6 + i).padStart(2, "0"), 0));
    const one = M.collapseQuietDays(ten);
    assert.equal(one.length, 1);
    assert.equal(M.quietRunLabel(one[0]), "Nothing expected · Dec 6 – Dec 15");
    assert.deepEqual(M.collapseQuietDays([]), []);
    const d = day("2026-12-06", 1);
    assert.equal(M.collapseQuietDays([d])[0].day, d);
  });
  test("the weather-off note is recognised so it can get a button", () => {
    assert.equal(M.isWeatherOffWarning("Weather tagging is off, so storms, wind and snow aren't forecast"), true);
    assert.equal(M.isWeatherOffWarning("Could not resolve the configured location"), false);
    assert.equal(M.isWeatherOffWarning(null), false);
    // The server's sentence is the one the page keys on.
    const py = fs.readFileSync(path.join(__dirname, "..", "..", "..", "..", "forecast.py"), "utf8");
    assert.ok(py.includes('"Weather tagging is off, so storms'));
  });
});

test.describe("Storage verdict tone", () => {
  test("a healthy runway is success, never the accent; a short one warns", () => {
    assert.equal(M.storageTone({verdict: "runway", runway_days: 400}), "success");
    assert.equal(M.storageTone({verdict: "runway", runway_days: 59}), "warning");
    assert.equal(M.storageTone({verdict: "runway", runway_days: 13}), "danger");
    assert.equal(M.storageTone({verdict: "runway"}), "success");
    assert.equal(M.storageTone({verdict: "shortage"}), "danger");
    assert.equal(M.storageTone({verdict: "excess"}), "success");
    assert.equal(M.storageTone(null), "success");
  });
});

test.describe("event labels", () => {
  test("a clip reads 'Storm · 14:32' with a time, else the date; the filename stays for the tooltip", () => {
    assert.equal(M.formatEventLabel("2026-11-18_storm_1432"), "Storm · 14:32");
    assert.equal(M.formatEventLabel("2026-12-06_storm"), "Storm · Dec 6");
    assert.equal(M.formatEventLabel("2026-12-06_full-moon"), "Full moon · Dec 6");
    assert.equal(M.formatEventLabel("2026-12-06_storm-2"), "Storm 2 · Dec 6");
    assert.equal(M.formatEventLabel("2026-12-06_wind-3_0905"), "Wind 3 · 09:05");
    assert.equal(M.formatEventLabel("not an event"), null);
    assert.equal(M.formatEventLabel(undefined), null);
    assert.match(APP_JS, /title: `\$\{item\.label\}\.mp4`/);
  });
});

// Section-level tag: one "Next build" on the heading when most fields share it,
// per-field tags only where a field differs.
test("sectionTagPlan hoists Next build when most of a section is build-only", () => {
  const paths = ["daily_video.fps", "daily_video.crf", "daily_video.preset", "storage.keep_snapshots_days"];
  for (const p of paths.slice(0, 3)) assert.equal(M.appliesTag(p).kind, "build");   // precondition
  assert.equal(M.appliesTag("storage.keep_snapshots_days"), null);                  // live: no tag of its own today
  const plan = M.sectionTagPlan(paths);
  assert.equal(plan.heading.text, "Next build");
  assert.equal(plan.fieldTag("daily_video.fps"), null);                 // said once, on the heading
  assert.equal(plan.fieldTag("storage.keep_snapshots_days").text, "Applies now");
});

test("sectionTagPlan keeps a restart tag under a hoisted heading", () => {
  const plan = M.sectionTagPlan(["daily_video.fps", "daily_video.crf", "yearly.fps", "storage.root"]);
  assert.ok(plan.heading);
  assert.equal(plan.fieldTag("storage.root").kind, "restart");
});

test("sectionTagPlan leaves mixed and small sections on per-field tags", () => {
  const mixed = M.sectionTagPlan(["daily_video.fps", "webapp.host", "webapp.port", "webapp.accent_color"]);
  assert.equal(mixed.heading, null);
  assert.equal(mixed.fieldTag("daily_video.fps").text, "Next build");
  assert.equal(mixed.fieldTag("webapp.accent_color"), null);
  const small = M.sectionTagPlan(["daily_video.fps", "daily_video.crf"]);
  assert.equal(small.heading, null);
  assert.equal(small.fieldTag("daily_video.fps").text, "Next build");
  assert.equal(M.sectionTagPlan([]).heading, null);
});

test("app.js applies the section plan after building a Config section", () => {
  assert.match(APP_JS, /replaceChildren\(CONFIG_BUILDERS\[state\.configSection\]\(\)\);\s*applySectionTags\(body\);/);
  assert.match(APP_JS, /M\.sectionTagPlan\(/);
});

// ---- RL-31: no autoplay when a video view opens --------------------------
test("RL-31: shouldAutoplay truth table", () => {
  const f = (explicit, setting) => M.shouldAutoplay({explicit, setting});
  assert.equal(f(false, false), false);   // opening a view, setting off: paused
  assert.equal(f(false, true), true);     // opening a view, setting on: plays
  assert.equal(f(true, false), true);     // a deliberate choice always plays
  assert.equal(f(true, true), true);
  assert.equal(f(undefined, undefined), false);
  assert.equal(M.shouldAutoplay(), false);
  assert.equal(M.shouldAutoplay({}), false);
  // Only a real boolean counts: a truthy string from a hand-edit does not.
  assert.equal(f(false, "true"), false);
  assert.equal(f(false, 1), false);
  assert.equal(f("yes", false), false);
});

test("RL-31 / RL-25 G12: webapp.autoplay still applies now, but Config no longer renders a control for it", () => {
  assert.equal((M.appliesFor("webapp.autoplay") || {}).when, "now");
  assert.equal(M.appliesTag("webapp.autoplay"), null);
  assert.ok(!renderedPaths().has("webapp.autoplay"), "a control still renders webapp.autoplay");
  assert.doesNotMatch(APP_JS, /checkboxField\("webapp\.autoplay"/);
  assert.doesNotMatch(APP_JS, /Autoplay videos/);
  // ...while the kept pieces are all still there.
  assert.match(APP_JS, /state\.autoplay = data\.autoplay === true/);
  assert.equal(typeof M.shouldAutoplay, "function");
});

test("RL-25 G12: the player loads metadata only until playback starts, and no card or view autoplays", () => {
  const body = APP_JS.slice(APP_JS.indexOf("function openPlayer(item, opts)"));
  const fn = body.slice(0, body.indexOf("\n}\n"));
  assert.ok(fn.length > 500, "openPlayer() not found");
  assert.match(fn, /preload: "metadata"/);
  assert.match(fn, /video\.addEventListener\("play", \(\) => \{ video\.preload = "auto"; \}, \{once: true\}\)/);
  assert.ok(!/autoplay:\s*true/.test(fn), "openPlayer() hard-codes autoplay");
  // It plays only when asked to: a card click, Home's Play link, stepping. A followed link does not.
  assert.match(fn, /if \(opts\.play\) \{\s*const started = video\.play\(\)/);
  assert.match(APP_JS, /card\.onclick = \(\) => openPlayer\(item, \{trigger: card, play: true\}\)/);
  assert.match(APP_JS, /G\.want = videos\.v \? \{key: videos\.v, play: false\} : null;/);
  assert.match(APP_JS, /G\.want = parsed\.v \? \{key: parsed\.v, play: false\} : null;/);
  assert.match(APP_JS, /\{key: \{camera, type, label\}, play: true\}/);   // Home's Play
  assert.doesNotMatch(APP_JS, /\.autoplay\s*=\s*true|autoplay: true/);
});

test("RL-25: a build-finished refresh redraws the gallery but never closes or restarts an open player", () => {
  assert.match(APP_JS, /else refresh\(\{keep: true\}\)/);
  const fn = APP_JS.slice(APP_JS.indexOf("async function renderVideos(opts)"));
  const body = fn.slice(0, fn.indexOf("\n}\n"));
  assert.ok(body.length > 300, "renderVideos() not found");
  assert.doesNotMatch(body, /closePlayer|openPlayer\(.*G\.player|PLAYER\./, "a refresh must not touch the player");
  // Only a pending link (G.want) opens a player from a render, and a refresh has none.
  assert.equal([...body.matchAll(/openPlayer\(/g)].length, 1);
  assert.match(body, /const keep = !!\(opts && opts\.keep\) && !!G\.data;/);
  // The only other place that closes the player on a refresh is leaving the view.
  const refresh = APP_JS.slice(APP_JS.indexOf("function refresh(opts)"), APP_JS.indexOf("document.getElementById(\"types\").addEventListener"));
  assert.match(refresh, /if \(!M\.isVideoView\(state\.type\)\) closePlayer\(\{fromHash: true\}\);/);
  // Only load() (the build-finished poll) and a delete's own redraw ask to keep.
  assert.equal([...APP_JS.matchAll(/keep: true/g)].length, 2);
});

test("RL-25: the player's keys (arrows, Space) live on the dialog itself, so only an open player hears them", () => {
  assert.match(APP_JS, /dlg\.addEventListener\("keydown", e => \{\s*if \(!dlg\.open/);
  assert.match(APP_JS, /e\.key === "ArrowLeft"/);
  assert.match(APP_JS, /e\.key === "ArrowRight"/);
  assert.match(APP_JS, /e\.key === " "/);
  assert.match(APP_JS, /dlg\.oncancel = e => \{ e\.preventDefault\(\); closePlayer\(\); \};/);   // Escape
  assert.equal([...APP_JS.matchAll(/ArrowLeft/g)].length, 1, "arrow keys are handled in one place only");
});

test("a successful Config save applies autoplay to this page at once, like the accent", () => {
  const i = APP_JS.indexOf('applyAccent(cfgGet("webapp.accent_color", null));');
  assert.ok(i > 0);                                           // the save-success path exists
  const after = APP_JS.slice(i, i + 400);
  assert.match(after, /state\.autoplay = cfgGet\("webapp\.autoplay", false\) === true;/);
});
