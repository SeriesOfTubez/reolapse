// RL-21 Phase 2: the Config page's pure rules (section list and hash routing,
// dependent-field visibility, hint splitting, the unsaved-change count) and a
// few source-level checks that app.js uses them consistently.
// Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const APP_JS = fs.readFileSync(path.join(__dirname, "..", "app.js"), "utf8");

// The nine sections of D6, in menu order, with the wiki page each links to (Phase 2 spec).
const SPEC_SECTIONS = [
  ["capture", "Capture", "Configuration-Reference"],
  ["weather", "Location & weather", "Weather-and-Storm-Detection"],
  ["video", "Video", "Storage-and-Performance"],
  ["yearly", "Yearly video", "Storage-and-Performance"],
  ["events", "Event clips", "Storage-and-Performance"],
  ["storage", "Storage & retention", "Storage-and-Performance"],
  ["cameras", "Cameras", "PTZ-and-Night-Capture"],
  ["homeassistant", "Home Assistant", "Home-Assistant"],
  ["web", "Web UI & access", "Security"],
];

test.describe("config sections", () => {
  test("nine sections, in the D6 order, each with its wiki page", () => {
    assert.deepEqual(M.CONFIG_SECTIONS.map(s => [s.id, s.title, s.docs]), SPEC_SECTIONS);
    for (const [id, , page] of SPEC_SECTIONS) {
      assert.equal(M.docsUrl(id), "https://github.com/SeriesOfTubez/reolapse/wiki/" + page);
    }
    assert.equal(M.docsUrl("nope"), null);
    assert.equal(new Set(M.CONFIG_SECTIONS.map(s => s.id)).size, 9);
  });

  test("every section has a builder and a builder function in app.js", () => {
    const table = /const CONFIG_BUILDERS = \{([\s\S]*?)\n\};/.exec(APP_JS);
    assert.ok(table, "CONFIG_BUILDERS table not found");
    const entries = [...table[1].matchAll(/^\s*(\w+): \(\) => (\w+)\(\)/gm)];
    assert.equal(entries.length, SPEC_SECTIONS.length);        // the scrape reached every entry
    assert.deepEqual(entries.map(e => e[1]), M.CONFIG_SECTIONS.map(s => s.id));
    // Each id is wired to its own builder, not just to some builder.
    const OWN = {capture: "buildCaptureSection", weather: "buildWeatherSection", video: "buildVideoSection",
                 yearly: "buildYearlySection", events: "buildEventsSection", storage: "buildStorageSection",
                 cameras: "buildCamerasSection", homeassistant: "buildHomeAssistantSection", web: "buildWebSection"};
    for (const [, id, fn] of entries) {
      assert.equal(fn, OWN[id], id);
      assert.match(APP_JS, new RegExp(`^function ${fn}\\(\\)`, "m"), fn);
    }
    assert.equal(new Set(entries.map(e => e[2])).size, 9);
  });
});

test.describe("section hash routing", () => {
  test("a Config hash names its section; the hash for a section round-trips", () => {
    for (const [id] of SPEC_SECTIONS) {
      assert.equal(M.hashForSection(id), "#config/" + id);
      assert.equal(M.sectionFromHash("#config/" + id), id);
      assert.equal(M.sectionFromHash(M.hashForSection(id)), id);
    }
  });

  test("#config, #config/ and an unknown section land on the first section", () => {
    for (const h of ["#config", "#config/", "#config/bogus", "#config/Capture", "#config/capture/x/y"]) {
      const got = M.sectionFromHash(h);
      if (h === "#config/capture/x/y") assert.equal(got, null, h);   // not a Config hash we mint
      else assert.equal(got, "capture", h);
    }
    assert.equal(M.hashForSection("bogus"), "#config/capture");
    assert.equal(M.hashForSection(undefined), "#config/capture");
  });

  test("anything that is not a Config hash is null, so Back out of Config is detected", () => {
    for (const h of ["", "#", "#daily", "#configure", "#configx/video", "config/video", null, undefined, 5]) {
      assert.equal(M.sectionFromHash(h), null, String(h));
    }
  });

  test("isSectionId only accepts the nine ids", () => {
    assert.equal(M.isSectionId("web"), true);
    for (const x of ["", "Web", "toString", "__proto__", null, undefined, 3]) assert.equal(M.isSectionId(x), false);
  });
});

test.describe("dependent fields (hidden, not explained)", () => {
  const cfg = (patch) => {
    const c = {capture: {daylight_window: {}}, events: {}, mqtt: {}, cameras: [{}, {}]};
    for (const [p, v] of Object.entries(patch || {})) M.cfgSet(c, p, v);
    return c;
  };

  test("daylight window: mode and buffer when on, start/end time when off", () => {
    assert.equal(M.ruleVisible(cfg(), "daylight"), false);
    assert.equal(M.ruleVisible(cfg(), "fixedWindow"), true);
    const on = cfg({"capture.daylight_window.enabled": true});
    assert.equal(M.ruleVisible(on, "daylight"), true);
    assert.equal(M.ruleVisible(on, "fixedWindow"), false);
    assert.equal(M.ruleVisible({}, "daylight"), false);          // no capture block at all
    assert.equal(M.ruleVisible({}, "fixedWindow"), true);
  });

  test("weather tagging off hides what only it uses; on shows it", () => {
    assert.equal(M.ruleVisible(cfg(), "weather"), false);
    assert.equal(M.ruleVisible(cfg({"events.weather_enabled": false}), "weather"), false);
    assert.equal(M.ruleVisible(cfg({"events.weather_enabled": true}), "weather"), true);
    // Moon and season tagging do not need the weather switch.
    assert.equal(M.ruleVisible(cfg({"events.lunar_enabled": true, "events.season_enabled": true}), "weather"), false);
  });

  test("MQTT fields need the switch; the CA path needs the switch AND TLS", () => {
    assert.equal(M.ruleVisible(cfg(), "mqtt"), false);
    assert.equal(M.ruleVisible(cfg({"mqtt.enabled": true}), "mqtt"), true);
    assert.equal(M.ruleVisible(cfg({"mqtt.enabled": true}), "mqttTls"), false);
    assert.equal(M.ruleVisible(cfg({"mqtt.enabled": true, "mqtt.tls": true}), "mqttTls"), true);
    // TLS left on in the file while MQTT is off: still hidden.
    assert.equal(M.ruleVisible(cfg({"mqtt.enabled": false, "mqtt.tls": true}), "mqttTls"), false);
    assert.equal(M.ruleVisible(cfg({"mqtt.tls": true}), "mqttTls"), false);
  });

  test("a camera follows the global daylight window until it pins its own", () => {
    const g = cfg({"capture.daylight_window.enabled": true});
    assert.equal(M.ruleVisible(g, "cam:0:window"), true);              // follows global: on
    M.cfgSet(g, "cameras.1.daylight_window.enabled", false);
    assert.equal(M.ruleVisible(g, "cam:1:window"), false);             // pinned off
    assert.equal(M.ruleVisible(g, "cam:0:window"), true);              // the other camera unaffected
    assert.equal(M.ruleVisible(cfg(), "cam:0:window"), false);
    const pinnedOn = cfg();
    M.cfgSet(pinnedOn, "cameras.0.daylight_window.enabled", true);
    assert.equal(M.ruleVisible(pinnedOn, "cam:0:window"), true);
  });

  test("a camera's 'include events in daily' needs events_enabled (default on)", () => {
    assert.equal(M.ruleVisible(cfg(), "cam:0:events"), true);
    const c = cfg();
    M.cfgSet(c, "cameras.1.events_enabled", false);
    assert.equal(M.ruleVisible(c, "cam:1:events"), false);
    assert.equal(M.ruleVisible(c, "cam:0:events"), true);
  });

  test("hiding a field changes nothing in the config: values survive a toggle round trip", () => {
    const c = cfg({"events.weather_enabled": true, "events.poll_minutes": 7, "events.burst_tags": ["storm", "wind"],
                   "events.wind_gust_kmh": 45, "mqtt.enabled": true, "mqtt.tls_ca": "/etc/ssl/ca.pem", "mqtt.tls": true});
    const snap = M.snapshotConfig(c);
    M.cfgSet(c, "events.weather_enabled", false);
    M.cfgSet(c, "mqtt.enabled", false);
    assert.deepEqual(M.changedPaths(snap, c).sort(), ["events.weather_enabled", "mqtt.enabled"]);
    assert.equal(M.cfgGet(c, "events.poll_minutes"), 7);
    assert.equal(M.cfgGet(c, "mqtt.tls_ca"), "/etc/ssl/ca.pem");
    M.cfgSet(c, "events.weather_enabled", true);
    M.cfgSet(c, "mqtt.enabled", true);
    assert.equal(M.isDirty(snap, c), false);
  });

  test("an unknown rule never hides anything, and knownRule says which are real", () => {
    assert.equal(M.ruleVisible(cfg(), "nonsense"), true);
    for (const r of ["daylight", "fixedWindow", "weather", "mqtt", "mqttTls", "cam:0:window", "cam:12:events"]) {
      assert.equal(M.knownRule(r), true, r);
    }
    for (const r of ["nonsense", "cam:x:window", "cam:0:other", "toString", "__proto__", ""]) {
      assert.equal(M.knownRule(r), false, r);
    }
  });

  // app.js tags rows with dep("<rule>", el). A typo there would silently never hide.
  const DEPS = [...APP_JS.matchAll(/\bdep\(\s*("[^"]*"|`[^`]*`)\s*,/g)].map(m => m[1].slice(1, -1));

  test("every dep() in app.js names a rule model.js knows (and the scrape found them)", () => {
    assert.ok(DEPS.length >= 20, `only ${DEPS.length} dep() calls found`);
    // The scrape reached every call: as many rule strings as `dep(` call sites.
    const calls = (APP_JS.match(/(?<![\w.])dep\(/g) || []).length - 1;     // minus the definition
    assert.equal(DEPS.length, calls);
    for (const rule of DEPS) {
      assert.equal(M.knownRule(rule.replace(/\$\{i\}/g, "0")), true, rule);
    }
  });

  test("each rule is used somewhere, and the weather rule gates the poll, burst, storm, wind and snow controls", () => {
    for (const rule of ["daylight", "fixedWindow", "weather", "mqtt", "mqttTls", "cam:${i}:window", "cam:${i}:events"]) {
      assert.ok(DEPS.includes(rule), "no dep() uses " + rule);
    }
    const start = APP_JS.indexOf("function buildWeatherSection()");
    const end = APP_JS.indexOf("function buildVideoSection()");
    assert.ok(start > 0 && end > start);
    const weather = APP_JS.slice(start, end);
    // Wrapped: poll, burst interval, burst tags, the sliders note, storm, wind, snow.
    for (const wrapped of ['dep("weather", fieldRow("Poll interval (minutes)"',
                           'dep("weather", fieldRow("Burst interval (seconds)"',
                           'dep("weather", fieldRow("Burst tags"',
                           'dep("weather", explain("The sliders below',
                           'dep("weather", tuning)',
                           'dep("weather", sensitivityGroup({',
                           'dep("weather", snowGroup)']) {
      assert.ok(weather.includes(wrapped), wrapped);
    }
    // The wind group really is the wind one, and the wrapper count is exactly those seven.
    assert.match(weather, /dep\("weather", sensitivityGroup\(\{\s*title: "Wind detection tuning"/);
    assert.equal((weather.match(/dep\("weather",/g) || []).length, 7);
    // Not wrapped: location, the three tagging switches, the forecast fields.
    for (const stays of ['fieldRow("Location"', 'fieldRow("ZIP code"', 'fieldRow("Storm/snow/rain tagging"',
                         'fieldRow("Moon event tagging"', 'fieldRow("Season tagging"',
                         'fieldRow("Days ahead"', 'fieldRow("Minimum snow (cm)"']) {
      assert.ok(weather.includes(stays), "precondition: " + stays);
      assert.ok(!weather.includes('dep("weather", ' + stays), stays);
    }
  });
});

test.describe("hint summary and fold", () => {
  const rejoin = ({summary, more}) => summary + (more ? " " + more : "");
  const squash = s => s.replace(/\s+/g, " ").trim();

  test("the first sentence is the summary, the rest is the fold", () => {
    assert.deepEqual(M.splitHint("How often. It is the biggest lever. Minimum 10s."),
      {summary: "How often.", more: "It is the biggest lever. Minimum 10s."});
    assert.deepEqual(M.splitHint("One sentence only."), {summary: "One sentence only.", more: ""});
    assert.deepEqual(M.splitHint("No full stop at all"), {summary: "No full stop at all", more: ""});
    assert.deepEqual(M.splitHint("Really? Yes! Fine."), {summary: "Really?", more: "Yes! Fine."});
  });

  test("a sentence can start with a digit, a quote, a bracket or a backtick", () => {
    assert.equal(M.splitHint("Keeps files. 0 keeps all of them.").more, "0 keeps all of them.");
    assert.equal(M.splitHint('Keeps files. "day" is the default.').more, '"day" is the default.');
    assert.equal(M.splitHint("Keeps files. (Not snapshots.)").more, "(Not snapshots.)");
    assert.equal(M.splitHint("Keeps files. `wind` is new.").more, "`wind` is new.");
  });

  test("abbreviations, decimals, paths and versions do not end a sentence", () => {
    const keep = [
      'Fixed start time, e.g. "05:30". Empty means all day.',
      "Pick a value, i.e. 10s, that divides evenly. Then save.",
      "Rain above 0.1 mm counts. It is a presence test.",
      "Uses data/snapshots/<name>/... for files. Letters only.",
      "Needs Python 3.10 or newer. Older fails.",
    ];
    assert.equal(M.splitHint(keep[0]).summary, 'Fixed start time, e.g. "05:30".');
    assert.equal(M.splitHint(keep[1]).summary, "Pick a value, i.e. 10s, that divides evenly.");
    assert.equal(M.splitHint(keep[2]).summary, "Rain above 0.1 mm counts.");
    assert.equal(M.splitHint(keep[3]).summary, "Uses data/snapshots/<name>/... for files.");
    assert.equal(M.splitHint(keep[4]).summary, "Needs Python 3.10 or newer.");
  });

  test("a long first sentence ends at its first spaced em dash, and the dash opens the fold", () => {
    const long = "Capture interval used instead of the normal one while any tag below is active — pick a value "
      + "that evenly divides the normal interval so timing stays predictable, e.g. 10s bursts within a 60s one.";
    assert.ok(long.indexOf(" — ") >= 40 && long.indexOf(" — ") <= 140);
    const {summary, more} = M.splitHint(long);
    assert.equal(summary, "Capture interval used instead of the normal one while any tag below is active");
    assert.ok(more.startsWith("— pick a value"));
    // A short sentence with a dash is left whole; so is a long one whose first dash is too late.
    assert.equal(M.splitHint("Short — and sweet. More.").summary, "Short — and sweet.");
    const late = "x".repeat(150) + " — tail. More.";
    assert.equal(M.splitHint(late).summary, "x".repeat(150) + " — tail.");
  });

  test("nothing is dropped: summary + fold is always the original, whitespace aside", () => {
    const samples = [
      "", "   ", "A.", "A. B.", "A.  B.\n C.", "e.g. A. B", "Many. Sentences. Here. Too.",
      "Long " + "word ".repeat(40) + "— dash " + "more ".repeat(20) + ". After.",
      "Trailing space. ", "Ends with quote \"x.\" Next.", "Ünïcode. Ok.",
    ];
    for (const s of samples) {
      const out = M.splitHint(s);
      assert.equal(rejoin(out), squash(s), JSON.stringify(s));
      assert.ok(out.summary.length > 0 || squash(s) === "", JSON.stringify(s));
    }
    assert.deepEqual(M.splitHint(null), {summary: "", more: ""});
    assert.deepEqual(M.splitHint(undefined), {summary: "", more: ""});
  });
});

test.describe("unsaved-change count", () => {
  const base = () => ({capture: {interval_seconds: 60}, events: {burst_tags: ["storm"]}, webapp: {port: 8080}});

  test("0 when nothing changed or there is no snapshot; one per changed leaf otherwise", () => {
    const c = base();
    const snap = M.snapshotConfig(c);
    assert.equal(M.dirtyCount(snap, c), 0);
    assert.equal(M.dirtyCount(null, c), 0);
    M.cfgSet(c, "capture.interval_seconds", 30);
    assert.equal(M.dirtyCount(snap, c), 1);
    M.cfgSet(c, "webapp.port", 9090);
    M.cfgSet(c, "events.burst_tags", ["storm", "wind"]);      // an array counts once
    assert.equal(M.dirtyCount(snap, c), 3);
    M.cfgSet(c, "capture.interval_seconds", 60);
    assert.equal(M.dirtyCount(snap, c), 2);
  });

  test("never 0 while the config differs at all (a key deleted and put back reorders the JSON)", () => {
    const c = base();
    const snap = M.snapshotConfig(c);
    M.cfgDelete(c, "capture.interval_seconds");
    M.cfgSet(c, "capture.interval_seconds", 60);
    M.cfgSet(c, "capture.timeout", 1);
    M.cfgDelete(c, "capture.timeout");
    assert.equal(M.changedPaths(snap, c).length, 0);
    assert.equal(M.isDirty(snap, c), false);                  // same key order here: clean
    M.cfgDelete(c, "capture");
    M.cfgSet(c, "capture", {interval_seconds: 60});
    M.cfgDelete(c, "webapp");
    M.cfgSet(c, "webapp", {port: 8080});                      // webapp now before... order differs from snapshot
    const reordered = JSON.stringify(c) !== snap;
    assert.equal(reordered, true, "precondition: the JSON text really differs");
    assert.equal(M.changedPaths(snap, c).length, 0, "precondition: but no leaf differs");
    assert.equal(M.dirtyCount(snap, c), 1);
  });

  test("the footer text is singular for one, plural for more, empty for none", () => {
    assert.equal(M.dirtyLabel(0), "");
    assert.equal(M.dirtyLabel(1), "1 unsaved change");
    assert.equal(M.dirtyLabel(2), "2 unsaved changes");
    assert.equal(M.dirtyLabel(12), "12 unsaved changes");
  });
});
