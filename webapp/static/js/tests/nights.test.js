// RL-36: the Home "Build nights" rows and source-level checks that the panel keeps the
// page's rules (CSP, accent, two-column levelling). Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const STATIC = path.join(__dirname, "..", "..");
const APP_JS = fs.readFileSync(path.join(STATIC, "js", "app.js"), "utf8");
const APP_CSS = fs.readFileSync(path.join(STATIC, "css", "app.css"), "utf8");

const night = (date, seconds, over) => Object.assign(
  {date, seconds, ok: true, reason: "", retries: []}, over);
const days = n => Array.from({length: n}, (_, i) => `2026-12-${String(n - i).padStart(2, "0")}`);

test.describe("nightRows", () => {
  test("0 nights, 1 night, and input that is not a list", () => {
    assert.deepEqual(M.nightRows([]), []);
    for (const bad of [undefined, null, {}, "x", 5]) assert.deepEqual(M.nightRows(bad), [], String(bad));
    const one = M.nightRows([night("2026-12-05", 8820)]);
    assert.equal(one.length, 1);                                         // precondition for the checks below
    assert.deepEqual([one[0].dateLabel, one[0].duration, one[0].pct, one[0].status, one[0].statusLabel],
                     ["Dec 5", "2 h 27 min", 100, "ok", "OK"]);
  });

  test("newest first whatever order the server sent, and at most seven", () => {
    const list = days(9).map(d => night(d, 100));
    const rows = M.nightRows(list.slice().reverse());
    assert.equal(rows.length, 7);
    assert.deepEqual(rows.map(r => r.date), days(9).slice(0, 7));
    assert.equal(M.nightRows(list, 3).length, 3);
    assert.equal(M.NIGHT_ROWS, 7);
  });

  test("bars are scaled to the longest shown night, not to one that was cut off", () => {
    const list = days(8).map(d => night(d, 1000));
    list[7] = night("2026-12-01", 9000);                                  // eighth: not shown
    list[0] = night(days(8)[0], 500);
    const rows = M.nightRows(list);
    assert.equal(rows.length, 7);                                        // precondition: the long night was cut
    assert.equal(rows[0].pct, 50);
    assert.equal(rows[1].pct, 100);
  });

  test("a short night keeps a visible bar; no duration means no bar and a dash", () => {
    const rows = M.nightRows([night("2026-12-03", 1), night("2026-12-02", null), night("2026-12-01", 100000)]);
    assert.equal(rows[2].pct, 100);
    assert.equal(rows[0].pct, 2);
    assert.equal(rows[1].pct, 0);
    assert.deepEqual([rows[1].seconds, rows[1].duration], [null, "—"]);
    const all = M.nightRows([night("2026-12-02", null), night("2026-12-01", null)]);     // longest = 0
    assert.deepEqual(all.map(r => r.pct), [0, 0]);
  });

  test("ok true / false / null are three different statuses; only a failure carries its reason", () => {
    const rows = M.nightRows([
      night("2026-12-03", 60, {ok: true, reason: "ignored"}),
      night("2026-12-02", 60, {ok: false, reason: "The build failed"}),
      night("2026-12-01", 60, {ok: null, reason: "ignored"})]);
    assert.deepEqual(rows.map(r => [r.status, r.statusLabel, r.reason]),
      [["ok", "OK", ""], ["failed", "Failed", "The build failed"], ["unknown", "—", ""]]);
  });

  test("retries become short notes, ticked or crossed", () => {
    const [r] = M.nightRows([night("2026-12-06", 60, {retries: [{label: "2026-11-26", ok: true},
      {label: "2026-11-27", ok: false}, null, {ok: true}]})]);
    assert.deepEqual(r.retries.map(t => [t.label, t.ok, t.text]), [
      ["2026-11-26", true, "retried Nov 26 ✓"], ["2026-11-27", false, "retried Nov 27 ✗"]]);
    assert.deepEqual(M.nightRows([night("2026-12-06", 60, {retries: undefined})])[0].retries, []);
  });

  test("durations", () => {
    const d = M.nightDuration;
    assert.deepEqual([d(40), d(89), d(90), d(2700), d(3600), d(8820), d(7260)],
                     ["40 s", "89 s", "2 min", "45 min", "1 h 00 min", "2 h 27 min", "2 h 01 min"]);
    for (const bad of [null, undefined, NaN, -5, "9", Infinity]) assert.equal(d(bad), "—", String(bad));
  });

  test("entries without a date string are dropped, bad seconds do not break the rest", () => {
    const rows = M.nightRows([null, {seconds: 5}, night("2026-12-02", NaN), night("2026-12-01", 600)]);
    assert.deepEqual(rows.map(r => [r.date, r.seconds]), [["2026-12-02", null], ["2026-12-01", 600]]);
  });
});

test.describe("the panel's source", () => {
  const block = APP_JS.slice(APP_JS.indexOf("  nights() {"), APP_JS.indexOf("  storage() {"));
  test("the nights renderer was found and is wired to the builds source", () => {
    assert.ok(block.length > 200 && block.includes("M.nightRows"));
    assert.match(APP_JS, /builds: \["tiles", "builds", "nights"\]/);
    assert.match(APP_JS, /homePanel\("home-nights", "Build nights", "storage", "Storage"\)/);
  });
  test("bar widths come from the CSSOM; no inline style attribute, handler or HTML string", () => {
    assert.match(block, /fill\.style\.width = r\.pct \+ "%"/);
    assert.doesNotMatch(block, /\bstyle:|style=|setAttribute\("style"|innerHTML|insertAdjacentHTML|onclick=/);
  });
  test("a failed night opens the read-only failure dialog", () => {
    assert.match(block, /showBuildFailure\([\s\S]*readOnly: true/);
  });
  test("the panel sits under Latest builds in the left column", () => {
    assert.match(APP_JS, /h\("div", \{class: "home-side"\}, record\.el, builds\.el, nights\.el\)/);
  });
  test("css: columns level only from 1024px up; last panel per column grows; no accent in the night rules", () => {
    assert.match(APP_CSS, /@media \(min-width: 1024px\) \{\s*\.home-columns \{ align-items: stretch; \}\s*\.home-columns > \.home-side > \.home-panel:last-child \{ flex: 1; \}/);
    assert.match(APP_CSS, /\.home-columns \{[^}]*align-items: start/);   // the single-column default is unchanged
    const rules = APP_CSS.split("\n").filter(l => /^\s*(button)?\.night-/.test(l) || /^\.night/.test(l));
    assert.ok(rules.length >= 8);                                        // precondition: the rules were found
    assert.doesNotMatch(rules.join("\n"), /--accent|var\(--hue\)/);
  });
});

test("the build-failure dialog names every unit a build can log under", () => {
  const src = require("node:fs").readFileSync(require("node:path").join(__dirname, "..", "app.js"), "utf8");
  const line = src.slice(src.indexOf("const logs = "), src.indexOf("const logs = ") + 200);
  for (const unit of ["reolapse-daily", "reolapse-web", "reolapse-capture"]) {
    assert.ok(line.includes(`-u ${unit}`), unit);
  }
});
