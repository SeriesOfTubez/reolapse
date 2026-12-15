// RL-50: on-demand events: the tag choice, the "On-demand" label, the Config toggle.
// Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const ROOT = path.join(__dirname, "..", "..", "..", "..");
const APP_JS = fs.readFileSync(path.join(ROOT, "webapp/static/js/app.js"), "utf8");

test.describe("on-demand event tag", () => {
  test("the tag dropdown is built from what the server allows, manual first", () => {
    assert.deepEqual(M.eventTagOptions(["manual", "storm", "snow"]),
      [{value: "manual", label: "On-demand"}, {value: "storm", label: "Storm"}, {value: "snow", label: "Snow"}]);
    // a server that sends nothing still offers the default; the client adds no tag of its own
    assert.deepEqual(M.eventTagOptions(undefined), [{value: "manual", label: "On-demand"}]);
    assert.deepEqual(M.eventTagOptions(["manual"]).map(o => o.value), ["manual"]);
  });

  test("manual shows as On-demand wherever a tag label is built; other tags are unchanged", () => {
    assert.equal(M.tagTitle("manual"), "On-demand");
    assert.equal(M.tagTitle("storm"), "Storm");
    assert.equal(M.tagTitle("full-moon"), "Full moon");
    assert.equal(M.tagTitle("toString"), "ToString");     // not an inherited property of the label table
  });

  test("the panel sends the chosen tag and builds the select from event_tags", () => {
    const src = APP_JS.slice(APP_JS.indexOf("function buildRecordPanel"), APP_JS.indexOf("const HOME_RENDER = {"));
    assert.match(src, /tag: tagSel\.value \|\| "manual"/);
    assert.match(src, /M\.eventTagOptions\(ctl\.event_tags\)/);
    assert.match(APP_JS, /homePanel\("home-record", "On-demand event"\)/);
    assert.match(APP_JS, /groupBox\("On-demand events & pause"/);
    assert.ok(APP_JS.includes('"control.manual_event_overrides_opt_out"'));
    assert.ok(M.appliesFor("control.manual_event_overrides_opt_out"));
  });

  test("the message after a start says what was left out", () => {
    assert.equal(M.eventStartedMessage({clamped: false, skipped: [], busy: {}}, 240), "Event started.");
    assert.equal(M.eventStartedMessage({clamped: true}, 60), "Event started (shortened to the 60-minute limit).");
    assert.match(M.eventStartedMessage({skipped: ["hall"], busy: {garden: "storm"}}, 240),
      /Left out \(events off\): hall\..*Left out \(already in an event\): garden\./);
  });
});
