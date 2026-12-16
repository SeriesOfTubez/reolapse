// RL-42: manual events and camera pause on Home and Capture health.
// Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const ROOT = path.join(__dirname, "..", "..", "..", "..");
const read = file => fs.readFileSync(path.join(ROOT, file), "utf8");
const APP_JS = read("webapp/static/js/app.js");
const CSS = read("webapp/static/css/app.css");
const panelSource = APP_JS.slice(APP_JS.indexOf("function buildRecordPanel"), APP_JS.indexOf("const HOME_RENDER = {"));

test.describe("manual event helpers", () => {
  test("duration buttons are hidden above the configured maximum", () => {
    assert.deepEqual(M.manualDurations(240), [5, 15, 30, 60, 120]);
    assert.deepEqual(M.manualDurations(60), [5, 15, 30, 60]);
    assert.deepEqual(M.manualDurations(10), [5]);
    assert.deepEqual(M.manualDurations(undefined), [5, 15, 30, 60, 120]);
    assert.deepEqual(M.manualDurations(0), [5, 15, 30, 60, 120]);
  });

  test("the minutes field takes whole numbers from 1 to the maximum only", () => {
    assert.equal(M.parseManualMinutes("30", 240), 30);
    assert.equal(M.parseManualMinutes(" 240 ", 240), 240);
    for (const bad of ["", "0", "-5", "2.5", "1e3", "abc", "241", "99999", "<b>"]) {
      assert.equal(M.parseManualMinutes(bad, 240), null, bad);
    }
  });

  test("the status line reads On-demand · until HH:MM, from the latest end", () => {
    assert.equal(M.manualLine([]), null);
    assert.equal(M.manualLine(null), null);
    const soon = Math.floor(new Date(2026, 11, 12, 14, 5).getTime() / 1000);
    const later = Math.floor(new Date(2026, 11, 12, 14, 35).getTime() / 1000);
    assert.equal(M.manualLine([{expires: soon}, {expires: later}]), "On-demand · until 14:35");
  });

  test("an event says starting, waiting for capture, or running", () => {
    assert.equal(M.manualEventState({applied: null, state: "starting"}), "starting…");
    assert.equal(M.manualEventState({applied: null, state: "waiting"}), "waiting for capture");
    assert.equal(M.manualEventState({applied: 5, state: "active"}), "running");
    assert.equal(M.manualEventCameras({cameras: null}), "all cameras");
    assert.equal(M.manualEventCameras({cameras: ["a", "b"]}), "a, b");
  });

  test("time left never goes negative", () => {
    assert.equal(M.minutesLeft({expires: 1000 + 61}, 1000), 2);
    assert.equal(M.minutesLeft({expires: 900}, 1000), 0);
  });

  test("pause label shows the resume time, or just Paused", () => {
    const until = Math.floor(new Date(2026, 11, 12, 18, 0).getTime() / 1000);
    assert.equal(M.pauseLabel({since: 1, until}), "Paused · resumes 18:00");
    assert.equal(M.pauseLabel({since: 1, until: null}), "Paused");
    assert.equal(M.pauseLabel(undefined), null);
  });
});

test.describe("the page", () => {
  test("Home polls the control state and repaints the record panel and camera cards from it", () => {
    assert.match(APP_JS, /control: "\/api\/control"/);
    assert.match(APP_JS, /control: \["record", "cams"\]/);
    assert.match(APP_JS, /\["today", "status", "builds", "control", "storage"\]\.forEach\(homeFetch\)/);
  });

  test("the panel builds all its text through h()/textContent: no markup, no inline style", () => {
    assert.ok(panelSource.length > 500, "found the panel source");
    assert.doesNotMatch(panelSource, /innerHTML|insertAdjacentHTML|\.style\b|setAttribute\("style"|outerHTML/);
    assert.doesNotMatch(panelSource, /is-primary/);        // the page has one primary button
  });

  test("writes go through the control routes and a 401 asks for the passcode instead of failing silently", () => {
    for (const url of ["/api/control/event", "/api/control/event/stop", "/api/control/pause", "/api/control/resume"]) {
      assert.ok(APP_JS.includes(url), url);
    }
    assert.match(panelSource, /r\.status === 401\) \{ passRow\.hidden = false/);
    assert.match(panelSource, /fetch\("\/api\/auth"/);
  });

  test("Capture health has a pause toggle on today's card only", () => {
    assert.match(APP_JS, /day\.date === today\s*\?\s*\{paused: control\.paused, repaint: renderAvailability\}/);
    assert.match(APP_JS, /\/api\/control\/resume" : "\/api\/control\/pause"/);
  });

  test("camera cards say Paused · resumes, and the config page has the new group and fields", () => {
    assert.match(APP_JS, /M\.pauseLabel\(\(\(HOME\.data\.control \|\| \{\}\)\.paused \|\| \{\}\)\[c\.name\]\)/);
    for (const path_ of ["control.manual_event_default_minutes", "control.manual_event_max_minutes",
      "control.manual_event_max_active", "control.manual_event_clip", "control.pause_max_hours",
      "mqtt.commands_enabled", "mqtt.command_rate_per_minute"]) {
      assert.ok(APP_JS.includes(`"${path_}"`), path_);
      assert.ok(M.appliesFor(path_), path_ + " is in the applies map");
    }
    assert.match(APP_JS, /anything that "\s*\n?\s*\+ "can publish to your broker/);
  });

  test("the accent colour is not used by the new styles", () => {
    const block = CSS.slice(CSS.indexOf("/* On-demand event (RL-42)"));
    assert.ok(block.length > 300);
    assert.doesNotMatch(block, /--accent|var\(--primary/);
  });

  test("manual shows as 'On-demand' in filters and labels", () => {
    assert.equal(M.tagTitle("manual"), "On-demand");
    assert.equal(M.parseEventLabel("2026-12-01_manual-2").tag, "manual");
  });
});
