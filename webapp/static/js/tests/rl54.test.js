// RL-54: no stray "null" in the problems box, and Save stays off when the
// server says the config can't be written. Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const APP_JS = fs.readFileSync(path.join(__dirname, "..", "app.js"), "utf8");

// What DOM replaceChildren does with each argument: nodes are inserted, anything
// else becomes a text node holding String(arg).
const textOf = args => args.map(a => (typeof a === "object" && a !== null ? a.text : String(a))).join("");

test.describe("compactChildren", () => {
  test("drops null, undefined and false, keeps order and real nodes", () => {
    const a = {text: "a"}, b = {text: "b"};
    assert.deepEqual(M.compactChildren([a, null, undefined, false, b]), [a, b]);
  });
  test("a missing list is empty", () => {
    assert.deepEqual(M.compactChildren(undefined), []);
  });
  test("the problems box with no list leaves no null text (the bug: null was stringified)", () => {
    const strong = {text: "could not save"};
    const list = undefined;
    const before = textOf([strong, list && list.length ? {text: "x"} : null]);   // the old call
    const after = textOf(M.compactChildren([strong, list && list.length ? {text: "x"} : null]));
    assert.equal(before, "could not savenull");   // precondition: the old shape really did print null
    assert.equal(after, "could not save");
  });
});

test.describe("saveDisabled", () => {
  test("a write problem disables Save even with unsaved changes", () => {
    assert.equal(M.saveDisabled(3, false, "read-only"), true);
  });
  test("no write problem: enabled only with changes and not while saving", () => {
    assert.equal(M.saveDisabled(0, false, null), true);
    assert.equal(M.saveDisabled(2, true, null), true);
    assert.equal(M.saveDisabled(2, false, null), false);
  });
});

test.describe("app.js wiring", () => {
  test("showProblems filters its children", () => {
    const m = APP_JS.match(/const showProblems = [\s\S]*?problems\.hidden = false;/);
    assert.ok(m, "showProblems found");
    assert.match(m[0], /replaceChildren\(\.\.\.M\.compactChildren\(/);
  });
  test("every replaceChildren with a conditional argument goes through compactChildren", () => {
    // A `? ... : null` inside a direct replaceChildren( ... ) argument list that
    // is not wrapped is the old bug. Only h(...) children (which skip null) are fine.
    const bad = [];
    const re = /replaceChildren\(([\s\S]*?)\);\n/g;
    let m;
    while ((m = re.exec(APP_JS))) {
      if (m[1].startsWith("...M.compactChildren(")) continue;
      // top-level (depth 0) ": null" in the argument list
      let depth = 0, top = "";
      for (const ch of m[1]) {
        if ("([{".includes(ch)) depth++;
        else if (")]}".includes(ch)) depth--;
        else if (depth === 0) top += ch;
      }
      if (/\bnull\b|\bundefined\b/.test(top)) bad.push(m[1].slice(0, 70));
    }
    assert.deepEqual(bad, []);
  });
  test("the Config page reads write_problem and config_warnings and keeps Save off", () => {
    assert.match(APP_JS, /state\.configWriteProblem = data\.write_problem \|\| null/);
    assert.match(APP_JS, /state\.configWarnings = Array\.isArray\(data\.config_warnings\)/);
    assert.match(APP_JS, /M\.saveDisabled\(n, state\.cfgSaving, state\.configWriteProblem\)/);
    // the text goes in as textContent (h's text:), never as markup
    assert.match(APP_JS, /id: "cfg-write-problem", class: "notification is-warning", role: "alert", text: state\.configWriteProblem/);
  });
});
