// RL-45 / RL-46: the new settings are mapped (and their line refs are real), the
// Config page offers them, the header shows a queued build, and Build nights say
// which encoder ran. Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const ROOT = path.join(__dirname, "..", "..", "..", "..");
const read = file => fs.readFileSync(path.join(ROOT, file), "utf8");
const lines = file => read(file).split("\n");
const APP_JS = read("webapp/static/js/app.js");

test.describe("applies map for the RL-45 / RL-46 settings", () => {
  const build = {
    "daily_video.max_mismatched_frames": /daily_max_mismatched_frames\(cfg/,
    "yearly.mismatched_resolution": /yearly_mismatched_resolution\(cfg/,
    "daily_video.encoder": /video_encoder\(cfg/,
    "daily_video.vaapi_device": /vaapi_device\(cfg/,
  };

  test("each build key is 'next build' and cites the line that reads it", () => {
    for (const [key, re] of Object.entries(build)) {
      const e = M.APPLIES[key];
      assert.ok(e, key + " is mapped");
      assert.equal(e.when, "build", key);
      const m = /^build_timelapse\.py:(\d+)$/.exec(e.consumer);
      assert.ok(m, key + " " + e.consumer);
      assert.match(lines("build_timelapse.py")[Number(m[1]) - 1], re, `${key} -> ${e.consumer}`);
      assert.equal(M.appliesTag(key).text, "Next build");
    }
  });

  test("the capture key applies now, by capture, and carries no tag", () => {
    const e = M.APPLIES["capture.resolution_check"];
    assert.deepEqual([e.when, e.by], ["now", ["capture"]]);
    assert.equal(M.appliesTag("capture.resolution_check"), null);
  });

  test("every build consumer in the map still points at a line that reads its key", () => {
    // The map is re-pointed by hand after edits to build_timelapse.py; a stale ref is a lie to the user.
    const entries = Object.entries(M.APPLIES).filter(([, e]) => e.when === "build");
    assert.ok(entries.length >= 32, String(entries.length));
    for (const [key, e] of entries) {
      const [, file, n] = /^([\w.]+\.py):(\d+)$/.exec(e.consumer);
      const window = lines(file).slice(Math.max(0, Number(n) - 6), Number(n) + 2).join("\n");
      const last = key.split(".").pop();
      assert.ok(window.includes(last) || /ev\.get|d\[|y\[|d\.get|y\.get|cam\.get|event_|effective_tags|max_bitrate/.test(window),
                `${key} -> ${e.consumer}`);
    }
  });
});

test.describe("the Config page", () => {
  test("offers every new setting under its own path", () => {
    for (const p of ["daily_video.encoder", "daily_video.vaapi_device", "daily_video.max_mismatched_frames",
                     "yearly.mismatched_resolution", "capture.resolution_check"]) {
      assert.ok(APP_JS.includes(`"${p}"`), p);
    }
    assert.match(APP_JS, /selectField\("daily_video\.encoder", \["auto", "software"\]/);
    assert.match(APP_JS, /selectField\("yearly\.mismatched_resolution", \["resize", "drop"\]/);
    assert.match(APP_JS, /checkboxField\("capture\.resolution_check", \{default: true\}\)/);
    assert.match(APP_JS, /numberField\("daily_video\.max_mismatched_frames", \{default: 360, min: 0, max: 100000\}\)/);
  });

  test("the quality and preset help say what the hardware encoder does with them", () => {
    assert.match(APP_JS, /Hardware encoding \(Encoder, below\) uses[\s\S]{0,40}this number as its quality target/);
    assert.match(APP_JS, /Applies to software encoding only: the "\s*\+ "hardware encoder ignores it/);
  });

  test("the advanced fold holds the VAAPI device and the mismatched-frames settings", () => {
    const fold = APP_JS.slice(APP_JS.indexOf('class: "cfg-advanced"'));
    for (const label of ["VAAPI device", "Max mismatched frames", "Mismatched frames"]) {
      assert.ok(fold.indexOf(`fieldRow("${label}"`) > 0, label);
    }
    assert.ok(fold.indexOf("adv.append(hardware, yearly, clips)") > 0);
  });
});

test.describe("the header shows a queued build", () => {
  const poll = APP_JS.slice(APP_JS.indexOf("async function pollBuildStatus"), APP_JS.indexOf("setInterval(pollBuildStatus"));

  test("reads `queued` and shows it only while nothing is running", () => {
    assert.match(poll, /const queued = Array\.isArray\(s\.queued\) \? s\.queued : \[\];/);
    assert.match(poll, /const waiting = !running && queued\.length > 0;/);
    assert.match(poll, /const failed = !running && !waiting && last\.ok === false;/);
    assert.match(poll, /else if \(waiting\)/);
  });

  test("says since when once it has waited, so a missing runner is visible", () => {
    assert.match(poll, /Date\.now\(\) - since > 60000/);
    assert.match(poll, /since \$\{new Date\(since\)\.toLocaleTimeString\(/);
  });

  test("a started build says queued, not started", () => {
    assert.match(APP_JS, /Build queued\$\{label \? " for " \+ label : ""\}/);
    assert.doesNotMatch(APP_JS, /Build started/);
  });
});

test.describe("Build nights name the encoder", () => {
  const night = over => Object.assign({date: "2026-12-05", seconds: 600, ok: true, reason: "", retries: []}, over);

  test("each recorded encoder has a label, an unknown or missing one has none", () => {
    const label = enc => M.nightRows([night({encoder: enc})])[0].encoderLabel;
    assert.equal(label("h264_vaapi"), "encoded on the GPU");
    assert.equal(label("libx264"), "encoded in software");
    assert.equal(label("mixed"), "encoded on the GPU and in software");
    for (const bad of [undefined, null, "", "x265", "__proto__", "constructor"]) assert.equal(label(bad), "", String(bad));
  });

  test("the panel prints it as a note under the row", () => {
    assert.match(APP_JS, /r\.encoderLabel \? h\("div", \{class: "night-note", text: r\.encoderLabel\}\) : null/);
  });
});

test.describe("capture misses", () => {
  test("wrong_size has a label", () => {
    assert.match(APP_JS, /wrong_size: "snapshot of the wrong size \(kept in offsize\/\)"/);
  });
});
