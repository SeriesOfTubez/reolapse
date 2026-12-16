// RL-59: the pure parts of the "What's new" banner. Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const APP_JS = fs.readFileSync(path.join(__dirname, "..", "app.js"), "utf8");
const DATA = {show: true, version: "0.8.0", previous: "0.7.0", sections: [{title: "Added", items: ["x"]}]};

test.describe("shouldShowWhatsNew", () => {
  test("shows for a new version", () => assert.equal(M.shouldShowWhatsNew(DATA, null), true));
  test("hidden once this version was dismissed, shown again for the next", () => {
    assert.equal(M.shouldShowWhatsNew(DATA, "0.8.0"), false);
    assert.equal(M.shouldShowWhatsNew(Object.assign({}, DATA, {version: "0.9.0"}), "0.8.0"), true);
  });
  test("hidden when the server says no, or sends nothing usable", () => {
    assert.equal(M.shouldShowWhatsNew(Object.assign({}, DATA, {show: false}), null), false);
    assert.equal(M.shouldShowWhatsNew(Object.assign({}, DATA, {sections: []}), null), false);
    assert.equal(M.shouldShowWhatsNew(Object.assign({}, DATA, {show: "true"}), null), false);
    assert.equal(M.shouldShowWhatsNew(null, null), false);
    assert.equal(M.shouldShowWhatsNew({}, null), false);
  });
  test("the storage key is fixed", () => assert.equal(M.WHATS_NEW_SEEN_KEY, "reolapse.whatsNewSeen"));
});

test.describe("whatsNewHeadline", () => {
  test("names the version, and the old one when known", () => {
    assert.equal(M.whatsNewHeadline(DATA), "Updated to 0.8.0 from 0.7.0 — see what's new");
    assert.equal(M.whatsNewHeadline(Object.assign({}, DATA, {previous: null})), "Updated to 0.8.0 — see what's new");
  });
});

test.describe("inlineParts", () => {
  test("splits bold and code runs and keeps the rest as text", () => {
    assert.deepEqual(M.inlineParts("a **b** c `d` e"), [
      {kind: "text", text: "a "}, {kind: "strong", text: "b"}, {kind: "text", text: " c "},
      {kind: "code", text: "d"}, {kind: "text", text: " e"}]);
  });
  test("a <script> tag stays text and never becomes a part kind", () => {
    const parts = M.inlineParts("**<script>alert(1)</script>** and `<img onerror=x>`");
    assert.deepEqual(parts.map(p => p.kind), ["strong", "text", "code"]);
    assert.equal(parts[0].text, "<script>alert(1)</script>");
    assert.equal(parts[2].text, "<img onerror=x>");
    assert.ok(parts.every(p => ["text", "strong", "code"].includes(p.kind)));
  });
  test("unmatched markers and non-strings stay literal or empty", () => {
    assert.deepEqual(M.inlineParts("a ** b ` c"), [{kind: "text", text: "a ** b ` c"}]);
    assert.deepEqual(M.inlineParts(null), []);
    assert.deepEqual(M.inlineParts(""), []);
  });
  test("a link to this project's GitHub becomes a link part", () => {
    const url = "https://github.com/SeriesOfTubez/reolapse/wiki/Installation#upgrading";
    assert.deepEqual(M.inlineParts(`Moved. See [Upgrading](${url}).`), [
      {kind: "text", text: "Moved. See "},
      {kind: "link", text: "Upgrading", href: url},
      {kind: "text", text: "."},
    ]);
  });
  test("any other link target stays plain text (label only, no href)", () => {
    for (const href of ["https://example.com/x", "javascript:void0", "data:text/html,x",
                        "https://github.com/SeriesOfTubez/reolapse.evil.example/x",
                        "http://github.com/SeriesOfTubez/reolapse/wiki"]) {
      const parts = M.inlineParts(`See [here](${href}).`);
      assert.ok(parts.every(p => p.kind === "text" && !("href" in p)), href);
      assert.equal(parts.map(p => p.text).join(""), "See here.");
    }
    // Precondition: the same shape with an allowed target does produce a link.
    assert.ok(M.inlineParts("[w](https://github.com/SeriesOfTubez/reolapse/wiki)").some(p => p.kind === "link"));
  });
  test("the banner sets a link's href only from the link part", () => {
    const src = require("fs").readFileSync(require("path").join(__dirname, "..", "app.js"), "utf8");
    const fn = src.slice(src.indexOf("async function checkWhatsNew"), src.indexOf("function checkForUpdate"));
    assert.ok(fn.length > 100);
    assert.match(fn, /a\.href = part\.href;/);
    assert.match(fn, /rel = "noopener noreferrer"/);
    assert.doesNotMatch(fn, /innerHTML/);
  });
});

test.describe("the banner code", () => {
  const start = APP_JS.indexOf("async function checkWhatsNew");
  const body = APP_JS.slice(start, APP_JS.indexOf("function checkForUpdate"));
  test("precondition: the function was found", () => assert.ok(start > 0 && body.length > 200));
  test("uses no innerHTML, insertAdjacentHTML or document.write", () => {
    assert.doesNotMatch(body, /innerHTML|insertAdjacentHTML|document\.write/);
  });
  test("opens the changelog with noopener and dismisses by version", () => {
    assert.match(body, /rel = "noopener noreferrer"/);
    assert.match(body, /localStorage\.setItem\(M\.WHATS_NEW_SEEN_KEY, String\(data\.version\)\)/);
  });
});
